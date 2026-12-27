"""install/uninstall orchestration (with a fake agent adapter) and the Claude Code adapter's
register/deregister (with a fake command runner + temp skills dir). No real `claude` CLI, no
touching a real agent config."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from auryn.core.app_config import (
    AgentRegistration,
    Backend,
    Config,
    RepoRegistration,
    load_config,
    save_config,
)
from auryn.core.install import do_install, do_uninstall


class _FakeAgent:
    """Records register/deregister calls; always 'detected'."""

    name = "fake"

    def __init__(self):
        self.registered_command = None
        self.deregistered = None

    def detect(self):
        return True

    def register(self, server_command):
        self.registered_command = server_command
        return AgentRegistration(name=self.name, scope="user", server_name="auryn", skill_path="/tmp/skill")

    def deregister(self, reg):
        self.deregistered = reg


def test_install_registers_detected_agents_and_persists(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    agent = _FakeAgent()
    cfg = do_install(Backend(mode="local"), adapters=[agent], server_command=["PY", "-m", "auryn", "mcp"])

    assert agent.registered_command == ["PY", "-m", "auryn", "mcp"]
    assert [a.name for a in cfg.agents] == ["fake"]
    assert [a.name for a in load_config().agents] == ["fake"]  # written to config.toml


def test_install_skips_undetected_agents(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))

    class _Absent:
        name = "absent"

        def detect(self):
            return False

        def register(self, server_command):  # pragma: no cover - must not be called
            raise AssertionError("register called for an undetected agent")

    cfg = do_install(Backend(mode="local"), adapters=[_Absent()], server_command=["x"])
    assert cfg.agents == ()


def test_an_agent_whose_folder_cannot_be_read_does_not_stop_the_install(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))

    class _Unreadable:
        name = "unreadable"

        def detect(self):
            raise PermissionError("no access")

    do_install(Backend(mode="local"), adapters=[_FakeAgent(), _Unreadable()], server_command=["x"])
    assert [a.name for a in load_config().agents] == ["fake"]  # on record, so uninstall can reverse it


def test_uninstall_reverses_manifest_and_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    agent = _FakeAgent()
    do_install(Backend(mode="local"), adapters=[agent], server_command=["x"])

    prior = do_uninstall(adapters=[agent])
    assert agent.deregistered is not None and agent.deregistered.name == "fake"
    assert [a.name for a in prior.agents] == ["fake"]  # returns what it removed
    assert load_config().agents == ()  # manifest cleared, backend kept


def test_reinstall_and_uninstall_keep_the_rest_of_the_config(tmp_path, monkeypatch):
    """`install` is re-runnable and a plain `uninstall` keeps the data: both rewrite the backend /
    agents only. The repo registry, a disabled hook and the embed setting must survive -- losing
    the registry orphans every ingested repo's graph name and hook target."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    repo = RepoRegistration(local_dir="/work/api", graph_name="shared", project_name="api", trigger="save")
    save_config(Config(repos=(repo,), disabled_hooks=("http-endpoints",), embed_mode="inline"))

    agent = _FakeAgent()
    do_install(Backend(mode="remote", host="db", port=6400), adapters=[agent], server_command=["x"])
    cfg = load_config()
    assert (cfg.backend.mode, cfg.backend.host, [a.name for a in cfg.agents]) == ("remote", "db", ["fake"])
    assert (cfg.repos, cfg.disabled_hooks, cfg.embed_mode) == ((repo,), ("http-endpoints",), "inline")

    do_uninstall(adapters=[agent])
    cfg = load_config()
    assert (cfg.agents, cfg.backend.host) == ((), "db")
    assert (cfg.repos, cfg.disabled_hooks, cfg.embed_mode) == ((repo,), ("http-endpoints",), "inline")


