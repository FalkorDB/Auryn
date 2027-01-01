"""`auryn graph copy/expire/info/delete`, `AURYN_GRAPH` and `tests-for --merge-base`: the pieces a
CI job uses to give a pull request its own graph."""

from __future__ import annotations

import json
import subprocess
from uuid import uuid4

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, project, test_impact
from auryn.core.graph_client import GraphWriter


def _run(monkeypatch, conn, *args):
    monkeypatch.setattr(cli, "connect_client", lambda cfg: conn)
    monkeypatch.setattr(cli, "_resolve_connection", lambda *a: None)
    res = CliRunner().invoke(cli.cli, list(args))
    return res


def test_copy_expire_info_delete(monkeypatch, falkordb_connection):
    src, dst = f"g_main_{uuid4().hex[:8]}", f"g_pr_{uuid4().hex[:8]}"
    falkordb_connection.select_graph(src).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'abc'})")
    try:
        res = _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst, "--expire", "1h")
        assert res.exit_code == 0, res.output
        info = json.loads(_run(monkeypatch, falkordb_connection, "graph", "info", dst, "--json").output)
        assert info["projects"] == [{"name": "repo", "commit": "abc", "copied_from": src, "copied_from_commit": "abc",
                                     "coverage_commit": None}]
        assert 3500 < info["expires_in"] <= 3600
        # the source keeps no expiry and no copy marks
        src_info = json.loads(_run(monkeypatch, falkordb_connection, "graph", "info", src, "--json").output)
        assert src_info["expires_in"] is None and src_info["projects"][0]["copied_from"] is None
        assert _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst).exit_code != 0  # exists
        assert _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst, "--replace").exit_code == 0
        assert _run(monkeypatch, falkordb_connection, "graph", "expire", dst, "2d").exit_code == 0
        assert json.loads(_run(monkeypatch, falkordb_connection, "graph", "info", dst, "--json").output)["expires_in"] > 86400
        assert _run(monkeypatch, falkordb_connection, "graph", "delete", dst).exit_code == 0
        assert dst not in falkordb_connection.list_graphs()
        assert _run(monkeypatch, falkordb_connection, "graph", "delete", dst).exit_code != 0
        assert _run(monkeypatch, falkordb_connection, "graph", "delete", dst, "--missing-ok").exit_code == 0
    finally:
        for g in (src, dst):
            if g in falkordb_connection.list_graphs():
                falkordb_connection.select_graph(g).delete()


def test_copy_replace_never_loses_the_target(monkeypatch, falkordb_connection):
    """--replace copies beside TARGET and renames over it: a copy that fails leaves TARGET as it was
    (and no stray graph); SOURCE == TARGET is refused, not deleted."""
    src, dst = f"g_main_{uuid4().hex[:8]}", f"g_pr_{uuid4().hex[:8]}"
    falkordb_connection.select_graph(src).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'new'})")
    falkordb_connection.select_graph(dst).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'old'})")
    conn = falkordb_connection.connection
    real = conn.execute_command

    def failing_copy(*args, **kw):
        if args[0] == "GRAPH.COPY":
            raise RuntimeError("out of memory")
        return real(*args, **kw)

    try:
        res = _run(monkeypatch, falkordb_connection, "graph", "copy", src, src, "--replace")
        assert res.exit_code != 0 and "same graph" in res.output
        assert src in falkordb_connection.list_graphs()
        monkeypatch.setattr(conn, "execute_command", failing_copy)
        assert _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst, "--replace").exit_code != 0
        monkeypatch.setattr(conn, "execute_command", real)
        assert sorted(g for g in falkordb_connection.list_graphs() if g.startswith(dst)) == [dst]
        assert falkordb_connection.select_graph(dst).query("MATCH (p:Project) RETURN p.commit_sha").result_set == [["old"]]
        res = _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst, "--replace")
        assert res.exit_code == 0, res.output
        assert sorted(g for g in falkordb_connection.list_graphs() if g.startswith(dst)) == [dst]
        assert falkordb_connection.select_graph(dst).query("MATCH (p:Project) RETURN p.commit_sha").result_set == [["new"]]
        # a NEW target whose stamping fails is not left half-made (no provenance, no expiry)
        new = f"{dst}_new"
        real_select = falkordb_connection.select_graph

        def failing_stamp(name):
            g = real_select(name)
            if name.startswith(new):
                g.query = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("timeout"))
            return g

        monkeypatch.setattr(falkordb_connection, "select_graph", failing_stamp)
        assert _run(monkeypatch, falkordb_connection, "graph", "copy", src, new).exit_code != 0
        monkeypatch.setattr(falkordb_connection, "select_graph", real_select)
        assert not [g for g in falkordb_connection.list_graphs() if g.startswith(new)]
    finally:
        for g in falkordb_connection.list_graphs():
            if g.startswith((src, dst)):
                falkordb_connection.select_graph(g).delete()


def test_staged_update_published_by_rename(monkeypatch, falkordb_connection):
    """Update main on the side and swap it in: the published graph is never half-updated, and the
    staging graph's copy marks and expiry don't follow it."""
    main, stage = f"g_main_{uuid4().hex[:8]}", f"g_stage_{uuid4().hex[:8]}"
    falkordb_connection.select_graph(main).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'old'})")
    try:
        assert _run(monkeypatch, falkordb_connection, "graph", "copy", main, stage, "--expire", "1h").exit_code == 0
        falkordb_connection.select_graph(stage).query("MATCH (p:Project) SET p.commit_sha = 'new'")
        assert _run(monkeypatch, falkordb_connection, "graph", "rename", stage, main).exit_code != 0  # exists
        res = _run(monkeypatch, falkordb_connection, "graph", "rename", stage, main, "--replace")
        assert res.exit_code == 0, res.output
        assert stage not in falkordb_connection.list_graphs()
        info = json.loads(_run(monkeypatch, falkordb_connection, "graph", "info", main, "--json").output)
        assert info == {"graph": main, "expires_in": None,
                        "projects": [{"name": "repo", "commit": "new", "copied_from": None, "copied_from_commit": None,
                                          "coverage_commit": None}]}
        assert _run(monkeypatch, falkordb_connection, "graph", "rename", stage, main).exit_code != 0  # no source
    finally:
        for g in (main, stage):
            if g in falkordb_connection.list_graphs():
                falkordb_connection.select_graph(g).delete()


def test_auryn_graph_pins_every_default(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_GRAPH", "pr-42")
    assert project.default_graph_name(tmp_path) == "pr-42"
    assert project.graph_name_for_repo("https://github.com/o/r.git") == "pr-42"
    assert cli._graph_of(tmp_path) == "pr-42"


def test_tests_for_from_the_merge_base(monkeypatch, graph, tmp_path):
    """main moved on after the branch left it: --merge-base selects for the branch's own change only."""
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    lib = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
    (root / "pkg" / "lib.py").write_text(lib)
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import a, b\n\n\ndef test_a():\n    a()\n\n\ndef test_b():\n    b()\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    actor = git.Actor("T", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("init", author=actor, committer=actor)
    repo.git.checkout("-b", "feature")
    (root / "pkg" / "lib.py").write_text(lib.replace("return 1", "return 10"))
    repo.git.commit("-am", "branch edits a", author="T <t@example.com>")
    repo.git.checkout("main")
    (root / "pkg" / "lib.py").write_text(lib.replace("return 2", "return 20"))
    repo.git.commit("-am", "main edits b", author="T <t@example.com>")
    repo.git.checkout("feature")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}},
                                         "tests/test_lib.py::test_b": {"pkg/lib.py": {6}}})
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--merge-base", "main", "--head", "HEAD"])
    assert res.exit_code == 0, res.output
    assert res.stdout.split() == ["tests/test_lib.py::test_a"]
    plain = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", "main", "--head", "HEAD"])
    assert sorted(plain.stdout.split()) == ["tests/test_lib.py::test_a", "tests/test_lib.py::test_b"]  # main's own change undone shows up too


def test_tests_for_writes_the_pytest_selection_plugin(monkeypatch, graph, tmp_path):
    """--pytest-plugin DIR: the plugin, the selection and its test files, for a job without Auryn
    (#1216); empty lists when every test must run."""
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    lib = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
    (root / "pkg" / "lib.py").write_text(lib)
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import a, b\n\n\ndef test_a():\n    a()\n\n\ndef test_b():\n    b()\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    base = repo.head.commit.hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}},
                                         "tests/test_lib.py::test_b": {"pkg/lib.py": {6}}})
    (root / "pkg" / "lib.py").write_text(lib.replace("return 1", "return 10"))
    repo.git.commit("-am", "edit a", author="T <t@example.com>")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    sel = tmp_path / "sel"
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD",
                                       "--pytest-plugin", str(sel)])
    assert res.exit_code == 0, res.output
    assert res.stdout.split() == ["tests/test_lib.py::test_a"]
    assert (sel / "auryn_tests.txt").read_text() == "tests/test_lib.py::test_a\n"
    assert (sel / "auryn_test_files.txt").read_text() == "tests/test_lib.py\n"
    assert "def pytest_collection_modifyitems" in (sel / "auryn_select.py").read_text()
    (root / "pyproject.toml").write_text("[project]\nname = 'r'\n")  # a build file: every test runs
    repo.git.add(A=True)
    repo.git.commit("-m", "build", author="T <t@example.com>")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD",
                                       "--pytest-plugin", str(sel)])
    assert res.exit_code == 3, res.output
    assert (sel / "auryn_tests.txt").read_text() == "" and (sel / "auryn_test_files.txt").read_text() == ""


def test_tests_for_reads_the_head_commit_not_the_checkout(monkeypatch, graph, tmp_path):
    """--base/--head: the new side is read from --head through git, whatever is checked out. An
    import added for a changed function selects only that function's tests, even with the old commit
    on disk; read from the disk, the import looked like module-level code and ran the file's tests."""
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    lib = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
    (root / "pkg" / "lib.py").write_text(lib)
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import a, b\n\n\ndef test_a():\n    a()\n\n\ndef test_b():\n    b()\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    base = repo.head.commit.hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}},
                                         "tests/test_lib.py::test_b": {"pkg/lib.py": {6}}})
    (root / "pkg" / "lib.py").write_text("import os\n\n\n" + lib.replace("return 1", "return len(os.sep)"))
    repo.git.commit("-am", "a uses os", author="T <t@example.com>")
    head = repo.head.commit.hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")  # the graph at head
    repo.git.checkout(base)  # the old side on disk
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head])
    assert res.exit_code == 0, res.output
    assert res.stdout.split() == ["tests/test_lib.py::test_a"]


