"""The graph's per-test coverage as data: the test nodes and COVERS edges `test_impact` records, and
keeping them through a resync (`snapshot_coverage` before it rebuilds the changed files' nodes,
`restore_coverage` after). Split from `test_impact` so an ingest -- every resync -- needs only this,
not the selection machinery; `test_impact` re-exports every name here."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from auryn.core.graph_client import lift_resultset_cap
from redis.exceptions import ResponseError

COVERS = "COVERS"


_WRITE_BATCH = 2000


# Every query that writes runs with this timeout (ms), like the ingest writes (#857).
_WRITE_TIMEOUT_MS = 30_000


# `test_secs`: the seconds each of a test's runner ids took the last time a run measured it, as
# "<seconds> <runner id>" strings (a property holds no map): each time names the id it measured,
# whatever writes `test_ids` (another Auryn version, a re-mark), so an id never reads another's
# time. An id not in `test_ids` is not read, and is dropped when coverage is next ingested. A run
# that measures no time for an id (an ingested coverage file, a failed run) keeps its last one.
def _secs_entries(raw) -> dict[str, float]:
    """`test_secs` -> {runner id: seconds}; anything else in it is not read."""
    out = {}
    for e in raw or ():
        if isinstance(e, str):
            secs, _, rid = e.partition(" ")
            with contextlib.suppress(ValueError):
                if rid and float(secs) >= 0:
                    out[rid] = float(secs)
    return out


def _secs_list(times: dict[str, float]) -> list[str] | None:
    return [f"{round(secs, 3)} {rid}" for rid, secs in sorted(times.items())] or None


def failing_ids(test_ids, failed_ids) -> list[str]:
    """The runner ids of a failed test (`last_failed`) whose last run failed: those of `_failed_ids`
    it still has. A test method inherited by several classes is one node with an id per class, and
    one class's failure is not its siblings'. Every id when the graph records none (one from before
    the outcome was kept per id); none when those it records are gone (the runner's list dropped the
    class that failed)."""
    ids = list(test_ids or ())
    if not failed_ids:
        return ids
    kept = set(failed_ids)
    return [i for i in ids if i in kept]


def test_seconds(test_ids, test_secs) -> dict[str, float]:
    """{runner id: seconds} of a test node's measured ids, from its `test_ids` and `test_secs`."""
    ids = set(test_ids or ())
    return {rid: secs for rid, secs in _secs_entries(test_secs).items() if rid in ids}


@dataclass(frozen=True)
class Span:
    id: str
    name: str
    path: str
    lo: int
    hi: int
    qualified_name: str | None
    receiver: str | None


def in_project(node_id: str | None, project: str | None) -> bool:
    """Whether a node belongs to `project` (None: any). Ids are `scheme://<project>/...`; in a graph
    shared by several repositories, two can hold the same repo-relative paths."""
    if project is None or not node_id or "://" not in node_id:
        return True
    return node_id.split("://", 1)[1].split("/", 1)[0] == project


def callable_spans(graph, project: str | None = None) -> dict[str, list[Span]]:
    """Every Function/Method with a source span, grouped by repo-relative file path, through the
    four ways ingestors attach a symbol to its file (see impact.symbols_in_ranges). `project`: only
    that project's (a graph shared by several repositories)."""
    ret = "n.id, n.name, {path}, n.line_start, n.line_end, n.qualified_name, n.receiver_type"
    queries = (
        "MATCH (n) WHERE (n:Function OR n:Method) AND n.file_path IS NOT NULL AND n.line_start > 0 "
        "RETURN " + ret.format(path="n.file_path"),
        "MATCH (f)-[:DEFINES]->(n) WHERE (n:Function OR n:Method) AND n.line_start > 0 "
        "RETURN " + ret.format(path="coalesce(f.path, f.file_path)"),
        "MATCH (n)-[:DEFINED_IN]->(f) WHERE (n:Function OR n:Method) AND n.line_start > 0 "
        "RETURN " + ret.format(path="coalesce(f.path, f.file_path)"),
        "MATCH (m)-[:HAS_FUNCTION|HAS_METHOD]->(n) WHERE coalesce(m.file_path, m.path) IS NOT NULL "
        "AND n.line_start > 0 RETURN " + ret.format(path="coalesce(m.file_path, m.path)"),
    )
    seen: set[str] = set()
    out: dict[str, list[Span]] = defaultdict(list)
    for q in queries:
        for nid, name, path, lo, hi, qn, recv in graph.ro_query(q).result_set:
            if nid in seen or path is None or lo is None or hi is None or not in_project(nid, project):
                continue
            seen.add(nid)
            out[path].append(Span(nid, name, path, int(lo), int(hi), qn, recv))
    return dict(out)


