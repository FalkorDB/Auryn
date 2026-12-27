"""Adapters that register/deregister the Auryn MCP server with a coding agent, behind a
tiny interface -- ``detect`` / ``register`` / ``deregister`` -- so adding an agent is a new
adapter, not new orchestration (see core/install.py).

Three shapes:
- **Claude Code / OpenAI Codex** register via their own ``<cli> mcp`` command, and also get the
  skill and the two session hooks. A CLI lets the agent own its config file format -- notably Codex keeps MCP
  servers in TOML (``~/.codex/config.toml``), which ``codex mcp add`` writes and preserves.
- **Antigravity, GitHub Copilot, Cursor, Windsurf, Gemini CLI, VS Code Copilot Chat** register by
  merging an entry into a JSON config file (:class:`McpConfigAgent`). Most use the standard
  ``mcpServers`` map, but VS Code uses a ``servers`` map with a ``type: stdio`` entry -- both are
  the same adapter parameterised by ``servers_key`` / ``entry_extra``. Copilot and Cursor also get
  the skill and the session hooks (:class:`HookedMcpAgent`).
- **Generic AGENTS.md / Aider** register by merging a delimited markdown section into an
  instructions file (:class:`AgentsMdAgent`) -- for agents that read repo/user guidance from
  Markdown rather than an MCP config. Aider has no stable native MCP config, so it is served this
  way (its conventions file, loaded with ``aider --read``).

Everything is *user-scoped* and outside the user's repo. All the moving parts (the subprocess
runner, the skills dir, the config file paths) are injectable, so every adapter is unit-testable
without the real agent installed or its real config touched.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from auryn.core.app_config import AgentRegistration, load_config

logger = logging.getLogger("auryn.agents")

Runner = Callable[[list[str]], subprocess.CompletedProcess]

_SKILL_NAME = "auryn"
_SERVER_NAME = "auryn"
_MCP_SERVERS_KEY = "mcpServers"
ASK_TOOLS = "ask"  # the tool profile (mcp/server.py) of the server registered with Codex, Copilot and Cursor


def _default_run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _skill_source() -> Path:
    """The bundled skill shipped inside the package (works for editable and wheel installs)."""
    return Path(__file__).resolve().parent.parent / "assets" / "skills" / _SKILL_NAME


def _remove_skill(dest: Path) -> None:
    """Delete the files install copied into `dest` -- the bundled skill's own -- and then `dest`
    itself if that leaves it empty. A file the user put in that folder is theirs, and stays.
    Best-effort, like the rmtree it replaces: a file that can't be removed is left behind rather
    than aborting the rest of uninstall."""
    try:
        if dest.is_symlink():  # the user pointed the skill at a folder of their own: none of it is ours
            return
    except OSError:  # a folder we cannot even look into is left as it is
        return
    src = _skill_source()
    for item in sorted(src.rglob("*"), reverse=True):  # children before their directory
        target = dest / item.relative_to(src)
        with contextlib.suppress(OSError):  # gone already, not removable, or a dir holding the user's files
            if target.is_dir() and not target.is_symlink():
                target.rmdir()
            else:
                target.unlink()  # a file -- or a link the user put in its place: the link, never its target
    with contextlib.suppress(OSError):
        dest.rmdir()


def _install_skill(dest: Path) -> str | None:
    """Copy the bundled skill to `dest` and return that path, or None when `dest` is a symlink: the
    user pointed the skill at a folder of their own (see _remove_skill), and a copy would go through
    the link and replace their files."""
    if dest.is_symlink():
        logger.warning("Kept your own skill at %s (a symlink); the bundled one was not copied", dest)
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_skill_source(), dest, dirs_exist_ok=True)
    return str(dest)


# ── Claude Code (CLI-based) ───────────────────────────────────────────────────
class ClaudeCode:
    """Claude Code integration via its `claude mcp` CLI, plus two user-level hooks in
    ~/.claude/settings.json, both silent outside indexed repos: SessionStart
    (`auryn hook session-start`, core/session_hook.py) states the use-`ask`-first rule, and
    PreToolUse (`auryn hook pre-tool-use`, core/nudge_hook.py) nudges once on the first search
    that names a symbol or file in the graph."""

    name = "claude-code"

    def __init__(
        self, run: Runner = _default_run, skills_dir: Path | None = None, config_path: Path | None = None,
        settings_path: Path | None = None,
    ) -> None:
        self._run = run
        self._skills_dir = skills_dir
        self._config_path = config_path
        self._settings_path = settings_path

    def _settings(self) -> Path:
        if self._settings_path is not None:
            return self._settings_path
        env = os.environ.get("AURYN_CLAUDE_SETTINGS")  # test/override hook
        if env:
            return Path(env).expanduser()
        # Honor CLAUDE_CONFIG_DIR so the hooks land in the SAME profile `claude mcp add` targeted:
        # Claude Code reads user settings from $CLAUDE_CONFIG_DIR/settings.json when set, else
        # ~/.claude/settings.json. Writing to the default profile when another is active would both
        # miss the active profile and add hooks the user didn't intend to the default one.
        cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(cfg_dir).expanduser() if cfg_dir else Path.home() / ".claude"
        return base / "settings.json"

    def _install_hook(self, server_command: list[str]) -> None:
        """Merge our SessionStart + PreToolUse hooks into settings.json, keeping every other
        setting. Best-effort: a settings file we can't parse is left alone (the MCP registration
        still stands)."""
        from auryn.core import session_hook

        path = self._settings()
        try:
            data = _read_config(path)
            _write_config(path, session_hook.add_to_settings(data, session_hook.hook_entries(server_command)))
        except Exception as e:  # noqa: BLE001
            logger.warning("Skipped the Claude Code session hooks (%s): %s", path, e)

    def _remove_hook(self) -> None:
        from auryn.core import session_hook

        path = self._settings()
        try:
            data = _read_config(path)
            if session_hook.remove_from_settings(data):
                _write_config(path, data)
        except (RuntimeError, OSError) as e:  # best-effort: a bad/unreadable/unwritable settings file
            # must not break deregister after MCP + skill removal already ran
            logger.warning("Skipped removing the Claude Code session hooks (%s): %s", path, e)

    def detect(self) -> bool:
        """Present iff the `claude` CLI is on PATH."""
        return shutil.which("claude") is not None

    def _skills_root(self) -> Path:
        if self._skills_dir is not None:
            return self._skills_dir
        env = os.environ.get("AURYN_CLAUDE_SKILLS")  # test/override hook
        return Path(env).expanduser() if env else Path.home() / ".claude" / "skills"

    def _claude_config(self) -> Path:
        if self._config_path is not None:
            return self._config_path
        env = os.environ.get("AURYN_CLAUDE_CONFIG")  # test/override hook
        if env:
            return Path(env).expanduser()
        # Patch the file `claude mcp add` actually wrote: Claude Code honors CLAUDE_CONFIG_DIR and
        # puts the user-scope config at $CLAUDE_CONFIG_DIR/.claude.json when set, else ~/.claude.json.
        cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(cfg_dir).expanduser() if cfg_dir else Path.home()
        return base / ".claude.json"

    def _enable_always_load(self) -> None:
        """Mark our server so Claude Code loads its tools into the agent's INITIAL tool list,
        instead of deferring them behind tool search. `claude mcp add` has no flag for this, so we
        patch the config it just wrote (user scope -> ~/.claude.json, a `mcpServers` map). Without
        it, in a tool-heavy setup the code-graph tools are invisible until the agent happens to
        search for them -- so it often just greps instead (measured). Best-effort and never fatal:
        a missing / unparseable / unwritable config is left as-is (the server still works, only
        deferred). `alwaysLoad` is understood by Claude Code >= 2.1.121; older versions ignore the
        unknown field, so writing it is harmless either way."""
        path = self._claude_config()
        try:
            raw = path.read_text(encoding="utf-8") if path.exists() else None
        except OSError:
            return  # unreadable -> leave it; don't clobber what we can't round-trip
        if raw is None:
            return  # missing -> nothing to patch
        try:
            data = json.loads(raw)
        except ValueError:
            return  # unparseable -> leave it; don't clobber what we can't round-trip
        if not isinstance(data, dict):
            return
        servers = data.get(_MCP_SERVERS_KEY)
        entry = servers.get(_SERVER_NAME) if isinstance(servers, dict) else None
        if isinstance(entry, dict) and entry.get("alwaysLoad") is not True:
            entry["alwaysLoad"] = True
            try:
                # Re-read immediately before the whole-file replace: Claude Code also writes
                # ~/.claude.json during sessions, and _write_config rewrites the ENTIRE file. If it
                # changed since the snapshot above, a concurrent writer (e.g. `claude mcp add`)
                # committed in between -- skip rather than clobber it (the server just stays deferred,
                # which the best-effort design accepts). Narrows the race to the re-read..replace
                # window; it does not eliminate it.
                if path.read_text(encoding="utf-8") == raw:
                    _write_config(path, data)
            except OSError:
                pass  # best-effort: a failed patch must never abort registration

    def register(self, server_command: list[str]) -> AgentRegistration:
        """Register the MCP server (user scope) and install the skill. Idempotent: any prior
        registration under the same name is removed first, so re-running install is safe."""
        self._run(["claude", "mcp", "remove", "-s", "user", _SERVER_NAME])  # best-effort clear
        added = self._run(["claude", "mcp", "add", "-s", "user", _SERVER_NAME, "--", *server_command])
        if added.returncode != 0:
            raise RuntimeError(f"`claude mcp add` failed: {(added.stderr or added.stdout).strip()}")
        self._enable_always_load()  # surface the tools upfront, don't let them hide behind tool-search

        skill_path = _install_skill(self._skills_root() / _SKILL_NAME)
        self._install_hook(server_command)  # independent of the skill: installed even when it was kept
        return AgentRegistration(name=self.name, scope="user", server_name=_SERVER_NAME, skill_path=skill_path)

    def deregister(self, reg: AgentRegistration) -> None:
        """Reverse a register(): remove the MCP server, the installed skill and the session hooks.
        Best-effort and idempotent -- a no-op if the user already removed any of them."""
        self._run(["claude", "mcp", "remove", "-s", reg.scope, reg.server_name])
        if reg.skill_path:
            _remove_skill(Path(reg.skill_path))
        self._remove_hook()


def _shared_skills_dir() -> Path:
    """~/.agents/skills, the user-level folder several agents scan (Codex, GitHub Copilot, Cursor)."""
    env = os.environ.get("AURYN_AGENTS_SKILLS")  # test/override hook
    return Path(env).expanduser() if env else Path.home() / ".agents" / "skills"


def _install_shared_skill(skills_dir: Path) -> str | None:
    """Copy the skill and return its folder. A SKILL.md that no install of ours recorded, or that
    is a link, is the user's own: it stays, and None keeps uninstall away from it too. Best-effort:
    a folder we can't write must not lose the record of the MCP server registered just before."""
    dest = skills_dir / _SKILL_NAME
    mine = dest / "SKILL.md"
    recorded = any(a.skill_path == str(dest) for a in load_config().agents)
    fresh = False
    try:
        try:
            mine.stat()  # not exists(): from Python 3.14 that calls a folder we can't open missing
        except FileNotFoundError:
            fresh = not dest.is_symlink()
        if mine.is_symlink() or (mine.exists() and not recorded
                                 and mine.read_bytes() != (_skill_source() / "SKILL.md").read_bytes()):
            logger.warning("Kept your own skill at %s; the bundled one was not copied", dest)
            return None
        return _install_skill(dest)
    except OSError as e:
        logger.warning("Skipped the skill (%s): %s", dest, e)
        if fresh and not recorded:  # half a copy would pass for the user's own skill next time
            with contextlib.suppress(OSError):
                _remove_skill(dest)
        return str(dest) if recorded else None


