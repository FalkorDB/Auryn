"""A suite recorded in shards (issue #1232): each shard's `coverage collect --save DIR` writes its
recording to files, and `coverage collect --merge DIR...` ingests them into the same graph one full
`coverage collect` writes. Real pytest runs in a temp project, split by marker."""

from __future__ import annotations

import json
import os
import textwrap
import xml.etree.ElementTree as ET

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, recording, test_collect
from auryn.core.graph_client import GraphWriter

LIB = """\
    import os

    SETTING = os.environ.get("X", "1")  # import-time code


    def shared():
        return 1


    def fast(x):
        return x + 1


    def slow(x):
        return x * 2


    def child():
        return "child"


    def case(n):
        if n > 1:
            return big()
        return "small"


    def big():  # only one parameter case runs it
        return "big"


    def slow_setup():  # a session fixture's: only the slow tests use it
        return "slow"
"""

CONFTEST = """\
    import pytest

    from pkg import lib


    @pytest.fixture
    def shared():
        return lib.shared()


    @pytest.fixture(scope="session")
    def slow_env():
        return lib.slow_setup()


    @pytest.fixture(autouse=True)
    def _slow(request):  # every test of the slow shard uses it, no other test
        if request.node.get_closest_marker("slow"):
            request.getfixturevalue("slow_env")
"""

TEST_FAST = """\
    import subprocess
    import sys

    import pytest

    from pkg import lib


    def test_fast(shared):
        assert lib.fast(shared) == 2


    def test_child():
        out = subprocess.run([sys.executable, "-c", "from pkg import lib; print(lib.child())"],
                             capture_output=True, text=True, check=True)
        assert out.stdout.strip() == "child"


    def test_skipped():
        pytest.skip("not here")
        lib.fast(1)


    def test_fails():
        assert lib.fast(1) == 3


    @pytest.mark.parametrize("n", [1, pytest.param(2, marks=pytest.mark.slow)])
    def test_case(n):
        assert lib.case(n)


    @pytest.mark.parametrize("n", [1, pytest.param(3, marks=pytest.mark.slow)])
    def test_late(n):  # its slow case runs code, then skips
        assert lib.case(n)
        if n > 2:
            pytest.skip("too big")
        assert lib.fast(n)
"""

TEST_SLOW = """\
    import pytest

    from pkg import lib


    @pytest.mark.slow
    def test_slow(shared):
        assert lib.slow(shared) == 2


    @pytest.mark.slow
    def test_slow_alone():
        assert lib.slow(2) == 4
"""

SHARDS = {"slow": "-m slow", "rest": "-m 'not slow'"}


def _project(tmp_path):
    root = tmp_path / "proj"
    files = {"pytest.ini": "[pytest]\nmarkers =\n    slow: slow tests\n", "pkg/__init__.py": "", "pkg/lib.py": LIB,
             "tests/__init__.py": "", "tests/conftest.py": CONFTEST, "tests/test_fast.py": TEST_FAST,
             "tests/test_slow.py": TEST_SLOW}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("base", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return root


def _collect(monkeypatch, root, graph, *args, addopts=None, code=0):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    if addopts is None:
        monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_ADDOPTS", addopts)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "1", *args]
                             if "--merge" not in args else ["coverage", "collect", "--path", str(root), *args])
    assert code is None or res.exit_code == code, (res.output, repr(res.exception))
    return res


def _snapshot(graph) -> dict:
    """What a recording wrote: every node's properties (a test's time by whether it has one: two runs
    don't take the same time), and every COVERS edge with its properties."""
    nodes = {}
    for nid, props in graph.ro_query("MATCH (n) WHERE n.id IS NOT NULL RETURN n.id, properties(n)").result_set:
        props = dict(props)
        if "test_secs" in props:
            props["test_secs"] = props["test_secs"] is not None
        nodes[nid] = props
    edges = sorted((s, d, json.dumps(dict(p), sort_keys=True)) for s, d, p in graph.ro_query(
        "MATCH (s)-[r:COVERS]->(d) RETURN s.id, d.id, properties(r)").result_set)
    return {"nodes": nodes, "edges": edges}


def _name(node_id: str) -> str:
    return node_id.split("(")[0].rsplit(".", 1)[-1]


def _other_graph(graph, falkordb_connection, request):
    from uuid import uuid4

    g = type(graph)(falkordb_connection.select_graph(f"ingestor_test_{uuid4().hex}"))
    request.addfinalizer(lambda: g.delete())
    return g


