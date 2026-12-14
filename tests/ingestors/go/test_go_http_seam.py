"""Unit tests for the Go ingestor's participation in the cross-language HTTP seam (ADR 0006):
server routes -> a route-keyed `APIEndpoint` the handler `EXPOSES_ENDPOINT`, and HTTP client calls
-> a `CALLS_API` placeholder every caller of that route+verb converges on (keyed via core.http_seam,
so a Go caller and a TS/C# handler agree). No new edge/node types -- only APIEndpoint/CALLS_API/
EXPOSES_ENDPOINT, same as the other languages."""

from __future__ import annotations

from auryn.core import http_seam
from auryn.core.incremental_scoped import ChangeSet
from auryn.ingestors.go import resolution
from auryn.ingestors.go.file_parser import parse_source
from auryn.ingestors.go.ids import project_id
from auryn.ingestors.go.incremental import _routing_change_forces_full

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


def _exposer_of(edges, endpoint_id):
    """The FROM id of the EXPOSES_ENDPOINT edge landing on `endpoint_id` -- i.e. the resolved handler."""
    return next((e.from_key["id"] for e in edges
                 if e.rel_type == "EXPOSES_ENDPOINT" and e.to_key["id"] == endpoint_id), None)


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


def test_gorilla_subrouter_prefix_is_prepended():
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup(r *mux.Router) {\n"
        "  api := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  api.HandleFunc(\"/login\", h).Methods(\"POST\")\n"
        "}\n"
    )})
    assert _endpoint(nodes, "ANY", "/api/v2/login") is not None  # subrouter prefix reconstructed
    assert _endpoint(nodes, "ANY", "/login") is None  # the bare, unprefixed route must not survive


def test_nested_subrouter_prefix_composes():
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup(r *mux.Router) {\n"
        "  api := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  boards := api.PathPrefix(\"/boards\").Subrouter()\n"
        "  boards.HandleFunc(\"/list\", h).Methods(\"GET\")\n"
        "}\n"
    )})
    assert _endpoint(nodes, "ANY", "/api/v2/boards/list") is not None


def test_gin_group_prefix_is_prepended():
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(c *Ctx) {}\n"
        "func setup(r *Engine) {\n"
        "  v2 := r.Group(\"/api/v2\")\n"
        "  v2.GET(\"/products\", h)\n"
        "}\n"
    )})
    assert _endpoint(nodes, "GET", "/api/v2/products") is not None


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


# -- middleware-wrapped handlers (the dominant real-world idiom) -----------------------------

def test_middleware_wrapped_handler_route_is_captured_and_unwrapped():
    # `r.HandleFunc(path, a.sessionRequired(a.handleX))` -- the handler arg is a middleware *call*;
    # the route must still be captured AND EXPOSES_ENDPOINT must land on the REAL nested handler.
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "type API struct{}\n"
        "func (a *API) sessionRequired(h http.HandlerFunc) http.HandlerFunc { return h }\n"
        "func (a *API) handleCreateBoard(w http.ResponseWriter, r *http.Request) {}\n"
        "func (a *API) setup(r *mux.Router) {\n"
        "  r.HandleFunc(\"/boards\", a.sessionRequired(a.handleCreateBoard)).Methods(\"POST\")\n"
        "}\n"
    )})
    ep = _endpoint(nodes, "ANY", "/boards")
    assert ep is not None                                                  # captured through the wrapper
    exposer = _exposer_of(edges, ep.key["id"])
    assert exposer is not None and "method.handleCreateBoard(" in exposer  # the real handler...
    assert "sessionRequired" not in exposer                                # ...not the middleware


def test_middleware_wrapper_with_trailing_args_unwraps_first_handler():
    # `a.attachSession(a.handleGetBoard, false)` -- handler is the first arg, a trailing flag follows.
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "type API struct{}\n"
        "func (a *API) attachSession(h http.HandlerFunc, b bool) http.HandlerFunc { return h }\n"
        "func (a *API) handleGetBoard(w http.ResponseWriter, r *http.Request) {}\n"
        "func (a *API) setup(r *mux.Router) {\n"
        "  r.HandleFunc(\"/boards/x\", a.attachSession(a.handleGetBoard, false)).Methods(\"GET\")\n"
        "}\n"
    )})
    ep = _endpoint(nodes, "ANY", "/boards/x")
    assert ep is not None
    assert "method.handleGetBoard(" in (_exposer_of(edges, ep.key["id"]) or "")


