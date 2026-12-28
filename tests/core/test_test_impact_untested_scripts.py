"""A Python file the recording's coverage measured, no line of which any test ran -- a script at the
top of the repository nothing imports -- is code no test runs (issue #1240): a change to it selects
nothing and is flagged `uncovered`, not every test. A script a test runs as a child process is
measured there, and selects that test; a file the coverage didn't measure (omitted) still runs
everything. The same from a recording saved in shards and merged (#1232). Real pytest runs in a temp
project, recorded by `coverage collect`."""

from __future__ import annotations

import json
import os
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

LEGACY = """\
import sys


def train(steps):
    return steps * 2


def main():
    print(train(int(sys.argv[1])))


if __name__ == "__main__":
    main()
"""

RUN_ME = """\
def work():
    return 42


if __name__ == "__main__":
    print(work())
"""

TEST_LIB = """\
import pytest

from pkg import lib


def test_lib():
    assert lib.value() == 1


@pytest.mark.slow
def test_lib_slow():
    assert lib.value() == 1
"""

TEST_SCRIPT = """\
import subprocess
import sys


def test_script():
    out = subprocess.run([sys.executable, "run_me.py"], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "42"
"""

FILES = {
    "pytest.ini": "[pytest]\nmarkers =\n    slow: slow tests\n",
    ".coveragerc": "[run]\nomit =\n    outside.py\n",
    "pkg/__init__.py": "",
    "pkg/lib.py": "def value():\n    return 1\n",
    "legacy_train.py": LEGACY,
    "constants_only.py": "STEPS = 10\nNAME = 'x'\n",
    "run_me.py": RUN_ME,
    "outside.py": "def helper():\n    return 3\n",
    "setup.py": "NAME = 'proj'\n",
    "tests/__init__.py": "",
    "tests/test_lib.py": TEST_LIB,
    "tests/test_script.py": TEST_SCRIPT,
    "read_as_data.py": "def unused():\n    return 1\n",
    "lazy.py": "def unused():\n    return 1\n",
    "tests/test_lazy.py": ("def test_lazy():\n    if False:\n        import lazy  # noqa: F401\n"
                           "    assert open('lazy.py').read()\n"),
    "schema_data.py": "FIELDS = ['a', 'b']\n",
    "pkg/reader.py": ("import pathlib\n\n\ndef read():\n"
                      "    return pathlib.Path('schema_data.py').read_text()\n"),
    "tests/test_reader.py": "from pkg import reader\n\n\ndef test_reader():\n    assert 'FIELDS' in reader.read()\n",
    "tests/test_data.py": ("import pathlib\n\n\ndef test_data():\n"
                           "    assert 'def' in pathlib.Path('read_as_data.py').read_text()\n"),
}

SHARDS = {"slow": "-m slow", "rest": "-m 'not slow'"}


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _collect(monkeypatch, root, graph, *args, addopts=None):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    if addopts is None:
        monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_ADDOPTS", addopts)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    cmd = ["coverage", "collect", "--path", str(root)] + ([] if "--merge" in args else ["--jobs", "1"])
    res = CliRunner().invoke(cli.cli, cmd + list(args))
    assert res.exit_code == 0, (res.output, repr(res.exception))


@pytest.fixture(params=["one-run", "shards"])
def project(request, graph, tmp_path, monkeypatch):
    """The project at its base commit, ingested and recorded -- in one run, or in two shards merged."""
    pytest.importorskip("pytest_cov")
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    base = _commit(repo, "base")
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                             cache_root=tmp_path / "cache")
    if request.param == "one-run":
        _collect(monkeypatch, root, graph)
    else:
        for name, opts in SHARDS.items():
            _collect(monkeypatch, root, graph, "--save", str(tmp_path / "shards" / name), addopts=opts)
        _collect(monkeypatch, root, graph, "--merge", str(tmp_path / "shards"))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    return root, repo, base


def _tests_for(monkeypatch, graph, root, base, head):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _change(root, repo, rel, old, new):
    path = root / rel
    text = path.read_text()
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new))
    return _commit(repo, f"{rel}: {old} -> {new}")


