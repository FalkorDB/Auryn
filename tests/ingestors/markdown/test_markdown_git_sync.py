"""The Markdown producer against the real `graph` fixture: documents -> Document + Section with
HAS_SECTION nesting and LINKS_TO, resync, cleanup and idempotency. Needs FalkorDB."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.markdown.git_sync import sync_at

_GUIDE = (
    "Intro to the guide.\n\n"
    "# Guide\n\n"
    "## Install\nRun it. See [usage](usage.md#flags) and [the top](#guide).\n\n"
    "### From source\nClone. Back to [the readme](../README.md).\n\n"
    "## Usage\nSee [flags](usage.md#nothing-here).\n"
)
_FILES = {
    "README.md": "# Demo\nRead the [guide](docs/guide.md).\n",
    "docs/guide.md": _GUIDE,
    "docs/usage.md": "# Usage\n## Flags\n`--fast`\n",
    "node_modules/pkg/README.md": "# Not ours\n",
}


def _write(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _ingest(graph, tmp_path, files=None, project="demo"):
    if files:
        _write(tmp_path, files)
    src = LocalDirectorySource(str(tmp_path))
    sync_at(GraphWriter(graph), src, src.tree_sha(), project_name=project, repo_uri="test://markdown", ref=None)
    return lambda c: graph.query(c).result_set


def test_documents_and_sections(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    assert sorted(r[0] for r in q("MATCH (:Project)-[:HAS_DOCUMENT]->(f:Document) RETURN f.path")) == [
        "README.md", "docs/guide.md", "docs/usage.md",  # node_modules is never this repo's docs
    ]
    row = q("MATCH (f:Document {path:'docs/guide.md'}) RETURN f.title, f.doc, f.id")
    assert row == [["Guide", "Intro to the guide.", "markdown://demo/doc/docs/guide.md"]]
    sec = q("MATCH (s:Section {name:'Install'}) RETURN s.id, s.level, s.anchor, s.path, s.line_start, s.line_end")
    assert sec == [["markdown://demo/doc/docs/guide.md#install", 2, "install", "docs/guide.md", 5, 6]]


def test_sections_nest_by_level(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    assert q("MATCH (:Document {path:'docs/guide.md'})-[:HAS_SECTION]->(s) RETURN s.name") == [["Guide"]]
    assert sorted(r[0] for r in q("MATCH (:Section {name:'Guide'})-[:HAS_SECTION]->(s) RETURN s.name")) \
        == ["Install", "Usage"]
    assert q("MATCH (:Section {name:'Install'})-[:HAS_SECTION]->(s) RETURN s.name") == [["From source"]]


def test_links_between_documents(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    links = sorted(
        (a, b) for a, b in q("MATCH (a)-[:LINKS_TO]->(b) RETURN coalesce(a.name, a.path), b.id")
    )
    assert links == [
        ("Demo", "markdown://demo/doc/docs/guide.md"),
        ("From source", "markdown://demo/doc/README.md"),
        ("Install", "markdown://demo/doc/docs/guide.md#guide"),   # a bare #fragment: the same document
        ("Install", "markdown://demo/doc/docs/usage.md#flags"),   # a heading in another document
        ("Usage", "markdown://demo/doc/docs/usage.md"),           # an unknown fragment: the document itself
    ]


def test_preamble_links_start_at_the_file(graph, tmp_path):
    q = _ingest(graph, tmp_path, {"README.md": "See [usage](usage.md).\n", "usage.md": "# Usage\n"})
    assert q("MATCH (a:Document)-[:LINKS_TO]->(b:Document) RETURN a.path, b.path") == [["README.md", "usage.md"]]


def test_resync_removes_a_deleted_document_and_its_sections(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    (tmp_path / "docs" / "usage.md").unlink()
    q = _ingest(graph, tmp_path)
    assert sorted(r[0] for r in q("MATCH (f:Document) RETURN f.path")) == ["README.md", "docs/guide.md"]
    assert q("MATCH (s:Section {path:'docs/usage.md'}) RETURN count(s)") == [[0]]
    assert q("MATCH ()-[r:LINKS_TO]->(:Section {name:'Flags'}) RETURN count(r)") == [[0]]


def test_renamed_heading_gets_a_new_id(graph, tmp_path):
    _ingest(graph, tmp_path, {"a.md": "# Old name\n"})
    q = _ingest(graph, tmp_path, {"a.md": "# New name\n"})
    assert q("MATCH (s:Section) RETURN s.id") == [["markdown://demo/doc/a.md#new-name"]]


def test_no_documents_no_phantom_project(graph, tmp_path):
    q = _ingest(graph, tmp_path, {"main.py": "x = 1\n"})
    assert q("MATCH (p:Project) WHERE p.id STARTS WITH 'markdown://' RETURN count(p)") == [[0]]


def test_removing_the_last_document_cleans_up(graph, tmp_path):
    _ingest(graph, tmp_path, {"README.md": "# Demo\n"})
    (tmp_path / "README.md").unlink()
    (tmp_path / "main.py").write_text("x = 1\n")
    q = _ingest(graph, tmp_path)
    assert q("MATCH (n) WHERE n.id STARTS WITH 'markdown://' RETURN count(n)") == [[0]]


def test_idempotent_reingest(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    before = (q("MATCH (n) RETURN count(n)"), q("MATCH ()-[e]->() RETURN count(e)"))
    q = _ingest(graph, tmp_path)
    assert (q("MATCH (n) RETURN count(n)"), q("MATCH ()-[e]->() RETURN count(e)")) == before


def test_where_text_starts_and_a_section_qualified_name(graph, tmp_path):
    q = _ingest(graph, tmp_path, {"docs/a.md": "---\ntitle: A\n---\n\nIntro line.\n\n## Use it\nBody.\n"})
    assert q("MATCH (f:Document {path:'docs/a.md'}) RETURN f.doc, f.doc_line") == [["Intro line.", 5]]
    assert q("MATCH (s:Section) RETURN s.qualified_name, s.doc") == [["docs/a.md#use-it", "## Use it\nBody."]]
