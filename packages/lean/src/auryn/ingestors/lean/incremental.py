"""Lean binding for the AUTHORED-SHARED incremental resync engine (core/incremental_scoped.py, ADR 0005).

A Lean declaration is keyed by its full name, not by its file (`lean://p/decl/Tree.insert`), and a namespace is
shared by every file declaring something in it -- so, like Go and C, a file's contribution is what it DEFINES:
its Module, its declarations (several files may declare one name; see resolution.py) and the Namespaces they sit
in (aggregation nodes, refcounted). The fast pass only: the deep pass builds whole Lake projects, and always
recomputes in full.

Name binding is global, so the standard closures (callers of a removed declaration) are not enough on their
own. A NEW name can bind a reference no edge points at yet (no placeholder: an unbound Lean name leaves no
trace), or shadow a binding from an inner namespace; a type gaining or losing a constructor/field rebinds
`T.ctor`; a declaration changing kind (def -> theorem) changes its callers' edges; a module appearing turns
an `import` of it into an IMPORTS edge. `displaced_caller_files` finds those files from the
`_resolution_refs` every declaration and module records (resolution.py). Correctness (incremental == full)
is the job of tests/sync/test_delta_differential.py."""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field

from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import (
    RESOLUTION_REFS,
    ScopedSpec,
    resolution_ref_caller_files,
)
from auryn.ingestors.lean import ids, resolution
from auryn.ingestors.lean.binding import TYPE_LABELS, DeclIndex, Target, label_of
from auryn.ingestors.lean.deep import LAKEFILES, module_of, root_of
from auryn.ingestors.lean.plugin import EXCLUDED_DIR_NAMES, FILE_SUFFIXES
from auryn.ingestors.lean.resolution import SourceFile
from auryn.ingestors.lean.scanner import parse_source
from auryn.ingestors.lean.schema import NODE_SCHEMAS

__all__ = ["lean_spec", "read_lean_index"]

DECL_LABELS = ("Theorem", "Function", "Struct", "Class", "Inductive")
_PROVENANCE_RELS = ("DEFINES",)
# Source-owned: a declaration's uses, a module's file and imports.
_LATERAL_RELS = ("CALLS", "DEPENDS_ON", "DEFINED_IN", "IMPORTS")
# Target-owned: the spine. A Namespace is an aggregation node, so the edges INTO one are only ever upserted;
# it is reclaimed with them once no file DEFINES it.
_CONTAINMENT_RELS = ("HAS_FILE", "HAS_MODULE", "HAS_NAMESPACE", "HAS_SUBNAMESPACE", "HAS_THEOREM",
                     "HAS_FUNCTION", "HAS_TYPE")
_SYMBOL_REF_RELS = ("CALLS", "DEPENDS_ON")


@dataclass
class LeanIndex:
    """The declarations, modules and module imports of every file a resync does NOT re-emit."""
    decls: DeclIndex = field(default_factory=DeclIndex)
    modules: set[str] = field(default_factory=set)
    imports: dict[tuple[str, str], set[str]] = field(default_factory=dict)  # (Lake root, module) -> imports


def _scope_key(path: str) -> str:
    """A file's scope key: its normalised path, exactly what `ids.file_id` keys."""
    return ids.normalize_path(path)


def _members_of(per_declarer, path: str) -> list[str] | None:
    """One declarer's members from a type node's `_declarer_members` ("<declaring file path>\t<member>");
    None when the node predates it (then the shared `members` stands in)."""
    if not per_declarer:
        return None
    return [e.split("\t", 1)[1] for e in map(str, per_declarer) if e.split("\t", 1)[0] == path]


def _module_imports(refs) -> set[str]:
    """The modules a Module node's `_resolution_refs` (`import:<Module>`) record it importing."""
    return {r[len("import:"):] for r in (refs or []) if str(r).startswith("import:")}


