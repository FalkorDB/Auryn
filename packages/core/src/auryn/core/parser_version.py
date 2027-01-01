"""The parser a language's subgraph was made with, so a parser upgrade reaches a graph already at
the indexed commit (#1312).

A sync whose commit hasn't moved is a no-op: nothing to re-parse. That holds only while the parser is
the one that made the graph. A new Auryn, or a new grammar or engine (tree-sitter-X, jedi, Roslyn, a
SCIP indexer), can read the same files differently, and until now that change reached only the files
the next commit touched.

Each language declares two versions on its `GitLanguage`: `parser_version` for the fast pass and
`deep_parser_version` for the deep one. Each is Auryn's own version (auryn-core and the language's
package: the extraction logic) plus the versions of the grammars and engines it parses with. The sync
stamps them on the language's Project node as hidden bookkeeping (`_parse_version`,
`_deep_parse_version`), never as an edge.

On the next sync, a language whose stamp differs from what is installed now has its commit forgotten
(`forget_commits`). Its sync then takes the path it takes when the graph's commit is unknown, a full
recompute diffed against the graph, which a fresh full build also takes. So incremental == full holds,
and no language needs code of its own for it. The deep stamp is compared only on a graph the deep pass
made (`depth` = "deep"): a fast-only graph doesn't depend on the deep engine.

The cost to a no-op sync is the versions themselves: package metadata, read once per process, and a
`stat` of a deep engine's binary. The stored stamps come with the Project rows the sync already reads.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import platform
import re
import shutil
import sys
from collections.abc import Callable, Iterable
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from auryn.core.scip_runner import find_on_path

log = logging.getLogger(__name__)

PARSE_VERSION = "_parse_version"
DEEP_PARSE_VERSION = "_deep_parse_version"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@functools.cache
def _dist_infos() -> dict[str, str]:
    """{normalized name: version} of the `name-version.dist-info` folders on `sys.path`, the first of
    each name as the import system finds it: one listing per folder, where `importlib.metadata`
    searches every folder again for each name."""
    found: dict[str, str] = {}
    for folder in sys.path:
        try:
            entries = os.listdir(folder or ".")
        except OSError:
            continue
        for entry in entries:
            if entry.endswith(".dist-info"):
                name, _, ver = entry[: -len(".dist-info")].rpartition("-")
                if name:
                    found.setdefault(_norm(name), ver)
    return found


@functools.cache
def installed(dist: str) -> str:
    """`dist`'s installed version, read once per process: the code this process loaded, even when an
    upgrade replaces the files while a long-lived process (the deepen daemon) runs."""
    ver = _dist_infos().get(_norm(dist))
    if ver:
        return ver
    try:  # another layout (an egg, a zip): the slower lookup
        return version(dist)
    except PackageNotFoundError:
        return "-"


def parser_version(*dists: str, tag: str | Callable[[], str] = "") -> Callable[[], str]:
    """A `GitLanguage.parser_version` / `deep_parser_version`: the installed versions of auryn-core and
    `dists` (the language's own package first, then its grammars and engines), plus `tag` for what no
    package version covers: a parse cache's version, the interpreter whose `ast` parses Python, a deep
    engine's binary (`tool_stamp`). A callable `tag` is read on each call, so a binary replaced while a
    long-lived process runs is seen."""
    def current() -> str:
        parts = [f"{d}={installed(d)}" for d in ("auryn-core", *dists)]
        extra = tag() if callable(tag) else tag
        return " ".join([*parts, extra] if extra else parts)

    return current


def python_tag() -> str:
    """The interpreter's version, patch level included: its `ast` module is the grammar of Python's
    fast pass."""
    return f"py{platform.python_version()}"


def tool_stamp(env_var: str, which: str | None = None, bare_on_path: bool = False,
               folders: tuple[str, ...] = ()) -> str:
    """A deep engine's binary, found as its runner finds it but without running anything: `env_var`'s
    path (a bare name looked up on PATH with `bare_on_path`, else taken from the working directory),
    else `which` on PATH or in `folders`. Its name, size and modification time: an upgrade replaces the file. Not its
    `--version`: a subprocess on every no-op sync costs more than this check is worth."""
    candidate = os.environ.get(env_var) or ""
    if candidate and bare_on_path and os.sep not in candidate and not (os.altsep and os.altsep in candidate):
        candidate = shutil.which(candidate) or candidate
    if not candidate and which:
        candidate = find_on_path(which, folders) or ""
    name = os.path.basename(candidate) or which or env_var
    try:
        st = os.stat(candidate)
    except OSError:
        return f"{name}=none"
    return f"{name}={st.st_size}:{st.st_mtime_ns}"


def folder_stamp(folder: Path) -> str:
    """The names, sizes and modification times of what `folder` holds: a toolchain manager's record
    of its installs (rustup's `update-hash`, elan's `toolchains`), which an update rewrites while the
    proxy binary on PATH stays the same."""
    try:
        entries = sorted(os.scandir(folder), key=lambda e: e.name)
    except OSError:
        return "none"
    h = hashlib.sha256()
    for e in entries:
        try:
            st = e.stat()
        except OSError:
            continue
        h.update(f"{e.name}:{st.st_size}:{st.st_mtime_ns};".encode())
    return h.hexdigest()[:12]


def files_digest(paths: Iterable[Path]) -> str:
    """A short digest of the files' bytes: the source of an engine Auryn builds itself (the Roslyn
    extractor, the Lean exporter)."""
    h = hashlib.sha256()
    for p in sorted(paths):
        try:
            h.update(p.read_bytes())
        except OSError:
            continue
    return h.hexdigest()[:12]


def stale(lang, row: tuple | None, deep_runs: bool = True) -> bool:
    """Whether `lang`'s subgraph (its Project `row`: depth, _parse_version, _deep_parse_version) was
    made by another parser than the one installed. No row: nothing was made yet. A language that
    declares no version is never stale. Another deep engine counts only when a deep pass will run
    (`deep_runs`): a sync without one would only replace a deep graph with a fast one, so a deep graph
    waits for the next deep sync. A version that can't be read counts as another: a full re-parse."""
    if row is None:
        return False
    depth, fast_v, deep_v = row
    if depth == "deep" and not deep_runs:
        return False
    fast, deep = getattr(lang, "parser_version", None), getattr(lang, "deep_parser_version", None)
    try:
        if fast is not None and fast_v != fast():
            return True
        return deep is not None and depth == "deep" and deep_v != deep()
    except Exception:  # noqa: BLE001 -- one language's fault mustn't stop the ingest
        log.warning("Could not read the parser version of %s", getattr(lang, "language", lang), exc_info=True)
        return True


