"""Flask app serving the graph viewer UI and its read-only JSON API, plus exactly
one write-capable endpoint (git-sync). Every other endpoint here never writes to
the graph -- most only ever issue GRAPH.RO_QUERY (via core/graph_queries.py, shared
with the MCP server); git-refs is the one exception that does real I/O (a git
fetch, to list current branches/tags) but still never touches FalkorDB."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket

import git
from falkordb import FalkorDB
from flask import Flask, abort, jsonify, make_response, request

from auryn.core import graph_queries as queries
from auryn.core.embeddings import hybrid_search
from auryn.core import remote_guard
from auryn.core.git_source import UnknownRefError, local_repo_root
from auryn.core.graph_client import GraphWriter, read_cap


def _loopback_ip(address: str) -> bool:
    """Whether `address` is a loopback IP. An IPv4-mapped one (`::ffff:127.0.0.1`) is judged by its
    IPv4 form, which the `ipaddress` of older Python 3.12 releases doesn't do. Raises ValueError for a
    name that isn't an IP."""
    ip = ipaddress.ip_address(address)
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _is_loopback(name: str) -> bool:
    """`localhost`, or a loopback address in any spelling (all of 127.0.0.0/8, `::1`,
    `0:0:0:0:0:0:0:1`, `::ffff:127.0.0.1`) -- as a bind address or as the name in a Host header."""
    name = name.strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return _loopback_ip(name)
    except ValueError:  # some other DNS name
        return False


def _host_name(host: str) -> str:
    """The name in a Host header -- `name`, `name:port`, `[v6]` or `[v6]:port` -- without its port
    or brackets, in lower case, and without a trailing dot (`localhost.` is `localhost`)."""
    name = host[: host.index("]") + 1] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
    return name.strip("[]").lower().removesuffix(".")


