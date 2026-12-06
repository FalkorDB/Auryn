"""GraphQL seam -- GraphQL is an HTTP API, so it rides the HTTP seam's existing vocabulary (ADR 0006)
instead of minting its own: no new node label, no new relationship type.

A GraphQL schema is a CONTRACT between a client and a server written in possibly different languages:

    type Query { user(id: ID!): User }

Each ROOT field (`Query.user`, `Mutation.createOrder`) is an operation the server exposes -- i.e. an
`APIEndpoint`, keyed by schema coordinate rather than URL route (`graphql://Query/user`, `route`
`Query.user`, `http_method` `QUERY`/`MUTATION`/`SUBSCRIPTION`, `protocol` `graphql`). The client's `gql`
operation and the server's resolver are linked to it by that coordinate -- never by symbol:

    client -CALLS_API-> APIEndpoint {Query.user} <-EXPOSES_ENDPOINT- resolver
    client -INVOKES {via:"graphql"}-> resolver          (the collapsed V the traversal tools follow)

so everything built for HTTP endpoints (trace_entrypoint entering via an endpoint, the cross-seam
closure, endpoint rendering) works for GraphQL unchanged. Mirrors the gRPC/HTTP stitches: idempotent +
order-independent -- it owns its `protocol:'graphql'` endpoints and its `graphql-stitch`-provenance
edges, rebuilt from the current source each run; the HTTP stitch leaves `protocol:'graphql'` endpoints
alone. A no-schema source stitches its resolvers/clients against a schema another repo defined
(cross-repo), and never wipes that contract.

v1 keys on ROOT coordinates, which both sides recover locally; nested fields (`User.posts`) would need
a schema-join on the client side and are out of scope."""

from __future__ import annotations

import logging
import re

from auryn.core import graphql_seam as gs
from auryn.core.graph_client import GraphWriter, semantic_label
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema

logger = logging.getLogger("auryn.graphql")

_EXCLUDED_DIR_NAMES = frozenset(
    {".git", "node_modules", "vendor", "dist", "build", "target", ".idea", ".vscode"})
_SDL_SUFFIXES = (".graphql", ".gql", ".graphqls")

# the HTTP seam's shared endpoint node (declared here too so the route index exists if this runs first).
_SCHEMA = [NodeSchema(label="APIEndpoint", indexed_properties=("route",))]
_PROTOCOL = "graphql"
_PROV = "graphql-stitch"

_ROOT_TYPES = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}
# a resolver-map object literal `{ Query: { user ... }, Mutation: {...} }` in graphql-js / Apollo source.
_MAP_TYPE_BLOCK = re.compile(r"\b(Query|Mutation|Subscription)\s*:\s*\{")
# an Ariadne resolver decorator: `@query.field("user")` / `@mutation.field('createOrder')`.
_ARIADNE_FIELD = re.compile(r"""(\w+)\.field\(\s*['"]([^'"]+)['"]""")


def run(writer: GraphWriter, source, target_sha: str) -> dict | None:
    """GraphEnrichment entrypoint. Reads the GraphQL schema (SDL files + `gql` schema literals), mints
    the contract, and links clients + resolvers to it. None when there is no schema to tie against."""
    return stitch(writer, source, target_sha)


