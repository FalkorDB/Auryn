"""The `docs` stitch -- the documentation layer's seam into the code graph (ADR 0009).

A document or section LINKS_TO the code it names, resolved against the finished code graph, scoped to the
document's own project (a shared graph holds many repos), with the matching rules in matching.py. What a
document names:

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
  the document, or of one it re-exports from; a module the project lacks, or a path alias, names nothing.
- A path: a relative link to a code file (`[billing](../src/billing.py)`) or a code span holding one
  (`src/billing.py`) links to that file; a link with a line fragment (`billing.py#L40`, `#L40-L52`)
  links to the innermost symbol holding all those lines instead, or to the macro, constant or field
  written there, and to the file when there is none.

Each edge is `LINKS_TO {provenance: docs-stitch}`, the producer's edge between documents with the stitch's
provenance; its `via` says how the name was written (`link`, `code_span`, `import`).

For these it reads what every ingestor writes -- a symbol's `name`, stored `qualified_name` or
`dotted_path`, containment edges (`HAS_*`, `DEFINES`, `DEFINED_IN`), `line_start`/`line_end` and
`file_path`, and a file's `path`/`file_path` -- plus the `extern://` placeholders a language ingestor
leaves for a library, so every language resolves the same way, whatever it calls its containers.

Every name becomes a placeholder node first (`extern://doc/<project>/<name>`, `resolved: false`); a name
that matches exactly one symbol is folded into it, and a name a few symbols share (up to
`MAX_LINKED_CANDIDATES`) links to each of them, every edge marked `resolution: several` with the count.
Overloads (one name under one container) and a symbol nested in a same-named one (a Julia function and
its method) count as one. Names compare exactly, except that a name stored in upper case -- how PL/SQL
and SQL fold identifiers (`COMPUTE_TOTAL`) -- matches any case. A name matching no symbol keeps its
placeholder (`reason: not_found`): a doc naming code that is gone shows as stale. A library's name
(`external`) and one too many symbols share (`ambiguous`) link to nothing and leave no node; the stitch
log counts them.

Two kinds of document mention point at the wrong symbol too often to link by default: a bare name
(`Backup` in a doc about a Kubernetes resource the project also models as a type) and a name several
symbols share, however it is written. They link to nothing and leave no node (`kind_off` in the stitch
log); ``AURYN_DOC_LINKS=all`` links them as described above. A bare name that only a member, a module or
an unexported constant has (a class's `EXECUTABLE_LANGUAGES` field) is held back the same way, even with
``all``: the code exists, so it is never `not_found`. So is a name the graph can't tell about: a constant of
a Python module (`app.core.MAX_RETRIES`), and a JavaScript import of a module's constant or from a module
that re-exports. A path or a link to a code file links by default, and so does a qualified name, a
variable's member (`request.form`) or an import that matches one symbol.

Graph-only + idempotent: it owns its layer (the `docs-stitch`-provenanced LINKS_TO edges and the
`extern://doc/` placeholders), computed from the current graph, so docs-first vs code-first ingestion
converge and a resync self-corrects. A document that still names a renamed symbol keeps a `not_found`
placeholder -- a stale mention.

A sync re-reads only the documents its changes reach (`_affected`): one the sync changed; one whose names
look up a name a changed file now gives a symbol (a function added or renamed); and one whose names
matched code in a changed file, or whose paths name one (a function removed or moved). Each read document
records those names and files (`RESOLUTION_REFS`, indexed), and the docs sync records the paths every sync
changed (`STITCH_PATHS`), so finding them is a lookup. One that lost a link (`STITCH_LINKS`) is read again
too: a sync may give a symbol a new id in a file that didn't change (a new `__init__.py` renames the Python
modules under it; a C# sync writes the whole project again). So is one with a name that has become a
library's, or no longer is one (`STITCH_LIBRARY`). A name resolves from its own document and the code
alone -- an import and a code span of the same name are two names -- so a document read alone links as it
would with every other. When the changes aren't known (a first or a full docs read, a language of the
project that is new, didn't finish, was parsed again by another parser or just had its deep pass, another
`AURYN_DOC_LINKS` or other rules), every document is read."""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import logging
import os
import posixpath
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path

from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from auryn.core.graph_sync import fingerprint
from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_refs_value
from auryn.core.parser_version import DEEP_PARSE_VERSION, PARSE_VERSION
from auryn.ingestors.docs.ids import ID_PREFIX, project_id
from auryn.ingestors.docs.links import DOCUMENT_SUFFIXES, is_external, line_range, resolve_path, split_target
from auryn.ingestors.docs.matching import (
    CHUNK,
    CONST_LABELS,
    CONTAINER_HOPS,
    CONTAINER_LABELS,
    MACRO_LABELS,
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
    symbol_files,
    symbol_keys,
)
from auryn.ingestors.docs.schema import (
    STITCH_CODE,
    STITCH_EDGE_SCHEMAS,
    STITCH_LIBRARY,
    STITCH_LINKS,
    STITCH_PATHS,
)

__all__ = ["ALL_LINKS_ENV", "MAX_LINKED_CANDIDATES", "PLACEHOLDER_LABEL", "PLACEHOLDER_SCHEME", "PROVENANCE",
           "run", "stitch"]

logger = logging.getLogger("auryn.docs")

# A name the documents write as code that matches no symbol stays a placeholder node
# (ADR 0004's pattern: an unresolved reference is a node, `resolved: false`, keyed by what the reference
# says). The docs don't say what kind of symbol a name is, so the node has its own label.
PLACEHOLDER_LABEL = "CodeRef"
PLACEHOLDER_SCHEME = "extern://doc/"
PLACEHOLDER_SCHEMAS = [NodeSchema(label=PLACEHOLDER_LABEL, indexed_properties=("name",))]
# Setting it to `all` also links the kinds of mention that are off by default (see _off_kind).
ALL_LINKS_ENV = "AURYN_DOC_LINKS"

# Labels an ingestor gives a library symbol it leaves as an `extern://` placeholder.
_EXTERN_LABELS = ("Function", "Method", "Class", "Interface", "Struct")
_LIBRARY = f"n.id STARTS WITH 'extern://' AND NOT n.id STARTS WITH '{PLACEHOLDER_SCHEME}'"
# A file, as ingestors expose one: a `File` with `path`, or a module-per-file language's `Module` with
# `file_path` (Python) or `path` (TypeScript/JavaScript).
_SOURCE_FILE_NODES = (("File", "path"), ("Module", "file_path"), ("Module", "path"))

_MIN_BARE_NAME = 4
_IDENT_PATH = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")
_ANGLE = re.compile(r"([<>])")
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
_IS_MACRO = " OR ".join(f"n:{label}" for label in MACRO_LABELS)