# ── OpenAI Codex (CLI-based) ──────────────────────────────────────────────────
def _codex_app_binaries() -> list[Path]:
    """Where the macOS desktop app keeps the Codex CLI it ships. It puts no `codex` on PATH."""
    if sys.platform != "darwin":
        return []
    inside = Path("ChatGPT.app") / "Contents" / "Resources" / "codex-cli" / "bin" / "codex"
    return [apps / inside for apps in (Path("/Applications"), Path.home() / "Applications")]


@contextlib.contextmanager
def _codex_home(hooks_file: str | None):
    """Point the `codex` CLI at the profile whose hooks file install recorded, if any: CODEX_HOME may
    name another one by the time of the uninstall."""
    before = os.environ.get("CODEX_HOME")
    if hooks_file:
        os.environ["CODEX_HOME"] = str(Path(hooks_file).parent)
    try:
        yield
    finally:
        if before is not None:
            os.environ["CODEX_HOME"] = before
        elif hooks_file:
            del os.environ["CODEX_HOME"]


class CodexCli:
    """OpenAI Codex integration, shared by the Codex CLI and the desktop app (both read ~/.codex).
    The MCP server goes through `codex mcp`: Codex keeps servers in TOML (~/.codex/config.toml), and
    delegating lets it own that format rather than us hand-editing TOML and risking clobbering the
    user's other config. The skill goes to ~/.agents/skills, the user-level folder Codex scans, and
    the SessionStart and PreToolUse hooks to ~/.codex/hooks.json, which has the shape of Claude
    Code's settings `hooks`. Codex skips a new or changed hook until the user trusts it in /hooks."""

    name = "codex"

    def __init__(self, run: Runner = _default_run, binary: str | None = None) -> None:
        self._run = run
        self._binary = binary

    def _bin(self) -> str | None:
        """The `codex` to run: the one on PATH, else the desktop app's; None if neither is there."""
        if self._binary is not None:
            return self._binary
        if shutil.which("codex") is not None:
            return "codex"
        return next((str(p) for p in _codex_app_binaries() if p.is_file()), None)

    def _hooks_file(self) -> Path:
        home = os.environ.get("CODEX_HOME")  # Codex's own variable
        return (Path(home).expanduser() if home else Path.home() / ".codex") / "hooks.json"

    def _install_hooks(self, server_command: list[str]) -> str | None:
        """Merge our hooks into hooks.json and return its path. Best-effort, like Claude Code's: a file
        we can't parse is left alone, and the MCP registration still stands. The path is returned even then
        if an earlier install recorded it: our hooks are still in there for uninstall to find."""
        from auryn.core import session_hook

        path = self._hooks_file()
        try:
            data = _read_config(path)
            _write_config(path, session_hook.add_to_settings(
                data, session_hook.hook_entries(server_command, agent="codex")))
        except Exception as e:  # noqa: BLE001
            logger.warning("Skipped the Codex session hooks (%s): %s", path, e)
            recorded = any(a.name == self.name and a.config_path == str(path) for a in load_config().agents)
            return str(path) if recorded else None
        return str(path)

    def _remove_hooks(self, recorded: str | None) -> None:
        """Take our hooks out of the file install recorded. Failing is an error when they are in there, so
        uninstall keeps the agent on record to retry. With no file recorded, the last install wrote none,
        but an earlier one may have: the file's text tells."""
        from auryn.core import session_hook

        path = Path(recorded) if recorded else self._hooks_file()
        try:
            data = _read_config(path)
            if not session_hook.remove_from_settings(data):
                return
            if data or path.is_symlink():
                _write_config(path, data)
            else:  # it held only our hooks
                path.unlink()
        except (RuntimeError, OSError) as e:
            ours = bool(recorded)
            with contextlib.suppress(OSError):
                ours = ours or b"-m auryn hook " in path.read_bytes()  # as hook_command writes it
            if ours:
                raise
            logger.warning("Skipped removing the Codex session hooks (%s): %s", path, e)

    def detect(self) -> bool:
        """Present iff the `codex` CLI is on PATH or the desktop app that ships it is installed."""
        return self._bin() is not None

    def register(self, server_command: list[str]) -> AgentRegistration:
        """Register the MCP server, then install the skill and the hooks. Idempotent: clear any
        prior entry of the same name first, so re-running install is safe (mirrors the Claude Code
        adapter). A re-run writes the same hooks, so the user's approval of them stands."""
        codex = self._bin() or "codex"
        self._run([codex, "mcp", "remove", _SERVER_NAME])  # best-effort clear
        added = self._run([codex, "mcp", "add", _SERVER_NAME, "--env", f"AURYN_MCP_TOOLS={ASK_TOOLS}",
                           "--", *server_command])
        if added.returncode != 0:
            raise RuntimeError(f"`codex mcp add` failed: {(added.stderr or added.stdout).strip()}")
        skill_path = _install_shared_skill(_shared_skills_dir())
        # The hooks file is recorded: at uninstall, CODEX_HOME may name another profile.
        return AgentRegistration(name=self.name, scope="user", server_name=_SERVER_NAME, skill_path=skill_path,
                                 config_path=self._install_hooks(server_command))

    def deregister(self, reg: AgentRegistration) -> None:
        """Reverse a register(): remove the MCP server, the skill and the hooks. Idempotent.
        The files need no CLI, so they go even when Codex itself is gone. A removal Codex reports as
        failed (its config.toml is broken, say) is an error, so uninstall keeps it on record to retry."""
        try:
            with _codex_home(reg.config_path):
                removed = self._run([self._bin() or "codex", "mcp", "remove", reg.server_name])
        finally:
            if reg.skill_path:
                _remove_skill(Path(reg.skill_path))
            self._remove_hooks(reg.config_path)
        profile_gone = reg.config_path and not Path(reg.config_path).parent.is_dir()
        if removed.returncode != 0 and not profile_gone:  # having no such server is a success to Codex
            raise RuntimeError(f"`codex mcp remove` failed: {(removed.stderr or removed.stdout).strip()}")


