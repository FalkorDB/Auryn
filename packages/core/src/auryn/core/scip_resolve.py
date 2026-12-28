"""Generic SCIP -> precise CALLS derivation, shared by every language's deep pass (rust-analyzer,
scip-typescript, and future scip-java/scip-go/...). The fast tree-sitter passes resolve CALLS *by
name*, so a method on an untyped/`dyn`/generic receiver, or a cross-module/crate callee, is dropped or
guessed. A SCIP indexer resolves them precisely; this module turns a SCIP index + the fast pass's
callable locations into resolved CALLS edges by **occurrence containment**: a *reference* occurrence of
a callable symbol inside an enclosing callable's source span is attributed to that caller.
Node ids come from the fast pass (`CallableLocation`) -- ids embed only syntactic signatures, so a
deep edge lands on the exact Function/Method node the fast pass authored, with no type inference here.

Language-agnostic by construction: it reads only the standardized SCIP symbol grammar (scip-code.org) --
the 5-part `<scheme> <manager> <package> <version> <descriptor>` string, callables' descriptors ending
`().` -- which every SCIP indexer emits. The per-language runner (producing the `index.scip` bytes) and
the `CallableLocation` bridge live in each language's ingestor; everything here is shared.

Containment matches the file and line span. A language that supplies `CallableLocation.source_range`
also bounds definition and caller attribution by a half-open span with 0-based rows and columns.
Columns must use the indexer's encoding (UTF-8 byte offsets for rust-analyzer).

A language that records each call site's name+line (`CallableLocation.called_sites`) tells a
real call from a value reference via `resolve_calls(require_call_site=True)` -- a reference to a callable on
a line with no syntactic call of that name (`return helper`) is a value use, not a call. A line alone cannot
recognize an ALIASED call (`import {helper as h}; h()` -- SCIP names the occurrence `helper`, the fast parse
`h`) or split two same-name references on one line (`a.run(); return b.run`); both need occurrence COLUMNS.
A language that additionally records each call site's COLUMN (`CallableLocation.call_cols`) gets this: with
columns present, the gate matches a SCIP occurrence to a call site by (line, column) POSITION instead of by
name, so an aliased call (same position, different name) resolves and a same-line value reference (different
column) is filtered. SCIP occurrence columns are indexer-specific (scip-typescript emits UTF-16 code units,
rust-analyzer UTF-8), so a language must record `call_cols` in its own indexer's encoding -- then the join
is a direct integer compare against `Occurrence.start_char`, no conversion here (scip-code.org v2, #802)."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from operator import itemgetter

from auryn.core import scip
from auryn.core.graph_model import GraphEdge

ScipRange = tuple[tuple[int, int], tuple[int, int]]
# Cap on the call-site lines a deep CALLS edge carries (`lines`), the same cap the fast passes use (#950).
MAX_CALL_LINES = 20
_RANGE_START = itemgetter(0)


@dataclass(frozen=True)
class CallableLocation:
    """Where a project callable lives, keyed by its graph node id -- the join the deep (SCIP) pass needs:
    The inclusive line span and optional source range map SCIP occurrences to the fast pass's
    Function/Method node in the same file. A language may also carry per-callable data for its own
    metrics (e.g. Rust's macro call count). `resolve_calls` uses the fields documented here."""

    id: str
    label: str  # "Function" | "Method" -- the node label the deep CALLS edge must point at
    rel_path: str
    line_start: int  # 1-based inclusive (as the fast parsers record them)
    line_end: int
    name: str
    called_names: frozenset[str]  # callee simple names the fast parse saw as CALLS in this body -- lets the
    # deep pass disambiguate same-line callers and recompute unresolved_calls from what SCIP resolved
    called_sites: frozenset[tuple[str, int]] = frozenset()
    """(callee name, callee-identifier line) for EVERY syntactic call the fast parse saw in this body,
    1-based -- the line-precise upgrade of `called_names`. Lets `resolve_calls(require_call_site=True)` tell a
    real call from a value reference by the exact (name, line): `return helper` carries no call site on its
    line, so SCIP's reference to `helper` there is not emitted as a call. Must record every call site's line
    (a call to the same name on two lines needs both). Empty when a language hasn't adopted call-site
    recording -- then the coarser `require_syntactic_call` name gate applies instead. The line is the callee
    *identifier's* line (what SCIP anchors an occurrence to), not the call expression's first line, so a
    multi-line call matches. (Recognizing an ALIASED call, where the SCIP name differs from the fast name,
    needs `call_cols` -- see below and #802.)"""
    call_cols: frozenset[tuple[int, int, str]] = frozenset()
    """(callee-identifier line, callee-identifier start column, fast callee name) for every syntactic call the
    fast parse saw -- the COLUMN-precise upgrade of `called_sites` (#802). When non-empty, `require_call_site`
    matches a SCIP reference to a call site by (line, column) POSITION rather than by (name, line), which lets
    it (a) resolve an ALIASED call (`import {real as alias}; alias()` -- SCIP reports the occurrence at
    `alias`'s position but names it `real`, so the fast name never matches, yet the position does) and (b) tell
    a call from a same-name value reference on the SAME line (`a.run(); return b.run` -- only the call's column
    is recorded). The third element is the name the FAST parse recorded at that site (`alias`, NOT SCIP's
    `real`): the overlay drops a fast edge by the FAST target's name, so an aliased call must mark `alias`
    seen -- else the fast pass's wrong guess (e.g. a same-named function in another module) survives beside the
    correct deep edge. The column MUST be in the SAME position encoding the language's SCIP indexer emits
    (scip-ts = UTF-16 code units, rust-analyzer = UTF-8 bytes) so it compares directly to
    `Occurrence.start_char` with no conversion. Line is 1-based (matching `called_sites`); column is 0-based (as
    SCIP emits). Empty when a language records only lines -- then the (name, line) `called_sites` gate applies."""
    is_interface_method: bool = False
    """True for an interface method SPEC (a signature, no body). SCIP encodes these as *term* descriptors
    (`Type#Method.`, not `Method().`), so the normal callable gate rejects them; when a location sets this,
    `resolve_calls` additionally maps that term form to this node -- so a call through an interface-typed
    receiver (gRPC `stub.Method()`, any `iface.Method()`) resolves to the interface method. Scoped: only
    flagged locations accept the term form, so languages that don't set it are unchanged."""
    excluded_reference_ranges: tuple[ScipRange, ...] = ()
    """Half-open spans of unindexed nested callables: a reference in one cannot belong to an indexed
    caller, even if it overlaps that caller's line span. Rows and columns are 0-based, in the indexer's
    position encoding (e.g. UTF-8 byte columns for rust-analyzer). Applies only to this file."""
    source_range: ScipRange | None = None
    """Optional half-open declaration span with 0-based rows and columns in the indexer's encoding.
    When supplied, a definition or call reference must lie inside the span to match this callable."""
    inner_callable_ranges: tuple[ScipRange, ...] = ()
    """Spans, in the same form, of the INDEXED callables inside this one: a reference in one belongs to the
    inner callable's own location, never to this one, whichever of them the fast parse saw call the name."""
    multi_file: bool = False
    """True when this id has bodies in more than one file even though the producer reports a single location
    for it (C++ keeps one location per free-function id; Java one per repeated type). Its deep CALLS then
    carry `lines: None`, as the fast pass gives them -- the same as when two locations name two files."""
    is_function_value: bool = False
    """True for a function bound to a `const` (`const f = () => {}`, `const g = function () {}`); a `let` / `var`
    can be reassigned, so the producer leaves it unflagged and its calls keep their name edge. SCIP names
    it as a *term* with no `#` owner (`f.`, `Ev/f.`, not `f().`), so the normal callable gate rejects it; when
    a location sets this, `resolve_calls` also maps that term form to this node, in addition to a callable
    symbol (unlike `is_interface_method`, which accepts only the term). Only flagged locations accept the term,
    so a plain `const x = 42` and languages that don't set it are unchanged."""
    name_line: int = 0
    """1-based line of the declared name; 0 when the producer doesn't set it. Consulted only for a location
    flagged `is_function_value`: SCIP anchors the definition at the name, which a line break after `=`
    (`export const f =\\n  async () => {...}`) puts outside the function's span, so a definition on this
    line also matches."""


@dataclass
class DeepCalls:
    """The result of resolving CALLS from a SCIP index against the fast pass's callables."""

    edges: list[GraphEdge]               # resolved intra-project CALLS (resolution="resolved")
    seen_by_caller: dict[str, set[str]]  # caller id -> callee names SCIP IDENTIFIED (resolved in-source OR
    # external). Drives unresolved_calls AND tells the overlay which fast name-CALLS to drop: an identified
    # call is either replaced by a deep edge (in-source) or was a wrong local guess for an external callee
    # (drop it) -- while a NON-identified call (ambiguous same-line def / fn-pointer) keeps its fast edge.
    covered_ids: set[str]                # callable ids SCIP defined (analyzed) -- the overlay scope
    metrics: dict
    impl_edges: list[GraphEdge] = field(default_factory=list)  # method-level IMPLEMENTS (a concrete method ->
    # the interface method it satisfies), emitted only when resolve_calls(emit_implements=True). Kept OUT of
    # `edges` because those are CALLS that drive the overlay's fast-edge drop logic; an IMPLEMENTS edge must
    # not. Lets reachability cross an interface-dispatched call: the call resolves to the interface-method spec
    # (a bodiless dead-end), and this edge bridges to the concrete impls that carry the reaching body.
    # Filled only when resolve_calls(pending_names=...): what `link_indexes` needs to resolve calls BETWEEN
    # indexes of one project (Go: one scip-go run per module) without parsing any index a second time.
    defs: dict[str, CallableLocation] = field(default_factory=dict)  # version-free symbol -> the callable
    # this index DEFINES (pinned ones only)
    ambiguous: set[str] = field(default_factory=set)  # version-free symbols this index defines but couldn't pin
    pending: list[PendingRef] = field(default_factory=list)  # calls to symbols this index doesn't define
    pending_impls: list[tuple] = field(default_factory=list)  # (implementer, implemented): each a
    # CallableLocation this index pinned, or the version-free symbol of one it doesn't define
    # caller id -> the names of its calls no index identified: pending calls that resolved in NO index
    # (filled by `link_indexes`) and calls to a def this index couldn't pin (resolve_calls(pending_names=...)).
    # A same-named call that did resolve must not retire the fast edge this one still needs.
    unlinked: dict[str, set[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class PendingRef:
    """A call this index saw but could not resolve because the callee is defined in no symbol of this index:
    an external call, or a call into another index of the same project. Kept so `link_indexes` can resolve it
    against the other indexes' definitions."""

    caller_id: str
    caller_label: str
    symbol: str      # version-free (`unversioned_symbol`)
    line: int        # 1-based call-site line
    seen_name: str   # the name `seen_by_caller` carries for this call
    iface_term: bool  # an interface-method term reference: not seen/counted unless it resolves (if not, `unlinked`)


# A method/function descriptor in SCIP is `<name> '(' <disambiguator>? ')' '.'` -- it always ends `).`.
# The disambiguator is empty for rust-analyzer / scip-typescript (`name().`) but scip-clang packs an
# overload hash into it (`name(9b79fb6aee4c0440).`). Params end `)` (no dot), terms/arrow-consts `.`,
# types `#`, locals `local N` -- all excluded by the `).` test / stripped by the regex. (Terms that name an
# interface method or a function bound to a variable are admitted separately, for flagged locations only.)
_METHOD_SUFFIX = re.compile(r"\([^()]*\)\.$")


def unversioned_symbol(symbol: str) -> str:
    """`symbol` without its version field (`<scheme> <manager> <package> <version> <descriptor>` ->
    `<scheme> <manager> <package> <descriptor>`), so one index's reference matches another index's definition
    of the same callable. scip-go writes the referencing module's view of the version (from its go.mod, or `.`)
    while the defining module writes its own (git short-sha or `.`). Symbols with fewer fields (`local N`)
    are returned unchanged."""
    parts = symbol.split(" ", 4)
    return " ".join(parts[:3] + parts[4:]) if len(parts) == 5 else symbol


def _is_callable_symbol(symbol: str) -> bool:
    """A SCIP symbol that names a function/method: its descriptor ends `).` (an optional overload
    disambiguator sits inside the parens). Excludes parameters (`...(x)` -- ends `)`, no dot), types
    (`...#`), terms/fields and arrow-function consts (`...name.`), and locals (`local N`). (An arrow-function
    const is a term; `resolve_calls` maps it only to a location flagged `is_function_value`.)"""
    return symbol.endswith(").")


def _is_term_symbol(symbol: str) -> bool:
    """A SCIP *term* descriptor: ends `.` but not `).` (a callable) -- not `#` (a type), `)` (a parameter),
    `/` (a namespace or file) or `:` (an object-literal key), and never a `local N` symbol."""
    return symbol.endswith(".") and not symbol.endswith(").") and not symbol.startswith("local ")


_BACKTICKED = re.compile(r"`(?:[^`]|``)*`")  # a SCIP name quoted in backticks (`` doubles a backtick)


def _has_type_owner(symbol: str) -> bool:
    """A `#` (type owner) in the descriptor, outside backtick-quoted names (a file `src/`a#b.ts`/`)."""
    return "#" in _BACKTICKED.sub("", symbol.split(" ", 4)[-1])


def _is_interface_term_symbol(symbol: str) -> bool:
    """A SCIP *term* descriptor that can name an interface method: `<owner>#<name>.`, a term with a `#` owner
    in the descriptor. This shape is shared with a struct FIELD (`Type#field.`), so it is only ACTED ON when a
    flagged interface-method location at the same line/name exists -- the guard lives at the call site in
    resolve_calls, keeping this a cheap pre-filter."""
    return _is_term_symbol(symbol) and _has_type_owner(symbol)


def _is_free_term_symbol(symbol: str) -> bool:
    """A SCIP *term* descriptor with no `#` (type) owner -- a free term: `<name>.` at file or namespace level, how
    scip-typescript names a function bound to a variable (`src/`m.ts`/f.`, `src/`m.ts`/Ev/twice.`). The shape
    is shared with any other variable (`const x = 42`, a Go package var), so it is only ACTED ON when a
    location flagged `is_function_value` holds it -- the guard lives in resolve_calls, as for interface terms."""
    return _is_term_symbol(symbol) and not _has_type_owner(symbol)


def _term_name(symbol: str) -> str:
    """A term's simple name: its trailing `.` comes off BEFORE a backtick-quoted name is unwrapped
    (`café`. -> café); after it, the dot would hide the quote."""
    return _simple_name(symbol[:-1] if symbol.endswith(".") else symbol)


_SCIP_NAME_ALIASES = {"<constructor>": "constructor"}  # SCIP name -> the name a fast-pass location carries
# scip-typescript names a getter `<get>name`; the fast pass names it `name`. Only the getter: a call through a
# property (`c.send(x)`) reads it, and scip-typescript also references `<set>name` at that position, which
# would otherwise give the call a false edge to the setter.
_SCIP_ACCESSOR_PREFIXES = ("<get>",)


def _fast_name(scip_name: str) -> str:
    """The name a fast-pass location carries for a SCIP definition's simple name: `<constructor>` is
    `constructor`, a getter `<get>send` is `send`, anything else (a setter `<set>send` included) is itself."""
    for prefix in _SCIP_ACCESSOR_PREFIXES:
        if scip_name.startswith(prefix):
            return scip_name[len(prefix):]
    return _SCIP_NAME_ALIASES.get(scip_name, scip_name)


def _is_setter_symbol(symbol: str) -> bool:
    """A scip-typescript setter (`Type#`<set>x`().`). It sits beside the getter at every call through the
    property, but a call never runs it, so its reference is no call at all -- not even an external one."""
    return symbol.endswith(").") and _simple_name(symbol).startswith("<set>")


def _simple_name(symbol: str) -> str:
    """The callee's bare name from a SCIP symbol, across indexers:
    `rust-analyzer cargo crate 1.0 Fast#Run#run().`          -> `run`
    `scip-typescript npm pkg 1.0 src/`lib.ts`/Fast#run().`   -> `run`
    `cxx . pkg v0$ arithmetic/multiply(9b79fb6aee4c0440).`   -> `multiply`
    `scip-typescript npm pkg 1.0 src/`m.ts`/C#`#priv`().`     -> `#priv`  (TS private member)
    `rust-analyzer cargo g 1.0 p/impl#[T][Tr]f().`           -> `f`      (impl owner type(s) stripped)
    `scip-typescript npm p 1.0 `m.ts`/C#`[Symbol.iterator]`().` -> `[Symbol.iterator]` (quoted: kept)
    Takes the descriptor (the 5th space-separated field), strips the trailing `(<disambiguator>?).` method
    group, then returns the last `#`/`/`-delimited component with SCIP's backtick-escaping unwrapped. The
    split respects backticks: a quoted name (a filename, `<constructor>`, `#priv`, `operator()`) may itself
    contain `#`/`/`/`.`, so it is never split."""
    descriptor = _METHOD_SUFFIX.sub("", symbol.split(" ", 4)[-1])
    name = _last_descriptor_component(descriptor)
    # The impl owner-type strip applies ONLY to a bare final component (Rust `impl#[Type][Trait]name`).
    # A backtick-quoted component is a verbatim name that may legitimately contain brackets -- a TS
    # computed method `[Symbol.iterator]`, `#priv`, an operator -- so it is returned intact (#877). After
    # the `().` method suffix is stripped, a quoted final component is exactly the descriptor ending `\``.
    return name if descriptor.endswith("`") else _strip_impl_self_type(name)


# rust-analyzer encodes an impl method's final descriptor component with its bracketed owner type(s):
# an inherent impl is `impl#[Type]name` (one bracket), a TRAIT impl is `impl#[Type][Trait]name` (two).
# The callable's real name is just `name`, so a reference's simple name never matches the fast pass's
# node name unless EVERY leading `[...]` group is stripped -- `impl#[Type]name` was ~65% of project
# method references on a real Rust index (#859), and trait-impl coverage is a stated requirement there.
# No real identifier begins with `[`, so this only fires on these impl shapes (other indexers/langs are
# unaffected). Each group's content is either a bare name or ONE backtick-quoted name (SCIP quotes any
# name with non-identifier chars, doubling internal backticks), so a quoted owner may contain `]` --
# `[`Buffer<[u8; 4]>`]run` -- and an array self type can only arrive quoted (`[`[T; N]`]`), never as
# bare nested brackets.
_IMPL_SELF_TYPE = re.compile(r"^(?:\[(?:`(?:[^`]|``)*`|[^\]`]*)\])+")


def _strip_impl_self_type(name: str) -> str:
    return _IMPL_SELF_TYPE.sub("", name)


def _last_descriptor_component(descriptor: str) -> str:
    """The final `#`/`/`-delimited component of a SCIP descriptor, honoring backtick-escaping (a quoted
    name is wrapped in backticks, with internal backticks doubled, and may contain the separators)."""
    if not descriptor:
        return ""
    if descriptor.endswith("`"):  # a backtick-quoted final component: find its matching opening quote
        i = len(descriptor) - 1
        j = i - 1
        while j >= 0:
            if descriptor[j] == "`":
                k = j
                while k >= 0 and descriptor[k] == "`":
                    k -= 1
                if (j - k) % 2 == 1:  # odd run of backticks ending here -> the opening quote
                    return descriptor[k + 2 : i].replace("``", "`")
                j = k
            else:
                j -= 1
        return descriptor.strip("`")  # malformed -- best-effort
    for idx in range(len(descriptor) - 1, -1, -1):  # bare final component: tail after the last #/ /
        if descriptor[idx] in "#/":
            return descriptor[idx + 1 :]
    return descriptor


def _norm_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _span(loc: CallableLocation) -> int:
    return loc.line_end - loc.line_start


def _in_source_range(loc: CallableLocation, position: tuple[int, int]) -> bool:
    span = getattr(loc, "source_range", None)
    return span is None or span[0] <= position < span[1]


def _merge_ranges(ranges: list[ScipRange]) -> list[ScipRange]:
    """Return sorted, disjoint half-open ranges for predecessor lookup."""
    merged: list[ScipRange] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def resolve_calls(scip_bytes: bytes, locations: list[CallableLocation],
                  *, require_syntactic_call: bool = False, require_call_site: bool = False,
                  emit_self_calls: bool = False, path_prefix: str = "",
                  emit_implements: bool = False,
                  pending_names: "frozenset[str] | None" = None) -> DeepCalls:
    """Derive precise intra-project CALLS from a SCIP index + the fast pass's callable locations.

    A reference occurrence of a callable symbol is attributed to a containing callable (preferring one
    whose fast parse actually called that name, so same-line siblings disambiguate) and resolved to the
    in-source callable the symbol defines (`resolution:"resolved"`). A reference whose symbol isn't
    defined in this project (stdlib / other package) is counted but gets no edge -- the fast pass's
    extern:// placeholder covers it. A symbol with ambiguous definitions leaves the caller's fast
    edge in place and counts as unresolved. `covered_ids` are the callables SCIP analyzed, so the overlay
    touches only those; `seen_by_caller` drives both the unresolved recompute and which fast name-edges
    the overlay drops.

    `require_call_site`: the line-precise successor to `require_syntactic_call`. When True, only emit an edge
    when the fast parse recorded a syntactic call of that exact name on the reference's line
    (`(callee_name, ref_line) in caller.called_sites`). This filters value references precisely -- `return
    helper` on its own line carries no call site there, so SCIP's reference to `helper` is not a call -- and,
    unlike the body-wide name gate, it drops a value reference to a callable whose name happens to match a
    call elsewhere in the body. When the caller ALSO populates `call_cols` (column-precise), the gate matches
    by (line, column) POSITION instead of by (name, line): this additionally recognizes an aliased call (SCIP
    names the occurrence `real`, the fast parse recorded `alias` -- same position, so it resolves) and splits
    a call from a same-name value reference on one line. Requires each caller to populate `called_sites` (and,
    for the column upgrade, `call_cols`); it takes precedence over `require_syntactic_call`. A gated-out
    reference is a value use, so it is dropped entirely -- not counted, and NOT added to `seen_by_caller`
    (which would otherwise make the overlay delete the caller's fast edge of that name with no replacement).

    `require_syntactic_call`: the coarser name-only gate (pre-`called_sites`). When True, only emit an edge
    when the callee's name is one the fast parse recorded as a CALL anywhere in that caller's body
    (`callee in caller.called_names`). A SCIP reference is NOT always a call -- `return helper` /
    `callback(helper)` / `typeof helper` reference a callable as a VALUE -- so without a gate those become
    spurious CALLS edges. Languages that rely on SCIP to surface calls the fast pass can't see at all (Rust
    macro expansions) leave both gates False -- then every reference is treated as a call (nothing is gated,
    so `seen_by_caller` records them all).

    `emit_self_calls`: when True, a call resolved to the ENCLOSING callable yields a self-edge (recursion).
    Languages whose fast pass emits self-CALLS (TypeScript) pass True so the overlay can replace a fast
    recursive edge with a precise one AND so real recursion survives even when a duplicate-named fast guess
    was dropped; languages whose fast pass omits self-CALLS (Rust) leave it False to stay consistent.

    `emit_implements`: when True, derive method-level IMPLEMENTS edges from the SCIP implementation
    relationships (`DeepCalls.impl_edges`): for each (implementer, implemented) symbol pair where BOTH map to
    a fast-pass callable (the concrete method and the interface method it satisfies), emit a concrete ->
    interface IMPLEMENTS edge. This bridges an interface-dispatched call, which resolves only to the bodiless
    interface-method spec, across to the concrete implementations that carry the reaching body -- so
    reachability (CALLS u IMPLEMENTS) can cross the dispatch. Opt-in and scoped by construction to languages
    that flag interface-method locations (only Go today): the interface side of a pair maps to a location only
    when that location set `is_interface_method`, so a language that doesn't flag them emits nothing here.

    `pending_names`: for a project indexed in several parts (Go: one scip-go run per module). Also return what
    `link_indexes` needs to resolve calls BETWEEN the parts: this index's `defs` and `ambiguous` symbols, and
    as `pending` every call whose callee this index doesn't define and whose name is in `pending_names` (the
    project's callable names). The name filter only bounds the list: an external call whose name a project
    callable shares (`Get`, `Error`) is kept too, and simply resolves in no other index. Pending implements
    pairs are not name-filtered. The edges, `seen_by_caller` and metrics returned are exactly those without
    it. None = a single index: nothing extra."""
    documents = scip.parse_index(scip_bytes)
    # `path_prefix` re-bases a SCIP index produced for a SUB-DIRECTORY (e.g. scip-go run per Go module with
    # `--module-root=<dir>`, whose document paths are module-relative) back onto the repo-relative paths the
    # `CallableLocation`s carry, so the containment join lines up. Default "" = the index is already
    # repo-relative (every single-root caller: Rust/TS/Java/C++ and single-module Go) -- no change.
    _prefix = _norm_path(path_prefix).rstrip("/")

    def _doc_path(rel: str) -> str:
        return _norm_path(f"{_prefix}/{rel}") if _prefix else _norm_path(rel)

    by_path: dict[str, list[CallableLocation]] = defaultdict(list)
    excluded_by_path: dict[str, list[ScipRange]] = defaultdict(list)
    for loc in locations:
        path = _norm_path(loc.rel_path)
        by_path[path].append(loc)
        if ranges := getattr(loc, "excluded_reference_ranges", ()):
            excluded_by_path[path].extend(ranges)
    merged_exclusions = {path: _merge_ranges(ranges) for path, ranges in excluded_by_path.items()}

    # (caller id, call-site line, call-site column) -> the FAST callee name recorded there. Built from every
    # location's `call_cols`; drives the column-precise gate (position membership) and supplies the fast name
    # for `seen_by_caller` so the overlay drops an aliased call's wrong fast edge. Empty for languages that
    # record only lines (a leaner duck-typed location may omit `call_cols` entirely -> getattr default).
    call_name_at: dict[tuple[str, int, int], str] = {}
    for loc in locations:
        for site_line, site_col, site_name in getattr(loc, "call_cols", ()):
            call_name_at[(loc.id, site_line, site_col)] = site_name

    def attribute(locs, line_1based, col, callee_name):  # a reference -> its enclosing CALLER
        position = (line_1based - 1, col)
        hits = [loc for loc in locs if loc.line_start <= line_1based <= loc.line_end
                and _in_source_range(loc, position)
                and not any(lo <= position < hi for lo, hi in getattr(loc, "inner_callable_ranges", ()))]
        # prefer a containing callable with a recorded call SITE at this exact position (column-precise and
        # name-agnostic, so an aliased call still attributes), else one the fast parse saw call this name,
        # else innermost -- so a call the fast parse missed still attributes to the tightest enclosing scope.
        pool = ([loc for loc in hits if (loc.id, line_1based, col) in call_name_at]
                or [loc for loc in hits if callee_name in loc.called_names] or hits)
        return min(pool, key=_span) if pool else None

    symbol_to_loc: dict[str, CallableLocation] = {}
    ambiguous_defs: set[str] = set()  # same-line same-name defs we couldn't pin -> leave to the fast pass
    # `pending_names` only: callables this index defines where no fast-pass location matches (e.g. a file
    # the fast pass filtered out). Not a veto inside this index (behaviour unchanged), but exported with
    # `ambiguous` so `link_indexes` never resolves another index's same symbol as if it were the only one.
    unmatched_defs: set[str] = set()
    same_line_defs: dict[tuple[str, str, int], set[str | None]] = defaultdict(set)
    # Every id a symbol's definitions uniquely selected, across ALL documents, and the symbols where one of
    # those selections came from a column among same-line same-name candidates. A column-pinned symbol whose
    # documents select different ids is a conflict the per-line sets above can't see; deciding it after the
    # loop keeps the result independent of document order. (Plain line-only matches keep their old routing.)
    unique_pins: dict[str, set[str]] = defaultdict(set)
    column_pinned: set[str] = set()
    # Free-term symbols each flagged function-value location took. TypeScript gives no column range, so two
    # same-named variables on one line (`namespace A { export const f = () => 1 } namespace B { export const
    # f = 2 }`) both match the one function there; bound to it, a call to the non-function B.f would get a false
    # edge. More than one symbol for one location is ambiguous, decided after the loop like the vetoes above.
    value_terms_by_loc: dict[str, set[str]] = defaultdict(set)
    for doc in documents:
        path = _doc_path(doc.relative_path)
        locs = by_path.get(path, [])
        for occ in doc.occurrences:
            if not occ.is_definition:
                continue
            is_callable = _is_callable_symbol(occ.symbol)
            # An interface method's term descriptor is accepted ONLY for flagged interface-method locations
            # (and a concrete callable only for non-interface ones), so a struct method and a same-named
            # interface method on one line never cross-map, and non-Go languages (no flagged locations) are
            # unchanged. The term's name carries a trailing `.` that `_term_name` takes off.
            is_iface_term = (not is_callable) and _is_interface_term_symbol(occ.symbol)
            # A function bound to a variable (`const f = () => {}`) is a free term (no `#` owner), accepted ONLY for a
            # location flagged `is_function_value` -- so a plain `const x = 42` or a Go package variable (no
            # flagged location) is skipped exactly as before. SCIP defines it at the variable's NAME, which can
            # sit a line above the function the fast pass spans (`const f =\n  async () =>`): `name_line`.
            is_value_term = (not is_callable) and _is_free_term_symbol(occ.symbol)
            if not (is_callable or is_iface_term or is_value_term):
                continue
            nm = _term_name(occ.symbol) if is_iface_term or is_value_term else _simple_name(occ.symbol)
            # scip-typescript names a constructor `<constructor>` and a getter `<get>x`; the fast pass names them
            # `constructor` and `x`. Without this, no `new X()` maps to X's constructor and no
            # `c.x(...)` to its getter: the deep pass counts the call as external and the overlay retires the
            # caller's fast edge with nothing in its place.
            nm = _fast_name(nm)
            def_line = occ.start_line + 1
            hits = [loc for loc in locs if loc.name == nm
                    and (loc.line_start <= def_line <= loc.line_end
                         or (is_value_term and def_line == getattr(loc, "name_line", 0)))
                    and bool(getattr(loc, "is_interface_method", False)) == is_iface_term
                    and (not is_value_term or getattr(loc, "is_function_value", False))]
            if not hits:
                if pending_names is not None and not is_value_term:
                    unmatched_defs.add(occ.symbol)  # defined here, but no fast-pass location holds it
                continue
            position = (occ.start_line, occ.start_char)
            exact = [loc for loc in hits if _in_source_range(loc, position)]
            if len(hits) > 1 and any(getattr(loc, "source_range", None) for loc in hits):
                candidates = same_line_defs[occ.symbol, path, occ.start_line]
                positioned = {loc.id for loc in exact if getattr(loc, "source_range", None) is not None}
                # Record what this occurrence pins: one id, or None when no single span holds it.
                # Two positioned spans both holding it conflict outright. The veto below fires when
                # one symbol's occurrences on this line pin different outcomes; a lone None does not.
                if len(positioned) > 1:
                    candidates.update(positioned)
                else:
                    candidates.add(exact[0].id if len(exact) == 1 else None)
                if len(exact) == 1 and len(positioned) == 1:
                    column_pinned.add(occ.symbol)
            if len(exact) == 1:
                symbol_to_loc[occ.symbol] = exact[0]
                unique_pins[occ.symbol].add(exact[0].id)
                if is_value_term:
                    value_terms_by_loc[exact[0].id].add(occ.symbol)
            else:
                # A plausible in-source definition still hasn't been identified. Keep its fast
                # edge rather than discarding it as external or guessing which location owns it.
                ambiguous_defs.add(occ.symbol)
    # A conflicting fit on one source line invalidates the symbol regardless of document order.
    conflicting = {symbol for (symbol, _, _), candidates in same_line_defs.items() if len(candidates) > 1}
    conflicting |= {symbol for symbol in column_pinned if len(unique_pins[symbol]) > 1}
    conflicting |= {symbol for symbols in value_terms_by_loc.values() if len(symbols) > 1 for symbol in symbols}
    for symbol in conflicting:
        symbol_to_loc.pop(symbol, None)
        ambiguous_defs.add(symbol)
    covered_ids = {loc.id for loc in symbol_to_loc.values()}
    pending: list[PendingRef] = []
    pending_impls: list[tuple] = []

    edges: dict[tuple[str, str], GraphEdge] = {}
    seen_by_caller: dict[str, set[str]] = defaultdict(set)
    ambiguous_calls: dict[str, set[str]] = {}  # caller id -> names of its calls to a same-line ambiguous def
    metrics = {"resolved": 0, "external": 0, "ambiguous": 0, "unattributed": 0}
    for doc in documents:
        path = _doc_path(doc.relative_path)
        locs = by_path.get(path, [])
        excluded = merged_exclusions.get(path, ())
        for occ in doc.occurrences:
            if occ.is_definition:
                continue
            if _is_setter_symbol(occ.symbol):
                # A setter maps to no location (`_fast_name`), so it would otherwise count as an identified
                # external call and mark the property's name seen -- retiring the caller's fast edge even when
                # the getter call beside it is ambiguous and kept its fast edge. Skip it with no side effect.
                continue
            is_callable = _is_callable_symbol(occ.symbol)
            # Accept an interface-method term reference too (an `iface.Method()` dispatch) -- but ONLY when the
            # def side actually tied this term to a flagged interface-method location (`symbol_to_loc` for a
            # resolved one, `ambiguous_defs` for a same-line ambiguous one). A term with no flagged location
            # (e.g. a TypeScript interface-method or field term -- no language but Go emits the flag) must be a
            # COMPLETE no-op here: otherwise its reference would fall through to `target is None` and add the
            # name to `seen_by_caller`, dropping a fast edge with no deep replacement -- a behavior change this
            # flag is meant to isolate to Go (Copilot #896). Strip the term's trailing `.` so the require_call_site
            # gate's (name, line) compare and `seen_by_caller` use the plain method name the fast parse recorded.
            iface_like = (not is_callable) and _is_interface_term_symbol(occ.symbol)
            term_bound = occ.symbol in symbol_to_loc or occ.symbol in ambiguous_defs
            is_iface_term = iface_like and term_bound
            # A function-value term (`const f = () => {}`) likewise counts only when the def side tied it to a flagged
            # location; any other variable reference stays a complete no-op, for the same reason.
            is_value_term = (not is_callable) and term_bound and _is_free_term_symbol(occ.symbol)
            # An interface term this index doesn't define may be another index's interface method: with
            # `pending_names` it is gated like a call and kept as pending, still with no side effect here.
            foreign_iface = iface_like and not is_iface_term and pending_names is not None
            if not (is_callable or is_iface_term or is_value_term or foreign_iface):
                continue
            if excluded:
                position = (occ.start_line, occ.start_char)
                index = bisect_right(excluded, position, key=_RANGE_START) - 1
                if index >= 0 and position < excluded[index][1]:
                    continue
            callee_name = (_term_name(occ.symbol) if is_iface_term or is_value_term or foreign_iface
                           else _simple_name(occ.symbol))
            ref_line = occ.start_line + 1
            ref_col = occ.start_char
            caller = attribute(locs, ref_line, ref_col, callee_name)
            if caller is None:
                if not foreign_iface:
                    metrics["unattributed"] += 1
                continue
            # Gate value references out BEFORE any side effect. `seen_by_caller` drives which fast name-edges
            # the overlay DROPS, so a value use (`return helper`) that reached it would delete a real fast
            # edge -- with no deep replacement if SCIP couldn't resolve the actual call elsewhere. A filtered
            # reference must therefore not be seen, counted, or emitted.
            # `seen_name` is the name the overlay drops a fast edge by -- the FAST callee name at this site, not
            # SCIP's symbol name: for an aliased call they differ (`alias` vs `real`), and the wrong fast guess
            # to drop is named `alias`. In column mode we read it from the call site; otherwise it IS the name.
            seen_name = callee_name
            if require_call_site:
                if getattr(caller, "call_cols", ()):
                    # column-precise: match by POSITION, name-agnostic. Resolves an ALIASED call (SCIP names
                    # the occurrence `real`, the fast parse recorded `alias` -- the position still matches) and
                    # tells a call from a same-name value reference on the SAME line, which (name, line) can't.
                    fast_name = call_name_at.get((caller.id, ref_line, ref_col))
                    if fast_name is None:
                        continue  # no syntactic call at this position -> a value reference, not a call
                    seen_name = fast_name
                elif (callee_name, ref_line) not in caller.called_sites:
                    continue  # line-precise: no syntactic call to this name on this line -> a value reference
            elif require_syntactic_call and callee_name not in caller.called_names:
                continue  # a reference, not a call (value use: `return helper` / `callback(helper)`)
            target = symbol_to_loc.get(occ.symbol)
            if target is None:
                if occ.symbol in ambiguous_defs:
                    metrics["ambiguous"] += 1  # NOT identified: counts as unresolved, fast edge kept
                    if pending_names is not None:  # ...even beside a same-named call another index resolves
                        ambiguous_calls.setdefault(caller.id, set()).add(seen_name)
                    continue
                if pending_names is not None and callee_name in pending_names:
                    pending.append(PendingRef(caller.id, caller.label, unversioned_symbol(occ.symbol), ref_line,
                                              seen_name, foreign_iface))
                if not foreign_iface:
                    seen_by_caller[caller.id].add(seen_name)  # identified external (stdlib / other package)
                    metrics["external"] += 1
                continue
            seen_by_caller[caller.id].add(seen_name)  # SCIP tied a concrete in-source callable to this call
            if target.id == caller.id and not emit_self_calls:
                continue  # self-reference / recursion -- skipped only where the fast pass omits self-CALLS
            key = (caller.id, target.id)
            if key not in edges:
                edges[key] = GraphEdge(
                    "CALLS", caller.label, {"id": caller.id}, target.label, {"id": target.id},
                    {"resolution": "resolved", "lines": []},
                )
                metrics["resolved"] += 1
            edges[key].properties["lines"].append(ref_line)  # call-site evidence, as the fast passes record it

    impl_edges: list[GraphEdge] = []
    if emit_implements:
        # A concrete method's SymbolInformation carries an is_implementation relationship to each interface
        # method it satisfies. Map both symbols through `symbol_to_loc` (the interface side resolves only for a
        # flagged interface-method location, so this is a no-op for non-flagging languages) and emit a
        # concrete -> interface IMPLEMENTS edge. De-dup across documents (scip-go can report the same pair in
        # more than one document) and skip a method that "implements" itself.
        impl_seen: set[tuple[str, str]] = set()
        for doc in documents:
            for implementer_sym, implemented_sym in doc.implementations:
                src = symbol_to_loc.get(implementer_sym)
                dst = symbol_to_loc.get(implemented_sym)
                if (pending_names is not None and (src is None or dst is None)
                        and implementer_sym not in ambiguous_defs and implemented_sym not in ambiguous_defs):
                    pending_impls.append((src or unversioned_symbol(implementer_sym),
                                          dst or unversioned_symbol(implemented_sym)))
                if src is None or dst is None or src.id == dst.id:
                    continue
                k = (src.id, dst.id)
                if k in impl_seen:
                    continue
                impl_seen.add(k)
                impl_edges.append(GraphEdge(
                    "IMPLEMENTS", src.label, {"id": src.id}, dst.label, {"id": dst.id},
                    {"resolution": "resolved"},
                ))

    _finish_lines(edges, locations)
    result = DeepCalls(list(edges.values()), dict(seen_by_caller), covered_ids, metrics, impl_edges)
    if pending_names is not None:
        result.defs = {unversioned_symbol(sym): loc for sym, loc in symbol_to_loc.items()}
        result.ambiguous = {unversioned_symbol(sym)
                            for sym in ambiguous_defs | (unmatched_defs - symbol_to_loc.keys())}
        result.pending = pending
        result.pending_impls = pending_impls
        result.unlinked = ambiguous_calls  # unidentified here: like an unlinked call, it keeps its fast edge
    return result


def _finish_lines(edges: dict[tuple[str, str], GraphEdge], locations) -> None:
    """Sort, de-dup and cap each edge's call-site `lines`. A caller id several files define (two `fn main`, a
    Go `init` per file, or one location flagged `multi_file`) is one node, and a line means nothing without
    its file: such edges carry `lines: None`, as the fast passes give them -- an explicit null, so this deep
    write clears rather than keeps a value on the merged edge."""
    caller_files: dict[str, set[str]] = defaultdict(set)
    # getattr: a language may pass its own duck-typed location class (Rust does) without this field.
    multi_file = {loc.id for loc in locations if getattr(loc, "multi_file", False)}
    for loc in locations:
        caller_files[loc.id].add(_norm_path(loc.rel_path))
    for (caller_id, _), edge in edges.items():
        lines = sorted(set(edge.properties["lines"]))[:MAX_CALL_LINES]
        single = len(caller_files[caller_id]) == 1 and caller_id not in multi_file
        edge.properties["lines"] = lines if single else None


def link_indexes(results: "list[DeepCalls]", locations, *, emit_self_calls: bool = False) -> None:
    """Resolve the calls BETWEEN several indexes of one project, in place. Each result came from
    resolve_calls(pending_names=...) on one index; a pending call whose version-free symbol exactly one
    other index defines becomes a deep CALLS edge of the result that saw it (and stops counting as
    external), and a pending implements pair becomes an IMPLEMENTS edge. A symbol two indexes define with
    different callables, or that any index defines but couldn't pin (or locate), resolves nowhere -- as
    within one index. A pending call that resolves nowhere is recorded in its result's `unlinked`, so the
    caller can keep that call's fast edge even when a same-named call of the same caller did resolve.
    No index is parsed again."""
    claimed: dict[str, set[str]] = defaultdict(set)
    loc_of: dict[str, CallableLocation] = {}
    unpinned: set[str] = set()
    for dc in results:
        unpinned |= dc.ambiguous
        for sym, loc in dc.defs.items():
            claimed[sym].add(loc.id)
            loc_of[sym] = loc
    defined = {sym: loc_of[sym] for sym, ids in claimed.items() if len(ids) == 1 and sym not in unpinned}
    for dc in results:
        edges: dict[tuple[str, str], GraphEdge] = {}
        for ref in dc.pending:
            target = defined.get(ref.symbol)
            if target is None:
                # an interface term too: it has no deep replacement, so a same-named resolved call of this
                # caller must not retire the fast edge it would have kept
                dc.unlinked.setdefault(ref.caller_id, set()).add(ref.seen_name)
                continue
            dc.seen_by_caller.setdefault(ref.caller_id, set()).add(ref.seen_name)
            if not ref.iface_term:
                dc.metrics["external"] -= 1  # counted external by its own index; it is a project callee
            if target.id == ref.caller_id and not emit_self_calls:
                continue
            key = (ref.caller_id, target.id)
            if key not in edges:
                edges[key] = GraphEdge("CALLS", ref.caller_label, {"id": ref.caller_id}, target.label,
                                       {"id": target.id}, {"resolution": "resolved", "lines": []})
                dc.metrics["resolved"] += 1
            edges[key].properties["lines"].append(ref.line)
        _finish_lines(edges, locations)
        dc.edges.extend(edges.values())
        impl_seen = {(str(e.from_key.get("id")), str(e.to_key.get("id"))) for e in dc.impl_edges}
        for a, b in dc.pending_impls:
            src = defined.get(a) if isinstance(a, str) else a
            dst = defined.get(b) if isinstance(b, str) else b
            if src is None or dst is None or src.id == dst.id or (src.id, dst.id) in impl_seen:
                continue
            impl_seen.add((src.id, dst.id))
            dc.impl_edges.append(GraphEdge("IMPLEMENTS", src.label, {"id": src.id}, dst.label, {"id": dst.id},
                                           {"resolution": "resolved"}))
