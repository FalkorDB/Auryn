"""The GraphQL seam (auryn-graphql) on the HTTP seam's vocabulary: each schema root field is an
`APIEndpoint {protocol:'graphql'}`, and a client's `gql` operation and a server's resolver link to it
across languages -- client -CALLS_API-> APIEndpoint <-EXPOSES_ENDPOINT- resolver (+ INVOKES). No new
label or relationship type. Needs FalkorDB."""

from __future__ import annotations

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.graphql.stitch import _object_keys, stitch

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


def _links(graph, rel):
    """(source name, operation coordinate) pairs: 'CALLS_GQL' = client side, 'RESOLVES' = resolver side."""
    return sorted((r[0], r[1]) for r in graph.query(
        f"MATCH (c)-[:{_REL[rel]}]->(e:APIEndpoint {{protocol:'graphql'}}) RETURN c.name, e.route").result_set)


def _ops(graph):
    return graph.query("MATCH (e:APIEndpoint {protocol:'graphql'}) RETURN count(e)").result_set[0][0]


# ---- pure helpers ----------------------------------------------------------------------------------

def test_object_keys_depth_zero_only():
    assert _object_keys(" user: (p, a) => db.get(a.id), me: viewer, nested: { x: 1 }, s: 'a:b' ") == \
        ["user", "me", "nested", "s"]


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
    stitch(w, _FakeSource({"schema.graphql": _SDL}), "HEAD")  # the server repo declares the schema
    _seed_client(w)
    report = stitch(w, _FakeSource({}), "HEAD")                # then a client-only repo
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


def test_repo_without_graphql_reads_no_host_files(graph, tmp_path):
    """The gate: a repo with no GraphQL signal never reads its host-language files."""
    from auryn.ingestors.graphql.stitch import _read_gql_modules

    class _Counting(_FakeSource):
        reads = 0

        def read_blob(self, blob_sha):
            type(self).reads += 1
            return super().read_blob(blob_sha)

    src = _Counting({"app.py": "def f():\n    return {'Query': 1}\n", "package.json": '{"dependencies": {"left-pad": "1"}}'})
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Module", {"id": "python://a/module/app"}, {"name": "app", "file_path": "app.py"}))
    assert _read_gql_modules(w, src, "HEAD", []) == []
    assert _Counting.reads == 1  # the manifest only


def test_http_stitch_leaves_graphql_endpoints_alone(graph):
    """The two seams share APIEndpoint/CALLS_API/EXPOSES_ENDPOINT/INVOKES but each owns its own layer:
    running the HTTP stitch after the GraphQL one neither duplicates nor relabels GraphQL's INVOKES, and
    re-running GraphQL doesn't touch HTTP's."""
    from auryn.ingestors.http.stitch import stitch as http_stitch

    w = GraphWriter(graph)
    _seed_graphene(w)
    _seed_client(w)
    stitch(w, _FakeSource({"schema.graphql": _SDL}), "HEAD")
    http_stitch(w)
    stitch(w, _FakeSource({"schema.graphql": _SDL}), "HEAD")
    inv = graph.query("MATCH ()-[i:INVOKES]->() RETURN i.provenance, i.via").result_set
    assert inv == [["graphql-stitch", "graphql"]]
    assert _ops(graph) == 3  # the HTTP orphan GC never reclaims GraphQL operations
