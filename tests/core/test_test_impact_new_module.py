"""A Python file new in a change runs the tests that can load it, not every test. No test ran it yet, and
`from pkg import mod` leaves the graph no import of the module itself, so adding a module to a package ran
the whole suite (15 of Auryn's own pull requests). Where what loads it can't be told, every test still runs.
A real pytest recording of a small project."""

from __future__ import annotations

import json
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, new_module, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

A = '''\
from ns.kit import b


def run():
    return b.value() + 1


def other():
    return 5
'''
FILES = {
    "pyproject.toml": '[project]\nname = "proj"\nversion = "0"\n\n[tool.pytest.ini_options]\npythonpath = ["src"]\n',
    "src/ns/kit/__init__.py": "",
    "src/ns/kit/a.py": A,
    "src/ns/kit/b.py": "def value():\n    return 1\n",
    "src/ns/kit/c.py": "try:\n    from ns.kit import speed\nexcept ImportError:\n    speed = None\n\n\n"
                        "def fast():\n    return speed is None\n",
    "src/ns/kit/d.py": "def alone():\n    return 4\n",
    "src/ns/top.py": "from ns.kit import a\n\n\ndef top():\n    return a.other()\n",
    "tests/test_a.py": "from ns.kit import a\n\n\ndef test_run():\n    assert a.run() == 2\n\n\ndef test_other():\n    assert a.other() == 5\n",
    "tests/test_top.py": "from ns import top\n\n\ndef test_top():\n    assert top.top() == 5\n",
    "tests/test_c.py": "from ns.kit import c\n\n\ndef test_fast():\n    assert c.fast() in (True, False)\n",
    "tests/test_d.py": "from ns.kit import d\n\n\ndef test_alone():\n    assert d.alone() == 4\n",
    "tests/test_tree.py": "from pathlib import Path\n\n\ndef test_every_file_ends_with_a_newline():\n"
                          "    for f in (Path(__file__).parents[1] / 'src').rglob('*.py'):\n"
                          "        assert f.read_text()[-1:] in ('', '\\n')\n",
}
LOADING = {"tests/test_a.py::test_run", "tests/test_a.py::test_other", "tests/test_top.py::test_top"}
TREE = "tests/test_tree.py::test_every_file_ends_with_a_newline"
EXTRA = "import os\n\nLIMIT = len(os.sep)\n\n\ndef more():\n    return LIMIT\n"


def _commit(repo):
    repo.git.add(A=True)
    who = git.Actor("T", "t@example.com")
    return repo.index.commit("c", author=who, committer=who).hexsha


def _write(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))


@pytest.fixture
def select(graph, tmp_path, monkeypatch):
    """The selection for a change (new texts of files) to a project recorded with `more` files."""
    def run(change, more=None):
        pytest.importorskip("pytest_cov")
        root = tmp_path / "proj"
        _write(root, {**FILES, **(more or {})})
        repo = git.Repo.init(str(root), initial_branch="main")
        base = _commit(repo)

        def sync():
            ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                                     cache_root=tmp_path / "cache")
        sync()
        runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
        out = test_collect.Collected()
        test_collect._pytest(str(root), runner, out, False, lambda m: None)
        assert not out.errors and not out.failed, (out.errors, out.failed)
        test_impact.mark_tests(graph, out.listed, str(root))
        test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                    unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
        _write(root, change)
        head = _commit(repo)
        monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
        sync()  # (as a pull request's job does before asking)
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        assert res.exit_code in (0, 3), res.output
        return json.loads(res.stdout)
    return run


def _uses(statement, call="extra.more()"):
    return A.replace("from ns.kit import b\n", f"from ns.kit import b\n{statement}\n").replace("b.value() + 1", f"b.value() + {call}")


@pytest.mark.parametrize("a", [
    _uses("from ns.kit import extra"),
    _uses("from . import extra"),
    _uses("from ns.kit import (\n    b as _b,  # (kept)\n    extra,\n)"),
    _uses("from ns.kit.extra import more", "more()"),
    _uses("import importlib", 'importlib.import_module("ns.kit.extra").more()'),
], ids=["from-package", "relative", "parenthesized", "from-module", "by-string"])
def test_a_new_module_runs_the_tests_that_can_load_it(select, a):
    sel = select({"src/ns/kit/extra.py": EXTRA, "src/ns/kit/a.py": a})
    assert not sel["run_all"], sel["run_all"]
    assert {"tests/test_a.py::test_run"} <= set(sel["tests"]) <= LOADING | {TREE}