def _file_node_rows(graph) -> list[tuple[str, str]]:
    """(id, repo-relative path) of every file's own node: a Module (TypeScript's `path`, Python's
    `file_path`), or the Package an `__init__.py` is; for a file with neither, its File node (Java,
    C#, C, Go...). That node stands for the code outside any function: a field initializer, a
    static block, an enum constant's body or an anonymous class Java has no method node for."""
    rows = [(mid, path) for mid, path in graph.ro_query(
        "MATCH (m) WHERE m:Module OR m:Package WITH m, coalesce(m.path, m.file_path) AS p "
        "WHERE p IS NOT NULL RETURN m.id, p").result_set if mid and path]
    # by project and path: in a graph several repositories share, each has its own `src/State.java`
    have = {(_project_of(mid), path) for mid, path in rows}
    for fid, path in graph.ro_query(
            "MATCH (f:File) WITH f, coalesce(f.path, f.file_path) AS p WHERE p IS NOT NULL "
            "RETURN f.id, p ORDER BY f.id").result_set:
        if fid and path and (_project_of(fid), path) not in have:
            have.add((_project_of(fid), path))
            rows.append((fid, path))
    return rows


def _project_of(node_id: str) -> str | None:
    """The project in a node id (`scheme://<project>/...`), as in_project reads it."""
    return node_id.split("://", 1)[1].split("/", 1)[0] if "://" in node_id else None


def body_hash(source: str | None, name: str | None) -> int | None:
    """A signed 64-bit hash of a function's code with its own name masked out and whitespace
    collapsed: a rename (recursive calls included), a move to another file or a re-indent leaves it
    unchanged; any change to the code or the signature changes it."""
    if not source:
        return None
    text = re.sub(rf"(?<![\w$]){re.escape(name)}(?![\w$])", "\x00", source) if name else source
    text = " ".join(text.split())
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).digest(),
                          "big", signed=True)


def _stamp_body_hashes(graph, ids: Iterable[str]) -> None:
    """Store `_body_hash` on these nodes, from their current source: what a later resync that
    removes them is matched by."""
    ids = list(ids)
    rows = []
    for nid, src, name in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id, n.source, n.name", ids):
        h = body_hash(src, name)
        if h is not None:
            rows.append({"id": nid, "h": h})
    for chunk in _chunks(rows):
        _write(graph, "UNWIND $rows AS r MATCH (n:Entity {id: r.id}) SET n._body_hash = r.h", {"rows": chunk})


def _write(graph, cypher: str, params: dict) -> None:
    """A write on a falkordb Graph (with the write timeout) or a GraphWriter (which sets its own)."""
    if hasattr(graph, "merge_node") or not hasattr(graph, "ro_query"):
        graph.query(cypher, params)
    else:
        graph.query(cypher, params, timeout=_WRITE_TIMEOUT_MS)


