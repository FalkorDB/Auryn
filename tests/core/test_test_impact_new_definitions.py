"""A function new in a test module -- a new test, or a plain helper no existing test names --
is not a change to the module's import-time code for the module's other tests (issue #1239): its
decorators and defaults run at import, but they belong to it. The new test is selected (unknown
code is), and a decorator that breaks the module's import fails it. A changed decorator on an
existing test, a module-level statement, a new fixture, a new method of an existing class, a hook, or a
header that changes the module's own state keep selecting the module's tests. Real pytest runs in a
temp project."""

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

MODELS = """\
import pytest

from pkg import lib

NAMES = ["a", "b"]


def _check(value):
    return value


@pytest.mark.base
@pytest.mark.parametrize("name", NAMES)
def test_forward(name):
    assert _check(lib.forward(name)) == name


def test_other(scale):
    assert _check(lib.other()) * scale == 2


def test_never():  # deselected (pytest.ini): no recording lists it
    assert True


class TestGroup:
    def test_method(self):
        assert _check(lib.other()) == 1
"""

FILES = {
    "pytest.ini": "[pytest]\nmarkers =\n    base: base\naddopts = --deselect tests/test_models.py::test_never\n",
    "pkg/__init__.py": "",
    "pkg/lib.py": "def forward(name):\n    return name\n\n\ndef other():\n    return 1\n\n\ndef unused():\n    return 3\n",
    "tests/__init__.py": "",
    "tests/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef scale():\n    return 2\n",
    "tests/test_models.py": MODELS,
    "tests/test_lib.py": "from pkg import lib\n\n\ndef test_lib():\n    assert lib.other() == 1\n",
}

MODULE_TESTS = {"tests/test_models.py::test_forward", "tests/test_models.py::test_other",
                "tests/test_models.py::TestGroup::test_method"}
NEW = "tests/test_models.py::test_new"


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


@pytest.fixture
def project(graph, tmp_path):
    """The project at its base commit, ingested with the whole suite's coverage."""
    return _project(graph, tmp_path, FILES)


def _project(graph, tmp_path, files):
    pytest.importorskip("pytest_cov")
    root = tmp_path / "proj"
    for rel, text in files.items():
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
    assert not sel["run_all"], json.dumps(sel)
    return {t.split("[", 1)[0] for t in sel["tests"]}


def _change(root, repo, old, new, rel="tests/test_models.py"):
    path = root / rel
    text = path.read_text()
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new))
    return _commit(repo, f"{old} -> {new}")


def _both(monkeypatch, graph, project, head):
    """The selection from the base commit's graph, and once the change is ingested (the pull-request
    job resyncs before asking): the same."""
    root, _repo, base, cache = project
    before = _tests_for(monkeypatch, graph, root, base, head)
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                             cache_root=cache)
    after = _tests_for(monkeypatch, graph, root, base, head)
    assert before == after, (before, after)
    return before


APPEND = "        assert _check(lib.other()) == 1\n"


@pytest.mark.parametrize("new", [
    '\n\n@pytest.mark.base\n@pytest.mark.parametrize("n", [1, 2, 3])\ndef test_new(n):\n    assert n\n',
    # a parametrization computed by a call: code the new test runs, as its body is
    '\n\n@pytest.mark.parametrize("n", sorted(lib.forward(x) for x in "ab"))\ndef test_new(n):\n    assert n\n',
    "\n\ndef test_new():\n    assert lib.other() == 1\n",
], ids=["marked-literal", "parametrized-by-call", "bare"])
def test_a_new_test_selects_itself_alone(monkeypatch, graph, project, new):
    root, repo, _, _ = project
    head = _change(root, repo, APPEND, APPEND + new)
    assert _both(monkeypatch, graph, project, head) == {NEW}


def test_a_new_test_and_a_helper_only_it_uses(monkeypatch, graph, project):
    root, repo, _, _ = project
    new = ('\n\ndef _helper(x, factor=len("ab")):\n    return x * factor\n\n\n'
           '@pytest.mark.parametrize("n", [1])\ndef test_new(n):\n    assert _helper(n) == 2\n')
    head = _change(root, repo, APPEND, APPEND + new)
    assert _both(monkeypatch, graph, project, head) == {NEW}


