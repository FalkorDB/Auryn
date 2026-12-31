"""The background deepen daemon: its producer-side queue (enqueue + coalesce), the per-request
drain/claim/retry/drop logic, idle self-termination, and single-flight via the run-lock. No real
subprocess is spawned -- `ensure_deepen_daemon` is stubbed and `ingest_directory` is faked. The one
thing the daemon does differently from the embed daemon: it re-runs the ingest with deep="inline"."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass

import pytest

import auryn.core.deepen.daemon as daemon
import auryn.core.ingest as ingest_mod
from auryn.core.home import deepen_lock_path, deepen_pid_path, deepen_requests_dir

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    """Point every ~/.auryn path at a tmp dir and never let a test spawn a real daemon."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AURYN_INGEST_DEPS", raising=False)  # a caller's own setting must not leak into payloads
    monkeypatch.setattr(daemon, "ensure_deepen_daemon", lambda: True)
    return tmp_path


@dataclass
class _Lang:
    deep_status: str
    language: str = "python"  # _deepen reads r.language when building its error list
    deep_error: str | None = None
    error: str | None = None  # the whole language pass failed (deep_status stays None)


@dataclass
class _Report:
    languages: list


class _FakeResult:
    def __init__(self, rows):
        self.result_set = rows


class _FakeClient:
    def __init__(self, project_exists=True):
        self._exists = project_exists  # what the project-presence guard in _deepen sees

    def select_graph(self, name):
        exists = self._exists

        class _G:
            _name = name

            def ro_query(self, cypher, params=None, timeout=None):  # the daemon's "is this project here?" check
                return _FakeResult([[1]] if exists else [])

        return _G()


# -- producer side ----------------------------------------------------------------------------
def test_request_deepen_enqueues_and_coalesces(tmp_path):
    daemon.request_deepen("graph-a", str(tmp_path), "proj")
    daemon.request_deepen("graph-a", str(tmp_path), "proj")  # same graph -> one queue entry
    files = list(deepen_requests_dir().glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text()) == {"graph": "graph-a", "local_dir": str(tmp_path), "project_name": "proj"}


def test_request_path_distinct_per_graph():
    assert daemon._request_path("graph-a") != daemon._request_path("graph-b")


def test_distinct_graphs_make_distinct_queue_entries(tmp_path):
    daemon.request_deepen("graph-a", str(tmp_path))
    daemon.request_deepen("graph-b", str(tmp_path))
    assert len(list(deepen_requests_dir().glob("*.json"))) == 2


# -- liveness ---------------------------------------------------------------------------------
def test_is_daemon_running_false_without_pidfile():
    assert daemon.is_daemon_running() is False


@pytest.mark.skipif(fcntl is None, reason="os.kill liveness check is POSIX-only")
def test_is_daemon_running_reaps_stale_pid():
    deepen_pid_path().parent.mkdir(parents=True, exist_ok=True)
    deepen_pid_path().write_text("999999999")  # a pid that isn't alive
    assert daemon.is_daemon_running() is False


# -- drain: deepen one request ----------------------------------------------------------------
def _enqueue_raw(graph: str, local_dir: str, project_name: str = "proj"):
    deepen_requests_dir().mkdir(parents=True, exist_ok=True)
    path = daemon._request_path(graph)
    path.write_text(json.dumps({"graph": graph, "local_dir": local_dir, "project_name": project_name}))
    return path


def test_process_request_reingests_inline_and_clears_claim(monkeypatch, tmp_path):
    calls = []

    def _fake_ingest(writer, path, *, project_name=None, deep="inline", **kw):
        calls.append({"path": path, "project_name": project_name, "deep": deep})
        return _Report(languages=[_Lang("inline")])

    monkeypatch.setattr(ingest_mod, "ingest_directory", _fake_ingest)
    req = _enqueue_raw("g1", str(tmp_path))
    client = _FakeClient()
    out = daemon._process_request(req, client=client, attempts={})

    assert len(calls) == 1
    assert calls[0]["deep"] == "inline" and calls[0]["path"] == str(tmp_path)  # re-ingest with deep=inline
    assert out is client
    assert not req.exists() and not req.with_suffix(".inflight").exists()  # claim cleared on success


