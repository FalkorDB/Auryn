"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (see the C# ingestor
plan's "Extraction pipeline"). Pure function, no shared state -- safe to run under a
ProcessPoolExecutor. Only picklable raw_model dataclasses are returned; no
tree-sitter node crosses that boundary.

parse_source(source, path_label) holds the actual logic and takes raw bytes
directly, so content sourced from somewhere other than the local filesystem (e.g.
a git blob, in ingestors/csharp/git_sync.py) can be parsed without ever being
written to a temp file first; parse_file is a thin, disk-reading wrapper around it.

Every field name/shape referenced below (e.g. method_declaration's "returns" field,
record_declaration's positional -- not field-named -- parameter_list, the params-
parameter grammar quirk in _parameters) was confirmed empirically against
tree-sitter-c-sharp 0.23.5 before writing this, not assumed from general C# grammar
knowledge -- see grammar.py's docstring for why this parser was chosen.
"""

from __future__ import annotations

import re
from collections import deque
from pathlib import Path

from auryn.core.docstrings import leading_comment
from auryn.core.http_seam import looks_like_route
from auryn.ingestors.csharp.grammar import new_parser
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

_TYPE_DECL_KINDS = {
    "class_declaration": "Class",
    "interface_declaration": "Interface",
    "struct_declaration": "Struct",
    "enum_declaration": "Enum",
    "record_declaration": "Record",
    "delegate_declaration": "Delegate",
}


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    """What the file declares in every branch of its `#if`s. The grammar reads a group's first branch and
    skips the others, so a file with an `#else` or `#elif` is read again for them. A later reading gives only
    the declarations whose text wasn't at that place before, as further parts of their types (as a `partial`
    type has several): each keeps the usings, type parameters and field types of its own branch."""
    root = new_parser().parse(source).root_node
    seen: dict = {}
    raw_file = _read_file(root, source, path_label, seen)
    parsed, reading = not root.has_error, 0
    while (next_branches := _with_next_branches(source, root)) is not None:
        source, reading = next_branches, reading + 1
        root = new_parser().parse(source).root_node
        if parsed and root.has_error:
            continue  # branches that don't go together, such as two groups on one symbol
        branch = _read_file(root, source, path_label, seen)
        for raw_type in branch.types:
            raw_type.reading = reading
            raw_type.using_namespaces = branch.using_namespaces + raw_type.using_namespaces
            raw_type.using_aliases = branch.using_aliases | raw_type.using_aliases
            raw_type.using_statics = raw_type.using_statics + branch.using_statics
        raw_file.types.extend(branch.types)
    return raw_file


def _is_new(node, seen: dict) -> bool:
    """Whether no earlier reading of the file had this declaration, with this text, at this place. `seen` is
    of the namespace or type around it, and holds the ones of the types and namespaces inside."""
    key = (node.start_byte, node.text)
    if key in seen:
        return False
    seen[key] = True
    return True


_NAMESPACE_AT = ("namespace at",)  # a key no namespace's name is


def _first_namespace(node, namespace: str, seen: dict) -> str:
    """The namespace of the first reading that had a type declared at this place, told by where its body starts
    (a branch may change only its header). A namespace line in an `#if`, as when one file is built into several
    assemblies, doesn't make the type another one."""
    place = node.child_by_field_name("body") or node.child_by_field_name("name") or node
    return seen.setdefault(_NAMESPACE_AT, {}).setdefault(place.start_byte, namespace)


_OTHER_BRANCH_RE = re.compile(rb"#[^\w\r\n#]*(?:(elif)\b|else\b[^\r\n]*)")


def _blank(text: bytes) -> bytes:
    return re.sub(rb"[^\r\n]", b" ", text)


def _with_next_branches(source: bytes, root) -> bytes | None:
    """`source` with the branch just read blanked out in each `#if` group, so that the next one is read:
    `#elif X` becomes the group's `#if X`, and an `#else` branch stands without directives. Same length and
    lines. A group inside a branch goes before that branch does. None when every branch has been read."""
    if not _OTHER_BRANCH_RE.search(source):
        return None
    directives, pending = [], [root]
    while pending:
        node = pending.pop()
        if node.type in ("preproc_if", "preproc_else", "preproc_endif"):  # `preproc_else`: all other branches
            directives.append(node)
        else:
            pending.extend(node.children)
    text = bytearray(source)
    groups: list[list] = []  # the open ones: [its `#if`, its `preproc_else`, whether a group in it has one]
    for node in sorted(directives, key=lambda n: n.start_byte):
        if node.type == "preproc_if":
            groups.append([node, None, False])
        elif groups and node.type == "preproc_else":
            groups[-1][1] = node
        elif groups:
            first, others, unread_inside = groups.pop()
            if others is not None and not unread_inside:
                # an `#if` or `#endif` node starts after its `#`
                start, directive = source.rindex(b"#", 0, first.start_byte), _OTHER_BRANCH_RE.match(source, others.start_byte)
                text[start:directive.end()] = _blank(source[start:directive.end()])
                if directive[1]:
                    text[directive.start():directive.start() + 3] = b"#if"
                else:
                    end = source.rindex(b"#", 0, node.start_byte)
                    text[end:node.end_byte] = _blank(source[end:node.end_byte])
            if groups and (others is not None or unread_inside):
                groups[-1][2] = True
    return bytes(text) if text != source else None


