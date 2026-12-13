"""Graph-schema-version migration (#851).

A breaking change to the graph's label / relationship-type vocabulary (a bump of
graph_model.GRAPH_SCHEMA_VERSION -- a rename/split/removal, e.g. #849's Typedef->TypeAlias) makes an
already-ingested graph incompatible: an *incremental* resync re-emits only changed files, so nodes
written under the old label linger and queries silently return a half-migrated graph.

Detection is PURELY a version comparison -- the running Auryn stamps the generation it ingests under
in `app_config.Config.schema_version`; when that trails `GRAPH_SCHEMA_VERSION`, the machine last
ingested under an incompatible Auryn. The graph's own labels/edges are never inspected (that would be
fragile -- a graph can lack a renamed label yet still be stale).

What happens on a stale machine, the first time any ingest/sync runs:
  * LOCAL backend (bundled falkordb-lite): delete each registered graph that holds a language changed
    since the stamp (graph_model.SCHEMA_CHANGES) and re-ingest its registered repos from scratch, with
    the file filters they were ingested with -- a clean rebuild under the new vocabulary. Disk hooks
    and the registry survive (they are files/config, not graph nodes; a re-ingest re-wires triggers
    idempotently). A graph is deleted only when it can be rebuilt exactly (`graph_plan`): every
    project in it is a registered local repo whose filters are recorded. Otherwise it is left as it
    is, with a warning naming the manual `auryn forget` + ingest procedure.
  * REMOTE / shared backend (any --host, or a remote backend): NEVER destroy someone else's DB. Warn
    with the same manual procedure, and do NOT advance the (local-graph) stamp.

The stamp is advanced only after a FULLY successful local rebuild, so a failed/partial migration
retries next time rather than marking an incomplete graph as done (graphs it did rebuild are recorded,
Config.schema_rebuilt, and are not rebuilt again). A machine-wide inter-process lock
serializes the destructive rebuild across the burst of hook-triggered `sync` processes an upgrade can
spawn, and the version is re-checked after the lock is taken (another process may have just migrated).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
from pathlib import Path

from auryn.core.app_config import load_config, set_schema_version
from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

try:
    import fcntl
except ImportError:  # native Windows -- no fcntl; the migration runs unserialized there, as sync does
    fcntl = None

logger = logging.getLogger("auryn.ingest")

# Re-entry guard (in-process): the re-ingests a migration launches must not themselves trigger one.
_state = threading.local()
_remote_warned = False  # warn about an un-migratable remote graph once per process, not every command

# The manual way to bring one repo's graph to the new schema. Re-ingesting alone doesn't: an unchanged
# repo is skipped (its stored commit matches), keeping its old ids.
MANUAL_STEPS = ("`auryn forget <repo dir>` with the same connection flags (add `--project <name>` in a "
                "graph shared by several repos, so the others stay) -- this drops that repo's graph, "
                "embeddings included -- then ingest it again (with the filters you used)")

_REMOTE_URI = re.compile(r"^[A-Za-z][\w+.-]*://|^[\w.-]+@[\w.-]+:")  # a URL, or scp-style git@host:org/repo


def _local_key(path: str) -> str | None:
    """A local path in one comparable spelling on every OS (resolved, case-folded where the OS folds
    case); None for a remote URI or a relative path, which can't be pinned to a directory."""
    if _REMOTE_URI.match(path) or not Path(path).anchor:  # anchor: a root ('/', '\\') or a drive
        return None
    return os.path.normcase(str(Path(path).resolve()))


