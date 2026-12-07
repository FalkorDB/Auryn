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


@dataclass(frozen=True)
class _MethodShape:
    """How a method can be called -- for arity-disambiguating a call, and for deciding whether an
    extension method applies to a receiver."""
    min_args: int
    max_args: int | None  # None: a `params` array takes any number
    instance_callable: bool  # an instance method, or an extension method (`this` first parameter)
    is_extension: bool
    this_type: str = ""  # an extension method's `this` parameter type, as declared
    type_parameters: frozenset[str] = frozenset()  # the method's own (`this T x` accepts anything)


def _method_shape(method: RawMethod) -> _MethodShape:
    params = method.parameters[1:] if method.is_extension else method.parameters
    required = sum(1 for p in params if not p.has_default and p.direction != "PARAMS")
    has_params_array = any(p.direction == "PARAMS" for p in params)
    instance = method.kind == "ORDINARY" and ("static" not in method.modifiers or method.is_extension)
    return _MethodShape(
        required, None if has_params_array else len(params), instance, method.is_extension,
        (method.parameters[0].type or "") if method.is_extension and method.parameters else "",
        frozenset(method.type_parameters),
    )


def _fits(shape: _MethodShape | None, arg_count: int, static_call: bool = False) -> bool:
    """Whether a call with `arg_count` arguments can bind `shape` -- an extension method called
    statically (`Ext.M(x, y)`) passes its `this` argument explicitly. Unknown shape: assume yes."""
    if shape is None:
        return True
    n = arg_count - 1 if static_call and shape.is_extension else arg_count
    return shape.min_args <= n and (shape.max_args is None or n <= shape.max_args)


@dataclass(frozen=True)
class _FileScope:
    """What a type's `using` directives make visible -- enough to namespace-qualify an external
    receiver type (see _qualify_type) and to tell which project namespaces (so which extension
    methods) a call can see."""
    visible_namespaces: frozenset[str]  # file + enclosing namespace blocks + global + SDK-implicit usings
    aliases: dict[str, str]  # `using Alias = Target;` (file, enclosing namespace blocks, `global using`)
    project_value_types: frozenset[str] = frozenset()  # project structs/enums: `S?` is a System.Nullable


@dataclass(frozen=True)
class _MemberType:
    """A field/property type as seen from a method: the declared text plus the namespace and usings
    of the type that DECLARES it -- an inherited member's type is read in its own file's scope."""
    type_text: str
    namespace: str
    scope: _FileScope | None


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

    entry_scopes = _entry_scopes(raw_files, file_ids, entries)

    type_index: dict[str, list[_TypeEntry]] = defaultdict(list)
    for entry in entries:
        type_index[entry.name].append(entry)

    method_index: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    method_shapes: dict[str, _MethodShape] = {}
    for entry in entries:
        for method in entry.raw_type.methods:
            method_id = _method_id(entry.type_id, method)
            method_index[method.name].append((entry.type_id, method_id, entry.namespace))
            method_shapes.setdefault(method_id, _method_shape(method))

    controller_like = _compute_controller_like(entries, type_index)
    definitive_dto_names = _definitive_dto_names(entries, controller_like)
    final_label_by_type_id = {
        entry.type_id: _final_label(entry, definitive_dto_names, dto_name_suffixes) for entry in entries
    }

    # Pass 1: every node this ingestor owns, plus purely-structural edges (HAS_TYPE/
    # HAS_NESTED_TYPE/DEFINED_IN/HAS_METHOD/etc.) -- so pass 2's cross-references
    # always have somewhere to land, same two-pass reasoning as the SQL/PL/SQL
    # ingestors' FK/DEPENDS_ON ordering fixes.
    for entry in entries:
        yield from _emit_type_and_members(entry, final_label_by_type_id)

    # Pass 2: cross-references (EXTENDS/IMPLEMENTS, DEPENDS_ON, API endpoints). `emitted_externs`
    # dedups ADR 0004 placeholder Method nodes across the whole project (many callers can share
    # one external/BCL callee -- they MERGE onto a single placeholder node).
    emitted_externs: set[str] = set()
    for entry in entries:
        yield from _emit_extends_implements(entry, type_index, final_label_by_type_id)
        yield from _emit_type_references(entry, type_index, final_label_by_type_id)
        yield from _emit_calls(entry, method_index, type_index, emitted_externs, entries_by_id, entry_scopes, method_shapes)
        yield from _emit_endpoints(entry, controller_like, type_index, final_label_by_type_id)


