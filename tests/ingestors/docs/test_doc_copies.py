"""Translated documents (copies.py): which paths are a translation, by the path alone, and a full sync
leaving them out of the documentation tier unless ``AURYN_DOC_COPIES=keep``."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.docs.copies import KEEP_COPIES_ENV, copies
from auryn.ingestors.docs.git_sync import sync_at


def test_a_document_under_a_language_folder_is_a_translation():
    paths = ["site/content/zh-CN/docs/quota.md", "docs/fr/guide.md", "site/de-DE/run.md", "docs/pt_BR/a.md",
             "Documentation/translations/zh_CN/process/howto.md", "docs/zh-hant/index.md"]
    assert set(copies(paths)) == set(paths)


def test_the_path_alone_decides_with_or_without_an_english_twin():
    assert set(copies(["docs/zh/guide.md", "docs/zh/setup.md"])) == {"docs/zh/guide.md", "docs/zh/setup.md"}


def test_english_and_version_folders_stay():
    paths = ["README.md", "README.en.md", "docs/en/guide.md", "docs/en_GB/setup.md", "site/en-us/run.md",
             "site/content/en/v0.21/docs/quota.md", "versioned_docs/version-1.2/intro.md", "docs/api/v1/jobs.md"]
    assert copies(paths) == {}


def test_a_language_file_is_a_translation_but_a_word_suffix_is_not():
    paths = ["README.md", "README.zh-CN.md", "README_ja.md", "docs/index.fr.md", "docs/setup.fr.md",
             "docs/config-az.md", "net/portmap-lo.md", "docs/guide.md"]
    assert set(copies(paths)) == {"README.zh-CN.md", "README_ja.md", "docs/index.fr.md", "docs/setup.fr.md"}


_FILES = {
    "README.md": "# Demo\n",
    "docs/en/guide.md": "# Guide\nRetries are capped at three.\n",
    "docs/en/setup.md": "# Setup\nRun it.\n",
    "docs/zh/guide.md": "# 指南\n重试最多三次。\n",
    "docs/zh/setup.md": "# 安装\n运行。\n",
}


def _ingest(graph, tmp_path):
    for rel, text in _FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    src = LocalDirectorySource(str(tmp_path))
    sync_at(GraphWriter(graph), src, src.tree_sha(), project_name="demo", repo_uri="test://markdown", ref=None)
    return sorted(r[0] for r in graph.query("MATCH (d:Document) RETURN d.path").result_set)


def test_a_sync_leaves_the_translated_documents_out(graph, tmp_path):
    assert _ingest(graph, tmp_path) == ["README.md", "docs/en/guide.md", "docs/en/setup.md"]


def test_keep_keeps_every_document(graph, tmp_path, monkeypatch):
    monkeypatch.setenv(KEEP_COPIES_ENV, "keep")
    assert _ingest(graph, tmp_path) == sorted(_FILES)
