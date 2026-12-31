"""Parse one Markdown document into the model (ADR 0009) with pulldown-cmark (`pyromark`), the CommonMark
parser rustdoc uses.

What the graph takes from the parse:
- YAML front matter: a `---` first line up to the next `---`/`...` line. Only `title:` is kept.
- Headings, ATX (`#` to `######`) and setext (text underlined with `===` or `---`), wherever CommonMark
  finds one: never inside a code block, an HTML block or a comment.
- Inline code spans, a span broken over two lines included. Nothing inside a code block (fenced or
  indented), an HTML block or a comment is a span.
- Link destinations, where the link is used: inline `[text](target)` and the reference forms (`[text][id]`,
  `[id][]`, `[id]`) through their `[id]: target` definition. Images are not links.
- Imports in fenced code blocks (Python `from pkg.mod import Name`, `import pkg.mod`; JavaScript/TypeScript
  `import { Name } from "..."`): an example that imports a symbol names exactly that symbol, and a JS one
  names it in the module it imports from.

MkDocs syntax CommonMark does not know (Material's notes `!!! note`, collapsible `??? note` and content
tabs `=== "Tab"`) holds Markdown indented four spaces under a marker line. A pre-pass dedents those bodies
on a copy with the same lines, as MkDocs renders them, so they read as prose and not as indented code.

A section runs from its heading to the line before the next heading of any level, so every line belongs
to exactly one section, or to the preamble before the first heading.
"""

from __future__ import annotations

import bisect
import itertools
import re

from auryn.ingestors.docs.mkdocs import dedent_mkdocs
from auryn.ingestors.docs.model import ParsedDoc, between, build_sections, on_lines

# A line of YAML front matter: a `key:` (plain or quoted, `"og:image":`), a list item, an indented
# continuation, the closing bracket of a flow list or map, or a comment. A key may hold spaces, and spaces may
# follow it: `*+` keeps a long run of them from being tried both ways.
_YAML_KEY = re.compile(r"""^("[^"]*"|'[^']*'|[\w$][\w .$-]*+)[ \t]*+:(\s|$)""")
_YAML_LINE = re.compile(r"""^([ \t]|-(\s|$)|#|[\]}])""")
# A value written on the lines under its key: `title: >`, `title: |-`.
_YAML_BLOCK = re.compile(r"^[>|][-+0-9]*(\s+#.*)?$")
_ATX_HEADING = re.compile(r"^#{1,6}(\s|$)")
_SLUG_DROP = re.compile(r"[^\w\- ]")

# The pulldown-cmark link kinds that come from `[...]` syntax (an `<https://...>` autolink names a URL).
_LINK_KINDS = frozenset({"Inline", "Reference", "ReferenceUnknown", "Collapsed", "CollapsedUnknown",
                         "Shortcut", "ShortcutUnknown"})


def parse_source(data: bytes | str) -> ParsedDoc:
    import pyromark

    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    text = text.removeprefix("\ufeff")  # a byte order mark, which is no part of the first line
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start, title = _front_matter(lines)
    parsed = [""] * start + dedent_mkdocs(lines[start:])
    starts = [0]  # the byte offset of each line: pulldown-cmark's ranges count UTF-8 bytes
    for line in parsed[:-1]:
        starts.append(starts[-1] + len(line.encode()) + 1)

    def line_of(offset: int) -> int:
        return bisect.bisect_right(starts, offset) - 1

    headings: list[tuple[int, int, str]] = []  # (first line, level, rendered title)
    spans: list[tuple[int, str]] = []
    links: list[tuple[int, str]] = []
    blocks: list[tuple[int, str, list[str]]] = []  # fenced code: (fence line, info word, body lines)
    heading: list | None = None  # [first line, level, text parts] while inside a heading
    block: list | None = None  # [fence line, info word, text parts] while inside a fenced block
    events = pyromark.events_with_range(
        "\n".join(parsed), options=pyromark.Options.ENABLE_TABLES | pyromark.Options.ENABLE_FOOTNOTES
        | pyromark.Options.ENABLE_STRIKETHROUGH | pyromark.Options.ENABLE_TASKLISTS)
    for event, span in events:
        if not isinstance(event, dict):
            if heading is not None and event in ("SoftBreak", "HardBreak"):
                heading[2].append(" ")
            continue
        if "Start" in event:
            tag = event["Start"]
            if not isinstance(tag, dict):
                continue
            if "Heading" in tag:
                heading = [line_of(span["start"]), int(tag["Heading"]["level"][1:]), []]
            elif "Link" in tag and tag["Link"]["link_type"] in _LINK_KINDS:
                target = tag["Link"]["dest_url"].strip("<>").strip()
                if target:
                    links.append((line_of(span["start"]), target))
            elif "CodeBlock" in tag and isinstance(tag["CodeBlock"], dict) and "Fenced" in tag["CodeBlock"]:
                info = (tag["CodeBlock"]["Fenced"].strip().split() or [""])[0].strip("{}.").lower()
                block = [line_of(span["start"]), info, []]
        elif "End" in event:
            tag = event["End"]
            if isinstance(tag, dict) and "Heading" in tag and heading is not None:
                headings.append((heading[0], heading[1], "".join(heading[2]).strip()))
                heading = None
            elif tag == "CodeBlock" and block is not None:
                blocks.append((block[0], block[1], "".join(block[2]).split("\n")))
                block = None
        elif "Code" in event:
            body = event["Code"].strip()
            if body:
                spans.append((line_of(span["start"]), body))
            if heading is not None:
                heading[2].append(event["Code"])
        elif "Text" in event:
            if block is not None:
                block[2].append(event["Text"])
            elif heading is not None:
                heading[2].append(event["Text"])

    # A heading's text is already as rendered (the Text and Code events): its anchor needs no markup removed.
    sections = build_sections(lines, headings, _slug, spans, links,
                              lambda first, nxt: _imports(blocks, first, nxt))

    pre_end = headings[0][0] if headings else len(lines)
    pre_first = next((k for k in range(start, pre_end) if lines[k].strip()), None)
    if not title:
        title = next((s.title for s in sections if s.level == 1), "")
    return ParsedDoc(
        title=title,
        preamble="\n".join(lines[start:pre_end]).strip(),
        preamble_line=pre_first + 1 if pre_first is not None else 0,
        sections=sections,
        preamble_code_spans=between(spans, start, pre_end),
        preamble_links=between(links, start, pre_end),
        preamble_imports=_imports(blocks, start, pre_end),
    )


