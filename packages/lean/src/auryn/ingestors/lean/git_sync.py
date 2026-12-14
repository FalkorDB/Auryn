"""Git-tracked (and directory) Lean ingestion.

The fast pass resyncs incrementally (incremental.py, the authored-shared engine) when the graph holds an
earlier commit with the same Lake roots; otherwise -- a first ingest, a lakefile added or removed (module names
move), the deep pass -- it recomputes the whole Lean subgraph and deltas it onto the graph
(graph_sync.stream_apply).

The Project carries `depth`: "fast" after the scanner, "deep" once Lean covered it. A re-run at the same commit
short-circuits only when the existing depth is at least the requested one, so the deep phase still runs right
after the fast one, and a fast re-run never downgrades a deep graph.

The deep pass builds in place: a local directory in its own `.lake/`; a git source (a URL) in a persistent
checkout under the cache root (`lean-builds/`), brought to each commit by rewriting only the files that
changed, so Lake rebuilds only what they affect instead of the whole project from a cold temp copy."""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path

from auryn.core.graph_sync import stream_apply
from auryn.core.parallel import parse_blobs_ordered
from auryn.core.registry import LanguageIngestResult
from auryn.ingestors.lean import deep as lean_deep
from auryn.ingestors.lean import incremental, resolution
from auryn.ingestors.lean.ids import project_id
from auryn.ingestors.lean.plugin import EXCLUDED_DIR_NAMES, FILE_SUFFIXES
from auryn.ingestors.lean.resolution import SourceFile
from auryn.ingestors.lean.scanner import parse_source
from auryn.ingestors.lean.schema import NODE_SCHEMAS

logger = logging.getLogger(__name__)

_DEPTH_RANK = {None: 0, "": 0, "fast": 1, "deep": 2}