# ── File-config agents (Antigravity / Copilot / Cursor / Windsurf / Gemini CLI) ─
def _read_config(path: Path) -> dict:
    """Parse an agent's MCP config, or {} if it doesn't exist yet. Raises if the file exists but
    isn't valid JSON, or isn't a JSON object -- so we refuse to clobber a config we can't safely
    round-trip (e.g. a JSONC file with comments) rather than silently wiping the user's other
    servers."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:  # not exists(): from Python 3.14 that calls a file we can't reach missing
        return {}
    except UnicodeDecodeError as e:
        # not valid UTF-8 -> can't round-trip; same "refuse to clobber" contract as bad JSON. A
        # RuntimeError (not the raw ValueError-subclass) so best-effort callers catch it uniformly.
        raise RuntimeError(f"{path} is not valid UTF-8; refusing to overwrite it") from e
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RuntimeError(f"{path} is not valid JSON (comments not supported); refusing to overwrite it") from e
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} is not a JSON object; refusing to overwrite it")
    return data


def _write_config(path: Path, data: dict) -> None:
    """Write JSON as UTF-8 and atomically (a UNIQUE temp file in the same dir + os.replace), so a
    failed / raced / concurrent write can never leave a half-written config -- these are the user's
    real agent configs, which also hold settings (and MCP env/secrets) we don't own. The temp file
    inherits the existing config's permissions (or 0600 for a new file) so os.replace never widens
    the mode and exposes secrets to other local users."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Follow a symlink to its target so we update the real file (e.g. a managed dotfiles config)
    # rather than replacing the link with a regular file, as a plain write_text would.
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = target.stat().st_mode & 0o777  # preserve the existing file's perms
    except OSError:
        mode = 0o600  # new file: owner-only, since configs may hold secrets
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)  # don't leave a stray temp file behind on failure
        raise