def _slug(text: str) -> str:
    """GitHub's anchor for rendered heading text: lowercased, every character that is not a letter, digit,
    `_`, `-` or space dropped, and each space turned into `-` (`Option<T>` -> `optiont`)."""
    return _SLUG_DROP.sub("", text.strip().lower()).replace(" ", "-")


def _front_matter(lines: list[str]) -> tuple[int, str]:
    """The index of the first line after the front matter, and its `title:`; 0 and "" when there is none.
    A block is front matter only when it reads as YAML keys: a document may open with a `---` thematic
    break and a section, which the Markdown parser reads. When a blank line and then a `# ...` line come first,
    that is the section's heading, not a YAML comment; keys there are still front matter, as Hugo reads them."""
    if not lines or lines[0].strip() != "---":
        return 0, ""
    for j in range(1, len(lines)):
        if lines[j].strip() in ("---", "..."):
            body = [line for line in lines[1:j] if line.strip()]
            if body and not (any(_YAML_KEY.match(line) for line in body)
                             and all(_YAML_KEY.match(line) or _YAML_LINE.match(line) for line in body)):
                return 0, ""
            if body and not lines[1].strip() and _ATX_HEADING.match(body[0]):
                return 0, ""
            return j + 1, _title(lines[1:j])
    return 0, ""  # an unclosed `---` is a thematic break, not front matter


def _title(front: list[str]) -> str:
    """The `title:` among the lines of a front matter, "" when it has none. One written as a block (`title: >`)
    is the indented lines under it, on one line."""
    for k, line in enumerate(front):
        key = _YAML_KEY.match(line)
        if key and key[1].strip().strip("\"'") == "title":
            value = line[key.end():].strip(" \t")
            if _YAML_BLOCK.match(value):
                under = itertools.takewhile(lambda text: not text.strip() or text[0] in " \t", front[k + 1:])
                return " ".join(" ".join(under).split())
            return value.strip("\"'")
    return ""


_PY_INFO = frozenset({"python", "py", "python3", "pycon", "ipython", "pyi"})
_JS_INFO = frozenset({"js", "javascript", "jsx", "mjs", "cjs", "ts", "typescript", "tsx"})
_PY_FROM = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+(.+)$")
_PY_IMPORT = re.compile(r"^\s*import\s+([A-Za-z_][\w.]*(?:\s+as\s+\w+)?(?:\s*,\s*[A-Za-z_][\w.]*(?:\s+as\s+\w+)?)*)\s*$")
_JS_IMPORT = re.compile(r"""^\s*import\s+(?:type\s+)?(.+?)\s+from\s+['"]([^'"]+)['"]""")
# The start of a JS import whose `{ ... }` list may run over several lines (`import {`, `import X, {`).
_JS_IMPORT_OPEN = re.compile(r"^\s*import\s+(?:type\s+)?(?:[\w$]+\s*,\s*)?\{")
# A string, kept, or a comment: `// ...` or `/* ... */`, which may go on in the next line.
_JS_COMMENT = re.compile(r"""("[^"]*"|'[^']*'|`[^`]*`)|//.*|/\*.*?(\*/|$)""")
# Where a `/* ... */` starts or ends: not in a string, a `//` comment or a glob (`**/*.ts`).
_JS_COMMENT_MARK = re.compile(r"""(?:"[^"]*"|'[^']*'|`[^`]*`|//.*|\*\*/\*)|(/\*|\*/)""")
_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")
# A JS import from one of these is the project's own code: a relative path, or a path alias (`@/lib`,
# `~/lib`), which no npm package name can start with.
_JS_OWN_PATHS = (".", "/", "@/", "~/")