def test_a_new_test_above_an_existing_one_selects_itself_alone(monkeypatch, graph, project):
    """(In the base commit's graph the lines it now holds are the next function's.)"""
    root, repo, _, _ = project
    head = _change(root, repo, "def test_other(scale):\n",
                   '@pytest.mark.parametrize("n", [1, 2])\ndef test_new(n):\n    assert n\n\n\ndef test_other(scale):\n')
    assert _both(monkeypatch, graph, project, head) == {NEW}


def test_a_new_method_of_an_existing_test_class(monkeypatch, graph, project):
    root, repo, _, _ = project
    head = _change(root, repo, APPEND, APPEND + "\n    @pytest.mark.base\n    def test_extra(self):\n        assert True\n")
    assert _both(monkeypatch, graph, project, head) == {"tests/test_models.py::TestGroup::test_extra"}


def test_a_new_test_whose_decorator_breaks_the_import_is_selected(monkeypatch, graph, project):
    """It fails when it runs: the module no longer imports -- the break is caught."""
    root, repo, _, _ = project
    head = _change(root, repo, APPEND, APPEND + '\n\n@pytest.mark.parametrize("n", 1 / 0)\ndef test_new(n):\n    pass\n')
    assert NEW in _both(monkeypatch, graph, project, head)


@pytest.mark.parametrize("new", [
    # a fixture existing tests already name (overriding one from elsewhere)
    "\n\n@pytest.fixture\ndef scale():\n    return 1\n",
    # an autouse fixture: every test of the module runs it
    "\n\n@pytest.fixture(autouse=True)\ndef _setup():\n    yield\n",
    # a new fixture: it may stand in for one an existing test reaches through other fixtures
    "\n\n@pytest.fixture\ndef doubled():\n    return 4\n\n\ndef test_new(doubled):\n    assert doubled\n",
    # a hook pytest calls for every test of the module
    "\n\ndef pytest_generate_tests(metafunc):\n    pass\n",
    "\n\ndef setup_function(function):\n    pass\n",
    # a decorator not pytest's: it gets the function, and may hand it to what the other tests read
    "\n\n@lib.forward\ndef test_new():\n    pass\n",
    # a name the module already uses: shadows what the other tests call
    "\n\ndef NAMES():\n    return []\n",
    # a parametrization that changes the module's own state, which its other tests read
    '\n\n@pytest.mark.parametrize("n", [NAMES.append("c")])\ndef test_new(n):\n    pass\n',
    '\n\n@pytest.mark.parametrize("n", [_check(NAMES)])\ndef test_new(n):\n    pass\n',
    # a builtin handed the module's state (consuming an iterator)
    '\n\n@pytest.mark.parametrize("n", list(NAMES))\ndef test_new(n):\n    pass\n',
    # a new method of an existing class: may override what its tests run (unittest's async setup too)
    "\n    def helper(self):\n        return 1\n",
    "\n    async def asyncSetUp(self):\n        pass\n",
], ids=["fixture-used", "new-fixture", "autouse", "generate-tests", "xunit-setup", "foreign-decorator", "shadowing",
        "mutates-module-state", "calls-module-helper", "builtin-on-module-state", "new-method", "async-setup"])
def test_a_new_definition_existing_tests_may_see_selects_them(monkeypatch, graph, project, new):
    root, repo, _, _ = project
    head = _change(root, repo, APPEND, APPEND + new)
    assert MODULE_TESTS <= _both(monkeypatch, graph, project, head)


def test_a_changed_decorator_on_an_existing_test_selects_as_before(monkeypatch, graph, project):
    root, repo, _, _ = project
    head = _change(root, repo, '@pytest.mark.parametrize("name", NAMES)', '@pytest.mark.parametrize("name", list(NAMES))')
    assert MODULE_TESTS <= _both(monkeypatch, graph, project, head)


def test_a_module_level_statement_beside_a_new_test_selects_the_module(monkeypatch, graph, project):
    root, repo, _, _ = project
    head = _change(root, repo, APPEND, APPEND + "\n\nLIMIT = len(NAMES)\n\n\ndef test_new():\n    assert LIMIT\n")
    assert MODULE_TESTS | {NEW} <= _both(monkeypatch, graph, project, head)


