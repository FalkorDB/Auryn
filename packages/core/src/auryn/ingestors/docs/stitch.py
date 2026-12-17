"""The `docs` stitch -- the documentation layer's seam into the code graph (ADR 0009).

A document or section MENTIONS the code it names, and a documented symbol MENTIONS the code its doc
comment links to (doc_links.py). Both resolve against the finished code graph, scoped to the document's or
the symbol's own project (a shared graph holds many repos), with the matching rules both share
(matching.py). What a document names:

- An inline code span naming a symbol: `charge_card()`, `Ledger.post`, `ledger_pkg.compute_total`. A
  qualified name matches the symbol whose container chain (or stored qualified name) ends with it:
  `Ledger.post` is a `post` under a node named `Ledger` -- a class, a struct, a package. A lower-case
  owner reads as a variable of that type (`request.form` -> `Request.form`). A bare name must look like
  an identifier, not a word: written as a call (`ingest()`), or `_MIN_BARE_NAME`+ characters with a `_`
  or a capital (`charge_card`, `placeOrder`, `Money`). Prose puts plain words in backticks (`kind`,
  `origin`, `build:`) for property and config keys. Modules and packages match by qualified name only.
- An import in a code example (`from app.billing import Billing`): the symbol at its full path, else the
  one with its last name inside the module it is imported from, when that is one of the project's own. A
  JavaScript import (`import { Widget } from '../ui/widget'`) names the `Widget` of that module, resolved from
  the document; a module the project lacks, or a path alias, names nothing.
- A path: a relative link to a code file (`[billing](../src/billing.py)`) or a code span holding one
  (`src/billing.py`) MENTIONS that file; a link with a line fragment (`billing.py#L40`, `#L40-L52`)
  MENTIONS the innermost symbol holding all those lines instead, and the file when no one symbol does.

For these it reads what every ingestor writes -- a symbol's `name`, stored `qualified_name` or
`dotted_path`, containment edges (`HAS_*`, `DEFINES`, `DEFINED_IN`), `line_start`/`line_end` and
`file_path`, and a file's `path`/`file_path` -- plus the `extern://` placeholders a language ingestor
leaves for a library, so every language resolves the same way, whatever it calls its containers.

Every name becomes a placeholder node first (`extern://doc/<project>/<name>`, `resolved: false`); a name
that matches exactly one symbol is folded into it, and a name a few symbols share (up to
`MAX_LINKED_CANDIDATES`) links to each of them, every edge marked `resolution: several` with the count.
Overloads (one name under one container) and a symbol nested in a same-named one (a Julia function and
its method) count as one. Names compare exactly, except that a name stored in upper case -- how PL/SQL
and SQL fold identifiers (`COMPUTE_TOTAL`) -- matches any case. A name matching no symbol (`reason:
not_found`), a library's (`reason: external`) or too many (`reason: ambiguous`, with the count in
`candidates`) keeps its placeholder.

Two kinds of document mention point at the wrong symbol too often to link by default: a bare name
(`Backup` in a doc about a Kubernetes resource the project also models as a type) and a name several
symbols share, however it is written. Their names keep a placeholder (`reason: kind_off`, with the count
of matching symbols in `candidates`); ``AURYN_DOC_LINKS=all`` links them as described above. A bare name
that only a member, a module or an unexported constant has (a class's `EXECUTABLE_LANGUAGES` field) is held
back the same way, even with ``all``: the code exists, so it is never `not_found`. A path or a
link to a code file links by default, and so does a qualified name, a variable's member (`request.form`)
or an import that matches one symbol. Doc-comment links always link, to each symbol of a tie.

Graph-only + idempotent: it owns its layer (the `docs-stitch`-provenanced MENTIONS edges and the
`extern://doc/` placeholders), rebuilt from the current graph each run, so docs-first vs code-first
ingestion converge and a resync self-corrects. A document that still names a renamed symbol keeps a
`not_found` placeholder -- a stale mention."""

from __future__ import annotations

import itertools
import logging
import os
import posixpath
import re
from dataclasses import dataclass, field, replace

from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, semantic_label
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from auryn.core.graph_sync import fingerprint
from auryn.ingestors.docs import doc_links
from auryn.ingestors.docs.ids import ID_PREFIX
from auryn.ingestors.docs.links import DOCUMENT_SUFFIXES, is_external, line_range, resolve_path, split_target
from auryn.ingestors.docs.matching import (
    CHUNK,
    CONST_LABELS,
    CONTAINER_LABELS,
    MAX_LINKED_CANDIDATES,
    MEMBER_LABELS,
    PROVENANCE,
    SCOPE_LABELS,
    SYMBOL_LABELS,
    Candidate,
    Containers,
    Owners,
    Schema,
    by_label,
    edge,
    project_of,
    qualified_match,
    read_containers,
    read_owners,
    read_schema,
    read_symbols,
    same_name,
    symbol_keys,
)
from auryn.ingestors.docs.schema import MENTIONS_SCHEMAS

