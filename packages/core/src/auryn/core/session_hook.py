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
has the same fields, and it adds the `additionalContext` of the printed JSON to the session. GitHub
Copilot runs it from ~/.copilot/hooks/auryn.json with `--agent copilot`, and reads that field at the top level.
Cursor runs it from ~/.cursor/hooks.json with `--agent cursor`, and calls the field `additional_context`.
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
    """What git prints, None for nothing or an error. It is read as a path is (os.fsdecode): on Windows as
    UTF-8, which git prints there too (not the code page); elsewhere a name that isn't valid text keeps its
    bytes. Only git's own line end is cut off: a folder's name can end in a space, and without it the path
    is another folder's."""
    try:
        out = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, encoding=sys.getfilesystemencoding(),
            errors="surrogateescape", timeout=3,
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
    from auryn.core.home import home_dir

    try:
        home_dir()
    except (RuntimeError, KeyError):  # no AURYN_HOME and no home folder to put ~/.auryn in: nothing registered
        return {}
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
    repository of its own counts as part of that one. On Windows Path.home raises without USERPROFILE;
    HOME then names it, and with neither no work tree is told."""
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return None
    root = Path(top).resolve()
    try:
        home = Path.home().resolve()
    except (RuntimeError, KeyError):
        if not os.environ.get("HOME"):
            return None  # it may be this one
        home = Path(os.environ["HOME"]).resolve()
    return None if root == home else root


def _has_code_to_index(cwd: Path) -> bool:
    """Whether to ask a session in `cwd` to build its repo's graph, given that none is registered for it
    (registered_graph). Not where there is no code (no work tree, or no tracked file in a programming
    language: documents, or infrastructure files alone), nor where a graph was chosen another way:
    AURYN_GRAPH names one, or a folder of this work tree is registered, so only that part was indexed. A
    linked worktree or another repo inside this one is a work tree of its own, and says nothing of it."""
    from auryn.core.plugins import PLUGIN_PACKAGES
    from auryn.core.project import pinned_graph

    root = work_tree(cwd)
    if root is None or pinned_graph():
        return False
    if any(root in folder.parents and work_tree(folder) == root for folder in _registrations()):
        return False
    tracked = (_git(root, "ls-files", "-z") or "").split("\0")
    return any(name.endswith(tuple(PLUGIN_PACKAGES)) for name in tracked)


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


# How the agents pointed at `ask` name our tools (Claude Code's note and hints lead with other tools).
ASK_AGENTS = {"codex": "mcp__auryn__", "copilot": "auryn-", "cursor": "auryn:"}
_LOAD_STEP = {
    "copilot": 'If these tools aren\'t loaded, find them with tool_search_tool ("auryn"). ',
    "cursor": 'These are tools of the auryn MCP server; ask takes {"query": "who calls X"}. ',
}


def context_json(event: str, text: str, agent: str | None = None) -> str:
    """`text` as the JSON a hook prints to add it to the model's context."""
    if agent == "copilot":
        return json.dumps({"additionalContext": text})
    if agent == "cursor":
        return json.dumps({"additional_context": text})
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


def no_context(agent: str | None) -> str:
    """What a hook with nothing to say prints: Cursor blocks a tool call whose hook prints no valid JSON."""
    return "{}" if agent == "cursor" else ""


def _ask_note(agent: str) -> str:
    """The rule for Codex, Copilot and Cursor: the one call that answers each kind of question. The find -> explore -> hydrate
    steps of Claude Code's note made Codex spend ~40% more tokens than no note, for the same answers.
    `ask` needs a symbol's name, and doesn't know subtypes, so those go to other tools. It leaves out
    the folder's name, which whoever made the repo chose and the model would read as part of the rule."""
    tool = ASK_AGENTS[agent]
    load = _LOAD_STEP.get(agent, "")
    return (
        "[auryn] This repository has an Auryn code graph. For a question about a function or class you can "
        "name (who calls it, what it calls, what a change to it affects, how it reaches another), make "
        f"one {tool}ask call in plain words: it returns the lines and code. For subclasses or "
        f"implementers, call {tool}related with edge_types; when you don't know the name, "
        f"{tool}search_code. {load}Open files only for lines the answer doesn't show. Plain text "
        "searches don't need the graph."
    )


