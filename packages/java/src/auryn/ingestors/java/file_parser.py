"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared
state -- safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned,
no tree-sitter node crosses the boundary). parse_source(source, path_label) holds the logic
and takes raw bytes, so a git blob can be parsed without touching disk.

Every node type / field name below was confirmed empirically against tree-sitter-java 0.23.5
(see the package's grammar probe), not assumed:

- top level: `package_declaration` (child scoped_identifier/identifier), `import_declaration`
  (scoped_identifier + optional `asterisk`/`static`), and the type declarations
  `class_declaration` / `interface_declaration` / `enum_declaration` / `record_declaration`.
- class: fields `name`, `type_parameters`, `superclass` (single), `interfaces`
  (super_interfaces -> type_list), `body` (class_body); interface uses `extends_interfaces`.
- members: `field_declaration` (modifiers + [type] + repeated [declarator] variable_declarator),
  `method_declaration` ([type]=return, [name], [parameters], optional `throws`, [body]),
  `constructor_declaration` (no return type), nested type declarations.
- modifiers: keyword tokens (public/static/final/abstract/...) are ANONYMOUS children of the
  `modifiers` node; annotations are its named `marker_annotation`/`annotation` children.
- calls: `method_invocation` ([object]?, [name], [arguments]) and `object_creation_expression`
  ([type], [arguments]); `super(...)`/`this(...)` are explicit_constructor_invocation, ignored.
"""

from __future__ import annotations

from pathlib import Path

from auryn.core.docstrings import leading_comment
from auryn.ingestors.java.grammar import new_parser
from auryn.ingestors.java.raw_model import (
    RawAnnotation,
    RawCall,
    RawEnumMember,
    RawField,
    RawFile,
    RawImport,
    RawMethod,
    RawParameter,
    RawType,
)

_TYPE_DECL_KINDS = {
    "class_declaration": "Class",
    "interface_declaration": "Interface",
    "enum_declaration": "Enum",
    "record_declaration": "Record",
}
_ACCESS_KEYWORDS = ("public", "private", "protected")
# Nodes that open a new lexical scope for local variables (collect_calls' receiver typing). A plain
# `switch_block_statement_group` is deliberately absent: an old-style `case` group's locals are scoped
# to the whole switch block (fall-through), unlike an arrow `switch_rule`'s.
_SCOPE_KINDS = frozenset({
    "block", "constructor_body", "for_statement", "enhanced_for_statement", "catch_clause",
    "try_with_resources_statement", "lambda_expression", "switch_rule", "class_body",
    "method_declaration", "constructor_declaration",
})


class _Scope:
    """One lexical scope of a method body: name -> declared type text (None = a local whose type isn't
    knowable from its declaration). `lookup` walks outward, so an inner declaration shadows an outer one."""

    __slots__ = ("names", "parent")

    def __init__(self, parent: "_Scope | None"):
        self.names: dict[str, str | None] = {}
        self.parent = parent

    def declare(self, name: str, type_text: str | None) -> None:
        if name:
            self.names[name] = type_text

    def lookup(self, name: str) -> tuple[bool, str | None]:
        """(is a local/parameter in scope, its declared type or None)."""
        scope = self
        while scope is not None:
            if name in scope.names:
                return True, scope.names[name]
            scope = scope.parent
        return False, None


def _head_name(type_text: str | None) -> str:
    """The simple name a type-as-written denotes: `Foo` for `Foo`, `List<T>`, `Foo[]`, `a.b.Foo`."""
    head = (type_text or "").split("<", 1)[0].split("[", 1)[0].strip()
    return head.rsplit(".", 1)[-1]


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    tree = new_parser().parse(source)
    rf = RawFile(path=path_label)

    def txt(node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""

    def lines(node) -> tuple[int, int]:
        return node.start_point[0] + 1, node.end_point[0] + 1

    def field(node, name):
        return node.child_by_field_name(name) if node is not None else None

    def first_type_name_node(node):
        """The NODE of the bare simple name a type denotes: `Base` for `Base`, `Base<T>` (generic_type),
        or the FINAL segment `Base` for `pkg.Base` (scoped_type_identifier). None if it names nothing. The
        node (not just its text) is what a constructor call site needs for its line -- SCIP anchors the
        `<init>` occurrence at this final identifier, which for a multiline `new pkg.\n Base()` sits on a
        different line than the scoped type's start."""
        if node is None:
            return None
        if node.type == "type_identifier":
            return node
        if node.type == "generic_type":
            return first_type_name_node(node.child(0))
        if node.type == "scoped_type_identifier":
            last = None  # last segment is the simple name
            for c in node.children:
                if c.type == "type_identifier":
                    last = c
            return last
        stack = list(node.children)  # descend to the first type_identifier we can find
        while stack:
            n = stack.pop(0)
            if n.type == "type_identifier":
                return n
            stack.extend(n.children)
        return None

    def first_type_name(node) -> str | None:
        """The bare simple name a type node denotes (see first_type_name_node). None if it names nothing."""
        n = first_type_name_node(node)
        return txt(n) if n is not None else None

    def modifiers_of(node) -> tuple[list[str], list[RawAnnotation]]:
        """(keyword modifiers, annotations) from a declaration's `modifiers` child."""
        mods_node = next((c for c in node.children if c.type == "modifiers"), None)
        if mods_node is None:
            return [], []
        keywords: list[str] = []
        annotations: list[RawAnnotation] = []
        for c in mods_node.children:
            if c.type in ("marker_annotation", "annotation"):
                annotations.append(_annotation(c))
            elif not c.is_named:  # public/private/protected/static/final/abstract/...
                keywords.append(c.type)
        return keywords, annotations

    def _annotation(node) -> RawAnnotation:
        name = first_type_name(field(node, "name")) or txt(field(node, "name"))
        args: list[str] = []
        arglist = field(node, "arguments")
        if arglist is not None:
            for a in arglist.named_children:
                args.append(txt(a))
        return RawAnnotation(name=name or "", arguments=args)

    def accessibility(keywords: list[str]) -> str:
        for kw in _ACCESS_KEYWORDS:
            if kw in keywords:
                return kw
        return "package"  # Java's default (package-private)

    def type_parameters(node) -> list[str]:
        tp = field(node, "type_parameters")
        if tp is None:
            return []
        out = []
        for c in tp.named_children:
            if c.type == "type_parameter":
                ident = next((g for g in c.children if g.type == "type_identifier"), None)
                if ident is not None:
                    out.append(txt(ident))
        return out

    def interface_names(super_interfaces_or_extends) -> list[str]:
        if super_interfaces_or_extends is None:
            return []
        type_list = next((c for c in super_interfaces_or_extends.children if c.type == "type_list"), None)
        if type_list is None:
            return []
        out = []
        for c in type_list.named_children:
            nm = first_type_name(c)
            if nm:
                out.append(nm)
        return out

    def parameters(formal_parameters_node) -> list[RawParameter]:
        if formal_parameters_node is None:
            return []
        out: list[RawParameter] = []
        pos = 0
        for c in formal_parameters_node.children:
            if c.type == "formal_parameter":
                name_node = field(c, "name")
                out.append(
                    RawParameter(
                        name=txt(name_node), type=_type_text(field(c, "type")), position=pos,
                        is_final=any(g.type == "final" for g in c.children),
                    )
                )
                pos += 1
            elif c.type == "spread_parameter":  # `T... name`
                type_node = next((g for g in c.children if g.type not in ("...", "variable_declarator")), None)
                declarator = next((g for g in c.children if g.type == "variable_declarator"), None)
                name_node = field(declarator, "name") if declarator is not None else None
                out.append(
                    RawParameter(
                        name=txt(name_node), type=_type_text(type_node), position=pos, is_varargs=True,
                    )
                )
                pos += 1
        return out

    def _type_text(node) -> str:
        return " ".join(txt(node).split()) if node is not None else ""

    def declared_type(type_node, declarator=None, generics: frozenset = frozenset()) -> str | None:
        """A local's static type as written, for receiver typing. `var` takes the initializer's type
        when it is written there (`new T(...)`, `(T) x`); a type variable of the enclosing method/type
        (`T x`) names no concrete type. None = not knowable from the declaration."""
        if _type_text(type_node) == "var":
            value = field(declarator, "value")
            written = value is not None and value.type in ("object_creation_expression", "cast_expression")
            type_node = field(value, "type") if written else None
        text = _type_text(type_node)
        if not text or text == "var" or _head_name(text) in generics:
            return None
        if declarator is not None and any(c.type == "dimensions" for c in declarator.children):
            text += "[]"  # C-style array declarator `Foo x[]`
        return text

    def collect_calls(body, params: list[RawParameter], generics: frozenset) -> list[RawCall]:
        """Every call site in `body`, in source order. Walks with a block-scope chain so an identifier
        receiver that names a local variable / parameter in scope is typed from ITS declaration
        (shadowing a field, an outer local, or a sibling block's same-named local)."""
        if body is None:
            return []
        out: list[RawCall] = []
        seen: set = set()
        root = _Scope(None)
        for p in params:
            root.declare(p.name, None if p.is_varargs or _head_name(p.type) in generics else (p.type or None))
        stack = [(body, root)]
        while stack:
            n, scope = stack.pop()
            t = n.type
            if t in _SCOPE_KINDS:
                scope = _Scope(scope)
            if t == "method_invocation":
                name_node = field(n, "name")
                obj = field(n, "object")
                recv = None
                local, rtype = False, None
                if obj is not None and obj.type == "this":
                    recv = "this"
                elif obj is not None and obj.type == "identifier":
                    recv = txt(obj)
                    local, rtype = scope.lookup(recv)
                nm = txt(name_node)
                line = (name_node.start_point[0] + 1) if name_node is not None else 0
                # the line is part of the dedup key: the deep pass's line-precise gate needs EVERY call
                # site's line, so `store.put()` on two lines keeps both (a name-only key would drop one).
                key = (nm, recv, False, line)
                if nm and key not in seen:
                    seen.add(key)
                    out.append(RawCall(name=nm, receiver=recv, is_new=False, line=line,
                                       receiver_local=local, receiver_type=rtype))
            elif t == "object_creation_expression":
                name_node = first_type_name_node(field(n, "type"))  # the FINAL type identifier, not the
                nm = txt(name_node) if name_node is not None else None  # scoped type's start -- SCIP anchors
                line = (name_node.start_point[0] + 1) if name_node is not None else 0  # <init> here
                key = (nm, None, True, line)
                if nm and key not in seen:
                    seen.add(key)
                    out.append(RawCall(name=nm, receiver=None, is_new=True, line=line))
            # -- declarations: bind into the CURRENT scope, visible to the later siblings / subtree --
            elif t in ("local_variable_declaration", "field_declaration"):  # field: an anonymous/local class
                type_node = field(n, "type")
                for d in n.children:
                    if d.type == "variable_declarator":
                        scope.declare(txt(field(d, "name")), declared_type(type_node, d, generics))
            elif t in ("formal_parameter", "resource", "enhanced_for_statement"):
                name_node = field(n, "name")
                if name_node is not None:  # a Java 9 `try (existing)` resource has no name
                    type_node = field(n, "type")
                    # a for-each's `value` is the ITERABLE, not an initializer: `for (var x : new L())`
                    # gives x the ELEMENT type, which isn't written -> unknown.
                    foreach_var = t == "enhanced_for_statement" and _type_text(type_node) == "var"
                    scope.declare(txt(name_node), None if foreach_var else declared_type(type_node, n, generics))
            elif t == "spread_parameter":
                declarator = next((c for c in n.children if c.type == "variable_declarator"), None)
                if declarator is not None:
                    scope.declare(txt(field(declarator, "name")), None)  # `T... xs` is an array
            elif t == "catch_formal_parameter":
                catch_type = next((c for c in n.children if c.type == "catch_type"), None)
                types = [c for c in catch_type.named_children] if catch_type is not None else []
                # a multi-catch `A | B e` has no single declared type -> unknown
                scope.declare(txt(field(n, "name")), declared_type(types[0], None, generics) if len(types) == 1 else None)
            elif t == "instanceof_expression":
                name_node = field(n, "name")  # `o instanceof Foo f` -- flow-scoped; bound in the enclosing scope
                if name_node is not None:
                    scope.declare(txt(name_node), declared_type(field(n, "right"), None, generics))
            elif t == "type_pattern":  # `case Foo f ->` / `instanceof` record-less pattern
                kids = n.named_children
                if len(kids) >= 2 and kids[-1].type == "identifier":
                    scope.declare(txt(kids[-1]), declared_type(kids[0], None, generics))
            elif t == "lambda_expression":
                params_node = field(n, "parameters")
                if params_node is not None and params_node.type == "identifier":
                    scope.declare(txt(params_node), None)  # untyped `x -> ...`
                elif params_node is not None and params_node.type == "inferred_parameters":
                    for c in params_node.named_children:
                        scope.declare(txt(c), None)
                # typed `(Foo a) -> ...` binds via its formal_parameter children
            stack.extend((c, scope) for c in reversed(n.children))
        return out

    def build_method(node, kind: str, generics: frozenset, scope_params: list[RawParameter] | None = None) -> RawMethod:
        """`generics` = the enclosing types' type variables; `scope_params` = extra names in scope in the
        body that aren't the method's own parameters (a record compact constructor's components)."""
        keywords, annotations = modifiers_of(node)
        throws_node = next((c for c in node.children if c.type == "throws"), None)
        throws = [first_type_name(c) for c in throws_node.named_children] if throws_node is not None else []
        body = field(node, "body")
        params = parameters(field(node, "parameters"))
        ls, le = lines(node)
        return RawMethod(
            name=txt(field(node, "name")),
            kind=kind,
            accessibility=accessibility(keywords),
            modifiers=keywords,
            return_type=_type_text(field(node, "type")) if kind == "ORDINARY" else None,
            parameters=params,
            throws=[t for t in throws if t],
            annotations=annotations,
            calls=collect_calls(body, (scope_params or []) + params, generics | set(type_parameters(node))),
            source=txt(node),
            doc=leading_comment(node, source),
            line_start=ls, line_end=le,
        )

    def build_fields(node) -> list[RawField]:
        keywords, annotations = modifiers_of(node)
        type_text = _type_text(field(node, "type"))
        ls, le = lines(node)
        out = []
        for declarator in node.children:
            if declarator.type != "variable_declarator":
                continue
            name_node = field(declarator, "name")
            out.append(
                RawField(
                    name=txt(name_node), type=type_text, accessibility=accessibility(keywords),
                    modifiers=keywords, annotations=annotations, line_start=ls, line_end=le,
                )
            )
        return out

    def enum_members(enum_body) -> list[RawEnumMember]:
        out = []
        for c in enum_body.children:
            if c.type == "enum_constant":
                arglist = field(c, "arguments")
                args = [txt(a) for a in arglist.named_children] if arglist is not None else []
                out.append(RawEnumMember(name=txt(field(c, "name")), arguments=args))
        return out

    def dispatch_member(member, rt: RawType, generics: frozenset) -> None:
        if member.type == "field_declaration":
            rt.fields.extend(build_fields(member))
        elif member.type == "method_declaration":
            rt.methods.append(build_method(member, "ORDINARY", generics))
        elif member.type == "constructor_declaration":
            rt.methods.append(build_method(member, "CONSTRUCTOR", generics))
        elif member.type == "compact_constructor_declaration":  # record compact ctor: components in scope
            rt.methods.append(build_method(member, "CONSTRUCTOR", generics, rt.record_components))
        elif member.type in _TYPE_DECL_KINDS:
            rt.nested_types.append(build_type(member, rt.package, generics))

    def build_type(node, package: str, outer_generics: frozenset = frozenset()) -> RawType:
        """`outer_generics` = the enclosing types' type variables (visible in a nested type's bodies)."""
        kind = _TYPE_DECL_KINDS[node.type]
        keywords, annotations = modifiers_of(node)
        ls, le = lines(node)
        rt = RawType(
            kind=kind, name=txt(field(node, "name")), package=package,
            accessibility=accessibility(keywords), modifiers=keywords,
            type_parameters=type_parameters(node), annotations=annotations,
            source=txt(node), doc=leading_comment(node, source), line_start=ls, line_end=le,
        )

        if kind == "Class":
            rt.superclass = first_type_name(field(node, "superclass"))
            rt.interfaces = interface_names(field(node, "interfaces"))
        elif kind == "Interface":
            ext = next((c for c in node.children if c.type == "extends_interfaces"), None)
            rt.interfaces = interface_names(ext)
        elif kind in ("Enum", "Record"):
            rt.interfaces = interface_names(field(node, "interfaces"))

        if kind == "Record":
            rt.record_components = parameters(field(node, "parameters"))

        body = field(node, "body")
        if body is None:
            return rt
        generics = outer_generics | frozenset(rt.type_parameters)

        if body.type == "enum_body":
            rt.enum_members = enum_members(body)
            decls = next((c for c in body.children if c.type == "enum_body_declarations"), None)
            if decls is not None:
                for member in decls.children:
                    dispatch_member(member, rt, generics)
            return rt

        for member in body.children:  # class_body / interface_body
            dispatch_member(member, rt, generics)
        return rt

    for child in tree.root_node.children:
        if child.type == "package_declaration":
            name_node = next((c for c in child.children if c.type in ("scoped_identifier", "identifier")), None)
            rf.package = txt(name_node)
        elif child.type == "import_declaration":
            name_node = next((c for c in child.children if c.type in ("scoped_identifier", "identifier")), None)
            rf.imports.append(
                RawImport(
                    name=txt(name_node),
                    is_static=any(c.type == "static" for c in child.children),
                    is_wildcard=any(c.type == "asterisk" for c in child.children),
                )
            )
        elif child.type in _TYPE_DECL_KINDS:
            rf.types.append(build_type(child, rf.package))

    return rf