__all__ = ["ALL_LINKS_ENV", "MAX_LINKED_CANDIDATES", "PLACEHOLDER_LABEL", "PLACEHOLDER_SCHEME", "PROVENANCE",
           "run", "stitch"]

logger = logging.getLogger("auryn.docs")

# A name the documents write as code that matches no symbol, or several, stays a placeholder node
# (ADR 0004's pattern: an unresolved reference is a node, `resolved: false`, keyed by what the reference
# says). The docs don't say what kind of symbol a name is, so the node has its own label.
PLACEHOLDER_LABEL = "CodeRef"
PLACEHOLDER_SCHEME = "extern://doc/"
PLACEHOLDER_SCHEMAS = [NodeSchema(label=PLACEHOLDER_LABEL, indexed_properties=("name",))]
# Setting it to `all` also links the kinds of mention that are off by default (see _off_kind).
ALL_LINKS_ENV = "AURYN_DOC_LINKS"

# Labels an ingestor gives a library symbol it leaves as an `extern://` placeholder.
_EXTERN_LABELS = ("Function", "Method", "Class", "Interface", "Struct")
# A file, as ingestors expose one: a `File` with `path`, or a module-per-file language's `Module` with
# `file_path` (Python) or `path` (TypeScript/JavaScript).
_SOURCE_FILE_NODES = (("File", "path"), ("Module", "file_path"), ("Module", "path"))

_MIN_BARE_NAME = 4
_IDENT_PATH = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")
_GENERIC = re.compile(r"<[^<>]*>")
_NOT_SYMBOLS = frozenset({
    "None", "True", "False", "null", "true", "false", "nil", "self", "this", "super", "undefined", "NaN",
})
# File extensions: a name that matches no symbol and ends in one is a file name (`package.json`, a
# `utils.py` several folders have), not code that is missing, and gets no placeholder.
_FILE_EXTENSIONS = frozenset({
    "json", "yaml", "yml", "toml", "ini", "cfg", "conf", "env", "lock", "xml", "html", "csv", "txt", "md",
    "rst", "sh", "py", "pyi", "js", "jsx", "mjs", "cjs", "ts", "tsx", "go", "rs", "java", "kt", "cs", "rb",
    "php", "c", "h", "cc", "cpp", "hpp", "swift", "jl", "sql", "css", "scss", "proto", "gradle",
})

_CONTAINS = "(type({r}) = 'DEFINES' OR type({r}) STARTS WITH 'HAS_')"
_IN_LINES = (  # the symbol holds the whole range, not just a part of it
    "n.line_start > 0 AND n.line_start <= $lo AND n.line_end >= $hi "
    f"AND {semantic_label('n')} IN $labels RETURN n.id, {semantic_label('n')}, n.line_start, n.line_end"
)
_NOT_SCOPE = " OR ".join(f"x:{label}" for label in SCOPE_LABELS)


def _line_queries() -> tuple[str, ...]:
    """The symbols holding a line range of a file, under every way an ingestor ties a symbol to its file:
    the symbol's own `file_path` (C, TypeScript); a walk down `DEFINES`/`HAS_*` from the file node that
    never enters a package or module (Python, Go, Rust, Java, C++, Bash); or a `DEFINED_IN` edge from the
    symbol or from the type that HAS it (PHP, Julia, and Kotlin/Swift/Ruby/C# methods)."""
    # The symbols' own labels, not every node: an unlabelled match scans the whole graph for each link.
    queries = [by_label(list(SYMBOL_LABELS), "MATCH (n:{label}) WHERE n.file_path = $p AND " + _IN_LINES)]
    for label, prop in _SOURCE_FILE_NODES:
        queries.append(
            f"MATCH pt = (f:{label})-[*1..3]->(n) WHERE f.{prop} = $p "
            f"AND all(r IN relationships(pt) WHERE {_CONTAINS.format(r='r')}) "
            f"AND none(x IN nodes(pt) WHERE x.id <> f.id AND ({_NOT_SCOPE})) AND " + _IN_LINES
        )
        queries.append(
            f"MATCH (o)-[:DEFINED_IN]->(f:{label}) WHERE f.{prop} = $p "
            "MATCH pt = (o)-[*0..2]->(n) WHERE all(r IN relationships(pt) WHERE type(r) STARTS WITH 'HAS_') AND "
            + _IN_LINES
        )
    return tuple(queries)


_LINE_QUERIES = _line_queries()


@dataclass
class _Ref:
    """One name the documents of a project write as code: the placeholder that stands for it until it
    resolves, and every mention of it -- (order, document label, document id, text, via). A JavaScript
    import names its symbol in one module: `module_files` are the project's files that module is (none
    when it is not one of them), and the name is only that module's."""

    proj: str
    name: str
    call: bool
    imported: bool = False  # named by an import in a code block: explicit, so no shape filter
    mentions: list[tuple[int, str, str, str, str]] = field(default_factory=list)
    module_files: frozenset[str] | None = None


