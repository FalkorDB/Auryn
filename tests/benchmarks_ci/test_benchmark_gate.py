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
# A test-impact project (the tia_* stages): a module, its tests, and two changes -- a bug that breaks
# two of the three tests, and a comment that should select nothing.
_TIA_SCENARIOS = [
    {"name": "bug-add", "project": "py", "edits": [["calc.py", "    return a + b\n", "    return a - b\n"]], "why": ""},
    {"name": "comment", "project": "py", "edits": [["calc.py", "    return -x\n", "    # a comment\n    return -x\n"]],
     "why": ""},
]
_CORPUS = {
    **{f"main/{rel}": text for rel, text in _MAIN.items()},
    "tia/py/pytest.ini": "[pytest]\n",
    "tia/py/calc.py": "def add(a, b):\n    return a + b\n\n\ndef double(x):\n    return add(x, x)\n\n\n"
                      "def neg(x):\n    return -x\n",
    "tia/py/test_calc.py": "from calc import add, double, neg\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
                           "def test_double():\n    assert double(4) == 8\n\n\ndef test_neg():\n    assert neg(1) == -1\n",
    "tia/scenarios.json": json.dumps(_TIA_SCENARIOS),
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
# Test-impact regressions: one more test selected for every change (over-selection), and a selection
# that leaves everything out (missed tests).
_OVERSELECT = """
from auryn.core import test_impact as ti
_real = ti.select_tests
def select_tests(*a, **kw):
    sel = _real(*a, **kw)
    sel.tests.setdefault("test_calc.py::test_neg", ["injected"])
    return sel
ti.select_tests = select_tests
"""
_MISS = _OVERSELECT.replace('sel.tests.setdefault("test_calc.py::test_neg", ["injected"])', "sel.tests.clear()")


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
               PYTHONDONTWRITEBYTECODE="1", **extra)
    # The tia stages run the project's tests with `python` from PATH (as run.py arranges): this one.
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).absolute().parent), env.get("PATH", "")])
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
                     "answer_bytes", "graph_hash", "test_runs", "tests_selected", "tests_missed")
    for stage, metrics in first["stages"].items():
        for name in deterministic:
            if name in metrics:
                assert metrics[name] == second["stages"][stage][name], (stage, name)
    assert first["stages"]["ingest_cold"]["db_write_items"] > 0
    assert first["stages"]["queries"]["answer_bytes"] > 0
    tia = first["stages"]
    assert tia["tia_collect"]["test_runs"] == 3
    assert tia["tia_select"]["scenarios"] == {
        "bug-add": {"selected": 2, "run_all": False, "failing": 2, "missed": []},
        "comment": {"selected": 0, "run_all": False, "failing": 0, "missed": []}}
    assert tia["tia_select"]["tests_selected"] == 2 and tia["tia_select"]["tests_missed"] == 0
    assert not [r for r in compare.compare(first, second) if r.status == "regression"]

    # A stage restored from a snapshot into another directory (how run.py's cachegrind processes
    # start) reads and answers exactly what the stage did in place.
    chain = ("ingest_cold", "resync_noop", "resync_edit", "deep_prep", "deep", "embed", "queries",
             "tia_ingest", "tia_collect", "tia_select")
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

    # Test-impact: one more test selected is a regression; a failing test left out breaks the gate
    # outright -- with no baseline, and with the acceptance label.
    snap = str(tmp_path / "snaps" / "tia_collect")
    over = _run(corpus, tmp_path, "over", prelude=_OVERSELECT, mode="native:tia_select", BENCH_RESTORE=snap)
    rows = {(r.stage, r.metric): r.status for r in compare.compare(first, over)}
    assert rows[("tia_select", "tests_selected")] == "regression"
    assert rows[("tia_select", "tests_missed")] == "ok"
    miss = _run(corpus, tmp_path, "miss", prelude=_MISS, mode="native:tia_select", BENCH_RESTORE=snap)
    assert miss["stages"]["tia_select"]["scenarios"]["bug-add"]["missed"] == ["test_calc.py::test_add",
                                                                             "test_calc.py::test_double"]
    (tmp_path / "miss.json").write_text(json.dumps(miss))
    assert compare.main(["--head", str(tmp_path / "miss.json"), "--accept"]) == 1

    # The base side (--tia-optional): a TIA stage that breaks leaves out the TIA stages, not the baseline.
    broken = _OVERSELECT.replace("sel = _real(*a, **kw)", "raise RuntimeError('an older Auryn')")
    base = _run(corpus, tmp_path, "base-broken", prelude=broken, BENCH_TIA_OPTIONAL="1")["stages"]
    assert "tia_select" not in base and "tia_collect" in base and "queries" in base
    # ...and so does one that breaks after the stage ran: running the suite at a scenario's commit.
    late = "import tia\ndef missed(self, result):\n    raise RuntimeError('go build failed')\ntia.Tia.missed = missed\n"
    base = _run(corpus, tmp_path, "base-late", prelude=late, BENCH_TIA_OPTIONAL="1")["stages"]
    assert "tia_select" not in base and "tia_collect" in base


