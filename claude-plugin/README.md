# Auryn plugin for Claude Code

Auryn indexes your repository into a code graph and gives Claude Code tools that answer structural questions in a few calls: where a symbol is defined, who calls it, what it calls, what breaks if it changes, and how an endpoint runs end to end. Claude uses the graph instead of grepping and reading whole files.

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
- For the local backend, an Apple-silicon Mac or Linux with glibc 2.34 or newer (Ubuntu 22.04+, Debian 12+, RHEL 9+). On native Windows, an Intel Mac or an older Linux, Auryn needs a remote FalkorDB, which you set up with `auryn install --backend remote`. That command also registers Auryn with Claude Code, so you don't need the plugin there (see the [main README](https://github.com/FalkorDB/Auryn#connect-your-agent)).

## Your Auryn settings

The plugin runs the same Auryn as `auryn install` and reads the same settings file, `~/.auryn/config.toml`. Where Auryn was never set up, that means the defaults: a local FalkorDB that ships with the plugin, a resync after each commit, and no GitHub metadata. If you set Auryn up earlier with `auryn install`, the plugin uses what you chose then, including a remote FalkorDB server and GitHub metadata collection if you picked them.

If you set Auryn up with `auryn install`, also remove what it added to Claude Code. Otherwise Claude Code loads two copies of the server, and Auryn's hooks point Claude at tool names the plugin doesn't use. First the server:

```bash
claude mcp remove -s user auryn
```

Then the skill. `auryn install` copied it to a folder and recorded that folder in `~/.auryn/config.toml`. This command removes it the way `auryn uninstall` does: it reads the recorded folder, deletes the skill's `SKILL.md` there and then the folder if that leaves it empty. It keeps any other file in the folder, and leaves the folder alone if it is a link to a folder of your own. If Auryn recorded no skill, it deletes nothing. If you edited that `SKILL.md`, back it up first; the plugin brings its own copy.

```bash
uvx --python 3.12 --from "falkordb-auryn[embedded]==0.8.21" python -P - <<'EOF'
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

- **On first start**, `uvx` downloads `falkordb-auryn` (pinned to the version in `.mcp.json`) and its dependencies from PyPI, plus Python 3.12 if you don't have it, and uv caches them. Later starts take a few seconds. On a slow connection the first start can take longer than Claude Code's 30-second limit; if `/mcp` shows the server as failed, run the command from `.mcp.json` once in a terminal, then reconnect it from `/mcp` (Claude Code keeps skipping a server that failed until it reconnects).
- **On first index**, Auryn installs `fastembed` from PyPI into the plugin's cached Python, and the background embedder downloads a local embedding model (`jinaai/jina-embeddings-v2-base-code`) from Hugging Face, used by `search_code`. Auryn installs optional Python packages like this the first time a feature needs one; the other one the plugin can need is `watchdog`, for the `save` resync trigger. To turn these installs off, set `AURYN_AUTO_INSTALL=0` in the environment you start Claude Code from; a feature whose package is missing then reports an error instead.
- **Code indexers already on your machine.** For more exact call links, indexing runs `scip-go`, `scip-typescript` and `rust-analyzer` if they are on your `PATH`. Some of them work like a build:
  - `rust-analyzer` runs the crate's build scripts (`build.rs`) and procedural macros, and Cargo can download the crate's dependencies from crates.io.
  - `scip-go` can download the module's dependencies through your Go proxy (proxy.golang.org by default). Auryn also sets `GOTOOLCHAIN=auto` unless you set it yourself, so Go can download the toolchain the module asks for. `GOTOOLCHAIN=local` stops that.
  - `scip-java` runs your project's build and `scip-clang` runs Clang with your `compile_commands.json` flags, so Auryn runs them only if you point `AURYN_SCIP_JAVA` or `AURYN_SCIP_CLANG` at them. For Lean, `lake build` builds the project's code the same way, so it runs only if you point `AURYN_LEAN_LAKE` at a `lake` binary.
  - If you index C# code and the .NET SDK is installed, Auryn builds its bundled Roslyn extractor once with `dotnet publish`, which downloads `Microsoft.CodeAnalysis.CSharp` from NuGet, and keeps the build in `~/.auryn`.

  All of these run in the background "deep" pass. To index without them, ask Claude to index the repository with `deep="off"`. Resyncs after a commit or save don't run the deep pass.

  `deep="off"` does not make an untrusted repository safe to index. Auryn's background workers and resync hooks start Python with the repository as the working folder, so Python files in the repository can be loaded. Index only repositories you trust.
- **When you index a repository**, Auryn writes the graph to your FalkorDB backend. With the local backend it starts a FalkorDB server bound to 127.0.0.1 and keeps graphs and config in `~/.auryn`. With the default resync trigger (`commit`), it installs git hooks (`post-commit`, `post-checkout`, `post-merge`, `post-rewrite`) in that repository so the graph resyncs after each commit; the `save` trigger runs a folder watcher instead, and `manual` sets up nothing. The hooks and the watcher call the Python that `uvx` cached for this plugin version. After a plugin update, or after `uv cache clean`, restart Claude Code (or reconnect the server from `/mcp`) so the server runs from the current cache, then ask Claude to index each repository once more to point the hooks at it. With the `save` trigger, first stop the running watcher (`uvx --python 3.12 --from "falkordb-auryn[embedded]==0.8.21" auryn watch --stop`) so the new index starts a new one. To remove a repository's graph and its hooks, run `uvx --python 3.12 --from "falkordb-auryn[embedded]==0.8.21" auryn forget <path>`.

Parsing runs on your machine. With the local backend, your code and the graph stay on your machine; with a remote backend, the graph is stored on that FalkorDB server. If you turned on GitHub metadata collection, indexing also calls the GitHub API for the repository's public metadata. The `reachable_cves` tool, which the plugin shows only with `AURYN_MCP_TOOLS=all`, sends your dependencies' names and versions to the OSV vulnerability database (api.osv.dev). Auryn has no hosted service and sends no telemetry.

## Learn more

- [Auryn on GitHub](https://github.com/FalkorDB/Auryn): every tool, supported languages, CLI reference
- License: MIT
