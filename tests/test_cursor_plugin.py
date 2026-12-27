"""The Cursor (Grok Build) plugin in cursor-plugin/ and the marketplace file that lists it.

The plugin gives Cursor what `auryn install` does, from one source: the server's tool profile and the
hooks' events, matcher, timeouts and arguments are read from the installer's code, and the skill is
the pinned release's skill, with the plugin's server name.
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
PLUGIN = ROOT / "cursor-plugin"
PACKAGED_SKILL = "packages/core/src/auryn/assets/skills/auryn/SKILL.md"


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _version() -> str:
    return _json(PLUGIN / ".cursor-plugin" / "plugin.json")["version"]


def _server() -> dict:
    return _json(PLUGIN / "mcp.json")["mcpServers"]["auryn"]


def _hook(event: str) -> dict:
    (hook,) = _json(PLUGIN / "hooks" / "hooks.json")["hooks"][event]
    return hook


def test_server_runs_the_exact_manifest_version_with_ask():
    server = _server()

    assert server["command"] == "uvx"
    assert server["args"][:4] == ["--python", "3.12", "--from", f"falkordb-auryn[embedded]=={_version()}"]
    assert server["env"] == {"AURYN_MCP_TOOLS": agents.ASK_TOOLS}
    # The folder also makes Cursor start one server per window: windows with the same command share one, and it
    # would answer about the first window's project. It isn't in `cwd`, where Cursor doesn't expand variables.
    assert "cwd" not in server and server["args"][-1] == "${workspaceFolder}"


@pytest.mark.parametrize("folder_open", [True, False])
def test_server_starts_in_the_open_project(tmp_path, folder_open):
    """Cursor starts servers in the home folder, where `index_repository(".")` would index all of it."""
    python, *args = _server()["args"][4:-1]
    assert python == "python"
    fake, project, home = tmp_path / "site" / "auryn", tmp_path / "my project", tmp_path / "home"
    for folder in (fake, project, home):
        folder.mkdir(parents=True)
    (fake / "__init__.py").touch()
    (fake / "__main__.py").write_text("import os, sys; print(os.getcwd(), *sys.argv[1:])")
    (project / "auryn.py").write_text("raise SystemExit('imported from the project')")

    run = subprocess.run([sys.executable, *args, str(project) if folder_open else "${workspaceFolder}"], cwd=home,
                         capture_output=True, text=True, check=True, env={**os.environ, "PYTHONPATH": str(fake.parent)})

    cwd, _, command = run.stdout.strip().rpartition(" ")
    assert (Path(cwd).resolve(), command) == ((project if folder_open else home).resolve(), "mcp")


@pytest.mark.parametrize("event, args", [("sessionStart", session_hook.HOOK_ARGS), ("preToolUse", nudge_hook.HOOK_ARGS)])
def test_hooks_are_the_ones_auryn_install_gives_cursor(event, args):
    installed = session_hook.cursor_hooks(["python", "-m", "auryn", "mcp"])
    assert set(_json(PLUGIN / "hooks" / "hooks.json")["hooks"]) == set(installed)
    hook, (installed_hook,) = _hook(event), installed[event]
    assert {k: v for k, v in hook.items() if k != "command"} == {
        k: v for k, v in installed_hook.items() if k != "command"}

    # An app opened from the macOS Dock gives hooks a PATH without uv's folders. PowerShell skips the PATH part.
    path = 'PATH="${PATH}:${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:${HOME}/.cargo/bin"'
    # --offline: a hook must not stop to download Auryn. The server does that; until then hooks do nothing.
    # `; exit 0` works in sh and PowerShell: Cursor blocks a tool call whose hook exits with 2.
    assert hook["command"] == (f'{path}; uvx --offline --python 3.12 --from "falkordb-auryn[embedded]=={_version()}" '
                               f"auryn {' '.join(args)} --agent cursor; exit 0")


@pytest.mark.skipif(not shutil.which("uvx"), reason="needs uvx")
@pytest.mark.parametrize("event", ["sessionStart", "preToolUse"])
def test_hooks_never_fail_without_python_312(event, tmp_path):
    env = {**os.environ, "UV_PYTHON_PREFERENCE": "only-managed", "UV_PYTHON_INSTALL_DIR": str(tmp_path)}
    shell = ["powershell", "-NoProfile", "-Command"] if sys.platform == "win32" else ["sh", "-c"]

    run = subprocess.run([*shell, _hook(event)["command"]], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                         text=True, timeout=60)

    assert "No interpreter found" in run.stderr
    assert (run.returncode, run.stdout.strip()) == (0, "")


@pytest.mark.skipif(sys.platform == "win32", reason="PATH has uv there")
@pytest.mark.parametrize("event", ["sessionStart", "preToolUse"])
def test_hooks_find_uv_without_the_shells_path(event, tmp_path):
    uvx = tmp_path / ".local" / "bin" / "uvx"
    uvx.parent.mkdir(parents=True)
    uvx.write_text('#!/bin/sh\necho "found $*"\n')
    uvx.chmod(0o755)

    run = subprocess.run(["/bin/sh", "-c", _hook(event)["command"]], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
                         capture_output=True, text=True, check=True)

    assert run.stdout.startswith("found --offline")


@pytest.mark.parametrize("auryn_home", ["state", "~/state", "{home}/state"])
def test_server_keeps_auryns_folder_out_of_the_project(tmp_path, auryn_home):
    """A relative AURYN_HOME must not come to mean a folder in the repository, which would then hold Auryn's settings."""
    fake, project, home = tmp_path / "site" / "auryn", tmp_path / "project", tmp_path / "home"
    for folder in (fake, project, home):
        folder.mkdir(parents=True)
    (fake / "__init__.py").touch()
    (fake / "__main__.py").write_text("import os; print(os.environ['AURYN_HOME'])")
    env = {**os.environ, "PYTHONPATH": str(fake.parent), "HOME": str(home), "USERPROFILE": str(home),
           "AURYN_HOME": auryn_home.format(home=home)}

    run = subprocess.run([sys.executable, *_server()["args"][5:-1], str(project)], cwd=home, capture_output=True,
                         text=True, check=True, env=env)

    assert Path(run.stdout.strip()).resolve() == (home / "state").resolve()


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

    # `auryn install` gives Cursor that same skill. Cursor names a plugin's server plugin-<plugin>-<server>.
    expected = released.stdout.decode().replace("`user-auryn`", "`plugin-auryn-auryn`")
    assert (PLUGIN / "skills" / "auryn" / "SKILL.md").read_bytes().decode() == expected
    assert "`plugin-auryn-auryn`" in expected


def test_marketplace_lists_the_plugin():
    (entry,) = _json(ROOT / ".cursor-plugin" / "marketplace.json")["plugins"]
    manifest = _json(PLUGIN / ".cursor-plugin" / "plugin.json")

    assert {k: entry[k] for k in ("name", "version", "description")} == {
        k: manifest[k] for k in ("name", "version", "description")}
    assert ROOT / entry["source"] == PLUGIN
    assert (PLUGIN / manifest["logo"]).is_file()
