"""Trigger: a save in a git working tree that moves a document into or out of a language folder
(markdown copies.py, which decides by the path alone). The incremental resync must end where a full
recompute of the same files ends; an edit to a translation reads nothing."""

from __future__ import annotations

import pytest

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir, lang_report

BASE = {
    "README.md": "# Demo\n",
    "docs/zh/guide.md": "# 指南\n重试最多三次。\n",
    "docs/zh/setup.md": "# 安装\n运行。\n",
}
ENGLISH = {
    "docs/en/guide.md": "# Guide\nRetries are capped at three.\n",
    "docs/en/setup.md": "# Setup\nRun it.\n",
}


@pytest.fixture
def repo(tmp_path):
    r = GitRepo.init(tmp_path / "wt").write(BASE)
    r.commit("v1")
    return r


def _docs(g):
    return sorted(r[0] for r in g.query("MATCH (d:Document) RETURN d.path").result_set)


def _same_as_full(conn, g, root, label):
    f = fresh_graph(conn, "copies_full")
    try:
        ingest_dir(GraphWriter(f), root, project="wt")
        assert_graphs_equal(dump(f), dump(g), label)
    finally:
        drop(f)


def test_a_document_moved_into_a_language_folder_leaves_and_moved_back_returns(repo, falkordb_connection):
    repo.write(ENGLISH).commit("en")
    g = fresh_graph(falkordb_connection, "copies")
    try:
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert _docs(g) == ["README.md", *sorted(ENGLISH)]
        repo.mv("docs/en/setup.md", "docs/de/setup.md")
        report = ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert lang_report(report, "docs").result.files_cached > 0, "expected the incremental path"
        assert _docs(g) == ["README.md", "docs/en/guide.md"]
        _same_as_full(falkordb_connection, g, repo.root, "moved into de/")

        repo.mv("docs/de/setup.md", "docs/en/setup.md")
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert _docs(g) == ["README.md", *sorted(ENGLISH)]
        _same_as_full(falkordb_connection, g, repo.root, "moved back to en/")
    finally:
        drop(g)


def test_an_edit_to_a_copy_changes_nothing_and_an_ordinary_edit_stays_incremental(repo, falkordb_connection):
    repo.write(ENGLISH).commit("en")
    g = fresh_graph(falkordb_connection, "copies")
    try:
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        repo.write({"docs/zh/guide.md": "# 指南\n重试最多五次。\n"})
        result = lang_report(ingest_dir(GraphWriter(g), repo.root, project="wt"), "docs").result
        assert _docs(g) == ["README.md", *sorted(ENGLISH)]
        assert result.files_parsed == 0  # a change to no document the docs read: nothing is read

        repo.write({"docs/en/guide.md": "# Guide\nRetries are capped at five.\n"})
        report = ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert lang_report(report, "docs").result.files_cached > 0, "expected the incremental path"
        _same_as_full(falkordb_connection, g, repo.root, "en edit")
    finally:
        drop(g)


def test_changing_the_copies_setting_rereads_the_docs_at_the_same_commit(repo, falkordb_connection, monkeypatch):
    repo.write(ENGLISH).commit("en")
    g = fresh_graph(falkordb_connection, "copies")
    try:
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert _docs(g) == ["README.md", *sorted(ENGLISH)]
        monkeypatch.setenv("AURYN_DOC_COPIES", "keep")
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert _docs(g) == sorted({**BASE, **ENGLISH})
        monkeypatch.delenv("AURYN_DOC_COPIES")
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert _docs(g) == ["README.md", *sorted(ENGLISH)]
    finally:
        drop(g)


def test_changing_the_copies_setting_with_a_new_commit_reads_the_docs_in_full(repo, falkordb_connection, monkeypatch):
    """A new commit's diff never lists the translations a changed setting adds or drops: the sync reads every
    document, as a first sync would."""
    repo.write(ENGLISH).commit("en")
    g = fresh_graph(falkordb_connection, "copies")
    try:
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        repo.write({"docs/en/setup.md": "# Setup\nRun it twice.\n"}).commit("edit")
        monkeypatch.setenv("AURYN_DOC_COPIES", "keep")
        ingest_dir(GraphWriter(g), repo.root, project="wt")
        assert _docs(g) == sorted({**BASE, **ENGLISH})
        _same_as_full(falkordb_connection, g, repo.root, "keep at a new commit")
    finally:
        drop(g)
