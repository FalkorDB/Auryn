"""Go binding for the AUTHORED-SHARED incremental resync engine (core/incremental_scoped.py,
ADR 0005) -- the second language on it after C, validating that the engine + its three fixes
(definition-vs-declaration ownership, order-independent multi-definer winner, v2 blast-radius
narrowing) carry over with only per-language glue and NO core changes.

Go is authored-shared like C but package-scoped rather than program-global: a Function/Method/
type/Const is keyed `go://<proj>/package/<pkg>...`, NOT under a file, and the flat `Package` node
is an aggregation point many files feed. So the per-file ownership handle is the
`File-[:DEFINES]->entity` edge (added in resolution.py, uniform with C). Go has no headers, so there
is no declaration/definition split -- definition_rels == provenance_rels == ("DEFINES",). It shares
C's multi-program collision (several `package main`/`func main` across cmd dirs), handled by the
same file-path sort + co-definer closure.

Supplies the two language-specific pieces -- reconstructing Go's resolution tables from the graph
(`read_go_index`) and emitting a subset against them (`resolution.resolve_incremental`) -- plus the
declarative spec. Correctness (incremental == full) is enforced by tests/sync/test_delta_differential.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict

from auryn.core.graph_client import GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import (
    ChangeSet,
    ScopedSpec,
    incremental_sync_authored,
    resolution_ref_caller_files,
)
from auryn.core.local_source import read_blob_or_skip
from auryn.ingestors.go import ids, resolution
from auryn.ingestors.go.file_parser import parse_source
from auryn.ingestors.go.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.go.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.go.raw_model import RawField
from auryn.ingestors.go.schema import NODE_SCHEMAS

logger = logging.getLogger(__name__)

__all__ = ["ChangeSet", "GO_SPEC", "read_go_index", "incremental_go_sync"]

# Edge classification (see core/incremental_scoped.read_authored_fingerprints):
#  - provenance (File→entity ownership handle): DEFINES.
#  - lateral (source-owned): CALLS + DEPENDS_ON + EMBEDS + DEFINED_IN (all sourced at a func/method/
#    type/field). DEFINED_IN (type->its File) is source-owned by the type: when the type MOVES to another
#    file its old DEFINED_IN must be diffed away, so it has to be read back with the type -- else the stale
#    edge survives (incremental != full; seen moving a type to a new errors.go in spf13/viper).
#  - containment (target-owned): the structural spine, incl. HAS_PACKAGE/HAS_FILE.
#  - symbol-ref (reverse-dep closure): a change to a type/func/method affects its callers/dependents/
#    embedders -> CALLS + DEPENDS_ON + EMBEDS (NOT DEFINED_IN: moving a type's file doesn't change the
#    type node, so its dependents need no re-resolve).
_PROVENANCE_RELS = ("DEFINES",)
# CALLS_API (ADR 0006) is source-owned like a call: a file that drops an http.Get must diff its edge away.
_LATERAL_RELS = ("CALLS", "DEPENDS_ON", "EMBEDS", "DEFINED_IN", "CALLS_API")
_CONTAINMENT_RELS = ("HAS_MODULE", "HAS_PACKAGE", "HAS_FILE", "HAS_TYPE", "HAS_FUNCTION",
                     "HAS_METHOD", "HAS_FIELD", "HAS_PARAMETER", "HAS_CONST")
_SYMBOL_REF_RELS = ("CALLS", "DEPENDS_ON", "EMBEDS")
_TARGETABLE = ("Function", "Method", "Struct", "Interface", "TypeAlias", "Const")


def _scope_key(path: str) -> str:
    """A file's stable scope key = normalized path -- exactly what `File.path`/`file_id` use."""
    return path.replace("\\", "/").lstrip("./")


def _go_project_node(project_name, repo_uri, proj_id, target_sha, ref) -> GraphNode:
    return GraphNode("Project", {"id": proj_id},
                     {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref})


def _go_referenced_names(rf) -> set[str]:
    """Bare/qualified names an emit file references cross-file (call names + type refs). Only used to
    bound the seed; read_go_index seeds the whole non-emit index, so over-collecting is harmless."""
    names: set[str] = set()
    for fn in rf.functions:
        names.update(c.name for c in fn.calls)
        names.update(fn.type_refs)
    for t in rf.types:
        names.update(t.embeds)
        for fld in t.fields:
            names.update(fld.type_refs)
    return {n for n in names if n}


