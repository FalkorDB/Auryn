"""A question that names several symbols ("providing.Exchange NotifyNewBlocks and where Provide is called;
NewPinnedProvider; mfs NewRoot") gets an answer for each of them (up to three), in the question's order;
past three, each of the rest gets one line saying where it is. It used to answer the first name only."""

from __future__ import annotations

from auryn.core import ask as ask_mod


def _graph(graph) -> None:
    graph.query(
        """
        CREATE (f:Entity:File {id: 'go://lib/file/providing.go', name: 'providing.go', path: 'providing.go'}),
               (x:Entity:Struct {id: 'go://lib/package/providing.struct.Exchange', name: 'Exchange'}),
               (n:Entity:Method {id: 'go://lib/package/providing.struct.Exchange.method.NotifyNewBlocks()',
                                 name: 'NotifyNewBlocks', line_start: 30, line_end: 40}),
               (p:Entity:Method {id: 'go://lib/package/provider.interface.Provider.method.Provide()',
                                 name: 'Provide', line_start: 5, line_end: 5}),
               (r:Entity:Function {id: 'go://lib/package/mfs.func.NewRoot()', name: 'NewRoot',
                                   line_start: 50, line_end: 60})
        CREATE (f)-[:DEFINES]->(x), (f)-[:DEFINES]->(n), (x)-[:HAS_METHOD]->(n),
               (n)-[:CALLS {resolution: 'resolved', lines: [35]}]->(p)
        """
    )


def test_a_question_naming_several_symbols_answers_each_of_them(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "providing.Exchange NotifyNewBlocks and where Provide is called; "
                                "NewPinnedProvider; mfs NewRoot")
    # providing.Exchange is not a name the graph knows here, so the first answer is NotifyNewBlocks
    first, provide, root = answer.index("NotifyNewBlocks"), answer.index("\n\ncallers of Provide"), answer.index("\n\ncallers of NewRoot")
    assert first < provide < root, answer  # in the question's order
    assert "L30  NotifyNewBlocks" in answer[provide:root]  # Provide's own block: its caller
    assert "NewPinnedProvider" not in answer and "note:" not in answer  # not in the graph; nothing left over


def test_past_three_symbols_a_note_names_the_rest(graph, monkeypatch):
    _graph(graph)
    monkeypatch.setattr(ask_mod, "MORE_NAMES", 1)
    answer = ask_mod.ask(graph, "NotifyNewBlocks, Provide and NewRoot")
    assert "\n\nProvide" in answer and "\n\nNewRoot" not in answer
    # past the cut each name still gets where it is, in one line
    tail = answer.split("also named in the question")[1]
    assert "\n  NewRoot: NewRoot  Function" in tail, answer


def test_a_question_about_one_symbol_has_one_answer(graph):
    _graph(graph)
    assert "\n\n" not in ask_mod.ask(graph, "who calls Provide")
    # the owner and the member of one name are one symbol, not two
    assert ask_mod.ask(graph, "who calls Exchange.NotifyNewBlocks").count("NotifyNewBlocks") >= 1
    assert "\n\nNotifyNewBlocks" not in ask_mod.ask(graph, "who calls Exchange.NotifyNewBlocks")
