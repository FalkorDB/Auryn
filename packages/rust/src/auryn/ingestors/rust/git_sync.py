"""Git-tracked (and directory) Rust ingestion: moves a project's Rust subgraph to a target
commit/tree by fully recomputing the target state and diffing it against the graph
(graph_sync.compute_delta) -- the same recompute-and-delta model as the Java/C/C#/Python
ingestors (resolution is global -- the project-wide type/method/module index -- so a file-level
diff can't tell which untouched files a change affects).

Fast engine only for now: tree-sitter-rust streams each `.rs` blob (no disk materialization, no
cargo build) -> RawFile -> resolution.resolve(). A deep rust-analyzer / rustc HIR pass (resolved
types, `use`-path resolution, trait-method dispatch, generic monomorphization) would be added as
the GitLanguage's `deep_sync` (see plugin.py). Registered as the `rust` GitLanguage for the
multi-language endpoint (core/ingest.py) in both ingest_repository (git) and ingest_directory
(local)."""

from __future__ import annotations

import itertools
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import partial

from auryn.core.parallel import parse_blobs_ordered
from auryn.core.graph_model import GraphNode
from auryn.core.graph_sync import stream_apply
from auryn.core.local_source import WorkingTreeSource
from auryn.core.registry import LanguageIngestResult
from auryn.ingestors.rust import cargo, resolution
from auryn.ingestors.rust.file_parser import parse_source
from auryn.ingestors.rust.ids import IMPL_SPECIALIZATION_MARKER, file_id, package_id, project_id
from auryn.ingestors.rust.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.rust.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.rust.schema import NODE_SCHEMAS

logger = logging.getLogger(__name__)


def _record_deep_unavailable(writer, proj_id: str, reason: str, sha: str) -> None:
    """`GraphWriter.record_deep_unavailable`, skipped on an older auryn-core that lacks it (a plugin-only
    upgrade), and a failed write is only logged: the reason is an auryn_status hint and must never cost
    the tree-sitter fallback."""
    record = getattr(writer, "record_deep_unavailable", None)
    if record is None:
        return
    try:
        record(proj_id, reason, sha)
    except Exception:
        logger.warning("Could not record why the deep pass is unavailable for %s", proj_id, exc_info=True)


@dataclass
class SyncStats:
    nodes_added: int = 0
    nodes_updated: int = 0
    nodes_removed: int = 0
    edges_added: int = 0
    edges_updated: int = 0
    edges_removed: int = 0
    commit_sha: str = ""
    elapsed_seconds: float = 0.0
    files_parsed: int = 0
    files_cached: int = 0


# Two-phase depth (mirrors C#/Python): the fast tree-sitter pass stamps the Project `depth="fast"`,
# the deep rust-analyzer pass `depth="deep"`. A re-run short-circuits only when the commit matches AND
# the existing depth is at least the requested one -- so a fast re-run never downgrades a deep graph,
# but the deep phase still runs right after the fast one at the same commit.
_DEPTH_RANK = {None: 0, "": 0, "fast": 1, "deep": 2}


def _project_node(proj_id: str, project_name: str, repo_uri: str, target_sha: str, ref: str | None, depth: str) -> GraphNode:
    return GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref, "depth": depth},
    )