def test_reinstall_keeps_an_agent_this_run_did_not_register(tmp_path, monkeypatch):
    """The manifest is what `uninstall` reverses, so a re-run must not drop an agent an earlier run
    registered just because it isn't detected now (its CLI off PATH in this shell): the entry
    would stay in that agent's config for good. The returned Config still lists this run only."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    save_config(Config(agents=(AgentRegistration(name="cursor", config_path="/home/u/.cursor/mcp.json"),)))

    for _ in range(2):  # a second re-run replaces `fake`'s entry, never duplicates it
        cfg = do_install(Backend(mode="local"), adapters=[_FakeAgent()], server_command=["x"])
        assert [a.name for a in cfg.agents] == ["fake"]
        assert [a.name for a in load_config().agents] == ["cursor", "fake"]


def test_install_stops_on_an_unreadable_config_before_touching_any_agent(tmp_path, monkeypatch):
    """A config.toml that isn't valid TOML: `install` used to register every agent and only then
    crash reading it -- agents wired up, no manifest to reverse them. It now stops first (the CLI
    with one line naming the file) and leaves both the agents and the file alone."""
    import tomllib

    from click.testing import CliRunner

    from auryn.cli import cli

    home = tmp_path / "cg"
    home.mkdir()
    (home / "config.toml").write_text("[backend\n")
    monkeypatch.setenv("AURYN_HOME", str(home))
    agent = _FakeAgent()
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [agent])

    with pytest.raises(tomllib.TOMLDecodeError):
        do_install(Backend(mode="local"), adapters=[agent], server_command=["x"])
    # not TOML; TOML, but not a section; not text -- an error whose repr holds the whole file; an
    # agent name that isn't text (it failed only after registering); a URL in the port's place;
    # one typed as a table name, twice -- the TOML error repeats the name
    for unreadable in (b"[backend\n", b"backend = 1\n", b'[backend]\npassword = "hunter2"\n\xff',
                       b'[[install.agents]]\nname = ["cursor"]\n',
                       b'["redis://u:hunter2@h"]\n["redis://u:hunter2@h"]\n',
                       b'[backend]\nmode = "remote"\nport = "redis://u:hunter2@h"\n'):
        (home / "config.toml").write_bytes(unreadable)
        result = CliRunner().invoke(cli, ["install", "-y"])

        assert result.exit_code == 1 and "config.toml can't be read" in result.output
        assert "hunter2" not in result.output
        assert agent.registered_command is None
        assert (home / "config.toml").read_bytes() == unreadable


@pytest.mark.parametrize("way_out", ["`claude` is back on PATH", "--force"])
def test_uninstall_goes_on_past_an_agent_it_cannot_deregister(tmp_path, monkeypatch, way_out):
    """A recorded agent whose CLI is gone (`claude` off PATH, the agent removed) raises on
    deregister. That must not stop the uninstall: the agents after it are still reversed. The
    one that failed stays in the manifest -- and `--purge` keeps the home dir with it -- so the
    next run has something to retry from; the CLI names only what it did deregister, and fails.
    When the agent is gone for good no retry can ever succeed: `--force` forgets it all the same."""
    from click.testing import CliRunner

    from auryn.cli import cli

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))

    class _Gone(_FakeAgent):
        name = "gone"

        def deregister(self, reg):
            raise FileNotFoundError("claude")

    gone, agent = _Gone(), _FakeAgent()
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [gone, agent])
    do_install(Backend(mode="local"), server_command=["x"])

    result = CliRunner().invoke(cli, ["uninstall", "--yes", "--purge"])

    assert agent.deregistered is not None
    assert [a.name for a in load_config().agents] == ["gone"]
    assert result.exit_code == 1 and "Deregistered from: fake\n" in result.output
    assert "Could not deregister from: gone" in result.output and "Removed ~/.auryn" not in result.output
    assert "run `auryn uninstall --purge` again" in result.output and "--force" in result.output  # finishes what was asked

    if way_out == "--force":
        result = CliRunner().invoke(cli, ["uninstall", "--yes", "--purge", "--force"])
        assert "Forgot without deregistering: gone" in result.output and "Deregistered from" not in result.output
    else:
        monkeypatch.setattr(_Gone, "deregister", lambda self, reg: None)
        result = CliRunner().invoke(cli, ["uninstall", "--yes", "--purge"])
        assert "Deregistered from: gone\n" in result.output

    assert result.exit_code == 0
    assert not (tmp_path / "cg").exists()


def test_uninstall_purge_removes_home(tmp_path, monkeypatch):
    home = tmp_path / "cg"
    monkeypatch.setenv("AURYN_HOME", str(home))
    do_install(Backend(mode="local"), adapters=[_FakeAgent()], server_command=["x"])
    assert home.exists()
    do_uninstall(purge=True, adapters=[_FakeAgent()])
    assert not home.exists()


# ── Claude Code adapter (fake runner; never invokes the real CLI) ────────────
def _ok(cmd):
    return subprocess.CompletedProcess(cmd, 0, "", "")


def test_claudecode_register_then_deregister(tmp_path):
    from auryn.core.agents import ClaudeCode

    ran: list[list[str]] = []

    def run(cmd):
        ran.append(cmd)
        return _ok(cmd)

    cc = ClaudeCode(run=run, skills_dir=tmp_path / "skills", config_path=tmp_path / "claude.json")
    reg = cc.register(["PY", "-m", "auryn", "mcp"])

    assert ["claude", "mcp", "add", "-s", "user", "auryn", "--", "PY", "-m", "auryn", "mcp"] in ran
    assert (tmp_path / "skills" / "auryn" / "SKILL.md").exists()  # bundled skill copied
    assert reg.skill_path == str(tmp_path / "skills" / "auryn")

    cc.deregister(reg)
    assert ["claude", "mcp", "remove", "-s", "user", "auryn"] in ran
    assert not (tmp_path / "skills" / "auryn").exists()  # skill removed


def test_claudecode_deregister_leaves_the_users_own_files_in_the_skill_dir(tmp_path):
    # Uninstall removes what install copied -- not the whole folder: a file the user added next
    # to the bundled skill (a note, their own variant) is theirs and must survive.
    from auryn.core.agents import ClaudeCode

    skill = tmp_path / "skills" / "auryn"
    skill.mkdir(parents=True)
    (skill / "MINE.md").write_text("mine")

    cc = ClaudeCode(run=_ok, skills_dir=tmp_path / "skills")
    reg = cc.register(["PY", "-m", "auryn", "mcp"])
    assert (skill / "SKILL.md").exists()

    cc.deregister(reg)
    assert not (skill / "SKILL.md").exists()  # ours: gone
    assert (skill / "MINE.md").read_text() == "mine"  # theirs: untouched


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs privilege on Windows (os.symlink raises)")
def test_claudecode_never_reaches_through_a_symlinked_skill_dir(tmp_path):
    # After install the user replaces the skill folder with a link to a skill they maintain
    # elsewhere. Its SKILL.md has the bundled file's name but is theirs: a re-install must not
    # copy the bundled skill over it through the link (it still registers the MCP server), and
    # uninstall must not follow the link and delete it.
    from auryn.core.agents import ClaudeCode

    cc = ClaudeCode(run=_ok, skills_dir=tmp_path / "skills")
    reg = cc.register(["PY", "-m", "auryn", "mcp"])

    theirs = tmp_path / "my-skill"
    theirs.mkdir()
    (theirs / "SKILL.md").write_text("mine")
    skill = tmp_path / "skills" / "auryn"
    (skill / "SKILL.md").unlink()
    skill.rmdir()
    skill.symlink_to(theirs, target_is_directory=True)

    reinstalled = cc.register(["PY", "-m", "auryn", "mcp"])
    assert reinstalled.skill_path is None and reinstalled.server_name == "auryn"
    assert [p.name for p in theirs.iterdir()] == ["SKILL.md"]
    assert (theirs / "SKILL.md").read_text() == "mine"

    cc.deregister(reg)
    cc.deregister(reinstalled)
    assert (theirs / "SKILL.md").read_text() == "mine"


@pytest.mark.parametrize("denied_call", ["unlink", "is_symlink"])
def test_claudecode_deregister_carries_on_past_a_file_it_cannot_remove(tmp_path, monkeypatch, denied_call):
    # Best-effort, as the rmtree(ignore_errors=True) it replaced: an unremovable skill file -- or a
    # skills folder it cannot even look into -- must not raise out of deregister and strand the
    # agents and the manifest after it.
    from pathlib import Path

    from auryn.core.agents import ClaudeCode

    cc = ClaudeCode(run=_ok, skills_dir=tmp_path / "skills")
    reg = cc.register(["PY", "-m", "auryn", "mcp"])

    def denied(self, *a, **k):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, denied_call, denied)
    cc.deregister(reg)  # does not raise
    assert (tmp_path / "skills" / "auryn" / "SKILL.md").exists()  # and leaves what it couldn't check


def test_claudecode_register_sets_always_load(tmp_path):
    # `claude mcp add` can't set alwaysLoad, so register() patches the config it wrote so the
    # server's tools load into the agent's INITIAL tool list instead of being deferred.
    from auryn.core.agents import ClaudeCode

    cfg = tmp_path / "claude.json"
    cfg.write_text(json.dumps({"mcpServers": {"auryn": {"type": "stdio", "command": "PY", "args": ["-m", "auryn", "mcp"]}}}))

    cc = ClaudeCode(run=_ok, skills_dir=tmp_path / "skills", config_path=cfg)
    cc.register(["PY", "-m", "auryn", "mcp"])

    entry = json.loads(cfg.read_text())["mcpServers"]["auryn"]
    assert entry["alwaysLoad"] is True  # tools surfaced upfront, not hidden behind tool-search
    assert entry["command"] == "PY" and entry["args"] == ["-m", "auryn", "mcp"]  # other fields preserved


def test_claudecode_register_always_load_is_best_effort(tmp_path):
    # No config file yet (or an unwritten one) -> register still succeeds; the server just stays
    # deferred rather than erroring. Also must not clobber an unparseable config.
    from auryn.core.agents import ClaudeCode

    missing = tmp_path / "nope.json"
    reg = ClaudeCode(run=_ok, skills_dir=tmp_path / "skills", config_path=missing).register(["PY", "-m", "auryn", "mcp"])
    assert reg.skill_path and not missing.exists()  # didn't raise, didn't create a bogus file

    junk = tmp_path / "junk.json"
    junk.write_text("{not json")
    ClaudeCode(run=_ok, skills_dir=tmp_path / "skills2", config_path=junk).register(["PY", "-m", "auryn", "mcp"])
    assert junk.read_text() == "{not json"  # left untouched


def test_claudecode_always_load_write_failure_is_non_fatal(tmp_path, monkeypatch):
    # Patching the config is strictly best-effort: if the write raises (read-only / raced fs), the
    # agent must still register (server stays, tools just deferred) rather than aborting install.
    from auryn.core import agents

    cfg = tmp_path / "claude.json"
    cfg.write_text(json.dumps({"mcpServers": {"auryn": {"command": "PY"}}}))

    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("read-only fs")

    monkeypatch.setattr(agents, "_write_config", boom)
    reg = agents.ClaudeCode(run=_ok, skills_dir=tmp_path / "skills", config_path=cfg).register(["PY", "-m", "auryn", "mcp"])
    assert calls, "the alwaysLoad write must have actually been attempted (failure path exercised)"
    assert reg.skill_path  # ...yet register still completed despite the write failure


def test_claudecode_always_load_skips_when_config_changed_mid_patch(tmp_path, monkeypatch):
    # Claude Code also writes ~/.claude.json during sessions, and the alwaysLoad patch rewrites the
    # WHOLE file. If it changes between our snapshot read and the write, skip rather than clobber the
    # concurrent writer (the server just stays deferred). Narrows the read-modify-write race.
    from auryn.core import agents

    cfg = tmp_path / "claude.json"
    snapshot = json.dumps({"mcpServers": {"auryn": {"command": "PY"}}})
    cfg.write_text(snapshot)
    changed = json.dumps({"mcpServers": {"auryn": {"command": "PY"}, "other": {"command": "X"}}})

    # Snapshot read returns the original; the re-read just before writing sees a concurrent change.
    seq = [snapshot, changed]
    monkeypatch.setattr(agents.Path, "read_text", lambda self, *a, **k: seq.pop(0) if seq else changed)
    writes = []
    monkeypatch.setattr(agents, "_write_config", lambda p, d: writes.append(d))

    agents.ClaudeCode(run=_ok, skills_dir=tmp_path / "skills", config_path=cfg)._enable_always_load()
    assert not writes, "the whole-file rewrite must be skipped when the config changed under us"


def test_claudecode_config_path_honors_claude_config_dir(tmp_path, monkeypatch):
    # `claude mcp add` writes to $CLAUDE_CONFIG_DIR/.claude.json when that env is set, so the
    # alwaysLoad patch must target the same file -- not ~/.claude.json (a possibly-unrelated profile).
    from pathlib import Path

    from auryn.core.agents import ClaudeCode

    monkeypatch.delenv("AURYN_CLAUDE_CONFIG", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfgdir"))
    assert ClaudeCode()._claude_config() == tmp_path / "cfgdir" / ".claude.json"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert ClaudeCode()._claude_config() == Path.home() / ".claude.json"  # falls back to home dir


def test_write_config_preserves_mode_and_is_clean(tmp_path):
    # Security: replacing a 0600 config (may hold MCP env/secrets) must not widen it; a new file is
    # created owner-only; and no stray temp files are left behind.
    import os
    import stat
    from auryn.core.agents import _write_config

    # The mode-bit assertions are POSIX-only: native Windows chmod honors just the read-only bit, so
    # S_IMODE reports a writable file as 0o666, not 0o600. Gate them by platform (the file content /
    # no-stray-temp checks still run everywhere); Windows access control would be a separate check.
    posix = os.name == "posix"

    existing = tmp_path / "cfg.json"
    existing.write_text("{}")
    os.chmod(existing, 0o600)
    _write_config(existing, {"mcpServers": {"auryn": {"alwaysLoad": True}}})
    if posix:
        assert stat.S_IMODE(existing.stat().st_mode) == 0o600
    assert json.loads(existing.read_text())["mcpServers"]["auryn"]["alwaysLoad"] is True

    new = tmp_path / "new.json"
    _write_config(new, {"x": 1})
    if posix:
        assert stat.S_IMODE(new.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))  # no leftover temp files


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs privilege on Windows (os.symlink raises)")
def test_write_config_follows_symlink(tmp_path):
    # A symlinked config (e.g. managed dotfiles) must be updated at its target, not have the link
    # replaced by a regular file -- which a naive atomic rename would do.
    from auryn.core.agents import _write_config

    real = tmp_path / "real" / "claude.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = tmp_path / "claude.json"
    link.symlink_to(real)

    _write_config(link, {"ok": True})

    assert link.is_symlink()  # link preserved
    assert json.loads(real.read_text())["ok"] is True  # the target received the update


def test_claudecode_register_raises_when_add_fails(tmp_path):
    from auryn.core.agents import ClaudeCode

    def run(cmd):
        rc = 1 if "add" in cmd else 0  # `remove` (idempotent clear) ok, `add` fails
        return subprocess.CompletedProcess(cmd, rc, "", "boom")

    cc = ClaudeCode(run=run, skills_dir=tmp_path / "skills", config_path=tmp_path / "claude.json")
    with pytest.raises(RuntimeError, match="claude mcp add"):
        cc.register(["x"])


def test_codex_register_then_deregister():
    from auryn.core.agents import CodexCli

    ran: list[list[str]] = []

    def run(cmd):
        ran.append(cmd)
        return _ok(cmd)

    cx = CodexCli(run=run, binary="codex")
    reg = cx.register(["PY", "-m", "auryn", "mcp"])

    # Delegates to `codex mcp add` so Codex owns its TOML config; idempotent clear runs first.
    # The `ask` profile: its session note sends questions about a named symbol to that tool.
    assert ["codex", "mcp", "add", "auryn", "--env", "AURYN_MCP_TOOLS=ask", "--", "PY", "-m", "auryn", "mcp"] in ran
    assert reg.name == "codex" and reg.server_name == "auryn"

    cx.deregister(reg)
    assert ["codex", "mcp", "remove", "auryn"] in ran


def test_codex_register_raises_when_add_fails():
    from auryn.core.agents import CodexCli

    def run(cmd):
        rc = 1 if "add" in cmd else 0  # `remove` (idempotent clear) ok, `add` fails
        return subprocess.CompletedProcess(cmd, rc, "", "boom")

    with pytest.raises(RuntimeError, match="codex mcp add"):
        CodexCli(run=run, binary="codex").register(["x"])


def _codex(**kw):
    from auryn.core.agents import CodexCli

    return CodexCli(run=_ok, binary="codex", **kw)


def test_codex_register_adds_the_skill_and_hooks_and_deregister_removes_them(tmp_path):
    hooks_file = tmp_path / "codex-home" / "hooks.json"
    cx = _codex()
    reg = cx.register(["/py", "-P", "-m", "auryn", "mcp"])

    skill = tmp_path / "agents-skills" / "auryn"
    assert (skill / "SKILL.md").exists() and reg.skill_path == str(skill)
    hooks = json.loads(hooks_file.read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "PreToolUse"}
    assert hooks["PreToolUse"][0]["matcher"] == "Bash|mcp__auryn__.*"
    commands = [e["hooks"][0]["command"] for ev in hooks.values() for e in ev]
    assert commands == ["/py -P -m auryn hook session-start --agent codex",
                        "/py -P -m auryn hook pre-tool-use --agent codex"]

    cx.deregister(reg)
    assert not skill.exists()
    assert not hooks_file.exists()  # held nothing but our hooks


def test_codex_reinstall_is_idempotent_and_keeps_the_users_own(tmp_path):
    # Codex ties a hook's approval to its exact definition: a re-run must write the same bytes,
    # or every `auryn install` would silently switch the hooks off until approved again.
    hooks_file = tmp_path / "codex-home" / "hooks.json"
    hooks_file.parent.mkdir()
    theirs = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-check"}]}
    hooks_file.write_text(json.dumps({"hooks": {"PreToolUse": [theirs]}}))
    other_skill = tmp_path / "agents-skills" / "other" / "SKILL.md"
    other_skill.parent.mkdir(parents=True)
    other_skill.write_text("theirs")

    cx = _codex()
    reg = cx.register(["/py", "-m", "auryn", "mcp"])
    first = hooks_file.read_text()
    cx.register(["/py", "-m", "auryn", "mcp"])
    assert hooks_file.read_text() == first
    assert json.loads(first)["hooks"]["PreToolUse"][0] == theirs

    cx.deregister(reg)
    assert json.loads(hooks_file.read_text()) == {"hooks": {"PreToolUse": [theirs]}}
    assert other_skill.read_text() == "theirs"


def test_codex_leaves_a_hooks_file_it_cannot_parse_alone(tmp_path):
    hooks_file = tmp_path / "codex-home" / "hooks.json"
    hooks_file.parent.mkdir()
    mine = '{ // mine\n"command": "echo auryn hook session-start"\n'  # a mention, not our hook
    hooks_file.write_text(mine)
    cx = _codex()
    reg = cx.register(["/py", "-m", "auryn", "mcp"])  # the MCP server and skill still install
    assert reg.skill_path and reg.config_path is None  # None: `install` won't ask to approve hooks
    cx.deregister(reg)
    assert hooks_file.read_text() == mine


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs privilege on Windows (os.symlink raises)")
def test_codex_never_writes_through_a_symlinked_skill(tmp_path):
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "SKILL.md").write_text("mine")
    (tmp_path / "agents-skills").mkdir()
    (tmp_path / "agents-skills" / "auryn").symlink_to(mine)
    cx = _codex()
    reg = cx.register(["/py", "-m", "auryn", "mcp"])
    assert reg.skill_path is None
    cx.deregister(reg)
    assert (mine / "SKILL.md").read_text() == "mine"


def test_codex_keeps_a_skill_the_user_wrote(tmp_path):
    skill = tmp_path / "agents-skills" / "auryn" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("mine")
    cx = _codex()
    reg = cx.register(["/py", "-m", "auryn", "mcp"])
    assert reg.skill_path is None and reg.config_path
    cx.deregister(reg)
    assert skill.read_text() == "mine"


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs privilege on Windows (os.symlink raises)")
def test_codex_never_writes_through_a_symlinked_skill_file(tmp_path):
    mine = tmp_path / "mine.md"
    mine.write_text("mine")
    skill = tmp_path / "agents-skills" / "auryn" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.symlink_to(mine)
    cx = _codex()
    cx.deregister(cx.register(["/py", "-m", "auryn", "mcp"]))
    assert skill.is_symlink() and mine.read_text() == "mine"


def test_codex_reinstall_updates_the_skill_an_earlier_version_installed(tmp_path):
    from auryn.core.app_config import Config, save_config

    cx = _codex()
    reg = cx.register(["/py", "-m", "auryn", "mcp"])
    save_config(Config(agents=(reg,)))
    skill = tmp_path / "agents-skills" / "auryn" / "SKILL.md"
    skill.write_text("an older release's skill")
    assert cx.register(["/py", "-m", "auryn", "mcp"]).skill_path == reg.skill_path
    assert skill.read_text(encoding="utf-8").startswith("---\nname: auryn\n")


def test_codex_skill_failure_still_records_the_server(tmp_path):
    (tmp_path / "agents-skills").write_text("a file where the skills folder should be")
    reg = _codex().register(["/py", "-m", "auryn", "mcp"])  # an unrecorded server could not be uninstalled
    assert reg.skill_path is None and reg.config_path


def test_codex_uninstall_uses_the_profile_it_installed_into(tmp_path, monkeypatch):
    cx = _codex()
    reg = cx.register(["/py", "-m", "auryn", "mcp"])
    other = tmp_path / "other-profile"
    monkeypatch.setenv("CODEX_HOME", str(other))
    cx.register(["/py", "-m", "auryn", "mcp"])
    cx.deregister(reg)
    assert not (tmp_path / "codex-home" / "hooks.json").exists()
    assert (other / "hooks.json").exists()


@pytest.mark.parametrize("reinstalled", [False, True])  # over the broken file: records no hooks path
def test_codex_uninstall_stays_on_record_until_its_hooks_are_out(tmp_path, reinstalled):
    from auryn.core.app_config import Config, load_config, save_config
    from auryn.core.install import do_uninstall

    hooks_file = tmp_path / "codex-home" / "hooks.json"
    cx = _codex()
    save_config(Config(agents=(cx.register(["/py", "-m", "auryn", "mcp"]),)))
    good = hooks_file.read_text()
    hooks_file.write_text("// a comment\n" + good)
    if reinstalled:
        save_config(Config(agents=(cx.register(["/py", "-m", "auryn", "mcp"]),)))
    assert do_uninstall(adapters=[cx]).agents == ()
    assert [a.name for a in load_config().agents] == ["codex"]

    hooks_file.write_text(good)  # the user fixed the file: a second uninstall finishes
    assert [a.name for a in do_uninstall(adapters=[cx]).agents] == ["codex"]
    assert load_config().agents == () and not hooks_file.exists()


@pytest.mark.parametrize("now", [None, "other-profile"])
def test_codex_uninstall_removes_the_server_from_the_profile_it_installed_into(tmp_path, monkeypatch, now):
    from auryn.core.agents import CodexCli

    homes = []

    def run(cmd):
        homes.append(os.environ.get("CODEX_HOME"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    codex = CodexCli(run=run, binary="codex")
    reg = codex.register(["PY", "-m", "auryn", "mcp"])
    monkeypatch.setenv("CODEX_HOME", now) if now else monkeypatch.delenv("CODEX_HOME")
    codex.deregister(reg)
    assert homes[-1] == str(tmp_path / "codex-home") and os.environ.get("CODEX_HOME") == now


def test_codex_keeps_the_recorded_hooks_file_when_a_refresh_fails(tmp_path, monkeypatch):
    from auryn.core.app_config import Config, save_config

    path = tmp_path / "codex-home" / "hooks.json"
    codex = _codex()
    save_config(Config(agents=(codex.register(["PY", "-m", "auryn", "mcp"]),)))
    good = path.read_text()
    path.write_text(good + "oops")
    again = codex.register(["PY", "-m", "auryn", "mcp"])
    assert again.config_path == str(path)
    path.write_text(good)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "another-profile"))
    codex.deregister(again)
    assert not path.exists()


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a folder its owner can't open")
def test_a_skills_folder_we_cannot_open_only_skips_the_skill(tmp_path):
    from auryn.core import agents

    folder = tmp_path / "skills" / "auryn"
    folder.mkdir(parents=True)
    folder.chmod(0)
    try:
        assert agents._install_shared_skill(folder.parent) is None
        assert folder.is_dir()  # not taken for a half copy of ours
    finally:
        folder.chmod(0o700)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="needs a folder its owner can't open")
def test_a_config_we_cannot_reach_is_not_taken_for_a_missing_one(tmp_path):
    from auryn.core import agents

    config = tmp_path / "hooks" / "auryn.json"
    config.parent.mkdir()
    config.write_text("{}")
    config.parent.chmod(0)
    try:
        with pytest.raises(PermissionError):
            agents._read_config(config)
    finally:
        config.parent.chmod(0o700)


def test_a_half_copied_skill_is_not_left_behind(tmp_path, monkeypatch):
    from auryn.core import agents

    dest = tmp_path / "skills" / "auryn"

    def full_disk(src, dst, **kw):
        dst.mkdir(parents=True)
        (dst / "SKILL.md").write_text("half")
        raise OSError("no space left")

    with monkeypatch.context() as m:
        m.setattr(agents.shutil, "copytree", full_disk)
        assert agents._install_shared_skill(dest.parent) is None
    assert not dest.exists()
    assert agents._install_shared_skill(dest.parent) == str(dest)  # not mistaken for the user's own


def test_codex_uninstall_removes_its_files_when_the_cli_is_gone(tmp_path):
    from auryn.core.agents import CodexCli

    reg = _codex().register(["/py", "-m", "auryn", "mcp"])

    def gone(cmd):
        raise FileNotFoundError(cmd[0])

    with pytest.raises(FileNotFoundError):  # still on record, to retry the MCP server
        CodexCli(run=gone, binary="codex").deregister(reg)
    assert not (tmp_path / "agents-skills" / "auryn").exists()
    assert not (tmp_path / "codex-home" / "hooks.json").exists()


@pytest.mark.parametrize("profile_gone", [False, True])  # then there is nothing left to remove
def test_codex_stays_on_record_when_it_could_not_remove_the_server(tmp_path, profile_gone):
    import shutil

    from auryn.core.agents import CodexCli

    save_config(Config(agents=(_codex().register(["/py", "-m", "auryn", "mcp"]),)))
    if profile_gone:
        shutil.rmtree(tmp_path / "codex-home")
    broken = CodexCli(run=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "TOML parse error"), binary="codex")
    do_uninstall(adapters=[broken])
    assert [a.name for a in load_config().agents] == ([] if profile_gone else ["codex"])
    do_uninstall(adapters=[_codex()])  # the user fixed config.toml: a second uninstall finishes
    assert load_config().agents == ()


def test_codex_is_found_inside_the_desktop_app(tmp_path, monkeypatch):
    # The ChatGPT desktop app ships the Codex CLI but puts no `codex` on PATH.
    from auryn.core import agents

    app_cli = tmp_path / "ChatGPT.app" / "codex"
    monkeypatch.setattr(agents.shutil, "which", lambda name: None)
    monkeypatch.setattr(agents, "_codex_app_binaries", lambda: [app_cli])
    assert not agents.CodexCli(run=_ok).detect()

    app_cli.parent.mkdir()
    app_cli.write_text("")
    ran = []
    cx = agents.CodexCli(run=lambda cmd: ran.append(cmd) or _ok(cmd))
    assert cx.detect()
    cx.deregister(cx.register(["/py", "-m", "auryn", "mcp"]))
    assert {cmd[0] for cmd in ran} == {str(app_cli)}

    monkeypatch.setattr(agents.shutil, "which", lambda name: "/bin/codex")  # PATH wins
    assert agents.CodexCli(run=_ok)._bin() == "codex"


# ── `install -y` auto-selection (the flag resolves a backend with no prompts) ─
@pytest.mark.skipif(os.name == "nt",
                    reason="local backend is unsupported on native Windows, so -y raises instead of "
                           "auto-selecting local; that native-Windows branch is covered by "
                           "test_platform_support.test_prompt_backend_yes_without_remote_errors_on_native_windows")
def test_yes_auto_selects_local():
    from auryn.cli import _prompt_backend

    assert _prompt_backend(None, None, None, None, None, False, assume_yes=True).mode == "local"


@pytest.mark.skipif(os.name == "nt",
                    reason="local backend is unsupported on native Windows, so --backend local raises; that "
                           "native-Windows branch is covered by "
                           "test_platform_support.test_prompt_backend_explicit_local_errors_on_native_windows")
def test_explicit_backend_local_needs_no_prompt():
    from auryn.cli import _prompt_backend

    assert _prompt_backend("local", None, None, None, None, False, assume_yes=False).mode == "local"


def test_yes_remote_falls_back_to_defaults_without_prompting():
    from auryn.cli import _prompt_backend

    b = _prompt_backend("remote", None, None, None, None, False, assume_yes=True)
    assert (b.mode, b.host, b.port, b.username, b.password) == ("remote", "localhost", 6379, None, None)


def test_yes_remote_honors_explicit_connection():
    from auryn.cli import _prompt_backend

    b = _prompt_backend("remote", "db.example", 6400, "u", "p", True, assume_yes=True)
    assert (b.mode, b.host, b.port, b.username, b.password, b.ssl) == ("remote", "db.example", 6400, "u", "p", True)


def test_uninstall_keeps_an_agent_this_version_has_no_adapter_for(tmp_path, monkeypatch):
    """An agent recorded by another version of Auryn, one this version doesn't know: nothing here
    can deregister it, so it stays on record like any agent that failed -- only `--force` forgets it."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    save_config(Config(agents=(AgentRegistration(name="future-agent", scope="user", server_name="auryn"),)))

    do_uninstall(adapters=[])
    assert [a.name for a in load_config().agents] == ["future-agent"]
    do_uninstall(adapters=[], force=True)
    assert load_config().agents == ()