def _in_lines(labels: str) -> str:
    """The end of a line query: `n`, of one of the labels in that parameter, holds the whole range, not just
    a part of it. A macro comes with its text (_last_line)."""
    return (f"n.line_start > 0 AND n.line_start <= $lo AND n.line_end >= $hi AND {semantic_label('n')} IN ${labels} "
            f"RETURN n.id, {semantic_label('n')}, n.line_start, n.line_end, "
            f"CASE WHEN {_IS_MACRO} THEN n.source END AS macro")


_NOT_SCOPE = " OR ".join(f"x:{label}" for label in SCOPE_LABELS)
# What the layer was built with, on the docs `Project`: the `AURYN_DOC_LINKS` setting and these rules.
_STITCH_STATE = "_stitch_state"
# The labels a name looks up (matching.read_symbols).
_LOOKUP_LABELS = (*SYMBOL_LABELS, *MACRO_LABELS, *CONTAINER_LABELS, *MEMBER_LABELS, *CONST_LABELS)
# What a line can be besides a symbol's: one declaration, usually on a line of its own.
_DECLARATION_LABELS = (*MACRO_LABELS, *CONST_LABELS, *MEMBER_LABELS)


def _line_queries() -> tuple[str, ...]:
    """The symbols holding a line range of a file, under every way an ingestor ties a symbol to its file:
    the symbol's own `file_path` (C, TypeScript); a walk down `DEFINES`/`HAS_*` from the file node that
    never enters a package or module (Python, Go, Rust, Java, C++, Bash); or a `DEFINED_IN` edge from the
    symbol or from the type that HAS it (PHP, Julia, Kotlin, and Swift/Ruby/C# methods).

    Only the walk down reads the macros, constants and fields too: the file DEFINES them or their type. A
    type that is only DEFINED_IN its files can go on in another one (a Swift extension, a reopened Ruby
    class), and a member there has lines but no file of its own: its lines would be read as this file's."""
    # The symbols' own labels, not every node: an unlabelled match scans the whole graph for each link.
    queries = [by_label(list(SYMBOL_LABELS), "MATCH (n:{label}) WHERE n.file_path = $p AND " + _in_lines("labels"))]
    for label, prop in _SOURCE_FILE_NODES:
        queries.append(
            f"MATCH pt = (f:{label})-[*1..3]->(n) WHERE f.{prop} = $p "
            f"AND all(r IN relationships(pt) WHERE {_CONTAINS.format(r='r')}) "
            f"AND none(x IN nodes(pt) WHERE x.id <> f.id AND ({_NOT_SCOPE})) AND "
            + _in_lines("walked")
        )
        queries.append(
            f"MATCH (o)-[:DEFINED_IN]->(f:{label}) WHERE f.{prop} = $p "
            "MATCH pt = (o)-[*0..2]->(n) WHERE all(r IN relationships(pt) WHERE type(r) STARTS WITH 'HAS_') AND "
            + _in_lines("labels")
        )
    return tuple(queries)


_LINE_QUERIES = _line_queries()


@dataclass
class _Ref:
    """One name the documents of a project write as code: the placeholder that stands for it until it
    resolves (`pid`), and every mention of it -- (order, document label, document id, text, via). An
    import and a code span writing the same name are two names, each resolved by its own rules, so a
    name resolves the same whichever documents are read. A JavaScript import names its symbol in one
    module: `module_files` are the project's files that module can be, as (path, id), the likeliest first
    (none when it is not one of them), and the name is only that module's."""

    proj: str
    name: str
    call: bool
    imported: bool = False  # named by an import in a code block: explicit, so no shape filter
    mentions: list[tuple[int, str, str, str, str]] = field(default_factory=list)
    module_files: tuple[tuple[str, str], ...] | None = None
    pid: str = ""


# A name that links to no symbol, by its key in the names: the name, how many distinct symbols matched
# it, and whether it is held back only because its kind of mention is off by default.
_Unresolved = dict[tuple[str, bool], tuple[_Ref, int, bool]]


def run(writer: GraphWriter, repo, target_sha: str) -> dict | None:
    """GraphEnrichment entrypoint. `repo` is unused -- the stitch reads only the finished graph and the
    paths the docs sync recorded. It re-reads only the documents a sync's changes reach; with no
    `target_sha` (a rerun after `auryn forget`) every document. Returns None when there's nothing to do
    (no documents)."""
    return stitch(writer, full=not target_sha)