def sync_at(writer, source, target_sha: str, project_name: str, repo_uri: str, ref: str | None,
            engine: str = "treesitter") -> SyncStats:
    """Recompute the whole Rust subgraph at `target_sha` and delta it onto the graph. `source` is
    duck-typed (GitRepoCache or LocalDirectorySource). `engine`: "treesitter" (fast, blob-streamed) or
    "rust_analyzer" (deep, SCIP over an on-disk cargo checkout, falling back to tree-sitter if the tool
    or a buildable crate is unavailable)."""
    started = time.monotonic()
    proj_id = project_id(project_name)
    requested_depth = "deep" if engine == "rust_analyzer" else "fast"

    writer.setup_schema(NODE_SCHEMAS)  # brings the graph key into existence before the first read
    current_sha = writer.get_property("Project", {"id": proj_id}, "commit_sha")
    current_depth = writer.get_property("Project", {"id": proj_id}, "depth")
    if current_sha == target_sha and _DEPTH_RANK.get(current_depth, 0) >= _DEPTH_RANK[requested_depth]:
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)

    # Incremental resync (ADR 0005, authored-shared engine) -- fast engine only; the deep pass always
    # fully re-analyzes (rust-analyzer is whole-crate), like C#'s Roslyn. When a prior graph exists at a
    # different, reachable commit, move it by processing only the git diff + its graph-derived blast
    # radius instead of recomputing the whole tree. Any failure falls back to the full recompute below.
    if engine == "treesitter" and current_sha and current_sha != target_sha:
        incr = _route(writer, source, target_sha, ref, current_sha,
                      project_name=project_name, repo_uri=repo_uri)
        if incr is not None:
            # A fast incremental resync degrades a deep graph (changed callables get name-resolution,
            # unchanged ones keep their deep edges), so stamp depth="fast" -- else a later deep phase
            # would see commit==target & depth=="deep" and short-circuit, leaving the changes shallow.
            writer.query("MATCH (p:Project {id: $id}) SET p.depth = 'fast'", {"id": proj_id})
            _reconcile_cargo(writer, proj_id, source, target_sha)
            return _finish(writer, proj_id, source, incr)

    entries = [
        (path, blob_sha)
        for suffix in _FILE_SUFFIXES
        for path, blob_sha in source.list_files(target_sha, suffix, set(_EXCLUDED_DIR_NAMES))
    ]
    files = parse_blobs_ordered(
        entries, source.read_blob, parse_source,
        preload=["auryn.ingestors.rust.file_parser"], logger=logger,
    )

    if engine == "rust_analyzer":
        is_upgrade = current_sha == target_sha and current_depth == "fast"
        deep = _deep_sync_at(writer, source, target_sha, files, proj_id, project_name, repo_uri, ref,
                             started, is_upgrade=is_upgrade, entry_sha=current_sha)
        if deep is not None:
            return deep
        # rust-analyzer unavailable / crate not analyzable -> fall through to the tree-sitter fast pass.

    project_node = _project_node(proj_id, project_name, repo_uri, target_sha, ref, "fast")

    def make_target():  # re-iterable: stream_apply runs it once for nodes, once for edges
        return itertools.chain([project_node], resolution.resolve(files, proj_id))

    result = _apply(writer, proj_id, make_target, target_sha, started, files_parsed=len(files))
    _reconcile_cargo(writer, proj_id, source, target_sha)
    return _finish(writer, proj_id, source, result)


