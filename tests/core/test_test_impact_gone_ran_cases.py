"""A test that ran code a later commit removed is selected until a recording runs it again (`_gone_ran`,
#1342). A parametrized test re-recorded by a push keeps its cases ("rebuilt", not "replaced"), and used
to keep the mark too: it ran on every pull request and push -- a CHANGELOG-only commit's included --
until the next full recording. Re-recorded whole, its mark goes. A real pytest run each."""

from __future__ import annotations

import json
import os

import git
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

LIB = "def from_rfc(x):\n    return x + 1\n\n\ndef parse(x):\n    return from_rfc(x)\n\n\ndef other(x):\n    return x * 2\n"
LIB_B = "def parse(x):\n    return x + 1\n\n\ndef other(x):\n    return x * 2\n"
TESTS = ("import pytest\n\nfrom pkg.m import other, parse\n\n\n"
         "@pytest.mark.parametrize('x', [1, 2, 3])\ndef test_parse(x):\n    assert parse(x) == x + 1\n\n\n"
         "def test_other():\n    assert other(2) == 4\n")
ACTOR = git.Actor("T", "t@example.com")
PARSE = "tests/test_m.py::test_parse"


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


def _cli(*args):
    res = CliRunner().invoke(cli.cli, list(args))
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return res


def _marked(graph):
    return {n for (n,) in graph.ro_query("MATCH (t:Entity) WHERE t._gone_ran IS NOT NULL RETURN t.name").result_set}


def _removed(monkeypatch, graph, tmp_path):
    """Recorded at A; B removes from_rfc, which test_parse's cases ran: B's resync marks it."""
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root), initial_branch="main")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    a = _commit(repo, root, {"pkg/__init__.py": "", "pkg/m.py": LIB, "tests/__init__.py": "", "tests/test_m.py": TESTS,
                             "CHANGELOG.md": "# Changes\n", "pyproject.toml": "[tool.pytest.ini_options]\n",
                             ".gitignore": "__pycache__/\n.coverage*\n"}, "A")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=a, project_name="repo", deep="off", embed="off")
    _cli("coverage", "collect", "--path", str(root), "--jobs", "1")
    b = _commit(repo, root, {"pkg/m.py": LIB_B}, "B: from_rfc goes")  # (the push's resync, then its recording)
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=b, project_name="repo", deep="off", embed="off")
    assert _marked(graph) == {"test_parse"}
    return root, repo, a, b


def test_a_parametrized_test_re_recorded_loses_its_removed_code_mark(monkeypatch, graph, tmp_path):
    root, repo, a, b = _removed(monkeypatch, graph, tmp_path)
    sel = json.loads(_cli("tests-for", "--path", str(root), "--base", a, "--head", b, "--json").stdout)
    assert PARSE in sel["tests"], sel
    listing = tmp_path / "tests.txt"
    listing.write_text("\n".join(sel["tests"]) + "\n")
    _cli("coverage", "collect", "--path", str(root), "--jobs", "1", "--tests", str(listing), "--since", a)
    assert not _marked(graph)
    c = _commit(repo, root, {"CHANGELOG.md": "# Changes\n\n- from_rfc removed\n"}, "C: the changelog")
    sel = json.loads(_cli("tests-for", "--path", str(root), "--base", b, "--head", c, "--json").stdout)
    assert not sel["tests"] and not sel["run_all"], sel


def test_a_parametrized_test_part_of_whose_cases_ran_keeps_the_mark(monkeypatch, graph, tmp_path):
    """Only case 1 of three ran again: cases 2 and 3 still have only the coverage from before."""
    _removed(monkeypatch, graph, tmp_path)
    test_impact.ingest_coverage(graph, {f"{PARSE}[1]": {"pkg/m.py": {2}, "tests/test_m.py": {8}}})
    assert _marked(graph) == {"test_parse"}


def test_a_parametrized_test_whose_cases_were_not_known_keeps_the_mark(monkeypatch, graph, tmp_path):
    """Coverage imported without its cases (`coverage ingest`), then a recording of one case: which
    of its cases ran before isn't known, so the others may still have only the old coverage."""
    _removed(monkeypatch, graph, tmp_path)
    graph.query("MATCH (t:Entity {name: 'test_parse'}) REMOVE t._cases")
    test_impact.ingest_coverage(graph, {f"{PARSE}[1]": {"pkg/m.py": {2}, "tests/test_m.py": {8}}})
    assert _marked(graph) == {"test_parse"}
