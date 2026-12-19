"""`related` answers in compact text by default: it follows calls unless told otherwise, lists every
node one line each (nothing cut), and names the links it did not follow."""

from __future__ import annotations

import asyncio

import pytest
from mcp.client import Client

from auryn.core import compact
from auryn.mcp.server import create_server


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))


def _related(server, **args) -> str:
    async def run():
        async with Client(server) as client:
            return await client.call_tool("related", args)

    return asyncio.run(run()).content[0].text


def _seed(graph) -> None:
    # target <- helper <- cmd ; a file DEFINES target, a package HAS_FILE that file, and 30 other
    # files import the package: the structure a "follow any edge" walk used to flood the answer with.
    graph.query(
        "CREATE (t:Function {id: 'target', name: 'target', line_start: 3, line_end: 5}), "
        "(h:Function {id: 'helper', name: 'helper', line_start: 10, line_end: 13, "
        " source: 'func helper() {\\n  x := 1\\n  target()\\n}'}), "
        "(c:Function {id: 'cmd', name: 'cmd', line_start: 20, line_end: 22}), "
        "(h)-[:CALLS {lines: [12]}]->(t), (c)-[:CALLS {lines: [21]}]->(h), "
        "(f:File {id: 'f', name: 'a.go', path: 'pkg/a.go'}), (f)-[:DEFINES]->(t), (f)-[:DEFINES]->(h), "
        "(f)-[:DEFINES]->(c), (p:Package {id: 'p', name: 'pkg'}), (p)-[:HAS_FILE]->(f)"
    )
    graph.query("MATCH (p:Package {id: 'p'}) UNWIND range(1, 30) AS i "
                "CREATE (:File {id: 'u' + toString(i), name: 'u.go', path: 'other/u' + toString(i) + '.go'})"
                "-[:IMPORTS]->(p)")


def test_blank_edge_types_follow_calls_only(falkordb_connection, graph):
    _seed(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", max_depth=3)
    assert "2 callers in 1 file" in text and "hops" not in text  # this walk records no distances
    assert "L10  helper" in text and "call L12: target()" in text
    assert "L20  cmd" in text
    assert "other/u" not in text and "a.go\n" not in text.replace("pkg/a.go\n", "")  # no imports / files
    assert "other links here, not followed: DEFINES 1 -- pass edge_types=[...]" in text


def test_named_edge_types_are_followed(falkordb_connection, graph):
    _seed(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="p", edge_types=["IMPORTS"])
    assert text.startswith("IMPORTS links (in) of pkg") and "30 nodes in 30 files" in text
    assert "not followed" not in text  # the caller chose the links


def test_nothing_is_cut(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 150) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller' + toString(i), "
                "file_path: 'src/f' + toString(i) + '.go', line_start: i})-[:CALLS {lines: [i]}]->(t)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="target")
    assert "150 callers in 150 files" in text
    assert all(f"caller{i}" in text for i in range(1, 151)) and "more" not in text


def test_a_walk_that_hits_the_limit_says_so(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 5) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller' + toString(i)})-[:CALLS]->(t)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", limit=3)
    assert "walk stopped at limit=3 nodes -- raise `limit`" in text


def test_a_class_answers_with_the_calls_of_its_methods(falkordb_connection, graph):
    # A class is not called itself: its callers are the callers of its methods (tagged with the
    # method they reach); calls between its own methods are left out.
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), "
        "(m1:Method {id: 'K.a', name: 'a', file_path: 'k.ts', line_start: 2}), "
        "(m2:Method {id: 'K.b', name: 'b', file_path: 'k.ts', line_start: 5}), "
        "(k)-[:HAS_METHOD]->(m1), (k)-[:HAS_METHOD]->(m2), (m1)-[:CALLS]->(m2), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9}), "
        "(u)-[:CALLS]->(m1), (u)-[:CALLS]->(m2)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K")
    assert "1 callers in 1 file; through its 2 methods/functions (calls between them left out)" in text
    assert "L9  use [calls a, b]" in text
    assert "L2  a" not in text  # its own method calling another is not a caller of the class


def test_hops_are_shown_when_the_walk_records_them(graph):
    _seed(graph)
    result = {
        "center": {"id": "target"}, "direction": "in", "edge_types": ["CALLS"], "max_depth": 3,
        "related": [{"id": "helper", "name": "helper", "hop": 1},
                    {"id": "cmd", "name": "cmd", "hop": 2, "via_dispatch": True}],
        "total": 2, "truncated": False,
    }
    text = compact.related(graph, result, direction="in", default_edges=False)
    assert "2 callers in 1 file; 1 direct, 1 up to 3 hops" in text
    assert "cmd [via interface] (hop 2)" in text