def _deep_sync_at(writer, source, target_sha: str, files, proj_id: str, project_name: str, repo_uri: str,
                  ref: str | None, started: float, *, is_upgrade: bool, entry_sha) -> "SyncStats | None":
    """Deep pass: resolve CALLS precisely via rust-analyzer's SCIP index, layered over the fast pass's
    structural subgraph (same node ids). Returns None (caller falls back to tree-sitter) if rust-analyzer
    can't run. The overlay is SURGICAL -- it only touches the callables SCIP actually analyzed
    (`covered_ids`): a fast name-CALLS is replaced only where deep authored a resolved edge for it (so a
    call to an unresolvable same-line method keeps its fast edge), and `unresolved_calls` is recomputed
    from what SCIP resolved (so a fn-pointer call `f()` stays counted). A callable SCIP never saw
    (feature-gated-out / unlinked) keeps its fast resolution untouched. `diff_extern_edges=False` on an
    upgrade leaves the fast pass's extern:// placeholders alone."""
    try:
        from auryn.core.deep_sync import is_name_calls_edge as _is_name_calls_edge, should_drop_name_edge
        from auryn.core.scip_resolve import resolve_calls
    except ImportError:  # a plugin-only upgrade left an older auryn-core without the resolver
        logger.warning("rust deep pass: this auryn-core lacks core.scip_resolve (upgrade auryn-core); "
                       "falling back to tree-sitter")
        return None
    from auryn.ingestors.rust import rust_analyzer

    def moved() -> "str | None":
        # the graph moved off the revision we started from (a concurrent ingest, e.g. deep="background"
        # on a sibling writer) -> our result is stale. Compare against ENTRY, not target: a direct A->B
        # deep sync legitimately still reads A here (we haven't written B yet).
        live = writer.get_property("Project", {"id": proj_id}, "commit_sha")
        return str(live) if live is not None and live != entry_sha else None

    try:
        # on-disk cargo checkout rust-analyzer needs. A git source yields an immutable checkout at
        # target_sha; a LOCAL directory yields the live tree, so (as with the fast parse, which also reads
        # the live tree) an edit landing between the parse and this SCIP read can skew the join -- worst
        # case a few calls fall back to fast. A content snapshot would close that live-dir window (v2).
        with source.working_tree(target_sha) as workdir:
            scip_bytes = rust_analyzer.run_scip(str(workdir))
    except rust_analyzer.RustAnalyzerUnavailable as exc:
        logger.warning("rust deep pass unavailable (%s); falling back to tree-sitter", exc)
        # Why this project stays at depth "fast", for auryn_status (it shows the reason while depth is "fast").
        _record_deep_unavailable(writer, proj_id, str(exc), target_sha)
        # No-op on a same-commit upgrade -- the fast graph the fallback would rebuild is already here --
        # and never roll a newer concurrent revision back; else None builds the fast graph (as Go/Java).
        live = moved()
        if live is not None or is_upgrade:
            return SyncStats(commit_sha=live or target_sha, elapsed_seconds=time.monotonic() - started)
        return None

    locations = resolution.callable_locations(files, proj_id)
    # DELIBERATELY un-gated (no require_call_site / require_syntactic_call), like C++ (#840) -- the last
    # language decision in the SCIP deep v2 line/column-precise arc (#802). The line/column gate DROPS a
    # SCIP-resolved reference when the fast parse recorded no syntactic call at that (name, line)/position
    # (scip_resolve, "a value reference, not a call"). That is safe only where the fast parse sees every
    # resolvable call. Rust's doesn't: macro-EXPANDED calls (a call generated inside a `macro_rules!`/proc-
    # macro body) have no source call site to record -- the tree-sitter pass can't name them (they are not
    # in `called_names`, only counted as `unresolved_macro_calls`), yet rust-analyzer's SCIP resolves them.
    # Generic/trait-dispatch calls through type parameters are the same shape. Gating would delete exactly
    # those hard-won deep edges with no replacement -- a regression -- so Rust keeps the coarser overlay,
    # and the precise gate stays with the languages whose fast parse records a site for every call it names
    # (Go/Java line-precise, TS line+column).
    deep = resolve_calls(scip_bytes, locations)
    loc_by_id = {loc.id: loc for loc in locations}
    unresolved_by_id = {cid: _recompute_unresolved(loc_by_id[cid], deep.seen_by_caller.get(cid, set()))
                        for cid in deep.covered_ids}
    # Keep the project node at "fast" in the delta; the depth is bumped to "deep" by an ATOMIC guarded
    # write AFTER the delta lands (see below), so a concurrent ingest that moved the commit can't be
    # overwritten with a stale "deep" claim.
    project_node = _project_node(proj_id, project_name, repo_uri, target_sha, ref, "fast")

    def make_target():  # a GENERATOR (not a materialized list) -- preserves stream_apply's bounded memory
        yield project_node
        for item in resolution.resolve(files, proj_id):
            if _is_name_calls_edge(item):
                if should_drop_name_edge(item, deep, loc_by_id):
                    continue  # deep identified this call -> drop the fast name-edge (deep edge replaces it)
                yield item
            elif _is_callable_node(item) and item.key["id"] in unresolved_by_id:
                yield _set_unresolved(item, unresolved_by_id[item.key["id"]])
            else:
                yield item  # structure, external CALLS, uncovered callables pass through
        yield from deep.edges

    # Freshness guard before the write (see `moved`): discard a stale revision rather than clobber a
    # newer one. Narrows but doesn't fully close the write-time TOCTOU -- a transactional conditional
    # write is a shared two-phase concern for a follow-up.
    live = moved()
    if live is not None:
        logger.warning("rust deep pass: graph moved to %s while analyzing %s; discarding stale result",
                       live, target_sha)
        return SyncStats(commit_sha=live, elapsed_seconds=time.monotonic() - started)

    result = _apply(writer, proj_id, make_target, target_sha, started, files_parsed=len(files),
                    diff_extern_edges=not is_upgrade)
    # Atomically stamp depth="deep" only if the graph is STILL at this commit -- a single guarded write
    # (GraphWriter.set_if) that no-ops if a concurrent ingest moved the commit while we deepened, so the
    # depth marker never makes a stale deep claim (closes the read-then-decide TOCTOU).
    writer.set_if("Project", proj_id, "depth", "deep", "commit_sha", target_sha)
    logger.info("rust deep: %d resolved / %d external CALLS over %d/%d callables covered",
                deep.metrics["resolved"], deep.metrics["external"], len(deep.covered_ids), len(locations))
    _reconcile_cargo(writer, proj_id, source, target_sha)
    return _finish(writer, proj_id, source, result)


