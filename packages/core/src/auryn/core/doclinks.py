"""Read the links to code inside a doc comment, with each language's standard doc parser (ADR 0009).

A doc comment names code in its own language's syntax. Each syntax has a standard parser; this module
runs it and keeps only what that language's doc tool would turn into a link:

| `standard`   | Languages | Parser              | Links                                                                    |
|--------------|-----------|---------------------|--------------------------------------------------------------------------|
| `javadoc`    | Java      | tree-sitter-javadoc | `{@link X}`, `{@linkplain X}`, `@see X`, `@throws X`, `@exception X`     |
| `jsdoc`      | JS, TS    | tree-sitter-jsdoc   | `{@link X}`, `{@linkcode X}`, `{@linkplain X}`, `@see X`                 |
| `xmldoc`     | C#        | Python's expat      | `cref` of `see`, `seealso`, `exception`, `permission`, `inheritdoc` tags |
| `kdoc`       | Kotlin    | pyromark            | `[X]`, `[label][X]`, `@see X`, `@throws X`, `@exception X`, `@sample X`  |
| `rustdoc`    | Rust      | pyromark            | `[X]`, `[label][X]`, `[label](path::X)`                                  |
| `godoc`      | Go        | pyromark            | `[Name]`, `[pkg.Name]`, `[*T]`                                           |
| `docc`       | Swift     | pyromark            | ` ``Symbol`` ` (two or more backticks)                                   |
| `documenter` | Julia     | pyromark            | `` [`f`](@ref) ``, `[label](@ref Target)`                                |
| `pydoc`      | Python    | pyromark + docutils | `[label][pkg.X]` (MkDocs autorefs), `:class:` and the other Sphinx roles |

pyromark is pulldown-cmark, the Markdown parser rustdoc uses.

Input is the cleaned `doc` every ingestor already stores (`core.docstrings`: comment markers stripped).
Output is each link's target as the doc wrote it, minus what only decorates it: generics, rustdoc's
`struct@`, DocC's `(_:)`, C#'s `T:` id prefix, Sphinx's `~` and the backticks around a name; a Rust macro
keeps its `!`. Separators stay (`.`, `#`, `::`, `/`): the `docs` stitch splits on them and resolves the
target from the documented symbol's own scope outward.
A parameter list stays only where it picks one overload, in javadoc and C# crefs (`Foo#bar(int,String)`,
one type per parameter, names dropped); `signature_key` reduces it, and a method id's signature, to the
same comparable form.

No parser is required to import this module: each is imported on first use, and a missing one makes
that standard return no links (the ingestor still stores `doc`). docutils keeps process-wide tables, so
every docutils parse holds `DOCUTILS_LOCK`.
"""

from __future__ import annotations

import copy
import importlib
import re
import threading
import xml.parsers.expat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cache
from types import SimpleNamespace

__all__ = ["DOCUTILS_LOCK", "DocLink", "STANDARDS", "dedent_mkdocs", "doc_links", "doc_links_property", "doc_properties",
           "link_targets", "signature_key"]


@dataclass(frozen=True, slots=True)
class DocLink:
    """One link to code in a doc comment: `target` normalized for lookup (`Foo#bar`, `pkg.Name`,
    `crate::a::B`), `kind` the syntax that made it (`link`, `see`, `throws`, `sample`, `ref`, `role`,
    `cref`, `symbol`) and `line` its 0-based line in the doc text."""

    target: str
    kind: str
    line: int


def doc_links(doc: str, standard: str) -> list[DocLink]:
    """Every link to code in `doc` (a cleaned doc comment) under `standard`, in text order.
    An unknown standard, an empty doc, or a parser that is not installed gives `[]`."""
    reader = _READERS.get(standard)
    if reader is None or not doc or not _may_link(doc, standard):
        return []
    try:
        links = reader(doc)
    except ImportError:
        return []
    return [link for link in links if link.target]


def link_targets(doc: str, standard: str) -> list[str]:
    """The distinct targets of `doc_links(doc, standard)`, first occurrence first: what an ingestor
    stores as the node's `doc_links` property."""
    return list(dict.fromkeys(link.target for link in doc_links(doc, standard)))


def doc_links_property(doc: str | None, standard: str) -> list[str] | None:
    """The `doc_links` node property for a declaration whose cleaned doc comment is `doc`: its link
    targets, or None when it has none -- so a re-emitted node drops a stale list instead of keeping it
    (graph writes merge properties, and a null removes one)."""
    return link_targets(doc or "", standard) or None


