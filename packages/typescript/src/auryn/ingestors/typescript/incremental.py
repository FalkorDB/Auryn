"""TypeScript/JavaScript binding for the generic incremental resync engine
(core/incremental_scoped.py, ADR 0002).

TS is the closest non-Python match to the engine's model: a module IS a file (path-scoped
ids), so every entity nests under its file's `module_id` and the `IMPORTS` (Module->Module)
edge is the reverse-dependency breadcrumb. This module supplies only the TS-specific pieces
via `TS_SPEC`: id↔scope mapping, edge classification, and the two language-specific functions
-- reconstructing the resolution symbol table from the graph (`read_graph_index`) and emitting
a subset against it (`resolution.resolve_incremental`).

Correctness (== a full recompute) is enforced by
tests/ingestors/test_typescript_incremental_equivalence.py.
"""

from __future__ import annotations

import posixpath

from auryn.core.graph_client import GraphWriter, ro_rows_chunked
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS, ChangeSet, ScopedSpec, incremental_sync
from auryn.ingestors.typescript import ids, resolution
from auryn.ingestors.typescript.file_parser import parse_source
from auryn.ingestors.typescript.grammar import dialect_for
from auryn.ingestors.typescript.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.typescript.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.typescript.schema import NODE_SCHEMAS
from auryn.ingestors.typescript.scopes import DEFAULT, GIVEN, WHOLE

__all__ = ["ChangeSet", "TS_SPEC", "read_graph_index"]

_CONTAINMENT_RELS = (
    "HAS_MODULE", "HAS_TYPE",
    "HAS_FUNCTION", "HAS_METHOD", "HAS_PROPERTY", "HAS_PARAMETER", "HAS_ENUM_MEMBER",
)
_SYMBOL_REF_RELS = ("CALLS", "EXTENDS", "IMPLEMENTS", "RETURNS", "REFERENCES")


def _range(prefix: str) -> tuple[str, str]:
    return prefix, prefix + chr(0xFFFF)


def _scope_key(path: str) -> str:
    """A file's stable scope key = its normalized path (what `Module.path` stores and
    `module_id` is built from), so it agrees with the id-prefix the engine scopes by."""
    return path.replace("\\", "/").lstrip("./")


def _ts_project_node(project_name, repo_uri, proj_id, target_sha, ref) -> GraphNode:
    return GraphNode(
        "Project", {"id": proj_id},
        {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref},
    )


def _ts_referenced_names(rf) -> set[str]:
    """A generous superset of the simple names a file references cross-file: call
    names/receivers (+ `constructor` for `new X()`, `render` for a JSX element), heritage names,
    module-scope calls, and every type ref. Over-collecting is safe; the equivalence oracle catches
    any under-collection."""
    names: set[str] = set()

    def calls_(calls) -> None:
        for call in calls:
            names.add(call.name)
            if call.receiver:
                names.add(call.receiver)
            if call.bound and call.bound[1]:
                names.add(call.bound[1])
            if getattr(call, "is_new", False):
                names.add("constructor")
            if getattr(call, "is_jsx", False):
                names.add("render")
            # Registered handler refs (`addService(desc, {m: handler})`) resolve cross-file: seeding the
            # handler's simple name lets read_index load its id, so a re-emitted registrar binds a handler
            # defined in another file (its Module's handler_registrations stores the resolved id).
            for _binding, hname in getattr(call, "handler_args", ()):
                if hname:
                    names.add(hname)

    def callable_(c) -> None:
        calls_(c.calls)
        names.update(c.return_type_refs)
        for p in c.params:
            names.update(p.type_refs)

    for imp in rf.imports:
        # heritage resolves `{ Real as Base }` by the EXPORTED name, so the provider's `Real` must be in the
        # seed index too (the local `Base` is seeded where it is used)
        names.update(getattr(imp, "renamed", {}).values())
    names.update(exported for _spec, exported in rf.names.values() if exported)  # `{ a: b } = require(..)` too
    names.update(name for _spec, name in rf.default_exports.values() if name)
    for fn in rf.functions:
        callable_(fn)
    for cls in rf.classes:
        names.update(cls.extends)
        names.update(getattr(cls, "implements", []) or [])
        for p in cls.properties:
            names.update(p.type_refs)
        for m in cls.methods:
            callable_(m)
    for it in rf.interfaces:
        names.update(it.extends)
        for p in it.properties:
            names.update(p.type_refs)
        for m in it.methods:
            callable_(m)
    for ta in rf.type_aliases:
        names.update(ta.type_refs)
    calls_(getattr(rf, "module_calls", []))
    return names