def test_through_the_modules_loading_it_and_the_tests_reading_the_tree(select):
    sel = select({"src/ns/kit/extra.py": EXTRA, "src/ns/kit/a.py": _uses("from ns.kit import extra")})
    assert set(sel["tests"]) == LOADING | {TREE}  # test_top loads it through ns.top and a


def test_a_module_an_unchanged_file_was_ready_to_import(select):
    """`try: from ns.kit import speed`: the new file changes what that import does."""
    sel = select({"src/ns/kit/speed.py": "FAST = 1\n"})
    assert not sel["run_all"] and set(sel["tests"]) == {"tests/test_c.py::test_fast", TREE}


def test_one_nothing_loads_runs_only_the_tests_reading_the_tree(select):
    sel = select({"src/ns/kit/extra.py": EXTRA})
    assert not sel["run_all"] and set(sel["tests"]) == {TREE}
    assert any("extra" in f for f in sel["uncovered"])  # (still flagged: no test runs it)


def test_a_list_of_the_tree_made_as_a_module_loads_reaches_that_modules_users(select):
    more = {"src/ns/listing.py": "from pathlib import Path\n\nFILES = sorted(Path(__file__).parent.rglob('*.py'))\n",
            "tests/test_listing.py": "from ns.listing import FILES\n\n\ndef test_listing():\n    assert len(FILES) < 99\n"}
    sel = select({"src/ns/kit/extra.py": EXTRA}, more)
    assert not sel["run_all"] and set(sel["tests"]) == {"tests/test_listing.py::test_listing", TREE}


EVERY = LOADING | {"tests/test_c.py::test_fast", "tests/test_d.py::test_alone", TREE}
DISCOVERS = ("import importlib\nimport pkgutil\n\nimport ns.kit\n\n\ndef load():\n"
             "    return [importlib.import_module(f'ns.kit.{m.name}') for m in pkgutil.iter_modules(ns.kit.__path__)]\n")


@pytest.mark.parametrize("change, more", [
    ({"src/ns/kit/extra.py": EXTRA}, {"src/ns/found.py": DISCOVERS}),
    ({"src/ns/kit/extra.py": EXTRA}, {"pyproject.toml": FILES["pyproject.toml"].replace(
        "\n[tool", '\n[project.entry-points."ns.plugins"]\nx = "ns.kit.extra:more"\n\n[tool')}),
    ({"src/ns/kit/extra.py": EXTRA, "src/ns/kit/d.py": "from ns.kit import extra\n\n\ndef alone():\n    return 3 + extra.more()\n"},
     {"tests/conftest.py": "from ns.kit import d  # noqa: F401\n"}),
    ({"src/ns/__init__.py": "X = 1\n"}, {}),
    ({"conftest.py": "X = 1\n"}, {}),
], ids=["listed-by-pkgutil", "entry-point", "loaded-by-conftest", "package-init", "conftest"])
def test_every_test_runs_when_any_may_load_it(select, change, more):
    sel = select(change, more)
    assert sel["run_all"] or set(sel["tests"]) >= EVERY, (sel["run_all"], sorted(sel["tests"]))


# -- who loads a file, by the text alone -----------------------------------------------------------
def _loaders(path, files, configs=None):
    files = {path: "", **files}
    return new_module.Loaders(files, configs or {}).of(path)


@pytest.mark.parametrize("text, loads", [
    ("import pkg.mod", True), ("import os, pkg.mod as m", True), ("import os, \\\n    pkg.mod", True),
    ("from pkg import other, \\\n    mod", True), ("if x:\n    from pkg.mod import f", True), ("try: import pkg.mod\nexcept E: pass", True),
    ("from pkg import (\n    other,  # (kept)\n    mod,\n)", True), ("from pkg import *", False), ("from pkg import model", False), ("import mod", False), ("x = 'mode'", False),
    ("try:\n    from pkg import mod; import os\nexcept E: pass", True), ("import os; import pkg.mod", True),
    ("patch('pkg.mod.f')", True), ('run([f"{here}/mod.py"])', True), ('NAMES = ["mod"]', True),
])
def test_what_loads_a_module_of_a_package(text, loads):
    files = {"src/pkg/__init__.py": "", "tests/test_x.py": text}
    assert _loaders("src/pkg/mod.py", files) == ({"tests/test_x.py"} if loads else set())


def test_a_bare_name_is_a_module_where_no_package_is():
    """A new `json.py` in a folder on the path stands in for the library's, in every file importing it."""
    files = {"tools/run.py": "import json", "tests/test_x.py": "import json"}
    assert _loaders("tools/json.py", files) == set(files)
    assert _loaders("tools/json.py", {**files, "tools/__init__.py": ""}) == {"tools/run.py"}  # (its own folder's script)


