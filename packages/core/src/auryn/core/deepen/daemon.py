"""The background deepen daemon: runs the deep (type-resolving) analysis pass *off* the ingest
critical path.

Why a detached daemon rather than an inline pass or a thread (same rationale as the embed daemon):
- **Non-blocking.** The deep pass is heavy (jedi inference, Roslyn builds, rust-analyzer can take
  minutes). Running it inline makes the ingest call (CLI `ingest`, MCP `index_repository`) block until
  it finishes. The fast graph is already queryable the moment phase 1 is done, so there's no reason to
  keep the caller waiting -- `request_deepen` enqueues and returns immediately.
- **Survives the producer exiting.** A one-shot `auryn ingest` process would kill an in-process thread
  the moment it prints its report (`deep="background"` has exactly this flaw). A detached session
  (`start_new_session=True`) outlives it, so the graph still deepens.
- **One worker, many producers.** Several ingests share a single daemon draining a filesystem queue
  (`run/deepen/requests/<graph>.json`).

How "deepen a repo" works without a bespoke code path: the daemon simply **re-runs the normal ingest
with `deep="inline"`**. The fast phase short-circuits when the graph is already at the same revision
with `depth="fast"` (the two-phase depth marker + `_DEPTH_RANK`), so only the deep phase does work and
upgrades the graph to `depth="deep"`. That makes a duplicate or replayed request a cheap no-op (an
already-deep graph short-circuits both phases), and a working tree that moved meanwhile self-heals.

No-orphan guarantees mirror the embed daemon: idle-exit after `IDLE_GRACE`, an fcntl single-flight
run-lock the OS drops on any death, detached-never-waited spawning (reparent + reap), an exit once
the lock file is gone or replaced, and `auryn stop` stopping it before the local FalkorDB.

CONNECTION. Like the embed daemon, this runs only against the *configured* backend (the shared local
daemon or a configured remote) via `ensure_server(load_backend())` -- ad-hoc connections an external
process couldn't reach (serverless/quickstart embedded DB, explicit `--host`) use `deep="inline"`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from auryn.core import dep_policy
from auryn.core.home import (
    deepen_dir,
    deepen_lock_path,
    deepen_log_path,
    deepen_pid_path,
    deepen_requests_dir,
    holds_lock_file,
)

logger = logging.getLogger(__name__)

# Per-ingest settings the replay must repeat, as the producer had them: it is a full ingest, so under the
# daemon's own env it would drop or keep dependency files, translated documents (AURYN_DOC_COPIES) or doc
# links (AURYN_DOC_LINKS) against what this ingest asked for. By the request's key.
_REPLAYED_ENV = {"ingest_deps": dep_policy.ENV, "doc_copies": "AURYN_DOC_COPIES", "doc_links": "AURYN_DOC_LINKS"}

try:
    import fcntl  # POSIX-only; the local backend already requires it (see server_manager)
except ImportError:  # pragma: no cover - native Windows
    fcntl = None

_POLL_SECONDS = float(os.environ.get("AURYN_DEEPEN_DAEMON_POLL", "") or 2.0)
"""How often the daemon rescans the request queue."""

_IDLE_GRACE_SECONDS = float(os.environ.get("AURYN_DEEPEN_DAEMON_IDLE", "") or 60.0)
"""How long the queue must stay empty before the daemon self-terminates (the no-orphan guard)."""

_STOP_WAIT_SECONDS = 5.0
"""How long `stop_*_daemon()` waits for the daemon to exit after SIGTERM."""

_MAX_ATTEMPTS = 3
"""Per-repo deepen attempts before a request is dropped -- rides out a transient blip without
spinning forever on a permanently-failing one (e.g. rust-analyzer not installed)."""


# -- pid / liveness (same shape as the embed daemon) ------------------------------------------
def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid() -> int | None:
    try:
        return int(deepen_pid_path().read_text().strip())
    except (OSError, ValueError):
        return None


def is_daemon_running() -> bool:
    """Whether a live deepen daemon is already up (a stale pidfile from an unclean death reads as
    not-running, and is reaped on the next spawn)."""
    return _pid_alive(_read_pid())


# -- producer side: enqueue + ensure ----------------------------------------------------------
def _request_path(graph_name: str, project_name: str | None = None) -> Path:
    """A stable, filesystem-safe request filename per (graph, project), so repeated requests for the
    same repo coalesce to one queue entry -- but DISTINCT repos sharing a graph (MCP indexes several
    into one) keep separate entries and both get deepened. blake2b (not the salted builtin hash) so
    DIFFERENT producer processes map the same repo to the same filename (cross-process coalescing)."""
    key = f"{graph_name}\x00{project_name or ''}"
    safe = "".join(c if c.isalnum() or c in "-._" else "_" for c in f"{graph_name}.{project_name or 'repo'}") or "graph"
    safe = safe[:120]  # keep the whole basename (+ `.<10-hex>.json.<pid>.<tid>.tmp`) under the 255-byte FS limit
    digest = hashlib.blake2b(key.encode("utf-8"), digest_size=5).hexdigest()  # the digest, not `safe`, is what disambiguates
    return deepen_requests_dir() / f"{safe}.{digest}.json"


def daemon_supported() -> bool:
    """Whether the background deepen daemon can run on this platform -- it needs POSIX ``fcntl`` for
    the single-flight run-lock. On native Windows it can't, so callers must deepen inline instead."""
    return fcntl is not None


