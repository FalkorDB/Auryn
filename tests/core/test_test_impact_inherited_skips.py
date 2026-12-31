"""A test method several classes inherit is one node with a runner id per class. One class skipping it
marks that id to run on every change, not the classes it ran under. Real pytest recordings."""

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
    def test_case(self, word):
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
SKIPPED = {T + "TestSkipped::test_whole", T + "TestSkipped::test_case"}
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
    assert _selected(graph) == {t: WHY for t in SKIPPED}
    assert set(_selected(graph, 6)) == SKIPPED | {T + "test_other"}
    # what the test runs changes: every class of it
    assert set(_selected(graph, 2)) == SKIPPED | {T + "TestRan::test_whole", T + "TestRan::test_case"}


def test_a_recording_that_runs_it_clears_the_mark(graph, project, monkeypatch):
    _record(graph, project, monkeypatch, run_all=True)
    assert _selected(graph) == {}
    _record(graph, project, monkeypatch)
    assert set(_selected(graph)) == SKIPPED


def test_a_class_the_recording_never_saw_is_not_taken_to_have_run(graph, project):
    listed = [t for ids in test_impact._marked(graph, None) for t in ids]
    test_impact.mark_tests(graph, [*listed, T + "TestSkipped::test_whole"], str(project))
    assert set(_selected(graph)) == SKIPPED  # the same list: nothing new
    with open(os.path.join(project, "test_lib.py"), "a", encoding="utf-8") as fh:
        fh.write("\n\nclass TestNew(Base):\n    pass\n")
    ingest.ingest_directory(GraphWriter(graph), str(project), project_name="proj", deep="off", embed="off")
    test_impact.mark_tests(graph, [*listed, T + "TestNew::test_whole"], str(project))
    assert T + "TestNew::test_whole" in _selected(graph)


def test_the_marks_survive_a_resync(graph, project):
    snap = test_impact.snapshot_coverage(graph)
    graph.query("MATCH (t:Entity) WHERE t.is_test = true REMOVE t.is_test, t.test_ids, t.last_skipped, t._skipped_ids")
    assert _selected(graph) == {}
    test_impact.restore_coverage(graph, snap)
    assert set(_selected(graph)) == SKIPPED


def test_a_recording_from_before_the_ids_were_kept_marks_every_class(graph, project):
    graph.query("MATCH (t:Entity) REMOVE t._skipped_ids")
    assert set(_selected(graph)) == SKIPPED | {T + "TestRan::test_whole", T + "TestRan::test_case"}
