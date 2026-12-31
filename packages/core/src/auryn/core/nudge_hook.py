"""Claude Code PreToolUse hook: a one-time nudge toward the code graph at the moment an agent
starts searching the code by hand.

`auryn install` registers `python -m auryn hook pre-tool-use` in ~/.claude/settings.json with the
matcher `Grep|Glob|Bash|mcp__auryn__.*`. For a Grep or Glob call, or a Bash call that runs
grep/rg/find (or ag/ack/fd/git grep), it looks the pattern and path up in the repo's graph. When
they name a symbol or an indexed file, it answers with `hookSpecificOutput.additionalContext`:
one or two lines saying where that symbol is, how many callers it has, and that
`mcp__auryn__related` answers callers/callees/impact in one call (with the ToolSearch load step).

Limits, so it helps without nagging:
* one nudge per agent -- the main session and each subagent (`agent_id`) get their own -- and at
  most 2 per session; an agent that already called an auryn tool is never nudged;
* only the first 3 search calls of an agent are looked up, so a session that keeps grepping for
  things the graph doesn't hold isn't slowed down;
* per-session state lives in ~/.auryn/run/nudges/<session_id>.json.

It never blocks or rewrites a tool call (no permission decision, exit 0), it fails open on any
error, it never starts the local FalkorDB (it only talks to one that's already running, with
sub-second socket timeouts), and the lookup is abandoned after ~0.8 s. A repo without a graph
gets nothing.

Codex runs the same hook from ~/.codex/hooks.json, as `hook pre-tool-use --agent codex`: its shell
calls arrive as `Bash` and its MCP calls as `mcp__auryn__*`, so only the wording differs (see session_hook._ask_note).
Copilot runs it from ~/.copilot/hooks/auryn.json with `--agent copilot`; there our tools are `auryn-*`.
Cursor runs it from ~/.cursor/hooks.json with `--agent cursor`; there they are `MCP:<tool>`, and the shell is `Shell`.

Most calls get nothing, so deciding that stays cheap: `python -m auryn hook pre-tool-use [--agent ...]`
runs `main` without the CLI (auryn/__main__.py), and nothing before the lookup imports the FalkorDB
client. Keep this module's top-level imports to the standard library.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sys
import threading
import time
from pathlib import Path

HOOK_EVENT = "PreToolUse"
HOOK_ARGS = ("hook", "pre-tool-use")
AGENTS = ("codex", "copilot", "cursor")  # `--agent`: the agents other than Claude Code that run the hook
MATCHER = "Grep|Glob|Bash|mcp__auryn__.*"
CODEX_MATCHER = "Bash|mcp__auryn__.*"
COPILOT_MATCHER = "Grep|Glob|Bash|auryn-.*"
# Cursor names an MCP tool without its server, so ours are listed: the ones that answer from the graph.
CURSOR_GRAPH_TOOLS = ("ask", "locate", "related", "search_code", "get_entities", "path_between", "run_cypher")
CURSOR_MATCHER = f"^(Grep|Shell|MCP:({'|'.join(CURSOR_GRAPH_TOOLS)}))$"
# The default tool surface: find a node, then explore its connections, then hydrate ids.
_TOOLS_LOAD = "mcp__auryn__locate,mcp__auryn__related,mcp__auryn__get_entities"
MAX_NUDGES_PER_SESSION = 2
MAX_TRIES_PER_AGENT = 3
TIME_BUDGET_S = 0.8
LOCK_WAIT_S = 0.5
_STATE_TTL_S = 3 * 24 * 3600

_SEARCH_TOOLS = ("rg", "grep", "egrep", "fgrep", "ag", "ack", "find", "fd")
_BASH_SEARCH = re.compile(
    r"(?:^|[;&|(`]|\$\(|\b(?:xargs|time|sudo|command|exec)\s)\s*(?:\S*/)?(?:rg|grep|egrep|fgrep|ag|ack|find|fd)\b"
    r"|\bgit\s+grep\b"
)
_KEYWORDS = frozenset("""
def class function func fn import from return self this async await const let var export public
private protected static void new true false none null type interface struct impl pub use mod
module package include require todo fixme xxx main test tests init args kwargs string str int
""".split())
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_SOURCE_EXT = re.compile(r"\.[A-Za-z0-9]{1,5}$")
_GLOB_CHARS = re.compile(r"[*?\[\]{}]")
# containers, data nodes and documentation: a grep for a module, a parameter or a heading isn't a symbol question
_NOT_SYMBOLS = ("Parameter", "Attribute", "Module", "Package", "File", "Project", "Directory", "Document", "Section")


# -- what is the agent searching for? ---------------------------------------------------------


def _symbols_in(pattern: str) -> list[str]:
    """Identifier-like strings in a search pattern (regex escapes removed), most specific first."""
    text = re.sub(r"\\[A-Za-z]", " ", pattern or "")  # \b \s \w \d ...
    text = text.replace("\\", "")
    out = []
    for tok in _IDENT.findall(text):
        tok = tok.strip(".")
        if len(tok) < 4 or tok.lower() in _KEYWORDS:
            continue
        out.append(tok)
        if "." in tok:
            out.append(tok.rsplit(".", 1)[1])
    specific = [t for t in out if re.search(r"[_.]|[a-z][A-Z]", t)]
    rest = sorted((t for t in out if t not in specific), key=len, reverse=True)
    return list(dict.fromkeys(specific + rest))[:6]


def _paths_in(values: list[str]) -> list[str]:
    """Concrete file/dir paths among search arguments: no wildcards left after a leading `**/`."""
    out = []
    for v in values:
        if not isinstance(v, str) or not v.strip():
            continue
        v = v.strip().strip("'\"")
        while v.startswith("**/"):
            v = v[3:]
        if _GLOB_CHARS.search(v) or v in (".", "./", "/"):
            continue
        if "/" in v or _SOURCE_EXT.search(v):
            out.append(v)
    return out


def _bash_terms(command: str) -> tuple[list[str], list[str]] | None:
    """(pattern words, path args) of a Bash command that runs a search tool, else None."""
    if not _BASH_SEARCH.search(command or ""):
        return None
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        tokens = command.split()
    words, paths, in_search = [], [], False
    for tok in tokens:
        base = tok.rsplit("/", 1)[-1]
        if base in _SEARCH_TOOLS or tok == "grep":
            in_search = True
            continue
        if tok in ("|", "||", "&&", ";") or tok.endswith(";"):
            in_search = False
            continue
        if not in_search or tok.startswith("-"):
            continue
        (paths if _paths_in([tok]) else words).append(tok)
    return words, _paths_in(paths)


def search_terms(tool: str, tool_input: dict) -> tuple[list[str], list[str]] | None:
    """(symbol candidates, path candidates) for a search call, or None if this isn't one."""
    if tool == "Grep":
        return (_symbols_in(str(tool_input.get("pattern") or "")),
                _paths_in([tool_input.get("path"), tool_input.get("glob")]))
    if tool == "Glob":
        pattern = str(tool_input.get("pattern") or "")
        paths = _paths_in([pattern, tool_input.get("path")])
        # a concrete file name is looked up as a file; otherwise the name part may be a symbol
        stem = _GLOB_CHARS.sub(" ", pattern.rsplit("/", 1)[-1].rsplit(".", 1)[0])
        return ([] if paths else _symbols_in(stem)), paths
    if tool == "Bash":
        found = _bash_terms(str(tool_input.get("command") or ""))
        if found is None:
            return None
        words, paths = found
        return _symbols_in(" ".join(words)), paths
    return None


