"""Integration test: seed a small graph directly, then drive the MCP server's
tools through a real in-process MCP client (mcp.client.Client over the SDK's
in-memory transport) -- exercises the actual protocol layer (tool listing,
schema validation, structured content, error surfacing), not just the
underlying graph_queries functions tests/core/test_graph_queries.py already
covers.

No pytest-asyncio/anyio-pytest dependency added for this -- asyncio.run() around
a small async helper is enough for a handful of tests and needs no new
dependency or plugin configuration.
"""

from __future__ import annotations

import asyncio

import git
import pytest
from mcp.client import Client

from auryn.core import graph_queries as gq
from auryn.core.graph_client import GraphWriter
from auryn.mcp.server import create_server


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    """Point the usage log (core/usage.py) at a throwaway home so driving the MCP tools in these
    tests never writes to the real ~/.auryn/usage.jsonl."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (a:Procedure:Entity {id: 'a', name: 'TransferEmployee'}),
               (b:Procedure:Entity {id: 'b', name: 'LogChange'}),
               (t:Table:Entity {id: 't', name: 'AUDIT_LOG'})
        CREATE (a)-[:CALLS]->(b), (b)-[:WRITES]->(t)
        """
    )


def _call_tool(server, tool_name: str, arguments: dict):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(tool_name, arguments)

    return asyncio.run(run())


def _list_tool_names(server) -> set[str]:
    async def run():
        async with Client(server) as client:
            return await client.list_tools()

    return {t.name for t in asyncio.run(run()).tools}