def test_the_recording_knows_the_files_it_measured(graph, project):
    files = test_impact.untested_files(graph)
    assert {"legacy_train.py", "constants_only.py", "setup.py", "read_as_data.py"} <= files, files
    # ran (in the test run, in a child), or omitted from the coverage
    assert not files & {"run_me.py", "pkg/lib.py", "outside.py"}, files


@pytest.mark.parametrize("old, new", [
    ("    return steps * 2\n", "    return steps * 3\n"),        # a function's body
    ('if __name__ == "__main__":\n', 'if __name__ == "__main__" and sys.argv:\n'),  # code outside any function
    ("def main():\n", "def extra():\n    return 0\n\n\ndef main():\n"),  # a new function
], ids=["function", "module-level", "new-function"])
def test_a_script_no_test_runs_selects_nothing_and_is_flagged(monkeypatch, graph, project, old, new):
    root, repo, base = project
    head = _change(root, repo, "legacy_train.py", old, new)
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert not sel["run_all"] and not sel["tests"], sel
    assert sel["uncovered"] and all("legacy_train" in u for u in sel["uncovered"]), sel


def test_a_script_a_test_reads_as_data_selects_that_test(monkeypatch, graph, project):
    """A test reading it runs none of its lines: the tests whose files name it run."""
    root, repo, base = project
    head = _change(root, repo, "read_as_data.py", "    return 1\n", "    return 2\n")
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert not sel["run_all"] and set(sel["tests"]) == {"tests/test_data.py::test_data"}, sel
    assert sel["uncovered"], sel



def test_a_script_a_helper_reads_as_data_selects_the_tests_running_the_helper(monkeypatch, graph, project):
    """The file naming it is code a test runs (`reader.read()` opens it), not the test's own file."""
    root, repo, base = project
    head = _change(root, repo, "schema_data.py", "'b'", "'c'")
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert not sel["run_all"] and set(sel["tests"]) == {"tests/test_reader.py::test_reader"}, sel
    assert sel["uncovered"], sel

def test_an_untested_file_with_an_importer_is_still_flagged(monkeypatch, graph, project):
    """An import that never runs: its importer runs, and the file is flagged."""
    root, repo, base = project
    head = _change(root, repo, "lazy.py", "    return 1\n", "    return 2\n")
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert not sel["run_all"] and set(sel["tests"]) == {"tests/test_lazy.py::test_lazy"}, sel
    assert sel["uncovered"], sel


def test_a_module_of_constants_no_test_loads_selects_nothing(monkeypatch, graph, project):
    root, repo, base = project
    head = _change(root, repo, "constants_only.py", "STEPS = 10\n", "STEPS = 11\n")
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert not sel["run_all"] and not sel["tests"], sel
    assert sel["uncovered"], sel


def test_a_script_a_test_runs_as_a_process_selects_that_test(monkeypatch, graph, project):
    root, repo, base = project
    head = _change(root, repo, "run_me.py", "    return 42\n", "    return 6 * 7\n")
    sel = _tests_for(monkeypatch, graph, root, base, head)
    assert not sel["run_all"], sel
    assert set(sel["tests"]) == {"tests/test_script.py::test_script"}, sel


def test_a_file_outside_what_the_coverage_measured_still_runs_everything(monkeypatch, graph, project):
    root, repo, base = project
    head = _change(root, repo, "outside.py", "    return 3\n", "    return 4\n")
    assert _tests_for(monkeypatch, graph, root, base, head)["run_all"] == ["outside.py"]


def test_a_build_script_still_runs_everything(monkeypatch, graph, project):
    """setup.py is measured (at the top of `--cov=.`) and no test runs it, yet the build does."""
    root, repo, base = project
    head = _change(root, repo, "setup.py", "NAME = 'proj'\n", "NAME = 'proj2'\n")
    assert _tests_for(monkeypatch, graph, root, base, head)["run_all"] == ["setup.py"]


