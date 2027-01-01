"""The multi-language ingestion endpoint -- source-agnostic.

Two entry points share one core (`_ingest_from_source`): `ingest_repository` for a
git repo (a path or URI git understands) and `ingest_directory` for a plain local
directory (no git). Both prepare a "source" and a `target_sha`, then ask every
registered file-based language (see core/registry.py's GitLanguage /
discover_git_languages) whether it has files there and, if so, ingest them into the
graph. One source, however many languages -- the caller doesn't name a language, and
adding support for a new one never touches this module.

Nothing below is git-specific: the shared core consumes the source through only
list_files / read_blob / working_tree, which both GitRepoCache (git_source.py) and
LocalDirectorySource (local_source.py) implement. fetch/resolve-a-ref (git) and
hash-the-tree (local) happen in the respective entry point before the core runs.

Well-logged by design: every milestone (source prepared, per-language begin and end,
overall finish) goes to the `auryn.ingest` logger at INFO. That reaches whoever
launched the process (the MCP server logs to stderr, safely separate from its stdout
JSON-RPC stream); the *calling* agent, which over MCP only ever sees a tool's return
value, gets the same information as the structured RepoIngestReport.

A language that raises mid-ingestion is logged and recorded on its own
LanguageReport with an `error`, and the remaining languages still run -- one bad
subgraph never aborts the whole source.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from auryn.core import parser_version
from auryn.core.app_config import effective_disabled_hooks
from auryn.core.cpp_headers import cpp_header_paths
from auryn.core.git_source import GitRepoCache, repos_cache_dir
from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource, SnapshotChangedError, WorkingTreeSource
from auryn.core.registry import (
    GitLanguage,
    GraphEnrichment,
    LanguageIngestResult,
    discover_git_languages,
    discover_graph_enrichments,
    select_enrichments,
)

logger = logging.getLogger("auryn.ingest")

# Either backing source the pipeline can run over: a git repo (GitRepoCache) or a
# plain local directory (LocalDirectorySource). Both expose the same small surface --
# list_files / read_blob / working_tree -- that every language ingestor and enrichment
# consumes, so the shared core below is duck-typed over the two.
Source = GitRepoCache | LocalDirectorySource

# How the *deep* phase of a two-phase (dynamic) language runs, once the fast phase has made the
# graph queryable. A language declares it's two-phase by registering a GitLanguage with a `deep_sync`
# (see core/registry.py): Python (ast->Jedi), C# (tree-sitter->Roslyn), Rust (tree-sitter->SCIP).
#   "async"      -- DEFAULT. Return as soon as the fast graph is written and deepen it in a DETACHED
#                   daemon (core/deepen) that survives this process exiting -- so the graph is
#                   queryable at fast-pass speed and deepens in the background even from a one-shot
#                   CLI. Falls back to "inline" when there's no re-ingestable local dir (remote-URI
#                   ingest) or the backend is an in-process embedded DB a daemon can't reach.
#   "inline"     -- run the deep upgrade synchronously before returning (the graph is fully deep when
#                   the call completes; for CI/batch that must not query until resolution is done).
#   "background" -- deepen in a daemon THREAD on a sibling writer -- long-lived processes only (a
#                   one-shot CLI would kill the thread; prefer "async").
#   "off"        -- fast phase only; leave the graph shallow.
DEEP_MODES = ("inline", "background", "async", "off")

# Background deep passes started by this process (daemon threads). join_deep_phase() awaits
# them -- optional for a server, used by tests and any caller that must not exit early. Each thread
# carries its own `.deep_outcome` {"lang","error"} so a caller can tell which of ITS passes failed
# (deep_failures()) without a shared mutable list that a concurrent ingest or the embed-waiter could
# consume -- see _spawn_deep / #857.
_deep_threads: list[threading.Thread] = []
# Guards _deep_threads so a spawn's publish+start is atomic with join_deep_phase()'s snapshot+prune
# -- otherwise a concurrent join could prune a just-appended, not-yet-started thread (is_alive() is
# False) or try to join an unstarted one (RuntimeError), losing track of a running deep writer (#857).
_deep_lock = threading.Lock()

# Thread-local collector for deep_failure_scope(): while a scope is active on THIS thread, every deep
# thread _spawn_deep starts (synchronously, on this thread) is appended here, so the scope joins and
# reads exactly its own ingest's passes -- race-free across concurrent ingests, and immune to the
# embed-waiter pruning the shared _deep_threads list (#857).
_tls = threading.local()


def _build_filter(include_dirs, exclude_dirs, include_suffixes, exclude_suffixes):
    """Assemble the optional allow/deny SourceFilter and log it when non-empty."""
    from auryn.core.source_filter import SourceFilter

    f = SourceFilter.build(
        include_dirs=include_dirs, exclude_dirs=exclude_dirs,
        include_suffixes=include_suffixes, exclude_suffixes=exclude_suffixes,
    )
    if not f.is_empty():
        logger.info("Source filter: %s", f.describe())
    return f

# Extensions belonging to a language we can't yet ingest *from files*, reported (not
# ingested) so a repo ingestion is honest about what it left untouched rather than
# looking like it covered the whole repo. Only reported for extensions no registered
# language already claims. Not exhaustive -- just high-signal ones. Vendored trees
# are skipped so a node_modules doesn't drown the signal.
# (.ts/.tsx/.js/.jsx, .java, .go, .rs, .php and .jl are now claimed by their languages, so
# they're dropped here -- _scan_unsupported skips any extension a registered language claims,
# but keeping the catalog in step with what's actually supported keeps it honest.)
_KNOWN_UNSUPPORTED: dict[str, str] = {
    ".razor": "blazor",
    ".rb": "ruby",
}

_UNSUPPORTED_SCAN_EXCLUDES = {"node_modules", "bin", "obj", "dist", "build", "packages", "vendor"}


@dataclass(frozen=True)
class LanguageReport:
    """One language's outcome within a repo ingestion. `result` is the fast (or, for a
    single-phase language, the only) pass; it is None exactly when `error` is set (the fast
    pass raised). `files_detected` is filled either way.

    For a two-phase language, `deep_status` records what happened to the deep upgrade
    ("inline" done now, "background" running in a daemon thread, "off"/"skipped", or "error")
    and `deep_result` carries its delta when it ran synchronously (None for background/off)."""

    language: str
    files_detected: int
    result: LanguageIngestResult | None
    error: str | None = None
    deep_result: LanguageIngestResult | None = None
    deep_status: str | None = None
    deep_error: str | None = None  # why an inline deep pass failed (deep_status "error")

    def to_dict(self) -> dict:
        out: dict[str, object] = {"language": self.language, "files_detected": self.files_detected}
        if self.error is not None:
            out["error"] = self.error
        if self.result is not None:
            out.update(
                nodes_added=self.result.nodes_added,
                nodes_updated=self.result.nodes_updated,
                nodes_removed=self.result.nodes_removed,
                edges_added=self.result.edges_added,
                edges_updated=self.result.edges_updated,
                edges_removed=self.result.edges_removed,
                files_parsed=self.result.files_parsed,
                files_cached=self.result.files_cached,
                elapsed_seconds=round(self.result.elapsed_seconds, 3),
            )
            if self.result.broken_files:  # files that failed to parse or read (see LanguageIngestResult)
                out["broken_files"] = self.result.broken_files
        if self.deep_status is not None:
            out["deep_status"] = self.deep_status
            if self.deep_error is not None:
                out["deep_error"] = self.deep_error
            if self.deep_result is not None:
                out["deep"] = {
                    "nodes_updated": self.deep_result.nodes_updated,
                    "nodes_added": self.deep_result.nodes_added,
                    "edges_added": self.deep_result.edges_added,
                    "edges_updated": self.deep_result.edges_updated,
                    "elapsed_seconds": round(self.deep_result.elapsed_seconds, 3),
                }
        return out


@dataclass(frozen=True)
class RepoIngestReport:
    repo_uri: str
    project_name: str
    solution_name: str | None
    commit_sha: str
    ref: str | None
    languages: list[LanguageReport]
    unsupported_detected: list[dict]
    elapsed_seconds: float
    enrichments: dict = field(default_factory=dict)
    auto_installed: list[str] = field(default_factory=list)  # auryn-<lang> packages pulled on demand this run

    def _totals(self) -> dict[str, int]:
        keys = (
            "nodes_added",
            "nodes_updated",
            "nodes_removed",
            "edges_added",
            "edges_updated",
            "edges_removed",
        )
        totals = {k: 0 for k in keys}
        for report in self.languages:
            if report.result is None:
                continue
            for k in keys:
                totals[k] += getattr(report.result, k)
        return totals

    def to_dict(self) -> dict:
        return {
            "repo_uri": self.repo_uri,
            "project_name": self.project_name,
            "solution_name": self.solution_name,
            "commit_sha": self.commit_sha,
            "ref": self.ref,
            "languages_ingested": [r.language for r in self.languages if r.result is not None],
            "languages": [r.to_dict() for r in self.languages],
            "unsupported_detected": self.unsupported_detected,
            "auto_installed": self.auto_installed,
            "enrichments": self.enrichments,
            "totals": self._totals(),
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "note": (
                "Project ids are derived from the repo/name; if you ingest several "
                "repos into one graph, ensure no project name is a literal string "
                "prefix of another (e.g. 'App.WEB' vs 'App.Api' is fine; a bare "
                "'App' alongside 'App.WEB' is not) -- see the graph_client prefix "
                "caveat."
            ),
        }


def ingest_repository(
    writer: GraphWriter,
    repo_uri: str,
    *,
    ref: str | None = None,
    project_name: str | None = None,
    solution_name: str | None = None,
    cache_root: Path | None = None,
    auto_install: bool | None = None,
    deep: str = "async",
    embed: str | None = None,
    defer_embed: bool = False,
    include_dirs: tuple[str, ...] = (),
    exclude_dirs: tuple[str, ...] = (),
    include_suffixes: tuple[str, ...] = (),
    exclude_suffixes: tuple[str, ...] = (),
    enrichment_only: tuple[str, ...] = (),
    enrichment_skip: tuple[str, ...] = (),
) -> RepoIngestReport:
    """Ingest every supported language found in the git repo at `repo_uri` (a path
    or any URI git understands) into `writer`'s graph, moving each language's
    subgraph to `ref` (default: the repo's default branch). `project_name` defaults
    to the repo's own name. `deep` controls two-phase languages' deep upgrade
    ("inline"|"background"|"off"; see DEEP_MODES). `embed` overrides how the post-ingest
    embedding pass runs ("inline"|"background"|"off"; None -> resolve from env/config, default
    background -- see embeddings.embedder.embed_mode); callers on an ad-hoc connection a separate
    process couldn't reach (serverless/quickstart, explicit --host) must pass "inline".
    `defer_embed=True` leaves the vector pass to the caller's `embed_after_ingest`, as in ingest_directory. The
    include_/exclude_ dir and suffix lists are an optional allow/deny filter (see
    core/source_filter.SourceFilter). See the module docstring for logging/error behavior."""
    started = time.monotonic()
    project_name = project_name or _derive_project_name(repo_uri)
    logger.info("Ingesting repository %s (ref=%s) as project %r", repo_uri, ref or "<default>", project_name)

    file_filter = _build_filter(include_dirs, exclude_dirs, include_suffixes, exclude_suffixes)
    repo = GitRepoCache(repo_uri, repos_cache_dir(cache_root), file_filter=file_filter)
    repo.fetch()
    target_sha = repo.resolve_ref(ref)
    logger.info("Resolved ref %s to commit %s", ref or "<default branch>", target_sha)

    return _ingest_from_source(
        writer,
        repo,
        target_sha,
        source_uri=repo_uri,
        project_name=project_name,
        solution_name=solution_name,
        ref=ref,
        cache_root=cache_root,
        started=started,
        auto_install=auto_install,
        deep=deep,
        # A git repo is pinned to `ref` (a bare-clone cache, not the working tree); the daemon's
        # working-tree replay would index HEAD + uncommitted changes instead, so never async here.
        async_eligible=False,
        embed=embed,
        defer_embed=defer_embed,
        enrichment_only=enrichment_only,
        enrichment_skip=enrichment_skip,
    )


def ingest_directory(
    writer: GraphWriter,
    path: str,
    *,
    project_name: str | None = None,
    solution_name: str | None = None,
    cache_root: Path | None = None,
    auto_install: bool | None = None,
    deep: str = "async",
    embed: str | None = None,
    defer_embed: bool = False,
    include_dirs: tuple[str, ...] = (),
    exclude_dirs: tuple[str, ...] = (),
    include_suffixes: tuple[str, ...] = (),
    exclude_suffixes: tuple[str, ...] = (),
    enrichment_only: tuple[str, ...] = (),
    enrichment_skip: tuple[str, ...] = (),
) -> RepoIngestReport:
    """Ingest every supported language found under the local directory `path`
    (recursively, all nested subfolders) into `writer`'s graph -- no git required.
    `project_name` defaults to the directory's own name. The include_/exclude_ dir and
    suffix lists are an optional allow/deny filter (see core/source_filter.SourceFilter).

    The same delta machinery as `ingest_repository` applies: content is keyed by a
    hash of each file's bytes and the whole tree by a hash over all files (standing in
    for a commit sha), so re-ingesting an unchanged directory is a no-op and a changed
    file produces a precise delta. Raises ValueError if `path` is missing or not a
    directory. See the module docstring for logging/error behavior.

    `defer_embed=True` leaves out ONLY the post-ingest vector pass (the cheap lexical index is still
    built) so a caller holding the per-repo `sync_lock` can run it after releasing the lock via
    `embed_after_ingest` -- see there. `embed` itself is unchanged, so everything else that reads it
    (the git-info detach decision, the embed mode carried into a queued deepen request) still sees
    the caller's real mode."""
    started = time.monotonic()
    root = Path(path).expanduser()
    if not root.exists():
        raise ValueError(f"path does not exist: {path!r}")
    if not root.is_dir():
        raise ValueError(f"not a directory: {path!r}")
    root = root.resolve()
    source_uri = str(root)
    project_name = project_name or root.name or "repo"
    logger.info("Ingesting local directory %s as project %r", source_uri, project_name)

    file_filter = _build_filter(include_dirs, exclude_dirs, include_suffixes, exclude_suffixes)
    # A git working tree gets the WorkingTreeSource (git-driven change detection -> incremental
    # resync for the file-save / project-save trigger); a plain directory falls back to the
    # content-hash LocalDirectorySource (full resync). Both expose the same source surface.
    if WorkingTreeSource.is_git_worktree(root):
        source: Source = WorkingTreeSource(root, file_filter=file_filter)
        logger.info("Local directory %s is a git working tree -- incremental resync enabled", source_uri)
    else:
        source = LocalDirectorySource(root, file_filter=file_filter)
    target_sha = source.tree_sha()
    logger.info("Hashed local directory tree to %s", target_sha)

    return _ingest_from_source(
        writer,
        source,
        target_sha,
        source_uri=source_uri,
        project_name=project_name,
        solution_name=solution_name,
        ref=None,
        cache_root=cache_root,
        started=started,
        auto_install=auto_install,
        deep=deep,
        # async's daemon replays `ingest_directory(local_dir, deep="inline")` with DEFAULT filters and
        # no solution wrapper -- so it faithfully reproduces this ingest only when those are default.
        async_eligible=file_filter.is_empty() and not solution_name,
        embed=embed,
        defer_embed=defer_embed,
        enrichment_only=enrichment_only,
        enrichment_skip=enrichment_skip,
    )


