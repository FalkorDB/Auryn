"""Claude Code SessionStart hook: tell a new session that this repo has a code graph, or how to build it.

`auryn install` registers `python -m auryn hook session-start` as a user-level SessionStart hook
in ~/.claude/settings.json. Claude Code runs it at the start of every session and adds whatever
it prints to the session's context. It prints a short note naming the `locate`/`related`/
`get_entities` tools ONLY when the session's repository has a graph. In a repository of code that has
none it asks the agent to build it, on the first question the graph would answer (ADR 0001: the agent
ingests a repo itself; see build_note). Anywhere else it prints nothing.

Why a hook rather than ~/AGENTS.md: Claude Code reads ~/AGENTS.md only in repos without their own
CLAUDE.md, so in most real repos the guidance never arrived (0% adoption in the UX benchmark),
while in un-indexed repos it told the agent to query a graph that wasn't there. The hook fires
everywhere and says what is true of the repo.

The repo is resolved by git: the worktree's top level, then the main checkout (the parent of the
git *common* dir), so a linked worktree finds the graph its main checkout was indexed into. A
graph "exists" when ~/.auryn/config.toml has a registration for one of those directories (every
ingest writes one). A session opened in a plain folder above several repos that were ingested
into one shared graph (`--graph-name`) gets that graph: a multi-repo workspace, where the agent
starts above the repos. This never contacts FalkorDB, so it stays fast, and it never fails: any
error means "print nothing", exit 0.

Codex runs the same hook from ~/.codex/hooks.json, as `hook session-start --agent codex`: its event
has the same fields, and it adds the `additionalContext` of the printed JSON to the session.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HOOK_EVENT = "SessionStart"
HOOK_ARGS = ("hook", "session-start")


def _git(cwd: Path, *args: str) -> str | None:
    """What git prints, None for nothing or an error. Only git's own line end is cut off: a folder's name
    can end in a space, and without it the path is another folder's."""
    try:
        out = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=3,
        )
    except Exception:
        return None
    return out.stdout.removesuffix("\n") if out.returncode == 0 and out.stdout.strip() else None


def repo_roots(cwd: Path) -> list[Path]:
    """Directories that may be registered for the repo containing `cwd`, most specific first:
    the worktree top level, then the main checkout (parent of the git common dir)."""
    roots: list[Path] = []
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if top:
        roots.append(Path(top).resolve())
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common:
        common_path = Path(common).resolve()
        main = common_path.parent if common_path.name == ".git" else common_path
        if main not in roots:
            roots.append(main)
    if not roots:  # not a git checkout: the directory itself or any parent may be registered
        here = cwd.resolve()
        roots.extend([here, *here.parents])
    return roots


def _registrations() -> dict[Path, object]:
    """Every registered repo, keyed by its resolved directory."""
    from auryn.core.app_config import load_config

    by_dir = {}
    for reg in load_config().repos:
        try:
            by_dir[Path(reg.local_dir).resolve()] = reg
        except Exception:
            continue
    return by_dir


def work_tree(cwd: Path) -> Path | None:
    """The folder to index for someone working in `cwd`: the top of its git work tree, or None outside
    one. Never the home directory: with dotfiles kept in git there, every folder below it that has no
    repository of its own counts as part of that one."""
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return None
    root = Path(top).resolve()
    return None if root == Path.home().resolve() else root


def _repo_to_build(cwd: Path) -> Path | None:
    """The repo a session in `cwd` should be asked to build a graph for, given that none is registered for
    it (registered_graph). None where there is nothing to build (no work tree, or no tracked file that a
    language plugin reads), and where a graph was chosen another way: AURYN_GRAPH names one, or
    a folder inside the repo is registered, so only that part was indexed."""
    from auryn.core.plugins import PLUGIN_PACKAGES
    from auryn.core.project import pinned_graph

    root = work_tree(cwd)
    if root is None or pinned_graph() or any(root in folder.parents for folder in _registrations()):
        return None
    tracked = (_git(root, "ls-files", "-z") or "").split("\0")
    return root if any(name.endswith(tuple(PLUGIN_PACKAGES)) for name in tracked) else None