def test_process_request_skips_when_local_dir_gone(monkeypatch, tmp_path):
    spy = []
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: spy.append(1))
    req = _enqueue_raw("g-gone", str(tmp_path / "does-not-exist"))
    daemon._process_request(req, client=_FakeClient(), attempts={})
    assert spy == []                     # never tried to ingest a missing dir
    assert not req.exists()              # claim cleared (not retried -- it won't come back)


def test_process_request_retries_then_drops(monkeypatch, tmp_path):
    monkeypatch.setattr(ingest_mod, "ingest_directory",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("deep engine down")))
    monkeypatch.setattr(daemon, "_connect", _FakeClient)
    req = _enqueue_raw("g-flaky", str(tmp_path))
    key = req.name  # retry accounting is per (graph, project) request, not per graph name
    attempts: dict = {}
    for n in range(1, daemon._MAX_ATTEMPTS):
        daemon._process_request(req, client=None, attempts=attempts)
        assert attempts[key] == n and req.exists()  # re-queued
    daemon._process_request(req, client=None, attempts=attempts)
    assert not req.exists() and key not in attempts  # dropped after _MAX_ATTEMPTS


def _recording_client(writes):
    class _Recording(_FakeClient):
        def select_graph(self, name):
            g = super().select_graph(name)
            g.query = lambda cypher, params=None, timeout=None: writes.append((name, cypher, params))
            return g
    return _Recording


def _errored_report(*a, **k):
    return _ErrReport(languages=[_Lang("error", "python", "Query timed out"), _Lang("inline", "rust")])


@dataclass
class _ErrReport:
    languages: list
    project_name: str = "proj"
    solution_name: str | None = None
    commit_sha: str = "abc123"


def test_a_dropped_request_is_recorded_on_the_project(monkeypatch, tmp_path):
    # #975: after its retries the daemon dropped the request with only a log line, so the project sat at
    # depth=fast with nothing telling the user. The drop now stamps the commit-scoped `deep_unavailable`
    # on each errored language's Project -- what auryn_status and `auryn list` report.
    writes = []
    monkeypatch.setattr(ingest_mod, "ingest_directory", _errored_report)
    monkeypatch.setattr(daemon, "_connect", _recording_client(writes))
    req = _enqueue_raw("g-drop", str(tmp_path))
    attempts: dict = {}
    for _ in range(daemon._MAX_ATTEMPTS):
        daemon._process_request(req, client=None, attempts=attempts)
    assert not req.exists()                                    # dropped...
    assert len(writes) == 1                                    # ...recorded once, on the drop, errored lang only
    graph, cypher, params = writes[0]
    assert graph == "g-drop" and "deep_unavailable" in cypher
    assert params["id"] == "python://proj" and params["sha"] == "abc123"  # its Project, at the tried commit
    assert "p.commit_sha = $sha" in cypher                     # ...and only while still at that commit
    assert "Query timed out" in params["why"] and str(daemon._MAX_ATTEMPTS) in params["why"]


def test_a_whole_language_failure_fails_the_replay_and_is_recorded(monkeypatch, tmp_path):
    # A language whose whole pass failed has `error` set and no deep_status: it must be retried and
    # recorded like a failed deep pass, not logged as deepened.
    writes = []
    report = _ErrReport(languages=[_Lang(None, "python", error="ResponseError: Query timed out"),
                                   _Lang("inline", "rust")])
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: report)
    monkeypatch.setattr(daemon, "_connect", _recording_client(writes))
    req = _enqueue_raw("g-whole", str(tmp_path))
    attempts: dict = {}
    for _ in range(daemon._MAX_ATTEMPTS):
        daemon._process_request(req, client=None, attempts=attempts)
    assert not req.exists() and len(writes) == 1
    _, _, params = writes[0]
    assert params["id"] == "python://proj" and "Query timed out" in params["why"]


def test_a_drop_superseded_by_a_newer_request_records_nothing(monkeypatch, tmp_path):
    # A newer request for the same project (a new checkout) will run its own deep pass: stamping "fast is
    # final" for the old attempt would misreport it.
    writes = []
    monkeypatch.setattr(ingest_mod, "ingest_directory", _errored_report)
    monkeypatch.setattr(daemon, "_connect", _recording_client(writes))
    req = _enqueue_raw("g-drop", str(tmp_path))
    attempts: dict = {req.name: daemon._MAX_ATTEMPTS - 1}

    real = daemon._deepen

    def _deepen_then_republish(*a, **k):
        try:
            real(*a, **k)
        finally:
            _enqueue_raw("g-drop", str(tmp_path))             # published while this attempt ran
    monkeypatch.setattr(daemon, "_deepen", _deepen_then_republish)
    daemon._process_request(req, client=None, attempts=attempts)
    assert writes == [] and req.exists()                      # no stamp; the newer request stays queued


