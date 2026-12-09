"""`related(direction="in", edge_types=["CALLS"])` crosses interface / base-class dispatch: a call written
against `IFileService.readFile` runs `FileService.readFile`, so its caller is a caller of the concrete method."""

from __future__ import annotations

from auryn.core import graph_queries as gq


def _seed(graph) -> None:
    graph.query(
        "CREATE (i:Interface {id: 'I', name: 'IStore'}), "
        "(im:Method {id: 'I.read', name: 'read'}), (i)-[:HAS_METHOD]->(im), "
        "(c:Class {id: 'C', name: 'Store'}), (c)-[:IMPLEMENTS]->(i), "
        "(cm:Method {id: 'C.read', name: 'read'}), (c)-[:HAS_METHOD]->(cm), "
        "(other:Method {id: 'C.write', name: 'write'}), (c)-[:HAS_METHOD]->(other), "
        "(direct:Function {id: 'direct', name: 'direct'}), (direct)-[:CALLS]->(cm), "
        "(viaI:Function {id: 'viaI', name: 'viaI'}), (viaI)-[:CALLS]->(im), "
        "(top:Function {id: 'top', name: 'top'}), (top)-[:CALLS]->(viaI), "
        "(w:Function {id: 'w', name: 'w'}), (w)-[:CALLS]->(other)"
    )


def test_callers_include_calls_made_through_the_interface(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=1)
    got = {r["id"]: r.get("via_dispatch", False) for r in out["related"]}
    assert got == {"direct": False, "viaI": True}  # not `w`: it calls a different method


def test_the_interface_hop_does_not_use_up_a_level(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=2)
    assert {r["id"] for r in out["related"]} == {"direct", "viaI", "top"}


def test_a_base_class_method_counts_like_an_interface_method(graph):
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (bm:Method {id: 'B.run', name: 'run'}), (b)-[:HAS_METHOD]->(bm), "
        "(s:Class {id: 'S', name: 'Sub'}), (s)-[:EXTENDS]->(b), "
        "(sm:Method {id: 'S.run', name: 'run'}), (s)-[:HAS_METHOD]->(sm), "
        "(x:Function {id: 'x', name: 'x'}), (x)-[:CALLS]->(bm)"
    )
    out = gq.related(graph, "S.run", "in", ["CALLS"])
    assert [(r["id"], r.get("via_dispatch")) for r in out["related"]] == [("x", True)]


def test_a_constructor_is_not_dispatched(graph):
    # Every subclass constructor calls the base constructor (`super()`); a caller of the base constructor
    # does not reach a subclass constructor, so those callers must not leak in.
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (bc:Method {id: 'B.ctor', name: 'constructor'}), "
        "(b)-[:HAS_METHOD]->(bc), (s:Class {id: 'S', name: 'Sub'}), (s)-[:EXTENDS]->(b), "
        "(sc:Method {id: 'S.ctor', name: 'constructor'}), (s)-[:HAS_METHOD]->(sc), (sc)-[:CALLS]->(bc), "
        "(o:Class {id: 'O', name: 'Other'}), (o)-[:EXTENDS]->(b), "
        "(oc:Method {id: 'O.ctor', name: 'constructor'}), (o)-[:HAS_METHOD]->(oc), (oc)-[:CALLS]->(bc), "
        "(mk:Function {id: 'mk', name: 'mk'}), (mk)-[:CALLS]->(sc)"
    )
    out = gq.related(graph, "S.ctor", "in", ["CALLS"], max_depth=2)
    assert {r["id"] for r in out["related"]} == {"mk"}  # not O.ctor (it calls Base's constructor)


def test_a_method_level_implements_edge_is_followed(graph):
    # The Go deep pass writes a concrete -> interface method IMPLEMENTS edge (no type-level one).
    graph.query(
        "CREATE (im:Method {id: 'I.m', name: 'M'}), (cm:Method {id: 'T.m', name: 'M'}), "
        "(cm)-[:IMPLEMENTS]->(im), (f:Function {id: 'f', name: 'f'}), (f)-[:CALLS]->(im)"
    )
    out = gq.related(graph, "T.m", "in", ["CALLS"])
    assert [r["id"] for r in out["related"]] == ["f"]


def test_other_traversals_are_unchanged(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS", "REFERENCES"])
    assert {r["id"] for r in out["related"]} == {"direct"}


def test_limit_truncates(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=2, limit=1)
    assert out["total"] == 1 and out["truncated"] is True
