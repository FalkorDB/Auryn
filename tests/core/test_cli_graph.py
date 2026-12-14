"""`auryn graph copy/expire/info/delete`, `AURYN_GRAPH` and `tests-for --merge-base`: the pieces a
CI job uses to give a pull request its own graph."""

from __future__ import annotations

import json
from uuid import uuid4

import git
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
        assert info["projects"] == [{"name": "repo", "commit": "abc", "copied_from": src, "copied_from_commit": "abc"}]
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
                        "projects": [{"name": "repo", "commit": "new", "copied_from": None, "copied_from_commit": None}]}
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
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--merge-base", "main", "--head", "HEAD"])
    assert res.exit_code == 0, res.output
    assert res.stdout.split() == ["tests/test_lib.py::test_a"]
    plain = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", "main", "--head", "HEAD"])
    assert sorted(plain.stdout.split()) == ["tests/test_lib.py::test_a", "tests/test_lib.py::test_b"]  # main's own change undone shows up too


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
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head])
    assert res.exit_code == 0, res.output
    assert res.stdout.split() == ["tests/test_lib.py::test_a"]
