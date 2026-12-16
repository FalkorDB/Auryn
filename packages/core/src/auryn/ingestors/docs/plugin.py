"""Import-light documentation registration -- the `auryn.languages` entry-point target.

Importing this module registers the `docs` GitLanguage without importing the parser:
`sync` imports auryn.ingestors.docs.git_sync only when a source contains supported
documentation files. Single-phase (no deep pass)."""

from __future__ import annotations

from importlib import invalidate_caches
from importlib.util import find_spec

from auryn.core.registry import GitLanguage, register_git_language
from auryn.ingestors.docs.links import DOCUMENT_SUFFIXES, RST_SUFFIX

LANGUAGE = "docs"
# Dependency and build trees ship other projects' READMEs and changelogs; they describe that code,
# not this repo's, so they are never part of its documentation.
EXCLUDED_DIR_NAMES = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "site-packages", ".venv", "venv",
    ".tox", ".idea", ".vscode",
})


def file_suffixes() -> tuple[str, ...]:
    """The documentation files this process can read now: `.rst` only while docutils is importable (the
    `docs` extra). Asked at every discovery and every sync, so docutils installed after start is used
    without a restart."""
    if find_spec("docutils") is None:
        invalidate_caches()  # a package installed after start can be hidden by the import system's caches
        if find_spec("docutils") is None:
            return tuple(suffix for suffix in DOCUMENT_SUFFIXES if suffix != RST_SUFFIX)
    return DOCUMENT_SUFFIXES


def _sync(*args, **kwargs):
    """Import the parser engine only when a source has documentation files."""
    from auryn.ingestors.docs.git_sync import _git_language_sync

    return _git_language_sync(*args, **kwargs)


def _language() -> GitLanguage:
    return GitLanguage(
        language=LANGUAGE,
        file_suffixes=file_suffixes(),
        excluded_dir_names=EXCLUDED_DIR_NAMES,
        sync=_sync,
        refresh=_language,
    )


register_git_language(_language())