def _scope_key(entry: _TypeEntry) -> tuple[str, str]:
    """A type DECLARATION's key: a `partial` type declared in two files is one type id but two
    declarations, each seeing its own file's usings."""
    return entry.type_id, entry.file_id


def _entry_scopes(
    raw_files: list[RawFile], file_ids: dict[str, str], entries: list[_TypeEntry]
) -> dict[tuple[str, str], _FileScope]:
    """_scope_key -> what that declaration's code sees: the file's top-level usings, those of the
    namespace block(s) enclosing it (read off its outermost type -- a block's usings don't leak to
    a sibling block), `global using`s from any file (project-wide, aliases too) and the SDK's
    implicit usings."""
    global_usings = frozenset(ns for raw_file in raw_files for ns in raw_file.global_usings)
    global_aliases = {alias: target for raw_file in raw_files for alias, target in raw_file.global_aliases.items()}
    raw_by_file_id = {file_ids[raw_file.path]: raw_file for raw_file in raw_files}
    value_types = frozenset(
        e.name for e in entries if e.kind in ("Struct", "Enum") or (e.kind == "Record" and e.raw_type.is_value_type)
    )
    # A nested declaration's parent is declared in the same file (it encloses it lexically).
    declarations = {_scope_key(e): e for e in entries}
    scopes: dict[tuple[str, str], _FileScope] = {}
    for entry in entries:
        outermost = entry
        while outermost.parent_type_id is not None:
            outermost = declarations[(outermost.parent_type_id, outermost.file_id)]
        raw_file = raw_by_file_id[entry.file_id]
        scopes[_scope_key(entry)] = _FileScope(
            frozenset(raw_file.using_namespaces) | frozenset(outermost.raw_type.using_namespaces)
            | global_usings | bcl.IMPLICIT_USINGS,
            {**global_aliases, **raw_file.using_aliases, **outermost.raw_type.using_aliases},
            value_types,
        )
    return scopes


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
        )
    )
    for nested in raw_type.nested_types:
        _flatten_type(nested, file_id, project_id, type_id, entries, qualified_name)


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


def _compute_controller_like(entries: list[_TypeEntry], type_index: dict[str, list[_TypeEntry]]) -> set[str]:
    parent_of: dict[str, str] = {}
    for entry in entries:
        if entry.kind == "Interface":
            continue
        for base_name in entry.raw_type.base_list:
            if _classify_base_entry(base_name, type_index) != "EXTENDS":
                continue
            target = _resolve_target(base_name, type_index, entry.namespace)
            if target is not None:
                parent_of[entry.type_id] = target.type_id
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


