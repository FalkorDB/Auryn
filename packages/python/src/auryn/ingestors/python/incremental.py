"""Python (`ast` engine) binding for the generic incremental resync engine
(core/incremental_scoped.py, ADR 0002).

Everything mechanical -- the git changed-set → graph affected-closure → scoped emit/read/diff
-- lives in the shared engine. This module supplies only the Python-specific pieces via
`PYTHON_SPEC`: the id↔scope mapping, the edge classification, and the two genuinely
language-specific functions -- reconstructing the resolution symbol table from the graph
(`read_graph_index`) and emitting a subset against it (`resolution.resolve_incremental`).

Correctness (== a full recompute) is enforced by tests/ingestors/
test_python_incremental_equivalence.py. Fast (`ast`) engine only; the deep (jedi) engine's
transitive type ripples are out of scope. A *newly-satisfiable* import IS covered: by the
module-level IMPORTS breadcrumb when the module exists, by `_new_module_importers` when the
module itself is new. A function handed on as a value before it exists IS covered by the resolution
refs of the scope naming it (`_value_ref_callers`). The residual gaps are cross-module MRO ordering
(documented on resolve_incremental); a new module reached only through its package (`import pkg`, then a base
`pkg.newmod.Cls`); a new module aliased by its importer (`from pkg import newmod as nm`) whose
class another project's `pkg.newmod` re-exports (the call is moved to the new class, not on to its
`__init__`); and an existing `mod` that gains a name, or is deleted, while a `from pkg import mod`
importer calls a name it didn't define (that importer's IMPORTS edge points at `pkg`).
"""

from __future__ import annotations

import re
from collections import defaultdict

from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, ro_rows_chunked
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, ChangeSet, ScopedSpec, incremental_sync
from auryn.ingestors.python import ids, resolution
from auryn.ingestors.python.file_parser import parse_module
from auryn.ingestors.python.git_sync import GitPythonProjectConfig, SyncStats
from auryn.ingestors.python.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.python.schema import NODE_SCHEMAS

__all__ = ["ChangeSet", "incremental_ast_sync", "PYTHON_SPEC", "read_graph_index"]

_CONTAINMENT_RELS = (
    "HAS_PACKAGE", "HAS_SUBPACKAGE", "HAS_MODULE", "HAS_TYPE", "HAS_FUNCTION",
    "HAS_METHOD", "HAS_NESTED_TYPE", "HAS_NESTED_FUNCTION", "HAS_FIELD", "HAS_PARAMETER",
)
_SYMBOL_REF_RELS = ("CALLS", "EXTENDS", "IMPLEMENTS", "RETURNS")


def _range(prefix: str) -> tuple[str, str]:
    return prefix, prefix + chr(0xFFFF)


def _scope_id(proj_id: str, path: str, package_dirs: frozenset[str] | None = None) -> str:
    """The id prefix owning all of a file's entities: package_id for an __init__.py, else
    module_id. `package_dirs` is the ingest-wide import-root context (see incremental_scoped's
    build_path_context); it must match what `parse`/`scope_key_for_path` use so the scope id lines
    up with the module id resolution emits."""
    dotted = ids.dotted_module_path(path, package_dirs)
    return ids.package_id(proj_id, dotted) if ids.is_package_init(path) else ids.module_id(proj_id, dotted)


def _module_dotted_from_id(node_id: str) -> str | None:
    for marker in ("/module/", "/package/"):
        if marker in node_id:
            rest = node_id.split(marker, 1)[1]
            for sep in (".class.", ".func.", ".method.", ".attr.", ".param."):
                if sep in rest:
                    return rest.split(sep, 1)[0]
            return rest
    return None


