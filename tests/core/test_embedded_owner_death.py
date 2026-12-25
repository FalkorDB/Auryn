"""An embedded FalkorDB server dies with the process that started it, however that process ends
(#1206): SIGKILL runs no atexit, and redislite's server is never its owner's child, so before the
watchdog such servers lived on with parent pid 1 and piled up. A `serve` daemon whose server died
stops too, and a clean shutdown still saves.

Skipped where the embedded backend does not exist (native Windows, Intel macOS).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

import pytest

pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")

from auryn.core import server_manager as sm
from auryn.core.app_config import Backend

_GONE_WITHIN_S = 10.0

# An owner: starts an embedded server through one of core's seams, writes a node, prints the
# server's pid, then waits to be killed (or exits cleanly when asked to).
_OWNER = r"""
import sys, time
from auryn.core import embedded_watchdog
from auryn.core.graph_client import FalkorDBConfig, connect_client, open_embedded
seam, db, then = sys.argv[1], sys.argv[2] or None, sys.argv[3]
if then == "unarmed":  # as if killed between the server's start and arm()
    kept = []  # the pipe stays open, as the owner's would until it died
    embedded_watchdog.arm = lambda proc, connection: kept.append(proc)
if seam == "open_embedded":
    client = open_embedded(db)
else:
    client = connect_client(FalkorDBConfig(embedded=True, db_path=db))
client.select_graph("g").query("CREATE (:Kept {v: 1})")
print(client.connection.pid, flush=True)
if then != "exit":
    time.sleep(600)