def _binds_loopback(host: str) -> bool:
    """Whether binding to `host` can land on loopback, resolved the way the OS resolves a bind
    address -- so `127.1`, `2130706433`, `0x7f.1` or a hosts-file alias count, not only the
    canonical spellings. Fails closed: a name that does not resolve keeps the Host check on."""
    if _is_loopback(host):
        return True
    try:
        infos = socket.getaddrinfo(host.strip("[]"), None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return True
    for *_, sockaddr in infos:
        try:
            if _loopback_ip(str(sockaddr[0]).split("%", 1)[0]):
                return True
        except ValueError:
            return True
    return False


def _remote_name(repo_uri: object) -> str:
    """`repo_uri` as an error message may show it: a local path as it is, a remote by its host only (a
    URL's user, password, path, query and fragment can each carry a credential), and anything else
    not at all."""
    uri = str(repo_uri)
    if m := _URL_HOST.match(uri) or _SCP_REMOTE.match(uri):
        return f"the remote at {m.group('host')}"
    if _PLAIN_PATH.match(uri):
        return f"'{uri}'"  # a local path
    return "the project's remote"  # fail closed: a URL that doesn't parse, a helper-qualified one, ...


def _unreachable(repo_uri: object) -> str:
    """The answer for a repository git couldn't reach: its remote, without credentials, and not git's
    own output, which goes to the server log."""
    return f"couldn't reach {_remote_name(repo_uri)}: the details are in the viewer's log"


def _redacted(text: str) -> str:
    """`text` (an exception, for the server log) without the credentials it can carry: a URL's user
    information, a `token=`-style parameter, an API key. Cut to _LOG_CHARS first, so a huge value
    (a long ref) costs the log line nothing."""
    text = text[:_LOG_CHARS * 10]  # redacted whole, then cut: a cut can't split a credential from its marker
    text = _URL_USERINFO.sub("://***@", text)
    text = _SECRET_PARAM.sub(r"\1=***", text)
    text = _API_KEY.sub("***", text)
    if len(text) > _LOG_CHARS:
        text = _PARTIAL_URL.sub("", text[:_LOG_CHARS])  # nor can a URL cut short at the end
    return text


_REMOTE_REFUSED = "the remote was refused: the details are in the viewer's log"


def _remote_refusal(repo_uri: object) -> str | None:
    """Why the viewer won't reach `repo_uri`, or None when it may: a repository at a local path is
    read in place, anything else is a remote the viewer reaches for whoever sends the request, so
    it must pass core/remote_guard's policy (https/ssh, public hosts)."""
    if isinstance(repo_uri, str) and local_repo_root(os.path.expanduser(repo_uri)) is not None:
        return None
    why = remote_guard.refusal(repo_uri)
    return f"Sync from the viewer refuses this remote: {why}." if why else None


def _sync_blocker(project: dict) -> str | None:
    """Why the viewer can't git-sync this Project node, or None when it can. The Sources tab's
    Sync is the C# git-sync (see graph_git_sync), so it fits a C# project tracked in a git
    repository. Not a project indexed from a plain folder -- what `auryn quickstart` shows first:
    there is no branch or tag to move it to -- and not another language's, which the C# sync
    would quietly ingest a second time, as C#."""
    uri = project["properties"].get("repo_uri") or ""
    if not uri:
        return "No source is recorded for this project, so there is nothing to sync from."
    # Only an ABSOLUTE local path can be judged from here. A relative one (`auryn ingest repo .`
    # stores it as given) was relative to where the ingest ran, not to this viewer; a remote URI
    # is git's to open, and so is a value that isn't text at all.
    path = os.path.expanduser(uri) if isinstance(uri, str) else ""
    if os.path.isabs(path):
        try:
            with git.Repo(path):
                pass
        except git.InvalidGitRepositoryError:  # a folder that exists but isn't a repository's root
            try:  # inside one, the branches are the repository's: only its root can be synced
                with git.Repo(path, search_parent_directories=True) as repo:
                    root = repo.working_tree_dir
            except git.InvalidGitRepositoryError:
                return ("Indexed from a folder that isn't the root of a git repository: there is no "
                        "branch or tag to sync to. Re-ingest the folder to refresh the graph.")
            return (f"Indexed from a subfolder of the git repository at {root}: only a whole repository "
                    f"syncs. Re-ingest from {root} to sync it, or re-ingest the folder to refresh the graph.")
        except git.NoSuchPathError:  # it was there when the graph was built
            return "The source folder no longer exists, so there is nothing to sync from. Re-ingest it from where it is now."
        except Exception:  # noqa: BLE001 -- unreadable, malformed: the sync itself will tell
            pass
    if not str(project["id"]).startswith("csharp://"):
        return "Sync from the viewer handles C# projects only. Re-ingest this one to refresh the graph."
    return None


# Public mode: the most results one request returns (search hits, whole-graph nodes, query rows and
# the nodes and edges in them, community assignments).
PUBLIC_MAX_RESULTS = 2000
PUBLIC_MAX_BODY_BYTES = 1024 * 1024
PUBLIC_MAX_QUERY_BYTES = 4 * 1024 * 1024  # a query's answer: the same node repeated in its rows counts each time
PUBLIC_UNAVAILABLE = "Not available on this public viewer: it serves the graphs read-only."

PUBLIC_QUERY_FAILED = "query failed"
PUBLIC_QUERY_TIMED_OUT = "query timed out"
LOCAL_QUERY_FAILED = "query failed: the details are in the viewer's log"
# A failed query's answer, by a phrase in the database's message (matched lower-cased, first hit wins).
# Each is fixed text: what the database said goes to the server log only.
_QUERY_ERRORS = (
    ("timed out", PUBLIC_QUERY_TIMED_OUT),
    ("read-only queries", "only read queries run here: the query would change the graph"),
    ("invalid input", "the query has a syntax error"),
    ("unknown function", "the query calls a function or procedure the database doesn't have"),
    ("not defined", "the query uses a variable it doesn't define"),
    ("type mismatch", "the query applies a function or operator to a value of the wrong type"),
    ("division by zero", "the query divides by zero"),
)

logger = logging.getLogger(__name__)

_LOG_CHARS = 2000
_URL_HOST = re.compile(r"^(?:https?|ssh|git|file)://(?:[^/@\s]*@)?(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::\d+)?(?:/|$)")
# scp-style `user@host:path`, or `host.domain:path` without a user (a dotless `name:` is a URL's scheme)
_SCP_REMOTE = re.compile(r"^(?:[^@/:\s]+@(?=[A-Za-z0-9.-]+:)|(?=[A-Za-z0-9-]+\.[A-Za-z0-9.-]*:))(?P<host>[A-Za-z0-9.-]+):(?!//)")
_PLAIN_PATH = re.compile(r"^(?:/|~|[A-Za-z]:[\\/])[^?#@:]*$|^[A-Za-z]:[\\/][^?#@]*$")
_PARTIAL_URL = re.compile(r"\S*://\S*$")
_URL_USERINFO = re.compile(r"://[^/\s]*@")
_SECRET_PARAM = re.compile(r"((?:access_|private_|auth_)?token|password|passwd|secret|key|sig|signature)=[^&\s#]+",
                           re.IGNORECASE)
_API_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}|(?i:bearer\s+)\S+")
_QUOTED = re.compile(r"'[^']*'|`[^`]*`")


