"""GraphQL seam -- GraphQL is an HTTP API, so it rides the HTTP seam's existing vocabulary (ADR 0006)
instead of minting its own: no new node label, no new relationship type.

A GraphQL schema is a CONTRACT between a client and a server written in possibly different languages:

    type Query { user(id: ID!): User }

Each ROOT field (`Query.user`, `Mutation.createOrder`) is an operation the server exposes -- i.e. an
`APIEndpoint`, keyed by schema coordinate rather than URL route (`graphql://Query/user`, `route`
`Query.user`, `http_method` `QUERY`/`MUTATION`/`SUBSCRIPTION`, `protocol` `graphql`). The client's `gql`
operation and the server's resolver are linked to it by that coordinate -- never by symbol:

    client -CALLS_API-> APIEndpoint {Query.user} <-EXPOSES_ENDPOINT- resolver
    client -INVOKES {via:"graphql"}-> resolver     (callable-to-callable: the collapsed V the
                                                    traversal tools follow)

so everything built for HTTP endpoints (traversals entering via an endpoint, the cross-seam
closure, endpoint rendering) works for GraphQL unchanged.

Multi-repo correctness (one shared graph, each repo stitched in its own ingest):
  - Every LINK is rebuilt graph-wide from facts stored in the graph, so stitching repo B can always
    rebuild repo A's links. Facts only visible in a file's MODULE-level text (a `const GET_USER = gql...`
    document, a module-level resolver map) are persisted on that file's Module node
    (`graphql_facts`) when its own repo is stitched -- callable-level facts come from `source`.
  - The CONTRACT is reconciled per owner: each endpoint carries `declared_by` (the schema sources that
    declare it). A run replaces only the owners it can see (this source's schema files/module literals,
    and every callable-embedded schema in the graph); an endpoint is deleted only once no owner declares
    it, and is otherwise MERGEd in place, keeping every edge on it.
  - Everything is computed before anything is written, so a failure mid-way leaves the previous layer.

v1 keys on ROOT coordinates, which both sides recover locally; nested fields (`User.posts`) would need
a schema-join on the client side and are out of scope."""

from __future__ import annotations

import logging
import re
from collections import Counter

from auryn.core import graphql_seam as gs
from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, ro_rows_chunked, semantic_label, write_chunked
from auryn.core.graph_model import GraphEdge, NodeSchema
from auryn.core.graph_sync import fingerprint
from auryn.core.local_source import read_blob_or_skip

logger = logging.getLogger("auryn.graphql")

_EXCLUDED_DIR_NAMES = frozenset(
    {".git", "node_modules", "vendor", "dist", "build", "target", ".idea", ".vscode"})
_SDL_SUFFIXES = (".graphql", ".gql", ".graphqls")

# the HTTP seam's shared endpoint node (declared here too so the route index exists if this runs first).
_SCHEMA = [NodeSchema(label="APIEndpoint", indexed_properties=("route",))]
_PROTOCOL = "graphql"
_PROV = "graphql-stitch"
_VERB = {"Query": "QUERY", "Mutation": "MUTATION", "Subscription": "SUBSCRIPTION"}

# a resolver-map object literal `{ Query: { user ... }, Mutation: {...} }` in graphql-js / Apollo source.
_MAP_TYPE_BLOCK = re.compile(r"\b(Query|Mutation|Subscription)\s*:\s*\{")
# an Ariadne resolver decorator: `@query.field("user")` / `@mutation.field('createOrder')`.
_ARIADNE_FIELD = re.compile(r"""(\w+)\.field\(\s*['"]([^'"]+)['"]""")

# GraphQL client/server libraries, matched as a case-insensitive substring of an imported module's name or
# of a dependency manifest (`@apollo/client`, `apollo-server`, `graphql-tag`, `urql`, `ariadne`,
# `strawberry-graphql`, `graphene`, `graphql-ruby`, `gqlgen`...).
_GQL_LIBS = ("graphql", "gql", "apollo", "urql", "relay-runtime", "react-relay", "ariadne",
             "strawberry-graphql", "graphene")
_MANIFESTS = ("package.json", "requirements.txt", "pyproject.toml", "Pipfile", "Gemfile", "go.mod")
# host-language files that can embed GraphQL documents / resolver maps at module level.
_HOST_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".py", ".rb")
_HOST_HINTS = (b"gql", b"graphql", b"Query", b"Mutation", b"Subscription")


def run(writer: GraphWriter, source, target_sha: str) -> dict | None:
    """GraphEnrichment entrypoint. Reads the GraphQL schema (SDL files + `gql` schema literals), mints
    the contract, and links clients + resolvers to it. None when there is no contract to tie against."""
    return stitch(writer, source, target_sha)


