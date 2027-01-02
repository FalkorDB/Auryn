"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file/cross-module decisions a single file can't -- materializing the `mod` tier,
re-attaching each `impl`/`trait` block's methods to the type they belong to, resolving
IMPLEMENTS/EXTENDS and parameter/return/field type references to project types, and best-effort
call resolution.

Rust differs from the Java/C# template in one structural way this pass handles: a type's methods
do not live inside the type -- they live in separate `impl` blocks (an `impl Circle` and an
`impl Shape for Circle` both bind methods to `Circle`, and either may sit in another file). So
methods are indexed by their resolved owning type, and a method's receiver-typed calls read that
owning struct's fields (plus the method's own params) to type the receiver.

Name-based only -- this is the fast tree-sitter engine, so every CALLS edge is stamped
`resolution="name"`. A future deep rust-analyzer/rustc pass would re-emit the same node ids with
a stronger provenance (the two-phase model). Ambiguous or unresolved references produce no edge
rather than a wrong guess -- the same trade-off as the Java/C#/PL-SQL ingestors. An unknown-receiver
method call narrows same-named candidates by ARITY first (Rust has no overloading, so a method with
a different parameter count can never be the target, #872), and a std method of the same name
and arity (`Option::map`, `HashSet::insert`) counts as one more candidate, since an untyped
receiver may well be a std type; what stays ambiguous is dropped."""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from functools import lru_cache

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_refs_value
from auryn.ingestors.rust import cargo, ids
from auryn.ingestors.rust.raw_model import RawCall, RawConst, RawFunction, RawImpl, RawType, SourceRange

# ADR 0004 -- classifying an unresolved (nameable) call. A path whose leading segment is one of
# these std crates is a terminal stdlib symbol (origin="stdlib"); anything else external is
# origin="external" (the candidate a sibling repo could later define). A path rooted at one of
# `_PROJECT_PATH_ROOTS` is project-relative, so a miss there is intra-project dangling, not
# external -- left dropped (no placeholder).
_STDLIB_ROOTS = frozenset({"std", "core", "alloc"})
_PROJECT_PATH_ROOTS = frozenset({"crate", "self", "super", "Self"})
# The primitive types, which a path call can name as an owner (`u64::max(a, b)`, `str::len(s)`).
_PRIMITIVE_TYPES = frozenset(
    {"i8", "i16", "i32", "i64", "i128", "isize", "u8", "u16", "u32", "u64", "u128", "usize",
     "f32", "f64", "bool", "char", "str"}
)
# Tokens that appear in type text but never name a project type (primitives + type keywords). A
# name that isn't a project type simply won't be in the type_index, so this is only a fast skip.
_NON_TYPE_TOKENS = frozenset(
    {
        "i8", "i16", "i32", "i64", "i128", "isize",
        "u8", "u16", "u32", "u64", "u128", "usize",
        "f32", "f64", "bool", "char", "str",
        "dyn", "impl", "mut", "ref", "as", "where", "Self", "self",
    }
)
# Methods of the std types and traits an untyped receiver most often is, with the argument counts
# (receiver excluded) their method-call form takes: Option/Result, iterators, slices and
# collections, strings, numbers, the common derive and conversion traits, cells, locks, atomics,
# channels, io and paths. The fast pass types only fields and params, so a let-binding or a chained
# receiver (`xs.iter().map(f)`) is untyped. When a project method shares a name AND an arity with
# one of these, the std method is a second candidate the project index can't list; taking the
# project method as the "unique" match sent every `.map(` in a repo to its one project `map`. Such a
# call is ambiguous -> no edge (the deep pass resolves it). The arity keeps names std can't take
# resolvable: a 3-arg `t.iter(a, b, c)` is never `<[T]>::iter()`. Typed receivers, `self.m()` and
# path calls never read this table. Format: `name:arity[,arity...]`, whitespace-separated.
_STD_METHOD_SPEC = """
    and:1 and_then:1 as_deref:0 as_deref_mut:0 as_mut:0 as_ref:0 copied:0 cloned:0 err:0 expect:1
    expect_err:1 filter:1 flatten:0 get_or_insert:1 get_or_insert_with:1 insert:1,2 inspect:1
    is_err:0 is_none:0 is_ok:0 is_some:0 is_some_and:1 is_none_or:1 is_ok_and:1 map:1 map_err:1
    map_or:2 map_or_else:2 ok:0 ok_or:1 ok_or_else:1 or:1 or_else:1 replace:1,2 take:0,1
    transpose:0 unwrap:0 unwrap_err:0 unwrap_or:1 unwrap_or_default:0 unwrap_or_else:1
    unwrap_unchecked:0 xor:1 zip:1

    all:1 any:1 by_ref:0 chain:1 collect:0 count:0 cycle:0 enumerate:0 filter_map:1 find:1
    find_map:1 flat_map:1 fold:2 for_each:1 fuse:0 into_iter:0 last:0 len:0 map_while:1 max:0,1
    max_by:1 max_by_key:1 min:0,1 min_by:1 min_by_key:1 next:0 next_back:0 next_if:1 nth:1
    nth_back:1 partition:1 peek:0 peekable:0 position:1 product:0 reduce:1 rev:0 rfind:1 rfold:2
    rposition:1 scan:2 size_hint:0 skip:1 skip_while:1 step_by:1 sum:0 take_while:1 try_fold:2
    try_for_each:1 unzip:0 is_sorted:0 is_sorted_by:1 is_sorted_by_key:1

    append:1 as_mut_ptr:0 as_mut_slice:0 as_ptr:0 as_slice:0 back:0 back_mut:0 binary_search:1
    binary_search_by:1 binary_search_by_key:2 capacity:0 chunks:1 chunks_exact:1 clear:0 concat:0
    contains:1 copy_from_slice:1 dedup:0 dedup_by:1 dedup_by_key:1 drain:1 ends_with:1 extend:1
    extend_from_slice:1 fill:1 first:0 first_mut:0 front:0 front_mut:0 get:0,1 get_mut:0,1
    get_unchecked:1 get_unchecked_mut:1 is_empty:0 iter:0 iter_mut:0 join:0,1 last_mut:0 pop:0
    pop_back:0 pop_front:0 push:1 push_back:1 push_front:1 remove:1 reserve:1 reserve_exact:1
    resize:2 resize_with:2 retain:1 retain_mut:1 reverse:0 rotate_left:1 rotate_right:1
    shrink_to_fit:0 sort:0 sort_by:1 sort_by_key:1 sort_unstable:0 sort_unstable_by:1
    sort_unstable_by_key:1 split_at:1 split_at_mut:1 split_first:0 split_last:0 split_off:1
    starts_with:1 swap:1,2 swap_remove:1 to_vec:0 truncate:1 windows:1

    contains_key:1 difference:1 entry:1 first_key_value:0 get_key_value:1 intersection:1
    into_keys:0 into_sorted_vec:0 into_values:0 is_disjoint:1 is_subset:1 is_superset:1 keys:0
    last_key_value:0 or_default:0 or_insert:1 or_insert_with:1 pop_first:0 pop_last:0 range:1
    symmetric_difference:1 union:1 values:0 values_mut:0

    as_bytes:0 as_str:0 bytes:0 char_indices:0 chars:0 eq_ignore_ascii_case:1 into_boxed_str:0
    into_bytes:0 is_alphabetic:0 is_alphanumeric:0 is_ascii:0 is_ascii_digit:0
    is_char_boundary:1 is_digit:1 is_numeric:0 is_whitespace:0 lines:0 parse:0 push_str:1
    repeat:1 replacen:3 rsplit:1 split:1 split_once:1 split_whitespace:0 splitn:2
    strip_prefix:1 strip_suffix:1 to_ascii_lowercase:0 to_ascii_uppercase:0 to_digit:1
    to_lowercase:0 to_uppercase:0 trim:0 trim_end:0 trim_matches:1 trim_start:0

    abs:0 ceil:0 checked_add:1 checked_div:1 checked_mul:1 checked_sub:1 clamp:2 count_ones:0
    floor:0 is_nan:0 leading_zeros:0 pow:1 round:0 saturating_add:1 saturating_sub:1 signum:0
    sqrt:0 to_be_bytes:0 to_le_bytes:0 trailing_zeros:0 wrapping_add:1 wrapping_mul:1
    wrapping_sub:1

    borrow:0 borrow_mut:0 clone:0 clone_from:1 cmp:1 deref:0 deref_mut:0 eq:1 fmt:1 ge:1 gt:1
    hash:1 into:0 le:1 lt:1 ne:1 partial_cmp:1 to_owned:0 to_string:0 try_into:0

    compare_exchange:4 fetch_add:2 fetch_and:2 fetch_or:2 fetch_sub:2 into_inner:0
    is_finished:0 load:1 lock:0 read:0,1 recv:0 send:1 set:1 store:2 try_lock:0 try_read:0
    try_recv:0 try_send:1 try_write:0 upgrade:0 write:0,1

    display:0 exists:0 extension:0 file_name:0 flush:0 parent:0 read_exact:1 read_line:1
    read_to_end:1 read_to_string:1 to_path_buf:0 to_str:0 write_all:1 write_fmt:1
"""
_STD_METHOD_ARITIES: dict[str, frozenset[int]] = {
    name: frozenset(int(a) for a in arities.split(","))
    for name, arities in (entry.split(":") for entry in _STD_METHOD_SPEC.split())
}


@dataclass
class _TypeEntry:
    type_id: str
    kind: str  # "Struct" | "Enum" | "Interface" | "TypeAlias"
    name: str
    scope_id: str
    scope_label: str  # "Module" | "Project"
    file_id: str
    raw: RawType
    uses: tuple[str, ...] = ()  # its scope's `use` paths: a trait default method's path calls read them
    _type_uses: tuple[str, ...] | None = None  # `_type_uses(raw, uses)`, computed once (`_type_uses_of`)
    qualified: str = ""  # `crate::module::Type` (`_qualified`); its methods are named under it
    loader_walk: _AliasWalk | None = None  # only on a shared binding's copy, never the indexed type


@dataclass
class _Callable:
    id: str
    label: str  # "Function" | "Method"
    scope_id: str
    self_type_id: str | None  # owning type id for a method; None for a free function
    owner_label: str | None  # owning type kind for HAS_METHOD; None for a free function
    owner_id: str | None
    raw: RawFunction
    file_id: str = ""  # the File that DEFINES this callable (per-file provenance for delta-sync, ADR 0005)
    impl_generics: tuple[str, ...] = ()  # generics from the enclosing impl block (`impl<T> Foo<T>`),
    # merged with the method's own + owning-type generics when flagging dynamic dispatch (#792)
    impl_alias_ids: tuple[str, ...] = ()  # the aliases an `impl P` bound through (P = Pool): DEPENDS_ON
    # edges, so retargeting P re-resolves this method's file (each alias is a reverse-dependency handle)
    uses: tuple[str, ...] = ()  # the enclosing scope's `use` paths: `use crate::util as u; u::f()`
    qualified: str = ""  # `crate::module::function` | `crate::module::Type::method` (`_qualified`)
    impl_scope: str | None = None  # a method's `_restricted_scope`
    enclosing: "_Callable | None" = None  # the callable whose macro call holds this function


@dataclass
class _External:
    """ADR 0004: a nameable but unresolved callee -- a placeholder keyed by its cross-repo
    linkage. `eid` is `extern://rust/<qualified>` (the placeholder node id AND its linkage_key),
    so a later ingest of the defining repo heals the call onto the real definition."""
    eid: str
    label: str  # "Function" (`a::b::f()` into a module) | "Method" (`recv.m()` / `Type::m()`)
    name: str  # the short callee name
    qualified: str  # the `::`-joined path a consumer wrote
    origin: str  # "stdlib" | "external"
    extra: dict = field(default_factory=dict)  # extra CALLS-edge props (e.g. receiver_type)


@dataclass
class _Collected:
    # Cargo tier (issue #5). Crate/Package are aggregation nodes authored by their member files --
    # path-derived props + File-DEFINES provenance, exactly like Module -- so delta-sync GCs them by
    # refcount. (Manifest-only facts -- edition/version/deps -- are layered on by git_sync's reconcile.)
    package_nodes: dict = field(default_factory=dict)  # package_id -> (name, dir)
    crate_nodes: dict = field(default_factory=dict)    # crate_id -> (name, kind, dir, package_id)
    crate_defs: set = field(default_factory=set)       # (file_id, crate_id): File-DEFINES-Crate
    package_defs: set = field(default_factory=set)     # (file_id, package_id): File-DEFINES-Package
    module_ids: set = field(default_factory=set)
    module_nodes: list = field(default_factory=list)  # (mid, segment, dotted, is_declaration)
    module_edges: list = field(default_factory=list)  # (rel, parent_label, parent_id, mid)
    module_defs: set = field(default_factory=set)  # (file_id, mid): File-DEFINES-Module provenance,
    #   one per declaring file (a `mod x;`/`mod x{}` occurrence), so the delta-sync engine can GC a
    #   Module whose last declaring file is removed/renamed -- exactly as it does for types/fns/consts.
    types: list = field(default_factory=list)  # _TypeEntry
    funcs: list = field(default_factory=list)  # (scope_id, scope_label, file_id, RawFunction, uses)
    consts: list = field(default_factory=list)  # (scope_id, scope_label, file_id, RawConst)
    impls: list = field(default_factory=list)  # (file_id, RawImpl)


@dataclass
class RustGraphIndex:
    """Rust resolution tables seeded from the GRAPH for the NON-emit files (ADR 0005), so
    `resolve_incremental` can resolve an emit file's cross-module/crate refs/calls without
    re-parsing the project. Types come back as lightweight `_TypeEntry` stubs (scope/file blank --
    only id/kind/name + fields are needed to point an edge at a non-emit target, or to type a
    receiver whose method an emit `impl` provides). Reconstructed by `rust.incremental.read_rust_index`."""

    types: list = field(default_factory=list)          # _TypeEntry stubs (non-emit types)
    func_by_name: dict = field(default_factory=dict)   # name -> [(func_id, scope_id)]
    method_by_name: dict = field(default_factory=dict)  # name -> [(owner_type_id, method_id, owner_name, param_count, takes_self, reach)]
    # Segments of project MODULES declared by surviving (non-emit) files. The `_external_path` guard
    # drops a call whose leading segment names a project module (an intra-project ref), so this set must
    # span the WHOLE project -- emit modules alone (c.module_nodes) would miss a module declared in a
    # non-emit file (e.g. clap's `mod str`), wrongly materializing `str::from_utf8` as an extern the full
    # path drops (incremental != full).
    project_module_names: set = field(default_factory=set)
    # Crate names of the surviving files' crates (path-derived, like `_crate_names`): a `use dep::util as u`
    # is spelled out only for a workspace crate `dep`, so this set too must span the whole project.
    crate_names: set = field(default_factory=set)
    # `(declared module scope id, loaded file's scope id)` of the surviving files' `#[path]` modules
    # (`path_module_aliases`), read back from their File nodes' hidden `_path_modules`.
    path_modules: list = field(default_factory=list)
    # Explicit imports in declaring scopes, so shared #[path] loaders can agree on a type.
    path_imports: list = field(default_factory=list)
    module_ids: set[str] = field(default_factory=set)
    editions: dict = field(default_factory=dict)


def make_type_stub(type_id: str, kind: str, name: str, fields: list, type_parameters=(),
                   aliased: str = "", alias_specialization: str = "", scope_id: str = "",
                   uses=(), qualified: str = "") -> _TypeEntry:
    """A lightweight `_TypeEntry` for a NON-emit type the seed provides: id/kind/name (to point an
    edge at it) + `fields` (name/type) so an emit method whose receiver is this type can still resolve
    field-typed calls + `type_parameters` so an emit method on this (generic) receiver still flags
    dynamic dispatch exactly as a full ingest would (incremental == full, #792) + `uses` (a struct's
    `_type_uses`) so its field types and alias target read names where it is declared + `qualified` so
    an emit method is named under it as in a full ingest. Never emitted."""
    return _TypeEntry(type_id=type_id, kind=kind, name=name, scope_id=scope_id, scope_label="",
                      file_id="", uses=tuple(uses), qualified=qualified or name, raw=RawType(kind=kind, name=name, fields=fields,
                                              type_parameters=list(type_parameters), aliased=aliased,
                                              alias_specialization=alias_specialization))


def _impl_method_id(owner_id: str, impl: RawImpl, method: RawFunction, walk: _AliasWalk) -> str:
    return ids.method_id(
        owner_id, method.name, [p.type for p in method.parameters], trait_name=impl.trait_name,
        specialization=(impl.self_specialization, impl.trait_specialization, *walk.specializations),
    )


def with_macro_functions(fns) -> Iterator[RawFunction]:
    """`fns` and every function written inside their macro calls, at any depth."""
    stack = list(reversed(list(fns)))
    while stack:
        fn = stack.pop()
        yield fn
        stack.extend(reversed(fn.macro_functions))


def macro_function_ids(outer_id: str, outer: RawFunction) -> Iterator[tuple[str, RawFunction, str]]:
    """`(id, function, enclosing callable's id)` of every function inside `outer`'s macro calls. Scoped
    under the enclosing callable, so `register`'s `id` is not the module's own `id`."""
    stack = [(outer_id, fn) for fn in reversed(outer.macro_functions)]
    while stack:
        parent_id, fn = stack.pop()
        fid = ids.function_id(parent_id, fn.name, [p.type for p in fn.parameters])
        yield fid, fn, parent_id
        stack.extend((fid, inner) for inner in reversed(fn.macro_functions))


def resolve(raw_files, project_id: str, *, editions=None) -> Iterator[GraphNode | GraphEdge]:
    yield from _resolve(raw_files, project_id, seed=None, editions=editions)


def resolve_incremental(emit_raws, project_id: str, index: RustGraphIndex) -> list:
    """Emit graph items for ONLY `emit_raws`, resolving cross-module/crate refs/calls against
    `index` (graph-seeded non-emit symbols) merged with the emit files' own. The blast-radius
    analogue of resolve() (ADR 0005): same emitters, indices seeded rather than whole-project."""
    return list(_resolve(emit_raws, project_id, seed=index, editions=index.editions))


@dataclass(frozen=True)
class CallableLocation:
    """Where a project callable lives, keyed by its graph node id -- the join the deep (rust-analyzer /
    SCIP) pass needs. Structurally matches core.scip_resolve.CallableLocation (id/label/rel_path/1-based
    line span/name/called_names), which `resolve_calls` consumes by duck-typing -- declared standalone
    (not a subclass) so importing this fast-pass module never requires core.scip_resolve, keeping the fast
    graph buildable even against an older auryn-core. Adds Rust's `macro_calls`: call-like sites inside
    macro invocations the fast parse can't name (not in `called_names`; counted, not parsed as RawCalls);
    the deep pass reconciles these against SCIP's macro-expanded refs when recomputing unresolved_calls
    (git_sync._recompute_unresolved)."""

    id: str
    label: str  # "Function" | "Method"
    rel_path: str
    line_start: int  # 1-based inclusive
    line_end: int
    name: str
    called_names: frozenset[str]
    macro_calls: int = 0
    excluded_reference_ranges: tuple[SourceRange, ...] = ()
    source_range: SourceRange | None = None
    inner_callable_ranges: tuple[SourceRange, ...] = ()  # its macro functions': a call there is theirs


def callable_locations(raw_files, project_id: str, *, editions=None) -> list[CallableLocation]:
    """Every project callable's (graph id, file, 1-based line span, name). Reuses the SAME collection
    and id functions as `resolve()` so the ids are byte-identical -- deep-pass CALLS edges built from
    these land on the real nodes the fast pass authored (ids embed only syntactic signatures, never
    resolved types, so this needs no type inference)."""
    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))
    c = _Collected()
    fid_to_path: dict[str, str] = {}
    cid_of_fid: dict[str, str] = {}
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        fid_to_path[fid] = _norm(rf.path)
        ct = cargo.crate_target_for_path(rf.path)
        cid = ids.crate_id(project_id, ct.package_dir, ct.kind, ct.name)
        cid_of_fid[fid] = cid
        _collect_file(rf, cid, fid, c)

    type_index: dict[str, list[_TypeEntry]] = defaultdict(list)
    for e in c.types:
        type_index[e.name].append(e)
    project_modules = {segment for _mid, segment, _dotted, _decl in c.module_nodes}

    _, path_parents = _index_path_modules(raw_files, project_id, type_index, c.module_ids, editions)
    out: list[CallableLocation] = []

    def add(node_id: str, label: str, file_id: str, raw) -> None:
        inner = ((fid, "Function", fn) for fid, fn, _ in macro_function_ids(node_id, raw))
        for cid, kind, fn in ((node_id, label, raw), *inner):
            out.append(CallableLocation(cid, kind, fid_to_path.get(file_id, ""),
                                        fn.line_start, fn.line_end, fn.name,
                                        frozenset(c.name for c in fn.calls), fn.unresolved_macro_calls,
                                        fn.nested_function_ranges, fn.source_range,
                                        tuple(m.source_range for m in fn.macro_functions)))

    for e in c.types:  # trait-declared methods bind to the Interface itself (mirror of _resolve)
        if e.kind != "Interface":
            continue
        for m in e.raw.trait_methods:
            add(ids.method_id(e.type_id, m.name, [p.type for p in m.parameters]), "Method", e.file_id, m)
    for (impl_file_id, _, impl, _), owner, walk, qualified in _bound_impls(
            c, type_index, project_modules, path_parents):
        if owner is None:
            # Foreign-type impl (#861): key the methods under the SAME per-crate stub id the full
            # pass authors, so deep-pass CALLS edges land on the real nodes (byte-identical ids).
            if qualified is None:
                continue
            stub_tid = ids.foreign_type_id(cid_of_fid.get(impl_file_id, ""), qualified)
            for m in impl.methods:
                add(_impl_method_id(stub_tid, impl, m, walk), "Method", impl_file_id, m)
            continue
        for m in impl.methods:
            add(_impl_method_id(owner.type_id, impl, m, walk), "Method", impl_file_id, m)
    for scope_id, _scope_label, fid, fn, _uses in c.funcs:
        add(ids.function_id(scope_id, fn.name, [p.type for p in fn.parameters]), "Function", fid, fn)
    return out


def _resolve(raw_files, project_id: str, seed: "RustGraphIndex | None", editions=None) -> Iterator[GraphNode | GraphEdge]:
    # Stable path order so a symbol DEFINED in several files (multi-binary crates: several
    # crate-root `fn main`) reduces to an order-INDEPENDENT winner -- identical here and in
    # resolve_incremental's subset, the precondition for incremental == full (ADR 0005).
    raw_files = sorted(raw_files, key=lambda rf: _norm(rf.path))

    # -- files + Cargo tier (issue #5) -----------------------------------------------------
    # Each file is mapped BY ITS PATH ALONE (cargo.crate_target_for_path -- no manifest/source) to
    # the crate it compiles into; that crate is the file's SCOPE ROOT, so two crates' identically
    # named items no longer collide. Path-only is what keeps a full ingest and an incremental resync
    # computing the identical ids (the delta callbacks have no source) -- the precondition for the
    # differential oracle. Package/Crate are authored here with id-derived props + File-DEFINES
    # provenance, so delta-sync refcount-GCs them like Module (manifest facts are layered on later).
    file_ids: dict[str, str] = {}
    crate_id_of: dict[str, str] = {}        # file path -> owning crate id (the scope root)
    crate_name_of_fid: dict[str, str] = {}  # file id   -> owning crate name (for ADR 0004 linkage)
    crate_id_of_fid: dict[str, str] = {}    # file id   -> owning crate id (foreign-stub keying, #861)
    c = _Collected()
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        file_ids[rf.path] = fid
        # `_path_modules`: the file's out-of-line module declarations, for a resync's seed (hidden; None when
        # there are none, so a resync clears a stale list).
        pairs = path_module_aliases(rf, project_id, include_identity=True)
        yield GraphNode("File", {"id": fid}, {
            "name": _basename(rf.path), "path": _norm(rf.path),
            "_path_modules": [f"{declared}\t{target}" for declared, target in pairs] or None,
            "_path_imports": _loader_imports(rf, project_id, pairs) or None,
        })
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": fid})

        ct = cargo.crate_target_for_path(rf.path)
        pid = ids.package_id(project_id, ct.package_dir)
        cid = ids.crate_id(project_id, ct.package_dir, ct.kind, ct.name)
        # Display/linkage name: the target's crate name, but the REPO-ROOT crate (no package dir, so
        # no manifest to read a name from) takes the project name -- the best guess a cross-repo
        # consumer would write, and nicer than the "crate" layout placeholder. (The id slug keeps the
        # path-derived form; git_sync's reconcile overrides the name from `[package].name`.)
        cname = _crate_display_name(ct, project_id)
        crate_id_of[rf.path] = cid
        crate_name_of_fid[fid] = cname
        crate_id_of_fid[fid] = cid
        c.package_nodes.setdefault(pid, (_package_name(ct.package_dir, project_id), ct.package_dir))
        c.crate_nodes.setdefault(cid, (cname, ct.kind, ct.package_dir, pid))
        c.crate_defs.add((fid, cid))
        c.package_defs.add((fid, pid))

    # -- collect every scope's items (crate-root scope = Crate; each file/inline `mod` = Module)
    for rf in raw_files:
        cid = crate_id_of[rf.path]
        _collect_file(rf, cid, file_ids[rf.path], c)

    # Cargo-tier nodes + backbone + provenance. Props are id-derived (name/kind follow from the id),
    # so a crate/package authored by several files reduces to one identical node -- the same
    # precondition the Module tier relies on for exclusion from the co-DEFINER closure.
    for pid in sorted(c.package_nodes):
        pname, pdir = c.package_nodes[pid]
        yield GraphNode("Package", {"id": pid}, {"name": pname, "qualified_name": pdir or pname, "path": pdir})
        yield GraphEdge("HAS_PACKAGE", "Project", {"id": project_id}, "Package", {"id": pid})
    for cid in sorted(c.crate_nodes):
        cname, ckind, _cdir, pid = c.crate_nodes[cid]
        yield GraphNode("Crate", {"id": cid}, {"name": cname, "kind": ckind, "qualified_name": f"{cname} ({ckind})"})
        yield GraphEdge("HAS_TARGET", "Package", {"id": pid}, "Crate", {"id": cid})
    for fid, pid in sorted(c.package_defs):
        yield GraphEdge("DEFINES", "File", {"id": fid}, "Package", {"id": pid})
    for fid, cid in sorted(c.crate_defs):
        yield GraphEdge("DEFINES", "File", {"id": fid}, "Crate", {"id": cid})

    for mid, segment, dotted, _is_decl in c.module_nodes:
        # Props are FULLY id-derived (name/qualified_name follow from `mid`), so a module authored by
        # several files reduces to the identical node no matter which wins -- the precondition for
        # excluding Module from the co-DEFINER closure (RUST_SPEC.aggregation_labels). `is_declaration`
        # (author-dependent: `mod x;` vs `mod x {}`) is intentionally NOT stored on the graph node.
        yield GraphNode("Module", {"id": mid}, {"name": segment, "qualified_name": dotted})
    for rel, parent_label, parent_id, mid in c.module_edges:
        yield GraphEdge(rel, parent_label, {"id": parent_id}, "Module", {"id": mid})
    # File→Module provenance (ADR 0005): the ownership handle the delta-sync engine GCs a Module by,
    # one edge per declaring file (co-contributor closure). Emitted in both full and incremental
    # (this is `_resolve`), so a from-scratch graph carries it too and the two stay byte-identical.
    for fid, mid in sorted(c.module_defs):
        yield GraphEdge("DEFINES", "File", {"id": fid}, "Module", {"id": mid})

    # -- indexes ---------------------------------------------------------------------------
    # Per-module crate-relative path, so a real callable's cross-repo linkage_key matches what a
    # consumer writes (ADR 0004): `crate::mod::fn` for a free function, `Type::method` for a method
    # -- where `crate` is now the callable's OWN crate name (crate_name_of_fid), not the project
    # name, so a workspace's distinct crates get distinct linkage keys. project_modules lets the
    # placeholder guard tell an external crate path from a leading project-module segment.
    dotted_by_id = {mid: dotted for mid, _segment, dotted, _decl in c.module_nodes}
    project_modules = {segment for _mid, segment, _dotted, _decl in c.module_nodes}
    # Seed the project-module set with modules declared by NON-emit files, so the `_external_path` guard
    # recognizes an intra-project module (e.g. clap's `mod str`) declared outside the emit set -- else the
    # incremental materializes a `str::from_utf8` placeholder the full path drops (incremental != full).
    if seed is not None:
        project_modules |= seed.project_module_names
    workspace_crates = _crate_names(rf.path for rf in raw_files) | (seed.crate_names if seed is not None else set())
    emitted_externs: set[str] = set()  # placeholder ids already emitted this pass (dedup)

    type_index: dict[str, list[_TypeEntry]] = defaultdict(list)
    for e in c.types:
        e.qualified = _qualified(crate_name_of_fid[e.file_id], dotted_by_id.get(e.scope_id), e.name)
        type_index[e.name].append(e)
    type_by_id = {e.type_id: e for e in c.types}
    type_fields = {
        e.type_id: {f.name: f.type for f in e.raw.fields if f.type}
        for e in c.types
        if e.kind == "Struct"
    }

    # Merge the graph seed's NON-emit types into the resolution indexes (emit types win: a seed
    # stub is only added when the id isn't already an emit type). Stubs are resolution targets only
    # -- never in c.types, so pass 1/2 never re-emit them (ADR 0005).
    if seed is not None:
        for e in seed.types:
            if e.type_id in type_by_id:
                continue
            type_index[e.name].append(e)
            type_by_id[e.type_id] = e
            if e.kind == "Struct":
                type_fields.setdefault(e.type_id, {f.name: f.type for f in e.raw.fields if f.type})
    module_aliases, path_parents = _index_path_modules(raw_files, project_id, type_index, c.module_ids, editions, seed)

    callables: list[_Callable] = []
    # name -> (owner_id, mid, owner_name, param_count, takes_self, reach) -- param_count excludes `self`,
    # matching a call site's arg_count, so an unknown-receiver call can be disambiguated by arity;
    # takes_self lets method syntax (`x.name()`) skip associated fns, which it can never target (#872).
    method_index: dict[str, list[tuple[str, str, str, int, bool, _Reach | None]]] = defaultdict(list)
    function_index: dict[str, list[tuple[str, str]]] = defaultdict(list)  # name -> (func_id, scope_id)

    # trait-declared methods bind to the Interface itself.
    for e in c.types:
        if e.kind != "Interface":
            continue
        for m in e.raw.trait_methods:
            mid = ids.method_id(e.type_id, m.name, [p.type for p in m.parameters])
            callables.append(_Callable(mid, "Method", e.scope_id, e.type_id, e.kind, e.type_id, m, file_id=e.file_id,
                                       uses=e.uses, qualified=f"{e.qualified}::{m.name}"))
            method_index[m.name].append((e.type_id, mid, e.name, len(m.parameters), not m.is_associated, None))

    # impl-block methods bind to their resolved target type (the impl block's own file DEFINES them).
    # An impl whose `Self` type is NOT a project type -- `impl LocalTrait for orx_tree::DynNode` --
    # still defines real local methods (#861): they bind to a per-crate FOREIGN-TYPE STUB (a Struct
    # node with resolved=false, emitted in pass 1), keyed by the type's written/`use`-resolved path.
    # That makes the bodies searchable, lets a diff map to them, and gives the deep (SCIP) pass a
    # landing node to re-point trait-decl edges at. The stub never enters type_index: project-type
    # resolution, the `_external_path` guard and DEPENDS_ON must behave exactly as before (and as
    # resolve_incremental's graph seed reproduces -- see read_rust_index's `.externtype.` filter).
    impl_methods: list[tuple] = []  # (owner, RawImpl, impl_file_id, impl scope id, impl uses) for IMPLEMENTS pass
    foreign_stubs: dict[str, tuple[_TypeEntry, str, str]] = {}  # stub id -> (entry, qualified, origin)
    foreign_defs: set[tuple[str, str]] = set()  # (file_id, stub_id): File-DEFINES provenance (ADR 0005)
    for (impl_file_id, impl_scope_id, impl, impl_uses), owner, walk, qualified in _bound_impls(
            c, type_index, project_modules, path_parents):
        if owner is None:
            if qualified is None or not impl.methods:
                continue  # blanket/primitive/project-dangling impl, or nothing to land -- as before
            stub_id = ids.foreign_type_id(crate_id_of_fid.get(impl_file_id, ""), qualified)
            known = foreign_stubs.get(stub_id)
            if known is not None:
                owner = known[0]
            else:
                origin = "stdlib" if qualified.split("::", 1)[0] in _STDLIB_ROOTS else "external"
                owner = _TypeEntry(stub_id, "Struct", impl.type_name,
                                   scope_id=crate_id_of_fid.get(impl_file_id, ""), scope_label="Crate",
                                   file_id=impl_file_id, raw=RawType(kind="Struct", name=impl.type_name),
                                   qualified=qualified)
                foreign_stubs[stub_id] = (owner, qualified, origin)
                type_by_id.setdefault(stub_id, owner)  # _real_linkage's owner lookup; NOT type_index
            foreign_defs.add((impl_file_id, stub_id))
        impl_methods.append((owner, impl, impl_file_id, impl_scope_id, impl_uses))
        for m in impl.methods:
            mid = _impl_method_id(owner.type_id, impl, m, walk)
            restricted = _restricted_scope(impl, m, impl_scope_id)
            # The method's body reads names from the impl block's own module, which need not be its
            # type's (`impl a::Cfg` in `b`): identity stays the owner's, scope is the block's (#860).
            callables.append(_Callable(mid, "Method", impl_scope_id, owner.type_id, owner.kind, owner.type_id, m,
                                       file_id=impl_file_id, impl_generics=tuple(impl.type_parameters),
                                       impl_alias_ids=walk.via, uses=impl_uses,
                                       qualified=f"{owner.qualified}::{m.name}", impl_scope=restricted))
            method_index[m.name].append((owner.type_id, mid, owner.name, len(m.parameters), not m.is_associated,
                                         _reach(m.visibility, restricted)))

    # free functions.
    for scope_id, scope_label, fid, fn, uses in c.funcs:
        func_id = ids.function_id(scope_id, fn.name, [p.type for p in fn.parameters])
        callables.append(_Callable(func_id, "Function", scope_id, None, None, None, fn, file_id=fid, uses=uses,
                                   qualified=_qualified(crate_name_of_fid[fid], dotted_by_id.get(scope_id), fn.name)))
        function_index[fn.name].append((func_id, scope_id))

    # Functions written inside a macro call of any of these. Not in function_index: the name is local to
    # the enclosing body, so a bare `id()` elsewhere must not bind to `register`'s `id`.
    for outer in list(callables):
        by_id = {outer.id: outer}
        for fid, fn, parent_id in macro_function_ids(outer.id, outer.raw):
            parent = by_id[parent_id]
            by_id[fid] = _Callable(fid, "Function", outer.scope_id, None, None, None, fn, file_id=outer.file_id,
                                   uses=outer.uses, qualified=f"{parent.qualified}::{fn.name}", enclosing=parent)
            callables.append(by_id[fid])

    # Merge the seed's NON-emit functions/methods (seed excludes emit files, so no double node; a
    # colliding symbol's other definer was pulled into the emit set by the co-definer closure).
    if seed is not None:
        for name, entries in seed.func_by_name.items():
            function_index[name].extend(entries)
        for name, entries in seed.method_by_name.items():
            method_index[name].extend(entries)
    _alias_scopes(function_index, module_aliases, lambda c, scope: (c[0], scope), lambda c: c[1])

    # -- pass 1: nodes + structural edges (so pass 2's cross-refs have landing nodes) -------
    # Dedup NODES by id (keep first; files are sorted, so the winner is order-INDEPENDENT). A symbol
    # DEFINED in several files (multi-binary crates: two crate-root `fn main`) thus yields ONE node
    # with deterministic props -- identical in full and incremental. Every definer's EDGES still flow
    # (a DEFINES from each file; CALLS unioned in pass 2), matching a full recompute.
    seen_nodes: set = set()

    def _once(it):
        if isinstance(it, GraphNode):
            k = (it.label, str(it.key["id"]))
            if k in seen_nodes:
                return False
            seen_nodes.add(k)
        return True

    for e in c.types:
        for it in _emit_type(e):
            if _once(it):
                yield it
    # Foreign-type stubs (#861): a landing node per (crate, foreign type) for impl-for-foreign-type
    # methods. resolved=false marks it a stand-in (the real definition lives in another crate);
    # origin classifies the path root like `_external_path` does. No HAS_TYPE/DEFINED_IN -- the type
    # isn't declared in any project scope; the per-impl-file DEFINES is the ownership handle the
    # delta-sync engine GCs it by when the last impl file drops it (ADR 0005). No linkage_key:
    # this repo does NOT define the type, so cross-repo healing must never land on the stub.
    for stub_id in sorted(foreign_stubs):
        entry, qualified, origin = foreign_stubs[stub_id]
        node = GraphNode("Struct", {"id": stub_id}, {
            "name": entry.name, "qualified_name": qualified, "resolved": False, "origin": origin})
        if _once(node):
            yield node
    for fid, sid in sorted(foreign_defs):
        yield GraphEdge("DEFINES", "File", {"id": fid}, "Struct", {"id": sid})
    # callable NODES are emitted in pass 2 (below), once their calls are resolved -- the node carries an
    # `unresolved_calls` count that is only known after resolution (#792).
    for scope_id, scope_label, file_id, rc in c.consts:
        for it in _emit_const(scope_id, scope_label, file_id, rc):
            if _once(it):
                yield it

    # -- pass 2: hierarchy, type references, calls -----------------------------------------
    for owner, impl, impl_file_id, impl_scope_id, impl_uses in impl_methods:
        if impl.trait_name:
            trait = _resolve_target(impl.trait_name, type_index, impl_scope_id, impl.trait_path, impl_uses)
            if trait is not None and trait.kind == "Interface" and trait.type_id != owner.type_id:
                # Stamp the authoring file: `impl Trait for Type` can live in a file that defines NEITHER
                # the type NOR the trait (Rust's orphan rule allows it anywhere in the crate), and a
                # methodless impl leaves no method node to attribute it. The incremental read-back uses
                # `_src_file` to tell whether the emit set re-authors this edge, so it never deletes an
                # IMPLEMENTS edge whose (unchanged) impl file wasn't re-emitted (see incremental_scoped).
                yield GraphEdge("IMPLEMENTS", owner.kind, {"id": owner.type_id}, "Interface", {"id": trait.type_id},
                                {"_src_file": impl_file_id})
    for e in c.types:
        if e.kind == "Interface":
            paths = e.raw.supertrait_paths or [None] * len(e.raw.supertraits)
            for st, st_path in zip(e.raw.supertraits, paths):
                target = _resolve_target(st, type_index, e.scope_id, st_path, e.uses)
                if target is not None and target.kind == "Interface" and target.type_id != e.type_id:
                    yield GraphEdge("EXTENDS", "Interface", {"id": e.type_id}, "Interface", {"id": target.type_id})
        if e.kind == "TypeAlias":  # what the alias names (its right-hand side's project types)
            yield from _depends_on("TypeAlias", e.type_id, [e.raw.aliased], type_index, e.type_id,
                                   scope_id=e.scope_id, uses=_type_uses_of(e), path_parents=path_parents)
        # struct field type references.
        for f in e.raw.fields:
            fid = ids.field_id(e.type_id, f.name)
            yield from _depends_on("Field", fid, [f.type], type_index, e.type_id, scope_id=e.scope_id, uses=e.uses,
                                   path_parents=path_parents)

    # A callable id several files define (two crate-root `fn main`) is ONE node, written by its first
    # definer, while every definer's CALLS flow. Its resolution refs must name every definer's path calls too,
    # or a resync can't find the later ones: resolve those (rare) callables once up front for their refs.
    test_roles = _node_test_roles(callables)
    definers = Counter(cal.id for cal in callables)
    shared_refs: dict[str, set[str]] = defaultdict(set)
    for cal in callables:
        if definers[cal.id] > 1:
            shared_refs[cal.id].update(_resolve_calls(
                cal, type_fields, type_index, function_index, method_index, project_modules, set(emitted_externs),
                type_by_id, crate_id_of_fid.get(cal.file_id, ""), workspace_crates, path_parents)[2])

    for cal in callables:
        cal_crate = crate_name_of_fid.get(cal.file_id) or project_id.split("://", 1)[-1]
        # The caller's crate id keys any foreign-type stub it reaches (#861): a foreign stub is
        # per-crate, and a local `impl ... for foreign::Type` is only visible to callers in its
        # own crate, so a qualified receiver/path resolves against this crate's stub ids (#886).
        caller_crate_id = crate_id_of_fid.get(cal.file_id, "")
        call_items, unresolved_calls, path_refs = _resolve_calls(
            cal, type_fields, type_index, function_index, method_index, project_modules, emitted_externs,
            type_by_id, caller_crate_id, workspace_crates, path_parents)
        if cal.id in shared_refs:
            path_refs = sorted(shared_refs[cal.id])
            # Its definers' CALLS merge onto one edge per target, and a line means nothing without its file:
            # carry no call-site lines rather than one definer's (whichever wrote last). None, not an omitted
            # key: the writer merges props (`SET r += ...`), so only an explicit null clears lines an edge
            # kept from when this id had one definer.
            for it in call_items:
                if isinstance(it, GraphEdge) and it.rel_type == "CALLS":
                    it.properties["lines"] = None
        for it in _emit_callable_node(cal, _real_linkage(cal, cal_crate, dotted_by_id, type_by_id),
                                      unresolved_calls, path_refs, test_roles[cal.id]):
            if _once(it):
                yield it
        yield from call_items
        type_texts = [cal.raw.return_type] + [p.type for p in cal.raw.parameters]
        via_alias = {str(it.to_key["id"]) for it in call_items
                     if isinstance(it, GraphEdge) and it.rel_type == "DEPENDS_ON"}
        for alias_id in cal.impl_alias_ids:
            if alias_id not in via_alias:
                via_alias.add(alias_id)
                yield GraphEdge("DEPENDS_ON", cal.label, {"id": cal.id}, "TypeAlias", {"id": alias_id})
        yield from _depends_on(cal.label, cal.id, type_texts, type_index, cal.self_type_id, via_alias,
                               scope_id=cal.scope_id, uses=cal.uses, path_parents=path_parents)


# -- collection ----------------------------------------------------------------------------

def file_scope(path: str, crate_id: str) -> tuple[str, str]:
    """`(scope id, dotted module path)` a file's top-level items live in (#860): the crate root for a
    crate root file (`src/lib.rs`, `src/main.rs`, `src/bin/x.rs`), else the module its path names
    (`src/runtime/functions/agg.rs` -> `{crate}/module/runtime.functions.agg`). Path-derived, like the
    crate, so a full ingest, an incremental resync and the SCIP join all key a file's items alike."""
    dotted = ".".join(cargo.module_path_for_path(path))
    return (ids.module_id(crate_id, dotted) if dotted else crate_id), dotted


def path_module_aliases(raw, project_id: str, *, include_identity: bool = False) -> list[tuple[str, str]]:
    """`(declared module scope id, scope id of the file it loads)` for each `#[path = "x.rs"] mod m;` the
    file declares, at its top level or in an inline module (#860). Item ids stay path-derived (the loaded
    file's own module), so a full ingest, a resync and the SCIP join key them alike; resolution reads the
    declared name through this pair. A top-level path is relative to the declaring file's directory; one in
    `mod a { mod b { .. } }` to `a/b` below it, or below `x/` when the file is an `x.rs` that is neither a
    crate root nor a `mod.rs`. An ordinary `mod m;` counts too where a `#[path]` on an enclosing inline module
    moved its directory (`#[path = "physical"] mod tree { mod wire; }` loads `physical/wire.rs`). A file whose path names no module (a crate root, an unconventional location)
    gets no pair: aliasing a crate root would put every crate-root item under `m`. With include_identity
    keep ordinary declarations too: a second loader can name the same file via `#[path]`."""
    out = []
    declarer = cargo.crate_target_for_path(raw.path)
    crate_id = ids.crate_id(project_id, declarer.package_dir, declarer.kind, declarer.name)
    _scope, file_dotted = file_scope(raw.path, crate_id)
    here, base = posixpath.split(_norm(raw.path))
    stem = posixpath.splitext(base)[0]
    inline_dir = posixpath.join(here, stem) if file_dotted and stem != "mod" else here
    # (scope, its module path, the directory a path in it starts from, the one its inline modules' start
    # from, whether a `#[path]` on an enclosing inline module moved that directory)
    stack = [(raw, file_dotted, here, inline_dir, False)]
    while stack:
        scope, dotted, directory, below, moved = stack.pop()
        for m in getattr(scope, "modules", ()):
            name = f"{dotted}.{m.name}" if dotted else m.name
            if not m.is_declaration:
                inner = posixpath.join(directory, m.path_attr.replace("\\", "/")) if m.path_attr is not None else (
                    posixpath.join(below, m.name.removeprefix("r#")))  # `mod r#tree`'s directory is `tree`
                stack.append((m, name, inner, inner, moved or m.path_attr is not None))
                continue
            declared = ids.module_id(crate_id, name)
            if not (m.path_attr or moved):
                if include_identity:
                    out.append((declared, declared))
                continue
            # an ordinary `mod m;` loads `m.rs` below its module's directory, which isn't the usual one
            # when a `#[path]` on an enclosing inline module moved it
            target = posixpath.normpath(posixpath.join(directory, m.path_attr.replace("\\", "/")) if m.path_attr
                                        else posixpath.join(below, f"{m.name.removeprefix('r#')}.rs"))
            loaded = cargo.crate_target_for_path(target)
            target_scope, target_dotted = file_scope(
                target, ids.crate_id(project_id, loaded.package_dir, loaded.kind, loaded.name))
            if target_dotted and (include_identity or target_scope != declared):
                out.append((declared, target_scope))
    return out


def _loader_imports(raw, project_id, pairs):
    """Explicit loader imports and public re-exports, including those from leaf files."""
    if not pairs and not raw.modules and not raw.reexports:
        return []
    parents = {_module_scope_of(["super"], declared) for declared, _ in pairs}
    ct = cargo.crate_target_for_path(raw.path)
    cid = ids.crate_id(project_id, ct.package_dir, ct.kind, ct.name)
    return sorted({f"{sid}\t{u}" for scope, sid, _ in iter_scopes(raw, cid)
                   for u in (scope.uses if sid in parents else scope.reexports) if not u.endswith("::*")})


def _path_parents(pairs):
    """Ordinary declarations can compete with a path alias, but never create aliases on their own."""
    targets = {t for d, t in pairs if d != t}
    parents: dict[str, set[str]] = defaultdict(set)
    for declared, target in pairs:
        if target in targets and (parent := _module_scope_of(["super"], declared)):
            parents[target].add(parent)
    return parents


@dataclass
class _PathModules:
    parents: dict[str, set[str]]
    imports: dict[tuple[str, str], set[str]]
    modules: set[str]
    editions: dict
    project_id: str
    aliases: dict[str, set[str]]

    def edition(self, scope):
        crate = _scope_parts(scope)[0]
        directory = crate.removeprefix(self.project_id + "/crate/").rpartition("/")[0]
        return self.editions.get(directory)


def _index_path_modules(raw_files, project_id, type_index, module_ids, editions, seed=None):
    """Both the node writer and the SCIP join must see the same names for path-loaded types."""
    # A `#[path = "actual.rs"] mod logical;` module's items are keyed by their file's path (`actual`), but
    # code names them through `logical`: index them under the declared module too.
    module_aliases, imports = [], []
    for rf in raw_files:
        pairs = path_module_aliases(rf, project_id, include_identity=True)
        module_aliases.extend(pairs)
        imports.extend(_loader_imports(rf, project_id, pairs))
    if seed is not None:
        module_aliases.extend(seed.path_modules)
        imports.extend(seed.path_imports)
        module_ids = module_ids | seed.module_ids
    path_imports = defaultdict(set)
    for entry in imports:
        parent, _, use = entry.partition("\t")
        path, _, alias = use.partition(" as ")
        path_imports[parent, alias or path.rsplit("::", 1)[-1]].add(path)
    path_parents = _path_parents(module_aliases)
    module_aliases = [(a, b) for a, b in module_aliases if a != b]
    _alias_scopes(type_index, module_aliases, lambda e, scope: replace(e, scope_id=scope), lambda e: e.scope_id)
    # A re-export inside a path-loaded module is visible under its declared
    # name too. Resolve its relative paths from the original module.
    aliases = defaultdict(set)
    for declared, target in module_aliases:
        aliases[declared].add(target)
    return module_aliases, _PathModules(path_parents, path_imports, module_ids, editions or {}, project_id, aliases)


def _alias_scopes(index: dict, aliases, renamed, scope_of) -> None:
    """Add to `index` (name -> entries) a copy of every entry inside an aliased module (or a module nested
    in it) under the declared module's scope (`renamed(entry, scope)`), so a lookup by the declared path
    (`logical::f()`) finds it the way it finds any module's items."""
    if not aliases:
        return
    for entries in index.values():
        extra = []
        for e in entries:
            scope = scope_of(e)
            for declared, target in aliases:
                if scope == target or scope.startswith(target + "."):
                    extra.append(renamed(e, declared + scope[len(target):]))
        entries.extend(extra)


def iter_scopes(raw, crate_id: str):
    """`(scope, scope id, dotted)` for a parsed file and every inline module nested in it, keyed as the
    emitter keys them -- the one walk every id-precomputing caller (incremental resync) shares."""
    scope_id, dotted = file_scope(raw.path, crate_id)
    stack = [(raw, scope_id, dotted)]
    while stack:
        scope, sid, dot = stack.pop()
        yield scope, sid, dot
        for m in reversed(getattr(scope, "modules", [])):  # pushed reversed: popped in _collect's order
            child = f"{dot}.{m.name}" if dot else m.name
            stack.append((m, ids.module_id(crate_id, child), child))


def _collect_file(rf, cid: str, fid: str, c: _Collected) -> None:
    """Enter a file at its path-derived module scope under `cid` (#860): `src/lib.rs` starts at
    the Crate root; `src/runtime/functions/agg.rs` materializes the `runtime` -> `runtime.functions`
    -> `runtime.functions.agg` module chain (the same nodes the parents' `mod` items declare, so a
    file whose parent is outside the ingest still hangs off its crate) and scopes its items under it."""
    scope_id, scope_label, dotted = cid, "Crate", ""
    for seg in cargo.module_path_for_path(rf.path):
        dotted = f"{dotted}.{seg}" if dotted else seg
        mid = ids.module_id(cid, dotted)
        c.module_defs.add((fid, mid))
        if mid not in c.module_ids:
            c.module_ids.add(mid)
            c.module_nodes.append((mid, seg, dotted, False))
            rel = "HAS_SUBMODULE" if scope_label == "Module" else "HAS_MODULE"
            c.module_edges.append((rel, scope_label, scope_id, mid))
        scope_id, scope_label = mid, "Module"
    _collect(rf, scope_id, scope_label, cid, fid, dotted, c)


def _collect(scope, scope_id: str, scope_label: str, root_id: str, file_id: str, dotted: str, c: _Collected) -> None:
    uses = tuple(getattr(scope, "uses", ()))
    for rt in getattr(scope, "types", []):
        c.types.append(_TypeEntry(
            type_id=ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters),
            kind=rt.kind, name=rt.name, scope_id=scope_id, scope_label=scope_label,
            file_id=file_id, raw=rt, uses=uses,
        ))
    for fn in getattr(scope, "functions", []):
        c.funcs.append((scope_id, scope_label, file_id, fn, uses))
    for rc in getattr(scope, "consts", []):
        c.consts.append((scope_id, scope_label, file_id, rc))
    for impl in getattr(scope, "impls", []):
        # Carry the impl's IMMEDIATE lexical scope's id + `use` paths (the file's, or an inline
        # `mod`'s own -- Rust modules don't inherit the parent's imports): both bind the target type
        # lexically (#860), and the uses qualify an `impl Trait for foreign::Type` (#861).
        c.impls.append((file_id, scope_id, impl, uses))
    for m in getattr(scope, "modules", []):
        child_dotted = f"{dotted}.{m.name}" if dotted else m.name
        mid = ids.module_id(root_id, child_dotted)  # root_id is the owning crate id (stays constant
        #   through the recursion); child_dotted accumulates the crate-relative module path.
        c.module_defs.add((file_id, mid))  # provenance from EVERY declaring file (outside the node
        #   dedup): a module declared by several files survives until the LAST is gone (co-contributor).
        if mid not in c.module_ids:
            c.module_ids.add(mid)
            c.module_nodes.append((mid, m.name, child_dotted, m.is_declaration))
            # A crate-root module hangs off the Crate (HAS_MODULE); a nested one off its parent Module.
            rel = "HAS_SUBMODULE" if scope_label == "Module" else "HAS_MODULE"
            c.module_edges.append((rel, scope_label, scope_id, mid))
        _collect(m, mid, "Module", root_id, file_id, child_dotted, c)