def stitch(writer: GraphWriter, source, target_sha: str) -> dict | None:
    file_texts = _read_sdl_files(source, target_sha)
    node_gql = _scan_source_nodes(writer)  # [(id, label, [gql literal strings])] -- callable bodies
    modules = _read_gql_modules(writer, source, target_sha, node_gql)  # [(module id|None, label, text)]

    sdl_texts = [t for t in file_texts if gs.is_sdl(t)]
    sdl_texts += [lit for _id, _lbl, lits in node_gql for lit in lits if gs.is_sdl(lit)]
    sdl_texts += [lit for _id, _lbl, text in modules for lit in gs.gql_literals(text) if gs.is_sdl(lit)]
    fields = [f for t in sdl_texts for f in gs.parse_sdl(t)]

    writer.setup_schema(_SCHEMA)
    _clear_links(writer)  # always rebuild the link edges from scratch (idempotent)
    if fields:
        _clear_contract(writer)  # this source owns the schema -> rebuild the contract from it
        nodes, index = _build_contract(fields)
        writer.merge_nodes(nodes)
    else:
        index = _read_contract_from_graph(writer)  # stitch against a schema another repo defined
        if not index:
            return None

    map_edges = _resolver_map_edges(writer, index)
    link_edges = (_client_edges(node_gql, index)
                  + _module_client_edges(writer, modules, index, node_gql)
                  + _resolver_method_edges(writer, index)
                  + _resolver_decorator_edges(writer, index)
                  + map_edges
                  + _module_resolver_map_edges(modules, index, {e.to_key["id"] for e in map_edges}))
    # one (resolver, field) pair can surface from two detectors (a method that also sits in a resolver
    # map). merge_edges would collapse them, but dedup so the report counts DISTINCT links.
    seen: set[tuple] = set()
    deduped: list[GraphEdge] = []
    for e in link_edges:
        key = (e.rel_type, e.from_key.get("id"), e.to_key.get("id"))
        if key not in seen:
            seen.add(key)
            deduped.append(e)
    if deduped:
        writer.merge_edges(deduped)
    invokes = _build_invokes_edges(writer)
    if invokes:
        writer.merge_edges(invokes)
    _recompute_resolved(writer)

    n_calls = sum(1 for e in deduped if e.rel_type == "CALLS_API")
    report = {"operations": len(set(index.values())), "calls_api": n_calls,
              "exposes": len(deduped) - n_calls, "invokes": len(invokes)}
    logger.info("GraphQL stitch: %s", report)
    return report


# ---- idempotency: own and rebuild the whole derived layer each run ---------------------------------

def _clear_links(writer: GraphWriter) -> None:
    """Drop this hook's link edges (by provenance -- the HTTP seam's edges are untouched) so a re-run
    rebuilds them from the current graph (idempotent)."""
    for rel in ("CALLS_API", "EXPOSES_ENDPOINT", "INVOKES"):
        writer.query(f"MATCH ()-[r:{rel}]->() WHERE r.provenance = $p DELETE r", {"p": _PROV})


def _clear_contract(writer: GraphWriter) -> None:
    """Drop the minted schema layer -- only when THIS source re-declares the schema, so a resolver-only
    or client-only repo never wipes a contract another repo owns (the gRPC cross-repo guard)."""
    writer.query("MATCH (e:APIEndpoint) WHERE e.protocol = $p DETACH DELETE e", {"p": _PROTOCOL})


# ---- schema contract -------------------------------------------------------------------------------

def _read_sdl_files(source, target_sha: str) -> list[str]:
    """The text of every `.graphql`/`.gql`/`.graphqls` file the ingest source lists."""
    out: list[str] = []
    for suffix in _SDL_SUFFIXES:
        for _path, blob_sha in source.list_files(target_sha, suffix, set(_EXCLUDED_DIR_NAMES)):
            try:
                out.append(source.read_blob(blob_sha).decode("utf-8", "replace"))
            except Exception as e:  # noqa: BLE001 -- one unreadable file must never fail the whole stitch
                logger.debug("GraphQL stitch: skipping unreadable %s: %s", _path, e)
    return out


_VERB = {"Query": "QUERY", "Mutation": "MUTATION", "Subscription": "SUBSCRIPTION"}


def _build_contract(fields):
    """One `APIEndpoint` per ROOT field (`Query`/`Mutation`/`Subscription`) -- the operations a client can
    send. Nested object fields are not endpoints and aren't linked in v1, so they aren't minted.
    Returns (nodes, index) where index maps norm_key(Type, field) -> endpoint id."""
    nodes: list[GraphNode] = []
    index: dict[tuple[str, str], str] = {}
    for f in fields:
        verb = _VERB.get(f.type_name)
        if verb is None:
            continue
        eid = gs.field_id(f.type_name, f.field)
        if eid not in index.values():
            nodes.append(GraphNode("APIEndpoint", {"id": eid}, {
                "name": f.field, "route": gs.human_key(f.type_name, f.field), "http_method": verb,
                "protocol": _PROTOCOL, "returns": f.field_type, "provenance": "graphql-schema"}))
        index[gs.norm_key(f.type_name, f.field)] = eid
    return nodes, index


