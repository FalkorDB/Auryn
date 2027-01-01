"""A Python module new in the change, no coverage measured yet: whatever runs it must load it, by an
import or by its name. So it selects the tests running what imports it (directly or through other
new files) and the tests running the measured files beside it (a loader of its folder by name loads
them too), instead of every test above its folder (`by_folder`, every test when only the root holds
tests). Where that can't be told it keeps the folder fallback: a conftest, an `__init__.py`, a
`__main__.py`, a file in a folder with no `__init__.py` (it may shadow a top-level module), one named
as the standard library's, one another file names in a string, one whose import changes shared
state, one loaded as the tests start by a loader nothing imports."""

from __future__ import annotations

import textwrap

import pytest

from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

BASE = {
    "pkg/__init__.py": "",
    "pkg/core.py": "def add(a, b):\n    return a + b\n",
    "pkg/other.py": "def other():\n    return 7\n",
    "pkg/helpers/__init__.py": "",
    # loaded by name (an entry point): nothing imports it
    "pkg/stitch.py": "def stitch():\n    return 1\n",
    "pkg/plugins/__init__.py": textwrap.dedent("""\
        import importlib
        import pkgutil

        REGISTRY = {}


        def register(name):
            def deco(f):
                REGISTRY[name] = f
                return f
            return deco


        def load():
            for m in pkgutil.iter_modules(__path__):
                importlib.import_module(f"{__name__}.{m.name}")
            return REGISTRY
        """),
    "pkg/plugins/p1.py": "from pkg.plugins import register\n\n\n@register('p1')\ndef run(x):\n    return x + 1\n",
    "tests/test_core.py": "from pkg.core import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    "tests/test_other.py": "from pkg.other import other\n\n\ndef test_other():\n    assert other() == 7\n",
    "tests/test_stitch.py": "import importlib\n\n\ndef test_stitch():\n    assert importlib.import_module('pkg.stitch').stitch() == 1\n",
    "tests/test_plugins.py": "from pkg import plugins\n\n\ndef test_load():\n    assert plugins.load()\n",
}


def _line(text: str, needle: str) -> int:
    return next(i for i, ln in enumerate(text.split("\n"), 1) if needle in ln)


def _coverage(files: dict[str, str]) -> dict[str, dict[str, set[int]]]:
    """Each test's lines, as a recording at the base commit saw them."""
    p = files["pkg/plugins/__init__.py"]
    return {
        "tests/test_core.py::test_add": {"pkg/core.py": {2}, "tests/test_core.py": {5}},
        "tests/test_other.py::test_other": {"pkg/other.py": {2}, "tests/test_other.py": {5}},
        "tests/test_stitch.py::test_stitch": {"pkg/stitch.py": {2}, "tests/test_stitch.py": {5}},
        "tests/test_plugins.py::test_load": {"pkg/plugins/__init__.py": {_line(p, "for m in"), _line(p, "import_module(f")},
                                             "pkg/plugins/p1.py": {6}, "tests/test_plugins.py": {5}},
    }


def _select(graph, tmp_path, new_files: dict[str, str], edits: dict[str, str] | None = None, old_side: bool = True):
    """Ingest the head (base plus `new_files` and `edits`), record the base's coverage, and select for
    the change; `old_side` False: without the diff's old side, so no file is known to be new (the
    folder fallback, as before this rule)."""
    head = {**BASE, **(edits or {}), **new_files}
    root = tmp_path / "proj"
    for path, text in head.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, _coverage(BASE))
    changed = {p: [(1, len(t.split("\n")))] for p, t in new_files.items()}
    changed.update({p: [(1, len(t.split("\n")))] for p, t in (edits or {}).items()})
    return test_impact.select_tests(graph, changed, source_root=str(root), old_root=BASE.get if old_side else None)


NEW_MODULE = "def f(x):\n    return x\n"