def _ingest(graph, root):
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")


@pytest.fixture
def need_cov():
    pytest.importorskip("pytest_cov")


def test_save_and_merge_write_the_graph_one_full_collect_writes(need_cov, monkeypatch, graph, falkordb_connection,
                                                               request, tmp_path):
    root = _project(tmp_path)
    full, merged = graph, _other_graph(graph, falkordb_connection, request)
    for g in (full, merged):
        _ingest(g, root)
    out = _collect(monkeypatch, root, full)
    assert "1 failed" in out.output
    dirs = []
    for name, opts in SHARDS.items():
        dirs.append(str(tmp_path / "shards" / name))
        out = _collect(monkeypatch, root, merged, "--save", dirs[-1], addopts=opts)
        assert "saved to" in out.output
    assert merged.ro_query("MATCH (t) WHERE t.is_test = true RETURN count(t)").result_set[0][0] == 0  # untouched
    _collect(monkeypatch, root, merged, "--merge", str(tmp_path / "shards"))  # a folder of shard folders
    a, b = _snapshot(full), _snapshot(merged)
    assert a["edges"] == b["edges"]
    assert a["nodes"] == b["nodes"]
    # the parametrized test's per-case marks (#1229): the cases it measured, and the edge to the
    # function only one case (run in the other shard) reaches says which
    only = {(_name(s), _name(d)): json.loads(p)["_only"] for s, d, p in b["edges"] if "_only" in json.loads(p)}
    assert ("test_case", "big") in only, b["edges"]
    assert any(p.get("_cases") for nid, p in b["nodes"].items() if _name(nid) == "test_case")
    covers = {(_name(s), _name(d)) for s, d, _ in b["edges"]}
    # fixture users, the child process, and both shards' halves of the parametrized test survive
    assert {("test_fast", "shared"), ("test_slow", "shared"), ("test_child", "child"),
            ("test_case", "case"), ("test_case", "big"), ("test_slow", "slow"), ("test_slow", "slow_setup")} <= covers, covers
    tests = {_name(nid): p for nid, p in b["nodes"].items() if p.get("is_test")}
    assert set(tests) >= {"test_fast", "test_child", "test_skipped", "test_fails", "test_case", "test_slow",
                          "test_slow_alone"}
    assert tests["test_skipped"].get("last_skipped"), tests["test_skipped"]
    # a case skipped after running code, in the other shard: credited by case, and marked (#1238)
    assert (tests["test_late"].get("_cases"), tests["test_late"].get("_skipped_cases")) == (["1", "3"], ["3"])
    assert not tests["test_late"].get("last_skipped") and ("test_late", "big") in only
    assert tests["test_fast"]["test_secs"]
    # the parametrized test's cases ran in both shards: its time is theirs added up
    saved = [recording.load(d).collected for d in dirs]
    # the session fixture every test of the slow shard used is that shard's suite-wide code, yet
    # (asserted above) the merged graph credits it to its users, as the full collect does
    assert saved[0].fixture_everywhere and not saved[1].fixture_everywhere
    assert "tests/test_fast.py::test_case" in recording.merge([recording.load(d) for d in dirs]).durations
    assert all("tests/test_fast.py::test_case" in c.durations for c in saved)

    from auryn.core import test_impact

    assert test_impact.coverage_commit(merged, None)  # clean shards, clean checkout: HEAD's
    # a shard's tests only: the other shard's are no longer listed; its own are fine. Merged in a
    # checkout with uncommitted changes, the coverage is no commit's
    (root / "pkg" / "new.py").write_text("x = 1\n")
    _collect(monkeypatch, root, merged, "--merge", dirs[0])
    assert test_impact.coverage_commit(merged, None) is None
    tests = {_name(nid) for nid, p in _snapshot(merged)["nodes"].items() if p.get("is_test")}
    assert {"test_slow", "test_slow_alone", "test_case"} <= tests and "test_fast" not in tests


