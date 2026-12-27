"""Import-light Lean 4 language registration -- the `auryn.languages` entry-point target.

Two-phase: the fast `sync` is a line scanner (no grammar, no toolchain) binding names as Lean's namespaces and
`open`s do; the deep `deep_sync` builds each Lake project in place and asks Lean itself what every declaration
uses, degrading to the fast pass where Lean or a build is unavailable. Both are lazy thunks, so nothing is
imported until a source holds `.lean` files."""

from __future__ import annotations

from auryn.core.parser_version import parser_version, tool_stamp
from auryn.core.registry import GitLanguage, register_git_language

LANGUAGE = "lean"
FILE_SUFFIXES = (".lean",)
EXCLUDED_DIR_NAMES = frozenset({".git", ".lake", "lake-packages", "build", "node_modules"})


def _sync(*args, **kwargs):
    """Fast phase: the scanner."""
    from auryn.ingestors.lean.git_sync import fast_language_sync

    return fast_language_sync(*args, **kwargs)


def _deep_sync(*args, **kwargs):
    """Deep phase: `lake build` + Lean's own view, falling back to the fast pass."""
    from auryn.ingestors.lean.git_sync import deep_language_sync

    return deep_language_sync(*args, **kwargs)


register_git_language(
    GitLanguage(
        language=LANGUAGE,
        file_suffixes=FILE_SUFFIXES,
        excluded_dir_names=EXCLUDED_DIR_NAMES,
        sync=_sync,
        deep_sync=_deep_sync,
        parser_version=parser_version("auryn-lean"),
        deep_parser_version=parser_version("auryn-lean", tag=lambda: tool_stamp("AURYN_LEAN_LAKE")),
    )
)
