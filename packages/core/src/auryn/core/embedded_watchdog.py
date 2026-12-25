"""Stop an embedded FalkorDB server when the process that started it goes away (#1206).

falkordb-lite (redislite) starts a daemonized ``redis-server`` that is never its owner's child, and
stops it only from the owner's ``atexit`` or the client's ``__del__``. An owner that dies uncleanly
(SIGKILL, a crash, a timed-out test, a closed terminal) runs neither, so the server lived on with
parent pid 1, and such servers piled up.

:func:`watch` starts this file as a tiny watchdog process beside the server, before the server
starts. Its stdin is the read end of a pipe whose write end only the owner holds. Once the server
answers, the owner writes one line naming it (``SOCKET<TAB>PIDFILE<TAB>PID``) and keeps the pipe
open for as long as it uses the server (closing it on a later arm once the server is gone, #1212). The pipe reaches EOF when the owner exits for any reason,
SIGKILL included. The watchdog then stops the server the way redislite's own clean shutdown does:
``SHUTDOWN SAVE NOW FORCE`` (the RDB is saved), with SIGTERM, then SIGKILL, as fallbacks sent only to
a process whose command line is still the server's. It also acts once the owner's pid is gone though a forked
child of the owner still holds the pipe, and exits quietly once the server is gone (stopped by its
owner, or killed), so a long-lived owner that starts many servers does not collect idle watchdogs.
It detaches from the owner (a double fork) so it never lingers as the owner's zombie.

A server already stopped by a clean shutdown has removed its socket, so the watchdog then does
nothing. An owner killed while its server was starting (a long store load) never wrote the line:
the watchdog then reads the server from redislite's settings file beside the store, but only if
that file is not the one that was there before this start (another owner's server). An empty line
means the owner did not start a server (redislite attached to one already running): nothing to watch.

A throwaway store (no path) is put in a temp dir made here, so its settings file is known before the
start too; the watchdog removes that dir once the server is gone.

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
import threading
import time

# How long the server may take to save and exit after SHUTDOWN (or a SIGTERM its owner sent just
# before dying) before it is signalled. Saving a large store takes seconds; a server still loading
# one answers only once that load is done. A signal never cuts a save short before then.
_SHUTDOWN_WAIT_S = 120.0
_TERM_WAIT_S = 10.0
_SHUTDOWN = b"*4\r\n$8\r\nSHUTDOWN\r\n$4\r\nSAVE\r\n$3\r\nNOW\r\n$5\r\nFORCE\r\n"

# The owner's open pipe ends, one per server armed and not yet seen gone: (server pid, pidfile, the
# server's start time, pipe). redislite's atexit callback keeps every connection (and so a pipe tied
# to it) until exit, so the pipes are closed here instead, on the next arm, once their server is gone
# (#1212). The start time tells the server from a later process given its pid (a command line would
# not: a server can retitle itself).
_ARMED: list[tuple[int, str, str, object]] = []
_ARMED_LOCK = threading.Lock()
# Most time one arm spends checking earlier servers; those not checked in time are kept until the next.
_PRUNE_BUDGET_S = 2.0


def _reset_after_fork() -> None:
    """A forked child gets a fresh lock (one a thread held at the fork would never be released) and
    no pipes: they are its parent's, and stay open in the parent whatever the child does."""
    global _ARMED_LOCK
    _ARMED_LOCK = threading.Lock()
    _ARMED.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


# ── owner side ───────────────────────────────────────────────────────────────
def _identity(path: str) -> str:
    """What tells one version of a file from another: inode, mtime and size ("" if absent)."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"


def watch(db_path: str, throwaway_dir: str = "") -> subprocess.Popen | None:
    """Start a watchdog for the embedded server about to be started on `db_path`. Call it BEFORE
    starting the server, then :func:`arm` once it answers. `throwaway_dir` is removed once the server
    is gone. Returns None where it cannot run (no POSIX pipes); the server then lives as before."""
    if os.name != "posix":
        return None
    registry = f"{db_path}.settings"
    try:
        return subprocess.Popen(
            [sys.executable, "-I", "-S", __file__, str(os.getpid()), registry, _identity(registry), throwaway_dir],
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
    pid, pidfile = (connection.pid or 0, connection.pidfile or "") if started else (0, "")  # pid: read once
    line = f"{connection.socket_file}\t{pidfile}\t{pid}\n" if started else "\n"
    try:
        proc.stdin.write(line.encode())
        proc.stdin.flush()
    except (OSError, ValueError):
        started = False
    _reap(proc)
    _prune()
    if started:
        connection._auryn_watchdog = proc.stdin
        process = _process(pid) if pid else None
        with _ARMED_LOCK:
            _ARMED.append((pid, pidfile, process[1] if process else "", proc.stdin))
    else:
        release(proc)


def _prune() -> None:
    """Close the pipes of servers that are gone, so a long-lived owner holds one per live server.
    Closing the pipe of a live server would stop it (EOF tells its watchdog the owner died), so a
    pipe is closed only once its server's pid is known and that server has exited: no such process,
    a zombie nobody reaped (as under an init that does not reap), or a process started at another
    time (its pid given to a later process). One whose state cannot be told is kept. The checks run
    outside the lock, within _PRUNE_BUDGET_S; entries checked go to the back, so the next arm starts
    with those this one did not reach."""
    with _ARMED_LOCK:
        entries = list(_ARMED)
    deadline = time.monotonic() + _PRUNE_BUDGET_S
    checked, gone = [], []
    for entry in entries:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        pid, pidfile, started, _pipe = entry
        checked.append(entry)
        if _server_exited(pid or _read_pid(pidfile), started, left):
            gone.append(entry)
    with _ARMED_LOCK:
        done = {id(entry) for entry in checked}
        dropped = {id(entry) for entry in gone}
        _ARMED[:] = ([entry for entry in _ARMED if id(entry) not in done]
                     + [entry for entry in checked if id(entry) not in dropped])
    for *_, pipe in gone:
        try:
            pipe.close()
        except OSError:
            pass


def _server_exited(pid: int, started: str, timeout: float = 2.0) -> bool:
    if not pid:
        return False
    process = _process(pid, timeout)
    if process is None:
        return True
    state, now = process
    return state.startswith("Z") or bool(started and now and now != started)


def release(proc: subprocess.Popen | None) -> None:
    """Close the owner's end of the pipe now: the watchdog acts on what it was told (or, told
    nothing, on this start's settings file, for a server that started but never answered)."""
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
def _parse(line: bytes) -> tuple[str, str, int] | None:
    sock, _, rest = line.decode().partition("\t")
    pidfile, _, pid = rest.partition("\t")
    if not sock:
        return None
    try:
        return sock, pidfile, int(pid or 0)
    except ValueError:
        return sock, pidfile, 0