@dataclass
class CoverageSnapshot:
    tests: dict[str, list[str]] = field(default_factory=dict)  # test node id -> runner ids
    secs: dict[str, dict[str, float]] = field(default_factory=dict)  # test node id -> its times, by runner id
    edges: set[tuple[str, str]] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)              # tests whose last run failed
    skipped: set[str] = field(default_factory=set)             # tests whose last run skipped every case
    where: dict[str, tuple[str, str]] = field(default_factory=dict)  # node id -> (file, name)
    order_dependent: set[str] = field(default_factory=set)  # see mark_order_dependent
    order_check: set[str] = field(default_factory=set)  # the ones two runs in different orders flagged
    import_time: set[str] = field(default_factory=set)  # the ones a coverage run saw run at import
    order_scope: dict[str, list[str]] = field(default_factory=dict)
    # memoized function -> the tests calling it or running a caller of it: its coverage names only the
    # first test to run it (test_impact._memo_reach). Empty: no caller of it is known.
    memo_readers: dict[str, set[str]] = field(default_factory=dict)
    per_object: set[str] = field(default_factory=set)  # see process_cached
    kinds: set[str] = field(default_factory=set)  # object_cache_kinds of those
    uncached: set[str] = field(default_factory=set)  # cached nothing when recorded, where known
    lost: dict[str, list[str]] = field(default_factory=dict)  # function id -> removed tests that ran it
    gone_ran: dict[str, list[str]] = field(default_factory=dict)  # test node id -> its `_gone_ran`
    hashes: dict[str, int] = field(default_factory=dict)  # node id -> _body_hash
    paths: set[str] | None = None  # the files whose coverage it holds; None: all of them
    scope_tests: list[str] = field(default_factory=list)  # scoped: the tests whose edges it read out...
    scope_funcs: list[str] = field(default_factory=list)  # ...and the functions whose edges it read in
    cases: dict[str, list[str]] = field(default_factory=dict)  # test node id -> its measured parameter cases
    failed_cases: dict[str, list[str]] = field(default_factory=dict)  # test node id -> the cases that failed
    failed_ids: dict[str, list[str]] = field(default_factory=dict)  # test node id -> its runner ids that failed
    late_cases: dict[str, list[str]] = field(default_factory=dict)  # ... -> the cases that skipped after running code
    only: dict[tuple[str, str], str] = field(default_factory=dict)  # edge -> the cases that ran it, when not all
    inner: dict[tuple[str, str], list[str]] = field(default_factory=dict)  # edge -> its `_inner` (test_impact._holders)


def process_cached(node: str) -> str:
    """Cypher: `node` is a memoized function (the Python ingestor's `memoized`) whose coverage names only
    the first test to run it -- not one whose results the recording saw kept on objects that each were
    one test's (`_per_object`, object_cache): every test that read one computed it, and is named."""
    return f"({node}.memoized = true AND {node}._per_object IS NULL)"


def object_cache_kinds(graph, ids: Iterable[str]) -> set[str]:
    """The decorators, as written, that make these `_per_object` functions keep their result on the
    object: that of each with only one."""
    return {ds[0] for (ds,) in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.decorators", sorted(ids))
            if ds and len(ds) == 1}


_MEMO_DEPTH = 4  # (as test_impact's) CALLS hops followed up through memoized callers


def _memo_readers(graph, ids: list[str]) -> dict[str, set[str]]:
    """Of `ids`, the memoized functions (the Python ingestor's `memoized`) -> the tests calling one,
    or running a function that calls it -- through memoized callers too, whose coverage names only
    their own first test (none: no caller known)."""
    memo = [i for (i,) in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) "
                                       f"WHERE {process_cached('n')} RETURN n.id", ids)] if ids else []
    out: dict[str, set[str]] = {m: set() for m in memo}
    for m in memo:
        level, seen = [m], {m}
        for _ in range(_MEMO_DEPTH):
            callers, up = [], []
            for c, cached, test in _rows(graph, "UNWIND $ids AS id MATCH (c:Entity)-[:CALLS]->(f:Entity {id: id}) "
                                                f"RETURN c.id, {process_cached('c')}, c.is_test = true", level):
                if test:
                    out[m].add(c)
                elif c not in seen:
                    seen.add(c)
                    callers.append(c)
                    if cached:
                        up.append(c)
            out[m] |= {t for (t,) in _rows(graph, f"UNWIND $ids AS id MATCH (t:Entity)-[:{COVERS}]->(:Entity {{id: id}}) "
                                                  "RETURN t.id", callers)}
            level = up
            if not level:
                break
    return out