def graph_plan(projects, repos, changed_langs) -> tuple[str, str | None]:
    """How to migrate one existing graph: ("skip", None) when it holds no language changed since the
    stamp (`changed_langs`; None = every language) -- it is still valid; ("rebuild", None) when deleting
    and re-ingesting `repos` (the live registrations targeting it) restores all of it; else ("leave",
    why). `projects` are the graph's (language, name, repo_uri) Project rows.

    Rebuildable means every project is one of those repos -- by name, and by path when it records a
    local one (a project ingested from a remote URI, or by an importer, has no registration to rebuild
    it from) -- and every repo has its ingest filters recorded (a rebuild must not index files the
    original ingest left out)."""
    if not projects or (changed_langs is not None and not any(lang in changed_langs for lang, _, _ in projects)):
        return "skip", None
    names = {r.project_name or Path(r.local_dir).name for r in repos}
    dirs = {k for r in repos if (k := _local_key(r.local_dir))}
    foreign = sorted({name or "?" for _, name, uri in projects
                      if name not in names or (uri and _local_key(str(uri)) not in dirs)})
    if foreign:
        return "leave", (f"project(s) {', '.join(foreign)} were not ingested from a registered local "
                         "directory, so a rebuild can't restore them")
    unfiltered = sorted(r.local_dir for r in repos if r.filters is None)
    if unfiltered:
        return "leave", (f"{', '.join(unfiltered)} predate(s) Auryn recording ingest filters "
                         "(--include-dir/--exclude-dir/...), so a rebuild could index files you excluded")
    return "rebuild", None


@contextlib.contextmanager
def _migration_lock():
    """Machine-wide exclusive lock so a burst of hook-triggered `sync` processes after an upgrade
    don't each delete-and-rebuild concurrently. Blocking (waits for the holder); best-effort where
    fcntl is unavailable (Windows)."""
    if fcntl is None:
        yield
        return
    from auryn.core.home import run_dir

    run_dir().mkdir(parents=True, exist_ok=True)
    lock_path = run_dir() / "schema-migration.lock"
    with open(lock_path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def migrate_schema_if_stale(*, is_local: bool, local_migrate, current_version: int = GRAPH_SCHEMA_VERSION) -> bool:
    """Bring this machine up to date if it last ingested under an older, schema-incompatible Auryn.
    No-op (returns False) once the stored version is current, or while a migration is already running.

    `is_local` is whether the DB this command targets is the bundled local one we may safely destroy
    (the caller decides: default/no `--host` AND a local backend; any explicit `--host` is remote).
    `local_migrate(repos) -> bool` performs the destructive local rebuild and returns True iff EVERY
    graph was rebuilt cleanly; it is injected so this module stays connection-agnostic and testable.
    Returns True iff a full local migration completed (and the stamp advanced)."""
    global _remote_warned
    if getattr(_state, "active", False):
        return False
    cfg = load_config()
    if cfg.schema_version >= current_version:
        return False

    if not is_local:
        # A shared DB is never auto-destroyed; and we must NOT advance the (local-graph) stamp from a
        # remote-targeting command, or the next LOCAL command would skip its own needed migration.
        if not _remote_warned:
            _remote_warned = True
            logger.warning(
                "Auryn's graph schema changed (this machine is stamped v%d, Auryn is now v%d), but this "
                "targets a REMOTE/shared DB -- NOT migrating it (a shared DB is never destroyed "
                "automatically). Ingesting again does not adopt the new schema: an unchanged repo is "
                "skipped. For each repo in it, run %s. Until then incremental resyncs may leave stale "
                "nodes and queries can be incomplete.",
                cfg.schema_version, current_version, MANUAL_STEPS,
            )
        return False

    if not cfg.repos:
        set_schema_version(current_version)  # nothing ingested on this machine yet -> just adopt it
        return False

    with _migration_lock():
        cfg = load_config()  # re-check under the lock: another process may have just migrated
        if cfg.schema_version >= current_version:
            return False
        _state.active = True
        try:
            logger.warning(
                "Auryn's graph schema changed (v%d -> v%d). Rebuilding the local graphs it affects from "
                "their %d registered repo(s) (one-time migration; hooks and registry are kept).",
                cfg.schema_version, current_version, len(cfg.repos),
            )
            # Never past a journaled graph (deleted, not yet rebuilt cleanly): it must be redone first.
            fully_migrated = bool(local_migrate(cfg.repos)) and not load_config().schema_rebuilding
            if fully_migrated:
                set_schema_version(current_version)  # advance ONLY after a clean, complete rebuild
            else:
                logger.warning(
                    "Schema migration did not complete for every repo -- NOT advancing the stored version; "
                    "it will retry on the next ingest/sync. Fix the reported repo(s) or `auryn forget` a dead one."
                )
            return fully_migrated
        finally:
            _state.active = False