def _repo(root):
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return repo


def _commit_all(repo, msg):
    repo.git.add(A=True)
    repo.git.commit("-m", msg, author="T <t@example.com>")
    return repo.head.commit.hexsha


def test_tests_for_diffs_from_the_commit_the_coverage_is_of(monkeypatch, graph, tmp_path):
    """The coverage was recorded at M0; main's M1 added f and its test, not recorded yet (or the
    branch was rebased onto it). A branch off M1 edits f: from M0, the coverage's commit, test_f is
    a new test and runs; from M1 it runs only because no coverage run measured f.py."""
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def a():\n    return 1\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import a\n\n\ndef test_a():\n    a()\n")
    repo = _repo(root)
    m0 = _commit_all(repo, "m0")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}}}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    assert test_impact.coverage_commit(graph) == m0
    (root / "pkg" / "f.py").write_text("def f():\n    return 1\n")
    (root / "tests" / "test_f.py").write_text("from pkg.f import f\n\n\ndef test_f():\n    f()\n")
    m1 = _commit_all(repo, "m1 adds f")
    repo.git.checkout("-b", "feature")
    (root / "pkg" / "f.py").write_text("def f():\n    return 2\n")
    pr = _commit_all(repo, "edit f")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")  # synced to the PR
    assert test_impact.coverage_commit(graph) == m0  # a sync leaves it alone
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", m1, "--head", pr, "--json"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert list(out["tests"]) == ["tests/test_f.py::test_f"] and out["diffed_from"] == m0 and not out["run_all"]
    # recorded at the base: diffs from it, as before
    test_impact.set_coverage_commit(graph, m1)
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", m1, "--head", pr,
                                                  "--json"]).stdout)
    # f.py was never measured (added after the coverage run): the test importing it still runs
    assert out["diffed_from"] == m1 and out["tests"] == {"tests/test_f.py::test_f": [
        "imports pkg/f.py, which no coverage run measured"]}
    # a commit this clone lacks: run everything rather than guess
    test_impact.set_coverage_commit(graph, "1" * 40)
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", m1, "--head", pr,
                                                  "--json"]).stdout)
    assert out["run_all"] and "doesn't have" in out["run_all_reason"]
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", m1, "--head", pr])
    assert res.exit_code == 3
    # --staged keeps the index as the new side when it diffs from the coverage's commit
    test_impact.set_coverage_commit(graph, m0)
    (root / "pkg" / "lib.py").write_text("def a():\n    return 3\n")
    repo.git.add("pkg/lib.py")
    (root / "pkg" / "lib.py").write_text("def a():\n    return 1\n")  # undone in the working tree only
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--staged", "--json"]).stdout)
    assert "tests/test_lib.py::test_a" in out["tests"] and out["diffed_from"] == m0


def _lib(*bodies, top=""):
    return top + "\n\n".join(f"def {name}(x):\n{body}" for name, body in bodies)


_BODIES = [(n, f"    y = x + {i}\n    return y\n") for i, n in enumerate("abcd")]


def _recorded(graph, tmp_path, monkeypatch, behind=0):
    """A repository whose graph and coverage (test_a runs a, ... test_d runs d) are of a commit
    `behind` ones ago; each since put lines above the functions."""
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    (root / "lib.py").write_text(_lib(*_BODIES))
    (root / "tests" / "test_lib.py").write_text("from lib import *\n\n\n" + "\n\n".join(
        f"def test_{n}():\n    assert {n}(0) == {i}\n" for i, n in enumerate("abcd")))
    repo = _repo(root)
    _commit_all(repo, "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {f"tests/test_lib.py::test_{n}": {"lib.py": {5 * i + 2, 5 * i + 3}}
                                         for i, n in enumerate("abcd")}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    assert test_impact.coverage_commit(graph)
    for i in range(behind):
        (root / "lib.py").write_text(f"# {i}\n" * 4 + (root / "lib.py").read_text())
        _commit_all(repo, f"later {i}")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root


def _sync(graph, root):
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")


def _tests_for(root, *args):
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json", *args])
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert not out["run_all"]
    return {t.rpartition("_")[2] for t in out["tests"]}, out, res.stderr


@pytest.mark.parametrize("behind", [0, 3])
@pytest.mark.parametrize("top", ["# one\n# two\n# three\n# four\n# five\n", "# one\n# two\n# three\n", "import os\n"])
def test_tests_for_an_edit_the_graph_is_not_synced_to(monkeypatch, graph, tmp_path, behind, top):
    """The graph's lines are of its last sync, the diff's of the edit. Lines added above c put its
    change on d's lines of the graph, or between two functions: d's test ran and c's didn't, or
    every test of the file did."""
    root = _recorded(graph, tmp_path, monkeypatch, behind)
    text = (root / "lib.py").read_text()
    (root / "lib.py").write_text(top + text.replace("y = x + 2", "y = 2 + x"))
    tests, out, err = _tests_for(root)
    assert tests == {"c"} and len(out["changed"]) == 1 and "isn't synced" not in err
    _sync(graph, root)  # the graph at the edit: the same selection
    assert _tests_for(root)[1] == out


def test_tests_for_lines_added_inside_a_function(monkeypatch, graph, tmp_path):
    root = _recorded(graph, tmp_path, monkeypatch)
    text = (root / "lib.py").read_text()
    text = text.replace("    y = x + 0\n", "    y = x + 0\n" + "    y += 0\n" * 6).replace("y = x + 3", "y = 3 + x")
    (root / "lib.py").write_text(text)
    assert _tests_for(root)[0] == {"a", "d"}


def test_tests_for_a_function_with_no_line_in_the_edit(monkeypatch, graph, tmp_path):
    """b is deleted, c renamed: the tests that ran them run, and neither is code no test runs."""
    root = _recorded(graph, tmp_path, monkeypatch, 3)
    a, b, c, d = _BODIES
    (root / "lib.py").write_text(_lib(a, d))
    tests, out, _ = _tests_for(root)
    assert tests >= {"b", "c"} and not out["uncovered"]
    (root / "lib.py").write_text("# one\n" * 7 + _lib(a, b, ("cc", c[1]), d))
    assert "c" in _tests_for(root)[0]


@pytest.mark.parametrize("synced", ["commit", "edit"])
def test_tests_for_a_function_a_sync_removed_since_the_coverage(monkeypatch, graph, tmp_path, synced):
    """b is deleted and c renamed with new code, then the graph is synced past that (#1342): it has
    neither any more, but their tests still call them -- they run, also after a later sync and a
    later edit of only d, and no longer once coverage is recorded again."""
    root = _recorded(graph, tmp_path, monkeypatch)
    repo = git.Repo(str(root))
    a, b, c, d = _BODIES
    (root / "lib.py").write_text(_lib(a, ("cc", "    y = x * 2\n    return y\n"), d))
    if synced == "commit":
        _commit_all(repo, "drop b, rename c")
    _sync(graph, root)
    assert _tests_for(root)[0] == {"b", "c"}
    (root / "lib.py").write_text((root / "lib.py").read_text().replace("y = x + 3", "y = 3 + x"))
    _commit_all(repo, "edit d")
    _sync(graph, root)
    assert _tests_for(root)[0] == {"b", "c", "d"}
    test_impact.ingest_coverage(graph, {f"tests/test_lib.py::test_{n}": {"tests/test_lib.py": {4 + 4 * i}}
                                         for i, n in enumerate("abcd")}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    assert not graph.ro_query("MATCH (t:Entity) WHERE t._gone_ran IS NOT NULL RETURN t.id").result_set


@pytest.mark.parametrize("synced", ["commit", "edit"])
def test_tests_for_a_class_renamed_in_a_hunk_with_a_new_function(monkeypatch, graph, tmp_path, synced):
    """C is renamed K, its methods' lines unchanged, and git puts the new header in one hunk with a
    new function above it (#1369): the hunk touches a function, but C's header is code outside
    every function, and test_c, which calls C().m, still runs once the graph is synced to it."""
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    (root / "lib.py").write_text("def a(x):\n    y = x + 0\n    return y\n\n\n"
                                 "class C:\n    def m(self, x):\n        y = x + 1\n        return y\n")
    (root / "tests" / "test_lib.py").write_text("from lib import *\n\n\ndef test_a():\n    assert a(0) == 0\n\n\n"
                                                "def test_c():\n    assert C().m(0) == 1\n")
    repo = _repo(root)
    _commit_all(repo, "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"lib.py": {2, 3}},
                                        "tests/test_lib.py::test_c": {"lib.py": {8, 9}}}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    text = (root / "lib.py").read_text()
    (root / "lib.py").write_text(text.replace("class C:\n", "def new(x):\n    return x\n\n\nclass K:\n"))
    if synced == "commit":
        _commit_all(repo, "rename C, add new")
    _sync(graph, root)
    assert "c" in _tests_for(root)[0]


@pytest.mark.parametrize("synced", [False, True])
def test_tests_for_a_class_header_a_deletion_removed(monkeypatch, graph, tmp_path, synced):
    """A.n, B's header and B.m are deleted: B.n's lines stay, unchanged, now A's (#1373). The hunk
    removing them touches functions, but B's header was code outside every function, and test_b_n,
    which calls B().n, still runs, with the graph synced to the edit or not."""
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    methods = "    def m(self, x):\n        y = x + {}\n        return y\n\n    def n(self, x):\n        return x{}\n"
    (root / "lib.py").write_text("class A:\n" + methods.format(1, " + 1") + "\n\nclass B:\n" + methods.format(2, ""))
    (root / "tests" / "test_lib.py").write_text("from lib import *\n" + "".join(
        f"\n\ndef test_{c.lower()}_{m}():\n    assert {c}().{m}(0) is not None\n" for c in "AB" for m in "mn"))
    repo = _repo(root)
    _commit_all(repo, "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a_m": {"lib.py": {3, 4}},
                                        "tests/test_lib.py::test_a_n": {"lib.py": {7}},
                                        "tests/test_lib.py::test_b_m": {"lib.py": {12, 13}},
                                        "tests/test_lib.py::test_b_n": {"lib.py": {16}}}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "lib.py").write_text("class A:\n" + methods.format(1, ""))  # A.m, then B.n
    if synced:
        _sync(graph, root)
    assert {"b_m", "b_n"} <= {t.split("::")[-1][5:] for t in _tests_for(root)[1]["tests"]}


