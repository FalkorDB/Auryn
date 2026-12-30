"""One benchmark run of every stage, against whichever Auryn is installed in THIS interpreter.

Run by `run.py`, never imported by Auryn itself: `run.py` launches it with the base commit's
interpreter and with the PR's, so this file must only use long-stable Auryn entry points
(`ingest_directory`, `GraphWriter`, `create_server`).

Two modes, each a separate process, so neither measurement disturbs the other:

  * ``native``   -- database work and memory. Every read query is ALSO profiled (GRAPH.PROFILE),
    and the records each plan operator produced are summed: a deterministic count of how much work
    the database did (a plan that scans every node shows up here, even though it costs the Python
    process nothing). Write queries are counted with the rows/properties they wrote. Python peak
    memory comes from tracemalloc. Wall-clock time is recorded for the history charts, never gated.
  * ``cachegrind:<stage>`` -- CPU instructions of this Python process for ONE stage. Run under
    ``valgrind --tool=cachegrind --instr-at-start=no``; a tiny C helper (``vgmark.c``) switches
    instrumentation on for that stage only, so the stages before it run uninstrumented (several
    times faster) and the process stops right after it. One process per stage, because cachegrind
    reports a single total. Instruction counts repeat to ~0.1% run to run (fixed hash seed, no parse
    pool), unlike wall-clock time. (callgrind could split stages in one process, but its call-graph
    bookkeeping blows up on the Python interpreter: >4 GB and >10x slower.)

Prints one JSON object: ``{"stages": {stage: {metric: value}}}``.
"""

from __future__ import annotations

import contextlib
import ctypes
import gc
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc

STAGES = ("ingest_cold", "resync_noop", "resync_edit", "deep_prep", "deep", "embed", "queries",
          "tia_ingest", "tia_collect", "tia_select")  # tia_*: test-impact analysis, see tia.py
# Setup steps: run (and snapshotted) like a stage, but not measured or reported.
UNMEASURED = ("deep_prep",)

# The edit made between `resync_noop` and `resync_edit`: one body change and one new function in a
# Python file, plus a body change in a Go file -- the shape of an ordinary commit.
_EDITS = (
    ("pycore/ingest.py", "\n\ndef _bench_added(x):\n    return run_post_hooks(x)\n"),
    ("go/mux.go", "\n\nfunc benchAdded() int { return 1 }\n"),
)


class _StubEmbedder:
    """A deterministic stand-in for the embedding model: the embed stage measures Auryn's pipeline
    (documents, batching, vector writes, the vector and full-text indexes) and the search that uses
    it, not ONNX inference -- third-party, a ~300 MB download, and far too slow under valgrind. Small
    vectors from a hash of the text: cheap, so the stage's count is Auryn's work, and stable."""

    model_id = "bench-stub"
    dim = 16

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        import hashlib

        digest = hashlib.sha256(text.encode()).digest()
        return [b / 255.0 - 0.5 for b in digest[: self.dim]]


class _Marks:
    """Switches cachegrind instrumentation on for one stage; a no-op natively."""

    def __init__(self, lib: str | None, stage: str | None) -> None:
        self._lib = ctypes.CDLL(lib) if lib else None
        self.stage = stage

    def start(self, stage: str) -> None:
        if self._lib and stage == self.stage:
            self._lib.bench_start()

    def stop(self, stage: str) -> None:
        if self._lib and stage == self.stage:
            self._lib.bench_stop()


