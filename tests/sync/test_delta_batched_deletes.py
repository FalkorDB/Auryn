"""Deleting many program-global symbols in one resync costs as many queries as deleting a few.

Each deleted symbol used to take one range delete per node label plus one for itself, so a resync over
many commits ran thousands of them.
"""

from __future__ import annotations

import pytest

from auryn.core import graph_client
from auryn.core.graph_client import GraphWriter
from auryn.core.incremental_scoped import _nested_children
from auryn.ingestors.c.incremental import C_SPEC
from sync._helpers import GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_repo

_SOURCES = {
    "c": ("src/a.c", lambda n: "".join(f"int f{i}(int x, int y) {{ return x; }}\nstruct s{i} {{ int m; }};\n"
                                       for i in range(n))),
    "java": ("src/A.java", lambda n: "".join(f"class T{i} {{ int m; int f(int x) {{ return x; }} }}\n"
                                             for i in range(n))),
}


def _queries(monkeypatch, graph, run) -> int:
    """How many queries `run` sends to `graph`, reads and writes, but for the catalog polls while an
    index builds (graph_client.await_indexes), whose number depends on time. The patch is on the class,
    so it also sees every other graph's queries in this process: a thread an earlier test left running
    (test_nudge_hook's abandoned slow lookup) counted one more (#1405)."""
    sent = []
    with monkeypatch.context() as m:
        for name in ("query", "ro_query"):
            real = getattr(type(graph), name)
            m.setattr(type(graph), name, lambda self, *a, _real=real, **k: (
                sent.append(a) if self.name == graph.name else None, _real(self, *a, **k))[1])
        run()
    return sum("db.indexes" not in str(a[0]) for a in sent)


@pytest.mark.parametrize("language", sorted(_SOURCES))
def test_deleting_more_symbols_runs_no_more_queries(language, falkordb_connection, tmp_path, monkeypatch):
    monkeypatch.setattr(graph_client, "_LIST_CHUNK", 2_000)  # the real size: conftest shrinks it to 3
    path, source = _SOURCES[language]
    repo = GitRepo.init(tmp_path / "app").write({path: source(41)})
    refs = {41: repo.commit()}
    for n in (40, 1):
        refs[n] = repo.write({path: source(n)}).commit()
    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    try:
        def sync(n, graph=synced):
            ingest_repo(GraphWriter(graph), repo, refs[n], tmp_path / "c", "app")

        sync(41)
        few = _queries(monkeypatch, synced, lambda: sync(40))
        many = _queries(monkeypatch, synced, lambda: sync(1))
        sync(1, full)
        assert_graphs_equal(dump(full), dump(synced), language)
        assert many <= few, (few, many)
    finally:
        drop(synced, full)


def test_nested_children_follows_every_level_and_nothing_else(falkordb_connection):
    g = fresh_graph(falkordb_connection)
    try:
        g.query("CREATE (t:Struct:Entity {id: 'c://p.t'})-[:HAS_FIELD]->(f:Field:Entity {id: 'c://p.t.f'})"
                "-[:HAS_PARAMETER]->(:Parameter:Entity {id: 'c://p.t.f.x'}), "
                "(t)-[:NOTE]->(:NotOfC:Entity {id: 'c://p.t.note'}), "
                "(t)-[:CALLS]->(o:Struct:Entity {id: 'c://p.tother'})-[:HAS_FIELD]->(:Field:Entity {id: 'c://p.tother.f'})")
        w = GraphWriter(g)
        assert _nested_children(w, C_SPEC, ["c://p.t"]) == ["c://p.t.f", "c://p.t.f.x"]
        assert _nested_children(w, C_SPEC, []) == []
    finally:
        drop(g)
