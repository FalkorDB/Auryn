"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared state
-- safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned, no
tree-sitter node crosses the boundary). parse_source(source, path_label) holds the logic and
takes raw bytes, so a git blob can be parsed without touching disk.

Every node type / field name below was confirmed empirically against tree-sitter-rust 0.24.2
(see this package's grammar probe), not assumed:

- items (children of `source_file`, or of a `mod_item`'s `declaration_list` body):
  `mod_item` (`name` ident, optional `body` declaration_list -- absent for external `mod foo;`),
  `struct_item` (`name` type_identifier, optional `type_parameters`, `body` =
  `field_declaration_list` named / `ordered_field_declaration_list` tuple / absent unit),
  `enum_item` (`body` = `enum_variant_list` of `enum_variant`s, each `name` + optional `body`),
  `trait_item` (`name`, optional `bounds` = `trait_bounds`, `body` = `declaration_list`),
  `impl_item` (`type` field = implementing type, optional `trait` field, optional
  `type_parameters`, `body` = `declaration_list`),
  `function_item` (`name`, `parameters`, optional `return_type`, `body` block) and
  `function_signature_item` (trait required method, no body),
  `const_item`/`static_item` (`name`, `type`, `value`), `use_declaration` (`argument`).
- `visibility_modifier` is a named child (no field name) -> `pub`/`pub(crate)`/...;
  `function_modifiers` holds async/unsafe/const; `#[...]` are sibling `attribute_item` nodes.
- `parameters` -> `self_parameter` (a receiver: `self` / `&self` / `&mut self`, no field names)
  and `parameter` (`pattern` field = binding, `type` field). type nodes seen: `type_identifier`,
  `primitive_type`, `generic_type` (`type`+`type_arguments`), `scoped_type_identifier`
  (`path`+`name`), `reference_type` (`&`,`mutable_specifier`?,`type`).
- calls: `call_expression` (`function`+`arguments`); the `function` is an `identifier` (bare
  `foo()` -> "free"), a `field_expression` (`value`+`field` -> `x.m()`/`self.m()` -> "method"),
  or a `scoped_identifier` (`path`+`name` -> `Type::assoc()` / `mod::func()` -> "path").
  `struct_expression` (a `Point { .. }` literal) and `macro_invocation` are NOT calls.
- a macro call's arguments are a `token_tree` of bare tokens, so a function written there
  (`cypher_fn!(funcs, "labels", fn labels(rt, args) { .. })`) has no `function_item`. One inside a
  function's body is parsed again on its own (`macro_functions`) and kept on the enclosing
  RawFunction. Not read: a macro call outside any function, and an `impl`/`trait`/`mod` in one.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from tree_sitter import Range

from auryn.core.docstrings import clean_comment

# A call-like site `ident(` -- an identifier immediately followed by `(`. Applied to a macro
# invocation's text to count the calls inside it the name pass can't see (the macro name itself is
# `name!(`, so the `!` keeps it from matching). A variant constructor (`Some(`) counts too -- a
# conservative over-count is the safe direction for an "answer may be incomplete" signal (#792).
# A call-like site: an identifier (optionally with a single-level turbofish, `helper::<u32>(`) followed
# by `(`. The macro name `name!(` carries a `!` and so never matches (it isn't a call).
_MACRO_CALL_RE = re.compile(r"[A-Za-z_]\w*(?:::<[^<>()]*>)?\s*\(")
# String/char literals and comments inside a macro's token tree -- blanked before counting call-like
# sites, so a `(` inside a format string (`println!("helper()")`) isn't mistaken for a call, while real
# calls AFTER a literal stay visible. Order matters: a raw/byte-raw string (`r"..."`, `r#"..."#`,
# `br##"..."##`) is matched FIRST with hash-balanced delimiters (its body may contain bare `"`), so it
# isn't mis-terminated by a normal-string match. The raw `r`/`br` must start a token (`(?<!\w)`), so the
# `r` in `for"x"` isn't mistaken for a raw string. A char literal needs a closing `'`, so a lifetime
# (`'a`, no close) is left intact.
_MACRO_NOISE_RE = re.compile(
    r'(?<!\w)b?r(#*)"(?:(?!"\1).)*"\1'   # raw / byte-raw string with matching # delimiters
    r'|b?"(?:\\.|[^"\\])*"'              # normal / byte string (with escapes)
    r"|'(?:\\.|[^'\\])'"                 # char literal (a lifetime `'a` has no closing ' -> not matched)
    r'|//[^\n]*'                         # line comment
    r'|/\*.*?\*/',                       # block comment
    re.S,
)
# Whether a macro call may hold a function at all: most don't, and their tokens are then never walked.
_MACRO_FN_RE = re.compile(rb"\bfn[\s/]")  # (`fn/* a comment */ name`)
# Macros whose argument is code to generate or text, not code of the function they are called in.
_TEMPLATE_MACROS = frozenset({"quote", "quote_spanned", "parse_quote", "parse_quote_spanned", "stringify"})
_FN_QUALIFIERS = frozenset({"pub", "crate", "async", "const", "unsafe", "extern", "default"})
from auryn.ingestors.rust.grammar import new_parser
from auryn.ingestors.rust.raw_model import (
    RawCall,
    RawConst,
    RawField,
    RawFile,
    RawFunction,
    RawImpl,
    RawModule,
    RawParameter,
    RawType,
    RawVariant,
    SourceRange,
)

_TYPE_ITEMS = {"struct_item": "Struct", "enum_item": "Enum", "trait_item": "Interface"}

_MAX_CFG_DEPTH = 64  # how deep a cfg predicate is read; generated source can nest one without bound
# The last path segment of the attributes that make a function a test: std's `#[test]`, a runtime's
# (`#[tokio::test]`), and the common parameterized or fixture ones.
_TEST_ATTRIBUTES = frozenset({"test", "rstest", "test_case", "quickcheck", "wasm_bindgen_test"})


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    tree = new_parser().parse(source)

    def txt(node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""

    def lines(node) -> tuple[int, int]:
        return node.start_point[0] + 1, node.end_point[0] + 1

    def fieldn(node, name):
        return node.child_by_field_name(name) if node is not None else None

    def type_text(node) -> str:
        return " ".join(txt(node).split()) if node is not None else ""

    def visibility(node) -> str:
        vm = next((c for c in node.children if c.type == "visibility_modifier"), None)
        if vm is None:
            return "private"
        written = txt(vm)
        stack = list(vm.children)
        while stack:  # a comment anywhere inside it is only whitespace: `pub(in crate::/* why */ tree)`
            c = stack.pop()
            if c.type.endswith("_comment"):
                written = written.replace(txt(c), " ")
            else:
                stack.extend(c.children)
        return " ".join(written.split())

    def modifiers(node) -> list[str]:
        fm = next((c for c in node.children if c.type == "function_modifiers"), None)
        return txt(fm).split() if fm is not None else []

    def doc_of(node) -> str:
        """The shared `doc`: the leading comment above a declaration, cleaned via
        `core.docstrings.clean_comment` (see docs/graph-model.md).

        This walks a declaration's preceding *named* comment siblings itself rather than calling
        `core.docstrings.leading_comment`, because tree-sitter-rust's comment nodes have two
        traits that helper (calibrated for tree-sitter-go's newline-*excluding* nodes) mishandles:

        * `#[...]` attributes are `attribute_item` *siblings* that sit between a doc comment and
          the item it decorates -- so we first step back over the attribute stack to its top.
        * a `///`/`//!` doc comment's `line_comment` node *includes its trailing newline* in its
          byte span and end point (a plain `//` node does not). Left as-is that both doubles the
          blank line `"\n".join` inserts between stacked `///` lines and shifts the blank-line-gap
          test off by one. We `rstrip("\n")` each span before joining and measure the gap against
          the comment's last *content* row, so a Rust doc reads identically to every other
          ingestor's (cross-ingestor `doc` contract) and a blank line still detaches the comment."""
        anchor = node
        while True:
            prev = anchor.prev_named_sibling
            if prev is None or prev.type != "attribute_item":
                break
            anchor = prev
        comments = []
        cur = anchor
        while True:
            prev = cur.prev_named_sibling
            if prev is None or "comment" not in prev.type:
                break
            span = source[prev.start_byte : prev.end_byte]
            last_row = prev.end_point[0] - (1 if span.endswith(b"\n") else 0)
            if cur.start_point[0] - last_row > 1:  # blank line between -> not a doc comment
                break
            comments.append(prev)
            cur = prev
        if not comments:
            return ""
        comments.reverse()
        raw = "\n".join(
            source[c.start_byte : c.end_byte].decode("utf-8", "replace").rstrip("\n")
            for c in comments
        )
        return clean_comment(raw)

    def simple_type_name(node) -> str | None:
        """The bare simple name a type node denotes: `Base` for `Base`, `Base<T>` (generic_type),
        `pkg::Base` (scoped_type_identifier), `&mut Base` (reference_type). None if it names none."""
        if node is None:
            return None
        t = node.type
        if t in ("type_identifier", "primitive_type"):
            return txt(node)
        if t in ("generic_type", "reference_type"):
            return simple_type_name(fieldn(node, "type"))
        if t == "scoped_type_identifier":
            name = fieldn(node, "name")
            return txt(name) if name is not None else None
        stack = list(node.children)
        while stack:
            n = stack.pop(0)
            if n.type == "type_identifier":
                return txt(n)
            stack.extend(n.children)
        return None

    def scoped_type_path(node) -> str | None:
        """The full `::`-joined path a type node WRITES when qualified, generics stripped --
        `orx_tree::DynNode` for `orx_tree::DynNode<'_, IR, T>` -- or None for an unqualified
        one (`DynNode`, `&T`, tuples, ...). Feeds RawImpl.type_path (#861) and the written trait paths (#860)."""
        if node is None:
            return None
        t = node.type
        if t in ("generic_type", "reference_type"):
            return scoped_type_path(fieldn(node, "type"))
        if t == "scoped_type_identifier":
            name = fieldn(node, "name")
            if name is None:
                return None
            path = fieldn(node, "path")
            return f"{txt(path)}::{txt(name)}" if path is not None else txt(name)
        return None

    def type_parameters(node) -> list[str]:
        tp = fieldn(node, "type_parameters")
        if tp is None:
            return []
        out = []
        for c in tp.named_children:
            if c.type == "type_parameter":
                ident = fieldn(c, "name") or next(
                    (g for g in c.children if g.type == "type_identifier"), None
                )
                if ident is not None:
                    out.append(txt(ident))
        return out

    def specialized_arguments(node, declaration) -> str:
        """Canonical written reference qualifiers and specialized generic arguments."""
        reference = []
        while node is not None and node.type == "reference_type":
            target = fieldn(node, "type")
            reference.extend(txt(child) for child in node.children if child != target and "comment" not in child.type)
            node = target
        args = fieldn(node, "type_arguments")
        arguments = [arg for arg in args.named_children if "comment" not in arg.type] if args is not None else []
        if not arguments:
            return " ".join(reference)
        params = fieldn(declaration, "type_parameters")
        bound = [txt(fieldn(p, "name")) for p in params.named_children if fieldn(p, "name")] if params else []
        names = [txt(arg) for arg in arguments]
        named_args = [name for name in names if name != "'_"]
        forwards_in_order = declaration.type != "type_item" or names == bound
        if not reference and forwards_in_order and len(set(named_args)) == len(named_args) and all(
            name in bound for name in named_args
        ):
            return ""  # `impl<'a, T, const N: usize> Item<'a, T, N>` is unspecialized

        def tokens(part):
            if "comment" in part.type:
                return
            if not part.children or part.type.endswith("_literal"):
                yield txt(part)
            else:
                for child in part.children:
                    yield from tokens(child)

        encoded = ", ".join(" ".join(tokens(arg)) for arg in arguments)
        return " ".join([*reference, f"<{encoded}>"])

    def parameters(params_node, untyped: bool = False) -> tuple[list[RawParameter], str | None]:
        """(non-self parameters, self_kind) where self_kind is value/ref/mut_ref or None. `untyped`: a
        macro may take bare names (`fn labels(runtime, args)`), which the grammar reads as types."""
        if params_node is None:
            return [], None
        out: list[RawParameter] = []
        self_kind: str | None = None
        pos = 0
        for c in params_node.named_children:
            if c.type == "self_parameter":
                has_ref = any(g.type == "&" for g in c.children)
                has_mut = any(g.type == "mutable_specifier" for g in c.children)
                self_kind = "mut_ref" if (has_ref and has_mut) else "ref" if has_ref else "value"
            elif c.type == "parameter":
                name = txt(fieldn(c, "pattern"))
                if name.startswith("mut "):
                    name = name[4:]
                if name == "self":
                    # An explicitly TYPED receiver (`self: Self`, `self: &Self`, `self: Rc<Self>`)
                    # is a `parameter` in the grammar, not a `self_parameter` -- it is still the
                    # receiver, so it must set self_kind and stay OUT of the parameter list (else
                    # the method's arity is off by one and ids embed a bogus param, #884 review).
                    ty = type_text(fieldn(c, "type")) or ""
                    if ty.startswith("&"):
                        # a lifetime may sit between `&` and `mut`: `self: &'a mut Self`
                        base = re.sub(r"^'\w+\s+", "", ty[1:].strip())
                        self_kind = "mut_ref" if base.startswith("mut") else "ref"
                    else:
                        self_kind = "value"
                    continue
                out.append(RawParameter(name=name, type=type_text(fieldn(c, "type")), position=pos))
                pos += 1
            elif untyped and c.type == "type_identifier":
                out.append(RawParameter(name=txt(c), type="", position=pos))
                pos += 1
            elif c.type == "variadic_parameter":  # `...` in extern fns
                out.append(RawParameter(name="...", type="", position=pos))
                pos += 1
        return out, self_kind

    def pattern_bindings(node):
        """Identifiers bound by a pattern, excluding field labels and constructor paths."""
        if node is None:
            return
        if node.type in ("identifier", "shorthand_field_identifier"):
            yield txt(node).removeprefix("r#")
        elif node.type == "parameter":
            yield from pattern_bindings(fieldn(node, "pattern"))
        elif node.type == "field_pattern":
            yield from pattern_bindings(fieldn(node, "pattern") or fieldn(node, "name"))
        elif node.type in ("tuple_pattern", "tuple_struct_pattern", "struct_pattern",
                           "slice_pattern", "reference_pattern", "ref_pattern",
                           "mut_pattern", "captured_pattern", "or_pattern"):
            constructor = fieldn(node, "type")
            for child in node.named_children:
                if child != constructor:
                    yield from pattern_bindings(child)

    def parameter_bindings(params) -> frozenset[str]:
        if params is None:
            return frozenset()
        return frozenset(name for param in params.named_children for name in pattern_bindings(param))

    def _callee_line(fn) -> int:
        """The 1-based line of a call's callee identifier -- the last token of the callee expression
        (`b` in `a\n    .b()`, `y` in `X::y()`), the line SCIP anchors the reference to. A turbofish
        (`f::<T>()`) is unwrapped to `f` first."""
        while fn.type == "generic_function" and fieldn(fn, "function") is not None:
            fn = fieldn(fn, "function")
        return fn.end_point[0] + 1

    def _extract_callee(fn) -> RawCall | None:
        if fn is None:
            return None
        t = fn.type
        if t == "identifier":
            return RawCall(name=txt(fn), kind="free")
        if t == "field_expression":
            method = fieldn(fn, "field")
            if method is None:
                return None
            val = fieldn(fn, "value")
            recv = None
            receiver_is_self_field = False
            if val is not None and val.type == "self":
                recv = "self"
            elif val is not None and val.type == "identifier":
                recv = txt(val)
            elif val is not None and val.type == "field_expression":
                inner = fieldn(val, "field")  # `self.store.m()` -> receiver key "store"
                recv = txt(inner) if inner is not None else None
                base = fieldn(val, "value")
                receiver_is_self_field = base is not None and base.type == "self"
            return RawCall(name=txt(method), kind="method", receiver=recv,
                           receiver_is_self_field=receiver_is_self_field)
        if t == "scoped_identifier":
            name_node = fieldn(fn, "name")
            if name_node is None:
                return None
            path = fieldn(fn, "path")
            if path is not None and path.type == "generic_type":
                # A turbofish owner (`Vec::<u8>::new()`, `a::B::<T>::f()`): the type's path without its
                # type arguments. Left as is it had no qualifier, which resolution reads as `Self::`, so
                # the call bound to the CALLER's own same-named method (`Pool::new` for `Vec::<u8>::new`).
                path = fieldn(path, "type")
            qualifier = None
            full_path = txt(path) if path is not None else None  # "std::mem" for std::mem::swap
            if path is not None:
                if path.type in ("identifier", "type_identifier", "crate", "self", "super", "metavariable"):
                    qualifier = txt(path)
                elif path.type in ("scoped_identifier", "scoped_type_identifier"):
                    qualifier = txt(fieldn(path, "name"))
            return RawCall(name=txt(name_node), kind="path", qualifier=qualifier, path=full_path)
        if t == "generic_function":  # `foo::<T>()` / `Type::method::<T>()`
            return _extract_callee(fieldn(fn, "function"))
        return None

    def _arg_count(args_node) -> int | None:
        """Arguments at a call site: the `arguments` node's named children minus comments and
        argument attributes -- both are named SIBLINGS of the argument expressions, so
        `f(a /* x */, b)` and `f(#[cfg(x)] a)` would otherwise over-count."""
        if args_node is None:
            return None
        return sum(1 for a in args_node.named_children
                   if not a.type.endswith("_comment") and a.type != "attribute_item")

    def cfg_attribute(node):
        return any(attr.type == "attribute" and any(
            part.type == "identifier" and txt(part) in ("cfg", "cfg_attr")
            for part in attr.named_children
        ) for attr in node.named_children)

    def requires_test(tokens, holds: bool = True, depth: int = 0) -> bool:
        """Whether a cfg predicate, given as its tokens, can only hold (`holds=False`: only fail) in a
        test build: `test`, an `all(..)` with such a part, or an `any(..)` of nothing else.
        `any(test, feature = "x")` and `not(test)` also build outside tests."""
        if len(tokens) == 1:
            return holds and tokens[0].type == "identifier" and txt(tokens[0]) == "test"
        if len(tokens) != 2 or tokens[1].type != "token_tree" or depth == _MAX_CFG_DEPTH:
            return False  # `feature = "test"`, nothing, or nested past any real code
        operator, parts = txt(tokens[0]), cfg_parts(tokens[1])
        if operator == "not":
            return len(parts) == 1 and requires_test(parts[0], not holds, depth + 1)
        if operator not in ("all", "any") or not parts:
            return False
        # `all` holds, and `any` fails, only when every part does: one that needs a test build is enough
        enough = any if (operator == "all") == holds else all
        return enough(requires_test(part, holds, depth + 1) for part in parts)

    def cfg_parts(token_tree) -> list[list]:
        """The comma-separated predicates inside a cfg's `(...)`, each as its list of tokens."""
        parts: list[list] = [[]]
        for token in token_tree.children[1:-1]:  # without the parentheses
            if token.type == ",":
                parts.append([])
            elif not token.type.endswith("_comment"):
                parts[-1].append(token)
        return [part for part in parts if part]

    def test_cfg(attribute_node) -> bool:
        """Whether an attribute is a `cfg(..)` that only holds in a test build."""
        path = attribute_node.named_children[0] if attribute_node.named_children else None
        arguments = fieldn(attribute_node, "arguments")
        if path is None or txt(path) != "cfg" or arguments is None:
            return False
        parts = cfg_parts(arguments)
        return len(parts) == 1 and requires_test(parts[0])

    def attributes_of(item) -> list:
        """The `attribute` nodes of the `#[..]` stack above `item` (comments may sit between them)."""
        found = []
        prev = item.prev_named_sibling
        while prev is not None and (prev.type == "attribute_item" or prev.type.endswith("_comment")):
            found.extend(attr for attr in prev.named_children if attr.type == "attribute")
            prev = prev.prev_named_sibling
        return found

    def only_for_tests(item, inherited: bool) -> bool:
        """Whether `item` is compiled only for tests: by what encloses it, or by its own `#[cfg(test)]`,
        written above it or as `#![cfg(test)]` in its body (a module, an impl, a trait, a function)."""
        body = fieldn(item, "body")
        return (inherited or any(test_cfg(attr) for attr in attributes_of(item))
                or (body is not None and inner_test_cfg(body)))

    def inner_test_cfg(container) -> bool:
        """`#![cfg(test)]` directly inside a file or an item's body: it covers everything in there."""
        return any(test_cfg(attr) for child in container.named_children if child.type == "inner_attribute_item"
                   for attr in child.named_children if attr.type == "attribute")

    def test_role(node, in_test: bool) -> str | None:
        """RawFunction.test_role. A test attribute is known by its last path segment, so every runtime's
        `#[<runtime>::test]` counts."""
        for attr in attributes_of(node):
            path = attr.named_children[0] if attr.named_children else None
            if path is not None and txt(path).rsplit("::", 1)[-1].strip() in _TEST_ATTRIBUTES:
                return "test"
        return "support" if only_for_tests(node, in_test) else None

    def path_attribute(node) -> str | None:
        """The file a `#[path = "x.rs"]` attribute on `node` names (`x.rs`), else None."""
        prev = node.prev_named_sibling
        while prev is not None and (prev.type == "attribute_item" or prev.type.endswith("_comment")):
            for attr in prev.named_children:
                if attr.type != "attribute" or not any(
                        part.type == "identifier" and txt(part) == "path" for part in attr.named_children):
                    continue
                value = fieldn(attr, "value")
                if value is not None and value.type in ("string_literal", "raw_string_literal"):
                    content = next((c for c in value.named_children if c.type == "string_content"), None)
                    return txt(content) if content is not None else ""  # `#[path = ""]` on an inline module
            prev = prev.prev_named_sibling
        return None

    def conditionally_present(node):
        prev = node.prev_named_sibling
        while prev is not None:
            if prev.type == "attribute_item":
                if cfg_attribute(prev):
                    return True
            elif not prev.type.endswith("_comment"):
                break
            prev = prev.prev_named_sibling
        return False

    def crate_functions(scope, prefix="crate::"):
        if scope is None or any(child.type == "inner_attribute_item" and cfg_attribute(child)
                                for child in scope.named_children):
            return
        for item in scope.named_children:
            if (item.type in ("function_item", "mod_item") and not item.has_error
                    and not conditionally_present(item)):
                path = prefix + txt(fieldn(item, "name"))
                if item.type == "function_item":
                    yield path
                else:
                    yield from crate_functions(fieldn(item, "body"), path + "::")

    path_parts = Path(path_label.replace("\\", "/")).parts
    crate_entry_file = path_parts in (("lib.rs",), ("main.rs",)) or (
        path_parts[-2:] in (("src", "lib.rs"), ("src", "main.rs")) and "src" not in path_parts[:-2]
    )
    authored_functions = None

    def proven_import(path):
        nonlocal authored_functions
        # File-module definitions can share a crate-root graph scope. Only recover a call if
        # its imported path is authored in this conventional crate entry file or its inline modules.
        if not crate_entry_file:
            return False
        if authored_functions is None:
            authored_functions = set(crate_functions(tree.root_node))
        return path in authored_functions

    def collect_calls(body, bindings: frozenset[str]) -> list[RawCall]:
        if body is None:
            return []
        out: list[RawCall] = []
        seen: dict = {}  # call shape -> its RawCall, which collects every site's line
        # Empty strings denote locals. An explicit competing import must prove a value target
        # in resolution; a type-only import does not turn a call through a local into a static call.
        visible = dict.fromkeys(bindings, "")

        def bind(names):
            previous = {name: visible.get(name) for name in names}
            visible.update(dict.fromkeys(previous, ""))
            return previous

        def restore(previous):
            for name, target in previous.items():
                if target is None:
                    del visible[name]
                else:
                    visible[name] = target

        def let_children(children, declaration_type):
            # Preserve reverse traversal order. Install each local once, then undo it just before
            # visiting its first declaration (initializer and else see the preceding scope).
            introduced = set()
            resets = {}
            for child in children:
                if child.type == declaration_type:
                    names = pattern_bindings(fieldn(child, "pattern"))
                    previous = bind(name for name in names if name not in introduced)
                    introduced.update(previous)
                    resets[child] = previous
            for child in reversed(children):
                if child.type == declaration_type:
                    restore(resets[child])
                yield child

        def block_children(block):
            children = block.named_children
            previous_items = {}
            for child in children:
                if child.type == "use_declaration":
                    uncertain = child.has_error or conditionally_present(child)
                    for imported in _expand_use(fieldn(child, "argument")):
                        parts = re.split(r"\s+as\s+", imported, maxsplit=1)
                        path = "::".join(part.strip() for part in parts[0].split("::"))
                        name = (parts[1] if len(parts) == 2 else path.rsplit("::", 1)[-1]).removeprefix("r#")
                        if isinstance(visible.get(name), str):
                            previous_items.setdefault(name, visible[name])
                            visible[name] = path if not uncertain and proven_import(path) else ""
                        elif name and name != "*" and not (uncertain and name not in visible):
                            # it says which of several functions of the name is meant; under another
                            # name (`as`), that none of them is; one that may not be compiled in
                            # leaves open whether the import around it is
                            previous_items.setdefault(name, visible.get(name))
                            visible[name] = (path,) if path.rsplit("::", 1)[-1] == name and not uncertain else ""
                elif child.type in ("function_item", "const_item", "static_item"):
                    name = txt(fieldn(child, "name")).removeprefix("r#")
                    if name:
                        previous_items.setdefault(name, visible.get(name))
                        # Block-local items have no graph nodes. A conditional item may be active.
                        visible[name] = ""

            yield from let_children(children, "let_declaration")
            restore(previous_items)

        def scoped_body_children(node, body, names):
            for child in reversed(node.children):
                if child == body:
                    previous = bind(names)
                    yield child
                    restore(previous)
                else:
                    yield child

        def condition_and_body(condition, body):
            # The ordered operands and the success body share the condition's let bindings.
            operands = [] if condition is None else (
                condition.named_children if condition.type == "let_chain" else [condition]
            )
            yield from let_children([*operands, body], "let_condition")

        def conditional_children(node, condition, body):
            for child in reversed(node.children):
                if child == body:
                    yield from condition_and_body(condition, body)
                elif child != condition:
                    yield child

        def match_arm_children(arm, pattern, value):
            guard = fieldn(pattern, "condition")
            patterns = [child for child in pattern.named_children if child != guard]
            for child in reversed(arm.children):
                if child == value:
                    # An arm's own pattern bindings are in scope in its guard and its value.
                    previous = bind(name for part in patterns for name in pattern_bindings(part))
                    yield from condition_and_body(guard, value)
                    restore(previous)
                elif child == pattern:
                    yield from reversed(patterns)
                else:
                    yield child

        stack = [iter((body,))]
        while stack:
            n = next(stack[-1], None)
            if n is None:
                stack.pop()
                continue
            if n.type == "function_item":
                # A nested named function has its own scope and no node in the fast graph.
                continue
            if n.type == "block":
                stack.append(block_children(n))
                continue
            if n.type == "closure_expression":
                stack.append(scoped_body_children(n, fieldn(n, "body"),
                                                  parameter_bindings(fieldn(n, "parameters"))))
                continue
            if n.type == "for_expression":
                stack.append(scoped_body_children(n, fieldn(n, "body"), pattern_bindings(fieldn(n, "pattern"))))
                continue
            if n.type in ("if_expression", "while_expression"):
                condition = fieldn(n, "condition")
                body = fieldn(n, "consequence" if n.type == "if_expression" else "body")
                if condition is not None and body is not None and condition.type in ("let_condition", "let_chain"):
                    stack.append(conditional_children(n, condition, body))
                    continue
            if n.type == "match_arm":
                pattern, value = fieldn(n, "pattern"), fieldn(n, "value")
                if pattern is not None and value is not None:
                    stack.append(match_arm_children(n, pattern, value))
                    continue
            if n.type == "call_expression":
                call = _extract_callee(fieldn(n, "function"))
                if call is not None and call.name:
                    if call.kind == "free":
                        target = visible.get(call.name.removeprefix("r#"))
                        if isinstance(target, tuple):  # imported by a block `use`, with nothing to compete with
                            call.path = target[0]
                        elif target is not None:
                            call.kind = "block_import" if target else "indirect"
                            call.path = target or None
                    call.arg_count = _arg_count(fieldn(n, "arguments"))
                    # arg_count is in the key: two unnameable-receiver calls of the same method name
                    # but different arity (`foo().check()` vs `bar().check("x")`) are distinct call
                    # shapes that may resolve to distinct methods (#872).
                    key = (call.name, call.kind, call.receiver, call.qualifier, call.path, call.arg_count,
                           call.receiver_is_self_field)
                    if key not in seen:
                        seen[key] = call
                        out.append(call)
                    seen[key].lines.append(_callee_line(fieldn(n, "function")))
            if n.child_count:
                stack.append(iter(reversed(n.children)))
        return out

    def first_token(tree) -> str:
        return tree.children[0].type if tree.type == "token_tree" and tree.children else ""

    def macro_function_start(tokens, i: int):
        """The first token of the function whose `fn` is `tokens[i]`: its qualifiers (`pub(crate) unsafe`),
        then the attributes and comments above it."""
        start = i
        while start:
            prev = tokens[start - 1]
            before = tokens[start - 2] if start > 1 else None
            if txt(prev) in _FN_QUALIFIERS or prev.type.endswith("_comment"):
                start -= 1
            elif before is not None and ((first_token(prev) == "(" and txt(before) == "pub")
                                         or (first_token(prev) == "[" and before.type == "#")
                                         or (prev.type == "string_literal" and txt(before) == "extern")):
                start -= 2
            else:
                break
        return tokens[start]

    def macro_function_ranges(macro) -> list[tuple[Range, tuple[int, ...]]]:
        """Where a macro call's arguments hold a named function with a body, in source order, each with
        the token trees it is in (their start bytes, outermost first)."""
        if (not _MACRO_FN_RE.search(source, macro.start_byte, macro.end_byte)
                or txt(fieldn(macro, "macro")).rsplit("::", 1)[-1] in _TEMPLATE_MACROS):
            return []
        found: list[tuple[Range, tuple[int, ...]]] = []
        pending = [(c, (c.start_byte,)) for c in macro.children if c.type == "token_tree"]
        while pending:
            tree_node, trees = pending.pop()
            tokens = tree_node.children
            code = [j for j, t in enumerate(tokens) if not t.type.endswith("_comment")]
            following = {j: tokens[k] for j, k in zip(code, code[1:])}  # the next token, comments aside
            called = {k: tokens[i] for i, j, k in zip(code, code[1:], code[2:]) if tokens[j].type == "!"}
            i = 0
            while i < len(tokens):
                kind = tokens[i].type
                named = kind == "fn" and i in following and following[i].type == "identifier"
                if named or kind in ("impl", "trait", "mod"):
                    # its body: the first `{..}` before the item could have ended (`fn(` is a type)
                    end = next((j for j in range(i + 1, len(tokens))
                                if tokens[j].type in (";", "=>") or first_token(tokens[j]) == "{"
                                or (tokens[j].type == "fn"
                                    and not (j in following and first_token(following[j]) == "("))), None)
                    if end is not None and first_token(tokens[end]) == "{":
                        if named:
                            first, last = macro_function_start(tokens, i), tokens[end]
                            found.append((Range(first.start_point, last.end_point, first.start_byte, last.end_byte),
                                          trees))
                        i = end + 1
                        continue
                elif kind == "token_tree" and not (i in called and txt(called[i]) in _TEMPLATE_MACROS):
                    pending.append((tokens[i], (*trees, tokens[i].start_byte)))
                i += 1
        return sorted(found, key=lambda f: f[0].start_byte)

    def macro_functions(body) -> tuple[list[tuple], dict[int, list[Range]]]:
        """(the functions written inside `body`'s macro calls: each one's `function_item` node and the names
        defined around it; their ranges by the macro call's start byte). Each is parsed as Rust from its
        own tokens, in place, so its positions are the file's. One that doesn't parse as a plain function (the macro's own syntax in
        its body, a method) gets no node and stays part of the enclosing function. So do two of one
        name (in two blocks): one id can't tell them apart, nor credit each with its own coverage."""
        by_macro: dict[int, list[Range]] = {}
        nodes = []
        found = []
        if body is None or not _MACRO_FN_RE.search(source, body.start_byte, body.end_byte):
            return nodes, by_macro
        stack = [body]
        while stack:
            n = stack.pop()
            if n.type == "function_item":
                continue  # a nested function has no node, nor does what it holds
            if n.type != "macro_invocation":
                stack.extend(reversed(n.children))
                continue
            for where, trees in macro_function_ranges(n):
                parser = new_parser()
                parser.included_ranges = [where]
                items = [c for c in parser.parse(source).root_node.named_children
                         if c.type != "attribute_item" and not c.type.endswith("_comment")]
                if len(items) != 1 or items[0].type != "function_item":
                    continue
                inner = fieldn(items[0], "body")
                params = fieldn(items[0], "parameters")
                if inner is None or inner.has_error or params is None or parameters(params)[1] is not None:
                    continue
                found.append((txt(fieldn(items[0], "name")), n, items[0], where, trees))
        times = Counter(name.lower() for name, *_ in found)  # (an id has the name in lower case)
        # The names each token tree and each block defines. A macro called as a statement may leave its
        # functions in the block, where the ones of its other calls see them; whether it does isn't
        # known here, so a call of such a name stays unlinked rather than linked to the module's.
        defined: dict[int, set[str]] = {}
        blocks: dict[int, list[int]] = {}  # macro call -> the blocks that hold it
        for name, macro, _item, _where, trees in found:
            name = name.removeprefix("r#")
            defined.setdefault(trees[-1], set()).add(name)
            if macro.start_byte not in blocks:
                blocks[macro.start_byte] = blocks_around(macro, body, defined)
            holder = macro.parent.parent if macro.parent.type == "expression_statement" else macro.parent
            if len(trees) == 1 and holder is not None and holder.type == "block":
                defined[holder.start_byte].add(name)
        for name, macro, item, where, trees in found:
            if times[name.lower()] == 1:
                nodes.append((item, frozenset().union(*(defined.get(at, ()) for at in
                                                        (*trees, *blocks[macro.start_byte])))))
                by_macro.setdefault(macro.start_byte, []).append(where)
        return nodes, by_macro

    def blocks_around(macro, body, defined: dict[int, set[str]]) -> list[int]:
        """The blocks of `body` that hold the call `macro` (their start bytes); the names each defines or
        imports go in `defined`, read once per block."""
        out = []
        n = macro
        while n is not None and n != body:
            n = n.parent
            if n is None or n.type != "block":
                continue
            out.append(n.start_byte)
            if n.start_byte in defined:
                continue
            names = defined[n.start_byte] = set()
            for child in n.children:
                if child.type == "use_declaration":
                    for path in _expand_use(fieldn(child, "argument")):
                        names.add(re.split(r"\s+as\s+|::", path)[-1].strip().removeprefix("r#"))
                elif child.type in ("function_item", "const_item", "static_item"):
                    names.add(txt(fieldn(child, "name")).removeprefix("r#"))
            names.discard("")
        return out

    def count_macro_calls(body, own_functions: dict[int, list[Range]]) -> tuple[int, tuple[SourceRange, ...]]:
        """Count macro-internal call sites and record the ranges of unindexed nested functions.
        `own_functions`: the functions inside each macro call that have a node (`macro_functions`), whose
        call sites are theirs.

        Macro arguments are token trees, so a call written inside one (`format!("{}",
        f())`, `assert!(x.is_empty())`) produces no CALLS edge -- counted so the function can flag that
        its callees may be incomplete. A nested macro is counted once (via the outer's text)."""
        if body is None:
            return 0, ()
        total, stack = 0, [body]
        nested_ranges: list[SourceRange] = []
        while stack:
            n = stack.pop()
            if n.type == "function_item":
                nested_ranges.append((tuple(n.start_point), tuple(n.end_point)))
                continue  # match collect_calls: these sites belong to the nested function
            if n.type == "macro_invocation":
                text, at = b"", n.start_byte
                for where in own_functions.get(n.start_byte, ()):
                    text, at = text + source[at:where.start_byte] + b" ", where.end_byte
                text += source[at:n.end_byte]
                # blank strings/comments so their `(` don't count
                body_txt = _MACRO_NOISE_RE.sub(" ", text.decode("utf-8", "replace"))
                total += len(_MACRO_CALL_RE.findall(body_txt))  # the macro name is `name!(` -> not matched
                continue  # its contents are tokens, not real call_expressions -- don't descend
            stack.extend(n.children)
        return total, tuple(nested_ranges)

    def build_function(node, kind: str, has_body: bool, in_test: bool,
                       around: frozenset[str] | None = None) -> RawFunction:
        """`around`: for a function inside a macro call, the names defined or imported around it, its own too.
        A bare call of one stays unlinked: the module's function of that name may not be the one meant."""
        in_macro = around is not None
        param_list = fieldn(node, "parameters")
        params, self_kind = parameters(param_list, untyped=in_macro)
        body = fieldn(node, "body")
        inner_functions, inner_ranges = macro_functions(body)
        macro_count, nested_ranges = count_macro_calls(body, inner_ranges)
        bindings = parameter_bindings(param_list)
        if in_macro:
            bindings |= {p.name for p in params if not p.type} | around
        ls, le = lines(node)
        return RawFunction(
            name=txt(fieldn(node, "name")),
            kind=kind,
            visibility=visibility(node),
            modifiers=modifiers(node),
            return_type=type_text(fieldn(node, "return_type")) or None,
            parameters=params,
            calls=collect_calls(body, bindings),
            unresolved_macro_calls=macro_count,
            type_parameters=type_parameters(node),
            is_associated=(kind == "METHOD" and self_kind is None),
            self_kind=self_kind,
            has_body=has_body,
            source=txt(node),
            doc=doc_of(node),
            line_start=ls,
            line_end=le,
            test_role=test_role(node, in_test),
            nested_function_ranges=nested_ranges,
            source_range=(tuple(node.start_point), tuple(node.end_point)),
            macro_functions=[
                build_function(inner, "FUNCTION", has_body=True, in_test=only_for_tests(node, in_test), around=names | (around or frozenset()))
                for inner, names in inner_functions
            ],
        )

    def struct_fields(body) -> list[RawField]:
        out: list[RawField] = []
        if body is None:
            return out
        if body.type == "field_declaration_list":
            pos = 0
            for c in body.named_children:
                if c.type == "field_declaration":
                    fls, fle = lines(c)
                    out.append(
                        RawField(
                            name=txt(fieldn(c, "name")),
                            type=type_text(fieldn(c, "type")),
                            visibility=visibility(c),
                            position=pos,
                            line_start=fls,
                            line_end=fle,
                        )
                    )
                    pos += 1
        elif body.type == "ordered_field_declaration_list":
            pos = 0
            pending_vis = "private"  # a `pub` sits as a sibling right before the field's type
            for i in range(body.child_count):
                ch = body.child(i)
                if ch.type == "visibility_modifier":
                    pending_vis = " ".join(txt(ch).split())
                elif body.field_name_for_child(i) == "type":
                    fls, fle = lines(ch)
                    out.append(
                        RawField(name=str(pos), type=type_text(ch), visibility=pending_vis, position=pos, line_start=fls, line_end=fle)
                    )
                    pos += 1
                    pending_vis = "private"
        return out

    def build_struct(node) -> RawType:
        ls, le = lines(node)
        return RawType(
            kind="Struct",
            name=txt(fieldn(node, "name")),
            visibility=visibility(node),
            type_parameters=type_parameters(node),
            fields=struct_fields(fieldn(node, "body")),
            source=txt(node),
            doc=doc_of(node),
            line_start=ls,
            line_end=le,
        )

    def build_alias(node) -> RawType:
        """`type Name<P> = Target<..>;` -- a module-level type alias (trait associated types are
        `associated_type` nodes inside a trait body, never collected here)."""
        ls, le = lines(node)
        return RawType(
            kind="TypeAlias",
            name=txt(fieldn(node, "name")),
            visibility=visibility(node),
            type_parameters=type_parameters(node),
            aliased=type_text(fieldn(node, "type")),
            alias_specialization=specialized_arguments(fieldn(node, "type"), node),
            source=txt(node),
            doc=doc_of(node),
            line_start=ls,
            line_end=le,
        )

    def build_enum(node) -> RawType:
        ls, le = lines(node)
        rt = RawType(
            kind="Enum",
            name=txt(fieldn(node, "name")),
            visibility=visibility(node),
            type_parameters=type_parameters(node),
            source=txt(node),
            doc=doc_of(node),
            line_start=ls,
            line_end=le,
        )
        body = fieldn(node, "body")
        if body is not None:
            for c in body.named_children:
                if c.type != "enum_variant":
                    continue
                vbody = fieldn(c, "body")
                if vbody is None:
                    kind = "unit"
                elif vbody.type == "ordered_field_declaration_list":
                    kind = "tuple"
                else:
                    kind = "struct"
                vls, vle = lines(c)
                rt.variants.append(
                    RawVariant(
                        name=txt(fieldn(c, "name")),
                        kind=kind,
                        fields=struct_fields(vbody),
                        line_start=vls,
                        line_end=vle,
                    )
                )
        return rt

    def build_trait(node, in_test: bool) -> RawType:
        ls, le = lines(node)
        rt = RawType(
            kind="Interface",
            name=txt(fieldn(node, "name")),
            visibility=visibility(node),
            type_parameters=type_parameters(node),
            source=txt(node),
            doc=doc_of(node),
            line_start=ls,
            line_end=le,
        )
        bounds = fieldn(node, "bounds")
        if bounds is not None:
            for c in bounds.named_children:
                nm = simple_type_name(c)
                if nm:
                    rt.supertraits.append(nm)
                    rt.supertrait_paths.append(scoped_type_path(c))
        in_test = only_for_tests(node, in_test)
        body = fieldn(node, "body")
        if body is not None:
            for c in body.named_children:
                if c.type == "function_item":
                    rt.trait_methods.append(build_function(c, "METHOD", has_body=True, in_test=in_test))
                elif c.type == "function_signature_item":
                    rt.trait_methods.append(build_function(c, "METHOD", has_body=False, in_test=in_test))
        return rt

    def build_impl(node, in_test: bool) -> RawImpl:
        ls, le = lines(node)
        ri = RawImpl(
            type_name=simple_type_name(fieldn(node, "type")) or "",
            trait_name=simple_type_name(fieldn(node, "trait")),
            type_path=scoped_type_path(fieldn(node, "type")),
            trait_path=scoped_type_path(fieldn(node, "trait")),
            self_specialization=specialized_arguments(fieldn(node, "type"), node),
            trait_specialization=specialized_arguments(fieldn(node, "trait"), node),
            type_parameters=type_parameters(node),  # `impl<T> Foo<T>` -> [T]; drives dynamic-dispatch flagging
            line_start=ls,
            line_end=le,
        )
        in_test = only_for_tests(node, in_test)
        body = fieldn(node, "body")
        if body is not None:
            for c in body.named_children:
                if c.type == "function_item":
                    ri.methods.append(build_function(c, "METHOD", has_body=True, in_test=in_test))
                elif c.type == "function_signature_item":
                    ri.methods.append(build_function(c, "METHOD", has_body=False, in_test=in_test))
        return ri

    def build_const(node) -> RawConst:
        ls, le = lines(node)
        return RawConst(
            name=txt(fieldn(node, "name")),
            kind="const" if node.type == "const_item" else "static",
            type=type_text(fieldn(node, "type")),
            visibility=visibility(node),
            source=txt(node),
            line_start=ls,
            line_end=le,
        )

    def build_module(node, in_test: bool) -> RawModule:
        ls, le = lines(node)
        rm = RawModule(
            name=txt(fieldn(node, "name")),
            visibility=visibility(node),
            source=txt(node),
            line_start=ls,
            line_end=le,
        )
        rm.path_attr = path_attribute(node)
        body = fieldn(node, "body")
        if body is None:
            rm.is_declaration = True  # `mod foo;` -- body lives in another file
            return rm
        collect_scope(body, rm, only_for_tests(node, in_test))
        return rm

    def collect_scope(container_node, target, in_test: bool) -> None:
        """Fill `target` (a RawFile or RawModule) from the items of `container_node`
        (a `source_file` or a `declaration_list`). `in_test`: it is compiled only for tests."""
        for child in container_node.named_children:
            t = child.type
            if t in _TYPE_ITEMS:
                if t == "struct_item":
                    target.types.append(build_struct(child))
                elif t == "enum_item":
                    target.types.append(build_enum(child))
                else:
                    target.types.append(build_trait(child, in_test))
            elif t == "type_item":
                target.types.append(build_alias(child))
            elif t == "function_item":
                target.functions.append(build_function(child, "FUNCTION", has_body=True, in_test=in_test))
            elif t == "impl_item":
                target.impls.append(build_impl(child, in_test))
            elif t in ("const_item", "static_item"):
                target.consts.append(build_const(child))
            elif t == "mod_item":
                target.modules.append(build_module(child, in_test))
            elif t == "use_declaration" and hasattr(target, "uses"):
                paths = _expand_use(fieldn(child, "argument"))
                target.uses.extend(paths)
                if visibility(child) != "private":
                    target.reexports.extend(paths)

    def _expand_use(argument) -> list[str]:
        """Flatten use trees to qualified paths, keeping aliases and glob markers."""
        paths: list[str] = []
        pending = [(argument, "")]
        while pending:
            node, prefix = pending.pop()
            if node is None or node.type.endswith("_comment"):
                continue
            if node.type == "scoped_use_list":
                # A scoped list without a path starts with `::{...}`.
                path = fieldn(node, "path")
                if path is None or not path.has_error:
                    pending.append((fieldn(node, "list"), prefix + txt(path) + "::"))
                continue
            if node.type == "use_list":
                entries = []
                entry = []
                for child in node.children:
                    if child.type in (",", "}"):
                        # A broken alias can produce two nodes within one entry.
                        if len(entry) == 1:
                            entries.extend(entry)
                        entry.clear()
                    elif child.is_named and not child.type.endswith("_comment"):
                        entry.append(child)
                pending.extend((child, prefix) for child in reversed(entries))
                continue
            if node.has_error:
                continue
            if node.type == "use_as_clause":
                path = prefix + txt(fieldn(node, "path"))
                alias = txt(fieldn(node, "alias"))
            else:
                path = prefix + txt(node)
                alias = ""
            # `a::{self}` and `a::self` both bind the parent path.
            path = path.removesuffix("::self") or path
            paths.append(f"{path} as {alias}" if alias else path)
        return paths

    rf = RawFile(path=path_label)
    collect_scope(tree.root_node, rf, inner_test_cfg(tree.root_node))
    return rf