def stitch(writer: GraphWriter, *, full: bool = True) -> dict | None:
    """Rebuild the docs layer's code seam in four steps, as ADR 0004 links code across repos:

    0. **What to read.** With `full`, every document. Otherwise, per project, only the documents the
       changes since the stitch last ran reach (`_affected`), or all of them when those aren't known.
    1. **Placeholders.** Every name a read document writes as code -- an inline code span, or an import
       in a code block -- becomes a placeholder (`extern://doc/<project>/<name>`, `resolved: false`),
       and each document or section naming it links to it. Paths and links to code files are explicit
       references, not names: they link directly or not at all.
    2. **Reconcile.** A placeholder whose name matches exactly one symbol of the project is folded into
       it: its links move to the real symbol and the placeholder goes. A name 2..MAX_LINKED_CANDIDATES
       symbols share links to every one of them (`resolution: several`, `candidates` on each edge). A
       bare name and a name several symbols share link only with ``AURYN_DOC_LINKS=all``. A name nothing
       defines keeps its placeholder (`reason: not_found`). Every other name that does not link is only
       counted, by why: `kind_off` (a kind of mention that is off by default), `ambiguous` (more symbols
       than that) or `external` (a library the code imports, not this project's code).
    3. **Delta.** The read documents' edges are computed in memory and diffed against theirs in the graph
       by fingerprint; only added, changed and removed edges and placeholders are written, and a
       placeholder no document links to any more goes. A sync that changed no document and no named
       symbol writes nothing."""
    try:
        state = _layer_state()
        groups = _docs_projects(writer, state)
    except Exception as e:
        if "empty key" in str(e).lower():
            return None  # an empty graph -> nothing to stitch
        raise  # anything else is a failure: reported, so the next sync retries
    if not groups:
        # Every edge of the layer starts at a document, and a document goes with its edges: with none
        # left, only placeholders can remain. A graph that never had documents reads nothing more.
        removed = _remove_placeholders(writer)
        return {"placeholders_removed": removed} if removed else None

    schema = read_schema(writer)
    existing = _existing_placeholders(writer, schema)
    whole = sorted(proj for proj, g in groups.items() if full or not g.known(state))
    everything = len(whole) == len(groups)
    chosen: set[str] = set()
    for proj, g in groups.items():
        if proj not in whole:
            chosen |= _affected(writer, schema, proj, g.paths or set())
    libraries = _Libraries(writer, schema)
    if not everything:
        chosen |= _lost_links(writer) | _library_changed(writer, existing, libraries)
    prefixes = [ID_PREFIX] if everything else [f"{project_id(proj)}/doc/" for proj in whole]
    docs = _documents(writer, prefixes, sorted(chosen))

    outcome = {"resolved": 0, "linked_to_several": 0, "kind_off": 0, "ambiguous": 0, "external": 0,
               "not_found": 0}
    found: list[tuple[int, GraphEdge]] = []
    refs: dict[tuple[str, bool], _Ref] = {}
    keys: dict[str, set[str]] = defaultdict(set)
    placeholders: dict[str, dict] = {}
    library: dict[str, set[str]] = defaultdict(set)
    if docs:
        owners = read_owners(writer, schema, {project_of(d[1]) for d in docs})
        # Each edge keeps its position in the documents: when two references reach one target, the first
        # one is recorded.
        order = itertools.count()
        found, refs = _document_names(writer, schema, docs, owners, order, keys)

        # One batched lookup of every name, then the containers of the candidates whose match depends on
        # them.
        symbols = read_symbols(writer, schema, owners, _lookup_names(refs.values()))
        containers = read_containers(writer, schema, _container_ids(refs.values(), symbols))
        unresolved = _reconcile(refs, symbols, containers, _module_symbol_files(writer, schema, symbols, refs),
                                _js_modules(writer, refs), found, outcome)
        placeholders = _placeholders(unresolved, libraries, found, outcome, library)
        _code_keys(writer, schema, refs, symbols, keys)

    edges: dict[tuple[str, str], GraphEdge] = {}
    for _seq, e in sorted(found, key=lambda f: f[0]):
        edges.setdefault((e.from_key["id"], e.to_key["id"]), e)
    changes = _apply(writer, schema, {d[1] for d in docs}, everything, placeholders, edges, existing)
    _write_keys(writer, docs, keys, Counter(source for source, _target in edges), library)
    _record(writer, groups, state)
    logger.info("docs stitch: read %d document node(s) (%s); %d LINKS_TO edge(s) from them; names %s; writes %s",
                len(docs), "all" if everything else f"all of {len(whole)} project(s)" if whole else "changed",
                len(edges), outcome, changes)
    return {"documents": len(docs), "links_to_edges": len(edges), "names": len(refs), **outcome, **changes}


def _all_kinds() -> bool:
    """Whether the user asked to link the kinds of mention that are off by default (``AURYN_DOC_LINKS=all``)."""
    return os.environ.get(ALL_LINKS_ENV, "").strip().lower() == "all"


# -- document names and links ---------------------------------------------------------------------------


def _documents(writer: GraphWriter, prefixes: list[str], ids: list[str]) -> list[tuple]:
    """The label, id, path, code spans, links, imports and what the stitch stored (`RESOLUTION_REFS`,
    `STITCH_LINKS`, `STITCH_LIBRARY`) of the documents and sections under `prefixes` and of those with `ids`."""
    ret = (f"RETURN d.id, d.path, d.code_spans, d.links, d.imports, d.{RESOLUTION_REFS}, d.{STITCH_LINKS}, "
           f"d.{STITCH_LIBRARY}")
    out = []
    for label in ("Document", "Section"):
        rows = [row for prefix in prefixes for row in writer.ro_query(
            f"MATCH (d:{label}) WHERE d.id STARTS WITH $p {ret}", {"p": prefix}).result_set]
        if ids:  # on the shared id index
            rows += ro_rows_chunked(writer, f"MATCH (d:{SHARED_NODE_LABEL}) WHERE d.id IN $ids AND d:{label} {ret}",
                                    {"ids": ids}, "ids")
        seen: set[str] = set()
        for did, path, spans, links, imports, *stored in rows:
            if str(did) not in seen:
                seen.add(str(did))
                out.append((label, str(did), str(path or ""), spans or [], links or [], imports or [], stored))
    return out


def _document_names(writer: GraphWriter, schema: Schema, docs, owners: Owners, order,
                    keys: dict[str, set[str]]) -> tuple[list[tuple[int, GraphEdge]], dict[tuple[str, bool], _Ref]]:
    """The edges the documents' links and paths make directly, each with its position, and every name
    they write as code, by placeholder id and whether an import writes it. Adds to `keys` the file name
    (`b:`) of every path a document writes, found or not: a change to that file re-reads the document."""
    paths = _code_paths(writer, owners) if docs else {}
    found: list[tuple[int, GraphEdge]] = []
    refs: dict[tuple[str, bool], _Ref] = {}
    for label, did, path, spans, links, imports, _stored in docs:
        proj = project_of(did)
        # Links first: `[`billing.py`](../src/billing.py)` names one file twice, and the link is the
        # explicit reference, so it is the one recorded.
        for href in links:
            target = None if is_external(href) else split_target(href)[0]
            resolved = resolve_path(path, target) if target else None
            if resolved and not resolved.endswith(DOCUMENT_SUFFIXES):
                keys[did].add(f"b:{posixpath.basename(resolved)}")
            for target, how in _resolve_link(writer, schema, href, path, proj, paths, owners):
                found.append((next(order), edge(label, did, target, "link", how, href)))
        for span in spans:
            text = span.strip()
            if " " not in text and ("/" in text or "." in text):  # a path _match_path looks up
                keys[did].add(f"b:{posixpath.basename(text.removeprefix('./'))}")
            file_hit = _match_path(text, proj, paths) if " " not in text else None
            if file_hit:
                found.append((next(order), edge(label, did, file_hit, "code_span", "path", span)))
                continue
            token = _symbol_token(span)
            if not token or not _names_a_symbol(*token):
                continue
            pid = _placeholder_id(proj, token[0])
            ref = refs.setdefault((pid, False), _Ref(proj, token[0], token[1], pid=pid))
            ref.mentions.append((next(order), label, did, span, "code_span"))
        for entry in imports:  # an import in a code block names one symbol by its module path
            module, sep, name = entry.rpartition("::")
            if sep:  # a JavaScript import names the module it comes from, which the document resolves
                key, files = _module_files(module, path, proj, paths)
                if not module.startswith(_ALIAS_PREFIXES):
                    keys[did].add(_JS_KEY)
                pid = _placeholder_id(proj, f"{key}::{name}")
                ref = refs.setdefault((pid, True), _Ref(proj, name, False, True, module_files=files, pid=pid))
            else:
                pid = _placeholder_id(proj, entry)
                ref = refs.setdefault((pid, True), _Ref(proj, entry, False, True, pid=pid))
            ref.mentions.append((next(order), label, did, name, "import"))
    return found, refs