# A name that keeps its placeholder, by placeholder id: the name, how many distinct symbols matched it, and
# whether it stays only because its kind of mention is off by default.
_Unresolved = dict[str, tuple[_Ref, int, bool]]


def run(writer: GraphWriter, repo, target_sha: str) -> dict | None:
    """GraphEnrichment entrypoint. `repo`/`target_sha` are unused -- the stitch reads only the
    finished graph. Returns None when there's nothing to do (no documents / no mention resolved)."""
    return stitch(writer)


def stitch(writer: GraphWriter) -> dict | None:
    """Rebuild the docs layer's code seam in three steps, as ADR 0004 links code across repos:

    1. **Placeholders.** Every name a document writes as code -- an inline code span, or an import in a
       code block -- becomes a placeholder (`extern://doc/<project>/<name>`, `resolved: false`), and each
       document or section naming it MENTIONS it. Paths and links to code files are explicit references,
       not names: they link directly or not at all.
    2. **Reconcile.** A placeholder whose name matches exactly one symbol of the project is folded into
       it: its MENTIONS move to the real symbol and the placeholder goes. A name 2..MAX_LINKED_CANDIDATES
       symbols share links to every one of them (`resolution: several`, `candidates` on each edge). A
       bare name and a name several symbols share link only with ``AURYN_DOC_LINKS=all``. Each
       doc-comment link resolves from its documented symbol's scope (doc_links.py). Any other name keeps
       its placeholder with a `reason`: `kind_off` (a kind of mention that is off by default),
       `ambiguous` (more symbols than that), `external` (a library the code imports, not this project's
       code) or `not_found`.
    3. **Delta.** The target layer is computed in memory and diffed against the graph by fingerprint;
       only added, changed and removed edges and placeholders are written, so a sync that changed no
       document and no named symbol writes nothing."""
    try:
        schema = read_schema(writer)
        docs = _documents(writer)
        commented = doc_links.commented_symbols(writer)
    except Exception as e:
        if "empty key" in str(e).lower():
            return None  # an empty graph -> nothing to stitch
        raise  # anything else is a failure: reported, so the next sync retries
    if not docs and not commented:
        changes = _apply(writer, schema, {}, {})  # the last document went: remove what the layer left behind
        return changes if any(changes.values()) else None

    owners = read_owners(writer, schema, {project_of(d[1]) for d in docs}, [c[1] for c in commented])
    # Each edge keeps its position in the documents: when two references reach one target, the first one
    # is recorded.
    order = itertools.count()
    found, refs = _document_names(writer, schema, docs, owners, order)
    links = doc_links.read_links(writer, schema, owners, commented, order)

    # One batched lookup of every name, then the containers of the candidates whose match depends on them.
    symbols = read_symbols(writer, schema, owners, _lookup_names(refs.values()) | links.names())
    containers = read_containers(writer, schema,
                                 _container_ids(refs.values(), symbols) + links.container_ids(symbols))
    links.load(writer, schema, symbols, containers)
    outcome = {"resolved": 0, "linked_to_several": 0, "kind_off": 0, "ambiguous": 0, "external": 0,
               "not_found": 0}
    unresolved = _reconcile(refs, symbols, containers, _module_symbol_files(writer, schema, symbols, refs),
                            found, outcome)
    links_outcome = _doc_comment_links(links, symbols, containers, found, unresolved)
    placeholders = _placeholders(writer, schema, unresolved, found, outcome)

    edges: dict[tuple[str, str], GraphEdge] = {}
    for _seq, e in sorted(found, key=lambda f: f[0]):
        edges.setdefault((e.from_key["id"], e.to_key["id"]), e)
    changes = _apply(writer, schema, placeholders, edges)
    logger.info("docs stitch: %d MENTIONS edge(s) from %d document node(s) and %d documented symbol(s); "
                "names %s; doc links %s; writes %s", len(edges), len(docs), len(commented), outcome,
                links_outcome, changes)
    return {"mentions_edges": len(edges), "names": len(refs), **outcome, **links_outcome, **changes}


def _all_kinds() -> bool:
    """Whether the user asked to link the kinds of mention that are off by default (``AURYN_DOC_LINKS=all``)."""
    return os.environ.get(ALL_LINKS_ENV, "").strip().lower() == "all"


# -- document names and links ---------------------------------------------------------------------------


def _documents(writer: GraphWriter) -> list[tuple[str, str, str, list, list, list]]:
    """The label, id, path, code spans, links and imports of every document and section."""
    out = []
    for label in ("Document", "Section"):
        rows = writer.ro_query(
            f"MATCH (d:{label}) WHERE d.id STARTS WITH $docs_prefix "
            "RETURN d.id, d.path, d.code_spans, d.links, d.imports",
            {"docs_prefix": ID_PREFIX},
        ).result_set
        out.extend((label, str(did), str(path or ""), spans or [], links or [], imports or [])
                   for did, path, spans, links, imports in rows)
    return out