@pytest.mark.parametrize("payload", ["not json{", "[]", '{"graph": 1}', '{"graph": "g"}', '{"local_dir": "/x"}'])
def test_process_request_drops_malformed(monkeypatch, payload):
    spy = []
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: spy.append(1))
    deepen_requests_dir().mkdir(parents=True, exist_ok=True)
    req = daemon._request_path("bad")
    req.write_text(payload)
    daemon._process_request(req, client=_FakeClient(), attempts={})
    assert spy == []
    assert not req.exists() and not req.with_suffix(".inflight").exists()


def test_recover_inflight_requeues_crashed_claim(tmp_path):
    deepen_requests_dir().mkdir(parents=True, exist_ok=True)
    req = daemon._request_path("g-crashed")
    inflight = req.with_suffix(".inflight")
    inflight.write_text(json.dumps({"graph": "g-crashed", "local_dir": str(tmp_path)}))
    daemon._recover_inflight()
    assert req.exists() and not inflight.exists()


# -- idle self-termination + stop flag --------------------------------------------------------
def test_drain_loop_idle_exits(monkeypatch):
    monkeypatch.setattr(daemon, "_IDLE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(daemon, "_POLL_SECONDS", 0.01)
    done = threading.Event()
    threading.Thread(target=lambda: (daemon._drain_loop({"flag": False}), done.set()), daemon=True).start()
    assert done.wait(timeout=3.0), "drain loop did not idle-exit"


def test_drain_loop_stops_on_flag(monkeypatch):
    monkeypatch.setattr(daemon, "_IDLE_GRACE_SECONDS", 999.0)
    monkeypatch.setattr(daemon, "_POLL_SECONDS", 0.01)
    stop = {"flag": False}
    done = threading.Event()
    threading.Thread(target=lambda: (daemon._drain_loop(stop), done.set()), daemon=True).start()
    time.sleep(0.05)
    stop["flag"] = True
    assert done.wait(timeout=3.0), "drain loop ignored the stop flag"


# -- single-flight ----------------------------------------------------------------------------
@pytest.mark.skipif(fcntl is None, reason="POSIX fcntl required for the run-lock")
def test_run_deepen_daemon_is_single_flight():
    deepen_lock_path().parent.mkdir(parents=True, exist_ok=True)
    held = open(deepen_lock_path(), "w")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        daemon.run_deepen_daemon()  # lock is taken -> bail immediately, no pidfile
        assert not deepen_pid_path().exists()
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()


@pytest.mark.skipif(fcntl is None, reason="POSIX fcntl required for the run-lock")
def test_run_deepen_daemon_exits_when_a_second_daemon_takes_its_lock_path(monkeypatch, tmp_path):
    """Regression: wiping AURYN_HOME under a live daemon deleted its lock file, so the next ingest
    started a second daemon while the first kept draining the same queue. The first now exits at
    its next poll and leaves the pidfile the second one wrote."""
    monkeypatch.setattr(daemon, "_IDLE_GRACE_SECONDS", 999.0)  # would never idle-exit
    monkeypatch.setattr(daemon, "_POLL_SECONDS", 0.01)
    done = threading.Event()
    threading.Thread(target=lambda: (daemon.run_deepen_daemon(), done.set()), daemon=True).start()
    deadline = time.monotonic() + 3.0
    while not deepen_pid_path().exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert deepen_pid_path().exists(), "daemon did not start"

    # The second daemon's pidfile and lock file, each moved in whole (pidfile first, as the second
    # daemon writes it before this one can notice the new lock).
    (tmp_path / "second.pid").write_text("4242")
    (tmp_path / "second.lock").write_text("")
    (tmp_path / "second.pid").replace(deepen_pid_path())
    (tmp_path / "second.lock").replace(deepen_lock_path())
    assert done.wait(timeout=3.0), "daemon kept running after its lock file was replaced"
    assert deepen_pid_path().read_text() == "4242"


def test_repos_sharing_a_graph_keep_separate_requests(tmp_path):
    # MCP can index several repos into ONE graph; each must keep its own pending deep request so one
    # doesn't overwrite another's (coalescing is per (graph, project), not per graph).
    daemon.request_deepen("shared", str(tmp_path / "a"), "proj-a")
    daemon.request_deepen("shared", str(tmp_path / "b"), "proj-b")
    daemon.request_deepen("shared", str(tmp_path / "a"), "proj-a")  # same repo again -> coalesces
    files = list(deepen_requests_dir().glob("*.json"))
    assert len(files) == 2
    projs = {json.loads(f.read_text())["project_name"] for f in files}
    assert projs == {"proj-a", "proj-b"}


def test_process_request_retries_on_reported_deep_error(monkeypatch, tmp_path):
    # ingest_directory returns NORMALLY with deep_status="error" (it records errors, doesn't raise);
    # the daemon must treat that as a failure so the request retries, not silently drop it as success.
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: _Report(languages=[_Lang("error")]))
    monkeypatch.setattr(daemon, "_connect", _FakeClient)
    req = _enqueue_raw("g-deeperr", str(tmp_path))
    daemon._process_request(req, client=None, attempts={})
    assert req.exists() and not req.with_suffix(".inflight").exists()  # re-queued, not dropped