def _imports_recorded(graph, tmp_path, monkeypatch, top):
    """lib.py imports `top`; a reads sep, b reads p, c and d neither; the coverage of each test is its function's body."""
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    bodies = [("a", "    return sep + x\n"), ("b", "    return p.join(x)\n"), ("c", "    return x\n"), ("d", "    return 2 * x\n")]
    (root / "lib.py").write_text(top + "\n\n" + _lib(*bodies))
    (root / "tests" / "test_lib.py").write_text("from lib import *\n\n\n" + "\n\n".join(
        f"def test_{n}():\n    assert {n}('') is not None\n" for n in "abcd"))
    repo = _repo(root)
    _commit_all(repo, "recorded")
    _sync(graph, root)
    first = len(top.split("\n")) + 2  # the first def
    test_impact.ingest_coverage(graph, {f"tests/test_lib.py::test_{n}": {"lib.py": {first + 4 * i + 1}}
                                         for i, n in enumerate("abcd")}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, repo


@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize("new_top, expected", [
    ("from os import sep\nfrom posixpath import path as p", {"b", "c"}),  # p rebound: b reads it
    ("from os import sep\nimport os.path as p", {"b", "c"}),
    ("from os import sep", {"b", "c"}),  # p unbound: b fails
    ("from os import sep, linesep\nfrom os import path as p", {"c"}),  # linesep: nothing reads it
    ("from os import *\nfrom os import path as p", {"a", "b", "c", "d"}),  # a star import: anything
])
def test_tests_for_a_changed_import_selects_the_functions_reading_what_it_binds(
        monkeypatch, graph, tmp_path, synced, new_top, expected):
    """A changed import line, with c's body edited too: main dropped the import as one the
    change to c needs, so b, which reads the name it rebinds, ran nothing. Now the functions reading
    what it binds or unbinds changed; one reading none of it didn't, and a star import is anything."""
    top = "from os import sep\nfrom os import path as p"
    root, repo = _imports_recorded(graph, tmp_path, monkeypatch, top)
    text = (root / "lib.py").read_text()
    (root / "lib.py").write_text(text.replace(top, new_top).replace("    return x\n", "    return x + ''\n"))
    if synced:
        _commit_all(repo, "edit")
        _sync(graph, root)
    assert _tests_for(root)[0] == expected


@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize("dec", ["@deco\n", "@deco(\n    1,\n)\n"])
def test_tests_for_a_function_whose_decorator_a_moved_function_took(monkeypatch, graph, tmp_path, synced, dec):
    """Decorated c moves from above b to between d's decorator and d, which loses it: git
    keeps d's decorator (its last line, of a decorator over lines), now c's, and adds c's other
    lines below it. No line of d changed, and c's header is as it was, but d's decorator is gone."""
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    top = "def deco(*a):\n    return a[0] if callable(a[0]) else lambda f: f\n\n\n"
    c = dec + "def c(x):\n    return x + 2\n\n\n"
    b, d = "def b(x):\n    return x + 1\n\n\n", "def d(x):\n    return x + 3\n"
    (root / "lib.py").write_text(top + c + b + dec + d)
    old = (root / "lib.py").read_text().split("\n")
    body = {n: old.index(f"    return x + {k}") + 1 for n, k in (("b", 1), ("c", 2), ("d", 3))}
    (root / "tests" / "test_lib.py").write_text("from lib import *\n" + "".join(
        f"\n\ndef test_{n}():\n    assert {n}(0)\n" for n in "bcd"))
    repo = _repo(root)
    _commit_all(repo, "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {f"tests/test_lib.py::test_{n}": {"lib.py": {k}} for n, k in body.items()},
                                complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "lib.py").write_text(top + b + c + d)
    if synced:
        _commit_all(repo, "move c")
        _sync(graph, root)
    assert "d" in _tests_for(root)[0]


def test_tests_for_a_function_whose_last_line_new_code_replaced(monkeypatch, graph, tmp_path):
    """b's `return y` gives way to a new function below it, with the graph synced to the edit: git
    keeps that line as the new function's, so no changed line is b's, yet b changed."""
    root = _recorded(graph, tmp_path, monkeypatch)
    text = (root / "lib.py").read_text()
    (root / "lib.py").write_text(text.replace("    y = x + 1\n    return y\n",
                                              "    y = x + 1\n\n\ndef new(x):\n    y = x * 9\n    return y\n"))
    _sync(graph, root)
    assert _tests_for(root)[0] == {"b"}


def test_tests_for_a_function_removed_after_its_file_moved(monkeypatch, graph, tmp_path):
    """lib.py moves to core.py, b is deleted there, and core.py moves on to app.py, a sync after
    each: the diff from the coverage names neither core.py nor b, yet test_b still calls b."""
    root = _recorded(graph, tmp_path, monkeypatch)
    repo = git.Repo(str(root))
    a, b, c, d = _BODIES
    for old, new, text in (("lib.py", "core.py", _lib(*_BODIES)), ("core.py", "core.py", _lib(a, c, d)),
                           ("core.py", "app.py", _lib(a, c, d))):
        (root / old).unlink()
        (root / new).write_text(text)
        _commit_all(repo, f"{old} -> {new}")
        _sync(graph, root)
    assert "b" in _tests_for(root)[0]


def test_tests_for_a_test_another_test_calls_removed(monkeypatch, graph, tmp_path):
    """test_c also calls test_d's helper test function, which a later sync removes with its file."""
    root = _recorded(graph, tmp_path, monkeypatch)
    (root / "tests" / "helpers_test.py").write_text("from lib import d\n\n\ndef test_helper():\n    assert d(0) == 3\n")
    repo = git.Repo(str(root))
    _commit_all(repo, "helper")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {f"tests/test_lib.py::test_{n}": {"lib.py": {5 * i + 2, 5 * i + 3}}
                                         for i, n in enumerate("abcd")}
                                | {"tests/helpers_test.py::test_helper": {"tests/helpers_test.py": {5}},
                                   "tests/test_lib.py::test_c": {"lib.py": {12, 13}, "tests/helpers_test.py": {5}}},
                                complete=True)
    cli._advance_coverage_commit(graph, root, None)
    (root / "tests" / "helpers_test.py").unlink()
    _commit_all(repo, "drop the helper")
    _sync(graph, root)
    assert "c" in _tests_for(root)[0]


@pytest.mark.parametrize("flag", ["n._order_scope = ['tests/test_lib.py']", "n._order_dependent = true"])
def test_tests_for_removed_setup_shared_by_tests(monkeypatch, graph, tmp_path, flag):
    """b is setup its file's tests share (or code that runs once per process), its coverage only the
    first test's: once a sync removes it, every test it ran for still runs."""
    root = _recorded(graph, tmp_path, monkeypatch)
    graph.query(f"MATCH (n:Entity) WHERE n.name = 'b' AND n.is_test IS NULL SET {flag}, n.is_test = false")
    a, b, c, d = _BODIES
    (root / "lib.py").write_text(_lib(a, c, d))
    _commit_all(git.Repo(str(root)), "drop b")
    _sync(graph, root)
    gone = dict(graph.ro_query("MATCH (t:Entity) WHERE t._gone_ran IS NOT NULL RETURN t.name, t._gone_ran").result_set)
    assert set(gone) == {f"test_{n}" for n in "abcd"}
    assert _tests_for(root)[0] == set("abcd")


def test_a_rebuilt_test_keeps_what_it_ran_that_a_sync_removed(monkeypatch, graph, tmp_path):
    """The test file changes in a later sync, which rebuilds its tests: the removed code they ran
    is still theirs, and a test deleted since takes its own with it."""
    root = _recorded(graph, tmp_path, monkeypatch)
    repo = git.Repo(str(root))
    a, b, c, d = _BODIES
    (root / "lib.py").write_text(_lib(a, c, d))
    _commit_all(repo, "drop b")
    _sync(graph, root)
    path = root / "tests" / "test_lib.py"
    path.write_text(path.read_text().replace("== 0", "== 0 + 0"))
    _commit_all(repo, "edit test_a")
    _sync(graph, root)
    assert _tests_for(root)[0] == {"a", "b"}
    path.write_text(path.read_text().replace("def test_b():\n    assert b(0) == 1\n\n\n", ""))
    _commit_all(repo, "drop test_b")
    _sync(graph, root)
    assert _tests_for(root)[0] == {"a"}


def test_tests_for_a_deleted_test_the_graph_still_has(monkeypatch, graph, tmp_path):
    root = _recorded(graph, tmp_path, monkeypatch)
    path = root / "tests" / "test_lib.py"
    path.write_text(path.read_text().replace("def test_b():\n    assert b(0) == 1\n\n\n", "").replace("== 2", "== 1 + 1")
                    + "\n\ndef test_b2():\n    assert b(1) == 2\n")
    assert _tests_for(root)[0] == {"c", "b2"}


def test_tests_for_a_version_of_the_file_no_commit_has(monkeypatch, graph, tmp_path):
    """Synced with uncommitted edits, then edited again: where the graph's functions are now isn't
    known, so every test that runs the file's code is selected, and the output says why."""
    root = _recorded(graph, tmp_path, monkeypatch)
    text = (root / "lib.py").read_text()
    (root / "lib.py").write_text("# one\n# two\n" + text)
    _sync(graph, root)
    edited = "# one\n" * 7 + text.replace("y = x + 2", "y = 2 + x")
    (root / "lib.py").write_text(edited)
    tests, out, err = _tests_for(root)
    assert tests == set("abcd") and not out["uncovered"]
    assert "the graph isn't synced to lib.py" in err
    _sync(graph, root)  # at the edit, which no commit has either: its lines are the graph's
    tests, _, err = _tests_for(root)
    assert tests == {"c"} and "isn't synced" not in err


def test_tests_for_the_last_line_of_a_function_removed(monkeypatch, graph, tmp_path):
    """Below a comment: no line that is left of the function changed, its code did. The comment or
    the docstring changed instead: nothing did."""
    root = _recorded(graph, tmp_path, monkeypatch)
    text = (root / "lib.py").read_text() + '\n\ndef e(x):\n    """Doc."""\n    y = x\n    # why\n    return x\n    # end\n'
    (root / "lib.py").write_text(text)
    with (root / "tests" / "test_lib.py").open("a") as f:
        f.write("\n\ndef test_e():\n    assert e(0) == 0\n")
    _commit_all(git.Repo(root), "e")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_e": {"lib.py": {23, 25}}})
    cli._advance_coverage_commit(graph, root, None)
    for old, new, needed in (("    return x\n    # end\n", "    # end\n", {"e"}), ("    return x\n    # end\n", "", {"e"}),
                             ("    # end\n", "", set()), ("    # why\n", "", set()), ('"""Doc."""', '"""Docs."""', set())):
        assert text.count(old) == 1
        (root / "lib.py").write_text("# top\n" * 3 + text.replace(old, new))
        assert _tests_for(root)[0] == needed, (old, new)


