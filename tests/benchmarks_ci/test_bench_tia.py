"""Test-impact analysis of the bench: its stages as tests (benchmarks/ci/stage_cov.py), the stages a
change measures (.github/scripts/bench_stages.py), and a run or a gate of only some stages."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / "benchmarks" / "ci"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


bench_stages = _load("bench_stages", ROOT / ".github" / "scripts" / "bench_stages.py")
stage_cov = _load("stage_cov", CI / "stage_cov.py")
run = sys.modules["run"]  # stage_cov imports benchmarks/ci/run.py
compare = _load("bench_compare_tia", CI / "compare.py")

ALL = list(bench_stages.STAGES)


def _ids(*stages: str) -> list[str]:
    return [bench_stages.STAGE_ID + s for s in stages]


# -- the stages a change measures -------------------------------------------------------------------
def test_the_stages_are_the_benchs_measured_ones():
    assert sorted(bench_stages.STAGES) == sorted(stage_cov.MEASURED) == sorted(run.MEASURED)
    assert [s for s in stage_cov.MEASURED if s != "startup"] == [s for s in run.STAGES if s not in run.UNMEASURED]
    assert [bench_stages.STAGE_ID + s for s in stage_cov.MEASURED] == stage_cov.stage_ids()


@pytest.mark.parametrize("changed", [["README.md"], ["docs/guide.md", "LICENSE"], [".github/workflows/lint.yml"],
                                     [".github/scripts/shard_tests.py", ".gitignore"]])
def test_a_docs_or_ci_only_change_measures_nothing(changed):
    assert bench_stages.select([], True, changed) == []  # even when the suite runs whole


@pytest.mark.parametrize("changed", [["uv.lock"], ["pyproject.toml"], ["packages/core/pyproject.toml"],
                                     ["benchmarks/ci/README.md"], [".github/workflows/bench.yml"],
                                     ["tests/x.py", "benchmarks/ci/corpus.py"]])
def test_what_every_stage_runs_on_measures_every_stage(changed):
    assert bench_stages.select(_ids("startup"), False, changed) == ALL


def test_no_usable_selection_measures_every_stage():
    py = ["packages/core/src/auryn/core/ingest.py"]
    assert bench_stages.select(_ids("startup"), True, py) == ALL       # run-all, or the action failed
    assert bench_stages.select(_ids("startup"), False, None) == ALL    # the files unknown
    assert bench_stages.select([], False, [f"packages/x/src/f{i}.js" for i in range(3000)]) == ALL


def test_lineage_a_stage_brings_the_stages_that_start_from_what_it_leaves():
    src = ["packages/core/src/auryn/core/ingest.py"]
    assert bench_stages.select(_ids("ingest_cold"), False, src) == [
        "ingest_cold", "resync_noop", "resync_edit", "embed", "queries"]
    assert bench_stages.select(_ids("resync_edit"), False, src) == ["resync_edit", "embed", "queries"]
    assert bench_stages.select(_ids("tia_collect"), False, src) == ["tia_collect", "tia_select"]
    assert bench_stages.select(_ids("deep", "startup"), False, src) == ["deep", "startup"]
    assert bench_stages.select(_ids("queries", "tia_ingest"), False, src) == [
        "queries", "tia_ingest", "tia_collect", "tia_select"]


def test_other_tests_are_not_stages_and_code_no_stage_runs_measures_nothing():
    selected = ["tests/core/test_ingest.py::test_x", *_ids("embed")]
    assert bench_stages.select(selected, False, ["packages/core/src/auryn/core/x.py"]) == ["embed", "queries"]
    # a change to tests, a plugin's assets, the deploy files: no stage runs them
    assert bench_stages.select(["tests/core/test_ingest.py::test_x"], False, ["tests/core/test_ingest.py"]) == []
    assert bench_stages.select([], False, ["deploy/Dockerfile", "packages/core/src/auryn/viewer/app.js"]) == []


def test_auryns_python_reaching_no_stage_measures_every_stage():
    """What a graph that hasn't recorded the stages answers (the runner new, its cache entry gone)."""
    assert bench_stages.select(["tests/core/test_x.py::test_y"], False,
                               ["packages/tcl/src/auryn/ingestors/tcl/parse.py"]) == ALL


