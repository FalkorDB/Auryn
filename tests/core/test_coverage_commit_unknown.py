"""The commit a recording's coverage is of, in the cases that used to leave it unknown, and what
selection does when it is unknown. A pull request merged onto a base the coverage lags (the base's
recording still running) counts the lag from that commit: unknown, `--own-changes` used to count no
lag at all, and missed the tests the base gained since (a real pytest run each)."""

from __future__ import annotations

import json
import os

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

LIB = ('def add(a, b):\n    """\n    >>> add(1, 2)\n    3\n    """\n    return a + b\n\n\n'
       "def mul(a, b):\n    return a * b\n")
TESTS = ("from pkg.m import add, mul\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
         "def test_mul():\n    assert mul(2, 3) == 6\n")
NEG = "from pkg.m import mul\n\n\ndef test_mul_negative():\n    assert mul(-2, 3) == -6\n"
ACTOR = git.Actor("T", "t@example.com")


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


def _project(tmp_path, doctests):
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity (the merge below commits)
        cw.set_value("user", "name", "T")
        cw.set_value("user", "email", "t@example.com")
    opts = '[tool.pytest.ini_options]\naddopts = "--doctest-modules"\n' if doctests else "[tool.pytest.ini_options]\n"
    a = _commit(repo, root, {"pkg/__init__.py": "", "pkg/m.py": LIB, "tests/__init__.py": "",
                             "tests/test_m.py": TESTS, "pyproject.toml": opts,
                             ".gitignore": "__pycache__/\n.coverage*\n"}, "A")
    return root, repo, a


def _sync(graph, root, ref):
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=ref, project_name="repo", deep="off", embed="off")


def _run(monkeypatch, root, graph, *args, code=0):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    res = CliRunner().invoke(cli.cli, list(args))
    assert res.exit_code == code, (res.output, repr(res.exception))
    return res


def _json(res):
    text = res.stdout
    return json.JSONDecoder().raw_decode(text[text.index("{"):])[0]


@pytest.mark.parametrize("doctests, egg_info", [(True, False), (False, True), (True, True)])
def test_a_pull_request_merged_onto_a_base_the_coverage_lags_runs_the_tests_the_base_gained(
        monkeypatch, graph, tmp_path, doctests, egg_info):
    """Recorded at A, with a doctest (no node for it in the graph) or an untracked `*.egg-info` (`pip
    install -e .`): the coverage is still A's. main gains B, a test of mul with a negative; a pull
    request off A breaks that, and GitHub merges it onto B before B's recording. `--own-changes`
    counts the lag from A: the new test reaches mul, and runs."""
    root, repo, a = _project(tmp_path, doctests)
    if egg_info:
        (root / "calc.egg-info").mkdir()
        for name in ("PKG-INFO", "SOURCES.txt", "top_level.txt"):
            (root / "calc.egg-info" / name).write_text("calc\n")
    _sync(graph, root, a)
    out = _run(monkeypatch, root, graph, "coverage", "collect", "--path", str(root), "--jobs", "1").output
    assert test_impact.coverage_commit(graph, None) == a, out
    if doctests:  # no node for it: it runs on every change instead
        assert any("add" in t for t in test_impact.unknown_tests(graph, None)), out
    b = _commit(repo, root, {"tests/test_neg.py": NEG}, "B")
    repo.git.checkout("-b", "pr", a)
    _commit(repo, root, {"pkg/m.py": LIB.replace("return a * b", "return abs(a) * b")}, "PR")
    repo.git.checkout("--detach", b)
    repo.git.merge("--no-ff", "--no-edit", "pr")
    m = repo.head.commit.hexsha
    _sync(graph, root, m)
    doc = _json(_run(monkeypatch, root, graph, "tests-for", "--path", str(root), "--base", b, "--head", m,
                     "--json", "--own-changes"))
    assert "tests/test_neg.py::test_mul_negative" in doc["tests"], doc
    assert doc["coverage_commit"] == a and doc["coverage_commit_lag"]["from"] == a, doc