def _go_defined_symbol_ids(raw, proj_id: str) -> list[tuple[str, str]]:
    """(node_id, label) of the program-global symbols this file defines, via the SAME id functions
    the emitter uses -- drives v2 reverse-dep narrowing (only added/removed ids re-resolve callers).
    Functions/types/consts are computed precisely (owner-independent). METHODS are omitted: a
    method's id depends on its receiver type's id, which may live in another (non-emit) file; omitting
    them just makes methods conservatively 'always changed' (their callers are pulled) -- correct,
    only un-narrowed. A guessed id here would hide a real removal. (Their co-definer seek uses the
    over-approximating `_go_method_candidate_ids` instead.)

    The package id is keyed by the file's DIRECTORY (pure path, no go.mod needed) -- plus the
    external-test-package discriminator (`_pkg_key`) -- the same key the emitter uses, so these ids
    match the emitted ones without the module map this callback lacks."""
    pid = ids.package_id(proj_id, resolution._pkg_key(resolution._dir_of(raw.path), raw.package))
    out: list[tuple[str, str]] = []
    for fn in raw.functions:
        if fn.receiver is None:
            out.append((ids.function_id(pid, fn.name, [p.type for p in fn.parameters]), "Function"))
    for t in raw.types:
        out.append((ids.type_id(pid, t.kind, t.name, t.type_parameters), t.kind))
    for c in raw.consts:
        out.append((ids.const_id(pid, c.name), "Const"))
    return out


# Generic arities tried for a method's owner type beyond the receiver's own: a build-tagged twin may
# declare the type with a different arity, and grouped `[K, V any]` records fewer names than the receiver.
_CANDIDATE_MAX_ARITY = 4


def _go_method_candidate_ids(raw, proj_id: str) -> list[str]:
    """Every id each method in this file COULD have: its owner type's kind and declared arity live in the
    type's declaration (often another file), so list one per kind and per arity. A package has one type
    per name, so the extra candidates name no node and are inert. Lets a NEW file defining an existing
    method id (a build-tagged twin `func (c *Conn) Fd()`) pull that method's other definers into the
    emit set, as the shared node needs (its CALLS lose their lines, #950). Co-definer seek only."""
    pid = ids.package_id(proj_id, resolution._pkg_key(resolution._dir_of(raw.path), raw.package))
    out: list[str] = []
    for fn in raw.functions:
        if fn.receiver is None:
            continue
        ptypes = [p.type for p in fn.parameters]
        out.extend(ids.method_id(tid, fn.name, ptypes) for tid in _go_receiver_type_ids(pid, fn.receiver))
    return out


def _go_receiver_type_ids(pid: str, receiver) -> list[str]:
    """Every id a method's owner type could have, by kind and arity (see _go_method_candidate_ids)."""
    return [ids.type_id(pid, kind, receiver.type_name, [""] * arity)  # only the arity reaches the id
            for arity in range(max(receiver.type_arity, _CANDIDATE_MAX_ARITY) + 1) for kind in ids.TYPE_KINDS]