def test_shards_of_an_incremental_rerecording_update_only_their_tests(need_cov, monkeypatch, graph,
                                                                     falkordb_connection, request, tmp_path):
    """`--tests` (the tests a push needs) in each shard, then a merge: the same graph as one
    `coverage collect --tests` -- only those tests re-recorded, the suite's list kept whole."""
    root = _project(tmp_path)
    single, merged = graph, _other_graph(graph, falkordb_connection, request)
    for g in (single, merged):
        _ingest(g, root)
        _collect(monkeypatch, root, g)
    (root / "pkg" / "lib.py").write_text(textwrap.dedent(LIB).replace("return x * 2", "return x + x"))
    head = _commit(root, "slow differently")
    for g in (single, merged):
        _ingest(g, root)
    asked = tmp_path / "tests.txt"
    asked.write_text("tests/test_slow.py::test_slow\ntests/test_fast.py::test_fast\n")
    out = _collect(monkeypatch, root, single, "--tests", str(asked))
    assert "0 tests no longer listed" in out.output
    for name, opts in SHARDS.items():
        _collect(monkeypatch, root, merged, "--tests", str(asked), "--save", str(tmp_path / "s" / name),
                 addopts=opts)
    out = _collect(monkeypatch, root, merged, "--merge", str(tmp_path / "s" / "slow"),
                   "--merge", str(tmp_path / "s" / "rest"))
    assert "0 tests no longer listed" in out.output, out.output
    assert _snapshot(single) == _snapshot(merged)
    assert recording.load(str(tmp_path / "s" / "slow")).commit == head


def _commit(root, msg):
    repo = git.Repo(str(root))
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def test_a_shard_that_failed_stops_the_merge(need_cov, monkeypatch, graph, tmp_path):
    root = _project(tmp_path)
    _ingest(graph, root)
    good, bad = str(tmp_path / "good"), str(tmp_path / "bad")
    _collect(monkeypatch, root, graph, "--save", good, addopts=SHARDS["rest"])
    out = _collect(monkeypatch, root, graph, "--save", bad, addopts="-m slow -p no_such_plugin_1232", code=1)
    assert "saved with its errors" in out.output
    out = _collect(monkeypatch, root, graph, "--merge", good, "--merge", bad, code=1)
    assert "its run failed" in out.output and bad in out.output
    assert graph.ro_query("MATCH (t) WHERE t.is_test = true RETURN count(t)").result_set[0][0] == 0
    # a shard killed before it saved: its folder has no recording (or only the part being written)
    os.makedirs(tmp_path / "killed")
    for name in recording.FILES:  # killed while writing the sidecar, the last file
        (tmp_path / "killed" / name).write_text("x")
    os.replace(tmp_path / "killed" / recording.SIDECAR, tmp_path / "killed" / (recording.SIDECAR + ".part"))
    out = _collect(monkeypatch, root, graph, "--merge", good, "--merge", str(tmp_path / "killed"), code=1)
    assert "no saved recording" in out.output and "killed" in out.output
    # a folder of shard folders with one unfinished
    for d in ("a", "b"):
        os.makedirs(tmp_path / "all" / d)
    recording.save(str(tmp_path / "all" / "a"), recording.load(good))
    out = _collect(monkeypatch, root, graph, "--merge", str(tmp_path / "all"), code=1)
    assert "no saved recording" in out.output and os.path.join("all", "b") in out.output


def test_merge_refuses_shards_of_different_commits_or_selections(monkeypatch, graph, tmp_path):
    c = test_collect.Collected(listed=["t.py::test_a"], coverage={"t.py::test_a": {}})
    recording.save(str(tmp_path / "a"), recording.Saved(collected=c, commit="1" * 40))
    recording.save(str(tmp_path / "b"), recording.Saved(collected=c, commit="2" * 40))
    recording.save(str(tmp_path / "c"), recording.Saved(collected=c, commit="1" * 40, subset=True))
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (tmp_path, graph, None))
    for other, why in (("b", "different commits"), ("c", "different selections")):
        res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(tmp_path), "--merge",
                                           str(tmp_path / "a"), "--merge", str(tmp_path / other)])
        assert res.exit_code != 0 and why in res.output, res.output
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--merge", str(tmp_path / "a"), "--tests", "-"])
    assert res.exit_code != 0 and "--merge runs nothing" in res.output
    # shards of another commit than the checkout's: their lines are not this code's
    repo = git.Repo.init(str(tmp_path / "repo"), initial_branch="main")
    repo.index.commit("x", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(tmp_path / "repo"), "--merge",
                                       str(tmp_path / "a")])
    assert res.exit_code != 0 and "this checkout is at" in res.output, res.output


