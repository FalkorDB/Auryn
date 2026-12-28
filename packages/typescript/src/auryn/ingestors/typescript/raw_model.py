"""Picklable dataclasses produced by file_parser (phase-1, per-file, no shared state -- safe
under a ProcessPoolExecutor). No tree-sitter node ever crosses this boundary; resolution.py
turns these into graph nodes/edges once every file has been parsed.

Everything here is what a single tree-sitter parse of one JS/TS file can know on its own --
names, types-as-written (text), the bare type names an annotation mentions, modifiers, and
call/import *names*. Cross-file decisions (does this import resolve to a project module? is
this call a local function or a method on a known type?) are made later, in resolution.py,
where all files are visible at once.

line_start/line_end are 1-based inclusive line ranges, mirroring the C/Python ingestors so
consumers see the same location properties across languages. 0 means "not captured".
`type` is the annotation text exactly as written ("" when absent -- e.g. any JS binding);
`type_refs` are the bare type-identifier names within it (for REFERENCES resolution)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawParameter:
    name: str
    type: str  # annotation as written, e.g. "Store", "number[]", "string | null"; "" if none
    position: int
    optional: bool = False  # `x?: T` or has a default
    is_rest: bool = False  # `...args: T[]`
    type_refs: list[str] = field(default_factory=list)  # bare type names the annotation mentions


@dataclass
class RawCall:
    name: str  # the callee's simple name (property/identifier at the call site)
    receiver: str | None = None
    """The receiver expression's own simple name when it's a bare identifier or `this`
    (e.g. "store" for `this.store.put()` collapses to receiver "store"? -- no: we record the
    *immediate* object's simple name: "this" for `this.save()`, "store" for `store.put()`,
    None for a bare `foo()` or a receiver too complex to name simply). resolution.py uses it
    to prefer resolving against a field/param's declared type over a name coincidence."""
    is_new: bool = False  # `new Widget()` -- resolves against a constructor/class
    http_url: str | None = None  # request URL/route when this is an HTTP-client call (fetch/axios/$.ajax…)
    http_method: str | None = None  # GET/POST/… when derivable (verb-named call or options); None -> GET at stitch
    line: int = 0  # 1-based line of the callee *identifier* (what SCIP anchors an occurrence to), for the
    # deep pass's line-precise call-site gate; 0 means "not captured"
    col: int = 0  # 0-based UTF-16 column of the callee identifier (scip-typescript's occurrence encoding), for
    # the deep pass's COLUMN-precise gate -- resolves aliased imports + same-line same-name calls (#802)
    is_jsx: bool = False
    """A JSX element (`<Card />`, `<Layout.Header>`): React invokes the component, so it is a call site of
    the component function. Only component tags are recorded -- a lowercase `<div>` is an intrinsic host
    element and a fragment has no name. `line`/`col` point at the tag-name identifier, as for a call."""
    member_callee: bool = False
    """The callee was a member expression -- `x.m()`, `a.b.m()`, `x().m()`, `a[0].m()` -- even when the
    object was too complex to name, leaving `receiver` None. Module-scope resolution refuses to treat
    such a call as a bare function reference: Modules are not deep-pass callers, so a guessed edge
    there is never retired (PR #854 review)."""
    handler_args: list = field(default_factory=list)
    """Handlers REGISTERED by this call: `[(binding_name | None, handler_callable_simple_name)]` -- the
    callable values of an object-literal argument (`addService(svc, {charge: ChargeHandler})` ->
    `[("charge", "ChargeHandler")]`; shorthand `{convert}` -> `[("convert", "convert")]`). A generic
    registration signal the gRPC / HTTP / event seams consume: resolution resolves each handler name to a
    node id and records it on the REGISTRAR's Module node as a `handler_registrations` list entry -- on the
    registrar (re-emitted) side so an incremental resync stays correct, with no new edge type. Anonymous
    (arrow/function-expression) values are skipped -- no name to resolve."""
    register_target: str | None = None
    """Text of the registration call's first argument that is neither the handler object nor an inline
    function -- the gRPC service descriptor (`pkg.PaymentService.service`), an HTTP route, an event name.
    The seam reads the service/route out."""
    arg_count: int | None = None  # how many arguments the call passes; None when a spread hides it
    bound: tuple[str, str] | None = None
    """What the called name -- the receiver, for `x.m()` -- is bound to inside the callable: a module's export,
    or scopes.LOCAL for a parameter, a variable or a nested function. None: nothing there declares it, so the
    module's own names (`RawFile.names`) decide. See scopes.py."""
    receiver_rebound: bool = False
    """`x` in `x.m()` is declared inside the callable's body (a callback's parameter): not the callable's own."""


@dataclass
class RawParameterized:
    """Shared shape of the two callable kinds (function + method). Not emitted directly."""

    name: str
    params: list[RawParameter] = field(default_factory=list)
    return_type: str = ""  # as written; "" if no annotation
    return_type_refs: list[str] = field(default_factory=list)
    is_async: bool = False
    calls: list[RawCall] = field(default_factory=list)
    """Every call/`new` in the body -- best-effort structural fact gathered while the AST is
    here; resolution.py turns one into a CALLS edge or drops it, unresolved."""
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0


FUNCTION_VALUE_KINDS = {"arrow_function": "ARROW", "function_expression": "FUNCTION_EXPR"}
"""tree-sitter node type -> RawFunction.kind for a function bound to a variable (`const f = () =>`,
`const g = function () {}`). The parser reads the keys; the deep pass flags these kinds `is_function_value`."""


