"""Markdown delta sync: a commit re-reads only the documents it changed (plus the documents whose links
reach one of them), and the result equals a full recompute -- documents, sections, links and the docs
stitch's LINKS_TO into code and placeholders -- across forward, backward and repeated hops."""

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
    assert lang_report(reports[1], "docs").result.files_parsed == 2
    # A code-only commit re-reads no document.
    assert lang_report(reports[3], "docs").result.files_parsed == 0


def test_markdown_file_save_equals_full_recompute(falkordb_connection, tmp_path):
    repo, _refs = _repo(tmp_path)
    incr = fresh_graph(falkordb_connection, "md_save_incr")
    full = fresh_graph(falkordb_connection, "md_save_full")
    try:
        ingest_dir(GraphWriter(incr), repo.root, "demo")
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nNow `refund()` only.\n"})  # saved, not committed
        report = ingest_dir(GraphWriter(incr), repo.root, "demo")
        assert lang_report(report, "docs").result.files_parsed == 2
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(incr), "markdown file save")
    finally:
        drop(incr, full)


def test_a_reread_document_keeps_the_stitchs_links_into_code(falkordb_connection, tmp_path, monkeypatch):
    """A document a change re-reads is rebuilt: its own edges (HAS_SECTION, LINKS_TO between documents) are
    replaced. Its LINKS_TO into code are the stitch's, and stay: a text edit that names the same code
    rewrites none of them."""
    from auryn.ingestors.docs import stitch

    repo = GitRepo.init(tmp_path / "repo")
    repo.write({
        "app/__init__.py": "",
        "app/core.py": "class Ledger:\n    def post(self):\n        return 1\n",
        "docs/guide.md": "# Guide\n## Setup\nCall `Ledger.post`.\n",
    }).commit("base")
    g = fresh_graph(falkordb_connection, "md_keep_links")
    real, applied = stitch._apply, []
    monkeypatch.setattr(stitch, "_apply", lambda *a, **k: applied.append(real(*a, **k)) or applied[-1])
    links = "MATCH (:Section {name: 'Setup'})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(f) RETURN f.name"
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        assert g.query(links).result_set == [["post"]]
        repo.write({"docs/guide.md": "# Guide\n## Setup\nCall `Ledger.post` once.\n"})  # saved: incremental
        report = ingest_dir(GraphWriter(g), repo.root, "demo")
        assert lang_report(report, "docs").result.files_parsed == 1
        assert applied[-1]["edges_written"] == 0
        assert g.query(links).result_set == [["post"]]
    finally:
        drop(g)


def test_a_commit_that_touches_no_document_reads_no_document(falkordb_connection, tmp_path, monkeypatch):
    """The docs phase of a code-only commit neither lists the tree nor reads the stored documents: only its
    stamp moves."""
    from auryn.ingestors.docs import git_sync

    repo = GitRepo.init(tmp_path / "repo")
    repo.write({"app/core.py": "def settle():\n    return 1\n",
                "docs/guide.md": "# Guide\nRun `settle()`.\n"}).commit("base")
    g = fresh_graph(falkordb_connection, "md_code_only")
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        stamp = "MATCH (p:Project) WHERE p.id STARTS WITH 'docs://' RETURN p.commit_sha"
        before = g.ro_query(stamp).result_set
        repo.write({"app/core.py": "def settle():\n    return 2\n"}).commit("code")

        def listed(*_args, **_kwargs):
            raise AssertionError("the docs phase listed the tree")

        reads: list[str] = []
        read = GraphWriter.ro_query
        monkeypatch.setattr(git_sync, "_list_documents", listed)
        monkeypatch.setattr(GraphWriter, "ro_query", lambda self, q, *a, **k: (reads.append(q), read(self, q, *a, **k))[1])
        report = ingest_dir(GraphWriter(g), repo.root, "demo")
        assert lang_report(report, "docs").error is None
        assert lang_report(report, "docs").result.files_parsed == 0
        assert not [q for q in reads if "RETURN d.path, d.id, d.links" in q]
        after = g.ro_query(stamp).result_set
        assert len(after) == 1 and after != before  # the stamp moved to the new commit
    finally:
        drop(g)


def test_a_docs_write_that_fails_leaves_no_commit_stamp(falkordb_connection, tmp_path, monkeypatch):
    """The stamp is cleared before the first write and set after the last, so a sync that fails between
    is never taken for done: the next one recomputes in full."""
    repo, _refs = _repo(tmp_path)
    g = fresh_graph(falkordb_connection, "md_stamp")
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        stamp = "MATCH (p:Project) WHERE p.id STARTS WITH 'docs://' RETURN p.commit_sha"
        assert g.query(stamp).result_set[0][0]
        merge_edges = GraphWriter.merge_edges

        def failing(self, edges, *args, **kwargs):
            if any(e.rel_type in ("HAS_SECTION", "LINKS_TO") for e in edges):
                raise RuntimeError("write failed")
            return merge_edges(self, edges, *args, **kwargs)

        monkeypatch.setattr(GraphWriter, "merge_edges", failing)
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nText.\n"})  # saved: the incremental path
        report = ingest_dir(GraphWriter(g), repo.root, "demo")  # a failing language is reported, not raised
        assert lang_report(report, "docs").error == "RuntimeError: write failed"
        assert g.query(stamp).result_set[0][0] is None
    finally:
        drop(g)


