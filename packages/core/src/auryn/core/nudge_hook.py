"""Claude Code PreToolUse hook: when an agent searches the code by hand for a symbol the graph
knows, hand it the graph's answer -- where the symbol is and who calls it, with file:line call sites
-- at the moment it searches.

`auryn install` registers `python -m auryn hook pre-tool-use` in ~/.claude/settings.json with the
matcher `Grep|Glob|Bash|mcp__auryn__.*`. For a Grep or Glob call, or a Bash call that runs
grep/rg/find (or ag/ack/fd/git grep), it looks the pattern and path up in the repo's graph. When
they name a symbol or an indexed file, it answers with `hookSpecificOutput.additionalContext`:
where that symbol is, its callers (else its callees) grouped by file with each call line and its
code -- across every repo the graph holds, which a grep of one folder misses -- and that
`auryn callers NAME --depth 3` (from Bash) goes further.

Why the answer and not just a pointer: in benchmark runs agents read the pointer, often loaded
the auryn tools, and grepped anyway (grep returns lines in one step; the graph took three calls).
An answer in the search's own context helps whichever tool the agent picks next.

Limits, so it helps without flooding the context:
* at most 3 answers per agent -- the main session and each subagent (`agent_id`) count apart --
  and 6 per session, each for a symbol or file not answered before in that agent;
* only the first 6 search calls of an agent are looked up, so a session that keeps grepping for
  things the graph doesn't hold isn't slowed down;
* per-session state lives in ~/.auryn/run/nudges/<session_id>.json.

It never blocks or rewrites a tool call (no permission decision, exit 0), it fails open on any
error, it never starts the local FalkorDB (it only talks to one that's already running, with
sub-second socket timeouts), and the lookup is abandoned after ~1.5 s (the hook's own timeout is
5 s; a cold interpreter plus two queries could miss a tighter budget). A repo without a graph
gets nothing.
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
MATCHER = "Grep|Glob|Bash|mcp__auryn__.*"
MAX_ANSWERS_PER_AGENT = 3
MAX_NUDGES_PER_SESSION = 6
MAX_TRIES_PER_AGENT = 6
TIME_BUDGET_S = 1.5
_ANSWER_BUDGET = 250  # tokens for the callers/callees listing (compact's floor is 200)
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
# containers and data nodes: a grep for a module or parameter name isn't a symbol question
_NOT_SYMBOLS = ("Parameter", "Attribute", "Module", "Package", "File", "Project", "Directory")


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
def _session_state(session_id: str):
    """Read-modify-write the session's state under an exclusive lock (subagents run in parallel)."""
    import fcntl

    d = _state_dir()
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:120] or "unknown"
    path = d / f"{safe}.json"
    if not path.exists():
        _prune(d)
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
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


def _relative(path: str, roots: list[Path]) -> str:
    p = Path(path)
    if p.is_absolute():
        for root in roots:
            with contextlib.suppress(ValueError):
                return str(p.resolve().relative_to(root))
    return path[2:] if path.startswith("./") else path


def nudge_text(graph, symbols: list[str], paths: list[str], roots: list[Path]) -> str:
    """The answer for the first symbol (else file/dir) the graph knows; '' if none."""
    return answer(graph, symbols, paths, roots)[0]


def _listing(graph, node_id: str, callers: int, callees: int) -> str:
    """Its callers (else callees) as compact's grouped `file / L<n> name / call L<n>: code` lines,
    minus compact's own head line (the lead already names the symbol and its file)."""
    from auryn.core import compact

    if not (callers or callees):
        return ""
    text = compact.calls(graph, node_id, "callers" if callers else "callees", budget=_ANSWER_BUDGET)
    lines = text.splitlines()
    if not lines or not lines[0].startswith(("callers of ", "callees of ")):
        return ""  # e.g. compact's "matches N symbols; call again with..." -- advice for a tool call
    return "\n".join(lines[1:])


_CTOR_NAMES = ["__init__", "__new__", "constructor", "new", "init", "initialize"]


