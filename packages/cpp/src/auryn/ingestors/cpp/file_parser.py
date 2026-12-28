"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared
state -- safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned,
no tree-sitter node crosses the boundary). parse_source(source, path_label) holds the logic
and takes raw bytes, so a git blob can be parsed without touching disk.

Every node type / field name below was confirmed empirically against tree-sitter-cpp 0.23.4
(see the package's grammar probe), not assumed:

- top level / namespace scope: `namespace_definition` (`name` = `namespace_identifier` or
  `nested_namespace_specifier` for `a::b`; anonymous = no `name`; `body` = `declaration_list`),
  `preproc_include` (`path` = `system_lib_string` | `string_literal`), `preproc_def` /
  `preproc_function_def` (`name`), and the header-guard/`extern "C"` wrappers
  `preproc_ifdef`/`preproc_if`/.../`linkage_specification` (flattened, as in the C ingestor).
- types: `class_specifier` / `struct_specifier` / `union_specifier` (`name` = type_identifier,
  child `base_class_clause` [access_specifier + type], `body` = field_declaration_list) and
  `enum_specifier` (optional `class`/`struct` token = scoped; `name`; `body` = enumerator_list
  of `enumerator` with `name`).
- members (inside field_declaration_list, with `access_specifier` toggling current access):
  `field_declaration` (a member var, OR a method *declaration* when its declarator descends to
  a `function_declarator`), `function_definition` (an inline member method with a body), and
  `declaration` (a ctor/dtor prototype -- no return type -> parsed as declaration).
- functions: `function_definition` / `declaration` whose `function_declarator`'s inner
  declarator is a plain `identifier` = free function; a `qualified_identifier`
  (`scope`::`name`, possibly nested) = an out-of-line member definition `Owner::method`.
- templates: `template_declaration` (`parameters` = template_parameter_list of
  `type_parameter_declaration`) wrapping a class/function.
- calls: `call_expression` (`function` = `identifier` | `field_expression`
  [`argument`/`operator` `.`|`->` /`field`] | `qualified_identifier`) and `new_expression`
  (`type`).

Names sit at the bottom of possibly pointer/reference/array/function-wrapped declarators, so
the descent helpers step through the `declarator` field (and the unlabelled child of a
`reference_declarator`) to the leaf identifier/field_identifier/destructor_name/qualified id."""

from __future__ import annotations

import re
from pathlib import Path

from auryn.core.docstrings import leading_comment
from auryn.ingestors.cpp.grammar import new_parser
from auryn.ingestors.cpp.raw_model import (
    ANCHOR,
    ANY_ARGS,
    ArgRange,
    RawBase,
    RawCall,
    RawField,
    RawFile,
    RawFunction,
    RawInclude,
    RawMacro,
    RawMethod,
    RawParameter,
    RawType,
    RawUsings,
)

_TYPE_SPECIFIERS = {"class_specifier": "Class", "struct_specifier": "Struct", "union_specifier": "Union"}
_NAME_LEAVES = {"identifier", "field_identifier", "type_identifier", "destructor_name"}
_DECL_WRAPPERS = {
    "pointer_declarator", "reference_declarator", "array_declarator",
    "init_declarator", "parenthesized_declarator", "variadic_declarator",
}
# A parameter, also of a function type (`void (*)(int count)`).
_PARAMETER_NODES = {"parameter_declaration", "optional_parameter_declaration", "variadic_parameter_declaration"}
# An array's `[` after a type name: `int[3]`, `int [3]` and what a cut name leaves are written `int [3]`.
_ARRAY_BRACKET_RE = re.compile(r"(?<=[\w>])\[(?!\[)")
# Wrappers that hold ordinary declarations as children rather than being declarations
# themselves -- header guards / feature #ifs and `extern "C"` blocks. We flatten them so a
# guarded header (`#ifndef FOO_HPP ... #endif`, i.e. almost every real header) isn't lost.
_TRANSPARENT = {
    "preproc_ifdef", "preproc_if", "preproc_elif", "preproc_else", "preproc_elifdef",
    "preproc_elifndef", "linkage_specification",
}


# Nodes that open a block scope for local declarations (a name declared inside is gone after it).
_BLOCK_SCOPES = frozenset({
    "compound_statement", "for_statement", "for_range_loop", "if_statement", "while_statement",
    "do_statement", "switch_statement", "catch_clause", "lambda_expression",
})
# Type nodes that can name a class (and so a constructor) -- not `int`, `auto`, `struct stat`, decltype.
_CLASS_TYPE_NODES = frozenset({"type_identifier", "qualified_identifier", "template_type"})
# `auto p = std::make_unique<T>(..)` -> the smart pointer that factory returns.
_SMART_FACTORIES = {"make_unique": "std::unique_ptr", "make_shared": "std::shared_ptr"}
_NO_USINGS = RawUsings()


def _last_wins(items: list) -> tuple:
    """`items` deduplicated in source order, a repeat moving to its latest position (lookup scans from the end)."""
    return tuple(reversed(dict.fromkeys(reversed(items))))


def _merged(base: RawUsings | None, extra: RawUsings | None) -> RawUsings:
    """`base` followed by `extra` (later wins)."""
    if extra is None or extra == _NO_USINGS:
        return base or _NO_USINGS
    if base is None or base == _NO_USINGS:
        return extra
    return RawUsings(_last_wins([*base.directives, *extra.directives]),
                     _last_wins([*base.declarations, *extra.declarations]),
                     _last_wins([*base.aliases, *extra.aliases]))


def _added(start: RawUsings, end: RawUsings) -> RawUsings:
    """What `end` holds that `start` didn't: a scope's own `using`s."""
    return RawUsings(tuple(d for d in end.directives if d not in start.directives),
                     tuple(d for d in end.declarations if d not in start.declarations),
                     tuple(a for a in end.aliases if a not in start.aliases))


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str, parser=None) -> RawFile:
    # `parser` lets a sibling ingestor reuse this full C++ extraction with a different grammar.
    # tree-sitter-cuda is a strict superset of tree-sitter-cpp (identical node types/fields for
    # every C++ construct -- verified), so the auryn-cuda plugin passes its own parser here and
    # gets the whole C++ graph for free, then layers on the CUDA-only extras (see auryn.ingestors.cuda).
    tree = (parser or new_parser()).parse(source)
    rf = RawFile(path=path_label)

    def txt(node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""

    def lines(node) -> tuple[int, int]:
        # tree-sitter points are 0-based (row, col); expose 1-based inclusive line numbers.
        return node.start_point[0] + 1, node.end_point[0] + 1

    def doc_of(inner, outer=None) -> str:
        """The cleaned leading comment for a declaration. A doc comment is a *preceding sibling*
        of the node it documents; when a class/function is wrapped in a `template_declaration`,
        the comment sits above the wrapper (`outer`), not the inner specifier (`inner`)."""
        return leading_comment(inner, source) or (leading_comment(outer, source) if outer is not None else "")

    def type_text(type_node) -> str:
        return " ".join(txt(type_node).split()) if type_node else ""

    def first_type_name(node) -> str | None:
        """The bare simple name a type/base node denotes: `Base` for `Base`, `Base<T>`
        (template_type), `ns::Base` (qualified) -- generic args and scopes stripped."""
        if node is None:
            return None
        if node.type in ("type_identifier", "namespace_identifier"):
            return txt(node)
        if node.type == "template_type":
            return first_type_name(node.child_by_field_name("name"))
        if node.type == "qualified_identifier":
            segs, final = split_qualified(node)
            return final or (segs[-1] if segs else None)
        # descend to the first type_identifier we can find
        stack = list(node.children)
        while stack:
            n = stack.pop(0)
            if n.type == "type_identifier":
                return txt(n)
            stack.extend(n.children)
        return None

    def split_qualified(qid) -> tuple[list[str], str]:
        """`A::B::deep` -> (["A", "B"], "deep"); `Foo::bar` -> (["Foo"], "bar"). The scope
        segments are the leading names; the final segment is the simple name (which may be a
        destructor_name, kept verbatim as "~Foo")."""
        segs: list[str] = []
        node = qid
        while node is not None and node.type == "qualified_identifier":
            scope = node.child_by_field_name("scope")
            if scope is not None:
                segs.append(txt(scope))
            node = node.child_by_field_name("name")
        final = txt(node) if node is not None else ""
        return segs, final

    def name_node_of(decl):
        """Descend a (possibly pointer/reference/array/init/function-wrapped) declarator to the
        leaf name node: an identifier/field_identifier/destructor_name, or a qualified_identifier
        (an out-of-line `Owner::method`). None for an abstract (unnamed) declarator."""
        node = decl
        seen = 0
        while node is not None and seen < 64:
            if node.type in _NAME_LEAVES or node.type == "qualified_identifier":
                return node
            nxt = node.child_by_field_name("declarator")
            if nxt is None:  # e.g. reference_declarator: the inner node isn't a `declarator` field
                nxt = next((c for c in node.children
                            if c.type in _DECL_WRAPPERS or c.type == "function_declarator"), None)
            node = nxt
            seen += 1
        return None

    def find_function_declarator(decl):
        """A function/method name lives in a function_declarator, itself possibly wrapped by
        pointer/reference/array declarators (`const Point& ref() const`). Descend to it."""
        node = decl
        seen = 0
        while node is not None and seen < 64:
            if node.type == "function_declarator":
                return node
            nxt = node.child_by_field_name("declarator")
            if nxt is None:
                nxt = next((c for c in node.children
                            if c.type in _DECL_WRAPPERS or c.type == "function_declarator"), None)
            node = nxt
            seen += 1
        return None

    def points_to_function(fdecl) -> bool:
        """Whether a function declarator declares a variable: the name's own part is a pointer, reference or
        array (`(*cp)(int)`, `(&cb)(int)`), not a parameter list (`(f)(int)`, `(*getFn())(int)`)."""
        while (inner := find_function_declarator(fdecl.child_by_field_name("declarator"))) is not None:
            fdecl = inner
        node = fdecl.child_by_field_name("declarator")
        while node is not None and node.type == "parenthesized_declarator":
            node = next((c for c in reversed(node.named_children) if c.type != "comment"), None)
        return node is not None and node.type in ("pointer_declarator", "reference_declarator", "array_declarator")

    def value_name_node(decl):
        """The leaf name a parameter's or field's declarator declares, through every wrapper: `* p`,
        `& r`, `&&... pack`, `(*fn)(int)`, `(&arr)[3]`, `(Owner::*pm)(int)`. None when it is unnamed."""
        if decl is None or decl.type.startswith("abstract_"):
            return None  # unnamed (`int [N]`, `void (*)(int)`): an identifier in it (`N`) is no name
        node = declarator_shape(decl)[0]
        while node is not None and node.type in ("qualified_identifier", "pointer_type_declarator"):
            if node.type == "qualified_identifier":  # `Owner::*pm`: the name is under the `*`
                node = node.child_by_field_name("name")
            else:
                node = declarator_shape(node.child_by_field_name("declarator"))[0]
        return node

    def not_type_spans(container, end: int) -> list[tuple[int, int, bytes]]:
        """(start, end, replacement) of the text inside a declaration (up to byte `end`) that is no part of
        its type: comments, and the names of the parameters a function type in it spells out, with the space
        before them, comments included (`void (*)(int /* n */ count)` is `void (*)(int)`)."""
        comments: dict[int, int] = {}  # end byte -> start byte
        params = []
        stack = list(container.children)
        while stack:
            n = stack.pop()
            if n.start_byte >= end:
                continue
            if n.type == "comment":
                comments[n.end_byte] = n.start_byte
                continue
            if n.type in _PARAMETER_NODES:
                params.append(n)
            stack.extend(n.children)
        out: list[tuple[int, int, bytes]] = [(s, e, b" ") for e, s in comments.items()]
        for n in params:
            name = value_name_node(n.child_by_field_name("declarator"))
            if name is None:
                continue
            start = name.start_byte
            while start > n.start_byte:
                if source[start - 1 : start].isspace():
                    start -= 1
                elif start in comments:
                    start = comments[start]
                else:
                    break
            out.append((start, name.end_byte, b""))
        return out

    def written_type(container, name_node, upto=None, skip=()) -> str:
        """The type exactly as written, minus the identifier being declared and any storage-class
        keyword: the container text with the name excised. Keeps `const`, `*`, `&`, `[]`, qualifiers that
        live in the declarator -- e.g. `const Shape *s` -> `const Shape *`. Comments and the parameter
        names inside a function type go too (`not_type_spans`): the text is part of a callable's id and
        is searched for the types it names, so an identifier that is no type must not be in it. `upto`
        bounds the text to `[start, upto)` -- used for a defaulted parameter to cut at the `=` token, so
        the declaration and its out-of-line definition run the SAME normalization over the SAME type text
        and thus share an id (the default value never reaches the type), whatever the type contains.
        `skip` holds more (start, end) byte spans to leave out: a field's sibling declarators."""
        a = container.start_byte
        b = upto if upto is not None else container.end_byte
        cuts = not_type_spans(container, b) + [(start, end, b"") for start, end in skip]
        if name_node is not None and a <= name_node.start_byte and name_node.end_byte <= b:
            cuts.append((name_node.start_byte, name_node.end_byte, b""))
        piece, at = b"", a
        for start, end, replacement in sorted(cuts, key=lambda c: (c[0], -c[1])):
            if end <= at:
                continue  # inside a cut already made (a comment before a cut parameter name)
            piece += source[at:max(start, at)] + replacement
            at = end
        piece += source[at:b]
        text = " ".join(piece.decode("utf-8", "replace").split()).strip().rstrip(";").strip()
        text = _ARRAY_BRACKET_RE.sub(" [", text)
        for kw in ("static ", "mutable ", "inline ", "constexpr "):
            while text.startswith(kw):
                text = text[len(kw):].strip()
        if ":" in text and "::" not in text:  # bitfield `int x : 3` -- keep type, drop width
            text = text.split(":", 1)[0].strip()
        return text

    def code_before(node):
        """The sibling before `node`, comments skipped (`= /* why */ 1`)."""
        node = node.prev_sibling
        while node.type == "comment":
            node = node.prev_sibling
        return node

    def type_end(param) -> int | None:
        """Where a parameter's type text ends when it has a default value: at the `=` (a direct child -- the
        `==` inside `decltype(a==b)` is nested). None without one."""
        return next((c.start_byte for c in param.children if not c.is_named and txt(c) == "="), None)

    def signature_of(node, top_declarator) -> str:
        """The header exactly as written -- from the declaration start through the `)` of the
        parameter list, body excluded (top_declarator ends at the `)` for def and proto alike)."""
        if top_declarator is None:
            return ""
        return " ".join(source[node.start_byte : top_declarator.end_byte].decode("utf-8", "replace").split()).strip()

    def parameters(func_declarator) -> list[RawParameter]:
        plist = func_declarator.child_by_field_name("parameters")
        out: list[RawParameter] = []
        if plist is None:
            return out
        pos = 0
        for p in plist.children:
            # `optional_parameter_declaration` is a parameter WITH a default value (`T x = y`). It MUST be
            # treated as a parameter -- skipping it (as the old `!= "parameter_declaration"` did) drops the
            # param, so a declaration with a default gets a DIFFERENT signature/id than its out-of-line
            # definition (which has no default), the two never merge, and the decl-only node goes stale on
            # resync (incremental != full; also a duplicate-node bug in a plain full ingest). Seen on Catch2's
            # `Equals(std::string, CaseSensitive = CaseSensitive::Yes)`.
            if p.type not in ("parameter_declaration", "optional_parameter_declaration"):
                continue  # skips '(', ')', ',', and variadic '...'
            d = p.child_by_field_name("declarator")
            nnode = value_name_node(d)
            pname = txt(nnode)
            # A defaulted param (`T x = default`) ends at the `=`, so its default value never reaches the type:
            # the declaration (which has the default) and the out-of-line definition (which hasn't) share an id
            # and merge, else the decl-only node is a duplicate that goes stale on resync (Catch2 finding).
            t_written = written_type(p, nnode, upto=type_end(p))
            if t_written == "void" and d is None:
                continue  # `(void)` is "no parameters"
            out.append(RawParameter(name=pname, type=t_written, position=pos))
            pos += 1
        return out

    def unread(parameter) -> bool:
        """Whether a parameter has a parse error. The grammar gives every `= {}` default one: it misses a type."""
        default = parameter.child_by_field_name("default_value")
        if default is None or not txt(default).lstrip().startswith("{"):
            return parameter.has_error
        return any(c.has_error for c in parameter.children if c.id != default.id)

    def arg_range(func_declarator, params: list[RawParameter], declared_elsewhere: bool) -> ArgRange:
        """How many arguments a call to the declared callable may pass (raw_model.ArgRange).
        `declared_elsewhere`: this is a definition, and another declaration may hold its default values."""
        plist = func_declarator.child_by_field_name("parameters")
        if plist is None or any(map(unread, plist.children)):  # `f(int a UNUSED_MACRO)`
            return ANY_ARGS
        kinds = {c.type for c in plist.children}
        fewest = sum(c.type == "parameter_declaration" for c in plist.children)
        if kinds & {"...", "variadic_parameter_declaration"}:
            return min(fewest, len(params)), None  # `(void)` is a parameter_declaration, but no parameter
        if declared_elsewhere and fewest >= len(params):
            return None, len(params)
        return min(fewest, len(params)), len(params)

    def arg_count(arguments) -> int | None:
        """How many arguments a call's `(..)` / `{..}` passes (no list, `new Foo`: none), or None when the
        source doesn't say: a pack expansion (`args...`) or a parse error among them."""
        count = 0
        if arguments is not None and arguments.has_error:
            return None
        for a in arguments.named_children if arguments is not None else ():
            if a.type in ("parameter_pack_expansion", "variadic_parameter_declaration"):
                return None
            count += a.type != "comment"
        return count

    def has_child_token(node, token: str) -> bool:
        return any(not c.is_named and txt(c) == token for c in node.children) or \
            any(c.type == token for c in node.children)

    def is_static(node) -> bool:
        return any(c.type == "storage_class_specifier" and txt(c) == "static" for c in node.children)

    def is_virtual(node) -> bool:
        return any((not c.is_named and txt(c) == "virtual") for c in node.children)

    def is_const_method(func_declarator) -> bool:
        return any(c.type == "type_qualifier" and txt(c) == "const" for c in func_declarator.children)

    def declarator_shape(decl) -> tuple[object, int, bool]:
        """(name node, pointer depth, is_reference) of a (possibly init/pointer/reference-wrapped)
        declarator -- `* p`, `& r`, `** pp`, `x = 1` -> the identifier plus how it is indirected."""
        node, depth, ref, seen = decl, 0, False, 0
        while node is not None and seen < 64:
            if node.type in _NAME_LEAVES or node.type == "qualified_identifier":
                return node, depth, ref
            if node.type == "pointer_declarator":
                depth += 1
            elif node.type == "reference_declarator":
                ref = True
            nxt = node.child_by_field_name("declarator")
            if nxt is None:
                nxt = next((c for c in node.children
                            if c.type in _DECL_WRAPPERS or c.type in _NAME_LEAVES
                            or c.type in ("function_declarator", "qualified_identifier")), None)
            node = nxt
            seen += 1
        return None, depth, ref

    def class_type_text(type_node) -> str | None:
        """The written text of a type node that can name a class (`Foo`, `ns::Foo`, `Box<int>`), else None."""
        if type_node is None or type_node.type not in _CLASS_TYPE_NODES:
            return None
        return type_text(type_node)

    def simple_type_name(written: str) -> str:
        """`ns::Box<std::string>` -> `Box`: the last `::` segment outside template brackets."""
        depth, flat = 0, []
        for ch in written:
            if ch == "<":
                depth += 1
            elif ch == ">":
                depth = max(0, depth - 1)
            elif depth == 0:
                flat.append(ch)
        return "".join(flat).rsplit("::", 1)[-1].strip()

    def auto_type(value, scopes, cur_usings) -> tuple[str, bool, RawUsings | None]:
        """(type text, is_guess, its lookup context) that `auto x = <value>` deduces, from syntax alone;
        ("", False, None) when the initializer doesn't name its type (a function call's return, an expression)."""
        if value is None:
            return "", False, None
        if value.type == "new_expression":
            t = class_type_text(value.child_by_field_name("type"))
            return (f"{t} *", False, cur_usings) if t else ("", False, None)
        if value.type == "compound_literal_expression":  # `Foo{..}` -- unambiguously a type
            t = class_type_text(value.child_by_field_name("type"))
            return (t, False, cur_usings) if t else ("", False, None)
        if value.type == "call_expression":
            fn = value.child_by_field_name("function")
            inner, qualifier = fn, []
            if inner is not None and inner.type == "qualified_identifier":
                qualifier, _final = split_qualified(inner)
                while inner is not None and inner.type == "qualified_identifier":
                    inner = inner.child_by_field_name("name")
            if inner is not None and inner.type == "template_function":
                fname = txt(inner.child_by_field_name("name"))
                args = inner.child_by_field_name("arguments")
                first = next((a for a in args.named_children), None) if args is not None else None
                # `std::make_unique<T>` / an unqualified (imported) one; `mine::make_unique<T>` may return anything
                if fname in _SMART_FACTORIES and first is not None and qualifier in ([], ["std"]):
                    return f"{_SMART_FACTORIES[fname]}<{type_text(first)}>", False, cur_usings
                return "", False, None
            if fn is not None and fn.type == "identifier" and any(txt(fn) in sc for sc in scopes):
                return "", False, None  # `Foo()` calls a local / parameter named Foo (a functor), not a ctor
            if fn is not None and fn.type in ("identifier", "qualified_identifier"):
                return txt(fn), True, cur_usings  # `Foo(..)`: a constructor iff Foo is a type -- resolution decides
            return "", False, None
        if value.type == "identifier":  # `auto& y = x` -> x's type
            for scope in reversed(scopes):
                if txt(value) in scope:
                    return scope[txt(value)]
        return "", False, None

    def param_bindings(owner, ctx: RawUsings | None = None) -> dict[str, tuple[str, bool, RawUsings | None]]:
        """{name: (declared type, False, ctx)} for the parameters of a function/lambda declarator or a
        catch clause; `ctx` is the body-`using` context they were written in (None for the callable's own).
        The name and any default value are cut from the type."""
        out: dict[str, tuple[str, bool, RawUsings | None]] = {}
        plist = owner.child_by_field_name("parameters") if owner is not None else None
        for p in plist.children if plist is not None else ():
            if p.type not in ("parameter_declaration", "optional_parameter_declaration"):
                continue
            d = p.child_by_field_name("declarator")
            nnode = value_name_node(d)
            if nnode is None or nnode.type != "identifier":
                continue
            out[txt(nnode)] = (written_type(p, nnode, upto=type_end(p)), False, ctx)
        return out

    def constructs(plist) -> bool:
        """Whether a declaration's `(..)` that tree-sitter read as a parameter list (the most vexing parse)
        is really an initializer. tree-sitter can't tell a type from a value, so a "parameter" that also
        reads as an argument -- a bare name (`Slice k(buf);`) or a call (`Random rnd(test::Seed());`) --
        is taken as one. Anything only a declaration can hold makes it a function declaration that
        constructs nothing: `Foo s();` (no arguments), `Foo f(int);`, `Foo g(Bar b);`, `Foo h(const Bar&);`."""
        params = plist.named_children if plist is not None else []
        return bool(params) and all(
            p.type == "parameter_declaration" and len(p.named_children) <= 2
            and p.named_children[0].type in _CLASS_TYPE_NODES
            and all(c.type == "abstract_function_declarator" for c in p.named_children[1:])
            for p in params)

    def cast_type(node) -> str | None:
        """The target type of a C++ cast expression (`static_cast<Foo *>(p)` -> `Foo *`), else None."""
        if node is None or node.type != "call_expression":
            return None
        fn = node.child_by_field_name("function")
        if fn is None or fn.type != "template_function" or \
                txt(fn.child_by_field_name("name")) not in ("static_cast", "dynamic_cast", "reinterpret_cast", "const_cast"):
            return None
        args = fn.child_by_field_name("arguments")
        first = next(iter(args.named_children), None) if args is not None else None
        return type_text(first) if first is not None else None

    def callee_line(fn) -> int:
        """1-based line of a callee's final name token: descend `a::b<T>` through its `name` fields."""
        while fn.type in ("qualified_identifier", "template_function", "template_type") and \
                fn.child_by_field_name("name") is not None:
            fn = fn.child_by_field_name("name")
        return fn.start_point[0] + 1

    def collect_calls(body, fdecl=None, usings: RawUsings = _NO_USINGS) -> list[RawCall]:
        """Every call in `body`, with the static type of each member call's receiver when a declaration in
        scope gives it -- locals, the parameters of `fdecl`, lambda/catch parameters, range-for variables,
        scoped to their block so an inner declaration shadows an outer one, each bound at its point of
        declaration -- plus the constructor calls a declaration makes (`Foo x(..)` / `Foo x{..}`). A `using`
        in the body holds from where it appears to the end of its block; a call it affects carries it
        (`RawCall.usings`), a local keeps the one in effect where it was declared."""
        if body is None:
            return []
        out: list[RawCall] = []
        seen: dict = {}  # call shape -> its RawCall, which collects every site's line
        # name -> (declared type text, is_guess, lookup context or None); innermost scope last.
        scopes: list[dict[str, tuple[str, bool, RawUsings | None]]] = [param_bindings(fdecl)]
        # The body-`using` context per scope (None = only the callable's own); innermost last.
        body_usings: list[RawUsings | None] = [None]

        def add(call: RawCall, at) -> None:
            """Record `call`, whose callee identifier is node `at`; a repeat of the same shape adds its line."""
            key = (call.name, call.receiver, call.scope, call.qualifier, call.is_new, call.receiver_type,
                   call.type_guess, call.arrow, call.args, call.is_braced, call.ambiguous_args, call.usings)
            if not call.name:
                return
            if key not in seen:
                seen[key] = call
                out.append(call)
            seen[key].lines.append(callee_line(at))

        def declare(decl_type: str, is_auto: bool, declarator, value) -> None:
            binding = next((c for c in declarator.children if c.type == "structured_binding_declarator"), None) \
                if declarator.type == "init_declarator" else None
            if binding is not None or declarator.type == "structured_binding_declarator":
                for name in (binding or declarator).named_children:  # `auto [a, b] = p`: an element's type
                    if name.type == "identifier":                   # isn't p's -- unknown, no guess
                        scopes[-1][txt(name)] = ("", False, None)
                return
            nnode, depth, ref = declarator_shape(declarator)
            if nnode is None or nnode.type != "identifier":
                return
            if is_auto:
                entry = auto_type(value, scopes, body_usings[-1])
            else:
                entry = (decl_type + " *" * depth + (" &" if ref else ""), False, body_usings[-1])
            scopes[-1][txt(nnode)] = entry

        def on_declarator(n, d) -> None:
            """Bind one declarator of declaration `n` once its own initializer was walked (`Foo a{}, b{a.m()}`
            sees `a` in `b`'s initializer), and record the constructor call it makes."""
            tnode = n.child_by_field_name("type")
            is_auto = tnode is not None and tnode.type == "placeholder_type_specifier"
            ctor_type = class_type_text(tnode)
            value = d.child_by_field_name("value") if d.type == "init_declarator" else None
            if d.type == "function_declarator":  # `Slice k(buf);` -- the most vexing parse
                value = d.child_by_field_name("parameters")
                if not constructs(value):
                    return  # `Foo s();` declares a function: no local, no construction
            declare(type_text(tnode), is_auto, d, value)
            _n, depth, ref = declarator_shape(d)
            if ctor_type and not depth and not ref and value is not None and \
                    value.type in ("argument_list", "initializer_list", "parameter_list"):
                # `Widget w(buf);` vs `Widget make(Arg);`: a bare name that isn't a local may be a type
                ambiguous = tuple(txt(p.named_children[0]) for p in value.named_children
                                  if value.type == "parameter_list" and len(p.named_children) == 1
                                  and p.named_children[0].type in ("type_identifier", "qualified_identifier")
                                  and not any(txt(p.named_children[0]) in sc for sc in scopes))
                inner = d.child_by_field_name("declarator")
                is_array = inner is not None and inner.type == "array_declarator"  # `Foo a[2] = {x, y}`: elements
                add(RawCall(name=simple_type_name(ctor_type), is_new=True, receiver_type=ctor_type,
                            args=None if is_array else arg_count(value), is_braced=value.type == "initializer_list",
                            ambiguous_args=ambiguous, usings=body_usings[-1]), tnode)
            if is_auto and value is not None and value.type == "compound_literal_expression":
                t = class_type_text(value.child_by_field_name("type"))  # `auto w = Widget{..}` constructs too
                if t:
                    add(RawCall(name=simple_type_name(t), is_new=True, receiver_type=t,
                                args=arg_count(value.child_by_field_name("value")), is_braced=True,
                                usings=body_usings[-1]), value.child_by_field_name("type"))

        def on_range_variable(n) -> None:
            """Bind a range-for variable once the range expression was walked (it sees the OUTER names)."""
            tnode = n.child_by_field_name("type")
            d = n.child_by_field_name("declarator")
            if d is not None:
                declare(type_text(tnode), tnode is not None and tnode.type == "placeholder_type_specifier", d, None)

        def on_call(n) -> None:
            fn = n.child_by_field_name("function")
            args = arg_count(n.child_by_field_name("arguments"))
            if fn is not None and fn.type == "identifier":
                if any(txt(fn) in sc for sc in scopes):
                    return  # `f()` on a local / parameter (a functor, lambda, function pointer): no named callee
                add(RawCall(name=txt(fn), args=args, usings=body_usings[-1]), fn)  # `Foo(..)` may construct a Foo
            elif fn is not None and fn.type == "field_expression":
                arg = fn.child_by_field_name("argument")
                fld = fn.child_by_field_name("field")
                op = fn.child_by_field_name("operator")
                arrow = op is not None and txt(op) == "->"
                if fld is None:
                    return
                if arg is not None and arg.type == "this":
                    add(RawCall(name=txt(fld), receiver="this", args=args, arrow=arrow), fld)
                elif arg is not None and arg.type == "identifier":
                    recv = txt(arg)
                    local = next((sc[recv] for sc in reversed(scopes) if recv in sc), None)
                    if local is None:  # not a local -> resolution consults the class's fields
                        add(RawCall(name=txt(fld), receiver=recv, args=args, arrow=arrow), fld)
                    else:
                        add(RawCall(name=txt(fld), receiver=recv, receiver_type=local[0],
                                    type_guess=local[1], args=args, arrow=arrow,
                                    usings=local[2] if local[0] else None), fld)
                elif arg is not None and arg.type == "field_expression" and \
                        (inner := arg.child_by_field_name("argument")) is not None and inner.type == "this" and \
                        (member := arg.child_by_field_name("field")) is not None:
                    # `this->f_.m()`: a field
                    add(RawCall(name=txt(fld), receiver=txt(member), args=args, arrow=arrow), fld)
                elif (cast := cast_type(arg)) is not None:  # `static_cast<Foo*>(p)->m()`
                    add(RawCall(name=txt(fld), receiver_type=cast, args=args, arrow=arrow, usings=body_usings[-1]), fld)
                else:  # `a.b.m()`, `get().m()`, `(*p).m()`: the receiver's type is unknown
                    add(RawCall(name=txt(fld), receiver_type="", args=args, arrow=arrow), fld)
            elif fn is not None and fn.type == "qualified_identifier":
                segs, final = split_qualified(fn)
                # `::lib::Client::make()`: tree-sitter gives the leading `::` no scope; keep it, the call is global
                root = "::" if fn.child_by_field_name("scope") is None else ""
                if final:
                    add(RawCall(name=final, scope=segs[-1] if segs else None,  # `::f()`: qualifier "::"
                                qualifier=root + "::".join(segs) if len(segs) > 1 or root else None,
                                args=args, usings=body_usings[-1]), fn)

        _POP = object()
        stack: list = list(reversed(body.children))
        while stack:
            n = stack.pop()
            if n is _POP:
                scopes.pop()
                body_usings.pop()
                continue
            if isinstance(n, tuple):  # deferred: bind a declaration once its initializer was walked
                n[0](*n[1])
                continue
            t = n.type
            children = list(n.children)
            if t in _BLOCK_SCOPES:
                scopes.append({})
                body_usings.append(body_usings[-1])
                stack.append(_POP)
                if t == "lambda_expression":
                    ld = n.child_by_field_name("declarator")
                    if ld is not None:
                        scopes[-1].update(param_bindings(ld, body_usings[-1]))
                elif t == "catch_clause":
                    scopes[-1].update(param_bindings(n, body_usings[-1]))
                elif t == "for_range_loop":
                    right = n.child_by_field_name("right")
                    at = next((i + 1 for i, c in enumerate(children) if right is not None and c.id == right.id),
                              len(children))
                    children.insert(at, (on_range_variable, (n,)))
            elif t == "declaration":
                children = []
                for i, c in enumerate(n.children):
                    children.append(c)
                    if n.field_name_for_child(i) == "declarator":
                        children.append((on_declarator, (n, c)))
            elif t == "call_expression":
                on_call(n)
            elif t == "new_expression":
                tnode = n.child_by_field_name("type")
                nm = first_type_name(tnode)
                arguments = n.child_by_field_name("arguments")
                if nm:
                    add(RawCall(name=nm, is_new=True, receiver_type=class_type_text(tnode) or nm,
                                # `new Foo[2]{x, y}` lists the elements
                                args=arg_count(arguments) if n.child_by_field_name("declarator") is None else None,
                                is_braced=arguments is not None and arguments.type == "initializer_list",
                                usings=body_usings[-1]), tnode)
            elif t == "using_declaration" or t == "namespace_alias_definition":
                body_usings[-1] = with_usings(body_usings[-1] or usings, [n])
            stack.extend(reversed(children))
        return out

    def anchored(written: str, ns_path: list[str] | None) -> str:
        """A namespace-scope `using` / alias target, kept to the scope it was declared in (raw_model.ANCHOR):
        rooted at file scope, anchored inside a namespace, as written in a body (`ns_path` None)."""
        if ns_path is None or written.startswith("::"):
            return written
        return "::" + "::".join([*ns_path, ANCHOR, written]) if ns_path else "::" + written

    def with_usings(base: RawUsings, nodes, ns_path: list[str] | None = None) -> RawUsings:
        """`base` extended by `using namespace X;` / `using X::Y;` / `namespace A = X::Y;` nodes, declared in
        namespace `ns_path` (None: in a callable's body)."""
        directives, decls, aliases = list(base.directives), list(base.declarations), list(base.aliases)
        for n in nodes:
            if n.type == "namespace_alias_definition":
                name = n.child_by_field_name("name")
                target = next((c for i, c in enumerate(n.children)
                               if c.is_named and n.field_name_for_child(i) != "name"), None)
                if name is not None and target is not None:
                    # Expand the target's head through the aliases declared BEFORE this one (`namespace b =
                    # a::fs;` after `namespace a = std;` -> `std::fs`), so a lookup needs one step. Only earlier
                    # aliases: `namespace detail = detail::impl;` names the outer `detail`, not itself.
                    written = txt(target).replace(" ", "")
                    head, sep, rest = written.partition("::")
                    expanded = next((t for a, t in reversed(aliases) if a == head), None)
                    aliases.append((txt(name), f"{expanded}{sep}{rest}" if expanded else anchored(written, ns_path)))
                continue
            target = next((c for c in n.named_children), None)
            if target is None:
                continue
            text = txt(target).replace(" ", "")
            if any(not c.is_named and c.type == "namespace" for c in n.children):
                directives.append(text.lstrip(":"))
            elif "::" in text.lstrip(":"):
                # `using fs::path;` under `namespace fs = std::filesystem;` imports std::filesystem::path; a
                # rooted `using ::lib::Client;` names the global one
                head, _, rest = text.partition("::")
                expanded = next((t for a, t in reversed(aliases) if a == head), None) if head else None
                decls.append(f"{expanded}::{rest}" if expanded else anchored(text, ns_path))
        return RawUsings(_last_wins(directives), _last_wins(decls), _last_wins(aliases))

    # -- members -------------------------------------------------------------------------

    def method_from_declarator(node, fdecl, class_name: str, kind_hint: str | None,
                               is_def: bool, usings: RawUsings = _NO_USINGS) -> RawMethod | None:
        name_node = fdecl.child_by_field_name("declarator")
        leaf = declarator_shape(name_node)[0]  # also of `(f)(int)`
        if leaf is None:
            return None
        if leaf.type == "destructor_name":
            name, kind = txt(leaf), "DESTRUCTOR"
        elif leaf.type == "identifier" and txt(leaf) == class_name:
            name, kind = txt(leaf), "CONSTRUCTOR"
        else:
            name, kind = txt(leaf), (kind_hint or "ORDINARY")
        ret = None if kind in ("CONSTRUCTOR", "DESTRUCTOR") else type_text(node.child_by_field_name("type"))
        body = node.child_by_field_name("body")
        ls, le = lines(node)
        params = parameters(fdecl)
        calls = collect_calls(body, fdecl, usings)
        return RawMethod(
            name=name, kind=kind, return_type=ret, params=params,
            is_static=is_static(node), is_virtual=is_virtual(node), is_const=is_const_method(fdecl),
            is_definition=is_def, takes=arg_range(fdecl, params, False), calls=calls,
            source=txt(node), doc=doc_of(node), line_start=ls, line_end=le, usings=usings,
        )

    def build_members(field_list, rt: RawType, usings: RawUsings) -> None:
        for m in field_list.children:
            if m.type == "access_specifier":
                continue  # (access tracking is not currently exposed; kept simple)
            if m.type in _TYPE_SPECIFIERS or m.type == "enum_specifier":
                nested = build_type(m, rt.namespace, usings=usings)
                if nested is not None:
                    rt.nested_types.append(nested)
            elif m.type == "template_declaration":
                inner, tparams = _unwrap_template(m)
                if inner is not None and (inner.type in _TYPE_SPECIFIERS or inner.type == "enum_specifier"):
                    nested = build_type(inner, rt.namespace, outer=m, usings=usings)
                    if nested is not None:
                        nested.type_parameters = tparams
                        rt.nested_types.append(nested)
            elif m.type == "function_definition":
                fdecl = find_function_declarator(m.child_by_field_name("declarator"))
                if fdecl is not None:
                    meth = method_from_declarator(m, fdecl, rt.name, None, is_def=True, usings=usings)
                    if meth is not None:
                        rt.methods.append(meth)
            elif m.type == "field_declaration":
                # `Wide& first, &second;` declares two members, each typed by its own declarator
                decls = m.children_by_field_name("declarator")
                no_type = [(before.start_byte if before.type == "=" else v.start_byte, v.end_byte)
                           for v in m.children_by_field_name("default_value")  # `= 1`, `{1}`
                           for before in [code_before(v)]]
                no_type += [(c.start_byte, c.end_byte) for c in m.children if c.type == "bitfield_clause"]
                for i, d in enumerate(decls):
                    if d.prev_sibling is not None and d.prev_sibling.type == "ERROR" and txt(d.prev_sibling) == ":":
                        continue  # an unnamed bit-field: the grammar reads the width of `int : N` as a name
                    fdecl = find_function_declarator(d)
                    if fdecl is not None and not points_to_function(fdecl):  # `int f() const;`, `static int g();`
                        meth = method_from_declarator(m, fdecl, rt.name, "ORDINARY", is_def=False)
                        if meth is not None:
                            rt.methods.append(meth)
                        continue
                    nnode = value_name_node(d)
                    fname = txt(nnode)
                    if not fname:
                        continue
                    skip = no_type + ([(decls[0].start_byte, d.start_byte)] if i else [])
                    if i + 1 < len(decls):
                        skip.append((d.end_byte, decls[-1].end_byte))
                    ls, le = lines(m)
                    rt.fields.append(RawField(name=fname, type=written_type(m, nnode, skip=skip),
                                              is_static=is_static(m), line_start=ls, line_end=le))
            elif m.type == "declaration":  # ctor/dtor prototype (no return type)
                decl = m.child_by_field_name("declarator")
                fdecl = find_function_declarator(decl) if decl is not None else None
                if fdecl is not None:
                    meth = method_from_declarator(m, fdecl, rt.name, "ORDINARY", is_def=False)
                    if meth is not None:
                        rt.methods.append(meth)

    def build_type(spec, namespace: str, outer=None, usings: RawUsings = _NO_USINGS) -> RawType | None:
        if spec.type == "enum_specifier":
            return build_enum(spec, namespace, outer)
        kind = _TYPE_SPECIFIERS[spec.type]
        name_node = spec.child_by_field_name("name")
        if name_node is None:
            return None  # anonymous struct/union/class -- no stable identity, skip
        body = spec.child_by_field_name("body")
        ls, le = lines(spec)
        rt = RawType(kind=kind, name=txt(name_node), namespace=namespace,
                     is_definition=body is not None, source=txt(spec), doc=doc_of(spec, outer),
                     line_start=ls, line_end=le, usings=usings)
        rt.bases = base_classes(spec, default_access="public" if kind in ("Struct", "Union") else "private")
        if body is not None:
            build_members(body, rt, usings)
        return rt

    def base_classes(spec, default_access: str) -> list[RawBase]:
        clause = next((c for c in spec.children if c.type == "base_class_clause"), None)
        if clause is None:
            return []
        out: list[RawBase] = []
        access = default_access
        for c in clause.children:
            if c.type == "access_specifier":
                access = txt(c)
            elif c.type in ("type_identifier", "template_type", "qualified_identifier"):
                nm = first_type_name(c)
                if nm:
                    out.append(RawBase(name=nm, access=access))
                access = default_access  # reset for the next base
        return out

    def build_enum(spec, namespace: str, outer=None) -> RawType:
        name_node = spec.child_by_field_name("name")
        body = spec.child_by_field_name("body")
        ls, le = lines(spec)
        rt = RawType(kind="Enum", name=txt(name_node) if name_node is not None else "",
                     namespace=namespace, is_scoped=has_child_token(spec, "class") or has_child_token(spec, "struct"),
                     is_definition=body is not None, source=txt(spec), doc=doc_of(spec, outer),
                     line_start=ls, line_end=le)
        if body is not None:
            for e in body.children:
                if e.type == "enumerator":
                    rt.enum_members.append(txt(e.child_by_field_name("name")))
        return rt

    # -- free functions / out-of-line member defs ----------------------------------------

    def build_function_or_memberdef(node, namespace: str, is_def: bool, outer=None,
                                    usings: RawUsings = _NO_USINGS, tparams=()) -> None:
        decl = node.child_by_field_name("declarator")
        fdecl = find_function_declarator(decl) if decl is not None else None
        if fdecl is None:
            return  # a variable declaration at namespace scope -- not modelled (no globals tier)
        name_node = fdecl.child_by_field_name("declarator")
        leaf = name_node_of(name_node) if name_node is not None else None
        if leaf is None:
            return
        body = node.child_by_field_name("body")
        ls, le = lines(node)
        if leaf.type == "qualified_identifier":
            segs, final = split_qualified(leaf)
            owner = segs[-1] if segs else None
            if final.startswith("~"):
                kind = "DESTRUCTOR"
            elif owner is not None and final == owner:
                kind = "CONSTRUCTOR"
            else:
                kind = "ORDINARY"
            ret = None if kind in ("CONSTRUCTOR", "DESTRUCTOR") else type_text(node.child_by_field_name("type"))
            params = parameters(fdecl)
            calls = collect_calls(body, fdecl, usings)
            rf.member_defs.append(RawMethod(
                name=final, kind=kind, return_type=ret, params=params,
                is_static=is_static(node), is_const=is_const_method(fdecl),
                is_definition=body is not None, takes=arg_range(fdecl, params, True), calls=calls,
                owner_name=owner, owner_scope=segs, namespace=namespace,
                source=txt(node), doc=doc_of(node, outer), line_start=ls, line_end=le,
                type_parameters=list(tparams), usings=usings,
            ))
        else:  # plain identifier -> a free function
            name = txt(leaf)
            if not name:
                return
            params = parameters(fdecl)
            calls = collect_calls(body, fdecl, usings)
            rf.functions.append(RawFunction(
                name=name, namespace=namespace,
                return_type=type_text(node.child_by_field_name("type")),
                params=params, is_definition=is_def, calls=calls,
                # (a `static` function or a template hardly ever has a prototype)
                takes=arg_range(fdecl, params, is_def and not tparams and not is_static(node)),
                signature=signature_of(node, decl), source=txt(node), doc=doc_of(node, outer),
                line_start=ls, line_end=le, type_parameters=list(tparams), usings=usings,
            ))

    # -- template unwrapping -------------------------------------------------------------

    def _unwrap_template(node):
        """(inner declaration node, template type-parameter names). Handles a single template
        prefix; nested `template<>` layers are unwrapped recursively."""
        tparams: list[str] = []
        tpl = node.child_by_field_name("parameters")
        if tpl is not None:
            for c in tpl.named_children:
                if c.type in ("type_parameter_declaration", "optional_type_parameter_declaration",
                              "variadic_type_parameter_declaration", "template_template_parameter_declaration"):
                    # the name, never an `= Default` type (it comes after the name)
                    ident = next((g for g in c.children if g.type == "type_identifier"), None)
                    if ident is not None:
                        tparams.append(txt(ident))
        inner = next((c for c in node.children
                      if c.type in _TYPE_SPECIFIERS or c.type == "enum_specifier"
                      or c.type in ("function_definition", "declaration", "template_declaration")), None)
        if inner is not None and inner.type == "template_declaration":
            inner, more = _unwrap_template(inner)
            tparams.extend(more)
        return inner, tparams

    # -- top-level / namespace walk ------------------------------------------------------

    def walk(node, ns_path: list[str], usings: RawUsings) -> RawUsings:
        """Walk a file/namespace scope; returns the `using` context in effect at its end (a header-guard
        `#ifdef` block is transparent, so a `using` inside it stays in effect after it)."""
        for child in node.children:
            kind = child.type
            if kind in ("using_declaration", "namespace_alias_definition"):
                usings = with_usings(usings, [child], ns_path)
                continue
            if kind == "namespace_definition":
                name_node = child.child_by_field_name("name")
                body = child.child_by_field_name("body")
                if name_node is None:  # anonymous namespace -- attribute contents to the parent
                    new_ns = ns_path
                elif name_node.type == "nested_namespace_specifier":
                    new_ns = ns_path + [txt(g) for g in name_node.children if g.type == "namespace_identifier"]
                else:
                    new_ns = ns_path + [txt(name_node)]
                if body is not None:
                    # A `using` inside a namespace stays in it, and is back in effect when the namespace is
                    # reopened later in the file (`namespace app { namespace svc = lib; } namespace app { .. }`).
                    key = tuple(new_ns) if name_node is not None else None
                    start = usings
                    if key is not None:  # each namespace entered, outermost first (`namespace app::ui` sees app's)
                        for k in range(len(ns_path) + 1, len(new_ns) + 1):
                            start = _merged(start, ns_additions.get(tuple(new_ns[:k])))
                    end = walk(body, new_ns, start)
                    if key is not None:
                        ns_additions[key] = _merged(ns_additions.get(key), _added(start, end))
            elif kind in _TRANSPARENT or kind == "declaration_list":
                usings = walk(child, ns_path, usings)
            elif kind == "preproc_include":
                p = child.child_by_field_name("path")
                if p is not None:
                    rf.includes.append(RawInclude(path=txt(p).strip('<>"'),
                                                  is_system=p.type == "system_lib_string"))
            elif kind == "preproc_def":
                ls, le = lines(child)
                rf.macros.append(RawMacro(name=txt(child.child_by_field_name("name")),
                                          is_function_like=False, source=txt(child).rstrip(),
                                          line_start=ls, line_end=le))
            elif kind == "preproc_function_def":
                ls, le = lines(child)
                rf.macros.append(RawMacro(name=txt(child.child_by_field_name("name")),
                                          is_function_like=True, source=txt(child).rstrip(),
                                          line_start=ls, line_end=le))
            elif kind in _TYPE_SPECIFIERS or kind == "enum_specifier":
                rt = build_type(child, "::".join(ns_path), usings=usings)
                if rt is not None:
                    rf.types.append(rt)
            elif kind == "template_declaration":
                inner, tparams = _unwrap_template(child)
                if inner is None:
                    continue
                if inner.type in _TYPE_SPECIFIERS or inner.type == "enum_specifier":
                    rt = build_type(inner, "::".join(ns_path), outer=child, usings=usings)
                    if rt is not None:
                        rt.type_parameters = tparams
                        rf.types.append(rt)
                elif inner.type in ("function_definition", "declaration"):
                    build_function_or_memberdef(inner, "::".join(ns_path), is_def=inner.type == "function_definition",
                                                outer=child, usings=usings, tparams=tparams)
            elif kind == "function_definition":
                build_function_or_memberdef(child, "::".join(ns_path), is_def=True, usings=usings)
            elif kind == "declaration":
                build_function_or_memberdef(child, "::".join(ns_path), is_def=False, usings=usings)
        return usings

    ns_additions: dict[tuple, RawUsings] = {}  # namespace path -> the usings its own blocks declared
    walk(tree.root_node, [], _NO_USINGS)
    return rf