def doc_properties(doc: str | None, standard: str) -> dict[str, object]:
    """The `doc` and `doc_links` node properties of a declaration whose cleaned doc comment is `doc`,
    for an ingestor to spread into the node's properties."""
    return {"doc": doc, "doc_links": doc_links_property(doc, standard)}


# A doc can only link if it has the standard's link marker. Skipping the parser otherwise is what keeps
# this cheap: most doc comments have no link at all. `{@link` also opens `{@linkplain` and `{@linkcode`.
_MARKERS = {
    "javadoc": ("{@link", "@see", "@throws", "@exception"), "jsdoc": ("{@link", "@see"), "xmldoc": ("cref",),
    "kdoc": ("[", "@see", "@throws", "@exception", "@sample"), "rustdoc": ("[",), "godoc": ("[",),
    "docc": ("``",), "documenter": ("@ref",), "pydoc": ("[", ":`"),
}


def _may_link(doc: str, standard: str) -> bool:
    return any(m in doc for m in _MARKERS[standard])


# --------------------------------------------------------------------------- target normalization

_GENERIC = re.compile(r"<[^<>]*>")
_SPACES = re.compile(r"\s+")


def _strip_generics(text: str) -> str:
    while True:
        out = _GENERIC.sub("", text)
        if out == text:
            return out
        text = out


def _strip_call(text: str) -> str:
    """`Foo.bar(int, String)` -> `Foo.bar`; `macro!` -> `macro`."""
    paren = text.find("(")
    if paren > 0:
        text = text[:paren]
    return text.rstrip("!").strip()


def _with_params(text: str, param_type: Callable[[str], str]) -> str:
    """`Foo#bar(int count, String)` -> `Foo#bar(int,String)`: the name as `_strip_call` leaves it, then
    each parameter's type (`param_type` picks it out of the parameter as written). No list, no parens."""
    name = _strip_call(text)
    paren = text.find("(")
    if paren <= 0:
        return name
    close = text.rfind(")")
    inner = text[paren + 1:close if close > paren else len(text)]
    params = [param_type(_SPACES.sub(" ", p).strip()) for p in _split_params(inner)]
    return f"{name}({','.join(p for p in params if p)})"


