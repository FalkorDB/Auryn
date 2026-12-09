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

