"""A type, enum, constant or field is used, not called: ask answers with the functions whose code names
it (and the lines), not "no callers". A member counts only after an access operator."""

from __future__ import annotations

from auryn.core import ask as ask_mod


def _graph(graph) -> None:
    graph.query(
        """
        CREATE (e:Entity:Enum {id: 'php://r/enum.Packages', name: 'Packages', file_path: 'src/Packages.php', line_start: 3}),
               (m:Entity:EnumMember {id: 'php://r/enum.Packages.INERTIA', name: 'INERTIA', file_path: 'src/Packages.php', line_start: 5}),
               (f:Entity:Method {id: 'php://r/class.Composer.method.scan()', name: 'scan', file_path: 'src/Composer.php',
                                 line_start: 10, source: 'public function scan() {\\n  $p = Packages::INERTIA;\\n  return [$p];\\n}'}),
               (g:Entity:Method {id: 'php://r/class.Other.method.inertia()', name: 'inertia', file_path: 'src/Other.php',
                                 line_start: 20, source: 'public function inertia() {\\n  return "INERTIA";\\n}'})
        CREATE (e)-[:HAS_ENUM_MEMBER]->(m)
        """
    )


def test_an_enum_is_answered_with_its_uses(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "Packages")
    assert "used in 1 line(s) of 1 function(s) or type(s)" in answer, answer
    assert "src/Composer.php:10  " in answer and "11: $p = Packages::INERTIA;" in answer
    assert "no callers" not in answer


def test_a_member_counts_only_after_an_access_operator(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "who uses INERTIA")
    assert "11: $p = Packages::INERTIA;" in answer, answer
    assert "src/Other.php" not in answer  # "INERTIA" in a string is not an access


def test_a_function_still_gets_callers(graph):
    _graph(graph)
    assert "used in" not in ask_mod.ask(graph, "who calls scan")


def test_a_doc_heading_keeps_its_own_answer(graph):
    # a docs-layer heading is no code: the code that holds its words is no use of it
    graph.query(
        """
        CREATE (:Entity:Section {id: 'doc://r/README.md#settings', name: 'Settings', qualified_name: 'README.md#settings',
                                 path: 'README.md', line_start: 3, doc: 'How settings are read.'}),
               (:Entity:Function {id: 'php://r/func.load()', name: 'load', file_path: 'src/load.php', line_start: 1,
                                  source: 'function load() {\\n  return new Settings();\\n}'})
        """
    )
    answer = ask_mod.ask(graph, "Settings")
    assert "used in" not in answer, answer
    assert answer == ask_mod.answer(graph, ask_mod.route(graph, "Settings"), None)