# What a JavaScript import may leave out of its module's file name, in the order TypeScript tries them. It never
# leaves out `.mts` or `.cts`, but an example may.
_MODULE_SUFFIXES = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
# TypeScript names the file it builds: `./store.js` is `store.ts`.
_BUILT_FROM = {".js": (".ts", ".tsx", ".d.ts"), ".jsx": (".tsx", ".d.ts"), ".mjs": (".mts", ".d.mts"),
               ".cjs": (".cts", ".d.cts")}
# Among a document's keys: it has a JavaScript import. A module between the two decides what the import names
# (`_JsModule`), so the document is read again when any JavaScript or TypeScript file changes.
_JS_KEY = "js:"
# A JavaScript path alias (`@/lib`, `~/lib`) has no base the document can resolve it against.
_ALIAS_PREFIXES = ("@/", "~/")


def _module_files(module: str, from_path: str, proj: str, paths) -> tuple[str, tuple[tuple[str, str], ...]]:
    """The module a JavaScript import names, as the repo-relative path it resolves to (its placeholder's key),
    and the project's files it can be, as (path, id), in the order TypeScript tries them: the file itself, the
    one it is built from, `<module>.<ext>`, then `<module>/index.<ext>`. A module that resolves to no file, or
    an alias or a path with no document to resolve it from, is no file."""
    if not from_path or module.startswith(_ALIAS_PREFIXES):
        return module, ()
    resolved = resolve_path(from_path, module)
    if resolved is None:
        return module, ()
    stem, ext = posixpath.splitext(resolved)
    wanted = [resolved, *(stem + e for e in _BUILT_FROM.get(ext, ())), *(resolved + e for e in _MODULE_SUFFIXES),
              *(f"{resolved}/index{e}" for e in _MODULE_SUFFIXES)]
    # Only a JavaScript or TypeScript file exports a JavaScript import's name: `./other.py` is no module.
    return resolved, tuple((p, nid) for want in wanted if posixpath.splitext(want)[1] in _MODULE_SUFFIXES
                           for p, _label, nid in paths.get(proj, {}).get(posixpath.basename(want), []) if p == want)


@dataclass(frozen=True)
class _JsModule:
    """What the graph keeps of a JavaScript or TypeScript module besides the symbols it defines: the names of
    its other values (`export const LIMIT = 5` is no node), and the ids of the modules it re-exports from
    (`export * from "./a"`, `export { a } from "./a"`) and of those it only imports from. The names it
    re-exports are not kept."""

    path: str
    values: frozenset[str]
    passes_on: tuple[str, ...]
    imports: tuple[str, ...]


def _js_modules(writer: GraphWriter, refs: dict[tuple[str, bool], _Ref]) -> dict[str, _JsModule]:
    """By id, the modules the documents' JavaScript imports name, those they re-export from, directly or through
    another, and those the first ones import from."""

    def read(ids: set[str]) -> dict[str, _JsModule]:
        rows: dict[str, tuple[str, list[str], set[str], set[str]]] = {}
        for nid, path, values, kind, target in ro_rows_chunked(
                writer, f"MATCH (m:{SHARED_NODE_LABEL}) WHERE m.id IN $ids OPTIONAL MATCH (m)-[r:IMPORTS]->(t) "
                "RETURN m.id, m.path, m._value_names, r.kind, t.id", {"ids": sorted(ids)}, "ids") if ids else ():
            row = rows.setdefault(str(nid), (str(path or ""), values or [], set(), set()))
            if target is not None:
                row[2 if kind == "reexport" else 3].add(str(target))
        return {nid: _JsModule(path, frozenset(values), tuple(sorted(passes_on)), tuple(sorted(imports)))
                for nid, (path, values, passes_on, imports) in rows.items()}

    named = {nid for ref in refs.values() for _path, nid in ref.module_files or ()}
    out = read(named)
    beside = {nid for module in out.values() for nid in module.imports}
    seen = set(named)
    while todo := {nid for module in out.values() for nid in module.passes_on} - seen:
        seen |= todo
        out.update(read(todo))
    return {**read(beside - seen), **out}


def _passed_on(start: str, modules: dict[str, _JsModule]) -> set[str]:
    """The files of the modules the one with that id re-exports from, directly or through another."""
    seen, queue = {start}, [start]
    while queue:
        module = modules.get(queue.pop())
        new = set(module.passes_on) - seen if module else set()
        seen |= new
        queue += new
    return {modules[nid].path for nid in seen - {start} if nid in modules}


def _code_paths(writer: GraphWriter, owners: Owners) -> dict[str, dict[str, list[tuple[str, str, str]]]]:
    """Every non-document source file of the stitched projects, by project and basename: its path, label
    and id. A file that is both a `File` and a `Module` (Lean) is its `File`."""
    found: dict[str, dict[str, set]] = {}
    files: set[tuple[str, str]] = set()
    for label, prop in _SOURCE_FILE_NODES:
        rows = writer.ro_query(
            f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL AND NOT n.id STARTS WITH $docs_prefix "
            f"RETURN n.id, n.{prop}",
            {"docs_prefix": ID_PREFIX},
        ).result_set
        for nid, path in rows:
            for proj in owners.of(str(nid)):
                if label == "File":
                    files.add((proj, str(path)))
                elif (proj, str(path)) in files:
                    continue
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
    s = _without_generics(s)
    for sep in ("::", "->", "#"):
        s = s.replace(sep, ".")
    if not _IDENT_PATH.match(s) or s in _NOT_SYMBOLS:
        return None
    return s, call


def _without_generics(s: str) -> str:
    """`s` less each `<...>` with all it holds (`Map<K, List<V>>` -> `Map`), in one pass however deep they nest.
    A `<` or `>` with no partner stays."""
    kept: list[str] = []
    opened: list[int] = []  # where in `kept` each `<` still open is
    for part in _ANGLE.split(s):
        if part == ">" and opened:
            del kept[opened.pop():]
            continue
        if part == "<":
            opened.append(len(kept))
        kept.append(part)
    return "".join(kept)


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
    """The code a relative link to a code file points at, each target with how it matched. Links to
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
    defined in another file (a Go method of a type in `path`, written in `ops.go`) is not one of its symbols.

    A macro, constant or field wins only when it is smaller than every symbol there (in `type P struct{ X int }`
    the line is the struct's) and the only one that small: of `Low, High int` the line names neither."""
    lo, hi = lines
    params = {"p": path, "lo": lo, "hi": hi, "labels": list(SYMBOL_LABELS),
              "walked": [*SYMBOL_LABELS, *_DECLARATION_LABELS]}
    holding: dict[str, tuple[int, str]] = {}
    for q in _LINE_QUERIES:
        for nid, label, start, end, macro in writer.ro_query(q, params).result_set:
            if nid is None or proj not in owners.of(str(nid)) or start is None or end is None:
                continue
            if str(label) in MACRO_LABELS:
                end = _last_line(int(start), macro)
                if end < hi:
                    continue
            holding.setdefault(str(nid), (int(end) - int(start), str(label)))
    if not holding:
        return None
    files = symbol_files(writer, schema, sorted(holding))
    best: tuple[int, str, str] | None = None
    declared: list[tuple[int, str, str]] = []
    for nid, (size, label) in holding.items():  # first seen wins a tie, as the walk orders them
        if files.get(nid, path) != path:
            continue
        if label in _DECLARATION_LABELS:
            declared.append((size, label, nid))
        elif best is None or size < best[0]:
            best = (size, label, nid)
    smallest = min((size for size, _label, _nid in declared), default=None)
    only = [d for d in declared if d[0] == smallest]
    if len(only) == 1 and (best is None or only[0][0] < best[0]):
        best = only[0]
    return (best[1], best[2]) if best else None