def _emit_type_and_members(entry: _TypeEntry, final_label_by_type_id: dict[str, str]) -> Iterator[GraphNode | GraphEdge]:
    label = final_label_by_type_id[entry.type_id]
    yield GraphNode(label, {"id": entry.type_id}, _type_properties(entry.raw_type, label))

    if entry.parent_type_id is not None:
        parent_label = final_label_by_type_id[entry.parent_type_id]
        yield GraphEdge("HAS_NESTED_TYPE", parent_label, {"id": entry.parent_type_id}, label, {"id": entry.type_id})
    else:
        yield GraphEdge("HAS_TYPE", entry.scope_label, {"id": entry.scope_id}, label, {"id": entry.type_id})

    yield GraphEdge("DEFINED_IN", label, {"id": entry.type_id}, "File", {"id": entry.file_id})

    for method in entry.raw_type.methods:
        yield from _emit_method(entry.type_id, label, method, entry.qualified_name)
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
    type_id: str, type_label: str, method: RawMethod, type_qualified_name: str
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
    # MVC `[ActionName("X")]` renames the routable action -- record it so the view tier can bind a
    # Url.Action/grid transport that targets "X" onto this method (whose C# name differs). Additive.
    action_name = _action_name(method.attributes)
    if action_name:
        props["action_name"] = action_name
    # ADR 0004: an externally-visible method carries a project-independent linkage key (its
    # fully-qualified consumer name), so a placeholder emitted by a *consumer* repo for the same
    # call heals onto this real definition when both share a graph. Private/internal methods can't
    # be a cross-assembly target, so keying them would only risk a spurious same-name merge.
    if _externally_visible(method.accessibility):
        props["linkage_key"] = ids.extern_method_key(f"{type_qualified_name}.{method.name}")
    yield GraphNode("Method", {"id": method_id}, props)
    yield GraphEdge("HAS_METHOD", type_label, {"id": type_id}, "Method", {"id": method_id})
    for i, param in enumerate(method.parameters):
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
    entry: _TypeEntry, type_index: dict[str, list[_TypeEntry]], final_label_by_type_id: dict[str, str]
) -> Iterator[GraphEdge]:
    from_label = final_label_by_type_id[entry.type_id]
    for base_name in entry.raw_type.base_list:
        rel_type = "EXTENDS" if entry.kind == "Interface" else _classify_base_entry(base_name, type_index)
        target = _resolve_target(base_name, type_index, entry.namespace)
        if target is None:
            continue  # external/BCL base -- no node of ours to point to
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


def _pick(candidates: list[tuple[str, str, str]]) -> tuple[str, str]:
    chosen = sorted(candidates, key=lambda c: c[1])[0]
    return chosen[0], chosen[1]