def test_wrapper_with_leading_config_arg_binds_the_method_ref_not_the_config():
    # `auth.Require(policy, a.handleX)` -- the handler is NOT the first arg; unwrap must prefer the
    # method-ref/closure over a bare leading identifier, so EXPOSES lands on handleX, not `policy`.
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "type API struct{}\n"
        "func (a *API) handleX(w http.ResponseWriter, r *http.Request) {}\n"
        "func (a *API) setup(r *mux.Router) {\n"
        "  r.HandleFunc(\"/x\", auth.Require(policy, a.handleX)).Methods(\"GET\")\n"
        "}\n"
    )})
    ep = _endpoint(nodes, "ANY", "/x")
    assert ep is not None
    assert "method.handleX(" in (_exposer_of(edges, ep.key["id"]) or "")  # not `policy`


def test_sibling_block_subrouter_name_collision_yields_no_guessed_prefix():
    # Two blocks mount the SAME var name at different prefixes -- a function-wide entry could mis-prefix
    # one, so we drop it: the routes survive BARE rather than carry a wrong (/v1 or /v2) prefix.
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup(cond bool, r *mux.Router) {\n"
        "  if cond {\n"
        "    api := r.PathPrefix(\"/v1\").Subrouter()\n"
        "    api.HandleFunc(\"/x\", h)\n"
        "  } else {\n"
        "    api := r.PathPrefix(\"/v2\").Subrouter()\n"
        "    api.HandleFunc(\"/x\", h)\n"
        "  }\n"
        "}\n"
    )})
    assert _endpoint(nodes, "ANY", "/x") is not None       # bare survives (conservative)
    assert _endpoint(nodes, "ANY", "/v1/x") is None         # no guessed prefix either way
    assert _endpoint(nodes, "ANY", "/v2/x") is None


def test_verb_named_method_with_non_handler_call_arg_is_not_a_route():
    # Guard the unwrap doesn't over-capture: `c.Get("key", compute())` is NOT a route -- compute()
    # exposes no handler-shaped argument, so unwrap yields nothing and route_registration bails.
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc setup(c *Cache) { c.Get(\"key\", compute()) }\n"
    )})
    assert _endpoint(nodes, "GET", "key") is None


# -- inter-procedural subrouter prefix (the Focalboard RegisterRoutes->registerX(apiv2) idiom) ------

def test_subrouter_prefix_propagates_into_a_register_helper():
    # `RegisterRoutes` mounts `apiv2` and forwards it to a helper that does the actual registration on
    # its router *parameter* -- the prefix must reach that cross-function registration.
    nodes, _ = _resolve({"main.go": (
        "package app\n"
        "type API struct{}\n"
        "func h(w http.ResponseWriter, r *http.Request) {}\n"
        "func (a *API) RegisterRoutes(r *mux.Router) {\n"
        "  apiv2 := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  a.registerBoards(apiv2)\n"
        "}\n"
        "func (a *API) registerBoards(r *mux.Router) {\n"
        "  r.HandleFunc(\"/boards\", h).Methods(\"POST\")\n"
        "}\n"
    )})
    assert _endpoint(nodes, "ANY", "/api/v2/boards") is not None   # prefix crossed the function boundary
    assert _endpoint(nodes, "ANY", "/boards") is None              # the bare route must not survive


def test_subrouter_prefix_propagates_through_a_free_function_helper():
    # Same, but the helper is a free function `registerBoards(apiv2)` (no receiver).
    nodes, _ = _resolve({"main.go": (
        "package app\n"
        "func h(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup(r *mux.Router) {\n"
        "  v2 := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  registerBoards(v2)\n"
        "}\n"
        "func registerBoards(r *mux.Router) { r.HandleFunc(\"/boards\", h).Methods(\"GET\") }\n"
    )})
    assert _endpoint(nodes, "ANY", "/api/v2/boards") is not None


def test_inter_procedural_prefix_composes_two_hops():
    # apiv2 (/api/v2) forwarded to registerBoards, which mounts its own /boards subrouter and forwards
    # THAT to registerBlocks -- the final route carries both prefixes.
    nodes, _ = _resolve({"main.go": (
        "package app\n"
        "func h(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup(r *mux.Router) {\n"
        "  v2 := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  registerBoards(v2)\n"
        "}\n"
        "func registerBoards(r *mux.Router) {\n"
        "  boards := r.PathPrefix(\"/boards\").Subrouter()\n"
        "  registerBlocks(boards)\n"
        "}\n"
        "func registerBlocks(r *mux.Router) { r.HandleFunc(\"/blocks\", h).Methods(\"GET\") }\n"
    )})
    assert _endpoint(nodes, "ANY", "/api/v2/boards/blocks") is not None


