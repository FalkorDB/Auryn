"""MCP server exposing curated, bounded, evidence-backed tools over the FalkorDB
code graphs on one instance -- the "Agent Access Layer" of the Auryn project.

Every *query* tool is read-only by construction (it calls straight into
core/graph_queries.py, which only ever issues Graph.ro_query()); the index tools are
the writes. The server has a DEFAULT graph (chosen at startup via
`auryn mcp --graph-name ...`), but graph selection is per-operation: every tool takes
an optional `graph` argument naming the graph to act on, so one session can query and
index across ALL graphs on the instance without restarting. `use_graph` changes the
default so you don't have to repeat the argument.

The tool set is deliberately shaped for an agent working inside a repository: `ask` answers a
structural question (who calls X, what does Y call, what breaks if X changes, which endpoints
reach X, the path between two symbols) in one call from plain words; the narrower traversal
tools take a symbol name or an id. Traversal answers are compact, budgeted text by default
(core/compact.py) -- one `L<line>  name(signature)` line per node under its file, with the
call-site lines and code that make it citable -- and `format="json"` returns the full records;
`run_cypher` and `get_schema` are the escape hatch for anything else (AURYN_MCP_TOOLS=all).
"""

from __future__ import annotations

import contextlib
import functools
import os
import threading
import time
from typing import Any

import git
import pydantic_core
from falkordb import FalkorDB
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations

from auryn.core import ask as ask_mod
from auryn.core import compact
from auryn.core import surface
from auryn.core import graph_queries as gq
from auryn.core import hooks
from auryn.core import ingest
from auryn.core import lifecycle
from auryn.core import usage
from auryn.core.embeddings import get_embedder, hybrid_search
from auryn.core.graph_client import GraphWriter
from auryn.core.project import resolve_project_root
from auryn.core.sync_lock import sync_lock

INSTRUCTIONS = """\
Code graph of this repo -- query it, don't grep, for structural questions. Four moves: \
(1) FIND a node id: locate(name) or search_code(query). (2) EXPLORE an id with \
related(id, direction, edge_types?, max_depth?) -> the SET of connected nodes (direction \
"in"=points at it: callers, subtypes; "out"=it points at: callees, supertypes; edge_types \
blank=any edge; raise max_depth for transitive), or path_between(a, b). (3) HYDRATE ids: \
get_entities([ids], fields?). (4) AGGREGATE: run_cypher (get_schema first). \
Empty graph? index_repository(path=".").
"""

