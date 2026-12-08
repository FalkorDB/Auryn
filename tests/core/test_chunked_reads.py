"""#975: a read must never send a repo-sized `IN $list` in one query. On newer FalkorDB engines (`edge`,
and the build falkordblite bundles) `MATCH (n:L) WHERE n.k IN $list` costs ~keys x rows -- an 80k-key
linkage lookup took 5s and timed out an ingest. `ro_rows_chunked` bounds every slice at CHUNK and
runs the slices concurrently; `GraphWriter.ro_query` carries the write timeout and flags an oversized list."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from auryn.core import graph_client
from auryn.core.graph_client import _LIST_WARN, GraphWriter, ro_rows_chunked

CHUNK = 50  # pinned here: the suite-wide fixture shrinks the chunk to 3 (tests/conftest.py)


@pytest.fixture(autouse=True)
def _known_chunk(monkeypatch):
    monkeypatch.setattr(graph_client, "_LIST_CHUNK", CHUNK)


class _Reader:
    """Answers `MATCH ... WHERE n.k IN $ls` from a fixed key->rows table, recording every call."""

    def __init__(self, table, delay=0.0):
        self.table, self.delay = table, delay
        self.calls: list[int] = []
        self.active = self.peak = 0
        self._lock = threading.Lock()

    def ro_query(self, cypher, params=None):
        with self._lock:
            self.calls.append(len(params["ls"]))
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.delay)
        with self._lock:
            self.active -= 1
        return SimpleNamespace(result_set=[row for k in params["ls"] for row in self.table.get(k, [])])


def test_a_list_that_fits_is_one_query():
    r = _Reader({"a": [["a", 1]], "b": [["b", 2]]})
    assert ro_rows_chunked(r, "q", {"ls": ["a", "b"], "other": 7}, "ls") == [["a", 1], ["b", 2]]
    assert r.calls == [2]


def test_an_empty_list_is_still_one_query():
    r = _Reader({})
    assert ro_rows_chunked(r, "q", {"ls": []}, "ls") == []
    assert r.calls == [0]


def test_a_large_list_is_split_into_bounded_slices_and_every_row_comes_back_in_order():
    keys = [f"k{i}" for i in range(2 * CHUNK + 17)]
    table = {k: [[k, i]] for i, k in enumerate(keys)}
    table["k5"].append(["k5", "dup"])  # a key matching 2 nodes keeps both rows
    r = _Reader(table)
    rows = ro_rows_chunked(r, "q", {"ls": keys}, "ls")
    assert sorted(r.calls) == [17, CHUNK, CHUNK]       # no slice over CHUNK
    expected = [row for k in keys for row in table[k]]
    assert rows == expected                                         # complete, and in slice order


def test_repeated_keys_are_sent_once():
    r = _Reader({"a": [["a", 1]]})
    assert ro_rows_chunked(r, "q", {"ls": ["a", "a", "b", "a"]}, "ls") == [["a", 1]]
    assert r.calls == [2]


def test_several_lists_run_every_combination_of_slices():
    # `a.k IN $xs AND b.k IN $ys`: a matching pair (x, y) lies in exactly one (x-slice, y-slice) query.
    xs = [f"x{i}" for i in range(CHUNK + 1)]
    ys = [f"y{i}" for i in range(2 * CHUNK + 1)]
    pairs = {("x0", "y0"), (xs[-1], ys[-1]), ("x3", ys[CHUNK])}
    seen = []

    class _R:
        def ro_query(self, cypher, params=None):
            seen.append((len(params["xs"]), len(params["ys"])))
            return SimpleNamespace(result_set=[[x, y] for x, y in sorted(pairs)
                                               if x in params["xs"] and y in params["ys"]])

    rows = ro_rows_chunked(_R(), "q", {"xs": xs, "ys": ys}, ("xs", "ys"))
    assert sorted(map(tuple, rows)) == sorted(pairs)             # each pair once, none lost
    assert len(seen) == 2 * 3 and max(max(s) for s in seen) <= CHUNK


def test_slices_run_concurrently():
    keys = [f"k{i}" for i in range(6 * CHUNK)]
    r = _Reader({}, delay=0.05)
    ro_rows_chunked(r, "q", {"ls": keys}, "ls")
    assert len(r.calls) == 6 and r.peak > 1


def test_other_params_are_passed_to_every_slice():
    seen = []

    class _R:
        def ro_query(self, cypher, params=None):
            seen.append((params["lo"], len(params["ls"])))
            return SimpleNamespace(result_set=[])

    ro_rows_chunked(_R(), "q", {"lo": "x", "ls": list(range(CHUNK + 1))}, "ls")
    assert sorted(seen) == [("x", 1), ("x", CHUNK)]


class _Graph:
    """The falkordb Graph surface GraphWriter.ro_query touches."""

    def __init__(self):
        self.timeouts = []

    def ro_query(self, cypher, params=None, timeout=None):
        self.timeouts.append(timeout)
        return SimpleNamespace(result_set=[])

    def execute_command(self, *args):
        return ["TIMEOUT_MAX", 0]


def test_reads_carry_the_write_timeout_not_the_1s_server_default():
    g = _Graph()
    GraphWriter(g).ro_query("MATCH (n) RETURN n")
    assert g.timeouts == [graph_client._WRITE_QUERY_TIMEOUT_MS]


def test_an_oversized_list_sent_in_one_read_is_flagged_once(caplog, monkeypatch):
    monkeypatch.setattr(graph_client, "_WARNED_UNCHUNKED", set())
    w = GraphWriter(_Graph())
    q = "MATCH (n:F) WHERE n.k IN $ls RETURN n"
    with caplog.at_level(logging.WARNING, logger="auryn.core.graph_client"):
        w.ro_query(q, {"ls": list(range(_LIST_WARN))})           # at the bound: fine
        assert not caplog.records
        w.ro_query(q, {"ls": list(range(_LIST_WARN + 1))})       # past it: flagged...
        w.ro_query(q, {"ls": list(range(_LIST_WARN + 1))})       # ...once per query text
    assert len(caplog.records) == 1 and "ro_rows_chunked" in caplog.records[0].getMessage()


def test_chunked_reads_through_a_writer_are_never_flagged(caplog, monkeypatch):
    monkeypatch.setattr(graph_client, "_WARNED_UNCHUNKED", set())
    with caplog.at_level(logging.WARNING, logger="auryn.core.graph_client"):
        ro_rows_chunked(GraphWriter(_Graph()), "MATCH (n:F) WHERE n.k IN $ls RETURN n",
                        {"ls": list(range(3 * CHUNK))}, "ls")
    assert not caplog.records
