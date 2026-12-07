"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file decisions a single file can't -- materializing the package tier, resolving
EXTENDS/IMPLEMENTS and parameter/return/field type references to project types, and best-effort
call resolution.

Adapted from the C# ingestor's resolution (Java is its structural sibling), pared to Java: the
tier is `Package`; EXTENDS vs IMPLEMENTS needs no naming heuristic because Java exposes the
single `superclass` separately from the `interfaces` list; and the C# DTO/APIEndpoint layer is
dropped (a Spring enrichment is the future analog).

Name-based only -- this is the fast tree-sitter engine, so every CALLS edge is stamped
`resolution="name"`. A future deep JDT/javac pass would re-emit the same node ids with a
stronger provenance (the two-phase model). Ambiguous or unresolved references produce no edge
rather than a wrong guess -- the same trade-off as the C#/PL/SQL ingestors.

What "name-based" still uses, without type inference: the receiver's declared type (a field, a
parameter, a typed local, a static `Type.` call, or a builder chain followed through declared
return types), then -- among a type's overloads -- the argument count (varargs-aware) and the
argument types the parser can see (literals, `new T()`, casts, `X.class`, typed names). A call
that still fits several overloads binds only on an exact match, as javac would; otherwise it is
left unresolved. Left to the deep pass: generic inference, lambdas, inherited-vs-overridden
dispatch, and argument expressions whose type needs inference (method results, fields of other
objects)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from auryn.core.graph_model import GraphEdge, GraphNode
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
    seed_ctor_id: str | None = None  # a NON-emit (seed) type's constructor id, for `new` resolution


@dataclass
class JavaGraphIndex:
    """Java resolution tables seeded from the GRAPH for the NON-emit files (ADR 0005), so
    `resolve_incremental` can resolve an emit file's cross-file/cross-package refs without re-parsing
    the project. type_index carries lightweight `_Entry` stubs (empty raw_type; `seed_ctor_id` lets a
    `new` target resolve its constructor); method_index/packages mirror what the full resolve builds
    from entries. Reconstructed by `java.incremental.read_java_index`."""

    packages: set = field(default_factory=set)
    type_index: dict = field(default_factory=dict)     # name -> [_Entry stub]
    method_index: dict = field(default_factory=dict)   # name -> [(type_id, method_id, package, module)]
    # Signature facts overload selection needs for the untouched methods (as the full resolve reads
    # them off the raw methods): varargs, declared return types (builder chains), declared parameter
    # types (case kept: `Float` vs `float`).
    varargs_ids: set = field(default_factory=set)
    return_types: dict = field(default_factory=dict)   # method id -> declared return type
    param_types: dict = field(default_factory=dict)    # method id -> [declared parameter type]


def make_type_stub(type_id: str, kind: str, name: str, package: str, module: str, ctor_id: str | None,
                   supertypes: list[str] | None = None, type_parameters: list[str] | None = None) -> _Entry:
    """A lightweight `_Entry` for a NON-emit type the seed provides: only id/kind/name/package/module
    are needed to point a resolved edge at it (module biases same-module resolution); `ctor_id` (its
    graph constructor, if any) lets an emit file's `new` resolve without the raw type body.
    `supertypes` (simple names of its project EXTENDS/IMPLEMENTS targets) and `type_parameters` let
    overload selection see inherited methods and generic parameters as a full resolve does."""
    raw = RawType(kind=kind, name=name, package=package, interfaces=list(supertypes or []),
                  type_parameters=list(type_parameters or []))
    return _Entry(type_id, kind, name, package, raw,
                  file_id="", parent_type_id=None, scope_id="", scope_label=None, module=module, seed_ctor_id=ctor_id)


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
                                        m.line_start, m.line_end, name, called, called_sites))
    return out