def _read_contract_from_graph(writer: GraphWriter) -> dict[tuple[str, str], str]:
    """The schema contract already in the graph (another repo declared it): norm_key -> endpoint id."""
    index: dict[tuple[str, str], str] = {}
    for route, eid in writer.ro_query(
        "MATCH (e:APIEndpoint) WHERE e.protocol = $p RETURN e.route, e.id", {"p": _PROTOCOL}
    ).result_set:
        type_name, _, field = str(route).partition(".")
        index[gs.norm_key(type_name, field)] = str(eid)
    return index


def _build_invokes_edges(writer: GraphWriter) -> list[GraphEdge]:
    """The HTTP seam's derived `caller -INVOKES-> handler` shortcut, for GraphQL: the endpoint is a "V"
    (both sides point INTO it), which a one-direction reachability walk (who_calls, impact_of) can't
    turn; INVOKES collapses it into one call-like edge. Callable-to-callable only, like HTTP (a
    module-level resolver map keeps its EXPOSES_ENDPOINT but gets no INVOKES)."""
    rows = writer.ro_query(
        "MATCH (caller)-[:CALLS_API]->(e:APIEndpoint)<-[:EXPOSES_ENDPOINT]-(handler) "
        "WHERE e.protocol = $p AND (caller:Function OR caller:Method) "
        "AND (handler:Function OR handler:Method) AND caller.id <> handler.id "
        f"RETURN DISTINCT caller.id, {semantic_label('caller')}, handler.id, {semantic_label('handler')}",
        {"p": _PROTOCOL},
    ).result_set
    return [GraphEdge("INVOKES", str(cl), {"id": str(c)}, str(hl), {"id": str(h)},
                      {"provenance": _PROV, "via": _PROTOCOL}) for c, cl, h, hl in rows]


def _recompute_resolved(writer: GraphWriter) -> None:
    """`resolved` = does any resolver expose this operation? (the HTTP seam's flag, same meaning)."""
    writer.query(
        "MATCH (e:APIEndpoint) WHERE e.protocol = $p OPTIONAL MATCH ()-[x:EXPOSES_ENDPOINT]->(e) "
        "WITH e, count(x) AS n SET e.resolved = n > 0", {"p": _PROTOCOL})


# ---- the code sides --------------------------------------------------------------------------------

def _scan_source_nodes(writer: GraphWriter):
    """(id, label, [gql literal strings]) for Function/Method/Module nodes whose source embeds a
    `gql`/`graphql` document -- the cheap CONTAINS pre-filter avoids reading every body in the graph."""
    out = []
    for cid, lbl, src in writer.ro_query(
        f"MATCH (c) WHERE (c:Function OR c:Method OR c:Module) AND c.source IS NOT NULL "
        f"AND (c.source CONTAINS 'gql' OR c.source CONTAINS 'graphql') "
        f"RETURN c.id, {semantic_label('c')}, c.source"
    ).result_set:
        lits = gs.gql_literals(str(src))
        if lits:
            out.append((str(cid), str(lbl), lits))
    return out


# GraphQL client/server libraries, matched as a case-insensitive substring of an imported module's name or
# of a dependency manifest (`@apollo/client`, `apollo-server`, `graphql-tag`, `urql`, `ariadne`,
# `strawberry-graphql`, `graphene`, `graphql-ruby`, `gqlgen`...).
_GQL_LIBS = ("graphql", "gql", "apollo", "urql", "relay", "ariadne", "strawberry", "graphene")
_MANIFESTS = ("package.json", "requirements.txt", "pyproject.toml", "Pipfile", "Gemfile", "go.mod")
# host-language files that can embed GraphQL documents / resolver maps at module level.
_HOST_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".py", ".rb")
_HOST_HINTS = (b"gql", b"graphql", b"Query", b"Mutation", b"Subscription")