def _constructor(graph, class_id: str) -> tuple[str, int] | None:
    """(id, caller count) of the class's constructor that has callers, else None."""
    rows = graph.ro_query(
        "MATCH (c:Entity {id: $id})-[:HAS_METHOD|HAS_FUNCTION]->(m) "
        "WHERE m.name IN $names OR m.name = c.name OR 'Constructor' IN labels(m) "
        "OPTIONAL MATCH (x)-[:CALLS]->(m) WITH m, count(DISTINCT x) AS n WHERE n > 0 "
        "RETURN m.id, n ORDER BY n DESC LIMIT 1",
        {"id": class_id, "names": _CTOR_NAMES}, timeout=500,
    ).result_set
    return (rows[0][0], rows[0][1]) if rows else None


def answer(graph, symbols: list[str], paths: list[str], roots: list[Path],
           seen: frozenset[str] | set[str] = frozenset(), deadline: float | None = None) -> tuple[str, str]:
    """(text, key) for the first symbol (else file/dir) the graph knows and `seen` doesn't hold;
    ('', '') if none. `key` -- the node id, else the path -- is what a later search must not repeat.
    `deadline` (time.monotonic()) bounds the caller listing: past it the lead goes out alone, so a
    slow walk over a hot symbol never costs the whole answer."""
    from auryn.core import compact
    from auryn.core import graph_queries as gq

    if symbols:
        rows = graph.ro_query(
            "MATCH (n:Entity) WHERE (n.name IN $names OR n.qualified_name IN $names) "
            "AND NOT n.id STARTS WITH 'extern://' RETURN n LIMIT 40",
            {"names": symbols}, timeout=500,
        ).result_set
        hits = [h for h in compact.make_hits(graph, [(r[0], {}) for r in rows])
                if h.label not in _NOT_SYMBOLS]
        # a name already answered is done: its same-name siblings (another class's `__setitem__`, a
        # test double) are not what a repeat of that search is after
        done = {h.props.get("name") for h in hits if h.id in seen}
        fresh = [h for h in hits if h.id not in seen and h.props.get("name") not in done]
        if fresh:
            def rank(h):
                bare, qn = h.props.get("name"), h.qualified
                first = min((i for i, s in enumerate(symbols)
                             if s in (bare, qn) or qn.endswith("." + s)), default=len(symbols))
                return (first, h.label not in gq.CALLABLE_LABELS, h.test, h.path or "~")

            fresh.sort(key=rank)
            best = fresh[0]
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
            lead = f"[auryn] `{name}` is at {best.location()} ({callers} callers, {callees} callees{more})."
            ctor = None
            with contextlib.suppress(Exception):
                ctor = None if callers or best.label in gq.CALLABLE_LABELS else _constructor(graph, best.id)
            if ctor:  # a class is "called" through its constructor: who builds it is who uses it
                lead = (f"[auryn] `{name}` is at {best.location()} (constructed in {ctor[1]} "
                        f"place(s), tests included{more}).")
            target, n_in, n_out = (ctor[0], ctor[1], 0) if ctor else (best.id, callers, callees)

            def listing_now() -> str:
                return _listing(graph, target, n_in, n_out)

            if deadline is None:
                listing = ""
                with contextlib.suppress(Exception):  # the lead alone still helps
                    listing = listing_now()
            else:
                listing = _with_deadline(listing_now, max(0.0, deadline - time.monotonic()))
            body = f"{lead} From the code graph:\n{listing}\n" if listing else lead + " "
            return (
                body + f"More from Bash: `auryn callers {name} --depth 3` (callers of callers / blast "
                f"radius), `auryn callees {name}`, `auryn path {name} OTHER`; read only the lines the "
                "graph points to."
            ), best.id

    for raw in paths:
        rel = _relative(raw, roots).rstrip("/")
        if not rel or rel == "." or rel in seen:
            continue
        rows = graph.ro_query(
            "MATCH (n:Entity) WHERE n.file_path = $p OR n.path = $p "
            "OR n.file_path ENDS WITH $tail OR n.path ENDS WITH $tail "
            "RETURN coalesce(n.file_path, n.path) LIMIT 1",
            {"p": rel, "tail": "/" + rel}, timeout=500,
        ).result_set
        if rows:
            return (
                f"[auryn] {rows[0][0]} is in the code graph. From Bash: `auryn def NAME` for where a "
                "symbol is, `auryn callers NAME` / `auryn callees NAME` for its calls (file:line, call "
                "code), then read only the lines they point to."
            ), rel
        if not _SOURCE_EXT.search(rel):  # a directory
            n = graph.ro_query(
                "MATCH (n:Entity) WHERE n.file_path STARTS WITH $d OR n.path STARTS WITH $d "
                "RETURN count(DISTINCT coalesce(n.file_path, n.path))",
                {"d": rel + "/"}, timeout=500,
            ).result_set
            if n and n[0][0]:
                return (
                    f"[auryn] {rel}/ has {n[0][0]} indexed files in the code graph. From Bash: "
                    "`auryn def NAME`, `auryn callers NAME`, `auryn callees NAME` (file:line, call code)."
                ), rel
    return "", ""


