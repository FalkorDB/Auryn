# Auryn plugin for Claude Code

The `claude-plugin` branch of [Auryn](https://github.com/FalkorDB/Auryn) holds the version of the Claude Code plugin that is submitted to the Claude plugin directory. The plugin is in [`plugin/`](plugin/); its [README](plugin/README.md) says what it does, how to install it, and what it runs and downloads.

```text
/plugin marketplace add FalkorDB/Auryn#claude-plugin
/plugin install auryn@auryn
```

## Why a separate branch

The Claude plugin directory reads the plugin folder and some files above it. Auryn's `main` branch is a uv workspace, and the directory refuses a plugin there because the root `pyproject.toml` has `[tool.uv.sources]`. This branch shares no history with `main` and has no package files outside `plugin/`. In the developer portal, set the branch to `claude-plugin` and the plugin path to `plugin`.

The plugin on `main` (`claude-plugin/`, installed with `/plugin marketplace add FalkorDB/Auryn`) starts Auryn with `uvx`, which the directory doesn't accept. Both install as `auryn@auryn`, so add only one of the two marketplaces.

## How the plugin pins Auryn

The directory accepts a Python MCP server only when it runs from a lockfile, not from a PyPI version alone: files can be added to a PyPI release after it is published. So:

- `plugin/pyproject.toml` names `falkordb-auryn[embedded]` at one version, plus `fastembed` and `watchdog`, which Auryn would otherwise install at runtime.
- `plugin/uv.lock` pins every package to a PyPI wheel and its hash.
- `plugin/.mcp.json` starts `plugin/server.py` with `uv run --frozen --isolated`, in the form the directory requires.
- `plugin/server.py` moves to the user's project, turns off Auryn's runtime installs, and gives Auryn the Python that `plugin/bin/auryn-python` keeps in the plugin's data folder (`CLAUDE_PLUGIN_DATA`), so git hooks and background workers keep working after the server exits. Its docstring explains why.
- `plugin/skills/auryn/SKILL.md` is the skill from the same Auryn release, byte for byte.

## Release a new version

After an Auryn release `X.Y.Z` is on PyPI:

1. Set `X.Y.Z` in `plugin/.claude-plugin/plugin.json` (`version`), in `plugin/pyproject.toml` (`version` and the `falkordb-auryn` pin) and where `plugin/README.md` names the `falkordb-auryn` version.
2. Run `uv lock` in `plugin/`.
3. Copy the skill from the release tag: `curl -fsSL https://raw.githubusercontent.com/FalkorDB/Auryn/vX.Y.Z/packages/core/src/auryn/assets/skills/auryn/SKILL.md -o plugin/skills/auryn/SKILL.md`
4. Run the tests and `claude plugin validate --strict plugin`.

## Tests

```bash
uv run --no-project --python 3.12 --with pytest pytest -q tests
```

They check that the versions agree, that the lock has only PyPI wheels, that `.mcp.json` has the form the directory requires, that the skill matches the release tag, and that the server starts and answers over MCP.

## License

MIT