def _read_file(root, source: bytes, path_label: str, seen: dict) -> RawFile:
    raw_file = RawFile(path=path_label)

    # A file-scoped namespace (`namespace Foo.Bar;`, C# 10+) names the namespace of everything
    # after it. tree-sitter-c-sharp before 0.25 leaves those declarations as flat siblings at the
    # compilation_unit level; 0.25 and later nest them inside the file_scoped_namespace_declaration.
    # Both shapes are read: its children are walked as if they followed it.
    current_namespace = ""
    statics = raw_file.using_statics  # after a file-scoped namespace: that namespace's own
    pending = deque(root.children)
    while pending:
        child = pending.popleft()
        if child.type == "using_directive":
            _record_using(child, raw_file, raw_file.using_namespaces, raw_file.using_aliases, statics)
        elif child.type == "file_scoped_namespace_declaration":
            name_node = child.child_by_field_name("name")
            current_namespace = name_node.text.decode() if name_node is not None else ""
            statics = []
            pending.extendleft(reversed([c for c in child.named_children if name_node is None or c.id != name_node.id]))
        elif child.type == "namespace_declaration":
            _walk_namespace(child, "", raw_file, source, seen, [], {}, [])
        elif child.type in _TYPE_DECL_KINDS and _is_new(
            child, inside := seen.setdefault(namespace := _first_namespace(child, current_namespace, seen), {})
        ):
            raw_type = _build_type(child, namespace, source, inside)
            raw_type.using_statics = list(statics) if current_namespace else []
            raw_file.types.append(raw_type)

    return raw_file


def _walk_namespace(
    node, parent_namespace: str, raw_file: RawFile, source: bytes, seen: dict,
    usings: list[str], aliases: dict[str, str], statics: list[str],
) -> None:
    """`usings`/`aliases`/`statics` are the enclosing namespace blocks' own using directives: a block's
    directives are visible only inside it (and its nested blocks), so they are attached to the
    types declared there, never to the file -- two sibling blocks may import different types."""
    name_node = node.child_by_field_name("name")
    # A block-scoped namespace's name field is a single node whose own text is
    # already the full dotted segment (e.g. "Foo.Bar" as one qualified_name) --
    # nesting isn't expressed by chained namespace_declarations for a dotted name,
    # only by an actual nested `namespace X { ... }` block inside this one's body.
    segment = name_node.text.decode() if name_node is not None else ""
    full_namespace = f"{parent_namespace}.{segment}" if parent_namespace else segment

    body = node.child_by_field_name("body")
    if body is None:
        return
    usings, aliases, statics = list(usings), dict(aliases), list(statics)  # this block's additions stay in this block
    for child in body.children:
        if child.type == "using_directive":
            _record_using(child, raw_file, usings, aliases, statics)
        elif child.type == "namespace_declaration":
            _walk_namespace(child, full_namespace, raw_file, source, seen, usings, aliases, statics)
        elif child.type in _TYPE_DECL_KINDS and _is_new(
            child, inside := seen.setdefault(namespace := _first_namespace(child, full_namespace, seen), {})
        ):
            raw_type = _build_type(child, namespace, source, inside)
            raw_type.using_namespaces, raw_type.using_aliases = list(usings), dict(aliases)
            raw_type.using_statics = list(statics)
            raw_file.types.append(raw_type)


def _record_using(
    node, raw_file: RawFile, namespaces: list[str], aliases: dict[str, str], statics: list[str]
) -> None:
    """Sort one using_directive into the scope that declares it (`namespaces`/`aliases`/`statics`: the file's
    top-level ones, or a namespace block's): an alias (`using Http = System.Net.Http;` -- the only
    form with a `name` field) into `aliases`, a `using static T;` (imports a type's members, not a
    namespace) into `statics`, and an ordinary namespace import into `namespaces`. A `global using` is
    project-wide, so it is also recorded on the RawFile's global_usings/global_aliases/global_statics."""
    named = node.named_children
    if not named:
        return
    # No field name on the target (confirmed empirically) -- for an alias there are two named
    # children (the alias, then the real target), so the target is always the *last* one.
    target = named[-1].text.decode()
    is_global = any(c.type == "global" for c in node.children)
    alias = node.child_by_field_name("name")
    if alias is not None:
        aliases[alias.text.decode()] = target
        if is_global:
            raw_file.global_aliases[alias.text.decode()] = target
        return
    if any(c.type == "static" for c in node.children):
        statics.append(target)
        if is_global:
            raw_file.global_statics.append(target)
        return
    namespaces.append(target)
    if is_global:
        raw_file.global_usings.append(target)


