"""MCP server exposing curated, bounded, evidence-backed tools over the FalkorDB
code graphs on one instance -- the "Agent Access Layer" of the Auryn project.

Every *query* tool is read-only by construction (it calls straight into
core/graph_queries.py, which only ever issues Graph.ro_query()); the index tools are
the writes. The server has a DEFAULT graph (chosen at startup via
`auryn mcp --graph-name ...`), but graph selection is per-operation: every tool takes
an optional `graph` argument naming the graph to act on, so one session can query and
index across ALL graphs on the instance without restarting. `use_graph` changes the
default so you don't have to repeat the argument.

The default tool set is deliberately small and general, shaped around three question shapes:
find a node (`locate` by name, `search_code` by meaning), explore from its id (`related` -- the
one point->set traversal: calls by default, any edge types you name, covering callers/callees,
sub/supertypes and change-impact; `path_between` for how two specific nodes connect), and hydrate ids
(`get_entities`). `get_schema` + `run_cypher` cover aggregates and anything bespoke. The
natural-language `ask` is added by AURYN_MCP_TOOLS=ask, and the graph-admin tools by AURYN_MCP_TOOLS=all.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import inspect
import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

import git
import pydantic_core
from falkordb import FalkorDB
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import ListRoots, Resolve
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, ListRootsRequest, ListRootsResult, TextContent, ToolAnnotations
from mcp_types.version import is_version_at_least
from redis.exceptions import ResponseError

from auryn.core import ask as ask_mod
from auryn.core import compact
from auryn.core import deep_tools
from auryn.core import graph_queries as gq
from auryn.core import hooks
from auryn.core import ingest
from auryn.core import lifecycle
from auryn.core import remote_guard
from auryn.core import usage
from auryn.core.app_config import VALID_TRIGGERS, get_repo
from auryn.core.embeddings import configured_model, embedder_identity, get_embedder, hybrid_search
from auryn.core.graph_client import GraphWriter
from auryn.core.project import default_graph_name, repo_graph_name, resolve_project_root
from auryn.core.session_hook import graph_name_for
from auryn.core.sync_lock import sync_lock

logger = logging.getLogger(__name__)

INSTRUCTIONS = """\
Auryn codegraph of this repo -- query it, don't grep, for structural questions. Four moves: \
(1) FIND a node id: locate(name) or search_code(query). (2) EXPLORE an id with \
related(node_id, direction, edge_types?, max_depth?) -> the SET of connected nodes (direction \
"in"=points at it: callers, subtypes; "out"=it points at: callees, supertypes; edge_types \
blank=calls and other uses, or name some e.g. ["CALLS"], ["IMPORTS"]; raise max_depth for transitive), or path_between(a, b). (3) HYDRATE ids: \
get_entities([ids], fields?). (4) AGGREGATE: run_cypher (get_schema first). \
Empty graph? index_repository(path=".").
"""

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

_NO_FOLDER = (
    "no project folder is open in this session, so there is no current repository -- pass an absolute "
    "`path` to index_repository, then that graph's name as graph=<name>"
)

_SNIPPET_CHARS = 280
# keys whose value is an entity id in a structured result (what scopes the deepening note)
_ID_KEYS = frozenset({"id", "node_id", "project_id", "from_id", "to_id", "center"})
# where an id (or an id embedded in a synthesized one) starts: `pyapi://python://demo/m/app.func.f()#GET:/x`
_ID_START = re.compile(r"(?<![\w+.-])[A-Za-z][\w+.-]*://")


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
# subsumes callers/callees/impact/sub+supertypes; path_between = point->point), hydrate ids
# (get_entities), aggregate/escape (run_cypher), and the vocabulary (get_schema). The
# natural-language `ask` (AURYN_MCP_TOOLS=ask) and the graph-admin/escape tools (AURYN_MCP_TOOLS=all,
# which has `ask` too) aren't advertised by default. (The old call-graph verbs -- who_calls/callees/impact_of/trace_entrypoint/
# get_context -- were removed: each was a strict special case of `related`/`path_between`.)
AGENT_TOOLS = frozenset({
    "auryn_status", "index_repository", "locate", "search_code",
    "related", "path_between", "get_entities", "get_schema", "run_cypher",
})
EXTRA_TOOLS = frozenset({
    "list_graphs", "use_graph", "ingest_repository", "impact_of_diff", "ask",
    "reachable_cves",
})
# "ask" is what `auryn install` gives Codex and Copilot, whose session note leads with that tool.
TOOL_PROFILES = {"agent": AGENT_TOOLS, "ask": AGENT_TOOLS | {"ask"}, "all": AGENT_TOOLS | EXTRA_TOOLS}
TOOLS_ENV = "AURYN_MCP_TOOLS"


def tool_profile(name: str | None = None) -> frozenset[str]:
    """The tool names a profile exposes: `name`, else $AURYN_MCP_TOOLS, else "agent". An unknown
    profile name raises (a typo must not silently hide or expose tools)."""
    name = (name or os.environ.get(TOOLS_ENV) or "agent").strip().lower()
    if name not in TOOL_PROFILES:
        raise ValueError(f"{TOOLS_ENV}={name!r} is not a tool profile; use one of {sorted(TOOL_PROFILES)}")
    return TOOL_PROFILES[name]


def _uri_path(uri: str) -> str | None:
    """The local path of a `file://` URI, or None. A host is a Windows network share's (`\\\\host\\share`);
    elsewhere another machine's folder has no local path."""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return None
    if parts.netloc in ("", "localhost"):
        return url2pathname(parts.path)
    return url2pathname(f"//{parts.netloc}{parts.path}") if os.name == "nt" else None