def _split_params(inner: str) -> list[str]:
    """A parameter list split at its top-level commas (`Map<K, V>, int` is two parameters)."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(inner):
        if ch in "<([{":
            depth += 1
        elif ch in ">)]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(inner[start:i])
            start = i + 1
    out.append(inner[start:])
    return [p for p in out if p.strip()]


_PARAM_MODIFIERS = re.compile(r"^(?:(?:ref|out|in|params|this|scoped|readonly|final|vararg)\s+)+")
# C# writes a parameter type either way: `int` in source, `System.Int32` in a compiler cref.
_TYPE_ALIASES = {"int32": "int", "int64": "long", "int16": "short", "uint32": "uint", "uint64": "ulong",
                 "uint16": "ushort", "boolean": "bool", "single": "float"}


def signature_key(params: str) -> tuple[str, ...]:
    """A parameter list -- a doc link's (`Object, java.lang.reflect.Type`) or the one inside a method id
    (`object,typetoken<?>`) -- as comparable keys: per parameter, generics, modifiers (`ref`, `params`,
    `final`) and the package dropped, varargs as an array, lower case (`object`, `type`)."""
    keys = []
    for p in _split_params(params):
        p = _PARAM_MODIFIERS.sub("", _strip_generics(p).strip())
        p = (p.split() or [""])[0].replace("...", "[]").rstrip("?")
        p = p.rsplit(".", 1)[-1].lower()
        keys.append(_TYPE_ALIASES.get(p, p))
    return tuple(keys)


# --------------------------------------------------------------------------- tree-sitter doc grammars

@cache
def _ts_language(module: str):
    """The tree-sitter Language of the doc grammar `module`, or None when it is not installed."""
    try:
        import tree_sitter

        grammar = importlib.import_module(module)
    except ImportError:
        return None
    return tree_sitter.Language(grammar.language())


def _ts_tree(module: str, doc: str):
    """`doc` parsed as a block comment by the doc grammar `module` (a fresh Parser: callers may run in
    threads), or None when the grammar is not installed."""
    language = _ts_language(module)
    if language is None:
        return None
    import tree_sitter

    return tree_sitter.Parser(language).parse(_as_block_comment(doc))


def _as_block_comment(doc: str) -> bytes:
    """`doc` back inside `/** ... */`, one ` * ` per line, so line N of the doc is row N + 1."""
    return ("/**\n" + "\n".join(" * " + ln for ln in doc.split("\n")) + "\n */").encode()


def _walk(node) -> Iterable:
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _javadoc(doc: str) -> list[DocLink]:
    tree = _ts_tree("tree_sitter_javadoc", doc)
    out: list[DocLink] = []
    if tree is None:
        return out
    for n in _walk(tree.root_node):
        if n.type in ("link_tag", "see_tag"):
            ref = n.child_by_field_name("reference")
            if ref is None:  # `@see "text"` or `@see <a href=...>`: not code
                continue
            kind = "see" if n.type == "see_tag" else "link"
            out.append(DocLink(_javadoc_target(ref.text.decode()), kind, n.start_point[0] - 1))
        elif n.type == "throws_tag":
            typ = next((c for c in n.children if c.type == "type"), None)
            if typ is not None:
                out.append(DocLink(_javadoc_target(typ.text.decode()), "throws", n.start_point[0] - 1))
    return out


def _javadoc_target(ref: str) -> str:
    """`Foo#bar(java.util.List<String> items, int)` -> `Foo#bar(java.util.List,int)`: javadoc lets a
    parameter carry a name after its type; only the type picks the overload."""
    # A reference wrapped over two lines carries the comment's ` * ` continuation: drop it.
    ref = re.sub(r"\s*\n\s*\*?\s*", " ", ref).strip()
    return _with_params(_strip_generics(ref), lambda p: p.split(" ")[0]).replace(" ", "")


_JSDOC_LINK_TAGS = ("@link", "@linkcode", "@linkplain")


def _jsdoc(doc: str) -> list[DocLink]:
    tree = _ts_tree("tree_sitter_jsdoc", doc)
    out: list[DocLink] = []
    if tree is None:
        return out
    for n in _walk(tree.root_node):
        if n.type == "inline_tag":
            name = _child_text(n, "tag_name")
            desc = _child_text(n, "description")
            if name in _JSDOC_LINK_TAGS and desc:
                out.append(DocLink(_jsdoc_target(desc), "link", n.start_point[0] - 1))
        elif n.type == "tag" and _child_text(n, "tag_name") == "@see":
            desc = _child_text(n, "description")
            if desc and not desc.startswith("{"):
                out.append(DocLink(_jsdoc_target(desc), "see", n.start_point[0] - 1))
        # Where the grammar gives up (`@see {@link X}`, a `{@link}` that opens a line or follows
        # `@param x`), the tag survives as `{` + a `type` node `@link X` + `}`.
        for i, c in enumerate(n.children):
            if c.type == "type" and 0 < i < len(n.children) - 1 and n.children[i - 1].type == "{" \
                    and n.children[i + 1].type == "}":
                tag, _, rest = c.text.decode().partition(" ")
                if tag in _JSDOC_LINK_TAGS and rest.strip():
                    out.append(DocLink(_jsdoc_target(rest), "link", c.start_point[0] - 1))
    return out


def _child_text(node, typ: str) -> str:
    for c in node.children:
        if c.type == typ:
            return c.text.decode().strip()
    return ""


def _jsdoc_target(desc: str) -> str:
    """`{@link Foo.bar | label}`, `{@link Foo.bar label}`: the target is the text before `|` or a space.
    A URL is not code."""
    target = re.split(r"[\s|]", desc.strip(), maxsplit=1)[0]
    if "://" in target or target.startswith(("#", "/")):
        return ""
    return _strip_call(target.removeprefix("module:"))


# --------------------------------------------------------------------------- C# XML doc

_CREF_TAGS = frozenset({"see", "seealso", "exception", "inheritdoc", "permission"})
_CREF_ID = re.compile(r"^[NTFPMEO!]:")


def _xmldoc(doc: str) -> list[DocLink]:
    out: list[DocLink] = []
    parser = xml.parsers.expat.ParserCreate()

    def start(tag: str, attrs: dict[str, str]) -> None:
        cref = attrs.get("cref")
        if tag in _CREF_TAGS and cref:
            out.append(DocLink(_cref_target(cref), "cref", parser.CurrentLineNumber - 1))

    parser.StartElementHandler = start
    try:
        parser.Parse("<doc>" + doc + "</doc>", True)
    except xml.parsers.expat.ExpatError:
        pass  # broken XML: keep the links read before the break, as Roslyn does
    return out


def _cref_target(cref: str) -> str:
    """`T:System.Object` / `M:Foo.Bar(System.Int32)` / `List{T}.Add(ref T)` -> `System.Object`,
    `Foo.Bar(System.Int32)`, `List.Add(ref T)`. `!:` marks a cref the compiler could not resolve: still a
    name."""
    cref = _CREF_ID.sub("", cref.strip())
    cref = re.sub(r"\{[^{}]*\}", "", cref)
    cref = re.sub(r"`+\d+", "", cref)
    return _with_params(cref, lambda p: p)


# --------------------------------------------------------------------------- Markdown family (pyromark)

# What each language's own doc tool accepts inside brackets. pulldown-cmark's broken-link callback hands
# over every undefined `[text]`, exactly as rustdoc receives it; the tools keep only names like these.
_SPEC_NAME = {
    # go/doc/comment: [Name], [pkg.Name], [pkg.Name.Method], [*T], [import/path.Name]
    "godoc": re.compile(r"^\*?(?:[\w.-]+/)*[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){0,2}$"),
    # rustdoc intra-doc links: a path, optional disambiguator, optional () or ! (a macro: !, !(), ![], !{})
    "rustdoc": re.compile(r"^(?:(?:struct|enum|trait|union|mod|module|const|constant|fn|function|method|"
                          r"derive|type|value|macro|prim|primitive|field|variant|tymethod|static|tyalias)@)?"
                          r"(?:::)?[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*(?:\(\)|!(?:\(\)|\[\]|\{\})?)?$"),
    # KDoc: [Name], [Name.member], [`odd name`]
    "kdoc": re.compile(r"^[A-Za-z_`][\w`]*(?:\.[A-Za-z_`][\w`]*)*$"),
    # mkdocs-autorefs: an identifier path; [`name`][] may be a single name
    "pydoc": re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$"),
}
# The pulldown-cmark links whose destination rustdoc resolves as a path: inline and the three
# reference forms (`[x][r]`, `[x][]`, `[x]`, each with a `[...]: path` definition).
_RUST_DEST_LINKS = ("Inline", "Reference", "Collapsed", "Shortcut")
_RUST_DISAMBIGUATOR = re.compile(r"^\w+@")
_RUST_MACRO = re.compile(r"(.*?)!(?:\(\)|\[\]|\{\})?")
_KDOC_TAG = re.compile(r"^[ \t]*@(see|throws|exception|sample)[ \t]+([A-Za-z_`][\w.`]*)", re.M)


def _markdown_events(doc: str) -> tuple[list, list[dict]]:
    import pyromark

    broken: list[dict] = []
    events = list(pyromark.events_with_range(doc, options=pyromark.Options.ENABLE_TABLES,
                                             broken_link_callback=broken.append))
    return events, broken


def _line_of(raw: bytes, offset: int) -> int:
    return raw.count(b"\n", 0, offset)


def _link_starts(events: list, link_types: tuple[str, ...]) -> Iterable[tuple[dict, dict]]:
    """Each Markdown link whose type is one of `link_types`, with its byte range."""
    for ev, rng in events:
        start = ev.get("Start") if isinstance(ev, dict) else None
        if isinstance(start, dict) and "Link" in start and start["Link"]["link_type"] in link_types:
            yield start["Link"], rng


def _broken_links(raw: bytes, broken: list[dict], standard: str) -> list[DocLink]:
    """`[X]`, `[label][X]`, `[X][]` that no reference definition resolves (pulldown-cmark's broken
    links, which is how rustdoc finds intra-doc links), kept when the standard's name rule accepts
    them. `raw` is the text they were read from."""
    rule = _SPEC_NAME[standard]
    out: list[DocLink] = []
    for link in broken:
        written = link["reference"].strip()
        target = written if standard == "kdoc" else written.strip("`")
        if standard == "pydoc" and (link["link_type"] == "Shortcut"
                                    or ("." not in target and not written.startswith("`"))):
            continue  # autorefs reads `[x][]` and `[text][x]` only; a single name is written [`name`][]
        if standard == "godoc" and not _go_doc_link(raw, link["span"]["start"], link["span"]["end"], target):
            continue
        if standard == "rustdoc":
            target = _rust_path(target)
            if _rust_primitive(target):
                continue
        if target and rule.match(target):
            out.append(DocLink(_markdown_target(target, standard), "link", _line_of(raw, link["span"]["start"])))
    return out


def _go_doc_link(raw: bytes, start: int, end: int, target: str) -> bool:
    """Whether go/doc reads the brackets at `raw[start:end]` as a doc link. They must be set off by a
    space, punctuation or the start or end of the text on both sides, so `s[i]` and `map[ast.Expr]T` are
    code. An import path (`[encoding/json]`) names a package. A name with no dot must be exported
    (`[Name]`): go/doc also links `[pkg]` to an imported package, which a lower-case word in brackets
    can't be told from here."""
    before = raw[:start].decode("utf-8", "replace")[-1:]
    after = raw[end:end + 4].decode("utf-8", "ignore")[:1]
    if any(c.isalnum() or c == "_" for c in (before, after)):
        return False
    path = target.lstrip("*")
    name = path.rsplit("/", 1)[-1]
    return "/" in path or "." in name or name[:1].isupper()