def test_server_advertises_its_tools(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")

    assert _list_tool_names(server) == {
        "auryn_status",
        "list_graphs",
        "use_graph",
        "index_repository",
        "ingest_repository",
        "locate",
        "search_code",
        "get_schema",
        "path_between",
        "related",
        "get_entities",
        "impact_of_diff",
        "run_cypher",
        "ask",
        "reachable_cves",
    }


def test_locate_finds_seeded_node(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "locate", {"format": "json", "name": "Transfer"})

    assert result.is_error is False
    assert result.structured_content["graph"] == graph.name
    assert result.structured_content["results"][0]["name"] == "TransferEmployee"


def test_locate_takes_kind_in_any_case_and_hints_at_an_unknown_one(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    params = {"name": "Transfer", "format": "json"}
    found = _call_tool(server, "locate", {**params, "kind": "procedure"}).structured_content
    assert [r["name"] for r in found["results"]] == ["TransferEmployee"] and "hint" not in found
    assert "TransferEmployee" in _call_tool(server, "locate", {"name": "Transfer", "kind": "procedure"}).content[0].text

    unknown = _call_tool(server, "locate", {**params, "kind": "Entity"}).structured_content
    assert unknown["results"] == []
    assert unknown["hint"] == "no node kind 'Entity' in this graph -- its kinds: Procedure, Table"
    text = _call_tool(server, "locate", {"name": "Transfer", "kind": "Entity"}).content[0].text
    assert text == unknown["hint"]


def test_json_locate_ranks_the_exact_name_first(falkordb_connection, graph):
    # Regression: the JSON answer read in storage order, so `limit` dropped an exact name stored
    # after longer names that contain it.
    graph.query(
        """
        CREATE (:Function:Entity {id: 'python://pay/charges', name: 'charges'}),
               (:Function:Entity {id: 'python://pay/submit_charge', name: 'submit_charge'}),
               (:Function:Entity {id: 'python://pay/charge', name: 'charge'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    got = _call_tool(server, "locate", {"name": "charge", "limit": 1, "format": "json"}).structured_content
    assert [r["id"] for r in got["results"]] == ["python://pay/charge"]


@pytest.mark.parametrize("name, expected", [
    # an exact-name placeholder stored first must not displace the real definition
    ("charge", "python://pay/charge"),
    # no exact name: the prefix match beats a substring match stored first
    ("charg", "python://pay/charges"),
])
def test_json_locate_uses_the_text_ranking_before_the_limit(falkordb_connection, graph, name, expected):
    # Regression: JSON locate kept name_search's storage order (exact, then id), so `limit=1`
    # returned an extern:// placeholder or `submit_charge` where the text answer ranks first.
    graph.query(
        """
        CREATE (:Function:Entity {id: 'extern://python/pay::charge', name: 'charge', resolved: false}),
               (:Function:Entity {id: 'python://pay/submit_charge', name: 'submit_charge'}),
               (:Function:Entity {id: 'python://pay/charges', name: 'charges'}),
               (:Function:Entity {id: 'python://pay/charge', name: 'charge'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    for include_tests in (True, False):
        got = _call_tool(server, "locate", {"name": name, "limit": 1, "format": "json",
                                            "include_tests": include_tests}).structured_content
        assert [r["id"] for r in got["results"]] == [expected]


@pytest.mark.parametrize("name", ["search_and_geocode_tool", "search-and-geocode-tool"])
def test_json_locate_matches_a_name_without_its_underscores_or_dashes(falkordb_connection, graph, name):
    # Regression: the match ignored case but not `_` or `-`, so this found nothing.
    graph.query(
        """
        CREATE (:Class {id: 'ts://tools/SearchAndGeocodeTool', name: 'SearchAndGeocodeTool'}),
               (:Function {id: 'ts://tools/searchPoi', name: 'searchPoi'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    got = _call_tool(server, "locate", {"name": name, "format": "json"}).structured_content
    assert [r["id"] for r in got["results"]] == ["ts://tools/SearchAndGeocodeTool"]


def test_locate_finds_the_code_when_only_a_heading_holds_the_name(falkordb_connection, graph):
    # API docs write `search_and_geocode` as a heading, and the code is `SearchAndGeocode`: the heading is
    # no answer for the class, so the second try (without `_` and `-`) runs, and lists code first.
    graph.query(
        """
        CREATE (:Section:Entity {id: 'docs://demo/doc/api.md#a', name: 'search_and_geocode', path: 'api.md'}),
               (:Section:Entity {id: 'docs://demo/doc/api.md#b', name: 'rate_limits', path: 'api.md'}),
               (:Class:Entity {id: 'ts://geo/SearchAndGeocode', name: 'SearchAndGeocode'})
        """
    )
    server = create_server(falkordb_connection, graph.name)

    def ids(**params):
        got = _call_tool(server, "locate", {**params, "format": "json"}).structured_content
        return [r["id"] for r in got["results"]]

    assert ids(name="search_and_geocode") == ["ts://geo/SearchAndGeocode", "docs://demo/doc/api.md#a"]
    text = _call_tool(server, "locate", {"name": "search_and_geocode"}).content[0].text
    assert text.index("SearchAndGeocode  Class") < text.index("api.md#a")
    # A name only a heading has still finds it, and so does asking for sections.
    assert ids(name="rate_limits") == ["docs://demo/doc/api.md#b"]
    assert ids(name="search_and_geocode", kind="Section") == ["docs://demo/doc/api.md#a"]


def _seed_probe_flood(graph, tests: int, name: str = "probe") -> None:
    """`tests` test Functions named `name`, then one production `name` (a later id)."""
    graph.query(
        """
        CREATE (f:File {id:'test-file', path:'tests/probe.rs'})
        WITH f
        UNWIND range(1, $n) AS i
        CREATE (f)-[:DEFINES]->(:Function {id:'test-probe-' + toString(i), name:$name})
        """,
        {"n": tests, "name": name},
    )
    graph.query(
        """
        CREATE (f:File {id:'source-file', path:'src/probe.rs'})
               -[:DEFINES]->(:Function {id:'source-probe', name:$name})
        """,
        {"name": name},
    )


@pytest.mark.parametrize("tests", [30, 105], ids=["within-one-read", "past-one-read"])
def test_locate_filters_tests_before_applying_limit(falkordb_connection, graph, tests):
    # 105 test matches fill the first read (locate_candidates(1) == 100), so the production symbol
    # is only found by reading on -- on both the JSON and the text answer.
    _seed_probe_flood(graph, tests)
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe", "kind": "Function", "limit": 1}

    hidden = _call_tool(server, "locate", {**params, "format": "json"})
    assert not hidden.is_error
    assert [n["id"] for n in hidden.structured_content["results"]] == ["source-probe"]

    text = _call_tool(server, "locate", params).content[0].text
    assert f"{tests} in tests hidden" in text and "src/probe.rs" in text

    # Tests shown: every match comes back (no row-order assumption: the limit covers them all).
    visible = _call_tool(server, "locate", {**params, "format": "json", "include_tests": True,
                                            "limit": tests + 1})
    assert not visible.is_error
    files = [n["properties"]["file_path"] for n in visible.structured_content["results"]]
    assert sorted(files) == ["src/probe.rs"] + ["tests/probe.rs"] * tests


def test_locate_reads_past_tests_in_the_separator_free_match(falkordb_connection, graph):
    # No name holds `probe_x`, so the second try matches `ProbeX`. Its 105 test matches fill the
    # first read, and the next read must stay in that try to reach src/probe.rs.
    _seed_probe_flood(graph, 105, name="ProbeX")
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe_x", "kind": "Function", "limit": 1}

    hidden = _call_tool(server, "locate", {**params, "format": "json"})
    assert [n["id"] for n in hidden.structured_content["results"]] == ["source-probe"]
    text = _call_tool(server, "locate", params).content[0].text
    assert "105 in tests hidden" in text and "src/probe.rs" in text


def test_locate_tries_again_when_only_a_hidden_test_holds_the_name(falkordb_connection, graph):
    # A test holds `search_and_geocode` as typed, and tests are hidden by default: the second try
    # (without `_` and `-`) still runs and finds the class, on both answers.
    graph.query(
        """
        CREATE (:File {id:'test-file', path:'tests/test_geo.py'})
               -[:DEFINES]->(:Function {id:'test-fn', name:'test_search_and_geocode_works'}),
               (:File {id:'source-file', path:'src/geo.ts'})
               -[:DEFINES]->(:Class {id:'source-class', name:'SearchAndGeocode'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "search_and_geocode"}

    got = _call_tool(server, "locate", {**params, "format": "json"}).structured_content
    assert [r["id"] for r in got["results"]] == ["source-class"]
    text = _call_tool(server, "locate", params).content[0].text
    assert "1 exact; 1 in tests hidden" in text and "SearchAndGeocode  Class" in text
    # With tests shown, the test is a match to show: the name is answered as typed.
    shown = _call_tool(server, "locate", {**params, "format": "json", "include_tests": True})
    assert [r["id"] for r in shown.structured_content["results"]] == ["test-fn"]


def test_locate_partial_answer_is_one_read(falkordb_connection, graph, monkeypatch):
    # 95 test + 6 production `probe`s: whichever 100 matches the first (unordered) read returns, it
    # keeps 5 or 6 -- fewer than limit=20, but not none -- so that partial answer stands (its note
    # says tests were hidden): exactly one name-match read, on each answer.
    import falkordb

    graph.query(
        """
        CREATE (t:File {id:'test-file', path:'tests/probe.rs'}),
               (s:File {id:'source-file', path:'src/probe.rs'})
        WITH t, s
        UNWIND range(1, 95) AS i
        CREATE (t)-[:DEFINES]->(:Function {id:'test-probe-' + toString(i), name:'probe'})
        WITH DISTINCT s
        UNWIND range(1, 6) AS i
        CREATE (s)-[:DEFINES]->(:Function {id:'source-probe-' + toString(i), name:'probe'})
        """
    )
    name_reads = []
    ro_query = falkordb.Graph.ro_query

    def counting(self, q, *a, **kw):
        if "CONTAINS toLower($q)" in q:
            name_reads.append(q)
        return ro_query(self, q, *a, **kw)

    monkeypatch.setattr(falkordb.Graph, "ro_query", counting)
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe", "kind": "Function", "limit": 20}

    hidden = _call_tool(server, "locate", {**params, "format": "json"})
    ids = [n["id"] for n in hidden.structured_content["results"]]
    assert len(ids) in (5, 6) and all(i.startswith("source-probe-") for i in ids)
    assert "hint" not in hidden.structured_content
    assert len(name_reads) == 1
    text = _call_tool(server, "locate", params).content[0].text  # ordered: exact, then id
    assert "5 symbol(s)" in text and "95 in tests hidden" in text
    assert len(name_reads) == 2


def test_locate_reports_a_search_stopped_at_the_read_cap(falkordb_connection, graph, monkeypatch):
    # Every match read is a test and the read cap stops the search: the empty answer says it is
    # not exhaustive (JSON `hint`, text note), on both answers. Every match is a test here, so
    # which rows the unordered first read returns doesn't matter.
    graph.query(
        """
        CREATE (f:File {id:'test-file', path:'tests/probe.rs'})
        WITH f
        UNWIND range(1, 150) AS i
        CREATE (f)-[:DEFINES]->(:Function {id:'test-probe-' + toString(i), name:'probe'})
        """
    )
    monkeypatch.setattr(gq, "LOCATE_MAX_READS", 1)
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe", "kind": "Function", "limit": 1}

    capped = _call_tool(server, "locate", {**params, "format": "json"}).structured_content
    assert capped["results"] == [] and capped["hint"] == gq.LOCATE_CAPPED_HINT
    text = _call_tool(server, "locate", params).content[0].text
    assert "100 in tests hidden" in text and gq.LOCATE_CAPPED_HINT in text


def test_locate_exhaustive_miss_has_no_cap_hint(falkordb_connection, graph):
    graph.query(  # 30 test matches only: one read, not full -- the search saw every match
        """
        CREATE (f:File {id:'test-file', path:'tests/probe.rs'})
        WITH f
        UNWIND range(1, 30) AS i
        CREATE (f)-[:DEFINES]->(:Function {id:'test-probe-' + toString(i), name:'probe'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe", "kind": "Function", "limit": 1}

    missed = _call_tool(server, "locate", {**params, "format": "json"}).structured_content
    assert missed["results"] == [] and "hint" not in missed
    assert gq.LOCATE_CAPPED_HINT not in _call_tool(server, "locate", params).content[0].text


def test_json_locate_uses_inherited_test_path_for_properties(falkordb_connection, graph):
    graph.query(
        """
        CREATE (:Class {id:'test-suite', file_path:'tests/probe.test.ts'})
               -[:HAS_PROPERTY]->(:Property {id:'test-probe', name:'Probe'}),
               (:Class {id:'source-class', file_path:'src/probe.ts'})
               -[:HAS_PROPERTY]->(:Property {id:'source-probe', name:'Probe'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "Probe", "kind": "Property", "limit": 1}

    compact = _call_tool(server, "locate", params)
    assert not compact.is_error
    assert "1 in tests hidden" in compact.content[0].text
    assert "src/probe.ts" in compact.content[0].text

    hidden = _call_tool(server, "locate", {**params, "format": "json"})
    assert not hidden.is_error
    assert [node["id"] for node in hidden.structured_content["results"]] == ["source-probe"]

    visible = _call_tool(server, "locate", {**params, "format": "json", "include_tests": True, "limit": 2})
    assert not visible.is_error
    assert sorted(node["id"] for node in visible.structured_content["results"]) == ["source-probe", "test-probe"]


def test_locate_uses_the_owning_callable_file_for_parameters(falkordb_connection, graph):
    # A Parameter carries no file or qualified name (TypeScript's); it is in tests when the callable
    # it belongs to (HAS_PARAMETER, the shared schema) is.
    graph.query(
        """
        CREATE (:File {id:'test-file', path:'tests/probe.test.ts'})-[:DEFINES]->(:Function {id:'test-run', name:'run'})
               -[:HAS_PARAMETER]->(:Parameter {id:'test-param', name:'probe'}),
               (:File {id:'source-file', path:'src/probe.ts'})-[:DEFINES]->(:Function {id:'source-run', name:'run'})
               -[:HAS_PARAMETER]->(:Parameter {id:'source-param', name:'probe'})
        """
    )
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe", "kind": "Parameter"}

    hidden = _call_tool(server, "locate", {**params, "format": "json"})
    assert [node["id"] for node in hidden.structured_content["results"]] == ["source-param"]
    text = _call_tool(server, "locate", params).content[0].text
    assert "1 in tests hidden" in text and "src/probe.ts" in text


@pytest.mark.parametrize(("label", "property_name", "value"), [
    pytest.param("File", "path", "tests/" + "x" * 201 + "/probe.rs", id="file-path"),
    pytest.param("Function", "source_file", "tests/" + "x" * 201 + "/probe.rs", id="source-file"),
    pytest.param("Function", "qualified_name", "crate.tests." + "x" * 201 + ".probe", id="qualified-name"),
])
def test_locate_classifies_tests_before_trimming_properties(
    falkordb_connection, graph, label, property_name, value,
):
    graph.query(
        f"CREATE (n:{label} {{id:'test-probe', name:'probe'}}) SET n.{property_name} = $value",
        {"value": value},
    )
    server = create_server(falkordb_connection, graph.name)
    params = {"name": "probe", "kind": label}

    compact = _call_tool(server, "locate", params)
    assert not compact.is_error
    assert "1 in tests hidden" in compact.content[0].text

    hidden = _call_tool(server, "locate", {**params, "format": "json"})
    assert not hidden.is_error
    assert hidden.structured_content["results"] == []

    visible = _call_tool(server, "locate", {**params, "format": "json", "include_tests": True})
    assert not visible.is_error
    (result,) = visible.structured_content["results"]
    assert result["id"] == "test-probe"
    assert property_name not in result["properties"]


def test_auryn_status_reports_contents(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    content = _call_tool(server, "auryn_status", {}).structured_content
    assert content["has_data"] is True
    assert content["node_count"] == 3


def test_list_graphs_reports_repositories_across_graphs(falkordb_connection, graph):
    # The bound graph represents ONE repo...
    graph.query(
        "CREATE (:Project {id:'p1', name:'orders-service', repo_uri:'/repos/orders', "
        "depth:'fast', base_commit:'abc'})"
    )
    # ...a second graph represents TWO repos indexed together (co-located so cross-repo calls
    # resolve) -- exactly the "one graph, several repositories" case list_graphs must surface.
    other = falkordb_connection.select_graph(f"{graph.name}_other")
    other.query(
        "CREATE (:Project {id:'p2', name:'invoicing-service', repo_uri:'/repos/invoicing', "
        "depth:'deep', base_commit:'def'}), "
        "(:Project {id:'p3', name:'acme-payments', repo_uri:'/repos/payments', "
        "depth:'deep', base_commit:'ghi'})"
    )
    try:
        server = create_server(falkordb_connection, graph.name, tools="all")
        content = _call_tool(server, "list_graphs", {}).structured_content

        assert content["current"] == graph.name
        by_name = {g["name"]: g for g in content["graphs"]}  # instance may hold other graphs too

        bound = by_name[graph.name]
        assert bound["current"] is True and bound["node_count"] == 1
        assert bound["repositories"] == [
            {"name": "orders-service", "repo_uri": "/repos/orders", "depth": "fast", "base_commit": "abc"}
        ]

        multi = by_name[other.name]
        assert multi["current"] is False and multi["node_count"] == 2
        # several repositories, returned sorted by name
        assert [r["name"] for r in multi["repositories"]] == ["acme-payments", "invoicing-service"]
        assert {r["depth"] for r in multi["repositories"]} == {"deep"}
    finally:
        other.delete()


def test_tool_calls_are_recorded_as_usage(falkordb_connection, graph):
    # Every MCP tool call is an agent accessing the graph -> one usage event, tagged by operation
    # (core/usage.py), the data behind `auryn stats`.
    from auryn.core import usage

    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    # three DISTINCT tools so by_tool keeps each event: two ok + one error (bad id).
    _call_tool(server, "locate", {"format": "json", "name": "Transfer"})           # read, ok, has results
    _call_tool(server, "related", {"node_id": "b", "direction": "in"})             # read, ok
    _call_tool(server, "path_between", {"from_id": "nope", "to_id": "alsonope"})   # read, errors (bad id)

    events = usage.read_events(graph=graph.name)
    by_tool = {e["tool"]: e for e in events}
    assert by_tool["locate"]["op"] == "read" and by_tool["locate"]["status"] == "ok"
    assert by_tool["locate"]["result_size"] >= 1
    assert by_tool["related"]["status"] == "ok"
    assert by_tool["path_between"]["status"] == "error"  # the finally-block still records the failed call

    summary = usage.summarize(events)
    assert summary["total"] >= 3 and summary["errors"] >= 1 and summary["by_op"]["read"] >= 3


def test_find_path_call_chain_via_edge_types(falkordb_connection, graph):
    # edge_types=["CALLS"] restricts to a pure call chain (what call_path used to do).
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    content = _call_tool(
        server, "path_between", {"from_id": "a", "to_id": "b", "edge_types": ["CALLS"]}
    ).structured_content
    assert content["found"] is True
    assert [n["name"] for n in content["nodes"]] == ["TransferEmployee", "LogChange"]


def test_find_path_crosses_non_call_edges(falkordb_connection, graph):
    # a -CALLS-> b -WRITES-> t : a CALLS-only search can't reach the table (WRITES
    # isn't a CALL), but the default (any edge type) connects them.
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    content = _call_tool(server, "path_between", {"from_id": "a", "to_id": "t"}).structured_content
    assert content["found"] is True
    assert [n["name"] for n in content["nodes"]] == ["TransferEmployee", "LogChange", "AUDIT_LOG"]
    assert [e["type"] for e in content["edges"]] == ["CALLS", "WRITES"]


def test_find_path_direction_matters(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    # nothing points from the table back up to the procedure...
    directed = _call_tool(server, "path_between", {"from_id": "t", "to_id": "a"}).structured_content
    assert directed["found"] is False
    # ...but undirected walks the edges backwards and connects them.
    undirected = _call_tool(
        server, "path_between", {"from_id": "t", "to_id": "a", "directed": False}
    ).structured_content
    assert undirected["found"] is True
    assert undirected["hops"] == 2


def test_related_does_not_answer_for_the_one_callable_a_capped_lookup_returned(falkordb_connection, graph):
    # Same rule as compact.resolve: a name lookup that filled its row cap may have left another
    # same-named symbol out, so the one project symbol among the rows is not the only candidate.
    # related resolves with prefer_callable=False, so the narrowing here is the external filter.
    from auryn.core import graph_queries as gq

    cap = gq.SYMBOL_LOOKUP_LIMIT
    graph.query(
        "CREATE (:Function {id:'fn', name:'save', qualified_name:'pkg.a.save', "
        "signature:'save()', line_start:1})"
    )
    graph.query(
        "UNWIND range(1, $n) AS i "
        "CREATE (:Function {id:'extern://python/pkg::save' + toString(i), name:'save', "
        "qualified_name:'pkg.save' + toString(i), resolved:false})",
        {"n": cap - 1},
    )
    # the case under test: the project function is among the capped rows (LIMIT has no ORDER BY)
    assert "fn" in {n.properties["id"] for n in gq.find_symbol(graph, "save")}

    server = create_server(falkordb_connection, graph.name, tools="all")
    content = _call_tool(server, "related", {"node_id": "save", "direction": "in"}).structured_content
    assert content["ambiguous"] == "save"
    assert content["matches"] >= cap
    assert [c["id"] for c in content["candidates"]] == ["fn"]


def test_related_covers_callers_and_callees(falkordb_connection, graph):
    # `related` is the one general traversal: direction "in" + edge_types=["CALLS"] gives the callers
    # (what who_calls returned); "out" gives the callees (what callees returned). It's a default tool.
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    callers = _call_tool(
        server, "related", {"node_id": "b", "direction": "in", "edge_types": ["CALLS"], "format": "json"}
    ).structured_content
    assert {r["name"] for r in callers["related"]} == {"TransferEmployee"}

    callees = _call_tool(
        server, "related", {"node_id": "a", "direction": "out", "edge_types": ["CALLS"], "format": "json"}
    ).structured_content
    assert {r["name"] for r in callees["related"]} == {"LogChange"}


def test_an_edge_type_the_graph_does_not_have_is_named(falkordb_connection, graph):
    """`edge_types=["CALL"]` answered an empty list, which reads as "nothing calls it"."""
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    def related(*types):
        return _call_tool(
            server, "related", {"node_id": "b", "edge_types": list(types), "format": "json"}
        ).structured_content

    typo = related("CALL")
    assert typo["total"] == 0
    assert typo["hint"].startswith("no CALL edges in this graph; it has: ") and "CALLS" in typo["hint"]
    part = related("CALLS", "OVERRIDES")  # found what there is, and says what there isn't
    assert part["total"] == 1 and part["hint"].startswith("no OVERRIDES edges in this graph")
    assert "hint" not in related("CALLS")

    def path(kind):
        return _call_tool(server, "path_between", {"from_id": "a", "to_id": "b", "edge_types": [kind]}).structured_content

    assert (path("CALL")["found"], path("CALL")["hint"]) == (False, typo["hint"])
    assert path("CALLS")["found"] and "hint" not in path("CALLS")


def test_an_edge_type_past_the_servers_result_cap_is_not_called_absent(falkordb_connection, graph):
    """Review (#1259): RESULTSET_SIZE cuts the list of types too, so one the graph has was called absent."""
    _seed(graph)
    types = ["CALLS", *(f"T{i}" for i in range(40))]
    for t in types[1:]:
        graph.query(f"MATCH (n {{id: 'b'}}) CREATE (n)-[:{t}]->(n)")
    server = create_server(falkordb_connection, graph.name)
    graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", 20)  # the client reads its labels under it too
    try:
        got = {t: _call_tool(server, "related", {"node_id": "b", "edge_types": [t], "format": "json"}).structured_content
               for t in [*types, "CALL"]}
    finally:
        graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", -1)
    assert [t for t in got if "hint" in got[t]] == ["CALL"]
    assert set(types) <= set(got["CALL"]["hint"].split("it has: ")[1].split(", "))


@pytest.mark.parametrize("limit", [0, -1])
def test_related_refuses_a_limit_that_lists_nothing(falkordb_connection, graph, limit):
    _seed(graph)
    res = _call_tool(create_server(falkordb_connection, graph.name), "related", {"node_id": "b", "limit": limit})
    assert res.is_error and "limit must be a positive integer" in res.content[0].text


def test_get_entities_hydrates_ids(falkordb_connection, graph):
    # The hydrate step after a traversal returns ids: whole records for a list of ids, a chosen-fields
    # subset, and unknown ids reported in `missing` (input order preserved).
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    full = _call_tool(server, "get_entities", {"ids": ["a", "b"]}).structured_content
    assert {e["name"] for e in full["entities"]} == {"TransferEmployee", "LogChange"} and full["missing"] == []

    lean = _call_tool(server, "get_entities", {"ids": ["a", "nope"], "fields": ["name"]}).structured_content
    assert lean["entities"][0]["properties"] == {"name": "TransferEmployee"}
    assert lean["missing"] == ["nope"]


def test_get_schema_and_run_cypher(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")

    schema = _call_tool(server, "get_schema", {}).structured_content
    assert "Procedure" in {row["label"] for row in schema["node_labels"]}
    assert "CALLS" in {row["type"] for row in schema["edge_types"]}
    # the schema graph (meta-model): (Procedure)-[CALLS]->(Procedure), (Procedure)-[WRITES]->(Table)
    patterns = {(p["from"], p["type"], p["to"]) for p in schema["relationship_patterns"]}
    assert ("Procedure", "CALLS", "Procedure") in patterns
    assert ("Procedure", "WRITES", "Table") in patterns
    assert "name" in schema["properties_by_label"]["Procedure"]

    cy = _call_tool(server, "run_cypher", {"query": "MATCH (n:Table) RETURN n"}).structured_content
    assert {n["name"] for n in cy["nodes"]} == {"AUDIT_LOG"}


def test_missing_node_surfaces_as_a_tool_error_not_a_crash(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "related", {"node_id": "does-not-exist"})

    assert result.is_error is True
    assert "does-not-exist" in result.content[0].text


def test_invalid_direction_surfaces_as_a_tool_error(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "related", {"node_id": "a", "direction": "sideways"})

    assert result.is_error is True


# -- per-operation graph selection (an agent switches graphs at will) --------------------


def _seed_named(conn, name: str, proc: str):
    g = conn.select_graph(name)
    g.query("CREATE (:Procedure:Entity {id:'x', name:$n})", {"n": proc})  # :Entity, as the writer sets
    return g


def test_per_operation_graph_argument_targets_another_graph(falkordb_connection, graph):
    # Default graph holds one repo's data; a SECOND graph on the same instance holds another's.
    _seed(graph)  # default: TransferEmployee/LogChange
    other = _seed_named(falkordb_connection, f"{graph.name}_other", "OtherProc")
    try:
        server = create_server(falkordb_connection, graph.name)

        # No graph arg -> the default graph.
        here = _call_tool(server, "locate", {"format": "json", "name": "Transfer"}).structured_content
        assert here["graph"] == graph.name
        assert here["results"][0]["name"] == "TransferEmployee"

        # graph=<other> -> that graph, in the SAME session, no restart.
        there = _call_tool(server, "locate", {"format": "json", "name": "Other", "graph": other.name}).structured_content
        assert there["graph"] == other.name
        assert there["results"][0]["name"] == "OtherProc"

        # ...and the default is unchanged afterwards.
        assert _call_tool(server, "locate", {"format": "json", "name": "Transfer"}).structured_content["graph"] == graph.name
    finally:
        other.delete()


def test_use_graph_changes_the_session_default(falkordb_connection, graph):
    _seed(graph)
    other = _seed_named(falkordb_connection, f"{graph.name}_def", "OtherProc")
    try:
        server = create_server(falkordb_connection, graph.name, tools="all")

        switched = _call_tool(server, "use_graph", {"name": other.name}).structured_content
        assert switched["graph"] == other.name and switched["default"] is True

        # subsequent no-arg calls now hit `other`
        assert _call_tool(server, "locate", {"format": "json", "name": "Other"}).structured_content["results"][0]["name"] == "OtherProc"
        assert _call_tool(server, "list_graphs", {}).structured_content["current"] == other.name
    finally:
        other.delete()


def test_reading_an_unknown_graph_is_an_error_not_an_empty_result(falkordb_connection, graph):
    # A typo'd graph name must fail loudly rather than silently return "nothing here".
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "locate", {"format": "json", "name": "Transfer", "graph": "no-such-graph-xyz"})
    assert result.is_error is True
    assert "no-such-graph-xyz" in result.content[0].text


def test_use_graph_rejects_unknown_name(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)

    assert _call_tool(server, "use_graph", {"name": "nope-not-here"}).is_error is True


def test_auryn_status_on_empty_graph_hints_to_switch(falkordb_connection, graph):
    # The default graph is empty but others exist -> status must nudge toward list_graphs/use_graph
    # (the exact situation that stalled the audit: bound to the wrong, empty graph).
    server = create_server(falkordb_connection, graph.name, tools="all")  # graph seeded with nothing
    content = _call_tool(server, "auryn_status", {}).structured_content
    assert content["has_data"] is False
    assert "list_graphs" in content["hint"]


@pytest.mark.parametrize(("tool", "arguments"), [
    ("locate", {"name": "Transfer"}),  # the default compact-text form
    ("related", {"node_id": "Transfer"}),
    ("get_entities", {"ids": ["Transfer"]}),
    ("run_cypher", {"query": "MATCH (n) RETURN n"}),
])
def test_a_read_of_a_never_written_default_graph_says_how_to_build_it(falkordb_connection, graph, tool, arguments, monkeypatch):
    # A fresh install (or a FLUSHALL) leaves the session's graph key unwritten; FalkorDB then rejects a
    # read with "Invalid graph operation on empty key". The agent must get the empty-graph hint that
    # names the recovery step, not a raw Redis error it can't act on.
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)  # assert the agent-profile hint regardless of env
    server = create_server(falkordb_connection, graph.name)  # graph seeded with nothing
    result = _call_tool(server, tool, arguments)
    text = result.content[0].text
    assert result.is_error is True
    assert "empty key" not in text
    assert _call_tool(server, "auryn_status", {}).structured_content["hint"] in text
    assert "index_repository" in text  # the default profile hides list_graphs: build it instead


def test_a_symbol_named_empty_key_still_gets_its_real_not_found_error(falkordb_connection, graph, monkeypatch):
    # The empty-graph hint fires on FalkorDB's "Invalid graph operation on empty key" -- NOT on any error
    # whose text merely contains "empty key". On a POPULATED graph, looking up a symbol literally named
    # "empty key" must surface the real "no symbol" error, not be masked as "this graph holds no data".
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)
    result = _call_tool(server, "related", {"node_id": "empty key"})
    text = result.content[0].text
    assert result.is_error is True
    assert "holds no data" not in text  # not masked by the empty-graph hint
    assert "empty key" in text          # the real "no symbol 'empty key'" error survives


def test_index_into_a_new_graph_name_creates_it(falkordb_connection, graph, tmp_path):
    # A write to an unknown graph name creates it -- an agent can isolate a repo without a new server.
    root = tmp_path / "IsolatedRepo"
    _make_mixed_dir(root)
    new_name = f"{graph.name}_isolated"
    server = create_server(falkordb_connection, graph.name)
    try:
        content = _call_tool(server, "index_repository", {"path": str(root), "graph": new_name}).structured_content
        assert content["graph"] == new_name
        assert content["totals"]["nodes_added"] > 0
        # landed in the NEW graph...
        assert falkordb_connection.select_graph(new_name).query(
            "MATCH (c:Class {name:'Widget'}) RETURN c"
        ).result_set != []
        # ...and NOT in the default graph.
        assert graph.query("MATCH (c:Class {name:'Widget'}) RETURN c").result_set == []
    finally:
        falkordb_connection.select_graph(new_name).delete()


def test_index_tells_the_agent_about_missing_deep_tools(falkordb_connection, graph, tmp_path, monkeypatch):
    # Only the agent can put the question to the user, so the answer to its index call carries it.
    monkeypatch.setattr("auryn.core.deep_tools.for_agent", lambda root: {"ask_user": f"about {root}"})
    root = tmp_path / "Shop"
    _make_mixed_dir(root)
    server = create_server(falkordb_connection, graph.name)

    told = _call_tool(server, "index_repository", {"path": str(root)}).structured_content
    assert told["missing_tools"] == {"ask_user": f"about {root.resolve()}"}
    assert "missing_tools" not in _call_tool(server, "index_repository", {"path": str(root), "deep": "off"}).structured_content


def _make_mixed_repo(root):
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    (root / "src").mkdir(parents=True)
    (root / "src" / "Widget.cs").write_text("namespace A { public class Widget { public int Id {get;set;} } }")
    (root / "db").mkdir()
    (root / "db" / "hr.pkb").write_text(
        "CREATE OR REPLACE PACKAGE BODY hr IS PROCEDURE go IS BEGIN NULL; END; END hr;"
    )
    repo.index.add(["src/Widget.cs", "db/hr.pkb"])
    return repo.index.commit("init").hexsha


def test_ingest_repository_ingests_and_reports_per_language(falkordb_connection, graph, tmp_path):
    root = tmp_path / "MixedRepo"
    commit = _make_mixed_repo(root)
    server = create_server(falkordb_connection, graph.name, tools="all")

    result = _call_tool(server, "ingest_repository", {"repo_uri": str(root)})

    assert result.is_error is False
    content = result.structured_content
    assert content["graph"] == graph.name
    assert content["commit_sha"] == commit
    assert set(content["languages_ingested"]) == {"csharp", "plsql"}
    assert content["totals"]["nodes_added"] > 0
    # The write actually landed in this server's graph.
    assert graph.query("MATCH (c:Class {name:'Widget'}) RETURN c").result_set != []
    assert graph.query("MATCH (p:Procedure {name:'GO'}) RETURN p").result_set != []


def test_ingest_repository_bad_repo_surfaces_as_a_tool_error(falkordb_connection, graph, tmp_path):
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "ingest_repository", {"repo_uri": str(tmp_path / "does-not-exist")})

    assert result.is_error is True


@pytest.mark.parametrize("repo_uri", ["file:///etc", "http://example.com/a.git", "https://169.254.169.254/latest",
                                      "https://127.0.0.1/a.git", "https://[::1]/a.git", "ext::sh -c id"])
def test_ingest_repository_refuses_remotes_outside_the_policy(falkordb_connection, graph, tmp_path, monkeypatch,
                                                              repo_uri):
    """An agent's ingest clones only https/ssh remotes on public hosts (core/remote_guard.py)."""
    monkeypatch.setenv("AURYN_CACHE_HOME", str(tmp_path / "cache"))
    server = create_server(falkordb_connection, graph.name, tools="all")

    result = _call_tool(server, "ingest_repository", {"repo_uri": repo_uri})

    assert result.is_error is True
    assert "allowed" in str(result.content) or "resolves to" in str(result.content)
    assert not (tmp_path / "cache" / "repos").exists() or not any((tmp_path / "cache" / "repos").iterdir())


def test_ingest_repository_names_the_opt_in_for_an_internal_git_server(falkordb_connection, graph, tmp_path,
                                                                     monkeypatch):
    """A clone from a company's own git server (a private address) fails saying how to allow it."""
    import socket

    from auryn.core import remote_guard

    monkeypatch.setenv("AURYN_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv(remote_guard.ALLOW_PRIVATE_ENV, raising=False)
    monkeypatch.setattr(remote_guard.socket, "getaddrinfo", lambda host, port, *a, **k: (
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port))]))
    server = create_server(falkordb_connection, graph.name, tools="all")

    result = _call_tool(server, "ingest_repository", {"repo_uri": "https://git.corp.example/team/repo.git"})

    assert result.is_error is True
    assert "AURYN_GIT_ALLOW_PRIVATE_HOSTS=1" in str(result.content)


def _make_mixed_dir(root):
    """A plain directory (no git) spanning two ingestable languages."""
    (root / "src").mkdir(parents=True)
    (root / "src" / "Widget.cs").write_text("namespace A { public class Widget { public int Id {get;set;} } }")
    (root / "db").mkdir()
    (root / "db" / "hr.pkb").write_text(
        "CREATE OR REPLACE PACKAGE BODY hr IS PROCEDURE go IS BEGIN NULL; END; END hr;"
    )


def test_ingest_directory_ingests_and_reports_per_language(falkordb_connection, graph, tmp_path):
    root = tmp_path / "LocalMixed"
    _make_mixed_dir(root)
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "index_repository", {"path": str(root)})

    assert result.is_error is False
    content = result.structured_content
    assert content["graph"] == graph.name
    assert content["project_name"] == "LocalMixed"  # derived from the directory name
    assert set(content["languages_ingested"]) == {"csharp", "plsql"}
    assert content["totals"]["nodes_added"] > 0
    # The write actually landed in this server's graph.
    assert graph.query("MATCH (c:Class {name:'Widget'}) RETURN c").result_set != []
    assert graph.query("MATCH (p:Procedure {name:'GO'}) RETURN p").result_set != []


def test_index_repository_takes_its_turn_with_the_repos_syncs(falkordb_connection, graph, tmp_path, monkeypatch):
    """An agent's `index_repository` writes the project subgraph a commit hook's `auryn sync`
    writes too, so it ingests under the same per-repo lock (core/sync_lock.py) -- and, being an
    explicit request, never as the redundant one that steps aside."""
    import contextlib

    from auryn.core import ingest
    from auryn.core.project import resolve_project_root

    root = tmp_path / "LocalMixed"
    _make_mixed_dir(root)
    events = []

    @contextlib.contextmanager
    def recorded(local_dir, *, queue_one=True):
        events.append(("lock", local_dir, queue_one))
        yield True
        events.append("unlock")

    real_ingest = ingest.ingest_directory
    monkeypatch.setattr("auryn.mcp.server.sync_lock", recorded)
    monkeypatch.setattr(ingest, "ingest_directory", lambda *a, **k: events.append("ingest") or real_ingest(*a, **k))

    result = _call_tool(create_server(falkordb_connection, graph.name), "index_repository", {"path": str(root)})

    assert result.is_error is False
    assert events == [("lock", resolve_project_root(str(root)), False), "ingest", "unlock"]


def test_index_repository_embeds_after_releasing_the_lock(falkordb_connection, graph, tmp_path, monkeypatch):
    """The vector pass is inline on an ad-hoc `--host` server and can be slow, so it runs only once
    the per-repo lock is released (#910) -- with the server's embed mode, which the ingest itself
    also still gets (it steers the git-info and deepen decisions)."""
    import contextlib
    from types import SimpleNamespace

    from auryn.core import ingest

    events = []

    @contextlib.contextmanager
    def recorded(local_dir, *, queue_one=True):
        events.append("lock")
        yield True
        events.append("unlock")

    monkeypatch.setattr("auryn.mcp.server.sync_lock", recorded)
    monkeypatch.setattr(ingest, "ingest_directory", lambda *a, **k: events.append(
        ("ingest", k["embed"], k.get("defer_embed"))) or SimpleNamespace(to_dict=dict))
    monkeypatch.setattr(ingest, "embed_after_ingest", lambda w, deep, embed=None: events.append(("embed", deep, embed)))
    monkeypatch.setattr("auryn.mcp.server.lifecycle.wire_trigger", lambda *a, **k: None)

    server = create_server(falkordb_connection, graph.name, embed="inline")
    result = _call_tool(server, "index_repository", {"path": str(tmp_path)})

    assert result.is_error is False
    assert events == ["lock", ("ingest", "inline", True), "unlock", ("embed", "inline", "inline")]


def test_index_repository_keeps_the_lock_until_a_background_deep_pass_is_done(falkordb_connection, graph, tmp_path, monkeypatch):
    """With `deep="background"` the tool answers on the fast graph while a thread still deepens it.
    That thread writes the same project subgraph, so the lock outlives the call: it is released
    only once this call's deep pass is done -- not held for another repo's that is still running."""
    import contextlib
    import threading
    from types import SimpleNamespace

    from auryn.core import ingest

    unlocked, mine_done, other_done = threading.Event(), threading.Event(), threading.Event()

    @contextlib.contextmanager
    def recorded(local_dir, *, queue_one=True):
        yield True
        unlocked.set()

    def deep_pass(done):  # a background deep pass, tracked the way ingest._spawn_deep tracks one
        thread = threading.Thread(target=done.wait, args=(30,), daemon=True)
        thread.start()
        ingest._deep_threads.append(thread)

    monkeypatch.setattr(ingest, "_deep_threads", [])
    monkeypatch.setattr("auryn.mcp.server.sync_lock", recorded)
    monkeypatch.setattr(ingest, "ingest_directory", lambda *a, **k: deep_pass(mine_done) or SimpleNamespace(to_dict=dict))
    deep_pass(other_done)  # another repo's, started by an earlier call

    result = _call_tool(
        create_server(falkordb_connection, graph.name), "index_repository", {"path": str(tmp_path), "deep": "background"}
    )

    assert result.is_error is False
    assert not unlocked.is_set()  # the tool has answered; its deep pass is still running, the lock still held
    mine_done.set()
    assert unlocked.wait(timeout=5)  # released with its own pass, while the other repo's goes on
    other_done.set()


def test_index_repository_bad_path_surfaces_as_a_tool_error(falkordb_connection, graph, tmp_path):
    server = create_server(falkordb_connection, graph.name)

    result = _call_tool(server, "index_repository", {"path": str(tmp_path / "does-not-exist")})

    assert result.is_error is True


def test_mcp_ingest_wires_resync_trigger_like_the_cli(falkordb_connection, graph, tmp_path):
    # Parity: an MCP index must have the SAME effects as a CLI ingest -- register the repo and set
    # up the install-time resync trigger (default: commit -> git hook), not just write the graph.
    from auryn.core import hooks
    from auryn.core.app_config import get_repo
    from auryn.core.project import resolve_project_root

    root = tmp_path / "HookRepo"
    _make_mixed_repo(root)  # a real git repo
    server = create_server(falkordb_connection, graph.name)

    content = _call_tool(server, "index_repository", {"path": str(root)}).structured_content

    # reported back on the tool result...
    assert content["resync"] == {"registered": True, "trigger": "commit", "hooks_installed": True}
    # ...and actually done: the git hook is on disk and the repo is registered to THIS graph.
    local_dir = str(resolve_project_root(str(root)))
    assert hooks.is_installed(local_dir)
    reg = get_repo(local_dir)
    assert reg is not None and reg.graph_name == graph.name


def test_deepening_note_while_a_project_is_shallow(falkordb_connection, graph):
    # With deep async-by-default, a just-indexed graph can be at depth="fast"; call-resolution tools
    # and auryn_status must surface a `deepening` note so an agent knows precise call edges may be
    # missing -- and it must disappear once the deep pass lands (depth="deep").
    graph.query(
        "CREATE (p:Project {id:'py://demo', name:'demo', depth:'fast'}), "
        "(a:Function {id:'a', name:'caller'}), (b:Function {id:'b', name:'helper'}) "
        "CREATE (a)-[:CALLS]->(b)"
    )
    server = create_server(falkordb_connection, graph.name)

    wc = _call_tool(server, "related", {"node_id": "b", "direction": "in", "format": "json"}).structured_content
    assert wc["deepening"]["depth"] == "fast" and "demo" in wc["deepening"]["projects"]
    assert "deepening" in _call_tool(server, "auryn_status", {}).structured_content

    graph.query("MATCH (p:Project {id:'py://demo'}) SET p.depth = 'deep'")
    assert "deepening" not in _call_tool(server, "related", {"node_id": "b", "direction": "in", "format": "json"}).structured_content
    assert "deepening" not in _call_tool(server, "auryn_status", {}).structured_content


def test_deepening_note_says_why_a_deep_pass_cannot_run(falkordb_connection, graph):
    # A deep pass whose tool is missing leaves the project at "fast" for good: the note must say why
    # (so the agent can tell the user what to install) and must not send it polling for "deep".
    graph.query(
        "CREATE (:Project {id:'rust://demo', name:'demo', depth:'fast', commit_sha:'a1', "
        "deep_unavailable:'rust-analyzer not found on PATH', deep_unavailable_sha:'a1'}), "
        "(a:Function {id:'a', name:'caller'}), (b:Function {id:'b', name:'helper'}) "
        "CREATE (a)-[:CALLS]->(b)"
    )
    server = create_server(falkordb_connection, graph.name)

    note = _call_tool(server, "auryn_status", {}).structured_content["deepening"]
    assert note["deep_unavailable"] == {"rust://demo": "rust-analyzer not found on PATH"}
    assert "poll auryn_status" not in note["note"] and "final depth" in note["note"]

    # A second shallow project with no recorded reason may still have a pass landing: poll again.
    graph.query("CREATE (:Project {id:'py://demo', name:'demo', depth:'fast'})")
    note = _call_tool(server, "auryn_status", {}).structured_content["deepening"]
    assert "poll auryn_status" in note["note"] and note["deep_unavailable"] == {"rust://demo": "rust-analyzer not found on PATH"}

    # Once deep lands the stale reason is ignored with the rest of the note.
    graph.query("MATCH (p:Project) SET p.depth = 'deep'")
    assert "deepening" not in _call_tool(server, "auryn_status", {}).structured_content


def test_a_reason_from_an_earlier_commit_keeps_the_poll_wording(falkordb_connection, graph):
    # The deep pass failed at commit A; the tool was then installed and the project re-indexed at B,
    # whose fast pass landed while its deep pass runs async. A's reason says nothing about B's pass, so
    # the note must keep asking to poll rather than declare 'fast' final.
    graph.query(
        "CREATE (:Project {id:'rust://demo', name:'demo', depth:'fast', commit_sha:'b2', "
        "deep_unavailable:'rust-analyzer not found on PATH', deep_unavailable_sha:'a1'}), "
        "(a:Function {id:'a', name:'caller'}), (b:Function {id:'b', name:'helper'}) "
        "CREATE (a)-[:CALLS]->(b)"
    )
    server = create_server(falkordb_connection, graph.name)
    note = _call_tool(server, "auryn_status", {}).structured_content["deepening"]
    assert "poll auryn_status" in note["note"] and "final depth until" not in note["note"]
    assert "deep_unavailable" not in note

    # B's own deep pass fails too: now it's final, with B's reason.
    GraphWriter(graph).record_deep_unavailable("rust://demo", "rust-analyzer component missing", "b2")
    note = _call_tool(server, "auryn_status", {}).structured_content["deepening"]
    assert note["deep_unavailable"] == {"rust://demo": "rust-analyzer component missing"}
    assert "poll auryn_status" not in note["note"]


# -- agent-evidence design §2/§4: tool profile, definition size, compact get_context ---------------

_AGENT_TOOLS = {
    "auryn_status", "index_repository", "locate", "search_code",
    "related", "path_between", "get_entities", "get_schema", "run_cypher",
}

# Characters of tool descriptions + input schemas + INSTRUCTIONS for all 16 tools BEFORE the
# agent-evidence change (measured 2026-11-18). The default profile must send under half of it.
_BASELINE_DEFINITION_CHARS = 18590


def _definition_chars(server) -> int:
    import json

    from auryn.mcp.server import INSTRUCTIONS

    async def run():
        async with Client(server) as client:
            return await client.list_tools()

    tools = asyncio.run(run()).tools
    return sum(len(t.description or "") + len(json.dumps(t.input_schema)) for t in tools) + len(INSTRUCTIONS)


def test_default_profile_exposes_only_the_agent_tools(falkordb_connection, graph, monkeypatch):
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)
    _seed(graph)
    assert _list_tool_names(create_server(falkordb_connection, graph.name)) == _AGENT_TOOLS


def test_env_all_exposes_every_tool(falkordb_connection, graph, monkeypatch):
    monkeypatch.setenv("AURYN_MCP_TOOLS", "all")
    _seed(graph)
    names = _list_tool_names(create_server(falkordb_connection, graph.name))
    assert names == _AGENT_TOOLS | {
        "list_graphs", "use_graph", "ingest_repository", "impact_of_diff", "ask", "reachable_cves"}


def test_unknown_profile_is_rejected(falkordb_connection, graph, monkeypatch):
    monkeypatch.setenv("AURYN_MCP_TOOLS", "everything")
    with pytest.raises(ValueError, match="AURYN_MCP_TOOLS"):
        create_server(falkordb_connection, graph.name)


def test_hidden_tool_cannot_be_called(falkordb_connection, graph, monkeypatch):
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)
    _seed(graph)
    # `ask` is an EXTRA tool (only under AURYN_MCP_TOOLS=all), so it isn't callable by default
    result = _call_tool(create_server(falkordb_connection, graph.name), "ask", {"query": "who calls a"})
    assert result.is_error is True


def test_default_definitions_are_under_half_the_old_size(falkordb_connection, graph, monkeypatch):
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)
    _seed(graph)
    assert _definition_chars(create_server(falkordb_connection, graph.name)) < _BASELINE_DEFINITION_CHARS / 2


def test_empty_graph_hint_never_points_at_a_hidden_tool(falkordb_connection, graph, monkeypatch):
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)
    graph.query("CREATE (:Tmp {id: 'x'})")
    graph.query("MATCH (n:Tmp) DELETE n")
    result = _call_tool(create_server(falkordb_connection, graph.name), "auryn_status", {})
    hint = result.structured_content.get("hint", "")
    assert "list_graphs" not in hint and "use_graph" not in hint




def test_reachable_cves_separates_unknown_from_filtered_unreachable(falkordb_connection, graph, monkeypatch, tmp_path):
    # One CVE with no call mapping (Maven -> unknown) and one whose package nothing calls (PyPI ->
    # unreachable, since `main` is a real entrypoint): the two counts must not be swapped or merged.
    import auryn.core.osv as osv_mod
    import auryn.core.sbom as sbom_mod

    graph.query("CREATE (:Function {id:'python://app.main', name:'main'})")
    deps = [sbom_mod.Dependency("PyPI", "leftpad", "1.0", "m"), sbom_mod.Dependency("Maven", "org.x:y", "1.0", "m")]
    vulns = [osv_mod.Vuln(d, f"OSV-{d.name}", f"CVE-{d.name}", "", "HIGH", None, []) for d in deps]
    monkeypatch.setattr(sbom_mod, "read_sbom", lambda root, errors=None: deps)
    monkeypatch.setattr(osv_mod, "query_vulns", lambda d, errors=None: vulns)
    server = create_server(falkordb_connection, graph.name, tools="all")

    out = _call_tool(server, "reachable_cves", {"path": str(tmp_path), "graph": graph.name}).structured_content
    assert (out["reachable_count"], out["unknown_count"], out["filtered_unreachable"]) == (0, 1, 1)
    assert [u["package"] for u in out["unknown"]] == ["org.x:y"]
    assert out["unknown"][0]["reason"].startswith("no call mapping for the Maven ecosystem")


def test_reachable_cves_with_no_manifests_keeps_the_response_shape(falkordb_connection, graph, monkeypatch, tmp_path):
    import auryn.core.sbom as sbom_mod

    graph.query("CREATE (:Function {id:'python://app.main', name:'main'})")
    monkeypatch.setattr(sbom_mod, "read_sbom", lambda root, errors=None: [])
    server = create_server(falkordb_connection, graph.name, tools="all")
    out = _call_tool(server, "reachable_cves", {"path": str(tmp_path), "graph": graph.name}).structured_content
    assert (out["unknown_count"], out["filtered_unreachable"], out["unknown"]) == (0, 0, [])


def test_reachable_cves_with_only_unreadable_manifests_is_incomplete(falkordb_connection, graph, monkeypatch, tmp_path):
    import auryn.core.sbom as sbom_mod

    def _read(root, errors=None):
        errors.append("package-lock.json: invalid JSON")
        return []

    graph.query("CREATE (:Function {id:'python://app.main', name:'main'})")
    monkeypatch.setattr(sbom_mod, "read_sbom", _read)
    server = create_server(falkordb_connection, graph.name, tools="all")
    out = _call_tool(server, "reachable_cves", {"path": str(tmp_path), "graph": graph.name}).structured_content
    assert out["incomplete"] is True and "invalid JSON" in out["warning"]


def test_deepening_scopes_compact_answers_and_solution_qualified_ids(falkordb_connection, graph):
    graph.query(
        "CREATE (:Project {id:'go://demo', name:'Go', depth:'deep'}), "
        "(:Project {id:'ts://demo', name:'TS', depth:'fast'}), "
        "(:Project {id:'csharp://Solution/Library', name:'CSharp', depth:'fast'}), "
        "(:Function {id:'go://demo/pkg/run', name:'runGo'}), "
        "(:Function {id:'csharp://Solution/Library/file/Run.cs', name:'runCs'})"
    )
    server = create_server(falkordb_connection, graph.name, tools="all")
    assert "'fast' depth" not in _call_tool(server, "locate", {"name": "runGo"}).content[0].text
    assert "'fast' depth" not in _call_tool(server, "ask", {"query": "runGo"}).content[0].text

    compact = _call_tool(server, "locate", {"name": "runCs"}).content[0].text
    assert "CSharp still at 'fast' depth" in compact
    assert "TS still at" not in compact
    note = _call_tool(server, "related", {"node_id": "runCs", "format": "json"}).structured_content["deepening"]
    assert note["projects"] == ["CSharp"]
    assert note["project_ids"] == ["csharp://Solution/Library"]


def test_deepening_keeps_shallow_projects_observed_during_traversal(
    falkordb_connection, graph, monkeypatch,
):
    from auryn.core import graph_queries as gq

    graph.query(
        "CREATE (:Project {id:'go://demo', name:'Go', depth:'fast'}), "
        "(:Project {id:'ts://demo', name:'TS', depth:'fast'}), "
        "(:Project {id:'rust://demo', name:'Rust', depth:'fast'}), "
        "(a:Function {id:'go://demo/pkg/run', name:'runGo'}), "
        "(b:Function {id:'ts://demo/pkg/call', name:'callTs'}) "
        "CREATE (a)-[:CALLS]->(b)"
    )
    original = gq.related_uses  # what a blank `edge_types` runs

    def related(*args, **kwargs):
        out = original(*args, **kwargs)
        graph.query("MATCH (p:Project {id:'go://demo'}) SET p.depth = 'deep'")
        return out

    monkeypatch.setattr(gq, "related_uses", related)
    server = create_server(falkordb_connection, graph.name)
    note = _call_tool(server, "related", {"node_id": "runGo", "direction": "out", "format": "json"}).structured_content["deepening"]
    assert note["projects"] == ["Go", "TS"]
    assert note["project_ids"] == ["go://demo", "ts://demo"]


def test_deepening_owns_ids_that_extend_the_project_id_with_a_dot(falkordb_connection, graph):
    # Global-namespace C++ / C# symbols hang directly off the Project id with a '.', no '/'.
    graph.query(
        "CREATE (:Project {id:'go://demo', name:'Go', depth:'deep'}), "
        "(:Project {id:'cpp://demo', name:'Cpp', depth:'fast'}), "
        "(:Function {id:'cpp://demo.func.main()', name:'main'})"
    )
    server = create_server(falkordb_connection, graph.name, tools="all")
    note = _call_tool(server, "related", {"node_id": "main", "format": "json"}).structured_content["deepening"]
    assert note["project_ids"] == ["cpp://demo"]
    assert "Cpp still at 'fast' depth" in _call_tool(server, "ask", {"query": "main"}).content[0].text


def test_deepening_counts_compact_rows_the_budget_summarised(falkordb_connection, graph):
    # Go callers fill the budget; the TS caller ranks last and is only counted in the "+N more"
    # tail -- the answer still rests on it, so its fast project warns.
    graph.query(
        "CREATE (:Project {id:'go://demo', name:'Go', depth:'deep'}), "
        "(:Project {id:'ts://demo', name:'TS', depth:'fast'}), "
        "(a:Function {id:'go://demo/pkg/run', name:'runGo', path:'pkg/run.go', line:1}), "
        "(t:Function {id:'ts://demo/web/call', name:'callTs', path:'zz/call.ts', line:1}) "
        "CREATE (t)-[:CALLS]->(a) "
        "WITH a UNWIND range(1, 40) AS i "
        "CREATE (:Function {id:'go://demo/pkg/c' + toString(i), name:'caller' + toString(i), "
        "path:'pkg/callers.go', line:i})-[:CALLS]->(a)"
    )
    server = create_server(falkordb_connection, graph.name, tools="all")
    text = _call_tool(server, "ask", {"query": "who calls runGo", "budget": 1}).content[0].text
    assert "callTs" not in text and "more" in text
    assert "TS still at 'fast' depth" in text


def test_deepening_unscoped_when_an_answer_names_no_node(falkordb_connection, graph):
    graph.query("CREATE (:Project {id:'ts://demo', name:'TS', depth:'fast'})")
    server = create_server(falkordb_connection, graph.name, tools="all")
    assert "TS still at 'fast' depth" in _call_tool(server, "ask", {"query": "zzz_nothing_here"}).content[0].text


def test_deepening_catches_a_project_downgraded_during_traversal(falkordb_connection, graph, monkeypatch):
    from auryn.core import graph_queries as gq

    graph.query(
        "CREATE (:Project {id:'go://demo', name:'Go', depth:'deep'}), "
        "(:Project {id:'ts://demo', name:'TS', depth:'deep'}), "
        "(:Function {id:'go://demo/pkg/run', name:'runGo'})"
    )
    original = gq.related_uses  # what a blank `edge_types` runs

    def related(*args, **kwargs):  # a concurrent fast resync lands mid-read
        out = original(*args, **kwargs)
        graph.query("MATCH (p:Project) SET p.depth = 'fast'")
        return out

    monkeypatch.setattr(gq, "related_uses", related)
    server = create_server(falkordb_connection, graph.name)
    note = _call_tool(server, "related", {"node_id": "runGo", "format": "json"}).structured_content["deepening"]
    assert note["project_ids"] == ["go://demo"]


def test_deepening_owns_ids_embedded_in_a_synthesized_id(falkordb_connection, graph):
    # A route endpoint's id embeds its handler's (`pyapi://python://demo/...#GET:/items`): the
    # handler's fast project still owns it, while a fast sibling project stays out of the note.
    graph.query(
        "CREATE (:Project {id:'python://demo', name:'Py', depth:'fast'}), "
        "(:Project {id:'ts://demo', name:'TS', depth:'fast'}), "
        "(:APIEndpoint {id:'pyapi://python://demo/m/app.func.items()#GET:/items', name:'GET /items'})"
    )
    server = create_server(falkordb_connection, graph.name, tools="all")
    note = _call_tool(server, "related", {"node_id": "GET /items", "format": "json"}).structured_content["deepening"]
    assert note["project_ids"] == ["python://demo"]


def _error_text(result) -> str:
    assert result.is_error is True
    return " ".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def test_a_tool_error_message_reaches_the_agent(falkordb_connection, graph):
    # Since mcp 2.1 a tool exception other than ToolError reaches the client as a bare
    # "Error executing tool X". Auryn's messages say how to recover, so they must get through.
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")

    missing = _call_tool(server, "path_between", {"from_id": "a", "to_id": "no-such-id"})
    assert "no symbol 'no-such-id'" in _error_text(missing) and "locate(" in _error_text(missing)

    from redis.exceptions import ResponseError

    with pytest.raises(ResponseError) as direct:
        graph.ro_query("MATCH (n RETURN n")
    bad_cypher = _call_tool(server, "run_cypher", {"query": "MATCH (n RETURN n"})
    assert str(direct.value) in _error_text(bad_cypher)  # FalkorDB's own diagnostic, word for word


def test_an_unexpected_tool_failure_keeps_its_type_and_message(falkordb_connection, graph, monkeypatch):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")

    def boom(*args, **kwargs):
        raise RuntimeError("the backend went away")

    monkeypatch.setattr(gq, "graph_schema", boom)
    text = _error_text(_call_tool(server, "get_schema", {}))
    assert "RuntimeError: the backend went away" in text


def test_tools_answer_about_the_code_a_heading_is_named_after(falkordb_connection, graph):
    """API docs name a heading after the symbol ("### Ledger.post"), and many pages may share one ("## config").
    Every tool that takes a name still answers about the code; the section is there by its id."""
    graph.query(
        """
        CREATE (m:Module:Entity {id:'m', name:'billing', qualified_name:'app.billing', file_path:'app/billing.py'}),
               (c:Class:Entity {id:'c', name:'Ledger', qualified_name:'app.billing.Ledger', line_start:1}),
               (p:Method:Entity {id:'p', name:'post', qualified_name:'app.billing.Ledger.post', line_start:2}),
               (f:Function:Entity {id:'f', name:'config', qualified_name:'app.billing.config', line_start:9}),
               (s:Section:Entity {id:'docs://demo/doc/api.md#ledgerpost', name:'Ledger.post', path:'docs/api.md'}),
               (l:Section:Entity {id:'docs://demo/doc/api.md#ledger', name:'ledger', path:'docs/api.md'}),
               (m)-[:HAS_CLASS]->(c), (c)-[:HAS_METHOD]->(p), (m)-[:HAS_FUNCTION]->(f), (f)-[:CALLS]->(p)
        """
    )
    graph.query("UNWIND range(1, $n) AS i CREATE (:Section:Entity {id: 'docs://demo/doc/' + toString(i) + '.md#config', "
                "name: 'config', path: 'docs/' + toString(i) + '.md'})", {"n": 120})
    server = create_server(falkordb_connection, graph.name, tools="all")

    def answer(tool, **arguments):
        return _call_tool(server, tool, arguments)

    for name, node_id in (("Ledger.post", "p"), ("ledger", "c"), ("config", "f")):
        related = answer("related", node_id=name, format="json").structured_content
        assert related == answer("related", node_id=node_id, format="json").structured_content, name
    path = answer("path_between", from_id="config", to_id="Ledger.post").structured_content
    assert path == answer("path_between", from_id="f", to_id="p").structured_content
    assert "ambiguous" not in path
    found = answer("locate", name="config", format="json", limit=5).structured_content
    assert found["results"][0]["id"] == "f"
    text = answer("locate", name="config", limit=1).content[0].text
    assert "app/billing.py" in text and "id=" not in text  # `config` picks the function, whatever the headings
    assert answer("ask", query="who calls Ledger.post").content[0].text.startswith("callers of app.billing.Ledger.post")
    section = "docs://demo/doc/api.md#ledgerpost"
    assert section in answer("get_entities", ids=[section]).content[0].text
    assert "ambiguous" not in answer("related", node_id=section, format="json").structured_content


@pytest.mark.parametrize(("second", "hint"), [
    # two candidates the name can't tell apart: only the id settles it
    ("", "call again with one candidate's id (a qualified_name here names more than one)"),
    (", qualified_name: 'pkg.b.save'", "call again with one candidate's id or qualified_name"),
])
def test_ambiguity_hint_offers_only_a_retry_that_works(falkordb_connection, graph, second, hint):
    # Regression: the hint always offered qualified_name, which falls back to the bare name.
    first = ", qualified_name: 'pkg.a.save'" if second else ""
    graph.query(f"CREATE (:Function:Entity {{id: 'a', name: 'save'{first}}}), "
                f"(:Function:Entity {{id: 'b', name: 'save'{second}}})")
    server = create_server(falkordb_connection, graph.name)
    got = _call_tool(server, "path_between", {"from_id": "save", "to_id": "a"}).structured_content
    assert got["hint"] == hint
    retry = "qualified_name" if second else "id"
    for candidate in got["candidates"]:
        again = _call_tool(server, "path_between", {"from_id": candidate[retry], "to_id": "a"}).structured_content
        assert "ambiguous" not in again
