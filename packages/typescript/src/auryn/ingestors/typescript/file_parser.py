"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared
state -- safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned,
no tree-sitter node crosses the boundary). parse_source(source, path_label) holds the logic
and takes raw bytes, so a git blob can be parsed without touching disk.

Every node type / field name below was confirmed empirically against tree-sitter-typescript
0.23.2 (see the package's grammar probes), not assumed:

- top level: `import_statement` (import_clause + [source] string), `export_statement`
  (wraps [declaration], or is a re-export carrying [source]), `function_declaration`
  ([name],[parameters],[return_type],[body]), `lexical_declaration`/`variable_declaration`
  (-> variable_declarator [name]/[value] for `const f = () => ...`), `class_declaration` /
  `abstract_class_declaration`, `interface_declaration`, `enum_declaration`,
  `type_alias_declaration`.
- class members: `method_definition` and `public_field_definition`; modifiers `readonly`,
  `static`, `abstract`, `get`/`set`, `?` are ANONYMOUS children (checked by `.type`), while
  `accessibility_modifier` is a named child. Constructor params carrying an
  `accessibility_modifier`/`readonly` are TS "parameter properties" -> also emitted as
  Property.
- heritage: `class_heritage` -> `extends_clause` ([value], generics in a sibling
  type_arguments so [value] is already the bare base) + `implements_clause` (type_identifier
  / generic_type children); interfaces use `extends_type_clause` ([type] children).
- calls: `call_expression` [function] (identifier | member_expression [object]/[property]) and
  `new_expression` [constructor]; `super(...)` (a `super` callee) is recorded as a call of `constructor` with
  receiver "super", and `super.m()` as `m` with receiver "super" -- resolution maps "super" to the base class.
- namespaces: `namespace N {...}` is an `internal_module` ([name], [body] statement_block), `module N {...}` a
  `module` (wrapped in an `expression_statement` when bare at top level); their bodies hold ordinary
  declarations (functions, classes, nested namespaces), which are extracted under their simple names. An
  ambient `declare namespace` / `declare module "x"` (an `ambient_declaration`) has no bodies and is skipped.
- JSX (tsx grammar): `jsx_opening_element` / `jsx_self_closing_element` [name] is an `identifier`
  (`<Card>`, `<div>`), a `member_expression` (`<Tabs.Panel>`, `<this.Slot>`), or a
  `jsx_namespace_name` (`<svg:rect>`); a fragment `<>` has no [name]. `jsx_closing_element` repeats
  the opening name. Component tags are recorded as call sites (RawCall.is_jsx).
- module scope: statements of `program` outside a declared callable (expression statements, non-function
  `const` initializers, `export default <expr>` [value]) yield RawFile.module_calls.
"""

from __future__ import annotations

from bisect import bisect_right
from pathlib import Path

from auryn.core.docstrings import leading_comment
from auryn.ingestors.typescript.grammar import dialect_for, is_declaration, new_parser
from auryn.ingestors.typescript.raw_model import (
    FUNCTION_VALUE_KINDS,
    RawCall,
    RawClass,
    RawEnum,
    RawFile,
    RawFunction,
    RawImport,
    RawInterface,
    RawMethod,
    RawParameter,
    RawProperty,
    RawTypeAlias,
)
from auryn.ingestors.typescript.scopes import LOCAL, SCOPE_NODES, FileScopes

# Callee wrappers that are transparent to a call's target -- unwrapped so the inner identifier is the
# recorded call site (what SCIP anchors its occurrence to): `(f)()`, `f!()`, `(f as T)()`,
# `(f satisfies T)()`, `(<T>f)()`.
_TRANSPARENT_CALLEES = {"parenthesized_expression", "non_null_expression", "as_expression",
                        "satisfies_expression", "type_assertion"}
# The callee-bearing child inside such a wrapper -- picked regardless of position, so a wrapper that ALSO
# holds a type argument (`f as T`, `<T>f`, where the type may come first) unwraps to the expression, not the
# type. Unknown inner shapes just yield no call site (no regression), never the wrong node.
_CALLEE_EXPR_NODES = {"identifier", "member_expression", "call_expression", "subscript_expression",
                      *_TRANSPARENT_CALLEES}
_CLASS_DECLS = {"class_declaration", "abstract_class_declaration"}
_FUNC_VALUE_KINDS = FUNCTION_VALUE_KINDS
_LEXICAL = {"lexical_declaration", "variable_declaration"}
# Opening/self-closing tags only: a closing tag repeats the opening tag's name (one element, one call site).
_JSX_ELEMENTS = {"jsx_opening_element", "jsx_self_closing_element"}
# Top-level declarations whose bodies already belong to a callable (Function / class Method) -- module-scope
# call collection skips a function declaration / import wholesale. A class is NOT in the wholesale skip: its
# heritage runs at module-definition time, so `module_scope_calls` walks the class but prunes its body.
_CALL_OWNING_DECLS = {"import_statement", "function_declaration", *_CLASS_DECLS}
# A named (hoisted) function declaration is its own scope wherever it occurs -- including nested in a block
# (`if (x) { function deferred() {...} }`) -- so its body is never module-scope code (CodeRabbit #854).
# Anonymous callbacks (`describe(() => ...)`) and IIFEs are function/arrow EXPRESSIONS, not declarations, so
# they are not listed here and stay module-scope.
_FUNC_DECLS = {"function_declaration", "generator_function_declaration"}

# HTTP-client call detection (ADR 0006). Kept STRICT to avoid false positives + a per-call
# perf hit: a bare `x.get(...)` is Map/collection access, NOT HTTP -- a verb-named call counts
# only when its receiver is a known HTTP client. The argument walk that extracts the URL runs
# ONLY when `_is_http_idiom` is true, so non-HTTP calls pay just one set lookup.
_HTTP_CLIENT_RECEIVERS = {"$", "jquery", "axios", "http", "httpclient"}
_HTTP_VERB_METHODS = {"ajax", "get", "post", "put", "delete", "patch", "getjson", "request"}
_HTTP_VERB_TO_METHOD = {"get": "GET", "post": "POST", "put": "PUT", "delete": "DELETE",
                        "patch": "PATCH", "getjson": "GET"}


_NAMESPACE_DECLS = {"internal_module", "module"}


def _is_namespace(node):
    """The `internal_module` / `module` node when `node` is a namespace declaration with a body (bare,
    or wrapped in the `expression_statement` tree-sitter gives a top-level `namespace N {}`), else None.
    A string-named `module "x" {}` is an ambient module declaration, not a namespace: None."""
    if node.type == "expression_statement" and node.named_child_count == 1:
        node = node.named_children[0]
    if node.type not in _NAMESPACE_DECLS or node.child_by_field_name("body") is None:
        return None
    name = node.child_by_field_name("name")
    return None if name is None or name.type == "string" else node


def _in_namespace_body(node) -> bool:
    """True if `node` (a declaration, or its `export_statement` wrapper's child) sits directly in a
    namespace body -- `namespace N { <node> }`."""
    while node is not None and node.type in ("lexical_declaration", "variable_declaration", "export_statement"):
        node = node.parent
    return (node is not None and node.type == "statement_block" and node.parent is not None
            and node.parent.type in _NAMESPACE_DECLS)


def _is_http_idiom(name: str, receiver: str | None, client_vars: frozenset[str] = frozenset()) -> bool:
    n = name.lower()
    if n in ("fetch", "axios") and receiver is None:  # fetch("…"), axios("…")
        return True
    if receiver is None:
        return False
    if receiver.lower() in _HTTP_CLIENT_RECEIVERS and n in _HTTP_VERB_METHODS:
        return True
    # A configured client instance -- `const api = axios.create(...)` -> api.get(...). The var
    # names are discovered per file (precise, so no false positives on an arbitrary `x.get()`).
    return receiver in client_vars and n in _HTTP_VERB_METHODS


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    tree = new_parser(path_label).parse(source)
    source_is_ascii = source.isascii()  # when True, a byte column == its UTF-16 column (callee-column fast path)
    u16_cache: dict[int, tuple[list[int], list[int]]] = {}  # line-start byte -> (non-ASCII boundaries, deltas)
    rf = RawFile(
        path=path_label,
        dialect=dialect_for(path_label),
        is_declaration=is_declaration(path_label),
        has_error=tree.root_node.has_error,  # broken/mid-edit code -> resync preserves last-good
    )

    def txt(node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""

    def lines(node) -> tuple[int, int]:
        # tree-sitter points are 0-based (row, col); expose 1-based inclusive line numbers.
        return node.start_point[0] + 1, node.end_point[0] + 1

    def field(node, name):
        return node.child_by_field_name(name) if node is not None else None

    def doc_for(inner, outer=None) -> str:
        """The leading doc comment of a declaration, cleaned. A comment (incl. JSDoc `/** */`,
        one block comment node) is a *preceding sibling* of the declaration -- but when the decl
        is wrapped (`export class ...`, `export const f = () => ...`) the comment sits above the
        OUTER `export_statement`, not the inner node, so fall back to it."""
        doc = leading_comment(inner, source)
        if not doc and outer is not None and outer is not inner:
            doc = leading_comment(outer, source)
        return doc

    def anon_types(node) -> set[str]:
        """The `.type` of every child (named or keyword) -- lets us detect the modifier tokens
        (readonly/static/abstract/get/set/?) that the grammar exposes as anonymous children."""
        return {c.type for c in node.children}

    def accessibility(node) -> str:
        for c in node.children:
            if c.type == "accessibility_modifier":
                return txt(c)
        return "public"

    def collect_type_refs(node) -> list[str]:
        """Every bare `type_identifier` name mentioned under a type node (annotation / alias
        value / heritage) -- predefined types (string/number/void/...) are a different node
        kind and so are naturally excluded. Generic params like `T` are collected too but get
        filtered downstream, where only names matching a project declaration become edges."""
        if node is None:
            return []
        out: list[str] = []
        seen: set[str] = set()
        stack = [node]
        while stack:
            n = stack.pop()
            if n.type == "type_identifier":
                name = txt(n)
                if name and name not in seen:
                    seen.add(name)
                    out.append(name)
            stack.extend(n.children)
        return out

    def annotation(type_annotation_node) -> tuple[str, list[str]]:
        """(text as written without the leading ':', bare type refs) for a `type_annotation`."""
        if type_annotation_node is None:
            return "", []
        raw = txt(type_annotation_node).lstrip()
        if raw.startswith(":"):
            raw = raw[1:]
        return " ".join(raw.split()), collect_type_refs(type_annotation_node)

    def simple_type_name(node) -> str | None:
        """The bare name a heritage node denotes: `Base` for `Base`, `(Base)` or `Base<T>`. None for anything
        else -- a qualified `mod.Base` / `Base.Nested` or a mixin call `Mixin(Base)`: resolution matches a
        bare name in this file, its imports or the project, and the qualifier's (or the inner) name would
        link the wrong type. No edge rather than a wrong one."""
        if node is None:
            return None
        if node.type in ("type_identifier", "identifier"):
            return txt(node)
        if node.type == "generic_type":
            return simple_type_name(field(node, "name"))
        if node.type == "parenthesized_expression":  # `extends (Base)` is still the bare `Base`
            inner = [c for c in node.named_children if c.type != "comment"]
            return simple_type_name(inner[0]) if len(inner) == 1 else None
        return None

    def _first_type_identifier(node) -> str | None:
        stack = [node]
        while stack:
            n = stack.pop(0)
            if n.type in ("type_identifier", "identifier"):
                return txt(n)
            stack.extend(n.children)
        return None

    def type_param_names(type_parameters_node) -> list[str]:
        if type_parameters_node is None:
            return []
        names = []
        for c in type_parameters_node.children:
            if c.type == "type_parameter":
                nm = field(c, "name")
                if nm is not None:
                    names.append(txt(nm))
        return names

    def _param_name(pattern) -> tuple[str, bool]:
        """(name, is_rest) for a parameter pattern; "" for a destructuring pattern (no simple
        name, but the positional slot is still recorded)."""
        if pattern is None:
            return "", False
        if pattern.type == "rest_pattern":
            return _first_type_identifier(pattern) or "", True
        if pattern.type == "identifier":
            return txt(pattern), False
        return "", False  # object_pattern / array_pattern

    def parameters(formal_parameters_node) -> list[RawParameter]:
        out: list[RawParameter] = []
        if formal_parameters_node is None:
            return out
        pos = 0
        for p in formal_parameters_node.children:
            if p.type not in ("required_parameter", "optional_parameter"):
                continue  # skips '(', ')', ','
            name, is_rest = _param_name(field(p, "pattern"))
            t_text, t_refs = annotation(field(p, "type"))
            optional = p.type == "optional_parameter" or field(p, "value") is not None
            out.append(
                RawParameter(
                    name=name, type=t_text, position=pos, optional=optional,
                    is_rest=is_rest, type_refs=t_refs,
                )
            )
            pos += 1
        return out

    def _callee(fn) -> tuple[str | None, str | None]:
        if fn is None:
            return None, None
        if fn.type == "identifier":
            return txt(fn), None
        if fn.type == "super":  # `super(...)`: the base class's constructor (resolution maps "super" to it)
            return "constructor", "super"
        if fn.type == "member_expression":
            prop = field(fn, "property")
            obj = field(fn, "object")
            recv = None
            if obj is not None and obj.type in ("this", "super"):
                recv = obj.type
            elif obj is not None and obj.type == "identifier":
                recv = txt(obj)
            return (txt(prop) if prop is not None else None), recv
        return None, None

    def _callee_node(fn):
        """The callee IDENTIFIER node SCIP anchors a call occurrence to: the `method` property of an
        `obj.method()`, else the callee itself (a bare `foo()` / `alias()`)."""
        if fn is not None and fn.type == "member_expression":
            prop = field(fn, "property")
            if prop is not None:
                return prop
        return fn

    def _callee_line(fn) -> int:
        """1-based line of the callee identifier -- for a multi-line `obj\n  .method()` that's the `method`
        line, so the deep pass's line-precise gate matches SCIP's occurrence line."""
        node = _callee_node(fn)
        return node.start_point[0] + 1 if node is not None else 0

    def _callee_col(fn) -> int:
        """0-based UTF-16 column of the callee identifier. scip-typescript emits occurrence columns in UTF-16
        code units (the TS/JS string unit), so the deep pass records call-site columns in the SAME encoding to
        compare directly against `Occurrence.start_char` (no conversion in the resolver). tree-sitter reports a
        BYTE column; for an all-ASCII file (the common case, incl. minified JS) that already IS the UTF-16
        column. Only a file containing non-ASCII pays a conversion, and that is cached PER LINE (storing just
        the non-ASCII boundaries), so many calls on one long minified line stay linear instead of each
        rescanning its prefix."""
        node = _callee_node(fn)
        if node is None:
            return 0
        byte_col = node.start_point[1]
        if byte_col == 0 or source_is_ascii:
            return byte_col  # all-ASCII file: byte column == UTF-16 column
        line_start = node.start_byte - byte_col
        entry = u16_cache.get(line_start)
        if entry is None:
            # Build once per line: (byte offset after each non-ASCII char, cumulative utf8-bytes-minus-utf16-
            # units delta). Then utf16_col(b) = b - delta_before(b) via bisect -- O(log k), k = non-ASCII chars.
            line_end = source.find(b"\n", line_start)
            line = source[line_start : len(source) if line_end == -1 else line_end].decode("utf-8", "replace")
            bounds: list[int] = []
            cum: list[int] = []
            b = delta = 0
            for ch in line:
                blen = len(ch.encode("utf-8"))
                if blen > 1:  # non-ASCII: 1 UTF-16 unit (BMP) or 2 (astral); ASCII (blen 1) adds no delta
                    delta += blen - (2 if ord(ch) > 0xFFFF else 1)
                    bounds.append(b + blen)
                    cum.append(delta)
                b += blen
            entry = (bounds, cum)
            u16_cache[line_start] = entry
        bounds, cum = entry
        i = bisect_right(bounds, byte_col)
        return byte_col - (cum[i - 1] if i else 0)

    def _route_text(node) -> str:
        """URL text of a string / template-string arg, with `${...}` interpolations rendered as
        `{param}` so a templated URL matches an endpoint route template (`api/x/${id}` -> api/x/{param})."""
        if node.type == "template_string":
            parts = []
            for c in node.children:
                if c.type == "string_fragment":
                    parts.append(txt(c))
                elif c.type == "template_substitution":
                    parts.append("{param}")
            return "".join(parts)
        return _string_literal(node)

    def _http_request(call_node, name: str) -> tuple[str | None, str | None]:
        """(url, method) for an HTTP-client call -- best-effort, only invoked when the callee is
        a known HTTP idiom. url = first string arg or an object arg's `url:`; method = the call's
        verb (get/post/…) or an object arg's `method:`/`type:`; (None, None) if no url is found."""
        args = field(call_node, "arguments")
        if args is None:
            return None, None
        method = _HTTP_VERB_TO_METHOD.get(name.lower())
        url = None
        for a in args.children:
            if a.type in (",", "(", ")"):
                continue
            if url is None and a.type in ("string", "template_string"):
                url = _route_text(a)
            elif a.type == "object":
                for prop in a.children:
                    if prop.type != "pair":
                        continue
                    key = txt(field(prop, "key")).strip("\"'`")
                    val = field(prop, "value")
                    if val is None or val.type not in ("string", "template_string"):
                        continue
                    if key == "url" and url is None:
                        url = _route_text(val)
                    elif key in ("method", "type") and method is None:
                        method = _string_literal(val).upper()
        return (url or None), method

    def _callable_ref_name(node) -> str | None:
        """Simple name of a callable REFERENCE value: `fn` -> 'fn'; `a.b.Handler` -> 'Handler';
        `X.Handler.bind(this)` -> 'Handler'; `handler as Handler` / `(handler)` / `handler!` -> 'handler'
        (TS wrappers). Anonymous arrow/function -> None. Note `.call(...)`/`.apply(...)` INVOKE the callable
        (the value is its return, e.g. a factory result), so they are NOT bound references and stay None."""
        while node is not None and node.type in _TRANSPARENT_CALLEES:  # `h as T`, `(h)`, `h!`, `<T>h`
            node = next((c for c in node.named_children if c.type in _CALLEE_EXPR_NODES), None)
        if node is not None and node.type == "call_expression":  # unwrap `handler.bind(this)` only
            callee = field(node, "function")
            if (callee is not None and callee.type == "member_expression"
                    and txt(field(callee, "property")) == "bind"):
                node = field(callee, "object")
            else:
                return None
        if node is None:
            return None
        if node.type == "identifier":
            return txt(node)
        if node.type == "member_expression":
            prop = field(node, "property")
            return txt(prop) if prop is not None else None
        return None  # arrow_function / function_expression (anonymous) / anything else

    def _unwrap_arg(node):
        """Peel TS transparent wrappers off a positional arg so the object gate and the descriptor see
        through them: `({m: fn})` -> the object; `pkg.Foo.service as any` -> the member expression. The
        value is the first named child (skipping any leading comment), except `<T>x` (type_assertion)
        where it is the last."""
        while node is not None and node.type in _TRANSPARENT_CALLEES:
            kids = [c for c in node.named_children if c.type != "comment"]
            if not kids:
                return None
            node = kids[-1] if node.type == "type_assertion" else kids[0]
        return node

    def _handler_args(call_node) -> tuple[list, str | None]:
        """Handlers REGISTERED by a call that passes an object-literal of callables -- the gRPC
        `server.addService(desc, {method: fn})` shape (and config objects with callback values).
        Returns `([(binding, handler_name)], register-target text)`, where the target is the first
        argument that is neither the handler object nor an inline function -- the gRPC service descriptor
        (`pkg.Foo.service`), an HTTP route, an event name. Named callables only; the gate (an object arg
        must be present) keeps the arg walk off the hot path of ordinary calls."""
        args = field(call_node, "arguments")
        if args is None:
            return [], None
        pos = [u for a in args.children
               if a.type not in (",", "(", ")", "comment") and (u := _unwrap_arg(a)) is not None]
        if not any(a.type == "object" for a in pos):
            return [], None
        bindings: dict[str, str] = {}
        order: list[str] = []
        target = None
        for a in pos:
            if a.type == "object":
                # Resolve each key to its LAST value within this object (JS semantics). The last value is
                # tracked even when it has no callable name (an anonymous `() => {}` or a factory call), so a
                # duplicate that shadows a named handler with a non-nameable one correctly links NOTHING.
                last: dict[str, str | None] = {}
                seq: list[str] = []
                for prop in a.children:
                    if prop.type == "spread_element":
                        # `{...other}` can inject or overwrite ANY key, so every key declared BEFORE it is
                        # now uncertain -> drop them. Keys declared AFTER the spread still win, so they are
                        # recorded normally below (another spread would drop them again).
                        last.clear()
                        seq.clear()
                        continue
                    key = val = None
                    if prop.type == "pair":
                        key = txt(field(prop, "key")).strip("\"'`")
                        val = _callable_ref_name(field(prop, "value"))  # None if anonymous / not a reference
                    elif prop.type in ("shorthand_property_identifier", "shorthand_property_identifier_pattern"):
                        key = txt(prop) or None
                        val = key
                    if key:
                        if key not in last:
                            seq.append(key)
                        last[key] = val  # last occurrence wins, even when it is None
                for key in seq:
                    if last[key]:
                        if key not in bindings:
                            order.append(key)
                        bindings[key] = last[key]
                    elif key in bindings:  # a later object re-declared the key with a non-nameable value
                        del bindings[key]
                        order.remove(key)
            elif target is None and a.type not in ("arrow_function", "function_expression"):
                target = txt(a)  # skip a leading inline callable; the descriptor is the first non-callable arg
        return [(k, bindings[k]) for k in order], (target or None)

    http_client_vars: set[str] = set()

    def _configured_client_var(n) -> None:
        """Note a name bound to a configured HTTP client -- `const api = axios.create(...)` -- so a later
        `api.get(...)` counts as HTTP. Precise (only axios.create), so no false positive on any x.get()."""
        name_node, value = field(n, "name"), field(n, "value")
        if (name_node is not None and name_node.type == "identifier"
                and value is not None and value.type == "call_expression"):
            callee = field(value, "function")
            if (callee is not None and callee.type == "member_expression"
                    and txt(field(callee, "object")) == "axios"
                    and txt(field(callee, "property")) == "create"):
                http_client_vars.add(txt(name_node))

    scopes = FileScopes(tree, txt, _configured_client_var)
    rf.names = scopes.module_names
    # Node reads a file with one of these suffixes as a module, whatever is in it
    rf.is_script = scopes.is_script and not path_label.endswith((".mjs", ".cjs", ".mts", ".cts"))

    def scope_at(node):
        """The scope `node` is in (see scopes.FileScopes)."""
        outer, p = [], node.parent
        while p is not None:
            if p.type in SCOPE_NODES:
                outer.append(p)
            p = p.parent
        scope = None
        for n in reversed(outer):
            scope = scopes.enter(n, scope)
        return scope

    def _arg_count(call_node) -> int | None:
        """How many arguments a call passes; None when a spread or a template string hides it."""
        args = field(call_node, "arguments")
        if args is None:
            return 0  # `new Foo`
        if args.type != "arguments" or any(a.type == "spread_element" for a in args.children):
            return None
        return sum(1 for a in args.named_children if a.type != "comment")

    def _rebinds_super(n, body) -> bool:
        """True if `super` at call `n` belongs to a class or object method nested inside `body` (a
        `class Inner extends Other { constructor() { super() } }` declared in an outer method): resolution
        maps "super" to the OUTER class's base, so such a call would get a wrong edge."""
        p = n.parent
        while p is not None and p != body:
            if p.type in ("class_body", "method_definition"):
                return True
            p = p.parent
        return False

    def collect_calls(body, prune=None) -> list:
        if body is None:
            return []
        out: list = []
        seen: set = set()
        # Start from the body node itself, not its children: an expression-bodied arrow
        # (`() => make(s)`) has the call_expression *as* the body, so descending straight into
        # children would skip the outermost call.
        scope = outer = scope_at(body)
        stack: list = [body]  # nodes, and (scope,) where the subtree of one that opened a scope ends
        while stack:
            n = stack.pop()
            if type(n) is tuple:
                scope = n[0]
                continue
            if prune is not None and prune(n):
                continue  # a subtree whose calls belong to another scope (a method body, a nested decl)
            node_type = n.type
            if node_type in ("call_expression", "new_expression"):
                is_new = node_type == "new_expression"
                callee = field(n, "constructor" if is_new else "function")
                # Unwrap callee wrappers that are transparent to the call target, so the call site is
                # recorded (and SCIP's occurrence, anchored at the inner identifier, matches): `(b.run)()`,
                # `b.run!()`, `(f as T)()`, `(f satisfies T)()`, `(<T>f)()` (incl. nesting). Pick the
                # expression child (not a type argument, which may come first in `as`/`<T>` forms).
                while callee is not None and callee.type in _TRANSPARENT_CALLEES:
                    callee = next((c for c in callee.named_children if c.type in _CALLEE_EXPR_NODES), None)
                nm, recv = _callee(callee)
                if recv == "super" and _rebinds_super(n, body):
                    nm = None  # a nested class's / object method's `super`: not this callable's base class
                if nm:
                    line = _callee_line(callee)
                    col = _callee_col(callee)
                    # Dedup by (line, col) too: the deep pass's call-site gate needs EVERY site's position, so
                    # `x.run()` on two lines -- or two same-name calls on ONE line (`a.run(); b.run()`) -- must
                    # each be kept (a name-only key would drop the second). Same position is still one call.
                    key = (nm, recv, is_new, line, col)
                    if key not in seen:
                        seen.add(key)
                        http_url = http_method = None
                        if not is_new and _is_http_idiom(nm, recv, http_client_vars):  # gate the arg walk (perf)
                            http_url, http_method = _http_request(n, nm)
                        handler_args, register_target = ([], None) if is_new else _handler_args(n)
                        bound = scopes.lookup(scope, recv or nm)
                        out.append(RawCall(name=nm, receiver=recv, is_new=is_new, http_url=http_url,
                                           http_method=http_method, line=line, col=col,
                                           member_callee=callee is not None and callee.type == "member_expression",
                                           handler_args=handler_args, register_target=register_target,
                                           arg_count=_arg_count(n), bound=bound,
                                           receiver_rebound=recv is not None and bound == LOCAL
                                           and scopes.is_inner(scope, outer, recv)))
            elif node_type in _JSX_ELEMENTS:
                tag = field(n, "name")
                if _is_component_tag(tag):
                    nm, recv = _callee(tag)
                    if tag.type == "member_expression" and recv is None:
                        recv = txt(field(tag, "object"))  # `<A.B.C>`: still a member tag, never bare
                    out.append(RawCall(name=nm, receiver=recv, line=_callee_line(tag), col=_callee_col(tag),
                                       is_jsx=True, bound=scopes.lookup(scope, recv or nm)))
            elif node_type in SCOPE_NODES:
                stack.append((scope,))
                scope = scopes.enter(n, scope)
            stack.extend(n.named_children)
        return out

    def _is_component_tag(tag) -> bool:
        """React's rule for a JSX tag: a lowercase identifier (`div`, `my-el`) is an intrinsic host element,
        anything else names a component -- a capitalized identifier or a member expression (`<Tabs.Panel>`,
        `<this.Slot>`). Namespaced tags (`<svg:rect>`) and fragments (no name) are never components."""
        if tag is None:
            return False
        if tag.type == "identifier":
            first = txt(tag)[:1]
            return bool(first) and not ("a" <= first <= "z")
        return tag.type == "member_expression"

    def _module_prune(n) -> bool:
        """Subtrees `collect_calls` must not descend into when gathering module-scope calls -- their calls
        belong to another scope, not the Module (CodeRabbit #854):
          * a named/generator function DECLARATION anywhere (even nested in a block) -- hoisted, defined but
            not run at module load; its body is owned by its own Function node;
          * a class/object METHOD body (`method_definition` -> `statement_block`) -- owned by its Method node,
            and run on call, not at definition. Its computed NAME (`[key()]() {}`) is NOT pruned: that key
            expression evaluates when the class is defined, so its calls stay module-scope;
          * a class FIELD value (`public_field_definition` value) -- an instance field runs per construction,
            not at module load, so its initializer/arrow is not a module call. The field NAME is not pruned.
        Anonymous callbacks (`describe(() => ...)`) and IIFEs are expressions, not declarations, so they are
        walked normally -- their calls ARE module-scope."""
        if n.type in _FUNC_DECLS:
            return True
        p = n.parent
        if p is None:
            return False
        # A CLASS method body only (parent chain method_definition -> class_body); an object-literal method
        # body is left walked, so its calls stay module-scope exactly as before this change.
        if (n.type == "statement_block" and p.type == "method_definition"
                and p.parent is not None and p.parent.type == "class_body"):
            return True
        if p.type == "public_field_definition":
            val = field(p, "value")
            return val is not None and n.start_byte == val.start_byte and n.end_byte == val.end_byte
        # A `const f = () => ...` directly inside a namespace body is a Function (see _namespace_members), so
        # its body is owned by that Function, as for a top-level one.
        if n.type in _FUNC_VALUE_KINDS and p.type == "variable_declarator" and _in_namespace_body(p.parent):
            return True
        return False

    def module_scope_calls() -> list:
        """Call sites in module-scope code (see RawFile.module_calls). Declared callables own their bodies'
        calls, so a function declaration and a `const f = () => ...` value are skipped; a re-export and an
        import carry no calls.

        A class is NOT skipped wholesale: its `extends`/heritage (and any decorator or computed member name)
        runs when the module defines the class, so those calls belong to the Module (`class Page extends
        makeBase() {}` -> Module CALLS makeBase). `_module_prune` keeps the body's method/field contents out
        (owned by their Method nodes / run on use) while letting those definition-time expressions through,
        and also excludes nested function declarations (CodeRabbit #854)."""
        out: list = []
        for child in tree.root_node.children:
            node = child
            if child.type == "export_statement":
                if field(child, "source") is not None:
                    continue
                node = field(child, "declaration") or field(child, "value")
                if node is None:
                    continue
            # Skip a function declaration / import wholesale; a class declaration falls through so its
            # heritage (and computed member names) are collected while `_module_prune` excludes the bodies.
            if node.type in _CALL_OWNING_DECLS and node.type not in _CLASS_DECLS:
                continue
            if node.type in _LEXICAL:
                for d in node.children:
                    value = field(d, "value") if d.type == "variable_declarator" else None
                    if value is not None and value.type not in _FUNC_VALUE_KINDS:
                        out.extend(collect_calls(value, _module_prune))  # a `= class {...}` value too
                continue
            out.extend(collect_calls(node, _module_prune))
        return out

    def method_from(node) -> RawMethod:
        """From a `method_definition` (class) or `method_signature` (interface)."""
        name = txt(field(node, "name"))
        types = anon_types(node)
        if name == "constructor":
            kind = "CONSTRUCTOR"
        elif "get" in types:
            kind = "GETTER"
        elif "set" in types:
            kind = "SETTER"
        else:
            kind = "METHOD"
        ret_text, ret_refs = annotation(field(node, "return_type"))
        body = field(node, "body")
        ls, le = lines(node)
        return RawMethod(
            name=name, kind=kind, accessibility=accessibility(node),
            is_static="static" in types, is_abstract="abstract" in types,
            is_async="async" in types, params=parameters(field(node, "parameters")),
            return_type=ret_text, return_type_refs=ret_refs,
            calls=collect_calls(body), source=txt(node), doc=doc_for(node),
            line_start=ls, line_end=le,
        )

    def property_from(node) -> RawProperty:
        """From a `public_field_definition` (class) or `property_signature` (interface)."""
        types = anon_types(node)
        t_text, t_refs = annotation(field(node, "type"))
        return RawProperty(
            name=txt(field(node, "name")), type=t_text, type_refs=t_refs,
            accessibility=accessibility(node), is_static="static" in types,
            is_readonly="readonly" in types, is_optional="?" in types,
        )

    def property_from_param(param_node) -> RawProperty:
        """A TS "parameter property": `constructor(private readonly store: Store)` declares a
        class field as a side effect of the parameter."""
        name, _ = _param_name(field(param_node, "pattern"))
        t_text, t_refs = annotation(field(param_node, "type"))
        types = anon_types(param_node)
        return RawProperty(
            name=name, type=t_text, type_refs=t_refs, accessibility=accessibility(param_node),
            is_readonly="readonly" in types, is_optional=param_node.type == "optional_parameter",
        )

    def _param_is_property(param_node) -> bool:
        return any(c.type in ("accessibility_modifier", "readonly") for c in param_node.children)

    def class_from(node, exported: bool, doc: str = "") -> RawClass:
        types = anon_types(node)
        extends: list[str] = []
        implements: list[str] = []
        for h in node.children:
            if h.type != "class_heritage":
                continue
            for clause in h.children:
                if clause.type == "extends_clause":
                    nm = simple_type_name(field(clause, "value"))
                    if nm:
                        extends.append(nm)
                elif clause.type == "implements_clause":
                    for it in clause.children:
                        if it.type in ("type_identifier", "generic_type"):
                            nm = simple_type_name(it)
                            if nm:
                                implements.append(nm)
        methods: list[RawMethod] = []
        properties: list[RawProperty] = []
        body = field(node, "body")
        if body is not None:
            for m in body.children:
                if m.type == "method_definition":
                    meth = method_from(m)
                    methods.append(meth)
                    if meth.kind == "CONSTRUCTOR":
                        fp = field(m, "parameters")
                        if fp is not None:
                            properties.extend(
                                property_from_param(pn)
                                for pn in fp.children
                                if pn.type in ("required_parameter", "optional_parameter")
                                and _param_is_property(pn)
                            )
                elif m.type == "public_field_definition":
                    properties.append(property_from(m))
        ls, le = lines(node)
        return RawClass(
            name=txt(field(node, "name")),
            is_abstract=node.type == "abstract_class_declaration" or "abstract" in types,
            is_exported=exported, type_parameters=type_param_names(field(node, "type_parameters")),
            extends=extends, implements=implements, methods=methods, properties=properties,
            source=txt(node), doc=doc, line_start=ls, line_end=le,
        )

    def interface_from(node, exported: bool, doc: str = "") -> RawInterface:
        extends: list[str] = []
        for c in node.children:
            if c.type == "extends_type_clause":
                for it in c.children:
                    if it.type in ("type_identifier", "generic_type"):
                        nm = simple_type_name(it)
                        if nm:
                            extends.append(nm)
        methods: list[RawMethod] = []
        properties: list[RawProperty] = []
        body = field(node, "body")
        if body is not None:
            for m in body.children:
                if m.type == "method_signature":
                    methods.append(method_from(m))
                elif m.type == "property_signature":
                    properties.append(property_from(m))
        ls, le = lines(node)
        return RawInterface(
            name=txt(field(node, "name")), is_exported=exported,
            type_parameters=type_param_names(field(node, "type_parameters")),
            extends=extends, methods=methods, properties=properties,
            source=txt(node), doc=doc, line_start=ls, line_end=le,
        )

    def enum_from(node, exported: bool, doc: str = "") -> RawEnum:
        members: list[str] = []
        body = field(node, "body")
        if body is not None:
            for e in body.children:
                if e.type == "property_identifier":
                    members.append(txt(e))
                elif e.type == "enum_assignment":
                    members.append(txt(field(e, "name")))
        ls, le = lines(node)
        return RawEnum(
            name=txt(field(node, "name")), is_const="const" in anon_types(node),
            is_exported=exported, members=members, source=txt(node), doc=doc,
            line_start=ls, line_end=le,
        )

    def type_alias_from(node, exported: bool, doc: str = "") -> RawTypeAlias:
        value = field(node, "value")
        ls, le = lines(node)
        return RawTypeAlias(
            name=txt(field(node, "name")), value=" ".join(txt(value).split()),
            is_exported=exported, type_refs=collect_type_refs(value),
            source=txt(node), doc=doc, line_start=ls, line_end=le,
        )

    def function_from(node, exported: bool, kind: str, name: str, doc: str = "") -> RawFunction:
        ret_text, ret_refs = annotation(field(node, "return_type"))
        body = field(node, "body")
        ls, le = lines(node)
        return RawFunction(
            name=name, kind=kind, is_exported=exported, is_async="async" in anon_types(node),
            params=parameters(field(node, "parameters")), return_type=ret_text,
            return_type_refs=ret_refs, calls=collect_calls(body), source=txt(node),
            doc=doc, line_start=ls, line_end=le,
        )

    def _string_literal(node) -> str:
        """The specifier text of a `string` node, quotes stripped."""
        if node is None:
            return ""
        for c in node.children:
            if c.type == "string_fragment":
                return txt(c)
        return txt(node).strip("\"'`")

    def import_from(node) -> RawImport | None:
        src = _string_literal(field(node, "source"))
        if not src:
            return None
        clause = next((c for c in node.children if c.type == "import_clause"), None)
        if clause is None:
            return RawImport(module=src, kind="side_effect", line_start=lines(node)[0])
        names: list[str] = []
        kind = "named"
        renamed: dict[str, str] = {}
        for c in clause.children:
            if c.type == "identifier":  # default import
                kind = "default" if not names else kind
                names.append(txt(c))
            elif c.type == "namespace_import":
                kind = "namespace"
                names.append(_first_type_identifier(c) or "")
            elif c.type == "named_imports":
                for spec in c.children:
                    if spec.type == "import_specifier":
                        alias = field(spec, "alias")
                        names.append(txt(alias) if alias is not None else txt(field(spec, "name")))
                        if alias is not None:
                            renamed[txt(alias)] = txt(field(spec, "name"))
        return RawImport(module=src, kind=kind, names=names, line_start=lines(node)[0], renamed=renamed)

    def reexport_from(node) -> RawImport | None:
        """`export { A } from "m"` / `export * from "m"` -- a Module->Module dependency."""
        src = _string_literal(field(node, "source"))
        if not src:
            return None
        names: list[str] = ["*"]
        clause = next((c for c in node.children if c.type == "export_clause"), None)
        if clause is not None:
            names = []
            for spec in clause.children:
                if spec.type == "export_specifier":
                    alias = field(spec, "alias")
                    names.append(txt(alias) if alias is not None else txt(field(spec, "name")))
        return RawImport(module=src, kind="reexport", names=names, line_start=lines(node)[0])

    def dispatch_declaration(decl, exported: bool, outer=None, ns: str = "") -> None:
        # A comment above `export class X` / `export const f = ...` attaches to the OUTER
        # export_statement, so `outer` (the wrapper, or None when the decl is bare) is consulted.
        # `ns` is the enclosing namespace path ("" at top level), stamped on what this declares.
        doc = doc_for(decl, outer)
        made = None
        if decl.type in _CLASS_DECLS:
            made = class_from(decl, exported, doc)
            rf.classes.append(made)
        elif decl.type == "interface_declaration":
            made = interface_from(decl, exported, doc)
            rf.interfaces.append(made)
        elif decl.type == "enum_declaration":
            made = enum_from(decl, exported, doc)
            rf.enums.append(made)
        elif decl.type == "type_alias_declaration":
            made = type_alias_from(decl, exported, doc)
            rf.type_aliases.append(made)
        elif decl.type == "function_declaration":
            name = txt(field(decl, "name"))
            if name:
                made = function_from(decl, exported, "FUNCTION", name, doc)
                rf.functions.append(made)
        elif decl.type in _LEXICAL:
            _lexical_functions(decl, exported, doc, ns)
        elif _is_namespace(decl):
            _namespace_members(_is_namespace(decl), ns)
        if made is not None:
            made.namespace = ns

    def _namespace_members(ns_node, outer_ns: str) -> None:
        """The declarations inside a `namespace N { ... }` / `module N { ... }` body, extracted like top-level
        ones (`export namespace Event { export function any() }` -> Function `any`), nested namespaces
        included. `name` stays simple -- what SCIP's definition join matches on; the namespace path
        (`Event`, `A.B` for `namespace A.B {}` or a nested one) is kept on `namespace` and keys the id."""
        body = field(ns_node, "body")
        if body is None:
            return
        ns = ".".join(p for p in (outer_ns, txt(field(ns_node, "name"))) if p)
        for child in body.named_children:
            if child.type == "export_statement":
                decl = field(child, "declaration")
                if decl is not None:
                    dispatch_declaration(decl, exported=True, outer=child, ns=ns)
            else:
                dispatch_declaration(child, exported=False, ns=ns)

    def _lexical_functions(decl, exported: bool, doc: str = "", ns: str = "") -> None:
        """`const f = () => ...` / `const g = function () {}` -> a module-level Function. Plain
        value bindings (`const x = 42`) are deferred (no Variable node in v1). The doc comment
        sits above the `lexical_declaration` (or its export wrapper), never the arrow/function
        value node, so it is threaded in from `dispatch_declaration`."""
        for d in decl.children:
            if d.type != "variable_declarator":
                continue
            value = field(d, "value")
            if value is not None and value.type in _FUNC_VALUE_KINDS:
                name_node = field(d, "name")
                name = txt(name_node)
                if name:
                    fn = function_from(value, exported, _FUNC_VALUE_KINDS[value.type], name, doc)
                    fn.namespace = ns
                    fn.name_line = lines(name_node)[0]
                    keyword = decl.children[0].type if decl.children else ""
                    fn.declaration = keyword if keyword in ("const", "let", "var") else ""
                    rf.functions.append(fn)

    for child in tree.root_node.children:
        if child.type == "import_statement":
            imp = import_from(child)
            if imp is not None:
                rf.imports.append(imp)
        elif child.type == "export_statement":
            decl = field(child, "declaration")
            if decl is not None:
                dispatch_declaration(decl, exported=True, outer=child)
            elif field(child, "source") is not None:  # re-export
                imp = reexport_from(child)
                if imp is not None:
                    rf.imports.append(imp)
        else:
            dispatch_declaration(child, exported=False)

    rf.module_calls = module_scope_calls()
    return rf
