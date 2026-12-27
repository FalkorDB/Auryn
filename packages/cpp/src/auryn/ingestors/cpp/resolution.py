"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file decisions a single file can't -- materializing the namespace tier, wiring each
out-of-line `Class::method` definition back to the class it belongs to (the key C++-specific
challenge), resolving EXTENDS/DEPENDS_ON to project types, and best-effort call resolution.

C++ is the structural union of the C and Java ingestors, so this pass is too: it carries Java's
namespace/type/member machinery (the tier here is `Namespace`, chained by HAS_NAMESPACE/
HAS_SUBNAMESPACE) *and* C's free-function/macro/#include layer. Two C++-specific twists:

  * out-of-line definitions -- `double geo::Shape::area() const {..}` is written at namespace or
    global scope, physically apart from `class Shape`. We split its `qualified_identifier`, match
    the owning type by simple name (preferring the enclosing namespace), and emit its Method
    under that class -- crucially with the *same* method id as the in-class declaration, so the
    declaration and the out-of-line definition merge into one node (as C merges a prototype with
    its definition). A qualified def whose owner isn't a project type degrades to a free function.
  * templates -- a class/method template's arity is folded into the type id (via ids.py), so
    `Box` and `Box<T>` can't collide (mirroring Java's generics handling).

C++ has no interfaces, so there is **no IMPLEMENTS** edge: an abstract/pure-virtual "interface"
class is just a Class, and deriving from it is still EXTENDS.

Name-based only -- this is the fast tree-sitter engine, so every CALLS/DEPENDS_ON edge is stamped
`resolution="name"`. A future libclang deep pass (template instantiation, overload resolution,
ADL, precise header linking) would re-emit the same node ids with a stronger provenance (the
two-phase model). Ambiguous or unresolved references produce no edge rather than a wrong guess --
the same trade-off as the C/Java/C# ingestors."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_refs_value
from auryn.ingestors.cpp import ids
from auryn.ingestors.cpp.raw_model import (
    ANCHOR,
    ANY_ARGS,
    ArgRange,
    RawCall,
    RawFile,
    RawFunction,
    RawMethod,
    RawType,
    RawUsings,
)

_LIST_PARAMETER_RE = re.compile(r"\([^(,<]*\binitializer_list\s*<")  # the first parameter, in a method's id
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Type tokens that are never a project type -- C++ primitives/keywords appearing in type text.
_NON_TYPE_TOKENS = frozenset(
    {"void", "int", "long", "short", "char", "bool", "float", "double", "signed", "unsigned",
     "const", "volatile", "auto", "wchar_t", "char8_t", "char16_t", "char32_t", "size_t",
     "struct", "class", "enum", "union", "typename", "static", "mutable", "constexpr"}
)
# Words that qualify a declared type without naming it (`const Foo &`, `struct stat`, `typename T::x`).
_TYPE_QUALIFIER_RE = re.compile(r"\b(?:const|volatile|struct|class|union|enum|typename|static|mutable|constexpr|"
                                r"inline|register|thread_local)\b")
# Wrappers whose `->` reaches the wrapped object: `p->m()` on a `std::unique_ptr<Foo>` calls Foo::m.
_POINTER_WRAPPERS = frozenset({"unique_ptr", "shared_ptr", "auto_ptr", "optional"})


@dataclass
class _Entry:
    type_id: str
    kind: str  # "Class" | "Struct" | "Union" | "Enum"
    name: str
    namespace: str
    raw_type: RawType
    file_id: str
    parent_type_id: str | None
    scope_id: str
    scope_label: str | None  # "Namespace" | "Project" (top-level only; None if nested)


@dataclass
class _MethodRec:
    """One method after merging an (optional) in-class declaration with an (optional) out-of-line
    definition into a single node (definition wins for body/source/calls)."""

    method_id: str
    name: str
    kind: str
    return_type: str | None
    params: list  # RawParameter
    is_static: bool
    is_virtual: bool
    is_const: bool
    defined: bool
    calls: list  # RawCall
    source: str
    doc: str
    line_start: int
    line_end: int
    type_parameters: list = field(default_factory=list)  # the definition's template params
    usings: RawUsings | None = None  # the definition's `using` context (types its calls name)
    bodies: int = 0  # how many definitions (bodies) were merged into this node; >1 = no single body


@dataclass
class _FuncRec:
    function_id: str
    scope_id: str
    scope_label: str
    namespace: str
    raw: RawFunction
    bodies: int = 0  # how many definitions share this id (set by the dedup); >1 = no single body


@dataclass
class _MethodIndexEntry:
    owner_type_id: str
    method_id: str
    kind: str
    namespace: str


@dataclass
class _TypeStub:
    """A non-emit type seeded from the graph for incremental resolution -- duck-compatible with
    `_Entry` everywhere `_resolve_type` is used (only .type_id/.kind/.name/.namespace are read)."""
    type_id: str
    kind: str
    name: str
    namespace: str


@dataclass
class _FuncStub:
    """A non-emit free function seeded from the graph -- duck-compatible with `_FuncRec` everywhere
    `_pick_function`/call resolution reads it (only .function_id/.namespace)."""
    function_id: str
    namespace: str
    takes: ArgRange | None = None
    """Set for a declaration the linker folded into this definition (`f(bool)` and `f(const bool)` have two ids):
    parsed, it is a candidate of its own, with the arguments it takes."""


@dataclass
class CppGraphIndex:
    """Resolution tables seeded from the GRAPH for the NON-emit files (ADR 0005), so
    `resolve_incremental` resolves an emit file's cross-file EXTENDS/DEPENDS_ON/CALLS/#include against
    the surviving project without re-parsing it. Reconstructed by `cpp.incremental.read_cpp_index`."""
    type_index: dict = field(default_factory=dict)        # simple name -> [_TypeStub]
    method_index: dict = field(default_factory=dict)      # method name -> [_MethodIndexEntry] (incl ctors)
    function_index: dict = field(default_factory=dict)    # function name -> [_FuncStub]
    include_fullpaths: dict = field(default_factory=dict)  # normalized full path -> File id (NO basename keys;
    # basename collapse happens in resolve_incremental over the seed+emit UNION, so a basename shared by a
    # surviving and an emit file is correctly seen as ambiguous -- matching the full path, see _collapse_basenames)
    # ids DEFINED by a surviving (non-emit) file: a forward decl / prototype in the emit set for one of
    # these emits only its DECLARES provenance, never a sparse node that would clobber the real definition.
    defined_type_ids: frozenset = frozenset()
    namespace_ids: frozenset = frozenset()  # namespaces a surviving file declares a type / function in
    defined_function_ids: frozenset = frozenset()
    takes: dict = field(default_factory=dict)  # callable id -> ArgRange, by the surviving files' declarations


