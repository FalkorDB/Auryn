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

import re
from collections import defaultdict

from auryn.core.graph_client import GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import (
    ChangeSet,
    ScopedSpec,
    incremental_sync_authored,
)
from auryn.ingestors.go import ids, resolution
from auryn.ingestors.go.file_parser import _BUILTIN_TYPES, parse_source
from auryn.ingestors.go.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.go.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.go.raw_model import RawField
from auryn.ingestors.go.schema import NODE_SCHEMAS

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
_LATERAL_RELS = ("CALLS", "DEPENDS_ON", "EMBEDS", "DEFINED_IN")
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
        for arity in range(max(fn.receiver.type_arity, _CANDIDATE_MAX_ARITY) + 1):
            tparams = [""] * arity  # only the arity reaches the id
            for kind in ids.TYPE_KINDS:
                out.append(ids.method_id(ids.type_id(pid, kind, fn.receiver.type_name, tparams), fn.name, ptypes))
    return out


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
    idx.module_map = {
        str(mdir): str(mpath) for mdir, mpath in writer.ro_query(
            "MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi RETURN m.dir, m.name", {"lo": lo, "hi": hi}
        ).result_set
    }
    # Every project package's import path (a package spans files, so this is the full match-key set).
    idx.project_import_paths = {
        str(ip) for (ip,) in writer.ro_query(
            "MATCH (p:Package) WHERE p.id >= $lo AND p.id < $hi RETURN p.import_path", {"lo": lo, "hi": hi}
        ).result_set if ip is not None
    }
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


# A parameter type that names a router (`*mux.Router`, `chi.Router`, `*gin.RouterGroup`, `*gin.Engine`,
# `*echo.Echo`, `*echo.Group`, `*fiber.App`, `*http.ServeMux`, ...). A false hit (`*errgroup.Group`) only
# costs a full recompute; a miss would leave a forwarded prefix stale.
_ROUTER_TYPE = re.compile(r"(?:Router|RouterGroup|Mux|ServeMux|Group|Engine|Echo|App|Routes?)\b")
# An interface with a method like these can be a router: a route registered on it is found by name.
_ROUTE_METHOD = re.compile(r"^(Handle|HandleFunc|Get|Post|Put|Delete|Patch|Head|Options|Any|Group|Route|Mount"
                           r"|PathPrefix|Subrouter|Methods)$")
_TYPE_NAME = re.compile(r"(?:([A-Za-z_]\w*)\.)?([A-Za-z_]\w*)")


