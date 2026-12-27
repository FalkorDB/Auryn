"""An edit to a Rust function written inside a macro call selects the tests that ran it, not every test
that ran the function holding the call (#1245)."""

from __future__ import annotations

import difflib
import time

import pytest

from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

_OLD = """pub fn register(funcs: &mut Functions) {
    cypher_fn!(funcs, "labels",
        fn labels(runtime, args) {
            let x = 1;
            Ok(x)
        }
    );
    cypher_fn!(funcs, "sin", fn sin(_, args) { Ok(1) });
    done();
}
"""
_PATH = "src/entity.rs"
_START_UP = {1, 2, 7, 9, 10}  # what registering runs: every test
_COVERAGE = {
    "flow/a.py": {_PATH: _START_UP | {3, 4, 5, 6}},
    "flow/b.py": {_PATH: _START_UP | {8}},
    "flow/c.py": {_PATH: _START_UP},
}
_ALL = set(_COVERAGE)


@pytest.fixture
def repo(graph, tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "flow").mkdir()
    for t in _COVERAGE:
        (root / t).write_text("import env\n")
    (root / _PATH).write_text(_OLD)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    return root


def _select(graph, root, lo, hi, new, old=_OLD):
    (root / _PATH).write_text(new)
    sel = test_impact.select_tests(graph, {_PATH: [(lo, hi)]}, source_root=str(root),
                                   old_root=None if old is None else {_PATH: old}.get, test_list=list(_COVERAGE))
    return set(sel.tests)


def test_each_function_is_credited_with_its_own_lines(graph, repo):
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    rows = graph.query("MATCH (t)-[:COVERS]->(f) RETURN f.name, count(t) ORDER BY f.name").result_set
    assert rows == [["labels", 1], ["register", 3], ["sin", 1]]


def test_an_edit_inside_it_selects_the_tests_that_ran_it(graph, repo):
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    assert _select(graph, repo, 4, 4, _OLD.replace("x = 1", "x = 2")) == {"flow/a.py"}
    assert _select(graph, repo, 3, 3, _OLD.replace("labels(runtime,", "labels(rt,")) == {"flow/a.py"}
    # a function on one line
    assert _select(graph, repo, 8, 8, _OLD.replace("Ok(1)", "Ok(2)")) == {"flow/b.py"}


def test_an_edit_of_the_enclosing_function_still_selects_all_its_tests(graph, repo):
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    assert _select(graph, repo, 9, 9, _OLD.replace("done()", "finish()")) == _ALL
    assert _select(graph, repo, 2, 4, _OLD.replace('"labels"', '"tags"').replace("x = 1", "x = 2")) == _ALL
    # a line removed below the inner function is reported at the inner function's last line
    below = _OLD.replace("        }\n    );", "        }\n        , strict\n    );")
    assert _select(graph, repo, 6, 6, _OLD, old=below) == _ALL
    assert _select(graph, repo, 8, 8, _OLD, old=_OLD.replace("    done", "    more();\n    done")) == _ALL
    assert _select(graph, repo, 8, 8, _OLD.replace("Ok(1)", "Ok(2)"), old=None) == _ALL  # can't tell
    # one hunk removes the line above the inner function and edits its first line
    above = _OLD.replace("        fn labels(runtime,", "        strict,\n        fn labels(rt,")
    assert _select(graph, repo, 3, 3, _OLD, old=above) == _ALL
    # the enclosing function's own text, on the inner function's only line
    assert _select(graph, repo, 8, 8, _OLD.replace('"sin"', '"sine"')) == _ALL
    assert _select(graph, repo, 8, 8, _OLD.replace("Ok(1) });", "Ok(1) }, strict);")) == _ALL


def test_an_edit_of_the_enclosing_function_selects_a_test_that_ran_only_an_inner_one(graph, repo):
    """Registering ran before the test was measured: the test still depends on how it was registered."""
    test_impact.ingest_coverage(graph, {"flow/a.py": {_PATH: {4, 5}}, "flow/b.py": {_PATH: _START_UP}},
                                source_root=str(repo))
    assert _select(graph, repo, 9, 9, _OLD.replace("done()", "finish()")) == {"flow/a.py", "flow/b.py"}
    assert _select(graph, repo, 4, 4, _OLD.replace("x = 1", "x = 2")) == {"flow/a.py"}


