"""Post hooks take turns per graph (#954): every graph-wide stitch rebuilds its layer clear-then-write, so two
ingests into one graph must not interleave their hook runs. The lease lives on the server, beside the graph."""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from auryn.core.registry import GraphEnrichment


def _hook(log, name, hold_s=0.3, fail=False):
    def run(writer, source, sha):
        log.append(("in", name, time.monotonic()))
        time.sleep(hold_s)
        log.append(("out", name, time.monotonic()))
        if fail:
            raise RuntimeError("boom")
        return {"ok": True}
    return GraphEnrichment(name=name, run=run)


def _redis(writer):
    c = writer._graph.client
    return c if hasattr(c, "eval") else c.connection


def _writer(conn, name):
    g = conn.select_graph(name)
    g.query("CREATE (:Seed {id: 'x'})")  # a real graph key
    return GraphWriter(g)


def _overlaps(log):
    spans = {}
    for kind, who, t in log:
        spans.setdefault(who, [None, None])[0 if kind == "in" else 1] = t
    (a0, a1), (b0, b1) = spans.values()
    return a0 < b1 and b0 < a1


def _run_both(w1, w2, h1, h2):
    errs = []

    def go(w, h):
        try:
            ingest.run_post_hooks(w, None, "HEAD", hooks={h.name: h})
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=go, args=(w1, h1)), threading.Thread(target=go, args=(w2, h2))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errs


def test_two_runs_on_one_graph_take_turns(falkordb_connection):
    name = f"lease_{uuid4().hex}"
    log: list = []
    w1, w2 = _writer(falkordb_connection, name), GraphWriter(falkordb_connection.select_graph(name))
    _run_both(w1, w2, _hook(log, "a"), _hook(log, "b"))
    assert not _overlaps(log)
    falkordb_connection.select_graph(name).delete()


def test_different_graphs_do_not_block_each_other(falkordb_connection):
    n1, n2 = f"lease_{uuid4().hex}", f"lease_{uuid4().hex}"
    log: list = []
    _run_both(_writer(falkordb_connection, n1), _writer(falkordb_connection, n2), _hook(log, "a"), _hook(log, "b"))
    assert _overlaps(log)
    for n in (n1, n2):
        falkordb_connection.select_graph(n).delete()


def test_a_failing_hook_still_releases_the_lease(falkordb_connection):
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    ingest.run_post_hooks(w, None, "HEAD", hooks={"f": _hook([], "f", hold_s=0, fail=True)})
    with w.exclusive("post-hooks", wait_s=0) as held:
        assert held
    falkordb_connection.select_graph(name).delete()


def test_a_crashed_holders_lease_expires(falkordb_connection):
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    _redis(w).set(f"auryn:lease:{name}:post-hooks", "dead-holder", px=500)  # a holder that died
    start = time.monotonic()
    with w.exclusive("post-hooks", wait_s=5, poll_s=0.05) as held:
        assert held and time.monotonic() - start < 3
    falkordb_connection.select_graph(name).delete()


def test_a_long_holder_keeps_its_lease(falkordb_connection):
    """Renewal: a run longer than the TTL still excludes others."""
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    with w.exclusive("post-hooks", ttl_s=1.0) as held:
        assert held
        time.sleep(2.0)  # two TTLs
        with GraphWriter(falkordb_connection.select_graph(name)).exclusive("post-hooks", wait_s=0) as other:
            assert not other
    falkordb_connection.select_graph(name).delete()


def test_gives_up_after_wait_s_and_runs_anyway(falkordb_connection):
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    _redis(w).set(f"auryn:lease:{name}:post-hooks", "busy", px=60000)
    start = time.monotonic()
    with w.exclusive("post-hooks", wait_s=0.6, poll_s=5) as held:  # a long poll is capped at the deadline
        waited = time.monotonic() - start
        assert not held  # ran unserialized rather than never
    assert 0.5 <= waited < 3
    _redis(w).delete(f"auryn:lease:{name}:post-hooks")
    falkordb_connection.select_graph(name).delete()


def test_works_through_the_server_wrapper(falkordb_connection):
    """On the server backend a Graph's `client` is falkordb-py's FalkorDB wrapper (no set/eval); its Redis is
    `.connection`. The lease must use that."""
    name = f"lease_{uuid4().hex}"
    real = _writer(falkordb_connection, name)._graph

    class Wrapper:  # like falkordb.FalkorDB: Redis behind `.connection`, no Redis methods of its own
        def __init__(self, conn):
            self.connection = conn

    class G:
        def __init__(self):
            self.name, self.client = name, Wrapper(_redis(GraphWriter(real)))

    w = GraphWriter.__new__(GraphWriter)
    w._graph = G()
    with w.exclusive("post-hooks", wait_s=0) as held:
        assert held
    falkordb_connection.select_graph(name).delete()


def test_a_server_refusing_the_lease_runs_unserialized(falkordb_connection, monkeypatch):
    """An ACL denying EVAL (or any server error) means no lease -- and the hooks still run."""
    from redis.exceptions import ResponseError

    from auryn.core import graph_client

    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)

    class DeniedRedis:  # a server whose ACL refuses EVAL
        def eval(self, *a, **k):
            raise ResponseError("NOPERM this user has no permissions to run the 'eval' command")

    real_init = graph_client.GraphLease.__init__

    def init(self, redis, *a, **k):
        real_init(self, DeniedRedis(), *a, **k)

    monkeypatch.setattr(graph_client.GraphLease, "__init__", init)
    log: list = []
    out = ingest.run_post_hooks(w, None, "HEAD", hooks={"a": _hook(log, "a", hold_s=0)})
    assert out == {"a": {"ok": True}} and log
    falkordb_connection.select_graph(name).delete()


def test_a_verified_noop_takes_no_lease(falkordb_connection, monkeypatch):
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    taken = []
    monkeypatch.setattr(GraphWriter, "exclusive", lambda self, *a, **k: taken.append(1))
    pure = GraphEnrichment(name="p", run=lambda *a: None, pure=True)
    assert ingest.run_post_hooks(w, None, "HEAD", hooks={"p": pure}, skip_pure=True) == {}
    assert not taken
    falkordb_connection.select_graph(name).delete()


def test_a_lost_lease_is_retaken_before_the_next_hook(falkordb_connection):
    """If the lease lapses during a hook (here: its key is deleted), the renewer marks it lost and the next
    hook waits to retake it."""
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    key = f"auryn:lease:{name}:post-hooks"
    seen = []

    def first(writer, source, sha):
        _redis(writer).delete(key)  # the lease vanishes mid-hook
        time.sleep(1.5)  # > one renewal interval at ttl 3s
        return {"first": True}

    def second(writer, source, sha):
        seen.append(_redis(writer).get(key) is not None)  # retaken before this hook ran
        return {"second": True}

    from auryn.core import graph_client
    orig = graph_client.GraphWriter.exclusive

    def short_ttl(self, purpose, **k):
        return orig(self, purpose, ttl_s=3.0, **{x: v for x, v in k.items() if x != "ttl_s"})

    import unittest.mock as um
    with um.patch.object(graph_client.GraphWriter, "exclusive", short_ttl):
        ingest.run_post_hooks(w, None, "HEAD", hooks={"a": GraphEnrichment(name="a", run=first, order=1),
                                                      "b": GraphEnrichment(name="b", run=second, order=2)})
    assert seen == [True]
    falkordb_connection.select_graph(name).delete()