def _python_project_node(project_name, repo_uri, proj_id, target_sha, ref) -> GraphNode:
    return GraphNode(
        "Project",
        {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref, "depth": "fast"},
    )


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _python_referenced_names(m) -> set[str]:
    """A generous superset of the simple names a module references cross-file: call
    names/receivers, tokens of every type annotation and base expression, and import names.
    Over-collecting is safe (extra graph lookups); under-collecting would drop an edge, which
    the equivalence oracle catches. See read_graph_index (v2 targeting)."""
    names: set[str] = set()

    def add_expr(expr: str | None) -> None:
        if expr:
            names.update(_IDENT.findall(expr))

    def fn(f) -> None:
        for c in f.calls:
            names.add(c.name)
            if c.receiver:
                names.add(c.receiver)
        add_expr(f.returns)
        for p in f.params:
            add_expr(p.annotation)
        for n in f.nested:  # nested defs are their own nodes; collect the names their bodies reference
            fn(n)

    def cls(c) -> None:
        for b in c.bases:
            add_expr(b)
        for a in c.class_attrs:
            add_expr(a.annotation)
        for meth in c.methods:
            fn(meth)
            for a in meth.self_attrs:
                add_expr(a.annotation)
        for nested in c.nested:
            cls(nested)

    for f in m.functions:
        fn(f)
    for c in m.classes:
        cls(c)
    for call in m.calls:  # module-scope (top-level) calls: same cross-file names a function body has
        names.add(call.name)
        if call.receiver:
            names.add(call.receiver)
    for imp in m.imports:
        names.add(imp.local)
        names.update(imp.target.split("."))
    return names


def read_graph_index(writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str]) -> resolution.GraphIndex:
    """Reconstruct resolution's cross-file symbol table from the graph for every module EXCEPT
    `exclude_keys` (the emit set). v2: the big class/callable maps are read only for symbols
    whose simple name is in `names` (what the blast radius references) -- an indexed lookup
    instead of the whole project. The small package/module lists and inheritance `parents`
    (needed transitively for MRO) are still read in full."""
    # The separator keeps out a project whose id starts with this one. Like the other readers of an
    # id, this takes the project name to end at the first "/", so a name can't hold one itself.
    lo, hi = _range(proj_id + "/")
    index = resolution.GraphIndex()
    name_list = list(names)

    for (dotted,) in writer.ro_query(
        "MATCH (p:Package) WHERE p.id >= $lo AND p.id < $hi RETURN p.dotted_path", {"lo": lo, "hi": hi}
    ).result_set:
        if dotted not in exclude_keys:
            index.packages.add(dotted)
            if dotted:  # a root package (dotted "") is no importable module, as in resolution._Index
                index.module_dotteds.add(dotted)
    for (dotted,) in writer.ro_query(
        "MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi RETURN m.dotted_path", {"lo": lo, "hi": hi}
    ).result_set:
        if dotted not in exclude_keys:
            index.module_dotteds.add(dotted)

    if name_list:
        for qname, cid in ro_rows_chunked(
            writer,
            "MATCH (c:Class) WHERE c.id >= $lo AND c.id < $hi AND c.name IN $names RETURN c.qualified_name, c.id",
            {"lo": lo, "hi": hi, "names": name_list},
            "names",
        ):
            if _module_dotted_from_id(cid) not in exclude_keys:
                index.class_by_qname[qname] = cid
        for label in ("Function", "Method"):
            # For Methods also seed every __init__: a constructor call collects only the CLASS name,
            # not "__init__", so without this the no-local-__init__ class-node fallback would wrongly
            # fire on an incremental resync for a class that DOES define __init__ -- diverging from a
            # full recompute (which targets the __init__ Method). See _constructor_call.
            q_names = name_list + ["__init__"] if label == "Method" else name_list
            for qname, nid, rebound in ro_rows_chunked(
                writer,
                f"MATCH (f:{label}) WHERE f.id >= $lo AND f.id < $hi AND f.name IN $names "
                f"RETURN f.qualified_name, f.id, f.{resolution.VALUE_REBOUND}",
                {"lo": lo, "hi": hi, "names": q_names},
                "names",
            ):
                if _module_dotted_from_id(nid) not in exclude_keys:
                    index.callable_by_qname[qname] = (nid, label)
                    if rebound:
                        index.rebound_ids.add(nid)

    parents: dict[str, list[str]] = defaultdict(list)
    for cid, cq, bq in writer.ro_query(
        "MATCH (c:Class)-[:EXTENDS|IMPLEMENTS]->(b:Class) WHERE c.id >= $lo AND c.id < $hi "
        "RETURN c.id, c.qualified_name, b.qualified_name",
        {"lo": lo, "hi": hi},
    ).result_set:
        if _module_dotted_from_id(cid) not in exclude_keys:
            parents[cq].append(bq)
    index.parents = dict(parents)
    return index