# -- pass 1 emitters -----------------------------------------------------------------------

def _emit_type(e: _TypeEntry) -> Iterator[GraphNode | GraphEdge]:
    rt = e.raw
    props = {
        "name": rt.name,
        "qualified_name": e.qualified,
        "visibility": rt.visibility,
        "type_parameters": list(rt.type_parameters),
        "source": rt.source,
        "doc": rt.doc,
        "line_start": rt.line_start,
        "line_end": rt.line_end,
    }
    if e.kind in ("Struct", "TypeAlias"):
        # The imports its field types / alias target read (`_type_uses`), for a resync's seed stub; None,
        # not absent, when empty, so a resync clears a stale list. Hidden (`_`) from query output.
        props["_uses"] = list(_type_uses_of(e)) or None
    if e.kind == "Interface":
        props["supertraits"] = list(rt.supertraits)
    elif e.kind == "TypeAlias":
        props["aliased"] = rt.aliased
        props["alias_specialization"] = rt.alias_specialization
    yield GraphNode(e.kind, {"id": e.type_id}, props)
    yield GraphEdge("HAS_TYPE", e.scope_label, {"id": e.scope_id}, e.kind, {"id": e.type_id})
    yield GraphEdge("DEFINED_IN", e.kind, {"id": e.type_id}, "File", {"id": e.file_id})
    # File→entity provenance (ADR 0005): the per-file ownership handle the delta-sync engine scopes
    # by (File.id -> node), uniform across ingestors (Go/C's File-[:DEFINES]->x). Additive to DEFINED_IN.
    yield GraphEdge("DEFINES", "File", {"id": e.file_id}, e.kind, {"id": e.type_id})

    if e.kind == "Struct":
        for f in rt.fields:
            fid = ids.field_id(e.type_id, f.name)
            yield GraphNode("Field", {"id": fid}, {
                "name": f.name, "type": f.type, "visibility": f.visibility, "position": f.position,
                "line_start": f.line_start, "line_end": f.line_end,
            })
            yield GraphEdge("HAS_FIELD", "Struct", {"id": e.type_id}, "Field", {"id": fid})
    elif e.kind == "Enum":
        for v in rt.variants:
            vid = ids.variant_id(e.type_id, v.name)
            yield GraphNode("EnumMember", {"id": vid}, {"name": v.name, "kind": v.kind})
            yield GraphEdge("HAS_ENUM_MEMBER", "Enum", {"id": e.type_id}, "EnumMember", {"id": vid})


