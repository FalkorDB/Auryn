"""Project-wide pass (phase 2): turn the per-file RawFile list into graph nodes/edges, applying
the cross-file decisions a single file can't -- resolving each call to a project proc or an
external command, and each `source` to a project file or an external one.

Name-based only, so every resolved CALLS/IMPORTS edge is stamped `resolution="name"`. A Tcl proc
is callable from any file that has sourced its definition, so a call resolves by name across the
whole project: first in the namespace the call runs in (`helper` inside `ns` -> `ns::helper`),
then by its exact name, and only when nothing has that name, by a namespace tail (`helper` ->
`ns::helper`, `b::c` -> `a::b::c`; never for a rooted `::helper`).
Unresolved-but-nameable references become upgradable placeholder nodes (ADR 0004), stamped
`resolution="external"`: a command that is no project proc -> `extern://tcl/<name>`; a `source`d
path that is no project file -> `extern://tcl/file/<path>`. A call to one of Tcl's own commands
gets an edge only to a project proc that replaces it by that exact name, else none; so does a
call to a name that is no identifier (`+`, `1`: a braced list read as a script yields many).

Calls from a file's top-level code come from its File node: in a Tcl test suite that's where the
tests are, so the test file reaches the helpers they run."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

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

    func_ids_by_name: dict[str, list[str]] = field(default_factory=dict)  # name -> [Function id]
    func_ids_by_alias: dict[str, list[str]] = field(default_factory=dict)  # namespace tail -> [Function id]
    files_by_norm: list[tuple[str, str]] = field(default_factory=list)    # (normalized path, File id)
    speculative_ids: set[str] = field(default_factory=set)  # procs only ever defined in possible data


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
    by_name: dict[str, list[str]] = defaultdict(list)  # name -> [function id]
    by_alias: dict[str, list[str]] = defaultdict(list)  # namespace tail (`c`, `b::c` of `a::b::c`) -> [id]
    speculative: set[str] = set(seed.speculative_ids) if seed else set()
    if seed:
        for name, fids in seed.func_ids_by_name.items():
            by_name[name].extend(fids)
        for name, fids in seed.func_ids_by_alias.items():
            by_alias[name].extend(fids)
    real_ids: set[str] = set()
    for rf in raw_files:
        for fn in rf.functions:
            fid = ids.function_id(file_ids[rf.path], fn.name)
            (speculative if fn.speculative else real_ids).add(fid)
            func_id_by[(rf.path, fn.name)] = fid
            by_name[fn.name].append(fid)
            for alias in name_tails(fn.name):
                by_alias[alias].append(fid)

    speculative -= real_ids  # one real definition of an id makes it real
    name_of = {fid: name for name, fids in by_name.items() for fid in fids}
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
                "_speculative": True if fid in speculative else None,  # for the incremental seed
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
        own_ids = {func_id_by[(rf.path, fn.name)] for fn in rf.functions if not fn.speculative}
        # a proc name handed on as a value binds to its own file's proc only (raw_model.RawCall.reference)
        own_by_name: dict[str, list[str]] = defaultdict(list)
        for fn in rf.functions:
            own_by_name[fn.name].append(func_id_by[(rf.path, fn.name)])
        for from_id, from_label, calls in callers:
            edges = edges_by_caller.setdefault(from_id, {})
            for call in calls:
                if call.reference:
                    # the namespace's proc first, as for a call; one only possibly defined (in data)
                    # keeps the global one beside it
                    hit = own_by_name.get(f"{call.namespace}::{call.name}", []) if call.namespace and not call.rooted else []
                    if not hit or all(h in speculative for h in hit):
                        hit = hit + own_by_name.get(call.name, [])
                    for target_id in sorted(set(hit)):
                        if target_id == from_id:
                            continue
                        if target_id in edges:
                            edges[target_id].properties["lines"].extend(call.lines)
                            continue
                        edges[target_id] = GraphEdge(
                            "CALLS", from_label, {"id": from_id}, "Function", {"id": target_id},
                            {"resolution": "reference", "lines": list(call.lines)})
                    continue
                targets = _targets(call, by_name, by_alias, speculative)
                if targets is None:  # a Tcl built-in (or a non-identifier) no project proc defines
                    continue
                if targets:  # resolved to a project function (bare-name, project-wide)
                    # A name several files define resolves at run time to whichever was sourced
                    # last: the caller's own file's when it has one, else any of them -- an edge to
                    # each, so a change to any definition reaches this caller.
                    # ...per name: the caller's own file wins among the definitions of one name,
                    # never over another name's (a speculative `ns::helper` beside the global one)
                    chosen: list[str] = []
                    for group in _by_name(targets, name_of):
                        own = [t for t in group if t in own_ids]
                        chosen += own or group
                    for target_id in chosen:
                        if target_id == from_id:
                            continue
                        if target_id in edges:  # (a call makes a reference's edge a call's)
                            edges[target_id].properties["lines"].extend(call.lines)
                            edges[target_id].properties["resolution"] = "name"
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


def _by_name(targets: list[str], name_of: dict[str, str]) -> list[list[str]]:
    """`targets` grouped by the proc name they define, in order."""
    groups: dict[str, list[str]] = {}
    for t in targets:
        groups.setdefault(name_of.get(t, t), []).append(t)
    return list(groups.values())


def _targets(call, by_name: dict[str, list[str]], by_alias: dict[str, list[str]],
             speculative: set[str] = frozenset()) -> list[str] | None:
    """The project procs a call can reach (sorted), [] for an external command, None for a Tcl
    built-in or a non-identifier name that no project proc defines. The namespace the call runs in
    comes first: inside `ns`, `helper` is `ns::helper` when that exists, wherever the global
    `helper` is defined. Then the exact name; a namespace tail only when nothing has that name
    (so `helper` never mixes the global `helper` with an unrelated `ns::helper`), and never for a
    rooted `::helper` or for a built-in (`set` isn't `u::set`). A namespace proc found only in
    possible data (`speculative`) shadows nothing: the global one stays a target beside it."""
    if call.namespace:
        qualified = by_name.get(f"{call.namespace}::{call.name}")
        if qualified:
            if not all(q in speculative for q in qualified):
                return sorted(qualified)
            rest = _targets(replace(call, namespace=""), by_name, by_alias, speculative)
            return sorted(set(qualified) | set(rest or ()))
    exact = by_name.get(call.name)
    if exact:
        return sorted(exact)
    if call.name in BUILTIN_COMMANDS or not is_plain_name(call.name):
        return None
    if call.rooted:
        return []
    return sorted(by_alias.get(call.name, []))


_PLAIN_NAME = re.compile(r"[A-Za-z_][\w:.\-]*")


def is_plain_name(name: str) -> bool:
    """An identifier-like command name -- one an unresolved call makes a placeholder for. Tcl's
    names are arbitrary, but a braced list read as a script also yields words like `1` or `-x`:
    those bind to a project proc of exactly that name, and are dropped otherwise."""
    return _PLAIN_NAME.fullmatch(name) is not None


def name_tails(name: str) -> list[str]:
    """The proper namespace tails a proc is also reachable by: `a::b::c` -> [`b::c`, `c`]."""
    parts = name.split("::")
    return ["::".join(parts[i:]) for i in range(1, len(parts))]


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
    if raw_path.startswith(("/", "\\")) or re.match(r"[A-Za-z]:[\\/]", raw_path):  # incl. UNC
        return None  # an absolute path names no file of the checkout: no suffix/basename guess
    suffix = sorted(fid for (norm, fid) in files_by_norm if norm.endswith("/" + target))
    if suffix:
        return suffix[0]
    base = target.rsplit("/", 1)[-1]
    byname = sorted(fid for (norm, fid) in files_by_norm if norm.rsplit("/", 1)[-1] == base)
    if len(byname) == 1:  # basename match only when unambiguous
        return byname[0]
    return None


# -- helpers -------------------------------------------------------------------------------

def _norm(path: str) -> str:
    return ids.norm_path(path)


def _basename(path: str) -> str:
    return _norm(path).rsplit("/", 1)[-1]
