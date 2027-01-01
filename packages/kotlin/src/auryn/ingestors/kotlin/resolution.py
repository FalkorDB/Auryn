"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file decisions a single file can't -- materializing the package tier, emitting top-level
`Function`s/property `Field`s, resolving EXTENDS/IMPLEMENTS and parameter/return/field type
references to project types, and best-effort call resolution.

Adapted from the Java ingestor's resolution (Kotlin is its JVM sibling), with Kotlin's additions:
top-level `fun`s become `Function`s owned by the Package/Project (HAS_FUNCTION, as in the Rust
ingestor) and are candidates for a bare call; top-level `val`/`var`s become package/project-scoped
`Field`s; and, since Kotlin has no `new`, a receiver-less call whose name is a project type is
resolved as that type's constructor. A call follows the file's imports (a name a library import gives
is never a project namesake) and reaches only an overload that takes its number of arguments, defaults
and `vararg` counted; argument types aren't compared. EXTENDS vs IMPLEMENTS needs no naming heuristic because the
parser already split the single `superclass` (the delegation specifier written `Base()`) from the
`interfaces` list (bare specifiers).

Name-based only -- this is the fast tree-sitter engine, so every CALLS edge is stamped
`resolution="name"` (external placeholders get `resolution="external"`). A future deep Kotlin
compiler / kotlin-language-server pass would re-emit the same node ids with a stronger provenance
(the two-phase model). Ambiguous or unresolved references produce no edge rather than a wrong
guess -- the same trade-off as the Java/Rust/C# ingestors."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Generator, Iterable, Iterator
from dataclasses import dataclass
from itertools import takewhile
from typing import NamedTuple

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.kotlin import ids, kotlinmod
from auryn.ingestors.kotlin.raw_model import RawCall, RawFile, RawFunction, RawType

# `(A) -> B`, `suspend () -> Unit`, `@A () -> Unit`, `T.() -> Unit`, but not `Map<K, () -> Unit>`: a value a call can invoke.
_FUNCTION_TYPE_RE = re.compile(r"(?:@[\w.]+(?:\([^()]*\))?\s+)*(?:suspend\s+)?(?:[\w.]+(?:<[^()]*>)?\.)?\(.*->")
# the packages every Kotlin file imports: `kotlin.collections.List` is `List`
_KOTLIN_PREFIX_RE = re.compile(r"(?<![\w.])kotlin\.(?:(?:annotation|collections|comparisons|io|ranges|sequences|text)\.)?(?=[A-Z])")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TYPE_ARGUMENTS_RE = re.compile(r"<(?:[^<>]|(?<=-)>)*>")
_ANNOTATION_RE = re.compile(r"@[\w.]+(?:\((?:[^()]|\([^()]*\))*\))?")
# Tokens that appear in type text but never name a project type (Kotlin variance/keywords). A name
# that isn't a project type simply won't be in the type_index, so this is only a fast skip.
_NON_TYPE_TOKENS = frozenset({"out", "in", "reified", "vararg", "dynamic"})

# Kotlin auto-imports these (never written as an `import`), so a call on one can still be classified
# and keyed by its real fully-qualified name even without an import. Not exhaustive -- the surface
# that shows up as a call receiver / constructor target in practice.
_KOTLIN_BUILTINS = {
    "String": "kotlin.String", "Int": "kotlin.Int", "Long": "kotlin.Long", "Short": "kotlin.Short",
    "Byte": "kotlin.Byte", "Char": "kotlin.Char", "Boolean": "kotlin.Boolean", "Float": "kotlin.Float",
    "Double": "kotlin.Double", "Any": "kotlin.Any", "Unit": "kotlin.Unit", "Nothing": "kotlin.Nothing",
    "Number": "kotlin.Number", "Array": "kotlin.Array", "Pair": "kotlin.Pair", "Triple": "kotlin.Triple",
    "List": "kotlin.collections.List", "MutableList": "kotlin.collections.MutableList",
    "Map": "kotlin.collections.Map", "MutableMap": "kotlin.collections.MutableMap",
    "Set": "kotlin.collections.Set", "MutableSet": "kotlin.collections.MutableSet",
    "Collection": "kotlin.collections.Collection", "Iterable": "kotlin.collections.Iterable",
    "Sequence": "kotlin.sequences.Sequence", "Throwable": "kotlin.Throwable",
    "Exception": "kotlin.Exception", "RuntimeException": "kotlin.RuntimeException",
}


def _origin(fqcn: str) -> str:
    """Coarse provenance for a placeholder's callee (ADR 0004 §4): a Kotlin/JDK stdlib symbol
    (never upgraded by a future ingest) vs an `external` one (a candidate a sibling repo defines)."""
    return "stdlib" if fqcn.startswith(("kotlin.", "kotlinx.", "java.", "javax.", "jdk.")) else "external"


@dataclass
class _Extern:
    """A callee the resolver could NAME but that is not defined in this ingest -- a Kotlin/JDK
    stdlib or other-repo callable. Becomes a placeholder Method keyed by its cross-repo linkage."""
    linkage: str          # extern://kotlin/<qualified> -- the placeholder id AND its linkage_key
    name: str             # the callee's simple name
    qualified: str        # <owner fqcn>#<member>, as a consumer would name it
    origin: str           # "stdlib" | "external"
    receiver_type: str | None  # the receiver's simple type name, when known (kept on the edge)


@dataclass
class _Entry:
    type_id: str
    kind: str  # "Class" | "Interface" | "Enum"
    name: str
    package: str
    raw_type: RawType
    file_id: str
    parent_type_id: str | None
    scope_id: str
    scope_label: str | None  # "Package" | "Module" (top-level only; None if nested)
    module: str = ""  # the declaring file's Maven/Gradle module -- biases same-module resolution


@dataclass
class _Callable:
    id: str
    label: str  # "Function" (top-level) | "Method" (member / constructor)
    owner_type_id: str | None  # method's owning type id; None for a top-level function
    owner_kind: str | None     # method's owning type kind (HAS_METHOD source label); None otherwise
    scope_id: str              # for a function: its module/package scope; for a method: same
    scope_label: str | None    # "Package" | "Module" for a function's HAS_FUNCTION source
    package: str
    file_id: str
    raw: RawFunction
    owner_fqcn: str | None  # owning type's fqcn (method) -- the linkage-key owner; None for a function
    module: str = ""  # the declaring file's Maven/Gradle module -- biases same-module resolution