def _document_names(writer: GraphWriter, schema: Schema, docs, owners: Owners,
                    order) -> tuple[list[tuple[int, GraphEdge]], dict[str, _Ref]]:
    """The edges the documents' links and paths make directly, each with its position, and every name
    they write as code, by placeholder id."""
    paths = _code_paths(writer, owners) if docs else {}
    found: list[tuple[int, GraphEdge]] = []
    refs: dict[str, _Ref] = {}
    for label, did, path, spans, links, imports in docs:
        proj = project_of(did)
        # Links first: `[`billing.py`](../src/billing.py)` names one file twice, and the link is the
        # explicit reference, so it is the one recorded.
        for href in links:
            for target, how in _resolve_link(writer, schema, href, path, proj, paths, owners):
                found.append((next(order), edge(label, did, target, "link", how, href)))
        for span in spans:
            file_hit = _match_path(span.strip(), proj, paths) if " " not in span.strip() else None
            if file_hit:
                found.append((next(order), edge(label, did, file_hit, "code_span", "path", span)))
                continue
            token = _symbol_token(span)
            if not token or not _names_a_symbol(*token):
                continue
            ref = refs.setdefault(_placeholder_id(proj, token[0]), _Ref(proj, token[0], token[1]))
            ref.mentions.append((next(order), label, did, span, "code_span"))
        for entry in imports:  # an import in a code block names one symbol by its module path
            module, sep, name = entry.rpartition("::")
            if sep:  # a JavaScript import names the module it comes from, which the document resolves
                key, files = _module_files(module, path, proj, paths)
                ref = refs.setdefault(_placeholder_id(proj, f"{key}::{name}"),
                                      _Ref(proj, name, False, module_files=files))
            else:
                ref = refs.setdefault(_placeholder_id(proj, entry), _Ref(proj, entry, False))
            ref.imported = True
            ref.mentions.append((next(order), label, did, name, "import"))
    return found, refs


_MODULE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
# A JavaScript path alias (`@/lib`, `~/lib`) has no base the document can resolve it against.
_ALIAS_PREFIXES = ("@/", "~/")


def _module_files(module: str, from_path: str, proj: str, paths) -> tuple[str, frozenset[str]]:
    """The module a JavaScript import names, as the repo-relative path it resolves to (its placeholder's key),
    and the project's files it is: the file itself, or `<module>.<ext>` or `<module>/index.<ext>`. A module
    that resolves to no file, or an alias or a path with no document to resolve it from, is no file."""
    if not from_path or module.startswith(_ALIAS_PREFIXES):
        return module, frozenset()
    resolved = resolve_path(from_path, module)
    if resolved is None:
        return module, frozenset()
    wanted = {resolved} | {f"{resolved}{ext}" for ext in _MODULE_SUFFIXES} | {
        f"{resolved}/index{ext}" for ext in _MODULE_SUFFIXES}
    # Only a JavaScript or TypeScript file exports a JavaScript import's name: `./other.py` is no module.
    files = {p for want in wanted for p, _label, _nid in paths.get(proj, {}).get(posixpath.basename(want), [])
             if p == want and posixpath.splitext(p)[1] in _MODULE_SUFFIXES}
    return resolved, frozenset(files)


def _code_paths(writer: GraphWriter, owners: Owners) -> dict[str, dict[str, list[tuple[str, str, str]]]]:
    """Every non-document source file of the stitched projects, by project and basename: its path, label
    and id."""
    found: dict[str, dict[str, set]] = {}
    for label, prop in _SOURCE_FILE_NODES:
        rows = writer.ro_query(
            f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL AND NOT n.id STARTS WITH $docs_prefix "
            f"RETURN n.id, n.{prop}",
            {"docs_prefix": ID_PREFIX},
        ).result_set
        for nid, path in rows:
            for proj in owners.of(str(nid)):
                found.setdefault(proj, {}).setdefault(posixpath.basename(str(path)), set()).add(
                    (str(path), label, str(nid)))
    return {proj: {base: sorted(hits) for base, hits in by_base.items()} for proj, by_base in found.items()}


def _symbol_token(span: str) -> tuple[str, bool] | None:
    """The dotted name a code span names and whether it is written as a call, or None when it names no
    symbol. Strips what surrounds a name in prose -- a call's arguments, generic arguments, a decorator's
    `@` -- and folds `::`, `->`, `#` into `.` (`Foo::bar`, `Foo#bar` -> `Foo.bar`)."""
    s = span.strip().rstrip(";:,")
    s = s.removeprefix("@")
    call = False
    if "(" in s and s.endswith(")"):
        s, call = s[: s.index("(")], True
    while True:
        unwrapped = _GENERIC.sub("", s)
        if unwrapped == s:
            break
        s = unwrapped
    for sep in ("::", "->", "#"):
        s = s.replace(sep, ".")
    if not _IDENT_PATH.match(s) or s in _NOT_SYMBOLS:
        return None
    return s, call


