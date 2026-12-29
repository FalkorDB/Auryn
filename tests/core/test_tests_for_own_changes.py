"""`auryn tests-for --own-changes`: the coverage is of an older commit than the change's base (the
base branch moved on while it was being recorded). The change is base..head; of the tests the
base's own changes since the coverage select, only those that can reach the change's code run."""
from __future__ import annotations

import json

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

LIB = "def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x * 2\n"
OTHER = "def h(x):\n    return x - 1\n"
TESTS = ("from lib import f, g\nfrom other import h\n\n\n"
         "def test_f():\n    assert f(1) == 2\n\n\n"
         "def test_g():\n    assert g(2) == 4\n\n\n"
         "def test_h():\n    assert h(2) == 1\n")
FILES = {"lib.py": LIB, "other.py": OTHER, "tests/__init__.py": "", "tests/test_lib.py": TESTS,
         "uv.lock": "version = 1\n", ".github/workflows/ci.yml": "on: push\n"}
# the recording at the first commit: each test ran its own line and its function's body
COVERAGE = {"tests/test_lib.py::test_f": {"lib.py": {2}, "tests/test_lib.py": {6}},
            "tests/test_lib.py::test_g": {"lib.py": {6}, "tests/test_lib.py": {10}},
            "tests/test_lib.py::test_h": {"other.py": {2}, "tests/test_lib.py": {14}}}
ACTOR = git.Actor("T", "t@example.com")


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


@pytest.fixture
def history(graph, tmp_path, monkeypatch):
    """(root, run): the coverage recorded at the first commit. `run(main, pr)` commits `main` on the
    base branch (the changes since the recording), branches, commits `pr`, syncs the graph to it and
    returns `tests-for --json` of base..head, with and without --own-changes."""
    root = tmp_path / "proj"
    repo = git.Repo.init(str(root), initial_branch="main")
    covered = _commit(repo, root, FILES, "recorded")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.mark_tests(graph, list(COVERAGE), str(root))
    test_impact.ingest_coverage(graph, COVERAGE, complete=True)
    test_impact.set_coverage_commit(graph, covered)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def run(main: dict, pr: dict, by_commit: bool = False, sync: bool = True):
        base = _commit(repo, root, main, "the base branch moved on")
        repo.git.checkout("-b", "pr")
        head = _commit(repo, root, pr, "the pull request")
        if not sync:  # the graph still of the recorded commit
            pass
        elif by_commit:  # as CI syncs (`ingest repo --ref`): the graph knows it holds the head
            ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="proj", deep="off",
                                     embed="off")
        else:
            ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
        out = {}
        for mode, extra in (("own", ["--own-changes"]), ("wide", [])):
            res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head,
                                               "--json", *extra])
            assert res.exit_code == 0, (res.output, repr(res.exception))
            text = res.stdout
            out[mode] = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        return out["own"], out["wide"]

    return root, run


def _tests(doc):
    return {t.rpartition("::")[2] for t in doc["tests"]}


def test_the_base_branchs_lockfile_and_workflow_dont_run_every_test(history):
    """The base branch changed its lockfile and a workflow since the recording; the pull request
    edits g. Counted from the coverage's commit that is every test; its own change is test_g's."""
    _, run = history
    own, wide = run({"uv.lock": "version = 2\n", ".github/workflows/ci.yml": "on: [push, pull_request]\n"},
                    {"lib.py": LIB.replace("x * 2", "x * 2 + 0")})
    assert wide["run_all"], wide
    assert not own["run_all"] and _tests(own) == {"test_g"}, own
    assert own["coverage_commit_lag"]["kept"] == 0, own


def test_the_base_branchs_unrelated_change_is_left_out(history):
    """The base branch edited h (another file, which nothing of the change's reaches): tested there."""
    _, run = history
    own, wide = run({"other.py": OTHER.replace("x - 1", "x - 1 + 0")}, {"lib.py": LIB.replace("x * 2", "x * 2 + 0")})
    assert "test_h" in _tests(wide), wide
    assert _tests(own) == {"test_g"}, own
    assert own["coverage_commit_lag"] == {"from": own["coverage_commit_lag"]["from"], "kept": 0, "left_out": 1}, own


def test_a_function_the_base_branch_made_call_the_change_runs_its_tests(history):
    """The base branch made h call g after the recording, so test_h's recorded run never entered g;
    the pull request edits g: test_h now runs it, and is selected."""
    _, run = history
    own, _ = run({"other.py": "from lib import g\n\n\ndef h(x):\n    return x - 1 + g(0)\n"},
                 {"lib.py": LIB.replace("x * 2", "x * 2 + 0")})
    assert _tests(own) == {"test_g", "test_h"}, own
    assert own["coverage_commit_lag"]["kept"] == 1, own


