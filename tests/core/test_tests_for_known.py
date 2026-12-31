"""`auryn tests-for --json --known`: the known test ids, the failing ones and the graph's size, for a
post-merge check that compares a full run of the suite with a pull request's selection."""
from __future__ import annotations

import json
import sys

import git
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {
    "pkg/__init__.py": "",
    "pkg/a.py": "def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x * 2\n",
    "tests/__init__.py": "",
    "tests/test_a.py": (
        "import os\n\nfrom pkg.a import f, g\n\n\n"
        "def test_f():\n    assert f(1) == 2\n\n\n"
        "def test_g():\n    assert g(2) == (5 if os.environ.get('BREAK_G') == '1' else 4)\n"
    ),
}


def _setup(graph, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    actor = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    base = repo.index.commit("base", author=actor, committer=actor).hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    # the recording: test_g fails in it
    monkeypatch.setenv("BREAK_G", "1")
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    monkeypatch.delenv("BREAK_G")
    assert not out.errors and out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root))
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True, failed=out.failed,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded,
                                durations=out.durations, skipped_cases=out.skipped_cases)
    test_impact.set_coverage_commit(graph, base)
    (root / "pkg/a.py").write_text(FILES["pkg/a.py"].replace("x + 1", "x + 1 + 0"))
    repo.git.add(A=True)
    repo.index.commit("edit f", author=actor, committer=actor)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, base


def _run(root, base, *extra):
    return CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD", *extra])


def _json(res):
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return json.loads(res.stdout[res.stdout.index("{"):])


def test_known_adds_the_ids_the_failing_ones_and_the_graph_size(graph, tmp_path, monkeypatch):
    root, base = _setup(graph, tmp_path, monkeypatch)
    doc = _json(_run(root, base, "--json", "--known"))
    assert "tests/test_a.py::test_f" in doc["tests"]  # (test_g too: it failed last time)
    assert doc["known_ids"] == ["tests/test_a.py::test_f", "tests/test_a.py::test_g"]
    assert doc["known_tests"] == len(doc["known_ids"])  # (no parametrized test here: the same count)
    assert doc["failing_ids"] == ["tests/test_a.py::test_g"]
    nodes = graph.ro_query("MATCH (n) RETURN count(n)").result_set[0][0]
    edges = graph.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
    assert (doc["graph_nodes"], doc["graph_edges"]) == (nodes, edges) and nodes > 0 and edges > 0


def test_without_known_the_output_is_unchanged(graph, tmp_path, monkeypatch):
    root, base = _setup(graph, tmp_path, monkeypatch)
    doc = _json(_run(root, base, "--json"))
    assert not {"known_ids", "failing_ids", "graph_nodes", "graph_edges"} & set(doc)


def test_known_needs_json(graph, tmp_path, monkeypatch):
    root, base = _setup(graph, tmp_path, monkeypatch)
    res = _run(root, base, "--known")
    assert res.exit_code == 2 and "--json" in res.output


INHERITED = {
    "pkg/__init__.py": "",
    "pkg/a.py": "def f(x):\n    return x + 1\n",
    "tests/__init__.py": "",
    "tests/test_c.py": (
        "import os\n\nfrom pkg.a import f\n\n\n"
        "class Contract:  # an abstract base: its test runs under each class that extends it\n"
        "    def test_f(self):\n        assert f(1) == 2 and type(self).__name__ != os.environ.get('BREAK')\n\n\n"
        "class TestOne(Contract):\n    pass\n\n\nclass TestTwo(Contract):\n    pass\n"
    ),
}
ONE, TWO = "tests/test_c.py::TestOne::test_f", "tests/test_c.py::TestTwo::test_f"


def _record(graph, root, monkeypatch, broken):
    monkeypatch.setenv("BREAK", broken)
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root))
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True, failed=out.failed,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded,
                                durations=out.durations, skipped_cases=out.skipped_cases)


def test_an_inherited_test_fails_by_its_class_not_by_every_class_that_runs_it(graph, tmp_path, monkeypatch):
    """One test method, run under two classes: one node, two ids. The class whose run failed is
    failing, not its sibling, so a sibling that passed then and fails later is a new failure."""
    root = tmp_path / "proj"
    for rel, text in INHERITED.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    actor = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    base = repo.index.commit("base", author=actor, committer=actor).hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    _record(graph, root, monkeypatch, "TestTwo")
    doc = _json(_run(root, base, "--json", "--known"))
    assert doc["known_ids"] == [ONE, TWO]
    assert doc["failing_ids"] == [TWO]
    assert doc["tests"] == {TWO: ["failed last run"]}  # that class only
    # the sibling passed then, fails now; the one that failed passes
    _record(graph, root, monkeypatch, "TestOne")
    assert _json(_run(root, base, "--json", "--known"))["failing_ids"] == [ONE]



def test_a_new_test_counts_in_the_suite_so_the_selection_is_never_larger(graph, tmp_path, monkeypatch):
    """A test added since the recording is selected, and counted in the suite too: every known test
    selected plus the new one read "3 of 2" before."""
    root, base = _setup(graph, tmp_path, monkeypatch)
    repo = git.Repo(str(root))
    with open(root / "tests/test_a.py", "a") as fh:
        fh.write("\n\ndef test_new():\n    assert f(0) == 1\n")
    repo.git.add(A=True)
    repo.index.commit("a new test", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    doc = _json(_run(root, base, "--json"))
    assert set(doc["tests"]) == {"tests/test_a.py::test_f", "tests/test_a.py::test_g", "tests/test_a.py::test_new"}, doc
    assert (doc["selected_tests"], doc["known_tests"]) == (3, 3), doc
