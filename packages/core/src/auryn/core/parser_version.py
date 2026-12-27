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
import os
import re
import shutil
import sys
from collections.abc import Callable, Iterable
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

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
def _installed(dist: str) -> str:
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
        parts = [f"{d}={_installed(d)}" for d in ("auryn-core", *dists)]
        extra = tag() if callable(tag) else tag
        return " ".join([*parts, extra] if extra else parts)

    return current


def python_tag() -> str:
    """The interpreter's version: its `ast` module is the grammar of Python's fast pass."""
    return f"py{sys.version_info[0]}.{sys.version_info[1]}"


def tool_stamp(env_var: str, which: str | None = None) -> str:
    """A deep engine's binary, as found without running anything: `env_var`'s path (or name on PATH),
    else `which` on PATH. Its name, size and modification time: an upgrade replaces the file. Not its
    `--version`: a subprocess on every no-op sync costs more than this check is worth."""
    candidate = os.environ.get(env_var) or ""
    if candidate and os.sep not in candidate and not (os.altsep and os.altsep in candidate):
        candidate = shutil.which(candidate) or candidate
    if not candidate and which:
        candidate = shutil.which(which) or ""
    name = os.path.basename(candidate) or which or env_var
    try:
        st = os.stat(candidate)
    except OSError:
        return f"{name}=none"
    return f"{name}={st.st_size}:{st.st_mtime_ns}"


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


def stale(lang, row: tuple | None) -> bool:
    """Whether `lang`'s subgraph (its Project `row`: depth, _parse_version, _deep_parse_version) was
    made by another parser than the one installed. No row: nothing was made yet. A language that
    declares no version is never stale."""
    if row is None:
        return False
    depth, fast_v, deep_v = row
    fast, deep = getattr(lang, "parser_version", None), getattr(lang, "deep_parser_version", None)
    if fast is not None and fast_v != fast():
        return True
    return deep is not None and depth == "deep" and deep_v != deep()


def forget_commits(writer, project_ids: list[str]) -> None:
    """Make these Projects' next sync a full recompute: without a commit, a language's sync can't
    short-circuit nor take the incremental route, and diffs a full parse against the graph. Its
    fingerprint goes too, so that diff writes the Project again, commit included."""
    writer.query("UNWIND $ids AS id MATCH (p:Project {id: id}) REMOVE p.commit_sha, p._fingerprint",
                 {"ids": project_ids})


def stamp(writer, project_id: str, prop: str, value: str) -> None:
    """Record the parser a phase just made `project_id`'s subgraph with."""
    writer.query(f"MATCH (p:Project {{id: $id}}) SET p.{prop} = $v", {"id": project_id, "v": value})