# The other agent surfaces (core/surface.py; AURYN_SURFACE, for ablation benchmarks).
PROTOTYPE_INSTRUCTIONS = """\
Code graph of this repository -- query it instead of grepping for structural questions. \
Find a node: locate(name) or search_code(query) -> an id. Explore from an id: \
related(id, direction, edge_types?, max_depth?) for the SET of connected nodes (callers/callees \
over CALLS, sub/supertypes over EXTENDS|IMPLEMENTS; edge_types blank=any edge, raise max_depth \
for transitive), or path_between(a, b) for how two nodes connect. Hydrate ids with \
get_entities([ids], fields?); aggregate or anything bespoke with run_cypher (get_schema first). \
Empty graph? index_repository(path=".").
"""
EVIDENCE_INSTRUCTIONS = """\
Code-graph tools over FalkorDB (C, C++, C#, Python, Java, Go, Rust, TS/JS, Ruby, PHP, Kotlin,
Swift, Julia, Bash, PL/SQL). Use them instead of grepping for structural questions: where is X,
who calls X, what does X call, what breaks if X changes, what does this endpoint do.

How to use:
  1. Start with `locate(name=...)` (or `search_code(query=...)` if you don't know the name).
     `locate` results give `file_path`, `line_start`/`line_end` and `signature`; a `search_code`
     hit gives `id`, `qualified_name` and a `snippet` -- call `get_entities([id])` for its full
     record before citing a location.
  2. Pivot on the returned `id`: `related(id, direction, edge_types?, max_depth?)` for the SET of
     connected nodes (direction "in" = callers/subtypes, "out" = callees/supertypes; edge_types
     blank = any edge, e.g. ["CALLS"] or ["EXTENDS","IMPLEMENTS"]; raise max_depth for transitive),
     `path_between(a, b)` for how two nodes connect, `get_entities([ids], fields?)` for the full
     records of ids, and `run_cypher` (after `get_schema`) for aggregates.
  3. Cite the file:line evidence these answers give directly. Open a file only for lines the
     answer doesn't show.
If a query returns nothing, `auryn_status` tells you whether the graph has data (and
`index_repository(path=".")` builds it). Check `truncated` before treating a list as complete.
A `deepening` note means the background deep pass is still landing: re-query before relying on
precise call edges.
"""
_EVIDENCE_DOCS = {
    "locate": "Find symbols by name (case-insensitive substring), optionally by `kind` (Function, Method, Class, ...). Each result has its `id`, `file_path`, `line_start`/`line_end` and `signature` -- cite them directly, and pass the `id` to the other tools. `graph` picks the graph (default: the session default).",
    "who_calls": "Who calls this function/method, within `max_depth` hops (1 = direct). Each edge gives the caller's `file`, every call `lines` and up to 3 `sites` ({line, code}) -- cite these as file:line evidence. `graph` picks the graph (default: the session default).",
    "callees": "What this function/method calls, within `max_depth` hops (1 = direct). Each edge gives the `file`, call `lines` and up to 3 `sites` ({line, code}) in the caller. `graph` picks the graph (default: the session default).",
    "related": "The SET of nodes connected to one node (id or name), each with its hop distance. `direction`: 'in' (nodes pointing AT it -- callers over CALLS, subtypes over EXTENDS/IMPLEMENTS), 'out' (nodes it points at -- callees, supertypes), or 'both'. `edge_types` blank = ANY edge; e.g. ['CALLS'] or ['EXTENDS','IMPLEMENTS']. Raise `max_depth` for transitive. Minimal records -- hydrate with get_entities. `graph` picks the graph (default: the session default).",
    "path_between": "The connecting path between two nodes `from_id` and `to_id` (<= `max_depth` hops) -- does X reach Y, and how. Edge-agnostic by default; `edge_types=['CALLS']` for a pure call chain; `directed=false` ignores arrow direction. `graph` picks the graph (default: the session default).",
    "get_entities": "Full records (or just the `fields` you name) for a LIST of node ids -- the hydrate step after related/locate/search_code/path_between return ids. Omit `fields` for the whole node incl. source. Unknown ids come back in `missing`. `graph` picks the graph (default: the session default).",
    "impact_of": "Blast radius of changing one node over CALLS/DEPENDS_ON/READS/WRITES/REFERENCES. `direction`: 'downstream' (what it could break), 'upstream', or 'both'. `graph` picks the graph (default: the session default).",
    "trace_entrypoint": "Everything an entry point (function, method or APIEndpoint) reaches via CALLS, plus tables read/written. Check `truncated`. `graph` picks the graph (default: the session default).",
    "get_context": "One node, compactly: `file_path`, `line_start`/`line_end`, `signature`, short `doc`, a numbered `preview` of its first lines, and its callers/callees with call sites (file:line + code). Pass `lines='120-160'` to get exactly those numbered source lines instead of opening the file. `graph` picks the graph (default: the session default)."
}
_SURFACE_INSTRUCTIONS = {"combined": INSTRUCTIONS, "prototype": PROTOTYPE_INSTRUCTIONS, "evidence": EVIDENCE_INSTRUCTIONS}

_NOT_FOUND = "no node with id {node_id!r} in graph {graph_name!r} -- call locate() first to find a valid id"

_EMPTY_HINT = (
    "this graph is empty -- call list_graphs() to see the other graphs on this instance, then pass "
    "graph=<name> to any tool (or use_graph(<name>)) to work in one that already holds data"
)
# The same hint when list_graphs/use_graph are hidden by the tool profile (never point an agent at
# a tool it can't see).
_EMPTY_HINT_AGENT = (
    "this graph is empty -- build it with index_repository(path='.'), or pass graph=<name> to query "
    "another graph on this instance"
)

_SNIPPET_CHARS = 280


def _snippet(hit: dict) -> str:
    """A short preview for a search_code hit: the doc if present, else the start of the source,
    trimmed to a preview length. The agent pivots via `id`/`get_context` for the full node."""
    text = (hit.get("doc") or "").strip() or (hit.get("source") or "").strip()
    return text[:_SNIPPET_CHARS]


# Tool profiles (AURYN_MCP_TOOLS). Every advertised tool's definition is sent to the agent on EVERY
# request, so the default exposes only what agents use to answer code questions; the graph-admin
# and escape-hatch tools come back with AURYN_MCP_TOOLS=all.
# The default surface is deliberately SMALL and general (9 tools, each a distinct purpose): find a
# node (locate/search_code), explore its connections (related = the one point->set traversal that
# subsumes who_calls/callees/impact/sub+supertypes; path_between = point->point), hydrate ids
# (get_entities), aggregate/escape (run_cypher), and the vocabulary (get_schema). The older
# call-graph-specific verbs (ask/who_calls/callees/impact_of/trace_entrypoint/get_context) stay
# available under AURYN_MCP_TOOLS=all but aren't advertised -- they're special cases of `related`.
AGENT_TOOLS = frozenset({
    "auryn_status", "index_repository", "locate", "search_code",
    "related", "path_between", "get_entities", "get_schema", "run_cypher",
})
EXTRA_TOOLS = frozenset({
    "list_graphs", "use_graph", "ingest_repository", "impact_of_diff",
    "ask", "who_calls", "callees", "impact_of", "trace_entrypoint", "get_context",
})
TOOL_PROFILES = {"agent": AGENT_TOOLS, "all": AGENT_TOOLS | EXTRA_TOOLS}
TOOLS_ENV = "AURYN_MCP_TOOLS"


