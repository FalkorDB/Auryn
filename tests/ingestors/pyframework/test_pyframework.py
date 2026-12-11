"""Tests for the Python web-framework enrichment (route decorators -> APIEndpoint +
EXPOSES_ENDPOINT) and the endpoint-aware trace_entrypoint it feeds.

`parse_routes` is pure/offline. The graph tests seed a tiny handler+callee subgraph
directly (no full ingest / no Jedi) so they're fast, and assert the enrichment is
idempotent, provenance-scoped (leaves foreign APIEndpoints alone), and that an APIEndpoint
is now a real trace_entrypoint entry point reaching its handler's call closure.
"""

from __future__ import annotations

import pytest

from auryn.core import graph_queries as gq
from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.pyframework.synthesize import RouteInfo, parse_routes, run

# -- parser (offline) --------------------------------------------------------------


def test_parse_fastapi_verb_decorators():
    assert parse_routes("app.post('/widgets')") == [RouteInfo("POST", "/widgets", "fastapi")]
    assert parse_routes("router.get('/items/{id}')") == [RouteInfo("GET", "/items/{id}", "fastapi")]


def test_parse_flask_route_with_methods():
    assert parse_routes("app.route('/x', methods=['GET', 'POST'])") == [
        RouteInfo("GET", "/x", "flask"),
        RouteInfo("POST", "/x", "flask"),
    ]
    # bare @app.route defaults to GET
    assert parse_routes("bp.route('/y')") == [RouteInfo("GET", "/y", "flask")]


def test_non_route_decorators_are_ignored():
    assert parse_routes("staticmethod") == []
    assert parse_routes("dataclass") == []
    assert parse_routes("app.middleware('http')") == []  # a method call, but not a route verb
    assert parse_routes("property") == []


def test_mock_patch_decorators_are_not_routes():
    # unittest.mock's @mock.patch("a.b") is a verb-named attribute call, not an HTTP PATCH route
    assert parse_routes("mock.patch('time.time')") == []
    assert parse_routes("mock.patch('os.path.isdir', return_value=True)") == []
    assert parse_routes("unittest.mock.patch('nova.utils.execute')") == []
    assert parse_routes("mocker.patch('/etc/hosts')") == []
    assert parse_routes("requests_mock.get('/v2/servers')") == []
    assert parse_routes("self.requests_mock.get('/v2/servers')") == []
    assert parse_routes("self.mocker.patch('nova.utils.execute')") == []


def test_an_app_whose_name_contains_mock_still_registers_routes():
    # only a test-double receiver is skipped, not any name that happens to contain "mock"
    assert parse_routes("mock_app.get('/users')") == [RouteInfo("GET", "/users", "fastapi")]
    assert parse_routes("hammock.post('/x')") == [RouteInfo("POST", "/x", "fastapi")]
    # a router that happens to be called *_mock is still a router
    assert parse_routes("api_mock.get('/x')") == [RouteInfo("GET", "/x", "fastapi")]


def test_only_the_immediate_receiver_marks_a_test_double():
    # a router hung off an object named mock, or a sub-router named mock, is still a router
    assert parse_routes("mock.router.get('/users')") == [RouteInfo("GET", "/users", "fastapi")]
    assert parse_routes("api.mock.get('/x')") == [RouteInfo("GET", "/x", "fastapi")]


def test_a_dotted_python_name_is_not_a_patch_route():
    assert parse_routes("patcher.patch('nova.utils.execute')") == []
    assert parse_routes("router.get('')") == [RouteInfo("GET", "", "fastapi")]


def test_a_dotted_path_under_a_router_prefix_is_kept():
    # Blueprint(url_prefix="/assets") + @bp.route("items.json") serves /assets/items.json
    assert parse_routes("bp.route('items.json')") == [RouteInfo("GET", "items.json", "flask")]
    assert parse_routes("router.get('v1.users')") == [RouteInfo("GET", "v1.users", "fastapi")]


def test_a_path_without_a_leading_slash_is_kept_for_a_router_prefix():
    # APIRouter(prefix="/item") + @router.get("{item_id}") serves /item{item_id}; a Flask
    # blueprint joins url_prefix and "items" with a slash
    assert parse_routes("router.get('{item_id}')") == [RouteInfo("GET", "{item_id}", "fastapi")]
    assert parse_routes("bp.route('items')") == [RouteInfo("GET", "items", "flask")]