# -- per-session state --------------------------------------------------------------------------


def _state_dir() -> Path:
    from auryn.core.home import run_dir

    return run_dir() / "nudges"


@contextlib.contextmanager
def _locked(f):
    """Hold an exclusive lock on the open file `f`, on native Windows too. Raises OSError when another
    process keeps it for LOCK_WAIT_S: a search must not wait on a hint."""
    def acquire(try_lock) -> None:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                return try_lock()
            except OSError:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(0.01)

    try:
        import fcntl
    except ImportError:
        import msvcrt

        def lock(mode: int) -> None:
            # One byte far past the content: Windows keeps others from reading a locked byte.
            at = os.lseek(f.fileno(), 0, os.SEEK_CUR)
            os.lseek(f.fileno(), 1 << 30, os.SEEK_SET)
            try:
                msvcrt.locking(f.fileno(), mode, 1)
            finally:
                os.lseek(f.fileno(), at, os.SEEK_SET)

        acquire(lambda: lock(msvcrt.LK_NBLCK))  # LK_LOCK sleeps a whole second between tries
        try:
            yield
            f.flush()  # written before the next one reads
        finally:
            lock(msvcrt.LK_UNLCK)
    else:
        acquire(lambda: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB))  # held until the file is closed
        yield


@contextlib.contextmanager
def _session_state(session_id: str):
    """Read-modify-write the session's state under an exclusive lock (subagents run in parallel)."""
    d = _state_dir()
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:120] or "unknown"
    path = d / f"{safe}.json"
    if not path.exists():
        _prune(d)
    with open(path, "a+") as f, _locked(f):
        f.seek(0)
        try:
            state = json.loads(f.read() or "{}")
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("nudges", 0)
        state.setdefault("agents", {})
        yield state
        f.seek(0)
        f.truncate()
        f.write(json.dumps(state))