def test_middleware_wrapped_handler_in_a_register_helper_connects_end_to_end():
    # The full Focalboard shape: inter-proc prefix AND a middleware-wrapped handler together.
    nodes, edges = _resolve({"main.go": (
        "package app\n"
        "type API struct{}\n"
        "func (a *API) sessionRequired(h http.HandlerFunc) http.HandlerFunc { return h }\n"
        "func (a *API) handleCreateBoard(w http.ResponseWriter, r *http.Request) {}\n"
        "func (a *API) RegisterRoutes(r *mux.Router) {\n"
        "  apiv2 := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  a.registerBoards(apiv2)\n"
        "}\n"
        "func (a *API) registerBoards(r *mux.Router) {\n"
        "  r.HandleFunc(\"/boards\", a.sessionRequired(a.handleCreateBoard)).Methods(\"POST\")\n"
        "}\n"
    )})
    ep = _endpoint(nodes, "ANY", "/api/v2/boards")
    assert ep is not None                                                   # prefix + unwrap together
    assert "method.handleCreateBoard(" in (_exposer_of(edges, ep.key["id"]) or "")


def test_prefix_reconstruction_is_idempotent_across_repeated_resolution():
    # stream_apply re-runs resolution for its node pass and again for its edge pass over the SAME raw
    # objects; the prefix must be SET, not prepended, or the 2nd pass double-applies it and the edge
    # pass points EXPOSES at an endpoint id the node pass never wrote (-> silently dropped at write).
    files = {"main.go": (
        "package app\n"
        "func h(w http.ResponseWriter, r *http.Request) {}\n"
        "func setup(r *mux.Router) {\n"
        "  v2 := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  registerBoards(v2)\n"
        "}\n"
        "func registerBoards(r *mux.Router) { r.HandleFunc(\"/boards\", h).Methods(\"GET\") }\n"
    )}
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    first = {i.key["id"] for i in resolution.resolve(raw, _PROJ)
             if type(i).__name__ == "GraphNode" and i.label == "APIEndpoint"}
    second = {i.key["id"] for i in resolution.resolve(raw, _PROJ)  # same raw objects, second pass
              if type(i).__name__ == "GraphNode" and i.label == "APIEndpoint"}
    assert first == second                                          # no drift -> no double-prefix
    assert any("/api/v2/boards" in e for e in first)
    assert not any("/api/v2/api/v2" in e for e in first)            # the double-prefix bug's signature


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


# -- review hardening (#898) -----------------------------------------------------------------

def test_aliased_net_http_import_is_recognized():
    _, edges = _resolve({"m.go": 'package app\nimport sh "net/http"\nfunc f() { sh.Get("/api/x") }\n'})
    assert http_seam.endpoint_placeholder_key("GET", "/api/x") in _calls_api(edges)


def test_local_package_named_http_is_not_net_http():
    # a third-party package whose name is `http` (path != net/http) must NOT mint a client CALLS_API
    _, edges = _resolve({"m.go": 'package app\nimport "example.com/foo/http"\nfunc f() { http.Get("/api/x") }\n'})
    assert _calls_api(edges) == set()


def test_two_distinct_client_urls_both_survive():
    _, edges = _resolve({"m.go": 'package app\nimport "net/http"\nfunc f() { http.Get("/a"); http.Get("/b") }\n'})
    ca = _calls_api(edges)
    assert http_seam.endpoint_placeholder_key("GET", "/a") in ca
    assert http_seam.endpoint_placeholder_key("GET", "/b") in ca


def test_escaped_route_literal_decodes():
    _, edges = _resolve({"m.go": 'package app\nimport "net/http"\nfunc f() { http.Get("\\x2fhealth") }\n'})
    assert http_seam.endpoint_placeholder_key("GET", "/health") in _calls_api(edges)


def test_dynamic_suffix_route_not_guessed():
    # "/items/" + id is dynamic -- must NOT collapse to a static GET /items
    _, edges = _resolve({"m.go": 'package app\nimport "net/http"\nfunc f(id string) { http.Get("/items/" + id) }\n'})
    assert _calls_api(edges) == set()


