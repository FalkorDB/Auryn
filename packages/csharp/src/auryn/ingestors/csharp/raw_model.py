"""Plain, picklable dataclasses forming the phase-1/phase-2 boundary (see the C#
ingestor plan's "Extraction pipeline" section).

file_parser.parse_file() builds these directly from tree-sitter nodes, one process
per file. Once built, no tree-sitter node ever crosses the ProcessPoolExecutor
boundary -- only these plain dataclasses do, which is what makes them safely
picklable. resolution.py (running back in the main process once every file is
parsed) is the only code that reads them.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawAttribute:
    name: str
    arguments: list[str] = field(default_factory=list)


@dataclass
class RawParameter:
    name: str
    type: str
    direction: str  # "VALUE" | "REF" | "OUT" | "IN" | "PARAMS"
    position: int
    has_default: bool
    attributes: list[RawAttribute] = field(default_factory=list)


@dataclass
class RawCall:
    name: str
    receiver: str | None = None
    """The receiver expression's own simple name, when it's a bare identifier or
    `this` (e.g. "_service" for `_service.GetById()`, "this" for `this.GetById()`,
    None for a bare `GetById()` call or a receiver too complex to name simply, e.g.
    chained member access). resolution.py uses this to prefer resolving against the
    receiver's declared field/property type over a same-type-name coincidence --
    see its docstring for why that matters."""
    receiver_local: bool = False
    """The receiver names a local variable or parameter of the enclosing member (incl. a
    lambda/local-function parameter, a foreach/catch/pattern/out variable) -- so it shadows any
    same-named field, and is never itself a type name."""
    receiver_type: str | None = None
    """For a local receiver: its static type text as declared (`Foo x`, `foreach (Foo f ...)`,
    `out Foo x`, `is Foo f`) or as syntactically inferable for `var` (`new Foo<T>()`, a cast,
    `as Foo`, a string literal). None when it can't be inferred (`var x = Make()`) -- such a call
    is left unresolved rather than guessed."""
    receiver_type_variable: bool = False
    """The local receiver is typed with a generic type parameter of an enclosing LOCAL function
    (`void L<T>(T x) { x.M(); }`) -- a type variable, so neither a project nor an external type."""
    chained: bool = False
    """The receiver is an expression too complex to name (`a.B().C()`): `receiver` is None as for a
    bare `C()`, but the call is a member of something other than the caller's own type."""
    arg_count: int = 0
    """Arguments at the call site -- disambiguates an untyped-receiver call by arity."""
    http_url: str | None = None  # request URL/route when this is an HttpClient call (ADR 0006)
    http_method: str | None = None  # GET/POST/… derived from the HttpClient method name
    line: int = 0
    """1-based line of the callee identifier (`b` in a call split as `a` then `.b()` on the next line; the method name of a generic call) -- the
    CALLS edge's `lines` call-site evidence; 0 when not captured."""


@dataclass
class RawMethod:
    name: str
    kind: str  # "ORDINARY" | "CONSTRUCTOR" | "DESTRUCTOR" | "OPERATOR"
    accessibility: str
    modifiers: list[str] = field(default_factory=list)
    return_type: str | None = None
    parameters: list[RawParameter] = field(default_factory=list)
    attributes: list[RawAttribute] = field(default_factory=list)
    source: str = ""
    doc: str = ""
    """Leading documentation comment (incl. `///` XML docs), markers stripped -- the
    natural-language half of the `doc + source` document the embedding layer embeds.
    See core.docstrings and docs/graph-model.md's shared `doc` property."""
    type_parameters: list[str] = field(default_factory=list)
    """The method's own generic type parameters (`T` in `void M<T>(T x)`): a receiver typed
    `T` is a type variable, never an external type to placeholder. (A local function's are
    tracked per call: RawCall.receiver_type_variable.)"""
    is_extension: bool = False
    """An extension method (`this` on its first parameter): callable on an instance with one
    argument fewer than it declares."""
    line_start: int = 0
    line_end: int = 0
    """The method's lines, 1-based, its attributes included (0: unknown) -- what maps coverage to it."""
    calls: list[RawCall] = field(default_factory=list)
    """Every call invoked in this method's body -- best-effort structural fact
    gathered while we still have the AST; resolution.py is what turns one into an
    actual DEPENDS_ON edge (or drops it, unresolved)."""


