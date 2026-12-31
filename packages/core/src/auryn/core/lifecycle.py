"""List and forget (delete) ingested repos -- the counter to ingest (ADR 0003).

Works entirely off the FalkorDB backend: an Auryn graph is one that carries a :Project
node (`<lang>://<name>`). A repo maps to a graph deterministically (core/project.py); the
default is one graph per repo, but several repos can share a graph (--graph-name). So `forget`
has two shapes:
  * dedicated graph (the repo is the only project in it): GRAPH.DELETE the whole graph;
  * shared graph: delete just that project's subgraph, prefix-scoped WITH THE TRAILING
    SEPARATOR so `acme` never takes `acme-api` with it, per-label so it uses the id range
    index, and via DETACH DELETE so inbound cross-repo edges are removed too. Then reclaim the
    nodes outside every project's ids that only this repo used (its placeholders, framework
    routes, topics, HTTP seams) and re-run the post hooks, so the graph matches the remaining
    repos indexed without it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ProjectInfo:
    name: str
    languages: list[str]
    commit_shas: dict[str, str]  # lang -> short sha
    # lang -> why its deep pass can't run AT the current commit (a deep tool missing, or the deepen
    # daemon gave up after its retries) -- the same commit-scoped reason auryn_status reports.
    deep_unavailable: dict[str, str] = field(default_factory=dict)


@dataclass
class GraphInfo:
    graph_name: str
    projects: list[ProjectInfo]
    nodes: int
    edges: int


@dataclass
class ForgetPlan:
    graph_name: str
    mode: str  # "drop_graph" | "drop_project"
    project_name: str | None
    languages: list[str]
    nodes: int  # nodes that will be removed


class ForgetError(Exception):
    """A forget that can't proceed (unknown graph/project, or an ambiguous shared graph)."""


class NothingToForget(ForgetError):
    """There is no such graph, or no repo in it: a first index that failed can leave an empty one."""


def _projects_in(graph) -> dict[str, dict]:
    """Project nodes grouped by name -> {langs:set, shas:dict, deep_unavailable:dict}; {} if not an Auryn
    graph. A `deep_unavailable` reason counts only when stamped at the project's current commit."""
    try:
        rows = graph.ro_query(
            "MATCH (p:Project) RETURN p.id, p.name, p.commit_sha, "
            "CASE WHEN p.depth = 'fast' AND p.deep_unavailable_sha = p.commit_sha THEN p.deep_unavailable END"
        ).result_set
    except Exception:
        return {}
    by_name: dict[str, dict] = {}
    for pid, pname, sha, why in rows:
        lang = pid.split("://", 1)[0]
        info = by_name.setdefault(pname, {"langs": set(), "shas": {}, "deep_unavailable": {}})
        info["langs"].add(lang)
        info["shas"][lang] = (sha or "")[:12]
        if why:
            info["deep_unavailable"][lang] = str(why)
    return by_name


def list_ingested(client) -> list[GraphInfo]:
    """Every Auryn graph on the backend (those carrying a :Project node), with its
    project(s), languages, shas, and node/edge counts. Graphs that aren't Auryn's are
    skipped."""
    out: list[GraphInfo] = []
    for name in client.list_graphs():
        g = client.select_graph(name)
        by_name = _projects_in(g)
        if not by_name:
            continue
        nodes = g.ro_query("MATCH (n) RETURN count(n)").result_set[0][0]
        edges = g.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
        projects = [ProjectInfo(nm, sorted(v["langs"]), v["shas"], v["deep_unavailable"])
                    for nm, v in sorted(by_name.items())]
        out.append(GraphInfo(name, projects, nodes, edges))
    return out


