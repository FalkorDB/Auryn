"""Rust binding for the AUTHORED-SHARED incremental resync engine (core/incremental_scoped.py,
ADR 0005) -- the fourth language on it (after C, Go, Java), validating again that the engine + its
fixes (definition ownership, order-independent multi-definer winner, v2 blast-radius narrowing)
carry over with only per-language glue and NO core changes.

Rust is authored-shared like Go/Java but with a hierarchical MODULE tier: a Struct/Enum/Interface/
Function/Method/Const is keyed under its containing module (`rust://<proj>/module/<dotted>...`) or,
for a crate-root item, directly under the project id -- NOT under a file. Many files feed the
crate-root scope (and each `mod`), and a type's methods live in separate `impl` blocks that may sit
in a different file than the struct. So the per-file ownership handle is the `File-[:DEFINES]->entity`
edge (added in resolution.py, uniform with Go/C): a struct's DEFINES comes from its declaring file,
an impl-block method's from the impl's file. Rust has no forward declarations, so there is no
declaration/definition split -- definition_rels == provenance_rels == ("DEFINES",). It shares C's/Go's
multi-definition collision (a multi-binary crate's several crate-root `fn main`), handled by the same
file-path sort + co-definer closure + keep-first node dedup.

Supplies the two language-specific pieces -- reconstructing Rust's resolution tables from the graph
(`read_rust_index`) and emitting a subset against them (`resolution.resolve_incremental`) -- plus the
declarative spec. Correctness (incremental == full) is enforced by tests/sync/test_delta_differential
(single repo) and tests/sync/test_delta_cross_repo (bidirectional cross-repo).

Note on `satisfied_linkage_keys` (left None, unlike C/Go): Rust's fast resolver DROPS an unresolved
bare/name-based call rather than materializing a placeholder, and a cross-module/crate placeholder's
id embeds the caller-written path (`extern://rust/a::b::f`) which a definer can't predict -- so the
linkage-key placeholder-satisfaction closure doesn't fit. Cross-repo re-binding still works via the
standard reconcile/demote path (ADR 0004). An *untouched* caller whose dropped call would newly resolve
to a callee added in another file this sync is pulled by the name it recorded when the call bound
nothing (core RESOLUTION_REFS, `resolution._resolve_call`) -- once the caller has been read by a resolver
that records it; a graph built before keeps missing it until the caller's file is next re-read.
"""

from __future__ import annotations

from collections import Counter, defaultdict

from auryn.core.graph_client import (
    SHARED_NODE_LABEL,
    GraphWriter,
    pair_slices,
    ro_rows_chunked,
    ro_rows_each,
    semantic_label,
)
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import (
    ChangeSet,
    ScopedSpec,
    incremental_sync_authored,
    resolution_ref_caller_files,
)
from auryn.ingestors.rust import cargo, ids, resolution
from auryn.ingestors.rust.file_parser import parse_source
from auryn.ingestors.rust.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.rust.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.rust.raw_model import RawField
from auryn.ingestors.rust.schema import NODE_SCHEMAS

__all__ = ["ChangeSet", "RUST_SPEC", "read_rust_index", "incremental_rust_sync"]

# Edge classification (see core/incremental_scoped.read_authored_fingerprints):
#  - provenance (File→entity ownership handle): DEFINES.
#  - lateral (source-owned): CALLS + DEPENDS_ON + IMPLEMENTS + EXTENDS + DEFINED_IN (all sourced at a
#    func/method/type/field node, all re-emitted when that node's file re-emits). DEFINED_IN (type->its
#    File) is source-owned by the type: when the type MOVES to another file its old DEFINED_IN must be
#    diffed away, so it has to be read back with the type -- else the stale edge survives (incremental != full).
#  - containment (target-owned): the structural spine, incl. the Module tier + HAS_FILE.
#  - symbol-ref (reverse-dep closure): a change to a type/func/method/trait affects its callers,
#    type-dependents, implementers and sub-traits -> CALLS + DEPENDS_ON + IMPLEMENTS + EXTENDS (NOT
#    DEFINED_IN: moving a type's file doesn't change the type node, so dependents need no re-resolve).
_PROVENANCE_RELS = ("DEFINES",)
_LATERAL_RELS = ("CALLS", "DEPENDS_ON", "IMPLEMENTS", "EXTENDS", "DEFINED_IN")
_CONTAINMENT_RELS = ("HAS_PACKAGE", "HAS_TARGET", "HAS_MODULE", "HAS_SUBMODULE", "HAS_FILE",
                     "HAS_TYPE", "HAS_FUNCTION", "HAS_NESTED_FUNCTION", "HAS_METHOD", "HAS_FIELD", "HAS_ENUM_MEMBER",
                     "HAS_PARAMETER", "HAS_CONST")
_SYMBOL_REF_RELS = ("CALLS", "DEPENDS_ON", "IMPLEMENTS", "EXTENDS")
_TARGETABLE = ("Struct", "Enum", "Interface", "TypeAlias", "Function", "Method")


def _scope_key(path: str) -> str:
    """A file's stable scope key = normalized path -- exactly what `File.path`/`file_id` use."""
    return path.replace("\\", "/").lstrip("./")


def _rust_project_node(project_name, repo_uri, proj_id, target_sha, ref) -> GraphNode:
    return GraphNode("Project", {"id": proj_id},
                     {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref})


def _type_names(text: str | None) -> set[str]:
    return set(resolution._referenced_names(text)) if text else set()


def _rust_referenced_names(rf) -> set[str]:
    """Bare/qualified names an emit file references cross-file (call names + type refs). Only used to
    bound the seed; read_rust_index seeds the whole non-emit index, so over-collecting is harmless."""
    names: set[str] = set()

    def walk(scope) -> None:
        for fn in resolution.with_macro_functions(getattr(scope, "functions", [])):
            names.update(c.name for c in fn.calls)
            names.update(_type_names(fn.return_type))
            for p in fn.parameters:
                names.update(_type_names(p.type))
        for rt in getattr(scope, "types", []):
            names.update(rt.supertraits)
            for f in rt.fields:
                names.update(_type_names(f.type))
            for m in resolution.with_macro_functions(rt.trait_methods):
                names.update(c.name for c in m.calls)
        for impl in getattr(scope, "impls", []):
            names.add(impl.type_name)
            if impl.trait_name:
                names.add(impl.trait_name)
            for m in resolution.with_macro_functions(impl.methods):
                names.update(c.name for c in m.calls)
                names.update(_type_names(m.return_type))
                for p in m.parameters:
                    names.update(_type_names(p.type))
        for m in getattr(scope, "modules", []):
            walk(m)

    walk(rf)
    return {n for n in names if n}


def _rust_satisfied_linkage_keys(raws) -> set[str]:  # unused (spec sets satisfied_linkage_keys=None)
    return set()


def _rust_type_defs(raw, proj_id: str) -> list[tuple[str, str, str]]:
    """(type_id, kind, name) of every type (aliases included) the file defines, nested modules too --
    the SAME ids the emitter computes (`resolution.iter_scopes`: its crate plus its file-module path)."""
    return [(ids.type_id(sid, rt.kind, rt.name, rt.type_parameters), rt.kind, rt.name)
            for scope, sid, _ in resolution.iter_scopes(raw, _crate_id_of(raw, proj_id))
            for rt in getattr(scope, "types", [])]