def _uses_graphql(writer: GraphWriter, source, target_sha: str, files, node_gql) -> bool:
    """Repo-level gate for the file pass: does ANYTHING say this repo speaks GraphQL? Module nodes carry
    no `source`, and module-level GraphQL can leave no trace in the graph at all (a CommonJS
    `require('apollo-server')` + `const typeDefs = gql...`), so the only complete view is the file text --
    but reading every host file on every resync is a repo-sized cost. Gate it on cheap signals so a repo
    without GraphQL (the common case) pays a listing + a few small manifest reads, never a full scan."""
    if node_gql or any(p.endswith(_SDL_SUFFIXES) for p in files):
        return True
    if writer.ro_query(
        "MATCH (:Module)-[:IMPORTS]->(x) WHERE x.name IS NOT NULL "
        "AND any(lib IN $libs WHERE toLower(x.name) CONTAINS lib) RETURN 1 LIMIT 1",
        {"libs": list(_GQL_LIBS)},
    ).result_set:
        return True
    for path, blob in files.items():
        if path.rsplit("/", 1)[-1] in _MANIFESTS or path.rsplit("/", 1)[-1].startswith("requirements"):
            text = _read(source, path, blob)
            if text and any(lib in text.lower() for lib in _GQL_LIBS):
                return True
    return False


def _read(source, path: str, blob) -> str | None:
    try:
        return source.read_blob(blob).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001 -- one unreadable file must never fail the whole stitch
        logger.debug("GraphQL stitch: skipping unreadable %s: %s", path, e)
        return None


def _read_gql_modules(writer: GraphWriter, source, target_sha: str, node_gql):
    """(module id | None, label | None, file text) for every host-language file that may hold
    module-level GraphQL -- schema literals, `const GET_USER = gql...` documents, resolver maps -- which
    the per-callable scan can't see. Empty unless the repo-level gate fires; then a byte pre-filter keeps
    only files mentioning GraphQL-ish tokens. A file with no Module node still contributes its schema."""
    files = dict(source.list_files(target_sha, "", set(_EXCLUDED_DIR_NAMES)))  # path -> blob (no reads)
    if not _uses_graphql(writer, source, target_sha, files, node_gql):
        return []
    texts: dict[str, str] = {}
    for path, blob in files.items():
        if path.endswith(_HOST_SUFFIXES):
            text = _read(source, path, blob)
            if text and any(h in text.encode("utf-8", "ignore") for h in _HOST_HINTS):
                texts[path] = text
    if not texts:
        return []
    # Python modules key their file as `file_path`, the JS/TS family as `path`.
    mod_by_path = {str(p): (str(mid), str(lbl)) for mid, lbl, p in writer.ro_query(
        f"MATCH (m:Module) WHERE coalesce(m.file_path, m.path) IN $paths "
        f"RETURN m.id, {semantic_label('m')}, coalesce(m.file_path, m.path)",
        {"paths": list(texts)},
    ).result_set}
    return [(*mod_by_path.get(p, (None, None)), t) for p, t in texts.items()]


def _module_client_edges(writer: GraphWriter, modules, index, node_gql) -> list[GraphEdge]:
    """Module-level operations. The dominant Apollo/urql shape defines the document once at the top of a
    file (`const GET_USER = gql...`) and USES it in a component/function (`useQuery(GET_USER)`), so the
    caller is every callable whose body names the constant; an unassigned module-level operation is
    attributed to the module itself -- unless that same literal sits inside a callable's body (the
    per-callable scan already credited the callable; the module text just contains it too)."""
    in_callables = {lit for _id, _lbl, lits in node_gql for lit in lits}
    by_name: dict[str, set[str]] = {}
    edges: list[GraphEdge] = []
    for mid, mlbl, text in modules:
        for start, lit in gs.gql_literal_spans(text):
            if gs.is_sdl(lit):
                continue
            fids = {index[k] for k in (gs.norm_key(t, f) for t, f in gs.operation_root_fields(lit)) if k in index}
            if not fids:
                continue
            name = gs.assigned_name(text, start)
            if name:
                by_name.setdefault(name, set()).update(fids)
            elif mid is not None and lit not in in_callables:
                edges += [GraphEdge("CALLS_API", mlbl, {"id": mid}, "APIEndpoint", {"id": fid},
                                    {"resolution": "name", "provenance": _PROV}) for fid in fids]
    if not by_name:
        return edges
    names = sorted(by_name)
    word = re.compile(r"(?<![\w$])(" + "|".join(re.escape(n) for n in names) + r")(?![\w$])")
    for cid, lbl, src in writer.ro_query(
        f"MATCH (c) WHERE (c:Function OR c:Method) AND c.source IS NOT NULL "
        f"AND any(n IN $names WHERE c.source CONTAINS n) RETURN c.id, {semantic_label('c')}, c.source",
        {"names": names},
    ).result_set:
        for used in set(word.findall(str(src))):
            for fid in by_name[used]:
                edges.append(GraphEdge("CALLS_API", str(lbl), {"id": str(cid)}, "APIEndpoint", {"id": fid},
                                       {"resolution": "name", "provenance": _PROV,
                                        "via": "document-constant"}))
    return edges