def snapshot_coverage(graph, paths: set[str] | None = None) -> CoverageSnapshot:
    """The coverage the graph holds now. A resync rebuilds a changed file's nodes, which drops their
    COVERS edges and test marks; restore_coverage puts them back on the rebuilt nodes.

    `paths`, the files the resync changes (both sides of a rename), keeps only the COVERS edges
    into or out of their functions: a node in an unchanged file keeps its id, and its edges. All of
    them would be every edge in the graph, re-read and re-checked on every sync (FalkorDB: 1.37M,
    13 of an 18 s sync)."""
    snap = CoverageSnapshot(paths=paths)
    if paths is not None and not paths:  # the graph is already at the target commit: nothing is rebuilt
        return snap
    # Every read below must be whole: after a server restart the cap is back at its default, and
    # this runs before the ingest's setup_schema lifts it.
    lift_resultset_cap(graph)
    try:
        # `is_test = false`: a function that still waits for tests a resync removed (`_lost_tests`), or
        # carries an order flag, when no test is marked -- one index seek finds them all
        rows = graph.ro_query("MATCH (t:Entity) WHERE t.is_test IN [true, false] "
                              "RETURN t.id, t.test_ids, t.last_failed, t.is_test, t.test_secs, t.last_skipped, "
                              "t._cases, t._failed_cases, t._skipped_cases, t._failed_ids, t._gone_ran").result_set
    except ResponseError as e:
        if "empty key" in str(e):  # a first ingest: the graph does not exist yet
            return snap
        raise
    snap.tests = {tid: list(ids or []) for tid, ids, _, is_test, *_ in rows if is_test}
    snap.secs = {tid: test_seconds(ids, secs) for tid, ids, _, is_test, secs, *_ in rows if is_test and secs}
    snap.failed = {tid for tid, _, failed, is_test, *_ in rows if failed and is_test}
    snap.skipped = {tid for tid, _, _, is_test, _, skipped, *_ in rows if skipped and is_test}
    snap.cases = {r[0]: list(r[6]) for r in rows if r[3] and r[6]}
    snap.failed_cases = {r[0]: list(r[7]) for r in rows if r[3] and r[7]}
    snap.late_cases = {r[0]: list(r[8]) for r in rows if r[3] and r[8]}
    snap.failed_ids = {r[0]: list(r[9]) for r in rows if r[3] and r[9]}
    snap.gone_ran = {r[0]: list(r[10]) for r in rows if r[3] and r[10]}
    if rows:
        snap.where = {s.id: (path, s.name) for path, spans in callable_spans(graph).items() for s in spans}
        # a file's Module node: a test of its own (a file-level runner's), or its load-time code
        snap.where.update({mid: (path, None) for mid, path in _file_node_rows(graph)})
        if paths is None:
            read = _rows(graph, _COVERS_OF_ONLY, list(snap.tests), 100)
        else:  # a test without a known file counts as changed: more read, never less
            snap.scope_tests = [t for t in snap.tests if t not in snap.where or snap.where[t][0] in paths]
            snap.scope_funcs = [i for i, (p, _) in snap.where.items() if p in paths]
            read = _rows(graph, _COVERS_OF_ONLY, snap.scope_tests, 100)
            read += _rows(graph, _COVERED_BY_ONLY, snap.scope_funcs, 100)
        snap.edges = {(t, f) for t, f, *_ in read}
        snap.only = {(t, f): only for t, f, only, _ in read if only is not None}
        snap.inner = {(t, f): list(inner) for t, f, _, inner in read if inner}
        flagged = graph.ro_query("MATCH (n:Entity) WHERE n._order_dependent = true "
                                 "RETURN n.id, n._order_check, n._import_time").result_set
        snap.order_dependent = {i for i, _, _ in flagged}
        snap.order_check = {i for i, checked, _ in flagged if checked}
        snap.import_time = {i for i, _, imported in flagged if imported}
        snap.order_scope = dict(graph.ro_query(
            "MATCH (n:Entity) WHERE n._order_scope IS NOT NULL RETURN n.id, n._order_scope").result_set)
        snap.per_object = {i for (i,) in graph.ro_query(
            "MATCH (n:Entity) WHERE n._per_object = true RETURN n.id").result_set}
        snap.kinds = object_cache_kinds(graph, snap.per_object)
        # (only from the recorded commit itself: a later one may have dropped a cache the recording ran)
        if snap.kinds and all(at == recorded for at, recorded in graph.ro_query(
                "MATCH (p:Project) RETURN p.commit_sha, p._coverage_sha").result_set):
            snap.uncached = {i for (i,) in _rows(
                graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n.memoized IS NULL RETURN n.id",
                snap.scope_funcs if paths is not None else list(snap.where))}
        snap.memo_readers = _memo_readers(graph, snap.scope_funcs if paths is not None else list(snap.where))
        snap.lost = {i: list(v or []) for i, v in graph.ro_query(
            "MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL RETURN n.id, n._lost_tests").result_set}
        snap.hashes = dict(graph.ro_query(
            "MATCH (n:Entity) WHERE n._body_hash IS NOT NULL RETURN n.id, n._body_hash").result_set)
    return snap


