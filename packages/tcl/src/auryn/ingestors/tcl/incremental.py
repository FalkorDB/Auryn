"""Tcl binding for the generic incremental resync engine (core/incremental_scoped.py, ADR 0002).

Tcl is file-scoped like Bash: every `Function` nests under its defining `File`'s id
(`<file_id>.func.<name>`), and the only cross-file edges are `CALLS` (from a proc or a file's own
code to a proc, resolved by name project-wide) and `IMPORTS` (`source`). So every entity of a file
lives under one per-file id prefix -- the invariant the engine requires -- and this module supplies
only the Tcl-specific glue via `TCL_SPEC`.

Correctness (an incremental resync == a full recompute, node-for-node/edge-for-edge) is enforced
by tests/ingestors/tcl/test_tcl_incremental.py."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter, ro_rows_chunked
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import ChangeSet, ScopedSpec, incremental_sync
from auryn.ingestors.tcl import ids, resolution
from auryn.ingestors.tcl.file_parser import BUILTIN_COMMANDS, parse_source
from auryn.ingestors.tcl.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.tcl.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.tcl.schema import NODE_SCHEMAS

__all__ = ["TCL_SPEC", "ChangeSet", "incremental_tcl_sync", "read_graph_index"]

# Edge classification for the engine (see core/incremental_scoped.read_scoped_fingerprints):
#  - containment (target-owned): the structural spine. HAS_FILE's target File and HAS_FUNCTION's
#    target Function both nest under the emit scope, so a file re-emits exactly the containment
#    edges whose target it owns.
#  - symbol-ref (source-owned): CALLS points at a Function symbol -- walked for the reverse-dep
#    closure (a caller of a changed function must be re-resolved).
#  - lateral (source-owned): CALLS + IMPORTS, both sourced at a node in the emit scope.
_CONTAINMENT_RELS = ("HAS_FILE", "HAS_FUNCTION")
_SYMBOL_REF_RELS = ("CALLS",)


def _range(prefix: str) -> tuple[str, str]:
    return prefix, prefix + chr(0xFFFF)


def _project_range(proj_id: str) -> tuple[str, str]:
    """The id range of exactly this project's Files and Functions: `tcl://app/file/...`, not
    `tcl://app2/...` nor a project named `app/library` (`tcl://app/library/file/...`)."""
    return _range(ids.file_id(proj_id, ""))


def _scope_key(path: str) -> str:
    """A file's stable scope key = its normalized path -- the exact string `File.path` stores and
    `file_id` is built from, so it agrees with the id-prefix the engine scopes by."""
    return ids.norm_path(path)


def _tcl_project_node(project_name, repo_uri, proj_id, target_sha, ref) -> GraphNode:
    return GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref},
    )


def _suffixes(name: str) -> set[str]:
    """`a::b::c` -> {a::b::c, b::c, c}: every name a call can reach it by (resolution tries the
    caller's namespace first, so `b::c` inside `a` is `a::b::c`)."""
    parts = name.split("::")
    return {"::".join(parts[i:]) for i in range(len(parts))}


def _tcl_satisfied_linkage_keys(raws) -> set[str]:
    """The placeholders the emit set's procs can satisfy: an untouched caller pointing at
    `extern://tcl/<name>` (by the qualified name or any trailing part of it) is re-resolved onto them."""
    return {ids.extern_function_key(n) for rf in raws for fn in rf.functions for n in _suffixes(fn.name)}


def _tcl_referenced_names(rf) -> set[str]:
    """The command names this file's procs and top-level code invoke, with their last segments
    (resolution's fallback lookup) and their namespace-qualified forms (its first lookup).
    Over-collecting is safe; the equivalence oracle catches an under-collection."""
    calls = [call for fn in rf.functions for call in fn.calls] + list(rf.calls)
    names = {call.name for call in calls} | {f"{c.namespace}::{c.name}" for c in calls if c.namespace}
    return names | {n.rsplit("::", 1)[-1] for n in names}


def _tcl_displaced_caller_files(writer: GraphWriter, proj_id: str, raws, removed_file_ids: list[str]) -> set[str]:
    """Untouched files whose resolution an emit file's NEW proc or file can change while they point
    at no placeholder (which `_tcl_satisfied_linkage_keys` covers):

    - a call already bound to a same-named proc now also reaches (or, by namespace, prefers) the
      new one. Every target of a call shares its last segment, so: the callers of every proc with
      the new one's last segment. A new proc replacing a Tcl built-in, or named by no identifier
      (`+`) -- calls with no edge at all -- re-resolves every file: rare, and the only way to
      find those calls.
    - a `source` resolves by path, suffix or unique basename, so a new or removed file can bind, or
      make ambiguous, a `source` of its basename: the importers of every File (project or
      placeholder) with that basename."""
    new_fns = {ids.function_id(ids.file_id(proj_id, rf.path), fn.name): fn.name
               for rf in raws for fn in rf.functions}
    new_files = {ids.file_id(proj_id, rf.path): rf.path for rf in raws}
    for label, table in (("Function", new_fns), ("File", new_files)):
        for (nid,) in ro_rows_chunked(writer, f"MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id",
                                      {"ids": list(table)}, "ids"):
            table.pop(nid, None)  # already in the graph: not new
    lo, hi = _project_range(proj_id)
    out: set[str] = set()

    tails = {name.rsplit("::", 1)[-1] for name in new_fns.values()}
    if tails & BUILTIN_COMMANDS or not all(map(resolution.is_plain_name, new_fns.values())):
        return {fid for (fid,) in writer.ro_query(
            "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi RETURN f.id", {"lo": lo, "hi": hi}).result_set}
    if tails:
        same = [fid for name, fid in writer.ro_query(
            "MATCH (f:Function) WHERE f.id >= $lo AND f.id < $hi RETURN f.name, f.id", {"lo": lo, "hi": hi}
        ).result_set if name.rsplit("::", 1)[-1] in tails]
        out |= {x for (x,) in ro_rows_chunked(
            writer, "MATCH (x)-[:CALLS]->(f:Function) WHERE f.id IN $ids RETURN DISTINCT x.id", {"ids": same}, "ids")}

    file_prefix = ids.file_id(proj_id, "")
    paths = list(new_files.values()) + [f[len(file_prefix):] for f in removed_file_ids if f.startswith(file_prefix)]
    basenames = sorted({_scope_key(p).rsplit("/", 1)[-1] for p in paths})
    if basenames:
        out |= {x for (x,) in ro_rows_chunked(
            writer, "MATCH (x:File)-[:IMPORTS]->(f:File) WHERE f.name IN $names RETURN DISTINCT x.id",
            {"names": basenames}, "names")}
    return out


def read_graph_index(
    writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str]
) -> resolution.GraphIndex:
    """Reconstruct Tcl resolution's symbol tables from the graph for every file EXCEPT
    `exclude_keys` (the emit + removed set): the full file list (for `source`/IMPORTS resolution,
    which matches by path/suffix/basename) and the project functions whose bare name is in `names`
    (what the blast radius calls). A File is excluded by its exact id and a Function by its owning
    File (HAS_FUNCTION) -- never by id prefix, which would also exclude `lib.tcl.test.tcl` for
    `lib.tcl`. `extern://` placeholders sort outside the project id range, so the range scan skips
    them for free, and the range is the project's `file/` tier, so `tcl://app2/...` isn't `app`'s."""
    excluded = {ids.file_id(proj_id, k) for k in exclude_keys}
    lo, hi = _project_range(proj_id)
    index = resolution.GraphIndex()

    for path, fid in writer.ro_query(
        "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi RETURN f.path, f.id", {"lo": lo, "hi": hi}
    ).result_set:
        if fid not in excluded:
            index.files_by_norm.append((_scope_key(path), fid))

    # Every project proc, indexed by its name and, for a namespaced one, by its namespace tails
    # (resolution's fallback). Tcl projects hold few procs, so one range scan is cheap -- and a
    # `name IN $names` seek can't find `ns::helper` for a call to `helper`.
    wanted = set(names)
    for name, fid, owner in writer.ro_query(
        "MATCH (o:File)-[:HAS_FUNCTION]->(f:Function) WHERE f.id >= $lo AND f.id < $hi RETURN f.name, f.id, o.id",
        {"lo": lo, "hi": hi},
    ).result_set:
        if owner in excluded:
            continue
        if name in wanted:
            index.func_ids_by_name.setdefault(name, []).append(fid)
        for alias in resolution.name_tails(name):
            if alias in wanted:
                index.func_ids_by_alias.setdefault(alias, []).append(fid)
    return index


