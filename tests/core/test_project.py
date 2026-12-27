"""Repo/graph-name resolution: which directory a command targets and the graph it maps to."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from auryn.core.project import default_graph_name, enter_editor_workspace, graph_name_for_repo, resolve_project_root


def test_resolve_prefers_explicit_path_over_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "elsewhere"))
    assert resolve_project_root(str(tmp_path)) == tmp_path.resolve()


def test_resolve_uses_claude_project_dir_when_no_path(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    assert resolve_project_root() == tmp_path.resolve()


def test_resolve_falls_back_to_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root() == tmp_path.resolve()


def test_default_graph_name_is_stable_and_path_unique():
    name = default_graph_name(Path("/work/acme-app"))
    assert name == default_graph_name(Path("/work/acme-app"))  # deterministic
    assert name.startswith("acme-app-")
    # same basename, different absolute path -> different graph (no collision)
    assert name != default_graph_name(Path("/other/acme-app"))


def test_graph_name_for_repo_strips_git_and_sanitizes():
    name = graph_name_for_repo("https://github.com/you/Acme.App.git")
    assert name.startswith("Acme_App-")  # ".git" stripped, "." sanitized
    assert name == graph_name_for_repo("https://github.com/you/Acme.App.git")  # deterministic


def _start_in(monkeypatch, cwd, home):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "")  # set first, so what the code sets is undone
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    monkeypatch.chdir(cwd)


@pytest.mark.parametrize("cwd, project_dir", [("home", "mine"), ("mine", None), ("mine", "mine")])
def test_another_agents_server_keeps_its_project_in_cursors_terminal(tmp_path, monkeypatch, cwd, project_dir):
    # Started from a terminal inside Cursor, it may inherit the variable that names Cursor's folder.
    for d in ("home", "mine", "cursors"):
        (tmp_path / d).mkdir()
    _start_in(monkeypatch, tmp_path / cwd, tmp_path / "home")
    if project_dir:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / project_dir))
    monkeypatch.setenv("WORKSPACE_FOLDER_PATHS", str(tmp_path / "cursors"))
    enter_editor_workspace()
    assert Path.cwd() == (tmp_path / cwd).resolve()
    assert os.environ.get("CLAUDE_PROJECT_DIR") == (str(tmp_path / project_dir) if project_dir else None)
    assert resolve_project_root() == (tmp_path / "mine").resolve()


@pytest.mark.parametrize("folders, expected", [
    ("{a}", "a"), ("{a},{b}", "a"), ("{c}", "c,d"), ("{c},{b}", "c,d"), ("", None), ("/no/such/folder", None)])
def test_cursors_open_folder_becomes_the_project(tmp_path, monkeypatch, folders, expected):
    # Cursor starts MCP servers in the home folder: "." must not mean the home folder.
    home = tmp_path / "home"
    for d in (home, tmp_path / "a", tmp_path / "b", tmp_path / "c,d"):
        d.mkdir()
    _start_in(monkeypatch, home, home)
    monkeypatch.setenv("WORKSPACE_FOLDER_PATHS",
                       folders.format(a=tmp_path / "a", b=tmp_path / "b", c=tmp_path / "c,d"))
    enter_editor_workspace()
    wanted = (tmp_path / expected if expected else home).resolve()
    assert resolve_project_root() == wanted and resolve_project_root(".") == wanted


def test_a_relative_auryn_home_stays_out_of_cursors_project(tmp_path, monkeypatch):
    # Auryn's home holds hook modules it runs: a repo must not get to supply it.
    from auryn.core.home import home_dir

    for d in ("home", "repo"):
        (tmp_path / d).mkdir()
    _start_in(monkeypatch, tmp_path / "home", tmp_path / "home")
    monkeypatch.setenv("AURYN_HOME", "state")
    monkeypatch.setenv("WORKSPACE_FOLDER_PATHS", str(tmp_path / "repo"))
    enter_editor_workspace()
    assert Path.cwd() == (tmp_path / "repo").resolve()
    assert home_dir().resolve() == (tmp_path / "home" / "state").resolve()