class _Candidate(NamedTuple):
    """One project function, method or constructor a call of its name can bind to."""
    owner_id: str  # the owning type's id; a top-level function's scope id
    id: str
    package: str
    module: str
    raw: RawFunction
    required: int | None  # parameters a call can't leave out; None = not known


def _spelled(type_text: str | None) -> str:
    """A type as written, without the spaces and the default-import package (`kotlin.`,
    `kotlin.collections.`, ...) that don't change what it means."""
    return "".join(_KOTLIN_PREFIX_RE.sub("", type_text or "").split())


def _same_signature(m: RawFunction, declared: list[RawFunction], generics: Iterable[str] = ()) -> list[RawFunction]:
    """The functions of `declared` that `m` can override or be the `actual` of: its name and its parameter
    types (_spelled), where one that mentions a type variable of the base (`generics`) matches any. An
    exact match comes first: then a generic one is another overload's."""
    shaped = [d for d in declared if d.name == m.name and d.kind == m.kind and len(d.parameters) == len(m.parameters)]
    exact = [d for d in shaped if all(_spelled(theirs.type) == _spelled(ours.type)
                                      for theirs, ours in zip(d.parameters, m.parameters))]
    return exact or [d for d in shaped
                     if all(_spelled(theirs.type) == _spelled(ours.type) or not set(generics).isdisjoint(_referenced_names(theirs.type))
                            for theirs, ours in zip(d.parameters, m.parameters))]


# A lookup of _Defaults that asks for others as it goes: it yields `(m, owner)` for the defaults the
# nearest declarations of `m` above `owner` have, is sent them, and returns its own answer (_Defaults._run).
_Steps = Generator[tuple[RawFunction, _Entry], list[bool] | None, list[bool] | None]


class _Defaults:
    """Which parameters have a default value. An `override` or an `actual` can't restate the ones its
    base or `expect` declaration gives, so they are read there when the project has it."""

    def __init__(self, raw_files: list[RawFile], type_index: dict[str, list[_Entry]]) -> None:
        self._type_index = type_index
        self._keys: dict[int, tuple[str, ...]] = {}  # id(RawType) -> its package and enclosing type names
        self._above: dict[tuple, list[bool] | None] = {}  # _look_above's answers, by type and signature
        # what the `expect` type of that key declares; under the package alone, the `expect` functions
        self._expected: dict[tuple[str, ...], list[RawFunction]] = defaultdict(list)
        for rf in raw_files:
            self._expected[(rf.package,)] += [f for f in rf.functions if "expect" in f.modifiers]
            for rt in rf.types:
                self._add(rt, (rf.package, rt.name), "expect" in rt.modifiers)

    def _add(self, rt: RawType, key: tuple[str, ...], expected: bool) -> None:
        self._keys[id(rt)] = key
        if expected:
            self._expected[key] += rt.methods
        for nested in rt.nested_types:  # only the outermost type of an `expect` one says so
            self._add(nested, (*key, nested.name), expected)

    def required(self, m: RawFunction, owner: _Entry | None, package: str) -> int | None:
        """How many arguments a call of `m` must pass; None when the declaration that would say isn't in
        the project."""
        inherited = self._run(self._inherited(m, owner, package))
        if inherited is None:
            return None
        return sum(not (p.is_vararg or p.has_default or d) for p, d in zip(m.parameters, inherited))

    def _run(self, steps: _Steps) -> list[bool] | None:
        """Runs `steps` to its answer, looking up each `(m, owner)` it asks for as _look_above would
        answer it: once per type and signature, a cycle back to one still being looked up finds None.
        An explicit stack, not recursion: a hierarchy thousands of levels deep is walked as well."""
        stack: list[tuple[tuple | None, _Steps]] = [(None, steps)]
        answer: list[bool] | None = None
        while True:
            key, top = stack[-1]
            try:
                m, owner = top.send(answer)
            except StopIteration as done:
                stack.pop()
                answer = done.value
                if key is not None:
                    self._above[key] = answer
                if not stack:
                    return answer
                continue
            key = (id(owner.raw_type), m.name, tuple(p.type for p in m.parameters))
            if key in self._above:
                answer = self._above[key]
            else:
                self._above[key] = None  # what a cycle back here finds
                stack.append((key, self._look_above(m, owner)))
                answer = None

    def _inherited(self, m: RawFunction, owner: _Entry | None, package: str) -> _Steps:
        """For each parameter of `m`, whether the declarations it overrides or is the `actual` of give it
        a default; None when one of them isn't in the project."""
        out = [False] * len(m.parameters)
        overrides = "override" in m.modifiers and owner is not None
        if "actual" in m.modifiers or (m.kind == "CONSTRUCTOR" and owner is not None and "actual" in owner.raw_type.modifiers):
            expected = self._expected.get((package,) if owner is None else self._keys[id(owner.raw_type)])
            matches = _same_signature(m, expected or [])
            if matches:
                out = _merge_defaults(out, matches)
            elif not expected or (m.kind != "CONSTRUCTOR" and not overrides):
                return None  # (an unmatched constructor is one the `expect` class doesn't have: its own defaults)
        if overrides:
            bases = yield m, owner  # the defaults the nearest declarations of `m` above `owner` have
            if bases is None:
                return None
            out = [a or b for a, b in zip(out, bases)]
        return out

    def _look_above(self, m: RawFunction, owner: _Entry) -> _Steps:
        """The defaults the nearest declarations of `m` above `owner` have; None when there is none in the
        project, or it overrides one that isn't. Looked up once per type, however many paths lead to it."""
        out: list[bool] | None = None
        for name, arity in _base_refs(owner.raw_type):
            base = _resolve_target(name, self._type_index, owner.package, owner.module, arity=arity)
            if base is None or base.type_id == owner.type_id:
                continue
            matches = _same_signature(m, base.raw_type.methods, base.raw_type.type_parameters)
            if not matches:
                found = yield m, base
                if found is None:
                    continue  # this supertype doesn't declare it: another one does
            else:
                found = _merge_defaults([False] * len(m.parameters), matches)
                for match in matches:
                    above = yield from self._inherited(match, base, base.package)
                    if above is None:
                        return None
                    found = [a or b for a, b in zip(found, above)]
            out = [a or b for a, b in zip(out or found, found)]
        return out


