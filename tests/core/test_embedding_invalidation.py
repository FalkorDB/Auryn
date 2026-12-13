"""Embeddings stay fresh across resyncs: when a node's content changes, its stale embedding is
cleared so the embed worker recomputes it -- while unchanged nodes keep theirs. Covers both write
paths: graph_sync.stream_apply (every git-language recompute-and-diff) and
GraphWriter.apply_delta (the scoped incremental engine). Embedded FalkorDB + a fake embedder.
"""

from __future__ import annotations

import pytest

pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")

from auryn.core.embeddings.worker import embed_graph
from auryn.core.graph_client import FalkorDBConfig, GraphWriter, connect_client
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from auryn.core.graph_sync import compute_delta, stream_apply


class FakeEmbedder:
    model_id = "fake-test-model"
    dim = 3

    def embed(self, texts):
        return [[float(len(t)), 1.0, 2.0] for t in texts]

    def embed_query(self, text):
        return [float(len(text)), 1.0, 2.0]


@pytest.fixture
def writer(tmp_path):
    config = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "inv.db"), graph_name="inv_test")
    return GraphWriter(connect_client(config).select_graph(config.graph_name))


def _embedding(writer, node_id):
    return writer.ro_query(f"MATCH (n:Function {{id:'{node_id}'}}) RETURN n.embedding").result_set[0][0]


def test_stream_apply_clears_only_changed_node_embedding(writer):
    def make(src_f1):
        def gen():
            yield GraphNode("Function", {"id": "p/f1"}, {"name": "f", "source": src_f1, "doc": ""})
            yield GraphNode("Function", {"id": "p/f2"}, {"name": "g", "source": "stable", "doc": ""})
        return gen

    writer.setup_schema([NodeSchema("Function")])  # create the graph + id index, as a real sync does
    stream_apply(writer, "p", ["Function"], make("version-one"))
    embed_graph(writer, FakeEmbedder())
    assert _embedding(writer, "p/f1") is not None
    assert _embedding(writer, "p/f2") is not None

    # Resync: only f1's source changes.
    stats, _, _ = stream_apply(writer, "p", ["Function"], make("version-two-different"))
    assert stats.nodes_updated == 1
    assert _embedding(writer, "p/f1") is None  # stale embedding cleared -> re-queued
    assert _embedding(writer, "p/f2") is not None  # unchanged -> embedding kept

    # The cleared node is re-embedded on the next embed pass; the untouched one is not re-done.
    stats2 = embed_graph(writer, FakeEmbedder())
    assert stats2.scanned == 1 and stats2.embedded == 1
    assert _embedding(writer, "p/f1") is not None


def test_apply_delta_clears_changed_node_embedding(writer):
    writer.merge_nodes([GraphNode("Function", {"id": "p/f1"}, {"name": "f", "source": "v1", "doc": ""})])
    embed_graph(writer, FakeEmbedder())
    assert _embedding(writer, "p/f1") is not None

    cur_nodes, cur_edges = writer.read_fingerprints("p", ["Function"])
    target = [GraphNode("Function", {"id": "p/f1"}, {"name": "f", "source": "v2-changed", "doc": ""})]
    delta = compute_delta(cur_nodes, cur_edges, target)
    assert len(delta.nodes_to_upsert) == 1  # content changed -> upsert

    writer.apply_delta(delta)
    assert _embedding(writer, "p/f1") is None  # cleared by apply_delta's invalidation


def test_apply_delta_noop_on_unchanged_node_keeps_embedding(writer):
    writer.merge_nodes([GraphNode("Function", {"id": "p/f1"}, {"name": "f", "source": "v1", "doc": ""})])
    embed_graph(writer, FakeEmbedder())

    cur_nodes, cur_edges = writer.read_fingerprints("p", ["Function"])
    # Same content -> compute_delta yields no upserts -> apply_delta clears nothing.
    target = [GraphNode("Function", {"id": "p/f1"}, {"name": "f", "source": "v1", "doc": ""})]
    delta = compute_delta(cur_nodes, cur_edges, target)
    assert delta.nodes_to_upsert == []

    writer.apply_delta(delta)
    assert _embedding(writer, "p/f1") is not None  # untouched

def _class_embedding(writer, node_id):
    return writer.ro_query("MATCH (n:Class {id: $id}) RETURN n.embedding", {"id": node_id}).result_set[0][0]


def _member_graph(writer, rel_type):
    owner = GraphNode("Class", {"id": "p/type"}, {"name": "Widget", "source": "class Widget:"})
    untouched = GraphNode("Class", {"id": "p/untouched"}, {"name": "Other", "source": "class Other:"})
    label = {"HAS_METHOD": "Method", "HAS_FIELD": "Field", "HAS_PROPERTY": "Property"}[rel_type]
    member = GraphNode(label, {"id": "p/member"}, {"name": "length", "signature": "def length(self) -> int"})
    writer.merge_nodes([owner, untouched, member])
    return GraphEdge(rel_type, "Class", owner.key, label, member.key, {})


@pytest.mark.parametrize("rel_type", ["HAS_METHOD", "HAS_FIELD", "HAS_PROPERTY"])
@pytest.mark.parametrize("bulk", [False, True])
def test_member_edges_only_refresh_the_owning_type(writer, rel_type, bulk):
    edge = _member_graph(writer, rel_type)
    delete = (edge.rel_type, edge.from_label, edge.from_key, edge.to_label, edge.to_key)
    embed_graph(writer, FakeEmbedder())
    original = _class_embedding(writer, "p/type")
    untouched = _class_embedding(writer, "p/untouched")

    (writer.merge_edges([edge]) if bulk else writer.merge_edge(edge))
    assert _class_embedding(writer, "p/type") is None
    assert _class_embedding(writer, "p/untouched") == untouched
    assert embed_graph(writer, FakeEmbedder()).embedded == 1
    with_member = _class_embedding(writer, "p/type")
    assert with_member != original

    (writer.merge_edges([edge]) if bulk else writer.merge_edge(edge))
    assert _class_embedding(writer, "p/type") == with_member  # idempotent merge

    (writer.delete_edges([delete]) if bulk else writer.delete_edge(*delete))
    assert _class_embedding(writer, "p/type") is None
    assert embed_graph(writer, FakeEmbedder()).embedded == 1
    assert _class_embedding(writer, "p/type") == original


def test_embedding_built_before_membership_changed_remains_pending(writer):
    edge = _member_graph(writer, "HAS_METHOD")

    class ChangeMembershipWhileEmbedding(FakeEmbedder):
        def embed(self, texts):
            writer.merge_edges([edge])
            return super().embed(texts)

    assert embed_graph(writer, ChangeMembershipWhileEmbedding()).embedded == 1
    assert _class_embedding(writer, "p/type") is None
    assert _class_embedding(writer, "p/untouched") is not None
    assert embed_graph(writer, FakeEmbedder()).embedded == 1
    assert _class_embedding(writer, "p/type") is not None
