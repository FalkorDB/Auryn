"""ask answers one symbol per call. A question that names several ("providing.Exchange NotifyNewBlocks and
where Provide is called; NewPinnedProvider; mfs NewRoot") used to get an answer about the first name only,
with no word about the rest; the answer now names the ones it left out, to ask about in their own calls."""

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


def test_a_question_naming_several_symbols_says_which_it_left_out(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "providing.Exchange NotifyNewBlocks and where Provide is called; "
                                "NewPinnedProvider; mfs NewRoot")
    note = answer.splitlines()[-1]
    # providing.Exchange is not a name the graph knows here, so the answer is about NotifyNewBlocks
    assert note.startswith("note: this answer is about NotifyNewBlocks only."), answer
    assert note.endswith(": Provide, NewRoot"), note  # in the question's order
    assert "NewPinnedProvider" not in note  # not in the graph: nothing to ask about


def test_a_question_about_one_symbol_has_no_note(graph):
    _graph(graph)
    assert "note: this answer is about" not in ask_mod.ask(graph, "who calls Provide")
    # the owner and the member of one name are one symbol, not two
    assert "note: this answer is about" not in ask_mod.ask(graph, "who calls Exchange.NotifyNewBlocks")
