"""The MCP call-graph tools answer in compact text by default, take names as well as ids, keep
`format="json"` for the full records, and `ask` answers a plain-words question in one call."""

from __future__ import annotations

import asyncio

import pytest
from mcp.client import Client

from auryn.mcp.server import INSTRUCTIONS, create_server


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'svc', file_path:'pkg/svc.py'}),
               (a:Function {id:'a', name:'transfer', qualified_name:'pkg.svc.transfer',
                            signature:'transfer(emp: int) -> None', line_start:10,
                            source:'def transfer(emp: int) -> None:\\n    log_change(emp)'}),
               (b:Function {id:'b', name:'log_change', qualified_name:'pkg.svc.log_change',
                            signature:'log_change(emp: int) -> None', line_start:30}),
               (t:Table {id:'t', name:'AUDIT_LOG'})
        CREATE (m)-[:HAS_FUNCTION]->(a), (m)-[:HAS_FUNCTION]->(b),
               (a)-[:CALLS {resolution:'resolved'}]->(b), (b)-[:WRITES]->(t)
        """
    )


def _call(server, tool: str, args: dict):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(run())


def _text(result) -> str:
    return "".join(c.text for c in result.content if getattr(c, "type", None) == "text")


def test_instructions_are_short_and_point_to_the_workflow():
    assert len(INSTRUCTIONS) < 700  # kept lean -- sent to the agent on every request
    assert "related" in INSTRUCTIONS and "run_cypher" in INSTRUCTIONS


def test_ask_tool_answers_in_one_call(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    result = _call(server, "ask", {"query": "who calls log_change?"})
    assert result.is_error is False
    assert _text(result).startswith("callers of pkg.svc.log_change")

    small = _text(_call(server, "ask", {"query": "transfer", "budget": 200}))
    assert len(small) <= 800
