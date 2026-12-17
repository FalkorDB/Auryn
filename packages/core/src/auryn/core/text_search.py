"""A text search of each project's files, for the words of a question the graph has no symbol for.

`ask` answers from the graph's symbols. A question about a config key, a schema field or a string
(`brand_id` in a zod schema object, an error code) names nothing the graph holds, and the answer came
back empty. `block` searches the files of every project in the graph (its `repo_uri`, when that folder
is on this machine) for those words and lists, per project, the files and lines that hold them, or
"no match", so a project with nothing to show is named rather than left out.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from auryn.core import graph_queries as gq

_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache",
                        ".pytest_cache", "dist", "build", "target", "vendor", ".next", "coverage"})
_SKIP_SUFFIXES = frozenset({".lock", ".min.js", ".map", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf",
                            ".zip", ".gz", ".tar", ".jar", ".class", ".so", ".dylib", ".dll", ".exe",
                            ".woff", ".woff2", ".ttf", ".svg", ".pyc", ".rdb", ".sum"})
_MAX_FILE_BYTES = 1_000_000
_SECONDS = 4.0      # the whole search, at most
_FILES_SHOWN = 4    # files listed per project
_LINES_SHOWN = 3    # line numbers listed per file
_WORD_SPLIT = re.compile(r"[-_.:\s/]+|(?<=[a-z0-9])(?=[A-Z])")


def roots(graph) -> list[tuple[str, Path]]:
    """(project name, folder) for every project of the graph whose folder is on this machine."""
    rows = graph.ro_query("MATCH (p:Project) WHERE p.repo_uri IS NOT NULL RETURN DISTINCT p.name, p.repo_uri",
                          timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    out: dict[str, Path] = {}
    for name, uri in rows:
        path = Path(str(uri))
        if name and path.is_dir():
            out.setdefault(str(name), path)
    return sorted(out.items())


def pattern(term: str) -> re.Pattern:
    """`brand_id`, `brand-id`, `brandId`, `BRAND_ID`: one name however it is joined, in any case."""
    words = [w for w in _WORD_SPLIT.split(term) if w]
    core = r"[-_. ]?".join(re.escape(w) for w in words) if words else re.escape(term)
    return re.compile(rf"(?<![A-Za-z0-9]){core}(?![A-Za-z0-9])", re.IGNORECASE)


def search(folder: Path, terms: list[str], deadline: float) -> tuple[list[tuple[str, list[int], set[str], str]], bool]:
    """(path relative to `folder`, first line numbers, terms found, first matching line) for each file
    holding any term, and whether every file was read: the walk stops at `deadline` (a
    time.monotonic() value). Hidden files and folders and links are not read."""
    pats = [(t, pattern(t)) for t in terms]
    anyterm = re.compile("|".join(f"(?:{p.pattern})" for _, p in pats), re.IGNORECASE)
    hits = []
    for base, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for name in sorted(files):
            if time.monotonic() > deadline:
                return hits, False
            path = Path(base) / name
            # like a grep's defaults: no hidden file (`.env`), and no link out of the project
            if name.startswith(".") or path.is_symlink() or any(name.endswith(s) for s in _SKIP_SUFFIXES):
                continue
            try:
                if path.stat().st_size > _MAX_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                continue
            if not anyterm.search(text):
                continue
            lines, found, first = [], set(), ""
            for k, line in enumerate(text.splitlines(), 1):
                if not anyterm.search(line):
                    continue
                found |= {t for t, p in pats if p.search(line)}
                if not first:
                    first = line.strip()
                if len(lines) < _LINES_SHOWN:
                    lines.append(k)
            if lines:  # the whole text can match where no single line does
                hits.append((str(path.relative_to(folder)), lines, found, first))
    return hits, True


def block(graph, terms: list[str], chars: int = 1500) -> str | None:
    """Per project, the files whose text holds the terms, best first (more terms, not tests), with
    the first lines; "no match" for a project with none. None when no project folder is on this
    machine or no term is given."""
    terms = list(dict.fromkeys(t for t in terms if len(t) >= 3))
    folders = roots(graph)
    if not terms or not folders:
        return None
    deadline = time.monotonic() + _SECONDS
    out = [f"text search for {', '.join(repr(t) for t in terms)} in each project's files "
           f"(no symbol has the name; a grep, not the graph):"]
    for k, (name, folder) in enumerate(folders):
        share = (deadline - time.monotonic()) / (len(folders) - k)  # each project gets its share of the time
        hits, whole = search(folder, terms, time.monotonic() + max(share, 0.2))
        part = "" if whole else " (stopped at the time limit: some files not read)"
        if not hits:
            out.append(f"  {name}: no match" + part)
            continue
        hits.sort(key=lambda h: (gq.is_test(h[0], None), -len(h[2]), h[0]))
        out.append(f"  {name}: {len(hits)} file(s){part}")
        for path, lines, found, first in hits[:_FILES_SHOWN]:
            out.append(f"    {name}/{path}:{lines[0]}  {first[:110]}"
                       + (f"  (also L{', L'.join(map(str, lines[1:]))})" if len(lines) > 1 else ""))
        if len(hits) > _FILES_SHOWN:
            out.append(f"    +{len(hits) - _FILES_SHOWN} more: " + ", ".join(h[0] for h in hits[_FILES_SHOWN:_FILES_SHOWN + 6])
                       + (" ..." if len(hits) > _FILES_SHOWN + 6 else ""))
    text = "\n".join(out)
    return text if len(text) <= chars else text[: chars - 4].rsplit("\n", 1)[0] + "\n  ..."
