"""Start Auryn's MCP server for the Auryn Claude Code plugin.

Claude Code runs this file with `uv run --isolated` from the plugin folder (see .mcp.json).
Three things follow from that, and this file handles each before it starts the server:

- The server starts in the plugin folder. It moves to the user's project, which Claude Code
  passes in CLAUDE_PROJECT_DIR, so `index_repository(path=".")` indexes that project.
- uv deletes the Python environment it made for this run when the server exits. Auryn writes
  its own Python's path into a repository's git hooks, and starts its folder watcher and
  background workers with it; those outlive the server. So Auryn gets the Python of a lasting
  environment with the same locked packages, which `bin/auryn-python` keeps in the plugin's
  data folder (CLAUDE_PLUGIN_DATA), and VIRTUAL_ENV and PATH name that environment too.
- Every package comes from uv.lock, so Auryn installs nothing at runtime (AURYN_AUTO_INSTALL=0).
"""

import os
import stat
import subprocess
import sys
from pathlib import Path

launcher = Path(__file__).resolve().parent / "bin" / "auryn-python"
mode = launcher.stat().st_mode
if not mode & stat.S_IXUSR:  # an install that dropped the executable bit
    launcher.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

project = os.getenv("CLAUDE_PROJECT_DIR")
if project and os.path.isdir(project):
    os.chdir(project)

os.environ["AURYN_AUTO_INSTALL"] = "0"
lasting_python = subprocess.run(
    [str(launcher), "-c", "import sys; print(sys.executable)"],
    stdin=subprocess.DEVNULL, capture_output=True, text=True,
)
if lasting_python.returncode:
    sys.exit(lasting_python.stderr.strip() or "auryn-python failed")
sys.executable = lasting_python.stdout.strip()

# uv points VIRTUAL_ENV and the front of PATH at this run's environment, and the processes Auryn
# starts inherit both (Jedi, for one, runs the Python in VIRTUAL_ENV). Point them at the lasting one.
lasting = Path(sys.executable).parent.parent
temporary = os.getenv("VIRTUAL_ENV")
os.environ["VIRTUAL_ENV"] = str(lasting)
if temporary:
    os.environ["PATH"] = os.pathsep.join(
        str(lasting / "bin") if entry == str(Path(temporary) / "bin") else entry
        for entry in os.getenv("PATH", "").split(os.pathsep)
    )

from auryn.cli import cli  # noqa: E402 -- after the setup above

cli(["mcp"], prog_name="auryn")