def _prune(d: Path) -> None:
    cutoff = time.time() - _STATE_TTL_S
    for p in d.glob("*.json"):
        with contextlib.suppress(OSError):
            if p.stat().st_mtime < cutoff:
                p.unlink()


# -- the graph lookup ---------------------------------------------------------------------------


def _live_graph(graph_name: str):
    """A handle on `graph_name` in an ALREADY-RUNNING FalkorDB (never starts the local daemon),
    with short socket timeouts; None if there's no server to talk to."""
    from falkordb import FalkorDB

    from auryn.core.app_config import load_backend

    backend = load_backend()
    if backend.mode == "remote":
        host, port = backend.host or "localhost", backend.port or 6379
    else:
        from auryn.core.server_manager import _live, _read_server_info

        info = _read_server_info()
        if not _live(info):
            return None
        host, port = "127.0.0.1", int(info["port"])
    client = FalkorDB(host=host, port=port, username=backend.username, password=backend.password,
                      ssl=backend.ssl, socket_timeout=0.6, socket_connect_timeout=0.3)
    return client.select_graph(graph_name)


def _relative(path: str, roots: list[Path], cwd: Path | None = None) -> str:
    p = Path(path)
    if not p.is_absolute() and cwd is not None:
        # A relative path is relative to the session's folder, which need not be a repo root (a
        # folder of repos sharing a graph: `repos/a/pkg/util.py` is `pkg/util.py` in the graph).
        p = cwd / p
    if p.is_absolute():
        for root in roots:
            with contextlib.suppress(ValueError):
                return str(p.resolve().relative_to(root))
    return path[2:] if path.startswith("./") else path


