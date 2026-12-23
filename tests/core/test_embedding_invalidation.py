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


def _container_embedding(writer, label, node_id):
    return writer.ro_query(f"MATCH (n:{label} {{id: $id}}) RETURN n.embedding", {"id": node_id}).result_set[0][0]


@pytest.mark.parametrize(
    "container_label, rel_type, member_label, direction",
    [
        ("Module", "HAS_FUNCTION", "Function", "out"),
        ("Package", "HAS_TYPE", "Class", "out"),
        ("File", "DEFINES", "Function", "out"),
        ("Namespace", "HAS_FUNCTION", "Function", "out"),
        ("File", "DEFINED_IN", "Function", "in"),
        ("File", "DEFINED_IN", "Const", "in"),
    ],
)
@pytest.mark.parametrize("bulk", [False, True])
def test_container_member_edges_only_refresh_the_owning_container(
    writer, container_label, rel_type, member_label, direction, bulk
):
    owner = GraphNode(container_label, {"id": "p/owner"}, {"name": "pkg", "doc": "Owner container."})
    untouched = GraphNode(container_label, {"id": "p/untouched"}, {"name": "other", "doc": "Other container."})
    member = GraphNode(member_label, {"id": "p/member"}, {"name": "compute_thing"})
    writer.merge_nodes([owner, untouched, member])
    if direction == "out":
        edge = GraphEdge(rel_type, container_label, owner.key, member_label, member.key, {})
    else:
        edge = GraphEdge(rel_type, member_label, member.key, container_label, owner.key, {})
    delete = (edge.rel_type, edge.from_label, edge.from_key, edge.to_label, edge.to_key)

    embed_graph(writer, FakeEmbedder())
    original = _container_embedding(writer, container_label, "p/owner")
    untouched_vec = _container_embedding(writer, container_label, "p/untouched")
    assert original is not None and untouched_vec is not None

    (writer.merge_edges([edge]) if bulk else writer.merge_edge(edge))
    assert _container_embedding(writer, container_label, "p/owner") is None
    assert _container_embedding(writer, container_label, "p/untouched") == untouched_vec
    assert embed_graph(writer, FakeEmbedder()).embedded >= 1
    with_member = _container_embedding(writer, container_label, "p/owner")
    assert with_member is not None and with_member != original

    (writer.merge_edges([edge]) if bulk else writer.merge_edge(edge))
    assert _container_embedding(writer, container_label, "p/owner") == with_member  # idempotent merge

    (writer.delete_edges([delete]) if bulk else writer.delete_edge(*delete))
    assert _container_embedding(writer, container_label, "p/owner") is None
    assert _container_embedding(writer, container_label, "p/untouched") == untouched_vec
    assert embed_graph(writer, FakeEmbedder()).embedded >= 1
    assert _container_embedding(writer, container_label, "p/owner") == original


def test_container_non_member_edge_keeps_embedding(writer):
    a = GraphNode("Module", {"id": "p/a"}, {"name": "a", "doc": "Module A."})
    b = GraphNode("Module", {"id": "p/b"}, {"name": "b", "doc": "Module B."})
    edge = GraphEdge("IMPORTS", "Module", a.key, "Module", b.key, {})
    writer.merge_nodes([a, b])
    embed_graph(writer, FakeEmbedder())
    vec_a = _container_embedding(writer, "Module", "p/a")
    vec_b = _container_embedding(writer, "Module", "p/b")

    writer.merge_edge(edge)
    assert _container_embedding(writer, "Module", "p/a") == vec_a
    assert _container_embedding(writer, "Module", "p/b") == vec_b

    writer.delete_edge(edge.rel_type, edge.from_label, edge.from_key, edge.to_label, edge.to_key)
    assert _container_embedding(writer, "Module", "p/a") == vec_a
    assert _container_embedding(writer, "Module", "p/b") == vec_b