"""


def _alive(pid: int | None) -> bool:
    return sm._pid_alive(pid)


def _reap(pid: int) -> None:
    """Collect `pid` if it is this process's child (the daemon `ensure_server` spawned is), so an
    exited one is not taken for alive as a zombie."""
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)


def _await_gone(pid: int, timeout: float = _GONE_WITHIN_S) -> bool:
    deadline = time.monotonic() + timeout
    while _reap(pid) or _alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _kill(pid: int | None) -> None:
    if pid and _alive(pid):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        _await_gone(pid, 2.0)


def _start_owner(seam: str, db: str, then: str = "wait") -> tuple[subprocess.Popen, int]:
    owner = subprocess.Popen(
        [sys.executable, "-c", _OWNER, seam, db, then],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "AURYN_AUTO_INSTALL": "0"},
    )
    line = owner.stdout.readline()
    if not line.strip():
        owner.kill()
        pytest.fail(f"the owner did not start a server: {owner.stderr.read()}")
    return owner, int(line)


def _count(db: str) -> int:
    from auryn.core.graph_client import open_embedded

    client = open_embedded(db)
    try:
        return client.select_graph("g").ro_query("MATCH (n:Kept) RETURN count(n)").result_set[0][0]
    finally:
        client.connection.shutdown(nosave=True)


@pytest.mark.parametrize("seam", ["open_embedded", "connect_client"])
def test_a_killed_owners_server_stops_and_keeps_its_data(tmp_path, seam):
    """The seam test fixtures, benchmarks and coverage runs start their servers through. The
    watchdog stops the server with a save, so a write the owner made is kept."""
    db = str(tmp_path / "g.db")
    owner, server = _start_owner(seam, db)
    try:
        owner.send_signal(signal.SIGKILL)
        owner.wait(10)
        assert _await_gone(server), "the embedded server outlived its SIGKILLed owner"
        assert _count(db) == 1
    finally:
        _kill(owner.pid)
        _kill(server)


@pytest.mark.parametrize("then", ["wait", "unarmed"])
def test_a_killed_owners_throwaway_server_stops(tmp_path, then):
    owner, server = _start_owner("open_embedded", "", then)
    try:
        owner.send_signal(signal.SIGKILL)
        owner.wait(10)
        assert _await_gone(server), "the embedded server outlived its SIGKILLed owner"
    finally:
        _kill(owner.pid)
        _kill(server)


def test_a_clean_exit_still_saves(tmp_path):
    db = str(tmp_path / "g.db")
    owner, server = _start_owner("open_embedded", db, then="exit")
    try:
        assert owner.wait(30) == 0
        assert _await_gone(server)
        assert _count(db) == 1
    finally:
        _kill(owner.pid)
        _kill(server)


def _open_fds() -> int:
    return len(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))


def test_a_long_lived_owner_holds_one_pipe_per_live_server(tmp_path):
    """redislite's atexit keeps every connection until exit, so a pipe tied only to it stayed open
    for each server ever started (#1212). Pipes of stopped servers are now closed on the next start,
    and a live server's pipe never is: closing it would make its watchdog stop it."""
    from auryn.core.graph_client import open_embedded

    def start_and_stop(name: str) -> None:
        client = open_embedded(str(tmp_path / name))
        pid = client.connection.pid
        client.connection.shutdown(nosave=True)
        client.connection.connection_pool.disconnect()
        assert _await_gone(pid)

    live = open_embedded(str(tmp_path / "live.db"))
    live_pid = live.connection.pid
    try:
        live_pipe = live.connection._auryn_watchdog
        start_and_stop("warm.db")  # first start: imports, lazily opened files
        before = _open_fds()
        for i in range(4):
            start_and_stop(f"s{i}.db")
        assert _open_fds() - before <= 1, "the owner kept a pipe per stopped server"
        assert not live_pipe.closed
        time.sleep(1.5)  # a watchdog that saw EOF would be stopping the server by now
        assert _alive(live_pid)
        assert live.select_graph("g").query("RETURN 1").result_set == [[1]]
    finally:
        with contextlib.suppress(Exception):
            live.connection.shutdown(nosave=True)
        _kill(live_pid)


def test_pruning_closes_the_pipes_of_exited_servers_only(monkeypatch):
    """An exited server's pipe is closed even while it is a zombie nobody reaped (kill 0 still
    finds it, as under an init that does not reap), or once its pid is a process started later; a
    running server's never is, nor one whose pid is unknown. Entries checked go to the back."""
    from auryn.core import embedded_watchdog as w

    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    zombie = subprocess.Popen([sys.executable, "-c", "pass"])
    deadline = time.monotonic() + 10
    while (w._process(zombie.pid) or ("Z",))[0][:1] != "Z" and time.monotonic() < deadline:
        time.sleep(0.05)  # it exits, but is not reaped yet
    names = ("live", "zombie", "reused", "unknown")
    ends = {name: os.pipe() for name in names}
    pipes = {name: os.fdopen(ends[name][1], "wb") for name in names}
    try:
        assert _alive(zombie.pid), "the exited child is still a zombie: kill 0 finds it"
        started = w._process(live.pid)[1]
        assert started
        armed = [(live.pid, "", started, pipes["live"]), (zombie.pid, "", "", pipes["zombie"]),
                 (live.pid, "", "an earlier start", pipes["reused"]), (0, "", "", pipes["unknown"])]
        monkeypatch.setattr(w, "_ARMED", list(armed))
        w._prune()
        assert pipes["zombie"].closed and pipes["reused"].closed
        assert not pipes["live"].closed and not pipes["unknown"].closed
        assert [entry[3] for entry in w._ARMED] == [pipes["live"], pipes["unknown"]]
    finally:
        live.kill()
        live.wait()
        zombie.wait()
        for name in names:
            pipes[name].close()
            os.close(ends[name][0])


def test_pruning_resumes_where_the_last_budget_ran_out(monkeypatch):
    """An arm checks earlier servers within a budget; the next starts with those it did not reach,
    so a slow first entry cannot keep the later ones from ever being checked."""
    from auryn.core import embedded_watchdog as w

    checked = []

    def slow(pid, started, timeout=2.0):
        checked.append(pid)
        time.sleep(0.1)
        return False

    monkeypatch.setattr(w, "_server_exited", slow)
    monkeypatch.setattr(w, "_PRUNE_BUDGET_S", 0.05)
    monkeypatch.setattr(w, "_ARMED", [(1, "", "", None), (2, "", "", None)])
    w._prune()
    w._prune()
    assert checked == [1, 2]
    assert [entry[0] for entry in w._ARMED] == [1, 2]


def _daemon(tmp_path, monkeypatch, request) -> dict:
    home = str(tmp_path / "home")
    monkeypatch.setenv("AURYN_HOME", home)
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    cfg = sm.ensure_server(Backend(mode="local"))
    info = sm._read_server_info()

    def _stop() -> None:  # whatever the test did, no daemon or server of it outlives it
        with pytest.MonkeyPatch.context() as m:
            m.setenv("AURYN_HOME", home)
            sm.stop_server()
        for pid in (info or {}).get("pid"), (info or {}).get("server_pid"):
            _kill(pid)

    request.addfinalizer(_stop)
    from falkordb import FalkorDB

    FalkorDB(host=cfg.host, port=cfg.port).select_graph("g").query("CREATE (:Kept {v: 1})")
    assert info and _alive(info["pid"]) and _alive(info["server_pid"])
    return info


def test_a_killed_serve_daemons_server_stops_and_keeps_its_data(tmp_path, monkeypatch, request):
    info = _daemon(tmp_path, monkeypatch, request)
    try:
        os.kill(info["pid"], signal.SIGKILL)
        assert _await_gone(info["server_pid"]), "the daemon's server outlived its SIGKILLed daemon"
        assert _count(info["db"]) == 1
    finally:
        _kill(info["pid"])
        _kill(info["server_pid"])


def test_a_serve_daemon_whose_server_died_exits(tmp_path, monkeypatch, request):
    info = _daemon(tmp_path, monkeypatch, request)
    try:
        os.kill(info["server_pid"], signal.SIGKILL)
        assert _await_gone(info["pid"]), "the daemon lingered after its server died"
        assert sm._read_server_info() is None  # it cleared its record: the next caller starts afresh
    finally:
        _kill(info["pid"])
        _kill(info["server_pid"])


def test_a_stopped_serve_daemon_still_saves(tmp_path, monkeypatch, request):
    info = _daemon(tmp_path, monkeypatch, request)
    try:
        assert sm.stop_server()
        assert not _alive(info["server_pid"])
        assert _count(info["db"]) == 1
    finally:
        _kill(info["pid"])
        _kill(info["server_pid"])


# ── the watchdog's decisions, in-process ─────────────────────────────────────
def test_the_watchdog_stops_the_server_its_owner_named(tmp_path):
    from auryn.core.embedded_watchdog import _target

    assert _target(b"/s.sock\t/d/redis.pid\t42\n", "", "") == ("/s.sock", "/d/redis.pid", 42)
    assert _target(b"\n", "", "") is None  # the owner attached to a server it did not start


def test_an_owner_killed_while_starting_is_read_from_this_starts_settings(tmp_path):
    import json

    from auryn.core.embedded_watchdog import _identity, _target

    registry = tmp_path / "g.db.settings"
    assert _target(b"", str(registry), "") is None  # nothing started
    registry.write_text(json.dumps({"unixsocket": "/s.sock", "pidfile": "/d/redis.pid"}))
    assert _target(b"", str(registry), "") == ("/s.sock", "/d/redis.pid", 0)
    # the file that was there before the start is another server's, maybe another owner's
    assert _target(b"", str(registry), _identity(str(registry))) is None


def test_a_server_already_stopped_is_left_alone(tmp_path):
    from auryn.core.embedded_watchdog import _stop

    pidfile = tmp_path / "redis.pid"
    pidfile.write_text(str(os.getpid()))  # never signalled: the socket is gone
    (tmp_path / "redis.config").write_text("")
    assert _stop(str(tmp_path / "gone.sock"), str(pidfile), os.getpid()) == 0
    assert pidfile.exists()