def _build_type(node, namespace: str, source: bytes, seen: dict) -> RawType:
    kind = _TYPE_DECL_KINDS[node.type]
    name_node = node.child_by_field_name("name")
    modifiers = _modifiers(node)

    raw_type = RawType(
        kind=kind,
        name=name_node.text.decode() if name_node is not None else "",
        namespace=namespace,
        accessibility=_accessibility(modifiers),
        modifiers=modifiers,
        type_parameters=_type_parameters(node),
        attributes=_attributes(node),
        source=_type_text(node),
        doc=leading_comment(node, source),
        line_start=node.start_point[0] + 1,
        line_end=node.end_point[0] + 1,
    )

    seen = seen.setdefault((raw_type.name, len(raw_type.type_parameters)), {})
    raw_type.kind = seen.setdefault("kind", kind)  # a `class C` that is a `struct C` in another branch: one type

    if kind == "Record":
        # "record struct"/"readonly record struct" has an extra positional `struct`
        # token; plain/"record class" doesn't (or has an explicit `class` token).
        raw_type.is_value_type = any(c.type == "struct" for c in node.children)

    if kind == "Enum":
        raw_type.underlying_type = _enum_underlying_type(node)
    else:
        raw_type.base_list = _base_list(node)
        raw_type.base_refs = _base_list(node, qualified=True)

    if kind == "Delegate":
        raw_type.return_type = _type_text(node.child_by_field_name("type"))
        raw_type.positional_parameters = _parameters(node.child_by_field_name("parameters"))
        return raw_type

    if kind == "Record":
        # Unlike method_declaration, record_declaration's primary-constructor
        # parameter_list has no field name -- it's positional (confirmed empirically).
        param_list = next((c for c in node.children if c.type == "parameter_list"), None)
        raw_type.positional_parameters = _parameters(param_list)

    body = node.child_by_field_name("body")
    if body is None:
        return raw_type

    if body.type == "enum_member_declaration_list":
        raw_type.enum_members = _enum_members(body)
        return raw_type

    for member in body.children:
        # a branch's calls are read with its own fields, also one that only its `using` lines change
        if member.type in ("field_declaration", "property_declaration") or _is_new(member, seen):
            _dispatch_member(member, raw_type, source, seen)

    return raw_type


def _dispatch_member(node, raw_type: RawType, source: bytes, seen: dict) -> None:
    if node.type == "field_declaration":
        raw_type.fields.extend(_build_fields(node))
    elif node.type == "event_field_declaration":
        raw_type.events.extend(_build_events(node))
    elif node.type == "property_declaration":
        raw_type.properties.append(_build_property(node))
    elif node.type == "method_declaration":
        raw_type.methods.append(_build_method(node, "ORDINARY", source))
    elif node.type == "constructor_declaration":
        raw_type.methods.append(_build_method(node, "CONSTRUCTOR", source))
    elif node.type == "destructor_declaration":
        raw_type.methods.append(_build_method(node, "DESTRUCTOR", source))
    elif node.type == "operator_declaration":
        raw_type.methods.append(_build_operator_method(node, source))
    elif node.type == "conversion_operator_declaration":
        raw_type.methods.append(_build_conversion_operator_method(node, source))
    elif node.type in _TYPE_DECL_KINDS:
        raw_type.nested_types.append(_build_type(node, raw_type.namespace, source, seen))
    # Anything else (indexer_declaration, custom-accessor event_declaration, static
    # constructors, etc.) is silently skipped -- best-effort, same philosophy as the
    # PL/SQL ingestor's unrecognized ALL_DEPENDENCIES object types.


def _build_fields(node) -> list[RawField]:
    modifiers = _modifiers(node)
    accessibility = _accessibility(modifiers)
    attrs = _attributes(node)
    is_const = "const" in modifiers
    is_readonly = "readonly" in modifiers
    is_static = "static" in modifiers or is_const

    var_decl = next((c for c in node.children if c.type == "variable_declaration"), None)
    if var_decl is None:
        return []
    type_text = _type_text(var_decl.child_by_field_name("type"))

    fields = []
    for declarator in var_decl.children:
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        fields.append(
            RawField(
                name=name_node.text.decode() if name_node is not None else declarator.text.decode(),
                accessibility=accessibility,
                type=type_text,
                is_readonly=is_readonly,
                is_const=is_const,
                is_static=is_static,
                attributes=attrs,
            )
        )
    return fields


def _build_events(node) -> list[RawEvent]:
    modifiers = _modifiers(node)
    accessibility = _accessibility(modifiers)
    attrs = _attributes(node)
    is_static = "static" in modifiers

    var_decl = next((c for c in node.children if c.type == "variable_declaration"), None)
    if var_decl is None:
        return []
    type_text = _type_text(var_decl.child_by_field_name("type"))

    events = []
    for declarator in var_decl.children:
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        events.append(
            RawEvent(
                name=name_node.text.decode() if name_node is not None else declarator.text.decode(),
                accessibility=accessibility,
                type=type_text,
                is_static=is_static,
                attributes=attrs,
            )
        )
    return events