@dataclass
class McpConfigAgent:
    """An agent that registers MCP servers by a JSON config file holding a map of named servers --
    Antigravity, GitHub Copilot (CLI), Cursor, Windsurf, Gemini CLI, VS Code Copilot Chat.
    Detection is "the agent's home dir exists"; register/deregister merge or remove *only* our
    entry, preserving everything else in the file. ``app_dir`` and ``config_path`` are plain fields
    so tests point them at a temp dir.

    The map key and entry shape are parameterised: most agents use ``mcpServers`` with a
    ``{command, args}`` entry, but VS Code uses ``servers`` and wants a ``type: "stdio"`` on the
    entry (see :func:`vscode_adapter`). ``servers_key`` / ``entry_extra`` cover that difference
    without a second class or the wrong schema."""

    name: str
    app_dir: Path  # detection: does the agent's config home exist?
    config_path: Path  # the JSON file with the servers map
    server_name: str = _SERVER_NAME
    servers_key: str = _MCP_SERVERS_KEY  # "mcpServers" for most; "servers" for VS Code
    entry_extra: dict | None = None  # merged into each entry, e.g. {"type": "stdio"} for VS Code

    def detect(self) -> bool:
        return self.app_dir.exists()

    def register(self, server_command: list[str]) -> AgentRegistration:
        data = _read_config(self.config_path)
        servers = data.get(self.servers_key)
        if servers is None:  # absent, or an explicit `null`: nothing there to preserve
            servers = data[self.servers_key] = {}
        if not isinstance(servers, dict):  # some other shape: not ours to replace with an empty map
            raise RuntimeError(f"{self.config_path}: `{self.servers_key}` is not an object; refusing to overwrite it")
        entry = {"command": server_command[0], "args": list(server_command[1:])}
        if self.entry_extra:
            entry = {**self.entry_extra, **entry}
        servers[self.server_name] = entry
        _write_config(self.config_path, data)
        return AgentRegistration(
            name=self.name, scope="user", server_name=self.server_name, config_path=str(self.config_path)
        )

    def deregister(self, reg: AgentRegistration) -> None:
        path = Path(reg.config_path) if reg.config_path else self.config_path
        try:
            data = _read_config(path)
        except RuntimeError:
            return  # can't safely edit an unparseable file; leave it alone
        servers = data.get(self.servers_key)
        if isinstance(servers, dict) and reg.server_name in servers:
            del servers[reg.server_name]
            _write_config(path, data)