def _source_local_dir(source: Source, source_uri: str) -> str | None:
    """Best-effort local working directory of a source, for matching a RepoRegistration
    (per-repo hook disables). A local directory / git working tree resolves to its root; a
    remote-URI git ingest (no local checkout) returns None, so only install-wide disables apply."""
    root = getattr(source, "_root", None)
    if root is not None:
        return str(Path(root).resolve())
    p = Path(source_uri).expanduser()
    return str(p.resolve()) if p.is_dir() else None


def run_post_hooks(
    writer: GraphWriter,
    source: Source,
    target_sha: str,
    *,
    disabled: Iterable[str] = (),
    only: Iterable[str] = (),
    skip: Iterable[str] = (),
    skip_pure: bool = False,
    hooks: dict[str, GraphEnrichment] | None = None,
) -> dict[str, object]:
    """Run the enabled post hooks (graph enrichments) over the finished graph, returning
    {name: report}. Shared by the full-ingest tail and the incremental resync join so
    enable/disable + ordering behave identically on both. `run(writer, repo, target_sha)` is
    called per hook, each isolated in try/except -- one failing never aborts the rest.
    `disabled` (config) and `skip` (per-run) both suppress; `only` (per-run) overrides both.
    `skip_pure` (a verified no-op resync) leaves out the hooks declared `pure`: nothing they read
    changed since they last ran -- until a non-pure hook has run, which may have changed what the
    pure hooks after it read, so from there on every hook runs."""
    reports: dict[str, object] = {}
    if hooks is None:
        hooks = discover_graph_enrichments()
    for enrichment in select_enrichments(hooks, disabled=disabled, only=only, skip=skip):
        if skip_pure and enrichment.pure:
            continue
        if not enrichment.pure:
            skip_pure = False
        try:
            report = enrichment.run(writer, source, target_sha)
        except SnapshotChangedError as e:  # a file was saved mid-run: the next sync retries it
            logger.warning("Enrichment %s aborted: %s (the next sync retries it)", enrichment.name, e)
            reports[enrichment.name] = {"error": f"{type(e).__name__}: {e}"}
            continue
        except Exception as e:  # one hook failing must not abort ingestion/resync
            logger.exception("Enrichment %s failed", enrichment.name)
            reports[enrichment.name] = {"error": f"{type(e).__name__}: {e}"}
            continue
        if report is not None:
            reports[enrichment.name] = report
            logger.info("Enrichment %s: %s", enrichment.name, report)
    return reports