def _build_property(node) -> RawProperty:
    modifiers = _modifiers(node)
    accessibility = _accessibility(modifiers)
    is_static = "static" in modifiers
    attrs = _attributes(node)
    name_node = node.child_by_field_name("name")
    type_text = _type_text(node.child_by_field_name("type"))

    accessors_node = node.child_by_field_name("accessors")
    value_node = node.child_by_field_name("value")
    if accessors_node is not None:
        has_getter = False
        has_setter = False
        is_auto = True
        for accessor in accessors_node.named_children:
            if accessor.type != "accessor_declaration":
                continue
            accessor_name_node = accessor.child_by_field_name("name")
            keyword = accessor_name_node.type if accessor_name_node is not None else ""
            if keyword == "get":
                has_getter = True
            elif keyword in ("set", "init"):
                has_setter = True
            if accessor.child_by_field_name("body") is not None:
                is_auto = False
    elif value_node is not None:
        # `=> expr;` form -- always getter-only, and never auto-implemented (it has
        # a computed body, just spelled with an arrow instead of accessor braces).
        has_getter, has_setter, is_auto = True, False, False
    else:
        has_getter, has_setter, is_auto = False, False, False

    return RawProperty(
        name=name_node.text.decode() if name_node is not None else "",
        accessibility=accessibility,
        type=type_text,
        has_getter=has_getter,
        has_setter=has_setter,
        is_auto_implemented=is_auto,
        is_static=is_static,
        attributes=attrs,
    )


def _build_method(node, kind: str, source: bytes) -> RawMethod:
    modifiers = _modifiers(node)
    accessibility = _accessibility(modifiers)
    attrs = _attributes(node)
    name_node = node.child_by_field_name("name")
    name = name_node.text.decode() if name_node is not None else kind.lower()
    return_type = _type_text(node.child_by_field_name("returns")) if kind == "ORDINARY" else None
    params = _parameters(node.child_by_field_name("parameters"))
    body_node = node.child_by_field_name("body")
    type_parameters = _type_parameters(node)
    calls = _extract_calls(body_node, params) if body_node is not None else []

    return RawMethod(
        name=name,
        kind=kind,
        accessibility=accessibility,
        modifiers=modifiers,
        return_type=return_type,
        parameters=params,
        attributes=attrs,
        source=_type_text(node),
        doc=leading_comment(node, source),
        line_start=node.start_point[0] + 1,
        line_end=node.end_point[0] + 1,
        type_parameters=type_parameters,
        is_extension=_is_extension(node.child_by_field_name("parameters")),
        calls=calls,
    )


def _is_extension(parameter_list_node) -> bool:
    """`static void M(this Foo x, ...)` -- callable as `foo.M(...)` with one argument fewer."""
    if parameter_list_node is None:
        return False
    first = next((c for c in parameter_list_node.named_children if c.type == "parameter"), None)
    return first is not None and any(c.type == "modifier" and c.text.decode() == "this" for c in first.children)


def _build_operator_method(node, source: bytes) -> RawMethod:
    modifiers = _modifiers(node)
    accessibility = _accessibility(modifiers)
    attrs = _attributes(node)
    return_type = _type_text(node.child_by_field_name("type"))
    op_node = node.child_by_field_name("operator")
    op_text = op_node.text.decode() if op_node is not None else "?"
    params = _parameters(node.child_by_field_name("parameters"))
    body_node = node.child_by_field_name("body")

    return RawMethod(
        name=f"operator{op_text}",
        kind="OPERATOR",
        accessibility=accessibility,
        modifiers=modifiers,
        return_type=return_type,
        parameters=params,
        attributes=attrs,
        source=_type_text(node),
        doc=leading_comment(node, source),
        line_start=node.start_point[0] + 1,
        line_end=node.end_point[0] + 1,
        calls=_extract_calls(body_node, params) if body_node is not None else [],
    )


def _build_conversion_operator_method(node, source: bytes) -> RawMethod:
    modifiers = _modifiers(node)
    accessibility = _accessibility(modifiers)
    attrs = _attributes(node)
    return_type = _type_text(node.child_by_field_name("type"))
    conversion_kind = next((c.text.decode() for c in node.children if c.type in ("implicit", "explicit")), "explicit")
    params = _parameters(node.child_by_field_name("parameters"))
    body_node = node.child_by_field_name("body")

    return RawMethod(
        name=f"operator {conversion_kind} {return_type}",
        kind="OPERATOR",
        accessibility=accessibility,
        modifiers=modifiers,
        return_type=return_type,
        parameters=params,
        attributes=attrs,
        source=_type_text(node),
        doc=leading_comment(node, source),
        line_start=node.start_point[0] + 1,
        line_end=node.end_point[0] + 1,
        calls=_extract_calls(body_node, params) if body_node is not None else [],
    )