def _node_test_roles(callables: list[_Callable]) -> dict[str, str | None]:
    """RawFunction.test_role per node id. Definitions can share a node (`#[cfg(test)] fn now` beside
    `#[cfg(not(test))] fn now`): it is a test if any of them is, and support only if all are test-only."""
    found: dict[str, set[str | None]] = defaultdict(set)
    for cal in callables:
        found[cal.id].add(cal.raw.test_role)
    return {node_id: "test" if "test" in roles else None if None in roles else "support"
            for node_id, roles in found.items()}


def _emit_callable_node(cal: _Callable, linkage_key: str | None, unresolved_calls: int = 0,
                        path_refs: list[str] = (),
                        test_role: str | None = None) -> Iterator[GraphNode | GraphEdge]:
    fn = cal.raw
    props = {
        "name": fn.name,
        "qualified_name": cal.qualified,
        "visibility": fn.visibility,
        "modifiers": list(fn.modifiers),
        "is_async": "async" in fn.modifiers,
        "is_unsafe": "unsafe" in fn.modifiers,
        # "test" / "support" / None (_node_test_roles). Always written, so a resync clears a stale one.
        "test_role": test_role,
        "return_type": fn.return_type,
        "source": fn.source,
        "doc": fn.doc,
        "line_start": fn.line_start,
        "line_end": fn.line_end,
        # Call sites the name pass couldn't resolve (an unknown-receiver/ambiguous call, or a call
        # inside a macro): > 0 means this callable's CALLES (and the callers of its unknown targets)
        # may be incomplete. A future deep rust-analyzer pass would resolve these and set it to 0 (#792).
        "unresolved_calls": unresolved_calls,
        # The module and function names this callable's free-function path calls were decided by: `qf`
        # and `write` for `qf::write()` when `qf` is a project module, `qv` for `u::write()` under
        # `use qv::util as u`. Such a call can be dropped, or bound to a fallback (a crate-root function,
        # another crate's), leaving no edge or placeholder that changes when a module or function of
        # that name is added or removed elsewhere -- yet a full resolve would decide it anew. This is
        # the handle an incremental resync pulls the caller by (incremental._rust_displaced_caller_files).
        # Also `Owner::name` for a method call left unresolved because specialized impls tie
        # (`_specialized_tie`): a candidate added or removed on that owner re-decides it. And
        # `*::name` for a method call on a receiver of unknown type, decided by every project
        # method of that name.
        # Stored on the shared core resolution-refs property (core/incremental_scoped.RESOLUTION_REFS):
        # internal, hidden from query output; None, not absent, when empty, so a resync clears a stale list.
        RESOLUTION_REFS: resolution_refs_value(path_refs),
    }
    if linkage_key is not None:  # ADR 0004: a `pub` callable is externally visible -> cross-repo key
        props["linkage_key"] = linkage_key
    if cal.label == "Method":
        # `_impl_scope`: hidden, for a resync's seed; None, not absent, so a method made `pub` clears it
        props.update(is_associated=fn.is_associated, self_kind=fn.self_kind, has_body=fn.has_body,
                     _impl_scope=cal.impl_scope)
        yield GraphNode("Method", {"id": cal.id}, props)
        yield GraphEdge("HAS_METHOD", cal.owner_label, {"id": cal.owner_id}, "Method", {"id": cal.id})
    else:
        yield GraphNode("Function", {"id": cal.id}, props)
        if cal.enclosing is not None:
            yield GraphEdge("HAS_NESTED_FUNCTION", cal.enclosing.label, {"id": cal.enclosing.id},
                            "Function", {"id": cal.id})
        else:
            yield GraphEdge("HAS_FUNCTION", _scope_label_of(cal.scope_id), {"id": cal.scope_id},
                            "Function", {"id": cal.id})
    # File→callable provenance (ADR 0005): the impl block / trait / free-fn's own file owns the edge.
    yield GraphEdge("DEFINES", "File", {"id": cal.file_id}, cal.label, {"id": cal.id})
    for i, p in enumerate(fn.parameters):
        pid = ids.parameter_id(cal.id, i, p.name)
        yield GraphNode("Parameter", {"id": pid}, {"name": p.name, "type": p.type, "position": p.position})
        yield GraphEdge("HAS_PARAMETER", cal.label, {"id": cal.id}, "Parameter", {"id": pid})


