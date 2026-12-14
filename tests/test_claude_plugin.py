"""The Claude Code plugin in claude-plugin/ and the marketplace that lists it.

- The plugin's version and the falkordb-auryn version its server runs are the same release.
- The server is pinned to an exact version (the directory blocks an unpinned uvx launcher), and every
  `uvx` command the plugin's README gives runs that same falkordb-auryn version.
- The plugin's skill is the skill of that pinned release (git tag `v<version>`), file for file, so
  the skill only changes with a version bump, which is when users get it.
- The marketplace entry points at the plugin folder, by the same name.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "claude-plugin"
PIN = re.compile(r"^falkordb-auryn(?:\[[a-z,-]+\])?==(?P<version>\d+\.\d+\.\d+)$")
PACKAGED_SKILL = "packages/core/src/auryn/assets/skills/auryn"


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


def _server() -> dict:
    return _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]


def _pinned_version() -> str:
    args = _server()["args"]
    spec = args[args.index("--from") + 1]
    match = PIN.match(spec)
    assert match, f"the server must run an exact falkordb-auryn version, got {spec!r}"
    return match["version"]


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=False)


def test_plugin_version_is_the_pinned_release():
    assert _json(PLUGIN / ".claude-plugin" / "plugin.json")["version"] == _pinned_version()


def test_server_runs_the_auryn_mcp_command():
    server = _server()
    assert server["command"] == "uvx"
    assert server["args"][-2:] == ["auryn", "mcp"]


def _readme_uvx_commands() -> list[str]:
    """Every `uvx ...` command in the plugin README: inline code spans and lines of fenced blocks."""
    text = (PLUGIN / "README.md").read_text()
    commands = re.findall(r"`(uvx\s[^`]+)`", text)
    for block in re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.S):
        commands += [line.strip() for line in block.splitlines() if re.match(r"\s*uvx\s", line)]
    return commands


def test_readme_uvx_commands_run_the_pinned_release():
    commands = _readme_uvx_commands()
    assert commands, "the plugin README gives no uvx command to check"
    for command in commands:
        specs = re.findall(r"falkordb-auryn(?:\[[a-z,-]+\])?(?:==[\w.]+)?", command)
        assert specs, f"this uvx command doesn't run falkordb-auryn: {command!r}"
        for spec in specs:
            match = PIN.match(spec)
            assert match and match["version"] == _pinned_version(), (
                f"pin {spec!r} in claude-plugin/README.md to =={_pinned_version()}: {command!r}")


def test_plugin_skill_is_the_pinned_release_skill():
    tag = f"v{_pinned_version()}"
    if _git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}").returncode != 0:
        if os.environ.get("CI"):
            pytest.fail(f"tag {tag} is missing; CI must fetch the tag the plugin pins")
        pytest.skip(f"tag {tag} isn't in this clone (git fetch origin tag {tag})")
    listed = _git("ls-tree", "-r", "--name-only", tag, "--", f"{PACKAGED_SKILL}/")
    assert listed.returncode == 0, listed.stderr.decode()
    released = {name[len(PACKAGED_SKILL) + 1:]: name for name in listed.stdout.decode().splitlines()}
    plugin = PLUGIN / "skills" / "auryn"
    copied = sorted(p.relative_to(plugin).as_posix() for p in plugin.rglob("*") if p.is_file())
    assert copied == sorted(released), f"the plugin's skill files must be the {tag} skill's files"
    for relative, name in released.items():
        content = _git("show", f"{tag}:{name}")
        assert content.returncode == 0, content.stderr.decode()
        assert (plugin / relative).read_bytes() == content.stdout, (
            f"copy {name} from {tag} to claude-plugin/skills/auryn/{relative}")


def test_marketplace_lists_the_plugin():
    (entry,) = _json(ROOT / ".claude-plugin" / "marketplace.json")["plugins"]
    assert entry["name"] == _json(PLUGIN / ".claude-plugin" / "plugin.json")["name"]
    assert (ROOT / entry["source"]).resolve() == PLUGIN
