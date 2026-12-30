"""The docs tier at one commit: changing the dependency policy (`auryn ingest --include-deps`, see
core/dep_policy.py) re-reads it, so `vendor/...` documents come and go as a fresh ingest with that setting
reads them; a document that can't be read is reported to the caller, then read on the next try; and one
saved during the sync stops it."""

from __future__ import annotations

import pytest

from auryn.core import dep_policy
from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.docs import git_sync

from ._helpers import GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir, ingest_repo, lang_report

FILES = {"README.md": "# App\n\nUses the vendored lib.\n", "vendor/lib/README.md": "# Lib\n\nThe vendored lib.\n"}


def _docs(g):
    return sorted(r[0] for r in g.query("MATCH (d:Document) RETURN d.path").result_set)


@pytest.mark.parametrize("source", ["commit", "worktree"])
def test_the_dependency_policy_changes_what_a_same_commit_docs_resync_reads(
        tmp_path, falkordb_connection, monkeypatch, source):
    repo = GitRepo.init(tmp_path / "wt").write(FILES)
    sha = repo.commit("c")

    def ingest(graph):
        if source == "commit":
            return ingest_repo(GraphWriter(graph), repo, sha, tmp_path / "cache", project="wt")
        return ingest_dir(GraphWriter(graph), repo.root, project="wt")

    g = fresh_graph(falkordb_connection, "deps")
    try:
        for deps, expected in (("0", ["README.md"]), ("1", sorted(FILES)), ("0", ["README.md"])):
            monkeypatch.setenv(dep_policy.ENV, deps)
            ingest(g)
            assert _docs(g) == expected, f"deps={deps}"
            f = fresh_graph(falkordb_connection, "deps_full")
            try:
                ingest(f)
                assert_graphs_equal(dump(f), dump(g), f"deps={deps}")
            finally:
                drop(f)
    finally:
        drop(g)


def test_a_document_that_cannot_be_read_is_reported_then_read_on_retry(tmp_path, falkordb_connection, monkeypatch):
    repo = GitRepo.init(tmp_path / "wt").write({"README.md": FILES["README.md"]})
    sha = repo.commit("c")
    parse = git_sync.parse_source

    def unreadable(data):
        raise OSError("unreadable")

    g = fresh_graph(falkordb_connection, "unreadable")
    try:
        monkeypatch.setattr(git_sync, "parse_source", unreadable)
        docs = lang_report(ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", project="wt"), "docs")
        assert docs.result.broken_files == ["README.md"]
        assert docs.to_dict()["broken_files"] == ["README.md"]
        assert _docs(g) == []
        monkeypatch.setattr(git_sync, "parse_source", parse)
        docs = lang_report(ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", project="wt"), "docs")
        assert docs.result.broken_files == [] and _docs(g) == ["README.md"]  # the same commit, read again
    finally:
        drop(g)


def test_a_document_saved_during_the_sync_stops_it(tmp_path, falkordb_connection, monkeypatch):
    """A document saved between the listing and its read is not unreadable: dropping it would remove its
    nodes. The sync stops with nothing written, on a first read and on a resync; the next one reads it."""
    repo = GitRepo.init(tmp_path / "wt").write({"README.md": "# App\n"})
    repo.commit("c")
    readme = repo.root / "README.md"
    read_blob = LocalDirectorySource.read_blob

    def save(line):
        readme.write_text(readme.read_text() + f"{line}\n")

    def saved_first(source, content_hash):
        save("Saved during the sync.")
        return read_blob(source, content_hash)

    def sync():
        return lang_report(ingest_dir(GraphWriter(g), repo.root, project="wt"), "docs")

    def text():
        return [r[0] for r in g.query("MATCH (s:Section) RETURN s.doc").result_set]

    g = fresh_graph(falkordb_connection, "saved_during")
    try:
        for saves in (1, 2):  # a first read, then a resync
            save("An edit.")
            before = text()
            with monkeypatch.context() as m:
                m.setattr(LocalDirectorySource, "read_blob", saved_first)
                docs = sync()
            assert docs.result is None and "README.md changed during ingestion" in docs.error
            assert text() == before
            assert sync().result.broken_files == []
            [section] = text()
            assert section.count("Saved during the sync.") == section.count("An edit.") == saves
    finally:
        drop(g)
