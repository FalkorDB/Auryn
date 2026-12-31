"""A Python file new in the change runs the tests that ran code which may load it (`select_loaders`):
unchanged code naming it, or loading modules by a listing or a computed name. Whether a test imports the
new file says nothing about those (they were missed when one did, and every test ran when none did).
Real pytest recordings of a small project."""

from __future__ import annotations

import json
import sys

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {
    "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
    "src/pkg/__init__.py": "",
    "src/pkg/kit/__init__.py": "",
    "src/pkg/kit/first.py": "def one():\n    return 1\n",
    "src/pkg/user.py": "from pkg.kit import first\n\n\ndef use():\n    return first.one()\n",
    "tests/test_user.py": "from pkg import user\n\n\ndef test_use():\n    assert user.use() == 1\n",
    "tests/test_other.py": "def test_other():\n    assert True\n",
    "tests/test_old.py": "from pkg.old import load\n\n\ndef test_old():\n    assert load() is not None\n",
}
NEW = "src/pkg/kit/extra.py"
EXTRA = "def more():\n    return 2\n"
IMPORTS = {  # the new file's own test
    "from-package": "from pkg.kit import extra\n\n\ndef test_new():\n    assert extra.more() == 2\n",
    "from-module": "from pkg.kit.extra import more\n\n\ndef test_new():\n    assert more() == 2\n",
}
OLD, OWN, USE = "tests/test_old.py::test_old", "tests/test_new.py::test_new", "tests/test_user.py::test_use"


def _write(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


@pytest.fixture
def select(graph, tmp_path, monkeypatch):
    """The selection for `change` (new texts of files; None deletes) to FILES and `more`, recorded."""
    def run(change, more):
        pytest.importorskip("pytest_cov")
        root = tmp_path / "proj"
        _write(root, {**FILES, "src/pkg/old.py": "def load():\n    return 0\n", **more})
        repo = git.Repo.init(str(root), initial_branch="main")
        who = git.Actor("T", "t@example.com")

        def commit():
            repo.git.add(A=True)
            sha = repo.index.commit("c", author=who, committer=who).hexsha
            ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off",
                                     cache_root=tmp_path / "cache")
            return sha
        base = commit()
        out = test_collect.Collected()
        test_collect._pytest(str(root), test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable,
                                                            jobs=1), out, False, lambda m: None)
        assert not out.errors and not out.failed, (out.errors, out.failed)
        test_impact.mark_tests(graph, out.listed, str(root))
        test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                    unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
        for rel in [r for r, text in change.items() if text is None]:
            (root / rel).unlink()
        _write(root, {r: t for r, t in change.items() if t is not None})
        head = commit()
        monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        assert res.exit_code in (0, 3), res.output
        return json.loads(res.stdout)
    return run


LOADERS = {
    "optional-import": "def load():\n    try:\n        from pkg.kit import extra\n    except ImportError:\n        return 0\n"
                       "    return extra.more()\n",
    "by-name": "import importlib.util\n\n\ndef load():\n    return importlib.util.find_spec('pkg.kit.extra') is None\n",
    "computed-name": "import importlib\n\n\ndef load(name='first'):\n    return importlib.import_module(f'pkg.kit.{name}')\n",
    "pkgutil": "from pkgutil import iter_modules as listing\n\nfrom pkg import kit\n\n\ndef load():\n"
               "    return len(list(listing(kit.__path__)))\n",
    "fromlist": "def load(names=('first',)):\n    return __import__('pkg.kit', fromlist=names)\n",
    "shell-ls-files": "import subprocess\n\n\ndef load():\n    return subprocess.run(\"git ls-files '*.py'\", shell=True)\n",
    "glob": "from pathlib import Path\n\n\ndef load():\n    return len(list(Path(__file__).parent.rglob('*.py')))\n",
}


@pytest.mark.parametrize("own", IMPORTS)
@pytest.mark.parametrize("loader", LOADERS)
def test_a_test_that_ran_code_which_may_load_the_new_file_runs(select, loader, own):
    sel = select({NEW: EXTRA, "tests/test_new.py": IMPORTS[own]}, {"src/pkg/old.py": LOADERS[loader]})
    assert not sel["run_all"] and set(sel["tests"]) == {OLD, OWN}
    assert not any("old" in f for f in sel["changed"])  # (unchanged code: not reported as changed)


@pytest.mark.parametrize("own", IMPORTS)
def test_an_unrelated_new_module_runs_its_own_tests(select, own):
    sel = select({NEW: EXTRA, "tests/test_new.py": IMPORTS[own]}, {})
    assert not sel["run_all"] and set(sel["tests"]) == {OWN}