def _home() -> Path:
    # Indirection so tests can monkeypatch a fake home if they exercise the real factories.
    return Path.home()


def antigravity_adapter() -> McpConfigAgent:
    # Google Antigravity (the IDE, 2.0, and CLI) share one global MCP config at
    # ~/.gemini/config/mcp_config.json, keyed by the standard `mcpServers` map with local servers
    # as {command, args} -- verified against Antigravity's docs (Nov 2025). NOTE: this is NOT the
    # Gemini CLI, which reads ~/.gemini/settings.json; both merely live under the shared ~/.gemini
    # namespace, so detection on ~/.gemini is deliberately broad (a gcloud/Gemini-CLI user without
    # Antigravity may match -- harmless, we just write a file Antigravity would read if installed).
    # For future remote-server support, Antigravity uses `serverUrl` (not `url`) unlike Cursor/VS Code.
    h = _home()
    return McpConfigAgent("antigravity", h / ".gemini", h / ".gemini" / "config" / "mcp_config.json")


class HookedMcpAgent(McpConfigAgent):
    """An McpConfigAgent that also gets the skill and the two session hooks, in a JSON file whose events
    list the commands directly. A subclass names that file and its entries."""

    def _hooks_file(self, config_path: Path) -> Path:
        raise NotImplementedError

    def _hook_entries(self, server_command: list[str]) -> dict:
        raise NotImplementedError

    def _skills_dir(self) -> Path:
        return _shared_skills_dir()

    def register(self, server_command: list[str]) -> AgentRegistration:
        reg = super().register(server_command)
        from auryn.core import session_hook

        path = self._hooks_file(self.config_path)
        try:
            data = _read_config(path)
            session_hook.remove_flat(data)
            for event, entries in self._hook_entries(server_command).items():
                data.setdefault("hooks", {}).setdefault(event, []).extend(entries)
            _write_config(path, {"version": 1, **data})
        except Exception as e:  # noqa: BLE001  # the MCP server is registered: it must still get recorded
            logger.warning("Skipped the %s session hooks (%s): %s", self.name, path, e)
        return replace(reg, skill_path=_install_shared_skill(self._skills_dir()))

    def _remove_hooks(self, path: Path) -> None:
        """Take our hooks out, and the file with them unless it holds others. Failing is an error when
        ours are in there, or may be (the file can't be read), so uninstall keeps the agent on record to retry."""
        from auryn.core import session_hook

        try:
            data = _read_config(path)
            if not session_hook.remove_flat(data):
                return
            # The user's own settings keep the file. So does a link: clean the file it points to, keep both.
            if data.get("hooks") or data.keys() - {"version", "hooks"} or path.is_symlink():
                _write_config(path, data)
            else:
                path.unlink()
        except (RuntimeError, OSError) as e:
            # The PowerShell form quotes each word. Raises too when the file can't be read.
            if b"-m auryn hook " in path.read_bytes().replace(b"'", b""):
                raise
            logger.warning("Skipped removing the %s session hooks (%s): %s", self.name, path, e)

    def deregister(self, reg: AgentRegistration) -> None:
        if reg.skill_path:
            _remove_skill(Path(reg.skill_path))
        try:
            self._remove_hooks(self._hooks_file(Path(reg.config_path) if reg.config_path else self.config_path))
        finally:  # hooks we can't clean must not keep the server registered
            super().deregister(reg)


