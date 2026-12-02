"""The MCP call-graph tools answer in compact text by default, take names as well as ids, keep
`format="json"` for the full records, and `ask` answers a plain-words question in one call."""

from __future__ import annotations

import asyncio
import json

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


def test_who_calls_defaults_to_compact_text_and_accepts_a_name(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    result = _call(server, "who_calls", {"node_id": "log_change"})
    assert result.is_error is False
    assert result.structured_content is None  # text only: nothing sent twice
    assert _text(result).splitlines() == [
        "callers of pkg.svc.log_change(emp: int) -> None  pkg/svc.py:30",
        "1 callers in 1 file",
        "pkg/svc.py",
        "  L10  transfer(emp: int) -> None",
    ]


def test_format_json_keeps_the_full_records(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    result = _call(server, "who_calls", {"node_id": "log_change", "format": "json"})
    content = result.structured_content
    assert content["center"]["id"] == "b" and [n["id"] for n in content["nodes"]] == ["a"]
    assert json.loads(_text(result)) == content  # the same JSON text as before, plus structuredContent


def test_impact_and_trace_in_text(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    impact = _text(_call(server, "impact_of", {"node_id": "transfer"}))
    assert "what it reaches (downstream): 2 nodes" in impact
    assert "  L30  log_change(emp: int) -> None" in impact
    assert "log_change -> [WRITES] AUDIT_LOG" in impact  # max_depth 3 > 1: edges shown

    trace = _text(_call(server, "trace_entrypoint", {"entry_id": "transfer"}))
    assert "writes 1 table(s): AUDIT_LOG" in trace


def test_unknown_name_is_a_tool_error_and_bad_format_too(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    missing = _call(server, "who_calls", {"node_id": "no_such_fn"})
    assert missing.is_error is True and "no_such_fn" in _text(missing)
    assert _call(server, "callees", {"node_id": "transfer", "format": "xml"}).is_error is True


def test_ambiguous_name_in_json_lists_candidates(falkordb_connection, graph):
    _seed(graph)
    graph.query(
        "CREATE (:Module {id:'m2', file_path:'pkg/other.py'})-[:HAS_FUNCTION]->"
        "(:Function {id:'b2', name:'log_change', qualified_name:'pkg.other.log_change', line_start:3})"
    )
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    content = _call(server, "who_calls", {"node_id": "log_change", "format": "json"}).structured_content
    assert content["ambiguous"] == "log_change"
    assert {c["qualified_name"] for c in content["candidates"]} == {"pkg.svc.log_change", "pkg.other.log_change"}
    text = _text(_call(server, "who_calls", {"node_id": "log_change"}))
    assert text.startswith("'log_change' matches 2 symbols")


def test_ask_tool_answers_in_one_call(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")  # exercises the compact call-graph tools (now in the "all" profile)

    result = _call(server, "ask", {"query": "who calls log_change?"})
    assert result.is_error is False
    assert _text(result).startswith("callers of pkg.svc.log_change")

    small = _text(_call(server, "ask", {"query": "transfer", "budget": 200}))
    assert len(small) <= 800