def stitch(writer: GraphWriter, source, target_sha: str) -> dict | None:
    # ---- the gate: does THIS source speak GraphQL? (no graph reads) ----
    # This hook runs after every ingest of every repo; a repo without GraphQL must cost ~nothing. The
    # signals are free or nearly so: a schema file in the listing, or a GraphQL library in a dependency
    # manifest. A source that fails both only gets a cleanup pass, and only if it contributed before.
    files = dict(source.list_files(target_sha, "", set(_EXCLUDED_DIR_NAMES)))  # path -> blob, no reads
    owner = f"src:{_source_key(source)}"
    speaks = _speaks_graphql(source, files)
    if speaks is None:  # raise (not return): a failed hook isn't stamped, so the next sync retries it
        raise OSError("GraphQL stitch: a dependency manifest is unreadable; the GraphQL layer was left as is")
    if speaks:
        writer.setup_schema(_SCHEMA)  # before any read: also brings a fresh graph's key into existence
        project = _this_project(writer, files)
    else:
        try:
            contributed, project = _prior_contribution(writer, owner, files)
        except Exception as e:  # a never-written graph key has nothing to stitch or clean
            if "empty key" in str(e):
                return None
            raise
        if not contributed:
            return None

    existing = _existing_contract(writer)  # id -> (route, declared_by)
    callables = _graphql_callables(writer)  # [(id, label, name, source)] whose body may hold GraphQL
    callable_lits = [(cid, lbl, gs.gql_literals(src, _hash_comments(cid))) for cid, lbl, _n, src in callables]
    callable_lits = [row for row in callable_lits if row[2]]

    # ---- this source's file-level view ----
    sdl_texts, sdl_ok = _read_sdl_files(source, files)
    modules, modules_ok = _read_modules(writer, source, files, project) if speaks else ([], True)
    complete = sdl_ok and modules_ok  # an unreadable file must never shrink this source's contribution
    module_facts = {mid: _module_facts(text, path, mid, callables) for mid, path, text in modules if mid}
    sdl_texts += [lit for _mid, path, text in modules for lit in gs.gql_literals(text, _hash_comments(path))
                  if gs.is_sdl(lit)]

    # ---- the contract, reconciled per owner ----
    desired: dict[str, tuple[gs.SchemaField, set[str]]] = {}
    if complete:
        _declare(desired, [f for t in sdl_texts for f in gs.parse_sdl(t)], owner)
    for cid, _lbl, lits in callable_lits:
        _declare(desired, [f for lit in lits if gs.is_sdl(lit) for f in gs.parse_sdl(lit)], f"fn:{cid}")
    # Per endpoint, the owners this run drops: the `fn:` owners it SAW on that endpoint at read time that
    # no longer declare it (a callable that stopped declaring the field, or is gone), and this source's
    # owner when its read was complete. An owner a concurrent stitch added after our read isn't in what we
    # saw, so it's never ours to remove.
    drops: dict[str, list[str]] = {}
    for eid in set(existing) | set(desired):
        now = desired[eid][1] if eid in desired else set()
        seen = existing[eid][1] if eid in existing else []
        d = {o for o in seen if o.startswith("fn:") and o not in now}
        if complete:
            d.add(owner)
        drops[eid] = sorted(d - now)

    final: dict[str, set[str]] = {}  # the predicted contract, for this run's in-memory link build
    for eid, (_route, owners) in existing.items():
        kept = {o for o in owners if o not in drops[eid]}
        if kept:
            final[eid] = kept
    for eid, (_f, owners) in desired.items():
        final.setdefault(eid, set()).update(owners)
    if not final and not existing:
        _persist_module_facts(writer, project, module_facts, clear_stale=complete)  # for a later schema
        if not complete:
            raise OSError("GraphQL stitch: some files were unreadable; will retry on the next sync")
        return None
    routes = {eid: existing[eid][0] for eid in final if eid in existing}
    routes.update({eid: gs.human_key(f.type_name, f.field) for eid, (f, _o) in desired.items()})
    index = _Index({eid: routes[eid] for eid in final})

    # ---- the links, rebuilt graph-wide (in memory) ----
    all_facts = _all_module_facts(writer, module_facts, project if complete else None)
    links = _dedup(
        _client_edges(callable_lits, index)
        + _module_client_edges(writer, all_facts, index)
        + _resolver_method_edges(writer, index)
        + _resolver_decorator_edges(writer, index)
        + _resolver_map_edges(writer, callables, index)
        + _module_resolver_map_edges(writer, all_facts, index))

    # ---- write: contract, facts, links (everything above was read-only) ----
    writer.setup_schema(_SCHEMA)
    _write_contract(writer, desired, existing, drops)
    _persist_module_facts(writer, project, module_facts, clear_stale=complete)
    _clear_links(writer)
    if links:
        writer.merge_edges(links)
    invokes = _build_invokes_edges(writer)
    if invokes:
        writer.merge_edges(invokes)
    _recompute_resolved(writer)

    if not complete:  # the safe part is done; fail the hook so it isn't stamped and the next sync retries
        raise OSError("GraphQL stitch: some files were unreadable; this source's schema and module facts "
                      "were left as is")
    n_calls = sum(1 for e in links if e.rel_type == "CALLS_API")
    report = {"operations": len(final), "calls_api": n_calls, "exposes": len(links) - n_calls,
              "invokes": len(invokes)}
    logger.info("GraphQL stitch: %s", report)
    return report


def _hash_comments(path_or_id: str) -> bool:
    """Is `#` a comment in this host language (Python/Ruby)? By file suffix or node-id scheme."""
    return path_or_id.endswith((".py", ".rb")) or path_or_id.startswith(("python://", "ruby://"))