def _result(**stages):
    return {"env": {"instructions": True}, "stages": stages}


def test_no_stage_pays_for_pythons_table_of_names_doubling():
    """The most memory one more name takes, over 150,000 of them: a doubling of the table, or a few KB once the
    harness has made room."""
    script = f"""
import importlib.util, sys, tracemalloc
spec = importlib.util.spec_from_file_location("harness", {str(HARNESS)!r})
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)
room = harness._room_for_names() if sys.argv[1] == "room" else []
kept, most = [None] * 150_000, 0
tracemalloc.start()
before = tracemalloc.get_traced_memory()[0]
for i in range(len(kept)):
    kept[i] = sys.intern(f"a name of the run {{i}}")
    now = tracemalloc.get_traced_memory()[0]
    most, before = max(most, now - before), now
print(most)
"""
    most = {arg: int(subprocess.run([sys.executable, "-c", script, arg], check=True, capture_output=True,
                                    text=True).stdout) for arg in ("none", "room")}
    assert most["none"] > 1_500_000 and most["room"] < 100_000, most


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


def test_tests_run_and_selected_gate_on_any_growth_and_a_miss_is_never_accepted(tmp_path):
    base = _result(tia_collect={"test_runs": 190}, tia_select={"tests_selected": 67, "tests_missed": 0})
    head = _result(tia_collect={"test_runs": 191}, tia_select={"tests_selected": 66, "tests_missed": 0})
    status = {r.metric: r.status for r in compare.compare(base, head)}
    assert status == {"test_runs": "regression", "tests_selected": "improvement", "tests_missed": "ok"}
    head["stages"]["tia_select"]["tests_missed"] = 1
    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "h.json").write_text(json.dumps(head))
    args = ["--base", str(tmp_path / "b.json"), "--head", str(tmp_path / "h.json")]
    assert compare.main([*args, "--accept"]) == 1
    assert compare.main(["--head", str(tmp_path / "h.json")]) == 1  # no baseline: still fails
    del head["stages"]["tia_select"]["tests_missed"]  # lost on the PR: the label can't accept that either
    (tmp_path / "h.json").write_text(json.dumps(head))
    assert compare.main([*args, "--accept"]) == 1
    text = compare.render(compare.compare(base, head), base_ok=True, accepted=True, changed=[], head_env={})
    assert "Not measured: tia_select tests_missed" in text and "regression(s), accepted" not in text
    head["stages"]["tia_select"]["tests_missed"] = 1
    rows = compare.compare(base, head)
    text = compare.render(rows, base_ok=True, accepted=True, changed=[], head_env={"instructions": True},
                          head_scenarios={"bug": {"selected": 0, "failing": 1, "missed": ["t.py::test_x"]}})
    assert "failing test(s) not selected" in text and "`t.py::test_x`" in text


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
    base = {"env": {"valgrind": "valgrind-3.22.0"}, "stages": {"ingest_cold": {"instructions": 1_000_000_000},
                                                               "tia_collect": {"runner_instructions": 10**11}}}
    head = {"env": {"valgrind": "valgrind-3.23.0"}, "stages": {"ingest_cold": {"instructions": 2_000_000_000},
                                                               "tia_collect": {"runner_instructions": 2 * 10**11}}}
    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "h.json").write_text(json.dumps(head))
    assert compare.main(["--base", str(tmp_path / "b.json"), "--head", str(tmp_path / "h.json")]) == 0


