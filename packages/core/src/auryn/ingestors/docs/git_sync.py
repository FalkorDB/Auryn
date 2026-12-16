"""Git-tracked (and directory) documentation ingestion.

- **Incremental** (a graph already at another commit, and a source that can diff -- a git clone or a git
  working tree, ADR 0002): only the documents a commit changed are re-read and rebuilt, plus the
  documents whose links reach one of them (a link to a new or removed heading must appear or go).
  Each rebuilt document's nodes and its own edges (HAS_SECTION, LINKS_TO) are replaced; every other
  document is untouched, so links into it are kept. Falls back to the full recompute when a
  reStructuredText file changed (a `:ref:` label can name a section in any file) or links to or includes
  a changed document, or when a document became or stopped being a translated or old-version copy
  (copies.py).
- **Full recompute** (first sync, plain directory, or any fallback): the whole documentation subgraph at
  `target_sha`, diffed onto the graph (graph_sync.stream_apply) -- the model every file-based ingestor uses.

Registered as the `docs` GitLanguage by the import-light plugin.py, so this module is imported
only when a source has supported documentation or a prior documentation subgraph to clean up."""

from __future__ import annotations

import dataclasses
import itertools
import logging
import posixpath
import time
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core import dep_policy
from auryn.core.graph_client import SHARED_NODE_LABEL
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.graph_sync import unstamped
from auryn.core.graph_sync import stream_apply
from auryn.core.incremental_scoped import ChangeSet
from auryn.core.registry import LanguageIngestResult, match_patterns
from auryn.ingestors.docs.build import build_graph
from auryn.ingestors.docs.copies import KEEP_COPIES_ENV, copies, keep_copies
from auryn.ingestors.docs.file_parser import parse_source
from auryn.ingestors.docs.ids import project_id
from auryn.ingestors.docs.links import RST_SUFFIX, is_external, resolve_path, split_target
from auryn.ingestors.docs.model import ParsedDoc
from auryn.ingestors.docs.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.docs.plugin import file_suffixes
from auryn.ingestors.docs.rst_parser import parse_rst_labels
from auryn.ingestors.docs.schema import (
    MENTIONS_SCHEMAS,
    NODE_SCHEMAS,
    OWNED_LABELS,
)

logger = logging.getLogger(__name__)

# A Sphinx `conf.py` marks the root a leading-slash `:doc:` or toctree target is read from, so a change to
# one is diffed with the documents: it can move where an unchanged document's links point.
_SPHINX_CONF = "conf.py"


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

    writer.setup_schema(NODE_SCHEMAS, MENTIONS_SCHEMAS)
    # The copies setting the graph was read with: a sync at the same commit under another one re-reads.
    mode = "keep" if keep_copies() else "skip"
    rst_enabled = RST_SUFFIX in file_suffixes()
    # So does the dependency policy (`auryn ingest --include-deps`): `vendor/...` documents come or go.
    deps = dep_policy.ingest_deps_enabled()
    rows = writer.ro_query(
        "MATCH (p:Project {id: $id}) RETURN p.commit_sha, p.doc_copies, p.doc_rst, p.ingest_deps", {"id": proj_id},
    ).result_set
    current_sha, current_mode, current_rst, current_deps = rows[0] if rows else (None, None, None, None)
    same_deps = bool(current_deps) == deps  # a graph from before this stamp was read without dependencies
    # Installing or removing docutils changes the document set even without any source changes.
    if current_sha == target_sha and current_mode == mode and current_rst == rst_enabled and same_deps:
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)
    project_node = GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref,
         "doc_copies": mode, "doc_rst": rst_enabled, "ingest_deps": deps,
         **_worktree_record(source)},
    )
    # A git diff never lists the dependency files a new policy adds or drops: the full path reads them.
    if current_sha and current_sha != target_sha and current_rst == rst_enabled and same_deps:
        stats = _incremental(writer, source, target_sha, current_sha, proj_id, project_node, started)
        if stats is not None:
            return stats

    listed = sorted(_list_documents(source, target_sha).items())
    skipped = _copies([p for p, _ in listed])
    listed = [(p, b) for p, b in listed if p not in skipped]
    roots = _sphinx_roots(source, target_sha) if any(p.endswith(RST_SUFFIX) for p, _ in listed) else []
    files = []
    failed: list[str] = []  # documents that failed to read, reported to the caller
    # (Sphinx project, reStructuredText `.. _label:`) -> (path, section key): a label is its project's own.
    labels: dict[tuple[str | None, str], tuple[str, str]] = {}
    for path, blob_sha in listed:
        try:
            data = source.read_blob(blob_sha)
            if path.endswith(RST_SUFFIX):
                parsed, doc_labels = parse_rst_labels(data, path, _root_of(path, roots))
                project = _project_of(path, roots)
                for label, key in doc_labels.items():
                    labels.setdefault((project, label), (path, key))
            else:
                parsed = parse_source(data)
            files.append((path, parsed))
        except ImportError:
            raise
        except Exception:  # noqa: BLE001
            # KNOWN LIMITATION (as in the deployment tier): a failed read drops the document from the
            # target, so this sync REMOVES its prior nodes -- no keep-last-good. The commit is left
            # unstamped, so the next sync, even at this commit, reads every document again.
            failed.append(path)
            logger.warning("failed to read document %s (its graph nodes are removed this sync)", path, exc_info=True)
    # Every `:ref:` becomes a link to its label's section, or goes when no document defines the label.
    files = [(p, _resolve_refs(d, labels, _project_of(p, roots)) if p.endswith(RST_SUFFIX) else d)
             for p, d in files]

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

    stats, _reals, _placeholders = stream_apply(writer, proj_id, OWNED_LABELS, make_target)
    elapsed = time.monotonic() - started
    logger.info("docs: %d document(s), +%dn/%de in %.2fs", len(files), stats.nodes_added, stats.edges_added, elapsed)
    return SyncStats(
        nodes_added=stats.nodes_added, nodes_updated=stats.nodes_updated, nodes_removed=stats.nodes_removed,
        edges_added=stats.edges_added, edges_updated=stats.edges_updated, edges_removed=stats.edges_removed,
        commit_sha=target_sha, elapsed_seconds=elapsed, files_parsed=len(files), broken_files=failed,
    )