def forget_commits(writer, project_ids: list[str]) -> None:
    """Make these Projects' next sync a full recompute: without a commit, a language's sync can't
    short-circuit nor take the incremental route, and diffs a full parse against the graph. Its
    fingerprint goes too, so that diff writes the Project again, commit included."""
    writer.query("UNWIND $ids AS id MATCH (p:Project {id: id}) REMOVE p.commit_sha, p._fingerprint",
                 {"ids": project_ids})


def stamp(writer, project_id: str, prop: str, value: str) -> None:
    """Record the parser a phase just made `project_id`'s subgraph with."""
    writer.query(f"MATCH (p:Project {{id: $id}}) SET p.{prop} = $v", {"id": project_id, "v": value})


def no_delta(stats) -> bool:
    """A sync that parsed nothing and changed nothing."""
    return not any(getattr(stats, f, 0) for f in (
        "files_parsed", "nodes_added", "nodes_updated", "nodes_removed", "edges_added", "edges_updated",
        "edges_removed"))


COMMIT_KIND = "_commit_kind"


def record_commit_kind(
    writer,
    project_ids: list[str],
    commit_sha: str | None,
    commit_kind: str,
) -> None:
    """Record on the Projects whether their 64-character `commit_sha` is a SHA-256 git commit id
    ("commit") or a folder's SHA-256 content hash ("tree"): hidden bookkeeping (`_commit_kind`). A
    40-character value is always a SHA-1 commit, so a SHA-1 repository's sync writes nothing here.
    Read first, so a sync that changes nothing writes nothing."""
    if not project_ids or not commit_sha or len(commit_sha) != 64:
        return
    params = {"ids": project_ids, "sha": commit_sha, "kind": commit_kind}
    match = (f"UNWIND $ids AS id MATCH (p:Project {{id: id}}) "
             f"WHERE p.commit_sha = $sha AND coalesce(p.{COMMIT_KIND}, '') <> $kind ")
    try:
        stale = [pid for (pid,) in writer.ro_query(match + "RETURN p.id", params).result_set]
        if stale:
            writer.query(match + f"SET p.{COMMIT_KIND} = $kind", {**params, "ids": stale})
    except Exception:  # noqa: BLE001 -- bookkeeping must not fail an otherwise successful sync
        log.warning("Failed to record %s for %s", COMMIT_KIND, project_ids, exc_info=True)


def standalone(writer, language: str, project_id: str, run: Callable[[], object], deep_runs: bool = True):
    """The same check and stamps around a language's own sync entry point, which core ingest doesn't
    wrap (`auryn git-sync csharp`, the viewer's sync): returns `run()`'s stats. A graph only this entry
    point made has its fast stamp too, so a deep graph from it isn't taken for stale."""
    from auryn.core.registry import discover_git_languages

    lang = discover_git_languages().get(language)
    if lang is None:
        return run()
    try:
        rows = writer.ro_query("MATCH (p:Project {id: $id}) RETURN p.depth, p._parse_version, p._deep_parse_version",
                               {"id": project_id}).result_set
    except Exception:  # noqa: BLE001 -- no graph yet: nothing was made
        rows = []
    reparsed = bool(rows) and stale(lang, tuple(rows[0]), deep_runs)
    if reparsed:
        forget_commits(writer, [project_id])
    # read before the run: the parser that made the graph, even if an upgrade lands while it runs
    fast_v = lang.parser_version() if lang.parser_version else None
    deep_v = lang.deep_parser_version() if lang.deep_parser_version else None
    stats = run()
    record_commit_kind(writer, [project_id], getattr(stats, "commit_sha", None), "commit")
    if reparsed or not no_delta(stats):
        if fast_v is not None:
            stamp(writer, project_id, PARSE_VERSION, fast_v)
        if deep_v is not None and writer.get_property("Project", {"id": project_id}, "depth") == "deep":
            stamp(writer, project_id, DEEP_PARSE_VERSION, deep_v)
    return stats
