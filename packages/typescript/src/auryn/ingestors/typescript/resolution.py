"""Project-wide pass: turn the per-file RawFile list into graph nodes/edges, applying the
cross-file decisions a single file can't -- which module an `import` specifier resolves to,
whether a called name is a project function/method, and whether a heritage/type name names a
project-defined type.

Name-based only -- this is the fast (tree-sitter) engine, so every semantic edge is stamped
`resolution="name"`. A future deep tsserver/TS-compiler pass would re-emit the same node ids
with `resolution="resolved"`, upgrading in place (the two-phase model). The Project node is
added by git_sync; everything below hangs off it.

Ambiguity is resolved conservatively: a name that resolves to more than one project
declaration yields no edge (an honest "name" match, not a guess). A called name is read in its
scope first (scopes.py, `_visible`): a parameter or a package's export is no project function,
whatever its name. Receiver typing narrows method calls -- `store.put()` where `store: Store`
prefers `Store.put` over a same-named method elsewhere; on a receiver of unknown type a name a
JS built-in's method shares (`map.get(k)`) is one more candidate, so ambiguous."""

from __future__ import annotations

import posixpath
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core import http_seam
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_refs_value
from auryn.ingestors.typescript import ids
from auryn.ingestors.typescript.grammar import dialect_for, is_declaration
from auryn.ingestors.typescript.raw_model import FUNCTION_VALUE_KINDS, RawFile, RawMethod
from auryn.ingestors.typescript.scopes import DEFAULT, GIVEN, LOCAL, NAMESPACE, WHOLE

_NAME = {"resolution": "name"}
_NO_DEFAULTS: dict = {}

# A file's edges can hang on a declaration no edge ties it to: a second `build` makes a unique name ambiguous,
# a first `frob` method answers an `x.frob()` that had no target. So its Module records the names it looked up
# in the whole project (core RESOLUTION_REFS), and a resync that adds or drops one re-resolves the file
# (`declared_keys`, incremental._ts_displaced_caller_files). A key is a bare name for a function or a type, with
# METHOD_REF before it for a method, and GLOBAL_REF for a name only a plain script's declaration can answer. A
# name the file itself or a module it imports answers isn't recorded: a change there re-resolves it anyway. One
# that no IMPORTS edge leads to is: from a `require`d or `import()`ed module, or a default another module passes
# on. VALUE_REF is before a name such a module doesn't declare, which it may bind to a value.
METHOD_REF = "*."
GLOBAL_REF = "^"
VALUE_REF = "="

# The instance methods of the JS built-ins an untyped receiver most often is (Array, String, Map/Set, Promise,
# RegExp, Number, Date, Function, iterators, Object.prototype), with the argument counts they take:
# `name:n` or `name:min-max` (no max: any number). The fast pass types only `this` and a callable's own
# parameters, so in `cache.get(k)` or `s.trim()` the built-in is a second candidate the project index can't
# list: taking the one project `trim` as the match linked every `.trim()` in a repo to it. The argument count
# keeps a name the built-in can't take: `client.get(url, opts)` is no Map's `get`.
_BUILTIN_METHODS_SPEC = """
    at:1 concat:0- copyWithin:1-3 entries:0 every:1-2 fill:1-3 filter:1-2 find:1-2 findIndex:1-2 findLast:1-2
    findLastIndex:1-2 flat:0-1 flatMap:1-2 forEach:1-2 includes:1-2 indexOf:1-2 join:0-1 keys:0 lastIndexOf:1-2
    map:1-2 pop:0 push:0- reduce:1-2 reduceRight:1-2 reverse:0 shift:0 slice:0-2 some:1-2 sort:0-1 splice:1-
    toReversed:0 toSorted:0-1 toSpliced:1- unshift:0- values:0 with:2

    charAt:1 charCodeAt:1 codePointAt:1 endsWith:1-2 localeCompare:1-3 match:1 matchAll:1 normalize:0-1
    padEnd:1-2 padStart:1-2 repeat:1 replace:2 replaceAll:2 search:1 split:0-2 startsWith:1-2 substr:1-2
    substring:1-2 toLocaleLowerCase:0-1 toLocaleUpperCase:0-1 toLowerCase:0 toUpperCase:0 trim:0 trimEnd:0
    trimStart:0

    add:1 clear:0 delete:1 get:1 has:1 set:2 difference:1 intersection:1 isDisjointFrom:1 isSubsetOf:1
    isSupersetOf:1 symmetricDifference:1 union:1 deref:0

    catch:0-1 finally:0-1 then:0-2 next:0-1 return:0-1 throw:0-1 exec:1 test:1 drop:1 take:1 toArray:0

    toExponential:0-1 toFixed:0-1 toPrecision:0-1 getDate:0 getDay:0 getFullYear:0 getHours:0
    getMilliseconds:0 getMinutes:0 getMonth:0 getSeconds:0 getTime:0 getTimezoneOffset:0 setDate:1
    setFullYear:1-3 setHours:1-4 setMilliseconds:1 setMinutes:1-3 setMonth:1-2 setSeconds:1-2 setTime:1
    toDateString:0 toISOString:0 toJSON:0-1 toLocaleDateString:0-2 toLocaleTimeString:0-2 toTimeString:0
    toUTCString:0

    apply:1-2 bind:1- call:0- hasOwnProperty:1 isPrototypeOf:1 propertyIsEnumerable:1 toLocaleString:0-2
    toString:0-1 valueOf:0
"""
_ANY = 10**6  # no upper bound on the argument count


def _arity(spec: str) -> tuple[int, int]:
    lo, dash, hi = spec.partition("-")
    return int(lo), int(hi) if hi else (_ANY if dash else int(lo))


_BUILTIN_METHODS = {name: _arity(spec) for name, spec in (e.split(":") for e in _BUILTIN_METHODS_SPEC.split())}
# Global objects whose members are never a project's: `JSON.parse(s)`, `Number.isFinite(n)`, `console.warn(m)`.
_GLOBAL_OBJECTS = frozenset("""
    Array ArrayBuffer Atomics BigInt Boolean Buffer CSS DataView Date Error Function Intl Iterator JSON Map Math
    Number Object Promise Proxy Reflect RegExp Set String Symbol Uint8Array URL WeakMap WeakSet WebAssembly
    caches console crypto customElements document fetch global globalThis history indexedDB localStorage location
    navigator performance process self sessionStorage window
""".split())


@dataclass
class _Callable:
    """A function or method whose body carries calls to resolve in the final pass."""

    label: str  # "Function" | "Method"
    node_id: str
    calls: list  # list[RawCall]
    receiver_types: dict[str, str]  # receiver simple name -> bare type name (+ "this")
    ctx: tuple | None = None  # (Module id, namespace path) for a namespace member, else None (_ns_lookup)
    is_static: bool = False  # a `static` method: its `super.m()` / `this.m()` name a static `m`
    class_id: str | None = None  # a method's own Class id: `this.m()` looks there, then in the direct base
    file: _File | None = None  # the names its module binds (see _visible)


@dataclass
class _File:
    """What resolving a name needs to know of the file it is written in."""

    path: str
    mid: str  # Module id
    names: dict[str, tuple[str, str]]  # module-level name -> what it is bound to (RawFile.names)
    imported: frozenset[str] = frozenset()  # the specifiers its IMPORTS edges come from: no `require`, no `import()`
    targets: dict[str, str | None] = field(default_factory=dict)  # specifier -> Module id, answered once


@dataclass
class _Scope:
    proj_id: str
    module_ids: dict[str, str]  # rf.path -> Module id
    module_by_key: dict[str, str]  # normalized path -> Module id (for import resolution)
    type_index: dict[str, tuple[str, str]]  # unambiguous bare name -> (label, id)
    func_index: dict[str, list[str]]  # function name -> [Function id, ...]
    method_index: dict[str, list[str]]  # method name -> [Method id, ...] (class methods only)
    class_index: dict[str, list[str]]  # class name -> [Class id, ...]
    # Class id -> {(method name, is_static) -> Method id}. Keyed by kind too, so a class's `static m` and its
    # instance `m` both stay (a name-only key kept whichever came last). Read it through `_method_of`.
    methods_of_class: dict[str, dict[tuple[str, bool], str]]
    # (module id, namespace path, simple name) -> [(label, id)] for declarations INSIDE a namespace. They stay
    # out of the project-wide name tables above: a namespace member is reachable by its bare name only from
    # inside that namespace (same file), so only a caller/declaration there may resolve to it (_ns_lookup).
    ns_syms: dict = field(default_factory=dict)
    callables: list = field(default_factory=list)  # _Callable, filled during emission
    emitted_externs: set = field(default_factory=set)  # placeholder ids emitted this pass (ADR 0004)
    type_ids: dict[str, str] = field(default_factory=dict)  # every type id -> its label, ambiguous names too
    static_method_ids: set | None = None  # lazily built by _is_static_method
    # (type_index keeps only unambiguous names; _resolve_type finds an imported / same-file type by its id)
    scripts: set[str] = field(default_factory=set)  # Module ids of plain scripts: their top-level names are global
    values: dict[str, set[str]] = field(default_factory=dict)  # Module id -> its names that are no function or class
    defaults: dict[str, dict] = field(default_factory=dict)  # Module id -> RawFile.default_exports
    method_arity: dict[str, tuple[int, int]] = field(default_factory=dict)  # Method id -> (fewest, most) arguments
    packages: dict[str, bool] = field(default_factory=dict)  # import specifier -> _is_package, answered once
    paths: _ProjectPaths | None = None  # lazily built by _is_package
    path_of: dict[str, str] | None = None  # Module id -> path, lazily built by _follow_default
    looked_up: set[str] = field(default_factory=set)  # what the file being emitted looked up project-wide: the
    # keys of its Module's `_resolution_refs` (see METHOD_REF)
    registrations: dict = field(default_factory=dict)  # registrar Module id -> [encoded handler_registrations
    # entries] (handlers that module WIRES via `addService(desc, {m: fn})`); stamped on the Module node