def test_a_command_is_no_plugin_but_an_entry_point_and_a_pytest_plugin_are():
    files = {"pkg/__init__.py": "", "pkg/cli.py": "from pkg import mod"}
    assert _loaders("pkg/mod.py", files, {"pyproject.toml": '# pkg/cli.py\n[project.scripts]\nx = "pkg.cli:main"\n'}) == {"pkg/cli.py"}
    assert _loaders("pkg/mod.py", files, {"pyproject.toml": '[project.entry-points.pytest11]\nx = "pkg.cli"\n'}) is None
    assert _loaders("pkg/mod.py", files, {"tox.ini": "[pytest]\naddopts = -p pkg.cli\n"}) is None
    files = {"plugin.py": "from pkg import mod", "pkg/__init__.py": ""}  # (one with no package, by its name alone)
    assert _loaders("pkg/mod.py", files, {"tox.ini": "[pytest]\naddopts = -p plugin\n"}) is None


LISTS = "iter_" + "modules"  # (in two: this file is one of a repository whose own changes are selected so)


@pytest.mark.parametrize("files", [
    {"src/found.py": f"from pkgutil import {LISTS} as discover\nimport pkg\nLIST = discover(pkg.__path__)"},
    {"src/sitecustomize.py": "from pkg import mod"},
    {"setup.py": "from pkg import mod"},
    {"src/plugs/__init__.py": "", "src/plugs/one.py": "from pkg import mod",
     "src/found.py": "import pkgutil\nimport plugs\nLIST = list(pkgutil.iter_modules(plugs.__path__))"},
], ids=["aliased-pkgutil", "site-hook", "build", "a-listed-plugin-loads-it"])
def test_what_any_process_may_load_is_not_told(files):
    assert _loaders("src/pkg/mod.py", {"src/pkg/__init__.py": "", **files}) is None


def test_another_folders_build_script_is_only_one_more_file():
    files = {"src/pkg/__init__.py": "", "demo/setup.py": "from pkg import mod"}
    assert _loaders("src/pkg/mod.py", files) == {"demo/setup.py"}


def test_a_name_computed_from_the_projects_data():
    files = {"src/pkg/mod.py": "", "src/pkg/__init__.py": "", "src/load.py": "import_module(f'pkg.{name}')"}
    assert new_module.Loaders(files, {}, lambda: ['{"on": ["mod"]}']).of("src/pkg/mod.py") == {"src/load.py"}
    assert new_module.Loaders(files, {}, lambda: ['{"on": ["model"]}']).of("src/pkg/mod.py") == set()


def test_a_scripts_own_main_check_names_no_module():
    files = {"src/pkg/__init__.py": "", "src/pkg/__main__.py": "from pkg import mod",
             "tests/test_x.py": 'if __name__ == "__main__":\n    run()'}
    assert _loaders("src/pkg/mod.py", files) == {"src/pkg/__main__.py"}


def test_a_package_or_a_top_level_module_loading_it_is_found_by_its_name_alone():
    files = {"src/pkg/__init__.py": "from pkg import mod", "tests/test_x.py": "import_module('pkg')"}
    assert _loaders("src/pkg/mod.py", files) == {"src/pkg/__init__.py", "tests/test_x.py"}
    files = {"src/pkg/__init__.py": "", "src/helper.py": "from pkg import mod", "tests/test_x.py": "import_module('helper')"}
    assert _loaders("src/pkg/mod.py", files) == {"src/helper.py", "tests/test_x.py"}
    files["tests/test_x.py"] = "for name in ['helper']:\n    import_module(name)"
    assert _loaders("src/pkg/mod.py", files) == {"src/helper.py", "tests/test_x.py"}
    files["tests/test_x.py"] = "assert run()['helper'] == 1"  # (a word)
    assert _loaders("src/pkg/mod.py", files) == {"src/helper.py"}


@pytest.mark.parametrize("text, reads", [
    ("for f in Path('src').rglob('*.py'): pass", True), ("glob('src/**/*.py')", True), ("os.walk('.')", True),
    ("Path().glob('**/*.py')", True), ("sorted(tmp_path.iterdir())", False), ("Path('docs').rglob('*.md')", False),
])
def test_what_reads_the_tree_from_where_the_tests_run(text, reads):
    got = new_module.Loaders({"src/pkg/mod.py": "", "tests/test_x.py": text}, {}).scanning("src/pkg/mod.py", lambda f: True)
    assert got == ({"tests/test_x.py"} if reads else set())
