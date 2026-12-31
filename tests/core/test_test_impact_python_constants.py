"""Python changes that used to run every test, though what they reach is known:

- a module-level constant of plain data (`PATTERN = re.compile("...")`, a string) that only functions of
  its own module read, in a module where some function runs at import: the tests of those functions;
- a function that runs as modules are imported (a test module's `AVAILABLE = tool.find()`, which no
  test's coverage holds): the tests of the code calling it, found by its name;
- a new file whose imports bind what isn't known (`from __future__ import annotations`, a star
  import): nothing read it before, so what it binds rebinds nothing;
- blank lines left between two functions where a function's body was.

Each keeps every test when what reads the change can't be told. Real pytest runs in a temp project."""

from __future__ import annotations

import ast
import json
import shutil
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
import re

PATTERN = re.compile(r"a+")
GREETING = ("hello "
            "world")
WIDTH = 3
FLAGS = frozenset({"x", "y"})


def _default():
    return 1


DEFAULT = _default()


def match(s):
    return bool(PATTERN.match(s))


def greet():
    return GREETING


def pad(s, width=WIDTH):
    return s.ljust(width)


def has_flag(f):
    return f in FLAGS


def other():
    x = 1
    return x


@functools.lru_cache(maxsize=None)
def cached():
    return 5


if __name__ == "__main__":  # (what only a process running it as a script runs)
    print(other())
"""

SHOUT = """\
from pkg import lib


def shout():
    return lib.FLAGS
"""

TOOL = """\
HINT = "install it"


def find():
    return HINT


def run():
    return find()
"""

HIDDEN = """\
def secret():
    return True
"""

TESTS_LIB = """\
import os
import subprocess
import sys

from pkg import lib, shout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_match():
    assert lib.match("aa")


def test_greet():
    assert lib.greet()


def test_pad():
    assert lib.pad("a")


def test_has_flag():
    assert lib.has_flag("x")


def test_other():
    assert lib.other() == 1


def test_shout():
    assert shout.shout()


def test_cached():
    assert lib.cached() == 5


def test_child():  # a process running the module, under this test's own coverage
    subprocess.run([sys.executable, "-m", "pkg.lib"], check=True, cwd=ROOT)
"""

# a test module running code as it is imported: what it computes decides its tests
# a function run at import that changes state other tests read: directly, and through what it calls
REGISTRY = """\
VALUES = {}


def remember(key):
    VALUES[key] = 1
    return True


def read(key):
    return VALUES.get(key)
"""
MARK = """\
import os

from pkg import registry


def mark():
    registry.VALUES["a"] = 1
    return True


def note():
    return registry.remember("b")


def alias():
    state = registry.VALUES
    state["c"] = 1
    return True


def value():
    return 1


def store():
    registry.VALUES["d"] = value()
    return True


def move():
    os.chdir(os.getcwd())
    return True
"""
TESTS_MARK = """\
from pkg import mark

MARKED = mark.mark() and mark.note() and mark.alias() and mark.store() and mark.move()


def test_mark():
    assert MARKED
"""
# a probe a `skipif` condition runs as its test module loads: where a tool is, and the tool asked its version
PROBE = """\
import shutil
import sys

HINT = "python3"


def _which(name):
    return shutil.which(name)


def tool():
    path = _which(HINT) or sys.executable
    return [path]
"""
TESTS_PROBE = """\
import subprocess

import pytest

from pkg import probe


def _available():
    cmd = probe.tool()
    try:
        return subprocess.run([*cmd, "--version"], capture_output=True, check=False).returncode == 0
    except OSError:
        return False


@pytest.mark.skipif(not _available(), reason="no tool")
def test_probe():
    assert True


def test_probe_other():
    assert True
"""
# what a test module computes as it loads, from values passed on at load time
ALIAS = """\
HINT = "a"
ALIAS = HINT
HINTS = ["a"]


def find():
    return ALIAS


def first():
    return HINTS[0]
"""
TESTS_ALIAS = """\
from pkg import alias

VALUE = alias.find() + alias.first()


def test_alias():
    assert VALUE
"""
TESTS_ALIAS_RUN = """\
def test_alias_run():
    from pkg import alias

    assert alias.find() and alias.first()
"""
TESTS_REGISTRY = """\
from pkg import registry


def test_registry():
    assert registry.read("a") == 1 and registry.read("b") == 1
"""
TESTS_TOOL = """\
import pytest

from pkg import tool

AVAILABLE = tool.find() == "install it"


@pytest.mark.skipif(not AVAILABLE, reason="no tool")
def test_tool():
    assert True


def test_also_here():
    assert True
"""

# (importing it only as it runs: test_tool.py's import is the first, at collection)
TESTS_RUN = """\
def test_run():
    from pkg import tool

    assert tool.run()
