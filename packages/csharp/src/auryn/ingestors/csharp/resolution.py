"""Phase 2 of the C# ingestor pipeline (see the plan's "Extraction pipeline"
section): runs sequentially in the main process, once every file has been parsed in
parallel by file_parser.parse_file(). Builds a project-wide type/method index, then
uses it to resolve everything that needs cross-file information -- EXTENDS vs
IMPLEMENTS, API endpoint detection, DTO classification, and best-effort call/type-
reference resolution -- before finally yielding the graph node/edge stream.

Resolution here is deliberately best-effort and name-based (no real symbol table; `using`
directives are read only to namespace-qualify well-known external types and to prefer an
imported project type among same-named ones), consistent with the syntax-only trade-off already
accepted for this parser (see grammar.py) and with the PL/SQL ingestor's own
best-effort call resolution (source_analysis.py / ingestor.py's _resolve_call).
Ambiguous or unresolved references simply don't produce an edge, rather than
guessing wrong.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from auryn.core import http_seam
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.csharp import bcl, ids
from auryn.ingestors.csharp.raw_model import (
    RawAttribute,
    RawCall,
    RawEnumMember,
    RawEvent,
    RawField,
    RawFile,
    RawMethod,
    RawParameter,
    RawProperty,
    RawType,
)

_KIND_SLUG = {
    "Class": "class",
    "Interface": "interface",
    "Struct": "struct",
    "Enum": "enum",
    "Record": "record",
    "Delegate": "delegate",
}

_HTTP_VERB_ATTRIBUTES = {
    "HttpGet": "GET",
    "HttpPost": "POST",
    "HttpPut": "PUT",
    "HttpDelete": "DELETE",
    "HttpPatch": "PATCH",
    "HttpHead": "HEAD",
    "HttpOptions": "OPTIONS",
}
_CONTROLLER_BASE_NAMES = {"Controller", "ControllerBase"}
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass
class _TypeEntry:
    type_id: str
    kind: str  # RawType.kind, as literally declared -- never DTO (that's a label overlay)
    name: str
    namespace: str
    raw_type: RawType
    file_id: str
    parent_type_id: str | None
    scope_id: str
    scope_label: str | None  # "Namespace" | "Project" (top-level only; None if nested)
    qualified_name: str  # dotted name a consumer writes for this type, e.g. "Acme.Widgets.Repo"
    #                      (namespace + nesting chain) -- the root of every method linkage key.
    outermost: RawType | None = None  # the top-level declaration enclosing this one (itself if top-level)
    scope: _FileScope | None = None  # what THIS declaration's code sees (set by _assign_scopes)


_Candidate = tuple[str, str, str, int]
"""A method a call may bind to: its type's id, its id, its type's namespace, and the first reading of its file
that declares it (0 unless only an `#else` or `#elif` does)."""


@dataclass(frozen=True)
class _MethodShape:
    """How a method can be called -- for checking a call's form and argument count against it."""
    min_args: int  # declared parameters, an extension's `this` one included
    max_args: int | None  # None: a `params` array takes any number
    is_static: bool  # static (incl. an extension method, called statically on its class)
    is_extension: bool
    accessibility: str = "public"


_ACCESS_MODIFIERS = frozenset({"public", "private", "protected", "internal"})


def _method_shape(method: RawMethod, declaring_kind: str = "Class") -> _MethodShape:
    required = sum(1 for p in method.parameters if not p.has_default and p.direction != "PARAMS")
    has_params_array = any(p.direction == "PARAMS" for p in method.parameters)
    return _MethodShape(
        required, None if has_params_array else len(method.parameters),
        method.kind != "ORDINARY" or "static" in method.modifiers or method.is_extension, method.is_extension,
        _effective_accessibility(method, declaring_kind),
    )


def _effective_accessibility(method: RawMethod, declaring_kind: str) -> str:
    """The member's real accessibility: as written, else C#'s default -- `public` in an interface,
    `private` in a class/struct/record (RawMethod.accessibility collapses an unwritten one to an
    informational `internal`)."""
    if _ACCESS_MODIFIERS & set(method.modifiers):
        return method.accessibility
    return "public" if declaring_kind == "Interface" else "private"


def _fits(shape: _MethodShape | None, arg_count: int, static_call: bool) -> bool:
    """Whether a call of this form (instance `x.M()` vs static `T.M()`) with `arg_count` arguments
    can bind `shape` as an ordinary method. An extension method fits only a static call on its own
    class (`Ext.M(x, y)`); its `x.M(y)` form is left to the deep pass. Unknown shape: assume yes."""
    if shape is None:
        return True
    if shape.is_static != static_call:
        return False
    return shape.min_args <= arg_count and (shape.max_args is None or arg_count <= shape.max_args)


@dataclass(frozen=True)
class _FileScope:
    """What a type declaration's `using` directives make visible -- enough to namespace-qualify an
    external receiver type (see _qualify_type) and to prefer an imported project type."""
    visible_namespaces: frozenset[str]  # file + enclosing namespace blocks + global + SDK-implicit usings
    aliases: dict[str, str]  # `using Alias = Target;` (file, enclosing namespace blocks, `global using`)
    # `using static T;`: T's static methods are called bare. Those of the namespace block, then the file's and
    # the global ones, each with the namespace T is looked up from.
    static_types: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class _MemberType:
    """A field/property type as seen from a method: the declared text plus the namespace, usings,
    and declaring entry of the type that DECLARES it -- an inherited member's type is read in its
    own declaring scope."""
    type_text: str
    namespace: str
    scope: _FileScope | None
    declaring_entry: _TypeEntry | None = None


def resolve(raw_files: list[RawFile], project_id: str, dto_name_suffixes: tuple[str, ...]) -> Iterator[GraphNode | GraphEdge]:
    file_ids: dict[str, str] = {}
    namespaces_seen: set[str] = set()
    for raw_file in raw_files:
        file_id = f"{project_id}/file/{raw_file.path}"
        file_ids[raw_file.path] = file_id
        yield GraphNode("File", {"id": file_id}, {"name": Path(raw_file.path).name, "path": raw_file.path})
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": file_id})
        for raw_type in raw_file.types:
            _collect_namespaces(raw_type, namespaces_seen)
    yield from _emit_namespaces(namespaces_seen, project_id)

    entries: list[_TypeEntry] = []
    for raw_file in raw_files:
        file_id = file_ids[raw_file.path]
        for raw_type in raw_file.types:
            _flatten_type(raw_type, file_id, project_id, None, entries)
    entries_by_id = {entry.type_id: entry for entry in entries}

    _assign_scopes(raw_files, file_ids, entries)

    type_index: dict[str, list[_TypeEntry]] = defaultdict(list)
    for entry in entries:
        type_index[entry.name].append(entry)

    method_index: dict[str, list[_Candidate]] = defaultdict(list)
    method_shapes: dict[str, _MethodShape] = {}
    extensions: dict[str, list[tuple[str, _MethodShape]]] = defaultdict(list)
    first_reading: dict[str, int] = {}
    for entry in sorted(entries, key=_reading):  # a method declared in two branches is called as in the first
        for method in entry.raw_type.methods:
            method_id = _method_id(entry.type_id, method)
            first_reading.setdefault(method_id, _reading(entry))
            method_shapes.setdefault(method_id, _method_shape(method, entry.kind))
    for entry in entries:
        for method in entry.raw_type.methods:
            method_id = _method_id(entry.type_id, method)
            method_index[method.name].append((entry.type_id, method_id, entry.namespace, first_reading[method_id]))
            shape = method_shapes[method_id]
            if method.is_extension:
                extensions[method.name].append((entry.namespace, shape))

    controller_like = _compute_controller_like(entries, type_index, entries_by_id)
    definitive_dto_names = _definitive_dto_names(entries, controller_like)
    final_label_by_type_id = {
        entry.type_id: _final_label(entry, definitive_dto_names, dto_name_suffixes) for entry in entries
    }

    # Pass 1: every node this ingestor owns, plus purely-structural edges (HAS_TYPE/
    # HAS_NESTED_TYPE/DEFINED_IN/HAS_METHOD/etc.) -- so pass 2's cross-references
    # always have somewhere to land, same two-pass reasoning as the SQL/PL/SQL
    # ingestors' FK/DEPENDS_ON ordering fixes.
    # A node written twice keeps the later properties, so a file's first reading comes last.
    for entry in sorted(entries, key=lambda e: -_reading(e)):
        yield from _emit_type_and_members(entry, final_label_by_type_id, first_reading)

    # Pass 2: cross-references (EXTENDS/IMPLEMENTS, DEPENDS_ON, API endpoints). `emitted_externs`
    # dedups ADR 0004 placeholder Method nodes across the whole project (many callers can share
    # one external/BCL callee -- they MERGE onto a single placeholder node).
    emitted_externs: set[str] = set()
    # Method ids defined in more than one file (a partial method's two halves, a type declared in several
    # files under one name): their CALLS edges merge, so they carry no call-site `lines` (#950).
    definers: dict[str, set[str]] = defaultdict(set)
    for entry in entries:
        for method in entry.raw_type.methods:
            definers[_method_id(entry.type_id, method)].add(entry.file_id)
    conflated = frozenset(i for i, files in definers.items() if len(files) > 1)
    # One CALLS edge per (caller id, target id), collected over every method sharing that caller id (ids are
    # lowercased: `Run()` and `run()` are one caller) and yielded last, each with the line of every call site
    # that reached it (`lines`, sorted, capped). The writer merges an edge's props onto the existing pair, so a
    # second emission of the pair would replace -- not add to -- the first one's lines.
    call_edges: dict[tuple[str, str], GraphEdge] = {}
    call_lines: dict[tuple[str, str], set[int]] = defaultdict(set)
    for entry in entries:
        yield from _emit_extends_implements(entry, type_index, final_label_by_type_id, entries_by_id)
        yield from _emit_type_references(entry, type_index, final_label_by_type_id)
        yield from _emit_calls(
            entry, method_index, type_index, emitted_externs, entries_by_id, method_shapes, extensions,
            call_edges, call_lines,
        )
        yield from _emit_endpoints(entry, controller_like, type_index, final_label_by_type_id)
    for key, edge in call_edges.items():
        # An explicit None (not an omitted key) so a resync clears a `lines` an earlier build wrote: edges are
        # merged with `SET r += props`, which never removes an absent key.
        lines = None if key[0] in conflated else call_lines[key] - {0}
        edge.properties["lines"] = sorted(lines)[:_MAX_CALL_LINES] if lines else None
        yield edge


