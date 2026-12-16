"""A plain word never wins over a code name the question writes: an ambiguous code name gets its
candidates, a code name that is no symbol gets the code that mentions it, and a PHP-style
qualified name (`A\\B\\C`) is one name."""

from __future__ import annotations

from auryn.core import ask as ask_mod


def _graph(graph) -> None:
    graph.query(
        r"""
        CREATE (:Entity:Function {id: 'python://a/module/a.sync.func.sync_to_async(func)', name: 'sync_to_async',
                                  qualified_name: 'a.sync.sync_to_async', file_path: 'a/sync.py', line_start: 10}),
               (:Entity:Function {id: 'python://a/module/a.sync.func.sync_to_async(executor)', name: 'sync_to_async',
                                  qualified_name: 'a.sync.sync_to_async', file_path: 'a/sync.py', line_start: 20}),
               (:Entity:Method {id: 'python://d/module/d.fields.class.F.method.context()', name: 'context',
                                qualified_name: 'd.fields.F.context', file_path: 'd/fields.py', line_start: 5}),
               (:Entity:Function {id: 'go://p/package/c.func.Atlas()', name: 'Atlas', qualified_name: 'c.Atlas',
                                  file_path: 'c/client.go', line_start: 3}),
               (:Entity:Struct {id: 'go://p/package/m.struct.RSModel', name: 'RSModel', qualified_name: 'm.RSModel',
                                file_path: 'm/model.go', line_start: 8,
                                source: 'type RSModel struct {\n  Threshold []T `tfsdk:"metric_threshold_config"`\n}'}),
               (:Entity:Class {id: 'php://f/namespace/illuminate.console.class.command', name: 'Command',
                               qualified_name: 'Illuminate\\Console\\Command', file_path: 'src/Console/Command.php',
                               line_start: 12}),
               (:Entity:Namespace {id: 'php://f/namespace/illuminate', name: 'Illuminate', qualified_name: 'Illuminate'})
        """
    )


def test_an_ambiguous_code_name_beats_a_plain_word(graph):
    _graph(graph)
    # two overloads of one name in one file: the first is answered, not the word "context"
    answer = ask_mod.ask(graph, "sync_to_async in a: where is it defined and how does it handle context")
    assert answer.startswith("a.sync.sync_to_async  a/sync.py:10"), answer
    assert "F.context" not in answer


def test_a_code_name_for_two_different_symbols_gets_its_candidates(graph):
    _graph(graph)
    graph.query("CREATE (:Entity:Function {id: 'python://b/module/b.func.sync_to_async()', name: 'sync_to_async', "
                "qualified_name: 'b.sync_to_async', file_path: 'b/x.py', line_start: 3})")
    answer = ask_mod.ask(graph, "sync_to_async: where is it defined and how does it handle context")
    assert answer.startswith("'sync_to_async' matches 3"), answer


def test_a_code_name_that_is_no_symbol_gets_the_code_that_mentions_it(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "where is metric_threshold_config handled when converting Atlas API responses")
    assert answer.startswith("no symbol is named metric_threshold_config"), answer
    assert "m/model.go:8" in answer and '`tfsdk:"metric_threshold_config"`' in answer


def test_a_php_qualified_name_is_one_name(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, r"How does Illuminate\Console\Command use $signature?")
    assert answer.startswith("Illuminate\\Console\\Command"), answer
