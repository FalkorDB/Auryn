"""A memoized function runs once per process, under the first test to call it: its coverage names only
that test, and a change to it -- or to what only it calls -- used to select that test alone (marshmallow's
URL regex builder: 43 of 51 failing tests left out). Every test that can reach it runs: those running
its callers, those calling it, and with no caller known, the tests of its module's users. A real
pytest run, in one process."""

from __future__ import annotations

import json
import os

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

LIB = '''\
import functools
import functools as ft
from functools import cached_property
from functools import lru_cache as memo


class Memoizer:
    def __init__(self):
        self._memoized = {}

    def _build(self, key):
        return key * 2

    def __call__(self, key):
        if key not in self._memoized:
            self._memoized[key] = self._build(key)
        return self._memoized[key]


_regex = Memoizer()


def check(key):
    return _regex(key) > 0


@functools.lru_cache(maxsize=None)
def table():
    return _fill()


def _fill():
    return {"a": 1}


def lookup(k):
    return table()[k]


@memo
def aliased():
    return 3


def use_aliased():
    return aliased() + 1


def local_shadow():
    from math import sqrt as memo  # a local name: the module's `memo` is still lru_cache

    return memo(4)


@ft.cache
def through_module():
    return 5


def use_module():
    return through_module() - 1


def plain():
    return 7


class Config:
    @cached_property
    def level(self):
        return 2

    def name(self):
        return "c"


CONFIG = Config()


@functools.cache
def inner():
    return 9


class Settings:
    @cached_property
    def deep(self):
        return inner() + 1


SETTINGS = Settings()


@functools.cache
def outer():
    return helper()


def helper():
    return inner2() - 1


@functools.cache
def inner2():
    return 6


try:
    from functools import lru_cache as tried
except ImportError:  # pragma: no cover
    tried = None


@tried(maxsize=None)
def via_try():
    return 11


def shared_helper():
    return 4


@functools.cache
def wrapped():
    return shared_helper() * 2
'''
TESTS = "".join(
    f"def test_{n}():\n    from pkg.v import CONFIG, check, lookup, plain, use_aliased, use_module\n"
    "    assert check(1) and lookup('a') == 1 and use_aliased() == 4 and use_module() == 4\n"
    "    assert plain() == 7 and CONFIG.level == 2 and CONFIG.name() == 'c'\n"
    "    from pkg.v import via_try, wrapped\n\n    assert via_try() == 11 and wrapped() == 8\n\n\n"
    for n in ("a", "b", "c"))
V2_TESTS = "".join(
    f"def test_{n}():\n    from pkg.v import CONFIG, SETTINGS, outer\n\n"
    "    assert CONFIG.level == 2 and SETTINGS.deep == 10 and outer() == 5\n\n\n" for n in ("d", "e"))
H_TESTS = "from pkg.v import shared_helper\n\n\ndef test_helper_directly():\n    assert shared_helper() == 4\n"
W = ("import functools\n\nFACTOR = 2\n\n\n@functools.cache\ndef scaled():\n    return FACTOR * 3\n\n\n"
     "@functools.cache\ndef base():\n    return 2\n\n\n@functools.cache\ndef wrap():\n    return base() + 1\n")
W_TESTS = "".join(f"def test_{n}():\n    from pkg.w import scaled, wrap\n\n    assert scaled() == 6 and wrap() == 3\n\n\n"
                  for n in ("x", "y"))
ACTOR = git.Actor("T", "t@example.com")
ALL = {f"tests/test_v.py::test_{n}" for n in ("a", "b", "c")}


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


@pytest.fixture
def recorded(monkeypatch, graph, tmp_path):
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root), initial_branch="main")
    a = _commit(repo, root, {"pkg/__init__.py": "", "pkg/v.py": LIB, "tests/__init__.py": "", "tests/test_v.py": TESTS,
                             "pkg/w.py": W, "tests/test_w.py": W_TESTS, "tests/test_v2.py": V2_TESTS,
                             "tests/test_h.py": H_TESTS,
                             "pyproject.toml": "[tool.pytest.ini_options]\n",
                             ".gitignore": "__pycache__/\n.coverage*\n"}, "A")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=a, project_name="repo", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *x: (root, graph, None))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "1"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return root, repo, a


def _select(root, repo, base, old, new, path="pkg/v.py"):
    text = (root / path).read_text()
    assert text.count(old) == 1, old
    head = _commit(repo, root, {path: text.replace(old, new)}, "change")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout[res.stdout.index("{"):])