def sync_at(writer, source, target_sha: str, project_name: str, repo_uri: str, ref: str | None,
            deep: bool = False, cache_root: Path | None = None) -> LanguageIngestResult:
    started = time.monotonic()
    proj_id = project_id(project_name)
    requested = "deep" if deep else "fast"

    writer.setup_schema(NODE_SCHEMAS)
    current_sha = writer.get_property("Project", {"id": proj_id}, "commit_sha")
    current_depth = writer.get_property("Project", {"id": proj_id}, "depth")
    if current_sha == target_sha and _DEPTH_RANK.get(current_depth, 0) >= _DEPTH_RANK[requested]:
        return LanguageIngestResult(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)

    excluded = set(EXCLUDED_DIR_NAMES)
    lake_entries = [(p, b) for name in lean_deep.LAKEFILES for p, b in source.list_files(target_sha, name, excluded)]
    roots = lean_deep.lake_roots([p for p, _ in lake_entries])
    srcdirs = _src_dirs(source, lake_entries, roots)

    # Incremental resync, fast pass only. GUARD: the Lake roots name every module, so when they moved (a
    # lakefile added or removed) untouched files' modules -- and their private declarations' ids -- move too,
    # which only a full recompute re-emits.
    if (not deep and current_sha and current_sha != target_sha
            and writer.get_property("Project", {"id": proj_id}, "lake_roots") == incremental.roots_signature(roots, srcdirs)):
        from auryn.core.incremental_scoped import route_incremental

        stats = route_incremental(writer, incremental.lean_spec(roots, srcdirs), source, target_sha, ref, current_sha,
                                  project_name=project_name, repo_uri=repo_uri, logger=logger)
        if stats is not None:
            return _finish(writer, proj_id, source, LanguageIngestResult(
                nodes_added=stats.nodes_added, nodes_updated=stats.nodes_updated, nodes_removed=stats.nodes_removed,
                edges_added=stats.edges_added, edges_updated=stats.edges_updated, edges_removed=stats.edges_removed,
                files_parsed=stats.files_parsed, files_cached=stats.files_cached, commit_sha=target_sha,
                elapsed_seconds=time.monotonic() - started, broken_files=list(stats.broken_files)))

    entries = [(p, b) for p, b in source.list_files(target_sha, ".lean", excluded)
               if p.rsplit("/", 1)[-1] not in lean_deep.LAKEFILES]
    raws = parse_blobs_ordered(entries, source.read_blob, parse_source,
                               preload=["auryn.ingestors.lean.scanner"], logger=logger)
    files = []
    for rf in raws:
        rf.module = lean_deep.module_of(rf.path, roots, srcdirs)
        files.append(SourceFile(path=rf.path, module=rf.module, raw=rf, root=lean_deep.root_of(rf.path, roots)))

    export = None
    depth = "fast"
    if deep:
        export = _deep_export(writer, source, target_sha, proj_id, roots, files, repo_uri, cache_root, srcdirs)
        if (export is None or not export.modules) and current_sha == target_sha:
            # nothing Lean exported: the graph already holds this commit's fast pass
            return LanguageIngestResult(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)
        # "deep" only when Lean covered every Lake project: a partial export keeps "fast", so a same-commit
        # retry still runs the deep pass once the failure clears
        depth = "deep" if export is not None and export.modules and not export.incomplete else "fast"

    project_node = incremental.project_node(project_name, repo_uri, proj_id, target_sha, ref, roots=roots,
                                            srcdirs=srcdirs, depth=depth)

    def make_target():  # re-iterable: stream_apply runs it once for nodes, once for edges
        return itertools.chain([project_node], resolution.resolve(files, proj_id, export))

    from auryn.core.linkage import reconcile_linkages

    stats, reals, placeholders = stream_apply(writer, proj_id, [s.label for s in NODE_SCHEMAS], make_target)
    reconcile_linkages(writer, reals, placeholders)
    return _finish(writer, proj_id, source, LanguageIngestResult(
        nodes_added=stats.nodes_added, nodes_updated=stats.nodes_updated, nodes_removed=stats.nodes_removed,
        edges_added=stats.edges_added, edges_updated=stats.edges_updated, edges_removed=stats.edges_removed,
        files_parsed=len(files), files_cached=0, commit_sha=target_sha,
        elapsed_seconds=time.monotonic() - started))


def _finish(writer, proj_id: str, source, result: LanguageIngestResult) -> LanguageIngestResult:
    """Record the working-tree base the next save-triggered incremental resync diffs against (a no-op for
    git and plain-directory sources)."""
    from auryn.core.incremental_scoped import stamp_worktree
    from auryn.core.local_source import WorkingTreeSource

    if isinstance(source, WorkingTreeSource):
        stamp_worktree(writer, proj_id, source, FILE_SUFFIXES)
    return result


def _src_dirs(source, lake_entries, roots: list[str]) -> dict[str, list[str]]:
    """Each Lake root's configured library source dirs (`srcDir`), read from its lakefile."""
    out: dict[str, list[str]] = {}
    for path, blob in lake_entries:
        root = path.rsplit("/", 1)[0] if "/" in path else ""
        if root not in roots:
            continue
        try:
            text = source.read_blob(blob).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 -- an unreadable lakefile: Lake's default layout
            logger.warning("lean: could not read %s (%s); assuming Lake's default source layout", path, exc)
            continue
        dirs = lean_deep.src_dirs(text)
        if dirs:
            out[root] = sorted(set(out.get(root, [])) | set(dirs), key=len, reverse=True)
    return out