def test_yes_keeps_the_saved_trigger(tmp_path, monkeypatch):
    """`install -y` re-run on a configured machine: a trigger that isn't passed keeps what
    config.toml already says. It used to fall back to `commit`, which silently turned a
    save-triggered repo's watcher off. So does git info: falling back to `off` also purged the
    history already collected. An explicit option still wins."""
    from click.testing import CliRunner

    from auryn.cli import cli

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [_FakeAgent()])
    purged = []
    monkeypatch.setattr("auryn.cli._purge_git_info_backend", lambda: purged.append(1) or 0)
    save_config(Config(resync_trigger="save", git_info_enabled=True))

    # --backend remote: native Windows has no local backend for -y to pick
    assert CliRunner().invoke(cli, ["install", "-y", "--backend", "remote"]).exit_code == 0
    assert load_config().resync_trigger == "save"
    assert load_config().git_info_enabled and purged == []

    assert CliRunner().invoke(cli, ["install", "-y", "--backend", "remote", "--trigger", "manual"]).exit_code == 0
    assert load_config().resync_trigger == "manual"


def test_install_no_agents_sets_up_the_backend_and_leaves_every_agent_alone(tmp_path, monkeypatch):
    """`install --no-agents` (CI, a scratch AURYN_HOME): the backend is set up, no agent config is
    touched, and agents an earlier install registered stay on record. Without it, a custom
    AURYN_HOME gets a note: the agents' entries would read the default home (#1038)."""
    from click.testing import CliRunner

    from auryn.cli import cli
    from auryn.core.app_config import AgentRegistration

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    agent = _FakeAgent()
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [agent])
    earlier = AgentRegistration(name="cursor", scope="user")
    save_config(Config(agents=(earlier,)))

    result = CliRunner().invoke(cli, ["install", "-y", "--backend", "remote", "--no-agents"])
    assert result.exit_code == 0, result.output
    assert agent.registered_command is None
    assert "left alone (--no-agents)" in result.output and "AURYN_HOME is set" not in result.output
    assert load_config().backend.mode == "remote" and load_config().agents == (earlier,)

    result = CliRunner().invoke(cli, ["install", "-y", "--backend", "remote"])
    assert result.exit_code == 0 and agent.registered_command is not None
    assert "AURYN_HOME is set" in result.output and "--no-agents" in result.output