def _resolve(raw_files: list[RawFile], project_id: str, seed: JavaGraphIndex | None) -> Iterator[GraphNode | GraphEdge]:
    # Stable path order so a symbol somehow defined in several files reduces to an order-INDEPENDENT
    # winner -- identical here and in resolve_incremental's subset (ADR 0005). Java forbids duplicate
    # FQNs so this is belt-and-braces, but keeps the invariant the engine relies on.
    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))

    file_ids: dict[str, str] = {}
    imports_by_file: dict[str, dict[str, str]] = {}  # file_id -> {simple type name -> fqcn}
    modules_by_path: dict[str, str] = {}  # rf.path -> Maven/Gradle module (path-derived scope root)
    file_modules: list[tuple[str, str]] = []  # (file_id, module): File-DEFINES-Module provenance
    file_packages: list[tuple[str, str, str]] = []  # (file_id, module, package): File-DEFINES-Package provenance
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        file_ids[rf.path] = fid
        imports_by_file[fid] = _import_index(rf)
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
    emit_entries = [e for e in emit_entries if not (e.type_id in seen_tids or seen_tids.add(e.type_id))]

    # Resolution indices span emit entries + the graph-seeded non-emit symbols, so an emit file's
    # cross-file/cross-package reference still resolves to an untouched target.
    type_index: dict[str, list[_Entry]] = defaultdict(list)
    for e in emit_entries:
        type_index[e.name].append(e)
    method_index: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    for e in emit_entries:
        for m in e.raw_type.methods:
            method_index[m.name].append((e.type_id, _method_id(e.type_id, m), e.package, e.module))
    if seed is not None:
        for name, stubs in seed.type_index.items():
            type_index[name].extend(stubs)
        for name, tuples in seed.method_index.items():
            method_index[name].extend(tuples)

    emit_methods = [(_method_id(e.type_id, m), m) for e in emit_entries for m in e.raw_type.methods]
    ctx = _CallContext(
        type_index=type_index, method_index=method_index,
        varargs_ids={mid for mid, m in emit_methods if m.parameters and m.parameters[-1].is_varargs},
        by_type_id={x.type_id: x for xs in type_index.values() for x in xs},
        return_types={mid: m.return_type for mid, m in emit_methods if m.return_type},
        param_types={mid: [p.type for p in m.parameters] for mid, m in emit_methods},
    )
    if seed is not None:  # untouched methods: the same signature facts, read back from the graph
        ctx.varargs_ids |= seed.varargs_ids
        for mid, rt in seed.return_types.items():
            ctx.return_types.setdefault(mid, rt)
        for mid, pts in seed.param_types.items():
            ctx.param_types.setdefault(mid, pts)

    # Pass 1: nodes + structural edges (so pass 2's cross-refs always have a landing node). EMIT ONLY
    # the emit entries; seed entries exist purely as resolution targets.
    for e in emit_entries:
        yield from _emit_type_and_members(e)
    # Pass 2: cross-references. `emitted_externs` dedups placeholder nodes across the whole pass
    # so N callers of one JDK/other-repo method MERGE onto a single node (ADR 0004).
    emitted_externs: set[str] = set()
    for e in emit_entries:
        yield from _emit_hierarchy(e, type_index)
        yield from _emit_type_references(e, type_index)
        yield from _emit_calls(e, ctx, imports_by_file.get(e.file_id, {}), emitted_externs)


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
             entries: list[_Entry], module: str) -> None:
    """`scope_root` is the file's per-file scope root (its Module for a subproject, else the Project --
    see _scope_root), which the package tier and default-package types nest under, so two modules'
    identically-named packages/types stay distinct."""
    if parent_type_id is not None:
        tid = ids.type_id(parent_type_id, rt.kind, rt.name, rt.type_parameters)
        scope_id, scope_label = parent_type_id, None
    elif package:
        scope_id = ids.package_id(scope_root, package)
        scope_label = "Package"
        tid = ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters)
    else:
        # default-package types hang off the scope root: the Module for a subproject, else the Project.
        scope_id, scope_label = scope_root, ("Module" if module else "Project")
        tid = ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters)

    entries.append(_Entry(tid, rt.kind, rt.name, package, rt, file_id, parent_type_id, scope_id, scope_label, module=module))
    for nested in rt.nested_types:
        _flatten(nested, file_id, scope_root, tid, package, entries, module)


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
    if rt.kind == "Class":
        props.update(is_abstract="abstract" in rt.modifiers, is_final="final" in rt.modifiers,
                     is_static="static" in rt.modifiers)
    elif rt.kind == "Record":
        props["components"] = [p.name for p in rt.record_components]
    return props


def _emit_type_and_members(e: _Entry) -> Iterator[GraphNode | GraphEdge]:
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
    for m in e.raw_type.methods:
        yield from _emit_method(e.type_id, e.kind, m, owner_fqcn, e.file_id)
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


