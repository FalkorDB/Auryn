# auryn-graphql

The **GraphQL seam** for [Auryn](https://github.com/FalkorDB/Auryn) — a post-ingestion hook that ties a
GraphQL client to the server resolver that serves it, across languages and repos.

The schema is the contract. GraphQL is an HTTP API, so the seam reuses the HTTP seam's vocabulary — no
new node labels or edge types. Each root field becomes an `APIEndpoint` keyed by schema coordinate
(`route` `Query.user`, `http_method` `QUERY`/`MUTATION`/`SUBSCRIPTION`, `protocol` `graphql`), and both
sides link to it by that coordinate (never by symbol):

```
client op  -CALLS_API->  APIEndpoint {Query.user}  <-EXPOSES_ENDPOINT-  resolver
client op  -INVOKES {via: graphql}->  resolver
```

So the endpoint-aware tooling (`trace_entrypoint` from an endpoint, cross-seam reachability) works for
GraphQL as-is.

**Detects (v1, root coordinates `Query`/`Mutation`/`Subscription.field`):**
- **Schema** — `.graphql`/`.gql`/`.graphqls` files and `gql` schema literals (incl. module-level `type_defs = gql(...)`).
- **Clients** — `gql`/`graphql` documents inline in a function, or as a module-level constant
  (`const GET_USER = gql...`) credited to every function that uses it (`useQuery(GET_USER)`).
- **Resolvers** — methods on a root type (Strawberry, graphql-ruby, Graphene `resolve_<field>`, Go gqlgen
  `queryResolver`), Ariadne `@query.field(...)`, graphql-js/Apollo resolver maps (in a function or at module level).

Idempotent and order-independent; a client-only repo stitches against a schema another repo declared.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[graphql]"           # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/graphql/LICENSE).