def read_lean_index(writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str],
                    roots: list[str] | None = None) -> LeanIndex:
    """Every declaration (and module) the files outside `exclude_keys` define, rebuilt from the graph so the
    re-emitted files bind names exactly as a full ingest would. `names` is unused: binding may reach any
    namespace, so the whole index is read."""
    idx = LeanIndex()
    lo, hi = proj_id + "/file/", proj_id + "/file/" + chr(0xFFFF)
    excluded = {ids.file_id(proj_id, k) for k in exclude_keys}
    fids = [str(f) for (f,) in writer.ro_query(
        f"MATCH (f:{SHARED_NODE_LABEL}) WHERE f.id >= $lo AND f.id < $hi AND f:File RETURN f.id",
        {"lo": lo, "hi": hi}).result_set if str(f) not in excluded]
    if not fids:
        return idx
    roots = roots or []
    # each FILE's own imports (`_imports`), keyed by its (Lake root, module): two roots' same-named modules
    # share one Module node, whose refs would merge their imports. One row per file, so chunk slices add up.
    for path, name, own_imports, refs in ro_rows_chunked(
        writer,
        f"MATCH (f:File)-[:DEFINES]->(m:Module) WHERE f.id IN $fids "
        f"RETURN f.path, m.name, f._imports, m.{RESOLUTION_REFS}",
        {"fids": fids}, "fids",
    ):
        idx.modules.add(str(name))
        key = (root_of(str(path), roots), str(name))
        found = {str(i) for i in own_imports} if own_imports is not None else _module_imports(refs)
        idx.imports[key] = idx.imports.get(key, set()) | found
    label_pred = " OR ".join(f"d:{label}" for label in DECL_LABELS)
    # one row per DECLARING file, with its path: the index orders a shared name's declarers by path, exactly
    # as a full ingest does, whichever file the resync re-emits
    # A shared public name's node stores only its WINNER's module, so each declarer's module is read from
    # its own file (the Module it DEFINES): a non-winning declarer must stay visible to its importers.
    rows = ro_rows_chunked(
        writer,
        f"MATCH (f:File)-[:DEFINES]->(d) WHERE f.id IN $fids AND ({label_pred}) "
        f"OPTIONAL MATCH (f)-[:DEFINES]->(fm:Module) "
        f"RETURN f.path, d.qualified_name, coalesce(fm.name, d.module), d.private, {semantic_label('d')}, "
        f"d.members, d._declarer_members, d.id", {"fids": fids}, "fids")
    for path, name, module, private, label, members, per_declarer, did in sorted(rows, key=lambda r: str(r[0])):
        own = _members_of(per_declarer, str(path))  # this declarer's own members, not the winner's
        root = ids.root_of_decl_id(str(did)) if private else ""
        idx.decls.add(Target(str(name), str(module), bool(private), str(label), root),
                      own if own is not None else list(members or []), path=str(path),
                      root=root_of(str(path), roots))
    return idx


def _defined_symbol_ids(raw, proj_id: str) -> list[tuple[str, str]]:
    """(id, label) of what a file defines, by the ids resolution.py emits: its module, declarations and
    namespaces. Drives the engine's narrowing -- only a name a change REMOVES pulls in its callers."""
    out = [(ids.module_id(proj_id, raw.module), "Module")]
    for d in raw.decls:
        out.append((ids.decl_id(proj_id, d.name, raw.module, d.private, getattr(raw, "root", "")), label_of(d.kind)))
        out.extend((ids.namespace_id(proj_id, ns), "Namespace") for ns in resolution._prefixes(d.name))
    return out