def _emit_method(type_id: str, type_label: str, m: RawMethod, owner_fqcn: str, file_id: str) -> Iterator[GraphNode | GraphEdge]:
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
    }
    # ADR 0004: an externally-visible method carries a project-INDEPENDENT cross-repo key, so a
    # placeholder emitted by another repo's call heals onto it (reconcile). Name-based
    # (`owner-fqcn#member`, a constructor's member is the type's simple name); a consumer can't
    # reference a package/private method, so those are left off the cross-repo surface.
    if m.accessibility in ("public", "protected"):
        props["linkage_key"] = ids.extern_method_key(f"{owner_fqcn}#{m.name}")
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
    })
    yield GraphEdge("HAS_FIELD", type_label, {"id": type_id}, "Field", {"id": fid})


# -- pass 2: hierarchy, type references, calls ---------------------------------------------

def _resolve_target(name: str, type_index: dict[str, list[_Entry]], from_package: str, from_module: str) -> _Entry | None:
    matches = type_index.get(name)
    if not matches:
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
    if rt.superclass:  # class -> class
        target = _resolve_target(rt.superclass, type_index, e.package, e.module)
        if target is not None and target.type_id != e.type_id:
            yield GraphEdge("EXTENDS", e.kind, {"id": e.type_id}, target.kind, {"id": target.type_id})
    for iface in rt.interfaces:
        target = _resolve_target(iface, type_index, e.package, e.module)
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


def _resolve_call(call: RawCall, e: _Entry, member_types: dict[str, str], imports: dict[str, str],
                  ctx: _CallContext):
    """Resolve one call to one of:
      * ``("local", target_method_id, extra_props)`` -- binds to a project Method (as before);
      * ``("extern", _Extern)`` -- a callee we can NAME but that isn't defined here (a JDK/stdlib
        or other-repo method) -> a placeholder, ADR 0004;
      * ``None`` -- a callee we genuinely can't name (a bare/inherited call), or an intra-project
        dangling reference (a missing member of a *project* type -- deliberately left dropped, so
        an incremental resync leaves no stale `extern://` behind).

    `new X()` -> X's constructor; a receiver whose type is known (a local, parameter or field, or a
    static `Type.` call) resolves on that type or its nearest supertype; a bare / `this` call on the
    calling type, its supertypes, then its enclosing types; a receiver we can't type (a `var`, a
    chain) only when the name has a single fitting project method. Among overloads, `_choose`."""
    type_index, method_index = ctx.type_index, ctx.method_index
    if call.is_new:
        target = _resolve_target(call.name, type_index, e.package, e.module)
        if target is not None:
            ctor = next((m for m in target.raw_type.methods if m.kind == "CONSTRUCTOR"), None)
            if ctor is not None:
                return "local", _method_id(target.type_id, ctor), {}
            if target.seed_ctor_id:  # a NON-emit target: its constructor id came from the graph seed
                return "local", target.seed_ctor_id, {}
            return None  # a project type's implicit/absent constructor -> intra-project, drop
        # `new` of a type not in this project -> external constructor (member = the type's name).
        return _extern_result(call.name, call.name, imports, receiver_type=None)

    candidates = method_index.get(call.name)
    if not candidates:
        # No project method of this name -> external if we can name the receiver's owning type.
        return _extern_call(call, e, member_types, imports, ctx)

    if call.receiver is not None and call.receiver != "this":
        rtype = call.receiver_type if call.receiver_is_local else (call.receiver_type or member_types.get(call.receiver))
        if rtype is not None:
            owner = _owner(rtype, e, imports, ctx)
            if owner is _UNKNOWN:
                return _unique(candidates, call, e, member_types, ctx)  # a type variable: no owner to bind on
            if owner is None:
                return None  # an array: its methods are Object's
            target_type, simple, fqcn = owner
            if target_type is not None:
                matches = _visible_overloads(target_type, candidates, ctx)
                chosen = _choose(matches, call, e, member_types, ctx) if matches else None
                return ("local", chosen, {"receiver_type": target_type.name}) if chosen else None
            # receiver's type is external -> name the call on that type (ADR 0004).
            return _extern_result(simple, call.name, imports, receiver_type=simple, fqcn=fqcn)
        if call.receiver_is_local:
            return _unique(candidates, call, e, member_types, ctx)  # `var x = f()`: the type is hidden
        # Not a typed variable: a static `Type.method(...)` on a project type binds to that type only;
        # one on a type we can name but that isn't the project's is that type's (never a namesake's).
        if _looks_like_type(call.receiver, imports):
            target_type = _resolve_type_name(call.receiver, imports, e, ctx)
            if target_type is not None:
                matches = _visible_overloads(target_type, candidates, ctx)
                chosen = _choose(matches, call, e, member_types, ctx) if matches else None
                return ("local", chosen, {"receiver_type": target_type.name}) if chosen else None
            return _extern_call(call, e, member_types, imports, ctx)
        return _unique(candidates, call, e, member_types, ctx)  # a variable of unknown type

    if call.chained:
        rtype = _chain_type(call.receiver_chain, e, member_types, imports, ctx)
        if rtype is _EXTERNAL:
            return None  # the chain runs on a JDK/external type: never a project method
        if isinstance(rtype, _Entry):
            matches = _visible_overloads(rtype, candidates, ctx)
            chosen = _choose(matches, call, e, member_types, ctx) if matches else None
            return ("local", chosen, {"receiver_type": rtype.name}) if chosen else None
        return _unique(candidates, call, e, member_types, ctx)  # `a().b()`: the receiver's type is hidden

    # bare `b()` / `this.b()`: the calling type, its ancestors, then its enclosing types.
    owner: _Entry | None = e
    while owner is not None:
        matches = _visible_overloads(owner, candidates, ctx)
        if matches:
            chosen = _choose(matches, call, e, member_types, ctx)
            return ("local", chosen, {}) if chosen else None
        owner = ctx.by_type_id.get(owner.parent_type_id) if owner.parent_type_id else None
    return _unique(candidates, call, e, member_types, ctx)  # e.g. a static import


