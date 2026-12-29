"""Per-test coverage in the graph (core/test_impact.py): COVERS edges from a coverage run, test
selection for a diff, and coverage surviving a resync. Integration tests against the `graph`
fixture, over a small Python package ingested for real."""

from __future__ import annotations

import json
import shutil
import subprocess
import textwrap

import git
import pytest

from auryn.core import coverage_graph, ingest, test_impact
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
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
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
    # a submodule moved to another commit is a new dependency: everything, wherever it sits
    (root / ".gitmodules").write_text('[submodule "deps/lib"]\n\tpath = deps/lib\n\turl = https://example.invalid/lib.git\n')
    assert picked({"deps/lib": [(1, 1)]}, source_root=str(root))[1].run_all == ["deps/lib"]
    assert picked({"deps/other.txt": [(1, 1)]}, source_root=str(root))[1].run_all == []
    (root / ".gitmodules").unlink()


def test_a_new_call_path_is_found_through_the_call_graph(graph, tmp_path):
    """`unused` is now called by `area`: the edit to `area` selects test_area, whose coverage has
    not yet seen `unused`. An edit to `unused` alone -- existing code no test runs -- selects nothing:
    the tests that run its callers did not enter it, and an unchanged caller still does not."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    (root / "pkg" / "lib.py").write_text(LIB.replace("return helper(w) * h", "return helper(unused(w)) * h"))
    repo.git.add(A=True)
    repo.index.commit("call unused", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(6, 6)]})
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::test_area"]
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(10, 10)]})
    assert sel.tests == {} and [u.rsplit(".", 1)[-1] for u in sel.uncovered] == ["unused(x)"]


def test_a_new_function_is_reached_through_its_callers(graph, tmp_path):
    """A function the change adds whole (new, or moved here) has no coverage yet: the tests of its
    callers are the ones that may now run it."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    new = LIB.replace("return helper(w) * h", "return twice(helper(w)) * h") + "\n\ndef twice(x):\n    return 2 * x\n"
    (root / "pkg" / "lib.py").write_text(new)
    repo.git.add(A=True)
    repo.index.commit("add twice", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    n = len(LIB.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(n + 1, n + 4)]})  # only the new function
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::test_area"]


def test_a_function_reached_only_as_a_handed_on_value_selects_but_stays_flagged(graph, tmp_path):
    """A `resolution: reference` CALLS edge (a function handed on as a value: a callback, a
    thread's entry) selects the tests of the function handing it on, but doesn't show it runs:
    the function stays flagged uncovered (and, in an unmeasured file, the folder fallback still runs)."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    new = LIB.replace("return helper(w) * h", "return twice(helper(w)) * h") + "\n\ndef twice(x):\n    return 2 * x\n"
    (root / "pkg" / "lib.py").write_text(new)
    repo.git.add(A=True)
    repo.index.commit("add twice", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    graph.query("MATCH ()-[r:CALLS]->(f {name: 'twice'}) SET r.resolution = 'reference'")
    n = len(LIB.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(n + 1, n + 4)]})
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::test_area"]
    assert "handed on as a value" in sel.tests["pkg/tests/test_lib.py::test_area"][0]
    assert [u.rsplit(".", 1)[-1] for u in sel.uncovered] == ["twice(x)"]


def test_a_python_callback_selects_the_tests_of_the_function_handing_it_on(graph, tmp_path):
    """`area` passes new `twice` to `apply`: the Python ingestor's own reference edge selects
    test_area, and `twice` stays flagged."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    new = (LIB.replace("return helper(w) * h", "return apply(twice, helper(w)) * h")
           + "\n\ndef twice(x):\n    return 2 * x\n\n\ndef apply(fn, x):\n    return fn(x)\n")
    (root / "pkg" / "lib.py").write_text(new)
    repo.git.add(A=True)
    repo.index.commit("hand twice on", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    n = len(LIB.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(n + 1, n + 4)]})  # twice only
    assert {t: set(why) for t, why in sel.tests.items()} == {
        "pkg/tests/test_lib.py::test_area": {"may reach twice (handed on as a value)"}}
    assert [u.rsplit(".", 1)[-1] for u in sel.uncovered] == ["twice(x)"]


def test_a_reference_alone_keeps_the_folder_fallback(graph, tmp_path):
    """An unmeasured function whose only caller hands it on as a value: the handing function's
    tests are selected, but they may never run it -- the folder fallback still runs (the tests
    around it: test_perimeter, which only the fallback selects)."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "extra").mkdir()
    (root / "pkg" / "extra" / "cb.py").write_text("def cb():\n    return 1\n")
    repo.git.add(A=True)
    repo.index.commit("cb", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    graph.query("MATCH (a {name: 'area'}), (c {name: 'cb'}) CREATE (a)-[:CALLS {resolution: 'reference'}]->(c)")
    sel = test_impact.select_tests(graph, {"pkg/extra/cb.py": [(2, 2)]}, source_root=str(root))
    assert "may reach cb" in sel.tests["pkg/tests/test_lib.py::test_area"][0]
    assert "pkg/tests/test_lib.py::TestShapes::test_perimeter" in sel.tests and len(sel.uncovered) == 1


def test_a_reference_path_walks_past_a_covered_caller(graph, tmp_path):
    """`area` hands new `twice` on, and `perimeter` hands `area` on. test_area saw `area` run, not
    `twice`, so the walk keeps going: test_perimeter, covering the function that hands `area` on
    (it may run it later, after its test saw it), is selected too."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    new = LIB.replace("return helper(w) * h", "return twice(helper(w)) * h") + "\n\ndef twice(x):\n    return 2 * x\n"
    (root / "pkg" / "lib.py").write_text(new)
    repo.git.add(A=True)
    repo.index.commit("add twice", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    graph.query("MATCH ()-[r:CALLS]->(f {name: 'twice'}) SET r.resolution = 'reference'")
    graph.query("MATCH (p {name: 'perimeter'}), (a {name: 'area'}) CREATE (p)-[:CALLS {resolution: 'reference'}]->(a)")
    n = len(LIB.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(n + 1, n + 4)]})
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter",
                                 "pkg/tests/test_lib.py::test_area"], sel.tests


def test_a_real_call_path_found_later_upgrades_a_reference_path(graph, tmp_path):
    """`area` hands `twice` on (a reference) and also calls new `bridge`, which calls `twice`: the
    longer all-call path through `bridge` shows `twice` runs, so it isn't flagged uncovered."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    new = (LIB.replace("return helper(w) * h", "return twice(bridge(helper(w))) * h")
           + "\n\ndef twice(x):\n    return 2 * x\n\n\ndef bridge(x):\n    return twice(x)\n")
    (root / "pkg" / "lib.py").write_text(new)
    repo.git.add(A=True)
    repo.index.commit("add twice, bridge", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    graph.query("MATCH ({name: 'area'})-[r:CALLS]->({name: 'twice'}) SET r.resolution = 'reference'")
    n = len(LIB.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(n + 1, n + 4)]})  # twice only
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


def test_a_signature_that_runs_at_import_is_not_the_functions_code(tmp_path):
    """Python evaluates a function's decorators and default values where it is defined: coverage
    shows a multi-line signature as run at import. That is the module's code, not the function's;
    credited to the function, a change to it would run every test."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "lib.py").write_text(textwrap.dedent("""\
        import functools


        @functools.cache
        def area(
            w: int = 1,
            h: int = 2,
        ) -> int:
            return w * h


        def setup(): return 1


        DEFAULT = setup()

        match DEFAULT:
            case 1:
                def picked(
                    x=1,
                ):
                    return x
        """))
    cov = tmp_path / "cov.json"
    test = "pkg/tests/test_lib.py::test_area"
    # at import: line 1, the decorator, the def and its signature (4-8), a one-line function's def
    # (12, its body too), the module-level call (15) and a match picking a def (17-21); the test runs
    # the body (9)
    ran = {str(n): [""] for n in (1, 4, 5, 6, 7, 8, 12, 15, 17, 18, 19, 20, 21)}
    ran["9"] = [f"{test}|run"]
    cov.write_text(json.dumps({"files": {str(tmp_path / "pkg/lib.py"): {"contexts": ran}}}))
    everywhere: dict[str, set[int]] = {}
    assert test_impact.read_pytest_json(str(cov), str(tmp_path), everywhere=everywhere) == {test: {"pkg/lib.py": {9}}}
    assert everywhere == {"pkg/lib.py": {1, 12, 15, 17, 18}}  # a def under `match` too
    # a function defined inside another runs its header when that one runs: at import here
    (tmp_path / "pkg" / "reg.py").write_text(textwrap.dedent("""\
        def install():
            def hook(
                value=print("x"),
            ):
                return value
            return hook


        install()
        """))
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"files": {str(tmp_path / "pkg/reg.py"): {"contexts": {
        str(n): [""] for n in (1, 2, 3, 4, 6, 9)}}}}))
    everywhere = {}
    test_impact.read_pytest_json(str(reg), str(tmp_path), everywhere=everywhere)
    assert everywhere == {"pkg/reg.py": {2, 3, 4, 6, 9}}  # all but install's own def line
    # without `everywhere`, what ran at import goes to every test: still not the signature
    assert test_impact.read_pytest_json(str(cov), str(tmp_path)) == {test: {"pkg/lib.py": {1, 9, 12, 15, 17, 18}}}


def test_a_test_modules_own_import_time_lines_are_its_tests(tmp_path):
    """Importing a test module always imports its own file first: its top-level lines (an import,
    a constant) belong to its tests, not to every test. A library module first imported under it
    still counts for every test (it runs once, under whichever test module comes first)."""
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "lib.py").write_text("A = 1\n")
    (tmp_path / "pkg" / "tests" / "test_a.py").write_text("import pkg.lib\nN = 2\n\n\ndef test_x():\n    pass\n")
    mod = "pkg/tests/test_a.py"
    test = mod + "::test_x"
    files = {str(tmp_path / "pkg/lib.py"): {"contexts": {"1": [""]}},
             str(tmp_path / mod): {"contexts": {"1": [""], "2": [""], "6": [f"{test}|run"]}}}
    cov = tmp_path / "cov.json"
    cov.write_text(json.dumps({"files": files}))
    imports = tmp_path / "imports.json"
    imports.write_text(json.dumps({"files": {
        str(tmp_path / "pkg/lib.py"): {"contexts": {"1": [f"{mod}|import"]}},
        str(tmp_path / mod): {"contexts": {"1": [f"{mod}|import"], "2": [f"{mod}|import"]}}}}))
    everywhere: dict[str, set[int]] = {}
    out = test_impact.read_pytest_json(str(cov), str(tmp_path), str(imports),
                                       first_imports={mod: {mod, "pkg/lib.py"}}, everywhere=everywhere)
    assert out == {test: {mod: {1, 2, 6}}}
    assert everywhere == {"pkg/lib.py": {1}, mod: set()}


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
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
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


def test_changes_report_the_files_whose_docstrings_or_comments_changed():
    """`docs` collects the files where a docstring or a comment changed -- with code beside it or
    not -- for the tests that check them; a blank line or a code-only change is no such change."""
    import difflib
    old = 'def f(x):\n    """Old doc."""\n    return x\n'

    def docs(after, before=old, path="m.py"):
        d = "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), f"a/{path}", f"b/{path}",
                                           n=0, lineterm=""))
        found: set[str] = set()
        test_impact.code_changes(d, {path: before}.get, {path: after}.get, docs=found)
        return found

    assert docs('def f(x):\n    """New doc."""\n    return x\n') == {"m.py"}
    assert docs('def f(x):\n    """New doc."""\n    return x + 1\n') == {"m.py"}  # one hunk, code and doc
    assert docs('def f(x):\n    """Old doc."""\n    # why\n    return x\n') == {"m.py"}
    assert docs('def f(x):\n    """Old doc."""\n    return x + 1\n') == set()
    assert docs('def f(x):\n    """Old doc."""\n\n    return x\n') == set()  # a blank line
    assert docs("# Title\n\nMore text.\n", "# Title\n\nText.\n", "README.md") == set()  # prose is not code
    # a diff with context lines: each changed line is placed by its own number
    found = set()
    after = 'def f(x):\n    """New doc."""\n    return x\n'
    d = "\n".join(difflib.unified_diff(old.splitlines(), after.splitlines(), "a/m.py", "b/m.py", n=3, lineterm=""))
    test_impact.code_changes(d, {"m.py": old}.get, {"m.py": after}.get, docs=found)
    assert found == {"m.py"}
    rs = "#[allow(unused)]\nfn f() {}\n"
    assert docs(rs.replace("unused", "dead_code"), rs, "a.rs") == set()  # a lint suppression is not documentation
    assert docs("/// Doc.\nfn f() {}\n", "/// Old.\nfn f() {}\n", "a.rs") == {"a.rs"}
    # a deleted file's documentation went too
    found: set[str] = set()
    test_impact.code_changes("--- a/m.py\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-def f(x):\n-    \"\"\"Old doc.\"\"\"\n-    return x\n",
                             {"m.py": old}.get, lambda p: None, docs=found)
    assert found == {"m.py"}


def test_added_code_counts_without_the_comments_and_blank_lines_beside_it():
    """A hunk that only adds code keeps just its code lines: the doc comment above a new method and
    the blank line after it are no change to the code outside every function. A hunk that takes
    code away still counts whole (commented-out code is a change)."""
    import difflib

    old = "class A {\n    int f() { return 1; }\n}\n"
    new = "class A {\n    int f() { return 1; }\n\n    /** Doc. */\n    int g() {\n\n        return 2;\n    }\n}\n"
    gone = "class A {\n    // int f() { return 1; }\n\n    /** Doc. */\n}\n"

    def code(after):
        d = "\n".join(difflib.unified_diff(old.splitlines(), after.splitlines(), "a/A.java", "b/A.java", n=0,
                                           lineterm=""))
        return test_impact.code_changes(d, {"A.java": old}.get, {"A.java": after}.get)

    assert code(new) == {"A.java": [(5, 5), (7, 8)]}
    assert code(gone) == {"A.java": [(2, 4)]}
    span = test_impact.Span("g", "g", "A.java", 5, 8, None, None)
    assert test_impact._is_new(span, [(5, 5), (7, 8)], test_impact.inert_lines("A.java", new))
    assert not test_impact._is_new(span, [(5, 5), (7, 8)])


def test_inert_lines_follow_each_languages_syntax():
    """What a test cannot depend on: comments in the file's own syntax, docstrings, lint
    suppressions. `#` starts a Rust attribute or a C directive, not a comment, and a line starting
    with `*` can be a dereference."""
    from auryn.core.test_impact import inert_lines

    rs = (
        "// a comment\n"
        "#[derive(Clone)]\n"
        "#[allow(\n"
        "    clippy::missing_const_for_fn,\n"
        '    reason = "x ] y"\n'
        ")]\n"
        "fn f<'a>(x: &'a str) -> char {\n"
        "    *p = 0;\n"
        "    /* block /* nested */ still */\n"
        '    let s = "// not a comment";\n'
        '    let r = r#"a "/*" b"#;\n'
        "    'c'\n"
        "}\n"
        "#[allow(dead_code)] fn g() {}\n"
        "#[cfg(test)]\n"
        "#[rustfmt::skip]\n"
    )
    assert sorted(inert_lines("a.rs", rs)) == [1, 3, 4, 5, 6, 9, 16, 17]
    py = 'import os\n# comment\ndef f():\n    """doc"""\n    s = """\n    # not a comment\n    """\n    *a, b = x\n'
    assert sorted(inert_lines("a.py", py)) == [2, 4, 9]
    c = '#define X 1\n#pragma GCC diagnostic ignored "-Wx"\n/*\n * doc\n */\n*p = 0;\n'
    assert sorted(inert_lines("a.c", c)) == [2, 3, 4, 5, 7]
    java = '@SuppressWarnings("unchecked")\n@Override\n@SuppressWarnings({"a",\n   "b"})\nvoid f() {}\n'
    assert sorted(inert_lines("A.java", java)) == [1, 3, 4, 6]
    pyx = (
        "# cython: boundscheck=False\n"
        '"""Module\n'
        'doc."""\n'
        "# a comment\n"
        'cdef extern from "x.h":\n'
        '    """\n'
        "    #define X 1\n"
        '    """\n'
        "cdef class A:\n"
        '    """doc"""\n'
        "    cdef double[:] f(self, double[:] x) except *:\n"
        "        # a comment\n"
        '        r"""doc\n'
        "\n"
        '        more"""\n'
        '        s = """\n'
        "        # not a comment\n"
        '        """\n'
        '        """not a docstring"""\n'
        "cpdef g(a,\n"
        "        b):\n"
        '    "doc"; h()\n'
        "def k():\n"
        '    f"{h()}"\n'
    )
    assert sorted(inert_lines("a.pyx", pyx)) == [2, 3, 4, 10, 12, 13, 14, 15, 25]
    pxd = '# distutils: language = c++\n# comment\n"""doc"""\ncdef inline int f(int x):\n    """doc"""\n    return x\n'
    assert sorted(inert_lines("a.pxd", pxd)) == [2, 3, 5, 7]
    tcl = (
        "# a comment\n"
        "proc f {a} {\n"
        "    # a comment\n"
        "    if {$a} {\n"
        "        # a comment\n"
        "    } elseif {\n"
        "        # not a comment\n"
        "    } {}\n"
        "    foo a \\\n"
        "        # an argument\n"
        "}\n"
        "set colors {\n"
        "    #fff white\n"
        "}\n"
        "switch $x {\n"
        "    # a pattern\n"
        "}\n"
        'puts "[f "a"]\n'
        "# text\n"
        '"\n'
        "# continued \\\n"
        "still the comment\n"
        "# a brace } counts\n"
        "set y 1 ;# code beside it\n"
    )
    assert sorted(inert_lines("a.tcl", tcl)) == [1, 3, 5, 25]
    tcl = (
        "namespace eval n {\n"
        "    # a comment\n"
        "    foreach x [list {a} \"b\" \\] ] {\n"
        "        # a comment\n"
        "    }\n"
        "    foreach x {*}{\n"
        "        # not a comment\n"
        "    } {}\n"
        "}\n"
        "proc f {} {\n"
        "    # never closed\n"
    )
    assert sorted(inert_lines("a.tcl", tcl)) == [2, 4, 12]
    tcl = (
        "# a comment\n"
        "set x [\n"
        '    # say "hi\n'
        "    list a]\n"
        'puts "]\n'
        "# text\n"
        '"\n'
    )
    assert sorted(inert_lines("a.tcl", tcl)) == [1, 8]
    tcl = (
        "foreach a {1} b {\n"
        "    # a list\n"
        "} {\n"
        "    # a comment\n"
        "}\n"
        "namespace eval n {list a} {\n"
        "    # joined to the word before: an argument\n"
        "}\n"
    )
    assert sorted(inert_lines("a.tcl", tcl)) == [4, 9]
    tcl = (
        'set x [string trim {"a} \\ "]\n'
        'puts "]\n'
        "# text\n"
        '"\n'
        "# a comment\n"
    )
    assert sorted(inert_lines("a.tcl", tcl)) == [5, 6]
    tcl = (
        "foreach a 1 {b\n"
        "    # a variable\n"
        "} {1 2} {\n"
        "    # a comment\n"
        "} ;# the last word\n"
        "namespace eval n {\n"
        "    # joined to the next word\n"
        "} {list a}\n"
    )
    assert sorted(inert_lines("a.tcl", tcl)) == [4, 9]


def test_a_tcl_variable_name_holding_blanks_leaves_the_rest_as_code():
    """`${...}` names any text: read as words, one with a `#` line or a space in it would make a
    comment of a line that is not."""
    from auryn.core.test_impact import inert_lines

    lines = "set {\n# one\n} 1\nset {\n# two\n} 2\nputs ${\n# one\n}\n"
    spaced = "set {my list} {1 2}\nforeach p ${my list} color {\n#fff\n} {\nputs $color\n}\n"
    assert [sorted(inert_lines("a.tcl", tcl)) for tcl in (lines, spaced)] == [[10], [7]]


def test_a_cython_docstring_or_tcl_comment_edit_is_documentation_not_code():
    from auryn.core.test_impact import code_changes

    def changes(path, old, new):
        docs = set()
        n = next(k for k, (a, b) in enumerate(zip(old, new)) if a != b)
        diff = f"--- a/{path}\n+++ b/{path}\n@@ -{n + 1} +{n + 1} @@\n-{old[n]}\n+{new[n]}\n"
        return code_changes(diff, lambda p: "\n".join(old), lambda p: "\n".join(new), docs), docs

    for path in ("a.pyx", "a.pxd"):
        head, body = "cdef inline int f(int x):", "    return x"
        assert changes(path, [head, '    """a"""', body], [head, '    """b"""', body]) == ({}, {path})
        # a directive is code, also without the file's text
        old, new = ["# cython: cdivision=True"], ["# cython: cdivision=False"]
        assert changes(path, old, new) == ({path: [(1, 1)]}, set())
        diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{old[0]}\n+{new[0]}\n"
        assert code_changes(diff, lambda p: None, lambda p: None) == {path: [(1, 1)]}
    assert changes("a.tcl", ["proc f {} {", "    # a", "}"], ["proc f {} {", "    # b", "}"]) == ({}, {"a.tcl"})
    assert changes("a.tcl", ["set l {", "    # a", "}"], ["set l {", "    # b", "}"]) == ({"a.tcl": [(2, 2)]}, set())


def test_an_encoding_line_is_code_where_python_reads_one():
    from auryn.core.test_impact import code_changes, inert_lines

    for line in ("# coding: utf-8", "# -*- coding: latin-1 -*-", "# vim: set fileencoding=utf-8 :"):
        for path in ("a.py", "a.pyx", "a.pxd"):
            assert sorted(inert_lines(path, f"{line}\n# a comment\n{line}\n")) == [2, 3, 4], path
            assert sorted(inert_lines(path, f"# a comment\n{line}\n{line}\n")) == [1, 3, 4], path
            assert sorted(inert_lines(path, f"{line}\n{line}\n")) == [3], path
            assert sorted(inert_lines(path, "# a coding style\n")) == [1, 2], path
    # also without the file's text
    for path, n, changed in ((p, n, n <= 2) for p in ("a.py", "a.pyx", "a.pxd") for n in (1, 2, 3)):
        diff = f"--- a/{path}\n+++ b/{path}\n@@ -{n} +{n} @@\n-# coding: utf-8\n+# coding: latin-1\n"
        docs = set()
        assert code_changes(diff, lambda p: None, lambda p: None, docs) == ({path: [(n, n)]} if changed else {})
        assert docs == (set() if changed else {path})


def test_a_comment_that_moves_an_encoding_line_is_code():
    from auryn.core.test_impact import code_changes

    # a comment inserted above a line-2 declaration pushes it to line 3, where Python and Cython no longer read it
    for path in ("a.py", "a.pyx", "a.pxd"):
        old = "#!/usr/bin/env python\n# -*- coding: latin-1 -*-\nx = 1\n"
        new = "# a comment\n" + old
        diff = f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+# a comment\n"
        assert code_changes(diff, {path: old}.get, {path: new}.get) == {path: [(1, 1)]}, path
        # the declaration stays where it is read: still only a comment
        old2 = "# -*- coding: latin-1 -*-\n#\nx = 1\n"
        new2 = "# -*- coding: latin-1 -*-\n# a comment\nx = 1\n"
        diff2 = f"--- a/{path}\n+++ b/{path}\n@@ -2 +2 @@\n-#\n+# a comment\n"
        assert code_changes(diff2, {path: old2}.get, {path: new2}.get) == {}, path


def test_a_tcl_builtin_the_file_redefines_takes_data():
    from auryn.core.test_impact import inert_lines

    calls = {"catch": "catch {", "try": "try {", "if": "if {$a} {", "while": "while {$a} {",
             "for": "for {} {$a} {} {", "foreach": "foreach a $b {", "lmap": "lmap a $b {",
             "namespace": "namespace eval n {"}
    for name, call in calls.items():
        use = f"{call}\n    # one\n}}\n"
        for definition in (name, f"::n::{name}", f"ns::{name}", f"{{{name}}}", f'"::{name}"'):
            tcl = f"proc {definition} args {{\n    # a comment\n}}\n{use}"
            assert sorted(inert_lines("a.tcl", tcl)) == [2, 7], definition
        for other in (f"{name}_all", f"{name}-all", f"{name}::all", f"my{name}"):
            tcl = f"proc {other} args {{\n    # a comment\n}}\n{use}"
            assert sorted(inert_lines("a.tcl", tcl)) == [2, 5, 7], other


def test_a_tcl_builtin_an_alias_or_rename_redefines_takes_data():
    from auryn.core.test_impact import inert_lines

    use = "catch {\n    # one\n}\n"
    for name in ("catch", "::catch", "{catch}", "{::catch}", '"catch"'):
        for definition in (f"interp alias {{}} {name} {{}} sink", f"interp alias {{}} \\\n    {name} {{}} sink",
                           f"interp alias {{ }} {name} {{}} sink", f'interp alias " " {name} {{}} sink',
                           f"rename sink {name}", f"rename ::sink {name}", f"rename {{sink}} {name}",
                           f"rename sink \\\n    {name}", f"rename sink {name};"):
            at = definition.count("\n") + 3  # the `#` line
            assert sorted(inert_lines("a.tcl", f"{definition}\n{use}")) == [at + 2], definition
    for definition in ("interp alias {} other {} sink", "interp alias {} catch_all {} sink",
                       "interp alias {} other {} catch", "rename sink other", "rename sink ::other",
                       "rename sink catch-all"):
        assert sorted(inert_lines("a.tcl", f"{definition}\n{use}")) == [3, 5], definition


def test_a_parenthesized_cython_docstring_is_documentation():
    from auryn.core.test_impact import inert_lines

    docstrings = ('("doc")', '(("doc"))', '(r"doc" "more")', '(\n    "doc"  # a note\n    "more"\n    )')
    code = ('f("doc")', '("a")("b")', '"a"("b")', '"a"()', 's = ("doc")', '("doc",)', '("a", "b")', '(f"{h()}")',
            '(b"doc")', '("a" b"b")', "()", '("doc"); h()', '("doc") + s', '("doc").strip()')
    for path in ("a.pyx", "a.pxd"):
        for body in docstrings:
            end = 2 + body.count("\n")
            text = f"cdef inline int f(int x):\n    {body}\n    return x\n"
            assert sorted(inert_lines(path, text)) == [*range(2, end + 1), end + 2], body
            assert sorted(inert_lines(path, f"{body}\n")) == list(range(1, end + 1)), body
        for body in code:
            assert sorted(inert_lines(path, f"def f():\n    {body}\n")) == [3], body
        assert sorted(inert_lines(path, 'cdef extern from "x.h":\n    ("int x;")\n')) == [3]


def test_lint_attribute_change_is_not_code_but_derive_is():
    old = "#[allow(clippy::a)]\nfn f() {}\n#[derive(Debug)]\nstruct S;\n"
    new = "#[allow(\n    clippy::a,\n    clippy::b,\n)]\nfn f() {}\n#[derive(Debug, Clone)]\nstruct S;\n"
    diff = ("--- a/x.rs\n+++ b/x.rs\n@@ -1 +1,4 @@\n-#[allow(clippy::a)]\n+#[allow(\n+    clippy::a,\n"
            "+    clippy::b,\n+)]\n@@ -3 +6 @@\n-#[derive(Debug)]\n+#[derive(Debug, Clone)]\n")
    from auryn.core.test_impact import code_changes
    assert code_changes(diff, lambda p: old, lambda p: new) == {"x.rs": [(6, 6)]}


def test_rust_use_block_lines_are_imports(tmp_path):
    from auryn.core.test_impact import _only_imports

    src = "use std::{\n    fs::File,\n    os::fd::{AsFd, RawFd},\n};\n\nfn f() {}\n"
    (tmp_path / "a.rs").write_text(src)
    assert _only_imports(str(tmp_path), "a.rs", 3, 3)
    assert not _only_imports(str(tmp_path), "a.rs", 6, 6)


def test_a_failed_run_keeps_the_tests_coverage_and_reruns_it(graph, tmp_path):
    """A test that failed stopped early: its partial coverage replaces nothing, and the next
    selection runs it again whatever changed; a passing run clears that."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, {area: {"pkg/tests/test_lib.py": {5}}}, failed=[area])
    assert ["test_area", "helper"] in _covers(graph)
    assert test_impact.select_tests(graph, {}).tests == {area: ["failed last run"]}
    test_impact.ingest_coverage(graph, {area: {"pkg/lib.py": {2, 6}, "pkg/tests/test_lib.py": {5}}})
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_test_skipped_when_recorded_runs_until_a_recording_sees_it_run(graph, tmp_path):
    """A test every case of which was skipped (a platform, a missing dependency) ran none of what it
    tests: no change can be told to need it, so every selection runs it -- the test jobs may have
    what the recording lacked. A run that sees it run clears that."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, COVERAGE)
    test_impact.ingest_coverage(graph, {area: {}}, unmeasured=[area])
    assert test_impact.select_tests(graph, {}).tests == {area: ["skipped when recorded"]}
    assert ["test_area", "helper"] in _covers(graph)  # a skip ran nothing: its earlier coverage stays
    # marked by its id without a parameter case: every case of it was skipped
    test_impact.ingest_coverage(graph, {area + "[1]": {}}, unmeasured=[area])
    assert test_impact.select_tests(graph, {}).tests == {area: ["skipped when recorded"]}
    # a resync rebuilding its file keeps the mark
    snap = test_impact.snapshot_coverage(graph)
    graph.query("MATCH (t:Entity) WHERE t.is_test = true REMOVE t.is_test, t.test_ids, t.last_skipped")
    test_impact.restore_coverage(graph, snap)
    assert test_impact.select_tests(graph, {}).tests == {area: ["skipped when recorded"]}
    test_impact.ingest_coverage(graph, {area: COVERAGE[area]})
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_test_disabled_outright_is_not_rerun(graph, tmp_path):
    """`pytest.mark.skip` / `@Disabled` switch a test off everywhere: its skip says nothing of what
    the recording's environment lacked, so it isn't run on every pull request. A conditional skip
    (`skipif`) is; so is one whose class is disabled only conditionally."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, COVERAGE)
    for decorators, rerun in ((["pytest.mark.skip(reason='broken')"], False), (["unittest.skip('x')"], False),
                              (["pytest.mark.skipif(sys.platform == 'win32', reason='posix')"], True),
                              (["pytest.mark.parametrize('x', [1])"], True),
                              (["skip"], True)):  # a bare name may alias a conditional skip
        graph.query("MATCH (t:Entity) WHERE t.name = 'test_area' SET t.decorators = $d", {"d": decorators})
        test_impact.ingest_coverage(graph, {area: {}}, unmeasured=[area])
        assert (area in test_impact.select_tests(graph, {}).tests) is rerun, decorators
    graph.query("MATCH (t:Entity) WHERE t.name = 'test_area' REMOVE t.decorators SET t.annotations = ['Disabled']")
    test_impact.ingest_coverage(graph, {area: {}}, unmeasured=[area])
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_skipped_mark_goes_only_when_every_id_of_the_test_ran(graph, tmp_path):
    """One node can stand for several runner ids (a test method inherited by two subclasses). One
    of them skipped keeps the mark until a run sees each id run: a run of the other one only, or
    a run seen in the junit report with no coverage context of its own, says nothing of the first."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, COVERAGE)
    graph.query("MATCH (t:Entity) WHERE t.name = 'test_area' SET t.test_ids = [$a, $b]",
                {"a": area, "b": area + "_gpu"})
    test_impact.ingest_coverage(graph, {area: {}}, unmeasured=[area])
    assert test_impact.select_tests(graph, {}).tests == {area: ["skipped when recorded"],
                                                         area + "_gpu": ["skipped when recorded"]}
    # `area` ran again, but not `area_gpu`, whose own run is unknown: the mark stays
    graph.query("MATCH (t:Entity) WHERE t.name = 'test_area' SET t.test_ids = [$a, $b]",
                {"a": area, "b": area + "_gpu"})
    test_impact.ingest_coverage(graph, {area: COVERAGE[area]}, measured=[area])
    assert area in test_impact.select_tests(graph, {}).tests
    # both seen to run, one with no coverage context of its own: the mark goes
    test_impact.ingest_coverage(graph, {area: COVERAGE[area]}, measured=[area, area + "_gpu"])
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_skipped_test_seen_to_run_without_coverage_loses_its_mark(graph, tmp_path):
    """A test that ran none of the project's code has no coverage context, so it is not in the
    coverage: its junit outcome (`measured`) still clears a skipped mark."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, COVERAGE)
    test_impact.ingest_coverage(graph, {area: {}}, unmeasured=[area])
    assert test_impact.select_tests(graph, {}).tests == {area: ["skipped when recorded"]}
    test_impact.ingest_coverage(graph, {}, measured=[area])
    assert test_impact.select_tests(graph, {}).tests == {}
    # two runners: one skipped it, the other ran it -- it ran
    test_impact.ingest_coverage(graph, {area: COVERAGE[area]}, unmeasured=[area], measured=[area])
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_run_skipping_one_id_of_an_inherited_test_keeps_its_coverage(graph, tmp_path):
    """Two subclasses share a test method (one node, two runner ids). A run that ran one and skipped
    the other adds the one's coverage; what the other covered when it last ran stays."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS + "\n\nclass TestMore(TestShapes):\n    pass\n")
    repo.git.add(A=True)
    repo.index.commit("sub", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    base, sub = "pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::TestMore::test_perimeter"
    test_impact.ingest_coverage(graph, {base: COVERAGE[base], sub: COVERAGE[base]}, measured=[base, sub])
    assert ["test_perimeter", "perimeter"] in _covers(graph)
    # iterators, as a caller may pass them: each is read more than once
    test_impact.ingest_coverage(graph, {base: {"pkg/tests/test_lib.py": {10}}, sub: {}},
                                unmeasured=iter([sub]), measured=iter([base]))
    assert ["test_perimeter", "perimeter"] in _covers(graph)
    assert sub in test_impact.select_tests(graph, {}).tests
    # both ran: the run replaces what they covered
    test_impact.ingest_coverage(graph, {base: {"pkg/tests/test_lib.py": {10}}, sub: {"pkg/tests/test_lib.py": {10}}},
                                measured=[base, sub])
    assert ["test_perimeter", "perimeter"] not in _covers(graph)


def test_coverage_follows_a_function_whose_id_changed(graph, tmp_path):
    """Some languages put the signature in a function's id: changing it rebuilds the node under a
    new id. Its coverage moves to the one function of that name left in the same file."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    snap = test_impact.snapshot_coverage(graph)
    graph.query("MATCH (f {name: 'helper'})<-[c:COVERS]-() DELETE c")
    graph.query("MATCH (f {name: 'helper'}) SET f.id = f.id + '(int)'")
    test_impact.restore_coverage(graph, snap)
    assert ["test_area", "helper"] in _covers(graph)


def test_coverage_follows_a_rust_function_whose_signature_changed(graph, tmp_path):
    """Rust ids carry the signature: a resync that changes it must carry the coverage over."""
    root = tmp_path / "rs"
    (root / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text('[package]\nname = "rs"\nversion = "0.1.0"\n')
    lib = "pub fn f(x: u32) -> u32 {\n    x + 1\n}\n\n#[test]\nfn t() {\n    assert_eq!(f(1), 2);\n}\n"
    (root / "src" / "lib.rs").write_text(lib)
    repo = git.Repo.init(root)
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("a", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"src/lib.rs::t": {"src/lib.rs": {2, 7}}}, source_root=str(root))
    assert ["t", "f"] in _covers(graph)
    (root / "src" / "lib.rs").write_text(lib.replace("x: u32", "x: u64").replace("-> u32", "-> u64"))
    repo.git.add(A=True)
    repo.index.commit("b", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    assert ["t", "f"] in _covers(graph)



def test_a_new_test_named_test_and_a_digit_is_selected(graph, tmp_path):
    """Runners collect any `test*` name: `test25_long` is a test, new ones must run."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS + "\n\nclass TestMore:\n    def test25_long(self):\n        pass\n")
    repo.git.add(A=True)
    repo.index.commit("t", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    n = len(TESTS.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(n + 3, n + 5)]})
    assert "pkg/tests/test_lib.py::TestMore::test25_long" in sel.tests


