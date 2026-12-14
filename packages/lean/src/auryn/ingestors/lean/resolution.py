"""RawFiles (+ what Lean exported, on the deep pass) -> graph nodes and edges.

Every module Lean exported is COVERED: its declarations and their uses come from Lean (`resolution:
"resolved"`), the scanner contributing only each declaration's doc, source and the lines a use is written on.
Any other module -- no Lake project, a build that failed, the fast pass -- takes the scanner's declarations and
binds their identifiers by name (`resolution: "name"`).

Every name prefix of a declaration is a `Namespace` (`Tree.insert` lives in `Tree`), chained from the Project
by HAS_NAMESPACE / HAS_SUBNAMESPACE, and each file DEFINES the namespaces its declarations sit in, so an
incremental resync can refcount them. A name two files both declare (two Lake packages each with a `Main.run`)
is one node: the first file by path supplies its properties and uses, and every declaring file DEFINES it.

Each declaration records `_resolution_refs`, the last component of every name its body writes, and each
Module the modules it imports (`import:<Module>`): what an incremental resync (incremental.py) matches to find
the untouched declarations a newly added name, member or module would rebind."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_refs_value
from auryn.ingestors.lean import ids
from auryn.ingestors.lean.binding import (
    TYPE_LABELS,
    DeclIndex,
    Target,
    label_of,
    scopes_for,
    unmangle,
)
from auryn.ingestors.lean.raw_model import RawDecl, RawFile

# Cap on call-site lines stored per edge (as every ingestor caps them).
_MAX_LINES = 20
_HAS = {"Theorem": "HAS_THEOREM", "Function": "HAS_FUNCTION"}


@dataclass
class SourceFile:
    path: str  # repo-relative
    module: str  # the Lean module the file is (`FalkorCore.Value`)
    raw: RawFile
    root: str = ""  # the Lake project (directory) the file belongs to; "" = the repo root / none


@dataclass
class DeepExport:
    """What Lean exported (deep.py): the rows of every module it covered. Two Lake projects in one repo may
    each have a module of the same name, so a module is covered as (Lake root, module); each row carries its
    root in `"r"`."""
    modules: set[tuple[str, str]] = field(default_factory=set)
    rows: list[dict] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)  # Lake roots whose modules weren't all exported


@dataclass
class _Node:
    target: Target
    kind: str
    line_start: int
    line_end: int
    file: SourceFile
    decl: RawDecl | None  # the scanner's view, when it saw the declaration


def resolve(files: list[SourceFile], proj_id: str, deep: DeepExport | None = None, *,
            base: DeclIndex | None = None, known_modules: set[str] | None = None,
            known_imports: dict[tuple[str, str], set[str]] | None = None) -> Iterator[GraphNode | GraphEdge]:
    """The subgraph of `files`. A full ingest passes every file; an incremental resync (incremental.py) passes
    the files it re-emits, with `base` -- the declarations of every other file, read back from the graph --
    and `known_modules` / `known_imports`, the project's other modules and what each imports (an `import` of
    one is an IMPORTS edge; what a module imports is what its names can bind to)."""
    files = sorted(files, key=lambda f: f.path)  # the first declarer of a shared name wins: same in both paths
    covered = deep.modules if deep is not None else set()
    by_module = {(f.root, f.module): f for f in files}
    modules = {f.module for f in files} | (known_modules or set())
    scanned: dict[tuple[str, str, str], RawDecl] = {(f.root, f.module, d.name): d for f in files for d in f.raw.decls}

    nodes: list[_Node] = []
    for f in files:
        if (f.root, f.module) in covered:
            continue
        for d in f.raw.decls:
            nodes.append(_Node(Target(d.name, f.module, d.private, label_of(d.kind), f.root if d.private else ""),
                               d.kind, d.line_start,
                               d.line_end, f, d))
    uses: dict[tuple[str, str, str], set[tuple[str, str | None]]] = defaultdict(set)  # (root, module, name) -> uses
    aux: list[dict] = []
    rows = deep.rows if deep is not None else []
    instances = {(r.get("r", ""), r["m"], r["n"]) for r in rows if r["k"] == "instance"}
    for row in rows:
        f = by_module.get((row.get("r", ""), row["m"]))
        if f is None:
            continue
        if row["k"] == "aux" or (row["k"] == "def" and (f.root, row["m"], row["n"].rpartition(".")[0]) in instances
                                 and (f.root, row["m"], row["n"]) not in scanned):
            # a definition nested in an instance is its method (`instReprF.repr`, a derived `….decEq`): the
            # instance's, like any auxiliary -- unless the user wrote it as its own declaration
            # (`def instNat.helper`), which the scanner saw
            aux.append(row)
            continue
        nodes.append(_Node(Target(row["n"], row["m"], row["p"], label_of(row["k"]), f.root if row["p"] else ""),
                           row["k"], row.get("s", 0),
                           row.get("e", 0), f, scanned.get((f.root, row["m"], row["n"]))))
        uses[(f.root, row["m"], row["n"])].update(unmangle(u) for u in row["u"])
    nodes.sort(key=lambda n: n.file.path)  # stable: a file's declarations keep their order

    index = base if base is not None else DeclIndex()
    # what each (Lake root, module) imports: the resync base's files plus the re-emitted ones
    imports: dict[tuple[str, str], set[str]] = {k: set(v) for k, v in (known_imports or {}).items()}
    for f in files:
        imports[(f.root, f.module)] = imports.get((f.root, f.module), set()) | set(f.raw.imports)
    index.set_imports({k: {i for i in imps if i in modules} for k, imps in imports.items()})
    for n in nodes:
        index.add(n.target, n.decl.members if n.decl is not None else None, path=n.file.path, root=n.file.root)
    for row in aux:  # an auxiliary's uses are its declaration's: a recursive def's callees live in `f._f`
        own = index.owner(row["n"], row["m"] if row["p"] else None, row.get("r", ""))
        if own is not None:
            uses[(row.get("r", ""), own.module, own.name)].update(unmangle(u) for u in row["u"])

    def nid(t: Target) -> str:
        return ids.decl_id(proj_id, t.name, t.module, t.private, t.root)

    # Pass 1: structure.
    for f in files:
        fid, mid = ids.file_id(proj_id, f.path), ids.module_id(proj_id, f.module)
        # `_imports`: what THIS file imports (the Module node is shared by two Lake roots' same-named modules,
        # so a resync reads each file's own imports from here -- resync bookkeeping, an underscore prop)
        yield GraphNode("File", {"id": fid}, {"path": f.path, "name": f.path.rsplit("/", 1)[-1],
                                              "_imports": sorted(set(f.raw.imports))})  # [] = imports none
        yield GraphNode("Module", {"id": mid}, {
            "name": f.module, "qualified_name": f.module, "file_path": f.path,
            RESOLUTION_REFS: resolution_refs_value(f"import:{m}" for m in f.raw.imports)})
        yield GraphEdge("HAS_FILE", "Project", {"id": proj_id}, "File", {"id": fid})
        yield GraphEdge("HAS_MODULE", "Project", {"id": proj_id}, "Module", {"id": mid})
        yield GraphEdge("DEFINES", "File", {"id": fid}, "Module", {"id": mid})
        yield GraphEdge("DEFINED_IN", "Module", {"id": mid}, "File", {"id": fid})
        for imp in dict.fromkeys(f.raw.imports):
            if imp in modules:
                yield GraphEdge("IMPORTS", "Module", {"id": mid}, "Module", {"id": ids.module_id(proj_id, imp)})
    declarers: dict[str, list[_Node]] = {}  # node id -> its declarations, the winner first
    for n in nodes:
        declarers.setdefault(nid(n.target), []).append(n)
    namespaces: set[str] = set()
    for i, group in declarers.items():
        n = group[0]
        d = n.decl
        source = d.source if d is not None else "\n".join(n.file.raw.text_lines[n.line_start - 1:n.line_end])
        props = {
            "name": n.target.name.rsplit(".", 1)[-1], "qualified_name": n.target.name, "kind": n.kind,
            "private": n.target.private, "module": n.target.module, "file_path": n.file.path,
            "line_start": n.line_start, "line_end": n.line_end, "doc": d.doc if d is not None else "",
            "source": source,
            RESOLUTION_REFS: resolution_refs_value(_ref_keys(d)) if d else None,
        }
        if n.target.label in TYPE_LABELS:
            props["members"] = sorted(set(d.members)) or None if d is not None else None
            # every declarer's own members ("<declaring file path>\t<member>": the path, since two Lake roots
            # may share a module name): the node shows the winner's, but binding is per declarer, and a resync
            # must restore each one's (resync bookkeeping: an underscore prop)
            props["_declarer_members"] = sorted({f"{m.file.path}\t{x}" for m in group if m.decl is not None
                                                 for x in m.decl.members}) or None
        yield GraphNode(n.target.label, {"id": i}, props)
        has = _HAS.get(n.target.label, "HAS_TYPE")
        prefixes = _prefixes(n.target.name)
        if prefixes:
            yield GraphEdge(has, "Namespace", {"id": ids.namespace_id(proj_id, prefixes[-1])}, n.target.label, {"id": i})
            namespaces.update(prefixes)
        for f in dict.fromkeys(m.file.path for m in group):  # each declaring file (a name read twice: once)
            fid = ids.file_id(proj_id, f)
            yield GraphEdge("DEFINES", "File", {"id": fid}, n.target.label, {"id": i})
            for ns in prefixes:
                yield GraphEdge("DEFINES", "File", {"id": fid}, "Namespace", {"id": ids.namespace_id(proj_id, ns)})
        for module in dict.fromkeys(m.target.module for m in group):
            yield GraphEdge(has, "Module", {"id": ids.module_id(proj_id, module)}, n.target.label, {"id": i})
    for ns in sorted(namespaces):
        nsid = ids.namespace_id(proj_id, ns)
        parent, _, last = ns.rpartition(".")
        yield GraphNode("Namespace", {"id": nsid}, {"name": last, "qualified_name": ns})
        if parent:
            yield GraphEdge("HAS_SUBNAMESPACE", "Namespace", {"id": ids.namespace_id(proj_id, parent)}, "Namespace",
                            {"id": nsid})
        else:
            yield GraphEdge("HAS_NAMESPACE", "Project", {"id": proj_id}, "Namespace", {"id": nsid})

    # Pass 2: uses (the winner's).
    for i, group in declarers.items():
        n = group[0]
        written = _written(n, index)  # target -> the lines the body names it on
        if (n.file.root, n.target.module) in covered:
            targets = {index.owner(name, module, n.file.root) for name, module in uses[(n.file.root, n.target.module, n.target.name)]}
            resolution = "resolved"
        else:
            targets = set(written)
            resolution = "name"
        for t in sorted((t for t in targets if t is not None and t != n.target), key=lambda t: (t.module, t.name)):
            lines = sorted(written.get(t, ()))[:_MAX_LINES]
            yield GraphEdge("DEPENDS_ON" if t.label in TYPE_LABELS else "CALLS", n.target.label, {"id": i},
                            t.label, {"id": nid(t)}, {"resolution": resolution, "lines": lines or None})


def _ref_keys(d: RawDecl) -> set[str]:
    """What a resync matches to find this declaration's callers (`_resolution_refs`): the last component of
    every name its body writes -- and, for a name written through a renaming open (`open N renaming x → y`,
    then `y`), the last component of what it stands for (`x`), so adding `N.x` pulls this file too."""
    renames: dict[str, str] = {}
    for o in d.opens:
        ns, _, restriction = o.partition("|")
        if restriction.startswith("="):
            for pair in restriction[1:].split(","):
                new, _, old = pair.partition(":")
                if new and old:
                    renames[new] = old
    keys = {r.name.rsplit(".", 1)[-1] for r in d.refs}
    keys |= {renames[r.name].rsplit(".", 1)[-1] for r in d.refs if r.name in renames}
    return keys


def _prefixes(name: str) -> list[str]:
    """The namespaces a full name sits in, outermost first: `A.B.f` -> [`A`, `A.B`]."""
    parts = name.split(".")[:-1]
    return [".".join(parts[:k]) for k in range(1, len(parts) + 1)]


def _written(n: _Node, index: DeclIndex) -> dict[Target, set[int]]:
    """What the declaration's body names, by binding each written identifier (the fast pass's edges, and the
    lines a deep edge is cited at)."""
    out: dict[Target, set[int]] = defaultdict(set)
    d = n.decl
    if d is None:
        return out
    scopes = scopes_for(d.namespace, d.name, d.opens)
    for ref in d.refs:
        hit = index.lookup(ref.name, n.target.module, scopes, n.file.root)
        if hit is not None:
            out[hit].add(ref.line)
    return out