def test_a_new_function_in_a_conftest_keeps_selecting(monkeypatch, graph, project):
    """A conftest holds no tests: its new fixture is a change to the code it runs as it loads, as a
    new constant there is (what that selects is the conftest rules', unchanged)."""
    root, repo, base, _ = project
    head = _change(root, repo, "import pytest\n", "import pytest\n\n\n@pytest.fixture\ndef extra():\n    return 1\n",
                   rel="tests/conftest.py")
    fixture = _tests_for(monkeypatch, graph, root, base, head)
    repo.git.reset("--hard", base)
    head = _change(root, repo, "import pytest\n", "import pytest\n\nEXTRA = 1\n", rel="tests/conftest.py")
    assert fixture == _tests_for(monkeypatch, graph, root, base, head)
    assert "tests/test_models.py::test_other" in fixture


def test_with_the_runners_list_a_new_test_selects_its_cases_alone(monkeypatch, graph, project, tmp_path):
    """The runner's list names the new test's cases: they are selected, and nothing else."""
    import subprocess

    root, repo, base, cache = project
    head = _change(root, repo, APPEND, APPEND + '\n\n@pytest.mark.parametrize("n", [1, 2])\ndef test_new(n):\n    assert n\n')
    listing = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
                             cwd=root, capture_output=True, text=True, check=True).stdout
    (tmp_path / "list.txt").write_text(listing)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    for _ in range(2):  # from the base commit's graph, then once the change is ingested
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head,
                                           "--json", "--test-list", str(tmp_path / "list.txt")])
        assert res.exit_code == 0, res.output
        sel = json.loads(res.stdout[res.stdout.index("{"):])  # (after a note on the list's new tests)
        assert not sel["run_all"] and set(sel["tests"]) in ({NEW}, {NEW + "[1]", NEW + "[2]"}), sel
        ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                                 cache_root=cache)


@pytest.mark.parametrize("old, new, tests, own, implicit", [
    # pytest by another name; a fixture's `name=` the old side uses; one it doesn't
    ("from pytest import mark as m\n", "from pytest import mark as m\n\n\n@m.slow\ndef test_a():\n    pass\n",
     ["test_a"], True, []),
    # a fixture, however named
    ("import pytest\n", "import pytest\n\n\n@pytest.fixture(name='fresh', scope='module')\ndef f():\n    pass\n",
     [], False, ["f"]),
    # a helper alone whose header can fail: nothing selected would show it; with a new test it would
    ("X = 1\n", "X = 1\n\n\ndef helper(x: int, y=len('a')):\n    return x\n", [], False, [""]),
    ("from __future__ import annotations\n", "from __future__ import annotations\n\n\ndef helper(x: Undefined):\n    pass\n",
     [], True, []),
    ("X = 1\n", "X = 1\n\n\ndef helper(x: int):\n    return x\n\n\ndef test_b():\n    pass\n", ["test_b"], True, []),
    # a test-named method of a class pytest doesn't collect is a helper; a new class is the module's
    ("class Helper:\n    X = 1\n", "class Helper:\n    X = 1\n\n    def test_c(self):\n        pass\n", ["Helper.test_c"], True, []),
    # what replaces old lines (`pass`) is a change to them
    ("class Helper:\n    pass\n", "class Helper:\n    def test_c(self):\n        pass\n", ["Helper.test_c"], False, ["test_c"]),
    ("X = 1\n", "X = 1\n\n\nclass TestNew:\n    def test_d(self):\n        pass\n", [], False, []),
    # a walrus rebinds a module name; a call into imported code is the test's own
    ("import pytest\n", "import pytest\n\n\n@pytest.mark.parametrize('n', [(K := 1)])\ndef test_e(n):\n    pass\n",
     ["test_e"], False, ["test_e"]),
    ("import pytest\nfrom pkg import cases\n",
     "import pytest\nfrom pkg import cases\n\n\n@pytest.mark.parametrize('n', cases.make())\ndef test_f(n):\n    pass\n",
     ["test_f"], True, []),
], ids=["mark-alias", "fixture", "helper-may-fail", "helper-lazy-annotation", "helper-with-test",
        "method-of-non-test-class", "replaces-old-lines", "new-class", "walrus", "imported-call"])