def request_deepen(graph_name: str, local_dir: str, project_name: str | None = None,
                   embed: str | None = None) -> None:
    """Enqueue a background deep pass for `graph_name` and make sure a daemon is running to drain it.
    Returns immediately -- the deep pass happens in the daemon, which re-runs the ingest of `local_dir`
    with deep="inline" (the fast phase short-circuits). `embed` carries the producer's embedding mode so
    the replay makes the SAME embed decision -- honoring an original `embed="off"` yet still refreshing
    vectors if the working tree changed before the daemon ran. Coalescing: a second request for the same
    (graph, project) overwrites the first, so a burst of resyncs doesn't pile up queue entries."""
    requests = deepen_requests_dir()
    requests.mkdir(parents=True, exist_ok=True)
    target = _request_path(graph_name, project_name)
    # per-process AND per-thread temp name -> no two concurrent writers clobber each other's
    # half-written file before the atomic rename publishes it.
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload: dict[str, str] = {"graph": graph_name, "local_dir": local_dir}
    if project_name:
        payload["project_name"] = project_name
    if embed:
        payload["embed"] = embed
    # Carry the producer's parse-pool size (the --workers it set via AURYN_PARSE_WORKERS) in the
    # request, so a long-lived daemon that was started under a different env still replays THIS
    # request at the requested size instead of its own stale default (unified --workers, #857).
    workers = os.environ.get("AURYN_PARSE_WORKERS", "").strip()
    if workers:
        payload["workers"] = workers
    for key, env in _REPLAYED_ENV.items():
        if value := os.environ.get(env, "").strip():
            payload[key] = value
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, target)  # atomic publish: the daemon never reads a half-written request
    ensure_deepen_daemon()


def ensure_deepen_daemon() -> bool:
    """Start the detached deepen daemon if one isn't already up. Returns True if it's running (or was
    just spawned). A running daemon picks up newly-queued requests on its next poll."""
    if fcntl is None:  # pragma: no cover - native Windows has no local daemon anyway
        logger.debug("Deepen daemon unsupported on this platform; skipping background deep pass")
        return False
    if is_daemon_running():
        return True
    deepen_dir().mkdir(parents=True, exist_ok=True)
    # Open in a `with` so the PARENT always releases its copy of the fd (even if Popen raises); the
    # detached child keeps its own dup'd fd for stdout/stderr.
    with open(deepen_log_path(), "ab") as log:
        subprocess.Popen(
            [sys.executable, "-P", "-m", "auryn", "deepen-daemon"],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True,
        )
    logger.info("Spawned background deepen daemon")
    return True


def stop_deepen_daemon() -> bool:
    """Signal a running deepen daemon to stop (it also idle-exits on its own). Returns False if nothing
    was running. Waits up to `_STOP_WAIT_SECONDS`; a daemon in the middle of a
    request finishes it first and keeps its pidfile, so `is_daemon_running()` afterwards says
    whether it is gone yet. `auryn stop` calls it via
    `server_manager.stop_background_daemons()`."""
    pid = _read_pid()
    if not _pid_alive(pid):
        _drop_pidfile_of(pid)
        return False
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + _STOP_WAIT_SECONDS
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.05)
    if not _pid_alive(pid):  # one still finishing its current request keeps its pidfile until it exits
        _drop_pidfile_of(pid)
    return True


def _drop_pidfile_of(pid: int | None) -> None:
    """Remove the pidfile if it still names `pid` -- not one a replacement daemon wrote meanwhile."""
    if pid and _read_pid() == pid:
        with contextlib.suppress(OSError):
            deepen_pid_path().unlink()


