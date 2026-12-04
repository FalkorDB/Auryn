"""Regression tests: U+0000 in any string parameter must not break a GraphWriter write.

FalkorDB's CYPHER params header cannot carry U+0000, so one NUL in one file's source used to raise
ResponseError and drop a whole language's batch. GraphWriter._write now replaces it with U+FFFD
(other control characters write fine and are left alone). The stored `_fingerprint` is still
computed from the RAW properties by the callers, before the replacement, so a resync of the same
input is a no-op."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter, _replace_nul
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from auryn.core.graph_sync import fingerprint, stream_apply


def _prop(graph, label: str, node_id: str, prop: str):
    rows = graph.query(f"MATCH (n:{label} {{id: $id}}) RETURN n.{prop}", {"id": node_id}).result_set
    assert len(rows) == 1
    return rows[0][0]


def _edge_prop(graph, rel: str, prop: str):
    rows = graph.query(f"MATCH ()-[r:{rel}]->() RETURN r.{prop}").result_set
    assert len(rows) == 1
    return rows[0][0]


def test_replace_nul_helper_recurses_and_leaves_other_values_alone():
    assert _replace_nul("a\x00b\x00") == "a\ufffdb\ufffd"
    assert _replace_nul({"k\x00": "a\x00", "n": {"x": ["\x00", ("\x00", 1)]}}) == {
        "k\x00": "a\ufffd",
        "n": {"x": ["\ufffd", ["\ufffd", 1]]},
    }
    assert _replace_nul([1, 2.5, True, None, "\x01\x1f\t"]) == [1, 2.5, True, None, "\x01\x1f\t"]


def test_merge_nodes_clean_then_nul_row_in_one_batch_node(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([
        GraphNode("Function", {"id": "f0"}, {"source": "clean"}),
        GraphNode("Function", {"id": "f"}, {"source": "a\x00b\x00c"}),
    ])
    assert _prop(graph, "Function", "f0", "source") == "clean"
    assert _prop(graph, "Function", "f", "source") == "a\ufffdb\ufffdc"


def test_merge_node_replaces_nul_and_keeps_other_properties(graph):
    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Function", {"id": "g"}, {"source": "x\x00y", "name": "g"}))
    assert _prop(graph, "Function", "g", "source") == "x\ufffdy"
    assert _prop(graph, "Function", "g", "name") == "g"


def test_merge_nodes_replaces_nul_in_list_property_node(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Function", {"id": "t"}, {"tags": ["a\x00", "b"]})])
    assert _prop(graph, "Function", "t", "tags") == ["a\ufffd", "b"]


def test_merge_nodes_leaves_non_string_values_and_other_control_chars(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([
        GraphNode("Function", {"id": "f"}, {"n": 7, "ok": True, "ctl": "a\x01\x1f\tb"}),
    ])
    assert _prop(graph, "Function", "f", "n") == 7
    assert _prop(graph, "Function", "f", "ok") is True
    assert _prop(graph, "Function", "f", "ctl") == "a\x01\x1f\tb"


def test_node_fingerprint_is_computed_from_raw_properties(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([
        GraphNode("Function", {"id": "f0"}, {"source": "clean"}),
        GraphNode("Function", {"id": "f"}, {"source": "a\x00b\x00c"}),
    ])
    writer.merge_node(GraphNode("Function", {"id": "g"}, {"source": "a\x00b\x00c"}))
    expected = fingerprint({"source": "a\x00b\x00c"})
    assert expected != fingerprint({"source": "a\ufffdb\ufffdc"})
    assert _prop(graph, "Function", "f", "_fingerprint") == expected
    assert _prop(graph, "Function", "g", "_fingerprint") == expected


def test_merge_edges_clean_then_nul_edge_in_one_batch_edge(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Class", {"id": i}, {}) for i in ("a", "b", "c")])
    writer.merge_edges([
        GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "b"}, {"note": "clean"}),
        GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "c"}, {"note": "x\x00y"}),
    ])
    q = "MATCH (:Class {id: 'a'})-[r:EXTENDS]->(:Class {id: $to}) RETURN r.note"
    assert graph.query(q, {"to": "b"}).result_set == [["clean"]]
    assert graph.query(q, {"to": "c"}).result_set == [["x\ufffdy"]]


def test_merge_edge_replaces_nul_in_property(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Function", {"id": i}, {}) for i in ("a", "b")])
    writer.merge_edge(GraphEdge(
        "CALLS", "Function", {"id": "a"}, "Function", {"id": "b"}, {"note": "p\x00q"},
    ))
    assert _edge_prop(graph, "CALLS", "note") == "p\ufffdq"


def test_edge_fingerprint_is_computed_from_raw_properties(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Function", {"id": i}, {}) for i in ("a", "b")])
    props = {"note": "p\x00q"}
    writer.merge_edge(GraphEdge("CALLS", "Function", {"id": "a"}, "Function", {"id": "b"}, props))
    assert _edge_prop(graph, "CALLS", "_fingerprint") == fingerprint(props)
    graph.query("MATCH ()-[r:CALLS]->() DELETE r")
    writer.merge_edges([GraphEdge("CALLS", "Function", {"id": "a"}, "Function", {"id": "b"}, props)])
    assert _edge_prop(graph, "CALLS", "_fingerprint") == fingerprint(props)


_STREAM_LABELS = ["Class", "Method"]
_P = "plsql://Proj"


def _fresh(items):
    return lambda: iter(list(items))


def test_stream_apply_resync_with_nul_properties_is_a_noop_fingerprint(graph):
    writer = GraphWriter(graph)
    writer.setup_schema([NodeSchema("Class"), NodeSchema("Method")])
    items = [
        GraphNode("Class", {"id": f"{_P}.a"}, {"source": "a\x00b"}),
        GraphNode("Method", {"id": f"{_P}.a.m"}, {"name": "m"}),
        GraphEdge(
            "HAS_METHOD", "Class", {"id": f"{_P}.a"}, "Method", {"id": f"{_P}.a.m"}, {"note": "x\x00y"},
        ),
    ]
    stream_apply(writer, _P, _STREAM_LABELS, _fresh(items))

    stats, _, _ = stream_apply(writer, _P, _STREAM_LABELS, _fresh(items))

    assert stats == type(stats)()  # every count zero: the stored fingerprints match the raw ones
    assert _prop(graph, "Class", f"{_P}.a", "source") == "a\ufffdb"