def _last_line(start: int, macro: str | None) -> int:
    """The last line of a macro, counted from its text: a C or C++ `Macro` node's `line_end` is one line too
    far, as the parser's `#define` holds its line break."""
    return start + str(macro or "").rstrip().count("\n")


# -- reconcile ------------------------------------------------------------------------------------------


def _lookup_names(refs) -> set[str]:
    """The last segment of every placeholder's name, in the exact, lower and upper case it might be
    stored in -- the one batched lookup reconciliation needs."""
    names: set[str] = set()
    for ref in refs:
        last = ref.name.rsplit(".", 1)[-1]
        names.update((last, last.lower(), last.upper(), *_module_names(ref)))
    return names


def _module_names(ref: _Ref) -> set[str]:
    """The names of modules a name's resolution looks up besides its own: an import's top module (is it the
    project's own code?), and the module a constant is written under (_python_constant)."""
    names = {ref.name.split(".", 1)[0]} if ref.imported else set()
    if owner := _constant_owner(ref):
        names.add(owner[-1])
    return names


# A module's constant, as Python and its documents write one: `MAX_RETRIES`, `_CACHE`, `__version__`.
_CONSTANT = re.compile(r"^(_*[A-Z][A-Z0-9_]*|__\w+__)$")


def _constant_owner(ref: _Ref) -> tuple[str, ...]:
    """What a constant's name is written under (`app.core.MAX_RETRIES` -> `app`, `core`); empty for any other name."""
    *owner, last = ref.name.split(".")
    return tuple(owner) if _CONSTANT.match(last) else ()


def _python_constant(ref: _Ref, symbols) -> bool:
    """Whether a name is a constant written under a Python module or package of the project
    (`app.core.MAX_RETRIES`): the Python ingestor makes no node of one."""
    owner = _constant_owner(ref)
    return bool(owner) and any(
        c.label in CONTAINER_LABELS and c.id.startswith("python://") and qualified_match(c, owner, Containers())
        for c in symbols.get(ref.proj, {}).get(owner[-1].lower(), ()))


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


def _reconcile(refs: dict[tuple[str, bool], _Ref], symbols, containers: Containers, files: dict[str, str],
               js: dict[str, _JsModule], found: list[tuple[int, GraphEdge]], outcome: dict[str, int]) -> _Unresolved:
    """Link each name the documents write to the symbols it matches, adding the edges to `found` and the
    counts to `outcome`; return the names that link to no symbol."""
    all_kinds = _all_kinds()
    unresolved: _Unresolved = {}
    for pid, ref in refs.items():  # pid: the name's key (its placeholder id, and whether an import writes it)
        pool, how = _candidates(ref, symbols, containers, files, js)
        symbols_of, keys = symbol_keys(pool, containers)
        distinct = len(keys)
        if not distinct and "." not in ref.name and ref.module_files is None and (named := _named(ref, symbols)):
            # A bare name only a member, a module or an unexported constant has: the code exists, so the
            # mention isn't stale -- held back like the other bare kinds, never `not_found`.
            unresolved[pid] = (ref, len({c.id for c in named}), True)
            continue
        if not distinct and (_python_constant(ref, symbols) or _may_export(ref, symbols, files, js)):
            unresolved[pid] = (ref, 0, True)  # no node, but no sign that the code lacks it either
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
    files = symbol_files(writer, schema, ids)
    unexported = {str(row[0]) for i in range(0, len(ids), CHUNK) for row in writer.ro_query(
        f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids AND n.is_exported = false RETURN n.id",
        {"ids": ids[i:i + CHUNK]}
    ).result_set}
    return {nid: path for nid, path in files.items() if nid not in unexported}


def _may_export(ref: _Ref, symbols, files: dict[str, str], js: dict[str, _JsModule]) -> bool:
    """Whether the module a JavaScript import names may export the name, though no symbol of it or of a module it
    re-exports from has it: it is one of the module's other values; the module re-exports, and the graph doesn't
    keep under which names (`export { a as b } from "./a"`); or a module it imports from has it, and an `export`
    of its own may pass it on."""
    for _path, nid in ref.module_files or ():
        module = js.get(nid)
        if module is None:
            continue
        beside = [js[i] for i in module.imports if i in js]
        if module.passes_on or any(ref.name in m.values for m in (module, *beside)):
            return True
        if {files.get(c.id) for c in _bare(_named(ref, symbols))} & {m.path for m in beside}:
            return True
    return False


def _candidates(ref: _Ref, symbols, containers: Containers, files: dict[str, str],
                js: dict[str, _JsModule]) -> tuple[list[Candidate], str]:
    """The symbols of the placeholder's project its name could mean, and how they matched:

    - `Ledger.post`: the symbol whose qualified name or container chain ends with it (`name`); a member
      may be a method, a field or a constant (`Route.name`).
    - `request.form`: when the exact name matches nothing and the part before the member reads as a
      variable (lower-case first letter), the members of a type with that name in any case or underscore
      style -- `request` -> `Request`, `web_socket` -> `WebSocket` (`variable`).
    - An import whose module path matches nothing falls back to its last name, as a bare name would
      (`import`) -- only when its top module is the project's own (a re-export, `from pkg import Name`);
      an example's made-up module (`from example import app`) names nothing here.
    - A JavaScript import names its symbol in the module it imports from, or in one that module re-exports
      from, and no other (`import`): a module that is not in the project, or an alias, names nothing.
    - A bare name: any symbol of that name that is not a container or a member (`name`)."""
    parts = tuple(ref.name.split("."))
    found = _named(ref, symbols)
    bare = _bare(found)
    if ref.module_files is not None:
        for there in itertools.chain(({path} for path, _nid in ref.module_files),
                                     (_passed_on(nid, js) for _path, nid in ref.module_files)):
            if exported := [c for c in bare if files.get(c.id) in there]:
                return exported, "import"
        return [], "import"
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


