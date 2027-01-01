"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file decisions a single file can't -- materializing the package tier, resolving
EXTENDS/IMPLEMENTS and parameter/return/field type references to project types, and best-effort
call resolution.

Adapted from the C# ingestor's resolution (Java is its structural sibling), pared to Java: the
tier is `Package`; EXTENDS vs IMPLEMENTS needs no naming heuristic because Java exposes the
single `superclass` separately from the `interfaces` list; and the C# DTO/APIEndpoint layer is
dropped (a Spring enrichment is the future analog).

Name-based only -- this is the fast tree-sitter engine, so every CALLS edge to a project method is
stamped `resolution="name"`. A call follows the file's imports (single-type and single-static ones; a
name a library import gives is never a project namesake) and reaches only an overload that takes its
number of arguments; argument types aren't compared. A future deep JDT/javac pass would re-emit the same node ids with a
stronger provenance (the two-phase model). Ambiguous or unresolved references produce no edge
rather than a wrong guess -- the same trade-off as the C#/PL/SQL ingestors."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_refs_value
from auryn.ingestors.java import ids, javamod
from auryn.ingestors.java.raw_model import RawCall, RawFile, RawMethod, RawType

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Type tokens that are never a project type -- Java primitives/keywords appearing in type text.
_NON_TYPE_TOKENS = frozenset(
    {"void", "int", "long", "short", "byte", "char", "boolean", "float", "double",
     "var", "extends", "super"}
)

# ADR 0004: the common `java.lang` types that are implicitly imported (never written as an
# `import`), so a call on one can still be classified `stdlib` and keyed by its real fqcn even
# without an import to resolve the simple name. Not exhaustive -- the surface that shows up as a
# call receiver / `new` target in practice.
_JAVA_LANG = frozenset({
    "Object", "String", "StringBuilder", "StringBuffer", "CharSequence",
    "Integer", "Long", "Short", "Byte", "Character", "Boolean", "Float", "Double", "Number",
    "Math", "System", "Thread", "Runnable", "Throwable", "Exception", "RuntimeException",
    "Error", "Class", "Enum", "Iterable", "Comparable", "Void",
})


def _origin(fqcn: str) -> str:
    """Coarse provenance for a placeholder's callee (ADR 0004 §4): a JDK/stdlib symbol (never
    upgraded by a future ingest) vs an `external` one (the candidate a sibling repo defines)."""
    return "stdlib" if fqcn.startswith(("java.", "javax.", "jdk.")) else "external"


@dataclass
class _Extern:
    """A callee the resolver could NAME but that is not defined in this ingest -- a JDK/stdlib or
    other-repo method. Becomes a placeholder Method keyed by its cross-repo linkage (ADR 0004)."""
    linkage: str          # extern://java/<qualified> -- the placeholder id AND its linkage_key
    name: str             # the callee's simple name
    qualified: str        # <owner fqcn>#<member>, as a consumer would name it
    origin: str           # "stdlib" | "external"
    receiver_type: str | None  # the receiver's simple type name, when known (kept on the edge)


@dataclass
class _Entry:
    type_id: str
    kind: str  # "Class" | "Interface" | "Enum" | "Record"
    name: str
    package: str
    raw_type: RawType
    file_id: str
    parent_type_id: str | None
    scope_id: str
    scope_label: str | None  # "Package" | "Module" (top-level only; None if nested)
    module: str = ""  # the declaring file's Maven/Gradle module -- biases same-module resolution
    outer_type_parameters: tuple = ()  # the enclosing types' type variables (an inner class's `K`)
    qualified: str = ""  # the canonical name a consumer writes: `p.Outer.Inner` for a nested type


class _Candidate(NamedTuple):
    """One project method or constructor a call of its name can bind to. Built only from what the graph
    also holds, so a parsed definer and a graph-seeded one give the same candidate."""
    owner_id: str
    method_id: str
    package: str
    module: str
    is_private: bool
    is_ctor: bool
    is_varargs: bool


@dataclass
class JavaGraphIndex:
    """Java resolution tables seeded from the GRAPH for the NON-emit files (ADR 0005), so
    `resolve_incremental` can resolve an emit file's cross-file/cross-package refs without re-parsing
    the project. type_index carries lightweight `_Entry` stubs (empty raw_type); method_index (constructors
    included, under their type's name) and packages mirror what the full resolve builds from entries.
    Reconstructed by `java.incremental.read_java_index`."""

    packages: set = field(default_factory=set)
    type_index: dict = field(default_factory=dict)     # name -> [_Entry stub]
    method_index: dict = field(default_factory=dict)   # name -> [_Candidate]


def make_type_stub(type_id: str, kind: str, name: str, package: str, module: str,
                   superclass: str | None = None, interfaces: list[str] | None = None, accessibility: str = "package",
                   superclass_ref: str | None = None, interface_refs: list[str] | None = None) -> _Entry:
    """A lightweight `_Entry` for a NON-emit type the seed provides: only id/kind/name/package/module
    are needed to point a resolved edge at it (module biases same-module resolution); the supertype
    names and their written refs let a typed receiver find a method the type inherits (including
    generic-arity matching), and a private type isn't inherited."""
    raw = RawType(kind=kind, name=name, package=package, superclass=superclass or None, interfaces=list(interfaces or []),
                  superclass_ref=superclass_ref or None, interface_refs=list(interface_refs or []),
                  accessibility=accessibility)
    return _Entry(type_id, kind, name, package, raw,
                  file_id="", parent_type_id=None, scope_id="", scope_label=None, module=module)


def resolve(raw_files: list[RawFile], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    yield from _resolve(raw_files, project_id, seed=None)


def resolve_incremental(emit_raws: list[RawFile], project_id: str, index: JavaGraphIndex) -> list:
    """Emit graph items for ONLY `emit_raws`, resolving cross-file/cross-package refs against `index`
    (graph-seeded non-emit symbols) merged with the emit files' own. The blast-radius analogue of
    resolve() (ADR 0005): same emitters, indices seeded rather than whole-project."""
    return list(_resolve(emit_raws, project_id, seed=index))


def callable_locations(raw_files: list[RawFile], project_id: str):
    """Every Java method/constructor's SCIP-join location (graph id, file, 1-based line span, name, called
    names) -- the bridge the deep (scip-java / SCIP) pass needs. Reuses the fast pass's OWN flattening
    (_flatten -> _Entry, keyed via the module->package->type scope in _scope_root/ids) and _method_id, so
    deep CALLS edges land byte-identically on the Method nodes resolve() authored -- no type inference.
    A constructor's location name is `<init>` (scip-java's JVM name for it), while its id stays
    class-name-based, so a resolved `new X()` deep edge still lands on the right node. A parity test
    asserts these ids subset resolve()'s Method node ids. The core.scip_resolve import is deferred here
    (deep-only) so the fast pass never requires it (buildable against an older auryn-core)."""
    from auryn.core.scip_resolve import CallableLocation

    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))
    path_by_fid: dict[str, str] = {}
    entries: list[_Entry] = []
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        path_by_fid[fid] = _norm(rf.path)
        module = javamod.module_for_path(rf.path)
        scope_root = _scope_root(project_id, module)
        for rt in rf.types:
            _flatten(rt, fid, scope_root, None, rf.package, entries, module)
    seen_tids: set[str] = set()  # keep-first dedup, matching _resolve
    dup_tids = {t for t, n in Counter(e.type_id for e in entries).items() if n > 1}  # no lines, as _resolve
    entries = [e for e in entries if not (e.type_id in seen_tids or seen_tids.add(e.type_id))]

    out = []
    for e in entries:
        rel = path_by_fid.get(e.file_id, "")
        for m in e.raw_type.methods:
            name = "<init>" if m.kind == "CONSTRUCTOR" else m.name
            # Normalize a `new X()` call (RawCall.is_new, recorded under the type name X) to `<init>` --
            # scip-java reports the constructor reference as `X#<init>().`, so the gate must see `<init>`
            # (by name AND on the right line), else the resolved constructor edge is filtered AND the fast
            # ctor edge dropped with no replacement.
            called = frozenset("<init>" if c.is_new else c.name for c in m.calls)
            called_sites = frozenset(("<init>" if c.is_new else c.name, c.line) for c in m.calls)
            out.append(CallableLocation(_method_id(e.type_id, m), "Method", rel,
                                        m.line_start, m.line_end, name, called, called_sites,
                                        multi_file=e.type_id in dup_tids))
    return out


