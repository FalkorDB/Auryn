"""The lazy local-FalkorDB lifecycle: ensure_server() cold-starts a detached falkordb-lite
daemon on a random loopback port, an ordinary network client (what the MCP server / viewer
use) can talk to it, a second ensure reuses it, and stop_server() tears it down.

Skipped unless falkordb-lite is installed (the optional `embedded` extra; in the dev group).
"""

from __future__ import annotations

import signal

import pytest

pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")

from auryn.core import server_manager as sm
from auryn.core.app_config import Backend


def test_remote_backend_starts_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    cfg = sm.ensure_server(Backend(mode="remote", host="db.example", port=6400, ssl=True))
    assert (cfg.host, cfg.port, cfg.ssl) == ("db.example", 6400, True)
    assert sm._read_server_info() is None  # no local daemon spawned


def test_local_lazy_start_roundtrip_reuse_and_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")  # never network-install mid-test
    try:
        cfg = sm.ensure_server(Backend(mode="local"))
        assert cfg.host == "127.0.0.1" and cfg.port

        info = sm._read_server_info()
        assert info and info["port"] == cfg.port and sm._pid_alive(info["pid"])

        # A separate network client -- exactly what the agent's MCP server and the viewer are --
        # connects to the daemon and round-trips a write.
        from falkordb import FalkorDB

        client = FalkorDB(host=cfg.host, port=cfg.port)
        client.select_graph("t").query("CREATE (:A)")
        assert client.select_graph("t").ro_query("MATCH (n:A) RETURN count(n)").result_set == [[1]]

        # Idempotent: a second ensure reuses the already-running daemon (same port), no new start.
        assert sm.ensure_server(Backend(mode="local")).port == cfg.port
    finally:
        stopped = sm.stop_server()
    assert stopped
    assert sm._read_server_info() is None
    assert not sm._port_open(cfg.port)  # daemon really gone


# ── orphan reaping: a crashed daemon must never leave a second server behind ───────
def test_reap_orphaned_server_kills_listener_on_stale_port(tmp_path, monkeypatch):
    """A prior daemon died uncleanly: its redis-server still listens on the recorded port.
    Reaping must SIGTERM that orphan (and clear the stale rendezvous), not leak it."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setattr(sm, "_port_open", lambda port: True)   # orphan still listening
    monkeypatch.setattr(sm, "_pid_alive", lambda pid: True)    # orphan process alive
    monkeypatch.setattr(sm, "_await_all_gone", lambda pids, port, timeout: True)  # dies on SIGTERM
    signalled: list = []
    cleared: list = []
    monkeypatch.setattr(sm, "_signal_pids", lambda pids, sig: signalled.append((list(pids), sig)))
    monkeypatch.setattr(sm, "_clear_server_info", lambda: cleared.append(True))
    stale = {"pid": 111, "server_pid": 222, "port": 6390}
    monkeypatch.setattr(sm, "_read_server_info", lambda: stale)  # still the stale record

    sm._reap_orphaned_server(stale)

    assert signalled == [([222], signal.SIGTERM)]  # reaped the redis-server pid, SIGTERM only
    assert cleared == [True]


def test_reap_orphaned_server_noop_when_port_free(tmp_path, monkeypatch):
    """Nothing on the recorded port -> the prior server is already gone. Reap must do nothing,
    and in particular never signal a pid the OS may have recycled for an unrelated process."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setattr(sm, "_port_open", lambda port: False)  # nothing listening
    monkeypatch.setattr(sm, "_pid_alive", lambda pid: True)    # pid may be reused/unrelated
    signalled: list = []
    monkeypatch.setattr(sm, "_signal_pids", lambda pids, sig: signalled.append((pids, sig)))

    sm._reap_orphaned_server({"pid": 111, "server_pid": 222, "port": 6390})

    assert signalled == []


