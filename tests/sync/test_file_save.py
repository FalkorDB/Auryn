"""Trigger: file save / project save in a git working tree — an *uncommitted* edit, picked
up via git (diff vs the graph's base commit + `git status` for untracked). This is the
WorkingTreeSource path; correctness is again vs a full recompute of the current on-disk state.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from ._helpers import (
    GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir, python_report, run_git,
)
from auryn.core.graph_client import FalkorDBConfig, GraphWriter

BASE = {
    "app/__init__.py": "",
    "app/util.py": "def helper(x):\n    return x + 1\n",
    "app/service.py": "from app.util import helper\n\n\ndef greet(v):\n    return helper(v)\n",
    "main.py": "from app.service import greet\n\n\ndef run():\n    return greet(1)\n",
    "extra.py": "def spare():\n    return 0\n",
}
_UTIL = "app/util.py"


@pytest.fixture
def repo(tmp_path):
    r = GitRepo.init(tmp_path / "wt").write(BASE)
    r.commit("v1")
    return r


def _ground_truth(conn, root):
    """A full recompute of the current on-disk state into a fresh graph."""
    g = fresh_graph(conn, "wt_full")
    ingest_dir(GraphWriter(g), root, project="wt")
    return g


def _resync(g, root):
    return ingest_dir(GraphWriter(g), root, project="wt")


def test_single_file_save(repo, falkordb_connection):
    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)  # first ingest (full) — stamps base_commit
        repo.write({_UTIL: "def helper(x):\n    return x + 555\n"})  # uncommitted save
        report = _resync(g, repo.root)
        assert python_report(report).result.files_cached > 0, "expected the working-tree incremental path"

        f = _ground_truth(falkordb_connection, repo.root)
        try:
            assert_graphs_equal(dump(f), dump(g), "single file save")
        finally:
            drop(f)
    finally:
        drop(g)


def test_multi_file_save(repo, falkordb_connection):
    """Project save: several files changed at once, plus a brand-new untracked file and a
    deletion — all uncommitted."""
    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)
        repo.write({
            _UTIL: "def helper(x, y):\n    return x + y\n",          # signature change
            "app/service.py": "from app.util import helper\n\n\ndef greet(v):\n    return helper(v, 2)\n",
            "app/new_mod.py": "from app.util import helper\n\n\ndef nm():\n    return helper(7, 8)\n",  # untracked
        })
        repo.rm("extra.py")                                          # deletion
        report = _resync(g, repo.root)
        assert python_report(report).result.files_cached > 0

        f = _ground_truth(falkordb_connection, repo.root)
        try:
            assert_graphs_equal(dump(f), dump(g), "multi file save")
        finally:
            drop(f)
    finally:
        drop(g)


def test_revert_uncommitted_edit(repo, falkordb_connection):
    """Edit a file, sync, then revert it back to its committed content. `git diff HEAD` no
    longer flags it, so only the remembered dirty set makes the resync undo the graph's
    divergence — the case the base_commit+dirty_paths sidecar exists for."""
    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)
        repo.write({_UTIL: "def helper(x):\n    return x + 9999\n"})
        _resync(g, repo.root)                                        # graph now has the edit
        repo.write({_UTIL: BASE[_UTIL]})                             # revert to committed content
        report = _resync(g, repo.root)
        assert python_report(report).result.files_cached > 0

        f = _ground_truth(falkordb_connection, repo.root)           # == the committed v1
        try:
            assert_graphs_equal(dump(f), dump(g), "revert uncommitted edit")
        finally:
            drop(f)
    finally:
        drop(g)


def test_commit_then_save(repo, falkordb_connection):
    """HEAD moves between syncs (an edit is committed), then a new uncommitted edit — the diff
    must still be taken against the graph's stored base, catching both."""
    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)
        repo.write({_UTIL: "def helper(x):\n    return x + 2\n"})
        _resync(g, repo.root)                                        # sync the uncommitted edit
        repo.commit("promote util change")                          # HEAD advances
        repo.write({"main.py": "from app.service import greet\n\n\ndef run():\n    return greet(1) + greet(2)\n"})
        report = _resync(g, repo.root)                              # new uncommitted edit
        assert python_report(report).result.files_cached > 0

        f = _ground_truth(falkordb_connection, repo.root)
        try:
            assert_graphs_equal(dump(f), dump(g), "commit then save")
        finally:
            drop(f)
    finally:
        drop(g)


@pytest.mark.parametrize("remove", [False, True], ids=["edit", "delete"])
def test_gitignored_dependency_resync(repo, falkordb_connection, monkeypatch, remove):
    monkeypatch.setenv("AURYN_INGEST_DEPS", "1")
    dep = "vendor/dep.py"
    repo.write({".gitignore": "vendor/\n", dep: "def old_dependency():\n    return 1\n"})
    repo.commit("ignore vendored sources")

    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)
        assert g.ro_query("MATCH (n:Function {name: 'old_dependency'}) RETURN count(n)").result_set == [[1]]
        if remove:
            repo.rm(dep)
        else:
            repo.write({dep: "def new_dependency():\n    return 2\n"})

        _resync(g, repo.root)
        # Repeat without edits: recording the new tree hash must not conceal stale nodes.
        _resync(g, repo.root)
        assert g.ro_query("MATCH (n:Function {name: 'old_dependency'}) RETURN count(n)").result_set == [[0]]
        assert g.ro_query("MATCH (n:Function {name: 'new_dependency'}) RETURN count(n)").result_set == [
            [0 if remove else 1],
        ]
    finally:
        drop(g)