def _ingest_from_source(
    writer: GraphWriter,
    source: Source,
    target_sha: str,
    *,
    source_uri: str,
    project_name: str,
    solution_name: str | None,
    ref: str | None,
    cache_root: Path | None,
    started: float,
    auto_install: bool | None = None,
    deep: str = "async",
    async_eligible: bool = True,
    embed: str | None = None,
    defer_embed: bool = False,
    enrichment_only: tuple[str, ...] = (),
    enrichment_skip: tuple[str, ...] = (),
) -> RepoIngestReport:
    """Ingest, keeping the per-test coverage the graph holds (see core/coverage_graph.py): a resync
    rebuilds a changed file's nodes, which drops the COVERS edges into and out of them; they are put
    back on the rebuilt nodes, by id, once the ingest is done."""
    from auryn.core import coverage_graph, schema_migration

    # One read of the project's :Project nodes serves both: the schema it was built under, and the
    # commit(s) it is at (which files this sync changes).
    projects = _project_rows(writer, project_name)
    current = schema_migration.check_graph(writer, project_name, rows=projects)
    # A language another parser made is re-parsed whatever the commit (core/parser_version.py): its
    # nodes may be rebuilt under other ids, so the coverage of every file is kept, not just the diff's.
    reparsed = _forget_stale_parsers(writer, projects, project_name, solution_name, deep_runs=deep != "off")
    coverage = coverage_graph.snapshot_coverage(
        writer, None if reparsed else _changed_paths(source, target_sha, projects))
    try:
        report = _ingest_from_source_inner(
            writer, source, target_sha, source_uri=source_uri, project_name=project_name,
            solution_name=solution_name, ref=ref, cache_root=cache_root, started=started,
            auto_install=auto_install, deep=deep, async_eligible=async_eligible, embed=embed,
            defer_embed=defer_embed, enrichment_only=enrichment_only, enrichment_skip=enrichment_skip,
            projects=projects, reparsed=frozenset(reparsed))
    finally:
        coverage_graph.restore_coverage(writer, coverage)
    # The graph records the schema it was built under -- only when it was current before and every
    # language came through, so a stale or half-built graph is never marked current.
    if current and not any(lr.error for lr in report.languages):
        schema_migration.stamp_graph(writer, project_name)
    return report


def _project_rows(writer, project_name: str) -> list | None:
    """(id, _schema_version, commit_sha, repo_uri, depth, _parse_version, _deep_parse_version) of each of
    the project's :Project nodes; None when the graph can't be read (a first ingest has no graph yet)."""
    try:
        return writer.ro_query("MATCH (p:Project) WHERE p.name = $n "
                               "RETURN p.id, p._schema_version, p.commit_sha, p.repo_uri, p.depth, "
                               f"p.{parser_version.PARSE_VERSION}, p.{parser_version.DEEP_PARSE_VERSION}",
                               {"n": project_name}).result_set
    except Exception:  # noqa: BLE001 -- no graph yet, or unreadable: nothing to judge
        return None


def _changed_paths(source, target_sha: str, projects: list | None) -> set[str] | None:
    """The files that differ between the commit(s) the project's graph is at (`projects`, from
    _project_rows) and `target_sha` (both sides of a rename), or None when that can't be told: a
    first ingest, a working tree, a commit no longer there. None means "every file" to the coverage
    snapshot; an empty set (the graph is already at `target_sha`) means nothing to snapshot."""
    if not hasattr(source, "diff_changed_files") or not projects:
        return None
    shas = {sha for _, _, sha, *_ in projects}
    if None in shas:
        return None
    paths: set[str] = set()
    for sha in shas - {target_sha}:
        try:
            d = source.diff_changed_files(sha, target_sha, "")
        except Exception:  # noqa: BLE001 -- the old commit is gone (a force-push, a shallow clone)
            return None
        paths.update(d["modified"], d["added"], d["deleted"], *d["renamed"])
    return paths


def _forget_stale_parsers(writer, projects: list | None, project_name: str, solution_name: str | None,
                          deep_runs: bool = True) -> list[str]:
    """Forget the commit of each language's Project that another parser made (parser_version.stale),
    so its sync re-parses every file of it. Returns those Project ids."""
    if not projects:
        return []
    rows = {str(pid): tuple(rest) for pid, _, _, _, *rest in projects}
    ids = [pid for lang in discover_git_languages().values()
           if parser_version.stale(lang, rows.get(pid := _project_id(lang.language, project_name, solution_name)),
                                   deep_runs)]
    if ids:
        logger.info("Parser changed since the last sync -- re-parsing every file of %s", ", ".join(ids))
        parser_version.forget_commits(writer, ids)
    return ids


def _phase_parser(lang: GitLanguage, phase: str) -> str | None:
    """The parser a phase is about to run with, read before it runs: an upgrade landing while it runs
    must not be stamped on what the older parser made."""
    current = getattr(lang, "deep_parser_version" if phase.startswith("deep") else "parser_version", None)
    try:
        return current() if current is not None else None
    except Exception:  # only bookkeeping: an unstamped graph is re-parsed by the next sync, never wrong
        logger.warning("Could not read the %s parser of %s", phase, lang.language, exc_info=True)
        return None


def _stamp_parser(writer, phase: str, result, project_id: str, reparsed: bool, version: str | None) -> None:
    """After a phase that wrote the language's subgraph, or re-parsed it for a parser change (which a
    parse cache can make look like a no-op), record the parser that made it. A no-op sync with an
    unchanged parser writes nothing."""
    if version is None:
        return
    deep = phase.startswith("deep")
    prop = parser_version.DEEP_PARSE_VERSION if deep else parser_version.PARSE_VERSION
    if _no_delta(result) and not reparsed:
        # a deep pass that changed nothing may still have made the graph deep (cached parses): one read
        if not deep or writer.get_property("Project", {"id": project_id}, prop) == version:
            return
    parser_version.stamp(writer, project_id, prop, version)