@dataclass
class GraphIndex:
    """The subset of `_Scope` reconstructable from the graph for modules NOT being re-emitted
    -- the raw (name, id) symbol contributions of every other file. Seeds `resolve_incremental`
    so an incremental resync can emit only the changed+affected modules while still resolving
    their cross-module references. See core/incremental_scoped.py and ADR 0002."""

    module_by_key: dict[str, str] = field(default_factory=dict)  # normalized path -> Module id
    types: list = field(default_factory=list)      # (name, label, id) for Class/Interface/Enum/TypeAlias
    functions: list = field(default_factory=list)  # (name, id)
    classes: list = field(default_factory=list)    # (name, class_id)
    methods: list = field(default_factory=list)    # (class_id, method_name, method_id, is_static)
    scripts: set[str] = field(default_factory=set)  # Module ids of plain scripts
    values: dict[str, set[str]] = field(default_factory=dict)  # Module id -> its names that are no function or class
    defaults: dict[str, dict] = field(default_factory=dict)  # Module id -> RawFile.default_exports
    method_arity: dict[str, tuple[int, int]] = field(default_factory=dict)  # Method id -> (fewest, most) arguments

    def declared_keys(self) -> set[tuple]:
        """See `declared_keys` below."""
        out: set[tuple] = {(name, nid) for name, _label, nid in self.types} | set(self.functions)
        for kind, decls in (("func", self.functions), ("class", self.classes)):
            out |= {(GLOBAL_REF + name, nid) for name, nid in decls if _module_of(nid, kind, name) in self.scripts}
        out |= {(VALUE_REF + name, mid) for mid, names in self.values.items() for name in names}
        class_names = {cid: name for name, cid in self.classes}
        for cid, name, nid, is_static in self.methods:
            out.add((METHOD_REF + name, nid, is_static, self.method_arity.get(nid)))
            if name in ("constructor", "render") and cid in class_names:  # what `new X()` and `<X />` lead to
                out |= {(class_names[cid], nid, is_static), (GLOBAL_REF + class_names[cid], nid, is_static)}
        return out


def resolve(files: list[RawFile], proj_id: str) -> list[GraphNode | GraphEdge]:
    module_ids = {rf.path: ids.module_id(proj_id, rf.path) for rf in files}
    scope = _build_scope(files, module_ids, proj_id)  # before _emit_modules: it resolves the registrations
    return [item for rf in files for item in _emit_file(rf, scope, proj_id)]


def resolve_incremental(emit_files: list[RawFile], proj_id: str, seed: GraphIndex) -> list[GraphNode | GraphEdge]:
    """Resolve+emit ONLY `emit_files` (the changed+affected set), binding their references
    against a symbol table = these files' own symbols merged over `seed` (every OTHER module's
    symbols, read back from the graph). Output is identical to `resolve`'s for these files --
    verified by the equivalence oracle (tests/ingestors/test_typescript_incremental_equivalence)."""
    module_ids = {rf.path: ids.module_id(proj_id, rf.path) for rf in emit_files}
    scope = _build_scope(emit_files, module_ids, proj_id, seed)  # before _emit_modules (resolves registrations)
    return [item for rf in emit_files for item in _emit_file(rf, scope, proj_id)]


def _emit_modules(files, module_ids, proj_id, registrations=None) -> list:
    regs = registrations or {}
    items: list[GraphNode | GraphEdge] = []
    for rf in files:
        mid = module_ids[rf.path]
        norm = _norm(rf.path)
        items.append(GraphNode("Module", {"id": mid}, {
            "path": norm, "name": posixpath.basename(norm),
            # from the path: a cached `rf` may be another file's, with the same content
            "dialect": dialect_for(rf.path), "is_declaration": is_declaration(rf.path),
            # For a resync: which modules declare globals, the names each binds to a value (_visible), the imports
            # whose meaning a module added or removed elsewhere can change (relinked_importers), and the default
            # exports ([] when it has none: a graph written before this property has no such key)
            "_is_script": rf.declares_globals,
            "_value_names": _value_names(rf),
            "_import_specs": _import_specs(rf),
            "_default_exports": stored_defaults(rf),
            # Handlers this module WIRES via a registration call (`addService(desc, {m: fn})`), each resolved
            # to the handler's id: `["<label>\x1f<id>\x1f<binding>\x1f<descriptor>"]`. Lives on the registrar
            # (re-emitted) side so an incremental resync re-derives it; a gRPC/HTTP/event seam reads it with
            # NO new edge type. Emitted every time (None when none) so a removed wiring CLEARS -- `SET n +=`
            # is additive, so a dropped key would otherwise linger (see grpc _stitch_registrations).
            "handler_registrations": regs.get(mid) or None,
        }))
        items.append(GraphEdge("HAS_MODULE", "Project", {"id": proj_id}, "Module", {"id": mid}))
    return items


def _emit_file(rf: RawFile, scope: _Scope, proj_id: str) -> list:
    """One file's nodes and edges, resolved against the whole project's `scope`."""
    files, scope.callables, scope.looked_up = [rf], [], set()
    items = _emit_modules(files, scope.module_ids, proj_id, scope.registrations)
    _emit_classes(files, scope, items)
    _emit_interfaces(files, scope, items)
    _emit_enums(files, scope, items)
    _emit_type_aliases(files, scope, items)
    _emit_functions(files, scope, items)
    _register_module_calls(files, scope)
    _emit_imports(files, scope, items)
    _emit_calls(scope, items)
    for _mid, handler, _binding, _target in _collect_raw_registrations(rf, scope.module_ids[rf.path]):
        scope.looked_up |= {handler, METHOD_REF + handler}
    items[0].properties[RESOLUTION_REFS] = resolution_refs_value(scope.looked_up)  # the Module node
    return items


# -- indices ------------------------------------------------------------------------------

def _build_scope(files, module_ids, proj_id, seed: GraphIndex | None = None) -> _Scope:
    type_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
    func_index: dict[str, list[str]] = defaultdict(list)
    method_index: dict[str, list[str]] = defaultdict(list)
    class_index: dict[str, list[str]] = defaultdict(list)
    methods_of_class: dict[str, dict[tuple[str, bool], str]] = {}
    module_by_key: dict[str, str] = {}
    ns_syms: dict = defaultdict(list)
    scripts: set[str] = set()
    values: dict[str, set[str]] = {}
    defaults: dict[str, dict] = {}
    method_arity: dict[str, tuple[int, int]] = {}

    if seed is not None:  # every OTHER module's symbols, read back from the graph
        for name, label, nid in seed.types:
            type_index[name].append((label, nid))
        for name, nid in seed.functions:
            func_index[name].append(nid)
        for name, cid in seed.classes:
            class_index[name].append(cid)
        for cid, mname, mid, is_static in seed.methods:
            methods_of_class.setdefault(cid, {})[(mname, bool(is_static))] = mid
            method_index[mname].append(mid)
        module_by_key.update(seed.module_by_key)
        scripts |= seed.scripts
        values.update(seed.values)
        defaults.update(seed.defaults)
        method_arity.update(seed.method_arity)

    for rf in files:
        _index_file(rf, module_ids[rf.path], type_index, func_index, method_index, class_index, methods_of_class,
                    ns_syms, scripts, values, defaults, method_arity)
    module_by_key.update({_np(rf.path): module_ids[rf.path] for rf in files})
    registrations = _resolve_registrations(
        [reg for rf in files for reg in _collect_raw_registrations(rf, module_ids[rf.path])],
        method_index, func_index)

    return _Scope(
        proj_id=proj_id,
        module_ids=module_ids,
        module_by_key=module_by_key,
        # keep only unambiguous names for edge targets -- an honest name-based match
        type_index={n: v[0] for n, v in type_index.items() if len(v) == 1},
        func_index=dict(func_index),
        method_index=dict(method_index),
        class_index=dict(class_index),
        methods_of_class=methods_of_class,
        ns_syms=dict(ns_syms),
        type_ids={nid: label for v in type_index.values() for label, nid in v},
        scripts=scripts,
        values=values,
        defaults=defaults,
        method_arity=method_arity,
        registrations=registrations,
    )


def _index_file(rf, mid, type_index, func_index, method_index, class_index, methods_of_class, ns_syms, scripts,
                values, defaults, method_arity) -> None:
    """One file's raw (name -> id) contributions to the cross-file scope tables -- the per-file
    body of _build_scope, factored out so build_plan (streaming) can call it while loading each
    cached file one at a time. A namespace member goes to `ns_syms` (keyed by its module and
    namespace) instead of the project-wide name tables; its class's methods are indexed as usual. Declarations
    sharing an id (a merged interface, a function written twice) are one node, so one candidate -- as in the
    tables a resync reads back from the graph."""
    seen: set[str] = set()

    def add(decl, label, nid, *tables):
        if nid in seen:
            return
        seen.add(nid)
        if decl.namespace:
            ns_syms[(mid, decl.namespace, decl.name)].append((label, nid))
        else:
            for t, v in tables:
                t[decl.name].append(v)

    if rf.declares_globals:
        scripts.add(mid)
    if names := _value_names(rf):
        values[mid] = set(names)
    defaults[mid] = rf.default_exports or _NO_DEFAULTS
    for c in rf.classes:
        cid = ids.class_id(mid, ids.qualified(c))
        add(c, "Class", cid, (type_index, ("Class", cid)), (class_index, cid))
        mmap = methods_of_class.setdefault(cid, {})
        kind_of: dict[str, tuple[str, bool]] = {}
        for m in c.methods:
            meth_id = ids.method_id(cid, m.name, _param_names(m))
            # A `static m()` and an instance `m()` with the same parameters share one id, so one node whose
            # `is_static` is the last declaration's. Key the node by that kind only, as the incremental seed
            # (read back from the graph) does -- else full and incremental would resolve differently.
            kind_of[meth_id] = (m.name, bool(m.is_static))
            arity = _params_arity(dialect_for(rf.path), ((p.name, p.optional, p.is_rest) for p in m.params))
            if arity is not None:
                method_arity[meth_id] = arity
        for meth_id, key in kind_of.items():
            # a class declared again in the file re-keys a shared method by its last declaration's kind
            if mmap.get(other := (key[0], not key[1])) == meth_id:
                del mmap[other]
            mmap[key] = meth_id
            if meth_id not in seen:  # a class declared twice in the file is one node, its methods one each
                seen.add(meth_id)
                method_index[key[0]].append(meth_id)
    for it in rf.interfaces:
        iid = ids.interface_id(mid, ids.qualified(it))
        add(it, "Interface", iid, (type_index, ("Interface", iid)))
    for en in rf.enums:
        eid = ids.enum_id(mid, ids.qualified(en))
        add(en, "Enum", eid, (type_index, ("Enum", eid)))
    for ta in rf.type_aliases:
        tid = ids.type_alias_id(mid, ids.qualified(ta))
        add(ta, "TypeAlias", tid, (type_index, ("TypeAlias", tid)))
    for fn in rf.functions:
        fid = ids.function_id(mid, ids.qualified(fn), _param_names(fn))
        add(fn, "Function", fid, (func_index, fid))