def test_which_new_definitions_are_their_own(tmp_path, old, new, tests, own, implicit):
    for side, text in (("old", old), ("new", new)):
        (tmp_path / side / "tests").mkdir(parents=True)
        (tmp_path / side / "tests" / "test_m.py").write_text(text)
    found = test_impact._new_test_definitions("tests/test_m.py", str(tmp_path / "new"), str(tmp_path / "old"))
    assert found.tests == tests
    assert bool(found.own) == own
    assert [n for n, _ in found.implicit] == implicit


def test_no_new_definitions_without_both_sides_or_in_a_conftest(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_m.py").write_text("def test_a():\n    pass\n")
    (tmp_path / "tests" / "conftest.py").write_text("def f():\n    pass\n")
    assert test_impact._new_test_definitions("tests/test_m.py", str(tmp_path), None) is None
    assert test_impact._new_test_definitions("tests/conftest.py", str(tmp_path), str(tmp_path)) is None
    assert test_impact._new_test_definitions("tests/missing.py", str(tmp_path), str(tmp_path)) is None
    (tmp_path / "tests" / "test_bad.py").write_text("def (\n")
    assert test_impact._new_test_definitions("tests/test_bad.py", str(tmp_path), str(tmp_path)) is None


def test_a_module_level_change_counts_a_never_recorded_test_once(monkeypatch, graph, project):
    """The module rule selects every test function the module defines, one no recording listed too
    (conservative); `selected_tests` counts that bare id as one test, and `known_tests` counts it as
    one more of the suite's."""
    root, repo, base, _ = project
    head = _change(root, repo, 'NAMES = ["a", "b"]\n', 'NAMES = ["a", "b"]\nLIMIT = 3\n')
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout)
    never = "tests/test_models.py::test_never"
    assert set(sel["tests"]) == MODULE_TESTS | {never}, sel
    assert sel["selected_tests"] == len(MODULE_TESTS) + 1 and sel["known_tests"] == 5, sel


@pytest.mark.parametrize("old, new", [
    ("def _check(value):\n    return value\n", "def _checked(value):\n    return value\n"),  # a helper renamed
    ('NAMES = ["a", "b"]\n', 'def test_new():\n    pass\n'),  # a statement made a test
], ids=["renamed-helper", "statement-replaced"])
def test_a_new_definition_that_replaces_old_code_selects_the_module(monkeypatch, graph, project, old, new):
    root, repo, base, _ = project
    head = _change(root, repo, old, new)
    assert MODULE_TESTS <= _tests_for(monkeypatch, graph, root, base, head)


def test_what_the_header_may_change_of_the_modules_state(tmp_path):
    """A name a test's body binds is no module state; one the module imports and then assigns is."""
    old = "import pytest\nfrom collections import deque as Q\nQ = [1]\n\n\ndef test_a():\n    len = 3\n    assert len\n"
    cases = {
        "@pytest.mark.parametrize('n', [len('ab')])\ndef test_b(n):\n    pass\n": True,  # the builtin
        "@pytest.mark.parametrize('n', [Q.pop()])\ndef test_b(n):\n    pass\n": False,
        "@pytest.mark.parametrize('n', [next(iter(Q))])\ndef test_b(n):\n    pass\n": False,
        "@pytest.mark.parametrize('n', [x for x in Q])\ndef test_b(n):\n    pass\n": False,
        "@pytest.mark.parametrize('n', Q + [2])\ndef test_b(n):\n    pass\n": True,
        "@pytest.mark.parametrize('n', [x for x in Q[0]])\ndef test_b(n):\n    pass\n": False,
    }
    for k, (added, own) in enumerate(cases.items()):
        for side, text in (("old", old), ("new", old + "\n\n" + added)):
            (tmp_path / str(k) / side / "tests").mkdir(parents=True)
            (tmp_path / str(k) / side / "tests" / "test_m.py").write_text(text)
        found = test_impact._new_test_definitions("tests/test_m.py", str(tmp_path / str(k) / "new"),
                                                  str(tmp_path / str(k) / "old"))
        assert bool(found.own) == own, added


