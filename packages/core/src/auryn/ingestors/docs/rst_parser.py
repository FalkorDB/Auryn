"""Parse one reStructuredText document into the same model as the Markdown parser (ADR 0009), with docutils,
the reference reST parser (Sphinx builds on it). A Sphinx project (the Linux kernel's `Documentation/`, most
Python projects' `docs/`) becomes Document -> Section nodes exactly like Markdown, so search,
`documented_in` and the `docs` stitch work on it unchanged.

docutils does not know Sphinx's own directives and roles. The ones the graph reads are given pass-through
definitions for the parse (the `PassThrough` directive and the `inliner()` that makes Sphinx roles `Role`
nodes, both built in `_docutils()`): they keep the directive's name, argument, options and entries, and
parse its body as reST only when the body is prose.

What the graph takes from the parse:
- Section titles, with their levels as docutils nests them.
- Code names: inline literals (``` ``x`` ```), code roles (`:c:func:`x``, `:c:type:`struct x``, `:func:`x``
  ...), default-role text (`` `x` ``), the targets of `kernel-doc` and `c:function`-style directives, and
  the kernel's auto-markup convention -- `name()` and `struct name` in prose become cross-references when
  Sphinx renders the kernel docs, so they are code names here too. Nothing in a literal block, a code
  directive, a comment, math or a substitution definition is a name.
- Links: `:doc:` and `toctree` entries (resolved to the `.rst` file, relative to the document or, with a
  leading `/`, to the Sphinx root), `:ref:` (returned as `ref:<label>`; git_sync resolves labels across
  documents), `.. include::`, and relative targets of hyperlink references, where the reference is used.
- Labels: `.. _label:` targets.

A section runs from its title (overline included) to the line before the next title, so every line
belongs to exactly one section or to the preamble. Section text keeps the file's lines one for one, so
line numbers computed from it stay right.
"""

from __future__ import annotations

import copy
import logging
import posixpath
import re
import unicodedata
from functools import cache
from types import SimpleNamespace

from auryn.core.doclinks import DOCUTILS_LOCK
from auryn.ingestors.docs.links import is_external
from auryn.ingestors.docs.model import ParsedDoc, Section, between, build_sections

logger = logging.getLogger(__name__)

_PUNCT = re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_ADORNMENT = re.compile(rf"^([{_PUNCT}])\1+[ \t]*$")
_EXPLICIT = re.compile(r"^([ \t]*)\.\.(?:[ \t]+(.*?))?[ \t]*$")
_TARGET = re.compile(r"^_(`[^`]+`|[^:]+):(?:[ \t]+(.*))?$")

_CALL = re.compile(r"(?<![\w.>`])([A-Za-z_]\w*)\(\)")
_TYPE = re.compile(r"\b(?:struct|union|enum|typedef)[ \t]+([A-Za-z_]\w*)")
_EMBEDDED = re.compile(r"^(.*?)\s*<([^<>]+)>$", re.S)
_IDENT = re.compile(r"[A-Za-z_]\w*")

