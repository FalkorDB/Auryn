"""Graph-schema-version upgrade notice (#851, #860).

A breaking change to the graph's vocabulary or id scheme (a bump of graph_model.GRAPH_SCHEMA_VERSION --
#849's Typedef->TypeAlias, #860's Rust file-module ids) makes an already-ingested graph incompatible: an
*incremental* resync re-emits only changed files, so nodes written under the old scheme linger. And
ingesting an unchanged repo again is skipped (its stored commit matches), so it keeps its old ids.

Auryn never deletes a graph to fix this: a rebuild can't be known to restore what the graph held (a
project ingested from a remote URI, files left out by filters, a source that has moved). Instead it warns,
once per graph, with the manual steps: `auryn forget` the repo, then ingest it again.

Which schema a graph was built under: each project's :Project nodes carry `_schema_version` (a hidden
`_` property), written after a clean ingest of a project that was current (stamp_graph). A shared graph
is written from many machines and CI runners, so the graph -- not the machine -- knows whether it is
current. A graph built before graphs carried a version is judged by this machine's stamp (the version of
the Auryn that last ingested here).

Two checks use it:
  * warn_if_stale -- the first ingest/sync after an upgrade lists the graphs on the target DB and warns
    about those holding a language changed since they were built (graph_model.languages_changed). The
    machine's stamp then advances, so the notice is shown once. A command aimed at another DB with an
    explicit `--host` warns about that DB's graphs but leaves the stamp, so the configured backend's
    graphs still get their notice. A fresh CI runner (no stamp) warns only about graphs that really are
    older, not about the graph the same Auryn built a minute earlier.
  * check_graph -- before each ingest, the project being written: a graph another machine built under an
    older schema is caught here even when this machine's stamp is current.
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

_PROJECT_VERSIONS = "MATCH (p:Project) RETURN p.id, p._schema_version"


def _built_by_language(rows) -> dict[str, int | None]:
    """{language: the schema version its :Project nodes (rows of (id, _schema_version, ...)) were built
    under -- the oldest of them, None when one carries none}. Per language, never collapsed: a shared
    graph can hold a Rust project rebuilt under v2 beside a Go one still at v1."""
    out: dict[str, int | None] = {}
    for row in rows:
        lang, v = row[0].split("://", 1)[0], row[1]
        if lang not in out:
            out[lang] = v
        elif out[lang] is not None:
            out[lang] = None if v is None else min(out[lang], v)
    return out


def graph_schema(graph) -> dict[str, int | None]:
    """{language of `graph`'s projects: the oldest schema version they were built under, None when
    one carries none}. Raises if the graph can't be read; {} for a non-Auryn graph."""
    return _built_by_language(graph.ro_query(_PROJECT_VERSIONS).result_set)


def _by_language(v) -> dict[str, int | None]:
    """A graph's languages as {language: built version}; also from the older shapes: a set of
    languages (versions unknown), or (languages, one built version)."""
    if isinstance(v, dict):
        return dict(v)
    langs, built = v if isinstance(v, tuple) else (v, None)
    return dict.fromkeys(langs, built)


def _stale_languages(built: dict[str, int | None], machine: int, current: int) -> set[str]:
    """The languages (of {language: built version}; None = unknown -> this machine's stamp) whose graph
    changed since that language was built; empty when the graph is current for all of them."""
    out = set()
    for lang, v in built.items():
        since = machine if v is None else v
        if since >= current:
            continue
        changed = languages_changed(since, current)
        if changed is None or lang in changed:
            out.add(lang)
    return out


def affected_graphs(graph_languages: dict, since: int, current: int = GRAPH_SCHEMA_VERSION) -> list[str]:
    """The graphs (of `graph_languages`: graph -> languages, or -> (languages, built version)) holding a
    language whose graphs changed between the schema they were built under and `current`; a graph with
    no built version is judged by `since` (this machine's stamp)."""
    return sorted(g for g, v in graph_languages.items() if _stale_languages(_by_language(v), since, current))