def resolve(raw_files: list[RawFile], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    # Stable path order so a symbol DEFINED in several files (multi-program dirs: three `class Benchmark`
    # benchmark mains, several `main`) reduces to an order-INDEPENDENT winner -- identical here and in
    # resolve_incremental's emit subset, the precondition for incremental == full (ADR 0005, as C/Java do).
    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))
    file_ids: dict[str, str] = {}
    namespaces_seen: set[str] = set()
    # Per-entity file provenance (ADR 0005): entity_id -> {file_id -> is_definition}. A file that
    # DEFINES an entity (`True`, class body / method or function body) emits File-DEFINES; one that only
    # DECLARES it (`False`, forward decl / in-class method decl whose body is out-of-line / prototype)
    # emits File-DECLARES. Namespaces have no decl/def split -> a plain set of contributing files.
    type_prov: _Provenance = {}
    method_prov: _Provenance = {}
    func_prov: _Provenance = {}
    ns_prov: dict[str, set[str]] = defaultdict(set)

    def note_ns(ns: str, fid: str) -> None:
        namespaces_seen.add(ns)
        prefix = ""
        for segment in ns.split("::"):
            prefix = f"{prefix}::{segment}" if prefix else segment
            ns_prov[ids.namespace_id(project_id, prefix)].add(fid)

    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        file_ids[rf.path] = fid
        yield GraphNode("File", {"id": fid}, {"name": _basename(rf.path), "path": _norm(rf.path)})
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": fid})
        for t in rf.types:
            if t.namespace:
                note_ns(t.namespace, fid)
        for f in rf.functions:
            if f.namespace:
                note_ns(f.namespace, fid)

    # Flatten every (possibly nested) type into a scoped entry.
    entries: list[_Entry] = []
    for rf in raw_files:
        for rt in rf.types:
            _flatten(rt, file_ids[rf.path], project_id, None, entries)

    type_index: dict[str, list[_Entry]] = defaultdict(list)
    for e in entries:
        type_index[e.name].append(e)
        _note(type_prov, e.type_id, e.kind, e.file_id, e.raw_type.is_definition)
        # In-class method declarations/inline-definitions are provenanced to the type's file.
        for m in e.raw_type.methods:
            mid = ids.method_id(e.type_id, m.name, [p.type for p in m.params])
            _note(method_prov, mid, "Method", e.file_id, m.is_definition, m.takes)

    # Wire out-of-line member definitions back to their owning class (or degrade to free fns).
    known_ns = set(ns_prov)  # namespaces the project's types and functions declare (`owner_function`)
    owner_keys: dict[str, set[str]] = {}
    defs_by_type: dict[str, list[tuple[str, RawMethod]]] = defaultdict(list)
    extra_functions: list[tuple[str, RawFunction]] = []  # (rel_path, converted free function)
    for rf in raw_files:
        for md in rf.member_defs:
            owner = owner_type(md, type_index)
            if owner is not None:
                defs_by_type[owner.type_id].append((file_ids[rf.path], md))
                mid = ids.method_id(owner.type_id, md.name, [p.type for p in md.params])
                _note(method_prov, mid, "Method", file_ids[rf.path], md.is_definition, md.takes)
            else:  # e.g. `int myns::helper()` -- a namespace-qualified free function definition
                fn, key = owner_function(md, type_index, project_id, known_ns)
                owner_keys.setdefault(_make_func_rec(fn, project_id).function_id, set()).add(key)
                extra_functions.append((rf.path, fn))
    yield from _emit_namespaces(namespaces_seen, project_id)

    # Merge in-class declarations with out-of-line definitions -> one _MethodRec per method.
    methods_by_type: dict[str, list[_MethodRec]] = {}
    method_index: dict[str, list[_MethodIndexEntry]] = defaultdict(list)
    method_bodies = _method_bodies(entries, {t: [md for _f, md in defs] for t, defs in defs_by_type.items()})
    for e in entries:
        recs = _merge_methods(e, [md for _f, md in defs_by_type.get(e.type_id, [])])
        methods_by_type[e.type_id] = recs
        for r in recs:
            r.bodies = method_bodies[r.method_id]
            method_index[r.name].append(_MethodIndexEntry(e.type_id, r.method_id, r.kind, e.namespace))

    # Free functions (from files + degraded qualified defs), scoped to a namespace/project.
    func_recs: list[_FuncRec] = []
    function_index: dict[str, list[_FuncRec]] = defaultdict(list)
    for rf in raw_files:
        for fn in rf.functions:
            fr = _make_func_rec(fn, project_id)
            func_recs.append(fr)
            _note(func_prov, fr.function_id, "Function", file_ids[rf.path], fn.is_definition, fn.takes)
    for path, fn in extra_functions:
        fr = _make_func_rec(fn, project_id)
        func_recs.append(fr)
        _note(func_prov, fr.function_id, "Function", file_ids[path], fn.is_definition, fn.takes)
    # Deduplicate free functions sharing an id (a prototype + its definition), definition wins.
    fr_by_id: dict[str, _FuncRec] = {}
    for fr in func_recs:
        prev = fr_by_id.get(fr.function_id)
        bodies = (prev.bodies if prev is not None else 0) + int(fr.raw.is_definition)
        if prev is None or (fr.raw.is_definition and not prev.raw.is_definition):
            fr_by_id[fr.function_id] = fr
        fr_by_id[fr.function_id].bodies = bodies
    func_recs = list(fr_by_id.values())
    for fr in func_recs:
        function_index[fr.raw.name].append(fr)

    type_calls, fn_calls, refs = _resolve_calls_up_front(entries, methods_by_type, func_recs, type_index,
                                                         method_index, function_index,
                                                         _arguments_taken({}, method_prov, func_prov))
    for fid, keys in owner_keys.items():
        refs.setdefault(fid, set()).update(keys)

    # Pass 1: nodes + structural edges (so pass 2's cross-refs always have a landing node).
    for e in entries:
        yield from _emit_type_and_members(e, methods_by_type[e.type_id], refs)
    for fr in func_recs:
        yield from _emit_function(fr, refs)

    # File provenance (ADR 0005): File-DEFINES/DECLARES -> every program-global entity + namespace.
    yield from _emit_provenance(type_prov, method_prov, func_prov, ns_prov)

    # Pass 2: hierarchy, type references, calls (resolved above; placeholder Function nodes for unresolved
    # std/system/other-repo calls are deduped across the whole project, ADR 0004).
    for e, calls in zip(entries, type_calls):
        yield from _emit_hierarchy(e, type_index)
        yield from _emit_type_references(e, methods_by_type[e.type_id], type_index)
        yield from calls
    for fr, calls in zip(func_recs, fn_calls):
        yield from _emit_function_depends_on(fr, type_index)
        yield from calls

    # C-family: macros (file/preprocessor-scoped, mirrors the C ingestor) + resolved #includes.
    yield from _emit_macros(raw_files, project_id)
    yield from _emit_includes(raw_files, file_ids, _build_include_index(raw_files, file_ids))


def callable_locations(raw_files: list[RawFile], project_id: str):
    """Every C++ function/method's SCIP-join location (graph id, DEFINITION file, 1-based def line span,
    name, called names) -- the bridge the deep (scip-clang / SCIP) pass needs. Reuses the fast pass's own
    _flatten / _merge_methods / _make_func_rec / _resolve_type so ids are byte-identical, and keys each
    location to the DEFINITION file: scip-clang reports a callable's occurrences (its def AND the calls in
    its body) in the file where the body lives, which for an out-of-line member (`Class::m` in a .cc,
    declared in a .h) is NOT the declaring file. A parity test asserts these ids subset resolve()'s
    Function/Method node ids. The core.scip_resolve import is deferred here (deep-only) so the fast pass
    never requires it."""
    from auryn.core.scip_resolve import CallableLocation

    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))
    file_ids = {rf.path: ids.file_id(project_id, rf.path) for rf in raw_files}
    path_by_fid = {fid: _norm(p) for p, fid in file_ids.items()}

    entries: list[_Entry] = []
    for rf in raw_files:
        for rt in rf.types:
            _flatten(rt, file_ids[rf.path], project_id, None, entries)
    type_index: dict[str, list[_Entry]] = defaultdict(list)
    for e in entries:
        type_index[e.name].append(e)

    # def file per callable id -- the file whose occurrence is_definition (a body), preferred over a decl.
    def_file: dict[str, str] = {}
    for e in entries:  # in-class declarations / inline definitions
        for m in e.raw_type.methods:
            mid = ids.method_id(e.type_id, m.name, [p.type for p in m.params])
            if m.is_definition or mid not in def_file:
                def_file[mid] = e.file_id

    defs_by_type: dict[str, list[RawMethod]] = defaultdict(list)
    extra_functions: list[tuple[str, RawFunction]] = []
    known_ns = namespace_ids(raw_files, project_id)
    for rf in raw_files:  # out-of-line member definitions
        for md in rf.member_defs:
            owner = owner_type(md, type_index)
            if owner is not None:
                defs_by_type[owner.type_id].append(md)
                mid = ids.method_id(owner.type_id, md.name, [p.type for p in md.params])
                if md.is_definition:  # the out-of-line body wins
                    def_file[mid] = file_ids[rf.path]
            else:
                extra_functions.append((rf.path, owner_function(md, type_index, project_id, known_ns)[0]))

    out = []
    method_bodies = _method_bodies(entries, defs_by_type)
    for e in entries:  # methods: merged decl+def (def-preferred line span), keyed to the def file
        for r in _merge_methods(e, defs_by_type.get(e.type_id, [])):
            fid = def_file.get(r.method_id, e.file_id)
            out.append(CallableLocation(r.method_id, "Method", path_by_fid.get(fid, ""),
                                        r.line_start, r.line_end, r.name,
                                        frozenset(c.name for c in r.calls),
                                        multi_file=method_bodies[r.method_id] > 1))

    # free functions (incl. degraded namespace-qualified defs): dedup by id, definition wins. Keep the
    # chosen record's file WITH it (the same (file, line span, calls) must stay together) -- separate
    # first-def / last-def bookkeeping would pair one body's span with another TU's file.
    # The bodies are counted over EVERY definition, as the fast pass does: two .cc files defining `run()` keep
    # one location here but are no single body, so the deep edges carry no lines either (multi_file).
    chosen: dict[str, tuple] = {}  # function_id -> (_FuncRec, def_file_id)
    fn_bodies: dict[str, int] = defaultdict(int)
    for path, fn in [(rf.path, fn) for rf in raw_files for fn in rf.functions] + extra_functions:
        fr = _make_func_rec(fn, project_id)
        fn_bodies[fr.function_id] += int(fn.is_definition)
        prev = chosen.get(fr.function_id)
        if prev is None or (fr.raw.is_definition and not prev[0].raw.is_definition):
            chosen[fr.function_id] = (fr, file_ids[path])
    for fr, fid in chosen.values():
        out.append(CallableLocation(fr.function_id, "Function", path_by_fid.get(fid, ""),
                                    fr.raw.line_start, fr.raw.line_end, fr.raw.name,
                                    frozenset(c.name for c in fr.raw.calls),
                                    multi_file=fn_bodies[fr.function_id] > 1))
    return out


