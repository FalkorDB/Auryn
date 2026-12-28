"""C++ binding for the AUTHORED-SHARED incremental resync engine (core/incremental_scoped.py,
ADR 0005).

C++ is the structural union of C and Java (see resolution.py / schema.py), so its incremental spec is
too: from Java, a `Namespace` aggregation tier over types with methods/fields and an EXTENDS hierarchy;
from C, free `Function`s, file-scoped `Macro`s, and File->File `INCLUDES` + the extern:// call-placeholder
model. Almost every entity is program-global (keyed `cpp://<proj>/namespace/.../class.X/method.Y`, NOT under
a file), shared across the header that DECLARES it and the .cc that DEFINES it; the per-file ownership
handle is the `File-[:DEFINES|DECLARES]->entity` edge (added in resolution.py, uniform with C/Go/Java).

The one feature no other authored language has is OUT-OF-LINE method definitions: a method is declared in a
class body (a .h) but defined `Class::method(){..}` in a separate .cc. So a single method node is co-authored
by two different files. Both must be re-authored together on any resync, which the engine's two co-member
closures guarantee: `type_member_rels` (forward: a type's .h changes -> pull the method's .cc) and
`member_owner_rels` (reverse: the .cc changes -> pull the type's .h). With both, a method's complete
contributor set is always in the emit set, so it is never sparsely re-emitted -- no decl-only handling is
needed for methods (only for forward-declared TYPES and free-function PROTOTYPES, as in C).

Correctness (incremental == full recompute, node/edge-identical) is enforced by the language-agnostic gate
(tests/sync/test_delta_differential.py + test_delta_cross_repo.py)."""

from __future__ import annotations

from auryn.core.cpp_headers import HEADER_SUFFIX, is_cpp_header_blob
from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import (
    ChangeSet,
    ScopedSpec,
    incremental_sync_authored,
    resolution_ref_caller_files,
)
from auryn.ingestors.cpp import ids, resolution
from auryn.ingestors.cpp.file_parser import parse_source
from auryn.ingestors.cpp.plugin import EXCLUDED_DIR_NAMES as _EXCLUDED_DIR_NAMES
from auryn.ingestors.cpp.plugin import FILE_SUFFIXES as _FILE_SUFFIXES
from auryn.ingestors.cpp.schema import NODE_SCHEMAS

__all__ = ["ChangeSet", "CPP_SPEC", "read_cpp_index", "incremental_cpp_sync"]

# Edge classification for the engine (see core/incremental_scoped.read_authored_fingerprints):
#  - provenance (File->entity ownership handle): DEFINES (definitions) / DECLARES (header-only).
#  - lateral (source-owned): CALLS + DEPENDS_ON + EXTENDS + INCLUDES + DEFINED_IN (type->File, re-emitted
#    with its type).
#  - containment (target-owned): the structural spine.
#  - symbol-ref (reverse-dep closure): a change to a type/method/function affects its callers / subclasses
#    / dependents -> CALLS + DEPENDS_ON + EXTENDS.
_PROVENANCE_RELS = ("DEFINES", "DECLARES")
_LATERAL_RELS = ("CALLS", "DEPENDS_ON", "EXTENDS", "INCLUDES", "DEFINED_IN")
_CONTAINMENT_RELS = ("HAS_NAMESPACE", "HAS_SUBNAMESPACE", "HAS_FILE", "HAS_TYPE", "HAS_NESTED_TYPE",
                     "HAS_FUNCTION", "HAS_METHOD", "HAS_FIELD", "HAS_PARAMETER", "HAS_ENUM_MEMBER")
_SYMBOL_REF_RELS = ("CALLS", "DEPENDS_ON", "EXTENDS")
_TARGETABLE = ("Class", "Struct", "Union", "Enum", "Method", "Function")
_TYPE_LABEL_PRED = "(t:Class OR t:Struct OR t:Union OR t:Enum)"


def _scope_key(path: str) -> str:
    """A file's stable scope key = normalized path -- exactly what `File.path`/`file_id` use."""
    return path.replace("\\", "/").lstrip("./")


def _cpp_project_node(project_name, repo_uri, proj_id, target_sha, ref) -> GraphNode:
    return GraphNode("Project", {"id": proj_id},
                     {"name": project_name, "repo_uri": repo_uri, "commit_sha": target_sha, "ref": ref})


def _namespace_of(qualified_name: str | None, name: str) -> str:
    """The `::`-joined namespace of a qualified_name (`a::b::X` -> `a::b`), "" for global scope."""
    qn = qualified_name if qualified_name is not None else name
    return qn.rsplit("::", 1)[0] if "::" in qn else ""


def _cpp_referenced_names(rf) -> set[str]:
    """Simple names an emit file could resolve cross-file: call names, base names, and the identifiers
    in method/function/field/param/return type text. Only bounds the index seed; read_cpp_index seeds
    the whole non-emit index, so over-collecting is harmless."""
    names: set[str] = set()

    def add_type_text(txt):
        names.update(resolution._referenced_names(txt))

    for rt in rf.types:
        _collect_type_names(rt, names, add_type_text)
    for fn in rf.functions:
        add_type_text(fn.return_type)
        for p in fn.params:
            add_type_text(p.type)
        _add_call_names(fn.calls, names, add_type_text)
    for md in rf.member_defs:
        if md.owner_name:
            names.add(md.owner_name)
        add_type_text(md.return_type)
        for p in md.params:
            add_type_text(p.type)
        _add_call_names(md.calls, names, add_type_text)
    return {n for n in names if n}