# -- placeholders ---------------------------------------------------------------------------------------


def _placeholders(unresolved: _Unresolved, libraries: _Libraries, found: list[tuple[int, GraphEdge]],
                  outcome: dict[str, int], library: dict[str, set[str]]) -> dict[str, dict]:
    """The placeholder node of each name nothing defines (`not_found`), by id; every mention of it goes to
    `found` as an edge to the placeholder. Every name that stays unresolved is counted in `outcome` by its
    reason; only a `not_found` one is written, as the stale-doc signal. Adds to `library` the names of each
    document that would be one without their library."""
    external = libraries.defined({ref.name for ref, n, _off in unresolved.values() if n == 0})
    placeholders: dict[str, dict] = {}
    for ref, distinct, off in unresolved.values():
        reason = _reason(ref, distinct, off, external)
        if reason == "not_found" and _not_code(ref.name):
            continue
        outcome[reason] += 1
        if reason == "external" and not _not_code(ref.name):
            for _seq, _label, did, _text, _via in ref.mentions:
                library[did].add(ref.name)
        if reason != "not_found":
            continue
        placeholders[ref.pid] = {"name": ref.name, "resolved": False, "reason": reason}
        for seq, label, did, text, via in ref.mentions:
            found.append((seq, edge(label, did, (PLACEHOLDER_LABEL, ref.pid), via, "placeholder", text)))
    return placeholders


def _not_code(name: str) -> bool:
    """Whether a name that matches nothing is a file name (`config.yaml`) or a prose abbreviation whose
    parts are single letters (`i.e`): no placeholder, as for a word."""
    parts = name.split(".")
    return len(parts) > 1 and (parts[-1].lower() in _FILE_EXTENSIONS or all(len(p) == 1 for p in parts))


def _reason(ref: _Ref, distinct: int, off: bool, external: set[str]) -> str:
    """Why a name keeps its placeholder: its kind of mention is off by default, more symbols share it than
    link, a library defines it, or nothing does."""
    if off:
        return "kind_off"
    if distinct > 1:
        return "ambiguous"
    if ref.name in external:
        return "external"
    return "not_found"


def _library_path(module_id: str) -> str:
    """The dotted path in a library module's id (`extern://python/anyio.to_thread`, `extern://typescript/lodash/fp`,
    `extern://swift/module/Foundation`). A placeholder `auryn forget` leaves has no `dotted_path` and only the short
    `name`."""
    _scheme, _empty, language, path = module_id.split("/", 3)
    if language == "swift":
        path = path.removeprefix("module/")
    return ".".join(re.split(r"::|[./#]", path))


class _Libraries:
    """What the code imports from outside the graph: the `extern://` placeholders the language ingestors leave
    for a library (ADR 0004). Whether a name is a library's never depends on the other names asked about, so
    the answer is the same whichever documents are read."""

    def __init__(self, writer: GraphWriter, schema: Schema):
        self._writer, self._schema = writer, schema

    def defined(self, names: set[str]) -> set[str]:
        """The ones of `names` that are a library's: a dotted one under a module of it (`functools.partial`,
        `anyio.to_thread.run_sync`), a bare one it defines (`ContextVar`)."""
        found = {name for name in names if "." in name and any(
            name[n:n + 1] in ("", ".") and name[:n] in self._modules for n in self._module_lengths)}
        bare = sorted(name for name in names if "." not in name)  # in chunks, as every lookup by a list of names (#975)
        for i in range(0, len(bare), CHUNK):
            found |= self._read((*_EXTERN_LABELS, *CONTAINER_LABELS), f"n.name IN $names AND {_LIBRARY}", "n.name",
                                {"names": bare[i:i + CHUNK]})
        return found

    @functools.cached_property
    def _modules(self) -> set[str]:
        """The path of every library module the code imports, and its first part: code that imports only
        `anyio.to_thread` has `anyio` as a library. Not when the graph has Python code under that part: then it
        is one missing module of that package (a generated `app._version`), and a name of `app` nothing defines
        is stale."""
        paths = {_library_path(nid) for nid in self._read(CONTAINER_LABELS, _LIBRARY, "n.id", {})}
        tops = {path.split(".", 1)[0] for path in paths} - paths
        if tops:
            tops -= self._read(CONTAINER_LABELS, "n.dotted_path IS NOT NULL AND NOT n.id STARTS WITH 'extern://'",
                               "DISTINCT split(n.dotted_path, '.')[0]", {})
        return paths | tops

    @functools.cached_property
    def _module_lengths(self) -> list[int]:
        """The lengths of those paths: only a part of a name that long can be one, however many parts it has."""
        return sorted({len(path) for path in self._modules})

    def _read(self, labels, where: str, value: str, params: dict) -> set[str]:
        present = [label for label in labels if label in self._schema.labels]
        if not present:
            return set()
        query = by_label(present, f"MATCH (n:{{label}}) WHERE {where} RETURN {value} AS value")
        return {str(row[0]) for row in self._writer.ro_query(query, params).result_set}


def _remove_placeholders(writer: GraphWriter) -> int:
    """Delete every placeholder the layer left, returning how many: a read first, so a graph that has
    none (or never had the label) costs no write."""
    ids = [str(r[0]) for r in writer.ro_query(
        f"MATCH (p:{PLACEHOLDER_LABEL}) WHERE p.id STARTS WITH $s RETURN p.id", {"s": PLACEHOLDER_SCHEME},
    ).result_set]
    for i in range(0, len(ids), CHUNK):
        writer.query(f"UNWIND $ids AS i MATCH (p:{PLACEHOLDER_LABEL} {{id: i}}) DETACH DELETE p",
                     {"ids": ids[i:i + CHUNK]})
    return len(ids)


def _existing_placeholders(writer: GraphWriter, schema: Schema) -> dict[str, tuple[str, str | None, set[str]]]:
    """Every placeholder the layer holds: its name, fingerprint, and the documents that link to it."""
    if PLACEHOLDER_LABEL not in schema.labels:
        return {}
    rows = writer.ro_query(
        f"MATCH (p:{PLACEHOLDER_LABEL}) WHERE p.id STARTS WITH $s OPTIONAL MATCH (d)-[r:LINKS_TO]->(p) "
        "WHERE r.provenance = $prov RETURN p.id, p.name, p._fingerprint, collect(d.id)",
        {"s": PLACEHOLDER_SCHEME, "prov": PROVENANCE},
    ).result_set
    return {str(pid): (str(name), fp, {str(d) for d in docs if d is not None}) for pid, name, fp, docs in rows}


