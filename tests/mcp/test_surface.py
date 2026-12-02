"""The agent surfaces (core/surface.py, AURYN_SURFACE): one install and one graph serve every arm of
an ablation benchmark -- combined (default), prototype (no call-site lines, no runtime flag), and
evidence (PR #791's JSON answers, no `ask`)."""

from __future__ import annotations

import asyncio
import json

import pytest
from mcp.client import Client

from auryn.core import compact, session_hook, surface
from auryn.mcp.server import EVIDENCE_INSTRUCTIONS, PROTOTYPE_INSTRUCTIONS, create_server


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (m1:Module {id:'m1', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'m2', name:'svc', file_path:'pkg/svc.py'}),
               (t:Function {id:'t', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7,
                            source:'def sanitize(label: str) -> str:\\n    return label.strip()'}),
               (a:Function {id:'a', name:'save', qualified_name:'pkg.svc.save', signature:'save(x)',
                            line_start:20, source:'def save(x):\\n    y = 1\\n    return sanitize(x)'})
        CREATE (m1)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a),
               (a)-[:CALLS {resolution:'resolved', lines:[22]}]->(t)
        """
    )


def _client_call(server, fn):
    async def run():
        async with Client(server) as c:
            return await fn(c)
    return asyncio.run(run())


def test_unknown_surface_is_rejected_by_the_server(falkordb_connection, graph, monkeypatch):
    monkeypatch.setenv("AURYN_SURFACE", "everything")
    with pytest.raises(ValueError, match="AURYN_SURFACE"):
        create_server(falkordb_connection, graph.name)


def test_evidence_surface_is_791s_json_without_ask(falkordb_connection, graph, monkeypatch):
    monkeypatch.setenv("AURYN_SURFACE", "evidence")
    monkeypatch.delenv("AURYN_MCP_TOOLS", raising=False)
    _seed(graph)
    # who_calls is an EXTRA tool now -> tools="all" to exercise it; the evidence surface still strips `ask`.
    server = create_server(falkordb_connection, graph.name, tools="all")
    tools = _client_call(server, lambda c: c.list_tools()).tools
    names = {t.name for t in tools}
    assert "ask" not in names and "who_calls" in names
    assert "file`, every call `lines`" in next(t.description for t in tools if t.name == "who_calls")
    init = _client_call(server, lambda c: c.call_tool("who_calls", {"node_id": "t"}))
    payload = json.loads(init.content[0].text)  # JSON by default on this surface
    assert payload["edges"][0]["lines"] == [22]


def test_prototype_surface_has_no_call_sites_and_no_static_note(graph, monkeypatch):
    monkeypatch.setenv("AURYN_SURFACE", "prototype")
    _seed(graph)
    text = compact.calls(graph, "sanitize", "callers", 2)
    assert "call L22" not in text and compact.STATIC_NOTE not in text
    monkeypatch.setenv("AURYN_SURFACE", "combined")
    text = compact.calls(graph, "sanitize", "callers", 2)
    assert "call L22: return sanitize(x)" in text and compact.STATIC_NOTE in text


def test_each_surface_has_its_own_instructions(falkordb_connection, graph, monkeypatch):
    for mode, expected in (("prototype", PROTOTYPE_INSTRUCTIONS), ("evidence", EVIDENCE_INSTRUCTIONS)):
        monkeypatch.setenv("AURYN_SURFACE", mode)
        server = create_server(falkordb_connection, graph.name)
        assert server.instructions == expected


def test_session_rule_names_the_tools_of_each_surface(tmp_path, monkeypatch):
    from pathlib import Path
    root = Path(tmp_path / "repo")
    monkeypatch.setenv("AURYN_SURFACE", "evidence")
    assert "mcp__auryn__locate" in session_hook.note(root) and "mcp__auryn__ask" not in session_hook.note(root)
    monkeypatch.setenv("AURYN_SURFACE", "prototype")
    assert "Read files only for the lines its answer points to." in session_hook.note(root)
    monkeypatch.setenv("AURYN_SURFACE", "combined")
    assert "code at each call site" in session_hook.note(root) and "mcp__auryn__ask" in session_hook.note(root)
    assert surface.current() == "combined"
