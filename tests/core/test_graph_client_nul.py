"""Regression tests: U+0000 in any string parameter must not break a GraphWriter write.

FalkorDB's CYPHER params header cannot carry U+0000, so one NUL in one file's source used to raise
ResponseError and drop a whole language's batch. GraphWriter._write now replaces it with U+FFFD
(other control characters write fine and are left alone). A node or edge whose KEY holds a NUL is
skipped instead, so the replaced key can never land on a different node. The stored `_fingerprint` is still
computed from the RAW properties by the callers, before the replacement, so a resync of the same
input is a no-op."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter, _replace_nul
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from auryn.core.graph_sync import GraphDelta, fingerprint, stream_apply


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



def test_merge_nodes_skips_nul_key_node_and_leaves_lookalike_alone(graph):
    # A NUL in a key would become U+FFFD and could MERGE into a different node: skip it instead.
    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Function", {"id": "f\ufffd"}, {"source": "keep"}))
    writer.merge_nodes([
        GraphNode("Function", {"id": "f\x00"}, {"source": "new"}),
        GraphNode("Function", {"id": "g"}, {"source": "g"}),
    ])
    writer.merge_node(GraphNode("Function", {"id": "f\x00"}, {"source": "new"}))
    assert _prop(graph, "Function", "f\ufffd", "source") == "keep"
    assert _prop(graph, "Function", "g", "source") == "g"
    assert graph.query("MATCH (n:Function) RETURN count(n)").result_set == [[2]]


def test_delete_node_with_nul_key_does_not_delete_lookalike(graph):
    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Function", {"id": "f\ufffd"}, {"source": "keep"}))
    writer.delete_node("Function", {"id": "f\x00"})
    writer.delete_nodes([("Function", {"id": "f\x00"})])
    assert _prop(graph, "Function", "f\ufffd", "source") == "keep"


def test_edge_with_nul_endpoint_key_is_skipped_and_lookalike_edge_kept(graph):
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Class", {"id": i}, {}) for i in ("a", "c\ufffd")])
    writer.merge_edge(GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "c\ufffd"}, {"note": "keep"}))
    nul_edge = GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "c\x00"}, {"note": "new"})
    writer.merge_edges([nul_edge])
    writer.merge_edge(nul_edge)
    assert _edge_prop(graph, "EXTENDS", "note") == "keep"
    writer.delete_edges([("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "c\x00"})])
    writer.delete_edge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "c\x00"})
    assert _edge_prop(graph, "EXTENDS", "note") == "keep"


def test_apply_delta_nul_key_node_keeps_lookalike_embedding(graph):
    # The skipped NUL-key upsert must not clear the embedding of a U+FFFD lookalike either.
    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Function", {"id": "f\ufffd"}, {"source": "keep"}))
    writer.write_embeddings([("Function", "f\ufffd", [0.1, 0.2, 0.3], fingerprint({"source": "keep"}))])
    assert graph.query("MATCH (n:Function) RETURN n.embedding IS NOT NULL").result_set == [[True]]
    writer.apply_delta(GraphDelta(nodes_to_upsert=[GraphNode("Function", {"id": "f\x00"}, {"source": "new"})]))
    rows = graph.query("MATCH (n:Function {id: $id}) RETURN n.source, n.embedding IS NOT NULL", {"id": "f\ufffd"})
    assert rows.result_set == [["keep", True]]
    assert graph.query("MATCH (n:Function) RETURN count(n)").result_set == [[1]]


def test_write_embeddings_skips_the_nul_walk_over_vectors(graph, monkeypatch):
    # Embedding rows hold no NUL (NUL ids are dropped first, the fingerprint is a hex digest), so the
    # write skips _replace_nul -- whose element-by-element walk of every 768-d vector would otherwise
    # dominate the batch. A NUL id is still skipped, not written.
    import auryn.core.graph_client as gc

    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Function", {"id": "f"}, {"source": "s"}))
    walked = []
    real = gc._replace_nul
    monkeypatch.setattr(gc, "_replace_nul", lambda v: walked.append(v) or real(v))
    writer.write_embeddings([
        ("Function", "f", [0.1, 0.2, 0.3], fingerprint({"source": "s"})),
        ("Function", "f\x00", [0.4, 0.5, 0.6], ""),
    ])
    assert not any(isinstance(v, (list, dict)) for v in walked)  # only the fp strings, never a vector
    assert graph.query("MATCH (n:Function {id: 'f'}) RETURN n.embedding IS NOT NULL").result_set == [[True]]
    assert graph.query("MATCH (n:Function) RETURN count(n)").result_set == [[1]]


def test_write_embeddings_nul_in_fingerprint_does_not_reject_the_batch(graph):
    # A NUL fingerprint can't match the stored one, so that row takes no vector -- but it must not make
    # FalkorDB reject the whole batch and drop the clean row's vector with it.
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Function", {"id": i}, {"source": i}) for i in ("a", "b")])
    writer.write_embeddings([
        ("Function", "a", [0.1, 0.2, 0.3], fingerprint({"source": "a"})),
        ("Function", "b", [0.4, 0.5, 0.6], "bad\x00fp"),
    ])
    rows = graph.query("MATCH (n:Function) RETURN n.id, n.embedding IS NOT NULL ORDER BY n.id").result_set
    assert rows == [["a", True], ["b", False]]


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


def test_stream_apply_resync_skips_nul_key_node_each_run_fingerprint(graph):
    # A NUL-key node is never stored, so every sync counts it as added again (and logs the skip);
    # nothing is written for it and the U+FFFD lookalike next to it is left alone.
    writer = GraphWriter(graph)
    writer.setup_schema([NodeSchema("Class"), NodeSchema("Method")])
    items = [
        GraphNode("Class", {"id": f"{_P}.a\ufffd"}, {"source": "keep"}),
        GraphNode("Class", {"id": f"{_P}.a\x00"}, {"source": "new"}),
    ]
    stream_apply(writer, _P, _STREAM_LABELS, _fresh(items))

    stats, _, _ = stream_apply(writer, _P, _STREAM_LABELS, _fresh(items))

    assert stats == type(stats)(nodes_added=1)
    assert _prop(graph, "Class", f"{_P}.a\ufffd", "source") == "keep"
    assert graph.query("MATCH (n:Class) RETURN count(n)").result_set == [[1]]
