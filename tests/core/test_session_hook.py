"""The Claude Code SessionStart hook (core/session_hook.py): a short note naming the tools only in a
repo that has a graph, silence everywhere else, and it never fails a session start."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from auryn.core import session_hook
from auryn.core.app_config import RepoRegistration, register_repo

# OS-essential env vars the child interpreter needs to START (beyond the isolated HOME/AURYN_HOME +
# minimal PATH this suite deliberately uses). On Windows, `import auryn` pulls in asyncio ->
# `_overlapped`, whose Winsock init fails without SystemRoot (WinError 10106); a real Claude Code
# hook inherits the full user env, so carry these through.
_OS_ESSENTIAL_ENV = (
    "SystemRoot", "SYSTEMROOT", "SystemDrive", "windir", "PATHEXT", "COMSPEC",
    "TEMP", "TMP", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "APPDATA", "LOCALAPPDATA",
)


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "auryn-home"))


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "a.py").write_text("def f():\n    pass\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _run_hook(stdin: str, env_home: Path, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = {"AURYN_HOME": str(env_home), "PATH": "/usr/bin:/bin", "HOME": str(env_home)}
    env.update({k: os.environ[k] for k in _OS_ESSENTIAL_ENV if k in os.environ})
    return subprocess.run(
        [sys.executable, "-m", "auryn", "hook", "session-start"],
        input=stdin, capture_output=True, text=True, env=env, cwd=cwd, timeout=30,
    )


def test_silent_when_the_repo_has_no_graph(tmp_path):
    repo = _repo(tmp_path / "plain")
    assert session_hook.session_start(json.dumps({"cwd": str(repo)})) == ""

    proc = _run_hook(json.dumps({"session_id": "s", "cwd": str(repo), "source": "startup"}), tmp_path / "auryn-home")
    assert proc.returncode == 0
    assert proc.stdout == ""


@pytest.mark.parametrize("stdin", ["", "not json", json.dumps({"cwd": "/no/such/dir/anywhere"}), "[1, 2]"])
def test_never_fails_on_bad_input(tmp_path, stdin):
    proc = _run_hook(stdin, tmp_path / "auryn-home", cwd=tmp_path)
    assert proc.returncode == 0 and proc.stdout == ""


def test_never_fails_on_a_corrupt_config(tmp_path):
    home = tmp_path / "auryn-home"
    home.mkdir()
    (home / "config.toml").write_text("this is [[[ not toml")
    repo = _repo(tmp_path / "r")
    assert session_hook.session_start(json.dumps({"cwd": str(repo)})) == ""
    proc = _run_hook(json.dumps({"cwd": str(repo)}), home)
    assert proc.returncode == 0 and proc.stdout == ""


def test_prints_a_short_note_naming_related_for_an_indexed_repo(tmp_path):
    repo = _repo(tmp_path / "indexed")
    register_repo(RepoRegistration(local_dir=str(repo.resolve())))

    note = session_hook.session_start(json.dumps({"cwd": str(repo / ".")}))
    assert "indexed" in note and len(note) <= 650
    # worded as a rule with a trigger, the load step, and subagent propagation
    assert "Before your first Grep, Glob or source-file read for ANY codebase question" in note
    assert "editing included" in note
    assert "ToolSearch select:mcp__auryn__locate,mcp__auryn__search_code,mcp__auryn__related,mcp__auryn__get_entities" in note
    assert "every subagent prompt" in note

    proc = _run_hook(json.dumps({"cwd": str(repo)}), tmp_path / "auryn-home")
    assert proc.returncode == 0 and proc.stdout.strip() == note


def test_the_rule_names_the_tools_of_the_profile(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    default = session_hook.note(repo)
    assert "mcp__auryn__locate" in default and "mcp__auryn__ask" not in default
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    note = session_hook.note(repo)
    assert "It returns the code itself" in note and "mcp__auryn__ask" in note
    # the explore tool is always loaded, so the rule has no load step
    assert "mcp__auryn__locate" not in note and "ToolSearch" not in note


def test_a_linked_worktree_finds_its_main_checkouts_graph(tmp_path):
    main = _repo(tmp_path / "main")
    register_repo(RepoRegistration(local_dir=str(main.resolve()), graph_name="custom-graph"))
    _git(main, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "feature")
    sub = tmp_path / "wt" / "deep"
    sub.mkdir()

    assert "mcp__auryn__related" in session_hook.session_start(json.dumps({"cwd": str(sub)}))
    # the MCP server resolves the same graph (instead of an empty per-worktree one)
    assert session_hook.graph_name_for(sub) == "custom-graph"
    assert session_hook.graph_name_for(_repo(tmp_path / "other")) is None


def test_settings_merge_is_idempotent_and_keeps_other_hooks():
    other = {"hooks": [{"type": "command", "command": "python3 other.py hook-session-start"}]}
    settings = {"model": "x", "hooks": {"SessionStart": [other], "PreToolUse": [{"hooks": []}]}}
    entries = session_hook.hook_entries(["/py", "-m", "auryn", "mcp"])

    session_hook.add_to_settings(settings, entries)
    session_hook.add_to_settings(settings, entries)  # re-install replaces, never duplicates
    start = settings["hooks"]["SessionStart"]
    assert start[0] == other and len(start) == 2
    assert start[1]["hooks"][0]["command"] == "/py -m auryn hook session-start"
    pre = settings["hooks"]["PreToolUse"]
    assert pre[0] == {"hooks": []} and len(pre) == 2
    assert pre[1]["matcher"] == "Grep|Glob|Bash|mcp__auryn__.*"
    assert pre[1]["hooks"][0]["command"] == "/py -m auryn hook pre-tool-use"

    assert session_hook.remove_from_settings(settings) is True
    assert settings["hooks"] == {"SessionStart": [other], "PreToolUse": [{"hooks": []}]}
    assert settings["model"] == "x"
    assert session_hook.remove_from_settings(settings) is False


def test_claude_code_install_registers_the_hooks_and_uninstall_removes_them(tmp_path):
    from auryn.core.agents import ClaudeCode

    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"theme": "dark"}))
    ok = lambda cmd: subprocess.CompletedProcess(cmd, 0, "", "")  # noqa: E731
    cc = ClaudeCode(run=ok, skills_dir=tmp_path / "skills", settings_path=settings)

    reg = cc.register(["/venv/bin/python", "-m", "auryn", "mcp"])
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark"
    [start] = data["hooks"]["SessionStart"]
    assert start["hooks"][0]["command"] == "/venv/bin/python -m auryn hook session-start"
    [pre] = data["hooks"]["PreToolUse"]
    assert pre["hooks"][0]["command"] == "/venv/bin/python -m auryn hook pre-tool-use"

    cc.deregister(reg)
    assert json.loads(settings.read_text()) == {"theme": "dark"}


def test_agents_md_is_opt_in(tmp_path, monkeypatch):
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    by_name = {a.name: a for a in agents.default_adapters()}
    assert by_name["agents-md"].detect() is False  # still listed, so uninstall can clean up
    assert {a.name: a for a in agents.default_adapters(agents_md=True)}["agents-md"].detect() is True


# -- hook ownership (#889 review: preserve user commands in a shared group; no substring match) ---

_SERVER_CMD = ["/py", "-m", "auryn", "mcp"]


def test_remove_preserves_a_user_command_sharing_our_group():
    settings = {"hooks": {"PreToolUse": [
        {"matcher": "Grep|Glob|Bash|mcp__auryn__.*", "hooks": [
            {"type": "command", "command": "my-linter"},
            {"type": "command", "command": "/py -m auryn hook pre-tool-use"},
        ]},
    ]}}
    assert session_hook.remove_from_settings(settings) is True
    group = settings["hooks"]["PreToolUse"][0]
    cmds = [h["command"] for h in group["hooks"]]
    assert "my-linter" in cmds and not any("auryn hook" in c for c in cmds)
    assert group["matcher"] == "Grep|Glob|Bash|mcp__auryn__.*"  # matcher survives


def test_remove_drops_a_group_that_held_only_ours():
    settings = {"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "/py -m auryn hook session-start"}]},
    ]}}
    assert session_hook.remove_from_settings(settings) is True
    assert "hooks" not in settings  # the only event's only group is gone


def test_a_user_command_that_merely_mentions_ours_is_not_removed():
    settings = {"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "printf '%s' 'auryn hook session-start'"}]},
    ]}}
    assert session_hook.remove_from_settings(settings) is False
    assert settings["hooks"]["SessionStart"]  # the look-alike user hook is intact


def test_an_unquoted_mention_of_our_tokens_is_not_removed():
    # CodeRabbit #889: `echo auryn hook session-start` splits into the bare tokens but is a USER
    # command, not our `-m auryn hook` / console-script invocation -- it must survive reinstall.
    settings = {"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "echo auryn hook session-start"}]},
    ]}}
    assert session_hook.remove_from_settings(settings) is False
    assert settings["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "echo auryn hook session-start"


def test_both_generated_forms_are_recognized_as_ours():
    assert session_hook._is_our_command("/usr/bin/python3 -m auryn hook session-start")
    assert session_hook._is_our_command("auryn hook pre-tool-use")           # console-script
    assert session_hook._is_our_command("/opt/venv/bin/auryn hook session-start")  # path'd console-script
    assert not session_hook._is_our_command("echo auryn hook session-start")  # mention
    assert not session_hook._is_our_command("python -m auryn mcp && echo auryn hook session-start")


def test_add_replaces_our_command_but_keeps_the_user_one():
    settings = {"hooks": {"SessionStart": [
        {"hooks": [
            {"type": "command", "command": "user-start"},
            {"type": "command", "command": "/old -m auryn hook session-start"},
        ]},
    ]}}
    session_hook.add_to_settings(settings, session_hook.hook_entries(_SERVER_CMD))
    cmds = [h["command"] for g in settings["hooks"]["SessionStart"] for h in g["hooks"]]
    assert "user-start" in cmds
    ours = [c for c in cmds if "auryn hook session-start" in c]
    assert len(ours) == 1 and "/py" in ours[0]  # old auryn command replaced, exactly one remains
