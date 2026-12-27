"""What a name in a call means where it is written: a parameter or local variable, a name the module imports
or `require`s, one the module declares, or none of these (a global). Calls resolve by name, so without this
`build()` imported from "esbuild" and a callback parameter `cb()` would match any project function so named.

A name's meaning (a "binding") is a pair:
- `(specifier, exported name)` for one that comes from a module: `import { a as b } from "m"` binds b to
  `("m", "a")`. The exported name is DEFAULT for a default import, NAMESPACE for `import * as ns` and
  `await import("m")`, and WHOLE for a CommonJS `const m = require("m")` (the exports object, which may itself
  be the function or class);
- `LOCAL` for any other value: a parameter, a variable, a function or class nested in another function.

A module-level function, or one directly in a namespace, is a graph node resolution finds by its id, so it
gets no binding here. Everything is per file: no other file is read.

A tree-sitter node keeps every child read through it alive, so nothing here holds on to one past its use: a
file's nodes, all at once, take far more memory than its source."""

from __future__ import annotations

LOCAL = ("", "")
DEFAULT, NAMESPACE, WHOLE = "default", "*", "="

_FUNCTIONS = {"function_declaration", "generator_function_declaration", "function_expression", "generator_function",
              "arrow_function", "method_definition", "class_static_block"}
_FUNCTION_VALUES = {"function_expression", "arrow_function"}
_NAMESPACES = {"internal_module", "module"}
_VARIABLES = {"lexical_declaration", "variable_declaration"}
# Declarations of one named value (`function_declaration` and classes are handled apart: they can be nodes; a
# namespace can be merged with either, and then shares its name)
_NAMED_VALUES = {"generator_function_declaration", "enum_declaration", "import_alias"}
# Expressions that wrap a value without changing it: `(x)`, `x as T`, `x satisfies T`, `x!`
_WRAPPERS = {"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"}
# Before the name of something a default export is made from, in `FileScopes.default_exports`
GIVEN = "()"
# What CommonJS code assigns its exports object, or its default for an ES module, to
_COMMONJS_EXPORTS = {"module.exports": WHOLE, "exports.default": DEFAULT, "module.exports.default": DEFAULT}
_CLASSES = {"class_declaration", "abstract_class_declaration"}
SCOPE_NODES = _FUNCTIONS | {"statement_block", "switch_body", "for_statement", "for_in_statement",
                            "catch_clause", "class"}
"""Node types that can open a scope (FileScopes.enter)."""