def _await_owner(owner: int) -> tuple[bytes, str] | None:
    """Block until the owner is gone and return what it wrote, with the named server's command line
    as read when it was named; or None once that server is gone first (nothing left to do)."""
    fd = sys.stdin.fileno()
    data, command = b"", ""
    while True:
        ready, _, _ = select.select([fd], [], [], 1.0)
        if ready:
            chunk = os.read(fd, 4096)
            if not chunk:
                return data, command
            data += chunk
        if not _alive(owner):
            return data, command
        if b"\n" in data:
            named = _parse(data.split(b"\n", 1)[0])
            if named and named[2] and not command:
                command = _command(named[2])
            # a killed server leaves its socket file behind, but not its process
            if not named or not os.path.exists(named[0]) or (named[2] and not _alive(named[2])):
                return None


def _target(data: bytes, registry: str, before: str) -> tuple[str, str, int] | None:
    if b"\n" in data:
        return _parse(data.split(b"\n", 1)[0])
    # The owner died before the server answered: this start's settings file names it. One that was
    # there before the start is another server's, maybe another owner's: never acted on.
    if not registry or _identity(registry) in ("", before):
        return None
    try:
        with open(registry) as fh:
            settings = json.load(fh)
        return settings["unixsocket"], settings["pidfile"], 0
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


def _process(pid: int, timeout: float = 2.0) -> tuple[str, str] | None:
    """`pid`'s state (``Z`` for a zombie, which still answers kill 0) and start time, fixed for the
    process's lifetime; None if there is no such process, ``("", "")`` if they cannot be read."""
    if not _alive(pid):
        return None
    try:  # Linux: "pid (comm) STATE ... STARTTIME ...", start time the 22nd field (in clock ticks)
        with open(f"/proc/{pid}/stat") as fh:
            fields = fh.read().rpartition(")")[2].split()
        return fields[0], fields[19]
    except (OSError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=max(timeout, 0.1)).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "", ""
    state, _, started = out.partition(" ")
    return state, " ".join(started.split())


def _command(pid: int) -> str:
    """`pid`'s command line ("" if gone or unreadable): stable for a process's lifetime, so it tells
    the server from a later process given the same pid."""
    if not pid:
        return ""
    try:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _await_exit(pid: int | None, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while _alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _read_pid(pidfile: str) -> int:
    try:
        with open(pidfile) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return 0


def _stop(sock: str, pidfile: str, pid: int, command: str = "") -> int:
    """Stop the server; return its pid (0 if unknown). `command` is its command line as read when it
    was named: a fallback signal goes only to a process that still has it."""
    if not os.path.exists(sock):
        return 0  # stopped cleanly already: a server removes its socket on shutdown
    if not command:  # not read while watching (named by the settings file only, or the owner died
        pid = pid or _read_pid(pidfile)  # at once): read now, while the server is up
        command = _command(pid)
        if "redis-server" not in command:
            command = ""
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
            if not command or _command(pid) != command:
                break
            try:
                os.kill(pid, sig)
            except OSError:
                break
            if _await_exit(pid, wait):
                break
    return pid


def _tidy(pidfile: str, pid: int, throwaway_dir: str) -> None:
    """Remove what redislite's own cleanup would have: its temp dir (socket, pidfile, config), and the
    throwaway store's dir, once the server is gone."""
    process = _process(pid) if pid else None
    if process is not None and not process[0].startswith("Z"):
        return  # still running (a zombie nobody reaps has exited)
    rundir = os.path.dirname(pidfile)
    if os.path.basename(pidfile) == "redis.pid" and os.path.isfile(os.path.join(rundir, "redis.config")):
        shutil.rmtree(rundir, ignore_errors=True)
    if throwaway_dir:
        shutil.rmtree(throwaway_dir, ignore_errors=True)


def main(argv: list[str]) -> int:
    owner, registry, before, throwaway_dir = int(argv[1]), argv[2], argv[3], argv[4]
    if os.fork():  # the launcher exits at once; the watchdog is nobody's zombie
        os._exit(0)
    for sig in (signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    owned = _await_owner(owner)
    target = None if owned is None else _target(owned[0], registry, before)
    if target:
        sock, pidfile, pid = target
        _tidy(pidfile, _stop(sock, pidfile, pid, owned[1]), throwaway_dir)
    elif throwaway_dir:  # the server is gone, or never started: only its store's dir may be left
        shutil.rmtree(throwaway_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
