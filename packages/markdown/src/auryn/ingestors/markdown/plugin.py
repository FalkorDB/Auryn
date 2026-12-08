"""Import-light Markdown language registration -- the `auryn.languages` entry-point target.

Importing this module registers the Markdown GitLanguage without importing the parser: the
GitLanguage's `sync` is a lazy thunk that imports auryn.ingestors.markdown.git_sync only when a
source actually contains Markdown files. Single-phase (no deep pass)."""

from __future__ import annotations

from auryn.core.registry import GitLanguage, match_patterns, register_git_language
from auryn.ingestors.markdown.links import DOCUMENT_SUFFIXES

LANGUAGE = "markdown"
FILE_SUFFIXES = DOCUMENT_SUFFIXES
MATCH_PATTERNS = match_patterns(FILE_SUFFIXES, ())
# Dependency and build trees ship other projects' READMEs and changelogs; they describe that code,
# not this repo's, so they are never part of its documentation.
EXCLUDED_DIR_NAMES = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "site-packages", ".venv", "venv",
    ".tox", ".idea", ".vscode",
})


def _sync(*args, **kwargs):
    """Deferred until a source has Markdown files -- imports the parser engine."""
    from auryn.ingestors.markdown.git_sync import _git_language_sync

    return _git_language_sync(*args, **kwargs)


register_git_language(
    GitLanguage(
        language=LANGUAGE,
        file_suffixes=FILE_SUFFIXES,
        excluded_dir_names=EXCLUDED_DIR_NAMES,
        sync=_sync,
    )
)