def _displaced_caller_files(writer: GraphWriter, proj_id: str, raws: list, removed_file_ids: list[str]) -> set[str]:
    """Files outside the change whose bindings the re-emitted files may have changed without an edge leading
    to them (see the module doc): those naming a NEW declaration's last component or a type's changed member,
    calling a declaration whose kind changed, importing a NEW module, or seeing different modules because a
    re-emitted module's imports changed. (The other declarers of a name a re-emitted file declares are pulled
    by the engine's co-definer closure.) Over-pulling only costs a re-parse."""
    decls: dict[str, tuple[str, set[str]]] = {}  # id -> (label, the names a reference to it ends with)
    members: dict[str, set[str]] = {}  # a type id -> the WINNING (first by path) re-emitted declarer's members
    module_members: dict[tuple[str, str], set[str]] = {}  # (type id, declaring file path) -> its members
    modules: dict[str, str] = {}
    new_imports: dict[str, set[str]] = {}
    for rf in sorted(raws, key=lambda r: r.path):
        modules[ids.module_id(proj_id, rf.module)] = rf.module
        new_imports[rf.module] = set(new_imports.get(rf.module, set())) | set(rf.imports)
        for d in rf.decls:
            i = ids.decl_id(proj_id, d.name, rf.module, d.private, getattr(rf, "root", ""))
            label = label_of(d.kind)
            old = decls.get(i)
            decls[i] = (old[0] if old else label, (old[1] if old else set()) | {d.name.rsplit(".", 1)[-1]})
            if label in TYPE_LABELS:
                if i not in members:
                    members[i] = set(d.members)
                module_members.setdefault((i, rf.path), set()).update(d.members)
    # A removed module stops being visible to everything that imported it, transitively (a full ingest
    # drops those bindings); its importers' IMPORTS edges go with it, so read them now, pre-edit.
    removed_importers = _transitive_importer_files(writer, removed_file_ids) - set(removed_file_ids)
    if not decls and not modules:
        return removed_importers
    existing = {}
    old_module_members: dict[tuple[str, str], set[str]] = {}
    for i, lbl, m, refs, per_declarer in ro_rows_chunked(
            writer,
            f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids RETURN n.id, {semantic_label('n')}, n.members, "
            f"n.{RESOLUTION_REFS}, n._declarer_members", {"ids": list(decls) + list(modules)}, "ids"):
        existing[str(i)] = (str(lbl), set(m or []), _module_imports(refs))
        for e in map(str, per_declarer or []):
            mod, _, member = e.partition("\t")
            old_module_members.setdefault((str(i), mod), set()).add(member)

    # Which modules declared each existing name before: a re-emitted module that NEWLY declares an existing
    # name makes it visible where it wasn't (its importers), like a brand-new name.
    prior: dict[str, set[str]] = {}
    shared_ids = [i for i in decls if i in existing]
    if shared_ids:
        for i, m in ro_rows_chunked(
                writer,
                f"MATCH (f:File)-[:DEFINES]->(n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids "
                "MATCH (f)-[:DEFINES]->(m:Module) RETURN n.id, m.name", {"ids": shared_ids}, "ids"):
            prior.setdefault(str(i), set()).add(str(m))
    declaring: dict[str, set[str]] = {}
    for rf in raws:
        for d in rf.decls:
            declaring.setdefault(ids.decl_id(proj_id, d.name, rf.module, d.private, getattr(rf, "root", "")), set()).add(rf.module)

    keys: set[str] = set()
    relabeled: list[str] = []
    for i, (label, short) in decls.items():
        new_members = members.get(i, set())
        if i not in existing:
            keys |= short | new_members
            continue
        if declaring.get(i, set()) - prior.get(i, set()):
            keys |= short
        old_label, old_members, _ = existing[i]
        if old_label != label:
            relabeled.append(i)
        keys |= old_members ^ new_members
    # every re-emitted declarer's OWN member changes (a non-winning declarer's member binds for the
    # modules that see only it)
    for (i, path), now in module_members.items():
        keys |= now ^ old_module_members.get((i, path), set())
    # a re-emitted module that STOPPED declaring a name others still declare: its importers lose that
    # binding, though the name lives on (no removed-symbol closure sees it)
    reemitted = {ids.file_id(proj_id, rf.path): rf for rf in raws}
    now_ids = {fid: {ids.decl_id(proj_id, d.name, rf.module, d.private, getattr(rf, "root", "")) for d in rf.decls}
               for fid, rf in reemitted.items()}  # once per file, not per row
    if reemitted:
        label_pred = " OR ".join(f"d:{x}" for x in DECL_LABELS)
        for fid, did, qname in ro_rows_chunked(
                writer,
                f"MATCH (f:File)-[:DEFINES]->(d) WHERE f.id IN $fids AND ({label_pred}) RETURN f.id, d.id, "
                "d.qualified_name", {"fids": list(reemitted)}, "fids"):
            if str(fid) in now_ids and str(did) not in now_ids[str(fid)]:
                keys.add(str(qname).rsplit(".", 1)[-1])
    out = removed_importers | resolution_ref_caller_files(writer, proj_id, keys, labels=DECL_LABELS)
    added_modules = {f"import:{m}" for i, m in modules.items() if i not in existing}
    importers = resolution_ref_caller_files(writer, proj_id, added_modules, labels=("Module",))
    out |= importers | _transitive_importer_files(writer, importers)  # they now see what the new module imports
    if relabeled:
        out |= {str(f) for (f,) in ro_rows_chunked(
            writer,
            f"MATCH (x)-[:{'|'.join(_SYMBOL_REF_RELS)}]->(n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids "
            "MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id", {"ids": relabeled}, "ids")}
    # A module whose imports changed changes what every module importing it (transitively) can see.
    changed = [i for i, m in modules.items() if i in existing and existing[i][2] != new_imports.get(m, set())]
    # ... and per FILE: same-named modules in two Lake roots share one Module node, so compare each re-emitted
    # file's imports with what THAT file recorded (`_imports`); a change pulls its module's importers too
    fids = {ids.file_id(proj_id, rf.path): rf for rf in raws}
    if fids:
        for fid, old in ro_rows_chunked(writer, "MATCH (f:File) WHERE f.id IN $ids RETURN f.id, f._imports",
                                        {"ids": list(fids)}, "ids"):
            rf = fids.get(str(fid))
            if rf is not None and old is not None and {str(x) for x in old} != set(rf.imports):
                changed.append(ids.module_id(proj_id, rf.module))
    if changed:
        out |= {str(f) for (f,) in ro_rows_chunked(
            writer,
            f"MATCH (x:Module)-[:IMPORTS*1..]->(m:{SHARED_NODE_LABEL}) WHERE m.id IN $ids "
            "MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id", {"ids": changed}, "ids")}
    return out