def test_a_test_the_base_branch_added_runs_when_it_reaches_the_change(history):
    """Tests added on the base branch after the recording have no coverage: they never ran, so none
    is left out by what its code seems to call -- the one calling g, which the pull request edits,
    and the one calling only h (a by-name guess can't prove it misses g)."""
    _, run = history
    tests = TESTS + "\n\ndef test_g_again():\n    assert g(3) == 6\n\n\ndef test_h_again():\n    assert h(3) == 2\n"
    # (synced by commit: the test file's lines are the graph's, so each test's own code is read; a graph
    # that may not hold the head reads the whole file, which names lib: both run then)
    own, _ = run({"tests/test_lib.py": tests}, {"lib.py": LIB.replace("x * 2", "x * 2 + 0")}, by_commit=True)
    assert _tests(own) == {"test_g", "test_g_again", "test_h_again"}, own
    assert own["coverage_commit_lag"]["left_out"] == 0, own


def test_a_test_the_base_branch_added_runs_when_the_change_renames_what_it_calls(history):
    """The graph is synced to the pull request, which renames g: no node of the graph is named g any
    more, yet the test the base branch added still calls it by that name (seed 40997 of the fuzz)."""
    _, run = history
    tests = TESTS + "\n\ndef test_g_again():\n    assert g(3) == 6\n\n\ndef test_h_again():\n    assert h(3) == 2\n"
    own, _ = run({"tests/test_lib.py": tests}, {"lib.py": LIB.replace("def g(", "def g2(")}, by_commit=True)
    assert "test_g_again" in _tests(own), own


def test_code_the_base_branch_removed_doesnt_select_the_tests_that_ran_it(history):
    """The base branch renamed h to new code (and its test with it): the sync marks test_h as having
    run removed code. That removal was tested where it landed; the pull request's edit to g doesn't
    select test_h for it."""
    _, run = history
    own, wide = run({"other.py": "def h2(x):\n    return x - 2\n",
                     "tests/test_lib.py": TESTS.replace("from other import h", "from other import h2 as h")},
                    {"lib.py": LIB.replace("x * 2", "x * 2 + 0")})
    assert "test_h" in _tests(wide), wide
    assert "test_h" not in _tests(own) and "test_g" in _tests(own), own


def test_a_test_the_base_branch_added_runs_when_the_change_edits_it_to_call_what_the_base_removed(history):
    """The base branch added test_g_again and renamed h; the change (written before that) edits the
    test to call h. The graph, of the recorded commit, knows neither: the test runs (and fails)."""
    _, run = history
    tests = TESTS.replace("from other import h", "from other import h2 as h") + (
        "\n\ndef test_g_again():\n    assert g(3) == 6\n")
    pr_tests = tests + "    assert h(3) == 2\n"
    own, _ = run({"other.py": OTHER.replace("def h(", "def h2("), "tests/test_lib.py": tests},
                 {"tests/test_lib.py": pr_tests}, sync=False)
    assert "test_g_again" in _tests(own), own


def test_code_the_change_makes_call_what_the_base_removed_runs_its_tests(history):
    """The base branch renamed h; the change makes f call it: f's tests run (and fail)."""
    _, run = history
    own, _ = run({"other.py": OTHER.replace("def h(", "def h2("),
                  "tests/test_lib.py": TESTS.replace("from other import h", "from other import h2 as h")},
                 {"lib.py": "from other import h\n\n\n" + LIB.replace("x + 1", "h(x) + 2")}, sync=False)
    assert "test_f" in _tests(own), own


def test_a_test_of_a_function_the_base_branch_added_to_call_the_change_runs(history):
    """The base branch added k, which calls g, and a test of k; the graph, of the recorded commit,
    has neither. The change edits g: the test runs."""
    _, run = history
    tests = TESTS.replace("from lib import f, g", "from lib import f, g, k") + (
        "\n\ndef test_k():\n    assert k(1) == 2\n")
    own, _ = run({"lib.py": LIB + "\n\ndef k(x):\n    return g(x)\n", "tests/test_lib.py": tests},
                 {"lib.py": LIB.replace("x * 2", "x * 2 + 0") + "\n\ndef k(x):\n    return g(x)\n"}, sync=False)
    assert "test_k" in _tests(own), own


