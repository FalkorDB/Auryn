"""The Codex plugin in codex-plugin/ and the marketplace that lists it."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "codex-plugin"
PIN = re.compile(r"^falkordb-auryn\[embedded\]==(?P<version>\d+\.\d+\.\d+)$")
PACKAGED_SKILL = "packages/core/src/auryn/assets/skills/auryn/SKILL.md"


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


def test_server_offers_ask_like_auryn_install():
    assert _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]["env"] == {"AURYN_MCP_TOOLS": "ask"}


@pytest.mark.parametrize("event, matcher, name", [
    ("SessionStart", None, "session-start"), ("PreToolUse", "Bash|mcp__auryn__.*", "pre-tool-use")])
def test_hooks_run_the_exact_manifest_version(event, matcher, name):
    hooks = _json(PLUGIN / "hooks" / "hooks.json")["hooks"]
    assert set(hooks) == {"SessionStart", "PreToolUse"}
    (entry,) = hooks[event]
    (hook,) = entry["hooks"]

    # --offline: a hook must not stop to download Auryn. The server does that; until then hooks do nothing.
    uvx, run = "uvx --offline --python 3.12 --from", f"auryn hook {name} --agent codex"
    release = f"falkordb-auryn[embedded]=={_manifest()['version']}"
    assert entry.get("matcher") == matcher
    # Always exit 0: uvx exits 2 without Python 3.12, and Codex blocks a tool call whose hook exits 2.
    assert hook["command"] == f'{uvx} "{release}" {run} || true'
    # Codex runs this one in PowerShell or cmd.exe; Windows PowerShell has no `||`.
    assert hook["commandWindows"] == f'cmd /c "{uvx} {release} {run} || exit 0"'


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


def _without_tool_loading(skill: str) -> str:
    skill, steps = re.subn(r"(?ms)^0\. \*\*Load the tools if needed\.\*\*.*?(?=^1\. )", "", skill)
    assert steps == 1
    return skill.replace("the ToolSearch tool", "the tool_search tool")


def test_skill_is_the_pinned_release_skill():
    tag = f"v{_manifest()['version']}"
    released = subprocess.run(["git", "show", f"{tag}:{PACKAGED_SKILL}"], cwd=ROOT, capture_output=True, check=False)
    if released.returncode != 0:
        if os.environ.get("CI"):
            pytest.fail(f"tag {tag} is missing; CI must fetch the tag the plugin pins")
        pytest.skip(f"tag {tag} isn't in this clone (git fetch origin tag {tag})")

    # The one difference is how to load deferred tools: Codex calls `tool_search`, not `ToolSearch`.
    skill = (PLUGIN / "skills" / "auryn" / "SKILL.md").read_text(encoding="utf-8")
    assert "ToolSearch" not in skill and "`tool_search`" in skill
    assert _without_tool_loading(skill) == _without_tool_loading(released.stdout.decode())


def test_marketplace_lists_the_plugin():
    marketplace = _json(ROOT / ".agents" / "plugins" / "marketplace.json")
    (entry,) = marketplace["plugins"]

    assert entry["name"] == _manifest()["name"]
    assert entry["source"]["source"] == "local"
    assert (ROOT / entry["source"]["path"]).resolve() == PLUGIN
    assert entry["policy"] == {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert f"codex plugin add {entry['name']}@{marketplace['name']}" in readme