def test_order_dependent_coverage(graph, tmp_path):
    """Two coverage runs in different orders. `helper` is credited to tests in different files: it
    runs once per process, and a change to it runs everything -- also after a resync rebuilt its
    file. `perimeter` is credited to different tests of the same file (shared class/module setup):
    a change to it runs that file's tests."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    area, perim = "pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter"
    other = "pkg/tests/test_other.py::test_x"
    first = {area: {"pkg/lib.py": {2, 6}}, perim: {"pkg/lib.py": {15}}, other: {}}
    second = {area: {"pkg/lib.py": {6, 15}}, perim: {"pkg/lib.py": set()}, other: {"pkg/lib.py": {2}}}
    flagged = test_impact.mark_order_dependent(graph, first, second)
    assert [f.rsplit(".", 1)[-1] for f in flagged["process"]] == ["helper(x)"]
    assert [f.rsplit(".", 1)[-1] for f in flagged["scope"]] == ["perimeter(w,h)"]
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == ["pkg/lib.py"]
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(15, 15)]})
    assert sel.run_all == [] and sorted(sel.tests) == [perim, area]
    (root / "pkg" / "lib.py").write_text(LIB.replace("return x + 1", "return x + 2"))
    repo.git.add(A=True)
    repo.index.commit("edit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == ["pkg/lib.py"]
    assert sorted(test_impact.select_tests(graph, {"pkg/lib.py": [(15, 15)]}).tests) == [perim, area]


def test_code_every_test_depends_on_runs_them_all(graph, tmp_path):
    """Coverage's `everywhere` (code run at import, outside any test) flags its functions once,
    rather than a COVERS edge from every test: a change to one runs every test."""
    root, _repo_ = _repo(tmp_path)
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, COVERAGE, everywhere={"pkg/lib.py": {2, 6}})
    assert rep.everywhere == 2
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == ["pkg/lib.py"]
    # two of its functions changed: the file is listed once
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2), (6, 6)]}).run_all == ["pkg/lib.py"]
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(15, 15)]}).run_all == []


def test_a_whole_suite_run_recomputes_what_runs_at_import(graph, tmp_path):
    """A complete run sees all the code that runs at import: a function it no longer shows there
    loses its flag (a graph recorded by an older version, or code no longer run at import). A run
    of part of the suite keeps it, and so does a flag two runs in different orders set."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={"pkg/lib.py": {2}}, complete=True)
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == ["pkg/lib.py"]
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={})  # part of the suite
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == ["pkg/lib.py"]
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={}, complete=True)
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == []
    assert graph.query("MATCH (f {name: 'helper'}) RETURN f.is_test").result_set == [[None]]
    # a flag an older version set says nothing of where it came from: kept
    graph.query("MATCH (f {name: 'perimeter'}) SET f._order_dependent = true, f.is_test = false")
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={}, complete=True)
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(15, 15)]}).run_all == ["pkg/lib.py"]
    # flagged by two runs in different orders: kept by a complete run, also after a resync
    area, other = "pkg/tests/test_lib.py::test_area", "pkg/tests/test_other.py::test_x"
    test_impact.mark_order_dependent(graph, {area: {"pkg/lib.py": {2}}, other: {}},
                                     {area: {}, other: {"pkg/lib.py": {2}}})
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={"pkg/lib.py": {2}}, complete=True)  # and at import
    (root / "pkg" / "lib.py").write_text(LIB.replace("return x + 1", "return x + 2"))
    repo.git.add(A=True)
    repo.index.commit("edit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={}, complete=True)
    assert test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}).run_all == ["pkg/lib.py"]


def test_a_module_test_and_a_same_named_method_resolve_apart(graph, tmp_path):
    """`file::test_x` is the module-level test even when a test class in the file has a `test_x`."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS + "\n\ndef test_perimeter():\n    assert perimeter(2, 2) == 8\n")
    repo.git.add(A=True)
    repo.index.commit("dup", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, {"pkg/tests/test_lib.py::test_perimeter": {"pkg/lib.py": {15}}})
    assert rep.unresolved == []
    assert graph.query("MATCH (t {is_test: true}) RETURN t.qualified_name").result_set == [
        ["pkg.tests.test_lib.test_perimeter"]]


def test_shared_setup_selects_the_tests_no_coverage_run_saw(graph, tmp_path):
    """A change to setup shared by a file's tests selects every test of that file, also the ones the
    coverage run skipped or whose own body ran no project code -- they still run the setup -- and
    the methods a subclass in the file inherits."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(
        TESTS + "\n\nclass TestSkipped(TestShapes):\n    def test_skipped(self):\n        pass\n")
    repo.git.add(A=True)
    repo.index.commit("more", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    area, perim = "pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter"
    test_impact.mark_order_dependent(graph, {area: {"pkg/lib.py": {6}}, perim: {"pkg/lib.py": {15}}},
                                     {area: {"pkg/lib.py": {6, 15}}, perim: {"pkg/lib.py": set()}})
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(15, 15)]})
    assert sorted(sel.tests) == [perim, "pkg/tests/test_lib.py::TestSkipped::test_perimeter",
                                 "pkg/tests/test_lib.py::TestSkipped::test_skipped", area]


def test_an_inherited_test_resolves_by_the_classs_mro(graph, tmp_path):
    """`Sub::test_x` with several bases defining `test_x` is the first one in the MRO."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_mro.py").write_text(
        "from pkg.lib import area\n\n\nclass Base:\n    def test_x(self):\n        assert area(1) == 1\n\n\n"
        "class Mid(Base):\n    def test_x(self):\n        assert area(2) == 4\n\n\n"
        "class Other:\n    def test_x(self):\n        pass\n\n\n"
        "class TestSub(Mid, Other):\n    pass\n")
    repo.git.add(A=True)
    repo.index.commit("mro", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, {"pkg/tests/test_mro.py::TestSub::test_x": {"pkg/lib.py": {6}}})
    assert rep.unresolved == []
    assert graph.query("MATCH (t {is_test: true}) RETURN t.qualified_name").result_set == [
        ["pkg.tests.test_mro.Mid.test_x"]]


def test_coverage_manifest_reads_lcov_cobertura_and_go_files(tmp_path):
    """One test per coverage file, in whichever standard format its tool writes; files outside the
    repository (dependencies, the standard library) are dropped."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "lib.py").write_text("x\n" * 20)
    (tmp_path / "go.mod").write_text("module example.com/m\n")
    lcov = tmp_path / "a.info"
    lcov.write_text(f"TN:\nSF:{tmp_path}/pkg/lib.py\nDA:2,1\nDA:3,0\nDA:5,4\nend_of_record\n"
                    "SF:/usr/lib/python3/os.py\nDA:1,1\nend_of_record\n")
    cob = tmp_path / "b.xml"
    cob.write_text(textwrap.dedent(f"""\
        <?xml version="1.0" ?>
        <coverage><sources><source>{tmp_path}/pkg</source></sources><packages><package><classes>
          <class filename="lib.py"><lines><line number="6" hits="1"/><line number="7" hits="0"/></lines></class>
        </classes></package></packages></coverage>
        """))
    gop = tmp_path / "c.cov"
    gop.write_text("mode: set\nexample.com/m/a/a.go:3.10,5.2 1 1\n")
    man = tmp_path / "m.json"
    man.write_text(json.dumps({"t::a": "a.info", "t::b": str(cob), "t::c": ["c.cov", "a.info"]}))
    assert test_impact.read_coverage_manifest(str(man), str(tmp_path)) == {
        "t::a": {"pkg/lib.py": {2, 5}},
        "t::b": {"pkg/lib.py": {6}},
        "t::c": {"a/a.go": {3, 4, 5}, "pkg/lib.py": {2, 5}},
    }


def test_the_runners_test_list_in_each_format(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/m\n")
    pytest_out = ("pkg/tests/test_lib.py::test_area\npkg/tests/test_lib.py::TestShapes::test_perimeter[1]\n"
                  "\n2 tests collected in 0.01s\n")
    assert test_impact.read_test_list(pytest_out, str(tmp_path)) == [
        "pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter[1]"]
    go_out = "TestA\nExampleB\nok  \texample.com/m/a\t0.01s\n?   \texample.com/m/b\t[no test files]\nTestRoot\nok  \texample.com/m\t0.01s\n"
    assert test_impact.read_test_list(go_out, str(tmp_path)) == ["a::TestA", "a::ExampleB", ".::TestRoot"]
    # cargo: a module in its own file is followed there; an inline `mod tests {}` stays in the id
    crate = tmp_path / "crates" / "my-lib"
    (crate / "src" / "store").mkdir(parents=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "my-lib"\n')
    (crate / "src" / "lib.rs").write_text("mod store;\n#[cfg(test)]\nmod tests {\n}\n")
    (crate / "src" / "store.rs").write_text("mod btree;\n")
    (crate / "src" / "store" / "btree.rs").write_text("#[cfg(test)]\nmod tests {\n}\n")
    cargo_out = ("     Running unittests src/lib.rs (target/debug/deps/my_lib-0123abcd)\n"
                 "tests::top: test\nstore::btree::tests::merge: test\nbench_x: bench\n\n"
                 "   Doc-tests my_lib\nsrc/lib.rs - f (line 3): test\n")
    assert test_impact.read_test_list(cargo_out, str(tmp_path)) == [
        "crates/my-lib/src/lib.rs::tests::top", "crates/my-lib/src/store/btree.rs::tests::merge"]
    assert test_impact.read_test_list("# a comment\nspec/a.test.js::adds\n\n", str(tmp_path), "ids") == [
        "spec/a.test.js::adds"]


def test_the_runners_list_says_which_functions_are_tests(graph, tmp_path):
    """With the runner's list, a new test runs under every id the runner gives it (each subclass
    that inherits it, without walking the class graph); a test-named helper the runner does not
    collect is code, not a test; a listed test with no function in the graph runs when its file
    changes."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(
        TESTS + "\n\nclass TestMore(TestShapes):\n    pass\n\n\ndef test_helper_not_collected():\n    pass\n")
    repo.git.add(A=True)
    repo.index.commit("sub", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    listed = ["pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter",
              "pkg/tests/test_lib.py::TestMore::test_perimeter", "spec/ui.test.js::renders"]
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(10, 10)]}, test_list=listed)
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestMore::test_perimeter",
                                 "pkg/tests/test_lib.py::TestShapes::test_perimeter"]
    n = len(TESTS.splitlines())
    helper = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(n + 7, n + 8)]}, test_list=listed)
    # not a test itself: nothing calls it, and no coverage run measured the test file, so the tests
    # beside it run instead
    assert "pkg/tests/test_lib.py::test_helper_not_collected" not in helper.tests
    assert set(helper.tests) <= set(listed) and helper.tests and len(helper.uncovered) == 1  # still flagged
    assert "pkg/tests/test_lib.py::test_helper_not_collected" in test_impact.select_tests(
        graph, {"pkg/tests/test_lib.py": [(n + 7, n + 8)]}).tests  # guessed from its name, without the list
    js = test_impact.select_tests(graph, {"spec/ui.test.js": [(3, 3)]}, test_list=listed)
    assert "spec/ui.test.js::renders" in js.tests and js.unlisted_tests == ["spec/ui.test.js::renders"]


def test_a_list_speaks_only_for_its_own_languages(graph, tmp_path):
    """A repository with two runners where only one lists its tests: the other language's new tests
    are still recognised by their names."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS + "\n\ndef test_new():\n    pass\n")
    repo.git.add(A=True)
    repo.index.commit("t", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    n = len(TESTS.splitlines())
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(n + 3, n + 4)]},
                                   test_list=["lib/src/lib.rs::tests::adds"])  # cargo's list only
    assert "pkg/tests/test_lib.py::test_new" in sel.tests


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))


def test_the_runners_list_marks_tests_in_the_graph(graph, tmp_path):
    """Listed functions are marked as tests with no coverage at all; a function marked before that
    the runner no longer lists stops being a test and loses its COVERS edges."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    rep = test_impact.mark_tests(graph, ["pkg/tests/test_lib.py::test_area"], str(root))
    assert (rep.marked, rep.unmarked) == (1, ["pkg/tests/test_lib.py::TestShapes::test_perimeter"])
    assert sorted(graph.query("MATCH (t) WHERE t.is_test = true RETURN t.name").result_set) == [["test_area"]]
    assert _covers(graph) == [["test_area", "area"], ["test_area", "helper"]]
    # marked without coverage: an edit to it selects it
    test_impact.mark_tests(graph, ["pkg/tests/test_lib.py::test_area",
                                   "pkg/tests/test_lib.py::TestShapes::test_perimeter"], str(root))
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(10, 10)]})
    assert list(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter"]
    # the list of only some runners (`coverage collect --runner`): the others' tests stay tests
    test_impact.ingest_coverage(graph, COVERAGE)
    rep = test_impact.mark_tests(graph, ["pkg/tests/test_lib.py::test_area"], str(root), unmark=False)
    assert (rep.marked, rep.unmarked) == (1, [])
    assert sorted(graph.query("MATCH (t) WHERE t.is_test = true RETURN t.name").result_set) == [
        ["test_area"], ["test_perimeter"]]
    assert ["test_perimeter", "perimeter"] in _covers(graph)
    # ...and a test's ids from the runners not run (another runner lists it under its own id) stay
    graph.query("MATCH (t {name: 'test_area'}) SET t.test_ids = ['other-runner::area', 'pkg/tests/test_lib.py::test_area']")
    test_impact.mark_tests(graph, ["pkg/tests/test_lib.py::test_area"], str(root), unmark=False)
    assert graph.query("MATCH (t {name: 'test_area'}) RETURN t.test_ids").result_set == [
        [["other-runner::area", "pkg/tests/test_lib.py::test_area"]]]


def test_a_renamed_or_deleted_test_is_reported_with_the_code_it_leaves_untested(graph, tmp_path):
    """Add, change, rename, delete. A rename that keeps the code keeps the test's marks and coverage
    under its new name; a rename with an edit is the old test removed and a new one added: the new
    name runs, the old id is never passed on, and the functions only the removed test ran are
    flagged until coverage is next ingested."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    tests = root / "pkg" / "tests" / "test_lib.py"
    # renamed, same code: still the same test, with its coverage
    tests.write_text(TESTS.replace("def test_area():", "def test_area_renamed():"))
    _commit(repo, "rename")
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(6, 6)]})
    assert list(sel.tests) == ["pkg/tests/test_lib.py::test_area_renamed"] and sel.removed_tests == {}
    # renamed and edited: removed + new
    tests.write_text(TESTS.replace("def test_area():\n    assert area(1, 2) == 4",
                                   "def test_area_v2():\n    assert area(2, 2) == 8"))
    _commit(repo, "rename+edit")
    _ingest(graph, root)
    listed = ["pkg/tests/test_lib.py::test_area_v2", "pkg/tests/test_lib.py::TestShapes::test_perimeter"]
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(4, 5)]}, test_list=listed)
    assert list(sel.tests) == ["pkg/tests/test_lib.py::test_area_v2"]
    assert list(sel.removed_tests) == ["pkg/tests/test_lib.py::test_area_renamed"]
    assert sorted(i.rsplit(".", 1)[-1] for i in sel.uncovered) == ["area(w,h)", "helper(x)"]
    # the stamp outlives another resync, and goes once coverage is ingested again
    _ingest(graph, root)
    assert list(test_impact.select_tests(graph, {}).removed_tests) == ["pkg/tests/test_lib.py::test_area_renamed"]
    # part of the suite's coverage (`coverage collect --tests`): only the functions it ran stop
    # waiting -- helper, which no test ran here, is still reported
    test_impact.ingest_coverage(graph, {"pkg/tests/test_lib.py::test_area_v2": {"pkg/lib.py": {6}}})
    removed = test_impact.select_tests(graph, {}).removed_tests
    assert [(r, [f.rsplit(".", 1)[-1] for f in fs]) for r, fs in removed.items()] == [
        ("pkg/tests/test_lib.py::test_area_renamed", ["helper(x)"])]
    # the whole suite's: all of them
    test_impact.ingest_coverage(graph, {"pkg/tests/test_lib.py::test_area_v2": {"pkg/lib.py": {6}}}, complete=True)
    assert test_impact.select_tests(graph, {}).removed_tests == {}
    # deleted: its id is gone from what runs, and reported
    tests.write_text(tests.read_text().split("class TestShapes")[0])
    _commit(repo, "delete")
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(6, 6)]})
    assert list(sel.removed_tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter"]
    assert "pkg/tests/test_lib.py::TestShapes::test_perimeter" not in sel.tests
    assert any(i.endswith("perimeter(w,h)") for i in sel.uncovered)


def test_renamed_moved_and_resigned_code_keeps_its_coverage(graph, tmp_path):
    """A covered function renamed (its recursive call too), its signature changed, or a test moved
    to another file: the coverage follows the code."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    lib = root / "pkg" / "lib.py"
    lib.write_text(LIB.replace("def helper(x):", "def plus_one(x):").replace("helper(w)", "plus_one(w)"))
    _commit(repo, "rename a covered function")
    _ingest(graph, root)
    assert _covers(graph) == [["test_area", "area"], ["test_area", "plus_one"], ["test_perimeter", "perimeter"]]
    lib.write_text(lib.read_text().replace("def plus_one(x):\n    return x + 1", "def plus_one(y):\n    return y + 1"))
    _commit(repo, "signature")
    _ingest(graph, root)
    assert ["test_area", "plus_one"] in _covers(graph)
    # the test moves to a file of its own
    (root / "pkg" / "tests" / "test_lib.py").write_text(TESTS.split("class TestShapes")[0])
    (root / "pkg" / "tests" / "test_shapes.py").write_text("from pkg.lib import perimeter\n\n\nclass TestShapes" +
                                                           TESTS.split("class TestShapes")[1])
    _commit(repo, "move")
    _ingest(graph, root)
    assert ["test_perimeter", "perimeter"] in _covers(graph)
    marks = dict(graph.query("MATCH (t) WHERE t.is_test = true RETURN t.name, t.test_ids").result_set)
    assert marks["test_perimeter"] == ["pkg/tests/test_shapes.py::TestShapes::test_perimeter"]
    assert test_impact.select_tests(graph, {}).removed_tests == {}


def test_parameters_holding_double_colons_stay_with_their_test():
    # marshmallow's test_invalid_ip_deserialization[ff::aa:1::2], click's ANSI-sequence params
    split = test_impact._split_runner_id
    assert split("tests/t.py::C::test_ip[ff::aa:1::2]") == ("tests/t.py", ["C", "test_ip"])
    assert split("tests/t.py::test_ansi[\x1b[1;38:2::255:0:0m]") == ("tests/t.py", ["test_ansi"])
    assert split("tests/t.py::test_x[a-b]") == ("tests/t.py", ["test_x"])
    assert split("pkg/dir::TestX") == ("pkg/dir", ["TestX"])
    assert split("src/lib.rs::tests::it_works") == ("src/lib.rs", ["tests", "it_works"])


def test_body_hash():
    h = test_impact.body_hash
    assert h("def f(n):\n    return f(n - 1)", "f") == h("def g(n):\n  return g(n - 1)", "g")
    assert h("def f(n):\n    return n", "f") != h("def f(n):\n    return n + 1", "f")
    assert h("def f(n): return fx(n)", "f") != h("def g(n): return gx(n)", "g")  # only whole names
    assert -2**63 <= h("x", "x") < 2**63 and h("", "f") is None


def test_ids_the_runner_does_not_list_are_left_out(graph, tmp_path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2), (15, 15)]},
                                   test_list=["pkg/tests/test_lib.py::test_area"])
    assert (list(sel.tests), sel.not_listed) == (["pkg/tests/test_lib.py::test_area"],
                                                 ["pkg/tests/test_lib.py::TestShapes::test_perimeter"])


def test_lcov_drops_files_the_run_never_loaded(tmp_path):
    """c8 --all (v8-to-istanbul) reports every file the run never loaded under one stand-in function,
    `(empty-report)`, never run; the lines a `c8 ignore` comment covers still come out as hit. Those
    are no executions: the file is dropped, from one test's file and from a per-test LCOV file."""
    (tmp_path / "src").mkdir()
    for name in ("used.js", "unused.js"):
        (tmp_path / "src" / name).write_text("x\n" * 20)
    report = (f"TN:{{t}}\nSF:{tmp_path}/src/unused.js\nFN:1,(empty-report)\nFNF:1\nFNH:0\n"
              "FNDA:0,(empty-report)\nDA:1,0\nDA:7,1\nDA:8,1\nLF:3\nLH:2\nend_of_record\n"
              f"TN:{{t}}\nSF:{tmp_path}/src/used.js\nFN:2,f\nFNDA:1,f\nDA:2,1\nDA:3,1\nDA:4,0\nend_of_record\n")
    one = tmp_path / "one.info"
    one.write_text(report.format(t=""))
    assert test_impact.read_coverage_file(str(one), test_impact._RepoPaths(str(tmp_path))) == {"src/used.js": {2, 3}}
    named = tmp_path / "named.info"
    named.write_text(report.format(t="t1") + report.format(t="t2").removesuffix("end_of_record\n"))
    assert test_impact.read_lcov_tests(str(named), str(tmp_path)) == {
        "t1": {"src/used.js": {2, 3}}, "t2": {"src/used.js": {2, 3}}}  # (t2's record has no end_of_record)
    # a test that loaded none of the repository's files still ran: it is there, with nothing
    only = tmp_path / "only.info"
    only.write_text(report.format(t="t3").split("TN:t3\nSF:" + str(tmp_path) + "/src/used.js")[0])
    assert test_impact.read_lcov_tests(str(only), str(tmp_path)) == {"t3": {}}


def test_lcov_the_line_declaring_a_function_that_never_ran_is_not_run(tmp_path):
    """V8's coverage (c8) counts the line declaring a function as run when its module loads: a test
    that never called `mul` doesn't run it. A line where a function that ran starts too still
    counts, and two functions of one name are told apart by their order."""
    (tmp_path / "lib.js").write_text("x\n" * 20)
    f = tmp_path / "c8.info"
    f.write_text(f"TN:\nSF:{tmp_path}/lib.js\nFN:1,add\nFN:4,mul\nFN:7,print\nFN:9,print\nFN:12,a\nFN:12,b\n"
                 "FNDA:1,add\nFNDA:0,mul\nFNDA:0,print\nFNDA:3,print\nFNDA:0,a\nFNDA:1,b\n"
                 "DA:1,1\nDA:2,1\nDA:4,1\nDA:5,0\nDA:7,1\nDA:8,0\nDA:9,1\nDA:10,3\nDA:12,1\nDA:15,1\nend_of_record\n")
    assert test_impact.read_coverage_file(str(f), test_impact._RepoPaths(str(tmp_path))) == {
        "lib.js": {1, 2, 9, 10, 12, 15}}
    # a name holding a comma (and LCOV 2's end line): matched whole
    g = tmp_path / "comma.info"
    g.write_text(f"SF:{tmp_path}/lib.js\nFN:1,3,a,b\nFN:4,b\nFNDA:1,a,b\nFNDA:0,b\nDA:1,1\nDA:4,1\nend_of_record\n")
    assert test_impact.read_coverage_file(str(g), test_impact._RepoPaths(str(tmp_path))) == {"lib.js": {1}}
    # Python: a nested `def` line runs in its enclosing function, whether or not the nested one ran
    (tmp_path / "lib.py").write_text("x\n" * 20)
    h = tmp_path / "py.info"
    h.write_text(f"SF:{tmp_path}/lib.py\nFN:1,outer\nFN:2,inner\nFNDA:1,outer\nFNDA:0,inner\nDA:1,1\nDA:2,1\nDA:3,0\n"
                 "DA:4,1\nend_of_record\n")
    assert test_impact.read_coverage_file(str(h), test_impact._RepoPaths(str(tmp_path))) == {"lib.py": {1, 2, 4}}


def test_one_lcov_file_with_test_names(tmp_path):
    (tmp_path / "a.py").write_text("x\n" * 9)
    f = tmp_path / "all.info"
    f.write_text("TN:t::one\nSF:a.py\nDA:1,1\nDA:2,0\nend_of_record\nTN:t::two\nSF:a.py\nDA:3,2\nend_of_record\n")
    assert test_impact.read_lcov_tests(str(f), str(tmp_path)) == {"t::one": {"a.py": {1}}, "t::two": {"a.py": {3}}}
    f.write_text("TN:\nSF:a.py\nDA:1,1\nend_of_record\n")
    with pytest.raises(ValueError):
        test_impact.read_lcov_tests(str(f), str(tmp_path))
    # beside named records too: what the unnamed one ran would be missing from some test
    f.write_text("TN:t::one\nSF:a.py\nDA:1,1\nend_of_record\nTN:\nSF:a.py\nDA:3,1\nend_of_record\n")
    with pytest.raises(ValueError, match="1 LCOV records carry no test name"):
        test_impact.read_lcov_tests(str(f), str(tmp_path))
    # a record with no TN: line at all does not inherit the name of the record before it
    f.write_text("TN:t::one\nSF:a.py\nDA:1,1\nend_of_record\nSF:a.py\nDA:3,1\nend_of_record\n")
    with pytest.raises(ValueError, match="1 LCOV records carry no test name"):
        test_impact.read_lcov_tests(str(f), str(tmp_path))


def test_a_go_test_and_function_renamed_keep_their_coverage(graph, tmp_path):
    root = tmp_path / "m"
    root.mkdir()
    (root / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    (root / "lib.go").write_text(GO_LIB)
    (root / "lib_test.go").write_text(GO_TEST)
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    _commit(repo, "init")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {".::TestArea": {"lib.go": {4, 8}}})
    (root / "lib.go").write_text(GO_LIB.replace("Helper", "PlusOne"))
    (root / "lib_test.go").write_text(GO_TEST.replace("TestArea", "TestAreaOfRect"))
    _commit(repo, "rename")
    _ingest(graph, root)
    assert _covers(graph) == [["TestAreaOfRect", "Area"], ["TestAreaOfRect", "PlusOne"]]
    sel = test_impact.select_tests(graph, {"lib.go": [(4, 4)]})
    assert list(sel.tests) == [".::TestAreaOfRect"] and sel.removed_tests == {}


def test_a_commit_resync_snapshots_only_the_changed_files_coverage(graph, tmp_path, monkeypatch):
    """Resyncing a repository commit to commit reads back only the coverage of the files the commit
    changed (re-reading every edge was most of a sync); coverage of a rebuilt file comes back."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "other.py").write_text("def other():\n    return 0\n")
    repo.git.add(A=True)
    repo.index.commit("other", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    writer, cache = GraphWriter(graph), tmp_path / "cache"
    ingest.ingest_repository(writer, str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    cov = dict(COVERAGE, **{"pkg/tests/test_lib.py::test_area": {**COVERAGE["pkg/tests/test_lib.py::test_area"],
                                                               "pkg/other.py": {2}}})
    test_impact.ingest_coverage(graph, cov)
    before = _covers(graph)
    (root / "pkg" / "lib.py").write_text(LIB + "\n\ndef extra():\n    return 3\n")
    repo.git.commit("-am", "extra", author="T <t@example.com>")
    seen = []
    real = coverage_graph.snapshot_coverage
    monkeypatch.setattr(coverage_graph, "snapshot_coverage", lambda g, paths=None: seen.append(paths) or real(g, paths))
    ingest.ingest_repository(writer, str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    assert seen == [{"pkg/lib.py"}]
    assert _covers(graph) == before


def test_test_data_and_build_files_are_not_documentation(graph, tmp_path):
    """A `.txt` is not prose by its suffix: a fixture a test reads, `requirements.txt` and
    `CMakeLists.txt` select tests; in a folder of tests or test data no suffix makes a file docs."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    both = ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]
    for path in ("pkg/tests/fixtures/expected.txt", "pkg/tests/data/notes.md", "pkg/tests/fixtures/LICENSE"):
        assert sorted(test_impact.select_tests(graph, {path: [(1, 1)]}).tests) == both, path
    for path in ("requirements.txt", "CMakeLists.txt"):
        assert test_impact.select_tests(graph, {path: [(1, 1)]}).run_all == [path], path
    for path in ("README.md", "docs/guide.txt", "docs/logo.png", "CHANGELOG", "pkg/README.txt", "notes.rst"):
        sel = test_impact.select_tests(graph, {path: [(1, 1)]})
        assert (sel.tests, sel.run_all) == ({}, []), path


def test_a_go_build_directive_is_code_and_selects_its_package():
    """`//go:build` decides whether the file is compiled at all: a change to it is not a comment,
    and selects every test of the package (`BUILD_CONSTRAINTS`). An ordinary comment stays inert."""
    old = {"p/x.go": "//go:build linux\n\npackage p\n\n// F does f.\nfunc F() {}\n"}
    new = {"p/x.go": "//go:build windows\n\npackage p\n\n// F does g.\nfunc F() {}\n"}
    diff = ("--- a/p/x.go\n+++ b/p/x.go\n@@ -1 +1 @@\n-//go:build linux\n+//go:build windows\n"
            "@@ -5 +5 @@\n-// F does f.\n+// F does g.\n")
    got = test_impact.code_changes(diff, old.get, new.get)
    assert got == {"p/x.go": [(1, 1), test_impact.BUILD_CONSTRAINTS]}
    plus = "--- a/p/x.go\n+++ b/p/x.go\n@@ -1 +1 @@\n-// +build linux\n+// +build windows\n"
    assert test_impact.BUILD_CONSTRAINTS in test_impact.code_changes(plus, lambda p: None, lambda p: None)["p/x.go"]


def test_a_go_build_constraint_change_selects_the_whole_package(graph, tmp_path):
    root = tmp_path / "m"
    root.mkdir()
    (root / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    (root / "lib.go").write_text(GO_LIB)
    (root / "lib_test.go").write_text(GO_TEST + "\nfunc TestOther(t *testing.T) {}\n")
    (root / "plat.go").write_text("//go:build linux\n\npackage m\n\nfunc Plat() int {\n\treturn 1\n}\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    _commit(repo, "init")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {".::TestArea": {"lib.go": {4, 8}}, ".::TestOther": {}})
    sel = test_impact.select_tests(graph, {"plat.go": [(1, 1), test_impact.BUILD_CONSTRAINTS]})
    assert sorted(sel.tests) == [".::TestArea", ".::TestOther"]


def test_quoted_and_tab_terminated_diff_paths_are_read():
    """git quotes a non-ASCII path C-style and ends one holding a space with a tab: both must name
    the file, or its hunks are dropped."""
    from auryn.core.impact import parse_unified_diff

    diff = ('diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n--- "a/caf\\303\\251.py"\n'
            '+++ "b/caf\\303\\251.py"\n@@ -1 +1 @@\n-a = 1\n+a = 2\n'
            "diff --git a/test space.py b/test space.py\n--- a/test space.py\t\n+++ b/test space.py\t\n"
            "@@ -2 +2 @@\n-b = 1\n+b = 2\n")
    assert parse_unified_diff(diff)[0] == {"café.py": [(1, 1)], "test space.py": [(2, 2)]}
    assert test_impact.code_changes(diff, lambda p: None, lambda p: None) == {"café.py": [(1, 1)],
                                                                            "test space.py": [(2, 2)]}


def test_a_removed_line_that_starts_with_two_dashes_stays_in_its_hunk():
    # a SQL/Lua `-- x` line removed reads `--- x`: it is no file header
    diff = "--- a/q.lua\n+++ b/q.lua\n@@ -1,2 +1 @@\n--- a comment\n-x = 1\n+x = 2\n"
    assert test_impact.code_changes(diff, lambda p: None, lambda p: None) == {"q.lua": [(1, 1)]}


def test_a_shared_graph_selects_only_this_projects_tests(graph, tmp_path):
    """Two repositories with the same paths in one graph: each one's coverage, selection and marks
    stay its own (`project`)."""
    root_a, _ = _repo(tmp_path / "a")
    root_b, _ = _repo(tmp_path / "b")
    ingest.ingest_directory(GraphWriter(graph), str(root_a), project_name="aa", deep="off", embed="off")
    ingest.ingest_directory(GraphWriter(graph), str(root_b), project_name="bb", deep="off", embed="off")
    rep = test_impact.ingest_coverage(graph, COVERAGE, project="aa")
    assert (rep.nodes, rep.unresolved) == (2, [])  # without a project, every test is ambiguous
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}, project="bb")
    # b's helper: no coverage recorded for b, so nothing says who runs it -- b's tests that import it
    assert sel.tests == {t: ["imports pkg/lib.py, which no coverage run measured"]
                         for t in ("pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area")}
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(2, 2)]}, project="aa")
    assert list(sel.tests) == ["pkg/tests/test_lib.py::test_area"]
    graph.query("MATCH (t:Entity) WHERE t.is_test = true SET t.last_failed = true")
    assert test_impact.select_tests(graph, {}, project="bb").tests == {}  # a's failed tests are a's


def test_the_last_tests_removal_is_still_reported_after_a_rename(graph, tmp_path):
    """The only marked test is deleted; a later resync renames a function it ran. The removed-test
    notice must survive that too, though no test is marked any more."""
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, {area: COVERAGE[area]})
    tests = root / "pkg" / "tests" / "test_lib.py"
    tests.write_text(TESTS.replace("def test_area():\n    assert area(1, 2) == 4\n", ""))
    _commit(repo, "delete the test")
    _ingest(graph, root)
    assert list(test_impact.select_tests(graph, {}).removed_tests) == [area]
    lib = root / "pkg" / "lib.py"
    lib.write_text(LIB.replace("def helper(x):", "def plus_one(x):").replace("helper(w)", "plus_one(w)"))
    _commit(repo, "rename a function it ran")
    _ingest(graph, root)
    removed = test_impact.select_tests(graph, {}).removed_tests
    assert sorted(f.rsplit(".", 1)[-1] for f in removed[area]) == ["area(w,h)", "plus_one(x)"]
    # coverage ingested again: no longer waiting, and no `is_test = false` left behind
    test_impact.ingest_coverage(graph, {}, complete=True)
    assert graph.query("MATCH (n) WHERE n.is_test = false RETURN count(n)").result_set == [[0]]