def _prior_contribution(writer: GraphWriter, owner: str, files) -> tuple[bool, str | None]:
    """(did this source contribute GraphQL before?, its project) -- for a source that no longer speaks
    GraphQL, so its schema ownership, module facts and links can be cleaned up. Two LIMIT-1 probes
    settle the common case (no GraphQL anywhere in the graph) without resolving the project."""
    any_ops = writer.ro_query(
        "MATCH (e:APIEndpoint) WHERE e.protocol = $p RETURN 1 LIMIT 1", {"p": _PROTOCOL}).result_set
    any_facts = writer.ro_query(
        "MATCH (m:Module) WHERE m.graphql_facts IS NOT NULL RETURN 1 LIMIT 1").result_set
    if not any_ops and not any_facts:
        return False, None
    if not files:
        # A source with no files at all is a repo that was just removed (`forget` re-runs the hooks
        # with one): its links and module facts went with it, so nothing here can attribute them. Run
        # the graph-wide rebuild -- it drops this source's declarations and recomputes `resolved` from
        # the resolvers that are left.
        return True, None
    if any_ops and writer.ro_query(
            "MATCH (e:APIEndpoint) WHERE e.protocol = $p AND $o IN e.declared_by RETURN 1 LIMIT 1",
            {"p": _PROTOCOL, "o": owner}).result_set:
        return True, _this_project(writer, files)
    project = _this_project(writer, files)
    if project is None:
        return False, None
    seg = f"://{project}/"
    if any_facts and writer.ro_query(
            "MATCH (m:Module) WHERE m.graphql_facts IS NOT NULL AND m.id CONTAINS $seg RETURN 1 LIMIT 1",
            {"seg": seg}).result_set:
        return True, project
    if any_ops and writer.ro_query(
            "MATCH (c)-[r:CALLS_API|EXPOSES_ENDPOINT]->(e:APIEndpoint) WHERE r.provenance = $prov "
            "AND c.id CONTAINS $seg RETURN 1 LIMIT 1", {"prov": _PROV, "seg": seg}).result_set:
        return True, project
    return False, None


def _write_contract(writer: GraphWriter, desired, existing, drops: dict[str, list[str]]) -> None:
    """Apply the contract. Each endpoint is created AND its `declared_by` updated in the same statement,
    relative to what's stored at write time: remove this run's per-endpoint `drops`, then add the current
    owners. An endpoint this run touched and left owner-less is deleted in that same statement; nothing
    else is swept. So a concurrent stitch can neither lose an owner it added after our read nor have its
    fresh endpoint deleted under it."""
    keep = "[o IN coalesce(e.declared_by, []) WHERE NOT o IN r.drop AND NOT o IN r.owners]"
    rows = []
    for eid, (f, owners) in desired.items():
        props = {"name": f.field, "route": gs.human_key(f.type_name, f.field), "http_method": _VERB[f.type_name],
                 "returns": f.field_type, "protocol": _PROTOCOL, "provenance": "graphql-schema"}
        rows.append({"id": eid, "owners": sorted(owners), "drop": drops.get(eid, []),
                     "props": {**props, "_fingerprint": fingerprint(props)}})
    if rows:
        writer.query(
            f"UNWIND $rows AS r MERGE (e:APIEndpoint {{id: r.id}}) "
            f"SET e:{SHARED_NODE_LABEL}, e += r.props, e.declared_by = {keep} + r.owners", {"rows": rows})
    gone = [{"id": eid, "owners": [], "drop": drops.get(eid, [])} for eid in existing if eid not in desired]
    if gone:
        writer.query(
            f"UNWIND $rows AS r MATCH (e:APIEndpoint {{id: r.id}}) SET e.declared_by = {keep} "
            f"WITH e WHERE size(e.declared_by) = 0 DETACH DELETE e", {"rows": gone})


# ---- the contract ----------------------------------------------------------------------------------

def _declare(desired, fields, owner: str) -> None:
    """Record `owner` as declaring every ROOT field in `fields` (nested object fields aren't
    operations and aren't linked in v1, so they aren't minted)."""
    for f in fields:
        if f.type_name in _VERB:
            eid = gs.field_id(f.type_name, f.field)
            desired.setdefault(eid, (f, set()))[1].add(owner)


def _existing_contract(writer: GraphWriter) -> dict[str, tuple[str, list[str]]]:
    return {str(eid): (str(route), [str(o) for o in (owners or [])]) for eid, route, owners in writer.ro_query(
        "MATCH (e:APIEndpoint) WHERE e.protocol = $p RETURN e.id, e.route, e.declared_by", {"p": _PROTOCOL}
    ).result_set}


def _source_key(source) -> str:
    """A stable identity for the ingest source (its directory or repo URI) -- the schema OWNER key."""
    for attr in ("_root", "_repo_uri", "root", "repo_uri"):
        val = getattr(source, attr, None)
        if val:
            return str(val)
    return type(source).__name__


def _read(source, path: str, blob) -> str | None:
    # One unreadable file never fails the whole stitch; one that changed under the run does.
    raw = read_blob_or_skip(source, blob, path, log=logger, what="GraphQL stitch input")
    return None if raw is None else raw.decode("utf-8", "replace")