def _recompute_unresolved(loc, seen: set) -> int:
    """`unresolved_calls` for a deep-covered callable: call sites with no identifiable concrete callee.
      * non-macro: fast-parse call names SCIP did NOT tie to a callable (a fn-pointer/param call `f()`);
      * macro: the callable's macro-internal call count minus the macro-expanded calls SCIP resolved
        (a name SCIP attributed that the fast parse didn't record is a resolved macro call).
    An external callee (stdlib / other-crate) counts as identified -- consistent with the fast pass not
    counting concrete externals (#794). Name-based, so it can be off under same-name call collisions or
    import aliases; position-precise per-call-site reconciliation is a follow-up (needs SCIP/tree-sitter
    occurrence columns)."""
    non_macro = len(loc.called_names - seen)
    macro_resolved = len(seen - loc.called_names)  # names SCIP saw but the fast parse didn't = macro-expanded
    return non_macro + max(0, loc.macro_calls - macro_resolved)




def _is_callable_node(item) -> bool:
    return type(item).__name__ == "GraphNode" and item.label in ("Function", "Method")


def _set_unresolved(node: GraphNode, count: int) -> GraphNode:
    """Re-emit a callable node with `unresolved_calls=count` -- the sites deep could not tie to a
    concrete callee (0 when it resolved everything). Supersedes the fast pass's estimate (#792)."""
    return GraphNode(node.label, node.key, {**node.properties, "unresolved_calls": count})


@dataclass(frozen=True)
class _MethodDeclaration:
    scope: tuple[str, ...]
    receiver: str
    name: str
    params: tuple[str, ...]
    associated: bool
    receiver_path: str | None = None
    trait: str | None = None
    generics: tuple[str, ...] = ()
    specialization: tuple[str, ...] = ()


@dataclass(frozen=True)
class _BindingDeclaration:
    scope: tuple[str, ...]
    kind: str
    name: str
    generics: tuple[str, ...] = ()
    aliased: str = ""
    specialization: str = ""


def _rust_declarations(source, sha, paths):
    """Only the inputs to method candidate selection and type-name binding, excluding bodies."""
    methods: dict[tuple[str, str], list[_MethodDeclaration]] = defaultdict(list)
    bindings: dict[tuple[str, str], list[_BindingDeclaration]] = defaultdict(list)

    def collect(scope, location: tuple[str, ...]) -> None:
        path = location[0]
        for rt in scope.types:
            bindings[path, rt.name].append(_BindingDeclaration(
                location, rt.kind, rt.name, tuple(rt.type_parameters), rt.aliased, rt.alias_specialization,
            ))
            for method in rt.trait_methods:
                methods[path, method.name].append(_MethodDeclaration(
                    location, rt.name, method.name, tuple(p.type for p in method.parameters), method.is_associated,
                ))
        for impl in scope.impls:
            receiver_path = impl.type_path or resolution._use_path_for(impl.type_name, scope.uses)
            specialization = (impl.self_specialization, impl.trait_specialization)
            for method in impl.methods:
                methods[path, method.name].append(_MethodDeclaration(
                    location, impl.type_name, method.name, tuple(p.type for p in method.parameters),
                    method.is_associated, receiver_path, impl.trait_name, tuple(impl.type_parameters), specialization,
                ))
        for module in scope.modules:
            bindings[path, module.name].append(_BindingDeclaration(location, "Module", module.name))
            collect(module, (*location, module.name))

    if paths:
        for suffix in _FILE_SUFFIXES:
            for path, blob in source.list_files(sha, suffix, set(_EXCLUDED_DIR_NAMES)):
                if path not in paths:
                    continue
                data = source.read_blob(blob)
                if any(keyword in data for keyword in (b"impl", b"type", b"struct", b"enum", b"trait", b"mod")):
                    collect(parse_source(data, path), (path,))
    return methods, bindings


