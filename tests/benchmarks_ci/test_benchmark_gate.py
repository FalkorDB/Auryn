"""The CI benchmark gate (benchmarks/ci): its metrics repeat exactly, and it catches a real regression.

Runs the harness natively (no valgrind) on a tiny inline corpus, so it covers the database/answer
metrics end to end; the instruction counts need valgrind and are exercised by the `bench` workflow.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

# The harness runs on embedded FalkorDB, which the backend-free (Windows) job doesn't install.
pytest.importorskip("redislite.falkordb_client")

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "benchmarks" / "ci" / "harness.py"


def _load_compare():
    spec = importlib.util.spec_from_file_location("bench_compare", ROOT / "benchmarks" / "ci" / "compare.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


compare = _load_compare()

# The harness's edit stage appends to main/pycore/ingest.py and main/go/mux.go, so the tiny corpus
# provides both. deep/ is the deep stage's project; the pinned SCIP indexes don't describe it, so the
# deep pass resolves nothing here -- the stage still runs end to end, which is what this test needs.
_MAIN = {
    "pycore/ingest.py": (
        "def run_post_hooks(x):\n    return helper(x)\n\n\n"
        "def helper(x):\n    return x + 1\n\n\n"
        "def ingest_directory(path):\n    return run_post_hooks(path)\n"
    ),
    "pycore/graph.py": (
        "from ingest import ingest_directory\n\n\n"
        "class GraphWriter:\n    def write(self, rows):\n        return ingest_directory(rows)\n\n"
        "    def resolve(self, name):\n        return self.write([name])\n"
    ),
    "go/mux.go": "package mux\n\nfunc Handler() int { return resolve() }\n\nfunc resolve() int { return 1 }\n",
    # Enough call-graph mass that the queries stage does measurable work (a chain of 60 functions).
    **{f"pycore/chain{m}.py": "".join(
        f"def f{m}_{i}(x):\n    return f{m}_{i + 1}(x)\n\n\n" for i in range(20)) + f"def f{m}_20(x):\n    return x\n"
       for m in range(3)},
}
_CORPUS = {
    **{f"main/{rel}": text for rel, text in _MAIN.items()},
    "deep/go/go.mod": "module example.com/mux\n\ngo 1.20\n",
    "deep/go/mux.go": "package mux\n\nfunc Handler() int { return resolve() }\n\nfunc resolve() int { return 1 }\n",
}

# A known regression, injected through BENCH_PRELUDE: every `related` call also scans the whole graph
# -- the shape of the planner regression #920 removed (an all-node scan per lookup).
_INJECT = """
from auryn.core import graph_queries as gq
_real = gq.related
def related(graph, *a, **kw):
    graph.ro_query("MATCH (n) WHERE n.id IS NOT NULL RETURN count(n)")  # visits every node
    return _real(graph, *a, **kw)
