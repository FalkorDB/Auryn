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

        original = (repo.root / "docs" / "guide.md").read_text()
        repo.write({"docs/guide.md": "# Guide\n## Renamed\nText.\n"})  # saved, not committed
        with monkeypatch.context() as patch:
            for name in ("query", "ro_query", "merge_nodes", "merge_edges", "node_exists", "get_property"):
                patch.setattr(GraphWriter, name, failing(name))
            patch.setattr(git_sync, "sync_at", docs_sync)
            ingest_dir(GraphWriter(g), repo.root, "demo")
        assert state["down"]  # the stamp was written, then the database went down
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


def test_what_a_js_or_python_module_may_hold_equals_a_full_recompute(falkordb_connection, tmp_path, monkeypatch):
    """A name held back follows the module it is written with: an `index.ts` that re-exports goes, and comes back
    defining the name; one is added at the root; a `both.ts` hides `both/index.ts`, and goes; a Python module with
    only a constant is added. And a name two files share becomes one file's."""
    from auryn.ingestors.docs.stitch import ALL_LINKS_ENV

    def example(line):
        return f"```ts\n{line}\n```\n"

    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "src/a.ts": "export function runIt(): number {\n  return 1;\n}\n",
        "src/index.ts": "export * from './a';\n",
        "app/__init__.py": "",
        "app/core.py": "MAX_N = 3\n\n\ndef settle_it():\n    return 1\n",
        "app/other.py": "def settle_it():\n    return 2\n",
        "docs/barrel.md": example("import { runIt } from '../src';"),
        "docs/built.md": example("import { runIt } from '../src/index.js';"),
        "docs/root.md": example("import { atRoot } from '..';"),
        "src/both/index.ts": "export function twin(): number {\n  return 1;\n}\n",
        "docs/both.md": example("import { twin } from '../src/both';"),
        "docs/names.md": "`app.core.MAX_N` and `app.late.MAX_M`.\n",
        "docs/shared.md": "Call `settle_it()`.\n",
    }).commit("base")]
    refs.append(repo.rm("src/index.ts").rm("app/other.py").write({"src/both.ts": "export * from './a';\n"}).commit(
        "the re-exporting module goes, and one settle_it; both.ts comes before both/index.ts"))
    refs.append(repo.write({"index.ts": "export function atRoot(): number {\n  return 1;\n}\n",
                            "app/late.py": "MAX_M = 1\n"}).commit("a root module, and one with only a constant"))
    refs.append(repo.write({"src/index.ts": "export function runIt(): number {\n  return 2;\n}\n"}).rm(
        "app/core.py").rm("src/both.ts").commit("index.ts comes back with the name; the constant's module and both.ts go"))
    marks, links = {}, {}

    def check(graph, ref):
        marks[ref] = [n for n, in graph.query("MATCH (p:CodeRef) RETURN p.name ORDER BY p.name").result_set]
        links[ref] = [n for n, in graph.query(
            "MATCH ()-[r:LINKS_TO {via: 'import'}]->(t) RETURN t.name ORDER BY t.name").result_set]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, refs[1], refs[0]], project="demo",
                    label="held back", check_hop=check)
    assert [marks[ref] for ref in refs] == [
        ["app.late.MAX_M"], ["app.late.MAX_M"], [], ["app.core.MAX_N", "settle_it"],
    ]
    assert [links[ref] for ref in refs] == [["twin"], [], ["atRoot"], ["atRoot", "runIt", "runIt", "twin"]]
    monkeypatch.setenv(ALL_LINKS_ENV, "all")  # `settle_it` links: its count goes with the second file
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache2", [refs[0], refs[1], refs[0]], project="demo",
                    label="held back, all kinds")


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


