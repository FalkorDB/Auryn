"""The GitHub Copilot and VS Code plugin in copilot-plugin/ and the marketplace that lists it."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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
    assert server["env"] == {"AURYN_MCP_TOOLS": "ask"}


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


@pytest.mark.parametrize("event, matcher, name", [
    ("SessionStart", None, "session-start"), ("PreToolUse", "Grep|Glob|Bash|auryn-.*", "pre-tool-use")])
def test_hooks_run_the_exact_manifest_version(event, matcher, name):
    assert set(_json(PLUGIN / "com.github.copilot" / "hooks" / "hooks.json")["hooks"]) == {"SessionStart", "PreToolUse"}
    hook = _hook(event)

    # --offline: a hook must not stop to download Auryn. The server does that; until then hooks do nothing.
    uvx, run = "uvx --offline --python 3.12 --from", f"auryn hook {name} --agent copilot"
    release = f"falkordb-auryn[embedded]=={_version()}"
    assert hook.get("matcher") == matcher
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


def _without_tool_loading(skill: str) -> str:
    skill, steps = re.subn(r"(?ms)^0\. \*\*Load the tools if needed\.\*\*.*?(?=^1\. )", "", skill)
    assert steps == 1
    return skill.replace("the ToolSearch tool", "the tool_search_tool tool")


def test_skill_is_the_pinned_release_skill():
    tag = f"v{_version()}"
    released = subprocess.run(["git", "show", f"{tag}:{PACKAGED_SKILL}"], cwd=ROOT, capture_output=True, check=False)
    if released.returncode != 0:
        if os.environ.get("CI"):
            pytest.fail(f"tag {tag} is missing; CI must fetch the tag the plugin pins")
        pytest.skip(f"tag {tag} isn't in this clone (git fetch origin tag {tag})")

    # The one difference is how to load deferred tools: Copilot calls `tool_search_tool`, not `ToolSearch`.
    skill = (PLUGIN / "skills" / "auryn" / "SKILL.md").read_text(encoding="utf-8")
    assert "ToolSearch" not in skill and "`tool_search_tool`" in skill
    assert _without_tool_loading(skill) == _without_tool_loading(released.stdout.decode())


def test_marketplace_lists_the_plugin():
    marketplace = _json(ROOT / ".github" / "plugin" / "marketplace.json")
    (entry,) = marketplace["plugins"]
    manifest = _json(PLUGIN / "plugin.json")

    assert {k: entry[k] for k in ("name", "version", "description")} == {
        k: manifest[k] for k in ("name", "version", "description")}
    assert (ROOT / entry["source"]).resolve() == PLUGIN
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert f"copilot plugin install {entry['name']}@{marketplace['name']}" in readme