def _deep_export(writer, source, target_sha: str, proj_id: str, roots: list[str], files: list[SourceFile],
                 repo_uri: str, cache_root: Path | None, srcdirs: dict[str, list[str]] | None = None):
    """Lean's view of every Lake project, or None (recorded on the Project) when there is no Lean to run."""
    by_root: dict[str, list[str]] = {}
    imports: dict[str, dict[str, list[str]]] = {}  # per Lake root: two projects may each have a `Main`
    nonempty: set[tuple[str, str]] = set()
    for f in files:
        root = max((r for r in roots if r == "" or f.path.startswith(r + "/")), key=len, default=None)
        if root is not None:
            by_root.setdefault(root, []).append(f.module)
            imports.setdefault(root, {})[f.module] = list(f.raw.imports)
            if f.raw.decls:
                nonempty.add((root, f.module))
    if not by_root:
        _record_deep_unavailable(writer, proj_id, "no Lake project (lakefile.lean / lakefile.toml)", target_sha)
        return None
    try:
        lean_deep.find_lake()  # before any checkout: no toolchain, no work
        with _build_tree(source, target_sha, repo_uri, cache_root) as workdir:
            export = lean_deep.export(str(workdir), roots, by_root, imports, srcdirs, nonempty)
    except lean_deep.LeanUnavailable as exc:
        logger.warning("lean deep pass unavailable (%s); keeping the fast pass", exc)
        _record_deep_unavailable(writer, proj_id, str(exc), target_sha)
        return None
    if not export.modules:
        _record_deep_unavailable(writer, proj_id, "no Lake project built (see the ingest log)", target_sha)
    elif export.incomplete:
        _record_deep_unavailable(writer, proj_id, "partial: some modules didn't build or export in "
                                 + ", ".join(r or "." for r in export.incomplete) + " (they keep the fast pass)",
                                 target_sha)
    return export


@contextlib.contextmanager
def _build_tree(source, target_sha: str, repo_uri: str, cache_root: Path | None) -> Iterator[Path]:
    """Where to build: a local directory is built in place (its own `.lake/`); a git source in a checkout kept
    under the cache root, one per repo, so its `.lake/` survives from one sync to the next (see the module doc)
    -- held under a lock, since two syncs of one repo would otherwise build in it at once. Set
    `AURYN_LEAN_BUILD_CACHE=0`, or use a source without `checkout_into`, for a fresh temp copy each time."""
    checkout = getattr(source, "checkout_into", None)
    if checkout is None or os.environ.get("AURYN_LEAN_BUILD_CACHE", "1") == "0":
        with source.working_tree(target_sha) as workdir:
            yield Path(workdir)
        return
    from auryn.core.git_source import cache_home

    builds = Path(cache_root or cache_home()) / "lean-builds"
    builds.mkdir(parents=True, exist_ok=True)
    dest = builds / hashlib.sha256(repo_uri.encode()).hexdigest()[:32]
    with _locked(builds / f"{dest.name}.lock"):
        yield checkout(target_sha, dest)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """An exclusive advisory lock on `path` (no lock where the platform has no `fcntl`)."""
    try:
        import fcntl
    except ImportError:  # Windows
        yield
        return
    with open(path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _record_deep_unavailable(writer, proj_id: str, reason: str, sha: str) -> None:
    """`GraphWriter.record_deep_unavailable`, skipped on an older auryn-core that lacks it; a failed write is
    only logged (the reason is an auryn_status hint, never worth the fast pass)."""
    record = getattr(writer, "record_deep_unavailable", None)
    if record is None:
        return
    try:
        record(proj_id, reason, sha)
    except Exception:
        logger.warning("could not record why the Lean deep pass was unavailable", exc_info=True)


def _language_sync(writer, source, target_sha, *, repo_uri: str, project_name: str, solution_name=None,
                   ref=None, cache_root=None, deep: bool) -> LanguageIngestResult:
    return sync_at(writer, source, target_sha, project_name=project_name, repo_uri=repo_uri, ref=ref, deep=deep,
                   cache_root=cache_root)


def fast_language_sync(writer, source, target_sha, **kwargs) -> LanguageIngestResult:
    return _language_sync(writer, source, target_sha, deep=False, **kwargs)


def deep_language_sync(writer, source, target_sha, **kwargs) -> LanguageIngestResult:
    return _language_sync(writer, source, target_sha, deep=True, **kwargs)
