"""A test class whose tests are its methods, recorded one by one (`file::Class::test`, the class not
itself a test; #1399): an edit to its setup or teardown (`setup_class`, `setup_method`,
`teardown_class`, `setUp`) or to a helper method selects the tests of that class and of the classes
extending it -- not every test above its folder. A method something outside the class calls keeps
the selection it had too. Recorded as FalkorDB's flow tests are: the coverage is the server's, so
no line of a test file is measured."""

from __future__ import annotations

import json
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {
    "lib.py": "def work(x):\n    return x + 1\n",
    "tests/__init__.py": "",
    "tests/flow/__init__.py": "",
    "tests/flow/base.py": textwrap.dedent("""\
        class FlowBase:
            @classmethod
            def setup_class(cls):
                cls.conn = 1

            def tidy(self):
                return 0
        """),
    "tests/flow/test_x.py": textwrap.dedent("""\
        from tests.flow.base import FlowBase

        # setup_class and helper below are TestX's own (a comment naming them calls nothing)


        class TestX(FlowBase):
            @classmethod
            def setup_class(cls):
                cls.graph = "g"

            def setup_method(self):
                self.n = 1

            @classmethod
            def teardown_class(cls):
                cls.graph = None

            def helper(self):
                return 2

            def shared(self):
                return 3

            def test_a(self):
                assert self.helper() == 2

            def test_b(self):
                assert self.n == 1

            def test_unrecorded(self):
                assert True
        """),
    "tests/flow/test_y.py": textwrap.dedent("""\
        from tests.flow.test_x import TestX


        class TestY(TestX):
            def setup_method(self):
                self.n = 1

            def test_c(self):
                assert self.n
        """),
    "tests/flow/test_z.py": textwrap.dedent("""\
        class TestZ:
            def setup_method(self):
                self.z = 1

            def test_z(self):
                assert True


        def util():
            return 1
        """),
    # a module function of its file calls TestV.shared from outside the class; nothing imports it
    "tests/flow/test_v.py": textwrap.dedent("""\
        class TestV:
            @staticmethod
            def shared():
                return 3

            @staticmethod
            def bridge():
                return TestV.shared()

            def test_v(self):
                assert True


        def use():
            return TestV.shared()


        def wrap():
            return TestV.bridge()
        """),
    # a helper module (no test of its own) calling a method of TestX from outside the class
    "tests/flow/tools.py": textwrap.dedent("""\
        from tests.flow.test_x import TestX


        def use():
            return TestX().shared()
        """),
}

X, Y = "tests/flow/test_x.py::TestX::", "tests/flow/test_y.py::TestY::"
TESTS = [X + "test_a", X + "test_b", Y + "test_a", Y + "test_b", Y + "test_c", "tests/flow/test_z.py::TestZ::test_z",
         "tests/flow/test_v.py::TestV::test_v"]
# with the tests no recording marked (test_unrecorded: skipped there), by name
CLASS_X = {X + "test_a", X + "test_b", Y + "test_a", Y + "test_b", Y + "test_c", X + "test_unrecorded",
           Y + "test_unrecorded"}


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


@pytest.fixture
def project(graph, tmp_path, monkeypatch):
    return _project(graph, tmp_path, monkeypatch, FILES)


def _project(graph, tmp_path, monkeypatch, files):
    root = tmp_path / "proj"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    base = _commit(repo, "init")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    # each test ran the server's code (lib.py here); no test file's line is measured
    test_impact.ingest_coverage(graph, {t: {"lib.py": {2}} for t in TESTS}, complete=True)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, repo, base


def _select(project, rel, after, line="        self.extra = 0"):
    """tests-for, a line added after the line holding `after` (as Dvir's repro adds one)."""
    root, repo, base = project
    lines = (root / rel).read_text().splitlines(keepends=True)
    i = next(i for i, ln in enumerate(lines) if after in ln)
    indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
    lines.insert(i + 1, indent + line.strip() + "\n")
    (root / rel).write_text("".join(lines))
    head = _commit(repo, "change")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


@pytest.mark.parametrize("after", ['cls.graph = "g"', "self.n = 1", "cls.graph = None", "return 2", "return 3"])
def test_a_setup_teardown_or_helper_method_selects_its_class_and_subclasses(project, after):
    """setup_class, setup_method, teardown_class, a helper: TestX's tests and TestY's (it inherits)."""
    sel = _select(project, "tests/flow/test_x.py", after)
    assert set(sel["tests"]) == CLASS_X and not sel["run_all"], sel