def _read_sdl_files(source, files: dict[str, str]) -> tuple[list[str], bool]:
    """(texts of every `.graphql`/`.gql`/`.graphqls` file, all read OK?). A partial read must not
    replace the source's previous contract with a partial one, so the caller skips reconciling it."""
    texts, complete = [], True
    for path, blob in files.items():
        if path.endswith(_SDL_SUFFIXES):
            text = _read(source, path, blob)
            if text is None:
                complete = False
            elif gs.is_sdl(text):
                texts.append(text)
    return texts, complete


class _Index:
    """Schema coordinate -> endpoint id. EXACT match for documents and explicit names (GraphQL is
    case-sensitive); a case-folded lookup only for resolver naming conventions, and only when the folded
    key is unambiguous."""

    def __init__(self, routes: dict[str, str]):
        self.exact: dict[tuple[str, str], str] = {}
        folded: dict[tuple[str, str], list[str]] = {}
        for eid, route in routes.items():
            key = gs.split_key(route)
            self.exact[key] = eid
            folded.setdefault((key[0].lower(), key[1].lower()), []).append(eid)
        self.folded = {k: v[0] for k, v in folded.items() if len(v) == 1}

    def get(self, type_name: str, field: str) -> str | None:
        return self.exact.get((type_name, field))

    def get_convention(self, type_name: str, field: str) -> str | None:
        return self.exact.get((type_name, field)) or self.folded.get((type_name.lower(), field.lower()))


# ---- module-level facts (file text -> persisted on the Module node) --------------------------------

def _speaks_graphql(source, files) -> bool | None:
    """Does this source use GraphQL? A schema file in the listing, or a GraphQL library named in a
    dependency manifest (package.json / requirements / pyproject / Pipfile / Gemfile / go.mod). Reads a
    handful of small manifest files and nothing from the graph. None when a manifest couldn't be read
    and none said yes -- the caller then changes nothing rather than treat the repo as GraphQL-free."""
    if any(p.endswith(_SDL_SUFFIXES) for p in files):
        return True
    unreadable = False
    for path, blob in files.items():
        base = path.rsplit("/", 1)[-1]
        if base in _MANIFESTS or base.startswith("requirements"):
            text = _read(source, path, blob)
            if text is None:
                unreadable = True
            elif any(lib in text.lower() for lib in _GQL_LIBS):
                return True
    return None if unreadable else False


def _project_of(module_id: str) -> str:
    """`ts://shop/module/a.ts` -> `shop` (the project segment every language's ids share)."""
    return module_id.split("://", 1)[-1].split("/", 1)[0]


def _module_rows(writer: GraphWriter, paths: list[str]):
    """(id, label, path) of the Modules at `paths`. Module paths have no usable index (coalesce over two
    props), so this tests every Module row against the list -- callers keep `paths` small (the <= 500
    sample below); repo-sized lookups go through _project_modules instead (#975)."""
    return writer.ro_query(
        f"MATCH (m:Module) WHERE coalesce(m.file_path, m.path) IN $paths "
        f"RETURN m.id, {semantic_label('m')}, coalesce(m.file_path, m.path)", {"paths": paths}
    ).result_set


def _this_project(writer: GraphWriter, files) -> str | None:
    """Which project in the shared graph is THIS source? Module paths are repo-relative, so the same
    `src/server.ts` can exist in two projects; the project whose modules cover the most of this
    source's host files is it."""
    sample = [p for p in files if p.endswith(_HOST_SUFFIXES)][:500]
    if not sample:
        return None
    votes = Counter(_project_of(str(mid)) for mid, _l, _p in _module_rows(writer, sample)).most_common(2)
    if not votes or (len(votes) == 2 and votes[0][1] == votes[1][1]):
        return None  # none, or a tie (the same files ingested as two projects): can't attribute safely
    return votes[0][0]


def _project_modules(writer: GraphWriter, project: str) -> dict[str, str]:
    """{path: module id} for every Module of `project`. One Module scan with a constant-cost id test
    (`CONTAINS '://<project>/'`, re-checked exactly here) and the path match done in Python -- a
    repo-sized `coalesce(path) IN $paths` would re-test every Module against the whole list (#975)."""
    rows = writer.ro_query(
        "MATCH (m:Module) WHERE m.id CONTAINS $needle RETURN m.id, coalesce(m.file_path, m.path)",
        {"needle": f"://{project}/"},
    ).result_set
    return {str(p): str(mid) for mid, p in rows if p is not None and _project_of(str(mid)) == project}


def _read_modules(writer: GraphWriter, source, files, project: str | None):
    """([(module id | None, path, file text)], every read OK?) for the host-language files that may hold
    module-level GraphQL (a byte pre-filter keeps only files mentioning GraphQL-ish tokens). Files bind
    to Module nodes of THIS source's project only; when the project can't be determined, no file binds
    (its schema literals still count, its module facts aren't stored)."""
    texts: dict[str, str] = {}
    complete = True
    for path, blob in files.items():
        if path.endswith(_HOST_SUFFIXES):
            text = _read(source, path, blob)
            if text is None:
                complete = False
            elif any(h in text.encode("utf-8", "ignore") for h in _HOST_HINTS):
                texts[path] = text
    if not texts:
        return [], complete
    mod_by_path: dict[str, str] = {}
    if project is not None:
        mod_by_path = _project_modules(writer, project)
    return [(mod_by_path.get(p), p, t) for p, t in texts.items()], complete


