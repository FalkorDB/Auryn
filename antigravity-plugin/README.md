# Auryn for Google Antigravity

Auryn indexes a repository into a FalkorDB code graph and gives Antigravity tools to locate
definitions, trace callers and dependencies, and assess change impact. The plugin runs Auryn
locally over MCP; it does not send source code to an Auryn-hosted service.

## Install

Install from a checkout of Auryn:

```bash
agy plugin install ./antigravity-plugin
```

After the plugin is accepted into the Marketplace, it will also be available from
**Customizations > Marketplace** or with:

```bash
agy plugin install auryn@antigravity-plugins-partners
```

The MCP server uses `uvx` to run the pinned Auryn release. Install [uv](https://docs.astral.sh/uv/)
and Python 3.12 or later first. The pinned embedded backend extra supports Apple-silicon macOS and
Linux with glibc 2.34 or newer. On first use, ask Antigravity a structural question or select a
suggested prompt; Auryn indexes the current repository when needed.

On native Windows, Intel macOS, or older Linux, configure a remote FalkorDB backend first, with
the same pinned release the plugin runs (`--no-agents` keeps it from registering a second server):

```bash
uvx --from 'falkordb-auryn[embedded]==1.15.11' auryn install --backend remote --no-agents
```

The default `commit` resync trigger installs Git hooks in an indexed repository so its graph stays
current. Choose the `manual` trigger if you do not want Auryn to add repository hooks. Index only
repositories you trust; optional deep indexing can run project build tools.

## If you already ran `auryn install`

`auryn install` may have registered a separate Antigravity MCP server. Before enabling this
plugin, remove only its `"auryn"` entry from `mcpServers` in
`~/.gemini/config/mcp_config.json`, keeping any other servers in that file. Otherwise both
registrations can expose the same Auryn tools.

## Example questions

- Where is `charge_card` defined, and who calls it?
- What does this endpoint call, and how does the request flow through the code?
- What could break if I change this function's signature?

See the [Auryn README](https://github.com/FalkorDB/Auryn) for supported languages, backends, and
configuration.
