"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared state
-- safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned, no
tree-sitter node crosses the boundary). parse_source(source, path_label) holds the logic and
takes raw bytes, so a git blob can be parsed without touching disk.

Every node type / field name below was confirmed empirically against tree-sitter-swift 0.7.3
(see this package's grammar probe), not assumed. The grammar has a few traps worth stating:

- class/struct/enum/actor/extension are ALL `class_declaration`, discriminated by a
  `declaration_kind` field ("class"/"struct"/"enum"/"actor"/"extension"); `protocol` is its own
  `protocol_declaration`. A class/struct/enum/actor/protocol names its type via the `name` field (a
  `type_identifier`); an `extension`'s `name` field is a `user_type` (the type it extends).
- inheritance (`: A, B, C`) is a run of `inheritance_specifier` children (NOT a field), each with
  an `inherits_from` field = `user_type`. The class-vs-protocol split is deferred to resolution.
- `function_declaration` / `parameter` REUSE the field name `name`: it tags both the identifier
  (the func/param name, a `simple_identifier`) AND the type node (return type / param type). We
  disambiguate by node type -- the `simple_identifier` is the name, a non-identifier is the type.
- `property_declaration`: `name` field = a `pattern`; the type is a `type_annotation` child (no
  field); a `computed_value` field marks a computed property; a `value_binding_pattern` says
  var/let. `init_declaration` is a constructor (`name` field = the `init` keyword token).
- `enum_entry` can declare several cases at once (`case a, b, c` -> repeated `name` fields), with
  optional `data_contents` (associated values) / `raw_value` attaching to the preceding name.
- calls: `call_expression` whose callee is a `simple_identifier` (bare `foo()` / construction
  `Foo(...)`) or a `navigation_expression` (`x.m()` / `self.m()` / `Type.m()`), the latter split
  into a `target` and a `suffix` (`navigation_suffix` -> the member `simple_identifier`).
- arguments: a call's `call_suffix` holds the `value_arguments` and the trailing `lambda_literal`s, whose
  labels (after the first) are `name` siblings. A parameter's default value is a sibling, not a child.
"""

from __future__ import annotations

import re
from pathlib import Path

from auryn.core.docstrings import leading_comment
from auryn.ingestors.swift.grammar import new_parser
from auryn.ingestors.swift.raw_model import (
    FUNCTION_TYPE,
    RawArgument,
    RawCall,
    RawEnumMember,
    RawExtension,
    RawFile,
    RawFunction,
    RawImport,
    RawParameter,
    RawProperty,
    RawType,
)

_TYPE_KIND = {"class": "Class", "struct": "Struct", "enum": "Enum", "actor": "Class"}
"""Swift keyword -> node label. An actor is a reference type with members and conformances, so it is a
`Class`, marked `is_actor`. A keyword missing here is skipped (see build_type)."""
_ACCESS_LEVELS = frozenset({"open", "public", "internal", "fileprivate", "private"})


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


# Binary-operator expression nodes tree-sitter-swift can wrap around a call's real callee (see _extract_callee).
_BINARY_EXPRESSIONS = frozenset({
    "additive_expression", "multiplicative_expression", "comparison_expression", "equality_expression",
    "conjunction_expression", "disjunction_expression", "infix_expression", "nil_coalescing_expression",
    "range_expression", "bitwise_operation",
})


def parse_source(source: bytes, path_label: str) -> RawFile:
    tree = new_parser().parse(source)

    def txt(node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""

    def lines(node) -> tuple[int, int]:
        return node.start_point[0] + 1, node.end_point[0] + 1

    def type_text(node) -> str:
        return " ".join(txt(node).split()) if node is not None else ""

    def field_children(node, name: str) -> list:
        return [node.child(i) for i in range(node.child_count) if node.field_name_for_child(i) == name]

    def simple_type_name(node) -> str | None:
        """The bare base name a type node denotes: `Base` for `Base`, `Base<T>` (user_type +
        type_arguments), `Base?` (optional_type), `[Base]` (array_type). None if it names none."""
        if node is None:
            return None
        if node.type == "type_identifier":
            return txt(node)
        if node.type == "user_type":
            ti = next((c for c in node.children if c.type == "type_identifier"), None)
            if ti is not None:
                return txt(ti)
            subs = [c for c in node.children if c.type == "user_type"]
            if subs:
                return simple_type_name(subs[-1])
        stack = list(node.children)
        while stack:
            n = stack.pop(0)
            if n.type == "type_identifier":
                return txt(n)
            stack.extend(n.children)
        return None

    def type_parameters(node) -> list[str]:
        tp = next((c for c in node.children if c.type == "type_parameters"), None)
        if tp is None:
            return []
        out: list[str] = []
        for c in tp.named_children:
            if c.type == "type_identifier":
                out.append(txt(c))
            else:
                ti = next((g for g in c.children if g.type == "type_identifier"), None)
                if ti is not None:
                    out.append(txt(ti))
        return out

    def inherited_names(node) -> list[str]:
        out: list[str] = []
        for spec in node.children:
            if spec.type != "inheritance_specifier":
                continue
            nm = simple_type_name(spec.child_by_field_name("inherits_from"))
            if nm:
                out.append(nm)
        return out

    def _attr_name(attr_node) -> str:
        return txt(attr_node).lstrip("@").split("(")[0].strip()

    def modifiers_of(node) -> tuple[list[str], list[str], str, bool]:
        """(keyword modifiers, attribute names, accessibility, is_static) from a `modifiers`
        child. accessibility defaults to Swift's implicit `internal`."""
        mods_node = next((c for c in node.children if c.type == "modifiers"), None)
        if mods_node is None:
            return [], [], "internal", False
        keywords: list[str] = []
        attributes: list[str] = []
        for c in mods_node.children:
            if c.type == "attribute":
                attributes.append(_attr_name(c))
            elif c.is_named:
                keywords.append(txt(c))
        access = "internal"
        for k in keywords:
            base = k.split("(")[0]
            if base in _ACCESS_LEVELS:
                access = base
                break
        is_static = any(k in ("static", "class") for k in keywords)
        return keywords, attributes, access, is_static

    def _operator_operand(prefix):
        """The operand of an operator prefix expression (`!x`, `-x`, `&x`); None for an implicit
        member (`.success`), whose operation is the dot."""
        operation = prefix.child_by_field_name("operation")
        if operation is None or operation.type == ".":
            return None
        return prefix.child_by_field_name("target")

    def _receiver_key(target) -> str | None:
        while target is not None and target.type == "prefix_expression":  # tree-sitter-swift < 0.7.4: `!x.m()`
            target = _operator_operand(target)  # None for an implicit member (`.x`)
        if target is None:
            return None
        t = target.type
        if t == "self_expression":
            return "self"
        if t == "simple_identifier":
            return txt(target)
        if t == "navigation_expression":
            suffix = target.child_by_field_name("suffix")
            if suffix is not None:
                sid = next((c for c in suffix.children if c.type == "simple_identifier"), None)
                return txt(sid) if sid is not None else None
        return None

    def _label(written: str) -> str:
        """An argument label as a caller means it: `_` is no label, and `` `in` `` is `in`."""
        label = written.strip("`")
        return "" if label == "_" else label

    def _arguments(call_node) -> tuple[RawArgument, ...] | None:
        """RawCall.arguments of a call."""
        suffix = next((c for c in call_node.children if c.type == "call_suffix"), None)
        if suffix is None:
            return None
        out: list[RawArgument] = []
        trailing_label = None  # of the next trailing closure; the first one has none
        for c in suffix.children:
            if c.type == "value_arguments":
                if c.children[0].type == "[" or any(a.type == "ERROR" for a in c.children):
                    return None
                for argument in c.children:
                    if argument.type == "value_argument":
                        # `f(a:b:)` names a function: one node holds all its labels.
                        reference = field_children(argument, "reference_specifier")
                        out.extend(RawArgument(_label(txt(r))) for r in reference or [argument.child_by_field_name("name")])
            elif c.type == "simple_identifier":
                trailing_label = _label(txt(c))
            elif c.type == "lambda_literal":
                out.append(RawArgument(trailing_label, is_trailing_closure=True))
        # `await f(x) { ... }` and `a + f(x) { ... }` parse as a call of `await f(x)` or `a + f(x)`: the
        # closures of a call around an expression that ends with this one are this one's.
        inner, outer = call_node, call_node.parent
        while outer is not None and outer.type != "call_expression" and outer.end_byte == call_node.end_byte:
            inner, outer = outer, outer.parent
        if outer is not None and outer.type == "call_expression" and outer.children[0] == inner:
            closures = _arguments(outer)
            if closures and closures[0].is_trailing_closure:
                out.extend(closures)
        return tuple(out)

    def _extract_callee(call_node) -> tuple[RawCall, int] | None:
        """The call's RawCall and the 1-based line of its callee identifier (`b` in `a\n  .b()`)."""
        callee = next((c for c in call_node.named_children if c.type != "call_suffix"), None)
        if callee is None:
            return None
        # tree-sitter-swift parses `return a + f(x)` as call_expression(additive_expression(a + f), (x)):
        # the call suffix lands on the whole binary expression, whose rightmost operand is the real callee.
        # Likewise `!a.b(c)` (tree-sitter-swift 0.7.4) or `-abs(x)`: call_expression(prefix_expression(op, a.b),
        # (c)); the operand is the real callee. `.success(x)` (an implicit member, op ".") stays unresolved.
        while True:
            if callee.type in _BINARY_EXPRESSIONS and callee.named_children:
                callee = callee.named_children[-1]
            elif callee.type == "prefix_expression" and _operator_operand(callee) is not None:
                callee = _operator_operand(callee)
            else:
                break
        if callee.type == "simple_identifier":  # bare `foo()` or construction `Foo(...)`
            return RawCall(name=txt(callee), receiver=None, arguments=_arguments(call_node)), callee.start_point[0] + 1
        if callee.type == "navigation_expression":
            suffix = callee.child_by_field_name("suffix")
            if suffix is None:
                return None
            member = next((c for c in suffix.children if c.type == "simple_identifier"), None)
            if member is None:
                return None
            return (RawCall(name=txt(member), receiver=_receiver_key(callee.child_by_field_name("target")),
                            arguments=_arguments(call_node)),
                    member.start_point[0] + 1)
        return None

    def collect_calls(body) -> list[RawCall]:
        if body is None:
            return []
        out: list[RawCall] = []
        seen: dict = {}  # (name, receiver, arguments) -> its RawCall, which collects every site's line
        stack = [body]
        while stack:
            n = stack.pop()
            if n.type == "call_expression":
                found = _extract_callee(n)
                if found is not None and found[0].name:
                    call, line = found
                    key = (call.name, call.receiver, call.arguments)
                    if key not in seen:
                        seen[key] = call
                        out.append(call)
                    seen[key].lines.append(line)
            stack.extend(n.children)
        return out

    def _closure_type(node) -> str | None:
        """RawParameter.closure_type of a type node."""
        while node is not None:
            if node.type == "optional_type":
                node = node.child_by_field_name("wrapped")
            elif node.type == "user_type" and re.match(r"(?:Swift\.)?Optional\s*<", txt(node)):
                node = next(c for c in node.children if c.type == "type_arguments").child_by_field_name("name")
            elif node.type == "tuple_type" and len(node.named_children) == 1:  # parentheses
                node = next((c for c in field_children(node.named_children[0], "name") if c.type != "simple_identifier"), None)
            else:
                break
        if node is None or node.type != "user_type":
            return FUNCTION_TYPE if node is not None and node.type == "function_type" else None
        # The grammar reads `sending Result<T>` as a type `sending` and an ERROR `Result`.
        names = [txt(c) for c in node.children if c.type in ("type_identifier", "ERROR")]
        if len(names) > 1 and names[0] in ("sending", "Swift"):
            names = names[1:]
        return None if names[-1] in ("Type", "Protocol") else ".".join(names)

    def _has_default(parameter) -> bool:
        after = parameter.next_sibling
        while after is not None and after.type in ("comment", "multiline_comment"):
            after = after.next_sibling
        return after is not None and after.type == "="

    def parameters(node) -> list[RawParameter]:
        out: list[RawParameter] = []
        pos = 0
        for c in node.children:
            if c.type != "parameter":
                continue
            name_children = field_children(c, "name")
            internal = next((txt(n) for n in name_children if n.type == "simple_identifier"), "")
            type_node = next((n for n in name_children if n.type != "simple_identifier"), None)
            ext = c.child_by_field_name("external_name")
            # `_ name` suppresses the argument label; no external label -> the label IS the parameter name
            label = _label(txt(ext) if ext is not None else internal)
            out.append(
                RawParameter(
                    name=internal,
                    type=type_text(type_node),
                    position=pos,
                    label=label,
                    is_variadic=any(g.type == "..." for g in c.children),
                    has_default=_has_default(c),
                    closure_type=_closure_type(type_node),
                )
            )
            pos += 1
        return out

    def _func_name(node) -> str:
        return next((txt(n) for n in field_children(node, "name") if n.type == "simple_identifier"), "")

    def _return_type(node) -> str | None:
        node_ = next((n for n in field_children(node, "name") if n.type != "simple_identifier"), None)
        return type_text(node_) or None

    def build_function(node, kind: str, has_body: bool) -> RawFunction:
        keywords, attributes, access, is_static = modifiers_of(node)
        ls, le = lines(node)
        return RawFunction(
            name="init" if kind == "INITIALIZER" else _func_name(node),
            kind=kind,
            accessibility=access,
            modifiers=keywords,
            attributes=attributes,
            return_type=None if kind == "INITIALIZER" else _return_type(node),
            parameters=parameters(node),
            parameters_known=not any(c.type == "ERROR" for c in node.children),
            calls=collect_calls(node.child_by_field_name("body")),
            is_static=is_static,
            has_body=has_body,
            source=txt(node),
            doc=leading_comment(node, source),
            line_start=ls,
            line_end=le,
        )

    def _pattern_name(pat) -> str:
        """The bound identifier of a `pattern`. A plain `property_declaration`'s name-pattern is
        just the identifier, but a `protocol_property_declaration`'s wraps the var/let binding
        inside the pattern -- so we pull the `simple_identifier` out rather than take the text."""
        if pat is None:
            return ""
        sid = next((c for c in pat.named_children if c.type == "simple_identifier"), None)
        if sid is not None:
            return txt(sid)
        for c in pat.named_children:
            r = _pattern_name(c)
            if r:
                return r
        return txt(pat)

    def build_property(node, is_requirement: bool = False) -> RawProperty:
        keywords, _attrs, access, is_static = modifiers_of(node)
        pat = node.child_by_field_name("name")
        vbp = next((c for c in node.children if c.type == "value_binding_pattern"), None)
        if vbp is None and pat is not None:  # protocol requirements nest the binding in the pattern
            vbp = next((c for c in pat.named_children if c.type == "value_binding_pattern"), None)
        ta = next((c for c in node.children if c.type == "type_annotation"), None)
        ptype = type_text(ta.named_children[0]) if ta is not None and ta.named_children else ""
        ls, le = lines(node)
        return RawProperty(
            name=_pattern_name(pat),
            type=ptype,
            accessibility=access,
            modifiers=keywords,
            is_static=is_static,
            is_computed=is_requirement or node.child_by_field_name("computed_value") is not None,
            is_constant=(txt(vbp) == "let") if vbp is not None else False,
            line_start=ls,
            line_end=le,
        )

    def build_enum_entry(node) -> list[RawEnumMember]:
        out: list[RawEnumMember] = []
        cur: RawEnumMember | None = None
        for i in range(node.child_count):
            child = node.child(i)
            fname = node.field_name_for_child(i)
            if fname == "name":
                cur = RawEnumMember(name=txt(child))
                out.append(cur)
            elif fname == "data_contents" and cur is not None:
                cur.associated_values = [type_text(c) for c in child.named_children]
            elif fname == "raw_value" and cur is not None:
                cur.raw_value = txt(child)
        return out

    def dispatch_member(member, rt: RawType) -> None:
        t = member.type
        if t == "property_declaration":
            rt.properties.append(build_property(member))
        elif t == "protocol_property_declaration":
            rt.properties.append(build_property(member, is_requirement=True))
        elif t == "function_declaration":
            rt.methods.append(build_function(member, "METHOD", has_body=member.child_by_field_name("body") is not None))
        elif t == "protocol_function_declaration":
            rt.methods.append(build_function(member, "METHOD", has_body=False))
        elif t == "init_declaration":
            rt.methods.append(build_function(member, "INITIALIZER", has_body=True))
        elif t == "enum_entry":
            rt.enum_members.extend(build_enum_entry(member))
        elif t == "class_declaration" and _decl_kind(member) != "extension":
            add_type(rt.nested_types, member)
        elif t == "protocol_declaration":
            add_type(rt.nested_types, member)
        elif t == "typealias_declaration":
            add_typealias(member)

    def add_typealias(node) -> None:
        rf.typealiases.append(txt(next((c for c in node.children if c.type == "type_identifier"), None)))

    def _decl_kind(node) -> str:
        dk = node.child_by_field_name("declaration_kind")
        return txt(dk) if dk is not None else "protocol"

    def add_type(types: list[RawType], node) -> None:
        rt = build_type(node)
        if rt is not None:
            types.append(rt)

    def build_type(node) -> RawType | None:
        """The type a declaration names, or None for a kind of type this parser doesn't know: that
        one declaration is left out, never the whole project's Swift."""
        decl_kind = _decl_kind(node)
        kind = "Interface" if node.type == "protocol_declaration" else _TYPE_KIND.get(decl_kind)
        if kind is None:
            return None
        keywords, attributes, access, _is_static = modifiers_of(node)
        ls, le = lines(node)
        rt = RawType(
            kind=kind,
            name=simple_type_name(node.child_by_field_name("name")) or "",
            accessibility=access,
            modifiers=keywords,
            attributes=attributes,
            type_parameters=type_parameters(node),
            inherits=inherited_names(node),
            is_actor=decl_kind == "actor",
            source=txt(node),
            doc=leading_comment(node, source),
            line_start=ls,
            line_end=le,
        )
        body = node.child_by_field_name("body")
        if body is not None:
            for member in body.named_children:
                dispatch_member(member, rt)
        return rt

    def build_extension(node) -> RawExtension:
        ls, le = lines(node)
        ext = RawExtension(
            type_name=simple_type_name(node.child_by_field_name("name")) or "",
            conformances=inherited_names(node),
            line_start=ls,
            line_end=le,
        )
        body = node.child_by_field_name("body")
        if body is not None:
            for member in body.named_children:
                t = member.type
                if t == "property_declaration":
                    ext.properties.append(build_property(member))
                elif t == "function_declaration":
                    ext.methods.append(build_function(member, "METHOD", has_body=member.child_by_field_name("body") is not None))
                elif t == "init_declaration":
                    ext.methods.append(build_function(member, "INITIALIZER", has_body=True))
                elif t == "typealias_declaration":
                    add_typealias(member)
        return ext

    rf = RawFile(path=path_label)
    for child in tree.root_node.named_children:
        t = child.type
        if t == "import_declaration":
            ident = next((c for c in child.named_children if c.type in ("identifier", "simple_identifier")), None)
            if ident is not None:
                rf.imports.append(RawImport(name=txt(ident).split(".")[0]))
        elif t == "class_declaration":
            if _decl_kind(child) == "extension":
                rf.extensions.append(build_extension(child))
            else:
                add_type(rf.types, child)
        elif t == "protocol_declaration":
            add_type(rf.types, child)
        elif t == "function_declaration":
            rf.functions.append(build_function(child, "FUNCTION", has_body=True))
        elif t == "typealias_declaration":
            add_typealias(child)
        # top-level `let`/`var` globals (property_declaration at file scope) are intentionally not
        # modelled -- Swift has no source module tier to hang them off, and they're rare.
    return rf