# -- daemon side ------------------------------------------------------------------------------
def run_deepen_daemon() -> None:
    """The daemon body (foreground; `auryn deepen-daemon` runs this in a detached session). Holds the
    single-flight run-lock, drains the request queue running each repo's deep pass, and self-terminates
    once the queue has been idle past the grace window. Safe to invoke when another daemon already holds
    the lock -- it returns immediately."""
    if fcntl is None:  # pragma: no cover - native Windows
        logger.warning("Deepen daemon unsupported on this platform")
        return
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    deepen_dir().mkdir(parents=True, exist_ok=True)
    lock_file = open(deepen_lock_path(), "w")  # noqa: SIM115 -- held open for the daemon's lifetime
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        logger.info("Another deepen daemon already holds the lock; exiting")
        lock_file.close()
        return

    stop = _install_signal_handlers()
    deepen_pid_path().write_text(str(os.getpid()))
    try:
        _drain_loop(stop, lock_file)
    finally:
        if _read_pid() == os.getpid():  # a daemon that lost its lock file leaves the new one's pidfile
            with contextlib.suppress(OSError):
                deepen_pid_path().unlink()
        with contextlib.suppress(Exception):
            fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()
        logger.info("Deepen daemon exiting")


def _install_signal_handlers() -> dict:
    """A tiny mutable flag the SIGTERM/SIGINT handlers flip so the drain loop exits cleanly."""
    stop = _STOP
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError):  # only valid on the main thread
            signal.signal(sig, lambda *_: stop.__setitem__("flag", True))
    return stop


_STOP = {"flag": False}
"""Set once `auryn stop` signalled this daemon: from then on nothing may (re)start the local FalkorDB."""


def _recover_inflight() -> None:
    """Reclaim requests a previous daemon crashed mid-deepen on. `_process_request` claims a request by
    renaming `<g>.json` -> `<g>.inflight`; if the daemon then dies, the drain loop (which scans only
    `*.json`) would never see it again. Renaming every stray `*.inflight` back re-queues it (the deep
    pass is idempotent -- an already-deep graph short-circuits, so a half-done one simply finishes)."""
    for inflight in deepen_requests_dir().glob("*.inflight"):
        with contextlib.suppress(OSError):
            os.replace(inflight, inflight.with_suffix(".json"))


def _drain_loop(stop: dict, lock_file=None) -> None:
    def done() -> bool:
        if stop["flag"]:
            return True
        if lock_file is not None and not holds_lock_file(lock_file, deepen_lock_path()):
            logger.warning("Deepen daemon lock file %s was removed or replaced; exiting", deepen_lock_path())
            return True
        return False

    _recover_inflight()  # re-queue anything a prior daemon crashed on before we start draining
    attempts: dict[str, int] = {}
    client = None  # resolved lazily; cached across requests, dropped on a connection error
    idle_since: float | None = None

    logger.info("Deepen daemon up (poll=%.1fs idle-grace=%.1fs)", _POLL_SECONDS, _IDLE_GRACE_SECONDS)
    while not done():
        requests = sorted(deepen_requests_dir().glob("*.json"))
        if not requests:
            if idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since >= _IDLE_GRACE_SECONDS:
                return  # queue idle past the grace window -> self-terminate (no orphan)
            time.sleep(_POLL_SECONDS)
            continue

        idle_since = None
        for req in requests:
            if done():
                return
            client = _process_request(req, client, attempts)
        time.sleep(_POLL_SECONDS)  # breathe between passes so a failing+requeued request can't hot-spin