def _resolve_call(
    call: RawCall,
    from_type_id: str,
    from_namespace: str,
    method_index: dict[str, list[tuple[str, str, str]]],
    type_index: dict[str, list[_TypeEntry]],
    member_types: dict[str, _MemberType],
    type_params: frozenset[str] = frozenset(),
    method_shapes: dict[str, _MethodShape] | None = None,
    scope: _FileScope | None = None,
) -> tuple[str, str] | None:
    """Best-effort call resolution -- no real symbol table, so this is name-based
    with a few tiers, cheapest/most-precise first:

    1. A receiver with a known static type -- a local variable or parameter typed by its
       declaration (RawCall.receiver_type), else one of the caller's own (or inherited project)
       fields/properties (the common `_x.Y()` DI pattern), else a project type named directly
       (`Helper.Do()`, or through a `using` alias): require the match to be a method of *that*
       type or one of its project base types, preferring one that can take the call's argument
       count. This exists so a call like `_service.GetById()` inside a method that happens
       to itself be named `GetById` doesn't spuriously resolve to itself -- a same-type-name
       coincidence is otherwise indistinguishable from real recursion once we've thrown away the
       receiver (see RawCall's docstring). A namespace-qualified or aliased type is matched by its
       full name, so `System.Text.StringBuilder` never binds to a project `StringBuilder`.
    2. An untyped receiver -- a local whose type can't be inferred (`var x = Make(); x.Y()`), or a
       lower-case identifier that is no local, member or project type (e.g. a primary-constructor
       parameter): the Rust fast pass's unknown-receiver rule (#884/#919) -- bind only when
       the project methods of that name callable on an instance with this many arguments all sit
       on ONE type (C# overloads of one method are one target), and the name isn't a common BCL
       method the receiver could equally be calling (bcl.COMMON_METHOD_NAMES). Anything else is
       left unresolved rather than guessed; the deep pass resolves it. A typed receiver whose
       type doesn't declare the method, and an unseen capitalized receiver (an external type or
       an external base's property), fall back to this rule over project EXTENSION methods only
       -- those whose namespace the caller sees and whose `this` type can hold the receiver.
    3. A bare call or `this.Y()`: same type as the caller, then same namespace, then
       anywhere else in the codebase.

    Ambiguous matches within tiers 1/3 pick deterministically rather than guessing --
    same trade-off as the PL/SQL ingestor's _resolve_call."""
    candidates = method_index.get(call.name)
    if not candidates:
        return None
    visibility = (from_namespace, scope)

    if call.receiver is not None and call.receiver != "this":
        type_namespace, type_scope = from_namespace, scope  # where the receiver's type is read
        if call.receiver_local:
            receiver_type = call.receiver_type
            if receiver_type is None:
                return _unknown_receiver_target(call, candidates, method_shapes, visibility=visibility)
        elif call.receiver in bcl.KEYWORD_TYPES:
            receiver_type = call.receiver  # `int.Parse(s)` -- a static call on a keyword type
        elif call.receiver in member_types:
            member = member_types[call.receiver]
            receiver_type, type_namespace, type_scope = member.type_text, member.namespace, member.scope
        else:
            receiver_type = None
        if receiver_type is not None:
            type_name = _receiver_type_name(receiver_type, type_scope)
            simple = type_name.rsplit(".", 1)[-1]
            if not simple or simple in type_params:
                return None
            receiver_types = _project_types_for(type_name, type_index, type_namespace, type_scope)
            # A non-project type (BCL / another repo) can't own a project method: no edge here --
            # _external_callee turns it into a placeholder instead.
            for target_type in receiver_types:
                target = _method_on_type(target_type, candidates, type_index, call.arg_count, method_shapes)
                if target is not None:
                    return target
            if call.receiver in bcl.KEYWORD_TYPES:
                return None  # a static call on a keyword type: an extension method can't be reached so
            # Not a member of the type -- but a project EXTENSION method can still be called on it
            # (`services.AddMediatR()` on an external IServiceCollection): the unique fitting one.
            return _unknown_receiver_target(
                call, candidates, method_shapes, extensions_only=True, visibility=visibility,
                receiver=(type_name, receiver_types), type_index=type_index,
            )
        expanded = _expand_alias(call.receiver, scope.aliases) if scope is not None else call.receiver
        if expanded != call.receiver:  # `using R = Acme.Repo;` ... `R.Create()`
            aliased = _project_types_for(_normalize_type(expanded), type_index, from_namespace, scope)
            static_target = aliased[0] if aliased else None
        else:
            static_target = _resolve_target(call.receiver, type_index, from_namespace)
        if static_target is not None:  # `Helper.Do()` -- a static call on a project type
            return _method_on_type(static_target, candidates, type_index, call.arg_count, method_shapes, static_call=True)
        # An unseen capitalized receiver is an external type (`Console.WriteLine()`) or a property
        # inherited from an external base (`Response.Redirect()`) -- either way an external type,
        # which can reach a project method only through an extension method.
        maybe_type_name = call.receiver[:1].isupper()
        return _unknown_receiver_target(
            call, candidates, method_shapes, extensions_only=maybe_type_name, maybe_type_name=maybe_type_name,
            visibility=visibility,
        )

    same_type = [c for c in candidates if c[0] == from_type_id]
    if same_type:
        return _pick(same_type)
    same_namespace = [c for c in candidates if c[2] == from_namespace]
    return _pick(same_namespace or candidates)


def _enclosing_namespaces(namespace: str) -> set[str]:
    """`A.B.C` -> {A, A.B, A.B.C}: code in a namespace sees its own and every parent's members."""
    if not namespace:
        return set()
    parts = namespace.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


def _receiver_type_candidates(
    name: str, type_index: dict[str, list[_TypeEntry]], from_namespace: str, scope: _FileScope | None
) -> list[_TypeEntry]:
    """The project types a receiver's simple type name can denote, most likely first -- the C#
    lookup order approximated: the caller's own namespace (and its parents), then namespaces the
    file imports, and only if neither has one, any project type of that name. Several same-named
    types within the winning tier are all returned (sorted, deterministic) so the caller can take
    the one that actually declares the method -- e.g. `CatalogItem` the entity vs a same-named DTO."""
    matches = type_index.get(name)
    if not matches:
        return []
    enclosing = _enclosing_namespaces(from_namespace)
    visible = scope.visible_namespaces if scope is not None else frozenset()
    for tier in (
        [m for m in matches if m.namespace == from_namespace],
        [m for m in matches if m.namespace in enclosing or m.namespace in visible],
        matches,
    ):
        if tier:
            return sorted(tier, key=lambda m: m.type_id)
    return []