def test_changed_files_lists_both_sides_of_a_rename(tmp_path):
    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (tmp_path / "a.py").write_text("x = 1\n" * 20)
    git("add", "-A")
    git("commit", "-qm", "a")
    base = git("rev-parse", "HEAD")
    git("mv", "a.py", "b.py")
    git("commit", "-qm", "b")
    import os

    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert bench_stages.changed_files(base, "HEAD") == ["a.py", "b.py"]
        assert bench_stages.changed_files("no-such-commit", "HEAD") is None
    finally:
        os.chdir(cwd)


def test_the_script_reads_the_action_outputs(tmp_path, capsys):
    tests = tmp_path / "tests.txt"
    tests.write_text("\n".join(_ids("tia_select")) + "\n")
    assert bench_stages.main(["--tests-file", str(tests), "--all", "false"]) == 0
    assert json.loads(capsys.readouterr().out) == ALL  # no base: the files unknown
    assert bench_stages.main(["--tests-file", str(tmp_path / "missing.txt"), "--base", "HEAD", "--head", "HEAD"]) == 0
    assert json.loads(capsys.readouterr().out) == []   # nothing changed (HEAD..HEAD): no code


# -- the stages as tests ------------------------------------------------------------------------------
def test_list_prints_one_id_per_measured_stage_each_naming_a_function():
    out = subprocess.run([sys.executable, str(CI / "stage_cov.py"), "--list"], capture_output=True, text=True,
                         check=True, cwd=ROOT).stdout.split()
    assert out == [f"benchmarks/ci/stage_cov.py::{s}" for s in (*run.STAGES, "startup") if s not in run.UNMEASURED]
    # Auryn hangs a stage's coverage on the function its id names: each must be a plain def
    defs = {n.name for n in ast.parse((CI / "stage_cov.py").read_text()).body if isinstance(n, ast.FunctionDef)}
    assert {rid.split("::")[1] for rid in out} <= defs


def test_a_setup_stage_is_recorded_with_the_stage_after_it():
    assert stage_cov.segment("deep") == ["deep_prep", "deep"]
    assert stage_cov.segment("ingest_cold") == ["ingest_cold"]
    assert stage_cov.segment("startup") == []
    assert stage_cov.stage_of("benchmarks/ci/stage_cov.py::embed") == "embed" == stage_cov.stage_of("embed")
    with pytest.raises(SystemExit):
        stage_cov.stage_of("deep_prep")


def test_lcov_holds_auryns_source_by_repository_path(tmp_path):
    (tmp_path / "1.json").write_text(json.dumps({
        str(ROOT / "packages/core/src/auryn/cli.py"): [3, 1],
        str(ROOT / "packages/core/tests/x.py"): [1],      # not packages/*/src
        "/usr/lib/python3.12/json/__init__.py": [9]}))
    (tmp_path / "2.json").write_text(json.dumps({str(ROOT / "packages/core/src/auryn/cli.py"): [2, 3]}))
    lines = stage_cov.merge(tmp_path)
    assert lines == {"packages/core/src/auryn/cli.py": {1, 2, 3}}
    assert stage_cov.lcov(lines) == ("TN:\nSF:packages/core/src/auryn/cli.py\nDA:1,1\nDA:2,1\nDA:3,1\nLF:3\nLH:3\n"
                                     "end_of_record\n")


def test_the_repositorys_bench_runner():
    sys.path.insert(0, str(ROOT / "packages" / "core" / "src"))
    test_collect = pytest.importorskip("auryn.core.test_collect")
    bench = [r for r in test_collect.runners(str(ROOT)) if r.name == "bench"]
    assert len(bench) == 1 and bench[0].kind == "command" and bench[0].root == ""
    assert "stage_cov.py --list" in bench[0].list and "{id}" in bench[0].run and "{coverage_out}" in bench[0].run