def _root_init_changed(changes: ChangeSet) -> bool:
    """A root `__init__.py` appearing or disappearing turns every top-level `from . import foo`
    into an import of the root package (or back into one of a module `foo`) -- importers that no
    edge ties to the change, so the resync re-emits every file (a broken one keeps its last-good
    subgraph). The working-tree route reports an added file as modified, so any change to the root
    initializer counts: a checkout whose root is a package re-emits everything on an edit to it."""
    root = "__init__.py"
    return (root in changes.modified or root in changes.added or root in changes.deleted
            or any(root in pair for pair in changes.renamed))


def _held_scopes(writer: GraphWriter, proj_id: str, changes: ChangeSet, present) -> list[tuple[str, str, str]]:
    """(path, scope id, dotted path) the graph has for each file these changes move.

    An `__init__.py` that comes or goes moves files that didn't change: they get another dotted name
    (`src/u/e.py` is `u.e` in a package and `src.u.e` without), or keep it in another containing package. A
    node names one file only, though every file of its dotted name wrote it, so the files are found by
    placing each one under the package dirs the graph was built with.

    A changed file is also looked up by its stored path, and so are the files sharing its scope: one that
    couldn't be written there when it moved, as it or another of them didn't parse, is still under its old
    scope."""
    changed = {*changes.present_paths(), *changes.removed_paths()}
    inits = {p for p in changed if ids.is_package_init(p)}
    dirs = ids.package_dirs_from_paths(present)
    scope_ids = {p: _scope_id(proj_id, p, dirs) for p in {*present, *changed}}
    touched = {scope_ids[p] for p in changed}
    looked_up = {p for p, sid in scope_ids.items() if inits or sid in touched}
    stored: dict[str, tuple[str, str]] = {}  # scope id -> (path, dotted)
    for label, scope_id_of in (("Module", ids.module_id), ("Package", ids.package_id)):
        lo, hi = _range(scope_id_of(proj_id, ""))
        rows = ro_rows_chunked(
            writer, f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi AND ($all OR n.file_path IN $paths) "
                    "RETURN n.id, n.file_path, n.dotted_path",
            {"lo": lo, "hi": hi, "all": bool(inits), "paths": [] if inits else sorted(looked_up)}, "paths")
        stored |= {sid: (path, dotted) for sid, path, dotted in rows
                   if sid == scope_id_of(proj_id, dotted)}  # not a project whose name continues this id
    held = {(path, sid, dotted) for sid, (path, dotted) in stored.items()
            if path in looked_up and scope_ids[path] != sid}
    if not inits:
        return sorted(held)

    # Which of the folders were packages when the graph was built. The change set can't tell: the
    # working-tree route reports an added file as modified, and a deleted one on every save until the commit.
    stored_at = {path: sid for sid, (path, _) in stored.items()}
    came = ids.package_dirs_from_paths(p for p in inits if p in present and p not in stored_at)
    removed = [p for p in inits if p not in present]
    # Removed with the package above it, or on its own: the latter also when that one went in an earlier save.
    went = ids.package_dirs_from_paths(
        p for p in removed
        if p in stored_at or any(_scope_id(proj_id, p, dirs | ids.package_dirs_from_paths(gone)) in stored
                                 for gone in (removed, [p])))
    old_dirs = (dirs - came) | went
    if old_dirs == dirs:
        return sorted(held)
    old_place, new_place = _placing(old_dirs), _placing(dirs)
    for path in {*present, *changed}:
        old_id = _scope_id(proj_id, path, old_dirs)
        if stored_at.get(path, old_id) != old_id:
            continue  # the graph names this file, elsewhere: it was waiting there for a file to parse
        if (path not in changed or old_id in stored) and old_place(path) != new_place(path):
            held.add((path, old_id, ids.dotted_module_path(path, old_dirs)))
    return sorted(held)


def _placing(package_dirs: frozenset[str]):
    """path -> (its dotted name, the package containing it), as resolution._Index.container_package has it."""
    packages = {ids.dotted_module_path(f"{d}/__init__.py", package_dirs) for d in package_dirs if d}

    def place(path: str) -> tuple[str, str | None]:
        dotted = ids.dotted_module_path(path, package_dirs)
        parts = dotted.split(".")
        above = (".".join(parts[:i]) for i in range(len(parts) - 1, 0, -1))
        return dotted, next((c for c in above if c in packages), None)
    return place


