"""Shared data model every ingestor uses to describe what it writes to the graph."""

from __future__ import annotations

from dataclasses import dataclass, field

# Generation of the graph's label / relationship-type vocabulary. BUMP this whenever a schema change
# is NOT backward-compatible with an already-ingested graph -- a label/rel-type rename, split, or
# removal (e.g. #849's Typedef->TypeAlias), or an id-scheme change that re-keys existing nodes (e.g.
# #860's Rust file-module scopes: v2) -- so an incremental resync would leave stale, now-orphaned nodes
# (a resync re-keys only the files it re-emits). Additive changes (a brand-new label/edge) do NOT need a
# bump. The running Auryn stamps this version per machine (app_config.Config.schema_version); on
# finding an older stamp it warns once about each graph holding a changed language (SCHEMA_CHANGES),
# with the manual forget + ingest steps, rather than silently serving a half-migrated graph. It never
# deletes or rebuilds a graph itself (see schema_migration).
GRAPH_SCHEMA_VERSION = 3

# The languages (Project id prefix: `rust` in `rust://app`) whose already-ingested graphs each bump left
# incompatible; None = every language. Only a graph holding one of the languages changed since the
# machine's stamp is warned about -- any other graph is still valid. Add an entry with every bump.
SCHEMA_CHANGES: dict[int, frozenset[str] | None] = {
    1: None,                  # #849 Typedef -> TypeAlias (and the first stamp: a pre-#851 graph is unknown)
    2: frozenset({"rust"}),   # #860 Rust items re-keyed under their file module
    3: frozenset({"cpp", "cuda"}),  # a reference parameter's name is no longer in its callable's id
}


# Hidden property on a Module/Package node: the code its file runs at import outside its imports, defs
# and classes (a callable's code is its own `source`). A language ingestor writes it where the language
# has module-scope code; a hook that reads stored source (auryn-events' Celery pass: a module-level
# `beat_schedule` dict) reads it. Hidden (`_`), so answers never carry it.
TOPLEVEL_SOURCE = "_toplevel_source"


def languages_changed(since: int, current: int = GRAPH_SCHEMA_VERSION) -> frozenset[str] | None:
    """The languages whose graphs changed between schema versions `since` and `current`; None = every
    language (some bump in the range changed them all, or isn't listed)."""
    out: set[str] = set()
    for version in range(since + 1, current + 1):
        langs = SCHEMA_CHANGES.get(version)
        if langs is None:
            return None
        out |= langs
    return frozenset(out)


@dataclass(frozen=True)
class NodeSchema:
    """Declares a node label an ingestor writes, so setup_schema() can index/constrain it."""

    label: str
    key_property: str = "id"
    indexed_properties: tuple[str, ...] = ()


@dataclass(frozen=True)
class EdgeSchema:
    """Declares an edge type an ingestor writes, so setup_schema() can index its properties."""

    rel_type: str
    indexed_properties: tuple[str, ...] = ()


@dataclass(frozen=True)
class GraphNode:
    label: str
    key: dict[str, object]
    properties: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class GraphEdge:
    rel_type: str
    from_label: str
    from_key: dict[str, object]
    to_label: str
    to_key: dict[str, object]
    properties: dict[str, object] = field(default_factory=dict)