@pytest.mark.parametrize("imports", ["extra, first", "(\n    first,\n    extra,\n)"], ids=["one-line", "on-a-later-line"])
def test_changed_code_importing_it_runs_its_own_tests(select, imports):
    use = f"from pkg.kit import {imports}\n\n\ndef use():\n    return first.one() + extra.more() - 2\n"
    was = FILES["src/pkg/user.py"].replace("import first", "import (\n    first,\n)") if "(" in imports else FILES["src/pkg/user.py"]
    sel = select({NEW: EXTRA, "src/pkg/user.py": use}, {"src/pkg/user.py": was})
    assert not sel["run_all"] and set(sel["tests"]) == {USE}


def test_changing_where_a_name_is_imported_from_runs_its_own_tests(select):
    use = "from pkg.{} import (\n    one,\n)\n\n\ndef use():\n    return one()\n"
    sel = select({NEW: "def one():\n    return 1\n", "src/pkg/user.py": use.format("kit.extra")}, {"src/pkg/user.py": use.format("kit.first")})
    assert not sel["run_all"] and set(sel["tests"]) == {USE}


def test_the_order_of_new_files_decides_nothing(select):
    more = {"src/pkg/old.py": "import importlib.util\n\n\ndef load():\n    return importlib.util.find_spec('pkg.kit.ex' 'tra') is None\n"}
    sel = select({NEW: EXTRA, "src/pkg/kit/alpha.py": EXTRA, "tests/test_new.py": IMPORTS["from-module"],
                  "tests/test_new2.py": IMPORTS["from-module"].replace("extra", "alpha")}, more)
    assert not sel["run_all"] and OLD in sel["tests"]


def test_a_test_listing_the_source_runs_and_the_others_of_its_file_do_not(select):
    listing = ("from pathlib import Path\n\n\ndef test_old():\n    assert list(Path('src').glob('**/*.py'))\n\n\n"
               "def test_json():\n    assert not list(Path('src').glob('**/*.json'))\n")
    sel = select({NEW: EXTRA, "tests/test_new.py": IMPORTS["from-package"]}, {"tests/test_old.py": listing})
    assert not sel["run_all"] and set(sel["tests"]) == {OLD, OWN}


@pytest.mark.parametrize("more", [
    {"src/pkg/old.py": "import pkgutil\n\nfrom pkg import kit\n\nNAMES = [m.name for m in pkgutil.iter_modules(kit.__path__)]\n"
                       "\n\ndef load():\n    return NAMES\n"},
    {"src/pkg/old.py": "try:\n    from pkg.kit import extra\nexcept ImportError:\n    extra = None\n\n\ndef load():\n    return 0\n"},
    {"tests/conftest.py": "import os\n\nimport pytest\n\n\n@pytest.fixture\ndef names():\n    return os.listdir('src/pkg/kit')\n"},
    {"plugins.toml": 'load = ["pkg.kit.extra"]\n'},
], ids=["listed-at-load", "optional-at-load", "conftest", "config"])
def test_every_test_runs_when_what_may_load_it_belongs_to_no_test(select, more):
    sel = select({NEW: EXTRA, "tests/test_new.py": IMPORTS["from-module"]}, more)
    assert any(NEW in r and "may load it" in r for r in sel["run_all"]), sel["run_all"]


@pytest.mark.parametrize("used", [False, True], ids=["run-by-no-test", "run-by-a-test"])
@pytest.mark.parametrize("text", ["return 'extra'", "from vendor import extra", "from . import extra"],
                         ids=["string", "import", "relative-import"])
def test_a_word_that_is_only_its_name_does_not_account_for_it(select, text, used):
    # (a framework may load it by its place: as if nothing named it)
    more = {"src/pkg/old.py": f"def load():\n    return 0\n\n\ndef mode(on=False):\n    if on:\n        {text}\n    return 0\n"}
    if used:
        more["tests/test_old.py"] = "from pkg.old import mode\n\n\ndef test_old():\n    assert mode() == 0\n"
    assert select({NEW: EXTRA}, more)["run_all"]


def test_code_no_test_runs_does_not_account_for_it(select):
    more = {"src/pkg/old.py": "def load():\n    return 0\n\n\ndef more():\n    from pkg.kit import extra\n    return extra\n"}
    assert select({NEW: EXTRA}, more)["run_all"]


def test_an_uncalled_helper_beside_a_new_test_does_not_account_for_it(select):
    was = FILES["tests/test_old.py"] + "\n\ndef helper():\n    from pkg.kit import extra\n    return extra\n"
    sel = select({NEW: EXTRA, "tests/test_old.py": was + "\n\ndef test_more():\n    assert True\n"}, {"tests/test_old.py": was})
    assert sel["run_all"]


def test_an_edited_uncalled_helper_of_a_test_module_does_not_account_for_it(select):
    was = FILES["tests/test_old.py"] + "\n\ndef helper():\n    from pkg.kit import first as f\n    return f\n"
    assert select({NEW: EXTRA, "tests/test_old.py": was.replace("import first", "import extra")}, {"tests/test_old.py": was})["run_all"]


