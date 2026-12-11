"""The explaining comments inside a function's body, read from its stored `source`.

A comment that explains code -- why a branch exists, what a workaround is for -- usually sits next to
the lines it explains, inside the body, where neither the name nor the doc carries it. `ask` under the
explore profile (core/explore.py) searches these comments and quotes the one that matched as the
reason a piece of code is in its answer.

A block is a run of whole-line comments. It explains when it has a marker word (WHY, NOTE, HACK,
TODO, ...) or is at least _MIN_LINES lines or _MIN_WORDS words long; a short label (`# helpers`), a
tool pragma (`# noqa`, `// eslint-disable-next-line`) and commented-out code are not kept. Read at
query time from the source the graph already stores, so every indexed language and every existing
graph has them without a re-index.

The comment tokens are each language's own (`#` in Python, `//` and `/* */` in Java), not
core/docstrings.py's `clean_comment`, which strips every language's markers and keeps indentation
for code examples.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

_HASH = frozenset({".py", ".pyi", ".pyw", ".rb", ".sh", ".bash", ".zsh", ".pl", ".pm", ".r", ".jl",
                   ".ex", ".exs", ".nim", ".cr", ".ps1", ".tcl", ".coffee"})
_SLASH = frozenset({".java", ".kt", ".kts", ".scala", ".groovy", ".go", ".rs", ".js", ".jsx", ".mjs",
                    ".cjs", ".ts", ".tsx", ".mts", ".cts", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
                    ".hh", ".hxx", ".cs", ".swift", ".dart", ".m", ".mm", ".sol", ".zig", ".proto",
                    ".php"})
_DASH = frozenset({".lua", ".sql", ".pls", ".pks", ".pkb", ".pck", ".plsql", ".hs"})
_BLOCK_COMMENTS = _SLASH - {".zig"} | {".sql", ".pls", ".pks", ".pkb", ".pck", ".plsql"}

def comment_markers(path: str | None) -> tuple[tuple[str, ...], bool] | None:
    """A file's line-comment openers and whether it has `/* */` block comments, or None when its comment
    syntax is not known."""
    ext = PurePosixPath(path).suffix.lower() if path else ""
    if ext in _HASH:
        return ("#",), False
    if ext == ".php":
        return ("//", "#"), True
    if ext in _SLASH:
        return ("//",), ext in _BLOCK_COMMENTS
    if ext in _DASH:
        return ("--",), ext in _BLOCK_COMMENTS
    return None


_MIN_LINES = 2
"""A comment block this many lines long explains, marker word or not."""
_MIN_WORDS = 12
"""... as does one with this many words."""
_MARKER = re.compile(r"(WHY|NOTE|HACK|SAFETY|IMPORTANT|FIXME|XXX|TODO|WARNING|CAUTION)\b", re.IGNORECASE)
_PRAGMA = re.compile(
    r"(type:|noqa|pragma\b|pylint:|fmt:|isort:|mypy:|pyright:|eslint|prettier-ignore|tslint:|"
    r"istanbul |c8 |@ts-|go:|\+build|nolint|NOSONAR|clang-format|rubocop:|phpcs:|cspell:|nosec|"
    r"#(end)?region\b)", re.IGNORECASE)
_CODE = re.compile(
    r"[;{}]$|^(return|import|from \S+ import|def|class|raise|throw|yield|await|var|let|const|func|fn)\s"
    r"|^[\w.\[\]'\"]+\s*[-+*/|&]?=\s*\S|^[\w.]+\(.*\)$|^@\w")
_TRIPLE = ('"""', "'''")


@dataclass(frozen=True)
class Block:
    """One explaining comment block: where it starts in the source, and its text."""

    offset: int  # 0-based line of the source the block starts on
    text: str  # the comment words, markers and comment tokens stripped, lines joined by a space