def _emit_const(scope_id: str, scope_label: str, file_id: str, rc: RawConst) -> Iterator[GraphNode | GraphEdge]:
    cid = ids.const_id(scope_id, rc.name)
    yield GraphNode("Const", {"id": cid}, {
        "name": rc.name, "kind": rc.kind, "type": rc.type, "visibility": rc.visibility,
        "source": rc.source, "line_start": rc.line_start, "line_end": rc.line_end,
    })
    yield GraphEdge("HAS_CONST", scope_label, {"id": scope_id}, "Const", {"id": cid})
    yield GraphEdge("DEFINES", "File", {"id": file_id}, "Const", {"id": cid})  # provenance (ADR 0005)


def _scope_label_of(scope_id: str) -> str:
    # module ids contain "/module/"; a crate-root item's scope id is the bare crate id ("/crate/").
    if "/module/" in scope_id:
        return "Module"
    if "/crate/" in scope_id:
        return "Crate"
    return "Project"


# -- pass 2: calls + type references -------------------------------------------------------

def _resolve_target(name: str | None, type_index: dict[str, list[_TypeEntry]], scope_id: str = "",
                    path: str | None = None, uses=()) -> _TypeEntry | None:
    """The project type `name` binds to. Read from a known lexical scope (`scope_id`, plus the written
    `path` and the scope's `uses`), the type that scope can see wins (`_lexical_scopes`); otherwise, or
    when no candidate sits in a scope it sees, resolution is name-global. A path written into the standard
    library (`std::fmt::Result`, `fmt::Result` under `use std::fmt`, a `Result` under `use std::fmt::Result`)
    names no project type at all."""
    if not name:
        return None
    matches = type_index.get(name)
    if not matches:
        return None
    if path and "::" in path:
        if _std_rooted(path, uses):
            return None
    elif uses and name in _use_bindings(uses if isinstance(uses, tuple) else tuple(uses))[2]:
        return None
    if scope_id and len(matches) > 1:
        for scope in _lexical_scopes(name, scope_id, path, uses):
            seen = [m for m in matches if m.scope_id == scope]
            if seen:
                matches = seen
                break
    # Deterministic on ambiguity. A concrete type beats a same-named alias: resolution is name-global,
    # so an alias in an unrelated module (`type Model = BTreeMap<..>`) must not capture an `impl Model`
    # or a `Model::new()` that bound to a real `struct Model` before aliases were indexed.
    return min(matches, key=lambda m: (m.kind == "TypeAlias", m.type_id))