def test_a_new_method_reads_its_class_state_and_is_its_subclasses_too(tmp_path):
    old = ("import pytest\n\n\nclass TestBase:\n    CASES = [1, 2]\n\n    def test_a(self):\n        pass\n\n\n"
           "class TestChild(TestBase):\n    pass\n\n\nclass TestGrandChild(TestChild):\n    X = 1\n")
    for added, own in (("    @pytest.mark.parametrize('n', [CASES.pop()])\n    def test_new(self, n):\n        pass\n", False),
                       ("    @pytest.mark.parametrize('n', [1])\n    def test_new(self, n):\n        pass\n", True)):
        new = old.replace("    def test_a(self):\n        pass\n", "    def test_a(self):\n        pass\n\n" + added, 1)
        d = tmp_path / str(own)
        for side, text in (("old", old), ("new", new)):
            (d / side / "tests").mkdir(parents=True)
            (d / side / "tests" / "test_m.py").write_text(text)
        found = test_impact._new_test_definitions("tests/test_m.py", str(d / "new"), str(d / "old"))
        assert bool(found.own) == own
        assert sorted(found.tests) == ["TestBase.test_new", "TestChild.test_new", "TestGrandChild.test_new"]


@pytest.mark.parametrize("old, added", [
    ("match [1, 2]:\n    case [*STATE]:\n        pass\n", "@pytest.mark.parametrize('n', [STATE.pop()])\ndef test_b(n):\n    pass\n"),
    ("match {'k': 1}:\n    case {**STATE}:\n        pass\n", "@pytest.mark.parametrize('n', [STATE.pop('k')])\ndef test_b(n):\n    pass\n"),
    ("class TestK:\n    match [1]:\n        case STATE:\n            pass\n\n    def test_a(self):\n        pass\n",
     "    def test_b(self, n=STATE.pop()):\n        pass\n"),
], ids=["module-star", "module-mapping-rest", "class-capture"])
def test_a_name_a_match_pattern_binds_is_the_modules_state(tmp_path, old, added):
    """`case [*STATE]` binds STATE as an assignment does: a new test's header changing it is no longer its own."""
    old = "import pytest\n\n\n" + old
    new = old + "\n" + added if added.startswith("    ") else old + "\n\n" + added
    for side, text in (("old", old), ("new", new)):
        (tmp_path / side / "tests").mkdir(parents=True)
        (tmp_path / side / "tests" / "test_m.py").write_text(text)
    found = test_impact._new_test_definitions("tests/test_m.py", str(tmp_path / "new"), str(tmp_path / "old"))
    assert found.tests and not found.own, found


# tests with the same decorator, whose bodies match too: a diff may align a new test's decorator (or
# body) with a neighbour's, so the lines it reports inserted are not the new test's (#1239)
MARKED = """\
import pytest

from pkg import lib


@pytest.mark.base
def test_one():
    assert lib.other() == 1


@pytest.mark.base
def test_two():
    assert lib.other() == 1


@pytest.mark.base
def test_three():
    assert lib.other() == 1


@pytest.mark.base
def test_four():
    assert lib.other() == 1
"""
MARKED_TESTS = {f"tests/test_marked.py::test_{n}" for n in ("one", "two", "three", "four")}
NEW_MARKED = "tests/test_marked.py::test_new"
SAME = "@pytest.mark.base\ndef test_new():\n    assert lib.other() == 1\n\n\n"


@pytest.fixture
def marked(graph, tmp_path):
    return _project(graph, tmp_path, {**FILES, "tests/test_marked.py": MARKED})