def test_a_test_erroring_in_a_fixture_counts_as_failing(tmp_path):
    spec = importlib.util.spec_from_file_location("bench_tia", ROOT / "benchmarks" / "ci" / "tia.py")
    tia = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "benchmarks" / "ci"))
    try:
        spec.loader.exec_module(tia)
    finally:
        sys.path.pop(0)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_x.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\ndef broken():\n    raise RuntimeError('setup')\n\n"
        "@pytest.fixture\ndef broken_after():\n    yield\n    raise RuntimeError('teardown')\n\n"
        "def test_ok():\n    pass\n\n"
        "def test_fails():\n    assert False\n\n"
        "def test_setup(broken):\n    pass\n\n"
        "def test_teardown(broken_after):\n    pass\n")
    assert tia._failing(tmp_path) == ["test_x.py::test_fails", "test_x.py::test_setup", "test_x.py::test_teardown"]


def test_a_stage_process_without_an_instruction_count_is_broken_not_zero(tmp_path):
    spec = importlib.util.spec_from_file_location("bench_run", ROOT / "benchmarks" / "ci" / "run.py")
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    (tmp_path / "cg-tia_collect.1.out").write_text("cmd: python harness.py cachegrind\n")  # no summary
    (tmp_path / "cg-tia_collect.2.out").write_text("cmd: python -m pytest\nsummary: 500\n")
    (tmp_path / "cg-tia_collect.3.out").write_text("cmd: python -c pass\n")  # a child that never switched on
    with pytest.raises(RuntimeError, match="no instruction count"):
        run._split_children(tmp_path, "tia_collect")
    (tmp_path / "cg-tia_collect.1.out").write_text("cmd: python harness.py cachegrind\nsummary: 100\n")
    assert run._split_children(tmp_path, "tia_collect") == (100, 500)
    (tmp_path / "cg-tia_collect.2.out").unlink()
    with pytest.raises(RuntimeError, match="no test process"):
        run._split_children(tmp_path, "tia_collect")


def test_junit_failures_are_named_as_auryn_names_them(tmp_path):
    spec = importlib.util.spec_from_file_location("bench_tia", ROOT / "benchmarks" / "ci" / "tia.py")
    tia = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tia)

    (tmp_path / "TEST-org.ex.FooTest.xml").write_text(
        '<testsuite><testcase classname="org.ex.FooTest" name="ok()"/>'
        '<testcase classname="org.ex.FooTest" name="broken()"><failure/></testcase>'
        '<testcase classname="org.ex.FooTest$Inner" name="param(String)[2]"><error/></testcase>'
        '<testcase classname="Plain" name="p()"><failure/></testcase></testsuite>')
    assert tia._junit_failures(tmp_path) == [
        "src/test/java/Plain.java::Plain::p",
        "src/test/java/org/ex/FooTest.java::FooTest::Inner::param",
        "src/test/java/org/ex/FooTest.java::FooTest::broken",
    ]


def test_a_run_of_some_stages_stops_after_the_last_one(corpus, tmp_path):
    """run.py --stages: the native pass runs every stage up to the last one measured, no further."""
    stages = _run(corpus, tmp_path, "until", BENCH_LAST_STAGE="resync_noop")["stages"]
    assert sorted(stages) == ["ingest_cold", "resync_noop"]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the recorder needs sys.monitoring")
def test_a_stage_records_the_auryn_code_its_window_runs(corpus, tmp_path):
    """stage_cov.py: a stage's coverage of packages/*/src, in its own process (and its children's)."""
    env = dict(os.environ, BENCH_CORPUS=str(corpus), BENCH_COV_CACHE=str(tmp_path / "cache"))
    env.pop("PYTEST_ADDOPTS", None)
    files = {}
    for stage in ("ingest_cold", "startup"):
        out = tmp_path / f"{stage}.lcov"
        res = subprocess.run([sys.executable, str(ROOT / "benchmarks" / "ci" / "stage_cov.py"),
                              f"benchmarks/ci/stage_cov.py::{stage}", str(out)], env=env, capture_output=True,
                             text=True, timeout=300, check=False)
        assert res.returncode == 0, res.stderr[-3000:]
        files[stage] = {ln[3:] for ln in out.read_text().splitlines() if ln.startswith("SF:")}
    assert "packages/core/src/auryn/core/ingest.py" in files["ingest_cold"]
    # the startup probe runs the hook's own path (auryn/__main__.py -> nudge_hook), not the CLI
    assert {"packages/core/src/auryn/__main__.py", "packages/core/src/auryn/core/nudge_hook.py"} <= files["startup"]
    assert "packages/core/src/auryn/cli.py" not in files["startup"]
    assert all(f.startswith("packages/") and "/src/" in f for fs in files.values() for f in fs)
