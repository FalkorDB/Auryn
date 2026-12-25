"""Lazy lifecycle for the local (falkordb-lite) FalkorDB backend.

The local backend is a *shared, detached daemon*, not an in-process DB: falkordb-lite's server
dies with the process that created it, and the agent's MCP server, the viewer, and the CLI are
separate processes that must see the same graphs. So exactly one daemon holds the bundled
`redis-server`, on a random loopback port, and everyone else connects to it as an ordinary
network client.

:func:`ensure_server` is the one entry point callers use: for ``remote`` it just returns the
configured connection; for ``local`` it returns the running daemon's connection, cold-starting
it (once, under a lock) if needed. Nothing is always-on -- a fresh boot's first use pays a ~1s
cold start, then every later use reconnects to the already-running daemon.

See docs/adr/0001-onboarding-and-server-lifecycle.md.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # native Windows -- the local backend is unsupported there (see below), so
    fcntl = None  # this module still imports and ensure_server()/run_server() raise a clean error.

from auryn.core.app_config import Backend, load_backend
from auryn.core.graph_client import FalkorDBConfig
from auryn.core.home import (
    home_dir,
    run_dir,
    serve_log_path,
    server_info_path,
    server_lock_path,
    store_db_path,
)
from auryn.core.platform_support import local_backend_supported, local_unsupported_message

logger = logging.getLogger("auryn.server")

# A cold start on an empty store takes ~1s, but the server only answers once the whole store has
# loaded, which grows with the graphs in it (~18s for 400 MB). The wait ends early if the daemon dies.
_STARTUP_TIMEOUT_S = 600.0
_CONNECT_TIMEOUT_S = 0.5
_LOOPBACK = "127.0.0.1"


# ── discovery / liveness ─────────────────────────────────────────────────────
def _read_server_info() -> dict | None:
    """The daemon's ``run/server.json`` (pid, port, ...), or None if absent/unreadable."""
    try:
        return json.loads(server_info_path().read_text())
    except (OSError, ValueError):
        return None


def _write_server_info(port: int, db: Path, server_pid: int | None, *, starting: bool = False) -> None:
    """Publish the rendezvous. Written to a temp file and renamed over, so a reader sees the whole
    old record or the whole new one, never a half-written file (the daemon rewrites it as it starts)."""
    run_dir().mkdir(parents=True, exist_ok=True)
    path = server_info_path()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(
            {
                "pid": os.getpid(),  # the `serve` daemon
                "server_pid": server_pid,  # the bundled redis-server it manages (None until known)
                "port": port,
                "db": str(db),
                "started": time.time(),
                "starting": starting,  # True until the server answers: not usable yet (#1006)
            }
        )
    )
    os.replace(tmp, path)


def _spawned_redis_pid(db: Path, since: float) -> int | None:
    """The pid of the redis-server falkordb-lite spawned for `db` at or after `since`, read while
    the server is still loading (before `open_embedded` returns, so before the client object -- and
    its `.pid` -- exists). redislite records each server it starts in a settings file beside the
    store (`<db>.settings`, JSON naming the server's pidfile), written as soon as the server's socket
    is up and before the long wait for the store to load. A file older than `since` is a previous
    server's and is ignored. None when not (yet) known."""
    registry = db.with_name(db.name + ".settings")
    try:
        if registry.stat().st_mtime < since:
            return None
        pid = int(Path(json.loads(registry.read_text())["pidfile"]).read_text().strip())
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pid if _pid_alive(pid) else None


def _clear_server_info() -> None:
    with contextlib.suppress(OSError):
        server_info_path().unlink()


def _clear_server_info_if_owned(pid: int | None) -> None:
    """Drop the record only if it still names daemon `pid`: one published meanwhile by a
    replacement daemon must survive, or `auryn stop` could no longer find that daemon."""
    info = _read_server_info()
    if info and info.get("pid") == pid:
        _clear_server_info()


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else -- treat as alive
    return True


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(_CONNECT_TIMEOUT_S)
        return s.connect_ex((_LOOPBACK, port)) == 0


def _live(info: dict | None) -> bool:
    """A recorded daemon is usable only if its pid is alive, it has finished starting, *and*
    its port accepts a connection -- guards against a stale or provisional file."""
    return (
        bool(info)
        and not info.get("starting")
        and _pid_alive(info.get("pid"))
        and _port_open(int(info["port"]))
    )


