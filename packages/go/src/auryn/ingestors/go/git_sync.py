"""Git-tracked (and directory) Go ingestion: moves a project's Go subgraph to a target
commit/tree by fully recomputing the target state and diffing it against the graph
(graph_sync.compute_delta) -- the same recompute-and-delta model as the Java/C/C#/Python
ingestors (resolution is global -- the package-wide type/func/method index -- so a file-level
diff can't tell which untouched files a change affects).

Fast engine only for now: tree-sitter-go streams each `.go` blob (no disk materialization, no
build config) -> RawFile -> resolution.resolve(). A deep go/types or gopls pass (structural
IMPLEMENTS, interface-dispatch/cross-file calls, inferred local-variable types) would be added
as the GitLanguage's `deep_sync` (see plugin.py). Registered as the `go` GitLanguage for the
multi-language endpoint (core/ingest.py) in both ingest_repository (git) and ingest_directory
(local)."""

from __future__ import annotations

import itertools
import logging
import math
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.graph_sync import stream_apply
from auryn.core.parallel import parse_blobs_ordered
from auryn.core.registry import LanguageIngestResult
from auryn.ingestors.go import gomod, resolution
from auryn.ingestors.go.file_parser import parse_source
from auryn.ingestors.go.ids import module_id, project_id
from auryn.ingestors.go.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.go.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.go.schema import NODE_SCHEMAS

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


# Two-phase depth (mirrors Rust/C#/Python/TS): the fast tree-sitter pass stamps the Project
# `depth="fast"`, the deep scip-go pass `depth="deep"`. A re-run short-circuits only when the commit
# matches AND the existing depth is at least the requested one -- so a fast re-run never downgrades a deep
# graph, but the deep phase still runs right after the fast one at the same commit.
_DEPTH_RANK = {None: 0, "": 0, "fast": 1, "deep": 2}


def _project_node(proj_id: str, project_name: str, repo_uri: str, target_sha: str, ref: str | None,
                  depth: str) -> GraphNode:
    return GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref, "depth": depth},
    )


def sync_at(writer, source, target_sha: str, project_name: str, repo_uri: str, ref: str | None,
            engine: str = "treesitter") -> SyncStats:
    """Recompute the whole Go subgraph at `target_sha` and delta it onto the graph. `source` is
    duck-typed (GitRepoCache or LocalDirectorySource). `engine`: "treesitter" (fast, blob-streamed) or
    "scip_go" (deep, SCIP over an on-disk module checkout, falling back to tree-sitter if scip-go or a
    loadable module is unavailable)."""
    started = time.monotonic()
    proj_id = project_id(project_name)
    requested_depth = "deep" if engine == "scip_go" else "fast"

    writer.setup_schema(NODE_SCHEMAS)  # brings the graph key into existence before the first read
    current_sha = writer.get_property("Project", {"id": proj_id}, "commit_sha")
    current_depth = writer.get_property("Project", {"id": proj_id}, "depth")
    if current_sha == target_sha and _DEPTH_RANK.get(current_depth, 0) >= _DEPTH_RANK[requested_depth]:
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)

    # go.mod module map (module_dir -> module_path), from the manifests at the target. It turns each
    # package dir into its canonical import path (the cross-repo linkage key); the node ids stay
    # dir-keyed (pure path), so a package's identity doesn't depend on it.
    modules = _read_modules(source, target_sha)
    module_map = gomod.build_module_map(modules)

    # Incremental resync (ADR 0005, authored-shared engine) -- fast engine only; the deep pass always
    # fully re-analyzes (scip-go is whole-module), like Rust/Roslyn. GUARD: a go.mod STRUCTURAL change
    # (a module path added/removed/renamed) shifts the import paths -- and thus the linkage keys -- of
    # files that did NOT change, which an incremental pass would not re-emit; fall back to a full
    # recompute so incremental == full always holds.
    if (engine == "treesitter" and current_sha and current_sha != target_sha
            and _module_map_from_graph(writer, proj_id) == module_map):
        incr = _route(writer, source, target_sha, ref, current_sha,
                      project_name=project_name, repo_uri=repo_uri)
        if incr is not None:
            # A fast incremental resync degrades a deep graph -> stamp depth="fast" so a later deep phase
            # re-runs (else commit==target & depth=="deep" would short-circuit it, leaving changes shallow).
            writer.query("MATCH (p:Project {id: $id}) SET p.depth = 'fast'", {"id": proj_id})
            _reconcile_gomod(writer, proj_id, modules)
            return _finish(writer, proj_id, source, incr)

    entries = [
        (path, blob_sha)
        for suffix in _FILE_SUFFIXES
        for path, blob_sha in source.list_files(target_sha, suffix, set(_EXCLUDED_DIR_NAMES))
    ]
    files = parse_blobs_ordered(
        entries, source.read_blob, parse_source,
        preload=["auryn.ingestors.go.file_parser"], logger=logger,
    )

    if engine == "scip_go":
        is_upgrade = current_sha == target_sha and current_depth == "fast"
        deep = _deep_sync_at(writer, source, target_sha, files, module_map, modules, proj_id, project_name,
                             repo_uri, ref, started, is_upgrade=is_upgrade, entry_sha=current_sha)
        if deep is not None:
            return deep
        # scip-go unavailable / analyzed nothing -> fall through to the tree-sitter fast pass.

    project_node = _project_node(proj_id, project_name, repo_uri, target_sha, ref, "fast")

    def make_target():  # re-iterable: stream_apply runs it once for nodes, once for edges
        return itertools.chain([project_node], resolution.resolve(files, proj_id, module_map))

    result = _apply(writer, proj_id, make_target, target_sha, started, files_parsed=len(files))
    _reconcile_gomod(writer, proj_id, modules)
    return _finish(writer, proj_id, source, result)