@lru_cache(maxsize=4096)
def _parent_imports(uses: tuple[str, ...]) -> dict[str, set[str]]:
    """Keep competing imports (e.g. cfg alternatives) for a name bound by `super`."""
    paths: dict[str, set[str]] = defaultdict(set)
    for use in uses:
        path, _, alias = use.partition(" as ")
        paths[alias or path.rsplit("::", 1)[-1]].add(path)
    return {name: options for name, options in paths.items() if any(p.startswith("super::") for p in options)}


def _direct_parents(scope_id: str, prefix: list[str], path_parents: dict[str, set[str]]) -> set[str] | None:
    """The scopes `super::..::m::` names: one `super` per inline module plus one to reach the
    file's declaring module, then any module segments (`super::types::`) read from there."""
    supers = next((i for i, seg in enumerate(prefix) if seg != "super"), len(prefix))
    if not supers:
        return None
    for _ in range(supers - 1):
        if scope_id in path_parents:
            return None  # beyond the loader
        scope_id = scope_id.rpartition(".")[0]
    parents = path_parents.get(scope_id)
    if parents and prefix[supers:]:
        parents = {_module_scope_of(prefix[supers:], p) for p in parents} - {None}
    return parents


def _loader_scope(path, parent, modules, *, is_use=True):
    """Expand only the loader's own bindings. A real local module shadows a crate-root namesake."""
    edition = modules.edition(parent)
    seen = set()
    while True:
        *prefix, name = path.removeprefix("::").split("::")
        if not prefix or prefix[0] in _PROJECT_PATH_ROOTS:
            return _module_scope_of(prefix, parent, rooted=not prefix and is_use), name
        if path.startswith("::") or (is_use and edition == "2015"):
            return _module_scope_of(prefix, parent, rooted=True), name
        head = prefix[0]
        aliases = modules.imports.get((parent, head))
        if not aliases:
            # Only manifest-free snippets may need the 2015 fallback.
            rooted = is_use and not edition and _module_scope_of([head], parent) not in modules.modules
            return _module_scope_of(prefix, parent, rooted=rooted), name
        if head in seen or len(aliases) != 1:
            return None, name
        seen.add(head)
        path = next(iter(aliases)) + "::" + path.partition("::")[2]
        is_use = True


def _loader_target(name, scope, modules, type_index):
    """Follow explicit exports and aliases without the global fallback. Compare concrete types
    and their written specialization, and keep every alias for incremental dependencies."""
    seen = set()
    via, names, specs = [], [], []
    while scope and (scope, name) not in seen:
        seen.add((scope, name))
        targets = modules.aliases.get(scope)
        if targets:
            if len(targets) != 1:
                return None
            scope = next(iter(targets))
        local = {e.type_id: e for e in type_index.get(name, ()) if e.scope_id == scope}
        paths = modules.imports.get((scope, name))
        if paths:
            if local or len(paths) != 1:
                return None
            scope, name = _loader_scope(next(iter(paths)), scope, modules)
            continue
        if len(local) != 1:
            return None
        entry = next(iter(local.values()))
        if entry.kind != "TypeAlias":
            return _AliasWalk(tuple(via), entry, names=tuple(names), specializations=tuple(specs), parent_bound=True)
        parts = _type_path_head(entry.raw.aliased)
        if not parts or parts[0] in entry.raw.type_parameters:
            return None
        via.append(entry.type_id)
        names.append(entry.name)
        if entry.raw.alias_specialization:
            specs.append(entry.raw.alias_specialization)
        scope, name = _loader_scope("::".join(parts), scope, modules, is_use=False)
    return None


def _shared_target(leaf, parents, modules, type_index):
    """All loaders must agree, for method owners, their callers and type references alike."""
    walks = [_loader_target(leaf, p, modules, type_index) for p in sorted(parents)]
    if any(w is None for w in walks) or len({(w.owner.type_id, w.specializations) for w in walks}) != 1:
        return None
    first = walks[0]
    via = tuple(dict.fromkeys(a for w in walks for a in w.via))
    if not via:
        return first.owner
    walk = replace(first, via=via, names=tuple(dict.fromkeys(n for w in walks for n in w.names)))
    return replace(first.owner, loader_walk=walk)


def _type_binding(name, path, scope_id, uses, type_index, modules, *,
                  for_impl=False) -> tuple[_TypeEntry | None, bool, str]:
    """(Target, bound by the declaring parent, the name bound) for a type or path qualifier. A
    file loaded with #[path] keeps its physical id, but `super::T` (also `super::m::T`, or `m::T`
    under `use super::m`) reads the declaring module, as `crate::<declaring>::T` would. An
    ambiguous parent binding abstains (None, True); a name the parent does not define itself (a
    re-export, a module) reads as that spelling would. The name bound is `T` for `use super::T as
    U`, so an unresolved call is named, and re-decided, by the type it means."""
    if modules and modules.parents:
        loaders = modules.parents.get(scope_id)
        if loaders and (not path or path == name) and (for_impl or len(loaders) > 1):
            # Both the impl and a caller using the same glob must read the
            # same type. Local declarations and explicit imports win over globs.
            if any(e.scope_id == scope_id for e in type_index.get(name, ())):
                uses = ()  # a competing cfg arm can also import super::T
            elif not _use_path_for(name, uses):
                root = _root_import_for(name, uses) or (name if name in uses or f"::{name}" in uses else None)
                if root:
                    name, path = root, f"crate::{root}"
                elif "super::*" in uses and (
                        any(e.scope_id in loaders for e in type_index.get(name, ()))
                        or (len(loaders) > 1 and any((p, name) in modules.imports for p in loaders))):
                    path = f"super::{name}"
        imports = _parent_imports(uses)
        if path and "::" in path:
            head, _, rest = path.partition("::")
            paths = tuple(f"{p}::{rest}" for p in imports.get(head, ())) or (path,)
        else:
            paths = tuple(imports.get(name, ()))
        for bound in paths:
            *prefix, leaf = bound.split("::")
            parents = _direct_parents(scope_id, prefix, modules.parents)
            if not parents:
                continue
            if len(paths) != 1:
                return None, True, name
            if len(parents) != 1:
                return _shared_target(leaf, parents, modules, type_index), True, leaf
            matches = {e.type_id: e for e in type_index.get(leaf, ()) if e.scope_id in parents}
            if not matches:
                # A reimport through an intermediate loader can hide an enclosing
                # type. Preserve an impl's lexical lookup before a global name guess.
                if for_impl:
                    break
                return _resolve_target(leaf, type_index, next(iter(parents))), False, leaf
            return (next(iter(matches.values())) if len(matches) == 1 else None), True, leaf
    return _resolve_target(name, type_index, scope_id, path, uses), False, name


def _std_rooted(path: str, uses) -> bool:
    """Whether a written path leads into std/core/alloc, directly or through the `use` its head names."""
    head = path.removeprefix("::").split("::", 1)[0]
    if head in _STDLIB_ROOTS:
        return True
    bound = _use_path_for(head, uses) or _root_import_for(head, uses) if uses else None
    return bool(bound) and bound.split("::", 1)[0] in _STDLIB_ROOTS


def _bound_impls(collected, type_index, project_modules, path_parents):
    """Share impl owner selection between the fast pass and deep callable locations."""
    # An impl on a project alias binds to the aliased type. An alias of a foreign
    # type still gets a stub, so the foreign-path check ignores aliases.
    no_alias_index = _without_aliases(type_index)
    for entry in collected.impls:
        _, scope_id, impl, uses = entry
        qualified, explicit = _foreign_type_qualified(impl, uses, no_alias_index, project_modules)
        if explicit:  # a qualified foreign target beats a same-named project type (#886)
            yield entry, None, _AliasWalk(), qualified
            continue
        target, parent_bound, _ = _type_binding(impl.type_name, impl.type_path, scope_id, uses,
                                                type_index, path_parents, for_impl=True)
        if parent_bound and target is None:
            continue  # competing parents or imports cannot justify even a foreign stub
        owner, walk = _bind_type(target, type_index, project_modules, path_parents)
        yield entry, owner, walk, qualified


def _module_scope_of(segs, scope_id: str, *, rooted: bool = False) -> str | None:
    """The scope id a module path names, read from the module `scope_id` (a crate id or a module id):
    `crate::a::b` -> `{crate}/module/a.b`; `self::x` / `super::x` / a relative `x::y` from the caller's
    module (`rooted` reads a relative path from the crate root instead -- a 2015-edition `use`).
    None when the path leaves the crate (`super` above the root) or names no module (`Self`)."""
    crate, _name, here = _scope_parts(scope_id)
    if not crate:
        return None
    segs = list(segs)
    if segs[:1] == ["crate"]:
        mod, segs = [], segs[1:]
    else:
        mod = [] if rooted else list(here)
    for s in segs:
        if s == "self":
            continue
        if s == "super":
            if not mod:
                return None
            mod.pop()
        elif s in _PROJECT_PATH_ROOTS:
            return None
        else:
            mod.append(s.lower())
    return ids.module_id(crate, ".".join(mod)) if mod else crate


def _lexical_scopes(name: str, scope_id: str, path: str | None, uses) -> list[str]:
    """The scopes a reference to `name` from `scope_id` reads, nearest first (#860): the module a
    qualified `path` (or a `use` binding `name`) names -- relative to the caller, then from the crate
    root, which is what a 2015-edition `use` means -- else the caller's own scope, then the modules its
    glob imports (`use super::*`) name. A name only a re-export (`pub use`) brings in reads none of
    them and falls back to the name-global pick."""
    bound = path if path and "::" in path else _use_path_for(name, uses)
    if bound:
        segs = bound.removeprefix("::").split("::")[:-1]
        reads = [segs]
        # a path through an imported name reads the module that `use` names: `use crate::a as m; m::Cfg`
        head = _use_path_for(segs[0], uses) or _root_import_for(segs[0], uses) if segs else None
        if head and segs[0] not in _PROJECT_PATH_ROOTS:
            reads.insert(0, [*head.split("::"), *segs[1:]])
        return [s for s in dict.fromkeys(scope for segs in reads for scope in (
            _module_scope_of(segs, scope_id), _module_scope_of(segs, scope_id, rooted=True))) if s]
    out = [scope_id]
    for u in uses:
        if u.endswith("::*"):
            out.append(_module_scope_of(u.removeprefix("::")[:-3].split("::"), scope_id))
    return [s for s in dict.fromkeys(out) if s]


@dataclass(frozen=True)
class _AliasWalk:
    """Where a TypeAlias chain leads. `via`: every alias traversed (outermost first) -- each one is a
    DEPENDS_ON of whatever binds through the chain, so retargeting ANY link re-resolves it on an
    incremental resync. `owner`: the project type the chain ends at. `foreign`: the path segments of
    the non-project type it ends at (`("std", "collections", "HashMap")`). Both empty for a cycle, a
    dangling project path, or a right-hand side that is not a type path (`(Pool, u8)`, `[Item; 2]`,
    `*mut Wrapper`, `&'a T`, `dyn Tr`, `fn()`): those name no type, so nothing binds through them --
    never their element/pointee type."""
    via: tuple[str, ...] = ()
    owner: _TypeEntry | None = None
    foreign: tuple[str, ...] = ()
    names: tuple[str, ...] = ()  # the traversed aliases' names (a local `impl Tr for Map` stub is keyed by one)
    specializations: tuple[str, ...] = ()  # concrete generic arguments contributed by aliases
    parent_bound: bool = False  # a hop read `super::T` from a #[path] file's declaring module


# A type path, optionally absolute (`::std::collections::HashMap`).
_PLAIN_PATH_RE = re.compile(r"(?:::)?[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*")


def _type_path_head(text: str | None) -> list[str] | None:
    """The segments of a type path with optional generic arguments (`crate::a::Pool<K, V>` ->
    `["crate", "a", "Pool"]`), or None for any other type shape -- a tuple, array, slice, pointer,
    reference, trait object, fn pointer, or an associated-type projection (`Foo<T>::Out`)."""
    text = (text or "").strip()
    head, lt, _ = text.partition("<")
    head = head.strip()
    if lt:
        # the first `<`'s generic argument list must close at the very end: `Foo<T>::Assoc` and
        # `Foo<T>::Assoc<U>` are associated-type projections, not Foo
        depth = 0
        for i, ch in enumerate(text[len(head):].lstrip(), 1):
            depth += (ch == "<") - (ch == ">")
            if depth == 0:
                if i != len(text[len(head):].lstrip()):
                    return None
                break
    if not _PLAIN_PATH_RE.fullmatch(head):
        return None
    return [seg for seg in head.split("::") if seg]


def _walk_alias(e: _TypeEntry | None, type_index: dict[str, list[_TypeEntry]],
                project_modules=frozenset(), path_parents=None) -> _AliasWalk:
    """Follow `e` (a TypeAlias) to what its right-hand side names. A bare name (`Pool`) or a
    project-rooted path (`crate::pool::Pool`, `pool::Pool`) resolves by its last segment; any other
    path (`std::collections::HashMap`, `serde_json::Value`) is foreign, even when a project type shares
    its last segment. A bare name with no project type (`HashMap`, brought in by a `use`) is foreign."""
    via: list[str] = []
    names: list[str] = []
    specializations: list[str] = []
    seen: set[str] = set()
    via_parent = False
    while e is not None and e.kind == "TypeAlias":
        if e.type_id in seen:
            return _AliasWalk(tuple(via), names=tuple(names))  # a cycle names nothing
        seen.add(e.type_id)
        via.append(e.type_id)
        names.append(e.name)
        segs = _type_path_head(e.raw.aliased)
        if not segs or (len(segs) == 1 and segs[0] in e.raw.type_parameters):
            return _AliasWalk(tuple(via), names=tuple(names))  # not a type path / its own parameter (`= T`)
        project_rooted = len(segs) > 1 and (segs[0] in _PROJECT_PATH_ROOTS or segs[0] in project_modules)
        # Read from the alias's own module, its written path and the imports it reads (`_type_uses`, which a
        # resync's seed stub carries too).
        nxt, parent_bound, _ = (
            _type_binding(segs[-1], "::".join(segs), e.scope_id, _type_uses_of(e), type_index, path_parents)
            if len(segs) == 1 or project_rooted else (None, False, ""))
        if nxt is None:
            # a project-rooted (or ambiguous parent-bound) miss is intra-project dangling: no owner,
            # and nothing foreign to name
            dangling = project_rooted or parent_bound
            return _AliasWalk(tuple(via), foreign=() if dangling else tuple(segs), names=tuple(names))
        if e.raw.alias_specialization:
            specializations.append(e.raw.alias_specialization)
        via_parent = via_parent or parent_bound
        e = nxt
    if e and e.loader_walk:
        via.extend(e.loader_walk.via)
        names.extend(e.loader_walk.names)
        specializations.extend(e.loader_walk.specializations)
    return _AliasWalk(tuple(via), owner=e, names=tuple(names), specializations=tuple(specializations),
                      parent_bound=via_parent)