def test_non_router_verb_method_is_not_a_route():
    # cache.Get("user") / rdb.Get(ctx, "key") have no handler arg -> NOT HTTP routes
    nodes, _ = _resolve({"m.go": 'package app\nfunc f(cache C, ctx X, rdb R) { cache.Get("user"); rdb.Get(ctx, "key") }\n'})
    assert all(n.label != "APIEndpoint" for n in nodes)


def test_echo_route_handler_is_before_trailing_middleware():
    # e.GET(path, handler, middleware...) -> EXPOSES the handler (s.Handle), not the trailing `auth`.
    # Also exercises pointer-type normalization: s is `*S`, owner resolves to type S (#898).
    _, edges = _resolve({"m.go": (
        "package app\ntype S struct{}\nfunc (s *S) Handle(c X) {}\nfunc auth(c X) {}\n"
        "func setup(e E, s *S) { e.GET(\"/x\", s.Handle, auth) }\n")})
    exp_from = {e.from_key["id"] for e in edges if e.rel_type == "EXPOSES_ENDPOINT"}
    assert any("method.Handle" in fid for fid in exp_from)
    assert not any("auth" in fid for fid in exp_from)


def test_complex_receiver_handler_not_resolved_to_free_function():
    # r.GET("/x", cfg.api.Handle): the receiver cfg.api can't be represented -> no bogus EXPOSES to
    # an unrelated free function named Handle. The route endpoint may still exist.
    _, edges = _resolve({"m.go": (
        "package app\nfunc Handle(c X) {}\nfunc setup(r R, cfg C) { r.GET(\"/x\", cfg.api.Handle) }\n")})
    exp_from = {e.from_key["id"] for e in edges if e.rel_type == "EXPOSES_ENDPOINT"}
    assert not any("handle" in fid.lower() for fid in exp_from)


def test_ambiguous_sibling_local_var_is_unresolved():
    rf = parse_source(
        b"package app\nfunc f(c bool) {\n"
        b"  if c { svc := new(A); svc.H() } else { svc := new(B); svc.H() }\n}\n", "m.go")
    assert "svc" not in rf.functions[0].local_vars  # conflicting sibling-block decls -> dropped


# -- incremental parity: a cross-file routing edit forces a full recompute (full == incremental) ----

class _FakeSource:
    """Minimal source for the incremental fallback predicate: blob sha == path, bytes in a dict."""
    def __init__(self, files: dict[str, str]):
        self._files = {p: s.encode() for p, s in files.items()}

    def list_files(self, _sha, suffix, _excluded):
        return [(p, p) for p in self._files if p.endswith(suffix)]

    def read_blob(self, blob):
        return self._files[blob]


def _forces_full(files: dict[str, str], changed: list[str]) -> bool:
    return _routing_change_forces_full(ChangeSet(modified=changed), _FakeSource(files), "sha")


def test_interprocedural_routing_edit_forces_full_recompute():
    # Editing the forwarding file (holds the subrouter mount + forwards it) must fall back to full,
    # because the helper that registers routes on the forwarded param lives elsewhere.
    files = {"api.go": (
        "package api\ntype API struct{}\n"
        "func (a *API) RegisterRoutes(r *mux.Router) {\n"
        "  apiv2 := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  a.registerBoards(apiv2)\n"
        "}\n"
    )}
    assert _forces_full(files, ["api.go"]) is True


def test_register_helper_edit_forces_full_recompute():
    # Editing the helper (registers routes on a router PARAMETER) must also fall back -- its prefix
    # comes from the caller in another file.
    files = {"boards.go": (
        "package api\nfunc (a *API) registerBoards(r *mux.Router) {\n"
        "  r.HandleFunc(\"/boards\", h).Methods(\"GET\")\n"
        "}\n"
    )}
    assert _forces_full(files, ["boards.go"]) is True


def test_intra_function_routing_edit_stays_incremental():
    # A self-contained mount (subrouter defined AND used in one body) resolves from the emit set alone,
    # so it must NOT force a full recompute.
    files = {"self.go": (
        "package api\nfunc setup(r *mux.Router) {\n"
        "  api := r.PathPrefix(\"/api/v2\").Subrouter()\n"
        "  api.HandleFunc(\"/x\", h).Methods(\"GET\")\n"
        "}\n"
    )}
    assert _forces_full(files, ["self.go"]) is False


def test_non_routing_edit_stays_incremental():
    files = {"util.go": "package api\nfunc Add(a int, b int) int { return a + b }\n"}
    assert _forces_full(files, ["util.go"]) is False