def _process_request(req: Path, client, attempts: dict[str, int]):
    """Deepen one queued repo. Claims the request by renaming it to `.inflight` (so a second pass -- or
    another daemon mid-handover -- won't double-take it), runs the deep pass, then deletes the claim on
    success. On failure it re-queues with a bounded retry; after `_MAX_ATTEMPTS` it drops the request
    (the graph stays at depth=fast; a future ingest re-requests it). Returns the (possibly refreshed)
    client."""
    inflight = req.with_suffix(".inflight")
    try:
        os.replace(req, inflight)
    except FileNotFoundError:
        return client  # already claimed/removed this cycle -- nothing to do

    try:
        data = json.loads(inflight.read_text())
        if not isinstance(data, dict):
            raise ValueError("request payload is not a JSON object")
        graph_name = data["graph"]
        local_dir = data["local_dir"]
        project_name = data.get("project_name")
        embed = data.get("embed")  # the producer's embed mode (None -> the ingest's default)
        workers = data.get("workers")  # the producer's --workers (None -> the daemon's own default)
        # the producer's settings (None -> it set none: the default)
        settings = {env: data.get(key) for key, env in _REPLAYED_ENV.items()}
        if not isinstance(graph_name, str) or not graph_name or not isinstance(local_dir, str) or not local_dir:
            raise ValueError("request missing graph or local_dir")
    except (OSError, ValueError, KeyError, TypeError):
        # Any shape of corrupt entry is dropped, never propagated -- one bad file must not take the
        # daemon down.
        logger.warning("Dropping malformed deepen request %s", inflight.name)
        inflight.unlink(missing_ok=True)
        return client

    key = req.name  # retry accounting per (graph, project) request, not per graph (repos share graphs)
    try:
        client = client or _connect()
        _deepen(client, graph_name, local_dir, project_name, embed, workers, settings)
        inflight.unlink(missing_ok=True)
        attempts.pop(key, None)
    except Exception as exc:
        attempts[key] = attempts.get(key, 0) + 1
        n = attempts[key]
        if n < _MAX_ATTEMPTS:
            logger.exception("Deepening %r failed (attempt %d/%d); will retry", key, n, _MAX_ATTEMPTS)
            # Re-queue for the next pass -- but only if a NEWER request for the same (graph, project)
            # hasn't been published meanwhile (a replacement checkout): don't clobber it with this stale
            # one. If one has, drop this inflight; the newer `.json` supersedes it.
            if req.exists():
                inflight.unlink(missing_ok=True)
            else:
                with contextlib.suppress(OSError):
                    os.replace(inflight, req)
        else:
            logger.exception("Deepening %r failed %d times; dropping request", key, n)
            # A newer request for this (graph, project) supersedes the drop: its pass will run (and clear or
            # record for itself), so a "fast is final" stamp now would be wrong.
            if isinstance(exc, DeepPassFailed) and not req.exists():
                _record_dropped(graph_name, exc)
            inflight.unlink(missing_ok=True)
            attempts.pop(key, None)
        client = None  # a DB error may have poisoned the client -- re-resolve next time
    return client


def _why(r) -> str | None:
    """Why a replayed language failed: its deep pass's error, else its whole pass's."""
    return r.deep_error or r.error


class DeepPassFailed(RuntimeError):
    """A replayed ingest whose deep phase errored for some languages: carries what _record_dropped needs
    to stamp each failed language's Project (the ids are commit-scoped, so the commit the attempt ran at)."""

    def __init__(self, graph_name: str, report, errored: list) -> None:
        super().__init__(f"deep pass errored for {graph_name!r}: "
                         + ", ".join(f"{r.language} ({_why(r)})" if _why(r) else r.language for r in errored))
        self.report = report
        self.errored = errored


def _record_dropped(graph_name: str, exc: DeepPassFailed) -> None:
    """Put a dropped deep pass on record where `auryn_status` and `auryn list` read it: the same
    commit-scoped `deep_unavailable` stamp a missing deep tool leaves (GraphWriter.record_deep_unavailable),
    on each errored language's Project, at the commit the attempt ran at -- so a later commit never inherits
    it, and the next deep attempt clears it. Without it the drop was only a daemon-log line and the project
    silently stayed shallow (#975). On a fresh connection (a DB error may have poisoned the old one), and
    best-effort: the graph may be what failed."""
    from auryn.core.graph_client import GraphWriter
    from auryn.core.ingest import _deep_project_id

    report = exc.report
    if _STOP["flag"]:  # `auryn stop` is shutting FalkorDB down: recording would start it again
        logger.warning("Deep pass for %r dropped during shutdown; not recorded", graph_name)
        return
    try:
        writer = GraphWriter(_connect().select_graph(graph_name))
        for r in exc.errored:
            pid = _deep_project_id(r.language, report.project_name, report.solution_name)
            if pid is None:
                continue
            why = (f"the background deep pass failed {_MAX_ATTEMPTS} times"
                   + (f": {str(_why(r))[:300]}" if _why(r) else ""))
            # Only while the Project is still at the attempted commit: the lock was released after the
            # attempt, and an ingest since may have moved it on (and recorded its own reason).
            writer.record_deep_unavailable(pid, why, report.commit_sha, only_if_current=True)
    except Exception:  # noqa: BLE001 -- a status hint; never let it mask the drop itself
        logger.warning("Could not record the dropped deep pass on %r", graph_name, exc_info=True)


def _set_env(values: dict[str, str | None]) -> None:
    """Set each environment variable, or drop it when its value is None or empty."""
    for name, value in values.items():
        if value:
            os.environ[name] = str(value)
        else:
            os.environ.pop(name, None)


