"""Enable ``python -m auryn`` -- used to spawn the detached local FalkorDB daemon
(``python -m auryn serve``) with the exact interpreter/venv of the caller, regardless of
whether the ``auryn`` console script is on PATH. See core/server_manager.py.

Every such spawn passes ``-P``: with ``-m``, Python puts the working directory first on
sys.path, and Auryn's processes run in the user's repo (git hooks run from the work tree, agents
start the MCP server in the project folder). Without ``-P`` a repo with its own top-level
``pydantic/``, ``click.py`` or ``mcp/`` would be imported in place of Auryn's dependencies --
breaking Auryn, or running that repo's code.

``python -m auryn hook pre-tool-use [--agent codex|copilot|cursor]`` goes straight to the hook,
without the CLI. Claude Code, Codex, Copilot and Cursor run it before every search, shell and
auryn tool call, and most calls never reach the hook's graph lookup. For those, importing the CLI (click, the redis client, the `auryn run` ingestors)
would cost several times the hook's own work. See core/nudge_hook.py."""

import sys

if __name__ == "__main__" and sys.argv[1:3] == ["hook", "pre-tool-use"]:
    from auryn.core.nudge_hook import AGENTS, main

    rest = sys.argv[3:]
    if not rest or (len(rest) == 2 and rest[0] == "--agent" and rest[1] in AGENTS):
        raise SystemExit(main(rest[1] if rest else None))

from auryn.cli import cli

if __name__ == "__main__":
    cli()