def note(agent: str | None = None) -> str:
    """The rule, worded like graphify's: a hard "before your first search" trigger that covers
    every codebase question (edits included), the exact load step for the deferred tools, a
    read-only-what-it-points-to rule, and propagation into subagent prompts. Codex, Copilot and Cursor
    have their own. Like theirs it leaves out the folder's name (see _ask_note)."""
    if agent in ASK_AGENTS:
        return _ask_note(agent)
    tools = "mcp__auryn__locate,mcp__auryn__search_code,mcp__auryn__related,mcp__auryn__get_entities"
    return (
        f"[auryn] This repository has an Auryn code graph. Before your first Grep, Glob or source-file "
        f"read for ANY codebase question (editing included), find the node with mcp__auryn__locate "
        f"(or mcp__auryn__search_code), then explore from its id with mcp__auryn__related "
        f"(callers/callees, sub/supertypes, change-impact; direction in/out, max_depth for transitive); "
        f"hydrate ids with mcp__auryn__get_entities. Load first: ToolSearch select:{tools}. Cite the "
        f"file:line they give; read files only for lines they don't show. Put this rule in every "
        f"subagent prompt that explores code."
    )


def build_note(agent: str | None = None) -> str:
    """The rule in a repo with no graph: build it, but only for a question it would answer, since a build
    takes time and can run the project's own build tools. It asks for the top folder, since a session may
    be in a subfolder, and doesn't say its path: whoever made the repo chose the folder's name, and the
    model would read it as part of the rule. Codex, Copilot and Cursor get their own tool for the answer
    (see _ask_note). Codex also ends a tool call after a time limit (`tool_timeout_sec`), which a first build
    of a large repo can pass."""
    tool = ASK_AGENTS.get(agent, "mcp__auryn__")
    if agent in ASK_AGENTS:
        then = (f"answer with one {tool}ask call in plain words. {_LOAD_STEP.get(agent, '')}If the build runs into "
                "your time limit for a tool call, ask the user to run `auryn ingest dir .` in the repository, and work as usual.")
    else:
        tools = ("mcp__auryn__index_repository,mcp__auryn__locate,mcp__auryn__search_code,mcp__auryn__related,"
                 "mcp__auryn__get_entities")
        then = f"answer with mcp__auryn__locate and mcp__auryn__related. Load first: ToolSearch select:{tools}."
    return (
        "[auryn] This repository has no Auryn code graph yet. For a question about how its code fits together "
        f"(who calls X, what breaks if X changes), build it before your first search: tell the user in one "
        f"sentence, then call {tool}index_repository with `path` set to the top folder of this git work tree "
        f"(seconds; minutes in a large repo). Then {then} Don't build it for other tasks, or in a repo the "
        "user doesn't trust: a build can run the project's own build tools. If the user says no or it fails, "
        "work as usual."
    )