def _rust_module_names(raw) -> set[str]:
    """The segment name of every module the file declares or defines (`mod x;`, `mod x { .. }`, nested)."""
    out: set[str] = set()
    stack = list(getattr(raw, "modules", []))
    while stack:
        m = stack.pop()
        out.add(m.name)
        stack.extend(getattr(m, "modules", []))
    return out


def _placeholder_caller_files(writer: GraphWriter, names) -> set[str]:
    """Files defining a caller of an `extern://rust/<name>::..` placeholder, for each name."""
    out: set[str] = set()
    for name in sorted(names):
        prefix = f"extern://rust/{name}::"
        out |= {str(f) for (f,) in writer.ro_query(
            f"MATCH (p:{SHARED_NODE_LABEL}) WHERE p.id >= $lo AND p.id < $hi AND p.resolved = false "
            "MATCH (x)-[:CALLS]->(p) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
            {"lo": prefix, "hi": prefix + chr(0xFFFF)}).result_set}
    return out


def _rust_function_defs(raw, proj_id: str) -> list[tuple[str, str, str]]:
    """(function_id, name, crate name) of every free function the file defines, nested modules too -- the
    SAME ids the emitter computes. The crate name is the one a crate-qualified call matches (resolution
    `_scope_parts`)."""
    crate = cargo.crate_target_for_path(raw.path).name.lower()
    return [(ids.function_id(sid, fn.name, [p.type for p in fn.parameters]), fn.name, crate)
            for scope, sid, _ in resolution.iter_scopes(raw, _crate_id_of(raw, proj_id))
            for fn in getattr(scope, "functions", [])]


def _path_ref_caller_files(writer: GraphWriter, proj_id: str, emit_raws, touched_fids,
                           declared: set[str], added_modules: set[str], removed_types: set[str]) -> set[str]:
    """Files defining a caller whose free-function path calls an edit can re-decide without removing the
    id they point at (or with no edge at all): those whose resolution refs (core RESOLUTION_REFS, written by
    resolution._emit_callable_node)
    hold a name the edit adds or drops within this project --

    - a module name new to the project (`added_modules`), or one whose last declaration goes: a touched
      (emit or removed) file declared it before the edit, the emit files don't (`declared`), and no
      other file of this project does;
    - a type name one of whose definitions a touched file drops (`PH::make()` is dropped while `PH` is
      a project type, a placeholder once it isn't);
    - a crate that gains its first file or loses its last (`use dep::util as u` reads as project code
      only while `dep` is a workspace crate);
    - the name of a newly added free function: a dropped `qf::write()` now binds it, and a fallback
      (a crate-root `write`, another crate's) loses to it.

    A newly added function also re-decides a crate-qualified call already on a placeholder
    (`othercrate::write()` -> `extern://rust/othercrate::write` before that crate had one): pull the
    callers of placeholders under the crate's name that end in the function's name.
    The graph is still the pre-edit one here."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    touched = list(touched_fids)
    before = {str(n) for (n,) in ro_rows_chunked(
        writer, "MATCH (f:File)-[:DEFINES]->(m:Module) WHERE f.id IN $fids RETURN DISTINCT m.name",
        {"fids": touched}, "fids")} - declared
    if before:
        touched_set = set(touched)
        before -= {str(n) for n, f in ro_rows_chunked(
            writer,
            "MATCH (f:File)-[:DEFINES]->(m:Module) WHERE m.name IN $names AND f.id >= $lo AND f.id < $hi "
            "RETURN DISTINCT m.name, f.id",
            {"names": sorted(before), "lo": lo, "hi": hi}, "names")
            if str(f) not in touched_set}  # `NOT f.id IN $fids` can't be chunked: filter here
    all_fids = [str(fid) for (fid,) in writer.ro_query(
        "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi RETURN f.id", {"lo": lo, "hi": hi}).result_set]
    path_of = {fid: fid[len(proj_id) + len("/file/"):] for fid in all_fids}
    gone_fids = set(touched) - {ids.file_id(proj_id, raw.path) for raw in emit_raws}
    crates = resolution._crate_names(path_of.values()) ^ (
        resolution._crate_names(p for fid, p in path_of.items() if fid not in gone_fids)
        | resolution._crate_names(raw.path for raw in emit_raws))
    fn_defs = [d for raw in emit_raws for d in _rust_function_defs(raw, proj_id)]
    existing = {str(fid) for (fid,) in ro_rows_chunked(
        writer, "MATCH (f:Function) WHERE f.id IN $ids RETURN f.id", {"ids": [fid for fid, _, _ in fn_defs]}, "ids",
    )} if fn_defs else set()
    added_fns = {(name, crate) for fid, name, crate in fn_defs if fid not in existing}
    names = sorted(before | added_modules | removed_types | crates | {name for name, _ in added_fns})
    if not names:
        return set()
    out = resolution_ref_caller_files(writer, proj_id, names)
    by_crate: dict[str, set[str]] = defaultdict(set)
    for name, crate in added_fns:
        by_crate[crate].add(name)
    for crate, fns in sorted(by_crate.items()):
        prefix = f"extern://rust/{crate}::"
        out |= {str(f) for (f,) in ro_rows_chunked(
            writer,
            f"MATCH (p:{SHARED_NODE_LABEL}) WHERE p.id >= $plo AND p.id < $phi AND p.resolved = false "
            "AND p.name IN $fns MATCH (x)-[:CALLS]->(p) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
            {"plo": prefix, "phi": prefix + chr(0xFFFF), "fns": sorted(fns)}, "fns")}
    return out


def _scopes(raw):
    """The file and every module nested in it (each carries its own `types`/`impls`)."""
    stack = [raw]
    while stack:
        scope = stack.pop()
        yield scope
        stack.extend(reversed(getattr(scope, "modules", [])))  # popped in declaration order, as emitted


def _crate_id_of(raw, proj_id: str) -> str:
    ct = cargo.crate_target_for_path(raw.path)
    return ids.crate_id(proj_id, ct.package_dir, ct.kind, ct.name)


def _specialized_caller_files(writer: GraphWriter, proj_id: str, emit_raws, touched_fids) -> set[str]:
    """Files defining a caller whose method call an edit re-decides through a SIBLING candidate. A
    method call on an owner with several same-named candidates, one of them a specialized impl
    (`impl Slot<u8>` + `impl Slot<String>`), stays unresolved (resolution._specialized_tie); with one
    candidate it binds. So adding or removing a candidate flips untouched callers without removing the
    id they point at: a caller bound to a surviving sibling (found by its CALLS edge), or one that
    abstained (no edge; it recorded `Owner::name` in its resolution refs, core RESOLUTION_REFS).

    A group is an owner and a method name; it counts when the edit touches one of its methods and a
    specialized candidate is or was in it. Touched groups come from the methods the touched (emit or
    removed) files defined before the edit, and the impls the emit files define after it. An impl
    names its owner as written, so it stands for every type an alias chain from that name reaches,
    and for the foreign-type stub its path keys (a stub is named after its FIRST impl's spelling,
    `use std::vec::Vec as Bytes` -> `Bytes`, so another spelling finds it only by id). An impl through
    an alias counts as specialized, since the alias can carry the arguments. The recorded ties of
    every touched group are re-decided, specialized or not. The graph is still the pre-edit one here."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    marker = ids.IMPL_SPECIALIZATION_MARKER
    groups: set[tuple[str, str]] = set()  # (owner name or stub id, method name)
    specialized: set[tuple[str, str]] = set()
    for owner, name, is_specialized in ro_rows_chunked(
        writer,
        "MATCH (f:File)-[:DEFINES]->(m:Method)<-[:HAS_METHOD]-(o) WHERE f.id IN $fids "
        "RETURN DISTINCT o.name, m.name, m.id CONTAINS $marker",
        {"fids": list(touched_fids), "marker": marker}, "fids"):
        groups.add((str(owner), str(name)))
        if is_specialized:
            specialized.add((str(owner), str(name)))
    impls = [(raw, scope, impl) for raw in emit_raws for scope in _scopes(raw) for impl in scope.impls
             if impl.methods]
    if impls:
        targets = _alias_table(writer, proj_id, emit_raws)
        for raw, scope, impl in impls:
            owners, frontier = {impl.type_name}, [impl.type_name]
            while frontier:  # `owners` stops a cycle
                for aliased, _ in targets.get(frontier.pop(), ()):
                    segs = resolution._type_path_head(aliased)
                    if segs and segs[-1] not in owners:
                        owners.add(segs[-1])
                        frontier.append(segs[-1])
            qualified = impl.type_path or resolution._use_path_for(impl.type_name, scope.uses) or impl.type_name
            owners.add(ids.foreign_type_id(_crate_id_of(raw, proj_id), qualified))
            maybe = bool(impl.self_specialization or impl.trait_specialization or impl.type_name in targets)
            for owner in owners:
                for m in impl.methods:
                    groups.add((owner, m.name))
                    if maybe:
                        specialized.add((owner, m.name))
    if not groups:
        return set()
    # Canonicalize every group to its owner's NAME (what a tie records and what callers match on).
    owners = sorted({o for o, _ in groups})
    named: set[tuple[str, str]] = {g for g in groups if ".externtype." not in g[0]}
    for oname, oid, n, spec in ro_rows_each(
        writer,
        "MATCH (o)-[:HAS_METHOD]->(m:Method) WHERE m.id >= $lo AND m.id < $hi AND m.name IN $names "
        "AND (o.name IN $owners OR o.id IN $owners) RETURN DISTINCT o.name, o.id, m.name, m.id CONTAINS $marker",
        pair_slices(groups, "owners", "names", {"lo": lo, "hi": hi, "marker": marker}),
    ):
        keys = [k for k in ((str(oname), str(n)), (str(oid), str(n))) if k in groups]
        if not keys:
            continue
        named.add((str(oname), str(n)))
        if spec or any(k in specialized for k in keys):
            specialized.add((str(oname), str(n)))
    specialized &= named
    out: set[str] = set()
    if specialized:
        out |= {str(f) for o, n, f in ro_rows_each(
            writer,
            "MATCH (o)-[:HAS_METHOD]->(m:Method)<-[:CALLS]-(x) WHERE m.id >= $lo AND m.id < $hi "
            "AND m.name IN $names AND o.name IN $owners "
            "MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT o.name, m.name, f.id",
            pair_slices(specialized, "owners", "names", {"lo": lo, "hi": hi}))
            if (str(o), str(n)) in specialized}
    out |= resolution_ref_caller_files(writer, proj_id, {f"{o}::{n}" for o, n in named})
    # A new impl of an existing foreign-type stub co-authors it, and the stub takes the name of the
    # spelling a full pass meets first: re-author it with every file that defines it.
    stub_ids = sorted({o for o, _ in groups if ".externtype." in o})
    if stub_ids:
        out |= {str(f) for (f,) in ro_rows_chunked(
            writer, "MATCH (f:File)-[:DEFINES]->(o) WHERE o.id IN $ids RETURN DISTINCT f.id", {"ids": stub_ids}, "ids")}
    return out