def _module_resolver_map_edges(modules, index, covered: set[str]) -> list[GraphEdge]:
    """A resolver map declared at MODULE level (`const resolvers = { Query: {...} }`, the common Apollo
    layout) resolves its fields from the module. Fields already linked from a callable's own map are
    skipped, so a map inside a function isn't double-attributed to its module."""
    edges: list[GraphEdge] = []
    for mid, mlbl, text in modules:
        if mid is None:
            continue
        for root, field in _resolver_map_fields(text):
            fid = index.get(gs.norm_key(root, field))
            if fid and fid not in covered:
                covered.add(fid)
                edges.append(GraphEdge("EXPOSES_ENDPOINT", mlbl, {"id": mid}, "APIEndpoint", {"id": fid},
                                       {"provenance": _PROV, "via": "resolver-map"}))
    return edges


def _client_edges(node_gql, index) -> list[GraphEdge]:
    """A node holding a `gql` OPERATION calls each root operation it selects: CALLS_API -> APIEndpoint."""
    edges: list[GraphEdge] = []
    for cid, lbl, lits in node_gql:
        for lit in lits:
            if gs.is_sdl(lit):
                continue
            for type_name, field in gs.operation_root_fields(lit):
                fid = index.get(gs.norm_key(type_name, field))
                if fid:
                    edges.append(GraphEdge("CALLS_API", lbl, {"id": cid}, "APIEndpoint", {"id": fid},
                                           {"resolution": "name", "provenance": _PROV}))
    return edges


def _resolver_method_edges(writer: GraphWriter, index) -> list[GraphEdge]:
    """A METHOD whose (owner type, method) matches a schema coordinate resolves it. Framework-agnostic
    via three normalizations against the declared schema (so only real fields link, keeping it precise):
      - direct:        class `Query` method `user`         -> Query.user   (Strawberry, graphql-ruby, HotChocolate)
      - `resolve_`:    class `Query` method `resolve_user` -> Query.user   (Graphene)
      - `<T>Resolver`: struct `queryResolver` method `User`-> Query.user   (Go gqlgen)."""
    edges: list[GraphEdge] = []
    for owner, mid, mname, mlabel in writer.ro_query(
        f"MATCH (o)-[:HAS_METHOD]->(m) WHERE o.name IS NOT NULL AND m.name IS NOT NULL "
        f"RETURN o.name, m.id, m.name, {semantic_label('m')}"
    ).result_set:
        owner, mname = str(owner), str(mname)
        for type_name, field in _coordinate_candidates(owner, mname):
            fid = index.get(gs.norm_key(type_name, field))
            if fid:
                edges.append(GraphEdge("EXPOSES_ENDPOINT", str(mlabel), {"id": str(mid)}, "APIEndpoint",
                                       {"id": fid}, {"provenance": _PROV}))
                break  # one match is enough; don't double-link the same method
    return edges


def _coordinate_candidates(owner: str, method: str):
    """The (type, field) coordinates a method named `method` on a type named `owner` could resolve."""
    yield owner, method                                   # direct (Strawberry / ruby / HotChocolate)
    if method.startswith("resolve_") and len(method) > 8:
        yield owner, method[8:]                           # Graphene `resolve_<field>`
    low = owner.lower()
    for kw, root in _ROOT_TYPES.items():                 # Go gqlgen `<kw>Resolver`
        if low == f"{kw}resolver":
            yield root, method
    if low.endswith("resolver") and len(owner) > 8:      # a generic `<Type>Resolver`
        yield owner[:-8], method


