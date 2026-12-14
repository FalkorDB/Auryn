"""Enable ``python -m auryn`` -- used to spawn the detached local FalkorDB daemon
(``python -m auryn serve``) with the exact interpreter/venv of the caller, regardless of
whether the ``auryn`` console script is on PATH. See core/server_manager.py.

Every such spawn passes ``-P``: with ``-m``, Python puts the working directory first on
sys.path, and Auryn's processes run in the user's repo (git hooks run from the work tree, agents
start the MCP server in the project folder). Without ``-P`` a repo with its own top-level
``pydantic/``, ``click.py`` or ``mcp/`` would be imported in place of Auryn's dependencies --
breaking Auryn, or running that repo's code.

``python -m auryn hook pre-tool-use`` goes straight to the hook, without the CLI. Claude Code
runs it before every Grep, Glob, Bash and auryn tool call, and most calls never reach the hook's
graph lookup. For those, importing the CLI (click, the redis client, the `auryn run` ingestors)
would cost several times the hook's own work. See core/nudge_hook.py."""

import sys

if __name__ == "__main__" and sys.argv[1:] == ["hook", "pre-tool-use"]:
    from auryn.core.nudge_hook import main

    raise SystemExit(main())

from auryn.cli import cli

if __name__ == "__main__":
    cli()