def _module_facts(text: str, path: str, module_id: str, callables) -> list[str]:
    """The GraphQL facts in a module's TOP-LEVEL text, as compact strings (stored on the Module node):
      `op<TAB>NAME<TAB>Type.field`    a document (NAME = the constant it's assigned to, '' if inline)
      `map<TAB>Type.field<TAB>value`  a resolver-map entry (value = a bare identifier it names, or '')
    Text that lies INSIDE one of the module's own callables (located by position in the file) is skipped --
    the callable-level scan owns it, so a local `const Q = gql...` never becomes a module-wide constant."""
    spans = []
    for cid, _l, _n, src in callables:
        if cid.startswith(module_id + ".") and src:
            at = text.find(src)
            if at != -1:
                spans.append((at, at + len(src)))

    def inside_callable(pos: int) -> bool:
        return any(a <= pos < b for a, b in spans)

    facts: list[str] = []
    for start, lit in gs.gql_literal_spans(text, _hash_comments(path)):
        if gs.is_sdl(lit) or inside_callable(start):
            continue
        name = gs.assigned_name(text, start) or ""
        facts += [f"op\t{name}\t{gs.human_key(t, f)}" for t, f in gs.operation_root_fields(lit)]
    for root, field, value, pos in _resolver_map_entries(text, _hash_comments(path)):
        if not inside_callable(pos):
            facts.append(f"map\t{gs.human_key(root, field)}\t{value or ''}")
    return sorted(set(facts))


def _persist_module_facts(writer: GraphWriter, project: str | None, module_facts: dict[str, list[str]],
                          clear_stale: bool):
    """Store each of this source's modules' facts, and (when this run read every file) clear facts this
    project's modules no longer have -- a file that dropped its GraphQL. Other projects' facts are never
    touched."""
    if project is not None and clear_stale:
        stale = [str(r[0]) for r in writer.ro_query(
            "MATCH (m:Module) WHERE m.graphql_facts IS NOT NULL RETURN m.id").result_set
            if _project_of(str(r[0])) == project and module_facts.get(str(r[0])) is None]
        write_chunked(writer, "MATCH (m:Module) WHERE m.id IN $ids REMOVE m.graphql_facts", {"ids": stale}, "ids")
    for mid, facts in module_facts.items():
        if facts:
            writer.query("MATCH (m:Module {id: $id}) SET m.graphql_facts = $f", {"id": mid, "f": facts})
        else:
            writer.query("MATCH (m:Module {id: $id}) REMOVE m.graphql_facts", {"id": mid})


def _all_module_facts(writer: GraphWriter, fresh: dict[str, list[str]], stale_project: str | None):
    """{module id: (label, [fact])} for every module in the graph. This run's fresh facts override what's
    stored, and stored facts of `stale_project` modules that this run found none for are dropped -- they
    are about to be cleared, so they must not rebuild links (they're written after the in-memory build)."""
    out = {str(mid): (str(lbl), [str(f) for f in (facts or [])]) for mid, lbl, facts in writer.ro_query(
        f"MATCH (m:Module) WHERE m.graphql_facts IS NOT NULL RETURN m.id, {semantic_label('m')}, m.graphql_facts"
    ).result_set}
    if stale_project is not None:
        out = {mid: v for mid, v in out.items() if _project_of(mid) != stale_project or mid in fresh}
    for mid, facts in fresh.items():
        if facts:
            out[mid] = (out.get(mid, ("Module", []))[0], facts)
        else:
            out.pop(mid, None)
    return out


# ---- the client side -------------------------------------------------------------------------------

def _graphql_callables(writer: GraphWriter):
    """(id, label, name, source) for Function/Method nodes whose body may hold a GraphQL document or a
    resolver map. One LABEL scan per kind (not an all-node scan) + a CONTAINS pre-filter."""
    out = []
    for label in ("Function", "Method"):
        out += [(str(cid), label, str(name), str(src)) for cid, name, src in writer.ro_query(
            f"MATCH (c:{label}) WHERE c.source IS NOT NULL "
            f"AND (c.source CONTAINS 'gql' OR c.source CONTAINS 'graphql' OR c.source CONTAINS 'Query' "
            f"OR c.source CONTAINS 'Mutation' OR c.source CONTAINS 'Subscription') "
            f"RETURN c.id, c.name, c.source"
        ).result_set]
    return out


def _calls(lbl: str, cid: str, eid: str, **extra) -> GraphEdge:
    return GraphEdge("CALLS_API", lbl, {"id": cid}, "APIEndpoint", {"id": eid},
                     {"resolution": "name", "provenance": _PROV, **extra})


def _exposes(lbl: str, cid: str, eid: str, **extra) -> GraphEdge:
    return GraphEdge("EXPOSES_ENDPOINT", lbl, {"id": cid}, "APIEndpoint", {"id": eid},
                     {"provenance": _PROV, **extra})


