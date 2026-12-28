"""Enable ``python -m auryn`` -- used to spawn the detached local FalkorDB daemon
(``python -m auryn serve``) with the exact interpreter/venv of the caller, regardless of
whether the ``auryn`` console script is on PATH. See core/server_manager.py.

Every such spawn passes ``-P``: with ``-m``, Python puts the working directory first on
sys.path, and Auryn's processes run in the user's repo (git hooks run from the work tree, agents
start the MCP server in the project folder). Without ``-P`` a repo with its own top-level
``pydantic/``, ``click.py`` or ``mcp/`` would be imported in place of Auryn's dependencies --
breaking Auryn, or running that repo's code."""

from auryn.cli import cli

if __name__ == "__main__":
    cli()