def test_the_snapshot_lifts_the_result_size_cap_first(graph, tmp_path, monkeypatch):
    """After a server restart the cap is back at its default, and the snapshot runs before the
    ingest's setup_schema: it lifts it itself -- but not on a sync with nothing to rebuild."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    calls = []
    monkeypatch.setattr(coverage_graph, "lift_resultset_cap", lambda g: calls.append(g))
    test_impact.snapshot_coverage(graph, set())
    assert calls == []
    assert test_impact.snapshot_coverage(graph, {"pkg/lib.py"}).edges and calls == [graph]


# -- PR #1025 review, round 3 ---------------------------------------------------------------------

def test_a_partial_ingest_keeps_the_edges_of_parameter_cases_it_did_not_rerun(graph, tmp_path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    case = "pkg/tests/test_lib.py::test_area[{}]"
    test_impact.ingest_coverage(graph, {case.format(1): {"pkg/lib.py": {2}}, case.format(2): {"pkg/lib.py": {15}}})
    test_impact.ingest_coverage(graph, {case.format(1): {"pkg/lib.py": {2}}})  # only case 1 re-run
    assert _covers(graph) == [["test_area", "helper"], ["test_area", "perimeter"]]
    test_impact.ingest_coverage(graph, {case.format(1): {"pkg/lib.py": {2}}}, complete=True)  # the whole suite
    assert _covers(graph) == [["test_area", "helper"]]


def test_unmarking_and_lost_test_cleanup_stay_in_their_project(graph, tmp_path):
    root_a, _ = _repo(tmp_path / "a")
    root_b, _ = _repo(tmp_path / "b")
    ingest.ingest_directory(GraphWriter(graph), str(root_a), project_name="aa", deep="off", embed="off")
    ingest.ingest_directory(GraphWriter(graph), str(root_b), project_name="bb", deep="off", embed="off")
    test_impact.ingest_coverage(graph, COVERAGE, project="aa")
    test_impact.ingest_coverage(graph, COVERAGE, project="bb")
    graph.query("MATCH (n:Function {name: 'unused'}) SET n._lost_tests = ['x::t'], n.is_test = false")
    test_impact.mark_tests(graph, ["pkg/tests/test_lib.py::test_area"], project="aa")
    test_impact.ingest_coverage(graph, {}, complete=True, project="aa")
    rows = graph.query("MATCH (t:Entity) WHERE t.is_test = true RETURN t.id").result_set
    assert sorted(r[0].split("://", 1)[1].split("/", 1)[0] for r in rows) == ["aa", "bb", "bb"]
    lost = graph.query("MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL RETURN n.id").result_set
    assert [r[0].split("://", 1)[1].split("/", 1)[0] for r in lost] == ["bb"]


def test_order_flags_survive_a_resync_with_no_test_marked(graph, tmp_path):
    # a signature change gives the Go functions new ids; no test is marked, so nothing else keeps
    # their flags in the snapshot (CodeRabbit #1025)
    root = _go_repo(tmp_path, {"lib.go": GO_LIB, "lib_test.go": GO_TEST})
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {}, everywhere={"lib.go": {4}})  # import-only: no test marked
    test_impact.mark_order_dependent(graph, {".::TestA": {"lib.go": {8}}, ".::TestB": {}},
                                     {".::TestA": {}, ".::TestB": {"lib.go": {8}}})
    (root / "lib.go").write_text(GO_LIB.replace("package m\n", "package m\n\n// moved\n").replace("x int", "x int64")
                              .replace("w, h int", "w, h int64"))
    _commit(git.Repo(str(root)), "edit")
    _ingest(graph, root)
    assert graph.query("MATCH (f {name: 'Helper'}) RETURN f.line_start, f._order_dependent").result_set == [[5, True]]
    assert graph.query("MATCH (f {name: 'Area'}) RETURN f._order_scope").result_set == [[["."]]]


def _go_repo(tmp_path, files):
    root = tmp_path / "m"
    root.mkdir()
    (root / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    for name, text in files.items():
        (root / name).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    _commit(repo, "init")
    return root


def test_a_go_build_constraint_on_a_file_of_types_only_selects_the_package(graph, tmp_path):
    root = _go_repo(tmp_path, {"lib.go": GO_LIB, "lib_test.go": GO_TEST,
                               "plat.go": "//go:build linux\n\npackage m\n\ntype Platform struct{}\n"})
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {".::TestArea": {"lib.go": {4, 8}}})
    sel = test_impact.select_tests(graph, {"plat.go": [(1, 1), test_impact.BUILD_CONSTRAINTS]})
    assert list(sel.tests) == [".::TestArea"]


def test_a_dev_null_line_inside_a_hunk_is_no_deletion_header():
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-x = 1\n+x = '''\n+++ /dev/null\n"
    assert test_impact.code_changes(diff, lambda p: None, lambda p: None) == {"a.py": [(1, 2)]}
    gone = "--- a/b.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-y = 1\n"
    assert test_impact.code_changes(gone, lambda p: None, lambda p: None) == {"b.py": [(0, 10**9)]}


def test_a_stale_go_id_the_list_no_longer_has_is_left_out(graph, tmp_path):
    root = _go_repo(tmp_path, {"lib.go": GO_LIB, "lib_test.go": GO_TEST})
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {".::TestArea": {"lib.go": {4, 8}}})
    graph.query("MATCH (t:Entity) WHERE t.is_test = true SET t.test_ids = ['.::TestArea', '.::TestGone']")
    sel = test_impact.select_tests(graph, {"lib.go": [(4, 4)]}, test_list=[".::TestArea"])
    assert (list(sel.tests), sel.not_listed) == ([".::TestArea"], [".::TestGone"])


def test_a_failing_coverage_write_is_raised_not_lost():
    """ingest_coverage writes from a thread of its own: a write that fails still fails the ingest
    (the first error, raised when the writing ends), and the writes after it are not sent."""
    class Graph:
        sent = []

        def query(self, cypher, params, timeout=None):
            self.sent.append(cypher)
            if cypher == "bad":
                raise RuntimeError("write failed")

        def ro_query(self, *a, **k):
            raise AssertionError("not read")

    g = Graph()
    with pytest.raises(RuntimeError, match="write failed"):
        with test_impact._Writer(g, depth=1) as w:
            w.put("ok", {})
            w.put("bad", {})
            for _ in range(5):
                w.put("after", {})
    assert g.sent == ["ok", "bad"]


def _ts_repo(tmp_path):
    """A TypeScript package whose tests are Jest/Vitest files: `it(...)` callbacks, no named test
    functions, so each test file is one test, by its path."""
    root = tmp_path / "ts"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text('{"name": "ts", "devDependencies": {"jest": "*"}}\n')
    (root / "src" / "math.ts").write_text(
        "export const TABLE = [1, 2];\n"                          # 1  load-time code
        "export function add(a: number, b: number) {\n"           # 2
        "  return a + b;\n"                                       # 3
        "}\n")                                                    # 4
    (root / "src" / "other.ts").write_text("export function mul(a: number, b: number) {\n  return a * b;\n}\n")
    (root / "src" / "consts.ts").write_text("export const ROUTES = { home: '/' };\n")  # no function at all
    (root / "src" / "math.test.ts").write_text(
        "import { add } from './math';\nimport { ROUTES } from './consts';\n\n"
        "it('adds', () => {\n  expect(add(1, 2)).toBe(3);\n  expect(ROUTES.home).toBe('/');\n});\n")
    (root / "src" / "other.test.ts").write_text(
        "import { mul } from './other';\n\nit('multiplies', () => {\n  expect(mul(2, 3)).toBe(6);\n});\n")
    (root / "src" / "table.test.ts").write_text(
        "import { TABLE } from './math';\n\nit('has a table', () => {\n  expect(TABLE.length).toBe(2);\n});\n")
    (root / "jest.config.js").write_text("module.exports = { testEnvironment: 'node' };\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return root, repo


TS_COVERAGE = {  # per test file, as a Jest run with coverage records it
    "src/math.test.ts": {"src/math.ts": {1, 2, 3}, "src/consts.ts": {1}},
    "src/other.test.ts": {"src/other.ts": {1, 2}},
    "src/table.test.ts": {"src/math.ts": {1}},  # loads math.ts, never calls add
}


def test_a_test_file_run_as_a_whole_is_one_test(graph, tmp_path):
    """Jest and Vitest run test files, whose tests are callbacks: the file's Module node is the test
    (its runner id is its path), and the code a file runs as it loads (a module of constants) is
    covered through its own Module node."""
    root, repo = _ts_repo(tmp_path)
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, TS_COVERAGE, source_root=str(root))
    assert rep.unresolved == [] and rep.nodes == 3

    def sel(changed):
        return test_impact.select_tests(graph, changed, source_root=str(root)).tests

    assert list(sel({"src/math.ts": [(3, 3)]})) == ["src/math.test.ts"]         # a function
    assert sorted(sel({"src/math.ts": [(1, 1)]})) == ["src/math.test.ts", "src/table.test.ts"]  # load-time code
    # one hunk over the constant and the function: its lines outside the function count too
    assert sorted(sel({"src/math.ts": [(1, 3)]})) == ["src/math.test.ts", "src/table.test.ts"]
    # a runner config no test loads: the fallback for a config at the top, every test
    assert test_impact.select_tests(graph, {"jest.config.js": [(1, 1)]}, source_root=str(root)).run_all == ["jest.config.js"]
    assert list(sel({"src/consts.ts": [(1, 1)]})) == ["src/math.test.ts"]       # a file with no function
    consts = (root / "src" / "consts.ts").read_text()
    (root / "src" / "consts.ts").write_text("// " + consts)  # commented out: still a change to its code
    assert list(sel({"src/consts.ts": [(1, 1)]})) == ["src/math.test.ts"]
    (root / "src" / "consts.ts").write_text(consts)
    assert list(sel({"src/other.ts": [(2, 2)]})) == ["src/other.test.ts"]
    assert sel({"src/math.test.ts": [(5, 5)]}) == {"src/math.test.ts": ["changed test file"]}
    (root / "src" / "new.test.ts").write_text("it('is new', () => {});\n")
    assert sel({"src/new.test.ts": [(1, 1)]}) == {"src/new.test.ts": ["new test file"]}
    (root / "test.js").write_text("it('at the top', () => {});\n")  # Jest's naming takes a bare test.js too
    assert sel({"test.js": [(1, 1)]}) == {"test.js": ["new test file"]}
    assert sel({"src/gone.test.ts": [(1, 1)]}) == {}  # deleted: nothing to run
    # a listed test file resolves to its Module node
    listed = test_impact.select_tests(graph, {"src/other.ts": [(2, 2)]}, source_root=str(root),
                                      test_list=["src/math.test.ts", "src/other.test.ts"])
    assert list(listed.tests) == ["src/other.test.ts"] and listed.unlisted_tests == []
    # a list of .ts test files speaks for .tsx ones too
    tl = test_impact.TestList(["src/math.test.ts"], test_impact._TestResolver(graph, test_impact.callable_spans(graph)),
                              test_impact.callable_spans(graph))
    assert tl.covers("src/view.test.tsx")
    # a test file deleted, the graph not resynced yet (or a list still naming it): nothing runs it,
    # and the code it ran is reported
    other = (root / "src" / "other.test.ts").read_text()
    (root / "src" / "other.test.ts").unlink()
    for kw in ({}, {"test_list": ["src/math.test.ts", "src/other.test.ts"]}):
        gone = test_impact.select_tests(graph, {"src/other.test.ts": [(1, 5)], "src/other.ts": [(2, 2)]},
                                        source_root=str(root), **kw)
        assert "src/other.test.ts" not in gone.tests and gone.run_all == []
        assert gone.removed_tests.get("src/other.test.ts")
    (root / "src" / "other.test.ts").write_text(other)
    # a test file the runner no longer lists stops being a test
    mrep = test_impact.mark_tests(graph, ["src/math.test.ts", "src/other.test.ts"], str(root))
    assert mrep.unmarked == ["src/table.test.ts"]
    test_impact.ingest_coverage(graph, {"src/table.test.ts": TS_COVERAGE["src/table.test.ts"]}, source_root=str(root))
    # the coverage survives a resync that rebuilds the files
    (root / "src" / "math.ts").write_text((root / "src" / "math.ts").read_text().replace("a + b", "b + a"))
    (root / "src" / "math.test.ts").write_text((root / "src" / "math.test.ts").read_text() + "\n// more\n")
    (root / "src" / "new.test.ts").unlink()
    repo.git.add(A=True)
    repo.index.commit("edit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    assert list(sel({"src/math.ts": [(3, 3)]})) == ["src/math.test.ts"]
    assert list(sel({"src/consts.ts": [(1, 1)]})) == ["src/math.test.ts"]


def test_a_python_module_of_constants_run_at_import_runs_every_test(graph, tmp_path):
    """pytest imports every test module before the first test: a module of constants runs then,
    for all of them, and coverage can't tell which test reads it. A change to it runs every test."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "consts.py").write_text("LIMIT = 3\nNAMES = ['a']\n")
    repo.git.add(A=True)
    repo.index.commit("consts", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE, everywhere={"pkg/consts.py": {1, 2}}, complete=True)
    assert test_impact.select_tests(graph, {"pkg/consts.py": [(1, 1)]}, source_root=str(root)).run_all == ["pkg/consts.py"]


def test_import_time_constants_no_test_is_known_to_run_run_every_test(graph, tmp_path):
    """A constant beside a helper no test runs, and an `__init__.py` of constants (a Package node):
    both run at import, no coverage says who reads them -- a change runs every test. Beside code a
    test runs, the file's tests are selected as before."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "limits.py").write_text("LIMIT = 3\n\n\ndef unused():\n    return LIMIT\n")
    (root / "pkg" / "settings").mkdir()
    (root / "pkg" / "settings" / "__init__.py").write_text("NAMES = ['a']\n")
    repo.git.add(A=True)
    repo.index.commit("consts", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE, complete=True,
                                everywhere={"pkg/limits.py": {1, 4}, "pkg/settings/__init__.py": {1}, "pkg/lib.py": {1}})
    def sel(path, line):
        return test_impact.select_tests(graph, {path: [(line, line)]}, source_root=str(root))
    assert sel("pkg/limits.py", 1).run_all == ["pkg/limits.py"]
    assert sel("pkg/settings/__init__.py", 1).run_all == ["pkg/settings/__init__.py"]
    lib = sel("pkg/lib.py", 1)
    assert lib.run_all == [] and lib.tests  # code there that tests run: their tests


def test_the_order_check_sees_a_file_loaded_lazily(graph, tmp_path):
    """A constants-only module imported inside two tests: whichever runs first loads it, so its
    coverage names one test. Two runs in different orders flag the file; a change to it then runs
    every test, although a test covers it. Loaded by the tests of one file together: that file's."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "consts.py").write_text("NAMES = ['a']\n")
    (root / "pkg" / "shared.py").write_text("SIZE = 2\n")
    repo.git.add(A=True)
    repo.index.commit("consts", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE, complete=True)
    area, perim = "pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter"
    other = "pkg/tests/test_other.py::test_x"
    flagged = test_impact.mark_order_dependent(
        graph, {area: {"pkg/consts.py": {1}, "pkg/shared.py": {1}}, perim: {}, other: {}},
        {area: {}, perim: {"pkg/shared.py": {1}}, other: {"pkg/consts.py": {1}}})
    consts, shared = test_impact.module_nodes(graph)["pkg/consts.py"], test_impact.module_nodes(graph)["pkg/shared.py"]
    assert flagged == {"process": [consts], "scope": [shared]}
    test_impact.ingest_coverage(graph, {area: {"pkg/consts.py": {1}, "pkg/shared.py": {1}}})
    assert test_impact.select_tests(graph, {"pkg/consts.py": [(1, 1)]}, source_root=str(root)).run_all == ["pkg/consts.py"]
    s = test_impact.select_tests(graph, {"pkg/shared.py": [(1, 1)]}, source_root=str(root))
    assert s.run_all == [] and sorted(s.tests) == [perim, area]


def test_a_commented_out_constant_selects_the_tests_of_its_functions(graph, tmp_path):
    """`LIMIT = 3` run at import, beside functions tests run: commenting it out selects those tests
    (they read it), not nothing and not every test."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "lib.py").write_text("LIMIT = 3\n" + LIB)
    repo.git.add(A=True)
    repo.index.commit("limit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    cov = {rid: {"pkg/lib.py": {line + 1 for line in files.get("pkg/lib.py", ())}, **{
        p: ls for p, ls in files.items() if p != "pkg/lib.py"}} for rid, files in COVERAGE.items()}
    test_impact.ingest_coverage(graph, cov, everywhere={"pkg/lib.py": {1}}, complete=True)
    (root / "pkg" / "lib.py").write_text("# LIMIT = 3\n" + LIB)
    s = test_impact.select_tests(graph, {"pkg/lib.py": [(1, 1)]}, source_root=str(root))
    assert s.run_all == [] and sorted(s.tests) == sorted(COVERAGE)


def test_a_deleted_test_file_a_stale_list_names(graph, tmp_path):
    """No Module for it (never collected, or resynced away), but the runner's list still names it:
    nothing runs it, and it is reported as removed."""
    root, repo = _ts_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, TS_COVERAGE, source_root=str(root))
    s = test_impact.select_tests(graph, {"src/check.ts": [(1, 3)]}, source_root=str(root),
                                 test_list=["src/math.test.ts", "src/check.ts"])
    assert "src/check.ts" not in s.tests and s.removed_tests == {"src/check.ts": []}


def test_istanbul_counts_a_function_entered_without_statements():
    """An empty function called: istanbul counts the call (`f`), no statement: still covered."""
    data = {"/r/src/a.js": {"path": "/r/src/a.js", "statementMap": {},
                            "fnMap": {"0": {"decl": {"start": {"line": 2, "column": 9}}, "loc": {
                                "start": {"line": 2, "column": 0}, "end": {"line": 4, "column": 1}}}},
                            "s": {}, "f": {"0": 1}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"src/a.js": {2}}


_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def _vlq(*nums: int) -> str:
    out = ""
    for n in nums:
        v = (-n << 1) | 1 if n < 0 else n << 1
        while True:
            d, v = v & 31, v >> 5
            out += _B64[d | (32 if v else 0)]
            if not v:
                break
    return out


def _map(*lines: list[tuple[int, int, int]]) -> dict:
    """A source map: per generated line, segments (generated column, original line, original
    column), lines from 0, all in source 0."""
    text, pline, pcol = [], 0, 0
    for segs in lines:
        gcol, parts = 0, []
        for g, ol, oc in segs:
            parts.append(_vlq(g - gcol, 0, ol - pline, oc - pcol))
            gcol, pline, pcol = g, ol, oc
        text.append(",".join(parts))
    return {"version": 3, "sources": ["a.ts"], "mappings": ";".join(text)}


def test_a_source_map_moves_positions_back_to_the_source():
    from auryn.core.sourcemap import SourceMap
    sm = SourceMap(_map([(0, 4, 0), (6, 4, 8)], [], [(2, 9, 2)]))
    assert sm.original(1, 0) == (0, 5, 0)
    assert sm.original(1, 7) == (0, 5, 8)      # the segment at or before the column
    assert sm.original(2, 0) is None           # a line that maps nothing
    assert sm.original(3, 0) == (0, 10, 2)     # before the line's first segment: that one
    assert sm.original(9, 0) is None


def test_istanbul_coverage_of_transformed_code_is_moved_to_the_source():
    """Jest instruments SWC's output and keeps the transform's map as `inputSourceMap`: the
    generated code's lines are not the file's (types and comments are gone), so they go back
    through the map. A statement that maps nowhere is left out."""
    sm = _map([(0, 9, 0)], [(2, 10, 2)], [(0, 20, 0)], [])
    data = {"/r/src/a.ts": {"path": "/r/src/a.ts", "inputSourceMap": sm,
                            "statementMap": {"0": {"start": {"line": 2, "column": 2}, "end": {"line": 2, "column": 9}},
                                             "1": {"start": {"line": 3, "column": 0}, "end": {"line": 3, "column": 5}},
                                             "2": {"start": {"line": 4, "column": 0}, "end": {"line": 4, "column": 5}}},
                            "fnMap": {"0": {"name": "f", "decl": {"start": {"line": 1, "column": 9}, "end": {"line": 1, "column": 10}},
                                            "loc": {"start": {"line": 1, "column": 0}, "end": {"line": 2, "column": 11}}}},
                            "s": {"0": 1, "1": 1, "2": 1}, "f": {"0": 1}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"src/a.ts": {10, 11, 21}}


def test_a_function_that_never_ran_still_hides_its_statements_after_the_map():
    sm = _map([(0, 4, 0)], [(2, 5, 2)], [(0, 7, 0)])
    data = {"/r/a.ts": {"path": "/r/a.ts", "inputSourceMap": sm,
                        "statementMap": {"0": {"start": {"line": 2, "column": 2}, "end": {"line": 2, "column": 9}},
                                         "1": {"start": {"line": 3, "column": 0}, "end": {"line": 3, "column": 4}}},
                        "fnMap": {"0": {"name": "g", "decl": {"start": {"line": 1, "column": 9}, "end": {"line": 1, "column": 10}},
                                        "loc": {"start": {"line": 1, "column": 0}, "end": {"line": 2, "column": 11}}}},
                        "s": {"0": 1, "1": 1}, "f": {"0": 0}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"a.ts": {8}}


def test_an_unreadable_source_map_claims_no_lines():
    data = {"/r/a.ts": {"path": "/r/a.ts", "inputSourceMap": {"mappings": "!!"},
                        "statementMap": {"0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 3}}},
                        "fnMap": {}, "s": {"0": 1}, "f": {}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {}


def test_a_broken_source_map_does_not_decode():
    import pytest
    from auryn.core.sourcemap import SourceMap
    with pytest.raises(ValueError):  # an unfinished VLQ
        SourceMap({"sources": ["a.ts"], "mappings": "g"})
    with pytest.raises(ValueError):  # a source index out of range
        SourceMap({"sources": ["a.ts"], "mappings": "AFAA"})


def test_a_segment_without_a_source_starts_a_region_that_maps_nowhere():
    from auryn.core.sourcemap import SourceMap
    sm = SourceMap({"sources": ["a.ts"], "mappings": "AASA,K"})  # col 0 -> line 10; col 5 -> nothing
    assert sm.original(1, 2) == (0, 10, 0)
    assert sm.original(1, 6) is None


def _stmt(line, c0, c1):
    return {"start": {"line": line, "column": c0}, "end": {"line": line, "column": c1}}


def test_coverage_of_one_generated_file_goes_to_each_source_the_map_names():
    """A bundle of two sources: each statement goes to its own file, and a function that never ran
    in one hides nothing in the other."""
    sm = {"version": 3, "sources": ["a.ts", "b.ts"], "mappings": "AASA;ACTA"}  # a.ts:10, b.ts:1
    data = {"/r/out.js": {"path": "/r/out.js", "inputSourceMap": sm,
                          "statementMap": {"0": _stmt(1, 0, 4), "1": _stmt(2, 0, 4)},
                          "fnMap": {"0": {"name": "g", "decl": _stmt(2, 0, 1), "loc": _stmt(2, 0, 9)}},
                          "s": {"0": 1, "1": 0}, "f": {"0": 0}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"a.ts": {10}}


def test_a_relative_source_resolves_beside_the_generated_file():
    sm = {"version": 3, "sources": ["../src/a.ts"], "mappings": "AAIA"}  # line 5
    data = {"dist/a.js": {"path": "dist/a.js", "inputSourceMap": sm, "statementMap": {"0": _stmt(1, 0, 3)},
                          "fnMap": {}, "s": {"0": 1}, "f": {}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"src/a.ts": {5}}


def test_an_empty_source_map_claims_no_lines():
    data = {"/r/a.ts": {"path": "/r/a.ts", "inputSourceMap": {}, "statementMap": {"0": _stmt(1, 0, 3)},
                        "fnMap": {}, "s": {"0": 1}, "f": {}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {}


def test_a_file_url_source_is_its_path():
    sm = {"version": 3, "sources": ["file:///r/src/a.ts"], "mappings": "AAIA"}
    data = {"/r/dist/a.js": {"path": "/r/dist/a.js", "inputSourceMap": sm, "statementMap": {"0": _stmt(1, 0, 3)},
                             "fnMap": {}, "s": {"0": 1}, "f": {}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"src/a.ts": {5}}


def test_two_generated_copies_of_one_function_count_as_one():
    """Lines 1-3 and 4-6 both map to source lines 10-12: one copy entered, the other not. The
    source function ran, so its lines count."""
    sm = {"version": 3, "sources": ["a.ts"], "mappings": "AASA;AACA;AACA;AAFA;AACA;AACA"}
    fn = lambda a, b: {"name": "h", "decl": _stmt(a, 0, 1), "loc": {"start": {"line": a, "column": 0},  # noqa: E731
                                                              "end": {"line": b, "column": 1}}}
    data = {"/r/a.ts": {"path": "/r/a.ts", "inputSourceMap": sm,
                        "statementMap": {"0": _stmt(2, 0, 1)}, "s": {"0": 1},
                        "fnMap": {"0": fn(1, 3), "1": fn(4, 6)}, "f": {"0": 1, "1": 0}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"a.ts": {10, 11}}


@pytest.mark.parametrize("name", ["", None])
def test_an_unnamed_source_is_the_generated_file_once(name):
    sm = {"version": 3, "sources": [name], "mappings": "AAIA"}
    data = {"dist/a.js": {"path": "dist/a.js", "inputSourceMap": sm, "statementMap": {"0": _stmt(1, 0, 3)},
                          "fnMap": {}, "s": {"0": 1}, "f": {}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths("/r")) == {"dist/a.js": {5}}


def test_a_commented_out_constant_beside_a_changed_function(graph, tmp_path):
    """Commenting out `TABLE` (line 1) while editing `add` (line 3): the tests that only loaded
    TABLE still run."""
    root, repo = _ts_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, TS_COVERAGE, source_root=str(root))
    text = (root / "src" / "math.ts").read_text()
    (root / "src" / "math.ts").write_text(text.replace("export const TABLE", "// export const TABLE").replace("a + b", "b + a"))
    s = test_impact.select_tests(graph, {"src/math.ts": [(1, 1), (3, 3)]}, source_root=str(root))
    assert sorted(s.tests) == ["src/math.test.ts", "src/table.test.ts"]


def test_a_lockfile_change_runs_the_tests_of_the_workspaces_it_reaches(graph, tmp_path):
    """yarn.lock moves a dependency of workspace a: a's tests run, and every test that runs a's
    code (b's); c's don't. A change reaching the root workspace (shared tooling), an unreadable old
    side or a Yarn 1 lockfile runs every test, as any build file at the top does."""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("_lockfile_cases", Path(__file__).with_name("test_lockfiles.py"))
    cases = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cases)
    YARN, bump = cases.YARN, cases.bump
    root = tmp_path / "mono"
    for ws, body, test in (
            ("a", "export function pad(s: string) {\n  return ' ' + s;\n}\n",
             "import { pad } from './a';\n\nit('pads', () => {\n  expect(pad('x')).toBe(' x');\n});\n"),
            ("b", "import { pad } from '../../a/src/a';\nexport function show(s: string) {\n  return pad(s);\n}\n",
             "import { show } from './b';\n\nit('shows', () => {\n  expect(show('x')).toBe(' x');\n});\n"),
            ("c", "export function id(s: string) {\n  return s;\n}\n",
             "import { id } from './c';\n\nit('ids', () => {\n  expect(id('x')).toBe('x');\n});\n")):
        (root / "packages" / ws / "src").mkdir(parents=True)
        (root / "packages" / ws / "package.json").write_text(f'{{"name": "{ws}"}}\n')
        (root / "packages" / ws / "src" / f"{ws}.ts").write_text(body)
        (root / "packages" / ws / "src" / f"{ws}.test.ts").write_text(test)
    # a workspace test file of callbacks only, no coverage recorded for it yet
    (root / "packages" / "a" / "src" / "more.test.ts").write_text(  # a named helper: still a test as a whole
        "function makeInput() {\n  return 1;\n}\nit('more', () => {\n  expect(makeInput()).toBe(1);\n});\n")
    (root / "package.json").write_text('{"name": "root", "workspaces": ["packages/*"]}\n')
    (root / "yarn.lock").write_text(YARN)
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {
        "packages/a/src/a.test.ts": {"packages/a/src/a.ts": {1, 2}},
        "packages/b/src/b.test.ts": {"packages/b/src/b.ts": {2, 3}, "packages/a/src/a.ts": {1, 2}},
        "packages/c/src/c.test.ts": {"packages/c/src/c.ts": {1, 2}},
    }, source_root=str(root))

    def sel(new, old=YARN):
        (root / "yarn.lock").write_text(new)
        return test_impact.select_tests(graph, {"yarn.lock": [(1, 1)]}, source_root=str(root),
                                        old_root=lambda p: old if p == "yarn.lock" else None)

    pad = bump(YARN, 'resolution: "left-pad@npm:1.3.0"', 'resolution: "left-pad@npm:1.3.1"')
    s = sel(pad)
    assert s.run_all == [] and sorted(s.tests) == [
        "packages/a/src/a.test.ts", "packages/a/src/more.test.ts", "packages/b/src/b.test.ts"]
    # a function of the workspace runs once per process: its coverage names one test, so every test
    graph.query("MATCH (f {name: 'pad'}) SET f._order_dependent = true")
    # (named as code: a recording can't keep the coverage of the tests it doesn't select)
    assert sel(pad).run_all == ["yarn.lock (its code runs once per process)"]
    graph.query("MATCH (f {name: 'pad'}) REMOVE f._order_dependent")
    assert sel(bump(YARN, 'resolution: "jest@npm:30.0.0"', 'resolution: "jest@npm:30.1.0"')).run_all == ["yarn.lock"]
    assert sel(YARN, old=None).run_all == ["yarn.lock"]
    assert test_impact.select_tests(graph, {"yarn.lock": [(1, 1)]}, source_root=str(root)).run_all == ["yarn.lock"]


SINGLE_YARN = """\
__metadata:
  version: 8
  cacheKey: 10

"app@workspace:.":
  version: 0.0.0-use.local
  resolution: "app@workspace:."
  dependencies:
    "@types/pad": "npm:^1.0.0"
    esbuild: "npm:^0.20.0"
    jest: "npm:^30.0.0"
    left-pad: "npm:^1.0.0"
    lodash: "npm:^4.0.0"
    ms: "npm:^2.0.0"
  languageName: unknown
  linkType: soft

"ms@npm:^2.0.0":
  version: 2.1.3
  resolution: "ms@npm:2.1.3"
  checksum: 10/mmm
  languageName: node
  linkType: hard

"@types/pad@npm:^1.0.0":
  version: 1.0.0
  resolution: "@types/pad@npm:1.0.0"
  checksum: 10/ttt
  languageName: node
  linkType: hard

"esbuild@npm:^0.20.0":
  version: 0.20.0
  resolution: "esbuild@npm:0.20.0"
  checksum: 10/eee
  languageName: node
  linkType: hard

"jest@npm:^30.0.0":
  version: 30.0.0
  resolution: "jest@npm:30.0.0"
  dependencies:
    lodash: "npm:^4.0.0"
  checksum: 10/jjj
  languageName: node
  linkType: hard

"left-pad@npm:^1.0.0":
  version: 1.3.0
  resolution: "left-pad@npm:1.3.0"
  checksum: 10/bbb
  languageName: node
  linkType: hard

"lodash@npm:^4.0.0":
  version: 4.17.21
  resolution: "lodash@npm:4.17.21"
  checksum: 10/ccc
  languageName: node
  linkType: hard
"""


def test_a_dependency_bump_runs_the_tests_that_load_its_importers(graph, tmp_path):
    """A single-package repository: a lockfile change moving its own dependencies runs the tests
    that load a file importing a moved package, as a change to that import would -- package.json's
    new versions with it. A package no file imports (a test runner), or one only a file no test loads
    imports (a build script), runs every test; one only a declaration file imports runs none."""
    root = tmp_path / "app"
    (root / "src").mkdir(parents=True)
    (root / "scripts").mkdir()
    files = {
        "src/pad.ts": "import leftPad from 'left-pad';\nexport function pad(s: string) {\n  return leftPad(s, 2);\n}\n",
        "src/ids.ts": "import { identity } from \"lodash/identity\";\nexport function id(s: string) {\n  return identity(s);\n}\n",
        "src/types.d.ts": "import type { Pad } from '@types/pad';\nexport type P = Pad;\n",
        "scripts/build.ts": "import { build } from 'esbuild';\nexport function run() {\n  return build({});\n}\n",
        "src/pad.test.ts": "import { pad } from './pad';\n\nit('pads', () => {\n  expect(pad('x')).toBe(' x');\n});\n",
        "src/ids.test.ts": "import { id } from './ids';\n\nit('ids', () => {\n  expect(id('x')).toBe('x');\n});\n",
        # loads src/pad.ts, runs none of its functions
        "src/load.test.ts": "import './pad';\n\nit('loads', () => {\n  expect(1).toBe(1);\n});\n",
        # imports left-pad itself; no coverage recorded for it yet
        "src/direct.test.ts": "import leftPad from 'left-pad';\n\nit('pads', () => {\n  expect(leftPad('x', 2)).toBe(' x');\n});\n",
        # CommonJS: a require(), which is no IMPORTS edge
        "src/dur.ts": "export function dur(s: string) {\n  const ms = require(\"ms\");\n  return ms(s);\n}\n",
        "src/dur.test.ts": "import { dur } from './dur';\n\nit('dur', () => {\n  expect(dur('1s')).toBe(1000);\n});\n",
    }
    for rel, text in files.items():
        (root / rel).write_text(text)
    deps = {"@types/pad": "^1.0.0", "esbuild": "^0.20.0", "jest": "^30.0.0", "left-pad": "^1.0.0", "lodash": "^4.0.0",
            "ms": "^2.0.0"}
    manifest = {"name": "app", "scripts": {"test": "jest"}, "devDependencies": deps}
    (root / "package.json").write_text(json.dumps(manifest))
    (root / "yarn.lock").write_text(SINGLE_YARN)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {
        "src/pad.test.ts": {"src/pad.ts": {1, 2, 3}},
        "src/ids.test.ts": {"src/ids.ts": {1, 2, 3}},
        "src/load.test.ts": {"src/pad.ts": {1}},
        "src/dur.test.ts": {"src/dur.ts": {1, 2, 3}},
    }, source_root=str(root))

    def sel(old_resolution, new_resolution, new_manifest=None, also=None):
        new = SINGLE_YARN.replace(old_resolution, new_resolution)
        (root / "yarn.lock").write_text(new)
        (root / "package.json").write_text(json.dumps(new_manifest or manifest))
        old = {"yarn.lock": SINGLE_YARN, "package.json": json.dumps(manifest)}
        return test_impact.select_tests(graph, {"yarn.lock": [(1, 1)], "package.json": [(1, 1)], **(also or {})},
                                        source_root=str(root), old_root=lambda p: old.get(p, _read(p)))

    def _read(p):
        return (root / p).read_text() if (root / p).exists() else None

    bumped = {**manifest, "devDependencies": {**deps, "left-pad": "^1.3.1"}}
    s = sel('resolution: "left-pad@npm:1.3.0"', 'resolution: "left-pad@npm:1.3.1"', bumped)
    assert s.run_all == [] and sorted(s.tests) == ["src/direct.test.ts", "src/load.test.ts", "src/pad.test.ts"]
    # with a function of an importing file edited too: still every test loading it
    s = sel('resolution: "left-pad@npm:1.3.0"', 'resolution: "left-pad@npm:1.3.1"', bumped, {"src/pad.ts": [(3, 3)]})
    assert s.run_all == [] and sorted(s.tests) == ["src/direct.test.ts", "src/load.test.ts", "src/pad.test.ts"]
    # a package a file require()s
    s = sel('resolution: "ms@npm:2.1.3"', 'resolution: "ms@npm:2.1.4"')
    assert s.run_all == [] and sorted(s.tests) == ["src/dur.test.ts"]
    # lodash moves under jest too, which no file imports: every test
    s = sel('resolution: "lodash@npm:4.17.21"', 'resolution: "lodash@npm:4.18.0"')
    assert sorted(s.run_all) == ["package.json", "yarn.lock"]
    s = sel('resolution: "@types/pad@npm:1.0.0"', 'resolution: "@types/pad@npm:1.0.1"')
    assert s.run_all == [] and s.tests == {}
    assert sorted(sel('resolution: "jest@npm:30.0.0"', 'resolution: "jest@npm:30.1.0"').run_all) == [
        "package.json", "yarn.lock"]
    assert sorted(sel('resolution: "esbuild@npm:0.20.0"', 'resolution: "esbuild@npm:0.20.1"').run_all) == [
        "package.json", "yarn.lock"]
    # package.json changed beyond its dependencies: it runs every test, as before
    s = sel('resolution: "left-pad@npm:1.3.0"', 'resolution: "left-pad@npm:1.3.1"', {**bumped, "type": "module"})
    assert s.run_all == ["package.json"] and "src/pad.test.ts" in s.tests
    bump_pad = ('resolution: "left-pad@npm:1.3.0"', 'resolution: "left-pad@npm:1.3.1"', bumped)
    # a package also used where the graph's code can't tell: everything -- a component the
    # ingestor doesn't read, a JSON config, a script of package.json's
    for rel, text in (("src/Pad.vue", "<script>\nimport leftPad from 'left-pad';\n</script>\n"),
                      (".babelrc", '{"plugins": ["left-pad"]}\n'), (".mocharc.yml", "require: [left-pad/register]\n"),
                      ("scripts/build.cjs", "require(`left-pad`);\n")):
        (root / rel).write_text(text)
        assert "yarn.lock" in sel(*bump_pad).run_all, rel
        (root / rel).unlink()
    for script in ("left-pad src", "node ./node_modules/left-pad/bin/pad.js"):
        assert "yarn.lock" in sel(*bump_pad[:2], {**bumped, "scripts": {"pad": script}}).run_all, script
    assert sel(*bump_pad).run_all == []
    # ...a runner's config, which every test of its folder runs under, though a test loaded it
    (root / "vitest.config.ts").write_text("import ms from 'ms';\nexport default { timeout: ms('1s') };\n")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"src/dur.test.ts": {"src/dur.ts": {1, 2, 3}, "vitest.config.ts": {1, 2}}},
                                source_root=str(root))
    assert "yarn.lock" in sel('resolution: "ms@npm:2.1.3"', 'resolution: "ms@npm:2.1.4"').run_all
    (root / "vitest.config.ts").unlink()
    # the runner's list: its tests of an importing file run, the list's own way of naming them
    (root / "yarn.lock").write_text(SINGLE_YARN.replace(*bump_pad[:2]))
    s = test_impact.select_tests(graph, {"yarn.lock": [(1, 1)]}, source_root=str(root),
                                 old_root=lambda p: SINGLE_YARN if p == "yarn.lock" else _read(p),
                                 test_list=["src/pad.test.ts", "src/dur.test.ts", "src/ids.test.ts"])
    assert s.run_all == [] and "src/pad.test.ts" in s.tests and "src/ids.test.ts" not in s.tests
    # a file that names it and can't be read, or a package.json that isn't JSON: everything; a path
    # that is no file (a submodule's folder, a dangling link) names nothing
    (root / "dangling.js").symlink_to(root / "missing.js")
    assert sel(*bump_pad).run_all == []
    (root / "dangling.js").unlink()
    users = test_impact._dependency_users
    modules = test_impact.module_nodes(graph, None)
    assert users(graph, ["left-pad"], "", lambda p: None, ["src/pad.ts"], modules, None, lambda f: True) is None
    assert users(graph, ["left-pad"], "", lambda p: "{", ["package.json"], modules, None, lambda f: True) is None
    assert users(graph, ["left-pad"], "", str(root), None, modules, None, lambda f: True) is None  # no inventory
    assert users(graph, ["unused"], "", str(root), ["src/pad.ts"], modules, None, lambda f: True) is None  # no user
    assert not test_impact._only_dependencies_changed("{", "{}")
    assert not test_impact._only_dependencies_changed("[]", "[]")
    # the files of the new side: a checkout's (git's list, else its folders), a revision's, or none known
    assert "src/pad.ts" in test_impact._file_inventory(str(root), None, None)
    assert "node_modules/x/index.js" not in test_impact._file_inventory(str(root), None, None)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.js").write_text("1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a"], check=True)
    from auryn.core.impact import DiffSides
    assert test_impact._file_inventory(lambda p: None, str(repo), DiffSides("", "HEAD", "HEAD")) == ["a.js"]
    assert test_impact._file_inventory(str(repo), None, None) == ["a.js"]
    assert test_impact._file_inventory(lambda p: None, None, None) == []
    # ...or a file no test loads (a tool's config, a build script)
    (root / "scripts" / "lint.config.js").write_text("export default { plugins: ['left-pad'] };\n")
    _ingest(graph, root)
    assert "yarn.lock" in sel(*bump_pad).run_all


# -- JUnit Platform (Java, Kotlin): ids `path::Class::method` resolved through the graph -----------
JAVA_LIB = """\
package org.ex;

public class Lib {
    public static int twice(int x) {
        return x * 2;
    }
}
"""
JAVA_BASE = """\
package org.ex;

import org.junit.jupiter.api.Test;

public abstract class BaseTest {
    @Test
    void inherited() {
        Lib.twice(1);
    }
}
"""
JAVA_TESTS = """\
package org.ex;

import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;

class LibTest extends BaseTest {
    @Test
    void doubles() {
        Lib.twice(2);
    }

    void helper() {
    }

    @Nested
    class Inner {
        @Test
        void deep() {
            Lib.twice(3);
        }
    }
}
"""
JAVA_IDS = {
    "src/test/java/org/ex/LibTest.java::LibTest::doubles": {"src/main/java/org/ex/Lib.java": {5}},
    "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep": {"src/main/java/org/ex/Lib.java": {5}},
    "src/test/java/org/ex/LibTest.java::LibTest::inherited": {"src/main/java/org/ex/Lib.java": {5}},
}


def _java_repo(tmp_path, tests=JAVA_TESTS):
    root = tmp_path / "jproj"
    for rel, text in {"src/main/java/org/ex/Lib.java": JAVA_LIB, "src/test/java/org/ex/BaseTest.java": JAVA_BASE,
                      "src/test/java/org/ex/LibTest.java": tests, "pom.xml": "<project/>\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def test_junit_ids_resolve_to_methods_nested_classes_and_inherited_tests(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, JAVA_IDS)
    assert rep.unresolved == []
    tests = dict(graph.query("MATCH (t {is_test: true}) RETURN t.name, t.test_ids").result_set)
    assert sorted(tests) == ["deep", "doubles", "inherited"]
    assert tests["inherited"] == ["src/test/java/org/ex/LibTest.java::LibTest::inherited"]  # run under the subclass
    sel = test_impact.select_tests(graph, {"src/main/java/org/ex/Lib.java": [(5, 5)]}, str(root))
    assert sorted(sel.tests) == sorted(JAVA_IDS)


def test_a_new_junit_test_is_selected_by_its_annotation(graph, tmp_path):
    """JUnit tests are found by `@Test`, not by name: a new one runs, a new helper does not."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, JAVA_IDS)
    added = JAVA_TESTS.replace("    void helper() {\n    }\n",
                               "    void helper() {\n    }\n\n    @Test\n    void triples() {\n        Lib.twice(3);\n    }\n\n"
                               "    void helper2() {\n    }\n")
    (root / "src/test/java/org/ex/LibTest.java").write_text(added)
    _ingest(graph, root)
    lines = [i + 1 for i, ln in enumerate(added.splitlines()) if "triples" in ln or "helper2" in ln]
    sel = test_impact.select_tests(graph, {"src/test/java/org/ex/LibTest.java": [(lines[0] - 1, lines[-1] + 1)]},
                                   str(root))
    assert "src/test/java/org/ex/LibTest.java::LibTest::triples" in sel.tests
    assert not any("helper2" in t for t in sel.tests)


JAVA_STATE = """\
package org.ex;

enum State {
    START {
        int read(int x) {
            return x + 1;
        }
    },
    END {
        int read(int x) {
            return x - 1;
        }
    };

    abstract int read(int x);

    static int run(int x) {
        return x;
    }
}
"""


def test_java_code_outside_any_method_node_is_covered_through_the_file(graph, tmp_path):
    """An enum constant's body (or an anonymous class) has no method node: a test that ran only that
    code is credited to the file's own node, and a change there selects it."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    (root / "src/main/java/org/ex/State.java").write_text(JAVA_STATE)
    _ingest(graph, root)
    state = "src/main/java/org/ex/State.java"
    only_body, via_run = ["src/test/java/org/ex/LibTest.java::LibTest::doubles",
                                          "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"]
    test_impact.ingest_coverage(graph, {only_body: {state: {6}}, via_run: {state: {18}}})
    sel = test_impact.select_tests(graph, {state: [(6, 6)]}, str(root))
    assert only_body in sel.tests


JAVA_CONF = """\
package org.ex;

public class Conf {
    static final String[] NAMES = {"a",
        "b"};
    static final int LIMIT = 3;
    static final Object LOCK = new Object();

    static boolean known(String n) {
        for (String x : NAMES) if (x.equals(n)) return true;
        return false;
    }

    static int limit() {
        return 1;
    }
}
"""


def test_a_changed_java_field_selects_the_tests_that_run_its_readers(graph, tmp_path):
    """A field's change is a change to the code that reads it, not to its whole file -- unless its
    initializer runs code (it runs when the class loads) or an annotation lets a framework act on it."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    conf = "src/main/java/org/ex/Conf.java"
    (root / conf).write_text(JAVA_CONF)
    _ingest(graph, root)
    reads, other = "src/test/java/org/ex/LibTest.java::LibTest::doubles", "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"
    test_impact.ingest_coverage(graph, {reads: {conf: {4, 7, 10}}, other: {conf: {4, 7, 15}}})
    assert sorted(test_impact.select_tests(graph, {conf: [(5, 5)]}, str(root)).tests) == [reads]   # NAMES
    assert sorted(test_impact.select_tests(graph, {conf: [(6, 6)]}, str(root)).tests) == []        # LIMIT: unread
    assert sorted(test_impact.select_tests(graph, {conf: [(7, 7)]}, str(root)).tests) == sorted([reads, other])


def test_a_new_test_in_an_abstract_base_or_an_interface_runs_under_each_class_that_inherits_it(graph, tmp_path):
    """JUnit runs an abstract base's test and an interface's default test under each concrete class
    that inherits it: a new one is selected under those, and recorded coverage resolves through the
    interface."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path, JAVA_TESTS.replace("class LibTest extends BaseTest {",
                                                   "class LibTest extends BaseTest implements Contract {"))
    (root / "src/test/java/org/ex/Contract.java").write_text(
        "package org.ex;\n\nimport org.junit.jupiter.api.Test;\n\ninterface Contract {\n"
        "    @Test\n    default void contract() {\n        Lib.twice(4);\n    }\n}\n")
    _ingest(graph, root)
    t = "src/test/java/org/ex/LibTest.java::LibTest::"
    rep = test_impact.ingest_coverage(graph, {**JAVA_IDS, t + "contract": {"src/main/java/org/ex/Lib.java": {5}}})
    assert rep.unresolved == []
    base = JAVA_BASE.replace("    @Test\n    void inherited()", "    @Test\n    void added() {\n    }\n\n    @Test\n    void inherited()")
    (root / "src/test/java/org/ex/BaseTest.java").write_text(base)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"src/test/java/org/ex/BaseTest.java": [(6, 8)]}, str(root))
    assert t + "added" in sel.tests


JAVA_CALC = """\
package org.ex;

public class Calc {
    static final int A = 1, B = 2;
    static final int BASE = 2;
    static final int LIMIT = BASE * 3;

    static int b() {
        return B;
    }

    static int limit() {
        return LIMIT;
    }
}
"""


def test_a_changed_field_selects_the_readers_of_every_field_on_its_line_and_of_fields_computed_from_it(graph, tmp_path):
    """`int A = 1, B = 2;`: a change to the line is a change to B too. `LIMIT = BASE * 3`: javac
    inlines both, so a change to BASE is a change to what reads LIMIT."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    calc = "src/main/java/org/ex/Calc.java"
    (root / calc).write_text(JAVA_CALC)
    _ingest(graph, root)
    reads_b, reads_limit = "src/test/java/org/ex/LibTest.java::LibTest::doubles", "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"
    test_impact.ingest_coverage(graph, {reads_b: {calc: {9}}, reads_limit: {calc: {13}}})
    assert sorted(test_impact.select_tests(graph, {calc: [(4, 4)]}, str(root)).tests) == [reads_b]
    assert sorted(test_impact.select_tests(graph, {calc: [(5, 5)]}, str(root)).tests) == [reads_limit]


def test_file_nodes_of_two_projects_with_the_same_path_are_both_kept():
    class G:
        def ro_query(self, q, params=None):
            class R:
                result_set = ([] if "Module" in q else
                              [["java://a/src/State.java", "src/State.java"], ["java://b/src/State.java", "src/State.java"]])
            return R()
    assert test_impact.module_nodes(G(), "b") == {"src/State.java": "java://b/src/State.java"}
    assert test_impact.module_nodes(G(), "a") == {"src/State.java": "java://a/src/State.java"}


def test_a_fully_qualified_junit_annotation_marks_a_test():
    assert test_impact._jvm_test_annotated(["org.junit.jupiter.api.Test"])
    assert test_impact._jvm_test_annotated(["Override", "ParameterizedTest"])
    assert not test_impact._jvm_test_annotated(["Override"]) and not test_impact._jvm_test_annotated(None)


# -- C# (the dotnet runner): a test is its class, `path::Class` ------------------------------------
CS_LIB = """\
namespace Ex;

public static class Lib
{
    public static int Twice(int x)
    {
        return x * 2;
    }

    public static int Other(int x)
    {
        return x;
    }
}
"""
CS_BASE = """\
namespace Ex.Tests;

public abstract class BaseTest
{
    [Fact]
    public void Inherited()
    {
        Lib.Twice(1);
    }

    [ConditionalFact]
    public void OnWindows()
    {
        Lib.Other(1);
    }
}
"""
CS_TESTS = """\
namespace Ex.Tests;

public class LibTest : BaseTest
{
    [Fact]
    public void Doubles()
    {
        Lib.Twice(2);
    }

    void Helper()
    {
    }

    public class Inner
    {
        [Theory]
        public void Deep(int x)
        {
            Lib.Twice(x);
        }
    }
}
"""
CS_IDS = {
    "tests/LibTest.cs::LibTest": {"src/Lib.cs": {7}, "tests/LibTest.cs": {8}, "tests/BaseTest.cs": {8}},
    "tests/LibTest.cs::LibTest::Inner": {"src/Lib.cs": {7}, "tests/LibTest.cs": {20}},
}


def _cs_repo(tmp_path, base=CS_BASE, tests=CS_TESTS):
    root = tmp_path / "csproj"
    for rel, text in {"src/Lib.cs": CS_LIB, "tests/BaseTest.cs": base, "tests/LibTest.cs": tests}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _lines_of(text: str, *words: str) -> tuple[int, int]:
    at = [i + 1 for i, ln in enumerate(text.splitlines()) if any(w in ln for w in words)]
    return at[0] - 1, at[-1] + 1


def test_csharp_ids_resolve_to_test_classes(graph, tmp_path):
    """A C# test is recorded per class: its id is the class's, nested ones by their chain, and the
    class node is the test."""
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path)
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, CS_IDS)
    assert rep.unresolved == []
    tests = dict(graph.query("MATCH (t {is_test: true}) RETURN t.name, t.test_ids").result_set)
    assert tests == {"LibTest": ["tests/LibTest.cs::LibTest"], "Inner": ["tests/LibTest.cs::LibTest::Inner"]}
    sel = test_impact.select_tests(graph, {"src/Lib.cs": [(7, 7)]}, str(root))
    assert sorted(sel.tests) == sorted(CS_IDS)
    assert not test_impact.select_tests(graph, {"src/Lib.cs": [(12, 12)]}, str(root)).tests  # Other: no test ran it
    # any edit to a test class runs it, a helper of its included
    sel = test_impact.select_tests(graph, {"tests/LibTest.cs": [(11, 12)]}, str(root))
    assert sorted(sel.tests) == ["tests/LibTest.cs::LibTest"]