def test_reinstall_starts_the_watcher_for_the_repos_kept_on_record(tmp_path, monkeypatch):
    """A plain `uninstall` stops the save watcher but keeps the repos on record. A re-install said
    "a watcher resyncs on save" and left it stopped: edits went unsynced until the next ingest."""
    from click.testing import CliRunner

    from auryn.cli import cli

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [_FakeAgent()])
    started = []
    monkeypatch.setattr("auryn.core.watcher.ensure_watcher", lambda: started.append(1) or True)
    save_config(Config(repos=(RepoRegistration(local_dir="/work/api", graph_name="api"),), resync_trigger="save"))

    assert CliRunner().invoke(cli, ["install", "-y", "--backend", "remote"]).exit_code == 0
    assert started == [1]


# ── File-config agents (Antigravity / Copilot / Cursor / Windsurf) ────────────
def test_mcp_config_agent_register_and_deregister(tmp_path):
    from auryn.core.agents import McpConfigAgent

    app = tmp_path / ".cursor"
    cfg = app / "mcp.json"
    agent = McpConfigAgent("cursor", app, cfg)

    reg = agent.register(["cairn", "mcp"])
    data = json.loads(cfg.read_text())
    assert data["mcpServers"]["auryn"] == {"command": "cairn", "args": ["mcp"]}
    assert reg.name == "cursor" and reg.config_path == str(cfg)

    agent.deregister(reg)
    assert "auryn" not in json.loads(cfg.read_text()).get("mcpServers", {})