def _add_call_names(calls, names: set[str], add_type_text) -> None:
    names.update(c.name for c in calls)
    names.update(c.scope for c in calls if c.scope)
    for c in calls:
        add_type_text(c.receiver_type)  # a local's declared type / a constructed type


def _collect_type_names(rt, names: set[str], add_type_text) -> None:
    for b in rt.bases:
        names.add(b.name)
    for m in rt.methods:
        add_type_text(m.return_type)
        for p in m.params:
            add_type_text(p.type)
        _add_call_names(m.calls, names, add_type_text)
    for f in rt.fields:
        add_type_text(f.type)
    for nested in rt.nested_types:
        _collect_type_names(nested, names, add_type_text)


def _cpp_defined_symbol_ids(raw, proj_id: str) -> list[tuple[str, str]]:
    """(node_id, label) of the program-global symbols this file defines, computed from the parse via the
    SAME id functions the emitter uses -- types, their in-class methods, and free functions. Drives the v2
    reverse-dep narrowing. OUT-OF-LINE method definitions (whose owner type is cross-file and so not
    resolvable from this file alone) are deliberately OMITTED: that only makes the narrowing more
    conservative (an out-of-line method reads as "removed", harmlessly re-resolving its callers and pulling
    its class's file -- which the member_owner closure pulls anyway), never less safe."""
    out: list[tuple[str, str]] = []
    entries: list = []
    for rt in raw.types:
        resolution._flatten(rt, "", proj_id, None, entries)
    for e in entries:
        out.append((e.type_id, e.kind))
        for m in e.raw_type.methods:
            out.append((ids.method_id(e.type_id, m.name, [p.type for p in m.params]), "Method"))
    for fn in raw.functions:
        out.append((resolution._make_func_rec(fn, proj_id).function_id, "Function"))
    return out


def _cpp_satisfied_linkage_keys(raws) -> set[str]:
    """The extern:// linkages the emit set's free-function definitions can satisfy: an untouched caller
    pointing at `extern://cpp/<qualified>` re-binds when an emit file defines that free function. Mirrors
    _emit_function's linkage_key exactly. (Methods carry no linkage_key; an untouched caller of a
    placeholder for a member of a class -- `extern://cpp/<Type>::m` -- that an emit file now defines is
    pulled by `_type_placeholder_caller_files` instead.)"""
    out: set[str] = set()
    for rf in raws:
        for fn in rf.functions:
            qualified = f"{fn.namespace}::{fn.name}" if fn.namespace else fn.name
            out.add(ids.extern_function_key(qualified))
    return out


def _file_range(proj_id: str) -> tuple[str, str]:
    """The id range `[lo, hi)` of every `File` of `proj_id` (`<proj>/file/...`). A symbol-id range can't
    bound the project: a global-namespace symbol is `<proj>.class.x`, and a range from `<proj>.` also
    holds a project whose name continues this one's with a dot (`app.copy` next to `app`). Every symbol
    of the project is owned (DEFINES/DECLARES) by one of these files, so anchor on them instead. The bound
    is the prefix's successor (`0` follows `/`), not `+ chr(0xFFFF)`, which a path such as `😀.hpp` passes."""
    return proj_id + "/file/", proj_id + "/file0"


