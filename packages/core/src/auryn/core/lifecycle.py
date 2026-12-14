"""List and forget (delete) ingested repos -- the counter to ingest (ADR 0003).

Works entirely off the FalkorDB backend: an Auryn graph is one that carries a :Project
node (`<lang>://<name>`). A repo maps to a graph deterministically (core/project.py); the
default is one graph per repo, but several repos can share a graph (--graph-name). So `forget`
has two shapes:
  * dedicated graph (the repo is the only project in it): GRAPH.DELETE the whole graph;
  * shared graph: delete just that project's subgraph, prefix-scoped WITH THE TRAILING
    SEPARATOR so `acme` never takes `acme-api` with it, per-label so it uses the id range
    index, and via DETACH DELETE so inbound cross-repo edges are removed too.
"""

from __future__ import annotations

from dataclasses import dataclass, field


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
        raise ForgetError(f"no such graph: {graph_name!r}")
    g = client.select_graph(graph_name)
    by_name = _projects_in(g)
    if not by_name:
        raise ForgetError(f"{graph_name!r} is not an Auryn graph (no Project node)")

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


def execute_forget(client, plan: ForgetPlan) -> None:
    g = client.select_graph(plan.graph_name)
    if plan.mode == "drop_graph":
        g.delete()
        return
    # Preserve cross-repo references INTO this project before deleting it: demote each of its
    # still-referenced externally-visible nodes back to a placeholder (ADR 0004), so a consumer
    # repo keeps an unresolved edge rather than losing it to DETACH DELETE.
    from auryn.core.linkage import demote_cross_repo

    demote_cross_repo(g, [f"{lang}://{plan.project_name}" for lang in plan.languages])

    labels = _labels(g)
    for lang in plan.languages:
        prefix = f"{lang}://{plan.project_name}"
        lo, hi = prefix + "/", prefix + "/" + chr(0xFFFF)  # trailing "/" -> acme never takes acme-api
        for label in labels:
            # Two index-backed deletes per label -- the subtree by id range, the Project root by
            # exact id. NOT a single `id = exact OR (id >= lo AND id < hi)`: that OR form makes
            # FalkorDB drop the range's upper bound and delete sibling projects sorting after this
            # one (a shared-graph data-loss bug). DETACH also clears inbound cross-repo edges left
            # after demote_cross_repo has preserved the ones worth keeping.
            g.query(
                f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi DETACH DELETE n",
                {"lo": lo, "hi": hi},
            )
            g.query(f"MATCH (n:{label} {{id: $exact}}) DETACH DELETE n", {"exact": prefix})


def _labels(g) -> list[str]:
    # Exclude the system-wide labels (Entity/Embeddable) that ride on every/most nodes -- iterating
    # them here would make forget() re-delete the same nodes and _count_project_nodes() double-count
    # them (every node is also an :Entity). Callers want the dedicated per-kind labels only.
    from auryn.core.graph_client import _SHARED_LABELS

    return [r[0] for r in g.ro_query("CALL db.labels()").result_set if r[0] not in _SHARED_LABELS]


def _count_project_nodes(g, project_name: str, langs: list[str]) -> int:
    labels = _labels(g)
    total = 0
    for lang in langs:
        prefix = f"{lang}://{project_name}"
        lo, hi = prefix + "/", prefix + "/" + chr(0xFFFF)
        for label in labels:
            total += g.ro_query(
                f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi RETURN count(n)",
                {"lo": lo, "hi": hi},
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
    from auryn.core import hooks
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
        trigger = trigger or prior.trigger or default_trigger
    else:
        trigger = trigger or default_trigger
        # Persist only a per-repo override, never the install default (matches the CLI / ADR 0003).
        register_repo(
            RepoRegistration(
                local_dir=local_dir,
                graph_name=None if pinned else graph_name,  # never record a pinned job's graph
                project_name=project_name,
                trigger=None if trigger == default_trigger else trigger,
                filters=recorded_filters(filters),
                include_deps=ingest_deps_enabled(),
            )
        )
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
            and _in_work_tree(Path(r.local_dir).resolve(), top)]


def _in_work_tree(path, top) -> bool:
    """Whether `path` is `top` or below it with no `.git` of its own on the way down."""
    if not path.is_dir():  # deleted (or never checked out) without a `forget`: nothing to resync
        return False
    while path != top:
        if top not in path.parents or (path / ".git").exists():
            return False
        path = path.parent
    return True


def sibling_hooks_dirs(local_dir) -> dict:
    """Hooks directory -> the registered repo that runs it: every *other* repo registered with
    the `commit` trigger whose hooks directory is its own (Auryn writes no block to a redirected
    one) -- a linked worktree of the same repo, a directory registered inside the same work tree.
    Whatever sweeps `local_dir`'s hooks (`forget`, an install or refresh that finds them moved to
    a `core.hooksPath`) leaves these alone: the sibling still needs its block. A sibling that can't
    be asked (gone, no longer a repo) needs no hooks."""
    import subprocess

    from auryn.core import hooks
    from auryn.core.app_config import load_config

    cfg = load_config()
    users: dict = {}
    for r in cfg.repos:
        if r.local_dir == str(local_dir) or (r.trigger or cfg.resync_trigger) != "commit":
            continue
        try:
            if hooks.owns_hooks_dir(r.local_dir):
                users.setdefault(hooks.hooks_dir(r.local_dir).resolve(), r.local_dir)
        except (OSError, subprocess.CalledProcessError):
            continue
    return users


def unwire_commit_hooks(local_dir) -> bool:
    """Take the resync block out of `local_dir`'s git hooks, except from a hooks directory that
    another repo registered with the `commit` trigger runs -- a linked worktree of the same repo, a
    directory registered inside the same work tree -- and still needs. Every directory the
    uninstall sweeps is checked (a worktree with its own `core.hooksPath` still sweeps the common
    `.git/hooks` its siblings run). Returns whether nothing was kept.

    A kept block is rewritten in the current form: one written before `sync --if-registered` names
    a directory -- possibly `local_dir`, whose `sync` would then rebuild the graph just forgotten.
    So a kept hook whose begin marker lost its end marker (the old line under it would survive the
    rewrite), or one we can't rewrite, raises before anything is removed."""
    import subprocess

    from auryn.core import hooks

    try:
        swept = hooks.swept_dirs(local_dir)
    except (OSError, subprocess.CalledProcessError):  # gone, or no longer a git repo: nothing to take out
        return False
    users = sibling_hooks_dirs(local_dir)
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