# -- streaming resolution (memory-bounded: source stays on disk, loaded per file) ----------
#
# resolve() above holds every parsed RawFile (all declaration source text) in memory at once.
# For a large first ingest that dominates peak RSS. build_plan() instead scans each cached
# file once to build only the lightweight cross-file scope (name -> id tables -- no source),
# and emit_streaming() then emits the SAME nodes/edges as resolve() but loads only one file at
# a time. Peak memory is O(scope + one file), independent of corpus size. TS has no cross-file
# symbol merge (each declaration lives in one file), so emission is simply per file. Driven by
# git_sync over the blob-sha parse cache.


@dataclass
class StreamPlan:
    scope: _Scope
    file_refs: list  # [(path, blob_sha)]
    broken: list     # paths whose parse hit a syntax error (rf.has_error)


def build_plan(file_refs, load_fn, proj_id: str) -> StreamPlan:
    """Phase 1: scan each cached file once into the cross-file _Scope (name -> id tables only),
    dropping source. `file_refs` is (path, blob_sha) pairs; `load_fn(blob_sha)` returns a fresh
    RawFile. Module ids come from paths alone (no load needed there). Also collects the broken
    (has_error) paths here, since git_sync no longer holds the file list to derive them from."""
    file_refs = list(file_refs)
    module_ids = {path: ids.module_id(proj_id, path) for path, _sha in file_refs}
    type_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
    func_index: dict[str, list[str]] = defaultdict(list)
    method_index: dict[str, list[str]] = defaultdict(list)
    class_index: dict[str, list[str]] = defaultdict(list)
    methods_of_class: dict[str, dict[tuple[str, bool], str]] = {}
    broken: list[str] = []
    raw_regs: list[tuple[str, str, str]] = []
    ns_syms: dict = defaultdict(list)
    scripts: set[str] = set()
    values: dict[str, set[str]] = {}
    defaults: dict[str, dict] = {}
    method_arity: dict[str, tuple[int, int]] = {}
    for path, sha in file_refs:
        rf = load_fn(sha)
        rf.path = path
        if rf.has_error:
            broken.append(path)
        _index_file(rf, module_ids[path], type_index, func_index, method_index, class_index, methods_of_class,
                    ns_syms, scripts, values, defaults, method_arity)
        raw_regs.extend(_collect_raw_registrations(rf, module_ids[path]))
        del rf
    scope = _Scope(
        proj_id=proj_id,
        module_ids=module_ids,
        module_by_key={_np(path): module_ids[path] for path, _ in file_refs},
        type_index={n: v[0] for n, v in type_index.items() if len(v) == 1},
        func_index=dict(func_index),
        method_index=dict(method_index),
        class_index=dict(class_index),
        methods_of_class=methods_of_class,
        ns_syms=dict(ns_syms),
        type_ids={nid: label for v in type_index.values() for label, nid in v},
        scripts=scripts,
        values=values,
        defaults=defaults,
        method_arity=method_arity,
        registrations=_resolve_registrations(raw_regs, method_index, func_index),
    )
    return StreamPlan(scope=scope, file_refs=file_refs, broken=sorted(broken))


def emit_streaming(plan: StreamPlan, load_fn, proj_id: str):
    """Phase 2: yield the same nodes/edges as resolve(), loading one file at a time. Reuses the
    per-file `_emit_file`, so nothing but the current file and the scope is resident. Safe to iterate repeatedly (each
    call reloads; nothing retained) -- stream_apply iterates it twice.

    `scope.emitted_externs` is reset once per call so the
    placeholder-Module dedup spans files within a pass -- matching resolve()'s single-pass
    behaviour. A cross-file edge (CALLS/EXTENDS/IMPORTS to a symbol in another file) is still
    written only once every node exists, because stream_apply writes all nodes before any edge."""
    scope = plan.scope
    scope.emitted_externs = set()
    for path, sha in plan.file_refs:
        rf = load_fn(sha)
        rf.path = path
        yield from _emit_file(rf, scope, proj_id)
        del rf


def _overlay_name(call) -> str:
    """The name of the callable the fast pass targets at a call site -- what the deep overlay retires a fast
    edge by (`CallableLocation.call_cols`). `new X()` targets X's `constructor`, not a callable named `X`, so
    a wrong constructor guess (`import {Real as Foo}` beside an unrelated project class `Foo`) is retired
    once SCIP identifies the call."""
    return "constructor" if call.is_new else call.name


def callable_locations(files, proj_id: str):
    """Every project callable's SCIP-join location (graph id, file, 1-based line span, name, called
    names) -- the bridge the deep (scip-typescript / SCIP) pass needs. Reuses the SAME id builders as
    the fast pass (module/function/class/interface ids + method ids embed param names via _param_names),
    so deep-pass CALLS edges built from these land byte-identically on the nodes the fast pass authored
    -- no type inference here. `files` is an iterable of RawFile with `.path` set (the deep pass streams
    them from the parse cache, re-stamping path exactly as build_plan/emit_streaming do); each RawFile is
    dropped after its locations are extracted, so only the small location list stays resident. Interface
    methods are included -- they have no body (no calls) but can be deep-resolved call TARGETS. The
    core.scip_resolve import is deferred to here (deep-only) so the fast pass never requires it -- the fast
    graph stays buildable even against an older auryn-core without scip_resolve."""
    from auryn.core.scip_resolve import CallableLocation

    out: list = []
    for rf in files:
        mid = ids.module_id(proj_id, rf.path)
        rel = _norm(rf.path)
        for fn in rf.functions:
            out.append(CallableLocation(
                ids.function_id(mid, ids.qualified(fn), _param_names(fn)), "Function", rel,
                fn.line_start, fn.line_end, fn.name, frozenset(c.name for c in fn.calls),
                frozenset((c.name, c.line) for c in fn.calls),
                frozenset((c.line, c.col, _overlay_name(c)) for c in fn.calls),
                # `const f = () =>` / `= function`: SCIP names it as a term (`f.`), defined on its name's line
                is_function_value=fn.kind in FUNCTION_VALUE_KINDS.values()
                and getattr(fn, "declaration", "") == "const",  # a `let` / `var` can be reassigned
                name_line=fn.name_line))
        for c in rf.classes:
            cid = ids.class_id(mid, ids.qualified(c))
            for m in c.methods:
                out.append(CallableLocation(
                    ids.method_id(cid, m.name, _param_names(m)), "Method", rel,
                    m.line_start, m.line_end, m.name, frozenset(cc.name for cc in m.calls),
                    frozenset((cc.name, cc.line) for cc in m.calls),
                    frozenset((cc.line, cc.col, _overlay_name(cc)) for cc in m.calls)))
        for it in rf.interfaces:
            iid = ids.interface_id(mid, ids.qualified(it))
            for m in it.methods:
                out.append(CallableLocation(
                    ids.method_id(iid, m.name, _param_names(m)), "Method", rel,
                    m.line_start, m.line_end, m.name, frozenset()))
    return out


# -- emitters -----------------------------------------------------------------------------

def _emit_classes(files, scope: _Scope, items: list) -> None:
    for rf in files:
        mid = scope.module_ids[rf.path]
        for c in rf.classes:
            qn = ids.qualified(c)
            cid = ids.class_id(mid, qn)
            ctx = _ctx(mid, c)
            items.append(GraphNode("Class", {"id": cid}, {
                "name": c.name, "qualified_name": f"{_norm(rf.path)}:{qn}", **_ns_prop(c),
                "linkage_key": ids.extern_symbol_key(_norm(rf.path), qn),  # ADR 0004
                "is_abstract": c.is_abstract, "is_exported": c.is_exported,
                "type_parameters": c.type_parameters, "source": c.source, "doc": c.doc,
                **_loc(rf.path, c.line_start, c.line_end),
            }))
            items.append(GraphEdge("HAS_TYPE", "Module", {"id": mid}, "Class", {"id": cid}))
            _emit_heritage(c, cid, "Class", rf, mid, scope, items, ctx)
            _emit_properties(c.properties, cid, "Class", rf, scope, items, ctx)
            base = _resolve_type(c.extends[0], rf, mid, scope, ctx=ctx) if c.extends else None
            base_id = base[1] if base is not None and base[0] == "Class" and base[1] != cid else None
            for m in c.methods:
                _emit_method(m, cid, c.name, rf, scope, items, ctx=ctx, owner_qual=qn, base_id=base_id)


def _emit_interfaces(files, scope: _Scope, items: list) -> None:
    for rf in files:
        mid = scope.module_ids[rf.path]
        for it in rf.interfaces:
            qn = ids.qualified(it)
            iid = ids.interface_id(mid, qn)
            ctx = _ctx(mid, it)
            items.append(GraphNode("Interface", {"id": iid}, {
                "name": it.name, "qualified_name": f"{_norm(rf.path)}:{qn}", **_ns_prop(it),
                "linkage_key": ids.extern_symbol_key(_norm(rf.path), qn),  # ADR 0004
                "is_exported": it.is_exported, "type_parameters": it.type_parameters,
                "source": it.source, "doc": it.doc, **_loc(rf.path, it.line_start, it.line_end),
            }))
            items.append(GraphEdge("HAS_TYPE", "Module", {"id": mid}, "Interface", {"id": iid}))
            _emit_heritage(it, iid, "Interface", rf, mid, scope, items, ctx)
            _emit_properties(it.properties, iid, "Interface", rf, scope, items, ctx)
            for m in it.methods:  # method_signature -- no body, so no CALLS
                _emit_method(m, iid, it.name, rf, scope, items, owner_is_interface=True, ctx=ctx, owner_qual=qn)


