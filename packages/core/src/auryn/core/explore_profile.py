"""Whether this process runs under the `explore` MCP tool profile (AURYN_MCP_TOOLS=explore).

Under that profile the MCP server advertises `ask` alone and answers it with the code itself
(core/explore.py), and the session note, the nudges and the installed skill point at that one tool.
The hooks start on every tool call, so this module imports nothing beyond the standard library:
reading one environment variable must not load the graph stack.
"""

from __future__ import annotations

import os

TOOLS_ENV = "AURYN_MCP_TOOLS"
"""The environment variable naming the MCP tool profile (mcp/server.py, TOOL_PROFILES)."""

PROFILE = "explore"
"""The TOOLS_ENV value of the profile whose one tool, `ask`, answers with the code itself."""


def enabled() -> bool:
    """Whether TOOLS_ENV names the explore profile. The MCP server reads the same variable (mcp/server.py,
    profile_name), so set it where both the server and the hooks see it."""
    return (os.environ.get(TOOLS_ENV) or "").strip().lower() == PROFILE