async def _open_folders(ctx: Context) -> ListRoots | ListRootsResult | None:
    """Ask the client which folders the user has open (MCP roots); None from one that can't say."""
    capabilities = ctx.client_capabilities
    if capabilities is None or capabilities.roots is None:
        return None
    if ctx.protocol_version is not None and is_version_at_least(ctx.protocol_version, "2026-07-28"):
        return ListRoots()  # the client sends its answer with the call
    try:  # asked here, not by the SDK, whose error would also refuse a call that names its target
        return await ctx.session.send_request(ListRootsRequest(), ListRootsResult)
    except MCPError as e:
        logger.warning("the client could not list its open folders: %s", e)
        return None


def _local_folders(roots: ListRootsResult | None) -> tuple[Path, ...]:
    """The folders of `roots` that are on this machine, each once."""
    paths = (_uri_path(str(root.uri)) for root in (roots.roots if roots is not None else []))
    return tuple(dict.fromkeys(Path(p).resolve() for p in paths if p is not None and Path(p).is_dir()))


@contextlib.contextmanager
def _repo_turn(root: Path, deep: str) -> Iterator[None]:
    """A turn among the hook / watcher syncs and indexes of the repo at `root`, which write the same
    project subgraph (core/sync_lock.py)."""
    with contextlib.ExitStack() as turn:
        turn.enter_context(sync_lock(root, queue_one=False))
        others = ingest.deep_threads()  # other repos' background deep passes, still running
        try:
            yield
        finally:
            if deep == "background":
                # That pass still writes the subgraph after this call has answered: a thread takes the
                # lock over, waits for this call's pass (not the others') and only then releases it.
                for thread in ingest.deep_threads():
                    if thread not in others:
                        turn.callback(thread.join)
                threading.Thread(target=turn.pop_all().close, name="unlock-after-deep", daemon=True).start()