def restore_coverage(graph, snap: CoverageSnapshot) -> None:
    """Re-mark tests and re-add COVERS edges lost since `snap`. A node the resync rebuilt under a
    new id -- a signature is part of some languages' ids, so changing it renames the node -- is
    the one function of the same name left in the same file; a function the change removed keeps
    no coverage.

    A test the resync removed (deleted, or renamed: the new name is a new test) leaves its runner ids
    on the functions it ran, as `_lost_tests`, until coverage is next ingested: `select_tests`
    reports them, and the functions no test runs any more. The other way round, a function it removed
    (deleted, or renamed to new code) leaves its file and id on the tests that ran it, as `_gone_ran`
    (see GONE_SEP), until coverage is next ingested: those tests still call it, and a change to its
    file since the coverage was recorded selects them (#1342)."""
    if not snap.tests and not snap.lost and not snap.order_dependent and not snap.order_scope:
        return
    ids = sorted(set(snap.tests) | {f for _, f in snap.edges} | snap.order_dependent | set(snap.order_scope)
                 | set(snap.lost) | set(snap.memo_readers) | snap.per_object | snap.uncached)
    alive = set()
    for chunk in _chunks(ids, 2000):
        alive |= {r[0] for r in graph.ro_query("UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id",
                                               {"ids": chunk}).result_set}
    gone = [i for i in ids if i not in alive and i in snap.where]
    remap: dict[str, str] = {}
    renamed: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {}  # old id -> (old, new) (file, name)
    if gone:
        now = callable_spans(graph)
        new = {s.id: s for spans in now.values() for s in spans if s.id not in snap.where}
        by_place: dict[tuple[str, str], list[str]] = defaultdict(list)
        for s in new.values():
            by_place[(s.path, s.name)].append(s.id)
        # a signature change: the one new function of the same name in the same file
        for i in gone:
            cands = by_place.get(snap.where[i], [])
            if len(cands) == 1:
                remap[i] = cands[0]
        # a rename or a move: the one new function with the same code, in the same file, else anywhere
        left = [i for i in gone if i not in remap and i in snap.hashes]
        if left:
            free = [s for s in new.values() if s.id not in set(remap.values())]
            hashes = {nid: body_hash(src, name) for nid, src, name in _rows(
                graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id, n.source, n.name", [s.id for s in free])}
            by_hash: dict[int, list[Span]] = defaultdict(list)
            for s in free:
                if hashes.get(s.id) is not None:
                    by_hash[hashes[s.id]].append(s)
            wanted = defaultdict(list)
            for i in left:
                wanted[snap.hashes[i]].append(i)
            for h, olds in wanted.items():
                cands = by_hash.get(h, [])
                for i in olds:
                    here = [s for s in cands if s.path == snap.where[i][0]]
                    pick = here if len(here) == 1 else cands
                    if len(pick) == 1 and len(olds) == 1:
                        remap[i] = pick[0].id
                        renamed[i] = (snap.where[i], (pick[0].path, pick[0].name))
        if remap:
            _stamp_body_hashes(graph, remap.values())
    tests = {remap.get(t, t): (_rename_ids(r, *renamed[t]) if t in renamed else r) for t, r in snap.tests.items()}
    failed = {remap.get(t, t) for t in snap.failed}
    skipped = {remap.get(t, t) for t in snap.skipped}
    lost = [tid for tid, _ in graph.ro_query(
        "UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t.is_test IS NULL RETURN t.id, 0",
        {"ids": list(tests)}).result_set]
    # a renamed test's times go with its renamed ids
    secs = {remap.get(t, t): _secs_list({(_rename_ids([rid], *renamed[t])[0] if t in renamed else rid): v
                                         for rid, v in times.items()}) for t, times in snap.secs.items()}
    cases = {remap.get(t, t): c for t, c in snap.cases.items()}
    failed_cases = {remap.get(t, t): c for t, c in snap.failed_cases.items()}
    late_cases = {remap.get(t, t): c for t, c in snap.late_cases.items()}
    failed_ids = {remap.get(t, t): (_rename_ids(r, *renamed[t]) if t in renamed else r)
                  for t, r in snap.failed_ids.items()}
    for chunk in _chunks([{"id": t, "test_ids": tests[t], "failed": t in failed, "skipped": t in skipped,
                           "secs": secs.get(t), "cases": cases.get(t), "failed_cases": failed_cases.get(t),
                           "late": late_cases.get(t), "failed_ids": failed_ids.get(t)}
                          for t in lost]):
        _write(graph, "UNWIND $rows AS r MATCH (t:Entity {id: r.id}) "
                      "SET t.is_test = true, t.test_ids = r.test_ids, t.last_failed = r.failed, "
                      "t.last_skipped = r.skipped, t.test_secs = r.secs, t._cases = r.cases, "
                      "t._failed_cases = r.failed_cases, t._skipped_cases = r.late, t._failed_ids = r.failed_ids",
               {"rows": chunk})
    # edges still there: all of the tests' (a full snapshot), or those of the snapshot's (scoped)
    if snap.paths is None:
        now = {(t, f) for t, f in _rows(graph, _COVERS_OF, list(tests), 100)}
    else:  # the same two reads as the snapshot, on the rebuilt ids: by node, not one read per edge
        now = {(t, f) for t, f in _rows(graph, _COVERS_OF, sorted({remap.get(t, t) for t in snap.scope_tests}), 100)}
        now |= {(t, f) for t, f in _rows(graph, _COVERED_BY, sorted({remap.get(f, f) for f in snap.scope_funcs}), 100)}
    # a flag and where it came from, in one write: a flag without its origin is kept for good
    flags = [{"id": remap.get(n, n), "check": True if n in snap.order_check else None,
              "imported": True if n in snap.import_time else None} for n in sorted(snap.order_dependent)]
    for chunk in _chunks(flags):
        _write(graph, "UNWIND $rows AS r MATCH (n:Entity {id: r.id}) WHERE n._order_dependent IS NULL "
                      "SET n._order_dependent = true, n._order_check = r.check, n._import_time = r.imported, "
                      "n.is_test = coalesce(n.is_test, false)", {"rows": chunk})
    for chunk in _chunks([{"id": remap.get(n, n), "files": fs} for n, fs in snap.order_scope.items()]):
        _write(graph, "UNWIND $rows AS r MATCH (n:Entity {id: r.id}) WHERE n._order_scope IS NULL "
                      "SET n._order_scope = r.files, n.is_test = coalesce(n.is_test, false)", {"rows": chunk})
    for chunk in _chunks(sorted({remap.get(n, n) for n in snap.per_object})):
        _write(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) SET n._per_object = true", {"ids": chunk})
    # one made a cache of that kind since the recording (`@property` to `@cached_property`): it ran on
    # every read then, and its coverage names every reader
    for chunk in _chunks(sorted({remap.get(n, n) for n in snap.uncached})):
        _write(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n.memoized = true "
                      "AND any(d IN n.decorators WHERE d IN $kinds) SET n._per_object = true",
               {"ids": chunk, "kinds": sorted(snap.kinds)})
    removed = {t for t in snap.tests if t not in alive and t not in remap}
    _keep_gone_ran(graph, snap, alive, remap, removed, set(lost))
    lost: dict[str, set[str]] = defaultdict(set)
    for f, rids in snap.lost.items():
        lost[remap.get(f, f)].update(rids)
    for t, f in snap.edges:
        if t in removed:
            lost[remap.get(f, f)].update(snap.tests[t])
    # `is_test = false` (unless it is a test itself) keeps them in the next snapshot's one indexed read,
    # also once no test is left
    for chunk in _chunks([{"id": f, "lost": sorted(r)} for f, r in lost.items()]):
        _write(graph, "UNWIND $rows AS r MATCH (n:Entity {id: r.id}) "
                      "SET n._lost_tests = r.lost, n.is_test = coalesce(n.is_test, false)", {"rows": chunk})
    # (an edge only some of its test's parameter cases ran keeps which: `_only`)
    only = {(remap.get(t, t), remap.get(f, f)): o for (t, f), o in snap.only.items()}
    missing = sorted({(remap.get(t, t), remap.get(f, f)) for t, f in snap.edges} - now)
    for chunk in _chunks([list(e) for e in missing if e not in only]):
        _write(graph, f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) "
                      f"MERGE (t)-[:{COVERS}]->(f)", {"pairs": chunk})
    for chunk in _chunks([[*e, only[e]] for e in missing if e in only]):
        _write(graph, f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) "
                      f"MERGE (t)-[c:{COVERS}]->(f) SET c._only = p[2]", {"pairs": chunk})
    inner = {(remap.get(t, t), remap.get(f, f)): names for (t, f), names in snap.inner.items()}
    for chunk in _chunks([[*e, inner[e]] for e in missing if e in inner]):
        _write(graph, SET_INNER, {"pairs": chunk})