gq.related = related
"""


@pytest.fixture
def corpus(tmp_path):
    root = tmp_path / "corpus"
    for rel, text in _CORPUS.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _run(corpus: Path, tmp_path: Path, name: str, prelude: str | None = None, mode: str = "native",
         **extra: str) -> dict:
    env = dict(os.environ, PYTHONHASHSEED="0", AURYN_PARSE_WORKERS="1", AURYN_AUTO_INSTALL="0",
               AURYN_EMBED="0", AURYN_HOME=str(tmp_path / f"home-{name}"), BENCH_WORKDIR=str(tmp_path / f"w-{name}"),
               **extra)
    if prelude:
        (tmp_path / "prelude.py").write_text(prelude)
        env["BENCH_PRELUDE"] = str(tmp_path / "prelude.py")
    out = tmp_path / f"{name}.json"
    res = subprocess.run([sys.executable, str(HARNESS), mode, str(corpus), str(out)], env=env,
                         capture_output=True, text=True, timeout=300, check=False)
    assert res.returncode == 0, res.stderr[-3000:]
    return {"env": {}, "stages": json.loads(out.read_text())["stages"]}


def test_metrics_repeat_and_an_injected_regression_fails_the_gate(corpus, tmp_path):
    first = _run(corpus, tmp_path, "a", BENCH_SNAPSHOTS=str(tmp_path / "snaps"))
    second = _run(corpus, tmp_path, "b")
    deterministic = ("db_read_queries", "db_read_records", "db_write_queries", "db_write_items",
                     "answer_bytes", "graph_hash")
    for stage, metrics in first["stages"].items():
        for name in deterministic:
            if name in metrics:
                assert metrics[name] == second["stages"][stage][name], (stage, name)
    assert first["stages"]["ingest_cold"]["db_write_items"] > 0
    assert first["stages"]["queries"]["answer_bytes"] > 0
    assert not [r for r in compare.compare(first, second) if r.status == "regression"]

    # A stage restored from a snapshot into another directory (how run.py's cachegrind processes
    # start) reads and answers exactly what the stage did in place.
    chain = ("ingest_cold", "resync_noop", "resync_edit", "deep_prep", "deep", "embed", "queries")
    for previous, stage in itertools.pairwise(chain):
        if stage == "deep_prep":
            continue  # a setup step, not measured
        moved = _run(corpus, tmp_path, f"moved-{stage}", mode=f"native:{stage}",
                     BENCH_RESTORE=str(tmp_path / "snaps" / previous))["stages"][stage]
        for name in ("db_read_queries", "db_read_records", "db_write_queries", "answer_bytes", "graph_hash"):
            if name in moved:
                assert moved[name] == first["stages"][stage][name], (stage, name)

    slow = _run(corpus, tmp_path, "slow", prelude=_INJECT)
    regressed = {(r.stage, r.metric) for r in compare.compare(first, slow) if r.status == "regression"}
    assert ("queries", "db_read_records") in regressed
    assert compare.output_changed(first, slow) == []  # same graph: a pure performance regression


def _result(**stages):
    return {"env": {"instructions": True}, "stages": stages}


def test_gate_thresholds_floors_and_acceptance(tmp_path):
    base = _result(ingest_cold={"instructions": 1_000_000_000, "db_read_queries": 3, "wall_s": 1.0})
    # +15% instructions (over threshold AND floor) regresses; 3 -> 4 queries is +33% but under the floor;
    # wall time is never gated.
    head = _result(ingest_cold={"instructions": 1_150_000_000, "db_read_queries": 4, "wall_s": 9.0})
    status = {r.metric: r.status for r in compare.compare(base, head)}
    assert status == {"instructions": "regression", "db_read_queries": "ok", "wall_s": "info"}

    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "h.json").write_text(json.dumps(head))
    args = ["--base", str(tmp_path / "b.json"), "--head", str(tmp_path / "h.json")]
    assert compare.main(args) == 1
    assert compare.main([*args, "--accept"]) == 0
    # No usable baseline (the base commit couldn't be measured) never fails.
    assert compare.main(["--base", str(tmp_path / "missing.json"), "--head", str(tmp_path / "h.json")]) == 0


def test_growth_from_zero_and_a_lost_metric_fail_the_gate():
    base = _result(resync_noop={"db_write_queries": 0, "db_read_records": 2_000},
                   startup={"instructions": 1_000_000_000})
    head = _result(resync_noop={"db_write_queries": 51, "db_read_records": 2_000})  # startup lost
    status = {(r.stage, r.metric): r.status for r in compare.compare(base, head)}
    assert status == {("resync_noop", "db_write_queries"): "regression",
                      ("resync_noop", "db_read_records"): "ok",
                      ("startup", "instructions"): "missing"}
    # ...but a few units from zero stays under the noise floor
    head["stages"]["resync_noop"]["db_write_queries"] = 3
    assert [r.status for r in compare.compare(base, head) if r.metric == "db_write_queries"] == ["ok"]


def test_improvement_and_history_format():
    base = _result(queries={"answer_bytes": 100_000})
    head = _result(queries={"answer_bytes": 50_000})
    assert [r.status for r in compare.compare(base, head)] == ["improvement"]
    assert compare.history(head) == [{"name": "Agent queries (MCP) — Answer size", "unit": "bytes", "value": 50_000}]


def test_growth_from_zero_renders_as_from_zero():
    base = _result(resync_noop={"db_write_queries": 0})
    head = _result(resync_noop={"db_write_queries": 51})
    rows = compare.compare(base, head)
    text = compare.render(rows, base_ok=True, accepted=False, changed=[], head_env={"instructions": True})
    assert "| from 0 |" in text and "🔴" in text


def test_a_missing_or_shallow_deep_project_fails_the_run(corpus, tmp_path):
    # This tiny corpus has only a Go deep project, so the guard (run.py sets it for the real corpus)
    # fails on the missing Rust/TypeScript projects: a skipped language must fail, not read as less
    # work. (The shallow-project half is exercised on CI: drop a pinned index and the run fails.)
    env = dict(os.environ, PYTHONHASHSEED="0", AURYN_PARSE_WORKERS="1", AURYN_AUTO_INSTALL="0", AURYN_EMBED="0",
               AURYN_HOME=str(tmp_path / "home"), BENCH_WORKDIR=str(tmp_path / "w"), BENCH_REQUIRE_DEEP="1")
    res = subprocess.run([sys.executable, str(HARNESS), "native:deep", str(corpus), str(tmp_path / "o.json")],
                         env=env, capture_output=True, text=True, timeout=300, check=False)
    assert res.returncode != 0 and "the deep pass didn't take" in res.stderr


def test_instructions_are_not_compared_across_valgrind_versions(tmp_path):
    base = {"env": {"valgrind": "valgrind-3.22.0"}, "stages": {"ingest_cold": {"instructions": 1_000_000_000}}}
    head = {"env": {"valgrind": "valgrind-3.23.0"}, "stages": {"ingest_cold": {"instructions": 2_000_000_000}}}
    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "h.json").write_text(json.dumps(head))
    assert compare.main(["--base", str(tmp_path / "b.json"), "--head", str(tmp_path / "h.json")]) == 0