def _project_types_for(
    type_name: str, type_index: dict[str, list[_TypeEntry]], from_namespace: str, scope: _FileScope | None
) -> list[_TypeEntry]:
    """The project types a normalized (alias-expanded) receiver type name denotes. A simple name
    goes through the lookup order of _receiver_type_candidates; a dotted one (`Acme.Data.Repo`,
    `Data.Repo` from inside `Acme`, `Outer.Inner`) must match a project type's qualified name, or
    its tail -- so `System.Text.StringBuilder` is never a project `Acme.StringBuilder`."""
    if "." not in type_name:
        return _receiver_type_candidates(type_name, type_index, from_namespace, scope)
    simple = type_name.rsplit(".", 1)[-1]
    suffix = f".{type_name}"
    return sorted(
        (m for m in type_index.get(simple, ()) if m.qualified_name == type_name or m.qualified_name.endswith(suffix)),
        key=lambda m: m.type_id,
    )


def _unknown_receiver_target(
    call: RawCall,
    candidates: list[tuple[str, str, str]],
    method_shapes: dict[str, _MethodShape] | None,
    *,
    extensions_only: bool = False,
    maybe_type_name: bool = False,
    visibility: tuple[str, _FileScope | None] | None = None,
    receiver: tuple[str, list[_TypeEntry]] | None = None,
    type_index: dict[str, list[_TypeEntry]] | None = None,
) -> tuple[str, str] | None:
    """Tier 2 of _resolve_call: the project method an untyped receiver's call can reach -- when the
    instance-callable, arity-fitting candidates all sit on ONE type -- or None when there are none
    or they span several types, or when the name is a common BCL method the receiver may just as
    well be calling (a static-only one, e.g. `Parse`, only when the receiver may be a type name).
    `extensions_only` restricts it to extension methods -- for a receiver known to be of a type that
    doesn't itself declare the method. An extension method counts only when its namespace is
    visible from the caller (`visibility`: the caller's namespace and usings), and, for a receiver
    of known type (`receiver`: its type name and project types), only when its `this` parameter
    can hold that type (_extension_accepts)."""
    if call.name in bcl.COMMON_METHOD_NAMES or (maybe_type_name and call.name in bcl.COMMON_STATIC_METHOD_NAMES):
        return None
    shapes = method_shapes or {}
    fitting: dict[str, tuple[str, str, str]] = {}
    for candidate in candidates:
        shape = shapes.get(candidate[1])
        if shape is None or not shape.instance_callable or (extensions_only and not shape.is_extension):
            continue
        if not _fits(shape, call.arg_count):
            continue
        if shape.is_extension:
            if visibility is not None and not _namespace_visible(candidate[2], *visibility):
                continue
            if receiver is not None and not _extension_accepts(shape, *receiver, type_index or {}):
                continue
        fitting.setdefault(candidate[1], candidate)
    # One declaring type is one target: several fitting candidates there are just its overloads
    # (which overload binds is a type question this pass can't answer) -- pick deterministically,
    # as tiers 1/3 do. Fitting methods on two+ types are a genuine ambiguity: no edge.
    if len({c[0] for c in fitting.values()}) != 1:
        return None
    return _pick(list(fitting.values()))


def _namespace_visible(namespace: str, from_namespace: str, scope: _FileScope | None) -> bool:
    """Whether code in `from_namespace` under `scope`'s usings sees `namespace`'s extension methods:
    the global namespace, its own namespace or a parent of it, or an imported one."""
    if not namespace or namespace in _enclosing_namespaces(from_namespace):
        return True
    return scope is None or namespace in scope.visible_namespaces