# -- enrichment against a live graph -----------------------------------------------

_HANDLER = "python://demo/module/app.api.func.create_widget(name)"
_CALLEE = "python://demo/module/app.db.func.get_connection()"


@pytest.fixture
def seeded(graph):
    """A handler Function decorated with a route, calling a project function."""
    w = GraphWriter(graph)
    w.merge_nodes(
        [
            GraphNode("Function", {"id": _HANDLER}, {"name": "create_widget", "decorators": ["app.post('/widgets')"]}),
            GraphNode("Function", {"id": _CALLEE}, {"name": "get_connection", "decorators": []}),
        ]
    )
    w.merge_edges([GraphEdge("CALLS", "Function", {"id": _HANDLER}, "Function", {"id": _CALLEE}, {"resolution": "resolved"})])
    return graph, w


def test_run_synthesizes_endpoint_and_edge(seeded):
    graph, w = seeded
    report = run(w, None, None)
    assert report == {"endpoints": 1, "handlers": 1}
    assert graph.query(
        "MATCH (h:Function {name:'create_widget'})-[:EXPOSES_ENDPOINT]->(e:APIEndpoint) "
        "RETURN e.http_method, e.route, e.framework, e.provenance"
    ).result_set == [["POST", "/widgets", "fastapi", "pyframework"]]


def test_run_is_idempotent(seeded):
    graph, w = seeded
    run(w, None, None)
    run(w, None, None)
    assert graph.query("MATCH (e:APIEndpoint) RETURN count(e)").result_set == [[1]]


def test_clear_leaves_foreign_endpoints_alone(seeded):
    graph, w = seeded
    # a C#-style APIEndpoint (no pyframework provenance) must survive our recompute
    w.merge_nodes([GraphNode("APIEndpoint", {"id": "csharp://x/endpoint"}, {"route": "api/other", "http_method": "GET"})])
    run(w, None, None)
    assert graph.query("MATCH (e:APIEndpoint {id:'csharp://x/endpoint'}) RETURN 1").result_set == [[1]]
    assert graph.query("MATCH (e:APIEndpoint {provenance:'pyframework'}) RETURN count(e)").result_set == [[1]]


def test_endpoint_is_a_trace_entrypoint_entry_point(seeded):
    graph, w = seeded
    run(w, None, None)
    endpoint_id = graph.query("MATCH (e:APIEndpoint {provenance:'pyframework'}) RETURN e.id").result_set[0][0]

    bi = gq.trace_entrypoint(graph, endpoint_id)
    assert bi is not None
    assert bi["entry"]["label"] == "APIEndpoint"
    # the closure reaches the handler AND what the handler calls
    names = {f["name"] for f in bi["functions"]}
    assert {"create_widget", "get_connection"} <= names


def test_a_flask_route_on_an_app_named_like_a_test_double_is_kept():
    # test doubles have verb methods, not Flask's `route`: only verb calls are filtered by receiver
    assert parse_routes("mock.route('/x')") == [RouteInfo("GET", "/x", "flask")]
    assert parse_routes("self.requests_mock.route('/x', methods=['POST'])") == [RouteInfo("POST", "/x", "flask")]


def test_a_patch_target_with_unicode_identifiers_is_not_a_route():
    # Python identifiers may be non-ASCII: `@um.patch("pkg.é")` is still a dotted patch target
    assert parse_routes("um.patch('pkg.é')") == []
    assert parse_routes("um.patch('paquet.función')") == []


def test_test_double_names_match_case_sensitively():
    # Python names are case-sensitive: `Mock` and `MOCKER` are not the `mock`/`mocker` doubles
    assert parse_routes("Mock.get('/x')") == [RouteInfo("GET", "/x", "fastapi")]
    assert parse_routes("MOCKER.patch('/items/{id}')") == [RouteInfo("PATCH", "/items/{id}", "fastapi")]
    assert parse_routes("self.Requests_Mock.get('/x')") == [RouteInfo("GET", "/x", "fastapi")]