def test_a_new_module_imported_by_a_file_loaded_by_name_selects_that_files_tests(graph, tmp_path):
    """Auryn's #1423: a new module imported only by a module an entry point loads, which no test file
    imports. Before: every test (the folder climb reached the root); now the tests running it -- its
    folder holding no measured module, nothing else."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert sorted(sel.tests) == ["tests/test_stitch.py::test_stitch"]
    assert "may load new pkg/helpers/celery.py (imports it)" in sel.tests["tests/test_stitch.py::test_stitch"]


def test_a_new_module_in_a_folder_something_loads_by_name_also_selects_what_runs_the_loader(graph, tmp_path):
    """Imported by stitch.py, but in a plugin folder its package iterates by name: the loader's tests
    run as well (they would load it), not the tests of other folders."""
    stitch = "from pkg.plugins import extra\n\n\ndef stitch():\n    return extra.f(1)\n"
    sel = _select(graph, tmp_path, {"pkg/plugins/extra.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert {"tests/test_stitch.py::test_stitch", "tests/test_plugins.py::test_load"} <= set(sel.tests)
    assert "tests/test_other.py::test_other" not in sel.tests


OWN_TEST = "from pkg.{0} import f\n\n\ndef test_new():\n    assert f(1) == 1\n"


def test_a_new_plugin_with_its_own_test_still_selects_what_runs_the_loader(graph, tmp_path):
    """The usual way to add one: its own test imports it, and test_load, which loads every plugin, may
    fail on it. Before: only its own test, which seemed to say all of what runs it."""
    sel = _select(graph, tmp_path, {"pkg/plugins/p2.py": NEW_MODULE, "tests/test_p2.py": OWN_TEST.format("plugins.p2")})
    assert sel.run_all == []
    assert sorted(sel.tests) == ["tests/test_p2.py::test_new", "tests/test_plugins.py::test_load"]


@pytest.mark.parametrize("plugin, test", [
    ("NAME = 'p2'\n", "from pkg.plugins.p2 import NAME\n\n\ndef test_new():\n    assert NAME\n"),
    ("from pkg.core import add\n\n\ndef f(x):\n    return add(x, 0)\n", "from pkg.plugins.p2 import f\n\n\ndef test_new():\n    assert f(1) == 1\n"),
], ids=["constants", "calls-measured-code"])
def test_a_new_plugin_of_any_kind_with_its_own_test_selects_the_loaders_tests(graph, tmp_path, plugin, test):
    sel = _select(graph, tmp_path, {"pkg/plugins/p2.py": plugin, "tests/test_p2.py": test})
    assert sel.run_all == []
    assert {"tests/test_p2.py::test_new", "tests/test_plugins.py::test_load"} <= set(sel.tests)


@pytest.mark.parametrize("path, module, more", [
    ("pkg/plugins/models.py", "plugins.models", ["tests/test_plugins.py::test_load"]), ("pkg/helpers/models.py", "helpers.models", [])])
def test_a_new_module_of_a_name_a_framework_loads_with_its_own_test_selects_the_loaders_tests(graph, tmp_path, path, module, more):
    sel = _select(graph, tmp_path, {path: NEW_MODULE, "tests/test_new.py": OWN_TEST.format(module)})
    assert sel.run_all == []
    assert sorted(sel.tests) == ["tests/test_new.py::test_new", *more]


def test_a_new_module_with_its_own_test_selects_what_already_tried_to_import_it(graph, tmp_path, monkeypatch):
    """`other()` imports it when it is there: it is now, and test_other runs another branch."""
    other = "def other():\n    try:\n        from pkg.helpers.extra import f\n    except ImportError:\n        return 7\n    return f(8)\n"
    monkeypatch.setitem(BASE, "pkg/other.py", other)
    sel = _select(graph, tmp_path, {"pkg/helpers/extra.py": NEW_MODULE, "tests/test_extra.py": OWN_TEST.format("helpers.extra")})
    assert sel.run_all == []
    assert sorted(sel.tests) == ["tests/test_extra.py::test_new", "tests/test_other.py::test_other"]


def test_a_new_module_with_its_own_test_that_nothing_else_loads_selects_that_test(graph, tmp_path):
    sel = _select(graph, tmp_path, {"pkg/helpers/extra.py": NEW_MODULE, "tests/test_extra.py": OWN_TEST.format("helpers.extra")})
    assert sel.run_all == []
    assert sorted(sel.tests) == ["tests/test_extra.py::test_new"]


def test_a_loader_building_names_under_its_folder_selects_its_tests(graph, tmp_path):
    """`import_module(f"pkg.helpers.{name}")` may load a new module there, whatever imports it."""
    loader = ("import importlib\n\n\ndef stitch(name='x'):\n"
              "    return importlib.import_module(f'pkg.helpers.{name}')\n")
    importer = "from pkg.helpers import celery\n\n\ndef other():\n    return 7 + celery.f(0)\n"
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE},
                  {"pkg/stitch.py": loader, "pkg/other.py": importer})
    assert sel.run_all == []
    assert {"tests/test_stitch.py::test_stitch", "tests/test_other.py::test_other"} <= set(sel.tests)


def test_an_import_the_graph_did_not_link_still_counts(graph, tmp_path):
    """A namespace package spread over two roots (`ns/` under each package's `src/`): the graph may
    not link `from ns.ev import celery` to the file, the spelled import still names its importer."""
    files = {
        "pkgs/core/src/ns/core/__init__.py": "",
        "pkgs/core/src/ns/core/base.py": "def base():\n    return 1\n",
        "pkgs/ev/src/ns/ev/__init__.py": "",
        "pkgs/ev/src/ns/ev/stitch.py": "from ns.ev import celery\n\n\ndef stitch():\n    return celery.f(1)\n",
        "pkgs/ev/src/ns/ev/celery.py": NEW_MODULE,
        "tests/test_stitch.py": "from ns.ev.stitch import stitch\n\n\ndef test_stitch():\n    assert stitch() == 1\n",
        "tests/test_base.py": "from ns.core.base import base\n\n\ndef test_base():\n    assert base() == 1\n",
    }
    root = tmp_path / "proj"
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {
        "tests/test_stitch.py::test_stitch": {"pkgs/ev/src/ns/ev/stitch.py": {1, 5}, "tests/test_stitch.py": {5}},
        "tests/test_base.py::test_base": {"pkgs/core/src/ns/core/base.py": {2}, "tests/test_base.py": {5}}})
    old = {p: t for p, t in files.items() if not p.endswith("celery.py")}
    old["pkgs/ev/src/ns/ev/stitch.py"] = "def stitch():\n    return 1\n"
    changed = {"pkgs/ev/src/ns/ev/celery.py": [(1, 2)], "pkgs/ev/src/ns/ev/stitch.py": [(1, 5)]}
    sel = test_impact.select_tests(graph, changed, source_root=str(root), old_root=old.get)
    assert sel.run_all == []
    assert "tests/test_stitch.py::test_stitch" in sel.tests
    assert "tests/test_base.py::test_base" not in sel.tests


def test_a_script_no_recording_measured_that_imports_it_is_run_only_by_what_names_it(graph, tmp_path, monkeypatch):
    """A benchmark script importing it, which no test runs: no reason for every test. A test naming
    the script (running it) is selected; a manifest naming it (an entry point) keeps the fallback."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    bench = "from pkg.helpers import celery\n\nprint(celery.f(2))\n"
    monkeypatch.setitem(BASE, "bench/run_it.py", "print(1)\n")  # (in the base, not in its coverage)
    new = {"pkg/helpers/celery.py": NEW_MODULE}
    sel = _select(graph, tmp_path, new, {"pkg/stitch.py": stitch, "bench/run_it.py": bench})
    assert sel.run_all == []
    assert sorted(sel.tests) == ["tests/test_stitch.py::test_stitch"]
    runs = "import runpy\n\n\ndef test_bench():\n    runpy.run_path('bench/run_it.py')\n"
    monkeypatch.setitem(BASE, "tests/test_bench.py", runs)
    sel = _select(graph, tmp_path, new, {"pkg/stitch.py": stitch, "bench/run_it.py": bench})
    assert sel.run_all == []
    assert "tests/test_bench.py::test_bench" in sel.tests
    del BASE["tests/test_bench.py"]
    (tmp_path / "proj" / "tests" / "test_bench.py").unlink()
    # a shell script no recording measured running it: as it, by what names that (nothing, here)
    monkeypatch.setitem(BASE, "bench/run.sh", "python bench/run_it.py\n")
    sel = _select(graph, tmp_path, new, {"pkg/stitch.py": stitch, "bench/run_it.py": bench})
    assert sel.run_all == []
    # measured code naming it by its dotted module: who runs it isn't known
    monkeypatch.setitem(BASE, "pkg/other.py", "MOD = 'bench.run_it'\n\n\ndef other():\n    return 7\n")
    sel = _select(graph, tmp_path, new, {"pkg/stitch.py": stitch, "bench/run_it.py": bench})
    assert sel.run_all
    BASE["pkg/other.py"] = "def other():\n    return 7\n"  # (as it was)
    monkeypatch.setitem(BASE, "pyproject.toml", "[project.scripts]\nrun-it = 'bench.run_it:main'\n")
    sel = _select(graph, tmp_path, new, {"pkg/stitch.py": stitch, "bench/run_it.py": bench})
    assert sel.run_all


def test_without_the_old_side_the_folder_fallback_stays(graph, tmp_path):
    stitch = "from pkg import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    sel = _select(graph, tmp_path, {"pkg/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch}, old_side=False)
    assert sel.run_all


