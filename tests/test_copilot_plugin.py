"""The GitHub Copilot and VS Code plugin in copilot-plugin/ and the marketplace that lists it.

The plugin gives Copilot what `auryn install` does, from one source: the server's tool profile and the
hooks' events, matcher, timeouts and arguments are read from the installer's code, and the skill is
the pinned release's skill.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from auryn.core import agents, nudge_hook, session_hook

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "copilot-plugin"
SCHEMAS = "https://agent-plugins.org/schemas/1.0.0"
PACKAGED_SKILL = "packages/core/src/auryn/assets/skills/auryn/SKILL.md"


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _version() -> str:
    return _json(PLUGIN / "plugin.json")["version"]


def _server() -> dict:
    return _json(PLUGIN / "mcp.json")["mcpServers"]["auryn"]


def _hook(event: str) -> dict:
    (hook,) = _json(PLUGIN / "com.github.copilot" / "hooks" / "hooks.json")["hooks"][event]
    return hook


def test_manifests_are_agent_plugins():
    """Without these exact values Copilot reads the plugin as its older format, with other file names."""
    manifest = _json(PLUGIN / "plugin.json")

    assert manifest["$schema"] == f"{SCHEMAS}/plugin.schema.json"
    assert _json(PLUGIN / "mcp.json")["$schema"] == f"{SCHEMAS}/mcp.schema.json"
    # The format allows no other field, and awesome-copilot rejects a plugin that has one.
    assert manifest.keys() <= {"$schema", "name", "version", "description", "author", "homepage", "repository",
                               "license", "keywords", "extensions"}


def test_server_runs_the_exact_manifest_version_with_ask():
    server = _server()

    assert (server["type"], server["command"]) == ("stdio", "uvx")
    assert server["args"][:4] == ["--python", "3.12", "--from", f"falkordb-auryn[embedded]=={_version()}"]
    assert server["env"] == {"AURYN_MCP_TOOLS": agents.ASK_TOOLS}


def test_server_starts_in_the_users_project(tmp_path):
    """Copilot starts a plugin's server in the plugin's folder, where `index_repository(".")` would index the plugin."""
    python, *args = _server()["args"][4:]
    assert python == "python"
    fake, project = tmp_path / "site" / "auryn", tmp_path / "project"
    fake.mkdir(parents=True)
    project.mkdir()
    (fake / "__init__.py").touch()
    (fake / "__main__.py").write_text("import os, sys; print(os.getcwd(), *sys.argv[1:])")
    (project / "auryn.py").write_text("raise SystemExit('imported from the project')")

    run = subprocess.run([sys.executable, *args], cwd=PLUGIN, capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": str(fake.parent), "COPILOT_SESSION_CWD": str(project)})

    cwd, _, command = run.stdout.strip().rpartition(" ")
    assert (Path(cwd).resolve(), command) == (project.resolve(), "mcp")


@pytest.mark.parametrize("event, args", [
    (session_hook.HOOK_EVENT, session_hook.HOOK_ARGS), (nudge_hook.HOOK_EVENT, nudge_hook.HOOK_ARGS)])
def test_hooks_are_the_ones_auryn_install_gives_copilot(event, args):
    installed = session_hook.copilot_hooks(["python", "-m", "auryn", "mcp"])
    assert set(_json(PLUGIN / "com.github.copilot" / "hooks" / "hooks.json")["hooks"]) == set(installed)
    hook, (installed_hook,) = _hook(event), installed[event]
    commands = ("bash", "powershell")
    assert {k: v for k, v in hook.items() if k not in commands} == {
        k: v for k, v in installed_hook.items() if k not in commands}

    # --offline: a hook must not stop to download Auryn. The server does that; until then hooks do nothing.
    uvx, run = "uvx --offline --python 3.12 --from", " ".join(["auryn", *args, "--agent", "copilot"])
    release = f"falkordb-auryn[embedded]=={_version()}"
    # Always exit 0: Copilot denies a tool call whose hook fails.
    assert hook["bash"] == f'{uvx} "{release}" {run} || true'
    assert hook["powershell"] == f"try {{ & {uvx} '{release}' {run} }} catch {{ }}; exit 0"


@pytest.mark.skipif(not shutil.which("uvx"), reason="needs uvx")
@pytest.mark.parametrize("event", ["SessionStart", "PreToolUse"])
def test_hooks_never_fail_without_python_312(event, tmp_path):
    env = {**os.environ, "UV_PYTHON_PREFERENCE": "only-managed", "UV_PYTHON_INSTALL_DIR": str(tmp_path)}
    shell = ["powershell", "-NoProfile", "-Command"] if sys.platform == "win32" else ["sh", "-c"]
    line = _hook(event)["powershell" if sys.platform == "win32" else "bash"]

    run = subprocess.run([*shell, line], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    assert "No interpreter found" in run.stderr
    assert (run.returncode, run.stdout.strip()) == (0, "")


def test_readme_pins_the_same_release_as_the_server():
    pins = re.findall(r"falkordb-auryn\[embedded\]==([0-9.]+)", (PLUGIN / "README.md").read_text(encoding="utf-8"))

    assert pins and set(pins) == {_version()}


def test_skill_is_the_pinned_release_skill():
    tag = f"v{_version()}"
    released = subprocess.run(["git", "show", f"{tag}:{PACKAGED_SKILL}"], cwd=ROOT, capture_output=True, check=False)
    if released.returncode != 0:
        if os.environ.get("CI"):
            pytest.fail(f"tag {tag} is missing; CI must fetch the tag the plugin pins")
        pytest.skip(f"tag {tag} isn't in this clone (git fetch origin tag {tag})")

    # As it is: `auryn install` gives Copilot that same skill.
    assert (PLUGIN / "skills" / "auryn" / "SKILL.md").read_bytes() == released.stdout


def test_marketplace_lists_the_plugin():
    marketplace = _json(ROOT / ".github" / "plugin" / "marketplace.json")
    (entry,) = marketplace["plugins"]
    manifest = _json(PLUGIN / "plugin.json")

    assert {k: entry[k] for k in ("name", "version", "description")} == {
        k: manifest[k] for k in ("name", "version", "description")}
    assert (ROOT / entry["source"]).resolve() == PLUGIN
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert f"copilot plugin install {entry['name']}@{marketplace['name']}" in readme