def plan_forget(client, graph_name: str, project_name: str | None = None) -> ForgetPlan:
    """Decide what deleting a repo entails, without mutating anything (for confirmation /
    --dry-run). Raises ForgetError for an unknown graph/project or an ambiguous shared graph
    (multiple repos, no --project)."""
    if graph_name not in client.list_graphs():
        raise NothingToForget(f"no such graph: {graph_name!r}")
    g = client.select_graph(graph_name)
    by_name = _projects_in(g)
    if not by_name:
        raise NothingToForget(f"{graph_name!r} is not an Auryn graph (no Project node)")

    if project_name is None:
        if len(by_name) > 1:
            raise ForgetError(
                f"graph {graph_name!r} holds multiple repos ({', '.join(sorted(by_name))}); "
                "pass --project <name> to forget just one"
            )
        project_name = next(iter(by_name))
    elif project_name not in by_name:
        raise ForgetError(f"no project {project_name!r} in graph {graph_name!r} "
                          f"(have: {', '.join(sorted(by_name))})")

    langs = sorted(by_name[project_name]["langs"])
    if len(by_name) == 1:  # this repo IS the graph -> drop it wholesale
        total = g.ro_query("MATCH (n) RETURN count(n)").result_set[0][0]
        return ForgetPlan(graph_name, "drop_graph", project_name, langs, total)
    return ForgetPlan(graph_name, "drop_project", project_name, langs, _count_project_nodes(g, project_name, langs))


def execute_forget(client, plan: ForgetPlan, source_roots=()) -> None:
    """Carry out `plan`. `source_roots` are the forgotten repo's checkout folders, when known: the post
    hooks re-run as that repo with no files left, so a hook that records which source declared what (the
    GraphQL contract's `declared_by`) drops this repo's declarations."""
    g = client.select_graph(plan.graph_name)
    if plan.mode == "drop_graph":
        g.delete()
        return
    prefixes = [f"{lang}://{plan.project_name}" for lang in plan.languages]
    seams = delete_owned(g, prefixes)
    for prefix in prefixes:
        for label in _labels(g):
            g.query(f"MATCH (n:{label} {{id: $exact}}) DETACH DELETE n", {"exact": prefix})
    _reclaim_unreferenced(g, seams)
    _rerun_post_hooks(g, source_roots)


def delete_owned(g, prefixes: list[str]) -> list[str]:
    """Delete everything these `<lang>://<name>` projects own, but not their Project nodes: the caller
    deletes those last, so a failure half-way leaves the project there to be deleted again. Returns the
    seams (_seam_neighbours), for a second _reclaim_unreferenced once the Project nodes are gone."""
    from auryn.core.linkage import demote_cross_repo, in_projects, owned_ranges

    nested = _nested_projects(g, prefixes)
    # Preserve cross-repo references INTO this project before deleting it: demote each of its
    # still-referenced externally-visible nodes back to a placeholder (ADR 0004), so a consumer
    # repo keeps an unresolved edge rather than losing it to DETACH DELETE.
    demote_cross_repo(g, prefixes, nested)

    labels = _labels(g)
    seams = _seam_neighbours(g, prefixes, labels)  # before the delete: DETACH drops the edges that find them
    for prefix in prefixes:
        for label in labels:
            # Index-backed deletes per label -- the subtree by id range (one per separator); the
            # Project root goes by exact id, apart. NOT a single `id = exact OR (id >= lo AND id < hi)`: that OR
            # form makes FalkorDB drop the range's upper bound and delete sibling projects sorting
            # after this one (a shared-graph data-loss bug). DETACH also clears inbound cross-repo
            # edges left after demote_cross_repo has preserved the ones worth keeping.
            for lo, hi in owned_ranges(prefix):
                g.query(
                    f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi "
                    f"AND NOT {in_projects('n', 'nested')} DETACH DELETE n",
                    {"lo": lo, "hi": hi, "nested": nested},
                )
    _reclaim_unreferenced(g, seams)
    return seams