# Directives whose body is prose the reader sees. docutils parses its own (`note`, `topic` ...); the
# Sphinx ones get a pass-through that parses the body.
_PROSE_DIRECTIVES = frozenset({
    "note", "warning", "attention", "caution", "danger", "error", "hint", "important", "tip",
    "admonition", "seealso", "todo", "versionadded", "versionchanged", "deprecated", "rubric", "topic",
    "sidebar", "epigraph", "highlights", "pull-quote", "container", "table", "list-table", "flat-table",
    "only", "ifconfig", "glossary", "hlist", "centered", "compound", "figure", "class",
})
# C-domain (and Python-domain) object directives: `.. c:function:: int foo(int x)` documents foo.
_OBJECT_DIRECTIVES = frozenset({
    "c:function", "c:macro", "c:type", "c:struct", "c:union", "c:enum", "c:enumerator", "c:var",
    "c:member", "function", "py:function", "py:class", "py:method", "py:data", "py:attribute",
})
# Sphinx (and kernel) directives docutils does not know, read through `_PassThrough`. Any other unknown
# directive is an error node docutils keeps out of the prose. `include`, `role` and `default-role` are
# docutils' own, replaced so the parse reads no file and changes no global role.
_SPHINX_DIRECTIVES = (
    "kernel-doc", "autoclass", "automodule", "autofunction", "automethod", "autoattribute", "autodata",
    "autoexception", "toctree", "code-block", "sourcecode", "literalinclude", "highlight", "index", "only",
    "ifconfig", "versionadded", "versionchanged", "deprecated", "seealso", "todo", "glossary", "hlist",
    "centered", "tabularcolumns", "productionlist", "kernel-feat", "kernel-abi", "kernel-include",
    "maintainers-include", "flat-table", "cdomain", "rst-class", "sectionauthor", "moduleauthor",
    "currentmodule", "module", "program", "option", "envvar", "describe", "graphviz", "kernel-figure",
    "kernel-render", "SPDX", "c:namespace", "c:namespace-push", "c:namespace-pop", "include", "role",
    "default-role", *_OBJECT_DIRECTIVES,
)
# Roles whose text names code (`:c:func:`foo``, `:c:type:`struct sk_buff``, `:file:`net/core/dev.c``).
_CODE_ROLES = frozenset({
    "c:func", "c:type", "c:macro", "c:member", "c:data", "c:var", "c:enum", "c:enumerator", "c:struct",
    "c:union", "c:expr", "c:texpr", "func", "meth", "class", "data", "type", "macro", "member", "attr",
    "const", "obj", "exc", "mod", "code", "literal", "file", "envvar", "py:func", "py:class", "py:meth",
    "py:attr", "py:data", "py:mod", "py:obj", "py:exc", "py:const",
})
_LINK_ROLES = frozenset({"doc", "std:doc", "ref", "std:ref"})
# Sphinx roles that are neither code nor links: kept out of the prose like an unknown role.
_OTHER_ROLES = frozenset({
    "manpage", "kbd", "command", "program", "option", "term", "abbr", "menuselection", "guilabel", "samp",
    "numref", "any", "keyword", "download",
})

# The parse swaps docutils' (process-wide) directive table for one with the pass-through directives and
# puts it back after, as Sphinx does; core.doclinks.DOCUTILS_LOCK keeps it apart from every other docutils
# parse (a Python docstring's roles are read with docutils too).


def parse_rst(data: bytes | str, path: str = "", doc_root: str = "") -> ParsedDoc:
    """The model of one `.rst` document. `path` is its repo-relative path and `doc_root` the folder of
    its Sphinx project (the nearest `conf.py`), used to resolve `:doc:` and `toctree` targets; with
    neither, those links are left out. The `labels` of `parse_rst_labels` come from the same parse."""
    return _parse(data, path, doc_root)[0]


def parse_rst_labels(data: bytes | str, path: str = "", doc_root: str = "") -> tuple[ParsedDoc, dict[str, str]]:
    """The document, and the section key of each `.. _label:` target (lower-cased like docutils). A label
    before a title names that section; anywhere else it names the section it sits in, or the
    document itself (key "")."""
    return _parse(data, path, doc_root)


def make_id(title: str) -> str:
    """docutils' id for a title: ASCII-folded, lower-cased, every run of other characters a `-`
    (`Temporary access` -> `temporary-access`)."""
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")


def _parse(data: bytes | str, path: str, doc_root: str) -> tuple[ParsedDoc, dict[str, str]]:
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    try:
        tree = _doctree("\n".join(lines))
    except ImportError:
        raise
    except Exception:  # docutils halts on nothing at these settings; this guards a parser bug
        # The same text fails the same way on every read, so the document is kept as plain text (still
        # searchable) rather than failing the sync, which would drop it and re-read every document each time.
        logger.warning("could not parse %s as reStructuredText; kept as plain text with no sections or links",
                       path or "<document>", exc_info=True)
        tree = None
    if tree is None:
        first = next((k for k, line in enumerate(lines) if line.strip()), None)
        return ParsedDoc(title="", preamble=text.strip(), preamble_line=first + 1 if first is not None else 0,
                         sections=()), {}
    found = _Found(lines, path, doc_root)
    found.walk(tree)

    headings = found.headings
    sections = build_sections(lines, headings, make_id, found.names, found.links)

    pre_end = headings[0][0] if headings else len(lines)
    pre_first = found.preamble_first
    if pre_first is not None and pre_first >= pre_end:
        pre_first = None
    title = next((s.title for s in sections if s.level == 1), "")
    doc = ParsedDoc(
        title=title,
        preamble="\n".join(lines[pre_first:pre_end]).strip() if pre_first is not None else "",
        preamble_line=pre_first + 1 if pre_first is not None else 0,
        sections=sections,
        preamble_code_spans=between(found.names, 0, pre_end),
        preamble_links=between(found.links, 0, pre_end),
    )
    return doc, _labels(found.labels, headings, sections, lines)


