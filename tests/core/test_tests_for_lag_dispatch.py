"""`auryn tests-for --own-changes` when CALLS and names can't link a test to the change: a test that
reaches the changed function only through a dispatch table (`HANDLERS[kind](amount)`).

Two ways the coverage can describe other code than the code under test:

  * behind: the base branch, since the recording, made `pay` call `card_fee` again through the
    table; the pull request edits `card_fee`, which no recorded test runs. The base's change
    selects `test_pay`, and nothing static says it reaches `card_fee` -- it must still run.
  * ahead: the recording is of a newer commit of the base branch, where `pay` no longer calls
    `card_fee`; the pull request (an old merge re-run, a branch checked out from before) is tested
    on the older code, where it does. The coverage that only the older code had is in no graph.
"""
from __future__ import annotations

import json

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

FEES = 'def card_fee(amount):\n    """The card fee."""\n    pct = 2\n    return amount * pct // 100\n\n\nHANDLERS = {"card": card_fee}\n'
PAY_TABLE = ('from fees import HANDLERS\n\n\ndef pay(amount, kind):\n    """What the customer pays."""\n'
             '    extra = HANDLERS[kind](amount)\n    return amount + extra\n')
PAY_FLAT = PAY_TABLE.replace("HANDLERS[kind](amount)", "amount // 50")
OTHER = "def h(x):\n    return x - 1\n\n\ndef unused(x):\n    return x\n"
TESTS = ("from other import h\nfrom pay import pay\n\n\n"
         "def test_pay():\n    assert pay(100, 'card') == 102\n\n\n"
         "def test_h():\n    assert h(2) == 1\n")
BOOT = "import fees\n\n\ndef test_boot():\n    assert fees.HANDLERS\n"
FILES = {"fees.py": FEES, "other.py": OTHER, "tests/__init__.py": "", "tests/test_shop.py": TESTS,
         "tests/test_boot.py": BOOT}
# recorded with the flat fee: test_pay ran pay's body, never card_fee; fees.py's code outside any
# function ran as test_boot, the first to load it, did
COVERAGE = {"tests/test_shop.py::test_pay": {"pay.py": {6, 7}, "tests/test_shop.py": {6}},
            "tests/test_shop.py::test_h": {"other.py": {2}, "tests/test_shop.py": {10}},
            "tests/test_boot.py::test_boot": {"fees.py": {1, 7}, "tests/test_boot.py": {5}}}
ACTOR = git.Actor("T", "t@example.com")


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


def _record(graph, root, sha):
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.mark_tests(graph, list(COVERAGE), str(root))
    test_impact.ingest_coverage(graph, COVERAGE, complete=True)
    test_impact.set_coverage_commit(graph, sha)


def _tests_for(root, base, head, *extra):
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json",
                                       "--own-changes", *extra])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return json.JSONDecoder().raw_decode(res.stdout[res.stdout.index("{"):])[0]


def _names(doc):
    return {t.rpartition("::")[2] for t in doc["tests"]}


@pytest.fixture
def repo(graph, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    r = git.Repo.init(str(root), initial_branch="main")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, r


def _sync(graph, root):
    """As CI syncs the graph to the commit under test (`ingest repo --ref`): it knows it holds it."""
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=git.Repo(str(root)).head.commit.hexsha,
                             project_name="proj", deep="off", embed="off")


def test_behind_a_dispatch_the_base_restored_runs_the_test(graph, repo):
    """The graph is of the flat fee; main's last push (`[skip ci]`) made pay go through the table
    again; the pull request edits card_fee: test_pay runs it, through the table only."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, recorded)
    base = _commit(r, root, {"pay.py": PAY_TABLE}, "through the handlers again [skip ci]")
    r.git.checkout("-b", "pr")
    head = _commit(r, root, {"fees.py": FEES.replace("pct = 2", "pct = 4")}, "card fee to 4 percent")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert not doc["run_all"] and "test_pay" in _names(doc), doc
    assert "test_h" not in _names(doc), doc


def test_behind_a_dispatch_runs_the_test_that_loaded_the_changed_file(graph, repo):
    """As above, with test_pay the test whose recording ran fees.py's code outside any function (it
    loaded it first): it stays by its recorded coverage of the file the change touches."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    cov = {**COVERAGE, "tests/test_shop.py::test_pay": {"pay.py": {6, 7}, "fees.py": {1, 7},
                                                        "tests/test_shop.py": {6}},
           "tests/test_boot.py::test_boot": {"tests/test_boot.py": {5}}}
    test_impact.mark_tests(graph, list(cov), str(root))
    test_impact.ingest_coverage(graph, cov, complete=True)
    test_impact.set_coverage_commit(graph, recorded)
    base = _commit(r, root, {"pay.py": PAY_TABLE}, "through the handlers again [skip ci]")
    r.git.checkout("-b", "pr")
    head = _commit(r, root, {"fees.py": FEES.replace("pct = 2", "pct = 4")}, "card fee to 4 percent")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert not doc["run_all"] and "test_pay" in _names(doc), doc


