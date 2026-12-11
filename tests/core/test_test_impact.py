"""Per-test coverage in the graph (core/test_impact.py): COVERS edges from a coverage run, test
selection for a diff, and coverage surviving a resync. Integration tests against the `graph`
fixture, over a small Python package ingested for real."""

from __future__ import annotations

import json
import textwrap

import git

from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

LIB = '''\
def helper(x):
    return x + 1


def area(w, h):
    return helper(w) * h


def unused(x):
    return x


# a comment between functions
def perimeter(w, h):
    return 2 * (w + h)
'''

TESTS = '''\
from pkg.lib import area, perimeter


def test_area():
    assert area(1, 2) == 4


class TestShapes:
    def test_perimeter(self):
        assert perimeter(1, 2) == 6
'''


def _repo(tmp_path):
    root = tmp_path / "proj"
    (root / "pkg" / "tests").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "tests" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text(LIB)
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS)
    (root / "setup.cfg").write_text("[metadata]\nname = pkg\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return root, repo


def _ingest(graph, root):
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")


# The lines each test ran, as `coverage json --show-contexts` would record them.
COVERAGE = {
    "pkg/tests/test_lib.py::test_area": {"pkg/lib.py": {2, 6}, "pkg/tests/test_lib.py": {5}},
    "pkg/tests/test_lib.py::TestShapes::test_perimeter": {"pkg/lib.py": {15}, "pkg/tests/test_lib.py": {10}},
}


def _covers(graph):
    return sorted(graph.query("MATCH (t)-[:COVERS]->(f) RETURN t.name, f.name").result_set)


def test_coverage_marks_tests_and_links_what_each_ran(graph, tmp_path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, COVERAGE)
    assert (rep.nodes, rep.unresolved) == (2, [])
    assert _covers(graph) == [["test_area", "area"], ["test_area", "helper"], ["test_perimeter", "perimeter"]]
    marks = sorted(graph.query("MATCH (t) WHERE t.is_test = true RETURN t.name, t.test_ids").result_set)
    assert marks == [["test_area", ["pkg/tests/test_lib.py::test_area"]],
                     ["test_perimeter", ["pkg/tests/test_lib.py::TestShapes::test_perimeter"]]]


def test_ingesting_a_test_again_replaces_its_edges(graph, tmp_path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    test_impact.ingest_coverage(graph, {"pkg/tests/test_lib.py::test_area": {"pkg/lib.py": {6}}})
    assert _covers(graph) == [["test_area", "area"], ["test_perimeter", "perimeter"]]


def test_selection_for_a_diff(graph, tmp_path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)

    def picked(changed, **kw):
        sel = test_impact.select_tests(graph, changed, **kw)
        return sorted(sel.tests), sel

    # a function a test ran
    assert picked({"pkg/lib.py": [(2, 2)]})[0] == ["pkg/tests/test_lib.py::test_area"]
    # a function no test ran: no test, and the missing-tests alert names it
    tests, sel = picked({"pkg/lib.py": [(10, 10)]})
    assert tests == [] and [i.rsplit(".", 1)[-1] for i in sel.uncovered] == ["unused(x)"]
    # a changed test selects itself
    assert picked({"pkg/tests/test_lib.py": [(10, 10)]})[0] == ["pkg/tests/test_lib.py::TestShapes::test_perimeter"]
    # a comment outside any function selects nothing when the source is at hand...
    assert picked({"pkg/lib.py": [(13, 13)]}, source_root=str(root))[0] == []
    # ...and, without it, every test that runs code of that file
    assert len(picked({"pkg/lib.py": [(13, 13)]})[0]) == 2
    # an import added for a change to a function of the file adds nothing; on its own it is code
    lines = LIB.splitlines(keepends=True)
    (root / "pkg" / "lib.py").write_text("".join(lines[:2] + ["import os\n"] + lines[3:]))  # same line numbers
    assert picked({"pkg/lib.py": [(2, 2), (3, 3)]}, source_root=str(root))[0] == ["pkg/tests/test_lib.py::test_area"]
    assert len(picked({"pkg/lib.py": [(3, 3)]}, source_root=str(root))[0]) == 2
    # a parenthesised import over several lines, likewise
    (root / "pkg" / "lib.py").write_text("".join(lines[:2] + ["from os import (path,\n"] + [" sep)\n"] + lines[4:]))
    assert picked({"pkg/lib.py": [(2, 2), (3, 4)]}, source_root=str(root))[0] == ["pkg/tests/test_lib.py::test_area"]
    (root / "pkg" / "lib.py").write_text(LIB)
    # a file the graph does not index and that is not documentation: run everything
    assert picked({"setup.cfg": [(1, 1)]})[1].run_all == ["setup.cfg"]
    for path in ("README.md", "LICENSE", "LICENSE.txt", ".gitignore", "sub/.gitignore", ".golangci.yml",
                 ".pre-commit-config.yaml", ".flake8", ".eslintrc.json", "ruff.toml"):
        assert picked({path: [(1, 1)]})[1].run_all == [] and not picked({path: [(1, 1)]})[0], path
    for path in ("Makefile", "pyproject.toml", "go.mod", "tox.ini"):
        assert picked({path: [(1, 1)]})[1].run_all == [path], path
    # one under a folder: the tests under that folder
    tests, sel = picked({"pkg/tests/data/graph.csv": [(1, 1)]})
    assert (len(tests), sel.run_all) == (2, [])
    assert picked({"other/conf.toml": [(1, 1)]})[0] == []


def test_a_new_call_path_is_found_through_the_call_graph(graph, tmp_path):
    """`unused` is now called by `area`: no coverage run has seen it, the CALLS edge finds test_area."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    (root / "pkg" / "lib.py").write_text(LIB.replace("return helper(w) * h", "return helper(unused(w)) * h"))
    repo.git.add(A=True)
    repo.index.commit("call unused", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(10, 10)]})
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::test_area"] and sel.uncovered == []


def test_coverage_survives_a_python_resync(graph, tmp_path):
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    before = _covers(graph)
    (root / "pkg" / "lib.py").write_text("import os\n\n" + LIB.replace("return x + 1", "return x + 2"))
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS + "\n\ndef test_new():\n    pass\n")
    repo.git.add(A=True)
    repo.index.commit("edit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    assert graph.query("MATCH (f {name: 'helper'}) RETURN f.line_start").result_set == [[3]]  # resynced
    assert _covers(graph) == before
    assert graph.query("MATCH (t {name: 'test_perimeter'}) RETURN t.is_test").result_set == [[True]]
    # a test no coverage run has seen yet is selected as new
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(13, 14)]})
    assert sel.tests == {"pkg/tests/test_lib.py::test_new": ["new test"]}


def test_a_new_test_method_runs_under_every_subclass(graph, tmp_path):
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(
        TESTS + "\n\nclass TestMore(TestShapes):\n    pass\n\n\nclass TestOwn(TestShapes):\n"
        "    def test_new(self):\n        pass\n")
    repo.git.add(A=True)
    repo.index.commit("sub", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    tests = (root / "pkg" / "tests" / "test_lib.py").read_text().replace(
        "        assert perimeter(1, 2) == 6\n", "        assert perimeter(1, 2) == 6\n\n    def test_new(self):\n        pass\n", 1)
    (root / "pkg" / "tests" / "test_lib.py").write_text(tests)
    repo.git.add(A=True)
    repo.index.commit("new", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(12, 13)]})
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestMore::test_new",
                                 "pkg/tests/test_lib.py::TestShapes::test_new"]  # TestOwn overrides it


def test_readers(tmp_path):
    cov = tmp_path / "cov.json"
    cov.write_text(json.dumps({"files": {str(tmp_path / "pkg/lib.py"): {"contexts": {
        "2": ["pkg/tests/test_lib.py::test_area|run"], "6": ["pkg/tests/test_lib.py::test_area|setup", ""]}}}}))
    assert test_impact.read_pytest_json(str(cov), str(tmp_path)) == {
        "pkg/tests/test_lib.py::test_area": {"pkg/lib.py": {2, 6}}}

    (tmp_path / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    prof = tmp_path / "t.cov"
    prof.write_text(textwrap.dedent("""\
        mode: set
        example.com/m/a/a.go:3.10,5.2 1 1
        example.com/m/a/a.go:7.10,8.2 1 0
        """))
    man = tmp_path / "m.json"
    man.write_text(json.dumps({"a::TestA": str(prof)}))
    assert test_impact.read_go_profiles(str(man), str(tmp_path)) == {"a::TestA": {"a/a.go": {3, 4, 5}}}


GO_LIB = "package m\n\nfunc Helper(x int) int {\n\treturn x + 1\n}\n\nfunc Area(w, h int) int {\n\treturn Helper(w) * h\n}\n"
GO_TEST = 'package m\n\nimport "testing"\n\nfunc TestArea(t *testing.T) {\n\tif Area(1, 2) != 4 {\n\t\tt.Fatal()\n\t}\n}\n'


def test_coverage_survives_a_go_resync_that_deletes_and_rebuilds_the_file(graph, tmp_path):
    """The Go engine deletes a changed file's nodes and writes them again, which drops their edges."""
    root = tmp_path / "m"
    root.mkdir()
    (root / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    (root / "lib.go").write_text(GO_LIB)
    (root / "lib_test.go").write_text(GO_TEST)
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    actor = git.Actor("T", "t@example.com")
    repo.index.commit("init", author=actor, committer=actor)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {".::TestArea": {"lib.go": {4, 8}}})
    assert _covers(graph) == [["TestArea", "Area"], ["TestArea", "Helper"]]
    (root / "lib.go").write_text(GO_LIB.replace("package m\n", "package m\n\n// moved\n").replace("x + 1", "x + 2"))
    repo.index.add(["lib.go"])
    repo.index.commit("edit", author=actor, committer=actor)
    _ingest(graph, root)
    assert graph.query("MATCH (f {name: 'Helper'}) RETURN f.line_start").result_set == [[5]]
    assert _covers(graph) == [["TestArea", "Area"], ["TestArea", "Helper"]]
    assert sorted(test_impact.select_tests(graph, {"lib.go": [(6, 6)]}).tests) == [".::TestArea"]


def test_hunks_that_touch_only_comments_or_docstrings_are_not_code():
    old = {"m.py": 'def f(x):\n    """Old doc."""\n    return x  # old\n'}
    new_doc = {"m.py": 'def f(x):\n    """New doc."""\n    return x  # old\n'}
    commented_out = {"m.py": 'def f(x):\n    """Old doc."""\n    # return x  # old\n'}

    def diff(before, after):
        import difflib
        lines = difflib.unified_diff(before["m.py"].splitlines(), after["m.py"].splitlines(),
                                     "a/m.py", "b/m.py", n=0, lineterm="")
        return "\n".join(lines)

    def code(before, after):
        return test_impact.code_changes(diff(before, after), before.get, after.get)

    assert code(old, new_doc) == {}  # a docstring edit
    assert code(old, commented_out) == {"m.py": [(3, 3)]}  # commenting code out is a code change
    go_old = {"m.py": "x = 1\n# a\n"}
    assert code(go_old, {"m.py": "x = 1\n# b\n"}) == {}
    assert code(go_old, {"m.py": "x = 2\n# a\n"}) == {"m.py": [(1, 1)]}