def blocks(source: str, path: str | None) -> list[Block]:
    """The explaining comment blocks of `source` (a function's stored body; its first line is the
    declaration), in source order. A file type whose comment syntax isn't known gives none."""
    ext = PurePosixPath(path).suffix.lower() if path else ""
    if ext in _HASH:
        prefixes: tuple[str, ...] = ("#",)
    elif ext == ".php":
        prefixes = ("//", "#")
    elif ext in _SLASH:
        prefixes = ("//",)
    elif ext in _DASH:
        prefixes = ("--",)
    else:
        return []
    starred = ext in _BLOCK_COMMENTS
    python = ext in (".py", ".pyi", ".pyw")
    out: list[Block] = []
    run: list[tuple[int, str]] = []  # (line, text) of the comment run being read
    in_star = in_string = False
    quote = ""
    for i, raw in enumerate(source.split("\n")):  # numbered as the file's lines are (see explore.Disk)
        line = raw.strip()
        if python and in_string:
            if quote in line:
                in_string = False
            continue
        text = None
        if in_star:
            end = line.find("*/")
            text = (line if end < 0 else line[:end]).lstrip("*").strip()
            in_star = end < 0
        elif starred and line.startswith("/*"):
            body = line[2:].lstrip("*")
            end = body.find("*/")
            text = (body if end < 0 else body[:end]).strip()
            in_star = end < 0
        else:
            for p in prefixes:
                if line.startswith(p):
                    text = line[len(p):].lstrip(p[-1] + "!/").strip()
                    break
        if text is None:
            _close(run, out)
            run = []
            if python and i > 0:
                in_string, quote = _opens_string(line)
            continue
        if i == 0:
            continue  # the declaration's own line
        run.append((i, text))
    _close(run, out)
    return out


def _close(run: list[tuple[int, str]], out: list[Block]) -> None:
    lines = [(i, t) for i, t in run if t and not _PRAGMA.match(t)]
    if not lines:
        return
    words = sum(len(t.split()) for _i, t in lines)
    marker = any(_MARKER.match(t) for _i, t in lines)
    if not (marker or len(lines) >= _MIN_LINES or words >= _MIN_WORDS):
        return
    if 2 * sum(1 for _i, t in lines if _CODE.search(t)) > len(lines):
        return  # commented-out code, not an explanation
    out.append(Block(lines[0][0], " ".join(t for _i, t in lines)))


def _opens_string(line: str) -> tuple[bool, str]:
    """Whether a Python line leaves a triple-quoted string open, and its quote: a `#` line inside a
    docstring or a multi-line string is text, not a comment. The line is read left to right as Python
    reads it: each string is skipped whole, so a `#` inside one (a docstring `The #1 item.`) starts no
    comment, and a quote inside a trailing `#` comment opens no string."""
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c == "#":
            break
        if c in "\"'":
            if line[i:i + 3] in _TRIPLE:
                end = line.find(line[i:i + 3], i + 3)
                if end < 0:
                    return True, line[i:i + 3]
                i = end + 3
                continue
            i += 1
            while i < n and line[i] != c:  # a one-line string, to its closing quote
                i += 2 if line[i] == "\\" else 1
        i += 1
    return False, ""


def best(found: list[Block], words: list[str]) -> tuple[Block | None, list[str]]:
    """The block sharing the most of `words` (lower-case word stems), and the words it shares; ties
    go to the block whose shared words are longer (rarer), then to the first."""
    top, top_words, top_key = None, [], (0, 0)
    for b in found:
        low = b.text.lower()
        hit = [w for w in words if w in low]
        key = (len(hit), sum(len(w) for w in hit))
        if hit and key > top_key:
            top, top_words, top_key = b, hit, key
    return top, top_words


def quote(b: Block, start: int | None, width: int = 100) -> str:
    """The block as a reason a match is shown: its first line number (the function's `start` + its
    offset) and its text cut to `width` characters at a word, as in `comment L535: Facilitate
    relative 'Location' headers, ...`."""
    text = b.text if len(b.text) <= width else b.text[:width].rsplit(" ", 1)[0] + " …"
    where = f"L{start + b.offset}" if isinstance(start, int) else "in the body"
    return f"comment {where}: {text}"