def _list_documents(source, target_sha: str):
    return dict(source.list_files_glob(target_sha, match_patterns(file_suffixes()), set(_EXCLUDED_DIR_NAMES)))


def _diff_suffixes() -> tuple[str, ...]:
    return (*file_suffixes(), _SPHINX_CONF)


def _changes(writer, source, target_sha: str, current_sha: str, proj_id: str) -> ChangeSet | None:
    """The documents that differ between the graph's commit and the target, from whichever git producer
    the source offers (ADR 0002): a working tree (diff against the stamped base + the files dirty last
    time) or a clone (commit-to-commit diff). None when the source can't diff."""
    from auryn.core.incremental_scoped import _multi_suffix_diff, _prev_dirty, _worktree_changeset
    from auryn.core.local_source import WorkingTreeSource

    suffixes = _diff_suffixes()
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
    """The translated and old-version documents among `paths` (copies.py), logged; none with
    ``AURYN_DOC_COPIES=keep``."""
    if keep_copies():
        return set()
    found = copies(paths)
    if found:
        reasons = sorted({why.split(" (")[0] for why in found.values()})
        logger.info("docs: left out %d translated or old-version document(s) (%s=keep keeps them): %s",
                    len(found), KEEP_COPIES_ENV, "; ".join(reasons[:5]) + (" ..." if len(reasons) > 5 else ""))
    return set(found)


def _incremental(writer, source, target_sha: str, current_sha: str, proj_id: str,
                 project_node: GraphNode, started: float) -> SyncStats | None:
    """Rebuild only the documents a commit touched; None to fall back to the full recompute."""
    changes = _changes(writer, source, target_sha, current_sha, proj_id)
    if changes is None:
        return None
    listed = _list_documents(source, target_sha)
    if any(posixpath.basename(p) == _SPHINX_CONF for p in changes.present_paths() + changes.removed_paths()) \
            and any(p.endswith(RST_SUFFIX) for p in listed):
        return None  # a Sphinx root appeared, went or moved: any reST link may now point elsewhere
    skipped = _copies(listed)
    suffixes = file_suffixes()
    changed = {p for p in changes.present_paths()
               if p.endswith(suffixes) and not _excluded(p) and p not in skipped}
    removed = {p for p in changes.removed_paths() if p.endswith(suffixes) and not _excluded(p)} - changed
    if any(p.endswith(RST_SUFFIX) for p in changed | removed):
        return None  # a `:ref:` label may name a section of any file: rebuild them all

    prefix = proj_id + "/"
    stored = writer.ro_query(
        "MATCH (d) WHERE (d:Document OR d:Section) AND d.id STARTS WITH $p RETURN d.path, d.id, d.links",
        {"p": prefix},
    ).result_set
    # A document no commit touched can still become a copy (an `en/` twin appeared) or stop being one
    # (its twin went): what the graph holds must match what a full sync would read, else rebuild all.
    held = {str(path) for path, _nid, _links in stored}
    if held - changed - removed != set(listed) - skipped - changed - removed:
        return None
    keys: dict[str, set[str]] = defaultdict(set)
    linked_to_change: set[str] = set()
    for path, nid, links in stored:
        path, nid = str(path), str(nid)
        if "#" in nid:
            keys[path].add(nid.rsplit("#", 1)[1])
        else:
            keys.setdefault(path, set())
        if path in changed or path in removed:
            continue
        for link in links or ():
            if is_external(link):
                continue
            target, _fragment = split_target(link)
            if target and resolve_path(path, target) in (changed | removed):
                linked_to_change.add(path)
                break

    rebuild = (changed | linked_to_change) - removed
    if any(p.endswith(RST_SUFFIX) for p in rebuild):
        return None  # an `.rst` document that links or includes a changed one: only the full path reads reST
    files = []
    failed: list[str] = []
    for path in sorted(rebuild):
        if path not in listed:
            continue
        try:
            files.append((path, parse_source(source.read_blob(listed[path]))))
        except ImportError:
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
    current = {str(r[0]) for r in writer.ro_query(
        "MATCH (n) WHERE (n:Document OR n:Section) AND n.path IN $paths AND n.id STARTS WITH $p RETURN n.id",
        {"paths": gone_paths, "p": prefix},
    ).result_set} if gone_paths else set()
    wanted = {str(n.key["id"]) for n in nodes}
    stale = sorted(current - wanted)
    kept = sorted(current & wanted)

    if stale or kept or nodes or edges:
        # Cleared before the first write and stamped after the last, as a full sync does: a write that
        # fails between leaves no stamp, so the next sync, to any commit, recomputes in full.
        writer.merge_nodes([unstamped(project_node)])
    if stale:
        writer.query(f"UNWIND $ids AS i MATCH (n:{SHARED_NODE_LABEL} {{id: i}}) WHERE n:Document OR n:Section "
                     "DETACH DELETE n", {"ids": stale})
    if kept:  # a rebuilt document's own edges are re-emitted below; edges INTO it are other documents'
        writer.query(f"MATCH (a:{SHARED_NODE_LABEL})-[r:HAS_SECTION|LINKS_TO]->() WHERE a.id IN $ids DELETE r",
                     {"ids": kept})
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
        nodes_added=len(wanted - current), nodes_updated=len(kept), nodes_removed=len(stale),
        edges_added=len(edges), commit_sha=target_sha, elapsed_seconds=elapsed,
        files_parsed=len(files), files_cached=max(len(keys) - len(files), 0), broken_files=failed,
    )