def _go_displaced_caller_files(writer: GraphWriter, proj_id: str, raws, removed_file_ids: list[str]) -> set[str]:
    """Untouched files whose references the emit set's NEW definitions (or packages) decide anew:

    * a reference nothing defined until now left no edge: its writer recorded the name it looked for
      (resolution._func_unresolved_refs, core RESOLUTION_REFS);
    * a call takes the first of a package's same-named definitions in id order (build-tagged twins with
      different signatures: `open(fd int)`, `open(fd uintptr)`), so a new one ahead of the one in use
      takes over its callers, and the calls that definition makes to its own name;
    * a package that comes or goes turns every unresolved reference to it from external to dropped, or
      back. (What it defined and was used is the standard closure's: those callers have an edge.)

    An edit that defines nothing new costs the two id seeks below."""
    file_ids = {ids.file_id(proj_id, _scope_key(rf.path)) for rf in raws}
    known = {str(n) for (n,) in ro_rows_chunked(
        writer, "MATCH (f:File)-[:DEFINES]->(n) WHERE f.id IN $fids RETURN DISTINCT n.id",
        {"fids": sorted(file_ids)}, "fids")}

    # (owner prefix, name) of each new callable -> its own id(s); see _go_method_candidate_ids on a method's
    new_funcs: dict[tuple[str, str], str] = {}
    new_methods: dict[tuple[str, str], str] = {}  # (type id, name) -> method id, one per type id it could have
    new_names: dict[str, set[str]] = defaultdict(set)  # package id -> `Name` / `Type.method`
    packages: set[str] = set()
    for rf in raws:
        if not rf.package:
            continue
        pid = ids.package_id(proj_id, resolution._pkg_key(resolution._dir_of(rf.path), rf.package))
        packages.add(pid)
        for fn in rf.functions:
            ptypes = [p.type for p in fn.parameters]
            if fn.receiver is None:
                fid = ids.function_id(pid, fn.name, ptypes)
                if fid not in known:
                    new_names[pid].add(fn.name)
                    new_funcs[(pid, fn.name)] = min(fid, new_funcs.get((pid, fn.name), fid))
                continue
            candidates = {tid: ids.method_id(tid, fn.name, ptypes) for tid in _go_receiver_type_ids(pid, fn.receiver)}
            if known.isdisjoint(candidates.values()):
                new_names[pid].add(f"{fn.receiver.type_name}.{fn.name}")
                for tid, mid in candidates.items():
                    new_methods[(tid, fn.name)] = min(mid, new_methods.get((tid, fn.name), mid))
        for t in rf.types:
            tid = ids.type_id(pid, t.kind, t.name, t.type_parameters)
            if tid not in known:
                new_names[pid].add(t.name)
            for m in t.methods:
                if ids.method_id(tid, m.name, [p.type for p in m.parameters]) not in known:
                    new_names[pid].add(f"{t.name}.{m.name}")

    # Packages that come or go.
    import_paths = {str(p): str(ip) for p, ip in ro_rows_chunked(
        writer, "MATCH (p:Package) WHERE p.id IN $ids RETURN p.id, p.import_path", {"ids": sorted(packages)}, "ids")}
    gone = {pid: ip for pid, ip in _packages_only_in(writer, removed_file_ids).items() if pid not in packages}
    changed_packages = set(gone.values())
    new_packages = {pid for pid in packages if pid not in import_paths}
    if new_packages:
        module_map = _module_map(writer, proj_id)
        for rf in raws:
            pdir = resolution._dir_of(rf.path)
            pid = ids.package_id(proj_id, resolution._pkg_key(pdir, rf.package or ""))
            if rf.package and pid in new_packages:
                import_paths[pid] = resolution.package_import_path(pdir, rf.package, module_map)
        changed_packages |= {import_paths[pid] for pid in new_packages}
    if not new_names and not changed_packages:
        return set()

    keys = {resolution.ref_key(import_paths[pid], name) for pid, names in new_names.items() for name in names}
    out = resolution_ref_caller_files(writer, proj_id, keys, {resolution.ref_key(ip, "") for ip in changed_packages},
                                      labels=("Function", "Method", "Struct", "Interface", "TypeAlias"))
    return out | _go_displaced_by_twin_files(writer, proj_id, new_funcs, new_methods)


def _packages_only_in(writer: GraphWriter, file_ids) -> dict[str, str]:
    """{package id: import path} of the packages no file outside `file_ids` defines."""
    if not file_ids:
        return {}
    definers: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pid, ip, fid in ro_rows_chunked(
            writer, "MATCH (r:File)-[:DEFINES]->(p:Package) WHERE r.id IN $fids WITH DISTINCT p "
            "MATCH (f:File)-[:DEFINES]->(p) RETURN p.id, p.import_path, f.id", {"fids": sorted(file_ids)}, "fids"):
        definers[(str(pid), str(ip))].add(str(fid))
    return {pid: ip for (pid, ip), fids in definers.items() if fids <= set(file_ids)}


