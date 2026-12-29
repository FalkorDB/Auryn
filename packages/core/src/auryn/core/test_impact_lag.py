"""Test impact when the coverage is of another commit than the change's base (`tests-for --own-changes`).

The coverage is of one commit (C), the change is base..head, and C isn't the base: on a pull
request, the default branch moved on while its coverage was still being recorded (C behind the
base), or the pull request is tested on code older than the recording (C ahead: a re-run of an old
merge, a branch checked out from before C). Counting the change from C (`tests-for`'s default) also
counts every change between C and the base, and with them their lockfiles, workflows and other pull
requests' code: the whole suite runs for files the pull request never touched.

Those changes still matter to this one: a test's run at the base differs from its recorded run from
the first function it enters that changed between C and the base -- and from there it may reach the
change's code by any route, a dispatch table's entry or a `getattr` included, which no CALLS edge and
no name shows. Nothing static proves such a test misses the change, so every test the changes
between C and the base select runs; only their lockfiles and workflows no longer ask for every test.

With C ahead of the base, the graph also lacks what only the older code had: the tests that ran
the files the change touches run too, and when the change touches code no recorded test runs, every
test (`tests-for` decides that; `runners_covering_files` is the query).
"""

from __future__ import annotations

from collections.abc import Iterable

from auryn.core.coverage_graph import COVERS, Span, _chunks


def runners_covering_files(graph, spans: dict[str, list[Span]], files: Iterable[str], modules: dict[str, str]) -> set[str]:
    """The runner ids of the tests whose recorded coverage ran any code of `files`: a function of
    theirs (`spans`, by file), or the code outside any function (their Module node, `modules`)."""
    files = set(files)
    ids = sorted({sp.id for f in files for sp in spans.get(f, ())} | {m for p, m in modules.items() if p in files})
    out: set[str] = set()
    for rows in _chunks(ids, 500):
        for (tids,) in graph.ro_query(
                f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN DISTINCT t.test_ids",
                {"ids": rows}).result_set:
            out.update(tids or ())
    return out