def test_tests_for_a_nested_test_of_a_version_no_commit_has(monkeypatch, graph, tmp_path):
    """The runner knows only the outer test."""
    root = _recorded(graph, tmp_path, monkeypatch)
    path = root / "tests" / "test_lib.py"
    text = path.read_text() + "\n\ndef test_outer():\n    def test_inner():\n        pass\n    test_inner()\n"
    path.write_text("# one\n" + text)
    _sync(graph, root)
    path.write_text("# one\n# two\n" + text.replace("        pass", "        x = 1").replace("== 3", "== 1 + 2"))
    tests, _, err = _tests_for(root)
    assert "outer" in tests and "inner" not in tests and "isn't synced" in err


def test_tests_for_names_a_file_without_its_control_characters(monkeypatch, graph, tmp_path):
    root = _recorded(graph, tmp_path, monkeypatch)
    path = root / "a\x1b[31mb.py"
    for i in range(2):
        path.write_text("# one\n" * i + f"def f():\n    return {i}\n")
        if not i:
            _sync(graph, root)
    git.Repo(root).index.add([str(path)])
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root)])
    assert "the graph isn't synced to a[31mb.py" in res.stderr and "\x1b" not in res.stderr, res.stderr


def test_tests_for_a_java_constant_below_added_lines(monkeypatch, graph, tmp_path):
    """A constant's readers run, wherever the edit has moved it: javac puts its value in their code,
    so the coverage of the class that declares it doesn't show them."""
    pytest.importorskip("auryn.ingestors.java")
    root = tmp_path / "r"
    root.mkdir()
    (root / "Limits.java").write_text("class Limits {\n    static final int LOW = 1;\n    static final int HIGH = 9;\n\n"
                                      "    static int id(int x) {\n        return x;\n    }\n}\n")
    (root / "Use.java").write_text("class Use {\n    int low() {\n        return Limits.LOW;\n    }\n\n"
                                   "    int high() {\n        return Limits.HIGH;\n    }\n}\n")
    (root / "UseTest.java").write_text(
        "import org.junit.jupiter.api.Test;\n\nclass UseTest {\n    @Test\n    void low() {\n        new Use().low();\n    }\n\n"
        "    @Test\n    void high() {\n        new Use().high();\n    }\n}\n")
    _commit_all(_repo(root), "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"UseTest.java::UseTest::low": {"Use.java": {3}},
                                         "UseTest.java::UseTest::high": {"Use.java": {7}}}, complete=True)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    text = (root / "Limits.java").read_text()
    (root / "Limits.java").write_text("// one\n" * 4 + text.replace("HIGH = 9", "HIGH = 8"))
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json"]).stdout)
    assert list(out["tests"]) == ["UseTest.java::UseTest::high"], out


@pytest.mark.parametrize("old, new, needed", [
    ("two", "2", {"text"}),  # a line of the text block, at the margin
    ("        return 1;\n    }\n", "        return 1;\n    }\n\n    {\n        v = 2;\n    }\n", {"one", "two"}),
])
def test_tests_for_what_java_has_beside_a_method(monkeypatch, graph, tmp_path, old, new, needed):
    """A constant's text block, and an initializer block added below a method: it runs with every
    constructor, it isn't the method's."""
    pytest.importorskip("auryn.ingestors.java")
    root = tmp_path / "r"
    root.mkdir()
    (root / "Conf.java").write_text('class Conf {\n    static final String TEXT = """\none\ntwo\nthree\n        """;\n    int v;\n\n'
                                    "    int one() {\n        return 1;\n    }\n\n    int two() {\n        return v;\n    }\n}\n")
    (root / "Use.java").write_text("class Use {\n    String text() {\n        return Conf.TEXT;\n    }\n}\n")
    (root / "ConfTest.java").write_text("import org.junit.jupiter.api.Test;\n\nclass ConfTest {\n" + "\n".join(
        f"    @Test\n    void {n}() {{\n        run();\n    }}\n" for n in ("text", "one", "two")) + "}\n")
    _commit_all(_repo(root), "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"ConfTest.java::ConfTest::text": {"Use.java": {3}}, "ConfTest.java::ConfTest::one": {"Conf.java": {10}},
                                         "ConfTest.java::ConfTest::two": {"Conf.java": {14}}}, complete=True)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    text = (root / "Conf.java").read_text()
    (root / "Conf.java").write_text("// one\n" * 3 + text.replace(old, new))
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json"]).stdout)
    assert needed <= {t.rpartition("::")[2] for t in out["tests"]}, out


@pytest.mark.parametrize("end", ["", "  // one"])
def test_tests_for_an_initializer_added_below_a_one_line_method(monkeypatch, graph, tmp_path, end):
    pytest.importorskip("auryn.ingestors.java")
    root = tmp_path / "r"
    root.mkdir()
    conf = f"class Conf {{\n    int v;\n\n    int one() {{ return 1; }}{end}\n\n    int two() {{\n        return v;\n    }}\n}}\n"
    (root / "Conf.java").write_text(conf)
    (root / "ConfTest.java").write_text("import org.junit.jupiter.api.Test;\n\nclass ConfTest {\n" + "\n".join(
        f"    @Test\n    void {n}() {{\n        run();\n    }}\n" for n in ("one", "two")) + "}\n")
    _commit_all(_repo(root), "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"ConfTest.java::ConfTest::one": {"Conf.java": {4}},
                                        "ConfTest.java::ConfTest::two": {"Conf.java": {7}}}, complete=True)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "Conf.java").write_text("// one\n" * 3 + conf.replace(f"return 1; }}{end}\n", f"return 1; }}{end}\n\n    {{\n        v = 2;\n    }}\n"))
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json"]).stdout)
    assert "ConfTest.java::ConfTest::two" in out["tests"], out


def test_tests_for_a_constant_computed_from_one_in_a_file_where_only_comments_moved_it(monkeypatch, graph, tmp_path):
    """`ALIAS = Config.BASE` is read where the edit has it, though only comments above it changed."""
    pytest.importorskip("auryn.ingestors.java")
    root = tmp_path / "r"
    root.mkdir()
    (root / "Config.java").write_text("class Config {\n    static final int BASE = 1;\n}\n")
    (root / "Alias.java").write_text("class Alias {\n    static final int OTHER = 2;\n    static final int ALIAS = Config.BASE;\n}\n")
    (root / "Use.java").write_text("class Use {\n    int alias() {\n        return Alias.ALIAS;\n    }\n\n"
                                   "    int other() {\n        return Alias.OTHER;\n    }\n}\n")
    (root / "UseTest.java").write_text(
        "import org.junit.jupiter.api.Test;\n\nclass UseTest {\n    @Test\n    void alias() {\n        new Use().alias();\n    }\n\n"
        "    @Test\n    void other() {\n        new Use().other();\n    }\n}\n")
    _commit_all(_repo(root), "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"UseTest.java::UseTest::alias": {"Use.java": {3}},
                                        "UseTest.java::UseTest::other": {"Use.java": {7}}}, complete=True)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "Config.java").write_text("class Config {\n    static final int BASE = 5;\n}\n")
    (root / "Alias.java").write_text("class Alias {\n    // one\n    // two\n    static final int OTHER = 2;\n"
                                     "    static final int ALIAS = Config.BASE;\n}\n")
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json"]).stdout)
    assert "UseTest.java::UseTest::alias" in out["tests"], out


def test_tests_for_code_no_test_runs_in_a_version_of_the_file_no_commit_has(monkeypatch, graph, tmp_path):
    """Where the graph's functions are isn't known, so every one may have changed: one no test runs is
    reported as such, not left out."""
    root = _recorded(graph, tmp_path, monkeypatch)
    text = (root / "lib.py").read_text() + "\n\ndef e(x):\n    y = x + 4\n    return y\n"
    (root / "lib.py").write_text("# one\n# two\n" + text)
    _sync(graph, root)
    (root / "lib.py").write_text("# one\n" * 7 + text.replace("y = x + 4", "y = 4 + x"))
    tests, out, err = _tests_for(root)
    assert tests == set("abcd") and [u.rpartition(".")[2] for u in out["uncovered"]] == ["e(x)"], out
    assert "the graph isn't synced to lib.py" in err


def test_tests_for_a_string_edited_at_the_margin_below_added_lines(monkeypatch, graph, tmp_path):
    """A line of a string at the margin is still the function's when the edit moves it."""
    a = ("a", '    s = """\nleft\nat the margin\n"""\n    return len(s) + x\n')
    bodies = [a, *_BODIES[1:]]
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    (root / "lib.py").write_text(_lib(*bodies))
    (root / "tests" / "test_lib.py").write_text("from lib import *\n\n\n" + "\n\n".join(
        f"def test_{n}():\n    assert {n}(0)\n" for n in "abcd"))
    _commit_all(_repo(root), "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"lib.py": {2, 6}},
                                        **{f"tests/test_lib.py::test_{n}": {"lib.py": {5 * i + 5, 5 * i + 6}}
                                           for i, n in enumerate("bcd", 1)}}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "lib.py").write_text("# one\n" * 5 + _lib(("a", a[1].replace("left", "right")), *_BODIES[1:]))
    assert _tests_for(root)[0] == {"a"}