def _deepen(client, graph_name: str, local_dir: str, project_name: str | None, embed: str | None = None,
            workers: str | None = None, settings: dict[str, str | None] | None = None) -> None:
    """Run the deep pass for one repo by re-running its ingest with deep="inline" against the already
    fast-built graph -- the fast phase short-circuits (same sha + depth=fast), so only the deep upgrade
    does work. Held under the per-repo `sync_lock` (as the CLI/MCP/hook syncs are), so a concurrent
    resync can't interleave with the delta read+write. Raises on a deep-phase error so the caller
    retries (ingest_directory reports an error on the LanguageReport rather than raising)."""
    from auryn.core.graph_client import GraphWriter
    from auryn.core.ingest import embed_after_ingest, ingest_directory
    from auryn.core.project import resolve_project_root
    from auryn.core.sync_lock import sync_lock

    if not Path(local_dir).is_dir():
        logger.warning("Deepen skipped for %r: local dir %s no longer exists", graph_name, local_dir)
        return
    writer = GraphWriter(client.select_graph(graph_name))
    # The daemon reconnects to the CONFIGURED backend (_connect). If the producer ingested against a
    # DIFFERENT backend (a library caller's custom server; the embedded-DB case is already filtered out
    # before enqueue), the configured backend has no such project -- re-ingesting here would wrongly
    # build a full graph on the wrong server. So only deepen a project the fast pass already put here;
    # a mismatch (or a since-deleted graph) is a safe no-op.
    if project_name and not writer.ro_query(
        "MATCH (p:Project {name: $n}) RETURN 1 LIMIT 1", {"n": project_name}
    ).result_set:
        logger.warning("Deepen skipped for %r/%r: no matching project on the configured backend "
                       "(stale request, deleted graph, or a non-configured backend)", graph_name, project_name)
        return
    # Apply the PRODUCER's parse-pool size for THIS replay only, then restore -- so one request's
    # --workers can't leak into the next on this long-lived daemon (whose own env may differ).
    _prev_workers = os.environ.get("AURYN_PARSE_WORKERS")
    if workers:
        os.environ["AURYN_PARSE_WORKERS"] = str(workers)
    # The producer's other settings, the same way -- but ALWAYS scoped, not only when one is carried:
    # the daemon inherits the env of whichever ingest spawned it, so a daemon started by an
    # `--include-deps` ingest would otherwise replay a later plain ingest (no override, so the config
    # default) with deps on. No carried value -> no override for this replay either.
    _prev = {env: os.environ.get(env) for env in _REPLAYED_ENV.values()}
    _set_env({env: (settings or {}).get(env) for env in _prev})
    try:
        with sync_lock(resolve_project_root(local_dir), queue_one=False):
            # Replay with the PRODUCER's embed mode (carried in the request): honors an original
            # embed="off", yet still refreshes vectors if the working tree changed between the producer's
            # embed and now (the replay's incremental resync picks up the delta, and its embed tail
            # embeds the new nodes). Embedding is idempotent, so when nothing changed this is a cheap
            # scan that embeds nothing.
            report = ingest_directory(writer, local_dir, project_name=project_name, deep="inline", embed=embed,
                                      defer_embed=True)
        if not _STOP["flag"]:  # after `auryn stop`, no new embed daemon: the next sync embeds the delta
            embed_after_ingest(writer, "inline", embed)  # vector pass outside the lock, like the CLI/MCP syncs
    finally:
        if workers:
            if _prev_workers is None:
                os.environ.pop("AURYN_PARSE_WORKERS", None)
            else:
                os.environ["AURYN_PARSE_WORKERS"] = _prev_workers
        _set_env(_prev)
    # A whole-language failure (`error`, the fast pass included) fails the replay as much as a deep
    # pass that errored: both are retried, then recorded, never logged as deepened.
    errored = [r for r in report.languages if r.deep_status == "error" or r.error]
    if errored:  # surface as a failure so _process_request's bounded retry kicks in
        raise DeepPassFailed(graph_name, report, errored)
    deepened = sum(1 for r in report.languages if r.deep_status == "inline")
    logger.info("Deepened graph %r (%s): %d language(s) upgraded", graph_name, local_dir, deepened)


def _connect():
    """A client to the *configured* backend -- the same one every producer that enqueues a background
    deepen used (ad-hoc connections force inline and never reach here)."""
    from auryn.core.app_config import load_backend
    from auryn.core.graph_client import connect_client
    from auryn.core.server_manager import ensure_server

    return connect_client(ensure_server(load_backend()))