@cache
def _docutils() -> SimpleNamespace:
    """docutils' parser with the Sphinx pass-throughs, built once (docutils is imported on first use)."""
    from docutils import frontend, nodes
    from docutils.parsers.rst import Directive, Parser, directives, states
    from docutils.utils import unescape

    class Mark(nodes.Element):
        """Where a pass-through directive stood: its name, argument, options and entries."""

    class Role(nodes.Inline, nodes.TextElement):
        """A Sphinx role (`:c:func:`x``, `:doc:`y``); `role` holds its lower-cased name."""

    class AnyOptions(dict):
        def __missing__(self, key):
            return directives.unchanged

        def __contains__(self, key):
            return True

    class PassThrough(Directive):
        optional_arguments = 1
        final_argument_whitespace = True
        option_spec = AnyOptions(members=directives.unchanged)  # non-empty, or docutils reads no options
        has_content = True

        def run(self):
            name = self.name.lower()
            node = Mark(name=name, arg=(self.arguments or [""])[0], options=dict(self.options),
                        entries=list(self.content))
            node.line = self.lineno
            if (name in _OBJECT_DIRECTIVES or name in _PROSE_DIRECTIVES) and self.content:
                self.state.nested_parse(self.content, self.content_offset, node)
            return [node]

    def inliner():
        """docutils' inliner, with Sphinx's roles as `Role` nodes and text with no role as a title
        reference (docutils' default role), whatever an earlier `.. default-role::` set elsewhere in the
        process. Set on the instance: docutils builds its patterns from the class's own attributes."""
        out = states.Inliner()
        docutils_roles = out.interpreted

        def interpreted(rawsource, text, role, lineno):
            name = (role or "").lower()
            if not name:
                node = nodes.title_reference(rawsource, unescape(text))
            elif name in _CODE_ROLES or name in _LINK_ROLES or name in _OTHER_ROLES:
                node = Role(rawsource, unescape(text), role=name)
            else:
                return docutils_roles(rawsource, text, role, lineno)
            node.line = lineno
            return [node], []

        out.interpreted = interpreted
        return out

    table = dict(directives._directives)
    table.update(dict.fromkeys((d.lower() for d in _SPHINX_DIRECTIVES), PassThrough))
    settings = frontend.get_default_settings(Parser)
    for key, value in {
        "report_level": 5, "halt_level": 5, "warning_stream": False, "file_insertion_enabled": False,
        "raw_enabled": False, "line_length_limit": 10 ** 7,
    }.items():
        setattr(settings, key, value)
    skip = (nodes.literal_block, nodes.doctest_block, nodes.comment, nodes.raw, nodes.system_message,
            nodes.problematic, nodes.substitution_definition, nodes.pending, nodes.math, nodes.math_block,
            nodes.image)
    return SimpleNamespace(nodes=nodes, Parser=Parser, inliner=inliner, directives=directives, table=table,
                           settings=settings, Mark=Mark, Role=Role, skip=skip)


def _doctree(text: str):
    """The parsed document, before docutils' transforms (none of what the graph reads needs them)."""
    from docutils.utils import new_document

    d = _docutils()
    document = new_document("<rst>", copy.copy(d.settings))
    parser = d.Parser(inliner=d.inliner())
    with DOCUTILS_LOCK:
        saved = d.directives._directives
        d.directives._directives = d.table
        try:
            parser.parse(text, document)
        finally:
            d.directives._directives = saved
    return document