def _ingest_from_source_inner(
    writer: GraphWriter,
    source: Source,
    target_sha: str,
    *,
    source_uri: str,
    project_name: str,
    solution_name: str | None,
    ref: str | None,
    cache_root: Path | None,
    started: float,
    auto_install: bool | None = None,
    deep: str = "async",
    async_eligible: bool = True,
    embed: str | None = None,
    defer_embed: bool = False,
    enrichment_only: tuple[str, ...] = (),
    enrichment_skip: tuple[str, ...] = (),
    projects: list | None = None,
    reparsed: frozenset[str] = frozenset(),
) -> RepoIngestReport:
    """The source-agnostic core shared by ingest_repository (git) and
    ingest_directory (local): dispatch every registered file-based language against an
    already-prepared `source`/`target_sha`, run the enrichment passes over the
    finished graph, and assemble the report. `source` is duck-typed -- it only needs
    the list_files/read_blob/working_tree surface both GitRepoCache and
    LocalDirectorySource provide. `projects` are the graph's :Project rows for this project
    (_project_rows), read before anything was written.

    When `auto_install` is on (opt-in; see core/plugins.py), a file type present in the
    source that no installed plugin claims but the catalog knows triggers a PyPI install of
    the providing `auryn-<lang>` package, after which the languages are re-discovered."""
    languages = discover_git_languages()
    languages, auto_installed = _autoinstall_missing(source, target_sha, languages, auto_install)
    logger.info("Registered file-based languages: %s", ", ".join(sorted(languages)) or "<none>")

    if deep not in DEEP_MODES:
        raise ValueError(f"deep must be one of {DEEP_MODES}, got {deep!r}")

    # `.h` is statically the C ingestor's, but a `.h` with C++ content belongs to C++ (see
    # core.cpp_headers: the C grammar would mangle a class-in-header). Reassign the count so a
    # header-only C++ project (only `.h`, no `.cc`) is still detected as C++, and a pure-C project
    # doesn't spin up the C++ engine for nothing. Computed whenever the C++ ingestor is registered --
    # `auryn-cpp` can be installed without `auryn-c`, and a header-only C++ project must still be found.
    cpp_header_n = 0
    header_error: str | None = None  # a header changed since the walk: C and C++ abort this run
    if "cpp" in languages or "c" in languages:
        # Compute the C++-content `.h` count whenever EITHER engine is present -- the C ingestor disowns
        # these `.h` in its walk regardless of whether C++ is installed, so its detection count must
        # exclude them either way (otherwise C reports ingesting headers whose classes it actually skips).
        header_excludes = languages["c"].excluded_dir_names if "c" in languages else languages["cpp"].excluded_dir_names
        try:
            cpp_header_n = len(cpp_header_paths(source, target_sha, set(header_excludes)))
        except SnapshotChangedError as e:
            # A header saved since the walk: which language owns it is unknown, so neither C nor C++
            # syncs (nor runs a fileless cleanup) this run -- both report the error, nothing is stamped.
            logger.warning("C/C++ ingestion aborted: %s (the next sync retries it)", e)
            header_error = f"{type(e).__name__}: {e}"
    if cpp_header_n and "cpp" not in languages:
        # C++-content headers exist but the C++ engine isn't installed: the C ingestor skips them (the C
        # grammar would mangle the class), so warn rather than silently drop their classes/namespaces.
        logger.warning("%d C++-content .h header(s) found but the C++ ingestor (auryn-cpp) is not installed "
                       "-- their classes/namespaces are skipped; install auryn-cpp to ingest them", cpp_header_n)

    # Detect present languages once (a cheap suffix scan; engines are still unimported).
    present: list[tuple[GitLanguage, int]] = []
    # The Projects an earlier repo sync left. One without a `repo_uri` was written from something other
    # than a repo's files (`auryn run plsql`), so finding none of its files here means nothing.
    synced = {str(pid) for pid, _, _, repo_uri, *_ in projects or () if repo_uri}
    cleaned: dict[str, str] = {}  # {language: Project id} synced only to clean up a now-fileless subgraph
    claimed_suffixes: set[str] = set()
    for lang in languages.values():
        claimed_suffixes.update(s.lower() for s in lang.file_suffixes)
        files_detected = _detect(source, target_sha, lang)
        if lang.language == "c":
            files_detected -= cpp_header_n      # these `.h` are C++; the C ingestor skips them
        elif lang.language == "cpp":
            files_detected += cpp_header_n      # ...and the C++ ingestor claims them
        if header_error and lang.language in ("c", "cpp"):
            present.append((lang, max(files_detected, 0)))
            continue
        if files_detected <= 0:
            # No file of this language now, but an earlier sync of THIS project left its subgraph: the last
            # file was removed or renamed (or, for a `.h`, went from C to C++). Skipping would keep that
            # subgraph for good (incremental != full), so its sync still runs, recomputes to empty and
            # deletes it. A language the project never had is skipped without importing its engine. Decided
            # from the Project rows already read, not by scanning the graph for the scheme, which would
            # also let another repo's nodes trigger this one's cleanup (#928).
            pid = _project_id(lang.language, project_name, solution_name)
            if pid not in synced:
                logger.info("No %s files in this source -- skipping", lang.language)
                continue
            logger.info("No %s files left in this source -- removing its nodes", lang.language)
            cleaned[lang.language] = pid
        else:
            logger.info("Detected %d %s file(s) -- ingesting", files_detected, lang.language)
        present.append((lang, files_detected))

    # PHASE 1 (fast): every present language's primary `sync`. For a two-phase language this
    # is the quick, shallow pass (Python's stdlib-ast engine); for a single-phase language
    # it's the whole extraction. This is what the graph is queryable at the moment it's done.
    fast: dict[str, tuple[LanguageIngestResult | None, str | None]] = {}
    ctx = (source_uri, project_name, solution_name, ref, cache_root)
    for lang, _ in present:
        if header_error and lang.language in ("c", "cpp"):
            fast[lang.language] = (None, header_error)
            continue
        fast[lang.language] = _run_phase(writer, source, target_sha, lang, lang.sync, "fast", *ctx,
                                         reparsed=reparsed)

    # Record whether `commit_sha` holds a real git commit id or a directory content hash so
    # 64-character SHA-256 commit ids can be distinguished from SHA-256 tree hashes.
    commit_kind = "commit" if isinstance(source, GitRepoCache) else "tree"
    synced_pids = [
        _project_id(lang.language, project_name, solution_name)
        for lang, _ in present
        if lang.language not in cleaned and fast[lang.language][1] is None
    ]
    from auryn.core.parser_version import record_commit_kind

    record_commit_kind(writer, synced_pids, target_sha, commit_kind)

    # PHASE 2 (deep): upgrade two-phase languages whose fast pass succeeded, per `deep`. A language with no
    # files left has nothing to analyze.
    to_deepen = [lang for lang, _ in present if lang.is_two_phase() and fast[lang.language][1] is None
                 and lang.language not in cleaned]
    deep_errors: dict[str, str] = {}
    deep_results, deep_status = _run_deep_phase(writer, source, target_sha, to_deepen, deep, *ctx,
                                                async_eligible=async_eligible, embed=embed,
                                                deep_errors=deep_errors, reparsed=reparsed)

    removed_projects: list[str] = []
    for language, pid in cleaned.items():
        if fast[language][1] is not None:
            continue
        try:
            if _remove_project(writer, pid):
                removed_projects.append(pid)
        except Exception as e:  # like a failed phase: reported for this language, retried by the next resync
            logger.exception("removing the %s project %s failed", language, pid)
            fast[language] = (None, f"{type(e).__name__}: {e}")

    reports: list[LanguageReport] = []
    for lang, files_detected in present:
        fast_result, fast_error = fast[lang.language]
        reports.append(
            LanguageReport(
                language=lang.language,
                files_detected=files_detected,
                result=fast_result,
                error=fast_error,
                deep_result=deep_results.get(lang.language),
                deep_status=deep_status.get(lang.language),
                deep_error=deep_errors.get(lang.language),
            )
        )

    unsupported = _scan_unsupported(source, target_sha, claimed_suffixes)
    if unsupported:
        logger.info(
            "Detected files for unsupported languages (not ingested): %s",
            ", ".join(f"{u['language']} ({u['files']})" for u in unsupported),
        )

    # Enrichment passes ("post hooks") run after all languages -- they read the finished graph
    # and synthesize derived edges (e.g. the ORM model<->table or HTTP call<->endpoint seam). The same
    # pass runs on the incremental resync join (run_post_hooks), so enable/disable + ordering
    # behave identically on both paths. Install-wide + per-repo disables come from config;
    # enrichment_only/_skip are per-run overrides passed by the CLI/MCP caller.
    #
    # A no-op resync (nothing parsed, nothing changed, no cleanup) whose hook inputs also match the
    # last successful run's stamp skips the PURE hooks and the lexical backfill: each recomputes its
    # layer over the whole graph, so a no-op used to cost about as much database work as a cold
    # ingest (#928). Non-pure hooks (local drop-ins, plugins that don't declare `pure`) always run.
    disabled = effective_disabled_hooks(_source_local_dir(source, source_uri))
    # Every language synced, and no deep pass failed or is still changing the graph in this process
    # (a "background" thread runs after the hooks; the async daemon re-runs the hooks itself).
    code_ok = (all(err is None and res is not None for res, err in fast.values())
               and not {"error", "background"} & set(deep_status.values()))
    code_unchanged = (code_ok and not removed_projects and all(_no_delta(res) for res, _ in fast.values())
                      and all(_no_delta(r) for r in deep_results.values()))
    hooks = discover_graph_enrichments()  # once: each discovery rescans the installed entry points
    stamp = _HookStamp(writer, target_sha, project_name, disabled, enrichment_only, enrichment_skip,
                       getattr(source, "_filter", None), hooks)
    # A deep pass queued to the daemon ("async") hasn't changed the graph yet: this run may still
    # skip on a matching stamp, but it doesn't record one -- the daemon's replay, which runs the hooks
    # after the deep pass, does.
    deep_settled = "async" not in deep_status.values()
    noop = (code_unchanged and not enrichment_only and not _force_hooks() and stamp.matches())
    if noop:
        logger.info("No-op resync: code and hook inputs unchanged -- skipping pure post hooks")
    else:
        stamp.clear()  # a run that fails part-way must not leave the last success's stamp to match
    enrichments = run_post_hooks(
        writer, source, target_sha,
        disabled=disabled,
        only=enrichment_only,
        skip=enrichment_skip,
        skip_pure=noop,
        hooks=hooks,
    )

    # Provenance is opt-in and kept in its own labels/IDs so the code delta engine never
    # owns or removes it. Run the potentially large history/API pass off the ingest path, just
    # like deep analysis: callers can query the code graph immediately while provenance fills in.
    from auryn.core.app_config import load_config
    if load_config().git_info_enabled:
        if isinstance(source, GitRepoCache):
            git_repo_path = source._path
        elif isinstance(source, WorkingTreeSource):
            git_repo_path = source._root
        else:
            git_repo_path = None
        sib = writer.sibling()
        # Detach to a subprocess only when a config-based reconnect will reach THIS backend: a
        # network FalkorDB (client has select_graph), not an ad-hoc --host (embed forced "inline")
        # or an embedded in-process DB. Otherwise run inline so it still completes.
        detachable = (embed != "inline" and os.name == "posix"
                      and hasattr(getattr(getattr(sib, "_graph", None), "client", None), "select_graph"))
        _spawn_git_info(sib, git_repo_path, source_uri, detachable=detachable)
    else:
        # The setting describes graph contents as well as future collection. This also
        # reconciles a direct config.toml edit on the next ingest.
        try:
            from auryn.core.git_info import purge_git_info
            removed = purge_git_info(writer)
            if removed:
                logger.info("Git information disabled; removed %d provenance nodes", removed)
        except Exception:
            logger.exception("Git information cleanup failed; code ingestion succeeded")

    # Opt-in semantic layer: once every language's graph is settled, build/refresh embeddings so
    # the MCP `search_code` tool works. Off by default; enable with AURYN_EMBED=1 (see
    # embeddings.embedder.embeddings_enabled). By default the heavy compute is handed to the
    # detached embed daemon ("background"), so this returns -- and the graph is queryable -- the
    # moment it's built, rather than blocking on every vector.
    # A non-pure hook that ran may have changed nodes, so the lexical backfill then runs too.
    impure_ran = any(not e.pure for e in select_enrichments(
        hooks, disabled=disabled, only=enrichment_only, skip=enrichment_skip))
    # `defer_embed`: the caller runs the vector pass itself once it drops the sync lock
    # (embed_after_ingest) -- so only the lexical half runs here.
    lexical_ok = _maybe_embed(writer, deep, "off" if defer_embed else embed, lexical=not noop or impure_ran)
    if (not noop and code_ok and deep_settled and lexical_ok
            and not any(isinstance(r, dict) and "error" in r for r in enrichments.values())):
        stamp.record()  # only a fully successful pass may let the next no-op skip it

    elapsed = time.monotonic() - started
    ingested = sum(1 for r in reports if r.result is not None)
    logger.info("Ingestion of %r complete in %.2fs (%d language(s) ingested)", project_name, elapsed, ingested)
    return RepoIngestReport(
        repo_uri=source_uri,
        project_name=project_name,
        solution_name=solution_name,
        commit_sha=target_sha,
        ref=ref,
        languages=reports,
        unsupported_detected=unsupported,
        elapsed_seconds=elapsed,
        enrichments=enrichments,
        auto_installed=auto_installed,
    )