# -- overload selection (name-based pass: pick only when the call fits exactly one) ----------

@dataclass
class _CallContext:
    type_index: dict
    method_index: dict
    varargs_ids: set  # method ids whose last parameter is `T...`
    by_type_id: dict  # type_id -> _Entry
    return_types: dict = field(default_factory=dict)  # method id -> declared return type
    param_types: dict = field(default_factory=dict)  # method id -> parameter types as declared (case kept)
    lower_names: dict | None = None  # lower-case simple type name -> type_index key (built on first use)


_PRIMITIVES = frozenset({"int", "long", "short", "byte", "char", "boolean", "float", "double"})
_BOXES = {"Integer": "int", "Long": "long", "Short": "short", "Byte": "byte", "Character": "char",
          "Boolean": "boolean", "Float": "float", "Double": "double"}
# JLS 5.1.2 widening primitive conversions, by source type.
_WIDENING = {
    "byte": frozenset({"short", "int", "long", "float", "double"}),
    "short": frozenset({"int", "long", "float", "double"}),
    "char": frozenset({"int", "long", "float", "double"}),
    "int": frozenset({"long", "float", "double"}),
    "long": frozenset({"float", "double"}),
    "float": frozenset({"double"}),
}
# The supertypes of String and the boxes (all final): the only reference types that accept them.
_FINAL_JDK_SUPERS = frozenset({"object", "serializable", "comparable", "constable", "constantdesc"})
_ARRAY_SUPERS = frozenset({"object", "cloneable", "serializable"})
_UNKNOWN = "<unknown>"  # a receiver typed by a type variable


def _param_types(method_id: str) -> list[str]:
    """A method id's parameter types, split at top-level commas (`map<k,v>` stays whole)."""
    sig = method_id[method_id.rfind("(", 0, method_id.rfind(")") + 1) + 1: method_id.rfind(")")]
    if not sig:
        return []
    out, depth, cur = [], 0, ""
    for ch in sig:
        depth += ch == "<"
        depth -= ch == ">"
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    out.append(cur.strip())
    return out


def _erase(type_text: str | None) -> str | None:
    """`java.util.List<String>` -> `java.util.List`; `@Nullable Foo` -> `Foo` (annotations and type
    arguments dropped, array dimensions kept)."""
    if not type_text:
        return None
    t = re.sub(r"@[\w.]+(\([^)]*\))?", "", type_text)
    while "<" in t:  # innermost first, so `Map<K, List<V>>.Entry` erases cleanly
        nxt = re.sub(r"<[^<>]*>", "", t)
        if nxt == t:
            break
        t = nxt
    t = t.replace(" ", "").replace("...", "[]")
    return t or None


def _canon(type_text: str | None, type_vars, cased: bool = True) -> str | None:
    """A type in the one form `_fits` compares: primitives as written, a box as `box:<primitive>`,
    a reference type as its lower-case simple name, a type variable as `?`, plus `[]` per array
    dimension. `cased=False` reads a lower-cased method id, where `float` may also be a `Float`
    (read as the primitive -- the graph id can't tell them apart)."""
    t = _erase(type_text)
    if not t:
        return None
    dims = t.count("[]")
    base = t.replace("[]", "").rsplit(".", 1)[-1]
    if not base:
        return None
    if base in type_vars or (len(base) == 1 and base.isalpha() and (base.isupper() or not cased)):
        base = "?"
    elif cased:
        base = "box:" + _BOXES[base] if base in _BOXES else base if base in _PRIMITIVES else base.lower()
    else:
        base = base.lower()
        base = {"integer": "box:int", "character": "box:char"}.get(base, base)
    return base + "[]" * dims