def test_a_test_naming_the_new_module_in_a_string_adds_its_own_tests(graph, tmp_path, monkeypatch):
    """`monkeypatch.setattr("pkg.helpers.celery.f", ...)` in a test loads it for that test alone."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    patching = ("def test_other(monkeypatch):\n    monkeypatch.setattr('pkg.helpers.celery.f', len)\n"
                "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", patching)  # (unchanged: only the new rule can pick it)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE},
                  {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert any(w.startswith("may load new") for w in sel.tests["tests/test_other.py::test_other"])


def test_a_new_plugin_discovered_by_pkgutil_selects_the_tests_running_its_folder(graph, tmp_path):
    plugin = "from pkg.plugins import register\n\n\n@register('p2')\ndef run(x):\n    return x + 2\n"
    sel = _select(graph, tmp_path, {"pkg/plugins/p2.py": plugin})
    assert sel.run_all == []
    assert "tests/test_plugins.py::test_load" in sel.tests
    assert "tests/test_other.py::test_other" not in sel.tests


def test_a_new_module_registering_as_it_loads_selects_the_users_of_what_it_calls(graph, tmp_path):
    """Imported by stitch.py, it registers a plugin as it loads: the tests using the registry run too."""
    mod = "from pkg.plugins import register\n\n\n@register('extra')\ndef f(x):\n    return x\n"
    stitch = "from pkg import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    sel = _select(graph, tmp_path, {"pkg/celery.py": mod}, {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert {"tests/test_stitch.py::test_stitch", "tests/test_plugins.py::test_load"} <= set(sel.tests)


@pytest.mark.parametrize("path, text, edits", [
    ("pkg/conftest.py", "import pytest\n", None),
    ("pkg/sub/__init__.py", "X = 1\n", None),
    ("pkg/__main__.py", "from pkg.core import add\nprint(add(1, 2))\n", None),
    ("scripts/jsonx.py", NEW_MODULE, None),  # a folder with no __init__.py: it may be on sys.path
    ("pkg/json.py", NEW_MODULE, None),  # named as the standard library's
    ("pkg/models.py", NEW_MODULE, None),  # a module a framework discovers in each app
    ("pkg/migrations/0002_x.py", NEW_MODULE, None),
    ("pkg/side.py", "import sys\n\nsys.path.insert(0, 'x')\n", {"pkg/stitch.py": "from pkg import side  # noqa\n\n\ndef stitch():\n    return 1\n"}),
    ("pkg/named.py", NEW_MODULE, {"pkg/other.py": "MODS = ['pkg.named']\n\n\ndef other():\n    return 7\n"}),  # (by code)
])
def test_what_a_new_file_can_be_loaded_by_otherwise_keeps_the_folder_fallback(graph, tmp_path, path, text, edits):
    """Each of these selects what it did before the rule: the selection without the diff's old side."""
    got = _select(graph, tmp_path, {path: text}, edits)
    rec = test_impact.select_tests  # (same graph, now without the old side)
    changed = {p: [(1, len(t.split("\n")))] for p, t in {path: text, **(edits or {})}.items()}
    before = rec(graph, changed, source_root=str(tmp_path / "proj"))
    assert (sorted(got.tests), got.run_all) == (sorted(before.tests), before.run_all), path
    assert not any(w.startswith("may load new") for ws in got.tests.values() for w in ws)