class _DbMeter:
    """Wraps the graph's query methods to count database work (native mode only)."""

    def __init__(self, graph) -> None:
        self.graph = graph
        self._lock = threading.Lock()  # Auryn reads fingerprints on a thread pool: += must not race
        self.reset()
        cls = type(graph)
        self._ro, self._q = cls.ro_query, cls.query
        meter = self

        def ro_query(g, q, params=None, *a, **kw):
            poll = "db.indexes()" in q and "status" in q
            try:
                res = meter._ro(g, q, params, *a, **kw)
            except Exception:
                if not poll:
                    with meter._lock:  # a query the server rejects is still a round trip it handled
                        meter.read_queries += 1
                raise
            if poll:
                # A readiness poll (GraphWriter.await_indexes waits for a background index build until
                # its `status` is OPERATIONAL): how many polls it takes depends on server timing, not on
                # the work, so it isn't counted -- on a loaded runner it was one more or one fewer
                # query run to run. (setup_schema's own db.indexes() read is real work and counts.)
                return res
            n = meter._profile(g, q, params)
            with meter._lock:
                meter.read_queries += 1
                meter.read_records += n
            if os.environ.get("BENCH_TRACE"):
                print(f"TRACE\t{n}\t{q[:160]!r}", file=sys.stderr)
            return res

        def query(g, q, params=None, *a, **kw):
            try:
                res = meter._q(g, q, params, *a, **kw)
            except Exception:
                # Counted too: e.g. an index create answered "already exists" -- a redundant round
                # trip a code change can add or remove, invisible if only successes counted.
                with meter._lock:
                    meter.write_queries += 1
                raise
            items = sum(int(getattr(res, stat, 0) or 0) for stat in (
                "nodes_created", "relationships_created", "properties_set", "nodes_deleted",
                "relationships_deleted"))
            with meter._lock:
                meter.write_queries += 1
                meter.write_items += items
            return res

        cls.ro_query, cls.query = ro_query, query

    def reset(self) -> None:
        self.read_queries = self.read_records = self.write_queries = self.write_items = 0
        self.profile_failures: list[str] = []

    def _profile(self, g, q, params) -> int:
        # A query the profiler can't take would count as zero work and hide a regression. It raises,
        # AND is remembered: Auryn's own code may catch the exception and carry on, so snapshot()
        # refuses to report counts that are missing a read.
        try:
            plan = g.profile(q, params)
        except Exception as e:
            with self._lock:
                self.profile_failures.append(f"{q[:120]!r}: {e}")
            raise
        total, stack = 0, [plan.structured_plan]
        while stack:
            op = stack.pop()
            total += int(getattr(op.profile_stats, "records_produced", 0) or 0)
            stack.extend(op.children)
        return total

    def snapshot(self) -> dict:
        if self.profile_failures:
            raise RuntimeError(f"couldn't profile {len(self.profile_failures)} read(s): {self.profile_failures[:3]}")
        return {"db_read_queries": self.read_queries, "db_read_records": self.read_records,
                "db_write_queries": self.write_queries, "db_write_items": self.write_items}


# Properties that differ between two identical runs: timestamps, measured test times (`test_secs`),
# and Auryn's internal `_`-prefixed bookkeeping (a `_fingerprint` hashes the absolute source path).
_VOLATILE = re.compile(r"(_at|_time|timestamp|_ts|mtime|_secs)$")


def _grow_interned_table() -> list[str]:
    """Python's interned-string table (a dict of every identifier of every module imported, and more)
    grows when it fills: ~1.9 MB at once at 2**17 slots, in whichever stage's window crosses the line.
    A change that adds a few names anywhere moves the crossing: one stage's peak memory +1.9 MB, the
    next one's as much less (#1410: TIA coverage collect +13.6%, select -3.9%). So make it grow here,
    before any window: intern strings (kept alive) until it does. A dict grows to hold three times
    what it holds then, so what it holds can double before it grows again -- room for every
    stage's imports and data (~10k strings) many times over. A growth is a jump in traced memory
    no batch of short strings makes."""
    held = getattr(sys, "getunicodeinternedsize", lambda: 50_000)()
    ballast: list[str] = []
    tracemalloc.start()
    try:
        last = tracemalloc.get_traced_memory()[0]
        while len(ballast) < 4 * held:  # (a growth is due well before: a safety stop)
            ballast += [sys.intern(f"bench-ballast-{len(ballast) + i}") for i in range(256)]
            now = tracemalloc.get_traced_memory()[0]
            if now - last > 256 * 1024:  # 256 short strings are ~20 KB; the table is >1 MB
                break
            last = now
    finally:
        tracemalloc.stop()
    return ballast