def test_a_subclass_method_selects_only_the_subclass(project):
    sel = _select(project, "tests/flow/test_y.py", "self.n = 1")
    assert set(sel["tests"]) == {Y + "test_a", Y + "test_b", Y + "test_c", Y + "test_unrecorded"}, sel


def test_a_base_class_with_no_test_of_its_own_selects_the_classes_extending_it(project):
    sel = _select(project, "tests/flow/base.py", "cls.conn = 1")
    assert set(sel["tests"]) == CLASS_X, sel


def test_a_method_called_from_outside_the_class_keeps_the_folder_fallback(project):
    """test_v.use calls TestV.shared, and no test is seen to reach it: what runs it there is
    unknown, so every test of the folder runs, as before."""
    sel = _select(project, "tests/flow/test_v.py", "return 3", line="x = 0")
    assert set(sel["tests"]) >= set(TESTS), sel


def test_what_imports_the_file_still_selects(project):
    """tools.py calls TestX().shared() (a call the fast pass may not resolve) and is imported by no
    test, but test_y imports test_x: the tests importing the unmeasured file still run."""
    sel = _select(project, "tests/flow/test_x.py", "return 3", line="x = 0")
    assert set(sel["tests"]) == CLASS_X, sel
    assert any("which no coverage run measured" in why for t in sel["tests"].values() for why in t), sel


def test_a_method_reached_from_outside_through_another_method_keeps_the_folder_fallback(project):
    """wrap() calls TestV.bridge, which calls the changed TestV.shared: shared escapes the class too."""
    root, repo, base = project
    (root / "tests/flow/test_v.py").write_text((root / "tests/flow/test_v.py").read_text().replace(
        "def use():\n    return TestV.shared()\n\n\n", ""))
    assert "def use" not in (root / "tests/flow/test_v.py").read_text()
    _commit(repo, "only wrap calls in")
    project = (root, repo, repo.head.commit.hexsha)
    sel = _select(project, "tests/flow/test_v.py", "return 3", line="x = 0")
    assert set(sel["tests"]) >= set(TESTS), sel


def test_another_function_changed_in_the_file_keeps_its_own_fallback(project):
    """TestZ.setup_method and the module's util() changed together: TestZ's tests stand for the
    setup, not for util(), which no test is seen to call -- the folder still runs for it."""
    root, repo, base = project
    text = (root / "tests/flow/test_z.py").read_text()
    (root / "tests/flow/test_z.py").write_text(text.replace("self.z = 1", "self.z = 2").replace("return 1", "return 2"))
    head = _commit(repo, "change")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout)
    assert set(sel["tests"]) >= set(TESTS), sel


def test_a_method_whose_file_cant_be_read_keeps_the_folder_fallback(project):
    """No source to scan for a call no pass resolved: as if called from outside, nothing dropped
    (test_z.py: nothing imports it, so its folder is what runs the change)."""
    root, repo, base = project
    graph = cli._repo_graph()[1]
    n = next(i for i, ln in enumerate((root / "tests/flow/test_z.py").read_text().splitlines(), 1) if "self.z = 1" in ln)
    read = test_impact.select_tests(graph, {"tests/flow/test_z.py": [(n, n)]}, str(root))
    unread = test_impact.select_tests(graph, {"tests/flow/test_z.py": [(n, n)]}, None)
    assert set(read.tests) == {"tests/flow/test_z.py::TestZ::test_z"}, read.tests
    assert set(unread.tests) >= set(TESTS), unread.tests


Z_HELPER = FILES["tests/flow/test_z.py"].replace(
    "    def test_z(self):", "    def zhelp(self):\n        return 5\n\n    def test_z(self):")