@pytest.mark.parametrize("label", ["File", "Module", "Package", "Namespace"])
@pytest.mark.parametrize("direction", ["out", "in"])
@pytest.mark.parametrize("bulk", [False, True])
def test_deleting_member_node_invalidates_owning_container(writer, label, direction, bulk):
    owner = GraphNode(label, {"id": "p/file"}, {"name": "a.py", "doc": "Owner container."})
    untouched = GraphNode(label, {"id": "p/other"}, {"name": "b.py", "doc": "Other container."})
    member = GraphNode("Function", {"id": "p/fn"}, {"name": "helper"})
    writer.merge_nodes([owner, untouched, member])
    if direction == "out":
        writer.merge_edge(GraphEdge("DEFINES", label, owner.key, "Function", member.key, {}))
    else:
        writer.merge_edge(GraphEdge("DEFINED_IN", "Function", member.key, label, owner.key, {}))
    embed_graph(writer, FakeEmbedder())
    untouched_vec = _container_embedding(writer, label, "p/other")
    assert _container_embedding(writer, label, "p/file") is not None

    if bulk:
        writer.delete_nodes([("Function", member.key)])
    else:
        writer.delete_node("Function", member.key)

    assert _container_embedding(writer, label, "p/file") is None
    assert _container_embedding(writer, label, "p/other") == untouched_vec


def _member_rev(writer, label, node_id):
    return writer.ro_query(
        f"MATCH (n:{label} {{id: $id}}) RETURN n._embedding_member_rev", {"id": node_id}
    ).result_set[0][0]


def test_deleting_nodes_invalidates_only_the_owners_that_list_them(writer):
    """One batched delete: a module's function, a class's method and a module's non-member child.
    Only the module and class whose member lists change go stale (once each); the module holding
    the non-member child, and the function calling the deleted one, keep their vectors."""
    nodes = [
        GraphNode("Module", {"id": "p/m"}, {"name": "m", "doc": "Module M."}),
        GraphNode("Module", {"id": "p/n"}, {"name": "n", "doc": "Module N."}),
        GraphNode("Class", {"id": "p/c"}, {"name": "C", "doc": "Class C."}),
        GraphNode("Function", {"id": "p/f"}, {"name": "f"}),
        GraphNode("Function", {"id": "p/caller"}, {"name": "caller", "source": "def caller(): f()"}),
        GraphNode("Method", {"id": "p/c.m"}, {"name": "meth"}),
        GraphNode("Variable", {"id": "p/v"}, {"name": "v"}),
    ]
    key = {n.key["id"]: n.key for n in nodes}
    writer.merge_nodes(nodes)
    writer.merge_edges([
        GraphEdge("HAS_FUNCTION", "Module", key["p/m"], "Function", key["p/f"], {}),
        GraphEdge("DEFINES", "Module", key["p/m"], "Function", key["p/caller"], {}),
        GraphEdge("HAS_VARIABLE", "Module", key["p/n"], "Variable", key["p/v"], {}),
        GraphEdge("HAS_METHOD", "Class", key["p/c"], "Method", key["p/c.m"], {}),
        GraphEdge("CALLS", "Function", key["p/caller"], "Function", key["p/f"], {}),
    ])
    embed_graph(writer, FakeEmbedder())
    rev = {(lbl, i): _member_rev(writer, lbl, i) or 0 for lbl, i in [("Module", "p/m"), ("Module", "p/n"), ("Class", "p/c")]}
    kept = {(lbl, i): _container_embedding(writer, lbl, i) for lbl, i in [("Module", "p/n"), ("Function", "p/caller")]}
    assert all(v is not None for v in kept.values())

    writer.delete_nodes([("Function", key["p/f"]), ("Method", key["p/c.m"]), ("Variable", key["p/v"])])

    assert _container_embedding(writer, "Module", "p/m") is None
    assert _member_rev(writer, "Module", "p/m") == rev[("Module", "p/m")] + 1
    assert _class_embedding(writer, "p/c") is None
    assert _member_rev(writer, "Class", "p/c") == rev[("Class", "p/c")] + 1
    for (lbl, i), vec in kept.items():
        assert _container_embedding(writer, lbl, i) == vec
    assert (_member_rev(writer, "Module", "p/n") or 0) == rev[("Module", "p/n")]