def _type_vars(t: _Entry | None, ctx: _CallContext) -> set[str]:
    """The type variables in scope in `t`'s body: its own and its enclosing types'."""
    out: set[str] = set()
    seen = 0
    while t is not None and seen < 16:
        out.update(t.raw_type.type_parameters)
        t = ctx.by_type_id.get(t.parent_type_id) if t.parent_type_id else None
        seen += 1
    return out | {v.lower() for v in out}


def _project_type(simple: str, e: _Entry, ctx: _CallContext) -> _Entry | None:
    if ctx.lower_names is None:  # canonical names are lower-case; type_index keys keep their case
        ctx.lower_names = {name.lower(): name for name, entries in ctx.type_index.items() if entries}
    name = ctx.lower_names.get(simple)
    return _resolve_target(name, ctx.type_index, e.package, e.module) if name else None


def _looks_like_type(name: str, imports: dict[str, str]) -> bool:
    """A bare receiver that names a type by Java convention (`Math`, `Streams`) or by import --
    not an ALL_CAPS constant (`LOG`), which is a field we can't see."""
    return name in imports or name in _JAVA_LANG or (name[:1].isupper() and not name.isupper())


def _resolve_type_name(name: str, imports: dict[str, str], e: _Entry, ctx: _CallContext) -> _Entry | None:
    """The project type a simple name means in this file: its single-type import decides when there
    is one (an import naming no project type means an external type -> None); else the usual
    module/package bias."""
    fq = imports.get(name)
    if fq is not None:
        pool = [x for x in ctx.type_index.get(name, []) if fq.startswith(x.package + ".") or not x.package]
        return _resolve_target(name, {name: pool}, e.package, e.module) if pool else None
    return _resolve_target(name, ctx.type_index, e.package, e.module)


def _owner(type_text: str, e: _Entry, imports: dict[str, str], ctx: _CallContext):
    """Who owns a method called on a value of declared type `type_text`: `(project _Entry | None,
    simple name, fqcn)`; `_UNKNOWN` for a type variable; None for an array or nothing nameable. Uses
    the erased OUTER type only -- `List<JsonArray>` is a List -- and keeps a written qualification."""
    t = _erase(type_text)
    if not t or "[]" in t:
        return None
    parts = [p for p in t.split(".") if p]
    if not parts:
        return None
    simple = parts[-1]
    if simple in _type_vars(e, ctx):
        return _UNKNOWN
    if parts[0][:1].islower() and len(parts) > 1:  # package-qualified: `java.util.List`, `p.Gson`
        pkg = ".".join(p for p in parts[:-1] if p[:1].islower())
        pool = [x for x in ctx.type_index.get(simple, []) if x.package == pkg]
        entry = _resolve_target(simple, {simple: pool}, e.package, e.module) if pool else None
        return entry, simple, t
    entry = _resolve_type_name(simple, imports, e, ctx)
    fqcn = _fqcn(parts[0], imports) + ("." + ".".join(parts[1:]) if len(parts) > 1 else "")
    return entry, simple, fqcn


def _ancestors(t: _Entry, ctx: _CallContext) -> list[_Entry]:
    """`t` then its project supertypes (superclass chain and interfaces), nearest first."""
    out, queue, seen = [], [t], set()
    while queue and len(out) < 32:
        cur = queue.pop(0)
        if cur.type_id in seen:
            continue
        seen.add(cur.type_id)
        out.append(cur)
        rt = cur.raw_type
        for sup in ([rt.superclass] if rt.superclass else []) + list(rt.interfaces):
            nxt = _resolve_target(sup, ctx.type_index, cur.package, cur.module)
            if nxt is not None:
                queue.append(nxt)
    return out


def _visible_overloads(t: _Entry, candidates, ctx: _CallContext):
    """The candidates callable on `t`: declared on it or inherited from a supertype, an override
    hiding the ancestor method with the same signature (Java selects among inherited overloads too)."""
    out, sigs = [], set()
    for a in _ancestors(t, ctx):
        for c in candidates:
            if c[0] == a.type_id:
                sig = tuple(_canon(p, (), cased=c[1] not in ctx.param_types) for p in _declared_params(c[1], ctx))
                sig = (c[1][c[1].rfind(".method.") + 8: c[1].find("(", c[1].rfind(".method."))], sig)
                if sig not in sigs:
                    sigs.add(sig)
                    out.append(c)
    return out