def _build_lexical_index_safely(writer: GraphWriter) -> bool:
    """Build the model-free lexical (full-text) search index, contained like the vector pass: any
    failure is logged and never fails the ingest (which has already succeeded). See #862. Returns
    whether it was built and is ready."""
    try:
        from auryn.core.embeddings.worker import build_lexical_index

        return bool(build_lexical_index(writer))  # False: the index's readiness couldn't be confirmed
    except Exception:
        logger.debug("Lexical index build skipped (non-fatal)", exc_info=True)
        return False


def embed_after_ingest(writer: GraphWriter, deep: str, embed: str | None = None) -> None:
    """The post-ingest VECTOR pass for an `ingest_directory(..., defer_embed=True)`, to be called
    OUTSIDE the per-repo sync lock. That pass can be slow and runs INLINE on an ad-hoc `--host` (or when
    config says so); under the lock it would block a concurrent/queued resync (a commit hook, the save
    watcher, a deepen replay) for the whole embed -- once deadlocking a follow-up deep pass. Embedding
    only adds vectors to already-settled nodes and is guarded by each node's fingerprint, so it needs no
    write lock (the default background mode already runs it lock-free in the embed daemon). Pass the
    same `deep`/`embed` the ingest got. The lexical index was already built by the ingest itself."""
    _maybe_embed(writer, deep, embed, lexical=False)


def _maybe_embed(writer: GraphWriter, deep: str, embed: str | None = None, *, lexical: bool = True) -> bool:
    """Build/refresh embeddings after ingest when opted in (AURYN_EMBED=1), the way `embed`/config
    says to (see embeddings.embedder.embed_mode):

    - **background** (default): enqueue the graph for the detached embed daemon and return at once,
      so the ingest call -- and the already-built, queryable graph -- isn't held up by the heavy
      vector compute. The daemon reconnects to the configured backend on its own.
    - **inline**: embed synchronously here. Used by callers whose connection a separate process
      couldn't reach (serverless/quickstart, explicit --host), and available as an override.
    - **off**: skip.

    Contained: any failure (e.g. the model can't be fetched offline) is logged and never fails the
    ingest, which has already succeeded. `lexical=False` (a verified no-op resync) skips the lexical
    backfill: no node changed since it last ran. Returns whether the lexical index is in place."""
    from auryn.core.embeddings import embeddings_enabled
    from auryn.core.embeddings.embedder import embed_mode

    enabled = embeddings_enabled()
    mode = embed_mode(embed) if enabled else "off"
    # Build the LEXICAL (full-text) half now, always: it needs no model, so search_code's lexical and
    # hybrid modes work on this graph immediately rather than only once the (optional, often deferred)
    # vector pass runs (#862). Unconditional and idempotent on purpose -- even on the inline path it
    # must run BEFORE embed_graph, because if inline model init or an embedding batch raises, the
    # contained failure below would otherwise leave the graph with no full-text index at all (#878
    # review). When inline embedding then succeeds, embed_graph re-creates the same index (a no-op).
    lexical_ok = _build_lexical_index_safely(writer) if lexical else True

    if not enabled or mode == "off":
        return lexical_ok

    graph_name = getattr(getattr(writer, "_graph", None), "_name", None)
    from auryn.core.embeddings import configured_model, get_embedder
    from auryn.core.embeddings.daemon import daemon_supported

    # Background needs (a) a graph name the daemon can reconnect to and (b) a platform that can run
    # the daemon (POSIX fcntl). Without either, fall back to inline rather than queueing a request
    # nothing will ever drain -- native Windows has no daemon, so a background request would sit
    # forever and semantic search would never come up (cubic review).
    if mode == "background" and graph_name and daemon_supported():
        _embed_in_background(graph_name, deep, configured_model())
        return lexical_ok

    # Inline. A background deep pass is still mutating nodes, so embedding now would race it (and
    # leave stale vectors the worker won't re-scan); defer to a manual `auryn embed` in that case.
    if deep == "background":
        logger.info("Embedding deferred: deep pass still running (run `auryn embed` once it settles)")
        return lexical_ok
    try:
        from auryn.core.embeddings.worker import embed_graph

        stats = embed_graph(writer, get_embedder(configured_model()))
        logger.info("Embeddings: %d embedded, %d scanned (%s)", stats.embedded, stats.scanned, stats.model_id)
    except Exception as exc:
        from auryn.core.embeddings.http import EmbeddingAPIError
        from auryn.core.embeddings.worker import EmbedModelMismatch

        if isinstance(exc, (EmbedModelMismatch, EmbeddingAPIError)):  # the message says it all
            logger.warning("Embedding pass skipped (ingest itself succeeded): %s", exc)
        else:
            logger.exception("Embedding pass failed (ingest itself succeeded; run `auryn embed` to retry)")
    return lexical_ok


def _embed_in_background(graph_name: str, deep: str, model: str | None = None) -> None:
    """Hand `graph_name` to the detached embed daemon. When a background deep pass is still in
    flight, wait for it first (on a daemon thread, so the caller still returns now) so the daemon
    embeds settled nodes rather than racing deep's updates -- which also means an auto-embed finally
    happens for deep=background ingests (previously they embedded nothing until a manual run)."""
    from auryn.core.embeddings.daemon import request_embed

    try:
        if deep == "background":
            def _after_deep() -> None:
                try:
                    join_deep_phase()
                    request_embed(graph_name, model)
                except Exception:
                    logger.exception("Background embed (after deep) failed to enqueue for %r", graph_name)

            threading.Thread(target=_after_deep, name="embed-after-deep", daemon=True).start()
        else:
            request_embed(graph_name, model)
        logger.info("Embedding %r in the background (graph is already queryable)", graph_name)
    except Exception:
        logger.exception("Failed to enqueue background embed for %r (run `auryn embed` to build it)", graph_name)