def _emit_enums(files, scope: _Scope, items: list) -> None:
    for rf in files:
        mid = scope.module_ids[rf.path]
        for en in rf.enums:
            eid = ids.enum_id(mid, ids.qualified(en))
            items.append(GraphNode("Enum", {"id": eid}, {
                "name": en.name, "qualified_name": f"{_norm(rf.path)}:{ids.qualified(en)}", **_ns_prop(en),
                "is_const": en.is_const, "is_exported": en.is_exported, "members": en.members,
                "source": en.source, "doc": en.doc, **_loc(rf.path, en.line_start, en.line_end),
            }))
            items.append(GraphEdge("HAS_TYPE", "Module", {"id": mid}, "Enum", {"id": eid}))
            for pos, member in enumerate(en.members):
                memid = ids.enum_member_id(eid, member)
                items.append(GraphNode("EnumMember", {"id": memid}, {"name": member, "position": pos}))
                items.append(GraphEdge("HAS_ENUM_MEMBER", "Enum", {"id": eid}, "EnumMember", {"id": memid}))


def _emit_type_aliases(files, scope: _Scope, items: list) -> None:
    for rf in files:
        mid = scope.module_ids[rf.path]
        for ta in rf.type_aliases:
            tid = ids.type_alias_id(mid, ids.qualified(ta))
            items.append(GraphNode("TypeAlias", {"id": tid}, {
                "name": ta.name, "qualified_name": f"{_norm(rf.path)}:{ids.qualified(ta)}", **_ns_prop(ta),
                "value": ta.value, "is_exported": ta.is_exported, "source": ta.source, "doc": ta.doc,
                **_loc(rf.path, ta.line_start, ta.line_end),
            }))
            items.append(GraphEdge("HAS_TYPE", "Module", {"id": mid}, "TypeAlias", {"id": tid}))
            # a type alias referencing project types (`type X = A | B`)
            for ref in _dedup(ta.type_refs):
                hit = _type_hit(ref, scope, _ctx(mid, ta))
                if hit is not None and hit[1] != tid:
                    items.append(GraphEdge("REFERENCES", "TypeAlias", {"id": tid}, hit[0], {"id": hit[1]}, _NAME))


def _emit_functions(files, scope: _Scope, items: list) -> None:
    for rf in files:
        mid = scope.module_ids[rf.path]
        for fn in rf.functions:
            qn = ids.qualified(fn)
            fid = ids.function_id(mid, qn, _param_names(fn))
            ctx = _ctx(mid, fn)
            props = {
                "name": fn.name, "qualified_name": f"{_norm(rf.path)}:{qn}", **_ns_prop(fn),
                "linkage_key": ids.extern_symbol_key(_norm(rf.path), qn),  # ADR 0004
                "kind": fn.kind, "is_async": fn.is_async, "is_exported": fn.is_exported,
                "return_type": fn.return_type, "signature": _signature(fn.name, fn),
                "source": fn.source, "doc": fn.doc, **_loc(rf.path, fn.line_start, fn.line_end),
            }
            items.append(GraphNode("Function", {"id": fid}, props))
            items.append(GraphEdge("HAS_FUNCTION", "Module", {"id": mid}, "Function", {"id": fid}))
            _emit_parameters(fn, fid, "Function", items)
            _emit_type_edges(fn, fid, "Function", scope, items, ctx)
            scope.callables.append(_Callable("Function", fid, fn.calls, _receiver_types(fn, None), ctx,
                                             file=_file_of(rf, mid)))


def _register_module_calls(files, scope: _Scope) -> None:
    """Module-scope code (test `describe`/`it` callbacks, `createRoot(..).render(<App />)`, route tables)
    has no enclosing callable, so the Module itself is the CALLS source -- as in the Python ingestor.
    Modules are not deep-pass callables (`callable_locations`), so these fast edges are never retired."""
    for rf in files:
        if rf.module_calls:
            mid = scope.module_ids[rf.path]
            scope.callables.append(_Callable("Module", mid, rf.module_calls, {}, file=_file_of(rf, mid)))


# Node.js built-in modules (and their `node:` forms) -> origin "stdlib"; any other bare specifier
# is a third-party/sibling-repo package -> "external".
_NODE_BUILTINS = frozenset({
    "fs", "path", "os", "http", "https", "http2", "net", "url", "util", "events", "stream",
    "crypto", "zlib", "buffer", "child_process", "cluster", "dns", "assert", "process", "querystring",
    "readline", "repl", "tls", "tty", "dgram", "vm", "worker_threads", "perf_hooks", "async_hooks",
    "string_decoder", "timers", "console", "module", "constants",
})


def _ts_import_origin(specifier: str) -> str:
    head = specifier[5:] if specifier.startswith("node:") else specifier
    head = head.split("/", 1)[0]
    return "stdlib" if head in _NODE_BUILTINS else "external"


def _emit_imports(files, scope: _Scope, items: list) -> None:
    for rf in files:
        mid = scope.module_ids[rf.path]
        seen: set[str] = set()
        for imp in rf.imports:
            target = _resolve_import(imp.module, rf.path, scope.module_by_key)
            if target is not None:
                if target != mid and target not in seen:
                    seen.add(target)
                    items.append(GraphEdge("IMPORTS", "Module", {"id": mid}, "Module", {"id": target},
                                           {**_NAME, "kind": imp.kind}))
            elif not imp.module.startswith((".", "/")):
                # A bare specifier: an npm package or another repo, never a project-relative module
                # -> a placeholder Module keeps the dependency visible (ADR 0004). Unresolved
                # *relative* paths are left dropped (they may become project modules later, which
                # would strand a placeholder across an incremental resync).
                eid = ids.extern_module_key(imp.module)
                if eid not in seen:
                    seen.add(eid)
                    if eid not in scope.emitted_externs:
                        scope.emitted_externs.add(eid)
                        items.append(GraphNode("Module", {"id": eid}, {
                            "name": imp.module, "path": imp.module,
                            "resolved": False, "origin": _ts_import_origin(imp.module), "linkage_key": eid,
                        }))
                    items.append(GraphEdge("IMPORTS", "Module", {"id": mid}, "Module", {"id": eid},
                                           {"resolution": "external", "kind": imp.kind}))


def _emit_http_call(call_owner, call, http_seen: set, items: list) -> None:
    """ADR 0006: materialize an HTTP-client call as `caller -CALLS_API-> APIEndpoint{resolved:false}`,
    a route-keyed placeholder every caller of that route+verb converges on; the HTTP stitch hook
    later resolves it to the handler across repos. Keying via core.http_seam so C# and TS agree."""
    route = http_seam.normalize_route(call.http_url)
    if not route:
        return
    method = (call.http_method or "ANY").upper()
    endpoint_id = http_seam.endpoint_placeholder_key(method, route)
    if endpoint_id not in http_seen:
        http_seen.add(endpoint_id)
        items.append(GraphNode("APIEndpoint", {"id": endpoint_id},
                               {"name": f"{method} {route}", "route": route, "http_method": method,
                                "resolved": False, "provenance": "http-derived"}))
    items.append(GraphEdge("CALLS_API", call_owner.label, {"id": call_owner.node_id},
                           "APIEndpoint", {"id": endpoint_id}, {"resolution": "name", "provenance": "http-derived"}))


def _collect_raw_registrations(rf, module_id: str) -> "list[tuple[str, str, str, str]]":
    """Per-file (registrar module id, handler_name, binding, register_target) for handlers wired by a
    registration call (`server.addService(desc, {method: fn})`, or any object-literal of callables) --
    NAMES only, resolved to the handler's node id once the whole-project index is built, then recorded on
    the registrar's Module node (see _resolve_registrations). No gRPC knowledge lives in the ingestor."""
    out: list[tuple[str, str, str, str]] = []
    calls = list(rf.module_calls)
    for fn in rf.functions:
        calls += fn.calls
    for cl in rf.classes:
        for m in cl.methods:
            calls += m.calls
    for call in calls:
        for binding, handler_name in call.handler_args:
            if binding and handler_name:
                out.append((module_id, handler_name, binding, call.register_target or ""))
    return out


# Field separator inside a `handler_registrations` entry string (a list property holds primitives, so each
# wiring is one delimited string). U+001F never appears in an id, name, binding or descriptor. See
# grpc.stitch._stitch_registrations, which splits on it.
_REG_SEP = "\x1f"


def _resolve_registrations(raw, method_index, func_index) -> "dict[str, list[str]]":
    """{registrar Module id -> ["<handler label>\\x1f<handler id>\\x1f<binding>\\x1f<register target>"]}.
    Resolve each handler REFERENCE to a node id and record the wiring on the REGISTRAR's Module node (the
    side an incremental resync re-emits -- so a changed/removed wiring stays correct, the same reason
    CALLS/CALLS_API live on the caller). A name resolves only when UNIQUE across the COMBINED method and
    function candidates (a registration is a weak signal -- never guess when a method AND a function, or two
    of either, share the name). A handler reused in several wirings yields several entries (a list drops
    nothing)."""
    out: dict[str, list[str]] = {}
    for module_id, handler_name, binding, target in raw:
        mids = method_index.get(handler_name, ())
        fids = func_index.get(handler_name, ())
        if len(mids) + len(fids) != 1:
            continue  # ambiguous (or unknown) across methods AND functions -> never guess
        hid, hlabel = (mids[0], "Method") if mids else (fids[0], "Function")
        out.setdefault(module_id, []).append(_REG_SEP.join((hlabel, hid, binding, target)))
    return out


# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them): enough to cite every site of
# a normal call relationship, bounded so a generated/huge function can't bloat one edge.
_MAX_CALL_LINES = 20