def _rustdoc(doc: str) -> list[DocLink]:
    """rustdoc's intra-doc links: the broken links, plus a link whose destination is a code path, inline
    (`[text](crate::a::B)`) or through a reference definition (`[`set_len`]` with
    `[`set_len`]: BytesMut::set_len`)."""
    events, broken = _markdown_events(doc)
    raw = doc.encode()
    out = _broken_links(raw, broken, "rustdoc")
    for link, rng in _link_starts(events, _RUST_DEST_LINKS):
        target = _rust_path(link["dest_url"].strip("<>").strip("`"))
        if target and not _rust_primitive(target) and _SPEC_NAME["rustdoc"].match(target):
            out.append(DocLink(_markdown_target(target, "rustdoc"), "link", _line_of(raw, rng["start"])))
    out.sort(key=lambda link: link.line)
    return out


def _godoc(doc: str) -> list[DocLink]:
    """go/doc's links: the broken links, plus, since Go's doc syntax has no inline links, the `[Name]` of
    a `[Name](x)` that Markdown would read as one."""
    events, broken = _markdown_events(doc)
    raw = doc.encode()
    out = _broken_links(raw, broken, "godoc")
    for _, rng in _link_starts(events, ("Inline",)):
        source = raw[rng["start"]:rng["end"]]
        close = source.find(b"](")
        target = source[1:close].decode("utf-8", "replace").strip() if close > 0 else ""
        if (target and _SPEC_NAME["godoc"].match(target)
                and _go_doc_link(raw, rng["start"], rng["start"] + close + 1, target)):
            out.append(DocLink(_markdown_target(target, "godoc"), "link", _line_of(raw, rng["start"])))
    out.sort(key=lambda link: link.line)
    return out