# One class method per row, for `_add_methods`; `(c:Class)-[:HAS_METHOD]->(m:Method)` comes before it
_METHOD_COLUMNS = ("OPTIONAL MATCH (m)-[:HAS_PARAMETER]->(p:Parameter) "
                   "RETURN c.id, m.name, m.id, m.is_static = true, m.file_path, "
                   "collect([p.position, p.name, p.optional, p.is_rest])")


def _add_methods(index: resolution.GraphIndex, rows, excluded=lambda _cid: False) -> None:
    for cid, mname, mid, is_static, path, params in rows:
        if excluded(cid):
            continue
        index.methods.append((cid, mname, mid, bool(is_static)))
        arity = resolution._params_arity(dialect_for(path), [(n, bool(o), bool(r)) for _pos, n, o, r in sorted(
            (p for p in params if p[0] is not None), key=lambda p: p[0])])
        if arity is not None:
            index.method_arity[mid] = arity


def read_graph_index(writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str]) -> resolution.GraphIndex:
    """Reconstruct TS resolution's `_Scope` symbol table from the graph for every module EXCEPT
    `exclude_keys` (the emit set). v2: the type/function/method maps are read only for symbols
    whose simple name is in `names` (what the blast radius references); the small module list
    is read in full (needed for import resolution). A node belongs to an excluded module iff
    its id is under that module's id prefix -- robust to dotted filenames."""
    exclude_prefixes = [ids.module_id(proj_id, k) for k in exclude_keys]

    def excluded(node_id: str) -> bool:
        return any(node_id == p or node_id.startswith(p + ".") for p in exclude_prefixes)

    # The separator keeps out a project whose id starts with this one. Like the other readers of an
    # id, this takes the project name to end at the first "/", so a name can't hold one itself.
    lo, hi = _range(proj_id + "/")
    index = resolution.GraphIndex()
    names = set(names)

    for path, mid, is_script, values, defaults in writer.ro_query(
        "MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi "
        "RETURN m.path, m.id, m._is_script, m._value_names, m._default_exports",
        {"lo": lo, "hi": hi},
    ).result_set:
        if not excluded(mid):
            index.module_by_key[posixpath.normpath(path)] = mid
            if is_script is not False:  # None: written before this property, so a file that may be one
                index.scripts.add(mid)
            if values:
                index.values[mid] = set(values)
            if defaults is not None:
                index.defaults[mid] = resolution.read_defaults(defaults)

    more = names
    while more:  # what a default they import is called where it is declared, through the modules that pass it on
        more = {name for defaults in index.defaults.values() for exported, (_spec, name) in defaults.items()
                if name and (exported.removeprefix(GIVEN) in more or exported == WHOLE and DEFAULT in more)} - names
        names |= more
    name_list = list(names)
    if not name_list:
        return index

    # Namespace members (`namespace` set) are left out of the type/function tables, as _index_file leaves them
    # out of the project-wide ones: only their own file binds them, and that file is in the emit set.

    for label in ("Class", "Interface", "Enum", "TypeAlias"):
        for name, nid in ro_rows_chunked(
            writer,
            f"MATCH (t:{label}) WHERE t.id >= $lo AND t.id < $hi AND t.name IN $names AND t.namespace IS NULL "
            "RETURN t.name, t.id",
            {"lo": lo, "hi": hi, "names": name_list},
            "names",
        ):
            if not excluded(nid):
                index.types.append((name, label, nid))
                if label == "Class":
                    index.classes.append((name, nid))

    for name, nid in ro_rows_chunked(
        writer,
        "MATCH (f:Function) WHERE f.id >= $lo AND f.id < $hi AND f.name IN $names AND f.namespace IS NULL "
        "RETURN f.name, f.id",
        {"lo": lo, "hi": hi, "names": name_list},
        "names",
    ):
        if not excluded(nid):
            index.functions.append((name, nid))

    # methods_of_class / method_index cover CLASS methods only (interface methods aren't call
    # targets) -- exactly what _build_scope collects -- so read them via Class-[:HAS_METHOD].
    # `is_static` too: a class's static and instance `m` are distinct lookup keys (methods_of_class).
    # Its parameters and its file's dialect too: how many arguments it takes (resolution._guess_method).
    _add_methods(index, ro_rows_chunked(
        writer,
        "MATCH (c:Class)-[:HAS_METHOD]->(m:Method) WHERE c.id >= $lo AND c.id < $hi AND m.name IN $names "
        + _METHOD_COLUMNS,
        {"lo": lo, "hi": hi, "names": name_list},
        "names",
    ), excluded)
    return index