def test_mcp_config_agent_preserves_other_entries(tmp_path):
    from auryn.core.agents import McpConfigAgent

    app = tmp_path / ".gemini"
    app.mkdir()
    cfg = app / "config" / "mcp_config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    agent = McpConfigAgent("antigravity", app, cfg)

    reg = agent.register(["cairn", "mcp"])
    data = json.loads(cfg.read_text())
    assert set(data["mcpServers"]) == {"other", "auryn"}  # ours added, other kept
    assert data["theme"] == "dark"  # unrelated keys untouched

    agent.deregister(reg)
    data = json.loads(cfg.read_text())
    assert set(data["mcpServers"]) == {"other"}  # only ours removed
    assert data["theme"] == "dark"


def test_mcp_config_agent_detects_by_app_dir(tmp_path):
    from auryn.core.agents import McpConfigAgent

    app = tmp_path / ".copilot"
    agent = McpConfigAgent("github-copilot", app, app / "mcp-config.json")
    assert agent.detect() is False
    app.mkdir()
    assert agent.detect() is True


def _copilot(tmp_path, monkeypatch):
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    return agents.github_copilot_adapter()


def test_copilot_register_adds_the_skill_and_hooks_and_deregister_removes_them(tmp_path, monkeypatch):
    cp = _copilot(tmp_path, monkeypatch)
    home = tmp_path / ".copilot"
    home.mkdir()
    (home / "mcp-config.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    theirs = home / "hooks" / "mine.json"
    theirs.parent.mkdir()
    theirs.write_text("{}")

    reg = cp.register(["/py", "-P", "-m", "auryn", "mcp"])
    assert json.loads((home / "mcp-config.json").read_text())["mcpServers"]["auryn"] == {
        "command": "/py", "args": ["-P", "-m", "auryn", "mcp"], "env": {"AURYN_MCP_TOOLS": "ask"}}
    skill = tmp_path / "agents-skills" / "auryn"
    assert (skill / "SKILL.md").exists() and reg.skill_path == str(skill)
    ours = home / "hooks" / "auryn.json"
    first = ours.read_text()
    assert set(json.loads(first)["hooks"]) == {"SessionStart", "PreToolUse"}
    cp.register(["/py", "-P", "-m", "auryn", "mcp"])
    assert ours.read_text() == first

    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "other"))  # uninstall goes by what was recorded
    _copilot(tmp_path, monkeypatch).deregister(reg)
    assert not skill.exists() and not ours.exists() and theirs.exists()
    assert set(json.loads((home / "mcp-config.json").read_text())["mcpServers"]) == {"other"}


