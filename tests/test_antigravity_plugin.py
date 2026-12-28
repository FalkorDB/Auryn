"""The Google Antigravity Marketplace plugin in antigravity-plugin/."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "antigravity-plugin"
PIN = re.compile(r"^falkordb-auryn\[embedded\]==(?P<version>\d+\.\d+\.\d+)$")


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


def test_marketplace_manifest_has_required_metadata_and_assets():
    manifest = _json(PLUGIN / "plugin.json")

    assert manifest["$schema"] == "https://antigravity.google/schemas/v1/plugin.json"
    assert manifest["name"] == "auryn"
    assert manifest["displayName"] == "Auryn"
    assert manifest["author"]["name"] == "FalkorDB"
    assert 1 <= len(manifest["suggestedPrompts"]) <= 3
    assert (PLUGIN / manifest["logo"]).is_file()
    assert (PLUGIN / "README.md").is_file()


def test_marketplace_plugin_runs_the_exact_manifest_version():
    manifest = _json(PLUGIN / "plugin.json")
    server = _json(PLUGIN / "mcp_config.json")["mcpServers"]["auryn"]
    (package,) = [arg for arg in server["args"] if arg.startswith("falkordb-auryn")]
    match = PIN.match(package)

    assert server["command"] == "uvx"
    assert match
    assert manifest["version"] == match["version"]
    assert server["args"][-2:] == ["auryn", "mcp"]
    assert "env" not in server


def test_readme_pins_the_same_release_as_the_server():
    version = _json(PLUGIN / "plugin.json")["version"]
    pins = re.findall(r"falkordb-auryn\[embedded\]==([0-9.]+)", (PLUGIN / "README.md").read_text())

    assert pins and set(pins) == {version}


def test_plugin_skill_uses_antigravity_tool_names():
    skill = (PLUGIN / "skills" / "auryn" / "SKILL.md").read_text()

    assert skill.startswith("---\nname: auryn\n")
    assert "auryn_auryn_" in skill
    assert "ToolSearch" not in skill
