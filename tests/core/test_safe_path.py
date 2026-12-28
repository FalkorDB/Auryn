"""Auryn's background processes -- the MCP server, git-hook syncs, the watcher and the daemons -- are
started as ``python -P -m auryn ...``. They run in the user's repo, and without ``-P`` that repo's
top-level modules would be imported in place of Auryn's dependencies (see auryn/__main__.py)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from auryn.core.install import default_server_command

PACKAGES = Path(__file__).resolve().parents[2] / "packages"


def test_mcp_command_does_not_import_modules_from_the_project_folder(tmp_path):
    """Regression: an agent starting the MCP server in a repo with its own top-level ``click.py``
    (or ``pydantic/``) used to import that file instead of the real package, and the server died."""
    (tmp_path / "click.py").write_text("raise SystemExit(7)\n")
    cmd = default_server_command()
    assert cmd[1] == "-P"

    # Run the registered command itself (`... -m auryn mcp --help`), not just `-m auryn`; the control
    # differs ONLY by the missing -P, so it must not inherit safe-path mode from a hardened shell.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    started = subprocess.run([*cmd, "--help"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    unsafe = subprocess.run([c for c in cmd if c != "-P"] + ["--help"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=120)

    assert started.returncode == 0, started.stderr
    assert unsafe.returncode == 7  # the shadowing is real: the same start without -P runs click.py


def test_every_python_m_spawn_passes_safe_path():
    """Every ``sys.executable, "-m", ...`` in the packages -- ``-m auryn`` and ``-m pip`` alike."""
    unsafe = [f"{path.relative_to(PACKAGES)}:{n}"
              for path in PACKAGES.glob("*/src/**/*.py")
              for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
              if re.search(r'sys\.executable,\s*"-m"', line)]
    assert unsafe == []


def test_hook_command_passes_safe_path_without_a_server_command():
    from auryn.core.session_hook import _is_our_command, hook_command

    cmd = hook_command([])
    assert cmd[1:4] == ["-P", "-m", "auryn"]
    assert _is_our_command(" ".join(cmd))  # reinstall and uninstall still find it
