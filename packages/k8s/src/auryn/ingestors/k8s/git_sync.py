"""Git-tracked (and directory) Kubernetes-manifest ingestion: fully recompute the project's k8s
subgraph at `target_sha` and diff it onto the graph (graph_sync.stream_apply). v1 is full-recompute.
Registered as the `k8s` GitLanguage by the import-light plugin.py."""

from __future__ import annotations

import itertools
import logging
import time
from dataclasses import dataclass

from auryn.core.graph_model import GraphNode
from auryn.core.graph_sync import stream_apply
from auryn.core.local_source import read_blob_or_skip
from auryn.core.registry import LanguageIngestResult
from auryn.ingestors.k8s.build import build_graph
from auryn.ingestors.k8s.file_parser import parse_source
from auryn.ingestors.k8s.ids import project_id
from auryn.ingestors.k8s.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.k8s.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.k8s.schema import NODE_SCHEMAS, OWNED_LABELS

logger = logging.getLogger(__name__)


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


def sync_at(writer, source, target_sha: str, *, project_name: str, repo_uri: str, ref: str | None) -> SyncStats:
    started = time.monotonic()
    proj_id = project_id(project_name)

    writer.setup_schema(NODE_SCHEMAS)
    prior_sha = writer.get_property("Project", {"id": proj_id}, "commit_sha")
    # KNOWN LIMITATION (tier-wide, tracked): the commit_sha short-circuit ignores the source's
    # include/exclude selection, so re-ingesting the same SHA with a different file filter is skipped;
    # and because stream_apply writes nodes before edges/deletes, a mid-write failure can leave the SHA
    # stamped on a partial graph. Both are shared with the other file-based ingestors.
    if prior_sha == target_sha:
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)

    seen: dict[str, str] = {}
    for suffix in _FILE_SUFFIXES:
        for path, blob_sha in source.list_files(target_sha, suffix, set(_EXCLUDED_DIR_NAMES)):
            seen.setdefault(path, blob_sha)

    files = []
    for path, blob_sha in sorted(seen.items()):
        # KNOWN LIMITATION (tier-wide): a failed read drops the file from the target, so the
        # recompute REMOVES its prior nodes -- no keep-last-good like the tree-sitter ingestors.
        blob = read_blob_or_skip(source, blob_sha, path, log=logger, what="manifest",
                                 note="its nodes are removed this sync")
        if blob is None:
            continue
        # Cheap byte pre-check: a k8s manifest has both `apiVersion` and `kind`. Skips the YAML parse
        # for the many non-manifest `*.yaml` files in a repo (CI configs, OpenAPI specs, ...).
        if b"apiVersion" not in blob or b"kind" not in blob:
            continue
        parsed = parse_source(blob)
        if parsed.workloads or parsed.ingresses or parsed.services:  # a real manifest (services feed resolution)
            files.append((path, parsed))

    # Don't stamp a phantom `k8s://<project>` on a repo that has no manifests at all. Still proceed when
    # a prior k8s subgraph exists, so removing the last manifest cleans it (recompute-to-empty) --
    # its Project node, not its stamp: a sync that died mid-apply leaves the node without one.
    if not files and prior_sha is None and not writer.node_exists("Project", proj_id):
        return SyncStats(commit_sha=target_sha, elapsed_seconds=time.monotonic() - started)

    project_node = GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref},
    )

    def make_target():
        # Project node LAST, so commit_sha isn't stamped on a partial graph (see compose git_sync).
        # The last manifest went: no Project either, as in a first ingest (stream_apply deletes it last).
        return itertools.chain(build_graph(files, proj_id), [project_node] if files else [])

    stats, _r, _p = stream_apply(writer, proj_id, OWNED_LABELS, make_target)
    elapsed = time.monotonic() - started
    logger.info("k8s: %d manifest(s), +%dn/%de in %.2fs", len(files), stats.nodes_added, stats.edges_added, elapsed)
    return SyncStats(
        nodes_added=stats.nodes_added, nodes_updated=stats.nodes_updated, nodes_removed=stats.nodes_removed,
        edges_added=stats.edges_added, edges_updated=stats.edges_updated, edges_removed=stats.edges_removed,
        commit_sha=target_sha, elapsed_seconds=elapsed, files_parsed=len(files),
    )


def _git_language_sync(
    writer, source, target_sha: str, *, repo_uri: str, project_name: str,
    solution_name: str | None, ref: str | None, cache_root=None,
) -> LanguageIngestResult:
    s = sync_at(writer, source, target_sha, project_name=project_name, repo_uri=repo_uri, ref=ref)
    return LanguageIngestResult(
        nodes_added=s.nodes_added, nodes_updated=s.nodes_updated, nodes_removed=s.nodes_removed,
        edges_added=s.edges_added, edges_updated=s.edges_updated, edges_removed=s.edges_removed,
        files_parsed=s.files_parsed, files_cached=s.files_cached,
        commit_sha=s.commit_sha, elapsed_seconds=s.elapsed_seconds,
    )