# `_gone_ran` on a test node: "<file>\t<id>" of each function (or file node) it ran that a resync
# has since removed, while the coverage that saw it run that code is the graph's (read back with
# rpartition: a file name may hold a tab, an id doesn't).
GONE_SEP = "\t"


def _keep_gone_ran(graph, snap: CoverageSnapshot, alive: set[str], remap: dict[str, str],
                   removed: set[str], rebuilt: set[str]) -> None:
    """The `_gone_ran` of each test still there after the resync: what it had (lost with its node
    when the resync rebuilt it, `rebuilt`), and each covered function the resync removed and no
    rebuilt function took the place of -- a removed test another test calls too. A test the resync
    removed takes its own with it. Removed setup a class's or module's tests share (`_order_scope`)
    goes to every test of those files, and code that ran once per process (`_order_dependent`),
    whose coverage names only the first test to reach it, to every test. A removed memoized function
    goes to the tests calling it or running a caller of it (`memo_readers`) too."""
    held = ({f for _, f in snap.edges} | snap.order_dependent | set(snap.order_scope)  # what `alive` was read for
            | set(snap.memo_readers))
    gone = {f for f in held if f in snap.where and f not in alive and f not in remap}

    def entry(f: str) -> str:
        return f"{snap.where[f][0]}{GONE_SEP}{f}"

    new: dict[str, set[str]] = defaultdict(set)
    for t, f in snap.edges:
        if f in gone and t in snap.tests and t not in removed:
            new[remap.get(t, t)].add(entry(f))
    survivors = [t for t in snap.tests if t not in removed]
    for f in gone & set(snap.memo_readers):  # memoized: credited to its first test only
        readers = set(snap.memo_readers[f])
        if not readers:  # no caller known: the tests of the files its coverage names, and those running its file's code
            files = {snap.where[t][0] for t, g in snap.edges if g == f and t in snap.where}
            readers = {t for t in snap.tests if snap.where.get(t, ("",))[0] in files}
            readers |= {t for t, g in snap.edges if g in snap.where and snap.where[g][0] == snap.where[f][0]}
        for t in readers:
            if t in snap.tests and t not in removed:
                new[remap.get(t, t)].add(entry(f))
    for f in gone & snap.order_dependent:
        for t in survivors:
            new[remap.get(t, t)].add(entry(f))
    for f in gone & set(snap.order_scope):
        prefixes = tuple(p + "::" for p in snap.order_scope[f])
        for t in survivors:
            if (snap.where.get(t, ("",))[0] in snap.order_scope[f]
                    or any(r.startswith(prefixes) for r in snap.tests[t])):
                new[remap.get(t, t)].add(entry(f))
    rows = []
    for t, had in snap.gone_ran.items():
        if t in removed:
            continue
        t = remap.get(t, t)
        added = new.pop(t, set())
        if t in rebuilt or added - set(had):
            rows.append({"id": t, "gone": sorted(set(had) | added)})
    rows += [{"id": t, "gone": sorted(entries)} for t, entries in new.items()]
    for chunk in _chunks(rows):
        _write(graph, "UNWIND $rows AS r MATCH (t:Entity {id: r.id}) WHERE t.is_test = true SET t._gone_ran = r.gone",
               {"rows": chunk})