def _cpp_displaced_emit_files(writer: GraphWriter, proj_id: str, raws, _removed_file_ids=()) -> set[str]:
    """Extra emit files a PARSE-DRIVEN lookup finds that the graph-provenance closures miss because the
    emit file is BRAND NEW (its own edges aren't in the graph yet, ADR 0005). The C++ out-of-line case: a
    new .cc with `Class::method(){..}` -- `_comember_owner_file_ids` can't pull `Class`'s file because it
    keys on the new .cc's not-yet-existing provenance. Pull the owner type's WHOLE contributor set: the
    file(s) that DEFINE/DECLARE the type AND the file(s) defining its OTHER methods. Pulling just the header
    is not enough -- re-authoring the type from its header alone would downgrade its other out-of-line
    methods (defined in .cc files not pulled) to declaration-only. This replicates what the co-member
    fixpoint does for an existing file; it must be explicit here because a brand-new .cc has no provenance
    to seed that fixpoint. Returns File ids; the engine parses + adds them to the emit set. A no-op for the
    common edit (no new out-of-line def). Every query is an id-index seek.

    KNOWN LIMITATION (documented, not handled): adding a BRAND-NEW file that re-defines a free function an
    existing file already defines can pick a different multiply-defined winner than a full recompute (the
    co-definer closure keys on the new file's absent provenance). This is an ODR violation in C++ (two
    external definitions of one free function don't link), so it is pathological; the normal multi-variant
    case where the colliding files already EXIST is handled by the graph co-definer closure + path-sorting."""
    flo, fhi = _file_range(proj_id)  # the types this project's files define or declare
    out: set[str] = _type_placeholder_caller_files(writer, proj_id, raws)
    out |= _rebinding_caller_files(writer, proj_id, raws, _removed_file_ids)
    owner_names = sorted({seg for raw in raws for md in raw.member_defs for seg in resolution._owner_segments(md) if seg})
    if owner_names:
        for (fid,) in ro_rows_chunked(
            writer,
            f"MATCH (f:File)-[:DEFINES|DECLARES]->(t) WHERE t.name IN $names AND {_TYPE_LABEL_PRED} "
            f"AND f.id >= $flo AND f.id < $fhi RETURN DISTINCT f.id",
            {"names": owner_names, "flo": flo, "fhi": fhi}, "names",
        ):
            out.add(str(fid))
        for (fid,) in ro_rows_chunked(
            writer,
            f"MATCH (f:File)-[:DEFINES]->(m:Method), (t)-[:HAS_METHOD]->(m) "
            f"WHERE t.name IN $names AND {_TYPE_LABEL_PRED} AND f.id >= $flo AND f.id < $fhi "
            f"RETURN DISTINCT f.id",
            {"names": owner_names, "flo": flo, "fhi": fhi}, "names",
        ):
            out.add(str(fid))
    # Co-DECLARER pull: for each TYPE the emit set defines, pull the file(s) that merely DECLARE it (a
    # `class X;` forward declaration in another header). DEFINED_IN (type->File) is a lateral multi-file
    # edge -- a type declared in a header AND defined in a .cc has one per file -- and the read-back claims
    # ALL of them once the type is owned. The co-DEFINER closure is DEFINES-keyed and so misses a pure
    # forward-declarer; without this, editing the DEFINER .cc re-emits only its own DEFINED_IN and
    # compute_delta drops the declarer's (and can strand the type's other members). A no-op unless the
    # emit set defines a type some other file forward-declares.
    # Pull each such type's WHOLE contributor set: its forward-declarer header(s) AND the file(s) defining
    # its out-of-line methods. Pulling only the declarer isn't enough -- re-authoring the type without its
    # method-definer .cc would merge the methods from their DECLARATION (decl param NAMES), while a full
    # recompute uses the DEFINITION's (so a param `batch` vs an unnamed `arg3` strands a Parameter node).
    type_ids = [sid for raw in raws for sid, lbl in _cpp_defined_symbol_ids(raw, proj_id)
                if lbl in ("Class", "Struct", "Union", "Enum")]
    if type_ids:
        out.update(str(fid) for (fid,) in ro_rows_chunked(
            writer, "MATCH (f:File)-[:DECLARES]->(t) WHERE t.id IN $ids RETURN DISTINCT f.id", {"ids": type_ids}, "ids"))
        out.update(str(fid) for (fid,) in ro_rows_chunked(
            writer,
            "MATCH (f:File)-[:DEFINES]->(m:Method)<-[:HAS_METHOD]-(t) WHERE t.id IN $ids RETURN DISTINCT f.id",
            {"ids": type_ids}, "ids"))
    return out