def test_the_saved_files_are_standard_and_read_back_whole(tmp_path):
    """coverage.py's data file (a context per test, the empty one for import-time code) and JUnit XML
    (each run's time and outcome), read by coverage.py itself; the sidecar keeps the rest. Paths
    with this system's separator (`\\` on Windows) are saved with `/`; the same recording saves the same
    JUnit report and sidecar."""
    from coverage import CoverageData

    c = test_collect.Collected(
        listed=["tests/t.py::test_b", "tests/t.py::test_a", "tests/t.py::test_p[1]", "tests/t.py::test_p[2]"],
        measured=["tests/t.py::test_a", "tests/t.py::test_p"], unmeasured=["tests/t.py::test_b"],
        coverage={"tests/t.py::test_a": {os.path.join("pkg", "lib.py"): {1, 2, 3, 7}, "pkg/x.py": set()},
                  "tests/t.py::test_p[1]": {"pkg/lib.py": {9}}, "tests/t.py::test_b": {}},
        everywhere={os.path.join("pkg", "lib.py"): {10, 11}}, failed=["tests/t.py::test_p[2]"],
        timing={"pytest": (["tests/t.py::test_a", "tests/t.py::test_b", "tests/t.py::test_p[1]", "tests/t.py::test_p[2]"],
                           [("tests/t.py::test_a", 0.25), ("tests/t.py::test_p[1]", 0.5)])},
        unrecorded=["tests/t.py::test_a"])
    c.durations = test_collect._family_times(*c.timing["pytest"])
    one = recording.save(str(tmp_path / "one"), recording.Saved(collected=c, commit="c" * 40, clean=True))
    two = recording.save(str(tmp_path / "two"), recording.Saved(collected=c, commit="c" * 40, clean=True))
    for name in (recording.JUNIT, recording.SIDECAR):
        assert open(os.path.join(one, name), "rb").read() == open(os.path.join(two, name), "rb").read()
    data = CoverageData(os.path.join(one, recording.COVERAGE))
    data.read()
    assert sorted(data.measured_files()) == ["pkg/lib.py"]
    assert data.contexts_by_lineno("pkg/lib.py")[10] == [""] and data.contexts_by_lineno("pkg/lib.py")[9] == [
        "tests/t.py::test_p[1]"]
    cases = {tc.get("name"): tc for tc in ET.parse(os.path.join(one, recording.JUNIT)).iter("testcase")}
    assert cases["tests/t.py::test_a"].get("time") == "0.25" and cases["tests/t.py::test_b"].find("skipped") is not None
    assert cases["tests/t.py::test_p[2]"].find("failure") is not None
    side = json.load(open(os.path.join(one, recording.SIDECAR)))
    assert side["no_lines"] == ["tests/t.py::test_b"] and "coverage" not in side
    back = recording.load(one).collected
    assert back.coverage == {"tests/t.py::test_a": {"pkg/lib.py": {1, 2, 3, 7}},
                             "tests/t.py::test_p[1]": {"pkg/lib.py": {9}}, "tests/t.py::test_b": {}}
    assert back.everywhere == {"pkg/lib.py": {10, 11}} and back.durations == c.durations == {"tests/t.py::test_a": 0.25}
    for name in ("listed", "measured", "unmeasured", "failed", "unrecorded"):
        assert sorted(getattr(back, name)) == sorted(getattr(c, name)), name
    assert {k: (sorted(r), sorted(t)) for k, (r, t) in back.timing.items()} == {
        k: (sorted(r), sorted(t)) for k, (r, t) in c.timing.items()}


def _shard(tmp_path, name, **kw):
    """A shard saved and read back: what `--merge` reads."""
    return recording.load(recording.save(str(tmp_path / name), recording.Saved(collected=test_collect.Collected(**kw))))