def _resolver_decorator_edges(writer: GraphWriter, index) -> list[GraphEdge]:
    """Ariadne-style `@query.field("user")` decorators: the binder name picks the root type (the common
    `query`/`mutation`/`subscription` convention) and the string literal IS the field."""
    edges: list[GraphEdge] = []
    for cid, clabel, decorators in writer.ro_query(
        f"MATCH (c) WHERE (c:Function OR c:Method) AND c.decorators IS NOT NULL "
        f"RETURN c.id, {semantic_label('c')}, c.decorators"
    ).result_set:
        for dec in (decorators or []):
            dm = _ARIADNE_FIELD.search(str(dec))
            if not dm:
                continue
            root = _ROOT_TYPES.get(dm.group(1).lower())
            if not root:
                continue  # a non-root binder (ObjectType("User")) -> nested, out of v1 scope
            fid = index.get(gs.norm_key(root, dm.group(2)))
            if fid:
                edges.append(GraphEdge("EXPOSES_ENDPOINT", str(clabel), {"id": str(cid)}, "APIEndpoint",
                                       {"id": fid}, {"provenance": _PROV}))
    return edges


def _resolver_map_edges(writer: GraphWriter, index) -> list[GraphEdge]:
    """graphql-js / Apollo resolver map `{ Query: { user ... }, Mutation: {...} }`. There's no separate
    node per inline resolver fn, so link the MODULE/function DEFINING the map to each field it serves
    (best-effort, module-level). Schema-constrained (only declared fields link) to stay precise."""
    edges: list[GraphEdge] = []
    seen: set[tuple[str, str]] = set()
    for cid, lbl, src in writer.ro_query(
        f"MATCH (c) WHERE (c:Function OR c:Method OR c:Module) AND c.source IS NOT NULL "
        f"AND (c.source CONTAINS 'Query:' OR c.source CONTAINS 'Mutation:' OR c.source CONTAINS 'Subscription:') "
        f"RETURN c.id, {semantic_label('c')}, c.source"
    ).result_set:
        for root, field in _resolver_map_fields(str(src)):
            fid = index.get(gs.norm_key(root, field))
            if fid and (str(cid), fid) not in seen:
                seen.add((str(cid), fid))
                edges.append(GraphEdge("EXPOSES_ENDPOINT", str(lbl), {"id": str(cid)}, "APIEndpoint",
                                       {"id": fid}, {"provenance": _PROV, "via": "resolver-map"}))
    return edges


def _resolver_map_fields(src: str) -> list[tuple[str, str]]:
    """(root type, field) for every `Query: { field ... }` block of a resolver-map object literal."""
    out: list[tuple[str, str]] = []
    for m in _MAP_TYPE_BLOCK.finditer(src):
        open_idx = m.end() - 1
        body = src[open_idx + 1: gs._matching_brace(src, open_idx)]
        out += [(m.group(1), field) for field in _object_keys(body)]
    return out


def _object_keys(body: str) -> list[str]:
    """Top-level `key:` identifiers of a JS object-literal body (depth 0 only -- nested `{}`/`[]`/`()`
    and strings stepped over). `{ user: fn, me: viewer, nested: { x } }` -> ['user', 'me', 'nested']."""
    keys: list[str] = []
    i, n, depth = 0, len(body), 0
    while i < n:
        ch = body[i]
        if ch in "{[(":
            depth += 1
        elif ch in "}])":
            depth -= 1
        elif ch in "'\"`":  # skip a string literal
            q = ch
            i += 1
            while i < n and body[i] != q:
                i += 2 if body[i] == "\\" else 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (body[j].isalnum() or body[j] == "_"):
                j += 1
            k = j
            while k < n and body[k] in " \t\r\n":
                k += 1
            if k < n and body[k] == ":":
                keys.append(body[i:j])
            i = j
            continue
        i += 1
    return keys
