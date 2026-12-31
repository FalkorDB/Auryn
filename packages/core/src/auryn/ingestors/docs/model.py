"""The parsed-document data model, and how sections are built. `file_parser.parse_source` (Markdown,
through pyromark) produces these; `build.build_graph` turns them into graph nodes/edges. Plain frozen dataclasses (not graph objects), so the
parsers are testable without a graph."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from operator import itemgetter


@dataclass(frozen=True)
class Section:
    """One heading and the text under it, up to the next heading of any level. `anchor` is the
    GitHub-style fragment (`## Setup` -> `setup`), de-duplicated within the file the way GitHub does
    (`setup`, `setup-1`, ...). `code_spans` and `links` are what the section names: the raw text of
    its inline code spans and the targets of its links, both as written -- the `docs` stitch resolves
    them against the code graph."""

    level: int
    title: str
    anchor: str
    key: str  # the id fragment: `anchor`, or `_` (de-duplicated) when the anchor is empty
    line_start: int
    line_end: int
    text: str
    code_spans: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    imports: tuple[str, ...] = ()  # names imported by the code blocks under the heading (`pkg.mod.Name`)


@dataclass(frozen=True)
class ParsedDoc:
    """A whole document. `preamble` is the text before the first heading (a README's intro, or the
    entire file when it has no heading), starting at line `preamble_line` (0 when there is none);
    `preamble_code_spans`/`preamble_links` are what it names."""

    title: str = ""
    preamble: str = ""
    preamble_line: int = 0
    sections: tuple[Section, ...] = ()
    preamble_code_spans: tuple[str, ...] = ()
    preamble_links: tuple[str, ...] = ()
    preamble_imports: tuple[str, ...] = ()


def build_sections(lines: list[str], headings: list[tuple[int, int, str]], anchor_of: Callable[[str], str],
                   names: list[tuple[int, str]], links: list[tuple[int, str]],
                   imports: Callable[[int, int], tuple[str, ...]] | None = None) -> tuple[Section, ...]:
    """The Section of each heading -- its first line (0-based), level and title -- over the document's
    `lines`. A section runs to the line before the next heading, so every line belongs to exactly one
    section or to the preamble; its text ends at its last non-blank line. `anchor_of` gives a title's
    anchor (de-duplicated here), and `names`/`links` are what the document names, each with its line;
    `imports(first, next)` gives the names imported by the code blocks in a line range."""
    seen: dict[str, int] = {}
    sections: list[Section] = []
    for i, (first, level, title) in enumerate(headings):
        nxt = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
        last = _last_text_line(lines, first, nxt)
        anchor = anchor_of(title)
        key = _unique(anchor or "_", seen)
        sections.append(Section(
            level=level,
            title=title,
            anchor=key if anchor else "",
            key=key,
            line_start=first + 1,
            line_end=last + 1,
            text="\n".join(lines[first:last + 1]),
            code_spans=between(names, first, nxt),
            links=between(links, first, nxt),
            imports=imports(first, nxt) if imports else (),
        ))
    return tuple(sections)


def on_lines(found: list[tuple], first: int, nxt: int) -> list[tuple]:
    """The entries of `found` on lines `[first, nxt)`. Each entry starts with its line, and they are in document
    order, so the range is looked up: a document may have as many headings as entries."""
    start = bisect_left(found, first, key=itemgetter(0))
    return found[start:bisect_left(found, nxt, start, key=itemgetter(0))]


def between(found: list[tuple[int, str]], first: int, nxt: int) -> tuple[str, ...]:
    """The names found on lines `[first, nxt)`, de-duplicated in document order."""
    return tuple(dict.fromkeys(name for _line, name in on_lines(found, first, nxt)))


def _unique(slug: str, seen: dict[str, int]) -> str:
    """The anchor de-duplicated the way GitHub and docutils both do it: the second `setup` is `setup-1`,
    the third `setup-2`."""
    if slug not in seen:
        seen[slug] = 0
        return slug
    while True:
        seen[slug] += 1
        candidate = f"{slug}-{seen[slug]}"
        if candidate not in seen:
            seen[candidate] = 0
            return candidate


def _last_text_line(lines: list[str], first: int, nxt: int) -> int:
    """The last non-blank line of `[first, nxt)`, or `first` when the section is only its heading."""
    for k in range(nxt - 1, first, -1):
        if lines[k].strip():
            return k
    return first