def _ts_displaced_caller_files(writer: GraphWriter, proj_id: str, emit_raws, removed_ids) -> set[str]:
    """Modules no edge ties to this change whose resolution it can alter. The others are found by the engine:
    whoever points at a declaration of a changed file, or imports the file."""
    emit_raws = [rf for rf in emit_raws if not _ts_is_broken(rf)]  # a broken file keeps its last good symbols
    if not emit_raws and not removed_ids:
        return set()
    return (_ts_relinked_importers(writer, proj_id, emit_raws, removed_ids)
            | _ts_name_lookup_files(writer, proj_id, emit_raws, removed_ids))


def _ts_name_lookup_files(writer: GraphWriter, proj_id: str, emit_raws, removed_ids) -> set[str]:
    """Modules that looked up, in the whole project, a name this change adds, drops or redeclares
    (resolution.METHOD_REF): a second `build` leaves `build()` ambiguous, dropping it makes the first unique."""
    mids = [ids.module_id(proj_id, rf.path) for rf in emit_raws]
    before = _declared_in(writer, [*mids, *removed_ids]).declared_keys()
    keys = sorted({key for key, *_rest in before ^ resolution.declared_keys(emit_raws, proj_id)})
    if not keys:
        return set()
    lo, hi = _range(proj_id + "/")
    return {mid for (mid,) in ro_rows_chunked(
        writer, f"MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi AND m.{RESOLUTION_REFS} IS NOT NULL "
                f"AND any(r IN m.{RESOLUTION_REFS} WHERE r IN $keys) RETURN m.id",
        {"lo": lo, "hi": hi, "keys": keys}, "keys")}


def _declared_in(writer: GraphWriter, mids: list[str]) -> resolution.GraphIndex:
    """What the modules `mids` declare, as the graph has it (no namespace members, as in read_graph_index)."""
    index = resolution.GraphIndex()
    module = "MATCH (o:Module) WHERE o.id IN $ids "
    params = {"ids": mids}
    for mid, is_script, values in ro_rows_chunked(
            writer, module + "RETURN o.id, coalesce(o._is_script, true), o._value_names", params, "ids"):
        if is_script:
            index.scripts.add(mid)
        if values:
            index.values[mid] = set(values)
    for name, nid, label in ro_rows_chunked(
            writer, module + "MATCH (o)-[:HAS_TYPE]->(t) WHERE t.namespace IS NULL "
            "RETURN t.name, t.id, CASE WHEN t:Class THEN 'Class' ELSE 'Type' END", params, "ids"):
        index.types.append((name, label, nid))
        if label == "Class":
            index.classes.append((name, nid))
    index.functions = [(name, nid) for name, nid in ro_rows_chunked(
        writer, module + "MATCH (o)-[:HAS_FUNCTION]->(f:Function) WHERE f.namespace IS NULL RETURN f.name, f.id",
        params, "ids")]
    _add_methods(index, ro_rows_chunked(
        writer, module + "MATCH (o)-[:HAS_TYPE]->(c:Class)-[:HAS_METHOD]->(m:Method) " + _METHOD_COLUMNS, params, "ids"))
    return index


def _ts_relinked_importers(writer: GraphWriter, proj_id: str, emit_raws, removed_ids) -> set[str]:
    """Modules no edge ties to this change with an import that means something else now: it leads to another
    file, or to another default export."""
    moved = _ts_moved_importers(writer, proj_id, emit_raws, removed_ids)
    return moved | _ts_default_importers(writer, proj_id, emit_raws, removed_ids, moved)


def _ts_moved_importers(writer: GraphWriter, proj_id: str, emit_raws, removed_ids) -> set[str]:
    """Modules no edge ties to a file this sync adds or removes, though one of their imports now means something
    else: `./b` written before `b.ts` exists, or `ui` once `packages/ui/` does. No query beyond an id lookup
    unless the set of files changed."""
    emitted = {ids.module_id(proj_id, rf.path): posixpath.normpath(rf.path) for rf in emit_raws}
    known = {mid for (mid,) in ro_rows_chunked(
        writer, "MATCH (m:Module) WHERE m.id IN $ids RETURN m.id", {"ids": list(emitted)}, "ids")}
    removed = set(removed_ids)
    if not removed and known == set(emitted):
        return set()
    lo, hi = _range(proj_id + "/")
    modules = writer.ro_query("MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi RETURN m.id, m.path, m._import_specs",
                              {"lo": lo, "hi": hi}).result_set
    before = {path for _mid, path, _specs in modules}
    gone = {path for mid, path, _specs in modules if mid in removed}
    return resolution.relinked_importers(
        [(mid, path, specs) for mid, path, specs in modules if specs], before,
        (before - gone) | {emitted[mid] for mid in set(emitted) - known}, proj_id)