def tool_profile(name: str | None = None) -> frozenset[str]:
    """The tool names a profile exposes: `name`, else $AURYN_MCP_TOOLS, else "agent". An unknown
    profile name raises (a typo must not silently hide or expose tools)."""
    name = (name or os.environ.get(TOOLS_ENV) or "agent").strip().lower()
    if name not in TOOL_PROFILES:
        raise ValueError(f"{TOOLS_ENV}={name!r} is not a tool profile; use one of {sorted(TOOL_PROFILES)}")
    return TOOL_PROFILES[name]


def create_server(client: FalkorDB, graph_name: str, tools: str | None = None, *, embed: str | None = None) -> MCPServer:
    """Builds the MCP server with a DEFAULT binding to `graph_name` on `client`.

    Graph selection is per-operation: every tool takes an optional `graph` argument naming the
    graph to act on, so one session can query and index across ALL graphs on the instance. `graph`
    omitted -> the session default (initially `graph_name`, changeable with `use_graph`). Graph
    handles are created lazily and cached (a Graph is a thin wrapper, so this just avoids rebuilding
    it per call).

    `embed` overrides the post-ingest embedding mode for this server's index/ingest tools (see
    ingest._maybe_embed). The CLI passes "inline" when the server was started against an explicit
    `--host` -- an ad-hoc connection the background embed daemon (which reconnects via the
    *configured* backend) couldn't reach, so those ingests must embed inline."""
    default_name = graph_name
    graphs: dict[str, Any] = {default_name: client.select_graph(default_name)}
    state = {"name": default_name}  # the session default; use_graph mutates it

    surface.validate()
    mode = surface.current()
    server = MCPServer(name="auryn", instructions=_SURFACE_INSTRUCTIONS[mode], version="0.2.0")
    exposed = tool_profile(tools)
    if not surface.has_ask():
        exposed = exposed - {"ask"}

    def _doc(name: str) -> str | None:
        """#791's own description for `name` on the evidence surface; else the docstring."""
        return _EVIDENCE_DOCS.get(name) if mode == "evidence" else None
    graph_listing_hint = ("call list_graphs() to see what's available" if "list_graphs" in exposed
                          else "check the graph name (AURYN_MCP_TOOLS=all adds list_graphs)")
    empty_hint = _EMPTY_HINT if "list_graphs" in exposed else _EMPTY_HINT_AGENT

    read_only = ToolAnnotations(read_only_hint=True)
    writes = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True)

    def _handle(name: str):
        g = graphs.get(name)
        if g is None:
            g = graphs[name] = client.select_graph(name)
        return g

    def _read_graph(name: str | None) -> tuple[Any, str]:
        """The graph a READ acts on: the session default, or an explicit graph that must already
        exist -- an unknown name raises (a typo can't masquerade as an empty graph)."""
        if name is None:
            name = state["name"]
        elif name != state["name"] and name not in graphs and name not in set(client.list_graphs()):
            raise ValueError(f"no graph named {name!r} on this instance -- {graph_listing_hint}")
        return _handle(name), name

    def _write_graph(name: str | None) -> tuple[Any, str]:
        """The graph a WRITE acts on. Unlike a read, an unknown name is allowed -- indexing into it
        CREATES it, so an agent can build an isolated graph without launching a separate server."""
        name = name or state["name"]
        return _handle(name), name

    def _cached_embedder():
        """The query embedder, loaded once per server process (the model load is expensive) and
        reused across search_code calls. Construction is lazy (no model download until embed)."""
        if "embedder" not in state:
            state["embedder"] = get_embedder()
        return state["embedder"]

    def _deepening(g) -> dict | None:
        """A note when any Project is still at depth="fast": call resolution is name-based, so deep-only
        edges (trait/generic dispatch, untyped-receiver and cross-module/crate calls) may be missing.
        With deep analysis async by default a fast project usually has a deep pass (jedi / Roslyn /
        rust-analyzer) still landing -- but "fast" is ALSO the final depth when deep is disabled or its
        tool is unavailable, so the note names the state and lets the agent poll rather than promising a
        pass is inbound. Returns None once every two-phase project is "deep" (single-phase projects set no
        depth, so they never trip this). This is what tells an agent a who_calls/impact result might be
        incomplete."""
        try:
            rows = g.ro_query("MATCH (p:Project) WHERE p.depth = 'fast' RETURN DISTINCT p.name").result_set
        except Exception:
            return None  # a malformed/empty graph must never break a read
        pending = sorted({str(r[0]) for r in rows if r and r[0] is not None})
        if not pending:
            return None
        return {"depth": "fast", "projects": pending,
                "note": "these projects are at 'fast' depth: call resolution is name-based, so deep-only "
                        "edges (trait/generic dispatch, untyped-receiver and cross-module/crate calls) may "
                        "be missing. With deep analysis async by default this usually means a deep pass is "
                        "still landing -- poll auryn_status until depth is 'deep'. If deep is disabled or "
                        "unavailable here, 'fast' is the final depth."}

    def _attach_deepening(g, out: dict, note_before: dict | None) -> dict:
        """Attach the deepening note to a call-resolution-dependent result, closing the TOCTOU in BOTH
        directions around the traversal. `note_before` is _deepening(g) snapshotted BEFORE the traversal:
        it catches a project that was shallow when the traversal read it even if a deep pass has since
        landed (a conservative, still-correct note). If that was clean -- every project looked deep -- we
        re-check AFTER the traversal too, because a concurrent resync could have downgraded a project to
        "fast" between the snapshot and the traversal, and we'd otherwise hand back a shallow result with
        no warning. The re-check costs one extra (cheap, Project-only) read, and only in the steady
        all-deep state; while anything is still deepening, note_before already carries the note."""
        note = note_before if note_before is not None else _deepening(g)
        if note is not None:
            out["deepening"] = note
        return out

    def _json(payload: dict[str, Any]) -> CallToolResult:
        """The full-record view (`format="json"`): the JSON text these tools return, plus the dict
        as structuredContent for clients that read it."""
        text = pydantic_core.to_json(payload, fallback=str, indent=2).decode()
        return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=payload)

    def _check_format(fmt: str | None) -> bool:
        """True for the JSON view, False for compact text; anything else is an error. No value
        means the surface's default (JSON on the evidence surface)."""
        fmt = fmt or surface.default_format()
        if fmt not in ("text", "json"):
            raise ValueError(f'format must be "text" or "json", got {fmt!r}')
        return fmt == "json"

    def _node_ref(g, gname: str, ref: str, *, prefer_callable: bool = True) -> tuple[str | None, dict | None]:
        """An id or a name -> (node id, None), or (None, payload listing the candidates) when the
        name is ambiguous. Unknown references raise, so they surface as tool errors."""
        try:
            pool, total = compact.resolve_hits(g, ref, prefer_callable=prefer_callable)
        except compact.SymbolNotFound as e:
            raise ValueError(f"{e} (graph {gname!r})") from None
        if len(pool) == 1:
            return pool[0].id, None
        return None, {
            "graph": gname, "ambiguous": ref, "matches": total,
            "candidates": [
                {"id": h.id, "label": h.label, "qualified_name": h.qualified, "location": h.location()}
                for h in pool[:25]
            ],
            "hint": "call again with one candidate's id or qualified_name",
        }

    def _text(g, note_before: dict | None, fn, *args, **kwargs) -> str:
        """A compact-text answer, with the deepening note (see _attach_deepening) as a last line."""
        try:
            text = fn(*args, **kwargs)
        except compact.SymbolNotFound as e:
            raise ValueError(str(e)) from None
        note = note_before if note_before is not None else _deepening(g)
        if note is not None:
            text += (f"\nnote: {', '.join(note['projects'])} still at 'fast' depth -- calls through dynamic "
                     "dispatch may be missing until the deep pass lands; re-query to confirm.")
        return text

    def tool(annotations: ToolAnnotations, op: str, **tool_kwargs):
        """Register a tool AND record each call as a usage event (core/usage.py) -- so every graph
        access is counted by operation type. `tool_kwargs` (e.g. `title=`) pass through to the MCP
        registration. Defined here (not in usage.py) so functools.wraps + the MCP server's
        signature/return-hint introspection resolve against this module's globals
        (`from __future__ import annotations` makes the tool hints strings). Recording is
        best-effort and never affects the tool's result. The recorded graph is the one the call
        actually acted on (from the result's `graph` key), not necessarily the session default."""
        register = server.tool(annotations=annotations, **tool_kwargs)

        def decorate(fn):
            if fn.__name__ not in exposed:
                return fn  # hidden by the tool profile: defined, never registered/advertised
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                start = time.monotonic()
                status, error, result = "ok", None, None
                try:
                    result = fn(*args, **kwargs)
                    return result
                except Exception as e:
                    status, error = "error", f"{type(e).__name__}: {e}"
                    raise
                finally:
                    payload = result.structured_content if isinstance(result, CallToolResult) else result
                    eff = payload["graph"] if isinstance(payload, dict) and isinstance(payload.get("graph"), str) else (
                        kwargs.get("graph") or state["name"])
                    usage.record_call(
                        graph=eff, tool=fn.__name__, op=op, status=status,
                        duration_ms=(time.monotonic() - start) * 1000, result=payload, error=error,
                    )

            return register(wrapper)

        return decorate

    # -- discovery / indexing ------------------------------------------------------

    @tool(read_only, "read")
    def auryn_status(graph: str | None = None) -> dict[str, Any]:
        """Does the graph have data? Node counts and the indexed `projects`. Only needed if a query comes back empty."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the read, so a deep pass landing mid-call keeps the note
        status = gq.graph_status(g)
        out = {"graph": gname, **status}
        if not status.get("has_data"):
            out["hint"] = empty_hint
        return _attach_deepening(g, out, deepening)  # surface whether a background deep pass is still landing

    @tool(read_only, "read")
    def list_graphs() -> dict[str, Any]:
        """Every graph on this instance with the repositories each holds; `current` is the session default. Co-locate related repos in one graph so cross-repo calls resolve."""
        return gq.graphs_overview(client, current=state["name"])

    @tool(read_only, "read")
    def use_graph(name: str) -> dict[str, Any]:
        """Set the session default graph to an existing `name` (saves passing `graph=` on every call). Changes nothing in any graph."""
        if name not in graphs and name not in set(client.list_graphs()):
            raise ValueError(
                f"no graph named {name!r} on this instance -- call list_graphs() to see what's available"
            )
        state["name"] = name
        return {"graph": name, "default": True, **gq.graph_status(_handle(name))}

    @tool(writes, "write")
    def index_repository(
        path: str = ".", project_name: str | None = None, deep: str = "async", graph: str | None = None
    ) -> dict[str, Any]:
        """Build or update the graph for a LOCAL directory (`path`, default '.'); re-running applies only the delta. `graph=` adds a related repo to the same graph or isolates it under a new name. `deep`: 'async' (default), 'inline' or 'off'. Wires the install-time resync trigger (`resync`)."""
        g, gname = _write_graph(graph)
        # Its turn among this repo's hook / watcher syncs, which write the same project subgraph
        # (core/sync_lock.py).
        with contextlib.ExitStack() as turn:
            turn.enter_context(sync_lock(resolve_project_root(path), queue_one=False))
            others = ingest.deep_threads()  # other repos' background deep passes, still running
            # An ad-hoc (`--host`) server connection is one a detached daemon may not match (embed is
            # forced inline for the same reason) -> deepen inline rather than queue a job it can't reach.
            _deep = "inline" if deep == "async" and embed == "inline" else deep
            try:
                report = ingest.ingest_directory(GraphWriter(g), path, project_name=project_name, deep=_deep, embed=embed)
            finally:
                if _deep == "background":
                    # That pass still writes the subgraph after this call has answered: a thread
                    # takes the lock over, waits for this call's pass (not the others') and only
                    # then releases it.
                    for thread in ingest.deep_threads():
                        if thread not in others:
                            turn.callback(thread.join)
                    threading.Thread(target=turn.pop_all().close, name="unlock-after-deep", daemon=True).start()
        # Shared with the CLI (lifecycle.wire_trigger) so the MCP can't skip the registry/hook
        # setup the CLI does -- honours the install-time [resync].trigger choice.
        resync = lifecycle.wire_trigger(str(resolve_project_root(path)), gname, project_name)
        return {"graph": gname, "resync": resync, **report.to_dict()}

    @tool(writes, "write")
    def ingest_repository(
        repo_uri: str, ref: str | None = None, project_name: str | None = None,
        deep: str = "async", graph: str | None = None
    ) -> dict[str, Any]:
        """Like `index_repository` but clones a git `repo_uri` first (`ref` picks a branch/tag/commit); `deep` works the same. Only a local path gets commit/save resync."""
        g, gname = _write_graph(graph)
        _deep = "inline" if deep == "async" and embed == "inline" else deep  # ad-hoc -> daemon can't reach
        try:
            report = ingest.ingest_repository(GraphWriter(g), repo_uri, ref=ref, project_name=project_name, deep=_deep, embed=embed)
        except git.GitCommandError as e:
            raise ValueError(f"couldn't access git repository {repo_uri!r}: {e}") from e
        # Parity with the CLI: wire the resync trigger onto a local checkout when the URI is one;
        # a remote clone-to-cache has no working tree to attach hooks/watcher to.
        local_dir = str(resolve_project_root(repo_uri)) if hooks.is_git_repo(repo_uri) else None
        resync = lifecycle.wire_trigger(local_dir, gname, project_name)
        return {"graph": gname, "resync": resync, **report.to_dict()}

    # -- lookup --------------------------------------------------------------------

    @tool(read_only, "read", structured_output=False, description=_doc("locate"))
    def locate(
        name: str, kind: str | None = None, limit: int = 20, include_tests: bool = False,
        budget: int = compact.DEFAULT_BUDGET, format: str | None = None, graph: str | None = None,
    ) -> Any:
        """Find symbols by name (substring; exact names first), optionally by `kind` (Function, Method, Class, ...). Text: `L<line>  name(signature)` under each file; `format="json"` adds ids and line ranges. For meaning, use search_code."""
        g, gname = _read_graph(graph)
        if _check_format(format):
            return _json({"graph": gname, "name": name, "kind": kind, "results": gq.locate_nodes(g, kind, name, limit)})
        return _text(g, None, compact.locate, g, name, kind, limit, include_tests=include_tests, budget=budget)

    @tool(read_only, "read")
    def search_code(query: str, k: int = 10, mode: str = "hybrid", graph: str | None = None) -> dict[str, Any]:
        """Find code by meaning or keywords when you don't know the name (`mode`: hybrid/semantic/lexical). Results carry `id`, `qualified_name` and a `snippet`. Semantic modes need `auryn embed`."""
        g, gname = _read_graph(graph)
        writer = GraphWriter(g)
        rp = ("name", "qualified_name", "doc", "source")
        mode = (mode or "hybrid").lower()
        try:
            if mode == "lexical":
                hits = writer.fulltext_search(query, k, return_properties=rp)
            elif mode == "semantic":
                hits = writer.knn_search(_cached_embedder().embed_query(query), k, return_properties=rp)
            else:  # hybrid (default) -- degrades to lexical/vector internally if one ranker is down
                mode = "hybrid"
                try:
                    embedder = _cached_embedder()
                except Exception:  # model can't even be constructed -> lexical-only hybrid
                    embedder = None
                hits = hybrid_search(writer, embedder, query, k, return_properties=rp)
        except Exception as e:  # e.g. semantic mode with the model unavailable -> degrade, don't crash
            return {
                "graph": gname, "query": query, "mode": mode, "results": [],
                "hint": f"search unavailable: {type(e).__name__}: {e}. Try mode='lexical', or locate().",
            }
        results = [
            {
                "id": h["id"], "kind": h.get("kind"),
                "name": h.get("name"), "qualified_name": h.get("qualified_name"),
                "score": h.get("score"), "snippet": _snippet(h),
            }
            for h in hits
        ]
        out = {"graph": gname, "query": query, "mode": mode, "results": results}
        if not results:
            out["hint"] = (
                "no results -- build the index with `auryn embed` (hybrid/semantic need it), "
                "or fall back to locate()."
            )
        return out

    @tool(read_only, "read", description=_doc("get_context"))
    def get_context(node_id: str, lines: str | None = None, graph: str | None = None) -> dict[str, Any]:
        """One symbol (id or name), compactly: location, signature, short doc, a numbered preview, and callers/callees with call sites. `lines='120-160'` returns exactly those numbered source lines."""
        g, gname = _read_graph(graph)
        node_id, ambiguous = _node_ref(g, gname, node_id, prefer_callable=False)
        if ambiguous:
            return ambiguous
        # context_view's non-call neighbours are per-edge-type capped (graph_queries._context_neighbors):
        # a hot File can have thousands of CHANGED commits (and Git nodes carry big text), which would
        # otherwise flood the window and crowd out structural neighbors.
        deepening = _deepening(g)  # snapshot before the read (see _attach_deepening)
        result = gq.context_view(g, node_id, lines)
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=node_id, graph_name=gname))
        # get_context's callers/callees can be incomplete at `fast` depth exactly like who_calls/
        # callees, so it must carry the same deepening warning -- else an empty list reads as complete.
        return _attach_deepening(g, {"graph": gname, **result}, deepening)

    @tool(read_only, "read")
    def get_schema(graph: str | None = None) -> dict[str, Any]:
        """The graph's labels, edge types, `(From)-[TYPE]->(To)` patterns and property keys -- read before writing `run_cypher`."""
        g, gname = _read_graph(graph)
        return {"graph": gname, **gq.graph_schema(g)}

    # -- call graph ----------------------------------------------------------------

    @tool(read_only, "read", structured_output=False)
    def ask(query: str, budget: int = compact.DEFAULT_BUDGET, graph: str | None = None) -> str:
        """One call for a structural question, in plain words or a symbol: "who calls parse_config", "what does Foo.run call", "what breaks if save_user changes", "which endpoints reach run_completion", "path from a to b", "trace POST /graphs/{id}". Compact text capped at `budget` tokens, with call-site lines and code."""
        g, _gname = _read_graph(graph)
        return _text(g, _deepening(g), ask_mod.ask, g, query, budget)

    @tool(read_only, "read", structured_output=False, description=_doc("who_calls"))
    def who_calls(
        node_id: str, max_depth: int = gq.DEFAULT_CALL_DEPTH, include_tests: bool = False,
        budget: int = compact.DEFAULT_BUDGET, format: str | None = None, graph: str | None = None,
    ) -> Any:
        """Callers of a function/method (id or name), up to `max_depth` hops. Text lists each caller under its file with call-site lines and code: cite them. `format="json"` for full records."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the traversal (see _attach_deepening)
        if not _check_format(format):
            return _text(g, deepening, compact.calls, g, node_id, "callers", max_depth,
                         include_tests=include_tests, budget=budget)
        node_id, ambiguous = _node_ref(g, gname, node_id)
        if ambiguous:
            return _json(ambiguous)
        result = gq.callers(g, node_id, max_depth)
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=node_id, graph_name=gname))
        return _json(_attach_deepening(g, {"graph": gname, **result}, deepening))

    @tool(read_only, "read", structured_output=False, description=_doc("callees"))
    def callees(
        node_id: str, max_depth: int = gq.DEFAULT_CALL_DEPTH, include_tests: bool = False,
        budget: int = compact.DEFAULT_BUDGET, format: str | None = None, graph: str | None = None,
    ) -> Any:
        """What a function/method (id or name) calls, up to `max_depth` hops, with the line and code of each call. `format="json"` for full records."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the traversal (see _attach_deepening)
        if not _check_format(format):
            return _text(g, deepening, compact.calls, g, node_id, "callees", max_depth,
                         include_tests=include_tests, budget=budget)
        node_id, ambiguous = _node_ref(g, gname, node_id)
        if ambiguous:
            return _json(ambiguous)
        result = gq.callees(g, node_id, max_depth)
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=node_id, graph_name=gname))
        return _json(_attach_deepening(g, {"graph": gname, **result}, deepening))

    @tool(read_only, "read", description=_doc("path_between"))
    def path_between(
        from_id: str,
        to_id: str,
        max_depth: int = 8,
        directed: bool = True,
        edge_types: list[str] | None = None,
        graph: str | None = None,
    ) -> dict[str, Any]:
        """The connecting path between TWO specific nodes (ids or names): does X reach Y, and how. Edge-agnostic by default; `edge_types=['CALLS']` restricts to a call chain, `directed=false` ignores direction. For the SET of things connected to ONE node, use related."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the traversal (see _attach_deepening)
        ids = []
        for ref in (from_id, to_id):
            node, ambiguous = _node_ref(g, gname, ref, prefer_callable=False)
            if ambiguous:
                return ambiguous
            ids.append(node)
        from_id, to_id = ids
        result = gq.shortest_path(g, from_id, to_id, max_depth, directed, edge_types)
        if result is None:
            raise ValueError("one of the endpoint ids doesn't exist -- call locate() first")
        return _attach_deepening(g, {"graph": gname, **result}, deepening)

    @tool(read_only, "read")
    def related(
        node_id: str,
        direction: str = "in",
        edge_types: list[str] | None = None,
        max_depth: int = 1,
        limit: int = gq.DEFAULT_TRAVERSAL_LIMIT,
        graph: str | None = None,
    ) -> dict[str, Any]:
        """The SET of nodes connected to ONE node (id or name), each with its hop distance -- the general traversal that covers callers/callees, subtypes/supertypes and change-impact. `direction`: "in" = nodes pointing AT it (callers, subtypes, what-breaks-if-it-changes); "out" = nodes it points at (callees, supertypes). `edge_types` blank = ANY edge; ["CALLS"] = calls, ["EXTENDS","IMPLEMENTS"] = type hierarchy. Raise `max_depth` for TRANSITIVE (e.g. all subtypes). Returns minimal records -- hydrate ids with get_entities."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the traversal (see _attach_deepening)
        node_id, ambiguous = _node_ref(g, gname, node_id, prefer_callable=False)
        if ambiguous:
            return ambiguous
        result = gq.related(g, node_id, direction, edge_types, max_depth, limit)
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=node_id, graph_name=gname))
        return _attach_deepening(g, {"graph": gname, **result}, deepening)

    @tool(read_only, "read")
    def get_entities(ids: list[str], fields: list[str] | None = None, graph: str | None = None) -> dict[str, Any]:
        """Full records (or just the `fields` you name) for a LIST of node ids -- the hydrate step after related / locate / search_code / path_between hand back ids. Omit `fields` for the whole node incl. source; pass e.g. ["signature","file_path","doc"] for a lean subset. Unknown ids come back in `missing`."""
        g, gname = _read_graph(graph)
        return {"graph": gname, **gq.get_entities(g, ids, fields)}

    @tool(read_only, "read", structured_output=False, description=_doc("impact_of"))
    def impact_of(
        node_id: str,
        direction: str = "downstream",
        max_depth: int = gq.DEFAULT_MAX_DEPTH,
        edge_types: list[str] | None = None,
        limit: int = gq.DEFAULT_TRAVERSAL_LIMIT,
        include_tests: bool = False,
        budget: int = compact.DEFAULT_BUDGET,
        format: str | None = None,
        graph: str | None = None,
    ) -> Any:
        """Change impact over CALLS/DEPENDS_ON/READS/WRITES/REFERENCES, up to `max_depth` hops. `direction`: "upstream" (what reaches X: what breaks if X changes), "downstream" (what X reaches) or "both". `node_id`: id or name."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the traversal (see _attach_deepening)
        if not _check_format(format):
            return _text(g, deepening, compact.impact, g, node_id, direction, max_depth, edge_types,
                         include_tests=include_tests, budget=budget, limit=limit)
        node_id, ambiguous = _node_ref(g, gname, node_id)
        if ambiguous:
            return _json(ambiguous)
        result = gq.impact_of(g, node_id, direction, max_depth, edge_types, limit)
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=node_id, graph_name=gname))
        return _json(_attach_deepening(g, {"graph": gname, **result}, deepening))

    @tool(read_only, "read", title="What will this change break?")
    def impact_of_diff(
        base: str | None = None,
        head: str | None = None,
        diff: str | None = None,
        max_depth: int = 4,
        graph: str | None = None,
    ) -> dict[str, Any]:
        """Blast radius of a whole diff: a git range (`base`/`head`), raw `diff` text, or (omit all) the uncommitted changes. Returns changed symbols, callers, endpoints and tests reached."""
        from auryn.core import impact as impact_mod

        g, gname = _read_graph(graph)
        if diff is None:
            repo = str(resolve_project_root())
            try:
                diff = impact_mod.git_diff(repo, base, head)
            except Exception as e:
                return {"graph": gname, "error": f"couldn't compute git diff in {repo}: {type(e).__name__}: {e}"}
        changed, _deleted = impact_mod.parse_unified_diff(diff)
        if not changed:
            return {"graph": gname, "base": base, "head": head,
                    "changed_symbols": [], "impact": {"total_affected": 0},
                    "hint": "empty diff -- nothing changed in the given range."}
        report = impact_mod.impact_of_diff(g, changed, max_depth=max_depth)
        return {"graph": gname, "base": base, "head": head, **report}

    @tool(read_only, "read", title="Trace an entry point end-to-end", structured_output=False,
          description=_doc("trace_entrypoint"))
    def trace_entrypoint(
        entry_id: str, max_depth: int | None = None, limit: int = gq.DEFAULT_TRAVERSAL_LIMIT,
        include_tests: bool = False, budget: int = compact.DEFAULT_BUDGET, format: str | None = None,
        graph: str | None = None,
    ) -> Any:
        """Everything an entry point (function, method or APIEndpoint; id or name) reaches via CALLS, across HTTP seams, plus the tables read or written."""
        g, gname = _read_graph(graph)
        deepening = _deepening(g)  # snapshot before the traversal (see _attach_deepening)
        if not _check_format(format):
            return _text(g, deepening, compact.trace, g, entry_id, max_depth, limit,
                         include_tests=include_tests, budget=budget)
        entry_id, ambiguous = _node_ref(g, gname, entry_id, prefer_callable=False)
        if ambiguous:
            return _json(ambiguous)
        result = gq.trace_entrypoint(g, entry_id, max_depth, limit)
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=entry_id, graph_name=gname))
        return _json(_attach_deepening(g, {"graph": gname, **result}, deepening))

    # -- escape hatch --------------------------------------------------------------

    @tool(read_only, "read")
    def run_cypher(query: str, graph: str | None = None) -> dict[str, Any]:
        """Run any READ-ONLY Cypher query; returns {nodes, edges} plus `columns`/`rows`. Call `get_schema` first."""
        g, gname = _read_graph(graph)
        # lean graph-view nodes so `MATCH (c:GitCommit) RETURN c` can't flood the window with
        # commit messages / changed_files; the tabular `rows` are already lean.
        return {"graph": gname, **gq.run_read_query(g, query, lean=True)}

    return server
