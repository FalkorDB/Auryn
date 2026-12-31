"""Import-light documentation registration -- the `auryn.languages` entry-point target.

Importing this module registers the `docs` GitLanguage without importing the parser:
`sync` imports auryn.ingestors.docs.git_sync only when a source contains supported
documentation files. Single-phase (no deep pass)."""

from __future__ import annotations

from auryn.core.parser_version import parser_version
from auryn.core.registry import GitLanguage, register_git_language
from auryn.ingestors.docs.links import DOCUMENT_SUFFIXES

LANGUAGE = "docs"
# Dependency and build trees ship other projects' READMEs and changelogs; they describe that code,
# not this repo's, so they are never part of its documentation.
EXCLUDED_DIR_NAMES = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "site-packages", ".venv", "venv",
    ".tox", ".idea", ".vscode",
})


def file_suffixes() -> tuple[str, ...]:
    """The documentation files this ingestor reads: Markdown."""
    return DOCUMENT_SUFFIXES


def _sync(*args, **kwargs):
    """Import the parser engine only when a source has documentation files."""
    from auryn.ingestors.docs.git_sync import _git_language_sync

    return _git_language_sync(*args, **kwargs)


register_git_language(GitLanguage(
    language=LANGUAGE,
    file_suffixes=file_suffixes(),
    excluded_dir_names=EXCLUDED_DIR_NAMES,
    sync=_sync,
    parser_version=parser_version("pyromark"),  # the rest of the reader is auryn-core's own
))
