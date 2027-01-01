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
# to the whole `switch_block` (fall-through), unlike an arrow `switch_rule`'s. A for-each and a
# try-with-resources scope only part of their children, so collect_calls opens those scopes itself.
_SCOPE_KINDS = frozenset({
    "block", "constructor_body", "for_statement", "catch_clause", "lambda_expression", "switch_block",
    "switch_rule", "class_body", "method_declaration", "constructor_declaration",
})


# Statements an unlabeled `break` exits: a `break` inside one of these doesn't leave an enclosing loop.
_BREAKABLE = frozenset({"while_statement", "do_statement", "for_statement", "enhanced_for_statement",
                        "switch_expression", "switch_statement"})


# Declarations that introduce type variables (`class L<T>`, `<T> void g(T x)`).
_GENERIC_DECLS = frozenset({"class_declaration", "interface_declaration", "record_declaration",
                            "method_declaration", "constructor_declaration"})


class _Scope:
    """One lexical scope of a method body: name -> declared type text (None = a local whose type isn't
    knowable from its declaration). `lookup` walks outward, so an inner declaration shadows an outer one.
    A `forward` scope holds only names bound on entry (a colon-style `case` group's pattern variables) and
    passes later declarations to its parent (that group's ordinary locals belong to the whole switch)."""

    __slots__ = ("names", "parent", "forward", "generics")

    def __init__(self, parent: "_Scope | None", forward: bool = False, generics: frozenset = frozenset()):
        self.names: dict[str, str | None] = {}
        self.parent = parent
        self.forward = forward
        # the type variables in scope: the enclosing types' and methods', a local class's / generic method's
        self.generics: frozenset = (parent.generics if parent is not None else frozenset()) | generics

    def declare(self, name: str, type_text: str | None) -> None:
        if self.forward and self.parent is not None:
            self.parent.declare(name, type_text)
        elif name:
            self.names[name] = type_text

    def lookup(self, name: str) -> tuple[bool, str | None]:
        """(is a local/parameter in scope, its declared type or None)."""
        scope = self
        while scope is not None:
            if name in scope.names:
                return True, scope.names[name]
            scope = scope.parent
        return False, None


