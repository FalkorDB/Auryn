"""`auryn tests-for --json`'s `run_all_code`: of the files that need every test, those that are code
the graph holds (or no file at all). A recording can keep the coverage of the tests the others (a
lockfile, a workflow) don't otherwise select: they change how the suite runs, not what a test runs."""
from __future__ import annotations

import json

import git
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {"lib.py": "def f(x):\n    return x + 1\n", "tests/__init__.py": "",
         "tests/test_lib.py": "from lib import f\n\n\ndef test_f():\n    assert f(1) == 2\n",
         "uv.lock": "version = 1\n", ".github/workflows/ci.yml": "on: push\n"}
ACTOR = git.Actor("T", "t@example.com")


def _setup(graph, tmp_path, monkeypatch, covered=None):
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    base = repo.index.commit("base", author=ACTOR, committer=ACTOR).hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.mark_tests(graph, ["tests/test_lib.py::test_f"], str(root))
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_f": {"lib.py": {2}, "tests/test_lib.py": {5}}},
                                complete=True)
    test_impact.set_coverage_commit(graph, covered or base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, repo, base


def _json(root, base):
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD", "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return json.JSONDecoder().raw_decode(res.stdout[res.stdout.index("{"):])[0]


def test_a_lockfile_and_a_workflow_need_every_test_but_are_no_code(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (root / "uv.lock").write_text("version = 2\n")
    (root / ".github/workflows/ci.yml").write_text("on: [push, pull_request]\n")
    (root / "lib.py").write_text("def f(x):\n    return x + 1 + 0\n")
    repo.git.add(A=True)
    repo.index.commit("bump", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert "uv.lock" in doc["run_all"] and doc["run_all_code"] == [], doc
    assert "tests/test_lib.py::test_f" in doc["tests"], doc  # the rest of the selection, still there
    assert doc["selected_tests"] == doc["known_tests"] == 1 and doc["run_all_rest"]["selected_tests"] == 1, doc


def test_a_missing_coverage_commit_counts_as_code(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch, covered="0123456789abcdef0123456789abcdef01234567")
    (root / "lib.py").write_text("def f(x):\n    return x + 2\n")
    repo.git.add(A=True)
    repo.index.commit("edit", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all"] and doc["run_all_code"] == doc["run_all"] and doc["run_all_rest"] is None, doc


def test_no_run_all_no_code(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (root / "lib.py").write_text("def f(x):\n    return x + 2\n")
    repo.git.add(A=True)
    repo.index.commit("edit", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all"] == [] and doc["run_all_code"] == [] and doc["run_all_rest"] is None, doc


def test_a_lockfile_leaves_the_rest_of_the_selection_complete(graph, tmp_path, monkeypatch):
    """A recording keeps the coverage of the tests the selection leaves out: what a lockfile's change
    stops short (a new declared test file, a docstring's documentation tests) is still selected."""
    (tmp_path / "proj" / ".auryn").mkdir(parents=True)
    (tmp_path / "proj" / ".auryn" / "tests.toml").write_text(
        '[[runner]]\nkind = "pytest"\ntests = ["tests/test_*.py"]\ndocs = ["tests/test_docstrings.py"]\n')
    (tmp_path / "proj" / "tests").mkdir()
    (tmp_path / "proj" / "tests" / "test_docstrings.py").write_text("def test_docstrings():\n    pass\n")
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact.mark_tests(graph, ["tests/test_docstrings.py::test_docstrings"], str(root))
    test_impact.ingest_coverage(graph, {"tests/test_docstrings.py::test_docstrings": {}})
    (root / "uv.lock").write_text("version = 2\n")
    (root / "lib.py").write_text('def f(x):\n    """Add one."""\n    return x + 1\n')
    (root / "tests" / "test_new.py").write_text("def test_new():\n    pass\n")
    repo.git.add(A=True)
    repo.index.commit("bump", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all"] == ["uv.lock"] and doc["run_all_code"] == [], doc
    assert doc["run_all_rest"]["selected_tests"] >= 2, doc  # (test_f, the new file: a count of its own)
    assert {"tests/test_docstrings.py", "tests/test_new.py"} <= {t.split("::")[0] for t in doc["tests"]}, doc


def test_a_file_the_code_may_read_counts_as_code(graph, tmp_path, monkeypatch):
    """A root `settings.json` needs every test, and the code may read it at run time: what a test runs
    may change, so it is no lockfile or workflow."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (root / "settings.json").write_text('{"mode": "fast"}\n')
    (root / "uv.lock").write_text("version = 2\n")
    repo.git.add(A=True)
    repo.index.commit("settings", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all_code"] == ["settings.json"] and doc["run_all_rest"] is None, doc


def test_a_root_lockfile_of_code_that_runs_once_per_process_counts_as_code(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    graph.query("MATCH (f {name: 'f'}) SET f._order_dependent = true")
    (root / "uv.lock").write_text("version = 2\n")
    repo.git.add(A=True)
    repo.index.commit("bump", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all_code"] == ["uv.lock (its code runs once per process)"], doc


def test_the_rest_counts_new_tests_in_the_suite(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (root / "uv.lock").write_text("version = 2\n")
    (root / "lib.py").write_text("def f(x):\n    return x + 1 + 0\n")
    (root / "tests" / "test_new.py").write_text("def test_new():\n    pass\n")
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text('[[runner]]\nkind = "pytest"\ntests = ["tests/test_*.py"]\n')
    repo.git.add(A=True)
    repo.index.commit("bump", author=ACTOR, committer=ACTOR)
    rest = _json(root, base)["run_all_rest"]
    assert rest["selected_tests"] <= rest["known_tests"] and rest["known_tests"] == 2, rest


def test_a_manifest_anywhere_counts_as_code_when_code_runs_once_per_process(graph, tmp_path, monkeypatch):
    """A dependency manifest or requirements file may serve the whole repository: with code that
    runs once per process anywhere, it counts as code, wherever it is."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    graph.query("MATCH (f {name: 'f'}) SET f._order_dependent = true")
    (root / "pyproject.toml").write_text("[project]\nname = 'p'\n")
    (root / "ci").mkdir()
    (root / "ci" / "requirements.txt").write_text("pytest\n")
    repo.git.add(A=True)
    repo.index.commit("deps", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all"] and doc["run_all_rest"] is None, doc
    assert all(e in doc["run_all_code"] for e in doc["run_all"]), doc


def test_a_package_manifest_counts_as_code(graph, tmp_path, monkeypatch):
    """A package.json's scripts or entry points can change what runs: no lockfile."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (root / "package.json").write_text('{"name": "p", "main": "other.js"}\n')
    repo.git.add(A=True)
    repo.index.commit("manifest", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert "package.json" in doc["run_all_code"] and doc["run_all_rest"] is None, doc


def test_a_lockfile_counts_as_code_with_shared_setup(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    graph.query("MATCH (f {name: 'f'}) SET f._order_scope = ['tests/test_lib.py']")
    (root / "uv.lock").write_text("version = 2\n")
    repo.git.add(A=True)
    repo.index.commit("bump", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert doc["run_all"] and all(e in doc["run_all_code"] for e in doc["run_all"]), doc


def test_a_manifest_or_a_submodule_in_a_ci_folder_is_code():
    """The CI folder's shortcut never hides a package manifest (its scripts can run code) or a
    submodule (its code is outside the graph)."""
    assert cli._environment_only(".github/workflows/ci.yml")
    assert not cli._environment_only(".github/scripts/package.json")
    assert not cli._environment_only(".github/vendor", frozenset({".github/vendor"}))
    assert cli._environment_only("claude-plugin/uv.lock")