def _nested_projects(g, prefixes: list[str]) -> list[str]:
    """Other projects whose id continues one of `prefixes` -- `python://api.v2` under
    `python://api`. Their nodes fall in the forgotten project's "." range; every delete and count
    here leaves them out."""
    from auryn.core.linkage import PROJECT_ID_SEPS

    starts = tuple(p + sep for p in prefixes for sep in PROJECT_ID_SEPS)
    ids = [str(r[0]) for r in g.ro_query("MATCH (p:Project) RETURN p.id").result_set]
    return sorted(q for q in ids if q not in prefixes and q.startswith(starts))


def _seam_neighbours(g, prefixes: list[str], labels: list[str]) -> list[str]:
    """Ids of the nodes outside every project's ids that this project's nodes link to: its
    `extern://` placeholders, its framework routes (`pyapi://`, `javaapi://`), the `topic://` and
    `extern://http/` seams it publishes to or calls. Some are this project's alone, some are shared
    with the repos that stay; `_reclaim_unreferenced` tells them apart once the project is gone.
    One index seek per (prefix, range, label), expanded to the neighbours -- no scan."""
    from auryn.core.linkage import PROJECT_ID_SEPS, owned_ranges

    found: set[str] = set()
    for prefix in prefixes:
        for lo, hi in owned_ranges(prefix):
            for label in labels:
                rows = g.ro_query(
                    f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi WITH n MATCH (n)--(m) "
                    "WHERE NOT (m.id >= $lo AND m.id < $hi) RETURN DISTINCT m.id",
                    {"lo": lo, "hi": hi},
                ).result_set
                found.update(str(r[0]) for r in rows if r[0] is not None)
        rows = g.ro_query("MATCH (p:Project {id: $exact})--(m) RETURN DISTINCT m.id", {"exact": prefix}).result_set
        found.update(str(r[0]) for r in rows if r[0] is not None)
    # A node of ANY project -- this one's own, or a sibling's reached by a cross-repo edge -- is not
    # a seam.
    projects = [str(r[0]) for r in g.ro_query("MATCH (p:Project) RETURN p.id").result_set]
    starts = tuple(p + sep for p in projects for sep in PROJECT_ID_SEPS)
    return sorted(i for i in found if i not in projects and not i.startswith(starts))


def _reclaim_unreferenced(g, seams: list[str]) -> int:
    """Delete each seam node the deleted project leaves with no edge at all -- the placeholders,
    routes and topics only it used. A seam a remaining repo still links to keeps that edge and
    stays. Test and delete are one query, the same way a sync reclaims its orphaned placeholders
    (graph_sync._reclaim_orphan_placeholders). Seams whose last edge is a derived one (the HTTP
    stitch's EXPOSES_ENDPOINT) are left to that hook's GC (see _rerun_post_hooks), and so are the seams
    whose owners are recorded in a property rather than an edge: a GraphQL operation lists the sources
    that declare it in `declared_by`, and a repo that stays may declare one nobody else links to."""
    from auryn.core.graph_client import _LIST_CHUNK, SHARED_NODE_LABEL

    reclaimed = 0
    for i in range(0, len(seams), _LIST_CHUNK):  # a repo can use thousands of placeholders (#975)
        rows = g.query(
            f"UNWIND $ids AS sid MATCH (n:{SHARED_NODE_LABEL} {{id: sid}}) "
            "WHERE NOT (n)--() AND size(coalesce(n.declared_by, [])) = 0 "
            "WITH n, n.id AS gone DELETE n RETURN count(gone)",
            {"ids": seams[i:i + _LIST_CHUNK]},
        ).result_set
        reclaimed += int(rows[0][0]) if rows and rows[0][0] else 0
    return reclaimed