def _names_a_symbol(name: str, call: bool) -> bool:
    """Whether a code span's token could name a symbol: qualified, call-shaped, or an identifier-shaped
    bare name. A plain word in backticks (`kind`, `origin`) is a property or config key, not a symbol,
    and gets no placeholder; nor does a bare dunder (`__init__`), which every class has -- qualified
    (`Config.__call__`) it is one symbol like any other."""
    if "." not in name and name.startswith("__") and name.endswith("__"):
        return False
    return "." in name or call or _looks_like_identifier(name)


def _looks_like_identifier(name: str) -> bool:
    """Whether a bare name reads as code rather than an English word: long enough, with a `_` or a
    capital letter."""
    return len(name) >= _MIN_BARE_NAME and ("_" in name or name.lower() != name)


def _placeholder_id(proj: str, name: str) -> str:
    """A placeholder's id: the project and the name as the documents write it (`Ledger.post`). One node
    per name, shared by every section of the project that names it."""
    return f"{PLACEHOLDER_SCHEME}{proj}/{name}"


def _match_path(text: str, proj, paths) -> tuple[str, str] | None:
    """The source file a repo-relative path names: an exact path, or the one file whose path ends
    with it (`core/ingest.py` -> `packages/core/src/auryn/core/ingest.py`). None when ambiguous."""
    if not text or ("/" not in text and "." not in text):
        return None
    text = text.removeprefix("./")
    hits = {(label, nid) for p, label, nid in paths.get(proj, {}).get(posixpath.basename(text), [])
            if p == text or p.endswith("/" + text)}
    return hits.pop() if len(hits) == 1 else None


def _resolve_link(writer: GraphWriter, schema: Schema, href: str, from_path: str, proj: str, paths,
                  owners: Owners) -> list[tuple[tuple[str, str], str]]:
    """The code a relative link to a code file MENTIONS, each target with how it matched. Links to
    documents are the producer's LINKS_TO; URLs leave the repo."""
    if is_external(href):
        return []
    path, fragment = split_target(href)
    resolved = resolve_path(from_path, path) if path else None
    if resolved is None or resolved.endswith(DOCUMENT_SUFFIXES):
        return []
    hits = {(label, nid) for p, label, nid in paths.get(proj, {}).get(posixpath.basename(resolved), [])
            if p == resolved}
    if len(hits) != 1:
        return []
    lines = line_range(fragment)
    if lines:
        symbol = _innermost_symbol(writer, schema, resolved, lines, proj, owners)
        if symbol:
            return [(symbol, "line")]
    return [(hits.pop(), "path")]


def _innermost_symbol(writer: GraphWriter, schema: Schema, path: str, lines: tuple[int, int], proj: str,
                      owners: Owners) -> tuple[str, str] | None:
    """The smallest symbol of `proj` whose own file is `path` and that holds all of `lines`, or None: a range
    no one symbol holds links the file. A symbol the walk reaches through a containment edge but that is
    defined in another file (a Go method of a type in `path`, written in `ops.go`) is not one of its symbols."""
    lo, hi = lines
    params = {"p": path, "lo": lo, "hi": hi, "labels": list(SYMBOL_LABELS)}
    holding: dict[str, tuple[int, str]] = {}
    for q in _LINE_QUERIES:
        for nid, label, start, end in writer.ro_query(q, params).result_set:
            if nid is None or proj not in owners.of(str(nid)) or start is None or end is None:
                continue
            holding.setdefault(str(nid), (int(end) - int(start), str(label)))
    if not holding:
        return None
    files = doc_links.symbol_files(writer, schema, sorted(holding))
    best: tuple[int, str, str] | None = None
    for nid, (size, label) in holding.items():  # first seen wins a tie, as the walk orders them
        if files.get(nid, path) == path and (best is None or size < best[0]):
            best = (size, label, nid)
    return (best[1], best[2]) if best else None


# -- reconcile ------------------------------------------------------------------------------------------


def _lookup_names(refs) -> set[str]:
    """The last segment of every placeholder's name, in the exact, lower and upper case it might be
    stored in -- the one batched lookup reconciliation needs."""
    names: set[str] = set()
    for ref in refs:
        last = ref.name.rsplit(".", 1)[-1]
        names.update((last, last.lower(), last.upper()))
        if ref.imported:  # its top module: is the import from the project's own code?
            names.add(ref.name.split(".", 1)[0])
    return names


def _named(ref: _Ref, symbols) -> list[Candidate]:
    """The symbols of the placeholder's project whose name is the last part of its name."""
    last = ref.name.rsplit(".", 1)[-1]
    return [c for c in symbols.get(ref.proj, {}).get(last.lower(), []) if same_name(c.name, last)]


def _bare(found: list[Candidate]) -> list[Candidate]:
    """The ones a bare name can mean: not a container or a member, and a constant only when exported."""
    return [c for c in found if c.label not in CONTAINER_LABELS and c.label not in MEMBER_LABELS
            and (c.label not in CONST_LABELS or c.name[:1].isupper())]