def _rust_path(target: str) -> str:
    """rustdoc ignores generics and an `#anchor` on a path: `Vec<T>#method.push` -> `Vec`."""
    return _strip_generics(target).split("#", 1)[0].strip()


# MkDocs notes and tabs (`!!! note "Title"`, `??? note`, `???+ note`, `=== "Tab"`, `===+ "Tab"`,
# `===! "Tab"`; Python-Markdown's admonition and pymdownx's details and tabbed extensions): a marker line,
# then a body indented four spaces, which MkDocs renders as prose, not as an indented code block. The
# markdown plugin reads doc files through dedent_mkdocs too.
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


def _mkdocs_prose(doc: str) -> str:
    """The doc comment as MkDocs renders it (see dedent_mkdocs). Same lines out."""
    return "\n".join(dedent_mkdocs(doc.split("\n")))


# Google-style docstrings as griffe reads them (`griffe._internal.docstrings.google`; mkdocstrings' Python
# handler runs it before Markdown): a title line at column 0 after a blank line, then a block indented
# under it. A known title is a section; any other is an admonition (`Note:`, `Example:`).
_GOOGLE_TITLE = re.compile(r"^\w[\s\w-]*:(?:\s+\S.*)?\s*$")
# The sections griffe reads as items (`name: text`, continuation lines indented one more level).
_GOOGLE_ITEM_SECTIONS = frozenset({
    "args", "arguments", "params", "parameters", "keyword args", "keyword arguments", "other args",
    "other arguments", "other params", "other parameters", "type args", "type arguments", "type params",
    "type parameters", "raises", "exceptions", "returns", "yields", "receives", "attributes", "functions",
    "methods", "classes", "type aliases", "modules", "warns", "warnings",
})