def _alias_table(writer: GraphWriter, proj_id: str, emit_raws) -> dict[str, set[tuple[str, str]]]:
    """Alias name -> {(aliased text, alias_specialization)}: the project's aliases before the edit (the
    graph) and after it (the emit raws). A union, so a binding either side makes is followed."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    table: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for name, aliased, spec in writer.ro_query(
        "MATCH (a:TypeAlias) WHERE a.id >= $lo AND a.id < $hi RETURN a.name, a.aliased, a.alias_specialization",
        {"lo": lo, "hi": hi}).result_set:
        table[str(name)].add((str(aliased or ""), str(spec or "")))
    for raw in emit_raws:
        for scope in _scopes(raw):
            for rt in scope.types:
                if rt.kind == "TypeAlias":
                    table[rt.name].add((rt.aliased, rt.alias_specialization))
    return table


def _unknown_receiver_caller_files(writer: GraphWriter, proj_id: str, emit_raws, touched_fids) -> set[str]:
    """Files defining a caller whose method call on a receiver of unknown type an edit re-decides. Such
    a call is decided by every project method of its name -- their distinct ids, whether each takes
    `self`, its arity and where it is visible (resolution._resolve_call) -- across owners, and it recorded `*::name` in its
    resolution refs (core RESOLUTION_REFS). Pull those callers for each name whose methods a touched
    file adds, removes, re-identifies or reshapes. Per touched file, compare the multiset of
    (owner name, id below the owner, takes_self, arity, reach) over its distinct methods before the edit (the
    graph's nodes) and after it (the emit raws, the id computed as the emitter does: an impl's owner
    is its written type followed through aliases, which add their specialization arguments; a cfg
    alternative sharing an id keeps its FIRST definition, as the node does). Two cfg alternatives
    that come to share an id (`Slot<u16>::m` -> `Slot<u8>::m`) thus count as a change, and a body
    edit does not. Where the written owner differs from the node's (a foreign stub named after another
    spelling) the edit over-pulls, never under-pulls. Also pulls the other definers of an id a
    touched file newly takes (see below)."""
    before: dict[str, Counter] = defaultdict(Counter)
    for fid, oid, oname, mid, name, assoc, visibility, impl_scope, pcount in ro_rows_chunked(  # grouped by f.id: one slice per group
        writer,
        "MATCH (f:File)-[:DEFINES]->(m:Method)<-[:HAS_METHOD]-(o) WHERE f.id IN $fids "
        "OPTIONAL MATCH (m)-[:HAS_PARAMETER]->(p:Parameter) "
        "RETURN f.id, o.id, o.name, m.id, m.name, m.is_associated, m.visibility, m._impl_scope, "
        "count(DISTINCT p.position)",
        {"fids": list(touched_fids)}, "fids"):
        oid, mid = str(oid), str(mid)
        below = mid[len(oid):] if mid.startswith(oid) else mid
        before[str(fid)][(str(name), str(oname), below, not bool(assoc), int(pcount),
                          resolution._reach(str(visibility), str(impl_scope) if impl_scope is not None else None),
                          )] += 1
    impls = [impl for raw in emit_raws for scope in _scopes(raw) for impl in scope.impls if impl.methods]
    # The POST-edit alias and type tables: the graph's minus what the touched files defined (stale),
    # plus what the emit files define now. A union would let a retargeted alias resolve to its old
    # target and hide the change.
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    touched = set(touched_fids)
    aliases: dict[str, set[tuple[str, str]]] = defaultdict(set)
    real: set[str] = set()  # a real type wins a name tie over a same-named alias (resolution._resolve_target)
    if impls:
        for fid, name, aliased, spec in writer.ro_query(
            "MATCH (f:File)-[:DEFINES]->(a:TypeAlias) WHERE a.id >= $lo AND a.id < $hi "
            "RETURN f.id, a.name, a.aliased, a.alias_specialization", {"lo": lo, "hi": hi}).result_set:
            if str(fid) not in touched:
                aliases[str(name)].add((str(aliased or ""), str(spec or "")))
        for raw in emit_raws:
            for scope in _scopes(raw):
                for rt in scope.types:
                    if rt.kind == "TypeAlias":
                        aliases[rt.name].add((rt.aliased, rt.alias_specialization))
    if aliases:
        real = {str(n) for fid, n in ro_rows_chunked(
            writer,
            "MATCH (f:File)-[:DEFINES]->(t) WHERE (t:Struct OR t:Enum OR t:Interface) AND t.id >= $lo "
            "AND t.id < $hi AND t.name IN $names RETURN DISTINCT f.id, t.name",
            {"lo": lo, "hi": hi, "names": sorted(aliases)}, "names") if str(fid) not in touched}
        real |= {rt.name for raw in emit_raws for scope in _scopes(raw) for rt in scope.types
                 if rt.kind != "TypeAlias" and rt.name in aliases}

    def owner_of(written: str) -> tuple[str, tuple[str, ...]]:
        name, specs, seen = written, [], set()
        while name in aliases and name not in real and name not in seen:
            seen.add(name)
            aliased, spec = min(aliases[name])
            segs = resolution._type_path_head(aliased)
            if not segs:
                break
            if spec:
                specs.append(spec)
            name = segs[-1]
        return name, tuple(specs)

    after: dict[str, Counter] = defaultdict(Counter)
    for raw in emit_raws:
        fid = ids.file_id(proj_id, raw.path)
        seen: set[tuple[str, str]] = set()

        def add(owner: str, below: str, m, reach=None) -> None:
            if (owner, below) not in seen:
                seen.add((owner, below))
                after[fid][(m.name, owner, below, not m.is_associated, len(m.parameters), reach)] += 1

        for scope, scope_id, _dotted in resolution.iter_scopes(raw, _crate_id_of(raw, proj_id)):
            for rt in scope.types:
                for m in rt.trait_methods:
                    add(rt.name, ids.method_id("", m.name, [p.type for p in m.parameters]), m)
            for impl in scope.impls:
                owner, specs = owner_of(impl.type_name)
                for m in impl.methods:
                    add(owner, ids.method_id(
                        "", m.name, [p.type for p in m.parameters], trait_name=impl.trait_name,
                        specialization=(impl.self_specialization, impl.trait_specialization, *specs)), m,
                        resolution._reach(m.visibility, resolution._restricted_scope(impl, m, scope_id)))
    changed = {key[:2] for fid in before.keys() | after.keys() for key in before[fid] | after[fid]
               if before[fid][key] != after[fid][key]}
    names = {name for name, _ in changed}
    # A typed call that bound nothing recorded `Owner::name`. _specialized_caller_files pulls those for
    # impl methods; a method declared in a trait (`trait Bag { fn frob(&self) {} }`) is only seen here.
    out = resolution_ref_caller_files(
        writer, proj_id, {f"*::{n}" for n in names} | {f"{owner}::{name}" for name, owner in changed})
    # A method a file newly takes an existing id for (`impl Cs<u16>` respelled `Cs<u8>` beside an
    # untouched `impl Cs<u8>`, cfg alternatives) is one node with several definers, written by the
    # first in path order. The engine's co-definer closure only sees ids a file defined BEFORE the edit,
    # and methods are not in defined_symbol_ids, so pull the other definers of each newly taken id.
    taken = {(owner, below) for fid in after for (_, owner, below, *_) in after[fid]
             if not any(k[1] == owner and k[2] == below for k in before.get(fid, ()))}
    if taken:
        lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
        # Only the owners go to the query; the (owner, id-suffix) pair test below is exact, and a name
        # list on top would be a second repo-sized list to slice.
        out |= {str(f) for f, oid, oname, mid in ro_rows_chunked(
            writer,
            "MATCH (f:File)-[:DEFINES]->(m:Method)<-[:HAS_METHOD]-(o) WHERE m.id >= $lo AND m.id < $hi "
            "AND o.name IN $owners RETURN DISTINCT f.id, o.id, o.name, m.id",
            {"lo": lo, "hi": hi, "owners": sorted({o for o, _ in taken})}, "owners")
            if (str(oname), str(mid)[len(str(oid)):]) in taken}
    return out


def _same_name_rebind_files(writer: GraphWriter, proj_id: str, emit_raws) -> set[str]:
    """Files whose name-bound edges a NEW definition can re-decide while it shares its name with an
    existing one (#860). A reference resolves by name and, among same-named candidates, by the module the
    referrer reads (resolution `_lexical_scopes`) -- else by id order. So a new `helper` / `Cfg` in another
    module can take an untouched referrer from the same-named item it is bound to: one that imports the new
    module, reads it through a glob, or knew no better than id order. No id it pointed at goes away, so
    the reverse-dependency closure misses it. Pull every file bound to a same-named item: the callers of
    a same-named free function; the referrers (DEPENDS_ON -- a field's through its type), implementers,
    sub-traits and IMPLEMENTS authors of a same-named type, the impl files that attach methods to it, and
    its methods' callers. The graph is still the pre-edit one here."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    type_defs = {tid: name for raw in emit_raws for tid, _, name in _rust_type_defs(raw, proj_id)}
    fn_defs = {fid: name for raw in emit_raws for fid, name, _ in _rust_function_defs(raw, proj_id)}
    if not type_defs and not fn_defs:
        return set()
    existing = {str(i) for (i,) in ro_rows_chunked(  # repo-sized on a big change (#975)
        writer, f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids RETURN n.id",
        {"ids": sorted(type_defs.keys() | fn_defs.keys())}, "ids")}
    type_names = sorted({n for i, n in type_defs.items() if i not in existing})
    fn_names = sorted({n for i, n in fn_defs.items() if i not in existing})
    # Every list here is as long as the change, so each read is sliced by name (#975). A new id is by
    # definition absent from this pre-edit graph, so every same-named node found is an existing one.
    out: set[str] = set()
    if fn_names:
        out |= {str(f) for (f,) in ro_rows_chunked(
            writer, "MATCH (fn:Function) WHERE fn.id >= $lo AND fn.id < $hi AND fn.name IN $names "
            "MATCH (x)-[:CALLS]->(fn) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
            {"lo": lo, "hi": hi, "names": fn_names}, "names")}
    if type_names:
        same = ("MATCH (t) WHERE (t:Struct OR t:Enum OR t:Interface OR t:TypeAlias) AND t.id >= $lo "
                "AND t.id < $hi AND t.name IN $names ")
        for tail in (
            "MATCH (x)-[:DEPENDS_ON|EXTENDS]->(t) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
            "MATCH (o)-[:HAS_FIELD]->(:Field)-[:DEPENDS_ON]->(t) MATCH (f:File)-[:DEFINES]->(o) RETURN DISTINCT f.id",
            "MATCH (t)-[:HAS_METHOD]->(m) MATCH (f:File)-[:DEFINES]->(m) RETURN DISTINCT f.id",
            "MATCH (t)-[:HAS_METHOD]->(m)<-[:CALLS]-(x) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
            "MATCH (t)-[r:IMPLEMENTS]-() WHERE r._src_file IS NOT NULL RETURN DISTINCT r._src_file",
        ):
            out |= {str(f) for (f,) in ro_rows_chunked(
                writer, same + tail, {"lo": lo, "hi": hi, "names": type_names}, "names")}
    return out


def _path_module_caller_files(writer: GraphWriter, proj_id: str, emit_raws, touched_fids, *,
                              types_changed: bool) -> set[str]:
    """Files whose references through a `#[path]` module an edit re-decides (#860): `logical::f()` under
    `#[path = "actual.rs"] mod logical;` reads `actual`'s items (resolution `path_module_aliases`). When a
    touched file adds, drops or retargets such a declaration, no id the reference reached need go away:
    pull the callers whose resolution refs name the module, and every referrer of an item in the module
    the declaration loaded before or loads now. The graph is still the pre-edit one here."""
    before, after, old_uses, new_uses = set(), set(), set(), set()
    for pairs, imports in ro_rows_chunked(
            writer, "MATCH (f:File) WHERE f.id IN $fids "
            "RETURN f._path_modules, f._path_imports", {"fids": list(touched_fids)}, "fids"):
        before.update(tuple(str(p).split("\t", 1)) for p in pairs or ())
        old_uses.update(imports or ())
    for raw in emit_raws:
        pairs = resolution.path_module_aliases(raw, proj_id, include_identity=True)
        after.update(pairs)
        new_uses.update(resolution._loader_imports(raw, proj_id, pairs))
    delta = before ^ after
    # A loader's imports can change a shared child's impl owner even if
    # the declaration and every type id stayed put. Body-only edits cannot.
    if not delta and not types_changed and old_uses == new_uses:
        return set()
    changed = {(d, t) for d, t in delta if d != t}
    # An ambiguous impl has no edge to follow. Its parents can agree again
    # after an edit to the imported type or a retargeted module in its path.
    # Include ordinary declarations only where another loader aliases the file.
    prefix = proj_id + "/file/"
    pairs = {tuple(str(p).split("\t", 1)) for (row,) in writer.ro_query(
        "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi AND f._path_modules IS NOT NULL "
        "RETURN f._path_modules", {"lo": prefix, "hi": prefix + chr(0xFFFF)}).result_set for p in row}
    parents = resolution._path_parents(pairs | after)
    loaded = {t for _, t in before | after if t in parents}
    # Re-exports can come from a third module that declares no children.
    loaded.update(t for t, scopes in parents.items() if len(scopes) > 1)
    out = {str(f) for (f,) in ro_rows_chunked(
        writer, "MATCH (f:File)-[:DEFINES]->(m:Module) WHERE m.id IN $loaded RETURN DISTINCT f.id",
        {"loaded": sorted(loaded)}, "loaded")}
    # A loader edit can remove a method without changing the impl file.
    # The normal reverse-dependency pass has already run on the edited files.
    out |= {str(f) for (f,) in ro_rows_chunked(
        writer, "MATCH (src:File)-[:DEFINES]->(m:Method)<-[:CALLS]-(caller)<-[:DEFINES]-(f:File) "
        "WHERE src.id IN $src RETURN DISTINCT f.id", {"src": sorted(out)}, "src")}
    if not changed:
        return out
    # A path call records the module it leads with (`logical::f()`) and the function it names (also for
    # `crate::logical::f()`): the declared modules' names, and the free functions of every loaded module.
    names = {resolution._scope_parts(declared)[2][-1] for declared, _ in changed
             if resolution._scope_parts(declared)[2]}
    targets = sorted({t for _, t in changed})
    for target in targets:
        bounds = {"lo": target + ".", "hi": target + "." + chr(0xFFFF)}
        names |= {str(n) for (n,) in writer.ro_query(
            "MATCH (fn:Function) WHERE fn.id >= $lo AND fn.id < $hi RETURN DISTINCT fn.name", bounds).result_set}
        # Visibility rules nothing out for a module loaded by `#[path]` or one nested in it (`_can_call`): its
        # callers re-decide, and so do the callers of its restricted methods, wherever those methods' type is.
        inside = "MATCH (f:File)-[:DEFINES]->(mod:Module) WHERE mod.id = $target OR (mod.id >= $lo AND mod.id < $hi) "
        out |= {str(f) for (f,) in writer.ro_query(
            inside + "RETURN DISTINCT f.id", {**bounds, "target": target}).result_set}
        names |= {f"*::{n}" for (n,) in writer.ro_query(
            inside + "MATCH (f)-[:DEFINES]->(m:Method) WHERE m._impl_scope IS NOT NULL RETURN DISTINCT m.name",
            {**bounds, "target": target}).result_set}
        # Its referrers: a definition's file through DEFINES; a field's through its owner (fields have no
        # DEFINES edge); an impl's through the file stamped on IMPLEMENTS (a methodless impl defines nothing)
        # or, for an inherent impl, through the files defining its methods (`impl logical::X { fn f }`).
        for tail in (
            "MATCH (x)-[:CALLS|DEPENDS_ON|IMPLEMENTS|EXTENDS]->(t) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
            "MATCH (o)-[:HAS_FIELD]->(:Field)-[:DEPENDS_ON]->(t) MATCH (f:File)-[:DEFINES]->(o) RETURN DISTINCT f.id",
            "MATCH (t)-[:HAS_METHOD]->(m) MATCH (f:File)-[:DEFINES]->(m) RETURN DISTINCT f.id",
            "MATCH (t)-[r:IMPLEMENTS]-() WHERE r._src_file IS NOT NULL RETURN DISTINCT r._src_file",
        ):
            out |= {str(f) for (f,) in writer.ro_query(
                "MATCH (t) WHERE t.id >= $lo AND t.id < $hi " + tail, bounds).result_set}
    names |= {fid_name for raw in emit_raws for fid, fid_name, _ in _rust_function_defs(raw, proj_id)
              if any(fid.startswith(t + ".") for t in targets)}
    return out | resolution_ref_caller_files(writer, proj_id, names)


def _rust_displaced_caller_files(writer: GraphWriter, proj_id: str, emit_raws, removed_file_ids=()) -> set[str]:
    """Files whose bindings an edit can change without an existing edge to a removed symbol:

    - a methodless `impl Marker for R {}` with `type R = Pool`: retargeting `R` moves the IMPLEMENTS
      edge, but no node in the impl's file depends on `R` (there is no method to carry the edge). Pull
      the IMPLEMENTS-authoring files of the type each emitted alias chain bound to BEFORE the edit.
    - a newly ADDED concrete type that takes an alias's name (`struct D` beside `type D = Pool`): a
      real type wins the name tie, so every caller and impl bound through alias `D` re-binds. Pull the
      alias's referencers' files, and its impl files as above.
    - a newly ADDED type of any kind (`type PH = Pool` or `struct PH`) that an untouched caller already
      names through an `extern://rust/PH::..` placeholder (`PH::make()` written before PH existed):
      pull the placeholder's callers so they re-resolve to the real type.
    - a newly ADDED module name (`mod qf`) that an untouched caller already names through an
      `extern://rust/qf::..` placeholder: `qf::write()` now binds a project `write` (or, with no such
      function, is dropped as an intra-project dangling ref), so pull the placeholder's callers too.
    - a free-function path call decided by a module or function name the edit adds or drops in this
      project (`_path_ref_caller_files`): `qf::write()` dropped, or bound to a fallback, re-decides when
      `mod qf` or a `write` comes or goes, with no removed id or placeholder to follow.
    - a method call decided by a specialized sibling (`_specialized_caller_files`): adding
      `impl Slot<String> { fn read }` beside `impl<T> Slot<T> { fn read }` unbinds an untouched
      `slot.read()`; removing it binds the call again.
    - a method call on a receiver of unknown type, decided by every project method of its name
      (`_unknown_receiver_caller_files`): adding, removing or reshaping one re-decides it.
    - a reference bound to a free function or type that a NEW same-named definition in another module
      can take over (`_same_name_rebind_files`, #860).
    - a `#[path]` child whose `super::T` can bind after its parent gains a type or loses a competing
      definition (`_path_module_caller_files`).

    The aliases considered are those the emit files define after the edit AND those they defined before
    it (a renamed or removed alias's methodless impl must lose its edge too)."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    defs = [d for raw in emit_raws for d in _rust_type_defs(raw, proj_id)]
    emit_file_ids = [ids.file_id(proj_id, raw.path) for raw in emit_raws]
    # A specialization or right-hand side can change while its alias id survives.
    # If a shared impl was previously ambiguous, it has no DEPENDS_ON edge yet.
    prior_aliases = {(str(aid), rhs or "", spec or "") for aid, rhs, spec in ro_rows_chunked(
        writer, "MATCH (f:File)-[:DEFINES]->(a:TypeAlias) WHERE f.id IN $fids "
        "RETURN a.id, a.aliased, a.alias_specialization", {"fids": emit_file_ids}, "fids")}
    aliases = {(ids.type_id(sid, rt.kind, rt.name, rt.type_parameters), rt.aliased, rt.alias_specialization)
               for raw in emit_raws for scope, sid, _ in resolution.iter_scopes(raw, _crate_id_of(raw, proj_id))
               for rt in scope.types if rt.kind == "TypeAlias"}
    alias_ids = {tid for tid, _, _ in prior_aliases | aliases}
    out: set[str] = set()
    added_any = []
    if defs:
        existing = {str(tid) for (tid,) in ro_rows_chunked(
            writer, f"MATCH (t:{SHARED_NODE_LABEL}) WHERE t.id IN $ids RETURN t.id",
            {"ids": [tid for tid, _, _ in defs]}, "ids")}
        added_any = sorted({name for tid, _, name in defs if tid not in existing})
        added_names = sorted({name for tid, kind, name in defs if tid not in existing and kind != "TypeAlias"})
        out |= _placeholder_caller_files(writer, added_any)  # `extern://rust/PH::make` -> real type PH
        if added_names:
            displaced = [str(aid) for (aid,) in ro_rows_chunked(
                writer, "MATCH (a:TypeAlias) WHERE a.name IN $names AND a.id >= $lo AND a.id < $hi RETURN a.id",
                {"names": added_names, "lo": lo, "hi": hi}, "names")]
            if displaced:
                alias_ids.update(displaced)
                out |= {str(f) for (f,) in ro_rows_chunked(
                    writer,
                    "MATCH (x)-[:DEPENDS_ON]->(a:TypeAlias) WHERE a.id IN $ids "
                    "MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id", {"ids": displaced}, "ids")}
    module_names = set().union(*(_rust_module_names(raw) for raw in emit_raws)) if emit_raws else set()
    # a file is a module by its path alone (`src/late.rs` is `late`, no `mod late;` needed): new ones count too
    path_modules = {seg for raw in emit_raws for seg in cargo.module_path_for_path(raw.path)}
    added_modules: set[str] = set()
    if module_names or path_modules:  # module names no file declared before the edit: `extern://rust/qf::write` -> mod qf
        candidates = module_names | path_modules
        known = {str(n) for (n,) in ro_rows_chunked(
            writer, "MATCH (m:Module) WHERE m.name IN $names AND m.id >= $lo AND m.id < $hi RETURN DISTINCT m.name",
            {"names": sorted(candidates), "lo": lo, "hi": hi}, "names")}
        added_modules = candidates - known
        out |= _placeholder_caller_files(writer, added_modules)
    touched = [*emit_file_ids, *removed_file_ids]
    # Compare ids, not names: an alias or a cfg alternative can outlive a same-named type.
    type_ids_after = {tid for tid, _, _ in defs}
    removed_types = {str(n) for tid, n in ro_rows_chunked(
        writer,
        "MATCH (f:File)-[:DEFINES]->(t) WHERE f.id IN $fids AND (t:Struct OR t:Enum OR t:Interface OR t:TypeAlias) "
        "AND NOT t.id CONTAINS '.externtype.' RETURN DISTINCT t.id, t.name", {"fids": touched}, "fids")
        if str(tid) not in type_ids_after}
    out |= _path_ref_caller_files(writer, proj_id, emit_raws, touched, module_names, added_modules, removed_types)
    out |= _specialized_caller_files(writer, proj_id, emit_raws, touched)
    out |= _unknown_receiver_caller_files(writer, proj_id, emit_raws, touched)
    out |= _same_name_rebind_files(writer, proj_id, emit_raws)
    out |= _path_module_caller_files(writer, proj_id, emit_raws, touched,
                                     types_changed=bool(added_any or removed_types or prior_aliases != aliases))
    if not alias_ids:
        return out
    # Follow each alias's (old) chain to the concrete types it named; collect their impl files.
    frontier, seen, targets = set(alias_ids), set(alias_ids), set()
    while frontier:  # `seen` stops a cycle
        rows = ro_rows_chunked(
            writer, "MATCH (a:TypeAlias)-[:DEPENDS_ON]->(t) WHERE a.id IN $ids RETURN t.id, t:TypeAlias",
            {"ids": sorted(frontier)}, "ids")
        frontier = set()
        for tid, is_alias in rows:
            tid = str(tid)
            if is_alias and tid not in seen:
                seen.add(tid)
                frontier.add(tid)
            elif not is_alias:
                targets.add(tid)
    if targets:
        out |= {str(f) for (f,) in ro_rows_chunked(
            writer,
            f"MATCH (t:{SHARED_NODE_LABEL})-[r:IMPLEMENTS]->() WHERE t.id IN $ids AND r._src_file IS NOT NULL "
            "RETURN DISTINCT r._src_file", {"ids": sorted(targets)}, "ids")}
    return out


def _rust_defined_symbol_ids(raw, proj_id: str) -> list[tuple[str, str]]:
    """(node_id, label) of the program-global symbols this file defines, via the SAME id functions
    the emitter uses -- drives v2 reverse-dep narrowing (only added/removed ids re-resolve callers).
    Types/functions/consts are computed precisely (scope is the containing module or the project,
    both file-independent). METHODS are omitted: a method's id depends on its receiver type's id,
    whose scope/arity may live in another (non-emit) file (an `impl` split from its `struct`);
    omitting them just makes methods conservatively 'always changed' (their callers are pulled) --
    correct, only un-narrowed. A mismatch would at worst over-collect (safe), never miss a removal.
    TYPE ALIASES are omitted for the same reason: `type P = Pool;` -> `type P = Other;` keeps the
    alias id but retargets every call/impl bound through it, so its referencers must re-resolve."""
    out: list[tuple[str, str]] = []
    for scope, scope_id, _ in resolution.iter_scopes(raw, _crate_id_of(raw, proj_id)):
        for rt in getattr(scope, "types", []):
            if rt.kind == "TypeAlias":
                continue
            out.append((ids.type_id(scope_id, rt.kind, rt.name, rt.type_parameters), rt.kind))
        for fn in getattr(scope, "functions", []):
            fid = ids.function_id(scope_id, fn.name, [p.type for p in fn.parameters])
            out.append((fid, "Function"))
            out.extend((nid, "Function") for nid, _, _ in resolution.macro_function_ids(fid, fn))
        for rc in getattr(scope, "consts", []):
            out.append((ids.const_id(scope_id, rc.name), "Const"))
    return out


def _distinct_rows(rows) -> list:
    """`rows` deduped in first-seen order: DISTINCT over a chunked read only holds within a slice."""
    return list(dict.fromkeys(tuple(_hashable(v) for v in row) for row in rows))


def _hashable(v):
    return tuple(v) if isinstance(v, list) else v


def package_editions(writer, proj_id):
    prefix = ids.package_id(proj_id, "")
    return {str(pid)[len(prefix):].lstrip("/").lower(): edition for pid, edition in writer.ro_query(
        "MATCH (:Project {id: $id})-[:HAS_PACKAGE]->(p:Package) RETURN p.id, p.edition",
        {"id": proj_id}).result_set}


def read_rust_index(writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str], *, editions=None) -> resolution.RustGraphIndex:
    """Reconstruct Rust's resolution tables from the graph for every file EXCEPT `exclude_keys` (the
    emit + removed set), so `resolve_incremental` resolves an emit file's cross-module/crate refs
    without re-parsing the project. Types come back as lightweight stubs (id/kind/name + fields, the
    last so an emit `impl` method on a non-emit receiver can still resolve field-typed calls). Every
    query is an id-index seek (File range) or an id-IN seek over the surviving file set."""
    idx = resolution.RustGraphIndex(editions=package_editions(writer, proj_id) if editions is None else editions)
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    exclude_file_ids = {ids.file_id(proj_id, k) for k in exclude_keys}
    seed_file_ids = [
        str(fid) for (fid,) in writer.ro_query(
            "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi RETURN f.id", {"lo": lo, "hi": hi}
        ).result_set if str(fid) not in exclude_file_ids
    ]
    if not seed_file_ids:
        return idx

    crate_names: dict[str, str] = {}  # crate id -> the name its items' qualified names start with
    for seed_fid in seed_file_ids:
        ct = cargo.crate_target_for_path(seed_fid[len(proj_id) + len("/file/"):])
        crate_names[ids.crate_id(proj_id, ct.package_dir, ct.kind, ct.name)] = resolution._crate_display_name(ct, proj_id)

    # Named types (Struct/Enum/Interface) defined by the surviving files -> _TypeEntry stubs, with a
    # struct's fields attached (so an emit method on a non-emit receiver types field calls).
    fields_by_tid: dict[str, list] = defaultdict(list)
    for tid, fname, ftype in writer.ro_query(
        "MATCH (t)-[:HAS_FIELD]->(fld:Field) WHERE (t:Struct OR t:Enum OR t:Interface) "
        "AND t.id >= $lo AND t.id < $hi RETURN t.id, fld.name, fld.type", {"lo": lo, "hi": hi},
    ).result_set:
        fields_by_tid[str(tid)].append(RawField(name=str(fname), type=str(ftype) if ftype is not None else ""))
    for tid, label, tname, tparams, aliased, alias_specialization, scope_id, uses, dotted in _distinct_rows(ro_rows_chunked(
        writer,
        f"MATCH (file:File)-[:DEFINES]->(t) WHERE file.id IN $fids "
        f"AND (t:Struct OR t:Enum OR t:Interface OR t:TypeAlias) "
        f"OPTIONAL MATCH (scope)-[:HAS_TYPE]->(t) "
        f"RETURN DISTINCT t.id, {semantic_label('t')}, t.name, t.type_parameters, t.aliased, t.alias_specialization, "
        f"scope.id, t._uses, CASE WHEN scope:Module THEN scope.qualified_name END",
        {"fids": seed_file_ids}, "fids",
    )):
        if ".externtype." in str(tid):
            # A foreign-type stub (#861) is never in the full pass's type_index -- seeding it would
            # diverge resolution (incremental != full). Its METHODS still seed below: the unlabeled
            # (owner)-[:HAS_METHOD]->(m) read-back returns them with the stub's id/name, which is
            # all `_foreign_method` keys on.
            continue
        # type_parameters comes back so an emit method on this (generic) receiver flags dynamic dispatch
        # exactly as a full ingest would -- without it, incremental under-counts unresolved_calls (#792).
        idx.types.append(resolution.make_type_stub(
            str(tid), str(label), str(tname), fields_by_tid.get(str(tid), []),
            [str(p) for p in tparams] if tparams else (),
            str(aliased) if aliased is not None else "",  # a TypeAlias's target, so calls through it resolve
            str(alias_specialization) if alias_specialization is not None else "",
            # its owning scope (the HAS_TYPE source), so a lexical lookup binds it as a full ingest would (#860)
            scope_id=str(scope_id) if scope_id is not None else "",
            # the imports a struct's field types / an alias's target read (`_uses`), so they resolve as in a full ingest
            uses=[str(u) for u in uses] if uses else (),
            # its full path, so an emit method on it is named as in a full ingest. Built from its scope, not
            # read from the type: a graph older than the property has none there.
            qualified=resolution._qualified(
                crate_names.get(resolution._scope_parts(str(scope_id))[0], ""), dotted, str(tname))
            if scope_id is not None else "",
        ))

    # Free functions defined by the surviving files -> name -> [(func_id, scope_id)] (scope = the
    # HAS_FUNCTION source: a Module or the Project).
    for fname, fid, sid in _distinct_rows(ro_rows_chunked(
        writer,
        "MATCH (file:File)-[:DEFINES]->(f:Function), (scope)-[:HAS_FUNCTION]->(f) "
        "WHERE file.id IN $fids RETURN DISTINCT f.name, f.id, scope.id", {"fids": seed_file_ids}, "fids",
    )):
        idx.func_by_name.setdefault(str(fname), []).append((str(fid), str(sid)))

    # Methods (incl. trait-declared) defined by the surviving files -> name ->
    # [(owner_id, mid, owner_name, param_count, takes_self, reach)]. param_count = the method's Parameter
    # nodes (which exclude `self`, like a call site's arg_count), counted DISTINCT because a shared
    # method node with several DEFINES files would otherwise multiply the rows pre-aggregation -- it
    # must equal the full pass's len(m.parameters), and takes_self the full pass's
    # `not m.is_associated`, for incremental == full arity/receiver disambiguation (#872).
    # DISTINCT positions, not nodes: cfg-exclusive same-signature definitions can leave two
    # same-position Parameter nodes (different names) on the one shared method (#884 review).
    # A method several files define can group in several slices; its count is per method (not per file),
    # so the slices agree and _distinct_rows keeps one row, as the unchunked aggregate did.
    for mname, owner_id, mid, owner_name, pcount, assoc, visibility, impl_scope in _distinct_rows(ro_rows_chunked(
        writer,
        "MATCH (file:File)-[:DEFINES]->(m:Method), (owner)-[:HAS_METHOD]->(m) "
        "WHERE file.id IN $fids "
        "OPTIONAL MATCH (m)-[:HAS_PARAMETER]->(p:Parameter) "
        "RETURN m.name, owner.id, m.id, owner.name, count(DISTINCT p.position), m.is_associated, "
        "m.visibility, m._impl_scope",
        {"fids": seed_file_ids}, "fids",
    )):
        idx.method_by_name.setdefault(str(mname), []).append(
            (str(owner_id), str(mid), str(owner_name), int(pcount), not bool(assoc),
             resolution._reach(str(visibility), str(impl_scope) if impl_scope is not None else None)))

    # Project MODULE segments declared by surviving files, so the `_external_path` guard recognizes an
    # intra-project module declared outside the emit set (a `mod x` in a non-emit file) and drops `x::f()`
    # instead of materializing a stale extern placeholder the full path never creates (incremental != full).
    for mid, mname in ro_rows_chunked(
        writer, "MATCH (file:File)-[:DEFINES]->(m:Module) WHERE file.id IN $fids RETURN DISTINCT m.id, m.name",
        {"fids": seed_file_ids}, "fids",
    ):
        idx.module_ids.add(str(mid))
        if mname is not None:
            idx.project_module_names.add(str(mname))
    idx.crate_names = resolution._crate_names(fid[len(proj_id) + len("/file/"):] for fid in seed_file_ids)
    # The surviving files' `#[path]` module declarations, so an emit file's `logical::f()` reads the
    # file the declaration loads as in a full ingest (resolution `path_module_aliases`).
    seeded = set(seed_file_ids)
    for fid, pairs, imports in writer.ro_query(
        "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi "
        "AND (f._path_modules IS NOT NULL OR f._path_imports IS NOT NULL) "
        "RETURN f.id, f._path_modules, f._path_imports", {"lo": lo, "hi": hi},
    ).result_set:
        if str(fid) in seeded:
            idx.path_modules.extend(tuple(str(p).split("\t", 1)) for p in pairs or ())
            idx.path_imports.extend(imports or ())
    return idx


RUST_SPEC = ScopedSpec(
    language="rust",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    file_suffixes=tuple(_FILE_SUFFIXES),
    excluded_dir_names=frozenset(_EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    lateral_rels=_LATERAL_RELS,
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=_TARGETABLE,
    import_rel=None,  # Rust `use` paths are deep-pass fodder; cross-module/crate misses are extern:// placeholders
    import_target_labels=(),
    project_id=ids.project_id,
    scope_id_for_path=ids.file_id,
    scope_key_for_path=_scope_key,
    parse=parse_source,
    is_broken=lambda rf: False,  # tree-sitter best-effort; identical in both engines (matches C/Go/Bash)
    referenced_names=_rust_referenced_names,
    read_index=read_rust_index,
    resolve_incremental=resolution.resolve_incremental,
    project_node=_rust_project_node,
    satisfied_linkage_keys=None,  # see module docstring: Rust drops unresolved bare calls (no placeholder)
    provenance_rels=_PROVENANCE_RELS,
    definition_rels=("DEFINES",),  # no forward declarations -> no declaration/definition split
    linkable_labels=("Function", "Method"),
    defined_symbol_ids=_rust_defined_symbol_ids,
    # Aggregation tiers conflate many files into one shared node: a Module (every file's inline
    # `mod tests {}`), and (issue #5) a Crate / Package (every file in a crate / package authors the
    # same node). Excluding them from the co-DEFINER winner closure keeps a one-file edit from
    # dragging the whole cluster in. Safe: all three carry only id-derived props (name/kind follow
    # from the id -- manifest facts are layered on by git_sync's reconcile, not by the delta engine).
    # GC still works via touched_defined + the co-contributor (removal) closure + the refcount sweep.
    aggregation_labels=("Module", "Crate", "Package"),
    # A type's methods live in `impl` blocks that may sit in a different file (or crate) than the
    # struct/enum/trait -- including `impl Trait for Type` (the IMPLEMENTS edge) and `impl From<X> for
    # OtherCrate::Type` (an orphan impl keyed under the foreign type). So when a type is touched, pull
    # its method-definer files via HAS_METHOD, re-authoring the type's full method set + IMPLEMENTS
    # edges together (else resyncing a file that merely references the type deletes those cross-file
    # methods/edges -- the real-repo data loss this closes). HAS_FIELD/HAS_ENUM_MEMBER/HAS_CONST are
    # single-file (declared with the type) so they're not needed here.
    type_member_rels=("HAS_METHOD",),
    # A METHODLESS `impl Trait for Type {}` carries an IMPLEMENTS edge but no method node, and the impl
    # can sit in the trait's file or any crate file (the orphan rule) -- so no co-member breadcrumb reaches
    # its authoring file. IMPLEMENTS edges are stamped with their `_src_file` (resolution.py), and the
    # authored read-back excludes any whose `_src_file` is outside the emit set, keeping a transitively-
    # pulled type's cross-file impl edge in place instead of deleting it (see ScopedSpec.type_impl_rels).
    # EXTENDS is authored at the subtrait's own declaration (always re-authored with the source), so it
    # isn't listed here.
    type_impl_rels=("IMPLEMENTS",),
    # Alias retargets and alias-name displacement move edges without removing a symbol id (see
    # _rust_displaced_caller_files); pull those files so they re-resolve exactly as a full recompute.
    displaced_caller_files=_rust_displaced_caller_files,
)


def incremental_rust_sync(writer, source, target_sha, changes, *, project_name, repo_uri, ref=None):
    """Thin wrapper over the shared authored-shared engine (git_sync routes through the same one)."""
    return incremental_sync_authored(writer, RUST_SPEC, source, target_sha, changes,
                                     project_name=project_name, repo_uri=repo_uri, ref=ref)