def _client_edges(callable_lits, index: _Index) -> list[GraphEdge]:
    """A callable holding a `gql` OPERATION calls each root operation it selects (exact names)."""
    edges: list[GraphEdge] = []
    for cid, lbl, lits in callable_lits:
        for lit in lits:
            if gs.is_sdl(lit):
                continue
            for type_name, field in gs.operation_root_fields(lit):
                eid = index.get(type_name, field)
                if eid:
                    edges.append(_calls(lbl, cid, eid))
    return edges


def _module_client_edges(writer: GraphWriter, all_facts, index: _Index) -> list[GraphEdge]:
    """Module-level documents. The dominant Apollo/urql shape defines a document once at the top of a
    file (`const GET_USER = gql...`) and USES it in a function (`useQuery(GET_USER)`). The caller is a
    callable whose body names the constant -- in the SAME module, or anywhere if exactly one module in
    the graph defines that name (an imported constant); an ambiguous name links nothing. An unassigned
    module-level document is attributed to the module itself."""
    by_module: dict[str, dict[str, set[str]]] = {}
    definers: dict[str, set[str]] = {}
    edges: list[GraphEdge] = []
    for mid, (mlbl, facts) in all_facts.items():
        for fact in facts:
            kind, name, key = (fact.split("\t") + ["", ""])[:3]
            eid = index.get(*gs.split_key(key)) if kind == "op" else None
            if not eid:
                continue
            if name:
                by_module.setdefault(mid, {}).setdefault(name, set()).add(eid)
                definers.setdefault(name, set()).add(mid)
            else:
                edges.append(_calls(mlbl, mid, eid))
    if not definers:
        return edges
    names = sorted(definers)
    word = re.compile(r"(?<![\w$])(" + "|".join(re.escape(n) for n in names) + r")(?![\w$])")
    # One LABEL scan per kind (not an all-node scan). The per-row `any(... CONTAINS ...)` costs
    # len(names) per callable however it's written, so the names are chunked (#975): each query stays
    # bounded and the chunks run concurrently. A callable naming constants from two chunks comes back
    # twice -- deduped by id; the regex below finds every name it uses regardless of which chunk hit.
    seen: set[str] = set()
    rows = []
    for label in ("Function", "Method"):
        rows += ro_rows_chunked(
            writer,
            f"MATCH (c:{label}) WHERE c.source IS NOT NULL "
            f"AND any(n IN $names WHERE c.source CONTAINS n) RETURN c.id, {semantic_label('c')}, c.source",
            {"names": names}, "names")
    for cid, lbl, src in rows:
        cid = str(cid)
        if cid in seen:
            continue
        seen.add(cid)
        own = next((mid for mid in by_module if cid.startswith(mid + ".")), None)
        for used in set(word.findall(str(src))):
            if own is not None and used in by_module[own]:
                eids = by_module[own][used]
            elif len(definers[used]) == 1:
                eids = by_module[next(iter(definers[used]))][used]
            else:
                continue  # ambiguous: several modules define this name and none is the caller's
            edges += [_calls(str(lbl), cid, eid, via="document-constant") for eid in eids]
    return edges


# ---- the resolver side -----------------------------------------------------------------------------

def _resolver_method_edges(writer: GraphWriter, index: _Index) -> list[GraphEdge]:
    """A METHOD whose (owner type, method) matches a schema coordinate resolves it. Framework-agnostic
    via naming conventions, always checked against the declared schema (so only real fields link):
      - direct:         class `Query` method `user`             -> Query.user        (HotChocolate, ruby)
      - snake_case:     class `Query` method `create_order`     -> Query.createOrder (Strawberry)
      - `resolve_`:     class `Query` method `resolve_user`     -> Query.user        (Graphene)
      - `*Type`:        class `QueryType` / `Types::QueryType`  -> Query.*           (graphql-ruby)
      - `<kw>Resolver`: struct `queryResolver` method `User`    -> Query.user        (Go gqlgen)."""
    edges: list[GraphEdge] = []
    for owner, mid, mname, mlabel in writer.ro_query(
        f"MATCH (o)-[:HAS_METHOD]->(m) WHERE o.name IS NOT NULL AND m.name IS NOT NULL "
        f"RETURN o.name, m.id, m.name, {semantic_label('m')}"
    ).result_set:
        for type_name, field in _coordinate_candidates(str(owner), str(mname)):
            eid = index.get_convention(type_name, field)
            if eid:
                edges.append(_exposes(str(mlabel), str(mid), eid))
                break  # one match is enough; don't double-link the same method
    return edges


def _camel(snake: str) -> str:
    head, *rest = snake.split("_")
    return head + "".join(p[:1].upper() + p[1:] for p in rest)


def _owner_types(owner: str):
    """The GraphQL type names a class/struct named `owner` could implement."""
    base = re.split(r"::|\.", owner)[-1]
    yield base
    if base.endswith("Type") and len(base) > 4:
        yield base[:-4]                                       # graphql-ruby `QueryType`
    low = base.lower()
    for kw, root in gs.ROOT_FOR_KEYWORD.items():
        if low == f"{kw}resolver":
            yield root                                        # Go gqlgen `queryResolver`
    if low.endswith("resolver") and len(base) > 8:
        yield base[:-8]                                       # a generic `<Type>Resolver`


