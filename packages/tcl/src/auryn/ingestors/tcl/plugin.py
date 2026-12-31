"""Import-light Tcl language registration -- the `auryn.languages` entry-point target.

Importing this module registers the Tcl GitLanguage without importing the parser: the
GitLanguage's `sync` is a lazy thunk that imports auryn.ingestors.tcl.git_sync only when a source
actually contains `.tcl` files. Single-phase (a small built-in Tcl reader; see file_parser.py).

Tcl has no types or classes in the core language, so the graph is flat, like Bash's: the procs a
file defines, the procs and commands each proc and each file's own top-level code invokes (CALLS),
and the files it `source`s (IMPORTS). The top-level code matters: Tcl test suites (Valkey's,
Redis's, SQLite's) run their tests at the top level of a test file, so a test file's File node
calls the helper procs its tests use, and a change to a helper reaches the test files that run it.

Suffix/exclude constants live here (single source of truth); git_sync imports them back."""

from __future__ import annotations

from auryn.core.parser_version import parser_version
from auryn.core.registry import GitLanguage, register_git_language

LANGUAGE = "tcl"
FILE_SUFFIXES = (".tcl",)
EXCLUDED_DIR_NAMES = frozenset({".git", "node_modules", "vendor", "dist", ".idea", ".vscode"})


def _sync(*args, **kwargs):
    """Deferred until a source has Tcl files -- imports the Tcl engine."""
    from auryn.ingestors.tcl.git_sync import _git_language_sync

    return _git_language_sync(*args, **kwargs)


register_git_language(
    GitLanguage(
        language=LANGUAGE,
        file_suffixes=FILE_SUFFIXES,
        excluded_dir_names=EXCLUDED_DIR_NAMES,
        sync=_sync,
        parser_version=parser_version("auryn-tcl"),
    )
)