def test_behind_with_covered_code_the_base_changes_still_select(graph, repo):
    """The pull request edits h, which test_h runs; the base branch changed pay since the recording.
    Nothing static links test_pay to h, which proves nothing (a dispatch could): test_pay runs too."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, recorded)
    base = _commit(r, root, {"pay.py": PAY_TABLE}, "through the handlers again")
    r.git.checkout("-b", "pr")
    head = _commit(r, root, {"other.py": OTHER.replace("x - 1", "x - 1 + 0")}, "edit h")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert not doc["run_all"] and _names(doc) == {"test_h", "test_pay"}, doc
    assert doc["coverage_commit_lag"]["left_out"] == 0, doc


def test_behind_a_test_that_ran_the_changed_file_stays(graph, repo):
    """test_pay's recording ran other.py's h too (by a call nothing static shows); the base changed
    pay, and the pull request edits h's file: test_pay stays, by its recorded coverage of the file."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    cov = {**COVERAGE, "tests/test_shop.py::test_pay": {"pay.py": {6, 7}, "other.py": {2},
                                                        "tests/test_shop.py": {6}}}
    test_impact.mark_tests(graph, list(cov), str(root))
    test_impact.ingest_coverage(graph, cov, complete=True)
    test_impact.set_coverage_commit(graph, recorded)
    base = _commit(r, root, {"pay.py": PAY_TABLE}, "through the handlers again")
    r.git.checkout("-b", "pr")
    head = _commit(r, root, {"other.py": OTHER.replace("return x\n", "return x + 0\n")}, "edit unused")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert "test_pay" in _names(doc), doc


def test_behind_uncovered_code_with_no_test_selected_by_the_base_runs_everything(graph, repo):
    """The base branch changed code no recorded test runs (so it selects no test); the pull request
    edits card_fee, which no recorded test runs either: what makes a test run it may be among the
    base's changes, which nothing traces. Every test runs."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, recorded)
    base = _commit(r, root, {"other.py": OTHER.replace("return x\n", "return x + 0\n")}, "edit unused")
    r.git.checkout("-b", "pr")
    head = _commit(r, root, {"fees.py": FEES.replace("pct = 2", "pct = 4")}, "card fee to 4 percent")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert doc["run_all"], doc
    assert "no recorded test runs" in doc["run_all_reason"], doc


def test_behind_uncovered_code_runs_everything_when_only_a_failed_test_is_selected(graph, repo):
    """As above, with an unrelated test that failed last run: every selection takes it, so it is no
    test the base's changes select, and the whole suite still runs."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, recorded)
    graph.query("MATCH (t:Entity) WHERE t.is_test = true AND t.name = 'test_h' SET t.last_failed = true")
    base = _commit(r, root, {"other.py": OTHER.replace("return x\n", "return x + 0\n")}, "edit unused")
    r.git.checkout("-b", "pr")
    head = _commit(r, root, {"fees.py": FEES.replace("pct = 2", "pct = 4")}, "card fee to 4 percent")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert doc["run_all"], doc