def _rerun_post_hooks(g, source_roots=()) -> None:
    """Re-run the post hooks over what is left, as an ingest does after its languages: each
    rebuilds its derived layer from the remaining graph (the HTTP seam's EXPOSES/INVOKES edges and
    `resolved` flags, framework routes, topics, image flags) and GCs the seam nodes only the
    forgotten repo held. There is no repo to read, so the source lists no files: the hooks that
    read their repo take their graph-only path (grpc-contract keeps the contract it has); a local
    hook that needs real files fails alone, logged (see ingest.run_post_hooks). The source is the
    forgotten repo (its folder, when known), so a hook that keys ownership by source drops that repo's
    share; one pass per folder (a project is rarely registered from more than one). Install-wide
    disables apply."""
    from auryn.core.app_config import effective_disabled_hooks
    from auryn.core.graph_client import GraphWriter
    from auryn.core.ingest import run_post_hooks

    disabled = effective_disabled_hooks(None)
    for root in list(source_roots) or [None]:
        run_post_hooks(GraphWriter(g), _NoFiles(root), "", disabled=disabled)


class _NoFiles:
    """The source `forget` hands the post hooks: no repo, so no files. A hook that reads its repo
    (grpc-contract's `.proto`, graphql-schema's SDL) sees an empty one and takes its graph-only path
    instead of failing on None. It stands for the forgotten repo, so it carries that repo's folder as
    `_root` -- the identity an ingest source has -- when it is known."""

    def __init__(self, root=None):
        if root is not None:
            self._root = Path(root).expanduser().resolve()

    def list_files(self, *_args, **_kwargs):
        return iter(())

    def list_files_glob(self, *_args, **_kwargs):
        return iter(())

    def read_blob(self, blob_sha):
        raise KeyError(blob_sha)


def _labels(g) -> list[str]:
    # Exclude the system-wide labels (Entity/Embeddable) that ride on every/most nodes -- iterating
    # them here would make forget() re-delete the same nodes and _count_project_nodes() double-count
    # them (every node is also an :Entity). Callers want the dedicated per-kind labels only.
    from auryn.core.graph_client import _SHARED_LABELS

    return [r[0] for r in g.ro_query("CALL db.labels()").result_set if r[0] not in _SHARED_LABELS]


def _count_project_nodes(g, project_name: str, langs: list[str]) -> int:
    from auryn.core.linkage import in_projects, owned_ranges

    labels = _labels(g)
    prefixes = [f"{lang}://{project_name}" for lang in langs]
    nested = _nested_projects(g, prefixes)
    total = 0
    for prefix in prefixes:
        for label in labels:
            for lo, hi in owned_ranges(prefix):
                total += g.ro_query(
                    f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi "
                    f"AND NOT {in_projects('n', 'nested')} RETURN count(n)",
                    {"lo": lo, "hi": hi, "nested": nested},
                ).result_set[0][0]
            total += g.ro_query(
                f"MATCH (n:{label} {{id: $exact}}) RETURN count(n)", {"exact": prefix}
            ).result_set[0][0]
    return total


