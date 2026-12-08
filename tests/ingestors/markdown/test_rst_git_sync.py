"""reStructuredText documents through the documentation producer, against the real `graph` fixture:
`.rst` files become Document + Section nodes beside Markdown ones, `toctree`/`:doc:` links resolve
against the Sphinx root (the folder holding `conf.py`), and `:ref:` labels resolve across documents
into LINKS_TO a section. Needs FalkorDB (the embedded test backend)."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.markdown.git_sync import sync_at

_FILES = {
    "README.md": "# Demo\n",
    "docs/conf.py": "project = 'demo'\n",
    "docs/index.rst": (
        "Demo docs\n=========\n\n"
        "Start with :ref:`tuning <net-tuning>`.\n\n"
        ".. toctree::\n\n   net/guide\n"
    ),
    "docs/net/guide.rst": (
        "Network guide\n=============\n\n"
        "Back to :doc:`the index </index>`.\n\n"
        ".. _net-tuning:\n\n"
        "Tuning\n------\n\nCall ``net_tune()``.\n"
    ),
}


def _ingest(graph, tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    src = LocalDirectorySource(str(tmp_path))
    sync_at(GraphWriter(graph), src, src.tree_sha(), project_name="demo", repo_uri="test://rst", ref=None)
    return lambda c: graph.query(c).result_set


def test_rst_documents_and_sections(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    assert sorted(r[0] for r in q("MATCH (:Project)-[:HAS_DOCUMENT]->(f:Document) RETURN f.path")) == [
        "README.md", "docs/index.rst", "docs/net/guide.rst",
    ]
    assert q("MATCH (f:Document {path:'docs/net/guide.rst'}) RETURN f.title, f.id") == [
        ["Network guide", "markdown://demo/doc/docs/net/guide.rst"],
    ]
    rows = q("MATCH (:Section {name:'Network guide'})-[:HAS_SECTION]->(s) "
             "RETURN s.id, s.level, s.line_start, s.code_spans")
    assert rows == [["markdown://demo/doc/docs/net/guide.rst#tuning", 2, 8, ["net_tune()"]]]


def test_toctree_doc_and_ref_links(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    links = sorted(tuple(r) for r in q(
        "MATCH (a)-[:LINKS_TO]->(b) RETURN a.id, b.id"))
    assert links == sorted([
        # toctree entry, relative to the document
        ("markdown://demo/doc/docs/index.rst#demo-docs", "markdown://demo/doc/docs/net/guide.rst"),
        # :ref: to a label defined in another document -> that section
        ("markdown://demo/doc/docs/index.rst#demo-docs", "markdown://demo/doc/docs/net/guide.rst#tuning"),
        # :doc: with a leading `/` -> relative to the Sphinx root (docs/, where conf.py is)
        ("markdown://demo/doc/docs/net/guide.rst#network-guide", "markdown://demo/doc/docs/index.rst"),
    ])


def test_a_ref_to_a_label_no_document_defines_is_dropped(graph, tmp_path):
    """With no Sphinx root and no label anywhere, a `:ref:` still names no document: no `ref:` link is
    left on the section."""
    q = _ingest(graph, tmp_path, {"notes.rst": "Notes\n=====\n\nSee :ref:`nowhere` and :doc:`other`.\n"})
    assert q("MATCH (s:Section {name: 'Notes'}) RETURN s.links") == [[["/other.rst"]]]
