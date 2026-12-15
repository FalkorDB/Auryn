"""The Claude Code plugin in claude-plugin/ and the marketplace that lists it.

- The plugin's version and the falkordb-auryn version its server runs are the same release.
- The server runs from a lockfile that pins Auryn and all of its dependencies.
- The plugin's skill is the skill of that pinned release (git tag `v<version>`), file for file, so
  the skill only changes with a version bump, which is when users get it.
- The marketplace entry points at the plugin folder, by the same name.
"""

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.tags import mac_platforms
from packaging.utils import parse_wheel_filename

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
    assert server["env"]["UV_LINK_MODE"] == "hardlink"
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


def test_locked_onnxruntime_supports_apple_silicon_macos_12():
    packages = tomllib.loads((PLUGIN / "uv.lock").read_text())["package"]
    # The lock also has a newer ONNX Runtime for non-macOS platforms.
    (runtime,) = (package for package in packages if package["name"] == "onnxruntime"
                  and "sys_platform == 'darwin'" in package["resolution-markers"])
    platforms = set(mac_platforms(version=(12, 0), arch="arm64"))
    assert any(
        tag.interpreter == "cp312" and tag.platform in platforms
        for wheel in runtime["wheels"]
        for tag in parse_wheel_filename(wheel["url"].rsplit("/", 1)[-1])[3]
    ), f"onnxruntime {runtime['version']} has no Python 3.12 wheel for Apple Silicon macOS 12"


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


def _plugin_server(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("auryn_plugin_server", PLUGIN / "server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    return server


@pytest.mark.skipif(os.name != "posix", reason="the plugin copies its environment on POSIX only")
@pytest.mark.parametrize("source_name", ["uv-isolated", "uv isolated"])
def test_server_environment_outlives_uv_isolated_environment(monkeypatch, tmp_path, source_name):
    # uv deletes its --isolated environment when the server exits, but the save watcher and the
    # resyncs it starts run `sys.executable` later, so the server must run from a durable copy.
    source = tmp_path / source_name
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", source], check=True)
    script = source / "bin" / "tool"
    python = str(source / "bin" / "python")
    shebang = (f"#!/bin/sh\n'''exec' {shlex.quote(python)} \"$0\" \"$@\"\n' '''\n"
               if " " in python else f"#!{python}\n")
    script_text = shebang + "import sys\nprint(sys.prefix)\n"
    script.write_text(script_text)
    script.chmod(0o755)
    server = _plugin_server(monkeypatch, tmp_path)
    home = tmp_path / "auryn's \\user $home"
    monkeypatch.setenv("AURYN_HOME", str(home))
    monkeypatch.setattr(sys, "prefix", str(source))

    durable = server.durable_env()

    assert durable.parent == home / "plugin-envs"
    assert script.read_text() == script_text
    assert (durable / "bin" / "activate").read_bytes() == (source / "bin" / "activate").read_bytes()
    assert server.durable_env() == durable
    assert [p.name for p in durable.parent.iterdir()] == [durable.name]
    shutil.rmtree(source)
    ran = subprocess.run([durable / "bin" / "python", "-c", "import sys; print(sys.prefix)"],
                         capture_output=True, text=True, check=True)
    assert ran.stdout.strip() == str(durable)
    ran = subprocess.run([durable / "bin" / "tool"], capture_output=True, text=True, check=True)
    assert ran.stdout.strip() == str(durable)
    monkeypatch.setattr(sys, "prefix", str(durable))
    assert server.durable_env() is None


@pytest.mark.skipif(os.name != "posix", reason="the plugin copies its environment on POSIX only")
@pytest.mark.parametrize("legacy_layout", [b"", b"hardlink-v1\0", b"hardlink-v2\0"])
def test_server_does_not_reuse_legacy_environment(monkeypatch, tmp_path, legacy_layout):
    source = tmp_path / "uv-isolated"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", source], check=True)
    cfg = (source / "pyvenv.cfg").read_bytes()
    legacy_key = hashlib.sha256(legacy_layout + (PLUGIN / "uv.lock").read_bytes() + cfg).hexdigest()[:16]
    legacy = tmp_path / "home" / "plugin-envs" / legacy_key
    legacy.mkdir(parents=True)
    (legacy / "pyvenv.cfg").write_bytes(cfg)
    server = _plugin_server(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "prefix", str(source))

    durable = server.durable_env()

    assert durable != legacy
    assert legacy.is_dir()  # A running session may still be using the old path.
    subprocess.run([durable / "bin" / "python", "-c", "import sys"], check=True)


def test_server_fails_before_starting_with_a_temporary_interpreter(monkeypatch, tmp_path):
    server = _plugin_server(monkeypatch, tmp_path)

    def failed_copy():
        raise OSError("no space left")

    monkeypatch.setattr(server, "durable_env", failed_copy)
    with pytest.raises(SystemExit, match="durable Python environment: no space left"):
        server.main()


@pytest.mark.parametrize("args", [[], ["forget", "."]])
def test_server_restarts_from_durable_environment(monkeypatch, tmp_path, args):
    server = _plugin_server(monkeypatch, tmp_path)
    durable = tmp_path / "durable"
    old_bin = str(Path(sys.prefix) / "bin")
    monkeypatch.setenv("PATH", os.pathsep.join([old_bin, "/usr/bin"]))
    monkeypatch.setattr(server, "durable_env", lambda: durable)
    monkeypatch.setattr(sys, "argv", [str(PLUGIN / "server.py"), *args])
    execs = []

    def fake_execv(path, argv):
        execs.append((path, argv))
        raise SystemExit

    monkeypatch.setattr(os, "execv", fake_execv)
    with pytest.raises(SystemExit):
        server.main()

    python = str(durable / "bin" / "python")
    assert execs == [(python, [python, str(PLUGIN / "server.py"), *args])]
    assert os.environ["PATH"] == os.pathsep.join([str(durable / "bin"), "/usr/bin"])
    assert os.environ["VIRTUAL_ENV"] == str(durable)


@pytest.mark.parametrize(("argv", "expected", "in_project"), [
    ([], ["mcp"], True),
    (["forget", "."], ["forget", "."], False),
])
def test_server_runs_cli_from_durable_environment(monkeypatch, tmp_path, argv, expected, in_project):
    # `forget` rewrites a sibling worktree's shared hooks with sys.executable, so the documented
    # CLI commands must run from the durable copy, not uv's temporary environment.
    server = _plugin_server(monkeypatch, tmp_path)
    project, cwd = tmp_path / "project", tmp_path / "repo"
    project.mkdir()
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.setattr(sys, "argv", [str(PLUGIN / "server.py"), *argv])
    monkeypatch.setattr(server, "durable_env", lambda: None)
    import auryn.cli

    calls = []
    monkeypatch.setattr(auryn.cli, "cli", lambda args, prog_name: calls.append((args, prog_name, Path.cwd())))
    server.main()

    assert calls == [(expected, "auryn", project if in_project else cwd)]