def test_coverage_older_than_the_node_never_selects_less(graph, repo):
    """Recorded before the inner function had a node, its lines are credited to the enclosing one."""
    graph.query("MATCH (f {name: 'labels'}) SET f._lo = f.line_start, f.line_start = 0")
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    graph.query("MATCH (f {name: 'labels'}) SET f.line_start = f._lo")
    assert _select(graph, repo, 4, 4, _OLD.replace("x = 1", "x = 2")) == _ALL


# The graph's line numbers can be the base commit's while the changed lines are the head's: what changed
# is read from the two texts, not from where the graph says each function is.
_LONG = """pub fn register(funcs: &mut Functions) {
    reg!(
        fn one(rt, args) {
            a();
            b();
            c();
            d();
        }
    );
    reg!(
        fn two(rt, args) { e(); },
        { flag(1); }
    );
    done();
}
"""
_LONG_COVERAGE = {
    "flow/a.py": {_PATH: {1, 2, 10, 13, 14, 4, 5}},
    "flow/b.py": {_PATH: {1, 2, 10, 13, 14, 11}},
    "flow/c.py": {_PATH: {1, 2, 10, 13, 14}},
}


@pytest.fixture
def long_repo(graph, tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "flow").mkdir()
    for t in _LONG_COVERAGE:
        (root / t).write_text("import env\n")
    (root / _PATH).write_text(_LONG)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, _LONG_COVERAGE, source_root=str(root))
    return root


def _select_diff(graph, root, new, old=_LONG):
    """What a diff from `old` to `new` selects, its changed lines as `git diff -U0` gives them."""
    ranges = []
    for tag, _, _, lo, hi in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), False).get_opcodes():
        if tag != "equal":
            ranges.append((lo + 1, hi) if hi > lo else (max(lo, 1), max(lo, 1)))
    (root / _PATH).write_text(new)
    sel = test_impact.select_tests(graph, {_PATH: ranges}, source_root=str(root),
                                   old_root={_PATH: old}.get, test_list=list(_LONG_COVERAGE))
    return set(sel.tests)


def test_an_enclosing_line_moved_into_the_old_lines_of_the_inner_function(graph, long_repo):
    shorter = _LONG.replace("            a();\n            b();\n            c();\n            d();\n", "")
    assert _select_diff(graph, long_repo, shorter) == {"flow/a.py"}
    assert _select_diff(graph, long_repo, shorter.replace("done()", "finish()")) == _ALL
    assert _select_diff(graph, long_repo, shorter.replace("flag(1)", "flag(2)")) == _ALL


def test_an_edit_of_another_inner_function_that_moved_selects_that_ones_tests(graph, long_repo):
    shorter = _LONG.replace("            b();\n            c();\n            d();\n", "")
    assert _select_diff(graph, long_repo, shorter.replace("{ e(); }", "{ f(); }")) == {"flow/a.py", "flow/b.py"}
    longer = _LONG.replace("            d();\n", "            d();\n" * 3)
    assert _select_diff(graph, long_repo, longer.replace("{ e(); }", "{ f(); }")) == {"flow/a.py", "flow/b.py"}


def test_an_argument_after_the_inner_function_is_the_enclosing_functions(graph, long_repo):
    one_line = _LONG.replace("},\n        { flag(1); }", "}, { flag(1); }")
    assert _select_diff(graph, long_repo, one_line.replace("flag(1)", "flag(2)"), old=one_line) == _ALL


def test_a_removed_registration_is_the_enclosing_functions(graph, long_repo):
    """One hunk that removes the end of an inner function and the start of the next."""
    joined = _LONG.replace("            d();\n        }\n    );\n    reg!(\n        fn two(rt, args) { e(); },\n", "        },\n")
    assert _select_diff(graph, long_repo, joined) == _ALL
    gone = _LONG.replace("            d();\n        }\n    );\n    reg!(\n        fn two(rt, args) { e(); },\n        { flag(1); }\n", "        }\n")
    assert _select_diff(graph, long_repo, gone) == _ALL


def test_braces_in_text_do_not_end_the_inner_function(graph, long_repo):
    old = _LONG.replace("b();", """b("}", '}', '\\'', r#"} " }"#, 'life: loop {}); /* } */ // }""")
    assert _select_diff(graph, long_repo, old.replace("c();", "x();"), old=old) == {"flow/a.py"}
    assert _select_diff(graph, long_repo, old.replace("done()", "finish()"), old=old) == _ALL