def _rename_ids(runner_ids: list[str], old: tuple[str, str], new: tuple[str, str]) -> list[str]:
    """A renamed or moved test's runner ids: its name in the last part, its file (or, for Go, its
    folder) in the first."""
    (old_path, old_name), (new_path, new_name) = old, new
    out = []
    for rid in runner_ids:
        where, *names = rid.split("::")
        if where == old_path:
            where = new_path
        elif where == (os.path.dirname(old_path) or "."):
            where = os.path.dirname(new_path) or "."
        if names and names[-1] == old_name:
            names[-1] = new_name
        out.append("::".join([where, *names]))
    return out


def _rows(graph, query: str, ids: list, size: int = 500) -> list:
    """`query` (over `UNWIND $ids AS id`) for every id, a chunk of ids at a time: one test covers
    thousands of functions, and a chunk bounds each reply. Complete only because setup_schema
    lifts FalkorDB's result-size cap (see graph_client._RESULTSET_SIZE)."""
    out: list = []
    for chunk in _chunks(ids, size):
        out.extend(graph.ro_query(query, {"ids": chunk}).result_set)
    return out


_COVERS_OF = f"UNWIND $ids AS id MATCH (t:Entity {{id: id}})-[:{COVERS}]->(f:Entity) RETURN t.id, f.id"


_COVERED_BY = f"UNWIND $ids AS id MATCH (t:Entity)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN t.id, f.id"


# the same, with what each edge carries: the cases that ran it when not all (`_only`, test_impact's
# parameter cases), and the functions inside it that were measured apart (`_inner`, test_impact._holders)
_COVERS_OF_ONLY = (f"UNWIND $ids AS id MATCH (t:Entity {{id: id}})-[c:{COVERS}]->(f:Entity) "
                   "RETURN t.id, f.id, c._only, c._inner")
_COVERED_BY_ONLY = (f"UNWIND $ids AS id MATCH (t:Entity)-[c:{COVERS}]->(f:Entity {{id: id}}) "
                    "RETURN t.id, f.id, c._only, c._inner")
SET_INNER = (f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}})-[c:{COVERS}]->(f:Entity {{id: p[1]}}) "
             "SET c._inner = p[2]")


def _chunks(items: list, size: int = _WRITE_BATCH):
    for i in range(0, len(items), size):
        yield items[i:i + size]