class CopilotAgent(HookedMcpAgent):
    """GitHub Copilot: the CLI, the desktop app and VS Code's Copilot sessions all read ~/.copilot. The
    hooks go to a file of their own, hooks/auryn.json."""

    def detect(self) -> bool:
        """Copilot has run here, or VS Code has: its Copilot sessions create ~/.copilot only on first use."""
        return super().detect() or _vscode_user_dir().exists()

    def _hooks_file(self, config_path: Path) -> Path:
        return config_path.parent / "hooks" / "auryn.json"

    def _hook_entries(self, server_command: list[str]) -> dict:
        from auryn.core import session_hook

        return session_hook.copilot_hooks(server_command)

    def _skills_dir(self) -> Path:
        # With COPILOT_HOME set, Copilot doesn't scan ~/.agents/skills.
        return self.app_dir / "skills" if os.environ.get("COPILOT_HOME") else _shared_skills_dir()


class CursorAgent(HookedMcpAgent):
    """Cursor (named Grok Build since late 2026; it still reads ~/.cursor)."""

    def _hooks_file(self, config_path: Path) -> Path:
        return config_path.parent / "hooks.json"

    def _hook_entries(self, server_command: list[str]) -> dict:
        from auryn.core import session_hook

        return session_hook.cursor_hooks(server_command)


def github_copilot_adapter() -> CopilotAgent:
    home = os.environ.get("COPILOT_HOME")  # Copilot's own variable
    h = Path(home).expanduser() if home else _home() / ".copilot"
    return CopilotAgent("github-copilot", h, h / "mcp-config.json",
                        entry_extra={"env": {"AURYN_MCP_TOOLS": ASK_TOOLS}})


def cursor_adapter() -> CursorAgent:
    h = _home()
    return CursorAgent("cursor", h / ".cursor", h / ".cursor" / "mcp.json",
                       entry_extra={"env": {"AURYN_MCP_TOOLS": ASK_TOOLS}})


def windsurf_adapter() -> McpConfigAgent:
    h = _home()
    return McpConfigAgent("windsurf", h / ".codeium", h / ".codeium" / "windsurf" / "mcp_config.json")


