"""Git-tracked (and directory) documentation ingestion.

- **Incremental** (a graph already at another commit, and a source that can diff -- a git clone or a git
  working tree, ADR 0002): only the documents a commit changed are re-read and rebuilt, plus the
  documents whose links reach one of them (a link to a new or removed heading must appear or go).
  Each rebuilt document's nodes and its own edges (HAS_SECTION, LINKS_TO between documents) are replaced;
  the stitch's LINKS_TO into code are the stitch's to keep. Every other document is untouched, so links
  into it are kept. A translation (copies.py) is known by its path alone, so the copy filter only ever
  looks at the paths a commit changed. A commit that changes no document lists and reads nothing.
- **Full recompute** (first sync, plain directory, or any fallback): the whole documentation subgraph at
  `target_sha`, diffed onto the graph (graph_sync.stream_apply) -- the model every file-based ingestor uses.

Either way the `Project` keeps, for the stitch (stitch.py), every path -- code too -- a sync changed since the
stitch last ran (`STITCH_PATHS`), so the stitch re-reads only the documents those changes reach. A full
recompute clears it: the stitch then reads every document.

Registered as the `docs` GitLanguage by the import-light plugin.py, so this module is imported
only when a source has supported documentation or a prior documentation subgraph to clean up."""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core import dep_policy
from auryn.core.graph_client import SHARED_NODE_LABEL, ro_rows_chunked, write_chunked
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.graph_sync import fingerprint, stream_apply, unstamped
from auryn.core.incremental_scoped import ChangeSet
from auryn.core.local_source import SnapshotChangedError
from auryn.core.registry import LanguageIngestResult, match_patterns
from auryn.ingestors.docs.build import build_graph
from auryn.ingestors.docs.copies import KEEP_COPIES_ENV, copies, copy_reason, keep_copies
from auryn.ingestors.docs.file_parser import parse_source
from auryn.ingestors.docs.ids import project_id
from auryn.ingestors.docs.links import is_external, resolve_path, split_target
from auryn.ingestors.docs.matching import PROVENANCE
from auryn.ingestors.docs.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.docs.plugin import file_suffixes
from auryn.ingestors.docs.schema import (
    NODE_SCHEMAS,
    OWNED_LABELS,
    STITCH_EDGE_SCHEMAS,
    STITCH_PATHS,
)

logger = logging.getLogger(__name__)

# More changed paths than this since the stitch last ran: it reads every document instead.
_MAX_STITCH_PATHS = 1000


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
    broken_files: list[str] = field(default_factory=list)  # documents that failed to read: dropped, not stamped


def sync_at(writer, source, target_sha: str, *, project_name: str, repo_uri: str, ref: str | None) -> SyncStats:
    """Recompute the documentation subgraph at `target_sha` and delta it. `source` is duck-typed
    (GitRepoCache or LocalDirectorySource): only list_files_glob/read_blob are used."""
    started = time.monotonic()
    proj_id = project_id(project_name)

    writer.setup_schema(NODE_SCHEMAS, STITCH_EDGE_SCHEMAS)
    # The copies setting the graph was read with: a sync at the same commit under another one re-reads.
    mode = "keep" if keep_copies() else "skip"
    # So does the dependency policy (`auryn ingest --include-deps`): `vendor/...` documents come or go.
    deps = dep_policy.ingest_deps_enabled()
    rows = writer.ro_query(
        f"MATCH (p:Project {{id: $id}}) RETURN p.commit_sha, p.doc_copies, p.ingest_deps, p.{STITCH_PATHS}",
        {"id": proj_id},
    ).result_set
    current_sha, current_mode, current_deps, stitch_paths = rows[0] if rows else (None, None, None, None)
    same_deps = bool(current_deps) == deps  # a graph from before this stamp was read without dependencies
    if current_sha == target_sha and current_mode == mode and same_deps:
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)
    project_node = GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref,
         "doc_copies": mode, "ingest_deps": deps,
         STITCH_PATHS: None,  # a full read: the stitch reads every document (an incremental one sets it)
         **_worktree_record(source)},
    )
    # A git diff never lists the dependency files or translations a new setting adds or drops: the full
    # path reads them.
    if current_sha and current_sha != target_sha and same_deps and current_mode == mode:
        stats = _incremental(writer, source, target_sha, current_sha, proj_id, project_node, started,
                             stitch_paths)
        if stats is not None:
            return stats

    listed = sorted(_list_documents(source, target_sha).items())
    skipped = _copies([p for p, _ in listed])
    listed = [(p, b) for p, b in listed if p not in skipped]
    files = []
    failed: list[str] = []  # documents that failed to read, reported to the caller
    for path, blob_sha in listed:
        try:
            files.append((path, parse_source(source.read_blob(blob_sha))))
        except (ImportError, SnapshotChangedError):  # saved during the run: readable, so the sync stops
            raise
        except Exception:  # noqa: BLE001
            # KNOWN LIMITATION (as in the deployment tier): a failed read drops the document from the
            # target, so this sync REMOVES its prior nodes -- no keep-last-good. The commit is left
            # unstamped, so the next sync, even at this commit, reads every document again.
            failed.append(path)
            logger.warning("failed to read document %s (its graph nodes are removed this sync)", path, exc_info=True)

    # Don't stamp a phantom `docs://<project>` on a source with no documents. Still proceed when a
    # prior subgraph exists, so removing the last document cleans it up (recompute-to-empty).
    if not files and not writer.node_exists("Project", proj_id):
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started, broken_files=failed)

    stamp = unstamped(project_node) if failed else project_node

    def make_target():  # re-iterable: stream_apply runs it once for nodes, once for edges
        # Project node LAST, so commit_sha isn't stamped on a partial graph. With no documents left the
        # target is fully empty -- no Project either -- so the stale subgraph is removed in its entirety.
        tail = [stamp] if files else []
        return itertools.chain(build_graph(files, proj_id), tail)

    # The links into `extern://doc/` placeholders are the stitch's: it diffs them itself.
    stats, _reals, _placeholders = stream_apply(writer, proj_id, OWNED_LABELS, make_target, diff_extern_edges=False)
    elapsed = time.monotonic() - started
    logger.info("docs: %d document(s), +%dn/%de in %.2fs", len(files), stats.nodes_added, stats.edges_added, elapsed)
    return SyncStats(
        nodes_added=stats.nodes_added, nodes_updated=stats.nodes_updated, nodes_removed=stats.nodes_removed,
        edges_added=stats.edges_added, edges_updated=stats.edges_updated, edges_removed=stats.edges_removed,
        commit_sha=target_sha, elapsed_seconds=elapsed, files_parsed=len(files), broken_files=failed,
    )