def wire_trigger(
    local_dir, graph_name: str, project_name: str | None = None, trigger: str | None = None,
    filters: dict | None = None,
) -> dict:
    """Register a repo and set up its resync trigger per the user's install-time choice (ADR 0003).

    This is the SHARED post-ingest step for BOTH the CLI (`ingest`) and the MCP index tools, so
    agent-driven and human-driven ingestion have identical effects -- an MCP ingest can never
    silently skip what a CLI ingest does. The repo is registered, then the install-wide
    ``[resync].trigger`` the user picked at install time is honoured (unless `trigger` overrides
    it): ``commit`` installs the git hooks, ``save`` starts the folder watcher, ``manual`` sets
    up nothing. `local_dir` is None for a remote-URI ingest with no local checkout, in which case
    registry/trigger are skipped. `filters` are the file filters the ingest just ran with (the
    `ingest_directory` keywords; None = none): they are recorded with the dependency policy in force, so
    a rebuild indexes the same files. Returns a status dict describing what was wired."""
    from auryn.core.app_config import RepoRegistration, get_repo, load_config, recorded_filters, register_repo
    from auryn.core.dep_policy import ingest_deps_enabled
    from auryn.core.project import pinned_graph

    if local_dir is None:
        return {
            "registered": False,
            "trigger": None,
            "note": "no local checkout; resync trigger not wired -- clone locally, then `auryn sync`",
        }

    local_dir = str(local_dir)
    default_trigger = load_config().resync_trigger  # the install-time choice
    pinned = pinned_graph() is not None and graph_name == pinned_graph()
    prior = get_repo(local_dir) if pinned else None
    if prior is not None:
        # A job pinned to its own graph (a pull request's) leaves the checkout's registration as it
        # was -- its graph, project name, trigger and filters -- so a later unpinned sync is unchanged.
        kept = prior.trigger or default_trigger
        if trigger is not None and trigger != kept:
            # Setting up another one would change nothing (the hook and the watcher go by the registration)
            # and report a trigger the repo doesn't have.
            return {"registered": True, "trigger": kept,
                    "note": f"AURYN_GRAPH fixes this run's graph, so the repo keeps its own trigger ({kept}, not "
                            f"{trigger}) -- index it without AURYN_GRAPH to change that"}
        trigger = kept
    else:
        trigger = trigger or default_trigger
        # Persist only a per-repo override, never the install default (matches the CLI / ADR 0003).
        register_repo(
            RepoRegistration(
                local_dir=local_dir,
                graph_name=None if pinned else graph_name,  # never record a pinned job's graph
                # Only a name other than the folder's own is stored (`registered_project_name`
                # falls back to the folder): a local `ingest repo .` names its project "." and
                # `repo.git` names it "repo", and without the stored name `sync`/`forget` would
                # look for the folder's name -- a second project, and a registration left behind.
                project_name=None if project_name == Path(local_dir).name else project_name,
                trigger=None if trigger == default_trigger else trigger,
                filters=recorded_filters(filters),
                include_deps=ingest_deps_enabled(),
            )
        )
    return set_up_trigger(local_dir, trigger)


def set_up_trigger(local_dir, trigger: str | None = None) -> dict:
    """Set up the resync trigger of the repo registered at `local_dir`, and nothing else: its
    registration (graph and project name, file filters, dependency policy, trigger) stays as it is.
    `trigger` None is the repo's own, else the install-wide one, as the hooks and the watcher read
    it. It is wire_trigger's second half; `auryn install` runs it alone for a repo that is registered
    already, which it resyncs: a `sync` sets up no trigger, and the hooks may be gone (`auryn
    uninstall`) or never installed (the trigger was another one). Returns wire_trigger's status dict."""
    from auryn.core import hooks
    from auryn.core.app_config import get_repo, load_config

    local_dir = str(local_dir)
    if trigger is None:
        reg = get_repo(local_dir)
        trigger = (reg.trigger if reg else None) or load_config().resync_trigger
    status: dict = {"registered": True, "trigger": trigger}

    if trigger == "commit":
        if hooks.is_git_repo(local_dir):
            # `.`, not `local_dir`: linked worktrees share one hooks directory, so the hook resyncs
            # the work tree git runs it in, if it is registered (see commit_resync_targets).
            # A hooks directory that isn't the repo's own gets no block, and the old one is swept
            # out -- but not from the common hooks a registered sibling worktree still runs.
            keep = [] if hooks.owns_hooks_dir(local_dir) else list(sibling_hooks_dirs(local_dir))
            wired = hooks.install(local_dir, commit_hook_command(), keep=keep)
            status["hooks_installed"] = "post-commit" in wired  # the one an ordinary commit runs
            if not wired and not hooks.owns_hooks_dir(local_dir):
                status["note"] = ("the hooks directory is outside this repo's git dir (core.hooksPath, or a "
                                  "symlinked .git/hooks: tracked or shared hooks); hook skipped -- use "
                                  "`--trigger save` or `auryn sync`")
            elif "post-commit" not in wired:
                status["note"] = ("this repo's own post-commit hook isn't an enabled shell script, so "
                                  "commits won't resync -- use `--trigger save` or `auryn sync`")
        else:
            status["hooks_installed"] = False
            status["note"] = "commit trigger needs a git repo; hook skipped -- use `auryn sync`"
    elif trigger == "save":
        from auryn.core import watcher

        status["watcher_running"] = bool(watcher.ensure_watcher())
    return status