_SEALED_EXTERNAL = bcl.VALUE_TYPES | {"string", "String"}


def _extension_accepts(
    shape: _MethodShape, receiver_type: str, receiver_types: list[_TypeEntry], type_index: dict[str, list[_TypeEntry]]
) -> bool:
    """Whether an extension method's `this` parameter can hold a receiver of type `receiver_type`
    (normalized; `receiver_types`: the project types it denotes, if any). Without a BCL type
    hierarchy this rejects only on proof of a mismatch: a project receiver whose project base chain
    is fully known and never names the `this` type; an external receiver for a project `this` type
    (an external type can't derive from one); and a mismatched sealed/value `this` type (`string`,
    `int`, `Guid` -- nothing else is one). A generic `this T`, `object`, and anything unprovable pass."""
    this_simple = _normalize_type(shape.this_type).rsplit(".", 1)[-1]
    if not this_simple or this_simple in shape.type_parameters or this_simple in ("object", "Object"):
        return True
    if _canonical_simple(this_simple) == _canonical_simple(receiver_type.rsplit(".", 1)[-1]):
        return True
    if receiver_types:
        base_names, open_ended = _base_closure(receiver_types, type_index)
        if this_simple in base_names:
            return True
        return open_ended and not type_index.get(this_simple) and this_simple not in _SEALED_EXTERNAL
    if type_index.get(this_simple):
        return False
    return this_simple not in _SEALED_EXTERNAL


def _canonical_simple(name: str) -> str:
    """`int` -> `Int32`, `string` -> `String`: a keyword type and its System name are one type."""
    return bcl.KEYWORD_TYPES.get(name, name).rsplit(".", 1)[-1]


def _base_closure(roots: list[_TypeEntry], type_index: dict[str, list[_TypeEntry]]) -> tuple[set[str], bool]:
    """Every base type/interface name of the project types `roots` (transitively through project
    bases), and whether the chain reaches an external base -- whose own ancestors are unknown."""
    names: set[str] = set()
    open_ended = False
    seen: set[str] = set()
    queue = list(roots)
    while queue:
        current = queue.pop(0)
        if current.type_id in seen:
            continue
        seen.add(current.type_id)
        names.add(current.name)
        for base_name in current.raw_type.base_list:
            names.add(base_name)
            base = _resolve_target(base_name, type_index, current.namespace)
            if base is None:
                open_ended = True
            else:
                queue.append(base)
    return names, open_ended


def _method_on_type(
    target: _TypeEntry,
    candidates: list[tuple[str, str, str]],
    type_index: dict[str, list[_TypeEntry]],
    arg_count: int | None = None,
    method_shapes: dict[str, _MethodShape] | None = None,
    *,
    static_call: bool = False,
) -> tuple[str, str] | None:
    """The candidate declared on `target` itself, else on its nearest project base type/interface
    (breadth-first, cycle-safe) -- an inherited `repo.GetById()` binds to the base that declares it,
    which is also the method Roslyn's semantic model reports. Given the call's `arg_count`, a type
    whose same-named methods can't take that many arguments is passed over for its bases (C# binds
    `d.Work()` to `Base.Work()`, not to `Derived.Work(int)`); if no type in the chain has a fitting
    one (e.g. an argument count this pass misjudged), the nearest by name is kept."""
    shapes = method_shapes or {}
    nearest: tuple[str, str] | None = None
    seen: set[str] = set()
    queue = [target]
    while queue:
        current = queue.pop(0)
        if current.type_id in seen:
            continue
        seen.add(current.type_id)
        matches = [c for c in candidates if c[0] == current.type_id]
        if matches:
            if arg_count is None:
                return _pick(matches)
            fitting = [c for c in matches if _fits(shapes.get(c[1]), arg_count, static_call)]
            if fitting:
                return _pick(fitting)
            if nearest is None:
                nearest = _pick(matches)
        for base_name in current.raw_type.base_list:
            base = _resolve_target(base_name, type_index, current.namespace)
            if base is not None:
                queue.append(base)
    return nearest