def test_process_request_skips_when_project_absent_on_backend(monkeypatch, tmp_path):
    # The daemon connects to the CONFIGURED backend; if the project isn't there (a library caller used a
    # different server backend, or the graph was deleted), it must NOT full-ingest a graph there -- no-op.
    spy = []
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: spy.append(1))
    req = _enqueue_raw("g-absent", str(tmp_path))
    daemon._process_request(req, client=_FakeClient(project_exists=False), attempts={})
    assert spy == []                     # never full-ingested on the wrong backend
    assert not req.exists()              # claim cleared (not a retryable failure)


def test_retry_does_not_clobber_a_newer_request(monkeypatch, tmp_path):
    # While A runs, a producer publishes a NEWER request B (replacement checkout) at the same path. If A
    # then fails, its re-queue must NOT overwrite B with the stale A.
    req = _enqueue_raw("g-newer", str(tmp_path), "A")

    def _ingest_then_fail(*a, **k):
        req.write_text(json.dumps({"graph": "g-newer", "local_dir": str(tmp_path), "project_name": "B"}))  # B
        raise RuntimeError("A failed mid-run")

    monkeypatch.setattr(ingest_mod, "ingest_directory", _ingest_then_fail)
    monkeypatch.setattr(daemon, "_connect", _FakeClient)
    daemon._process_request(req, client=None, attempts={})

    assert req.exists() and json.loads(req.read_text())["project_name"] == "B"  # B preserved
    assert not req.with_suffix(".inflight").exists()                            # stale A dropped


def test_request_deepen_carries_embed_mode(tmp_path):
    daemon.request_deepen("g-e", str(tmp_path), "proj", embed="off")
    files = list(deepen_requests_dir().glob("*.json"))
    assert json.loads(files[0].read_text())["embed"] == "off"


def test_process_request_replays_with_the_carried_embed_mode(monkeypatch, tmp_path):
    # The replay must make the SAME embed decision the producer did (here: off), not force its own.
    seen = {}

    def _fake_ingest(writer, path, *, project_name=None, deep="inline", embed=None, **kw):
        seen["embed"] = embed
        return _Report(languages=[_Lang("inline")])

    monkeypatch.setattr(ingest_mod, "ingest_directory", _fake_ingest)
    deepen_requests_dir().mkdir(parents=True, exist_ok=True)
    req = daemon._request_path("g-emb", "proj")
    req.write_text(json.dumps({"graph": "g-emb", "local_dir": str(tmp_path), "project_name": "proj", "embed": "off"}))
    daemon._process_request(req, client=_FakeClient(), attempts={})
    assert seen["embed"] == "off"