def _assign_scopes(raw_files: list[RawFile], file_ids: dict[str, str], entries: list[_TypeEntry]) -> None:
    """Set each type DECLARATION's scope (a `partial` type's parts -- one type id -- each keep
    their own): the file's top-level usings, those of the namespace block(s) enclosing it (read off
    its outermost declaration -- a block's usings don't leak to a sibling block), `global using`s
    from any file (project-wide, aliases too) and the SDK's implicit usings."""
    global_usings = frozenset(ns for raw_file in raw_files for ns in raw_file.global_usings)
    global_aliases = {alias: target for raw_file in raw_files for alias, target in raw_file.global_aliases.items()}
    global_statics = [t for raw_file in raw_files for t in raw_file.global_statics]
    raw_by_file_id = {file_ids[raw_file.path]: raw_file for raw_file in raw_files}
    for entry in entries:
        outermost = entry.outermost or entry.raw_type
        raw_file = raw_by_file_id[entry.file_id]
        entry.scope = _FileScope(
            frozenset(raw_file.using_namespaces) | frozenset(outermost.using_namespaces)
            | global_usings | bcl.IMPLICIT_USINGS,
            {**global_aliases, **raw_file.using_aliases, **outermost.using_aliases},
            ((outermost.namespace, tuple(outermost.using_statics)),
             ("", tuple(dict.fromkeys([*raw_file.using_statics, *global_statics])))),
        )


# -- Namespace / File --------------------------------------------------------------


def _collect_namespaces(raw_type: RawType, seen: set[str]) -> None:
    seen.add(raw_type.namespace)
    for nested in raw_type.nested_types:
        _collect_namespaces(nested, seen)


def _namespace_id(namespace: str, project_id: str) -> str:
    return f"{project_id}/ns/{namespace.lower()}" if namespace else project_id