def warn_if_stale(read_graph_languages, *, target: str, stamps: bool,
                  current_version: int = GRAPH_SCHEMA_VERSION) -> list[str]:
    """If this machine last ingested under an older, schema-incompatible Auryn, warn once per affected
    graph on the target DB and (when `stamps`: the command targets the configured backend) advance the
    stamp. `read_graph_languages()` -> {graph: languages} or {graph: (languages, built version)} reads
    the target DB; for the configured backend (`stamps=True`) it is skipped once the local stamp is
    current, whereas an explicit `--host` (`stamps=False`) always inspects that DB's graphs since the
    local stamp tracks only the configured backend. Returns the graphs warned about. Never deletes
    anything."""
    cfg = load_config()
    if stamps and cfg.schema_version >= current_version:
        return []
    try:
        graphs = read_graph_languages()
    except Exception as e:  # noqa: BLE001 -- an unreadable DB must not break the ingest; retry next time
        if cfg.schema_version >= current_version:  # an explicit --host check: no change is known here
            logger.warning("The graphs on %s couldn't be listed to check whether any was built under an "
                           "older graph schema (%s); will check again next time.", target, e)
        else:
            logger.warning("Auryn's graph schema changed (v%d -> v%d), but the graphs on %s couldn't be "
                           "listed to check which need re-ingesting (%s); will check again next time.",
                           cfg.schema_version, current_version, target, e)
        return []
    stale = [g for g in affected_graphs(graphs, cfg.schema_version, current_version)
             if (target, g) not in _warned]
    for g in stale:
        built = _by_language(graphs[g])
        langs = _stale_languages(built, cfg.schema_version, current_version)
        _warned.add((target, g))
        _warn(g, target, langs, _oldest(built, langs, cfg.schema_version), current_version)
    if stamps:
        set_schema_version(current_version)
    return stale


def _oldest(built: dict[str, int | None], langs: set[str], machine: int) -> int:
    """The oldest schema the stale `langs` were built under (an unknown one: this machine's stamp)."""
    return min(machine if built[lang] is None else built[lang] for lang in langs)


def _warn(graph: str, target: str, langs: set[str], built: int, current: int) -> None:
    logger.warning(
        "Auryn's graph schema changed (v%d -> v%d): graph %r on %s holds %s, whose graph changed. "
        "It is NOT rebuilt automatically, and ingesting again alone keeps the old ids (an unchanged "
        "repo is skipped); until it is rebuilt, resyncs may leave stale nodes and queries can be "
        "incomplete. To rebuild it, for each repo in it run %s.",
        built, current, graph, target, ", ".join(sorted(langs)), MANUAL_STEPS,
    )


def check_graph(writer, project_name: str, current_version: int = GRAPH_SCHEMA_VERSION, *,
                rows: list | None = ...) -> bool:
    """Before an ingest of `project_name` into `writer`'s graph: True if the graph is current for it
    (so the ingest may stamp it), False -- with the once-per-graph warning -- if it was built under an
    older schema that changed one of its languages, which an incremental resync can't fix. A project new
    to the graph is current. One built before graphs carried a version is judged by this machine's
    stamp, as before. `rows` -- (id, _schema_version, ...) of the project's :Project nodes, None when
    unreadable -- is the caller's read when it has one; otherwise it's read here. Each language is
    judged by its own nodes' version: an unversioned one (a language new to the project) falls back
    to this machine's stamp without hiding an older version another language records."""
    if rows is ...:
        try:
            rows = writer.ro_query("MATCH (p:Project) WHERE p.name = $n RETURN p.id, p._schema_version",
                                   {"n": project_name}).result_set
        except Exception:  # noqa: BLE001 -- not an Auryn graph yet, or unreadable: nothing to judge
            return True
    if not rows:
        return True
    built = _built_by_language(rows)
    machine = load_config().schema_version
    stale = _stale_languages(built, machine, current_version)
    if not stale:
        return True
    graph = getattr(getattr(writer, "_graph", writer), "name", "?")
    if not any(g == graph for _, g in _warned):
        _warned.add(("the target DB", graph))
        _warn(graph, "the target DB", stale, _oldest(built, stale, machine), current_version)
    return False


def stamp_graph(writer, project_name: str, current_version: int = GRAPH_SCHEMA_VERSION) -> None:
    """After a clean ingest of a current (check_graph) project: record the schema it was built under."""
    writer.query("MATCH (p:Project) WHERE p.name = $n SET p._schema_version = $v",
                 {"n": project_name, "v": current_version})
