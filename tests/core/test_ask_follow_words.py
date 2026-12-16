"""A "how/where is X done" question gets, besides X itself, the lines next to X that hold the question's
other words: in X's code, its direct callers and callees, the methods of the object X builds, and the
functions that name X."""

from __future__ import annotations

from auryn.core import ask as ask_mod

_WRAP = """def wrap_sync(func):
    return Runner(func)"""
_INIT = """def __init__(self, func):
    self.func = func"""
_CALL = """async def __call__(self, *args):
    loop = get_loop()
    context = contextvars.copy_context()
    child = functools.partial(self.func, *args)
    return await loop.run_in_executor(None, context.run, child)"""
_SETUP = """def setup(builder):
    if builder.flag:
        merge_type_extensions(builder)
    return builder"""


def _graph(graph) -> None:
    graph.query(
        """
        CREATE (w:Entity:Function {id: 'python://app/lib.sync.wrap_sync', name: 'wrap_sync', qualified_name: 'lib.sync.wrap_sync',
                                   file_path: 'lib/sync.py', line_start: 10, source: $wrap}),
               (r:Entity:Class {id: 'python://app/lib.sync.Runner', name: 'Runner', qualified_name: 'lib.sync.Runner',
                                file_path: 'lib/sync.py', line_start: 30}),
               (i:Entity:Method {id: 'python://app/lib.sync.Runner.__init__', name: '__init__',
                                 qualified_name: 'lib.sync.Runner.__init__', file_path: 'lib/sync.py',
                                 line_start: 32, source: $init}),
               (c:Entity:Method {id: 'python://app/lib.sync.Runner.__call__', name: '__call__',
                                 qualified_name: 'lib.sync.Runner.__call__', file_path: 'lib/sync.py',
                                 line_start: 40, source: $call}),
               (s:Entity:Function {id: 'python://app/lib.build.setup', name: 'setup', qualified_name: 'lib.build.setup',
                                   file_path: 'lib/build.py', line_start: 5, source: $setup}),
               (m:Entity:Function {id: 'python://app/lib.build.merge_type_extensions', name: 'merge_type_extensions',
                                   qualified_name: 'lib.build.merge_type_extensions', file_path: 'lib/build.py',
                                   line_start: 50, source: 'def merge_type_extensions(b):\\n    pass'}),
               (f:Entity:Method {id: 'python://app/lib.build.Builder.flag', name: 'flag',
                                 qualified_name: 'lib.build.Builder.flag', file_path: 'lib/build.py', line_start: 2,
                                 source: 'def flag(self):\\n    self.flag = True'})
        CREATE (w)-[:CALLS {resolution: 'resolved', lines: [11]}]->(i),
               (r)-[:HAS_METHOD]->(i), (r)-[:HAS_METHOD]->(c),
               (s)-[:CALLS {resolution: 'resolved', lines: [7]}]->(m)
        """,
        {"wrap": _WRAP, "init": _INIT, "call": _CALL, "setup": _SETUP},
    )


def test_the_other_words_are_found_in_the_object_the_symbol_builds(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "where is wrap_sync defined and how does it handle contextvars")
    assert answer.startswith("lib.sync.wrap_sync"), answer  # the symbol is still answered first
    assert "the question's other words (contextvars)" in answer, answer
    assert "app/lib/sync.py:40  lib.sync.Runner.__call__  [1/1]" in answer
    assert "42: context = contextvars.copy_context()" in answer
    assert "43: child = functools.partial(self.func, *args)" in answer  # the line after it


def test_a_function_that_names_the_symbol_is_followed_with_its_calls(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "flag: how are types merged from extensions")
    assert "app/lib/build.py:5  lib.build.setup" in answer, answer
    assert "7: merge_type_extensions(builder)" in answer
    assert "calls merge_type_extensions  app/lib/build.py:50" in answer


def test_no_block_when_the_question_has_no_other_words(graph):
    _graph(graph)
    assert "the question's other words" not in ask_mod.ask(graph, "who calls wrap_sync")
    # a folder of the answered symbol is a place, not a word to follow
    assert "the question's other words" not in ask_mod.ask(graph, "who calls wrap_sync in lib")


def test_the_block_is_bounded(graph):
    _graph(graph)
    body = "\n".join(f"    x{k} = contextvars.get({k})" for k in range(400))
    graph.query("MATCH (c:Entity {id: 'python://app/lib.sync.Runner.__call__'}) SET c.source = $s",
                {"s": "async def __call__(self):\n" + body})
    answer = ask_mod.ask(graph, "how does wrap_sync handle contextvars")
    block = answer[answer.index("the question's other words"):]
    assert len(block) <= ask_mod._FOLLOW_CHARS


def test_an_answered_name_inside_a_longer_word_is_left_whole(graph):
    # answering `run`, the word "truncate" still matches: only whole answered names are taken out
    graph.query(
        """
        CREATE (:Entity:Function {id: 'python://app/lib.jobs.run', name: 'run', qualified_name: 'lib.jobs.run',
                                  file_path: 'lib/jobs.py', line_start: 1,
                                  source: 'def run(log):\\n    log.truncate(100)\\n    return log'})
        """
    )
    answer = ask_mod.ask(graph, "how does `run` truncate the log")
    assert "the question's other words (truncate)" in answer, answer
    assert "2: log.truncate(100)" in answer