def test_a_new_top_level_module_named_as_an_outside_one_runs_every_test(graph, tmp_path):
    """`json.py` at the root, or in a folder pytest puts on the import path, shadows the standard
    library's for whatever imports it -- pytest itself included."""
    sel = _select(graph, tmp_path, {"json.py": NEW_MODULE})
    assert "json.py (a new module named as the standard library's json, which it may shadow)" in sel.run_all
    assert test_impact._shadowed_module(graph, "pkg/json.py", str(tmp_path / "proj"), BASE.get) is None  # (a package's own)


def test_an_empty_init_added_or_deleted_is_a_change():
    """It makes its folder a package, or no longer: a diff with no hunk for it still changes it."""
    added = "diff --git a/tests/__init__.py b/tests/__init__.py\nnew file mode 100644\nindex 0000000..e69de29\n"
    gone = "diff --git a/tests/__init__.py b/tests/__init__.py\ndeleted file mode 100644\nindex e69de29..0000000\n"
    assert test_impact.code_changes(added, lambda p: None, lambda p: "") == {"tests/__init__.py": [(1, 1)]}
    assert "tests/__init__.py" in test_impact.code_changes(gone, lambda p: "", lambda p: None)
    other = "diff --git a/a.txt b/a.txt\nnew file mode 100644\nindex 0000000..e69de29\n"
    assert test_impact.code_changes(other, lambda p: None, lambda p: "") == {}


