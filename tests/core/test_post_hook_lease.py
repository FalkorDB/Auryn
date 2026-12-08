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
    w._graph.client.set(f"auryn:lease:{name}:post-hooks", "dead-holder", px=500)  # a holder that died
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
            assert other is False
    falkordb_connection.select_graph(name).delete()


@pytest.mark.parametrize("wait_s", [0])
def test_gives_up_waiting_and_runs_anyway(falkordb_connection, wait_s):
    name = f"lease_{uuid4().hex}"
    w = _writer(falkordb_connection, name)
    w._graph.client.set(f"auryn:lease:{name}:post-hooks", "busy", px=60000)
    with w.exclusive("post-hooks", wait_s=wait_s) as held:
        assert held is False  # ran unserialized rather than never
    w._graph.client.delete(f"auryn:lease:{name}:post-hooks")
    falkordb_connection.select_graph(name).delete()