def test_ensure_server_reaps_orphan_before_cold_start(tmp_path, monkeypatch):
    """With a stale (non-live) rendezvous, a local ensure_server reaps the orphan BEFORE spawning
    a replacement -- so a crashed daemon can never lead to two live servers."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    stale = {"pid": 111, "server_pid": 222, "port": 6390}
    calls: list = []
    monkeypatch.setattr(sm, "local_backend_supported", lambda: True)
    monkeypatch.setattr(sm, "_read_server_info", lambda: stale)
    monkeypatch.setattr(sm, "_live", lambda info: False)  # recorded daemon is dead
    monkeypatch.setattr(sm, "_reap_orphaned_server", lambda info: calls.append(("reap", info)))
    monkeypatch.setattr(sm, "_start_daemon", lambda: (calls.append(("start", None)), {"port": 6401})[1])

    cfg = sm.ensure_server(Backend(mode="local"))

    assert (cfg.host, cfg.port) == ("127.0.0.1", 6401)
    assert calls == [("reap", stale), ("start", None)]  # reaped, and strictly before cold-start


def _fake_proc(pid):
    class _FakeProc:
        returncode = None

        def poll(self):
            return None

    proc = _FakeProc()
    proc.pid = pid
    return proc


def test_start_daemon_timeout_terminates_daemon_and_its_redis(tmp_path, monkeypatch):
    """#1006: a daemon still starting when _start_daemon times out is terminated together with the
    redis-server its provisional record names, and the record is dropped. The record says
    `starting`, so it is never taken for a ready server even though its port answers."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    provisional = {"pid": 777, "server_pid": 888, "port": 6399, "db": "x", "starting": True}
    signalled, cleared = [], []
    monkeypatch.setattr(sm, "_STARTUP_TIMEOUT_S", 0.3)
    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **k: _fake_proc(777))
    monkeypatch.setattr(sm, "_read_server_info", lambda: provisional)
    monkeypatch.setattr(sm, "_port_open", lambda port: True)
    monkeypatch.setattr(sm, "_signal_pids", lambda pids, sig: signalled.append((list(pids), sig)))
    monkeypatch.setattr(sm, "_await_all_gone", lambda pids, port, timeout: True)
    monkeypatch.setattr(sm, "_clear_server_info", lambda: cleared.append(True))

    with pytest.raises(RuntimeError, match="timed out starting local FalkorDB"):
        sm._start_daemon()

    assert signalled == [([777, 888], signal.SIGTERM)]
    assert cleared == [True]
    assert not sm._live(provisional)


def test_a_timed_out_daemon_leaves_another_daemons_record_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    other = {"pid": 555, "server_pid": 556, "port": 6399, "db": "x", "starting": False}
    signalled, cleared = [], []
    monkeypatch.setattr(sm, "_STARTUP_TIMEOUT_S", 0.0)
    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **k: _fake_proc(777))
    monkeypatch.setattr(sm, "_read_server_info", lambda: other)
    monkeypatch.setattr(sm, "_signal_pids", lambda pids, sig: signalled.append((list(pids), sig)))
    monkeypatch.setattr(sm, "_await_all_gone", lambda pids, port, timeout: True)
    monkeypatch.setattr(sm, "_clear_server_info", lambda: cleared.append(True))

    with pytest.raises(RuntimeError):
        sm._start_daemon()
    assert signalled == [([777], signal.SIGTERM)] and cleared == []


def test_a_starting_daemon_publishes_its_real_redis_pid(tmp_path, monkeypatch):
    """Against the real falkordb-lite: while `open_embedded` is still blocked (the store loading),
    the daemon's record already names the redis-server it spawned -- the pid a timed-out parent or
    `auryn stop` must kill. A daemon whose start fails stops that server and drops the record."""
    import os
    import time

    from auryn.core import graph_client

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    real_open = graph_client.open_embedded
    seen = {}

    def slow_open(db_path, serverconfig=None):
        server = real_open(db_path, serverconfig)
        seen["pid"] = server.connection.pid
        deadline = time.time() + 10
        while time.time() < deadline:  # still "inside" open_embedded, as during a long load
            info = sm._read_server_info()
            if info and info.get("server_pid"):
                seen["info"] = info
                break
            time.sleep(0.05)
        raise RuntimeError("start failed")

    monkeypatch.setattr(graph_client, "open_embedded", slow_open)
    with pytest.raises(RuntimeError, match="start failed"):
        sm.run_server(port=sm._free_port(), db_path=str(tmp_path / "store.db"))

    pid = seen["pid"]
    try:
        assert seen["info"]["starting"] is True and seen["info"]["server_pid"] == pid
        assert sm._await_all_gone([pid], None, timeout=10.0)  # the failed start stopped it
        assert sm._read_server_info() is None
    finally:
        if sm._pid_alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_a_previous_servers_registry_is_not_taken_for_this_one(tmp_path):
    import json
    import os
    import time

    db = tmp_path / "store.db"
    (tmp_path / "redis.pid").write_text(str(os.getpid()))
    (tmp_path / "store.db.settings").write_text(json.dumps({"pidfile": str(tmp_path / "redis.pid")}))
    assert sm._spawned_redis_pid(db, time.time() - 5) == os.getpid()
    assert sm._spawned_redis_pid(db, time.time() + 5) is None  # written before this start: stale