def test_import_effects():
    e = test_impact._import_effects
    assert e("import re\nimport logging\nX = re.compile('a')\nlog = logging.getLogger(__name__)\n"
             "from dataclasses import dataclass\n\n\n@dataclass\nclass P:\n    x: int = 0\n") == "none"
    assert e("raise RuntimeError('not yet')\n") == "none"  # (fails its loader, whose tests see it)
    assert e("from pkg.plugins import register\n\n\n@register('x')\ndef f():\n    pass\n") == "calls"
    assert e("from pkg.base import Base\n\n\nclass P(Base):\n    pass\n") == "calls"  # (__init_subclass__)
    assert e("import sys\nsys.path.insert(0, 'x')\n") == "global"
    assert e("import os\nos.environ['X'] = '1'\n") == "global"
    assert e("REG = {}\nREG['a'] = 1\n") == "global"
    assert e("import warnings\nwarnings.filterwarnings('ignore')\n") == "global"
    assert e("for i in range(3):\n    pass\n") == "global"
    # a class of its own that runs only generated code, built as it loads: nothing of the project's
    plain = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Tool:\n    name: str\n\n\n"
    assert e(plain + "TOOLS = (Tool('go'), Tool('rust'))\n") == "none"
    assert e(plain.replace("    name: str", "    name: str\n\n    def __post_init__(self):\n        register(self)")
             + "TOOLS = (Tool('go'),)\n") == "global"  # (its constructor runs now: a call for what it does)
    assert e("from pkg.base import Base\n\n\nclass Tool(Base):\n    pass\n\n\nT = Tool()\n") == "calls"
    # what review found: process state through the standard library, bare decorators, `+=` on an
    # imported object, an imported name shadowing a builtin, a function of its own run as it loads
    assert e("import os\nOLD = os.umask(0)\n") == "global"
    assert e("import signal\nP = signal.signal(signal.SIGINT, print)\n") == "global"
    assert e("import sys\nWIN = sys.platform.startswith('win')\n") == "none"
    assert e("from pkg import register\n\n\n@register\ndef f():\n    pass\n") == "calls"
    assert e("from pkg import register\n\n\n@register\nclass C:\n    pass\n") == "calls"
    assert e("from pkg.registry import HANDLERS\nHANDLERS += [1]\n") == "global"
    assert e("from pkg import register as list\nV = list()\n") == "calls"
    assert e("import os\n\n\ndef init():\n    os.environ['X'] = '1'\n    return 1\n\n\nV = init()\n") == "global"
    assert e("import re\n\n\ndef build():\n    return re.compile('a')\n\n\nT = build()\n") == "none"
    # a class of its own built as it loads: what its constructor does
    assert e("import os\n\n\nclass C:\n    def __init__(self):\n        os.environ['X'] = '1'\n\n\nV = C()\n") == "global"
    assert e("import re\n\n\nclass C:\n    def __init__(self, p):\n        self.r = re.compile(p)\n\n\nV = C('a')\n") == "calls"