def _go_displaced_by_twin_files(writer: GraphWriter, proj_id: str, new_funcs, new_methods) -> set[str]:
    """Files that define, or call, a function or method a new same-named one of its package or type now
    comes before (see _go_displaced_caller_files)."""
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    first: dict[tuple[str, str, str], str] = {}  # (label, owner id, name) -> the definition in use
    for label, rel, new in (("Function", "HAS_FUNCTION", new_funcs), ("Method", "HAS_METHOD", new_methods)):
        if not new:
            continue
        for owner, name, nid in ro_rows_chunked(
                writer, f"MATCH (n:{label}) WHERE n.name IN $names AND n.id >= $lo AND n.id < $hi "
                f"MATCH (o)-[:{rel}]->(n) RETURN o.id, n.name, n.id",
                {"names": sorted({name for _, name in new}), "lo": lo, "hi": hi}, "names"):
            key = (str(owner), str(name))
            if key in new:
                first[(label, *key)] = min(str(nid), first.get((label, *key), str(nid)))
    out: set[str] = set()
    for label, new in (("Function", new_funcs), ("Method", new_methods)):
        displaced = sorted(nid for (lb, owner, name), nid in first.items() if lb == label and new[(owner, name)] < nid)
        if displaced:
            out |= {str(f) for (f,) in ro_rows_chunked(
                writer, f"MATCH (n:{label}) WHERE n.id IN $ids MATCH (f:File)-[:DEFINES]->(n) RETURN DISTINCT f.id",
                {"ids": displaced}, "ids")}
            out |= {str(f) for (f,) in ro_rows_chunked(
                writer, f"MATCH (x)-[:CALLS]->(n:{label}) WHERE n.id IN $ids "
                "MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id", {"ids": displaced}, "ids")}
    return {f for f in out if f.startswith(lo)}  # a caller in another project isn't this sync's


def _module_map(writer: GraphWriter, proj_id: str) -> dict[str, str]:
    """The go.mod module map (module_dir -> module_path) the graph's Module nodes hold."""
    return {
        str(mdir): str(mpath) for mdir, mpath in writer.ro_query(
            "MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi RETURN m.dir, m.name",
            {"lo": proj_id + "/", "hi": proj_id + "/" + chr(0xFFFF)}
        ).result_set
    }


def read_go_index(writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str]) -> resolution.GoGraphIndex:
    """Reconstruct Go's resolution tables from the graph for every file EXCEPT `exclude_keys` (the
    emit + removed set), so `resolve_incremental` resolves an emit file's cross-package refs without
    re-parsing the project. Types come back as lightweight stubs (id/kind/name/package + fields, the
    last so an emit method on a non-emit receiver can still resolve field-typed calls). Every query
    is an id-index seek."""
    idx = resolution.GoGraphIndex()
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    exclude_file_ids = {ids.file_id(proj_id, k) for k in exclude_keys}
    seed_file_ids = [
        str(fid) for (fid,) in writer.ro_query(
            "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi RETURN f.id", {"lo": lo, "hi": hi}
        ).result_set if str(fid) not in exclude_file_ids
    ]

    # The go.mod module map (module_dir -> module_path), so an emit file's import path is computed
    # exactly as a full ingest would. Current because git_sync forces a full recompute on any go.mod
    # structural change (so the graph's Module nodes never lag the manifests during an incremental).
    idx.module_map = _module_map(writer, proj_id)
    # Every project package's import path (a package spans files, so this is the full match-key set),
    # but for one only the excluded files define: the emit set brings it back if a file of it is left.
    # Its clause name too: what a non-aliased import of it binds (resolution._import_paths).
    excluded_packages = _packages_only_in(writer, exclude_file_ids)
    for pid, ip, pname in writer.ro_query(
        "MATCH (p:Package) WHERE p.id >= $lo AND p.id < $hi RETURN p.id, p.import_path, p.name", {"lo": lo, "hi": hi}
    ).result_set:
        if ip is None or pid in excluded_packages:
            continue
        idx.project_import_paths.add(str(ip))
        if pname:
            idx.clause_by_import_path[str(ip)] = str(pname)
    if not seed_file_ids:
        return idx

    # Named types defined by the surviving files -> lightweight (import_path, name) -> _Type stub.
    fields_by_tid: dict[str, list] = defaultdict(list)
    for tid, fname, ftype in writer.ro_query(
        "MATCH (t)-[:HAS_FIELD]->(fld:Field) WHERE (t:Struct OR t:Interface OR t:TypeAlias) "
        "AND t.id >= $lo AND t.id < $hi RETURN t.id, fld.name, fld.type", {"lo": lo, "hi": hi},
    ).result_set:
        fields_by_tid[str(tid)].append(RawField(name=str(fname), type=str(ftype) if ftype is not None else ""))
    for tid, label, tname, pname, ip in ro_rows_chunked(  # cross-chunk duplicates: setdefault keeps one
        writer,
        f"MATCH (file:File)-[:DEFINES]->(t), (pk:Package)-[:HAS_TYPE]->(t) "
        f"WHERE file.id IN $fids AND (t:Struct OR t:Interface OR t:TypeAlias) "
        f"RETURN DISTINCT t.id, {semantic_label('t')}, t.name, pk.name, pk.import_path", {"fids": seed_file_ids},
        "fids",
    ):
        stub = resolution.make_type_stub(str(tid), str(label), str(tname), "", str(pname), str(ip),
                                         fields_by_tid.get(str(tid), []))
        idx.type_by_import_path.setdefault((str(ip), str(tname)), stub)

    # Free functions defined by the surviving files -> name -> [(func_id, import_path)].
    for fname, fid, ip in dict.fromkeys(tuple(r) for r in ro_rows_chunked(  # DISTINCT is per chunk
        writer,
        "MATCH (file:File)-[:DEFINES]->(f:Function), (pk:Package)-[:HAS_FUNCTION]->(f) "
        "WHERE file.id IN $fids RETURN DISTINCT f.name, f.id, pk.import_path", {"fids": seed_file_ids},
        "fids",
    )):
        idx.func_by_name.setdefault(str(fname), []).append((str(fid), str(ip)))

    # Methods (incl. interface specs) defined by the surviving files -> name -> [(owner_id, method_id)].
    for mname, owner_id, mid in dict.fromkeys(tuple(r) for r in ro_rows_chunked(  # DISTINCT is per chunk
        writer,
        "MATCH (file:File)-[:DEFINES]->(m:Method), (owner)-[:HAS_METHOD]->(m) "
        "WHERE file.id IN $fids RETURN DISTINCT m.name, owner.id, m.id", {"fids": seed_file_ids},
        "fids",
    )):
        idx.method_by_name.setdefault(str(mname), []).append((str(owner_id), str(mid)))
    return idx