TCL_SPEC = ScopedSpec(
    language="tcl",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    file_suffixes=tuple(_FILE_SUFFIXES),
    excluded_dir_names=frozenset(_EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    lateral_rels=_SYMBOL_REF_RELS + ("IMPORTS",),
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=("Function",),
    import_rel="IMPORTS",
    import_target_labels=("File",),
    project_id=ids.project_id,
    scope_id_for_path=ids.file_id,
    scope_key_for_path=_scope_key,
    parse=parse_source,
    # The reader never fails (an unbalanced brace reads to the end), so a "broken" file is just
    # its best-effort parse -- identical in both engines, so accepting it keeps incremental == full.
    is_broken=lambda rf: False,
    referenced_names=_tcl_referenced_names,
    read_index=read_graph_index,
    resolve_incremental=resolution.resolve_incremental,
    project_node=_tcl_project_node,
    satisfied_linkage_keys=_tcl_satisfied_linkage_keys,
    displaced_caller_files=_tcl_displaced_caller_files,
)


def incremental_tcl_sync(writer, source, target_sha, changes, *, project_name, repo_uri, ref=None):
    """Thin wrapper over the shared engine used by the equivalence oracle (the git_sync routing
    goes through core.route_incremental → the same engine)."""
    return incremental_sync(writer, TCL_SPEC, source, target_sha, changes,
                            project_name=project_name, repo_uri=repo_uri, ref=ref)