def _ts_default_importers(writer: GraphWriter, proj_id: str, emit_raws, removed_ids, moved: set[str]) -> set[str]:
    """Modules that import a default which is another declaration now, by a `require` or through a module that
    passes it on. `moved`: the modules with an import that leads elsewhere, so what they pass on may differ."""
    new = {ids.module_id(proj_id, rf.path): resolution.stored_defaults(rf) for rf in emit_raws if not _ts_is_broken(rf)}
    old = {mid: defaults for mid, defaults in ro_rows_chunked(
        writer, "MATCH (m:Module) WHERE m.id IN $ids RETURN m.id, m._default_exports", {"ids": list(new)}, "ids")}
    changed = {mid for mid, defaults in new.items() if defaults != (old.get(mid) or [])} | set(removed_ids) | moved
    if not changed:
        return set()
    lo, hi = _range(proj_id + "/")
    return resolution.default_importers(writer.ro_query(
        "MATCH (m:Module) WHERE m.id >= $lo AND m.id < $hi RETURN m.id, m.path, m._import_specs, m._default_exports",
        {"lo": lo, "hi": hi}).result_set, changed, proj_id)


def _ts_is_broken(rf) -> bool:
    """Whether a parse is too broken to emit (keep the file's last-good subgraph instead).

    tree-sitter is error-tolerant: not only does a mid-edit syntactically-broken file still yield a
    partial tree, but so does perfectly VALID modern TypeScript that the tree-sitter-typescript
    grammar can't fully model -- which sets ``has_error`` on good code. Treating ANY ``has_error`` as
    broken (the old ``lambda rf: rf.has_error``) meant such a file kept its STALE last-good subgraph
    on every incremental resync and never updated again (found on zod's 5k-line ``schemas.ts``: a new
    top-level function was silently never added). So refuse only a parse that recovered NOTHING usable
    -- otherwise emit the recovered symbols best-effort, exactly as a full ingest does, keeping
    incremental == full. This aligns TS with the other tree-sitter languages (C/Go/Rust/Java all emit
    ``has_error`` files). A total parse failure (no symbols recovered) still preserves last-good."""
    if not rf.has_error:
        return False
    # module_calls count as recovered content too: test files and entry points often have ONLY
    # module-scope code, and valid TS can still set has_error (e.g. Vitest's
    # `await importOriginal<typeof import('./x')>()`) -- without this, incremental kept such a
    # file's last-good subgraph while a full ingest emitted it (incremental != full, PR #854 review).
    return not (rf.functions or rf.classes or rf.interfaces or rf.type_aliases or rf.enums or rf.module_calls)


TS_SPEC = ScopedSpec(
    language="typescript",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    file_suffixes=tuple(_FILE_SUFFIXES),
    excluded_dir_names=frozenset(_EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    # CALLS_API (ADR 0006) is source-owned like a call: a file that drops a fetch() must diff its edge away.
    lateral_rels=_SYMBOL_REF_RELS + ("IMPORTS", "CALLS_API"),
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=("Class", "Interface", "Enum", "TypeAlias", "Function", "Method"),
    import_rel="IMPORTS",
    import_target_labels=("Module",),
    project_id=ids.project_id,
    scope_id_for_path=ids.module_id,
    scope_key_for_path=_scope_key,
    parse=parse_source,
    is_broken=_ts_is_broken,  # emit a `has_error` parse that recovered symbols (see _ts_is_broken)
    referenced_names=_ts_referenced_names,
    read_index=read_graph_index,
    resolve_incremental=resolution.resolve_incremental,
    project_node=_ts_project_node,
    displaced_caller_files=_ts_displaced_caller_files,
)


def incremental_ts_sync(writer, source, target_sha, changes, *, project_name, repo_uri, ref=None):
    """Thin wrapper over the shared engine used by the equivalence oracle (the git_sync routing
    goes through core.route_incremental → the same engine)."""
    return incremental_sync(writer, TS_SPEC, source, target_sha, changes,
                            project_name=project_name, repo_uri=repo_uri, ref=ref)