def resolve_incremental(emit_raws: list[RawFile], project_id: str, index: CppGraphIndex) -> Iterator[GraphNode | GraphEdge]:
    """Emit graph items for ONLY `emit_raws`, resolving cross-file references against `index` (the
    graph-seeded non-emit symbols) merged with the emit files' own. The blast-radius analogue of
    `resolve()` (ADR 0005) -- SAME emitters, scope seeded rather than whole-project. The engine's
    closures guarantee every file co-authoring a shared node an emit file touches is in `emit_raws`:
    for C++'s out-of-line methods that means BOTH the class-body file (.h) AND the definition file (.cc)
    are always present together (forward co-member + reverse member-owner closures), so a method is never
    sparsely re-emitted. A forward-declared type / free-function prototype whose DEFINITION is in a
    surviving file emits its DECLARES provenance only (never a sparse node that would clobber the real
    definition) -- mirrors C."""
    emit_raws = sorted(emit_raws, key=lambda rf: _norm(rf.path))  # same stable order as resolve() (winner determinism)
    file_ids = {rf.path: ids.file_id(project_id, rf.path) for rf in emit_raws}
    type_prov: _Provenance = {}
    method_prov: _Provenance = {}
    func_prov: _Provenance = {}
    ns_prov: dict[str, set[str]] = defaultdict(set)
    namespaces_seen: set[str] = set()

    def note_ns(ns: str, fid: str) -> None:
        namespaces_seen.add(ns)
        prefix = ""
        for segment in ns.split("::"):
            prefix = f"{prefix}::{segment}" if prefix else segment
            ns_prov[ids.namespace_id(project_id, prefix)].add(fid)

    for rf in emit_raws:
        fid = file_ids[rf.path]
        yield GraphNode("File", {"id": fid}, {"name": _basename(rf.path), "path": _norm(rf.path)})
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": fid})
        for t in rf.types:
            if t.namespace:
                note_ns(t.namespace, fid)
        for f in rf.functions:
            if f.namespace:
                note_ns(f.namespace, fid)

    # Flatten the emit set's types, recording provenance.
    entries: list[_Entry] = []
    for rf in emit_raws:
        for rt in rf.types:
            _flatten(rt, file_ids[rf.path], project_id, None, entries)

    # Merged type index: seed stubs (non-emit) + the emit set's own entries. Both expose
    # .type_id/.kind/.name/.namespace, which is all `_resolve_type` reads.
    type_index: dict[str, list] = defaultdict(list)
    for name, stubs in index.type_index.items():
        type_index[name].extend(stubs)
    for e in entries:
        type_index[e.name].append(e)
        _note(type_prov, e.type_id, e.kind, e.file_id, e.raw_type.is_definition)
        for m in e.raw_type.methods:
            mid = ids.method_id(e.type_id, m.name, [p.type for p in m.params])
            _note(method_prov, mid, "Method", e.file_id, m.is_definition, m.takes)

    # Wire out-of-line member defs to their owning type via the MERGED index (so an emit .cc's method
    # def binds to a type whether the class body is in the emit set or seeded).
    known_ns = set(ns_prov) | set(index.namespace_ids)
    owner_keys: dict[str, set[str]] = {}
    defs_by_type: dict[str, list[tuple[str, RawMethod]]] = defaultdict(list)
    extra_functions: list[tuple[str, RawFunction]] = []
    for rf in emit_raws:
        for md in rf.member_defs:
            owner = owner_type(md, type_index)
            if owner is not None:
                defs_by_type[owner.type_id].append((file_ids[rf.path], md))
                mid = ids.method_id(owner.type_id, md.name, [p.type for p in md.params])
                _note(method_prov, mid, "Method", file_ids[rf.path], md.is_definition, md.takes)
            else:
                fn, key = owner_function(md, type_index, project_id, known_ns)
                owner_keys.setdefault(_make_func_rec(fn, project_id).function_id, set()).add(key)
                extra_functions.append((rf.path, fn))
    yield from _emit_namespaces(namespaces_seen, project_id)

    # Merge in-class decls with out-of-line defs per emit type; build the merged method index.
    methods_by_type: dict[str, list[_MethodRec]] = {}
    method_index: dict[str, list[_MethodIndexEntry]] = defaultdict(list)
    for name, es in index.method_index.items():
        method_index[name].extend(es)
    method_bodies = _method_bodies(entries, {t: [md for _f, md in defs] for t, defs in defs_by_type.items()})
    for e in entries:
        recs = _merge_methods(e, [md for _f, md in defs_by_type.get(e.type_id, [])])
        methods_by_type[e.type_id] = recs
        for r in recs:
            r.bodies = method_bodies[r.method_id]
            method_index[r.name].append(_MethodIndexEntry(e.type_id, r.method_id, r.kind, e.namespace))

    # Free functions (emit files + degraded qualified defs); merged function index.
    func_recs: list[_FuncRec] = []
    function_index: dict[str, list] = defaultdict(list)
    for name, stubs in index.function_index.items():
        function_index[name].extend(stubs)
    for rf in emit_raws:
        for fn in rf.functions:
            fr = _make_func_rec(fn, project_id)
            func_recs.append(fr)
            _note(func_prov, fr.function_id, "Function", file_ids[rf.path], fn.is_definition, fn.takes)
    for path, fn in extra_functions:
        fr = _make_func_rec(fn, project_id)
        func_recs.append(fr)
        _note(func_prov, fr.function_id, "Function", file_ids[path], fn.is_definition, fn.takes)
    fr_by_id: dict[str, _FuncRec] = {}
    for fr in func_recs:
        prev = fr_by_id.get(fr.function_id)
        bodies = (prev.bodies if prev is not None else 0) + int(fr.raw.is_definition)
        if prev is None or (fr.raw.is_definition and not prev.raw.is_definition):
            fr_by_id[fr.function_id] = fr
        fr_by_id[fr.function_id].bodies = bodies
    func_recs = list(fr_by_id.values())
    for fr in func_recs:
        function_index[fr.raw.name].append(fr)

    type_calls, fn_calls, refs = _resolve_calls_up_front(entries, methods_by_type, func_recs, type_index,
                                                         method_index, function_index,
                                                         _arguments_taken(index.takes, method_prov, func_prov),
                                                         index.defined_function_ids)
    for fid, keys in owner_keys.items():
        refs.setdefault(fid, set()).update(keys)

    # Pass 1: nodes + structural edges. A forward-decl of a type DEFINED in a surviving file emits no
    # node (DECLARES provenance only, below) -- a sparse re-emit would clobber the real definition.
    for e in entries:
        if not e.raw_type.is_definition and e.type_id in index.defined_type_ids:
            # Forward decl of a type DEFINED in a surviving file: emit no (sparse) node that would clobber
            # the real definition, but still emit this file's DEFINED_IN edge -- a full resolve emits one
            # per type occurrence (incl. forward decls), so omitting it would diverge (PR #18 review).
            yield GraphEdge("DEFINED_IN", e.kind, {"id": e.type_id}, "File", {"id": e.file_id})
            continue
        yield from _emit_type_and_members(e, methods_by_type[e.type_id], refs)
    for fr in func_recs:
        if not fr.raw.is_definition and fr.function_id in index.defined_function_ids:
            continue  # prototype of a function defined elsewhere -> DECLARES provenance only
        yield from _emit_function(fr, refs)

    # Pass 2: hierarchy, type refs, calls -- resolved (above) against the merged indexes.
    for e, calls in zip(entries, type_calls):
        yield from _emit_hierarchy(e, type_index)
        yield from _emit_type_references(e, methods_by_type[e.type_id], type_index)
        yield from calls
    for fr, calls in zip(func_recs, fn_calls):
        yield from _emit_function_depends_on(fr, type_index)
        yield from calls

    yield from _emit_macros(emit_raws, project_id)
    # Includes resolve against the WHOLE project. Union the seed's full-path map with the emit files', THEN
    # collapse basenames over that union -- so a basename shared by a surviving file and an emit file is seen
    # as ambiguous (no bare-basename key), exactly as the full path sees it. Collapsing each half separately
    # would resolve an #include the full recompute leaves dangling (incremental != full).
    union_fullpaths = {**index.include_fullpaths, **_include_fullpaths(emit_raws, file_ids)}
    yield from _emit_includes(emit_raws, file_ids, _collapse_basenames(union_fullpaths))
    yield from _emit_provenance(type_prov, method_prov, func_prov, ns_prov)


# -- namespaces ----------------------------------------------------------------------------

def _emit_namespaces(namespaces: set[str], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    """Materialize every prefix of every declared namespace (as Java does for packages / C# for
    namespaces): the first segment hangs off the Project via HAS_NAMESPACE, deeper segments chain
    via HAS_SUBNAMESPACE. `a::b::c` -> Namespace(a) -> Namespace(a::b) -> Namespace(a::b::c)."""
    emitted: set[str] = set()
    for ns in namespaces:
        prefix = ""
        parent_id, parent_label, parent_rel = project_id, "Project", "HAS_NAMESPACE"
        for segment in ns.split("::"):
            prefix = f"{prefix}::{segment}" if prefix else segment
            nid = ids.namespace_id(project_id, prefix)
            if nid not in emitted:
                emitted.add(nid)
                yield GraphNode("Namespace", {"id": nid}, {"name": segment, "qualified_name": prefix})
                yield GraphEdge(parent_rel, parent_label, {"id": parent_id}, "Namespace", {"id": nid})
            parent_id, parent_label, parent_rel = nid, "Namespace", "HAS_SUBNAMESPACE"


# -- flattening ----------------------------------------------------------------------------

def _flatten(rt: RawType, file_id: str, project_id: str, parent_type_id: str | None, entries: list[_Entry]) -> None:
    if parent_type_id is not None:
        tid = ids.type_id(parent_type_id, rt.kind, rt.name, rt.type_parameters)
        scope_id, scope_label = parent_type_id, None
    elif rt.namespace:
        scope_id = ids.namespace_id(project_id, rt.namespace)
        scope_label = "Namespace"
        tid = ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters)
    else:
        scope_id, scope_label = project_id, "Project"
        tid = ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters)

    entries.append(_Entry(tid, rt.kind, rt.name, rt.namespace, rt, file_id, parent_type_id, scope_id, scope_label))
    for nested in rt.nested_types:
        _flatten(nested, file_id, project_id, tid, entries)


# -- method merging ------------------------------------------------------------------------

def _method_bodies(entries: list[_Entry], out_of_line: dict[str, list[RawMethod]]) -> dict[str, int]:
    """Definitions (bodies) per method id across the WHOLE id, not one type entry: a class repeated in two
    headers is two entries, each merging only its own in-class bodies (plus the shared out-of-line ones), so
    an inline `W::go()` in both would look single-bodied to each. Out-of-line definitions are counted once.
    Over the emit set this is exact on a resync too: the co-definer closures bring every file defining a
    method id in together."""
    bodies: dict[str, int] = defaultdict(int)
    for e in entries:
        for m in e.raw_type.methods:
            bodies[ids.method_id(e.type_id, m.name, [p.type for p in m.params])] += int(m.is_definition)
    for type_id, defs in out_of_line.items():
        for md in defs:
            bodies[ids.method_id(type_id, md.name, [p.type for p in md.params])] += int(md.is_definition)
    return bodies


