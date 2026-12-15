"""Picklable dataclasses produced by file_parser (phase-1, per-file, no shared state -- safe
under a ProcessPoolExecutor). No tree-sitter node ever crosses this boundary; resolution.py
turns these into graph nodes/edges once every file has been parsed.

Everything here is what a single tree-sitter parse of one .go file can know on its own --
names, types-as-written (text), the *unqualified/qualified type-reference names* a signature or
field mentions (`type_refs`, computed from the AST so named return values and `pkg.Type`
qualifiers are handled precisely), and call *names* with their receiver identifier. Cross-file
decisions (does a bare name resolve to a project type in this package? does `m.Model` name a
project package's type? does `s.Put()` land on the receiver type's method?) are made later, in
resolution.py, where all files -- and thus the whole package set -- are visible at once.

Go-specific shape vs Java's raw_model:
- A **method is a top-level func with a receiver** (Go doesn't nest methods in the type body),
  so `RawFunction` carries an optional `RawReceiver`; resolution attaches it to its receiver
  type. Interface method *specs* live on the interface `RawType` (`methods`) instead.
- Structs carry `embeds` (anonymous/embedded fields) -> the Go-specific EMBEDS edge.
- `RawType.kind` is "Struct" | "Interface" | "TypeAlias" (named non-struct/non-interface types
  and `type X = Y` aliases both fold into TypeAlias).

line_start/line_end are 1-based inclusive (matching the Java/C/Python ingestors); 0 means not
captured."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawParameter:
    name: str  # "" for an unnamed parameter (interface method specs, `func(int)`, results)
    type: str  # type as written, e.g. "*Store", "[]string", "map[string]int", "m.Model"
    position: int
    is_variadic: bool = False  # `nums ...int`


@dataclass
class RawCall:
    name: str  # the callee's simple name (bare func name, or the selector's field)
    receiver: str | None = None
    """The operand identifier when the call is `x.name()` and `x` is a bare identifier ("s" for
    `s.Put()`, "model" for `model.New()`); None for a bare `foo()`. resolution.py uses it to
    decide between a receiver/param/field-typed method call and a package-qualified function
    call. A receiver too complex to name (a chained selector like `a.b.c()`) yields no RawCall."""
    http_url: str | None = None  # request URL/route when this is an HTTP-client call (ADR 0006:
    # `http.Get/Post(url)`, `http.NewRequest(method, url, ...)`) -> a route-keyed APIEndpoint placeholder
    http_method: str | None = None  # GET/POST/... when derivable; None -> ANY at stitch
    lines: list[int] = field(default_factory=list)
    """1-based line of the callee identifier at every call site with this call's shape (one RawCall stands for
    all of them, see collect_calls) -- the CALLS edge's `lines` call-site evidence."""


@dataclass
class RawRoute:
    """An HTTP route REGISTRATION the server declares (ADR 0006), from a router call like
    `r.GET("/products", h.List)`, `http.HandleFunc("/", home)`. The handler reference is resolved
    in resolution.py to the Method/Function that EXPOSES the route-keyed APIEndpoint."""
    http_method: str  # GET/POST/... from the verb-named registration; "ANY" for HandleFunc/Handle
    route: str  # the route path literal as written ("/products")
    handler_name: str | None = None  # the handler ref's simple name (`home`, or `List` for `h.List`)
    handler_receiver: str | None = None  # the handler ref's operand when `recv.Name` (`h`); None if bare
    router_receiver: str | None = None  # the router var the route was registered on (`apiv2` in
    # `apiv2.HandleFunc(...)`); used to prepend any subrouter/group path prefix to `route`
    prefix: str = ""  # the (sub)router mount prefix resolution.py reconstructs for `router_receiver`
    # (e.g. "/api/v2"); SET idempotently -- NEVER prepended into `route`, which must stay the literal as
    # written so re-running resolution (stream_apply diffs nodes then edges) yields a stable endpoint id.


@dataclass
class RawField:
    name: str
    type: str  # type as written
    type_refs: list[str] = field(default_factory=list)  # project-type refs, "Name" or "pkg.Name"
    line_start: int = 0
    line_end: int = 0


@dataclass
class RawReceiver:
    name: str  # the receiver variable, e.g. "s" (Go's `this`); "" if omitted (`func (Store) F()`)
    type_name: str  # the receiver's owner type name, stripped of `*` and generic args ("Store")
    is_pointer: bool = False  # `func (s *Store)` vs `func (s Store)`
    type_arity: int = 0  # generic args on the receiver type (`Stack[T, U]` -> 2): with type_name, the owner
    # type's id up to its kind, so a method's id is derivable from this file alone (incremental.py)


