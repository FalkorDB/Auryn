"""Translated and old-version documents (copies.py): which paths are a copy of another document, and a
full sync leaving them out of the documentation tier unless ``AURYN_DOC_COPIES=keep``."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.markdown.copies import KEEP_COPIES_ENV, copies
from auryn.ingestors.markdown.git_sync import sync_at

_PAGES = ("_index.md", "concepts/admission.md", "concepts/quota.md", "tasks/run.md")


def _site(*folders: str) -> list[str]:
    return [f"{folder}/{page}" for folder in folders for page in _PAGES]


def test_a_language_folder_whose_pages_are_in_english_is_left_out():
    paths = _site("site/content/en/docs", "site/content/zh-CN/docs")
    assert set(copies(paths)) == set(_site("site/content/zh-CN/docs"))


def test_any_english_locale_is_the_main_docs():
    paths = _site("docs/en_GB", "docs/fr", "site/en-us", "site/de-DE")
    assert set(copies(paths)) == set(_site("docs/fr", "site/de-DE"))


def test_an_old_version_folder_that_repeats_the_current_docs_is_left_out():
    paths = _site("site/content/en/docs", "site/content/en/v0.21/docs", "site/content/en/v0.20/docs")
    assert set(copies(paths)) == set(_site("site/content/en/v0.21/docs", "site/content/en/v0.20/docs"))


def test_translations_under_a_translations_folder_and_docusaurus_versions_are_left_out():
    kernel = ["Documentation/process/howto.rst", "Documentation/process/submitting.rst",
              "Documentation/translations/zh_CN/process/howto.rst",
              "Documentation/translations/zh_CN/process/submitting.rst"]
    assert set(copies(kernel)) == set(kernel[2:])
    site = ["docs/intro.md", "docs/setup.md", "versioned_docs/version-1.2/intro.md",
            "versioned_docs/version-1.2/setup.md"]
    assert set(copies(site)) == set(site[2:])


def test_version_folders_of_two_live_apis_stay():
    """`api/v1/` and `api/v2/` hold different pages, not copies of `api/`: only the README they share
    matches, and a README matches in every folder."""
    paths = ["docs/api/README.md", "docs/api/v1/README.md", "docs/api/v1/jobs.md", "docs/api/v1/queues.md",
             "docs/api/v2/README.md", "docs/api/v2/workloads.md"]
    assert copies(paths) == {}


def test_a_language_folder_with_only_half_its_pages_in_english_stays():
    paths = [*_site("docs/en"), *_site("docs/zh")[:3], "docs/zh/tasks/only-here.md", "docs/zh/tasks/also.md"]
    assert copies(paths) == {}  # 2 of its 4 pages have a twin: not most of them


def test_a_language_folder_with_no_english_twin_stays():
    paths = ["docs/zh/guide.md", "docs/zh/setup.md", "docs/zh/faq.md"]
    assert copies(paths) == {}


def test_a_language_file_next_to_its_original_is_left_out_but_a_word_suffix_is_not():
    paths = ["README.md", "README.zh-CN.md", "README_ja.md", "docs/index.md", "docs/index.fr.md",
             "docs/config.rst", "docs/config-az.rst", "net/portmap.md", "net/portmap-lo.md",
             "docs/setup.fr.md"]  # no setup.md: nothing to copy
    assert set(copies(paths)) == {"README.zh-CN.md", "README_ja.md", "docs/index.fr.md"}


def test_english_is_never_left_out():
    paths = ["README.md", "README.en.md", "docs/en/guide.md", "docs/en/setup.md", "docs/guide.md",
             "docs/setup.md"]
    assert copies(paths) == {}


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