def test_tests_for_a_java_constant_moved_in_a_version_of_the_file_no_commit_has(monkeypatch, graph, tmp_path):
    """The methods are where the graph has them, a constant isn't: where its lines are isn't known."""
    pytest.importorskip("auryn.ingestors.java")
    root = tmp_path / "r"
    root.mkdir()
    limits = "class Limits {\n    static int id(int x) {\n        return x;\n    }\n    static final int LOW = 1;\n" \
             "    static final int HIGH = 9;\n}\n"
    (root / "Limits.java").write_text(limits)
    (root / "Use.java").write_text("class Use {\n    int low() {\n        return Limits.LOW;\n    }\n\n"
                                   "    int high() {\n        return Limits.HIGH;\n    }\n}\n")
    (root / "UseTest.java").write_text(
        "import org.junit.jupiter.api.Test;\n\nclass UseTest {\n    @Test\n    void low() {\n        new Use().low();\n    }\n\n"
        "    @Test\n    void high() {\n        new Use().high();\n    }\n}\n")
    _commit_all(_repo(root), "recorded")
    (root / "Limits.java").write_text(limits.replace("    static final int LOW", "    // low\n    static final int LOW"))
    _sync(graph, root)  # with an uncommitted edit
    test_impact.ingest_coverage(graph, {"UseTest.java::UseTest::low": {"Use.java": {3}},
                                        "UseTest.java::UseTest::high": {"Use.java": {7}}}, complete=True)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "Limits.java").write_text(limits.replace("    static final int LOW", "    // low\n    // one\n    static final int LOW")
                                      .replace("HIGH = 9", "HIGH = 8"))
    out = json.loads(CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--json"]).stdout)
    assert "UseTest.java::UseTest::high" in out["tests"], out


@pytest.mark.parametrize("top", ["", "# one\n# two\n"])
@pytest.mark.parametrize("synced", [False, True])
def test_tests_for_a_function_that_lost_its_last_line(monkeypatch, graph, tmp_path, top, synced):
    """The diff puts a deletion on the line before it, here a comment: the function it was taken from
    changed all the same, as the graph's lines tell."""
    root = _recorded(graph, tmp_path, monkeypatch)
    text = (root / "lib.py").read_text()
    lib = text.replace("    y = x + 1\n    return y\n", "    y = x + 1\n    # one\n")
    (root / "lib.py").write_text(top + lib)
    if synced:
        _sync(graph, root)
    assert _tests_for(root)[0] == {"b"}


@pytest.mark.parametrize("gone", ["A", "B"])
@pytest.mark.parametrize("top", ["", "# one\n# two\n"])
def test_tests_for_a_class_deleted_beside_its_twin(monkeypatch, graph, tmp_path, gone, top):
    """git pairs the deleted class's method with the same text in the other: its test still runs."""
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    twin = "class {}:\n    def f(self, x):\n        y = 1\n        return y\n"
    (root / "lib.py").write_text(twin.format("A") + "\n\n" + twin.format("B"))
    (root / "tests" / "test_lib.py").write_text("from lib import *\n\n\ndef test_A():\n    A().f(1)\n\n\n"
                                                "def test_B():\n    B().f(1)\n")
    _commit_all(_repo(root), "recorded")
    _sync(graph, root)
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_A": {"lib.py": {3, 4}},
                                        "tests/test_lib.py::test_B": {"lib.py": {9, 10}}}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "lib.py").write_text(top + twin.format("B" if gone == "A" else "A"))
    assert gone in _tests_for(root)[0]


def test_the_coverage_commit_moves_only_with_coverage_of_it(graph, tmp_path):
    """A whole-suite run stamps HEAD, or forgets the commit on uncommitted changes; a run of the
    tests the changes since C need moves it on only from C."""
    root = tmp_path / "r"
    root.mkdir()
    (root / "lib.py").write_text("def a():\n    return 1\n")
    repo = _repo(root)
    c0 = _commit_all(repo, "c0")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    cli._advance_coverage_commit(graph, root, None)
    assert test_impact.coverage_commit(graph) == c0
    (root / "lib.py").write_text("def a():\n    return 2\n")
    c1 = _commit_all(repo, "c1")
    cli._advance_coverage_commit(graph, root, None, since=c1)  # not the coverage's commit: stays
    assert test_impact.coverage_commit(graph) == c0
    cli._advance_coverage_commit(graph, root, None, since=c0)
    assert test_impact.coverage_commit(graph) == c1
    (root / "lib.py").write_text("def a():\n    return 3\n")  # uncommitted
    (root / "lib2.py").write_text("x = 1\n")
    c2 = _commit_all(repo, "c2")  # (a clean tree again)
    (root / "lib.py").write_text("def a():\n    return 4\n")
    cli._advance_coverage_commit(graph, root, None, since=c1)  # partial on a dirty tree: stays
    assert test_impact.coverage_commit(graph) == c1 != c2
    cli._advance_coverage_commit(graph, root, None)  # whole suite on a dirty tree: no commit's
    assert test_impact.coverage_commit(graph) is None
    cli._advance_coverage_commit(graph, root, None, since="0" * 40)  # unstamped, unknown --since: stays
    assert test_impact.coverage_commit(graph) is None
    repo.git.checkout("--", "lib.py")
    (root / "extra_test.py").write_text("x = 1\n")  # untracked: a run could read it
    cli._advance_coverage_commit(graph, root, None)
    assert test_impact.coverage_commit(graph) is None
    (root / "extra_test.py").unlink()
    cli._advance_coverage_commit(graph, root, None, clean=False)  # a test the graph lacked: not HEAD's
    assert test_impact.coverage_commit(graph) is None
    graph.query("MATCH (p:Project) SET p.commit_sha = $c", {"c": c1})  # synced to another commit
    cli._advance_coverage_commit(graph, root, None)
    assert test_impact.coverage_commit(graph) is None
    graph.query("MATCH (p:Project) SET p.commit_sha = $c", {"c": c2})  # synced to HEAD
    cli._advance_coverage_commit(graph, root, None)
    assert test_impact.coverage_commit(graph) == c2
    cli._advance_coverage_commit(graph, root, None, head=c1)  # HEAD moved while the run ran: not HEAD's
    assert test_impact.coverage_commit(graph) is None


def test_graph_at_handles_sha256_commits_without_confusing_tree_hashes(graph):
    from auryn.cli import _graph_at

    sha1_old, sha1_new = "1" * 40, "2" * 40
    sha256_old, sha256_new = "a" * 64, "b" * 64
    graph.query("CREATE (:Project {id:'python://p', name:'p', commit_sha:$s})", {"s": sha1_old})
    assert not _graph_at(graph, "p", sha1_new)
    assert _graph_at(graph, "p", sha1_old)

    graph.query("MATCH (p:Project) SET p.commit_sha=$s, p._commit_kind='commit'", {"s": sha256_old})
    assert not _graph_at(graph, "p", sha256_new)
    assert _graph_at(graph, "p", sha256_old)

    graph.query("MATCH (p:Project) SET p.commit_sha=$s, p._commit_kind='tree'", {"s": sha256_old})
    assert _graph_at(graph, "p", sha256_new)
    graph.query("MATCH (p:Project) SET p.commit_sha=$s REMOVE p._commit_kind", {"s": sha256_old})
    assert _graph_at(graph, "p", sha256_new)


def test_copy_checks_expire_first_and_sets_it_before_publishing(monkeypatch, falkordb_connection):
    """A bad --expire fails before anything is copied; a failure setting a good one leaves TARGET
    as it was (the expiry is set on the staging copy, before the rename)."""
    src, dst = f"g_main_{uuid4().hex[:8]}", f"g_pr_{uuid4().hex[:8]}"
    falkordb_connection.select_graph(src).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'new'})")
    falkordb_connection.select_graph(dst).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'old'})")
    conn = falkordb_connection.connection
    real = conn.execute_command

    def failing_expire(*args, **kw):
        if args[0] == "EXPIRE":
            raise RuntimeError("backend refused")
        return real(*args, **kw)

    def old_target():
        return falkordb_connection.select_graph(dst).query("MATCH (p:Project) RETURN p.commit_sha").result_set

    try:
        res = _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst, "--replace", "--expire", "tomorrow")
        assert res.exit_code != 0 and old_target() == [["old"]]
        monkeypatch.setattr(conn, "execute_command", failing_expire)
        assert _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst, "--replace", "--expire", "1h").exit_code != 0
        monkeypatch.setattr(conn, "execute_command", real)
        assert old_target() == [["old"]]
        assert sorted(g for g in falkordb_connection.list_graphs() if g.startswith(dst)) == [dst]
    finally:
        for g in falkordb_connection.list_graphs():
            if g.startswith((src, dst)):
                falkordb_connection.select_graph(g).delete()


def test_rename_onto_itself_is_refused_before_any_write(monkeypatch, falkordb_connection):
    stage = f"g_stage_{uuid4().hex[:8]}"
    falkordb_connection.select_graph(stage).query("CREATE (:Project {id: 'p', name: 'repo', _copied_from: $s})", {"s": stage})
    falkordb_connection.connection.execute_command("EXPIRE", stage, 3600)
    try:
        res = _run(monkeypatch, falkordb_connection, "graph", "rename", stage, stage, "--replace")
        assert res.exit_code != 0 and "same graph" in res.output
        assert falkordb_connection.select_graph(stage).query("MATCH (p:Project) RETURN p._copied_from").result_set == [[stage]]
        assert falkordb_connection.connection.execute_command("TTL", stage) > 0
    finally:
        falkordb_connection.select_graph(stage).delete()


def _two_test_repo(tmp_path):
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import a, b\n\n\ndef test_a():\n    a()\n\n\ndef test_b():\n    b()\n")
    (root / "Makefile").write_text("all:\n")
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    repo.git.add(A=True)
    repo.index.commit("init", author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return root, repo


def test_tests_for_plain_output_never_reads_run_all_as_no_tests(monkeypatch, graph, tmp_path):
    """A root Makefile changed: every test. Plain output prints nothing and exits 3, also with a
    runner's list (it may be one runner's of several), never an empty "no tests" success."""
    root, repo = _two_test_repo(tmp_path)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}}})
    base = repo.head.commit.hexsha
    (root / "Makefile").write_text("all:\n\techo hi\n")
    repo.git.commit("-am", "build", author="T <t@example.com>")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD"])
    assert res.exit_code == 3 and res.stdout == "" and "run every test" in res.stderr
    listing = tmp_path / "list.txt"
    listing.write_text("tests/test_lib.py::test_a\ntests/test_lib.py::test_b\n")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD",
                                       "--test-list", str(listing), "--test-list-format", "ids"])
    assert res.exit_code == 3 and res.stdout == "" and "run every test" in res.stderr
    as_json = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD", "--json"])
    assert as_json.exit_code == 0 and json.loads(as_json.stdout)["run_all"] == ["Makefile"]


def test_coverage_ingest_reads_every_input_before_writing(monkeypatch, graph, tmp_path):
    # the list drops test_b, but the manifest can't be read: test_b keeps its mark and its edges
    root, _ = _two_test_repo(tmp_path)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}},
                                         "tests/test_lib.py::test_b": {"pkg/lib.py": {6}}})
    before = sorted(graph.query("MATCH (t)-[:COVERS]->(f) RETURN t.name, f.name").result_set)
    listing = tmp_path / "list.txt"
    listing.write_text("tests/test_lib.py::test_a\n")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["coverage", "ingest", "--path", str(root), "--test-list", str(listing),
                                       "--manifest", str(tmp_path / "missing.json")])
    assert res.exit_code != 0 and "couldn't read coverage" in res.output
    assert sorted(graph.query("MATCH (t)-[:COVERS]->(f) RETURN t.name, f.name").result_set) == before
    # likewise an unreadable --order-check: nothing written
    manifest = tmp_path / "m.json"
    manifest.write_text("{}")
    res = CliRunner().invoke(cli.cli, ["coverage", "ingest", "--path", str(root), "--test-list", str(listing),
                                       "--manifest", str(manifest), "--order-check", str(tmp_path / "missing.json")])
    assert res.exit_code != 0
    assert sorted(graph.query("MATCH (t)-[:COVERS]->(f) RETURN t.name, f.name").result_set) == before