def _rebinding_caller_files(writer: GraphWriter, proj_id: str, raws, removed_file_ids=()) -> set[str]:
    """Files whose calls may bind differently though nothing they have an edge to was removed -- the cases the
    reverse-dep closure (edges into removed ids) and the import closure (direct includers) can't see. Every
    callable records, in its hidden resolution refs (core RESOLUTION_REFS), the project types its calls
    were resolved through (resolution.receiver_type_keys) -- with or without a CALLS edge -- and that is what
    these pulls key on:
      - an existing class GAINS a method (or a constructor, or an overload): an untouched `Foo f; f.m()` that
        bound nothing (Foo lacked m) or bound another overload now binds it. (A class's own methods are
        pulled by the co-member closure.)
      - a class LEAVES the project: an untouched `Foo f; f.never()` had no edge into Foo, yet a full resolve
        now names `extern://cpp/Foo::never`.
      - a NEW class shares its name with an existing one (`app::Thing` next to `::Thing`): a caller in `app`
        that bound `::Thing` now prefers the new one. Its parameter / field / base references to `::Thing`
        are DEPENDS_ON / EXTENDS edges, so those dependents are pulled too (a field's via its owner).
      - a NEW free function shares its name with an existing one (`app::helper` next to `::helper`): the
        existing one's callers re-pick; or with a placeholder (`extern://cpp/helper`): its callers bind it; or
        with a class whose constructor a `Widget(1)` bound for want of a function (`constructor_name_key`). A
        qualified definition whose owner is no class (`void app::f() {}`) counts as a new free function.
      - an existing function or method TAKES other arguments than before: a default value or a `...` was added to
        or removed from one of its declarations (often a header's, whose .cc is untouched). Its id is the same,
        yet it may win or lose calls to any overload, so it counts as new, a class with such a method as grown.
      - the last free function a call named but didn't fit goes (`misfit_name_key`): the call names a placeholder.
      - a NEW class takes over a call that named no class of its name: a `Q::f()` bound to namespace Q's
        function, a vexing-parse `Widget w(Q);` read as a construction (`type_name_key`).
    Each refs lookup (core `resolution_ref_caller_files`) runs only when the emit set adds or drops such a symbol."""
    flo, fhi = _file_range(proj_id)  # this project's symbols are the ones its files define or declare
    methods_by_type: dict[str, set[str]] = {}
    type_names: dict[str, str] = {}
    function_names: dict[str, str] = {}
    takes: dict[str, tuple] = {}  # callable id -> the arguments it takes, by the set's declarations
    set_fids = sorted({ids.file_id(proj_id, raw.path) for raw in raws} | {str(f) for f in removed_file_ids})

    def note_takes(callable_id: str, arg_range) -> None:
        takes[callable_id] = resolution.widest(takes.get(callable_id), arg_range)

    owner_index: dict[str, list] = {}  # the emit set's classes + every surviving one an out-of-line def may name
    for raw in raws:
        entries: list = []
        for rt in raw.types:
            resolution._flatten(rt, "", proj_id, None, entries)
        for e in entries:
            type_names[e.type_id] = e.name
            owner_index.setdefault(e.name, []).append(e)
            methods = methods_by_type.setdefault(e.type_id, set())
            for m in e.raw_type.methods:
                mid = ids.method_id(e.type_id, m.name, [p.type for p in m.params])
                methods.add(mid)
                note_takes(mid, m.takes)
        for fn in raw.functions:
            fnid = resolution._make_func_rec(fn, proj_id).function_id
            function_names[fnid] = fn.name
            note_takes(fnid, fn.takes)
    # Out-of-line definitions, classified exactly as resolution does (`resolution.owner_type`): a method of the
    # class its WHOLE owner scope names -- it may be new (`Foo::later()` added in a .cc: Foo GROWS) -- or, when
    # that scope is a namespace (`void app::Widget2(int) {}`), a free function. Classes only the emit set or
    # removed files held are gone from the graph's side: the emit set's parse stands in for them.
    owner_names = sorted({seg for raw in raws for md in raw.member_defs for seg in resolution._owner_segments(md)})
    if owner_names:
        set_fid_set = set(set_fids)
        rows = ro_rows_chunked(
            writer,
            f"MATCH (f:File)-[:DEFINES|DECLARES]->(t) WHERE t.name IN $names AND {_TYPE_LABEL_PRED} "
            f"AND f.id >= $flo AND f.id < $fhi "
            f"RETURN DISTINCT t.id, {semantic_label('t')}, t.name, t.qualified_name, f.id",
            {"names": owner_names, "flo": flo, "fhi": fhi}, "names",
        )
        # `NOT f.id IN $fids` can't be chunked: filter here, then DISTINCT over the type columns
        for tid, label, tname, qn in dict.fromkeys(tuple(r[:4]) for r in rows if str(r[4]) not in set_fid_set):
            if str(tid) not in type_names:
                owner_index.setdefault(str(tname), []).append(
                    resolution._TypeStub(str(tid), str(label), str(tname), _namespace_of(qn, str(tname))))
    # ...and a namespace-qualified one lives in its namespace only while the project declares it: the namespaces
    # the surviving files declare, plus the emit set's own.
    emit_ns = resolution.namespace_ids(raws, proj_id)
    # namespace id -> declared by a file outside the set: it has more declaring files than the set has. (No
    # per-row `f.id IN $fids` over every namespace definition: that list can't be chunked inside an aggregate.)
    set_ns_files: dict[str, set[str]] = {}
    for nid, fid in ro_rows_chunked(
            writer, "MATCH (f:File)-[:DEFINES]->(n:Namespace) WHERE f.id IN $fids RETURN DISTINCT n.id, f.id",
            {"fids": set_fids}, "fids"):
        set_ns_files.setdefault(str(nid), set()).add(str(fid))
    graph_ns: dict[str, bool] = {
        str(nid): int(total) > len(set_ns_files.get(str(nid), ()))
        for nid, total in writer.ro_query(
            "MATCH (f:File)-[:DEFINES]->(n:Namespace) WHERE f.id >= $flo AND f.id < $fhi "
            "RETURN n.id, count(DISTINCT f.id)", {"flo": flo, "fhi": fhi}).result_set}
    known_ns = emit_ns | {n for n, outside in graph_ns.items() if outside}
    for raw in raws:
        for md in raw.member_defs:
            owner = resolution.owner_type(md, owner_index)
            if owner is not None:
                mid = ids.method_id(owner.type_id, md.name, [p.type for p in md.params])
                methods_by_type.setdefault(owner.type_id, set()).add(mid)
                note_takes(mid, md.takes)
            else:
                fn = resolution.owner_function(md, owner_index, proj_id, known_ns)[0]
                fnid = resolution._make_func_rec(fn, proj_id).function_id
                function_names[fnid] = fn.name
                note_takes(fnid, fn.takes)
    wanted = sorted(set(type_names) | set(methods_by_type) | set(function_names)
                    | {m for ms in methods_by_type.values() for m in ms})
    existing = {str(nid) for (nid,) in ro_rows_chunked(
        writer, f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids RETURN n.id", {"ids": wanted}, "ids")}

    changed = _callables_taking_other_arguments(writer, takes, set(set_fids))
    grown = {t for t, ms in methods_by_type.items() if t in existing and (ms - existing or ms & changed)}

    # Types the emit set's files (or the removed files) held that no longer exist anywhere: gone from the parse
    # and from every file outside the set.
    gone = {str(tid) for (tid,) in ro_rows_chunked(
        writer,
        f"MATCH (f:File)-[:DEFINES|DECLARES]->(t) WHERE f.id IN $fids AND {_TYPE_LABEL_PRED} RETURN DISTINCT t.id",
        {"fids": set_fids}, "fids")}
    gone -= set(type_names)
    if gone:
        in_set = set(set_fids)
        kept = {str(tid) for tid, fid in ro_rows_chunked(
            writer,
            f"MATCH (f:File)-[:DEFINES|DECLARES]->(t) WHERE t.id IN $tids AND {_TYPE_LABEL_PRED} "
            "RETURN DISTINCT t.id, f.id", {"tids": sorted(gone)}, "tids")
            if str(fid) not in in_set}  # `NOT f.id IN $fids` can't be chunked: filter here
        gone -= kept

    out = resolution_ref_caller_files(writer, proj_id, keys=grown | gone)
    # A namespace the set declares (or declared) may appear or go: an untouched `void ns::f() {}` that named it
    # moves into or out of it (resolution.owner_function).
    out |= resolution_ref_caller_files(writer, proj_id, keys={
        resolution.owner_namespace_key(n) for n in emit_ns | {n for n, outside in graph_ns.items() if not outside}})

    new_types = sorted(t for t in type_names if t not in existing)
    if new_types:
        rivals = sorted({str(tid) for (tid,) in ro_rows_chunked(
            writer,
            f"MATCH (f:File)-[:DEFINES|DECLARES]->(t) WHERE t.name IN $names AND {_TYPE_LABEL_PRED} "
            f"AND f.id >= $flo AND f.id < $fhi RETURN DISTINCT t.id",
            {"names": sorted({type_names[t] for t in new_types}), "flo": flo, "fhi": fhi}, "names")}
            - set(new_types))  # `NOT t.id IN $new` can't be chunked: filter here
        # ...and a class whose arrival rebinds a call that named no class of its name: a `Q::f()` bound to
        # namespace Q's function, a vexing-parse construction whose argument it is (resolution.type_name_key)
        out |= resolution_ref_caller_files(
            writer, proj_id, keys={resolution.type_name_key(type_names[t]) for t in new_types})
        if rivals:
            out |= resolution_ref_caller_files(writer, proj_id, keys=rivals)
            for q in ("MATCH (x)-[:DEPENDS_ON|EXTENDS]->(t) MATCH (f:File)-[:DEFINES|DECLARES]->(x) RETURN DISTINCT f.id",
                      "MATCH (o)-[:HAS_FIELD]->(x)-[:DEPENDS_ON]->(t) MATCH (f:File)-[:DEFINES|DECLARES]->(o) "
                      "RETURN DISTINCT f.id"):
                out.update(str(fid) for (fid,) in ro_rows_chunked(
                    writer, f"MATCH (t:{SHARED_NODE_LABEL}) WHERE t.id IN $ids " + q, {"ids": rivals}, "ids"))

    new_set = {f for f in function_names if f not in existing}
    fn_names = sorted({function_names[f] for f in function_names if f in new_set or f in changed})
    gone_names = {str(name) for gid, name in ro_rows_chunked(
        writer, "MATCH (f:File)-[:DEFINES|DECLARES]->(g:Function) WHERE f.id IN $fids RETURN DISTINCT g.id, g.name",
        {"fids": set_fids}, "fids") if str(gid) not in function_names}
    out |= resolution_ref_caller_files(
        writer, proj_id, keys={resolution.misfit_name_key(n) for n in gone_names | set(fn_names)}
        # ...and a `Foo(..)` that bound a project constructor only because no function named Foo took it: a full
        # resolve now prefers the function (the class itself didn't change, so nothing else revisits it).
        | {resolution.constructor_name_key(n) for n in fn_names})
    if fn_names:
        out.update(str(fid) for gid, fid in ro_rows_chunked(
            writer,
            "MATCH (gf:File)-[:DEFINES|DECLARES]->(g:Function) WHERE g.name IN $names AND gf.id >= $flo "
            "AND gf.id < $fhi MATCH (x)-[:CALLS]->(g) MATCH (f:File)-[:DEFINES|DECLARES]->(x) RETURN DISTINCT g.id, f.id",
            {"names": fn_names, "flo": flo, "fhi": fhi}, "names",
        ) if str(gid) not in new_set)  # `NOT g.id IN $new` can't be chunked: filter here
        # A free call binds a project function by NAME, whatever namespace it is in, so the first `app::helper`
        # takes over a bare `helper()` placeholder (`extern://cpp/helper`) and an `x::helper()` one -- keys
        # `satisfied_linkage_keys` (the exact `app::helper`) can't name. Pull every same-named placeholder's
        # callers; a member placeholder of that name (`std::string::size`) is over-pulled, harmlessly.
        plo = ids.extern_function_key("")
        out.update(str(fid) for (fid,) in ro_rows_chunked(
            writer,
            "MATCH (p:Function) WHERE p.id >= $plo AND p.id < $phi AND p.resolved = false AND p.name IN $names "
            "MATCH (x)-[:CALLS]->(p) MATCH (f:File)-[:DEFINES|DECLARES]->(x) RETURN DISTINCT f.id",
            {"plo": plo, "phi": plo + chr(0xFFFF), "names": fn_names}, "names",
        ))
    return out


def _callables_taking_other_arguments(writer: GraphWriter, takes: dict[str, tuple], set_fids: set[str]) -> set[str]:
    """The callables already in the graph that take other arguments now that the emit set's declarations (`takes`)
    replace those the graph holds for its files (`set_fids`)."""
    before: dict[str, tuple] = {}
    after = dict(takes)
    for cid, fid, fewest, most in ro_rows_chunked(
            writer, f"MATCH (c:{SHARED_NODE_LABEL}) WHERE c.id IN $ids MATCH (f:File)-[r:DEFINES|DECLARES]->(c) "
            "WHERE r.resolution IS NULL RETURN c.id, f.id, r._min_args, r._max_args", {"ids": sorted(takes)}, "ids"):
        cid, was = str(cid), (fewest, most)  # (neither, on an edge from before they were stored: ANY_ARGS)
        before[cid] = resolution.widest(before.get(cid), was)
        if str(fid) not in set_fids:
            after[cid] = resolution.widest(after[cid], was)
    return {cid for cid, was in before.items() if was != after[cid]}


def _type_placeholder_keys(raw, proj_id: str) -> dict[str, set[str]]:
    """`extern://cpp/<q>` for every way a call could have NAMED a class this file defines while it was
    not a project type: each qualification `resolution._project_type` would bind to it -- the trailing
    segments of its namespace + enclosing-class path (`Foo`, `Outer::Foo`, `detail::Outer::Foo`, ...).
    A member placeholder is `<key>::<member>`; `<key>` itself is a `Foo(..)` call, which an
    `auto x = Foo(..)` local's calls are typed by once `Foo` is a project class. Keyed by type id."""
    out: dict[str, set[str]] = {}
    entries: list = []
    for rt in raw.types:
        resolution._flatten(rt, "", proj_id, None, entries)
    by_id = {e.type_id: e for e in entries}
    for e in entries:
        path, cur = [e.name], e
        while cur.parent_type_id and cur.parent_type_id in by_id:
            cur = by_id[cur.parent_type_id]
            path.insert(0, cur.name)
        path = [p for p in e.namespace.split("::") if p] + path
        out.setdefault(e.type_id, set()).update(
            ids.extern_function_key("::".join(path[-k:])) for k in range(1, len(path) + 1))
    return out


def _type_placeholder_caller_files(writer: GraphWriter, proj_id: str, raws) -> set[str]:
    """Files whose calls point at a placeholder for a MEMBER of a class the emit set defines --
    `extern://cpp/Foo::m`, `extern://cpp/Foo::Foo` -- recorded while `Foo` wasn't a project type (a
    `Foo f; f.m()`, `Foo f(..)`, `Foo::create()` naming a class outside the project). Now that `Foo` is
    in the project, a full resolve binds such a call to `Foo`'s method, or to nothing when `Foo` lacks
    it; either way the untouched caller must re-resolve. Keyed by the class's NAME, not one linkage
    key: the call named it as written, which may be any qualification resolution accepts (see
    `_type_placeholder_keys`). Only for a class NEW to the graph: one already in it was a project type
    when its callers were resolved (their calls bound it, or recorded it in their resolution refs -- see
    `_rebinding_caller_files`),
    so looking again would pull every such caller on every sync. An id-range index seek per spelling.
    Placeholders are shared across repos, so a caller may be another project's file: the engine keeps
    only this project's (as for `_placeholder_caller_files`)."""
    by_type: dict[str, set[str]] = {}
    for raw in raws:
        for tid, ks in _type_placeholder_keys(raw, proj_id).items():
            by_type.setdefault(tid, set()).update(ks)
    for (tid,) in ro_rows_chunked(writer, f"MATCH (t:{SHARED_NODE_LABEL}) WHERE t.id IN $ids RETURN t.id",
                                  {"ids": sorted(by_type)}, "ids"):
        by_type.pop(str(tid), None)
    keys = sorted({k for ks in by_type.values() for k in ks})
    if not keys:
        return set()
    ranges = [[k + "::", k + "::" + chr(0xFFFF)] for k in keys]
    # Two plain queries, not one: FalkorDB plans `UNWIND .. MATCH (p) WHERE p.id >= r[0] .. MATCH (x)-->(p)`
    # as a label scan that drops the UNWIND (no rows), while the bare UNWIND + range keeps its index scan.
    placeholder_ids: set[str] = set(keys)  # the `Foo(..)` placeholders, matched exactly below
    for i in range(0, len(ranges), 500):
        placeholder_ids.update(str(pid) for (pid,) in writer.ro_query(
            "UNWIND $ranges AS r MATCH (p:Function) WHERE p.id >= r[0] AND p.id < r[1] AND p.resolved = false "
            "RETURN p.id", {"ranges": ranges[i:i + 500]}).result_set)
    return {str(fid) for (fid,) in ro_rows_chunked(  # anchored on the placeholder ids (a File-range anchor scans the project)
        writer,
        "MATCH (p:Function) WHERE p.id IN $ids MATCH (x)-[:CALLS]->(p) MATCH (f:File)-[:DEFINES|DECLARES]->(x) "
        "RETURN DISTINCT f.id", {"ids": sorted(placeholder_ids)}, "ids")}


def _distinct_rows(rows) -> list:
    """`rows` deduped in first-seen order: DISTINCT over a chunked read only holds within a slice."""
    return list(dict.fromkeys(tuple(row) for row in rows))


def read_cpp_index(writer: GraphWriter, proj_id: str, exclude_keys: set[str], names: set[str]) -> resolution.CppGraphIndex:
    """Reconstruct C++'s resolution tables from the graph for every file EXCEPT `exclude_keys` (the emit +
    removed set), so `resolve_incremental` resolves an emit file's cross-file EXTENDS/DEPENDS_ON/CALLS/
    #include against the surviving project without re-parsing it. Every query is an id-index seek."""
    idx = resolution.CppGraphIndex()
    lo, hi = proj_id + "/", proj_id + "/" + chr(0xFFFF)
    exclude_file_ids = {ids.file_id(proj_id, k) for k in exclude_keys}

    # Surviving files' normalized full path -> File id, for #include resolution. NO basename collapse here:
    # a basename shared by a surviving file and an emit file must be judged ambiguous over the UNION, so
    # resolve_incremental collapses basenames over seed+emit together (see resolution._collapse_basenames).
    full: dict[str, str] = {}
    seed_file_ids: list[str] = []
    for fid, path in writer.ro_query(
        "MATCH (f:File) WHERE f.id >= $lo AND f.id < $hi RETURN f.id, f.path", {"lo": lo, "hi": hi}
    ).result_set:
        if str(fid) in exclude_file_ids:
            continue
        seed_file_ids.append(str(fid))
        full[resolution._norm(str(path))] = str(fid)
    idx.include_fullpaths = full

    if not seed_file_ids:
        return idx

    # Type stubs (name -> [_TypeStub]) for EXTENDS/DEPENDS_ON/call-receiver resolution.
    # DISTINCT over a chunked read only holds within a slice: _distinct_rows dedupes across them.
    for tid, label, tname, qn in _distinct_rows(ro_rows_chunked(
        writer,
        f"MATCH (file:File)-[:DEFINES|DECLARES]->(t) WHERE file.id IN $fids AND {_TYPE_LABEL_PRED} "
        f"RETURN DISTINCT t.id, {semantic_label('t')}, t.name, t.qualified_name", {"fids": seed_file_ids}, "fids",
    )):
        tname = str(tname)
        idx.type_index.setdefault(tname, []).append(
            resolution._TypeStub(str(tid), str(label), tname, _namespace_of(qn, tname)))

    # Method entries (name -> [_MethodIndexEntry], incl constructors) for CALLS / `new X()` resolution.
    for mname, owner_id, mid, kind, owner_qn, fewest, most in _distinct_rows(ro_rows_chunked(
        writer,
        "MATCH (file:File)-[r:DEFINES|DECLARES]->(m:Method), (t)-[:HAS_METHOD]->(m) "
        "WHERE file.id IN $fids "
        "RETURN DISTINCT m.name, t.id, m.id, m.kind, t.qualified_name, r._min_args, r._max_args",
        {"fids": seed_file_ids}, "fids",
    )):
        idx.method_index.setdefault(str(mname), []).append(
            resolution._MethodIndexEntry(str(owner_id), str(mid), str(kind), _namespace_of(owner_qn, "")))
        idx.takes[str(mid)] = resolution.widest(idx.takes.get(str(mid)), (fewest, most))

    # Free-function stubs (name -> [_FuncStub]) for free-function CALLS resolution.
    for fname, fnid, qn, fewest, most, folded in _distinct_rows(ro_rows_chunked(
        writer,
        "MATCH (file:File)-[r:DEFINES|DECLARES]->(fn:Function) WHERE file.id IN $fids "
        "RETURN DISTINCT fn.name, fn.id, fn.qualified_name, r._min_args, r._max_args, r.resolution IS NOT NULL",
        {"fids": seed_file_ids}, "fids",
    )):
        fname = str(fname)
        idx.function_index.setdefault(fname, []).append(
            resolution._FuncStub(str(fnid), _namespace_of(qn, fname), (fewest, most) if folded else None))
        if not folded:  # (core.linkage._absorb: the linker moved a declaration's edge here)
            idx.takes[str(fnid)] = resolution.widest(idx.takes.get(str(fnid)), (fewest, most))

    # ids DEFINED (not merely declared) by a surviving file: a forward-decl / prototype in the emit set
    # for one of these emits only its DECLARES provenance, never a sparse node (ADR 0005 ownership).
    idx.namespace_ids = frozenset(str(n) for (n,) in ro_rows_chunked(
        writer, "MATCH (f:File)-[:DEFINES]->(n:Namespace) WHERE f.id IN $fids RETURN DISTINCT n.id",
        {"fids": seed_file_ids}, "fids"))
    idx.defined_type_ids = frozenset(
        str(tid) for (tid,) in ro_rows_chunked(
            writer,
            f"MATCH (file:File)-[:DEFINES]->(t) WHERE file.id IN $fids AND {_TYPE_LABEL_PRED} RETURN DISTINCT t.id",
            {"fids": seed_file_ids}, "fids"))
    idx.defined_function_ids = frozenset(
        str(fnid) for (fnid,) in ro_rows_chunked(
            writer,
            "MATCH (file:File)-[:DEFINES]->(fn:Function) WHERE file.id IN $fids RETURN DISTINCT fn.id",
            {"fids": seed_file_ids}, "fids"))
    return idx


def _cpp_claims_path(path: str, read_blob) -> bool:
    """C++ owns `.cpp/.cc/.hpp/...` always, and a `.h` ONLY if its content is C++ (header routing, see
    core.cpp_headers). Mirrors the full-ingest walk in git_sync (which claims a C++-content `.h`) and C's
    inverse disown, so a header's owner is identical on a full ingest and an incremental resync -- and,
    because `.h` is in CPP_SPEC.file_suffixes below, the incremental diff actually SEES a changed C++ `.h`
    (without this glue the C++ incremental resync would never re-ingest an edited class header)."""
    if path.endswith(HEADER_SUFFIX):  # ".h" -- ambiguous C/C++; C++ claims only the C++-content ones
        return is_cpp_header_blob(read_blob())
    return True


CPP_SPEC = ScopedSpec(
    language="cpp",
    node_schemas=tuple(NODE_SCHEMAS),
    node_labels=tuple(s.label for s in NODE_SCHEMAS),
    # `.h` is added so the incremental diff detects a changed C++-content header (header routing sends it
    # to C++); `claims_path` then keeps only the C++-content `.h` (a C-content `.h` is disowned, exactly
    # as the full walk + the C ingestor's inverse do), so full-ingest and delta agree on ownership.
    file_suffixes=tuple(_FILE_SUFFIXES) + (HEADER_SUFFIX,),
    claims_path=_cpp_claims_path,
    excluded_dir_names=frozenset(_EXCLUDED_DIR_NAMES),
    symbol_ref_rels=_SYMBOL_REF_RELS,
    lateral_rels=_LATERAL_RELS,
    containment_rels=_CONTAINMENT_RELS,
    targetable_labels=_TARGETABLE,
    import_rel="INCLUDES",
    import_target_labels=("File",),
    project_id=ids.project_id,
    scope_id_for_path=ids.file_id,
    scope_key_for_path=_scope_key,
    parse=parse_source,
    # tree-sitter-cpp recovers from errors (best-effort partial), identical in both engines (matches C).
    is_broken=lambda rf: False,
    referenced_names=_cpp_referenced_names,
    read_index=read_cpp_index,
    resolve_incremental=resolution.resolve_incremental,
    project_node=_cpp_project_node,
    satisfied_linkage_keys=_cpp_satisfied_linkage_keys,
    # A BRAND-NEW .cc defining an existing class's method (or redefining an existing free function) has no
    # graph provenance yet, so the graph-keyed co-member/co-definer closures miss it; this parse-driven
    # hook pulls the owner type's file + any existing co-definer so the out-of-line method merges and a
    # multiply-defined symbol reduces to the same winner as a full recompute (PR #18 review).
    displaced_caller_files=_cpp_displaced_emit_files,
    provenance_rels=_PROVENANCE_RELS,
    definition_rels=("DEFINES",),  # a header DECLARES; the .cc / class-body DEFINES the data
    linkable_labels=("Function",),  # only free functions carry a cross-repo linkage_key (ADR 0004)
    defined_symbol_ids=_cpp_defined_symbol_ids,
    # Out-of-line method defs live in a .cc apart from the class body in a .h -> a method is co-authored by
    # two files. Pull BOTH together on any resync: type_member_rels (type's .h changes -> pull method .cc)
    # and member_owner_rels (the .cc changes -> pull the type's .h). Together a method is always re-authored
    # by its complete contributor set, so it is never sparsely re-emitted.
    type_member_rels=("HAS_METHOD",),
    member_owner_rels=("HAS_METHOD",),
    # Namespaces are an aggregation tier (like Java's Package/Module): id-derived props, co-declared by
    # every file beneath them -> refcount-GC'd, excluded from the co-definer winner closure.
    aggregation_labels=("Namespace",),
)


def incremental_cpp_sync(writer, source, target_sha, changes, *, project_name, repo_uri, ref=None):
    """Thin wrapper over the shared authored-shared engine (git_sync routes through the same one)."""
    return incremental_sync_authored(writer, CPP_SPEC, source, target_sha, changes,
                                     project_name=project_name, repo_uri=repo_uri, ref=ref)