def _merge_methods(e: _Entry, out_of_line: list[RawMethod]) -> list[_MethodRec]:
    """One _MethodRec per method id: an in-class declaration and its out-of-line definition
    (matched by owner + name + parameter *types*) collapse into a single node, the definition
    supplying the body/source/calls (as C merges a function prototype with its definition)."""
    recs: dict[str, _MethodRec] = {}
    order: list[str] = []

    def upsert(m: RawMethod) -> None:
        mid = ids.method_id(e.type_id, m.name, [p.type for p in m.params])
        cur = recs.get(mid)
        if cur is None:
            recs[mid] = _MethodRec(
                method_id=mid, name=m.name, kind=m.kind, return_type=m.return_type,
                params=list(m.params), is_static=m.is_static, is_virtual=m.is_virtual,
                is_const=m.is_const, defined=m.is_definition, calls=list(m.calls),
                source=m.source, doc=m.doc, line_start=m.line_start, line_end=m.line_end,
                type_parameters=list(m.type_parameters), usings=m.usings, bodies=int(m.is_definition),
            )
            order.append(mid)
            return
        cur.bodies += int(m.is_definition)
        # Merge: the definition wins for body-derived fields; keep declaration flags where richer.
        if m.is_definition and not cur.defined:
            cur.defined = True
            cur.calls = list(m.calls)
            cur.type_parameters, cur.usings = list(m.type_parameters), m.usings
            cur.source = m.source
            cur.line_start, cur.line_end = m.line_start, m.line_end
            cur.params = list(m.params)  # the definition's params carry names
        cur.is_virtual = cur.is_virtual or m.is_virtual
        cur.is_static = cur.is_static or m.is_static
        if cur.return_type is None and m.return_type is not None:
            cur.return_type = m.return_type
        if m.doc and not cur.doc:  # keep the first non-empty doc (decl usually carries the API doc)
            cur.doc = m.doc

    for m in e.raw_type.methods:
        upsert(m)
    for m in out_of_line:
        upsert(m)
    return [recs[mid] for mid in order]


# -- pass 1: nodes + structural edges ------------------------------------------------------

def _type_properties(rt: RawType) -> dict:
    props: dict = {
        "name": rt.name,
        "qualified_name": f"{rt.namespace}::{rt.name}" if rt.namespace else rt.name,
        "type_parameters": list(rt.type_parameters),
        "is_template": bool(rt.type_parameters),
        "source": rt.source,
        "doc": rt.doc,
        "line_start": rt.line_start,
        "line_end": rt.line_end,
    }
    if rt.kind == "Enum":
        props["is_scoped"] = rt.is_scoped  # `enum class` / `enum struct`
        props["members"] = list(rt.enum_members)
    return props


def _emit_type_and_members(e: _Entry, methods: list[_MethodRec], refs: dict) -> Iterator[GraphNode | GraphEdge]:
    yield GraphNode(e.kind, {"id": e.type_id}, _type_properties(e.raw_type))
    if e.parent_type_id is not None:
        yield GraphEdge("HAS_NESTED_TYPE", _parent_kind(e), {"id": e.parent_type_id}, e.kind, {"id": e.type_id})
    else:
        yield GraphEdge("HAS_TYPE", e.scope_label, {"id": e.scope_id}, e.kind, {"id": e.type_id})
    yield GraphEdge("DEFINED_IN", e.kind, {"id": e.type_id}, "File", {"id": e.file_id})

    for r in methods:
        yield from _emit_method(e.type_id, e.kind, r, refs)
    for f in e.raw_type.fields:
        fid = ids.field_id(e.type_id, f.name)
        yield GraphNode("Field", {"id": fid}, {
            "name": f.name, "type": f.type, "is_static": f.is_static,
            "line_start": f.line_start, "line_end": f.line_end,
        })
        yield GraphEdge("HAS_FIELD", e.kind, {"id": e.type_id}, "Field", {"id": fid})
    for member in e.raw_type.enum_members:
        mid = ids.enum_member_id(e.type_id, member)
        yield GraphNode("EnumMember", {"id": mid}, {"name": member})
        yield GraphEdge("HAS_ENUM_MEMBER", "Enum", {"id": e.type_id}, "EnumMember", {"id": mid})


_KIND_BY_SLUG = {"class": "Class", "struct": "Struct", "union": "Union", "enum": "Enum"}


def _parent_kind(e: _Entry) -> str:
    # parent_type_id ends with ".<slug>.<name>[`arity]"; pull the slug.
    tail = e.parent_type_id.rsplit(".", 2)[-2] if e.parent_type_id else "class"
    return _KIND_BY_SLUG.get(tail, "Class")


# -- resolution refs (core.incremental_scoped.RESOLUTION_REFS) ------------------------------------------
# A callable records the lookup keys its call resolution depended on, so an incremental resync can pull the
# caller when what those keys denote changes (incremental._rebinding_caller_files). C++'s keys are the ids of
# the project types its calls were resolved through, plus `constructor_name_key`s.


def receiver_type_keys(refs: dict, callable_id: str) -> set[str]:
    """C++'s resolution keys for one callable: the project type ids its calls were resolved through (a local's,
    parameter's or field's class, a constructed class; not its own) -- with or without a CALLS edge -- plus a
    `constructor_name_key` per `Foo(..)` that fell through to a constructor."""
    return refs.get(callable_id, set())


def _emit_method(type_id: str, type_label: str, r: _MethodRec, refs: dict) -> Iterator[GraphNode | GraphEdge]:
    yield GraphNode("Method", {"id": r.method_id}, {
        "name": r.name,
        "kind": r.kind,
        "is_static": r.is_static,
        "is_virtual": r.is_virtual,
        "is_const": r.is_const,
        "defined": r.defined,
        "return_type": r.return_type,
        "source": r.source,
        "doc": r.doc,
        "line_start": r.line_start,
        "line_end": r.line_end,
        RESOLUTION_REFS: resolution_refs_value(receiver_type_keys(refs, r.method_id)),
    })
    yield GraphEdge("HAS_METHOD", type_label, {"id": type_id}, "Method", {"id": r.method_id})
    for i, p in enumerate(r.params):
        yield from _emit_parameter(r.method_id, "Method", p, i)


def _emit_parameter(parent_id: str, parent_label: str, param, position: int) -> Iterator[GraphNode | GraphEdge]:
    pname = param.name or f"arg{position}"
    pid = ids.parameter_id(parent_id, position, pname)
    yield GraphNode("Parameter", {"id": pid}, {"name": pname, "type": param.type, "position": position})
    yield GraphEdge("HAS_PARAMETER", parent_label, {"id": parent_id}, "Parameter", {"id": pid})


def _make_func_rec(fn: RawFunction, project_id: str) -> _FuncRec:
    if fn.namespace:
        scope_id, scope_label = ids.namespace_id(project_id, fn.namespace), "Namespace"
    else:
        scope_id, scope_label = project_id, "Project"
    fid = ids.function_id(scope_id, fn.name, [p.type for p in fn.params])
    return _FuncRec(function_id=fid, scope_id=scope_id, scope_label=scope_label, namespace=fn.namespace, raw=fn)


def _cpp_qualified(namespace: str | None, name: str) -> str:
    return f"{namespace}::{name}" if namespace else name


def _cpp_origin(qualified: str) -> str:
    head = qualified.split("::", 1)[0]
    if head in ("std", "__gnu_cxx"):
        return "stdlib"
    return "external"


def _external_free_call(call: RawCall, usings: RawUsings | None = None) -> str | None:
    """The qualified free-function name for an unresolved call we can name across repos (ADR 0004),
    or None for a constructor / member call, which can't be a free function. A namespace alias in the
    qualifier is expanded (`fs::exists` -> `std::filesystem::exists`) and a using-declaration applied
    (`using lib::helper; helper()` -> `lib::helper`, `using lib::Client; Client::create()` ->
    `lib::Client::create`), over the WHOLE written qualifier (`a::b::f`, not `b::f`)."""
    if call.is_new or call.receiver_type is not None or (call.receiver is not None and call.receiver != "this"):
        return None
    return _extern_name(_canonical_type(_written_callee(call), usings))


def _written_callee(call: RawCall) -> str:
    """`A::B::f` for a qualified call (its whole written scope), `f` for a bare one."""
    qualifier = call.qualifier or call.scope
    if qualifier == "::":
        return f"::{call.name}"
    return f"{qualifier}::{call.name}" if qualifier else call.name


def _external_function_node(qualified: str) -> GraphNode:
    eid = ids.extern_function_key(qualified)
    return GraphNode("Function", {"id": eid}, {
        "name": qualified.rsplit("::", 1)[-1], "qualified_name": qualified,
        "resolved": False, "origin": _cpp_origin(qualified), "linkage_key": eid,
    })


def _emit_function(fr: _FuncRec, refs: dict) -> Iterator[GraphNode | GraphEdge]:
    fn = fr.raw
    qualified = _cpp_qualified(fn.namespace, fn.name)
    yield GraphNode("Function", {"id": fr.function_id}, {
        "name": fn.name,
        "qualified_name": qualified,
        "linkage_key": ids.extern_function_key(qualified),  # cross-repo key (ADR 0004)
        "return_type": fn.return_type,
        "signature": fn.signature,
        "defined": fn.is_definition,
        "source": fn.source,
        "doc": fn.doc,
        "line_start": fn.line_start,
        "line_end": fn.line_end,
        RESOLUTION_REFS: resolution_refs_value(receiver_type_keys(refs, fr.function_id)),
    })
    yield GraphEdge("HAS_FUNCTION", fr.scope_label, {"id": fr.scope_id}, "Function", {"id": fr.function_id})
    for i, p in enumerate(fn.params):
        yield from _emit_parameter(fr.function_id, "Function", p, i)


# -- pass 2: hierarchy, type references, calls ---------------------------------------------

def _resolve_type(name: str, from_namespace: str, type_index: dict[str, list[_Entry]]) -> _Entry | None:
    matches = type_index.get(name)
    if not matches:
        return None
    same = [m for m in matches if m.namespace == from_namespace]
    pool = same or matches
    return sorted(pool, key=lambda m: m.type_id)[0]  # deterministic on ambiguity


