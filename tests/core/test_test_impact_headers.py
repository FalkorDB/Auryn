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


def called(x, scale=abs(2)):
    x += 0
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
    ("def called(x, scale=abs(2)):", "def called(x, scale=1/0):"),   # a default no test reads
    ("@register\ndef decorated(", "@functools.lru_cache(maxsize=1)\ndef decorated("),  # a decorator
    ("    flag=True,\n", "    flag=False,\n"),                         # a signature over several lines
    ("def other(x: int):", "def other(x: float):"),                    # an annotation Python evaluates
    ("@register\n", ""),                                               # a decorator removed
    ("def called(x, scale=abs(2)):", "def called(x, scale):"),         # a default removed
], ids=["default", "decorator", "multi-line-signature", "annotation", "decorator-removed", "default-removed"])
def test_a_header_edit_selects_every_test_running_the_modules_code(monkeypatch, graph, project, old, new):
    """(A decorator is above the `def` line a function's span starts on: outside any function
    already, so selected this way before #1225 too.)"""
    root, repo, base, _ = project
    head = _change(root, repo, "pkg/lib.py", old, new)
    # the tests that never call the edited function too (test_other, test_body) -- not those of
    # modules that don't import it
    assert _tests_for(monkeypatch, graph, root, base, head) == LIB_TESTS


@pytest.mark.parametrize("old, new, test", [
    ("    return x * scale\n", "    return x * scale + 0\n", "called"),  # the body
    ("    x += 0\n", "", "called"),                    # a body line deleted (its range: the line before)
    ("def body(x):", "def body(x=1):", "body"),        # a literal default: nothing to run at import
    ("def body(x):", "def body(y):", "body"),          # a renamed parameter
], ids=["body", "body-line-deleted", "literal-default", "renamed-parameter"])
def test_a_change_the_header_does_not_evaluate_selects_the_callers(monkeypatch, graph, project, old, new, test):
    root, repo, base, _ = project
    head = _change(root, repo, "pkg/lib.py", old, new)
    want = {f"tests/test_{test}.py::test_{test}"}
    if new == "def body(y):":
        repo.git.reset("--hard", base)
        head = _change(root, repo, "pkg/lib.py", "def body(x):\n    \"\"\"Doc.\"\"\"\n    return x",
                       "def body(y):\n    \"\"\"Doc.\"\"\"\n    return y")
    assert _tests_for(monkeypatch, graph, root, base, head) == want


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
    assert test_impact._python_definitions(TYPED)["typed"] == [((), [4, 5])]  # strings nothing reads
    assert test_impact._python_definitions(TYPED.replace("from __future__ import annotations\n", ""))["typed"] == [
        ((("annotation", "int"), ("returns", "int")), [3, 4])]


