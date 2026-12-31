"""A test method several classes inherit is one node with a runner id per class. One class skipping it
marks that id to run on every change, not the classes it ran under -- when a whole recording saw the
outcome of each. In any other case every class is marked. Real pytest recordings."""

from __future__ import annotations

import os
import sys

import git
import pytest

from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

pytest.importorskip("pytest_cov")

TESTS = """\
import os

import pytest

from lib import other, size


class Base:
    skipped = False

    def test_whole(self):
        if self.skipped and os.environ.get("RUN_ALL") != "1":
            pytest.skip("not here")
        assert size("a") == 1

    @pytest.mark.parametrize("word", ["a", "bb"])
    def test_late(self, word):  # skips after running code
        assert size(word)
        if self.skipped and word == "bb" and os.environ.get("RUN_ALL") != "1":
            pytest.skip("not here")


class TestRan(Base):
    pass


class TestSkipped(Base):
    skipped = True


def test_other():
    assert other() == 2
"""
T = "test_lib.py::"
LATE = {T + "TestSkipped::test_late", T + "TestRan::test_late"}
WHOLE = {T + "TestSkipped::test_whole", T + "TestRan::test_whole"}
SKIPPED = LATE | {T + "TestSkipped::test_whole"}
WHY = ["skipped when recorded"]


def _record(graph, root, monkeypatch, run_all=False):
    monkeypatch.setenv("RUN_ALL", "1" if run_all else "0")
    out = test_collect.Collected()
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root))
    test_impact.ingest_coverage(graph, out.coverage, source_root=str(root), everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded,
                                durations=out.durations, skipped_cases=out.skipped_cases)


@pytest.fixture
def project(graph, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "lib.py").write_text("def size(word):\n    return len(word)\n\n\ndef other():\n    return 2\n")
    (root / "test_lib.py").write_text(TESTS)
    repo = git.Repo.init(str(root), initial_branch="main")
    who = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("base", author=who, committer=who)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _record(graph, root, monkeypatch)
    return root


def _selected(graph, line=None) -> dict:
    return test_impact.select_tests(graph, {"lib.py": [(line, line)]} if line else {}).tests


def test_only_the_class_that_skipped_runs_on_every_change(graph, project):
    assert {t: set(why) for t, why in _selected(graph).items()} == {t: set(WHY) for t in SKIPPED}
    assert set(_selected(graph, 6)) == SKIPPED | {T + "test_other"}
    # what the test runs changes: every class of it
    assert set(_selected(graph, 2)) == WHOLE | LATE


def test_a_recording_that_runs_it_clears_the_mark(graph, project, monkeypatch):
    _record(graph, project, monkeypatch, run_all=True)
    assert _selected(graph) == {}
    _record(graph, project, monkeypatch)
    assert set(_selected(graph)) == SKIPPED


def test_a_part_of_the_suite_marks_every_class(graph, project):
    one = T + "TestSkipped::test_whole"
    test_impact.ingest_coverage(graph, {one: {}}, unmeasured=[one])
    assert set(_selected(graph)) == WHOLE | LATE


def test_a_class_listed_since_marks_every_class(graph, project):
    listed = [t for ids in test_impact._marked(graph, None) for t in ids]
    test_impact.mark_tests(graph, listed, str(project))
    assert set(_selected(graph)) == SKIPPED  # the same list: nothing new
    with open(os.path.join(project, "test_lib.py"), "a", encoding="utf-8") as fh:
        fh.write("\n\nclass TestNew(Base):\n    pass\n")
    ingest.ingest_directory(GraphWriter(graph), str(project), project_name="proj", deep="off", embed="off")
    test_impact.mark_tests(graph, [*listed, T + "TestNew::test_whole"], str(project))
    assert set(_selected(graph)) == WHOLE | LATE | {T + "TestNew::test_whole"}


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("case", ["", "[bb]"])
def test_a_class_the_recording_did_not_see_stays_marked(graph, project, complete, case):
    """No earlier outcome, and the other class skipped it (whole, or a case after running code)."""
    graph.query("MATCH (t:Entity) REMOVE t.last_skipped, t._skipped_ids, t._skipped_cases, t._cases")
    name = "test_late" if case else "test_whole"
    one = T + "TestSkipped::" + name
    coverage = {one + case: {"lib.py": {2}} if case else {}}
    test_impact.ingest_coverage(graph, coverage, complete=complete, unmeasured=[] if case else [one],
                                measured=[one] if case else [], skipped_cases=[one + case] if case else [])
    assert T + "TestRan::" + name in _selected(graph)


def test_a_case_passing_in_one_class_does_not_clear_the_others(graph, project):
    """TestSkipped's `bb` skipped after running code. TestRan's `bb` passes, then TestSkipped runs again,
    skipping `bb` before any code: it is still pending."""
    ran, late = T + "TestRan::test_late", T + "TestSkipped::test_late"
    lines = {"lib.py": {2}}
    test_impact.ingest_coverage(graph, {ran + "[bb]": lines}, measured=[ran])
    test_impact.ingest_coverage(graph, {late + "[a]": lines}, measured=[late], skipped_cases=[late + "[bb]"])
    assert late in _selected(graph)


def test_a_recording_from_before_the_ids_were_kept_marks_every_class(graph, project):
    graph.query("MATCH (t:Entity) REMOVE t._skipped_ids")
    assert set(_selected(graph)) == WHOLE | LATE