def test_a_new_test_importing_it_in_its_body_accounts_for_it(select):
    own = "def test_new():\n    from pkg.kit import extra\n    assert extra.more() == 2\n"
    sel = select({NEW: EXTRA, "tests/test_new.py": own}, {})
    assert not sel["run_all"] and set(sel["tests"]) == {OWN}


def test_a_loader_a_test_module_runs_as_it_loads_runs_its_importers(select):
    helper = ("import pkgutil\n\nfrom pkg import kit\n\n\ndef names():\n    return [m.name for m in pkgutil.iter_modules(kit.__path__)]\n"
              "\n\nNAMES = names()\n\n\ndef test_old():\n    assert NAMES\n")
    more = {"tests/test_old.py": helper, "tests/__init__.py": "",
            "tests/test_other.py": "from tests.test_old import NAMES\n\n\ndef test_other():\n    assert len(NAMES) == 1\n"}
    sel = select({NEW: EXTRA, "tests/test_new.py": IMPORTS["from-module"]}, more)
    assert sel["run_all"] or {OLD, "tests/test_other.py::test_other", OWN} <= set(sel["tests"]), sel["tests"]


@pytest.mark.parametrize("change", [
    {NEW: EXTRA},  # nothing names it: a framework may load it by its place
    {"src/pkg/more/__init__.py": EXTRA, "tests/test_new.py": "from pkg import more\n\n\ndef test_new():\n    assert more.more()\n"},
], ids=["named-by-nothing", "package-init"])
def test_every_test_runs_for_a_file_the_rule_is_not_for(select, change):
    assert select(change, {})["run_all"]


def test_a_file_moved_with_edits_runs_them_too(select):
    text = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(20))
    sel = select({NEW: text + EXTRA, "src/pkg/kit/long.py": None, "tests/test_new.py": IMPORTS["from-module"]},
                 {"src/pkg/kit/long.py": text, "src/pkg/old.py": LOADERS["optional-import"]})
    assert sel["run_all"] or OLD in sel["tests"]


@pytest.mark.parametrize("text, sites", [
    ("import glob\nglob.glob('*.json')\nglob.glob(p)", [3]), ("import ast\nast.walk(t)\nos.walk(t)", [3]),
    ("import_module('x')\n__import__(n)", [2]), ("from importlib import import_module\nmap(import_module, names)", [2]),
    ("pkgutil.resolve_name(n)\nos.fwalk(p)\npkgutil.resolve_name('x')", [1, 2]), ("X = {importlib.import_module, 'glob'}", [1]),
    ("import ast\nPath('src').rglob('*.py')\nimportlib.util.find_spec(n)\nast.walk(t)", [2, 3]),
    ("import ast as syntax\nsyntax.walk(t)", []), ("from glob import *\nglob(p)", [2]), ("X = {'glob', 'ls-files'}", []),
    ("from ast import walk as w\nw(t)", []), ("from importlib import import_module as load\nload('x')\nload(n)", [3]),
    ("__import__('x')\n__import__('x', fromlist=n)\n__import__('x', g, l, n)\n__import__('x', **k)", [2, 3, 4]),
    ("a = \"git ls-files '*.py'\"\nb = 'tools-files'", [1]),
    ("def walk(t):\n    walk(t)\nx = ['ls-files']", [3]), ("Path('a').rglob('*')\nPath('a').glob('*.p*')", [1, 2]),
])
def test_what_loads_or_lists_files_by_a_computed_name(text, sites):
    assert sorted(lines[0] for lines, _, names in test_impact._load_sites(text) if not names) == sites


@pytest.mark.parametrize("text, named", [
    ("pkg.kit.extra", True), ("kit.extra:more", True), ("python -m pkg.kit.extra", True), ("src/pkg/kit/extra.py", True),
    ("extra.py", True), ("./extra", True), ("extra", False), ("other.extra", False), ("an extra word", False),
])
def test_what_names_a_module(text, named):
    assert test_impact._names_module(text, NEW) is named


@pytest.mark.parametrize("text, names", [
    ("from . import extra", {"src/pkg/kit", "src/pkg/kit/extra"}), ("from ..kit.extra import more", {"src/pkg/kit.extra", "src/pkg/kit.extra.more"}),
    ("from pkg.kit import extra", {"pkg.kit", "pkg.kit.extra"}),
])
def test_an_import_is_read_from_its_files_folder(text, names):
    (_, _, got), = test_impact._load_sites(text, "src/pkg/kit/first.py")
    assert set(got) == names and any(test_impact._names_module(n, NEW) for n in got)


def test_auryns_own_code_does_not_make_every_new_file_run_every_test():
    source = test_impact.__file__
    with open(source, encoding="utf-8") as f:
        assert not [ln for ln, at, names in test_impact._load_sites(f.read()) if not at and not names]


def test_a_file_that_does_not_parse_can_not_be_read():
    assert test_impact._load_sites("def (") is None