def _graph_hash(graph, roots: tuple[str, ...]) -> str:
    """A digest of the graph: labels, ids, edges and every property. Lets the report say "the output
    changed" next to a performance change, so a big drop in work isn't mistaken for a pure speedup.
    The working paths are replaced by a placeholder, so graphs built in different directories (the
    base's and the PR's; a stage restored from a snapshot made elsewhere) hash alike when they hold
    the same thing."""
    import hashlib

    def norm(props: dict) -> str:
        kept = {k: v for k, v in sorted(props.items()) if not (_VOLATILE.search(k) or k.startswith("_") or k == "embedding")}
        text = repr(kept)
        for root in sorted(roots, key=len, reverse=True):  # a longer path first: one may prefix another
            text = text.replace(root, "<root>")
        return text

    nodes = graph.ro_query("MATCH (n) RETURN labels(n), properties(n)").result_set
    edges = graph.ro_query("MATCH (a)-[r]->(b) RETURN a.id, type(r), b.id, properties(r)").result_set
    rows = [f"{sorted(lab)}{norm(p)}" for lab, p in nodes]
    rows += [f"{a}-{t}->{b}{norm(p)}" for a, t, b, p in edges]
    h = hashlib.sha256()
    for row in sorted(rows):
        h.update(row.encode())
    return h.hexdigest()[:16]


def _queries(server_factory, client, graph_name: str, ids: list[str]) -> int:
    """The agent-facing query workload, through the real MCP server. Returns answer bytes."""
    import asyncio

    import anyio.to_thread
    from mcp.client import Client

    # The MCP server runs each sync tool on a worker thread; run it inline instead, so the measured
    # work stays on one thread with one schedule (same tool code, no thread hand-off in the count).
    async def _inline(func, *args, **_kw):
        return func(*args)

    anyio.to_thread.run_sync = _inline
    from auryn.mcp import server as mcp_server

    mcp_server.get_embedder = lambda *_a, **_kw: _StubEmbedder()  # semantic search_code, deterministic

    server = server_factory(client, graph_name, tools="all")
    calls = [("locate", {"name": n}) for n in ("ingest_directory", "GraphWriter", "Handler", "resolve")]
    calls += [("search_code", {"query": q, "mode": "lexical"}) for q in ("graph writer", "parse file")]
    calls += [("search_code", {"query": q, "mode": m}) for q in ("route matching", "parse a version")
              for m in ("semantic", "hybrid")]
    calls += [("ask", {"query": q}) for q in ("who calls ingest_directory", "what does run_post_hooks call")]
    calls += [("related", {"node_id": i, "direction": "both"}) for i in ids[:12]]
    calls += [("related", {"node_id": i, "direction": "in", "edge_types": ["CALLS"], "max_depth": 3}) for i in ids[:1]]
    calls += [("path_between", {"from_id": ids[i], "to_id": ids[i + 1], "directed": False})
              for i in range(0, min(8, len(ids) - 1), 2)]
    calls += [("get_entities", {"ids": ids[:20], "fields": ["signature", "file_path", "line_start"]})]
    calls += [("get_entities", {"ids": ids[20:30] or ids[:10]})]

    async def run() -> int:
        total = 0
        async with Client(server) as c:
            for name, args in calls:
                # A tool error raises and fails the measurement: an error string counted as an answer
                # would make a broken tool look like a cheaper one.
                res = await c.call_tool(name, args)
                if getattr(res, "is_error", False):
                    raise RuntimeError(f"{name}({args}) failed: {res.content}")
                if name == "search_code" and args["mode"] != "lexical":
                    # search_code degrades to an empty answer instead of erroring (an index still
                    # building, a failed vector query): on this corpus that's a broken search, not less work
                    payload = json.loads("".join(getattr(p, "text", "") or "" for p in res.content))
                    if not payload.get("results"):
                        raise RuntimeError(f"search_code({args}) found nothing: {payload.get('hint', '')}")
                total += sum(len((getattr(p, "text", "") or "").encode()) for p in res.content)
        return total

    return asyncio.run(run())