def _emit_calls(scope: _Scope, items: list) -> None:
    http_seen: set = set()
    # (caller id, target label, target id) -> the line of every call site that reached it (`lines`, #950).
    # Keyed across ALL callables sharing a caller id: overloads / redeclarations in one file share an id and
    # their edges merge on it, so each must carry the same union rather than whichever wrote last.
    edge_lines: dict[tuple, set[int]] = {}
    # (caller id, target label, target id) -> True while every call site reaching it is a `super(...)`, False
    # once any other constructor call (`new X()`) reaches it. Absent: no constructor call reaches it.
    edge_blind: dict[tuple, bool] = {}
    # Edges a JSX tag for a class component reaches (the class's `render`). scip-typescript reports the tag as
    # the class symbol, never as a call to `render`, so the deep pass can't replace these whatever else reaches
    # them: they stay blind. (A real deep edge for the same pair still wins: the writer keys edges by their
    # endpoints and the deep edges come after the fast ones, so it replaces the kept fast edge.)
    edge_jsx_class: set[tuple] = set()
    edges: list[tuple[tuple, GraphEdge]] = []
    for call_owner in scope.callables:
        emitted: set[tuple] = set()
        for call in call_owner.calls:
            if call.http_url:
                _emit_http_call(call_owner, call, http_seen, items)
            hit = _resolve_call(call, call_owner.receiver_types, scope, call_owner.file,
                                module_scope=call_owner.label == "Module", ctx=call_owner.ctx,
                                caller_static=call_owner.is_static, this_class=call_owner.class_id)
            if hit is None:
                continue
            label, target, extra = hit
            key = (label, target)
            lines_key = (call_owner.node_id, label, target)
            if call.line:
                edge_lines.setdefault(lines_key, set()).add(call.line)
            is_super_ctor = call.receiver == "super" and call.name == "constructor"
            if is_super_ctor or call.is_new:
                edge_blind[lines_key] = edge_blind.get(lines_key, True) and is_super_ctor
            # `_resolve_jsx` returns a Method only for a class component's `render`.
            if getattr(call, "is_jsx", False) and label == "Method":
                edge_jsx_class.add(lines_key)
            if key in emitted:
                continue
            emitted.add(key)
            edge = GraphEdge("CALLS", call_owner.label, {"id": call_owner.node_id},
                             label, {"id": target}, {**_NAME, **extra})
            items.append(edge)
            edges.append((lines_key, edge))
    for lines_key, edge in edges:
        # None (not an omitted key) when no site was recorded, so a resync clears a stale `lines`
        # (edges merge with `SET r += props`, which never removes an absent key).
        recorded = edge_lines.get(lines_key)
        edge.properties["lines"] = sorted(recorded)[:_MAX_CALL_LINES] if recorded else None
        if lines_key in edge_blind or lines_key in edge_jsx_class:
            # scip-typescript records no occurrence for `super(...)`, so the deep pass can never identify or
            # replace that call: `_deep_blind` (core.deep_sync.DEEP_BLIND_PROP) tells its overlay to keep the
            # edge -- else a `new X()` in the same constructor, which SCIP identifies as a `constructor` call,
            # would retire it with nothing in its place. Set on every constructor-call edge (None unless only
            # `super(...)` reaches it), so a resync clears a stale flag as `lines` does. `super.m()` is not
            # blind: scip-typescript records it, and its deep edge replaces the fast one. A class component's
            # JSX edge is always blind: its `render` edge would otherwise go when another call named `render`
            # in the caller is identified (a local `render()`, or a guessed `root.render(...)`).
            blind = lines_key in edge_jsx_class or edge_blind[lines_key]
            edge.properties["_deep_blind"] = True if blind else None


# -- shared member emission ---------------------------------------------------------------

def _emit_heritage(decl, owner_id: str, owner_label: str, rf, mid: str, scope: _Scope, items: list,
                   ctx=None) -> None:
    for base in decl.extends:
        hit = _resolve_type(base, rf, mid, scope, ("Class", "Interface") if owner_label == "Class"
                            else ("Interface", "Class"), ctx)
        if hit is not None and hit[1] != owner_id:
            # class extends class; interface extends interface
            items.append(GraphEdge("EXTENDS", owner_label, {"id": owner_id}, hit[0], {"id": hit[1]}, _NAME))
    implements = getattr(decl, "implements", [])
    for iface in implements:
        hit = _resolve_type(iface, rf, mid, scope, ("Interface",), ctx)
        if hit is not None and hit[0] == "Interface":
            items.append(GraphEdge("IMPLEMENTS", owner_label, {"id": owner_id}, "Interface", {"id": hit[1]}, _NAME))


def _emit_properties(properties, owner_id: str, owner_label: str, rf, scope: _Scope, items: list,
                     ctx=None) -> None:
    ref_targets: set[tuple[str, str]] = set()
    for p in properties:
        pid = ids.property_id(owner_id, p.name)
        items.append(GraphNode("Property", {"id": pid}, {
            "name": p.name, "type": p.type, "accessibility": p.accessibility,
            "is_static": p.is_static, "is_readonly": p.is_readonly, "is_optional": p.is_optional,
        }))
        items.append(GraphEdge("HAS_PROPERTY", owner_label, {"id": owner_id}, "Property", {"id": pid}))
        for ref in p.type_refs:
            hit = _type_hit(ref, scope, ctx)
            if hit is not None and hit[1] != owner_id:
                ref_targets.add((hit[0], hit[1]))
    for label, tid in ref_targets:  # owner REFERENCES the property types (as C fields do)
        items.append(GraphEdge("REFERENCES", owner_label, {"id": owner_id}, label, {"id": tid}, _NAME))


def _emit_method(m: RawMethod, owner_id: str, owner_name: str, rf, scope: _Scope, items: list,
                 owner_is_interface: bool = False, ctx=None, owner_qual: str | None = None,
                 base_id: str | None = None) -> None:
    meth_id = ids.method_id(owner_id, m.name, _param_names(m))
    qual = f"{owner_qual or owner_name}.{m.name}"  # the owner's namespace path rides along (`Ev.C.m`)
    props = {
        "name": m.name, "qualified_name": qual,
        "linkage_key": ids.extern_symbol_key(_norm(rf.path), qual),  # ADR 0004
        "kind": m.kind,
        "accessibility": m.accessibility, "is_static": m.is_static, "is_abstract": m.is_abstract,
        "is_async": m.is_async, "return_type": m.return_type, "signature": _signature(m.name, m),
        "source": m.source, "doc": m.doc, **_loc(rf.path, m.line_start, m.line_end),
    }
    items.append(GraphNode("Method", {"id": meth_id}, props))
    items.append(GraphEdge("HAS_METHOD", "Class" if not owner_is_interface else "Interface",
                           {"id": owner_id}, "Method", {"id": meth_id}))
    _emit_parameters(m, meth_id, "Method", items)
    _emit_type_edges(m, meth_id, "Method", scope, items, ctx)
    if not owner_is_interface:  # interface methods have no body -> no calls
        scope.callables.append(_Callable("Method", meth_id, m.calls, _receiver_types(m, owner_name, base_id), ctx,
                                         is_static=bool(m.is_static), class_id=owner_id,
                                         file=_file_of(rf, scope.module_ids[rf.path])))


def _emit_parameters(callable_obj, owner_id: str, owner_label: str, items: list) -> None:
    for p in callable_obj.params:
        pname = p.name or f"arg{p.position}"
        pid = ids.parameter_id(owner_id, p.position, pname)
        items.append(GraphNode("Parameter", {"id": pid}, {
            "name": pname, "type": p.type, "position": p.position,
            "optional": p.optional, "is_rest": p.is_rest,
        }))
        items.append(GraphEdge("HAS_PARAMETER", owner_label, {"id": owner_id}, "Parameter", {"id": pid}))


def _emit_type_edges(callable_obj, owner_id: str, owner_label: str, scope: _Scope, items: list,
                     ctx=None) -> None:
    """RETURNS for the return type; REFERENCES for parameter types -- both to project types
    only, name-resolved."""
    for ref in _dedup(callable_obj.return_type_refs):
        hit = _type_hit(ref, scope, ctx)
        if hit is not None and hit[1] != owner_id:
            items.append(GraphEdge("RETURNS", owner_label, {"id": owner_id}, hit[0], {"id": hit[1]}, _NAME))
    param_targets: set[tuple[str, str]] = set()
    for p in callable_obj.params:
        for ref in p.type_refs:
            hit = _type_hit(ref, scope, ctx)
            if hit is not None and hit[1] != owner_id:
                param_targets.add((hit[0], hit[1]))
    for label, tid in param_targets:
        items.append(GraphEdge("REFERENCES", owner_label, {"id": owner_id}, label, {"id": tid}, _NAME))


# -- call resolution ----------------------------------------------------------------------

def _method_of(scope: _Scope, cid: str | None, name: str, is_static: bool | None = None) -> str | None:
    """Class `cid`'s method `name` of that kind (`is_static`), or -- `is_static` None -- of either kind,
    the instance one first."""
    methods = scope.methods_of_class.get(cid, {}) if cid else {}
    if is_static is not None:
        return methods.get((name, is_static))
    return methods.get((name, False)) or methods.get((name, True))


