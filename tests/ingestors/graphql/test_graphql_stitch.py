"""The GraphQL seam (auryn-graphql) on the HTTP seam's vocabulary: each schema root field is an
`APIEndpoint {protocol:'graphql'}`, and a client's `gql` operation and a server's resolver link to it
across languages -- client -CALLS_API-> APIEndpoint <-EXPOSES_ENDPOINT- resolver (+ INVOKES). No new
label or relationship type. Needs FalkorDB."""

from __future__ import annotations

import pytest
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.graphql.stitch import _object_entries, stitch

_SDL = """
type Query {
  user(id: ID!): User
  orders: [Order!]!
}
type Mutation { createOrder(total: Int!): Order }
type User { id: ID! name: String }
type Order { id: ID! }
"""


class _FakeSource:
    """Duck-typed ingest source exposing just list_files/read_blob over an in-memory {path: text}."""
    def __init__(self, files: dict[str, str]):
        self._files = files

    def list_files(self, _sha, suffix, _excluded):
        return [(p, p) for p in self._files if p.endswith(suffix)]

    def read_blob(self, blob_sha):
        return self._files[blob_sha].encode()


_REL = {"CALLS_GQL": "CALLS_API", "RESOLVES": "EXPOSES_ENDPOINT"}


class _Repo(_FakeSource):
    def __init__(self, root, files):
        super().__init__(files)
        self._root = root


def _links(graph, rel):
    """(source name, operation coordinate) pairs: 'CALLS_GQL' = client side, 'RESOLVES' = resolver side."""
    return sorted((r[0], r[1]) for r in graph.query(
        f"MATCH (c)-[:{_REL[rel]}]->(e:APIEndpoint {{protocol:'graphql'}}) RETURN c.name, e.route").result_set)


def _ops(graph):
    return graph.query("MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN count(e)").result_set[0][0]


# ---- pure helpers ----------------------------------------------------------------------------------

def test_object_entries_keys_values_shorthand_methods():
    body = " user: resolveUser, me, posts: (p, a) => db.get(a.id), async feed() { return 1 }, s: 'a:b', n: { x: 1 } "
    assert _object_entries(body) == [("user", "resolveUser"), ("me", "me"), ("posts", None),
                                     ("feed", None), ("s", None), ("n", None)]


# ---- seeded graphs (no language ingestor) ----------------------------------------------------------

def _seed_graphene(w: GraphWriter):
    w.merge_node(GraphNode("Class", {"id": "python://app/Query"}, {"name": "Query"}))
    for m in ("resolve_user", "resolve_orders", "helper"):
        w.merge_node(GraphNode("Method", {"id": f"python://app/Query.{m}"}, {"name": m}))
        w.merge_edge(GraphEdge("HAS_METHOD", "Class", {"id": "python://app/Query"},
                               "Method", {"id": f"python://app/Query.{m}"}))


def _seed_client(w: GraphWriter):
    w.merge_node(GraphNode("Function", {"id": "ts://web/loadUser"}, {
        "name": "loadUser",
        "source": "function loadUser(id) { return client.query({ query: gql`query Q($id: ID!) "
                  "{ me: user(id: $id) { name } }` }) }"}))
    w.merge_node(GraphNode("Function", {"id": "ts://web/buy"}, {
        "name": "buy",
        "source": "const buy = () => client.mutate({ mutation: gql`mutation { createOrder(total: 1) { id } }` })"}))


def test_stitch_builds_contract_and_links_both_sides(graph):
    w = GraphWriter(graph)
    _seed_graphene(w)
    _seed_client(w)
    report = stitch(w, _FakeSource({"schema.graphql": _SDL}), "HEAD")

    ops = sorted(tuple(r) for r in graph.query(
        "MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN e.route, e.http_method, e.returns").result_set)
    # root fields only -- nested object fields (User.id ...) are not operations
    assert ops == [("Mutation.createOrder", "MUTATION", "Order"), ("Query.orders", "QUERY", "[Order!]!"),
                   ("Query.user", "QUERY", "User")]
    assert _links(graph, "RESOLVES") == [("resolve_orders", "Query.orders"), ("resolve_user", "Query.user")]
    assert _links(graph, "CALLS_GQL") == [("buy", "Mutation.createOrder"), ("loadUser", "Query.user")]
    assert report["calls_api"] == 2 and report["exposes"] == 2 and report["invokes"] == 1

    # the golden path: a client reaches its resolver through the shared endpoint, and the collapsed V.
    path = graph.query(
        "MATCH (c {name:'loadUser'})-[:CALLS_API]->(e)<-[:EXPOSES_ENDPOINT]-(r) RETURN r.name").result_set
    assert path == [["resolve_user"]]
    inv = graph.query("MATCH (c)-[i:INVOKES]->(r) RETURN c.name, r.name, i.via").result_set
    assert inv == [["loadUser", "resolve_user", "graphql"]]
    resolved = dict(graph.query("MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN e.route, e.resolved").result_set)
    assert resolved == {"Query.user": True, "Query.orders": True, "Mutation.createOrder": False}


def test_stitch_is_idempotent(graph):
    w = GraphWriter(graph)
    _seed_graphene(w)
    _seed_client(w)
    src = _FakeSource({"schema.graphql": _SDL})
    stitch(w, src, "HEAD")
    first = (_links(graph, "RESOLVES"), _links(graph, "CALLS_GQL"))
    stitch(w, src, "HEAD")
    assert (_links(graph, "RESOLVES"), _links(graph, "CALLS_GQL")) == first
    assert _ops(graph) == 3  # Query.{user,orders} Mutation.createOrder -- no duplicates