def _resolve(raw_files: list[RawFile], project_id: str, seed: "JavaGraphIndex | None") -> Iterator[GraphNode | GraphEdge]:
    # Stable path order so a symbol somehow defined in several files reduces to an order-INDEPENDENT
    # winner -- identical here and in resolve_incremental's subset (ADR 0005). Java forbids duplicate
    # FQNs so this is belt-and-braces, but keeps the invariant the engine relies on.
    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))

    file_ids: dict[str, str] = {}
    imports_by_file: dict[str, dict[str, str]] = {}  # file_id -> {simple type name -> fqcn}
    static_imports_by_file: dict[str, dict[str, list[str]]] = {}  # file_id -> {member name -> owner fqcns}
    modules_by_path: dict[str, str] = {}  # rf.path -> Maven/Gradle module (path-derived scope root)
    file_modules: list[tuple[str, str]] = []  # (file_id, module): File-DEFINES-Module provenance
    file_packages: list[tuple[str, str, str]] = []  # (file_id, module, package): File-DEFINES-Package provenance
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        file_ids[rf.path] = fid
        imports_by_file[fid] = _import_index(rf)
        static_imports_by_file[fid] = _static_import_index(rf)
        module = javamod.module_for_path(rf.path)
        modules_by_path[rf.path] = module
        file_modules.append((fid, module))
        yield GraphNode("File", {"id": fid}, {"name": _basename(rf.path), "path": _norm(rf.path)})
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": fid})
        if rf.package:
            file_packages.append((fid, module, rf.package))
    yield from _emit_modules(file_modules, project_id)
    yield from _emit_packages(file_packages, project_id)

    emit_entries: list[_Entry] = []
    for rf in raw_files:
        module = modules_by_path[rf.path]
        scope_root = _scope_root(project_id, module)
        for rt in rf.types:
            _flatten(rt, file_ids[rf.path], scope_root, None, rf.package, emit_entries, module)
    # Keep-first dedup by type_id (deterministic winner if an id ever repeats) -- the emitter must
    # emit each node id at most once (the engine's read-back/diff assumes it).
    seen_tids: set[str] = set()
    # A type id several files define (Java forbids it, but source trees can repeat one) emits only the first's
    # calls; a line means nothing without its file, so such a type's CALLS carry no call-site lines.
    dup_tids = {t for t, n in Counter(e.type_id for e in emit_entries).items() if n > 1}
    kept = [e for e in emit_entries if not (e.type_id in seen_tids or seen_tids.add(e.type_id))]
    # Each losing definer still owns a File-DEFINES->type edge (provenance only: the node, its members and its
    # edges are the winner's). It is what lets a resync find the loser when only the winner changes or goes, so
    # the type re-reduces over BOTH definers -- the same winner, and no lines -- as a full build (#950).
    winner_file = {e.type_id: e.file_id for e in kept}
    loser_defines = sorted({(e.file_id, e.type_id) for e in emit_entries if e.file_id != winner_file[e.type_id]})
    kind_of = {e.type_id: e.kind for e in kept}
    emit_entries = kept

    # Resolution indices span emit entries + the graph-seeded non-emit symbols, so an emit file's
    # cross-file/cross-package reference still resolves to an untouched target.
    type_index: dict[str, list[_Entry]] = defaultdict(list)
    for e in emit_entries:
        type_index[e.name].append(e)
    method_index: dict[str, list[_Candidate]] = defaultdict(list)
    for e in emit_entries:
        indexed: set[str] = set()
        varargs = _varargs_ids(e)
        for m in e.raw_type.methods:
            mid = _method_id(e.type_id, m)
            if mid in indexed:
                # `Run()` beside `run()` shares the lowercased id: the node (and a graph-seeded index) has
                # the first declaration's name only, so a call spelled `Run` must not find it here either
                continue
            indexed.add(mid)
            method_index[m.name].append(_Candidate(e.type_id, mid, e.package, e.module, m.accessibility == "private",
                                                   m.kind == "CONSTRUCTOR", mid in varargs))
    if seed is not None:
        for name, stubs in seed.type_index.items():
            type_index[name].extend(stubs)
        for name, tuples in seed.method_index.items():
            method_index[name].extend(tuples)

    # Calls resolve first: each Method node records the receiver types its calls were decided by.
    by_id = {t.type_id: t for entries in type_index.values() for t in entries}
    calls = {e.type_id: _resolve_calls(e, type_index, method_index, imports_by_file.get(e.file_id, {}), by_id,
                                       static_imports_by_file.get(e.file_id, {}))
             for e in emit_entries}
    # Pass 1: nodes + structural edges (so pass 2's cross-refs always have a landing node). EMIT ONLY
    # the emit entries; seed entries exist purely as resolution targets.
    for e in emit_entries:
        yield from _emit_type_and_members(e, calls[e.type_id])
    for file_id, type_id in loser_defines:
        yield GraphEdge("DEFINES", "File", {"id": file_id}, kind_of[type_id], {"id": type_id})
    # Pass 2: cross-references. `emitted_externs` dedups placeholder nodes across the whole pass
    # so N callers of one JDK/other-repo method MERGE onto a single node (ADR 0004).
    emitted_externs: set[str] = set()
    for e in emit_entries:
        yield from _emit_hierarchy(e, type_index)
        yield from _emit_type_references(e, type_index)
        yield from _emit_calls(e, calls[e.type_id], emitted_externs, e.type_id not in dup_tids)


# -- modules & packages --------------------------------------------------------------------

def _scope_root(project_id: str, module: str) -> str:
    """The id a file's packages/types nest under: the Module node for a real Maven/Gradle subproject,
    or the Project itself for a root-level file (`module == ""`). Keeping root files Project-scoped
    (rather than under a Module named after the project) means a root file and a subproject literally
    named after the project -- both `src/main/java/...` and `<proj>/src/main/java/...` -- can never
    collapse to one id. The Module tier therefore appears only when there genuinely ARE subprojects."""
    return ids.module_id(project_id, module) if module else project_id