def _parameters(parameter_list_node) -> list[RawParameter]:
    if parameter_list_node is None:
        return []

    parameters: list[RawParameter] = []
    position = 0
    pending_params = False
    pending_type = None

    for i, child in enumerate(parameter_list_node.children):
        field = parameter_list_node.field_name_for_child(i)
        if child.type == "params":
            pending_params = True
        elif child.type == "parameter":
            parameters.append(_build_parameter(child, position, pending_params))
            position += 1
            pending_params = False
        elif field == "type":
            # The `params T[] name` grammar quirk: type/name are attached directly to
            # parameter_list instead of wrapped in a `parameter` node (confirmed
            # empirically -- see module docstring).
            pending_type = child
        elif field == "name" and pending_type is not None:
            parameters.append(
                RawParameter(
                    name=child.text.decode(),
                    type=_type_text(pending_type),
                    direction="PARAMS" if pending_params else "VALUE",
                    position=position,
                    has_default=False,
                )
            )
            position += 1
            pending_params = False
            pending_type = None

    return parameters


def _build_parameter(node, position: int, forced_params: bool) -> RawParameter:
    type_node = node.child_by_field_name("type")
    name_node = node.child_by_field_name("name")
    direction = "PARAMS" if forced_params else "VALUE"
    for child in node.children:
        if child.type == "modifier":
            text = child.text.decode()
            if text in ("ref", "out", "in"):
                direction = text.upper()
    has_default = any(child.type == "=" for child in node.children)

    return RawParameter(
        name=name_node.text.decode() if name_node is not None else "",
        type=_type_text(type_node),
        direction=direction,
        position=position,
        has_default=has_default,
        attributes=_attributes(node),
    )


def _enum_underlying_type(node) -> str | None:
    base_list_node = next((c for c in node.children if c.type == "base_list"), None)
    if base_list_node is None:
        return None
    named = base_list_node.named_children
    return named[0].text.decode() if named else None


def _enum_members(body) -> list[RawEnumMember]:
    members = []
    for child in body.named_children:
        if child.type != "enum_member_declaration":
            continue
        name_node = child.child_by_field_name("name")
        value_node = child.child_by_field_name("value")
        members.append(
            RawEnumMember(
                name=name_node.text.decode() if name_node is not None else "",
                value=value_node.text.decode() if value_node is not None else None,
            )
        )
    return members


def _base_list(node, qualified: bool = False) -> list[str]:
    base_list_node = next((c for c in node.children if c.type == "base_list"), None)
    if base_list_node is None:
        return []
    if qualified:  # as written: `Alpha.Base<int>` (a primary-constructor call's arguments dropped)
        return [_base_entry_ref(c) for c in base_list_node.named_children]
    return [_base_entry_name(c) for c in base_list_node.named_children]


def _base_entry_ref(node) -> str:
    if node.type == "primary_constructor_base_type":  # `record B(int X) : A(X)`
        type_node = node.named_children[0] if node.named_children else None
        return _base_entry_ref(type_node) if type_node is not None else ""
    return node.text.decode().removeprefix("global::")


def _base_entry_name(node) -> str:
    if node.type == "generic_name":
        inner = node.children[0]
        return _base_entry_name(inner) if inner.type == "qualified_name" else inner.text.decode()
    if node.type == "qualified_name":
        name_node = node.child_by_field_name("name")
        return name_node.text.decode() if name_node is not None else node.text.decode()
    return node.text.decode()


def _modifiers(node) -> list[str]:
    return [c.text.decode() for c in node.children if c.type == "modifier"]


def _accessibility(modifiers: list[str]) -> str:
    has = lambda kw: kw in modifiers  # noqa: E731
    if has("private") and has("protected"):
        return "private protected"
    if has("protected") and has("internal"):
        return "protected internal"
    for kw in ("public", "private", "protected", "internal"):
        if has(kw):
            return kw
    # C#'s real default varies by context (private for class members, public for
    # interface members, internal for top-level types) -- collapsing to one default
    # is a deliberate simplification; accessibility here is informational only, never
    # used to decide what to ingest.
    return "internal"


def _type_parameters(node) -> list[str]:
    tp_list = node.child_by_field_name("type_parameters")
    if tp_list is None:
        # class/struct/record don't field-name this (unlike interface_declaration) --
        # confirmed empirically to be a genuine grammar inconsistency, not a mistake.
        tp_list = next((c for c in node.children if c.type == "type_parameter_list"), None)
    if tp_list is None:
        return []
    return [
        c.child_by_field_name("name").text.decode() for c in tp_list.named_children if c.type == "type_parameter"
    ]


def _attributes(node) -> list[RawAttribute]:
    attrs = []
    for child in node.children:
        if child.type != "attribute_list":
            continue
        for attr_node in child.named_children:
            if attr_node.type == "attribute":
                attrs.append(_build_attribute(attr_node))
    return attrs