def _run_phase(
    writer: GraphWriter,
    source: Source,
    target_sha: str,
    lang: GitLanguage,
    sync_callable,
    phase: str,
    source_uri: str,
    project_name: str,
    solution_name: str | None,
    ref: str | None,
    cache_root: Path | None,
    reparsed: frozenset[str] = frozenset(),
) -> tuple[LanguageIngestResult | None, str | None]:
    """Run one ingest phase (`lang.sync` or `lang.deep_sync`) for a language and return
    (result, error). One phase raising is contained -- logged and reported -- so it never
    aborts the other languages or the other phase."""
    version = _phase_parser(lang, phase)
    try:
        result = sync_callable(
            writer,
            source,
            target_sha,
            repo_uri=source_uri,
            project_name=project_name,
            solution_name=solution_name,
            ref=ref,
            cache_root=cache_root,
        )
    except SnapshotChangedError as e:  # a file was saved mid-run (an editor, the save watcher):
        # expected, not a bug -- one line, no traceback; nothing was stamped, so the next sync retries
        logger.warning("%s-phase ingestion of %s aborted: %s (the next sync retries it)", phase, lang.language, e)
        return None, f"{type(e).__name__}: {e}"
    except Exception as e:  # one language/phase failing must not abort the others
        logger.exception("%s-phase ingestion of %s failed", phase, lang.language)
        return None, f"{type(e).__name__}: {e}"
    pid = _project_id(lang.language, project_name, solution_name)
    try:
        _stamp_parser(writer, phase, result, pid, pid in reparsed, version)
    except Exception:  # only bookkeeping: an unstamped graph is re-parsed by the next sync, never wrong
        logger.warning("Could not record the %s parser of %s", phase, pid, exc_info=True)

    logger.info(
        "Finished %s-phase %s: nodes +%d/-%d/~%d, edges +%d/-%d/~%d (%d parsed, %d cached) in %.2fs",
        phase,
        lang.language,
        result.nodes_added,
        result.nodes_removed,
        result.nodes_updated,
        result.edges_added,
        result.edges_removed,
        result.edges_updated,
        result.files_parsed,
        result.files_cached,
        result.elapsed_seconds,
    )
    return result, None


def _daemon_can_reach(writer: GraphWriter) -> bool:
    """Whether a detached deepen daemon could reach this writer's graph. The daemon reconnects to the
    CONFIGURED backend, so it can only reach a graph on a real server -- never an in-process embedded
    (falkordblite) DB (serverless quickstart, tests). The embedded client's `g.client` is raw Redis
    with no `select_graph`, while a server client's has it (see GraphWriter.sibling) -- that tells them
    apart without threading a config flag down. So an embedded ingest deepens inline instead."""
    client = getattr(getattr(writer, "_graph", None), "client", None)
    return client is not None and hasattr(client, "select_graph")


def _run_deep_phase(
    writer: GraphWriter,
    source: Source,
    target_sha: str,
    to_deepen: list[GitLanguage],
    deep: str,
    source_uri: str,
    project_name: str,
    solution_name: str | None,
    ref: str | None,
    cache_root: Path | None,
    async_eligible: bool = True,
    embed: str | None = None,
    deep_errors: dict[str, str] | None = None,
    reparsed: frozenset[str] = frozenset(),
) -> tuple[dict[str, LanguageIngestResult], dict[str, str]]:
    """Second, deeper pass over the two-phase languages whose fast pass succeeded. Returns
    (deep_results, deep_status) keyed by language. See DEEP_MODES for the `deep` values. An inline
    pass's error is put in `deep_errors` (by language) when the caller passes one.

    `async_eligible` is False when the daemon's replay (`ingest_directory(local_dir, deep="inline")`)
    couldn't faithfully reproduce THIS ingest -- a git ref-pinned source (replay would index the
    working tree's HEAD), non-default source filters, or a solution_name (both change the file set /
    node ids). Then async downgrades to inline rather than deepen a different graph."""
    deep_results: dict[str, LanguageIngestResult] = {}
    deep_status: dict[str, str] = {}
    if not to_deepen:
        return deep_results, deep_status

    names = ", ".join(lang.language for lang in to_deepen)
    if deep == "off":
        logger.info("Deep phase skipped (deep=off); graph stays shallow for: %s", names)
        return deep_results, {lang.language: "skipped" for lang in to_deepen}

    # A deep attempt at target_sha starts now (here, in a thread, or in the deepen daemon), so a reason
    # an earlier attempt at this commit recorded is no longer the answer: clear it, or status would say
    # "fast is final" while this pass lands. The one seam every deep mode goes through; the daemon's
    # replay passes here again on its way to inline. Only the languages being deepened: another
    # language of this project (say its fast pass failed this run) keeps a reason that still holds.
    # Only a status hint, so it never blocks the pass.
    deepened = [_project_id(lang.language, project_name, solution_name) for lang in to_deepen]
    try:
        writer.clear_deep_unavailable(deepened, target_sha)
    except Exception:
        logger.warning("Could not clear stale deep-unavailable reasons for %r", project_name, exc_info=True)

    if deep == "background":
        # Upgrade in a daemon thread on a sibling writer (own Graph object, shared pooled
        # client) so the caller gets the fast graph back now. See ingest.DEEP_MODES.
        deep_writer = writer.sibling()
        for lang in to_deepen:
            _spawn_deep(deep_writer, source, target_sha, lang,
                        source_uri, project_name, solution_name, ref, cache_root, reparsed=reparsed)
            deep_status[lang.language] = "background"
        logger.info("Deep phase upgrading in the background for: %s", names)
        return deep_results, deep_status

    if deep == "async":
        # Hand the deep pass to the detached deepen daemon so it SURVIVES this (possibly one-shot CLI)
        # process exiting -- unlike "background"'s in-process thread. The daemon re-runs the ingest with
        # deep="inline" (the fast phase short-circuits), upgrading the graph in place. Falls back to
        # inline when there's no re-ingestable local dir (a remote-URI ingest with no checkout), no
        # graph name, or the platform can't host the daemon (needs the configured backend + fcntl).
        from auryn.core.deepen.daemon import daemon_supported, request_deepen

        local_dir = _source_local_dir(source, source_uri)
        graph_name = getattr(getattr(writer, "_graph", None), "_name", None)
        if async_eligible and local_dir and graph_name and daemon_supported() and _daemon_can_reach(writer):
            request_deepen(graph_name, local_dir, project_name, embed)
            logger.info("Deep phase queued to the background deepen daemon for: %s", names)
            return deep_results, {lang.language: "async" for lang in to_deepen}
        logger.info("Deep async unavailable (ref-pinned/filtered/solution source, no local dir / graph / "
                    "daemon, or embedded backend); running inline for: %s", names)
        # fall through to the inline path below

    # "inline" (default): run each deep upgrade now, synchronously.
    for lang in to_deepen:
        result, error = _run_phase(writer, source, target_sha, lang, lang.deep_sync, "deep",
                                   source_uri, project_name, solution_name, ref, cache_root, reparsed=reparsed)
        if error is None and result is not None:
            deep_results[lang.language] = result
            deep_status[lang.language] = "inline"
        else:
            deep_status[lang.language] = "error"
            if deep_errors is not None and error is not None:
                deep_errors[lang.language] = error
    return deep_results, deep_status


def _spawn_deep(writer, source, target_sha, lang, *ctx, reparsed: frozenset[str] = frozenset()) -> None:
    """Start (and track) a daemon thread running a language's deep upgrade in the background.
    Exceptions inside are contained by _run_phase (logged, not raised), and its (result, error)
    outcome is stored ON the thread (`.deep_outcome`) so a caller can see which of ITS background
    passes FAILED via deep_failures() -- otherwise a `--deep background` timeout would leave the
    graph shallow while the command still exited 0, the exact silent failure #857 is about. Keeping
    the outcome on the thread (not a shared list) means a concurrent ingest's join, or the
    embed-after-deep waiter, can't consume or mis-attribute it."""
    outcome: dict[str, str | None] = {"lang": lang.language, "error": None}

    def _target() -> None:
        _, error = _run_phase(writer, source, target_sha, lang, lang.deep_sync, "deep(background)", *ctx,
                              reparsed=reparsed)
        outcome["error"] = error

    thread = threading.Thread(target=_target, name=f"deep-{lang.language}", daemon=True)
    thread.deep_outcome = outcome  # type: ignore[attr-defined]
    collector = getattr(_tls, "collector", None)  # an active deep_failure_scope() on this thread (local)
    if collector is not None:
        collector.append(thread)
    # Publish + start under the lock so join_deep_phase()'s snapshot never catches this thread
    # registered-but-unstarted (which it could prune as not-alive, or fail to join). Clean up on error.
    with _deep_lock:
        _deep_threads.append(thread)
        try:
            thread.start()
        except BaseException:
            _deep_threads.remove(thread)
            if collector is not None:
                collector.remove(thread)
            raise


