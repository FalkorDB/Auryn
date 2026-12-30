"""`coverage collect` lists a pytest suite whatever verbosity the project asks for: its `addopts` (or
PYTEST_ADDOPTS) go before Auryn's arguments, so a `-q` there (pytest's own documented `-ra -q`) made the
listing `-qq` -- per-file counts -- and a `-v` (marshmallow's) a tree: no test was listed, nothing was ever
recorded, and every pull request ran the whole suite. A listing that still names no test while pytest
found some fails loudly, with the cause. A real pytest run each."""

from __future__ import annotations

import os

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

LIB = "def add(a, b):\n    return a + b\n"
TESTS = "from pkg.m import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\ndef test_add_zero():\n    assert add(0, 2) == 2\n"
ACTOR = git.Actor("T", "t@example.com")


def _project(graph, tmp_path, ini, extra=None):
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root), initial_branch="main")
    files = {"pkg/__init__.py": "", "pkg/m.py": LIB, "tests/__init__.py": "", "tests/test_m.py": TESTS,
             "pyproject.toml": ini, ".gitignore": "__pycache__/\n.coverage*\n", **(extra or {})}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    sha = repo.index.commit("A", author=ACTOR, committer=ACTOR).hexsha
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=sha, project_name="repo", deep="off", embed="off")
    return root


def _collect(monkeypatch, graph, root, env_addopts=None):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    if env_addopts is None:
        monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_ADDOPTS", env_addopts)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    return CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "1"])


def _recorded(graph) -> set[str]:
    return {t for (ids,) in graph.ro_query("MATCH (t:Entity) WHERE t.is_test = true RETURN t.test_ids").result_set
            for t in ids or ()}


@pytest.mark.parametrize("ini, env", [
    ('[tool.pytest.ini_options]\naddopts = "-ra -q"\n', None),  # pytest's documented example: -qq
    ('[tool.pytest.ini_options]\naddopts = "-v"\n', None),  # marshmallow's: a tree
    ('[tool.pytest.ini_options]\naddopts = "-vv"\n', None),
    ("[tool.pytest.ini_options]\n", "-q"),  # in PYTEST_ADDOPTS
    ("[tool.pytest.ini_options]\n", "-v"),
])
def test_the_listing_names_every_test_whatever_the_project_verbosity(monkeypatch, graph, tmp_path, ini, env):
    root = _project(graph, tmp_path, ini)
    res = _collect(monkeypatch, graph, root, env)
    assert res.exit_code == 0, (res.output, repr(res.exception))
    assert _recorded(graph) == {"tests/test_m.py::test_add", "tests/test_m.py::test_add_zero"}, res.output


def test_a_listing_that_names_no_test_while_pytest_found_some_fails_loudly(monkeypatch, graph, tmp_path):
    """A plugin of the project's that changes the listing's output (here: the verbosity, after the
    arguments are read) leaves no id to record: an error naming it, not a silent empty recording."""
    conftest = "def pytest_configure(config):\n    config.option.verbose = 0\n"
    root = _project(graph, tmp_path, "[tool.pytest.ini_options]\n", {"conftest.py": conftest})
    res = _collect(monkeypatch, graph, root)
    assert res.exit_code != 0, res.output
    assert "found tests but listed none" in res.output, res.output
    assert not _recorded(graph)


def test_a_suite_with_no_test_whose_hook_turns_exit_5_into_0_records_nothing_and_no_error(monkeypatch, graph, tmp_path):
    """Every test module skipped at import (an optional dependency missing), and a hook that makes
    "none collected" a success: nothing to list, not an unreadable listing."""
    conftest = "def pytest_sessionfinish(session, exitstatus):\n    if exitstatus == 5:\n        session.exitstatus = 0\n"
    skipped = "import pytest\n\npytest.importorskip('no_such_module_here')\n\n\n" + TESTS
    root = _project(graph, tmp_path, "[tool.pytest.ini_options]\n", {"conftest.py": conftest, "tests/test_m.py": skipped})
    res = _collect(monkeypatch, graph, root)
    assert "found tests but listed none" not in res.output, res.output
    assert not _recorded(graph)