@pytest.mark.parametrize("old, new, changed", [
    # a deferred annotation made a default: evaluated now (the change is on the line above the expression)
    ("from __future__ import annotations\n\n\ndef f(\n    x: (\n        1 / 0\n    ),\n):\n    return x\n",
     "from __future__ import annotations\n\n\ndef f(\n    x=(\n        1 / 0\n    ),\n):\n    return x\n", 4),
    # a comment inside a default: the same code
    ("def f(\n    x=(\n        # a\n        len,\n    ),\n):\n    return x\n",
     "def f(\n    x=(\n        # b\n        len,\n    ),\n):\n    return x\n", None),
    # a decorated function: a decorator may read the signature, so a literal default counts
    ("@d\ndef f(x=1):\n    return x\n", "@d\ndef f(x=2):\n    return x\n", 1),
    # a new function's decorator or evaluated default counts; a bare `def` doesn't
    ("X = 1\n", "X = 1\n\n\ndef g(x=print()):\n    return x\n", 4),
    ("X = 1\n", "X = 1\n\n\ndef g(x=None):\n    return x\n", None),
    # a method, by its qualified name; a one-line function's body edit isn't its header's
    ("class C:\n    def m(self, x=len):\n        return x\n", "class C:\n    def m(self, x=abs):\n        return x\n", 2),
    ("def f(x=len): return 1\n", "def f(x=len): return 2\n", None),
    # `set()` is a call (literal_eval takes it unresolved); a decorator may read which parameter an
    # annotation is on; two definitions of one name are matched in order
    ("def f(x=None):\n    return x\n", "def f(x=set()):\n    return x\n", 1),
    ("@d\ndef f(x: int, y):\n    return x\n", "@d\ndef f(x, y: int):\n    return x\n", 1),
    ("if C:\n    def f(x=1 / 0):\n        return x\nelse:\n    def f(y=abs(2)):\n        return y\n",
     "if C:\n    def f(x=1 / 0):\n        return x\nelse:\n    def f(y=1 / 0):\n        return y\n", 5),
    # a signature ending on its body's line; a definition added beside one that lost its evaluated default
    ("def f(\n    x): return x\n", "def f(\n    x=1 / 0): return x\n", 1),
    ("def f(x=abs):\n    return x\n", "def f(x=None):\n    return x\n\n\ndef f(x=None):\n    return x\n", 1),
    # a decorated function deleted (its registration gone); a bare one deleted is its callers' business
    ("def a():\n    return 1\n\n\n@d\ndef f():\n    return 2\n", "def a():\n    return 1\n", 2),
    ("def a():\n    return 1\n\n\ndef f():\n    return 2\n", "def a():\n    return 1\n", None),
], ids=["annotation-made-default", "comment-in-default", "decorated-literal", "new-function-evaluating",
        "new-function-literal", "method", "one-line-body", "set-call", "decorated-annotation-moved",
        "same-name-in-order", "inline-body-signature", "definition-added",
        "decorated-deleted", "bare-deleted"])
def test_what_counts_as_a_change_to_a_header_evaluated_at_import(tmp_path, old, new, changed):
    for side, text in (("old", old), ("new", new)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "m.py").write_text(text)
    # (a deletion's range is the line before it: `return 1`, for the deleted functions)
    ranges = [(2, len(new.split("\n")))] if new.startswith("def a") else [(1, len(new.split("\n")))]  # every line: the code tells what changed, not the diff (the first header line)
    assert test_impact._definition_change("m.py", ranges, str(tmp_path / "new"), str(tmp_path / "old")) == changed


HINTS = """import ast
import collections.abc
import functools
from collections.abc import Hashable, Iterator
from contextlib import contextmanager
from registry import register
from typing import Callable, Optional
from other import WriteBack


FLAGS = 1


class Line:
    pass


class Twice:
    pass


Twice = 1


def used(node: ast.AST, back=WriteBack.NO, after: Callable[[int], str] = None) -> "Line | None":
    return node


def joined(line: Line | None, later=lambda: ast.ATS, flags=FLAGS | 2, text=f"{FLAGS}"):
    match line:
        case frozenset:
            return line


class Repo:
    def set(self):
        return 1


"""