@pytest.mark.parametrize("before, new", [
    ("test_four", SAME),  # directly above an existing test
    ("test_two", SAME),  # directly below one
    ("test_three", SAME),  # between two
    ("test_two", '@pytest.mark.base\n@pytest.mark.parametrize(\n    "n",\n    [1, 2],\n)\n'
                 'def test_new(n):\n    assert lib.other() == 1\n\n\n'),  # multi-line decorators
], ids=["above", "below", "between", "parametrized-multiline"])
def test_a_new_test_beside_one_with_the_same_decorator_selects_itself_alone(monkeypatch, graph, marked, before, new):
    root, repo, _, _ = marked
    at = f"@pytest.mark.base\ndef {before}():\n"
    head = _change(root, repo, at, new + at, rel="tests/test_marked.py")
    assert _both(monkeypatch, graph, marked, head) == {NEW_MARKED}


def test_a_changed_decorator_beside_a_new_test_selects_the_module(monkeypatch, graph, marked):
    root, repo, _, _ = marked
    at = "@pytest.mark.base\ndef test_three():\n"
    head = _change(root, repo, at, SAME + '@pytest.mark.skipif(len("a") > 1, reason="no")\ndef test_three():\n',
                   rel="tests/test_marked.py")
    assert MARKED_TESTS | {NEW_MARKED} <= _both(monkeypatch, graph, marked, head)


@pytest.mark.parametrize("old, new, own", [
    # a new test above one with the same decorator and body: a diff aligns its lines with the old one's
    ("import pytest\n\n\n@pytest.mark.a\ndef test_x():\n    pass\n",
     "import pytest\n\n\n@pytest.mark.a\ndef test_y():\n    pass\n\n\n@pytest.mark.a\ndef test_x():\n    pass\n", True),
    # old lines edited beside it: which of them it replaces, no line count tells (a renamed helper
    # beside a test whose last line grew by as many lines)
    ("import pytest\n\nX = 1\n", "import pytest\n\nX = 2\n\n\ndef test_y():\n    pass\n", False),
    ("import pytest\n\n\ndef test_a():\n    assert 1\n\n\ndef _old(x):\n    return x\n",
     "import pytest\n\n\ndef test_a():\n    assert 1\n    assert 2\n    assert 3\n\n\ndef test_y():\n    pass\n", False),
    # old lines deleted beside it: replaced by it
    ("import pytest\n\nX = 1\nY = 2\n", "import pytest\n\n\ndef test_y():\n    pass\n", False),
    ("import pytest\n\nX = 1\nY = 2\n", "import pytest\n\nZ = 3\n\n\ndef test_y():\n    pass\n", False),
    # a deleted line the lines after it repeat: the diff may place the deletion after them
    ("X = []\nX.append(1)\nX.append(1)\n", "X = []\n\n\ndef test_y():\n    pass\n\n\nX.append(1)\n", False),
    ("X = []\nX.append(1)\nX.append(1)\n", "X = []\nX.append(1)\n\n\ndef test_y():\n    pass\n", False),
    # a helper removed, its body moved into the test above: wherever the diff puts its lines
    ("def test_a():\n    x = 1\n\n\ndef _old():\n    return 2\n",
     "def test_a():\n    x = 1\n    return 2\n\n\ndef test_y():\n    pass\n", False),
    # a test removed elsewhere: no other test uses it
    ("def test_b():\n    pass\n\n\ndef test_a():\n    pass\n",
     "def test_a():\n    pass\n\n\ndef test_y():\n    pass\n", True),
    # ...unless another test calls it
    ("def test_b():\n    pass\n\n\ndef test_a():\n    test_b()\n",
     "def test_a():\n    test_b()\n\n\ndef test_y():\n    pass\n", False),
], ids=["same-neighbour", "edited-beside", "renamed-helper-beside-grown-test", "deleted-beside", "fewer-lines-beside",
        "deleted-repeat-after", "deleted-repeat-before", "helper-moved-into-test", "test-removed-elsewhere",
        "test-removed-still-called"])
def test_a_new_definition_is_its_own_however_the_diff_aligns(tmp_path, old, new, own):
    for side, text in (("old", old), ("new", new)):
        (tmp_path / side / "tests").mkdir(parents=True)
        (tmp_path / side / "tests" / "test_m.py").write_text(text)
    found = test_impact._new_test_definitions("tests/test_m.py", str(tmp_path / "new"), str(tmp_path / "old"))
    assert found.tests == ["test_y"] and bool(found.own) == own
