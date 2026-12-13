"""Checks for the Auryn Claude Code plugin in plugin/.

Run: uv run --no-project --python 3.12 --with pytest pytest -q tests

- One Auryn version everywhere: plugin.json, pyproject.toml, uv.lock and the README.
- The packages come only from uv.lock, as the Claude plugin directory requires for Python: every
  locked package is a PyPI wheel, pyproject.toml has no [tool] or [build-system] table, and no
  other package file sits in the repository.
- .mcp.json starts server.py in the exact `uv run` form the directory requires.
- The skill is the skill of the pinned Auryn release (the skill and the server change together).
- The server starts from that command and indexes a git repository in CLAUDE_PROJECT_DIR. The git
  hook it installs runs Python from the lasting environment bin/auryn-python keeps, not from the
  server's temporary one, so a commit after the server exits still resyncs the graph.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugin"
LAUNCHER = PLUGIN / "bin" / "auryn-python"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
UV_RUN = ["run", "--directory", "${CLAUDE_PLUGIN_ROOT}", "--project", "${CLAUDE_PLUGIN_ROOT}", "--frozen",
          "--isolated", "--no-dev", "--no-build", "--no-config", "--no-python-downloads"]


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


def _pyproject() -> dict:
    return tomllib.loads((PLUGIN / "pyproject.toml").read_text())


def _lock() -> dict:
    return tomllib.loads((PLUGIN / "uv.lock").read_text())


def _auryn_pin() -> str:
    pins = [d for d in _pyproject()["project"]["dependencies"] if d.startswith("falkordb-auryn")]
    assert len(pins) == 1, pins
    match = re.fullmatch(r"falkordb-auryn\[embedded\]==(\d+\.\d+\.\d+)", pins[0])
    assert match, f"pin falkordb-auryn[embedded] to one exact version, not {pins[0]!r}"
    return match[1]


def test_one_version_everywhere():
    pin = _auryn_pin()
    assert _json(PLUGIN / ".claude-plugin" / "plugin.json")["version"] == pin
    assert _pyproject()["project"]["version"] == pin
    locked = {p["name"]: p["version"] for p in _lock()["package"]}
    assert locked["falkordb-auryn"] == pin, "run `uv lock` in plugin/"
    readme_versions = set(re.findall(r"`falkordb-auryn` ([\d.]+)", (PLUGIN / "README.md").read_text()))
    assert readme_versions == {pin}, f"plugin/README.md names {readme_versions}"


def test_lock_matches_pyproject():
    if not shutil.which("uv"):
        pytest.skip("uv is not on PATH")
    check = subprocess.run(["uv", "lock", "--check", "--offline"], cwd=PLUGIN, capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_every_locked_package_is_a_pypi_wheel():
    project = _pyproject()["project"]["name"]
    for package in _lock()["package"]:
        if package["name"] == project:
            continue
        assert package.get("source") == {"registry": "https://pypi.org/simple"}, package["name"]
        assert package.get("wheels"), f"{package['name']} has no wheel in uv.lock"


def test_pyproject_has_only_what_the_directory_allows():
    data = _pyproject()
    assert set(data) == {"project"}, "no [tool] or [build-system] table"
    assert "dynamic" not in data["project"]
    for dep in data["project"]["dependencies"]:
        assert not re.search(r"@|file:|://", dep), f"no URL or path dependency: {dep!r}"


def test_no_other_package_files_in_the_repository():
    allowed = {PLUGIN / "pyproject.toml", PLUGIN / "uv.lock"}
    names = {".python-version", "pyproject.toml", "uv.lock", "uv.toml", "requirements.txt", "setup.py", "setup.cfg",
             "Pipfile", "Pipfile.lock", "poetry.lock", "Dockerfile", "package.json", ".npmrc", "bunfig.toml"}
    tracked = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    found = [f for f in tracked if (Path(f).name in names or Path(f).name.startswith("requirements"))
             and REPO / f not in allowed]
    assert found == []
    assert not (PLUGIN / ".venv").exists()


def test_mcp_server_runs_server_py_in_the_required_form():
    server = _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]
    assert server["command"] == "uv"
    assert server["args"] == [*UV_RUN, "${CLAUDE_PLUGIN_ROOT}/server.py"]
    assert "env" not in server


def test_launcher_syncs_the_same_locked_packages():
    assert os.access(LAUNCHER, os.X_OK)
    text = " ".join(LAUNCHER.read_text().replace("\\\n", " ").split())
    assert ('"$uv" sync --quiet --directory "$root" --project "$root" --frozen --no-dev --no-build --no-config '
            '--no-python-downloads') in text
    assert 'exec "$env_dir/bin/python" "$@"' in text


def test_plugin_skill_is_the_pinned_release_skill():
    url = (f"https://raw.githubusercontent.com/FalkorDB/Auryn/v{_auryn_pin()}"
           "/packages/core/src/auryn/assets/skills/auryn/SKILL.md")
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            released = response.read()
    except OSError as error:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"can't fetch the release skill ({error})")
    files = sorted(p.relative_to(PLUGIN / "skills" / "auryn") for p in (PLUGIN / "skills" / "auryn").rglob("*")
                   if p.is_file())
    assert files == [Path("SKILL.md")]
    assert (PLUGIN / "skills" / "auryn" / "SKILL.md").read_bytes() == released


def test_marketplace_lists_the_plugin():
    plugins = _json(REPO / ".claude-plugin" / "marketplace.json")["plugins"]
    assert [(p["name"], p["source"]) for p in plugins] == [("auryn", "./plugin")]


class _Mcp:
    """A minimal MCP client over stdio (newline-delimited JSON-RPC)."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]):
        self.proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        self.next_id = 0

    def call(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(f"server exited: {self.proc.stderr.read()[-2000:]}")
            message = json.loads(line)
            if message.get("id") == self.next_id:
                assert "error" not in message, message["error"]
                return message["result"]

    def tool(self, name: str, arguments: dict) -> str:
        result = self.call("tools/call", {"name": name, "arguments": arguments})
        assert not result.get("isError"), result
        return "\n".join(c.get("text", "") for c in result["content"])

    def _send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def close(self) -> None:
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.proc.kill()


@pytest.fixture
def sandbox():
    """A throwaway Auryn home and git repository. A short path: FalkorDB's socket lives in the home."""
    root = Path(tempfile.mkdtemp(prefix="ap-", dir="/tmp" if os.path.isdir("/tmp") else None))
    project = root / "proj"
    (project / "shop").mkdir(parents=True)
    (project / "shop" / "billing.py").write_text(
        "def charge_card(amount):\n    return round(amount, 2)\n\n\n"
        "def checkout(cart):\n    return charge_card(sum(cart))\n")
    # Like a terminal: no virtual environment of the test runner's own (it may run under `uv run`).
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AURYN_", "CLAUDE_", "VIRTUAL_ENV", "UV_"))}
    env["PATH"] = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if "/.cache/uv/" not in p)
    env.update(AURYN_HOME=str(root / "home"), AURYN_EMBED="0", CLAUDE_PROJECT_DIR=str(project),
               CLAUDE_PLUGIN_DATA=str(root / "plugin-data"))
    for command in (["git", "init", "-q"], ["git", "add", "-A"], [*GIT, "commit", "-q", "-m", "init"]):
        subprocess.run(command, cwd=project, env=env, check=True)
    yield project, env
    subprocess.run([str(LAUNCHER), "-m", "auryn", "stop"], env=env, capture_output=True, timeout=120)
    # `auryn stop` stops the database; a background worker the resync started idles out on its own
    # after a minute. Stop what is left of this sandbox now.
    listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in listing.splitlines():
        if str(root) in line:
            try:
                os.kill(int(line.split()[0]), 15)
            except ProcessLookupError:
                pass
    shutil.rmtree(root, ignore_errors=True)