def _transitive_importer_files(writer: GraphWriter, file_ids) -> set[str]:
    """Files whose module imports, transitively, a module one of `file_ids` defines."""
    file_ids = sorted(set(file_ids))
    if not file_ids:
        return set()
    return {str(f) for (f,) in ro_rows_chunked(
        writer,
        "MATCH (g:File)-[:DEFINES]->(m:Module) WHERE g.id IN $fids "
        "MATCH (x:Module)-[:IMPORTS*1..]->(m) MATCH (f:File)-[:DEFINES]->(x) RETURN DISTINCT f.id",
        {"fids": file_ids}, "fids")}


def _resolve_incremental(raws: list, proj_id: str, index: LeanIndex):
    files = [SourceFile(path=rf.path, module=rf.module, raw=rf, root=getattr(rf, "root", "")) for rf in raws]
    return resolution.resolve(files, proj_id, base=index.decls, known_modules=index.modules,
                              known_imports=index.imports)


def roots_signature(roots: list[str], srcdirs: dict[str, list[str]] | None = None) -> str:
    """What module names derive from -- the Lake roots and each one's `srcDir`s -- as the Project stores it
    (`lake_roots`); a resync whose signature differs falls back to a full recompute. With no `srcDir`
    configured it is the plain roots list, as earlier versions stored it."""
    return json.dumps({"roots": roots, "srcDirs": srcdirs}) if srcdirs else json.dumps(roots)


def project_node(project_name: str, repo_uri: str, proj_id: str, target_sha: str, ref: str | None, *,
                 roots: list[str], depth: str, srcdirs: dict[str, list[str]] | None = None) -> GraphNode:
    """The Project, with the Lake roots its module names were derived from: a resync whose roots differ
    renames modules in untouched files, so git_sync recomputes in full instead (`lake_roots`)."""
    return GraphNode("Project", {"id": proj_id}, {
        "name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref, "depth": depth,
        "lake_roots": roots_signature(roots, srcdirs)})


_BASE_SPEC = ScopedSpec(
    language="lean",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    file_suffixes=tuple(FILE_SUFFIXES),
    excluded_dir_names=frozenset(EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    lateral_rels=_LATERAL_RELS,
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=DECL_LABELS,
    # An IMPORTS edge points at a Module keyed by name, not by file, so the engine's file-keyed import closure
    # can't follow it; a module that appears is handled by `_displaced_caller_files`, one that goes by the
    # node's own removal (its inbound IMPORTS go with it, as a full ingest would not emit them).
    import_rel=None,
    import_target_labels=(),
    project_id=ids.project_id,
    scope_id_for_path=ids.file_id,
    scope_key_for_path=_scope_key,
    parse=parse_source,  # replaced per sync by lean_spec, which knows the Lake roots
    is_broken=lambda rf: False,  # the scanner reads any text
    referenced_names=lambda rf: set(),  # read_lean_index reads the whole index
    read_index=read_lean_index,
    resolve_incremental=_resolve_incremental,
    project_node=lambda *a: None,  # replaced per sync by lean_spec
    # Nothing nests under a Lean id, and `.` is part of every name: the default child separator would make the
    # removal of `Tree` sweep `Tree.insert`.
    child_sep="\x1f",
    claims_path=lambda path, _read: path.rsplit("/", 1)[-1] not in LAKEFILES,
    provenance_rels=_PROVENANCE_RELS,
    definition_rels=_PROVENANCE_RELS,
    defined_symbol_ids=_defined_symbol_ids,
    aggregation_labels=("Namespace",),
    displaced_caller_files=_displaced_caller_files,
)


def lean_spec(roots: list[str], srcdirs: dict[str, list[str]] | None = None) -> ScopedSpec:
    """The spec for one sync: module names come from the Lake roots (and their `srcDir`s) at the target
    commit."""

    def parse(source: bytes, path: str):
        rf = parse_source(source, path)
        rf.module = module_of(path, roots, srcdirs)
        rf.root = root_of(path, roots)
        return rf

    def proj(project_name, repo_uri, proj_id, target_sha, ref):
        return project_node(project_name, repo_uri, proj_id, target_sha, ref, roots=roots, srcdirs=srcdirs,
                            depth="fast")

    def read_index(writer, proj_id, exclude_keys, names):
        return read_lean_index(writer, proj_id, exclude_keys, names, roots=roots)

    return dataclasses.replace(_BASE_SPEC, parse=parse, project_node=proj, read_index=read_index)