def _shared_graph_below(cwd: Path, by_dir: dict) -> tuple[str, list[Path]] | None:
    """The graph a folder of repos shares, and those repos' directories (nested repos before the
    repos holding them), for a session opened in a plain folder that holds them (a multi-repo
    workspace: `.../repos/a`, `.../repos/b`, each ingested with the same `--graph-name`). None
    unless at least two registered repos lie below `cwd`, all in one explicitly named graph, and
    `cwd` itself is not inside a git checkout: repos in their own default graphs, or in different
    graphs, leave the session without a graph rather than a guess, and a session inside a repo is
    that repo's, however its subfolders are indexed."""
    here = cwd.resolve()
    below = [(d, reg) for d, reg in by_dir.items() if here in d.parents]
    if len(below) < 2:
        return None
    graphs = {reg.graph_name for _, reg in below}
    if len(graphs) != 1 or None in graphs:
        return None
    if _git(cwd, "rev-parse", "--show-toplevel"):
        return None
    # Deepest first: a path in a repo nested inside another is made relative to the nested one.
    return graphs.pop(), sorted((d for d, _ in below), key=lambda d: (-len(d.parts), str(d)))


def _resolve(cwd: Path, roots: list[Path]):
    """(root, RepoRegistration, shared repo dirs) for a session in `cwd`, or None. The shared repo
    dirs are non-empty only when the graph is a folder's shared graph (see _shared_graph_below)."""
    from auryn.core.app_config import RepoRegistration

    by_dir = _registrations()
    if not by_dir:
        return None
    for root in roots:
        reg = by_dir.get(root)
        if reg is not None:
            return root, reg, []
    shared = _shared_graph_below(cwd, by_dir)
    if shared is not None:
        here = cwd.resolve()
        return here, RepoRegistration(local_dir=str(here), graph_name=shared[0]), shared[1]
    return None


def registered_graph(cwd: Path):
    """(root, RepoRegistration) for the repo containing `cwd`, or None if it isn't indexed.

    A plain folder above several repos that share one graph counts too (see _shared_graph_below):
    the root is then the folder itself, with a registration naming the shared graph. The folder's
    own registration, or a registered folder above it, wins over that."""
    found = _resolve(cwd, repo_roots(cwd))
    return None if found is None else found[:2]


def search_roots(cwd: Path) -> list[Path]:
    """Directories a searched path is made relative to before it is matched against the graph,
    most specific first: when the session's graph is a folder's shared graph, each repo below it
    (graph paths are repo-relative), then the roots of the repo containing `cwd`."""
    roots = repo_roots(cwd)
    try:
        found = _resolve(cwd, roots)
    except Exception:
        found = None
    return [*(found[2] if found else []), *roots]


def graph_name_for(cwd: Path) -> str | None:
    """The graph a session in `cwd` should query: the registered graph of its repo (worktrees map
    to their main checkout's graph), or None when the repo was never indexed. `AURYN_GRAPH`, when
    set, is the graph."""
    from auryn.core.project import pinned_graph

    if pinned_graph():
        return pinned_graph()
    try:
        found = registered_graph(cwd)
    except Exception:
        return None
    if found is None:
        return None
    root, reg = found
    if reg.graph_name:
        return reg.graph_name
    from auryn.core.project import default_graph_name

    return default_graph_name(root)


def _codex_note() -> str:
    """Codex's rule: the one call that answers each kind of question. The find -> explore -> hydrate
    steps of Claude Code's note made Codex spend ~40% more tokens than no note, for the same answers.
    `ask` needs a symbol's name, and doesn't know subtypes, so those go to other tools. It leaves out
    the folder's name, which whoever made the repo chose and Codex would read as part of the rule."""
    return (
        "[auryn] This repository has an Auryn code graph. For a question about a function or class you can "
        "name (who calls it, what it calls, what a change to it affects, how it reaches another), make "
        "one mcp__auryn__ask call in plain words: it returns the lines and code. For subclasses or "
        "implementers, call mcp__auryn__related with edge_types; when you don't know the name, "
        "mcp__auryn__search_code. Open files only for lines the answer doesn't show. Plain text "
        "searches don't need the graph."
    )


def note(root: Path, agent: str | None = None) -> str:
    """The rule, worded like graphify's: a hard "before your first search" trigger that covers
    every codebase question (edits included), the exact load step for the deferred tools, a
    read-only-what-it-points-to rule, and propagation into subagent prompts. Codex has its own."""
    if agent == "codex":
        return _codex_note()
    tools = "mcp__auryn__locate,mcp__auryn__search_code,mcp__auryn__related,mcp__auryn__get_entities"
    return (
        f"[auryn] {root.name} has an Auryn code graph. Before your first Grep, Glob or source-file "
        f"read for ANY codebase question (editing included), find the node with mcp__auryn__locate "
        f"(or mcp__auryn__search_code), then explore from its id with mcp__auryn__related "
        f"(callers/callees, sub/supertypes, change-impact; direction in/out, max_depth for transitive); "
        f"hydrate ids with mcp__auryn__get_entities. Load first: ToolSearch select:{tools}. Cite the "
        f"file:line they give; read files only for lines they don't show. Put this rule in every "
        f"subagent prompt that explores code."
    )