def test_what_precedes_the_enclosing_function_is_its_own(graph, long_repo):
    """Its visibility or attributes, changed on the line an inner function starts on."""
    old = _LONG.replace("pub fn register(funcs: &mut Functions) {\n    reg!(\n        fn one(rt, args) {\n            a();",
                        "#[cfg(a)] #[doc = stringify!{}] pub fn register(funcs: &mut Functions) { reg!(fn one(rt, args) {\n            a();")
    assert old != _LONG
    for was, now in (("pub fn register", "fn register"), ("cfg(a)", "cfg(b)")):
        assert _select_diff(graph, long_repo, old.replace(was, now).replace("a();", "x();"), old=old) == _ALL


def test_reading_text_left_open_takes_no_longer_than_its_length():
    for part in ('r#"', 'r##"x"#', "/*", '\\"', "'\\x", '"\\', "fn f "):
        started = time.process_time()
        test_impact._rust_parts("fn f() { " + part * 30_000, "f", ["g"])
        assert time.process_time() - started < 2, part


def _forget(graph, name="labels"):
    """As if `name` had no node yet, while coverage is recorded."""
    graph.query("MATCH (f {name: $n}) SET f._lo = f.line_start, f.line_start = 0", {"n": name})


def _known(graph, name="labels"):
    graph.query("MATCH (f {name: $n}) SET f.line_start = f._lo", {"n": name})


def test_a_test_not_recorded_again_since_the_node_exists_is_still_selected(graph, repo):
    both = {"flow/a.py": _COVERAGE["flow/a.py"], "flow/b.py": _COVERAGE["flow/a.py"]}
    _forget(graph)
    test_impact.ingest_coverage(graph, both, source_root=str(repo))
    _known(graph)
    edit = _OLD.replace("x = 1", "x = 2")
    test_impact.ingest_coverage(graph, {"flow/a.py": both["flow/a.py"]}, source_root=str(repo))
    assert _select(graph, repo, 4, 4, edit) == {"flow/a.py", "flow/b.py"}
    # a failed run adds to what the test covered before: that is still from before the node
    test_impact.ingest_coverage(graph, {"flow/b.py": {_PATH: _START_UP}}, source_root=str(repo), failed=["flow/b.py"])
    graph.query("MATCH (t) WHERE t.last_failed SET t.last_failed = false")
    assert _select(graph, repo, 4, 4, edit) == {"flow/a.py", "flow/b.py"}
    test_impact.ingest_coverage(graph, {"flow/b.py": {_PATH: _START_UP}}, source_root=str(repo))
    assert _select(graph, repo, 4, 4, edit) == {"flow/a.py"}


def test_a_resync_keeps_which_functions_were_measured_apart(graph, repo):
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    (repo / _PATH).write_text("// a line above\n" + _OLD)
    ingest.ingest_directory(GraphWriter(graph), str(repo), project_name="proj", deep="off", embed="off")
    old, new = "// a line above\n" + _OLD, "// a line above\n" + _OLD.replace("x = 1", "x = 2")
    assert _select(graph, repo, 5, 5, new, old=old) == {"flow/a.py"}


def test_a_shared_setup_flag_counts_for_the_functions_around_and_inside(graph, repo):
    def run_all(lo, new):
        (repo / _PATH).write_text(new)
        return test_impact.select_tests(graph, {_PATH: [(lo, lo)]}, source_root=str(repo),
                                        old_root={_PATH: _OLD}.get, test_list=list(_COVERAGE)).run_all
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    outside, inside = _OLD.replace("done()", "finish()"), _OLD.replace("x = 1", "x = 2")
    assert run_all(9, outside) == [] and run_all(4, inside) == []
    graph.query("MATCH (f {name: 'labels'}) SET f._order_dependent = true")
    assert run_all(9, outside) == [_PATH]
    # on the enclosing function, it may be from before the inner one had a node
    graph.query("MATCH (f {name: 'labels'}) REMOVE f._order_dependent")
    graph.query("MATCH (f {name: 'register'}) SET f._order_dependent = true")
    assert run_all(4, inside) == [_PATH]


def test_an_enclosing_function_run_only_through_a_changed_inner_one_is_covered(graph, repo):
    test_impact.ingest_coverage(graph, {"flow/a.py": {_PATH: {4, 5}}}, source_root=str(repo))
    (repo / _PATH).write_text(_OLD.replace("x = 1", "x = 2").replace("done()", "finish()"))
    sel = test_impact.select_tests(graph, {_PATH: [(4, 4), (9, 9)]}, source_root=str(repo),
                                   old_root={_PATH: _OLD}.get, test_list=list(_COVERAGE))
    assert set(sel.tests) == {"flow/a.py"} and not sel.uncovered