def _bind_type(e: _TypeEntry | None, type_index, project_modules=frozenset(), path_parents=None
               ) -> tuple[_TypeEntry | None, _AliasWalk]:
    """(the project type `e` stands for, its alias walk): `e` itself for a concrete type, the chain's
    owner for an alias (None when the alias names no project type)."""
    if e and e.loader_walk:
        return e, e.loader_walk
    if e is None or e.kind != "TypeAlias":
        return e, _AliasWalk()
    walk = _walk_alias(e, type_index, project_modules, path_parents)
    return walk.owner, walk


@dataclass(frozen=True)
class _Binding:
    """How a call site reads one name of its receiver type or path qualifier (`_type_binding`), and
    the project type it stands for through any alias chain (`_bind_type`)."""
    name: str
    target: _TypeEntry | None
    parent_bound: bool
    owner: _TypeEntry | None
    walk: _AliasWalk

    @property
    def parent_owner(self) -> bool:
        """The owner was read from a declaring parent, directly or through an alias: a method it
        lacks must be recorded, as adding one changes no id or edge the caller holds."""
        return self.parent_bound or self.walk.parent_bound


def _call_alias_deps(bindings: list[_Binding]) -> tuple[str, ...]:
    """Keep dependencies on every alias in a receiver or path qualifier, even for dropped
    calls. Retargeting any link must re-resolve the caller on an incremental resync."""
    return tuple(dict.fromkeys(alias_id for b in bindings for alias_id in b.walk.via))


def _without_aliases(type_index: dict[str, list[_TypeEntry]]) -> dict[str, list[_TypeEntry]]:
    """`type_index` minus its TypeAlias entries."""
    out = {name: [e for e in entries if e.kind != "TypeAlias"] for name, entries in type_index.items()}
    return {name: entries for name, entries in out.items() if entries}


def _specialized_tie(cands, name: str, refs: set[str] | None) -> bool:
    """Whether `cands` (method_index entries for one owner) tie between specialized impls
    (`impl Slot<u8>` + `impl Slot<String>`): the fast pass can't pick one, so the call stays
    unresolved for the deep pass. An abstaining caller has no edge a resync could follow, so it
    records `Owner::name` in `refs` (its resolution refs); incremental._specialized_caller_files pulls it
    when that owner gains or loses a `name` candidate."""
    matches = {c[1] for c in cands}
    if len(matches) < 2 or not any(ids.IMPL_SPECIALIZATION_MARKER in mid for mid in matches):
        return False
    if refs is not None:
        refs.update(f"{c[2]}::{name}" for c in cands)
    return True


# Where a method that isn't callable everywhere can be called: (the scope it is visible in, its impl block's own)
_Reach = tuple[str, str]


def _restricted_scope(impl: RawImpl, method: RawFunction, scope_id: str) -> str | None:
    """`scope_id`, an impl block's module or crate, when `method` can't be called from everywhere; None for a
    `pub` method and for a trait's, which is as visible as the trait."""
    return None if impl.trait_name or method.visibility == "pub" else scope_id


def _reach(visibility: str, impl_scope: str | None) -> _Reach | None:
    """A method's reach, from its written visibility and `_restricted_scope`; None: not limited, or not read."""
    if impl_scope is None:
        return None
    if visibility == "private":
        return impl_scope, impl_scope
    written = re.fullmatch(r"pub\s*\(\s*(?:in\s+)?(.+?)\s*\)", visibility)
    if written is None:
        return None
    segs = [s.removeprefix("r#") for s in re.split(r"\s*::\s*", written[1]) if s]  # `r#tree` is `tree`
    if not segs:  # `pub(in ::)`: not Rust, but the parser keeps the item
        return None
    # a path that starts with none of these is a 2015-edition one, read from the crate root
    visible_in = _module_scope_of(segs, impl_scope, rooted=segs[0] not in ("crate", "self", "super"))
    return None if visible_in is None else (visible_in, impl_scope)


def _can_call(scope_id: str, reach: _Reach | None, path_modules) -> bool:
    """Whether code in the module or crate `scope_id` can name a method of this reach. Ids follow file paths, so
    where those don't tell the module tree nothing is ruled out: between a package's targets, which can share
    files (`src/main.rs` declaring `mod worker;`), and for `path_modules`, the scopes loaded through `#[path]`."""
    if reach is None or _in_scope(scope_id, reach[0]):
        return True
    crate, home = _scope_parts(scope_id)[0], _scope_parts(reach[1])[0]
    if crate != home and _package_part(crate) == _package_part(home):
        return True
    return any(_in_scope(s, loaded) for loaded in path_modules for s in (scope_id, reach[1]))


def _package_part(crate_id: str) -> str:
    return crate_id.rpartition("/")[0]  # `{proj}/crate/{package dir}` of `{proj}/crate/{package dir}/lib.name`


def _in_scope(scope_id: str, outer: str) -> bool:
    scope_id, outer = _unraw(scope_id), _unraw(outer)  # an inline `mod r#type` keeps `r#` in its id
    if scope_id == outer:
        return True
    return scope_id.startswith(outer + ("." if _scope_parts(outer)[2] else "/module/"))


def _unraw(scope_id: str) -> str:
    return scope_id.replace("/module/r#", "/module/").replace(".r#", ".") if "r#" in scope_id else scope_id


def _method_on_type(type_id: str, name: str, method_index, refs: set[str] | None = None) -> tuple[str | None, bool]:
    """The fast target, and whether specialized impls tie for it (`_specialized_tie`)."""
    cands = [c for c in method_index.get(name, ()) if c[0] == type_id]
    if _specialized_tie(cands, name, refs):
        return None, True
    return min((c[1] for c in cands), default=None), False


def _use_path_for(name: str, uses) -> str | None:
    """The full path this file's `use` declarations bind `name` to -- `a::b::Name` for
    `use a::b::Name` / `use a::b::{Name, ...}` / `use a::b::Real as Name` -- or None (glob
    imports, prelude types). Lexicographically-first match, so the pick is order-independent."""
    return _use_bindings(uses if isinstance(uses, tuple) else tuple(uses))[0].get(name)


@lru_cache(maxsize=4096)  # one entry per scope's `use` list, read for every name resolved in that scope
def _use_bindings(uses: tuple[str, ...]) -> tuple[dict[str, str], dict[str, str], frozenset[str]]:
    """`(name -> path, alias -> root, names bound into std)`: what `_use_path_for` and `_root_import_for`
    read, indexed once per `use` list (lexicographically-first path per name), plus the names whose
    binding leads into std/core/alloc (`_resolve_target` binds no project type to them)."""
    paths: dict[str, str] = {}
    roots: dict[str, str] = {}
    for u in uses:
        path, _, alias = u.partition(" as ")
        path = path.strip().removeprefix("::")  # `use ::dep::util` names the crate `dep`
        alias = alias.strip()
        bound = alias if alias else path.rsplit("::", 1)[-1]
        if "::" in path:
            if bound not in paths or path < paths[bound]:
                paths[bound] = path
        elif alias and path and (alias not in roots or path < roots[alias]):
            roots[alias] = path
    std = frozenset(name for name, path in paths.items() if path.split("::", 1)[0] in _STDLIB_ROOTS)
    return paths, roots, std


def _foreign_type_qualified(impl, uses, type_index, project_modules) -> tuple[str | None, bool]:
    """`(qualified, explicit)` for keying an impl-for-FOREIGN-type stub (#861).

    `qualified` is None when the impl must get no stub: a blanket impl (`impl<T> Trait for T`), a
    primitive/keyword target, or a project-rooted/relative path (an intra-project dangling ref a
    resync cleans up, not materializes -- the same rules as `_external_path`).

    `explicit` is True when the target is DEFINITELY foreign -- a written qualified path
    (`impl Tr for orx_tree::DynNode` -> "orx_tree::DynNode") or a `use`-bound external name. An
    explicit foreign target binds to a stub even when a project type shares the simple name (the
    qualification disambiguates it -- Copilot #886). `explicit` is False for a bare, non-`use`-bound
    name (`impl Tr for DynNode`): a project type of that name wins, and only with none does the bare
    name become a glob/prelude-import stub."""
    name = impl.type_name
    if not name or name in impl.type_parameters or name in _NON_TYPE_TOKENS:
        return None, False
    path = impl.type_path or _use_path_for(name, uses)
    if path is not None:
        first = path.split("::", 1)[0]
        if first in _PROJECT_PATH_ROOTS or first in project_modules or first in type_index:
            return None, False  # project-relative / names a project module or type -> not foreign
        return path, True  # written-qualified or `use`-bound -> definitely foreign
    return name, False  # bare fallback name -> only a stub if no project type claims it


def _qualified_receiver_path(type_text: str | None) -> str | None:
    """The `::`-qualified type path a receiver/qualifier writes (`&foo::Thing<'a>` -> "foo::Thing"),
    or None if it names no qualified foreign type (bare `Thing`, a primitive, or a project-rooted
    `crate::X`). Lets a known qualified receiver disambiguate two foreign types that share a simple
    name (Copilot #886)."""
    if not type_text:
        return None
    base = type_text.lstrip("&").strip()
    base = re.sub(r"^'\w+\s+", "", base)            # drop a reference lifetime
    base = base.replace("mut ", "").strip()
    base = base.split("<", 1)[0].strip()            # drop generic arguments
    if "::" not in base:
        return None
    if base.split("::", 1)[0] in _PROJECT_PATH_ROOTS:
        return None
    return base


def _foreign_method(name: str, method_index, *, owner_type_id: str | None = None,
                    owner_name: str | None = None, arg_count: int | None = None,
                    require_self: bool = False, refs: set[str] | None = None) -> tuple[str | None, bool]:
    """A method some local `impl ... for <foreign type>` block defined (#861), on a foreign-type
    stub (ids carry the `.externtype.` marker). `owner_type_id` matches the EXACT per-crate stub
    (a fully-qualified receiver/path -- disambiguates two same-leaf foreign types, #886);
    `owner_name` matches by the stub's simple name (a bare receiver). Mirrors the project-type
    rules: method syntax skips associated fns (require_self) and disambiguates by arity (#872);
    a tie resolves to nothing, falling back to the extern-placeholder path -- exactly what
    happened before the stub existed."""
    cands = [c for c in method_index.get(name, ()) if ".externtype." in c[0]]
    if owner_type_id is not None:
        cands = [c for c in cands if c[0] == owner_type_id]
    elif owner_name is not None:
        cands = [c for c in cands if c[2] == owner_name]
    if require_self:
        cands = [c for c in cands if c[4]]
    if arg_count is not None:
        cands = [c for c in cands if c[3] == arg_count]
    if _specialized_tie(cands, name, refs):
        return None, True
    matches = {c[1] for c in cands}
    return (next(iter(matches)) if len(matches) == 1 else None), False


@lru_cache(maxsize=16384)  # a project names the same few type texts over and over
def _type_refs(type_text: str | None) -> tuple[tuple[str, str | None], ...]:
    """`(name, written path)` for every identifier a type text names, in order: the last segment of a
    module path carries the path as written (`crate::a::Cfg` -> `("Cfg", "crate::a::Cfg")`), so it
    resolves by that path (#860); any other identifier -- a bare name, a path's leading segments, an
    associated-type projection (`Self::Item`, `<T as Tr>::Out`) -- carries None and reads lexically."""
    if not type_text:
        return ()
    out: list[tuple[str, str | None]] = []
    for m in _PLAIN_PATH_RE.finditer(type_text):
        segs = [seg for seg in m.group().split("::") if seg]
        module_path = len(segs) > 1 and not any(seg[:1].isupper() for seg in segs[:-1])
        out.extend((seg, m.group() if module_path and i == len(segs) - 1 else None)
                   for i, seg in enumerate(segs) if seg not in _NON_TYPE_TOKENS)
    return tuple(out)


def _type_uses_of(e: _TypeEntry) -> tuple[str, ...]:
    """`_type_uses` of a type entry, computed once per type (every method of the type reads it)."""
    if e._type_uses is None:
        e._type_uses = _type_uses(e.raw, e.uses)
    return e._type_uses


def _referenced_names(type_text: str | None) -> list[str]:
    return [name for name, _path in _type_refs(type_text)]


def _type_uses(rt: RawType, uses) -> tuple[str, ...]:
    """The `use` paths a struct's field types or an alias's target read (the glob imports, and every
    `use` binding a name they write): all a field-typed receiver, or a binding through the alias, needs
    to resolve where the type is declared. Stored on the node (hidden `_uses`), so a resync's seed stub
    reads it as a full ingest does."""
    names = {n for text in (*(f.type for f in rt.fields), rt.aliased) for n in _referenced_names(text)}
    out = []
    for u in uses:
        path, _, alias = u.partition(" as ")
        if u.endswith("::*") or (alias.strip() or path.strip().rsplit("::", 1)[-1]) in names:
            out.append(u)
    return tuple(out)


def _crate_display_name(target: cargo.CrateTarget, project_id: str) -> str:
    return target.name if target.package_dir else project_id.split("://", 1)[-1]


def _qualified(crate_name: str, dotted: str | None, name: str) -> str:
    """The path Rust code writes for an item: `crate::module::Name` (`dotted`: its module path, empty at
    the crate root). It lets a `Type::method` / `module::function` lookup hit the qualified-name tiers
    of core's find_symbol; items sharing a path (two trait impls' `fmt`) stay ambiguous."""
    return "::".join((crate_name, *(dotted.split(".") if dotted else ()), name))


def _owner_name(cal: _Callable) -> str:
    """The simple name of a method's owning type."""
    return cal.qualified.rsplit("::", 2)[-2]


def _real_linkage(cal: _Callable, crate_name: str, dotted_by_id, type_by_id) -> str | None:
    """ADR 0004 cross-repo `linkage_key` for a real callable, or None for a non-`pub` one (only a
    `pub` item is visible outside the crate, so only it can be a cross-repo target). Name-based, in
    the form a consumer writes: a free function -> `crate::module::name`; a method -> `Type::name`
    (a caller usually has the type in scope and writes `x.name()` / `Type::name()`, without the
    crate/module prefix)."""
    fn = cal.raw
    if fn.visibility != "pub" or cal.enclosing is not None:  # local to a body, whatever its visibility
        return None
    if cal.label == "Method":
        owner = type_by_id.get(cal.self_type_id)
        if owner is None:
            return None
        return ids.extern_function_key(f"{owner.name}::{fn.name}")
    # None/"" for a crate-root free function
    return ids.extern_function_key(_qualified(crate_name, dotted_by_id.get(cal.scope_id), fn.name))


def _path_segments(call) -> list[str]:
    raw = call.path or call.qualifier or ""
    return [s for s in raw.split("::") if s]