def test_copilot_keeps_the_users_hooks_in_our_file(tmp_path, monkeypatch):
    # Theirs may even mention our command: only an entry that runs it is ours.
    cp = _copilot(tmp_path, monkeypatch)
    path = tmp_path / ".copilot" / "hooks" / "auryn.json"
    path.parent.mkdir(parents=True)
    theirs = {"version": 1, "hooks": {"PreToolUse": [
        {"type": "command", "bash": "echo auryn hook session-start --agent copilot"}]}}
    path.write_text(json.dumps(theirs))
    cp.register(["/py", "-m", "auryn", "mcp"])
    reg = cp.register(["/py", "-m", "auryn", "mcp"])
    hooks = json.loads(path.read_text())["hooks"]
    assert len(hooks["PreToolUse"]) == 2 and len(hooks["SessionStart"]) == 1
    cp.deregister(reg)
    assert json.loads(path.read_text()) == theirs


def test_copilot_uninstall_keeps_the_users_other_settings_in_our_file(tmp_path, monkeypatch):
    cp = _copilot(tmp_path, monkeypatch)
    path = tmp_path / ".copilot" / "hooks" / "auryn.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"disableAllHooks": False}))
    cp.deregister(cp.register(["/py", "-m", "auryn", "mcp"]))
    kept = json.loads(path.read_text())
    assert kept["disableAllHooks"] is False and not kept["hooks"]


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs privilege on Windows (os.symlink raises)")
def test_copilot_uninstall_cleans_the_file_a_linked_hooks_file_points_to(tmp_path, monkeypatch):
    cp = _copilot(tmp_path, monkeypatch)
    target = tmp_path / "dotfiles.json"
    target.write_text("{}")
    path = tmp_path / ".copilot" / "hooks" / "auryn.json"
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    cp.deregister(cp.register(["/py", "-m", "auryn", "mcp"]))
    assert path.is_symlink() and "auryn" not in target.read_text()


def test_copilot_uninstall_fails_while_its_hooks_cannot_be_taken_out(tmp_path, monkeypatch):
    cp = _copilot(tmp_path, monkeypatch)
    reg = cp.register(["/py", "-m", "auryn", "mcp"])
    path = tmp_path / ".copilot" / "hooks" / "auryn.json"
    path.write_text(path.read_text() + "// broken")
    with pytest.raises(RuntimeError, match="not valid JSON"):
        cp.deregister(reg)
    broken = "{ // my own notes"
    path.write_text(broken)
    cp.deregister(cp.register(["/py", "-m", "auryn", "mcp"]))  # not ours: left alone, and no failure
    assert path.read_text() == broken


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a file its owner can't read")
def test_copilot_uninstall_stays_on_record_when_its_hooks_file_cannot_be_read(tmp_path, monkeypatch):
    cp = _copilot(tmp_path, monkeypatch)
    reg = cp.register(["/py", "-m", "auryn", "mcp"])
    hooks = tmp_path / ".copilot" / "hooks" / "auryn.json"
    hooks.chmod(0)
    try:
        with pytest.raises((RuntimeError, OSError)):
            cp.deregister(reg)
    finally:
        hooks.chmod(0o600)
    # the server is gone all the same: Copilot must not keep starting it
    assert "auryn" not in json.loads((tmp_path / ".copilot" / "mcp-config.json").read_text())["mcpServers"]
    cp.deregister(reg)
    assert not hooks.exists()


def test_copilot_home_moves_everything(tmp_path, monkeypatch):
    # With COPILOT_HOME set, Copilot reads that folder alone, not ~/.agents/skills.
    home = tmp_path / "elsewhere"
    monkeypatch.setenv("COPILOT_HOME", str(home))
    reg = _copilot(tmp_path, monkeypatch).register(["/py", "-m", "auryn", "mcp"])
    assert reg.config_path == str(home / "mcp-config.json") and (home / "hooks" / "auryn.json").exists()
    assert (home / "skills" / "auryn" / "SKILL.md").exists() and not (tmp_path / "agents-skills").exists()


def test_cursor_register_adds_the_skill_and_hooks_and_deregister_removes_them(tmp_path, monkeypatch):
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    cu = agents.cursor_adapter()
    home = tmp_path / ".cursor"
    assert cu.detect() is False
    home.mkdir()
    theirs = {"version": 1, "hooks": {"preToolUse": [{"command": "my-check", "matcher": "Shell"}]}}
    (home / "hooks.json").write_text(json.dumps(theirs))
    assert cu.detect() is True

    reg = cu.register(["/py", "-m", "auryn", "mcp"])
    first = (home / "hooks.json").read_text()
    cu.register(["/py", "-m", "auryn", "mcp"])
    assert (home / "hooks.json").read_text() == first
    hooks = json.loads(first)["hooks"]
    assert [len(hooks[e]) for e in ("sessionStart", "preToolUse")] == [1, 2]
    assert json.loads((home / "mcp.json").read_text())["mcpServers"]["auryn"]["env"] == {"AURYN_MCP_TOOLS": "ask"}
    skill = tmp_path / "agents-skills" / "auryn"
    assert (skill / "SKILL.md").exists() and reg.skill_path == str(skill)

    cu.deregister(reg)
    assert json.loads((home / "hooks.json").read_text()) == theirs and not skill.exists()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_cursor_uninstall_fails_while_its_hooks_cannot_be_taken_out(tmp_path, monkeypatch, platform):
    from auryn.core import agents, session_hook

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    monkeypatch.setattr(session_hook.sys, "platform", platform)
    cu = agents.cursor_adapter()
    reg = cu.register(["/py", "-m", "auryn", "mcp"])
    path = tmp_path / ".cursor" / "hooks.json"
    path.write_text(path.read_text() + "// broken")
    with pytest.raises(RuntimeError, match="not valid JSON"):
        cu.deregister(reg)


def test_mcp_config_agent_refuses_to_clobber_invalid_json(tmp_path):
    from auryn.core.agents import McpConfigAgent

    cfg = tmp_path / "mcp.json"
    cfg.write_text('{ "mcpServers": {}, // a comment makes this JSONC, not JSON\n}')
    agent = McpConfigAgent("cursor", tmp_path, cfg)

    with pytest.raises(RuntimeError, match="not valid JSON"):
        agent.register(["cairn", "mcp"])
    assert "// a comment" in cfg.read_text()  # left untouched