def _resolve_call(call, receiver_types: dict[str, str], scope: _Scope, file: _File, module_scope: bool = False,
                  ctx=None, caller_static: bool = False, this_class: str | None = None):
    """(target_label, target_id, extra_props) or None. `new X()` -> X's constructor;
    `foo()` -> the project function that name means where it is written (`_visible`); `recv.m()` -> a
    method, preferring the receiver's declared type, else a unique method name (`_guess_method`). A JSX
    element is resolved by `_resolve_jsx`.

    A Module caller (`module_scope`) resolves only plain `f()`, `new X()` and bare JSX tags.
    Module-scope code has no receiver types, and Modules are not deep-pass callers, so a guessed
    edge here is never retired -- a chained/subscript/nested-member callee (`createRoot(el)
    .render(…)`, `a[0].m()`, `a.b.m()`) must not degrade to a bare-name lookup, and the
    unique-method fallback must not fire (ambiguous -> NO edge, as in #884). Inside a declared
    callable the fallbacks stay: the deep pass retires wrong guesses there."""
    if call.is_jsx:
        return _resolve_jsx(call, scope, file, ctx)
    if module_scope and (call.member_callee or call.receiver is not None):
        return None
    if call.receiver == "super":
        # `super(...)` -> the base class's constructor, `super.m()` -> its `m`. scip-typescript records no
        # occurrence for a `super(...)` call, so the deep pass never replaces that edge: it is the only one.
        # In a `static` method `super.m()` is the base's static `m`, else its instance `m` (and `super(...)`, only
        # legal in a constructor, its instance `constructor`): only the base method of the caller's kind.
        hit = _method_of(scope, receiver_types.get("super"), call.name, caller_static)
        # No such method of that kind on the direct base (an inherited one, an external base, an unknown base,
        # or no explicit base constructor): no edge, never a by-name guess. An inherited `super.m()` is left to
        # the deep pass (scip-typescript does record it); the fast pass has no base chain for seeded classes.
        return ("Method", hit, {}) if hit is not None else None
    this_kind = None  # a `this.m()` in a class method: the kind (static?) its target must have
    if call.receiver == "this" and this_class is not None:
        # In a `static` method `this` is the constructor, so `this.m()` is a static `m`; in an instance method an
        # instance `m`. The kind only DISCARDS a wrong-kind candidate: the caller's own class, then its direct
        # base, decides when it has an `m` at all (of the caller's kind -> that edge; only the other kind -> no
        # edge). With no `m` in either, the usual lookup below runs (a grandparent's method is reached by the
        # unique-name fallback), minus a candidate of the wrong kind.
        this_kind = caller_static
        for cid, extra in ((this_class, {"receiver_type": receiver_types["this"]}),
                           (receiver_types.get("super"), {})):
            if _method_of(scope, cid, call.name) is not None:
                hit = _method_of(scope, cid, call.name, this_kind)
                return ("Method", hit, extra) if hit is not None else None
    if call.is_new:
        if call.member_callee:  # `new ns.X()`: a module's class, or a member of a value nothing types
            spec = _namespace_of(call, file)
            hits = _visible(call.name, scope, file, (spec, call.name), ("class",)) if spec else ()
            cid = hits[0][1] if len(hits) == 1 else None
        else:
            cid = _class_hit(call.name, scope, file, ctx, call.bound)
        if cid is not None:
            ctor = _method_of(scope, cid, "constructor", False)
            if ctor is not None:
                return ("Method", ctor, {})
        return None
    if call.receiver is None:
        if call.member_callee:  # `a.b.f()`, `x().f()`: a member of a value the fast pass can't type
            return None
        hit = _function_hit(call.name, scope, file, ctx, call.bound)
        return ("Function", hit, {}) if hit is not None else None
    # a callback's own `x` hasn't the type of the parameter `x` it hides
    rtype = receiver_types.get(call.receiver) if not call.receiver_rebound else None
    typed = call.receiver == "this"
    if rtype is not None:
        cid = _class_hit(rtype, scope, file, ctx, None)
        if cid is not None:
            m = _method_of(scope, cid, call.name)
            if m is not None:
                return ("Method", m, {"receiver_type": rtype})
            typed = True  # the project's own class: an inherited method, never a built-in's
        elif _from_package(file.names.get(rtype), file, scope) or (
                _type_named(rtype, scope) or ("",))[0] == "Interface":
            return None  # an interface's method or a package's, not the class method that shares its name
    elif not typed and (cid := _receiver_class(call, scope, file, ctx)) is not None:
        this_kind = True  # `Store.get(k)`: a static method, its own or an inherited one
        hit = _method_of(scope, cid, call.name, True)
        if hit is not None:
            return ("Method", hit, {})
        typed = True
    elif not typed:
        bound = call.bound or file.names.get(call.receiver)
        spec = _namespace_of(call, file)
        if spec:
            hits = _visible(call.name, scope, file, (spec, call.name), ("func",))
            if bound[1] == WHOLE:  # `module.exports` may be a class or an instance: only what the module declares
                target = _import_target(spec, file, scope)
                hits = [(k, i) for k, i in hits if target is not None and _in_module(i, target)]
            if hits or bound[1] == NAMESPACE:
                return ("Function", hits[0][1], {}) if len(hits) == 1 else None
        if _from_package(bound, file, scope) or (bound is None and call.receiver in _GLOBAL_OBJECTS):
            return None  # `axios.get(u)`, `JSON.parse(s)`: no project class's instance
    hit = _guess_method(call, scope, typed)
    if hit is not None and (this_kind is None or _is_static_method(scope, hit) == this_kind):
        return ("Method", hit, {})
    return None


def _receiver_class(call, scope: _Scope, file: _File, ctx) -> str | None:
    """The project class the receiver of `Store.get(k)` names, or None for any other value."""
    if call.bound == LOCAL or (call.bound or file.names.get(call.receiver) or LOCAL)[1] == NAMESPACE:
        return None
    return _class_hit(call.receiver, scope, file, ctx, call.bound)


def _namespace_of(call, file: _File) -> str | None:
    """The specifier of the module `x` stands for in `x.f()` / `new x.C()`: `import * as x from "m"` or
    `const x = require("m")`. None when `x` is any other value."""
    spec, exported = call.bound or file.names.get(call.receiver) or LOCAL
    return spec if exported in (NAMESPACE, WHOLE) else None


def _from_package(bound: tuple[str, str] | None, file: _File, scope: _Scope) -> bool:
    """Whether a name is bound to the export of a package outside the project."""
    return bound is not None and bound != LOCAL and _is_package(bound[0], scope)


def _guess_method(call, scope: _Scope, typed: bool) -> str | None:
    """The project's only method of the called name, for a receiver whose class isn't known. None when the
    call passes a number of arguments the method can't take, or -- unless the receiver is known to be a
    project class (`typed`) -- a JS built-in has a method of that name that can take them."""
    if not typed and call.name in _BUILTIN_METHODS and _fits(call.arg_count, _BUILTIN_METHODS[call.name]):
        return None
    scope.looked_up.add(METHOD_REF + call.name)
    hits = scope.method_index.get(call.name)
    if not hits or len(hits) != 1:
        return None
    return hits[0] if _fits(call.arg_count, scope.method_arity.get(hits[0])) else None


def _fits(arg_count: int | None, arity: tuple[int, int] | None) -> bool:
    return arg_count is None or arity is None or arity[0] <= arg_count <= arity[1]


def _params_arity(dialect: str, params) -> tuple[int, int] | None:
    """The (fewest, most) arguments parameters `(name, optional, is_rest)` take. None in JavaScript, where a
    call may pass any number."""
    if dialect != "ts":
        return None
    params = [p for p in params if p[0] != "this"]  # TypeScript's `this` parameter isn't passed
    rest = any(is_rest for _name, _optional, is_rest in params)
    needed = [i + 1 for i, (_name, optional, is_rest) in enumerate(params) if not (optional or is_rest)]
    return (max(needed, default=0), _ANY if rest else len(params))


def _is_static_method(scope: _Scope, mid: str) -> bool:
    """Whether class method `mid` is static -- read from `methods_of_class` (the same keys the incremental seed
    rebuilds from the graph), inverted once per scope."""
    if scope.static_method_ids is None:
        scope.static_method_ids = {m for ms in scope.methods_of_class.values() for (_n, st), m in ms.items() if st}
    return mid in scope.static_method_ids


def _resolve_jsx(call, scope: _Scope, file: _File, ctx=None):
    """`<Card />` -> the function component that name means there (`_visible`), else a class component's `render`
    (React invokes it, as `new X()` targets X's constructor). Resolves only when the functions and
    classes sharing the tag name total EXACTLY one -- a `function Card` next to a `class Card`
    (anywhere in the project) is a coin flip the deep pass cannot correct: SCIP's reference to a
    class component is the class symbol (`Card#`), which the overlay's callable gate skips, so a
    wrong fast edge would survive. A member tag (`<Tabs.Panel>`) names a property of a value, not a
    class method, so the fast pass leaves it to the deep pass rather than guess a same-named method.
    An arrow-const component (`const Card = () => ...`) the name pass can't pin is resolved by the deep
    pass (its location is flagged `is_function_value`, so SCIP's term reference maps to it). A module-scope
    site gets no deep edge (Modules are not deep-pass callers). A class component keeps only its fast edge to
    `render`: SCIP reports the tag as the class symbol (above), so `_emit_calls` flags that edge deep-blind."""
    if call.receiver is not None:
        return None
    local = _ns_lookup(scope, ctx, call.name, ("Function", "Class")) if call.bound is None else None
    if local is not None:  # an enclosing namespace declares the tag: it decides alone
        if len(local) != 1:
            return None
        if local[0][0] == "Function":
            return ("Function", local[0][1], {})
        cid = local[0][1]
    else:
        hits = _visible(call.name, scope, file, call.bound, ("func", "class"))
        if len(hits) != 1:
            return None
        kind, cid = hits[0]
        if kind == "func":
            return ("Function", cid, {})
    if cid is not None:
        render = _method_of(scope, cid, "render", False)
        if render is not None:
            return ("Method", render, {})
    return None


_TYPE_LABELS = ("Class", "Interface", "Enum", "TypeAlias")


def _ctx(mid: str, decl):
    """The namespace context of a declaration: (its Module id, namespace path), or None at top level."""
    return (mid, decl.namespace) if decl.namespace else None


def _ns_prop(decl) -> dict:
    """`namespace` on a namespace member's node (the path, e.g. "Ev.Inner"); top-level nodes carry none.
    Its id embeds the path too, so a node never moves in or out of a namespace and the key can't go stale."""
    return {"namespace": decl.namespace} if decl.namespace else {}


def _ns_lookup(scope: _Scope, ctx, name: str, labels) -> list | None:
    """[(label, id)] of `labels` named `name` in the innermost namespace enclosing `ctx` that declares one
    (walking outward: `A.B`, then `A`), as TS scoping reads a bare name inside a namespace. None when no
    enclosing namespace declares it, or at top level (ctx None): the project-wide tables decide then."""
    if ctx is None:
        return None
    mid, ns = ctx
    while ns:
        hits = [h for h in scope.ns_syms.get((mid, ns, name), ()) if h[0] in labels]
        if hits:
            return hits
        ns = ns.rpartition(".")[0]
    return None