"""

# a test module reading what test_tool.py computed as it loaded
TESTS_USES = """\
from tests.test_tool import AVAILABLE


def test_uses():
    assert AVAILABLE
"""

# ... and one calling a function by a name its code doesn't spell
TESTS_HIDDEN = """\
from pkg import hidden

FOUND = getattr(hidden, "sec" + "ret")()


def test_hidden():
    assert FOUND
"""

# ... while another calls it by its name: that call alone doesn't explain every import-time run
TESTS_HIDDEN_DIRECT = """\
from pkg import hidden

DIRECT = hidden.secret()


def test_direct():
    assert DIRECT
"""

T_LIB = "tests/test_lib.py::"


def _project(tmp_path):
    root = tmp_path / "proj"
    for rel, text in {"pytest.ini": "[pytest]\n", "pkg/__init__.py": "", "pkg/lib.py": LIB, "pkg/shout.py": SHOUT,
                      "pkg/tool.py": TOOL, "pkg/hidden.py": HIDDEN, "tests/__init__.py": "",
                      "tests/test_lib.py": TESTS_LIB, "tests/test_tool.py": TESTS_TOOL, "tests/test_run.py": TESTS_RUN, "tests/test_uses.py": TESTS_USES,
                      "tests/test_hidden.py": TESTS_HIDDEN, "tests/test_hidden_direct.py": TESTS_HIDDEN_DIRECT,
                      "pkg/registry.py": REGISTRY, "pkg/mark.py": MARK, "tests/test_mark.py": TESTS_MARK,
                      "tests/test_registry.py": TESTS_REGISTRY, "pkg/probe.py": PROBE,
                      "tests/test_probe.py": TESTS_PROBE, "pkg/alias.py": ALIAS, "tests/test_alias.py": TESTS_ALIAS,
                      "tests/test_alias_run.py": TESTS_ALIAS_RUN}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return root, repo


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


@pytest.fixture(scope="module")
def recorded(tmp_path_factory):
    """The project, its base commit and its recording: once for the module (a real pytest run)."""
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path_factory.mktemp("constants"))
    base = _commit(repo, "base")
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    return root, repo, base, out


@pytest.fixture
def selection_for(monkeypatch, graph, recorded):
    """`selection_for({path: (old, new), a list of them, or a new file's text})`: what `tests-for --json` says
    of that change."""
    root, repo, base, out = recorded
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.mark_tests(graph, out.listed, str(root), unmark=True)
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def run(changes: dict[str, tuple[str, str] | list[tuple[str, str]] | str]) -> dict:
        for rel, change in changes.items():
            f = root / rel
            if not isinstance(change, str):
                for old, new in [change] if isinstance(change, tuple) else change:
                    assert old in f.read_text(), old
                    f.write_text(f.read_text().replace(old, new))
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(textwrap.dedent(change))
        head = _commit(repo, "change")
        try:  # (the graph synced to the head first, as a pull request's run does)
            ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
            res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        finally:
            repo.git.reset("--hard", base)
            repo.git.clean("-fd")
        assert res.exit_code == 0, res.output
        return json.loads(res.stdout)

    return run


def test_the_recording_shows_what_the_rules_read(selection_for):
    # the module runs a function of its own at import, and test_tool.py runs find() at its own: the
    # rules below are about code no test's coverage holds
    sel = selection_for({"pkg/lib.py": ("    return 1\n\n\nDEFAULT", "    return 2\n\n\nDEFAULT")})
    assert sel["run_all"], sel  # (a function run at import by its own module: every test may see it)


@pytest.mark.parametrize("old, new, selected", [
    ('re.compile(r"a+")', 're.compile(r"a*")', {"test_match"}),
    ('re.compile(r"a+")', 're.compile(r"a+", re.I | re.M)', {"test_match"}),
    ('"hello "\n            "world")', '"hello "\n            "there")', {"test_greet"}),
])
def test_a_constant_only_its_modules_functions_read_selects_their_tests(selection_for, old, new, selected):
    sel = selection_for({"pkg/lib.py": (old, new)})
    assert not sel["run_all"], sel["run_all"]
    assert set(sel["tests"]) == {T_LIB + t for t in selected}, sel["tests"]


@pytest.mark.parametrize("old, new", [
    ('re.compile(r"a+")', 're.compile(r"a(")'),            # fails as the module loads: not plain data
    ('re.compile(r"a+")', 're.compile(r"a+", _default())'),  # runs project code
    ("WIDTH = 3", "WIDTH = 4"),                              # read by a header (a default value), at load
    ('FLAGS = frozenset({"x", "y"})', 'FLAGS = frozenset({"x"})'),  # read by another module (shout.py)
    ("DEFAULT = _default()", "DEFAULT = _default() + 1"),    # not plain data
    ('GREETING = ("hello "', 'globals()["X"] = 1\nGREETING = ("hello "'),
    ('GREETING = ("hello "', 'GREETING: str = ("hello "'),  # annotated: `__annotations__` changes too
    ('GREETING = ("hello "', 'UNREAD = 1\nGREETING = ("hello "'),  # no function reads it (a load by name may)
])
def test_a_constant_something_else_may_read_still_runs_every_test(selection_for, old, new):
    assert selection_for({"pkg/lib.py": (old, new)})["run_all"]


def test_a_decorator_removed_beside_a_constant_is_still_load_time_code(selection_for):
    sel = selection_for({"pkg/lib.py": [('re.compile(r"a+")', 're.compile(r"a*")'),
                                    ("@functools.lru_cache(maxsize=None)\ndef cached", "def cached")]})
    assert sel["run_all"] or {T_LIB + "test_cached", T_LIB + "test_greet"} <= set(sel["tests"]), sel["tests"]


def test_blank_lines_where_a_functions_body_was_are_no_load_time_code(selection_for):
    sel = selection_for({"pkg/lib.py": ("    x = 1\n    return x\n", "    return 1\n\n\ndef extra():\n    return 2\n")})
    assert not sel["run_all"], sel["run_all"]
    assert T_LIB + "test_other" in sel["tests"]


@pytest.mark.parametrize("change", [
    ("    return HINT", "    return HINT.strip()"),
    ('HINT = "install it"', 'HINT = "install it from the web"'),  # the constant find() reads: find() changed
])
def test_a_function_run_at_import_selects_the_tests_of_its_callers(selection_for, change):
    sel = selection_for({"pkg/tool.py": change})
    assert not sel["run_all"], sel["run_all"]
    # test_tool.py ran it as it loaded: all of its tests, and test_uses.py's, which imports what it
    # computed; test_run.py ran it in its test
    assert set(sel["tests"]) == {"tests/test_tool.py::test_tool", "tests/test_tool.py::test_also_here",
                                 "tests/test_run.py::test_run", "tests/test_uses.py::test_uses"}, sel["tests"]


def test_a_function_run_at_import_by_a_name_no_code_spells_runs_every_test(selection_for):
    assert selection_for({"pkg/hidden.py": ("    return True", "    return 1")})["run_all"]


def test_an_existing_files_star_import_still_binds_what_isnt_known(selection_for):
    sel = selection_for({"pkg/shout.py": ("from pkg import lib\n", "from pkg import lib\nfrom os.path import *  # noqa: F403\n")})
    assert sel["run_all"] or {T_LIB + "test_shout"} <= set(sel["tests"]), sel


@pytest.mark.parametrize("head", ["from __future__ import annotations\n\n",
                                  "from __future__ import annotations\nfrom pkg.lib import *  # noqa: F403\n\n"])
def test_a_new_test_module_whose_imports_bind_what_isnt_known_selects_its_own_tests(graph, tmp_path, head):
    """`from __future__ import annotations` (how the file compiles) or a star import in a new file:
    nothing read the file before, so what they bind rebinds nothing -- its own tests, not every test
    (the users of a module no one imports)."""
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def area(x):\n    return x * x\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_old.py").write_text("from pkg.lib import area\n\n\ndef test_old():\n    assert area(2)\n")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_old.py::test_old": {"pkg/lib.py": {2}, "tests/test_old.py": {5}}})
    shutil.copytree(root, tmp_path / "old")
    text = head + "from pkg.lib import area\n\n\ndef test_new():\n    assert area(3)\n"
    (root / "tests" / "test_new.py").write_text(text)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/test_new.py": [(1, text.count("\n"))]}, str(root),
                                   old_root=str(tmp_path / "old"))
    assert (sorted(sel.tests), sel.run_all) == (["tests/test_new.py::test_new"], [])


def _ingest(graph, root):
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")


def test_what_a_new_files_imports_bind():
    text = "from __future__ import annotations\nfrom os.path import *\nimport json\n"
    lines = {1, 2, 3}
    assert test_impact.changed_import_names("a.py", text, None, lines, set()) is None
    assert test_impact.changed_import_names("a.py", text, None, lines, set(), added=True) == {"json"}
    # a file that was there: what a star import or a future import changes isn't known
    assert test_impact.changed_import_names("a.py", text, "import json\n", {1, 2}, set(), added=False) is None


def test_plain_data_and_who_reads_it():
    layout = test_impact._PythonLayout.of(
        "import re\n"
        "A = re.compile(r'a+', re.I | re.M)\n"   # 2
        "B = ('x'\n     'y')\n"                    # 3-4
        "C = frozenset({'a'})\n"                  # 5
        "D = re.compile('(')\n"                   # 6: fails as the module loads
        "E = make()\n"                            # 7: runs code
        "F = frozenset([[1]])\n"                  # 8: fails (unhashable)
        "G = 'a' * 10\n"                          # 9: not plain data (a product)
        "H = -3\n"                                # 10
        "\n"
        "def f(x=A):\n"                           # 12: a default, read at load
        "    return B + x\n"                      # 13
        "\n"
        "class K:\n"
        "    z = C\n"                             # 16: a class body, at load
        "\n"
        "def g():\n"
        "    global H\n"
        "    H = 4\n"                             # 20
        "    return H\n")                         # 21
    assert set(layout.pure) == {2, 3, 4, 5, 10}
    assert layout.readers({"B"}) == [13]
    assert test_impact._PythonLayout.of("B = 1\n\ndef f():\n    return __import__('re').escape(str(B))\n"
                                        ).readers({"B"}) == [4]  # (another module by its name)
    assert layout.readers({"H"}) == [20, 21]
    assert layout.readers({"A"}) is None and layout.readers({"C"}) is None
    for extra in ("x = globals()\n", "__all__ = ['B']\n", "import sys\nsys.modules[__name__]\n",
                  "def __getattr__(n):\n    return 1\n", "from os import B\n", "def B():\n    pass\n",
                  "def g():\n    import m\n    return m.B\n",          # read through the module itself
                  "def h(x=B): return x\n",
                  "def e():\n    return eval('B')\n",                      # code evaluated from a string
                  "def a():\n    return __annotations__\n",                 # the module's annotations
                  "def i():\n    return __import__(__name__)\n"):           # the module itself, by a name                             # a one-line function's default
        assert test_impact._PythonLayout.of("B = 1\n" + extra + "def f():\n    return B\n").readers({"B"}) is None, extra
    assert 3 not in test_impact._PythonLayout.of("re = 1\nimport re\nA = re.compile('a')\n").pure  # (`re` rebound)
    assert 3 not in test_impact._PythonLayout.of("def frozenset(x):\n    return x\nC = frozenset({1})\n").pure
    # what else binds a builtin's name, or `re`; statements sharing the line; annotations evaluated at load
    for text in ("match 1:\n    case frozenset:\n        pass\nC = frozenset({1})\n",
                 "try:\n    pass\nexcept Exception as frozenset:\n    pass\nC = frozenset({1})\n",
                 "import re\nfrom pkg import *\nC = re.compile('a')\n",
                 "import re\nC = re.compile('a'); assert C\n",
                 "import re\nC: Missing = re.compile('a')\n", "import re\nC: T[0] = re.compile('a')\n"):
        lay = test_impact._PythonLayout.of(text)
        assert not any("C" in v for v in lay.pure.values()), text
    # an annotated assignment changes `__annotations__` too; `re` patched is no longer the library's
    for text in ("C: str = 'a'\n", "from __future__ import annotations\nC: Missing = 'a'\n",
                 "import re\nre.compile = print\nC = re.compile('a')\n"):
        assert not any("C" in v for v in test_impact._PythonLayout.of(text).pure.values()), text


@pytest.mark.parametrize("script, builds", [("tools/agent/run.py", False), ("tools/agent/setup.py", True)])
def test_a_scripts_function_selects_its_folders_tests_not_every_test_running_code_around_it(graph, tmp_path, script, builds):
    """A function of a script no test runs (a benchmark's driver, beside no test): the tests of the
    nearest folder holding tests -- not, as for a file that builds or configures the code around it,
    every test running code under that folder, which with code there that runs once per process is
    every test. A build script's (setup.py) still is."""
    root = tmp_path / "proj"
    for rel, text in {"tools/__init__.py": "", "tools/helper.py": "def helper():\n    return 1\n\n\nREADY = helper()\n",
                      "tools/test_helper.py": "from tools.helper import helper\n\n\ndef test_helper():\n    assert helper()\n",
                      script: "def prime():\n    return 'a'\n", "pkg/__init__.py": "", "pkg/lib.py": "def area():\n    return 1\n",
                      "tests/test_lib.py": "from pkg.lib import area\n\n\ndef test_area():\n    assert area()\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    _ingest(graph, root)
    # helper() runs as tools.helper loads, credited to no test (code run once per process)
    test_impact.ingest_coverage(graph, {"tools/test_helper.py::test_helper": {"tools/helper.py": {2}},
                                        "tests/test_lib.py::test_area": {"pkg/lib.py": {2}}},
                                everywhere={"tools/helper.py": {2, 5}})
    shutil.copytree(root, tmp_path / "old")
    (root / script).write_text("def prime():\n    return 'b'\n")
    sel = test_impact.select_tests(graph, {script: [(2, 2)]}, str(root), old_root=str(tmp_path / "old"))
    if builds:
        assert sel.run_all, sel.tests
    else:
        assert (sorted(sel.tests), sel.run_all) == (["tools/test_helper.py::test_helper"], [])


def test_a_constant_another_file_reaches_by_a_computed_name_still_runs_every_test(selection_for):
    sel = selection_for({"pkg/lib.py": ('re.compile(r"a+")', 're.compile(r"a*")'),
                     "tests/test_reflect.py": "from pkg import lib\n\n\ndef test_reflect():\n"
                                              "    assert getattr(lib, 'PAT' + 'TERN')\n"})
    assert sel["run_all"], sel["tests"]


@pytest.mark.parametrize("change", [
    ('    registry.VALUES["a"] = 1', '    registry.VALUES["a"] = 2'),   # its own write
    ('registry.remember("b")', 'registry.remember("e")'),               # what it calls writes
    ('    registry.VALUES["a"] = 1\n', ''),                             # a write removed (the base's)
    ('state["c"] = 1', 'state["c"] = 2'),                               # through a local name
    ('def value():\n    return 1', 'def value():\n    return 2'),      # what its caller stores
    ('os.chdir(os.getcwd())', 'os.chdir(os.getcwd() + "/")'),           # a library call that changes state
], ids=["writes", "calls-a-writer", "write-removed", "local-alias", "caller-stores", "library-call"])
def test_a_function_run_at_import_that_changes_state_still_runs_every_test(selection_for, change):
    assert selection_for({"pkg/mark.py": change})["run_all"]


@pytest.mark.parametrize("reader", [
    "from pkg import lib as L\n\n\ndef test_reflect():\n    assert getattr(L, 'PAT' + 'TERN')\n",
    "from pkg import lib\n\n\ndef test_reflect():\n    assert getattr(lib, 'PAT' 'TERN')\n",
    "from pkg import lib\n\nsubject = lib\n\n\ndef test_reflect():\n    assert getattr(subject, 'PAT' + 'TERN')\n",
], ids=["alias", "joined-literal", "assigned"])
def test_a_constant_reached_by_an_alias_or_a_joined_name_still_runs_every_test(selection_for, reader):
    sel = selection_for({"pkg/lib.py": ('re.compile(r"a+")', 're.compile(r"a*")'), "tests/test_reflect.py": reader})
    assert sel["run_all"], sel["tests"]


def test_what_changes_nothing_outside_a_function():
    import ast

    def fn(body):
        return ast.parse("def f(p):\n" + textwrap.indent(body, "    ")).body[0]

    for body in ("x = os.environ.get('A')\nreturn shutil.which(x)\n",
                 "out = []\nout.append(1)\nreturn out\n",
                 "if not p:\n    raise ValueError(str(p))\nreturn p.strip()\n",
                 "return helper(p)\n", "return SETTINGS.get('GOBIN')\n",
                 "with open(p, encoding='utf-8') as f:\n    return [line.strip() for line in f]\n"):
        assert test_impact._changes_nothing(fn(body), {"helper"}), body
    for body in ("raise RuntimeError(os.chdir('..'))\n",       # what the exception's arguments call
                 "import pkg.register\nreturn 1\n",             # a module's load-time code
                 "return p.replace('a', 'b')\n",                # Path.replace renames a file
                 "return QUEUE.get()\n",                        # Queue.get takes an item
                 "out = [REGISTRY]\nout[0].update(a=2)\n",      # what a new container holds
                 "state = REGISTRY\nstate['a'] = 1\n",          # a name for shared state
                 "p.x = 1\n", "global G\nG = 1\n", "os.chdir('..')\n", "unknown()\n",
                 "open(p, 'w').close()\n", "open(p, mode=m)\n"):
        assert not test_impact._changes_nothing(fn(body), {"helper"}), body


def test_a_read_only_probe_run_at_import_selects_the_tests_that_ran_it(selection_for):
    """`shutil.which`, and the program it finds asked `--version` with its output captured: a probe that
    changes nothing outside itself -- the tests of the module whose `skipif` ran it, not every test."""
    sel = selection_for({"pkg/probe.py": ("    return [path]", "    return [path, ]")})
    assert not sel["run_all"], sel["run_all"]
    assert set(sel["tests"]) == {"tests/test_probe.py::test_probe", "tests/test_probe.py::test_probe_other"}, sel


@pytest.mark.parametrize("change", [
    ("import shutil\n", "import shutil\nimport types\n\nshutil = types.SimpleNamespace(which=print)\n"),  # shadowed
    ("    return shutil.which(name)", "    import subprocess\n    subprocess.run(['touch', 'x'], capture_output=True)\n"
                                   "    return shutil.which(name)"),                                       # writes a file
    ("    return shutil.which(name)", "    _setup()\n    return shutil.which(name)\n\n\ndef _setup():\n"
                                   "    import os\n    os.environ['TOOL'] = '1'"),                      # env, in a helper
    ("    return shutil.which(name)", "    return shutil.which(name, path=open('p', 'w').name)"),       # opens to write
], ids=["shadowed", "subprocess-writes", "env-in-a-helper", "open-to-write"])
def test_a_probe_that_may_change_something_still_runs_every_test(selection_for, change):
    assert selection_for({"pkg/probe.py": change})["run_all"]


def test_what_a_probe_may_run():
    import ast

    def call(src):
        return ast.parse(src).body[0].value

    for src in ("subprocess.run([*cmd, '--version'], capture_output=True, check=False)",
                "subprocess.run(['rustup', 'which', 'rust-analyzer'], capture_output=True, text=True, cwd=root)",
                "subprocess.check_output(['go', 'env', 'GOPATH'], text=True)",
                "subprocess.run([tool, '-V'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)"):
        assert test_impact._probe_run(call(src), {"subprocess"}), src
    for src in ("subprocess.run(['touch', 'x'], capture_output=True)",                 # not a probe
                "subprocess.run([*cmd, '--version'])",                                  # output not captured
                "subprocess.run('git --version', shell=True, capture_output=True)",     # a shell
                "subprocess.run(argv, capture_output=True)",                            # an argv not written here
                "subprocess.run([*cmd, 'build', '--version'], capture_output=True)",    # more than its version
                "subprocess.run([*cmd, '--version'], capture_output=True, input=b'x')",
                "subprocess.run([*cmd, '--version'], capture_output=True, **kw)",
                "subprocess.run(['touch', 'version'], capture_output=True)",            # a file name, not a flag
                "subprocess.run(['go', 'env', '-w', 'GOPATH=/x'], capture_output=True)",  # writes go's settings
                "subprocess.run(['go', 'env', 'GOPATH'], executable='/usr/bin/touch', capture_output=True)",
                "subprocess.run([*cmd, '--version'], capture_output=True, preexec_fn=writer)",
                "subprocess.run([*cmd, extra, '--version'], capture_output=True)",     # more than one program word
                "subprocess.run([*a.b, '--version'], capture_output=True)",
                "subprocess.run(['bash', '-h'], capture_output=True)"):                  # an option to bash, not help
        assert not test_impact._probe_run(call(src), {"subprocess"}), src
    assert test_impact._std_roots(ast.parse("import os\nimport shutil\nshutil = 1\nimport sys as s\n")) == {"os"}
    for text in ("import os\nfrom compat import *\n", "import os\nos.access = os.rename\n",
                 "import os\ntry:\n    pass\nexcept Exception as os:\n    pass\n",
                 "import os\nmatch 1:\n    case os:\n        pass\n"):
        assert test_impact._std_roots(ast.parse(text)) == set(), text
    assert test_impact._std_roots(ast.parse("import subprocess\nrunner = subprocess\nrunner.run = print\n")) == set()
    for text in ("import os\nfrom os import path\npath.exists = print\n",
                 "import os\nimport os.path as p\np.exists = print\n",
                 "import os\nfrom os import path as q\nrunner = q\n",
                 "import os\ndef f():\n    from os import path\n    path.isfile = print\n"):
        assert test_impact._std_roots(ast.parse(text)) == set(), text
    assert test_impact._std_roots(ast.parse("import os\nfrom os import path\npath.exists('x')\n")) == {"os"}
    for text in ("import os\nfrom unittest import mock\nmock.patch('os.access', os.rename).start()\n",
                 "import os\nfrom unittest.mock import patch\npatch('os.path.exists', print).start()\n",
                 "import os\ndef test(monkeypatch):\n    monkeypatch.setattr('os.access', print)\n",
                 "import os\nfrom unittest import mock\nmock.patch.object(os.path, 'isfile', print).start()\n",
                 "import os\ndef test(monkeypatch):\n    monkeypatch.setattr(os.path, 'isfile', print)\n"):
        assert test_impact._std_roots(ast.parse(text)) == set(), text

    def fn(body, head="import os\nimport platform\nimport importlib.util\n"):
        tree = ast.parse(head + "def f(p):\n" + textwrap.indent(body, "    "))
        return tree.body[-1], test_impact._std_roots(tree)

    for body, ok in (("return platform.system()\n", True), ("return platform.os.chdir('..')\n", False),
                     ("return os.path.isfile(p)\n", True), ("return os.path.os.remove(p)\n", False),
                     ("return importlib.util.find_spec('numpy')\n", True),
                     ("return importlib.util.find_spec('pkg.child')\n", False),
                     ("return importlib.util.find_spec(p)\n", False)):
        node, trusted = fn(body)
        assert test_impact._changes_nothing(node, set(), trusted) is ok, body
    node, trusted = fn("return os.path.join(p, 'x')\n", head="import os\nos.path.join = print\n")
    assert not test_impact._changes_nothing(node, set(), trusted)  # (patched: not str.join's read)


def test_a_load_time_change_selects_the_tests_that_ran_its_readers_at_import(selection_for):
    """A change outside any function that isn't plain data (`.strip()` runs code) falls back to the
    tests covering the file's functions: `find()` reads it, and test_tool.py ran `find()` as it loaded,
    a run no coverage holds -- its tests, and those of test_uses.py which imports what it computed, are
    selected too (on main only test_run.py's were)."""
    sel = selection_for({"pkg/tool.py": ('HINT = "install it"', 'HINT = "install it ".strip()')})
    wanted = {"tests/test_tool.py::test_tool", "tests/test_tool.py::test_also_here", "tests/test_uses.py::test_uses",
              "tests/test_run.py::test_run"}
    assert sel["run_all"] or wanted <= set(sel["tests"]), sel


@pytest.mark.parametrize("change", [
    ('HINT = "a"\n', 'HINT = "a ".strip()\n'),                    # passed on at load: `ALIAS = HINT`, which find() reads
    ('HINTS = ["a"]\n', 'HINTS = ["a"]\nUNUSED = HINTS.append("b")\n'),  # a call at load changing what first() reads
    ('HINTS = ["a"]\n', 'HINTS = ["a"]\nMORE = HINTS\nMORE += ["b"]\n'),  # changed through another name
    ('ALIAS = HINT\n', 'ALIAS_TEXT = HINT\n'),                  # renamed: find() still reads the old name
], ids=["passed-on", "changed-by-a-call", "changed-through-an-alias", "renamed"])
def test_a_load_time_change_passed_on_reaches_every_function_that_may_read_it(selection_for, change):
    """test_alias.py computed VALUE from find() and first() as it loaded (no coverage holds that run):
    a change neither function names, but that reaches what they read, selects it too."""
    sel = selection_for({"pkg/alias.py": change})
    assert sel["run_all"] or "tests/test_alias.py::test_alias" in sel["tests"], sel


KEPT = """\
import os
from pkg.tool import HINT


class Box:
    size = 1

    def get(self):
        return self.size

    def put(self, value):
        return value


def place():
    return os.sep + HINT


PLACE = place()
"""


@pytest.mark.parametrize("old, new, readers", [
    # an import line that gains a name: what reads the new one
    ("import HINT", "import HINT, find", []),
    ("from pkg.tool import HINT", "from pkg.other import HINT", ["place"]),
    ("import os", "import posixpath as os", ["place"]),
    # an annotation passes the name on to nothing
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: Tool) -> Tool:\n    return 1\n", ["new"]),
    ("import HINT\n", "import HINT, Tool\n\nALIAS = Tool\n", None),
    # a method's header: what names the method
    ("def get(self):", "def get(self, by=None):", ["get"]),
    ("def get(self):", "@register\n    def get(self):", None),
    ("def get(self):", "def __len__(self):\n        return 1\n\n    def get(self):", None),
    ("def get(self):", "def get(self, by=SEEN.append(1)):", None),
    ("def get(self):", "@property\n    def get(self):", ["get"]),
    ("def get(self):", "@property\n    def get(self, by=1):\n        pass\n\n    property = 1\n\n    def got(self):", None),
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: Tool(SEEN)):\n    return 1\n", None),
    # what reads a function may read its annotations
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: Tool):\n    return 1\n\n\ndef describe():\n    return str(new)\n", ["new", "describe"]),
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: Tool):\n    return 1\n\n\nNEW = new\n", None),
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: \"list[Tool]\"):\n    return 1\n", ["new"]),
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: \"list\"):\n    return 1\n\n\nNEW = 1\n", ["new"]),
    # a method's body, changed too, is that method's own change
    ("        return value\n", "        return [value]\n\n\ndef new():\n    return 1\n", ["new"]),
    # an annotation of an annotation; one whose name is gone fails
    ("import HINT\n", "import HINT, Tool\n\n\ndef new(t: Tool):\n    return 1\n\n\ndef next(t: new):\n    return 1\n\n\ndef last():\n    return str(next)\n",
     ["new", "next", "last"]),
    ("size = 1", "size = make()", None),
    ("class Box:", "@register\nclass Box:", None),
])
def test_the_readers_of_a_load_time_change_are_those_of_what_it_changes(old, new, readers):
    """`place()` runs once, as the module loads: a change it doesn't read must not select every test."""
    after = KEPT.replace(old, new, 1)
    tree, had = ast.parse(after), KEPT.split("\n")
    spans = [test_impact.Span(n.name, n.name, "m.py", n.lineno, n.end_lineno, None, None) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    lines = {k for k, line in enumerate(after.split("\n"), 1) if line not in had}
    seen = {s.name for s in test_impact._readers_of_change(tree, KEPT, lines, spans)}
    assert seen == (set(readers) if readers is not None else {s.name for s in spans})


@pytest.mark.parametrize("before, old, new", [
    # the last of two imports of a name is the one that counts
    (KEPT.replace("import os\n", "import posixpath as os\nimport ntpath as os\n"),
     "import posixpath as os\nimport ntpath as os\n", "import ntpath as os\nimport posixpath as os\n"),
    # a base may read the methods as the class is made, and so may a `dataclass` of the project's
    (KEPT.replace("class Box:", "class Box(Base):"), "def get(self):", "def get(self, by=None):"),
    ("from pkg.names import *\n" + KEPT, "def get(self):", "def get(self, by=None):"),
    (KEPT + "\n\ndef visit(box, kind):\n    return getattr(box, 'visit_' + kind)()\n", "def get(self):", "def get(self, by=None):"),
    # an import further down: what runs between two of a name reads the first
    (KEPT.replace("class Box:", "X = 1\nimport posixpath as os\nY = 2\nclass Box:"), "X = 1\nimport posixpath as os\nY = 2\n", "import posixpath as os\nX = 1\nY = 2\n"),
    (KEPT + "\n\ndef visit(box, kind):\n    return builtins.getattr(box, 'visit_' + kind)()\n", "def get(self):", "def get(self, by=None):"),
    (KEPT + "\n\nREG = register(Box)\n", "def get(self):", "def get(self, by=None):"),
    (KEPT.replace("import HINT", "import HINT, Tool").replace("value)", "value: Tool)"), "import HINT, Tool", "import HINT"),
    # what a class binds to a method's name, before it or after
    (KEPT.replace("class Box:", "class Box:\n    put = 1\n") + "\n\ndef use(box):\n    return place(box.put)\n", "    put = 1\n\n    size = 1\n\n    def get(self):\n        return self.size\n",
     "    size = 1\n    put = 1\n\n    def get(self):\n        return self.size\n\n"),
    # a star import may bind the name
    (KEPT.replace("import os\n", "from ntpath import sep as HINT\nfrom a import *\n").replace("from pkg.tool import HINT\n", ""), "from ntpath import sep as HINT\nfrom a import *\n",
     "from a import *\nfrom ntpath import sep as HINT\n"),
    ("def property(f):\n    return f\n\n\n" + KEPT.replace("    def get(", "    @property\n    def get("), "return self.size\n", "return self.size + 1\n"),
    # a decorator may read a method's body
    (KEPT.replace("    def get(", "    @register\n    def get("), "return self.size\n", "return self.size + 1\n"),
    # the class's decorator may read the annotation
    (KEPT.replace("class Box:", "@register\nclass Box:").replace("value)", "value: HINT)"), "import HINT", "import HINT_2 as HINT"),
    ("from pkg.tool import dataclass\n" + KEPT.replace("class Box:", "@dataclass\nclass Box:"), "def get(self):", "def get(self, by=None):"),
])
def test_a_load_time_change_that_may_reach_further_keeps_its_readers(before, old, new):
    after = before.replace(old, new, 1)
    tree, had = ast.parse(after), before.split("\n")
    spans = [test_impact.Span(n.name, n.name, "m.py", n.lineno, n.end_lineno, None, None) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    lines = {k for k, (a, b) in enumerate(zip(after.split("\n"), had, strict=True), 1) if a != b}
    assert "place" in {s.name for s in test_impact._readers_of_change(tree, before, lines, spans)}


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameters are Python 3.12's")
@pytest.mark.parametrize("old, new, readers", [
    ("def get(", "def get[T: int](", {"get"}),
    ("class Box:", "class Box[T: int]:", {"get", "put", "place"}),
])
def test_a_type_parameter_is_part_of_the_header(old, new, readers):
    after = KEPT.replace(old, new)
    tree, had = ast.parse(after), KEPT.split("\n")
    spans = [test_impact.Span(n.name, n.name, "m.py", n.lineno, n.end_lineno, None, None) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    lines = {k for k, line in enumerate(after.split("\n"), 1) if line not in had}
    assert {s.name for s in test_impact._readers_of_change(tree, KEPT, lines, spans)} == readers
