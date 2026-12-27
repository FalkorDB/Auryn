"""An edit to a Rust function written inside a macro call selects the tests that ran it, not every test
that ran the function holding the call (#1245)."""

from __future__ import annotations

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


def test_coverage_older_than_the_node_never_selects_less(graph, repo):
    """Recorded before the inner function had a node, its lines are credited to the enclosing one."""
    graph.query("MATCH (f {name: 'labels'}) SET f._lo = f.line_start, f.line_start = 0")
    test_impact.ingest_coverage(graph, _COVERAGE, source_root=str(repo))
    graph.query("MATCH (f {name: 'labels'}) SET f.line_start = f._lo")
    assert _select(graph, repo, 4, 4, _OLD.replace("x = 1", "x = 2")) == _ALL