@dataclass
class RawFunction:
    name: str
    receiver: RawReceiver | None = None  # None -> free Function; set -> Method on receiver.type_name
    parameters: list[RawParameter] = field(default_factory=list)
    return_type: str = ""  # result as written ("", "int", "(int, error)", "*Store")
    type_refs: list[str] = field(default_factory=list)
    """Project-type references this callable makes: parameter types + result types + in-body
    construction sites (`Store{}` / `&Store{}` composite literals and `new(Store)`). Each is a
    "Name" (same-package) or "pkg.Name" (qualified) string; resolution turns the resolvable ones
    into DEPENDS_ON edges. Go has no constructor to CALL, so a construction site is modelled as a
    *type dependency*, the idiomatic analog of Java's `new X()` -> CALLS-a-constructor."""
    calls: list[RawCall] = field(default_factory=list)
    routes: list[RawRoute] = field(default_factory=list)  # ADR 0006: HTTP routes this body registers
    subrouters: list[tuple[str, str | None, str]] = field(default_factory=list)
    """ADR 0006 cross-language HTTP seam -- the sub-mounts this body declares, each `(var, base, prefix)`:
    `apiv2 := r.PathPrefix("/api/v2").Subrouter()` -> `("apiv2", "r", "/api/v2")`; gin/echo
    `v2 := r.Group("/api/v2")` likewise. `base` is the router the mount hangs off (another local
    subrouter var, or a parameter -- the inter-procedural case), None for a bare mount. resolution.py
    composes these (chaining `base`) to reconstruct each route's full path prefix."""
    router_forwards: list[tuple[str, str | None, int, str]] = field(default_factory=list)
    """ADR 0006 -- call sites that pass a (sub)router this body knows onward to another function, each
    `(callee_name, callee_receiver, arg_index, arg_var)`: `a.registerBoardsRoutes(apiv2)` ->
    `("registerBoardsRoutes", "a", 0, "apiv2")`. Lets resolution.py propagate a mount prefix into the
    helper functions that actually register the routes on the forwarded router parameter (the dominant
    real-world Go idiom). Only args naming a local subrouter var or this body's own parameter are kept."""
    local_vars: dict = field(default_factory=dict)  # name -> owner type for `x := new(T)`/`&T{}`/`T{}`;
    # lets resolution type a local-var receiver (e.g. an HTTP handler ref `svc.H` where `svc := new(S)`)
    local_values: frozenset = frozenset()
    """Every name this body binds (its receiver, parameters, results, `:=`/`var` locals, range and
    nested-literal parameters, and local `type` declarations), function-wide. A selector call whose
    operand is one of them is never a call through an imported package of the same name (`yaml := load();
    yaml.Decode()`) nor on a same-named package-level var (`type c = T; c.M(c{})`), so resolution.py
    dispatches it as neither -- function-wide is conservative: no edge, never a wrong one."""
    call_sites: list[tuple[str, int]] = field(default_factory=list)
    """(callee simple name, callee-identifier 1-based line) for EVERY syntactic call in this body -- the
    deep (SCIP) pass's line-precise call-site gate (`CallableLocation.called_sites`). UNLIKE `calls`, this
    records calls through an unnameable receiver too (`svc.store.Put()` -- a chained selector `calls` omits),
    so scip-go's resolution of those method dispatches survives `require_call_site`; and it is NOT deduped
    (the same name called on two lines keeps both). Kept separate from `calls` precisely so the fast
    resolver never sees a chained-selector call as a bare `Put()` and mis-binds it to a package function."""
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    deferred_generic_sites: list[tuple[str, int, str]] = field(default_factory=list)
    """(callee, identifier line, possible type argument) awaiting a package-level type lookup.
    These ambiguous brackets are not fast calls; only SCIP may resolve them into call edges."""


@dataclass
class RawTypeMethod:
    """A method *spec* declared inside an interface body (name + signature, no body/calls)."""

    name: str
    parameters: list[RawParameter] = field(default_factory=list)
    return_type: str = ""
    doc: str = ""
    line_start: int = 0
    line_end: int = 0


@dataclass
class RawType:
    kind: str  # "Struct" | "Interface" | "TypeAlias"
    name: str
    type_parameters: list[str] = field(default_factory=list)
    fields: list[RawField] = field(default_factory=list)  # struct only
    embeds: list[str] = field(default_factory=list)
    """Embedded/anonymous members -> the EMBEDS edge: struct anonymous fields (`Base`, `*Base`,
    `pkg.Base`) and interface embedded interfaces (`Reader`, `io.Reader`). Each a "Name" or
    "pkg.Name" ref string; resolution keeps only those naming a project type."""
    methods: list[RawTypeMethod] = field(default_factory=list)  # interface method specs only
    underlying: str | None = None  # TypeAlias: the aliased/underlying type as written
    is_alias: bool = False  # TypeAlias: True for `type X = Y`, False for a defined named type
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0


@dataclass
class RawConst:
    name: str
    value: str = ""  # the RHS expression text, "" if elided (iota continuation)
    line_start: int = 0
    line_end: int = 0


@dataclass
class RawVar:
    """A package-level `var name T` with an explicit type. Not a graph node: resolution reads it
    only to type a call's receiver (`client.Do()` on `var client *http.Client`)."""

    name: str
    type: str  # type as written, e.g. "*http.Client"


@dataclass
class RawImport:
    path: str  # the import path with quotes stripped, e.g. "github.com/acme/proj/model"
    alias: str | None = None  # explicit alias (`m "..."`), else None (defaults to path's last seg)
    is_dot: bool = False  # `. "..."`: its names are used unqualified (`alias` stays None)
    is_blank: bool = False  # `_ "..."`: imported for its side effects, binds no name (`alias` stays None)


@dataclass
class RawFile:
    path: str
    package: str = ""  # the declared package name (`package store` -> "store")
    doc: str = ""  # the package comment directly above the `package` clause (go/doc's rule), cleaned
    imports: list[RawImport] = field(default_factory=list)
    types: list[RawType] = field(default_factory=list)
    functions: list[RawFunction] = field(default_factory=list)  # free funcs AND methods
    consts: list[RawConst] = field(default_factory=list)
    vars: list[RawVar] = field(default_factory=list)  # package-level, explicitly typed only