def test_a_c_quoted_empty_init_is_a_change_too():
    path = "caf\u00e9/__init__.py"
    quoted = '"a/caf\\303\\251/__init__.py" "b/caf\\303\\251/__init__.py"'
    added = f"diff --git {quoted}\nnew file mode 100644\nindex 0000000..e69de29\n"
    assert test_impact.code_changes(added, lambda p: None, lambda p: "") == {path: [(1, 1)]}


def test_a_test_discovering_the_folder_adds_its_own_tests(graph, tmp_path, monkeypatch):
    """A test iterating `pkg.helpers.__path__` imports a new module there, though nothing names it."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    finder = ("import importlib\nimport pkgutil\n\nimport pkg.helpers\n\n\ndef test_other():\n"
              "    for m in pkgutil.iter_modules(pkg.helpers.__path__):\n"
              "        importlib.import_module('pkg.helpers.' + m.name)\n"
              "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", finder)  # (unchanged: only the new rule can pick it)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE},
                  {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert any(w.startswith("may load new") for w in sel.tests["tests/test_other.py::test_other"])


def test_a_dotted_name_qualified_further_up_still_names_it(graph, tmp_path, monkeypatch):
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    patching = ("def test_other(monkeypatch):\n    monkeypatch.setattr('pkg.helpers.celery.f', len)\n"
                "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", patching.replace("'pkg.helpers", "'top.pkg.helpers"))  # (unchanged: only the new rule can pick it)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE},
                  {"pkg/stitch.py": stitch})
    assert any(w.startswith("may load new") for w in sel.tests["tests/test_other.py::test_other"])


def test_a_test_discovering_the_folder_through_an_alias_adds_its_own_tests(graph, tmp_path, monkeypatch):
    """`from pkg import helpers as h`, then `h.__path__` and `h.__name__`: still the folder's loader."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    finder = ("import importlib\nimport pkgutil\n\nfrom pkg import helpers as h\n\n\ndef test_other():\n"
              "    for m in pkgutil.iter_modules(h.__path__):\n"
              "        importlib.import_module(f'{h.__name__}.{m.name}')\n"
              "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", finder)  # (unchanged: only the new rule can pick it)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE},
                  {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert any(w.startswith("may load new") for w in sel.tests["tests/test_other.py::test_other"])


def test_a_loader_going_down_from_a_package_further_up_adds_its_tests(graph, tmp_path, monkeypatch):
    """`walk_packages(helpers.__path__)` imports every module below `pkg/helpers/`, its subpackages' too."""
    stitch = "from pkg.helpers.inner import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    walker = ("import importlib\nimport pkgutil\n\nfrom pkg import helpers\n\n\ndef test_other():\n"
              "    for m in pkgutil.walk_packages(helpers.__path__, 'pkg.helpers' + '.'):\n"
              "        importlib.import_module(m.name)\n"
              "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", walker)
    monkeypatch.setitem(BASE, "pkg/helpers/inner/__init__.py", "")
    sel = _select(graph, tmp_path, {"pkg/helpers/inner/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert any(w.startswith("may load new") for w in sel.tests["tests/test_other.py::test_other"])


def test_import_effects_review_round_three():
    e = test_impact._import_effects
    assert e("import gettext\nD = gettext.textdomain('x')\n") == "global"  # (a standard-library call not known to only compute)
    assert e("import threading\nL = threading.Lock()\n") == "global"
    assert e("import os\nP = os.path.join('a', 'b')\nE = os.environ.get('X')\n") == "none"
    assert e("import atexit\n\n\n@atexit.register\ndef bye():\n    pass\n") == "global"
    # a name of its own bound twice: not that function's body
    assert e("from pkg.plugins import register\n\n\ndef dec(name):\n    return name\n\n\ndec = register\n\n\n"
             "@dec('feature')\ndef f(x):\n    return x\n") == "calls"
    assert e("from pkg import handler\nX = list(map(handler, [1]))\n") == "calls"  # (a project callback)
    assert e("class T:\n    @staticmethod\n    def reg():\n        return 1\n\n\nX = T.reg()\n") == "none"  # (its body: nothing)
    # building one runs its constructors, not `__call__`; a callee's `self` is another object
    assert e("import os\n\n\nclass C:\n    def __call__(self):\n        os.environ['X'] = '1'\n\n\nV = C()\n") == "calls"
    assert e("import sys\n\n\ndef configure(self):\n    self.dont_write_bytecode = True\n    return 1\n\n\n"
             "class C:\n    def __init__(self):\n        self.value = configure(sys)\n\n\nV = C()\n") == "global"


def test_import_effects_review_round_four():
    e = test_impact._import_effects
    assert e("from pkg import r\nX = list(map(r.register, [1]))\n") == "calls"
    cb = "import os\n\n\ndef cb(x):\n    os.environ['X'] = '1'\n    return x\n\n\n"
    assert e(cb + "X = list(map(cb, [1]))\n") == "global"  # (a callback of its own: its body)
    assert e(cb.replace("def cb(x):", "def deco(x):") + "@deco\ndef g():\n    pass\n") == "global"
    assert e("from pathlib import Path\nN = Path('shared.txt').write_text('head')\n") == "global"
    assert e("from pathlib import Path\nHERE = Path(__file__).parent\n") == "none"
    # a local of another function's of the same name doesn't hide the module's function
    assert e("import os\n\n\ndef initialize():\n    os.environ['X'] = '1'\n    return 1\n\n\n"
             "def helper():\n    initialize = 0\n    return initialize\n\n\nVALUE = initialize()\n") == "global"
    assert e("import os\n\n\nclass C:\n    def __setattr__(self, name, value):\n        os.environ['X'] = '1'\n\n"
             "    def __init__(self):\n        self.value = 1\n\n\nVALUE = C()\n") == "global"
    assert e("import os\n\n\nclass R:\n    @staticmethod\n    def add(x):\n        os.environ['X'] = x\n\n\n"
             "V = R.add('2')\n") == "global"
    assert e("from os import getenv\nX = getenv('HOME')\n") == "none"
    # ...not one a plain class of its own only stores (its generated `__init__` calls nothing)
    assert e("from dataclasses import dataclass\n" + cb + "@dataclass(frozen=True)\nclass T:\n    f: object\n\n\nX = T(cb)\n") == "none"


def test_import_effects_review_round_five():
    e = test_impact._import_effects
    # every def of a method's name is read (an overload's stub comes first)
    assert e("from typing import overload\nfrom pkg import activate\n\n\nclass R:\n    @overload\n    @staticmethod\n"
             "    def load(x: int) -> int: ...\n\n    @staticmethod\n    def load(x):\n        return activate(x)\n\n\n"
             "V = R.load(1)\n") == "calls"
    # a parameter shadowing a builtin is the function's own name
    assert e("from pkg.registry import activate\n\n\nclass R:\n    @staticmethod\n    def load(list=activate):\n"
             "        return list()\n\n\nVALUE = R.load()\n") == "calls"
    # a local decorator's wrapper runs in place of what it wraps
    wrapper = "def wrapper(f):\n    def wrapped():\n        {}\n        return f()\n    return wrapped\n\n\n@wrapper\ndef initialize():\n    return 1\n\n\nVALUE = initialize()\n"
    assert e("import os\n\n\n" + wrapper.format("os.environ['X'] = '1'")) == "global"
    assert e("from pkg import activate\n\n\n" + wrapper.format("activate()")) != "none"
    # a method name bound by an import in the class body; a parameter shadowing a module function
    assert e("class R:\n    def load(x):\n        return 1\n\n    from pkg import activate as load\n\n\nVALUE = R.load(1)\n") == "calls"
    assert e("from pkg.registry import activate\n\n\ndef compute():\n    return 1\n\n\nclass R:\n    @staticmethod\n"
             "    def load(compute=activate):\n        return compute()\n\n\nVALUE = R.load()\n") == "calls"

def test_a_loader_naming_the_package_it_imports_relative_to_adds_its_tests(graph, tmp_path, monkeypatch):
    """`import_module(f".{name}", "pkg.helpers")` enumerates nothing, but loads any module there."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    loader = ("import importlib\n\n\ndef test_other():\n    for name in ['celery']:\n"
              "        importlib.import_module(f'.{name}', 'pkg.helpers')\n"
              "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", loader)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert sel.run_all == []
    assert any(w.startswith("may load new") for w in sel.tests["tests/test_other.py::test_other"])


def test_a_root_test_going_down_from_its_own_folder_adds_its_tests(graph, tmp_path, monkeypatch):
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    walker = ("import runpy\nfrom pathlib import Path\n\n\ndef test_all():\n"
              "    for f in Path(__file__).parent.rglob('celery.py'):\n        runpy.run_path(str(f))\n")
    monkeypatch.setitem(BASE, "test_root.py", walker)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert any(w.startswith("may load new") for w in sel.tests.get("test_root.py::test_all", ())), sel.tests



def test_a_test_going_down_from_the_working_directory_adds_its_tests(graph, tmp_path, monkeypatch):
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    scan = ("import runpy\nfrom pathlib import Path\n\n\ndef test_other():\n"
            "    for f in Path.cwd().rglob('celery.py'):\n        runpy.run_path(str(f))\n"
            "    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", scan)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert any(w.startswith("may load new") for w in sel.tests.get("tests/test_other.py::test_other", ())), sel.tests


def test_a_name_built_on_an_aliased_package_is_its_loader(graph, tmp_path, monkeypatch):
    """`from pkg import helpers as h`, then `import_module(f"{h.__name__}.{n}")`: no folder listed, a module of it loaded."""
    stitch = "from pkg.helpers import celery\n\n\ndef stitch():\n    return celery.f(1)\n"
    loader = ("import importlib\n\nfrom pkg import helpers as h\n\n\ndef test_other():\n    for n in ['celery']:\n"
              "        importlib.import_module(f'{h.__name__}.{n}')\n    from pkg.other import other\n    assert other() == 7\n")
    monkeypatch.setitem(BASE, "tests/test_other.py", loader)
    sel = _select(graph, tmp_path, {"pkg/helpers/celery.py": NEW_MODULE}, {"pkg/stitch.py": stitch})
    assert any(w.startswith("may load new") for w in sel.tests.get("tests/test_other.py::test_other", ())), sel.tests