@dataclass
class RawFunction(RawParameterized):
    kind: str = "FUNCTION"  # "FUNCTION" (function decl) | "ARROW" | "FUNCTION_EXPR"
    is_exported: bool = False
    namespace: str = ""  # enclosing namespace path: "Ev.Inner" for a member of `namespace Ev { namespace Inner
    # {...} }`, "" at top level. Part of the node id (ids.qualified), never of `name`
    name_line: int = 0  # 1-based line of the variable name for a `const f = () =>` / `= function` value -- where
    # SCIP anchors its definition, which Prettier can put a line above the function (`const f =\n  async () =>`).
    # 0 for a function declaration, whose name is inside its own span
    declaration: str = "const"  # "const" | "let" | "var" for a function bound to a variable (meaningless for a
    # declaration). Defaults to `const` so a cached parse from before this field keeps flagging its function values.
    # Only a `const` always holds the function it was declared with: a `let` / `var` can be reassigned


@dataclass
class RawMethod(RawParameterized):
    kind: str = "METHOD"  # "METHOD" | "CONSTRUCTOR" | "GETTER" | "SETTER"
    accessibility: str = "public"  # "public" | "private" | "protected"
    is_static: bool = False
    is_abstract: bool = False


@dataclass
class RawProperty:
    name: str
    type: str = ""  # as written; "" if none
    type_refs: list[str] = field(default_factory=list)
    accessibility: str = "public"
    is_static: bool = False
    is_readonly: bool = False
    is_optional: bool = False


@dataclass
class RawClass:
    name: str
    is_abstract: bool = False
    is_exported: bool = False
    type_parameters: list[str] = field(default_factory=list)
    extends: list[str] = field(default_factory=list)  # simple base names (TS: at most one)
    implements: list[str] = field(default_factory=list)  # simple interface names
    methods: list[RawMethod] = field(default_factory=list)
    properties: list[RawProperty] = field(default_factory=list)
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    namespace: str = ""  # enclosing namespace path (see RawFunction.namespace)


@dataclass
class RawInterface:
    name: str
    is_exported: bool = False
    type_parameters: list[str] = field(default_factory=list)
    extends: list[str] = field(default_factory=list)  # interfaces can extend many
    methods: list[RawMethod] = field(default_factory=list)  # method_signature (no body)
    properties: list[RawProperty] = field(default_factory=list)
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    namespace: str = ""  # enclosing namespace path (see RawFunction.namespace)


@dataclass
class RawEnum:
    name: str
    is_const: bool = False
    is_exported: bool = False
    members: list[str] = field(default_factory=list)
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    namespace: str = ""  # enclosing namespace path (see RawFunction.namespace)


@dataclass
class RawTypeAlias:
    name: str
    value: str  # aliased type as written
    is_exported: bool = False
    type_refs: list[str] = field(default_factory=list)  # bare type names the alias mentions
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    namespace: str = ""  # enclosing namespace path (see RawFunction.namespace)


@dataclass
class RawImport:
    module: str  # the module specifier exactly as written, e.g. "./store", "lib"
    kind: str  # "named" | "default" | "namespace" | "side_effect" | "reexport"
    names: list[str] = field(default_factory=list)  # imported/re-exported local names
    line_start: int = 0
    renamed: dict[str, str] = field(default_factory=dict)  # local name -> exported name, for `{ A as B }`


@dataclass
class RawFile:
    path: str
    dialect: str = "ts"  # "ts" | "js" -- how much type info the file can carry
    is_declaration: bool = False  # a `.d.ts` file
    has_error: bool = False  # tree-sitter found a syntax error (broken/mid-edit code)
    imports: list[RawImport] = field(default_factory=list)
    classes: list[RawClass] = field(default_factory=list)
    interfaces: list[RawInterface] = field(default_factory=list)
    enums: list[RawEnum] = field(default_factory=list)
    type_aliases: list[RawTypeAlias] = field(default_factory=list)
    functions: list[RawFunction] = field(default_factory=list)
    module_calls: list[RawCall] = field(default_factory=list)
    """Call sites in module-scope code -- top-level statements, non-function `const` initializers,
    `export default <expr>`, and the anonymous callbacks inside them (`describe(() => it(...))`,
    `createRoot(el).render(<App />)`). The Module is their CALLS source, as for Python's top-level code.
    Bodies of declared callables (function declarations, `const f = () => ...`, class members) are
    excluded -- they are their own callers."""
    names: dict[str, tuple[str, str]] = field(default_factory=dict)
    """What each module-level name is bound to: a module's export (an import or a `require`), or scopes.LOCAL
    for a value with no node of its own (`const run = wrap(f)`). Functions and classes have nodes: not here."""
    default_exports: dict[str, tuple[str, str]] = field(default_factory=dict)
    """What its default export is or wraps, and the other modules' defaults it passes on
    (scopes.FileScopes.default_exports)."""
    is_script: bool = False  # no import/export/require (scopes.FileScopes): declares_globals, but for the suffix

    @property
    def declares_globals(self) -> bool:
        """Whether its top-level names are global: a script, and not in a file that Node always reads as a module.
        Read from the path when used: files with the same content share one cached RawFile."""
        return self.is_script and not self.path.endswith((".mjs", ".cjs", ".mts", ".cts"))
