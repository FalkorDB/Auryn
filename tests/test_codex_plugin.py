"""The Codex plugin in codex-plugin/ and the marketplace that lists it.

The plugin gives Codex what `auryn install` does, from one source: the server's tool profile and the
hooks' events, matcher, timeouts and arguments are read from the installer's code, and the skill is
the pinned release's skill, file for file.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from auryn.core import agents, nudge_hook, session_hook

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "codex-plugin"
PIN = re.compile(r"^falkordb-auryn\[embedded\]==(?P<version>\d+\.\d+\.\d+)$")
PACKAGED_SKILL = "packages/core/src/auryn/assets/skills/auryn"


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _manifest() -> dict:
    return _json(PLUGIN / ".codex-plugin" / "plugin.json")


def test_manifest_points_at_files_in_the_plugin():
    manifest = _manifest()

    paths = [manifest["skills"], manifest["mcpServers"], manifest["hooks"],
             manifest["interface"]["logo"], manifest["interface"]["composerIcon"]]
    for path in paths:
        assert path.startswith("./")
        assert (PLUGIN / path).exists(), path


def test_server_runs_the_exact_manifest_version():
    server = _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]
    (package,) = [arg for arg in server["args"] if arg.startswith("falkordb-auryn")]
    match = PIN.match(package)

    assert server["command"] == "uvx"
    assert match
    assert match["version"] == _manifest()["version"]
    assert server["args"][-2:] == ["auryn", "mcp"]
    # Codex starts the server in the user's project. A `cwd` would make Auryn index the plugin.
    assert "cwd" not in server


def test_server_offers_the_tools_auryn_install_gives_codex():
    assert _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]["env"] == {"AURYN_MCP_TOOLS": agents.ASK_TOOLS}


def _installed_hooks() -> dict[str, dict]:
    """The hooks `auryn install` gives Codex, by event."""
    return session_hook.hook_entries(["python", "-m", "auryn", "mcp"], agent="codex")


@pytest.mark.parametrize("event, args", [
    (session_hook.HOOK_EVENT, session_hook.HOOK_ARGS), (nudge_hook.HOOK_EVENT, nudge_hook.HOOK_ARGS)])
def test_hooks_are_the_ones_auryn_install_gives_codex(event, args):
    hooks = _json(PLUGIN / "hooks" / "hooks.json")["hooks"]
    assert set(hooks) == set(_installed_hooks())
    (entry,) = hooks[event]
    (hook,) = entry["hooks"]
    installed = _installed_hooks()[event]
    (installed_hook,) = installed["hooks"]

    assert entry.get("matcher") == installed.get("matcher")
    assert (hook["type"], hook["timeout"]) == (installed_hook["type"], installed_hook["timeout"])
    # The server's own command, run offline (a hook must not stop to download Auryn: the server does
    # that, and until then the hooks do nothing), with the installer's arguments in place of `mcp`.
    server = _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]
    expected = [server["command"], "--offline", *server["args"][:-1], *args, "--agent", "codex"]
    # Always exit 0: uvx exits 2 without Python 3.12, and Codex blocks a tool call whose hook exits 2.
    posix, ok = hook["command"].rsplit(" || ", 1)
    assert (shlex.split(posix), ok) == (expected, "true")
    # Codex runs this one in PowerShell or cmd.exe; Windows PowerShell has no `||`.
    windows = hook["commandWindows"]
    assert windows.startswith('cmd /c "') and windows.endswith(' || exit 0"')
    assert windows[len('cmd /c "'):-len(' || exit 0"')].split(" ") == expected


@pytest.mark.skipif(not shutil.which("uvx"), reason="needs uvx")
@pytest.mark.parametrize("shell", ["cmd", "powershell"] if sys.platform == "win32" else ["sh"])
@pytest.mark.parametrize("event", ["SessionStart", "PreToolUse"])
def test_hooks_never_fail_without_python_312(event, shell, tmp_path):
    hook = _json(PLUGIN / "hooks" / "hooks.json")["hooks"][event][0]["hooks"][0]
    env = {**os.environ, "UV_PYTHON_PREFERENCE": "only-managed", "UV_PYTHON_INSTALL_DIR": str(tmp_path)}
    line = {"sh": ["sh", "-c", hook["command"]],
            "cmd": f'cmd.exe /C "{hook["commandWindows"]}"',  # the line Codex builds
            "powershell": ["powershell", "-NoProfile", "-Command", hook["commandWindows"]]}[shell]

    run = subprocess.run(line, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    assert "No interpreter found" in run.stderr
    assert (run.returncode, run.stdout.strip()) == (0, "")


def test_readme_pins_the_same_release_as_the_server():
    pins = re.findall(r"falkordb-auryn\[embedded\]==([0-9.]+)", (PLUGIN / "README.md").read_text(encoding="utf-8"))

    assert pins and set(pins) == {_manifest()["version"]}


def test_skill_is_the_pinned_release_skill():
    """`auryn install` copies the packaged skill to ~/.agents/skills for Codex as it is, so the plugin
    carries the skill of the release it pins, file for file."""
    tag = f"v{_manifest()['version']}"
    listed = subprocess.run(["git", "ls-tree", "-r", "--name-only", tag, "--", f"{PACKAGED_SKILL}/"],
                            cwd=ROOT, capture_output=True, check=False)
    if listed.returncode != 0 or not listed.stdout.strip():
        if os.environ.get("CI"):
            pytest.fail(f"tag {tag} is missing; CI must fetch the tag the plugin pins")
        pytest.skip(f"tag {tag} isn't in this clone (git fetch origin tag {tag})")

    released = {name[len(PACKAGED_SKILL) + 1:]: name for name in listed.stdout.decode().splitlines()}
    plugin = PLUGIN / "skills" / "auryn"
    copied = sorted(p.relative_to(plugin).as_posix() for p in plugin.rglob("*") if p.is_file())
    assert copied == sorted(released), f"the plugin's skill files must be the {tag} skill's files"
    for relative, name in released.items():
        shown = subprocess.run(["git", "show", f"{tag}:{name}"], cwd=ROOT, capture_output=True, check=True)
        assert (plugin / relative).read_bytes() == shown.stdout, f"copy {name} from {tag} to codex-plugin/skills/auryn/{relative}"


def test_marketplace_lists_the_plugin():
    marketplace = _json(ROOT / ".agents" / "plugins" / "marketplace.json")
    (entry,) = marketplace["plugins"]

    assert entry["name"] == _manifest()["name"]
    assert entry["source"]["source"] == "local"
    assert (ROOT / entry["source"]["path"]).resolve() == PLUGIN
    assert entry["policy"] == {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert f"codex plugin add {entry['name']}@{marketplace['name']}" in readme