def _declared_params(method_id: str, ctx: _CallContext) -> list[str]:
    declared = ctx.param_types.get(method_id)
    return list(declared) if declared is not None else _param_types(method_id)


def _fits(arg: str | None, param: str | None, loose: bool, e: _Entry, ctx: _CallContext) -> bool:
    """Can an argument of canonical type `arg` be passed for `param` (`_canon` forms)? `loose` allows
    boxing/unboxing (JLS 15.12.2.3); without it only identity and widening (15.12.2.2). Only a clear
    mismatch says no: an unknown argument, a type variable or a JDK/external parameter fits."""
    if arg is None or param is None or arg == param:
        return True
    if param.startswith("?"):  # a type variable (or an array of one)
        return param == "?" or arg.endswith("[]")
    if arg.endswith("[]"):
        if not param.endswith("[]"):
            return param in _ARRAY_SUPERS  # every array is an Object, Cloneable and Serializable
        ac, pc = arg[:-2], param[:-2]
        if ac in _PRIMITIVES or pc in _PRIMITIVES:
            return ac == pc
        return _fits(ac, pc, False, e, ctx)
    if param.endswith("[]"):
        return False
    if arg in _PRIMITIVES:
        if param in _PRIMITIVES:
            return param in _WIDENING.get(arg, ())
        if not loose:
            return False
        if param.startswith("box:"):
            return param[4:] == arg
        if param == "number":
            return arg not in ("boolean", "char")
        return param in _FINAL_JDK_SUPERS  # boxed, then widened to one of the box's supertypes
    if param in _PRIMITIVES:  # unboxing, then widening
        return loose and arg.startswith("box:") and (param == arg[4:] or param in _WIDENING.get(arg[4:], ()))
    if arg.startswith("box:"):
        return param in _FINAL_JDK_SUPERS or (param == "number" and arg[4:] not in ("boolean", "char"))
    if param.startswith("box:"):
        return False  # the boxes are final: no other reference type is one
    if arg == "object":
        return param == "object"  # the root type: only Object (or a type variable) takes it
    if arg == "string":
        return param in _FINAL_JDK_SUPERS or param == "charsequence"
    if param == "object":
        return True
    target = _project_type(param, e, ctx)
    if target is None:
        return True  # a JDK/external param (Number included): any non-final reference type may be one
    source = _project_type(arg, e, ctx)
    # a project parameter type takes only itself or a project subtype (a library compiled without
    # this project can't implement or extend a project type)
    return source is not None and any(a.type_id == target.type_id for a in _ancestors(source, ctx))


def _arg_types(call: RawCall, member_types: dict[str, str], caller_vars) -> list[str | None]:
    names = call.arg_names or [None] * len(call.arg_types)
    out = [_canon(t or (member_types.get(n) if n else None), caller_vars) for t, n in zip(call.arg_types, names, strict=False)]
    out = [None if a is not None and a.startswith("?") else a for a in out]  # a type variable: unknown
    return out + [None] * max(0, (call.arg_count or 0) - len(out))


def _owner_vars(method_id: str, ctx: _CallContext) -> set[str]:
    owner = ctx.by_type_id.get(method_id[: method_id.rfind(".method.")])
    return _type_vars(owner, ctx) if owner is not None else set()


