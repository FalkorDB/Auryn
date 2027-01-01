# Auryn plugin for Cursor (Grok Build)

Auryn indexes your repository into a code graph on your machine and gives Cursor tools to answer
structural questions: where a symbol is defined, who calls it, what it calls, and what a change to
it affects.

- the `auryn` MCP server, with the `ask` tool: one question in plain words returns the lines and code
- the `auryn` skill, which tells Cursor when and how to use it
- two hooks: a note at the start of a session (in a repository without a graph, it tells Cursor how to
  build one), and a hint when Cursor searches for something the graph has

## Install

The plugin isn't in the Cursor Marketplace yet. Copy it into Cursor's local plugins:

```bash
git clone --depth=1 https://github.com/FalkorDB/Auryn auryn-repo
mkdir -p ~/.cursor/plugins/local
cp -R auryn-repo/cursor-plugin ~/.cursor/plugins/local/auryn
```

Then run **Developer: Reload Window**, open a project folder and ask, for example, "Who calls
`charge_card`?". The first time, Cursor tells you it will index the repository, then does it.

On a Teams or Enterprise plan, an admin can import `https://github.com/FalkorDB/Auryn` as a team
marketplace instead.

If Cursor says a large repository takes too long to index, index it from a terminal in that folder:

```bash
uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn ingest dir .
```

To update the plugin, run `git pull` in `auryn-repo`, delete `~/.cursor/plugins/local/auryn`, copy the
folder again and reload the window.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/), with `uvx` on the `PATH` Cursor
  sees. `uvx` downloads the pinned Auryn release and its dependencies on first start, and Python
  3.12 if you don't have it.
- A network connection when the server starts, not only the first time: `uvx` checks PyPI again if its
  last check is more than about 10 minutes old, and without a network the server doesn't start.
- For the local database: an Apple-silicon Mac, or Linux with glibc 2.34 or newer.

Elsewhere (native Windows, Intel Macs, older Linux), set up a remote FalkorDB first.
`--no-agents` keeps this from registering a second server:

```bash
uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn install --backend remote --no-agents
```

On an Intel Mac, this command and the plugin itself may fail to install Auryn: current releases of its
`cryptography` dependency have no prebuilt Intel Mac package, so `uvx` has to build it from source,
which needs Rust and OpenSSL.

## If you already ran `auryn install`

Use either `auryn install` or this plugin for Cursor, not both: with both, Cursor starts two Auryn
servers and runs the hooks twice. To switch to the plugin, remove what
`auryn install` added:

- the server: the `auryn` entry in `~/.cursor/mcp.json`
- the hooks: the entries that run `auryn hook` in `~/.cursor/hooks.json`
- the skill: the `~/.agents/skills/auryn` folder. Codex and GitHub Copilot can use the same
  folder: if you use Auryn there too, keep it

Your settings in `~/.auryn` and your graphs are kept, and the plugin uses them.

`auryn install` sets up every agent it finds. If you run it again later, for example for Codex, it adds
these for Cursor again: remove them again.

## What it changes on your machine

- Graphs and settings go in `~/.auryn`. With the local database, your code and graph stay on your
  machine. Auryn has no hosted service.
- Indexing a repository adds Git hooks that refresh its graph after each commit. They run Auryn from
  uv's cache. If you clear that cache, they start working again the next time the plugin starts.
  To avoid them, choose manual refresh (below) before you index.
- Indexing a repository downloads Auryn's search model from Hugging Face in the background, about
  600 MB, the first time.
- Indexing can run code indexers and build tools already on your machine. Index only repositories
  you trust.

To refresh graphs only when you ask, put this in `~/.auryn/config.toml` (if the file already has a
`[resync]` section, change its `trigger`):

```toml
[resync]
trigger = "manual"
```

Repositories you index from now on get no Git hooks. Ones you already indexed keep theirs, but stop
refreshing on commit, unless you chose a trigger for that repository.

## Remove

Uninstall it in **Customize**, or delete `~/.cursor/plugins/local/auryn` if you copied it there.

This leaves your graphs, your settings and Auryn's Git hooks, which still run on each commit. To take
those out too, use one of these:

- **One repository:** `auryn forget` deletes its graph and saved settings, and takes Auryn's part out
  of its Git hooks:

  ```bash
  uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn forget path/to/repo
  ```

- **Everything:** `auryn uninstall` takes Auryn's part out of the Git hooks of every indexed
  repository, stops the local database, and removes Auryn from every agent `auryn install` set up, not
  only Cursor. It keeps your graphs and settings in `~/.auryn`; add `--purge` to delete them as well:

  ```bash
  uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn uninstall
  ```

See the [Auryn README](https://github.com/FalkorDB/Auryn) for languages, backends and settings.