def test_code_indexed_later_at_the_same_commit_is_linked(falkordb_connection, tmp_path, monkeypatch):
    """No path changes when a language plugin is installed after the documents were read: the stitch reads every
    document once more, and the graph equals one built with the language there from the start."""
    from auryn.core import ingest

    repo, _refs = _code_repo(tmp_path)
    g = fresh_graph(falkordb_connection, "stitch_later")
    full = fresh_graph(falkordb_connection, "stitch_later_full")
    installed = ingest.discover_git_languages()
    try:
        with monkeypatch.context() as m:
            m.setattr(ingest, "discover_git_languages", lambda: {k: v for k, v in installed.items() if k != "python"})
            ingest_dir(GraphWriter(g), repo.root, "demo")
        assert _stitched(ingest_dir(GraphWriter(g), repo.root, "demo"))["documents"] == 3
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(g), "a language added later")
    finally:
        drop(g, full)


def test_code_another_parser_reads_at_the_same_commit_is_linked(falkordb_connection, tmp_path):
    """A parser upgrade re-reads a language at the indexed commit, and may find a symbol the older one missed: no
    path changes, and every document is read once more. (The older parser is a hand-set stamp, over a graph
    without the function; the docs' own parser is the same one.)"""
    from auryn.ingestors.docs.stitch import stitch

    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write({"app/core.py": "def settle():\n    return 1\n", "README.md": "Call `core.settle`.\n"}).commit()
    g, full = (fresh_graph(falkordb_connection, "stitch_parser") for _ in range(2))
    try:
        for graph in (g, full):
            ingest_repo(GraphWriter(graph), repo, ref, tmp_path / "cache", "demo")
        g.query("MATCH (f:Function {name: 'settle'}) DETACH DELETE f")
        g.query("MATCH (p:Project {id: 'python://demo'}) SET p._parse_version = 'older'")
        assert stitch(GraphWriter(g), full=True)["not_found"] == 1
        report = ingest_repo(GraphWriter(g), repo, ref, tmp_path / "cache", "demo")
        assert lang_report(report, "docs").result.files_parsed == 0
        assert_graphs_equal(dump(full), dump(g), "code another parser read")
    finally:
        drop(g, full)


def _csharp_repo(tmp_path):
    repo = GitRepo.init(tmp_path / "repo")
    repo.write({
        "src/Acme.csproj": '<Project Sdk="Microsoft.NET.Sdk"></Project>\n',
        "src/Ledger.cs": "namespace Acme\n{\n    public class Ledger\n    {\n"
                         "        public int PostEntry(string memo) { return 1; }\n    }\n}\n",
        "tools/run.py": "def settle():\n    return 1\n",
        "docs/a.md": "Call `Ledger.PostEntry`.\n",
        "docs/b.md": "Later: `Ledger.missing`.\n",
    }).commit("base")
    return repo


def test_a_finished_deep_pass_reads_every_document(falkordb_connection, tmp_path):
    """A deep pass adds names, ids and lines the fast pass doesn't have, at the same commit: every document is
    read once when it finishes, each time, whatever the language: after a fast sync, or at a later commit in one
    go with it (`--deep inline`). (Depth and commit are set by hand here; no deep pass runs.)"""
    from auryn.ingestors.docs.stitch import stitch

    repo = _csharp_repo(tmp_path)
    g = fresh_graph(falkordb_connection, "stitch_deep")
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        read = []
        for lang, depth in (("python", "deep"), ("python", "deep"), ("csharp", "deep"), ("csharp", "fast"),
                            ("csharp", "deep")):
            changed = g.query("MATCH (p:Project {id: $id}) SET p.depth = $d RETURN count(p)",
                              {"id": f"{lang}://demo", "d": depth}).result_set
            assert changed == [[1]]
            read.append(stitch(GraphWriter(g), full=False)["documents"])
        assert read == [2, 0, 2, 0, 2]
        g.query("MATCH (p:Project) SET p.commit_sha = 'next'")
        assert [stitch(GraphWriter(g), full=False)["documents"] for _ in range(2)] == [2, 0]
    finally:
        drop(g)