def _merge_defaults(out: list[bool], declared: list[RawFunction]) -> list[bool]:
    return [d or any(f.parameters[i].has_default for f in declared) for i, d in enumerate(out)]


@dataclass
class _Project:
    """What a call can be resolved against: the project's callables and types by simple name."""
    type_index: dict[str, list[_Entry]]
    method_index: dict[str, list[_Candidate]]
    function_index: dict[str, list[_Candidate]]
    type_by_id: dict[str, _Entry]
    packages: frozenset[str]  # every package a project file declares


def resolve(raw_files: list[RawFile], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    file_ids: dict[str, str] = {}
    imports_by_file: dict[str, dict[str, str]] = {}  # file_id -> {simple type name -> fqcn}
    modules_by_path: dict[str, str] = {}  # rf.path -> Maven/Gradle module ("" for a root-level file)
    modules_seen: set[str] = set()
    module_packages: set[tuple[str, str]] = set()  # (module, package): package prefix chains per module
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        file_ids[rf.path] = fid
        imports_by_file[fid] = _import_index(rf)
        module = kotlinmod.module_for_path(rf.path)
        modules_by_path[rf.path] = module
        modules_seen.add(module)
        yield GraphNode("File", {"id": fid}, {"name": _basename(rf.path), "path": _norm(rf.path)})
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": fid})
        if rf.package:
            module_packages.add((module, rf.package))
    yield from _emit_modules(modules_seen, project_id)
    yield from _emit_packages(module_packages, project_id)

    entries: list[_Entry] = []
    for rf in raw_files:
        module = modules_by_path[rf.path]
        scope_root = _scope_root(project_id, module)
        for rt in rf.types:
            _flatten(rt, file_ids[rf.path], scope_root, None, rf.package, entries, module)

    # top-level functions/properties, keyed by their module/package scope.
    top_funcs: list[tuple[str, str, RawFunction, str, str, str]] = []  # (scope_id, scope_label, fn, file_id, package, module)
    top_props: list[tuple[str, str, object, str, str]] = []            # (scope_id, scope_label, RawField, package, module)
    for rf in raw_files:
        module = modules_by_path[rf.path]
        scope_id, scope_label = _top_scope(project_id, module, rf.package)
        for fn in rf.functions:
            top_funcs.append((scope_id, scope_label, fn, file_ids[rf.path], rf.package, module))
        for pr in rf.properties:
            top_props.append((scope_id, scope_label, pr, rf.package, module))

    type_index: dict[str, list[_Entry]] = defaultdict(list)
    for e in entries:
        type_index[e.name].append(e)
    type_by_id = {e.type_id: e for e in entries}
    type_fields = {e.type_id: {f.name: f.type for f in e.raw_type.fields if f.type} for e in entries}

    callables: list[_Callable] = []
    method_index: dict[str, list[_Candidate]] = defaultdict(list)
    function_index: dict[str, list[_Candidate]] = defaultdict(list)
    defaults = _Defaults(raw_files, type_index)

    for e in entries:
        for m in e.raw_type.methods:
            mid = _method_id(e.type_id, m)
            callables.append(_Callable(mid, "Method", e.type_id, e.kind, e.scope_id, None, e.package,
                                       e.file_id, m, _qualified_name(e, type_by_id), module=e.module))
            method_index[m.name].append(_Candidate(e.type_id, mid, e.package, e.module, m,
                                                   defaults.required(m, e, e.package)))
    for scope_id, scope_label, fn, fid, package, module in top_funcs:
        fnid = ids.function_id(scope_id, fn.name, [p.type for p in fn.parameters])
        callables.append(_Callable(fnid, "Function", None, None, scope_id, scope_label, package, fid, fn, None, module=module))
        function_index[fn.name].append(_Candidate(scope_id, fnid, package, module, fn,
                                                    defaults.required(fn, None, package)))

    # Pass 1: nodes + structural edges (so pass 2's cross-refs always have a landing node).
    for e in entries:
        yield from _emit_type_and_members(e)
    for cal in callables:
        yield from _emit_callable(cal, _real_linkage(cal))
    for scope_id, scope_label, pr, package, module in top_props:
        yield from _emit_top_property(scope_id, scope_label, pr)

    # Pass 2: cross-references. `emitted_externs` dedups placeholder nodes across the whole pass so N
    # callers of one stdlib/other-repo callable MERGE onto a single node (ADR 0004).
    emitted_externs: set[str] = set()
    project = _Project(type_index, method_index, function_index, type_by_id,
                       frozenset(rf.package for rf in raw_files if rf.package))
    # A callable id several files define (a same-package top-level `fun main()` in two files, a repeated type)
    # merges all definers' CALLS onto one edge, and a line means nothing without its file: no `lines` then.
    conflated = {i for i, n in Counter(c.id for c in callables).items() if n > 1}
    for e in entries:
        yield from _emit_hierarchy(e, type_index)
        for f in e.raw_type.fields:
            yield from _depends_on("Field", ids.field_id(e.type_id, f.name), [f.type], type_index,
                                   e.package, e.module, e.type_id)
    for cal in callables:
        member_types: dict[str, str] = {}
        if cal.owner_type_id:
            member_types.update(type_fields.get(cal.owner_type_id, {}))
        member_types.update({p.name: p.type for p in cal.raw.parameters if p.type})
        yield from _emit_calls(cal, member_types, imports_by_file.get(cal.file_id, {}),
                               project, emitted_externs, cal.id not in conflated)
        type_texts = [cal.raw.return_type, *(p.type for p in cal.raw.parameters)]
        yield from _depends_on(cal.label, cal.id, type_texts, type_index, cal.package, cal.module, cal.owner_type_id)
    for scope_id, scope_label, pr, package, module in top_props:
        yield from _depends_on("Field", ids.field_id(scope_id, pr.name), [pr.type], type_index, package, module, None)


# -- modules & packages --------------------------------------------------------------------

def _scope_root(project_id: str, module: str) -> str:
    """The id a file's packages/types nest under: the Module node for a real Maven/Gradle subproject,
    or the Project itself for a root-level file (`module == ""`). Keeping root files Project-scoped
    means a root file and a subproject literally named after the project never collapse to one id, and
    the Module tier appears only when there genuinely are subprojects."""
    return ids.module_id(project_id, module) if module else project_id


def _emit_modules(modules: set[str], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    """Materialize the Maven/Gradle module tier: Project -[:HAS_MODULE]-> Module, one per subproject
    (path-derived, see kotlinmod). The module is the scope root the package tier nests under, so two
    modules' identically-named packages/types stay distinct. Root-level files (`module == ""`) get NO
    Module node -- they hang off the Project directly (see _scope_root). A Kotlin module carries NO
    linkage_key: a consumer imports by FQCN, not module name, so the module heals nothing (cross-repo
    linkage stays FQCN-based). Kotlin has no delta-sync, so (unlike Java) no File-DEFINES-Module
    provenance is emitted -- the whole subgraph is rebuilt each ingest."""
    for module in sorted(modules):
        if not module:
            continue  # root-level file -> Project-scoped, no Module node
        mid = ids.module_id(project_id, module)
        yield GraphNode("Module", {"id": mid}, {"name": module})
        yield GraphEdge("HAS_MODULE", "Project", {"id": project_id}, "Module", {"id": mid})


def _emit_packages(module_packages: set[tuple[str, str]], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    """Materialize every prefix of every declared package as a Package node (as Java does), nested
    under its scope root: the first segment hangs off the file's Module (a subproject) or the Project
    (a root-level file) via HAS_PACKAGE, deeper segments chain via HAS_SUBPACKAGE -- all keyed under
    that scope root so two modules' `com.acme` stay distinct."""
    emitted: set[str] = set()
    for module, package in module_packages:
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
            parent_id, parent_label, parent_rel = pid, "Package", "HAS_SUBPACKAGE"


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


def _top_scope(project_id: str, module: str, package: str) -> tuple[str, str]:
    scope_root = _scope_root(project_id, module)
    if package:
        return ids.package_id(scope_root, package), "Package"
    return scope_root, ("Module" if module else "Project")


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
    if rt.kind == "Class":
        props.update(
            is_abstract="abstract" in rt.modifiers, is_open="open" in rt.modifiers,
            is_sealed="sealed" in rt.modifiers, is_data=rt.is_data, is_object=rt.is_object,
            is_companion=rt.is_companion,
        )
    return props


_KIND_BY_SLUG = {"class": "Class", "interface": "Interface", "enum": "Enum"}


def _parent_kind(e: _Entry) -> str:
    tail = e.parent_type_id.rsplit(".", 2)[-2] if e.parent_type_id else "class"
    return _KIND_BY_SLUG.get(tail, "Class")


def _emit_type_and_members(e: _Entry) -> Iterator[GraphNode | GraphEdge]:
    yield GraphNode(e.kind, {"id": e.type_id}, _type_properties(e.raw_type))
    if e.parent_type_id is not None:
        yield GraphEdge("HAS_NESTED_TYPE", _parent_kind(e), {"id": e.parent_type_id}, e.kind, {"id": e.type_id})
    else:
        yield GraphEdge("HAS_TYPE", e.scope_label, {"id": e.scope_id}, e.kind, {"id": e.type_id})
    yield GraphEdge("DEFINED_IN", e.kind, {"id": e.type_id}, "File", {"id": e.file_id})

    for f in e.raw_type.fields:
        yield from _emit_field(e.type_id, e.kind, f)
    for member in e.raw_type.enum_members:
        mid = ids.enum_member_id(e.type_id, member.name)
        yield GraphNode("EnumMember", {"id": mid}, {"name": member.name, "arguments": member.arguments})
        yield GraphEdge("HAS_ENUM_MEMBER", "Enum", {"id": e.type_id}, "EnumMember", {"id": mid})


def _method_id(type_id: str, m: RawFunction) -> str:
    return ids.method_id(type_id, m.name, [p.type for p in m.parameters])


def _emit_callable(cal: _Callable, linkage: str | None) -> Iterator[GraphNode | GraphEdge]:
    fn = cal.raw
    props = {
        "name": fn.name,
        "accessibility": fn.accessibility,
        "modifiers": list(fn.modifiers),
        "is_abstract": "abstract" in fn.modifiers,
        "is_open": "open" in fn.modifiers,
        "is_override": "override" in fn.modifiers,
        "is_suspend": "suspend" in fn.modifiers,
        "return_type": fn.return_type,
        "annotations": [a.name for a in fn.annotations],
        "source": fn.source,
        "doc": fn.doc,
        "line_start": fn.line_start,
        "line_end": fn.line_end,
    }
    if linkage is not None:  # ADR 0004: an externally-visible callable carries a cross-repo key
        props["linkage_key"] = linkage
    if cal.label == "Method":
        props["kind"] = fn.kind  # "ORDINARY" | "CONSTRUCTOR"
        yield GraphNode("Method", {"id": cal.id}, props)
        yield GraphEdge("HAS_METHOD", cal.owner_kind, {"id": cal.owner_type_id}, "Method", {"id": cal.id})
    else:
        yield GraphNode("Function", {"id": cal.id}, props)
        yield GraphEdge("HAS_FUNCTION", cal.scope_label, {"id": cal.scope_id}, "Function", {"id": cal.id})
        yield GraphEdge("DEFINED_IN", "Function", {"id": cal.id}, "File", {"id": cal.file_id})
    for i, p in enumerate(fn.parameters):
        yield from _emit_parameter(cal.id, cal.label, p, i)


def _emit_parameter(parent_id: str, parent_label: str, param, position: int) -> Iterator[GraphNode | GraphEdge]:
    pid = ids.parameter_id(parent_id, position, param.name)
    yield GraphNode("Parameter", {"id": pid}, {
        "name": param.name, "type": param.type, "position": param.position,
        "is_vararg": param.is_vararg, "has_default": param.has_default,
    })
    yield GraphEdge("HAS_PARAMETER", parent_label, {"id": parent_id}, "Parameter", {"id": pid})


def _emit_field(owner_id: str, owner_label: str, f) -> Iterator[GraphNode | GraphEdge]:
    fid = ids.field_id(owner_id, f.name)
    yield GraphNode("Field", {"id": fid}, {
        "name": f.name, "type": f.type, "accessibility": f.accessibility,
        "is_mutable": f.is_mutable, "annotations": [a.name for a in f.annotations],
        "line_start": f.line_start, "line_end": f.line_end,
    })
    yield GraphEdge("HAS_FIELD", owner_label, {"id": owner_id}, "Field", {"id": fid})


def _emit_top_property(scope_id: str, scope_label: str, f) -> Iterator[GraphNode | GraphEdge]:
    yield from _emit_field(scope_id, scope_label, f)


# -- pass 2: hierarchy, type references, calls ---------------------------------------------

def _mask_noncode(text: str) -> str:
    """Blank out quoted literals and // or /* */ comments (keeping offsets) so delimiters inside
    them are ignored."""
    out = list(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in ('"', "'"):
            if text.startswith('"""', i):
                out[i:i + 3] = "   "
                i += 3
                while i < len(text):
                    if text.startswith('"""', i):
                        out[i:i + 3] = "   "
                        i += 3
                        break
                    out[i] = " "
                    i += 1
                continue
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
        elif text.startswith("//", i):
            while i < len(text) and text[i] not in "\r\n":
                out[i] = " "
                i += 1
        elif text.startswith("/*", i):
            depth = 1
            out[i] = out[i + 1] = " "
            i += 2
            while i < len(text) and depth:
                if text.startswith("/*", i):
                    depth += 1
                    out[i] = out[i + 1] = " "
                    i += 2
                elif text.startswith("*/", i):
                    depth -= 1
                    out[i] = out[i + 1] = " "
                    i += 2
                else:
                    out[i] = " "
                    i += 1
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
    structural = _mask_noncode(text)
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
    """A project type's generic arity, read from its declaration or its id suffix."""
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


def _base_refs(rt: RawType) -> list[tuple[str, int | None]]:
    out: list[tuple[str, int | None]] = []
    sup = _superclass_ref(rt)
    if sup is not None:
        out.append(sup)
    out.extend(_interface_refs(rt))
    return out


def _resolve_target(name: str | None, type_index: dict[str, list[_Entry]], from_package: str, from_module: str,
                    arity: int | None = None) -> _Entry | None:
    if not name:
        return None
    matches = type_index.get(name)
    if not matches:
        return None
    if arity is not None:
        matches = [m for m in matches if _type_arity(m) == arity]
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
    sup = _superclass_ref(rt)
    if sup is not None:  # class/object -> class
        name, arity = sup
        target = _resolve_target(name, type_index, e.package, e.module, arity=arity)
        if target is not None and target.type_id != e.type_id:
            yield GraphEdge("EXTENDS", e.kind, {"id": e.type_id}, target.kind, {"id": target.type_id})
    for iface, arity in _interface_refs(rt):
        target = _resolve_target(iface, type_index, e.package, e.module, arity=arity)
        if target is None or target.type_id == e.type_id:
            continue
        # an interface's supertypes are super-interfaces -> EXTENDS; a class/enum/object -> IMPLEMENTS.
        rel = "EXTENDS" if e.kind == "Interface" else "IMPLEMENTS"
        yield GraphEdge(rel, e.kind, {"id": e.type_id}, target.kind, {"id": target.type_id})


def _referenced_names(type_text: str | None) -> list[str]:
    if not type_text:
        return []
    return [n for n in _IDENTIFIER_RE.findall(type_text) if n not in _NON_TYPE_TOKENS]


def _depends_on(from_label: str, from_id: str, type_texts, type_index, from_package: str,
                from_module: str, skip_type_id: str | None) -> Iterator[GraphEdge]:
    names: set[str] = set()
    for tt in type_texts:
        names.update(_referenced_names(tt))
    emitted: set[str] = set()
    for name in names:
        target = _resolve_target(name, type_index, from_package, from_module)
        if target is None or target.type_id == skip_type_id or target.type_id in emitted:
            continue
        emitted.add(target.type_id)
        yield GraphEdge("DEPENDS_ON", from_label, {"id": from_id}, target.kind, {"id": target.type_id})


def _taking(candidates: list[_Candidate], args: int | None) -> list[_Candidate]:
    """The candidates a call passing `args` arguments can reach, counting defaults and `vararg`. All of
    them when the count isn't known; a spread array only fills a `vararg`."""
    if args is None:
        return candidates
    if args < 0:
        return [c for c in candidates if (c.required or 0) <= ~args and any(p.is_vararg for p in c.raw.parameters)]
    return [c for c in candidates if (c.required or 0) <= args
            and (args <= len(c.raw.parameters) or any(p.is_vararg for p in c.raw.parameters))]


def _pick(candidates: list[_Candidate], call: RawCall) -> str:
    """The owner with the smallest id; of its overloads, one without a `vararg` first, then the one that
    leaves out the fewest defaults (Kotlin's own order), then the smallest id. One that leaves out a
    parameter not known to have a default comes last. Another owner's exact match means nothing.

    Arguments without a name never fill a parameter after the `vararg`. With a named one or a trailing
    lambda, which parameters are filled isn't worked out, only how many can be."""
    owner = min(candidates, key=lambda c: c.id).owner_id

    def rank(c: _Candidate):
        size = len(c.raw.parameters)
        vararg = next((i for i, p in enumerate(c.raw.parameters) if p.is_vararg), size)
        after = max(0, size - vararg - 1)
        given = size if call.args is None else ~call.args if call.args < 0 else call.args
        if call.named or call.args is None:
            omitted = max(0, vararg + after - given)
        else:
            omitted = max(0, vararg - given) + after
        return omitted > 0 and c.required is None, vararg < size, omitted, size != call.args, c.id

    return min((c for c in candidates if c.owner_id == owner), key=rank).id


def _pick_scoped(candidates: list[_Candidate], cal: _Callable, call: RawCall) -> str:
    """Module/package-biased pick for method/function candidates: a candidate from the referrer's own
    module+package wins, then same-package, then same-module, then anywhere -- keeps two modules' same-named, same-package callables from
    cross-binding (the callable analog of _resolve_target's bias)."""
    same_mod_pkg = [c for c in candidates if c.module == cal.module and c.package == cal.package]
    same_pkg = [c for c in candidates if c.package == cal.package]
    same_mod = [c for c in candidates if c.module == cal.module]
    return _pick(same_mod_pkg or same_pkg or same_mod or candidates, call)


def _qualified_name(e: _Entry, type_by_id: dict[str, _Entry]) -> str:
    """The name an import writes for a type, enclosing types included: `p.Outer.Inner`."""
    names = [e.name]
    parent = type_by_id.get(e.parent_type_id) if e.parent_type_id else None
    while parent is not None:
        names.append(parent.name)
        parent = type_by_id.get(parent.parent_type_id) if parent.parent_type_id else None
    return ".".join(([e.package] if e.package else []) + names[::-1])


def _call_type(name: str, cal: _Callable, imports: dict[str, str], project: _Project) -> _Entry | None:
    """The project type `name` means where `cal` is written: a member type in scope before an import."""
    if name in imports and name in project.type_index:
        member = next((m for t, own, _ in _types_in_scope(cal, imports, project) for m in _member_types_of(t, name, project)
                       if own or m.raw_type.accessibility != "private"), None)
        if member is not None:
            return member
    return _imported_type(name, cal, imports, project)


def _imported_type(name: str, at: _Callable | _Entry, imports: dict[str, str], project: _Project,
                   arity: int | None = None) -> _Entry | None:
    """The project type `name` means in the file and package of `at`. An imported name (or its alias)
    means the type of that qualified name only -- when the project has none it's a library's, however many
    project types share the simple name."""
    fqcn = imports.get(name)
    if fqcn is None:
        return _resolve_target(name, project.type_index, at.package, at.module, arity=arity)
    simple = fqcn.rsplit(".", 1)[-1]
    named = [t for t in project.type_index.get(simple, ()) if _qualified_name(t, project.type_by_id) == fqcn]
    return _resolve_target(simple, {simple: named}, at.package, at.module, arity=arity)


def _qualified_type(written: str, cal: _Callable, imports: dict[str, str], project: _Project) -> _Entry | None:
    """The project type `Outer.Inner` or `model.Client` means: a member of what `Outer` means there, else the one
    of that full name."""
    first, *rest = written.split(".")
    if first not in imports and (first[:1].islower() or first not in project.type_index):  # a package
        named = [t for t in project.type_index.get(rest[-1], ()) if _qualified_name(t, project.type_by_id) == written]
        return _resolve_target(rest[-1], {rest[-1]: named}, cal.package, cal.module)
    found = _call_type(first, cal, imports, project)
    if found is None or first in _KOTLIN_BUILTINS and first not in imports and found.package != cal.package:
        return None  # a library's; another package's `Map` isn't the one every file sees
    for name in rest:
        found = next(iter(_member_types_of(found, name, project)), None)
        if found is None:
            return None
    return found


def _constructors(target: _Entry, methods: list[_Candidate]) -> list[_Candidate]:
    """Those of `methods` that are constructors THIS declaration of the type has: an `expect`/`actual`
    class is declared several times under one id."""
    declared = {_method_id(target.type_id, m) for m in target.raw_type.methods if m.kind == "CONSTRUCTOR"}
    return [c for c in methods if c.id in declared]


def _types_in_scope(cal: _Callable, imports: dict[str, str], project: _Project) -> Iterator[tuple[_Entry, bool, bool]]:
    """The project types whose members a bare name in `cal` can mean, the nearest first: its type, the
    supertypes and the companions of these, then the same for each enclosing type. With each, whether
    its private members count (a supertype's aren't inherited), and whether its instance members do:
    past a class that isn't `inner` there is no outer instance, only `object`s and companions."""
    scope = project.type_by_id.get(cal.owner_type_id) if cal.owner_type_id else None
    instance = True
    while scope is not None:
        seen = {scope.type_id}
        types = [scope]
        for t in types:
            yield t, t is scope, instance or scope.raw_type.is_object
            for name, arity in _base_refs(t.raw_type):
                # only the calling file's imports are at hand: another file's supertype is looked up by name
                sup = _imported_type(name, t, imports if t.file_id == cal.file_id else {}, project, arity=arity)
                if sup is not None and sup.type_id not in seen:
                    seen.add(sup.type_id)
                    types.append(sup)
        for t in types:
            for nested in t.raw_type.nested_types:
                if nested.is_companion and (t is scope or nested.accessibility != "private"):
                    yield from ((c, t is scope, True) for c in _member_types_of(t, nested.name, project))
        instance = instance and "inner" in scope.raw_type.modifiers
        scope = project.type_by_id.get(scope.parent_type_id) if scope.parent_type_id else None


def _member_types_of(t: _Entry, name: str, project: _Project) -> list[_Entry]:
    return [e for e in project.type_index.get(name, ()) if e.parent_type_id == t.type_id]


def _member_in_scope(methods: list[_Candidate], cal: _Callable, imports: dict[str, str], project: _Project) -> list[_Candidate]:
    """Those of `methods` on the nearest type in scope that has any; a constructor is no member."""
    methods = [c for c in methods if c.raw.kind != "CONSTRUCTOR"]
    if not methods:
        return []
    return next((hits for t, own, instance in _types_in_scope(cal, imports, project) if instance
                 if (hits := [c for c in methods if c.owner_id == t.type_id and (own or c.raw.accessibility != "private")])), [])


def _own_or_inherited(methods: list[_Candidate], cal: _Callable, imports: dict[str, str], project: _Project) -> list[_Candidate]:
    """Those of `methods` on the calling type, else on its nearest supertype that has any."""
    types = takewhile(lambda found: found[0].type_id == cal.owner_type_id
                      or not found[1] and not found[0].raw_type.is_companion, _types_in_scope(cal, imports, project))
    return next((hits for t, own, _ in types
                 if (hits := [c for c in methods if c.owner_id == t.type_id and (own or c.raw.accessibility != "private")])), [])


def _holds_function(name: str, cal: _Callable, imports: dict[str, str], project: _Project) -> bool:
    """Whether a type in scope has a property `name` that holds a function."""
    return any(f.name == name and (own or f.accessibility != "private") and _FUNCTION_TYPE_RE.match(f.type or "")
               for t, own, instance in _types_in_scope(cal, imports, project) if instance for f in t.raw_type.fields)


def _resolve_imported(call, cal: _Callable, imports: dict[str, str], project: _Project):
    """A bare call of a name the file imports: the project's constructor, top-level function or
    `object`/companion member of exactly that qualified name that takes the call's arguments, else (the
    project has no such declaration) a library's -> a placeholder."""
    name, fqn = call.name, imports[call.name]
    owner, _, simple = fqn.rpartition(".")
    methods = _taking(project.method_index.get(simple, []), call.args)  # `simple`: an alias isn't the name
    target = _call_type(name, cal, imports, project)
    if target is not None:
        # `target.name`: a nested class called like an alias is neither the alias's name nor `simple`
        ctors = _constructors(target, _taking(project.method_index.get(target.name, []), call.args))
        if ctors:
            return "local", _pick(ctors, call), "Method", {}
    functions = [c for c in _taking(project.function_index.get(simple, []), call.args) if c.package == owner]
    if functions:
        return "local", _pick_scoped(functions, cal, call), "Function", {}
    members = [c for c in methods
               if _qualified_name(project.type_by_id[c.owner_id], project.type_by_id) == owner]
    if members:
        return "local", _pick_scoped(members, cal, call), "Method", {}
    segments = owner.split(".")
    while segments and segments[-1][:1].isupper():  # `p.Obj.member`: the package is `p`
        segments.pop()
    package = ".".join(segments)
    if target is not None or package in project.packages:
        return None  # the project's own, but no callable that fits (a property, an implicit constructor)
    if simple[:1].isupper():
        return _extern_result(name, simple, imports, receiver_type=None)
    # a type's member is keyed `p.Obj#member`, as a call on the type keys it; a package's function `p.member`
    qualified = f"{owner}#{simple}" if package != owner else fqn
    return "extern", _Extern(linkage=ids.extern_method_key(qualified), name=simple, qualified=qualified,
                             origin=_origin(fqn), receiver_type=None)


def _resolve_call(call, cal: _Callable, member_types: dict[str, str], imports: dict[str, str], project: _Project):
    """Resolve one call to `("local", target_id, target_label, extra)`, `("extern", _Extern)`, or
    None (an unnameable call, or an intra-project dangling reference deliberately left dropped so an
    incremental resync leaves no stale `extern://` behind). A call binds only to a callable its
    argument count fits (_taking), and an imported name only to the declaration it imports."""
    name = call.name
    recv = call.receiver
    function_index = project.function_index
    callables = _taking(project.method_index.get(name, []), call.args)
    methods = [c for c in callables if c.raw.kind != "CONSTRUCTOR"]

    if recv is None:
        if not call.chained:
            # (0) a parameter or property that holds a function: what it runs isn't known. A method the
            # property's type has or inherits comes before it.
            if _FUNCTION_TYPE_RE.match(member_types.get(name, "")):
                if any(p.name == name for p in cal.raw.parameters):
                    return None
                near = _own_or_inherited(methods, cal, imports, project)
                return ("local", _pick(near, call), "Method", {}) if near else None
            # an imported name means the import, unless a member in scope has the name.
            if name in imports:
                near = _member_in_scope(methods, cal, imports, project)
                if near:
                    return "local", _pick(near, call), "Method", {}
                if _holds_function(name, cal, imports, project):
                    return None
                return _resolve_imported(call, cal, imports, project)
        # (1) receiver-less call naming a project type -> that type's constructor (Kotlin has no `new`).
        target = _resolve_target(name, project.type_index, cal.package, cal.module)
        if target is not None:
            ctors = _constructors(target, callables)
            if ctors:
                return "local", _pick(ctors, call), "Method", {}
            return None  # only an implicit constructor, or none that fits -> intra-project, drop
        # (2) a top-level function.
        functions = function_index.get(name, [])
        fcands = _taking(functions, call.args)
        if fcands:
            same_scope = [c for c in fcands if c.owner_id == cal.scope_id]  # exact module+package scope
            return "local", _pick(same_scope, call) if same_scope else _pick_scoped(fcands, cal, call), "Function", {}
        # (3) a member method reached without a receiver (implicit `this`).
        if methods:
            same_type = [c for c in methods if c.owner_id == cal.owner_type_id]  # same-module (type_id is module-scoped)
            if same_type:
                return "local", _pick(same_type, call), "Method", {}
            if functions:  # the name is a function's, so another type's member is no better guess
                methods = _member_in_scope(methods, cal, imports, project)
            if methods:
                return "local", _pick_scoped(methods, cal, call), "Method", {}
        if functions:
            return None  # none of the project's functions of that name takes the arguments
        # (4) a capitalized bare call is a constructor of a non-project type -> external.
        if name[:1].isupper():
            return _extern_result(name, name, imports, receiver_type=None)
        return None  # a bare lowercase call we can't name -> drop

    if recv == "this":
        mcands = [c for c in methods if c.owner_id == cal.owner_type_id]
        if mcands:
            return "local", _pick(mcands, call), "Method", {}
        return None  # a missing/inherited member on our own type -> intra-project, drop

    # receiver is a bare identifier: prefer a field/param's declared type, then a type (static/companion).
    rtype = member_types.get(recv)
    if rtype is not None:
        outer = _outer_type(rtype)
        if outer is None:
            return None  # a function's type has no name
        simple = outer.rpartition(".")[2]
        target_type = _call_type(outer, cal, imports, project) if outer == simple else _qualified_type(outer, cal, imports, project)
        if target_type is None:
            return _extern_result(outer, name, imports, receiver_type=simple)
        matches = [c for c in methods if c.owner_id == target_type.type_id]
        if matches:
            return "local", _pick(matches, call), "Method", {"receiver_type": target_type.name}
        return None  # receiver is a project type, but missing this member -> intra-project, drop

    target_type = _call_type(recv, cal, imports, project)  # a `Type.method()` / companion call
    if target_type is not None:
        matches = [c for c in methods if c.owner_id == target_type.type_id]
        if matches:
            return "local", _pick(matches, call), "Method", {"receiver_type": target_type.name}
        return None  # static/companion call on a PROJECT type missing the member -> intra-project, drop
    if recv in imports or recv[:1].isupper():
        return _extern_result(recv, name, imports, receiver_type=recv)
    return None  # a local variable of unknown type -- can't name the owning type


def _extern_result(type_simple: str, member: str, imports: dict[str, str], receiver_type: str | None):
    """Build the `("extern", _Extern)` result for a call on `type_simple.member` -- resolving the
    type's fqcn from this file's imports/builtins so the linkage key matches the real definition's."""
    fqcn = _fqcn(type_simple, imports)
    qualified = f"{fqcn}#{member}"
    return "extern", _Extern(
        linkage=ids.extern_method_key(qualified), name=member, qualified=qualified,
        origin=_origin(fqcn), receiver_type=receiver_type,
    )


# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them).
_MAX_CALL_LINES = 20


def _emit_calls(cal: _Callable, member_types: dict[str, str], imports: dict[str, str],
                project: _Project, emitted_externs: set[str], with_lines: bool = True) -> Iterator[GraphNode | GraphEdge]:
    """One CALLS edge per (caller, target), carrying the line of every call site that reached it (`lines`,
    sorted, capped) -- the call-site evidence ask/locate/get_context cite (#950). `with_lines` is False when
    several files define the caller's id. Materialized so the lines land before any edge is consumed."""
    edge_lines: dict[str, set[int]] = {}
    items = list(_emit_call_items(cal, member_types, imports, project, emitted_externs, edge_lines))
    for it in items:
        if isinstance(it, GraphEdge):
            # None (not omitted) when conflated: the writer's `SET r += props` never removes an omitted key, so a
            # stale `lines` would survive a resync; a null property is dropped.
            it.properties["lines"] = sorted(edge_lines[it.to_key["id"]])[:_MAX_CALL_LINES] if with_lines else None
    yield from items


def _emit_call_items(cal: _Callable, member_types, imports, project: _Project, emitted_externs,
                     edge_lines: dict[str, set[int]]) -> Iterator[GraphNode | GraphEdge]:
    emitted: set[str] = set()  # dedup CALLS targets from this callable (project id or placeholder id)
    for call in cal.raw.calls:
        hit = _resolve_call(call, cal, member_types, imports, project)
        if hit is None:
            continue
        if hit[0] == "local":
            _, target_id, target_label, extra = hit
            if target_id == cal.id:
                continue
            if target_id in emitted:
                edge_lines[target_id].update(call.lines)
                continue
            emitted.add(target_id)
            edge_lines[target_id] = set(call.lines)
            yield GraphEdge("CALLS", cal.label, {"id": cal.id}, target_label, {"id": target_id},
                            {"resolution": "name", **extra})
        else:  # ("extern", _Extern): a placeholder Method reached by an ordinary CALLS edge (ADR 0004)
            ext = hit[1]
            if ext.linkage in emitted:
                edge_lines[ext.linkage].update(call.lines)
                continue
            emitted.add(ext.linkage)
            edge_lines[ext.linkage] = set(call.lines)
            if ext.linkage not in emitted_externs:
                emitted_externs.add(ext.linkage)
                yield _external_method_node(ext)
            props = {"resolution": "external"}
            if ext.receiver_type is not None:
                props["receiver_type"] = ext.receiver_type
            yield GraphEdge("CALLS", cal.label, {"id": cal.id}, "Method", {"id": ext.linkage}, props)


# -- helpers -------------------------------------------------------------------------------

def _real_linkage(cal: _Callable) -> str | None:
    """ADR 0004 cross-repo `linkage_key` for a real callable, or None for one not visible outside its
    module (private/internal). Name-based, in the form a consumer writes: a method -> `<owner
    fqcn>#<member>` (a constructor's member is the type's simple name); a top-level function ->
    its package-qualified name (`com.acme.util.helper`)."""
    if cal.raw.accessibility not in ("public", "protected"):
        return None
    if cal.label == "Method":
        return ids.extern_method_key(f"{cal.owner_fqcn}#{cal.raw.name}")
    qualified = f"{cal.package}.{cal.raw.name}" if cal.package else cal.raw.name
    return ids.extern_method_key(qualified)


def _import_index(rf: RawFile) -> dict[str, str]:
    """Map a simple type name (or import alias) to its fqcn from this file's non-wildcard imports, so
    a call on an external/JDK receiver can be named by its real fqcn (ADR 0004)."""
    idx: dict[str, str] = {}
    for imp in rf.imports:
        if imp.is_wildcard:
            continue
        simple = imp.alias or imp.name.rsplit(".", 1)[-1]
        idx.setdefault(simple, imp.name)
    return idx


def _outer_type(type_text: str) -> str | None:
    """`Box.Lid` of `(Box<() -> Unit>.Lid)?`: a type's name without its arguments. None for a function type."""
    type_text = _ANNOTATION_RE.sub("", type_text).replace("`", "")
    while (bare := _TYPE_ARGUMENTS_RE.sub("", type_text)) != type_text:  # the innermost first
        type_text = bare
    outer = re.match(r"[\s(]*([\w.]+)", type_text)
    return None if outer is None or "->" in type_text or outer[1] in _NON_TYPE_TOKENS else outer[1]


def _fqcn(written: str, imports: dict[str, str]) -> str:
    """Resolve a type name (`Map`, `Map.Entry`) to its fully-qualified name via this file's imports,
    falling back to the Kotlin auto-imported builtins, else the name as written (still a stable linkage key)."""
    first, dot, nested = written.partition(".")
    return imports.get(first, _KOTLIN_BUILTINS.get(first, first)) + dot + nested


def _external_method_node(ext: _Extern) -> GraphNode:
    """A placeholder for an unresolved call, keyed by its cross-repo linkage so a later ingest of the
    defining repo takes it over (ADR 0004). Shallow: shape mirrors a real Method so the same CALLS
    queries reach it; `resolved:false` + `origin` mark it."""
    return GraphNode("Method", {"id": ext.linkage}, {
        "name": ext.name, "qualified_name": ext.qualified, "resolved": False,
        "origin": ext.origin, "linkage_key": ext.linkage,
    })


def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _basename(path: str) -> str:
    return _norm(path).rsplit("/", 1)[-1]
