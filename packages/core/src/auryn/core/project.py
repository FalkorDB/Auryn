"""Which repo a command is operating on, and the graph name that repo maps to.

Default is one graph per repository/working directory. The repo root is taken from (in order)
an explicit path, then ``CLAUDE_PROJECT_DIR`` (the env var Claude Code sets on a spawned MCP
server -- the subprocess cwd is NOT guaranteed to be the project, so we rely on the env var),
then the current directory. The graph name is the directory's basename plus a short hash of its
absolute path, so two repos that share a basename don't collide into one graph. A caller can
always override with an explicit ``--graph-name`` (e.g. to ingest several repos into one graph).
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

_CLAUDE_PROJECT_DIR = "CLAUDE_PROJECT_DIR"


def resolve_project_root(path: str | None = None) -> Path:
    """The repo/working directory a command targets: explicit ``path`` if given, else
    ``CLAUDE_PROJECT_DIR`` (agent-spawned MCP server), else the cwd."""
    if path:
        return Path(path).expanduser().resolve()
    env = os.environ.get(_CLAUDE_PROJECT_DIR)
    if env:
        return Path(env).expanduser().resolve()
    return Path.cwd()


def _in_home() -> bool:
    try:
        return Path.cwd().samefile(Path.home())
    except (OSError, RuntimeError):  # no such folder, or no home to compare with
        return False


def enter_editor_workspace() -> None:
    """Move an MCP server Cursor started into the open project. Cursor starts servers in the user's
    home folder and names the open folders, joined by commas, in ``WORKSPACE_FOLDER_PATHS``. Without
    this, "the current repository" was the whole home folder. Any other server keeps its project: one
    started from Cursor's terminal by another agent may inherit the variable, and names or is in its own."""
    if os.environ.get(_CLAUDE_PROJECT_DIR) or not _in_home():
        return
    parts = (os.environ.get("WORKSPACE_FOLDER_PATHS") or "").split(",")
    for n in range(len(parts), 0, -1):  # the first folder's own name may hold a comma: longest match first
        folder = ",".join(parts[:n])
        if folder and os.path.isdir(folder):
            if home := os.environ.get("AURYN_HOME"):  # a relative one must not come to mean a folder in the repo
                os.environ["AURYN_HOME"] = os.path.abspath(os.path.expanduser(home))
            os.chdir(folder)
            os.environ[_CLAUDE_PROJECT_DIR] = folder
            return


def started_in_plugin_folder() -> bool:
    """Whether the client started this MCP server in its plugin's own folder, as Google Antigravity
    does (it names that folder in ``PLUGIN_ROOT``). The cwd then says nothing about the user's project,
    and one server may serve several: each call asks the client which folder is open (mcp/server.py)."""
    plugin = os.environ.get("PLUGIN_ROOT")
    if not plugin or os.environ.get(_CLAUDE_PROJECT_DIR):
        return False
    try:
        return Path.cwd().samefile(plugin)
    except OSError:
        return False


def _stable_name(base: str, seed: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]", "_", base) or "graph"
    return f"{base}-{hashlib.sha256(seed.encode()).hexdigest()[:8]}"


def default_graph_name(root: Path | None = None) -> str:
    """A stable, collision-resistant graph name for ``root`` (default: the resolved project
    root): the sanitized basename plus 8 hex of a hash of the absolute path. Deterministic, so
    the same repo always maps to the same graph across sessions and reboots. `AURYN_GRAPH`, when
    set, is the graph instead (a CI job pinned to its own graph)."""
    if os.environ.get("AURYN_GRAPH"):
        return os.environ["AURYN_GRAPH"]
    root = root or resolve_project_root()
    return _stable_name(root.name, str(root))


def pinned_graph() -> str | None:
    """`AURYN_GRAPH`: the one graph every command uses when it is set (a CI job's own graph, e.g. a
    pull request's), over a repository's registered graph too."""
    return os.environ.get("AURYN_GRAPH") or None


def repo_graph_name(reg, root: Path | None = None) -> str:
    """The graph a repository's commands use: `AURYN_GRAPH`, else its registered graph (`reg`, a
    RepoRegistration or None), else the default for its folder."""
    return pinned_graph() or (reg.graph_name if reg is not None and reg.graph_name else None) \
        or default_graph_name(root)


def graph_name_for_repo(uri: str) -> str:
    """A stable graph name for a git repo URI: its basename (minus ``.git``) plus a hash of the
    full URI, so two same-named repos from different hosts don't collide. `AURYN_GRAPH` wins."""
    if os.environ.get("AURYN_GRAPH"):
        return os.environ["AURYN_GRAPH"]
    base = uri.rstrip("/").split("/")[-1]
    if base.endswith(".git"):
        base = base[:-4]
    return _stable_name(base, uri)