def gemini_cli_adapter() -> McpConfigAgent:
    # Gemini CLI reads ~/.gemini/settings.json with the standard `mcpServers` map ({command, args}
    # for local servers) -- the same shape as Cursor/Copilot, so it's a plain McpConfigAgent. This
    # is distinct from antigravity_adapter (config/mcp_config.json under the same ~/.gemini home):
    # both may register when ~/.gemini exists, each writing its own file, which is harmless. Merging
    # only the mcpServers entry preserves the user's other settings.json keys (theme, model, ...).
    h = _home()
    return McpConfigAgent("gemini-cli", h / ".gemini", h / ".gemini" / "settings.json")


def _vscode_user_dir() -> Path:
    """VS Code's user profile folder; it exists iff VS Code has run on this machine."""
    if sys.platform == "darwin":
        base = _home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or _home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or _home() / ".config")
    return base / "Code" / "User"


def vscode_adapter() -> McpConfigAgent:
    # VS Code's own USER-scoped mcp.json (Command Palette -> "MCP: Open User Configuration"): the map
    # key is `servers` (not `mcpServers`) and a local server carries `type: "stdio"` -- per VS Code's MCP
    # configuration reference. Its Copilot sessions also read ~/.copilot, where CopilotAgent puts the
    # skill, the hooks and the same server. With both files, VS Code runs one server and THIS entry wins
    # (seen in 1.150), so it needs the same tool profile: the session note names `ask`.
    user = _vscode_user_dir()
    return McpConfigAgent("vscode", user, user / "mcp.json", servers_key="servers",
                          entry_extra={"type": "stdio", "env": {"AURYN_MCP_TOOLS": ASK_TOOLS}})


# ── Markdown-instructions agents (generic AGENTS.md / Aider) ──────────────────
_AGENTS_MD_BEGIN = "<!-- BEGIN auryn (managed by `auryn install`) -->"
_AGENTS_MD_END = "<!-- END auryn -->"


def _agents_md_block(server_command: list[str]) -> str:
    """The delimited section we own inside an AGENTS.md/CONVENTIONS.md file. Idempotent by its BEGIN
    /END markers; text mirrors the bundled `auryn` skill so every surface gives the same advice:
    query the Auryn MCP server first for structural questions."""
    cmd = " ".join(server_command)
    body = f"""## Auryn (MCP server: `{_SERVER_NAME}`)

Repositories indexed by Auryn have a queryable **code graph** behind the `{_SERVER_NAME}` MCP server
(start command: `{cmd}`). For a *structural* question -- who calls X, what X calls, what breaks if X
changes, which endpoints reach X, the path between two symbols -- query the graph before grepping and
reading files. Start with `locate(name=...)` (or `search_code(query=...)` by meaning) for a node id,
then `related(id, direction, edge_types?)` for its callers/callees/sub- or supertypes, or
`path_between(a, b)` for how two symbols connect; `get_entities([ids])` hydrates ids and `run_cypher`
(after `get_schema`) answers aggregates.

Each result carries its `file_path` and `L<line>` location: **cite that file:line directly**, and
`get_entities([id])` hydrates the full source only when you need it -- so open a file only for lines
the answer does not show. If a query returns nothing, `auryn_status` says whether the graph has data
(`index_repository(path=".")` builds it).

Agents that read this file but do not speak MCP (e.g. Aider) still benefit: prefer the graph's
structural view over ad-hoc file spelunking when reasoning about the code."""
    return f"{_AGENTS_MD_BEGIN}\n{body}\n{_AGENTS_MD_END}"


def _merge_md_section(text: str | None, block: str) -> str:
    """Insert or replace our delimited block, preserving all surrounding text. Idempotent: a second
    call replaces the previous block in place rather than appending a duplicate. `text` is None
    for a file that doesn't exist yet: only then does the result START with our block, which is
    how deregister later tells a file we created from an (even empty) one that predated us."""
    if text is None:
        return block + "\n"
    if _AGENTS_MD_BEGIN in text and _AGENTS_MD_END in text:
        start = text.index(_AGENTS_MD_BEGIN)
        end = text.index(_AGENTS_MD_END) + len(_AGENTS_MD_END)
        return text[:start] + block + text[end:]
    return text.rstrip("\n") + "\n\n" + block + "\n"