def test_a_document_that_failed_to_read_is_read_again_by_the_next_sync(falkordb_connection, tmp_path, monkeypatch):
    """A document that fails to read is left out of that sync, and so is the commit stamp: the next sync,
    even with no file changed, reads it again (a stamp would have it skip the commit as done). Both the
    full and the incremental path."""
    from auryn.ingestors.docs import git_sync

    repo, _refs = _repo(tmp_path)
    g = fresh_graph(falkordb_connection, "md_retry")
    real = git_sync.parse_source

    def failing(data):
        if b"# Guide" in data:
            raise OSError("read failed")
        return real(data)

    docs = "MATCH (d:Document) RETURN d.path ORDER BY d.path"
    try:
        for edit in (None, {"docs/guide.md": "# Guide\n## Renamed\nText.\n"}):  # full path, then a saved edit
            if edit:
                repo.write(edit)
            monkeypatch.setattr(git_sync, "parse_source", failing)
            ingest_dir(GraphWriter(g), repo.root, "demo")
            assert ["docs/guide.md"] not in g.query(docs).result_set
            monkeypatch.setattr(git_sync, "parse_source", real)  # the failure is gone; no file changed
            ingest_dir(GraphWriter(g), repo.root, "demo")
            assert ["docs/guide.md"] in g.query(docs).result_set
    finally:
        drop(g)


def test_the_stamp_and_the_saved_files_record_land_in_one_write(falkordb_connection, tmp_path, monkeypatch):
    """The docs sync records which files are saved but not committed in the same write as its commit
    stamp. Here the database goes down right after the stamp: nothing is left to write, so a later
    revert of the file is still seen (with a second write, the stamp would stand on the old record)."""
    from auryn.ingestors.docs import git_sync

    repo, _refs = _repo(tmp_path)
    g = fresh_graph(falkordb_connection, "md_record")
    full = fresh_graph(falkordb_connection, "md_record_full")
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        state = {"docs": False, "down": False}
        real_sync = git_sync.sync_at

        def docs_sync(*args, **kwargs):
            state["docs"] = True
            try:
                return real_sync(*args, **kwargs)
            finally:
                state["docs"] = False

        def failing(name):
            real = getattr(GraphWriter, name)

            def call(self, *args, **kwargs):
                if state["docs"] and state["down"]:
                    raise RuntimeError("database down")
                out = real(self, *args, **kwargs)
                if name == "merge_nodes" and state["docs"] and any(
                        n.label == "Project" and n.properties.get("commit_sha") for n in args[0]):
                    state["down"] = True  # the stamp is written: the database goes down now
                return out
            return call

        for name in ("query", "ro_query", "merge_nodes", "merge_edges", "node_exists", "get_property"):
            monkeypatch.setattr(GraphWriter, name, failing(name))
        monkeypatch.setattr(git_sync, "sync_at", docs_sync)
        original = (repo.root / "docs" / "guide.md").read_text()
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nText.\n"})  # saved, not committed
        ingest_dir(GraphWriter(g), repo.root, "demo")
        assert state["down"]  # the stamp was written, then the database went down
        monkeypatch.undo()
        repo.write({"docs/guide.md": original})  # reverted: the committed text again
        ingest_dir(GraphWriter(g), repo.root, "demo")
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(g), "revert after the database went down")
    finally:
        drop(g, full)


def test_a_repository_with_no_commit_yet_still_gets_its_documents(falkordb_connection, tmp_path):
    """No HEAD means no base to diff against: the documents are still written and the next sync
    recomputes in full."""
    repo = GitRepo.init(tmp_path / "fresh")
    repo.write({"docs/guide.md": "# Guide\n## Setup\nText.\n"})
    g = fresh_graph(falkordb_connection, "md_no_commit")
    try:
        report = ingest_dir(GraphWriter(g), repo.root, "demo")
        assert lang_report(report, "docs").error is None
        assert g.query("MATCH (s:Section {name: 'Setup'}) RETURN count(s)").result_set[0][0] == 1
        rows = g.query("MATCH (p:Project) WHERE p.id STARTS WITH 'docs://' "
                       "RETURN p.commit_sha, p.base_commit").result_set
        assert rows[0][0] and rows[0][1] is None
    finally:
        drop(g)