def _external_path(call, type_index, project_modules) -> "_External | None":
    """An unresolved `path` call (`a::b::func()`, `Type::assoc()`) -> an `_External` placeholder,
    UNLESS the leading segment names a project item (a project module or type) or is
    crate-relative (`crate`/`self`/`super`/`Self`) -- those are intra-project dangling refs, left
    dropped so a resync doesn't leave a stale node. stdlib roots -> origin="stdlib"."""
    segs = _path_segments(call)
    if not segs:
        return None
    first = segs[0]
    if first in _PROJECT_PATH_ROOTS or first in type_index or first in project_modules:
        return None
    if first.startswith("<"):  # `<Record as Encode>::encode()`: a qualified path names no linkable item
        return None
    qualified = "::".join([*segs, call.name])
    origin = "stdlib" if first in _STDLIB_ROOTS else "external"
    return _External(ids.extern_function_key(qualified), _extern_path_label(segs), call.name, qualified, origin)


def _extern_path_label(segs: list[str]) -> str:
    """The label of a path call's placeholder, from the path alone. `Type::f()` names the same
    placeholder id as a method call `recv.f()` on a `Type` receiver (both `extern://rust/Type::f`),
    which is a Method; the node is written once, so an edge that disagreed on the label would miss
    it in the writer's endpoint MATCH and be dropped. A type segment is capitalized (`Arc`, `String`,
    `HashMap`) or a primitive (`u64`); a lowercase segment is a module (`std::mem::swap`)."""
    owner = segs[-1]
    return "Method" if owner[:1].isupper() or owner in _PRIMITIVE_TYPES else "Function"


# A crate id: `{proj}/crate/[<pkg dir>/]<kind>.<name>`, anchored on the target kind.
_CRATE_ID_RE = re.compile(
    r"^.*?/crate/(?:.*/)?(?:%s)\.(?P<name>[^/]+)$"
    % "|".join(re.escape(k) for k in (cargo.KIND_LIB, cargo.KIND_BIN, cargo.KIND_TEST, cargo.KIND_EXAMPLE,
                                       cargo.KIND_BENCH, cargo.KIND_BUILD)))


def _crate_names(paths) -> set[str]:
    """The crate names (as `_scope_parts` reads them from ids) the files at `paths` compile into."""
    return {cargo.crate_target_for_path(p).name.lower() for p in paths}


@lru_cache(maxsize=8192)  # a handful of scopes, asked once per candidate of every path call
def _scope_parts(scope_id: str) -> tuple[str, str, tuple[str, ...]]:
    """`(crate id, crate name, module path)` of a function's scope id (a crate id, or `{crate id}/module/
    <dotted>`); the module path is empty for a crate root. The `/module/` suffix is split off first, and
    only when what precedes it is itself a crate id: a module named like a target (`lib.bar`) stays a
    module, and a package directory named `module` (`crates/module/lib.module`) stays a directory. The
    crate name is the path-derived one the id embeds (Cargo's hyphen->underscore form, lowercased), so a
    `[lib] name` override in Cargo.toml is not seen."""
    crate, sep, module = scope_id.rpartition("/module/")
    if sep and "/" not in module and (m := _CRATE_ID_RE.match(crate)):
        return crate, m.group("name"), tuple(module.split("."))
    m = _CRATE_ID_RE.match(scope_id)
    return scope_id, m.group("name") if m else "", ()


def _module_path_fits(cand: tuple[str, ...], written: list[str], rooted: bool = False) -> bool:
    """Can a function in module `cand` be what a path through modules `written` names? The looser rule
    behind an exact read from the caller's module: a file whose module the path layout can't see (an
    unconventional tree, a `#[path]` file) sits higher than its real module, so its segment is missing
    from the id (`sub` for `util::sub`; a crate root for `util::f()`): `cand` may drop the path's OUTER
    segments. A path relative
    to the caller's module (`util::sub`) may also be longer in the id (`x.util.sub`), so the innermost
    segments only have to agree as far as both go. A path from a crate root (`crate::util`,
    `dep::util`) may not: `outer.util` is not `crate::util`. No written module (`crate::f()`) means a
    crate-root function."""
    if not written:
        return not cand
    if rooted and len(cand) > len(written):
        return False
    n = min(len(cand), len(written))
    return cand[len(cand) - n:] == tuple(written[len(written) - n:])


def _call_path_segments(call, uses, project_modules, workspace_crates=frozenset()) -> tuple[list[str], str | None]:
    """A path call's qualifier segments, with a leading `use`-bound name spelled out when the `use` names
    project code -- a root, a project module or a workspace crate: `use crate::util as u; u::helper()` ->
    `crate::util`, `use crate as c; c::f()` -> `crate`, `use dep as d; d::f()` -> `dep`. A `use` of anything else (`use std::fs; fs::write()`) keeps the written path, which is what
    the extern placeholder is named by. Also returns the `use` path's head (`std`), whether or not it
    was spelled out: the call reads differently once a project module takes that name."""
    segs = _path_segments(call)
    if not segs or segs[0] in _PROJECT_PATH_ROOTS:
        return segs, None
    bound = _use_path_for(segs[0], uses) or _root_import_for(segs[0], uses)
    if bound is None:
        return segs, None
    head = bound.split("::")
    if head[0] in _PROJECT_PATH_ROOTS or head[0] in project_modules or head[0].lower() in workspace_crates:
        return [*head, *segs[1:]], head[0]
    return segs, head[0]


def _root_import_for(name: str, uses) -> str | None:
    """The single segment a `use crate as c` / `use dep as d` binds `name` to (`_use_path_for` wants a
    `::` path). Returned whether or not `dep` is a workspace crate yet: the caller records it either way."""
    return _use_bindings(uses if isinstance(uses, tuple) else tuple(uses))[1].get(name)


def _qualified_function_candidates(segs, cands, project_modules, caller_crate_id: str,
                                   caller_scope_id: str = "") -> list:
    """The free functions a path call (`lead::..::qual::name()`, `use` aliases spelled out) can mean.

    A project-relative path is first read exactly from the caller's module (#860): `child::f()` in `b`
    is `b::child::f`, `super::f()` the parent's, `crate::a::f()` crate-root `a`'s -- so a same-named
    `a::child::f` can't win the tie. Only when no candidate sits in that module (a re-export, a `#[path]`
    file, a 2015-edition crate-relative path) do the looser rules below decide, by the LEADING segment
    -- as `_external_path` decides project vs external -- so `othercrate::util::write()` stays external
    even when the project has a `util` module:

    - a crate-relative root or a project module (`crate::util::helper()`, `util::sub::helper()`): a
      function whose module path fits the written one (`_module_path_fits`) -- never one inside a
      differently named module (`tests::write` for `qf::write()`, `other::sub::helper` for
      `util::sub::helper()`). `crate::f()` means a crate-root function; `self::f()` / `super::f()`, not
      found where they point, take any candidate. These paths are relative
      to the caller's crate, so its own candidates win; another crate's are kept only when it has none,
      since a file's crate is inferred from its path alone (`src/main.rs` is the binary, the files its
      `mod` items load land in the library).
    - a workspace crate (`native_deps::util::build()`): that crate's functions whose module path fits
      the rest of the path (`native_deps::build()` means a crate-root one).
    - anything else (`fs::write()` with `use std::fs`, `env::var()`, an unknown `PH::make()`): none --
      whatever shares the name is not it, and the external-path placeholder names the call instead.

    A re-export (`pub use self::inner::f` in `util`, called as `util::f()`) is not followed."""
    if not cands:
        return []
    if not segs:
        return list(cands)
    lead, qual = segs[0], segs[-1]
    if (lead in _PROJECT_PATH_ROOTS or lead in project_modules) and caller_scope_id:
        scope = _module_scope_of(segs, caller_scope_id)
        exact = [c for c in cands if c[1] == scope]
        if exact:
            return exact
    if lead in _PROJECT_PATH_ROOTS or lead in project_modules:
        if qual in ("self", "super", "Self"):
            kept = list(cands)
        else:
            written = [s.lower() for s in segs if s not in _PROJECT_PATH_ROOTS]
            kept = [c for c in cands if _module_path_fits(_scope_parts(c[1])[2], written, lead == "crate")]
        own = [c for c in kept if _scope_parts(c[1])[0] == caller_crate_id]
        return own or kept
    written = [s.lower() for s in segs[1:]]
    return [c for c in cands
            if _scope_parts(c[1])[1] == lead.lower() and _module_path_fits(_scope_parts(c[1])[2], written, True)]


def _resolve_call(call, cal: _Callable, member_types: dict[str, str], type_index, function_index,
                  method_index, project_modules, caller_crate_id: str = "", path_refs: set[str] | None = None,
                  workspace_crates=frozenset(), bindings=(), path_modules=()):
    """A resolved local target `(target_id, target_label, extra_props)`, an `_External` placeholder
    for a nameable out-of-project callee (ADR 0004), or None to drop (unnameable, or an
    intra-project dangling reference a resync should clean up rather than materialize).

    A free-function path call also adds to `path_refs` the names its outcome rests on (see
    `_emit_callable_node`): the name it leads with when that name decided it (a project module, a
    workspace crate it bound in, a project type that suppresses its placeholder), the head of a `use` it
    spells out, and -- when project functions were in play -- the called name. A method call that
    specialized impls leave tied adds `Owner::name` (`_specialized_tie`); one on a receiver of
    unknown type that project methods of its name decide adds `*::name`.

    A call that binds nothing adds what it looked for, or adding that in another file would leave the
    caller unlinked: `Owner::name` on a known type, `name` for a bare `name()`, `*::name` otherwise."""
    if call.kind == "indirect":
        return None  # a call through a binding doesn't identify a static target by name
    if call.kind == "block_import":
        # A competing use can name a type instead of a value. Require an exact, known
        # crate-relative function before overriding the inherited binding.
        parts = [segment.strip() for segment in _path_segments(call)]
        if len(parts) < 2 or parts[0] != "crate" or not caller_crate_id:
            return None
        module = ".".join(parts[1:-1])
        scope = ids.module_id(caller_crate_id, module) if module else caller_crate_id
        matches = [fid for fid, owner in function_index.get(parts[-1], ()) if owner == scope]
        return (matches[0], "Function", {}) if len(matches) == 1 else None
    if call.kind == "free":
        cands = function_index.get(call.name)
        if not cands:
            if path_refs is not None:
                path_refs.add(call.name)
            return None  # a bare `foo()` -- no module/crate to name it by -> drop
        if len(cands) > 1:  # only a same-name tie needs the lexical read (as in `_resolve_target`)
            for scope in _lexical_scopes(call.name, cal.scope_id, call.path, cal.uses):
                seen = [c for c in cands if c[1] == scope]
                if seen:
                    return sorted(seen)[0][0], "Function", {}
        return sorted(cands)[0][0], "Function", {}

    if call.kind == "path":
        q = call.qualifier
        if q in ("Self", "self", None) and cal.self_type_id:
            mid, ambiguous = _method_on_type(cal.self_type_id, call.name, method_index, path_refs)
            if ambiguous:
                return None
            if mid:
                return mid, "Method", {}
            if path_refs is not None:
                path_refs.add(f"{_owner_name(cal)}::{call.name}")
        elif bindings:
            b = bindings[0]
            if b.parent_bound and b.target is None:
                return None
            owner, walk = b.owner, b.walk
            if owner is not None:
                mid, ambiguous = _method_on_type(owner.type_id, call.name, method_index, path_refs)
                if ambiguous:
                    return None
                if mid:
                    return mid, "Method", {"receiver_type": owner.name}
                if path_refs is not None:
                    path_refs.add(f"{owner.name}::{call.name}")
                if b.parent_owner:
                    return None
            else:
                # `DynNode::assoc()` / `foo::Thing::assoc()` where the type is a foreign one a local
                # impl extends (#861). A fully-qualified path keys the exact per-crate stub first, so
                # two same-leaf foreign types don't collide (#886); a bare qualifier falls back to a
                # leaf-name match. No arity filter, matching the project-type path above (path syntax
                # may pass the receiver as the first argument, so arg_count isn't comparable).
                qpath = _qualified_receiver_path(call.path)
                if qpath is not None:
                    mid, ambiguous = _foreign_method(call.name, method_index, refs=path_refs,
                                                     owner_type_id=ids.foreign_type_id(caller_crate_id, qpath))
                    if ambiguous:
                        return None
                    if mid:
                        return mid, "Method", {"receiver_type": q}
                for owner_name in dict.fromkeys((q, *walk.names)):  # `Alias = Map` + `impl Tr for Map`
                    mid, ambiguous = _foreign_method(call.name, method_index, owner_name=owner_name, refs=path_refs)
                    if ambiguous:
                        return None
                    if mid:
                        return mid, "Method", {"receiver_type": owner_name}
                if walk.foreign:
                    # `Map::new()` with `type Map = std::collections::HashMap<..>`: the callee is the ALIASED
                    # type's, named as a direct `std::collections::HashMap::new()` call would name it --
                    # never dropped as intra-project dangling just because `Map` is a project name.
                    hit = _external_path(RawCall(name=call.name, kind="path", path="::".join(walk.foreign)),
                                         type_index, project_modules)
                    return hit
        segs, use_head = _call_path_segments(call, cal.uses, project_modules, workspace_crates)
        cands = _qualified_function_candidates(segs, function_index.get(call.name, ()), project_modules,
                                               caller_crate_id, cal.scope_id)
        project = bool(segs) and (segs[0] in _PROJECT_PATH_ROOTS or segs[0] in project_modules)
        if path_refs is not None:
            decided = bool(segs) and (project or cands or segs[0] in type_index)
            path_refs.update(n for n in (use_head, segs[0] if decided else None)
                             if n and n not in _PROJECT_PATH_ROOTS)
            if project or cands:  # bound, dropped or a fallback: another `name` can change the pick
                path_refs.add(call.name)
        if cands:  # a `module::func()` free-function call
            return sorted(cands)[0][0], "Function", {}
        if segs != _path_segments(call):  # `u::f()` read through its `use`: named as spelled out
            call = RawCall(name=call.name, kind="path", path="::".join(segs), qualifier=segs[-1])
        return _external_path(call, type_index, project_modules)  # `std::mem::swap`, `Type::new`, ...

    # method call: receiver.name()
    recv = call.receiver
    if recv == "self":
        if cal.self_type_id:
            mid, _ = _method_on_type(cal.self_type_id, call.name, method_index, path_refs)
            if mid:
                return mid, "Method", {}
            if path_refs is not None:
                path_refs.add(f"{_owner_name(cal)}::{call.name}")
        return None  # a missing method on our own type -> intra-project dangling -> drop
    if recv is not None:
        rtype = member_types.get(recv)
        if rtype is not None:
            names = [b.name for b in bindings]
            walks: dict[str, _AliasWalk] = {}
            # The receiver type itself, as opposed to a `Vec<super::T>` argument (`super::T` counts
            # its path segments too). A parent-bound receiver missing the method is dropped like any
            # project type's, after its arguments get their autoderef chance (`Wrapper<super::T>`),
            # and before a foreign stub sharing only its leaf name (`dep::Request`) can take it.
            outer, parent_head = len(_type_refs(rtype.partition("<")[0])), False
            for i, b in enumerate(bindings):
                if b.parent_bound and b.target is None and i < outer:
                    return None  # an ambiguous parent binding
                owner = b.owner
                walks.setdefault(b.name, b.walk)
                if owner is not None:
                    mid, ambiguous = _method_on_type(owner.type_id, call.name, method_index, path_refs)
                    if ambiguous:
                        return None
                    if mid:
                        return mid, "Method", {"receiver_type": owner.name}
                    if path_refs is not None:  # an added method can re-decide this call without an edge
                        path_refs.add(f"{owner.name}::{call.name}")
                    if b.parent_owner:
                        parent_head = parent_head or i < outer
            if parent_head:
                return None
            # A foreign receiver type whose method a local `impl Trait for <foreign>` block defined
            # (#861) -- resolve to the real method instead of an extern placeholder. A fully-qualified
            # receiver (`x: foo::Thing`) keys the exact per-crate stub, so two same-leaf foreign types
            # don't collide (#886); a bare receiver falls back to a leaf-name match. Method syntax:
            # skip associated fns, arity-disambiguate (#872); a tie falls through to the placeholder.
            qpath = _qualified_receiver_path(rtype)
            if qpath is not None:
                mid, ambiguous = _foreign_method(
                    call.name, method_index, owner_type_id=ids.foreign_type_id(caller_crate_id, qpath),
                    arg_count=call.arg_count, require_self=True, refs=path_refs)
                if ambiguous:
                    return None
                if mid:
                    return mid, "Method", {"receiver_type": qpath.rsplit("::", 1)[-1]}
            for tn in names:
                for owner_name in dict.fromkeys((tn, *walks[tn].names)):  # `Alias = Map` + `impl Tr for Map`
                    mid, ambiguous = _foreign_method(call.name, method_index, owner_name=owner_name,
                                                     arg_count=call.arg_count, require_self=True, refs=path_refs)
                    if ambiguous:
                        return None
                    if mid:
                        return mid, "Method", {"receiver_type": owner_name}
            # Receiver's type is known but no project type owns the method. If its head (outermost)
            # type is a project type, this is an intra-project dangling call -> drop; otherwise the
            # receiver is an external type (`String`, `Vec`, another crate's) -> a nameable method.
            head = names[0] if names else None
            if head is not None and head in type_index:
                # `m: Map` with `type Map = HashMap<..>`: name the method by the aliased type
                # (`HashMap::len`). A non-path alias -- a tuple `(K, u64)`, a raw pointer `*mut T` --
                # names no type, so the call is dropped rather than pinned on an element type.
                walk = walks.get(head) or _AliasWalk()
                if not walk.foreign or walk.foreign[-1] in type_index:
                    return None
                head = walk.foreign[-1]
            if head is None:
                return None
            qualified = f"{head}::{call.name}"
            return _External(ids.extern_function_key(qualified), "Method", call.name, qualified,
                             "external", {"receiver_type": head})
    # Unknown receiver -> name-based, arity-disambiguated. Foreign-type stub methods (#861) stay
    # OUT of this: the trait's own declaration is the conservative pre-stub target and must keep
    # winning (counting the stub's method too would make every such call ambiguous -> dropped,
    # a recall regression; the deep pass re-points trait-decl edges at the concrete impl).
    std_arities = _STD_METHOD_ARITIES.get(call.name)
    if std_arities is not None and (call.arg_count is None or call.arg_count in std_arities):
        # The untyped receiver may be a std type (`opt.map(f)`, `xs.iter().map(f)`) whose same-named,
        # same-arity method the project index can't list: a second candidate -> ambiguous, whatever the
        # project defines. No ref either: nothing an edit adds or removes can bind it.
        return None
    cands = [cand for cand in method_index.get(call.name, ()) if ".externtype." not in cand[0]]
    if not cands:
        if path_refs is not None:
            path_refs.add(f"*::{call.name}")
        return None  # unknown receiver, no project method by that name -> can't name it -> drop
    # One entry per method id FIRST: cfg-gated duplicate definitions share the id (one target, not
    # an ambiguity), and keeping the FIRST entry keeps this judgment aligned with the node the
    # `_once` dedup authored -- whose is_associated/Parameter props are exactly what the incremental
    # seed reads back, so full and incremental shape-filter identically (#884 review).
    by_id: dict[str, tuple] = {}
    for cand in cands:
        by_id.setdefault(cand[1], cand)
    # Method syntax dispatches on a receiver: an associated fn (`Store::new`) can never be the
    # target of `x.name()`, so it must not block the one method that can be (#872 review).
    picked = [cand for cand in by_id.values() if cand[4]]
    # A method the caller can't name (private to another module) can't be the target either: a foreign
    # crate's `node.data()` must not edge to the project's one, private `data`.
    picked = [cand for cand in picked if _can_call(cal.scope_id, cand[5], path_modules)]
    if call.arg_count is not None:
        # Rust has no overloading, so a same-named method with a different parameter count can never
        # be this call's target -- the zero-arg `a.check()` must not edge to `B::check(&self, name)`
        # (#872). `param_count` excludes `self`, matching `arg_count`'s receiver exclusion.
        picked = [cand for cand in picked if cand[3] == call.arg_count]
    if path_refs is not None:
        # The outcome rests on every project method named `name` (their ids, shapes and visibility), wherever it
        # is defined: adding, removing or reshaping one can bind, unbind or retarget this call with no
        # edge of it removed. incremental._unknown_receiver_caller_files pulls callers by this ref.
        path_refs.add(f"*::{call.name}")
    if not picked:
        return None  # every same-named project method has the wrong shape -> drop, don't guess
    if len(picked) > 1:
        # Several same-named, same-arity project methods and no receiver type: a pick would be a
        # coin flip that poisons `who_calls` in both directions. No edge, per the module contract
        # ("ambiguous ... produce no edge rather than a wrong guess"); the site still counts as
        # unresolved via the None return, and the deep rust-analyzer pass resolves it properly.
        return None
    return picked[0][1], "Method", {}


