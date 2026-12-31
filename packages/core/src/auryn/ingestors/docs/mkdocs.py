"""MkDocs' indented notes and tabs, read as the prose MkDocs renders them (dedent_mkdocs). The Markdown
parser reads every document through it."""

from __future__ import annotations

import re

# MkDocs notes and tabs (`!!! note "Title"`, `??? note`, `???+ note`, `=== "Tab"`, `===+ "Tab"`,
# `===! "Tab"`; Python-Markdown's admonition and pymdownx's details and tabbed extensions): a marker line,
# then a body indented four spaces, which MkDocs renders as prose, not as an indented code block.
_MKDOCS_MARKER = re.compile(r"^( *)(?:!!!|\?\?\?\+?|===[!+]?)[ \t]+\S")
_MKDOCS_TITLE = re.compile(r"\"([^\"]*)\"\s*$")
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def dedent_mkdocs(lines: list[str]) -> list[str]:
    """The lines with each MkDocs note or tab body moved left by four spaces per enclosing marker, and
    each marker line replaced by its quoted title (or blanked): the Markdown MkDocs renders. Lines inside
    a fenced code block are moved with their note but never read as markers. Same number of lines."""
    out: list[str] = []
    markers: list[int] = []  # the indent of each enclosing marker, outermost first
    fence: str | None = None
    for line in lines:
        if line.strip():
            indent = len(line) - len(line.lstrip(" "))
            while markers and indent < markers[-1] + 4:
                markers.pop()
        cut = 4 * len(markers)
        moved = line[min(cut, len(line) - len(line.lstrip(" "))):]
        if fence is not None:
            f = _FENCE.match(moved)
            if f and f.group(1)[0] == fence[0] and len(f.group(1)) >= len(fence) and not moved.strip(" `~"):
                fence = None
            out.append(moved)
            continue
        f = _FENCE.match(moved)
        if f:
            fence = f.group(1)
            out.append(moved)
            continue
        m = _MKDOCS_MARKER.match(line)
        if m:
            markers.append(len(m.group(1)))
            t = _MKDOCS_TITLE.search(line)
            # The title stays at the marker's indent: a marker inside a list item must not end the list.
            out.append(moved[: len(moved) - len(moved.lstrip(" "))] + t.group(1) if t else "")
            continue
        out.append(moved)
    return out