class FileScopes:
    """The bindings of one parsed file. A scope is a link `[node, enclosing scope, names]` (`enter`), its names
    read on the first lookup; None is the module."""

    def __init__(self, tree, text, on_declarator):
        """`on_declarator` is called with every `variable_declarator` node: the scan here is the parser's one
        walk of the whole tree."""
        self._text = text
        # function or namespace body node id (0: the module) -> the names of the `var`s hoisted to it
        self._vars: dict[int, dict] = {}
        script, commonjs = self._scan(tree, on_declarator)
        self.module_names = {**self._block(tree.root_node, holds_nodes=True), **self._vars.get(0, {})}
        self.is_script = script and not any(self._is_global(tree, *at) for at in commonjs.values())
        """Whether the file is a plain script: no import, export or `require`, so what it declares at the top
        level is global and any other file may call it without importing it."""

    def default_exports(self, root) -> dict[str, tuple[str, str]]:
        """What the module exports as its default (`DEFAULT`) and as a whole (`WHOLE`: `module.exports = start`),
        and each name under which it passes on another module's default (`export { default as Btn } from "./b"`).
        A value is `("", name)` for the module's own declaration, a binding for what another module exports, or
        LOCAL for anything else: a function without a name, `export default connect(state)(Card)`. What such a
        call is given has an entry of its own, GIVEN and its name here."""
        out: dict[str, tuple[str, str]] = {}
        constants: dict = {}
        if self.is_script:
            return out
        detached = False  # `exports` no longer is the object `module.exports` is: it was set to another one
        for child in root.children:
            if child.type == "export_statement":
                self._default_of(child, root, constants, out)
            elif child.type == "expression_statement":
                value, lefts = next(iter(child.named_children), None), []
                while value is not None and value.type == "assignment_expression":  # `exports = module.exports = f`
                    lefts.append(self._text(value.child_by_field_name("left")))
                    value = value.child_by_field_name("right")
                if "module.exports" in lefts or "exports" in lefts:
                    detached = "module.exports" not in lefts or "exports" not in lefts
                for left in lefts:
                    target = _COMMONJS_EXPORTS.get(left)
                    if target is not None and not (detached and left == "exports.default"):
                        self._add_default(target, value, root, constants, out)
        # a name with the separator `resolution.stored_defaults` puts between them couldn't be read back
        return {exported: value for exported, value in out.items() if "\x1f" not in exported + "".join(value)}

    def _default_of(self, node, root, constants: dict, out: dict) -> None:
        """Add what one `export` statement says to `default_exports`."""
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        if clause is not None:
            spec = _string(node.child_by_field_name("source"), self._text)
            for c in clause.named_children:
                name = c.child_by_field_name("name")
                if c.type == "export_specifier" and name is not None:
                    exported = self._text(c.child_by_field_name("alias") or name).strip("\"'")
                    if exported == DEFAULT and not spec:
                        self._add_default(DEFAULT, name, root, constants, out)
                        continue
                    value = (spec, self._text(name).strip("\"'")) if spec else self._exported(name, root, constants)
                    if DEFAULT in (exported, value[1]):
                        out[exported] = value
        elif any(c.type == "default" for c in node.children):
            declaration = node.child_by_field_name("declaration")
            if declaration is None:
                self._add_default(DEFAULT, node.child_by_field_name("value"), root, constants, out)
            elif declaration.type == "interface_declaration":  # it can stand next to the default value
                out.setdefault(DEFAULT, ("", self._text(declaration.child_by_field_name("name"))))
            else:
                self._add_default(DEFAULT, declaration.child_by_field_name("name"), root, constants, out)
        elif any(c.type == "=" for c in node.children):  # `export = start`
            self._add_default(WHOLE, next(reversed(node.named_children), None), root, constants, out)

    def _add_default(self, exported: str, node, root, constants: dict, out: dict) -> None:
        if exported == WHOLE:
            out.clear()  # `module.exports = ..` replaces the object the ones before it were set on
        out[exported] = self._exported(node, root, constants)
        if out[exported] == LOCAL:
            out.update(self._given(node, root, constants))

    def _exported(self, node, root, constants: dict) -> tuple[str, str]:
        """What an exported expression is (see `default_exports`), through the constants that only give something
        another name, `const Modal = Origin as ModalType`, and React's own wrappers (`_component`). `constants`
        is filled when first needed."""
        seen: set[str] = set()
        while True:
            node = self._component(_unwrapped(node))
            if node is None or node.type not in ("identifier", "type_identifier"):
                return _module_value(node, self._text) or LOCAL
            name = self._text(node)
            bound = self.module_names.get(name, ("", name))
            if bound != LOCAL or name in seen:
                return bound
            seen.add(name)
            node = self._constant(name, root, constants)

    def _given(self, node, root, constants: dict) -> dict[str, tuple[str, str]]:
        """What a call wraps: `Card` in `withRouter(connect(state)(Card))` and in styled(Card)`..`, not `state`."""
        out: dict[str, tuple[str, str]] = {}
        seen: set[str] = set()
        todo = [node]
        while todo:
            node = _unwrapped(todo.pop())
            if node is None:
                continue
            if node.type == "call_expression":
                arguments = node.child_by_field_name("arguments")
                template = arguments.type == "template_string"
                todo += [node.child_by_field_name("function")] if template else arguments.named_children
            elif node.type == "identifier" and (name := self._text(node)) not in seen:
                seen.add(name)
                bound = self.module_names.get(name, ("", name))
                if bound == LOCAL:
                    todo.append(self._constant(name, root, constants))
                else:
                    out[GIVEN + name] = bound
        return out

    def _component(self, node):
        """The component inside `memo(Card)` or `React.forwardRef(Card)`: React renders it for the wrapper."""
        while node is not None and node.type == "call_expression":
            react, _, wrapper = self._text(node.child_by_field_name("function")).rpartition(".")
            source, exported = self.module_names.get(react or wrapper, LOCAL)
            if source != "react" or (wrapper if react else exported) not in ("memo", "forwardRef"):
                return node
            arguments = node.child_by_field_name("arguments").named_children
            node = _unwrapped(next((a for a in arguments if a.type != "comment"), None))
        return node

    def _constant(self, name: str, root, constants: dict):
        """The value of the module's `const name = ..`, if it has one."""
        if not constants:
            constants.update(self._constants(root), **{"": None})  # never empty again: read once
        return constants.get(name)

    def _constants(self, root) -> dict:
        """The value of each `const name = ..` of the module."""
        out = {}
        for child in root.children:
            if child.type == "export_statement":
                child = child.child_by_field_name("declaration")
            if child is not None and child.type == "lexical_declaration" and child.children[0].type == "const":
                for d in child.named_children:
                    if d.type == "variable_declarator":
                        out[self._text(d.child_by_field_name("name"))] = d.child_by_field_name("value")
        return out

    def _scan(self, tree, on_declarator) -> tuple[bool, dict]:
        """Bind every `var` in the function it is hoisted to. Returns whether the file has no import or export,
        and where each scope first uses `require(..)` or a member of `module` or `exports`: {(scope, name): byte
        range}. No nodes: one keeps every node below it in memory."""
        commonjs: dict = {}
        script = not any(c.type in ("import_statement", "export_statement") for c in tree.root_node.children)
        owner = 0
        body = tree.root_node.id  # where a `var` can hold a graph node: directly in the module or a namespace
        stack: list = [tree.root_node]  # nodes, and (owner, body) where a function's subtree ends
        while stack:
            node = stack.pop()
            if type(node) is tuple:
                owner, body = node
                continue
            kind = node.type
            if kind == "variable_declarator":
                on_declarator(node)
            elif kind == "variable_declaration" and node.parent.type != "ambient_declaration":
                outer = node.parent if node.parent.type != "export_statement" else node.parent.parent
                self._variables(node, self._vars.setdefault(owner, {}), holds_nodes=outer.id == body)
            elif kind == "for_in_statement":
                keyword = node.child_by_field_name("kind")
                if keyword is not None and keyword.type == "var":
                    self._pattern(node.child_by_field_name("left"), None, self._vars.setdefault(owner, {}))
            elif kind in _FUNCTIONS:
                stack.append((owner, body))
                owner, body = node.id, None
            elif kind == "statement_block" and node.parent.type in _NAMESPACES:
                stack.append((owner, body))
                owner = body = node.id
            elif script and kind == "member_expression":
                obj = node.child_by_field_name("object")
                if (name := self._text(obj)) in ("exports", "module"):
                    commonjs.setdefault((_scope_node(obj), name), (obj.start_byte, obj.end_byte, name))
            elif script and _required(node, self._text) is not None:
                callee = node.child_by_field_name("function")
                if callee.type == "import":
                    script = False
                else:
                    commonjs.setdefault((_scope_node(callee), "require"),
                                        (callee.start_byte, callee.end_byte, "require"))
            stack.extend(reversed(node.named_children))  # in source order: the last `var` of a name counts
        return script, commonjs

    def _is_global(self, tree, start: int, end: int, name: str) -> bool:
        """Whether nothing in the file declares the `name` at these bytes: CommonJS's own `module`, not a
        parameter or a variable (`var module = angular.module("app")`)."""
        node = tree.root_node.descendant_for_byte_range(start, end)
        return name not in self.module_names and self.lookup(self.scope_at(node), name) is None

    def scope_at(self, node) -> list | None:
        """The scope `node` is in."""
        outer, parent = [], node.parent
        while parent is not None:
            if parent.type in SCOPE_NODES:
                outer.append(parent)
            parent = parent.parent
        scope = None
        for n in reversed(outer):
            scope = self.enter(n, scope)
        return scope

    @staticmethod
    def enter(node, scope) -> list:
        """The scope of the children of `node` (one of SCOPE_NODES), given the one `node` is in."""
        return [node, scope, None]

    def lookup(self, scope, name: str) -> tuple[str, str] | None:
        """The binding of `name` in `scope`, or None when nothing below the module level declares it."""
        while scope is not None:
            names = scope[2]
            if names is None:
                names = scope[2] = self._names(scope[0])
            if name in names:
                return names[name]
            scope = scope[1]
        return None

    def is_inner(self, scope, outer, name: str) -> bool:
        """Whether `name` is declared between `scope` and the enclosing `outer`, so hides what it is there."""
        while scope is not outer:
            if name in scope[2]:  # read by the `lookup` that found it
                return True
            scope = scope[1]
        return False

    def _names(self, node) -> dict:
        """The names the scope `node` opens declares."""
        kind = node.type
        names: dict = {}
        if kind in _FUNCTIONS:
            own = node.child_by_field_name("name") if kind in ("function_expression", "generator_function") else None
            # `const run = function run() {..}`: the variable's name, so what that name is outside (a graph node?)
            if own is not None and not (node.parent.type == "variable_declarator" and self._text(own) == self._text(
                    node.parent.child_by_field_name("name"))):
                self._pattern(own, None, names)
            self._pattern(node.child_by_field_name("parameter"), None, names)  # `x => ...`
            params = node.child_by_field_name("parameters")
            for p in params.named_children if params is not None else ():
                self._pattern(p.child_by_field_name("pattern"), None, names)
            names.update(self._vars.get(node.id, ()))
        elif kind == "statement_block":
            names = self._block(node, holds_nodes=node.parent is not None and node.parent.type in _NAMESPACES)
            names.update(self._vars.get(node.id, ()))
        elif kind == "switch_body":  # its cases share one scope
            for case in node.named_children:
                names.update(self._block(case))
        elif kind == "for_statement":
            init = node.child_by_field_name("initializer")
            if init is not None and init.type in _VARIABLES:
                self._variables(init, names)
        elif kind == "for_in_statement":
            self._pattern(node.child_by_field_name("left"), None, names)
        elif kind == "class":  # a class expression: its own name, inside it
            self._pattern(node.child_by_field_name("name"), None, names)
        elif kind == "catch_clause":
            self._pattern(node.child_by_field_name("parameter"), None, names)
        return names

    def _block(self, node, holds_nodes: bool = False) -> dict:
        """The names a block declares directly. `holds_nodes`: its functions and classes are graph nodes."""
        names: dict = {}
        for child in node.children:
            if child.type == "export_statement":
                child = child.child_by_field_name("declaration")
                if child is None:
                    continue
            if child.type == "expression_statement" and child.named_child_count == 1 \
                    and child.named_children[0].type in _NAMESPACES:
                child = child.named_children[0]
            kind = child.type
            if kind == "lexical_declaration":
                self._variables(child, names, holds_nodes)
            elif kind == "import_statement":
                self._import(child, names)
            elif kind in _NAMED_VALUES or (not holds_nodes and (kind in _CLASSES or kind == "function_declaration")):
                name = child.child_by_field_name("name") or next(iter(child.named_children), None)
                if name is not None:
                    names[self._text(name)] = LOCAL
            elif kind in _NAMESPACES and node.parent is None:  # the module's own: it hides a global class
                names[self._text(child.child_by_field_name("name"))] = LOCAL
        return names

    def _variables(self, decl, names: dict, holds_nodes: bool = False) -> None:
        for d in decl.named_children:
            if d.type != "variable_declarator":
                continue
            value = d.child_by_field_name("value")
            if value is None and self._text(d.child_by_field_name("name")) in names:
                continue  # a second `var x;` leaves x as it is
            if holds_nodes and value is not None and value.type in _FUNCTION_VALUES:
                names.pop(self._text(d.child_by_field_name("name")), None)  # the function, not an earlier `var`
                continue
            self._pattern(d.child_by_field_name("name"), _module_value(value, self._text), names)

    def _pattern(self, node, source: tuple[str, str] | None, names: dict) -> None:
        """Bind each name a declaration pattern introduces. `source` is the module value it takes apart. A
        stack, not recursion: a pattern can nest deeper than Python allows calls to."""
        stack = [(node, source)]
        while stack:
            node, source = stack.pop()
            if node is None:
                continue
            kind = node.type
            whole = source if source is not None and source[1] in (WHOLE, NAMESPACE) else None
            if kind == "shorthand_property_identifier_pattern" and whole is not None:
                names[self._text(node)] = (whole[0], self._text(node))
            elif kind in ("identifier", "type_identifier", "shorthand_property_identifier_pattern"):
                names[self._text(node)] = source or LOCAL
            elif kind == "object_pattern":
                for c in reversed(node.named_children):  # popped in source order: the last of a name counts
                    target = c.child_by_field_name("left") if c.type == "object_assignment_pattern" else c
                    if target is not None and target.type == "pair_pattern":
                        key = self._text(target.child_by_field_name("key")).strip("\"'")
                        stack.append((target.child_by_field_name("value"), whole and (whole[0], key)))
                    else:
                        stack.append((target, whole))
            elif kind == "assignment_pattern":
                stack.append((node.child_by_field_name("left"), source))
            elif kind in ("array_pattern", "rest_pattern"):
                stack += [(c, None) for c in node.named_children]

    def _import(self, node, names: dict) -> None:
        clause = next((c for c in node.children if c.type in ("import_clause", "import_require_clause")), None)
        if clause is None:
            return
        spec = _string(node.child_by_field_name("source") or clause.child_by_field_name("source"), self._text)
        if not spec:
            return
        for c in clause.named_children:
            if c.type == "identifier":
                names[self._text(c)] = (spec, WHOLE if clause.type == "import_require_clause" else DEFAULT)
            elif c.type == "namespace_import" and c.named_children:
                names[self._text(c.named_children[0])] = (spec, NAMESPACE)
            elif c.type == "named_imports":
                for s in c.named_children:
                    if s.type == "import_specifier":
                        exported = self._text(s.child_by_field_name("name")).strip("\"'")
                        names[self._text(s.child_by_field_name("alias") or s.child_by_field_name("name"))] = (
                            spec, exported)