# -- a run of some stages, and its gate ---------------------------------------------------------------
def test_a_stage_not_measured_is_not_gated_and_is_named():
    base = {"env": {}, "stages": {"ingest_cold": {"instructions": 10**9}, "embed": {"instructions": 10**8}},
            "skipped": ["ingest_cold"]}
    head = {"env": {}, "stages": {"embed": {"instructions": 10**8}}, "skipped": ["ingest_cold"]}
    rows = compare.compare(base, head)
    assert {r.stage for r in rows} == {"embed"} and not [r for r in rows if r.status in compare.FAILING]
    text = compare.render(rows, base_ok=True, accepted=False, changed=[], head_env={},
                          not_measured=compare.skipped(base, head))
    assert "Not measured" in text and "Cold ingest" in text


def test_a_base_skip_does_not_hide_a_stage_the_head_measured():
    base = {"env": {}, "stages": {}, "skipped": ["tia_select"]}
    head = {"env": {}, "stages": {"tia_select": {"tests_missed": 1}}, "skipped": []}
    assert compare.skipped(base, head) == []
    assert [r.status for r in compare.compare(base, head) if r.metric == "tests_missed"] == ["broken"]


def test_the_gate_passes_on_skipped_stages(tmp_path):
    head = {"env": {}, "stages": {"startup": {"wall_s": 0.1}}, "skipped": [s for s in run.MEASURED if s != "startup"]}
    base = dict(head)
    (tmp_path / "h.json").write_text(json.dumps(head))
    (tmp_path / "b.json").write_text(json.dumps(base))
    assert compare.main(["--base", str(tmp_path / "b.json"), "--head", str(tmp_path / "h.json")]) == 0


def test_run_refuses_an_unknown_stage(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["run.py", "--python", sys.executable, "--corpus", str(tmp_path),
                                      "--out", str(tmp_path / "o.json"), "--stages", "ingest_cold,nope"])
    with pytest.raises(SystemExit):
        run.main()


def test_a_whole_suite_run_for_other_jobs_files_reads_the_scoped_selection(tmp_path, capsys):
    scoped = tmp_path / "scoped.txt"
    scoped.write_text("\n".join(_ids("deep")) + "\n")
    args = ["--tests-file", "", "--all", "true", "--scoped-tests-file", str(scoped), "--base", "HEAD", "--head", "HEAD"]
    # HEAD..HEAD changes nothing: the scoped selection would be read, but no code changed
    assert bench_stages.scoped(["claude-plugin/pyproject.toml"], False)
    assert not bench_stages.scoped(["uv.lock"], False)                    # every stage runs on it
    assert not bench_stages.scoped(["packages/core/src/auryn/core/new.py"], False)  # Auryn's own
    assert not bench_stages.scoped(["claude-plugin/pyproject.toml"], True)  # the rest needs all too
    assert not bench_stages.scoped([], False)
    assert bench_stages.main([*args, "--run-all-files", "claude-plugin/pyproject.toml"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert bench_stages.main([*args[:-4], "--run-all-files", "claude-plugin/pyproject.toml"]) == 0
    assert json.loads(capsys.readouterr().out) == ALL   # files unknown
    assert bench_stages.main([*args[:-4], "--run-all-files", "x/pyproject.toml", "--action-ok", "false"]) == 0
    assert json.loads(capsys.readouterr().out) == ALL


def test_changed_files_reads_unusual_names_as_they_are(tmp_path, monkeypatch):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                       capture_output=True)

    git("init", "-q")
    (tmp_path / "keep.txt").write_text("x\n")
    git("add", "-A")
    git("commit", "-qm", "a")
    name = tmp_path / "packages" / "core" / "src" / "café.py"
    name.parent.mkdir(parents=True)
    name.write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "b")
    monkeypatch.chdir(tmp_path)
    changed = bench_stages.changed_files("HEAD^", "HEAD")
    assert changed == ["packages/core/src/café.py"]
    assert bench_stages.select([], False, changed) == ALL  # Auryn's Python, no stage: every stage


