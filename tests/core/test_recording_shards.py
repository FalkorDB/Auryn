"""A suite recorded in shards (issue #1232): each shard's `coverage collect --save DIR` writes its
recording to files, and `coverage collect --merge DIR...` ingests them into the same graph one full
`coverage collect` writes. Real pytest runs in a temp project, split by marker."""

from __future__ import annotations

import gzip
import json
import os
import textwrap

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
"""

CONFTEST = """\
    import pytest

    from pkg import lib


    @pytest.fixture
    def shared():
        return lib.shared()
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
    covers = {(_name(s), _name(d)) for s, d, _ in b["edges"]}
    # fixture users, the child process, and both shards' halves of the parametrized test survive
    assert {("test_fast", "shared"), ("test_slow", "shared"), ("test_child", "child"),
            ("test_case", "case"), ("test_case", "big"), ("test_slow", "slow")} <= covers, covers
    tests = {_name(nid): p for nid, p in b["nodes"].items() if p.get("is_test")}
    assert set(tests) >= {"test_fast", "test_child", "test_skipped", "test_fails", "test_case", "test_slow",
                          "test_slow_alone"}
    assert tests["test_skipped"].get("last_skipped"), tests["test_skipped"]
    assert tests["test_fast"]["test_secs"]
    # the parametrized test's cases ran in both shards: its time is theirs added up
    saved = [recording.load(d).collected for d in dirs]
    assert "tests/test_fast.py::test_case" in recording.merge([recording.load(d) for d in dirs]).durations
    assert all("tests/test_fast.py::test_case" in c.durations for c in saved)

    # a shard's tests only: the other shard's are no longer listed; its own are fine
    _collect(monkeypatch, root, merged, "--merge", dirs[0])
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
    (tmp_path / "killed" / (recording.FILE + ".part")).write_bytes(b"\x1f\x8b")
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


def test_the_saved_file_is_compact_deterministic_and_has_forward_slashes(tmp_path):
    """Paths saved on Windows (a `\\` separator) read back with `/`; the same recording saves to
    the same bytes; lines are ranges."""
    c = test_collect.Collected(
        listed=["tests/t.py::test_b", "tests/t.py::test_a"], measured=["tests/t.py::test_a"],
        coverage={"tests/t.py::test_a": {"pkg\\lib.py": {1, 2, 3, 7}, "pkg/x.py": set()}},
        everywhere={"pkg\\lib.py": {10, 11}}, durations={"tests/t.py::test_a": 0.25},
        unrecorded=["tests/t.py::test_a"], commands=["pytest b", "pytest a"])
    p1 = recording.save(str(tmp_path / "one"), recording.Saved(collected=c, commit="c" * 40, clean=True))
    p2 = recording.save(str(tmp_path / "two"), recording.Saved(collected=c, commit="c" * 40, clean=True))
    assert open(p1, "rb").read() == open(p2, "rb").read()
    doc = json.loads(gzip.open(p1).read())
    assert doc["collected"]["coverage"]["tests/t.py::test_a"] == {"pkg/lib.py": "1-3,7", "pkg/x.py": ""}
    assert doc["collected"]["listed"] == ["tests/t.py::test_a", "tests/t.py::test_b"]
    back = recording.load(str(tmp_path / "one"))
    assert back.collected.coverage == {"tests/t.py::test_a": {"pkg/lib.py": {1, 2, 3, 7}, "pkg/x.py": set()}}
    assert back.collected.everywhere == {"pkg/lib.py": {10, 11}} and back.clean and back.commit == "c" * 40
    assert back.collected.commands == ["pytest b", "pytest a"] and back.collected.durations == c.durations


def test_merge_rules():
    def shard(**kw):
        return recording.Saved(collected=test_collect.Collected(**kw))

    a = shard(listed=["t.py::test_p[1]", "t.py::test_x", "t.py::test_dup"], measured=["t.py::test_x"],
              unmeasured=["t.py::test_y"], coverage={"t.py::test_dup": {"a.py": {1}}},
              durations={"t.py::test_p": 1.0, "t.py::test_x": 2.0, "t.py::test_dup": 3.0, "t.py::test_half": 1.0},
              everywhere={"a.py": {1}}, failed=["t.py::test_f"])
    b = shard(listed=["t.py::test_p[2]", "t.py::test_y", "t.py::test_dup", "t.py::test_half[2]"],
              measured=["t.py::test_y"], coverage={"t.py::test_dup": {"a.py": {2}, "b.py": {5}}},
              durations={"t.py::test_p": 0.5, "t.py::test_dup": 4.0}, everywhere={"a.py": {3}},
              failed=["t.py::test_f"])
    m = recording.merge([a, b])
    assert m.listed == sorted({*a.collected.listed, *b.collected.listed})
    assert m.unmeasured == [] and m.measured == ["t.py::test_x", "t.py::test_y"]  # measured where it ran
    assert m.coverage == {"t.py::test_dup": {"a.py": {1, 2}, "b.py": {5}}}
    assert m.everywhere == {"a.py": {1, 3}} and m.failed == ["t.py::test_f"]
    # split cases add up; a test both shards ran takes the longer; a case listed but not timed: unknown
    assert m.durations == {"t.py::test_p": 1.5, "t.py::test_x": 2.0, "t.py::test_dup": 4.0}
    assert recording.merge([a, b]) == recording.merge([b, a])  # order-free
    # a case both list: only a shard that listed and timed every case of the test times it
    c = shard(listed=["t.py::test_o[1]"], durations={"t.py::test_o": 1.0})
    d = shard(listed=["t.py::test_o[1]", "t.py::test_o[2]"])
    assert "t.py::test_o" not in recording.merge([c, d]).durations
    d.collected.durations = {"t.py::test_o": 0.5}
    assert recording.merge([c, d]).durations["t.py::test_o"] == 0.5
    with pytest.raises(ValueError, match="its run failed"):
        recording.merge([a, shard(errors=["pytest: boom"])])


def test_find_takes_a_folder_of_shard_folders(tmp_path):
    recording.save(str(tmp_path / "s" / "one"), recording.Saved(collected=test_collect.Collected()))
    assert recording.find([str(tmp_path / "s")]) == [str(tmp_path / "s" / "one")]
    # a folder and its file, or a parent and the shard: one recording, read once
    file = os.path.join(str(tmp_path / "s" / "one"), recording.FILE)
    assert len(recording.find([str(tmp_path / "s"), file, str(tmp_path / "s" / "one")])) == 1
    # a rerun into the same folder first drops the earlier recording: one that dies leaves none
    recording.discard(str(tmp_path / "s" / "one"))
    with pytest.raises(ValueError, match="no saved recording"):
        recording.load(str(tmp_path / "s" / "one"))