def _build_attribute(node) -> RawAttribute:
    name_node = node.child_by_field_name("name")
    name = name_node.text.decode() if name_node is not None else node.text.decode()
    # Normalize the rarely-used explicit "Attribute" suffix (`[HttpGetAttribute(...)]`
    # means the same thing as `[HttpGet(...)]`) so every consumer can match on one
    # spelling.
    if name.endswith("Attribute") and name != "Attribute":
        name = name[: -len("Attribute")]
    args = []
    arg_list = next((c for c in node.children if c.type == "attribute_argument_list"), None)
    if arg_list is not None:
        for arg_node in arg_list.named_children:
            if arg_node.type == "attribute_argument":
                args.append(_attribute_argument_text(arg_node))
    return RawAttribute(name=name, arguments=args)


def _attribute_argument_text(node) -> str:
    # Best-effort: unwrap a bare string literal (covers the common
    # Route("template")/HttpGet("template") case, named or positional) without a full
    # C# constant-expression evaluator; anything else falls back to raw source text.
    string_literal = next((c for c in node.named_children if c.type == "string_literal"), None)
    if string_literal is not None:
        content = next((c for c in string_literal.named_children if c.type == "string_literal_content"), None)
        return content.text.decode() if content is not None else string_literal.text.decode()
    return node.text.decode()


def _extract_calls(node, parameters: list[RawParameter] = ()) -> list[RawCall]:
    """Every call under `node`."""
    calls: list[RawCall] = []
    # The enclosing member's parameters form the outermost local scope (a parameter shadows a
    # same-named field exactly like a local does).
    _walk_calls(node, calls, [{p.name: _param_type(p.type) for p in parameters if p.name}])
    return calls


def _param_type(type_text: str | None) -> str:
    """A parameter's declared type as a scope entry: "" (unknown) for none, or for `dynamic` --
    whose members are bound at run time, so it names no type to resolve or placeholder."""
    return "" if not type_text or type_text == "dynamic" else type_text


# HttpClient call idioms (ADR 0006). Tree-sitter has no types, so detection is by the distinctive
# async method name + a URL-shaped first string arg (looks_like_route) -- so `repo.GetAsync("key")`
# is not mistaken for HTTP. The Roslyn deep pass detects the same calls precisely (by type).
_CS_HTTP_METHODS = {
    "getasync": "GET", "getstringasync": "GET", "getbytearrayasync": "GET", "getstreamasync": "GET",
    "getfromjsonasync": "GET", "postasync": "POST", "postasjsonasync": "POST",
    "putasync": "PUT", "putasjsonasync": "PUT", "deleteasync": "DELETE", "deletefromjsonasync": "DELETE",
    "patchasync": "PATCH", "patchasjsonasync": "PATCH",
}


# Statement/expression kinds that open a new local scope: a block, plus the constructs whose own
# declarations (loop variable, catch variable, `using (...)` resource, lambda/local-function
# parameters, a switch section's pattern variables) are visible only inside them.
_SCOPE_KINDS = frozenset({
    "block", "for_statement", "foreach_statement", "using_statement", "catch_clause", "switch_section",
    "lambda_expression", "anonymous_method_expression", "local_function_statement", "query_expression",
    "switch_expression_arm",
})
# Query clauses that introduce a range variable (`from x in xs`, `join y in ys ...`, `let z = ...`):
# visible only inside their query_expression, and never inside the clause's own source expression.
_RANGE_CLAUSE_KINDS = frozenset({"from_clause", "join_clause", "let_clause"})
_STRING_KINDS = frozenset({
    "string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression",
})