def _ahead(graph, repo, pr_files):
    """The base: pay through the table. main then went flat, recorded there. The pull request
    branches from the base; the graph (main's, synced to the pull request) is ahead of its base."""
    root, r = repo
    base = _commit(r, root, {**FILES, "pay.py": PAY_TABLE}, "pay through the handlers")
    newer = _commit(r, root, {"pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, newer)
    r.git.checkout("-b", "pr", base)
    head = _commit(r, root, pr_files, "the pull request")
    _sync(graph, root)
    return root, base, head


def test_ahead_uncovered_code_runs_everything(graph, repo):
    """Re-running an old merge, or a head checkout from before main went flat: card_fee is code no
    recorded test runs, and only the older code shows test_pay running it. Every test runs."""
    root, base, head = _ahead(graph, repo, {"fees.py": FEES.replace("pct = 2", "pct = 3")})
    doc = _tests_for(root, base, head)
    assert doc["run_all"], doc
    assert "main's coverage is newer than the code under test" in doc["run_all_reason"], doc


def test_ahead_covered_code_runs_the_tests_of_its_files_and_the_lags(graph, repo):
    """Ahead, the pull request edits h, which test_h runs: no full run, test_h selected, and every
    test the lag selects (test_pay, for pay's change) kept with no filter."""
    root, base, head = _ahead(graph, repo, {"other.py": OTHER.replace("x - 1", "x - 1 + 0")})
    doc = _tests_for(root, base, head)
    assert not doc["run_all"], doc
    assert _names(doc) == {"test_h", "test_pay"}, doc
    assert doc["coverage_commit_lag"]["left_out"] == 0, doc


def test_ahead_in_a_shallow_clone_unless_the_caller_vouches(graph, repo, tmp_path, monkeypatch):
    """A shallow clone can't show the coverage's commit is an ancestor of the base: it counts as
    newer (fail closed), and the change touching card_fee, which no recorded test runs, runs every
    test -- unless --coverage-ancestor says the caller checked: then the base's changes' tests."""
    root, r = repo
    recorded = _commit(r, root, {**FILES, "pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, recorded)
    base = _commit(r, root, {"pay.py": PAY_TABLE}, "through the handlers again")
    head = _commit(r, root, {"fees.py": FEES.replace("pct = 2", "pct = 4")}, "card fee to 4 percent")
    shallow = tmp_path / "shallow"
    git.Repo.clone_from(f"file://{root}", str(shallow), depth=1)
    s = git.Repo(str(shallow))
    for sha in (recorded, base):
        s.git.fetch("--depth=1", "origin", sha)
    _sync(graph, root)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (shallow, graph, None))
    doc = _tests_for(shallow, base, head)
    assert doc["run_all"] and "newer than the code under test" in doc["run_all_reason"], doc
    vouched = _tests_for(shallow, base, head, "--coverage-ancestor")
    assert not vouched["run_all"] and "test_pay" in _names(vouched), vouched


def test_ahead_with_a_graph_not_known_to_hold_the_head_runs_everything(graph, repo):
    """Ahead, and the graph still of the newer commit (not synced to the code under test): it may
    lack functions only the older code has, and the tests that run them. Every test runs."""
    root, r = repo
    base = _commit(r, root, {**FILES, "pay.py": PAY_TABLE}, "pay through the handlers")
    newer = _commit(r, root, {"pay.py": PAY_FLAT}, "a flat fee")
    _record(graph, root, newer)
    r.git.checkout("-b", "pr", base)
    head = _commit(r, root, {"other.py": OTHER.replace("x - 1", "x - 1 + 0")}, "edit h")
    doc = _tests_for(root, base, head)
    assert doc["run_all"] and "isn't known to hold the code under test" in doc["run_all_reason"], doc


def test_ahead_code_main_removed_that_the_change_affects_runs_everything(graph, repo):
    """main removed class D (its test still names it, so the recording ran nothing of it); the pull
    request, on the older code where D.m reads K0, edits K0. No recorded test runs D.m, so nothing
    selects test_D_m: code the base has that no recorded test runs means every test (fuzz seed 310063)."""
    root, r = repo
    lib0 = "K0 = 1\n\n\nclass D:\n    def m(self, x):\n        y = x + K0\n        return y\n\n\ndef f(x):\n    return x\n"
    tests = "from lib import *\n\n\ndef test_D_m():\n    D().m(1)\n\n\ndef test_f():\n    f(1)\n"
    base = _commit(r, root, {"lib.py": lib0, "tests/__init__.py": "", "tests/test_lib.py": tests}, "c0")
    newer = _commit(r, root, {"lib.py": "K0 = 1\n\n\ndef f(x):\n    return x\n"}, "drop D")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=newer, project_name="proj", deep="off", embed="off")
    cov = {"tests/test_lib.py::test_D_m": {"tests/test_lib.py": {5}},
           "tests/test_lib.py::test_f": {"lib.py": {5}, "tests/test_lib.py": {9}}}
    test_impact.mark_tests(graph, list(cov), str(root))
    test_impact.ingest_coverage(graph, cov, complete=True)
    test_impact.set_coverage_commit(graph, newer)
    r.git.checkout("-b", "pr", base)
    head = _commit(r, root, {"lib.py": lib0.replace("K0 = 1", "K0 = 2")}, "edit K0")
    _sync(graph, root)
    doc = _tests_for(root, base, head)
    assert doc["run_all"] and "newer than the code under test" in doc["run_all_reason"], doc


SHAPES = ("from calc.ops import scale\n\n\n"
          "class A:\n    def run(self):\n        return scale(1)\n\n\n"
          "class B:\n    def run(self):\n        return 2\n\n\n"
          "class C:\n    def run(self):\n        return 3\n\n\n"
          "def make(name):\n    return globals()[name.upper()]()\n")


@pytest.mark.parametrize("by_commit", [True, False])
def test_a_test_the_base_branch_added_runs_when_it_reaches_the_change_through_a_factory(graph, tmp_path, monkeypatch,
                                                                                         by_commit):
    """The POC audit's case (PR #5 of the scratch repo): the base branch added test_a, which reaches
    scale only through a `getattr`-style factory and a method name (`run`) three classes share. No
    CALLS edge and no unique name ties it to the change, and it has no recorded coverage: it never ran
    against anything. A test new since the recording runs, unless it provably can't reach the change."""
    root = tmp_path / "proj"
    repo = git.Repo.init(str(root), initial_branch="main")
    covered = _commit(repo, root, {"calc/__init__.py": "", "calc/ops.py": "def scale(x):\n    return x * 2\n",
                                   "calc/shapes.py": SHAPES, "tests/__init__.py": "",
                                   "tests/test_b.py": ("from calc.shapes import make\n\n\n"
                                                       "def test_b():\n    assert make('b').run() == 2\n"),
                                   "tests/test_ops.py": ("from calc.ops import scale\n\n\n"
                                                         "def test_scale():\n    assert scale(1) == 2\n")},
                      "recorded")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    coverage = {"tests/test_b.py::test_b": {"calc/shapes.py": {11, 20}, "tests/test_b.py": {5}},
                "tests/test_ops.py::test_scale": {"calc/ops.py": {2}, "tests/test_ops.py": {5}}}
    test_impact.mark_tests(graph, list(coverage), str(root))
    test_impact.ingest_coverage(graph, coverage, complete=True)
    test_impact.set_coverage_commit(graph, covered)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    base = _commit(repo, root, {"tests/test_a.py": ("from calc.shapes import make\n\n\n"
                                                    "def test_a():\n    assert make('a').run() == 2\n")}, "test_a")
    repo.git.checkout("-b", "pr")
    head = _commit(repo, root, {"calc/ops.py": "def scale(x):\n    return x * 3\n"}, "the pull request")
    if by_commit:
        ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="proj", deep="off",
                                 embed="off")
    else:
        ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json",
                                       "--own-changes"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    own = json.JSONDecoder().raw_decode(res.stdout[res.stdout.index("{"):])[0]
    assert _names(own) == {"test_scale", "test_a"}, own
    assert own["coverage_commit_lag"]["left_out"] == 0, own


def test_a_listed_runner_takes_the_tests_it_lists_or_cant_speak_for():
    """The newer-coverage supplement adds only what the runner's list takes: a test it lists by its
    cases, a case of a test it lists whole, a test in a language it lists nothing in -- not an
    unlisted test of its own language (excluded by its config)."""
    listed = ["tests/test_a.py::test_forward[a]", "tests/test_a.py::test_back", "tests/test_b.py::test_b"]
    assert cli._listed_or_unspoken("tests/test_a.py::test_forward", listed)
    assert cli._listed_or_unspoken("tests/test_a.py::test_back[x]", listed)
    assert cli._listed_or_unspoken("pkg/foo_test.go::TestFoo", listed)
    assert not cli._listed_or_unspoken("src/b.test.tsx", ["src/a.test.ts"])  # one language family
    # a Go package's folder named like a Python file: Go's, which a Python list doesn't speak for
    assert cli._listed_or_unspoken("api.py::TestG", ["tests/test_a.py::test_x"], {"api.py"})
    assert not cli._listed_or_unspoken("api.py::TestG", ["tests/test_a.py::test_x"])
    # an id with no suffix (a custom runner's): no list speaks for it
    assert cli._listed_or_unspoken("suite_b::case", ["suite_a::case"])
    assert not cli._listed_or_unspoken("tests/test_excluded.py::test_excluded", listed)
    assert cli._listed_or_unspoken("tests/test_excluded.py::test_excluded", None)


def test_ahead_with_a_language_project_unstamped_runs_everything(graph, repo):
    """Ahead, the graph synced to the head, but one Project of it has no commit stamp (a language
    whose sync failed): it isn't known to hold the code under test. Every test runs."""
    root, base, head = _ahead(graph, repo, {"other.py": OTHER.replace("x - 1", "x - 1 + 0")})
    graph.query("CREATE (:Project {id: 'proj-unstamped', name: 'proj'})")
    doc = _tests_for(root, base, head)
    assert doc["run_all"] and "isn't known to hold the code under test" in doc["run_all_reason"], doc