def _emit_modules(file_modules: list[tuple[str, str]], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    """Materialize the Maven/Gradle module tier: Project -[:HAS_MODULE]-> Module, one per subproject
    (path-derived, see javamod). The module is the scope root the package tier nests under, so two
    modules' identically-named packages/types stay distinct. Root-level files (`module == ""`) get NO
    Module node -- they hang off the Project directly (see _scope_root). Like Package, a Module is an
    aggregation node many files feed, so it is provenance-owned (File-[:DEFINES]->Module) and reclaimed
    once its last member file is gone (ADR 0005), and excluded from the co-DEFINER winner closure
    (JAVA_SPEC.aggregation_labels). A Java module carries NO linkage_key: a consumer imports by FQCN,
    not by module name, so the module heals nothing (cross-repo linkage stays FQCN-based)."""
    emitted: set[str] = set()
    def_edges: set[tuple[str, str]] = set()  # (file_id, module_id), dedup exact repeats
    for file_id, module in file_modules:
        if not module:
            continue  # root-level file -> Project-scoped, no Module node
        mid = ids.module_id(project_id, module)
        if mid not in emitted:
            emitted.add(mid)
            yield GraphNode("Module", {"id": mid}, {"name": module})
            yield GraphEdge("HAS_MODULE", "Project", {"id": project_id}, "Module", {"id": mid})
        def_edges.add((file_id, mid))
    for file_id, mid in sorted(def_edges):
        yield GraphEdge("DEFINES", "File", {"id": file_id}, "Module", {"id": mid})


def _emit_packages(file_packages: list[tuple[str, str, str]], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    """Materialize every prefix of every declared package as a Package node (as C# does for
    namespaces), nested under its scope root: the first segment hangs off the file's Module (a
    subproject) or the Project (a root-level file) via HAS_PACKAGE, deeper segments chain via
    HAS_SUBPACKAGE. `com.acme.app` -> Package(com) -> Package(com.acme) -> Package(com.acme.app), all
    keyed under that scope root so two modules' `com.acme` stay distinct.

    Also emits a File-[:DEFINES]->Package edge from each declaring file to EVERY prefix of its package
    (ADR 0005 GC handle): a prefix Package is reclaimed once its last member file is gone, exactly like
    a full recompute -- otherwise deleting a package's last file strands the (no-longer-owned) Package
    nodes. Package props are id-derived, so Package is excluded from the co-DEFINER winner closure
    (JAVA_SPEC.aggregation_labels): a shared prefix like `com` is co-declared by every file beneath it,
    which would otherwise drag the whole subtree into any one file's resync."""
    emitted: set[str] = set()
    def_edges: set[tuple[str, str]] = set()  # (file_id, package_id), dedup exact repeats
    for file_id, module, package in file_packages:
        scope_root = _scope_root(project_id, module)
        prefix = ""
        parent_id, parent_label, parent_rel = scope_root, ("Module" if module else "Project"), "HAS_PACKAGE"
        for segment in package.split("."):
            prefix = f"{prefix}.{segment}" if prefix else segment
            pid = ids.package_id(scope_root, prefix)
            if pid not in emitted:
                emitted.add(pid)
                yield GraphNode("Package", {"id": pid}, {"name": segment, "qualified_name": prefix})
                yield GraphEdge(parent_rel, parent_label, {"id": parent_id}, "Package", {"id": pid})
            def_edges.add((file_id, pid))
            parent_id, parent_label, parent_rel = pid, "Package", "HAS_SUBPACKAGE"
    for file_id, pid in sorted(def_edges):
        yield GraphEdge("DEFINES", "File", {"id": file_id}, "Package", {"id": pid})


# -- flattening ----------------------------------------------------------------------------

def _flatten(rt: RawType, file_id: str, scope_root: str, parent_type_id: str | None, package: str,
             entries: list[_Entry], module: str, outer_type_parameters: tuple = (), outer_qualified: str = "") -> None:
    """`scope_root` is the file's per-file scope root (its Module for a subproject, else the Project --
    see _scope_root), which the package tier and default-package types nest under, so two modules'
    identically-named packages/types stay distinct."""
    if parent_type_id is not None:
        tid = ids.type_id(parent_type_id, rt.kind, rt.id_name or rt.name, rt.type_parameters)
        scope_id, scope_label = parent_type_id, None
    elif package:
        scope_id = ids.package_id(scope_root, package)
        scope_label = "Package"
        tid = ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters)
    else:
        # default-package types hang off the scope root: the Module for a subproject, else the Project.
        scope_id, scope_label = scope_root, ("Module" if module else "Project")
        tid = ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters)

    outer = outer_qualified or package
    qualified = f"{outer}.{rt.name}" if outer else rt.name
    entries.append(_Entry(tid, rt.kind, rt.name, package, rt, file_id, parent_type_id, scope_id, scope_label,
                          module=module, outer_type_parameters=outer_type_parameters, qualified=qualified))
    for nested in rt.nested_types:
        _flatten(nested, file_id, scope_root, tid, package, entries, module,
                 outer_type_parameters + tuple(rt.type_parameters), qualified)


# -- pass 1: nodes + structural edges ------------------------------------------------------

def _type_properties(rt: RawType) -> dict:
    props: dict = {
        "name": rt.name,
        "qualified_name": f"{rt.package}.{rt.name}" if rt.package else rt.name,
        "accessibility": rt.accessibility,
        "type_parameters": list(rt.type_parameters),
        "annotations": [a.name for a in rt.annotations],
        "source": rt.source,
        "doc": rt.doc,
        "line_start": rt.line_start,
        "line_end": rt.line_end,
    }
    # Preserve supertype NAMES even when the base/interface is EXTERNAL (a build-generated gRPC `*ImplBase`
    # not in the repo): resolution emits EXTENDS/IMPLEMENTS edges only for IN-PROJECT targets, so without
    # this the inheritance signal is lost for generated-at-build bases (grpc.stitch reads these). Emitted
    # UNCONDITIONALLY (None / absent when there is none) so an incremental edit that REMOVES a supertype
    # CLEARS the stale value -- `SET n += props` is additive, so a dropped key would otherwise linger.
    props["superclass"] = rt.superclass or None
    props["interfaces"] = list(rt.interfaces) or None
    # The refs as written keep generic arity (`Base<T>` vs `Base`) for incremental stubs reading
    # this node back; None when absent so a resync clears a stale value.
    props["superclass_ref"] = rt.superclass_ref or None
    props["interface_refs"] = list(rt.interface_refs) or None
    if rt.kind == "Class":
        props.update(is_abstract="abstract" in rt.modifiers, is_final="final" in rt.modifiers,
                     is_static="static" in rt.modifiers)
    elif rt.kind == "Record":
        props["components"] = [p.name for p in rt.record_components]
    return props


def _emit_type_and_members(e: _Entry, calls: dict | None = None) -> Iterator[GraphNode | GraphEdge]:
    # `module` lets read_java_index reconstruct an incremental stub's module for same-module
    # resolution bias without re-parsing (ADR 0005) -- the only non-id-derivable fact a stub needs.
    yield GraphNode(e.kind, {"id": e.type_id}, {**_type_properties(e.raw_type), "module": e.module})
    if e.parent_type_id is not None:
        yield GraphEdge("HAS_NESTED_TYPE", _parent_kind(e), {"id": e.parent_type_id}, e.kind, {"id": e.type_id})
    else:
        yield GraphEdge("HAS_TYPE", e.scope_label, {"id": e.scope_id}, e.kind, {"id": e.type_id})
    yield GraphEdge("DEFINED_IN", e.kind, {"id": e.type_id}, "File", {"id": e.file_id})
    # Per-file ownership handle for delta-sync (File→entity, ADR 0005; uniform with C/Go). A type and
    # its methods are always co-located in Java, so both DEFINES edges source at the same File.
    yield GraphEdge("DEFINES", "File", {"id": e.file_id}, e.kind, {"id": e.type_id})

    owner_fqcn = _type_fqcn(e)
    emitted_mids: set[str] = set()
    for m in e.raw_type.methods:
        mid = _method_id(e.type_id, m)
        if mid in emitted_mids:  # `Run()` beside `run()`: one node (the first declaration's), calls merged
            continue
        emitted_mids.add(mid)
        refs = calls[mid][1] if calls and mid in calls else ()
        yield from _emit_method(e.type_id, e.kind, m, owner_fqcn, e.file_id, refs)
    for f in e.raw_type.fields:
        yield from _emit_field(e.type_id, e.kind, f)
    for member in e.raw_type.enum_members:
        mid = ids.enum_member_id(e.type_id, member.name)
        yield GraphNode("EnumMember", {"id": mid}, {"name": member.name, "arguments": member.arguments})
        yield GraphEdge("HAS_ENUM_MEMBER", "Enum", {"id": e.type_id}, "EnumMember", {"id": mid})
    for i, comp in enumerate(e.raw_type.record_components):  # record components -> Parameters
        yield from _emit_parameter(e.type_id, e.kind, comp, i)


# _parent_kind: the parent entry's kind is needed as the HAS_NESTED_TYPE source label. Nested
# types are rare enough that a re-derivation via the id suffix is cheaper than threading the
# parent label through _flatten.
_KIND_BY_SLUG = {"class": "Class", "interface": "Interface", "enum": "Enum", "record": "Record"}


def _parent_kind(e: _Entry) -> str:
    # parent_type_id ends with ".<slug>.<name>[`arity]"; pull the slug.
    tail = e.parent_type_id.rsplit(".", 2)[-2] if e.parent_type_id else "class"
    return _KIND_BY_SLUG.get(tail, "Class")


