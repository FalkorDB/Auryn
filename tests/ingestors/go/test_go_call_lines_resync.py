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


def test_method_candidate_ids_cover_every_kind_and_arity_but_never_reach_removal_detection():
    # The co-definer seek must find the emitted id whatever kind/arity the owner's declaration (maybe in
    # another file, maybe a twin of different arity) gives it; the EXACT defined-ids list must not carry
    # these guesses, or a real removal (a type gaining a parameter) would be hidden.
    from auryn.ingestors.go import ids, incremental, resolution
    from auryn.ingestors.go.file_parser import parse_source
    proj = ids.project_id("demo")
    meth = parse_source(b"package p\nfunc (x * /* c */ Pair[K, /* c */ V]) M() {}\n", "p/b.go")
    assert meth.functions[0].receiver.type_arity == 2
    pid = ids.package_id(proj, resolution._pkg_key(resolution._dir_of(meth.path), meth.package))
    cands = set(incremental._go_method_candidate_ids(meth, proj))
    for kind in ids.TYPE_KINDS:
        for arity in (1, 2, 3):  # grouped `[K, V any]` -> 1; exact -> 2; a twin's wider declaration -> 3
            assert ids.method_id(ids.type_id(pid, kind, "Pair", [""] * arity), "M", []) in cands
    assert not any(lbl == "Method" for _, lbl in incremental._go_defined_symbol_ids(meth, proj))