def _uncommented(line: str, inside: bool) -> tuple[str, bool]:
    """A line of JavaScript less its comments, and whether it ends in an open `/* ... */`. `inside`: it starts in
    one."""
    if inside:
        _comment, closed, line = line.partition("*/")
        if not closed:
            return "", True
    is_open = False

    def kept(m: re.Match) -> str:
        nonlocal is_open
        is_open = m[0].startswith("/*") and not m[2]
        return m[1] or " "

    line = _JS_COMMENT.sub(kept, line)
    return line, is_open


def _comment_goes_on(body: list[str]) -> list[bool]:
    """For each line of JavaScript, whether a `/*` left open above it is a comment that goes on there. It may be a
    glob or in a regular expression (`rm build/*`, `/[/*]/`), and is taken for one if from the line on another `/*`
    comes before the next `*/`, or none does. A line that is just `/*` always opens a comment, up to the next `*/`."""
    goes_on = [False] * (len(body) + 1)
    for i in range(len(body) - 1, -1, -1):
        mark = next((m[1] for m in _JS_COMMENT_MARK.finditer(body[i]) if m[1]), None)
        goes_on[i] = mark == "*/" if mark else goes_on[i + 1]
    start = None
    for i, line in enumerate(body):
        if start is not None and "*/" in line:
            goes_on[start + 1:i + 1] = [True] * (i - start)
            start = None
        elif start is None and line.strip() in ("/*", "/**"):
            start = i
    return goes_on


def _imports(blocks: list[tuple[int, str, list[str]]], first: int, nxt: int) -> tuple[str, ...]:
    """The names the fenced code blocks opening in lines `[first, nxt)` import, de-duplicated in order:
    Python `from pkg.mod import A, B as C` -> `pkg.mod.A`, `pkg.mod.B`; `import pkg.mod` -> `pkg.mod` (a
    single `import json` names a module, not this project's code, and is skipped); JavaScript/TypeScript
    `import { A, B as C } from "./mod"` -> `./mod::A`, `./mod::B`, its list on one line or several. The module
    is kept as written, since a JS module path is a file (resolved against the document, by the stitch).
    A JS import from a package (`from "react"`, not `./`, `../` or an alias like `@/`) names that package's
    code, not this project's, and is skipped, and so is one inside a comment. A block with no info string is
    read as either. Relative (`from . import x`) and star imports name nothing resolvable."""
    out: dict[str, None] = {}
    for _fence_line, info, code in on_lines(blocks, first, nxt):
        python = info in _PY_INFO or not info
        script = info in _JS_INFO or not info
        if not python and not script:
            continue
        body = [line[4:] if line.startswith((">>> ", "... ")) else line for line in code]
        k = 0
        inside = False  # an open `/* ... */`
        goes_on = _comment_goes_on(body) if script else []
        while k < len(body):
            written = body[k]
            line = written.split("#", 1)[0] if python else written
            k += 1
            m = _PY_FROM.match(line) if python else None
            if m:
                names = m.group(2)
                if "(" in names and ")" not in names:  # a parenthesised list across lines
                    listed = [names]
                    while k < len(body) and ")" not in listed[-1]:
                        listed.append(body[k].split("#", 1)[0])
                        k += 1
                    names = " ".join(listed)
                for part in names.strip().strip("()").split(","):
                    name = part.strip().split(" as ")[0].strip().strip("()")
                    if _IDENT.match(name):
                        out.setdefault(f"{m.group(1)}.{name}", None)
                continue
            m = _PY_IMPORT.match(line) if python else None
            if m:
                for part in m.group(1).split(","):
                    module = part.strip().split(" as ")[0].strip()
                    if "." in module:
                        out.setdefault(module, None)
                continue
            if script:  # one space between words: the import patterns backtrack over a long run of them
                line, inside = _uncommented(written, inside and goes_on[k - 1])
                line = " ".join(line.split())
            if script and _JS_IMPORT_OPEN.match(line) and "}" not in line:  # a list over several lines
                listed = [line]
                while k < len(body) and "}" not in listed[-1]:
                    text, inside = _uncommented(body[k], inside)
                    listed.append(text)
                    k += 1
                line = " ".join(listed)
                if k < len(body) and "from" not in line.rsplit("}", 1)[1]:  # `} from "./x"` on the next line
                    text, inside = _uncommented(body[k], inside)
                    line += " " + text
                    k += 1
            m = _JS_IMPORT.match(" ".join(line.split())) if script else None
            if m:
                clause = m.group(1).strip()
                if "{" not in clause or not m.group(2).startswith(_JS_OWN_PATHS):
                    continue
                # Only `{ name }` is the name the module exports; a default (`Button`) or namespace
                # (`* as ui`) import names a local alias of whatever the module exports.
                for part in clause[clause.index("{") + 1:].split("}", 1)[0].split(","):
                    name = part.strip().split(" as ")[0].strip()
                    if name.startswith("type "):
                        name = name[5:].strip()
                    if _IDENT.match(name):
                        out.setdefault(f"{m.group(2)}::{name}", None)
    return tuple(out)