def _list_documents(source, target_sha: str):
    return dict(source.list_files_glob(target_sha, match_patterns(file_suffixes()), set(_EXCLUDED_DIR_NAMES)))


def _changes(writer, source, target_sha: str, current_sha: str, proj_id: str) -> ChangeSet | None:
    """The paths that differ between the graph's commit and the target -- every path, code too: the stitch
    needs the code a commit changed -- from whichever git producer the source offers (ADR 0002): a
    working tree (diff against the stamped base + the files dirty last time) or a clone (commit-to-commit
    diff). None when the source can't diff."""
    from auryn.core.incremental_scoped import _multi_suffix_diff, _prev_dirty, _worktree_changeset
    from auryn.core.local_source import WorkingTreeSource

    suffixes = ("",)  # every path
    try:
        if isinstance(source, WorkingTreeSource):
            base = writer.get_property("Project", {"id": proj_id}, "base_commit")
            if not base:
                return None
            raw = _multi_suffix_diff(source.changed_since, base, suffixes)
            return _worktree_changeset(source, raw, _prev_dirty(writer, proj_id))
        if not hasattr(source, "diff_changed_files"):
            return None
        raw = _multi_suffix_diff(lambda _base, suf: source.diff_changed_files(current_sha, target_sha, suf),
                                 None, suffixes)
    except Exception as e:  # noqa: BLE001 -- an unreachable base (shallow clone) means: full recompute
        logger.info("docs: incremental resync unavailable (%s); full recompute", e)
        return None
    return ChangeSet(modified=raw["modified"], added=raw["added"], deleted=raw["deleted"], renamed=raw["renamed"])


def _excluded(path: str) -> bool:
    """Whether a changed path lies in a skipped folder -- the same rule the file listing applies
    (dependency folders are walked when dependency ingestion is on), so a delta sync sees exactly the
    documents a full sync would."""
    from auryn.core.dep_policy import effective_excluded_dirs

    skipped = effective_excluded_dirs(_EXCLUDED_DIR_NAMES)
    return any(part in skipped for part in path.split("/")[:-1])


def _copies(paths) -> set[str]:
    """The translated documents among `paths` (copies.py), logged; none with ``AURYN_DOC_COPIES=keep``."""
    if keep_copies():
        return set()
    found = copies(paths)
    if found:
        reasons = sorted(set(found.values()))
        logger.info("docs: left out %d translated document(s) (%s=keep keeps them): %s",
                    len(found), KEEP_COPIES_ENV, "; ".join(reasons[:5]) + (" ..." if len(reasons) > 5 else ""))
    return set(found)


def _left_out(path: str) -> bool:
    """Whether the document at `path` is a translation the docs leave out (copies.py)."""
    return not keep_copies() and copy_reason(path) is not None