def nudge_text(graph, symbols: list[str], paths: list[str], roots: list[Path], cwd: Path | None = None,
               agent: str | None = None) -> str:
    """One or two lines for the first symbol (else file/dir) the graph knows; '' if none."""
    from auryn.core import compact
    from auryn.core import graph_queries as gq
    from auryn.core.session_hook import ASK_AGENTS

    ask = f"{ASK_AGENTS[agent]}ask" if agent in ASK_AGENTS else None
    if symbols:
        no_docs = " ".join(f"AND NOT n:{label}" for label in gq.DOC_LABELS)  # many may share a heading
        rows = graph.ro_query(
            "MATCH (n:Entity) WHERE (n.name IN $names OR n.qualified_name IN $names) "
            f"AND NOT n.id STARTS WITH 'extern://' {no_docs} RETURN n LIMIT 40",
            {"names": symbols}, timeout=500,
        ).result_set
        hits = [h for h in compact.make_hits(graph, [(r[0], {}) for r in rows])
                if h.label not in _NOT_SYMBOLS]
        if hits:
            def rank(h):
                bare, qn = h.props.get("name"), h.qualified
                first = min((i for i, s in enumerate(symbols)
                             if s in (bare, qn) or qn.endswith("." + s)), default=len(symbols))
                return (first, h.label not in gq.CALLABLE_LABELS, h.test, h.path or "~")

            hits.sort(key=rank)
            best = hits[0]
            name = best.short()  # `GraphRAG.completion`, not a bare `completion`
            same = sum(1 for h in hits if h.props.get("name") == best.props.get("name")) - 1
            counts = graph.ro_query(
                "MATCH (n:Entity {id: $id}) "
                "OPTIONAL MATCH (c)-[:CALLS]->(n) WITH n, count(DISTINCT c) AS callers "
                "OPTIONAL MATCH (n)-[:CALLS]->(d) WHERE NOT d.id STARTS WITH 'extern://' "
                "RETURN callers, count(DISTINCT d)",
                {"id": best.id}, timeout=500,
            ).result_set
            callers, callees = (counts[0] if counts else (0, 0))
            more = f"; {same} more symbol(s) share the name" if same > 0 else ""
            lead = f"[auryn] `{name}` is at {best.location()} ({callers} callers, {callees} callees{more}). "
            if ask:
                return (lead + f'{ask}("who calls {name}") gives them with their call lines; ask what it '
                        "calls or what a change to it affects the same way. Read only the lines it doesn't show.")
            return (
                lead + f'mcp__auryn__related("{name}", direction="in") gives its callers (direction="out" '
                f"its callees; edge_types/max_depth for subtypes or transitive impact), then hydrate ids "
                f"with mcp__auryn__get_entities; load them with ToolSearch select:{_TOOLS_LOAD}, then read "
                "only the lines they point to."
            )

    for raw in paths:
        rel = _relative(raw, roots, cwd).rstrip("/")
        if not rel or rel == ".":
            continue
        rows = graph.ro_query(
            "MATCH (n:Entity) WHERE n.file_path = $p OR n.path = $p "
            "OR n.file_path ENDS WITH $tail OR n.path ENDS WITH $tail "
            "RETURN coalesce(n.file_path, n.path) LIMIT 1",
            {"p": rel, "tail": "/" + rel}, timeout=500,
        ).result_set
        if rows:
            if ask:
                return (f"[auryn] {rows[0][0]} is in the code graph. For who calls a symbol in it, or what a "
                        f"change affects, make one {ask} call naming the symbol.")
            return (
                f"[auryn] {rows[0][0]} is in the code graph. Find a node with mcp__auryn__locate, then "
                f"mcp__auryn__related for its callers / callees / blast radius (file:line); load them "
                f"with ToolSearch select:{_TOOLS_LOAD}, then read only the lines they point to."
            )
        if not _SOURCE_EXT.search(rel):  # a directory
            n = graph.ro_query(
                "MATCH (n:Entity) WHERE n.file_path STARTS WITH $d OR n.path STARTS WITH $d "
                "RETURN count(DISTINCT coalesce(n.file_path, n.path))",
                {"d": rel + "/"}, timeout=500,
            ).result_set
            if n and n[0][0]:
                if ask:
                    return (f"[auryn] {rel}/ has {n[0][0]} indexed files in the code graph. For who calls a symbol, "
                            f"or what a change affects, make one {ask} call naming it.")
                return (
                    f"[auryn] {rel}/ has {n[0][0]} indexed files in the code graph. "
                    f"Find a node with mcp__auryn__locate, then explore with mcp__auryn__related "
                    f"(file:line); load them with ToolSearch select:{_TOOLS_LOAD}."
                )
    return ""


def _with_deadline(fn, seconds: float) -> str:
    """`fn()`, or '' if `fn` raises or takes longer than `seconds`. The graph client (and the redis
    library under it) is imported first, before the clock starts: the hook runs without the CLI
    (see auryn/__main__.py), and on a slow machine that import alone could use up the budget."""
    import auryn.core.graph_client  # noqa: F401

    box: list[str] = []

    def run():
        with contextlib.suppress(Exception):
            box.append(fn())

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    return box[0] if box else ""