def _choose(matches, call: RawCall, e: _Entry, member_types: dict[str, str], ctx: _CallContext) -> str | None:
    """The one overload among `matches` this call can be, or None, in javac's three phases
    (JLS 15.12.2): applicable by identity/widening, then with boxing, then as variable arity --
    the first phase with an applicable method decides. Several applicable in that phase: the most
    specific wins, but only when every argument's type is known (an unknown argument could make a
    less specific overload the right one). Anything still ambiguous is left unresolved -- no edge
    beats a wrong one."""
    if call.arg_count is None:
        ids_ = sorted({c[1] for c in matches})
        return ids_[0] if len(ids_) == 1 else None
    args = _arg_types(call, member_types, _type_vars(e, ctx))
    n = call.arg_count
    sigs = {}
    for c in matches:
        mid = c[1]
        if mid in sigs:
            continue
        tvars = _owner_vars(mid, ctx)
        cased = mid in ctx.param_types
        params = [_canon(p, tvars, cased=cased) for p in _declared_params(mid, ctx)]
        varargs = mid in ctx.varargs_ids
        if varargs and params and params[-1] is not None and not params[-1].endswith("[]"):
            params[-1] += "[]"  # a declared `T...` is a `T[]` parameter
        sigs[mid] = (params, varargs)

    def fixed_arity(loose):
        return [mid for mid, (params, _) in sigs.items()
                if len(params) == n and all(_fits(a, p, loose, e, ctx) for a, p in zip(args, params, strict=True))]

    def variable_arity():
        out = []
        for mid, (params, varargs) in sigs.items():
            if not varargs or n < len(params) - 1:
                continue
            comp = params[-1][:-2] if params[-1] else None
            expanded = params[:-1] + [comp] * (n - len(params) + 1)
            if all(_fits(a, p, True, e, ctx) for a, p in zip(args, expanded, strict=True)):
                out.append(mid)
        return out

    def expanded(mid, k):
        params, varargs = sigs[mid]
        if not varargs or len(params) == k:
            return params
        comp = params[-1][:-2] if params[-1] else None
        return params[:-1] + [comp] * max(0, k - len(params) + 1)

    for phase, applicable in ((1, lambda: fixed_arity(False)), (2, lambda: fixed_arity(True)), (3, variable_arity)):
        found = sorted(applicable())
        if not found:
            continue
        if len(found) == 1:
            return found[0]
        if any(a is None for a in args):
            return None
        k = n if phase == 3 else None

        def more_specific(m1, m2, k=k):
            p1 = expanded(m1, k) if k is not None else sigs[m1][0]
            p2 = expanded(m2, k) if k is not None else sigs[m2][0]
            return len(p1) == len(p2) and all(_fits(a, b, False, e, ctx) for a, b in zip(p1, p2, strict=True))

        best = [m for m in found if all(o == m or more_specific(m, o) for o in found)]
        best = [m for m in best if not any(o != m and more_specific(o, m) for o in found)]
        if len(best) == 1:
            return best[0]
        # Specificity between two external types isn't visible here (does Class implement Type?);
        # an overload whose parameters are exactly the arguments' types is still the one javac picks.
        exact = [m for m in found if sigs[m][0] == args and (phase != 3 or not sigs[m][1])]
        return exact[0] if len(exact) == 1 else None
    return None


_EXTERNAL = "<external>"  # a receiver chain known to run on a JDK/external type


def _chain_type(chain, e: _Entry, member_types: dict[str, str], imports: dict[str, str], ctx: _CallContext):
    """The project type (`_Entry`) a receiver chain evaluates to, following each step's declared
    return type (`new GsonBuilder().setX().create()` -> GsonBuilder -> GsonBuilder); `_EXTERNAL` once
    it reaches a type we can name that isn't the project's; None when a step is ambiguous or its type
    can't be seen. An unbound capitalized base (`Arrays.asList(a).get(0)`) is a static call on that type."""
    if not chain:
        return None
    kind, base, steps = chain[0], chain[1], chain[2]
    declared_by = e  # the type whose scope a declared type name is read in
    if kind == "new":
        current = base
    elif kind == "this":
        current = e.name
    elif (len(chain) > 4 and chain[4]) or (len(chain) > 3 and chain[3]):
        current = chain[3]  # a local/parameter: its declared type (None for `var`)
    else:
        current = member_types.get(base) or (base if _looks_like_type(base, imports) else None)
    for name, argc in steps:
        owner = _owner(current, declared_by, imports, ctx) if current else None
        if owner is None or owner is _UNKNOWN:
            return None
        entry = owner[0]
        if entry is None:
            return _EXTERNAL  # a known JDK/external type: the rest of the chain is too
        matches = _visible_overloads(entry, ctx.method_index.get(name, []), ctx)
        step = RawCall(name=name, arg_count=argc, arg_types=[None] * argc)
        chosen = _choose(matches, step, e, member_types, ctx) if matches else None
        current = ctx.return_types.get(chosen) if chosen else None
        if not current:
            return None
        declared_by = ctx.by_type_id.get(chosen[: chosen.rfind(".method.")]) or e
    owner = _owner(current, declared_by, imports, ctx) if current else None
    if owner is None or owner is _UNKNOWN:
        return None
    return owner[0] if owner[0] is not None else _EXTERNAL


def _unique(candidates, call: RawCall, e: _Entry, member_types: dict[str, str], ctx: _CallContext):
    """A call whose receiver type we can't see binds only if exactly one project method fits."""
    chosen = _choose(candidates, call, e, member_types, ctx)
    return ("local", chosen, {}) if chosen else None