def event_cwd(data) -> Path:
    """The folder of a hook event. Cursor names the open folders instead, `cwd` being absent or empty."""
    data = data if isinstance(data, dict) else {}
    folders = data.get("workspace_roots")
    cwd = data.get("cwd") or (folders[0] if isinstance(folders, list) and folders else None)
    return Path(cwd or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def read_stdin() -> str:
    """What a hook was sent on stdin, '' for a terminal. The agents send UTF-8 on every OS, which on Windows
    isn't the default encoding of sys.stdin (the code page would garble a folder named in another script), and
    may put a byte order mark first."""
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:  # replaced by a text-only stream
        return sys.stdin.read()
    return stream.read().decode("utf-8-sig", errors="replace")


def parse_event(stdin_text: str) -> dict:
    """The JSON object a hook was sent, {} for anything else. Cursor on Windows may put a byte order mark first."""
    try:
        data = json.loads(stdin_text[max(stdin_text.find("{"), 0):] or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def meant_for_claude(data: dict, agent: str | None) -> bool:
    """Cursor also runs the hooks in ~/.claude/settings.json. It has its own, with its own tool names:
    Claude Code's stay silent there."""
    return agent is None and "cursor_version" in data


def session_start(stdin_text: str = "", agent: str | None = None) -> str:
    """The text to print for a SessionStart event: `note` in a repo with a graph, `build_note` in one that
    could have one, else ''. Never raises."""
    try:
        data = parse_event(stdin_text)
        if meant_for_claude(data, agent):
            return ""
        cwd = event_cwd(data)
        if registered_graph(cwd):
            return note(agent)
        return build_note(agent) if _has_code_to_index(cwd) else ""
    except Exception:
        return ""


def main(agent: str | None = None) -> int:
    """Entry point for `auryn hook session-start`: always exits 0."""
    try:
        text = read_stdin()
    except Exception:
        text = ""
    out = session_start(text, agent)
    if out and agent:  # Codex takes plain output starting with "[" for broken JSON, Copilot any plain output: both drop it
        out = context_json(HOOK_EVENT, out, agent)
    out = out or no_context(agent)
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
    """`cmd` as one line for the shell Codex runs hooks in. On Windows that is PowerShell, or
    cmd.exe when Codex finds no PowerShell. Both take a plain path as it is. A path with a space, say,
    needs PowerShell's `& '...'`, which cmd.exe can't run."""
    import re
    import shlex

    if sys.platform != "win32":
        return shlex.join(cmd)
    program, *args = cmd
    if re.search(r"[^\w:\\/.~-]", program):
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


def copilot_hooks(server_command: list[str]) -> dict:
    """The entries `auryn install` puts in ~/.copilot/hooks/auryn.json, by event. The events have Claude Code's names,
    which makes Copilot send Claude Code's fields and tool names. Copilot DENIES a tool call whose
    PreToolUse command fails, so both commands end in success: one left behind when Auryn's
    environment is deleted must not block every search."""
    import shlex

    from auryn.core import nudge_hook

    def entry(args: tuple[str, ...], timeout: int) -> dict:
        cmd = hook_command(server_command, args + ("--agent", "copilot"))
        quoted = " ".join(map(_powershell_quote, cmd))
        return {"type": "command", "timeoutSec": timeout, "bash": shlex.join(cmd) + " || true",
                "powershell": f"try {{ & {quoted} }} catch {{ }}; exit 0"}

    return {
        HOOK_EVENT: [entry(HOOK_ARGS, 10)],
        nudge_hook.HOOK_EVENT: [{"matcher": nudge_hook.COPILOT_MATCHER, **entry(nudge_hook.HOOK_ARGS, 5)}],
    }


_POWERSHELL = "try { & "  # how our command for Cursor on Windows starts


def cursor_hooks(server_command: list[str]) -> dict:
    """The entries `auryn install` puts in ~/.cursor/hooks.json, by event."""
    import shlex

    from auryn.core import nudge_hook

    def entry(args: tuple[str, ...], timeout: int) -> dict:
        cmd = hook_command(server_command, args + ("--agent", "cursor"))
        if sys.platform == "win32":  # Cursor runs it in PowerShell
            quoted = " ".join(map(_powershell_quote, cmd))
            return {"command": f"{_POWERSHELL}{quoted} }} catch {{ }}; if ($LASTEXITCODE -ne 0) {{ '{{}}' }}; exit 0",
                    "timeout": timeout}
        return {"command": shlex.join(cmd) + " || echo '{}'", "timeout": timeout}

    return {
        "sessionStart": [entry(HOOK_ARGS, 10)],
        "preToolUse": [{**entry(nudge_hook.HOOK_ARGS, 5), "matcher": nudge_hook.CURSOR_MATCHER}],
    }


def remove_flat(data: dict) -> bool:
    """Drop our entries from a Copilot or Cursor hooks file, whose events list the commands directly,
    keeping every other one; True if anything changed."""
    hooks = data.get("hooks")
    changed = False
    for event, entries in list(hooks.items()) if isinstance(hooks, dict) else []:
        if not isinstance(entries, list):
            continue
        kept = [e for e in entries if not (isinstance(e, dict) and _is_our_command(e.get("bash") or e.get("command") or ""))]
        if len(kept) != len(entries):
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    return changed


def _is_our_command(command) -> bool:
    """True only for OUR generated invocation -- the module form `<python> -m auryn hook <event>`
    that `hook_command` writes, or an `auryn hook <event>` console-script form -- matched on the
    PROGRAM invocation, not a bare substring. A user command that merely mentions the tokens
    (`echo auryn hook session-start`, `printf 'auryn hook session-start'`) is NOT ours and is kept
    on reinstall/uninstall (CodeRabbit #889)."""
    import shlex
    from pathlib import Path

    try:
        toks = shlex.split(str(command).removeprefix(_POWERSHELL).removeprefix("& "))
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
    sharing the same group -- is kept. Raises ValueError, touching nothing, when `hooks` or one of our
    events isn't the shape we know: writing our entry would replace what the user has there."""
    hooks = settings.get("hooks") or {}
    if not isinstance(hooks, dict) or not all(isinstance(hooks.get(e) or [], list) for e in entries):
        raise ValueError("its hooks aren't in the expected shape")
    settings["hooks"] = hooks
    for event, entry in entries.items():
        current = hooks.get(event) or []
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