def _emit_hierarchy(e: _Entry, type_index: dict[str, list[_Entry]]) -> Iterator[GraphEdge]:
    # C++ has no interfaces -> EXTENDS only, one edge per base (multiple inheritance), carrying
    # the access specifier. A pure-virtual "interface" base is just another Class -> still EXTENDS.
    emitted: set[str] = set()
    for base in e.raw_type.bases:
        target = _resolve_type(base.name, e.namespace, type_index)
        if target is None or target.type_id == e.type_id or target.type_id in emitted:
            continue
        emitted.add(target.type_id)
        yield GraphEdge("EXTENDS", e.kind, {"id": e.type_id}, target.kind, {"id": target.type_id},
                        {"access": base.access})


def _referenced_names(type_text: str | None) -> list[str]:
    if not type_text:
        return []
    return [n for n in _IDENTIFIER_RE.findall(type_text) if n not in _NON_TYPE_TOKENS]


def _depends_on(from_label: str, from_id: str, names: set[str], from_namespace: str,
                self_type_id: str | None, type_index) -> Iterator[GraphEdge]:
    emitted: set[str] = set()
    for name in names:
        target = _resolve_type(name, from_namespace, type_index)
        if target is None or target.type_id == self_type_id or target.type_id in emitted:
            continue
        emitted.add(target.type_id)
        yield GraphEdge("DEPENDS_ON", from_label, {"id": from_id}, target.kind, {"id": target.type_id})


def _emit_type_references(e: _Entry, methods: list[_MethodRec], type_index) -> Iterator[GraphEdge]:
    for r in methods:
        names = set(_referenced_names(r.return_type))
        for p in r.params:
            names.update(_referenced_names(p.type))
        yield from _depends_on("Method", r.method_id, names, e.namespace, e.type_id, type_index)
    for f in e.raw_type.fields:
        fid = ids.field_id(e.type_id, f.name)
        yield from _depends_on("Field", fid, set(_referenced_names(f.type)), e.namespace, e.type_id, type_index)


def _emit_function_depends_on(fr: _FuncRec, type_index) -> Iterator[GraphEdge]:
    fn = fr.raw
    names = set(_referenced_names(fn.return_type))
    for p in fn.params:
        names.update(_referenced_names(p.type))
    yield from _depends_on("Function", fr.function_id, names, fr.namespace, None, type_index)


def _taking(candidates: list, call: RawCall, ctx: _CallCtx) -> list:
    """The candidates that take as many arguments as `call` passes; all when that isn't known. When none does, the
    definitions with MORE parameters whose header Auryn didn't read: it may give the rest a default."""
    if call.args is None:
        return candidates
    fits, defaulted = [], []
    for c in candidates:
        fewest, most = (ctx.takes[c.method_id] if isinstance(c, _MethodIndexEntry)
                        else getattr(c, "takes", None) or ctx.takes[c.function_id])
        if most is not None and call.args > most:
            continue
        needed = fewest if fewest is not None else most or 0
        if call.args >= needed:
            fits.append(c)
        elif fewest is None:
            defaulted.append(c)
    return fits or defaulted


def _pick_method(candidates: list[_MethodIndexEntry]) -> str:
    return sorted(candidates, key=lambda c: c.method_id)[0].method_id


def _pick_function(candidates: list[_FuncRec], from_namespace: str) -> str:
    same = [c for c in candidates if c.namespace == from_namespace]
    pool = same or candidates
    return sorted(pool, key=lambda c: c.function_id)[0].function_id


def _split_type(text: str) -> tuple[list[str], list[str], int]:
    """`ns::Box<A, B<C>> *` -> (["ns", "Box"], ["A", "B<C>"], 1): the `::` segments outside template
    brackets, the top-level template arguments of the LAST segment, and the pointer depth. A globally
    qualified `::Foo` starts with an empty segment."""
    segs: list[str] = []
    args: list[str] = []
    cur, arg, depth, ptr = "", "", 0, 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "<":
            depth += 1
            if depth == 1:
                args, arg = [], ""
                i += 1
                continue
        elif ch == ">":
            depth -= 1
            if depth == 0:
                args.append(arg.strip())
                i += 1
                continue
            if depth < 0:
                return [], [], 0  # unbalanced: not a type we can read
        if depth >= 1:
            if ch == "," and depth == 1:
                args.append(arg.strip())
                arg = ""
            else:
                arg += ch
        elif text.startswith("::", i):
            segs.append(cur.strip())
            cur, args = "", []
            i += 2
            continue
        elif ch == "*":
            ptr += 1
        else:
            cur += ch
        i += 1
    segs.append(cur.strip())
    return segs, args, ptr  # `::Foo` keeps its leading "" segment: the global namespace


def _static_type(type_text: str | None, arrow: bool, generics) -> str | None:
    """The class a member call dispatches on, from its receiver's declared type: `ns::Foo` (template
    arguments dropped) for `ns::Foo`/`const ns::Foo &`/`ns::Foo<int>`, and through `->` for `Foo *`,
    `std::unique_ptr<Foo>`/`shared_ptr`/`optional`. None when the declaration doesn't name a class: a
    primitive, `auto`, a template parameter, decltype, or a `->` on something that isn't a pointer.
    A globally qualified `::ns::Foo` keeps its leading `::` (see `_project_type`)."""
    if not type_text:
        return None
    text = _TYPE_QUALIFIER_RE.sub(" ", type_text).replace("&", " ")
    segs, args, ptr = _split_type(text)
    root = "::" if len(segs) > 1 and segs[0] == "" else ""
    if root:
        segs = segs[1:]
    if not segs:
        return None
    if arrow:
        if ptr == 1:
            ptr = 0
        elif ptr == 0 and segs[-1] in _POINTER_WRAPPERS and segs[:-1] in ([], ["std"]) and args:
            return _static_type(args[0], False, generics)
        else:
            return None
    if ptr:
        return None
    if any(not _IDENTIFIER_RE.fullmatch(sg) for sg in segs):
        return None
    if (not root and segs[0] in generics) or segs[-1] in _NON_TYPE_TOKENS or segs[-1] in ("decltype", "auto"):
        return None
    return root + "::".join(segs)


def _canonical_type(written: str, usings: RawUsings | None, generics: frozenset = frozenset()) -> str:
    """A written type name made as certain as the source allows: a namespace alias in its head is
    expanded (`fs::path` -> `std::filesystem::path`) and an unqualified name brought in by a using-
    declaration is qualified (`using lib::Widget;` -> `lib::Widget`, `Widget::Handle` ->
    `lib::Widget::Handle`), the latest one in scope winning. A
    `using namespace` directive is NOT applied: it can't say which namespace a name came from, and the
    name keys a shared node. A template parameter (`generics`) shadows any import of the same name, and a
    globally qualified `::Foo` is already exact."""
    if usings is None:
        return written
    segs = written.split("::")
    if segs[0] in generics or segs[0] == "":
        return written
    for alias, target in reversed(usings.aliases):
        if segs[0] == alias and len(segs) > 1:
            return "::".join([target, *segs[1:]])
    for decl in reversed(usings.declarations):  # `Widget` / `Widget::Handle` after `using lib::Widget;`
        if decl.rsplit("::", 1)[-1] == segs[0]:
            return "::".join([decl, *segs[1:]])
    return written


def _canonical_type_text(type_text: str | None, usings: RawUsings | None,
                         generics: frozenset = frozenset()) -> str | None:
    """`_canonical_type` applied to the class name inside a declared type text (`const fs::path &`)."""
    if not type_text or usings is None or not (usings.aliases or usings.declarations):
        return type_text
    return re.sub(r"(?<![\w:])[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*",
                  lambda m: _canonical_type(m.group(0), usings, generics), type_text)


def _lookup_heads(qualified: str, scope_path: list[str]) -> tuple[list[list[str]], list[str]]:
    """(the scope paths a written `a::b::Foo` is looked up under, innermost first; its segments). Relative: the
    caller's enclosing scopes, then global. Rooted `::a::Foo`: global only. Anchored (a namespace-scope `using`
    / alias target, raw_model.ANCHOR): the scopes of the namespace it was declared in."""
    segs = qualified.split("::")
    if ANCHOR in segs:
        i = segs.index(ANCHOR)
        anchor = [p.lower() for p in segs[:i] if p]
        return [anchor[:k] for k in range(len(anchor), -1, -1)], segs[i + 1:]
    if len(segs) > 1 and segs[0] == "":
        return [[]], segs[1:]
    return [scope_path[:k] for k in range(len(scope_path), -1, -1)], segs


def _extern_name(qualified: str) -> str:
    """The written name an `extern://` key carries: no root `::`, no declaration anchor."""
    segs = qualified.split("::")
    if ANCHOR in segs:
        segs = segs[segs.index(ANCHOR) + 1:]
    return "::".join(segs).lstrip(":")


def _project_type(qualified: str, from_namespace: str, type_index, scope_path: list[str] | None = None,
                  deps: dict | None = None):
    """The project type a (possibly qualified) type name denotes, looked up the way C++ does it: relative to the
    caller's enclosing scopes, innermost first, then globally (`_lookup_heads`) -- so `std::string` never lands
    on a project `string`, a global caller's `std::string` never on `vendor::std::string`, and a `Client` in
    `app::ui` names `app::Client` before any `aaa::Client`. `scope_path` is the caller's lowercased namespace +
    enclosing-class path (default: its namespace). An unqualified name found in no enclosing scope (one a `using
    namespace` brings in) binds the project's only type of that name; when several share it, none -- and the
    caller depends on each (`deps`), so one leaving revisits it. (incremental._type_placeholder_keys
    enumerates every trailing spelling, a superset of these.)"""
    if scope_path is None:
        scope_path = [p.lower() for p in from_namespace.split("::") if p]
    heads, segs = _lookup_heads(qualified, scope_path)
    cands = type_index.get(segs[-1])
    if not cands:
        return None
    q = [s.lower() for s in segs[:-1]]
    for head in heads:
        hits = [c for c in cands if _type_path(c) == head + q]
        if hits:
            return sorted(hits, key=lambda m: m.type_id)[0]
    if q or qualified.startswith("::"):  # qualified, rooted or anchored: the path must match
        return None
    if len(cands) == 1:
        return cands[0]
    for c in cands:
        _depend(deps, c)
    return None