def test_no_schema_and_no_contract_returns_none(graph):
    w = GraphWriter(graph)
    _seed_client(w)
    assert stitch(w, _FakeSource({}), "HEAD") is None


def test_no_schema_source_keeps_contract_and_stitches_cross_repo(graph):
    """A client-only repo ingested after the server repo links against the existing contract and never
    wipes it."""
    w = GraphWriter(graph)
    _seed_graphene(w)
    stitch(w, _Repo("/server", {"schema.graphql": _SDL}), "HEAD")  # the server repo declares the schema
    _seed_client(w)
    client = _Repo("/client", {"package.json": '{"dependencies": {"@apollo/client": "^3"}}'})
    report = stitch(w, client, "HEAD")                                # then a client-only repo
    assert report is not None and report["calls_api"] == 2
    assert _ops(graph) == 3


def test_only_declared_fields_link(graph):
    """Schema-constrained: a selection or resolver naming an undeclared field never mints a link."""
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Function", {"id": "ts://web/x"}, {
        "name": "x", "source": "gql`query { ghost { id } }`"}))
    w.merge_node(GraphNode("Class", {"id": "py://Query"}, {"name": "Query"}))
    w.merge_node(GraphNode("Method", {"id": "py://Query.resolve_ghost"}, {"name": "resolve_ghost"}))
    w.merge_edge(GraphEdge("HAS_METHOD", "Class", {"id": "py://Query"}, "Method", {"id": "py://Query.resolve_ghost"}))
    report = stitch(w, _FakeSource({"schema.graphql": _SDL}), "HEAD")
    assert report["calls_api"] == 0 and report["exposes"] == 0


def test_gqlgen_query_resolver_struct(graph):
    """Go gqlgen: `func (r *queryResolver) User(...)` resolves Query.user (case-folded)."""
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Struct", {"id": "go://gql/queryResolver"}, {"name": "queryResolver"}))
    w.merge_node(GraphNode("Method", {"id": "go://gql/queryResolver.User"}, {"name": "User"}))
    w.merge_edge(GraphEdge("HAS_METHOD", "Struct", {"id": "go://gql/queryResolver"},
                           "Method", {"id": "go://gql/queryResolver.User"}))
    stitch(w, _FakeSource({"schema.graphqls": _SDL}), "HEAD")
    assert _links(graph, "RESOLVES") == [("User", "Query.user")]


# ---- end to end over the REAL language ingestors ---------------------------------------------------

def test_e2e_ts_client_to_python_ariadne_resolver(graph, tmp_path):
    """Cross-language: a TypeScript `gql` client and a Python Ariadne `@query.field` resolver meet on the
    schema coordinate, with the SDL embedded as a Python `gql(...)` literal (no .graphql file)."""
    (tmp_path / "requirements.txt").write_text("ariadne==0.23\n")
    (tmp_path / "server.py").write_text(
        "from ariadne import QueryType, MutationType, gql\n\n"
        'type_defs = gql("""\n' + _SDL + '""")\n\n'
        "query = QueryType()\nmutation = MutationType()\n\n"
        '@query.field("user")\n'
        "def resolve_user(obj, info, id):\n    return {'id': id}\n\n"
        '@mutation.field("createOrder")\n'
        "def resolve_create_order(obj, info, total):\n    return {'id': 1}\n"
    )
    (tmp_path / "client.ts").write_text(
        "import { gql } from '@apollo/client';\n\n"
        "export function loadUser(client: any, id: string) {\n"
        "  return client.query({ query: gql`query GetUser($id: ID!) { user(id: $id) { name } }`, variables: { id } });\n"
        "}\n\n"
        "export function placeOrder(client: any) {\n"
        "  return client.mutate({ mutation: gql`mutation { createOrder(total: 3) { id } }` });\n"
        "}\n"
    )
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="shop")

    assert ("resolve_user", "Query.user") in _links(graph, "RESOLVES")
    assert ("resolve_create_order", "Mutation.createOrder") in _links(graph, "RESOLVES")
    rows = graph.query(
        "MATCH (c {name:'loadUser'})-[:CALLS_API]->(:APIEndpoint {route:'Query.user'})<-[:EXPOSES_ENDPOINT]-(r) "
        "RETURN r.name").result_set
    assert rows == [["resolve_user"]]
    assert ("placeOrder", "Mutation.createOrder") in _links(graph, "CALLS_GQL")


def test_e2e_graphene_resolver_with_sdl_file(graph, tmp_path):
    (tmp_path / "schema.graphql").write_text(_SDL)
    (tmp_path / "schema.py").write_text(
        "import graphene\n\n"
        "class Query(graphene.ObjectType):\n"
        "    def resolve_user(self, info, id):\n        return None\n\n"
        "    def resolve_orders(self, info):\n        return []\n"
    )
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="g")
    assert _links(graph, "RESOLVES") == [("resolve_orders", "Query.orders"), ("resolve_user", "Query.user")]


def test_e2e_apollo_resolver_map(graph, tmp_path):
    """graphql-js / Apollo `const resolvers = { Query: { user: ... } }` -- linked at the defining node."""
    (tmp_path / "schema.graphql").write_text(_SDL)
    (tmp_path / "resolvers.ts").write_text(
        "export function makeResolvers(db: any) {\n"
        "  return {\n"
        "    Query: { user: (_: any, a: any) => db.user(a.id), orders: () => db.orders() },\n"
        "    Mutation: { createOrder: (_: any, a: any) => db.create(a.total) },\n"
        "  };\n"
        "}\n"
    )
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="apollo")
    got = {k for _n, k in _links(graph, "RESOLVES")}
    assert got == {"Query.user", "Query.orders", "Mutation.createOrder"}