@pytest.mark.parametrize("daemon_value", [None, "0"])
@pytest.mark.parametrize("env", ["AURYN_INGEST_DEPS", "AURYN_DOC_COPIES", "AURYN_DOC_LINKS"])
def test_process_request_replays_with_the_carried_settings(monkeypatch, tmp_path, env, daemon_value):
    # `auryn ingest --include-deps` sets AURYN_INGEST_DEPS=1 in the producer. A daemon started earlier
    # without it (or with the opposite setting) must still replay THIS request with deps on, then put its
    # own value back so the next request isn't affected. The same goes for the docs layer's settings.
    seen = {}

    def _fake_ingest(writer, path, **kw):
        seen["value"] = os.environ.get(env)
        return _Report(languages=[_Lang("inline")])

    monkeypatch.setattr(ingest_mod, "ingest_directory", _fake_ingest)
    monkeypatch.setenv(env, "1")
    daemon.request_deepen("g-env", str(tmp_path), "proj")       # the producer's env has the setting
    if daemon_value is None:
        monkeypatch.delenv(env)                                 # the daemon's env lacks it...
    else:
        monkeypatch.setenv(env, daemon_value)                   # ...or has the other setting

    daemon._process_request(daemon._request_path("g-env", "proj"), client=_FakeClient(), attempts={})
    assert seen["value"] == "1"
    assert os.environ.get(env) == daemon_value                  # the daemon's own value is restored


@pytest.mark.parametrize("daemon_value", ["1", "0"])
@pytest.mark.parametrize("env", ["AURYN_INGEST_DEPS", "AURYN_DOC_COPIES", "AURYN_DOC_LINKS"])
def test_process_request_without_a_carried_setting_drops_the_daemons_own(monkeypatch, tmp_path, env, daemon_value):
    # The daemon inherits the env of the ingest that spawned it. A daemon spawned by an `--include-deps`
    # ingest (AURYN_INGEST_DEPS=1) must not replay a LATER plain ingest -- which set no override, so the
    # config default applies -- with deps on; and its own value is back afterwards.
    seen = {}

    def _fake_ingest(writer, path, **kw):
        seen["value"] = os.environ.get(env, "unset")
        return _Report(languages=[_Lang("inline")])

    monkeypatch.setattr(ingest_mod, "ingest_directory", _fake_ingest)
    monkeypatch.delenv(env, raising=False)
    daemon.request_deepen("g-env", str(tmp_path), "proj")       # the producer set no override
    monkeypatch.setenv(env, daemon_value)                       # ...the daemon's env has one

    daemon._process_request(daemon._request_path("g-env", "proj"), client=_FakeClient(), attempts={})
    assert seen["value"] == "unset"
    assert os.environ.get(env) == daemon_value


def test_stop_deepen_daemon_leaves_the_pidfile_of_a_replacement_daemon(monkeypatch):
    """Regression: a daemon started while the stopper waited for the old one to exit had its
    pidfile removed by the stopper, so the next `auryn stop` couldn't find it."""
    deepen_pid_path().parent.mkdir(parents=True, exist_ok=True)
    deepen_pid_path().write_text("4242")
    alive = {4242: True, 4343: True}
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: alive.get(pid, False))

    def kill(pid, sig):  # the old daemon exits; a new one starts and writes its own pid
        alive[pid] = False
        deepen_pid_path().write_text("4343")

    monkeypatch.setattr(daemon.os, "kill", kill)
    assert daemon.stop_deepen_daemon() is True
    assert deepen_pid_path().read_text() == "4343"


def test_a_deep_pass_dropped_after_stop_does_not_restart_falkordb(monkeypatch):
    """Copilot #824: a request that outlives `auryn stop`'s wait and then fails must not record the
    drop, since recording connects through ensure_server and would start FalkorDB again."""
    connects = []
    monkeypatch.setattr(daemon, "_connect", lambda: connects.append(1))
    monkeypatch.setitem(daemon._STOP, "flag", True)
    exc = daemon.DeepPassFailed("g", type("R", (), {"languages": []})(), [])
    daemon._record_dropped("g", exc)
    assert connects == []


def test_a_request_finishing_after_stop_starts_no_embed_daemon(monkeypatch, tmp_path):
    """Copilot/CodeRabbit #824: a deepen request that outlives `auryn stop` must not spawn a fresh
    embed daemon through the embed tail; the next sync embeds the delta."""
    embeds = []
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: _Report(languages=[_Lang("inline")]))
    monkeypatch.setattr(ingest_mod, "embed_after_ingest", lambda *a, **k: embeds.append(1))
    monkeypatch.setitem(daemon._STOP, "flag", True)
    deepen_requests_dir().mkdir(parents=True, exist_ok=True)
    req = daemon._request_path("g-stop", "proj")
    req.write_text(json.dumps({"graph": "g-stop", "local_dir": str(tmp_path), "project_name": "proj"}))
    daemon._process_request(req, client=_FakeClient(), attempts={})
    assert embeds == []