@pytest.mark.parametrize("extra", [
    {},  # (nothing reaches it from outside: TestZ's tests alone)
    # a fixture in a conftest.py: the tests using it import neither file
    {"tests/flow/conftest.py": "import pytest\nfrom tests.flow.test_z import TestZ\n\n\n"
                               "@pytest.fixture\ndef z():\n    return TestZ().zhelp()\n"},
    # a lookup by a computed name
    {"tests/flow/test_z.py": Z_HELPER + '\n\ndef dyn():\n    return getattr(TestZ(), "zh" + "elp")()\n'},
    # a method of the class it extends calling it on itself, called from outside on an instance
    {"tests/flow/base.py": FILES["tests/flow/base.py"] + "\n    def bridge(self):\n        return self.zhelp()\n",
     "tests/flow/test_z.py": "from tests.flow.base import FlowBase\n\n\n" + Z_HELPER.replace(
         "class TestZ:", "class TestZ(FlowBase):") + "\n\ndef via():\n    return TestZ().bridge()\n"},
    # an alias in the class's body, called from outside
    {"tests/flow/test_z.py": Z_HELPER.replace("    def test_z(self):", "    alias = zhelp\n\n    def test_z(self):")
     + "\n\ndef other():\n    return TestZ().alias()\n"},
    # a mixin's method calling it on itself, through a class extending both
    {"tests/flow/base.py": FILES["tests/flow/base.py"] + "\n    def bridge(self):\n        return self.zhelp()\n",
     "tests/flow/test_z.py": "from tests.flow.base import FlowBase\n\n\n" + Z_HELPER
     + "\n\nclass TestChild(TestZ, FlowBase):\n    pass\n\n\ndef via():\n    return TestChild().bridge()\n"},
    # a module function in the extended class's file calling the method that calls it
    {"tests/flow/base.py": FILES["tests/flow/base.py"] + "\n    def bridge(self):\n        return self.zhelp()\n"
     "\n\ndef via(obj):\n    return obj.bridge()\n",
     "tests/flow/test_z.py": "from tests.flow.base import FlowBase\n\n\n" + Z_HELPER.replace(
         "class TestZ:", "class TestZ(FlowBase):")},
    # a lambda in a mixin's body (no method node), through a class extending both
    {"tests/flow/mixin.py": "class Mixin:\n    bridge = lambda self: self.zhelp()  # noqa: E731\n",
     "tests/flow/test_z.py": "from tests.flow.mixin import Mixin\n\n\n" + Z_HELPER
     + "\n\nclass TestChild(TestZ, Mixin):\n    pass\n\n\ndef via():\n    return TestChild().bridge()\n"},
    # a module importing only the extended class, calling the method that calls it
    {"tests/flow/base.py": FILES["tests/flow/base.py"] + "\n    def bridge(self):\n        return self.zhelp()\n",
     "tests/flow/wrap.py": "from tests.flow.base import FlowBase  # noqa: F401\n\n\ndef wrap(obj):\n    return obj.bridge()\n",
     "tests/flow/test_z.py": "from tests.flow.base import FlowBase\n\n\n" + Z_HELPER.replace(
         "class TestZ:", "class TestZ(FlowBase):")},
    # the extended class's same-named method calling it on another object
    {"tests/flow/base.py": FILES["tests/flow/base.py"] + "\n    def zhelp(self):\n"
     "        from tests.flow.test_z import TestZ\n        return TestZ().zhelp()\n",
     "tests/flow/test_z.py": "from tests.flow.base import FlowBase\n\n\n" + Z_HELPER.replace(
         "class TestZ:", "class TestZ(FlowBase):")},
    # a lookup in the class's namespace
    {"tests/flow/test_z.py": Z_HELPER + '\n\ndef dyn():\n    return vars(TestZ)["zh" + "elp"](TestZ())\n'},
    # a base no pass resolves (a mixin from a package outside the repository) may call it on itself
    {"tests/flow/test_z.py": "from vendor.mixins import Hooks\n\n\n" + Z_HELPER.replace("class TestZ:", "class TestZ(Hooks):")},
    # a standard library base calling an overridden method (`read` calls `readinto`)
    {"tests/flow/test_z.py": "import io\n\n\n" + Z_HELPER.replace("class TestZ:", "class TestZ(io.RawIOBase):")},
    # a base from elsewhere under a standard name
    {"tests/flow/test_z.py": "from vendor.mixins import Hooks as Generic\n\n\n"
     + Z_HELPER.replace("class TestZ:", "class TestZ(Generic):")},
    # a standard name bound to a base from elsewhere
    {"tests/flow/test_z.py": "from io import RawIOBase as object  # noqa: A004\n\n\n"
     + Z_HELPER.replace("class TestZ:", "class TestZ(object):")},
    # a fixture handing out an instance to tests that import neither file
    {"tests/flow/conftest.py": "import pytest\n\nfrom tests.flow.test_z import TestZ\n\n\n"
     "@pytest.fixture\ndef z():\n    return TestZ()\n",
     "tests/flow/test_other.py": "def test_other(z):\n    assert z.zhelp()\n"},
    # a fixture handing out an instance a helper module made
    {"tests/flow/shared.py": "from tests.flow.test_z import TestZ\n\nshared = TestZ()\n",
     "tests/flow/conftest.py": "import pytest\n\nfrom tests.flow.shared import shared\n\n\n"
     "@pytest.fixture\ndef z():\n    return shared\n",
     "tests/flow/test_other.py": "def test_other(z):\n    assert z.zhelp()\n"},
    # a special method: `TestZ()()` names nothing
    {"tests/flow/test_z.py": Z_HELPER.replace("    def zhelp(self):", "    def __call__(self):")},
], ids=["none", "conftest-fixture", "getattr", "inherited-template-method", "alias", "mixin", "module-function-above",
        "lambda-mixin", "importer-of-base", "same-named-base-method", "vars", "unresolved-base", "callback-base", "aliased-base", "shadowed-builtin", "fixture-instance", "fixture-shared-instance", "special-method"])