def test_e2e_apollo_module_level_document_and_resolvers(graph, tmp_path):
    """The dominant real-world layout: the client defines `const GET_USER = gql...` at the TOP of a file
    and uses it in a function (`useQuery(GET_USER)`); the server declares `const resolvers = {Query:..}`
    at module level. Module nodes carry no `source`, so this needs the file-level pass."""
    (tmp_path / "schema.graphql").write_text(_SDL)
    (tmp_path / "queries.ts").write_text(
        "import { gql, useQuery } from '@apollo/client';\n\n"
        "export const GET_USER = gql`\n  query GetUser($id: ID!) { user(id: $id) { name } }\n`;\n"
        "const GET_USER_PROFILE = gql`query { orders { id } }`;\n\n"
        "export function UserCard(props: any) {\n"
        "  const { data } = useQuery(GET_USER, { variables: { id: props.id } });\n"
        "  return data;\n}\n"
    )
    (tmp_path / "server.ts").write_text(
        "import { ApolloServer } from '@apollo/server';\n\n"
        "const resolvers = {\n"
        "  Query: { user: (_: any, a: any) => null },\n"
        "  Mutation: { createOrder: () => null },\n"
        "};\n\n"
        "export const server = new ApolloServer({ typeDefs: '', resolvers });\n"
    )
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="apollo2")

    # GET_USER -> Query.user, used by UserCard; GET_USER is a prefix of GET_USER_PROFILE (unused) --
    # the word-boundary match must NOT credit UserCard with Query.orders.
    assert _links(graph, "CALLS_GQL") == [("UserCard", "Query.user")]
    resolves = {k for _n, k in _links(graph, "RESOLVES")}
    assert resolves == {"Query.user", "Mutation.createOrder"}
    rows = graph.query(
        "MATCH (c {name:'UserCard'})-[:CALLS_API]->(:APIEndpoint)<-[:EXPOSES_ENDPOINT]-(m:Module) RETURN m.name"
    ).result_set
    assert rows == [["server.ts"]]


def test_e2e_commonjs_server_without_graphql_imports_in_graph(graph, tmp_path):
    """Apollo fullstack-tutorial shape: CommonJS `require('apollo-server')` (no IMPORTS edge) + a
    module-level `const typeDefs = gql...` + a resolver file that imports NOTHING GraphQL
    (`module.exports = { Query: {...} }`). Only the manifest says 'GraphQL'; the gate must still fire,
    and an inline op inside a function must credit the function, not also its module."""
    (tmp_path / "package.json").write_text('{"dependencies": {"apollo-server": "^2.0.0"}}')
    (tmp_path / "schema.js").write_text(
        "const { gql } = require('apollo-server');\n\n"
        "const typeDefs = gql`\n" + _SDL + "`;\n\nmodule.exports = typeDefs;\n")
    (tmp_path / "resolvers.js").write_text(
        "const { paginate } = require('./utils');\n\n"
        "module.exports = {\n  Query: {\n    user: async (_, { id }, ctx) => ctx.users.get(id),\n"
        "    orders: () => [],\n  },\n};\n")
    (tmp_path / "client.js").write_text(
        "function load(client) {\n  return client.query({ query: gql`{ user(id: 1) { name } }` });\n}\n")
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="cjs")

    assert {k for _n, k in _links(graph, "RESOLVES")} == {"Query.user", "Query.orders"}
    assert _links(graph, "CALLS_GQL") == [("load", "Query.user")]  # the function only, not client.js


def test_repo_without_graphql_does_no_graphql_work(graph):
    """The gate: a repo with no schema file and no GraphQL library in a manifest reads only its
    manifest -- no host files, no graph-wide scans -- and writes nothing."""
    from auryn.core.graph_client import GraphWriter as _GW

    class _Counting(_FakeSource):
        reads = 0

        def read_blob(self, blob_sha):
            type(self).reads += 1
            return super().read_blob(blob_sha)

    w = _GW(graph)
    w.merge_node(GraphNode("Function", {"id": "py://a/f"}, {"name": "f", "source": "def f(): return {'Query': 1}"}))
    queries: list[str] = []
    orig = w.ro_query
    w.ro_query = lambda q, p=None: (queries.append(q), orig(q, p))[1]
    src = _Counting({"app.py": "def f():\n    return {'Query': 1}\n",
                     "package.json": '{"dependencies": {"left-pad": "1"}}'})
    assert stitch(w, src, "HEAD") is None
    assert _Counting.reads == 1  # the manifest only
    assert not any("Function" in q or "IMPORTS" in q for q in queries)  # no graph-wide scans