def test_auryn_graph_wins_over_a_registered_graph(monkeypatch, tmp_path):
    """`AURYN_GRAPH` isolates a CI job: `sync` and `forget` of a repository registered on the main
    graph must use the pinned graph, and `forget` keeps the registration (it is the main graph's)."""
    from auryn.core import app_config, lifecycle
    from auryn.core.app_config import RepoRegistration

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    app_config.register_repo(RepoRegistration(local_dir=str(repo_dir), graph_name="main", project_name="repo"))
    monkeypatch.setenv("AURYN_GRAPH", "pr-42")
    assert project.repo_graph_name(app_config.get_repo(str(repo_dir)), repo_dir) == "pr-42"
    from auryn.core.graph_client import FalkorDBConfig
    seen = {}
    monkeypatch.setattr(cli, "_resolve_connection", lambda *a: FalkorDBConfig())
    monkeypatch.setattr(cli, "_migrate_schema_if_stale", lambda *a: None)
    monkeypatch.setattr(cli, "connect", lambda config: seen.setdefault("sync", config.graph_name))
    monkeypatch.setattr(ingest, "ingest_directory", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_echo_ingest_report", lambda *a, **k: False)
    res = CliRunner().invoke(cli.cli, ["sync", str(repo_dir)])
    assert res.exit_code == 0, res.output
    assert seen["sync"] == "pr-42"

    monkeypatch.setattr(cli, "connect_client", lambda config: None)
    def plan(client, graph_name, project):
        seen["forget"] = graph_name
        raise lifecycle.ForgetError("stop here")
    monkeypatch.setattr(lifecycle, "plan_forget", plan)
    CliRunner().invoke(cli.cli, ["forget", str(repo_dir), "--yes"])
    assert seen["forget"] == "pr-42"
    assert app_config.get_repo(str(repo_dir)).graph_name == "main"


def test_repo_graph_names_the_project_in_a_shared_graph(monkeypatch, falkordb_connection, tmp_path):
    import click
    import pytest

    g = f"g_shared_{uuid4().hex[:8]}"
    falkordb_connection.select_graph(g).query("CREATE (:Project {id: 'python://aa', name: 'aa'}), "
                                               "(:Project {id: 'go://bb', name: 'bb'})")
    monkeypatch.setattr(cli, "connect_client", lambda cfg: falkordb_connection)
    monkeypatch.setattr(cli, "_resolve_connection", lambda *a: None)
    try:
        for name in ("aa", "zz"):
            git.Repo.init(str(tmp_path / name))
        assert cli._repo_graph(str(tmp_path / "aa"), g, None, None, None, None, False)[2] == "aa"
        assert cli._repo_graph(str(tmp_path / "zz"), g, None, None, None, None, False, "bb")[2] == "bb"
        with pytest.raises(click.ClickException, match="--project"):
            cli._repo_graph(str(tmp_path / "zz"), g, None, None, None, None, False)
    finally:
        falkordb_connection.select_graph(g).delete()


def test_a_target_created_meanwhile_is_not_overwritten_without_replace(monkeypatch, falkordb_connection):
    """Two jobs publish to one absent graph: both pass the existence check; the second must not
    overwrite the first's (RENAMENX), and a `graph rename` that loses keeps SOURCE as it was."""
    src, dst, stage = (f"g_{k}_{uuid4().hex[:8]}" for k in ("main", "pr", "stage"))
    falkordb_connection.select_graph(src).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'new'})")
    falkordb_connection.select_graph(dst).query("CREATE (:Project {id: 'p', name: 'repo', commit_sha: 'first'})")
    falkordb_connection.select_graph(stage).query(
        "CREATE (:Project {id: 'p', name: 'repo', _copied_from: $d, _copied_from_sha: 'x'})", {"d": dst})
    falkordb_connection.connection.execute_command("EXPIRE", stage, 3600)
    real = falkordb_connection.list_graphs
    monkeypatch.setattr(falkordb_connection, "list_graphs", lambda: [g for g in real() if g != dst])  # the race
    try:
        res = _run(monkeypatch, falkordb_connection, "graph", "copy", src, dst)
        assert res.exit_code != 0 and "created meanwhile" in res.output
        res = _run(monkeypatch, falkordb_connection, "graph", "rename", stage, dst)
        assert res.exit_code != 0 and "created meanwhile" in res.output
        monkeypatch.setattr(falkordb_connection, "list_graphs", real)
        assert falkordb_connection.select_graph(dst).query("MATCH (p:Project) RETURN p.commit_sha").result_set == [["first"]]
        assert sorted(g for g in real() if g.startswith(dst)) == [dst]
        assert falkordb_connection.select_graph(stage).query(
            "MATCH (p:Project) RETURN p._copied_from, p._copied_from_sha").result_set == [[dst, "x"]]
        assert falkordb_connection.connection.execute_command("TTL", stage) > 0
    finally:
        for g in real():
            if g.startswith((src, dst, stage)):
                falkordb_connection.select_graph(g).delete()


def test_a_rename_that_raises_keeps_source_as_it_was(monkeypatch, falkordb_connection):
    """RENAME failing on the server (SOURCE still there): its stamps and expiry come back (CodeRabbit #1025)."""
    dst, stage = (f"g_{k}_{uuid4().hex[:8]}" for k in ("pr", "stage"))
    falkordb_connection.select_graph(stage).query(
        "CREATE (:Project {id: 'p', name: 'repo', _copied_from: $d, _copied_from_sha: 'x'})", {"d": dst})
    conn = falkordb_connection.connection
    conn.execute_command("EXPIRE", stage, 3600)
    real = conn.execute_command

    def failing_rename(*args, **kw):
        if args[0] in ("RENAME", "RENAMENX"):
            raise RuntimeError("server error")
        return real(*args, **kw)

    monkeypatch.setattr(conn, "execute_command", failing_rename)
    try:
        res = _run(monkeypatch, falkordb_connection, "graph", "rename", stage, dst)
        assert res.exit_code != 0
        assert falkordb_connection.select_graph(stage).query(
            "MATCH (p:Project) RETURN p._copied_from, p._copied_from_sha").result_set == [[dst, "x"]]
        assert real("TTL", stage) > 0
    finally:
        monkeypatch.setattr(conn, "execute_command", real)
        for g in falkordb_connection.list_graphs():
            if g.startswith((dst, stage)):
                falkordb_connection.select_graph(g).delete()


def test_a_commit_check_never_fetches(tmp_path, monkeypatch):
    """`_commit` asks git with lazy fetching off: in a partial clone a missing commit would be
    fetched with its whole history."""
    import subprocess

    seen = {}

    def fake(cmd, **kw):
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(cmd, 1, "", "")
    monkeypatch.setattr(subprocess, "run", fake)
    assert cli._commit(tmp_path, "deadbeef") is None
    assert seen["env"]["GIT_NO_LAZY_FETCH"] == "1"