def _incremental(writer, source, target_sha: str, current_sha: str, proj_id: str,
                 project_node: GraphNode, started: float, stitch_paths: str | None) -> SyncStats | None:
    """Rebuild only the documents a commit touched; None to fall back to the full recompute."""
    changes = _changes(writer, source, target_sha, current_sha, proj_id)
    if changes is None:
        return None
    project_node = GraphNode(project_node.label, project_node.key,
                             {**project_node.properties, STITCH_PATHS: _stitch_paths(stitch_paths, changes)})
    suffixes = file_suffixes()
    changed = {p for p in changes.present_paths()
               if p.endswith(suffixes) and not _excluded(p) and not _left_out(p)}
    removed = {p for p in changes.removed_paths()
               if p.endswith(suffixes) and not _excluded(p) and not _left_out(p)} - changed
    if not changed and not removed:
        # A commit that touches no document the docs read: nothing to list, read or rebuild. Only the
        # Project stamp moves (and a working tree's base with it).
        writer.merge_nodes([project_node])
        elapsed = time.monotonic() - started
        logger.info("docs: no document changed since %s, in %.2fs", current_sha[:12], elapsed)
        return SyncStats(commit_sha=target_sha, elapsed_seconds=elapsed)

    listed = _list_documents(source, target_sha)
    prefix = proj_id + "/doc/"  # not `/` alone: project `app/library` lives under `docs://app/` too
    stored = [row for label in ("Document", "Section") for row in writer.ro_query(
        f"MATCH (d:{label}) WHERE d.id STARTS WITH $p RETURN d.path, d.id, d.links", {"p": prefix},
    ).result_set]
    keys: dict[str, set[str]] = defaultdict(set)
    touched = changed | removed
    linked_to_change: set[str] = set()
    for path, nid, links in stored:
        path, nid = str(path), str(nid)
        if "#" in nid:
            keys[path].add(nid.rsplit("#", 1)[1])
        else:
            keys.setdefault(path, set())
        if path in touched:
            continue
        for link in links or ():
            if is_external(link):
                continue
            target, _fragment = split_target(link)
            if target and resolve_path(path, target) in touched:
                linked_to_change.add(path)
                break

    rebuild = (changed | linked_to_change) - removed
    files = []
    failed: list[str] = []
    for path in sorted(rebuild):
        if path not in listed:
            continue
        try:
            files.append((path, parse_source(source.read_blob(listed[path]))))
        except (ImportError, SnapshotChangedError):  # saved during the run: readable, so the sync stops
            raise
        except Exception:  # noqa: BLE001 -- as in sync_at: an unreadable document is dropped, and not stamped
            failed.append(path)
            logger.warning("failed to read document %s (its graph nodes are removed this sync)", path, exc_info=True)
    for path in removed | (rebuild - {p for p, _ in files}):
        keys.pop(path, None)
    for path, parsed in files:
        keys[path] = {s.key for s in parsed.sections}

    target = list(build_graph(files, proj_id, keys))
    nodes = [n for n in target if isinstance(n, GraphNode)]
    edges = [e for e in target if isinstance(e, GraphEdge)]
    gone_paths = sorted(removed | rebuild)
    stored_fp = {str(r[0]): r[1] for label in ("Document", "Section") for r in ro_rows_chunked(
        # One label per read: both index `path`, and a label test in WHERE scans every node instead.
        writer, f"MATCH (n:{label}) WHERE n.path IN $paths AND n.id STARTS WITH $p RETURN n.id, n._fingerprint",
        {"paths": gone_paths, "p": prefix}, "paths")} if gone_paths else {}
    current = set(stored_fp)
    wanted = {str(n.key["id"]) for n in nodes}
    stale = sorted(current - wanted)
    kept = sorted(current & wanted)
    counts = _counts(writer, proj_id, stored_fp, nodes, edges)

    if stale or kept or nodes or edges:
        # Cleared before the first write and stamped after the last, as a full sync does: a write that
        # fails between leaves no stamp, so the next sync, to any commit, recomputes in full.
        writer.merge_nodes([unstamped(project_node)])
    if stale:
        write_chunked(writer, f"UNWIND $ids AS i MATCH (n:{SHARED_NODE_LABEL} {{id: i}}) "
                      "WHERE n:Document OR n:Section DETACH DELETE n", {"ids": stale}, "ids")
    if kept:  # a rebuilt document's own edges are re-emitted below; edges INTO it are other documents',
        # and its LINKS_TO into code are the stitch's (it diffs them against the code each run)
        write_chunked(writer, f"MATCH (a:{SHARED_NODE_LABEL})-[r:HAS_SECTION|LINKS_TO]->() WHERE a.id IN $ids "
                      "AND coalesce(r.provenance, '') <> $p DELETE r", {"ids": kept, "p": PROVENANCE}, "ids")
    writer.merge_nodes(nodes)
    writer.merge_edges(edges)
    if keys:  # commit_sha last: never stamped on a partial graph, nor when a document failed to read
        writer.merge_nodes([unstamped(project_node) if failed else project_node])
    else:  # the last document went: no phantom Project
        writer.query("MATCH (p:Project {id: $id}) DETACH DELETE p", {"id": proj_id})
    elapsed = time.monotonic() - started
    logger.info("docs: incremental from %s: %d changed, %d removed, %d rebuilt for links, in %.2fs",
                current_sha[:12], len(changed), len(removed), len(linked_to_change), elapsed)
    return SyncStats(
        nodes_added=len(wanted - current), nodes_removed=len(stale), **counts, commit_sha=target_sha,
        elapsed_seconds=elapsed, files_parsed=len(files), files_cached=max(len(keys) - len(files), 0),
        broken_files=failed,
    )