def _scip_concurrency() -> int:
    """How many per-module scip-go subprocesses to run at once. `AURYN_SCIP_GO_CONCURRENCY` (a positive
    int) overrides; default is the CPU count. Each scip-go `go build`s its module, so this trades memory
    for wall-time -- lower it on a RAM-constrained host/CI. The caller further caps it at the module count."""
    raw = os.environ.get("AURYN_SCIP_GO_CONCURRENCY", "")
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return _processors()


_OWN_CGROUP = "/proc/self/cgroup"  # Linux: the cgroup this process is in; for cgroup v2 the line "0::<path>"
_CGROUPS = "/sys/fs/cgroup"  # Linux: every cgroup is a folder in here, its processor limit the file `cpu.max`


def _cpu_limit_files() -> list[str]:
    """The `cpu.max` of this process's cgroup and of each one above it: all their limits hold (cgroup v2 only).
    A container may name its cgroup by the path it has outside. That folder is missing inside, and the
    container's limit is the one at the top."""
    try:
        with open(_OWN_CGROUP) as f:
            path = next((line[3:].rstrip("\n") for line in f if line.startswith("0::")), "")
    except (OSError, ValueError):  # not Linux
        path = ""
    parts = path.split("/")  # the path starts with "/": the first part is empty and stands for the top
    return [os.path.join(_CGROUPS, *parts[:n], "cpu.max") for n in range(1, len(parts) + 1)]


def _processors() -> int:
    """The number of processors a program started here may use: the computer's, or the smaller limit of a
    container or a service. Go finds such a limit by itself, but not once `GOMAXPROCS` is set -- so a share of
    the processors must start from the limit, or it could be more than the run would have taken without it."""
    count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    for path in _cpu_limit_files():
        try:
            with open(path) as f:
                quota, period = f.read().split()  # "max <period>" when there is no limit
            count = min(count, math.ceil(int(quota) / int(period)))
        except (OSError, ValueError):
            continue
    return max(1, count)