@pytest.mark.parametrize("header, counts", [
    ("line: Line", False),                                    # names bound above
    ("x: dict[str, tuple[Line, int]], y: list = ()", False),  # built-in generics of those
    ("x: int | None, y: int | str", False),
    ("i: collections.abc.Iterator[int]", False),
    ("x: Line, n=-1, d={}, s={1, 2}", False),
    ("x: Line, d={[]: 1}", True),
    ("x: Line, n=set()", True),
    ("n: ast.AST", True),                                     # an attribute: it may not be there, or run code
    ("w=WriteBack.NO", True),
    ("c: Callable[[int], str] = None", True),
    ("x: Lien", True),                                        # nothing binds it: the import fails
    ("x: Later", True),                                       # bound below
    ("n: ast.ATS", True),                                     # never evaluated here
    ("x: Optional[int, str]", True),
    ("x: WriteBack | None", True),                            # `|` may be refused
    ('x: "Line" | None', True),
    ("x=print()", True),
    ("x: list[make()]", True),
    ("x: Line | int", True),                                  # its metaclass may say how
    ("x: FLAGS | None", True),
    ("x: Twice", True),                                       # bound twice
    ("x: set[int]", True),                                    # a method's name, in its class
    ("w: WriteBack[int]", True),
    ("x: Iterator[Line], y: int | str | None", False),
    ("x: Hashable[int]", True),                               # takes no parameters
    ("x: list[Line] | None", True),
    ("x: frozenset[int]", True),                              # a `case` binds the name
    ('x=f"{FLAGS}"', True),                                   # formatting runs its class's code
    ("x=used", False),
])
def test_a_new_functions_hints_count_unless_they_can_do_nothing(tmp_path, header, counts):
    after = "class Later:\n    pass\n"
    text = f"{HINTS}def new({header}):\n    return 1\n\n\n{after}"
    for side, content in (("without", HINTS + after), ("with", text)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "m.py").write_text(content)
    at = HINTS.count("\n") + 1
    got = test_impact._definition_change("m.py", [(at, at + 3)], str(tmp_path / "with"), str(tmp_path / "without"))
    assert got == (at if counts else None)


@pytest.mark.parametrize("decorator, header, counts", [
    ("contextmanager", "line: Line, n: list[Line]", False),       # the standard library's, wrapping it only
    ("functools.lru_cache(maxsize=8)", "x=None", False),
    ("staticmethod", "", False),
    ("contextmanager", "x: Lien", True),
    ("functools.lru_cache(maxsize=size())", "x", True),
    ("functools.singledispatch", "x", True),
    ("register", "x", True),
    ("functools.lru_cache(maxsize='8')", "x", True),
    ("functools.lru_cache(9223372036854775808)", "x", True),
    ("contextmanager()", "x", True),
    ("functools.lru_cache\n@property", "self", True),          # one that takes no property
    ("cache", "x", True),                                      # not the one of functools: nothing binds it
])
def test_so_do_those_of_one_a_plain_decorator_wraps(tmp_path, decorator, header, counts):
    for side, content in (("without", HINTS), ("with", f"{HINTS}@{decorator}\ndef f({header}):\n    return 1\n")):
        (tmp_path / side).mkdir()
        (tmp_path / side / "m.py").write_text(content)
    at = HINTS.count("\n") + 1
    new = test_impact._definition_change("m.py", [(at, at + 3)], str(tmp_path / "with"), str(tmp_path / "without"))
    deleted = test_impact._definition_change("m.py", [(at - 1, at - 1)], str(tmp_path / "without"), str(tmp_path / "with"))
    assert (new, deleted) == ((at, at - 1) if counts else (None, None))


@pytest.mark.parametrize("header, counts", [("line: Line, n: list[Line]", False), ("x=print()", True)])
def test_so_do_a_deleted_functions(tmp_path, header, counts):
    for side, content in (("old", f"{HINTS}def gone({header}):\n    return 1\n"), ("new", HINTS)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "m.py").write_text(content)
    got = test_impact._definition_change("m.py", [(19, 19)], str(tmp_path / "new"), str(tmp_path / "old"))
    assert got == (19 if counts else None)


def test_a_header_edit_selects_the_same_once_the_graph_is_resynced(monkeypatch, graph, project):
    """The pull-request job ingests the change into the graph before asking (incremental): the same
    tests as from the base commit's graph."""
    root, repo, base, cache = project
    head = _change(root, repo, "pkg/lib.py", "def called(x, scale=abs(2)):", "def called(x, scale=1/0):")
    before = _tests_for(monkeypatch, graph, root, base, head)
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                             cache_root=cache)
    assert _tests_for(monkeypatch, graph, root, base, head) == before == LIB_TESTS
