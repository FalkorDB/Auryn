"""A parser upgrade reaches a graph already at the indexed commit (#1312): incremental == full.

Each language stamps the parser that made its subgraph on its Project (`_parse_version`, and
`_deep_parse_version` for a deep pass). A sync at the same commit re-parses the language's files when
the stamp differs from the installed parser, and is a no-op when it doesn't. A graph an "older parser"
made is simulated by a fake old stamp over a gutted graph: the gutting shows which syncs re-parsed.
"""

from __future__ import annotations

import pytest

from auryn.core import ingest, parser_version
from auryn.core.graph_client import GraphWriter
from auryn.core.ingest import ingest_repository
from sync._helpers import GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_repo
from sync.test_last_file_of_language import _FILES

_GUT = "MATCH (n) WHERE NOT n:Project DETACH DELETE n"


def _project(graph, language: str) -> str:
    return ingest._project_id(language, "app", None)


def _stamp(graph, pid: str, prop: str = parser_version.PARSE_VERSION):
    rows = graph.query(f"MATCH (p:Project {{id: $id}}) RETURN p.{prop}", {"id": pid}).result_set
    return rows[0][0] if rows else None


def test_every_language_declares_a_parser_version():
    for name, lang in ingest.discover_git_languages().items():
        assert lang.parser_version is not None, name
        assert lang.parser_version().startswith("auryn-core="), name
        assert lang.is_two_phase() == (lang.deep_parser_version is not None), name


@pytest.mark.parametrize("language", sorted(_FILES))
def test_another_parser_re_parses_at_the_same_commit(language, falkordb_connection, tmp_path):
    repo = GitRepo.init(tmp_path / "app").write(_FILES[language])
    sha = repo.commit()
    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    pid = _project(synced, language)
    try:
        ingest_repo(GraphWriter(synced), repo, sha, tmp_path / "c", "app")
        ingest_repo(GraphWriter(full), repo, sha, tmp_path / "c", "app")
        current = ingest.discover_git_languages()[language].parser_version()
        assert _stamp(synced, pid) == current
        # the same parser: a no-op, which the gutted graph shows (nothing put back)
        synced.query(_GUT)
        gutted = dump(synced)
        ingest_repo(GraphWriter(synced), repo, sha, tmp_path / "c", "app")
        assert_graphs_equal(gutted, dump(synced), f"{language} (same parser)")
        # another parser made it: every file of it is parsed again, as a fresh full build parses them
        synced.query("MATCH (p:Project {id: $id}) SET p._parse_version = 'old'", {"id": pid})
        ingest_repo(GraphWriter(synced), repo, sha, tmp_path / "c", "app")
        assert_graphs_equal(dump(full), dump(synced), f"{language} (another parser)")
        assert _stamp(synced, pid) == current
    finally:
        drop(synced, full)


def test_a_graph_stamped_by_no_parser_is_re_parsed_once(falkordb_connection, tmp_path, monkeypatch):
    """A graph from before the stamp is re-parsed once, then stamped: the syncs after it are no-ops that
    write nothing."""
    repo = GitRepo.init(tmp_path / "app").write(_FILES["python"])
    sha = repo.commit()
    g = fresh_graph(falkordb_connection)
    pid = _project(g, "python")
    try:
        ingest_repo(GraphWriter(g), repo, sha, tmp_path / "c", "app")
        g.query("MATCH (p:Project {id: $id}) REMOVE p._parse_version", {"id": pid})
        report = ingest_repo(GraphWriter(g), repo, sha, tmp_path / "c", "app")
        assert report.languages[0].result.files_parsed > 0
        assert _stamp(g, pid) is not None
        writes = []
        monkeypatch.setattr(parser_version, "stamp", lambda *a: writes.append(a))
        monkeypatch.setattr(parser_version, "forget_commits", lambda *a: writes.append(a))
        report = ingest_repo(GraphWriter(g), repo, sha, tmp_path / "c", "app")
        assert report.languages[0].result.files_parsed == 0 and writes == []
    finally:
        drop(g)