def _is_incomplete_dispatch(call, member_types: dict[str, str], generics: set[str], in_trait: bool = False) -> bool:
    """True when a call's edge (if any) can't name the CONCRETE callee -- so `who_calls` on the real
    target still misses this caller (#792):
      * a method on a GENERIC-param / `dyn Trait` / `impl Trait` receiver (keyed by the type variable or
        trait, not the monomorphized/vtable target -- even when it resolves to a project trait's decl);
      * a path call qualified by a generic param (`T::default()` -> keyed by `T`, not the concrete impl);
      * a `self.m()` call inside a TRAIT default method (`self` is the unknown implementor -- it binds to
        the trait's decl, not the overriding impl).
    A concrete receiver type or a concrete path (`std::mem::swap`, `String::new`), and `self.m()` in a
    concrete `impl`, are genuinely resolvable, so they are NOT flagged (counting them would be noise)."""
    if call.kind == "path":
        return call.qualifier in generics  # `T::default()` where T is a generic in scope
    if call.kind != "method":
        return False
    if call.receiver == "self":
        return in_trait  # trait default method: the concrete implementor is unknown; concrete impl is fine
    rt = member_types.get(call.receiver or "", "")
    if "dyn " in rt or "impl " in rt:
        return True
    base = re.sub(r"^'\w+\s+", "", rt.lstrip("&").strip())  # drop a reference lifetime: `&'a T` -> `T`
    base = base.replace("mut ", "").strip().split("<", 1)[0].strip()
    return base in generics


def _resolve_calls(cal: _Callable, type_fields, type_index, function_index, method_index,
                   project_modules, emitted_externs: set[str], type_by_id,
                   caller_crate_id: str, workspace_crates, path_parents
                   ) -> tuple[list[GraphNode | GraphEdge], int, list[str]]:
    """Resolve a callable's call sites ONCE -> (CALLS edges + extern placeholder nodes, unresolved
    count, path refs -- see `_emit_callable_node`). A call site is counted as unresolved -- meaning this callable's callees (and the callers of
    its unknown targets) may be incomplete -- when:
      * it produced no edge (unknown receiver / intra-project dangling / an ambiguous unknown-receiver
        call that several same-named, same-arity project methods could satisfy, #872);
      * it's a macro-internal call-like site (`cal.raw.unresolved_macro_calls`);
      * it's a generic / `dyn` / `impl` dispatch (method on such a receiver, or a `T::assoc()` path):
        the edge, if any, targets a type-variable placeholder or a trait decl -- NOT the concrete
        method -- so this counts EVEN when it resolved to a project node (_is_incomplete_dispatch).
    A plain stdlib/other-crate external (concrete receiver type, or a concrete path) is genuinely
    external and reconciles cross-repo, so it does NOT count. Generics in scope = the method's own +
    its enclosing impl block's + its owning type's (so `impl<T> Foo<T>` method params counted too)."""
    # A field's type reads names where its struct declares it -- that module and its `use`s -- not
    # where the impl block sits (`impl crate::a::Cfg` in `b`); a parameter's, where the method does.
    # `self.f.m()` reads the field alone (`field_types`); a bare `f.m()` reads a parameter `f` first,
    # then a same-named field (`member_types`).
    field_types: dict[str, str] = {}
    field_scopes: dict[str, tuple[str, tuple[str, ...]]] = {}
    if cal.self_type_id:
        field_types = type_fields.get(cal.self_type_id, {})
        owner = type_by_id.get(cal.self_type_id)
        if owner is not None and owner.scope_id:
            field_scopes = dict.fromkeys(field_types, (owner.scope_id, _type_uses_of(owner)))
    member_types = dict(field_types)
    member_scopes = dict(field_scopes)
    for p in cal.raw.parameters:
        if p.type:
            member_types[p.name] = p.type
            member_scopes.pop(p.name, None)
    generics = set(cal.raw.type_parameters) | set(cal.impl_generics)  # fn + enclosing-impl generics
    if cal.self_type_id:  # + the owning type's own generics (`struct Foo<T>` / `trait Bar<T>`)
        owner = type_by_id.get(cal.self_type_id)
        if owner is not None:
            generics |= set(getattr(owner.raw, "type_parameters", ()))
    in_trait = cal.owner_label == "Interface"  # a trait default method: self dispatches to an unknown impl

    items: list[GraphNode | GraphEdge] = []
    emitted: set[str] = set()
    # One CALLS edge per (caller, target), carrying the line of every call site that reached it (`lines`,
    # sorted, capped at _MAX_CALL_LINES) -- the call-site evidence ask/locate/get_context cite (#950).
    edge_lines: dict[str, set[int]] = {}
    unresolved = cal.raw.unresolved_macro_calls  # macro-internal calls never produce an edge
    path_refs: set[str] = set()
    for call in cal.raw.calls:
        if call.receiver_is_self_field:
            receiver_types, receiver_scopes = field_types, field_scopes
        else:
            receiver_types, receiver_scopes = member_types, member_scopes
        # Read the type where it is written (a field in its struct's scope). Alias
        # dependencies and method resolution must use the same binding.
        refs: tuple = ()
        if call.kind == "path" and call.qualifier not in (None, "Self", "self"):
            scope, uses, refs = cal.scope_id, cal.uses, ((call.qualifier, call.path),)
        elif call.kind == "method" and call.receiver not in (None, "self"):
            scope, uses = receiver_scopes.get(call.receiver, (cal.scope_id, cal.uses))
            refs = _type_refs(receiver_types.get(call.receiver))
        bindings = []
        for name, path in refs:
            target, parent_bound, bound = _type_binding(name, path, scope, uses, type_index, path_parents)
            bindings.append(_Binding(bound, target, parent_bound,
                                     *_bind_type(target, type_index, project_modules, path_parents)))
        hit = _resolve_call(call, cal, receiver_types, type_index, function_index, method_index,
                            project_modules, caller_crate_id, path_refs, workspace_crates, bindings, path_parents.parents)
        for alias_id in _call_alias_deps(bindings):
            if alias_id not in emitted:
                emitted.add(alias_id)
                items.append(GraphEdge("DEPENDS_ON", cal.label, {"id": cal.id}, "TypeAlias", {"id": alias_id}))
        if hit is None:
            unresolved += 1  # a nameable-but-unresolved call site -> no edge, flag incompleteness
            continue
        # An edge IS emitted below, but count the site as unresolved when it can't name the concrete
        # callee -- a generic/dyn/impl dispatch (even one resolved to a project trait decl, whose real
        # impls stay unknown). Per call site, before dedup.
        if _is_incomplete_dispatch(call, receiver_types, generics, in_trait):
            unresolved += 1
        if isinstance(hit, _External):
            # Unresolved but nameable (stdlib / other-crate / external type): a placeholder node
            # keyed by its cross-repo linkage, reached by an ordinary CALLS edge (ADR 0004). A
            # later ingest of the defining repo heals the edge onto the real node (core reconcile).
            if hit.eid in emitted:
                edge_lines.get(hit.eid, set()).update(call.lines)
                continue
            emitted.add(hit.eid)
            edge_lines[hit.eid] = set(call.lines)
            if hit.eid not in emitted_externs:
                emitted_externs.add(hit.eid)
                items.append(GraphNode(hit.label, {"id": hit.eid}, {
                    "name": hit.name, "qualified_name": hit.qualified, "resolved": False,
                    "origin": hit.origin, "linkage_key": hit.eid,
                }))
            items.append(GraphEdge("CALLS", cal.label, {"id": cal.id}, hit.label, {"id": hit.eid},
                                   {"resolution": "external", **hit.extra}))
            continue
        target_id, target_label, extra = hit
        if target_id == cal.id:
            continue
        if target_id in emitted:
            edge_lines.get(target_id, set()).update(call.lines)
            continue
        emitted.add(target_id)
        edge_lines[target_id] = set(call.lines)
        items.append(GraphEdge("CALLS", cal.label, {"id": cal.id}, target_label, {"id": target_id},
                               {"resolution": "name", **extra}))
    for item in items:
        if isinstance(item, GraphEdge) and item.rel_type == "CALLS":
            item.properties["lines"] = sorted(edge_lines[item.to_key["id"]])[:_MAX_CALL_LINES]
    return items, unresolved, sorted(path_refs)


# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them): enough to cite every site of
# a normal call relationship, bounded so a generated/huge function can't bloat one edge.
_MAX_CALL_LINES = 20


def _depends_on(source_label: str, source_id: str, type_texts, type_index, skip_type_id: str | None,
                already: set[str] = frozenset(), *, scope_id: str = "", uses=(), path_parents=None
                ) -> Iterator[GraphEdge]:
    refs = dict.fromkeys(ref for tt in type_texts for ref in _type_refs(tt))
    emitted: set[str] = set(already)
    for name, path in refs:
        target, _, _ = _type_binding(name, path, scope_id, uses, type_index, path_parents)
        if target is None or target.type_id in emitted or target.type_id == skip_type_id:
            continue
        emitted.add(target.type_id)
        yield GraphEdge("DEPENDS_ON", source_label, {"id": source_id}, target.kind, {"id": target.type_id})


# -- helpers -------------------------------------------------------------------------------

def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _basename(path: str) -> str:
    return _norm(path).rsplit("/", 1)[-1]


def _package_name(package_dir: str, project_id: str) -> str:
    """Path-derived display name for a Package node: the manifest directory's basename (Cargo's own
    hyphen->underscore normalization), or the project name for the repo-root package. Id-derived (the
    package id embeds the dir), so every member file emits the identical node. git_sync's reconcile
    overrides it with the declared `[package].name` when a manifest gives a different one."""
    if not package_dir:
        return project_id.split("://", 1)[-1]
    return package_dir.rsplit("/", 1)[-1].replace("-", "_")
