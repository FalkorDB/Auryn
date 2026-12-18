"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file decisions a single file can't -- resolving each call to a project proc or an
external command, and each `source` to a project file or an external one.

Name-based only, so every resolved CALLS/IMPORTS edge is stamped `resolution="name"`. A Tcl proc
is callable from any file that has sourced its definition, so a call resolves by name across the
whole project: first in the namespace the call runs in (`helper` inside `ns` -> `ns::helper`),
then by its name, then by its last segment (`helper`, called from inside `namespace eval ns`).
Unresolved-but-nameable references become upgradable placeholder nodes (ADR 0004), stamped
`resolution="external"`: a command that is no project proc -> `extern://tcl/<name>`; a `source`d
path that is no project file -> `extern://tcl/file/<path>`. A call to one of Tcl's own commands
gets an edge only to a project proc that replaces it by that exact name, else none.

Calls from a file's top-level code come from its File node: in a Tcl test suite that's where the
tests are, so the test file reaches the helpers they run."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.tcl import ids
from auryn.ingestors.tcl.file_parser import BUILTIN_COMMANDS
from auryn.ingestors.tcl.raw_model import RawFile

# Cap on call-site lines stored per CALLS edge (as the Python ingestor caps them).
_MAX_CALL_LINES = 20


@dataclass
class GraphIndex:
    """The symbol table reconstructable from the graph for every file NOT being re-emitted -- the
    project's other functions keyed by bare name (CALLS resolution) and every other file's
    (normalized path, id) (source/IMPORTS resolution). Seeds `resolve_incremental` so an
    incremental resync can emit only the changed+affected files while still resolving their
    cross-file references identically to a full recompute. See core/incremental_scoped.py and
    ADR 0002; correctness is enforced by tests/ingestors/tcl/test_tcl_incremental.py."""

    func_ids_by_name: dict[str, list[str]] = field(default_factory=dict)  # bare name -> [Function id]
    files_by_norm: list[tuple[str, str]] = field(default_factory=list)    # (normalized path, File id)


def resolve(raw_files: list[RawFile], project_id: str) -> Iterator[GraphNode | GraphEdge]:
    """Full-recompute resolution: every project file is present, so the symbol tables are built
    entirely from `raw_files` (no seed)."""
    yield from _resolve(raw_files, project_id, seed=None)


def resolve_incremental(
    emit_files: list[RawFile], project_id: str, seed: GraphIndex
) -> list[GraphNode | GraphEdge]:
    """Resolve+emit ONLY `emit_files` (the changed+affected set), binding their references against
    a symbol table = these files' own symbols merged over `seed` (every OTHER file's symbols, read
    back from the graph). Output is identical to `resolve`'s for these files -- verified by the
    equivalence oracle (tests/ingestors/tcl/test_tcl_incremental.py)."""
    return list(_resolve(emit_files, project_id, seed))


