"""A graph can hold a path outside the repository, as written in the code: a Tcl test's
`source "../../../tests/support/cli.tcl"` (relative to where it runs, not to its file) leaves the
graph a file named that way. `tests-for` must read such a path as no text, not hand it to git: `git
cat-file --batch` exits on a name outside the repository, and every later read then failed (a push
to Valkey's default branch that changed a workflow crashed its recording, so the graph stayed at
the commit before, and every later push and pull request hit the same diff)."""
from __future__ import annotations

import json
import os

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {
    "src/lib.c": "int f(int x) {\n    return x + 1;\n}\n",
    "tests/support/cli.tcl": "proc run_cli {args} {\n    return $args\n}\n",
    "tests/unit/lib.tcl": "source tests/support/cli.tcl\nrun_cli f 1\n",
    # sentinel's tests run from their own folder: this path is outside the repository from the root
    "tests/sentinel/tests/07-down.tcl": 'source "../../../tests/helpers/sentinel.tcl"\nrun_cli x\n',
    ".github/workflows/ci.yml": "on: push\n",
}
ACTOR = git.Actor("T", "t@example.com")


def _setup(graph, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    repo.git.add(A=True)
    base = repo.index.commit("base", author=ACTOR, committer=ACTOR).hexsha
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    assert any(p.startswith("../") for p in test_impact.module_nodes(graph)), test_impact.module_nodes(graph)
    test_impact.mark_tests(graph, ["tests/unit/lib.tcl"], str(root))
    test_impact.ingest_coverage(graph, {"tests/unit/lib.tcl": {"src/lib.c": {2}}}, complete=True)
    test_impact.set_coverage_commit(graph, base)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, repo, base


def _json(root, base):
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD", "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return json.JSONDecoder().raw_decode(res.stdout[res.stdout.index("{"):])[0]


def test_a_workflow_change_with_a_path_outside_the_repository_in_the_graph(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (root / ".github/workflows/ci.yml").write_text("on: [push, pull_request]\n")
    repo.git.add(A=True)
    repo.index.commit("ci", author=ACTOR, committer=ACTOR)
    doc = _json(root, base)
    assert ".github/workflows/ci.yml" in doc["run_all"], doc


def test_no_path_outside_the_repository_is_read(tmp_path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "secret.txt").write_text("outside\n")
    (tmp_path / "repo" / "a.txt").write_text("inside\n")
    root = str(tmp_path / "repo")
    assert test_impact._read(root, "a.txt") == "inside\n"
    for path in ("../secret.txt", "x/../../secret.txt", str(tmp_path / "secret.txt"), "..", ""):
        assert test_impact._read(root, path) is None, path


def test_no_link_out_of_the_checkout_is_read(tmp_path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "secret.txt").write_text("outside\n")
    (tmp_path / "repo" / "a.txt").write_text("inside\n")
    try:
        (tmp_path / "repo" / "out.txt").symlink_to(tmp_path / "secret.txt")
        (tmp_path / "repo" / "in.txt").symlink_to(tmp_path / "repo" / "a.txt")
    except OSError:  # (Windows without the privilege to make links)
        pytest.skip("no symlinks here")
    root = str(tmp_path / "repo")
    assert test_impact._read(root, "out.txt") is None
    assert test_impact._read(root, "in.txt") == "inside\n"  # a link inside the repository reads


def test_a_drive_like_name_is_a_file_name_off_windows():
    assert test_impact._in_repo("C:test_a.py") is (os.name != "nt")
    assert test_impact._in_repo("x\\..\\..\\secret.txt") is (os.name != "nt")


def test_the_working_tree_reads_no_link_out_of_it(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    (tmp_path / "secret.txt").write_text("outside\n")
    try:
        (root / "tests" / "unit" / "link.tcl").symlink_to(tmp_path / "secret.txt")
    except OSError:
        pytest.skip("no symlinks here")
    (root / ".github/workflows/ci.yml").write_text("on: [push, pull_request]\n")  # unstaged: the working tree
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
