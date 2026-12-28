"""Picklable dataclasses produced by file_parser (phase-1, per-file, no shared state -- safe
under a ProcessPoolExecutor). No tree-sitter node ever crosses this boundary; resolution.py
turns these into graph nodes/edges once every file has been parsed.

Everything here is what a single tree-sitter parse of one C++ translation unit can know on its
own -- names, types-as-written (text), storage/virtual/const flags, base clauses, template
parameters, call *names* (with receiver/scope). Cross-file decisions (does a base name a
project type? which class owns this out-of-line `Class::method` definition? does this call
resolve to a project method or free function?) are made later, in resolution.py, where all
files are visible at once.

Modelled after the union of the C ingestor (free functions/records/enums/macros/includes) and
the Java ingestor (types-with-members, hierarchy). line_start/line_end are 1-based inclusive
(from tree-sitter node positions), matching the C/Java/Python ingestors; 0 means not captured."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawParameter:
    name: str  # "" for an unnamed prototype parameter
    type: str  # type as written, e.g. "int", "const Shape *", "Point"
    position: int


# (fewest, most) arguments a call may pass, as ONE declaration of a callable says: a default value lowers the
# fewest, `...` or a parameter pack lifts the most (None = no limit). What the callable takes is all its
# declarations' ranges together (resolution.widest), since a default usually stands in the header only. A definition
# that has none but may be declared elsewhere gives no fewest (None): the header may, even one that didn't parse.
ArgRange = tuple[int | None, int | None]
ANY_ARGS: ArgRange = (None, None)  # the parameter list couldn't be read


@dataclass
class RawCall:
    name: str  # the callee's simple name (function/method name, or the created type for `new`)
    receiver: str | None = None
    """The receiver's own simple name for `obj.m()` / `ptr->m()` / `this->m()` ("obj", "ptr",
    "this"), or None for a bare `foo()`, a `Class::m()` qualified call, or a receiver too
    complex to name. resolution.py uses it to prefer resolving against a field's/param's
    declared type."""
    scope: str | None = None  # the last scope segment of a qualified call `A::B::stat()` -> "B"
    qualifier: str | None = None  # the whole written scope when it has several segments (`A::B`) or a root
    # (`::A`, and "::" for a global `::f()`), else None
    is_new: bool = False
    """A constructor call: `new Widget(..)`, or a declaration that constructs (`Widget w(..)`, `Widget w{..}`,
    `auto w = Widget{..}`). `name` is the type's simple name; `receiver_type` the type as written."""
    receiver_type: str | None = None
    """The static type text, as written in a declaration, of what the call is made on: for a member call
    whose receiver is a LOCAL (a local variable, parameter, lambda/catch parameter, range-for variable)
    the declared type (`const Foo &`, `std::unique_ptr<Foo>`, or synthesized for `auto`: `Foo *` for
    `auto p = new Foo`, `std::unique_ptr<Foo>` for `std::make_unique<Foo>`); for a constructor call the
    constructed type (`lib::Foo`). "" = a member call whose receiver's type is unknowable from syntax (an
    `auto x = obj.get()` local, or a receiver expression like `a.b.m()` / `get().m()`): resolution then
    makes no guess. None = not a local: resolution looks the receiver up among the class's fields."""
    type_guess: bool = False
    """`receiver_type` came from `auto x = Foo(..)`, which is a constructor only if `Foo` is a type (it
    may be a function). Resolution trusts it only when it names a project type."""
    arrow: bool = False  # the member call was made through `->` (pointer / smart-pointer receiver)
    args: int | None = None  # how many arguments the call passes (picks among overloads); None = unknown
    is_braced: bool = False  # `Widget w{..}` / `new Widget{..}`: a constructor may take the whole list as one
    ambiguous_args: tuple[str, ...] = ()
    """For a constructor call read off the most vexing parse (`Widget w(buf);`): the bare or qualified
    names in its `(..)` that are not locals. Each may be a value (a construction) or a type (`Widget
    make(Arg);` declares a function); resolution constructs nothing when one names a project type."""
    usings: RawUsings | None = None
    """The lookup context `receiver_type` was written in, when a `using` / namespace alias in the
    callable's BODY is in effect there: the local's declaration point for a local, the call itself for a
    cast or a constructor. None = the callable's own context (`RawMethod.usings`) applies."""
    lines: list[int] = field(default_factory=list)
    """1-based line of the callee identifier (the last name segment of `a::b()`, the field of `o.m()`, the type
    of `new T` / `T x(..)`) at every call site with this call's shape -- one RawCall stands for all of them (see
    collect_calls). The CALLS edge's `lines` call-site evidence."""