def test_http_and_graphql_stitches_own_their_layers(graph):
    """The two seams share APIEndpoint/CALLS_API/EXPOSES_ENDPOINT/INVOKES but each owns its own layer.
    A real HTTP caller->endpoint<-handler pair and a GraphQL pair coexist; after EACH stitch both
    shortcuts exist with their own provenance."""
    from auryn.ingestors.http.stitch import stitch as http_stitch

    w = GraphWriter(graph)
    _seed_graphene(w)
    _seed_client(w)
    w.merge_node(GraphNode("Function", {"id": "ts://web/fetchOrders"}, {"name": "fetchOrders"}))
    w.merge_node(GraphNode("Method", {"id": "cs://api/OrdersController.List"}, {"name": "List"}))
    w.merge_node(GraphNode("APIEndpoint", {"id": "extern://http/GET/api/orders"},
                           {"route": "api/orders", "http_method": "GET", "provenance": "http-derived"}))
    w.merge_edge(GraphEdge("CALLS_API", "Function", {"id": "ts://web/fetchOrders"},
                           "APIEndpoint", {"id": "extern://http/GET/api/orders"}))
    w.merge_edge(GraphEdge("EXPOSES_ENDPOINT", "Method", {"id": "cs://api/OrdersController.List"},
                           "APIEndpoint", {"id": "extern://http/GET/api/orders"}))
    expected = [["fetchOrders", "List", "http-stitch", "http"],
                ["loadUser", "resolve_user", "graphql-stitch", "graphql"]]

    def shortcuts():
        return sorted(graph.query("MATCH (c)-[i:INVOKES]->(r) RETURN c.name, r.name, i.provenance, i.via"
                                  ).result_set)

    src = _FakeSource({"schema.graphql": _SDL})
    stitch(w, src, "HEAD")
    http_stitch(w)
    assert shortcuts() == expected
    stitch(w, src, "HEAD")
    assert shortcuts() == expected
    http_stitch(w)
    assert shortcuts() == expected
    assert _ops(graph) == 3  # the HTTP orphan GC never reclaims GraphQL operations


# ---- multi-repo ownership (one shared graph, each repo stitched in its own ingest) ------------------

def _seed_module(w, mid, path):
    w.merge_node(GraphNode("Module", {"id": mid}, {"name": path.rsplit("/", 1)[-1], "path": path}))


_SERVER_TS = ("import { gql } from 'graphql-tag';\n"
              "export const resolvers = { Query: { user: () => null } };\n")
_APOLLO_PKG = '{"dependencies": {"@apollo/client": "^3"}}'
_CLIENT_TS = ("import { gql } from '@apollo/client';\n"
              "export const GET_USER = gql`query { user { id } }`;\n"
              "export function Card() { return useQuery(GET_USER) }\n")


def _seed_card(w):
    _seed_module(w, "ts://web/module/queries.ts", "queries.ts")
    w.merge_node(GraphNode("Function", {"id": "ts://web/module/queries.ts.func.Card()"},
                           {"name": "Card", "source": "function Card() { return useQuery(GET_USER) }"}))


def test_client_only_repo_keeps_server_links_and_vice_versa(graph):
    """Server repo (schema + module-level resolver map), then a client repo whose `GET_USER` constant is
    module-level: each later stitch rebuilds the OTHER repo's links from facts in the graph."""
    w = GraphWriter(graph)
    _seed_module(w, "ts://server/module/resolvers.ts", "resolvers.ts")
    server = _Repo("/srv", {"schema.graphql": _SDL, "resolvers.ts": _SERVER_TS})
    stitch(w, server, "HEAD")
    _seed_card(w)
    client = _Repo("/web", {"queries.ts": _CLIENT_TS, "package.json": _APOLLO_PKG})
    stitch(w, client, "HEAD")
    want_calls, want_res = [("Card", "Query.user")], [("resolvers.ts", "Query.user")]
    assert _links(graph, "CALLS_GQL") == want_calls and _links(graph, "RESOLVES") == want_res

    stitch(w, server, "HEAD")  # the server repo resyncs: the client's module-level link survives
    assert _links(graph, "CALLS_GQL") == want_calls and _links(graph, "RESOLVES") == want_res
    stitch(w, client, "HEAD")  # and the other way around
    assert _links(graph, "CALLS_GQL") == want_calls and _links(graph, "RESOLVES") == want_res


def test_client_before_schema_links_once_schema_arrives(graph):
    w = GraphWriter(graph)
    _seed_card(w)
    client = _Repo("/web", {"queries.ts": _CLIENT_TS, "package.json": _APOLLO_PKG})
    assert stitch(w, client, "HEAD") is None  # no contract yet
    stitch(w, _Repo("/srv", {"schema.graphql": _SDL}), "HEAD")
    assert _links(graph, "CALLS_GQL") == [("Card", "Query.user")]


def test_contract_is_reconciled_per_owner(graph):
    """Two repos declare overlapping schemas. Re-stitching one keeps edges on shared endpoints; a repo
    that drops its schema removes only what nobody else declares."""
    w = GraphWriter(graph)
    _seed_client(w)
    stitch(w, _Repo("/a", {"schema.graphql": "type Query { user: User }"}), "HEAD")
    stitch(w, _Repo("/b", {"schema.graphql": "type Query { user: User orders: [Order] }"}), "HEAD")
    owners = dict(graph.query(
        "MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN e.route, e.declared_by").result_set)
    assert owners == {"Query.user": ["src:/a", "src:/b"], "Query.orders": ["src:/b"]}
    assert _links(graph, "CALLS_GQL") == [("loadUser", "Query.user")]

    stitch(w, _Repo("/b", {}), "HEAD")  # repo b deletes its schema file
    routes = sorted(r[0] for r in graph.query(
        "MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN e.route").result_set)
    assert routes == ["Query.user"]  # b's own field is gone; the shared one stays (a still declares it)
    assert _links(graph, "CALLS_GQL") == [("loadUser", "Query.user")]


