"""Stop an embedded FalkorDB server when the process that started it goes away (#1206).

falkordb-lite (redislite) starts a daemonized ``redis-server`` that is never its owner's child, and
stops it only from the owner's ``atexit`` or the client's ``__del__``. An owner that dies uncleanly
(SIGKILL, a crash, a timed-out test, a closed terminal) runs neither, so the server lived on with
parent pid 1, and such servers piled up.

:func:`watch` starts this file as a tiny watchdog process beside the server, before the server
starts. Its stdin is the read end of a pipe whose write end only the owner holds. Once the server
answers, the owner writes one line naming it (``SOCKET<TAB>PIDFILE``) and keeps the pipe open for as
long as it uses the server. The pipe reaches EOF when the owner exits for any reason, SIGKILL
included, or drops the client. The watchdog then stops the server the way redislite's own clean
shutdown does: ``SHUTDOWN SAVE NOW FORCE`` (the RDB is saved), then SIGTERM, then SIGKILL as
fallbacks. It also acts once the owner's pid is gone though a forked child of the owner still holds
the pipe, and exits quietly once the server is gone (stopped by its owner, or killed), so a
long-lived owner that starts many servers does not collect idle watchdogs. It detaches from the owner
(a double fork) so it never lingers as the owner's zombie.

A server already stopped by a clean shutdown has removed its socket, so the watchdog then does
nothing. An owner killed while its server was still loading the store never wrote the line: the
watchdog then reads the server from redislite's settings file beside the store, if that file was
written by this start. An empty line means the owner did not start a server (redislite attached to
one already running) and there is nothing to watch.

The watchdog uses only the standard library and is run with ``-I -S``, so it starts in a few
milliseconds and imports nothing of Auryn. POSIX only, like the embedded backend itself.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time

# How long the server may take to save and exit after SHUTDOWN (or a SIGTERM its owner sent just
# before dying) before it is signalled. Saving a large store takes seconds; a server still loading
# one answers only once that load is done. A signal never cuts a save short before then.
_SHUTDOWN_WAIT_S = 120.0
_TERM_WAIT_S = 10.0
_SHUTDOWN = b"*4\r\n$8\r\nSHUTDOWN\r\n$4\r\nSAVE\r\n$3\r\nNOW\r\n$5\r\nFORCE\r\n"


# ── owner side ───────────────────────────────────────────────────────────────
def watch(db_path: str | None) -> subprocess.Popen | None:
    """Start a watchdog for the embedded server about to be started on `db_path` (None: a throwaway
    store). Call it BEFORE starting the server, then :func:`arm` once it answers. Returns None
    where it cannot run (no POSIX pipes); the server then lives as before."""
    if os.name != "posix":
        return None
    registry = f"{db_path}.settings" if db_path else ""
    try:
        return subprocess.Popen(
            [sys.executable, "-I", "-S", __file__, str(os.getpid()), registry, repr(time.time() - 1.0)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # a Ctrl-C or hang-up meant for the owner leaves it running
            close_fds=True,
        )
    except OSError:
        return None


def arm(proc: subprocess.Popen | None, connection) -> None:
    """Tell the watchdog which server to stop, and tie the pipe to `connection` (redislite's
    client), which lives as long as the server does. A connection that attached to a server
    someone else started is not ours to stop: the watchdog is let go."""
    if proc is None:
        return
    started = bool(getattr(connection, "redis_dir", None))  # redislite sets it only when it starts one
    line = f"{connection.socket_file}\t{connection.pidfile}\n" if started else "\n"
    try:
        proc.stdin.write(line.encode())
        proc.stdin.flush()
    except (OSError, ValueError):
        started = False
    _reap(proc)
    if started:
        connection._auryn_watchdog = proc.stdin
    else:
        release(proc)


def release(proc: subprocess.Popen | None) -> None:
    """Close the owner's end of the pipe now: the watchdog acts on what it was told (or, told
    nothing, on the settings file of a server that failed to answer) and exits."""
    if proc is None:
        return
    try:
        proc.stdin.close()
    except OSError:
        pass
    _reap(proc)


def _reap(proc: subprocess.Popen) -> None:
    """Collect the launcher: it forks the watchdog off and exits at once, so this never waits long."""
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass


# ── watchdog side ────────────────────────────────────────────────────────────
def _await_owner(owner: int) -> bytes | None:
    """Block until the owner is gone and return what it wrote, or None once the server it named is
    gone first (nothing left to do)."""
    fd = sys.stdin.fileno()
    data = b""
    while True:
        ready, _, _ = select.select([fd], [], [], 1.0)
        if ready:
            chunk = os.read(fd, 4096)
            if not chunk:
                return data
            data += chunk
        if not _alive(owner):
            return data
        if b"\n" in data:
            sock = data.split(b"\n", 1)[0].partition(b"\t")[0]
            if not sock or not os.path.exists(sock):
                return None


def _target(data: bytes, registry: str, since: float) -> tuple[str, str] | None:
    if b"\n" in data:
        line = data.split(b"\n", 1)[0].decode()
        if not line:
            return None
        sock, _, pidfile = line.partition("\t")
        return sock, pidfile
    try:  # the owner died before the server answered: this start's settings file names it
        if not registry or os.stat(registry).st_mtime < since:
            return None
        with open(registry) as fh:
            settings = json.load(fh)
        return settings["unixsocket"], settings["pidfile"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _await_exit(pid: int | None, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while _alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _stop(sock: str, pidfile: str) -> None:
    if not sock or not os.path.exists(sock):
        return  # stopped cleanly already: a server removes its socket on shutdown
    try:
        with open(pidfile) as fh:
            pid: int | None = int(fh.read().strip())
    except (OSError, ValueError):
        pid = None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(_SHUTDOWN_WAIT_S)
            s.connect(sock)
            s.sendall(_SHUTDOWN)
            s.recv(1)  # the server closes the connection as it exits (or replies with an error)
    except OSError:
        pass
    if pid and not _await_exit(pid, _SHUTDOWN_WAIT_S):
        for sig, wait in ((signal.SIGTERM, _TERM_WAIT_S), (signal.SIGKILL, 2.0)):
            try:
                os.kill(pid, sig)
            except OSError:
                break
            if _await_exit(pid, wait):
                break
    # redislite's own cleanup removes the temp dir holding the socket, pidfile and config.
    rundir = os.path.dirname(pidfile)
    if (pid and not _alive(pid) and os.path.basename(pidfile) == "redis.pid"
            and os.path.isfile(os.path.join(rundir, "redis.config"))):
        shutil.rmtree(rundir, ignore_errors=True)


def main(argv: list[str]) -> int:
    owner, registry, since = int(argv[1]), argv[2], float(argv[3])
    if os.fork():  # the launcher exits at once; the watchdog is nobody's zombie
        os._exit(0)
    for sig in (signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    data = _await_owner(owner)
    target = None if data is None else _target(data, registry, since)
    if target:
        _stop(*target)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