def test_forwarding_a_non_router_stays_incremental():
    # Passing `ctx` or `b *testing.B` on to another function forwards no route prefix: it must not
    # force a full recompute (it did for nearly every Go file: Prometheus re-parsed all 765 per commit).
    files = {"engine.go": (
        "package promql\nimport (\n  \"context\"\n  \"testing\"\n)\n"
        "func (e *Engine) Exec(ctx context.Context, b *testing.B) {\n"
        "  trace.SpanFromContext(ctx)\n  require.NoError(b, nil)\n}\n"
    )}
    assert _forces_full(files, ["engine.go"]) is False


def test_forwarding_a_router_parameter_down_a_chain_forces_full_recompute():
    # The middle of A -> B -> C: B passes its router parameter on; the prefix it carries comes from A.
    files = {"mid.go": (
        "package api\nfunc (a *API) mid(r *mux.Router) {\n  a.registerBoards(r)\n}\n"
    )}
    assert _forces_full(files, ["mid.go"]) is True


def test_forwarding_a_router_alias_parameter_forces_full_recompute():
    # `type Api = *mux.Router` names no router: the alias is followed to one (CodeRabbit #1025)
    files = {
        "types.go": 'package api\nimport "github.com/gorilla/mux"\ntype Api = *mux.Router\n',
        "mid.go": "package api\nfunc middle(r Api) {\n  register(r)\n}\n",
    }
    assert _forces_full(files, ["mid.go"]) is True


def test_forwarding_a_reassigned_subrouter_forces_full_recompute():
    # `r = root` drops r's mount from the parsed subrouters, but r still carries a router across
    # files: a full recompute emits the helper's routes without the old prefix (CodeRabbit #1025)
    files = {"api.go": (
        "package api\nfunc setup(root *mux.Router) {\n"
        "  r := root.PathPrefix(\"/old\").Subrouter()\n  r = root\n  register(r)\n}\n"
    )}
    assert _forces_full(files, ["api.go"]) is True


def test_forwarding_a_project_type_that_is_no_router_stays_incremental():
    files = {
        "opts.go": 'package api\nimport "github.com/gorilla/mux"\ntype Options struct {\n  Name string\n  R *mux.Router\n}\n'
                   "type Labels []Label\ntype Label struct{ Name, Value string }\n",
        "use.go": "package api\nfunc f(o *Options, ls Labels) {\n  g(o)\n  h(ls)\n}\n",
    }
    assert _forces_full(files, ["use.go"]) is False
    files["opts.go"] = files["opts.go"].replace("  R *mux.Router", "  *mux.Router")  # embedded: a router
    assert _forces_full(files, ["use.go"]) is True


def test_wrapper_with_leading_config_call_still_finds_the_handler():
    # `auth.Require(loadPolicy(), a.handleX)` -- first arg is a CALL that dead-ends; unwrap must keep
    # trying the remaining args and land on a.handleX rather than dropping the route (CodeRabbit #907).
    nodes, edges = _resolve({"main.go": (
        "package app\ntype API struct{}\n"
        "func (a *API) handleX(w http.ResponseWriter, r *http.Request) {}\n"
        "func (a *API) setup(r *mux.Router) {\n"
        "  r.HandleFunc(\"/x\", auth.Require(loadPolicy(), a.handleX)).Methods(\"GET\")\n"
        "}\n"
    )})
    ep = _endpoint(nodes, "ANY", "/x")
    assert ep is not None
    assert "method.handleX(" in (_exposer_of(edges, ep.key["id"]) or "")


def test_reassigned_router_var_drops_its_prefix():
    # `api := r.Group("/v1"); ...; api = r.Group("/v2")` -- a reassigned router var can't carry ONE
    # prefix; routes must NOT be mis-prefixed with the first mount (conservative: emitted bare).
    nodes, _ = _resolve({"main.go": (
        "package app\nfunc h(c *Ctx) {}\n"
        "func setup(r *Engine) {\n"
        "  api := r.Group(\"/v1\")\n"
        "  api.GET(\"/a\", h)\n"
        "  api = r.Group(\"/v2\")\n"
        "  api.GET(\"/b\", h)\n"
        "}\n"
    )})
    assert _endpoint(nodes, "GET", "/v1/b") is None    # the mis-prefix must not happen
    assert _endpoint(nodes, "GET", "/a") is not None    # conservative: bare survives
    assert _endpoint(nodes, "GET", "/b") is not None
