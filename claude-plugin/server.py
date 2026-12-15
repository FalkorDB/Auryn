"""Start the locked Auryn MCP server in Claude Code's project directory."""

import os

from auryn.cli import cli


if __name__ == "__main__":
    # uv starts in the plugin directory. Auryn resolves relative tool paths against cwd.
    if project_dir := os.environ.get("CLAUDE_PROJECT_DIR"):
        os.chdir(project_dir)
    cli(["mcp"], prog_name="auryn")