def test_a_new_csharp_test_selects_its_class_and_a_base_class_test_its_subclasses(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, CS_IDS)
    added = CS_TESTS.replace("    void Helper()\n    {\n    }\n",
                             "    void Helper()\n    {\n    }\n\n    [Fact]\n    public void Triples()\n    {\n"
                             "        Lib.Other(3);\n    }\n")
    base = CS_BASE.replace("    [ConditionalFact]", "    [SkippableTheory]\n    public void Added(int x)\n    {\n"
                           "        Lib.Other(x);\n    }\n\n    [ConditionalFact]")
    (root / "tests/LibTest.cs").write_text(added)
    (root / "tests/BaseTest.cs").write_text(base)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/LibTest.cs": [_lines_of(added, "Triples")]}, str(root))
    assert sorted(sel.tests) == ["tests/LibTest.cs::LibTest"]
    # a test the abstract base adds runs under each subclass, never as the base's own (it runs none)
    sel = test_impact.select_tests(graph, {"tests/BaseTest.cs": [_lines_of(base, "Added")]}, str(root))
    assert sorted(sel.tests) == ["tests/LibTest.cs::LibTest"]


def test_a_csharp_base_test_the_recording_never_ran_still_selects_its_subclasses(graph, tmp_path):
    """A test filtered out where the recording ran (a platform's) has no coverage, yet may run in
    another job: an edit to it selects the classes that run it."""
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, CS_IDS)
    sel = test_impact.select_tests(graph, {"tests/BaseTest.cs": [(_lines_of(CS_BASE, "Lib.Other")[0] + 1,) * 2]},
                                   str(root))
    assert sorted(sel.tests) == ["tests/LibTest.cs::LibTest"]


def test_a_new_constructor_of_a_csharp_base_test_class_sets_up_its_subclasses(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, CS_IDS)
    base = CS_BASE.replace("{\n    [Fact]", "{\n    protected BaseTest()\n    {\n        Lib.Other(0);\n    }\n\n    [Fact]", 1)
    (root / "tests/BaseTest.cs").write_text(base)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/BaseTest.cs": [_lines_of(base, "protected BaseTest", "Lib.Other(0)")]},
                                   str(root))
    assert "tests/LibTest.cs::LibTest" in sel.tests


CS_SETUP_BASE = """\
namespace Ex.Tests;

public abstract class BaseTest
{
}
"""
CS_CONCRETE = """\
namespace Ex.Tests;

public class LibTest : BaseTest
{
    [Fact]
    public void Doubles()
    {
        Lib.Twice(2);
    }
}

public class MoreTest : LibTest
{
}
"""


def test_a_new_constructor_of_a_setup_only_csharp_base_class_sets_up_its_subclasses(graph, tmp_path):
    """A base class with no test of its own, so no coverage edge: its new constructor still runs
    before every test of each class extending it."""
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path, base=CS_SETUP_BASE)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"tests/LibTest.cs::LibTest": {"src/Lib.cs": {7}, "tests/LibTest.cs": {8}}})
    base = CS_SETUP_BASE.replace("{\n}", "{\n    protected BaseTest()\n    {\n        Lib.Other(0);\n    }\n}")
    (root / "tests/BaseTest.cs").write_text(base)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/BaseTest.cs": [_lines_of(base, "protected BaseTest", "Lib.Other(0)")]},
                                   str(root))
    assert "tests/LibTest.cs::LibTest" in sel.tests  # (with the file's other tests)


def test_a_csharp_constructor_named_like_a_test_is_setup_not_a_test(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.csharp")
    base_src = CS_SETUP_BASE.replace("BaseTest", "TestBase")
    root = _cs_repo(tmp_path, base=base_src, tests=CS_CONCRETE.replace(": BaseTest", ": TestBase"))
    (root / "tests/BaseTest.cs").unlink()
    (root / "tests/TestBase.cs").write_text(base_src)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"tests/LibTest.cs::LibTest": {"src/Lib.cs": {7}, "tests/LibTest.cs": {8}},
                                        "tests/LibTest.cs::MoreTest": {"src/Lib.cs": {7}, "tests/LibTest.cs": {8}}})
    base = base_src.replace("{\n}", "{\n    protected TestBase()\n    {\n        Lib.Other(0);\n    }\n}")
    (root / "tests/TestBase.cs").write_text(base)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/TestBase.cs": [_lines_of(base, "protected TestBase", "Lib.Other(0)")]},
                                   str(root))
    assert {"tests/LibTest.cs::LibTest", "tests/LibTest.cs::MoreTest"} <= set(sel.tests)


def test_a_new_test_of_a_csharp_test_class_another_extends_selects_both(graph, tmp_path):
    """A concrete test class is also a base class: a test it adds runs under the class extending it."""
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path, base=CS_SETUP_BASE, tests=CS_CONCRETE)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"tests/LibTest.cs::LibTest": {"src/Lib.cs": {7}, "tests/LibTest.cs": {8}},
                                        "tests/LibTest.cs::MoreTest": {"src/Lib.cs": {7}, "tests/LibTest.cs": {8}}})
    added = CS_CONCRETE.replace("        Lib.Twice(2);\n    }\n", "        Lib.Twice(2);\n    }\n\n    [Fact]\n"
                                "    public void Triples()\n    {\n        Lib.Other(3);\n    }\n", 1)
    (root / "tests/LibTest.cs").write_text(added)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/LibTest.cs": [_lines_of(added, "Triples", "Lib.Other(3)")]}, str(root))
    assert sorted(sel.tests) == ["tests/LibTest.cs::LibTest", "tests/LibTest.cs::MoreTest"]


def test_xunit_kinds_of_fact_are_test_attributes():
    assert test_impact._jvm_test_annotated(["Fact"]) and test_impact._jvm_test_annotated(["Xunit.TheoryAttribute"])
    assert test_impact._jvm_test_annotated(["ConditionalFact"]) and test_impact._jvm_test_annotated(["TestMethod"])
    assert not test_impact._jvm_test_annotated(["Obsolete", "InlineData"])


CS_UNIT_TESTS = """\
namespace Ex.Unit;

public class UnitTest
{
    [Fact]
    public void Plain()
    {
        Lib.Other(1);
    }
}

public class Derived : Ex.Tests.LibTest
{
}

public abstract class AbstractUnitTest
{
    [Fact]
    public void Never()
    {
    }
}
"""


def test_a_csharp_test_class_no_runner_lists_runs_on_every_change(graph, tmp_path, capsys, monkeypatch):
    """#1334: a test project no runner records (an `exclude` glob caught it) has no coverage, yet
    CI runs it. A whole recording finds its classes in the graph, warns, and `tests-for` selects
    them on every change -- even when the runner's own list, which lacks them, is given."""
    pytest.importorskip("auryn.ingestors.csharp")
    from auryn import cli
    from auryn.core import test_collect

    root = _cs_repo(tmp_path)
    (root / "unit").mkdir()
    (root / "unit/Unit.Tests.csproj").write_text("<Project />\n")
    (root / "unit/UnitTest.cs").write_text(CS_UNIT_TESTS)
    _ingest(graph, root)
    res0 = test_collect.Collected(coverage={k: {p: set(v) for p, v in f.items()} for k, f in CS_IDS.items()},
                                  listed=sorted(CS_IDS))
    cli._ingest_collected(graph, root, None, res0, unmark=True, whole_runners=True, subset=False, since=None,
                          clean=False, started_at=None)
    never = ["unit/UnitTest.cs::Derived", "unit/UnitTest.cs::UnitTest"]  # not the abstract class
    assert test_impact.never_listed_tests(graph) == never
    err = capsys.readouterr().err
    assert "2 tests in 1 test project(s) no runner lists" in err and "unit: 2 (e.g. unit/UnitTest.cs::Derived)" in err
    # any change, one no recorded test reaches included, selects them, with the reason
    sel = test_impact.select_tests(graph, {"src/Lib.cs": [(12, 12)]}, str(root))
    assert {r: sel.tests[r] for r in never} == {r: [test_impact.NEVER_LISTED] for r in never}
    sel = test_impact.select_tests(graph, {"src/Lib.cs": [(7, 7)]}, str(root), test_list=sorted(CS_IDS))
    assert set(never) <= set(sel.tests) and not sel.not_listed
    # through the CLI: the reason in `tests`, the ids in `unrecorded_tests`, a note in the plain output
    from click.testing import CliRunner
    repo = git.Repo.init(str(root), initial_branch="main")
    actor = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    base = repo.index.commit("base", author=actor, committer=actor).hexsha
    (root / "src/Lib.cs").write_text(CS_LIB.replace("return x;", "return x + 0;"))
    repo.git.add(A=True)
    repo.index.commit("edit", author=actor, committer=actor)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    args = ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD"]
    res = CliRunner().invoke(cli.cli, [*args, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    doc = json.loads(res.stdout[res.stdout.index("{"):])
    assert doc["unrecorded_tests"] == never and all(doc["tests"][r] == [test_impact.NEVER_LISTED] for r in never)
    res = CliRunner().invoke(cli.cli, args)
    assert res.exit_code == 0 and "2 selected tests are in no runner's list" in res.output  # (stderr)
    assert set(never) <= set(res.output.split())
    # a malformed acknowledgement only costs its silence: the warning is given in full
    (root / ".auryn").mkdir()
    (root / ".auryn/tests.toml").write_text("unrecorded = 1\n")
    capsys.readouterr()
    cli._ingest_collected(graph, root, None, res0, unmark=True, whole_runners=True, subset=False, since=None,
                          clean=False, started_at=None)
    err = capsys.readouterr().err
    assert "`unrecorded` is a list" in err and "2 tests in 1 test project(s)" in err
    # a recording that lists them (the project added to a runner) clears them
    res0.listed = sorted([*CS_IDS, *never])
    cli._ingest_collected(graph, root, None, res0, unmark=True, whole_runners=True, subset=False, since=None,
                          clean=False, started_at=None)
    assert test_impact.never_listed_tests(graph) == []
    assert not test_impact.select_tests(graph, {"src/Lib.cs": [(12, 12)]}, str(root)).tests


def test_no_runner_of_a_language_lists_none_of_its_test_classes(graph, tmp_path):
    """A repository whose runners list no C# test gets no C# ids: it has no runner to name them."""
    pytest.importorskip("auryn.ingestors.csharp")
    root = _cs_repo(tmp_path)
    _ingest(graph, root)
    assert test_impact.update_never_listed_tests(graph, ["pkg/tests/test_lib.py::test_area"]) == []
    assert test_impact.update_never_listed_tests(graph, ["tests/LibTest.cs::LibTest::Inner"]) == [
        "tests/LibTest.cs::LibTest"]


def test_a_junit_class_no_runner_lists_is_named_by_its_methods(graph, tmp_path):
    """The JVM's ids name methods: a class none of whose methods the runners list is never recorded,
    each of its tests (inherited ones too) by id; an abstract class runs none of its own."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    _ingest(graph, root)
    ids = test_impact.class_test_ids(graph)
    assert sorted(i for v in ids.values() for i in v) == sorted(JAVA_IDS)
    assert test_impact.update_never_listed_tests(graph, ["src/test/java/org/ex/LibTest.java::LibTest::doubles"]) == [
        "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"]
    assert test_impact.update_never_listed_tests(graph, sorted(JAVA_IDS)) == []



def test_unlisted_junit_classes_through_interfaces_and_disabled_bases(graph, tmp_path):
    """A default test reaches a class through an interface extending another; a `@Disabled` abstract
    base doesn't disable the enabled class running its tests (JUnit doesn't inherit the mark), a
    disabled class runs none."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    more = {"Contract.java": "package org.ex;\n\nimport org.junit.jupiter.api.Test;\n\npublic interface Contract {\n"
                             "    @Test\n    default void holds() {\n    }\n}\n",
            "SubContract.java": "package org.ex;\n\npublic interface SubContract extends Contract {\n}\n",
            "ContractTest.java": "package org.ex;\n\nclass ContractTest implements SubContract {\n}\n",
            "OffBase.java": "package org.ex;\n\nimport org.junit.jupiter.api.Disabled;\nimport org.junit.jupiter.api.Test;\n\n"
                            "@Disabled\npublic abstract class OffBase {\n    @Test\n    void base() {\n    }\n}\n",
            "OnTest.java": "package org.ex;\n\nclass OnTest extends OffBase {\n}\n",
            "OffTest.java": "package org.ex;\n\nimport org.junit.jupiter.api.Disabled;\n\n@Disabled\nclass OffTest extends OnTest {\n}\n"}
    for name, text in more.items():
        (root / "src/test/java/org/ex" / name).write_text(text)
    _ingest(graph, root)
    t = "src/test/java/org/ex/"
    assert test_impact.update_never_listed_tests(graph, sorted(JAVA_IDS)) == [
        f"{t}ContractTest.java::ContractTest::holds", f"{t}OnTest.java::OnTest::base"]
    # one whose file the change deletes isn't selected
    (root / "src/test/java/org/ex/OnTest.java").unlink()
    sel = test_impact.select_tests(graph, {"src/main/java/org/ex/Lib.java": [(5, 5)]}, str(root))
    assert sel.tests[f"{t}ContractTest.java::ContractTest::holds"] == [test_impact.NEVER_LISTED]
    assert f"{t}OnTest.java::OnTest::base" not in sel.tests


JAVA_INIT = """\
package org.ex;

public class Init {
    static int state;
    static final int BASE = 1;
    static final int SIDE = register(BASE);
    static final int[] TABLE = new int[2];
    static final int DIV = 10 / BASE;
    static final int READY = 0;

    static int register(int x) {
        state = x;
        return x;
    }

    static int read() {
        return state;
    }
}
"""


def test_a_field_whose_value_or_old_value_or_dependent_runs_code_keeps_the_file_rules(graph, tmp_path):
    """Only a value of literals, operators and plain names is a value its readers alone see: a
    construction, a division, a value computed from it that runs code, or an old value that did
    (`= register()` turned `= 0`) leave the class-load rules on too."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    init = "src/main/java/org/ex/Init.java"
    (root / init).write_text(JAVA_INIT)
    _ingest(graph, root)
    loads = "src/test/java/org/ex/LibTest.java::LibTest::doubles"  # ran the class's initializer only
    test_impact.ingest_coverage(graph, {loads: {init: {6, 7, 8, 17}}})

    def picks(line, old=None):
        old_root = None
        if old is not None:
            (tmp_path / "old" / init).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / "old" / init).write_text(old)
            old_root = str(tmp_path / "old")
        return sorted(test_impact.select_tests(graph, {init: [(line, line)]}, str(root), old_root=old_root).tests)
    assert picks(7) == [loads]   # TABLE: a construction
    assert picks(8) == [loads]   # DIV: a division
    assert picks(5) == [loads]   # BASE: SIDE, computed from it, calls register()
    assert picks(9) == []        # READY: a literal nothing reads
    assert picks(9, JAVA_INIT.replace("READY = 0", "READY = register(2)")) == [loads]  # it called register()


def test_a_test_that_reads_a_changed_field_itself_is_selected(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path, JAVA_TESTS.replace("        Lib.twice(2);", "        Lib.twice(Calc.B);"))
    calc = "src/main/java/org/ex/Calc.java"
    (root / calc).write_text(JAVA_CALC)
    _ingest(graph, root)
    t = "src/test/java/org/ex/LibTest.java::LibTest::doubles"
    test_impact.ingest_coverage(graph, {t: {"src/main/java/org/ex/Lib.java": {5}}})
    assert t in test_impact.select_tests(graph, {calc: [(4, 4)]}, str(root)).tests


def test_a_new_base_test_runs_under_a_subclass_with_a_same_named_helper(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path, JAVA_TESTS.replace("    void helper() {\n    }\n", "    void added(int n) {\n    }\n"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, JAVA_IDS)
    base = JAVA_BASE.replace("    @Test\n    void inherited()", "    @Test\n    void added() {\n    }\n\n    @Test\n    void inherited()")
    (root / "src/test/java/org/ex/BaseTest.java").write_text(base)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"src/test/java/org/ex/BaseTest.java": [(6, 8)]}, str(root))
    assert "src/test/java/org/ex/LibTest.java::LibTest::added" in sel.tests


def test_field_changes_that_write_delete_side_effects_or_feed_another_class_keep_the_load_rules(graph, tmp_path):
    """`counter++` writes; a deleted `SIDE = register()` beside an unchanged field stops a side
    effect; `State.VALUE = register(Config.VALUE)` runs code in another class as it loads: each
    selects the tests that loaded the class, not only the readers."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    conf, state = "src/main/java/org/ex/Config.java", "src/main/java/org/ex/State.java"
    conf_text = ("package org.ex;\n\npublic class Config {\n    static int counter;\n    static final int VALUE = 1;\n"
                 "    static int BUMP = counter++;\n    static final int KEEP = 2;\n}\n")
    state_text = ("package org.ex;\n\npublic class State {\n    static int state;\n"
                  "    static final int VALUE = register(Config.VALUE);\n\n"
                  "    static int register(int x) {\n        state = x;\n        return x;\n    }\n\n"
                  "    static int read() {\n        return state;\n    }\n}\n")
    (root / conf).write_text(conf_text)
    (root / state).write_text(state_text)
    _ingest(graph, root)
    loads_conf, loads_state = ("src/test/java/org/ex/LibTest.java::LibTest::doubles",
                               "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep")
    test_impact.ingest_coverage(graph, {loads_conf: {conf: {6}}, loads_state: {state: {5, 13}}})
    old = tmp_path / "old"
    (old / conf).parent.mkdir(parents=True, exist_ok=True)

    def picks(line, old_text):
        (old / conf).write_text(old_text)
        return sorted(test_impact.select_tests(graph, {conf: [(line, line)]}, str(root), old_root=str(old)).tests)
    assert loads_conf in picks(6, conf_text.replace("counter++", "0"))            # BUMP writes counter
    deleted = conf_text.replace("    static final int KEEP = 2;\n", "    static final int KEEP = 2;\n    static int SIDE = Lib.twice(1);\n")
    assert loads_conf in picks(7, deleted)                                        # SIDE = ...(...) deleted after KEEP
    assert loads_state in picks(5, conf_text.replace("VALUE = 1", "VALUE = 3"))  # State.VALUE = register(Config.VALUE)
    assert picks(7, conf_text.replace("KEEP = 2", "KEEP = 5")) == []             # an unread literal: nothing


def test_an_inherited_test_resolves_over_a_same_named_helper(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path, JAVA_TESTS.replace("    void helper() {\n    }\n", "    void inherited(int n) {\n    }\n"))
    _ingest(graph, root)
    rep = test_impact.ingest_coverage(graph, JAVA_IDS)
    assert rep.unresolved == []
    marked = graph.query("MATCH (c)-[:HAS_METHOD]->(t {is_test: true, name: 'inherited'}) RETURN c.name").result_set
    assert marked == [["BaseTest"]]


def test_a_field_read_outside_any_method_or_changed_to_code_still_selects_its_tests(graph, tmp_path):
    """A literal read only by an annotation or a static block runs as its class loads; a value that
    runs code (javac inlines `6 / 2` too) still selects its readers."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    conf, user = "src/main/java/org/ex/Conf2.java", "src/main/java/org/ex/User.java"
    conf_text = ("package org.ex;\n\npublic class Conf2 {\n    static final int SECONDS = 5;\n"
                 "    static final int HALF = 6 / 2;\n\n    static int half() {\n        return HALF;\n    }\n}\n")
    user_text = ("package org.ex;\n\npublic class User {\n    static {\n"
                 "        System.setProperty(\"s\", \"\" + Conf2.SECONDS);\n    }\n\n"
                 "    static int one() {\n        return 1;\n    }\n}\n")
    (root / conf).write_text(conf_text)
    (root / user).write_text(user_text)
    _ingest(graph, root)
    loads_user, reads_half = ("src/test/java/org/ex/LibTest.java::LibTest::doubles",
                              "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep")
    test_impact.ingest_coverage(graph, {loads_user: {user: {5, 9}}, reads_half: {conf: {8}}})
    assert loads_user in test_impact.select_tests(graph, {conf: [(4, 4)]}, str(root)).tests   # SECONDS, in User's static block
    assert reads_half in test_impact.select_tests(graph, {conf: [(5, 5)]}, str(root)).tests   # HALF = 6 / 2


def test_a_new_class_with_only_inherited_tests_runs_them(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, JAVA_IDS)
    extra = "src/test/java/org/ex/ExtraTest.java"
    (root / extra).write_text("package org.ex;\n\nclass ExtraTest extends BaseTest {\n}\n")
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {extra: [(1, 4)]}, str(root))
    assert extra + "::ExtraTest::inherited" in sel.tests



def test_static_block_files_instance_fields_and_non_inert_chains(graph, tmp_path):
    """A class of only a static block reads a constant as it loads; an instance field is the file's
    (its constructors run it); `BASE = 6 / 2` still reaches what reads `LIMIT = BASE * 3`."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    conf, boot, model = "src/main/java/org/ex/K.java", "src/main/java/org/ex/Boot.java", "src/main/java/org/ex/Model.java"
    (root / conf).write_text("package org.ex;\n\npublic class K {\n    static final int VALUE = 1;\n"
                             "    static final int BASE = 6 / 2;\n    static final int LIMIT = BASE * 3;\n\n"
                             "    static int limit() {\n        return LIMIT;\n    }\n}\n")
    (root / boot).write_text("package org.ex;\n\nclass Boot {\n    static {\n        System.setProperty(\"v\", \"\" + K.VALUE);\n    }\n}\n")
    (root / model).write_text("package org.ex;\n\npublic class Model {\n    public int status = 1;\n}\n")
    _ingest(graph, root)
    a, b = "src/test/java/org/ex/LibTest.java::LibTest::doubles", "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"
    test_impact.ingest_coverage(graph, {a: {boot: {5}, model: {4}}, b: {conf: {9}}})
    assert a in test_impact.select_tests(graph, {conf: [(4, 4)]}, str(root)).tests    # Boot's static block
    assert b in test_impact.select_tests(graph, {conf: [(5, 5)]}, str(root)).tests    # BASE -> LIMIT -> limit()
    assert a in test_impact.select_tests(graph, {model: [(4, 4)]}, str(root)).tests   # an instance field: covered


def test_an_inherited_test_resolves_over_a_nearer_helper(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path, JAVA_TESTS.replace("class LibTest extends BaseTest {", "class LibTest extends Middle {"))
    (root / "src/test/java/org/ex/Middle.java").write_text(
        "package org.ex;\n\nabstract class Middle extends BaseTest {\n    void inherited(int n) {\n    }\n}\n")
    _ingest(graph, root)
    assert test_impact.ingest_coverage(graph, JAVA_IDS).unresolved == []
    marked = graph.query("MATCH (c)-[:HAS_METHOD]->(t {is_test: true, name: 'inherited'}) RETURN c.name").result_set
    assert marked == [["BaseTest"]]


def test_round7_lifecycle_new_class_with_helper_and_dependent_initializers(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    conf, user, model = ("src/main/java/org/ex/K3.java", "src/main/java/org/ex/U3.java",
                         "src/main/java/org/ex/M3.java")
    (root / conf).write_text("package org.ex;\n\npublic class K3 {\n    static final int BASE = 4 / 2;\n"
                             "    static final int DEFAULT = 1;\n}\n")
    (root / user).write_text("package org.ex;\n\npublic class U3 {\n    static final java.util.List<Integer> L = "
                             "java.util.List.of(K3.BASE);\n\n    static int one() {\n        return 1;\n    }\n}\n")
    (root / model).write_text("package org.ex;\n\npublic class M3 {\n    public int code = K3.DEFAULT;\n}\n")
    _ingest(graph, root)
    a, b = "src/test/java/org/ex/LibTest.java::LibTest::doubles", "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"
    test_impact.ingest_coverage(graph, {a: {user: {4, 7}}, b: {model: {4}}})
    assert a in test_impact.select_tests(graph, {conf: [(4, 4)]}, str(root)).tests   # non-inert BASE, used by U3.L
    assert b in test_impact.select_tests(graph, {conf: [(5, 5)]}, str(root)).tests   # DEFAULT -> instance field code
    # a @BeforeEach added to an existing test class runs before each of its tests
    tests = root / "src/test/java/org/ex/LibTest.java"
    old = str(tmp_path / "old")
    import shutil
    shutil.copytree(root, old)
    text = tests.read_text()
    at = text.index("{", text.index("class LibTest")) + 1
    tests.write_text(text[:at] + "\n    @org.junit.jupiter.api.BeforeEach\n    void up() {\n    }\n" + text[at:])
    _ingest(graph, root)
    lo = text[:at].count("\n") + 2
    sel = test_impact.select_tests(graph, {"src/test/java/org/ex/LibTest.java": [(lo, lo + 2)]}, str(root), old_root=old)
    assert a in sel.tests
    # a new class that extends a test base and defines a helper still runs what it inherits
    extra = "src/test/java/org/ex/Extra2Test.java"
    (root / extra).write_text("package org.ex;\n\nclass Extra2Test extends BaseTest {\n    void helper() {\n    }\n}\n")
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {extra: [(1, 6)]}, str(root), old_root=old)
    assert extra + "::Extra2Test::inherited" in sel.tests


def test_an_added_line_with_context_and_no_source_keeps_the_hunk():
    diff = ("diff --git a/A.java b/A.java\n--- a/A.java\n+++ b/A.java\n@@ -1,6 +1,7 @@\n"
            " class A {\n     int a = 1;\n     int b = 2;\n+    int c = 3;\n     int d = 4;\n     int e = 5;\n }\n")
    none = lambda _p: None  # noqa: E731
    assert test_impact.code_changes(diff, none, none) == {"A.java": [(1, 7)]}


def test_a_lifecycle_hook_added_to_a_base_selects_its_subclasses_tests(graph, tmp_path):
    pytest.importorskip("auryn.ingestors.java")
    import shutil
    root = _java_repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, JAVA_IDS)
    old = str(tmp_path / "old")
    shutil.copytree(root, old)
    base = root / "src/test/java/org/ex/BaseTest.java"
    text = base.read_text()
    at = text.index("{", text.index("class BaseTest")) + 1
    base.write_text(text[:at] + "\n    @org.junit.jupiter.api.BeforeEach\n    void up() {\n    }\n" + text[at:])
    _ingest(graph, root)
    lo = text[:at].count("\n") + 2
    sel = test_impact.select_tests(graph, {"src/test/java/org/ex/BaseTest.java": [(lo, lo + 2)]}, str(root), old_root=old)
    assert "src/test/java/org/ex/LibTest.java::LibTest::doubles" in sel.tests