def test_a_repository_with_no_commit_yet_is_ingested(tmp_path, falkordb_connection):
    """Regression: with files but no commit, HEAD names a branch that doesn't exist yet, and asking
    it for its commit failed the language."""
    repo = GitRepo.init(tmp_path / "wt").write({"a.py": "def f():\n    return 1\n"})
    g = fresh_graph(falkordb_connection, "wt")
    try:
        assert python_report(_resync(g, repo.root)).error is None
        assert g.ro_query("MATCH (f:Function) RETURN f.name").result_set == [["f"]]
    finally:
        drop(g)


@pytest.mark.parametrize("args", [(), ("--if-registered",)], ids=["by-hand-and-watcher", "git-hook"])
def test_syncs_around_the_first_commit(tmp_path, falkordb_connection, monkeypatch, args):
    """A graph built before the first commit has no base to diff against, so `auryn sync` recomputes
    each change in full until a sync after that commit stamps the base. The save watcher runs it as a
    user does (`auryn sync PATH`), the git hooks with `--if-registered`."""
    from auryn import cli
    from auryn.core.app_config import RepoRegistration, register_repo

    repo = GitRepo.init(tmp_path / "wt").write(BASE)
    g = fresh_graph(falkordb_connection, "wt")
    monkeypatch.setattr(cli, "_migrate_schema_if_stale", lambda *a: None)
    monkeypatch.setattr(cli, "_resolve_connection", lambda *a: FalkorDBConfig())
    monkeypatch.setattr(cli, "connect", lambda config: g)
    register_repo(RepoRegistration(local_dir=str(repo.root), trigger="commit"))

    def sync():
        res = CliRunner().invoke(cli.cli, ["sync", *args, str(repo.root)])
        assert res.exit_code == 0, res.output

    def assert_current(step):
        f = _ground_truth(falkordb_connection, repo.root)
        try:
            assert_graphs_equal(dump(f), dump(g), step)
        finally:
            drop(f)

    try:
        sync()
        repo.write({_UTIL: "def helper(x):\n    return x + 2\n", "new.py": "def n():\n    return 1\n"})
        repo.rm("extra.py")
        sync()
        assert_current("edits before the first commit")

        repo.commit("first")
        sync()  # the same files: nothing to do, and still no base
        repo.write({_UTIL: "def helper(x):\n    return x + 3\n"}).rm("new.py")
        repo.commit("second")
        sync()
        assert_current("edits after the first commit")

        repo.write({_UTIL: "def helper(x):\n    return x + 4\n"})
        report = _resync(g, repo.root)
        assert python_report(report).result.files_cached > 0, "expected the incremental path once there is a base"
        assert_current("the next save")
    finally:
        drop(g)


def test_a_branch_with_no_commit_drops_the_old_base(repo, falkordb_connection):
    """On an orphan branch HEAD has no commit again, while the graph still holds the base and the
    dirty set of the last branch. An edit synced here and then undone is in neither, so diffing
    against that old base would leave the edit in the graph."""
    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)
        run_git(repo.root, "checkout", "-q", "--orphan", "fresh")
        for body in ("def helper(x):\n    return x + 9999\n", BASE[_UTIL]):  # an edit, then undone
            repo.write({_UTIL: body})
            assert python_report(_resync(g, repo.root)).error is None

        f = _ground_truth(falkordb_connection, repo.root)
        try:
            assert_graphs_equal(dump(f), dump(g), "an edit undone on an orphan branch")
        finally:
            drop(f)
    finally:
        drop(g)


def test_a_file_replaced_by_a_link_out_of_the_working_tree_drops_out(repo, falkordb_connection, tmp_path):
    """A tracked file replaced by a symlink to a file outside the repo is skipped by the listing, so
    the save resync must remove the file's old nodes, not keep them, and must not read the target:
    the incremental result equals a full recompute of the tree as it now is."""
    outside = tmp_path / "elsewhere" / "secret.py"
    outside.parent.mkdir()
    outside.write_text("def leaked():\n    return 1\n")
    g = fresh_graph(falkordb_connection, "wt")
    try:
        _resync(g, repo.root)
        assert g.ro_query("MATCH (n:Function {name: 'spare'}) RETURN count(n)").result_set == [[1]]
        repo.rm("extra.py")
        try:
            (repo.root / "extra.py").symlink_to(outside)
        except (OSError, NotImplementedError):  # Windows without the symlink privilege
            pytest.skip("this system can't create symlinks")
        report = _resync(g, repo.root)
        assert python_report(report).result.files_cached > 0, "expected the working-tree incremental path"

        assert g.ro_query("MATCH (n:Function) WHERE n.name IN ['spare', 'leaked'] RETURN count(n)").result_set == [[0]]
        f = _ground_truth(falkordb_connection, repo.root)
        try:
            assert_graphs_equal(dump(f), dump(g), "file replaced by an outside link")
        finally:
            drop(f)
    finally:
        drop(g)