def _resolve(
    raw_files: list[RawFile], project_id: str, seed: GraphIndex | None
) -> Iterator[GraphNode | GraphEdge]:
    # -- files ------------------------------------------------------------------------------
    # `files_by_norm` is the SOURCE-resolution table (emit files + every seeded file); nodes/edges
    # are emitted for the emit files only. On a full recompute `seed` is None and this is just the
    # full project.
    file_ids: dict[str, str] = {}
    files_by_norm: list[tuple[str, str]] = list(seed.files_by_norm) if seed else []
    for rf in raw_files:
        fid = ids.file_id(project_id, rf.path)
        file_ids[rf.path] = fid
        norm = _norm(rf.path)
        files_by_norm.append((norm, fid))
        yield GraphNode("File", {"id": fid}, {"name": _basename(rf.path), "path": norm})
        yield GraphEdge("HAS_FILE", "Project", {"id": project_id}, "File", {"id": fid})

    # -- index functions (global by bare name across the project) ---------------------------
    # func_ids_by_name is the CALLS-resolution table: the emit files' functions merged over the
    # seed's (other files' functions). sorted()[0] at each call site therefore picks the same
    # project-wide winner the full recompute would.
    func_id_by: dict[tuple[str, str], str] = {}  # (file path, name) -> function id (emit files only)
    func_ids_by_name: dict[str, list[str]] = defaultdict(list)  # name -> [function id]
    if seed:
        for name, fids in seed.func_ids_by_name.items():
            func_ids_by_name[name].extend(fids)
    for rf in raw_files:
        for fn in rf.functions:
            fid = ids.function_id(file_ids[rf.path], fn.name)
            func_id_by[(rf.path, fn.name)] = fid
            func_ids_by_name[fn.name].append(fid)
            if "::" in fn.name:  # also callable by its last segment, from inside its namespace
                func_ids_by_name[_tail(fn.name)].append(fid)

    # -- pass 1: function nodes + containment (landing nodes for pass 2) --------------------
    for rf in raw_files:
        for fn in rf.functions:
            fid = func_id_by[(rf.path, fn.name)]
            yield GraphNode("Function", {"id": fid}, {
                "name": fn.name,
                "kind": "FUNCTION",
                "source": fn.source,
                "doc": fn.doc,
                "line_start": fn.line_start,
                "line_end": fn.line_end,
                # ADR 0004: a proc is called by its qualified name from wherever its file is sourced.
                "linkage_key": ids.extern_function_key(fn.name),
            })
            yield GraphEdge("HAS_FUNCTION", "File", {"id": file_ids[rf.path]}, "Function", {"id": fid})

    # -- pass 2: CALLS + IMPORTS ------------------------------------------------------------
    emitted_externs: set[str] = set()  # placeholder ids emitted this pass (dedup, ADR 0004)

    for rf in raw_files:
        # One CALLS edge per (caller, target), carrying the line of every call site that reached it.
        # Keyed by caller id across the file: a function redefined in the same file shares one id, so its
        # definitions' sites must land on one edge (the writer's `SET r += props` would keep only the last).
        edges_by_caller: dict[str, dict[str, GraphEdge]] = {}
        callers = [(func_id_by[(rf.path, fn.name)], "Function", fn.calls) for fn in rf.functions]
        callers.append((file_ids[rf.path], "File", rf.calls))  # the file's own top-level code
        own_ids = {func_id_by[(rf.path, fn.name)] for fn in rf.functions}
        for from_id, from_label, calls in callers:
            edges = edges_by_caller.setdefault(from_id, {})
            for call in calls:
                targets = _targets(call, func_ids_by_name)
                if targets is None:  # a Tcl built-in no project proc replaces
                    continue
                if targets:  # resolved to a project function (bare-name, project-wide)
                    # A name several files define resolves at run time to whichever was sourced
                    # last: the caller's own file's when it has one, else any of them -- an edge to
                    # each, so a change to any definition reaches this caller.
                    own = [t for t in targets if t in own_ids]
                    for target_id in own or targets:
                        if target_id == from_id:
                            continue
                        if target_id in edges:
                            edges[target_id].properties["lines"].extend(call.lines)
                            continue
                        edges[target_id] = GraphEdge(
                            "CALLS", from_label, {"id": from_id}, "Function", {"id": target_id},
                            {"resolution": "name", "lines": list(call.lines)})
                    continue
                # external command -> upgradable placeholder Function (ADR 0004).
                eid = ids.extern_function_key(call.name)
                if eid in edges:
                    edges[eid].properties["lines"].extend(call.lines)
                    continue
                if eid not in emitted_externs:
                    emitted_externs.add(eid)
                    yield GraphNode("Function", {"id": eid}, {
                        "name": call.name, "qualified_name": call.name, "resolved": False,
                        "origin": "external", "linkage_key": eid,
                    })
                edges[eid] = GraphEdge("CALLS", from_label, {"id": from_id}, "Function", {"id": eid},
                                       {"resolution": "external", "lines": list(call.lines)})
        for edges in edges_by_caller.values():
            for edge in edges.values():
                edge.properties["lines"] = sorted(set(edge.properties["lines"]))[:_MAX_CALL_LINES]
                yield edge

    # -- source / . includes -> IMPORTS -----------------------------------------------------
    for rf in raw_files:
        from_file = file_ids[rf.path]
        emitted_imports: set[str] = set()
        for src in rf.sources:
            if src.is_dynamic:
                continue  # a `$DIR/lib.sh` path can't be resolved statically -> skip
            target = _resolve_source(src.path, files_by_norm)
            if target is not None:  # resolves to a project file
                if target == from_file or target in emitted_imports:
                    continue
                emitted_imports.add(target)
                yield GraphEdge("IMPORTS", "File", {"id": from_file}, "File", {"id": target},
                                {"resolution": "name"})
                continue
            # external / unresolvable file -> placeholder File (ADR 0004 shape; not a linkable
            # callable, so it carries no linkage_key and is skipped by reconciliation).
            eid = ids.extern_file_key(src.path)
            if eid in emitted_imports:
                continue
            emitted_imports.add(eid)
            if eid not in emitted_externs:
                emitted_externs.add(eid)
                yield GraphNode("File", {"id": eid}, {
                    "name": _basename(src.path), "path": src.path, "resolved": False,
                    "origin": "external",
                })
            yield GraphEdge("IMPORTS", "File", {"id": from_file}, "File", {"id": eid},
                            {"resolution": "external"})


def _targets(call, func_ids_by_name: dict[str, list[str]]) -> list[str] | None:
    """The project procs a call can reach (sorted), [] for an external command, None for a Tcl
    built-in. The namespace the call runs in comes first: inside `ns`, `helper` is `ns::helper`
    when that exists, wherever the global `helper` is defined."""
    if call.namespace:
        qualified = func_ids_by_name.get(f"{call.namespace}::{call.name}")
        if qualified:
            return sorted(qualified)
    if call.name in BUILTIN_COMMANDS:
        # only a proc of that exact name replaces a built-in (not one that merely ends `::set`)
        exact = ids.function_id("", call.name)
        return sorted(t for t in func_ids_by_name.get(call.name, []) if t.endswith(exact)) or None
    return sorted(func_ids_by_name.get(call.name, [])) or sorted(func_ids_by_name.get(_tail(call.name), []))


# -- source path resolution ----------------------------------------------------------------

def _resolve_source(raw_path: str, files_by_norm: list[tuple[str, str]]) -> str | None:
    """Best-effort match of a `source`d path to a project file id, or None. Tcl source paths are
    relative to the caller's cwd/script dir (ambiguous statically), so we match by exact normalized
    path, then by path suffix, then by basename -- taking the deterministic first candidate."""
    target = _norm(raw_path)
    if not target:
        return None
    exact = sorted(fid for (norm, fid) in files_by_norm if norm == target)
    if exact:
        return exact[0]
    suffix = sorted(fid for (norm, fid) in files_by_norm if norm.endswith("/" + target))
    if suffix:
        return suffix[0]
    base = target.rsplit("/", 1)[-1]
    byname = sorted(fid for (norm, fid) in files_by_norm if norm.rsplit("/", 1)[-1] == base)
    if len(byname) == 1:  # basename match only when unambiguous
        return byname[0]
    return None


# -- helpers -------------------------------------------------------------------------------

def _tail(name: str) -> str:
    return name.rsplit("::", 1)[-1]


def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _basename(path: str) -> str:
    return _norm(path).rsplit("/", 1)[-1]
