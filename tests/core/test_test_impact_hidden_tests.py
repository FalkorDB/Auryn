"""Tests the graph has no node for are never dropped from a selection (issue #1211): tests defined
under a module-level `if`/`try` (moto's `if not settings.TEST_SERVER_MODE:`) and methods under a
class-level `if` are nodes, so the code they run selects them; and a test the parser still can't
see (made by `globals()[...] = ...`) runs on every change. Real pytest runs in a temp project."""

from __future__ import annotations

import json
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

LIB = """\
FLAG = False


def guarded():
    return 1


def tried():
    return 2


def methodic():
    return 3


def plain():
    return 5


def dynamic():
    return 6
"""

TESTS = """\
from pkg.lib import FLAG, dynamic, guarded, methodic, plain, tried

if True:
    def test_if_true():
        assert guarded() == 1

if not FLAG:
    def test_if_not_flag():
        assert guarded() == 1

try:
    def test_in_try():
        assert tried() == 2
except ImportError:
    pass


class TestGuarded:
    if True:
        def test_method_in_if(self):
            assert methodic() == 3


def test_plain():
    assert plain() == 5


def _make():
    def check():
        assert dynamic() == 6
    return check


globals()["test_made"] = _make()
"""

T = "tests/test_guarded.py::"


def _project(tmp_path):
    root = tmp_path / "proj"
    for rel, text in {"pytest.ini": "[pytest]\n", "pkg/__init__.py": "", "pkg/lib.py": LIB,
                      "tests/test_guarded.py": TESTS}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return root, repo


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _record(graph, root, only=None):
    """Run the suite (or the tests `only` names) with per-test coverage and ingest it, as
    `auryn coverage collect` does."""
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable,
                                 **({"want": test_collect._wanted(set(only)), "subset": True} if only else {}))
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root), unmark=only is None)
    return out, test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=only is None,
                                            unmeasured=out.unmeasured, measured=out.measured)


def _tests_for(monkeypatch, graph, root, base, head):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _change(root, repo, old, new):
    lib = root / "pkg" / "lib.py"
    lib.write_text(lib.read_text().replace(old, new))
    return _commit(repo, f"{old} -> {new}")


@pytest.fixture
def recorded(graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path)
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out, rep = _record(graph, root)
    return root, repo, base, out, rep


def test_tests_under_module_and_class_level_blocks_are_selected_by_what_they_run(monkeypatch, graph, recorded):
    root, repo, base, out, rep = recorded
    assert T + "test_made" in out.listed and rep.unresolved == [T + "test_made"]  # only the made one
    for old, new, want in [
        ("return 1", "return 11", {"test_if_true", "test_if_not_flag"}),
        ("return 2", "return 22", {"test_in_try"}),
        ("return 3", "return 33", {"TestGuarded::test_method_in_if"}),
    ]:
        head = _change(root, repo, old, new)
        sel = _tests_for(monkeypatch, graph, root, base, head)
        assert set(sel["tests"]) == {T + t for t in want} | {T + "test_made"}, (old, sel["tests"])
        assert not sel["run_all"]
        repo.git.reset("--hard", base)


def test_a_recorded_test_with_no_node_runs_on_every_change(monkeypatch, graph, recorded):
    root, repo, base, _, _ = recorded
    assert test_impact.unknown_tests(graph) == [T + "test_made"]
    head = _change(root, repo, "return 5", "return 55")
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert set(sel["tests"]) == {T + "test_made", T + "test_plain"}
    assert sel["tests"][T + "test_made"] == ["no node in the graph"]
    assert not sel["run_all"]
    # a partial recording that doesn't run it keeps it; a whole-suite one without it drops it
    repo.git.reset("--hard", base)
    _record(graph, root, only=[T + "test_plain"])
    assert test_impact.unknown_tests(graph) == [T + "test_made"]
    (root / "tests" / "test_guarded.py").write_text(TESTS.replace('globals()["test_made"] = _make()\n', ""))
    _record(graph, root)
    assert test_impact.unknown_tests(graph) == []


def test_a_test_whose_node_is_gone_runs_on_every_change(graph, recorded):
    """The graph lost a recorded test's node (behind the code, or a definition the parser misses):
    the next recording can't place it, and the selection still runs it."""
    root, _, _, _, _ = recorded
    graph.query("MATCH (f:Function {name: 'test_plain'}) DETACH DELETE f")
    _record(graph, root)
    assert test_impact.unknown_tests(graph) == [T + "test_made", T + "test_plain"]
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(9, 9)]}, source_root=str(root))
    assert sel.tests[T + "test_plain"] == ["no node in the graph"] and T + "test_in_try" in sel.tests
    assert not sel.run_all


def test_an_unknown_test_the_change_or_the_runners_list_removes_is_not_selected(graph, recorded):
    root, _, _, _, _ = recorded
    made = T + "test_made"

    def without_tests(path):  # the change deletes the test file
        return None if path.startswith("tests/") else (root / path).read_text()
    assert made in test_impact.select_tests(graph, {"pkg/lib.py": [(9, 9)]}, source_root=str(root)).tests
    assert made not in test_impact.select_tests(graph, {"pkg/lib.py": [(9, 9)]}, source_root=without_tests).tests
    # the runner's list no longer has it -- even a list of only tests with no node speaks for Python
    assert made not in test_impact.select_tests(graph, {"pkg/lib.py": [(9, 9)]}, source_root=str(root),
                                                test_list=[T + "test_renamed"]).tests
    test_impact.mark_tests(graph, [T + "test_renamed"], str(root))
    assert test_impact.unknown_tests(graph) == [T + "test_renamed"]


def test_a_listed_unknown_test_stays_without_an_outcome_and_a_go_package_id_is_no_file(graph, recorded):
    root, _, _, out, _ = recorded
    # listed with no node, and the whole suite's coverage has no outcome for it: still a test
    test_impact.mark_tests(graph, [*out.listed, T + "test_listed_only"], str(root))
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured)
    assert test_impact.unknown_tests(graph) == [T + "test_listed_only", T + "test_made"]
    # a Go id names its package's folder, which may have a dot: a folder, not a deleted file
    (root / "api.v2").mkdir()
    test_impact._update_unknown_tests(graph, None, ["api.v2::TestGenerated"], [])
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(9, 9)]}, source_root=str(root))
    assert sel.tests["api.v2::TestGenerated"] == ["no node in the graph"]