# -- the hook -----------------------------------------------------------------------------------


def pre_tool_use(payload, *, graph_provider=None, budget_s: float = TIME_BUDGET_S,
                 agent: str | None = None) -> str:
    """The JSON to print for one PreToolUse event, or '' for none. Never raises, never blocks:
    the only output is `additionalContext`. `graph_provider(graph_name)` returns a Graph (tests
    inject one); the default talks only to an already-running FalkorDB."""
    try:
        return _pre_tool_use(payload, graph_provider or _live_graph, budget_s, agent)
    except Exception:
        return ""


def _registry_stamp() -> int:
    """When ~/.auryn/config.toml was last written, 0 when there is none. An index writes it as its last
    step, to register the repo."""
    from auryn.core.home import config_path

    try:
        return config_path().stat().st_mtime_ns
    except OSError:
        return 0


def _pre_tool_use(payload, graph_provider, budget_s: float, product: str | None) -> str:
    if not isinstance(payload, dict):
        return ""
    tool, tool_input = payload.get("tool_name"), payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return ""
    from auryn.core.session_hook import event_cwd, meant_for_claude

    if meant_for_claude(payload, product):
        return ""
    if product == "cursor":
        used_auryn = tool.removeprefix("MCP:") in CURSOR_GRAPH_TOOLS
        tool = "Bash" if tool == "Shell" else tool
        tool_input = {"path": tool_input.get("file_path"), **tool_input}
    else:
        used_auryn = tool.startswith("auryn-" if product == "copilot" else "mcp__auryn__")
    terms = None if used_auryn else search_terms(tool, tool_input)
    if not used_auryn and (terms is None or not (terms[0] or terms[1])):
        return ""  # not a search, or nothing to look up: touch no state

    session = str(payload.get("session_id") or payload.get("conversation_id") or "unknown")
    agent = str(payload.get("agent_id") or "main")
    cwd = event_cwd(payload)
    with _session_state(session) as state:
        me = state["agents"].setdefault(agent, {"nudged": False, "tries": 0, "used": False})
        if used_auryn:
            me["used"] = True
            return ""
        registry = _registry_stamp()
        if state.get("graph") == "" and state.get("registry") != registry:
            del state["graph"]  # there was no graph, and an index has ended since: look again
        if (me["used"] or me["nudged"] or me["tries"] >= MAX_TRIES_PER_AGENT
                or state["nudges"] >= MAX_NUDGES_PER_SESSION or state.get("graph") == ""):
            return ""
        if "graph" not in state:
            from auryn.core.session_hook import graph_name_for

            state["graph"] = graph_name_for(cwd) or ""
            state["registry"] = registry
            state["cwd"] = str(cwd)
        if not state["graph"]:
            return ""
        me["tries"] += 1
        graph_name = state["graph"]

    from auryn.core.session_hook import search_roots

    def lookup() -> str:
        graph = graph_provider(graph_name)
        if graph is None:
            return ""
        return nudge_text(graph, terms[0], terms[1], search_roots(cwd), cwd, product)

    text = _with_deadline(lookup, budget_s)
    if not text:
        return ""
    with _session_state(session) as state:  # re-check: a parallel subagent may have used the cap
        me = state["agents"].setdefault(agent, {"nudged": False, "tries": 0, "used": False})
        if me["nudged"] or me["used"] or state["nudges"] >= MAX_NUDGES_PER_SESSION:
            return ""
        me["nudged"] = True
        state["nudges"] += 1
    from auryn.core.session_hook import context_json

    return context_json(HOOK_EVENT, text, product)


def main(agent: str | None = None) -> int:
    """Entry point for `auryn hook pre-tool-use`: prints at most one JSON line, always exits 0."""
    from auryn.core.session_hook import no_context, parse_event, read_stdin

    try:
        payload = parse_event(read_stdin())
    except Exception:
        payload = None

    out = pre_tool_use(payload, agent=agent) or no_context(agent)
    if out:
        with contextlib.suppress(Exception):
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    return 0
