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
