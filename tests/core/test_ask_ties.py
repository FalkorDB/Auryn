"""A name several symbols share never ends the answer with "call again with one qualified name": the
question's other words (a folder, a package, a sibling name) pick one candidate, else the first few are
answered; a field of the same name (any case) is a candidate too."""

from __future__ import annotations

from auryn.core import ask as ask_mod


def _graph(graph) -> None:
    graph.query(
        """
        CREATE (o:Entity:Function {id: 'go://lib/package/net.func.MaxItems(uint)', name: 'MaxItems',
                                   qualified_name: 'net.MaxItems', file_path: 'net/options.go', line_start: 32}),
               (s:Entity:Function {id: 'go://lib/package/net/server.func.MaxItems(uint)', name: 'MaxItems',
                                   qualified_name: 'server.MaxItems', file_path: 'net/server/server.go',
                                   line_start: 226, source: 'func MaxItems(n uint) Option {\\n\\treturn n\\n}'}),
               (e:Entity:Struct {id: 'go://lib/package/net/server/engine.struct.Engine', name: 'Engine',
                                 file_path: 'net/server/engine/engine.go', line_start: 160}),
               (f:Entity:Field {id: 'go://lib/package/net/server/engine.struct.Engine.field.maxItems', name: 'maxItems',
                                file_path: 'net/server/engine/engine.go', line_start: 226}),
               (r:Entity:Method {id: 'go://lib/package/net/server/engine.struct.Engine.method.Receive()', name: 'Receive',
                                 qualified_name: 'engine.Engine.Receive', file_path: 'net/server/engine/engine.go',
                                 line_start: 700,
                                 source: 'func (e *Engine) Receive() {\\n\\tif size > e.maxItems {\\n\\t\\tlist = list[:e.maxItems]\\n\\t}\\n}'}),
               (cfg:Entity:Struct {id: 'go://app/package/config.struct.Addresses', name: 'Addresses',
                                   file_path: 'config/addresses.go', line_start: 4}),
               (a1:Entity:Field {id: 'go://app/package/config.struct.Addresses.field.Announce', name: 'Announce',
                                 file_path: 'config/addresses.go', line_start: 6}),
               (a2:Entity:Field {id: 'go://app/package/config.struct.Addresses.field.NoAnnounce', name: 'NoAnnounce',
                                 file_path: 'config/addresses.go', line_start: 8}),
               (m1:Entity:Method {id: 'go://lib/package/mock.interface.server.method.Announce(a)', name: 'Announce',
                                  file_path: 'mock/server.go', line_start: 19}),
               (m2:Entity:Method {id: 'go://lib/package/mock.struct.s.method.Announce(a)', name: 'Announce',
                                  file_path: 'mock/server.go', line_start: 38}),
               (u:Entity:Function {id: 'go://app/package/node.func.makeAddrs()', name: 'makeAddrs',
                                   file_path: 'node/addrs.go', line_start: 39,
                                   source: 'func makeAddrs() {\\n\\tuse(cfg.Addresses.Announce)\\n}'})
        CREATE (e)-[:HAS_FIELD]->(f), (e)-[:HAS_METHOD]->(r), (cfg)-[:HAS_FIELD]->(a1), (cfg)-[:HAS_FIELD]->(a2)
        """
    )


def test_a_tie_is_answered_not_returned_as_a_list(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "MaxItems")
    assert "call again" not in answer, answer
    assert answer.startswith("'MaxItems' matches 3 symbols and the question does not say which one; the first 3 are")
    # each candidate with its id, then an answer for each; the same-named field (other case) is one
    assert "id=go://lib/package/net/server/engine.struct.Engine.field.maxItems" in answer
    assert "net/server/engine/engine.go:700  engine.Engine.Receive" in answer  # the field's uses
    assert "callers of" not in answer or "no callers" in answer


def test_a_folder_word_picks_the_candidate(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "options MaxItems")
    assert answer.startswith("'MaxItems' names 3 symbols; the question's words point at this one"), answer
    assert "net.MaxItems  net/options.go:32" in answer
    assert "other symbols named 'MaxItems': server.MaxItems net/server/server.go:226" in answer


def test_a_sibling_name_picks_the_field(graph):
    _graph(graph)
    pool, total = ask_mod.cx.resolve_hits(graph, "Announce")
    assert len(pool) == 2  # the lookup prefers the two methods; the field is set aside
    chosen, cands = ask_mod._break_tie(graph, "Announce", pool, total, "Announce with NoAnnounce", [])
    assert [h.id for h in chosen] == ["go://app/package/config.struct.Addresses.field.Announce"]
    assert len(cands) == 3


def test_a_name_settled_by_the_rest_of_the_question_is_answered_with_its_uses(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "how are hosts filtered (makeAddrs, Announce, NoAnnounce)")
    assert "matches" not in answer and "call again" not in answer, answer
    assert "Announce  config/addresses.go:6" in answer
    assert "app/node/addrs.go:39  makeAddrs" in answer  # the field's use


def test_a_plain_folder_word_breaks_a_tie_and_the_rest_are_named(graph):
    graph.query(
        """
        CREATE (:Function {id:'d1', name:'delete_if_exists', qualified_name:'oslo_utils.fileutils.delete_if_exists',
                           signature:'delete_if_exists(path)', line_start:30}),
               (:Function {id:'d2', name:'delete_if_exists', qualified_name:'nova.utils.delete_if_exists',
                           signature:'delete_if_exists(path)', line_start:90})
        """
    )
    answer = ask_mod.ask(graph, "who calls delete_if_exists the way nova does")
    assert "point at this one" in answer and "callers of nova.utils.delete_if_exists" in answer, answer
    assert "other symbols named 'delete_if_exists': oslo_utils.fileutils.delete_if_exists" in answer


def test_a_list_in_parentheses_is_subjects_not_a_place():
    q = "how are hosts filtered (makeAddrs, Announce, NoAnnounce)"
    assert not ask_mod._cued("Announce", q)
    assert ask_mod._cued("fileutils", "who calls f (oslo.utils fileutils)")


def test_a_hierarchy_question_with_an_ambiguous_type_keeps_the_candidate_list(graph):
    # the type-hierarchy route reads the type; when it names several, the question gets their list
    graph.query(
        """
        CREATE (:Entity:Class {id: 'python://app/a.Transport', name: 'Transport', qualified_name: 'a.Transport',
                               file_path: 'a.py', line_start: 1}),
               (:Entity:Class {id: 'python://app/b.Transport', name: 'Transport', qualified_name: 'b.Transport',
                               file_path: 'b.py', line_start: 1})
        """
    )
    answer = ask_mod.ask(graph, "which classes inherit from Transport")
    assert answer.startswith("'Transport' matches 2 symbols; call again"), answer


def test_another_name_for_the_answered_symbol_is_not_answered_again(graph):
    # `Save` names two symbols, and the rest of the question settles it on the one already answered
    graph.query(
        """
        CREATE (:Entity:Method {id: 'go://p/package/pkg.struct.Store.method.save()', name: 'save',
                                qualified_name: 'pkg.Store.save', file_path: 'pkg/store.go', line_start: 10}),
               (:Entity:Function {id: 'go://p/package/other.func.save()', name: 'save', qualified_name: 'other.save',
                                  file_path: 'other/x.go', line_start: 3})
        """
    )
    assert ask_mod.ask(graph, "pkg.Store.save and Save") == ask_mod.ask(graph, "pkg.Store.save")