def _strip_md_section(text: str) -> str:
    """Remove our delimited block (and its padding), leaving the rest of the file intact."""
    if _AGENTS_MD_BEGIN not in text or _AGENTS_MD_END not in text:
        return text
    start = text.index(_AGENTS_MD_BEGIN)
    end = text.index(_AGENTS_MD_END) + len(_AGENTS_MD_END)
    before, after = text[:start], text[end:]
    if before.strip() and after.strip():
        return before.rstrip("\n") + "\n\n" + after.lstrip("\n")
    return before.strip("\n") + after.strip("\n")


@dataclass
class AgentsMdAgent:
    """An agent configured by a Markdown instructions file (AGENTS.md / CONVENTIONS.md) rather than
    an MCP config -- we merge a clearly-delimited `auryn` section telling the agent to use the
    Auryn MCP tools first. The merge is idempotent (BEGIN/END markers) and never clobbers the
    rest of the file. ``path`` and ``detector`` are plain fields so tests point them at a temp dir.

    Detection: ``detector`` if given, else always True. The *generic* AGENTS.md target is a
    universal, agent-agnostic fallback -- writing a delimited, idempotent Markdown block is always
    safe and any AGENTS.md-aware agent benefits -- so it detects True everywhere. The Aider target
    passes a ``detector`` gated on the ``aider`` CLI being installed, since it writes Aider's own
    conventions file."""

    name: str
    path: Path  # the Markdown file to write/merge
    detector: Callable[[], bool] | None = None
    server_name: str = _SERVER_NAME

    def detect(self) -> bool:
        return self.detector() if self.detector is not None else True

    def register(self, server_command: list[str]) -> AgentRegistration:
        text = self.path.read_text(encoding="utf-8") if self.path.exists() else None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(_merge_md_section(text, _agents_md_block(server_command)), encoding="utf-8")
        return AgentRegistration(
            name=self.name, scope="user", server_name=self.server_name, config_path=str(self.path)
        )

    def deregister(self, reg: AgentRegistration) -> None:
        path = Path(reg.config_path) if reg.config_path else self.path
        if not path.exists():
            return
        text = path.read_text(encoding="utf-8")
        stripped = _strip_md_section(text)
        # A byte-order mark an editor added since is not content: without this a file we created
        # would be kept, holding nothing but the mark.
        if stripped.lstrip("\ufeff").strip():
            path.write_text(stripped.rstrip("\n") + "\n", encoding="utf-8")
        elif text.lstrip("\ufeff").startswith(_AGENTS_MD_BEGIN):
            # The file held only our section, from its first byte (we created it) -> remove it.
            # An EMPTY file that an older version merged into looks the same -- that version kept
            # nothing to tell the two apart -- and is removed too.
            path.unlink()
        else:
            path.write_text("", encoding="utf-8")  # an empty file that predated us (see _merge_md_section): still the user's


def agents_md_adapter(enabled: bool = False) -> AgentsMdAgent:
    # Generic AGENTS.md target: the emerging cross-agent convention is a Markdown instructions file
    # many tools read. Install is user-scoped, so it would be a user-global ~/AGENTS.md -- which
    # Claude Code (and others) load in EVERY repo under $HOME that lacks its own CLAUDE.md, telling
    # agents to query a graph that usually doesn't exist for that repo, while repos that do have a
    # CLAUDE.md never see it. So it's opt-in (`auryn install --agents-md`); Claude Code gets the
    # graph-aware session hooks instead. The adapter is always listed so uninstall can still
    # remove a block an earlier install wrote.
    return AgentsMdAgent("agents-md", _home() / "AGENTS.md", detector=lambda: enabled)


def aider_adapter() -> AgentsMdAgent:
    # Aider has no stable native MCP configuration (its docs describe none; MCP is only third-party
    # /experimental), but it *does* load Markdown convention files into context via `aider --read`
    # (or a `read:` entry in .aider.conf.yml). So the best available integration is to write our
    # Auryn guidance into Aider's conventions file (~/CONVENTIONS.md, Aider's documented
    # default name); the user loads it with `aider --read ~/CONVENTIONS.md`. Detection is gated on
    # the `aider` CLI being on PATH so we don't drop a file for users who don't have Aider.
    return AgentsMdAgent("aider", _home() / "CONVENTIONS.md", detector=lambda: shutil.which("aider") is not None)


def default_adapters(*, agents_md: bool = False) -> list:
    """Every agent install/uninstall considers; only *detected* ones are actually registered.
    `agents_md` opts into the generic ~/AGENTS.md block (off by default)."""
    return [
        ClaudeCode(),
        CodexCli(),
        antigravity_adapter(),
        github_copilot_adapter(),
        cursor_adapter(),
        windsurf_adapter(),
        gemini_cli_adapter(),
        vscode_adapter(),
        agents_md_adapter(agents_md),
        aider_adapter(),
    ]