def _type_path(t) -> list[str]:
    """The lowercased namespace + enclosing-class path a type sits under (`app::Outer` for a nested
    `app::Outer::Foo`). The enclosing classes are read off the type id (`...app.class.outer.class.foo`),
    which a graph-seeded stub carries as well as a parsed entry."""
    chain: list[str] = []
    parent = t.type_id.rsplit(".", 2)[0]
    while True:
        head, _, rest = parent.rpartition(".")
        head2, _, slug = head.rpartition(".")
        if not head2 or slug not in _KIND_BY_SLUG:
            break
        chain.insert(0, rest.split("`", 1)[0])
        parent = head2
    return [p.lower() for p in t.namespace.split("::") if p] + chain


@dataclass
class _CallCtx:
    """What a callable's calls resolve against besides the project indexes."""
    namespace: str
    current_type_id: str | None
    field_types: dict  # field name -> declared type text (the enclosing class's fields)
    generics: frozenset  # template parameters in scope (never a class to call into)
    usings: RawUsings | None  # the callable's own lookup context (a body `using` rides on its calls)
    takes: dict  # callable id -> the arguments it takes (`_arguments_taken`), for every project callable
    field_usings: RawUsings | None = None  # the context the class body -- so its fields' types -- was written in
    field_generics: frozenset = frozenset()  # the CLASS's template parameters (a field's type isn't the method's)
    scope_path: list | None = None  # lowercased namespace + enclosing-class path a qualified name is relative to


def _resolve_call(call: RawCall, ctx: _CallCtx, type_index, method_index: dict[str, list[_MethodIndexEntry]],
                  function_index: dict[str, list[_FuncRec]], deps: dict | None = None):
    """("Method"|"Function", target_id, extra_props) for a project callee, ("extern", qualified, extra_props)
    for a nameable callee outside the project (ADR 0004), _NO_TARGET for a call that must bind nothing (a
    project class's implicit constructor, a dependent `T::m()`, a member the class doesn't declare), or None
    (unresolved: a free call may still name an `extern://` placeholder).
    A constructor call -> the type's constructor; a `Q::x()` qualified call -> what `Q` names from the caller's
    scopes (`_resolve_qualified`); a member call -> a method of its receiver's static type (a local's /
    parameter's declared type, else the class's field), or nothing when that type is unknown; a `this->m()` ->
    the class's own method or nothing; a bare call -> the same type's method (implicit this), else a free
    function, else the constructor of a project class `Foo(..)`. Every project type a call is resolved THROUGH
    -- whether or not it has the member -- lands in `deps` (type id -> kind), and so does each name whose
    arrival would rebind it (`constructor_name_key`, `type_name_key`): the caller depends on them, so a resync
    revisits it when they change."""
    usings = call.usings or ctx.usings
    if call.is_new:
        static = _static_type(_canonical_type_text(call.receiver_type or call.name, usings, ctx.generics),
                              False, ctx.generics)
        if static is None:
            return None
        for arg in call.ambiguous_args:  # `Widget make(Arg);` declares a function when Arg is a type
            name = arg.rsplit("::", 1)[-1]
            _depend_type_name(deps, name)
            if "::" not in arg and type_index.get(name):
                for c in type_index[name]:
                    _depend(deps, c)
                return _NO_TARGET
            if "::" in arg and _project_type(_canonical_type(arg, usings, ctx.generics), ctx.namespace, type_index,
                                             ctx.scope_path, deps) is not None:
                return _NO_TARGET
        target = _project_type(static, ctx.namespace, type_index, ctx.scope_path, deps)
        if target is not None:
            return _constructor(target, call, ctx, method_index, deps)
        if _ambiguous(static, type_index):
            return _NO_TARGET
        bare = _extern_name(static)
        return "extern", f"{bare}::{bare.rsplit('::', 1)[-1]}", {}

    if call.scope or call.qualifier:
        # canonicalized WITH the name: an alias head needs a segment after it (`al::Gizmo` -> `::ext2::Gizmo`)
        qualifier = _canonical_type(_written_callee(call), usings, ctx.generics).rsplit("::", 1)[0]
        if qualifier.split("::")[0] in ctx.generics:
            return _NO_TARGET  # a dependent `T::m()`: no class to bind, and no free function either
        return _resolve_qualified(qualifier, call, ctx, type_index, method_index, function_index, deps)

    if call.receiver_type is not None or (call.receiver is not None and call.receiver != "this"):
        if call.receiver_type is not None:
            rtype = _canonical_type_text(call.receiver_type, usings, ctx.generics)
            generics = ctx.generics
        else:  # a field: its type was written in the class body (its usings, its template scope), not the method
            generics = ctx.field_generics
            rtype = _canonical_type_text(ctx.field_types.get(call.receiver), ctx.field_usings, generics)
        static = _static_type(rtype, call.arrow, generics)
        if static is None:
            return None  # an `auto x = obj.get()` local, `a.b.m()`, an untracked name: no guess
        target = _project_type(static, ctx.namespace, type_index, ctx.scope_path, deps)
        if target is None:
            if call.type_guess or _ambiguous(static, type_index):
                return None  # `auto x = Foo(..)` where Foo isn't a project type (maybe a function); or which one?
            ext = _extern_name(static)
            return "extern", f"{ext}::{call.name}", {"receiver_type": ext.rsplit("::", 1)[-1]}
        _depend(deps, target)
        if call.type_guess and not _initializer_constructs(call, target, ctx, type_index, method_index,
                                                          function_index, deps):
            return None  # `auto x = Widget(1)` calls a function named Widget: x's type is unknown
        matches = _taking([c for c in method_index.get(call.name, []) if c.owner_type_id == target.type_id], call, ctx)
        if matches:
            return "Method", _pick_method(matches), {"receiver_type": target.name}
        return None  # a project type without this member (inherited, or dangling): no edge, as Java

    # bare or `this` call: prefer the same type's method (implicit this), then a free function.
    if call.receiver is None and call.name in ctx.generics:
        return _NO_TARGET  # `T()` of a template parameter: a dependent construction, no class to bind
    if ctx.current_type_id is not None:
        same = [c for c in method_index.get(call.name, []) if c.owner_type_id == ctx.current_type_id]
        if same:  # it hides any function of that name, even when none of its overloads fits
            fits = _taking(same, call, ctx)
            return ("Method", _pick_method(fits), {}) if fits else _NO_TARGET
    if call.receiver == "this":
        return _NO_TARGET  # `this->m()` the class doesn't declare (inherited): never a free function
    fns = function_index.get(call.name, [])
    fits = _taking(fns, call, ctx)
    if fits:
        return "Function", _pick_function(fits, ctx.namespace), {}
    target = _project_type(_canonical_type(call.name, usings, ctx.generics), ctx.namespace, type_index,
                           ctx.scope_path, deps)
    if target is not None:  # `Foo(..)`: a temporary of a project class
        _depend_name(deps, call.name)
        return _constructor(target, call, ctx, method_index, deps)
    if _ambiguous(_canonical_type(call.name, usings, ctx.generics), type_index):
        _depend_name(deps, call.name)
        return _NO_TARGET
    return _misfit(call.name, deps) if fns else None


def _ambiguous(name: str, type_index) -> bool:
    """An unqualified type name `_project_type` declined because several project types share it, none in the
    caller's scopes: it names one of them -- which, the source doesn't say -- so no edge and no placeholder."""
    return "::" not in name and bool(type_index.get(name))


def _misfit(name: str, deps: dict | None):
    """A call to a project function `name`, none of whose overloads takes its arguments: no edge, and no
    `extern://` placeholder either -- its key is the function's own, so the linker would link the two. A class
    `name` entering the project would take the call over (its constructor), so the call depends on that too."""
    if deps is not None:
        deps.setdefault(misfit_name_key(name), "")
    _depend_type_name(deps, name)
    return _NO_TARGET


def _resolve_qualified(qualifier: str, call: RawCall, ctx: _CallCtx, type_index, method_index, function_index,
                       deps: dict | None):
    """A `Q::name(..)` call: `Q` looked up from the caller's scopes innermost first (`_lookup_heads`); the first
    scope holding a class `Q` or a namespace `Q` decides. A class -> its method `name`, else its nested type's
    constructor (`Q::Inner(..)`), else nothing (a member it doesn't declare: inherited, or not yet written). A
    namespace -> its free function `name`, else the constructor of its class `name` (`ns::Foo(..)`). Never a
    same-named function or class elsewhere: found nowhere, the call names its `extern://` placeholder. A class
    `Q` entering the project at a nearer scope takes the call over (`type_name_key`)."""
    name = call.name
    scope_path = ctx.scope_path
    if scope_path is None:
        scope_path = [p.lower() for p in ctx.namespace.split("::") if p]
    if qualifier.strip(":"):
        heads, segs = _lookup_heads(qualifier, scope_path)
    else:  # `::f()`: the global namespace only
        heads, segs = [[]], []
    q = [p.lower() for p in segs]
    classes = type_index.get(segs[-1], []) if segs else []
    named_types = type_index.get(name, [])
    fns = function_index.get(name, [])
    if segs:
        _depend_type_name(deps, segs[-1])
    for head in heads:
        cls = [c for c in classes if _type_path(c) == head + q[:-1]]
        if cls:
            target = sorted(cls, key=lambda m: m.type_id)[0]
            _depend(deps, target)
            matches = _taking([c for c in method_index.get(name, []) if c.owner_type_id == target.type_id], call, ctx)
            if matches:
                return "Method", _pick_method(matches), {"receiver_type": target.name}
            nested = [t for t in named_types if _type_path(t) == head + q]
            if nested:
                return _constructor(sorted(nested, key=lambda m: m.type_id)[0], call, ctx, method_index, deps)
            return _NO_TARGET
        hit = [f for f in fns if [p.lower() for p in f.namespace.split("::") if p] == head + q]
        fits = _taking(hit, call, ctx)
        if fits:
            return "Function", sorted(fits, key=lambda f: f.function_id)[0].function_id, {}
        ctor = [t for t in named_types if _type_path(t) == head + q]
        if ctor:
            _depend_name(deps, name)
            return _constructor(sorted(ctor, key=lambda m: m.type_id)[0], call, ctx, method_index, deps)
        if hit:
            return _misfit(name, deps)
    return None


