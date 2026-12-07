"""#950: a CALLS edge whose caller id gains a second definer on a resync loses its `lines` -- the writer's
`SET r += props` never removes an omitted key, so the emitter sets `lines` to None (a dropped null property)."""

from __future__ import annotations

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

_FIRST = 'package app\nfunc helper() {}\nfunc init() {\n\thelper()\n}\n'
_SECOND = 'package app\nfunc init() {\n\thelper()\n}\n'
_QUERY = ("MATCH (a)-[r:CALLS]->(b) WHERE toLower(a.name) = 'init' AND toLower(b.name) = 'helper' "
          "RETURN r.lines")


def test_an_edge_loses_its_lines_when_its_caller_id_gains_a_second_definer(graph, tmp_path):
    (tmp_path / 'a.go').write_text(_FIRST)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="rs", deep="off")
    assert graph.ro_query(_QUERY).result_set == [[[4]]]
    (tmp_path / 'b.go').write_text(_SECOND)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="rs", deep="off")
    assert graph.ro_query(_QUERY).result_set == [[None]]


def test_method_symbol_ids_cover_every_kind_and_grouped_generic_arity():
    # The co-definer lookup must find the emitted id even when the receiver's type is declared in
    # another file with another kind, or with grouped params (`[K, V any]` records one name).
    from auryn.ingestors.go import ids, incremental, resolution
    from auryn.ingestors.go.file_parser import parse_source
    proj = ids.project_id("demo")
    decl = parse_source(b"package p\ntype Pair[K, V any] struct{}\n", "p/a.go")
    meth = parse_source(b"package p\nfunc (x *Pair[K, /* c */ V]) M() {}\n", "p/b.go")
    pid = ids.package_id(proj, resolution._pkg_key(resolution._dir_of(decl.path), decl.package))
    t = decl.types[0]
    emitted = ids.method_id(ids.type_id(pid, t.kind, t.name, t.type_parameters), "M", [])
    assert emitted in {i for i, _ in incremental._go_defined_symbol_ids(meth, proj)}
