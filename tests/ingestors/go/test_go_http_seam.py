"""Unit tests for the Go ingestor's participation in the cross-language HTTP seam (ADR 0006):
server routes -> a route-keyed `APIEndpoint` the handler `EXPOSES_ENDPOINT`, and HTTP client calls
-> a `CALLS_API` placeholder every caller of that route+verb converges on (keyed via core.http_seam,
so a Go caller and a TS/C# handler agree). No new edge/node types -- only APIEndpoint/CALLS_API/
EXPOSES_ENDPOINT, same as the other languages."""

from __future__ import annotations

from auryn.core import http_seam
from auryn.ingestors.go import resolution
from auryn.ingestors.go.file_parser import parse_source
from auryn.ingestors.go.ids import project_id

_PROJ = project_id("demo")


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    nodes = [i for i in items if type(i).__name__ == "GraphNode"]
    edges = [i for i in items if type(i).__name__ == "GraphEdge"]
    return nodes, edges


def _endpoint(nodes, method, route):
    eid = http_seam.endpoint_placeholder_key(method, route)
    return next((n for n in nodes if n.label == "APIEndpoint" and n.key["id"] == eid), None)


def _exposes(edges):
    return {(e.to_key["id"]) for e in edges if e.rel_type == "EXPOSES_ENDPOINT"}


def _calls_api(edges):
    return {(e.to_key["id"]) for e in edges if e.rel_type == "CALLS_API"}


# -- server routes ---------------------------------------------------------------------------

def test_net_http_handlefunc_route_and_handler():
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "import \"net/http\"\n"
        "func home(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup() { http.HandleFunc(\"/home\", home) }\n"
    )})
    ep = _endpoint(nodes, "ANY", "/home")
    assert ep is not None and ep.properties["route"] == "/home"
    assert "resolved" not in ep.properties  # a declaration -- the stitch sets resolved
    assert http_seam.endpoint_placeholder_key("ANY", "/home") in _exposes(edges)


def test_gin_verb_route():
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "func ListProducts(c *Ctx) {}\n"
        "func setup(r *Engine) { r.GET(\"/products\", ListProducts) }\n"
    )})
    assert _endpoint(nodes, "GET", "/products") is not None
    assert http_seam.endpoint_placeholder_key("GET", "/products") in _exposes(edges)


def test_chi_titlecase_verb():
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(c *Ctx) {}\nfunc setup(r *Mux) { r.Post(\"/orders\", h) }\n"
    )})
    assert _endpoint(nodes, "POST", "/orders") is not None  # chi `Post` -> POST


def test_concatenated_route_keeps_literal_part():
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(c *Ctx) {}\n"
        "func setup(r *Engine) { base := \"\"; r.GET(base+\"/product/{id}\", h) }\n"
    )})
    assert _endpoint(nodes, "GET", "/product/{id}") is not None


def test_handler_on_a_local_var_receiver_resolves():
    # `svc := new(Server); r.GET(p, svc.Handle)` -- the local-var type lets EXPOSES_ENDPOINT land.
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "type Server struct {}\n"
        "func (s *Server) Handle(c *Ctx) {}\n"
        "func setup(r *Engine) { svc := new(Server); r.GET(\"/x\", svc.Handle) }\n"
    )})
    assert http_seam.endpoint_placeholder_key("GET", "/x") in _exposes(edges)


def test_dynamic_route_is_not_guessed():
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(c *Ctx) {}\nfunc setup(r *Engine, p string) { r.GET(p, h) }\n"
    )})
    assert not [n for n in nodes if n.label == "APIEndpoint"]


# -- client calls ----------------------------------------------------------------------------

def test_http_get_client_call_materializes_placeholder():
    nodes, edges = _resolve({"c.go": (
        "package app\nimport \"net/http\"\n"
        "func fetch() { http.Get(\"/api/items\") }\n"
    )})
    ep = _endpoint(nodes, "GET", "/api/items")
    assert ep is not None and ep.properties["resolved"] is False and ep.properties["provenance"] == "http-derived"
    assert http_seam.endpoint_placeholder_key("GET", "/api/items") in _calls_api(edges)


def test_newrequest_method_and_url():
    nodes, edges = _resolve({"c.go": (
        "package app\nimport \"net/http\"\n"
        "func fetch() { http.NewRequest(\"POST\", \"/api/pay\", nil) }\n"
    )})
    assert _endpoint(nodes, "POST", "/api/pay") is not None
    assert http_seam.endpoint_placeholder_key("POST", "/api/pay") in _calls_api(edges)


def test_newrequest_with_http_method_constant():
    nodes, _ = _resolve({"c.go": (
        "package app\nimport \"net/http\"\n"
        "func fetch() { http.NewRequestWithContext(ctx, http.MethodPut, \"/api/x\", nil) }\n"
    )})
    assert _endpoint(nodes, "PUT", "/api/x") is not None  # http.MethodPut -> PUT, ctx skipped


def test_caller_and_handler_converge_on_one_endpoint():
    # A Go client GET and a Go handler of the same route+verb land on ONE route-keyed node.
    nodes, edges = _resolve({
        "server.go": "package app\nfunc h(c *Ctx) {}\nfunc setup(r *Engine) { r.GET(\"/api/x\", h) }\n",
        "client.go": "package app\nimport \"net/http\"\nfunc call() { http.Get(\"/api/x\") }\n",
    })
    eps = [n for n in nodes if n.label == "APIEndpoint"]
    assert len(eps) == 1  # merged -- one node, both CALLS_API and EXPOSES_ENDPOINT point at it
    eid = http_seam.endpoint_placeholder_key("GET", "/api/x")
    assert eid in _calls_api(edges) and eid in _exposes(edges)