def _room_for_names() -> list[str]:
    """Python keeps the names in the code it loads in one table for the whole process, and doubles it when it
    is full: 2 MB at once, in whichever stage adds the name that fills it. A change that loads a few more names
    moves that to an earlier stage, which then reads as a regression. So fill it before the first stage, far
    enough that no run doubles it again; it stays that large while these names are alive."""
    return [sys.intern(f"bench name {i}") for i in range(360_000)]


def main() -> None:
    mode, corpus_src, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
    # "native" runs every stage; "native:<stage>" / "cachegrind:<stage>" run one stage (from the
    # previous stage's snapshot when BENCH_RESTORE is set).
    kind, _, measured = mode.partition(":")
    measured = measured or None
    marks = _Marks(os.environ.get("BENCH_VGMARK") if kind == "cachegrind" else None, measured)

    prelude = os.environ.get("BENCH_PRELUDE")
    if prelude:  # e.g. the self-test injecting a known regression (tests/benchmarks_ci)
        exec(compile(pathlib.Path(prelude).read_text(), prelude, "exec"), {"__name__": "bench_prelude"})  # noqa: S102

    from auryn.core.graph_client import GraphWriter, _connect_embedded
    from auryn.core.ingest import ingest_directory
    from auryn.mcp.server import create_server

    # A FIXED working path when given: a random temp path is a string that lands in the graph and in
    # hashed sets, so it would perturb iteration order -- and with it the counts -- run to run.
    work = pathlib.Path(os.environ.get("BENCH_WORKDIR") or tempfile.mkdtemp(prefix="auryn-bench-"))
    home = pathlib.Path(os.environ["AURYN_HOME"])
    if work.exists():
        shutil.rmtree(work)
    corpus = work / "corpus"
    deep_corpus = work / "deep"
    # Snapshots (see run.py): the native pass saves the state after every stage into BENCH_SNAPSHOTS;
    # a cachegrind process restores the previous stage's (BENCH_RESTORE) and runs only its own stage,
    # instead of replaying every earlier one under valgrind. Like a real `auryn sync`, it starts cold.
    snapshots = os.environ.get("BENCH_SNAPSHOTS")
    restore = os.environ.get("BENCH_RESTORE")
    if restore:
        shutil.copytree(pathlib.Path(restore) / "work", work)
        shutil.rmtree(home, ignore_errors=True)
        shutil.copytree(pathlib.Path(restore) / "home", home)
    else:
        work.mkdir(parents=True)
        (work / ".origin").write_text(str(work))  # travels with snapshots: see _graph_hash
        # Fixed dates: the commit's sha lands in the graph (`base_commit`), so it must repeat.
        genv = dict(os.environ, GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
        for src, dst in ((pathlib.Path(corpus_src) / "main", corpus), (pathlib.Path(corpus_src) / "deep", deep_corpus)):
            shutil.copytree(src, dst)
            git = ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.com", "-C", str(dst)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "-A"], check=True)
            subprocess.run([*git, "commit", "-qm", "corpus"], check=True, env=genv)
    # The test-impact projects (tia.py): their own repos and graphs, set up with the corpus.
    from tia import STAGES as TIA_STAGES
    from tia import Tia

    tia = Tia(work, pathlib.Path(corpus_src))
    if tia.present and not restore:
        tia.setup()
    # The deep stage's SCIP indexers are replayed from pinned indexes (scip_tool.py), overriding any
    # indexer a developer has configured -- except in scip_tool.py's record mode, which set its own.
    import scip_tool

    for var, path in scip_tool.wrappers(work / "bin").items():
        if not os.environ.get("BENCH_SCIP_RECORD"):
            os.environ[var] = path

    client = _connect_embedded(str(work / "db.rdb"))
    graph = client.select_graph("bench")
    writer = GraphWriter(graph)
    # The deep project gets its own graph: it slices the same repos as main/, and in one graph their
    # duplicate definitions would turn the deep stage into a cross-repo linking exercise.
    deep_graph = client.select_graph("bench_deep")
    deep_writer = GraphWriter(deep_graph)
    meter = _DbMeter(graph) if kind == "native" else None
    names = _room_for_names() if meter else []  # noqa: F841 -- held to the end of the run

    def ingest(path: pathlib.Path = corpus, project: str = "bench", deep: str = "off", into=writer) -> None:
        report = ingest_directory(into, str(path), project_name=project, deep=deep, embed="off",
                                  auto_install=False, cache_root=work / "cache")
        # A failed language or post-ingest hook is reported, not raised -- and would read as less work.
        # (No getattr defaults: if the report's shape changes, this should break loudly, not go quiet.)
        failed = [(lr.language, lr.error) for lr in report.languages if lr.error]
        failed += [(name, r["error"]) for name, r in report.enrichments.items() if isinstance(r, dict) and r.get("error")]
        if failed:
            raise RuntimeError(f"ingest failed for {failed}")

    def run(stage: str):
        if stage in TIA_STAGES:
            return {"tia_ingest": tia.ingest, "tia_collect": tia.collect, "tia_select": tia.select}[stage]()
        if stage == "queries":
            return _queries(create_server, client, "bench", ids)
        if stage == "deep_prep":  # the deep project's fast pass, so `deep` measures only the deep pass
            return ingest(deep_corpus, "bench-deep", into=deep_writer)
        if stage == "deep":
            ingest(deep_corpus, "bench-deep", deep="inline", into=deep_writer)
            if os.environ.get("BENCH_REQUIRE_DEEP"):
                # A deep pass that silently fell back to fast would read as a big "improvement": on
                # the real corpus (whose indexes are pinned) every project must have gone deep.
                depths = dict(deep_graph.ro_query("MATCH (p:Project) RETURN p.id, p.depth").result_set)
                expected = {f"{lang}://bench-deep" for lang in ("go", "rust", "ts")}
                if set(depths) != expected or any(d != "deep" for d in depths.values()):
                    raise RuntimeError(f"the deep pass didn't take: expected {sorted(expected)} all deep, got {depths}")
            return None
        if stage == "embed":
            from auryn.core.embeddings.worker import embed_graph

            stats = embed_graph(writer, _StubEmbedder())
            # A pass that embedded nothing, or whose index never came up, would read as less work.
            if not stats.embedded or not stats.index_ready:
                raise RuntimeError(f"the embed pass didn't take: {stats.to_dict()}")
            return stats
        return ingest()

    def edit() -> None:
        for rel, text in _EDITS:
            with open(corpus / rel, "a") as fh:
                fh.write(text)

    results: dict[str, dict] = {}
    ids: list[str] = []
    interned_ballast = _grow_interned_table()  # noqa: F841 (kept alive to the end)
    to_run = [measured] if (measured and restore) else list(STAGES)
    last = os.environ.get("BENCH_LAST_STAGE")  # run.py --stages: nothing after the last stage it measures
    if last in to_run:
        to_run = to_run[:to_run.index(last) + 1]
    if not tia.present:  # a corpus without test-impact projects (an older one; a test's)
        if os.environ.get("BENCH_REQUIRE_TIA"):  # run.py, on the PR's side: they must run
            raise SystemExit(f"{corpus_src}: no test-impact projects (tia/): the TIA stages can't be skipped here")
        to_run = [s for s in to_run if s not in TIA_STAGES]
    # On the base side (run.py --tia-optional), a TIA stage that fails -- an older Auryn without some
    # command the stages use -- drops the TIA stages from the baseline, not every other stage's: the
    # rest is still compared. On the PR's side a failure fails the run, as for any stage.
    tia_optional = bool(os.environ.get("BENCH_TIA_OPTIONAL"))
    for stage in to_run:
        try:
            if stage == "resync_edit":
                edit()
            if stage == "queries":
                ids = [r[0] for r in graph.ro_query(
                    "MATCH (n) WHERE n:Function OR n:Method RETURN n.id ORDER BY n.id").result_set]
                ids = ids[::7] if len(ids) > 70 else ids  # an even sample on the real corpus; all of a tiny one
            # The TIA stages' database work goes through the CLI's own client, metered apart (tia.py).
            if stage in TIA_STAGES and tia.client is None:
                tia.start(_DbMeter if meter else None)  # before the window: starting a server is no stage's work
            stage_meter = (tia.meter if stage in TIA_STAGES else meter) if meter else None
            if stage_meter:
                stage_meter.reset()
                tracemalloc.start()
            # The garbage collector fires on allocation counts, which drift with timing (how a socket read
            # happens to chunk), and one extra full collection is ~4% of a stage. So: start each stage from
            # a frozen heap with automatic collection off, and pay for the stage's garbage with ONE
            # explicit collection at its end, inside the measured window.
            gc.collect()
            gc.freeze()
            gc.disable()
            started = time.perf_counter()
            marks.start(stage)
            answer = run(stage)
            gc.collect()
            marks.stop(stage)
            gc.enable()
            gc.unfreeze()
            wall = time.perf_counter() - started
            if stage_meter:
                _cur, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                counts = stage_meter.snapshot()  # raises on an unprofiled read, in a setup step too
            if meter and stage not in UNMEASURED:
                results[stage] = {**counts, "py_peak_bytes": peak, "wall_s": round(wall, 4)}
                if stage == "queries":
                    results[stage]["answer_bytes"] = answer
                if stage == "tia_select":
                    answer = tia.missed(answer)  # the suite at each scenario: after the window, not measured
                if stage in TIA_STAGES:
                    results[stage].update(answer)
                    if stage != "tia_select":
                        origin = (work / ".origin").read_text()
                        results[stage]["graph_hash"] = "".join(
                            _graph_hash(g, tuple(dict.fromkeys((origin, str(work))))) for g in tia.graphs())
                if stage in ("ingest_cold", "resync_edit", "deep", "embed"):
                    origin = (work / ".origin").read_text()
                    results[stage]["graph_hash"] = _graph_hash(deep_graph if stage == "deep" else graph,
                                                               tuple(dict.fromkeys((origin, str(work)))))
            if snapshots:
                client.connection.save()
                tia.save()
                shutil.copytree(work, pathlib.Path(snapshots) / stage / "work")
                home.mkdir(parents=True, exist_ok=True)  # Auryn creates it lazily; snapshot it either way
                shutil.copytree(home, pathlib.Path(snapshots) / stage / "home")
            if stage == measured:
                break  # nothing after the measured stage matters to this process
        except Exception as e:
            if not (tia_optional and stage in TIA_STAGES):
                raise
            # Back to a clean state, and nothing of the failed stage kept.
            gc.enable()
            gc.unfreeze()
            if tracemalloc.is_tracing():
                tracemalloc.stop()
            results.pop(stage, None)
            print(f"bench: {stage} failed on this side, test-impact stages left out: {e}", file=sys.stderr)
            break

    tia.stop()
    with contextlib.suppress(Exception):
        client.connection.shutdown(nosave=True)
    pathlib.Path(out_path).write_text(json.dumps({"stages": results}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