def _type_var_name(type_text: str | None) -> str:
    """The name a type-as-written uses when it could be a type variable: `T` for `T`, `T[]`; a
    qualified `p.Store` stays `p.Store` -- a type variable is never qualified, so `p.Store` is the type
    even where a type parameter is named `Store`."""
    return (type_text or "").split("<", 1)[0].split("[", 1)[0].strip()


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

    def interface_refs(super_interfaces_or_extends) -> list[str]:
        if super_interfaces_or_extends is None:
            return []
        type_list = next((c for c in super_interfaces_or_extends.children if c.type == "type_list"), None)
        if type_list is None:
            return []
        return [ref for c in type_list.named_children if (ref := _type_text(c))]

    def superclass_ref(superclass_node) -> str | None:
        if superclass_node is None:
            return None
        type_node = next((c for c in superclass_node.named_children
                          if c.type not in ("line_comment", "block_comment")), None)
        return _type_text(type_node) or None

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

    def argument_count(args_node) -> int | None:
        """How many arguments an `argument_list` holds; None when it's missing or doesn't parse."""
        if args_node is None or args_node.has_error:
            return None
        return sum(c.type not in ("line_comment", "block_comment") for c in args_node.named_children)

    def _type_text(node) -> str:
        """A type as written, on one line and without the comments inside it (it goes into method ids)."""
        if node is None:
            return ""
        text = txt(node)
        if "/*" in text or "//" in text:
            parts, at, stack = [], node.start_byte, [node]
            while stack:
                n = stack.pop()
                if n.type in ("line_comment", "block_comment"):
                    parts.append(source[at : n.start_byte])
                    at = n.end_byte
                stack.extend(reversed(n.children))
            text = b" ".join([*parts, source[at : node.end_byte]]).decode("utf-8", "replace")
        return " ".join(text.split())

    def declared_type(type_node, declarator=None, generics: frozenset = frozenset()) -> str | None:
        """A local's static type as written, for receiver typing. `var` takes the initializer's type
        when it is written there (`new T(...)`, `(T) x`); a type variable of the enclosing method/type
        (`T x`) names no concrete type. None = not knowable from the declaration."""
        if _type_text(type_node) == "var":
            value = field(declarator, "value")
            written = value is not None and value.type in ("object_creation_expression", "cast_expression")
            type_node = field(value, "type") if written else None
        text = _type_text(type_node)
        if not text or text == "var" or _type_var_name(text) in generics:
            return None
        if declarator is not None and any(c.type == "dimensions" for c in declarator.children):
            text += "[]"  # C-style array declarator `Foo x[]`
        return text

    def can_complete_normally(stmt) -> bool:
        """False only for a statement that surely transfers control (return/throw/break/continue/yield,
        or a block / if-else ending in one). Unsure -> True, which introduces no pattern variable after
        an `if` (the name then falls back to a field, as before)."""
        if stmt is None:
            return True
        t = stmt.type
        if t in ("return_statement", "throw_statement", "break_statement", "continue_statement", "yield_statement"):
            return False
        if t == "block":
            stmts = [c for c in stmt.named_children if c.type not in ("line_comment", "block_comment")]
            return can_complete_normally(stmts[-1]) if stmts else True
        if t == "if_statement" and field(stmt, "alternative") is not None:
            return can_complete_normally(field(stmt, "consequence")) or can_complete_normally(field(stmt, "alternative"))
        return True

    def contains_break(node) -> bool:
        """Whether a `break` in loop body `node` can exit that loop: an unlabeled one not inside a nested
        loop/switch, or any labeled one (it may target this loop or an outer statement). One inside a
        nested lambda or class body never does."""
        todo = [(node, False)] if node is not None else []  # (node, inside a nested loop/switch)
        while todo:
            n, nested = todo.pop()
            if n.type == "break_statement":
                if not nested or any(c.type == "identifier" for c in n.children):
                    return True
                continue
            if n.type in ("lambda_expression", "class_body"):
                continue
            inner = nested or (n is not node and n.type in _BREAKABLE)
            todo.extend((c, inner) for c in n.children)
        return False

    def collect_calls(body, params: list[RawParameter], generics: frozenset) -> list[RawCall]:
        """Every call site in `body`, in source order. Walks with a block-scope chain so an identifier
        receiver that names a local variable / parameter in scope is typed from ITS declaration
        (shadowing a field, an outer local, or a sibling block's same-named local). Each name is bound
        where Java's scope rules put it: a local from its own declarator on (not before a sibling
        declarator's initializer); a for-each variable in the loop body only (not in its iterable); a
        try resource in the resources and the try block (not in catch/finally); a pattern variable
        where it is definitely matched (the true branch, after an `if` whose other branch exits, the
        right side of `&&`); an anonymous/local class's fields across its whole body."""
        if body is None:
            return []

        def pattern_vars(pattern, generics: frozenset) -> dict[str, str | None]:
            """name -> declared type for every variable a pattern binds: `Foo f` (type_pattern) and each
            record-pattern component `Point(Foo f, int y)`, nested record patterns included."""
            found: dict[str, str | None] = {}
            todo = [pattern] if pattern is not None else []
            while todo:
                p = todo.pop()
                kids = p.named_children
                if p.type in ("type_pattern", "record_pattern_component") and len(kids) >= 2 \
                        and kids[-1].type == "identifier":
                    found[txt(kids[-1])] = declared_type(kids[0], None, generics)
                    continue
                todo.extend(kids)
            return found

        def bindings(cond, generics: frozenset) -> tuple[dict, dict]:
            """(pattern variables `cond` binds when TRUE, when FALSE) -- Java's flow scoping (JLS 6.3.1):
            `o instanceof Foo f` binds f when true; `!` swaps; `a && b` binds both sides' when-true,
            `a || b` both sides' when-false; anything else binds nothing."""
            if cond is None:
                return {}, {}
            t = cond.type
            if t == "parenthesized_expression":
                inner = cond.named_children
                return bindings(inner[0], generics) if inner else ({}, {})
            if t == "instanceof_expression":
                name_node = field(cond, "name")
                if name_node is not None:
                    return {txt(name_node): declared_type(field(cond, "right"), None, generics)}, {}
                return pattern_vars(field(cond, "pattern"), generics), {}
            if t == "unary_expression" and txt(field(cond, "operator")) == "!":
                when_true, when_false = bindings(field(cond, "operand"), generics)
                return when_false, when_true
            if t == "binary_expression":
                op = txt(field(cond, "operator"))
                if op == "&&":
                    return {**bindings(field(cond, "left"), generics)[0], **bindings(field(cond, "right"), generics)[0]}, {}
                if op == "||":
                    return {}, {**bindings(field(cond, "left"), generics)[1], **bindings(field(cond, "right"), generics)[1]}
            return {}, {}

        out: list[RawCall] = []
        seen: set = set()
        root = _Scope(None, generics=generics)
        for p in params:
            root.declare(p.name, None if p.is_varargs or _type_var_name(p.type) in generics else (p.type or None))
        # (node, scope) to walk, or (None, (scope, names)) = bind `names` into `scope` once reached --
        # pushed beneath a node's children, so it applies after the whole subtree (a pattern variable
        # an `if` introduces for the statements that follow it).
        stack: list = [(body, root)]

        def push_children(n, scope, by_field: dict | None = None) -> None:
            kids = n.children
            for i in range(len(kids) - 1, -1, -1):
                f = n.field_name_for_child(i) if by_field else None
                stack.append((kids[i], by_field.get(f, scope) if by_field else scope))

        def bound(parent: _Scope, names: dict) -> _Scope:
            s = _Scope(parent)
            for k, v in names.items():
                s.declare(k, v)
            return s

        while stack:
            n, scope = stack.pop()
            if n is None:  # a deferred binding
                target, names = scope
                for k, v in names.items():
                    target.declare(k, v)
                continue
            t = n.type
            if t in _SCOPE_KINDS or t in _TYPE_DECL_KINDS:
                # a local class's / generic method's own type variables are in scope in its subtree
                scope = _Scope(scope, generics=frozenset(type_parameters(n)) if t in _GENERIC_DECLS else frozenset())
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
                # So is the receiver's binding: `{ Cache s; s.put(); } s.put();` on one line is two calls.
                # And the argument count: `f(1); f(1, 2);` on one line calls two overloads.
                nargs = argument_count(field(n, "arguments"))
                chained = obj is not None and recv is None
                key = (nm, recv, False, line, local, rtype, nargs, chained)
                if nm and key not in seen:
                    seen.add(key)
                    out.append(RawCall(name=nm, receiver=recv, is_new=False, line=line, receiver_local=local,
                                       receiver_type=rtype, args=nargs, chained=chained))
            elif t == "object_creation_expression":
                name_node = first_type_name_node(field(n, "type"))  # the FINAL type identifier, not the
                nm = txt(name_node) if name_node is not None else None  # scoped type's start -- SCIP anchors
                line = (name_node.start_point[0] + 1) if name_node is not None else 0  # <init> here
                # a qualified `new Outer.Inner()` / `new p.Foo()` keeps the type as written, so resolution
                # can tell the nested / packaged type from a same-named other one
                written = _type_text(field(n, "type"))
                written = written if "." in written else None
                nargs = argument_count(field(n, "arguments"))
                key = (nm, written, True, line, nargs)
                if nm and key not in seen:
                    seen.add(key)
                    out.append(RawCall(name=nm, receiver=None, is_new=True, line=line, receiver_type=written, args=nargs))
            # -- declarations: bind into the CURRENT scope, visible to the later siblings / subtree --
            elif t == "class_body":  # an anonymous/local class: its fields are visible in all its methods
                for member in n.children:
                    if member.type == "field_declaration":
                        type_node = field(member, "type")
                        for d in member.children:
                            if d.type == "variable_declarator":
                                scope.declare(txt(field(d, "name")), declared_type(type_node, d, scope.generics))
            elif t == "variable_declarator" and n.parent is not None \
                    and n.parent.type in ("local_variable_declaration", "field_declaration"):
                # bound at its own declarator, before its initializer: `Store a = b.m(), b = ..;` reads the
                # OUTER `b` in a's initializer (the field), not the local declared after it.
                scope.declare(txt(field(n, "name")), declared_type(field(n.parent, "type"), n, scope.generics))
            elif t in ("formal_parameter", "resource"):
                name_node = field(n, "name")
                if name_node is not None:  # a Java 9 `try (existing)` resource has no name
                    scope.declare(txt(name_node), declared_type(field(n, "type"), n, scope.generics))
            elif t == "enhanced_for_statement":
                # the variable is in scope in the BODY only; the iterable sees the enclosing names.
                # A for-each's `value` is the ITERABLE, not an initializer: `for (var x : new L())` gives x
                # the ELEMENT type, which isn't written -> unknown.
                name_node, type_node = field(n, "name"), field(n, "type")
                names = {} if name_node is None else {
                    txt(name_node): None if _type_text(type_node) == "var" else declared_type(type_node, n, scope.generics)}
                push_children(n, scope, {"body": bound(scope, names)})
                continue
            elif t == "try_with_resources_statement":
                resources = _Scope(scope)  # resources + the try block; catch/finally see the enclosing scope
                push_children(n, scope, {"resources": resources, "body": resources})
                continue
            elif t == "if_statement":
                when_true, when_false = bindings(field(n, "condition"), scope.generics)
                then_s, else_s = field(n, "consequence"), field(n, "alternative")
                after: dict = {}
                if else_s is None:
                    after = when_false if not can_complete_normally(then_s) else {}
                else:
                    then_ok, else_ok = can_complete_normally(then_s), can_complete_normally(else_s)
                    after = when_true if then_ok and not else_ok else when_false if else_ok and not then_ok else {}
                if after:  # `if (!(o instanceof Foo f)) return; f.m();`
                    stack.append((None, (scope, after)))
                push_children(n, scope, {"consequence": bound(scope, when_true), "alternative": bound(scope, when_false)})
                continue
            elif t == "while_statement":
                when_true, when_false = bindings(field(n, "condition"), scope.generics)
                if when_false and not contains_break(field(n, "body")):
                    stack.append((None, (scope, when_false)))
                push_children(n, scope, {"body": bound(scope, when_true)})
                continue
            elif t == "for_statement":
                push_children(n, scope, {"body": bound(scope, bindings(field(n, "condition"), scope.generics)[0])})
                continue
            elif t == "ternary_expression":
                when_true, when_false = bindings(field(n, "condition"), scope.generics)
                push_children(n, scope, {"consequence": bound(scope, when_true), "alternative": bound(scope, when_false)})
                continue
            elif t == "binary_expression" and txt(field(n, "operator")) in ("&&", "||"):
                when_true, when_false = bindings(field(n, "left"), scope.generics)
                right = when_true if txt(field(n, "operator")) == "&&" else when_false
                push_children(n, scope, {"right": bound(scope, right)})
                continue
            elif t in ("switch_rule", "switch_block_statement_group"):
                # A case's pattern variables (`case Foo f`) are in scope in its guard and its own body
                # only: an arrow rule's scope, or -- for a colon-style group, whose ordinary locals belong
                # to the whole switch block -- a forwarding scope that holds just the pattern variables.
                names: dict = {}
                for label in n.children:
                    if label.type == "switch_label":
                        for c in label.children:
                            if c.type == "pattern":
                                names.update(pattern_vars(c, scope.generics))
                if names:
                    if t == "switch_block_statement_group":
                        scope = _Scope(scope, forward=True)
                    scope.names.update(names)
            elif t == "spread_parameter":
                declarator = next((c for c in n.children if c.type == "variable_declarator"), None)
                if declarator is not None:
                    scope.declare(txt(field(declarator, "name")), None)  # `T... xs` is an array
            elif t == "catch_formal_parameter":
                catch_type = next((c for c in n.children if c.type == "catch_type"), None)
                types = [c for c in catch_type.named_children] if catch_type is not None else []
                # a multi-catch `A | B e` has no single declared type -> unknown
                scope.declare(txt(field(n, "name")), declared_type(types[0], None, scope.generics) if len(types) == 1 else None)
            elif t == "lambda_expression":
                params_node = field(n, "parameters")
                if params_node is not None and params_node.type == "identifier":
                    scope.declare(txt(params_node), None)  # untyped `x -> ...`
                elif params_node is not None and params_node.type == "inferred_parameters":
                    for c in params_node.named_children:
                        scope.declare(txt(c), None)
                # typed `(Foo a) -> ...` binds via its formal_parameter children
            push_children(n, scope)
        return out

    def build_method(node, kind: str, generics: frozenset, params: list[RawParameter] | None = None) -> RawMethod:
        """`generics` = the enclosing types' type variables; `params` = the parameters, when the declaration
        doesn't write them (a record's compact constructor)."""
        keywords, annotations = modifiers_of(node)
        throws_node = next((c for c in node.children if c.type == "throws"), None)
        throws = [first_type_name(c) for c in throws_node.named_children] if throws_node is not None else []
        body = field(node, "body")
        params = parameters(field(node, "parameters")) if params is None else params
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
            calls=collect_calls(body, params, generics | set(type_parameters(node))),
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
        elif member.type == "compact_constructor_declaration":
            # `record P(int a) { P { ... } }` declares P(int a), so it's not the `P()` a record may also have
            rt.methods.append(build_method(member, "CONSTRUCTOR", generics, list(rt.record_components)))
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
            sup = field(node, "superclass")
            rt.superclass = first_type_name(sup)
            rt.superclass_ref = superclass_ref(sup)
            rt.interfaces = interface_names(field(node, "interfaces"))
            rt.interface_refs = interface_refs(field(node, "interfaces"))
        elif kind == "Interface":
            ext = next((c for c in node.children if c.type == "extends_interfaces"), None)
            rt.interfaces = interface_names(ext)
            rt.interface_refs = interface_refs(ext)
        elif kind in ("Enum", "Record"):
            rt.interfaces = interface_names(field(node, "interfaces"))
            rt.interface_refs = interface_refs(field(node, "interfaces"))

        if kind == "Record":
            rt.record_components = parameters(field(node, "parameters"))

        body = field(node, "body")
        if body is None:
            return rt
        generics = outer_generics | frozenset(rt.type_parameters)

        if body.type == "enum_body":
            rt.enum_members = enum_members(body)
            # a constant with a body (`START { int read() {...} }`) is an anonymous subclass of the
            # enum (javac's `Enum$1`): a nested Class named after the constant, extending the enum,
            # so its methods are nodes with their calls -- the per-state bodies of an enum state
            # machine are most of its code
            for c in body.children:
                cbody = field(c, "body") if c.type == "enum_constant" else None
                if cbody is not None:
                    # its own id (`START-body-0,1,2,3,4`): `-` and `,` are no Java identifier's, so no
                    # declared class can share it (ids are lower case: `class Start` would share `start`),
                    # and the upper-case letters' positions keep constants `A` and `a` apart
                    const = txt(field(c, "name"))
                    upper = ",".join(str(i) for i, ch in enumerate(const) if ch.isupper())
                    cls, cls_ls_le = RawType(kind="Class", name=const, package=package,
                                             id_name=f"{const}-body-{upper}",
                                             superclass=rt.name, source=txt(c)), lines(c)
                    cls.line_start, cls.line_end = cls_ls_le
                    for member in cbody.children:
                        dispatch_member(member, cls, generics)
                    rt.nested_types.append(cls)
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