def _scope_node(node) -> int:
    """The id of the node that opens the scope `node` is in; 0 in the module's own."""
    node = node.parent
    while node is not None and node.type not in SCOPE_NODES:
        node = node.parent
    return node.id if node is not None else 0


def _string(node, text) -> str:
    if node is None or node.type != "string":
        return ""
    return "".join(text(c) for c in node.children if c.type == "string_fragment")


def _required(node, text) -> str | None:
    """The specifier of a `require("m")` or `import("m")` call, else None."""
    if node.type != "call_expression":
        return None
    callee = node.child_by_field_name("function")
    if callee is None or not (callee.type == "import" or (callee.type == "identifier" and text(callee) == "require")):
        return None
    args = node.child_by_field_name("arguments")
    return _string(args.named_children[0], text) or None if args is not None and args.named_children else None


def _module_value(node, text) -> tuple[str, str] | None:
    """The module value an initializer reads: `require("m")`, `await import("m")`, `require("m").part`."""
    node = _unwrapped(node)
    if node is None or node.type != "member_expression":
        return _module(node, text)
    module = _module(_unwrapped(node.child_by_field_name("object")), text)
    return (module[0], text(node.child_by_field_name("property"))) if module else None


def _module(node, text) -> tuple[str, str] | None:
    """`require("m")` or `await import("m")`; an `import("m")` not awaited is a promise."""
    awaited = node is not None and node.type == "await_expression"
    if awaited:
        node = _unwrapped(next(iter(node.named_children), None))
    spec = _required(node, text) if node is not None else None
    if not spec:
        return None
    if node.child_by_field_name("function").type == "import":
        return (spec, NAMESPACE) if awaited else None
    return spec, WHOLE


def _unwrapped(node):
    while node is not None and node.type in _WRAPPERS:
        node = next((c for c in node.named_children if c.type != "comment"), None)
    return node