def _method_id(type_id: str, m: RawMethod) -> str:
    return ids.method_id(type_id, m.name, [p.type for p in m.parameters])


def _emit_method(type_id: str, type_label: str, m: RawMethod, owner_fqcn: str, file_id: str,
                 recv_refs=()) -> Iterator[GraphNode | GraphEdge]:
    mid = _method_id(type_id, m)
    props = {
        "name": m.name,
        "kind": m.kind,
        "accessibility": m.accessibility,
        "is_static": "static" in m.modifiers,
        "is_abstract": "abstract" in m.modifiers,
        "is_final": "final" in m.modifiers,
        "return_type": m.return_type,
        "throws": m.throws,
        "annotations": [a.name for a in m.annotations],
        "source": m.source,
        "doc": m.doc,
        "line_start": m.line_start,
        "line_end": m.line_end,
        # `Type#member` for every type a typed receiver's call was looked up on (the declared type, the
        # supertypes searched, the supertype names that aren't project types), `Type#Type` for a
        # `new Type()` of a project type, and `*#member` for a call matched by name alone (an untypeable
        # receiver, a bare call to another type's method). Such
        # a call can be dropped (the type lacks the member) or bound through a supertype or by name,
        # leaving no edge that changes when a type of that name is added, removed or re-parented, or
        # gains or loses that member (any type, for `*#member`) -- yet a full resolve would decide it anew. This is the handle an incremental resync pulls the caller by
        # (incremental._recv_ref_caller_files), stored on the shared core resolution-refs property
        # (core/incremental_scoped.RESOLUTION_REFS): internal, hidden from query output; None, not
        # absent, when empty, so a resync clears a stale list.
        RESOLUTION_REFS: resolution_refs_value(recv_refs),
    }
    # ADR 0004: an externally-visible method carries a project-INDEPENDENT cross-repo key, so a
    # placeholder emitted by another repo's call heals onto it (reconcile). Name-based
    # (`owner-fqcn#member`, a constructor's member is the type's simple name); a consumer can't
    # reference a package/private method, so those are left off the cross-repo surface.
    # None (not absent) otherwise, so a resync of a method turned private clears its stale key.
    props["linkage_key"] = (ids.extern_method_key(f"{owner_fqcn}#{m.name}")
                            if m.accessibility in ("public", "protected") else None)
    yield GraphNode("Method", {"id": mid}, props)
    yield GraphEdge("HAS_METHOD", type_label, {"id": type_id}, "Method", {"id": mid})
    yield GraphEdge("DEFINES", "File", {"id": file_id}, "Method", {"id": mid})  # per-file ownership (ADR 0005)
    for i, p in enumerate(m.parameters):
        yield from _emit_parameter(mid, "Method", p, i)


def _emit_parameter(parent_id: str, parent_label: str, param, position: int) -> Iterator[GraphNode | GraphEdge]:
    pid = ids.parameter_id(parent_id, position, param.name)
    yield GraphNode("Parameter", {"id": pid}, {
        "name": param.name, "type": param.type, "position": param.position,
        "is_varargs": param.is_varargs,
    })
    yield GraphEdge("HAS_PARAMETER", parent_label, {"id": parent_id}, "Parameter", {"id": pid})


def _emit_field(type_id: str, type_label: str, f) -> Iterator[GraphNode | GraphEdge]:
    fid = ids.field_id(type_id, f.name)
    yield GraphNode("Field", {"id": fid}, {
        "name": f.name, "type": f.type, "accessibility": f.accessibility,
        "is_static": "static" in f.modifiers, "is_final": "final" in f.modifiers,
        "annotations": [a.name for a in f.annotations],
        "line_start": f.line_start, "line_end": f.line_end,
    })
    yield GraphEdge("HAS_FIELD", type_label, {"id": type_id}, "Field", {"id": fid})


# -- pass 2: hierarchy, type references, calls ---------------------------------------------