def _extern_call(call: RawCall, e: _Entry, member_types: dict[str, str], imports: dict[str, str],
                 ctx: _CallContext):
    """A call with no project method of its name -> a placeholder when we can name the owning type
    (a typed receiver's declared type, or a static `Type.method` receiver), else ``None`` (a bare
    `foo()` / `this.foo()` / a chained receiver: the owner is unknowable, so skip). A receiver that
    resolves to a *project* type is intra-project dangling -> dropped (GUARD, ADR 0004)."""
    recv = call.receiver
    if recv is None or recv == "this":
        return None  # unqualified / inherited call -- can't name the owning type
    rtype = call.receiver_type if call.receiver_is_local else (call.receiver_type or member_types.get(recv))
    if rtype is not None:  # receiver is a typed local/param/field -> its declared type owns the method
        owner = _owner(rtype, e, imports, ctx)
        if owner is None or owner is _UNKNOWN:
            return None
        entry, simple, fqcn = owner
        if entry is not None:
            return None  # project type missing the member -> intra-project dangling, drop
        return _extern_result(simple, call.name, imports, receiver_type=simple, fqcn=fqcn)
    if call.receiver_is_local:
        return None  # a `var` local of unknown type -- can't name the owning type
    # A bare identifier receiver that isn't a field: a static `Type.method` call when it names a
    # type (import-bound, a known java.lang type, or capitalized per Java convention).
    if recv in imports or recv in _JAVA_LANG or recv[:1].isupper():
        if _resolve_type_name(recv, imports, e, ctx) is not None:
            return None  # static call on a PROJECT type missing the member -> intra-project, drop
        return _extern_result(recv, call.name, imports, receiver_type=recv)
    return None  # a local variable of unknown type -- can't name the owning type


def _extern_result(type_simple: str, member: str, imports: dict[str, str], receiver_type: str | None,
                   fqcn: str | None = None):
    """Build the `("extern", _Extern)` result for a call on `type_simple.member` -- resolving the
    type's fqcn from this file's imports (unless the caller already knows it, from a written
    qualification) so the linkage key matches the real definition's."""
    fqcn = fqcn or _fqcn(type_simple, imports)
    qualified = f"{fqcn}#{member}"
    return "extern", _Extern(
        linkage=ids.extern_method_key(qualified),
        name=member,
        qualified=qualified,
        origin=_origin(fqcn),
        receiver_type=receiver_type,
    )


def _emit_calls(e: _Entry, ctx: _CallContext, imports: dict[str, str],
                emitted_externs: set[str]) -> Iterator[GraphNode | GraphEdge]:
    member_types = {f.name: f.type for f in e.raw_type.fields if f.type}
    for m in e.raw_type.methods:
        mid = _method_id(e.type_id, m)
        emitted: set[str] = set()  # dedup CALLS targets from this method (project id or placeholder id)
        for call in m.calls:
            hit = _resolve_call(call, e, member_types, imports, ctx)
            if hit is None:
                continue
            if hit[0] == "local":
                _, target_id, extra = hit
                if target_id in emitted:
                    continue
                emitted.add(target_id)
                yield GraphEdge("CALLS", "Method", {"id": mid}, "Method", {"id": target_id}, {"resolution": "name", **extra})
            else:  # ("extern", _Extern): a placeholder Method reached by an ordinary CALLS edge (ADR 0004)
                ext = hit[1]
                if ext.linkage in emitted:
                    continue
                emitted.add(ext.linkage)
                if ext.linkage not in emitted_externs:
                    emitted_externs.add(ext.linkage)
                    yield _external_method_node(ext)
                props = {"resolution": "external"}
                if ext.receiver_type is not None:
                    props["receiver_type"] = ext.receiver_type
                yield GraphEdge("CALLS", "Method", {"id": mid}, "Method", {"id": ext.linkage}, props)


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


def _fqcn(simple: str, imports: dict[str, str]) -> str:
    """Resolve a simple type name to its fully-qualified name via this file's imports, falling back
    to `java.lang` for the implicit types, else the bare simple name (still a stable linkage key)."""
    if simple in imports:
        return imports[simple]
    if simple in _JAVA_LANG:
        return f"java.lang.{simple}"
    return simple


def _type_fqcn(e: _Entry) -> str:
    """The type's fully-qualified name (matching its node's `qualified_name`), used as the owner
    portion of a real method's cross-repo linkage key."""
    return f"{e.package}.{e.name}" if e.package else e.name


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