# Types no router can be: Go's basic types, error, context.Context, function types, and slices, arrays,
# maps and channels of those. A forwarded parameter of ANY other type may carry a route prefix into
# another file -- a router, an alias of one, a struct embedding one, an interface a router satisfies --
# and is not looked into: a wrong "maybe" costs a full recompute, a wrong "no" a stale prefix.
_BASIC_TYPES = frozenset(
    "bool string byte rune error uintptr int int8 int16 int32 int64 uint uint8 uint16 uint32 uint64 "
    "float32 float64 complex64 complex128".split())
_STDLIB_NON_ROUTERS = {("context", "Context")}  # (import path, type name)
_ARRAY = re.compile(r"\[\d*\]")


def _clearly_not_router(text: str, imports) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if t.startswith(("func(", "func (")):
        return True
    for prefix in ("...", "chan<- ", "<-chan ", "chan "):
        if t.startswith(prefix):
            return _clearly_not_router(t[len(prefix):], imports)
    m = _ARRAY.match(t)
    if m:
        return _clearly_not_router(t[m.end():], imports)
    if t.startswith("map["):
        depth = 0
        for i, ch in enumerate(t[3:], start=3):
            depth += {"[": 1, "]": -1}.get(ch, 0)
            if depth == 0:
                return _clearly_not_router(t[4:i], imports) and _clearly_not_router(t[i + 1:], imports)
        return False
    if t in _BASIC_TYPES:
        return True
    pkg, _, name = t.partition(".")
    return bool(name) and any(
        (i.path, name) in _STDLIB_NON_ROUTERS and (i.alias or i.path.rsplit("/", 1)[-1]) == pkg for i in imports)