def _changed_declarations(before, after):
    # The fast graph retains the first of several definitions with the same ID, for example
    # cfg alternatives. Compare their order within each file and name while ignoring body edits.
    return [
        declaration for key in before.keys() | after.keys()
        if before.get(key) != after.get(key)
        for declaration in (*before.get(key, ()), *after.get(key, ()))
    ]


def _specialization_change_forces_full(writer, proj_id, current_sha, changes, source, target_sha) -> bool:
    """Rebuild when edited declarations can change candidates for even an edgeless caller.

    Adding a specialization can invalidate a call to an untouched sibling method. Removing
    one can recover a call that had no edge at all. The incremental reverse-edge closure
    cannot find both kinds of callers.
    """
    present = set(changes.present_paths())
    previous = set(changes.modified) | set(changes.removed_paths())
    if not present and not previous:
        return False

    new_methods, new_bindings = _rust_declarations(source, target_sha, present)
    old_methods, old_types = {}, {}
    old_names = set()
    old_bindings = False
    if isinstance(source, WorkingTreeSource):
        # The previous graph may include dirty files whose original bytes no longer exist.
        # Use their old authored declarations as a conservative substitute for the Git pre-image.
        for name, is_method, is_specialized in writer.ro_query(
            "MATCH (f:File)-[:DEFINES]->(n) WHERE f.id IN $files "
            "AND (n:Method OR n:TypeAlias OR n:Interface OR n:Struct OR n:Enum OR n:Module) "
            "RETURN n.name, n:Method, n.id CONTAINS $marker OR n.alias_specialization <> ''",
            {"files": [file_id(proj_id, path) for path in present | previous],
             "marker": IMPL_SPECIALIZATION_MARKER},
        ).result_set:
            if is_specialized:
                return True
            if is_method:
                old_names.add(name)
            else:
                old_bindings = True
    else:
        old_methods, old_types = _rust_declarations(source, current_sha, previous)

    methods = _changed_declarations(old_methods, new_methods)
    bindings = _changed_declarations(old_types, new_bindings)
    if any(any(m.specialization) for m in methods) or any(binding.specialization for binding in bindings):
        return True
    binding_changed = bool(bindings) or old_bindings
    changed_names = old_names | {m.name for m in methods}
    if not binding_changed and not changed_names:
        return False  # body-only edits do not change the set of candidates

    prefix = proj_id + "/"
    bounds = {"lo": prefix, "hi": prefix + chr(0xFFFF)}
    if writer.ro_query(
        "MATCH (m:Method) WHERE m.id >= $lo AND m.id < $hi AND m.id CONTAINS $marker "
        "AND ($binding_changed OR m.name IN $names) "
        "RETURN m.id LIMIT 1",
        {**bounds, "marker": IMPL_SPECIALIZATION_MARKER,
         "binding_changed": binding_changed, "names": sorted(changed_names)},
    ).result_set:
        return True

    # A newly applied impl can inherit arguments through an unchanged alias chain. Type and module
    # declaration changes can change how an unchanged alias or impl receiver binds to its owner.
    aliases = writer.ro_query(
        "MATCH (a:TypeAlias) WHERE a.id >= $lo AND a.id < $hi RETURN a.name, a.aliased, a.alias_specialization",
        bounds).result_set
    specialized = {name for name, _, args in aliases if args}
    if not specialized or binding_changed:
        return bool(specialized)
    while True:
        inherited = {name for name, target, _ in aliases
                     if (segments := resolution._type_path_head(target)) and segments[-1] in specialized}
        if inherited <= specialized:
            break
        specialized.update(inherited)
    return any(m.receiver in specialized for m in methods)