def test_own_changes_with_no_coverage_commit_runs_every_test(monkeypatch, graph, tmp_path):
    """No commit known for the coverage (recorded on uncommitted changes): how far the base moved on
    since is unknown too. `--own-changes` runs every test and says why, rather than count no lag;
    without it, the change still counts from its base (the caller knows where it was recorded)."""
    root, repo, a = _project(tmp_path, doctests=False)
    _sync(graph, root, a)
    _run(monkeypatch, root, graph, "coverage", "collect", "--path", str(root), "--jobs", "1")
    test_impact.set_coverage_commit(graph, None)
    b = _commit(repo, root, {"tests/test_neg.py": NEG}, "B")
    m = _commit(repo, root, {"pkg/m.py": LIB.replace("return a * b", "return abs(a) * b")}, "PR")
    _sync(graph, root, m)
    res = _run(monkeypatch, root, graph, "tests-for", "--path", str(root), "--base", b, "--head", m,
               "--json", "--own-changes")
    doc = _json(res)
    assert doc["run_all"] == ["(the coverage's commit unknown)"] and doc["coverage_commit"] is None, doc
    assert "unknown" in doc["run_all_reason"] and "unknown" in res.stderr, (doc, res.stderr)
    res = _run(monkeypatch, root, graph, "tests-for", "--path", str(root), "--base", b, "--head", m,
               "--own-changes", code=3)
    assert "the coverage's commit is unknown" in res.stderr
    doc = _json(_run(monkeypatch, root, graph, "tests-for", "--path", str(root), "--base", b, "--head", m, "--json"))
    assert not doc["run_all"] and doc["diffed_from"] == b, doc


def test_a_partial_recording_of_an_unknown_coverage_commit_records_every_test(monkeypatch, graph, tmp_path):
    """`--tests --since` moves the coverage on only from the commit it was recorded at, so with none
    known it never could: every test is recorded instead, and the coverage is HEAD's again."""
    root, repo, a = _project(tmp_path, doctests=False)
    _sync(graph, root, a)
    _run(monkeypatch, root, graph, "coverage", "collect", "--path", str(root), "--jobs", "1")
    test_impact.set_coverage_commit(graph, None)
    b = _commit(repo, root, {"pkg/m.py": LIB.replace("return a * b", "return b * a")}, "B")
    _sync(graph, root, b)
    (tmp_path / "tests.txt").write_text("tests/test_m.py::test_mul\n")
    res = _run(monkeypatch, root, graph, "coverage", "collect", "--path", str(root), "--jobs", "1",
               "--tests", str(tmp_path / "tests.txt"), "--since", a)
    assert "recording every test" in res.output and "2 tests listed, 2 ran" in res.output, res.output
    assert test_impact.coverage_commit(graph, None) == b
    # known now: the next one records only its tests, and moves the coverage on from there
    c = _commit(repo, root, {"pkg/m.py": LIB.replace("return a * b", "return (a * b)")}, "C")
    _sync(graph, root, c)
    res = _run(monkeypatch, root, graph, "coverage", "collect", "--path", str(root), "--jobs", "1",
               "--tests", str(tmp_path / "tests.txt"), "--since", b)
    assert "recording every test" not in res.output and "1 ran" in res.output, res.output
    assert test_impact.coverage_commit(graph, None) == c


def test_untracked_build_artifacts_leave_the_tree_clean(tmp_path):
    """An untracked build or run artifact isn't code or configuration a run reads; any other
    untracked file (a test, a module in any language, a runner's config) or a tracked edit is."""
    root, repo, _ = _project(tmp_path, doctests=False)
    assert cli._clean(root)
    for rel in ("calc.egg-info/PKG-INFO", "calc.egg-info/entry_points.txt", "pkg/__pycache__/m.cpython-312.pyc",
                "build/lib/pkg/m.py", ".coverage.host.1", "pip.log", "src/calc.egg-info/SOURCES.txt",
                # a C coverage build's notes, counts and objects in a folder .gitignore doesn't cover
                "deps/lua/src/lapi.gcno", "deps/lua/src/lapi.gcda", "deps/lua/src/lapi.o", "deps/jemalloc/a-conftest.gcno",
                "native/ext.c.gcov", "native/default.profraw", "native/ext.obj"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n")
    assert cli._clean(root)
    for rel in ("tests/test_extra.py", "pkg/gen.TS", "db/schema.sql", "pytest.ini", ".auryn/tests.toml",
                "conftest.py", "data/fixture.json", "deps/lua/src/lapi.c", "native/ext.h", "native/gcno.c"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n")
        assert not cli._clean(root), rel
        (root / rel).unlink()
    assert cli._clean(root)
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-x'\n")
    assert not cli._clean(root)