def _spawn_git_info(writer: GraphWriter, repo_path: str | None, source_uri: str,
                    *, detachable: bool = False, force_remote: bool = False) -> None:
    """Collect repository provenance OFF the code-ingest critical path.

    On a network-reachable configured backend (`detachable`), spawn a DETACHED `auryn git-info sync`
    subprocess that OUTLIVES this process -- so a one-shot `auryn ingest` doesn't kill the collection
    mid-flight (a plain daemon thread dies on interpreter exit). The worker is single-flight per graph,
    so overlapping triggers never collect twice. Otherwise -- an embedded in-process DB, an ad-hoc
    `--host`, or a platform without detach -- run it inline (blocking) so it still completes."""
    if repo_path is None:
        try:
            from auryn.core.git_info import remove_git_info_for_source
            remove_git_info_for_source(writer, source_uri)
            logger.info("Git information skipped: source is not a Git repository")
        except Exception:
            logger.exception("Git information unlink failed; code ingestion succeeded")
        return

    graph_name = getattr(getattr(writer, "_graph", None), "_name", None)
    if detachable and graph_name:
        try:
            from auryn.core.home import run_dir
            run_dir().mkdir(parents=True, exist_ok=True)
            argv = [sys.executable, "-P", "-m", "auryn", "git-info", "sync", "--graph", graph_name,
                    "--force-remote" if force_remote else "--no-force-remote",
                    "--source-uri", source_uri, str(repo_path)]
            # `with` closes the PARENT's fd right after Popen returns (the child already dup'd it) --
            # avoids leaking a descriptor on every detached ingest. The whole spawn is guarded so an
            # unwritable run dir logs and returns instead of failing the already-written code graph.
            with open(run_dir() / "git-info.log", "ab") as log:
                subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, close_fds=True)
            logger.info("Git information sync spawned (detached) for graph %r", graph_name)
        except Exception:
            logger.exception("Git information spawn failed; code ingestion succeeded")
        return

    try:  # inline (blocking) -- the only way an embedded / ad-hoc-host backend completes reliably
        from auryn.core.git_info import sync_git_info
        summary = sync_git_info(writer, repo_path, source_uri=source_uri, force_remote=force_remote)
        logger.info("Git information synced (inline): %s", summary)
    except Exception:
        logger.exception("Git information sync failed; code ingestion succeeded")


def deep_threads() -> list[threading.Thread]:
    """The background deep passes this process has started and not yet joined -- so a caller can
    tell the ones its own ingest started from another repo's (see mcp/server.py)."""
    with _deep_lock:
        return list(_deep_threads)


def join_deep_phase(timeout: float | None = None) -> None:
    """Block until the background deep passes started by this process finish. Optional for a
    long-lived server (the daemon threads upgrade the graph on their own); used by tests and
    by any caller that must not exit before the deep graph is ready. Pairs with deep_failures() to
    tell which (if any) failed -- this only waits (and is safe to call from several places, e.g. the
    embed-after-deep waiter, without consuming that signal)."""
    with _deep_lock:  # snapshot under the lock (consistent with _spawn_deep's publish+start)
        snapshot = list(_deep_threads)
    for thread in snapshot:
        thread.join(timeout)  # join OUTSIDE the lock so a spawn isn't blocked for the whole wait
    with _deep_lock:
        _deep_threads[:] = [t for t in _deep_threads if t.is_alive()]


def deep_failures(threads: list[threading.Thread]) -> list[str]:
    """The languages whose background deep pass FAILED, among `threads`. Reads the outcome each
    thread carries; call AFTER joining so every outcome is final. Non-consuming -- the caller owns
    the list, so repeated or concurrent readers don't race (#857)."""
    failed = [
        t.deep_outcome["lang"]  # type: ignore[attr-defined]
        for t in threads
        if getattr(t, "deep_outcome", None) and t.deep_outcome.get("error") is not None  # type: ignore[attr-defined]
    ]
    return sorted(set(failed))


@contextlib.contextmanager
def deep_failure_scope():
    """Surface `--deep background` failures of the ingest run INSIDE this scope. While active, every
    deep thread spawned on this thread is collected (see _tls); on exit the scope joins exactly those
    threads (holding any caller lock for them, as a bare join_deep_phase() would) and fills the
    yielded holder's "failed" with their failed languages. Thread-local + caller-owned, so it is
    race-free across concurrent ingests and the embed-after-deep waiter can't consume the signal --
    the robust replacement for diffing the shared thread list (#857).

        with deep_failure_scope() as bg:
            report = ingest_directory(...)
        _echo_ingest_report(report, background_failures=bg["failed"])
    """
    collected: list[threading.Thread] = []
    prev = getattr(_tls, "collector", None)
    _tls.collector = collected
    holder: dict[str, set[str]] = {"failed": set()}
    try:
        yield holder
    finally:
        _tls.collector = prev
        for thread in collected:
            thread.join()
        holder["failed"] = set(deep_failures(collected))


# A language's Project id is `<language>://<project>`, but for these schemes. Core can't import the plugins'
# own `project_id` helpers (optional, lazily loaded packages), so the exceptions are mirrored here.
_PROJECT_SCHEMES = {"typescript": "ts"}
_SOLUTION_LANGUAGES = frozenset({"csharp", "plsql"})  # nest a project under its solution


def _project_id(language: str, project_name: str, solution_name: str | None) -> str:
    """The Project id `language`'s ingestor gives this project."""
    if solution_name and language in _SOLUTION_LANGUAGES:
        project_name = f"{solution_name}/{project_name}"
    return f"{_PROJECT_SCHEMES.get(language, language)}://{project_name}"


def _remove_project(writer: GraphWriter, project_id: str) -> bool:
    """Finish the removal of a language with no files left, after its cleanup sync: a full ingest of the same
    files skips the language, so nothing of it may stay. That is what the sync keeps without a source file (a
    `go.mod`'s Module, a C function only a removed header declared), then the Project, with the C# or PL/SQL
    Solution it was the last project of. The Project goes last and in one query with the Solution: while it is
    there, the next resync finds it and tries again. Returns whether there was a Project."""
    from auryn.core.lifecycle import _nested_projects, delete_owned
    from auryn.core.linkage import in_projects, owned_ranges

    if not writer.node_exists("Project", project_id):
        return False
    # Unstamped first: a cleanup the language's own sync skipped (it was already at this commit, its files
    # filtered out since) must not leave a stamped Project over a half-deleted graph if it fails.
    writer.query("MATCH (p:Project {id: $id}) SET p.commit_sha = null, p._fingerprint = null", {"id": project_id})
    nested = _nested_projects(writer, [project_id])  # `app/library` under `app` isn't this project's
    if any(writer.ro_query(f"MATCH (n:Entity) WHERE n.id >= $lo AND n.id < $hi AND NOT {in_projects('n', 'nested')} "
                           "RETURN 1 LIMIT 1", {"lo": lo, "hi": hi, "nested": nested}).result_set
           for lo, hi in owned_ranges(project_id)):
        delete_owned(writer, [project_id])
    writer.query("MATCH (p:Project {id: $id}) OPTIONAL MATCH (s:Solution)-[:HAS_PROJECT]->(p) "
                 "OPTIONAL MATCH (s)-[:HAS_PROJECT]->(other) WHERE other.id <> $id WITH p, s, count(other) AS others "
                 "UNWIND CASE WHEN s IS NOT NULL AND others = 0 THEN [p, s] ELSE [p] END AS gone DETACH DELETE gone",
                 {"id": project_id})
    return True


def _no_delta(result: LanguageIngestResult) -> bool:
    """A language pass that parsed nothing and changed nothing."""
    return not (result.files_parsed or result.nodes_added or result.nodes_updated or result.nodes_removed
                or result.edges_added or result.edges_updated or result.edges_removed)


# Set by the CLI's --force-hooks for this process only (an env var would be inherited by the daemons
# it spawns, forcing hooks for every later sync they run).
FORCE_HOOKS = False


def _force_hooks() -> bool:
    """`--force-hooks` (or AURYN_FORCE_HOOKS=1): run the selected post hooks even on a no-op resync."""
    return FORCE_HOOKS or os.environ.get("AURYN_FORCE_HOOKS", "").strip().lower() in ("1", "true", "yes", "on")