def test_tests_for_adds_the_docs_tests_when_a_docstring_changes(monkeypatch, graph, tmp_path):
    """A runner's `docs` tests check the documentation written in the code (a docstring linter): no
    coverage ties them to it, so a change to a docstring or a comment adds them; a code change
    alone does not."""
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    lib = 'def a():\n    """Doc."""\n    return 1\n'
    (root / "pkg" / "lib.py").write_text(lib)
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text("from pkg.lib import a\n\n\ndef test_a():\n    a()\n")
    (root / "tests" / "test_docstrings.py").write_text("def test_docstrings():\n    pass\n")
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text('[[runner]]\nkind = "pytest"\ndocs = ["tests/test_docstrings.py"]\n')
    repo = _repo(root)
    base = _commit_all(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_a.py::test_a": {"pkg/lib.py": {3}},
                                        "tests/test_docstrings.py::test_docstrings": {}}, complete=True)
    test_impact.set_coverage_commit(graph, base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def tests_for(text):
        (root / "pkg" / "lib.py").write_text(text)
        head = _commit_all(repo, "change")
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        assert res.exit_code == 0, res.output
        return json.loads(res.stdout)["tests"]

    assert tests_for(lib.replace("Doc.", "Better doc.")) == {
        "tests/test_docstrings.py::test_docstrings": ["documentation changed (tests/test_docstrings.py)"]}
    assert list(tests_for(lib.replace("return 1", "return 2"))) == ["tests/test_a.py::test_a"]


def test_tests_for_in_a_partial_clone_reads_past_a_new_submodule(monkeypatch, graph, tmp_path):
    """CI checks out with `--filter=blob:none`. A change that adds a submodule puts a gitlink in
    the diff; asked for it, `git cat-file` would fetch the submodule's commit from this repository's
    remote ("not our ref") and the whole selection would fail. The gitlink has no text: the
    submodule runs everything, as a dependency change does, and nothing is fetched for it."""
    dep = tmp_path / "dep"
    dep.mkdir()
    (dep / "x.c").write_text("int x(void) { return 0; }\n")
    _commit_all(_repo(dep), "dep")
    src = tmp_path / "src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "__init__.py").write_text("")
    (src / "pkg" / "lib.py").write_text("def a():\n    return 1\n")
    (src / "tests").mkdir()
    (src / "tests" / "test_lib.py").write_text("from pkg.lib import a\n\n\ndef test_a():\n    a()\n")
    repo = _repo(src)
    base = _commit_all(repo, "base")
    repo.git.execute(["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(dep), "deps/dep"])
    (src / "pkg" / "lib.py").write_text("def a():\n    return 2\n")
    repo.git.add(A=True)
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"x\n", cwd=src,
                          capture_output=True, check=True).stdout.decode().strip()
    # a tracked name that isn't UTF-8 (git keeps raw bytes; APFS won't create one, so index it directly)
    subprocess.run(["git", "update-index", "--index-info"],  # the raw name on stdin, not argv (Windows)
                   input=b"100644 " + blob.encode() + b"\todd-\xff.txt\n", cwd=src, check=True)
    repo.git.commit("-m", "add a submodule", author="T <t@example.com>")  # not add -A: keeps the odd name
    head = repo.head.commit.hexsha
    repo.git.config("uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    cl = git.Repo.clone_from(f"file://{src}", str(clone), multi_options=["--filter=blob:none", "--no-checkout"])
    cl.git.config("core.quotePath", "true")  # git_diff decodes the names: keep them quoted, whatever the user's config
    cl.git.reset("-q")  # the index of HEAD; the tree has only the code (macOS can't write the odd name)
    cl.git.checkout("HEAD", "--", "pkg", "tests")
    ingest.ingest_directory(GraphWriter(graph), str(clone), project_name="c", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_a": {"pkg/lib.py": {2}}}, complete=True)
    test_impact.set_coverage_commit(graph, base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (clone, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(clone), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert "deps/dep" in out["run_all"]


def test_tests_for_reads_the_right_file_after_a_name_with_a_line_break(monkeypatch, tmp_path):
    """`git cat-file --batch` takes one name per line, so a name holding a line break was two
    requests, and every file read after it got the text of the one before."""
    import click

    root = tmp_path / "r"
    root.mkdir()
    (root / "ok.py").write_bytes(b"ok = 1\n")
    repo = _repo(root)
    base = _commit_all(repo, "base")
    texts = {"bad\nname.py": b"bad = 2\n", "cr\rname.py": b"cr = 2\n", "ok.py": b"ok = 2\n"}
    tree = b""  # written as a tree: Windows can't have such names in the work tree or the index
    for name, text in texts.items():
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=text, cwd=root,
                              capture_output=True, check=True).stdout.strip()
        tree += b"100644 blob " + blob + b"\t" + name.encode() + b"\0"
    tree = subprocess.run(["git", "mktree", "-z"], input=tree, cwd=root, capture_output=True, check=True).stdout
    head = repo.git.commit_tree(tree.decode().strip(), "-p", base, "-m", "names with line breaks")
    seen = {}

    def code_changes(diff, old, new, **kw):
        seen.update({name: new(name) for name in [*texts, "gone\nname.py"]})
        seen["old ok.py"] = [old("bad\nname.py"), old("ok.py")]
        raise click.ClickException("read")  # the selection itself needs a graph

    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, None, None))
    monkeypatch.setattr(test_impact, "coverage_commit", lambda *a: None)
    monkeypatch.setattr(test_impact, "code_changes", code_changes)
    CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head])
    assert seen == {**{name: text.decode() for name, text in texts.items()}, "gone\nname.py": None,
                    "old ok.py": [None, "ok = 1\n"]}


def test_tests_for_reads_always_from_the_selected_head_and_rejects_a_bad_rule(monkeypatch, graph, tmp_path):
    """`always` comes from the side tests-for selects (--head's commit), not the working tree; a
    malformed rule fails the command instead of silently running without it."""
    root = tmp_path / "r"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 1\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text("from pkg.lib import a\n\n\ndef test_a():\n    a()\n")
    (root / "tests" / "test_fuzz.py").write_text("from pkg.lib import b\n\n\ndef test_fuzz():\n    b()\n")
    repo = _repo(root)
    base = _commit_all(repo, "base")
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text(
        '[[runner]]\nkind = "pytest"\nalways = ["tests/test_fuzz.py"]\n')
    (root / "pkg" / "lib.py").write_text("def a():\n    return 2\n\n\ndef b():\n    return 1\n")
    head = _commit_all(repo, "change a, fuzz always")
    (root / ".auryn" / "tests.toml").write_text('[[runner]]\nkind = "pytest"\n')  # not committed
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_a.py::test_a": {"pkg/lib.py": {2}},
                                        "tests/test_fuzz.py::test_fuzz": {"pkg/lib.py": {6}}}, complete=True)
    test_impact.set_coverage_commit(graph, base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    tests = json.loads(res.stdout)["tests"]
    assert "tests/test_fuzz.py::test_fuzz" in tests and "tests/test_a.py::test_a" in tests
    (root / ".auryn" / "tests.toml").write_text('[[runner]]\nkind = "pytest"\nalways = [1]\n')
    repo.git.add(A=True)
    repo.git.commit("-m", "bad rule", author="T <t@example.com>")
    bad = repo.head.commit.hexsha
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", bad, "--json"])
    assert res.exit_code != 0 and "always" in res.output
    # a change that needs every test anyway: the bad rule can't block that answer
    (root / "pyproject.toml").write_text("[project]\nname = 'r'\n")
    repo.git.add(A=True)
    repo.git.commit("-m", "build file", author="T <t@example.com>")
    full = repo.head.commit.hexsha
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", full, "--json"])
    assert res.exit_code == 0 and json.loads(res.stdout)["run_all"], res.output


def test_coverage_collect_names_the_tests_that_failed(monkeypatch, graph, tmp_path):
    """A recording's failed tests rerun on every pull request: the output names them, not only counts."""
    from auryn.core import test_collect

    root = tmp_path / "r"
    root.mkdir()
    (root / "t.py").write_text("".join(f"def test_{i:02d}():\n    pass\n\n\n" for i in range(23)))
    _commit_all(_repo(root), "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    failed = [f"t.py::test_{i:02d}" for i in range(23)]
    res = test_collect.Collected(listed=failed, coverage={f: {} for f in failed}, failed=failed)
    monkeypatch.setattr(test_collect, "runners", lambda root: [object()])
    monkeypatch.setattr(test_collect, "collect", lambda *a, **k: res)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    out = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root)])
    assert out.exit_code == 0, (out.output, repr(out.exception))
    line = next(ln for ln in out.output.splitlines() if ln.startswith("failed: "))
    assert line.startswith("failed: t.py::test_00, t.py::test_01") and line.endswith("(+3 more)")
    # a run that errs (most tests failed: the wrong environment?) still names them
    res.errors.append("pytest: 23 of 23 tests failed")
    out = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root)])
    assert out.exit_code != 0 and "failed: t.py::test_00" in out.output



def test_tests_for_runs_a_new_test_file_its_runner_declares(monkeypatch, graph, tmp_path):
    """A command runner's tests are files no name marks as tests (Valkey's tests/unit/*.tcl). Its
    `tests` patterns say which files are tests: a pull request's new one runs itself, not the tests
    near it. Read from the change and head's config: nothing is run (the runner's `list` would fail)."""
    root = tmp_path / "r"
    (root / "src").mkdir(parents=True)
    (root / "src" / "lib.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n")
    (root / "tests").mkdir()
    for name in ("add", "mul", "old"):
        (root / "tests" / f"{name}.tcl").write_text(f"proc check_{name} {{}} {{\n  puts ok\n}}\ncheck_{name}\n")
    (root / "lib").mkdir()
    (root / "lib" / "helpers.tcl").write_text("proc helper {} {\n  puts h\n}\n")
    (root / ".auryn").mkdir()
    runner = '[[runner]]\nkind = "command"\nlist = "exit 3"\nrun = "false {id} {coverage_out}"\n'
    (root / ".auryn" / "tests.toml").write_text(runner)
    repo = _repo(root)
    base = _commit_all(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/add.tcl": {"src/lib.py": {2}}, "tests/mul.tcl": {"src/lib.py": {6}},
                                        "tests/old.tcl": {"src/lib.py": {2}}}, complete=True)
    test_impact.set_coverage_commit(graph, base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    (root / "fixtures").mkdir()
    (root / "fixtures" / "case.tcl").write_text("proc check_case {} {\n  puts c\n}\ncheck_case\n")
    base = _commit_all(repo, "a fixture")
    test_impact.set_coverage_commit(graph, base)

    def pr(config, *extra, code=0):
        repo.git.checkout(base)
        repo.git.checkout("-B", f"pr-{uuid4().hex[:6]}")
        (root / ".auryn" / "tests.toml").write_text(config)
        (root / "tests" / "brand_new.tcl").write_text(
            "proc check_new {} {\n  puts ok\n}\nproc unused {} {\n  puts untested\n}\ncheck_new\n")
        (root / "lib" / "helpers.tcl").write_text("proc helper {} {\n  puts h2\n}\n")
        (root / "tests" / "old.tcl").unlink()
        repo.git.mv("fixtures/case.tcl", "tests/case.tcl")
        with (root / "tests" / "case.tcl").open("a") as f:  # moved in with an edit (with none: every test)
            f.write("check_case\n")
        head = _commit_all(repo, "a new test file, an edited helper (lib/), a deleted test, one moved in")
        ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head,
                                           "--json", *extra])
        assert code is None or res.exit_code == code, res.output
        body = "\n".join(line for line in res.stdout.splitlines() if not line.startswith("# "))
        return json.loads(body)

    declared = runner + 'tests = ["tests/*.tcl"]\n'
    got = pr(declared)["tests"]
    assert got["tests/brand_new.tcl"] == ["new test file (tests/*.tcl)"]
    assert got["tests/case.tcl"] == ["new test file (tests/*.tcl)"]  # renamed in
    # a declared test file is a test: its change selects itself, not its folder's other tests
    assert not any("brand_new.tcl changed" in why for whys in got.values() for why in whys), got
    assert not any("case.tcl changed" in why for whys in got.values() for why in whys), got
    assert "lib/helpers.tcl" not in got and "tests/old.tcl" not in got  # not a pattern's; deleted
    # a selected test file's own functions are the test, not code no test runs
    out = pr(declared, "--fail-on-uncovered", code=None)  # exit 2: the edited helper is run by no test
    assert not any("brand_new.tcl" in fid or "case.tcl" in fid for fid in out["uncovered"]), out["uncovered"]
    assert any("helpers.tcl" in fid for fid in out["uncovered"])  # an edited helper outside the tests still is
    # the runner's own list, which speaks for .tcl and leaves brand_new.tcl out: the runner would refuse it
    listing = tmp_path / "list.txt"
    listing.write_text("tests/add.tcl\ntests/mul.tcl\ntests/case.tcl\n")
    out_listed = pr(declared, "--test-list", str(listing), "--test-list-format", "ids")
    got = out_listed["tests"]
    assert "tests/brand_new.tcl" not in got and "tests/case.tcl" in got
    assert "tests/brand_new.tcl" in out_listed["not_listed"]
    # an earlier resync marked a test lost (deleted then); restoring the file selects it again
    graph.query("MATCH (n:Entity) WITH n LIMIT 1 SET n._lost_tests = ['tests/brand_new.tcl']")
    restored = pr(declared)
    assert restored["tests"]["tests/brand_new.tcl"] == ["new test file (tests/*.tcl)"]
    graph.query("MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL REMOVE n._lost_tests")
    # without `tests`: the new file is unknown, as before
    assert "tests/brand_new.tcl" not in pr(runner)["tests"]
    # a malformed pattern is an error, never dropped
    repo.git.checkout(base)
    repo.git.checkout("-B", "bad")
    (root / ".auryn" / "tests.toml").write_text(runner + "tests = [1]\n")
    bad = _commit_all(repo, "bad pattern")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", bad, "--json"])
    assert res.exit_code != 0 and "test-file patterns" in res.output

    def change(files, msg):  # a commit on base writing `files`; tests-for's result and output
        repo.git.checkout(base)
        repo.git.checkout("-B", f"c-{uuid4().hex[:6]}")
        for rel, text in files.items():
            (root / rel).write_bytes(text if isinstance(text, bytes) else text.encode())
        head = _commit_all(repo, msg)
        ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        body = "\n".join(line for line in res.stdout.splitlines() if not line.startswith("# "))
        return res, (json.loads(body) if res.exit_code == 0 else None)

    # a declared test at the root runs itself too: not the whole suite
    res, out = change({".auryn/tests.toml": runner + 'tests = ["*.tcl"]\n',
                       # no proc: only top-level calls, as Valkey's tests are (nothing for coverage to hold)
                       "roundtrip.tcl": "start_server {} {\n  puts rt\n}\n"}, "a root test")
    assert res.exit_code == 0, res.output
    assert out["run_all"] == [] and out["tests"]["roundtrip.tcl"] == ["new test file (*.tcl)"], out
    # ... and so does one with a symbol but no function (a class), which no coverage measured
    res, out = change({".auryn/tests.toml": runner + 'tests = ["rt_*.py"]\n',
                       "rt_case.py": "class Case:\n    pass\n\nassert Case\n"}, "a root script")
    assert res.exit_code == 0, res.output
    assert out["run_all"] == [] and out["tests"]["rt_case.py"] == ["new test file (rt_*.py)"], out
    # git's errors read as text, not b'...'
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "no-such-rev", "--json"])
    assert res.exit_code != 0 and "b'" not in res.output and 'b"' not in res.output, res.output
    # a config of the wrong shape, or not UTF-8, never blocks a full run (a root build file changed) ...
    for bad_config in (b'[runner]\nkind = "command"\n', b"runner = 1\n", b"\xff\xfe not utf-8\n"):
        res, out = change({".auryn/tests.toml": bad_config, "Makefile": "all:\n\ttrue\n"}, "a root build file")
        assert res.exit_code == 0 and out["run_all"] == ["Makefile"], res.output
        # ... and is an error for a selection
        res, _ = change({".auryn/tests.toml": bad_config, "lib/helpers.tcl": "proc helper {} {\n  puts h3\n}\n"}, "a helper")
        assert res.exit_code != 0 and "tests.toml" in res.output, res.output