def _member_types(
    entry: _TypeEntry,
    type_index: dict[str, list[_TypeEntry]],
    entry_scopes: dict[tuple[str, str], _FileScope] | None = None,
) -> dict[str, _MemberType]:
    """name -> declared type of every field/property (and record positional parameter) visible as a
    bare receiver inside `entry`'s methods: its own first, then those inherited from project base
    classes (nearest wins), so `_repo.Get()` in a subclass types `_repo` from the base -- read in
    the BASE's namespace and usings, where that type name was written. A `dynamic` member has no
    static type and is left out (its calls take the untyped-receiver rule)."""
    scopes = entry_scopes or {}
    member_types: dict[str, _MemberType] = {}
    seen: set[str] = set()
    queue = [entry]
    while queue:
        current = queue.pop(0)
        if current.type_id in seen:
            continue
        seen.add(current.type_id)
        raw_type = current.raw_type
        for name, type_text in (
            *((f.name, f.type) for f in raw_type.fields),
            *((p.name, p.type) for p in raw_type.properties),
            *((p.name, p.type) for p in raw_type.positional_parameters),
        ):
            if type_text and type_text != "dynamic" and name not in member_types:
                member_types[name] = _MemberType(type_text, current.namespace, scopes.get(_scope_key(current)))
        for base_name in raw_type.base_list:
            base = _resolve_target(base_name, type_index, current.namespace)
            if base is not None and base.kind != "Interface":
                queue.append(base)
    return member_types


def _type_params_in_scope(entry: _TypeEntry, entries_by_id: dict[str, _TypeEntry]) -> frozenset[str]:
    """Generic type parameters of `entry` and every type enclosing it -- a receiver typed `T` is a
    type variable, never an external type."""
    names: set[str] = set()
    current: _TypeEntry | None = entry
    while current is not None:
        names.update(current.raw_type.type_parameters)
        current = entries_by_id.get(current.parent_type_id) if current.parent_type_id else None
    return frozenset(names)


_EXTERNALLY_VISIBLE = frozenset({"public", "protected", "protected internal"})


def _externally_visible(accessibility: str) -> bool:
    """Whether a member is reachable from another assembly/repo (so worth a cross-repo linkage
    key). `internal`/`private`/`private protected` are assembly- or type-scoped and never are."""
    return accessibility in _EXTERNALLY_VISIBLE


_GENERIC_ARGS_RE = re.compile(r"<[^<>]*>")


def _normalize_type(type_text: str, value_types: frozenset[str] = frozenset()) -> str:
    """The dotted type name inside a declared-type string, generic arguments/nullable-reference
    annotation/pointer stripped: `List<Foo>` -> `List`, `Outer<int>.Inner?` -> `Outer.Inner`,
    `System.Text.StringBuilder` -> unchanged. An array is `System.Array` (what its members are
    declared on, as Roslyn reports them); a tuple `(int, string)` is "" (no nameable type). A
    nullable VALUE type (`int?`, `DateTime?`, a project struct/enum in `value_types`) is
    `System.Nullable` -- its members are Nullable<T>'s, unlike `string?`'s, which stay String's.
    Keeps dots (they may carry the namespace) so a linkage key is as qualified as the source was."""
    text = type_text.strip()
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
    text = text.replace("*", "").replace(" ", "")
    if text.endswith("?"):
        base = text.rstrip("?")
        if base in bcl.VALUE_TYPES or base.rsplit(".", 1)[-1] in value_types:
            return "System.Nullable"
    return text.replace("?", "")