def _processor_shares(sizes: dict[str, int], workers: int) -> dict[str, int | None]:
    """The number of processors for each module's scip-go while `workers` of them run at once (`sizes` =
    callables per module). A run compiles every package that Go's cache lacks, with one compiler per
    processor. So N runs that all count on every processor start N times as many compilers as there are
    processors, and together these can use up the memory. Each module gets an equal share, or more if it
    holds more of the code: many repos are one big module with a few small ones around it, and the big one
    decides how long the pass takes. At the default number of runs the shares add up to less than twice the
    processors, however many modules there are. A run that is never beside another one keeps them all (None)."""
    if workers < 2:
        return dict.fromkeys(sizes)
    processors = _processors()
    total = sum(sizes.values()) or 1
    return {m: max(1, processors // workers, math.ceil(processors * n / total)) for m, n in sizes.items()}


def _summarize(module_errors: list[str], limit: int = 3) -> str:
    """The first few per-module scip-go errors, for a `deep_unavailable` reason that stays readable."""
    shown = sorted(module_errors)[:limit]
    return "; ".join(shown) + ("; ..." if len(module_errors) > limit else "")


def _deep_resolve_modules(workdir: str, modules, locations, module_errors: list[str] | None = None):
    """Run scip-go once PER Go MODULE (each `go.mod` is its own `--module-root`) and merge the resolved
    CALLS. scip-go is whole-module: a multi-module repo (microservices in one tree, a Go workspace) resolves
    nothing when scip-go runs at the repo ROOT -- so e.g. a gRPC client call `pb.NewFooClient(c).Bar()` never
    resolves to the generated stub method, and the gRPC seam gets no client side. Indexing per module fixes
    it; each module's SCIP document paths are module-relative, re-based to repo-relative via
    `path_prefix=<module dir>`. A module that a `go.work` lists is indexed from the folder of that file, so its
    paths start there (scip_go.workspace_call says why). A module that won't index is SKIPPED (its calls keep the
    fast edges); returns None only when NO module produced an index. A single-module repo (one dir, "") behaves
    exactly as before.

    DIRECT cross-module calls within one repo (a Go workspace where module A imports module B's package):
    B's def isn't in A's index, so scip-go marks the call external for A. So with more than one module each
    module also keeps its unresolved calls to project callable names (`pending_names`), and `link_indexes`
    resolves them against the OTHER modules' definitions once all modules are in -- a deep edge to B's
    callable, including the method calls the fast pass can't see at all (`pod.ObjectMeta.SetAnnotations()`,
    `f().M()`). No index is held or parsed twice for it. A call that still doesn't resolve must NOT let that
    external mark drop the fast edge -- the callee may be a real project callable in B. So a
    module's `seen_by_caller` is propagated for a name only when that module either resolved it IN-SOURCE (a
    deep edge replaces the fast one) or the name is a genuine external (no project definition in any OTHER
    module). A name whose project definition lives in a different module is a cross-module false-external and
    is withheld, so `should_drop_name_edge` keeps the fast edge (CodeRabbit/Copilot #895). Single-module repos
    are unchanged: with one module, no name is ever "defined in another module", so nothing is withheld."""
    import inspect

    from auryn.core import scip_resolve
    from auryn.core.scip_resolve import DeepCalls, resolve_calls
    from auryn.ingestors.go import scip_go

    mod_dirs = sorted({str(getattr(m, "dir", "") or "").replace("\\", "/").strip("/") for m in modules}) or [""]
    loc_by_id = {loc.id: loc for loc in locations}
    # name -> set of module dirs that DEFINE a project callable of that name (to spot cross-module targets).
    ordered_dirs = sorted((d for d in mod_dirs if d), key=len, reverse=True)

    def _module_of(rel_path: str) -> str:
        p = str(rel_path).replace("\\", "/").lstrip("/")
        for d in ordered_dirs:
            if p == d or p.startswith(d + "/"):
                return d
        return ""  # root module

    defn_modules: dict[str, set[str]] = defaultdict(set)
    sizes = dict.fromkeys(mod_dirs, 0)  # callables per module
    for loc in locations:
        mdir = _module_of(loc.rel_path)
        defn_modules[loc.name].add(mdir)
        if mdir in sizes:  # code outside every module is not compiled
            sizes[mdir] += 1

    # When the graph HAS vendored dependency code (--include-deps: the fast pass parsed vendor/ files, so
    # `locations` include vendored callables), tell scip-go to index that module's required packages too --
    # otherwise its default `./...` skips vendor/ and every call INTO a dependency is marked external and
    # can't resolve to the vendored node (the app->dep reachability gap).
    #
    # Gate it PER MODULE, two ways, so we never pay to index deps whose nodes aren't in the graph:
    #  - a path is vendored only when its MODULE-RELATIVE remainder starts with `vendor/` (Go vendors a
    #    module's deps at its ROOT, `<module>/vendor/...`) -- NOT any `vendor` path segment, which would
    #    misread an ordinary `myvendor/helper.go` OR a nested package dir `store/vendor/helper.go` as
    #    vendored (CodeRabbit/Copilot). This mirrors gomod.import_path_for_dir's vendor rule;
    #  - only a module that actually OWNS vendored code gets its requires expanded, so a vendored `svca`
    #    doesn't force a non-vendored `svcb` to index its dependency/cache packages (Copilot/CodeRabbit).
    # No vendored code -> empty patterns -> byte-identical to the old behaviour.
    def _vendored_module(rel_path: str) -> "str | None":
        mdir = _module_of(rel_path)
        p = str(rel_path or "").replace("\\", "/").lstrip("/")
        rest = p[len(mdir):].lstrip("/") if mdir else p  # path relative to its owning module root
        return mdir if rest.startswith("vendor/") else None

    modules_with_vendor: set[str] = set()
    for loc in locations:
        owner = _vendored_module(loc.rel_path)
        if owner is not None:
            modules_with_vendor.add(owner)
    dep_patterns_by_dir: dict[str, tuple[str, ...]] = {}
    module_paths: dict[str, str | None] = {}
    for m in modules:
        mdir = str(getattr(m, "dir", "") or "").replace("\\", "/").strip("/")
        module_paths[mdir] = getattr(m, "module_path", None)
        if mdir in modules_with_vendor:
            dep_patterns_by_dir[mdir] = tuple(
                f"{r.module_path}/..." for r in getattr(m, "requires", ()) if r.module_path)

    edges: dict[tuple, object] = {}
    impl_edges: dict[tuple, object] = {}
    seen: dict[str, set[str]] = defaultdict(set)
    covered: set[str] = set()
    metrics: dict[str, int] = defaultdict(int)
    any_index = False

    # Calls between modules (see the docstring): an older auryn-core without `link_indexes` keeps the
    # per-module behaviour. One module -> nothing pending -> the same path as before.
    cross_module = (len(mod_dirs) > 1 and hasattr(scip_resolve, "link_indexes")
                    and "pending_names" in inspect.signature(resolve_calls).parameters)
    extra = {"pending_names": frozenset(loc.name for loc in locations)} if cross_module else {}

    def _index_module(mdir: str):
        """Per-module SCIP acquire + parse -- PURE (reads shared read-only `locations`, returns a fresh
        DeepCalls), so it is safe to run concurrently; the merge of its result into the shared dicts stays
        sequential below. Returns (mdir, DeepCalls|None); None = this module didn't index (skipped)."""
        mod_root = os.path.join(workdir, mdir) if mdir else workdir
        patterns, module_path = dep_patterns_by_dir.get(mdir, ()), module_paths.get(mdir)
        prefix, start = mdir, {}
        if mdir and module_path and not patterns:  # the patterns go with a `./...` in the module's own folder
            if call := scip_go.workspace_call(mod_root, module_path, workdir):
                start["workspace_args"], prefix = call
        try:
            scip_bytes = scip_go.run_scip(mod_root, containment_root=workdir, patterns=patterns,
                                          processors=shares[mdir], **start)
        except scip_go.ScipGoUnavailable as exc:
            logger.warning("go deep pass: module %r did not index (%s); skipping", mdir or ".", exc)
            if module_errors is not None:
                module_errors.append(f"module {mdir or '.'}: {exc}")  # list.append is atomic across threads
            return mdir, None
        return mdir, resolve_calls(scip_bytes, locations, require_call_site=True, path_prefix=prefix,
                                   emit_implements=True, **extra)

    # scip-go is a per-module whole-module `go build`+index -- the dominant cost of the deep pass -- and the
    # runs are independent blocking SUBPROCESSES (the GIL is released), so a multi-module repo indexes its
    # modules in PARALLEL across threads (~module-count speedup). Bounded by cores/module-count, with the
    # cores shared out between the runs, so N dep-heavy builds don't exhaust memory;
    # AURYN_SCIP_GO_CONCURRENCY overrides for low-mem/CI. A single-module repo (or concurrency=1) runs
    # inline, byte-identical to the old sequential path.
    workers = min(len(mod_dirs), _scip_concurrency())
    shares = _processor_shares(sizes, workers)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scip-go") as ex:
            results = list(ex.map(_index_module, mod_dirs))
    else:
        results = [_index_module(m) for m in mod_dirs]
    if cross_module:
        scip_resolve.link_indexes([dc for _, dc in results if dc is not None], locations)

    skipped = 0
    for mdir, dc in results:
        if dc is None:
            skipped += 1  # this module didn't index -> the deep result is PARTIAL (see the depth guard below)
            continue
        any_index = True
        # Names this module RESOLVED in-source (a deep edge to a project callable) -> the fast edge is safe
        # to drop (the deep edge replaces it). Edges to extern:// placeholders have no loc and don't count.
        resolved_names: dict[str, set[str]] = defaultdict(set)
        for e in dc.edges:
            edges.setdefault((e.rel_type, str(e.from_key.get("id")), str(e.to_key.get("id"))), e)
            callee_loc = loc_by_id.get(str(e.to_key.get("id")))
            if callee_loc is not None:
                resolved_names[str(e.from_key.get("id"))].add(callee_loc.name)
        # IMPLEMENTS edges (interface-dispatch bridge) are structural, not CALLS, so they bypass the
        # resolved_names/seen fast-edge-drop bookkeeping above and merge straight in (keyed by id, so a pair
        # reported by two modules de-dups).
        for e in dc.impl_edges:
            impl_edges.setdefault((e.rel_type, str(e.from_key.get("id")), str(e.to_key.get("id"))), e)
        # Calls of this module that `link_indexes` could resolve in NO module (e.g. into a module that failed
        # to index): a same-named call of the same caller that DID resolve must not retire their fast edge.
        unlinked = getattr(dc, "unlinked", None) or {}
        for cid, names in dc.seen_by_caller.items():
            for n in names:
                # drop the fast edge only if deep replaced it here (and no same-named call of this caller is
                # still unresolved), OR `n` names no project callable in another module (a genuine external
                # the fast pass wrongly guessed local).
                replaced = n in resolved_names.get(cid, ()) and n not in unlinked.get(cid, ())
                if replaced or defn_modules.get(n, set()) <= {mdir}:
                    seen[cid].add(n)
                # else: cross-module project callee -> withhold, so the fast name-edge survives.
        covered |= dc.covered_ids
        for k, v in dc.metrics.items():
            metrics[k] += v
    if not any_index:
        return None
    metrics["skipped_modules"] = skipped  # >0 => PARTIAL deep: caller must NOT claim depth="deep"
    return DeepCalls(list(edges.values()), dict(seen), covered, dict(metrics), list(impl_edges.values()))


def _deep_sync_at(writer, source, target_sha: str, files, module_map, modules, proj_id: str,
                  project_name: str, repo_uri: str, ref: str | None, started: float, *,
                  is_upgrade: bool, entry_sha) -> "SyncStats | None":
    """Deep pass: resolve CALLS precisely via scip-go's SCIP index, layered over the fast pass's
    structural subgraph (same node ids). Returns None (caller falls back to tree-sitter) if scip-go can't
    run or analyzed none of our callables. The overlay drops a fast name-CALLS only where deep IDENTIFIED
    that intra-project call (a resolved deep edge replaces it, or it was a wrong local guess for an
    external callee); on an upgrade (fast->deep at the same commit) extern:// placeholders are left alone
    (diff_extern_edges=False). Go's fast pass omits self-CALLS, so deep does too (no emit_self_calls)."""
    try:
        from auryn.core.deep_sync import is_name_calls_edge as _is_name_calls_edge, should_drop_name_edge
        from auryn.core.deep_sync import verify_snapshot
        from auryn.core.scip_resolve import resolve_calls
    except ImportError:  # a plugin-only upgrade left an older auryn-core without the resolver
        logger.warning("go deep pass: this auryn-core lacks core.scip_resolve (upgrade auryn-core); "
                       "falling back to tree-sitter")
        return None
    import inspect
    _resolve_params = inspect.signature(resolve_calls).parameters
    # The Go plugin pins auryn-core UNVERSIONED, so a plugin-only upgrade can leave an older core whose
    # resolve_calls predates a keyword this pass passes. Check EVERY such keyword (not just path_prefix):
    # _deep_resolve_modules passes both `path_prefix` (#802) and `emit_implements` (interface dispatch), and
    # an unknown keyword would TypeError INSIDE the module worker -- past the ScipGoUnavailable handler -- so
    # the deep pass would crash instead of taking the documented tree-sitter fallback. Fall back cleanly.
    _missing = [kw for kw in ("path_prefix", "emit_implements") if kw not in _resolve_params]
    if _missing:
        logger.warning("go deep pass: this auryn-core's resolve_calls lacks %s (upgrade auryn-core); "
                       "falling back to tree-sitter", ", ".join(_missing))
        return None
    from auryn.ingestors.go import scip_go

    def moved() -> "str | None":
        live = writer.get_property("Project", {"id": proj_id}, "commit_sha")
        return str(live) if live is not None and live != entry_sha else None

    def _fall_back() -> "SyncStats | None":
        # deep can't proceed: no-op on a same-commit upgrade (the fast graph already exists here), else
        # None to fall through and build the fast graph; never roll a newer concurrent revision back.
        live = moved()
        if live is not None or is_upgrade:
            return SyncStats(commit_sha=live or target_sha, elapsed_seconds=time.monotonic() - started)
        return None

    locations = resolution.callable_locations(files, proj_id)
    module_errors: list[str] = []
    try:
        # scip-go needs an on-disk module checkout. A git source yields an immutable checkout at
        # target_sha; a LOCAL directory yields the live tree (as the fast parse also reads it), so an edit
        # landing between the parse and this SCIP read can skew the join -- worst case a few calls fall
        # back to fast. A content snapshot would close that live-dir window (v2).
        scip_go.ensure_tool()  # tool-missing -> fall back entirely; a single module's failure only skips it
        with source.working_tree(target_sha) as workdir:
            deep = _deep_resolve_modules(str(workdir), modules, locations, module_errors)
    except scip_go.ScipGoUnavailable as exc:
        logger.warning("go deep pass unavailable (%s); falling back to tree-sitter", exc)
        # Why this project stays at depth "fast", for auryn_status (it shows the reason while depth is "fast").
        _record_deep_unavailable(writer, proj_id, str(exc), target_sha)
        return _fall_back()

    if deep is None or (locations and not deep.covered_ids):
        # scip-go ran but analyzed none of our callables (no module loaded, no toolchain): don't make a
        # hollow depth="deep" claim -- fall back to the fast graph.
        logger.warning("go deep pass: scip-go covered no callables; falling back to tree-sitter")
        why = "scip-go analyzed none of this project's callables"
        if module_errors:  # every module failed to index: those are the reasons, not a missing tool
            why += ": " + _summarize(module_errors)
        _record_deep_unavailable(writer, proj_id, why, target_sha)
        return _fall_back()

    loc_by_id = {loc.id: loc for loc in locations}
    # Keep the project node at "fast" in the delta; depth is bumped to "deep" by an ATOMIC guarded write
    # AFTER the delta lands, so a concurrent ingest that moved the commit can't be overwritten with a stale
    # "deep" claim.
    project_node = _project_node(proj_id, project_name, repo_uri, target_sha, ref, "fast")

    # A fast edge that survives (a same-named call deep couldn't resolve keeps it) but whose exact pair deep
    # also wrote is emitted once, as the deep edge: two writes of one key would count it added every sync.
    deep_pairs = {(e.rel_type, str(e.from_key.get("id")), str(e.to_key.get("id")))
                  for e in itertools.chain(deep.edges, deep.impl_edges)}

    def make_target():  # re-iterable: stream_apply runs it once for nodes, once for edges
        yield project_node
        for item in resolution.resolve(files, proj_id, module_map):
            if _is_name_calls_edge(item) and should_drop_name_edge(item, deep, loc_by_id):
                continue  # deep identified this call -> drop the fast name-edge (deep edge replaces it)
            if isinstance(item, GraphEdge) and (
                    item.rel_type, str(item.from_key.get("id")), str(item.to_key.get("id"))) in deep_pairs:
                continue
            yield item
        yield from deep.edges
        yield from deep.impl_edges  # interface-dispatch bridge (concrete method -> interface method)

    verify_snapshot(source)  # the engine read the live tree: re-check before the freshness guard and the write
    live = moved()  # freshness guard before the write: discard a stale revision rather than clobber a newer one
    if live is not None:
        logger.warning("go deep pass: graph moved to %s while analyzing %s; discarding stale result",
                       live, target_sha)
        return SyncStats(commit_sha=live, elapsed_seconds=time.monotonic() - started)

    result = _apply(writer, proj_id, make_target, target_sha, started, files_parsed=len(files),
                    diff_extern_edges=not is_upgrade)
    # Atomically stamp depth="deep" only if the graph is STILL at this commit (GraphWriter.set_if) AND the
    # deep result is COMPLETE. In a multi-module repo a module whose scip-go failed is skipped, so the target
    # carries deep CALLS/IMPLEMENTS only from the modules that indexed -- and the recompute-delta would drop
    # the skipped module's deep-only IMPLEMENTS edges (which, unlike CALLS, have no fast-pass fallback). Leaving
    # depth at "fast" on a partial result keeps that honest (the MCP `deepening` note fires) and self-heals: a
    # later deep trigger re-runs and restores the skipped module once it indexes (Copilot #915).
    skipped = deep.metrics.get("skipped_modules", 0)
    if not skipped:
        writer.set_if("Project", proj_id, "depth", "deep", "commit_sha", target_sha)
    else:
        logger.warning("go deep: %d module(s) failed to index -- leaving depth=fast (partial deep); a later "
                       "deep run will complete it", skipped)
        # Nothing re-runs it on its own, so without a reason status would have agents poll for a "deep"
        # that waits on these modules being fixed and the project re-indexed.
        _record_deep_unavailable(writer, proj_id, f"{skipped} Go module(s) failed to index, so deep analysis "
                                 f"is partial: {_summarize(module_errors)}", target_sha)
    logger.info("go deep: %d resolved / %d external CALLS over %d/%d callables covered",
                deep.metrics["resolved"], deep.metrics["external"], len(deep.covered_ids), len(locations))
    _reconcile_gomod(writer, proj_id, modules)
    return _finish(writer, proj_id, source, result)


def _route(writer, source, target_sha, ref, current_sha, *, project_name, repo_uri) -> "SyncStats | None":
    """Attempt an incremental resync via the shared engine's git routing; return SyncStats or None
    to fall back to the full recompute. GO_SPEC sets `provenance_rels`, so route_incremental
    dispatches to the authored-shared engine (incremental_sync_authored)."""
    from auryn.core.incremental_scoped import route_incremental
    from auryn.ingestors.go.incremental import GO_SPEC

    s = route_incremental(
        writer, GO_SPEC, source, target_sha, ref, current_sha,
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

    # stream_apply writes the delta without materialising the target graph, and returns the linkage strings
    # collected inline (see graph_sync.stream_apply / core.linkage). The deep pass passes
    # diff_extern_edges=False on an upgrade so it doesn't prune the fast pass's extern:// placeholder CALLS
    # (it can't author cross-repo edges; reconcile_linkages heals them later).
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


_GO_MOD = "go.mod"


def _read_modules(source, target_sha: str) -> list:
    """Parse every `go.mod` at the target into a list of `gomod.GoModule`."""
    mods = []
    for rel, blob in source.list_files(target_sha, _GO_MOD, set(_EXCLUDED_DIR_NAMES)):
        mdir = rel[: -len(_GO_MOD)].rstrip("/")
        mods.append(gomod.parse_gomod(mdir, source.read_blob(blob)))
    return mods


def _module_map_from_graph(writer, proj_id: str) -> dict:
    """Reconstruct `{module_dir: module_path}` from the graph's Module nodes -- compared against the
    target manifests to decide whether a go.mod structural change forces a full recompute."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    return {
        str(mdir): str(mpath) for mdir, mpath in writer.ro_query(
            "MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi RETURN m.dir, m.name", {"lo": lo, "hi": hi}
        ).result_set
    }


def _reconcile_gomod(writer, proj_id: str, modules: list) -> None:
    """Layer the manifest-only facts onto the Module tier (go version + crate-to-crate require
    DEPENDS_ON), deterministically from the go.mod set -- so the differential oracle's
    incremental == full holds (the delta callbacks can't read a go.mod; this step, which has source,
    is where that data enters). Runs in BOTH the full and incremental paths.

    A Module is MERGED (not just enriched): resolution authors it from the module map and the
    aggregation refcount GCs it when its last .go file goes, but a manifest-backed module must
    OUTLIVE its source files (a full ingest emits it from the go.mod regardless) -- so we recreate it
    here, stamping the shared `:Entity` label the normal upsert path adds, and (re)attach it to the
    Project. `_module_map_from_graph` therefore always mirrors the go.mod set, keeping the structural-
    change fallback exact."""
    path_to_dir = {m.module_path: m.dir for m in modules if m.module_path}
    desired: set[tuple[str, str]] = set()
    for m in modules:
        if m.module_path is None:
            continue
        external = []
        for req in m.requires:
            if req.indirect:
                continue
            if req.module_path in path_to_dir and path_to_dir[req.module_path] != m.dir:
                desired.add((module_id(proj_id, m.dir), module_id(proj_id, path_to_dir[req.module_path])))
            elif req.module_path not in path_to_dir:
                external.append(f"{req.module_path} {req.version}".strip())
        writer.query(
            "MERGE (mod:Module {id: $id}) "
            "SET mod:Entity, mod.name = $name, mod.qualified_name = $name, mod.dir = $dir, "
            "mod.go_version = $gv, mod.external_requires = $ext "
            "WITH mod MATCH (p:Project {id: $proj}) MERGE (p)-[:HAS_MODULE]->(mod)",
            {"id": module_id(proj_id, m.dir), "name": m.module_path, "dir": m.dir,
             "proj": proj_id, "gv": m.go_version, "ext": sorted(set(external))},
        )

    existing = writer.ro_query(
        "MATCH (a:Module)-[:DEPENDS_ON]->(b:Module) WHERE a.id STARTS WITH $pre RETURN a.id, b.id",
        {"pre": proj_id + "/module"},
    ).result_set
    for a, b in existing:
        if (str(a), str(b)) not in desired:
            writer.query("MATCH (a:Module {id: $a})-[r:DEPENDS_ON]->(b:Module {id: $b}) DELETE r",
                         {"a": str(a), "b": str(b)})
    for a, b in sorted(desired):
        writer.query(
            "MATCH (a:Module {id: $a}), (b:Module {id: $b}) "
            "MERGE (a)-[r:DEPENDS_ON]->(b) SET r.kind = 'gomod', r.resolution = 'name'",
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
    """GitLanguage adapter for the multi-language endpoint (Go has no solution/cache knobs --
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


def scip_go_language_sync(writer, source, target_sha, **kwargs) -> LanguageIngestResult:
    """Deep-phase GitLanguage `deep_sync` thunk (scip-go / SCIP, degrading to the fast pass)."""
    return _git_language_sync(writer, source, target_sha, engine="scip_go", **kwargs)


# The GitLanguage is registered by the import-light plugin.py (the entry-point target), whose lazy
# `sync`/`deep_sync` thunks call the adapters above -- so importing this tree-sitter engine module (and,
# for the deep phase, scip-go) is deferred until a source actually contains Go files.