def test_the_python_ingestor_marks_memoized_functions(graph, recorded):
    rows = graph.ro_query("MATCH (n:Entity) WHERE n.memoized = true RETURN n.name").result_set
    assert {r[0] for r in rows} == {"_build", "table", "aliased", "through_module", "level", "scaled",
                                    "inner", "deep", "outer", "inner2", "via_try", "wrapped",
                                    "base", "wrap"}


def test_coverage_credits_a_memoized_function_to_the_first_test_only(graph, recorded):
    """What made the miss: the first test alone covers it (a real pytest run, one process)."""
    rows = graph.ro_query("MATCH (t)-[:COVERS]->(f:Entity {name: 'table'}) RETURN t.name").result_set
    assert {r[0] for r in rows} == {"test_a"}


@pytest.mark.parametrize("old, new", [
    ("return key * 2", "return key * -2"),  # a memo dict's builder (marshmallow's RegexMemoizer)
    ('return {"a": 1}', 'return {"a": 2}'),  # what only an lru_cache function calls
    ("    return 3\n", "    return 4\n"),  # `from functools import lru_cache as memo`
    ("    return 5\n", "    return 6\n"),  # `import functools as ft` + `@ft.cache`
    ("        return 2\n", "        return 3\n"),  # a cached_property: no caller known
    ("    return 11\n", "    return 12\n"),  # an aliased lru_cache imported in a `try:`
    ("    return 4\n", "    return 5\n"),  # a helper a test calls too, and a cached function
])
def test_a_change_to_memoized_code_selects_every_test_that_reaches_it(recorded, old, new):
    root, repo, base = recorded
    sel = _select(root, repo, base, old, new)
    assert ALL <= set(sel["tests"]), sel


def test_a_change_to_plain_code_still_selects_its_covering_tests_only(graph, recorded):
    """Nothing else widens: a function no cache sits on is selected by its coverage."""
    root, repo, base = recorded
    sel = _select(root, repo, base, "return 7", "return 8")
    assert set(sel["tests"]) == ALL and not sel["run_all"], sel
    reasons = json.dumps(sel)
    assert "caches" not in reasons, sel


def test_a_change_outside_any_function_selects_every_test_reaching_a_memoized_function_of_its_file(recorded):
    """A constant a cached function reads: the tests running the file's functions are only the
    first to call it."""
    root, repo, base = recorded
    sel = _select(root, repo, base, "FACTOR = 2", "FACTOR = 3", "pkg/w.py")
    assert {"tests/test_w.py::test_x", "tests/test_w.py::test_y"} <= set(sel["tests"]), sel


V2 = {"tests/test_v2.py::test_d", "tests/test_v2.py::test_e"}


@pytest.mark.parametrize("old, new", [
    ("        return 2\n", "        return 3\n"),  # a shared instance's cached_property, read in two test files
    ("    return 9\n", "    return 8\n"),  # a cached function only a cached_property calls
    ("    return 6\n", "    return 7\n"),  # cached outer -> plain helper -> cached inner2
])
def test_a_change_under_caches_selects_the_readers_in_every_test_file(recorded, old, new):
    root, repo, base = recorded
    sel = _select(root, repo, base, old, new)
    assert V2 <= set(sel["tests"]), sel


@pytest.mark.parametrize("old, new", [
    ("@functools.cache\ndef scaled():\n    return FACTOR * 3\n", "def other():\n    return 1\n"),
    # behind a cached caller, whose coverage too names only the first test
    ("@functools.cache\ndef base():\n    return 2\n\n\n@functools.cache\ndef wrap():\n    return base() + 1\n",
     "@functools.cache\ndef wrap():\n    return 3\n"),
])
def test_a_removed_memoized_function_selects_every_test_that_ran_it_with_the_graph_synced(graph, recorded, old, new):
    """The resync drops its node: the tests that ran it are kept as `_gone_ran` -- each test that
    called it, not only the first, whose coverage alone names it."""
    root, repo, base = recorded
    text = (root / "pkg/w.py").read_text()
    assert text.count(old) == 1
    head = _commit(repo, root, {"pkg/w.py": text.replace(old, new)}, "drop it")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout[res.stdout.index("{"):])
    assert {"tests/test_w.py::test_x", "tests/test_w.py::test_y"} <= set(sel["tests"]), sel