def _initializer_constructs(call: RawCall, target, ctx: _CallCtx, type_index, method_index, function_index,
                            deps: dict | None) -> bool:
    """Whether `auto x = Widget(..)` (the guess `call.receiver_type`, as written) really constructs `target`:
    resolve the initializer call itself, exactly as the call is resolved (a function of that name wins over
    the class), and accept only `target`'s constructor."""
    segs = (call.receiver_type or "").split("::")
    scope = next((p for p in reversed(segs[:-1]) if p), None)
    init_call = RawCall(name=segs[-1], scope=scope, qualifier="::".join(segs[:-1]) if scope else None,
                        usings=call.usings)
    init = _resolve_call(init_call, ctx, type_index, method_index, function_index, deps)
    if init == _NO_TARGET:
        return True  # an implicit constructor
    return init is not None and init[0] == "Method" and any(
        c.method_id == init[1] and c.owner_type_id == target.type_id and c.kind == "CONSTRUCTOR"
        for c in method_index.get(target.name, []))


def constructor_name_key(name: str) -> str:
    """The resolution key of a `Foo(..)` call (or an `auto x = Foo(..)` typed by it) that bound a constructor only
    because no function is named `Foo`: a function of that name added anywhere takes it over
    (incremental._rebinding_caller_files)."""
    return f"ctor-call:{name}"


def type_name_key(name: str) -> str:
    """The resolution key of a call whose binding a class named `name` would change by entering the project: a
    `Q::f()` bound to namespace `Q`'s function, or the vexing parse `Widget w(Q);` read as a construction."""
    return f"type-name:{name}"


def misfit_name_key(name: str) -> str:
    """The resolution key of a call to a project function `name` that no overload takes: it binds one once an
    overload is added or takes other arguments, and names a placeholder once the last one is gone."""
    return f"misfit-call:{name}"


def _depend_name(deps: dict | None, name: str) -> None:
    if deps is not None:
        deps.setdefault(constructor_name_key(name), "")


def _depend_type_name(deps: dict | None, name: str) -> None:
    if deps is not None:
        deps.setdefault(type_name_key(name), "")


def _depend(deps: dict | None, target) -> None:
    if deps is not None:
        deps.setdefault(target.type_id, target.kind)


# A call resolved to something with no node to point at (a project class's implicit constructor): no edge,
# and -- unlike None -- no `extern://` placeholder either.
_NO_TARGET = ("none", "", {})


def _constructor(target, call: RawCall, ctx: _CallCtx, method_index, deps: dict | None):
    """The CALLS hit for constructing project type `target`: its constructor that takes the arguments (a braced
    list may be one argument, an `std::initializer_list`), or _NO_TARGET for an implicit one (a copy)."""
    _depend(deps, target)
    ctors = [c for c in method_index.get(target.name, [])
             if c.owner_type_id == target.type_id and c.kind == "CONSTRUCTOR"]
    fits = _taking(ctors, call, ctx)
    if call.is_braced and (call.args or not fits):  # (`Foo{}` is the default constructor, if there is one)
        fits = fits + _taking([c for c in ctors if _LIST_PARAMETER_RE.search(c.method_id)], replace(call, args=1), ctx)
    return ("Method", _pick_method(fits), {}) if fits else _NO_TARGET


def _type_generics(e, by_id: dict) -> frozenset:
    """Template parameters of a type and every type it is nested in."""
    out: set[str] = set()
    cur = e
    while cur is not None:
        out.update(cur.raw_type.type_parameters)
        cur = by_id.get(cur.parent_type_id) if cur.parent_type_id else None
    return frozenset(out)


def _emit_calls_for_type(e: _Entry, methods: list[_MethodRec], type_index, method_index, function_index, takes: dict,
                         externs: set[str], type_generics: frozenset, refs: dict) -> Iterator[GraphNode | GraphEdge]:
    field_types = {f.name: f.type for f in e.raw_type.fields if f.type}
    for r in methods:
        ctx = _CallCtx(e.namespace, e.type_id, field_types, type_generics | frozenset(r.type_parameters), r.usings,
                       takes, e.raw_type.usings, type_generics, _type_path(e) + [e.name.lower()])
        yield from _emit_calls("Method", r.method_id, r.calls, ctx, type_index, method_index, function_index, externs,
                               refs, r.bodies == 1)


def _emit_function_calls(fr: _FuncRec, type_index, method_index, function_index, takes: dict,
                         externs: set[str], refs: dict,
                         defined_elsewhere: frozenset = frozenset()) -> Iterator[GraphNode | GraphEdge]:
    ctx = _CallCtx(fr.namespace, None, {}, frozenset(fr.raw.type_parameters), fr.raw.usings, takes)
    yield from _emit_calls("Function", fr.function_id, fr.raw.calls, ctx, type_index, method_index,
                           function_index, externs, refs,
                           fr.bodies == 1 and fr.function_id not in defined_elsewhere)


# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them).
_MAX_CALL_LINES = 20


def _emit_calls(from_label: str, from_id: str, calls, ctx: _CallCtx, type_index, method_index, function_index,
                externs: set[str], refs: dict, single_body: bool = True) -> Iterator[GraphNode | GraphEdge]:
    """The callable's CALLS edges (+ `extern://` placeholders), one per (caller, target). Every project type a
    call was resolved through (a local's / field's class, a constructed class; not the callable's own) goes into
    `refs[from_id]`: the caller's binding depends on that class's members, so a resync must revisit the caller
    when the class gains, loses or leaves them. It lands on the callable as its hidden resolution refs
    (core RESOLUTION_REFS; see incremental._rebinding_caller_files) -- bookkeeping, not an edge.

    An edge's `lines` is the union of every call site that reached its target, but only when the caller has
    exactly one body (`single_body`): a line means nothing without its file, so a caller authored by several
    bodies carries none (full == incremental, #950)."""
    emitted: set[str] = set()
    deps: dict[str, str] = {}
    edge_lines: dict[str, set[int]] = defaultdict(set)
    out: list[GraphNode | GraphEdge] = []
    for call in calls:
        hit = _resolve_call(call, ctx, type_index, method_index, function_index, deps)
        if hit is None:
            qualified = _external_free_call(call, call.usings or ctx.usings)
            if qualified is not None:
                edge_lines[ids.extern_function_key(qualified)].update(call.lines)
                out.extend(_emit_external_call(from_label, from_id, qualified, {}, emitted, externs))
            continue
        target_label, target, extra = hit
        if target_label == "none":
            continue
        if target_label == "extern":
            edge_lines[ids.extern_function_key(target)].update(call.lines)
            out.extend(_emit_external_call(from_label, from_id, target, extra, emitted, externs))
            continue
        edge_lines[target].update(call.lines)
        if target in emitted:
            continue
        emitted.add(target)
        out.append(GraphEdge("CALLS", from_label, {"id": from_id}, target_label, {"id": target},
                             {"resolution": "name", **extra}))
    refs.setdefault(from_id, set()).update(t for t in deps if t != ctx.current_type_id)
    for item in out:
        if isinstance(item, GraphEdge) and item.to_key["id"] in edge_lines:
            lines = edge_lines[item.to_key["id"]]
            if not single_body:
                # Explicit None, not an omitted key: the writer merges with `SET r += props`, which never
                # removes an absent key, so a caller going from one body to two would keep stale lines.
                item.properties["lines"] = None
            elif lines:
                item.properties["lines"] = sorted(lines)[:_MAX_CALL_LINES]
    yield from out


def _resolve_calls_up_front(entries, methods_by_type, func_recs, type_index, method_index, function_index, takes: dict,
                             defined_elsewhere: frozenset = frozenset()):
    """Resolve every callable's calls BEFORE its node is emitted, so the node can carry its resolution refs (the types
    its calls were resolved through). Returns (per-entry CALLS items, per-function CALLS items, refs); the
    items are yielded at their usual pass-2 position, in the same order, so placeholder dedup is unchanged.
    `takes`: callable id -> the arguments it takes (`_arguments_taken`).
    `defined_elsewhere` (incremental): function ids a surviving file defines -- a second body, so no call lines."""
    externs: set[str] = set()
    refs: dict[str, set[str]] = {}
    entries_by_id = {e.type_id: e for e in entries}  # a nested type's parents are in its own file
    type_calls = [list(_emit_calls_for_type(e, methods_by_type[e.type_id], type_index, method_index, function_index,
                                            takes, externs, _type_generics(e, entries_by_id), refs)) for e in entries]
    fn_calls = [list(_emit_function_calls(fr, type_index, method_index, function_index, takes, externs, refs,
                                          defined_elsewhere))
                for fr in func_recs]
    return type_calls, fn_calls, refs


def _emit_external_call(from_label: str, from_id: str, qualified: str, extra: dict, emitted: set[str],
                        externs: set[str]) -> Iterator[GraphNode | GraphEdge]:
    """An unresolved call the resolver could not bind in-project -> a placeholder Function keyed by
    its cross-repo linkage (std/system or a not-yet-ingested sibling repo), ADR 0004: a free/namespaced
    function (`ns::f`), or a member / constructor of a class outside the project (`std::string::size`,
    `lib::Widget::Widget`) -- the same `extern://cpp/<qualified>` shape a `Widget::create()` call names."""
    eid = ids.extern_function_key(qualified)
    if eid in emitted:
        return
    emitted.add(eid)
    if eid not in externs:
        externs.add(eid)
        yield _external_function_node(qualified)
    yield GraphEdge("CALLS", from_label, {"id": from_id}, "Function", {"id": eid}, {"resolution": "external", **extra})