def _mask_quoted(text: str) -> str:
    """Blank out string and char literals (keeping offsets) so delimiters inside them are ignored."""
    out = list(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in ('"', "'"):
            quote = ch
            out[i] = " "
            i += 1
            while i < len(text):
                cur = text[i]
                out[i] = " "
                if cur == "\\" and i + 1 < len(text):
                    out[i + 1] = " "
                    i += 2
                    continue
                i += 1
                if cur == quote:
                    break
        else:
            i += 1
    return "".join(out)


def _generic_arity(type_text: str | None) -> int | None:
    """The type-argument count written on a type's LAST segment: `IBar<T>` -> 1, `Outer<T>.Inner`
    -> 0, `Map<K, List<V>>` -> 2. A type without generic arguments has arity 0; malformed generic
    text (unbalanced/empty arguments) is None."""
    text = (type_text or "").strip().rstrip("?").strip()
    if not text or text.startswith("(") or text.endswith("]"):
        return None
    structural = _mask_quoted(text)
    angle = 0
    last_dot = -1
    for i, ch in enumerate(structural):
        if ch == "<":
            angle += 1
        elif ch == ">":
            angle -= 1
            if angle < 0:
                return None
        elif ch == "." and angle == 0:
            last_dot = i
    if angle != 0:
        return None
    last = text[last_dot + 1:]
    last_structural = structural[last_dot + 1:]
    if "<" not in last_structural:
        return 0
    if not last_structural.endswith(">"):
        return None
    depth = 0
    start = -1
    for i in range(len(last_structural) - 1, -1, -1):
        ch = last_structural[i]
        if ch == ">":
            depth += 1
        elif ch == "<":
            depth -= 1
            if depth == 0:
                start = i
                break
    if start <= 0:
        return None
    head = last_structural[:start]
    if not head or "<" in head or ">" in head:
        return None
    content = last[start + 1:-1]
    content_structural = last_structural[start + 1:-1]
    args: list[str] = []
    depth = nested = 0
    seg_start = 0
    for i, ch in enumerate(content_structural):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
            if depth < 0:
                return None
        elif ch in "([":
            nested += 1
        elif ch in ")]":
            nested -= 1
        elif ch == "," and depth == 0 and nested == 0:
            args.append(content[seg_start:i])
            seg_start = i + 1
    args.append(content[seg_start:])
    if any(not a.strip() for a in args):
        return None
    return len(args)


def _type_arity(entry: _Entry) -> int:
    """A project type's generic arity, read from its declaration or (a graph-seeded stub) its id suffix."""
    if entry.raw_type.type_parameters:
        return len(entry.raw_type.type_parameters)
    _, sep, suffix = entry.type_id.rsplit(".", 1)[-1].rpartition("`")
    return int(suffix) if sep and suffix.isdigit() else 0


def _base_arity(ref: str | None, name: str | None) -> int | None:
    """The arity written for a base ref; None when the model only kept a stripped simple name."""
    text = ref or (name if name and "<" in name else None)
    return _generic_arity(text) if text else None


def _superclass_ref(rt: RawType) -> tuple[str, int | None] | None:
    if not rt.superclass:
        return None
    return rt.superclass, _base_arity(rt.superclass_ref, rt.superclass)


def _interface_refs(rt: RawType) -> list[tuple[str, int | None]]:
    refs = rt.interface_refs or ()
    return [
        (name, _base_arity(refs[i] if i < len(refs) else None, name))
        for i, name in enumerate(rt.interfaces)
    ]


def _resolve_target(name: str, type_index: dict[str, list[_Entry]], from_package: str, from_module: str,
                    arity: int | None = None) -> _Entry | None:
    base_matches = type_index.get(name)
    if not base_matches:
        return None
    matches = base_matches
    if arity is not None:
        matches = [m for m in base_matches if _type_arity(m) == arity]
        if not matches:
            # A raw Java use (`extends Base`) of a single generic declaration has arity 0 but
            # denotes that one declaration; two generic arities of the name stay ambiguous.
            if arity == 0 and len(base_matches) == 1:
                matches = base_matches
            else:
                return None
    # Bias toward the referrer's own module/package: within one build only the caller's module (plus
    # its deps) is on the classpath, so two modules' same-package `Helper` must not cross-bind. Prefer
    # same-module+same-package, then same-package, then same-module, then anywhere (deterministic).
    same_mod_pkg = [m for m in matches if m.module == from_module and m.package == from_package]
    same_pkg = [m for m in matches if m.package == from_package]
    same_mod = [m for m in matches if m.module == from_module]
    pool = same_mod_pkg or same_pkg or same_mod or matches
    return sorted(pool, key=lambda m: m.type_id)[0]  # deterministic on ambiguity


def _emit_hierarchy(e: _Entry, type_index: dict[str, list[_Entry]]) -> Iterator[GraphEdge]:
    rt = e.raw_type
    sup = _superclass_ref(rt)
    if sup is not None:  # class -> class
        name, arity = sup
        target = _resolve_target(name, type_index, e.package, e.module, arity=arity)
        if target is not None and target.type_id != e.type_id:
            yield GraphEdge("EXTENDS", e.kind, {"id": e.type_id}, target.kind, {"id": target.type_id})
    for iface, arity in _interface_refs(rt):
        target = _resolve_target(iface, type_index, e.package, e.module, arity=arity)
        if target is None or target.type_id == e.type_id:
            continue
        # an interface's `interfaces` list is really its super-interfaces -> EXTENDS.
        rel = "EXTENDS" if e.kind == "Interface" else "IMPLEMENTS"
        yield GraphEdge(rel, e.kind, {"id": e.type_id}, target.kind, {"id": target.type_id})


def _referenced_names(type_text: str | None) -> list[str]:
    if not type_text:
        return []
    return [n for n in _IDENTIFIER_RE.findall(type_text) if n not in _NON_TYPE_TOKENS]


def _emit_type_references(e: _Entry, type_index: dict[str, list[_Entry]]) -> Iterator[GraphEdge]:
    for m in e.raw_type.methods:
        mid = _method_id(e.type_id, m)
        names = set(_referenced_names(m.return_type))
        for p in m.parameters:
            names.update(_referenced_names(p.type))
        yield from _depends_on("Method", mid, names, e, type_index)
    for f in e.raw_type.fields:
        fid = ids.field_id(e.type_id, f.name)
        yield from _depends_on("Field", fid, set(_referenced_names(f.type)), e, type_index)


def _depends_on(from_label: str, from_id: str, names: set[str], e: _Entry, type_index) -> Iterator[GraphEdge]:
    emitted: set[str] = set()
    for name in names:
        target = _resolve_target(name, type_index, e.package, e.module)
        if target is None or target.type_id == e.type_id or target.type_id in emitted:
            continue
        emitted.add(target.type_id)
        yield GraphEdge("DEPENDS_ON", from_label, {"id": from_id}, target.kind, {"id": target.type_id})


def _varargs_ids(e: _Entry) -> set[str]:
    """The ids of `e`'s methods that take varargs, as the graph's Parameter nodes say it: `f(T a)` and
    `f(T... a)` share one method id, whose node is the first declaration's (_emit_type_and_members)."""
    first: dict[str, RawMethod] = {}
    for m in e.raw_type.methods:
        first.setdefault(_method_id(e.type_id, m), m)
    return {mid for mid, m in first.items() if any(p.is_varargs for p in m.parameters)}


_QUOTED_RE = re.compile(r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""")


def _parameter_count(c: _Candidate) -> int:
    """How many parameters the signature in a candidate's id lists, splitting at the commas outside
    `<...>` and outside an annotation (`f(map<k,v>,int)` -> 2). Read from the id because a graph-seeded
    method has no parsed parameters."""
    signature = c.method_id[len(c.owner_id):].partition("(")[2][:-1]
    if not signature:
        return 0
    angles, brackets, count = 0, 0, 1
    for ch in _QUOTED_RE.sub("", signature):
        if ch in "([{":
            brackets += 1
        elif ch in ")]}":
            brackets -= 1
        elif brackets:  # `@A(1 < 2)`: a comparison, not a type argument
            continue
        elif ch in "<>":
            angles += 1 if ch == "<" else -1
        elif ch == "," and angles == 0:
            count += 1
    return count


def _taking(candidates: list[_Candidate], args: int | None) -> list[_Candidate]:
    """The candidates a call passing `args` arguments can reach: as many parameters, or varargs that
    absorb the difference. All of them when the count isn't known."""
    if args is None:
        return candidates
    return [c for c in candidates
            if args == (n := _parameter_count(c)) or (c.is_varargs and args >= n - 1)]


def _pick(candidates: list[_Candidate]) -> str:
    """The owner with the smallest id; of its overloads, a fixed-arity one before a varargs one (Java's
    own order), then the smallest id."""
    owner = min(candidates, key=lambda c: c.method_id).owner_id
    return min((c for c in candidates if c.owner_id == owner), key=lambda c: (c.is_varargs, c.method_id)).method_id


def _pick_method(candidates: list[_Candidate], e: _Entry) -> str:
    """Method analog of _resolve_target's module/package bias: a candidate from the referrer's own
    module+package wins, then same-package, then same-module, then anywhere -- keeps two modules'
    same-named, same-package methods from cross-binding."""
    same_mod_pkg = [c for c in candidates if c.module == e.module and c.package == e.package]
    same_pkg = [c for c in candidates if c.package == e.package]
    same_mod = [c for c in candidates if c.module == e.module]
    return _pick(same_mod_pkg or same_pkg or same_mod or candidates)


def _resolve_call(call: RawCall, e: _Entry, member_types: dict[str, str], imports: dict[str, str],
                  type_index: dict[str, list[_Entry]], method_index: dict[str, list[_Candidate]],
                  refs: set[str] | None = None, by_id: dict[str, _Entry] | None = None,
                  static_imports: dict[str, list[str]] | None = None):
    """Resolve one call to one of:
      * ``("local", target_method_id, extra_props)`` -- binds to a project Method (as before);
      * ``("extern", _Extern)`` -- a callee we can NAME but that isn't defined here (a JDK/stdlib
        or other-repo method) -> a placeholder, ADR 0004;
      * ``None`` -- a callee we genuinely can't name (a bare/inherited call, a local of unknown type),
        or an intra-project dangling reference (a missing member of a *project* type -- deliberately
        left dropped, so an incremental resync leaves no stale `extern://` behind).

    A call binds only to a method or constructor its argument count fits (_taking); of several, _pick
    decides (their parameter types aren't compared). `new X()` -> the constructor of
    the X in scope: a member type, else the imported one, else a package-wide lookup. An identifier
    receiver is typed, in Java's own lookup order: a local variable / parameter in scope (its
    declared type -- an untyped one binds NOTHING rather than a same-named guess), else a field declared
    on the calling type (its declared type), else a type name (a static `Type.m()`); the call then
    resolves on that type or the nearest project supertype that declares the member. A bare / `this` call
    prefers the same type, then (bare only) a type a static import names for it -- and no other when there
    is one, unless a supertype or enclosing type has the method -- then same package, then anywhere; an identifier receiver none of the above can type (an
    inherited field) keeps that best-effort name match. `refs` collects the `Type#member` keys the call
    was decided by (see _emit_method)."""
    refs = refs if refs is not None else set()
    by_id = by_id if by_id is not None else {t.type_id: t for entries in type_index.values() for t in entries}
    if call.is_new:
        # a type of this name added or removed anywhere (a nearer one, say), or a constructor this one
        # gains or loses, re-decides the call; a dropped call has no other tie to the type
        refs.add(f"{call.name}#{call.name}")
        head = _receiver_head(call.receiver_type) if call.receiver_type else None
        if head is not None and head[1] is not None:  # `new Outer.Inner()` / `new p.Foo()`: as written
            consulted = {call.name}
            kind, found = _written_type(call.name, head[1], imports, e, type_index, by_id, consulted)
            # the names that decided it (`Outer` of an external `Outer.Inner`, too): a type of one of them
            # added or removed later re-decides the call
            refs.update(f"{n}#{call.name}" for n in consulted)
            if kind == "extern":
                return _extern_result(call.name, call.name, imports, receiver_type=None, fqcn=found)
            target = found
            if target is None:
                return None
        else:  # a member type in scope, else the type the file imports, else a package-wide lookup
            consulted = set()
            kind, target = _written_type(call.name, None, imports, e, type_index, by_id, consulted)
            refs.update(f"{n}#{call.name}" for n in consulted)
            if kind == "extern":
                return _extern_result(call.name, call.name, imports, receiver_type=None, fqcn=target)
        if target is not None:
            ctors = [c for c in method_index.get(call.name) or () if c.owner_id == target.type_id and c.is_ctor]
            fits = _taking(ctors, call.args)
            # none (an implicit constructor, a record's canonical one) -> intra-project, drop
            return ("local", _pick(fits), {}) if fits else None
        # `new` of a type not in this project -> external constructor (member = the type's name).
        return _extern_result(call.name, call.name, imports, receiver_type=None)

    candidates = _taking([c for c in method_index.get(call.name) or () if not c.is_ctor], call.args)
    recv = call.receiver
    if recv is not None and recv != "this":
        if call.receiver_local:  # a local/parameter shadows any same-named field
            if call.receiver_type is None:
                return None  # `var x = foo()` / untyped lambda param: unknown type -> never guess
            return _resolve_on_type(call.receiver_type, call.name, e, candidates, imports, type_index, refs, by_id)
        rtype = member_types.get(recv)
        if rtype is not None:
            return _resolve_on_type(rtype, call.name, e, candidates, imports, type_index, refs, by_id)
        # A bare identifier receiver that isn't a local or a field: a static `Type.method` call when
        # it names a type -- a project type (resolve on it), or an import-bound / known java.lang /
        # capitalized-per-convention external type (a placeholder, never a same-named project method).
        # A CONSTANT_CASE name is a constant by convention (an inherited `LOG` / `STORE` field), not a type.
        if _resolve_target(recv, type_index, e.package, e.module) is not None or recv in imports \
                or recv in _JAVA_LANG or (recv[:1].isupper() and not _is_constant_case(recv)):
            return _resolve_on_type(recv, call.name, e, candidates, imports, type_index, refs, by_id)
        # Untypeable (e.g. a field inherited from a superclass): best-effort name match, as before. The
        # name decided that, so a project type of that name added later (`URLS.open()` once `URLS`
        # exists) must re-resolve the call: record it like a typed receiver. Every project method of
        # the name decided it too, so one added or removed anywhere re-decides it: `*#name`.
        refs.update((f"{recv}#{call.name}", f"*#{call.name}"))
        return ("local", _pick_method(candidates, e), {}) if candidates else None

    same_type = [c for c in candidates if c.owner_id == e.type_id]  # same-module already (type_id is module-scoped)
    if same_type:
        return "local", _pick(same_type), {}
    owners = (static_imports or {}).get(call.name) if recv is None and not call.chained else None
    if owners:  # `import static p.Util.build`: that type's method (or its supertype's), no other
        consulted: set[str] = set()
        inherited = _member_in_scope(call.name, call.args, e, method_index, type_index, by_id, consulted)
        refs.update(f"{n}#{call.name}" for n in consulted)
        if inherited is not None:  # an inherited or enclosing type's method hides the import
            return ("local", _pick(inherited), {}) if inherited else None
        hits = [_resolve_on_type(o, call.name, e, candidates, imports, type_index, refs, by_id) for o in owners]
        # overloads imported from several types: a project one that takes the arguments, else a library's
        return next((h for h in hits if h and h[0] == "local"), next((h for h in hits if h), None))
    # Not the calling type's own method: decided by every project method of the name (`*#name`).
    refs.add(f"*#{call.name}")
    if not candidates:
        return None  # unqualified / inherited call with no project method -- can't name the owner
    return "local", _pick_method(candidates, e), {}


def _member_in_scope(name: str, args: int | None, e: _Entry, method_index: dict[str, list[_Candidate]],
                     type_index: dict[str, list[_Entry]], by_id: dict[str, _Entry],
                     consulted: set[str]) -> list[_Candidate] | None:
    """The methods a bare `name(...)` in `e` reaches as a member: of `e` or the innermost enclosing type
    that has or inherits a method of that name (Java looks no further, whatever its parameters), those of
    the nearest type that take the arguments. None when no type in scope has one."""
    named = [c for c in method_index.get(name) or () if not c.is_ctor]
    scope: _Entry | None = e
    while scope is not None:
        members = [[c for c in named if c.owner_id == owner.type_id and (owner is scope or not c.is_private)]
                   for owner, _ in _supertypes(scope, type_index, consulted)]
        if any(members):
            return next((fits for m in members if (fits := _taking(m, args))), [])
        scope = by_id.get(scope.type_id.rsplit(".", 2)[0])
    return None


def _is_constant_case(name: str) -> bool:
    """`LOG`, `DEFAULT_STORE`: Java's naming convention for a constant (a field), never a type's name."""
    return len(name) > 1 and name.upper() == name and any(ch.isalpha() for ch in name)


def _strip_type_args(type_text: str) -> str:
    """Drop balanced `<...>` type arguments, keeping what follows them: `Outer<String>.Inner` ->
    `Outer.Inner`, `List<Store>` -> `List`, `Map<K, List<V>>[]` -> `Map[]`."""
    out, depth = [], 0
    for ch in type_text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _is_java_identifier(segment: str) -> bool:
    """A legal Java identifier: Unicode letters/digits/`_` (Python's rules) plus `$` (`Store$Impl`)."""
    return segment.replace("$", "_").isidentifier()


# a type-use annotation inside a type as written (`p.@A Foo`, `@B(x = 1) Foo`): not part of the type's name
_TYPE_ANNOTATION = re.compile(r"@\s*[\w$.]+\s*(?:\((?:[^()]|\([^()]*\))*\))?")


def _receiver_head(type_text: str) -> tuple[str, str | None] | None:
    """`(simple name, written qualified name or None)` of the type a receiver's declared type denotes --
    the OUTER type (`List` for `List<Store>`, never a type argument), `("Entry", "Map.Entry")` for a
    qualified one, `("Inner", "Outer.Inner")` for `Outer<String>.Inner`. None when no method can be named
    on it: a primitive, an array, empty or unparseable text."""
    head = "".join(_strip_type_args(_TYPE_ANNOTATION.sub(" ", type_text)).split())
    if not head or "[" in head or head in _NON_TYPE_TOKENS:
        return None
    segments = head.split(".")
    if not all(_is_java_identifier(s) for s in segments):
        return None
    return (segments[-1], head) if len(segments) > 1 else (head, None)


def _pinned_fqcn(simple: str, written: str | None, imports: dict[str, str]) -> str | None:
    """The fqcn the source pins a receiver type to, or None when only its simple name is known: a
    fully-qualified `a.b.Foo` as written; `Map.Entry` with `Map` imported -> `java.util.Map.Entry`; a
    simple name with a single-type import -> the import. An unimported `Outer.Inner` / simple name (same
    package, a wildcard import, java.lang) isn't pinned."""
    if written is None:
        return imports.get(simple)
    outer, rest = written.split(".", 1)
    if not outer[:1].isupper():
        return written
    outer_fqcn = imports.get(outer)
    return f"{outer_fqcn}.{rest}" if outer_fqcn else None


def _nested_path(t: _Entry, by_id: dict[str, _Entry]) -> str:
    """`t`'s name qualified by its enclosing types, outermost first: `Outer.Inner` (`Inner` for a
    top-level type). Read from the type ids -- a nested type's id is its parent's id plus
    `.<kind>.<name>` -- so a graph-seeded stub (which carries no parent) nests exactly like a parsed type."""
    names = [t.name]
    parent = by_id.get(t.type_id.rsplit(".", 2)[0])
    while parent is not None and len(names) < 64:
        names.append(parent.name)
        parent = by_id.get(parent.type_id.rsplit(".", 2)[0])
    return ".".join(reversed(names))


def _resolve_fqcn(fqcn: str, simple: str, type_index: dict[str, list[_Entry]], by_id: dict[str, _Entry],
                  e: _Entry) -> _Entry | None:
    """The project type named `fqcn` (`p.Foo`, or a nested `p.Outer.Inner` -- its whole enclosing chain
    must match), else None -- never a same-named type of another package or another enclosing type."""
    pool = [t for t in type_index.get(simple, ())
            if (f"{t.package}.{_nested_path(t, by_id)}" if t.package else _nested_path(t, by_id)) == fqcn]
    return _resolve_target(simple, {simple: pool}, e.package, e.module) if pool else None


def _unique_type(name: str, type_index: dict[str, list[_Entry]], arity: int | None = None) -> _Entry | None:
    """The project type a recorded supertype name denotes, only when exactly one has that name (and
    generic arity): telling `p.Base` from `q.Base` would need the declaring file's imports, which a
    graph-seeded type doesn't carry, so an ambiguous name denotes nothing (no edge rather than a guess).
    A raw use (arity 0) may denote a single generic declaration of that name."""
    base_matches = type_index.get(name) or ()
    if arity is None:
        found = list(base_matches)
    else:
        found = [t for t in base_matches if _type_arity(t) == arity]
        if not found and arity == 0 and len(base_matches) == 1:
            found = list(base_matches)
    return found[0] if len(found) == 1 else None


def _supertypes(t: _Entry, type_index: dict[str, list[_Entry]], consulted: set[str]) -> Iterator[tuple[_Entry, bool]]:
    """(type, is it on the class chain): `t`, then its project superclass chain (True), then the project
    interfaces those implement or extend, breadth-first (False) -- the order Java finds an inherited
    method in (a class's method wins over an interface's). A supertype is followed only when its name
    and generic arity identify one type (_unique_type); a cycle stops. `consulted` collects every
    supertype name looked up, project type or not."""
    seen = {t.type_id}
    chain = [t]
    cur = t
    while (sup_ref := _superclass_ref(cur.raw_type)) is not None:
        name, arity = sup_ref
        consulted.add(name)
        sup = _unique_type(name, type_index, arity)
        if sup is None or sup.type_id in seen:
            break
        seen.add(sup.type_id)
        chain.append(sup)
        cur = sup
    for c in chain:
        yield c, True
    queue = list(chain)
    i = 0
    while i < len(queue):
        cur = queue[i]
        i += 1
        for name, arity in _interface_refs(cur.raw_type):
            consulted.add(name)
            sup = _unique_type(name, type_index, arity)
            if sup is not None and sup.type_id not in seen:
                seen.add(sup.type_id)
                queue.append(sup)
                yield sup, False


def _interface_ancestors(t: _Entry, type_index: dict[str, list[_Entry]]) -> set[str]:
    """Type ids of every project interface `t` extends, transitively (unique names/arity only, as _supertypes)."""
    out: set[str] = set()
    todo = [t]
    while todo:
        for name, arity in _interface_refs(todo.pop().raw_type):
            sup = _unique_type(name, type_index, arity)
            if sup is not None and sup.type_id not in out and sup.type_id != t.type_id:
                out.add(sup.type_id)
                todo.append(sup)
    return out


def _member_type(simple: str, e: _Entry, type_index: dict[str, list[_Entry]], by_id: dict[str, _Entry],
                 consulted: set[str]) -> _Entry | None:
    """A type named `simple` that the caller's type or a type enclosing it declares or inherits -- what an
    unqualified name means there before any import or package-wide lookup (`Z.run(Inner x)` -> `Z.Inner`),
    the innermost first. `consulted` gets the supertype names looked up."""
    named = type_index.get(simple) or ()
    scope: _Entry | None = e
    while scope is not None and named:
        for owner, _ in _supertypes(scope, type_index, consulted):
            members = [t for t in named if t.type_id.rsplit(".", 2)[0] == owner.type_id
                       and (owner is scope or t.raw_type.accessibility != "private")]
            if members:
                return min(members, key=lambda t: t.type_id)
        scope = by_id.get(scope.type_id.rsplit(".", 2)[0])
    return None


def _written_type(simple: str, written: str | None, imports: dict[str, str], e: _Entry,
                  type_index: dict[str, list[_Entry]], by_id: dict[str, _Entry], consulted: set[str]):
    """What a type as written at a use in `e` denotes: ``("project", entry)``; ``("none", None)`` -- a
    nested name under a project type that lacks it (no edge, no guess); or ``("extern", fqcn or None)``
    -- not a project type (fqcn None: name it from the imports / java.lang). A simple name means a
    member type in scope first, then an import, then the package-wide lookup; a pinned fqcn (written
    qualified, or imported) only the project type of that fqcn; an unpinned nested `Outer.Inner` only a
    type whose enclosing chain ends that way. `consulted` gets the names that decided it."""
    member = _member_type(simple, e, type_index, by_id, consulted) if written is None else None
    if member is not None:
        return "project", member
    pinned = _pinned_fqcn(simple, written, imports)
    if pinned is not None:
        target = _resolve_fqcn(pinned, simple, type_index, by_id, e)
        return ("project", target) if target is not None else ("extern", pinned)
    if written is not None:  # an unpinned `Outer.Inner` (a lowercase head is always pinned)
        # `Outer` is a member type in scope, else a top-level type (by package / module bias; a nested
        # one only when no top-level type has the name); `Inner` is then a member of THAT type only --
        # never a same-suffixed nested type of another package or another enclosing type
        outer, rest = written.split(".", 1)
        segments = written.split(".")
        consulted.update(segments)
        owner = _member_type(outer, e, type_index, by_id, consulted)
        if owner is None:
            named = type_index.get(outer) or []
            top = [t for t in named if t.type_id.rsplit(".", 2)[0] not in by_id]
            owner = _resolve_target(outer, {outer: top or named}, e.package, e.module) if named else None
        if owner is None:
            return "extern", f"{_fqcn(outer, imports)}.{rest}"
        for seg in segments[1:]:
            members = sorted((t for t in type_index.get(seg, ()) if t.type_id.rsplit(".", 2)[0] == owner.type_id),
                             key=lambda t: t.type_id)
            if not members:
                return "none", None  # the written enclosing type is a project type without that nested type
            owner = members[0]
        return "project", owner
    target = _resolve_target(simple, type_index, e.package, e.module)
    return ("project", target) if target is not None else ("extern", None)


def _resolve_on_type(type_text: str, member: str, e: _Entry, candidates: list[_Candidate],
                     imports: dict[str, str], type_index: dict[str, list[_Entry]], refs: set[str],
                     by_id: dict[str, _Entry]):
    """Resolve `member` called on a receiver of static type `type_text` (a local's, a parameter's or a
    field's declared type, or a static call's type name): a PROJECT type -> its own method of that name,
    else the nearest project supertype's (``None`` if none declares it: intra-project dangling, GUARD per
    ADR 0004); a non-project type -> a placeholder keyed by the type's fqcn (ADR 0004); a type variable
    (the caller's or an enclosing type's) / primitive / array -> ``None``. A type the source pins to an
    fqcn (written qualified, or imported) only matches the project type of that fqcn; an unpinned nested
    `Outer.Inner` only a project type whose enclosing chain ends that way (none: no edge if `Outer` is a
    project type, else a placeholder)."""
    head = _receiver_head(type_text)
    if head is None:
        return None
    simple, written = head
    if written is None and (simple in e.raw_type.type_parameters or simple in e.outer_type_parameters):
        return None  # a type variable (never qualified: `p.Store` is a type even beside a `<Store>`)
    consulted = {simple}
    kind, found = _written_type(simple, written, imports, e, type_index, by_id, consulted)
    if kind == "none":
        refs.update(f"{n}#{member}" for n in consulted)
        return None
    target_type = found if kind == "project" else None
    if target_type is not None:
        hit = None
        iface_hits: list[tuple[_Entry, list]] = []
        for owner, on_class_chain in _supertypes(target_type, type_index, consulted):
            consulted.add(owner.name)
            matches = [c for c in candidates if c.owner_id == owner.type_id]
            if matches and on_class_chain:
                # a private method of a SUPERclass isn't inherited: only its visible overloads are
                # candidates; none -> Java would look further (an interface default); rather than model
                # that, no edge
                eligible = matches if owner is target_type else [c for c in matches if not c.is_private]
                if eligible:
                    hit = "local", _pick(eligible), {"receiver_type": target_type.name}
                break
            if matches:
                iface_hits.append((owner, matches))
        if hit is None and iface_hits:
            # No class declares it: an interface method another declaring interface overrides isn't the
            # one Java selects. One left -> it; several unrelated ones -> ambiguous, no edge.
            overridden = {a for owner, _ in iface_hits for a in _interface_ancestors(owner, type_index)}
            left = [(owner, m) for owner, m in iface_hits if owner.type_id not in overridden]
            if len(left) == 1:
                hit = "local", _pick(left[0][1]), {"receiver_type": target_type.name}
        refs.update(f"{n}#{member}" for n in consulted)
        return hit
    refs.update(f"{n}#{member}" for n in consulted)
    return _extern_result(simple, member, imports, receiver_type=simple, fqcn=found)


def _extern_result(type_simple: str, member: str, imports: dict[str, str], receiver_type: str | None,
                   fqcn: str | None = None):
    """Build the `("extern", _Extern)` result for a call on `type_simple.member` -- resolving the
    type's fqcn from this file's imports (unless the source wrote it qualified: `fqcn`) so the linkage
    key matches the real definition's."""
    fqcn = fqcn or _fqcn(type_simple, imports)
    qualified = f"{fqcn}#{member}"
    return "extern", _Extern(
        linkage=ids.extern_method_key(qualified),
        name=member,
        qualified=qualified,
        origin=_origin(fqcn),
        receiver_type=receiver_type,
    )


def _resolve_calls(e: _Entry, type_index: dict[str, list[_Entry]], method_index: dict[str, list[_Candidate]],
                   imports: dict[str, str], by_id: dict[str, _Entry],
                   static_imports: dict[str, list[str]]) -> dict[str, tuple[list, set[str], list[int]]]:
    """method id -> (each call's resolution, in source order; the `Type#member` keys its typed receivers
    were decided by; each call's line, parallel to the resolutions)."""
    member_types = {f.name: f.type for f in e.raw_type.fields if f.type}
    out: dict[str, tuple[list, set[str], list[int]]] = {}
    for m in e.raw_type.methods:
        refs: set[str] = set()
        hits = [_resolve_call(call, e, member_types, imports, type_index, method_index, refs, by_id, static_imports)
                for call in m.calls]
        lines = [call.line for call in m.calls]
        mid = _method_id(e.type_id, m)
        if mid in out:  # `run()` and `Run()` share a (lowercased) id: one node carries both bodies' calls
            out[mid][0].extend(hits)
            out[mid][1].update(refs)
            out[mid][2].extend(lines)
        else:
            out[mid] = (hits, refs, lines)
    return out


# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them).
_MAX_CALL_LINES = 20


def _emit_calls(e: _Entry, calls: dict[str, tuple[list, set[str], list[int]]], emitted_externs: set[str],
                with_lines: bool = True) -> Iterator[GraphNode | GraphEdge]:
    """One CALLS edge per (caller method, target), carrying the line of every call site that reached it
    (`lines`, sorted, capped) -- the call-site evidence ask/locate/get_context cite (#950). `with_lines` False
    (a type id several files define) writes `lines: None` instead: the writer's `SET r += props` never removes
    an omitted key, so a stale `lines` would survive a resync."""
    for mid in calls:  # once per method id: colliding declarations' calls are already merged
        emitted: set[str] = set()  # dedup CALLS targets from this method (project id or placeholder id)
        sites: dict[str, set[int]] = defaultdict(set)  # target id -> the lines of every call site that reached it
        out: list[GraphNode | GraphEdge] = []
        for hit, line in zip(calls[mid][0], calls[mid][2]):
            if hit is None:
                continue
            if hit[0] == "local":
                _, target_id, extra = hit
                if line > 0:
                    sites[target_id].add(line)
                if target_id in emitted:
                    continue
                emitted.add(target_id)
                out.append(GraphEdge("CALLS", "Method", {"id": mid}, "Method", {"id": target_id},
                                     {"resolution": "name", **extra}))
            else:  # ("extern", _Extern): a placeholder Method reached by an ordinary CALLS edge (ADR 0004)
                ext = hit[1]
                if line > 0:
                    sites[ext.linkage].add(line)
                if ext.linkage in emitted:
                    continue
                emitted.add(ext.linkage)
                if ext.linkage not in emitted_externs:
                    emitted_externs.add(ext.linkage)
                    out.append(_external_method_node(ext))
                props = {"resolution": "external"}
                if ext.receiver_type is not None:
                    props["receiver_type"] = ext.receiver_type
                out.append(GraphEdge("CALLS", "Method", {"id": mid}, "Method", {"id": ext.linkage}, props))
        for it in out:
            if isinstance(it, GraphEdge):
                it.properties["lines"] = sorted(sites[it.to_key["id"]])[:_MAX_CALL_LINES] if with_lines else None
        yield from out


# -- helpers -------------------------------------------------------------------------------

def _import_index(rf: RawFile) -> dict[str, str]:
    """Map a simple type name to its fqcn from this file's single-type imports, so a call on an
    external/JDK receiver can be named by its real fqcn (ADR 0004). Wildcard/static imports carry
    no simple-name -> fqcn mapping, so they're skipped; a plain (non-static) type import wins."""
    idx: dict[str, str] = {}
    for imp in rf.imports:
        if imp.is_wildcard or imp.is_static:
            continue
        idx.setdefault(imp.name.rsplit(".", 1)[-1], imp.name)
    return idx


def _static_import_index(rf: RawFile) -> dict[str, list[str]]:
    """Member name -> the types this file statically imports it from (`import static p.Util.build` ->
    `{"build": ["p.Util"]}`; Java allows several). A static wildcard names no member, so it's skipped."""
    idx: dict[str, list[str]] = {}
    for imp in rf.imports:
        if imp.is_static and not imp.is_wildcard and "." in imp.name:
            owner, member = imp.name.rsplit(".", 1)
            idx.setdefault(member, []).append(owner)
    return idx


def _fqcn(simple: str, imports: dict[str, str]) -> str:
    """Resolve a simple type name to its fully-qualified name via this file's imports, falling back
    to `java.lang` for the implicit types, else the bare simple name (still a stable linkage key)."""
    if simple in imports:
        return imports[simple]
    if simple in _JAVA_LANG:
        return f"java.lang.{simple}"
    return simple


def _type_fqcn(e: _Entry) -> str:
    """The type's canonical name -- enclosing types included (`p.Outer.Inner`), as a consumer imports or
    writes it -- used as the owner portion of a real method's cross-repo linkage key, so a placeholder a
    consumer keyed `extern://java/p.Outer.Inner#m` heals onto it."""
    return e.qualified or (f"{e.package}.{e.name}" if e.package else e.name)


def _external_method_node(ext: _Extern) -> GraphNode:
    """A placeholder for an unresolved call, keyed by its cross-repo linkage so a later ingest of
    the defining repo takes it over (ADR 0004). Shallow: shape mirrors a real Method so the same
    CALLS queries reach it; `resolved:false` + `origin` mark it."""
    return GraphNode("Method", {"id": ext.linkage}, {
        "name": ext.name, "qualified_name": ext.qualified, "resolved": False,
        "origin": ext.origin, "linkage_key": ext.linkage,
    })


def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _basename(path: str) -> str:
    return _norm(path).rsplit("/", 1)[-1]