@dataclass
class RawMethod:
    name: str  # ctor == class name; dtor == "~Class"
    kind: str  # "ORDINARY" | "CONSTRUCTOR" | "DESTRUCTOR"
    return_type: str | None = None  # None for ctor/dtor
    params: list[RawParameter] = field(default_factory=list)
    is_static: bool = False
    is_virtual: bool = False
    is_const: bool = False
    is_definition: bool = False  # True = has a body (inline, or an out-of-line def)
    takes: ArgRange = ANY_ARGS
    calls: list[RawCall] = field(default_factory=list)  # from the body (definitions only)
    # For an out-of-line `ReturnT Owner::method(...) {..}`: the owning type's simple name and the
    # full written scope chain (["A","B"] for A::B::method). Empty/None for an in-class member.
    owner_name: str | None = None
    owner_scope: list[str] = field(default_factory=list)
    namespace: str = ""  # the `::`-joined namespace the (out-of-line) definition sits in
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    # Template parameters in scope from `template<..>` prefixes on this definition (an out-of-line
    # `template<class T> void Box<T>::m()` carries ["T"]); an in-class method also sees its class's.
    type_parameters: list[str] = field(default_factory=list)
    usings: RawUsings | None = None  # name-lookup context at the definition (see RawUsings)


@dataclass(frozen=True)
class RawUsings:
    """What `using` says about names at a point in the source: the `using X::Y;` declarations and
    `namespace A = X::Y;` aliases in effect there, in source order. They canonicalize a written type
    name (`fs::path` -> `std::filesystem::path`, `Widget` -> `lib::Widget`) before both the project-type
    lookup and the `extern://` key. `using namespace X;` directives are recorded but never applied: a
    directive can't say which namespace a name came from, so `string` under `using namespace std;`
    stays `string`. A definition carries the context of its file/namespace scope; a `using` inside a
    callable's body is block-scoped and rides on the calls it affects (`RawCall.usings`). One instance is
    shared by every definition in the same scope."""

    directives: tuple[str, ...] = ()  # "std"
    declarations: tuple[str, ...] = ()  # "std::string"
    aliases: tuple[tuple[str, str], ...] = ()  # ("fs", "::std::filesystem")


# A namespace-scope `using` / alias target is looked up where it is DECLARED, not where it is used. One
# declared at file scope is stored rooted (`::lib`); one declared inside `app` as `::app::<ANCHOR>::lib`:
# `lib` looked up from `app`'s scopes, innermost first (resolution._lookup_heads). A body `using` stays as
# written: its lookup scope is the caller's own.
ANCHOR = "__auryn_from__"


@dataclass
class RawField:
    name: str
    type: str  # type as written; keeps const/*/&/[]
    is_static: bool = False
    line_start: int = 0
    line_end: int = 0


@dataclass
class RawBase:
    name: str  # base class simple name (generic args stripped)
    access: str  # "public" | "private" | "protected"


@dataclass
class RawType:
    kind: str  # "Class" | "Struct" | "Union" | "Enum"
    name: str
    namespace: str = ""  # "" for the global namespace
    is_scoped: bool = False  # Enum only: `enum class`/`enum struct` (scoped enumerator names)
    type_parameters: list[str] = field(default_factory=list)  # template type params
    bases: list[RawBase] = field(default_factory=list)  # class/struct only (EXTENDS)
    methods: list[RawMethod] = field(default_factory=list)
    fields: list[RawField] = field(default_factory=list)
    enum_members: list[str] = field(default_factory=list)
    nested_types: list["RawType"] = field(default_factory=list)
    is_definition: bool = True  # False = forward declaration (no body)
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    usings: RawUsings | None = None  # the context the class body (so its fields' types) was written in


@dataclass
class RawFunction:
    """A free (non-member) function. Member functions are RawMethod; out-of-line member
    *definitions* are RawMethod too (in RawFile.member_defs), so this stays purely free."""

    name: str
    namespace: str = ""
    return_type: str = ""
    params: list[RawParameter] = field(default_factory=list)
    is_definition: bool = False  # True = has a body; False = prototype
    takes: ArgRange = ANY_ARGS
    calls: list[RawCall] = field(default_factory=list)
    signature: str = ""
    source: str = ""
    doc: str = ""  # shared `doc` property: the leading comment above the declaration, cleaned
    line_start: int = 0
    line_end: int = 0
    type_parameters: list[str] = field(default_factory=list)  # from `template<..>` (see RawMethod)
    usings: RawUsings | None = None


@dataclass
class RawMacro:
    name: str
    is_function_like: bool = False
    source: str = ""
    line_start: int = 0
    line_end: int = 0


@dataclass
class RawInclude:
    path: str  # as written, e.g. "geometry.hpp" or "vector"
    is_system: bool  # True for <...>, False for "..."


@dataclass
class RawFile:
    path: str
    includes: list[RawInclude] = field(default_factory=list)
    macros: list[RawMacro] = field(default_factory=list)
    types: list[RawType] = field(default_factory=list)  # top-level (namespaced or global) types
    functions: list[RawFunction] = field(default_factory=list)  # free functions
    member_defs: list[RawMethod] = field(default_factory=list)  # out-of-line `Class::method` defs