def _value_ref_callers(writer: GraphWriter, proj_id: str, raws, _removed_scope_ids) -> set[str]:
    """The nodes handing on, as a value, a function the emit set adds, or one its module stops rebinding.
    Until then such a name leaves no edge and no placeholder to follow (resolution._resolve_reference),
    only its dotted path in the RESOLUTION_REFS of the scope naming it."""
    defined = [(m, fn) for m in raws for fn in m.functions if fn.name not in m.value_rebound]
    fids = [ids.function_id(resolution._scope_id(proj_id, m), fn.name, [p.name for p in fn.params]) for m, fn in defined]
    known = {resolution.value_ref_key(qname) for (qname,) in ro_rows_chunked(
        writer, f"MATCH (f:Function) WHERE f.id IN $ids AND f.{resolution.VALUE_REBOUND} IS NULL "
        "RETURN f.qualified_name", {"ids": fids}, "ids")}
    # compared by name: an id doesn't tell `Work` from `work`
    added = {resolution.value_ref_key(f"{m.dotted}.{fn.name}") for m, fn in defined} - known
    if not added:
        return set()
    lo, hi = _range(proj_id + "/")
    return {str(xid) for label in ("Function", "Method", "Module", "Package") for (xid,) in ro_rows_chunked(
        writer, f"MATCH (x:{label}) WHERE x.id >= $lo AND x.id < $hi AND x.{RESOLUTION_REFS} IS NOT NULL "
        f"AND any(r IN x.{RESOLUTION_REFS} WHERE r IN $keys) RETURN x.id",
        {"lo": lo, "hi": hi, "keys": sorted(added)}, "keys")}


def _may_be_folded(dotted: str, target: str | None) -> bool:
    """Whether a placeholder for module `dotted` is, or may have been folded into, module `target`:
    the same path, or one that differs only by leading components (core/linkage.py)."""
    a, b = f".{dotted}", f".{target}"
    return a.endswith(b) or b.endswith(a)


def _new_module_importers(writer: GraphWriter, proj_id: str, emit_raws, removed_scope_ids=()) -> set[str]:
    """Nodes of untouched files that import a module (or package) this resync ADDS. They were
    resolved while it didn't exist, so no edge leads from it to them; what they left instead is:

    - `from pkg import newmod`: an IMPORTS edge to `pkg` with `newmod` among its `names`;
    - `import pkg.newmod`, `from pkg.newmod import x`, or a top-level `newmod`: an IMPORTS edge to
      the module's `extern://` placeholder;
    - a call through any of these: a CALLS edge to a `<newmod>::<name>` placeholder. It is the only
      trace of `from pkg import newmod as nm` (`names` holds `nm`) and of an import in `pkg`'s own
      `__init__.py` (a self-import has no edge).

    A top-level module of a project with a root `__init__.py` can leave less. Unless it is called,
    `from . import newmod as nm` leaves only an IMPORTS edge to the root Package that says `nm`, and
    the root's own import of it nothing. So the root initializer and every file importing from it
    are returned.

    In a shared graph the linkage pass may have folded that placeholder into another project's
    definition, whose dotted path is the same or differs by leading components. Its key is then that
    definition's, but the last component is still `newmod`: those edges are found by the name of the
    module they lead to. Forgetting that other project demotes the edge to a placeholder with the
    module's name but no dotted path, which matches too. Only this project's importers are read.

    Returns nothing, after one id lookup, when every emitted module is already in the graph."""
    new = {resolution._scope_id(proj_id, m): m.dotted for m in emit_raws if m.parse_ok and m.dotted}
    for (nid,) in ro_rows_chunked(
        writer, f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids RETURN n.id", {"ids": list(new)}, "ids"
    ):
        new.pop(nid, None)
    if not new:
        return set()

    out: set[str] = set()
    own = f"{proj_id}/"
    submodules: dict[str, set[str]] = defaultdict(set)  # package id -> the new names under it
    for dotted in new.values():
        package, _, name = dotted.rpartition(".")
        submodules[ids.package_id(proj_id, package)].add(name)
    root = ids.package_id(proj_id, "")
    if root in submodules:
        out.add(root)  # no file owns it unless the project has a root `__init__.py`
    for xid, pkg_id, names in ro_rows_chunked(
        writer,
        "MATCH (x)-[r:IMPORTS]->(p:Package) WHERE p.id IN $ids AND x.id STARTS WITH $own "
        "RETURN x.id, p.id, r.names",
        {"ids": list(submodules), "own": own},
        "ids",
    ):
        if pkg_id == root or submodules[pkg_id].intersection(names or ()):
            out.add(xid)

    by_name: dict[str, list[str]] = defaultdict(list)  # last component -> the new dotted paths
    for dotted in new.values():
        by_name[dotted.rpartition(".")[2]].append(dotted)
    for label in ("Module", "Package"):
        for edge in ("(x)-[:IMPORTS]->(m:{0})", "(x)-[:CALLS]->()<-[:HAS_FUNCTION|HAS_TYPE]-(m:{0})"):
            for xid, mid, name, path in ro_rows_chunked(
                writer,
                f"MATCH {edge.format(label)} WHERE m.name IN $names AND x.id STARTS WITH $own "
                "RETURN DISTINCT x.id, m.id, m.name, m.dotted_path",
                {"names": list(by_name), "own": own},
                "names",
            ):
                # a placeholder demoted by forgetting its project has no dotted path; its name matched
                if not mid.startswith(own) and (
                        path is None or any(_may_be_folded(dotted, path) for dotted in by_name[name])):
                    out.add(xid)
    out |= {xid for (xid,) in ro_rows_chunked(
        writer,
        "MATCH (x)-[:CALLS]->(f:Function) WHERE f.resolved = false AND x.id STARTS WITH $own "
        "AND any(p IN $prefixes WHERE f.linkage_key STARTS WITH p) RETURN DISTINCT x.id",
        {"prefixes": [f"{ids.extern_module_key(dotted)}::" for dotted in new.values()], "own": own},
        "prefixes",
    )}
    return out