# --- shard_tests: runners sized by the selection's expected time ----------------------------------

shard_tests = _load("shard_tests", ROOT / ".github" / "scripts" / "shard_tests.py")


def _few(tmp_path, monkeypatch, in_place: str | None) -> Path:
    """A 2-test selection, quick enough to run in place; $IN_PLACE as given (None: unset)."""
    sel = tmp_path / "selected.txt"
    sel.write_text("tests/a/test_x.py::test_one\ntests/b/test_y.py::test_two\n", encoding="utf-8")
    monkeypatch.setenv("DURATIONS", str(tmp_path / "none.json"))  # no timings: the default per test
    if in_place is None:
        monkeypatch.delenv("IN_PLACE", raising=False)
    else:
        monkeypatch.setenv("IN_PLACE", in_place)
    return sel


def _recorded(runner_seconds: float) -> float:
    """The recorded seconds of a file that tests for `runner_seconds` on a runner (two at a time)."""
    return runner_seconds * shard_tests.WORKERS / shard_tests.REAL_PER_RECORDED


def _files(*runner_seconds: float) -> dict[str, tuple[float, float]]:
    """Files expected to test for these seconds each on a runner, made of many short tests."""
    return {f"tests/test_{i}.py": (_recorded(s), 1.0) for i, s in enumerate(runner_seconds)}


@pytest.mark.parametrize("in_place", [None, "true"])
def test_a_few_tests_run_in_place_when_the_bench_measures_nothing(tmp_path, monkeypatch, capsys, in_place):
    sel = _few(tmp_path, monkeypatch, in_place)
    assert shard_tests.plan(str(sel)) == []
    assert "in place: ~0 s, ~0 runner-s  <- chosen" in capsys.readouterr().err
    assert shard_tests.pick(str(sel), 1) == ["tests/a/test_x.py::test_one", "tests/b/test_y.py::test_two"]


def test_a_few_tests_go_to_one_runner_when_the_bench_measures_something(tmp_path, monkeypatch, capsys):
    sel = _few(tmp_path, monkeypatch, "false")
    assert shard_tests.plan(str(sel)) == [1]
    err = capsys.readouterr().err
    assert "in place: ~0 s, ~0 runner-s  (not allowed: IN_PLACE=false)" in err
    assert "1 runner(s): ~20 s, ~20 runner-s  <- chosen" in err
    assert "mode: 1 runner(s), not in place" in err
    assert shard_tests.pick(str(sel), 1) == ["tests/a/test_x.py::test_one", "tests/b/test_y.py::test_two"]


def test_a_selection_that_fits_one_runner_gets_one():
    # 8 files, 280 s on one runner: under RUNNER_SECONDS, so no second runner however many files
    files = _files(*[35.0] * 8)
    assert shard_tests.runners_for(files) == 0
    assert shard_tests.runners_for(files, in_place=False) == 1


@pytest.mark.parametrize("total, runners", [(500, 2), (800, 3), (1100, 4), (5000, 4)])
def test_a_longer_selection_fans_out_by_its_time_up_to_four(total, runners):
    files = _files(*[total / 20] * 20)
    assert shard_tests.runners_for(files) == shard_tests.runners_for(files, in_place=False) == runners


def test_the_whole_suite_always_takes_four_runners():
    files = _files(1.0, 1.0, 1.0, 1.0, 1.0)  # however quick
    assert shard_tests.runners_for(files, whole=True) == shard_tests.runners_for(files, False, True) == 4
    assert shard_tests.runners_for(_files(1.0, 1.0), whole=True) == 2  # never more runners than files


def test_uneven_files_are_sized_by_their_total():
    # 500 s in three files: two runners (one tests ~330 s), not a third for the imbalance
    assert shard_tests.runners_for(_files(170.0, 170.0, 160.0)) == 2


