"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared
state -- safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned,
no tree-sitter node crosses the boundary). parse_source(source, path_label) holds the logic and
takes raw bytes, so a git blob can be parsed without touching disk.

Every node type / field name below was confirmed empirically against tree-sitter-go 0.25.0
(see the package's grammar probe), not assumed:

- top level (`source_file` children): `package_clause` (child `package_identifier`),
  `import_declaration` (-> `import_spec_list` -> `import_spec`, or a single `import_spec`),
  `const_declaration` (-> `const_spec`), `var_declaration` (-> `var_spec`, or `var_spec_list` ->
  `var_spec`: one or more `name` identifiers, optional field `type`, optional field `value`),
  `type_declaration`, and `function_declaration` / `method_declaration`.
- `import_spec`: field `path` (interpreted_string_literal, quotes stripped) + optional field
  `name` (package_identifier alias).
- `type_declaration` children: `type_spec` (field `name` type_identifier, optional field
  `type_parameters` = type_parameter_list, field `type` = struct_type|interface_type|other) and
  `type_alias` (`type X = Y`: type_identifier + `=` + aliased type).
- `struct_type` -> `field_declaration_list` -> `field_declaration`: a NAMED field has one or more
  `field_identifier` children + a `type`; an EMBEDDED/anonymous field has NO field_identifier
  (just a type, possibly under `pointer_type` / a `qualified_type`).
- `interface_type` children: `method_elem` (field `field` name = field_identifier, `parameters`
  = parameter_list, `result`) and `type_elem` (an embedded interface / type constraint).
- `function_declaration`: fields `name` (identifier), `parameters` (parameter_list), `result`
  (a type node or a parameter_list for multiple returns), `body` (block).
- `method_declaration`: as above plus field `receiver` (parameter_list holding one
  parameter_declaration: name identifier + type, the type possibly `pointer_type` ->
  `generic_type` -> type_identifier).
- `parameter_declaration`: one or more `identifier` names sharing a `type` (`a, b int`);
  `variadic_parameter_declaration` for `nums ...int`.
- calls: `call_expression` field `function` = `identifier` (bare `foo()`; `new`/builtins handled
  specially) or `selector_expression` (fields `operand`, `field`) for `x.foo()`; construction is
  `composite_literal` (field `type`) and `new(T)`.
"""

from __future__ import annotations

import re

from functools import partial
from pathlib import Path

from auryn.core.docstrings import leading_comment
from auryn.ingestors.go.grammar import new_parser
from auryn.ingestors.go.raw_model import (
    RawCall,
    RawConst,
    RawField,
    RawFile,
    RawFunction,
    RawImport,
    RawParameter,
    RawReceiver,
    RawRoute,
    RawType,
    RawTypeMethod,
    RawVar,
)

# Go predeclared type names / literals that never name a project type (dropped from type_refs).
_BUILTIN_TYPES = frozenset(
    {
        "bool", "byte", "rune", "string", "error", "uintptr", "any", "comparable",
        "int", "int8", "int16", "int32", "int64",
        "uint", "uint8", "uint16", "uint32", "uint64",
        "float32", "float64", "complex64", "complex128",
        "true", "false", "nil", "iota",
    }
)
# Builtin functions -- a bare call to one of these is never a project function (no CALLS edge).
# `new` is handled before this check (it is a construction site, not a call).
_BUILTIN_FUNCS = frozenset(
    {
        "append", "cap", "clear", "close", "complex", "copy", "delete", "imag", "len",
        "make", "max", "min", "new", "panic", "print", "println", "real", "recover",
    }
)

# ADR 0006 HTTP seam. Verb-named router registrations across the common Go routers (gin `GET`,
# chi/echo `Get`, gorilla `HandleFunc(...).Methods(...)`) -- matched case-insensitively on the
# selector field. `http.Get/Post/...` client funcs whose NAME is the verb.
_HTTP_VERBS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_HTTP_CLIENT_VERBS = {"Get": "GET", "Post": "POST", "Head": "HEAD", "PostForm": "POST"}
_HTTP_HANDLE = frozenset({"HandleFunc", "Handle"})  # net/http & mux: verb unspecified -> "ANY"


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    tree = new_parser().parse(source)
    rf = RawFile(path=path_label)
    # every character but letters and digits written as `_XX` (its code): `a-b.go` and `a_b.go` stay apart
    file_stem = re.sub(r"[^A-Za-z0-9]", lambda m: "_%02x" % ord(m.group(0)),
                       path_label.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".go"))
    blank_count = 0  # the blank `_` vars' function literals, numbered through the file

    def txt(node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""

    def lines(node) -> tuple[int, int]:
        return node.start_point[0] + 1, node.end_point[0] + 1

    def fieldn(node, name):
        return node.child_by_field_name(name) if node is not None else None

    def type_text(node) -> str:
        return " ".join(txt(node).split()) if node is not None else ""

    def type_refs(node) -> list[str]:
        """Project-type reference names a type expression mentions: every `type_identifier` (as
        "Name") and every `qualified_type` (as "pkg.Name"), skipping predeclared builtins. Reads
        the AST -- not the text -- so a `parameter_list` result with *named* returns
        (`(n int, err error)`) contributes only the type identifiers, never the value names."""
        if node is None:
            return []
        out: list[str] = []
        stack = [node]
        while stack:
            n = stack.pop()
            if n.type == "qualified_type":
                pkg = next((c for c in n.children if c.type == "package_identifier"), None)
                name = next((c for c in n.children if c.type == "type_identifier"), None)
                if pkg is not None and name is not None:
                    out.append(f"{txt(pkg)}.{txt(name)}")
                continue  # don't descend: its inner type_identifier is the qualified name
            if n.type == "type_identifier":
                name = txt(n)
                if name not in _BUILTIN_TYPES:
                    out.append(name)
                continue
            stack.extend(n.children)
        return out

    def simple_type_name(node):
        """The bare simple name a receiver/embed type denotes, stripping `*` and generic args:
        `Store` for `Store`, `*Store`, `Store[T]`, `*Store[T]`. None for a qualified type."""
        if node is None:
            return None
        if node.type == "type_identifier":
            return txt(node)
        if node.type in ("pointer_type", "generic_type", "parenthesized_type"):
            for c in node.named_children:
                nm = simple_type_name(c)
                if nm is not None:
                    return nm
        return None

    # -- parameters -------------------------------------------------------------------------

    def _param_type_node(pd):
        node = fieldn(pd, "type")
        if node is not None:
            return node
        return next((c for c in pd.named_children if c.type != "identifier"), None)

    def parameters(param_list) -> list[RawParameter]:
        if param_list is None:
            return []
        out: list[RawParameter] = []
        pos = 0
        for c in param_list.children:
            if c.type == "parameter_declaration":
                t = type_text(_param_type_node(c))
                names = [g for g in c.children if g.type == "identifier"]
                if names:
                    for nm in names:
                        out.append(RawParameter(name=txt(nm), type=t, position=pos))
                        pos += 1
                else:  # unnamed parameter (interface spec, `func(int)`, results)
                    out.append(RawParameter(name="", type=t, position=pos))
                    pos += 1
            elif c.type == "variadic_parameter_declaration":
                t = type_text(_param_type_node(c))
                nm = next((g for g in c.children if g.type == "identifier"), None)
                out.append(
                    RawParameter(name=txt(nm) if nm else "", type=t, position=pos, is_variadic=True)
                )
                pos += 1
        return out

    def signature_refs(param_list, result) -> list[str]:
        refs: list[str] = []
        if param_list is not None:
            for c in param_list.children:
                if c.type in ("parameter_declaration", "variadic_parameter_declaration"):
                    refs.extend(type_refs(_param_type_node(c)))
        refs.extend(type_refs(result))
        return refs

    # -- call / construction extraction -----------------------------------------------------

    def declaration_names(node) -> set[str]:
        return {txt(c) for c in node.children_by_field_name("name") if c.type == "identifier"}

    def without_parens(node):
        while node is not None and node.type == "parenthesized_expression":
            node = next((c for c in node.named_children if c.type != "comment"), None)
        return node

    def indexed_callee(node, type_names: set[str], value_names: set[str], *, defer=None):
        """Treat ambiguous single brackets as type arguments only with evidence.

        Tree-sitter uses the same node for F[T]() and callbacks[i](). In the
        parser-only pass, a known type and an unshadowed name (or imported
        qualifier) distinguish a named call from invoking an indexed value.
        Ambiguous forms are left unresolved rather than inventing a CALLS edge.
        `defer(operand, name)` receives an unshadowed single type argument this file doesn't declare,
        so the deep pass can keep the call site if a sibling file of the package declares it (#1003).
        """
        operand = without_parens(fieldn(node, "operand"))
        if operand is None:
            return None
        if operand.type == "identifier":
            if txt(operand) in value_names:
                return None
        elif operand.type == "selector_expression":
            qualifier = fieldn(operand, "operand")
            if qualifier is None or qualifier.type != "identifier":
                return None
            if txt(qualifier) not in import_names or txt(qualifier) in value_names:
                return None
        else:
            return None
        if node.type == "index_list_expression":  # multiple indices cannot index a Go value
            return operand
        arg = without_parens(fieldn(node, "index"))
        while arg is not None and arg.type == "unary_expression" and txt(fieldn(arg, "operator")) == "*":
            arg = without_parens(fieldn(arg, "operand"))
        if arg is not None and arg.type in ("identifier", "type_identifier"):
            name = txt(arg)
            if name not in value_names:
                if name in type_names:
                    return operand
                if defer is not None:
                    defer(operand, name)
        return None

    def callee_site(fn, type_names, value_names):
        """(callee simple name, 1-based callee-identifier line) for the deep call-site gate -- unwrapping
        parentheses and generic instantiation so `(helper)()`, `(s.store.Put)()` and the callee of a generic
        call all yield a site. None when the callee isn't a plain named identifier/selector (an IIFE,
        `arr[0]()`, ...). Over-recording is safe: a non-call (a generic TYPE conversion) resolves in SCIP to a
        non-callable symbol, so the gate still emits no edge for it; under-recording would silently drop a
        real deep call under `require_call_site`, so this must cover every named-callee syntax."""
        while fn is not None:
            t = fn.type
            if t in ("identifier", "field_identifier", "type_identifier", "package_identifier"):
                return txt(fn), fn.start_point[0] + 1
            if t == "selector_expression":
                field_node = fieldn(fn, "field")
                return (txt(field_node), field_node.start_point[0] + 1) if field_node is not None else None
            if t == "parenthesized_expression":
                fn = fn.named_children[0] if fn.named_children else None
            elif t == "generic_type":                     # `F[T]` / `x.M[T]` -- descend to the base name
                fn = fieldn(fn, "type")
            elif t in ("index_expression", "index_list_expression"):
                fn = indexed_callee(fn, type_names, value_names)
            elif t == "qualified_type":                   # `pkg.F` / `x.M` -- the final component is the callee
                fn = fn.named_children[-1] if fn.named_children else None
            else:
                return None
        return None

    def str_lit(node):
        """The string value of a Go string-literal node, or None. An interpreted literal (`"..."`) is
        escape-DECODED (`"\\x2fhealth"` -> `/health`) so it keys identically to the plain spelling; a
        raw literal (backticks) is verbatim (Go raw strings have no escapes)."""
        if node is None:
            return None
        if node.type == "raw_string_literal":
            s = txt(node)
            return s[1:-1] if len(s) >= 2 else ""
        if node.type == "interpreted_string_literal":
            s = txt(node)
            inner = s[1:-1] if len(s) >= 2 else ""
            if "\\" not in inner:
                return inner
            try:  # decode Go escapes (\xHH, \n, \uXXXX, \\, \") so equivalent literals share a key
                return inner.encode("latin-1", "backslashreplace").decode("unicode_escape")
            except (UnicodeDecodeError, ValueError):
                return inner
        return None

    def _route_parts(node):
        """Flatten a `+` path expression to its operands in left-to-right order: a string value for a
        literal operand, None for a non-literal (a base var, a dynamic segment)."""
        if node is None:
            return [None]
        if node.type in ("interpreted_string_literal", "raw_string_literal"):
            return [str_lit(node)]
        if node.type == "binary_expression":
            return _route_parts(fieldn(node, "left")) + _route_parts(fieldn(node, "right"))
        if node.type == "parenthesized_expression":
            return _route_parts(node.named_children[0]) if node.named_children else [None]
        return [None]

    def route_str(node):
        """The STATIC route a path argument denotes, or None. Supports the dominant idiom
        `baseUrl + "/product/{id}"` (a base-path VARIABLE prefixing literals) by joining the literal
        parts. But a non-literal operand AFTER a literal (`"/items/" + id`) is a DYNAMIC segment, not a
        static prefix -- return None rather than collapse it to `/items/` (which would mis-key to the
        collection handler). Fully-dynamic / no-literal -> None."""
        parts = _route_parts(node)
        lits = [p for p in parts if p is not None]
        if not lits:
            return None
        first_lit = next(i for i, p in enumerate(parts) if p is not None)
        if any(p is None for p in parts[first_lit:]):  # a dynamic operand follows a literal -> dynamic route
            return None
        return "".join(lits)

    def call_args(call_node):
        a = fieldn(call_node, "arguments")
        return list(a.named_children) if a is not None else []

    _http_pkg_cache: list = []  # memoized local name for net/http (computed once, after imports parse)

    def _http_pkg():
        """The local name bound to `net/http` in this file (alias, else `http`), or None when it
        isn't imported -- so an aliased `stdhttp "net/http"` IS recognised and a local/third-party
        package aliased `http` is NOT mistaken for the stdlib (Copilot #898). rf.imports is complete
        by the time any function body is parsed (imports precede funcs in Go source)."""
        if _http_pkg_cache:
            return _http_pkg_cache[0]
        name = next((imp.alias or "http" for imp in rf.imports if imp.path == "net/http"), None)
        _http_pkg_cache.append(name)
        return name

    def handler_ref(node):
        """A handler function-reference arg -> (name, receiver). `home` -> ("home", None);
        `h.List` -> ("List", "h"). A receiver that is NOT a simple identifier (`cfg.api.Handle`) can't
        be represented, so returns (None, None) rather than a bare `("Handle", None)` that would
        resolve an unrelated same-named free function (CodeRabbit #898). Closures/chains -> (None, None)."""
        if node is None:
            return (None, None)
        if node.type == "identifier":
            return (txt(node), None)
        if node.type == "selector_expression":
            op, fld = fieldn(node, "operand"), fieldn(node, "field")
            if op is None or op.type != "identifier":  # complex receiver -> unrepresentable, no handler ref
                return (None, None)
            return (txt(fld) if fld is not None else None, txt(op))
        return (None, None)

    def unwrap_handler(node, depth=0):
        """Peel any middleware wrappers around a route's handler arg down to the function-reference
        they wrap -- the dominant real-world Go idiom `r.HandleFunc(path, a.sessionRequired(a.handleX))`
        / `a.attachSession(a.handleX, false)` (and nested wrappers) registers the REAL handler inside
        the wrapper call. A bare handler ref is returned unchanged; for a wrapper CALL, try each argument
        -- PREFERRING a `recv.Method` / closure / nested-wrapper arg over a bare identifier -- and return
        the FIRST that unwraps to a handler ref. Trying the rest matters: a leading config/policy arg,
        whether a value (`auth.Require(policy, a.handleX)`) or a dead-ending call (`Require(loadPolicy(),
        handleX)`), must not discard the valid later handler. Returns the handler-ref node (identifier /
        selector_expression / func_literal), or None when nothing handler-shaped survives (so
        route_registration rejects `cache.Get("k", compute())`)."""
        if node is None or depth > 8:  # bound pathological nesting
            return None
        if node.type in ("identifier", "selector_expression", "func_literal"):
            return node
        if node.type == "call_expression":
            args = call_args(node)
            ordered = ([a for a in args if a.type in ("selector_expression", "func_literal", "call_expression")]
                       + [a for a in args if a.type == "identifier"])
            for a in ordered:
                h = unwrap_handler(a, depth + 1)
                if h is not None:
                    return h
        return None

    def http_client(recv, field, args):
        """(url, method) for a net/http client call, else (None, None). `http.Get(url)` ->
        (url, GET); `http.NewRequest(method, url, ...)` / `...WithContext(ctx, method, url, ...)`."""
        if recv is None or recv != _http_pkg():
            return (None, None)
        if field in _HTTP_CLIENT_VERBS:
            return (route_str(args[0]) if args else None, _HTTP_CLIENT_VERBS[field])
        if field in ("NewRequest", "NewRequestWithContext"):
            off = 1 if field == "NewRequestWithContext" else 0  # skip ctx
            method = _verb_arg(args[off]) if len(args) > off else None
            url = route_str(args[off + 1]) if len(args) > off + 1 else None
            return (url, (method or "ANY").upper()) if url else (None, None)
        return (None, None)

    def _verb_arg(node):
        """An HTTP method from a NewRequest arg: a `"POST"` literal or an `http.MethodPost` selector."""
        lit = str_lit(node)
        if lit:
            return lit
        if node is not None and node.type == "selector_expression":
            fld = fieldn(node, "field")
            fname = txt(fld) if fld is not None else ""
            if fname.startswith("Method"):  # http.MethodPost -> POST
                return fname[len("Method"):]
        return None

    def route_registration(recv, field, args):
        """A RawRoute for a verb-named / HandleFunc router registration, else None. Requires EVIDENCE
        it is a router registration rather than any `.Get(...)`-named method: (1) a static route
        string first arg, AND (2) the arg right after it being HANDLER-SHAPED. The handler is at
        index 1 for every supported router -- gin/echo/chi/HandleFunc all put it after the path, with
        middleware/extra FOLLOWING (so `args[-1]` would wrongly pick Echo's trailing middleware,
        Copilot #898); a string/number there means this isn't a route (`cache.Get("k")`,
        `redis.Get(ctx, "k")`, CodeRabbit #898). A `net/http` CLIENT verb (`http.Get(url)`) is a call,
        never a route. (`.Methods()` gorilla/mux verb-refinement is a separate chained call -> ANY.)"""
        if recv is not None and recv == _http_pkg() and field in _HTTP_CLIENT_VERBS:
            return None  # http.Get/Post/... is a client call, handled by http_client -- not a route
        verb = field.upper() if field.upper() in _HTTP_VERBS else ("ANY" if field in _HTTP_HANDLE else None)
        if verb is None or len(args) < 2:
            return None  # a router registration needs (path, handler, ...)
        route = route_str(args[0])
        if route is None:
            return None  # dynamic/non-literal route -> don't guess
        handler_node = unwrap_handler(args[1])
        if handler_node is None:
            return None  # the arg after the path isn't a handler (even through a middleware wrapper)
        hname, hrecv = handler_ref(handler_node)
        return RawRoute(http_method=verb, route=route, handler_name=hname, handler_receiver=hrecv,
                        router_receiver=recv)

    def subrouter_def(rhs):
        """For a `x := <sub>` whose RHS mounts a subrouter/group, return (base_router_var, prefix),
        else None. Handles gorilla/mux `base.PathPrefix("/api").Subrouter()` and gin/echo/chi-style
        `base.Group("/api")`. `base_router_var` chains so nested mounts compose their prefixes."""
        if rhs is None or rhs.type != "call_expression":
            return None
        fn = fieldn(rhs, "function")
        if fn is None or fn.type != "selector_expression":
            return None
        fld = txt(fieldn(fn, "field"))
        operand = fieldn(fn, "operand")
        if fld == "Subrouter":  # gorilla/mux: base.PathPrefix("/x").Subrouter()
            if operand is not None and operand.type == "call_expression":
                ifn = fieldn(operand, "function")
                if ifn is not None and ifn.type == "selector_expression" and txt(fieldn(ifn, "field")) == "PathPrefix":
                    base = fieldn(ifn, "operand")
                    iargs = call_args(operand)
                    lit = route_str(iargs[0]) if iargs else None
                    if lit is not None:
                        return (txt(base) if base is not None and base.type == "identifier" else None, lit)
        elif fld == "Group":  # gin / echo: base.Group("/x")
            gargs = call_args(rhs)
            lit = route_str(gargs[0]) if gargs else None
            if lit is not None:
                return (txt(operand) if operand is not None and operand.type == "identifier" else None, lit)
        return None

    def local_var_type(rhs):
        """The owner type a local-var RHS denotes, for `x := …`: `new(T)` -> T, `&T{…}`/`T{…}` -> T.
        Powers handler resolution (`svc := new(S); r.GET(p, svc.H)`) and local-receiver method calls."""
        if rhs is None:
            return None
        if rhs.type == "call_expression":
            fn = fieldn(rhs, "function")
            if fn is not None and fn.type == "identifier" and txt(fn) == "new":
                args = call_args(rhs)
                return simple_type_name(args[0]) if args else None
            return None
        if rhs.type == "unary_expression":  # &T{...}
            return local_var_type(rhs.named_children[-1]) if rhs.named_children else None
        if rhs.type == "composite_literal":  # T{...}
            return simple_type_name(fieldn(rhs, "type"))
        return None

    def collect_calls(body, param_names, type_names, value_names, deferred_generic_sites, bound=None):
        """(calls, construct_refs, call_sites, routes, local_vars, subrouters, router_forwards) from a function/method
        body (`param_names` = this body's parameter names, for router-forward capture). A selector call keeps its
        operand identifier as the receiver; construction (`T{}`, `&T{}`, `new(T)`) yields type refs, not
        calls (Go has no constructor to CALL). `call_sites` records (name, callee-identifier line) for EVERY
        syntactic call -- chained-selector (`svc.store.Put()`), parenthesized (`(helper)()`), a shadowed
        `new()`, and a generic call (`F[T](x)` / `x.M[T](y)`, which tree-sitter parses as a type conversion
        over a generic_type, not a call_expression) -- so the deep pass's line-precise `require_call_site`
        gate keeps scip-go's resolution of the forms `calls` omits instead of dropping them."""
        calls: list[RawCall] = []
        construct_refs: list[str] = []
        call_sites: list[tuple[str, int]] = []
        routes: list[RawRoute] = []
        local_vars: dict[str, str] = {}
        subrouters: dict[str, tuple[str | None, str]] = {}  # var -> (base router var, path prefix)
        reassigned_vars: set = set()  # vars reassigned via `=` -> their mount can't be a single prefix (drop)
        forward_cands: list[tuple[str, str | None, int, str]] = []  # (callee, recv, arg_index, arg_var) candidates
        ambiguous_vars: set = set()  # names declared with conflicting types across sibling blocks
        if body is None:
            return calls, construct_refs, call_sites, routes, local_vars, [], []
        seen: dict = {}  # call shape -> its RawCall, which collects every site's line

        def record_forwards(cname, crecv, call_node):
            """Record each bare-identifier positional arg of a call as a candidate router forward; the
            post-walk filter keeps only those naming a local subrouter var or this body's parameter."""
            for j, a in enumerate(call_args(call_node)):
                if a.type == "identifier":
                    forward_cands.append((cname, crecv, j, txt(a)))

        def bind_values(names, cur_types: set[str], cur_values: set[str]) -> None:
            for nm in names:
                if nm and nm != "_":
                    cur_values.add(nm)
                    cur_types.discard(nm)
                    if bound is not None:  # also the body's OWN bindings, function-wide (RawFunction.local_values)
                        bound.add(nm)

        def bind_type(name: str, cur_types: set[str], cur_values: set[str]) -> None:
            if name and name != "_":
                cur_types.add(name)
                cur_values.discard(name)
                if bound is not None:  # a local type shadows a package var / import too (RawFunction.local_values)
                    bound.add(name)

        def lhs_identifiers(lhs) -> list[str]:
            if lhs is None:
                return []
            if lhs.type == "identifier":
                return [txt(lhs)]
            return [txt(c) for c in lhs.named_children if c.type == "identifier"]

        # #1003: walk the body in lexical source order with per-block scopes so a value binding
        # only shadows `F[T]()` after its declaration and within its own lexical block (never
        # before the declaration or across sibling blocks / closures).
        _BLOCK_SCOPES = frozenset({
            "block",
            "if_statement",
            "for_statement",
            "expression_switch_statement",
            "expression_case",
            "type_case",
            "communication_case",
            "default_case",
        })

        # An explicit stack, not recursion: a deep expression (a generated `a + b + ...` chain) must not
        # hit Python's recursion limit. An entry is a node to visit with the scope it sees, or a
        # deferred binding (a `partial`) that runs once the nodes pushed before it are walked -- so
        # `x := F[T]()` classifies its right side before `x` shadows `F`.
        def visit(n, cur_types: set[str], cur_values: set[str], todo: list) -> None:
            nt = n.type
            if nt in _BLOCK_SCOPES:
                inner_types, inner_values = set(cur_types), set(cur_values)
                for child in n.children:
                    todo.append((child, inner_types, inner_values))
                return
            if nt == "type_switch_statement":
                inner_types, inner_values = set(cur_types), set(cur_values)
                init_node = fieldn(n, "initializer")
                val_node = fieldn(n, "value")
                alias_node = fieldn(n, "alias")
                if init_node is not None:
                    todo.append((init_node, inner_types, inner_values))
                if val_node is not None:
                    todo.append((val_node, inner_types, inner_values))
                if alias_node is not None and any(c.type == ":=" for c in n.children):
                    todo.append(partial(bind_values, lhs_identifiers(alias_node), inner_types, inner_values))
                skip = {c for c in (init_node, val_node, alias_node) if c is not None}
                for child in n.children:
                    if child not in skip:
                        todo.append((child, inner_types, inner_values))
                return
            if nt == "func_literal":
                inner_types, inner_values = set(cur_types), set(cur_values)
                fn_params = parameters(fieldn(n, "parameters")) + parameters(fieldn(n, "result"))
                bind_values((p.name for p in fn_params if p.name), inner_types, inner_values)
                for child in n.children:
                    todo.append((child, inner_types, inner_values))
                return
            if nt == "short_var_declaration":  # `x := new(T)` / `x := &T{}` -> x's owner type
                left, right = fieldn(n, "left"), fieldn(n, "right")
                if left is not None and right is not None:
                    names, rhs = left.named_children, right.named_children
                    for i, nm in enumerate(names):
                        if nm.type == "identifier" and i < len(rhs):
                            sub = subrouter_def(rhs[i])  # `x := base.PathPrefix("/api").Subrouter()`
                            if sub is not None:
                                sk = txt(nm)
                                if sk in subrouters and subrouters[sk] != sub:
                                    subrouters[sk] = None  # sibling blocks mount the SAME var at different
                                    # prefixes -- a function-wide entry would mis-prefix one; drop (don't guess)
                                elif sk not in subrouters:
                                    subrouters[sk] = sub
                            t = local_var_type(rhs[i])
                            if not t:
                                continue
                            key_nm = txt(nm)
                            if key_nm in ambiguous_vars:
                                continue
                            if key_nm in local_vars and local_vars[key_nm] != t:
                                # sibling blocks declare the same name with DIFFERENT types -- one
                                # function-wide entry would mis-type at least one use site, so leave it
                                # UNRESOLVED rather than guess the traversal-first decl (CodeRabbit #898).
                                del local_vars[key_nm]
                                ambiguous_vars.add(key_nm)
                            elif key_nm not in local_vars:
                                local_vars[key_nm] = t
                if right is not None:
                    todo.append((right, cur_types, cur_values))
                if left is not None and any(c.type == ":=" for c in n.children):
                    todo.append(partial(bind_values, lhs_identifiers(left), cur_types, cur_values))
                return
            if nt in ("range_clause", "receive_statement"):
                left, right = fieldn(n, "left"), fieldn(n, "right")
                if left is not None and not any(c.type == ":=" for c in n.children):
                    todo.append((left, cur_types, cur_values))  # `for a[idx()] = range xs`: calls in the target
                if right is not None:
                    todo.append((right, cur_types, cur_values))
                if left is not None and any(c.type == ":=" for c in n.children):
                    todo.append(partial(bind_values, lhs_identifiers(left), cur_types, cur_values))
                return
            if nt in ("var_spec", "const_spec"):
                val_node = fieldn(n, "value")
                type_node = fieldn(n, "type")
                if type_node is not None:
                    todo.append((type_node, cur_types, cur_values))
                if val_node is not None:
                    todo.append((val_node, cur_types, cur_values))
                todo.append(partial(bind_values, declaration_names(n), cur_types, cur_values))
                return
            if nt in ("type_spec", "type_alias"):
                bind_type(txt(fieldn(n, "name")), cur_types, cur_values)
                for child in n.children:
                    todo.append((child, cur_types, cur_values))
                return

            if nt == "call_expression":
                fn = fieldn(n, "function")
                site = callee_site(fn, cur_types, cur_values)  # deep gate: unwraps parens, covers new()/chained/complex receivers
                if site is not None:
                    call_sites.append(site)
                call_line = site[1] if site is not None else n.start_point[0] + 1
                base = without_parens(fn)
                if base is not None and base.type in ("index_expression", "index_list_expression"):
                    def defer_here(operand, type_name):
                        # Only the deep pass can corroborate this against sibling declarations and SCIP.
                        dsite = callee_site(operand, cur_types, cur_values)
                        if dsite is not None:
                            deferred_generic_sites.append((*dsite, type_name))
                    fn = indexed_callee(base, cur_types, cur_values, defer=defer_here)
                if fn is not None and fn.type == "identifier":
                    name = txt(fn)
                    if name == "new":
                        args = fieldn(n, "arguments")
                        if args is not None:
                            first = next((a for a in args.named_children), None)
                            construct_refs.extend(type_refs(first))
                    elif name and name not in _BUILTIN_FUNCS:
                        record_forwards(name, None, n)  # `registerX(apiv2)` -> propagate a mount prefix
                        key = (name, None)
                        if key not in seen:
                            seen[key] = RawCall(name=name, receiver=None)
                            calls.append(seen[key])
                        seen[key].lines.append(call_line)
                elif fn is not None and fn.type == "selector_expression":
                    operand = fieldn(fn, "operand")
                    name = txt(fieldn(fn, "field"))
                    recv = txt(operand) if operand is not None and operand.type == "identifier" else None
                    # ADR 0006 HTTP seam: a route registration (`r.GET("/x", h)`) or a client call
                    # (`http.Get(url)`). Both ride on top of the normal CALLS capture below.
                    args = call_args(n)
                    if recv is not None:  # `a.registerX(apiv2)`; skip a chained `cfg.api.registerX(v2)`
                        record_forwards(name, recv, n)  # (recv None here means an unrepresentable receiver,
                        # NOT a free function -- recording it would mis-resolve to a same-named package func)
                    route = route_registration(recv, name, args)
                    if route is not None:
                        routes.append(route)
                    http_url, http_method = http_client(recv, name, args)
                    if name and recv is not None:
                        # Include the HTTP url/method in the dedup key for client calls so two distinct
                        # requests (`http.Get("/a"); http.Get("/b")`) both survive -- the plain
                        # (name, recv) key would keep only the first and drop the other CALLS_API (#898).
                        key = (name, recv, http_url, http_method) if http_url else (name, recv)
                        if key not in seen:
                            seen[key] = RawCall(name=name, receiver=recv,
                                                http_url=http_url, http_method=http_method)
                            calls.append(seen[key])
                        seen[key].lines.append(call_line)
            elif nt == "type_conversion_expression":
                # `F[T](x)` / `x.M[T](y)` parse as a conversion over a generic_type, NOT a call_expression;
                # record the generic callee's site so require_call_site accepts scip-go's resolution (SCIP
                # decides function-vs-type: a real generic type conversion resolves to a non-callable symbol).
                gt = n.named_children[0] if n.named_children else None
                if gt is not None and gt.type == "generic_type":
                    site = callee_site(gt, cur_types, cur_values)
                    if site is not None:
                        call_sites.append(site)
            elif nt == "composite_literal":
                construct_refs.extend(type_refs(fieldn(n, "type")))
            elif nt == "assignment_statement":  # `api = r.Group("/v2")` reassigns an existing var;
                left = fieldn(n, "left")             # a router var reassigned this way can't carry ONE prefix
                for nm in (left.named_children if left is not None else []):
                    if nm.type == "identifier":
                        reassigned_vars.add(txt(nm))

            for child in n.children:
                todo.append((child, cur_types, cur_values))

        stack: list = [(body, set(type_names), set(value_names))]
        while stack:
            item = stack.pop()
            if callable(item):
                item()
                continue
            todo: list = []
            visit(*item, todo)
            stack.extend(reversed(todo))

        # A subrouter var later reassigned via `=` has no single mount prefix -> drop it (don't guess),
        # order-independently (the `=` may be walked before the `:=`).
        for v in reassigned_vars & subrouters.keys():
            subrouters[v] = None

        # Export the mounts + the forwards that name a router this body knows (a local subrouter var or
        # a parameter). resolution.py reconstructs each route's full prefix from these -- uniformly for
        # the intra-function case (mount + registration in one body) and the inter-procedural case (the
        # mount forwarded into a helper's router parameter), where this body alone can't see the prefix.
        subrouter_list = [(var, base, lit) for var, sub in subrouters.items() if sub is not None
                          for (base, lit) in [sub]]
        known = subrouters.keys() | set(param_names)
        router_forwards = [fwd for fwd in forward_cands if fwd[3] in known]
        return calls, construct_refs, call_sites, routes, local_vars, subrouter_list, router_forwards

    # -- functions / methods ----------------------------------------------------------------

    def receiver_of(node):
        recv = fieldn(node, "receiver")
        if recv is None:
            return None
        pd = next((c for c in recv.children if c.type == "parameter_declaration"), None)
        if pd is None:
            return None
        type_node = _param_type_node(pd)
        name = next((c for c in pd.children if c.type == "identifier"), None)
        return RawReceiver(
            name=txt(name) if name is not None else "",
            type_name=simple_type_name(type_node) or "",
            is_pointer=type_node is not None and type_node.type == "pointer_type",
            type_arity=receiver_arity(type_node),
        )

    def type_param_names(node) -> set[str]:
        """Every type parameter a function body can name: each name of its own grouped list
        (`[K, V any]` binds both) and, for a method, those its generic receiver binds
        (`func (s *Set[T])`). Evidence that `F[T]()` is a generic call, not an index."""
        names: set[str] = set()
        tp = fieldn(node, "type_parameters")
        for decl in tp.named_children if tp is not None else ():
            if decl.type == "type_parameter_declaration":
                names.update(txt(c) for c in decl.children_by_field_name("name"))
        recv = fieldn(node, "receiver")
        pd = next((c for c in recv.named_children if c.type == "parameter_declaration"), None) if recv else None
        t = _param_type_node(pd) if pd is not None else None
        while t is not None and t.type in ("pointer_type", "parenthesized_type"):
            t = next((c for c in t.named_children if c.type != "comment"), None)
        if t is not None and t.type == "generic_type":
            args = fieldn(t, "type_arguments") or next(
                (c for c in t.named_children if c.type == "type_arguments"), None)
            for arg in args.named_children if args is not None else ():
                names.update(txt(c) for c in arg.named_children if c.type == "type_identifier")
        return names

    def receiver_arity(node) -> int:
        """How many generic args the receiver type carries (`*Stack[T, U]` -> 2; 0 when not generic)."""
        while node is not None and node.type in ("pointer_type", "parenthesized_type"):
            node = next((c for c in node.named_children if c.type != "comment"), None)
        if node is None or node.type != "generic_type":
            return 0
        args = fieldn(node, "type_arguments") or next(
            (c for c in node.named_children if c.type == "type_arguments"), None)
        return sum(c.type != "comment" for c in args.named_children) if args is not None else 0

    def build_function(node, receiver) -> RawFunction:
        params = parameters(fieldn(node, "parameters"))
        result = fieldn(node, "result")
        param_names = [p.name for p in params if p.name]
        value_names = package_values | set(param_names)
        value_names.update(p.name for p in parameters(result) if p.name)
        if receiver is not None:
            value_names.add(receiver.name)
        # The function's OWN bindings (RawFunction.local_values): receiver, params, named results, plus
        # every binding in its body (collect_calls adds those) -- even one that reuses a package var's name.
        bound = set(param_names) | {p.name for p in parameters(result) if p.name}
        if receiver is not None and receiver.name:
            bound.add(receiver.name)
        tparams = type_param_names(node)
        bound |= tparams  # a type parameter shadows a same-named package var too
        deferred_generic_sites: list[tuple[str, int, str]] = []
        calls, construct_refs, call_sites, routes, local_vars, subrouters, router_forwards = collect_calls(
            fieldn(node, "body"), param_names, package_types | tparams, value_names,
            deferred_generic_sites, bound)
        ls, le = lines(node)
        refs = signature_refs(fieldn(node, "parameters"), result)
        refs.extend(construct_refs)
        return RawFunction(
            name=txt(fieldn(node, "name")),
            receiver=receiver,
            parameters=params,
            return_type=type_text(result),
            type_refs=refs,
            calls=calls,
            routes=routes,
            subrouters=subrouters,
            router_forwards=router_forwards,
            local_vars=local_vars,
            local_values=frozenset(bound),
            call_sites=call_sites,
            deferred_generic_sites=deferred_generic_sites,
            source=txt(node),
            doc=leading_comment(node, source),
            line_start=ls,
            line_end=le,
        )

    # -- struct / interface / alias ---------------------------------------------------------

    def type_parameters(node) -> list[str]:
        tp = fieldn(node, "type_parameters")
        if tp is None:
            return []
        out = []
        for c in tp.named_children:
            if c.type == "type_parameter_declaration":
                nm = fieldn(c, "name") or next((g for g in c.children if g.type == "identifier"), None)
                if nm is not None:
                    out.append(txt(nm))
        return out

    def build_struct_fields(struct_node):
        fdl = next((c for c in struct_node.children if c.type == "field_declaration_list"), None)
        fields: list[RawField] = []
        embeds: list[str] = []
        if fdl is None:
            return fields, embeds
        for fd in fdl.children:
            if fd.type != "field_declaration":
                continue
            names = [c for c in fd.children if c.type == "field_identifier"]
            type_node = fieldn(fd, "type")
            if not names:  # anonymous/embedded field -> EMBEDS
                embed_node = type_node
                if embed_node is None:  # `Base` / `*Base` / `pkg.Base` with no `type` field
                    embed_node = next(
                        (c for c in fd.named_children if c.type != "field_identifier"), None
                    )
                refs = type_refs(embed_node)
                if refs:
                    embeds.append(refs[0])
                continue
            t = type_text(type_node)
            refs = type_refs(type_node)
            ls, le = lines(fd)
            for nm in names:
                fields.append(
                    RawField(name=txt(nm), type=t, type_refs=list(refs), line_start=ls, line_end=le)
                )
        return fields, embeds

    def build_interface(iface_node):
        methods: list[RawTypeMethod] = []
        embeds: list[str] = []
        for c in iface_node.children:
            if c.type in ("method_elem", "method_spec"):
                name = fieldn(c, "name") or next(
                    (g for g in c.children if g.type == "field_identifier"), None
                )
                ls, le = lines(c)
                methods.append(
                    RawTypeMethod(
                        name=txt(name),
                        parameters=parameters(fieldn(c, "parameters")),
                        return_type=type_text(fieldn(c, "result")),
                        doc=leading_comment(c, source),
                        line_start=ls,
                        line_end=le,
                    )
                )
            elif c.type == "type_elem":
                refs = type_refs(c)
                if refs:
                    embeds.append(refs[0])
        return methods, embeds

    def build_type(spec_node, is_alias: bool, decl_node):
        name_node = fieldn(spec_node, "name") or next(
            (c for c in spec_node.children if c.type == "type_identifier"), None
        )
        ls, le = lines(spec_node)
        tparams = type_parameters(spec_node)
        # A per-spec comment inside a grouped `type ( ... )` block attaches to the spec; a
        # single `type Foo ...`'s doc sits above the enclosing type_declaration instead.
        doc = leading_comment(spec_node, source) or leading_comment(decl_node, source)
        # Both `type_spec` and `type_alias` expose the underlying type via the `type` field.
        underlying_node = fieldn(spec_node, "type")
        if underlying_node is None:  # defensive: fall back to the last non-name child
            underlying_node = next((c for c in spec_node.named_children if c is not name_node), None)

        if underlying_node is not None and underlying_node.type == "struct_type":
            fields, embeds = build_struct_fields(underlying_node)
            return RawType(
                kind="Struct", name=txt(name_node), type_parameters=tparams, fields=fields,
                embeds=embeds, source=txt(spec_node), doc=doc, line_start=ls, line_end=le,
            )
        if underlying_node is not None and underlying_node.type == "interface_type":
            methods, embeds = build_interface(underlying_node)
            return RawType(
                kind="Interface", name=txt(name_node), type_parameters=tparams, methods=methods,
                embeds=embeds, source=txt(spec_node), doc=doc, line_start=ls, line_end=le,
            )
        return RawType(
            kind="TypeAlias", name=txt(name_node), type_parameters=tparams,
            underlying=type_text(underlying_node), is_alias=is_alias,
            source=txt(spec_node), doc=doc, line_start=ls, line_end=le,
        )

    # -- imports / consts -------------------------------------------------------------------

    def build_import(spec_node) -> RawImport:
        path_node = fieldn(spec_node, "path")
        path = txt(path_node).strip('"`')
        alias_node = fieldn(spec_node, "name")
        alias = txt(alias_node) if alias_node is not None and alias_node.type == "package_identifier" else None
        kind = alias_node.type if alias_node is not None else None
        return RawImport(path=path, alias=alias, is_dot=kind == "dot", is_blank=kind == "blank_identifier")

    def build_consts(node) -> list[RawConst]:
        out: list[RawConst] = []
        for spec in node.children:
            if spec.type != "const_spec":
                continue
            names = [c for c in spec.children if c.type == "identifier"]
            values = fieldn(spec, "value")
            value_text = type_text(values) if values is not None else ""
            if value_text == "":
                exprs = next((c for c in spec.children if c.type == "expression_list"), None)
                value_text = " ".join(txt(exprs).split()) if exprs is not None else ""
            ls, le = lines(spec)
            for nm in names:
                out.append(RawConst(name=txt(nm), value=value_text, line_start=ls, line_end=le))
        return out

    def build_vars(node) -> list[RawVar]:
        """The explicitly typed names of a `var` declaration (`var c *http.Client`, `var a, b T`).
        A `var x = expr` has no written type and is skipped, as is the blank `_`."""
        specs = [c for c in node.children if c.type == "var_spec"]
        for lst in (c for c in node.children if c.type == "var_spec_list"):
            specs.extend(c for c in lst.children if c.type == "var_spec")
        out: list[RawVar] = []
        for spec in specs:
            type_node = fieldn(spec, "type")
            if type_node is None:
                continue
            t = type_text(type_node)
            out.extend(RawVar(name=txt(nm), type=t) for nm in spec.children_by_field_name("name")
                       if txt(nm) != "_")
        return out

    def literal_functions(node) -> list[RawFunction]:
        """The function literals of a package-level `var` declaration, each a Function: its body is
        code no other function holds (a handler var, a cobra command's `Run: func(...) {...}`, a table
        of funcs). A literal that is the variable's whole value is named after it (`handler`: Go
        functions and package vars share one namespace); one nested in a value is `<var>.func<N>`,
        as Go names closures. The blank `_`'s are `glob.<file>.func<N>`, numbered through the file (Go
        numbers them `glob..func<N>` through the package): two `var _ = register(func() {...})` stay two
        functions, in any file. A literal inside another stays in its body."""
        specs = [c for c in node.children if c.type == "var_spec"]
        for lst in (c for c in node.children if c.type == "var_spec_list"):
            specs.extend(c for c in lst.children if c.type == "var_spec")
        out: list[RawFunction] = []
        nonlocal blank_count
        for spec in specs:
            names = [txt(n) for n in spec.children_by_field_name("name")]
            value = fieldn(spec, "value")
            exprs = [c for c in value.named_children if c.type != "comment"] if value is not None else []
            for i, expr in enumerate(exprs):
                blank = not (i < len(names) and names[i] != "_")
                base = f"glob.{file_stem}" if blank else names[i]
                found, stack = [], [expr]
                while stack:  # outermost literals, in source order
                    n = stack.pop()
                    if n.type == "func_literal":
                        found.append(n)
                    else:
                        stack.extend(reversed(n.named_children))
                whole = len(found) == 1 and found[0] is expr and not blank
                for k, lit in enumerate(found):
                    fn = build_function(lit, receiver=None)
                    if blank:
                        blank_count += 1
                    fn.name = base if whole else f"{base}.func{blank_count if blank else k + 1}"
                    out.append(fn)
        return out

    # -- top level --------------------------------------------------------------------------

    package_types = set(_BUILTIN_TYPES - {"true", "false", "nil", "iota"})
    package_values: set[str] = set()
    import_names: set[str] = set()
    for node in tree.root_node.named_children:
        if node.type == "type_declaration":
            package_types.update(txt(fieldn(c, "name")) for c in node.named_children
                                 if c.type in ("type_spec", "type_alias"))
        if node.type in ("import_declaration", "var_declaration", "const_declaration"):
            stack = list(node.named_children)
            while stack:
                spec = stack.pop()
                if spec.type == "import_spec":
                    imp = build_import(spec)
                    package_name = imp.alias or imp.path.rsplit("/", 1)[-1]
                    import_names.add(package_name)
                elif spec.type in ("var_spec", "const_spec"):
                    package_values.update(declaration_names(spec))
                else:
                    stack.extend(spec.named_children)

    for child in tree.root_node.children:
        t = child.type
        if t == "package_clause":
            name_node = next((c for c in child.children if c.type == "package_identifier"), None)
            rf.package = txt(name_node)
            rf.doc = leading_comment(child, source)
        elif t == "import_declaration":
            for c in child.children:
                if c.type == "import_spec":
                    rf.imports.append(build_import(c))
                elif c.type == "import_spec_list":
                    for spec in c.children:
                        if spec.type == "import_spec":
                            rf.imports.append(build_import(spec))
        elif t == "const_declaration":
            rf.consts.extend(build_consts(child))
        elif t == "var_declaration":
            rf.vars.extend(build_vars(child))
            rf.functions.extend(literal_functions(child))
        elif t == "type_declaration":
            for c in child.children:
                if c.type == "type_spec":
                    rf.types.append(build_type(c, is_alias=False, decl_node=child))
                elif c.type == "type_alias":
                    rf.types.append(build_type(c, is_alias=True, decl_node=child))
        elif t == "function_declaration":
            rf.functions.append(build_function(child, receiver=None))
        elif t == "method_declaration":
            rf.functions.append(build_function(child, receiver=receiver_of(child)))

    return rf