def test_a_test_of_a_function_the_base_branch_added_runs_when_the_change_edits_it(history):
    """The base branch added k and its test; the graph, of the recorded commit, has neither, so the
    change's edit to k's body names no function the graph knows: the test runs."""
    _, run = history
    tests = TESTS.replace("from lib import f, g", "from lib import f, g, k") + (
        "\n\ndef test_k():\n    assert k(1) == 2\n")
    k = "\n\ndef k(x):\n    y = x * 2\n    return y\n"
    own, _ = run({"lib.py": LIB + k, "tests/test_lib.py": tests},
                 {"lib.py": LIB + k.replace("x * 2", "x * 2 + 0")}, sync=False)
    assert "test_k" in _tests(own), own


def test_a_multiline_signature_keeps_its_body(history):
    """As the test above, k's signature over several lines: its body is still read."""
    _, run = history
    tests = TESTS.replace("from lib import f, g", "from lib import f, g, k") + (
        "\n\ndef test_k():\n    assert k(1) == 2\n")
    k = "\n\ndef k(\n    x,\n):\n    y = x * 2\n    return y\n"
    own, _ = run({"lib.py": LIB + k, "tests/test_lib.py": tests},
                 {"lib.py": LIB + k.replace("x * 2", "x * 2 + 0")}, sync=False)
    assert "test_k" in _tests(own), own


def test_a_flag_the_base_branch_flipped_runs_the_tests_of_its_readers(history):
    """other.py's h calls g only when FLAG is on, and test_h's coverage never reached g. The base
    turns FLAG on; the change edits g: test_h runs."""
    root, run = history
    other = "from lib import g\n\nFLAG = False\n\n\ndef h(x):\n    if FLAG:\n        return g(x)\n    return x - 1\n"
    repo = git.Repo(str(root))
    _commit(repo, root, {"other.py": other}, "h may call g")
    own, _ = run({"other.py": other.replace("FLAG = False", "FLAG = True")},
                 {"lib.py": LIB.replace("x * 2", "x * 2 + 0")})
    assert "test_h" in _tests(own), own


def test_a_wrapper_the_change_left_calling_what_it_renamed_runs_the_tests_of_its_new_callers(history):
    """The base makes h call w, which calls g; the change renames g and doesn't update w: the graph
    synced to the change has no edge from w to it, yet test_h runs (and fails)."""
    root, run = history
    repo = git.Repo(str(root))
    _commit(repo, root, {"other.py": "from lib import g\n\n\ndef w(x):\n    return g(x)\n\n\n"
                                     "def h(x):\n    return x - 1\n"}, "w")
    own, _ = run({"other.py": "from lib import g\n\n\ndef w(x):\n    return g(x)\n\n\n"
                              "def h(x):\n    return w(x) - 1 - x * 2 + x\n"},
                 {"lib.py": LIB.replace("def g(", "def g2(")}, by_commit=True)
    assert "test_h" in _tests(own), own


def test_merge_base_needs_no_head(history):
    root, run = history
    repo = git.Repo(str(root))
    _commit(repo, root, {"lib.py": LIB.replace("x + 1", "x + 1 + 0")}, "main moves on")
    repo.git.checkout("-b", "topic", "HEAD~1")
    _commit(repo, root, {"lib.py": LIB.replace("x * 2", "x * 2 + 0")}, "the change")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--merge-base", "main", "--own-changes",
                                       "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))


def test_a_base_branch_that_changed_nothing_selects_the_same(history):
    """The base branch moved on by a commit that changed no file: --own-changes changes nothing."""
    _, run = history
    own, wide = run({}, {"lib.py": LIB.replace("x * 2", "x * 2 + 0")})
    assert _tests(own) == _tests(wide) == {"test_g"}, (own, wide)


def test_own_changes_needs_base_and_head(history):
    root, _ = history
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json", "--own-changes"])
    assert res.exit_code == 2 and "--own-changes needs --base and --head" in res.output, res.output


def test_definitions_found_by_name_in_any_language():
    from auryn.core import test_impact_lag as lag

    ruby = ["def k", "  g(1)", "end", "", "def other", "  1", "end"]
    assert lag._block(ruby, "k")[:2] == ["def k", "  g(1)"]
    java = ["  public static int k(", "      int x)", "  {", "    return g(x);", "  }", "  void other() {}"]
    assert "    return g(x);" in lag._block(java, "k")
    assert lag._definition_name("static int g(int x) {") == "g"
    assert lag._definition_name("func (s *S) Run(x int) {") == "Run"
    assert lag._definition_name("    y += g(1)") is None
    assert lag.removed_definitions("--- a/x.c\n+++ b/x.c\n@@ -1 +1 @@\n-int g(int x) {\n+int g2(int x) {\n") == {"g"}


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
    assert _tests(own) == {"test_scale", "test_a"}, own
    assert own["coverage_commit_lag"]["left_out"] == 0, own