def _google_sections(doc: str) -> str:
    """The block under a Google-style section or admonition title is prose, not an indented code block:
    dedent it as griffe does (an item's continuation lines join the item), so a link in `Args:` or
    `Attributes:` after a blank line is still read. A doctest in `Examples:` (`>>>` up to a blank line)
    is code and is blanked; fenced code is left alone. Same lines out."""
    lines = doc.split("\n")
    fenced = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip(" ").startswith("```"):
            fenced = not fenced
        elif (not fenced and _GOOGLE_TITLE.match(line) and (i == 0 or not lines[i - 1].strip())
              and i + 1 < len(lines) and lines[i + 1].strip() and lines[i + 1].startswith(" ")):
            kind = line.split(":", 1)[0].lower()
            end = _dedent_google_block(lines, i + 1, items=kind in _GOOGLE_ITEM_SECTIONS)
            if kind == "examples":
                _blank_doctests(lines, i + 1, end)
            i = end
            continue
        i += 1
    return "\n".join(lines)


def _dedent_google_block(lines: list[str], start: int, *, items: bool) -> int:
    """Dedent one Google-style section block in place, as griffe's `_read_block` (`items=False`) or
    `_read_block_items` does: the block runs while lines keep the first line's indent (or are blank).
    The index of the line after it is returned."""
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start
    while end < len(lines):
        line = lines[end]
        if not line.strip():
            lines[end] = ""
        elif items and line.startswith(" " * indent * 2):
            lines[end] = line[indent * 2:]
        elif items and line.startswith(" " * (indent + 1)):
            lines[end] = line.lstrip()
        elif line.startswith(" " * indent):
            lines[end] = line[indent:]
        else:
            break
        end += 1
    return end


def _blank_doctests(lines: list[str], start: int, end: int) -> None:
    """griffe's `Examples:` reader: a `>>>` line and the lines after it up to a blank line are a doctest
    (code), unless inside fenced code. Blanked in place."""
    doctest = fenced = False
    for k in range(start, end):
        line = lines[k]
        if not line.strip():
            doctest = False
        elif doctest:
            lines[k] = ""
        elif line.startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith(">>>"):
            doctest = True
            lines[k] = ""


# rustdoc resolves a bare primitive name to the primitive type (`[u32]`, `[str]`), never to a crate item of
# that name: such a link never points into the project, so it is not kept.
_RUST_PRIMITIVES = frozenset({
    "bool", "char", "str", "u8", "u16", "u32", "u64", "u128", "usize", "i8", "i16", "i32", "i64", "i128",
    "isize", "f16", "f32", "f64", "f128", "never", "unit", "tuple", "array", "slice", "pointer", "reference",
    "fn", "Self", "self",
})


def _rust_primitive(target: str) -> bool:
    return target.startswith(("prim@", "primitive@")) or \
        _strip_call(_RUST_DISAMBIGUATOR.sub("", target)) in _RUST_PRIMITIVES


def _markdown_target(target: str, standard: str) -> str:
    """A bracket link's target without what only decorates it: Go's `*` (`[*T]`), KDoc's backticks
    (`[`when`]`), rustdoc's disambiguator (`_rust_target`)."""
    if standard == "rustdoc":
        return _rust_target(target)
    if standard == "godoc":
        return target.lstrip("*")
    if standard == "kdoc":
        return target.replace("`", "")
    return target


def _rust_target(target: str) -> str:
    """A macro keeps its `!` (`seq!`, `seq![]`, `macro@seq`) and a function its `()` (`parse()`,
    `fn@parse`): rustdoc reads both as the kind of item, not a same-named module or type."""
    body = _RUST_DISAMBIGUATOR.sub("", target)
    bang = _RUST_MACRO.fullmatch(body)
    name = _strip_call(bang.group(1) if bang else body)
    if not name:
        return name
    if bang or target.startswith("macro@"):
        return f"{name}!"
    if body.endswith("()") or target.startswith(("fn@", "function@", "method@")):
        return f"{name}()"
    return name


def _kdoc(doc: str) -> list[DocLink]:
    events, broken = _markdown_events(doc)
    out = _broken_links(doc.encode(), broken, "kdoc")
    # Block tags name their target without brackets; Dokka links them (`@throws IOException`).
    prose = _without_code_blocks(doc, events)
    for m in _KDOC_TAG.finditer(prose):
        kind = {"exception": "throws"}.get(m.group(1), m.group(1))
        out.append(DocLink(m.group(2).replace("`", ""), kind, prose.count("\n", 0, m.start(2))))
    out.sort(key=lambda link: link.line)
    return out


def _without_code_blocks(doc: str, events: list) -> str:
    """`doc` with its code blocks, fenced or indented, blanked (same lines), so a tag inside an example
    is not read as a tag. `events` is the Markdown parse of `doc`."""
    raw = bytearray(doc.encode())
    for ev, rng in events:
        start = ev.get("Start") if isinstance(ev, dict) else None
        if isinstance(start, dict) and "CodeBlock" in start:
            raw[rng["start"]:rng["end"]] = bytes(b if b == 0x0A else 0x20 for b in raw[rng["start"]:rng["end"]])
    return raw.decode("utf-8", "replace")


