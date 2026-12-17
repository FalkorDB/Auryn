"""Every part of a several-things question gets an answer: an ambiguous name that the rest of the
question settles (same file as a named symbol) is answered, and a function no call edge reaches but
the code names (a callback, an unresolved static call) gets the code that names it."""

from __future__ import annotations

from auryn.core import ask as ask_mod


def _graph(graph) -> None:
    graph.query(
        """
        CREATE (:Entity:Struct {id: 'go://p/package/providing.struct.Exchange', name: 'Exchange',
                                qualified_name: 'providing.Exchange', file_path: 'exchange/providing.go', line_start: 15}),
               (:Entity:Method {id: 'go://p/package/providing.struct.Exchange.method.NotifyNewBlocks()',
                                name: 'NotifyNewBlocks', qualified_name: 'providing.Exchange.NotifyNewBlocks',
                                file_path: 'exchange/providing.go', line_start: 33}),
               (:Entity:Method {id: 'go://p/package/other.struct.X.method.NotifyNewBlocks()',
                                name: 'NotifyNewBlocks', qualified_name: 'other.X.NotifyNewBlocks',
                                file_path: 'other/x.go', line_start: 9}),
               (:Entity:Method {id: 'ts://a/src/context.ts:Context.gitContext', name: 'gitContext',
                                qualified_name: 'Context.gitContext', file_path: 'src/context.ts', line_start: 58,
                                source: 'public static gitContext(): string {\\n  return url;\\n}'}),
               (:Entity:Function {id: 'ts://a/src/context.ts:getArgs', name: 'getArgs', qualified_name: 'getArgs',
                                  file_path: 'src/context.ts', line_start: 84,
                                  source: 'function getArgs() {\\n  const x = 1;\\n  defaultContext: Context.gitContext()\\n}'})
        """
    )


def test_an_ambiguous_name_in_the_file_of_a_named_symbol_is_answered(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "providing.Exchange and NotifyNewBlocks")
    assert "matches 2 symbols" not in answer, answer
    assert "exchange/providing.go:33" in answer


def test_a_function_no_call_edge_reaches_gets_the_code_that_names_it(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "who calls Context.gitContext")
    assert "no call edge reaches it, but code names it" in answer, answer
    assert "src/context.ts:84" in answer and "86: defaultContext: Context.gitContext()" in answer


def test_an_interface_method_and_its_implementation_are_not_overloads(graph):
    graph.query(
        """
        CREATE (:Entity:Method {id: 'go://p/package/mock.interface.server.method.Announce(a)', name: 'Announce',
                                qualified_name: 'Announce', file_path: 'mock/server.go', line_start: 19}),
               (:Entity:Method {id: 'go://p/package/mock.struct.s.method.Announce(a)', name: 'Announce',
                                qualified_name: 'Announce', file_path: 'mock/server.go', line_start: 38})
        """
    )
    assert ask_mod._settle(ask_mod.cx.resolve_hits(graph, "Announce")[0], []) is None