def _emit_namespaces(namespaces: set[str], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    emitted: set[str] = set()
    for namespace in namespaces:
        if not namespace:
            continue
        prefix = ""
        parent_id, parent_label = project_id, "Project"
        for segment in namespace.split("."):
            prefix = f"{prefix}.{segment}" if prefix else segment
            ns_id = _namespace_id(prefix, project_id)
            if ns_id not in emitted:
                emitted.add(ns_id)
                yield GraphNode("Namespace", {"id": ns_id}, {"name": segment})
                yield GraphEdge("HAS_NAMESPACE", parent_label, {"id": parent_id}, "Namespace", {"id": ns_id})
            parent_id, parent_label = ns_id, "Namespace"


# -- Flattening (including nested types) -------------------------------------------


def _arity_suffix(raw_type: RawType) -> str:
    arity = len(raw_type.type_parameters)
    return f"`{arity}" if arity else ""


def _flatten_type(
    raw_type: RawType,
    file_id: str,
    project_id: str,
    parent_type_id: str | None,
    entries: list[_TypeEntry],
    parent_qualified_name: str | None = None,
    outermost: RawType | None = None,
) -> None:
    slug = _KIND_SLUG[raw_type.kind]
    if parent_type_id is not None:
        type_id = f"{parent_type_id}.{slug}.{raw_type.name.lower()}{_arity_suffix(raw_type)}"
        scope_id, scope_label = parent_type_id, None
        qualified_name = f"{parent_qualified_name}.{raw_type.name}" if parent_qualified_name else raw_type.name
    else:
        ns_id = _namespace_id(raw_type.namespace, project_id)
        type_id = f"{ns_id}.{slug}.{raw_type.name.lower()}{_arity_suffix(raw_type)}"
        scope_id = ns_id
        scope_label = "Namespace" if raw_type.namespace else "Project"
        qualified_name = f"{raw_type.namespace}.{raw_type.name}" if raw_type.namespace else raw_type.name

    entries.append(
        _TypeEntry(
            type_id=type_id,
            kind=raw_type.kind,
            name=raw_type.name,
            namespace=raw_type.namespace,
            raw_type=raw_type,
            file_id=file_id,
            parent_type_id=parent_type_id,
            scope_id=scope_id,
            scope_label=scope_label,
            qualified_name=qualified_name,
            outermost=outermost or raw_type,
        )
    )
    for nested in raw_type.nested_types:
        _flatten_type(nested, file_id, project_id, type_id, entries, qualified_name, outermost or raw_type)


# -- Classification: EXTENDS vs IMPLEMENTS, controller-like, DTO -------------------


def _resolve_target(name: str, type_index: dict[str, list[_TypeEntry]], from_namespace: str) -> _TypeEntry | None:
    matches = type_index.get(name)
    if not matches:
        return None
    same_namespace = [m for m in matches if m.namespace == from_namespace]
    pool = same_namespace or matches
    # Ambiguous (same simple name declared more than once, e.g. in different
    # namespaces) -- pick deterministically rather than guessing; same trade-off as
    # the PL/SQL ingestor's _resolve_call "arbitrary matching overload" precedent.
    return sorted(pool, key=lambda m: m.type_id)[0]


def _classify_base_entry(name: str, type_index: dict[str, list[_TypeEntry]]) -> str:
    matches = type_index.get(name)
    if matches:
        kinds = {m.kind for m in matches}
        if kinds & {"Class", "Record", "Struct"}:
            return "EXTENDS"
        return "IMPLEMENTS"
    # Unresolved -- an external/BCL type (ControllerBase, Exception, IDisposable...)
    # we never ingested ourselves. Fall back to the `I`+uppercase naming convention.
    if len(name) >= 2 and name[0] == "I" and name[1].isupper():
        return "IMPLEMENTS"
    return "EXTENDS"


def _compute_controller_like(
    entries: list[_TypeEntry], type_index: dict[str, list[_TypeEntry]],
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> set[str]:
    parent_of: dict[str, str] = {}
    for entry in entries:
        if entry.kind == "Interface":
            continue
        for ref in entry.raw_type.base_refs or entry.raw_type.base_list:
            _, matches = _resolve_type(
                ref, entry.scope, entry.namespace, type_index,
                enclosing_entry=entry, entries_by_id=entries_by_id,
            )
            if matches is None or len(matches) != 1 or matches[0].kind == "Interface":
                continue
            parent_of[entry.type_id] = matches[0].type_id
            break

    controller_like: set[str] = set()
    for entry in entries:
        has_attribute = any(a.name == "ApiController" for a in entry.raw_type.attributes)
        has_base_name = any(b in _CONTROLLER_BASE_NAMES for b in entry.raw_type.base_list)
        if has_attribute or has_base_name:
            controller_like.add(entry.type_id)

    changed = True
    while changed:
        changed = False
        for entry in entries:
            if entry.type_id in controller_like:
                continue
            if parent_of.get(entry.type_id) in controller_like:
                controller_like.add(entry.type_id)
                changed = True
    return controller_like


def _referenced_type_names(type_text: str | None) -> list[str]:
    if not type_text:
        return []
    return _IDENTIFIER_RE.findall(type_text)


def _http_verb_attribute(attributes: list[RawAttribute]) -> RawAttribute | None:
    return next((a for a in attributes if a.name in _HTTP_VERB_ATTRIBUTES), None)


def _definitive_dto_names(entries: list[_TypeEntry], controller_like: set[str]) -> set[str]:
    names: set[str] = set()
    for entry in entries:
        if entry.type_id not in controller_like:
            continue
        for method in entry.raw_type.methods:
            if _http_verb_attribute(method.attributes) is None:
                continue
            names.update(_referenced_type_names(method.return_type))
            for param in method.parameters:
                names.update(_referenced_type_names(param.type))
    return names


def _final_label(entry: _TypeEntry, definitive_dto_names: set[str], dto_name_suffixes: tuple[str, ...]) -> str:
    if entry.kind not in ("Class", "Record"):
        return entry.kind
    if entry.name in definitive_dto_names:
        return "DTO"
    if any(entry.name.endswith(suffix) for suffix in dto_name_suffixes):
        return "DTO"
    return entry.kind


# -- Emission: type/member nodes + structural edges --------------------------------


def _type_properties(raw_type: RawType, label: str) -> dict[str, object]:
    props: dict[str, object] = {"name": raw_type.name, "accessibility": raw_type.accessibility, "doc": raw_type.doc}
    if raw_type.line_start:
        props.update(line_start=raw_type.line_start, line_end=raw_type.line_end)
    modifiers = raw_type.modifiers

    if label == "DTO":
        props["is_record"] = raw_type.kind == "Record"
        props["source"] = raw_type.source
        return props

    if raw_type.kind == "Class":
        props.update(
            is_abstract="abstract" in modifiers,
            is_sealed="sealed" in modifiers,
            is_static="static" in modifiers,
            is_partial="partial" in modifiers,
            type_parameters=list(raw_type.type_parameters),
            source=raw_type.source,
        )
    elif raw_type.kind == "Interface":
        props.update(
            is_partial="partial" in modifiers,
            type_parameters=list(raw_type.type_parameters),
            source=raw_type.source,
        )
    elif raw_type.kind == "Struct":
        props.update(
            is_readonly="readonly" in modifiers,
            is_ref="ref" in modifiers,
            is_partial="partial" in modifiers,
            type_parameters=list(raw_type.type_parameters),
            source=raw_type.source,
        )
    elif raw_type.kind == "Enum":
        props.update(underlying_type=raw_type.underlying_type, source=raw_type.source)
    elif raw_type.kind == "Record":
        props.update(
            is_abstract="abstract" in modifiers,
            is_sealed="sealed" in modifiers,
            is_value_type=raw_type.is_value_type,
            positional_parameters=[p.name for p in raw_type.positional_parameters],
            type_parameters=list(raw_type.type_parameters),
            source=raw_type.source,
        )
    elif raw_type.kind == "Delegate":
        props.update(
            return_type=raw_type.return_type,
            type_parameters=list(raw_type.type_parameters),
            source=raw_type.source,
        )
    return props


def _emit_type_and_members(
    entry: _TypeEntry, final_label_by_type_id: dict[str, str], first_reading: dict[str, int]
) -> Iterator[GraphNode | GraphEdge]:
    label = final_label_by_type_id[entry.type_id]
    yield GraphNode(label, {"id": entry.type_id}, _type_properties(entry.raw_type, label))

    if entry.parent_type_id is not None:
        parent_label = final_label_by_type_id[entry.parent_type_id]
        yield GraphEdge("HAS_NESTED_TYPE", parent_label, {"id": entry.parent_type_id}, label, {"id": entry.type_id})
    else:
        yield GraphEdge("HAS_TYPE", entry.scope_label, {"id": entry.scope_id}, label, {"id": entry.type_id})

    yield GraphEdge("DEFINED_IN", label, {"id": entry.type_id}, "File", {"id": entry.file_id})

    # the file a method is in, which a type declared in several (partial) files can't tell
    file_path = entry.file_id.split("/file/", 1)[1] if "/file/" in entry.file_id else None
    for method in entry.raw_type.methods:
        # a method of two branches has the parameters of the first: another one may name them otherwise
        parameters = first_reading[_method_id(entry.type_id, method)] == _reading(entry)
        yield from _emit_method(entry.type_id, label, method, entry.qualified_name, file_path, parameters)
    for prop in entry.raw_type.properties:
        yield from _emit_property(entry.type_id, label, prop)
    for raw_field in entry.raw_type.fields:
        yield from _emit_field(entry.type_id, label, raw_field)
    for event in entry.raw_type.events:
        yield from _emit_event(entry.type_id, label, event)
    for member in entry.raw_type.enum_members:
        yield from _emit_enum_member(entry.type_id, member)
    for i, param in enumerate(entry.raw_type.positional_parameters):
        yield from _emit_parameter(entry.type_id, label, param, i)


def _method_id(type_id: str, method: RawMethod) -> str:
    signature = ",".join((p.type or "").lower() for p in method.parameters)
    return f"{type_id}.method.{method.name.lower()}({signature})"


def _emit_method(
    type_id: str, type_label: str, method: RawMethod, type_qualified_name: str, file_path: str | None = None,
    parameters: bool = True,
) -> Iterator[GraphNode | GraphEdge]:
    method_id = _method_id(type_id, method)
    props: dict[str, object] = {
        "name": method.name,
        "kind": method.kind,
        "accessibility": method.accessibility,
        "is_static": "static" in method.modifiers,
        "is_abstract": "abstract" in method.modifiers,
        "is_virtual": "virtual" in method.modifiers,
        "is_override": "override" in method.modifiers,
        "is_async": "async" in method.modifiers,
        "return_type": method.return_type,
        "source": method.source,
        "doc": method.doc,
    }
    if method.line_start and file_path:
        props.update(file_path=file_path, line_start=method.line_start, line_end=method.line_end)
    # MVC `[ActionName("X")]` renames the routable action -- record it so the view tier can bind a
    # Url.Action/grid transport that targets "X" onto this method (whose C# name differs). Additive.
    action_name = _action_name(method.attributes)
    if action_name:
        props["action_name"] = action_name
    # its attributes by simple name, as the JVM ingestors keep their annotations: test impact finds a
    # test method by them (`[Fact]`, `[Test]`, `[TestMethod]`)
    if method.attributes:
        props["annotations"] = [a.name for a in method.attributes]
    # ADR 0004: an externally-visible method carries a project-independent linkage key (its
    # fully-qualified consumer name), so a placeholder emitted by a *consumer* repo for the same
    # call heals onto this real definition when both share a graph. Private/internal methods can't
    # be a cross-assembly target, so keying them would only risk a spurious same-name merge.
    if _externally_visible(method.accessibility):
        props["linkage_key"] = ids.extern_method_key(f"{type_qualified_name}.{method.name}")
    yield GraphNode("Method", {"id": method_id}, props)
    yield GraphEdge("HAS_METHOD", type_label, {"id": type_id}, "Method", {"id": method_id})
    for i, param in enumerate(method.parameters if parameters else ()):
        yield from _emit_parameter(method_id, "Method", param, i)


def _emit_parameter(parent_id: str, parent_label: str, param: RawParameter, position: int) -> Iterator[GraphNode | GraphEdge]:
    param_id = f"{parent_id}.param.{position}.{param.name.lower()}"
    yield GraphNode(
        "Parameter",
        {"id": param_id},
        {
            "name": param.name,
            "type": param.type,
            "direction": param.direction,
            "position": param.position,
            "has_default": param.has_default,
        },
    )
    yield GraphEdge("HAS_PARAMETER", parent_label, {"id": parent_id}, "Parameter", {"id": param_id})


def _emit_property(type_id: str, type_label: str, prop: RawProperty) -> Iterator[GraphNode | GraphEdge]:
    prop_id = f"{type_id}.property.{prop.name.lower()}"
    yield GraphNode(
        "Property",
        {"id": prop_id},
        {
            "name": prop.name,
            "accessibility": prop.accessibility,
            "type": prop.type,
            "has_getter": prop.has_getter,
            "has_setter": prop.has_setter,
            "is_auto_implemented": prop.is_auto_implemented,
            "is_static": prop.is_static,
        },
    )
    yield GraphEdge("HAS_PROPERTY", type_label, {"id": type_id}, "Property", {"id": prop_id})


def _emit_field(type_id: str, type_label: str, raw_field: RawField) -> Iterator[GraphNode | GraphEdge]:
    field_id = f"{type_id}.field.{raw_field.name.lower()}"
    yield GraphNode(
        "Field",
        {"id": field_id},
        {
            "name": raw_field.name,
            "accessibility": raw_field.accessibility,
            "type": raw_field.type,
            "is_readonly": raw_field.is_readonly,
            "is_const": raw_field.is_const,
            "is_static": raw_field.is_static,
        },
    )
    yield GraphEdge("HAS_FIELD", type_label, {"id": type_id}, "Field", {"id": field_id})


def _emit_event(type_id: str, type_label: str, event: RawEvent) -> Iterator[GraphNode | GraphEdge]:
    event_id = f"{type_id}.event.{event.name.lower()}"
    yield GraphNode(
        "Event",
        {"id": event_id},
        {"name": event.name, "accessibility": event.accessibility, "type": event.type, "is_static": event.is_static},
    )
    yield GraphEdge("HAS_EVENT", type_label, {"id": type_id}, "Event", {"id": event_id})


def _emit_enum_member(type_id: str, member: RawEnumMember) -> Iterator[GraphNode | GraphEdge]:
    member_id = f"{type_id}.member.{member.name.lower()}"
    yield GraphNode("EnumMember", {"id": member_id}, {"name": member.name, "value": member.value})
    yield GraphEdge("HAS_ENUM_MEMBER", "Enum", {"id": type_id}, "EnumMember", {"id": member_id})


# -- Emission: cross-references -----------------------------------------------------


def _emit_extends_implements(
    entry: _TypeEntry, type_index: dict[str, list[_TypeEntry]], final_label_by_type_id: dict[str, str],
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> Iterator[GraphEdge]:
    from_label = final_label_by_type_id[entry.type_id]
    for ref in entry.raw_type.base_refs or entry.raw_type.base_list:
        _, matches = _resolve_type(
            ref, entry.scope, entry.namespace, type_index,
            enclosing_entry=entry, entries_by_id=entries_by_id,
        )
        if matches is None or len(matches) != 1:
            continue  # external/BCL or ambiguous base -- no single node of ours to point to
        target = matches[0]
        rel_type = "EXTENDS" if entry.kind == "Interface" or target.kind != "Interface" else "IMPLEMENTS"
        to_label = final_label_by_type_id[target.type_id]
        yield GraphEdge(rel_type, from_label, {"id": entry.type_id}, to_label, {"id": target.type_id})


def _edges_for_referenced_names(
    from_label: str,
    from_id: str,
    names: set[str] | list[str],
    from_namespace: str,
    type_index: dict[str, list[_TypeEntry]],
    final_label_by_type_id: dict[str, str],
) -> Iterator[GraphEdge]:
    for name in names:
        target = _resolve_target(name, type_index, from_namespace)
        if target is None or target.type_id == from_id:
            continue
        to_label = final_label_by_type_id[target.type_id]
        yield GraphEdge("DEPENDS_ON", from_label, {"id": from_id}, to_label, {"id": target.type_id})


def _emit_type_references(
    entry: _TypeEntry, type_index: dict[str, list[_TypeEntry]], final_label_by_type_id: dict[str, str]
) -> Iterator[GraphEdge]:
    for method in entry.raw_type.methods:
        method_id = _method_id(entry.type_id, method)
        names = set(_referenced_type_names(method.return_type))
        for param in method.parameters:
            names.update(_referenced_type_names(param.type))
        yield from _edges_for_referenced_names("Method", method_id, names, entry.namespace, type_index, final_label_by_type_id)

    for prop in entry.raw_type.properties:
        prop_id = f"{entry.type_id}.property.{prop.name.lower()}"
        names = _referenced_type_names(prop.type)
        yield from _edges_for_referenced_names("Property", prop_id, names, entry.namespace, type_index, final_label_by_type_id)

    for raw_field in entry.raw_type.fields:
        field_id = f"{entry.type_id}.field.{raw_field.name.lower()}"
        names = _referenced_type_names(raw_field.type)
        yield from _edges_for_referenced_names("Field", field_id, names, entry.namespace, type_index, final_label_by_type_id)


def _reading(entry: _TypeEntry) -> int:
    """Which reading of its file the declaration is from (see RawType.reading)."""
    return (entry.outermost or entry.raw_type).reading


def _pick(candidates: list[_Candidate]) -> tuple[str, str]:
    """One of several overloads a call fits, the same every time: one an `#if`'s first branch declares first."""
    chosen = min(candidates, key=lambda c: (c[3], c[1]))
    return chosen[0], chosen[1]


def _resolve_call(
    call: RawCall,
    from_type_id: str,
    from_namespace: str,
    method_index: dict[str, list[_Candidate]],
    type_index: dict[str, list[_TypeEntry]],
    member_types: dict[str, _MemberType],
    type_params: frozenset[str] = frozenset(),
    method_shapes: dict[str, _MethodShape] | None = None,
    scope: _FileScope | None = None,
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> tuple[str, str] | None:
    """Best-effort call resolution -- no real symbol table, so this is name-based with a few
    tiers, cheapest/most-precise first. No edge beats a wrong edge: whatever needs real C#
    semantics (extension-method applicability, overload resolution beyond argument count) is left
    to the Roslyn deep pass.

    1. A receiver with a known static type -- a local variable or parameter typed by its
       declaration (RawCall.receiver_type), else one of the caller's own (or inherited project)
       fields/properties (the common `_x.Y()` DI pattern), else a project type named directly
       (`Helper.Do()`, or through a `using` alias): the receiver type is looked up the way C#
       would (_receiver_type_candidates: nearest enclosing namespace outward, then imports; a
       dotted name by its qualified name; the generic arity must match, an alias's taken from its
       target), and the call binds the ONE INSTANCE (resp. STATIC, for a type-name receiver)
       method of that type -- or of its nearest project base class (base interfaces only for an
       interface receiver) -- that can take the call's argument count. This exists so a call like
       `_service.GetById()` inside a method that happens to itself be named `GetById` doesn't
       spuriously resolve to itself (see RawCall's docstring). Several candidate types, several
       fitting overloads, or none: no edge.
    2. An untyped receiver -- a local whose type can't be inferred (`var x = Make(); x.Y()`), or a
       lower-case identifier that is no local, member, alias or project type (e.g. a
       primary-constructor parameter): the Rust fast pass's unknown-receiver rule (#884/#919) --
       bind only when exactly ONE project instance method of that name can take this many
       arguments, and the name isn't a common BCL method the receiver could equally be calling
       (bcl.COMMON_METHOD_NAMES). Anything else is left unresolved rather than guessed; the deep
       pass resolves it.
    3. A bare call: the types C# itself searches, see _bare_call_target.
    4. `this.Y()`, or a receiver too complex to name (`a.B().Y()`): same type as the caller, then
       same namespace, then anywhere else in the codebase.

    Ambiguous matches within tiers 3 and 4 pick deterministically rather than guessing --
    same trade-off as the PL/SQL ingestor's _resolve_call."""
    candidates = method_index.get(call.name)
    if not candidates:
        return None

    if call.receiver is not None and call.receiver != "this":
        if call.receiver_type_variable:
            return None
        type_namespace, type_scope = from_namespace, scope  # where the receiver's type is read
        caller = (entries_by_id or {}).get(from_type_id)
        type_entry = caller
        if call.receiver_local:
            receiver_type = call.receiver_type
            if receiver_type is None:
                return _unknown_receiver_target(call, candidates, method_shapes, from_type_id)
        elif call.receiver in bcl.KEYWORD_TYPES:
            receiver_type = call.receiver  # `int.Parse(s)` -- a static call on a keyword type
        elif call.receiver in member_types:
            member = member_types[call.receiver]
            if not member.type_text:  # a `dynamic` member: untyped
                return _unknown_receiver_target(call, candidates, method_shapes, from_type_id)
            receiver_type, type_namespace, type_scope = member.type_text, member.namespace, member.scope
            type_entry = member.declaring_entry
        else:
            receiver_type = None
        if receiver_type is not None:
            type_name, project_types = _resolve_type(
                receiver_type, type_scope, type_namespace, type_index,
                enclosing_entry=type_entry, entries_by_id=entries_by_id,
                include_self_nested=True,
            )
            if type_name == "dynamic":
                return _unknown_receiver_target(call, candidates, method_shapes, from_type_id)
            if not type_name or type_name.rsplit(".", 1)[-1] in type_params:
                return None
            # A non-project type (BCL / another repo) can't own a project method: no edge here --
            # _external_callee turns it into a placeholder instead.
            return _unique_method(
                project_types or [], candidates, type_index, call.arg_count, method_shapes,
                static_call=False, entries_by_id=entries_by_id,
            )
        if call.receiver in type_params:
            return None  # `T.Create()` on a generic parameter: a type variable, not a project class `T`
        if _maybe_type_name(call.receiver, scope):
            # `Helper.Do()` (or `R.Create()` through `using R = Acme.Repo;`) -- a static call on a
            # project type; any other capitalized receiver is an external type or a property
            # inherited from an external base: no project method is reachable without semantics.
            _, target_types = _resolve_type(
                call.receiver, scope, from_namespace, type_index,
                enclosing_entry=caller, entries_by_id=entries_by_id,
                include_self_nested=True,
            )
            return _unique_method(
                target_types or [], candidates, type_index, call.arg_count, method_shapes,
                static_call=True, entries_by_id=entries_by_id,
            )
        return _unknown_receiver_target(call, candidates, method_shapes, from_type_id)

    same_type = [c for c in candidates if c[0] == from_type_id]
    if same_type:
        return _pick(same_type)
    caller = (entries_by_id or {}).get(from_type_id)
    if call.receiver is None and not call.chained and caller is not None:
        return _bare_call_target(call, caller, candidates, type_index, method_shapes or {}, scope, entries_by_id or {})
    same_namespace = [c for c in candidates if c[2] == from_namespace]
    return _pick(same_namespace or candidates)


def _bare_call_target(
    call: RawCall,
    caller: _TypeEntry,
    candidates: list[_Candidate],
    type_index: dict[str, list[_TypeEntry]],
    method_shapes: dict[str, _MethodShape],
    scope: _FileScope | None,
    entries_by_id: dict[str, _TypeEntry],
) -> tuple[str, str] | None:
    """The method a bare `Y()` binds when the caller's own type declares none: one the type inherits,
    else one of an enclosing type (or inherited by it), else a static one of a `using static` type. C#
    looks nowhere else, so a `Y` the project declares elsewhere is another method: what's left is a
    local function, a delegate, or a member of an external base or `using static` type. A type with an
    external base may inherit its `Y` from there, which comes before a `using static` one: no edge."""
    current: _TypeEntry | None = caller
    external_base = False
    while current is not None:
        owner_id = current.type_id
        found = _nearest_fitting(
            current, candidates, type_index,
            lambda c, owner_id=owner_id: (shape := method_shapes.get(c[1])) is None
            or (_fits(shape, call.arg_count, shape.is_static) and (shape.accessibility != "private" or c[0] == owner_id)),
            entries_by_id=entries_by_id,
        )
        if found:
            return _pick(found)
        external_base = external_base or _has_external_base(current, type_index, entries_by_id=entries_by_id)
        current = entries_by_id.get(current.parent_type_id) if current.parent_type_id else None
    if external_base:
        return None
    for namespace, names in scope.static_types if scope is not None else ():
        imported: set[str] = set()
        for name in names:
            _, types = _resolve_type(name, scope, namespace, type_index, entries_by_id=entries_by_id)
            if types is not None and len(types) == 1:
                imported.add(types[0].type_id)
        found = [
            c for c in candidates
            if c[0] in imported and ((shape := method_shapes.get(c[1])) is None or (
                _fits(shape, call.arg_count, static_call=True) and not shape.is_extension and shape.accessibility in _CALLABLE_FROM_ANYWHERE))
        ]
        if found:
            return _pick(found)
    return None


def _maybe_type_name(receiver: str, scope: _FileScope | None) -> bool:
    """Whether an undeclared receiver identifier may name a TYPE: capitalized by convention, or a
    `using` alias (`using console = System.Console;`) -- never a variable whose type we can't see."""
    return receiver[:1].isupper() or (scope is not None and receiver in scope.aliases)


def _unique_method(
    target_types: list[_TypeEntry],
    candidates: list[_Candidate],
    type_index: dict[str, list[_TypeEntry]],
    arg_count: int,
    method_shapes: dict[str, _MethodShape] | None,
    *,
    static_call: bool,
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> tuple[str, str] | None:
    """The method a call binds on the receiver's ONE project type -- None when the receiver's
    type name denotes several project types (C# itself can't resolve it: no edge, even if only one
    of them has a fitting method), or when no fitting method is found."""
    if len(target_types) != 1:
        return None
    targets = {
        target for target in (
            _method_on_type(
                t, candidates, type_index, arg_count, method_shapes,
                static_call=static_call, entries_by_id=entries_by_id,
            )
            for t in target_types
        ) if target is not None
    }
    return next(iter(targets)) if len(targets) == 1 else None


def _namespace_chain(namespace: str) -> list[str]:
    """`A.B.C` -> [A.B.C, A.B, A]: the enclosing namespaces, nearest first (as C# searches them)."""
    if not namespace:
        return []
    parts = namespace.split(".")
    return [".".join(parts[:i]) for i in range(len(parts), 0, -1)]


def _enclosing_namespaces(namespace: str) -> set[str]:
    """`A.B.C` -> {A, A.B, A.B.C}: code in a namespace sees its own and every parent's members."""
    return set(_namespace_chain(namespace))


def _receiver_type_candidates(
    name: str,
    type_index: dict[str, list[_TypeEntry]],
    from_namespace: str,
    scope: _FileScope | None,
    arity: int | None = None,
    enclosing_entry: _TypeEntry | None = None,
    entries_by_id: dict[str, _TypeEntry] | None = None,
    include_self_nested: bool = False,
    _visited_parents: frozenset[str] = frozenset(),
) -> list[_TypeEntry] | None:
    """The project types a receiver's simple type name can denote -- the C# lookup order
    approximated, level by level: the caller's own namespace, then each enclosing one nearest
    first, then the global namespace, then the imported namespaces, and only if no level has one
    -- and no visible well-known external type has that name -- any project type of that name.
    A well-known external type (bcl.TYPE_NAMESPACES) found at a level first makes it external
    (`[]`); one imported alongside an imported project type of that name makes the name ambiguous
    (None -- no edge, and no placeholder). Every distinct type of the winning level is returned
    (one declaration per type id, sorted) so the caller can tell an ambiguity from a match.
    `arity`: the generic arity written at the use site (`Repo<int>` -> 1), when known."""
    matches = [m for m in type_index.get(name, ()) if arity is None or len(m.raw_type.type_parameters) == arity]
    if not matches:
        return []
    if enclosing_entry is not None and entries_by_id is not None:
        parent_id = enclosing_entry.type_id if include_self_nested else enclosing_entry.parent_type_id
        visited = _visited_parents
        while parent_id is not None and parent_id not in visited:
            visited = visited | {parent_id}
            nested = [m for m in matches if m.parent_type_id == parent_id]
            if nested:
                return _distinct(nested)
            parent = entries_by_id.get(parent_id)
            if parent is not None:
                inherited = _inherited_nested_matches(
                    parent, matches, type_index, entries_by_id, visited,
                )
                if inherited:
                    return _distinct(inherited)
            parent_id = parent.parent_type_id if parent is not None else None
    external_namespaces = set(bcl.TYPE_NAMESPACES.get(name, ()))
    for namespace in (*_namespace_chain(from_namespace), ""):
        level = [m for m in matches if m.namespace == namespace and m.parent_type_id is None]
        if level:
            return _distinct(level)
        if namespace in external_namespaces:
            return []
    visible = scope.visible_namespaces if scope is not None else frozenset()
    imported = [m for m in matches if m.namespace in visible and m.parent_type_id is None]
    external_imported = bool(external_namespaces & visible)
    if imported:
        return None if external_imported else _distinct(imported)
    return [] if external_imported else _distinct(matches)


def _inherited_nested_matches(
    owner: _TypeEntry,
    matches: list[_TypeEntry],
    type_index: dict[str, list[_TypeEntry]],
    entries_by_id: dict[str, _TypeEntry],
    visited_parents: frozenset[str],
) -> list[_TypeEntry]:
    """Direct nested declarations matching `matches` inherited from `owner`'s base types."""
    seen_bases: set[str] = {owner.type_id}
    queue: list[_TypeEntry] = [owner]
    while queue:
        current = queue.pop(0)
        next_level: list[_TypeEntry] = []
        for part in _parts(current, type_index):
            for ref in part.raw_type.base_refs or part.raw_type.base_list:
                _, base_matches = _resolve_type(
                    ref, part.scope, part.namespace, type_index,
                    enclosing_entry=part, entries_by_id=entries_by_id,
                    _visited_parents=visited_parents,
                )
                if base_matches is None or len(base_matches) != 1:
                    continue
                base = base_matches[0]
                if base.type_id in seen_bases or base.type_id in visited_parents:
                    continue
                if owner.kind != "Interface" and base.kind == "Interface":
                    continue
                seen_bases.add(base.type_id)
                next_level.append(base)
        found = [
            m
            for base in next_level
            for m in matches
            if m.parent_type_id == base.type_id
        ]
        if found:
            return found
        queue.extend(next_level)
    return []


def _distinct(entries: list[_TypeEntry]) -> list[_TypeEntry]:
    return sorted({m.type_id: m for m in entries}.values(), key=lambda m: m.type_id)


def _project_types_for(
    type_name: str,
    type_index: dict[str, list[_TypeEntry]],
    from_namespace: str,
    scope: _FileScope | None,
    arity: int | None = None,
    enclosing_entry: _TypeEntry | None = None,
    entries_by_id: dict[str, _TypeEntry] | None = None,
    segment_arities: list[int | None] | None = None,
    include_self_nested: bool = False,
    _visited_parents: frozenset[str] = frozenset(),
) -> list[_TypeEntry] | None:
    """The project types a normalized (alias-expanded) receiver type name denotes (None:
    ambiguous with a visible external type). A simple name goes through the lookup order of
    _receiver_type_candidates; a dotted one (`Acme.Data.Repo`, `Data.Repo` from inside `Acme`,
    `Outer.Inner` with `Outer`'s namespace imported) must equal a project type's qualified name,
    either as written or relative to a namespace the scope sees -- so `System.Text.StringBuilder`
    is never a project `Acme.StringBuilder`."""
    if "." not in type_name:
        return _receiver_type_candidates(
            type_name, type_index, from_namespace, scope, arity,
            enclosing_entry=enclosing_entry, entries_by_id=entries_by_id,
            include_self_nested=include_self_nested,
            _visited_parents=_visited_parents,
        )
    simple = type_name.rsplit(".", 1)[-1]
    reachable = {type_name} | {
        f"{ns}.{type_name}"
        for ns in _enclosing_namespaces(from_namespace) | (scope.visible_namespaces if scope is not None else frozenset())
    }
    return _distinct([
        m for m in type_index.get(simple, ())
        if m.qualified_name in reachable
        and (arity is None or len(m.raw_type.type_parameters) == arity)
        and _matches_enclosing_arities(m, segment_arities, entries_by_id)
    ])


def _strip_comments(type_text: str) -> str:
    """Replace C# block and line comments with spaces so type splitting ignores comment punctuation."""
    out: list[str] = []
    i = 0
    n = len(type_text)
    while i < n:
        ch = type_text[i]
        if ch in ('"', "'"):
            out.append(ch)
            i += 1
            while i < n:
                cur = type_text[i]
                out.append(cur)
                if cur == "\\" and i + 1 < n:
                    out.append(type_text[i + 1])
                    i += 2
                    continue
                i += 1
                if cur == ch:
                    break
        elif type_text.startswith("//", i):
            while i < n and type_text[i] not in "\r\n":
                out.append(" ")
                i += 1
        elif type_text.startswith("/*", i):
            out.append("  ")
            i += 2
            while i < n and not type_text.startswith("*/", i):
                out.append(" ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_type_segments(type_text: str) -> list[str]:
    """Split `type_text` on `.` outside `<>`, `()`, and `[]`."""
    text = _strip_comments(type_text).strip().removeprefix("global::").rstrip("?").strip()
    if not text:
        return []
    parts: list[str] = []
    angle = nested = start = 0
    for i, ch in enumerate(text):
        if ch == "<":
            angle += 1
        elif ch == ">":
            angle = max(0, angle - 1)
        elif ch in "([":
            nested += 1
        elif ch in ")]":
            nested = max(0, nested - 1)
        elif ch == "." and angle == 0 and nested == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _segment_arities(type_text: str) -> list[int | None]:
    return [_generic_arity(part) for part in _split_type_segments(type_text)]


def _matches_enclosing_arities(
    entry: _TypeEntry,
    segment_arities: list[int | None] | None,
    entries_by_id: dict[str, _TypeEntry] | None,
) -> bool:
    if not segment_arities or entries_by_id is None or entry.parent_type_id is None:
        return True
    idx = len(segment_arities) - 2
    parent_id = entry.parent_type_id
    while parent_id is not None:
        if idx < 0:
            return False
        parent = entries_by_id.get(parent_id)
        if parent is None:
            break
        expected = segment_arities[idx]
        if expected is not None and len(parent.raw_type.type_parameters) != expected:
            return False
        parent_id = parent.parent_type_id
        idx -= 1
    return True


def _generic_arity(type_text: str) -> int | None:
    """The generic arity written on a type's LAST segment: `Repo<int>` -> 1, `Outer<int>.Inner` ->
    0, `Dictionary<K, List<V>>?` -> 2, `Repo<(int, string)>` / `Repo<int[,]>` -> 1. None for what
    isn't a plain named type (array, tuple)."""
    text = type_text.strip().rstrip("?").strip()
    if not text or text.startswith("(") or text.endswith("]"):
        return None
    if not text.endswith(">"):
        return 0
    angle, nested, commas = 0, 0, 0  # nested: () / [] depth inside the type arguments
    for ch in reversed(text):
        if ch == ">":
            angle += 1
        elif ch == "<":
            angle -= 1
            if angle == 0:
                return commas + 1
        elif ch in ")]":
            nested += 1
        elif ch in "([":
            nested -= 1
        elif ch == "," and angle == 1 and nested == 0:
            commas += 1
    return None


def _unknown_receiver_target(
    call: RawCall,
    candidates: list[_Candidate],
    method_shapes: dict[str, _MethodShape] | None,
    from_type_id: str = "",
) -> tuple[str, str] | None:
    """Tier 2 of _resolve_call: the project method an untyped receiver's call can reach -- when
    exactly ONE instance method of that name can take the call's argument count -- or None when
    there is none or several (even overloads of one type: which one binds is a type question), or
    when the name is a common BCL method the receiver may just as well be calling. A private or
    protected method counts only on the caller's own type (nowhere else could the call reach it). Extension
    methods are never candidates here (whether one applies is a type question -- the deep pass's)."""
    if call.name in bcl.COMMON_METHOD_NAMES:
        return None
    shapes = method_shapes or {}
    fitting = {
        c[1]: c for c in candidates
        if (shape := shapes.get(c[1])) is not None and _fits(shape, call.arg_count, static_call=False)
        and (shape.accessibility in _CALLABLE_FROM_ANYWHERE or c[0] == from_type_id)
    }
    return _pick(list(fitting.values())) if len(fitting) == 1 else None


# Accessibility that lets an unrelated type call a method (the untyped rule's caller is unrelated
# to the candidate's type, except when it IS that type).
_CALLABLE_FROM_ANYWHERE = frozenset({"public", "internal", "protected internal"})


def _parts(entry: _TypeEntry, type_index: dict[str, list[_TypeEntry]]) -> list[_TypeEntry]:
    """Every declaration of `entry`'s type -- a `partial` type's members and bases are spread
    over its parts, possibly in several files."""
    return [m for m in type_index.get(entry.name, ()) if m.type_id == entry.type_id] or [entry]


def _project_bases(
    entry: _TypeEntry,
    type_index: dict[str, list[_TypeEntry]],
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> list[_TypeEntry]:
    """The project base types/interfaces of `entry`'s type (all parts), each base reference resolved
    as written (`Alpha.Base<int>`, or `Base` through its declaring part's namespace and usings, by
    arity). A reference that could mean two project types is skipped -- no guessing which one."""
    bases: list[_TypeEntry] = []
    for part in _parts(entry, type_index):
        for ref in part.raw_type.base_refs or part.raw_type.base_list:
            _, matches = _resolve_type(
                ref, part.scope, part.namespace, type_index,
                enclosing_entry=part, entries_by_id=entries_by_id,
            )
            if matches is not None and len(matches) == 1:
                bases.append(matches[0])
    return bases


def _has_external_base(
    entry: _TypeEntry,
    type_index: dict[str, list[_TypeEntry]],
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> bool:
    """Whether `entry`'s type extends, itself or through its project base classes, a class the project
    doesn't declare. An external interface (told by its `I...` name, or as any base of a struct) doesn't
    count: it gives no members."""
    if _is_value_kind(entry):
        return False
    seen: set[str] = set()
    queue = [entry]
    while queue:
        current = queue.pop()
        if current.type_id in seen:
            continue
        seen.add(current.type_id)
        for part in _parts(current, type_index):
            for ref in part.raw_type.base_refs or part.raw_type.base_list:
                name, matches = _resolve_type(
                    ref, part.scope, part.namespace, type_index,
                    enclosing_entry=part, entries_by_id=entries_by_id,
                )
                if not matches and _classify_base_entry(name.rsplit(".", 1)[-1], {}) == "EXTENDS":
                    return True
        queue.extend(
            base for base in _project_bases(current, type_index, entries_by_id=entries_by_id)
            if base.kind != "Interface"
        )
    return False


def _method_on_type(
    target: _TypeEntry,
    candidates: list[_Candidate],
    type_index: dict[str, list[_TypeEntry]],
    arg_count: int | None = None,
    method_shapes: dict[str, _MethodShape] | None = None,
    *,
    static_call: bool = False,
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> tuple[str, str] | None:
    """The fitting candidate declared on `target` itself, else on its nearest project base class
    (breadth-first, cycle-safe) -- an inherited `repo.GetById()` binds to the base that declares it,
    which is also the method Roslyn's semantic model reports. Base INTERFACES are followed only
    for an interface receiver: a class doesn't expose its interfaces' (default) members as its own.
    A candidate fits when it has the call's form (instance vs static) and can take its
    `arg_count`: C# binds `d.Work()` to `Base.Work()`, not to `Derived.Work(int)`. None when no
    type in the chain has a fitting one (the call may be an extension method, or something this
    pass misjudged), and when the nearest type with fitting ones has several (overload resolution
    by argument TYPE is the deep pass's)."""
    shapes = method_shapes or {}
    fitting = _nearest_fitting(
        target, candidates, type_index,
        lambda c: arg_count is None or _fits(shapes.get(c[1]), arg_count, static_call),
        entries_by_id=entries_by_id,
    )
    return _pick(fitting) if len(fitting) == 1 else None


def _nearest_fitting(
    target: _TypeEntry,
    candidates: list[_Candidate],
    type_index: dict[str, list[_TypeEntry]],
    accepts,
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> list[_Candidate]:
    """The distinct candidates `accepts` admits on the NEAREST inheritance level of `target` that has
    any: `target` itself, else its project base classes (base interfaces only for an interface
    target), level by level -- every type at one distance competes (an interface's two base
    interfaces may both offer a fitting overload), and a shared ancestor is visited once. An
    override on `target` wins over the base method it overrides (it is nearer)."""
    follow_interfaces = target.kind == "Interface"
    seen: set[str] = set()
    level = [target]
    while level:
        level = [t for t in {t.type_id: t for t in level if t.type_id not in seen}.values()]
        seen.update(t.type_id for t in level)
        level_ids = {t.type_id for t in level}
        fitting = {c[1]: c for c in candidates if c[0] in level_ids and accepts(c)}
        if fitting:
            return list(fitting.values())
        level = [
            b for t in level for b in _project_bases(t, type_index, entries_by_id=entries_by_id)
            if follow_interfaces or b.kind != "Interface"
        ]
    return []


def _member_types(
    entry: _TypeEntry,
    type_index: dict[str, list[_TypeEntry]],
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> dict[str, _MemberType]:
    """name -> declared type of every field/property (and record positional parameter) visible as a
    bare receiver inside `entry`'s methods: its own (from every partial part) first, then those
    inherited from project base classes (nearest wins), so `_repo.Get()` in a subclass types `_repo`
    from the base -- read in the namespace and usings of the part that declares it. A `dynamic`
    member is kept with an empty type (it still shadows an inherited one; its calls are untyped).
    A name an `#if` and its `#else` type differently is read as in `entry`'s own branch, else as in the first."""
    member_types: dict[str, _MemberType] = {}
    seen: set[str] = set()
    queue = [entry]
    while queue:
        current = queue.pop(0)
        if current.type_id in seen:
            continue
        seen.add(current.type_id)
        for part in sorted(_parts(current, type_index),
                           key=lambda p: (p is not entry, _reading(p) != _reading(entry), _reading(p))):
            raw_type = part.raw_type
            for name, type_text in (
                *((f.name, f.type) for f in raw_type.fields),
                *((p.name, p.type) for p in raw_type.properties),
                *((p.name, p.type) for p in raw_type.positional_parameters),
            ):
                if type_text and name not in member_types:
                    member_types[name] = _MemberType(
                        "" if type_text == "dynamic" else type_text,
                        part.namespace,
                        part.scope,
                        declaring_entry=part,
                    )
        queue.extend(
            base for base in _project_bases(current, type_index, entries_by_id=entries_by_id)
            if base.kind != "Interface"
        )
    return member_types


def _type_params_in_scope(
    entry: _TypeEntry, type_index: dict[str, list[_TypeEntry]], entries_by_id: dict[str, _TypeEntry]
) -> frozenset[str]:
    """Generic type parameters of `entry` and every type enclosing it -- a receiver typed `T` is a
    type variable, never an external type."""
    names: set[str] = set()
    current: _TypeEntry | None = entry
    while current is not None:
        names.update(name for part in _parts(current, type_index) if _reading(part) == _reading(entry)
                     for name in part.raw_type.type_parameters)
        current = entries_by_id.get(current.parent_type_id) if current.parent_type_id else None
    return frozenset(names)


_EXTERNALLY_VISIBLE = frozenset({"public", "protected", "protected internal"})


def _externally_visible(accessibility: str) -> bool:
    """Whether a member is reachable from another assembly/repo (so worth a cross-repo linkage
    key). `internal`/`private`/`private protected` are assembly- or type-scoped and never are."""
    return accessibility in _EXTERNALLY_VISIBLE


_GENERIC_ARGS_RE = re.compile(r"<[^<>]*>")


def _normalize_type(type_text: str) -> str:
    """The dotted type name inside a declared-type string, generic arguments/nullable
    annotation/pointer stripped: `List<Foo>` -> `List`, `Outer<int>.Inner?` -> `Outer.Inner`,
    `System.Text.StringBuilder` -> unchanged. An array is `System.Array` (what its members are
    declared on, as Roslyn reports them); a tuple `(int, string)` is "" (no nameable type).
    Keeps dots (they may carry the namespace) so a linkage key is as qualified as the source was.
    (A nullable VALUE type is told apart in _resolve_type, once aliases are expanded.)"""
    text = _strip_comments(type_text).strip()
    if not text or text.startswith("("):
        return ""
    text = text.removeprefix("global::")
    while "<" in text:
        stripped = _GENERIC_ARGS_RE.sub("", text)
        if stripped == text:
            return ""  # unbalanced -- not a type we can name
        text = stripped
    if "[" in text:
        return "System.Array"
    return "".join(text.replace("*", "").replace("?", "").split())


_SYSTEM_VALUE_TYPES = frozenset(v for k, v in bcl.KEYWORD_TYPES.items() if k not in ("string", "object"))


def _resolve_type(
    type_text: str, scope: _FileScope | None, namespace: str, type_index: dict[str, list[_TypeEntry]],
    *, enclosing_entry: _TypeEntry | None = None, entries_by_id: dict[str, _TypeEntry] | None = None,
    include_self_nested: bool = False,
    _visited_parents: frozenset[str] = frozenset(),
) -> tuple[str, list[_TypeEntry] | None]:
    """A declared type text, read in `scope`/`namespace` -> (name, project types it denotes).

    `name` is the dotted name to look up / placeholder: normalized, alias-expanded (with the
    generic arity taken from the alias TARGET -- `using R = Acme.Repo<int>;` makes `R` a
    `Repo<T>`), "dynamic" for a dynamically bound type, "" for an unnameable one. A nullable VALUE
    type -- `int?`, `System.Int32?`, `DateTime?`, `System.DateTime?`, an alias of one, a project
    struct/enum however spelled -- is `System.Nullable`: its members are Nullable<T>'s (as Roslyn
    names them), unlike `string?`'s, a reference annotation that stays String's. The project types
    come from _project_types_for (None: ambiguous with a visible external type)."""
    name = _normalize_type(type_text)
    stripped_text = _strip_comments(type_text)
    is_global = stripped_text.lstrip().startswith("global::")
    used_alias = False
    arity = _generic_arity(stripped_text)
    segment_arities = _segment_arities(stripped_text) if "." in name else None
    if scope is not None and name and not is_global:
        head, _, rest = name.partition(".")
        target = scope.aliases.get(head)
        if target is not None:
            used_alias = True
            name = _expand_alias(name, scope.aliases)
            stripped_target = _strip_comments(target)
            is_global = stripped_target.lstrip().startswith("global::")
            if not rest:
                arity = _generic_arity(stripped_target)
                segment_arities = _segment_arities(stripped_target) if "." in name else None
            else:
                written_segs = _split_type_segments(stripped_text)
                segment_arities = [*_segment_arities(stripped_target), *[_generic_arity(s) for s in written_segs[1:]]]
    if not name:
        return "", []
    if name == "dynamic":
        return name, []
    project_types = _project_types_for(
        name,
        type_index,
        "" if is_global else namespace,
        None if is_global else scope,
        arity,
        enclosing_entry=None if (is_global or used_alias) else enclosing_entry,
        entries_by_id=entries_by_id,
        segment_arities=segment_arities,
        include_self_nested=False if (is_global or used_alias) else include_self_nested,
        _visited_parents=_visited_parents,
    )
    text = stripped_text.strip()
    if text.endswith("?") and not text.rstrip("?").rstrip().endswith("]"):
        if _is_bcl_value_type(name) or (project_types is not None and len(project_types) == 1 and _is_value_kind(project_types[0])):
            return "System.Nullable", []
    return name, project_types


def _is_bcl_value_type(name: str) -> bool:
    """A keyword value type or its System name, or a catalogued BCL struct bare or qualified by
    its catalogued namespace."""
    if name in bcl.VALUE_TYPES or name in _SYSTEM_VALUE_TYPES:
        return True
    namespace, _, simple = name.rpartition(".")
    return bool(namespace) and simple in bcl.VALUE_TYPES and namespace in bcl.TYPE_NAMESPACES.get(simple, ())


def _is_value_kind(entry: _TypeEntry) -> bool:
    return entry.kind in ("Struct", "Enum") or (entry.kind == "Record" and entry.raw_type.is_value_type)


def _expand_alias(type_name: str, aliases: dict[str, str]) -> str:
    """`using Http = System.Net.Http.HttpClient;` makes `Http` (and `Http.Inner`) name the target."""
    head, _, rest = type_name.partition(".")
    target = aliases.get(head)
    if target is None:
        return type_name
    target = _normalize_type(target)
    return f"{target}.{rest}" if rest and target else target or type_name


def _qualify_type(type_name: str, scope: _FileScope, from_namespace: str) -> str:
    """Namespace-qualify an EXTERNAL type name where the file's usings determine it, so the fast
    pass's placeholder id matches the Roslyn deep pass's (and a defining repo's linkage key):
    `HttpClient` under `using System.Net.Http;` -> `System.Net.Http.HttpClient`; `string` ->
    `System.String`. A name already written dotted is kept as written. A name not in the
    well-known table (bcl.py), or visible from more than one of its namespaces, stays bare --
    guessing a namespace would make a confidently wrong id."""
    keyword = bcl.KEYWORD_TYPES.get(type_name)
    if keyword is not None:
        return keyword
    if "." in type_name:
        return type_name
    namespaces = bcl.TYPE_NAMESPACES.get(type_name)
    if not namespaces:
        return type_name
    visible = scope.visible_namespaces
    # Code inside `namespace System.Foo` sees `System`'s types without a using.
    enclosing = _enclosing_namespaces(from_namespace)
    hits = [ns for ns in namespaces if ns in visible or ns in enclosing]
    return f"{hits[0]}.{type_name}" if len(hits) == 1 else type_name


def _csharp_origin(qualified_type: str) -> str:
    """Coarse provenance for an unresolved callee (ADR 0004): `stdlib` for the BCL
    (System.*/Microsoft.*), else `external` -- the candidate a sibling-repo ingest could heal."""
    root = qualified_type.split(".", 1)[0]
    return "stdlib" if root in ("System", "Microsoft") else "external"


def _external_callee(
    call: RawCall,
    from_namespace: str,
    type_index: dict[str, list[_TypeEntry]],
    member_types: dict[str, _MemberType],
    scope: _FileScope | None = None,
    type_params: frozenset[str] = frozenset(),
    extensions: dict[str, list[tuple[str, _MethodShape]]] | None = None,
    enclosing_entry: _TypeEntry | None = None,
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> tuple[str, str, str] | None:
    """For a call that didn't resolve to a project method, decide whether it names an *external*
    callee whose receiver type we can name -- returning (qualified_name, short_name, origin) for a
    placeholder -- or None to skip.

    The receiver's type comes from (in C#'s own lookup order) a local/parameter declaration, a
    field/property (read in the scope of the type declaring it), or the receiver itself read as a
    type name (`Console.WriteLine()`); it is then alias-expanded and namespace-qualified from the
    usings where that's determinable (_qualify_type).

    Skips (no placeholder) when:
    * the receiver is unnameable (a bare/`this` call, or a receiver too complex for RawCall to
      name) -- an unresolved bare call is a dangling *project* reference, not an external one;
    * the receiver is a local whose type can't be inferred, or a lower-case identifier that is
      neither a local nor a member -- a variable's NAME is never its type;
    * the receiver's type is a generic type parameter;
    * the receiver's type IS a project type -- then a missing member is intra-project dangling,
      left dropped exactly as before (the ADR guard); or
    * the receiver's type name is ambiguous between a project type and a visible external one; or
    * a project EXTENSION method the caller can see (its namespace visible) and that takes this
      many arguments has the called name (`services.AddAcme()`): the call may well be that project
      method, which this pass doesn't bind (the deep pass does) -- and a placeholder
      `IServiceCollection.AddAcme` would be a wrong edge."""
    if call.receiver is None or call.receiver == "this" or call.receiver_type_variable:
        return None
    scope = scope or _FileScope(bcl.IMPLICIT_USINGS, {})
    caller_scope = scope  # extensions are looked up where the CALL is written
    type_namespace = from_namespace
    type_entry = enclosing_entry
    if call.receiver_local:
        receiver_type_text = call.receiver_type
    elif call.receiver in member_types:
        member = member_types[call.receiver]  # `_x.Y()` -> _x's declared type, in its declaring scope
        receiver_type_text, type_namespace, scope = member.type_text, member.namespace, member.scope or scope
        type_entry = member.declaring_entry
    elif call.receiver in bcl.KEYWORD_TYPES or _maybe_type_name(call.receiver, scope):
        receiver_type_text = call.receiver  # a static call on a type name, e.g. `Console.WriteLine()`
    else:
        receiver_type_text = None  # a variable we couldn't see declared -- never a type name
    if not receiver_type_text:
        return None
    type_name_receiver = not call.receiver_local and call.receiver not in member_types
    receiver_type, project_types = _resolve_type(
        receiver_type_text, scope, type_namespace, type_index,
        enclosing_entry=type_entry, entries_by_id=entries_by_id,
        include_self_nested=True,
    )
    if not receiver_type or receiver_type == "dynamic":
        return None
    simple = receiver_type.rsplit(".", 1)[-1]
    if simple in type_params:
        return None
    if project_types is None or project_types:
        return None  # ambiguous, or a project type missing this member (intra-project dangling)
    qualified_type = _qualify_type(receiver_type, scope, type_namespace)
    # An instance receiver -- or an undeclared capitalized one we can't tell from an inherited
    # property -- may be calling a project extension of that name; a receiver that names a known
    # type (`Int32.TryParse`, `Console.WriteLine`, an alias) can't be (an extension needs an instance).
    known_type = type_name_receiver and (
        qualified_type != receiver_type or call.receiver in bcl.KEYWORD_TYPES or call.receiver in scope.aliases
    )
    if not known_type and _visible_extension(call, extensions or {}, from_namespace, caller_scope):
        return None
    receiver_type = qualified_type
    qualified = f"{receiver_type}.{call.name}"
    return qualified, call.name, _csharp_origin(receiver_type)


def _project_or_type_variable_receiver(
    call: RawCall,
    from_namespace: str,
    type_index: dict[str, list[_TypeEntry]],
    member_types: dict[str, _MemberType],
    scope: _FileScope | None,
    type_params: frozenset[str],
    enclosing_entry: _TypeEntry | None = None,
    entries_by_id: dict[str, _TypeEntry] | None = None,
) -> bool:
    """Whether a call's receiver is known NOT to be an HttpClient: a type variable, or a receiver
    whose type is a project type (or a name that may be one -- ambiguous)."""
    if call.receiver_type_variable or call.receiver in type_params:
        return True
    namespace = from_namespace
    type_entry = enclosing_entry
    if call.receiver_local:
        text = call.receiver_type
    elif call.receiver in member_types:
        member = member_types[call.receiver]
        text, namespace, scope = member.type_text, member.namespace, member.scope or scope
        type_entry = member.declaring_entry
    elif _maybe_type_name(call.receiver, scope):
        text = call.receiver
    else:
        return False
    if not text:
        return False
    name, project_types = _resolve_type(
        text, scope, namespace, type_index,
        enclosing_entry=type_entry, entries_by_id=entries_by_id,
        include_self_nested=True,
    )
    return name.rsplit(".", 1)[-1] in type_params or project_types is None or bool(project_types)


def _visible_extension(
    call: RawCall, extensions: dict[str, list[tuple[str, _MethodShape]]], from_namespace: str, scope: _FileScope
) -> bool:
    """Whether a project extension method named like `call` could be what it calls: its namespace
    is visible from the caller (global, enclosing or imported) and it takes the call's arguments
    plus the receiver."""
    enclosing = _enclosing_namespaces(from_namespace)
    return any(
        (not namespace or namespace in enclosing or namespace in scope.visible_namespaces)
        and _fits(shape, call.arg_count + 1, static_call=True)
        for namespace, shape in extensions.get(call.name, ())
    )


def _external_method_node(eid: str, short_name: str, qualified_name: str, origin: str) -> GraphNode:
    """A placeholder for an unresolved call, keyed by its cross-repo linkage so a later ingest of
    the defining repo folds it in (ADR 0004). Shape mirrors a real Method so the same CALLS
    queries reach it; `resolved:false` + `origin` mark it."""
    return GraphNode("Method", {"id": eid}, {
        "name": short_name,
        "qualified_name": qualified_name,
        "resolved": False,
        "origin": origin,
        "linkage_key": eid,
    })


# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them): enough to cite every site of
# a normal call relationship, bounded so a generated/huge function can't bloat one edge.
_MAX_CALL_LINES = 20


def _emit_calls(
    entry: _TypeEntry,
    method_index: dict[str, list[_Candidate]],
    type_index: dict[str, list[_TypeEntry]],
    emitted_externs: set[str],
    entries_by_id: dict[str, _TypeEntry],
    method_shapes: dict[str, _MethodShape],
    extensions: dict[str, list[tuple[str, _MethodShape]]] | None,
    call_edges: dict[tuple[str, str], GraphEdge],
    call_lines: dict[tuple[str, str], set[int]],
) -> Iterator[GraphNode | GraphEdge]:
    """Yield the entry's HTTP seam and external placeholder nodes; its CALLS edges go to `call_edges` (one per
    (caller id, target id)) and their call-site lines to `call_lines`, for `resolve` to complete and yield."""
    scope = entry.scope
    member_types = _member_types(entry, type_index, entries_by_id=entries_by_id)
    type_type_params = _type_params_in_scope(entry, type_index, entries_by_id)

    for method in entry.raw_type.methods:
        method_id = _method_id(entry.type_id, method)
        type_params = type_type_params | frozenset(method.type_parameters)
        for call in method.calls:
            target = _resolve_call(
                call, entry.type_id, entry.namespace, method_index, type_index, member_types, type_params, method_shapes,
                scope, entries_by_id,
            )
            # An HttpClient-shaped call (`GetAsync("api/x")`) is the route seam -- unless its receiver
            # binds it to a project method (`store.GetAsync<Item>("cache/items")` on a project
            # store), which it then calls, as Roslyn (which detects HttpClient calls by type) reports
            # it too. A bare call counts only on the caller's own type or bases, and only when that
            # method can take the call's arguments: tier 3's name-only pick of some unrelated
            # `Cache.GetAsync`, or a `GetAsync(int, int)`, must not hide a real route.
            if call.http_url:
                if call.receiver in (None, "this"):
                    # A bare / `this.` call binds the method of the caller's own type chain that
                    # can take it, nearest level first (an override beats the base method), and
                    # only one it can reach (a base's private method can't be); `this.` takes
                    # instance methods only. One -> CALLS; several at that level -> a project call
                    # we can't pin down, no edge and no route; none -> the inherited HttpClient
                    # call, i.e. the route.
                    instance_only = call.receiver == "this"
                    own = _nearest_fitting(
                        entry, method_index.get(call.name, []), type_index,
                        lambda c: (shape := method_shapes[c[1]]) is not None
                        and (not (instance_only and shape.is_static))
                        and _fits(shape, call.arg_count, static_call=shape.is_static)
                        and (shape.accessibility != "private" or c[0] == entry.type_id),
                        entries_by_id=entries_by_id,
                    )
                    if len(own) > 1:
                        continue
                    target = _pick(own) if own else None
                elif target is None and _project_or_type_variable_receiver(
                    call, entry.namespace, type_index, member_types, scope, type_params,
                    enclosing_entry=entry, entries_by_id=entries_by_id,
                ):
                    continue  # an unresolved call on a project type / type variable: not HttpClient
                if target is None:
                    yield from _emit_http_call(method_id, call, emitted_externs)
                    continue
            if target is not None:
                _, target_method_id = target
                # `resolution` is the shared provenance key on CALLS across ingestors (Python/C use
                # it too). The tree-sitter engine is name-based, so "name" -- the Roslyn deep pass
                # re-emits the same edge with a stronger value (e.g. "di-resolved").
                key = (method_id, target_method_id)
                call_lines[key].add(call.line)
                if key not in call_edges:
                    call_edges[key] = GraphEdge("CALLS", "Method", {"id": method_id}, "Method",
                                                {"id": target_method_id}, {"resolution": "name"})
                continue
            # Unresolved (ADR 0004): if we can name the callee's receiver type and it's NOT a
            # project type (a BCL call like Console.WriteLine, or a method from a repo not in this
            # ingest), surface it as a placeholder Method keyed by its cross-repo linkage, reached
            # by an ordinary CALLS edge. A later ingest of the defining repo heals it in place.
            external = _external_callee(
                call, entry.namespace, type_index, member_types, scope, type_params, extensions,
                enclosing_entry=entry, entries_by_id=entries_by_id,
            )
            if external is None:
                continue  # unnameable receiver, or a missing member of a *project* type (dangling)
            qualified, short_name, origin = external
            eid = ids.extern_method_key(qualified)
            if eid not in emitted_externs:
                emitted_externs.add(eid)
                yield _external_method_node(eid, short_name, qualified, origin)
            key = (method_id, eid)
            call_lines[key].add(call.line)
            if key not in call_edges:
                call_edges[key] = GraphEdge("CALLS", "Method", {"id": method_id}, "Method", {"id": eid},
                                            {"resolution": "external"})


def _emit_http_call(method_id: str, call: RawCall, emitted_externs: set[str]) -> Iterator[GraphNode | GraphEdge]:
    """ADR 0006: materialize an HttpClient call as `Method -CALLS_API-> APIEndpoint{resolved:false}`,
    a route-keyed placeholder (shared core key, so C# and TS callers converge). The stitch hook
    resolves it to the handler across repos."""
    route = http_seam.normalize_route(call.http_url or "")
    if not route:
        return
    verb = (call.http_method or "ANY").upper()
    endpoint_id = http_seam.endpoint_placeholder_key(verb, route)
    if endpoint_id not in emitted_externs:
        emitted_externs.add(endpoint_id)
        yield GraphNode("APIEndpoint", {"id": endpoint_id},
                        {"name": f"{verb} {route}", "route": route, "http_method": verb,
                         "resolved": False, "provenance": "http-derived"})
    yield GraphEdge("CALLS_API", "Method", {"id": method_id}, "APIEndpoint", {"id": endpoint_id},
                    {"resolution": "name", "provenance": "http-derived"})


def _route_template(attributes: list[RawAttribute]) -> str | None:
    for attribute in attributes:
        if attribute.name == "Route" and attribute.arguments:
            return attribute.arguments[0]
    return None


def _action_name(attributes: list[RawAttribute]) -> str | None:
    """The `[ActionName("X")]` override that renames the routable action -- the name the MVC
    routing (and thus a view's Url.Action / grid transport) targets, distinct from the C#
    method name. None when absent (the action name is then the method name)."""
    for attribute in attributes:
        if attribute.name in ("ActionName", "ActionNameAttribute") and attribute.arguments:
            return attribute.arguments[0].strip("\"'")
    return None


def _endpoint_route(class_route: str | None, method_route: str | None, controller_name: str) -> str | None:
    parts = [p.strip("/") for p in (class_route, method_route) if p]
    if not parts:
        return None
    controller_token = controller_name[: -len("Controller")] if controller_name.endswith("Controller") else controller_name
    route = "/".join(parts)
    return route.replace("[controller]", controller_token).replace("[Controller]", controller_token)


def _emit_endpoints(
    entry: _TypeEntry,
    controller_like: set[str],
    type_index: dict[str, list[_TypeEntry]],
    final_label_by_type_id: dict[str, str],
) -> Iterator[GraphNode | GraphEdge]:
    if entry.type_id not in controller_like:
        return
    class_route = _route_template(entry.raw_type.attributes)

    for method in entry.raw_type.methods:
        http_attribute = _http_verb_attribute(method.attributes)
        if http_attribute is None:
            continue
        method_route = http_attribute.arguments[0] if http_attribute.arguments else None
        route = _endpoint_route(class_route, method_route, entry.name)
        if route is None:
            # Convention-routed action (no attribute route, e.g. classic MVC `[HttpPost] Save`): its
            # URL is `/Controller/Action`, which we can't form here without guessing. The stitch hook
            # resolves a caller to it by that convention and links the caller's own route-keyed node,
            # so emitting a routeless endpoint here would only DUPLICATE that node. Leave it to the seam.
            continue
        verb = _HTTP_VERB_ATTRIBUTES[http_attribute.name]
        route = http_seam.normalize_route(route)
        method_id = _method_id(entry.type_id, method)
        # Route-keyed id (shared core key), NOT `{method_id}.endpoint`: a caller reaching this same
        # route+verb materializes the identical id, so declaration and call converge on ONE node
        # instead of two (ADR 0006).
        endpoint_id = http_seam.endpoint_placeholder_key(verb, route)

        yield GraphNode(
            "APIEndpoint",
            {"id": endpoint_id},
            {"route": route, "http_method": verb, "name": method.name},
        )
        yield GraphEdge("EXPOSES_ENDPOINT", "Method", {"id": method_id}, "APIEndpoint", {"id": endpoint_id})

        for param in method.parameters:
            for name in _referenced_type_names(param.type):
                target = _resolve_target(name, type_index, entry.namespace)
                if target is not None and final_label_by_type_id.get(target.type_id) == "DTO":
                    yield GraphEdge("ACCEPTS", "APIEndpoint", {"id": endpoint_id}, "DTO", {"id": target.type_id})

        for name in _referenced_type_names(method.return_type):
            target = _resolve_target(name, type_index, entry.namespace)
            if target is not None and final_label_by_type_id.get(target.type_id) == "DTO":
                yield GraphEdge("RETURNS", "APIEndpoint", {"id": endpoint_id}, "DTO", {"id": target.type_id})
