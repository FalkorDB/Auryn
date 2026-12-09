"""`auryn def / callers / callees / path`: the compact graph answers as shell commands, resolving the
graph from the indexed folder the command runs in (or one above it)."""

from __future__ import annotations

import pytest
from auryn import cli as cli_mod
from auryn.core.app_config import RepoRegistration, register_repo
from click.testing import CliRunner


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "auryn-home"))


class _Client:
    def __init__(self, graph):
        self._graph = graph

    def list_graphs(self):
        return [self._graph.name]

    def select_graph(self, name):
        assert name == self._graph.name
        return self._graph


@pytest.fixture
def indexed(tmp_path, graph, monkeypatch):
    """A folder of two repos indexed as one graph; returns the folder."""
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'util', file_path:'lib/util.py'}),
               (m2:Module {id:'m2', name:'app', file_path:'app/svc.py'}),
               (t:Function {id:'t', name:'sanitize_label', qualified_name:'lib.util.sanitize_label',
                            signature:'sanitize_label(label: str) -> str', line_start:7}),
               (a:Function {id:'a', name:'save', qualified_name:'app.svc.save', line_start:20,
                            source:'def save(x):\\n    y = 1\\n    return sanitize_label(x)'}),
               (b:Function {id:'b', name:'handler', qualified_name:'app.svc.handler', line_start:40})
        CREATE (m)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a), (m2)-[:HAS_FUNCTION]->(b),
               (a)-[:CALLS {lines:[22]}]->(t), (b)-[:CALLS {lines:[41]}]->(a)
        """
    )
    root = tmp_path / "workspace"
    (root / "app" / "sub").mkdir(parents=True)
    register_repo(RepoRegistration(local_dir=str(root.resolve()), graph_name=graph.name))
    monkeypatch.setattr(cli_mod, "_resolve_connection", lambda *a: None)
    monkeypatch.setattr(cli_mod, "connect_client", lambda cfg: _Client(graph))
    return root


def _run(root, monkeypatch, *args):
    monkeypatch.chdir(root)
    return CliRunner().invoke(cli_mod.cli, list(args), catch_exceptions=False)


def test_def_gives_file_line_and_signature(indexed, monkeypatch):
    out = _run(indexed, monkeypatch, "def", "sanitize_label").output
    assert "lib/util.py" in out and "L7  sanitize_label(label: str) -> str" in out


def test_callers_lists_each_caller_with_its_call_line_and_code(indexed, monkeypatch):
    out = _run(indexed / "app" / "sub", monkeypatch, "callers", "sanitize_label").output  # from a subfolder
    assert "1 callers in 1 file" in out
    assert "app/svc.py" in out and "L20  save" in out and "call L22: return sanitize_label(x)" in out


def test_callers_depth_follows_callers_of_callers(indexed, monkeypatch):
    out = _run(indexed, monkeypatch, "callers", "sanitize_label", "--depth", "2").output
    assert "save" in out and "handler" in out


def test_callees_and_path(indexed, monkeypatch):
    assert "sanitize_label" in _run(indexed, monkeypatch, "callees", "save").output
    out = _run(indexed, monkeypatch, "path", "handler", "sanitize_label").output
    assert out.startswith("call path, 2 hop(s):")
    assert out.index("handler") < out.index("save") < out.rindex("sanitize_label")


def test_an_unknown_symbol_is_a_clean_error(indexed, monkeypatch):
    res = _run(indexed, monkeypatch, "callers", "frobnicate")
    assert res.exit_code != 0 and "no symbol 'frobnicate'" in res.output


def test_outside_an_indexed_folder_it_says_how_to_fix_it(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    res = _run(elsewhere, monkeypatch, "def", "x")
    assert res.exit_code != 0 and "auryn ingest dir ." in res.output


@pytest.fixture
def overloaded(indexed, graph):
    """Three methods named `matches`: one called twice, one once, one never."""
    graph.query(
        """
        CREATE (k1:Class {id:'k1', name:'Glob', qualified_name:'lib.util.Glob'}),
               (x1:Method {id:'x1', name:'matches', qualified_name:'lib.util.Glob.matches', line_start:50}),
               (x2:Method {id:'x2', name:'matches', qualified_name:'lib.util.Rule.matches', line_start:60}),
               (x3:Method {id:'x3', name:'matches', qualified_name:'lib.util.Path.matches', line_start:70})
        WITH x1, x2, x3
        MATCH (m:Module {id:'m'}), (a:Function {id:'a'}), (b:Function {id:'b'})
        CREATE (m)-[:HAS_METHOD]->(x1), (m)-[:HAS_METHOD]->(x2), (m)-[:HAS_METHOD]->(x3),
               (a)-[:CALLS {lines:[23]}]->(x2), (b)-[:CALLS {lines:[42]}]->(x2), (b)-[:CALLS {lines:[43]}]->(x1)
        """
    )
    return indexed


def test_an_ambiguous_name_is_answered_for_its_most_called_symbols(overloaded, monkeypatch):
    monkeypatch.setattr(cli_mod, "_EACH_MAX", 2)
    out = _run(overloaded, monkeypatch, "callers", "matches").output
    assert out.startswith("'matches' names 3 symbols; answering for the 2 most called")
    assert out.index("callers of lib.util.Rule.matches") < out.index("callers of lib.util.Glob.matches")
    assert "call L42" in out and "call L43" in out
    assert "the other 1:" in out and "lib.util.Path.matches" in out


def test_a_qualified_name_picks_one(overloaded, monkeypatch):
    out = _run(overloaded, monkeypatch, "callers", "Glob.matches").output
    assert out.startswith("callers of lib.util.Glob.matches") and "names 3 symbols" not in out


def test_path_tries_the_symbols_of_an_ambiguous_name(overloaded, monkeypatch):
    out = _run(overloaded, monkeypatch, "path", "handler", "matches").output
    assert out.startswith("call path")
    assert "'matches' names several symbols" in out and "tried the most called" in out


def test_an_unreachable_database_is_a_clean_error_that_points_at_mcp(indexed, monkeypatch):
    class _Refused:
        def list_graphs(self):
            raise ConnectionError("Error 1 connecting to 127.0.0.1:6379. Operation not permitted.")

    monkeypatch.setattr(cli_mod, "connect_client", lambda cfg: _Refused())
    res = _run(indexed, monkeypatch, "callers", "save")
    assert res.exit_code != 0 and "Traceback" not in res.output
    assert "can't reach the Auryn graph database" in res.output and "Operation not permitted" in res.output
    assert "mcp__auryn__" in res.output and "allowLocalBinding" in res.output
