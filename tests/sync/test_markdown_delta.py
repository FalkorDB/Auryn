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
    ingest_repo,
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



# -- the stitch reads only the documents a change reaches ------------------------------------------------

def _stitched(report) -> dict:
    """The docs stitch's report of one ingest."""
    return report.enrichments["docs"]


def _code_repo(tmp_path):
    """Documents with no heading (one node each), each naming different code, and commits that change the
    code they name: an edit, an add, a removal, a move, a line shift under a line link, a library import,
    and code no document names."""
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "app/__init__.py": "",
        "app/core.py": "class Ledger:\n    def post(self):\n        return 1\n\n\ndef settle():\n    return 1\n",
        "app/other.py": "def unrelated():\n    return 1\n",
        "docs/a.md": "Call `Ledger.post` and `settle()`; see [the ledger](../app/core.py#L2).\n",
        "docs/b.md": "Later: `refund()`, and `anyio.to_thread.run_sync`.\n",
        "docs/c.md": "Use `unrelated()`.\n",
    }).commit("base")]
    refs.append(repo.write({"app/other.py": "def unrelated():\n    return 2\n"}).commit("edit other"))
    refs.append(repo.write({"app/core.py": "class Ledger:\n    def post(self):\n        return 1\n\n\n"
                                           "def settle():\n    return 1\n\n\ndef refund():\n    return 2\n"}).commit("add"))
    refs.append(repo.write({"app/core.py": "\n\nclass Ledger:\n    def post(self):\n        return 1\n\n\n"
                                           "def refund():\n    return 2\n"}).commit("remove settle, shift lines"))
    refs.append(repo.mv("app/core.py", "app/books.py").commit("move"))
    refs.append(repo.write({"app/other.py": "import anyio\n\n\ndef unrelated():\n    return anyio\n"}).commit("import"))
    refs.append(repo.write({"app/lonely.py": "def lonely():\n    return 1\n"}).commit("unnamed code"))
    refs.append(repo.write({"docs/c.md": "Use `unrelated()` and `lonely()`.\n"}).commit("doc only"))
    return repo, refs


def test_the_stitch_equals_a_full_recompute_across_code_changes(falkordb_connection, tmp_path, monkeypatch):
    """Every hop -- forward, backward, a leap -- re-reads only some documents, and the layer (edges,
    placeholders, each document's keys) equals the one a fresh full ingest builds; with every kind of
    mention on too."""
    repo, refs = _code_repo(tmp_path)
    walk = [*refs, refs[2], refs[0], refs[-1], refs[3]]
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="demo", label="stitch")
    from auryn.ingestors.docs.stitch import ALL_LINKS_ENV

    monkeypatch.setenv(ALL_LINKS_ENV, "all")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache2", walk, project="demo", label="stitch, all kinds")


def test_the_stitch_reads_only_the_documents_a_change_reaches(falkordb_connection, tmp_path):
    repo, refs = _code_repo(tmp_path)
    g = fresh_graph(falkordb_connection, "stitch_reads")
    try:
        read = [_stitched(ingest_repo(GraphWriter(g), repo, ref, tmp_path / "cache", "demo"))["documents"]
                for ref in refs]
    finally:
        drop(g)
    assert read == [
        3,  # the first sync reads every document
        1,  # other.py edited: c.md, which names its `unrelated`
        2,  # `refund` added to core.py: b.md names it, a.md names code in core.py
        2,  # `settle` removed from core.py: a.md named it; b.md names `refund` there
        2,  # core.py moved: a.md and b.md named code in it
        2,  # other.py imports anyio: c.md names code in it; b.md's `anyio.to_thread.run_sync` now names a library
        0,  # a file no document names: nothing to read
        1,  # c.md edited
    ]