def test_unreadable_schema_file_keeps_previous_contract(graph):
    w = GraphWriter(graph)
    _seed_client(w)
    stitch(w, _Repo("/a", {"schema.graphql": _SDL}), "HEAD")

    class _Broken(_Repo):
        def read_blob(self, blob_sha):
            raise OSError("disk hiccup")

    with pytest.raises(OSError):  # failed -> not stamped -> the next sync retries
        stitch(w, _Broken("/a", {"schema.graphql": _SDL}), "HEAD")
    assert _ops(graph) == 3


def test_names_are_case_sensitive_for_documents(graph):
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Function", {"id": "ts://web/a"}, {"name": "a", "source": "gql`query { User }`"}))
    stitch(w, _FakeSource({"schema.graphql": "type Query { user: User User: User }"}), "HEAD")
    assert _links(graph, "CALLS_GQL") == [("a", "Query.User")]


def test_resolver_naming_conventions(graph):
    """Strawberry snake_case, Graphene `resolve_<snake>`, graphql-ruby `Types::QueryType`."""
    w = GraphWriter(graph)
    for owner, method in [("Mutation", "create_order"), ("Query", "resolve_order_count"),
                          ("Types::QueryType", "user")]:
        oid, mid = f"py://{owner}", f"py://{owner}.{method}"
        w.merge_node(GraphNode("Class", {"id": oid}, {"name": owner}))
        w.merge_node(GraphNode("Method", {"id": mid}, {"name": method}))
        w.merge_edge(GraphEdge("HAS_METHOD", "Class", {"id": oid}, "Method", {"id": mid}))
    stitch(w, _FakeSource({"schema.graphql": _SDL + "extend type Query { orderCount: Int }"}), "HEAD")
    assert _links(graph, "RESOLVES") == [("create_order", "Mutation.createOrder"),
                                         ("resolve_order_count", "Query.orderCount"),
                                         ("user", "Query.user")]


def test_ambiguous_document_constant_links_nothing_across_modules(graph):
    """Two modules each define GET_USER for different operations: a caller in a THIRD module can't be
    attributed; a caller inside one of them uses its own module's constant."""
    w = GraphWriter(graph)
    files = {"schema.graphql": _SDL}
    for mod, op in [("a.ts", "user"), ("b.ts", "orders")]:
        _seed_module(w, f"ts://p/module/{mod}", mod)
        files[mod] = "import { gql } from 'graphql-tag';\nexport const GET_USER = gql`query { " + op + " }`;\n"
    w.merge_node(GraphNode("Function", {"id": "ts://p/module/a.ts.func.inA()"},
                           {"name": "inA", "source": "function inA() { return run(GET_USER) }"}))
    w.merge_node(GraphNode("Function", {"id": "ts://p/module/c.ts.func.inC()"},
                           {"name": "inC", "source": "function inC() { return run(GET_USER) }"}))
    stitch(w, _Repo("/p", files), "HEAD")
    assert _links(graph, "CALLS_GQL") == [("inA", "Query.user")]


def test_named_and_shorthand_resolver_map_entries_link_the_callable(graph):
    """`user: resolveUser` and shorthand `{ orders }` link those functions (so INVOKES reaches real code);
    an inline arrow falls back to the module. `Query : {` with a space is still a map."""
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/r.ts", "r.ts")
    for fn in ("resolveUser", "orders"):
        w.merge_node(GraphNode("Function", {"id": f"ts://s/module/r.ts.func.{fn}()"},
                               {"name": fn, "source": "x"}))
    _seed_client(w)
    r_ts = ("import { gql } from 'graphql-tag';\n"
            "export const resolvers = {\n  Query : { user: resolveUser, orders },\n"
            "  Mutation: { createOrder: () => null },\n};\n")
    stitch(w, _Repo("/s", {"schema.graphql": _SDL, "r.ts": r_ts}), "HEAD")
    assert _links(graph, "RESOLVES") == [("orders", "Query.orders"), ("r.ts", "Mutation.createOrder"),
                                         ("resolveUser", "Query.user")]
    inv = graph.query("MATCH (c)-[:INVOKES]->(r) RETURN c.name, r.name").result_set
    assert inv == [["loadUser", "resolveUser"]]  # `buy` -> module r.ts gets no callable shortcut


# ---- review round 2 ----------------------------------------------------------------------------------

def test_schema_only_repo_on_a_fresh_graph(graph):
    """A repo with only `.graphql` files, stitched into a never-written graph, still mints its contract."""
    report = stitch(GraphWriter(graph), _Repo("/schema", {"schema.graphql": _SDL}), "HEAD")
    assert report is not None and _ops(graph) == 3