def create_app(client: FalkorDB, host: str = "127.0.0.1", *, public: bool = False,
               default_graph: str | None = None) -> Flask:
    """`host` is the address the server is bound to (the `--host` of `view` / `quickstart`).

    `public`: for a viewer anyone can reach (a demo site). Only the graph reads stay: git-sync, the
    git endpoints (a fetch, local paths) and AI community naming (an LLM call on the server's key)
    answer 404, semantic search loads no model (keyword ranking only, by name when the graph has
    no full-text index), and no request returns more
    than PUBLIC_MAX_RESULTS results (a query page: rows, and the nodes and edges in them), nor takes a
    body over PUBLIC_MAX_BODY_BYTES. A query's run time is the database's to bound (FalkorDB's
    `TIMEOUT_MAX`), and a query that fails there answers a fixed message: the database's goes to the
    server log."""
    app = Flask(__name__, static_folder="static", static_url_path="")

    if public:  # every request body this viewer takes is small: a query, or the canvas's node ids
        app.config["MAX_CONTENT_LENGTH"] = PUBLIC_MAX_BODY_BYTES

    def _capped(limit: int) -> int:
        """In public mode, `limit` at most PUBLIC_MAX_RESULTS -- and so is 0 (\"all of them\")."""
        if not public:
            return limit
        return PUBLIC_MAX_RESULTS if limit <= 0 else min(limit, PUBLIC_MAX_RESULTS)

    def _not_public():
        # 404, flagged `sync_unavailable` (as git-projects/git-refs flag a project that can't sync), so
        # a git card says why instead of offering a Sync that can only fail
        if public:
            abort(make_response(jsonify({"error": PUBLIC_UNAVAILABLE, "sync_unavailable": PUBLIC_UNAVAILABLE}), 404))

    def _query_error(e: Exception) -> str:
        """What a failed graph query answers: never the exception's own text, which goes to the server
        log. The answer is one of the fixed messages in _QUERY_ERRORS -- picked by what the database
        said, so a query's author still learns what kind of mistake it was -- or a generic one."""
        # %r: the path is the visitor's, and a decoded line break in it would forge a log line
        logger.warning("%s %r: graph query failed: %r", request.method, request.path, e)
        text = _QUOTED.sub("", str(e)).lower()  # the database's wording, not the query's own names
        for needle, message in _QUERY_ERRORS:
            if needle in text:
                return message
        return PUBLIC_QUERY_FAILED if public else LOCAL_QUERY_FAILED

    def _logged(what: str, e: Exception) -> None:
        """`e`'s details to the server log, never to the client: an exception's text can carry paths,
        command lines and credentials."""
        logger.warning("%s %r: %s: %s", request.method, request.path, what, _redacted(repr(e)))

    if _binds_loopback(host):
        bind_name = host.strip("[]").lower().removesuffix(".")  # a bind address has no port
        # Bound to loopback the viewer is this machine's only -- but a web page can still point its
        # OWN name at 127.0.0.1 (DNS rebinding) and then read every graph, or POST git-sync, as
        # same-origin. Such a request carries the page's name in Host, so serve loopback names only.
        # Bound anywhere else (`--host 0.0.0.0`) it was exposed on purpose: no check.
        @app.before_request
        def _loopback_host_only():
            name = _host_name(request.host)
            # The bound name itself is fine too (e.g. a hosts-file alias the user chose).
            if not _is_loopback(name) and name != bind_name:
                abort(403, "Host not allowed: bound to loopback, the viewer answers loopback names "
                           "(localhost, 127.0.0.1) and the name it was started with (--host).")

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/api/viewer")
    def viewer_settings():
        """What the page opens on: `default_graph`, shown to a visitor who hasn't picked a graph yet."""
        return jsonify({"default_graph": default_graph, "public": public})

    @app.get("/api/graphs")
    def list_graphs():
        return jsonify(client.list_graphs())

    @app.get("/api/graphs/<graph_name>/overview")
    def graph_overview(graph_name: str):
        graph = client.select_graph(graph_name)
        return jsonify(queries.overview(graph))

    @app.get("/api/graphs/<graph_name>/roots")
    def graph_roots(graph_name: str):
        graph = client.select_graph(graph_name)
        return jsonify(queries.root_nodes(graph))

    @app.get("/api/graphs/<graph_name>/search")
    def graph_search(graph_name: str):
        graph = client.select_graph(graph_name)
        label = request.args.get("label") or None
        q = request.args.get("q") or None
        limit = _capped(request.args.get("limit", type=int) or queries.DEFAULT_SEARCH_LIMIT)
        return jsonify(queries.search_nodes(graph, label, q, limit))

    _embedder_cache: dict = {}

    def _embedder():
        """The query embedder, loaded once per viewer process (the model download/load is
        expensive). Uses the configured model so it matches whatever the graph was embedded with."""
        if public:  # no model in a public viewer's memory: keyword ranking only
            return None
        if "e" not in _embedder_cache:
            from auryn.core.embeddings import configured_model, get_embedder

            _embedder_cache["e"] = get_embedder(configured_model())
        return _embedder_cache["e"]

    @app.get("/api/graphs/<graph_name>/search-semantic")
    def graph_search_semantic(graph_name: str):
        """Hybrid search: fuse a lexical (BM25 over name+doc) and a vector (semantic) ranker via
        RRF (see core/embeddings/search). Returns nodes in the /search shape (`id`, `label`,
        `name`) plus a fused `score` (higher is better), best-first. Degrades gracefully -- if the
        embedding model can't load it returns lexical-only results; empty list when neither the
        full-text nor the vector index exists yet."""
        graph = client.select_graph(graph_name)
        q = request.args.get("q") or None
        k = _capped(request.args.get("k", type=int) or queries.DEFAULT_SEARCH_LIMIT)
        if not q:
            return jsonify([])
        hits = hybrid_search(
            GraphWriter(graph), _embedder(), q, k, return_properties=("name", "qualified_name")
        )
        if public and not hits:  # a graph without a full-text or vector index: search by name instead
            return jsonify(queries.search_nodes(graph, None, q, k))
        return jsonify(
            [
                {
                    "id": h["id"],
                    "label": h.get("kind"),
                    "name": h.get("name") or h.get("qualified_name") or h["id"],
                    "score": round(h["score"], 4),
                }
                for h in hits
            ]
        )

    @app.get("/api/graphs/<graph_name>/node")
    def graph_node(graph_name: str):
        graph = client.select_graph(graph_name)
        node_id = request.args.get("id")
        if not node_id:
            return jsonify({"error": "missing 'id' query parameter"}), 400
        node = queries.node_detail(graph, node_id)
        if node is None:
            return jsonify({"error": "node not found"}), 404
        return jsonify(node)

    @app.get("/api/graphs/<graph_name>/neighbors")
    def graph_neighbors(graph_name: str):
        graph = client.select_graph(graph_name)
        node_id = request.args.get("id")
        if not node_id:
            return jsonify({"error": "missing 'id' query parameter"}), 400
        limit = request.args.get("limit", type=int) or queries.DEFAULT_ROOT_LIMIT
        if public:  # `limit` is per direction: both together stay within the cap
            limit = min(limit, PUBLIC_MAX_RESULTS // 2) if limit > 0 else PUBLIC_MAX_RESULTS // 2
        server_cap = read_cap(graph, lift=not public) if request.args.get("offset") is not None else None
        if server_cap:  # a page the server would cut short would make the next offset skip neighbors
            limit = min(limit, server_cap - 1)
        result = queries.neighbors(graph, node_id, max(limit, 1), offset=request.args.get("offset", type=int))
        if result is None:
            return jsonify({"error": "node not found"}), 404
        result["page_size"] = max(limit, 1)  # a paging caller's next offset: offset + page_size
        return jsonify(result)

    @app.get("/api/graphs/<graph_name>/path")
    def graph_path(graph_name: str):
        graph = client.select_graph(graph_name)
        from_id = request.args.get("from")
        to_id = request.args.get("to")
        if not from_id or not to_id:
            return jsonify({"error": "missing 'from' or 'to' query parameter"}), 400
        max_depth = request.args.get("max_depth", type=int)
        if max_depth is None:  # absent (or not a number); an explicit 0 is out of range, not the default
            max_depth = queries.DEFAULT_PATH_DEPTH
        # any truthy value except an explicit "false"/"0" means directed
        directed = (request.args.get("directed", "true").lower() not in ("false", "0", "no"))
        if not 1 <= max_depth <= queries.MAX_ALLOWED_DEPTH:  # checked here: no exception's text is answered as is
            return jsonify({"error": f"max_depth must be between 1 and {queries.MAX_ALLOWED_DEPTH}, "
                                     f"got {max_depth}"}), 400
        try:
            result = queries.shortest_path(graph, from_id, to_id, max_depth, directed)
        except Exception as e:  # noqa: BLE001 -- e.g. FalkorDB query timeout: a clear message, not a 500
            msg = _query_error(e)
            if "timed out" in msg.lower():
                msg = ("path search timed out — try enabling 'Follow edge direction', "
                       "fewer max hops, or a graph with fewer dense hubs")
            return jsonify({"error": msg}), 400
        if result is None:
            return jsonify({"error": "one or both endpoints not found"}), 404
        return jsonify(result)

    @app.get("/api/graphs/<graph_name>/all")
    def graph_all(graph_name: str):
        graph = client.select_graph(graph_name)
        limit = _capped(request.args.get("limit", type=int) or queries.DEFAULT_ALL_LIMIT)
        # the whole graph, a page at a time: its nodes (`after`), then its edges (`edges_after`)
        after = request.args.get("after", type=int)
        if after is not None:
            return jsonify(queries.graph_nodes_page(graph, after, limit))
        edges_after = request.args.get("edges_after", type=int)
        if edges_after is not None:
            return jsonify(queries.graph_edges_page(graph, edges_after, limit))
        result = queries.all_nodes_and_edges(graph, limit)
        if public and len(result["edges"]) > PUBLIC_MAX_RESULTS:  # dense nodes: bound their edges too
            result["edges"] = result["edges"][:PUBLIC_MAX_RESULTS]
            result["truncated"] = True
        return jsonify(result)

    @app.post("/api/graphs/<graph_name>/communities")
    def graph_communities(graph_name: str):
        # Read-only: label-propagation community detection over the whole graph,
        # result scoped to the caller's on-canvas node ids (see detect_communities).
        graph = client.select_graph(graph_name)
        body = request.get_json(silent=True) or {}
        ids = body.get("ids") or None
        if public and (not isinstance(ids, list) or len(ids) > PUBLIC_MAX_RESULTS):
            # the canvas's node ids, as the viewer sends: never every node's assignment at once
            return jsonify({"error": f"'ids' must list at most {PUBLIC_MAX_RESULTS} node ids on this public viewer"}), 400
        try:
            return jsonify(queries.detect_communities(graph, ids))
        except Exception as e:  # noqa: BLE001 -- algo unsupported / query error -> 400, not 500
            return jsonify({"error": _query_error(e)}), 400

    @app.post("/api/graphs/<graph_name>/community-names")
    def graph_community_names(graph_name: str):
        # Optional AI enrichment: name each community from its representative member
        # symbols. Pure LLM over the samples the caller sends (no graph access), so
        # it degrades to a 503 -- not a 500 -- when the anthropic SDK or an API
        # credential (ANTHROPIC_API_KEY) is absent; the viewer then keeps its
        # heuristic names. See viewer/community_names.py.
        _not_public()
        body = request.get_json(silent=True) or {}
        communities = body.get("communities") or []
        if not communities:
            return jsonify({"labels": []})
        from auryn.viewer.community_names import label_communities

        try:
            return jsonify({"labels": label_communities(communities)})
        except ImportError as e:
            _logged("AI naming unavailable", e)
            return jsonify({"error": "AI naming unavailable: the anthropic package isn't installed"}), 503
        except Exception as e:  # noqa: BLE001 -- missing credential or API error
            _logged("AI naming unavailable", e)
            return jsonify({"error": "AI naming unavailable: no API credential, or the request failed "
                                     "(the details are in the viewer's log)"}), 503

    @app.post("/api/graphs/<graph_name>/query")
    def graph_query(graph_name: str):
        # Read-only: run_read_query goes through GRAPH.RO_QUERY, so a write clause
        # is refused by FalkorDB itself. Any query error (write attempt, bad
        # syntax, timeout) is the caller's problem -> 400 with the DB's message
        # (a fixed one in public mode), never an unhandled 500.
        if graph_name not in client.list_graphs():
            return jsonify({"error": "graph not found"}), 404
        body = request.get_json(silent=True) or {}
        cypher = (body.get("cypher") or "").strip()
        if not cypher:
            return jsonify({"error": "missing 'cypher' in request body"}), 400
        graph = client.select_graph(graph_name)
        try:
            limit, offset = body.get("limit", queries.DEFAULT_ALL_LIMIT), body.get("offset", 0)
            # type(), not isinstance: a JSON true/false is an int to isinstance ("limit": false would mean all)
            if type(limit) is not int or type(offset) is not int or limit < 0 or offset < 0:
                return jsonify({"error": "'limit' and 'offset' must be non-negative integers"}), 400
            result = queries.run_read_query(graph, cypher, _capped(limit), offset=offset, lift_cap=not public)
            # rows are capped, but one row can hold a collection (`RETURN collect(n)`): bound the page too
            if public and max(len(result["nodes"]), len(result["edges"])) > PUBLIC_MAX_RESULTS:
                return jsonify({"error": f"the result holds more than {PUBLIC_MAX_RESULTS} nodes or edges, the most "
                                         "this public viewer returns: narrow the query"}), 400
            response = jsonify(result)
            if public and response.content_length and response.content_length > PUBLIC_MAX_QUERY_BYTES:
                return jsonify({"error": f"the result is over {PUBLIC_MAX_QUERY_BYTES // (1024 * 1024)} MiB, the most "
                                         "this public viewer returns: narrow the query"}), 400
            return response
        except Exception as e:  # noqa: BLE001 -- surface any query error as 400
            return jsonify({"error": _query_error(e)}), 400

    @app.get("/api/graphs/<graph_name>/git-projects")
    def graph_git_projects(graph_name: str):
        _not_public()
        if graph_name not in client.list_graphs():
            return jsonify({"error": "graph not found"}), 404
        graph = client.select_graph(graph_name)
        projects = queries.git_tracked_projects(graph)
        for project in projects:  # the card shows this instead of a ref picker that can only fail
            blocker = _sync_blocker(project)
            if blocker:
                project["sync_unavailable"] = blocker
        return jsonify(projects)

    @app.get("/api/graphs/<graph_name>/git-refs")
    def graph_git_refs(graph_name: str):
        # The only endpoint besides git-sync that does real I/O beyond a Cypher
        # query: it fetches from the remote so the branch/tag list is current,
        # not whatever this cache last had. Still never writes to the graph.
        _not_public()
        from auryn.core.git_source import GitRepoCache, repos_cache_dir

        project_id = request.args.get("project_id")
        if not project_id:
            return jsonify({"error": "missing 'project_id' query parameter"}), 400
        if graph_name not in client.list_graphs():
            return jsonify({"error": "graph not found"}), 404

        graph = client.select_graph(graph_name)
        project = queries.node_detail(graph, project_id)
        if project is None or project["label"] != "Project":
            return jsonify({"error": "project not found"}), 404
        repo_uri = project["properties"].get("repo_uri")
        blocker = _sync_blocker(project)  # a missing repo_uri too
        if blocker:
            return jsonify({"error": blocker, "sync_unavailable": blocker}), 400  # as in git-projects
        refused = _remote_refusal(repo_uri)
        if refused:
            return jsonify({"error": refused}), 400
        try:
            with remote_guard.enforced():  # pins git to the address just checked
                refs = GitRepoCache(repo_uri, repos_cache_dir()).list_refs()
        except remote_guard.RemoteRefused as e:  # resolved differently since the check above
            _logged("git fetch refused", e)
            return jsonify({"error": _REMOTE_REFUSED}), 400
        except git.GitCommandError as e:
            _logged("git fetch failed", e)
            return jsonify({"error": _unreachable(repo_uri)}), 502
        return jsonify(refs)

    @app.post("/api/graphs/<graph_name>/git-sync")
    def graph_git_sync(graph_name: str):
        # The one write-capable endpoint in this file -- see module docstring.
        # Everything it needs (repo_uri/solution_name/dto_name_suffixes) comes from
        # the Project node's own properties, not a separate config store.
        _not_public()
        body = request.get_json(silent=True) or {}
        project_id = body.get("project_id")
        if not project_id:
            return jsonify({"error": "missing 'project_id' in request body"}), 400
        ref = body.get("ref") or None

        if graph_name not in client.list_graphs():
            return jsonify({"error": "graph not found"}), 404

        graph = client.select_graph(graph_name)
        project = queries.node_detail(graph, project_id)
        if project is None or project["label"] != "Project":
            return jsonify({"error": "project not found"}), 404
        props = project["properties"]
        blocker = _sync_blocker(project)  # a missing repo_uri too
        if blocker:
            return jsonify({"error": blocker, "sync_unavailable": blocker}), 400  # as in git-projects
        refused = _remote_refusal(props["repo_uri"])
        if refused:
            return jsonify({"error": refused}), 400
        # Only now: a refusal must not depend on the C# plugin being installed (auryn-core alone,
        # or with another language's plugin, serves the viewer too).
        from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync

        config = GitCSharpProjectConfig(
            repo_uri=props["repo_uri"],
            project_name=props["name"],
            solution_name=props.get("solution_name"),
            target_framework=props.get("target_framework"),
            dto_name_suffixes=tuple(props.get("dto_name_suffixes") or GitCSharpProjectConfig.dto_name_suffixes),
        )
        try:
            with remote_guard.enforced():  # pins git to the address just checked
                stats = sync(GraphWriter(graph), config, ref)
        except remote_guard.RemoteRefused as e:  # resolved differently since the check above
            _logged("git sync refused", e)
            return jsonify({"error": _REMOTE_REFUSED}), 400
        except UnknownRefError as e:
            # e.g. a ref typed into the UI's "Other (enter commit sha)" field
            # that doesn't actually exist -- a user-input problem, not a server
            # error, so this must never surface as an unhandled 500. Named from
            # the request, not the exception.
            _logged("git sync failed", e)
            msg = (f"{ref!r} does not match any branch, tag, or commit in the repository" if ref
                   else "the repository's default branch couldn't be resolved")
            return jsonify({"error": msg}), 400
        except ValueError as e:
            _logged("git sync failed", e)
            return jsonify({"error": "sync failed: the details are in the viewer's log"}), 400
        except git.GitCommandError as e:
            _logged("git sync failed", e)
            return jsonify({"error": _unreachable(props["repo_uri"])}), 502
        except RuntimeError as e:
            _logged("git sync failed", e)
            return jsonify({"error": "sync failed: the details are in the viewer's log"}), 500
        return jsonify(
            {
                "commit_sha": stats.commit_sha,
                "nodes_added": stats.nodes_added,
                "nodes_updated": stats.nodes_updated,
                "nodes_removed": stats.nodes_removed,
                "edges_added": stats.edges_added,
                "edges_updated": stats.edges_updated,
                "edges_removed": stats.edges_removed,
                "elapsed_seconds": stats.elapsed_seconds,
            }
        )

    return app