def _apply(writer: GraphWriter, schema: Schema, read: set[str], everything: bool, placeholders: dict[str, dict],
           edges: dict[tuple[str, str], GraphEdge], existing) -> dict:
    """Diff the read documents' edges against theirs in the graph (every edge of the layer when every
    document was read) and write the difference: edges and placeholders compare by endpoint ids and the
    `_fingerprint` every write stores, so an unchanged one is never rewritten. A placeholder no document
    links to any more goes."""
    if everything:
        rows = writer.ro_query(
            "MATCH (d)-[r:LINKS_TO]->(t) WHERE r.provenance = $p RETURN d.id, t.id, r._fingerprint",
            {"p": PROVENANCE},
        ).result_set
    else:
        rows = ro_rows_chunked(
            writer, f"MATCH (d:{SHARED_NODE_LABEL})-[r:LINKS_TO]->(t) WHERE d.id IN $ids AND r.provenance = $p "
            "RETURN d.id, t.id, r._fingerprint", {"ids": sorted(read), "p": PROVENANCE}, "ids") if read else []
    have_edges = {(str(a), str(b)): fp for a, b, fp in rows}

    stale_edges = [list(k) for k in have_edges if k not in edges]
    write_edges = [e for k, e in edges.items() if have_edges.get(k) != fingerprint(e.properties)]
    linked = {pid: docs - read for pid, (_name, _fp, docs) in existing.items()}  # by the documents not read
    for a, b in edges:
        if b in placeholders:
            linked.setdefault(b, set()).add(a)
    stale_nodes = [pid for pid in existing if not linked.get(pid)]
    write_nodes = [GraphNode(PLACEHOLDER_LABEL, {"id": pid}, props) for pid, props in placeholders.items()
                   if existing.get(pid, ("", None, set()))[1] != fingerprint(props)]

    for i in range(0, len(stale_edges), CHUNK):
        writer.query(
            f"UNWIND $pairs AS pr MATCH (a:{SHARED_NODE_LABEL} {{id: pr[0]}})-[r:LINKS_TO]->"
            f"(b:{SHARED_NODE_LABEL} {{id: pr[1]}}) WHERE r.provenance = $p DELETE r",
            {"pairs": stale_edges[i:i + CHUNK], "p": PROVENANCE},
        )
    if write_nodes or write_edges:
        writer.setup_schema(PLACEHOLDER_SCHEMAS, STITCH_EDGE_SCHEMAS)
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


# -- what changed ---------------------------------------------------------------------------------------


@dataclass
class _Group:
    """The docs `Project` node(s) of one project: what each records (STITCH_PATHS,
    _STITCH_STATE and STITCH_CODE, by id), the paths changed since the stitch last ran (None: not known),
    whether every language of the project is at the documents' commit, and the project's code as
    STITCH_CODE lists it."""

    current: dict[str, tuple[str | None, str | None, str | None]] = field(default_factory=dict)
    paths: set[str] | None = field(default_factory=set)
    settled: bool = True
    code: set[str] = field(default_factory=set)

    def known(self, state: str) -> bool:
        """Whether reading only the documents its changes reach is enough: the changes are known, the code
        is where they took it, all of it has been read before, and the layer was built with this setting
        and these rules."""
        return self.paths is not None and self.settled and all(
            st == state and self.code <= set(json.loads(code or "[]")) for _p, st, code in self.current.values())


def _docs_projects(writer: GraphWriter, state: str) -> dict[str, _Group]:
    """Every project with documents, with what its docs `Project` records. A language whose sync didn't
    finish leaves its `Project` unstamped (graph_sync.SYNC_MARKER): its code may be anywhere, so the
    project's every document is read until its languages are back at one commit."""
    rows = writer.ro_query(
        f"MATCH (p:Project) RETURN p.id, p.name, p.commit_sha, p.{STITCH_PATHS}, p.{_STITCH_STATE}, "
        f"p.{STITCH_CODE}, p.depth, p.{PARSE_VERSION}, p.{DEEP_PARSE_VERSION}").result_set
    shas: dict[str, set] = defaultdict(set)
    code: dict[str, set[str]] = defaultdict(set)
    for pid, name, sha, _paths, _state, _code, depth, parser, deep_parser in rows:
        shas[name].add(sha)
        if not str(pid).startswith(ID_PREFIX):
            code[name].add(f"{pid} {parser}")
            if depth == "deep":
                code[name].add(f"{pid} deep {sha} {deep_parser}")
    groups: dict[str, _Group] = {}
    for pid, name, sha, paths, st, read, *_ in rows:
        if not str(pid).startswith(ID_PREFIX):
            continue
        group = groups.setdefault(str(pid).removeprefix(ID_PREFIX), _Group())
        group.current[str(pid)] = (paths, st, read)
        group.code |= code[name]
        group.settled = group.settled and sha is not None and shas[name] == {sha}
        if group.paths is not None:
            try:
                group.paths |= set(json.loads(paths))
            except (TypeError, ValueError):
                group.paths = None
    return groups


def _affected(writer: GraphWriter, schema: Schema, proj: str, paths: set[str]) -> set[str]:
    """The documents and sections of `proj` that changed `paths` reach: one at a changed path; one whose
    names look up a name a changed file now gives a symbol (`n:`); one whose names matched code in a
    changed file (`f:`) or whose paths name one (`b:`); and one with a JavaScript import, when such a file
    changed (_JS_KEY)."""
    if not paths:
        return set()
    prefix = f"{project_id(proj)}/doc/"
    ids: set[str] = set()
    ordered = sorted(paths)
    keys = ({f"f:{p}" for p in ordered} | {f"b:{posixpath.basename(p)}" for p in ordered}
            | {f"n:{name.lower()}" for name in _defined_names(writer, schema, ordered)}
            | {_JS_KEY for p in ordered if posixpath.splitext(p)[1] in _MODULE_SUFFIXES})
    for label in ("Document", "Section"):
        ids.update(str(r[0]) for r in ro_rows_chunked(
            writer, f"MATCH (d:{label}) WHERE d.path IN $paths AND d.id STARTS WITH $p RETURN d.id",
            {"paths": ordered, "p": prefix}, "paths"))
        ids.update(str(r[0]) for r in ro_rows_chunked(
            writer, f"UNWIND $keys AS k MATCH (d:{label}) WHERE k IN d.{RESOLUTION_REFS} "
            "AND d.id STARTS WITH $p RETURN d.id", {"keys": sorted(keys), "p": prefix}, "keys"))
    return ids


