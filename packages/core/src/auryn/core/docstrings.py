"""Capture the documentation comment attached to a declaration, uniformly across engines.

Two extraction entry points feed one cleaner:

- `leading_comment(node, source)` for tree-sitter engines: a declaration's doc comment is
  the run of comment nodes immediately preceding it (its previous *named* siblings) -- a
  language-agnostic fact of every C-family / Go / Rust / ... grammar. tree-sitter attaches
  such comments as siblings of the declaration, never as children, so they never fall inside
  the node's own byte span (its `source` property); this walks back to them.
- `leading_comment_from_source(text, top_line)` for parsers that discard comments (Python's
  `ast`, for a declaration without a docstring; PL/SQL): re-reads the source text directly above
  the declaration's first line. (C#'s Roslyn nodes take the doc the tree-sitter pass reads.)

Both return text run through `clean_comment`, which strips the comment markers so the stored
`doc` is the prose a human wrote -- the cleanest input to an embedding, not marker noise.

`doc` is a shared node property (see docs/graph-model.md): ingestors store the doc comment of
each Function/Method/Class/Struct/Interface/... here -- the leading comment, or the docstring in a
language that has one (Python, Julia), which is a string, not a comment, and is cleaned by its own
rule. It is the natural-language half of the `doc + source` document the embedding layer embeds.
"""

from __future__ import annotations

import textwrap

# Line-comment markers, longest-first so `///` wins over `//`. Covers every language this
# project ingests: C-family/Go/Rust/TS `//` (+ Rust/C# doc `///`, Rust inner `//!`),
# Python/PHP/Ruby `#`, SQL/PL-SQL `--`.
_LINE_MARKERS = ("///", "//!", "//", "#", "--")


def clean_comment(raw: str) -> str:
    """Strip comment markers from a raw comment span, returning the prose within.

    Handles the line-comment tokens in `_LINE_MARKERS` and block comments (`/* ... */`, with
    per-line leading `*` continuation). Runs of blank lines are collapsed and leading/trailing
    blanks dropped. Marker matching is anchored to each (whitespace-stripped) line start, so an
    in-prose `--` or `*` is never touched.

    Indentation after the marker is kept, less the one space that follows a marker and any
    indentation every line shares (Go's `CommentGroup.Text` does the same): Go, rustdoc, KDoc and
    Markdown mark a code example by indenting it, and `core.doclinks` must see it as code. Text on
    the `/*` line itself starts at no comparable column, so it counts for no shared indentation (the
    rule `inspect.cleandoc` applies to a docstring's first line)."""
    text = raw.strip()
    opener_text = False
    if text.startswith("/*"):
        text = text[2:]
        if text.endswith("*/"):
            text = text[:-2]
        opener_text = bool(text.split("\n", 1)[0].lstrip("*").strip())
    stripped_lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        body = line.rstrip()
        for marker in _LINE_MARKERS:
            if s.startswith(marker):
                body = _after_marker(s[len(marker):])
                break
        else:
            if s.endswith("*/"):
                body = body[:-2].rstrip()
                s = s[:-2].rstrip()
            if s.startswith("*") and not s.startswith("*/"):
                body = _after_marker(s[1:])
        stripped_lines.append(body)
    if opener_text:
        stripped_lines = [stripped_lines[0].lstrip(), *_dedent(stripped_lines[1:])]
    else:
        stripped_lines = _dedent(stripped_lines)

    # Collapse consecutive blanks, then trim blank ends.
    collapsed: list[str] = []
    for s in stripped_lines:
        if s or (collapsed and collapsed[-1]):
            collapsed.append(s)
    while collapsed and not collapsed[-1]:
        collapsed.pop()
    while collapsed and not collapsed[0]:
        collapsed.pop(0)
    return "\n".join(collapsed)


def _after_marker(rest: str) -> str:
    """A line's text after its comment marker: one separating space dropped, deeper indentation kept."""
    rest = rest.rstrip()
    return rest[1:] if rest.startswith(" ") else rest


def _dedent(lines: list[str]) -> list[str]:
    """`lines` less the leading whitespace every non-blank one shares; blank lines become ""."""
    return textwrap.dedent("\n".join(lines)).split("\n") if lines else lines


def leading_comment(node, source: bytes) -> str:
    """The documentation comment immediately preceding a tree-sitter `node`, cleaned, or "".

    Walks `node`'s previous named siblings while each is a comment node (its `type` contains
    "comment" -- covers grammars that name them `comment`, `line_comment`, or `block_comment`)
    and is vertically adjacent to what follows it. A blank line between the comment and the
    declaration means it is not a doc comment, so the walk stops there. Stacked `//` line
    comments (each its own node in most grammars) are collected together as one block, in
    source order.

    Newline-robust: some grammars (e.g. tree-sitter-rust) include a line comment's trailing
    newline in its byte span, which pushes `end_point` onto the next row. Trusting `end_point`
    then both (a) mis-measures the blank-line gap (off-by-one -> a detached comment wrongly
    attaches) and (b) leaves a stray blank between stacked comments after the join. So each
    span is `rstrip`ped of trailing newlines and adjacency is measured from the comment's real
    last *content* row (derived from its text), not `end_point`. This is a no-op for grammars
    whose comment spans exclude the newline (Go, C, Java, ...)."""
    texts: list[str] = []
    cur_start_row = node.start_point[0]
    cur = node
    while True:
        prev = cur.prev_named_sibling
        if prev is None or "comment" not in prev.type or _trails_code(prev):
            break
        text = source[prev.start_byte : prev.end_byte].decode("utf-8", "replace").rstrip("\n")
        content_end_row = prev.start_point[0] + text.count("\n")
        if cur_start_row - content_end_row > 1:  # blank line between -> not attached
            break
        texts.append(text)
        cur = prev
        cur_start_row = prev.start_point[0]
    if not texts:
        return ""
    texts.reverse()
    return clean_comment("\n".join(texts))


def _trails_code(comment) -> bool:
    """Whether a comment starts on the line where the code before it ends (`int count; // items`): it
    belongs to that code, not to the declaration below it."""
    before = comment.prev_named_sibling
    if before is None or "comment" in before.type:
        return False
    end_row, end_col = before.end_point
    return (end_row - 1 if end_col == 0 else end_row) == comment.start_point[0]  # a span that ends in "\n"


def leading_comment_from_source(
    text: str, top_line: int, prefixes: tuple[str, ...] = ("#",), lines: list[str] | None = None
) -> str:
    """The line-comment block directly above line `top_line` (1-based) in `text`, cleaned, or "".

    For parsers that drop comments: Python (`prefixes=("#",)`, the default) and PL/SQL
    (`prefixes=("--",)`). Walks upward from the line just above `top_line`, collecting contiguous
    lines whose first non-space characters match a prefix; stops at the first blank or non-comment
    line, so only an adjacent block attaches -- matching the tree-sitter rule. `top_line` should be
    the declaration's *first* line, i.e. above any decorators/attributes (a leading comment sits
    above those).

    `lines` lets a caller pass `text.splitlines()` computed once and reuse it across many calls on
    the same file -- splitting per call is O(file), which is quadratic over a file's declarations
    (a pathological cost on large generated modules). When omitted it's split here, unchanged."""
    if lines is None:
        lines = text.splitlines()
    collected: list[str] = []
    i = top_line - 2  # 0-based index of the line directly above the declaration
    while i >= 0:
        stripped = lines[i].strip()
        if stripped and any(stripped.startswith(p) for p in prefixes):
            collected.append(lines[i])
            i -= 1
        else:
            break
    if not collected:
        return ""
    collected.reverse()
    return clean_comment("\n".join(collected))