def _docc(doc: str) -> list[DocLink]:
    """A code span opened with two or more backticks is a DocC symbol link (` ``Foo/bar(_:)`` `)."""
    events, _ = _markdown_events(doc)
    raw = doc.encode()
    out: list[DocLink] = []
    for ev, rng in events:
        if isinstance(ev, dict) and "Code" in ev and raw[rng["start"]:rng["start"] + 2] == b"``":
            out.append(DocLink(_docc_target(ev["Code"].strip()), "symbol", _line_of(raw, rng["start"])))
    return out


# A DocC disambiguation suffix: a symbol kind (`-swift.enum.case`, `-enum.case`, `-property`) or a hash.
_DOCC_DISAMBIGUATION = re.compile(r"-(?:[a-z]+(?:\.[a-z]+)*|[0-9a-z]{3,6})$")


def _docc_target(symbol: str) -> str:
    """`Foo/bar(_:)` -> `Foo/bar`; `Foo/init(name:)-3xyz` -> `Foo/init`; `Foo/red-enum.case` -> `Foo/red`."""
    parts = [_strip_call(_DOCC_DISAMBIGUATION.sub("", p)) for p in symbol.split("/")]
    return "/".join(p for p in parts if p)


_REF_WITH_TARGET = re.compile(r"\[[^\]\n]*\]\(\s*@ref\s+([^)\s]+)\s*\)")


def _documenter(doc: str) -> list[DocLink]:
    """Documenter's `@ref`: ``[`f`](@ref)`` links to the text; `[label](@ref Target)` to `Target`.
    CommonMark does not read the second form as a link (an unquoted title), Julia's Markdown does: it
    is matched in the text pulldown-cmark leaves outside code."""
    doc = _mkdocs_prose(doc)
    events, _ = _markdown_events(doc)
    raw = doc.encode()
    out: list[DocLink] = []
    prose = bytearray(raw)
    for ev, rng in events:
        start = ev.get("Start") if isinstance(ev, dict) else None
        if isinstance(ev, dict) and ("Code" in ev or (isinstance(start, dict) and "CodeBlock" in start)):
            prose[rng["start"]:rng["end"]] = b" " * (rng["end"] - rng["start"])
        if not (isinstance(start, dict) and "Link" in start) or start["Link"]["dest_url"] != "@ref":
            continue
        source = raw[rng["start"]:rng["end"]].decode("utf-8", "replace")
        target = start["Link"].get("title") or source.split("](", 1)[0].lstrip("[").strip().strip("`")
        if target and not target.startswith("#"):
            out.append(DocLink(_strip_call(target), "ref", _line_of(raw, rng["start"])))
    for m in _REF_WITH_TARGET.finditer(prose.decode("utf-8", "replace")):
        out.append(DocLink(_strip_call(m.group(1).strip("`")), "ref", doc.count("\n", 0, m.start())))
    out.sort(key=lambda link: link.line)
    return out


# --------------------------------------------------------------------------- Python docstrings

# The Python domain's roles (Sphinx `sphinx.domains.python`), with and without the `py:` prefix.
_PY_ROLES = ("class", "func", "meth", "attr", "mod", "obj", "exc", "data", "const", "type", "property")
_ROLE = re.compile(rf":(?:py:)?(?:{'|'.join(_PY_ROLES)}):`")


def _pydoc(doc: str) -> list[DocLink]:
    out: list[DocLink] = []
    if "[" in doc:
        markdown = _mkdocs_prose(_google_sections(doc))
        _, broken = _markdown_events(markdown)
        out.extend(_broken_links(markdown.encode(), broken, "pydoc"))
    if _ROLE.search(doc):
        out.extend(_sphinx_roles(doc))
    out.sort(key=lambda link: link.line)
    return out


# docutils keeps its role and directive tables process-wide, and a parse that swaps one for its own (as
# the markdown plugin's reST reader does) must not run beside another parse: every docutils parse holds it.
DOCUTILS_LOCK = threading.Lock()
# Sphinx directives whose argument and body are prose, so may hold roles (`.. seealso:: :class:`X``).
# docutils does not know them and drops their text with an error; this parse reads them as a container.
_PROSE_DIRECTIVES = ("seealso", "deprecated", "versionadded", "versionchanged", "versionremoved")
_DOCUTILS_SETTINGS = {
    "report_level": 5, "halt_level": 5, "warning_stream": False, "file_insertion_enabled": False,
    "raw_enabled": False,
}


