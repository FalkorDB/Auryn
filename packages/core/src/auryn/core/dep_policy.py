"""Dependency-ingestion policy: whether Auryn walks third-party *dependency source*
directories (vendored / installed deps that live in the repo tree) or skips them.

Off by default -- the ingestors exclude `vendor`, `node_modules`, `site-packages`, ... so a
graph describes YOUR code, not your dependencies' internals. Turn it ON (``AURYN_INGEST_DEPS=1``,
set by ``auryn ingest --include-deps``) to ALSO ingest the dependency source present in the tree,
so call/reachability traversals can follow app -> dependency -> dependency paths (e.g. "does our
code reach this vulnerable library function, transitively"). The graph gets much larger.

This is a cross-language policy applied in one place: ``effective_excluded_dirs`` removes the
dependency-dir names from whatever exclusion set a language plugin passes to the shared file
listers (git_source / local_source), and WorkingTreeSource additionally stops honouring
``.gitignore`` for those dirs (deps are usually gitignored). Build/output/VCS dirs (``build``,
``dist``, ``target``, ``.git`` ...) are NOT dependency dirs and stay excluded either way.
"""

from __future__ import annotations

import os

# Directory names that hold third-party DEPENDENCY SOURCE across the supported languages.
# (Build/output dirs like build/dist/target/bin/out and VCS/editor junk are deliberately NOT
# here -- they are never ingested regardless of this policy.)
# Kept in sync with the dependency dirs the language plugins list in their own
# EXCLUDED_DIR_NAMES and with generated._VENDORED_DIRS (the generated/vendored drop). Extra
# names here are harmless -- effective_excluded_dirs only SUBTRACTS, so a name no plugin
# excludes is a no-op -- but every dependency dir a plugin DOES exclude must appear here or
# --include-deps won't reach it.
DEPENDENCY_DIR_NAMES: frozenset[str] = frozenset({
    "vendor",            # Go, PHP, Ruby (vendor/bundle), Rust (cargo vendor)
    "node_modules",      # JavaScript / TypeScript
    "bower_components",  # legacy JavaScript
    "site-packages",     # Python (installed packages, under a virtualenv)
    ".venv", "venv",     # Python virtualenvs (gitignored; surfaced via the surgical gitignore path)
    "Pods",              # Swift / Obj-C CocoaPods
    "Carthage",          # Swift / Obj-C Carthage
    "third_party",       # C / C++ vendored deps
    "external",          # C / C++ vendored deps (bazel-style)
    "_deps",             # C / C++ CMake FetchContent (also in generated._VENDORED_DIRS)
})

ENV = "AURYN_INGEST_DEPS"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def ingest_deps_enabled() -> bool:
    """True when dependency-source ingestion is on (``AURYN_INGEST_DEPS`` truthy). Off by
    default. The ``auryn ingest --include-deps`` flag sets the env var for the process."""
    return os.environ.get(ENV, "").strip().lower() in _TRUTHY


def effective_excluded_dirs(excluded_dir_names) -> frozenset[str]:
    """The dir-exclusion set to actually apply. With dependency ingestion ON, the dependency-dir
    names are dropped from the exclusion set so `vendor`/`node_modules`/... get walked; build and
    VCS dirs stay excluded. With it OFF (default) the set is returned unchanged."""
    if ingest_deps_enabled():
        return frozenset(excluded_dir_names) - DEPENDENCY_DIR_NAMES
    return frozenset(excluded_dir_names)