def test_unreadable_host_file_or_manifest_changes_nothing(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/schema.ts", "schema.ts")
    files = {"package.json": _APOLLO_PKG, "schema.ts": "export const typeDefs = gql`" + _SDL + "`;\n"}
    stitch(w, _Repo("/s", files), "HEAD")
    assert _ops(graph) == 3

    class _Broken(_Repo):
        def read_blob(self, blob_sha):
            if blob_sha.endswith(".ts"):
                raise OSError("transient")
            return super().read_blob(blob_sha)

    with pytest.raises(OSError):  # the only schema source is unreadable: keep the contract, fail the hook
        stitch(w, _Broken("/s", files), "HEAD")
    assert _ops(graph) == 3

    class _NoManifest(_Repo):
        def read_blob(self, blob_sha):
            raise OSError("transient")

    with pytest.raises(OSError):  # can't tell: leave everything as is, fail the hook so it's retried
        stitch(w, _NoManifest("/s", files), "HEAD")
    assert _ops(graph) == 3


def test_removed_module_document_drops_its_link_in_the_same_run(graph):
    w = GraphWriter(graph)
    _seed_card(w)
    stitch(w, _Repo("/srv", {"schema.graphql": _SDL}), "HEAD")
    client = {"queries.ts": _CLIENT_TS, "package.json": _APOLLO_PKG}
    stitch(w, _Repo("/web", client), "HEAD")
    assert _links(graph, "CALLS_GQL") == [("Card", "Query.user")]
    client["queries.ts"] = "import { gql } from '@apollo/client';\nexport function Card() { return null }\n"
    stitch(w, _Repo("/web", client), "HEAD")
    assert _links(graph, "CALLS_GQL") == []


def test_repo_that_drops_graphql_has_its_links_cleaned(graph):
    """A client whose only contribution was an INLINE operation removes GraphQL (dependency and code):
    its stale link is removed by its own next ingest, even though it owns no endpoint and no facts."""
    w = GraphWriter(graph)
    stitch(w, _Repo("/srv", {"schema.graphql": _SDL}), "HEAD")
    _seed_module(w, "ts://web/module/app.ts", "app.ts")
    fn = "ts://web/module/app.ts.func.load()"
    w.merge_node(GraphNode("Function", {"id": fn}, {"name": "load", "source": "function load() { return gql`{ user }` }"}))
    files = {"app.ts": "export function load() { return gql`{ user }` }\n", "package.json": _APOLLO_PKG}
    stitch(w, _Repo("/web", files), "HEAD")
    assert _links(graph, "CALLS_GQL") == [("load", "Query.user")]
    # the language pass rewrote the function without GraphQL; the dependency is gone too
    w.query("MATCH (f:Function {id: $id}) SET f.source = 'function load() { return null }'", {"id": fn})
    files = {"app.ts": "export function load() { return null }\n", "package.json": '{"dependencies": {}}'}
    stitch(w, _Repo("/web", files), "HEAD")
    assert _links(graph, "CALLS_GQL") == []


def test_owner_written_concurrently_is_preserved(graph, monkeypatch):
    """Ownership is updated relative to what's stored at WRITE time: an owner another stitch adds after
    this one READ the contract survives."""
    from auryn.ingestors.graphql import stitch as st

    w = GraphWriter(graph)
    stitch(w, _Repo("/a", {"schema.graphql": "type Query { user: User }"}), "HEAD")
    real_read = st._existing_contract

    def read_then_race(writer):
        snapshot = real_read(writer)  # this stitch's view...
        writer.query("MATCH (e:APIEndpoint {route: 'Query.user'}) SET e.declared_by = e.declared_by + ['src:/z']")
        return snapshot  # ...doesn't include the concurrent owner

    monkeypatch.setattr(st, "_existing_contract", read_then_race)
    stitch(w, _Repo("/a", {"schema.graphql": "type Query { user: User }"}), "HEAD")
    owners = graph.query("MATCH (e:APIEndpoint {route: 'Query.user'}) RETURN e.declared_by").result_set[0][0]
    assert sorted(owners) == ["src:/a", "src:/z"]


def test_module_constant_also_inlined_in_a_function_is_still_a_constant(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://web/module/q.ts", "q.ts")
    doc = "query { user { id } }"
    w.merge_node(GraphNode("Function", {"id": "ts://web/module/q.ts.func.inline()"},
                           {"name": "inline", "source": "function inline() { return gql`" + doc + "` }"}))
    w.merge_node(GraphNode("Function", {"id": "ts://web/module/q.ts.func.load()"},
                           {"name": "load", "source": "function load() { return useQuery(GET_USER) }"}))
    text = ("export const GET_USER = gql`" + doc + "`;\n"
            "function inline() { return gql`" + doc + "` }\n"
            "function load() { return useQuery(GET_USER) }\n")
    stitch(w, _Repo("/web", {"schema.graphql": _SDL, "q.ts": text, "package.json": _APOLLO_PKG}), "HEAD")
    assert _links(graph, "CALLS_GQL") == [("inline", "Query.user"), ("load", "Query.user")]


def test_resolver_map_in_a_callable_links_a_named_target_without_graphql_in_its_body(graph):
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Function", {"id": "ts://s/module/r.ts.func.makeResolvers()"}, {
        "name": "makeResolvers", "source": "function makeResolvers() { return { Query: { user: resolveUser } } }"}))
    w.merge_node(GraphNode("Function", {"id": "ts://s/module/r.ts.func.resolveUser()"},
                           {"name": "resolveUser", "source": "function resolveUser() { return db.get() }"}))
    stitch(w, _Repo("/s", {"schema.graphql": _SDL}), "HEAD")
    assert _links(graph, "RESOLVES") == [("resolveUser", "Query.user")]


def test_non_ascii_object_key_does_not_abort():
    assert _object_entries(" équipe: x, user: resolveUser ") == [("équipe", "x"), ("user", "resolveUser")]


# ---- review round 3 ----------------------------------------------------------------------------------