def test_tests_for_a_deleted_declared_test_file_runs_nothing_for_it(monkeypatch, graph, tmp_path):
    """A command runner's test file deleted (Valkey's tests/unit/*.tcl): no name marks it as a test
    and the resync took its Module, but the resync's `_lost_tests` mark, or the runner's `tests`
    patterns, say it was one. Nothing is left to run for it -- not its folder's other tests, which a
    change to a file of that folder would select. Only the `always` tests run. A deleted file under
    tests/ that is no test (a helper no pattern names) still takes the folder fallback."""
    root = tmp_path / "r"
    (root / "src").mkdir(parents=True)
    (root / "src" / "lib.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n")
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "helpers").mkdir()
    for name in ("add", "mul", "old", "fuzz"):
        (root / "tests" / "unit" / f"{name}.tcl").write_text(f"start_server {{}} {{\n  puts {name}\n}}\n")
    (root / "tests" / "helpers" / "util.tcl").write_text("proc util {} {\n  puts u\n}\n")
    (root / ".auryn").mkdir()
    runner = ('[[runner]]\nkind = "command"\nlist = "exit 3"\nrun = "false {id} {coverage_out}"\n'
              'always = ["tests/unit/fuzz.tcl"]\n')
    declared = runner + 'tests = ["tests/unit/*.tcl"]\n'
    (root / ".auryn" / "tests.toml").write_text(declared)
    repo = _repo(root)
    base = _commit_all(repo, "base")
    coverage = {"tests/unit/add.tcl": {"src/lib.py": {2}}, "tests/unit/mul.tcl": {"src/lib.py": {6}},
                "tests/unit/old.tcl": {"src/lib.py": {2}}, "tests/unit/fuzz.tcl": {"src/lib.py": {2, 6}}}
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def pr(gone, config=declared, lost=True):
        """Delete `gone` on a branch off base; tests-for's JSON once the graph is resynced to it."""
        repo.git.checkout(base, force=True)
        ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
        test_impact.ingest_coverage(graph, coverage, complete=True)
        test_impact.set_coverage_commit(graph, base)
        repo.git.checkout("-B", f"pr-{uuid4().hex[:6]}")
        (root / ".auryn" / "tests.toml").write_text(config)
        (root / gone).unlink()
        head = _commit_all(repo, f"delete {gone}")
        ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
        if not lost:  # a graph with no mark of it: only the patterns tell
            graph.query("MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL REMOVE n._lost_tests")
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        assert res.exit_code == 0, res.output
        return json.loads("\n".join(line for line in res.stdout.splitlines() if not line.startswith("# ")))

    # the resync marked it lost: only the always test runs, and the deleted file is reported removed
    out = pr("tests/unit/old.tcl")
    assert out["run_all"] == [] and sorted(out["tests"]) == ["tests/unit/fuzz.tcl"], out["tests"]
    assert "tests/unit/old.tcl" in out["removed_tests"]
    # no mark (a graph whose coverage never named it): its runner's `tests` pattern says it was a test
    out = pr("tests/unit/old.tcl", lost=False)
    assert out["run_all"] == [] and sorted(out["tests"]) == ["tests/unit/fuzz.tcl"], out["tests"]
    # the mark alone, with no `tests` patterns, says it too
    out = pr("tests/unit/old.tcl", config=runner)
    assert out["run_all"] == [] and sorted(out["tests"]) == ["tests/unit/fuzz.tcl"], out["tests"]
    # a deleted helper under tests/, no pattern's and no test: its folder's tests, the safe path
    out = pr("tests/helpers/util.tcl")
    assert {"tests/unit/add.tcl", "tests/unit/mul.tcl", "tests/unit/old.tcl"} <= set(out["tests"]), out["tests"]


def test_tests_for_takes_a_change_to_a_file_whose_name_is_not_utf8(monkeypatch, graph, tmp_path, commit_raw_names):
    """git hands a file named in bytes that aren't UTF-8 over as lone surrogates, its name in the
    diff octal-quoted (core.quotePath, the default) or raw. Such a name is the same in the diff and
    in the changed-file list, so a declared test named so runs itself, not its folder's tests; and
    no graph can hold it, so it never reaches a graph query: tests-for answers either way."""
    root = tmp_path / "r"
    (root / "src").mkdir(parents=True)
    (root / "src" / "lib.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "tests").mkdir()
    (root / "tests" / "add.tcl").write_text("proc check_add {} {\n  puts ok\n}\ncheck_add\n")
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text(
        '[[runner]]\nkind = "command"\nlist = "exit 3"\nrun = "false {id} {coverage_out}"\ntests = ["tests/*.tcl"]\n')
    repo = _repo(root)
    base = _commit_all(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="r", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/add.tcl": {"src/lib.py": {2}}}, complete=True)
    test_impact.set_coverage_commit(graph, base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def tests_for(files, *extra):
        repo.git.checkout(base)
        repo.git.checkout("-B", f"pr-{uuid4().hex[:6]}")
        head = commit_raw_names(root, files, "non-UTF-8 names")
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, *extra])
        assert res.exit_code == 0, res.output
        return res

    def selected(files):
        res = tests_for(files, "--json")
        return json.loads("\n".join(line for line in res.stdout.splitlines() if not line.startswith("# ")))

    for quote_path in ("true", "false"):
        repo.git.config("core.quotePath", quote_path)
        cafe = {b"tests/caf\xe9.tcl": b"proc check_cafe {} {\n  puts ok\n}\ncheck_cafe\n"}
        out = selected(cafe)
        assert out["tests"] == {"tests/caf\udce9.tcl": ["new test file (tests/*.tcl)"]}, (quote_path, out)
        assert tests_for(cafe).stdout_bytes == b"tests/caf\xe9.tcl\n"  # the runner's list: the name's own bytes
        selected({b"src/na\xefve.py": b"def f():\n    return 1\n"})  # not a test: still an answer


@pytest.mark.parametrize("gap", ["", "\n\n"])
@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize("imported", ["*", "sep"])
def test_tests_for_a_deleted_first_line_import(monkeypatch, graph, tmp_path, synced, gap, imported):
    """lib.py's first line, an import, is deleted: the diff puts the change on the new first line --
    a's header, or a blank line. A star import bound what no one knows, so every function may read
    it, and so may a test reading the module's names (c, `lib.sep`): load-time code, and the tests
    using the module. A named one: the tests of the functions reading what it bound (b, which reads
    sep), a's too when the change lands on its header, and the module's users, since a file
    importing it reads sep through it (c)."""
    expected = {"a", "b", "c"}  # (a: test_lib.py imports lib, so its tests use the module too)
    root = tmp_path / "r"
    (root / "tests").mkdir(parents=True)
    bodies = [("a", "    return x\n"), ("b", "    return sep + x\n")]
    (root / "lib.py").write_text(f"from os import {imported}\n" + gap + _lib(*bodies))
    (root / "tests" / "test_lib.py").write_text("import lib\nfrom lib import *\n\n\n" + "\n\n".join(
        f"def test_{n}():\n    assert {n}('') is not None\n" for n in "ab") + "\n\ndef test_c():\n    assert lib.sep\n")
    repo = _repo(root)
    _commit_all(repo, "recorded")
    _sync(graph, root)
    first = 2 + len(gap)  # a's header
    test_impact.ingest_coverage(graph, {**{f"tests/test_lib.py::test_{n}": {"lib.py": {first + 4 * i + 1}}
                                           for i, n in enumerate("ab")}, "tests/test_lib.py::test_c": {}}, complete=True)
    cli._advance_coverage_commit(graph, root, None)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    (root / "lib.py").write_text(gap + _lib(*bodies))
    if synced:
        _commit_all(repo, "drop the import")
        _sync(graph, root)
    assert _tests_for(root)[0] == expected