def index_command(work_tree) -> tuple[str, str, list[str]]:
    """The `auryn` command that brings the graph of the repo at `work_tree` (the top folder of a git
    work tree) up to date, as ("index" | "resync", the folder it runs on, the arguments).

    A repo no agent session would find a graph for gets `ingest dir`: the CLI twin of the MCP
    `index_repository` tool, so the graph name, project name, trigger and registration are the ones
    an agent indexing it would have made. One a session would find a graph for -- registered
    itself, or a linked worktree whose main checkout is (the SessionStart hook's own lookup, see
    session_hook.registered_graph) -- gets `sync` on the registered folder: what the commit hook
    runs. It keeps the registered graph and project name, and writes nothing when the code hasn't
    changed."""
    from auryn.core.session_hook import registered_graph

    found = registered_graph(Path(work_tree))
    if found is None:
        return "index", str(work_tree), ["ingest", "dir", str(work_tree)]
    folder = found[1].local_dir
    return "resync", folder, ["sync", folder]


# What the detached process of an index runs (see index_in_background): the command it is given,
# and then one last line under that run's mark. The log is shared by every run and the command
# says nothing once it has died, so without this line its reader can't tell this run's end from an
# earlier run's, or a failed run from one still running. A command that can't be started is a
# failed run like any other: the line is written for it too, after one that says why.
_RUN_AND_MARK = (
    "import subprocess, sys\n"
    "try:\n"
    "    code = subprocess.call(sys.argv[2:])\n"
    "except OSError as e:\n"
    "    print(f'Could not start the index: {e}', flush=True)\n"
    "    code = 1\n"
    "print(f'--- {sys.argv[1]} ' + ('done' if code == 0 else f'failed (exit code {code})'), flush=True)\n"
    "sys.exit(code if 0 <= code <= 255 else 1)\n"
)


@dataclass(frozen=True)
class BackgroundIndex:
    """An index that index_in_background started: its process, the log it writes to, where in
    that log its own output begins, and the mark of this run there. The run's last line in the log
    is `--- MARK done`, or `--- MARK failed (exit code N)`."""

    process: Any  # the subprocess.Popen
    log_path: Path
    log_start: int
    mark: str = "index"

    def follow(self, seconds: float, progress: Callable[[list[str]], None] = lambda lines: None) -> int | None:
        """Watch the index for up to `seconds`. A few times a second `progress` gets the lines it has
        written since the last call (an empty list when it wrote none). Returns its exit code, or
        None when it is still running then. The index is a process of its own: one that is left
        early, by the time running out or by Ctrl-C (the KeyboardInterrupt passes through), runs on."""
        import time

        deadline = time.monotonic() + seconds
        position, pending = self.log_start, b""
        while True:
            code = self.process.poll()  # asked before the read, so the last read holds all it wrote
            try:
                with open(self.log_path, "rb") as log:
                    log.seek(position)
                    chunk = log.read()
            except OSError:  # the log was removed under us: nothing more to show
                chunk = b""
            position += len(chunk)
            *whole, pending = (pending + chunk).split(b"\n")
            if code is not None and pending:  # a last line with no line end
                whole, pending = [*whole, pending], b""
            progress([line.decode("utf-8", "replace").rstrip("\r") for line in whole])
            if code is not None or time.monotonic() >= deadline:
                return code
            time.sleep(0.2)