def _counts(writer, proj_id: str, stored_fp: dict, nodes: list[GraphNode], edges: list[GraphEdge]) -> dict:
    """What an incremental sync really changes, read before it writes: a rebuilt node or edge whose
    `_fingerprint` (the hash every write stores) is unchanged is not counted. The edges compared are the
    ones the sync deletes and writes again -- HAS_DOCUMENT, HAS_SECTION and LINKS_TO out of the rebuilt
    and removed documents' nodes, not the stitch's links into code."""
    ids = sorted(stored_fp)
    old: dict[tuple[str, str, str], object] = {}
    if ids:
        rows = ro_rows_chunked(
            writer, f"MATCH (a:{SHARED_NODE_LABEL})-[r:HAS_SECTION|LINKS_TO]->(b) WHERE a.id IN $ids "
            "AND coalesce(r.provenance, '') <> $prov RETURN a.id, type(r), b.id, r._fingerprint",
            {"ids": ids, "prov": PROVENANCE}, "ids")
        rows += ro_rows_chunked(
            writer, f"MATCH (:Project {{id: $proj}})-[r:HAS_DOCUMENT]->(b:{SHARED_NODE_LABEL}) WHERE b.id IN $ids "
            "RETURN $proj, type(r), b.id, r._fingerprint", {"ids": ids, "proj": proj_id}, "ids")
        old = {(str(a), str(t), str(b)): fp for a, t, b, fp in rows}
    new = {(str(e.from_key["id"]), e.rel_type, str(e.to_key["id"])): fingerprint(e.properties) for e in edges}
    return {
        "nodes_updated": sum(1 for n in nodes if str(n.key["id"]) in stored_fp
                             and stored_fp[str(n.key["id"])] != fingerprint(n.properties)),
        "edges_added": len(new.keys() - old.keys()),
        "edges_updated": sum(1 for k, fp in new.items() if k in old and old[k] != fp),
        "edges_removed": len(old.keys() - new.keys()),
    }


def _stitch_paths(pending: str | None, changes: ChangeSet) -> str | None:
    """The paths changed since the stitch last ran: the ones it hasn't read yet, and this sync's. None
    stays None (the stitch reads every document), and so does a list too long to be worth a partial read."""
    if pending is None:
        return None
    try:
        paths = set(json.loads(pending))
    except (TypeError, ValueError):
        return None
    paths.update(changes.present_paths(), changes.removed_paths())
    return json.dumps(sorted(paths)) if len(paths) <= _MAX_STITCH_PATHS else None


def _worktree_record(source) -> dict:
    """A working tree's base commit and saved-but-uncommitted files, for the next save-triggered sync
    to diff against. They go on the Project node with its commit stamp, in the same write: a stamp
    without them would take a later revert for no change. With no commit yet there is no base, and when
    they can't be read the old ones are removed: either way the next sync recomputes in full."""
    from auryn.core.incremental_scoped import worktree_record
    from auryn.core.local_source import WorkingTreeSource

    if not isinstance(source, WorkingTreeSource):
        return {}
    try:  # every dirty path, code too: the stitch reads what the next save changes (_changes)
        return worktree_record(source, ("",))
    except Exception as e:  # noqa: BLE001
        logger.info("docs: working-tree base unavailable (%s); the next sync recomputes in full", e)
        return {"base_commit": None, "dirty_paths": None}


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
) -> LanguageIngestResult:
    """GitLanguage adapter for the multi-language endpoint (docs have no solution/cache knobs --
    accepted for the shared interface and ignored)."""
    s = sync_at(writer, source, target_sha, project_name=project_name, repo_uri=repo_uri, ref=ref)
    return LanguageIngestResult(
        nodes_added=s.nodes_added, nodes_updated=s.nodes_updated, nodes_removed=s.nodes_removed,
        edges_added=s.edges_added, edges_updated=s.edges_updated, edges_removed=s.edges_removed,
        files_parsed=s.files_parsed, files_cached=s.files_cached,
        commit_sha=s.commit_sha, elapsed_seconds=s.elapsed_seconds, broken_files=s.broken_files,
    )