def _with_deadline(fn, seconds: float, default=""):
    box: list = []

    def run():
        with contextlib.suppress(Exception):
            box.append(fn())

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    return box[0] if box else default


# -- the hook -----------------------------------------------------------------------------------


def pre_tool_use(payload, *, graph_provider=None, budget_s: float = TIME_BUDGET_S) -> str:
    """The JSON to print for one PreToolUse event, or '' for none. Never raises, never blocks:
    the only output is `additionalContext`. `graph_provider(graph_name)` returns a Graph (tests
    inject one); the default talks only to an already-running FalkorDB."""
    try:
        return _pre_tool_use(payload, graph_provider or _live_graph, budget_s)
    except Exception:
        return ""


def _pre_tool_use(payload, graph_provider, budget_s: float) -> str:
    if not isinstance(payload, dict):
        return ""
    tool, tool_input = payload.get("tool_name"), payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return ""
    used_auryn = tool.startswith("mcp__auryn__")
    terms = None if used_auryn else search_terms(tool, tool_input)
    if not used_auryn and (terms is None or not (terms[0] or terms[1])):
        return ""  # not a search, or nothing to look up: touch no state

    session = str(payload.get("session_id") or "unknown")
    agent = str(payload.get("agent_id") or "main")
    cwd = Path(str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()))
    with _session_state(session) as state:
        me = _agent_state(state, agent)
        if used_auryn:
            me["used"] = True  # recorded for the record; answers keep coming (they're information)
            return ""
        if (me["answers"] >= MAX_ANSWERS_PER_AGENT or me["tries"] >= MAX_TRIES_PER_AGENT
                or state["nudges"] >= MAX_NUDGES_PER_SESSION or state.get("graph") == ""):
            return ""
        if "graph" not in state:
            from auryn.core.session_hook import graph_name_for

            state["graph"] = graph_name_for(cwd) or ""
            state["cwd"] = str(cwd)
        if not state["graph"]:
            return ""
        me["tries"] += 1
        graph_name = state["graph"]
        seen = frozenset(me["seen"])

    from auryn.core.session_hook import repo_roots

    deadline = time.monotonic() + budget_s * 0.8  # the listing's share; the rest is the lead's margin

    def lookup() -> tuple[str, str]:
        graph = graph_provider(graph_name)
        if graph is None:
            return "", ""
        return answer(graph, terms[0], terms[1], repo_roots(cwd), seen, deadline)

    text, key = _with_deadline(lookup, budget_s, default=("", ""))
    if not text:
        return ""
    with _session_state(session) as state:  # re-check: a parallel subagent may have used the cap
        me = _agent_state(state, agent)
        if (me["answers"] >= MAX_ANSWERS_PER_AGENT or key in me["seen"]
                or state["nudges"] >= MAX_NUDGES_PER_SESSION):
            return ""
        me["answers"] += 1
        me["seen"].append(key)
        state["nudges"] += 1
    return json.dumps({"hookSpecificOutput": {"hookEventName": HOOK_EVENT, "additionalContext": text}})


def _agent_state(state: dict, agent: str) -> dict:
    """The agent's slot in the session state, with every field present (a state file written by an
    earlier version carries `nudged` instead of `answers` and no `seen`)."""
    me = state["agents"].setdefault(agent, {})
    me.setdefault("answers", 1 if me.get("nudged") else 0)
    me.setdefault("tries", 0)
    me.setdefault("used", False)
    if not isinstance(me.get("seen"), list):
        me["seen"] = []
    return me


def main() -> int:
    """Entry point for `auryn hook pre-tool-use`: prints at most one JSON line, always exits 0."""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw.strip() else None
    except Exception:
        payload = None
    out = pre_tool_use(payload)
    if out:
        with contextlib.suppress(Exception):
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    return 0
