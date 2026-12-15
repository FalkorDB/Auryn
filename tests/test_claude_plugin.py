"""The Claude Code plugin in claude-plugin/ and the marketplace that lists it.

- The plugin's version and the falkordb-auryn version its server runs are the same release.
- The server runs from a lockfile that pins Auryn and all of its dependencies.
- The plugin's skill is the skill of that pinned release (git tag `v<version>`), file for file, so
  the skill only changes with a version bump, which is when users get it.
- The marketplace entry points at the plugin folder, by the same name.
"""

import json
import os
import re
import subprocess
import tomllib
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
    project = tomllib.loads((PLUGIN / "pyproject.toml").read_text())["project"]
    (spec,) = (dep for dep in project["dependencies"] if dep.startswith("falkordb-auryn"))
    match = PIN.match(spec)
    assert match, f"the server must run an exact falkordb-auryn version, got {spec!r}"
    return match["version"]


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=False)


def test_plugin_version_is_the_pinned_release():
    assert _json(PLUGIN / ".claude-plugin" / "plugin.json")["version"] == _pinned_version()


def test_server_runs_the_locked_plugin_entry_point():
    server = _server()
    root = "${CLAUDE_PLUGIN_ROOT}"
    assert server["command"] == "uv"
    assert server["args"] == [
        "run",
        "--directory", root,
        "--project", root,
        "--frozen", "--isolated", "--no-dev", "--no-build", "--no-config", "--no-python-downloads",
        f"{root}/server.py",
    ]
    assert server["env"]["AURYN_AUTO_INSTALL"] == "0"
    assert (PLUGIN / "server.py").is_file()


def test_plugin_lock_contains_pypi_wheels_and_the_pinned_release():
    packages = tomllib.loads((PLUGIN / "uv.lock").read_text())["package"]
    (auryn,) = (package for package in packages if package["name"] == "falkordb-auryn")
    assert auryn["version"] == _pinned_version()
    for package in packages:
        if package["source"] == {"virtual": "."}:
            continue
        assert package["source"] == {"registry": "https://pypi.org/simple"}
        assert package["wheels"], f"{package['name']} has no locked wheel"
        for wheel in package["wheels"]:
            assert wheel["url"].startswith("https://files.pythonhosted.org/")
            assert wheel["hash"].startswith("sha256:")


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