# -- C-family: macros + #includes ----------------------------------------------------------

def _emit_macros(raw_files: list[RawFile], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        norm = _norm(rf.path)
        for m in rf.macros:
            mid = ids.macro_id(fid, m.name)  # macros are file/preprocessor-scoped (as in C)
            yield GraphNode("Macro", {"id": mid}, {
                "name": m.name, "qualified_name": f"{norm}:{m.name}", "function_like": m.is_function_like,
                "source": m.source, "line_start": m.line_start, "line_end": m.line_end,
            })
            yield GraphEdge("DEFINES", "File", {"id": fid}, "Macro", {"id": mid})


def _include_fullpaths(raw_files: list[RawFile], file_ids: dict[str, str]) -> dict[str, str]:
    """{normalized full path -> File id} -- one entry per file, never ambiguous. The basename shortcuts
    are added separately by `_collapse_basenames`, which must see the WHOLE project at once."""
    return {_norm(rf.path): file_ids[rf.path] for rf in raw_files}


def _collapse_basenames(fullpaths: dict[str, str]) -> dict[str, str]:
    """Build the include-resolution index from a full-path map: keep every full-path key, and add a bare
    basename key ONLY for a GLOBALLY-unique basename (so `#include "x.h"` resolves by basename when the
    project has exactly one `x.h`). The uniqueness count MUST be over the whole project at once -- counting
    within a partition (seed vs emit) would call a basename unique in each half and wrongly resolve an
    #include that the full path leaves dangling (incremental != full)."""
    idx = dict(fullpaths)
    basename_count: dict[str, int] = defaultdict(int)
    for norm in fullpaths:
        basename_count[posixpath.basename(norm)] += 1
    for norm, fid in fullpaths.items():
        base = posixpath.basename(norm)
        if basename_count[base] == 1:
            idx.setdefault(base, fid)
    return idx


def _build_include_index(raw_files: list[RawFile], file_ids: dict[str, str]) -> dict[str, str]:
    """{normalized path AND unique basename -> File id}, so an #include resolves by exact relative path
    first, else by unique basename (mirrors the C ingestor). Used by the full `resolve`, which sees every
    file at once; the incremental path collapses basenames over the seed+emit union instead."""
    return _collapse_basenames(_include_fullpaths(raw_files, file_ids))


def _emit_includes(raw_files: list[RawFile], file_ids: dict[str, str],
                   include_index: dict[str, str]) -> Iterator[GraphEdge]:
    """Resolve each `#include "..."`/`<...>` to a project File via `include_index` (exact relative path,
    else unique basename). The index spans the WHOLE project (seed non-emit files + the emit set on an
    incremental resync), so an emit file's include of an untouched header still resolves -- otherwise the
    INCLUDES edge would vanish on resync (incremental != full). Out-of-project system headers -> no edge."""
    for rf in raw_files:
        fid = file_ids[rf.path]
        for inc in rf.includes:
            target = include_index.get(_norm(inc.path)) or include_index.get(posixpath.basename(inc.path))
            if target is not None and target != fid:
                yield GraphEdge("INCLUDES", "File", {"id": fid}, "File", {"id": target}, {"resolution": "name"})


# -- file provenance (ADR 0005) ------------------------------------------------------------

# entity id -> (label, {file id -> (the file defines it, the arguments its declarations there take)})
_Provenance = dict[str, tuple[str, dict[str, tuple[bool, ArgRange | None]]]]


def _note(prov: _Provenance, entity_id: str, label: str, file_id: str, is_def: bool,
          takes: ArgRange | None = None) -> None:
    """Record that `file_id` DEFINES (is_def=True, has a body) or merely DECLARES (False) `entity_id`.
    A file that both declares and inline-defines the same entity counts as a definition (OR of flags).
    `takes`: for a callable, how many arguments this declaration of it takes."""
    files = prov.setdefault(entity_id, (label, {}))[1]
    defined, seen = files.get(file_id, (False, None))
    files[file_id] = (defined or is_def, takes if seen is None else widest(seen, takes))


def widest(a: ArgRange | None, b: ArgRange) -> ArgRange:
    """The arguments a callable takes when two declarations of it say `a` (None: no other yet) and `b`. Their
    parameters are the same, so both ranges hold that count and there is no gap between them. One that couldn't be
    read may have any default, so then nothing is known."""
    if a is None:
        return b
    if ANY_ARGS in (a, b):
        return ANY_ARGS
    fewest = [n for n in (a[0], b[0]) if n is not None]
    return min(fewest, default=None), None if a[1] is None or b[1] is None else max(a[1], b[1])


def _arguments_taken(seed: dict, method_prov: _Provenance, func_prov: _Provenance) -> dict[str, ArgRange]:
    """callable id -> the arguments it takes, by every file that declares it (`seed`: the files not parsed)."""
    out = dict(seed)
    for prov in (method_prov, func_prov):
        for cid, (_label, files) in prov.items():
            for _defined, takes in files.values():
                out[cid] = widest(out.get(cid), takes)
    return out


def _emit_provenance(type_prov, method_prov, func_prov, ns_prov) -> Iterator[GraphEdge]:
    """File-[:DEFINES|DECLARES]->entity for every program-global type/method/function + the namespaces a
    file contributes to -- the per-file ownership handle the authored-shared incremental engine reads and
    diffs (uniform with C/Go/Java). DEFINES where the file carries the body, DECLARES where it only
    declares (a header). Emitted IDENTICALLY by resolve() and resolve_incremental() (shared helper), so a
    full recompute and an incremental resync agree edge-for-edge (the incremental==full invariant).
    A callable's edge carries (hidden) the arguments its declarations in that file take: per file, because a default
    argument stands in the header and the body in the .cc, and either may be resynced alone."""
    for prov in (type_prov, method_prov, func_prov):
        for eid, (label, files) in prov.items():
            for fid, (is_def, takes) in files.items():
                yield GraphEdge("DEFINES" if is_def else "DECLARES", "File", {"id": fid}, label, {"id": eid},
                                {"_min_args": takes[0], "_max_args": takes[1]} if takes is not None else {})
    for nid, fids in ns_prov.items():
        for fid in fids:  # a namespace has no decl/def split -- every contributing file DEFINES it
            yield GraphEdge("DEFINES", "File", {"id": fid}, "Namespace", {"id": nid})


# -- helpers -------------------------------------------------------------------------------

def _owner_segments(md: RawMethod) -> list[str]:
    """The owner scope of an out-of-line definition, template arguments dropped (`SkipList<K, C>` -> `SkipList`)."""
    return [re.sub(r"<.*>", "", seg).strip() for seg in md.owner_scope]


def owner_type(md: RawMethod, type_index):
    """The class an out-of-line `A::B::f() {..}` definition belongs to: its WHOLE owner scope `A::B` (template
    arguments dropped) looked up as C++ does from the namespace the definition is written in (`_project_type`),
    never a same-named class elsewhere. None: no project class is `A::B` (`owner_function`). Shared by full and
    incremental resolution and incremental's added-function scan."""
    segs = _owner_segments(md)
    if not segs or not all(segs):
        return None
    return _project_type("::".join(segs), md.namespace, type_index)


def owner_namespace_key(namespace_id: str) -> str:
    """The resolution key an out-of-line definition no class owns records for the namespace its owner scope
    names: whether that namespace exists decides where the function lives (`owner_function`), so its
    appearing or going revisits the definition (incremental._rebinding_caller_files)."""
    return f"owner-ns:{namespace_id}"


def namespace_ids(raw_files, project_id: str) -> set[str]:
    """The ids of every namespace (and enclosing namespace) the files' types and functions are declared in."""
    out: set[str] = set()
    for rf in raw_files:
        for ns in [t.namespace for t in rf.types] + [f.namespace for f in rf.functions]:
            parts = [p for p in (ns or "").split("::") if p]
            out.update(ids.namespace_id(project_id, "::".join(parts[:k])) for k in range(1, len(parts) + 1))
    return out


def owner_function(md: RawMethod, type_index, project_id: str, known_ns: set[str]) -> tuple[RawFunction, str]:
    """(the free function an out-of-line definition no class owns is, its `owner_namespace_key`). Its owner scope
    is a namespace when the project declares one by that path (`void app::f() {}` -> `app::f`). Otherwise --
    a template (`SkipList<K, C>::Iterator`), a project class whose nested class isn't modelled, a class the
    parser can't read (`class EXPORT_MACRO Outer`) or one outside the project -- the function stays in the
    namespace it is written in."""
    segs = _owner_segments(md)
    scope = _join_ns([md.namespace, *segs])
    nsid = ids.namespace_id(project_id, scope) if scope else project_id
    through_class = any("<" in seg for seg in md.owner_scope) or any(
        _project_type("::".join(segs[:k]), md.namespace, type_index) is not None for k in range(1, len(segs)))
    in_namespace = not through_class and nsid in known_ns
    return _method_to_function(md, scope if in_namespace else md.namespace), owner_namespace_key(nsid)


def _method_to_function(md: RawMethod, namespace: str) -> RawFunction:
    return RawFunction(
        name=md.name, namespace=namespace, return_type=md.return_type or "",
        params=list(md.params), is_definition=md.is_definition, calls=list(md.calls),
        signature="", source=md.source, doc=md.doc, line_start=md.line_start, line_end=md.line_end,
        type_parameters=list(md.type_parameters), usings=md.usings, takes=md.takes,
    )


def _join_ns(parts: list[str]) -> str:
    return "::".join([p for p in parts if p])


def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _basename(path: str) -> str:
    return _norm(path).rsplit("/", 1)[-1]