@pytest.mark.parametrize("content", ['[{"theirs": 1}]', '{"mcpServers": [{"name": "theirs"}], "note": 1}'])
def test_mcp_config_agent_refuses_to_clobber_a_config_of_another_shape(tmp_path, content):
    # Valid JSON, but not the `{"mcpServers": {...}}` object we know how to merge one entry into:
    # it used to be replaced wholesale by a config holding only our server.
    from auryn.core.agents import McpConfigAgent

    cfg = tmp_path / "mcp.json"
    cfg.write_text(content)
    agent = McpConfigAgent("cursor", tmp_path, cfg)

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        agent.register(["cairn", "mcp"])
    assert cfg.read_text() == content  # left untouched


def test_default_adapters_cover_the_agents():
    from auryn.core.agents import default_adapters

    names = {a.name for a in default_adapters()}
    assert {
        "claude-code",
        "codex",
        "antigravity",
        "github-copilot",
        "cursor",
        "windsurf",
        "gemini-cli",
        "vscode",
        "agents-md",
        "aider",
    } <= names


def test_gemini_cli_adapter_targets_settings_json(tmp_path, monkeypatch):
    # Lock the Gemini CLI integration to its real layout: ~/.gemini/settings.json, standard
    # `mcpServers` map. Distinct file from antigravity's config/mcp_config.json under the same home,
    # so registering both is safe and merging preserves the user's other settings.json keys.
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    adapter = agents.gemini_cli_adapter()
    cfg = tmp_path / ".gemini" / "settings.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"theme": "GitHub", "mcpServers": {"other": {"command": "x"}}}))

    assert adapter.name == "gemini-cli"
    assert adapter.config_path == cfg
    reg = adapter.register(["cairn", "mcp"])
    data = json.loads(cfg.read_text())
    assert data["mcpServers"]["auryn"] == {"command": "cairn", "args": ["mcp"]}
    assert set(data["mcpServers"]) == {"other", "auryn"} and data["theme"] == "GitHub"

    adapter.deregister(reg)
    assert set(json.loads(cfg.read_text())["mcpServers"]) == {"other"}


def test_antigravity_adapter_targets_verified_config(tmp_path, monkeypatch):
    # Locks the Antigravity integration to its verified layout (Antigravity docs, Nov 2025):
    # global config at ~/.gemini/config/mcp_config.json, standard `mcpServers` map, local server
    # as {command, args}. Guards against a silent drift back to a wrong path/schema.
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    a = agents.antigravity_adapter()
    assert a.config_path == tmp_path / ".gemini" / "config" / "mcp_config.json"
    assert a.app_dir == tmp_path / ".gemini"

    reg = a.register(["auryn", "mcp"])
    data = json.loads(a.config_path.read_text())
    assert data["mcpServers"]["auryn"] == {"command": "auryn", "args": ["mcp"]}
    assert reg.name == "antigravity" and reg.config_path == str(a.config_path)


def test_vscode_adapter_targets_user_mcp_json(tmp_path, monkeypatch):
    # Lock the VS Code Copilot Chat integration to its verified layout (VS Code MCP configuration
    # reference, 2026): USER-scoped mcp.json in the profile folder, top-level `servers` map (NOT
    # `mcpServers`), local server as {type: "stdio", command, args}. Guards against drift back to
    # the wrong key/schema and confirms unrelated content is preserved.
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    monkeypatch.setattr(agents.sys, "platform", "darwin")
    adapter = agents.vscode_adapter()
    user = tmp_path / "Library" / "Application Support" / "Code" / "User"
    cfg = user / "mcp.json"

    assert adapter.name == "vscode"
    assert adapter.app_dir == user and adapter.config_path == cfg
    assert adapter.detect() is False  # VS Code not "installed" yet

    user.mkdir(parents=True)
    cfg.write_text(json.dumps({"servers": {"other": {"type": "stdio", "command": "x"}}, "inputs": [{"id": "k"}]}))
    assert adapter.detect() is True  # profile dir exists

    reg = adapter.register(["cairn", "mcp"])
    data = json.loads(cfg.read_text())
    assert "mcpServers" not in data  # VS Code uses `servers`, not `mcpServers`
    assert data["servers"]["auryn"] == {
        "type": "stdio", "command": "cairn", "args": ["mcp"], "env": {"AURYN_MCP_TOOLS": "ask"}}
    assert set(data["servers"]) == {"other", "auryn"}  # ours added, other kept
    assert data["inputs"] == [{"id": "k"}]  # unrelated top-level key untouched
    assert reg.name == "vscode" and reg.config_path == str(cfg)

    adapter.deregister(reg)
    data = json.loads(cfg.read_text())
    assert set(data["servers"]) == {"other"} and data["inputs"] == [{"id": "k"}]  # only ours removed


