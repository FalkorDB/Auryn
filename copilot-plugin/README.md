# Auryn plugin for GitHub Copilot and VS Code

Auryn indexes your repository into a code graph on your machine and gives Copilot tools to answer
structural questions: where a symbol is defined, who calls it, what it calls, and what a change to
it affects.

It gives Copilot the same as `auryn install` does:

- the `auryn` MCP server, with the `ask` tool: one question in plain words returns the lines and code
- the `auryn` skill, which tells Copilot when and how to use it
- two hooks: a note at the start of a session (in a repository without a graph, it tells Copilot how to
  build one), and a hint when Copilot searches for something the graph has

## Install

With the [Copilot CLI](https://docs.github.com/en/copilot/concepts/agents/copilot-cli):

```bash
copilot plugin marketplace add FalkorDB/Auryn
copilot plugin install auryn@auryn
```

VS Code's Copilot sessions pick up plugins the CLI installed. Without the CLI, open the Agent
Customizations editor in VS Code, choose **Browse > Configure Marketplaces > Add Marketplace**, add
`FalkorDB/Auryn` and install `auryn` from it.

Then start a new session and ask, for example, "Who calls `charge_card`?". The first time, Copilot asks
for your approval to index the repository.

If Copilot says a large repository takes too long to index, index it from a terminal in that folder:

```bash
uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn ingest dir .
```

## Update

Copilot doesn't update plugins from a marketplace you added yourself. To get a new version:

```bash
copilot plugin update auryn@auryn
```

## Requirements

- Copilot CLI 1.0.106 or newer, if you use the CLI. Older versions don't tell the server which project
  is open.
- [uv](https://docs.astral.sh/uv/getting-started/installation/), with `uvx` on the `PATH` Copilot
  sees. `uvx` downloads the pinned Auryn release and its dependencies on first start, and Python
  3.12 if you don't have it.
- A network connection when a session starts, not only the first time: `uvx` checks PyPI again if its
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

Use either `auryn install` or this plugin for Copilot, not both: with both, the hooks run twice. To
switch to the plugin, remove what `auryn install` added:

- the server: `copilot mcp remove auryn`, and in VS Code the `auryn` entry in **MCP: Open User
  Configuration**, which VS Code would use instead of the plugin's
- the hooks: the file `~/.copilot/hooks/auryn.json`
- the skill: the `~/.agents/skills/auryn` folder. Codex and Cursor use the same folder: if you use
  Auryn there too, keep it. Copilot loads only one of the two copies

With `COPILOT_HOME` set, the hooks and the skill are in that folder instead. Your settings in
`~/.auryn` and your graphs are kept, and the plugin uses them.

`auryn install` sets up every agent it finds. If you run it again later, for example for Codex, it adds
these for Copilot again: remove them again.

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

```bash
copilot plugin uninstall auryn@auryn
copilot plugin marketplace remove auryn
```

This leaves your graphs, your settings and Auryn's Git hooks, which still run on each commit. To take
those out too, use one of these:

- **One repository:** `auryn forget` deletes its graph and saved settings, and takes Auryn's part out
  of its Git hooks:

  ```bash
  uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn forget path/to/repo
  ```

- **Everything:** `auryn uninstall` takes Auryn's part out of the Git hooks of every indexed
  repository, stops the local database, and removes Auryn from every agent `auryn install` set up, not
  only Copilot. It keeps your graphs and settings in `~/.auryn`; add `--purge` to delete them as well:

  ```bash
  uvx --python 3.12 --from "falkordb-auryn[embedded]==1.15.11" auryn uninstall
  ```

See the [Auryn README](https://github.com/FalkorDB/Auryn) for languages, backends and settings.