def test_resolver_map_brace_inside_string_or_comment(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/r.ts", "r.ts")
    r_ts = ("import { gql } from 'graphql-tag';\n"
            "// const old = { Query: { createOrder: x } }\n"
            "export const resolvers = {\n"
            "  Query: { user: () => ({ message: \"}\" }), orders: () => [] },\n};\n")
    stitch(w, _Repo("/s", {"schema.graphql": _SDL, "r.ts": r_ts}), "HEAD")
    assert {k for _n, k in _links(graph, "RESOLVES")} == {"Query.user", "Query.orders"}


def test_object_entries_quoted_keys():
    assert _object_entries(' "user": resolveUser, \'orders\': () => [] ') == [("user", "resolveUser"), ("orders", None)]


def test_bare_reference_does_not_resolve_to_a_class_member(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/r.ts", "r.ts")
    w.merge_node(GraphNode("Function", {"id": "ts://s/module/r.ts.func.resolveUser()"},
                           {"name": "resolveUser", "source": "x"}))
    w.merge_node(GraphNode("Method", {"id": "ts://s/module/r.ts.class.Other.resolveUser()"},
                           {"name": "resolveUser", "source": "x"}))
    w.merge_node(GraphNode("Function", {"id": "ts://s/module/r.ts.func.make()"},
                           {"name": "make", "source": "function make() { return { Query: { user: resolveUser } } }"}))
    stitch(w, _Repo("/s", {"schema.graphql": _SDL}), "HEAD")
    assert graph.query("MATCH (c)-[:EXPOSES_ENDPOINT]->(:APIEndpoint {route:'Query.user'}) RETURN c.id"
                       ).result_set == [["ts://s/module/r.ts.func.resolveUser()"]]


def test_comments_inside_a_resolver_map_are_not_entries(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/r.ts", "r.ts")
    r_ts = ("import { gql } from 'graphql-tag';\n"
            "export const resolvers = {\n  Query: {\n    // createOrder: legacy, see below\n"
            "    /* old: x, */ user: () => null,\n    \"orders\": () => [],\n  },\n};\n")
    stitch(w, _Repo("/s", {"schema.graphql": _SDL + "extend type Query { createOrder: Int old: Int }", "r.ts": r_ts}), "HEAD")
    assert {k for _n, k in _links(graph, "RESOLVES")} == {"Query.user", "Query.orders"}


def test_unreadable_schema_on_a_graphql_free_graph_still_fails_the_hook(graph):
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Function", {"id": "py://a/f"}, {"name": "f", "source": "x"}))

    class _Broken(_Repo):
        def read_blob(self, blob_sha):
            raise OSError("transient")

    with pytest.raises(OSError):
        stitch(w, _Broken("/a", {"schema.graphql": _SDL}), "HEAD")


def test_module_level_map_entry_never_binds_a_class_member(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/r.ts", "r.ts")
    w.merge_node(GraphNode("Method", {"id": "ts://s/module/r.ts.class.Other.resolveUser()"},
                           {"name": "resolveUser", "source": "x"}))
    r_ts = ("import { gql } from 'graphql-tag';\n"
            "export const resolvers = { Query: { user: resolveUser } };\n")
    stitch(w, _Repo("/s", {"schema.graphql": _SDL, "r.ts": r_ts}), "HEAD")
    assert _links(graph, "RESOLVES") == [("r.ts", "Query.user")]  # falls back to the module


def test_concurrently_added_function_schema_owner_survives(graph, monkeypatch):
    from auryn.ingestors.graphql import stitch as st

    w = GraphWriter(graph)
    stitch(w, _Repo("/a", {"schema.graphql": "type Query { user: User }"}), "HEAD")
    real_read = st._existing_contract

    def read_then_race(writer):
        snapshot = real_read(writer)
        writer.query("MATCH (e:APIEndpoint {route: 'Query.user'}) "
                     "SET e.declared_by = e.declared_by + ['fn:py://other/f']")
        return snapshot

    monkeypatch.setattr(st, "_existing_contract", read_then_race)
    stitch(w, _Repo("/a", {"schema.graphql": "type Query { user: User }"}), "HEAD")
    owners = graph.query("MATCH (e:APIEndpoint {route: 'Query.user'}) RETURN e.declared_by").result_set[0][0]
    assert "fn:py://other/f" in owners


def test_map_entry_never_binds_an_interface_member(graph):
    w = GraphWriter(graph)
    _seed_module(w, "ts://s/module/r.ts", "r.ts")
    w.merge_node(GraphNode("Method", {"id": "ts://s/module/r.ts.iface.Api.resolveUser()"},
                           {"name": "resolveUser", "source": "resolveUser(): User"}))
    r_ts = "import { gql } from 'graphql-tag';\nexport const resolvers = { Query: { user: resolveUser } };\n"
    stitch(w, _Repo("/s", {"schema.graphql": _SDL, "r.ts": r_ts}), "HEAD")
    assert _links(graph, "RESOLVES") == [("r.ts", "Query.user")]


def test_callable_schema_owner_follows_the_fields_it_declares(graph):
    """A callable whose embedded schema switches from `user` to `orders` stops owning `Query.user`."""
    w = GraphWriter(graph)
    fid = "py://s/module/schema.func.type_defs()"
    w.merge_node(GraphNode("Function", {"id": fid}, {"name": "type_defs",
                           "source": 'def type_defs(): return gql("""type Query { user: User }""")'}))
    stitch(w, _Repo("/s", {"requirements.txt": "ariadne\n"}), "HEAD")
    w.query("MATCH (f:Function {id: $id}) SET f.source = $s",
            {"id": fid, "s": 'def type_defs(): return gql("""type Query { orders: [Order] }""")'})
    stitch(w, _Repo("/s", {"requirements.txt": "ariadne\n"}), "HEAD")
    routes = sorted(r[0] for r in graph.query("MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN e.route").result_set)
    assert routes == ["Query.orders"]


# ---- delta resync ownership: the HTTP seam's CALLS_API vs this hook's ------------------------------

_CLIENT_V1 = (
    "import { gql } from '@apollo/client';\n\n"
    "export function loadUser(client: any, id: string) {\n"
    "  return client.query({ query: gql`query GetUser($id: ID!) { user(id: $id) { name } }`, variables: { id } });\n"
    "}\n\n"
    "export function ping() {\n  fetch('/api/ping');\n  return 1;\n}\n"
)
# v2 drops the HTTP call (an ingestor-owned CALLS_API into extern://http/) and adds an unrelated statement
# to the GraphQL client; with `keep_gql=False` it also drops the operation and the GraphQL dependency.
_CLIENT_V2_KEEP = _CLIENT_V1.replace("  fetch('/api/ping');\n", "").replace(
    "export function loadUser(client: any, id: string) {\n",
    "export function loadUser(client: any, id: string) {\n  const unused = 1;\n")
_CLIENT_V2_DROP = (
    "export function loadUser(client: any, id: string) {\n  return null;\n}\n\n"
    "export function ping() {\n  return 1;\n}\n"
)


def _edge_rows(g):
    return sorted(tuple(r) for r in g.query(
        "MATCH (a)-[r]->(b) RETURN type(r), a.id, b.id, coalesce(r.provenance, '')").result_set)


@pytest.mark.parametrize("keep_gql", [True, False], ids=["unchanged-operation", "operation-removed"])
def test_delta_resync_leaves_graphql_calls_api_to_the_hook(graph, falkordb_connection, tmp_path,
                                                            monkeypatch, keep_gql):
    """A delta resync owns only the CALLS_API edges its language resolver emits -- the HTTP ones, into
    `extern://http/` (graph_client.INGESTOR_OWNED_TARGETS) -- never the GraphQL hook's. Regression: the
    scoped read-back claimed every CALLS_API, so compute_delta deleted the hook's edges the resolver
    never re-emits: (a) with the hook skipped, an unchanged operation lost its link; (b) when a client
    dropped its last inline operation AND its GraphQL dependency, the deleted CALLS_API was the only
    evidence `_prior_contribution` had, so the hook skipped its cleanup and the stale INVOKES stayed
    traversable. Either way the delta must equal a full ingest of the same final state."""
    import shutil
    import uuid

    import git
    from auryn.core import incremental_scoped

    delta_runs = []
    real = incremental_scoped.incremental_sync

    def spy(*a, **k):
        delta_runs.append(1)
        return real(*a, **k)

    monkeypatch.setattr(incremental_scoped, "incremental_sync", spy)

    def build_server(root):
        root.mkdir()
        (root / "requirements.txt").write_text("ariadne==0.23\n")
        (root / "server.py").write_text(
            "from ariadne import QueryType, gql\n\n"
            'type_defs = gql("""\n' + _SDL + '""")\n\nquery = QueryType()\n\n'
            '@query.field("user")\ndef resolve_user(obj, info, id):\n    return {"id": id}\n')
        return root

    w = GraphWriter(graph)
    ingest.ingest_directory(w, str(build_server(tmp_path / "srv")), project_name="srv", deep="off",
                            auto_install=False)

    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text(_APOLLO_PKG)
    (web / "client.ts").write_text(_CLIENT_V1)
    repo = git.Repo.init(str(web), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    repo.index.add(["package.json", "client.ts"])
    repo.index.commit("v1")
    ingest.ingest_directory(w, str(web), project_name="web", deep="off", auto_install=False)
    assert _links(graph, "CALLS_GQL") == [("loadUser", "Query.user")]
    assert graph.query("MATCH ({name:'loadUser'})-[r:INVOKES]->({name:'resolve_user'}) "
                       "RETURN count(r)").result_set == [[1]]
    assert graph.query("MATCH ({name:'ping'})-[r:CALLS_API]->() RETURN count(r)").result_set == [[1]]

    if keep_gql:
        (web / "client.ts").write_text(_CLIENT_V2_KEEP)
        skip = ("graphql-schema",)  # the hook can't restore what the delta takes
    else:
        (web / "client.ts").write_text(_CLIENT_V2_DROP)
        (web / "package.json").write_text('{"dependencies": {}}')
        skip = ()
    repo.index.add(["package.json", "client.ts"])
    repo.index.commit("v2")
    ingest.ingest_directory(w, str(web), project_name="web", deep="off", auto_install=False,
                            enrichment_skip=skip)
    assert delta_runs  # the path under test is the one that ran

    assert graph.query("MATCH ({name:'ping'})-[r:CALLS_API]->() RETURN count(r)").result_set == [[0]]
    want = [("loadUser", "Query.user")] if keep_gql else []
    assert _links(graph, "CALLS_GQL") == want
    assert graph.query("MATCH ({name:'loadUser'})-[r:INVOKES]->() RETURN count(r)").result_set == [[len(want)]]

    # incremental == full: the same final state ingested from scratch (every hook on) into a fresh graph.
    full = falkordb_connection.select_graph(f"ingestor_test_{uuid.uuid4().hex}")
    try:
        fw = GraphWriter(full)
        ingest.ingest_directory(fw, str(build_server(tmp_path / "srv_full")), project_name="srv", deep="off",
                                auto_install=False)
        web_full = tmp_path / "web_full"
        shutil.copytree(web, web_full, ignore=shutil.ignore_patterns(".git"))
        ingest.ingest_directory(fw, str(web_full), project_name="web", deep="off", auto_install=False)
        assert _edge_rows(graph) == _edge_rows(full)
    finally:
        full.delete()
