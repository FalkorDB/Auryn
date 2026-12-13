"""Graph-schema-version upgrade notice (#851, #860).

A breaking change to the graph's vocabulary or id scheme (a bump of graph_model.GRAPH_SCHEMA_VERSION --
#849's Typedef->TypeAlias, #860's Rust file-module ids) makes an already-ingested graph incompatible: an
*incremental* resync re-emits only changed files, so nodes written under the old scheme linger. And
ingesting an unchanged repo again is skipped (its stored commit matches), so it keeps its old ids.

Auryn never deletes a graph to fix this: a rebuild can't be known to restore what the graph held (a
project ingested from a remote URI, files left out by filters, a source that has moved). Instead, the
first ingest/sync after an upgrade lists the graphs on the target DB that hold a language changed since
the machine's stamp (graph_model.languages_changed) and warns, once per graph, with the manual steps:
`auryn forget` the repo, then ingest it again. The stamp then advances, so the notice is shown once.

The stamp records the configured backend. A command aimed at another DB with an explicit `--host` warns
about that DB's graphs but leaves the stamp, so the configured backend's graphs still get their notice.
"""

from __future__ import annotations

import logging

from auryn.core.app_config import load_config, set_schema_version
from auryn.core.graph_model import GRAPH_SCHEMA_VERSION, languages_changed

logger = logging.getLogger("auryn.ingest")

# The manual way to bring one repo's graph to the new schema.
MANUAL_STEPS = ("`auryn forget <repo dir>` with the same connection flags (add `--project <name>` in a "
                "graph shared by several repos, so the others stay) -- this drops that repo's graph, "
                "embeddings included -- then ingest it again (with the filters you used)")

_warned: set[tuple[str, str]] = set()  # (target, graph) already warned about in this process


def affected_graphs(graph_languages: dict[str, set[str]], since: int,
                    current: int = GRAPH_SCHEMA_VERSION) -> list[str]:
    """The graphs (of `graph_languages`: graph -> the languages of its Project nodes) holding a
    language whose graphs changed between schema versions `since` and `current`."""
    changed = languages_changed(since, current)
    return sorted(g for g, langs in graph_languages.items()
                  if langs and (changed is None or langs & changed))


def warn_if_stale(read_graph_languages, *, target: str, stamps: bool,
                  current_version: int = GRAPH_SCHEMA_VERSION) -> list[str]:
    """If this machine last ingested under an older, schema-incompatible Auryn, warn once per affected
    graph on the target DB and (when `stamps`: the command targets the configured backend) advance the
    stamp. `read_graph_languages()` -> {graph: languages of its projects} reads the target DB; it is
    called only when the stamp is behind. Returns the graphs warned about. Never deletes anything."""
    cfg = load_config()
    if cfg.schema_version >= current_version:
        return []
    try:
        graphs = read_graph_languages()
    except Exception as e:  # noqa: BLE001 -- an unreadable DB must not break the ingest; retry next time
        logger.warning("Auryn's graph schema changed (v%d -> v%d), but the graphs on %s couldn't be listed "
                       "to check which need re-ingesting (%s); will check again next time.",
                       cfg.schema_version, current_version, target, e)
        return []
    changed = languages_changed(cfg.schema_version, current_version)
    stale = [g for g in affected_graphs(graphs, cfg.schema_version, current_version)
             if (target, g) not in _warned]
    for g in stale:
        langs = graphs[g] if changed is None else graphs[g] & changed
        _warned.add((target, g))
        logger.warning(
            "Auryn's graph schema changed (v%d -> v%d): graph %r on %s holds %s, whose graph changed. "
            "It is NOT rebuilt automatically, and ingesting again alone keeps the old ids (an unchanged "
            "repo is skipped); until it is rebuilt, resyncs may leave stale nodes and queries can be "
            "incomplete. To rebuild it, for each repo in it run %s.",
            cfg.schema_version, current_version, g, target, ", ".join(sorted(langs)), MANUAL_STEPS,
        )
    if stamps:
        set_schema_version(current_version)
    return stale