def _container_ids(refs, symbols) -> list[str]:
    """The candidates whose containers reconciliation reads: every candidate of a qualified name (its
    container chain decides the match) and of a bare name several symbols share (their parents tell
    overloads and nested symbols from distinct ones). A bare name with one candidate needs neither, and
    most names are that, so loading only these saves the stitch's most expensive query."""
    ids: set[str] = set()
    for ref in refs:
        found = _named(ref, symbols)
        if "." in ref.name:
            ids.update(c.id for c in found)
        elif len(bare := _bare(found)) > 1:
            ids.update(c.id for c in bare)
    return sorted(ids)


def _reconcile(refs: dict[str, _Ref], symbols, containers: Containers, files: dict[str, str],
               found: list[tuple[int, GraphEdge]], outcome: dict[str, int]) -> _Unresolved:
    """Link each name the documents write to the symbols it matches, adding the edges to `found` and the
    counts to `outcome`; return the names that keep their placeholder."""
    all_kinds = _all_kinds()
    unresolved: _Unresolved = {}
    for pid, ref in refs.items():
        pool, how = _candidates(ref, symbols, containers, files)
        symbols_of, keys = symbol_keys(pool, containers)
        distinct = len(keys)
        if not distinct and "." not in ref.name and ref.module_files is None and (named := _named(ref, symbols)):
            # A bare name only a member, a module or an unexported constant has: the code exists, so the
            # mention isn't stale -- held back like the other bare kinds, never `not_found`.
            unresolved[pid] = (ref, len({c.id for c in named}), True)
            continue
        if not 1 <= distinct <= MAX_LINKED_CANDIDATES:
            unresolved[pid] = (ref, distinct, False)
            continue
        linked = [m for m in ref.mentions if all_kinds or not _off_kind(ref, how, distinct, m[4])]
        if len(linked) < len(ref.mentions):
            unresolved[pid] = (replace(ref, mentions=[m for m in ref.mentions if m not in linked]), distinct, True)
        if not linked:
            continue
        if distinct == 1:
            outcome["resolved"] += 1
            for seq, label, did, text, via in linked:
                for c in symbols_of:
                    found.append((seq, edge(label, did, (c.label, c.id), via, how, text)))
        else:
            # Several symbols share the name: link to every one, each edge marked with how many there
            # are, so a reader sees all of them and can tell an exact link from a shared name.
            outcome["linked_to_several"] += 1
            for seq, label, did, text, via in linked:
                for c in symbols_of:
                    found.append((seq, edge(label, did, (c.label, c.id), via, "several", text, candidates=distinct)))
    return unresolved


def _module_symbol_files(writer: GraphWriter, schema: Schema, symbols, refs) -> dict[str, str]:
    """The file of each symbol a JavaScript import's name could mean: whether it is in the module the import
    names is decided by its file. A symbol stored as not exported is no export of that module."""
    ids = sorted({c.id for ref in refs.values() if ref.module_files is not None
                  for c in _bare(_named(ref, symbols))})
    if not ids:
        return {}
    files = doc_links.symbol_files(writer, schema, ids)
    unexported = {str(row[0]) for i in range(0, len(ids), CHUNK) for row in writer.ro_query(
        "MATCH (n) WHERE n.id IN $ids AND n.is_exported = false RETURN n.id", {"ids": ids[i:i + CHUNK]}
    ).result_set}
    return {nid: path for nid, path in files.items() if nid not in unexported}


def _candidates(ref: _Ref, symbols, containers: Containers, files: dict[str, str]) -> tuple[list[Candidate], str]:
    """The symbols of the placeholder's project its name could mean, and how they matched:

    - `Ledger.post`: the symbol whose qualified name or container chain ends with it (`name`); a member
      may be a method, a field or a constant (`Route.name`).
    - `request.form`: when the exact name matches nothing and the part before the member reads as a
      variable (lower-case first letter), the members of a type with that name in any case or underscore
      style -- `request` -> `Request`, `web_socket` -> `WebSocket` (`variable`).
    - An import whose module path matches nothing falls back to its last name, as a bare name would
      (`import`) -- only when its top module is the project's own (a re-export, `from pkg import Name`);
      an example's made-up module (`from example import app`) names nothing here.
    - A JavaScript import names its symbol in the module it imports from, and no other (`import`): a
      module that is not in the project, or an alias, names nothing.
    - A bare name: any symbol of that name that is not a container or a member (`name`)."""
    parts = tuple(ref.name.split("."))
    found = _named(ref, symbols)
    bare = _bare(found)
    if ref.module_files is not None:
        return [c for c in bare if files.get(c.id) in ref.module_files], "import"
    if len(parts) == 1:
        return bare, "name"
    exact = [c for c in found if qualified_match(c, parts, containers)]
    if exact:
        return exact, "name"
    if parts[-2][:1].islower() and not ref.imported:  # an import's path is modules, not a variable
        owned = [c for c in found if c.label not in CONTAINER_LABELS and _owned_by(c, parts[-2], containers)]
        if owned:
            return owned, "variable"
    if ref.imported and _is_project_container(symbols, ref.proj, parts[0]):
        # A re-export comes from inside the package it is imported from: `from pkg.sub import Name` is a
        # `Name` under `pkg.sub`, never one elsewhere in the project (`typing.get_origin` is not the
        # project's own `get_origin` because the project also has a `typing.py`).
        return [c for c in bare if _inside(c, parts[:-1], containers)], "import"
    return [], "name"