def _session(project: Path, env: dict[str, str]) -> _Mcp:
    """Start the server as Claude Code does: the .mcp.json command, in the project folder."""
    server = _json(PLUGIN / ".mcp.json")["mcpServers"]["auryn"]
    argv = [server["command"], *(a.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN)) for a in server["args"])]
    mcp = _Mcp(argv, cwd=project, env=env)
    mcp.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                            "clientInfo": {"name": "plugin-test", "version": "0"}})
    mcp._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return mcp


@pytest.mark.skipif(not shutil.which("uv") or not shutil.which("git"), reason="needs uv and git")
def test_server_indexes_the_project_and_a_later_commit_resyncs(sandbox):
    project, env = sandbox
    mcp = _session(project, env)
    try:
        tools = {t["name"] for t in mcp.call("tools/list")["tools"]}
        assert {"auryn_status", "index_repository", "locate"} <= tools
        indexed = json.loads(mcp.tool("index_repository", {"path": ".", "deep": "off"}))
        assert indexed["resync"]["hooks_installed"] is True, indexed["resync"]
        assert "shop/billing.py" in mcp.tool("locate", {"name": "charge_card"})
    finally:
        mcp.close()  # uv deletes the server's environment now

    hook = (project / ".git" / "hooks" / "post-commit").read_text()
    assert f"{env['CLAUDE_PLUGIN_DATA']}/env-" in hook, hook  # the lasting environment, not the server's

    billing = project / "shop" / "billing.py"
    billing.write_text(billing.read_text() + "\n\ndef refund_card(amount):\n    return -charge_card(amount)\n")
    subprocess.run([*GIT, "commit", "-q", "-am", "refund"], cwd=project, env=env, check=True)
    for _ in range(30):  # the hook resyncs in the background
        time.sleep(2)
        mcp = _session(project, env)
        try:
            found = mcp.tool("locate", {"name": "refund_card"})
        finally:
            mcp.close()
        if "shop/billing.py" in found:
            break
    assert "shop/billing.py" in found, found


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
def test_children_of_the_server_get_the_lasting_environment(tmp_path):
    """server.py's setup, run in the required `uv run` form, hands children the lasting environment."""
    probe = PLUGIN / "_probe_server_env.py"
    setup = (PLUGIN / "server.py").read_text().split("from auryn.cli import cli")[0]
    probe.write_text(setup + "import json\nprint(json.dumps({'exe': sys.executable, 'venv': os.environ['VIRTUAL_ENV'], "
                     "'path0': os.environ['PATH'].split(os.pathsep)[0], 'cwd': os.getcwd()}))\n")
    try:
        argv = ["uv", *(a.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN)) for a in UV_RUN), str(probe)]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AURYN_", "CLAUDE_", "VIRTUAL_ENV"))}
        env.update(AURYN_HOME=str(tmp_path / "home"), CLAUDE_PROJECT_DIR=str(tmp_path),
                   CLAUDE_PLUGIN_DATA=str(tmp_path / "plugin-data"))
        out = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300, check=True)
        seen = json.loads(out.stdout.strip().splitlines()[-1])
    finally:
        probe.unlink()
    lasting = str(tmp_path / "plugin-data" / "env-")
    assert seen["exe"].startswith(lasting) and seen["venv"].startswith(lasting) and seen["path0"].startswith(lasting), seen
    assert Path(seen["cwd"]).resolve() == tmp_path.resolve()