def test_code_sharing_the_enclosing_functions_first_or_last_line_is_not_the_inner_ones(graph, tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    old = "static Y: u32 = 1; pub fn register() {\n    observe(X);\n    reg!(fn inner() {\n        work(); }); } static X: u32 = 1;\n"
    (root / _PATH).write_text(old)
    (root / "flow").mkdir()
    for t in _COVERAGE:
        (root / t).write_text("import env\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"flow/a.py": {_PATH: {1, 2, 4}}, "flow/b.py": {_PATH: {1, 2}}},
                                source_root=str(root))
    edit = old.replace("work()", "changed()")
    assert _select(graph, root, 4, 4, edit, old=old) == {"flow/a.py"}
    assert _select(graph, root, 4, 4, edit.replace("X: u32 = 1", "X: u32 = 2"), old=old) == {"flow/a.py", "flow/b.py"}


def test_a_line_shared_with_an_inner_function_loses_no_test_of_the_enclosing_one(graph, repo):
    """`cypher_fn!(funcs, "sin", fn sin(_, args) { Ok(1) });`: a run of the line is credited to `sin`."""
    test_impact.ingest_coverage(graph, {"flow/a.py": {_PATH: {8}}, "flow/b.py": {_PATH: {9}}}, source_root=str(repo))
    assert _select(graph, repo, 9, 9, _OLD.replace("done()", "finish()")) == {"flow/a.py", "flow/b.py"}


def test_a_parameter_case_not_recorded_again_is_still_selected(graph, repo, monkeypatch):
    # each write done at once: the edges to rebuild are gone as early as they can be
    monkeypatch.setattr(test_impact._Writer, "put", lambda self, *job: test_impact._write(self.graph, *job))
    (repo / "tests").mkdir()
    (repo / "tests/test_p.py").write_text("def test_x(n):\n    run(n)\n")
    ingest.ingest_directory(GraphWriter(graph), str(repo), project_name="proj", deep="off", embed="off")
    one, two = "tests/test_p.py::test_x[1]", "tests/test_p.py::test_x[2]"
    lines = {_PATH: _START_UP | {4, 5}}
    _forget(graph)
    test_impact.ingest_coverage(graph, {one: lines, two: lines}, source_root=str(repo), complete=True)
    _known(graph)
    test_impact.ingest_coverage(graph, {one: {_PATH: _START_UP}, "flow/a.py": lines}, source_root=str(repo))
    marks = graph.query("MATCH (t)-[c:COVERS]->({name: 'register'}) RETURN t.test_ids[0], c._inner").result_set
    assert dict(map(tuple, marks)) == {"tests/test_p.py::test_x": ["sin"], "flow/a.py": ["labels", "sin"]}
    (repo / _PATH).write_text(_OLD.replace("x = 1", "x = 2"))
    sel = test_impact.select_tests(graph, {_PATH: [(4, 4)]}, source_root=str(repo), old_root={_PATH: _OLD}.get)
    assert "tests/test_p.py::test_x" in sel.tests and "flow/a.py" in sel.tests


def test_inner_functions_that_swap_places_change_the_enclosing_one(graph, tmp_path):
    """Both bodies change too, so each changed line is within a changed inner function."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "flow").mkdir()
    old = "pub fn register() {\n    reg!(fn one() { 1 });\n    reg!(fn two() { 2 });\n    done();\n}\n"
    (root / _PATH).write_text(old)
    for t in _COVERAGE:
        (root / t).write_text("import env\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"flow/a.py": {_PATH: {1, 2, 4}}, "flow/b.py": {_PATH: {1, 3, 4}},
                                        "flow/c.py": {_PATH: {1, 4}}}, source_root=str(root))

    def select(new):
        (root / _PATH).write_text(new)
        return set(test_impact.select_tests(graph, {_PATH: [(2, 2), (3, 3)]}, source_root=str(root),
                                            old_root={_PATH: old}.get, test_list=list(_COVERAGE)).tests)

    in_place = old.replace("{ 1 }", "{ 10 }").replace("{ 2 }", "{ 20 }")
    assert select(in_place) == {"flow/a.py", "flow/b.py"}
    assert select(in_place.replace("one() { 10 }", "X").replace("two() { 20 }", "one() { 10 }")
                  .replace("X", "two() { 20 }")) == _ALL