def test_after_every_step_a_full_docs_read_changes_nothing(falkordb_connection, tmp_path):
    """The layer built step by step is the one a full read builds: after a fresh ingest, a commit that touches
    only code, a real deep pass and the next commit, reading every document again adds, drops and rewrites no
    link and no `not_found` mark. Two names could break that. `raw_decode` is a library's only while the deep
    pass's graph stands (Jedi finds whose method it is). `anyio.run` is one because the code imports
    `anyio.to_thread`, which only the other document names."""
    from auryn.core.ingest import ingest_repository
    from auryn.ingestors.docs.stitch import stitch

    core = ("import json\nfrom anyio.to_thread import run_sync\n\n\ndef decoder():\n    return json.JSONDecoder()\n"
            "\n\ndef load(text):\n    return decoder().raw_decode(text)\n")
    repo = GitRepo.init(tmp_path / "repo")
    base = repo.write({
        "app/__init__.py": "",
        "app/core.py": core,
        "docs/a.md": "`anyio.to_thread.run_sync` and `raw_decode()`.\n",
        "docs/b.md": "`app.core.load` works with `anyio.run`. Not `ledger.gone`.\n",
    }).commit("base")
    code_only = repo.write({"app/core.py": core + "\n\ndef ping():\n    return 1\n"}).commit("code only")
    after_deep = repo.write({"app/other.py": "def pong():\n    return 1\n"}).commit("code only, after the deep pass")
    g = fresh_graph(falkordb_connection, "stitch_steps")
    marks = []
    try:
        for ref, deep in ((base, "off"), (code_only, "off"), (code_only, "inline"), (after_deep, "off")):
            ingest_repository(GraphWriter(g), str(repo.root), ref=ref, project_name="demo",
                              cache_root=tmp_path / "cache", deep=deep, auto_install=False)
            marks.append([n for n, in g.query("MATCH (p:CodeRef) RETURN p.name ORDER BY p.name").result_set])
            before = dump(g)
            full = stitch(GraphWriter(g), full=True)
            assert full["documents"] == 2
            assert [full[k] for k in ("edges_written", "edges_removed", "placeholders_written",
                                      "placeholders_removed")] == [0, 0, 0, 0], (ref, deep)
            assert_graphs_equal(dump(g), before, f"{ref} {deep}")
        assert marks == [["ledger.gone", "raw_decode"], ["ledger.gone", "raw_decode"], ["ledger.gone"],
                         ["ledger.gone", "raw_decode"]]
    finally:
        drop(g)


def test_a_symbol_written_again_under_another_id_is_linked_again(falkordb_connection, tmp_path):
    """A C# sync writes the whole project again, and a method's id holds its parameter types as that pass wrote
    them: a document whose link went with the old node is read again, though its code's file didn't change."""
    from auryn.ingestors.docs.stitch import stitch

    repo = _csharp_repo(tmp_path)
    g = fresh_graph(falkordb_connection, "stitch_new_id")
    links = "MATCH (:Document {path: 'docs/a.md'})-[:LINKS_TO {provenance: 'docs-stitch'}]->(m:Method) RETURN m.id"
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        writer = GraphWriter(g)
        assert stitch(writer, full=False)["documents"] == 0
        ((old,),) = g.query(links).result_set
        g.query("MATCH (c)-[:HAS_METHOD]->(m:Method {id: $old}) WITH c, m, properties(m) AS props DELETE m "
                "CREATE (c)-[:HAS_METHOD]->(n:Method:Entity) SET n = props, n.id = $new", {"old": old, "new": old + "~1"})
        assert g.query(links).result_set == []
        assert stitch(writer, full=False)["documents"] == 1
        assert g.query(links).result_set == [[old + "~1"]]
        assert stitch(writer, full=False)["documents"] == 0
    finally:
        drop(g)