def _library_changed(writer: GraphWriter, existing, libraries: _Libraries) -> set[str]:
    """The documents and sections with a `not_found` name that is now a library's (an import added, or a deeper
    pass) or with a library's name that no longer is one (its last import gone, or the next commit's fast pass)."""
    missing = [(name, docs) for name, _fp, docs in existing.values()]
    recorded = [(str(did), set(names)) for label in ("Document", "Section") for did, names in writer.ro_query(
        f"MATCH (d:{label}) WHERE d.{STITCH_LIBRARY} IS NOT NULL RETURN d.id, d.{STITCH_LIBRARY}").result_set]
    external = libraries.defined({name for name, _docs in missing}.union(*(names for _did, names in recorded)))
    return ({did for name, docs in missing if name in external for did in docs}
            | {did for did, names in recorded if not names <= external})


def _lost_links(writer: GraphWriter) -> set[str]:
    """The documents and sections with fewer links into code and placeholders than the stitch gave them: a
    sync replaced the symbol at the other end, in a file no changed path tells of. It scans every document
    and section, whatever the change."""
    return {str(r[0]) for label in ("Document", "Section") for r in writer.ro_query(
        f"MATCH (d:{label}) WHERE d.{STITCH_LINKS} > 0 OPTIONAL MATCH (d)-[r:LINKS_TO]->() "
        f"WHERE r.provenance = $p WITH d, count(r) AS links WHERE links < d.{STITCH_LINKS} RETURN d.id",
        {"p": PROVENANCE}).result_set}


def _defined_names(writer: GraphWriter, schema: Schema, paths: list[str]) -> set[str]:
    """The names a name can look up that the files at `paths` now hold, under every way an ingestor ties a
    symbol to its file (as `_line_queries`): its own `file_path` (or `file`), a File that DEFINES or HAS it,
    or its DEFINED_IN edge; and the members under each. A package, namespace or module that a file declares,
    or that a type DEFINED_IN it is in, gives its own name only: other files fill it too."""
    labels = [label for label in _LOOKUP_LABELS if label in schema.labels]
    down = (f"MATCH pt = (m)-[:{schema.has}*0..{CONTAINER_HOPS}]->(n) "
            f"WHERE none(x IN tail(nodes(pt)) WHERE {_NOT_SCOPE}) RETURN DISTINCT n.name"
            if schema.has else "RETURN DISTINCT m.name")
    queries = []
    if labels:
        queries.append(by_label(labels, "MATCH (m:{label}) WHERE m.file_path IN $paths OR m.file IN $paths " + down))
    if "File" in schema.labels:
        scope, container = (" OR ".join(f"m:{label}" for label in kinds) for kinds in (SCOPE_LABELS, CONTAINER_LABELS))
        holds = "|".join(filter(None, ("DEFINES", schema.has)))
        for tie in (f"-[:{holds}]->", "<-[:DEFINED_IN]-"):
            held = f"MATCH (f:File){tie}(m) WHERE f.path IN $paths AND "
            queries += [held + f"NOT ({scope}) " + down, held + f"({container}) RETURN DISTINCT m.name"]
        if schema.has:
            queries.append("MATCH (f:File)<-[:DEFINED_IN]-(t) WHERE f.path IN $paths "
                           f"MATCH (m)-[:{schema.has}*1..{CONTAINER_HOPS}]->(t) WHERE {container} "
                           "RETURN DISTINCT m.name")
    return {str(r[0]) for q in queries for r in ro_rows_chunked(writer, q, {"paths": paths}, "paths") if r[0]}


def _code_keys(writer: GraphWriter, schema: Schema, refs: dict[tuple[str, bool], _Ref], symbols,
               keys: dict[str, set[str]]) -> None:
    """Add to each read document's keys what its names' resolution read: every name it looked up (`n:`)
    and the file of every symbol one of them found (`f:`), whether it linked or not -- a removed one can
    change what a name resolves to."""
    looked: dict[tuple[str, bool], tuple[set[str], set[str]]] = {}
    for key, ref in refs.items():
        names = {name.lower() for name in (ref.name.rsplit(".", 1)[-1], *_module_names(ref))}
        looked[key] = (names, {c.id for n in names for c in symbols.get(ref.proj, {}).get(n, ())})
    ids = sorted({i for _names, found in looked.values() for i in found})
    files = symbol_files(writer, schema, ids) if ids else {}
    for key, ref in refs.items():
        names, found = looked[key]
        read = {f"n:{n}" for n in names} | {f"f:{files[i]}" for i in found if i in files}
        for _seq, _label, did, _text, _via in ref.mentions:
            keys[did] |= read


def _write_keys(writer: GraphWriter, docs, keys: dict[str, set[str]], links: Counter[str],
                library: dict[str, set[str]]) -> None:
    """Store each read document's keys (`RESOLUTION_REFS`), number of links (`STITCH_LINKS`) and names of a
    library (`STITCH_LIBRARY`) where they changed."""
    rows = []
    for _label, did, *_rest, (refs, count, names) in docs:
        new = resolution_refs_value(keys.get(did, ()))
        external = sorted(library.get(did, ())) or None
        if (sorted(refs) if refs else None) != new or count != (links[did] or None) or names != external:
            rows.append({"id": did, "refs": new, "links": links[did] or None, "library": external})
    for i in range(0, len(rows), CHUNK):
        writer.query(f"UNWIND $rows AS r MATCH (d:{SHARED_NODE_LABEL} {{id: r.id}}) "
                     f"SET d.{RESOLUTION_REFS} = r.refs, d.{STITCH_LINKS} = r.links, d.{STITCH_LIBRARY} = r.library",
                     {"rows": rows[i:i + CHUNK]})


def _record(writer: GraphWriter, groups: dict[str, _Group], state: str) -> None:
    """Mark each project's changes and code read ("[]") and the layer built with `state`; a project whose
    languages aren't at one commit keeps None, so the next sync reads all of its documents again."""
    rows = []
    for group in groups.values():
        want = ("[]" if group.settled else None, state, json.dumps(sorted(group.code)))
        rows += [{"id": pid, "paths": want[0], "state": want[1], "code": want[2]}
                 for pid, recorded in group.current.items() if recorded != want]
    if rows:
        writer.query(f"UNWIND $rows AS r MATCH (p:Project {{id: r.id}}) SET p.{STITCH_PATHS} = r.paths, "
                     f"p.{_STITCH_STATE} = r.state, p.{STITCH_CODE} = r.code", {"rows": rows})


@functools.cache
def _rules() -> str:
    """A digest of the modules whose code decides what links: new rules re-read every document."""
    here = Path(__file__).parent
    digest = hashlib.sha256()
    for name in ("stitch.py", "matching.py", "links.py"):
        digest.update((here / name).read_bytes())
    return digest.hexdigest()[:16]


def _layer_state() -> str:
    """What the layer is built with: the `AURYN_DOC_LINKS` setting and these rules."""
    return f"{'all' if _all_kinds() else 'default'}:{_rules()}"