def _type_hit(name: str, scope: _Scope, ctx):
    local = _ns_lookup(scope, ctx, name, _TYPE_LABELS)
    if local is not None:
        return local[0] if len(local) == 1 else None
    return _type_named(name, scope)


def _type_named(name: str, scope: _Scope):
    """The project's only type of that name -> (label, id), else None."""
    scope.looked_up.add(name)
    return scope.type_index.get(name)


def _class_hit(name: str, scope: _Scope, file: _File, ctx, bound) -> str | None:
    if bound is None:
        local = _ns_lookup(scope, ctx, name, ("Class",))
        if local is not None:
            return local[0][1] if len(local) == 1 else None
    hits = _visible(name, scope, file, bound, ("class",))
    return hits[0][1] if len(hits) == 1 else None


def _function_hit(name: str, scope: _Scope, file: _File, ctx, bound) -> str | None:
    if bound is None:
        local = _ns_lookup(scope, ctx, name, ("Function",))
        if local is not None:
            return local[0][1] if len(local) == 1 else None
    hits = _visible(name, scope, file, bound, ("func",))
    return hits[0][1] if len(hits) == 1 else None


def _visible(name: str, scope: _Scope, file: _File, bound, kinds: tuple[str, ...]) -> list[tuple[str, str]]:
    """The project declarations -- (kind, id), each of `kinds` ("func", "class") -- the bare `name` can mean in
    `file`, as JS scoping reads it. `bound` is what it is bound to inside the callable (RawCall.bound).

    - a parameter, a variable or a nested function: none;
    - declared in the file itself: that one (unless `var build = require(..)` assigns the name after it);
    - imported or `require`d: the module's own declaration, else -- a barrel's re-export, or a module the
      resolver can't locate (a tsconfig alias, a workspace package) -- every project declaration of the name.
      A package's export (`_is_package`), or a value the module binds the name to: none;
    - a default import: the declaration the module exports as its default (`_follow_default`);
    - declared nowhere in the file: a global, so only what a plain script declares."""
    def named(n: str) -> list[tuple[str, str]]:
        tables = {"func": scope.func_index, "class": scope.class_index}
        return [(k, i) for k in kinds for i in tables[k].get(n, ())]

    if bound is None:
        bound = file.names.get(name)
        if bound is None or bound == LOCAL:
            own = [(k, i) for k, i in named(name) if _in_module(i, file.mid)]
            if own:
                return own
        if bound is None:
            scope.looked_up.add(GLOBAL_REF + name)
            return [(k, i) for k, i in named(name) if _module_of(i, k, name) in scope.scripts]
    if bound == LOCAL:
        return []
    spec, exported = bound
    target = _import_target(spec, file, scope)
    if target is not None:
        found = _follow_default(target, exported, name, scope)
        if found is None:
            return []
        imported = found[0] == target and spec in file.imported  # an IMPORTS edge leads there (METHOD_REF)
        target, exported, declared = found
        if declared:  # the module's own, so never another one of the name
            if not imported:
                scope.looked_up.add(exported)
            return [(k, i) for k, i in named(exported) if _in_module(i, target)]
    elif exported == DEFAULT and spec.startswith("."):
        return []  # a file that isn't there, or is no TypeScript: the importer's name for it says nothing
    if exported in (DEFAULT, NAMESPACE, WHOLE):
        exported = name  # not known which one it is: most often one of the same name
    hits = named(exported)
    if target is not None:
        own = [(k, i) for k, i in hits if _in_module(i, target)]
        if not imported:
            scope.looked_up |= {exported} if own else {exported, VALUE_REF + exported}
        if own:
            return own
    elif _is_package(spec, scope):
        return []
    scope.looked_up.add(exported)
    return hits if exported not in scope.values.get(target, ()) else []


def declared_keys(files: list[RawFile], proj_id: str) -> set[tuple]:
    """What `files` add to the project-wide tables, as (key, id, ..): `key` as a looked-up name is recorded
    (METHOD_REF), and the rest changes whenever what a lookup of it answers can. Two versions of a file differ in
    the keys whose callers a resync has to look at again (`GraphIndex.declared_keys` reads the graph's)."""
    index = GraphIndex()
    types, functions, classes = defaultdict(list), defaultdict(list), defaultdict(list)
    for rf in files:
        mid = ids.module_id(proj_id, rf.path)
        _index_file(rf, mid, types, functions, defaultdict(list), classes, {}, defaultdict(list), index.scripts,
                    index.values, {}, index.method_arity)
        for c in rf.classes:  # every method: the class's own table keeps one per name
            cid = ids.class_id(mid, ids.qualified(c))
            methods = {ids.method_id(cid, m.name, _param_names(m)): (m.name, bool(m.is_static)) for m in c.methods}
            index.methods += [(cid, name, nid, is_static) for nid, (name, is_static) in methods.items()]
    index.types = [(name, label, nid) for name, hits in types.items() for label, nid in hits]
    index.functions = [(name, nid) for name, hits in functions.items() for nid in hits]
    index.classes = [(name, nid) for name, hits in classes.items() for nid in hits]
    return index.declared_keys()


def _follow_default(mid: str, exported: str, name: str, scope: _Scope) -> tuple[str, str, bool] | None:
    """Where what the module `mid` exports as `exported` comes from, through the modules that pass a default on:
    (Module id, name there, whether that module declares it). None for a default that is no declaration of the
    project's, or that isn't there. A name that no default is behind comes back as it is, as does a default in a
    module the graph has no default exports of (written before they were recorded).
    A wrapper, `export default connect(state)(Card)`, leads to what it wraps only if the importer calls it `Card`
    too: `name`, or `exported` if that names it. The name is the only sign that it stands for `Card`, and isn't a
    hook made from a callback: `export default genStyleHooks("Card", prepareToken)`, imported as `useStyle`."""
    asked = mid, exported, False
    wrapped = GIVEN + (name if exported in (DEFAULT, NAMESPACE, WHOLE) else exported)
    seen: set[tuple[str, str]] = set()
    while (mid, exported) not in seen:
        seen.add((mid, exported))
        defaults = scope.defaults.get(mid)
        if defaults is None:
            return mid, exported, False
        if exported == DEFAULT and DEFAULT not in defaults:
            exported = WHOLE  # a CommonJS module is its own default
            if WHOLE not in defaults:
                return None
        if exported not in defaults:
            return mid, exported, False
        spec, name = defaults[exported]
        if not name:
            spec, name = defaults.get(wrapped, LOCAL)
        if scope.path_of is None:
            scope.path_of = {m: path for path, m in scope.module_by_key.items()}
        path = scope.path_of[mid]
        if not spec:
            # a `.d.ts` only describes the declaration, which is in another file
            return (mid, name, not is_declaration(path)) if name else None
        target = _resolve_import(spec, path, scope.module_by_key)
        if target is None:  # an alias the resolver can't follow leaves the name asked for
            return None if spec.startswith(".") or _is_package(spec, scope) else asked
        mid, exported = target, name
    return None


def _import_target(spec: str, file: _File, scope: _Scope) -> str | None:
    if spec not in file.targets:
        file.targets[spec] = _resolve_import(spec, file.path, scope.module_by_key)
    return file.targets[spec]


def _in_module(node_id: str, mid: str) -> bool:
    return node_id.startswith((mid + ".func.", mid + ".class."))


def _module_of(node_id: str, kind: str, name: str) -> str:
    """The Module id of a top-level function's or class's id (ids.function_id / ids.class_id)."""
    return node_id[:node_id.rfind(f".{kind}.{name}")]


# A first segment no npm package can have, so an alias of the project's own files (`@/ui`, `~/ui`, `#ui`, `$lib/ui`)
_ALIAS_HEADS = ("@/", "~", "#", "$")
# Folders a monorepo keeps its packages in, and those a package keeps its source in
_PACKAGE_PARENTS = frozenset({"packages", "package", "libs", "lib", "apps", "modules", "module", "plugins"})
_SOURCE_DIRS = frozenset({"src", "source", "lib"})


def _is_package(spec: str, scope: _Scope) -> bool:
    """Whether a non-relative specifier names a package outside the project, as far as the module paths tell."""
    if spec not in scope.packages:
        if scope.paths is None:
            root = scope.proj_id + "/module/"
            scope.paths = _ProjectPaths((mid[len(root):] for mid in scope.module_by_key.values()), scope.proj_id)
        scope.packages[spec] = not spec.startswith(".") and not scope.paths.may_name(spec)
    return scope.packages[spec]


def _value_names(rf: RawFile) -> list[str] | None:
    """The module-level names of `rf` bound to a value that is no graph node: `const build = makeBuilder()`."""
    return sorted(name for name, bound in rf.names.items() if bound == LOCAL) or None


def stored_defaults(rf: RawFile) -> list[str]:
    """`rf.default_exports` as its Module node keeps it; `read_defaults` reads it back."""
    return sorted("\x1f".join((exported, *value)) for exported, value in rf.default_exports.items())


def read_defaults(stored: list[str]) -> dict[str, tuple[str, str]]:
    return {exported: (spec, name) for exported, spec, name in (entry.split("\x1f", 2) for entry in stored)}


def default_importers(importers, changed: set[str], proj_id: str) -> set[str]:
    """The Module ids among `importers` -- (id, path, `_import_specs`, `_default_exports`) -- that import a module
    in `changed`, whose default is another now, or one that passes its default on."""
    module_by_key = {_np(path): mid for mid, path, _specs, _defaults in importers}
    importers_of: dict[str, set[str]] = defaultdict(set)
    passes_on = {mid: [spec for spec, _name in read_defaults(defaults or ()).values() if spec]
                 for mid, _path, _specs, defaults in importers}
    for mid, path, specs, _defaults in importers:
        for spec in specs or ():
            target = _resolve_import(spec, path, module_by_key)
            if target is not None:
                importers_of[target].add(mid)
    out: set[str] = set()
    todo = list(changed)
    while todo:
        for mid in importers_of.pop(todo.pop(), ()):
            out.add(mid)
            if passes_on[mid]:
                todo.append(mid)
    return out