def test_merge_rules(tmp_path):
    a = _shard(tmp_path, "a", listed=["t.py::test_p[1]", "t.py::test_x", "t.py::test_dup"], measured=["t.py::test_x"],
               unmeasured=["t.py::test_y"], coverage={"t.py::test_dup": {"a.py": {1}}}, everywhere={"a.py": {1}},
               failed=["t.py::test_f"], timing={"pytest": (["t.py::test_p[1]", "t.py::test_x", "t.py::test_dup"],
               [("t.py::test_p[1]", 1.0), ("t.py::test_x", 2.0), ("t.py::test_dup", 3.0)])})
    b = _shard(tmp_path, "b", listed=["t.py::test_p[2]", "t.py::test_y", "t.py::test_dup", "t.py::test_h[2]"],
               measured=["t.py::test_y"], coverage={"t.py::test_dup": {"a.py": {2}, "b.py": {5}}},
               everywhere={"a.py": {3}}, failed=["t.py::test_f"],
               timing={"pytest": (["t.py::test_p[2]", "t.py::test_dup", "t.py::test_h[1]", "t.py::test_h[2]"],
                                  [("t.py::test_p[2]", 0.5), ("t.py::test_dup", 4.0), ("t.py::test_h[1]", 1.0)])})
    dirs = [a.where, b.where]
    m = recording.merge([a, b], dirs=dirs)
    assert m.listed == sorted({*a.collected.listed, *b.collected.listed})
    assert m.unmeasured == [] and m.measured == ["t.py::test_x", "t.py::test_y"]  # measured where it ran
    assert m.coverage["t.py::test_dup"] == {"a.py": {1, 2}, "b.py": {5}}  # combined by coverage.py
    assert m.everywhere == {"a.py": {1, 3}} and m.failed == ["t.py::test_f"]
    # split cases add up; a case both shards ran counts once, the longer run; a case run untimed: unknown
    assert m.durations == {"t.py::test_p": 1.5, "t.py::test_x": 2.0, "t.py::test_dup": 4.0}
    assert m == recording.merge([b, a], dirs=dirs[::-1])  # order-free
    assert m.coverage == recording.merge([a, b]).coverage  # coverage.py's combine == the in-memory union
    with pytest.raises(ValueError, match="its run failed"):
        recording.merge([a, _shard(tmp_path, "c", errors=["pytest: boom"])])
    # two runners timing one id: each its own time, the last runner's kept, as in one run
    two = _shard(tmp_path, "two", listed=["t.py::test_z"], timing={"one": (["t.py::test_z"], [("t.py::test_z", 1.0)]),
                                                                    "two": (["t.py::test_z"], [("t.py::test_z", 2.0)])})
    assert two.collected.durations == {"t.py::test_z": 2.0}
    # a test one shard skipped whole (its bare id) and another ran a case of: recorded by its case
    s1 = _shard(tmp_path, "s1", listed=["t.py::test_q[1]"], unmeasured=["t.py::test_q"], coverage={"t.py::test_q": {}})
    s2 = _shard(tmp_path, "s2", listed=["t.py::test_q[2]"], measured=["t.py::test_q"],
                coverage={"t.py::test_q[2]": {"a.py": {1}}})
    assert set(recording.merge([s1, s2], dirs=[s1.where, s2.where]).coverage) == {"t.py::test_q[2]"}
    # fixture code every test of one shard used: theirs; of every shard: the suite's
    f1 = _shard(tmp_path, "f1", listed=["t.py::test_1"], coverage={"t.py::test_1": {"a.py": {1}}},
                everywhere={"f.py": {5, 6}, "imp.py": {1}}, fixture_everywhere={"f.py": {5, 6}})
    f2 = _shard(tmp_path, "f2", listed=["u.py::test_2"], coverage={"u.py::test_2": {"a.py": {2}}},
                everywhere={"f.py": {6}}, fixture_everywhere={"f.py": {6}})
    m = recording.merge([f1, f2], dirs=[f1.where, f2.where])
    assert m.everywhere == {"f.py": {6}, "imp.py": {1}} and m.fixture_everywhere == {"f.py": {6}}
    assert m.coverage["t.py::test_1"] == {"a.py": {1}, "f.py": {5}} and m.coverage["u.py::test_2"] == {"a.py": {2}}


def test_junit_marks_skipped_tests_of_runners_that_time_none(tmp_path):
    """A JVM runner times no test: its skipped tests are still <skipped> in the JUnit report."""
    one = recording.save(str(tmp_path / "j"), recording.Saved(collected=test_collect.Collected(
        listed=["A.java::A::t"], unmeasured=["A.java::A::t"], coverage={"A.java::A::t": {}})))
    (tc,) = ET.parse(os.path.join(one, recording.JUNIT)).iter("testcase")
    assert tc.find("skipped") is not None
    # a coverage file cut to nothing is refused, not read as no coverage
    open(os.path.join(one, recording.COVERAGE), "w").close()
    with pytest.raises(ValueError, match="empty"):
        recording.load(one)


def test_save_refuses_an_empty_folder_name(monkeypatch, graph, tmp_path):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (tmp_path, graph, None))
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(tmp_path), "--save", ""])
    assert res.exit_code != 0 and "--save needs a folder" in res.output