@cache
def _docutils() -> SimpleNamespace:
    """docutils' reST parser, its inliner, the settings a docstring is parsed with and the directive table
    the parse swaps in: docutils' own plus `_PROSE_DIRECTIVES` (docutils is imported on first use)."""
    from docutils import frontend, nodes
    from docutils.parsers.rst import Directive, Parser, directives, roles, states
    from docutils.utils import new_document, unescape

    class Prose(Directive):
        """A Sphinx directive read as its argument's inline text followed by its body."""

        optional_arguments = 1
        final_argument_whitespace = True
        has_content = True

        def run(self):
            node = nodes.container()
            if self.arguments:
                text, _messages = self.state.inline_text(self.arguments[0], self.lineno)
                node += text
            if self.content:
                self.state.nested_parse(self.content, self.content_offset, node)
            return [node]

    settings = frontend.get_default_settings(Parser)
    for key, value in _DOCUTILS_SETTINGS.items():
        setattr(settings, key, value)
    table = dict(directives._directives)
    table.update(dict.fromkeys(_PROSE_DIRECTIVES, Prose))
    return SimpleNamespace(nodes=nodes, Parser=Parser, Inliner=states.Inliner, new_document=new_document,
                           unescape=unescape, settings=settings, directives=directives, roles=roles, table=table)


def _sphinx_roles(doc: str) -> list[DocLink]:
    """Sphinx cross-reference roles, parsed by docutils (the reference reST parser): `:class:`pkg.X``,
    `:meth:`title <A.b>``, `:func:`~pkg.f``. `!` turns the link off; `~` and a leading `.` only change
    how it shows or where the search starts.

    docutils does not know Sphinx's roles. This parse's own inliner reads them (set on the instance:
    docutils builds its patterns from the class), so nothing is registered in docutils' role table. The
    Sphinx directives that hold prose come from a directive table swapped in for the parse and put back
    after, and the role table a `.. role::` or `.. default-role::` in the docstring writes to is put back
    as it was, both under DOCUTILS_LOCK."""
    d = _docutils()
    out: list[DocLink] = []
    inliner = d.Inliner()
    docutils_interpreted = inliner.interpreted
    # The text docutils reads inline (a paragraph, a title, a field body), its first line, and where in it
    # the next role is looked for: a role's line is that first line plus the lines before the role.
    block = ["", 0, 0]

    def parse(text, lineno, memo, parent):
        block[:] = [text, (lineno or 1) - 1, 0]
        return d.Inliner.parse(inliner, text, lineno, memo, parent)

    def interpreted(rawsource, text, role, lineno):
        if (role or "").lower().removeprefix("py:") not in _PY_ROLES:
            return docutils_interpreted(rawsource, text, role, lineno)
        source, first, start = block
        at = source.find(rawsource, start)
        if at >= 0:
            block[2] = at + len(rawsource)
        target = _role_target(d.unescape(text))
        if target:
            out.append(DocLink(target, "role", max(first + source.count("\n", 0, max(at, 0)), 0)))
        return [d.nodes.literal(rawsource, d.unescape(text))], []

    inliner.parse = parse
    inliner.interpreted = interpreted
    document = d.new_document("<docstring>", copy.copy(d.settings))
    with DOCUTILS_LOCK:
        saved, saved_roles = d.directives._directives, dict(d.roles._roles)
        d.directives._directives = d.table
        try:
            d.Parser(inliner=inliner).parse(doc, document)
        finally:
            d.directives._directives = saved
            d.roles._roles.clear()
            d.roles._roles.update(saved_roles)
    return out


def _role_target(text: str) -> str:
    """A role's target: the `<...>` of `title <target>`, else the text; "" when `!` turns the link off."""
    text = text.strip()
    explicit = re.search(r"<([^<>]+)>\s*$", text)
    target = explicit.group(1) if explicit else text
    if target.startswith("!"):
        return ""
    return _strip_call(target.lstrip("~").lstrip("."))


_READERS: dict[str, Callable[[str], list[DocLink]]] = {
    "javadoc": _javadoc,
    "jsdoc": _jsdoc,
    "xmldoc": _xmldoc,
    "kdoc": _kdoc,
    "rustdoc": _rustdoc,
    "godoc": _godoc,
    "docc": _docc,
    "documenter": _documenter,
    "pydoc": _pydoc,
}
STANDARDS = frozenset(_READERS)