@dataclass
class RawProperty:
    name: str
    accessibility: str
    type: str
    has_getter: bool
    has_setter: bool
    is_auto_implemented: bool
    is_static: bool = False
    attributes: list[RawAttribute] = field(default_factory=list)


@dataclass
class RawField:
    name: str
    accessibility: str
    type: str
    is_readonly: bool = False
    is_const: bool = False
    is_static: bool = False
    attributes: list[RawAttribute] = field(default_factory=list)


@dataclass
class RawEvent:
    name: str
    accessibility: str
    type: str
    is_static: bool = False
    attributes: list[RawAttribute] = field(default_factory=list)


@dataclass
class RawEnumMember:
    name: str
    value: str | None = None


@dataclass
class RawType:
    kind: str  # "Class" | "Interface" | "Struct" | "Enum" | "Record" | "Delegate"
    name: str
    namespace: str  # "" for the global namespace
    accessibility: str = "internal"
    modifiers: list[str] = field(default_factory=list)
    type_parameters: list[str] = field(default_factory=list)
    base_list: list[str] = field(default_factory=list)
    """Simple names only (generic args/qualifiers already stripped in file_parser,
    where the AST is still available) -- unresolved as EXTENDS vs IMPLEMENTS until
    resolution.py's project-wide type index exists."""
    base_refs: list[str] = field(default_factory=list)
    """base_list as written (namespace/alias qualifier and generic arguments kept), same order --
    so a receiver lookup can resolve `Alpha.Base<int>` in the declaring file's scope, by arity."""
    is_value_type: bool = False  # "record struct" / "readonly record struct"
    reading: int = 0
    """Which reading of the file this is from: above 0, what an `#else` or `#elif` adds to the earlier ones,
    whose properties the graph keeps. Set on top-level types only."""
    line_start: int = 0  # the declaration's lines, 1-based (0: unknown)
    line_end: int = 0
    underlying_type: str | None = None  # Enum only
    return_type: str | None = None  # Delegate only
    positional_parameters: list[RawParameter] = field(default_factory=list)  # Record only
    attributes: list[RawAttribute] = field(default_factory=list)
    source: str = ""
    doc: str = ""
    """Leading documentation comment (incl. `///` XML docs), markers stripped -- see
    RawMethod.doc / core.docstrings for the shared `doc` property."""
    using_namespaces: list[str] = field(default_factory=list)
    """Namespaces imported by `using` directives of the enclosing `namespace X { using Y; ... }`
    block(s) -- visible only to the types declared in that block, unlike RawFile's top-level ones.
    Set on top-level types only (a nested type sees its outermost type's)."""
    using_aliases: dict[str, str] = field(default_factory=dict)
    """`using Alias = Target;` directives of the enclosing namespace block(s), as using_namespaces."""
    using_statics: list[str] = field(default_factory=list)
    """`using static T;` types of the enclosing namespace block(s), as using_namespaces."""
    nested_types: list[RawType] = field(default_factory=list)
    methods: list[RawMethod] = field(default_factory=list)
    properties: list[RawProperty] = field(default_factory=list)
    fields: list[RawField] = field(default_factory=list)
    events: list[RawEvent] = field(default_factory=list)
    enum_members: list[RawEnumMember] = field(default_factory=list)


@dataclass
class RawFile:
    path: str
    using_namespaces: list[str] = field(default_factory=list)
    """Namespaces imported by the file's top-level (compilation-unit) `using` directives -- visible
    to every type in the file. Aliases and `using static` excluded; a namespace block's own usings
    live on its types (RawType.using_namespaces)."""
    using_aliases: dict[str, str] = field(default_factory=dict)
    """Top-level `using Alias = Target;` -> {"Alias": "Target"}."""
    using_statics: list[str] = field(default_factory=list)
    """Types of the top-level `using static T;` directives: their static methods are called bare."""
    global_usings: list[str] = field(default_factory=list)
    """The subset of using_namespaces declared `global using` -- visible in every file of the project."""
    global_aliases: dict[str, str] = field(default_factory=dict)
    """`global using Alias = Target;` -- an alias visible in every file of the project."""
    global_statics: list[str] = field(default_factory=list)
    """The subset of using_statics declared `global using static` -- visible in every file."""
    types: list[RawType] = field(default_factory=list)
