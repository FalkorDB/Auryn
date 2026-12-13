"""reStructuredText documents through the documentation producer, against the real `graph` fixture:
`.rst` files become Document + Section nodes beside Markdown ones, `toctree`/`:doc:` links resolve
against the Sphinx root (the folder holding `conf.py`), and `:ref:` labels resolve across documents
into LINKS_TO a section. Needs FalkorDB (the embedded test backend)."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.docs import git_sync
from auryn.ingestors.docs.git_sync import sync_at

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
        ["Network guide", "docs://demo/doc/docs/net/guide.rst"],
    ]
    rows = q("MATCH (:Section {name:'Network guide'})-[:HAS_SECTION]->(s) "
             "RETURN s.id, s.level, s.line_start, s.code_spans")
    assert rows == [["docs://demo/doc/docs/net/guide.rst#tuning", 2, 8, ["net_tune()"]]]


def test_enabling_rst_indexes_it_without_a_source_change(graph, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(git_sync, "file_suffixes", lambda: (".md", ".markdown", ".mdx"))
        q = _ingest(graph, tmp_path, _FILES)
        assert q("MATCH (f:Document) RETURN f.path") == [["README.md"]]

    q = _ingest(graph, tmp_path, {})
    assert sorted(r[0] for r in q("MATCH (f:Document) RETURN f.path")) == [
        "README.md", "docs/index.rst", "docs/net/guide.rst",
    ]


def test_docutils_installed_after_start_is_used_without_a_restart(graph, tmp_path, monkeypatch):
    """docutils is missing when the docs plugin is imported and arrives later in the same process (an
    auto-installed plugin pulls it in): the next discovery claims `.rst` and the next sync reads it."""
    from auryn.core.registry import discover_git_languages
    from auryn.ingestors.docs import plugin

    real = plugin.find_spec
    with monkeypatch.context() as patch:
        patch.setattr(plugin, "find_spec", lambda name, *a: None if name == "docutils" else real(name, *a))
        assert ".rst" not in discover_git_languages()["docs"].file_suffixes
        q = _ingest(graph, tmp_path, _FILES)
        assert q("MATCH (f:Document) RETURN f.path") == [["README.md"]]

    assert ".rst" in discover_git_languages()["docs"].file_suffixes
    q = _ingest(graph, tmp_path, {})
    assert sorted(r[0] for r in q("MATCH (f:Document) RETURN f.path")) == [
        "README.md", "docs/index.rst", "docs/net/guide.rst",
    ]


def test_toctree_doc_and_ref_links(graph, tmp_path):
    q = _ingest(graph, tmp_path, _FILES)
    links = sorted(tuple(r) for r in q(
        "MATCH (a)-[:LINKS_TO]->(b) RETURN a.id, b.id"))
    assert links == sorted([
        # toctree entry, relative to the document
        ("docs://demo/doc/docs/index.rst#demo-docs", "docs://demo/doc/docs/net/guide.rst"),
        # :ref: to a label defined in another document -> that section
        ("docs://demo/doc/docs/index.rst#demo-docs", "docs://demo/doc/docs/net/guide.rst#tuning"),
        # :doc: with a leading `/` -> relative to the Sphinx root (docs/, where conf.py is)
        ("docs://demo/doc/docs/net/guide.rst#network-guide", "docs://demo/doc/docs/index.rst"),
    ])


def test_a_ref_to_a_label_no_document_defines_is_dropped(graph, tmp_path):
    """With no Sphinx root and no label anywhere, a `:ref:` still names no document: no `ref:` link is
    left on the section."""
    q = _ingest(graph, tmp_path, {"notes.rst": "Notes\n=====\n\nSee :ref:`nowhere` and :doc:`other`.\n"})
    assert q("MATCH (s:Section {name: 'Notes'}) RETURN s.links") == [[["/other.rst"]]]


def test_a_ref_resolves_within_its_own_sphinx_project(graph, tmp_path):
    """Two Sphinx projects (each with its own `conf.py`) both define `install`: each `:ref:` links its own
    project's section, as Sphinx builds each project apart."""
    guide = "Guide\n=====\n\n.. _install:\n\nInstall\n-------\n\nSteps.\n"
    index = "Index\n=====\n\nSee :ref:`install`.\n"
    files = {f"{p}/{name}": text for p in ("alpha", "beta")
             for name, text in (("conf.py", "project = 'x'\n"), ("guide.rst", guide), ("index.rst", index))}
    q = _ingest(graph, tmp_path, files)
    assert sorted(tuple(r) for r in q("MATCH (a {name: 'Index'})-[:LINKS_TO]->(b) RETURN a.id, b.id")) == [
        ("docs://demo/doc/alpha/index.rst#index", "docs://demo/doc/alpha/guide.rst#install"),
        ("docs://demo/doc/beta/index.rst#index", "docs://demo/doc/beta/guide.rst#install"),
    ]


def test_a_conf_py_at_the_repo_root_roots_the_leading_slash_links(graph, tmp_path):
    q = _ingest(graph, tmp_path, {
        "conf.py": "project = 'x'\n",
        "index.rst": "Index\n=====\n\n.. toctree::\n\n   /guide/intro\n",
        "guide/intro.rst": "Intro\n=====\n\nText.\n",
    })
    assert q("MATCH (a {name: 'Index'})-[:LINKS_TO]->(b) RETURN b.id") == [["docs://demo/doc/guide/intro.rst"]]