@pytest.mark.parametrize("bulk", [False, True])
def test_deleting_a_member_owned_twice_bumps_its_container_once(writer, bulk):
    """A File reaching the deleted function through both DEFINES and DEFINED_IN, and a Class through
    two member relations, each get exactly one revision bump."""
    file = GraphNode("File", {"id": "p/file"}, {"name": "a.py", "doc": "Owner file."})
    cls = GraphNode("Class", {"id": "p/c"}, {"name": "C", "doc": "Class C."})
    fn = GraphNode("Method", {"id": "p/fn"}, {"name": "helper"})
    writer.merge_nodes([file, cls, fn])
    writer.merge_edges([
        GraphEdge("DEFINES", "File", file.key, "Method", fn.key, {}),
        GraphEdge("DEFINED_IN", "Method", fn.key, "File", file.key, {}),
        GraphEdge("HAS_METHOD", "Class", cls.key, "Method", fn.key, {}),
        GraphEdge("HAS_PROPERTY", "Class", cls.key, "Method", fn.key, {}),
    ])
    embed_graph(writer, FakeEmbedder())
    rev = {lbl: _member_rev(writer, lbl, k) or 0 for lbl, k in [("File", "p/file"), ("Class", "p/c")]}

    if bulk:
        writer.delete_nodes([("Method", fn.key)])
    else:
        writer.delete_node("Method", fn.key)

    assert _member_rev(writer, "File", "p/file") == rev["File"] + 1
    assert _member_rev(writer, "Class", "p/c") == rev["Class"] + 1


@pytest.mark.parametrize("owner_first", [False, True])
def test_deleting_container_and_member_together_succeeds(writer, owner_first):
    owner = GraphNode("File", {"id": "p/file"}, {"name": "a.py", "doc": "Owner file."})
    member = GraphNode("Function", {"id": "p/fn"}, {"name": "helper"})
    writer.merge_nodes([owner, member])
    writer.merge_edge(GraphEdge("DEFINES", "File", owner.key, "Function", member.key, {}))
    writer.merge_edge(GraphEdge("DEFINED_IN", "Function", member.key, "File", owner.key, {}))
    items = [("File", owner.key), ("Function", member.key)]
    if not owner_first:
        items.reverse()
    writer.delete_nodes(items)
    assert writer.ro_query("MATCH (n) RETURN count(n)").result_set[0][0] == 0


@pytest.mark.parametrize("direction", ["out", "in"])
def test_container_embedding_built_before_membership_changed_remains_pending(writer, direction):
    owner = GraphNode("File", {"id": "p/file"}, {"name": "a.py", "doc": "Owner file."})
    untouched = GraphNode("File", {"id": "p/other"}, {"name": "b.py", "doc": "Other file."})
    member = GraphNode("Function", {"id": "p/fn"}, {"name": "helper"})
    writer.merge_nodes([owner, untouched, member])
    if direction == "out":
        edge = GraphEdge("DEFINES", "File", owner.key, "Function", member.key, {})
    else:
        edge = GraphEdge("DEFINED_IN", "Function", member.key, "File", owner.key, {})

    class ChangeMembershipWhileEmbedding(FakeEmbedder):
        def embed(self, texts):
            writer.merge_edges([edge])
            return super().embed(texts)

    embed_graph(writer, ChangeMembershipWhileEmbedding())
    assert _container_embedding(writer, "File", "p/file") is None
    assert _container_embedding(writer, "File", "p/other") is not None
    assert embed_graph(writer, FakeEmbedder()).embedded == 1
    assert _container_embedding(writer, "File", "p/file") is not None