def _displaced_callers(writer: GraphWriter, proj_id: str, emit_raws, removed_scope_ids) -> set[str]:
    """Untouched nodes the emit set changes something for that no edge into it shows: an added module
    satisfies imports that predate it, an added function binds the scopes already handing it on."""
    return (_new_module_importers(writer, proj_id, emit_raws, removed_scope_ids)
            | _value_ref_callers(writer, proj_id, emit_raws, removed_scope_ids))


PYTHON_SPEC = ScopedSpec(
    language="python",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    file_suffixes=(".py",),
    excluded_dir_names=frozenset(_EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    # CALLS_API (ADR 0006) is source-owned like a call: a file that drops a requests/httpx call must diff its edge away.
    lateral_rels=_SYMBOL_REF_RELS + ("IMPORTS", "CALLS_API"),
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=("Function", "Method", "Class"),
    import_rel="IMPORTS",
    import_target_labels=("Module", "Package"),
    project_id=ids.project_id,
    scope_id_for_path=_scope_id,
    scope_key_for_path=ids.dotted_module_path,
    parse=parse_module,
    build_path_context=ids.package_dirs_from_paths,
    held_scopes=_held_scopes,
    is_broken=lambda m: not m.parse_ok,  # ast raised SyntaxError -> keep last-good
    referenced_names=_python_referenced_names,
    read_index=read_graph_index,
    resolve_incremental=resolution.resolve_incremental,
    project_node=_python_project_node,
    reemit_all_on_changes=_root_init_changed,
    displaced_caller_files=_displaced_callers,
)


def incremental_ast_sync(writer, config: GitPythonProjectConfig, source, target_sha, changes, ref=None) -> SyncStats:
    """Thin wrapper over the shared engine that returns Python's SyncStats (the oracle and the
    git_sync routing both go through here / route_incremental → the same engine)."""
    s = incremental_sync(writer, PYTHON_SPEC, source, target_sha, changes,
                         project_name=config.project_name, repo_uri=config.repo_uri, ref=ref)
    return SyncStats(
        nodes_added=s.nodes_added, nodes_updated=s.nodes_updated, nodes_removed=s.nodes_removed,
        edges_added=s.edges_added, edges_updated=s.edges_updated, edges_removed=s.edges_removed,
        commit_sha=s.commit_sha, elapsed_seconds=s.elapsed_seconds,
        files_parsed=s.files_parsed, files_cached=s.files_cached,
    )