def test_a_symbol_a_commit_renames_in_an_unchanged_file_is_linked_again(falkordb_connection, tmp_path):
    """A new `src/__init__.py` makes `pkg.core` the module `src.pkg.core`: `core.py` didn't change, yet every
    symbol in it has a new id. After a deep pass a commit reads the whole Python project again, and the
    document's link went with the old node. (The depth is set by hand here; no deep pass runs.)"""
    repo = GitRepo.init(tmp_path / "repo")
    repo.write({
        "src/pkg/__init__.py": "",
        "src/pkg/core.py": "class Ledger:\n    def post(self):\n        return 1\n",
        "docs/a.md": "Call `Ledger.post`.\n",
        "docs/b.md": "Later: `Ledger.missing`.\n",
    }).commit("base")
    g = fresh_graph(falkordb_connection, "stitch_new_package")
    full = fresh_graph(falkordb_connection, "stitch_new_package_full")
    links = "MATCH (:Document {path: 'docs/a.md'})-[:LINKS_TO {provenance: 'docs-stitch'}]->(m:Method) RETURN m.id"
    method = "python://demo/module/{}.core.class.ledger.method.post(self)"
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        assert g.query(links).result_set == [[method.format("pkg")]]
        g.query("MATCH (p:Project {id: 'python://demo'}) SET p.depth = 'deep'")
        repo.write({"src/__init__.py": ""}).commit("a package above it")
        assert _stitched(ingest_dir(GraphWriter(g), repo.root, "demo"))["documents"] == 1
        assert g.query(links).result_set == [[method.format("src.pkg")]]
        ingest_dir(GraphWriter(full), repo.root, "demo")
        assert_graphs_equal(dump(full), dump(g), "a package above an unchanged file")
    finally:
        drop(g, full)


def test_a_librarys_name_does_not_depend_on_which_documents_are_read(falkordb_connection, tmp_path):
    """Code that imports only `anyio.to_thread` makes `anyio.run` a library's name, also when only the document
    naming it is read. One missing module of the project's own package (`app._version`, `tool._version`: `tool`
    has no `__init__.py`) doesn't make it a library: `app.removed_call` and `tool.gone_call` are `not_found`."""
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "app/__init__.py": "",
        "app/core.py": "from anyio.to_thread import run_sync\nfrom app._version import version\n",
        "tool/run.py": "from tool._version import version\n",
        "docs/a.md": "Uses `anyio.to_thread.run_sync` and `app._version.version`.\n",
        "docs/b.md": "Uses `anyio.run`. Not `app.removed_call`.\n",
        "docs/c.md": "Not `tool.gone_call`.\n",
    }).commit("base")]
    refs.append(repo.write({"docs/b.md": "Still uses `anyio.run`. Not `app.removed_call`.\n"}).commit("edit"))
    refs.append(repo.write({"docs/b.md": "Not `app.removed_call`.\n"}).commit("no library's name left"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, refs[0]], project="demo", label="library name")
    g = fresh_graph(falkordb_connection, "stitch_library_name")
    try:
        for ref in refs:
            ingest_repo(GraphWriter(g), repo, ref, tmp_path / "cache2", "demo")
            names = g.query("MATCH (p:CodeRef) RETURN p.name ORDER BY p.name").result_set
            assert names == [["app.removed_call"], ["tool.gone_call"]]
    finally:
        drop(g)