def build_note(root: Path, agent: str | None = None) -> str:
    """The rule in a repo with no graph: build it, but only for a question it would answer, since a build
    takes time and can run the project's own build tools. The top folder is named because a session may
    be in a subfolder, and quoted as JSON, so that nothing in a folder's name ends the quote. Codex gets
    no folder name at all (see _codex_note), and its own tool for the answer. It also ends a tool call
    after a time limit (`tool_timeout_sec`), which a first build of a large repo can pass."""
    if agent == "codex":
        call = "call mcp__auryn__index_repository with `path` set to the repository's top folder"
        then = ("answer with one mcp__auryn__ask call in plain words. If the build runs into your time limit for a "
                "tool call, ask the user to run `auryn ingest dir .` in the repository, and work as usual.")
    else:
        tools = ("mcp__auryn__index_repository,mcp__auryn__locate,mcp__auryn__search_code,mcp__auryn__related,"
                 "mcp__auryn__get_entities")
        call = f"call mcp__auryn__index_repository(path={json.dumps(str(root), ensure_ascii=False)})"
        then = f"answer with mcp__auryn__locate and mcp__auryn__related. Load first: ToolSearch select:{tools}."
    return (
        "[auryn] This repository has no Auryn code graph yet. For a question about how its code fits together "
        f"(who calls X, what breaks if X changes), build it before your first search: tell the user in one "
        f"sentence, then {call} (seconds; minutes in a large repo). Then {then} Don't build it for other "
        "tasks, or in a repo the user doesn't trust: a build can run the project's own build tools. If the "
        "user says no or it fails, work as usual."
    )