# ── a starting / running daemon is never mistaken for an orphan, nor its record clobbered ──
def _write_record(info: dict) -> None:
    import json

    sm.run_dir().mkdir(parents=True, exist_ok=True)
    sm.server_info_path().write_text(json.dumps(info))


def test_ensure_server_waits_for_a_starting_daemon_instead_of_reaping_it(tmp_path, monkeypatch):
    """A daemon still loading its store (e.g. a foreground `auryn serve`, which holds no startup
    lock) publishes a `starting` record whose redis-server already listens. ensure_server must wait
    for it to come up, not reap its redis-server and spawn a second daemon."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    starting = {"pid": 111, "server_pid": 222, "port": 6390, "starting": True}
    ready = {**starting, "starting": False}
    records = iter([starting, starting, starting, ready])
    calls: list = []
    monkeypatch.setattr(sm, "local_backend_supported", lambda: True)
    monkeypatch.setattr(sm, "_read_server_info", lambda: next(records, ready))
    monkeypatch.setattr(sm, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(sm, "_port_open", lambda port: True)
    monkeypatch.setattr(sm, "_reap_orphaned_server", lambda info: calls.append("reap"))
    monkeypatch.setattr(sm, "_start_daemon", lambda: (calls.append("start"), {"port": 6401})[1])

    cfg = sm.ensure_server(Backend(mode="local"))

    assert cfg.port == 6390 and calls == []


def test_ensure_server_reaps_a_start_that_died(tmp_path, monkeypatch):
    """A `starting` record whose daemon is gone is not waited on: reap and cold-start as before."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    dead = {"pid": 111, "server_pid": 222, "port": 6390, "starting": True}
    calls: list = []
    monkeypatch.setattr(sm, "local_backend_supported", lambda: True)
    monkeypatch.setattr(sm, "_read_server_info", lambda: dead)
    monkeypatch.setattr(sm, "_pid_alive", lambda pid: pid == 222)  # daemon died, its redis lingers
    monkeypatch.setattr(sm, "_reap_orphaned_server", lambda info: calls.append(("reap", info)))
    monkeypatch.setattr(sm, "_start_daemon", lambda: (calls.append(("start", None)), {"port": 6401})[1])

    assert sm.ensure_server(Backend(mode="local")).port == 6401
    assert calls == [("reap", dead), ("start", None)]


def test_serve_refuses_to_replace_a_running_daemons_record(tmp_path, monkeypatch):
    """A foreground `auryn serve` while another daemon runs must not overwrite that daemon's
    record -- and, if its own start then fails, delete it -- leaving `auryn stop` unable to find it."""
    import os
    import socket

    from auryn.core import graph_client

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setattr(graph_client, "open_embedded", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("start failed")))
    with socket.socket() as listener:  # the running daemon's port
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        running = {"pid": os.getppid(), "server_pid": None, "port": listener.getsockname()[1],
                   "db": "x", "starting": False}
        _write_record(running)

        with pytest.raises(RuntimeError, match="already running"):
            sm.run_server(port=sm._free_port(), db_path=str(tmp_path / "store.db"))

    assert sm._read_server_info() == running


def test_a_failed_serve_leaves_a_replacement_record_alone(tmp_path, monkeypatch):
    """run_server's cleanup drops the record only while it is still its own."""
    from auryn.core import graph_client

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    replacement = {"pid": 4242, "server_pid": 4243, "port": 6390, "db": "x", "starting": True}

    def failing_open(*a, **k):
        _write_record(replacement)  # another daemon published while this one was starting
        raise RuntimeError("start failed")

    monkeypatch.setattr(graph_client, "open_embedded", failing_open)
    with pytest.raises(RuntimeError, match="start failed"):
        sm.run_server(port=sm._free_port(), db_path=str(tmp_path / "store.db"))

    assert sm._read_server_info() == replacement


def test_timeout_cleanup_leaves_a_record_published_during_its_waits(tmp_path, monkeypatch):
    """_cleanup_timed_out_daemon owns the record when it starts, but a replacement published while
    it waits for the processes to exit must survive."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    _write_record({"pid": 777, "server_pid": 888, "port": 6399, "db": "x", "starting": True})
    replacement = {"pid": 4242, "server_pid": 4243, "port": 6390, "db": "x", "starting": True}
    monkeypatch.setattr(sm, "_signal_pids", lambda pids, sig: None)

    def await_gone(pids, port, timeout):
        _write_record(replacement)
        return True

    monkeypatch.setattr(sm, "_await_all_gone", await_gone)

    sm._cleanup_timed_out_daemon(_fake_proc(777))

    assert sm._read_server_info() == replacement