def test_a_forgotten_projects_module_stays_a_library(falkordb_connection, tmp_path):
    """`auryn forget` leaves a placeholder with only the module's short name (`api`) where another project imports
    `billing.api`. Its id still tells the path, so the documents read as they would in a graph that never had
    the forgotten project."""
    from auryn.core import lifecycle
    from auryn.ingestors.docs.stitch import stitch

    shop, billing = GitRepo.init(tmp_path / "shop"), GitRepo.init(tmp_path / "billing")
    shop.write({"shop/__init__.py": "", "shop/core.py": "import billing.api\n",
                "docs/a.md": "Uses `billing.api.charge`. Not `api.charge`.\n"}).commit()
    billing.write({"billing/__init__.py": "", "billing/api.py": "def charge():\n    return 1\n"}).commit()
    both, alone = fresh_graph(falkordb_connection, "stitch_forget"), fresh_graph(falkordb_connection, "stitch_alone")
    try:
        ingest_dir(GraphWriter(alone), shop.root, "shop")
        ingest_dir(GraphWriter(both), billing.root, "billing")
        ingest_dir(GraphWriter(both), shop.root, "shop")
        lifecycle.execute_forget(falkordb_connection, lifecycle.plan_forget(falkordb_connection, both.name, "billing"))
        stitch(GraphWriter(both), full=False)
        for g in (alone, both):
            assert g.query("MATCH (p:CodeRef) RETURN p.name").result_set == [["api.charge"]]
    finally:
        drop(both, alone)


def test_a_document_is_read_again_when_its_library_comes_or_goes(falkordb_connection, tmp_path):
    """A name a library defines gets no placeholder. When the code drops the library, the name is `not_found`,
    though no document changed; when it is back, the placeholder goes again, in every document: `ContextVar`
    written as a code span and as an import are two names. A dotted name goes by the imported module, a bare one
    by the function the code calls."""
    with_library = ("import functools\nfrom contextvars import ContextVar\n\n\ndef current():\n"
                    "    return functools.partial(ContextVar('x'))\n")
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "app/__init__.py": "",
        "app/core.py": with_library,
        "docs/a.md": "Uses `functools.partial`.\n",
        "docs/b.md": "Uses `ContextVar`.\n",
        "docs/c.md": "Later: `ledger.gone`.\n",
        "docs/d.md": "```python\nfrom contextvars import ContextVar\n```\n",
    }).commit("base")]
    refs.append(repo.write({"app/core.py": "def current():\n    return 1\n"}).commit("library gone"))
    refs.append(repo.write({"app/core.py": with_library}).commit("library back"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, refs[1], refs[0]], project="demo",
                    label="library comes and goes")
    g = fresh_graph(falkordb_connection, "stitch_library_gone")
    try:
        seen = []
        for ref in refs:
            read = _stitched(ingest_repo(GraphWriter(g), repo, ref, tmp_path / "cache2", "demo"))["documents"]
            names = g.query("MATCH (p:CodeRef) RETURN p.name ORDER BY p.name").result_set
            seen.append((read, [n for n, in names]))
        assert seen == [(4, ["ledger.gone"]), (3, ["ContextVar", "contextvars.ContextVar", "functools.partial",
                                                      "ledger.gone"]), (3, ["ledger.gone"])]
    finally:
        drop(g)


def test_a_full_docs_read_keeps_the_stitchs_placeholder_links(falkordb_connection, tmp_path, monkeypatch):
    """A full read of the documents diffs only its own edges: the links to names nothing defines are the
    stitch's, which finds nothing to write."""
    from auryn.ingestors.docs import stitch

    repo, _refs = _code_repo(tmp_path)
    g = fresh_graph(falkordb_connection, "md_full_again")
    real, applied = stitch._apply, []
    monkeypatch.setattr(stitch, "_apply", lambda *a, **k: applied.append(real(*a, **k)) or applied[-1])
    try:
        ingest_dir(GraphWriter(g), repo.root, "demo")
        assert g.query("MATCH (p:CodeRef) RETURN count(p)").result_set[0][0] > 0
        g.query("MATCH (p:Project {id: 'docs://demo'}) SET p.commit_sha = NULL")
        assert lang_report(ingest_dir(GraphWriter(g), repo.root, "demo"), "docs").result.files_parsed == 3
        assert len(applied) == 2 and applied[-1]["edges_written"] == 0
    finally:
        drop(g)