def _routing_change_forces_full(changes: ChangeSet, source, target_sha: str) -> bool:
    """A changed Go file that participates in INTER-PROCEDURAL HTTP routing -> abandon the incremental
    resync for a full recompute, so cross-file subrouter prefixes stay full==incremental. A route's
    `/api/v2` mount can be established in one function and FORWARDED as an argument into a handler-
    registering helper in a DIFFERENT file (resolution._apply_route_prefixes); the scoped emit set of an
    incremental resync wouldn't see the forwarding side, so a route registered on the forwarded router
    parameter would be emitted bare. Only INTER-procedural routing files trip this -- a self-contained
    intra-function mount (subrouter var defined AND used in one body) resolves correctly from the emit set
    alone, so ordinary route files don't force a fallback. Routing files change rarely; the cost is a full
    recompute on those edits only."""
    present = [p for p in changes.present_paths() if p.endswith(tuple(_FILE_SUFFIXES))]
    if not present:
        return False
    present_set = set(present)
    blob_of = {path: blob for suf in _FILE_SUFFIXES
               for path, blob in source.list_files(target_sha, suf, set(_EXCLUDED_DIR_NAMES)) if path in present_set}
    for path, blob in blob_of.items():
        raw = read_blob_or_skip(source, blob, path, log=logger, note="recomputing fully")
        if raw is None:
            return True  # can't analyze the change -> be safe and recompute fully
        try:
            rf = parse_source(raw, path)
        except Exception:
            return True
        for fn in rf.functions:
            params = {prm.name for prm in fn.parameters if prm.name}
            param_type = {prm.name: prm.type for prm in fn.parameters if prm.name}
            local_subs = {v for (v, _b, _l) in fn.subrouters}
            # `router_forwards` lists every call passing along a local subrouter var (also one later
            # reassigned) or a parameter: either may carry a prefix across files, unless the parameter's
            # type is clearly no router (`ctx context.Context`, an `int`, a callback)
            for (_c, _r, _i, arg) in fn.router_forwards:
                if arg not in params or not _clearly_not_router(param_type.get(arg, ""), rf.imports):
                    return True  # forwards a (sub)router into another function -> prefix flows across files
            if any(rt.router_receiver and rt.router_receiver not in local_subs and rt.router_receiver in params
                   for rt in fn.routes):
                return True  # registers routes on a router PARAMETER -> its prefix comes from a caller
    return False


GO_SPEC = ScopedSpec(
    language="go",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    file_suffixes=tuple(_FILE_SUFFIXES),
    excluded_dir_names=frozenset(_EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    lateral_rels=_LATERAL_RELS,
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=_TARGETABLE,
    import_rel=None,  # Go has no IMPORTS edge; cross-package unresolved calls are extern:// placeholders
    import_target_labels=(),
    project_id=ids.project_id,
    scope_id_for_path=ids.file_id,
    scope_key_for_path=_scope_key,
    parse=parse_source,
    is_broken=lambda rf: False,  # tree-sitter best-effort; identical in both engines (matches C/Bash)
    referenced_names=_go_referenced_names,
    read_index=read_go_index,
    resolve_incremental=resolution.resolve_incremental,
    project_node=_go_project_node,
    # Left None (unlike before): a cross-repo linkage key is now the IMPORT-PATH-qualified
    # `extern://go/<import-path>.<Name>`, which needs the go.mod module path a raw .go file alone
    # can't supply -- so the in-repo placeholder-satisfaction closure (which only has the raws) can't
    # reconstruct it. Correctness is unaffected: cross-repo re-binding still works via the standard
    # reconcile/demote path (ADR 0004, reconcile_linkages), and every corpus transition edits a caller
    # alongside its callee, so the differential oracle stays exact. (Mirrors the Rust ingestor.)
    satisfied_linkage_keys=None,
    provenance_rels=_PROVENANCE_RELS,
    definition_rels=("DEFINES",),  # no headers -> no declaration/definition split
    linkable_labels=("Function", "Method"),
    defined_symbol_ids=_go_defined_symbol_ids,
    co_definer_candidate_ids=_go_method_candidate_ids,
    displaced_caller_files=_go_displaced_caller_files,
    # Module (go.mod) and Package (dir) are aggregation tiers co-authored by every member file; their
    # props are id-derived, so they're excluded from the co-DEFINER winner closure (editing one file
    # must not pull its siblings). Both stay provenance-owned (File-DEFINES-*) for refcount GC + in the
    # co-contributor removal closure.
    aggregation_labels=("Package", "Module"),
    # A Go method `func (T) M()` can live in any file of T's package, not T's declaring file. When T is
    # touched, pull its method-definer files so T's whole method set is re-authored together; else
    # resyncing a file that merely references T deletes T's methods defined in sibling files (the
    # authored-engine cross-file-member data loss -- same class as Rust `impl` blocks).
    type_member_rels=("HAS_METHOD",),
    # Cross-file HTTP route prefixes can't be resolved from a scoped emit set (a mount is forwarded into
    # a handler-registering helper in another file) -> fall back to a full recompute for such edits, so
    # incremental == full always holds (mirrors the go.mod structural-change guard in sync_at).
    force_full_on_changes=_routing_change_forces_full,
)


def incremental_go_sync(writer, source, target_sha, changes, *, project_name, repo_uri, ref=None):
    """Thin wrapper over the shared authored-shared engine (git_sync routes through the same one)."""
    return incremental_sync_authored(writer, GO_SPEC, source, target_sha, changes,
                                     project_name=project_name, repo_uri=repo_uri, ref=ref)