def _coordinate_candidates(owner: str, method: str):
    """The (type, field) coordinates a method named `method` on a type named `owner` could resolve."""
    names = [method]
    if method.startswith("resolve_") and len(method) > 8:
        names.append(method[8:])                              # Graphene `resolve_<field>`
    names += [_camel(n) for n in list(names) if "_" in n.strip("_")]  # snake_case -> camelCase field
    for type_name in _owner_types(owner):
        for name in names:
            yield type_name, name


def _resolver_decorator_edges(writer: GraphWriter, index: _Index) -> list[GraphEdge]:
    """Ariadne-style `@query.field("user")` decorators: the binder name picks the root type (the common
    `query`/`mutation`/`subscription` convention) and the string literal IS the field (exact)."""
    edges: list[GraphEdge] = []
    for cid, clabel, decorators in writer.ro_query(
        f"MATCH (c) WHERE (c:Function OR c:Method) AND c.decorators IS NOT NULL "
        f"RETURN c.id, {semantic_label('c')}, c.decorators"
    ).result_set:
        for dec in (decorators or []):
            dm = _ARIADNE_FIELD.search(str(dec))
            root = gs.ROOT_FOR_KEYWORD.get(dm.group(1).lower()) if dm else None
            eid = index.get(root, dm.group(2)) if root else None
            if eid:
                edges.append(_exposes(str(clabel), str(cid), eid))
    return edges


def _module_of(callable_id: str, module_ids: list[str]) -> str | None:
    return next((m for m in module_ids if callable_id.startswith(m + ".")), None)


def _callables_named(writer: GraphWriter, names: set[str]) -> dict[str, list[tuple[str, str]]]:
    """{name: [(id, label)]} for Function/Method nodes with one of `names` (per-label scans)."""
    out: dict[str, list[tuple[str, str]]] = {}
    if not names:
        return out
    for label in ("Function", "Method"):
        for cid, name in ro_rows_chunked(  # index-driven `name IN $list`: chunked (#975)
                writer, f"MATCH (c:{label}) WHERE c.name IN $names RETURN c.id, c.name",
                {"names": sorted(names)}, "names"):
            out.setdefault(str(name), []).append((str(cid), label))
    return out


def _resolver_map_edges(writer: GraphWriter, callables, index: _Index) -> list[GraphEdge]:
    """graphql-js / Apollo resolver map built INSIDE a callable (`function makeResolvers() { return {
    Query: {...} } }`). An entry naming another callable (`user: resolveUser`) links that callable when
    exactly one callable of that name shares the builder's module; otherwise the builder is linked."""
    entries = [(cid, lbl, root, field, value) for cid, lbl, _n, src in callables
               for root, field, value, _pos in _resolver_map_entries(src, _hash_comments(cid))]
    named = _callables_named(writer, {v for *_x, v in entries if v})
    edges: list[GraphEdge] = []
    for cid, lbl, root, field, value in entries:
        eid = index.get(root, field)
        if not eid:
            continue
        tid, tlbl = cid, lbl
        if value:
            prefix = cid.rsplit(".func.", 1)[0].rsplit(".class.", 1)[0] + "."
            # a bare reference reaches module-scope functions, never a class member of the same name
            same = [(c, cl) for c, cl in named.get(value, []) if c.startswith(prefix) and cl == "Function"
                    and not any(k in "." + c[len(prefix):] for k in (".class.", ".iface."))]
            if len(same) == 1:
                tid, tlbl = same[0]
        edges.append(_exposes(tlbl, tid, eid, via="resolver-map"))
    return edges


def _module_resolver_map_edges(writer: GraphWriter, all_facts, index: _Index) -> list[GraphEdge]:
    """A resolver map at MODULE level (`const resolvers = { Query: {...} }`, the common Apollo layout).
    An entry naming a callable of that module (`user: resolveUser`, shorthand `{ user }`) links that
    callable -- so INVOKES reaches real code; an inline entry links the module itself."""
    wanted = {(mid, f.split("\t")[2]) for mid, (_l, facts) in all_facts.items() for f in facts
              if f.startswith("map\t") and len(f.split("\t")) > 2 and f.split("\t")[2]}
    named: dict[tuple[str, str], tuple[str, str]] = {}
    if wanted:
        module_ids = sorted({m for m, _n in wanted}, key=len, reverse=True)
        for cid, lbl, name in ro_rows_chunked(  # index-driven `name IN $list`: chunked (#975)
            writer, "MATCH (c:Function) WHERE c.name IN $names RETURN c.id, 'Function', c.name",
            {"names": sorted({n for _m, n in wanted})}, "names",
        ):
            mid = _module_of(str(cid), module_ids)
            # an unqualified map entry names a module-scope function -- never a class or interface member
            if mid and (mid, str(name)) in wanted and not any(
                    k in str(cid)[len(mid):] for k in (".class.", ".iface.")):
                named.setdefault((mid, str(name)), (str(cid), str(lbl)))
    edges: list[GraphEdge] = []
    for mid, (mlbl, facts) in all_facts.items():
        for fact in facts:
            kind, key, value = (fact.split("\t") + ["", ""])[:3]
            eid = index.get(*gs.split_key(key)) if kind == "map" else None
            if eid:
                tid, tlbl = named.get((mid, value), (mid, mlbl))
                edges.append(_exposes(tlbl, tid, eid, via="resolver-map"))
    return edges


