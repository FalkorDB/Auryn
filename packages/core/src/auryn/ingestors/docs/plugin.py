"""Import-light documentation registration -- the `auryn.languages` entry-point target.

Importing this module registers the `docs` GitLanguage without importing the parser:
`sync` imports auryn.ingestors.docs.git_sync only when a source contains supported
documentation files. Single-phase (no deep pass)."""

from __future__ import annotations

from importlib.util import find_spec

from auryn.core.registry import GitLanguage, register_git_language
from auryn.ingestors.docs.links import DOCUMENT_SUFFIXES, RST_SUFFIX

LANGUAGE = "docs"
FILE_SUFFIXES = DOCUMENT_SUFFIXES if find_spec("docutils") is not None else tuple(
    suffix for suffix in DOCUMENT_SUFFIXES if suffix != RST_SUFFIX
)
# Dependency and build trees ship other projects' READMEs and changelogs; they describe that code,
# not this repo's, so they are never part of its documentation.
EXCLUDED_DIR_NAMES = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "site-packages", ".venv", "venv",
    ".tox", ".idea", ".vscode",
})


def _sync(*args, **kwargs):
    """Import the parser engine only when a source has documentation files."""
    from auryn.ingestors.docs.git_sync import _git_language_sync

    return _git_language_sync(*args, **kwargs)


register_git_language(
    GitLanguage(
        language=LANGUAGE,
        file_suffixes=FILE_SUFFIXES,
        excluded_dir_names=EXCLUDED_DIR_NAMES,
        sync=_sync,
    )
)
