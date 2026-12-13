# Auryn plugin for Claude Code

Auryn indexes your repository into a code graph and gives Claude Code tools that answer structural questions in a few calls: where a symbol is defined, who calls it, what it calls, what breaks if it changes, and how an endpoint runs end to end. Claude uses the graph instead of grepping and reading whole files.

The plugin contains two things:

- the `auryn` MCP server, with tools to index a repository and query its graph (the query tools issue only read-only graph queries), and
- the `auryn` skill, which tells Claude when to use the graph and how.

## Install

In Claude Code:

```text
/plugin marketplace add FalkorDB/Auryn#claude-plugin
/plugin install auryn@auryn
```

Then ask Claude a structural question, for example "What breaks if I change the signature of `charge_card`?". The first time, Claude indexes the repository (`index_repository`), which takes seconds for a small repo and a few minutes for a large one.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/) on your `PATH`. The plugin starts the server with `uv run`.
- Python 3.12 that uv can find. The plugin doesn't download Python; if you don't have 3.12, install it with `uv python install 3.12` (see uv's [Python guide](https://docs.astral.sh/uv/guides/install-python/)).
- For the local backend, an Apple-silicon Mac or Linux with glibc 2.34 or newer (Ubuntu 22.04+, Debian 12+, RHEL 9+). On native Windows, an Intel Mac or an older Linux, Auryn needs a remote FalkorDB, which you set up with `auryn install --backend remote`. That command also registers Auryn with Claude Code, so you don't need the plugin there (see the [Auryn README](https://github.com/FalkorDB/Auryn#connect-your-agent)).

## The plugin's Python

The plugin runs Auryn from the packages pinned in its `uv.lock`, in a Python environment it keeps in its data folder, `~/.claude/plugins/data/auryn-<marketplace>/` (under `$CLAUDE_CONFIG_DIR/plugins/data/` if you set `CLAUDE_CONFIG_DIR`). Claude Code keeps that folder when the plugin updates and deletes it when you uninstall the plugin; the git hooks Auryn installed then stop resyncing until you index the repository again. To run an Auryn command yourself, such as `auryn forget`, use that environment's Python once Claude Code has started the plugin:

```bash
auryn_python=$(ls -td ~/.claude/plugins/data/auryn-*/env-* | head -n 1)/bin/python
"$auryn_python" -m auryn --help
```

The commands below use `$auryn_python` from this step.

## Your Auryn settings

The plugin runs the same Auryn as `auryn install` and reads the same settings file, `~/.auryn/config.toml`. Where Auryn was never set up, that means the defaults: a local FalkorDB that ships with the plugin, a resync after each commit, and no GitHub metadata. If you set Auryn up earlier with `auryn install`, the plugin uses what you chose then, including a remote FalkorDB server and GitHub metadata collection if you picked them.

If you set Auryn up with `auryn install`, also remove what it added to Claude Code. Otherwise Claude Code loads two copies of the server, and Auryn's hooks point Claude at tool names the plugin doesn't use. First the server:

```bash
claude mcp remove -s user auryn
```

Then the skill. `auryn install` copied it to a folder and recorded that folder in `~/.auryn/config.toml`. This command removes it the way `auryn uninstall` does: it reads the recorded folder, deletes the skill's `SKILL.md` there and then the folder if that leaves it empty. It keeps any other file in the folder, and leaves the folder alone if it is a link to a folder of your own. If Auryn recorded no skill, it deletes nothing. If you edited that `SKILL.md`, back it up first; the plugin brings its own copy.

```bash
"$auryn_python" -P - <<'EOF'
from pathlib import Path
from auryn.core.agents import _remove_skill
from auryn.core.app_config import load_config
folders = [Path(a.skill_path) for a in load_config().agents if a.name == "claude-code" and a.skill_path]
for folder in folders:
    if folder.is_symlink():
        print(f"Kept {folder}: it links to a folder of your own")
    else:
        _remove_skill(folder)
        print(f"Removed Auryn's skill from {folder}")
if not folders:
    print("auryn install recorded no Claude Code skill: nothing to remove")
EOF
```

Then open `~/.claude/settings.json` (`$CLAUDE_CONFIG_DIR/settings.json` if you set `CLAUDE_CONFIG_DIR`) and delete Auryn's two hooks: the `SessionStart` and `PreToolUse` entries whose command runs `auryn hook session-start` or `auryn hook pre-tool-use`. Leave other hooks as they are.

The plugin doesn't add these hooks. With `auryn install`, the first one tells Claude at the start of a session that the repository has a graph, and the second nudges Claude once toward the graph on its first text search for a symbol. With the plugin, Claude has the skill, which tells it when to use the graph, but no reminder from these hooks.

This keeps your settings and Auryn's registrations with other agents. `auryn uninstall` would deregister every agent it set up, not only Claude Code.

## What it runs and downloads

- **On first start**, uv downloads the package files listed in the plugin's `uv.lock` from PyPI: `falkordb-auryn` 0.8.21 with its dependencies, plus `fastembed` and `watchdog`. uv checks each file against the hash in the lock and caches it. Each start then builds a fresh environment from the cache, which takes about a second. On a slow connection the first start can take longer than Claude Code's 30-second limit; if `/mcp` shows the server as failed, run `"$auryn_python" -c pass` once in a terminal to fill the cache, then reconnect the server from `/mcp` (Claude Code keeps skipping a server that failed until it reconnects).
- **Nothing else is installed.** Auryn can install optional Python packages the first time a feature needs one; the plugin turns that off (`AURYN_AUTO_INSTALL=0`), so every package it runs is one in `uv.lock`. The live-database drivers for the `oracle` and `sql` ingestors aren't in it, so those report a missing package instead.
- **On first index**, the background embedder downloads a local embedding model (`jinaai/jina-embeddings-v2-base-code`) from Hugging Face, used by `search_code`.
- **Code indexers already on your machine.** For more exact call links, indexing runs `scip-go`, `scip-typescript` and `rust-analyzer` if they are on your `PATH`. Some of them work like a build:
  - `rust-analyzer` runs the crate's build scripts (`build.rs`) and procedural macros, and Cargo can download the crate's dependencies from crates.io.
  - `scip-go` can download the module's dependencies through your Go proxy (proxy.golang.org by default). Auryn also sets `GOTOOLCHAIN=auto` unless you set it yourself, so Go can download the toolchain the module asks for. `GOTOOLCHAIN=local` stops that.
  - `scip-java` and `scip-clang` run your project's build, so Auryn runs them only if you point `AURYN_SCIP_JAVA` or `AURYN_SCIP_CLANG` at them.
  - If you index C# code and the .NET SDK is installed, Auryn builds its bundled Roslyn extractor once with `dotnet publish`, which downloads `Microsoft.CodeAnalysis.CSharp` from NuGet, and keeps the build in `~/.auryn`.

  All of these run in the background "deep" pass. To index without them, ask Claude to index the repository with `deep="off"`. Resyncs after a commit or save don't run the deep pass. Index only repositories you trust.
- **When you index a repository**, Auryn writes the graph to your FalkorDB backend. With the local backend it starts a FalkorDB server bound to 127.0.0.1 and keeps graphs and config in `~/.auryn`. With the default resync trigger (`commit`), it installs git hooks (`post-commit`, `post-checkout`, `post-merge`, `post-rewrite`) in that repository so the graph resyncs after each commit; the `save` trigger runs a folder watcher instead, and `manual` sets up nothing. The hooks and the watcher run Auryn through this plugin version's `bin/auryn-python`. After a plugin update, ask Claude to index each repository once more to point the hooks at the new version; with the `save` trigger, first stop the running watcher (`"$auryn_python" -m auryn watch --stop`) so the new index starts a new one. To remove a repository's graph and its hooks, run `"$auryn_python" -m auryn forget <path>`.

Parsing runs on your machine. With the local backend, your code and the graph stay on your machine; with a remote backend, the graph is stored on that FalkorDB server. If you turned on GitHub metadata collection, indexing also calls the GitHub API for the repository's public metadata. The `reachable_cves` tool, which the plugin shows only with `AURYN_MCP_TOOLS=all`, sends your dependencies' names and versions to the OSV vulnerability database (api.osv.dev). Auryn has no hosted service and sends no telemetry.

## Learn more

- [Auryn on GitHub](https://github.com/FalkorDB/Auryn): every tool, supported languages, CLI reference
- License: MIT