def test_runners_that_cant_shorten_a_long_test_are_not_started():
    # one 600 s test sets the time on any count (past RUNNER_SECONDS); the rest runs beside it on the
    # runner's other worker, so more runners would only wait
    files = {"tests/test_long.py": (_recorded(600) / 2, _recorded(600) / 2), **_files(30.0, 30.0)}
    assert shard_tests.runners_for(files, in_place=False) == 1
    # with more beside it than the other worker fits in the time, a second runner takes it
    files = {"tests/test_long.py": (_recorded(600) / 2, _recorded(600) / 2), **_files(200.0, 200.0)}
    assert shard_tests.runners_for(files, in_place=False) == 2


def test_a_second_runner_must_earn_its_start_up_even_when_it_fits():
    # a 299 s test and 154 s of short ones (two at a time): one runner ~304 s (past RUNNER_SECONDS),
    # two ~299 s -- a 5 s gain for a 20 s start-up, so one runner
    files = {"tests/test_long.py": (_recorded(299) / 2, _recorded(299) / 2), **_files(77.0, 77.0)}
    assert shard_tests.runners_for(files, in_place=False) == 1
    assert shard_tests.runners_for(files) == 0


def test_nothing_selected_starts_no_runner():
    assert shard_tests.runners_for({}, in_place=False) == shard_tests.runners_for({}, whole=True) == 0


def test_the_mode_line_names_the_runners_chosen(tmp_path, monkeypatch, capsys):
    # 400 s on one runner: two runners, not in place
    monkeypatch.setattr(shard_tests, "_weights", lambda units, whole: _files(200.0, 200.0))
    monkeypatch.setattr(shard_tests, "_units", lambda selected: {"a.py": ["a.py"], "b.py": ["b.py"]})
    monkeypatch.setenv("IN_PLACE", "false")
    assert shard_tests.plan("sel") == [1, 2]
    err = capsys.readouterr().err
    assert "expected test time: ~400 s on one runner (a runner per ~300 s of it)" in err
    assert "2 runner(s): ~220 s, ~440 runner-s  <- chosen" in err


def test_a_failing_stage_is_noted_for_ci(tmp_path, monkeypatch):
    note = tmp_path / "failures"
    monkeypatch.setenv("BENCH_COV_FAILURES", str(note))

    def boom(stage, out):
        raise SystemExit(f"{stage}: broke")

    monkeypatch.setattr(stage_cov, "record", boom)
    with pytest.raises(SystemExit):
        stage_cov.main([bench_stages.STAGE_ID + "embed", str(tmp_path / "out.lcov")])
    assert note.read_text(encoding="utf-8") == "embed\n"
    monkeypatch.delenv("BENCH_COV_FAILURES")
    with pytest.raises(SystemExit):  # unset: nothing noted, the failure still raised
        stage_cov.main([bench_stages.STAGE_ID + "queries", str(tmp_path / "out.lcov")])
    assert note.read_text(encoding="utf-8") == "embed\n"


def test_a_late_failure_in_the_chain_keeps_the_earlier_snapshots(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_COV_CACHE", str(tmp_path / "cache"))
    calls = []

    def native(cmd, env, **kw):  # saves ingest_cold's and resync_noop's snapshots, then fails
        calls.append(cmd)
        for stage in ("ingest_cold", "resync_noop"):
            (Path(env["BENCH_SNAPSHOTS"]) / stage / "home").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(stage_cov.subprocess, "run", native)
    monkeypatch.setattr(stage_cov, "_git", lambda *a: "")
    snapshots = stage_cov.chain(tmp_path / "corpus")
    assert stage_cov.snapshot(snapshots, "resync_noop").name == "resync_noop"
    with pytest.raises(SystemExit, match="no snapshot after resync_edit"):
        stage_cov.snapshot(snapshots, "resync_edit")
    assert stage_cov.chain(tmp_path / "corpus") == snapshots and len(calls) == 1  # built once, failed or not