def test_find_takes_a_folder_of_shard_folders(tmp_path):
    recording.save(str(tmp_path / "s" / "one"), recording.Saved(collected=test_collect.Collected()))
    assert recording.find([str(tmp_path / "s")]) == [str(tmp_path / "s" / "one")]
    # a folder and one of its files, or a parent and the shard: one recording, read once
    file = os.path.join(str(tmp_path / "s" / "one"), recording.SIDECAR)
    assert len(recording.find([str(tmp_path / "s"), file, str(tmp_path / "s" / "one")])) == 1
    # a rerun into the same folder first drops the earlier recording: one that dies leaves none
    recording.discard(str(tmp_path / "s" / "one"))
    with pytest.raises(ValueError, match="no saved recording"):
        recording.load(str(tmp_path / "s" / "one"))


def test_import_time_code_a_fixture_also_runs_stays_every_tests(tmp_path):
    """A line run at import and by a fixture every test used: import-time code, every test's in any
    merge -- only lines nothing but the fixture ran are marked as fixture code (`promoted`)."""
    from auryn.core import test_impact

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "lib.py").write_text("X = 1\ninit = 2\nonly_fixture = 3\n")
    ctx, test = "t.py::test_a|setup", "t.py::test_a"
    cov = tmp_path / "cov.json"
    cov.write_text(json.dumps({"files": {str(tmp_path / "pkg" / "lib.py"): {"contexts": {
        "1": [""], "2": ["", ctx], "3": [ctx]}}}}))
    everywhere: dict[str, set[int]] = {}
    promoted: dict[str, set[int]] = {}
    test_impact.read_pytest_json(str(cov), str(tmp_path), everywhere=everywhere, fixtures={ctx: ("f", {test})},
                                 listed=[test], promoted=promoted)
    assert {2, 3} <= everywhere["pkg/lib.py"] and promoted == {"pkg/lib.py": {3}}


def test_state_dependent_lines_are_saved_and_merged(tmp_path):
    """A dotnet runner's `state_lines` survive saving, and shards' combine: a class in one shard
    that created a shared store credits a class of another shard that found it."""
    a = _shard(tmp_path, "a", listed=["T/A.cs::First"], coverage={"T/A.cs::First": {"s.cs": {1, 2, 3}}},
               state_lines={"T/A.cs::First": {"s.cs": {2, 3}}})
    b = _shard(tmp_path, "b", listed=["T/B.cs::Later"], coverage={"T/B.cs::Later": {"s.cs": {1, 2}}})
    assert a.collected.state_lines == {"T/A.cs::First": {"s.cs": {2, 3}}}
    assert "|state|T/A.cs::First" not in a.collected.coverage
    for m in (recording.merge([a, b], dirs=[a.where, b.where]), recording.merge([a, b])):
        assert m.state_lines == {"T/A.cs::First": {"s.cs": {2, 3}}} and set(m.coverage) == {"T/A.cs::First", "T/B.cs::Later"}
        assert test_collect.credit_state_dependent(m) == 1 and m.coverage["T/B.cs::Later"] == {"s.cs": {1, 2, 3}}


def test_subset_shards_that_together_ran_every_listed_test_merge_as_a_whole_run():
    """A runner too slow for one job splits its tests between shards (`--tests`, one list each):
    merged, they are one whole run when every listed test was recorded in a shard of its runners; a
    case left out, or a test another runner ran, is not."""
    def shard(runners, **kw):
        return recording.Saved(collected=test_collect.Collected(**kw), runners=runners, subset=True)

    listed = ["T/A.cs::A", "T/B.cs::B", "t.py::test_p[1]", "t.py::test_s", "t.py::test_m"]
    one = shard(["r"], listed=listed, coverage={"T/A.cs::A": {"a.cs": {1}}, "t.py::test_p[1]": {}})
    two = shard(["r"], listed=listed, failed=["T/B.cs::B"], unmeasured=["t.py::test_s"], measured=["t.py::test_m"])
    assert cli._recorded_whole([one, two])
    assert not cli._recorded_whole([one])
    # a skipped case's family mark doesn't stand for its other cases
    part = shard(["r"], listed=["t.py::test_p[1]", "t.py::test_p[2]"], unmeasured=["t.py::test_p"],
                 skipped_cases=["t.py::test_p[1]"])
    assert not cli._recorded_whole([part])
    # two runners list A and B: one ran A, the other B -- neither ran both
    sqlite = shard(["sqlite"], listed=["T/A.cs::A", "T/B.cs::B"], coverage={"T/A.cs::A": {}})
    server = shard(["server"], listed=["T/A.cs::A", "T/B.cs::B"], coverage={"T/B.cs::B": {}})
    assert not cli._recorded_whole([sqlite, server])
    assert not cli._recorded_whole([shard(["r"])])