def _import_specs(rf: RawFile) -> list[str] | None:
    """The specifiers `rf` imports or requires, but for those only an alias of the project can have, sorted."""
    calls = [*rf.module_calls, *(c for f in rf.functions for c in f.calls),
             *(c for cl in rf.classes for m in cl.methods for c in m.calls)]
    specs = {imp.module for imp in rf.imports} | {spec for spec, _name in rf.names.values()}
    specs |= {c.bound[0] for c in calls if c.bound} | {spec for spec, _name in rf.default_exports.values()}
    return sorted(spec for spec in specs if spec and not spec.startswith(_ALIAS_HEADS)) or None


def relinked_importers(importers, before: set[str], after: set[str], proj_id: str) -> set[str]:
    """The Module ids among `importers` -- (id, path, `_import_specs`) -- with an import that means something
    else once the project's module paths go from `before` to `after`: a relative path that leads to another
    module (`./b` to a new `b.ts` rather than `b.js`) or to none, or a package that turns into one of the
    project's own (or stops being one)."""
    old_paths, new_paths = {_np(p) for p in before}, {_np(p) for p in after}
    old, new = _ProjectPaths(before, proj_id), _ProjectPaths(after, proj_id)
    flips: dict[str, bool] = {}

    def flipped(spec: str) -> bool:
        if spec not in flips:
            flips[spec] = old.may_name(spec) != new.may_name(spec)
        return flips[spec]

    def moved(spec: str, path: str) -> bool:
        for candidate in _import_candidates(spec, path):
            if candidate in old_paths or candidate in new_paths:  # the first that exists is the module
                return (candidate in old_paths) != (candidate in new_paths)
        return False

    return {mid for mid, path, specs in importers
            if any(moved(s, path) if s.startswith(".") else flipped(s) for s in specs)}


class _ProjectPaths:
    """Which non-relative import specifiers can stand for a file of the project, judged by the module paths
    alone (the ingest reads no tsconfig.json or package.json, and a resync isn't told when they change)."""

    def __init__(self, paths, proj_id: str):
        self._proj_id = proj_id
        self._packages: set[str] = set()  # the folders that look like a workspace package
        self._by_pair: dict[tuple[str, str], list[str]] = defaultdict(list)  # two segments in a row -> the paths
        for path in paths:
            parts = posixpath.splitext(path)[0].split("/")
            for i, pair in enumerate(zip(parts, parts[1:], strict=False)):
                self._by_pair[pair].append(f"/{'/'.join(parts)}/")
                if pair[0] in _PACKAGE_PARENTS and i + 2 < len(parts):
                    self._packages.add(pair[1])
                if pair[1] in _SOURCE_DIRS and i + 2 < len(parts):
                    self._packages.add(pair[0])

    def may_name(self, spec: str) -> bool:
        """- an alias head no package can have (`@/ui`);
        - the project itself (its own name), as its tests and docs import it;
        - at least two segments of the specifier in a row in a path (`@components/Button` -> `src/components/
          Button.tsx`, `app/util` -> `src/app/util/index.ts`);
        - a workspace package: a folder with the package's name that holds a package (`packages/ui/..`,
          `ui/src/..`). `@mantine/hooks` is not `src/hooks/useX.ts`."""
        if spec.startswith(_ALIAS_HEADS):
            return True
        parts = spec.split("/")
        package = parts[:2] if spec.startswith("@") else parts[:1]
        if package[-1] in self._packages or self._proj_id in (
                ids.project_id("/".join(package)), ids.project_id(package[-1])):
            return True
        parts[0] = parts[0].lstrip("@")
        return len(parts) > 1 and any(
            f"/{'/'.join(parts)}/" in path for path in self._by_pair.get((parts[0], parts[1]), ()))


def _file_of(rf, mid: str) -> _File:
    return _File(rf.path, mid, rf.names, frozenset(imp.module for imp in rf.imports))


def _receiver_types(callable_obj, enclosing_class: str | None, base_id: str | None = None) -> dict[str, str]:
    """Map a receiver simple name to its bare declared type: each parameter by its first type
    ref, plus `this` -> the enclosing class (methods only). `super` maps to the base Class's ID, not a
    name: _resolve_type already found it through the file's imports."""
    out: dict[str, str] = {}
    if enclosing_class is not None:
        out["this"] = enclosing_class
    if base_id is not None:
        out["super"] = base_id
    for p in callable_obj.params:
        if p.name and p.type_refs:
            out[p.name] = p.type_refs[0]
    return out


_TYPE_ID_MAKERS = {"Class": ids.class_id, "Interface": ids.interface_id, "TypeAlias": ids.type_alias_id}


def _resolve_type(name: str, rf, mid: str, scope: _Scope, labels=("Class", "Interface"), ctx=None):
    """A type name as written in `rf` -> (label, id): inside a namespace, the type of that name declared in
    the innermost enclosing namespace that has one (`_ns_lookup`, as `_type_hit` scopes it); else the type
    of that name declared at the top level of this file, else
    the one this file imports under that name (by its exported name: `{ Real as Base }` -> `Real`), else
    the project's only type of that name -- except for an aliased import the resolver can't follow (a
    package), whose binding is no project type. The by-name fallback alone misses every common base name
    (`extends Disposable` when several modules declare a `Disposable`). `labels` is the probe order:
    `implements` wants the Interface of a merged `class X` + `interface X`, `extends` the Class."""
    local = _ns_lookup(scope, ctx, name, labels)
    if local is not None:
        for label in labels:  # probe order picks within a merged `class X` + `interface X`
            hits = [h for h in local if h[0] == label]
            if hits:
                return hits[0] if len(hits) == 1 else None
        return None
    probes = [(mid, name)]
    fallback: str | None = name
    binding = rf.names.get(name)
    for imp in rf.imports:
        if name in imp.names and imp.kind in ("named", "default"):
            exported = getattr(imp, "renamed", {}).get(name, name)
            target = _resolve_import(imp.module, rf.path, scope.module_by_key)
            if target is not None:
                found = _follow_default(target, DEFAULT if binding == (imp.module, DEFAULT) else exported, name, scope)
                if found is None:
                    fallback = None
                    continue
                imported = found[0] == target  # else no IMPORTS edge leads there (METHOD_REF)
                target, exported, declared = found
                exported = name if exported in (DEFAULT, WHOLE) else exported
                probes.append((target, exported))
                fallback = exported
                if declared:  # the module's own, so never another one of the name
                    fallback = None
                    labels = (*labels, "TypeAlias")
                    if not imported:
                        scope.looked_up.add(exported)
            elif exported != name or _is_package(imp.module, scope):
                # `{ Base } from "pkg"`, or `{ Real as Base }` from a path the resolver can't follow: the
                # binding is that module's, so neither a project `Real` nor a project `Base` is it -- no edge.
                fallback = None
    for m, nm in probes:
        for label in labels:
            tid = _TYPE_ID_MAKERS[label](m, nm)
            if scope.type_ids.get(tid) == label:
                return (label, tid)
    return _type_named(fallback, scope) if fallback is not None else None


# -- module resolution --------------------------------------------------------------------

# TS/Node resolution order for an extensionless relative specifier: try the path with each
# source extension, then as a directory with an index file. `.d.ts` sits alongside `.ts`.
_RESOLVE_EXTS = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs")  # TS never omits .mts/.cts
# ESM-style TS imports name the EMITTED file (`import { X } from './x.js'` for x.ts) -- TS maps the JS
# extension back to its source extensions (in TypeScript's own probe order), so must we.
_JS_TO_TS = {".js": (".ts", ".tsx", ".d.ts"), ".jsx": (".tsx", ".d.ts"),
             ".mjs": (".mts", ".d.mts"), ".cjs": (".cts", ".d.cts")}


def _resolve_import(specifier: str, from_path: str, module_by_key: dict[str, str]) -> str | None:
    """Resolve a relative import specifier to a project Module id, or None for a bare/package
    specifier (`react`, `lodash`) or an unresolved path. Bare specifiers are external -- the
    front-end tier's value is the *intra*-project module graph, so we don't invent nodes for
    node_modules."""
    if not specifier.startswith("."):
        return None
    for candidate in _import_candidates(specifier, from_path):
        hit = module_by_key.get(candidate)
        if hit is not None:
            return hit
    return None


def _import_candidates(specifier: str, from_path: str):
    """The paths a relative specifier can stand for, the preferred one first."""
    target = _np(posixpath.join(posixpath.dirname(_np(from_path)), specifier))
    # exact (specifier already carried an extension), then extension probes, then index files
    stem, ext = posixpath.splitext(target)
    yield target
    yield from (stem + e for e in _JS_TO_TS.get(ext, ()))
    yield from (target + e for e in _RESOLVE_EXTS)
    yield from (_np(posixpath.join(target, "index" + e)) for e in _RESOLVE_EXTS)


# -- helpers ------------------------------------------------------------------------------

def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _np(path: str) -> str:
    return posixpath.normpath(path.replace("\\", "/"))


def _loc(file_path: str, line_start: int, line_end: int) -> dict:
    return {"file_path": _norm(file_path), "line_start": line_start, "line_end": line_end}


def _param_names(callable_obj) -> list[str]:
    return [p.name or f"arg{p.position}" for p in callable_obj.params]


def _signature(name: str, callable_obj) -> str:
    parts = []
    for p in callable_obj.params:
        pre = "..." if p.is_rest else ""
        nm = (p.name or f"arg{p.position}") + ("?" if p.optional and not p.is_rest else "")
        parts.append((pre + nm + (": " + p.type if p.type else "")).strip())
    sig = f"{name}({', '.join(parts)})"
    return sig + (": " + callable_obj.return_type if callable_obj.return_type else "")


def _dedup(seq) -> list[str]:
    seen: set[str] = set()
    return [x for x in seq if not (x in seen or seen.add(x))]