def _receiver_type_name(type_text: str, scope: _FileScope | None) -> str:
    """A receiver's declared type text as the dotted name to look up: normalized, then
    alias-expanded through the usings of the scope it was written in."""
    if scope is None:
        return _normalize_type(type_text)
    name = _normalize_type(type_text, scope.project_value_types)
    return _expand_alias(name, scope.aliases) if name else ""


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
    * the receiver's type is a generic type parameter; or
    * the receiver's type IS a project type -- then a missing member is intra-project dangling,
      left dropped exactly as before (the ADR guard)."""
    if call.receiver is None or call.receiver == "this":
        return None
    scope = scope or _FileScope(bcl.IMPLICIT_USINGS, {})
    type_namespace = from_namespace
    if call.receiver_local:
        receiver_type_text = call.receiver_type
    elif call.receiver in member_types:
        member = member_types[call.receiver]  # `_x.Y()` -> _x's declared type, in its declaring scope
        receiver_type_text, type_namespace, scope = member.type_text, member.namespace, member.scope or scope
    elif call.receiver[:1].isupper() or call.receiver in bcl.KEYWORD_TYPES:
        receiver_type_text = call.receiver  # a static call on a type name, e.g. `Console.WriteLine()`
    else:
        receiver_type_text = None  # a variable we couldn't see declared -- never a type name
    if not receiver_type_text:
        return None
    receiver_type = _receiver_type_name(receiver_type_text, scope)
    if not receiver_type:
        return None
    simple = receiver_type.rsplit(".", 1)[-1]
    if simple in type_params:
        return None
    if _project_types_for(receiver_type, type_index, type_namespace, scope):
        return None  # a project type is missing this member -> intra-project dangling, not external
    receiver_type = _qualify_type(receiver_type, scope, type_namespace)
    qualified = f"{receiver_type}.{call.name}"
    return qualified, call.name, _csharp_origin(receiver_type)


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


def _emit_calls(
    entry: _TypeEntry,
    method_index: dict[str, list[tuple[str, str, str]]],
    type_index: dict[str, list[_TypeEntry]],
    emitted_externs: set[str],
    entries_by_id: dict[str, _TypeEntry],
    entry_scopes: dict[tuple[str, str], _FileScope],
    method_shapes: dict[str, _MethodShape],
) -> Iterator[GraphNode | GraphEdge]:
    scope = entry_scopes[_scope_key(entry)]
    member_types = _member_types(entry, type_index, entry_scopes)
    type_type_params = _type_params_in_scope(entry, entries_by_id)

    for method in entry.raw_type.methods:
        method_id = _method_id(entry.type_id, method)
        type_params = type_type_params | frozenset(method.type_parameters)
        for call in method.calls:
            target = _resolve_call(
                call, entry.type_id, entry.namespace, method_index, type_index, member_types, type_params, method_shapes,
                scope,
            )
            # An HttpClient-shaped call (`GetAsync("api/x")`) is the route seam -- unless it binds to
            # a project method (`store.GetAsync<Item>("cache/items")` on a project store), which it
            # then calls, as Roslyn (which detects HttpClient calls by type) reports it too.
            if call.http_url and target is None:
                yield from _emit_http_call(method_id, call, emitted_externs)
                continue
            if target is not None:
                _, target_method_id = target
                # `resolution` is the shared provenance key on CALLS across ingestors (Python/C use
                # it too). The tree-sitter engine is name-based, so "name" -- the Roslyn deep pass
                # re-emits the same edge with a stronger value (e.g. "di-resolved").
                yield GraphEdge("CALLS", "Method", {"id": method_id}, "Method", {"id": target_method_id}, {"resolution": "name"})
                continue
            # Unresolved (ADR 0004): if we can name the callee's receiver type and it's NOT a
            # project type (a BCL call like Console.WriteLine, or a method from a repo not in this
            # ingest), surface it as a placeholder Method keyed by its cross-repo linkage, reached
            # by an ordinary CALLS edge. A later ingest of the defining repo heals it in place.
            external = _external_callee(call, entry.namespace, type_index, member_types, scope, type_params)
            if external is None:
                continue  # unnameable receiver, or a missing member of a *project* type (dangling)
            qualified, short_name, origin = external
            eid = ids.extern_method_key(qualified)
            if eid not in emitted_externs:
                emitted_externs.add(eid)
                yield _external_method_node(eid, short_name, qualified, origin)
            yield GraphEdge("CALLS", "Method", {"id": method_id}, "Method", {"id": eid}, {"resolution": "external"})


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
