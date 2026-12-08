# Auryn plugin for Claude Code

Auryn indexes your repository into a code graph and gives Claude Code tools that answer structural questions in one call: where a symbol is defined, who calls it, what it calls, what breaks if it changes, and how an endpoint runs end to end. Claude uses the graph instead of grepping and reading whole files.

The plugin contains two things:

- the `auryn` MCP server, with tools to index a repository and query its graph (the query tools issue only read-only graph queries), and
- the `auryn` skill, which tells Claude when to use the graph and how.

## Install

In Claude Code:

```text
/plugin marketplace add FalkorDB/Auryn
/plugin install auryn@auryn
```

Then ask Claude a structural question, for example "What breaks if I change the signature of `charge_card`?". The first time, Claude indexes the repository (`index_repository`), which takes seconds for a small repo and a few minutes for a large one.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/) on your `PATH`. The plugin starts the server with `uvx`.
- For the local backend, an Apple-silicon Mac or Linux with glibc 2.34 or newer (Ubuntu 22.04+, Debian 12+, RHEL 9+). On native Windows, an Intel Mac or an older Linux, use `auryn install --backend remote` instead of the plugin (see the [main README](https://github.com/FalkorDB/Auryn#connect-your-agent)).

## Your Auryn settings

The plugin runs the same Auryn as `auryn install` and reads the same settings file, `~/.auryn/config.toml`. Where Auryn was never set up, that means the defaults: a local FalkorDB that ships with the plugin, a resync after each commit, and no GitHub metadata. If you set Auryn up earlier with `auryn install`, the plugin uses what you chose then, including a remote FalkorDB server and GitHub metadata collection if you picked them.

If you set Auryn up with `auryn install`, also remove its Claude Code registration, or Claude Code will load two copies of the server:

```bash
claude mcp remove -s user auryn
rm -rf ~/.claude/skills/auryn
```

This keeps your settings and Auryn's registrations with other agents. `auryn uninstall` would deregister every agent it set up, not only Claude Code.

## What it runs and downloads

- **On first start**, `uvx` downloads `falkordb-auryn` (pinned to the version in `.mcp.json`) and its dependencies from PyPI, plus Python 3.12 if you don't have it, and uv caches them. Later starts take a few seconds. On a slow connection the first start can take longer than Claude Code's 30-second limit; if `/mcp` shows the server as failed, run the command from `.mcp.json` once in a terminal, then reconnect it from `/mcp` (Claude Code keeps skipping a server that failed until it reconnects).
- **On first index**, Auryn installs `fastembed` from PyPI into the plugin's cached Python, and the background embedder downloads a local embedding model (`jinaai/jina-embeddings-v2-base-code`) from Hugging Face, used by `search_code`. Auryn installs optional Python packages like this the first time a feature needs one; the other one the plugin can need is `watchdog`, for the `save` resync trigger. To turn these installs off, set `AURYN_AUTO_INSTALL=0` in the environment you start Claude Code from; a feature whose package is missing then reports an error instead.
- **Code indexers already on your machine.** For more exact call links, indexing runs `scip-go`, `scip-typescript` and `rust-analyzer` if they are on your `PATH`. It runs `scip-java` and `scip-clang`, which run your project's build, only if you point `AURYN_SCIP_JAVA` or `AURYN_SCIP_CLANG` at them. If you index C# code and the .NET SDK is installed, Auryn builds its bundled Roslyn extractor once with `dotnet publish`, which downloads `Microsoft.CodeAnalysis.CSharp` from NuGet, and keeps the build in `~/.auryn`.
- **When you index a repository**, Auryn writes the graph to your FalkorDB backend. With the local backend it starts a FalkorDB server bound to 127.0.0.1 and keeps graphs and config in `~/.auryn`. With the default resync trigger (`commit`), it installs git hooks (`post-commit`, `post-checkout`, `post-merge`, `post-rewrite`) in that repository so the graph resyncs after each commit; the `save` trigger runs a folder watcher instead, and `manual` sets up nothing. The hooks call the Python that `uvx` cached for this plugin version, so after a plugin update ask Claude to index each repository once more to point them at the new version. To remove a repository's graph and its hooks, run `uvx --python 3.12 --from "falkordb-auryn[embedded]" auryn forget <path>`.

Parsing runs on your machine. With the local backend, your code and the graph stay on your machine; with a remote backend, the graph is stored on that FalkorDB server. If you turned on GitHub metadata collection, indexing also calls the GitHub API for the repository's public metadata. The `reachable_cves` tool, which the plugin shows only with `AURYN_MCP_TOOLS=all`, sends your dependencies' names and versions to the OSV vulnerability database (api.osv.dev). Auryn has no hosted service and sends no telemetry.

## Learn more

- [Auryn on GitHub](https://github.com/FalkorDB/Auryn): every tool, supported languages, CLI reference
- License: MIT
