"""ask on a where/how question that names no symbol: the functions whose code mentions the question's
words, not a name lookup on one of its plain words ("where are multiline inputs ... parsed" got
"'inputs' matches 4 symbols; call again with one qualified name")."""

from __future__ import annotations

from auryn.core import ask as ask_mod

_READ = """function readSettings(): Settings {
  return {
    colors: splitList('colors', {comment: '#'}),
    sizes: splitList('sizes', {comment: '#'}),
  };
}"""
_SPLIT = """static splitList(name: string, opts?: ListOpts): string[] {
  const raw = getRaw(name);
  return parse(raw, {comment: opts?.comment});
}"""
_TEST = """function testReadSettings() {
  expect(readSettings().colors).toEqual(['red']); // colors sizes comment
}"""


def _graph(graph) -> None:
    graph.query(
        f"""
        CREATE (r:Entity:Function {{id: 'ts://app/module/src/settings.ts.func.readSettings()', name: 'readSettings',
                                    file_path: 'src/settings.ts', line_start: 10, line_end: 15,
                                    signature: 'readSettings(): Settings', source: $read}}),
               (s:Entity:Method {{id: 'ts://lib/module/src/util.ts.class.Util.method.splitList(name,opts)',
                                  name: 'splitList', qualified_name: 'Util.splitList', file_path: 'src/util.ts',
                                  line_start: 30, line_end: 33, source: $split}}),
               (t:Entity:Function {{id: 'ts://app/module/__tests__/settings.test.ts.func.testReadSettings()',
                                    name: 'testReadSettings', file_path: '__tests__/settings.test.ts',
                                    line_start: 1, line_end: 3, source: $test}}),
               (p1:Entity:Property {{id: 'ts://app/module/src/a.ts.iface.A.prop.colors', name: 'colors'}}),
               (p2:Entity:Property {{id: 'ts://app/module/src/b.ts.iface.B.prop.colors', name: 'colors'}}),
               (c:Entity:Function {{id: 'ts://app/module/src/main.ts.func.parseConfig()', name: 'parseConfig',
                                    file_path: 'src/main.ts', line_start: 5, line_end: 9, source: 'x'}}),
               (m:Entity:Function {{id: 'ts://app/module/src/main.ts.func.run()', name: 'run',
                                    file_path: 'src/main.ts', line_start: 20, line_end: 25, source: 'run'}})
        CREATE (r)-[:CALLS {{resolution: 'resolved', lines: [12]}}]->(s),
               (m)-[:CALLS {{resolution: 'resolved', lines: [21]}}]->(c)
        """,
        {"read": _READ, "split": _SPLIT, "test": _TEST},
    )


def test_a_where_question_gets_the_code_that_mentions_its_words(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "where are multiline colors and sizes parsed and comments stripped")
    assert "matches 2 symbols" not in answer, answer  # `colors` is not looked up as a name
    lines = answer.splitlines()
    assert lines[1].startswith("  app/src/settings.ts:10  readSettings(): Settings  [3/"), answer
    assert "      12: colors: splitList('colors', {comment: '#'})," in answer  # the body line, not the declaration
    assert "lib/src/util.ts:30  Util.splitList" in answer
    assert "settings.test.ts" not in answer  # a test is listed only when nothing else matches
    assert "L30  Util.splitList" in answer  # what the first one calls, with its line


def test_how_is_x_handled_is_a_where_question_too(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "how is the comment option handled when parsing")
    assert answer.splitlines()[1].startswith("  lib/src/util.ts:30  Util.splitList"), answer


def test_a_where_question_that_names_a_function_is_unchanged(graph):
    _graph(graph)
    for q in ("where is parseConfig called", "where is `parseConfig` used"):
        answer = ask_mod.ask(graph, q)
        assert "no function is named" not in answer, q
        assert "run" in answer, (q, answer)  # its callers


def test_a_call_question_about_a_function_written_as_a_plain_word_keeps_its_callers(graph):
    # `parse` is a plain word, not a code name, but the question asks for its callers
    _graph(graph)
    graph.query(
        """
        MATCH (s:Entity {name: 'splitList'})
        CREATE (p:Entity:Function {id: 'ts://lib/module/src/parse.ts.func.parse()', name: 'parse',
                                   file_path: 'src/parse.ts', line_start: 1, source: 'function parse(raw, opts) {}'}),
               (s)-[:CALLS {resolution: 'resolved', lines: [32]}]->(p)
        """
    )
    for q in ("which functions call parse", "where is parse called"):
        answer = ask_mod.ask(graph, q)
        assert "no function is named" not in answer, (q, answer)
        assert answer.startswith("callers of"), (q, answer)
        assert "Util.splitList" in answer, (q, answer)


def test_a_where_question_no_code_mentions_falls_back(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "where are the zebras kept")
    assert "no function is named" not in answer
    assert answer.startswith("no symbol in"), answer


def test_word_forms():
    assert ask_mod._word_forms("inputs") == ["input", "inputs"]
    assert "parse" in ask_mod._word_forms("parsed")
    assert "pars" in ask_mod._word_forms("parsing")
    assert ask_mod._word_forms("tags") == ["tags"]  # too short to cut