def test_a_file_is_measured_only_if_every_runner_measured_it():
    """A runner whose coverage measures no Python (Go, Jest...), or one rooted in another folder,
    could run the file unseen."""
    from auryn.core import test_collect

    c = test_collect.Collected(untested_files={"pytest": {"a.py", "b/c.py"}})
    assert test_collect.untested_everywhere(c) == {"a.py", "b/c.py"}
    c.untested_files["pytest-b"] = {"b/c.py"}
    assert test_collect.untested_everywhere(c) == {"b/c.py"}
    c.untested_files["go"] = set()
    assert test_collect.untested_everywhere(c) == set()
    assert test_collect.untested_everywhere(test_collect.Collected()) == set()


def test_shards_keep_what_every_shard_of_a_runner_measured(tmp_path):
    """Merged: a runner's files are those each of its shards measured; a shard saved before the
    files were kept measured none known."""
    from auryn.core import recording, test_collect

    def saved(name, files, runners=("pytest",)):
        c = test_collect.Collected(listed=[f"tests/test_{name}.py::test_a"], untested_files=files)
        c.coverage = {f"tests/test_{name}.py::test_a": {"pkg/lib.py": {1}}}
        return recording.load(recording.save(str(tmp_path / name), recording.Saved(
            collected=c, runners=list(runners), all_runners=list(runners))))

    a = saved("a", {"pytest": {"a.py", "b.py"}})
    b = saved("b", {"pytest": {"a.py"}})
    assert recording.merge([a, b]).untested_files == {"pytest": {"a.py"}}
    sidecar = tmp_path / "b" / recording.SIDECAR
    doc = json.loads(sidecar.read_text())
    del doc["untested_files"]
    sidecar.write_text(json.dumps(doc))
    old = recording.load(str(tmp_path / "b"))
    assert old.collected.untested_files == {"pytest": set()}
    assert test_collect.untested_everywhere(recording.merge([a, old])) == set()


def test_only_a_reader_of_every_context_tells_a_file_untested(tmp_path):
    """`coverage json`, or Auryn's reader under a `[report] contexts` setting, may leave out the
    context that ran a file: no file is told untested from them."""
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "b.py").write_text("y = 1\n")
    for doc, want in (
            ({"auryn_contexts": 1, "contexts": ["t.py::t|run"], "files": [["a.py", [[[1], [0]]]], ["b.py", []]]}, {"b.py"}),
            ({"auryn_contexts": 1, "contexts": [], "files": [["b.py", []]], "filtered": True}, set()),
            ({"files": {"b.py": {"contexts": {}}}}, set())):
        report = tmp_path / "cov.json"
        report.write_text(json.dumps(doc))
        untested, ran = set(), set()
        test_impact.read_pytest_json(str(report), str(tmp_path), untested=untested, ran=ran)
        assert untested == want, doc
        assert ran == ({"a.py"} if doc.get("files") and isinstance(doc["files"], list) and len(doc["files"]) == 2
                       else set()), doc


def test_coverage_that_runs_a_file_takes_it_from_the_untested(graph, tmp_path):
    """Any later ingest that sees the file run (an imported report of some tests) retires the claim."""
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "a.py").write_text("def f():\n    return 1\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text("from pkg import a\n\n\ndef test_a():\n    assert a.f()\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_a.py::test_a": {"tests/test_a.py": {5}}}, complete=True,
                                untested_files={"pkg/a.py", "other.py"})
    assert test_impact.untested_files(graph) == {"pkg/a.py", "other.py"}
    test_impact.ingest_coverage(graph, {"tests/test_a.py::test_a": {"pkg/a.py": {2}}})
    assert test_impact.untested_files(graph) == {"other.py"}
    # a file a child ran only the definitions of: no coverage kept, but the raw report saw it run
    test_impact.ingest_coverage(graph, {"tests/test_a.py::test_a": {"tests/test_a.py": {5}}}, ran_files={"other.py"})
    assert test_impact.untested_files(graph) == set()