def _await_starting_daemon(info: dict | None) -> dict | None:
    """Wait out a daemon that is still starting (its store loading) instead of taking it for an
    orphan: a foreground `auryn serve`, or one whose spawning caller died, holds no startup lock.
    Returns the latest record -- live once it is up, or whatever is left once that start is over
    (its daemon or redis-server died, or it ran past the startup timeout)."""
    deadline = time.time() + _STARTUP_TIMEOUT_S
    while (
        info
        and info.get("starting")
        and _pid_alive(info.get("pid"))
        and (not info.get("server_pid") or _pid_alive(info["server_pid"]))
        and time.time() < deadline
    ):
        time.sleep(0.1)
        info = _read_server_info()
        if _live(info):
            break
    return info


def _free_port() -> int:
    """A currently-free loopback TCP port. A tiny TOCTOU window exists between here and the
    daemon binding it; on the rare collision the daemon exits early and the caller retries."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((_LOOPBACK, 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _startup_lock():
    """Serialize cold-starts so two callers racing on a down server don't both spawn a daemon."""
    run_dir().mkdir(parents=True, exist_ok=True)
    with open(server_lock_path(), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ── public API ───────────────────────────────────────────────────────────────
def ensure_server(backend: Backend | None = None) -> FalkorDBConfig:
    """Return a FalkorDBConfig ready to :func:`connect_client`. ``remote`` returns the
    configured connection unchanged (nothing to start). ``local`` returns the running
    daemon's loopback connection, cold-starting the daemon under a lock if it isn't up."""
    backend = backend or load_backend()
    if backend.mode == "remote":
        return FalkorDBConfig(
            host=backend.host or "localhost",
            port=backend.port or 6379,
            username=backend.username,
            password=backend.password,
            ssl=backend.ssl,
        )

    if not local_backend_supported():  # no falkordb-lite here (Windows, x86_64 macOS, old glibc)
        raise RuntimeError(local_unsupported_message())

    info = _read_server_info()
    if _live(info):
        return FalkorDBConfig(host=_LOOPBACK, port=int(info["port"]))
    with _startup_lock():
        info = _read_server_info()  # re-check: another caller may have just started it
        info = _await_starting_daemon(info)  # a daemon still loading its store is not an orphan
        if _live(info):
            return FalkorDBConfig(host=_LOOPBACK, port=int(info["port"]))
        _reap_orphaned_server(info)  # a redis-server left by a prior unclean shutdown, if any
        info = _start_daemon()
    return FalkorDBConfig(host=_LOOPBACK, port=int(info["port"]))


def stop_background_daemons() -> list[tuple[str, bool]]:
    """Stop the background deepen and embed daemons; `auryn stop` and `uninstall` call this BEFORE
    `stop_server()`. Both reconnect through `ensure_server()`, so one left running would start the
    local FalkorDB again for its next queued request. Deepen goes first: a deep pass re-runs the
    ingest, which queues an embed request.

    Returns `(name, exited)` for each daemon that was running. `exited` is False for one still
    finishing its current request after the stop wait: it has its stop flag, so once the server is
    gone that request fails, is re-queued, and the daemon exits without taking another."""
    from auryn.core.deepen import daemon as deepen_daemon
    from auryn.core.embeddings import daemon as embed_daemon

    stopped = []
    for name, mod, stop in (
        ("deepen", deepen_daemon, "stop_deepen_daemon"),
        ("embed", embed_daemon, "stop_embed_daemon"),
    ):
        if getattr(mod, stop)():
            stopped.append((name, not mod.is_daemon_running()))
    return stopped


def stop_server() -> bool:
    """Stop the local daemon and its bundled redis-server if running, and clear the rendezvous
    file. Returns False if nothing was running. No-op for a remote backend.

    Kills BOTH tracked pids -- the `serve` daemon and the redis-server it manages -- directly,
    SIGTERM first (redis saves its RDB on SIGTERM), SIGKILL only as a fallback. redislite runs
    the server outside the daemon's process group and its atexit cleanup can't be relied on for
    a signalled process, so a group-kill or atexit would leak the server; the tracked pid is
    authoritative. Waits until both are gone and the port is released before returning."""
    info = _read_server_info()
    if not info:
        return False
    pids = [p for p in (info.get("pid"), info.get("server_pid")) if p]
    port = info.get("port")
    if not any(_pid_alive(p) for p in pids):
        _clear_server_info()
        return False
    _signal_pids(pids, signal.SIGTERM)
    if not _await_all_gone(pids, port, timeout=5.0):
        _signal_pids(pids, signal.SIGKILL)  # last resort
        _await_all_gone(pids, port, timeout=2.0)
    _clear_server_info()
    return True


def _signal_pids(pids: list[int], sig: int) -> None:
    for pid in pids:
        if _pid_alive(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)


def _await_all_gone(pids: list[int], port: int | None, timeout: float) -> bool:
    """True once every pid is gone *and* the port is released (redis-server can outlive its
    SIGTERM briefly while it saves and closes the listening socket)."""
    deadline = time.time() + timeout
    while True:
        gone = not any(_pid_alive(p) for p in pids) and (not port or not _port_open(int(port)))
        if gone or time.time() >= deadline:
            return gone
        time.sleep(0.1)


def run_server(port: int | None = None, db_path: str | None = None) -> None:
    """The daemon body (``auryn serve``): start the bundled falkordb-lite server on a
    (random, loopback-only) port, publish the rendezvous file, and block until terminated.
    Normally spawned detached by :func:`ensure_server`; runnable directly to inspect/debug."""
    if not local_backend_supported():  # no falkordb-lite here (Windows, x86_64 macOS, old glibc)
        raise RuntimeError(local_unsupported_message())
    existing = _read_server_info()
    if _live(existing):  # never overwrite (and, on a failed start, drop) a running daemon's record
        raise RuntimeError(
            f"a local FalkorDB daemon is already running (pid {existing['pid']}, port "
            f"{existing['port']}); run `auryn stop` first"
        )
    port = port or _free_port()
    db = Path(db_path) if db_path else store_db_path()
    db.parent.mkdir(parents=True, exist_ok=True)

    # Publish a provisional record BEFORE blocking in open_embedded (which waits out the store's
    # load), then add the redis-server's pid as soon as redislite has spawned it: a parent that times
    # out (_start_daemon), or `auryn stop`, can then terminate both processes instead of leaving them
    # running unrecorded (#1006). `starting` keeps everyone from connecting until the server answers.
    _write_server_info(port, db, None, starting=True)
    spawned_after = time.time() - 1.0  # mtime granularity: a settings file from this start is never older
    ready = threading.Event()
    server_gone = threading.Event()  # set once the redis-server died under the running daemon
    publish_lock = threading.Lock()

    def _publish_redis_pid() -> None:
        while not ready.wait(0.1):
            pid = _spawned_redis_pid(db, spawned_after)
            if pid:
                with publish_lock:
                    if not ready.is_set():
                        _write_server_info(port, db, pid, starting=True)
                return

    publisher = threading.Thread(target=_publish_redis_pid, name="auryn-serve-pid", daemon=True)
    publisher.start()

    # falkordb-lite is the optional `embedded` extra; open_embedded auto-installs it on demand
    # (opt-out), same policy as the live-DB drivers -- a remote-only machine never needs it.
    from auryn.core.graph_client import open_embedded

    server_pid: int | None = None
    try:
        server = open_embedded(str(db), serverconfig={"port": str(port), "bind": _LOOPBACK})
        server.list_graphs()  # force the round-trip that confirms the server is actually up
        server_pid = (getattr(getattr(server, "connection", None), "pid", None)  # the redis-server pid
                      or _spawned_redis_pid(db, spawned_after))
        with publish_lock:
            ready.set()
            _write_server_info(port, db, server_pid)
        logger.info("local FalkorDB (falkordb-lite) listening on %s:%s  db=%s", _LOOPBACK, port, db)

        # Block until asked to stop. sigwait (with the signals masked) is race-free -- unlike a
        # handler + signal.pause(), a SIGTERM that arrives "between" checks can't be missed.
        stop_signals = {signal.SIGTERM, signal.SIGINT}
        publisher.join(1.0)  # ready is set: it exits within one poll; no unmasked thread outlives the mask
        signal.pthread_sigmask(signal.SIG_BLOCK, stop_signals)
        # A daemon whose server died has nothing left to serve: it stops too, clearing its record,
        # and the next caller cold-starts a fresh one (#1206). Started after the mask, so it
        # inherits it and the SIGTERM it sends reaches only the sigwait below.
        threading.Thread(
            target=_stop_when_server_dies, args=(server_pid, port, server_gone), name="auryn-serve-watch", daemon=True
        ).start()
        signal.sigwait(list(stop_signals))
        if server_gone.is_set():
            logger.error("local FalkorDB server (pid %s) exited; the daemon stops too", server_pid)
            raise SystemExit(1)
    finally:
        with publish_lock:  # a publisher mid-write finishes before the record is cleared
            ready.set()
        # Explicitly stop the bundled redis-server (SIGTERM -> it saves its RDB, then exits).
        # redislite runs it outside our process group and its atexit doesn't reliably fire for
        # a signalled daemon, so killing the tracked pid -- not atexit or a group kill -- is what
        # actually prevents an orphaned server.
        target = server_pid or _spawned_redis_pid(db, spawned_after)
        if target and not server_gone.is_set():
            with contextlib.suppress(ProcessLookupError):
                os.kill(target, signal.SIGTERM)
        _clear_server_info_if_owned(os.getpid())


# ── internals ────────────────────────────────────────────────────────────────
_SERVER_POLL_S = 1.0


def _port_refused(port: int) -> bool:
    """Nothing listens on `port` any more (a refused connect, not a slow one)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(_CONNECT_TIMEOUT_S)
        return s.connect_ex((_LOOPBACK, port)) == errno.ECONNREFUSED


def _stop_when_server_dies(server_pid: int | None, port: int, gone: threading.Event) -> None:
    """Wake the daemon's sigwait (a SIGTERM to itself) once its redis-server is gone: its pid has
    exited, or its port refuses connections on two polls in a row (a server that exited under an
    init that never reaps it stays a zombie, whose pid still answers)."""
    refused = 0
    while server_pid and _pid_alive(server_pid) and refused < 2:
        time.sleep(_SERVER_POLL_S)
        refused = refused + 1 if _port_refused(port) else 0
    if not server_pid:
        return
    gone.set()
    os.kill(os.getpid(), signal.SIGTERM)


def _reap_orphaned_server(info: dict | None) -> None:
    """Kill a bundled redis-server orphaned by a daemon that died WITHOUT running its shutdown
    (crash / SIGKILL / reboot). redislite runs the server outside the daemon's process group, so
    an unclean death leaves it listening on the recorded port while the rendezvous goes stale --
    and the next cold-start would otherwise spawn a *second* server, letting instances pile up
    over a machine's lifetime. Called under the startup lock, only once the recorded daemon is
    known NOT live, just before spawning a replacement -- so there is always at most one server.

    Guarded by the recorded port still being open: a bare live pid is not enough to act on (the
    OS may have recycled it for an unrelated process), but something still listening on the exact
    recorded loopback port is confidently our leaked server, so it is safe to signal."""
    if not info:
        return
    server_pid = info.get("server_pid")
    port = info.get("port")
    if not (port and _port_open(int(port)) and _pid_alive(server_pid)):
        return  # nothing listening on the recorded port -> no orphan to reap
    logger.warning(
        "reaping orphaned local FalkorDB server (pid=%s, port=%s) left by a prior unclean shutdown",
        server_pid, port,
    )
    _signal_pids([server_pid], signal.SIGTERM)  # SIGTERM -> redis saves its RDB, then exits
    if not _await_all_gone([server_pid], port, timeout=5.0):
        _signal_pids([server_pid], signal.SIGKILL)  # last resort
        _await_all_gone([server_pid], port, timeout=2.0)
    _clear_server_info_if_owned(info.get("pid"))


def _cleanup_timed_out_daemon(proc: subprocess.Popen) -> None:
    """Terminate a spawned ``auryn serve`` daemon that did not come up in time, and the
    redis-server it had spawned (the pid its provisional record names), and drop that record (#1006).
    The redis-server must be signalled itself: a daemon killed while still starting never reaches
    the shutdown that would stop it."""
    info = _read_server_info()
    own = info if info and info.get("pid") == proc.pid else None
    pids = [proc.pid] + ([own["server_pid"]] if own and own.get("server_pid") else [])
    port = own.get("port") if own else None
    _signal_pids(pids, signal.SIGTERM)
    if not _await_all_gone(pids, port, timeout=5.0):
        _signal_pids(pids, signal.SIGKILL)  # last resort
        _await_all_gone(pids, port, timeout=2.0)
    _clear_server_info_if_owned(proc.pid)  # re-read: a replacement may have published meanwhile


def _start_daemon() -> dict:
    """Spawn ``auryn serve`` fully detached (its own session; stdio -> serve.log so it
    never touches a caller's stdin/stdout) and wait until it publishes a live rendezvous."""
    run_dir().mkdir(parents=True, exist_ok=True)
    log = open(serve_log_path(), "ab")  # noqa: SIM115 -- handed to the child; closed on our exit
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "auryn", "serve"],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,  # detach: survives this process, own process group
        close_fds=True,
        cwd=str(home_dir()),
    )
    deadline = time.time() + _STARTUP_TIMEOUT_S
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"local FalkorDB daemon exited early (code {proc.returncode}); see {serve_log_path()}"
            )
        info = _read_server_info()
        if info and info.get("pid") == proc.pid and not info.get("starting") and _port_open(int(info["port"])):
            return info
        time.sleep(0.1)
    _cleanup_timed_out_daemon(proc)
    raise RuntimeError(f"timed out starting local FalkorDB; see {serve_log_path()}")