def _walk_calls(
    node, calls: list[RawCall], scopes: list[dict[str, str]], type_vars: frozenset[str] = frozenset()
) -> None:
    """Collect every invocation under `node`, tracking the local variables in scope so each call's
    receiver can be typed from its declaration (RawCall.receiver_local/receiver_type). `scopes` is
    the innermost-last chain of {name: declared type text, "" when not inferable}; walking in
    source order means a lookup sees exactly the declarations that precede the call."""
    kind = node.type
    if kind in _SCOPE_KINDS:
        scopes = [*scopes, {}]
        if kind == "local_function_statement":
            # Its generic type parameters are in scope inside it only (`void L<T>(T x)`).
            type_vars = type_vars | frozenset(_type_parameters(node))
        if kind in ("lambda_expression", "anonymous_method_expression", "local_function_statement"):
            _declare_parameters(node.child_by_field_name("parameters"), scopes[-1], type_vars)
    if kind == "invocation_expression":
        func = node.child_by_field_name("function")
        if func is not None:
            call = _call_reference(func)
            call.line = _callee_line(func)
            args = node.child_by_field_name("arguments")
            call.arg_count = sum(1 for a in args.named_children if a.type == "argument") if args is not None else 0
            if call.receiver is not None and call.receiver != "this":
                local_type = _lookup_local(scopes, call.receiver)
                if local_type is not None:
                    # A binding's type-variable status was settled where it was declared: a local
                    # function's `T` doesn't retype a variable it merely captures.
                    is_type_var = local_type == _TYPE_VARIABLE
                    call.receiver_local, call.receiver_type = True, (None if is_type_var else local_type or None)
                    call.receiver_type_variable = is_type_var
                elif call.receiver in type_vars:  # `T.Create()` on a local function's type parameter
                    call.receiver_type_variable = True
            verb = _CS_HTTP_METHODS.get(call.name.lower())
            if verb is not None:  # gate the arg walk on the cheap name check (perf)
                url = _first_string_arg(node)
                if url is not None and looks_like_route(url):
                    call.http_url, call.http_method = url, verb
            calls.append(call)
    elif kind == "variable_declaration":
        _walk_variable_declaration(node, calls, scopes, type_vars)
        return
    elif kind == "foreach_statement":
        # `foreach (Foo f in xs)`: walk the collection first, then declare the loop variable.
        right = node.child_by_field_name("right")
        if right is not None:
            _walk_calls(right, calls, scopes, type_vars)
        _declare_target(
            node.child_by_field_name("left"), _binding(_declared_type(node.child_by_field_name("type")), type_vars),
            scopes[-1],
        )
        body = node.child_by_field_name("body")
        if body is not None:
            _walk_calls(body, calls, scopes, type_vars)
        return
    elif kind in ("catch_declaration", "declaration_expression", "declaration_pattern", "recursive_pattern"):
        # `catch (FooException e)`, `out Foo x` / `out var x`, `is Foo f`, `is Foo { } f`; and
        # since tree-sitter-c-sharp 0.25, `var (a, b) = ...`: a parenthesized designation, untyped.
        name = node.child_by_field_name("name")
        if name is None:
            designation = next((c for c in node.named_children if c.type == "parenthesized_variable_designation"), None)
            _declare_target(designation, "", scopes[-1])
        else:
            _declare_target(
                name, _binding(_declared_type(node.child_by_field_name("type")), type_vars), scopes[-1],
            )
    elif kind in _RANGE_CLAUSE_KINDS:
        # A query range variable (untyped here), bound in the query's scope only once its source
        # has been walked -- `from client in client.Items` reads the OUTER `client`; a `join`'s key
        # selectors after the source may use it; a `let`'s value may not.
        range_variable = node.child_by_field_name("name") or next(
            (c for c in node.named_children if c.type == "identifier"), None
        )
        children = node.children
        in_at = next((i for i, c in enumerate(children) if c.type == "in"), None)
        declare_after = in_at + 1 if in_at is not None and in_at + 1 < len(children) else len(children) - 1
        for i, child in enumerate(children):
            if child is not range_variable:
                _walk_calls(child, calls, scopes, type_vars)
            if i == declare_after:
                _declare_target(range_variable, "", scopes[-1])
        return
    for child in node.children:
        _walk_calls(child, calls, scopes, type_vars)


def _walk_variable_declaration(
    node, calls: list[RawCall], scopes: list[dict[str, str]], type_vars: frozenset[str] = frozenset()
) -> None:
    """`Foo x = ...`, `var x = new Foo()`, `Foo x = new()`, `using var x = ...`, a `using (...)`
    resource, a `for` initializer: walk each initializer, THEN declare its variable (C# forbids a
    local in its own initializer, so the initializer's calls must not see it)."""
    declared = _binding(_declared_type(node.child_by_field_name("type")), type_vars)
    for declarator in node.named_children:
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        value = None
        for child in declarator.named_children:
            if child is not name_node and child.type not in ("tuple_pattern", "bracketed_argument_list"):
                value = child
        if value is not None:
            _walk_calls(value, calls, scopes, type_vars)
        local_type = declared if declared is not None else (
            _binding(_initializer_type(value), type_vars) if value is not None else ""
        )
        if name_node is not None:
            scopes[-1][name_node.text.decode()] = local_type
        else:  # `var (a, b) = ...` deconstruction -- element types aren't inferable syntactically
            tuple_node = next((c for c in declarator.named_children if c.type == "tuple_pattern"), None)
            _declare_target(tuple_node, "", scopes[-1])


_TYPE_VARIABLE = "\x00type-variable"
"""Scope entry for a binding declared with a local function's generic type parameter (`T x`)."""


def _binding(type_text: str | None, type_vars: frozenset[str]) -> str | None:
    """A declared type as a scope entry: _TYPE_VARIABLE when it names a type parameter of an
    enclosing local function (`T`, `T?`), else unchanged."""
    if type_text and type_vars and type_text.rstrip("?").strip() in type_vars:
        return _TYPE_VARIABLE
    return type_text


def _declared_type(type_node) -> str | None:
    """A declaration's explicit type text, "" for one we can't use (`dynamic`, or a missing type
    node -- e.g. a bare lambda parameter), or None for `var` (infer from the initializer)."""
    if type_node is None:
        return ""
    if type_node.type == "implicit_type":
        return None
    text = type_node.text.decode(errors="replace")
    return "" if text == "dynamic" else text