class _Found:
    """One walk over the parsed document: titles, code names, links, labels and where prose starts.
    Lines are 0-based; an inline node takes the line of the block it sits in."""

    def __init__(self, lines: list[str], path: str, doc_root: str) -> None:
        self.lines = lines
        self.path = path
        self.doc_root = doc_root
        self.headings: list[tuple[int, int, str]] = []  # (first line, level, title)
        self.names: list[tuple[int, str]] = []
        self.links: list[tuple[int, str]] = []
        self.labels: list[tuple[int, str]] = []
        self.preamble_first: int | None = None
        self.uris: dict[str, str] = {}  # target name -> URI, for `name_` references

    def walk(self, document) -> None:
        d = _docutils()
        n = d.nodes
        for node in document.findall(n.target):
            if node.get("refuri"):
                for name in node["names"]:
                    self.uris.setdefault(name, node["refuri"])
        for child in document.children:
            if isinstance(child, n.section):
                break
            if not isinstance(child, (*d.skip, n.target, n.transition)) and not (
                    isinstance(child, d.Mark) and child["name"] not in _PROSE_DIRECTIVES
                    and child["name"] not in _OBJECT_DIRECTIVES):
                line = _first_line(child)
                if line is not None:
                    self.preamble_first = line - 1
                    break
        self._visit(document, 1, 0)

    def _visit(self, node, line: int, depth: int) -> None:
        d = _docutils()
        n = d.nodes
        for child in node.children:
            at = child.line if getattr(child, "line", None) else line
            k = at - 1
            if isinstance(child, n.Text):
                self._auto_markup(k, str(child))
            elif isinstance(child, d.skip):
                continue
            elif isinstance(child, n.section):
                self._heading(child, depth + 1)
                self._visit(child, at, depth + 1)
            elif isinstance(child, d.Mark):
                self._mark(child, k)
                if child["name"] in _PROSE_DIRECTIVES or child["name"] in _OBJECT_DIRECTIVES:
                    self._visit(child, at, depth)
            elif isinstance(child, d.Role):
                self._role(child, k)
            elif isinstance(child, n.literal):
                self._name(k, _c_name(" ".join(child.astext().split())))
            elif isinstance(child, n.title_reference):
                self._name(k, _c_name(child.astext().strip()))
            elif isinstance(child, n.reference):
                uri = child.get("refuri") or self.uris.get(child.get("refname", ""), "")
                if uri and not uri.endswith("_") and not is_external(uri):
                    self.links.append((k, uri))
            elif isinstance(child, n.target):
                if not isinstance(node, n.TextElement) and not child.get("refuri") and not child.get("refname"):
                    self.labels.extend((k, name) for name in child["names"])
            else:
                self._visit(child, at, depth)

    def _heading(self, section, level: int) -> None:
        n = _docutils().nodes
        title = next((c for c in section.children if isinstance(c, n.title)), None)
        if title is None or not title.line:
            return
        under = title.line - 1  # docutils puts a title on its underline
        first = under - 1
        over = _ADORNMENT.match(self.lines[first - 1]) if first > 0 else None
        mark = _ADORNMENT.match(self.lines[under]) if under < len(self.lines) else None
        if over and mark and over.group(1) == mark.group(1):
            first -= 1  # the overline: the section's lines, and its `text`, start there
        self.headings.append((first, level, " ".join(title.astext().split())))

    def _mark(self, mark, k: int) -> None:
        name, arg, options = mark["name"], mark["arg"], mark["options"]
        if name in _OBJECT_DIRECTIVES:
            self._name(k, _declared_name(" ".join(arg.split()), name))
        elif name == "kernel-doc":
            if arg.split():
                self._name(k, arg.split()[0])
            for word in str(options.get("functions") or "").split():
                self._name(k, f"{word}()")
            for word in str(options.get("identifiers") or "").split():
                self._name(k, word)
        elif name == "toctree":
            for entry in [*arg.splitlines(), *mark["entries"]]:
                entry = entry.strip()
                if not entry or "*" in entry or entry == "self":
                    continue
                e = _EMBEDDED.match(entry)
                target = e.group(2).strip() if e else entry
                if not is_external(target):
                    self._link(k, _relative_doc(target, self.path, self.doc_root))
        elif name == "include":
            self._link(k, _relative_doc(arg.strip(), self.path, self.doc_root, keep_suffix=True))
        elif name == "literalinclude":
            self._name(k, arg.strip())

    def _role(self, role, k: int) -> None:
        name, body = role["role"], role.astext()
        if name in _CODE_ROLES:
            self._name(k, _role_target(body))
        elif name in ("doc", "std:doc"):
            self._link(k, _relative_doc(_role_target(body, keep=True).removesuffix(".rst"), self.path, self.doc_root))
        elif name in ("ref", "std:ref"):
            self._link(k, "ref:" + " ".join(_role_target(body, keep=True).lower().split()))

    def _auto_markup(self, k: int, text: str) -> None:
        found = [(m.start(), f"{m.group(1)}()") for m in _CALL.finditer(text)]
        found += [(m.start(), m.group(1)) for m in _TYPE.finditer(text)]
        for _, name in sorted(found):
            self._name(k, name)

    def _name(self, k: int, name: str | None) -> None:
        name = " ".join((name or "").split())  # a name written over two lines is one name
        if name:
            self.names.append((k, name))

    def _link(self, k: int, target: str | None) -> None:
        if target:
            self.links.append((k, target))