def test_a_non_code_file_with_no_tests_in_its_folder_widens_to_the_nearest_tests(graph, tmp_path):
    """A stylesheet or data file the application loads, its tests kept in a folder apart: its own
    folder holds no tests, so it selects those of the nearest folder above that does -- and every
    test when only the repository root does. A file in a folder with tests keeps that folder's."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    both = ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]
    sel = test_impact.select_tests(graph, {"pkg/assets/style.css": [(1, 1)]})
    assert (sorted(sel.tests), sel.run_all) == (both, [])                 # widened to pkg/
    (root / "web" / "static").mkdir(parents=True)
    (root / "web" / "views.py").write_text("def index():\n    return open('static/app.css').read()\n")
    (root / "ci" / "scripts").mkdir(parents=True)
    (root / "ci" / "scripts" / "gate.py").write_text("def gate():\n    return 0\n")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {**COVERAGE, "pkg/tests/test_lib.py::test_area": {
        **COVERAGE["pkg/tests/test_lib.py::test_area"], "web/views.py": {2}}})
    sel = test_impact.select_tests(graph, {"web/static/app.css": [(1, 1)]})
    assert (sel.tests, sel.run_all) == ({}, ["web/static/app.css"])        # among code tests run: up to the root
    # among code no test runs (CI scripts): no folder it climbs to is read by a test run
    sel = test_impact.select_tests(graph, {"ci/scripts/gate.yml": [(1, 1)]})
    assert (sel.tests, sel.run_all) == ({}, [])
    # a folder with no code and no tests (CI, deployment): read by no test run
    for path in ("docs/logo.png", "README.md", "deploy/k8s/app.yaml"):
        sel = test_impact.select_tests(graph, {path: [(1, 1)]})
        assert (sel.tests, sel.run_all) == ({}, []), path
    # a CI workflow is read by the service that runs the tests: it may change their environment
    sel = test_impact.select_tests(graph, {".github/workflows/ci.yml": [(1, 1)]})
    assert sel.run_all == [".github/workflows/ci.yml"]


def test_a_ci_services_config_beside_code_the_tests_run_selects_the_tests_naming_it(graph, tmp_path):
    """Dependabot's, Codecov's or a labeler's config: the CI service reads it, not a test run. Code
    the tests run beside it (.github/scripts) doesn't make its folder every test's: it selects the
    tests naming it (one may read it as data) and the tests running code naming it -- not every
    test. A script there the tests run is selected by its coverage, as any code."""
    root, repo = _repo(tmp_path)
    (root / ".github" / "scripts").mkdir(parents=True)
    (root / ".github" / "workflows").mkdir()
    (root / ".github" / "scripts" / "gate.py").write_text("def gate():\n    return open('labels.yml').read()\n")
    (root / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (root / ".github" / "dependabot.yml").write_text("version: 2\n")
    (root / ".github" / "labels.yml").write_text("- bug\n")
    (root / ".github" / "labeler.yml").write_text("x: y\n")
    (root / "codecov.yml").write_text("comment: false\n")
    (root / "pkg" / "tests" / "test_ci.py").write_text(
        "def test_gate():\n    assert True\n\n\ndef test_release():\n    assert open('release.yml')\n\n\n"
        "def test_show():\n    from pkg.show import show\n    assert show()\n")
    (root / "pkg" / "badge.py").write_text("TEXT = open('labeler.yml').read()\n")  # read as it loads
    (root / "pkg" / "banner.py").write_text("TEXT = open('banner.yml').read()\n")  # ...at import, before any test
    (root / "pkg" / "show.py").write_text("from pkg.banner import TEXT\n\n\ndef show():\n    return TEXT\n")
    (root / ".github" / "banner.yml").write_text("hi\n")
    (root / ".github" / "environment.yml").write_text("dependencies: []\n")
    (root / "web").mkdir()
    (root / "web" / "badge.test.js").write_text("test('badge', () => require('fs').readFileSync('codecov.yml'));\n")
    repo.git.add(A=True)
    repo.index.commit("ci", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    gate, release = "pkg/tests/test_ci.py::test_gate", "pkg/tests/test_ci.py::test_release"
    test_impact.ingest_coverage(graph, {**COVERAGE, gate: {".github/scripts/gate.py": {2}, "pkg/tests/test_ci.py": {2}},
                                        release: {"pkg/tests/test_ci.py": {6}, "pkg/badge.py": {1}},
                                        "web/badge.test.js": {"web/badge.test.js": {1}},
                                        "pkg/tests/test_ci.py::test_show": {"pkg/show.py": {5}}},
                                everywhere={"pkg/banner.py": {1}})
    def sel(path):
        return test_impact.select_tests(graph, {path: [(1, 1)]}, source_root=str(root))
    assert (sel(".github/dependabot.yml").tests, sel(".github/dependabot.yml").run_all) == ({}, [])
    # a workflow defines the jobs the tests run in (their Python, environment, install steps): every test
    assert sel(".github/workflows/ci.yml").run_all == [".github/workflows/ci.yml"]
    assert (list(sel("codecov.yml").tests), sel("codecov.yml").run_all) == (["web/badge.test.js"], [])  # any language
    assert list(sel(".github/labeler.yml").tests) == [release]  # module-level code naming it ran under it
    assert list(sel(".github/banner.yml").tests) == ["pkg/tests/test_ci.py::test_show"]  # read at import: its users
    assert sel(".github/environment.yml").run_all == [".github/environment.yml"]  # a dependency spec: every test
    assert (list(sel(".github/labels.yml").tests), sel(".github/labels.yml").run_all) == ([gate], [])  # run code naming it
    (root / ".github" / "workflows" / "release.yml").write_text("on: push\n")
    assert sel(".github/workflows/release.yml").run_all == [".github/workflows/release.yml"]  # named or not
    assert list(sel(".github/scripts/gate.py").tests) == [gate]           # loaded: its coverage


def test_a_module_of_dataclasses_run_at_import_selects_the_tests_of_the_code_using_it(graph, tmp_path):
    """A module of dataclasses runs at import, before any test, and has no function a test runs:
    coverage can't say who reads it. The code using it does -- a file importing it (`from pkg import
    model as m` too, or through a file re-exporting it) or naming a class of it -- so the tests
    running that code, and the tests importing it, are selected, not every test. With no such
    file, every test still runs."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "model.py").write_text(
        "from dataclasses import dataclass\n\n\n@dataclass\nclass Shape:\n    sides: int = 4\n")
    (root / "pkg" / "geo.py").write_text("from pkg import model as m\n\n\ndef corners():\n    return m.Shape().sides\n")
    (root / "pkg" / "adapter.py").write_text("from pkg.model import Shape  # noqa: F401\n")  # re-exports it
    (root / "pkg" / "facade.py").write_text("from pkg import adapter\n\n\ndef sides():\n    return adapter.Shape().sides\n")
    (root / "pkg" / "tests" / "test_facade.py").write_text("from pkg.facade import sides\n\n\ndef test_sides():\n"
                                                         "    assert sides() == 4\n")
    (root / "pkg" / "plain.py").write_text("def one():\n    return 1\n")
    (root / "pkg" / "settings").mkdir()
    (root / "pkg" / "settings" / "__init__.py").write_text("LIMIT = 3\n")
    (root / "pkg" / "conf.py").write_text("from pkg import settings\n\n\ndef limit():\n    return settings.LIMIT\n")
    (root / "pkg" / "tests" / "test_conf.py").write_text("from pkg.conf import limit\n\n\ndef test_limit():\n"
                                                       "    assert limit() == 3\n")
    (root / "pkg" / "tests" / "test_geo.py").write_text("from pkg.geo import corners\n\n\ndef test_corners():\n"
                                                      "    assert corners() == 4\n")
    (root / "pkg" / "tests" / "test_plain.py").write_text("from pkg.plain import one\n\n\ndef test_one():\n"
                                                        "    assert one() == 1\n")
    repo.git.add(A=True)
    repo.index.commit("model", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    corners, one = "pkg/tests/test_geo.py::test_corners", "pkg/tests/test_plain.py::test_one"
    sides, conf = "pkg/tests/test_facade.py::test_sides", "pkg/tests/test_conf.py::test_limit"
    test_impact.ingest_coverage(graph, {**COVERAGE, corners: {"pkg/geo.py": {5}, "pkg/tests/test_geo.py": {5}},
                                        one: {"pkg/plain.py": {2}, "pkg/tests/test_plain.py": {5}},
                                        sides: {"pkg/facade.py": {5}, "pkg/tests/test_facade.py": {5}},
                                        conf: {"pkg/conf.py": {5}, "pkg/tests/test_conf.py": {5}}},
                                everywhere={"pkg/model.py": {1, 4, 5, 6}, "pkg/settings/__init__.py": {1}}, complete=True)
    sel = test_impact.select_tests(graph, {"pkg/model.py": [(6, 6)]}, source_root=str(root))
    assert (sorted(sel.tests), sel.run_all) == ([sides, corners], [])
    # the user's code is setup shared by a file's tests (its coverage names the first): all of them;
    # or run once per process: any test
    fid = next(s.id for s in test_impact.callable_spans(graph)["pkg/facade.py"])
    graph.query("MATCH (n {id: $id}) SET n._order_scope = ['pkg/tests/test_plain.py']", {"id": fid})
    sel = test_impact.select_tests(graph, {"pkg/model.py": [(6, 6)]}, source_root=str(root))
    assert (sorted(sel.tests), sel.run_all) == ([sides, corners, one], [])
    graph.query("MATCH (n {id: $id}) SET n._order_dependent = true", {"id": fid})
    assert test_impact.select_tests(graph, {"pkg/model.py": [(6, 6)]}, source_root=str(root)).run_all == ["pkg/model.py"]
    graph.query("MATCH (n {id: $id}) SET n._import_time = true, n._order_check = true", {"id": fid})  # both runs saw it
    assert test_impact.select_tests(graph, {"pkg/model.py": [(6, 6)]}, source_root=str(root)).run_all == ["pkg/model.py"]
    graph.query("MATCH (n {id: $id}) REMOVE n._order_scope, n._order_dependent, n._import_time, n._order_check",
                {"id": fid})
    # constants in a subpackage's __init__.py, imported as `from pkg import settings`
    sel = test_impact.select_tests(graph, {"pkg/settings/__init__.py": [(1, 1)]}, source_root=str(root))
    assert (list(sel.tests), sel.run_all) == ([conf], [])
    for f in ("geo.py", "adapter.py", "facade.py"):  # nothing uses it now
        (root / "pkg" / f).write_text("def corners():\n    return 4\n")
    repo.git.add(A=True)
    repo.index.commit("unused", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/model.py": [(6, 6)]}, source_root=str(root))
    assert sel.run_all == ["pkg/model.py"]


def test_a_module_of_dataclasses_re_exported_by_its_package_selects_the_tests_of_the_package_users(graph, tmp_path):
    """A package's __init__.py re-exporting a dataclass module (`from . import parts as exposed`), and
    a `from parts import *`, leave no edge to it: the users read it through them, and their tests
    are selected with those importing the module directly -- the latter don't stand for every user."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "kit").mkdir()
    (root / "pkg" / "kit" / "__init__.py").write_text("from . import parts as exposed  # noqa: F401\n")
    (root / "pkg" / "kit" / "parts.py").write_text(
        "from dataclasses import dataclass\n\n\n@dataclass\nclass Part:\n    n: int = 1\n")
    (root / "pkg" / "kitapp.py").write_text("import pkg.kit as kit\n\n\ndef count():\n    return kit.exposed.Part().n\n")
    (root / "pkg" / "tests" / "test_kitapp.py").write_text("from pkg.kitapp import count\n\n\ndef test_count():\n"
                                                         "    assert count() == 1\n")
    (root / "pkg" / "tests" / "test_parts.py").write_text("from pkg.kit.parts import Part\n\n\ndef test_part():\n"
                                                        "    assert Part().n == 1\n")
    (root / "pkg" / "star.py").write_text("from pkg.kit.parts import\t*  # noqa: F403\n\n\ndef made():\n"
                                          "    return Part()  # noqa: F405\n")  # no IMPORTS edge for `*`
    (root / "pkg" / "tests" / "test_star.py").write_text("from pkg.star import made\n\n\ndef test_made():\n"
                                                       "    assert made()\n")
    repo.git.add(A=True)
    repo.index.commit("kit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    count, part = "pkg/tests/test_kitapp.py::test_count", "pkg/tests/test_parts.py::test_part"
    made = "pkg/tests/test_star.py::test_made"
    test_impact.ingest_coverage(graph, {**COVERAGE, count: {"pkg/kitapp.py": {5}, "pkg/tests/test_kitapp.py": {5}},
                                        made: {"pkg/star.py": {5}, "pkg/tests/test_star.py": {5}},
                                        part: {"pkg/tests/test_parts.py": {5}}},
                                everywhere={"pkg/kit/parts.py": {1, 4, 5, 6}, "pkg/kit/__init__.py": {1}}, complete=True)
    sel = test_impact.select_tests(graph, {"pkg/kit/parts.py": [(6, 6)]}, source_root=str(root))
    assert (sorted(sel.tests), sel.run_all) == ([count, part, made], [])


@pytest.mark.parametrize("path", [
    "build_tools/github/pylatest_conda_forge_mkl_linux-64_conda.lock", "build_tools/github/debian_32bit_lock.txt",
    "ci/requirements.txt", "ci/requirements-dev.in", "ci/test_requirements.txt", "ci/constraints.txt",
    "ci/environment.yml", "ci/py312_environment.yml", "ci/Pipfile.lock", "tools/uv.lock", "ci/poetry.lock",
    "ci/requirements3.txt", "ci/constraints312.txt", "ci/environment312.yml", "ci/conda-lock.yml",
    "docs/requirements.txt", "docs/uv.lock", "ci/_lock.txt"])
def test_a_dependency_lock_or_spec_anywhere_runs_every_test(graph, tmp_path, path):
    """A CI job installs the tests' environment from it: a change may break any test, wherever the
    file is -- not only the tests of its folder, nor none for a folder no test reads."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    sel = test_impact.select_tests(graph, {path: [(1, 1)]})
    assert sel.run_all == [path]


def test_a_nested_javascript_lockfile_it_cant_read_keeps_its_folders_tests(graph, tmp_path):
    """A JavaScript lockfile whose old side or format can't be read: its folder's tests, as
    before -- not every test, the rule for the other dependency files."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    sel = test_impact.select_tests(graph, {"pkg/tests/yarn.lock": [(1, 1)]})
    assert (sorted(sel.tests), sel.run_all) == (
        ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"], [])


@pytest.mark.parametrize("path", ["ci/clock.txt", "ci/deadlock.yml", "ci/blocks.yml", "ci/scripts/gate.yml",
                                  "ci/lock.json", "ci/lock_data.json", "ci/environments.md"])
def test_a_name_merely_containing_lock_is_not_a_dependency_file(graph, tmp_path, path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    assert test_impact.select_tests(graph, {path: [(1, 1)]}).run_all == []


def test_a_test_modules_top_level_change_selects_its_tests_and_its_importers(graph, tmp_path):
    """A changed import or constant at a test module's top level, or a function it runs there
    (`LIMIT = make_limit()`): its own tests (its import ran it) and the tests of a test module
    importing it (that import found it loaded: coverage can't tell), not every test."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(
        "import os\n" + TESTS + "\n\ndef make_limit():\n    return 3\n\n\nLIMIT = make_limit()\n")
    (root / "pkg" / "tests" / "test_uses.py").write_text(
        "from pkg.tests.test_lib import LIMIT\n\n\ndef test_limit():\n    assert LIMIT == 3\n")
    (root / "pkg" / "tests" / "test_other.py").write_text("def test_other():\n    assert True\n")
    repo.git.add(A=True)
    repo.index.commit("tests", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    # test_lib.py's import ran lines 1, 2, 15 (make_limit's body) and 18: its own test's (read_pytest_json)
    cov = {"pkg/tests/test_lib.py::test_area": {"pkg/lib.py": {2, 6}, "pkg/tests/test_lib.py": {1, 2, 6, 15, 18}},
           "pkg/tests/test_uses.py::test_limit": {"pkg/tests/test_uses.py": {1, 5}},
           "pkg/tests/test_other.py::test_other": {"pkg/tests/test_other.py": {2}}}
    test_impact.ingest_coverage(graph, cov, everywhere={}, complete=True)
    for line in (1, 15, 18):  # the import, the helper's body, the constant
        sel = test_impact.select_tests(graph, {"pkg/tests/test_lib.py": [(line, line)]}, source_root=str(root))
        assert sel.run_all == [], line
        assert {"pkg/tests/test_lib.py::test_area", "pkg/tests/test_uses.py::test_limit"} <= set(sel.tests), line
        assert not any(t.startswith("pkg/tests/test_other.py") for t in sel.tests), line


def test_code_in_a_file_no_coverage_run_measured_selects_the_tests_importing_it(graph, tmp_path):
    """A test helper the coverage never saw run (it runs in the test runner's own process, the run
    measured the application's): its callers may be missing from CALLS (a call through an untyped
    value), so the tests whose files import it, directly or through another file, are selected.
    Code in a file the run did measure, which no test entered, is still only flagged."""
    root, repo = _ts_repo(tmp_path)
    (root / "src" / "helper.ts").write_text("export function seed(x: number) {\n  return x * 2;\n}\n")
    (root / "src" / "page.ts").write_text("import { seed } from './helper';\nexport const page = { seed };\n")
    (root / "src" / "other.test.ts").write_text(
        "import { mul } from './other';\nimport { page } from './page';\n\n"
        "it('multiplies', () => {\n  expect(mul(page.seed(1), 3)).toBe(6);\n});\n")
    repo.git.add(A=True)
    repo.index.commit("helpers", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, TS_COVERAGE, source_root=str(root))
    sel = test_impact.select_tests(graph, {"src/helper.ts": [(2, 2)]}, source_root=str(root))
    assert list(sel.tests) == ["src/other.test.ts"]
    assert "which no coverage run measured" in sel.tests["src/other.test.ts"][0]
    # an import picks the candidates but doesn't show `seed` runs: it stays flagged
    assert sel.uncovered == ["ts://proj/module/src/helper.ts.func.seed(x)"]


def test_unmeasured_helpers_reach_callback_only_specs_and_module_level_changes(graph, tmp_path):
    """Review cases: a spec of callbacks only, not marked by any coverage run, is still found among
    an unmeasured helper's importers by its name; and a changed constant in an unmeasured file that
    also defines functions selects the importers too."""
    root, repo = _ts_repo(tmp_path)
    (root / "src" / "helper.ts").write_text(
        "export const LIMIT = 3;\nexport function seed(x: number) {\n  return x * LIMIT;\n}\n")
    (root / "src" / "fresh.test.ts").write_text(
        "import { seed } from './helper';\n\nit('seeds', () => {\n  expect(seed(1)).toBe(3);\n});\n")
    repo.git.add(A=True)
    repo.index.commit("helper", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, TS_COVERAGE, source_root=str(root))  # fresh.test.ts never ran
    for lines in ([(3, 3)], [(1, 1)]):  # in the function; the module-level constant
        sel = test_impact.select_tests(graph, {"src/helper.ts": lines}, source_root=str(root))
        assert list(sel.tests) == ["src/fresh.test.ts"], lines


def test_the_folder_climb_skips_tests_the_runner_does_not_list(graph, tmp_path):
    """A widened folder whose only test is one the runner's list no longer has does not stop the
    climb with nothing to run: the search goes on to the root, everything."""
    root, _ = _repo(tmp_path)
    (root / "other").mkdir()
    (root / "other" / "test_x.py").write_text("def test_x():\n    pass\n")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    listed = ["other/test_x.py::test_x"]  # pkg's recorded tests are gone from the runner's list
    sel = test_impact.select_tests(graph, {"pkg/assets/style.css": [(1, 1)]}, test_list=listed)
    assert sel.run_all == ["pkg/assets/style.css"]


def test_a_test_suites_own_data_selects_its_tests_when_only_the_code_under_test_is_measured(graph, tmp_path):
    """Valkey's shape: Tcl tests drive a C server, and the coverage names only the server's code --
    never a line of the test tree. A config or data file under the tests' own folder
    (tests/assets/default.conf, read by every server the tests start) climbs to the folder holding
    the tests, measured or not."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    only_code = {t: {p: ls for p, ls in cov.items() if not p.startswith("pkg/tests/")} for t, cov in COVERAGE.items()}
    test_impact.ingest_coverage(graph, only_code)
    both = ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]
    sel = test_impact.select_tests(graph, {"pkg/tests/assets/default.conf": [(1, 1)]})
    assert (sorted(sel.tests), sel.run_all) == (both, [])


def test_a_helper_the_tests_run_as_a_process_selects_the_tests_beside_it(graph, tmp_path):
    """A script the suite starts as its own process (Valkey's `exec tclsh tests/helpers/gen_write_load.tcl`)
    is neither called nor imported by any test, and no coverage run measures it: a change to it
    falls back to the tests of the folder holding it, rather than to nothing."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "helpers").mkdir()
    (root / "pkg" / "tests" / "helpers" / "gen_load.py").write_text("def main():\n    return 1\n")
    repo.git.add(A=True)
    repo.index.commit("helper", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    both = ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]
    sel = test_impact.select_tests(graph, {"pkg/tests/helpers/gen_load.py": [(2, 2)]})
    assert (sorted(sel.tests), sel.run_all) == (both, [])


def test_a_deleted_spec_does_not_stop_the_folder_climb(graph, tmp_path):
    """The folder's only spec was deleted in the same change (the graph still has it): the climb
    passes it by and reaches the tests above, rather than selecting it and then dropping it."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "sub").mkdir()
    (root / "pkg" / "tests" / "sub" / "only.test.ts").write_text("test('only', () => {});\n")
    repo.git.add(A=True)
    repo.index.commit("sub", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)

    def head(path):  # the change's new side: the spec is gone
        f = root / path
        return None if path.endswith("only.test.ts") or not f.is_file() else f.read_text()
    sel = test_impact.select_tests(graph, {"pkg/tests/sub/style.css": [(1, 1)],
                                           "pkg/tests/sub/only.test.ts": [(1, 1)]}, source_root=head)
    assert not any(t.startswith("pkg/tests/sub/only.test.ts") for t in sel.tests)
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]


def test_a_suite_known_only_by_its_file_names_is_reached_by_the_climb(graph, tmp_path):
    """No coverage and no marks for the e2e suite: a change to its data still finds its specs by name."""
    root, repo = _repo(tmp_path)
    (root / "e2e" / "assets").mkdir(parents=True)
    (root / "e2e" / "fresh.spec.ts").write_text("test('x', () => {});\n")
    repo.git.add(A=True)
    repo.index.commit("e2e", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    sel = test_impact.select_tests(graph, {"e2e/assets/data.json": [(1, 1)]})
    assert sel.run_all == [] and any(t.startswith("e2e/fresh.spec.ts") for t in sel.tests)


def test_a_helper_inside_a_changed_spec_runs_only_that_spec(graph, tmp_path):
    """The test runner's own process is unmeasured (Playwright), so a spec's helper function is
    code no coverage saw; the spec changed, so its tests run -- no wider climb."""
    root, repo = _repo(tmp_path)
    (root / "e2e").mkdir()
    (root / "e2e" / "a.spec.ts").write_text("function setup() {\n  return 1;\n}\ntest('a', () => setup());\n")
    (root / "e2e" / "b.spec.ts").write_text("test('b', () => {});\n")
    repo.git.add(A=True)
    repo.index.commit("e2e", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    for line in (2, 4):  # in the helper, and in a test's callback (module-level to the graph)
        sel = test_impact.select_tests(graph, {"e2e/a.spec.ts": [(line, line)]}, source_root=str(root))
        assert sel.run_all == [] and not any(t.startswith("e2e/b.spec.ts") for t in sel.tests), line
        assert any(t.startswith("e2e/a.spec.ts") for t in sel.tests), line


def test_a_deleted_importer_does_not_stand_in_for_the_folder_fallback(graph, tmp_path):
    """An unmeasured helper's only importing spec is deleted in the same change (the graph still has
    it): the selection falls back to the live tests, rather than to the deleted spec and then nothing."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "sub").mkdir()
    (root / "pkg" / "tests" / "sub" / "helper.ts").write_text("export function h() {\n  return 1;\n}\n")
    (root / "pkg" / "tests" / "sub" / "only.test.ts").write_text(
        "import { h } from './helper';\ntest('only', () => h());\n")
    repo.git.add(A=True)
    repo.index.commit("sub", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)

    def head(path):  # the change's new side: the spec is gone
        f = root / path
        return None if path.endswith("only.test.ts") or not f.is_file() else f.read_text()
    sel = test_impact.select_tests(graph, {"pkg/tests/sub/helper.ts": [(2, 2)],
                                           "pkg/tests/sub/only.test.ts": [(1, 2)]}, source_root=head)
    assert not any(t.startswith("pkg/tests/sub/only.test.ts") for t in sel.tests)
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]


def test_a_deleted_caller_does_not_stand_in_for_the_fallback(graph, tmp_path):
    """An unmeasured helper's only CALLS caller is a test this change deletes: the walk finds no
    test that will run, so the folder fallback selects the live tests instead of nothing."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "sub").mkdir()
    (root / "pkg" / "tests" / "sub" / "__init__.py").write_text("")
    (root / "pkg" / "tests" / "sub" / "helper.py").write_text("def h():\n    return 1\n")
    (root / "pkg" / "tests" / "sub" / "test_only.py").write_text(
        "from pkg.tests.sub.helper import h\n\n\ndef test_only():\n    h()\n")
    repo.git.add(A=True)
    repo.index.commit("sub", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    # it ran (a marked test) but no coverage run measured the helper
    test_impact.ingest_coverage(graph, {**COVERAGE, "pkg/tests/sub/test_only.py::test_only": {"pkg/lib.py": {2}}})
    listed = ["pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter",
              "pkg/tests/sub/test_only.py::test_only"]  # the list still names it (stale)

    def head(path):  # the change's new side: the test file is gone
        f = root / path
        return None if path.endswith("test_only.py") or not f.is_file() else f.read_text()
    sel = test_impact.select_tests(graph, {"pkg/tests/sub/helper.py": [(2, 2)],
                                           "pkg/tests/sub/test_only.py": [(1, 5)]},
                                   source_root=head, test_list=listed)
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]
    assert sel.run_all == [] and len(sel.uncovered) == 1  # nearby tests run; none known to reach h


def test_a_package_runner_config_with_importers_still_reaches_its_folder(graph, tmp_path):
    """A runner's config (jest.config.ts) is loaded for every test of its package: a spec importing
    it doesn't bound its reach, so the folder's tests run too."""
    root, repo = _ts_repo(tmp_path)
    (root / "src" / "jest.config.ts").write_text("export default { testTimeout: 5000 };\n")
    (root / "src" / "cfg.test.ts").write_text(
        "import cfg from './jest.config';\n\nit('reads', () => {\n  expect(cfg).toBeTruthy();\n});\n")
    repo.git.add(A=True)
    repo.index.commit("cfg", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, TS_COVERAGE, source_root=str(root))
    sel = test_impact.select_tests(graph, {"src/jest.config.ts": [(1, 1)]}, source_root=str(root))
    assert "src/cfg.test.ts" in sel.tests and len(sel.tests) > 1, sel.tests


def test_a_runner_config_that_defines_a_function_still_reaches_its_folder(graph, tmp_path):
    """The same config with a helper in it, which one test's coverage saw run: the change still
    reaches every test of its folder, not just that one."""
    root, repo = _ts_repo(tmp_path)
    (root / "src" / "jest.config.ts").write_text(
        "function timeout() {\n  return 5000;\n}\nexport default { testTimeout: timeout() };\n")
    repo.git.add(A=True)
    repo.index.commit("cfg", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    cov = {**TS_COVERAGE, "src/other.test.ts": {**TS_COVERAGE["src/other.test.ts"], "src/jest.config.ts": {1, 2}}}
    test_impact.ingest_coverage(graph, cov, source_root=str(root))
    sel = test_impact.select_tests(graph, {"src/jest.config.ts": [(2, 2)]}, source_root=str(root))
    assert {"src/math.test.ts", "src/other.test.ts", "src/table.test.ts"} <= set(sel.tests), sel.tests


def test_a_submodule_path_quoted_in_gitmodules_is_still_a_submodule(tmp_path):
    """git-config syntax lets .gitmodules quote a path (one with a space, say): its change is
    still a dependency change, which runs every test."""
    (tmp_path / ".gitmodules").write_text(
        '[submodule "a b"]\n\tpath = "deps/a b"\n\turl = ../ab\n'
        '[submodule "plain"]\n\tpath = deps/plain ; a comment\n\turl = ../p\n')
    assert test_impact._is_submodule(str(tmp_path), "deps/a b")
    assert test_impact._is_submodule(str(tmp_path), "deps/plain")
    assert not test_impact._is_submodule(str(tmp_path), "deps/other")
    assert test_impact._config_value('"deps/a "  ; c') == "deps/a "  # quoted edge space is kept
    assert test_impact._config_value('  deps/x  ') == "deps/x"


def test_gitmodules_paths_in_any_case_and_continued_are_submodules(tmp_path):
    """git-config keys are case-insensitive and a value may continue after a backslash; a comment
    line ending in a backslash doesn't continue, and an escaped backslash ends nothing."""
    (tmp_path / ".gitmodules").write_text(
        '[submodule "a"]\n\tPATH = deps/a\n'
        '[submodule "b"]\n\tpath = deps/\\\nb\n'
        '[submodule "c"]\n\t# a note \\\n\tpath = deps/c\n'
        '[submodule "d"]\r\n\tpath = deps/d\\\\\r\n\turl = ../d\r\n')
    assert test_impact._is_submodule(str(tmp_path), "deps/a")
    assert test_impact._is_submodule(str(tmp_path), "deps/b")
    assert test_impact._is_submodule(str(tmp_path), "deps/c")
    assert test_impact._is_submodule(str(tmp_path), "deps/d\\")
    assert not test_impact._is_submodule(str(tmp_path), "deps/other")
    # a comment holds the backslash (no continuation); lines split at newlines only
    (tmp_path / ".gitmodules").write_text(
        '[submodule "e"]\n\turl = ../e # note \\\n\tpath = deps/e\n'
        '[submodule "f"]\n\tpath = "deps/f\u2028g"\n', encoding="utf-8")
    assert test_impact._is_submodule(str(tmp_path), "deps/e")
    assert test_impact._is_submodule(str(tmp_path), "deps/f\u2028g")


def test_a_deleted_fixture_under_tests_still_selects_its_folder(graph, tmp_path):
    """A data file under tests/ is no test file: deleting it runs the tests of its folder, as a
    change to it does, rather than counting as a deleted test that leaves nothing to run."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "data").mkdir()
    (root / "pkg" / "tests" / "data" / "graph.csv").write_text("a,b\n")
    repo.git.add(A=True)
    repo.index.commit("data", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)

    def head(path):  # the change's new side: the fixture is gone
        f = root / path
        return None if path.endswith("graph.csv") or not f.is_file() else f.read_text()
    sel = test_impact.select_tests(graph, {"pkg/tests/data/graph.csv": [(1, 1)]}, source_root=head)
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]


def test_a_deleted_test_module_the_resync_took_runs_nothing_for_it(graph, tmp_path):
    """The pytest analogue of a deleted declared test file: the resync took the module's nodes and
    marked its tests lost. Its path is no test by name once its code is gone from the graph, but
    the mark says it was one: nothing runs for it -- not its folder's other tests."""
    root, repo = _repo(tmp_path)
    other = root / "pkg" / "tests" / "test_other.py"
    other.write_text("from pkg.lib import area\n\n\ndef test_other():\n    assert area(1, 1) == 2\n\n\n"
                     "def test_unmeasured():\n    assert True\n")
    _commit(repo, "another test module")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {**COVERAGE, "pkg/tests/test_other.py::test_other": {"pkg/lib.py": {2}}})
    other.unlink()
    _commit(repo, "delete it")
    _ingest(graph, root)

    def head(path):  # the change's new side: the module is gone
        f = root / path
        return f.read_text() if f.is_file() else None
    sel = test_impact.select_tests(graph, {"pkg/tests/test_other.py": [(1, 9)]}, source_root=head)
    assert sel.tests == {} and sel.run_all == []
    assert list(sel.removed_tests) == ["pkg/tests/test_other.py::test_other"]
    # the mark names only the test coverage saw; a stale list names the other too: neither runs
    stale = [*COVERAGE, "pkg/tests/test_other.py::test_other", "pkg/tests/test_other.py::test_unmeasured"]
    sel = test_impact.select_tests(graph, {"pkg/tests/test_other.py": [(1, 9)]}, source_root=head, test_list=stale)
    assert sel.tests == {} and sel.run_all == []


def test_a_deleted_test_named_fixture_with_no_code_still_selects_its_folder(graph, tmp_path):
    """`test_input.py` holding only data (no function) is named like a test but isn't one: deleting
    it runs its folder's tests."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "data").mkdir()
    (root / "pkg" / "tests" / "data" / "test_input.py").write_text("ROWS = [1, 2]\n")
    repo.git.add(A=True)
    repo.index.commit("data", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)

    def head(path):
        f = root / path
        return None if path.endswith("test_input.py") or not f.is_file() else f.read_text()
    sel = test_impact.select_tests(graph, {"pkg/tests/data/test_input.py": [(1, 1)]}, source_root=head)
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]


def test_a_runners_always_tests_join_every_selection(graph, tmp_path):
    """A fuzzer's coverage differs run to run, so one recording can't bound what it reaches: the
    runner's `always` patterns add it to every selection (but never turn one into a full run)."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(15, 15)]})
    assert list(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter"]
    test_impact.add_always(graph, sel, ["pkg/tests/test_lib.py::test_a*"])
    assert sel.tests["pkg/tests/test_lib.py::test_area"] == ["always runs (pkg/tests/test_lib.py::test_a*)"]
    by_file = test_impact.add_always(graph, test_impact.Selection(), ["pkg/tests/test_lib.py"])
    assert sorted(by_file.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]
    listed_only = test_impact.add_always(graph, test_impact.Selection(), ["tests/unit/fuzz*"],
                                         test_list=["tests/unit/fuzzer.tcl", "tests/unit/other.tcl"])
    assert list(listed_only.tests) == ["tests/unit/fuzzer.tcl"]
    # with the runner's list, only listed ids; a test the change deletes never comes back
    listed = test_impact.add_always(graph, test_impact.Selection(), ["pkg/tests/test_lib.py"],
                                    test_list=["pkg/tests/test_lib.py::test_area"])
    assert list(listed.tests) == ["pkg/tests/test_lib.py::test_area"]
    # an exact rule matches the runner's parametrized ids too
    params = test_impact.add_always(graph, test_impact.Selection(), ["t.py::test_random"],
                                    test_list=["t.py::test_random[seed1]", "t.py::test_random[seed2]", "t.py::test_x"])
    assert sorted(params.tests) == ["t.py::test_random[seed1]", "t.py::test_random[seed2]"]
    deleted = test_impact.Selection(removed_tests={"pkg/tests/test_lib.py": []})
    assert test_impact.add_always(graph, deleted, ["pkg/tests/*"]).tests == {}


def test_a_folders_build_file_also_runs_the_tests_of_its_code_elsewhere(graph, tmp_path):
    """`pkg/Makefile` builds pkg's code: besides the tests under pkg/, every test that runs that code
    is selected, wherever it lives -- Valkey's src/Makefile with C++ unit tests in src/unit and the
    Tcl suite, which runs the server, in tests/."""
    root, repo = _repo(tmp_path)
    (root / "e2e").mkdir()
    (root / "e2e" / "test_top.py").write_text("from pkg.lib import area\n\n\ndef test_top():\n    area(1, 2)\n")
    (root / "pkg" / "Makefile").write_text("all:\n\ttrue\n")
    repo.git.add(A=True)
    repo.index.commit("e2e", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {**COVERAGE, "e2e/test_top.py::test_top": {"pkg/lib.py": {6}}})
    sel = test_impact.select_tests(graph, {"pkg/Makefile": [(1, 2)]}, source_root=str(root))
    assert "e2e/test_top.py::test_top" in sel.tests and "pkg/tests/test_lib.py::test_area" in sel.tests, sel.tests
    assert sel.run_all == []


def test_a_folders_build_file_runs_everything_when_its_code_runs_once_per_process(graph, tmp_path):
    """Code under the folder that runs once per process (at import, shared setup) is credited to the
    first test only: a build file there runs every test."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "Makefile").write_text("all:\n\ttrue\n")
    repo.git.add(A=True)
    repo.index.commit("mk", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    graph.query("MATCH (n {name: 'area'}) SET n._order_dependent = true, n._import_time = true")
    sel = test_impact.select_tests(graph, {"pkg/Makefile": [(1, 2)]}, source_root=str(root))
    assert sel.run_all == ["pkg/Makefile (its code runs once per process)"], (sel.run_all, sel.tests)


AREA, PERIM = "pkg/tests/test_lib.py::test_area", "pkg/tests/test_lib.py::TestShapes::test_perimeter"


def _secs(graph):
    return {name: test_impact.test_seconds(ids, secs) or None for name, ids, secs in graph.query(
        "MATCH (t) WHERE t.is_test = true RETURN t.name, t.test_ids, t.test_secs").result_set}


def test_test_times_are_kept_by_id_and_survive_reruns_and_resyncs(graph, tmp_path):
    root, repo = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)  # no times measured: none stored
    assert _secs(graph) == {"test_area": None, "test_perimeter": None}
    assert graph.query("MATCH (t) WHERE t.test_secs IS NOT NULL RETURN count(t)").result_set == [[0]]
    test_impact.ingest_coverage(graph, COVERAGE, durations={AREA: 1.5})
    assert _secs(graph) == {"test_area": {AREA: 1.5}, "test_perimeter": None}
    # re-recorded without a time, or failed: the last measured time stays
    test_impact.ingest_coverage(graph, {AREA: COVERAGE[AREA]})
    test_impact.ingest_coverage(graph, {AREA: COVERAGE[AREA]}, failed=[AREA], durations={AREA: 0.01})
    assert _secs(graph)["test_area"] == {AREA: 1.5}
    test_impact.ingest_coverage(graph, COVERAGE, durations={AREA: 2.0, PERIM: 3.0})
    assert _secs(graph) == {"test_area": {AREA: 2.0}, "test_perimeter": {PERIM: 3.0}}
    # the runner's list marks the tests again: each id keeps its time
    test_impact.mark_tests(graph, [AREA, PERIM], str(root))
    assert _secs(graph) == {"test_area": {AREA: 2.0}, "test_perimeter": {PERIM: 3.0}}
    # a resync that rebuilds the test file
    (root / "pkg" / "tests" / "test_lib.py").write_text("import os\n" + TESTS)
    repo.git.add(A=True)
    repo.index.commit("edit", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    assert _secs(graph) == {"test_area": {AREA: 2.0}, "test_perimeter": {PERIM: 3.0}}


def test_a_time_stays_with_the_id_it_measured_whatever_rewrites_the_ids(graph, tmp_path):
    """Another writer of `test_ids` (an older Auryn, a re-mark) may reorder or replace them without
    knowing `test_secs`: no id then reads another id's time."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {AREA: COVERAGE[AREA]}, durations={AREA: 2.0})
    graph.query("MATCH (t {name: 'test_area'}) SET t.test_ids = ['other::id', $a]", {"a": AREA})
    assert _secs(graph)["test_area"] == {AREA: 2.0}
    graph.query("MATCH (t {name: 'test_area'}) SET t.test_ids = ['other::id']")
    assert _secs(graph)["test_area"] is None
    # a list of bare numbers (beside the ids, by position) names no id: not read
    assert test_impact.test_seconds(["a", "b"], [1.0, 2.0]) == {}


def test_a_parameterized_tests_time_is_its_whole_familys(graph, tmp_path):
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    cov = {AREA + "[1]": COVERAGE[AREA], AREA + "[2]": COVERAGE[AREA]}
    test_impact.ingest_coverage(graph, cov, durations={AREA: 1.5})  # the collector's sum of both cases
    assert _secs(graph)["test_area"] == {AREA: 1.5}
    # one case re-recorded: the collector has no time for the family, the last one stays
    test_impact.ingest_coverage(graph, {AREA + "[1]": COVERAGE[AREA]}, durations={})
    assert _secs(graph)["test_area"] == {AREA: 1.5}


def test_a_selections_time_counts_the_timed_tests_only():
    from auryn.cli import _selection_time

    def rows(*pairs):
        return [([rid], [f"{secs} {rid}"] if secs is not None else None) for rid, secs in pairs]

    known = rows((AREA, 2.0), (PERIM, 3.0), ("t::untimed", None))
    sel = test_impact.Selection(tests={AREA: ["why"], "t::untimed": ["why"]})
    assert _selection_time(known, sel) == {"timed_tests": 2, "all_s": 5.0, "selected_timed": 1, "selected_s": 2.0}
    sel.run_all = ["setup.cfg"]
    assert _selection_time(known, sel)["selected_s"] == 5.0
    assert _selection_time(rows(("t::untimed", None)), sel) is None
    # one case of a parameterized test selected: its family's time is neither saved nor spent
    sel = test_impact.Selection(tests={PERIM + "[1]": ["always"]})
    assert _selection_time(known, sel) == {"timed_tests": 1, "all_s": 2.0, "selected_timed": 0, "selected_s": 0}
    # the runner's own list: a timed test it no longer lists (removed) is no time saved
    sel = test_impact.Selection(tests={AREA: ["why"]})
    assert _selection_time(known, sel, listed=[AREA, "t::untimed"]) == \
        {"timed_tests": 1, "all_s": 2.0, "selected_timed": 1, "selected_s": 2.0}
    # every case the runner lists selected, by case: the whole family's time is spent
    sel = test_impact.Selection(tests={PERIM + "[1]": ["always"], PERIM + "[2]": ["always"]})
    listed = [AREA, PERIM + "[1]", PERIM + "[2]"]
    assert _selection_time(known, sel, listed=listed) == \
        {"timed_tests": 2, "all_s": 5.0, "selected_timed": 1, "selected_s": 3.0}


def test_a_selections_durations_name_each_test_it_runs_with_its_time():
    """What a CI job splits a run by: each selected test's time, a parameter case by its test's."""
    from auryn.cli import _selection_durations

    def rows(*pairs):
        return [([rid], [f"{secs} {rid}"] if secs is not None else None) for rid, secs in pairs]

    known = rows((AREA, 2.0), (PERIM, 3.0), ("t::untimed", None))
    sel = test_impact.Selection(tests={AREA: ["why"], "t::untimed": ["why"]})
    assert _selection_durations(known, sel) == {AREA: 2.0}  # untimed: absent, never 0
    sel = test_impact.Selection(tests={PERIM + "[1]": ["always"]})  # one case: its test's whole time
    assert _selection_durations(known, sel) == {PERIM: 3.0}
    sel = test_impact.Selection(tests={}, run_all=["setup.cfg"])  # a full run: every timed test
    assert _selection_durations(known, sel) == {AREA: 2.0, PERIM: 3.0}
    assert _selection_durations(known, sel, listed=[AREA]) == {AREA: 2.0}  # only what the runner lists
    assert _selection_durations(known, test_impact.Selection(tests={})) == {}


def test_a_python_file_selected_as_a_whole_gets_its_tests_summed_time():
    """A Python test file selected by its path (its tests' ids unclear) runs all its tests: its
    duration is theirs, summed under the file -- what a CI job splitting by time needs -- and a
    test of it also selected by id is not counted twice."""
    from auryn.cli import _selection_durations

    known = [([AREA], [f"2.0 {AREA}"]), ([PERIM], [f"3.0 {PERIM}"]), (["other.py::t"], ["1.0 other.py::t"])]
    path = AREA.split("::", 1)[0]
    sel = test_impact.Selection(tests={path: ["new test"], AREA: ["covers area"], "other.py::t": ["why"]})
    assert _selection_durations(known, sel) == {path: 5.0, "other.py::t": 1.0}
    from auryn.cli import _selection_time  # and the time it takes: all of the file's
    assert _selection_time(known, sel)["selected_s"] == 6.0
    # a runner whose test is the file itself (a command runner's script): its own time, as recorded
    script = [(["tests/test_script.py"], ["5.0 tests/test_script.py"])]
    sel = test_impact.Selection(tests={"tests/test_script.py": ["changed test file"]})
    assert _selection_durations(script, sel) == {"tests/test_script.py": 5.0}
    assert _selection_time(script, sel)["selected_s"] == 5.0


def test_the_runners_list_takes_a_python_file_selected_as_a_whole_as_its_listed_tests():
    """A Python file selected by its path is not an id the runner's list has: it stands for the
    file's listed tests, not dropped as unlisted (it would run nothing). A file the list has no
    test in is still dropped."""
    class Resolver:
        modules = {}

        def resolve(self, rid):
            return "node:" + rid

    spans = {"a/test_x.py": [test_impact.Span("node:a/test_x.py::test_one", "test_one", "a/test_x.py", 1, 2, None, None)]}
    listed = test_impact.TestList(["a/test_x.py::test_one", "a/test_x.py::test_two[1]"], Resolver(), spans)
    listed.suffixes.add(".py")
    sel = test_impact.Selection(tests={"a/test_x.py": ["new test"], "a/test_gone.py": ["new test"]})
    sel = test_impact._drop_unlisted(sel, listed)
    assert sorted(sel.tests) == ["a/test_x.py::test_one", "a/test_x.py::test_two"]
    assert sel.tests["a/test_x.py::test_one"] == ["new test"] and sel.not_listed == ["a/test_gone.py"]


def test_an_unmeasured_type_only_module_at_the_top_runs_everything(graph, tmp_path):
    """A module of types (no function) that no coverage run measured and nothing imports: its
    folder's tests run -- and at the top of the repository, where the folder is everything, all."""
    root, repo = _repo(tmp_path)
    (root / "kinds.py").write_text("class Kind:\n    A = 1\n")
    (root / "pkg" / "kinds.py").write_text("class Kind:\n    A = 1\n")
    repo.git.add(A=True)
    repo.index.commit("kinds", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    top = test_impact.select_tests(graph, {"kinds.py": [(2, 2)]}, source_root=str(root))
    assert top.run_all == ["kinds.py"], (top.run_all, top.tests)
    inner = test_impact.select_tests(graph, {"pkg/kinds.py": [(2, 2)]}, source_root=str(root))
    assert inner.run_all == [] and sorted(inner.tests) == [
        "pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]


_CYTHON = """\
cimport numpy as cnp
import numpy as np
DOC = \"\"\"
# data, not a comment
\"\"\"
FDOC = f\"\"\"{DOC}
# formatted data
\"\"\"

cnp.import_array()
cdef int N = 5

if N > 3:
    LIMIT = 2

cdef extern from "math.h":
    double fabs(double x)

cdef enum:
    CHECK_FREQ = 10

ctypedef double DTYPE_t
cdef double SCRATCH
cpdef double scale(double x, double f=2.0):
    return x * f

cdef inline double clip(
    double x,  # x = the value, unbounded
) noexcept nogil:
    if x > 0:
        return x
    return 0.0


cdef class Solver:
    cdef double tol
    SCALE = 2

    def run(self, double x):
        with nogil:
            x = clip(x)
        return x * (
            self.tol
        )


def enet(double x):
    \"\"\"A docstring
    spread over lines.\"\"\"
    return x + 1
"""


def test_cython_function_bodies_are_told_from_code_run_at_import():
    """From the block structure (indentation, brackets, strings over lines): a function's body, and
    C-only declarations (a `cdef` function's header, C enums, extern blocks, `ctypedef`, a C
    variable without a value), change only what the compiled code does when called; a `def` or
    `cpdef` header (its defaults), a class body, a block at the top (`if`), a value assigned at the
    top, run at import."""
    lines = _CYTHON.split("\n")
    narrowable = {lines[n - 1].strip() for n in test_impact._function_lines(_CYTHON)}
    assert {"if x > 0:", "return x", "return 0.0", "with nogil:", "x = clip(x)", "return x * (", "self.tol",
            ")", "return x + 1", "spread over lines.\"\"\"", "return x * f",
            'cdef extern from "math.h":', "double fabs(double x)", "cdef enum:", "CHECK_FREQ = 10",
            "ctypedef double DTYPE_t", "cdef double SCRATCH", "cdef inline double clip(", "double x,  # x = the value, unbounded",
            ") noexcept nogil:", "cdef double tol"} <= narrowable
    for at_import in ("cnp.import_array()", "cdef int N = 5", "LIMIT = 2", "SCALE = 2", "cdef class Solver:",
                      "def run(self, double x):", "def enet(double x):", "cpdef double scale(double x, double f=2.0):"):
        assert at_import not in narrowable, at_import
    assert test_impact._function_lines("def f(:\n  x = '\n") is None  # unreadable: nothing is narrowable


@pytest.mark.parametrize(("source", "changed", "reached"), [
    # a function the module's import calls, directly or through another: its body runs at import
    ("def helper():\n    return 1\n\n\ndef initialize():\n    return helper()\n\n\nSTATE = initialize()\n", 2, True),
    ("def helper():\n    return 1\n\n\ndef initialize():\n    return helper()\n\n\nSTATE = 1\n", 2, False),
    ("def f():\n    return 1\n\n\nFUNCS = [f]\n", 2, True),                     # handed on at import
    ("def f(x=None):\n    return 1\n\n\ndef g(y=f()):\n    return y\n", 2, True),  # a default calls it
    ("cdef enum:\n    FREQ = 10\n\nN = FREQ * 2\n", 2, True),                       # a C constant used at import
    ("cdef enum:\n    FREQ = 10\n\n\ndef f():\n    return FREQ\n", 2, False),       # used only when called
    # C code in an extern block: what it declares (`fetch`) counts, not every word in it (`x`)
    ('cdef extern from *:\n    """\n    #define FETCH(x) x\n    """\n    void fetch "FETCH"(const void* x) nogil\n\n\n'
     "def f(x):\n    return x\n", 3, False),
    ('cdef extern from *:\n    """\n    #define FETCH(x) x\n    """\n    void fetch "FETCH"(const void* x) nogil\n\n\n'
     "fetch(NULL)\n", 3, True),
    # an extern block's own keywords aren't names it declares (`from` is in the import too)
    ('from libc.math import sqrt\n\ncdef extern from "lib.h":\n    int count\n', 4, False),
])
def test_a_cython_change_the_import_reaches_runs_at_import(source, changed, reached):
    assert test_impact._changes_reached_at_import(source, {changed}) is reached


def _cython_project(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    for root in (old, new):
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "_fast.pyx").write_text(_CYTHON)
        (root / "pkg" / "solver.py").write_text(
            "from pkg._fast import enet\n\n\ndef solve(x):\n    return enet(x)\n\n\ndef scale(x):\n    return 2 * x\n")
        (root / "pkg" / "other.py").write_text("def other(x):\n    return x\n")
    return old, new


def _change(root, old, new):
    p = root / "pkg" / "_fast.pyx"
    p.write_text(p.read_text().replace(old, new))


@pytest.mark.parametrize(("old", "new", "narrowed"), [
    ("    return x + 1\n", "    return x + 2\n", True),                 # inside a function
    ("            self.tol\n", "            self.tol * 2\n", True),     # a method, mid-expression
    ("    return x + 1\n", "    x += 1\n    return x\n", True),        # lines added in a body
    ("cdef int N = 5\n", "cdef int N = 6\n", False),                    # run at import
    ("    LIMIT = 2\n", "    LIMIT = 3\n", False),                      # indented, still at import
    ("    SCALE = 2\n", "    SCALE = 3\n", False),                      # a class body
    ("def enet(double x):", "def enet(double x, double y=0):", False),  # a header: defaults run at import
    ("    CHECK_FREQ = 10\n", "    CHECK_FREQ = 20\n", True),            # a C enum's value: compiled in
    (") noexcept nogil:", ") except -1 nogil:", True),                  # a cdef function's header
    ("cnp.import_array()\n", "", False),                                # removed at import: the old side's
    ("# data, not a comment", "# other data", False),                  # a string's line, not a comment
    ("# formatted data", "# other formatted data", False),            # an f-string's line, at import
    ("    return x + 1\n", "    return x + 1\n# a note\n", None),       # nothing that runs changed
])
def test_a_cython_change_is_narrowed_only_inside_function_bodies(tmp_path, old, new, narrowed):
    old_root, new_root = _cython_project(tmp_path)
    _change(new_root, old, new)
    olds, news = test_impact._changed_lines((old_root / "pkg/_fast.pyx").read_text(),
                                            (new_root / "pkg/_fast.pyx").read_text())
    if narrowed is None:
        assert not (olds or news)
        return
    inside = (olds <= test_impact._function_lines((old_root / "pkg/_fast.pyx").read_text())
              and news <= test_impact._function_lines((new_root / "pkg/_fast.pyx").read_text()))
    assert inside is narrowed


def test_a_cython_change_selects_as_if_the_python_code_running_it_changed(graph, tmp_path):
    """Coverage can't see into a compiled module; the graph knows who runs it. A change inside a
    `.pyx` function selects as if the Python code calling or importing it had changed -- not the
    folder's or every test. Anything that may run at import, another Cython source naming it, or a
    side whose files can't be listed: the rules for a file nothing covers, as before."""
    root, repo = _repo(tmp_path)
    old_root = tmp_path / "old"
    (root / "pkg" / "_fast.pyx").write_text(_CYTHON)
    (root / "pkg" / "solver.py").write_text(
        "from pkg._fast import enet\n\n\ndef solve(x):\n    return enet(x)\n\n\ndef twice(x):\n    return 2 * x\n")
    (root / "pkg" / "other.py").write_text("def other(x):\n    return x\n")
    (root / "pkg" / "tests" / "test_solver.py").write_text(
        "from pkg.solver import solve, twice\nfrom pkg.other import other\n\n\n"
        "def test_solve():\n    assert solve(1) == 2\n\n\ndef test_twice():\n    assert twice(1) == 2\n\n\n"
        "def test_other():\n    assert other(1) == 1\n")
    repo.git.add(A=True)
    repo.index.commit("cython", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    cov = dict(COVERAGE)
    cov["pkg/tests/test_solver.py::test_solve"] = {"pkg/solver.py": {5}, "pkg/tests/test_solver.py": {6}}
    cov["pkg/tests/test_solver.py::test_twice"] = {"pkg/solver.py": {9}, "pkg/tests/test_solver.py": {10}}
    cov["pkg/tests/test_solver.py::test_other"] = {"pkg/other.py": {2}, "pkg/tests/test_solver.py": {14}}
    test_impact.ingest_coverage(graph, cov, everywhere={}, complete=True)
    import shutil
    shutil.copytree(root, old_root, ignore=shutil.ignore_patterns(".git"))
    _change(root, "    return x + 1\n", "    return x + 2\n")
    line = _CYTHON.split("\n").index("    return x + 1") + 1
    run = lambda src=str(root): test_impact.select_tests(graph, {"pkg/_fast.pyx": [(line, line)]},  # noqa: E731
                                                         source_root=src, old_root=str(old_root))
    users = ["pkg/tests/test_solver.py::test_solve", "pkg/tests/test_solver.py::test_twice"]

    def narrowed(sel) -> bool:
        """Selected through the code running it; not by the rules for a file nothing covers (whose
        reasons name the .pyx). Either way, every user's tests."""
        assert set(users) <= set(sel.tests) or sel.run_all, sel
        return not sel.run_all and not any("_fast.pyx" in r for rs in sel.tests.values() for r in rs)
    sel = run()
    assert narrowed(sel) and sorted(sel.tests) == users
    # a Python file with the word in a comment only: not a user
    (root / "pkg" / "other.py").write_text("# faster than _fast\ndef other(x):\n    return x\n")
    assert narrowed(run()) and sorted(run().tests) == users
    (root / "pkg" / "other.py").write_text("def other(x):\n    return x\n")
    # the CLI's reader of a commit lists its files; one that can't: not narrowed
    reader = lambda p: test_impact._read(str(root), p)  # noqa: E731
    assert not narrowed(run(reader))
    reader.files = lambda: test_impact._source_files(str(root))
    assert narrowed(run(reader))

    def broken():
        raise OSError("git ls-tree failed")

    reader.files = broken  # a listing that fails: not narrowed, no error
    assert not narrowed(run(reader))
    # a function the module's own import calls: not narrowed
    for side in (root, old_root):
        f = side / "pkg" / "_fast.pyx"
        f.write_text(f.read_text() + "\nSTATE = enet(0)\n")
    assert not narrowed(run())
    for side in (root, old_root):
        f = side / "pkg" / "_fast.pyx"
        f.write_text(f.read_text().replace("\nSTATE = enet(0)\n", ""))
    assert narrowed(run())
    # a change run at import: not narrowed
    _change(root, "cdef int N = 5\n", "cdef int N = 6\n")
    n = _CYTHON.split("\n").index("cdef int N = 5") + 1
    assert not narrowed(test_impact.select_tests(graph, {"pkg/_fast.pyx": [(n, n)]}, source_root=str(root),
                                                 old_root=str(old_root)))
    _change(root, "cdef int N = 6\n", "cdef int N = 5\n")
    assert narrowed(run())
    # a Python file importing it another way (`from pkg import _fast`, `getattr`): its functions too
    (root / "pkg" / "other.py").write_text("from pkg import _fast\n\n\ndef other(x):\n    return getattr(_fast, 'enet')(x)\n")
    _ingest(graph, root)
    cov["pkg/tests/test_solver.py::test_other"] = {"pkg/other.py": {5}, "pkg/tests/test_solver.py": {14}}
    test_impact.ingest_coverage(graph, cov, everywhere={}, complete=True)
    sel = run()
    assert narrowed(sel) and sorted(sel.tests) == sorted([*users, "pkg/tests/test_solver.py::test_other"])
    # ... used at import (a default), or re-exported by a package: not narrowed
    plain = {"pkg/other.py": "def other(x):\n    return x\n", "pkg/__init__.py": "", "pkg/consumer.py": None}
    for f, text in (("pkg/other.py", "from pkg import _fast\n\n\ndef other(x, f=_fast.enet):\n    return f(x)\n"),
                    ("pkg/other.py", "from pkg import _fast\n\n\ndef other(x) -> _fast.enet(1):\n    return x\n"),
                    ("pkg/other.py", "from pkg._fast import *\n\n\ndef other(x):\n    return x\n"),
                    ("pkg/other.py", "import importlib\n\n\ndef other(x):\n    return importlib.import_module('pkg._fast')\n"),
                    ("pkg/__init__.py", "from pkg._fast import enet\n"),
                    ("pkg/__init__.py", "from . import _fast as extension\n"),
                    ("pkg/consumer.py", "from pkg.solver import enet\n"),  # solver's import, re-exported
                    ("pkg/consumer.py", "from pkg.solver import *\n")):    # ... through a wildcard
        (root / f).write_text(text)
        assert not narrowed(run()), text
        if plain[f] is None:
            (root / f).unlink()
        else:
            (root / f).write_text(plain[f])
    assert narrowed(run())
    # the module itself bound under another name: followed too
    (root / "pkg" / "other.py").write_text("from pkg import _fast as backend\n\n\ndef other(x):\n    return x\n")
    assert narrowed(run())
    (root / "pkg" / "consumer.py").write_text("from pkg.other import backend\n")
    assert not narrowed(run())
    (root / "pkg" / "consumer.py").unlink()
    (root / "pkg" / "other.py").write_text(plain["pkg/other.py"])
    # a test file naming it at import (`parametrize`) hands it to its own tests: still narrowed;
    # one running it at import makes a value other test files may import: not narrowed
    test_file = root / "pkg" / "tests" / "test_solver.py"
    kept = test_file.read_text()
    test_file.write_text(kept + "\n\nfrom pkg._fast import enet\nLIMIT = enet(1)\n")
    assert not narrowed(run())
    test_file.write_text(kept + "\n\nfrom pkg import _fast\nLIMIT = getattr(_fast, 'enet')(1)\n")
    assert not narrowed(run())
    test_file.write_text(kept + "\n\nfrom pkg._fast import enet\nFUNCS = [enet]\n")
    assert narrowed(run())
    more = root / "pkg" / "tests" / "test_more.py"  # ... unless another module imports from that test file
    more.write_text("from pkg.tests.test_solver import FUNCS\n")
    assert not narrowed(run())
    more.unlink()
    # another Cython source naming it in a comment or a string: still narrowed
    (root / "pkg" / "_other.pyx").write_text("# unlike _fast, this one\ncdef str NOTE = 'see _fast'\n")
    assert narrowed(run())
    # naming it in code (a cimport) or including its file: not narrowed
    (root / "pkg" / "_other.pyx").write_text("# see _fast.pyx\n")  # its file name in a comment
    assert narrowed(run())
    for text in ("from pkg._fast cimport clip\n", "from pkg cimport _fast\n", 'include "_fast.pyx"\n',
                 'include \\\n    "_fast.pyx"\n'):
        (root / "pkg" / "_other.pyx").write_text(text)
        assert not narrowed(run()), text




@pytest.mark.parametrize("calls", ["@pytest.mark.parametrize('x', [_case()])\ndef test_new(x):\n    assert area(x)\n",
                                   "def test_new():\n    assert area(_case())\n"])
def test_a_new_test_modules_helpers_need_only_its_own_tests(graph, tmp_path, calls):
    """A new test module's helper, run at import (a parametrize argument) or by its tests: no
    recorded test reaches it, but its own new tests run it -- not every test of its folder, nor
    (that folder's code running once per process) the whole suite. Whichever comes first."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / "pkg" / "tests" / "test_new.py").write_text(
        "import pytest\nfrom pkg.lib import area\n\n\ndef _case():\n    return 2\n\n\n" + calls)
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/tests/test_new.py": [(1, 12)]}, str(root), old_root=str(tmp_path / "old"))
    assert (sorted(sel.tests), sel.run_all, sel.uncovered) == (["pkg/tests/test_new.py::test_new"], [], [])


def test_a_new_test_module_below_a_folder_that_is_no_package_selects_its_own_tests(graph, tmp_path):
    """A new test module in tests/sync/ (a package) under tests/ (none): its functions are named
    from tests/sync/ (`sync.test_new.test_one`), not from the root. Its tests are still known by
    their runner ids and selected -- not taken for a change to its folder, whose helpers every
    recorded test runs (the whole suite)."""
    root = tmp_path / "proj"
    (root / "tests" / "sync").mkdir(parents=True)
    (root / "tests" / "sync" / "__init__.py").write_text("")
    (root / "tests" / "sync" / "_helpers.py").write_text("def make():\n    return 1\n")
    (root / "tests" / "sync" / "test_old.py").write_text(
        "from ._helpers import make\n\n\ndef test_old():\n    assert make()\n")
    (root / "tests" / "test_top.py").write_text("from sync._helpers import make\n\n\ndef test_top():\n    assert make()\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {
        "tests/sync/test_old.py::test_old": {"tests/sync/_helpers.py": {2}, "tests/sync/test_old.py": {5}},
        "tests/test_top.py::test_top": {"tests/sync/_helpers.py": {2}, "tests/test_top.py": {5}}})
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / "tests" / "sync" / "test_new.py").write_text(
        "import pytest\n\nfrom ._helpers import make\n\nLIMIT = 2\n\n\ndef _check(x):\n    assert x\n\n\n"
        "def test_one():\n    _check(make())\n\n\n@pytest.mark.parametrize('n', [1, LIMIT])\n"
        "def test_two(n):\n    run = lambda: _check(n)\n    run()\n")
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"tests/sync/test_new.py": [(1, 19)]}, str(root),
                                   old_root=str(tmp_path / "old"))
    assert (sorted(sel.tests), sel.run_all) == (["tests/sync/test_new.py::test_one", "tests/sync/test_new.py::test_two"], [])
    assert not [w for why in sel.tests.values() for w in why if "runs code under" in w]
    assert not [u for u in sel.uncovered if ".test_" in u]  # its tests are tests, not code no test runs


def test_a_test_id_takes_its_module_from_the_node_not_from_a_repeated_name(graph, tmp_path):
    """tests/Test_test/Test_test/Test_test.py, only its own folder a package, is the module
    `Test_test.Test_test`: its class Test_test's test is `...::Test_test::test_one`. Matching the
    qualified name against the path alone also fits `Test_test.Test_test.Test_test` and would drop
    the class; the node id says where the module ends."""
    root = tmp_path / "proj"
    pkg = root / "tests" / "Test_test" / "Test_test"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "Test_test.py").write_text("class Test_test:\n    def test_one(self):\n        pass\n\n\n"
                                      "def test_two():\n    pass\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    path = "tests/Test_test/Test_test/Test_test.py"
    ids = sorted(test_impact.runner_id_for(s) for s in test_impact.callable_spans(graph)[path])
    assert ids == [f"{path}::Test_test::test_one", f"{path}::test_two"]


def _new_test_module(graph, tmp_path, files, new_path, new_text):
    """A repository with `files` (committed, ingested, a test recorded), then the new test module
    `new_path`: what `select_tests` picks for it, given only the new file's lines."""
    root = tmp_path / "proj"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_old.py::test_old": {"tests/test_old.py": {2}}})
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / new_path).parent.mkdir(parents=True, exist_ok=True)
    (root / new_path).write_text(new_text)
    _ingest(graph, root)
    return test_impact.select_tests(graph, {new_path: [(1, new_text.count("\n"))]}, str(root),
                                    old_root=str(tmp_path / "old"))


@pytest.mark.parametrize("top", ["", "a-b/"])
def test_a_new_test_whose_module_two_path_suffixes_fit_still_runs(graph, tmp_path, top):
    """test_x/method/test_x.py in packages test_x and test_x.method: its node id
    `test_x.method.test_x.func.test_one()` also reads as module `test_x` and method `test_x`. The
    whole path wins when it fits (the root is the package root); when it doesn't (`a-b/` above the
    packages) and two suffixes still fit, the test runs by its file rather than not at all."""
    files = {"tests/test_old.py": "def test_old():\n    pass\n", f"{top}test_x/__init__.py": "",
             f"{top}test_x/method/__init__.py": ""}
    new = f"{top}test_x/method/test_x.py"
    sel = _new_test_module(graph, tmp_path, files, new, "def test_one():\n    pass\n")
    assert sorted(sel.tests) == [f"{new}::test_one" if not top else new] and sel.run_all == []


def test_a_test_defined_inside_a_test_is_not_a_test_of_its_own(graph, tmp_path):
    """pytest collects no function defined inside another: `test_inner` within `test_outer` is code
    `test_outer` runs, not `...::test_outer::test_inner` (an id pytest refuses), and not a reason
    for the folder's tests either."""
    files = {"tests/test_old.py": "def test_old():\n    pass\n", "tests/sync/__init__.py": "",
             "tests/sync/test_mid.py": "def test_mid():\n    pass\n"}
    sel = _new_test_module(graph, tmp_path, files, "tests/sync/test_new.py",
                           "def test_outer():\n    def test_inner():\n        pass\n\n    test_inner()\n")
    assert (sorted(sel.tests), sel.run_all, sel.uncovered) == (["tests/sync/test_new.py::test_outer"], [], [])
    # nor do a folder's tests name it (the fallbacks list them so)
    spans = test_impact.callable_spans(graph)
    assert test_impact._tests_in_files(graph, spans, ["tests/sync/test_new.py"]) == ["tests/sync/test_new.py::test_outer"]


def test_an_inherited_test_below_a_folder_that_is_no_package_runs_under_its_subclass(graph, tmp_path):
    """A test method TestSub inherits, in tests/sync/ (a package) under tests/ (none): it runs as
    `...::TestSub::test_a` too, though the class is named from tests/sync/ (`sync.test_inh.TestSub`)."""
    files = {"tests/test_old.py": "def test_old():\n    pass\n", "tests/sync/__init__.py": ""}
    new = "tests/sync/test_inh.py"
    sel = _new_test_module(graph, tmp_path, files, new,
                           "class TestBase:\n    def test_a(self):\n        pass\n\n\nclass TestSub(TestBase):\n    pass\n")
    want = [f"{new}::TestBase::test_a", f"{new}::TestSub::test_a"]
    assert sorted(sel.tests) == want
    assert sorted(test_impact._tests_in_files(graph, test_impact.callable_spans(graph), [new])) == want


def _measured_test_module(graph, tmp_path, old, new, changed, test_list=None):
    """tests/test_old.py as `old`, its helper _two and test_old recorded, then changed to `new`:
    what `select_tests` picks for the `changed` lines."""
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_old.py").write_text(old)
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_old.py::test_old": {"tests/test_old.py": {2, 6}},
                                        "tests/test_old.py::test_outer": {"tests/test_old.py": {10, 13}}})
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / "tests" / "test_old.py").write_text(new)
    _ingest(graph, root)
    return test_impact.select_tests(graph, {"tests/test_old.py": changed}, str(root), old_root=str(tmp_path / "old"),
                                    test_list=test_list)


_OUTER = ("def _two():\n    return 2\n\n\ndef test_old():\n    assert _two()\n\n\n"
          "def test_outer():\n    def _inner():\n        return {}\n\n    assert _two()\n")


def test_an_edited_uncalled_function_inside_a_recorded_test_stays_reported(graph, tmp_path):
    """An existing function inside test_outer that test_outer never calls, edited: test_outer runs
    (its lines changed), but the edit is still code no test runs."""
    sel = _measured_test_module(graph, tmp_path, _OUTER.format(1), _OUTER.format(2), [(11, 11)])
    assert "tests/test_old.py::test_outer" in sel.tests
    assert [u.rsplit(".", 1)[-1] for u in sel.uncovered] == ["_inner()"]


def test_a_new_function_inside_a_test_the_runner_wont_take_stays_reported(graph, tmp_path):
    """A new function inside test_outer, which the runner's list leaves out (it won't run): not
    credited to test_outer, so still reported -- not dropped with it."""
    old = _OUTER.replace("    def _inner():\n        return {}\n\n", "")
    sel = _measured_test_module(graph, tmp_path, old, _OUTER.format(1), [(10, 12)],
                                test_list=["tests/test_old.py::test_old"])
    assert "tests/test_old.py::test_outer" not in sel.tests
    assert [u.rsplit(".", 1)[-1] for u in sel.uncovered] == ["_inner()"]


def test_a_new_function_inside_a_test_that_never_calls_it_stays_reported(graph, tmp_path):
    """A new function inside test_outer that test_outer never calls: test_outer runs, but nothing
    shows the function does -- still reported. (The graph has no CALLS from a function to one it
    defines, so a function inside a test is reported whether or not the test calls it.)"""
    old = _OUTER.replace("    def _inner():\n        return {}\n\n", "")
    sel = _measured_test_module(graph, tmp_path, old, _OUTER.format(1), [(10, 12)])
    assert "tests/test_old.py::test_outer" in sel.tests
    assert [u.rsplit(".", 1)[-1] for u in sel.uncovered] == ["_inner()"]


def test_an_inherited_test_in_a_file_whose_module_is_unclear_runs_by_that_file(graph, tmp_path):
    """TestSub, in a file whose module two names fit (test_x/method/test_x.py, packages test_x
    and test_x.method, under a non-package a-b/), inherits a new test from another file: the
    subclass's file runs, rather than not at all."""
    top = "a-b/test_x/method/"
    files = {"tests/test_old.py": "def test_old():\n    pass\n", "a-b/test_x/__init__.py": "",
             f"{top}__init__.py": "",
             f"{top}test_x.py": "from test_x.method.test_base import TestBase\n\n\nclass TestSub(TestBase):\n    pass\n",
             f"{top}test_base.py": "class TestBase:\n    pass\n"}
    sel = _new_test_module(graph, tmp_path, files, f"{top}test_base.py",
                           "class TestBase:\n    def test_a(self):\n        pass\n")
    assert sorted(sel.tests) == [f"{top}test_base.py::TestBase::test_a", f"{top}test_x.py"]
    spans = test_impact.callable_spans(graph)
    assert test_impact._tests_in_files(graph, spans, [f"{top}test_x.py"]) == [f"{top}test_x.py"]
    # (the subclass's file also imports the base's: the inherited ids alone must name it too)
    test_a = next(s.id for s in spans[f"{top}test_base.py"] if s.name == "test_a")
    assert test_impact._inherited_runner_ids(graph, test_a, "test_a") == [f"{top}test_x.py"]


def test_a_test_in_a_packages_init_gets_its_id(graph, tmp_path):
    """A test function in tests/sync/__init__.py (a runner told to collect it): its node is the
    package's (`.../package/sync`, `sync.test_x`), and its id is `tests/sync/__init__.py::test_x`."""
    root = tmp_path / "proj"
    (root / "tests" / "sync").mkdir(parents=True)
    (root / "tests" / "sync" / "__init__.py").write_text("def test_x():\n    pass\n\n\nclass TestC:\n    def test_m(self):\n        pass\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    path = "tests/sync/__init__.py"
    ids = sorted(test_impact.runner_id_for(s) or "" for s in test_impact.callable_spans(graph)[path])
    assert ids == [f"{path}::TestC::test_m", f"{path}::test_x"]


def test_a_top_level_change_in_a_script_no_test_loads_selects_its_nearby_tests(graph, tmp_path):
    """A constant in a script no coverage run measured and nothing imports (run as a process),
    its functions unchanged: the tests of the nearest folder holding tests, as for its code."""
    root, _ = _repo(tmp_path)
    (root / "pkg" / "tools").mkdir()
    (root / "pkg" / "tools" / "run.py").write_text("LIMIT = 3\n\n\ndef main():\n    return LIMIT\n")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / "pkg" / "tools" / "run.py").write_text("LIMIT = 4\n\n\ndef main():\n    return LIMIT\n")
    sel = test_impact.select_tests(graph, {"pkg/tools/run.py": [(1, 1)]}, str(root), old_root=str(tmp_path / "old"))
    assert sorted(sel.tests) == ["pkg/tests/test_lib.py::TestShapes::test_perimeter", "pkg/tests/test_lib.py::test_area"]


def test_an_imported_helper_of_a_new_test_module_is_not_flagged_before_its_tests(graph, tmp_path):
    """A new test module's helper that another module imports, defined before the tests that run
    it: not flagged as code no test runs, whichever is looked at first."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / "pkg" / "tests" / "test_new.py").write_text(
        "from pkg.lib import area\n\n\ndef _case():\n    return 2\n\n\ndef test_new():\n    assert area(_case())\n")
    (root / "pkg" / "tests" / "test_other.py").write_text("import pkg.tests.test_new\n\n\ndef test_other():\n    pass\n")
    _ingest(graph, root)
    sel = test_impact.select_tests(graph, {"pkg/tests/test_new.py": [(1, 9)], "pkg/tests/test_other.py": [(1, 5)]},
                                   str(root), old_root=str(tmp_path / "old"))
    assert "pkg/tests/test_new.py::test_new" in sel.tests and sel.uncovered == [] and sel.run_all == []


@pytest.mark.parametrize("change_data_file", [False, True])
@pytest.mark.parametrize("order", ["_a, _b", "_b, _a"])
def test_every_uncalled_helper_of_an_unmeasured_test_module_is_reported(graph, tmp_path, order, change_data_file):
    """Two changed helpers no test calls, in a test module no coverage run measured: both are
    reported, whichever comes first -- the folder fallback of one selecting the module's tests
    doesn't stand in for the other. A changed data file selecting those tests has the same rule."""
    root, _ = _repo(tmp_path)
    first, second = order.split(", ")
    body = lambda v: f"def {first}():\n    return {v}\n\n\ndef {second}():\n    return {v}\n\n\ndef test_ok():\n    pass\n"
    (root / "pkg" / "tests" / "test_extra.py").write_text(body(1))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE)
    shutil.copytree(root, tmp_path / "old", ignore=shutil.ignore_patterns(".git"))
    (root / "pkg" / "tests" / "test_extra.py").write_text(body(2))
    _ingest(graph, root)
    changed = {"pkg/tests/test_extra.py": [(2, 2), (6, 6)]}
    if change_data_file:
        (root / "pkg" / "tests" / "cases.json").write_text("{}")
        changed["pkg/tests/cases.json"] = [(1, 1)]
    sel = test_impact.select_tests(graph, changed, str(root), old_root=str(tmp_path / "old"))
    assert "pkg/tests/test_extra.py::test_ok" in sel.tests
    why = sel.tests["pkg/tests/test_extra.py::test_ok"]
    assert len(why) == len(set(why))  # the folder fallback runs once for the file, not per helper
    assert sorted(u.rsplit(".", 1)[-1] for u in sel.uncovered) == ["_a()", "_b()"]


def test_changed_inherited_test_runs_its_subclass_helper(graph, tmp_path):
    """The runner executes the base test as a method of the subclass in another file."""
    root, _ = _repo(tmp_path)
    base, child = "pkg/tests/test_base.py", "pkg/tests/test_child.py"
    (root / base).write_text("class Base:\n    def test_inherited(self):\n        assert getattr(self, '_case')() == 2\n")
    (root / child).write_text(
        "from pkg.tests.test_base import Base\n\n"
        "class TestChild(Base):\n    def _case(self):\n        return 2\n\n"
        "def test_untouched():\n    pass\n"
    )
    _ingest(graph, root)
    inherited = child + "::TestChild::test_inherited"
    sel = test_impact.select_tests(graph, {base: [(3, 3)], child: [(5, 5)]}, str(root),
                                   test_list=[inherited, child + "::test_untouched"])
    assert inherited in sel.tests and "new test" in sel.tests[inherited]
    assert not sel.run_all
    assert sel.uncovered == []


def test_test_files_named_in_bytes_that_are_not_utf8_never_reach_a_query(graph):
    """A file whose name isn't UTF-8 (lone surrogates: a Cython module's Python user found on
    disk, a changed file) has no node, and no query can carry its name: it is looked up in none."""
    names = ["tests/test_caf\udce9.py", "src/Caf\udce9Test.java"]
    assert test_impact._tests_in_files(graph, {}, names) == []
    assert test_impact.jvm_inherited_test_ids(graph, names[1:]) == []


def test_supertypes_walk_a_diamond_once_and_stop_at_the_depth(graph, monkeypatch):
    """Each type once, by level: a variable-length match enumerates every path through a hierarchy
    of interfaces, which diamonds multiply (seen on a C# repository: minutes per changed file)."""
    graph.query("CREATE (:Entity:Class {id: 'K'}), (:Entity:Interface {id: 'A'}), (:Entity:Interface {id: 'B'}), "
                "(:Entity:Interface {id: 'C'}), (:Entity:Class {id: 'D'})")
    for a, b in [("K", "A"), ("K", "B"), ("A", "C"), ("B", "C"), ("K", "D"), ("D", "A")]:
        rel = "EXTENDS" if b == "D" else "IMPLEMENTS"
        graph.query(f"MATCH (x {{id: '{a}'}}), (y {{id: '{b}'}}) CREATE (x)-[:{rel}]->(y)")
    asked = []
    real = test_impact._rows

    def rows(g, query, ids, *a, **k):
        asked.append((query, list(ids)))
        return real(g, query, ids, *a, **k)

    monkeypatch.setattr(test_impact, "_rows", rows)
    assert test_impact._supertypes(graph, ["K", "A"]) == {"K": {"A", "B", "C", "D"}, "A": {"C"}}
    assert all("*" not in q for q, _ in asked)  # one hop per query
    expanded = [i for _, ids in asked for i in ids]
    assert sorted(expanded) == sorted(set(expanded)) == ["A", "B", "C", "D", "K"]  # each type once
    assert test_impact._supertypes(graph, ["K"], depth=1) == {"K": {"A", "B", "D"}}


def test_coverage_paths_of_a_deterministic_build_map_to_the_checkout(tmp_path):
    """.NET's PathMap names sources `/_/src/A.cs` in a CI build: they are the checkout's files,
    beside sources named by their real paths in the same report."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "A.cs").write_text("class A {}\n")
    (tmp_path / "src" / "B.cs").write_text("class B {}\n")
    paths = test_impact._RepoPaths(str(tmp_path))
    assert paths.rel("/_/src/A.cs") == "src/A.cs"
    assert paths.rel(str(tmp_path / "src" / "B.cs")) == "src/B.cs"
    assert paths.rel("/_/src/Gone.cs") is None  # not in the checkout
    report = tmp_path / "c.xml"
    report.write_text('<?xml version="1.0"?><coverage><packages><package><classes>'
                      '<class filename="/_/src/A.cs"><lines><line number="1" hits="2"/></lines></class>'
                      f'<class filename="{tmp_path / "src" / "B.cs"}"><lines><line number="1" hits="1"/></lines></class>'
                      '</classes></package></packages></coverage>')
    assert test_impact.read_coverage_file(str(report), paths) == {"src/A.cs": {1}, "src/B.cs": {1}}
    report.write_text('<?xml version="1.0"?><coverage><sources><source>/_/src</source></sources><packages><package>'
                      '<classes><class filename="A.cs"><lines><line number="1" hits="1"/></lines></class>'
                      '</classes></package></packages></coverage>')  # a mapped source root
    assert test_impact.read_coverage_file(str(report), paths) == {"src/A.cs": {1}}


def test_mapped_coverage_paths_stay_inside_the_checkout_and_reports_may_start_blank(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "Outside.cs").write_text("class O {}\n")
    paths = test_impact._RepoPaths(str(repo))
    assert paths.rel("/_/../Outside.cs") is None
    blank = tmp_path / "cov.json"
    blank.write_text(" " * 5000 + "{}")
    assert test_impact.read_coverage_file(str(blank), paths) == {}


_MSXML = """<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<results>
  <modules>
    <module id="1" name="Tests.dll" path="Tests.dll">
      <functions>
        <function id="1" name="Add(int, int)" namespace="Demo" type_name="Calc">
          <ranges>
            <range source_id="1" start_line="5" end_line="5" start_column="5" end_column="6" covered="yes" />
            <range source_id="1" start_line="7" end_line="8" start_column="9" end_column="10" covered="no" />
            <range source_id="1" start_line="10" end_line="11" start_column="9" end_column="22" covered="partial" />
          </ranges>
        </function>
        <function id="2" name="Adds()" namespace="Demo.Tests" type_name="AddTest">
          <ranges>
            <range source_id="2" start_line="6" end_line="6" start_column="27" end_column="58" covered="yes" />
            <range source_id="3" start_line="1" end_line="1" start_column="1" end_column="2" covered="yes" />
          </ranges>
        </function>
      </functions>
      <source_files>
        <source_file id="1" path="{root}/Lib/Calc.cs" checksum_type="SHA256" checksum="F9" />
        <source_file id="2" path="/_/Tests/CalcTest.cs" checksum_type="SHA256" checksum="CB" />
        <source_file id="3" path="/elsewhere/Dep.cs" checksum_type="SHA256" checksum="00" />
      </source_files>
    </module>
    <module id="2" name="Other.dll" path="Other.dll">
      <functions>
        <function id="1" name="F()" namespace="O" type_name="O">
          <ranges><range source_id="1" start_line="3" end_line="3" covered="yes" /></ranges>
        </function>
      </functions>
      <source_files><source_file id="1" path="{root}/Lib/Other.cs" /></source_files>
    </module>
  </modules>
</results>
"""


def test_microsofts_xml_coverage_format_is_read_by_module(tmp_path):
    """`dotnet-coverage merge -f xml`: each module's ranges name its own source ids (the same id is
    another file in the next module); covered yes or partial counts, no doesn't; files outside the
    repository are dropped, deterministic `/_/` paths map to it."""
    for f in ("Lib/Calc.cs", "Lib/Other.cs", "Tests/CalcTest.cs"):
        (tmp_path / f).parent.mkdir(exist_ok=True)
        (tmp_path / f).write_text("x\n")
    report = tmp_path / "c.xml"
    report.write_text(_MSXML.replace("{root}", tmp_path.as_posix()), encoding="utf-8-sig")  # it writes a BOM
    got = test_impact.read_coverage_file(str(report), test_impact._RepoPaths(str(tmp_path)))
    assert got == {"Lib/Calc.cs": {5, 10, 11}, "Tests/CalcTest.cs": {6}, "Lib/Other.cs": {3}}


def test_microsoft_xml_detection_needs_xml_and_ranges_stay_bounded(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.js").write_text("x\n")
    lcov = tmp_path / "lcov.info"
    lcov.write_text("TN:\nSF:src/a.js\nDA:1,1\nend_of_record\n# <results>\n")  # LCOV, whatever it names
    paths = test_impact._RepoPaths(str(tmp_path))
    assert test_impact.read_coverage_file(str(lcov), paths) == {"src/a.js": {1}}
    huge = tmp_path / "c.xml"
    huge.write_text(f'<?xml version="1.0"?><results><modules><module><functions><function><ranges>'
                    f'<range source_id="1" start_line="1" end_line="999999999" covered="yes" />'
                    f'<range source_id="1" start_line="1" end_line="1" covered="yes" /></ranges></function>'
                    f'</functions><source_files><source_file id="1" path="{(tmp_path / "src" / "a.js").as_posix()}" />'
                    f'</source_files></module></modules></results>')
    assert test_impact.read_coverage_file(str(huge), paths) == {"src/a.js": {1}}


def test_coverage_of_unchanged_files_survives_a_csharp_commit_resync(graph, tmp_path, monkeypatch):
    """C# recomputes the whole project on a resync and diffs it against the graph: COVERS, which
    test impact writes, is not the ingestor's to diff, so the edges of files the commit didn't touch
    stay as they are (the snapshot reads back only the changed files')."""
    pytest.importorskip("auryn.ingestors.csharp")
    root = tmp_path / "cs"
    (root / "Lib").mkdir(parents=True)
    (root / "Tests").mkdir()
    (root / "Lib" / "Lib.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>\n')
    (root / "Lib" / "Calc.cs").write_text(
        "namespace Demo;\npublic static class Calc\n{\n    public static int Add(int a, int b)\n    {\n"
        "        return a + b;\n    }\n}\n")
    (root / "Lib" / "Other.cs").write_text(
        "namespace Demo;\npublic static class Other\n{\n    public static int One()\n    {\n        return 1;\n"
        "    }\n}\n")
    (root / "Tests" / "CalcTest.cs").write_text(
        "namespace Demo.Tests;\npublic class CalcTest\n{\n    [Fact]\n    public void Adds() { }\n}\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    _commit(repo, "init")
    writer, cache = GraphWriter(graph), tmp_path / "cache"
    ingest.ingest_repository(writer, str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    test_impact.ingest_coverage(graph, {"Tests/CalcTest.cs::CalcTest": {"Lib/Calc.cs": {6}, "Lib/Other.cs": {6}}})
    before = _covers(graph)
    assert before == [["CalcTest", "Add"], ["CalcTest", "One"]]
    (root / "Lib" / "Calc.cs").write_text((root / "Lib" / "Calc.cs").read_text().replace("a + b", "b + a"))
    _commit(repo, "edit")
    seen, deleted = [], []
    real = coverage_graph.snapshot_coverage
    monkeypatch.setattr(coverage_graph, "snapshot_coverage", lambda g, paths=None: seen.append(paths) or real(g, paths))
    real_delete = GraphWriter.delete_edges
    monkeypatch.setattr(GraphWriter, "delete_edges",
                        lambda self, edges, *a, **k: deleted.extend(e[0] for e in edges) or real_delete(self, edges, *a, **k))
    ingest.ingest_repository(writer, str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    assert seen == [{"Lib/Calc.cs"}]
    assert "COVERS" not in deleted  # not deleted for the snapshot to write back
    assert _covers(graph) == before


# -- the outcome of an inherited test, per class (#1328) -----------------------------------------
ABSTRACT_TESTS = TESTS + '''

class Contract:
    def test_contract(self):
        assert area(1, 1) == 2


class TestCircle(Contract):
    pass


class TestSquare(Contract):
    pass
'''


def test_an_abstract_bases_test_keeps_an_outcome_per_class_that_runs_it(graph, tmp_path):
    """A test of an abstract base (xUnit, NUnit and MSTest run one under each concrete class, as
    unittest does) is one node with an id per class. Each id's outcome is its own: a class whose
    run failed reruns, not its siblings; a sibling that passed then and fails later is failing; an
    id this run didn't run keeps its last outcome."""
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(ABSTRACT_TESTS)
    repo.git.add(A=True)
    repo.index.commit("abstract", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    circle, square = "pkg/tests/test_lib.py::TestCircle::test_contract", "pkg/tests/test_lib.py::TestSquare::test_contract"
    ran = {"pkg/lib.py": {2, 6}, "pkg/tests/test_lib.py": {17}}

    def failing():
        return test_impact.select_tests(graph, {}).tests

    test_impact.ingest_coverage(graph, {circle: ran, square: ran}, failed=[square], measured=[circle, square])
    assert graph.query("MATCH (t {name: 'test_contract'}) RETURN t.test_ids").result_set == [[[circle, square]]]
    assert failing() == {square: ["failed last run"]}
    # the sibling fails now, the other passes
    test_impact.ingest_coverage(graph, {circle: ran, square: ran}, failed=[circle], measured=[circle, square])
    assert failing() == {circle: ["failed last run"]}
    # a run of the other class only: the one that failed, not run, still failed
    test_impact.ingest_coverage(graph, {square: ran}, measured=[square])
    assert failing() == {circle: ["failed last run"]}
    # ... and a resync rebuilding the file keeps it so
    snap = test_impact.snapshot_coverage(graph)
    graph.query("MATCH (t:Entity) WHERE t.is_test = true REMOVE t.is_test, t.test_ids, t.last_failed, t._failed_ids")
    test_impact.restore_coverage(graph, snap)
    assert failing() == {circle: ["failed last run"]}
    test_impact.ingest_coverage(graph, {circle: ran}, measured=[circle])
    assert failing() == {}


def _abstract(graph, tmp_path):
    root, repo = _repo(tmp_path)
    (root / "pkg" / "tests" / "test_lib.py").write_text(ABSTRACT_TESTS)
    repo.git.add(A=True)
    repo.index.commit("abstract", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    circle, square = "pkg/tests/test_lib.py::TestCircle::test_contract", "pkg/tests/test_lib.py::TestSquare::test_contract"
    ran = {"pkg/lib.py": {2, 6}, "pkg/tests/test_lib.py": {17}}
    test_impact.ingest_coverage(graph, {circle: ran, square: ran}, failed=[square], measured=[circle, square])
    assert test_impact.select_tests(graph, {}).tests == {square: ["failed last run"]}
    return root, circle, square, ran


def test_an_inherited_class_that_passes_without_coverage_of_its_own_passed(graph, tmp_path):
    """Seen to run (junit) with no coverage context: its outcome is still this run's."""
    _, circle, square, _ = _abstract(graph, tmp_path)
    test_impact.ingest_coverage(graph, {}, measured=[square])
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_failure_of_a_class_the_runner_no_longer_lists_is_not_its_siblings(graph, tmp_path):
    root, circle, square, _ = _abstract(graph, tmp_path)
    test_impact.mark_tests(graph, [circle], str(root))  # TestSquare is gone
    assert test_impact.select_tests(graph, {}).tests == {}


def test_an_inherited_test_disabled_outright_is_no_longer_failing(graph, tmp_path):
    _, circle, square, _ = _abstract(graph, tmp_path)
    graph.query("MATCH (t:Entity) WHERE t.name = 'test_contract' SET t.decorators = ['pytest.mark.skip']")
    test_impact.ingest_coverage(graph, {circle: {}, square: {}}, unmeasured=[circle, square])
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_sibling_that_failed_with_no_coverage_of_its_own_is_failing(graph, tmp_path):
    """Both classes failed, one before any code ran (no coverage context): both rerun."""
    _, circle, square, ran = _abstract(graph, tmp_path)
    test_impact.ingest_coverage(graph, {circle: ran}, failed=[circle, square])
    assert test_impact.select_tests(graph, {}).tests == {circle: ["failed last run"], square: ["failed last run"]}


def test_a_failed_case_of_a_class_the_runner_no_longer_lists_is_not_its_replacements(graph, tmp_path):
    _, circle, square, ran = _abstract(graph, tmp_path)
    # the node now stands for TestCircle only (the runner's list replaced TestSquare's id), with a
    # case of TestSquare's still recorded as failed
    graph.query("MATCH (t:Entity) WHERE t.name = 'test_contract' SET t.test_ids = [$c], t._failed_ids = [$s], "
                "t.last_failed = true, t._cases = ['a', 'b'], t._failed_cases = ['b']", {"c": circle, "s": square})
    test_impact.ingest_coverage(graph, {circle + "[a]": ran})
    assert test_impact.select_tests(graph, {}).tests == {}


def test_a_graph_without_per_id_outcomes_reruns_every_id_of_a_failed_test(graph, tmp_path):
    """A graph recorded before the outcome was kept per id has `last_failed` alone: every id reruns."""
    root, _ = _repo(tmp_path)
    _ingest(graph, root)
    area = "pkg/tests/test_lib.py::test_area"
    test_impact.ingest_coverage(graph, COVERAGE)
    graph.query("MATCH (t {name: 'test_area'}) SET t.test_ids = [$a, $b], t.last_failed = true",
                {"a": area, "b": area + "_gpu"})
    assert test_impact.select_tests(graph, {}).tests == {area: ["failed last run"], area + "_gpu": ["failed last run"]}


def test_a_junit_test_inherited_by_two_classes_fails_by_class(graph, tmp_path):
    """JUnit runs an abstract base's test under each concrete class: the class whose run failed
    reruns, and a sibling that passed then and fails later is failing in its turn."""
    pytest.importorskip("auryn.ingestors.java")
    root = _java_repo(tmp_path)
    (root / "src/test/java/org/ex/OtherTest.java").write_text(
        "package org.ex;\n\nclass OtherTest extends BaseTest {\n}\n")
    _ingest(graph, root)
    lib, other = "src/test/java/org/ex/LibTest.java::LibTest::inherited", "src/test/java/org/ex/OtherTest.java::OtherTest::inherited"
    ids = {**JAVA_IDS, other: JAVA_IDS[lib]}
    rep = test_impact.ingest_coverage(graph, ids, failed=[lib], measured=list(ids))
    assert rep.unresolved == []
    assert sorted(graph.query("MATCH (t {name: 'inherited'}) RETURN t.test_ids").result_set[0][0]) == [lib, other]
    assert test_impact.select_tests(graph, {}, str(root)).tests == {lib: ["failed last run"]}
    test_impact.ingest_coverage(graph, ids, failed=[other], measured=list(ids))
    assert test_impact.select_tests(graph, {}, str(root)).tests == {other: ["failed last run"]}


_C_SRC = ("#include <a.h>\n\nint f() {\n  return 1;\n}\n\nint g() {\n  return twice(1);\n}\n\n"
          "int h() {\n  return Pick<int>::value;\n}\n")


@pytest.mark.parametrize("header", [
    pytest.param('#include "macros.h"', id="a macro rewriting g's code (#define twice(x) 0)"),
    pytest.param('#include "overloads.h"', id="an overload of twice that wins resolution"),
    pytest.param('#include "pick_int.h"', id="a specialization Pick<int> changing h"),
])
def test_a_cpp_include_beside_a_function_change_still_selects_every_test_of_the_file(graph, tmp_path, header):
    """An added header can define a macro that rewrites an unchanged function, add an overload that
    wins its calls, or specialize a template it uses: what the file's other functions do changes
    with no line of theirs changed. So an include beside a change to one function still selects the
    tests of every function of the file, as any change outside a function does."""
    import difflib
    root = tmp_path / "c"
    root.mkdir()
    (root / "x.cc").write_text(_C_SRC)
    for t, line in (("f", 4), ("g", 8), ("h", 12)):
        (root / f"{t}_test.cc").write_text(f"int {t}();\nint main() {{ return {t}() - 1; }}\n")
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, {f"{t}_test.cc": {"x.cc": {line}, f"{t}_test.cc": {2}}
                                        for t, line in (("f", 4), ("g", 8), ("h", 12))})
    new = _C_SRC.replace("<a.h>\n", f"<a.h>\n{header}\n").replace("return 1;\n}\n\nint g", "return 2;\n}\n\nint g")
    (root / "x.cc").write_text(new)
    _ingest(graph, root)
    diff = "\n".join(difflib.unified_diff(_C_SRC.splitlines(), new.splitlines(), "a/x.cc", "b/x.cc", n=0, lineterm=""))
    changed = test_impact.code_changes(diff, lambda p: _C_SRC, lambda p: new)
    sel = test_impact.select_tests(graph, changed, source_root=str(root))
    assert sorted(sel.tests) == ["f_test.cc", "g_test.cc", "h_test.cc"]


@pytest.mark.parametrize("path, old, new, names", [
    ("a.py", "from m import a, b\n", "from m import a, b, c\n", {"c"}),
    ("a.py", "import m.x as y\n", "from m import x as y\n", {"y"}),
    ("a.py", "from m import a\n", "from m import *\n", None),
    ("a.ts", "import { a, b as c } from './m';\n", "import { a } from './m';\n", {"a", "c"}),
    ("a.ts", "import d from 'm';\n", "import * as d from 'm';\n", {"d"}),
    ("a.js", "import x from 'm';\n", "import 'm';\n", None),
    ("a.py", "from m import a\n", "from __future__ import annotations\nfrom m import a\n", None),
    ("a.py", "from m import x\nfrom n import x\n", "from n import x\nfrom m import x\n", {"x"}),
    ("a.ts", "import { a as\tb } from './m';\n", "import { a as\tb } from './n';\n", {"b"}),
    ("a.go", 'import (\n\tf "fmt"\n)\n', 'import (\n\tf "github.com/x/fmt/v2"\n)\n', {"f"}),
    ("a.go", 'import "example/first"\n', 'import "example/second"\n', None),
    ("a.go", 'import "os"\n', 'import . "os"\n', None),
    ("A.java", "import a.b.C;\n", "import a.d.C;\n", {"C"}),
    ("A.java", "import a.b.C;\n", "import a.b.*;\n", None),
    ("A.cs", "using A = X.Y;\n", "using A = X.Z;\n", {"A"}),
    ("A.cs", "using X.Y;\n", "using X.Z;\n", None),
    ("a.rs", "use a::{b, c::d as e};\n", "use a::{b, c::d};\n", {"b", "d", "e"}),
    ("a.rs", "use a::b;\n", "use a::*;\n", None),
    ("a.rs", "use old::foo as\tbar;\n", "use new::foo as\tbar;\n", {"bar"}),
    ("a.rs", "use a::r#type;\n", "use b::r#type;\n", {"r#type"}),
    ("a.rs", "use a::Ext as _;\n", "use b::Ext as _;\n", None),
    ("a.rs", "use a::Trait;\n", "use b::Trait;\n", None),
    ("a.c", "#include \"a.h\"\n", "#include \"b.h\"\n", set()),
])
def test_what_a_changed_import_binds(path, old, new, names):
    """The names a changed import statement binds, on either side, bound differently on the other:
    a star import, a namespace `using`, an import for what it runs, are None (anything)."""
    changed = set(range(1, new.count("\n") + 1))
    assert test_impact.changed_import_names(path, new, old, changed, set(range(1, old.count("\n") + 1))) == names


@pytest.mark.parametrize("text, reads", [
    ("def f(x=make()):\n    pass\n", True),
    ("def f(x: Kind) -> Kind:\n    pass\n", True),
    ("@make\ndef f():\n    pass\n", True),
    ("class A(Base, meta=make):\n    pass\n", True),
    ("def f(x):\n    return make(x)\n", False),  # (its body runs when called: a reader of its own)
])
def test_what_a_python_definition_runs_as_the_module_loads(text, reads):
    """A changed import's name read by a definition's header -- a default, an annotation, a decorator,
    a base -- is read as the module loads: the import is load-time code."""
    assert test_impact._header_reads("a.py", text, {"make", "Kind", "Base"}) is reads


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", ".github/workflows/nested/x.yaml",
                                  ".github/actions/setup/action.yml", ".github/actions/setup/install.sh",
                                  ".gitlab-ci.yml", ".gitlab/ci/test.yml", ".circleci/config.yml",
                                  "azure-pipelines.yml", ".travis.yml", "appveyor.yml", "bitbucket-pipelines.yml",
                                  ".buildkite/pipeline.yml", "Jenkinsfile", "ci/Jenkinsfile.nightly", ".drone.yml"])
def test_a_ci_workflow_runs_every_test(graph, tmp_path, path):
    """A CI pipeline's definition sets up the environment every test runs in (the Python version,
    environment variables, install steps): a pull request changing it runs every test, with the
    reason said (`ci_workflow`). Workflows change rarely; when unsure, run everything."""
    root, repo = _repo(tmp_path)
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("on: push\n")
    repo.git.add(A=True)
    base = repo.index.commit("ci", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    _ingest(graph, root)
    test_impact.ingest_coverage(graph, COVERAGE, complete=True)
    (root / path).write_text("on: [push, pull_request]\nenv:\n  PYTHONHASHSEED: 1\n")
    repo.git.add(A=True)
    head = repo.index.commit("env", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    from click.testing import CliRunner

    from auryn import cli
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base.hexsha,
                                           "--head", head.hexsha, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    doc = json.loads(res.stdout[res.stdout.index("{"):])
    assert doc["run_all"] == [path] and doc["ci_workflow"] == [path], doc
    assert "a CI workflow" in doc["run_all_reason"], doc
    assert doc["selected_tests"] == doc["known_tests"] > 0, doc
    assert doc["run_all_code"] == [], doc  # (no code: a recording may keep the other tests' coverage)
    # its mode alone (a local action's script made executable): no hunk, every test all the same
    repo.git.update_index("--chmod=+x", path)
    mode = repo.index.commit("mode", author=git.Actor("T", "t@example.com"),
                             committer=git.Actor("T", "t@example.com"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", head.hexsha,
                                           "--head", mode.hexsha, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    assert json.loads(res.stdout[res.stdout.index("{"):])["ci_workflow"] == [path]
    # renamed out of the pipeline, to a name git quotes, and with diff.noprefix: every test still
    with repo.config_writer() as cw:
        cw.set_value("diff", "noprefix", "true")
    repo.git.mv(path, "archive-café.yml")
    moved = repo.index.commit("move", author=git.Actor("T", "t@example.com"),
                              committer=git.Actor("T", "t@example.com"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", mode.hexsha,
                                           "--head", moved.hexsha, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    assert path in json.loads(res.stdout[res.stdout.index("{"):])["run_all"]


@pytest.mark.parametrize("path", [".github/dependabot.yml", ".github/CODEOWNERS", ".github/ISSUE_TEMPLATE/bug.md",
                                  "codecov.yml", ".editorconfig"])
def test_ci_services_other_config_doesnt_run_every_test(path):
    assert not test_impact.is_ci_workflow(path)


@pytest.mark.parametrize("path", [".drone.yml", ".tekton/task.yml", "ci/Jenkinsfile.nightly", ".woodpecker.yml",
                                  "appveyor.yml", ".cirrus.yml"])
def test_a_ci_workflow_is_no_code_for_a_recording(path):
    """`run_all_code` leaves a CI pipeline's definition out, wherever its host keeps it (a push's
    recording under `full-recording: code` keeps the other tests' coverage)."""
    from auryn import cli

    assert test_impact.is_ci_workflow(path) and cli._environment_only(path)


# -- Issue #1399: non-test methods on per-test-recorded classes & hierarchies ----------------------

class _FakeResult:
    def __init__(self, rows):
        self.result_set = rows


class _MiniTestGraph:
    """In-memory graph stub supporting the Cypher queries `select_tests` runs on classes, methods,
    inheritance, coverage, and calls, so #1399 tests run on platforms without embedded FalkorDB."""

    def __init__(self, entities: dict[str, dict], edges: list[tuple[str, str, str]],
                 modules: dict[str, str]):
        self.entities = entities  # id -> {"labels": set, "props": dict}
        self.edges = edges        # (src_id, rel, dst_id)
        self.modules = modules    # id -> path

    def _has_label(self, nid: str, label: str) -> bool:
        return label in self.entities.get(nid, {}).get("labels", ())

    def _props(self, nid: str) -> dict:
        return self.entities.get(nid, {}).get("props", {})

    def _walk_up(self, start: str, rels: tuple[str, ...], min_d: int, max_d: int) -> set[str]:
        seen = {start} if min_d == 0 else set()
        frontier = {start}
        for depth in range(1, max_d + 1):
            nxt = {dst for src in frontier for s, r, dst in self.edges
                   if s == src and r in rels and dst not in seen}
            if not nxt:
                break
            if depth >= min_d:
                seen |= nxt
            frontier = nxt
        return seen

    def _walk_down(self, target: str, rels: tuple[str, ...], min_d: int, max_d: int) -> set[str]:
        seen = {target} if min_d == 0 else set()
        frontier = {target}
        for depth in range(1, max_d + 1):
            nxt = {src for dst in frontier for src, r, d in self.edges
                   if d == dst and r in rels and src not in seen}
            if not nxt:
                break
            if depth >= min_d:
                seen |= nxt
            frontier = nxt
        return seen

    def ro_query(self, q: str, params=None):
        params = params or {}
        ids = params.get("ids") or []
        if "WHERE (n:Function OR n:Method)" in q or "MATCH (m)-[:HAS_FUNCTION|HAS_METHOD]->(n)" in q:
            if "n.file_path IS NOT NULL" in q:
                return _FakeResult([
                    [nid, p.get("name"), p.get("file_path"), p.get("line_start"), p.get("line_end"),
                     p.get("qualified_name"), p.get("receiver_type")]
                    for nid, e in self.entities.items()
                    if ({"Function", "Method"} & e["labels"]) and (p := e["props"]).get("file_path")
                    and (p.get("line_start") or 0) > 0
                ])
            return _FakeResult([])
        if "MATCH (m) WHERE m:Module OR m:Package" in q:
            return _FakeResult([[mid, path] for mid, path in self.modules.items()])
        if "MATCH (f:File)" in q and "RETURN f.id, p ORDER BY f.id" in q:
            return _FakeResult([])
        if "WHERE n.is_decl = true" in q or "WHERE (d:Const OR d:EnumMember" in q or "RETURN d.id, d.name" in q:
            return _FakeResult([])
        if "n._lost_tests IS NOT NULL" in q:
            return _FakeResult([])
        if "MATCH (n:Entity) WHERE n.id IN $ids" in q or "MATCH (t:Entity) WHERE t.is_test = true AND t._gone_ran" in q:
            return _FakeResult([])
        if ("RETURN t.id, t.test_ids, t._cases" in q or "t.last_failed = true" in q
                or "t.last_skipped = true" in q or "t._skipped_cases IS NOT NULL" in q):
            return _FakeResult([])
        if "MATCH (p:Project)" in q:
            if "p.repo_uri" in q:
                return _FakeResult([
                    [nid, e["props"].get("name"), e["props"].get("repo_uri"),
                     e["props"].get("base_commit"), e["props"].get("dirty_paths"), e["props"].get("commit_sha")]
                    for nid, e in self.entities.items() if "Project" in e["labels"]
                ])
            return _FakeResult([])
        if "MATCH (t:Entity) WHERE t.is_test = true RETURN" in q:
            return _FakeResult([
                [nid, p.get("test_ids")]
                for nid in self.entities
                if (p := self._props(nid)).get("is_test") is True
            ])
        if "MATCH (n:Entity {id: id}) RETURN n.id, n.is_test, n.test_ids" in q:
            return _FakeResult([
                [nid, self._props(nid).get("is_test"), self._props(nid).get("test_ids")]
                for nid in ids if nid in self.entities
            ])
        if "n._order_dependent" in q or "n._order_scope" in q or "n.memoized" in q:
            return _FakeResult([])
        if ("RETURN m.id, m.annotations" in q or "RETURN m.id, m.kind" in q
                or "HAS_NESTED_TYPE*0..6" in q or "AND c.is_test = true RETURN DISTINCT c.id, c.test_ids" in q):
            return _FakeResult([])
        if f"MATCH (t)-[c:{test_impact.COVERS}]->(f:Entity {{id: id}})" in q:
            rows = []
            for fid in ids:
                for src, rel, dst in self.edges:
                    if rel == test_impact.COVERS and dst == fid:
                        p = self._props(src)
                        rows.append([fid, p.get("test_ids"), p.get("_cases"), None])
            return _FakeResult(rows)
        if "MATCH (k:Entity)-[:HAS_METHOD]->(m:Entity)-[:HAS_NESTED_FUNCTION*0..6]->(:Entity {id: id})" in q:
            rows = []
            for fid in ids:
                for k, r1, m in self.edges:
                    if r1 == "HAS_METHOD" and fid in self._walk_up(m, ("HAS_NESTED_FUNCTION",), 0, 6):
                        kp, mp = self._props(k), self._props(m)
                        rows.append([fid, k, kp.get("is_test") is True, kp.get("test_ids"),
                                     mp.get("is_test") is True, kp.get("file_path") or kp.get("path"),
                                     kp.get("qualified_name")])
            return _FakeResult(rows)
        if "MATCH (k:Entity)-[:HAS_METHOD]->(:Entity {id: id}) WHERE k.is_test = true" in q:
            rows = []
            for fid in ids:
                for k, r1, m in self.edges:
                    if r1 == "HAS_METHOD" and m == fid and self._props(k).get("is_test") is True:
                        rows.append([fid, self._props(k).get("test_ids")])
            return _FakeResult(rows)
        if "MATCH (sub)-[:EXTENDS|IMPLEMENTS]->(:Entity {id: id})" in q:
            rows = []
            for dst in ids:
                for src, r, d in self.edges:
                    if d == dst and r in ("EXTENDS", "IMPLEMENTS"):
                        sp = self._props(src)
                        rows.append([src, dst, sp.get("is_test") is True, sp.get("test_ids"),
                                     sp.get("file_path") or sp.get("path"), sp.get("qualified_name")])
            return _FakeResult(rows)
        if "MATCH (:Entity {id: id})-[:EXTENDS|IMPLEMENTS]->(s)" in q:
            return _FakeResult([
                [src, dst] for src in ids for s, r, dst in self.edges
                if s == src and r in ("EXTENDS", "IMPLEMENTS")
            ])
        if "MATCH (c:Entity {id: id})-[:HAS_METHOD]->(m:Entity)" in q:
            return _FakeResult([
                [cid, m, self._props(m).get("name"), self._props(m).get("is_test") is True,
                 self._props(m).get("test_ids")]
                for cid in ids for s, r, m in self.edges if s == cid and r == "HAS_METHOD"
            ])
        if "MATCH (s:Entity {id: id})-[:HAS_METHOD]->(t:Entity)" in q:
            return _FakeResult([
                [sid, t, self._props(t).get("name"), self._props(t).get("is_test") is True,
                 self._props(t).get("test_ids")]
                for sid in ids for s, r, t in self.edges if s == sid and r == "HAS_METHOD"
            ])
        if "MATCH (c:Class {name: $cls}) WHERE c.file_path IN $files RETURN c.id, c.mro" in q:
            files = set(params.get("files") or ())
            return _FakeResult([
                [cid, e["props"].get("mro")]
                for cid, e in self.entities.items()
                if self._has_label(cid, "Class") and e["props"].get("name") == params.get("cls")
                and e["props"].get("file_path") in files
            ])
        if "MATCH (c:Class {name: $cls})-[:EXTENDS*1..10]->(b)-[:HAS_METHOD]->(m {name: $m})" in q:
            files = set(params.get("files") or ())
            rows = []
            for cid, e in self.entities.items():
                if (self._has_label(cid, "Class") and e["props"].get("name") == params.get("cls")
                        and e["props"].get("file_path") in files):
                    for b in self._walk_up(cid, ("EXTENDS",), 1, 10):
                        for s, r, m in self.edges:
                            if s == b and r == "HAS_METHOD" and self._props(m).get("name") == params.get("m"):
                                rows.append([m])
            return _FakeResult(rows)
        if "MATCH (c)-[r:CALLS]->(:Entity {id: id})" in q:
            rows = []
            for fid in ids:
                for caller, r, callee in self.edges:
                    if r == "CALLS" and callee == fid:
                        cp = self._props(caller)
                        cov = [self._props(t).get("test_ids") for t, cr, d in self.edges
                               if cr == test_impact.COVERS and d == caller]
                        ktids = [self._props(k).get("test_ids") for k, hr, m in self.edges
                                 if hr == "HAS_METHOD" and m == caller and self._props(k).get("is_test") is True]
                        rows.append([caller, fid, False, cp.get("is_test"),
                                     cp.get("test_ids") or (ktids[0] if ktids else None), cov, bool(ktids)])
            return _FakeResult(rows)
        if "OPTIONAL MATCH (t)-[c:" in q and "m._order_dependent" in q:
            return _FakeResult([[None, [], None, None]])
        if "MATCH (m)-[:IMPORTS" in q or "MATCH (x)-[:IMPORTS]" in q:
            if "IMPORTS*1.." in q and "id" in params:
                mods = self._walk_down(params["id"], ("IMPORTS",), 1, 6)
                return _FakeResult([[m, self.modules[m]] for m in sorted(mods) if m in self.modules])
            return _FakeResult([])
        if "MATCH (c:Class)-[:HAS_METHOD]->(:Entity {id: $id})" in q and "EXTENDS*1..10" in q:
            mid, mname = params.get("id"), params.get("name")
            rows = []
            for cls, r, m in self.edges:
                if r == "HAS_METHOD" and m == mid:
                    for sub in self._walk_down(cls, ("EXTENDS",), 1, 10):
                        if not any(s == sub and hr == "HAS_METHOD" and self._props(hm).get("name") == mname
                                   for s, hr, hm in self.edges):
                            sp = self._props(sub)
                            rows.append([sp.get("file_path"), sp.get("qualified_name"), sub])
            return _FakeResult(rows)
        if "MATCH (sub:Class)-[:EXTENDS*1..10]->(:Class)-[:HAS_METHOD]->(m)" in q:
            files = set(params.get("files") or ())
            rows = []
            for cid, e in self.entities.items():
                if self._has_label(cid, "Class") and e["props"].get("file_path") in files:
                    for sup in self._walk_up(cid, ("EXTENDS",), 1, 10):
                        for s, r, m in self.edges:
                            if s == sup and r == "HAS_METHOD":
                                rows.append([cid, e["props"]["file_path"], e["props"].get("qualified_name"),
                                             self._props(m).get("name")])
            return _FakeResult(rows)
        if "MATCH (sub:Class)-[:HAS_METHOD]->(m)" in q:
            files = set(params.get("files") or ())
            return _FakeResult([
                [cid, self._props(cid).get("file_path"), self._props(cid).get("qualified_name"),
                 self._props(m).get("name")]
                for cid in self.entities if self._has_label(cid, "Class") and self._props(cid).get("file_path") in files
                for s, r, m in self.edges if s == cid and r == "HAS_METHOD"
            ])
        if "MATCH (t:Entity {id: id}) WHERE t.is_test = true" in q:
            if "RETURN t.id LIMIT 1" in q:
                hits = [[nid] for nid in ids if self._props(nid).get("is_test") is True]
                return _FakeResult(hits[:1])
            return _FakeResult([
                [self._props(nid).get("test_ids")]
                for nid in ids if self._props(nid).get("is_test") is True
            ])
        if "MATCH (m:Module) WHERE m.path = id" in q:
            return _FakeResult([])
        if f"OR ()-[:{test_impact.COVERS}]->(n)" in q:
            covered_ids = {dst for _, rel, dst in self.edges if rel == test_impact.COVERS}
            return _FakeResult([[nid] for nid in ids if nid in covered_ids])
        if f"MATCH (t)-[:{test_impact.COVERS}]->(f:Entity {{id: id}}) RETURN DISTINCT t.test_ids" in q:
            return _FakeResult([
                [self._props(src).get("test_ids")]
                for fid in ids for src, rel, dst in self.edges
                if rel == test_impact.COVERS and dst == fid
            ])
        if f"MATCH ()-[:{test_impact.COVERS}]->(n:Entity)" in q:
            return _FakeResult([[dst] for _, rel, dst in self.edges if rel == test_impact.COVERS])
        if "MATCH (m:Entity {id: id}) WHERE m.is_test = true" in q:
            return _FakeResult([])
        if "WHERE (n.file_path = $p OR n.file = $p) AND n.line_start > 0" in q:
            p = params.get("p")
            return _FakeResult([
                [nid, e["props"].get("name"), next(iter(e["labels"] - {"Entity", "Embeddable"}), "Entity"),
                 e["props"].get("line_start"), e["props"].get("line_end")]
                for nid, e in self.entities.items()
                if e["props"].get("file_path") == p and (e["props"].get("line_start") or 0) > 0
            ])
        if ("HAS_FUNCTION|HAS_METHOD|HAS_PROCEDURE|HAS_TYPE" in q
                or "HAS_NESTED_TYPE*1..3" in q
                or "MATCH (n)-[:DEFINED_IN]->(f)" in q
                or "MATCH (f)-[:DEFINES]->(n)" in q):
            return _FakeResult([])
        if "WHERE n._import_time = true" in q:
            return _FakeResult([])
        raise AssertionError(f"Unhandled query in _MiniTestGraph: {q}")


def _build_1399_stub_graph():
    """Build a graph mirroring per-test coverage with test classes, base classes, nested helpers,
    a per-class test class, and a regular non-test class."""
    entities: dict[str, dict] = {}
    edges: list[tuple[str, str, str]] = []

    def add_cls(nid, path, qn, *, is_test=False, test_ids=None):
        entities[nid] = {
            "labels": {"Class", "Entity"},
            "props": {"id": nid, "name": qn.rsplit(".", 1)[-1], "file_path": path,
                      "qualified_name": qn, "is_test": is_test, "test_ids": test_ids},
        }

    def add_fn(nid, name, path, lo, hi, qn, *, cls=None, parent_fn=None, is_test=False, test_ids=None, method=True):
        entities[nid] = {
            "labels": {"Method" if method else "Function", "Entity"},
            "props": {"id": nid, "name": name, "file_path": path, "line_start": lo, "line_end": hi,
                      "qualified_name": qn, "is_test": is_test, "test_ids": test_ids},
        }
        if cls:
            edges.append((cls, "HAS_METHOD", nid))
        if parent_fn:
            edges.append((parent_fn, "HAS_NESTED_FUNCTION", nid))

    # tests/test_suite.py: TestAlpha (per-test recorded), TestBeta (unrelated in same file)
    p_suite = "tests/test_suite.py"
    c_alpha = "py://p/module/tests.test_suite.class.TestAlpha"
    add_cls(c_alpha, p_suite, "tests.test_suite.TestAlpha", is_test=False)
    m_setup = "py://p/module/tests.test_suite.class.TestAlpha.method.setup_class()"
    m_teardown = "py://p/module/tests.test_suite.class.TestAlpha.method.teardown_class()"
    m_helper = "py://p/module/tests.test_suite.class.TestAlpha.method.helper()"
    m_inner = "py://p/module/tests.test_suite.class.TestAlpha.method.setup_class.func.make()"
    m_ta = "py://p/module/tests.test_suite.class.TestAlpha.method.test_a()"
    m_tb = "py://p/module/tests.test_suite.class.TestAlpha.method.test_b()"
    m_tnew = "py://p/module/tests.test_suite.class.TestAlpha.method.test_new()"
    add_fn(m_setup, "setup_class", p_suite, 2, 6, "tests.test_suite.TestAlpha.setup_class", cls=c_alpha)
    add_fn(m_inner, "make", p_suite, 3, 4, "tests.test_suite.TestAlpha.setup_class.make",
           parent_fn=m_setup, method=False)
    add_fn(m_teardown, "teardown_class", p_suite, 8, 9, "tests.test_suite.TestAlpha.teardown_class", cls=c_alpha)
    add_fn(m_helper, "helper", p_suite, 11, 12, "tests.test_suite.TestAlpha.helper", cls=c_alpha)
    add_fn(m_ta, "test_a", p_suite, 14, 15, "tests.test_suite.TestAlpha.test_a",
           cls=c_alpha, is_test=True, test_ids=[f"{p_suite}::TestAlpha::test_a"])
    add_fn(m_tb, "test_b", p_suite, 17, 18, "tests.test_suite.TestAlpha.test_b",
           cls=c_alpha, is_test=True, test_ids=[f"{p_suite}::TestAlpha::test_b"])
    add_fn(m_tnew, "test_new", p_suite, 20, 21, "tests.test_suite.TestAlpha.test_new", cls=c_alpha)

    c_beta = "py://p/module/tests.test_suite.class.TestBeta"
    add_cls(c_beta, p_suite, "tests.test_suite.TestBeta", is_test=False)
    m_beta = "py://p/module/tests.test_suite.class.TestBeta.method.test_beta()"
    add_fn(m_beta, "test_beta", p_suite, 25, 26, "tests.test_suite.TestBeta.test_beta",
           cls=c_beta, is_test=True, test_ids=[f"{p_suite}::TestBeta::test_beta"])

    # tests/test_other.py: unrelated test in the same folder
    p_other = "tests/test_other.py"
    f_other = "py://p/module/tests.test_other.func.test_other()"
    add_fn(f_other, "test_other", p_other, 1, 2, "tests.test_other.test_other",
           is_test=True, test_ids=[f"{p_other}::test_other"], method=False)
    edges.append((f_other, "CALLS", m_helper))  # test_other also calls TestAlpha.helper

    # Cross-file multi-hop inheritance: Base (tests/base.py) -> Mid (tests/mid.py) -> TestChild (tests/sub/test_child.py)
    p_base, p_mid, p_child = "tests/base.py", "tests/mid.py", "tests/sub/test_child.py"
    c_base = "py://p/module/tests.base.class.Base"
    c_mid = "py://p/module/tests.mid.class.Mid"
    c_child = "py://p/module/tests.sub.test_child.class.TestChild"
    add_cls(c_base, p_base, "tests.base.Base", is_test=False)
    add_cls(c_mid, p_mid, "tests.mid.Mid", is_test=False)
    add_cls(c_child, p_child, "tests.sub.test_child.TestChild", is_test=False)
    edges.append((c_mid, "EXTENDS", c_base))
    edges.append((c_child, "EXTENDS", c_mid))
    m_base_setup = "py://p/module/tests.base.class.Base.method.setup_class()"
    m_base_async = "py://p/module/tests.base.class.Base.method.asyncSetUp()"
    m_child_t1 = "py://p/module/tests.sub.test_child.class.TestChild.method.test_one()"
    m_child_t2 = "py://p/module/tests.sub.test_child.class.TestChild.method.test_two()"
    add_fn(m_base_setup, "setup_class", p_base, 2, 4, "tests.base.Base.setup_class", cls=c_base)
    add_fn(m_base_async, "asyncSetUp", p_base, 6, 8, "tests.base.Base.asyncSetUp", cls=c_base)
    add_fn(m_child_t1, "test_one", p_child, 4, 5, "tests.sub.test_child.TestChild.test_one",
           cls=c_child, is_test=True, test_ids=[f"{p_child}::TestChild::test_one"])
    add_fn(m_child_t2, "test_two", p_child, 7, 8, "tests.sub.test_child.TestChild.test_two",
           cls=c_child, is_test=True, test_ids=[f"{p_child}::TestChild::test_two"])

    # Inherited test method: BaseWithTest.test_inh -> TestSubOnlySetup (overrides setup_class only) & TestSubSibling
    p_inh_base, p_inh_sub = "tests/inh_base.py", "tests/test_inh_sub.py"
    c_inh_base = "py://p/module/tests.inh_base.class.BaseWithTest"
    c_inh_sub = "py://p/module/tests.test_inh_sub.class.TestSubOnlySetup"
    add_cls(c_inh_base, p_inh_base, "tests.inh_base.BaseWithTest", is_test=False)
    add_cls(c_inh_sub, p_inh_sub, "tests.test_inh_sub.TestSubOnlySetup", is_test=False)
    edges.append((c_inh_sub, "EXTENDS", c_inh_base))
    m_inh_test = "py://p/module/tests.inh_base.class.BaseWithTest.method.test_inh()"
    m_inh_sub_setup = "py://p/module/tests.test_inh_sub.class.TestSubOnlySetup.method.setup_class()"
    add_fn(m_inh_test, "test_inh", p_inh_base, 2, 3, "tests.inh_base.BaseWithTest.test_inh",
           cls=c_inh_base, is_test=True,
           test_ids=[f"{p_inh_sub}::TestSubOnlySetup::test_inh", "tests/test_inh_sib.py::TestSib::test_inh"])
    add_fn(m_inh_sub_setup, "setup_class", p_inh_sub, 4, 5, "tests.test_inh_sub.TestSubOnlySetup.setup_class",
           cls=c_inh_sub)

    # Per-class recorded test class (k.is_test = true)
    p_per_cls = "tests/test_per_class.py"
    c_per_cls = "py://p/module/tests.test_per_class.class.TestWhole"
    add_cls(c_per_cls, p_per_cls, "tests.test_per_class.TestWhole", is_test=True,
            test_ids=[f"{p_per_cls}::TestWhole"])
    add_fn("py://p/module/tests.test_per_class.class.TestWhole.method.helper()", "helper", p_per_cls, 2, 3,
           "tests.test_per_class.TestWhole.helper", cls=c_per_cls)

    # Regular non-test class with no test methods in its hierarchy
    p_prod = "pkg/util.py"
    c_prod = "py://p/module/pkg.util.class.Helper"
    add_cls(c_prod, p_prod, "pkg.util.Helper", is_test=False)
    add_fn("py://p/module/pkg.util.class.Helper.method.work()", "work", p_prod, 2, 3, "pkg.util.Helper.work", cls=c_prod)
    add_fn("py://p/module/pkg.util.class.Helper.method.used()", "used", p_prod, 5, 6, "pkg.util.Helper.used", cls=c_prod)
    edges.append((m_ta, test_impact.COVERS, "py://p/module/pkg.util.class.Helper.method.used()"))
    # First test ran setup_class once (test_b did not get COVERS on setup_class)
    edges.append((m_ta, test_impact.COVERS, m_setup))

    modules = {
        "py://p/module/tests.test_suite": p_suite,
        "py://p/module/tests.test_other": p_other,
        "py://p/module/tests.base": p_base,
        "py://p/module/tests.mid": p_mid,
        "py://p/module/tests.sub.test_child": p_child,
        "py://p/module/tests.inh_base": p_inh_base,
        "py://p/module/tests.test_inh_sub": p_inh_sub,
        "py://p/module/tests.test_per_class": p_per_cls,
        "py://p/module/pkg.util": p_prod,
    }
    return _MiniTestGraph(entities, edges, modules)


def test_per_test_class_non_test_methods_select_class_and_subclass_tests_only():
    """Issue #1399: editing setup_class / teardown_class / helper / nested helper on a per-test
    class or its base class selects the tests of that class and its subclasses, never widening
    to the whole folder."""
    g = _build_1399_stub_graph()
    alpha_tests = ["tests/test_suite.py::TestAlpha::test_a", "tests/test_suite.py::TestAlpha::test_b"]

    # setup_class (covered only by test_a): must select BOTH test_a and test_b, not TestBeta or test_other
    sel = test_impact.select_tests(g, {"tests/test_suite.py": [(2, 2)]})
    assert sorted(sel.tests) == alpha_tests and sel.uncovered == []

    # nested function inside setup_class: selects TestAlpha's tests, not uncovered / folder
    sel = test_impact.select_tests(g, {"tests/test_suite.py": [(3, 4)]})
    assert sorted(sel.tests) == alpha_tests and sel.uncovered == []

    # teardown_class (uncovered): selects TestAlpha's tests, not TestBeta / test_other / uncovered
    sel = test_impact.select_tests(g, {"tests/test_suite.py": [(8, 9)]})
    assert sorted(sel.tests) == alpha_tests and sel.uncovered == []

    # helper method also called via CALLS by test_other: unions TestAlpha's tests and test_other
    sel = test_impact.select_tests(g, {"tests/test_suite.py": [(11, 12)]})
    assert sorted(sel.tests) == sorted([*alpha_tests, "tests/test_other.py::test_other"]) and sel.uncovered == []

    # new test method in TestAlpha (not yet is_test=true): selects only test_new, not test_a / test_b
    sel = test_impact.select_tests(g, {"tests/test_suite.py": [(20, 21)]})
    assert sorted(sel.tests) == ["tests/test_suite.py::TestAlpha::test_new"]

    # cross-file multi-hop inheritance: Base (no direct tests) -> Mid -> TestChild
    child_tests = ["tests/sub/test_child.py::TestChild::test_one", "tests/sub/test_child.py::TestChild::test_two"]
    for line in (2, 6):  # setup_class and asyncSetUp
        sel = test_impact.select_tests(g, {"tests/base.py": [(line, line)]})
        assert sorted(sel.tests) == child_tests and sel.uncovered == []

    # subclass overriding setup_class while inheriting test_inh from BaseWithTest:
    # selects TestSubOnlySetup::test_inh, not sibling TestSib
    sel = test_impact.select_tests(g, {"tests/test_inh_sub.py": [(4, 5)]})
    assert sorted(sel.tests) == ["tests/test_inh_sub.py::TestSubOnlySetup::test_inh"] and sel.uncovered == []

    # per-class recorded class (k.is_test = true) remains unchanged
    sel = test_impact.select_tests(g, {"tests/test_per_class.py": [(2, 3)]})
    assert sorted(sel.tests) == ["tests/test_per_class.py::TestWhole"]

    # regular non-test class with no test methods in its hierarchy still falls through normally
    sel = test_impact.select_tests(g, {"pkg/util.py": [(2, 3)]})
    assert sel.tests == {} and sel.uncovered == ["py://p/module/pkg.util.class.Helper.method.work()"]


def test_class_helper_dynamic_importers_listed_inheritance_and_edge_branches(tmp_path):
    """Regressions for CodeRabbit #1/#2 and edge branches in _class_tests / select_tests:
    - unmeasured base helper imported dynamically (no CALLS edge) still selects importing tests;
    - listed.by_node[mid] is unioned with recorded test_ids for marked superclass & direct methods;
    - diamond inheritance, overridden superclass tests, bad QN, non-Python classes, duplicate tids,
      cross-project subclasses, nested functions in test methods, and _CLASS_LEVEL classes."""
    entities: dict[str, dict] = {}
    edges: list[tuple[str, str, str]] = []
    modules: dict[str, str] = {}

    def add_mod(mid, path):
        entities[mid] = {"labels": {"Module", "Entity"}, "props": {"id": mid, "path": path}}
        modules[mid] = path

    def add_cls(nid, path, qn, *, is_test=False, test_ids=None):
        entities[nid] = {
            "labels": {"Class", "Entity"},
            "props": {"id": nid, "name": qn.rsplit(".", 1)[-1], "file_path": path,
                      "qualified_name": qn, "is_test": is_test, "test_ids": test_ids},
        }

    def add_fn(nid, name, path, lo, hi, qn, *, cls=None, parent_fn=None, is_test=False, test_ids=None, method=True):
        entities[nid] = {
            "labels": {"Method" if method else "Function", "Entity"},
            "props": {"id": nid, "name": name, "file_path": path, "line_start": lo, "line_end": hi,
                      "qualified_name": qn, "is_test": is_test, "test_ids": test_ids},
        }
        if cls:
            edges.append((cls, "HAS_METHOD", nid))
        if parent_fn:
            edges.append((parent_fn, "HAS_NESTED_FUNCTION", nid))

    # 1. Dynamic caller outside hierarchy on unmeasured base module (CodeRabbit #1)
    p_dbase, p_dsub, p_dcall = "tests/dyn_base.py", "tests/test_dyn_sub.py", "tests/test_dyn_caller.py"
    m_dbase, m_dsub, m_dcall = ("py://p/module/tests.dyn_base", "py://p/module/tests.test_dyn_sub",
                                "py://p/module/tests.test_dyn_caller")
    add_mod(m_dbase, p_dbase)
    add_mod(m_dsub, p_dsub)
    add_mod(m_dcall, p_dcall)
    edges.append((m_dcall, "IMPORTS", m_dbase))

    c_dbase = "py://p/module/tests.dyn_base.class.DynBase"
    c_dsub = "py://p/module/tests.test_dyn_sub.class.TestDynSub"
    add_cls(c_dbase, p_dbase, "tests.dyn_base.DynBase")
    add_cls(c_dsub, p_dsub, "tests.test_dyn_sub.TestDynSub")
    edges.append((c_dsub, "EXTENDS", c_dbase))
    f_dhelper = "py://p/module/tests.dyn_base.class.DynBase.method.dyn_helper()"
    add_fn(f_dhelper, "dyn_helper", p_dbase, 2, 3, "tests.dyn_base.DynBase.dyn_helper", cls=c_dbase)
    add_fn("py://p/module/tests.test_dyn_sub.class.TestDynSub.method.test_sub()", "test_sub", p_dsub, 2, 3,
           "tests.test_dyn_sub.TestDynSub.test_sub", cls=c_dsub, is_test=True,
           test_ids=[f"{p_dsub}::TestDynSub::test_sub"])
    add_fn("py://p/module/tests.test_dyn_caller.func.test_dynamic()", "test_dynamic", p_dcall, 2, 3,
           "tests.test_dyn_caller.test_dynamic", is_test=True,
           test_ids=[f"{p_dcall}::test_dynamic"], method=False)
    # Unlisted/dead caller calling dyn_helper (exercising _runnable filter falsy branch)
    f_gone = "py://p/module/tests.test_gone.func.test_gone()"
    add_fn(f_gone, "test_gone", "tests/test_gone.py", 1, 2, "tests.test_gone.test_gone",
           is_test=True, test_ids=["tests/test_gone.py::test_gone"], method=False)
    edges.append((f_gone, "CALLS", f_dhelper))

    # 2. Marked superclass test + newly listed subclass ID in listed.by_node[mid] (CodeRabbit #2),
    #    plus direct marked method with empty recorded test_ids + listed.by_node, override, and bad QN.
    p_sbase, p_snew, p_sover, p_sbad = (
        "tests/sup_base.py", "tests/test_sup_new.py", "tests/test_sup_over.py", "pkg/sup_bad.py")
    c_sbase = "py://p/module/tests.sup_base.class.SupBase"
    c_snew = "py://p/module/tests.test_sup_new.class.TestSupNew"
    c_sover = "py://p/module/tests.test_sup_over.class.TestSupOver"
    c_sbad = "py://p/module/pkg.sup_bad.class.TestSupBad"
    add_cls(c_sbase, p_sbase, "tests.sup_base.SupBase")
    add_cls(c_snew, p_snew, "tests.test_sup_new.TestSupNew")
    add_cls(c_sover, p_sover, "tests.test_sup_over.TestSupOver")
    add_cls(c_sbad, p_sbad, "wrong_mod.TestSupBad")
    edges.append((c_snew, "EXTENDS", c_sbase))
    edges.append((c_sover, "EXTENDS", c_sbase))
    edges.append((c_sbad, "EXTENDS", c_sbase))

    m_sup_inh = "py://p/module/tests.sup_base.class.SupBase.method.test_inh()"
    add_fn(m_sup_inh, "test_inh", p_sbase, 2, 3, "tests.sup_base.SupBase.test_inh",
           cls=c_sbase, is_test=True, test_ids=[f"{p_snew}::TestSupNew::test_old_only"])
    add_fn("py://p/module/tests.test_sup_new.class.TestSupNew.method.setup_class()", "setup_class",
           p_snew, 2, 3, "tests.test_sup_new.TestSupNew.setup_class", cls=c_snew)
    add_fn("py://p/module/tests.test_sup_new.class.TestSupNew.method.test_marked_listed()", "test_marked_listed",
           p_snew, 5, 6, "tests.test_sup_new.TestSupNew.test_marked_listed",
           cls=c_snew, is_test=True, test_ids=[])
    add_fn("py://p/module/tests.test_sup_over.class.TestSupOver.method.setup_class()", "setup_class",
           p_sover, 2, 3, "tests.test_sup_over.TestSupOver.setup_class", cls=c_sover)
    add_fn("py://p/module/tests.test_sup_over.class.TestSupOver.method.test_inh()", "test_inh",
           p_sover, 5, 6, "tests.test_sup_over.TestSupOver.test_inh",
           cls=c_sover, is_test=True, test_ids=[f"{p_sover}::TestSupOver::test_inh"])
    add_fn("py://p/module/pkg.sup_bad.class.TestSupBad.method.setup_class()", "setup_class",
           p_sbad, 2, 3, "pkg.sup_bad.TestSupBad.setup_class", cls=c_sbad)

    # 3. Diamond inheritance + duplicate tids + cross-project sub + nested function in m_is_test=True
    p_dia = "tests/test_dia.py"
    c_dia_b = "py://p/module/tests.test_dia.class.DiaBase"
    c_dia_l = "py://p/module/tests.test_dia.class.DiaLeft"
    c_dia_r = "py://p/module/tests.test_dia.class.DiaRight"
    c_dia_c = "py://p/module/tests.test_dia.class.TestDiaChild"
    c_dia_other = "py://other/module/tests.test_dia.class.ForeignSub"
    for cid, qn in [(c_dia_b, "tests.test_dia.DiaBase"), (c_dia_l, "tests.test_dia.DiaLeft"),
                    (c_dia_r, "tests.test_dia.DiaRight"), (c_dia_c, "tests.test_dia.TestDiaChild"),
                    (c_dia_other, "tests.test_dia.ForeignSub")]:
        add_cls(cid, p_dia, qn)
    edges.extend([
        (c_dia_l, "EXTENDS", c_dia_b), (c_dia_r, "EXTENDS", c_dia_b),
        (c_dia_c, "EXTENDS", c_dia_l), (c_dia_c, "EXTENDS", c_dia_r),
        (c_dia_other, "EXTENDS", c_dia_b),
    ])
    add_fn("py://p/module/tests.test_dia.class.DiaBase.method.helper()", "helper", p_dia, 2, 3,
           "tests.test_dia.DiaBase.helper", cls=c_dia_b)
    add_fn("py://p/module/tests.test_dia.class.TestDiaChild.method.test_dia()", "test_dia", p_dia, 5, 6,
           "tests.test_dia.TestDiaChild.test_dia", cls=c_dia_c, is_test=True,
           test_ids=[f"{p_dia}::TestDiaChild::test_dia", f"{p_dia}::TestDiaChild::test_dia"])
    add_fn("py://p/module/tests.test_dia.class.DiaLeft.method.test_shared()", "test_shared", p_dia, 8, 9,
           "tests.test_dia.DiaLeft.test_shared", cls=c_dia_l, is_test=True,
           test_ids=[f"{p_dia}::TestDiaChild::test_dia"])

    # 4. per_class (k.is_test=True) with duplicate tids, nested fn in m_is_test=True, C# _CLASS_LEVEL,
    #    and a k.is_test=True subclass extending a non-test base
    p_cs = "tests/TestWhole.cs"
    c_cs = "cs://p/TestWhole"
    add_cls(c_cs, p_cs, "TestWhole", is_test=True, test_ids=[f"{p_cs}::TestWhole", f"{p_cs}::TestWhole"])
    add_fn("cs://p/TestWhole.helper()", "helper", p_cs, 2, 3, "TestWhole.helper", cls=c_cs)
    m_cs_test = "cs://p/TestWhole.TestOne()"
    add_fn(m_cs_test, "TestOne", p_cs, 5, 8, "TestWhole.TestOne", cls=c_cs, is_test=True,
           test_ids=[f"{p_cs}::TestWhole"])
    add_fn("cs://p/TestWhole.TestOne.inner()", "inner", p_cs, 6, 7, "TestWhole.TestOne.inner",
           parent_fn=m_cs_test, method=False)
    edges.append((m_cs_test, test_impact.COVERS, "cs://p/TestWhole.TestOne.inner()"))

    p_psub = "tests/test_per_sub.py"
    c_pbase = "py://p/module/tests.test_per_sub.class.PlainBase"
    c_psub = "py://p/module/tests.test_per_sub.class.TestPerClassSub"
    add_cls(c_pbase, p_psub, "tests.test_per_sub.PlainBase")
    add_cls(c_psub, p_psub, "tests.test_per_sub.TestPerClassSub", is_test=True,
            test_ids=[f"{p_psub}::TestPerClassSub"])
    edges.append((c_psub, "EXTENDS", c_pbase))
    add_fn("py://p/module/tests.test_per_sub.class.PlainBase.method.helper()", "helper", p_psub, 2, 3,
           "tests.test_per_sub.PlainBase.helper", cls=c_pbase)

    # 5. Non-Python class (skips _supertypes)
    p_java = "pkg/Plain.java"
    c_java = "java://p/pkg.Plain"
    add_cls(c_java, p_java, "pkg.Plain")
    add_fn("java://p/pkg.Plain.work()", "work", p_java, 2, 3, "pkg.Plain.work", cls=c_java)

    # 6. 8-hop subclass chain (exhausts range(8) without breaking)
    p_chain = "tests/test_chain.py"
    c_prev = "py://p/module/tests.test_chain.class.Chain0"
    add_cls(c_prev, p_chain, "tests.test_chain.Chain0")
    add_fn("py://p/module/tests.test_chain.class.Chain0.method.helper()", "helper", p_chain, 2, 3,
           "tests.test_chain.Chain0.helper", cls=c_prev)
    for idx in range(1, 9):
        c_cur = f"py://p/module/tests.test_chain.class.Chain{idx}"
        add_cls(c_cur, p_chain, f"tests.test_chain.Chain{idx}")
        edges.append((c_cur, "EXTENDS", c_prev))
        c_prev = c_cur
    add_fn("py://p/module/tests.test_chain.class.Chain8.method.test_deep()", "test_deep", p_chain, 20, 21,
           "tests.test_chain.Chain8.test_deep", cls=c_prev, is_test=True,
           test_ids=[f"{p_chain}::Chain8::test_deep"])

    g = _MiniTestGraph(entities, edges, modules)

    # Dynamic caller + subclass both selected, dead/unlisted caller dropped
    sel = test_impact.select_tests(
        g, {p_dbase: [(2, 3)]},
        test_list=[f"{p_dsub}::TestDynSub::test_sub", f"{p_dcall}::test_dynamic"],
        project="p",
    )
    assert sorted(sel.tests) == [f"{p_dcall}::test_dynamic", f"{p_dsub}::TestDynSub::test_sub"]

    # Marked superclass test + newly listed subclass ID & direct marked method with empty test_ids
    sel = test_impact.select_tests(
        g, {p_snew: [(2, 3)]},
        test_list=[f"{p_snew}::TestSupNew::test_inh", f"{p_snew}::TestSupNew::test_marked_listed"],
        project="p",
    )
    assert sorted(sel.tests) == [f"{p_snew}::TestSupNew::test_inh", f"{p_snew}::TestSupNew::test_marked_listed"]

    # Overridden test in subclass uses subclass's own test, not superclass's
    sel = test_impact.select_tests(g, {p_sover: [(2, 3)]}, project="p")
    assert sorted(sel.tests) == [f"{p_sover}::TestSupOver::test_inh"]

    # Bad QN class skips prefix match cleanly
    sel = test_impact.select_tests(g, {p_sbad: [(2, 3)]}, project="p")
    assert sel.tests == {}

    # Diamond inheritance deduplicates hierarchy and tids, ignores cross-project ForeignSub
    sel = test_impact.select_tests(g, {p_dia: [(2, 3)]}, project="p")
    assert sorted(sel.tests) == [f"{p_dia}::TestDiaChild::test_dia"]

    # C# _CLASS_LEVEL non-test helper + nested fn inside m_is_test=True (all_classes empty)
    sel = test_impact.select_tests(g, {p_cs: [(2, 3)]}, project="p")
    assert sorted(sel.tests) == [f"{p_cs}::TestWhole"]
    sel = test_impact.select_tests(g, {p_cs: [(6, 7)]}, project="p")
    assert sorted(sel.tests) == [f"{p_cs}::TestWhole"]
    sel = test_impact.select_tests(g, {p_psub: [(2, 3)]}, project="p")
    assert sorted(sel.tests) == [f"{p_psub}::TestPerClassSub"]

    # Non-Python class skips _supertypes and falls through uncovered
    sel = test_impact.select_tests(g, {p_java: [(2, 3)]}, project="p")
    assert sel.tests == {} and sel.uncovered == ["java://p/pkg.Plain.work()"]

    # 8-hop subclass chain reaches Chain8 through range(8) loop
    sel = test_impact.select_tests(g, {p_chain: [(2, 3)]}, project="p")
    assert sorted(sel.tests) == [f"{p_chain}::Chain8::test_deep"]

    # Unplaced (deleted/renamed) non-test helper on a test class selects its class's tests
    from auryn.core import impact
    from auryn.core.impact import DiffSides

    rpath = tmp_path / "unplaced_repo"
    rpath.mkdir()
    p_unp = "tests/test_unp.py"
    (rpath / "tests").mkdir()
    f_unp = rpath / p_unp
    f_unp.write_text("class TestUnp:\n    def old_helper(self):\n        return 1\n"
                     "    def test_ok(self):\n        assert True\n")
    repo = git.Repo.init(str(rpath), initial_branch="main")
    actor = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    c1 = repo.index.commit("base", author=actor, committer=actor).hexsha
    f_unp.write_text("class TestUnp:\n    x = 1\n    def test_ok(self):\n        assert True\n")
    repo.git.add(A=True)
    c2 = repo.index.commit("del", author=actor, committer=actor).hexsha
    diff = impact.git_diff(str(rpath), c1, c2)

    u_ents: dict[str, dict] = {}
    u_edges: list[tuple[str, str, str]] = []
    u_ents["py://p"] = {"labels": {"Project", "Entity"},
                        "props": {"id": "py://p", "name": "p", "repo_uri": str(rpath),
                                  "base_commit": c1, "dirty_paths": None, "commit_sha": c1}}
    c_unp = "py://p/module/tests.test_unp.class.TestUnp"
    u_ents[c_unp] = {"labels": {"Class", "Entity"},
                     "props": {"id": c_unp, "name": "TestUnp", "file_path": p_unp,
                               "qualified_name": "tests.test_unp.TestUnp", "is_test": False, "test_ids": None}}
    m_old = "py://p/module/tests.test_unp.class.TestUnp.method.old_helper()"
    m_ok = "py://p/module/tests.test_unp.class.TestUnp.method.test_ok()"
    u_ents[m_old] = {"labels": {"Method", "Entity"},
                     "props": {"id": m_old, "name": "old_helper", "file_path": p_unp, "line_start": 2, "line_end": 3,
                               "qualified_name": "tests.test_unp.TestUnp.old_helper", "is_test": False, "test_ids": None}}
    u_ents[m_ok] = {"labels": {"Method", "Entity"},
                    "props": {"id": m_ok, "name": "test_ok", "file_path": p_unp, "line_start": 4, "line_end": 5,
                              "qualified_name": "tests.test_unp.TestUnp.test_ok", "is_test": True,
                              "test_ids": [f"{p_unp}::TestUnp::test_ok"]}}
    u_edges.extend([(c_unp, "HAS_METHOD", m_old), (c_unp, "HAS_METHOD", m_ok)])
    g_unp = _MiniTestGraph(u_ents, u_edges, {})
    sel = test_impact.select_tests(
        g_unp, {p_unp: [(2, 2)]}, source_root=str(rpath), old_root=test_impact._git_reader(str(rpath), c1),
        project="p", repo=str(rpath), sides=DiffSides(diff, base=c1, head=c2),
    )
    assert "changed test (method of a test class)" in sel.tests[f"{p_unp}::TestUnp::test_ok"]


def test_per_test_class_setup_class_and_inherited_helpers_real_graph(graph, tmp_path):
    """Integration (#1399): real Python ingest + per-test coverage recording where a test class
    and its base class have setup_class, teardown_class, asyncSetUp, and helper methods."""
    files = {
        "pkg/__init__.py": "",
        "pkg/calc.py": "def add(a, b):\n    return a + b\n",
        "tests/__init__.py": "",
        "tests/base.py": (
            "class BaseSuite:\n"
            "    @classmethod\n"
            "    def setup_class(cls):\n"
            "        def make():\n"
            "            return 10\n"
            "        cls.base = make()\n\n"
            "    async def asyncSetUp(self):\n"
            "        self.ready = True\n"
        ),
        "tests/mid.py": (
            "from tests.base import BaseSuite\n\n\n"
            "class MidSuite(BaseSuite):\n"
            "    pass\n"
        ),
        "tests/sub/__init__.py": "",
        "tests/sub/test_calc.py": (
            "from pkg.calc import add\nfrom tests.mid import MidSuite\n\n\n"
            "class TestCalc(MidSuite):\n"
            "    @classmethod\n"
            "    def setup_class(cls):\n"
            "        super().setup_class()\n"
            "        cls.bias = 1\n\n"
            "    @classmethod\n"
            "    def teardown_class(cls):\n"
            "        cls.bias = 0\n\n"
            "    def helper(self, x):\n"
            "        return x + self.bias\n\n"
            "    def test_first(self):\n"
            "        assert add(self.base, self.helper(1)) == 12\n\n"
            "    def test_second(self):\n"
            "        assert add(self.base, 2) == 12\n"
        ),
        "tests/test_unrelated.py": (
            "from pkg.calc import add\n\n\n"
            "def test_unrelated():\n"
            "    assert add(1, 2) == 3\n"
        ),
        "pkg/non_test.py": (
            "class PlainHelper:\n"
            "    def unused_method(self):\n"
            "        return 99\n"
        ),
    }
    root = tmp_path / "proj"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    actor = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("init", author=actor, committer=actor)
    _ingest(graph, root)

    # Record per-test coverage (only pkg/ and test bodies, as --cov=pkg or partial setup coverage)
    cov = {
        "tests/sub/test_calc.py::TestCalc::test_first": {"pkg/calc.py": {2}, "tests/sub/test_calc.py": {9, 16, 19}},
        "tests/sub/test_calc.py::TestCalc::test_second": {"pkg/calc.py": {2}, "tests/sub/test_calc.py": {22}},
        "tests/test_unrelated.py::test_unrelated": {"pkg/calc.py": {2}, "tests/test_unrelated.py": {5}},
    }
    test_impact.ingest_coverage(graph, cov)

    expected = [
        "tests/sub/test_calc.py::TestCalc::test_first",
        "tests/sub/test_calc.py::TestCalc::test_second",
    ]
    # Changing TestCalc.setup_class (covered only by test_first) or teardown_class / helper (uncovered)
    # selects BOTH TestCalc tests and NOT tests/test_unrelated.py
    for lines in [(9, 9), (13, 13), (16, 16)]:
        sel = test_impact.select_tests(graph, {"tests/sub/test_calc.py": [lines]}, str(root))
        assert sorted(sel.tests) == expected and sel.uncovered == []

    # Changing BaseSuite.setup_class, nested make(), or asyncSetUp across files selects TestCalc's tests only
    for lines in [(4, 5), (6, 6), (9, 9)]:
        sel = test_impact.select_tests(graph, {"tests/base.py": [lines]}, str(root))
        assert sorted(sel.tests) == expected and sel.uncovered == []

    # Regular non-test class still reports uncovered
    sel = test_impact.select_tests(graph, {"pkg/non_test.py": [(3, 3)]}, str(root))
    assert sel.tests == {} and len(sel.uncovered) == 1

