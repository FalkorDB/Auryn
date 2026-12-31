# Auryn plugin for Claude Code

Auryn indexes your repository into a codegraph and gives Claude Code tools that answer structural questions in a few calls: where a symbol is defined, who calls it, what it calls, what breaks if it changes, and how an endpoint runs end to end. Claude uses the graph instead of grepping and reading whole files.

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

- [uv](https://docs.astral.sh/uv/getting-started/installation/) on your `PATH` and an installed Python 3.12. The plugin starts the server with `uv run` and does not download Python.
- For the local backend, an Apple-silicon Mac running macOS 12 or later or Linux with glibc 2.34 or newer (Ubuntu 22.04+, Debian 12+, RHEL 9+).
- The locked plugin cannot start on Intel Macs, even with a remote backend: patched releases of its `cryptography` dependency no longer publish Intel macOS wheels, and the plugin cannot build from source. Use `auryn install --backend remote` instead; it registers Auryn with Claude Code without the plugin. The same remote setup is needed on native Windows and older Linux versions that cannot run the local backend (see the [main README](https://github.com/FalkorDB/Auryn#connect-your-agent)).

## Your Auryn settings

The plugin runs the same Auryn as `auryn install` and reads the same settings file, `~/.auryn/config.toml`. Where Auryn was never set up, that means the defaults: a local FalkorDB that ships with the plugin, a resync after each commit, and no GitHub metadata. If you set Auryn up earlier with `auryn install`, the plugin uses what you chose then, including a remote FalkorDB server and GitHub metadata collection if you picked them.

If you set Auryn up with `auryn install`, also remove what it added to Claude Code. Otherwise Claude Code loads two copies of the server, and Auryn's hooks point Claude at tool names the plugin doesn't use. First the server:

```bash
claude mcp remove -s user auryn
```

Then the skill. `auryn install` copied it to a folder and recorded that folder in `~/.auryn/config.toml`. This command removes it the way `auryn uninstall` does: it reads the recorded folder, deletes the skill's `SKILL.md` there and then the folder if that leaves it empty. It keeps any other file in the folder, and leaves the folder alone if it is a link to a folder of your own. If Auryn recorded no skill, it deletes nothing. If you edited that `SKILL.md`, back it up first; the plugin brings its own copy. For the commands below, use the `claude-plugin` directory from a checkout of the plugin source that includes its lockfile.

```bash
uv run --project /path/to/Auryn/claude-plugin --frozen --isolated \
  --no-dev --no-build --no-config --no-python-downloads python -P - <<'EOF'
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

- **On first start**, `uv run` installs Auryn and its dependencies from the committed `uv.lock` into an isolated environment. uv deletes that environment when the server exits, so on macOS and Linux the server copies it once to `~/.auryn/plugin-envs/` and runs from the copy. The plugin tells uv to use hard links (or copies across filesystems), not symlinks, so clearing uv's package cache doesn't break Git hooks or running watchers. Different locks get separate copies. Delete an older copy only when no Auryn process uses it and no Git hook in an indexed repository still points to its interpreter. If `/mcp` shows that the first startup timed out, run `uv run --project /path/to/Auryn/claude-plugin --frozen --isolated --no-dev --no-build --no-config --no-python-downloads auryn --help` to warm the cache, then reconnect from `/mcp`.
- **On first index**, the background embedder downloads a local embedding model (`jinaai/jina-embeddings-v2-base-code`) from Hugging Face, used by `search_code`. The lockfile already includes `fastembed` and `watchdog` (for the save resync trigger). The MCP server disables Auryn's on-demand Python package installation.
- **Code indexers already on your machine.** For more exact call links, indexing runs `scip-go`, `scip-typescript` and `rust-analyzer` if they are on your `PATH` (or, for `scip-go`, in Go's own bin folder). When one that the repository needs is missing, Claude is told to ask you whether to install it. Some of them work like a build:
  - `rust-analyzer` runs the crate's build scripts (`build.rs`) and procedural macros, and Cargo can download the crate's dependencies from crates.io.
  - `scip-go` can download the module's dependencies through your Go proxy (proxy.golang.org by default). Auryn also sets `GOTOOLCHAIN=auto` unless you set it yourself, so Go can download the toolchain the module asks for. `GOTOOLCHAIN=local` stops that.
  - `scip-java` runs your project's build and `scip-clang` runs Clang with your `compile_commands.json` flags, so Auryn runs them only if you point `AURYN_SCIP_JAVA` or `AURYN_SCIP_CLANG` at them. For Lean, `lake build` builds the project's code the same way, so it runs only if you point `AURYN_LEAN_LAKE` at a `lake` binary.
  - If you index C# code and the .NET SDK is installed, Auryn builds its bundled Roslyn extractor once with `dotnet publish`, which downloads `Microsoft.CodeAnalysis.CSharp` from NuGet, and keeps the build in `~/.auryn`.

  All of these run in the background "deep" pass. To index without them, ask Claude to index the repository with `deep="off"`. Resyncs after a commit or save don't run the deep pass.

  `deep="off"` does not make an untrusted repository safe to index. Auryn's background workers and resync hooks start Python with the repository as the working folder, so Python files in the repository can be loaded. Index only repositories you trust.
- **When you index a repository**, Auryn writes the graph to your FalkorDB backend. With the local backend it starts FalkorDB on 127.0.0.1 and keeps graphs and config in `~/.auryn`. The default `commit` trigger adds Git hooks, `save` starts a watcher, and `manual` sets up neither. The hooks and the watcher use the server's copy in `~/.auryn/plugin-envs/`, so a save watcher keeps resyncing after the Claude Code session ends. Git hooks switch to the new copy when the updated MCP server starts. A running watcher keeps its original interpreter; to switch it to the new copy, stop the watcher as described below, then run `index_repository` in a save-triggered repository.

  To remove one repository from Auryn, run `forget` from that repository. Pass the command to the plugin's `server.py` so it runs from the durable copy: when another registered worktree shares the repository's Git hooks, `forget` rewrites them for that worktree with its own interpreter.

  ```bash
  UV_LINK_MODE=hardlink uv run --project /path/to/Auryn/claude-plugin --frozen --isolated \
    --no-dev --no-build --no-config --no-python-downloads \
    /path/to/Auryn/claude-plugin/server.py forget .
  ```

  If you ran `forget` another way, for example with `auryn forget .`, reconnect the server from `/mcp`. On startup it re-points surviving hooks; check that the surviving repository's post-commit hook (in its Git hooks directory, which `core.hooksPath` can change) names a Python under `~/.auryn/plugin-envs/` before you commit.

  **`watch --stop` stops save-triggered resyncs for every repository**, not just the current one. Use it only when you want to stop or restart the shared watcher:

  ```bash
  UV_LINK_MODE=hardlink uv run --project /path/to/Auryn/claude-plugin --frozen --isolated \
    --no-dev --no-build --no-config --no-python-downloads \
    /path/to/Auryn/claude-plugin/server.py watch --stop
  ```

  Use the commands above rather than activating a copy in `~/.auryn/plugin-envs/`; those environments are internal and their activation scripts aren't relocated.

Parsing runs on your machine. With the local backend, your code and the graph stay on your machine; with a remote backend, the graph is stored on that FalkorDB server. If you turned on GitHub metadata collection, indexing also calls the GitHub API for the repository's public metadata. The `reachable_cves` tool, which the plugin shows only with `AURYN_MCP_TOOLS=all`, sends your dependencies' names and versions to the OSV vulnerability database (api.osv.dev). Auryn has no hosted service and sends no telemetry.

## Learn more

- [Auryn on GitHub](https://github.com/FalkorDB/Auryn): every tool, supported languages, CLI reference
- License: MIT
