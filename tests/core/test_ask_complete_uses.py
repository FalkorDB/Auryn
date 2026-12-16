"""Answers about uses are never shorter than a grep for the name: a short list is shown whole, a long
one names every file on one line, tests get their own line, a signature counts as a use, and a
function's callers answer adds the code that names it without a call edge."""

from __future__ import annotations

from auryn.core import ask as ask_mod


def _graph(graph, n_uses: int = 3, n_tests: int = 1) -> None:
    graph.query("CREATE (:Entity:Struct {id: 'go://p/package/r.struct.Router', name: 'Router', "
                "qualified_name: 'r.Router', file_path: 'r/router.go', line_start: 5})")
    for i in range(n_uses):
        graph.query("CREATE (:Entity:Function {id: $id, name: $n, qualified_name: $n, file_path: $f, line_start: 10, "
                    "source: $src})", {"id": f"go://p/package/u.func.F{i}()", "n": f"F{i}", "f": f"u/f{i}.go",
                                       "src": f"func F{i}(x Router) {{\n  return\n}}"})
    for i in range(n_tests):
        graph.query("CREATE (:Entity:Function {id: $id, name: $n, qualified_name: $n, file_path: $f, line_start: 3, "
                    "source: $src})", {"id": f"go://p/package/u.func.TestF{i}()", "n": f"TestF{i}", "f": f"u/f{i}_test.go",
                                       "src": f"func TestF{i}(t *testing.T) {{\n  var r Router\n}}"})


def test_a_short_list_is_whole_and_tests_have_their_own_line(graph):
    _graph(graph, n_uses=3, n_tests=2)
    answer = ask_mod.ask(graph, "where is Router used")
    for i in range(3):
        assert f"u/f{i}.go:10" in answer, answer  # signature lines count as uses
    assert "10: func F0(x Router) {" in answer
    assert "in tests (2): p/u/f0_test.go:4, p/u/f1_test.go:4" in answer


def test_a_long_list_still_names_every_file(graph):
    _graph(graph, n_uses=30, n_tests=0)
    answer = ask_mod.ask(graph, "where is Router used")
    assert "also in (22):" in answer, answer
    for i in range(30):
        assert f"u/f{i}.go:10" in answer


def test_callers_answer_adds_the_code_that_names_it_without_a_call(graph):
    graph.query(
        """
        CREATE (t:Entity:Function {id: 'go://p/package/a.func.Target()', name: 'Target', qualified_name: 'a.Target',
                                   file_path: 'a/a.go', line_start: 3, source: 'func Target() {\\n}'}),
               (c:Entity:Function {id: 'go://p/package/a.func.Caller()', name: 'Caller', qualified_name: 'a.Caller',
                                   file_path: 'a/b.go', line_start: 7, source: 'func Caller() {\\n  Target()\\n}'}),
               (:Entity:Function {id: 'go://p/package/a.func.Wire()', name: 'Wire', qualified_name: 'a.Wire',
                                  file_path: 'a/c.go', line_start: 20, source: 'func Wire() {\\n  fx.Invoke(Target)\\n}'})
        CREATE (c)-[:CALLS {lines: [8]}]->(t)
        """
    )
    answer = ask_mod.ask(graph, "who calls Target")
    assert "Caller" in answer
    assert "also named outside the callers above (1 sure:" in answer, answer
    assert "p/a/c.go:20" in answer and "21: fx.Invoke(Target)" in answer


def test_a_common_word_elsewhere_is_only_counted_after_callers(graph):
    graph.query(
        """
        CREATE (t:Entity:Function {id: 'go://p/package/a.func.Json()', name: 'Json', qualified_name: 'a.Json',
                                   file_path: 'a/a.go', line_start: 3, source: 'func Json() {\\n}'}),
               (c:Entity:Function {id: 'go://p/package/a.func.Caller()', name: 'Caller', qualified_name: 'a.Caller',
                                   file_path: 'a/b.go', line_start: 7, source: 'func Caller() {\\n  Json()\\n}'}),
               (:Entity:Function {id: 'go://p/package/z.func.Other()', name: 'Other', qualified_name: 'z.Other',
                                  file_path: 'z/z.go', line_start: 9, source: 'func Other() {\\n  r.Json()\\n}'})
        CREATE (c)-[:CALLS {lines: [8]}]->(t)
        """
    )
    answer = ask_mod.ask(graph, "who calls Json")
    assert "1 more function(s) hold the word 'Json' and may be other symbols" in answer, answer
    assert "z/z.go" not in answer