def _inside(c: Candidate, module: tuple[str, ...], containers: Containers) -> bool:
    """Whether the candidate sits under the dotted `module` -- by its stored qualified name, or by a chain
    of the code containers above it."""
    chains = [c.qualified.split(".")] if c.qualified else []
    chains += [list(chain) for chain in containers.code_chains.get(c.id, ())]
    return any(len(chain) > len(module) and tuple(chain[:len(module)]) == module for chain in chains)


def _off_kind(ref: _Ref, how: str, distinct: int, via: str) -> bool:
    """Whether a mention is of a kind that does not link by default: a name several symbols share, or a
    bare name (`charge_card`, not `Ledger.charge_card`) -- the kinds whose links name the wrong symbol too
    often, mostly a library's or another system's thing the project also has a symbol for."""
    if distinct > 1:
        return True
    return via == "code_span" and how == "name" and "." not in ref.name


def _is_project_container(symbols, proj: str, name: str) -> bool:
    """Whether a module or package of the project carries this name -- so an import from it that names
    no symbol by its full path is a re-export of the project's own code, not an example's made-up module."""
    return any(c.label in CONTAINER_LABELS and c.name == name for c in symbols.get(proj, {}).get(name.lower(), ()))


def _owned_by(c: Candidate, variable: str, containers: Containers) -> bool:
    """Whether the candidate's direct container is the type a variable of that name holds."""
    want = _squash(variable)
    return any(len(chain) >= 2 and _squash(chain[-2]) == want for chain in containers.chains.get(c.id, ()))


def _squash(name: str) -> str:
    return name.replace("_", "").lower()


# -- doc-comment links ----------------------------------------------------------------------------------


def _doc_comment_links(links: doc_links.CommentLinks, symbols, containers: Containers,
                       found: list[tuple[int, GraphEdge]], unresolved: _Unresolved) -> dict[str, int]:
    """Link each documented symbol to what its doc comment names, adding the edges to `found`; a link that
    matches nothing (or too many) joins the documents' unresolved names, one placeholder per name and
    project. Return the counts for the log."""
    outcome = {"doc_links": len(links.links), "doc_links_resolved": 0, "doc_links_several": 0}
    for link, targets, how, distinct in links.resolve(symbols, containers):
        if targets and distinct <= MAX_LINKED_CANDIDATES:
            outcome["doc_links_resolved" if distinct == 1 else "doc_links_several"] += 1
            for c in targets:
                if c.id == link.src:
                    continue  # the doc names its own symbol
                found.append((link.seq, edge(link.label, link.src, (c.label, c.id), "doc_link", how, link.text,
                                             candidates=distinct if distinct > 1 else None)))
            continue
        pid = _placeholder_id(link.proj, link.placeholder)
        if pid not in unresolved:
            # A name the documents resolved keeps its edges; this link waits under a placeholder of its own.
            unresolved[pid] = (_Ref(link.proj, link.placeholder, False), distinct, False)
        unresolved[pid][0].mentions.append((link.seq, link.label, link.src, link.text, "doc_link"))
    return outcome


# -- placeholders ---------------------------------------------------------------------------------------


def _placeholders(writer: GraphWriter, schema: Schema, unresolved: _Unresolved,
                  found: list[tuple[int, GraphEdge]], outcome: dict[str, int]) -> dict[str, dict]:
    """The placeholder node of each name that stays unresolved, by id, with its reason counted in
    `outcome`; every mention of it goes to `found` as an edge to the placeholder."""
    external = _external_names(writer, schema, [ref for ref, n, _off in unresolved.values() if n == 0])
    placeholders: dict[str, dict] = {}
    for pid, (ref, distinct, off) in unresolved.items():
        reason = _reason(ref, distinct, off, external)
        if reason == "not_found" and _not_code(ref.name):
            continue
        outcome[reason] += 1
        placeholders[pid] = {"name": ref.name, "resolved": False, "reason": reason, "candidates": distinct}
        for seq, label, did, text, via in ref.mentions:
            found.append((seq, edge(label, did, (PLACEHOLDER_LABEL, pid), via, "placeholder", text)))
    return placeholders