def create_server(client: FalkorDB, graph_name: str, tools: str | None = None, *, embed: str | None = None,
                  follow_open_folder: bool = False, fixed_graph: bool = False, resync: str | None = None) -> MCPServer:
    """Builds the MCP server with a DEFAULT binding to `graph_name` on `client`.

    Graph selection is per-operation: every tool takes an optional `graph` argument naming the
    graph to act on, so one session can query and index across ALL graphs on the instance. `graph`
    omitted -> the session default (initially `graph_name`, changeable with `use_graph`). Graph
    handles are created lazily and cached (a Graph is a thin wrapper, so this just avoids rebuilding
    it per call).

    `embed` overrides the post-ingest embedding mode for this server's index/ingest tools (see
    ingest._maybe_embed). The CLI passes "inline" when the server was started against an explicit
    `--host` -- an ad-hoc connection the background embed daemon (which reconnects via the
    *configured* backend) couldn't reach, so those ingests must embed inline.

    `follow_open_folder` is for a server its client starts outside any project (see
    project.started_in_plugin_folder): every call asks the client for its open folder, and that folder,
    not `graph_name` and the cwd, is the call's default graph and what a relative `path` is relative to.
    Per call, since one server may answer sessions in several projects. With `fixed_graph` (the user named
    the graph) only the paths follow the folder: `graph_name` stays the default.

    `resync` is the trigger for a repo this server indexes first (None: the install-time choice)."""
    if resync is not None and resync not in VALID_TRIGGERS:
        raise ValueError(f"resync must be one of {', '.join(VALID_TRIGGERS)}, got {resync!r}")
    default_name = graph_name
    graphs: dict[str, Any] = {default_name: client.select_graph(default_name)}
    state: dict[str, Any] = {"name": default_name}  # the session default; use_graph mutates it
    chosen: dict[Path, str] = {}  # with follow_open_folder: what use_graph chose, per open folder
    graph_per_folder = follow_open_folder and not fixed_graph
    open_folders: contextvars.ContextVar[tuple[Path, ...]] = contextvars.ContextVar("open_folders", default=())

    server = MCPServer(name="auryn", instructions=INSTRUCTIONS, version="0.2.0")
    exposed = tool_profile(tools)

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

    def _default_graph() -> str:
        """The graph a call without `graph` acts on."""
        if not graph_per_folder:
            return state["name"]
        return _graph_of(_open_folder())

    def _graph_for(root: Path) -> str:
        """The graph a write of the local `root` acts on without `graph`: the one use_graph chose, or that of
        the open folder `root` is a part of. Any other `root` is another project, with its own graph: a
        repository of its own (inside the folder too), or one that was indexed into a graph of its own."""
        folders = open_folders.get()
        if not graph_per_folder or (len(folders) == 1 and folders[0] in chosen):
            return _default_graph()
        around = [f for f in folders if lifecycle.in_work_tree(root, f)] if get_repo(str(root)) is None else []
        return _graph_of(max(around, key=lambda f: len(f.parts), default=root))

    def _graph_of(folder: Path) -> str:
        """The default graph of an open folder: what use_graph chose for it, else its own."""
        return chosen.get(folder) or _folder_graph(folder)

    def _open_folder() -> Path:
        """The one folder this session has open. With several, the client doesn't say which one the user
        means, and guessing could read or index the wrong project."""
        folders = open_folders.get()
        if not folders:
            raise ValueError(_NO_FOLDER)
        if len(folders) > 1:
            listed = "; ".join(f"{f} (graph={_graph_of(f)!r})" if graph_per_folder else str(f)
                               for f in folders)
            raise ValueError(f"several project folders are open in this session: {listed} -- say which one: pass its "
                             + ("graph=<name>, or its absolute path to a tool that takes a path (index_repository "
                                "builds a missing graph)" if graph_per_folder else "absolute path"))
        return folders[0]

    def _folder_graph(folder: Path) -> str:
        """The graph of a folder: the one it was indexed into itself, else its checkout's, else its own."""
        registered = get_repo(str(folder))
        if registered is not None:
            return repo_graph_name(registered, folder)
        return graph_name_for(folder) or default_graph_name(folder)

    def _trigger(root: Path, asked: str | None = None) -> str | None:
        """The resync trigger to set up for `root` (None: the install-time choice). A repo set up before
        keeps its own: a re-index is no new choice."""
        known = get_repo(str(root))
        return asked or (known.trigger if known is not None else resync)

    def _current_graph() -> str:
        """_default_graph, or the server's own when not exactly one folder is open: for a listing or the usage log."""
        try:
            return _default_graph()
        except ValueError:
            return state["name"]

    def _local(path: str) -> str:
        """`path` as the user means it: a relative one is relative to the open folder."""
        if not follow_open_folder or Path(path).expanduser().is_absolute():
            return path
        return str(_open_folder() / path)

    def _read_graph(name: str | None) -> tuple[Any, str]:
        """The graph a READ acts on: the session default, or an explicit graph that must already
        exist -- an unknown name raises (a typo can't masquerade as an empty graph)."""
        if name is None:
            name = _default_graph()
        elif name != state["name"] and name not in graphs and name not in set(client.list_graphs()):
            raise ValueError(f"no graph named {name!r} on this instance -- {graph_listing_hint}")
        return _handle(name), name

    def _write_graph(name: str | None) -> tuple[Any, str]:
        """The graph a WRITE acts on. Unlike a read, an unknown name is allowed -- indexing into it
        CREATES it, so an agent can build an isolated graph without launching a separate server."""
        name = name or _default_graph()
        return _handle(name), name

    def _cached_embedder():
        """The query embedder, kept per server process (a local model load is expensive) and
        reused across search_code calls. It is resolved the way indexing resolves it (see
        get_embedder: AURYN_EMBED_MODEL, then the `[embeddings]` API in config.toml, then the
        built-in model), and rebuilt when that setting changes -- `auryn embedder set` takes effect
        without restarting the server. Construction is lazy (no model download until embed)."""
        key = embedder_identity()
        if state.get("embedder_key") != key or "embedder" not in state:
            state["embedder"] = get_embedder(configured_model())
            state["embedder_key"] = key
        return state["embedder"]

    def _model_mismatch(writer, gname: str, embedder) -> str | None:
        """Why the graph's vectors can't be searched with `embedder`, or None when they can (see
        worker.model_conflict). Searching anyway would return nothing useful, silently."""
        from auryn.core.embeddings.worker import model_conflict

        try:
            conflict = model_conflict(writer, embedder)
        except Exception as exc:  # noqa: BLE001 -- unknown model: keep keyword results, skip vectors
            # Fail closed: a query vector from another model would fuse unrelated neighbours in.
            return f"the graph's embedding model could not be checked ({type(exc).__name__})."
        if not conflict:
            return None
        return (f"this graph {conflict}, but search uses {embedder.model_id}. Run "
                f"`auryn embed --graph-name {gname} --reembed`, or `auryn embedder set` to match the graph.")

    def _result_ids(payload: Any) -> set[str]:
        """Collect the entity IDs actually returned by structured and compact views."""
        found: set[str] = set()
        stack: list[Any] = [payload]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                for key, value in cur.items():
                    if key in _ID_KEYS and isinstance(value, str) and "://" in value:
                        found.add(value)
                    if isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(cur, list):
                stack.extend(cur)
        return found

    def _fast_projects(g) -> dict[str, tuple[str, str | None]]:
        """Project id -> (name, deep_unavailable reason) for every Project still at depth="fast" (one
        cheap, Project-only read). A deep pass whose tool couldn't run records why on its Project
        (`deep_unavailable`), stamped with the commit it was tried at. Only a reason for the project's
        CURRENT commit means its pass isn't coming: one left from an earlier commit says nothing about
        the pass a re-index may have started since, so it's dropped and the agent keeps polling."""
        try:
            rows = g.ro_query(
                "MATCH (p:Project) WHERE p.depth = 'fast' "
                "RETURN p.id, p.name, p.deep_unavailable, p.deep_unavailable_sha = p.commit_sha"
            ).result_set
        except Exception:
            return {}  # a malformed/empty graph must never break a read
        return {str(pid): (str(name), str(reason) if reason and current is True else None)
                for pid, name, reason, current in rows if pid is not None and name is not None}

    def _deepening_note(projects: dict[str, tuple[str, str | None]]) -> dict | None:
        """A note when any of `projects` (from _fast_projects) is at depth="fast": call resolution is
        name-based, so deep-only edges (trait/generic dispatch, untyped-receiver and cross-module/crate
        calls) may be missing. "fast" is usually a deep pass (jedi / Roslyn / rust-analyzer / scip-*)
        still landing, but ALSO the final depth when deep is disabled or its tool is unavailable, so
        the note names the state and lets the agent poll rather than promising a pass is inbound.
        Single-phase projects set no depth, so they never trip this."""
        pending = sorted({name for name, _ in projects.values()})
        if not pending:
            return None
        edges = ("these projects are at 'fast' depth: call resolution is name-based, so deep-only edges "
                 "(trait/generic dispatch, untyped-receiver and cross-module/crate calls) may be missing. ")
        unavailable = {pid: reason for pid, (_, reason) in projects.items() if reason}
        note = {"depth": "fast", "projects": pending, "project_ids": sorted(projects)}
        if unavailable:
            note["deep_unavailable"] = unavailable
        if unavailable and len(unavailable) == len(projects):
            note["note"] = (edges + "Deep analysis could not run for them (see deep_unavailable for why), so "
                            "'fast' is their final depth until that is fixed and they are re-indexed -- "
                            "don't poll for 'deep'.")
        else:
            note["note"] = (edges + "With deep analysis async by default this usually means a deep pass is "
                            "still landing -- poll auryn_status until depth is 'deep'. If deep is disabled "
                            "or unavailable here, 'fast' is the final depth"
                            + (" (deep_unavailable lists the projects whose deep tool couldn't run)."
                               if unavailable else "."))
        return note

    def _deepening(g) -> dict | None:
        return _deepening_note(_fast_projects(g))

    def _scoped_note(g, entity_ids, projects_before):
        """The deepening note for a result made of `entity_ids`, closing the TOCTOU in BOTH directions
        around the read: `projects_before` (_fast_projects snapshotted BEFORE it, or None) keeps a
        project that was shallow when the read saw it even if its deep pass has since landed. Only when
        that snapshot leaves the result clean do we re-check AFTER, to catch a project a concurrent
        resync downgraded to "fast" mid-read -- so the extra Project read is paid only in the steady
        all-deep state, as before #967. Each snapshot is scoped to the projects that own a result id (issue #967: a fast ts://repo must not annotate a go://repo
        answer). A project owns its own id and every id under it -- `/`, `::` or `.` follows the
        Project id (csharp://Sln/Lib/..., cpp://p.func.main() in the global namespace); a dotted sibling
        name (csharp://Sln/Foo.Tests) can over-match csharp://Sln/Foo, which only errs toward warning,
        the pre-#967 behaviour. A result with no language-qualified ids can't be scoped, so it keeps
        every fast project."""
        # a synthesized id embeds the id it was built from (a route endpoint embeds its handler's),
        # so every embedded id counts toward ownership too
        ids = {node_id[m.start():] for node_id in entity_ids for m in _ID_START.finditer(node_id)}

        def owning(projects: dict) -> dict:
            if not ids:
                return projects
            return {pid: row for pid, row in projects.items()
                    if any(key == pid or key.startswith((pid + "/", pid + "::", pid + ".")) for key in ids)}

        scoped = owning(projects_before) if projects_before else {}
        return _deepening_note(scoped or owning(_fast_projects(g)))

    def _attach_deepening(g, out: dict, projects_before) -> dict:
        """Attach the scoped deepening note (see _scoped_note) to a call-resolution-dependent result."""
        if (note := _scoped_note(g, _result_ids(out), projects_before)) is not None:
            out["deepening"] = note
        return out

    def _json(payload: dict[str, Any]) -> CallToolResult:
        """The full-record view (`format="json"`): the JSON text these tools return, plus the dict
        as structuredContent for clients that read it."""
        text = pydantic_core.to_json(payload, fallback=str, indent=2).decode()
        return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=payload)

    def _check_format(fmt: str | None) -> bool:
        """True for the JSON view, False for compact text; anything else is an error. No value
        means compact text (the default)."""
        fmt = fmt or "text"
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
        if len(pool) == 1 and not gq.lookup_truncated(total):
            return pool[0].id, None
        return None, {
            "graph": gname, "ambiguous": ref, "matches": total,
            "candidates": [
                {"id": h.id, "label": h.label, "qualified_name": h.qualified, "location": h.location()}
                for h in pool[:25]
            ],
            "hint": "call again with one candidate's id" + (
                " (a qualified_name here names more than one)" if compact.needs_id(pool, total) else " or qualified_name"),
        }

    def _text(g, projects_before, fn, *args, **kwargs) -> str:
        """A compact-text answer, with the deepening note (see _attach_deepening) as the last line or two."""
        try:
            with compact.collect_hit_ids() as hit_ids:
                text = fn(*args, **kwargs)
        except compact.SymbolNotFound as e:
            raise ValueError(str(e)) from None
        note = _scoped_note(g, hit_ids, projects_before)
        if note is not None:
            cannot = note.get("deep_unavailable", {})
            waiting = [pid for pid in note["project_ids"] if pid not in cannot] if cannot else note["projects"]
            missing = "calls through dynamic dispatch may be missing"
            if waiting:
                text += (f"\nnote: {', '.join(waiting)} still at 'fast' depth -- {missing} until the deep pass "
                         "lands; re-query to confirm.")
            if cannot:  # asking again would bring nothing new
                why = "; ".join(f"{pid} ({' '.join(reason.split())})" for pid, reason in sorted(cannot.items()))
                text += (f"\nnote: deep analysis could not run for {why} -- {missing} until that is fixed and the "
                         "project is re-indexed; don't re-query for them.")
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
                if follow_open_folder:
                    open_folders.set(_local_folders(kwargs.pop("open_folders")))
                start = time.monotonic()
                status, error, result = "ok", None, None
                try:
                    result = fn(*args, **kwargs)
                    return result
                except Exception as e:
                    status, error = "error", f"{type(e).__name__}: {e}"
                    if op == "read" and "operation on empty key" in str(e):
                        # A never-written graph key (a fresh install, or a FLUSHALL that wiped it):
                        # FalkorDB rejects every read of it with "Invalid graph operation on empty key".
                        # Match that full phrase, not a bare "empty key" -- a user-supplied symbol named
                        # "empty key" must still surface its real "no symbol" error, not this hint.
                        # Answer with the hint auryn_status gives, which names the recovery step.
                        gname = kwargs.get("graph") or _current_graph()
                        raise ToolError(f"{empty_hint} (graph {gname!r} holds no data)") from None
                    # Every message reaches the agent as a ToolError: since mcp 2.1 any other
                    # exception shows only "Error executing tool X", and Auryn's errors say how to
                    # recover (a missing id, "call locate() first", a Cypher syntax error). An
                    # unexpected one keeps its type in the text and its traceback in the log.
                    if isinstance(e, ToolError):
                        raise
                    if isinstance(e, (ValueError, ResponseError)):
                        raise ToolError(str(e)) from e
                    logger.exception("tool %s failed", fn.__name__)
                    raise ToolError(f"{type(e).__name__}: {e}") from e
                finally:
                    payload = result.structured_content if isinstance(result, CallToolResult) else result
                    eff = payload["graph"] if isinstance(payload, dict) and isinstance(payload.get("graph"), str) else (
                        kwargs.get("graph") or _current_graph())
                    usage.record_call(
                        graph=eff, tool=fn.__name__, op=op, status=status,
                        duration_ms=(time.monotonic() - start) * 1000, result=payload, error=error,
                    )

            if follow_open_folder:
                # One more parameter, which the SDK fills by asking the client and keeps out of the schema.
                asked = Annotated[ListRootsResult | None, Resolve(_open_folders)]
                signature = inspect.signature(fn, eval_str=True)  # the SDK reads a `__signature__` as it is
                wrapper.__signature__ = signature.replace(parameters=[
                    *signature.parameters.values(),
                    inspect.Parameter("open_folders", inspect.Parameter.KEYWORD_ONLY, annotation=asked)])
                wrapper.__annotations__ = {**fn.__annotations__, "open_folders": asked}
            return register(wrapper)

        return decorate

    # -- discovery / indexing ------------------------------------------------------

    @tool(read_only, "read")
    def auryn_status(graph: str | None = None) -> dict[str, Any]:
        """Does the graph have data? Node counts and the indexed `projects`. Only needed if a query comes back empty."""
        g, gname = _read_graph(graph)
        deepening = _fast_projects(g)  # snapshot before the read, so a deep pass landing mid-call keeps the note
        status = gq.graph_status(g)
        out = {"graph": gname, **status}
        if not status.get("has_data"):
            out["hint"] = empty_hint
        return _attach_deepening(g, out, deepening)  # surface whether a background deep pass is still landing

    @tool(read_only, "read")
    def list_graphs() -> dict[str, Any]:
        """Every graph on this instance with the repositories each holds; `current` is the session default. Co-locate related repos in one graph so cross-repo calls resolve."""
        return gq.graphs_overview(client, current=_current_graph())

    @tool(read_only, "read")
    def use_graph(name: str) -> dict[str, Any]:
        """Set the session default graph to an existing `name` (saves passing `graph=` on every call). Changes nothing in any graph."""
        if name not in graphs and name not in set(client.list_graphs()):
            raise ValueError(
                f"no graph named {name!r} on this instance -- call list_graphs() to see what's available"
            )
        if graph_per_folder:
            if len(open_folders.get()) != 1:  # nothing to keep the choice for
                raise ValueError("this session doesn't have exactly one project folder open, so it can't have a "
                                 f"default graph -- pass graph={name!r} on each call")
            chosen[_open_folder()] = name
        else:
            state["name"] = name
        return {"graph": name, "default": True, **gq.graph_status(_handle(name))}

    @tool(writes, "write")
    def index_repository(
        path: str = ".", project_name: str | None = None, deep: str = "async", graph: str | None = None,
        resync: str | None = None,
    ) -> dict[str, Any]:
        """Build or update the graph for a LOCAL directory (`path`, default '.'); re-running applies only the delta. `graph=` adds a related repo to the same graph or isolates it under a new name. `deep`: 'async' (default), 'inline' or 'off'. `resync` keeps the graph fresh afterwards: 'commit' adds git hooks to the repo, 'save' watches its files, 'manual' does neither; omitted = the repo's current choice, else the install-time one (normally 'commit')."""
        if resync is not None and resync not in VALID_TRIGGERS:
            raise ValueError(f"resync must be one of {', '.join(VALID_TRIGGERS)}, got {resync!r}")
        path = _local(path)
        root = resolve_project_root(path)
        # An ad-hoc (`--host`) server connection is one a detached daemon may not match (embed is
        # forced inline for the same reason) -> deepen inline rather than queue a job it can't reach.
        _deep = "inline" if deep == "async" and embed == "inline" else deep
        with _repo_turn(root, _deep):
            # in its turn: an index that waited for another one uses the graph that one registered
            g, gname = _write_graph(graph or _graph_for(root))
            writer = GraphWriter(g)
            report = ingest.ingest_directory(writer, path, project_name=project_name, deep=_deep, embed=embed,
                                             defer_embed=True)
            # Shared with the CLI (lifecycle.wire_trigger) so the MCP can't skip the registry/hook setup
            # the CLI does. The repo's trigger is read and kept in this call's turn: an index that
            # waited for another one keeps the choice that one made.
            wired = lifecycle.wire_trigger(str(root), gname, project_name, _trigger(root, resync))
        # Lock released (or handed to the unlock-after-deep thread) -> the vector pass, which can be slow
        # inline on an ad-hoc --host, no longer blocks this repo's queued resyncs.
        ingest.embed_after_ingest(writer, _deep, embed)
        # The CLI asks its user before the ingest; here only the agent can ask, so it is told what to ask.
        missing = deep_tools.for_agent(str(root)) if _deep != "off" else None
        return {"graph": gname, "resync": wired, **({"missing_tools": missing} if missing else {}), **report.to_dict()}

    @tool(writes, "write")
    def ingest_repository(
        repo_uri: str, ref: str | None = None, project_name: str | None = None,
        deep: str = "async", graph: str | None = None
    ) -> dict[str, Any]:
        """Like `index_repository` but clones a git `repo_uri` first (`ref` picks a branch/tag/commit); `deep` works the same. Only a local path gets commit/save resync."""
        root = None
        if not remote_guard.is_remote(repo_uri):
            repo_uri = _local(repo_uri)
            root = resolve_project_root(repo_uri)
        _deep = "inline" if deep == "async" and embed == "inline" else deep  # ad-hoc -> daemon can't reach
        # A local repo takes its turn, like index_repository: its graph and trigger are the registered ones.
        with _repo_turn(root, _deep) if root is not None else contextlib.nullcontext():
            g, gname = _write_graph(graph or (_graph_for(root) if root is not None else None))
            writer = GraphWriter(g)
            try:
                # An agent's request: only https/ssh remotes on public hosts (see core/remote_guard.py)
                with remote_guard.enforced():
                    report = ingest.ingest_repository(writer, repo_uri, ref=ref, project_name=project_name,
                                                      deep=_deep, embed=embed, defer_embed=True)
            except git.GitCommandError as e:
                raise ValueError(f"couldn't access git repository {repo_uri!r}: {e}") from e
            # Parity with the CLI: wire the resync trigger onto a local checkout when the URI is one;
            # a remote clone-to-cache has no working tree to attach hooks/watcher to.
            local = root if root is not None and hooks.is_git_repo(root) else None
            wired = lifecycle.wire_trigger(local, gname, report.project_name,  # the name the graph holds
                                           _trigger(local) if local is not None else None)
        ingest.embed_after_ingest(writer, _deep, embed)  # past the turn, as in index_repository
        return {"graph": gname, "resync": wired, **report.to_dict()}

    # -- lookup --------------------------------------------------------------------

    @tool(read_only, "read", structured_output=False)
    def locate(
        name: str, kind: str | None = None, limit: int = 20, include_tests: bool = False,
        budget: int = compact.DEFAULT_BUDGET, format: str | None = None, graph: str | None = None,
    ) -> Any:
        """Find symbols by name (substring; exact names first), optionally by `kind` (Function, Method, Class, ..., any case). Text: `L<line>  name(signature)` under each file; A name may carry its owner (`Store.save`, `Store::commit`). `format="json"` adds ids and line ranges. For meaning, use search_code."""
        g, gname = _read_graph(graph)
        if kind is not None:
            resolved = gq.resolve_kind(g, kind)
            if resolved is None:  # a kind this graph holds no nodes of (or a system label): say which it has
                kinds = gq.node_kinds(g)
                hint = (f"no node kind {kind!r} in this graph -- its kinds: {', '.join(kinds)}" if kinds
                        else f"no node kind {kind!r}: this graph holds no nodes yet")
                if _check_format(format):
                    return _json({"graph": gname, "name": name, "kind": kind, "results": [], "hint": hint})
                return hint
            kind = resolved
        if _check_format(format):
            results, capped = gq.locate_nodes(g, kind, name, limit, include_tests=include_tests)
            hint = {"hint": gq.LOCATE_CAPPED_HINT} if capped else {}
            return _json({"graph": gname, "name": name, "kind": kind, "results": results, **hint})
        return _text(g, None, compact.locate, g, name, kind, limit, include_tests=include_tests, budget=budget)

    @tool(read_only, "read")
    def search_code(query: str, k: int = 10, mode: str = "hybrid", graph: str | None = None) -> dict[str, Any]:
        """Find code by meaning or keywords when you don't know the name (`mode`: hybrid/semantic/lexical). Results carry `id`, `qualified_name` and a `snippet`. Semantic modes need `auryn embed`."""
        g, gname = _read_graph(graph)
        writer = GraphWriter(g)
        rp = ("name", "qualified_name", "doc", "source")
        mode = (mode or "hybrid").lower()
        if mode not in ("hybrid", "semantic", "lexical"):
            raise ValueError(f"mode must be 'hybrid', 'semantic' or 'lexical', got {mode!r}")
        if k < 1:
            raise ValueError(f"k must be a positive integer, got {k!r}")
        lexical_hint = None
        vector_notes: list[str] = []  # why the semantic half of a hybrid search was skipped
        try:
            if mode == "lexical":
                search_error = None
                try:
                    hits = writer.fulltext_search(query, k, return_properties=rp, raise_on_error=True)
                except ResponseError as error:
                    hits = []
                    search_error = error
                # Only a miss pays for the status read: no rows can mean no index or one still building.
                if not hits:
                    status = writer.fulltext_index_status()
                    if status is None:
                        lexical_hint = "no lexical index -- re-run index_repository(), or use locate()."
                    elif status != "OPERATIONAL":
                        lexical_hint = "lexical index still building -- retry shortly, or use locate()."
                    elif search_error is not None:
                        raise search_error
            elif mode == "semantic":
                embedder = _cached_embedder()
                mismatch = _model_mismatch(writer, gname, embedder)
                if mismatch:
                    return {"graph": gname, "query": query, "mode": mode, "results": [],
                            "hint": f"semantic search unavailable: {mismatch} Try mode='lexical', or locate()."}
                hits = writer.knn_search(embedder.embed_query(query), k, return_properties=rp)
            else:  # hybrid (default) -- degrades to lexical/vector internally if one ranker is down
                mode = "hybrid"
                try:
                    embedder = _cached_embedder()
                except Exception as e:  # model can't even be constructed -> lexical-only hybrid
                    embedder = None
                    vector_notes.append(str(e) or type(e).__name__)
                if embedder is not None:
                    mismatch = _model_mismatch(writer, gname, embedder)
                    if mismatch:
                        embedder = None
                        vector_notes.append(mismatch)
                hits = hybrid_search(writer, embedder, query, k, return_properties=rp, notes=vector_notes)
        except Exception as e:  # e.g. semantic mode with the model unavailable -> degrade, don't crash
            fallback = "Try locate()." if mode == "lexical" else "Try mode='lexical', or locate()."
            return {
                "graph": gname, "query": query, "mode": mode, "results": [],
                "hint": f"search unavailable: {type(e).__name__}: {e}. {fallback}",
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
        if vector_notes:
            fallback = ("Showing keyword matches only." if results
                        else "No keyword matches either -- try other keywords, or locate() a known name.")
            out["hint"] = f"semantic search unavailable: {vector_notes[0].rstrip('.')}. {fallback}"
        elif not results:
            if mode == "lexical":
                out["hint"] = lexical_hint or "no keyword matches -- try other keywords, or locate() a known name."
            else:
                out["hint"] = (
                    "no results -- build the index with `auryn embed` (hybrid/semantic need it), "
                    "or fall back to locate()."
                )
        return out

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
        return _text(g, _fast_projects(g), ask_mod.ask, g, query, budget)

    @tool(read_only, "read")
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
        deepening = _fast_projects(g)  # snapshot before the traversal (see _attach_deepening)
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

    @tool(read_only, "read", structured_output=False)
    def related(
        node_id: str,
        direction: str = "in",
        edge_types: list[str] | None = None,
        max_depth: int = 1,
        limit: int = gq.DEFAULT_TRAVERSAL_LIMIT,
        format: str | None = None,
        graph: str | None = None,
    ) -> Any:
        """The nodes connected to ONE node (id or name). `direction`: "in" = callers / what points at it (for calls, this includes calls made through an interface/base method it implements, tagged "via interface"); "out" = callees / what it points at. `edge_types` blank = calls and every other use (type references, subtypes, endpoints...) but no structure (HAS_*, DEFINES, IMPORTS), and a class, struct, interface, file or module answers for its methods/functions too; name some to follow only them, e.g. ["CALLS"], ["EXTENDS","IMPLEMENTS"], ["IMPORTS"]. Raise `max_depth` for transitive. Text: every node, one line each under its file, direct calls with their line, other links and tests tagged, and the links not followed; `format="json"` gives ids."""
        g, gname = _read_graph(graph)
        deepening = _fast_projects(g)  # snapshot before the traversal (see _attach_deepening)
        node_id, ambiguous = _node_ref(g, gname, node_id, prefer_callable=False)
        if ambiguous:
            return _json(ambiguous)
        default_edges = not edge_types
        if default_edges:
            result, own = gq.related_uses(g, node_id, direction, max_depth, limit)
        else:
            result, own = gq.related(g, node_id, direction, edge_types, max_depth, limit), None
        if result is None:
            raise ValueError(_NOT_FOUND.format(node_id=node_id, graph_name=gname))
        if _check_format(format):
            return _json(_attach_deepening(g, {"graph": gname, **result}, deepening))
        return _text(g, deepening, compact.related, g, result, direction=direction, default_edges=default_edges,
                     limit=limit, own=own)

    @tool(read_only, "read")
    def get_entities(ids: list[str], fields: list[str] | None = None, graph: str | None = None) -> dict[str, Any]:
        """Full records (or just the `fields` you name) for a LIST of node ids -- the hydrate step after related / locate / search_code / path_between hand back ids. Omit `fields` for the whole node incl. source; pass e.g. ["signature","file_path","doc"] for a lean subset. Unknown ids come back in `missing`."""
        g, gname = _read_graph(graph)
        return {"graph": gname, **gq.get_entities(g, ids, fields)}

    @tool(read_only, "read", title="What will this change break?")
    def impact_of_diff(
        base: str | None = None,
        head: str | None = None,
        diff: str | None = None,
        max_depth: int = 4,
        graph: str | None = None,
        limit: int = 500,
        offset: int = 0,
        tests_per_symbol: int = 20,
    ) -> dict[str, Any]:
        """Blast radius of a whole diff: a git range (`base`/`head`), raw `diff` text, or (omit all) the uncommitted changes. Returns changed symbols, callers, endpoints and tests reached. Only `+`/`-` lines count; a path may carry the repo's folder in front. The totals, endpoints, tests and cross-service consumers cover the whole blast radius; the `affected` list comes `limit` at a time (0 = all): when `next_offset` is set, call again with offset=next_offset. Measured covering tests are capped at `tests_per_symbol` ids per symbol (0 = every id)."""
        from auryn.core import impact as impact_mod

        gq.check_page(limit, offset)  # before any early return: an empty diff refuses a bad page too
        g, gname = _read_graph(graph)
        repo = sides = None
        if diff is None:
            # with several folders open, the graph the caller named says which one
            named = [f for f in open_folders.get() if graph_per_folder and _graph_of(f) == gname]
            here = named[0] if len(named) == 1 else _open_folder() if follow_open_folder else None
            repo = str(resolve_project_root(str(here) if here else None))
            try:
                repo = impact_mod.git_toplevel(repo)  # git_diff's paths are relative to the top
                diff = impact_mod.git_diff(repo, base, head)
                sides = impact_mod.DiffSides(diff, base, head)
            except Exception as e:
                return {"graph": gname, "error": f"couldn't compute git diff in {repo}: {type(e).__name__}: {e}"}
        changed, _deleted = impact_mod.parse_unified_diff(diff)
        if not changed:
            return {"graph": gname, "base": base, "head": head,
                    "changed_symbols": [], "impact": impact_mod._empty_impact(),
                    "offset": offset, "next_offset": None, "truncated": False,
                    "hint": "empty diff -- nothing changed in the given range."}
        # a function the whole suite runs is covered by every test: cap the ids, keep the counts
        report = impact_mod.impact_of_diff(g, changed, max_depth=max_depth, limit=limit, offset=offset, repo=repo,
                                           sides=sides)
        if tests_per_symbol > 0:
            report = impact_mod.cap_measured_tests(report, per_symbol=tests_per_symbol)
        return {"graph": gname, "base": base, "head": head, **report}

    @tool(read_only, "read", title="Which dependency CVEs can my code reach?")
    def reachable_cves(path: str = ".", graph: str | None = None) -> dict[str, Any]:
        """Dependency CVEs your code can actually REACH -- the ones worth acting on. Reads the tree's
        dependency manifests (`path`, default '.'), looks each up in the public OSV database, and keeps
        only the CVEs whose package is reachable from an entrypoint (HTTP/gRPC handler or `main`) in the
        graph -- cutting the lockfile noise a plain scanner floods you with. CVEs the analysis can't decide
        (an ecosystem without call mapping, or no entrypoint in the graph) come back in `unknown` with a
        reason: treat them as POSSIBLY AFFECTED, not clean. Only `filtered_unreachable` is noise, and it
        means no path was found from a detected entrypoint, not proven safe. The SBOM and the graph must
        describe the SAME tree: when `graph` is omitted it is resolved from `path` (not the session
        default), so scanning another repo's `path` can't silently match it against this repo's graph.
        Network + disk read; nothing is written to the graph."""
        from auryn.core.osv import query_vulns
        from auryn.core.reachable_cves import reachable_cves as _reachable
        from auryn.core.sbom import read_sbom

        root = str(resolve_project_root(_local(path)))
        if graph is None:  # derive the graph from the SBOM's tree, as the CLI does -- never the session default
            graph = repo_graph_name(get_repo(root), root)
        g, gname = _read_graph(graph)
        errors: list[str] = []  # anything that makes the scan INCOMPLETE: bad manifests, OSV failures
        deps = read_sbom(root, errors=errors)
        if not deps:
            empty = {"graph": gname, "root": root, "dependencies": 0, "known_cves": 0, "reachable_count": 0,
                     "unknown_count": 0, "filtered_unreachable": 0, "reachable": [], "unknown": [],
                     "hint": f"no dependencies found in readable manifests under {root}"}
            if errors:  # every manifest failed to parse -> incomplete, never a clean empty result
                empty["incomplete"] = True
                empty["warning"] = (f"{len(errors)} manifest(s) could not be read, so nothing was checked. "
                                    "First: " + errors[0])
            return empty
        deepening = _deepening(g)  # a fast-depth graph may under-report reachability (name-based resolution)
        rows = _reachable(GraphWriter(g), query_vulns(deps, errors=errors))
        reachable = [r for r in rows if r.status == "reachable"]
        unknown = [r for r in rows if r.status == "unknown"]
        out = {
            "graph": gname, "root": root, "dependencies": len(deps),
            "known_cves": len(rows), "reachable_count": len(reachable),
            "unknown_count": len(unknown),
            "filtered_unreachable": len(rows) - len(reachable) - len(unknown),
            "reachable": [{
                "package": r.vuln.dep.name, "version": r.vuln.dep.version, "ecosystem": r.vuln.dep.ecosystem,
                "cve": r.vuln.id, "severity": r.vuln.severity, "summary": r.vuln.summary, "via": r.via,
                "symbol_confirmed": r.symbol_confirmed,
            } for r in reachable],
            "unknown": [{
                "package": r.vuln.dep.name, "version": r.vuln.dep.version, "ecosystem": r.vuln.dep.ecosystem,
                "cve": r.vuln.id, "severity": r.vuln.severity, "reason": r.unknown_reason,
            } for r in unknown],
            "note": "reachable = a function reachable from an entrypoint calls into the package (judged at "
                    "the extern:// package boundary); symbol_confirmed = the exact vulnerable symbol was on "
                    "a reached call (higher confidence, Go advisories). unknown = the analysis could not "
                    "decide (see each reason) -- treat as possibly affected, never as 'not affected'.",
        }
        if errors:  # a dropped manifest/OSV lookup -> partial; never present a partial scan as clean
            out["incomplete"] = True
            out["warning"] = (f"{len(errors)} manifest/OSV lookup(s) failed — some dependencies were not "
                              "checked, so this is NOT a clean bill of health. First: " + errors[0])
        if deepening is not None:  # reachability was computed over a not-yet-deep graph
            out["deepening"] = deepening
        return out

    # -- escape hatch --------------------------------------------------------------

    @tool(read_only, "read")
    def run_cypher(query: str, graph: str | None = None, limit: int = gq.DEFAULT_ALL_LIMIT,
                   offset: int = 0) -> dict[str, Any]:
        """Run any READ-ONLY Cypher query; returns {nodes, edges} plus `columns`/`rows`. Call `get_schema` first. Results come `limit` rows at a time (0 = all); when `next_offset` is set, call again with offset=next_offset for the rest (add ORDER BY so the order holds between calls)."""
        g, gname = _read_graph(graph)
        # lean graph-view nodes so `MATCH (c:GitCommit) RETURN c` can't flood the window with
        # commit messages / changed_files; the tabular `rows` are already lean.
        return {"graph": gname, **gq.run_read_query(g, query, limit, lean=True, offset=offset)}

    return server