def test_a_new_setting_or_unsettled_code_reads_every_document(falkordb_connection, tmp_path, monkeypatch):
    """Another `AURYN_DOC_LINKS` re-reads every document at the same commit, and so does a language whose
    sync didn't finish (its Project unstamped) -- until every language is back at the documents' commit."""
    from auryn.ingestors.docs.stitch import ALL_LINKS_ENV, stitch

    repo, refs = _code_repo(tmp_path)
    g = fresh_graph(falkordb_connection, "stitch_full")
    try:
        ingest_repo(GraphWriter(g), repo, refs[0], tmp_path / "cache", "demo")
        assert stitch(GraphWriter(g), full=False)["documents"] == 0  # nothing changed
        monkeypatch.setenv(ALL_LINKS_ENV, "all")
        assert stitch(GraphWriter(g), full=False)["documents"] == 3
        assert stitch(GraphWriter(g), full=False)["documents"] == 0

        g.query("MATCH (p:Project {id: 'python://demo'}) SET p.commit_sha = NULL")
        assert stitch(GraphWriter(g), full=False)["documents"] == 3
        assert stitch(GraphWriter(g), full=False)["documents"] == 3  # still not at one commit
        g.query("MATCH (p:Project {id: 'python://demo'}) SET p.commit_sha = $s", {"s": refs[0]})
        assert stitch(GraphWriter(g), full=False)["documents"] == 3  # the paths of the gap aren't known
        assert stitch(GraphWriter(g), full=False)["documents"] == 0
    finally:
        drop(g)


def test_a_saved_code_file_re_reads_the_documents_naming_it(falkordb_connection, tmp_path):
    """A working tree: a saved, uncommitted code edit reaches the documents that name its code, and the layer
    equals a full read of the same files."""
    repo, _refs = _code_repo(tmp_path)
    incr = fresh_graph(falkordb_connection, "stitch_save_incr")
    full = fresh_graph(falkordb_connection, "stitch_save_full")
    try:
        ingest_dir(GraphWriter(incr), repo.root, "demo")
        repo.write({"app/other.py": "def unrelated():\n    return 3\n\n\ndef refund():\n    return 1\n"})
        assert _stitched(ingest_dir(GraphWriter(incr), repo.root, "demo"))["documents"] == 2  # b.md, c.md
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(incr), "saved code file")
        repo.write({"app/other.py": "def unrelated():\n    return 3\n"})  # and back
        assert _stitched(ingest_dir(GraphWriter(incr), repo.root, "demo"))["documents"] == 2
        drop(full)
        full = fresh_graph(falkordb_connection, "stitch_save_full")
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(incr), "saved code file, reverted")
    finally:
        drop(incr, full)


def test_an_incremental_sync_counts_only_what_changed(falkordb_connection, tmp_path):
    """A rebuilt document's unchanged nodes and edges are written again but not counted: editing one
    section's text reports one node updated, though `b.md` (which links into `a.md`) is rebuilt with it."""
    repo = GitRepo.init(tmp_path / "repo")
    a = "# A\n\n## One\nfirst\n\n## Two\nsecond\n"
    refs = [repo.write({"docs/a.md": a, "docs/b.md": "# B\nSee [two](a.md#two).\n"}).commit("base")]
    refs.append(repo.write({"docs/a.md": a.replace("first", "first, edited")}).commit("edit"))
    refs.append(repo.write({"docs/a.md": a.replace("first", "first, edited") + "\n## Three\nthird\n"}).commit("add"))
    g = fresh_graph(falkordb_connection, "md_counts")
    try:
        ingest_repo(GraphWriter(g), repo, refs[0], tmp_path / "cache", "demo")
        edit = lang_report(ingest_repo(GraphWriter(g), repo, refs[1], tmp_path / "cache", "demo"), "docs").result
        assert (edit.nodes_added, edit.nodes_updated, edit.nodes_removed) == (0, 1, 0)
        assert (edit.edges_added, edit.edges_updated, edit.edges_removed) == (0, 0, 0)
        add = lang_report(ingest_repo(GraphWriter(g), repo, refs[2], tmp_path / "cache", "demo"), "docs").result
        assert (add.nodes_added, add.nodes_removed, add.edges_added, add.edges_removed) == (1, 0, 1, 0)
        assert add.nodes_updated <= 1  # at most section Two, whose end line may move
    finally:
        drop(g)