class _HookStamp:
    """What the pure post hooks and the lexical backfill last ran against, for one graph + project --
    so a no-op resync can tell whether they'd compute anything new. (Not keyed by the checkout's path:
    the same tree synced from another clone is the same input.) A file under AURYN_HOME
    (not a graph property: no schema change). It records:

    - the target tree sha -- for a working tree, a hash of every git-visible file's content, so an
      uncommitted edit (or a `.proto` no language owns) changes it;
    - the source filter, the dependency policy and the generated-file policy (what the hooks' file
      listings see);
    - the hook set and toggles, each hook plugin's version and a hash of each pure hook's module (an
      upgrade or an edited local hook re-runs);
    - the graph's node and edge totals (O(1) in FalkorDB) -- catching another repo's ingest or an
      importer writing to the same graph, which a cross-repo hook (the gRPC contract, HTTP seam) reads;
    - the graph's index catalog (a dropped lexical index is rebuilt).

    A property-only change by a writer other than Auryn isn't caught (Auryn's own ingests run the
    hooks themselves); `--force-hooks` covers that.

    Written only after every hook succeeded and the lexical index was built, so a failure or a crash
    between the language sync and the hooks is retried by the next sync."""

    def __init__(self, writer, target_sha, project_name, disabled, only, skip, file_filter=None,
                 hooks=None) -> None:
        import hashlib
        import json

        from auryn.core.home import run_dir

        self._writer = writer
        self._hooks = hooks
        filt = [sorted(getattr(file_filter, f, ()) or ()) for f in
                ("include_dirs", "exclude_dirs", "include_suffixes", "exclude_suffixes")]
        self._inputs = [target_sha, sorted(disabled), sorted(only), sorted(skip), filt]
        graph_name = getattr(getattr(writer, "_graph", None), "_name", "") or ""
        key = hashlib.sha256(json.dumps([_backend_id(writer), graph_name, project_name]).encode()).hexdigest()[:24]
        self._path = run_dir() / "hook-stamps" / key

    def _value(self) -> str | None:
        import json

        from auryn.core.dep_policy import ingest_deps_enabled
        from auryn.core.generated import detection_enabled
        from auryn.core.graph_client import _CATALOG_UNREADABLE
        from auryn.core.registry import discover_graph_enrichments, enrichment_plugin_versions

        hooks_now = self._hooks if self._hooks is not None else discover_graph_enrichments()

        try:
            totals = [self._writer.ro_query("MATCH (n) RETURN count(n)").result_set[0][0],
                      self._writer.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]]
            catalog = self._writer._read_catalog()
        except Exception:
            return None  # an unreadable graph never matches (and is never recorded)
        if catalog is _CATALOG_UNREADABLE:
            return None
        catalog = sorted(json.dumps(row, sort_keys=True, default=str) for row in catalog or ())
        hooks = sorted((name, h.phase, _module_digest(h.run), [os.environ.get(v, "") for v in h.env])
                       for name, h in hooks_now.items() if h.pure)
        return json.dumps([*self._inputs, ingest_deps_enabled(), detection_enabled(), hooks, enrichment_plugin_versions(),
                           totals, catalog])

    def clear(self) -> None:
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Couldn't clear the post-hook stamp", exc_info=True)

    def matches(self) -> bool:
        try:
            stored = self._path.read_text()
        except OSError:
            return False
        return stored == self._value()

    def record(self) -> None:
        value = self._value()
        if value is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(value)
            tmp.replace(self._path)
        except OSError:
            logger.debug("Couldn't record the post-hook stamp (the next no-op re-runs hooks)", exc_info=True)
            return
        self._prune()

    def _prune(self, max_age_days: int = 30) -> None:
        """Drop stamps not refreshed in a month (a local daemon restart, which changes its port, or a
        deleted repo leaves its stamp behind). A pruned stamp only costs one hook re-run."""
        cutoff = time.time() - max_age_days * 86400
        try:
            for f in self._path.parent.iterdir():
                if f != self._path and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
        except OSError:
            logger.debug("Couldn't prune old post-hook stamps (harmless)", exc_info=True)


def _backend_id(writer) -> str:
    """Which server the graph lives on (host:port), so two servers holding a graph of the same name
    don't share a stamp. (The local daemon's port changes when it restarts: the hooks then re-run
    once.) Empty for an in-process embedded database -- its socket is per process and its file may
    move; the stamp's AURYN_HOME scopes it -- and when it can't be told."""
    client = getattr(getattr(writer, "_graph", None), "client", None)
    if getattr(client, "db", None):  # redislite (in-process)
        return ""
    try:
        kw = client.connection_pool.connection_kwargs
    except AttributeError:
        return ""
    return str(kw.get("path") or f"{kw.get('host', '')}:{kw.get('port', '')}")


_MODULE_DIGESTS: dict[int, tuple[object, str]] = {}  # id(fn) -> (fn, digest); fn kept so the id isn't reused


def _module_digest(fn) -> str:
    """A hash of the file defining `fn` -- so editing a pure local hook (no version to bump) re-runs it.
    Taken once per loaded function: a long-lived process keeps running the code it loaded, so it must
    not stamp a later edit of the file it hasn't loaded (after a restart the edit then re-runs). Keyed
    by identity: a hook's `run` may be any callable, hashable or not."""
    import hashlib
    import inspect

    hit = _MODULE_DIGESTS.get(id(fn))
    if hit is None or hit[0] is not fn:
        try:
            defined = fn if inspect.isroutine(fn) else type(fn)  # a callable object: its class's module
            digest = hashlib.sha256(Path(inspect.getsourcefile(defined) or "").read_bytes()).hexdigest()[:16]
        except (OSError, TypeError):
            digest = ""
        hit = _MODULE_DIGESTS[id(fn)] = (fn, digest)
    return hit[1]


def _detect(source: Source, target_sha: str, lang: GitLanguage) -> int:
    """How many of this language's files are present at `target_sha`, by basename glob
    (`match_patterns` unions the suffixes and `file_globs`). One glob pass, so a file
    matching several patterns is counted once (globs, unlike disjoint suffixes, can overlap)."""
    excluded = set(lang.excluded_dir_names)
    return len(source.list_files_glob(target_sha, lang.match_patterns(), excluded))


def _autoinstall_missing(
    source: Source, target_sha: str, languages: dict[str, GitLanguage], auto_install: bool | None
) -> tuple[dict[str, GitLanguage], list[str]]:
    """When opted in, install catalog plugins for file types present in `source` that no
    installed language claims, then re-discover. Returns the (possibly larger) language map;
    a no-op (returns `languages` unchanged) when auto-install is off or nothing is missing."""
    from auryn.core import plugins

    if not plugins.auto_install_enabled(auto_install):
        return languages, []
    present_unclaimed = _unclaimed_suffixes(source, target_sha, languages)
    pkgs = plugins.packages_for_suffixes(present_unclaimed)
    if not pkgs:
        return languages, []
    logger.info("Auto-install: source has unclaimed %s; installing %s", sorted(present_unclaimed), sorted(pkgs))
    installed = [pkg for pkg in sorted(pkgs) if plugins.install_plugin(pkg)]
    return (discover_git_languages() if installed else languages), installed


def _unclaimed_suffixes(source: Source, target_sha: str, languages: dict[str, GitLanguage]) -> set[str]:
    """The file types present in `source` that a catalog plugin reads and no installed language claims."""
    from auryn.core import plugins

    claimed = {suffix for lang in languages.values() for suffix in lang.file_suffixes}
    return {
        suffix
        for suffix in plugins.PLUGIN_PACKAGES
        if suffix not in claimed and source.list_files(target_sha, suffix, _UNSUPPORTED_SCAN_EXCLUDES)
    }


def missing_plugins(root) -> list[str]:
    """The catalog packages that read files of the git work tree at `root` and are not installed: what
    the last ingest of it left out, with auto-install off or after a failed one. It covers the files
    that ingest did: the file filters and the dependency setting are the ones on record for the repo,
    as in a `sync`. A file kept out on purpose needs no plugin."""
    from auryn.core import plugins
    from auryn.core.app_config import get_repo
    from auryn.core.dep_policy import ingest_deps_override
    from auryn.core.source_filter import SourceFilter

    reg = get_repo(str(root))
    file_filter = SourceFilter.build(**((reg.ingest_filters() or {}) if reg else {}))
    with ingest_deps_override(reg.include_deps if reg else None):
        unclaimed = _unclaimed_suffixes(WorkingTreeSource(root, file_filter=file_filter), "", discover_git_languages())
    return sorted(plugins.packages_for_suffixes(unclaimed))


def _scan_unsupported(source: Source, target_sha: str, claimed_suffixes: set[str]) -> list[dict]:
    """Group counts of files whose extension maps to a known-but-unregistered
    language, skipping any extension a registered language already handles."""
    by_language: dict[str, dict] = {}
    for ext, language in _KNOWN_UNSUPPORTED.items():
        if ext in claimed_suffixes:
            continue
        count = len(source.list_files(target_sha, ext, _UNSUPPORTED_SCAN_EXCLUDES))
        if count == 0:
            continue
        entry = by_language.setdefault(language, {"language": language, "extensions": [], "files": 0})
        entry["extensions"].append(ext)
        entry["files"] += count
    return sorted(by_language.values(), key=lambda e: e["files"], reverse=True)


def _derive_project_name(repo_uri: str) -> str:
    """The repo's own name -- its last path segment, stripped of a trailing slash
    and a `.git` suffix. Works for local paths, https URLs, and scp-style
    `git@host:org/repo.git` alike (the last `/`-delimited segment is the repo name
    in every case)."""
    tail = repo_uri.rstrip("/").replace("\\", "/").rsplit("/", 1)[-1]
    tail = tail.removesuffix(".git")
    return tail or "repo"