def _worktree_record(source) -> dict:
    """A working tree's base commit and saved-but-uncommitted files, for the next save-triggered sync
    to diff against. They go on the Project node with its commit stamp, in the same write: a stamp
    without them would take a later revert for no change. When they can't be read (a repository with
    no commit yet), the old ones are removed, so the next sync recomputes in full."""
    from auryn.core.incremental_scoped import worktree_record
    from auryn.core.local_source import WorkingTreeSource

    if not isinstance(source, WorkingTreeSource):
        return {}
    try:
        return worktree_record(source, _diff_suffixes())
    except Exception as e:  # noqa: BLE001
        logger.info("docs: working-tree base unavailable (%s); the next sync recomputes in full", e)
        return {"base_commit": None, "dirty_paths": None}


def _sphinx_roots(source, target_sha: str) -> list[str]:
    """The folders holding a Sphinx `conf.py` -- each one the root a `:doc:`/toctree target with a
    leading `/` is relative to. Deepest first, so a nested project wins over an outer one."""
    found = source.list_files_glob(target_sha, ("conf.py",), set(_EXCLUDED_DIR_NAMES))
    return sorted({posixpath.dirname(p) for p, _ in found}, key=lambda d: -d.count("/") - (1 if d else 0))


def _root_of(path: str, roots: list[str]) -> str:
    """The Sphinx root of a document: the deepest `conf.py` folder above it (`.` for one at the repo
    root), else its own folder."""
    for root in roots:
        if not root or path.startswith(root + "/"):
            return root or "."
    return posixpath.dirname(path)


def _project_of(path: str, roots: list[str]) -> str | None:
    """The Sphinx project a document is part of: the deepest `conf.py` folder above it, or None for a
    document under no `conf.py` (those share one set of labels)."""
    return next((root for root in roots if not root or path.startswith(root + "/")), None)


def _resolve_refs(doc: ParsedDoc, labels: dict[tuple[str | None, str], tuple[str, str]],
                  project: str | None) -> ParsedDoc:
    """Turn `ref:<label>` links into repo-root links to the labelled document or section (the form
    build_graph resolves into LINKS_TO), looking the label up in the document's own Sphinx project, as
    Sphinx does; a label no document of that project defines is dropped."""

    def fix(links: tuple[str, ...]) -> tuple[str, ...]:
        out: dict[str, None] = {}
        for link in links:
            if not link.startswith("ref:"):
                out.setdefault(link, None)
                continue
            hit = labels.get((project, link[4:]))
            if hit:
                path, key = hit
                out.setdefault(f"/{path}#{key}" if key else f"/{path}", None)
        return tuple(out)

    return dataclasses.replace(
        doc,
        preamble_links=fix(doc.preamble_links),
        sections=tuple(dataclasses.replace(s, links=fix(s.links)) for s in doc.sections),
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
