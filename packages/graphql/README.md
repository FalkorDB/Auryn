# auryn-graphql

The **GraphQL seam** for [Auryn](https://github.com/FalkorDB/Auryn) — a post-ingestion hook that ties a
GraphQL client to the server resolver that serves it, across languages and repos.

The schema is the contract. GraphQL is an HTTP API, so the seam reuses the HTTP seam's vocabulary — no
new node labels or edge types. Each root field becomes an `APIEndpoint` keyed by schema coordinate
(`route` `Query.user`, `http_method` `QUERY`/`MUTATION`/`SUBSCRIPTION`, `protocol` `graphql`), and both
sides link to it by that coordinate (never by symbol):

```
client op  -CALLS_API->  APIEndpoint {Query.user}  <-EXPOSES_ENDPOINT-  resolver
client op  -INVOKES {via: graphql}->  resolver      (when both sides are functions/methods)
```

So the endpoint-aware tooling (traversals through an endpoint, cross-seam reachability) works for
GraphQL as-is.

**Detects (v1, root coordinates `Query`/`Mutation`/`Subscription.field`):**
- **Schema** — `.graphql`/`.gql`/`.graphqls` files and `gql` schema literals (incl. module-level `type_defs = gql(...)`).
- **Clients** — `gql`/`graphql` documents inline in a function, or as a module-level constant
  (`const GET_USER = gql...`) credited to every function that uses it (`useQuery(GET_USER)`).
- **Resolvers** — methods on a root type (Strawberry, graphql-ruby, Graphene `resolve_<field>`, Go gqlgen
  `queryResolver`), Ariadne `@query.field(...)`, graphql-js/Apollo resolver maps (in a function or at module level).

Cheap when unused: the hook runs after every ingest. A repo is treated as using GraphQL when it has a
schema file or names a GraphQL library in a dependency manifest (`package.json`, `requirements*.txt`,
`pyproject.toml`, `Pipfile`, `Gemfile`, `go.mod`); a repo that doesn't is not parsed for GraphQL, and only
gets a short cleanup pass if it contributed GraphQL before.

Multi-repo safe: links are rebuilt graph-wide from facts every repo leaves in the graph (module-level
documents and resolver maps are stored on the module), and each endpoint records which schema sources
declare it, so ingesting one repo never drops another repo's links or contract. A client repo ingested
before the schema repo links once the schema arrives.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[graphql]"           # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/graphql/LICENSE).