def test_the_next_commit_after_a_parser_change_parses_every_file(falkordb_connection, tmp_path):
    """Not only the files the commit touches: the incremental route is for a graph this parser made."""
    repo = GitRepo.init(tmp_path / "app").write({"a.py": "def f():\n    pass\n", "b.py": "def g():\n    pass\n"})
    first = repo.commit()
    second = repo.write({"a.py": "def f():\n    return 1\n"}).commit()
    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    pid = _project(synced, "python")
    try:
        ingest_repo(GraphWriter(synced), repo, first, tmp_path / "c", "app")
        synced.query("MATCH (n {name: 'g'}) DETACH DELETE n")  # what the older parser missed
        synced.query("MATCH (p:Project {id: $id}) SET p._parse_version = 'old'", {"id": pid})
        ingest_repo(GraphWriter(synced), repo, second, tmp_path / "c", "app")
        ingest_repo(GraphWriter(full), repo, second, tmp_path / "c", "app")
        assert_graphs_equal(dump(full), dump(synced), "python (next commit)")
    finally:
        drop(synced, full)


def _deep(writer, repo, sha, tmp_path, deep="inline"):
    return ingest_repository(writer, str(repo.root), ref=sha, project_name="app", cache_root=tmp_path / "c",
                             deep=deep, auto_install=False)


def test_another_deep_engine_re_parses_a_deep_graph_only(falkordb_connection, tmp_path):
    """The deep stamp counts on a graph the deep pass made; a fast-only graph doesn't depend on it."""
    pytest.importorskip("jedi")
    repo = GitRepo.init(tmp_path / "app").write(
        {"a.py": "class A:\n    def m(self):\n        pass\n\n\ndef f(a: A):\n    a.m()\n"})
    sha = repo.commit()
    synced, full, shallow = (fresh_graph(falkordb_connection) for _ in range(3))
    pid = _project(synced, "python")
    try:
        _deep(GraphWriter(synced), repo, sha, tmp_path)
        _deep(GraphWriter(full), repo, sha, tmp_path)
        deep_v = ingest.discover_git_languages()["python"].deep_parser_version()
        assert _stamp(synced, pid, parser_version.DEEP_PARSE_VERSION) == deep_v
        synced.query(_GUT)
        synced.query("MATCH (p:Project {id: $id}) SET p._deep_parse_version = 'old'", {"id": pid})
        _deep(GraphWriter(synced), repo, sha, tmp_path)
        assert_graphs_equal(dump(full), dump(synced), "python (another deep engine)")
        assert _stamp(synced, pid, parser_version.DEEP_PARSE_VERSION) == deep_v
        # a sync without a deep pass leaves a deep graph deep, whatever its deep stamp
        synced.query("MATCH (p:Project {id: $id}) SET p._deep_parse_version = 'old'", {"id": pid})
        _deep(GraphWriter(synced), repo, sha, tmp_path, deep="off")
        assert synced.query("MATCH (p:Project {id: $id}) RETURN p.depth", {"id": pid}).result_set[0][0] == "deep"
        # a fast-only graph with another deep stamp: no re-parse
        _deep(GraphWriter(shallow), repo, sha, tmp_path, deep="off")
        shallow.query(_GUT)
        shallow.query("MATCH (p:Project {id: $id}) SET p._deep_parse_version = 'old'", {"id": pid})
        gutted = dump(shallow)
        _deep(GraphWriter(shallow), repo, sha, tmp_path, deep="off")
        assert_graphs_equal(gutted, dump(shallow), "python (fast graph, another deep engine)")
    finally:
        drop(synced, full, shallow)


def test_a_fast_only_sync_keeps_a_deep_graph_and_a_faulty_version_reads_as_another():
    class Lang:
        language = "x"
        parser_version = staticmethod(lambda: "new")
        deep_parser_version = staticmethod(lambda: "deep-new")

    assert parser_version.stale(Lang, ("deep", None, None), deep_runs=False) is False  # a pre-stamp deep graph
    assert parser_version.stale(Lang, ("deep", "new", "deep-old"), deep_runs=True) is True
    assert parser_version.stale(Lang, ("fast", "old", None), deep_runs=False) is True

    class Faulty(Lang):
        @staticmethod
        def parser_version():
            raise RuntimeError("broken metadata")

    assert parser_version.stale(Faulty, ("fast", "new", None)) is True