def _route(writer, source, target_sha, ref, current_sha, *, project_name, repo_uri) -> "SyncStats | None":
    """Attempt an incremental resync via the shared engine's git routing; return SyncStats or None
    to fall back to the full recompute. RUST_SPEC sets `provenance_rels`, so route_incremental
    dispatches to the authored-shared engine (incremental_sync_authored)."""
    from auryn.core.incremental_scoped import route_incremental
    from auryn.ingestors.rust.incremental import RUST_SPEC

    spec = replace(
        RUST_SPEC,
        force_full_on_changes=partial(_specialization_change_forces_full, writer, project_id(project_name), current_sha),
    )
    s = route_incremental(
        writer, spec, source, target_sha, ref, current_sha,
        project_name=project_name, repo_uri=repo_uri, logger=logger,
    )
    if s is None:
        return None
    return SyncStats(
        nodes_added=s.nodes_added, nodes_updated=s.nodes_updated, nodes_removed=s.nodes_removed,
        edges_added=s.edges_added, edges_updated=s.edges_updated, edges_removed=s.edges_removed,
        commit_sha=s.commit_sha, elapsed_seconds=s.elapsed_seconds,
        files_parsed=s.files_parsed, files_cached=s.files_cached,
    )


def _finish(writer, proj_id: str, source, result: SyncStats) -> SyncStats:
    """Record the working-tree base for the next save-triggered incremental resync (no-op for
    git/plain-dir sources)."""
    from auryn.core.incremental_scoped import stamp_worktree
    from auryn.core.local_source import WorkingTreeSource

    if isinstance(source, WorkingTreeSource):
        stamp_worktree(writer, proj_id, source, _FILE_SUFFIXES)
    return result


def _apply(writer, proj_id: str, make_target, target_sha: str, started: float, files_parsed: int,
           *, diff_extern_edges: bool = True) -> SyncStats:
    # Cross-repo reconciliation (ADR 0004): fold placeholder<->definer pairs among the linkages
    # this ingest touched -- targeted index seeks, no scan. No-op unless the graph holds >1 repo.
    from auryn.core.linkage import reconcile_linkages

    # stream_apply writes the delta without materialising the target graph, and returns the
    # linkage strings collected inline (see graph_sync.stream_apply / core.linkage). The deep pass
    # passes diff_extern_edges=False so it doesn't prune the fast pass's extern:// placeholder CALLS
    # (it can't author cross-repo edges; reconcile_linkages heals them when the definer is ingested).
    labels = [s.label for s in NODE_SCHEMAS]
    stats, reals, placeholders = stream_apply(writer, proj_id, labels, make_target,
                                              diff_extern_edges=diff_extern_edges)
    reconcile_linkages(writer, reals, placeholders)

    return SyncStats(
        nodes_added=stats.nodes_added,
        nodes_updated=stats.nodes_updated,
        nodes_removed=stats.nodes_removed,
        edges_added=stats.edges_added,
        edges_updated=stats.edges_updated,
        edges_removed=stats.edges_removed,
        commit_sha=target_sha,
        elapsed_seconds=time.monotonic() - started,
        files_parsed=files_parsed,
        files_cached=0,
    )


_CARGO_MANIFEST = "Cargo.toml"