def test_a_method_reached_from_outside_where_no_pass_resolves_keeps_the_folder_fallback(graph, tmp_path, monkeypatch,
                                                                                         extra):
    project = _project(graph, tmp_path, monkeypatch, {**FILES, "tests/flow/test_z.py": Z_HELPER, **extra})
    sel = _select(project, "tests/flow/test_z.py", "return 5", line="x = 0")
    if extra:
        assert set(sel["tests"]) >= set(TESTS), sel
    else:
        assert set(sel["tests"]) == {"tests/flow/test_z.py::TestZ::test_z"}, sel


def test_a_class_whose_file_the_graph_lacks_counts_as_called_from_outside(project):
    """(C#: a class's file is a DEFINED_IN edge, not a property.) TestY's unrecorded tests couldn't
    be told, so nothing is left to the class's tests alone: the fallbacks stay."""
    graph = cli._repo_graph()[1]
    helper = graph.ro_query("MATCH (:Entity {name: 'TestX'})-[:HAS_METHOD]->(m {name: 'helper'}) RETURN m.id").result_set[0][0]
    assert test_impact._class_of_tests(graph, [helper])[helper].outside is False
    graph.query("MATCH (c) WHERE c.name = 'TestY' SET c.file_path = NULL, c.path = NULL")
    assert test_impact._class_of_tests(graph, [helper])[helper].outside is True


def test_two_methods_of_a_class_changed_with_a_star_importing_conftest(graph, tmp_path, monkeypatch):
    """Each changed method scans its files: the second must find the file cache as the first left it."""
    project = _project(graph, tmp_path, monkeypatch, {**FILES, "tests/flow/test_z.py": Z_HELPER,
                                                      "tests/flow/conftest.py": "from tests.flow.test_z import *\n"})
    root, repo, base = project
    text = (root / "tests/flow/test_z.py").read_text()
    (root / "tests/flow/test_z.py").write_text(text.replace("self.z = 1", "self.z = 2").replace("return 5", "return 6"))
    head = _commit(repo, "change")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    assert "tests/flow/test_z.py::TestZ::test_z" in json.loads(res.stdout)["tests"]


def test_a_subclass_with_ancestors_deeper_than_the_walk_counts_as_called_from_outside(graph, tmp_path, monkeypatch):
    """Child(TestZ, M0), M0 extending M1 ... M9: a mixin past the walk may call zhelp on itself."""
    chain = "".join(f"class M{i}(M{i + 1}):\n    pass\n\n\n" for i in range(9)) + "class M9:\n    pass\n"
    files = {**FILES, "tests/flow/mixins.py": "\n\n".join(reversed(chain.split("\n\n\n"))) + "\n",
             "tests/flow/test_z.py": "from tests.flow.mixins import M0\n\n\n" + Z_HELPER
             + "\n\nclass Child(TestZ, M0):\n    pass\n"}
    _project(graph, tmp_path, monkeypatch, files)
    zhelp = graph.ro_query("MATCH (:Entity {name: 'TestZ'})-[:HAS_METHOD]->(m {name: 'zhelp'}) RETURN m.id").result_set[0][0]
    assert test_impact._class_of_tests(graph, [zhelp])[zhelp].outside is True


def test_a_standard_library_base_keeps_the_class_only_selection(graph, tmp_path, monkeypatch):
    """`unittest.TestCase` calls only its own hooks: TestZ's tests stand for its helper."""
    files = {**FILES, "tests/flow/test_z.py": "import unittest\n\n\n" + Z_HELPER.replace(
        "class TestZ:", "class TestZ(unittest.TestCase):")}
    project = _project(graph, tmp_path, monkeypatch, files)
    sel = _select(project, "tests/flow/test_z.py", "return 5", line="x = 0")
    assert set(sel["tests"]) == {"tests/flow/test_z.py::TestZ::test_z"}, sel


def test_an_object_base_keeps_the_class_only_selection(graph, tmp_path, monkeypatch):
    files = {**FILES, "tests/flow/test_z.py": Z_HELPER.replace("class TestZ:", "class TestZ(object):")}
    project = _project(graph, tmp_path, monkeypatch, files)
    sel = _select(project, "tests/flow/test_z.py", "return 5", line="x = 0")
    assert set(sel["tests"]) == {"tests/flow/test_z.py::TestZ::test_z"}, sel