def _initializer_type(value) -> str:
    """The static type a `var` takes from its initializer, where the syntax alone says it:
    `new Foo<T>(...)`, `new Foo[n]`, `(Foo)x`, `x as Foo`, a string literal. Anything else (a call,
    a member access, `new()` -- which is only legal with an explicit type) is "" -- unknown."""
    kind = value.type
    if kind == "parenthesized_expression" and value.named_children:
        return _initializer_type(value.named_children[0])
    if kind in ("object_creation_expression", "array_creation_expression", "cast_expression"):
        type_node = value.child_by_field_name("type")
    elif kind == "as_expression":
        type_node = value.child_by_field_name("right")
    elif kind in _STRING_KINDS:
        return "string"
    else:
        return ""
    return type_node.text.decode(errors="replace") if type_node is not None else ""


def _declare_target(node, local_type: str | None, scope: dict[str, str]) -> None:
    """Bind a declared name (an identifier, or each identifier of a tuple/parenthesized
    designation) in `scope`. `local_type` None (`var` with no initializer to read) means unknown."""
    if node is None:
        return
    if node.type == "identifier":
        scope[node.text.decode()] = local_type or ""
        return
    for child in node.named_children:  # (a, b) designations: element types unknown
        _declare_target(child, "", scope)


def _declare_parameters(params_node, scope: dict[str, str], type_vars: frozenset[str] = frozenset()) -> None:
    """A lambda's / anonymous method's / local function's parameters: `(Foo x) => ...` is typed,
    an implicit `x => ...` (parameters is the bare `implicit_parameter`) is not."""
    if params_node is None:
        return
    if params_node.type == "implicit_parameter":
        scope[params_node.text.decode()] = ""
        return
    for param in _parameters(params_node):
        if param.name:
            scope[param.name] = _binding(_param_type(param.type), type_vars) or ""


def _lookup_local(scopes: list[dict[str, str]], name: str) -> str | None:
    for scope in reversed(scopes):
        if name in scope:
            return scope[name]
    return None


def _first_string_arg(invocation) -> str | None:
    """The first string argument of an invocation, unquoted -- the request URL for an HttpClient
    call. Interpolated URLs (`$"api/x/{id}"`) become `api/x/{param}` so they match a route template."""
    args = invocation.child_by_field_name("arguments")
    if args is None:
        return None
    for arg in args.children:
        for node in (arg, *arg.children):
            if node.type in ("string_literal", "verbatim_string_literal", "raw_string_literal"):
                text = node.text.decode()
                if text.startswith("@"):
                    text = text[1:]
                return text.strip('"')
    for arg in args.children:
        for node in (arg, *arg.children):
            if node.type == "interpolated_string_expression":
                return _interpolated_route(node.text.decode())
    return None


def _interpolated_route(text: str) -> str:
    """`$"api/widgets/{id}"` -> `api/widgets/{param}`: replace each top-level `{...}` (a C#
    interpolation) with `{param}`, then drop the `$`/`@` prefix and surrounding quotes."""
    out: list[str] = []
    depth = 0
    for ch in text:
        if ch == "{":
            if depth == 0:
                out.append("{param}")
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
    return "".join(out).lstrip("$@").strip('"')


def _callee_line(node) -> int:
    """1-based line of an invocation's callee identifier -- the last name token of its callee expression
    (type arguments, which may sit on a later line, are not part of the name)."""
    while node.type in ("member_access_expression", "generic_name"):
        inner = node.child_by_field_name("name") if node.type == "member_access_expression" else node.children[0]
        if inner is None:
            break
        node = inner
    return node.end_point[0] + 1


def _call_reference(node) -> RawCall:
    if node.type == "member_access_expression":
        name_node = node.child_by_field_name("name")
        if name_node is not None and name_node.type == "generic_name":
            # `services.AddScoped<IFoo, Foo>()`: the method's name is `AddScoped` -- the type
            # arguments are not part of it (a method is declared, indexed and keyed without them).
            name_node = name_node.children[0]
        name = name_node.text.decode() if name_node is not None else node.text.decode()
        receiver_node = node.child_by_field_name("expression")
        receiver = None
        # `predefined_type` is a keyword type named as a static receiver: `int.Parse(s)`, `string.Join(...)`.
        if receiver_node is not None and receiver_node.type in ("identifier", "this", "predefined_type"):
            receiver = receiver_node.text.decode()
        return RawCall(name=name, receiver=receiver, chained=receiver is None)
    if node.type == "generic_name":
        inner = node.children[0]
        return _call_reference(inner) if inner.type == "member_access_expression" else RawCall(name=inner.text.decode())
    return RawCall(name=node.text.decode())


def _type_text(node) -> str | None:
    return node.text.decode(errors="replace") if node is not None else None