def _not_code(name: str) -> bool:
    """Whether a name that matches nothing is a file name (`config.yaml`) or a prose abbreviation whose
    parts are single letters (`i.e`): no placeholder, as for a word."""
    parts = name.split(".")
    return len(parts) > 1 and (parts[-1].lower() in _FILE_EXTENSIONS or all(len(p) == 1 for p in parts))


def _reason(ref: _Ref, distinct: int, off: bool, external: tuple[set[str], set[str]]) -> str:
    """Why a name keeps its placeholder: its kind of mention is off by default, more symbols share it than
    link, a library defines it, or nothing does."""
    if off:
        return "kind_off"
    if distinct > 1:
        return "ambiguous"
    if _is_external(ref, external):
        return "external"
    return "not_found"


def _external_names(writer: GraphWriter, schema: Schema, refs: list[_Ref]) -> tuple[set[str], set[str]]:
    """The dotted module paths and the symbol names the code imports from outside the graph -- the
    `extern://` placeholders the language ingestors leave for a library (ADR 0004), looked up by name."""
    names = {part for ref in refs for part in ref.name.split(".")}
    modules: set[str] = set()
    symbols: set[str] = set()
    labels = [label for label in (*_EXTERN_LABELS, *CONTAINER_LABELS) if label in schema.labels]
    if not names or not labels:
        return modules, symbols
    rows = writer.ro_query(
        by_label(labels, "MATCH (n:{label}) WHERE n.name IN $names AND n.id STARTS WITH 'extern://' "
                         f"AND NOT n.id STARTS WITH '{PLACEHOLDER_SCHEME}' "
                         "RETURN '{label}' AS label, n.id AS id, n.name AS name"),
        {"names": sorted(names)},
    ).result_set
    for label, nid, name in rows:
        symbols.add(str(name))
        if label in CONTAINER_LABELS:
            path = str(nid).split("://", 1)[1].split("/", 1)[-1]
            parts = re.split(r"::|[./#]", path)
            modules.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    return modules, symbols


def _is_external(ref: _Ref, external: tuple[set[str], set[str]]) -> bool:
    """Whether the name is under an imported library module (`anyio.to_thread.run_sync`,
    `functools.partial`), or is a bare name a library defines (`ContextVar`)."""
    modules, symbols = external
    parts = ref.name.split(".")
    if len(parts) > 1:
        return parts[0] in modules
    return ref.name in symbols


def _apply(writer: GraphWriter, schema: Schema, placeholders: dict[str, dict],
           edges: dict[tuple[str, str], GraphEdge]) -> dict:
    """Diff the target layer against the graph and write the difference: edges and placeholders compare
    by endpoint ids and the `_fingerprint` every write stores, so an unchanged one is never rewritten."""
    have_edges = {
        (str(a), str(b)): fp for a, b, fp in writer.ro_query(
            "MATCH (d)-[r:MENTIONS]->(t) WHERE r.provenance = $p RETURN d.id, t.id, r._fingerprint",
            {"p": PROVENANCE},
        ).result_set
    }
    have_nodes: dict[str, str] = {}
    if PLACEHOLDER_LABEL in schema.labels:
        have_nodes = {
            str(pid): fp for pid, fp in writer.ro_query(
                f"MATCH (p:{PLACEHOLDER_LABEL}) WHERE p.id STARTS WITH $s RETURN p.id, p._fingerprint",
                {"s": PLACEHOLDER_SCHEME},
            ).result_set
        }

    stale_edges = [list(k) for k in have_edges if k not in edges]
    write_edges = [e for k, e in edges.items() if have_edges.get(k) != fingerprint(e.properties)]
    stale_nodes = [pid for pid in have_nodes if pid not in placeholders]
    write_nodes = [GraphNode(PLACEHOLDER_LABEL, {"id": pid}, props) for pid, props in placeholders.items()
                   if have_nodes.get(pid) != fingerprint(props)]

    for i in range(0, len(stale_edges), CHUNK):
        writer.query(
            f"UNWIND $pairs AS pr MATCH (a:{SHARED_NODE_LABEL} {{id: pr[0]}})-[r:MENTIONS]->"
            f"(b:{SHARED_NODE_LABEL} {{id: pr[1]}}) WHERE r.provenance = $p DELETE r",
            {"pairs": stale_edges[i:i + CHUNK], "p": PROVENANCE},
        )
    if write_nodes or write_edges:
        writer.setup_schema(PLACEHOLDER_SCHEMAS, MENTIONS_SCHEMAS)
    if write_nodes:
        writer.merge_nodes(write_nodes)
    if write_edges:
        writer.merge_edges(write_edges)
    for i in range(0, len(stale_nodes), CHUNK):
        writer.query(f"UNWIND $ids AS i MATCH (p:{PLACEHOLDER_LABEL} {{id: i}}) DETACH DELETE p",
                     {"ids": stale_nodes[i:i + CHUNK]})
    return {
        "edges_written": len(write_edges), "edges_removed": len(stale_edges),
        "placeholders_written": len(write_nodes), "placeholders_removed": len(stale_nodes),
    }