def index_in_background(args: list[str]) -> BackgroundIndex:
    """Start `auryn ARGS` -- the arguments index_command gave -- in a detached process and return
    at once: how `auryn install` builds the graph of the repo it runs in, so the first agent session
    there starts with one. The caller can watch it for a while (BackgroundIndex.follow) or leave.

    The command is the CLI itself, started the way the save watcher starts a resync (see
    watcher.run_watcher), and it outlives the caller. Its output is appended to the index log
    (home.index_log_path) between a line naming the command and a line saying how it ended, both
    under a mark that is this run's own (see _RUN_AND_MARK). Raises OSError when it can't be started."""
    import secrets
    import shlex
    import subprocess
    import sys
    import time

    from auryn.core.home import index_log_path

    log_path = index_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    mark = f"index {secrets.token_hex(3)}"
    # Opened in a `with` so this process always releases its copy of the fd; the detached child
    # keeps its own for stdout/stderr.
    with open(log_path, "ab") as log:
        log.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {mark}: auryn {shlex.join(args)}\n".encode())
        log.flush()
        log_start = log.tell()
        process = subprocess.Popen(
            [sys.executable, "-P", "-c", _RUN_AND_MARK, mark, sys.executable, "-P", "-m", "auryn", *args],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True,
        )
    return BackgroundIndex(process, log_path, log_start, mark)


def commit_hook_command() -> list[str]:
    """The command the `commit` trigger's git hooks run (see commit_resync_targets for why `.`)."""
    import sys

    return [sys.executable, "-P", "-m", "auryn", "sync", "--if-registered", "."]


def commit_resync_targets(work_tree) -> list[str]:
    """The registered repos a git hook running in `work_tree` resyncs: those with the `commit`
    trigger that are `work_tree` itself or a directory inside it, but not inside a work tree nested
    in it (a linked worktree placed there, a submodule), which commits through hooks of its own.

    Linked worktrees of one repo share its hooks directory, so the hook can't name the repo it
    resyncs: whichever worktree was ingested last would own it, and a commit in any other would
    resync that one. Git runs a hook from the top of the committing work tree, so the hook passes
    `.` and this picks what is registered there -- nothing for a worktree nobody ingested (`git
    worktree add` alone runs post-checkout in the new one). No git call: git hands its hooks a
    GIT_DIR, which would answer for the committing repo whatever directory it was asked about."""
    from pathlib import Path

    from auryn.core.app_config import load_config

    cfg = load_config()
    top = Path(work_tree).resolve()
    return [r.local_dir for r in cfg.repos
            if (r.trigger or cfg.resync_trigger) == "commit"
            and in_work_tree(Path(r.local_dir).resolve(), top)]


def in_work_tree(path, top) -> bool:
    """Whether `path` is `top` or below it with no `.git` of its own on the way down."""
    if not path.is_dir():  # deleted (or never checked out) without a `forget`: nothing to resync
        return False
    while path != top:
        if top not in path.parents or (path / ".git").exists():
            return False
        path = path.parent
    return True


def sibling_hooks_dirs(local_dir, leaving=()) -> dict:
    """Hooks directory -> the registered repo that runs it: every *other* repo registered with
    the `commit` trigger whose hooks directory is its own (Auryn writes no block to a redirected
    one) -- a linked worktree of the same repo, a directory registered inside the same work tree.
    Whatever sweeps `local_dir`'s hooks (`forget`, an install or refresh that finds them moved to
    a `core.hooksPath`) leaves these alone: the sibling still needs its block. A sibling that can't
    be asked (gone, no longer a repo) needs no hooks, nor does one in `leaving` (deregistered in
    the same `forget`)."""
    import subprocess

    from auryn.core import hooks
    from auryn.core.app_config import load_config

    cfg = load_config()
    users: dict = {}
    for r in cfg.repos:
        if (r.local_dir == str(local_dir) or r.local_dir in leaving
                or (r.trigger or cfg.resync_trigger) != "commit"):
            continue
        try:
            if hooks.owns_hooks_dir(r.local_dir):
                users.setdefault(hooks.hooks_dir(r.local_dir).resolve(), r.local_dir)
        except (OSError, subprocess.CalledProcessError):
            continue
    return users


