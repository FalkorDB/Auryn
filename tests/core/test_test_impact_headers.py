"""A change to a Python function's header -- a decorator, a default value, an annotation -- is a
change to code its module runs at import (issue #1225): it selects what a change to that module's
code outside any function selects (every test running the module's code), not only the function's
callers. A change to the body or a docstring stays narrow. Real pytest runs in
a temp project."""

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
import functools


def register(f):
    @functools.wraps(f)
    def wrapper(*args):
        return f(*args)
    return wrapper


def called(x, scale=2):
    return x * scale


def other(x: int):
    return x + 1


@register
def decorated(
    x,
    flag=True,
):
    return x if flag else -x


def body(x):
    \"\"\"Doc.\"\"\"
    return x


def listed(
    items=(
        # the usual
        1,
    ),
):
    return items
"""

TYPED = """\
from __future__ import annotations


def typed(x: int) -> int:
    return x


def peer(x):
    return x
"""

FILES = {
    "pytest.ini": "[pytest]\n",
    "pkg/__init__.py": "",
    "pkg/lib.py": LIB,
    "pkg/typed.py": TYPED,
    "pkg/util.py": "def util():\n    return 1\n",
    "tests/__init__.py": "",
    "tests/test_called.py": "from pkg import lib\n\n\ndef test_called():\n    assert lib.called(1) == 2\n",
    "tests/test_other.py": "from pkg import lib\n\n\ndef test_other():\n    assert lib.other(1) == 2\n",
    "tests/test_decorated.py": "from pkg import lib\n\n\ndef test_decorated():\n    assert lib.decorated(1) == 1\n",
    "tests/test_body.py": "from pkg import lib\n\n\ndef test_body():\n    assert lib.body(1) == 1\n",
    "tests/test_typed.py": ("from pkg import typed\n\n\ndef test_typed():\n    assert typed.typed(1) == 1\n\n\n"
                            "def test_peer():\n    assert typed.peer(1) == 1\n"),
    "tests/test_util.py": "from pkg import util\n\n\ndef test_util():\n    assert util.util() == 1\n",
}

LIB_TESTS = {f"tests/test_{n}.py::test_{n}" for n in ("called", "other", "decorated", "body")}


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


@pytest.fixture
def project(graph, tmp_path):
    """The project at its base commit, ingested with the whole suite's coverage."""
    pytest.importorskip("pytest_cov")
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    base = _commit(repo, "base")
    cache = tmp_path / "cache"
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                             cache_root=cache)
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root))
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    return root, repo, base, cache


def _tests_for(monkeypatch, graph, root, base, head):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout)
    assert not sel["run_all"], sel
    return set(sel["tests"])


def _change(root, repo, rel, old, new):
    path = root / rel
    text = path.read_text()
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new))
    return _commit(repo, f"{old} -> {new}")


@pytest.mark.parametrize("old, new", [
    ("def called(x, scale=2):", "def called(x, scale=1/0):"),        # a default no test reads
    ("@register\ndef decorated(", "@functools.lru_cache(maxsize=1)\ndef decorated("),  # a decorator
    ("    flag=True,\n", "    flag=False,\n"),                         # a signature over several lines
    ("def other(x: int):", "def other(x: float):"),                    # an annotation Python evaluates
    ("@register\n", ""),                                               # a decorator removed
    ("def called(x, scale=2):", "def called(x, scale):"),              # a default removed
], ids=["default", "decorator", "multi-line-signature", "annotation", "decorator-removed", "default-removed"])
def test_a_header_edit_selects_every_test_running_the_modules_code(monkeypatch, graph, project, old, new):
    """(A decorator is above the `def` line a function's span starts on: outside any function
    already, so selected this way before #1225 too.)"""
    root, repo, base, _ = project
    head = _change(root, repo, "pkg/lib.py", old, new)
    # the tests that never call the edited function too (test_other, test_body) -- not those of
    # modules that don't import it
    assert _tests_for(monkeypatch, graph, root, base, head) == LIB_TESTS


def test_a_body_or_docstring_edit_stays_narrow(monkeypatch, graph, project):
    root, repo, base, _ = project
    head = _change(root, repo, "pkg/lib.py", "    return x * scale\n", "    return x * scale + 0\n")
    assert _tests_for(monkeypatch, graph, root, base, head) == {"tests/test_called.py::test_called"}
    repo.git.reset("--hard", base)
    head = _change(root, repo, "pkg/lib.py", '"""Doc."""', '"""Documented."""')
    assert _tests_for(monkeypatch, graph, root, base, head) == set()
    # a comment inside a default changed beside a body edit: the body edit's tests alone
    repo.git.reset("--hard", base)
    (root / "pkg/lib.py").write_text(LIB.replace("# the usual", "# the default").replace(
        "    return x * scale\n", "    return x * scale + 0\n"))
    head = _commit(repo, "comment in a default, and a body")
    assert _tests_for(monkeypatch, graph, root, base, head) == {"tests/test_called.py::test_called"}


def test_an_annotation_python_never_evaluates_is_the_functions_own(monkeypatch, graph, project):
    """Under `from __future__ import annotations` an annotation is a string nothing reads at import
    (on a function with no decorator): its callers only. Without the future import it is evaluated."""
    root, repo, base, _ = project
    head = _change(root, repo, "pkg/typed.py", "def typed(x: int) -> int:", "def typed(x: str) -> int:")
    assert _tests_for(monkeypatch, graph, root, base, head) == {"tests/test_typed.py::test_typed"}
    repo.git.reset("--hard", base)
    head = _change(root, repo, "pkg/typed.py", "from __future__ import annotations\n", "import os\n")
    # (the module's own import-time code changed too: every test running it)
    assert _tests_for(monkeypatch, graph, root, base, head) == {"tests/test_typed.py::test_typed",
                                                               "tests/test_typed.py::test_peer"}
    assert test_impact._python_definition_lines(TYPED.replace("from __future__ import annotations\n", "")) == {3}
    assert test_impact._python_definition_lines(TYPED) == set()


def test_a_header_edit_selects_the_same_once_the_graph_is_resynced(monkeypatch, graph, project):
    """The pull-request job ingests the change into the graph before asking (incremental): the same
    tests as from the base commit's graph."""
    root, repo, base, cache = project
    head = _change(root, repo, "pkg/lib.py", "def called(x, scale=2):", "def called(x, scale=1/0):")
    before = _tests_for(monkeypatch, graph, root, base, head)
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                             cache_root=cache)
    assert _tests_for(monkeypatch, graph, root, base, head) == before == LIB_TESTS