def _first_line(node) -> int | None:
    """The first line (1-based) docutils records in `node` or under it."""
    for child in node.findall():
        if getattr(child, "line", None):
            return child.line
    return None


def _relative_doc(target: str, path: str, doc_root: str, keep_suffix: bool = False) -> str | None:
    """A Sphinx document name as a repo-root link (`/Documentation/networking/ip-sysctl.rst`), or
    None when it can't be placed (no path, or a leading `/` without a Sphinx root)."""
    target = target.strip()
    if not target or not path:
        return None
    if target.startswith("/"):
        if not doc_root:
            return None
        joined = posixpath.join(doc_root, target.lstrip("/"))
    else:
        joined = posixpath.join(posixpath.dirname(path), target)
    norm = posixpath.normpath(joined)
    if norm.startswith(".."):
        return None
    if not keep_suffix and not norm.endswith(".rst"):
        norm += ".rst"
    return "/" + norm


def _c_name(text: str) -> str:
    """The name the code graph stores for a type written with its C keyword: `struct sk_buff` -> `sk_buff`
    (likewise union, enum, typedef)."""
    parts = text.split()
    if len(parts) == 2 and parts[0] in ("struct", "union", "enum", "typedef"):
        return parts[1]
    return text


def _role_target(body: str, keep: bool = False) -> str:
    """The name a role's text points at: `title <target>` -> target, a leading `~`/`!` dropped, and
    for code roles a C keyword prefix dropped (`struct sk_buff` -> `sk_buff`)."""
    e = _EMBEDDED.match(body)
    target = (e.group(2) if e else body).strip().lstrip("~!")
    return target if keep else _c_name(target)


def _declared_name(arg: str, directive: str) -> str | None:
    """The object a C/Python-domain directive declares: `int foo(int x)` -> `foo()`, `struct sk_buff`
    -> `sk_buff`, `NAME` -> `NAME`."""
    if not arg:
        return None
    if "(" in arg and directive in ("c:function", "function", "py:function", "py:method"):
        names = _IDENT.findall(arg[: arg.index("(")])
        return f"{names[-1]}()" if names else None
    if "(" in arg:  # a function-like macro: `FOO(x, y)`
        names = _IDENT.findall(arg[: arg.index("(")])
        return names[-1] if names else None
    names = _IDENT.findall(arg)
    return names[-1] if names else None


def _labels(found: list[tuple[int, str]], headings, sections: tuple[Section, ...],
            lines: list[str]) -> dict[str, str]:
    """The section key of each label: a label followed only by blank lines or other labels names the next
    title's section; otherwise the section it sits in ("" when it sits in the preamble)."""
    out: dict[str, str] = {}
    starts = [h[0] for h in headings]
    for line_no, label in found:
        key = ""
        nxt = next((k for k, s in enumerate(starts) if s > line_no), None)
        if nxt is not None and all(
            not lines[j].strip() or _EXPLICIT.match(lines[j]) and _TARGET.match((_EXPLICIT.match(lines[j]).group(2) or "").strip())
            for j in range(line_no + 1, starts[nxt])
        ):
            key = sections[nxt].key
        else:
            inside = [k for k, s in enumerate(starts) if s < line_no]
            if inside:
                key = sections[inside[-1]].key
        out.setdefault(label, key)
    return out