@pytest.mark.parametrize("platform, env, parts", [
    ("linux", {}, (".config",)),
    ("linux", {"XDG_CONFIG_HOME": "xdg"}, ("xdg",)),
    ("win32", {}, ("AppData", "Roaming")),
    ("win32", {"APPDATA": "roaming"}, ("roaming",)),
])
def test_vscode_adapter_finds_the_profile_on_linux_and_windows(tmp_path, monkeypatch, platform, env, parts):
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    monkeypatch.setattr(agents.sys, "platform", platform)
    for name in ("XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, str(tmp_path / value))
    assert agents.vscode_adapter().config_path == tmp_path.joinpath(*parts, "Code", "User", "mcp.json")


def test_vscode_alone_gets_the_copilot_setup(tmp_path, monkeypatch):
    # VS Code's Copilot sessions read ~/.copilot, which doesn't exist before the first one.
    from auryn.core import agents

    monkeypatch.setattr(agents.sys, "platform", "darwin")
    cp = _copilot(tmp_path, monkeypatch)
    assert cp.detect() is False
    agents.vscode_adapter().app_dir.mkdir(parents=True)
    assert cp.detect() is True
    cp.register(["/py", "-m", "auryn", "mcp"])
    assert (tmp_path / ".copilot" / "hooks" / "auryn.json").exists()


def test_agents_md_adapter_merges_idempotently_and_preserves_text(tmp_path, monkeypatch):
    # Generic AGENTS.md target: merge a delimited `auryn` section into ~/AGENTS.md, idempotent
    # on re-run, never clobbering surrounding text. Opt-in: detected only with --agents-md.
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    assert agents.agents_md_adapter().detect() is False  # off by default
    adapter = agents.agents_md_adapter(enabled=True)
    md = tmp_path / "AGENTS.md"

    assert adapter.name == "agents-md" and adapter.path == md
    assert adapter.detect() is True  # opted in

    md.write_text("# House rules\n\nAlways write tests.\n")
    reg = adapter.register(["cairn", "mcp"])
    text = md.read_text()
    assert "# House rules" in text and "Always write tests." in text  # surrounding text preserved
    assert "auryn" in text and "cairn mcp" in text  # our section + the server command
    assert text.count(agents._AGENTS_MD_BEGIN) == 1 and text.count(agents._AGENTS_MD_END) == 1

    adapter.register(["cairn", "mcp"])  # re-run
    assert md.read_text() == text  # idempotent: replaced in place, not duplicated
    assert md.read_text().count(agents._AGENTS_MD_BEGIN) == 1

    adapter.deregister(reg)
    final = md.read_text()
    assert "# House rules" in final and "Always write tests." in final  # user's text survives
    assert agents._AGENTS_MD_BEGIN not in final and "auryn" not in final  # only our section gone


def test_aider_adapter_writes_conventions_gated_on_cli(tmp_path, monkeypatch):
    # Aider has no stable native MCP config, so we serve it via its Markdown conventions file
    # (~/CONVENTIONS.md, loaded with `aider --read`). Detection is gated on the `aider` CLI so we
    # don't drop a file for users without Aider; deregister removes a file that held only our section.
    from auryn.core import agents

    monkeypatch.setattr(agents, "_home", lambda: tmp_path)
    monkeypatch.setattr(agents.shutil, "which", lambda name: None)
    adapter = agents.aider_adapter()
    conv = tmp_path / "CONVENTIONS.md"

    assert adapter.name == "aider" and adapter.path == conv
    assert adapter.detect() is False  # aider CLI absent
    monkeypatch.setattr(agents.shutil, "which", lambda name: "/usr/local/bin/aider" if name == "aider" else None)
    assert adapter.detect() is True

    reg = adapter.register(["cairn", "mcp"])
    text = conv.read_text()
    assert agents._AGENTS_MD_BEGIN in text and "auryn" in text and "cairn mcp" in text
    assert reg.name == "aider" and reg.config_path == str(conv)

    adapter.deregister(reg)
    assert not conv.exists()  # file held only our section (we created it) -> removed


def test_agents_md_deregister_keeps_file_when_it_predated_us(tmp_path):
    # If the AGENTS.md already existed, deregister must strip only our section and keep the file.
    from auryn.core.agents import AgentsMdAgent

    md = tmp_path / "AGENTS.md"
    md.write_text("# Preexisting\n")
    agent = AgentsMdAgent("agents-md", md)
    reg = agent.register(["cairn", "mcp"])
    agent.deregister(reg)
    assert md.exists() and md.read_text() == "# Preexisting\n"


def test_mcp_config_agent_treats_a_null_servers_map_as_absent(tmp_path):
    # `"mcpServers": null` holds nothing to preserve, unlike a map of another shape: merge into
    # it as if the key weren't there, and keep the rest of the file.
    from auryn.core.agents import McpConfigAgent

    cfg = tmp_path / "mcp.json"
    cfg.write_text('{"mcpServers": null, "note": 1}')
    McpConfigAgent("cursor", tmp_path, cfg).register(["cairn", "mcp"])

    data = json.loads(cfg.read_text())
    assert data["note"] == 1 and data["mcpServers"]["auryn"]["command"] == "cairn"


def test_agents_md_deregister_keeps_an_empty_file_that_predated_us(tmp_path):
    # "Predated us" holds for an EMPTY file too: with only our section left it looked like a file
    # install had created, and was deleted. Also after a re-install in between.
    from auryn.core.agents import AgentsMdAgent

    md = tmp_path / "AGENTS.md"
    md.write_text("")
    agent = AgentsMdAgent("agents-md", md)
    agent.register(["cairn", "mcp"])
    reg = agent.register(["cairn", "mcp"])  # re-run of install
    agent.deregister(reg)
    assert md.exists() and md.read_text() == ""


@pytest.mark.parametrize("editor_added_a_bom", [False, True])
def test_agents_md_deregister_removes_a_file_install_created(tmp_path, monkeypatch, editor_added_a_bom):
    # ...while a file that exists only because install wrote it is removed again -- also after a
    # re-install in between (the block is still the file's first byte), and also when an editor
    # has since put a byte-order mark in front of it. Under a locale that isn't UTF-8 (Windows'
    # cp1252, as patched here) too: the file is read back as the UTF-8 it was written in.
    import io

    from auryn.core.agents import AgentsMdAgent

    monkeypatch.setattr(io, "text_encoding", lambda encoding, stacklevel=2: encoding or "cp1252")
    md = tmp_path / "AGENTS.md"
    agent = AgentsMdAgent("agents-md", md)
    agent.register(["cairn", "mcp"])
    reg = agent.register(["cairn", "mcp"])  # re-run of install
    if editor_added_a_bom:
        md.write_text("\ufeff" + md.read_text(encoding="utf-8"), encoding="utf-8")
    agent.deregister(reg)
    assert not md.exists()


def test_do_install_skips_a_failing_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    from auryn.core.app_config import Backend, load_config
    from auryn.core.install import do_install

    class _Boom:
        name = "boom"

        def detect(self):
            return True

        def register(self, cmd):
            raise RuntimeError("nope")

    good = _FakeAgent()
    cfg = do_install(Backend(mode="local"), adapters=[_Boom(), good], server_command=["x"])
    assert [a.name for a in cfg.agents] == ["fake"]  # only the good one survived
    assert [a.name for a in load_config().agents] == ["fake"]


def test_agents_md_priming_points_at_file_line_evidence_not_status_first():
    # agent-evidence design §5: no "auryn_status first" turn; tell the agent the answers carry
    # citable file:line evidence.
    from auryn.core import agents

    block = agents._agents_md_block(["auryn", "mcp"])
    assert "locate(name=...)" in block and "file:line" in block
    assert "`auryn_status` ->" not in block
    assert block.index("locate(") < block.index("auryn_status")
    skill = (agents._skill_source() / "SKILL.md").read_text()
    assert "file:line" in skill and "related(" in skill  # points at evidence + the new traversal tool
    assert "1. **`auryn_status`**" not in skill


def test_session_note_survives_a_reinstall(tmp_path, monkeypatch):
    # The SessionStart hook decides "this repo has a graph" from the [[repo]] registrations, so a
    # re-install that dropped them would silence it in every repo until each was re-indexed.
    from auryn.core import session_hook
    from auryn.core.app_config import RepoRegistration, register_repo

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "cg"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    do_install(Backend(mode="local"), adapters=[], server_command=["x"])
    register_repo(RepoRegistration(local_dir=str(repo.resolve())))
    event = json.dumps({"cwd": str(repo)})
    assert "mcp__auryn__related" in session_hook.session_start(event)

    do_install(Backend(mode="local"), adapters=[_FakeAgent()], server_command=["x"])
    assert "mcp__auryn__related" in session_hook.session_start(event)


def test_claude_code_register_adds_both_session_hooks_and_deregister_removes_them(tmp_path):
    from auryn.core import agents

    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"theme": "dark"}))
    calls = []
    adapter = agents.ClaudeCode(run=lambda cmd: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
                                skills_dir=tmp_path / "skills", settings_path=settings)
    reg = adapter.register(["/py", "-m", "auryn", "mcp"])
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark"  # every other setting kept
    commands = [h["command"] for ev in ("SessionStart", "PreToolUse") for e in data["hooks"][ev] for h in e["hooks"]]
    assert any("auryn hook session-start" in c for c in commands)
    assert any("auryn hook pre-tool-use" in c for c in commands)

    adapter.deregister(reg)
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark" and not data.get("hooks", {}).get("SessionStart")


def test_read_config_rejects_invalid_utf8_as_runtime_error(tmp_path):
    # CodeRabbit #889: a non-UTF-8 settings file must raise RuntimeError (not a raw
    # UnicodeDecodeError), so best-effort callers that catch (RuntimeError, OSError) stay best-effort.
    from auryn.core import agents
    bad = tmp_path / "settings.json"
    bad.write_bytes(b"\xff\xfe not utf-8")
    import pytest
    with pytest.raises(RuntimeError):
        agents._read_config(bad)


@pytest.mark.parametrize("agent", ["codex", "copilot"])
def test_uninstall_also_cleans_the_profile_an_earlier_install_went_into(tmp_path, monkeypatch, agent):
    def adapter(profile):
        if agent == "codex":
            monkeypatch.setenv("CODEX_HOME", str(tmp_path / profile))
            return _codex()
        monkeypatch.setenv("COPILOT_HOME", str(tmp_path / profile))
        (tmp_path / profile).mkdir(exist_ok=True)
        return _copilot(tmp_path, monkeypatch)

    command = ["/py", "-m", "auryn", "mcp"]
    for profile in ("a", "b", "b", "a"):
        do_install(Backend(), adapters=[adapter(profile)], server_command=command)
    assert len(load_config().agents) == 2  # one record per profile, however often it was installed
    name = "hooks.json" if agent == "codex" else "hooks/auryn.json"
    assert (tmp_path / "a" / name).exists() and (tmp_path / "b" / name).exists()
    do_uninstall(adapters=[adapter("b")])
    assert not (tmp_path / "a" / name).exists() and not (tmp_path / "b" / name).exists()
    assert load_config().agents == ()
