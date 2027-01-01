"""Paths under the Auryn home directory (default ``~/.auryn``).

One central folder holds everything Auryn creates on a machine -- durable state at the
top (``config.toml``, the ``store.db`` RDB) and ephemeral runtime state under ``run/`` -- so a
full uninstall is "remove one directory", and nothing is ever written into a user's repo. The
caches, which can always be made again, have a folder of their own (`cache_home`).

The root is overridable with ``AURYN_HOME`` (tests and non-default installs). See
docs/adr/0001-onboarding-and-server-lifecycle.md.
"""

from __future__ import annotations

import os
from pathlib import Path

_ENV_HOME = "AURYN_HOME"


def home_dir() -> Path:
    """The Auryn home directory. ``AURYN_HOME`` overrides the ``~/.auryn``
    default. Not created here -- callers that write create the specific subdir they need."""
    override = os.environ.get(_ENV_HOME)
    return Path(override).expanduser() if override else Path.home() / ".auryn"


def cache_home() -> Path:
    """Root for all on-disk caches -- git clones (`repos/`), the per-language parse caches and the local
    search model (`models/`). An explicit `cache_root` always wins; otherwise `$AURYN_CACHE_HOME`, else
    `~/.cache/auryn`. Resolved at CALL time (not import), so a parallel test worker -- or a daemon
    running concurrent ingests -- can point its cache at an isolated directory via the env var with no
    import-order race, instead of several processes writing the one shared `~/.cache/auryn`."""
    env = os.environ.get("AURYN_CACHE_HOME")
    return Path(env) if env else Path.home() / ".cache" / "auryn"


def config_path() -> Path:
    """Durable, user-owned config: the chosen backend and the install manifest."""
    return home_dir() / "config.toml"


def store_db_path() -> Path:
    """The RDB the local (falkordb-lite) backend persists to -- one file holding every
    repo's graph as a separately-named FalkorDB graph."""
    return home_dir() / "store.db"


def hooks_dir() -> Path:
    """User-authored post-hook modules, auto-discovered and run after ingestion (full and
    incremental). Each ``*.py`` defines a top-level ``run(writer, repo, target_sha)`` (see
    core/registry._load_local_hooks). Machine-wide and user-owned -- never read from a repo,
    so ingesting an untrusted clone can't execute code. Not created here; `auryn hooks new`
    and discovery create it on demand."""
    return home_dir() / "hooks"


def usage_log_path() -> Path:
    """Durable, append-only JSONL log of agent tool calls against the MCP server -- one event per
    graph access (see core/usage.py). Lives at the top of the home dir (not under run/) so it
    survives across sessions and reboots; `auryn stats` aggregates it. Local-only, never sent
    anywhere."""
    return home_dir() / "usage.jsonl"


def run_dir() -> Path:
    """Ephemeral runtime state (rendezvous file, lock, daemon log). Safe to delete; it is
    recreated on the next local-server start."""
    return home_dir() / "run"


def server_info_path() -> Path:
    """Rendezvous file the local daemon writes and clients read to discover its random port."""
    return run_dir() / "server.json"


def server_lock_path() -> Path:
    """fcntl lock file serializing concurrent cold-starts of the local daemon."""
    return run_dir() / "server.lock"


def serve_log_path() -> Path:
    """Where the detached local daemon's stdout/stderr are redirected (it must not inherit a
    caller's stdio -- an MCP server's stdio *is* its protocol stream)."""
    return run_dir() / "serve.log"


def watcher_pid_path() -> Path:
    """PID file the save-trigger watcher daemon writes (owns it for its lifetime)."""
    return run_dir() / "watcher.pid"


def watcher_log_path() -> Path:
    """Where the detached watcher daemon's stdout/stderr go."""
    return run_dir() / "watcher.log"


def resync_log_path() -> Path:
    """Where the git resync hooks (core/hooks.py) log a failed resync: the hook runs it in the
    background, so its output would otherwise go nowhere. Appended to; a run that succeeds adds
    nothing."""
    return run_dir() / "resync.log"


def index_log_path() -> Path:
    """Where the index `auryn install` starts in the background (lifecycle.index_in_background)
    writes its output: the ingest's progress, its summary, and the reason when it fails. Appended
    to, each run under a line naming its command."""
    return run_dir() / "index.log"


def holds_lock_file(lock_file, path: Path) -> bool:
    """Whether the open `lock_file` is still the file at `path` (same device and inode). A daemon's
    flock guards single-flight only while its file stays on disk: wiping AURYN_HOME under a live
    daemon deletes it, and the next ingest then locks a NEW file at the same path and starts a second
    daemon on the same queue. So a daemon whose lock file is gone or replaced no longer owns its queue
    and must exit -- the embed and deepen daemons check this at every poll."""
    try:
        on_disk = os.stat(path)
    except OSError:
        return False
    held = os.fstat(lock_file.fileno())
    return (on_disk.st_dev, on_disk.st_ino) == (held.st_dev, held.st_ino)


def embed_dir() -> Path:
    """Runtime state for the background embedding daemon (lock, pidfile, log, request queue).
    One daemon per machine builds every repo's vectors off the ingest critical path."""
    return run_dir() / "embed"


def embed_lock_path() -> Path:
    """fcntl run-lock the embed daemon holds for its whole life -- single-flight: a second
    daemon that can't acquire it exits, so there's never more than one (and the model loads once)."""
    return embed_dir() / "daemon.lock"


def embed_pid_path() -> Path:
    """PID file the embed daemon writes; producers read it to decide whether to spawn one."""
    return embed_dir() / "daemon.pid"


def embed_log_path() -> Path:
    """Where the detached embed daemon's stdout/stderr go."""
    return embed_dir() / "daemon.log"


def embed_requests_dir() -> Path:
    """The embed daemon's work queue: one ``<graph>.json`` file per graph with pending vectors.
    The many-producers -> one-consumer seam (an ingest drops a request; the daemon drains it)."""
    return embed_dir() / "requests"


def deepen_dir() -> Path:
    """Runtime state for the background deepen daemon (lock, pidfile, log, request queue). One daemon
    per machine runs the deep (type-resolving) analysis pass off the ingest critical path, so a graph
    is queryable at fast-pass speed and deepens in the background (jedi/Roslyn/rust-analyzer)."""
    return run_dir() / "deepen"


def deepen_lock_path() -> Path:
    """fcntl run-lock the deepen daemon holds for its whole life -- single-flight, so only one runs."""
    return deepen_dir() / "daemon.lock"


def deepen_pid_path() -> Path:
    """PID file the deepen daemon writes; producers read it to decide whether to spawn one."""
    return deepen_dir() / "daemon.pid"


def deepen_log_path() -> Path:
    """Where the detached deepen daemon's stdout/stderr go."""
    return deepen_dir() / "daemon.log"


def deepen_requests_dir() -> Path:
    """The deepen daemon's work queue: one ``<graph>.json`` file per repo awaiting a deep pass. The
    request carries the repo's local dir + project name, so the daemon re-runs the ingest with
    deep="inline" (the fast phase short-circuits; only the deep phase does work)."""
    return deepen_dir() / "requests"