def _resolver_map_entries(src: str, hash_comments: bool = False):
    """(root, field, value identifier | None, block offset) for every `Query: { ... }` block of a
    resolver-map object literal. Matched over the host text with comments and string contents blanked,
    so a `}` inside a string or a map inside a comment can't cut or fake a block."""
    masked = gs.mask_host(src, hash_comments)
    no_comments = gs.mask_host(src, hash_comments, strings=False)  # quoted keys stay readable
    for m in _MAP_TYPE_BLOCK.finditer(masked):
        open_idx = m.end() - 1
        close = gs.matching_brace(masked, open_idx)
        for key, value in _object_entries(no_comments[open_idx + 1: close]):
            yield m.group(1), key, value, m.start()


_IDENT = re.compile(r"(?:[^\W\d]|\$)[\w$]*")  # Unicode-aware: JS identifiers may be non-ASCII
_METHOD_MODIFIERS = frozenset({"async", "get", "set", "static"})


def _object_entries(body: str) -> list[tuple[str, str | None]]:
    """Top-level entries of a JS object-literal body as (key, value identifier | None). Handles
    `key: value`, shorthand `key`, and methods `key() {}` / `async key() {}`; nested `{}`/`[]`/`()` and
    strings are stepped over. `{ user: resolveUser, me, posts: () => [], async feed() {} }` ->
    [('user', 'resolveUser'), ('me', 'me'), ('posts', None), ('feed', None)]."""
    entries: list[tuple[str, str | None]] = []
    i, n, depth = 0, len(body), 0
    at_entry_start = True
    while i < n:
        ch = body[i]
        if ch in "{[(":
            depth += 1
        elif ch in "}])":
            depth -= 1
        elif ch in "'\"`":  # a string literal: a quoted KEY at an entry start, else skip it
            q, start = ch, i + 1
            i += 1
            while i < n and body[i] != q:
                i += 2 if body[i] == "\\" else 1
            if depth == 0 and at_entry_start and q != "`":
                k = i + 1
                while k < n and body[k] in " \t\r\n":
                    k += 1
                if k < n and body[k] in ":(":
                    key = body[start:i]
                    value = None
                    if body[k] == ":":
                        v = k + 1
                        while v < n and body[v] in " \t\r\n":
                            v += 1
                        vm = _IDENT.match(body, v)
                        if vm and (not body[vm.end():].lstrip() or body[vm.end():].lstrip()[0] == ","):
                            value = vm.group(0)
                    entries.append((key, value))
                    at_entry_start = False
        elif depth == 0 and ch == ",":
            at_entry_start = True
        elif depth == 0 and at_entry_start and (ch.isalpha() or ch in "_$"):
            im = _IDENT.match(body, i)
            if im is None:  # defensive: never abort the stitch on an odd character
                i += 1
                continue
            word = im.group(0)
            j = i + len(word)
            k = j
            while k < n and body[k] in " \t\r\n":
                k += 1
            nxt = body[k] if k < n else ","
            if word in _METHOD_MODIFIERS and nxt not in ":,(":
                i = k  # a method modifier -- the key follows
                continue
            if nxt == ":":
                v = k + 1
                while v < n and body[v] in " \t\r\n":
                    v += 1
                vm = _IDENT.match(body, v)
                value = None
                if vm:
                    after = body[vm.end():].lstrip()
                    value = vm.group(0) if (not after or after[0] == ",") else None
                entries.append((word, value))
            elif nxt == "(":
                entries.append((word, None))
            elif nxt == ",":
                entries.append((word, word))  # shorthand `{ user }`
            at_entry_start = False
            i = j
            continue
        i += 1
    return entries


# ---- the derived layer -----------------------------------------------------------------------------

def _dedup(edges: list[GraphEdge]) -> list[GraphEdge]:
    """One (kind, source, endpoint) pair can surface from two detectors; keep it once so the report
    counts DISTINCT links."""
    seen: set[tuple] = set()
    out: list[GraphEdge] = []
    for e in edges:
        key = (e.rel_type, e.from_key.get("id"), e.to_key.get("id"))
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def _clear_links(writer: GraphWriter) -> None:
    """Drop this hook's link edges (by provenance -- the HTTP seam's edges are untouched); they are
    rebuilt graph-wide right after, from facts every repo left in the graph."""
    for rel in ("CALLS_API", "EXPOSES_ENDPOINT", "INVOKES"):
        writer.query(f"MATCH ()-[r:{rel}]->() WHERE r.provenance = $p DELETE r", {"p": _PROV})


def _build_invokes_edges(writer: GraphWriter) -> list[GraphEdge]:
    """The HTTP seam's derived `caller -INVOKES-> handler` shortcut, for GraphQL: the endpoint is a "V"
    (both sides point INTO it), which a one-direction reachability walk (`related`, impact) can't
    turn; INVOKES collapses it into one call-like edge. Callable-to-callable only, like HTTP (a resolver
    map entry with no callable of its own keeps its module EXPOSES_ENDPOINT but gets no INVOKES)."""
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
