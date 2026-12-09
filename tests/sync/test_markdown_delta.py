"""Markdown delta sync: a commit re-reads only the documents it changed (plus the documents whose links
reach one of them), and the result equals a full recompute -- documents, sections, links and the docs
stitch's MENTIONS and placeholders -- across forward, backward and repeated hops."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter

from ._helpers import (
    GitRepo,
    assert_graphs_equal,
    drop,
    dump,
    fresh_graph,
    ingest_dir,
    lang_report,
    walk_and_assert,
)


def _repo(tmp_path):
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "app/__init__.py": "",
        "app/core.py": "def settle():\n    return 1\n",
        "README.md": "# Readme\nSee [setup](docs/guide.md#setup) and `settle()`.\n",
        "docs/guide.md": "# Guide\n## Setup\nRun `settle()`.\n",
        "docs/other.md": "# Other\nLater: [later](new.md#later).\n",
    }).commit("base")]
    # A heading renamed: README's link to #setup falls back to the document.
    refs.append(repo.write({"docs/guide.md": "# Guide\n## Install\nRun `settle()` then `refund()`.\n"}).commit("edit"))
    # A new document an unchanged one already links into.
    refs.append(repo.write({"docs/new.md": "# New\n## Later\nText.\n"}).commit("add"))
    # Code only: `refund()` now resolves.
    refs.append(repo.write({"app/core.py": "def settle():\n    return 1\n\n\ndef refund():\n    return 2\n"}).commit("code"))
    refs.append(repo.mv("docs/new.md", "docs/renamed.md").commit("rename"))
    refs.append(repo.rm("docs/other.md").commit("delete"))
    return repo, refs


def test_markdown_delta_equals_full_recompute(falkordb_connection, tmp_path):
    repo, refs = _repo(tmp_path)
    walk = [*refs, refs[2], refs[0], refs[-1], refs[-1]]  # forward, backward, a leap, a repeat
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="demo", label="markdown")
    # base -> edit re-reads guide.md and README.md (its link points into guide.md), not other.md.
    assert lang_report(reports[1], "markdown").result.files_parsed == 2
    # A code-only commit re-reads no document.
    assert lang_report(reports[3], "markdown").result.files_parsed == 0


def test_markdown_file_save_equals_full_recompute(falkordb_connection, tmp_path):
    repo, _refs = _repo(tmp_path)
    incr = fresh_graph(falkordb_connection, "md_save_incr")
    full = fresh_graph(falkordb_connection, "md_save_full")
    try:
        ingest_dir(GraphWriter(incr), repo.root, "demo")
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nNow `refund()` only.\n"})  # saved, not committed
        report = ingest_dir(GraphWriter(incr), repo.root, "demo")
        assert lang_report(report, "markdown").result.files_parsed == 2
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(incr), "markdown file save")
    finally:
        drop(incr, full)


def test_an_rst_document_that_includes_a_changed_one_syncs_like_a_full_recompute(falkordb_connection, tmp_path):
    """An `.rst` document that includes a `.md` one is re-read when the `.md` changes, and only the full
    path reads reStructuredText: the delta falls back to it, so the graph still equals a full recompute."""
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "docs/index.rst": "Index\n=====\n\nCall :func:`settle`.\n\n.. include:: notes.md\n",
        "docs/notes.md": "# Notes\nFirst.\n",
        "docs/other.md": "# Other\nUntouched.\n",
    }).commit("base")]
    refs.append(repo.write({"docs/notes.md": "# Notes\n## Later\nSecond.\n"}).commit("edit"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", refs, project="demo",
                              label="rst includes md")
    # The full path re-reads every document, the untouched other.md too; the delta would read two.
    assert lang_report(reports[1], "markdown").result.files_parsed == 3


def test_a_sphinx_root_added_by_itself_relinks_the_unchanged_documents(falkordb_connection, tmp_path):
    """A leading-slash `:doc:` reads from the nearest `conf.py` folder: a commit that only adds a nested
    `conf.py` moves where an unchanged document's link points, and the graph still equals a full recompute."""
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "conf.py": "project = 'top'\n",
        "guide.rst": "Top guide\n=========\n\nText.\n",
        "docs/index.rst": "Index\n=====\n\nSee :doc:`/guide`.\n",
        "docs/guide.rst": "Docs guide\n==========\n\nText.\n",
    }).commit("base")]
    refs.append(repo.write({"docs/conf.py": "project = 'docs'\n"}).commit("nested root"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, refs[0]], project="demo",
                    label="sphinx root")


def test_a_docs_write_that_fails_leaves_no_commit_stamp(falkordb_connection, tmp_path, monkeypatch):
    """The stamp is cleared before the first write and set after the last, so a sync that fails between
    is never taken for done: the next one recomputes in full."""
    repo, _refs = _repo(tmp_path)
    g = fresh_graph(falkordb_connection, "md_stamp")
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        stamp = "MATCH (p:Project) WHERE p.id STARTS WITH 'markdown://' RETURN p.commit_sha"
        assert g.query(stamp).result_set[0][0]
        merge_edges = GraphWriter.merge_edges

        def failing(self, edges, *args, **kwargs):
            if any(e.rel_type in ("HAS_SECTION", "LINKS_TO") for e in edges):
                raise RuntimeError("write failed")
            return merge_edges(self, edges, *args, **kwargs)

        monkeypatch.setattr(GraphWriter, "merge_edges", failing)
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nText.\n"})  # saved: the incremental path
        report = ingest_dir(GraphWriter(g), repo.root, "demo")  # a failing language is reported, not raised
        assert lang_report(report, "markdown").error == "RuntimeError: write failed"
        assert g.query(stamp).result_set[0][0] is None
    finally:
        drop(g)


def test_a_failed_save_record_clears_the_stamp_so_a_revert_is_seen(falkordb_connection, tmp_path, monkeypatch):
    """The docs sync stamps the commit, then records which files are saved but not committed. If that
    record fails, the stamp goes too: a later revert of the file is then not taken for no change."""
    from auryn.core import incremental_scoped

    repo, _refs = _repo(tmp_path)
    g = fresh_graph(falkordb_connection, "md_record")
    full = fresh_graph(falkordb_connection, "md_record_full")
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        real = incremental_scoped.stamp_worktree

        def failing(writer, proj_id, source, suffixes):
            if ".md" in suffixes:
                raise RuntimeError("record failed")
            return real(writer, proj_id, source, suffixes)

        monkeypatch.setattr(incremental_scoped, "stamp_worktree", failing)
        original = (repo.root / "docs" / "guide.md").read_text()
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nText.\n"})  # saved, not committed
        report = ingest_dir(GraphWriter(g), repo.root, "demo")
        assert lang_report(report, "markdown").error == "RuntimeError: record failed"
        monkeypatch.setattr(incremental_scoped, "stamp_worktree", real)
        repo.write({"docs/guide.md": original})  # reverted: the committed text again
        ingest_dir(GraphWriter(g), repo.root, "demo")
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(g), "revert after a failed save record")
    finally:
        drop(g, full)