def _reconcile_cargo(writer, proj_id: str, source, target_sha: str) -> None:
    """Layer the manifest-only facts onto the path-derived Cargo tier (issue #5): per-Package
    edition / version / canonical name, and crate-to-crate DEPENDS_ON from `[dependencies]`.

    Runs in BOTH the full and incremental paths, deterministically from the `Cargo.toml` set at
    `target_sha` -- so the differential oracle's `incremental == full` holds. This is where manifest
    data enters at all: the delta engine's per-file callbacks get only a path (no source), so they
    cannot read a manifest; `sync_at` (which has `source`) does, here. Package/Crate NODES are
    authored by resolution (path-derived) and GC'd by the aggregation refcount -- this step only
    enriches existing ones (a per-property SET, never a replace, so resolution's own props survive)
    and reconciles the dependency edges."""
    manifests = []
    for rel, blob in source.list_files(target_sha, _CARGO_MANIFEST, set(_EXCLUDED_DIR_NAMES)):
        manifest_dir = rel[: -len(_CARGO_MANIFEST)].rstrip("/")
        manifests.append(cargo.parse_manifest(manifest_dir, source.read_blob(blob)))
    model = cargo.build_cargo_model(manifests)

    for p in model.packages:
        writer.query(
            "MATCH (pkg:Package {id: $id}) SET pkg.name = $name, pkg.version = $version, "
            "pkg.edition = $edition, pkg.is_workspace_root = $wsroot, "
            "pkg.external_dependencies = $ext",
            {"id": package_id(proj_id, p.dir), "name": p.name, "version": p.version,
             "edition": p.edition, "wsroot": p.is_workspace_root, "ext": p.external_dependencies},
        )

    # Reconcile Package->Package DEPENDS_ON: MERGE the desired set, delete any stale edge. Scoped to
    # THIS project's Package endpoints, so resolution's unrelated DEPENDS_ON (callable/field -> type)
    # is never touched. MERGE no-ops when a dependency package has no .rs files (so no Package node).
    desired = {(package_id(proj_id, a), package_id(proj_id, b)) for a, b in model.depends_on}
    existing = writer.ro_query(
        "MATCH (a:Package)-[:DEPENDS_ON]->(b:Package) WHERE a.id STARTS WITH $pre RETURN a.id, b.id",
        {"pre": proj_id + "/package"},
    ).result_set
    for a, b in existing:
        if (str(a), str(b)) not in desired:
            writer.query(
                "MATCH (a:Package {id: $a})-[r:DEPENDS_ON]->(b:Package {id: $b}) DELETE r",
                {"a": str(a), "b": str(b)},
            )
    for a, b in sorted(desired):
        writer.query(
            "MATCH (a:Package {id: $a}), (b:Package {id: $b}) "
            "MERGE (a)-[r:DEPENDS_ON]->(b) SET r.kind = 'cargo', r.resolution = 'name'",
            {"a": a, "b": b},
        )


def _git_language_sync(
    writer,
    source,
    target_sha: str,
    *,
    repo_uri: str,
    project_name: str,
    solution_name: str | None,
    ref: str | None,
    cache_root=None,
    engine: str = "treesitter",
) -> LanguageIngestResult:
    """GitLanguage adapter for the multi-language endpoint (Rust has no solution/cache knobs --
    accepted for the shared interface and ignored). `engine` selects the fast or deep pass."""
    s = sync_at(writer, source, target_sha, project_name=project_name, repo_uri=repo_uri, ref=ref,
                engine=engine)
    return LanguageIngestResult(
        nodes_added=s.nodes_added,
        nodes_updated=s.nodes_updated,
        nodes_removed=s.nodes_removed,
        edges_added=s.edges_added,
        edges_updated=s.edges_updated,
        edges_removed=s.edges_removed,
        files_parsed=s.files_parsed,
        files_cached=s.files_cached,
        commit_sha=s.commit_sha,
        elapsed_seconds=s.elapsed_seconds,
    )


def treesitter_language_sync(writer, source, target_sha, **kwargs) -> LanguageIngestResult:
    """Fast-phase GitLanguage `sync` thunk (the default engine)."""
    return _git_language_sync(writer, source, target_sha, engine="treesitter", **kwargs)


def rust_analyzer_language_sync(writer, source, target_sha, **kwargs) -> LanguageIngestResult:
    """Deep-phase GitLanguage `deep_sync` thunk (rust-analyzer / SCIP, degrading to the fast pass)."""
    return _git_language_sync(writer, source, target_sha, engine="rust_analyzer", **kwargs)


# The GitLanguage is registered by the import-light plugin.py (the entry-point target), whose lazy
# `sync`/`deep_sync` thunks call the adapters above -- so importing this engine module (and, for the
# deep phase, rust-analyzer) is deferred until a source actually contains Rust files.