def _session_cwd(stdin_text: str) -> Path:
    try:
        data = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        data = {}
    cwd = data.get("cwd") if isinstance(data, dict) else None
    return Path(cwd or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def session_start(stdin_text: str = "", agent: str | None = None) -> str:
    """The text to print for a SessionStart event: `note` in a repo with a graph, `build_note` in one that
    could have one, else ''. Never raises."""
    try:
        cwd = _session_cwd(stdin_text)
        found = registered_graph(cwd)
        if found:
            return note(found[0], agent)
        root = _repo_to_build(cwd)
        return build_note(root, agent) if root else ""
    except Exception:
        return ""


def main(agent: str | None = None) -> int:
    """Entry point for `auryn hook session-start`: always exits 0."""
    try:
        text = sys.stdin.read() if not sys.stdin.isatty() else ""
    except Exception:
        text = ""
    out = session_start(text, agent)
    if out and agent == "codex":  # Codex takes plain output starting with "[" for broken JSON, and drops it
        out = json.dumps({"hookSpecificOutput": {"hookEventName": HOOK_EVENT, "additionalContext": out}})
    if out:
        try:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
        except Exception:
            pass
    return 0


# -- registration in Claude Code's settings.json and Codex's hooks.json (same shape) ----------

_HOOK_EVENTS = frozenset({HOOK_ARGS[-1], "pre-tool-use"})  # the events we register under `auryn hook`


def hook_command(server_command: list[str], event_args: tuple[str, ...] = HOOK_ARGS) -> list[str]:
    """`<python> -P -m auryn hook <event>`, from the MCP server command `<python> -P -m auryn mcp`."""
    base = list(server_command[:-1]) if server_command and server_command[-1] == "mcp" else [
        sys.executable, "-P", "-m", "auryn"]
    return base + list(event_args)


def _powershell_quote(arg: str) -> str:
    """`arg` as a PowerShell string. PowerShell ends one at a curly single quote too (a user named O\u2019Brien)."""
    import re

    return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", arg) + "'"


def _codex_command(cmd: list[str]) -> str:
    """`cmd` as one line for the shell Codex runs hooks in. On Windows that is PowerShell, or cmd.exe:
    both take a plain path as it is, but neither runs one in single quotes, as shlex writes it."""
    import re
    import shlex

    if sys.platform != "win32":
        return shlex.join(cmd)
    program, *args = cmd
    if re.search(r"[^\w:\\/.~-]", program):  # a space, say: PowerShell's form
        program = "& " + _powershell_quote(program)
    return " ".join([program, *args])


def hook_entries(server_command: list[str], agent: str | None = None) -> dict[str, dict]:
    """The entries `auryn install` adds, keyed by hook event: the SessionStart note, and the
    PreToolUse nudge on the first search (core/nudge_hook.py). `agent="codex"` makes the Codex
    ones: the commands name the agent, and the matcher only the tools Codex has (it runs every
    search in the shell, which its hooks call `Bash`)."""
    import shlex

    from auryn.core import nudge_hook

    extra = ("--agent", agent) if agent else ()
    matcher = nudge_hook.CODEX_MATCHER if agent == "codex" else nudge_hook.MATCHER
    line = _codex_command if agent == "codex" else shlex.join

    return {
        HOOK_EVENT: {"hooks": [{"type": "command", "timeout": 10,
                                "command": line(hook_command(server_command, HOOK_ARGS + extra))}]},
        nudge_hook.HOOK_EVENT: {"matcher": matcher,
                                "hooks": [{"type": "command", "timeout": 5,
                                           "command": line(hook_command(
                                               server_command, nudge_hook.HOOK_ARGS + extra))}]},
    }


def _is_our_command(command) -> bool:
    """True only for OUR generated invocation -- the module form `<python> -m auryn hook <event>`
    that `hook_command` writes, or an `auryn hook <event>` console-script form -- matched on the
    PROGRAM invocation, not a bare substring. A user command that merely mentions the tokens
    (`echo auryn hook session-start`, `printf 'auryn hook session-start'`) is NOT ours and is kept
    on reinstall/uninstall (CodeRabbit #889)."""
    import shlex
    from pathlib import Path

    try:
        toks = shlex.split(str(command).removeprefix("& "))
    except ValueError:
        return False
    # console-script form: `<.../>auryn hook <event>` as the program + its args.
    if len(toks) >= 3 and Path(toks[0]).name == "auryn" and toks[1] == "hook" and toks[2] in _HOOK_EVENTS:
        return True
    # module form: `<python> -m auryn hook <event>` -- the `-m auryn` is what makes it an invocation
    # rather than a mention (a user's `echo auryn hook ...` has no preceding `-m auryn`).
    # Only the interpreter's flags may come before it: `echo python -m auryn hook ...` is a mention too.
    m = next((i for i, tok in enumerate(toks[1:], 1) if tok == "-m" or not tok.startswith("-")), len(toks))
    return toks[m:m + 3] == ["-m", "auryn", "hook"] and len(toks) > m + 3 and toks[m + 3] in _HOOK_EVENTS


def _strip_ours(entry):
    """`entry` with our generated hook commands removed from its `hooks` list: the SAME entry when
    it holds none of ours, None when it held ONLY ours (drop the whole group), else a new entry that
    keeps the matcher and the user's remaining commands (a shared group must not lose the user's)."""
    if not isinstance(entry, dict):
        return entry
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return entry
    kept = [h for h in hooks if not (isinstance(h, dict) and _is_our_command(h.get("command", "")))]
    if len(kept) == len(hooks):
        return entry
    return {**entry, "hooks": kept} if kept else None


def add_to_settings(settings: dict, entries: dict[str, dict]) -> dict:
    """Merge our hook entries ({event: entry}) into a Claude Code settings or Codex hooks dict.
    Idempotent: an earlier auryn COMMAND for the event is replaced; every other hook -- including a user command
    sharing the same group -- is kept."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        hooks = settings["hooks"] = {}
    for event, entry in entries.items():
        current = hooks.get(event) if isinstance(hooks.get(event), list) else []
        kept = [s for s in (_strip_ours(e) for e in current) if s is not None]
        hooks[event] = kept + [entry]
    return settings


def remove_from_settings(settings: dict) -> bool:
    """Drop every auryn hook COMMAND, from any event, preserving user commands in a shared group;
    True if anything changed."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in list(hooks):
        current = hooks[event]
        if not isinstance(current, list):
            continue
        new_list = []
        event_changed = False
        for e in current:
            stripped = _strip_ours(e)
            if stripped is None:
                event_changed = True
                continue
            if stripped is not e:
                event_changed = True
            new_list.append(stripped)
        if not event_changed:
            continue
        changed = True
        if new_list:
            hooks[event] = new_list
        else:
            del hooks[event]
    if changed and not hooks:
        del settings["hooks"]
    return changed