class _RouterTypes:
    """Whether a parameter type may be a router, through the types the repository declares at the
    target commit: an alias or defined type (`type Api = *mux.Router`), a struct embedding a router,
    an interface with router methods. Unsure -- a project type it can't find, a chain too deep -- is
    a router: the cost of a wrong yes is a full recompute, of a wrong no a stale route prefix. A
    type from outside the repository is judged by its name. Each package folder is parsed once, and only
    for a forwarded parameter whose type names no router."""

    def __init__(self, source, target_sha: str, blobs: list[tuple[str, str]]):
        self.source, self.sha = source, target_sha
        self.by_dir: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for path, blob in blobs:
            self.by_dir[path.rsplit("/", 1)[0] if "/" in path else ""].append((path, blob))
        self.modules: dict[str, str] | None = None  # go.mod folder -> module path
        self.types: dict[str, dict] = {}  # folder -> {type name: (RawType, imports)}

    def _module_paths(self) -> dict[str, str]:
        if self.modules is None:
            self.modules = {}
            for path, blob in self.source.list_files(self.sha, "go.mod", set(_EXCLUDED_DIR_NAMES)):
                if path == "go.mod" or path.endswith("/go.mod"):
                    m = re.search(rb"^module\s+(\S+)", self.source.read_blob(blob), re.M)
                    if m:
                        self.modules[path[:-len("go.mod")].rstrip("/")] = m.group(1).decode()
        return self.modules

    def _dir_of_import(self, import_path: str) -> str | None:
        """The repository folder of a package of this repository's modules, else None."""
        for root, module in self._module_paths().items():
            if import_path == module or import_path.startswith(module + "/"):
                rel = import_path[len(module):].lstrip("/")
                return "/".join(p for p in (root, rel) if p)
        return None

    def _declared(self, folder: str) -> dict:
        if folder not in self.types:
            found: dict = {}
            for path, blob in self.by_dir.get(folder, ()):
                try:
                    rf = parse_source(self.source.read_blob(blob), path)
                except Exception:  # noqa: BLE001 -- unreadable: its types stay unknown (-> unsure)
                    continue
                for t in rf.types:
                    found.setdefault(t.name, (t, rf.imports))
            self.types[folder] = found
        return self.types[folder]

    def may_be_router(self, type_text: str, folder: str, imports, depth: int = 0) -> bool:
        if _ROUTER_TYPE.search(type_text or ""):
            return True
        if depth > 4:
            return True
        text = (type_text or "").strip()
        if text.startswith(("func", "chan", "map[", "<-", "struct")) or not text:
            return False  # a route registered on one of these isn't found by name
        if text.startswith("interface"):
            return bool(re.search(r"\b(Handle|HandleFunc|Group|Route|Mount|PathPrefix|Subrouter)\b", text))
        m = _TYPE_NAME.match(text.lstrip("*[]0123456789. "))
        if m is None:
            return True
        pkg, name = m.groups()
        if pkg is None:
            if name in _BUILTIN_TYPES:
                return False
            return self._named(folder, name, depth)
        path = next((i.path for i in imports if (i.alias or i.path.rsplit("/", 1)[-1]) == pkg), None)
        if path is None:
            return True
        where = self._dir_of_import(path)
        if where is not None:
            return self._named(where, name, depth)
        # outside the repository (the standard library, a dependency): judged by its name alone --
        # net/http's router is `ServeMux`; `ResponseWriter`, `*Request` are none
        return False

    def _named(self, folder: str, name: str, depth: int) -> bool:
        found = self._declared(folder).get(name)
        if found is None:
            return True  # a project type not found: unsure
        t, imports = found
        if t.kind == "Struct":
            return any(self.may_be_router(e, folder, imports, depth + 1) for e in t.embeds)
        if t.kind == "Interface":
            return any(_ROUTE_METHOD.match(mt.name) for mt in t.methods) or any(
                self.may_be_router(e, folder, imports, depth + 1) for e in t.embeds)
        return self.may_be_router(t.underlying or "", folder, imports, depth + 1)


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
    all_blobs = [(path, blob) for suf in _FILE_SUFFIXES
                 for path, blob in source.list_files(target_sha, suf, set(_EXCLUDED_DIR_NAMES))]
    blob_of = {path: blob for path, blob in all_blobs if path in present_set}
    types = _RouterTypes(source, target_sha, all_blobs)
    for path, blob in blob_of.items():
        try:
            rf = parse_source(source.read_blob(blob), path)
        except Exception:
            return True  # can't analyze the change -> be safe and recompute fully
        folder = path.rsplit("/", 1)[0] if "/" in path else ""
        for fn in rf.functions:
            params = {prm.name for prm in fn.parameters if prm.name}
            param_type = {prm.name: prm.type for prm in fn.parameters if prm.name}
            local_subs = {v for (v, _b, _l) in fn.subrouters}
            # `router_forwards` lists every call passing along a local subrouter var or a parameter
            # (`ctx`, `*testing.B`, ...): only a forwarded ROUTER carries a prefix across files -- any
            # local (a mount, also one later reassigned and so left out of `subrouters`), or a
            # parameter whose type may be a router (an alias of one included).
            for (_c, _r, _i, arg) in fn.router_forwards:
                if arg not in params or types.may_be_router(param_type.get(arg, ""), folder, rf.imports):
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