def unwire_commit_hooks(local_dir, leaving=()) -> bool:
    """Take the resync block out of `local_dir`'s git hooks, except from a hooks directory that
    another repo registered with the `commit` trigger runs -- a linked worktree of the same repo, a
    directory registered inside the same work tree -- and still needs. Every directory the
    uninstall sweeps is checked (a worktree with its own `core.hooksPath` still sweeps the common
    `.git/hooks` its siblings run). Returns whether nothing was kept.

    A kept block is rewritten in the current form: one written before `sync --if-registered` names
    a directory -- possibly `local_dir`, whose `sync` would then rebuild the graph just forgotten.
    So a kept hook whose begin marker lost its end marker (the old line under it would survive the
    rewrite), or one we can't rewrite, raises before anything is removed.

    `leaving`: other folders being deregistered in the same `forget`; they are no siblings to keep
    hooks for (two worktrees forgotten together would otherwise each keep the shared hooks for the
    other, and both registrations then go, leaving the hooks orphaned)."""
    import subprocess

    from auryn.core import hooks

    try:
        swept = hooks.swept_dirs(local_dir)
    except (OSError, subprocess.CalledProcessError):  # gone, or no longer a git repo: nothing to take out
        return False
    users = sibling_hooks_dirs(local_dir, leaving)
    kept = [d for d in swept if d.resolve() in users]
    for d in kept:
        bad = hooks.unclosed_block(d)
        if bad:
            raise ValueError(f"{bad}: an auryn begin marker without its end marker -- remove it by hand")
    for d in kept:  # errors propagate: `forget` stops before the sibling's hooks are touched
        if hooks.has_block(d):
            hooks.install(users[d.resolve()], commit_hook_command())
    hooks.uninstall(local_dir, keep=kept)
    return not kept


def refresh_resync_hooks() -> list[str]:
    """Re-point the git hooks of every commit-triggered registered repo at this interpreter where
    they name another (see hooks.refresh). The MCP server calls it on start: an agent's launcher
    may move Auryn to a new interpreter on any upgrade -- a new `uvx` pin is a new uv cache
    environment -- and the hooks written by the old one would keep running the old version, or
    nothing at all once the cache is cleaned. It also moves a block written before
    `sync --if-registered .` to the current form. Linked worktrees share one hooks directory, which
    gets the same block from every one of them, so it is refreshed once. A repo whose directory or
    hooks can't be read is skipped. Returns the repos whose hooks were rewritten."""
    import subprocess

    from auryn.core import hooks
    from auryn.core.app_config import load_config

    cfg = load_config()
    by_hooks_dir: dict = {}
    for reg in cfg.repos:  # in registration order, so the last one registered wins a shared directory
        if (reg.trigger or cfg.resync_trigger) != "commit":
            continue
        try:
            by_hooks_dir[hooks.hooks_dir(reg.local_dir).resolve()] = reg.local_dir
        except (OSError, subprocess.CalledProcessError):  # gone, or no longer a git repo
            continue
    refreshed = []
    for local_dir in by_hooks_dir.values():
        try:
            # A repo whose hooks moved to a `core.hooksPath` has its old block swept out -- not
            # from the common hooks a registered sibling still runs (as `forget` spares them).
            keep = [] if hooks.owns_hooks_dir(local_dir) else list(sibling_hooks_dirs(local_dir))
            if hooks.refresh(local_dir, commit_hook_command(), keep=keep):
                refreshed.append(local_dir)
        except (OSError, ValueError, subprocess.CalledProcessError):  # ValueError: a hook that isn't text
            continue
    return refreshed
