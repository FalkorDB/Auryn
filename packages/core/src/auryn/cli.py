"""Command-line entrypoint. Onboarding: `auryn install` / `uninstall` (register the MCP
server + skill with detected agents; choose local-lite vs remote FalkorDB) and `serve` / `stop`
(the lazy local FalkorDB daemon). Core: `auryn run <name>`, `view`, `mcp`,
`git-sync <name>`, `ingest <dir|repo>`, and `quickstart <dir>` (zero-setup embedded ingest+view).

For the local backend, `view`/`mcp`/`ingest`/`run`/`git-sync` resolve their connection via
ensure_server(), which starts the bundled FalkorDB on demand; the graph defaults to one per
repository (CLAUDE_PROJECT_DIR for the agent-spawned MCP server, else the path/cwd) -- except for
`run`/`git-sync`, which aren't tied to a repo and keep their `--graph-name` default of `auryn`.

Adding a new ingestor never requires touching this file: `run` dynamically attaches
a subcommand for every ingestor discovered by discover_ingestors() that implements
build_cli_command() (see BaseIngestor.build_cli_command / CONTRIBUTING.md).
`git-sync` is wired directly here instead, since it isn't a BaseIngestor (its
lifecycle -- a persistent repo cache, a commit marker, real deletions -- doesn't
fit BaseIngestor.run()'s stateless contract; see ingestors/csharp/git_sync.py).
`ingest` drives the multi-language endpoint (core/ingest.py) over a whole source at
once -- a git repo (`ingest repo`) or a local directory tree (`ingest dir`) -- and is
the CLI twin of the MCP `ingest_repository`/`ingest_directory` tools.
"""

from __future__ import annotations

import dataclasses
import io
import posixpath
import re
import os
import sys
import weakref
from collections.abc import Iterator, Mapping

import click

from auryn.core.graph_client import FalkorDBConfig, GraphWriter, connect, connect_client
from auryn.core.logging_config import setup_logging
from auryn.core.nudge_hook import AGENTS as HOOK_AGENTS
from auryn.core.registry import discover_ingestors

# A character the CLI prints in several messages (install summaries, progress output).
_PROBE_CHAR = "\u2192"  # →


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 when the active codec cannot represent the
    Unicode the CLI prints. On Windows, both console streams and redirects default to a
    locale codec (cp1252 in Western locales), which raises UnicodeEncodeError on arrows,
    dots and box characters instead of writing them. Leave every other stream alone: a
    wrapper that already speaks UTF-8 (the MCP server's JSON-RPC stdio) and capture
    buffers used by tests must not be rewrapped."""
    for stream in (sys.stdout, sys.stderr):
        if not isinstance(stream, io.TextIOWrapper):
            continue
        try:
            _PROBE_CHAR.encode(stream.encoding or "ascii")
        except (LookupError, UnicodeEncodeError):
            stream.reconfigure(encoding="utf-8", errors="replace")


@click.group()
@click.option("-v", "--verbose", is_flag=True, default=False,
              help="Log every file as it's parsed (a live progress line per file). Off by default; "
                   "also settable with AURYN_VERBOSE=1. On the pooled C#/PL/SQL parsers, verbose "
                   "also parses sequentially so a crash pinpoints the offending file.")
def cli(verbose: bool) -> None:
    """Extracts structural metadata from various sources into a FalkorDB graph."""
    from auryn.core import progress

    _ensure_utf8_stdio()
    setup_logging()
    # --verbose only ever forces per-file logging ON; absence leaves AURYN_VERBOSE as-is, so an
    # externally-set env var still enables it (e.g. for the MCP server or a wrapper script).
    if verbose:
        progress.set_verbose(True)


class _LazyConnection(Mapping):
    """`ctx.obj` for the `run` / `git-sync` groups: a one-key mapping whose `falkordb_config` is
    resolved on first READ, not in the group callback. click runs that callback even for
    `auryn run <name> --help`, and resolving the configured backend starts the local FalkorDB
    (see _resolve_connection). Asking whether the key is there resolves nothing."""

    def __init__(self, host, port, username, password, ssl, graph_name) -> None:
        from auryn.core.project import pinned_graph

        self._args = (host, port, username, password, ssl)
        self._graph_name = graph_name or pinned_graph() or "auryn"  # --graph-name, else the job's pin
        self._config: FalkorDBConfig | None = None

    def __getitem__(self, key: str) -> FalkorDBConfig:
        if key != "falkordb_config":
            raise KeyError(key)
        if self._config is None:
            host, port, username, password, ssl = self._args
            # "given", not "truthy": `--port 0` or an empty `--password ""` was still asked for
            if not host and (port is not None or username is not None or password is not None or ssl):
                # These used to apply to the old `localhost` default. Dropping them silently would
                # send the run to the configured backend instead of the server they describe.
                raise click.UsageError(
                    "--port / --username / --password / --ssl need --host as well; "
                    "without --host the configured backend is used.")
            self._config = dataclasses.replace(_resolve_connection(*self._args), graph_name=self._graph_name)
        return self._config

    def __contains__(self, key: object) -> bool:
        return key == "falkordb_config"

    def __iter__(self) -> Iterator[str]:
        return iter(("falkordb_config",))

    def __len__(self) -> int:
        return 1


@click.group()
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--graph-name", default=None, help="Target graph name. Default: AURYN_GRAPH, else 'auryn'.")
@click.pass_context
def run(
    ctx: click.Context,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    ssl: bool,
    graph_name: str | None,
) -> None:
    """Run a registered ingestor against a FalkorDB instance."""
    # Deliberately just stashes how to reach FalkorDB, without resolving or connecting --
    # that would run even for `auryn run <name> --help`, since click invokes a group's
    # callback before dispatching to its subcommand.
    ctx.obj = _LazyConnection(host, port, username, password, ssl, graph_name)


def _attach_ingestor_commands() -> None:
    for ingestor_cls in discover_ingestors().values():
        try:
            command = ingestor_cls.build_cli_command()
        except NotImplementedError:
            continue
        run.add_command(command)


def _resolve_connection(
    host: str | None, port: int | None, username: str | None, password: str | None, ssl: bool
) -> FalkorDBConfig:
    """A ready-to-connect FalkorDBConfig. An explicit ``--host`` means "connect directly there";
    otherwise resolve the configured backend and, for the local one, lazily start its daemon.
    So a fresh machine with no config still works (defaults to a local, on-demand FalkorDB)."""
    if host:
        return FalkorDBConfig(host=host, port=port or 6379, username=username, password=password, ssl=ssl)
    from auryn.core.app_config import load_backend
    from auryn.core.server_manager import ensure_server

    return ensure_server(load_backend())


def _purge_git_info_backend() -> int:
    """Remove Git-information nodes from every graph on the configured backend."""
    from auryn.core.git_info import purge_git_info

    client = connect_client(_resolve_connection(None, None, None, None, False))
    return sum(purge_git_info(GraphWriter(client.select_graph(name))) for name in client.list_graphs())


def _migrate_schema_if_stale(host, port, username, password, ssl) -> None:
    """If this machine last ingested under a schema-incompatible older Auryn (#851, #860), warn once per
    graph on the target DB that holds a changed language, with the manual forget + ingest steps. No
    graph is deleted or rebuilt (see schema_migration). The stamp advances when the command targets the
    configured backend (no explicit --host)."""
    from auryn.core.schema_migration import graph_schema, warn_if_stale

    def read_graph_languages() -> dict[str, tuple[set[str], int | None]]:
        # Per graph: its projects' languages and the schema it was built under (None = unrecorded).
        client = connect_client(_resolve_connection(host, port, username, password, ssl))
        return {name: graph_schema(client.select_graph(name)) for name in client.list_graphs()}

    warn_if_stale(read_graph_languages, target=f"{host}:{port or 6379}" if host else "the configured DB",
                  stamps=host is None)


@cli.command("view")
@click.option("--host", default="127.0.0.1", show_default=True, help="Host the viewer's web server binds to.")
@click.option("--port", default=8080, show_default=True, type=int, help="Port the viewer's web server binds to.")
@click.option("--falkordb-host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--falkordb-port", default=None, type=int, help="FalkorDB port (only with --falkordb-host).")
@click.option("--falkordb-username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--falkordb-password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--falkordb-ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--public", is_flag=True, default=False,
              help="For a viewer anyone can reach: graph reads only (no git sync, git endpoints or AI naming), "
                   "keyword search, and at most 2,000 nodes per request. Bound query time with FalkorDB's TIMEOUT_MAX.")
@click.option("--default-graph", default=None,
              help="The graph the page opens on for a visitor who hasn't picked one yet.")
def view(
    host: str,
    port: int,
    falkordb_host: str | None,
    falkordb_port: int | None,
    falkordb_username: str | None,
    falkordb_password: str | None,
    falkordb_ssl: bool,
    public: bool,
    default_graph: str | None,
) -> None:
    """Serve a web UI for browsing every graph on a FalkorDB instance."""
    from auryn.viewer.app import create_app

    config = _resolve_connection(falkordb_host, falkordb_port, falkordb_username, falkordb_password, falkordb_ssl)
    app = create_app(connect_client(config), host, public=public, default_graph=default_graph)
    click.echo(f"Serving graph viewer on http://{host}:{port}" + (" (public: read-only)" if public else ""))
    app.run(host=host, port=port)


@cli.command("mcp")
@click.option("--graph-name", default=None, help="Graph to expose. Default: one per repo, from CLAUDE_PROJECT_DIR/cwd.")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--resync", type=click.Choice(["manual", "commit", "save"]), default=None,
              help="How a repo indexed for the first time is kept fresh, unless the agent says otherwise. "
                   "Default: the install-time choice.")
def mcp_serve(
    graph_name: str | None,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    ssl: bool,
    resync: str | None,
) -> None:
    """Serve an MCP server exposing curated tools over one graph (stdio transport).

    This is what Claude Code launches after `auryn install`; the graph defaults to one per
    repository (derived from CLAUDE_PROJECT_DIR), and for the local backend the FalkorDB daemon
    is started on demand. See auryn/mcp/server.py for the tool set."""
    import contextlib
    import threading

    from auryn.core import lifecycle
    from auryn.core.project import (
        default_graph_name, enter_editor_workspace, pinned_graph, resolve_project_root, started_in_plugin_folder,
    )
    from auryn.core.session_hook import graph_name_for
    from auryn.mcp.server import create_server

    enter_editor_workspace()

    def refresh_hooks() -> None:
        with contextlib.suppress(Exception):  # best effort: it must never take the server down
            lifecycle.refresh_resync_hooks()

    # This interpreter may be new (an upgraded `uvx` pin, a recreated venv): re-point the resync
    # hooks of registered repos at it. Off the startup path (a git call or two per repo), and not a
    # daemon thread, so a server that exits at once still finishes the hook files it started.
    threading.Thread(target=refresh_hooks, name="refresh-resync-hooks").start()
    config = _resolve_connection(host, port, username, password, ssl)
    # The repo's registered graph first: a linked worktree (or a subdirectory) of an indexed repo
    # uses the graph its main checkout was indexed into, and a custom --graph-name ingest is found.
    fixed_graph = graph_name is not None or pinned_graph() is not None
    graph_name = graph_name or graph_name_for(resolve_project_root()) or default_graph_name()
    # An explicit --host is an ad-hoc connection the background embed daemon (which reconnects via
    # the configured backend) might not match, so force inline embedding for this server's ingests.
    server = create_server(connect_client(config), graph_name, embed=("inline" if host else None),
                           follow_open_folder=started_in_plugin_folder(), fixed_graph=fixed_graph, resync=resync)
    server.run("stdio")


@cli.command("embed")
@click.option("--graph-name", default=None, help="Graph to embed. Default: one per repo, from CLAUDE_PROJECT_DIR/cwd.")
@click.option("--model", default=None, help="Embedding model id. Default: the local fastembed code model.")
@click.option("--reembed", is_flag=True, default=False,
              help="Drop the vector index and re-embed the whole graph from scratch (use when switching models).")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
def embed(
    graph_name: str | None,
    model: str | None,
    reembed: bool,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    ssl: bool,
) -> None:
    """Compute vector embeddings for a graph's callables/types/files now, then build the vector
    index -- what powers the MCP `search_code` (semantic) tool. Embeddings are built automatically
    in the background on every ingest, so this is only for forcing a build on demand (e.g. after an
    offline ingest, or `--reembed` to rebuild the whole graph after a `--model` change -- the index
    is fixed-dimension). Idempotent: only nodes without an embedding are processed. The local
    embedding model is auto-installed on first use (opt-out; AURYN_AUTO_INSTALL=0). See
    auryn/core/embeddings/."""
    from auryn.core.embeddings import configured_model, get_embedder
    from auryn.core.embeddings.http import EmbeddingAPIError
    from auryn.core.embeddings.worker import EmbedModelMismatch, embed_graph, reembed_all
    from auryn.core.project import default_graph_name

    config = _resolve_connection(host, port, username, password, ssl)
    graph = connect_client(config).select_graph(graph_name or default_graph_name())
    run = reembed_all if reembed else embed_graph
    # Fall back to the AURYN_EMBED_MODEL override (what the auto-embed path honors) when --model is
    # not given; with neither, get_embedder uses the `[embeddings]` API from `auryn embedder set`,
    # else the built-in model.
    try:
        stats = run(GraphWriter(graph), get_embedder(model or configured_model()))
    except (EmbedModelMismatch, EmbeddingAPIError) as exc:
        raise click.ClickException(str(exc)) from None
    # `index_ready` is False both when nothing was embedded (the index wasn't touched) and when the
    # build couldn't be confirmed (it outlasted the wait, or its state can't be read -- see
    # GraphWriter.await_indexes). `--reembed` DROPS the index up front, so "unchanged" would be wrong
    # even with zero embeds -- the index is gone until a later run rebuilds it.
    if reembed and not stats.embedded:
        index = "reset -- dropped, and no nodes to rebuild it from"
    elif stats.index_ready:  # also a zero-embed run that built a missing index over stored vectors
        index = "ready"
    elif stats.index_created:  # that same repair, with the build not yet confirmed
        index = "created, not ready yet -- searches may return nothing until it is"
    elif not stats.embedded:
        index = "unchanged"
    else:
        index = "not ready yet -- searches may return nothing until it is"
    click.echo(
        f"Embedded {stats.embedded} node(s) ({stats.scanned} scanned) with {stats.model_id} "
        f"(dim={stats.dim}); vector index {index}."
    )


@cli.command("embed-daemon", hidden=True)
def embed_daemon() -> None:
    """Internal: the background embedding worker. Normally spawned detached by an ingest whose
    embed mode is `background` (see embeddings.daemon); it drains the request queue, embedding each
    graph's pending vectors, and self-terminates once the queue goes idle. Run directly to debug."""
    from auryn.core.embeddings.daemon import run_embed_daemon

    run_embed_daemon()


@cli.command("deepen-daemon", hidden=True)
def deepen_daemon() -> None:
    """Internal: the background deep-analysis worker. Normally spawned detached by an ingest whose
    deep mode is `async` (see deepen.daemon); it drains the request queue, re-running each repo's
    ingest with deep=inline (the fast phase short-circuits), and self-terminates once the queue goes
    idle. Run directly to debug."""
    from auryn.core.deepen.daemon import run_deepen_daemon

    run_deepen_daemon()


def _render_impact(report: dict) -> None:
    """Human-readable rendering of an impact_of_diff report."""
    syms = report.get("changed_symbols", [])
    if not syms:
        click.echo("No graph symbols overlap the changed lines.")
        if report.get("unmapped_files"):
            click.echo("  unmapped files: " + ", ".join(report["unmapped_files"]))
        _render_no_symbol_files(report)
        for flag in report.get("flags", [])[1:]:  # the first says what the line above does
            click.echo(click.style(f"  ⚠ {flag}", fg="yellow"))
        return
    imp = report["impact"]
    click.echo(f"Changed symbols: {', '.join(s['name'] for s in syms)}")
    click.echo(f"Affected (blast radius): {imp['total_affected']}")
    for label, key in (("direct", "direct_callers"), ("transitive", "transitive"),
                       ("endpoints", "api_endpoints_reached")):
        if imp.get(key):
            click.echo(f"  {label + ':':14}" + ", ".join(imp[key]))
    measured = imp.get("tests_covering_measured") or []
    by_symbol = imp.get("tests_covering_by_symbol") or {}  # changed symbol id -> its covering tests
    if measured:
        if len(syms) > 1 and by_symbol:  # say which changed symbol each test covers
            names = {s["id"]: s["name"] for s in syms}
            clash = {n for n in names.values() if list(names.values()).count(n) > 1}
            click.echo(f"  {'tests (measured):':18}" + f"{len(measured)} covering changed symbols")
            for sid, sym_tests in sorted(by_symbol.items(), key=lambda kv: (names.get(kv[0], kv[0]), kv[0])):
                name = names.get(sid, sid)
                click.echo(f"    {sid if name in clash else name}: {', '.join(sym_tests)}")
        else:
            click.echo(f"  {'tests (measured):':18}" + ", ".join(measured))
    if imp.get("tests_covering"):
        label = "tests (name):" if measured else "tests:"
        width = 18 if measured else 14
        click.echo(f"  {label:{width}}" + ", ".join(imp["tests_covering"]))
    if imp.get("cross_service_consumers"):
        click.echo(f"  {'cross-service:':14}" + ", ".join(imp["cross_service_consumers"]))
    for flag in report.get("flags", []):
        click.echo(click.style(f"  ⚠ {flag}", fg="yellow"))
    if report.get("unmapped_files"):
        click.echo("  unmapped files: " + ", ".join(report["unmapped_files"]))
    _render_no_symbol_files(report)


def _render_no_symbol_files(report: dict) -> None:
    if report.get("no_symbol_files"):
        click.echo("  only imports, comments or new code changed in: " + ", ".join(report["no_symbol_files"]))


def _graph_of(folder) -> str:
    """The graph `sync` writes for `folder`: its registered name, else the default for it."""
    from auryn.core.app_config import get_repo
    from auryn.core.project import pinned_graph, repo_graph_name

    if pinned_graph():  # a CI job pinned to its own graph: never another one
        return pinned_graph()
    return repo_graph_name(get_repo(str(folder)), folder)


@cli.command("impact")
@click.option("--base", default=None, help="Base git ref (e.g. origin/main). With --head, diffs base..head; alone, base vs the working tree.")
@click.option("--head", default=None, help="Head git ref (use with --base).")
@click.option("--staged", is_flag=True, default=False, help="Use staged changes instead of all uncommitted changes.")
@click.option("--path", default=None, help="Repository directory to diff. Default: CLAUDE_PROJECT_DIR, else the current directory.")
@click.option("--graph-name", default=None, help="Graph to resolve against. Default: the graph of that repository.")
@click.option("--max-depth", default=4, type=int, show_default=True, help="Max reverse-dependency hops.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the raw JSON report (for a PR bot).")
@click.option("--limit", default=500, type=click.IntRange(min=0), show_default=True,
              help="Affected nodes to list (0 = all). The totals, endpoints, tests and --fail-on always cover the whole blast radius.")
@click.option("--offset", default=0, type=click.IntRange(min=0), help="List affected nodes from this one on (the report's next_offset).")
@click.option("--fail-on", type=click.Choice(["none", "any", "cross-service", "endpoint"]), default="none",
              show_default=True, help="Exit non-zero when the blast radius trips this (CI merge gate).")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
def impact(base, head, staged, path, graph_name, max_depth, as_json, limit, offset, fail_on,
           host, port, username, password, ssl) -> None:
    """"What will this change break?" -- the blast radius of a diff. Diffs the working tree (or a
    git range via --base/--head, or --staged), maps changed lines to graph symbols, and reports
    the reverse-dependency closure: callers, API endpoints, tests, and cross-service consumers.
    Use --fail-on to gate a PR in CI (exits non-zero). See auryn/core/impact.py."""
    import json as _json
    import subprocess
    from pathlib import Path

    from auryn.core import impact as impact_mod
    from auryn.core.app_config import load_config
    from auryn.core.project import resolve_project_root

    target = resolve_project_root(path)
    try:
        top = Path(impact_mod.git_toplevel(str(target))).resolve()
        if not impact_mod.parse_unified_diff(impact_mod.git_diff(str(top), base, head, staged=staged))[0]:
            click.echo("No changes in the given range.")  # nothing to check: no graph needed
            return
        client = connect_client(_resolve_connection(host, port, username, password, ssl))
        indexed = client.list_graphs()
        # The indexed folder the target belongs to: the nearest registered directory with a graph
        # from the target up to the top of ITS git repository, else that top -- so a run from a
        # subfolder still means the repo. Never above it: a plain folder registered higher up, or
        # an outer repository around a nested one, is a different source with a different diff.
        # A registration alone is no index: `auryn hooks ... --repo` registers a folder it never indexed.
        chain = [target, *target.parents]
        registered = {r.local_dir for r in load_config().repos}
        root = next((d for d in chain[:chain.index(top) + 1] if str(d) in registered and _graph_of(d) in indexed), top)
        diff = impact_mod.git_diff(str(root), base, head, staged=staged, relative=True)
    except subprocess.CalledProcessError as e:
        reason = ((e.stderr or "").strip().splitlines() or [str(e)])[0]  # git's own first line
        raise click.ClickException(f"couldn't compute git diff in {target}: {reason}") from e
    changed, _deleted = impact_mod.parse_unified_diff(diff)
    if not changed:
        click.echo("No changes in the given range.")
        return

    # The graph of the repo being diffed, resolved the way `sync` does -- not the CURRENT
    # folder's, which is a different graph (or none) whenever `--path` points elsewhere.
    graph_name = graph_name or _graph_of(root)
    if graph_name not in indexed:  # querying a graph that isn't there is a server error
        raise click.ClickException(
            f"{root} isn't indexed (no graph {graph_name!r}). Index it first: auryn ingest dir {root}")
    graph = client.select_graph(graph_name)
    report = impact_mod.impact_of_diff(graph, changed, max_depth=max_depth, limit=limit, offset=offset,
                                       repo=str(root), sides=impact_mod.DiffSides(diff, base, head, staged))

    if as_json:
        click.echo(_json.dumps(report, indent=2))
    else:
        _render_impact(report)

    imp = report.get("impact", {})
    trip = (
        (fail_on == "any" and imp.get("total_affected"))
        or (fail_on == "cross-service" and imp.get("cross_service_consumers"))
        or (fail_on == "endpoint" and imp.get("api_endpoints_reached"))
    )
    if trip:
        raise SystemExit(2)
    if fail_on != "none" and report.get("server_capped"):  # a gate can't pass on a partial blast radius
        click.echo("--fail-on: the server's result cap cut the impact reads, so the blast radius is "
                   "incomplete -- failing rather than passing on it.", err=True)
        raise SystemExit(2)
    if fail_on != "none" and report.get("stale_files"):  # nor on lines it couldn't match to the graph's
        click.echo("--fail-on: the graph's version of " + ", ".join(report["stale_files"]) + " is unknown, so "
                   "the blast radius may be incomplete -- failing rather than passing on it. Run `auryn sync`.",
                   err=True)
        raise SystemExit(2)


def _fast_depth_projects(graph) -> list[str]:
    """Projects still at depth='fast' (deep pass pending/unavailable): their call resolution is name-based,
    so reachability can under-report. Empty on any error (never break the report over a diagnostic)."""
    try:
        rows = graph.ro_query("MATCH (p:Project) WHERE p.depth = 'fast' RETURN DISTINCT p.name").result_set
    except Exception:
        return []
    return sorted({str(r[0]) for r in rows if r and r[0] is not None})


@cli.command("reachable-cves", hidden=True)  # works, but not advertised yet
@click.argument("path", default=".")
@click.option("--graph-name", default=None, help="Graph to resolve against. Default: the graph of that repository.")
@click.option("--all", "show_all", is_flag=True, default=False, help="Also list the CVEs filtered as unreachable (no path found from an entrypoint).")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the raw JSON report (for a PR bot).")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
def reachable_cves_cmd(path, graph_name, show_all, as_json, host, port, username, password, ssl) -> None:
    """"Which dependency CVEs can my code actually REACH?" -- the vulnerabilities worth acting on.

    Reads the dependency manifests in the tree (an SBOM), looks each up in the public OSV database,
    and keeps only the CVEs whose package is reachable from an entrypoint (HTTP/gRPC handler or main)
    in the ingested graph -- filtering the lockfile noise an ordinary scanner floods you with. CVEs the
    analysis can't decide are listed as unknown (possibly affected), never dropped. "Unreachable" means
    no path was found from a detected entrypoint, not proven safe. Report time only; nothing is written to the graph. See auryn/core/reachable_cves.py."""
    import json as _json

    from auryn.core.osv import query_vulns
    from auryn.core.project import resolve_project_root
    from auryn.core.reachable_cves import reachable_cves as _reachable
    from auryn.core.sbom import read_sbom

    target = resolve_project_root(path)
    errors: list[str] = []  # anything that makes the scan INCOMPLETE: unreadable manifests, OSV failures
    deps = read_sbom(str(target), errors=errors)
    if not deps:
        if errors:  # manifests exist but none could be read -> say so, never a clean empty result
            click.echo(click.style(f"warning: {len(errors)} manifest(s) could not be read, so nothing was "
                                   "checked. First: " + errors[0], fg="yellow"), err=True)
        click.echo("[]" if as_json else f"No dependencies found in readable manifests under {target}.")
        return
    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    gname = graph_name or _graph_of(target)
    if gname not in client.list_graphs():
        raise click.ClickException(
            f"{target} isn't indexed (no graph {gname!r}). Index it first: auryn ingest dir {target}")
    g = client.select_graph(gname)
    vulns = query_vulns(deps, errors=errors)
    rows = _reachable(GraphWriter(g), vulns)
    reachable = [r for r in rows if r.status == "reachable"]
    unknown = [r for r in rows if r.status == "unknown"]
    unreachable = [r for r in rows if r.status == "unreachable"]
    fast = _fast_depth_projects(g)  # name-based call resolution may miss edges -> under-report reachability
    # An incomplete scan (unreadable manifest, OSV failure, or a not-yet-deep graph) must never read as a
    # clean result -- warn on stderr so --json stdout stays pure.
    if errors:
        click.echo(click.style(
            f"warning: {len(errors)} lookup(s)/manifest(s) failed — results are INCOMPLETE, not a clean "
            "bill of health. First: " + errors[0], fg="yellow"), err=True)
    if fast:
        click.echo(click.style(
            f"warning: {', '.join(fast)} still at 'fast' depth — some calls (dynamic/cross-module dispatch) "
            "may be unresolved, so reachability can under-report. Re-run after the deep pass.", fg="yellow"),
            err=True)

    if unknown:  # undecided is NOT "not affected" -- say why, once per reason (stderr, so --json stays pure)
        reasons: dict[str, int] = {}
        for r in unknown:
            reasons[r.unknown_reason or "?"] = reasons.get(r.unknown_reason or "?", 0) + 1
        for reason, n in reasons.items():
            click.echo(click.style(f"warning: {n} CVE(s) not analysed — {reason}. Treat them as possibly "
                                   "affected.", fg="yellow"), err=True)

    if as_json:  # possibly-affected rows (reachable + unknown) always; --all adds the filtered ones
        shown = rows if show_all else reachable + unknown
        click.echo(_json.dumps([{
            "package": r.vuln.dep.name, "version": r.vuln.dep.version, "ecosystem": r.vuln.dep.ecosystem,
            "cve": r.vuln.id, "severity": r.vuln.severity, "status": r.status, "reachable": r.reachable,
            "unknown_reason": r.unknown_reason, "via": r.via,
            "symbol_confirmed": r.symbol_confirmed, "summary": r.vuln.summary, "manifest": r.vuln.dep.manifest,
        } for r in shown], indent=2))
        return

    click.echo(f"{len(deps)} dependencies · {len(rows)} known CVEs · "
               f"{click.style(str(len(reachable)), bold=True)} reachable from an entrypoint · "
               f"{len(unknown)} unknown · {len(unreachable)} filtered as unreachable")
    if not reachable:
        msg = ("No CVEs were confirmed reachable; "
               f"{len(unknown)} could not be analysed (see warning above)." if unknown
               else "None of the known CVEs are reachable from an entrypoint.")
        click.echo(msg if not errors else msg + " Some lookups also failed (see warning above).")
    for r in reachable:
        sev = (r.vuln.severity or "").upper()
        tag = click.style(f"[{sev or '—'}]", fg={"CRITICAL": "red", "HIGH": "red", "MODERATE": "yellow"}.get(sev))
        conf = click.style(" ✓symbol", fg="green") if r.symbol_confirmed else ""
        click.echo(f"  {tag} {r.vuln.dep.name}=={r.vuln.dep.version or '?'}  {r.vuln.id}{conf}")
        if r.vuln.summary:
            click.echo(f"      {r.vuln.summary}")
        click.echo(f"      reached via {r.via}")
    for r in unknown:  # possibly affected -> always listed, like the reachable ones
        click.echo(f"  [unknown] {r.vuln.dep.name} {r.vuln.id} [{r.vuln.severity or '—'}]  {r.unknown_reason}")
    if show_all:
        for r in unreachable:
            click.echo(f"  [not reachable] {r.vuln.dep.name} {r.vuln.id} [{r.vuln.severity or '—'}]")


@cli.command("serve")
@click.option("--port", type=int, default=None, help="Port to bind. Default: a random free loopback port.")
@click.option("--db-path", default=None, help="RDB store path. Default: ~/.auryn/store.db.")
def serve(port: int | None, db_path: str | None) -> None:
    """Run the local bundled FalkorDB (falkordb-lite) in the foreground.

    Normally started automatically on demand (the other commands call ensure_server() for the
    local backend); run it directly to inspect or debug the local server. Binds loopback only
    and blocks until terminated (Ctrl-C / SIGTERM)."""
    from auryn.core.server_manager import run_server

    run_server(port, db_path)


@cli.command("stop")
def stop() -> None:
    """Stop the background deepen and embed daemons, then the local bundled FalkorDB if it's running.

    The daemons stop with either backend; FalkorDB only when it is the local one. They stop first
    because they reconnect through ensure_server(), so one left running would start the local
    FalkorDB again for its next queued request."""
    from auryn.core.server_manager import stop_background_daemons, stop_server

    for name, exited in stop_background_daemons():
        click.echo(
            f"Stopped the background {name} daemon." if exited
            else f"Asked the background {name} daemon to stop; it exits after its current request."
        )
    click.echo("Stopped the local FalkorDB." if stop_server() else "No local FalkorDB running.")


def _prompt_backend(backend, host, port, username, password, ssl, assume_yes):
    """Resolve the backend for `install`. With ``assume_yes`` (``-y``) nothing is prompted:
    the backend auto-selects to ``--backend`` if given else ``local``, and any unspecified
    remote connection detail falls back to a default (localhost:6379, no creds). Without it,
    the choice and any unspecified detail are asked interactively."""
    from auryn.core.app_config import Backend
    from auryn.core.platform_support import local_unsupported_message, unsupported_platform

    unsupported = unsupported_platform()
    if unsupported:
        # The local backend can't run here (native Windows, x86_64 macOS, old glibc) -- remote is the
        # only option. An explicit
        # --backend local is an error; otherwise force remote (and, non-interactively with no
        # connection given, tell them what to pass since we can't guess a server).
        if backend == "local":
            raise click.ClickException(local_unsupported_message())
        if backend is None:
            if assume_yes:
                where, alternative = unsupported
                raise click.ClickException(
                    f"The local backend can't run on {where}, so -y has nothing to auto-select. "
                    "Re-run with an explicit remote:\n"
                    "  auryn install -y --backend remote --host HOST --port PORT"
                    + (f"\nor {alternative}." if alternative else "")
                )
            click.echo(f"{unsupported[0][0].upper()}{unsupported[0][1:]} detected — the local (falkordb-lite) "
                       "backend isn't available here.")
            click.echo("Using a remote FalkorDB instead (start one in Docker, or point at an existing server)."
                       + (f" Alternatively, {unsupported[1]}." if unsupported[1] else ""))
            backend = "remote"

    if backend is None:
        if assume_yes:
            backend = "local"
        else:
            click.echo("How should auryn run FalkorDB?")
            click.echo("  1) Local  — bundled falkordb-lite, no server or Docker (recommended)")
            click.echo("  2) Remote — an existing FalkorDB server")
            backend = "remote" if click.prompt("Choose", type=click.Choice(["1", "2"]), default="1") == "2" else "local"
    if backend == "remote":
        if host is None:
            host = "localhost" if assume_yes else click.prompt("FalkorDB host", default="localhost")
        if port is None:
            port = 6379 if assume_yes else click.prompt("FalkorDB port", default=6379, type=int)
        if username is None and not assume_yes:
            username = click.prompt("Username (blank if none)", default="", show_default=False) or None
        if password is None and not assume_yes:
            password = click.prompt("Password (blank if none)", default="", hide_input=True, show_default=False) or None
        return Backend(mode="remote", host=host, port=port, username=username, password=password, ssl=ssl)
    return Backend(mode="local")


@cli.command("install")
@click.option("--backend", type=click.Choice(["local", "remote"]), default=None,
              help="FalkorDB backend. Prompted for if omitted. With local, falkordb-lite (its database) is "
                   "installed now when it is missing.")
@click.option("--host", default=None, help="Remote FalkorDB host (with --backend remote).")
@click.option("--port", default=None, type=int, help="Remote FalkorDB port.")
@click.option("--username", default=None, help="Remote FalkorDB username.")
@click.option("--password", default=None, help="Remote FalkorDB password.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to the remote FalkorDB over TLS.")
@click.option("--trigger", type=click.Choice(["manual", "commit", "save"]), default=None,
              help="How the graph is kept fresh after an edit. Prompted for if omitted (default: the "
                   "saved setting, else commit).")
@click.option("--git-info", "git_info", type=click.Choice(["on", "off"]), default=None,
              help="Collect full local Git history and public GitHub metadata whenever a repo is ingested.")
@click.option("--include-deps", "include_deps_global", type=click.Choice(["on", "off"]), default=None,
              help="Machine-wide default: also ingest dependency source (vendor, node_modules, ...) on every "
                   "ingest and resync. A per-ingest `auryn ingest --include-deps/--no-include-deps` overrides "
                   "it. Default: keep the saved setting (off). Makes graphs much larger.")
@click.option("--agents-md/--no-agents-md", "agents_md", default=False,
              help="Also write an Auryn block into ~/AGENTS.md (read by agents in repos without their own "
                   "CLAUDE.md, indexed or not). Off by default: Claude Code gets session hooks that speak "
                   "only in indexed repos.")
@click.option("--agents/--no-agents", "agents", default=True,
              help="Register the MCP server (and the Claude Code, Codex, Copilot and Cursor hooks) with every detected agent, in each "
                   "agent's own user-wide config. --no-agents sets up only the backend and leaves every agent "
                   "config alone: for CI, a scratch AURYN_HOME, or a throwaway environment.")
@click.option("--index/--no-index", "index", default=None,
              help="Index the git repository this command runs in, so the first agent session there starts "
                   "with a graph (a repo that is already indexed is resynced). Prompted for if omitted "
                   "(default: yes; no with --no-agents, and where there is no terminal to ask on).")
@click.option("--wait/--no-wait", "wait", default=True,
              help="Follow that index for up to a minute and show its progress, so the agent is opened "
                   "once the repo has a graph. The index is a process of its own and runs on either way; "
                   "--no-wait returns at once (for scripts).")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="Non-interactive: auto-select the backend (local unless --backend is given) and skip all "
                   "prompts. Indexes the repository it runs in unless --no-index or --no-agents is given.")
def install(backend, host, port, username, password, ssl, trigger, git_info, include_deps_global, agents_md, agents,
            index, wait, yes) -> None:
    """Set up Auryn on this machine: choose a FalkorDB backend and register the MCP server
    with every detected agent (Claude Code, OpenAI Codex, Antigravity, GitHub Copilot, Cursor,
    Windsurf, Gemini CLI), user-scoped. Run inside a git repository, it also indexes that repo, so
    the first agent session there starts with a graph (--no-index to skip): the index is a process
    of its own, which install follows for up to a minute (--no-wait to return at once).
    Writes only to ~/.auryn and the agent's own config; indexing a repo with the `commit` trigger
    adds Auryn's resync block to that repo's git hooks. Re-runnable."""
    import tomllib

    from auryn.core import dep_policy, watcher
    from auryn.core.app_config import (
        get_repo, load_config, set_git_info_enabled, set_ingest_deps, set_resync_trigger,
    )
    from auryn.core.home import config_path
    from auryn.core.install import default_server_command, do_install

    try:
        # Read first: a trigger that isn't passed keeps the saved one (a re-run must not turn a
        # `save` trigger back into `commit`), and a config.toml we can't read has to stop the
        # install before any agent is registered against it.
        saved = load_config()
    except Exception as e:  # noqa: BLE001 -- invalid TOML, or a section / field of the wrong shape
        # The type name, and of a TOML error only where it is. Their text can quote the file -- a
        # URL typed as the port, password and all, or as a table name -- and the repr holds more.
        reason = type(e).__name__
        if isinstance(e, tomllib.TOMLDecodeError):  # "... (at line 2, column 23)"
            reason += f" at {str(e).rpartition(' (at ')[2].removesuffix(')')}"
        raise click.ClickException(
            f"{config_path()} can't be read ({reason}). Fix or remove it, then re-run `auryn install`.") from e
    chosen = _prompt_backend(backend, host, port, username, password, ssl, yes)
    if trigger is None:
        trigger = saved.resync_trigger if yes else click.prompt(
            "Keep the graph fresh on", type=click.Choice(["commit", "save", "manual"]),
            default=saved.resync_trigger)
    if git_info is None:  # kept as saved too: turning it off purges the history already collected
        git_info = ("on" if saved.git_info_enabled else "off") if yes else ("on" if click.confirm(
            "Collect full Git history and public GitHub issues, pull requests, releases, and tags?",
            default=saved.git_info_enabled,
        ) else "off")
    repo = None if index is False else _repo_to_index()
    plan = None if repo is None else _index_plan(repo)
    unasked = False
    if index is None:
        # An install that leaves the agents alone (--no-agents: CI, a scratch home) indexes only
        # when asked to: no agent session is being set up for the graph to be ready for. A repo
        # that has a graph is resynced without a question, as a commit there would resync it.
        index = agents and (plan is None or plan[0] == "resync" or yes)  # -y is a yes to the question
        if agents and not index:  # a repo with no graph, and neither a yes nor a no so far
            if _can_ask():
                index = click.confirm(_index_question(repo, trigger), default=True)
            else:  # options answered every other question: the install goes on as it did before
                unasked = True
    new_backend = not _same_database(saved.backend, chosen)
    tools = []
    if index and plan is not None and (plan[0] == "index" or new_backend):
        # A resync of a graph that is in this database runs no deep pass: nothing to ask then. One into
        # a new database does, on the registered folder and with the options it was registered with.
        registered = get_repo(plan[1])
        deps = registered.include_deps if registered else None
        if deps is None and include_deps_global is not None and dep_policy.ENV not in os.environ:
            deps = include_deps_global == "on"  # saved below, and in force by the time the index runs
        with dep_policy.ingest_deps_override(deps):
            tools = _missing_deep_tools(plan[1], registered.ingest_filters() if registered else None)
    wanted_tools = [] if yes or not tools else _ask_deep_tools(plan[1], tools)
    was_git_info_enabled = load_config().git_info_enabled
    if agents and os.environ.get("AURYN_HOME"):
        # the agents' entries start `auryn mcp` without this AURYN_HOME: they'd read the default home
        click.echo(f"Note: AURYN_HOME is set ({os.environ['AURYN_HOME']}), but the agents registered now will use "
                   "the default home. For a scratch or CI home, re-run with --no-agents.", err=True)
    config = do_install(chosen, agents_md=agents_md, adapters=None if agents else [])
    set_resync_trigger(trigger)
    watcher.ensure_watcher()  # `uninstall` stopped it, and kept the save-triggered repos on record
    set_git_info_enabled(git_info == "on")
    if include_deps_global is not None:  # omitted -> keep the saved machine-wide default
        set_ingest_deps(include_deps_global == "on")
    # Semantic embeddings are always on (built in the background, off the ingest critical path) --
    # no install choice for it.
    click.echo("Semantic embeddings: on (built in the background on every ingest)")
    click.echo(f"Resync trigger: {trigger}"
               + {"commit": " (a git hook resyncs on each commit)",
                  "save": " (a watcher resyncs on save)",
                  "manual": " (resync on demand: `auryn sync`)"}[trigger])
    click.echo(f"Git information: {'on' if git_info == 'on' else 'off'}"
               + (" (local history plus public GitHub metadata on ingest)" if git_info == "on" else ""))

    if chosen.mode == "remote":
        click.echo(f"Backend: remote FalkorDB at {chosen.host}:{chosen.port}")
    else:
        click.echo("Backend: local bundled falkordb-lite (starts on demand; no server/Docker)")
    if not agents:
        click.echo("Agents: left alone (--no-agents)")
    elif config.agents:
        for a in config.agents:
            where = f"; skill → {a.skill_path}" if a.skill_path else (f"; config → {a.config_path}" if a.config_path else "")
            click.echo(f"Registered Auryn with {a.name} ({a.scope} scope){where}")
        if any(a.name == "codex" and a.config_path for a in config.agents):  # its hooks were written
            click.echo("Codex skips new hooks until you approve them: open /hooks in Codex once and trust Auryn's two.")
    else:
        click.echo("No supported agents detected. Register manually with Claude Code:")
        click.echo(f"  claude mcp add -s user auryn -- {' '.join(default_server_command())}")
    # Every answer is saved and every agent registered by now, so a download that fails or is
    # stopped loses none of it.
    has_database = chosen.mode != "local" or _install_local_database()
    if was_git_info_enabled and git_info == "off" and has_database:
        # The first thing in an install to open the database, so it comes after the fetch.
        _purge_git_info_backend()
    elif was_git_info_enabled and git_info == "off":
        # Without the database nothing is purged now, and the setting is saved as off: a later
        # install sees no change to act on. What stays, and what removes it, is said here. The
        # next ingest of a graph removes what that graph still holds (ingest.py, where the
        # setting is off).
        click.echo("Git information is off from now on. What the local database's graphs already hold was not "
                   "removed, as that needs the database: each graph loses it the next time it is indexed or "
                   "resynced, and `auryn git-info disable` removes it from all of them at once.", err=True)
    # Last, once every setting the index reads is saved (backend, trigger, Git information, deps).
    state = None
    if plan is not None and plan[0] == "resync" and new_backend:
        # The repo's graph is in the database used before: this run builds it here from nothing,
        # so it runs the deep pass too, as a first index leaves a graph. A plain `sync` is the
        # freshness path: the fast pass alone, and no deep pass follows it.
        plan = (plan[0], plan[1], ["sync", "--deep", "inline", plan[1]])
    if index and plan is not None and plan[0] == "resync":
        _set_up_trigger(plan[1])  # a first index does this itself, a `sync` doesn't
    if index and plan is not None and not has_database:  # the run would only fail on the same package
        from auryn.core.plugins import _shell_command

        # A registered repo has its graph, in the database's file: what can't run is its resync.
        # Unless this install changed the backend: that graph is in the database used before.
        done = "resynced" if plan[0] == "resync" and not new_backend else "indexed"
        _say(f"{plan[1]} was not {done}: the local database is not installed. Once it is, run:  "
             f"{_shell_command(['auryn', *plan[2]])}")
        for tool in tools:  # also those with a yes, which came before the database was known to be missing
            _say(f"Not installed either, for exact {tool.language} call links: {_install_hint(plan[1], tool)}")
    elif index and plan is not None:
        installed = _install_deep_tools(plan[1], wanted_tools)
        state = _index_repo(repo, plan, wait, new_backend=new_backend)
        if state in ("ready", "building"):
            from auryn.core.plugins import _shell_command

            # The graph is registered by then, so this one runs the deep pass on it: a plain `sync` has none.
            _echo_missing_deep_tools(plan[1], [t for t in tools if t not in installed],
                                     f"Then run:  {_shell_command(['auryn', 'sync', '--deep', 'inline', plan[1]])}")
    elif index:
        click.echo("No repo indexed: this folder is not inside a project's git repository. Index one with "
                   "`auryn ingest dir PATH`, or let your agent do it on first use.")
    elif unasked:
        _say(f"{repo} was not indexed: there is no terminal to ask on. Add --index to index it, "
             "or let your agent do it on first use.")
    if agents and config.agents:
        click.echo({
            None: "Open your agent in your repo and ask a structural question — it indexes the repo on first use.",
            # The agent may not index it: a failed index can have registered the repo, and the
            # session note then says that it has a graph.
            "failed": "Index this repo first, as shown above. Then open your agent in it and ask a structural "
                      "question.",
            "building": "Once the index is done, open your agent in this repo and ask a structural question.",
            "ready": "Open your agent in this repo and ask a structural question, for example: "
                     '"Which functions in this repo are called from the most places?"',
            "empty": "Open your agent in another repo and ask a structural question.",
            # No question is answered before the database is there (see _install_local_database).
            "no database": "Once the local database is installed, open your agent and ask a structural question.",
        }[state if has_database else "no database"])
        # An agent connects to its MCP servers when it starts: one that is open now has no Auryn yet.
        keeps = " (Claude Code: `claude --continue` keeps the conversation)"
        click.echo("If it is already open, close it and open it again"
                   f"{keeps if any(a.name == 'claude-code' for a in config.agents) else ''}.")
        if state and state != "failed":
            click.echo("Another repo: run `auryn ingest dir .` in it, or let your agent index it on first use.")


# How long `install` follows the index it started before leaving it to finish in the background (see
# _index_repo): time for the first pass over a mid-size repo, and short enough that an `install -y`
# run by a script or an agent ends well inside a two-minute command limit.
_INDEX_WAIT_SECONDS = 60


def _repo_to_index():
    """The folder `install` offers to index, or None (see session_hook.work_tree)."""
    from pathlib import Path

    from auryn.core.session_hook import work_tree

    try:
        return work_tree(Path.cwd())
    except Exception:  # noqa: BLE001 -- which repo to offer must never fail the install
        return None  # no git here, a working directory that is gone, a path that can't be read


def _can_ask() -> bool:
    """Whether a question can be put to the user: the input is a terminal. A script, CI or an
    agent's shell has none, and a prompt there would end the command (the end of the input reads
    as an abort)."""
    return _is_terminal(sys.stdin)


def _is_terminal(stream) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):  # there is none (`>&-`), or a closed one
        return False


def _can_ask_in_view() -> bool:
    """_can_ask, for a question that the user doesn't expect: the output is a terminal too, since one
    that goes to a file or a pipe leaves the command waiting for an answer nobody knows of, and the
    command runs in the foreground, since a background job that reads is stopped. The output is both
    streams: `input()` can write the question to stderr."""
    if not _can_ask() or not _is_terminal(sys.stdout) or not _is_terminal(sys.stderr):
        return False
    if not hasattr(os, "tcgetpgrp"):  # Windows: it has no background jobs of this kind
        return True
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except OSError:  # a terminal that is not this session's own (some containers): it stops no job
        return True


def _index_plan(repo) -> tuple[str, str, list[str]]:
    """What `install` runs to index `repo` (see lifecycle.index_command). A registry that can't
    say whether the repo has a graph counts as "it has none": the index then makes one."""
    from auryn.core import lifecycle

    try:
        return lifecycle.index_command(repo)
    except Exception:  # noqa: BLE001 -- the install goes on; the index reports what is wrong
        return "index", str(repo), ["ingest", "dir", str(repo)]


def _same_database(one, other) -> bool:
    """Whether two backends (app_config.Backend) are one database: both the local one, or the same
    remote server by host and port. Credentials and TLS are how it is reached, not which it is."""
    if one.mode != other.mode:
        return False
    return one.mode != "remote" or (one.host, one.port) == (other.host, other.port)


_UV_TOOL = "falkordb-auryn"
"""The name `uv tool install` keeps Auryn under: its tool folder's name, and the one requirement in
the receipt of a plain install by name."""

_UV_VERIFIED = (0, 12, 14)
"""The oldest uv that the command of _uv_tool_command has been run on. An older uv is not asked
to run it."""

_UV_SETTINGS_ALLOWED = frozenset({"UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR",
                                  "UV_OFFLINE", "UV_PYTHON_DOWNLOADS", "UV_NO_PROGRESS"})
"""uv's environment variables that leave what a command installs as it is: where uv keeps its
tools, launchers, cache and Pythons, and whether it may download or show progress. With any other
UV_ variable set, uv is not asked (see _uv_tool_command)."""

_UV_MACHINE_SETTINGS = ("/etc/xdg/uv/uv.toml", "/etc/uv/uv.toml")
"""The files the machine's own settings for uv may be in, besides the folders XDG_CONFIG_DIRS
names: under the folder that variable stands for when it is not set, and uv's own (see
_uv_has_settings)."""


def _database_extra_applies() -> bool:
    """Whether the `embedded` extra installs falkordb-lite on this platform: the extra's own marker
    (packages/core/pyproject.toml). Anywhere else the extra installs nothing."""
    import platform

    return sys.platform == "linux" or (sys.platform == "darwin" and platform.machine() == "arm64")


def _auryn_version() -> str | None:
    """The version of Auryn's own package as it is installed now, or None where there is none to
    read: a source tree on PYTHONPATH, or a package that is gone."""
    import importlib.metadata

    try:
        return importlib.metadata.version(_UV_TOOL)
    except Exception:  # noqa: BLE001 -- not installed, or metadata that cannot be read: no version either way
        return None


def _uv_runs_in() -> str:
    """The folder uv is run in for the tool Auryn runs from: the root of its file system. `uv python
    find` answers for the folder it runs in: a version file or a uv setting there, or in a folder
    above it, changes its answer, and a `uv tool` command goes by neither. At the root no
    project's file is in the way, whatever the project `install` was run in, or the user's home
    above the tool's folder, holds. A version the user pinned for every project still counts
    there: with one that is not the tool's, uv is not asked."""
    from pathlib import Path

    return Path(sys.prefix).anchor


def _uv_has_settings() -> bool:
    """Whether uv has settings of the user's or the machine's that a `uv tool` command goes by: an
    environment variable of uv's that may change what a command installs (any but
    _UV_SETTINGS_ALLOWED: UV_PYTHON, UV_CONSTRAINT, an index), or a uv.toml for the user or the
    machine. A command run under them may do more than the same command does without.

    A file that can't be told to be absent counts as there: one in a folder that can't be
    searched, and one under a folder named by a relative path, which uv may look for in another
    place than this does, or nowhere."""
    if any(name.startswith("UV_") and name not in _UV_SETTINGS_ALLOWED for name in os.environ):
        return True
    user = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    machine = [folder for folder in os.environ.get("XDG_CONFIG_DIRS", "").split(os.pathsep) if folder]
    for file in (*(os.path.join(folder, "uv", "uv.toml") for folder in (user, *machine)), *_UV_MACHINE_SETTINGS):
        if not os.path.isabs(file):
            return True
        try:
            os.stat(file)
        except (FileNotFoundError, NotADirectoryError):
            continue  # it is not there
        except OSError:
            pass  # a folder that can't be searched: nothing says the file is not there
        return True
    return False


def _uv_says(*args: str) -> str | None:
    """The one line uv answers a question about itself with (`uv tool dir`, `uv python find`), or
    None when it fails. Asked where the command that follows is run too (_uv_runs_in)."""
    import subprocess

    # uv answers these at once; one that hangs is not waited for
    result = subprocess.run(["uv", *args], cwd=_uv_runs_in(), capture_output=True, text=True, errors="replace",
                            stdin=subprocess.DEVNULL, timeout=30)
    answer = result.stdout.strip()
    return answer if result.returncode == 0 and answer and "\n" not in answer else None


def _uv_tool_command() -> list[str] | None:
    """The uv command that adds the local database to the tool Auryn runs from, where Auryn is a
    plain `uv tool install falkordb-auryn`; None anywhere else. It installs the same tool with its
    `embedded` extra, which puts falkordb-lite on the tool's own list of requirements (its receipt):
    `uv tool upgrade` then keeps it, where it removes a package that is in the tool's environment
    and not on that list.

    The command is one that changes nothing else about this install. The tool's folder must be the
    one `uv tool dir` names, and its launchers must be in the one folder uv writes launchers to
    now (`uv tool dir --bin`): uv writes them anew on every install. The receipt must hold the one
    requirement by name and nothing a second `uv tool install` would drop or replace: a version, a
    source, an extra, a constraint, an option, or a key or table that is not known here (a newer
    uv's). The command names the Python the receipt names, and none where the receipt names none:
    uv writes the one a command names into the receipt, and drops the one a command leaves out.

    uv removes a tool's environment and builds it anew when the Python a command asks for is not
    the one the environment was built on, and a build that fails then leaves no tool at all. So the
    Python uv finds, asked in the command's own words, must be the environment's. UV_PYTHON asks
    for a Python on a `uv tool install` that names none, and `uv python find` does not tell: it is
    one of the settings under which uv is not asked at all (_uv_has_settings). Neither is a uv
    older than the oldest this was run on (_UV_VERIFIED). A receipt that can't be read, or an
    answer uv does not give, is no match."""
    import shutil
    import subprocess
    import tomllib
    from pathlib import Path

    if not shutil.which("uv") or not _database_extra_applies():
        return None
    folder, python = Path(sys.prefix), f"{sys.version_info.major}.{sys.version_info.minor}"
    try:
        if _uv_has_settings():
            return None
        with open(folder / "uv-receipt.toml", "rb") as file:
            receipt = tomllib.load(file)
        tool = receipt["tool"]
        named = tool.get("python")  # the Python the tool was installed with, where the command named one
        launchers = {Path(entry["install-path"]).parent.resolve() for entry in tool["entrypoints"]}
        if (tool["requirements"] != [{"name": _UV_TOOL}] or named not in (None, python) or len(launchers) != 1
                or set(receipt) != {"tool"} or set(tool) - {"requirements", "python", "entrypoints"}):
            return None
        version = re.match(r"uv (\d+)\.(\d+)\.(\d+)", _uv_says("--version") or "")
        if version is None or tuple(map(int, version.groups())) < _UV_VERIFIED:
            return None
        tools = _uv_says("tool", "dir")
        if tools is None or Path(tools).resolve() / _UV_TOOL != folder.resolve():
            return None
        writes_to = _uv_says("tool", "dir", "--bin")
        if writes_to is None or Path(writes_to).resolve() not in launchers:
            return None
        found = _uv_says("python", "find", "--system", *([python] if named else []))
        if found is None or not os.path.samefile(found, sys.executable):
            return None
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError):
        return None  # RuntimeError: a path that links back to itself (Path.resolve)
    return ["uv", "tool", "install", *(["--python", python] if named else []), f"{_UV_TOOL}[embedded]"]


def _uv_failure(result) -> str:
    """Why a uv command failed, in a few words: its exit code and what it named as the error (its
    last line, where it named none)."""
    said = [line.strip() for line in (result.stderr or result.stdout).strip().splitlines()]
    error = next((line.removeprefix("error:").strip() for line in said if line.startswith("error:")),
                 said[-1] if said else "")
    return f"exit code {result.returncode}" + (f": {error[:200]}" if error else "")


def _add_database_to_uv_tool(command: list[str], module: str) -> str | None:
    """Run `command` (_uv_tool_command's) and import `module`, the database's, in this process.
    Returns None once it is importable, else why it is not, in a few words.

    uv keeps what the environment holds at its version, Auryn included. Should Auryn's own version
    have changed all the same, this process is the old one: a line asks for `install` to be run
    again. Should Auryn's package be gone from where this process loads it, nothing here can go on:
    the command ends with an error. Where uv failed, that names the command that installs Auryn
    again, which is `command` itself; where it did not, uv built the tool anew, and `install` is
    to be run again."""
    import importlib
    import subprocess

    from auryn.core.plugins import _shell_command

    before = _auryn_version()
    try:
        result = subprocess.run(command, cwd=_uv_runs_in(), capture_output=True, text=True, errors="replace",
                                stdin=subprocess.DEVNULL)
    except OSError as e:  # uv itself could not be run
        return str(e)
    importlib.invalidate_caches()
    after = _auryn_version()
    if before and not after and result.returncode == 0:
        raise click.ClickException("uv built the Auryn tool anew, and this run is of the one it replaced. Run "
                                   "`auryn install` again, so that the new one finishes the setup.")
    if before and not after:
        raise click.ClickException(f"uv removed Auryn itself from its tool ({_uv_failure(result)}). "
                                   f"Install it again:  {_shell_command(command)}")
    if before and after != before:
        click.echo(f"uv also changed Auryn itself, from version {before} to {after}. Run `auryn install` again, so "
                   "that the new version finishes the setup.", err=True)
    if result.returncode != 0:
        return _uv_failure(result)
    try:
        importlib.import_module(module)
    except ImportError:
        return "it still cannot be imported"
    return None


def _uv_added_database(module: str) -> bool:
    """Whether uv added the local database to the tool Auryn runs from (_uv_tool_command), with the
    lines that say what is done. False where uv is not asked, or could not add it: the installer's
    own fetch is what is left."""
    command = _uv_tool_command()
    if command is None:
        return False
    click.echo("Adding the local database (falkordb-lite) to the Auryn tool, so that `uv tool upgrade` keeps it ...")
    failed = _add_database_to_uv_tool(command, module)
    if failed is None:
        click.echo("Installed the local database.")
        return True
    click.echo(f"uv could not add it to the tool ({failed}).", err=True)
    return False


def _install_by_hand(*packages: str) -> tuple[str, bool]:
    """The command that installs `packages` into the environment Auryn runs from, for the user to run,
    and whether Auryn has nothing to run it with itself."""
    import importlib.util

    from auryn.core import plugins

    command = plugins._install_command(*packages)  # the installer's own
    # With no uv on PATH that command is pip's, and an environment uv made (`uv tool install`) has no
    # pip: nothing here can install the packages, and by hand only uv's command can.
    no_installer = command[0] == sys.executable and importlib.util.find_spec("pip") is None
    if no_installer:
        command = ["uv", "pip", "install", "--python", sys.executable,
                   *(["--system"] if sys.prefix == sys.base_prefix else []), *packages]  # as _install_command's
    return plugins._shell_command(command), no_installer


def _install_local_database() -> bool:
    """Install falkordb-lite, the local backend's database, when it is missing, for `install`. It is
    a package of its own, otherwise fetched on first use (graph_client.open_embedded) by the
    detached local server, which the index or an agent's first question starts: a download that
    shows nowhere. Here the same installer fetches it in front of the user.

    Where Auryn is a plain uv tool, uv adds it to the tool instead (_uv_added_database), so that an
    upgrade of the tool keeps it. The installer's own fetch is what is left where uv is not asked,
    or fails.

    Returns False when the package is still missing afterwards: the fetch failed, was stopped, is
    turned off (AURYN_AUTO_INSTALL=0), or has nothing to run with. The command that installs it by
    hand has been printed by then. None of these fails the install, which has saved every answer
    by now."""
    import importlib

    from auryn.core import graph_client, plugins

    module, package = graph_client.EMBEDDED_MODULE, graph_client.EMBEDDED_PACKAGE
    try:
        plugins._ensure_version_floor(package, None, module)
    except KeyboardInterrupt:
        command, _ = _install_by_hand(package)
        click.echo(f"Stopped upgrading the local database (falkordb-lite). Install it yourself:  {command}",
                   err=True)
        return False
    try:
        importlib.import_module(module)
        if not graph_client._embedded_version_is_supported():
            command, _ = _install_by_hand(package)
            click.echo(f"The local database needs {package}. Install it yourself:  {command}", err=True)
            return False
        return True
    except ImportError:  # not installed (the same test as plugins.ensure_importable's)
        pass
    command, no_installer = _install_by_hand(package)
    by_hand = f"Install it yourself:  {command}"
    if not plugins.auto_install_enabled(None):
        click.echo("The local database (falkordb-lite) is not installed, and AURYN_AUTO_INSTALL=0 keeps Auryn "
                   f"from installing it. {by_hand}", err=True)
        return False
    if no_installer:
        click.echo("The local database (falkordb-lite) is not installed, and Auryn has nothing to install it "
                   f"with: uv was not found on PATH, and this Python has no pip. {by_hand}", err=True)
        return False

    def stopped() -> bool:
        _show_progress(None)  # clears the ^C a terminal has shown
        click.echo(f"Stopped: the local database (falkordb-lite) is not installed. {by_hand}", err=True)
        return False

    try:
        if _uv_added_database(module):
            return True
    except KeyboardInterrupt:  # uv was stopped with it
        return stopped()
    click.echo("Installing the local database (falkordb-lite): a download ...")
    try:
        plugins.ensure_importable(module, package)
    except KeyboardInterrupt:  # the installer was stopped with it
        return stopped()
    except ImportError:  # the installer failed, and has logged its own error (plugins._run_install)
        click.echo(f"Could not install the local database (falkordb-lite). {by_hand}", err=True)
        return False
    except OSError as e:  # the installer itself could not be run (e.g. a broken uv launcher)
        click.echo(f"Could not run the installer for the local database (falkordb-lite): {e}. {by_hand}", err=True)
        return False
    if not graph_client._embedded_version_is_supported():
        click.echo(f"The local database needs {package}. {by_hand}", err=True)
        return False
    click.echo("Installed the local database.")
    return True


def _index_question(repo, trigger: str) -> str:
    """The yes/no question `install` asks before it indexes `repo`: what a yes does there, which
    depends on the resync trigger the index will wire."""
    also = {
        "commit": " and adds Auryn's resync block to the repo's git hooks",
        "save": "; a background watcher then resyncs it when its files change",
        "manual": "",
    }[trigger]
    return _plain(f"Index this repo now ({repo})? It builds the repo's code graph{also}.")


def _missing_deep_tools(root, filters: dict | None = None, commit: str | None = None) -> list:
    """The indexers (deep_tools.DeepTool) that the deep pass of an ingest of `root` with these file
    `filters` (at `commit`, if given) needs and won't find. A look that fails finds none: it must not stop the ingest."""
    from auryn.core import deep_tools
    from auryn.core.app_config import FILTER_KEYS
    from auryn.core.source_filter import SourceFilter

    try:
        file_filter = SourceFilter.build(**{k: (filters or {}).get(k, ()) for k in FILTER_KEYS})
        return deep_tools.missing(root, file_filter, commit)
    except Exception:  # noqa: BLE001 -- the graph can be built without them
        return []


def _ask_deep_tools(root, tools: list) -> list:
    """Ask, for each of the missing `tools`, whether to install it, and return those with a yes. A no is
    remembered: the repo at `root` isn't asked about that tool again. Nothing is asked where nobody can
    answer, nor about a tool whose installer (`go`, `rustup`, `npm`) this machine doesn't have."""
    from auryn.core.app_config import decline_tool, load_config

    if not tools or not _can_ask_in_view():
        return []
    declined = load_config().declined_tools
    wanted = []
    for tool in tools:
        if (str(root), tool.name) in declined or tool.installer(str(root)) is None:
            continue
        click.echo(f"This repo has {tool.language} code. For exact call links, Auryn needs {tool.name}.")
        if click.confirm(f"Install it now? ({tool.command})", default=True):
            wanted.append(tool)
        else:
            decline_tool(str(root), tool.name)
    return wanted


def _install_deep_tools(root, tools: list) -> list:
    """Install `tools`, which the user said yes to, and return those the deep pass can use now. One that
    can't be installed is said so: its language then gets the fast pass alone."""
    from auryn.core import deep_tools

    installed = []
    for tool in tools:
        click.echo(f"Installing {tool.name} ...")
        problem = deep_tools.install(tool, root)
        if problem is None:
            installed.append(tool)
            click.echo(f"Installed {tool.name}.")
        else:
            _say(f"Could not set up {tool.name}: {problem}. The graph is built without it.", err=True)
    return installed


def _offer_deep_tools(root, deep: str, filters: dict | None = None, commit: str | None = None) -> list:
    """Before an ingest of `root` (at `commit`, if given): offer to install the indexers its deep pass would miss. Returns those
    it will still miss, for _echo_missing_deep_tools once the graph is built."""
    tools = [] if deep == "off" else _missing_deep_tools(root, filters, commit)
    installed = _install_deep_tools(root, _ask_deep_tools(root, tools))
    return [t for t in tools if t not in installed]


def _install_hint(root, tool) -> str:
    """The missing `tool` and the command that installs it for the repo at `root`, with what the command needs."""
    needs = []
    if tool.installer(str(root)) is None:
        needs.append(f"it needs `{tool.install[0]}`, which is not on PATH")
    if tool.in_repo:
        needs.append(f"run it in {root}")
    return f"{tool.name}{f' ({', and '.join(needs)})' if needs else ''}:  {tool.command}"


def _echo_missing_deep_tools(root, tools: list, again: str = "Then run this command again.") -> None:
    """Say which languages of the graph just built have calls linked by name only, for want of `tools`,
    and what makes them exact."""
    for tool in tools:
        _say(f"{tool.language} calls are linked by name only, so some callers can be missing. For exact links, "
             f"install {_install_hint(root, tool)}")
    if tools:
        _say(again)


def _set_up_trigger(folder: str) -> None:
    """Set up the resync trigger of the repo registered at `folder` for `install`, and say what was
    done, in the words its first index used. A hook that can't be written doesn't fail the install."""
    from auryn.core import lifecycle
    from auryn.core.plugins import _shell_command

    try:
        _echo_trigger(lifecycle.set_up_trigger(folder))
    except Exception as e:  # noqa: BLE001 -- the agents are registered, and the resync can still run
        _say(f"Could not set up the resync trigger of {folder} ({type(e).__name__}: {e}). "
             f"Resync it by hand:  {_shell_command(['auryn', 'sync', folder])}", err=True)


_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
"""The characters a terminal acts on rather than shows: the C0 and C1 control characters and DEL.
ESC, which opens an escape sequence, is one of them."""


def _plain(text: str) -> str:
    """`text` with nothing in it that a terminal acts on: its control characters removed, a tab
    made a space. What `install` echoes from an index's log goes through this, and so does each line
    of its own that names the repo (_say): a file's or a folder's name can hold an escape sequence."""
    return _CONTROL_CHARACTERS.sub("", text.replace("\t", " "))


def _say(line: str, err: bool = False) -> None:
    """Echo a `line` of `install`'s own that names the repo, or a command to run on it (see _plain)."""
    click.echo(_plain(line), err=err)


def _index_repo(repo, plan, wait: bool, new_backend: bool = False) -> str:
    """Start the index `plan` (see _index_plan) of `repo` for `install`, follow it when `wait`, and
    say how it went. Returns "ready" when an agent session started now finds the repo's graph,
    "empty" when the index found nothing to put in one, "building" when it was left before its end
    was seen, and "failed" when an index failed or couldn't be started, with the command to run by
    hand: the install itself has succeeded by now, so this never raises.

    `new_backend` says this install changed the backend. The registry is the machine's and a graph
    is the database's, so a registered repo's graph is then in the database used before: its resync
    builds the graph in this one (with its deep pass: `install` asks for that in the plan), and is
    followed and summed up like a first index."""
    import time

    from auryn.core import lifecycle
    from auryn.core.home import index_log_path
    from auryn.core.plugins import _shell_command

    what, folder, args = plan
    resync = what == "resync" and not new_backend  # of a graph that is in this database
    command = _shell_command(["auryn", *args])
    again = f"Run it again with:  {command}"
    try:
        started = lifecycle.index_in_background(args)
    except Exception as e:  # noqa: BLE001 -- the agents are registered; a failed start must not fail the install
        _say(f"Could not start {'resyncing' if resync else 'indexing'} {folder} "
             f"({type(e).__name__}: {e}). Run it yourself:  {command}", err=True)
        return "ready" if resync else "failed"  # a repo whose graph is here has it, resynced or not
    log = index_log_path()
    if resync:
        _say(f"{folder} is already indexed: resyncing it in the background (log: {log}). {again}")
        return "ready"
    # The run's own last line in the log (see lifecycle.index_in_background): an earlier run's end
    # is in the same log, and a run that died says nothing more itself.
    watch = (f"It is done when the log ({log}) shows `{started.mark} done`; "
             f"if it shows `{started.mark} failed`, run it again with:  {command}")
    if not wait:
        _say(f"Indexing {folder} in the background. {watch}")
        return "building"
    _say(f"Indexing {folder} ...")
    lines: list[str] = []
    began = time.monotonic()

    def progress(new: list[str]) -> None:
        plain = [_plain(line) for line in new]  # every line that is echoed, live or at the end, is one of these
        lines.extend(line for line in plain if line.strip() and not line.startswith("--- "))  # not the run's marks
        # A log line is "TIME LEVEL [logger] message" (see logging_config): the message is the news.
        _show_progress(f"  {time.monotonic() - began:.0f} s  " + (lines[-1].split("] ", 1)[-1] if lines else ""))

    code = None
    try:
        code = started.follow(_INDEX_WAIT_SECONDS, progress)
        _show_progress(None)
        if code is not None:
            return _index_ended(repo, folder, lines, code, time.monotonic() - began, again,
                                registered_before=what == "resync")
    except KeyboardInterrupt:  # in the wait, or in the summary after it: the install is done either way
        _show_progress(None)
        _say(("Stopped waiting: the index goes on in the background. " if code is None
              else "Stopped before the summary: the index has ended. ") + watch)
        return "building"
    _say(f"Still indexing after {_INDEX_WAIT_SECONDS} s: it goes on in the background. {watch}")
    return "building"


def _index_ended(repo, folder: str, lines: list[str], code: int, seconds: float, again: str,
                 registered_before: bool = False) -> str:
    """Say how the index of `repo` that `install` followed to its end went, from its output in
    `lines`. Returns "ready" when it left the repo with a graph, "empty" when it found nothing to
    index, "failed" when it failed before that or had no plugin for any of the repo's files.

    An index registers the repo as its last step, so the registration says it got there. A repo
    that was registered before the run (`registered_before`: its graph is being built in another
    database) has that sign already: there the sign is the run's report, printed once the graph
    is written.

    Neither sign says that anything was indexed. A run that found no file to index, or in which
    every language's pass failed, still prints its report and registers the repo (`ingest dir`
    wires the trigger before it exits): a failed run that left the graph empty is a failed index.
    A first index that left it empty doesn't leave the repo registered (_unregister_empty)."""
    from pathlib import Path

    from auryn.core import session_hook

    try:
        indexed = session_hook.registered_graph(repo) is not None
    except Exception:  # noqa: BLE001 -- as unreadable as when the plan was made
        indexed = False
    reported = any(line.startswith("Totals:") for line in lines)
    if registered_before:
        indexed = indexed and reported
    empty = (reported or code) and _left_graph_empty(Path(folder), lines)
    unregistered = empty and not registered_before and _unregister_empty(folder)
    if code and empty:  # every language's pass failed: no graph was built
        indexed = False
    if not indexed:
        _echo_index_failure(f"Indexing {folder}", code, lines, again)
        return "failed"
    # By the folder that was indexed: from a linked worktree that is its main checkout (see
    # lifecycle.index_command), the folder the line before the wait named.
    name = Path(folder).name
    missing = _missing_plugins(folder) if empty else []
    if missing:  # not installed by the index: auto-install is off, or it failed, or the run was a `sync`
        by_hand, _ = _install_by_hand(*map(_at_core_version, missing))
        _say(f"Nothing was indexed in {name}: its files need a plugin that is not installed "
             f"({', '.join(missing)}). Install it yourself:  {by_hand}", err=True)
        _say(again, err=True)
    else:
        _say(f"Nothing to index in {name}: no files in a language Auryn can read." if empty
             else _indexed_line(Path(folder), lines, seconds))
    # What the index did to the repo for its resync trigger (with `commit`: the git hooks it wrote
    # to), which it prints after its totals. An install that asked no question has not said it yet.
    totals = max((at for at, line in enumerate(lines) if line.startswith("Totals:")), default=len(lines))
    for line in [] if unregistered else lines[totals + 1:]:
        if line.startswith(("Resync on ", "(")):
            click.echo(line)
    if code:  # a language, or its deep pass, failed: the rest is indexed and the repo is registered
        _echo_index_failure("Part of the index", code, lines, again)
    return "failed" if missing else "empty" if empty else "ready"


def _unregister_empty(folder: str) -> bool:
    """Take back what a first index that left the graph empty did to the repo at `folder`: its registration,
    which tells every new session that the repo has a graph, and the resync block in its git hooks. Once
    the repo has code, a session is asked to build its graph. Returns whether that was done."""
    from auryn.core import lifecycle
    from auryn.core.app_config import unregister_repo

    try:
        lifecycle.unwire_commit_hooks(folder)
        unregister_repo(folder, keep_declined=True)
        return True
    except Exception:  # noqa: BLE001 -- registered as `ingest dir` leaves it; the install must not fail
        return False


def _echo_index_failure(what: str, code: int, lines: list[str], again: str) -> None:
    """Say that `what` failed and why, from the index's output in `lines`, and the command to run again.

    A run that printed its report names every language that failed there, or whose deep pass did,
    ahead of the totals and of last lines that only point up to them. One that died before its
    report ends with its error."""
    from auryn.core.home import index_log_path

    failed = [line for line in lines if _REPORT_LANGUAGE_FAILED.match(line)]
    _say(f"{what} failed (exit code {code}). {'What failed, from' if failed else 'The end of'} its log "
         f"({index_log_path()}):", err=True)
    for line in failed or lines[-3:]:
        click.echo(f"  {line}", err=True)
    _say(again, err=True)


def _at_core_version(package: str) -> str:
    """The requirement for the plugin `package` at the installed core's version, which a release ships
    every plugin at: a plugin doesn't say itself which core it needs (see plugins.install_plugin)."""
    import importlib.metadata

    try:
        return f"{package}=={importlib.metadata.version('auryn-core')}"
    except Exception:  # noqa: BLE001 -- a source tree on PYTHONPATH: there is no version to name
        return package


def _missing_plugins(folder: str) -> list[str]:
    """The language plugins an index of `folder` went without (ingest.missing_plugins): an empty list
    also when that can't be told."""
    from auryn.core.ingest import missing_plugins

    try:
        return missing_plugins(folder)
    except Exception:  # noqa: BLE001 -- a detail of the closing lines must never fail the install
        return []


def _left_graph_empty(repo, lines: list[str]) -> bool:
    """Whether the index of `repo` that ended with the output `lines` left nothing to ask about: a
    repo of plain text files, or of a language Auryn doesn't know. Its report then has no language, or
    only ones without a file of theirs (a YAML file that is no Kubernetes manifest, say). An index
    that found its graph up to date reports no file either: there the graph itself says whether it
    is empty, and one that can't be read is not called so."""
    if _files_in_report(lines):
        return False
    return not _report_has_language(lines) or _count_in_graph(repo, "MATCH (n)") == 0


def _show_progress(text: str | None) -> None:
    """Rewrite the terminal's current line with `text`, or clear it (None): the live line of a wait
    that shows what it is waiting on. Does nothing when the output is not a terminal, so a pipe or a
    captured log gets whole lines only."""
    import shutil

    if not sys.stdout.isatty():
        return
    width = shutil.get_terminal_size().columns - 1
    click.echo("\r" + (text or "")[:width].ljust(width) + ("\r" if text is None else ""), nl=False)


def _indexed_line(repo, lines: list[str], seconds: float) -> str:
    """The line `install` ends a finished index of `repo` with: what was indexed, in numbers that
    are the repo's own. The files per language come from the ingest's report in `lines` (its
    output), the functions and methods from the graph an agent session will read. A number that
    can't be had is left out, never guessed."""
    from pathlib import Path

    files = sorted(_files_in_report(lines).items(), key=lambda item: -item[1])
    parts = [f"{count:,} {language} file{'' if count == 1 else 's'}" for language, count in files[:3]]
    if len(files) > 3:
        parts.append(f"{len(files) - 3} more kind{'' if len(files) == 4 else 's'} of file")
    functions = _functions_in_graph(repo)
    if functions:
        parts.append("1 function" if functions == 1 else f"{functions:,} functions and methods")
    return f"Indexed {Path(repo).name} in {seconds:.0f} s" + (": " + ", ".join(parts) if parts else "") + "."


def _functions_in_graph(repo) -> int | None:
    """How many functions and methods the code of the indexed repo at `repo` defines, by its graph
    (see _count_in_graph). The placeholders the graph keeps for symbols defined outside it
    (graph_queries.is_external) are Function and Method nodes too, and are not counted."""
    return _count_in_graph(repo, "MATCH (n) WHERE (n:Function OR n:Method) AND coalesce(n.resolved, true) "
                                 "AND NOT n.id STARTS WITH 'extern://'")


def _count_in_graph(repo, match: str) -> int | None:
    """How many nodes `match`, a Cypher clause that names them `n`, finds in the graph of the
    indexed repo at `repo`. None when the graph can't be read, or holds other repos too (the count
    would be theirs as well)."""
    from auryn.core import graph_queries, session_hook

    try:
        name = session_hook.graph_name_for(repo)
        if name is None:
            return None
        graph = connect(dataclasses.replace(_resolve_connection(None, None, None, None, False), graph_name=name))
        if len({r["repo_uri"] for r in graph_queries.repositories(graph)}) > 1:
            return None
        return graph.ro_query(f"{match} RETURN count(n)").result_set[0][0]
    except Exception:  # noqa: BLE001 -- a detail of the closing line must never fail the install
        return None


@cli.command("uninstall")
@click.option("--purge", is_flag=True, default=False, help="Also delete ~/.auryn (config + ALL graphs).")
@click.option("--force", is_flag=True, default=False,
              help="Finish even when an agent can't be deregistered (its CLI is gone for good): forget it anyway.")
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
def uninstall(purge, force, yes) -> None:
    """Reverse `install`: stop the local server and deregister Auryn from every agent it was
    registered with. Keeps ~/.auryn (your graphs) unless --purge. In your repos, only Auryn's
    resync block comes out of their git hooks; a repo where it can't is named, and the exit code is 1."""
    from auryn.core import hooks, watcher
    from auryn.core.app_config import load_config
    from auryn.core.install import do_uninstall

    if not yes:
        msg = "Deregister Auryn from all agents and stop the local server?"
        if purge:
            msg += " This also DELETES ~/.auryn (all graphs)."
        if not click.confirm(msg, default=True):
            return
    watcher.stop_watcher()
    recorded = load_config()
    removed = do_uninstall(purge=purge, force=force).agents
    failed = ", ".join(a.name for a in recorded.agents if a not in removed)
    if removed or not failed:
        click.echo(f"Deregistered from: {', '.join(a.name for a in removed) or '(no agents were registered)'}")
    stuck = [repo.local_dir for repo in recorded.repos if hooks.is_installed(repo.local_dir)]
    for local_dir in stuck:  # a hook we couldn't clean: its next commit runs `auryn sync` again
        click.echo(f"Could not take Auryn's resync block out of the git hooks of {local_dir} -- "
                   "remove it by hand.", err=True)
    if failed and not force:  # they stay on record, so the next run can retry
        raise click.ClickException(
            f"Could not deregister from: {failed} (see the warning above). Kept on record"
            + (", and ~/.auryn with it" if purge else "")
            + f" -- run `auryn uninstall{' --purge' if purge else ''}` again once that is fixed, or with --force"
            " to forget it anyway.")
    if failed:
        click.echo(f"Forgot without deregistering: {failed} -- remove Auryn from it by hand.", err=True)
    if purge:
        click.echo("Removed ~/.auryn.")
    click.echo("Remove the CLI itself with:  uv tool uninstall auryn")
    if stuck:  # named above; a script sees it too
        raise SystemExit(1)


@cli.group("git-info")
def git_info_group() -> None:
    """Manage collection of local Git history and public GitHub metadata."""


@git_info_group.command("sync")
@click.argument("path", required=False, default=".")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend.")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--graph", "graph_name", default=None, help="Target graph. Default: resolved from PATH.")
@click.option("--force-remote/--no-force-remote", default=True,
              help="Refresh GitHub metadata now (default), or respect the once-a-day throttle.")
@click.option("--source-uri", "source_uri", default=None,
              help="Canonical source URI (e.g. the clone URL) when it differs from PATH; links "
                   "provenance to the code graph's Project.repo_uri. Default: PATH.")
def git_info_sync(path, host, port, username, password, ssl, graph_name, force_remote, source_uri) -> None:
    """Collect all locally reachable Git history and public GitHub metadata for PATH.

    Runs synchronously (this process does the work) and is single-flight per graph: if a sync is
    already running for the same graph it exits, so overlapping triggers never collect twice. Code
    ingestion spawns this DETACHED, so a one-shot `auryn ingest` doesn't cut the collection short."""
    import dataclasses
    import hashlib
    from pathlib import Path
    from auryn.core.app_config import get_repo, load_config
    from auryn.core.git_info import sync_git_info
    from auryn.core.home import run_dir
    from auryn.core.project import resolve_project_root
    try:
        import fcntl
    except ImportError:  # pragma: no cover -- native Windows: no single-flight lock, just run
        fcntl = None

    if not load_config().git_info_enabled:
        # Honor the opt-out: a trigger (the watcher, a commit/save hook) must not recreate the subgraph
        # after `git-info disable`. `git-info enable` flips the setting before it invokes this.
        click.echo("Git information is disabled; skipping. Run `auryn git-info enable` to turn it on.")
        return

    root = Path(resolve_project_root(path))
    if not graph_name:
        from auryn.core.project import repo_graph_name

        graph_name = repo_graph_name(get_repo(str(root)), root)
    config = dataclasses.replace(_resolve_connection(host, port, username, password, ssl), graph_name=graph_name)

    run_dir().mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(graph_name.encode()).hexdigest()[:16]
    lock = open(run_dir() / f"git-info-{key}.lock", "w")  # noqa: SIM115 -- held for the sync's duration
    if fcntl is not None:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            click.echo("Git information sync already running for this graph; skipping.")
            lock.close()
            return
    try:
        summary = sync_git_info(GraphWriter(connect(config)), str(root),
                                source_uri=source_uri or str(root), force_remote=force_remote)
        click.echo(f"Git information synced: {summary}")
    finally:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


@git_info_group.command("enable")
@click.argument("path", required=False, default=".")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend.")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.pass_context
def git_info_enable(ctx, path, host, port, username, password, ssl) -> None:
    """Enable Git information collection and sync PATH immediately."""
    from auryn.core.app_config import set_git_info_enabled
    set_git_info_enabled(True)
    ctx.invoke(git_info_sync, path=path, host=host, port=port, username=username,
               password=password, ssl=ssl)


@git_info_group.command("disable")
def git_info_disable() -> None:
    """Disable Git information collection on future ingests."""
    from auryn.core.app_config import set_git_info_enabled
    removed = _purge_git_info_backend()
    set_git_info_enabled(False)
    click.echo(f"Git information disabled; removed {removed} provenance nodes from the configured backend.")


def _git_info_watch_targets() -> list[str]:
    """Every registered repo's local checkout that still exists on disk, de-duplicated by resolved
    path. This is the enumeration the multi-project watcher refreshes. The registry (keyed by local
    checkout, ADR 0003) is the right source: git-info needs a local path to read `git log`, so a
    *remote-only* ingest -- which has a graph `Project` node but no checkout -- isn't a target anyway.
    Co-located repos in one graph each have their own registry entry, so they are all enumerated."""
    from pathlib import Path
    from auryn.core.app_config import load_config
    seen: set[str] = set()
    targets: list[str] = []
    for reg in load_config().repos:
        p = Path(reg.local_dir)
        if p.is_dir():
            resolved = str(p.resolve())
            if resolved not in seen:
                seen.add(resolved)
                targets.append(resolved)
    return targets


@git_info_group.command("watch")
@click.argument("path", required=False, default=None)
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend.")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--graph", "graph_name", default=None,
              help="Target graph (single-repo mode). Default: resolved from PATH.")
@click.option("--interval", default=3600, type=int, show_default=True,
              help="Seconds between GitHub refreshes.")
@click.pass_context
def git_info_watch(ctx, path, host, port, username, password, ssl, graph_name, interval) -> None:
    """Periodically refresh GitHub metadata so new issues/PRs/releases/CI are picked up even when the
    code isn't changing (code-triggered syncs otherwise refresh GitHub at most once a day).

    With no PATH (and no --graph) this is a MULTI-PROJECT daemon: each interval it refreshes EVERY
    registered repository across EVERY graph, re-reading the registry each tick so newly ingested repos
    are picked up automatically. Pass a PATH to watch a single checkout instead.

    One watcher runs per machine -- a second invocation exits immediately. Within a graph, co-located
    repos are refreshed sequentially so they never trip the per-graph single-flight lock. Runs in the
    foreground -- run it under your process manager (systemd, nohup, a container) alongside the ingest
    client."""
    import signal
    import time
    from auryn.core.home import run_dir
    try:
        import fcntl
    except ImportError:  # pragma: no cover -- native Windows: no single-instance guard, just run
        fcntl = None

    multi = path is None and not graph_name

    # Hard single-instance guard (one watcher per machine). A flock, not a bare pidfile, so a crashed
    # watcher's lock is released by the OS automatically -- no stale-pid races.
    run_dir().mkdir(parents=True, exist_ok=True)
    guard = open(run_dir() / "git-info-watch.lock", "w")  # noqa: SIM115 -- held for the daemon's life
    if fcntl is not None:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            click.echo("A git-info watcher is already running; exiting.")
            guard.close()
            return

    stop = {"flag": False}

    def _handle(*_):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    scope = "all registered repositories" if multi else (path or ".")
    click.echo(f"Watching GitHub activity for {scope} every {interval}s (Ctrl-C to stop).")
    try:
        while not stop["flag"]:
            if multi:
                targets = [(t, None) for t in _git_info_watch_targets()]
                if not targets:
                    click.echo("No registered repositories yet; will re-check next interval.")
            else:
                targets = [(path or ".", graph_name)]
            for target_path, target_graph in targets:  # sequential: never collides with the per-graph lock
                if stop["flag"]:
                    break
                try:
                    ctx.invoke(git_info_sync, path=target_path, host=host, port=port,
                               username=username, password=password, ssl=ssl,
                               graph_name=target_graph, force_remote=True)
                except Exception as exc:  # noqa: BLE001 -- one repo's failure must not stop the rest
                    click.echo(f"Refresh failed for {target_path} ({exc}); continuing.", err=True)
            for _ in range(max(interval, 1)):  # sleep in 1s steps so Ctrl-C is responsive
                if stop["flag"]:
                    break
                time.sleep(1)
    finally:
        if fcntl is not None:
            fcntl.flock(guard, fcntl.LOCK_UN)
        guard.close()
    click.echo("Stopped watching GitHub activity.")


def _conn_options(fn):
    """Standard FalkorDB connection flags (shared by list/forget). With no --host, the
    configured backend is used (local starts on demand)."""
    fn = click.option("--host", default=None, help="FalkorDB host. Default: the configured backend.")(fn)
    fn = click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")(fn)
    fn = click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")(fn)
    fn = click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")(fn)
    fn = click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")(fn)
    return fn


def _repo_graph(path, graph_name, host, port, username, password, ssl, project=None):
    """(repo root, graph, project) for a repository folder, resolved like `impact` and `sync` do.
    `project` -- the one the repository is in the graph, as its node ids name it -- is None when the
    graph holds one project only; in a graph shared by several it is `project`, else the repository's
    registered project name, else its folder's name."""
    from pathlib import Path

    from auryn.core import impact as impact_mod
    from auryn.core.app_config import get_repo
    from auryn.core.graph_client import lift_resultset_cap
    from auryn.core.project import resolve_project_root

    target = resolve_project_root(path)
    root = Path(impact_mod.git_toplevel(str(target))).resolve()
    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    graph_name = graph_name or _graph_of(root)
    if graph_name not in client.list_graphs():
        raise click.ClickException(f"{root} isn't indexed (no graph {graph_name!r}). Index it first: auryn ingest dir {root}")
    graph = client.select_graph(graph_name)
    try:  # coverage reads are only whole without the result-size cap, which a server restart restores
        lift_resultset_cap(graph)
    except Exception as e:  # noqa: BLE001 -- e.g. a read-only user: a cut-short read could miss tests
        raise click.ClickException(f"couldn't lift the server's result-size cap ({e}): reads could be cut short "
                                   "(set RESULTSET_SIZE -1 on the server, or connect as a user who can)") from e
    ids = {}  # project name -> the name its node ids carry
    for name, pid in graph.ro_query("MATCH (p:Project) RETURN p.name, p.id").result_set:
        if name and pid and "://" in pid:
            ids.setdefault(name, pid.split("://", 1)[1].split("/", 1)[0])
    if project is not None:
        if project not in ids:
            raise click.ClickException(f"no project {project!r} in graph {graph_name!r} (it has: {', '.join(sorted(ids))})")
        return root, graph, ids[project]
    if len(set(ids.values())) <= 1:
        return root, graph, None
    reg = get_repo(str(root))
    guess = reg.project_name if reg and reg.project_name else root.name
    if guess not in ids:
        raise click.ClickException(f"graph {graph_name!r} holds several projects ({', '.join(sorted(ids))}): "
                                   "say which is this repository's with --project")
    return root, graph, ids[guess]


_project_option = click.option(
    "--project", "project", default=None,
    help="In a graph shared by several repositories, this repository's project. Default: its registered "
         "project, else its folder's name (not needed when the graph holds one project).")


@cli.group("coverage")
def coverage_group() -> None:
    """Per-test coverage in the graph: which functions each test runs (COVERS edges), for picking
    the tests a change needs (`auryn tests-for`)."""


@coverage_group.command("ingest")
@click.option("--pytest-json", "pytest_json", default=None,
              help="`coverage json --show-contexts` output of a `pytest --cov --cov-context=test` run.")
@click.option("--manifest", "manifest", default=None,
              help="JSON {test id: coverage file (or a list)}: one test's coverage per file, in LCOV, "
                   "Cobertura XML or Go coverprofile format (told apart by content).")
@click.option("--go-profiles", "go_profiles", default=None, hidden=True,
              help="Same as --manifest (kept for older scripts).")
@click.option("--lcov", "lcov", default=None,
              help="One LCOV file holding every test's coverage, each record named by its test (TN:).")
@click.option("--test-list", "test_list", multiple=True,
              help="The runner's own list of its tests (as for `tests-for --test-list`; repeat per runner): "
                   "marks them as tests, coverage or not, and unmarks tests it no longer lists.")
@click.option("--order-check", "order_check", default=None,
              help="The same coverage from a second run in another test order (same format). Functions "
                   "whose covering tests differ run once per process (a lazy compile, a cache fill); "
                   "a change to one runs every test.")
@click.option("--path", default=None, help="Repository directory. Default: CLAUDE_PROJECT_DIR, else the current directory.")
@click.option("--graph-name", default=None, help="Graph to write to. Default: the graph of that repository.")
@_project_option
@_conn_options
def coverage_ingest(pytest_json, manifest, go_profiles, lcov, test_list, order_check, path, graph_name, project, host, port,
                    username, password, ssl) -> None:
    """Record which functions each test ran: marks test functions (`is_test`, `test_ids`) and replaces
    each test's COVERS edges. Ingest the coverage of the tests you ran; the rest keep theirs."""
    from auryn.core import test_impact

    manifest = manifest or go_profiles
    given = [x for x in (pytest_json, manifest, lcov) if x]
    if len(given) > 1 or not (given or test_list):
        raise click.UsageError("give one of --pytest-json / --manifest / --lcov, and/or --test-list")
    if order_check and not given:
        raise click.UsageError("--order-check needs the coverage it is compared with")
    root, graph, project = _repo_graph(path, graph_name, host, port, username, password, ssl, project)
    # Every input is read (and refused if it can't be) before the first write: a half-applied
    # ingest -- tests unmarked, then the coverage unreadable -- is worse than none.
    ids = []
    for one in test_list:
        with click.open_file(one) as fh:  # '-': stdin
            ids += test_impact.read_test_list(fh.read(), str(root))
    cov = second = None
    every: dict[str, set[int]] = {}
    if given:
        read = {pytest_json: lambda f, e: test_impact.read_pytest_json(f, str(root), everywhere=e),
                manifest: lambda f, e: test_impact.read_coverage_manifest(f, str(root)),
                lcov: lambda f, e: test_impact.read_lcov_tests(f, str(root))}[given[0]]
        try:
            cov = read(given[0], every)
            second = read(order_check, {}) if order_check else None
        except (OSError, ValueError) as e:
            raise click.ClickException(f"couldn't read coverage: {e}") from e
    if test_list:
        mrep = test_impact.mark_tests(graph, ids, str(root), project=project)
        click.echo(f"{mrep.marked} test functions marked from the runner's list; {len(mrep.unmarked)} no longer "
                   f"listed, unmarked" + (f"; {len(mrep.unresolved)} with no function in the graph, run "
                                         f"on every change (e.g. {mrep.unresolved[0]})" if mrep.unresolved else ""))
    if cov is None:
        return
    rep = test_impact.ingest_coverage(graph, cov, source_root=str(root), everywhere=every, project=project, keep_cases=False)
    click.echo(f"{rep.tests} tests: {rep.nodes} test functions, {rep.edges} COVERS edges"
               + (f"; {len(rep.unresolved)} not found in the graph, run on every change (e.g. {rep.unresolved[0]})" if rep.unresolved else ""))
    if second is not None:
        flagged = test_impact.mark_order_dependent(graph, cov, second, project=project)
        click.echo(f"{len(flagged['process'])} functions run once per process (a change runs every test); "
                   f"{len(flagged['scope'])} are setup shared within test files (a change runs those files' tests)")


@coverage_group.command("collect")
@click.option("--path", default=None, help="Repository directory. Default: CLAUDE_PROJECT_DIR, else the current directory.")
@click.option("--graph-name", default=None, help="Graph to write to. Default: the graph of that repository.")
@click.option("--dry-run", is_flag=True, default=False, help="Show the runners found and the commands, run nothing.")
@click.option("--runner", "only", multiple=True, help="Only this runner (by name, as --dry-run shows it). Repeatable.")
@click.option("--jobs", default=0, type=int, help="Tests run at a time. Default: the runner's setting, else the CPU count.")
@click.option("--tests", "tests_from", default=None,
              help="Only these tests: a file of test ids, one per line ('-' for stdin), as `tests-for` "
                   "prints them. Every other test keeps the coverage it has. For the main branch: "
                   "re-record what a push changed.")
@click.option("--since", "since", default=None,
              help="With --tests: they are the tests the changes since this commit need, as `tests-for "
                   "--json` reports it (`diffed_from`). When the coverage was recorded there, it is then "
                   "the coverage of HEAD.")
@click.option("--save", "save_dir", default=None, metavar="DIR",
              help="Save what the run recorded to DIR instead of ingesting it, the graph untouched: for "
                   "one shard of a suite CI splits across jobs (a marker, files, a runner each). "
                   "`--merge` ingests the shards.")
@click.option("--merge", "merge_dirs", multiple=True, metavar="DIR",
              help="Run nothing: ingest the recordings `--save` wrote, as one run that listed and ran "
                   "every shard's tests (a test no shard lists is no longer listed). Repeatable; a DIR "
                   "may also hold one folder per shard (downloaded artifacts). Shards run with --tests "
                   "(and --since) update only those tests, as one --tests run does.")
@_project_option
@_conn_options
def coverage_collect(path, graph_name, dry_run, only, jobs, tests_from, since, save_dir, merge_dirs, project, host,
                     port, username, password, ssl) -> None:
    """Run the whole test suite, each test's coverage recorded apart, and ingest it: for the job that
    runs the suite on the main branch, in the environment the tests run in. Runners come from
    `.auryn/tests.toml`, else are detected (pytest, Go modules, Cargo workspaces, Jest, Vitest, Maven, Gradle). Records which tests
    failed (they run again on every change until they pass) and marks every listed test.

    The graph remembers the commit its coverage is of: HEAD, after a whole-suite run (or a --tests
    --since run) on a clean checkout. `tests-for` diffs from there.

    In shards: each shard job runs `coverage collect --save DIR` (its own part of the suite, e.g.
    PYTEST_ADDOPTS="-m slow"), then one job, on the same commit, runs `coverage collect --merge DIR
    ...` with every shard's DIR."""
    import os
    from pathlib import Path

    from auryn.core import test_collect

    if save_dir is not None and not save_dir.strip():  # `--save "$DIR"` with DIR unset: never ingest instead
        raise click.UsageError("--save needs a folder")
    if merge_dirs:
        if dry_run or only or jobs or tests_from is not None or since or save_dir:
            raise click.UsageError("--merge runs nothing: --dry-run, --runner, --jobs, --tests, --since and --save "
                                   "go with the shards' --save runs")
        _merge_recordings(path, merge_dirs, graph_name, project, host, port, username, password, ssl)
        return
    if since and tests_from is None:
        raise click.UsageError("--since goes with --tests")
    root = Path(path or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    # the checkout the run starts from: its files a run may write don't count, nor a commit made
    # while it runs (the coverage is of the commit it started at)
    if save_dir and not dry_run:  # an earlier run's recording there: gone, so a run that fails leaves none
        from auryn.core import recording

        recording.discard(save_dir)
    clean, started_at = _clean(root), _commit(root, "HEAD")

    try:
        found = test_collect.runners(str(root))
    except (OSError, ValueError) as e:
        raise click.ClickException(str(e)) from e
    if not found:
        raise click.ClickException(f"no test runner found in {root}: add {test_collect.CONFIG} (see `auryn coverage collect --help`)")
    log = lambda m: click.echo(m, err=True)  # noqa: E731
    tests = None
    if tests_from is not None:
        with click.open_file(tests_from) as fh:
            tests = {line.strip() for line in fh if line.strip()}
        # --since moves the coverage on only from the commit it was recorded at: with none known (a
        # recording on uncommitted changes, or an Auryn before 1.15.3's of an untracked build file or
        # a doctest) it never would, and every pull request would count no lag. Every test then, so
        # the coverage is HEAD's again.
        if since and not save_dir and not dry_run:
            from auryn.core import test_impact

            _, graph, proj = _repo_graph(str(root), graph_name, host, port, username, password, ssl, project)
            if test_impact.coverage_commit(graph, proj) is None:
                of = f" of {', '.join(only)}" if only else ""  # some runners only: still no commit's after
                click.echo(f"The coverage's commit is unknown: recording every test{of}, not only the "
                           f"{len(tests)} the changes since {since[:12]} need"
                           + (" (the other runners' coverage keeps it unknown)." if only else ", so it is HEAD's again."))
                tests = since = None
    if tests is not None:
        if not tests:
            click.echo("No tests to run: nothing to record.")
            if save_dir and not dry_run:  # a shard that lists nothing: the merge then unmarks no test
                _save_recording(save_dir, test_collect.Collected(), root, found, only, clean, started_at,
                                subset=True, since=since, listed_any=False)
                return
            if since and not dry_run:
                _, graph, project = _repo_graph(str(root), graph_name, host, port, username, password, ssl, project)
                _advance_coverage_commit(graph, root, project, since=since, clean=clean, head=started_at)
            return
    res = test_collect.collect(str(root), only=list(only) or None, dry_run=dry_run, jobs=jobs, log=log,
                               tests=tests)
    if dry_run:
        return
    if res.failed:  # by name (also when the run errs): each reruns on every pull request until it passes
        shown = sorted(res.failed)[:20]
        click.echo("failed: " + ", ".join(shown)
                   + (f" (+{len(res.failed) - len(shown)} more)" if len(res.failed) > len(shown) else ""))
    if res.errors:
        for e in res.errors:
            click.echo(click.style(f"error: {e}", fg="red"), err=True)
        if save_dir:  # saved with its errors: a merge names this shard's failure, not a missing file
            _save_recording(save_dir, res, root, found, only, clean, started_at, subset=tests is not None,
                            since=since, quiet=True)
            raise click.ClickException("recording saved with its errors: a merge refuses it (wrong coverage is "
                                       "worse than none)")
        raise click.ClickException("coverage not ingested: fix the errors above (wrong coverage is worse than none)")
    if save_dir:
        _save_recording(save_dir, res, root, found, only, clean, started_at, subset=tests is not None, since=since)
        return
    _, graph, project = _repo_graph(str(root), graph_name, host, port, username, password, ssl, project)
    whole = {r.name for r in found} <= set(only) if only else True  # --runner naming every runner: all of them
    _ingest_collected(graph, root, project, res, unmark=whole, whole_runners=whole, subset=tests is not None,
                      since=since, clean=clean, started_at=started_at)


def _save_recording(dest, res, root, found, only, clean, started_at, subset, since, listed_any=True,
                    quiet=False) -> None:
    """`coverage collect --save`: the run's recording to DEST, for `--merge`."""
    from auryn.core import recording

    names = [r.name for r in found]
    try:
        where = recording.save(dest, recording.Saved(
            collected=res, commit=started_at, clean=clean, subset=subset,
            since=since and (_commit(root, since) or since),  # a commit, not a ref the merge may not have
            runners=[n for n in names if not only or n in only], all_runners=names, listed_any=listed_any))
    except OSError as e:
        raise click.ClickException(f"couldn't save the recording to {dest}: {e}") from e
    if not quiet:
        click.echo(f"{len(res.listed)} tests listed, {len(res.coverage)} ran, {len(res.failed)} failed; "
                   f"saved to {where} (`coverage collect --merge` ingests it)")


def _merge_recordings(path, dirs, graph_name, project, host, port, username, password, ssl) -> None:
    """`coverage collect --merge`: several shards' saved recordings, ingested as one run."""
    import os
    from pathlib import Path

    from auryn.core import recording

    root = Path(path or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    try:
        saved = [recording.load(p) for p in recording.find(list(dirs))]
        commits = {s.commit for s in saved}
        if len(commits) > 1:
            raise ValueError("the shards ran on different commits (" + ", ".join(sorted(str(c) for c in commits))
                             + "): merge shards of one commit")
        head, (ran_at,) = _commit(root, "HEAD"), commits
        if head and ran_at and head != ran_at:  # their lines are that commit's, not this graph's code
            raise ValueError(f"the shards ran on {ran_at}, this checkout is at {head}: merge on the shards' commit")
        since = {s.since for s in saved}
        if len(since) > 1 or len({s.subset for s in saved}) > 1:
            raise ValueError("the shards ran different selections (some with --tests or --since, some not)")
        listing = [s for s in saved if s.listed_any]
        res = recording.merge(listing, dirs=[s.where for s in listing]) if listing else None
    except (OSError, ValueError) as e:
        raise click.ClickException(f"recordings not merged: {e}") from e
    since, subset = since.pop(), saved[0].subset
    # the shards' checkouts and this one: a graph synced from uncommitted changes is no commit's either
    clean = all(s.clean for s in saved) and _clean(root)
    started_at = commits.pop()
    if res is None:  # every shard had no test to run
        click.echo("No tests to run: nothing to record.")
        if since:
            _, graph, project = _repo_graph(str(root), graph_name, host, port, username, password, ssl, project)
            _advance_coverage_commit(graph, root, project, since=since, clean=clean, head=started_at)
        return
    if res.failed:
        shown = sorted(res.failed)[:20]
        click.echo("failed: " + ", ".join(shown)
                   + (f" (+{len(res.failed) - len(shown)} more)" if len(res.failed) > len(shown) else ""))
    ran = {n for s in saved for n in s.runners}
    whole_runners = {n for s in saved for n in s.all_runners} <= ran
    _, graph, project = _repo_graph(str(root), graph_name, host, port, username, password, ssl, project)
    click.echo(f"merging {len(saved)} recordings", err=True)
    for n in {n for s in saved for n in s.all_runners}:  # a runner only shards with no test to run ran
        res.untested_files.setdefault(n, set())  # no file known untested there (test_collect.untested_everywhere)
    # a shard that listed nothing (no test to run) leaves the suite's list unknown: no test unmarked
    _ingest_collected(graph, root, project, res, unmark=whole_runners and len(listing) == len(saved),
                      whole_runners=whole_runners, subset=subset, since=since, clean=clean, started_at=started_at)


def _ingest_collected(graph, root, project, res, unmark, whole_runners, subset, since, clean, started_at) -> None:
    """Write a run's recording (`coverage collect`, or `--merge`'s of several) to the graph."""
    from auryn.core import test_collect, test_impact

    # --runner: the other runners' tests are missing from the list, not gone; and --tests or
    # --runner: the coverage is only part of the suite's
    mrep = test_impact.mark_tests(graph, res.listed, str(root), unmark=unmark, project=project)
    complete = whole_runners and not subset
    rep = test_impact.ingest_coverage(graph, res.coverage, source_root=str(root), failed=res.failed, everywhere=res.everywhere,
                                      complete=complete, project=project, durations=res.durations,
                                      unmeasured=res.unmeasured, measured=res.measured,
                                      unrecorded=res.unrecorded, skipped_cases=res.skipped_cases,
                                      untested_files=test_collect.untested_everywhere(res) if complete else None,
                                      ran_files=res.ran_files, per_object=res.per_object)
    # every runner's whole list: the test classes the graph knows that none of them lists are never
    # recorded -- `tests-for` selects them on every change, and the recording says so (#1334)
    if unmark:
        never = test_impact.update_never_listed_tests(graph, res.listed, project)
        try:
            acked = test_collect.acknowledged_unrecorded(str(root))
        except (OSError, ValueError) as e:  # it only silences the warning: warned in full
            click.echo(click.style(f"error: {e}", fg="red"), err=True)
            acked = []
        warning = test_collect.unrecorded_warning(str(root), never, acked)
        if warning:
            click.echo(click.style(f"warning: {warning}", fg="yellow"), err=True)
    # the coverage is HEAD's only if every listed test ran, and the graph is at HEAD. A test it ran
    # with no node in the graph (a doctest, a plugin's item) doesn't stop that: no coverage of its is
    # stored, and it runs on every change (unknown_tests) until a recording finds its node.
    whole = not res.skipped
    if complete:
        _advance_coverage_commit(graph, root, project, clean=clean and whole, head=started_at)
    elif since and whole_runners:
        _advance_coverage_commit(graph, root, project, since=since, clean=clean and whole, head=started_at)
    click.echo(f"{len(res.listed)} tests listed, {len(res.coverage)} ran, {len(res.failed)} failed; "
               f"{rep.nodes} test functions, {rep.edges} COVERS edges; {len(mrep.unmarked)} tests no longer listed"
               + (f"; {len(res.unmeasured)} skipped every case (they run on every pull request until one runs)"
                  if res.unmeasured else "")
               + (f"; {len(res.unrecorded)} started processes whose coverage wasn't recorded (they run on every "
                  "pull request)" if res.unrecorded else "")
               + (f"; {len(rep.unresolved)} not found in the graph, run on every change (e.g. {rep.unresolved[0]})" if rep.unresolved else ""))


def _git(root, *args, env: dict | None = None) -> str | None:
    import subprocess

    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                       env={**os.environ, **env} if env else None)
    return r.stdout.strip() if r.returncode == 0 else None


def _commit(root, ref) -> str | None:
    """The full id of commit `ref`, None if this clone doesn't have it. Asked without fetching: in
    a partial clone (CI's `--filter=blob:none` fetches) git would fetch a missing commit on the
    spot, with its whole history -- slow, and it would make a missing coverage commit present."""
    return _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", env={"GIT_NO_LAZY_FETCH": "1"})


# Untracked files a build or a test run leaves that are no code nor configuration a run reads: the
# metadata `pip install -e .` writes (`*.egg-info`), byte code, caches, build output, logs, and what
# a C/C++ coverage build writes beside its sources -- gcc's or clang's coverage notes and counts
# (`*.gcno`, `*.gcda`, `*.gcov`, `*.profraw`), which a recording's own build leaves wherever the
# project's .gitignore doesn't name them (a vendored dependency's folder). Any other untracked file
# (a module, a test, a `pytest.ini`, an `.obj` a test may read as a 3D model) may change what the
# recording ran.
_ARTIFACT_DIRS = re.compile(r"(?:^|/)(?:[^/]+\.(?:egg-info|dist-info)|\.eggs|__pycache__|\.pytest_cache|\.mypy_cache|"
                            r"\.ruff_cache|\.tox|\.nox|build|dist|node_modules|target|obj)/")
_ARTIFACT_FILES = re.compile(r"(?:\.py[cod]|\.log|\.gcno|\.gcda|\.gcov|\.profraw|(?:^|/)\.coverage(?:\.[^/]*)?)$")


def _clean(root) -> bool:
    """No uncommitted change to a tracked file, and no untracked file a run may read: only build and
    run artifacts (`_ARTIFACT_DIRS`, `_ARTIFACT_FILES`) may be untracked, such as the `*.egg-info`
    that `pip install -e .` writes. Files git ignores never count."""
    import subprocess

    p = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "-z", "--untracked-files=all"],
                       capture_output=True)
    if p.returncode != 0:
        return False
    for entry in p.stdout.decode("utf-8", "surrogateescape").split("\0"):  # (a name git leaves raw)
        if not entry:
            continue
        if not entry.startswith("??"):  # a tracked file changed (a rename's second entry follows one)
            return False
        path = entry[3:]
        if not (_ARTIFACT_DIRS.search(path) or _ARTIFACT_FILES.search(path)):
            return False
    return True


def _graph_at(graph, project, head: str | None) -> bool:
    """Whether the graph's code is HEAD's: the commit its last sync recorded (`ingest repo`), when it
    recorded one (a directory ingest records a content hash, which says nothing either way)."""
    from auryn.core import impact, test_impact

    shas = {
        sha
        for pid, sha, kind in graph.ro_query(
            "MATCH (p:Project) RETURN p.id, p.commit_sha, p._commit_kind"
        ).result_set
        if test_impact.in_project(pid, project) and impact.is_commit_sha(sha, kind)
    }
    return not shas or shas == {head}


def _advance_coverage_commit(graph, root, project, since=None, clean=None, head=None) -> None:
    """After recording: the coverage is now HEAD's -- for a whole-suite run, or (`since`) for a run of
    the tests the changes since `since` need when the coverage was `since`'s. It is no commit's when
    the run saw uncommitted changes (`clean`: the checkout's state before the run; also false when
    the run's tests weren't all in the graph), or the graph isn't at HEAD: a whole-suite run then
    forgets the commit, a partial one keeps it (its other tests' coverage is still of that commit,
    and the diff from it still holds). `head`: HEAD when the run started; a HEAD that moved since
    makes the coverage no commit's too."""
    from auryn.core import test_impact

    now = _commit(root, "HEAD")
    head = head or now
    ok = (_clean(root) if clean is None else clean) and head is not None and head == now \
        and _graph_at(graph, project, head)
    if since is None:
        test_impact.set_coverage_commit(graph, head if ok else None, project)
        return
    stamped, base = test_impact.coverage_commit(graph, project), _commit(root, since)
    if ok and stamped and base and stamped == base:
        test_impact.set_coverage_commit(graph, head, project)


@cli.command("tests-for")
@click.option("--base", default=None, help="Base git ref. With --head, diffs base..head; alone, base vs the working tree.")
@click.option("--head", default=None, help="Head git ref (use with --base).")
@click.option("--staged", is_flag=True, default=False, help="Use staged changes instead of all uncommitted changes.")
@click.option("--path", default=None, help="Repository directory to diff. Default: CLAUDE_PROJECT_DIR, else the current directory.")
@click.option("--graph-name", default=None, help="Graph to resolve against. Default: the graph of that repository.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON: tests (with reasons), run_all, uncovered.")
@click.option("--fail-on-uncovered", is_flag=True, default=False,
              help="Exit 2 when the change touches a function no test runs (missing-tests alert).")
@click.option("--merge-base", "merge_base", default=None,
              help="Diff from where the branch left this ref (e.g. origin/main): only the branch's own changes, "
                   "as a pull request shows them. Instead of --base.")
@click.option("--test-list", "test_list", multiple=True,
              help="The runner's own list of its tests, '-' for stdin: `pytest --collect-only -q`, "
                   "`go test -list . ./...`, `cargo test -- --list 2>&1`, or one test id per line. "
                   "Says which functions are tests instead of guessing from names. Repeat it for "
                   "each runner; languages no list covers are still guessed from names.")
@click.option("--test-list-format", type=click.Choice(["auto", "pytest", "go", "cargo", "ids"]), default="auto",
              show_default=True, help="Format of --test-list.")
@click.option("--known", "with_known", is_flag=True, default=False,
              help="With --json, also: known_ids (every test id the graph knows, whole: "
                   "those a runner's list marked too; known_tests may count a parametrized test by its "
                   "cases, so the two can differ), failing_ids (those whose last recorded run failed; "
                   "kept per test id, so of a test method inherited by several classes only the classes "
                   "whose run failed) and graph_nodes / "
                   "graph_edges (the graph's size). For a post-merge check that compares a full run with "
                   "this selection.")
@click.option("--pytest-plugin", "pytest_plugin", default=None, metavar="DIR",
              help="Also write, into DIR, a pytest plugin (auryn_select.py, standard library only) with the "
                   "selection (auryn_tests.txt) and its test files (auryn_test_files.txt), for a job that runs "
                   "the tests where Auryn isn't installed: `PYTHONPATH=DIR pytest -p auryn_select`. It "
                   "collects only the selected files and keeps only the selected tests, so a module "
                   "skipped at import is reported as skipped. Empty lists when every test must run. "
                   "With it (or --test-list), a parametrized pytest test only some cases of which ran "
                   "the changed code is selected by those cases (auryn_cases.txt lists the cases the "
                   "recording measured: the plugin runs the others too).")
@click.option("--own-changes", "own_changes", is_flag=True, default=False,
              help="With --base/--head or --merge-base, and coverage recorded at another commit than the "
                   "base (the base branch moved on while it was being recorded): the change is base..head "
                   "only. Every test the changes between the coverage's commit and the base select runs "
                   "too, but their lockfiles and workflows never ask for every test. Coverage newer than "
                   "the base (see --coverage-ancestor) also runs the tests that ran the files the change "
                   "touches, and every test when it touches code no recorded test runs. "
                   "With no commit known for the coverage, every test runs (the lag is unknown). "
                   "Default: the change counts from the coverage's commit, the base's changes with it.")
@click.option("--coverage-ancestor", "coverage_ancestor", is_flag=True, default=False,
              help="With --own-changes: the caller checked that the coverage's commit is an ancestor of the "
                   "base (a shallow clone can't tell). Without it, and with no history to show it, the "
                   "coverage counts as newer than the code under test: every test of the files the change "
                   "touches runs, and every test when it touches code no recorded test runs.")
@_project_option
@_conn_options
def tests_for(base, head, staged, path, graph_name, as_json, fail_on_uncovered, merge_base, test_list,
              test_list_format, with_known, pytest_plugin, own_changes, coverage_ancestor, project, host, port,
              username, password, ssl) -> None:
    """The tests a change needs, from the COVERS edges `auryn coverage ingest` recorded and the call
    graph. Prints one test id per line (feed it to the test runner), or everything with --json.

    When the change needs every test (a build file changed), nothing is printed and the exit code
    is 3 -- run the whole suite. With --json, `run_all` says so. Exit 2: see --fail-on-uncovered."""
    import json as _json
    import subprocess

    from auryn.core import impact as impact_mod
    from auryn.core import test_impact

    if with_known and not as_json:
        raise click.UsageError("--known adds to --json's output: give --json too")
    try:
        root, graph, project = _repo_graph(path, graph_name, host, port, username, password, ssl, project)
        if merge_base:
            if base:
                raise click.UsageError("give --base or --merge-base, not both")
            base = subprocess.run(["git", "-C", str(root), "merge-base", merge_base, head or "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        # The coverage describes the code at the commit it was recorded at. When that isn't the
        # change's base (a push still being recorded, a branch rebased onto newer commits), the
        # change since base misses what changed between the two: diff from the coverage's commit.
        covered_at = test_impact.coverage_commit(graph, project)
        missing = missing_entry = None
        lag_from = None  # --own-changes: the coverage's commit, when it isn't the base
        if own_changes and merge_base and not head:  # --merge-base diffs to HEAD
            head = "HEAD"
        if own_changes and not (base and head):
            raise click.UsageError("--own-changes needs --base and --head (or --merge-base)")
        if own_changes and not covered_at:
            # no commit known for the coverage (a recording on uncommitted changes): the base may have
            # moved on since it, by any number of tests that can reach this change. Not "no lag".
            missing = ("the coverage's commit is unknown, so how far the base moved on since the recording "
                       "is too (--own-changes)")
            missing_entry = "(the coverage's commit unknown)"
            click.echo(f"# {missing}: every test runs", err=True)
        elif covered_at and covered_at != _commit(root, base or "HEAD"):
            if own_changes and _commit(root, covered_at):
                click.echo(f"# the coverage is of {covered_at[:12]}: the change is {base[:12]}..{head}, with the "
                           f"tests the changes between {covered_at[:12]} and {base[:12]} select", err=True)
                lag_from = covered_at
            elif _commit(root, covered_at):
                click.echo(f"# the coverage is of {covered_at[:12]}: diffing from there, not from "
                           f"{base or 'HEAD'}", err=True)
                base = covered_at
            else:
                missing = (f"the coverage is of commit {covered_at[:12]}, which this clone doesn't have "
                           f"(fetch it to select tests)")
                missing_entry = f"(coverage commit {covered_at[:12]} not in this clone)"
        diff = impact_mod.git_diff(str(root), base, head, staged=staged)
        # documentation alone: no test, whatever the coverage is of
        touched = impact_mod.git_changed_paths(str(root), base, head, staged=staged)
        docs_only = test_impact.only_docs(touched)
        if docs_only:
            click.echo("# only documentation changed: no test needed but those the project names", err=True)
            missing = missing_entry = lag_from = None
    except subprocess.CalledProcessError as e:
        reason = ((e.stderr or "").strip().splitlines() or [str(e)])[0]
        raise click.ClickException(f"couldn't compute git diff: {reason}") from e
    def _close_batch(proc):
        try:
            proc.stdin.close()
        except OSError:  # (it exited already)
            pass
        proc.stdout.close()
        proc.wait()

    def read(rev):
        """A path -> text reader of one side of the diff. Each file is read once (selection reads a
        file per function in it), and a commit's files come from one `git cat-file --batch`."""
        texts: dict[str, str | None] = {}
        batch: list[subprocess.Popen] = []
        gitlinks: list[set[str]] = []

        def submodules() -> set[str]:
            """The submodule paths at `rev`. Their tree entries name a commit of another repository:
            asked for it, `cat-file` would fetch it from this one's remote in a partial clone (a
            `--filter=blob:none` CI checkout), which fails and ends the batch."""
            if not gitlinks:
                gitlinks.append(set())
                listing = subprocess.run(["git", "-C", str(root), *(["ls-tree", "-r", "-z", rev] if rev
                                                                     else ["ls-files", "-s", "-z"])],  # the index
                                         capture_output=True)  # raw bytes: names need not be UTF-8
                for entry in listing.stdout.split(b"\0"):
                    meta, _, name = entry.partition(b"\t")
                    if meta.startswith(b"160000 "):
                        gitlinks[0].add(os.fsdecode(name))
            return gitlinks[0]

        def at(path):
            if path in texts:
                return texts[path]
            if rev is None:  # the working tree: never a file outside it, by a link either
                text = test_impact._read(str(root), path) if (root / path).is_file() else None
            elif path.rstrip("/") in submodules():  # a commit of another repository: no text
                text = None
            elif not test_impact._in_repo(path):  # a path outside the repository: git would refuse it
                text = None
            elif "\n" in path or "\r" in path:  # the batch takes one name per line: ask for this one alone
                blob = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{rev}:{path}"], capture_output=True)
                text = blob.stdout.decode("utf-8", errors="replace") if blob.returncode == 0 else None
            else:
                if not batch:
                    batch.append(subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE))
                    weakref.finalize(at, _close_batch, batch[0])  # ends with the reader
                proc = batch[0]
                try:
                    proc.stdin.write(f"{rev}:{path}\n".encode("utf-8", "surrogateescape"))  # a name git gave raw
                    proc.stdin.flush()
                    header = proc.stdout.readline().split()
                except OSError:  # it exited (a name it refused): no answer
                    header = []
                if len(header) == 3:  # "<sha> <type> <size>", else "<object> missing"
                    data = proc.stdout.read(int(header[2]))
                    proc.stdout.read(1)  # the newline after the object
                    text = data.decode("utf-8", errors="replace") if header[1] == b"blob" else None
                else:
                    text = None
                    if not header:  # it exited on that name: the next read starts another
                        _close_batch(batch.pop())
            texts[path] = text
            return text

        def files() -> list[str]:
            """Every file of this side (a compiled source's users may be anywhere)."""
            out = subprocess.run(["git", "-C", str(root), *(["ls-tree", "-r", "-z", "--name-only", rev] if rev
                                                             else ["ls-files", "-z"])],  # the index
                                 capture_output=True, check=True).stdout
            return [os.fsdecode(f) for f in out.split(b"\0") if f]

        if rev is not None:
            at.files = files
        return at

    # The diff's two sides, as git_diff takes them: base..head, base or HEAD vs the index (`:path`,
    # rev "") when staged, else vs the working tree (None).
    old_rev = base or "HEAD"
    new_rev = head if (base and head) else ("" if staged else None)
    listed = None
    for one in test_list:
        with click.open_file(one) as fh:  # '-': stdin
            listing = fh.read()
        ids = test_impact.read_test_list(listing, str(root), test_list_format)
        if not ids:
            raise click.ClickException(f"--test-list {one} names no tests (format {test_list_format})")
        listed = (listed or []) + ids
    doc_files: set[str] = set()  # files where a docstring or a comment changed
    changed = test_impact.code_changes(diff, read(old_rev), read(new_rev), docs=doc_files) if not missing else {}
    # the new side's files: head's, through git, when it's a commit -- not whatever is checked out
    # (the index's, with --staged: a staged lockfile bump must be read from there)
    # a runner's `always` tests join every selection, its `docs` tests one that changes a docstring
    # or a comment, its `tests` files run themselves: read from the side selected (head's commit,
    # the index with --staged), like the code; a malformed rule is an error, never dropped -- but a
    # full run needs none of it, so a bad file can't block that (raised once the selection says so)
    from auryn.core import test_collect
    always: list[str] = []
    docs: list[str] = []
    test_files: list[str] = []
    new_paths: list[str] = []
    config_error: Exception | None = None
    if not missing:
        config_path = ".auryn/tests.toml"  # a git path: '/' on every platform
        try:  # any failure -- unreadable, not UTF-8, the wrong shape ([runner], runner = 1) -- is deferred
            # its own bytes, strictly UTF-8: the source reader replaces bad bytes, which in a pattern
            # would quietly match nothing (head's commit, or the index: new_rev "" -> ":path")
            if new_rev is None:
                cfg = root / test_collect.CONFIG
                config = cfg.read_bytes().decode("utf-8") if cfg.is_file() else None
            else:
                blob = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{new_rev}:{config_path}"],
                                      capture_output=True)
                config = blob.stdout.decode("utf-8") if blob.returncode == 0 else None
            always = test_collect.always_patterns(config) if config else []
            docs = test_collect.runner_patterns(config, "docs") if config else []
            test_files = test_collect.runner_patterns(config, "tests") if config else []
        except Exception as e:  # noqa: BLE001 -- reported below, unless the run is a full one
            always, docs, test_files = [], [], []
            config_error = e
    if test_files and config_error is None:  # the files the change leaves in place (renamed or moved in too)
        try:
            new_paths = impact_mod.git_new_paths(str(root), base, head, staged=staged)
        except subprocess.CalledProcessError as e:
            raise click.ClickException(f"couldn't list the changed files: {(e.stderr or b'')!s}") from e
    declared, _ = test_impact.declared_test_files(new_paths, test_files, listed)
    # by parameter case only where the cases no recording measured will run too: named by the
    # runner's list, or kept by the selection plugin (auryn_cases.txt); else whole, as before
    by_case = bool(pytest_plugin) or any(i.split("::", 1)[0].endswith(".py") for i in listed or ())
    # --own-changes, the coverage of another commit: code removed since then selects the tests that ran
    # it only from the change's own files (what the base removed was tested there)
    gone_in = _changed_files(root, old_rev, new_rev) if lag_from and not missing else None
    sel = test_impact.select_tests(graph, changed, source_root=read(new_rev) if new_rev is not None else str(root),
                                   test_list=listed, project=project, old_root=read(old_rev),
                                   declared_tests=declared, test_patterns=test_files, cases=by_case,
                                   repo=str(root), sides=impact_mod.DiffSides(diff, base, head, staged),
                                   gone_in=gone_in)
    # a CI pipeline's definition whose change has no hunk the selection reads (its mode, a rename,
    # comments only): every test still runs (test_impact._CI_PIPELINE). Commit to commit, git's own
    # NUL-separated listing (a quoted name, `diff.noprefix`); else the diff's headers.
    ci_paths = (_changed_files(root, old_rev, new_rev) if old_rev and new_rev and not missing
                else test_impact.diff_paths(diff))
    gitlinks = _submodules(root, new_rev) if any(test_impact.is_ci_workflow(p) for p in ci_paths) else frozenset()
    for p in sorted(ci_paths):
        if test_impact.is_ci_workflow(p) and p not in gitlinks and p not in sel.run_all:
            sel.run_all.append(p)
    at_new = read(new_rev)
    selected = [t for t in sel.tests if (f := t.split("::", 1)[0]) not in touched or at_new(f) is not None]
    if docs_only:  # (those a runner's `always` or `tests` patterns name join below)
        named = test_impact.declared_test_files(new_paths if test_files else [], test_files)[0]
        sel = test_impact.Selection(tests={t: why for t, why in sel.tests.items() if t.split("::", 1)[0] in named},
                                    removed_tests=sel.removed_tests)
    lag_kept = None
    lag_unsafe = lag_entry = None  # --own-changes: why the lag needs every test, and its run_all entry
    if lag_from and not missing and not sel.run_all:
        # Every test the changes between the coverage's commit and the base select runs: from the
        # first function it enters that they changed, its run may reach this change by any route (a
        # dispatch table, a getattr) that no CALLS edge and no name shows (test_impact_lag). Only
        # their lockfiles and workflows no longer ask for every test.
        behind = coverage_ancestor or _is_ancestor(root, lag_from, old_rev)
        lag_kept, lag_all, lag_cases, lag_code_changed, synced_to_head, lag_uncovered = _lagging_tests(
            root, graph, project, lag_from, old_rev, new_rev, read, listed, test_files, by_case)
        # (what the base's changes select: not a test taken whatever changed, one that failed last run)
        lag_own = {rid for rid, whys in lag_kept.items() if any(w not in test_impact.UNCONDITIONAL for w in whys)}
        reach = ("since the coverage's commit" if behind else
                 "between the base and the coverage's commit, which is newer")
        for rid, whys in lag_kept.items():
            sel.add([rid], f"{whys[0]} ({reach})")
        for rid, cases in lag_cases.items():  # (its cases the recording measured: the plugin keeps the others)
            sel.measured_cases.setdefault(rid, cases)
        sel.run_all += [f"{e} ({reach})" for e in lag_all]
        if not behind:
            # the coverage newer than the base (not an ancestor of it: a re-run of an old merge, a
            # branch checked out from before it): what only the older code ran is in no graph. Every
            # test whose recording ran code of a file the change touches; with code no recorded test
            # runs, or a graph not known to hold the head (it may lack the older code's functions), every test.
            from auryn.core import test_impact_lag
            spans = test_impact.callable_spans(graph, project)
            go_dirs = {posixpath.dirname(p) or "." for p in spans if p.endswith(".go")}  # (a Go id names its package's folder)
            for rid in sorted(test_impact_lag.runners_covering_files(
                    graph, spans, _changed_files(root, old_rev, new_rev), test_impact.module_nodes(graph, project))):
                if _listed_or_unspoken(rid, listed, go_dirs):
                    sel.add([rid], f"ran code of a file the change touches (the coverage's commit {lag_from[:12]} "
                                   "is newer than the base)")
            # (code the base has that no recorded test runs, `lag_uncovered`: what main removed since,
            # which the base's tests may still run -- a constant the change edits may be read there)
            if sel.uncovered or lag_uncovered or not synced_to_head:
                lag_entry = "(main's coverage is newer than the code under test)"
                lag_unsafe = (f"main's coverage is newer than the code under test (it is of {lag_from[:12]}, which "
                              f"{old_rev[:12]} doesn't have), and "
                              + ("the change touches code no recorded test runs" if sel.uncovered else
                                 "the code under test has code no recorded test runs" if lag_uncovered else
                                 "the graph isn't known to hold the code under test"))
        elif sel.uncovered and not lag_own and lag_code_changed:
            lag_entry = "(the base's code changed since the coverage's commit)"
            lag_unsafe = (f"the coverage is of {lag_from[:12]}, the base's code changed since, and the change "
                          "touches code no recorded test runs: what makes a test run it may be among those "
                          "changes, which select no test")
        if lag_unsafe:
            click.echo(f"# {lag_unsafe}: every test runs", err=True)
            sel.run_all.append(lag_entry)
    if sel.stale_files:
        more = f" and {len(sel.stale_files) - 3} more" if len(sel.stale_files) > 3 else ""
        click.echo(_plain(f"# the graph isn't synced to {', '.join(sel.stale_files[:3])}{more}, nor is it known which version "
                          "it holds: all its code counts as changed (`auryn sync` first selects fewer)"), err=True)
    # the whole suite only for paths that aren't the project's code (a lockfile, a workflow): the
    # selection is still completed as if they hadn't changed, for a recording that keeps the coverage
    # of the tests it doesn't select (`run_all_code`, the GitHub Action's `full-recording: code`)
    full_run = list(sel.run_all)
    run_all_code = _run_all_code(graph, project, full_run, _submodules(root, new_rev) if full_run else frozenset())
    if full_run and (run_all_code or config_error is not None):
        always, docs, test_files = [], [], []
        if not run_all_code:  # its test config unreadable: no complete selection to keep coverage by
            run_all_code = [f"({config_path} couldn't be read)"]
    elif config_error is not None:
        why = str(config_error)
        if "tests.toml" not in why:  # name the file: a decode or shape error doesn't
            why = f"{config_path}: {why}"
        raise click.ClickException(why) from config_error
    if full_run and not run_all_code:
        sel.run_all = []
    test_impact.add_always(graph, sel, always, listed, project, also=selected)
    if test_files:
        test_impact.add_test_files(graph, sel, new_paths, test_files, project, listed)
    if doc_files:
        test_impact.add_always(graph, sel, docs, listed, project, reason="documentation changed")
    if not sel.run_all:  # a test the change deleted: the runner would refuse its id
        test_impact.drop_deleted_tests(sel, changed, read(new_rev) if new_rev is not None else str(root),
                                       known=lambda: [r for tids in test_impact._marked(graph, project) for r in tids])
        # whatever rule selected it: no test the new side no longer has (#1361's "not found")
        test_impact.drop_removed_tests(sel, read(new_rev) if new_rev is not None else str(root))
    sel.run_all = list(full_run)
    test_impact.fold_cases(sel)
    # a CI pipeline's definition (not a submodule there: a dependency's new commit, its own cause)
    ci_workflow = [e for e in sel.run_all if test_impact.is_ci_workflow(e)
                   and e not in (_submodules(root, new_rev) if new_rev is not None else frozenset())]
    run_all_reason = (missing or lag_unsafe or (f"{', '.join(sel.run_all)} changed" if sel.run_all else None))
    if run_all_reason and ci_workflow and not missing:
        run_all_reason += " (a CI workflow: it can change the environment the tests run in)"
    if missing:
        sel.run_all.append(missing_entry)
    for rid, fns in sorted(sel.removed_tests.items()):
        click.echo(f"# removed test {rid} (ran {len(fns)} functions)", err=True)
    never = sorted(r for r, why in sel.tests.items() if test_impact.NEVER_LISTED in why)
    if never and not sel.run_all:
        click.echo(f"# {len(never)} selected tests are in no runner's list, so never recorded: they run on "
                   f"every change (e.g. {never[0]})", err=True)
    if sel.not_listed:
        click.echo(f"# {len(sel.not_listed)} selected ids are not in the runner's list, left out "
                   f"(e.g. {sel.not_listed[0]})", err=True)
    if listed is not None and sel.unlisted_tests:
        click.echo(f"# {len(sel.unlisted_tests)} listed tests have no function in the graph "
                   f"(e.g. {sel.unlisted_tests[0]}): they run when their file changes", err=True)
    if pytest_plugin:
        _write_pytest_plugin(pytest_plugin, [] if sel.run_all else sorted(sel.tests),
                             [] if sel.run_all else sorted(c for ids in sel.measured_cases.values() for c in ids))
    if as_json:
        # every runner id the graph knows as a test: what `tests` is a part of
        rows, units, failing = [], {}, set()
        for tid, ids, secs, kept, failed, fids in graph.ro_query(
                "MATCH (t:Entity) WHERE t.is_test = true "
                "RETURN t.id, t.test_ids, t.test_secs, t._cases, t.last_failed, t._failed_ids").result_set:
            if test_impact.in_project(tid, project):
                rows.append((ids, secs))
                if failed:  # by id: a sibling class of an inherited test that failed passed
                    failing.update(test_impact.failing_ids(ids, fids))
                for rid in ids or ():  # what the runner runs of it: its measured cases, when selected by case
                    units[rid] = ([f"{rid}[{c}]" for c in kept] if by_case and kept and len(ids) == 1 else [rid])
        known = sum(len(u) for u in units.values())
        if sel.run_all:
            selected = known
        else:
            # a test the graph doesn't know yet (new, or never recorded) is one more of the suite's:
            # counted in both, so the selection is never more tests than the suite has
            picked = _selected_units(sel.tests, units)
            selected = len(picked)
            known += len(picked - {u for us in units.values() for u in us})
        doc = {"tests": sel.tests, "run_all": sel.run_all, "uncovered": sel.uncovered,
               "known_tests": known, "selected_tests": selected,
               "time": _selection_time(rows, sel, listed),
               "durations": _selection_durations(rows, sel, listed),
               "run_all_reason": run_all_reason,
               # the entries of run_all that are a CI pipeline's definition (`ci_workflow`): every
               # test runs, as the environment they run in may have changed
               "ci_workflow": ci_workflow,
               "run_all_code": run_all_code + [e for e in sel.run_all if e not in full_run],
               "run_all_rest": _run_all_rest(rows, sel, listed, units, run_all_code
                                             + [e for e in sel.run_all if e not in full_run]),
               "diffed_from": _commit(root, old_rev) if old_rev else None,
               # the commit the coverage was recorded at; null: unknown
               "coverage_commit": covered_at,
               # --own-changes, the coverage of another commit: it, and how many tests the changes
               # between it and the base selected (all kept: left_out is always 0)
               "coverage_commit_lag": ({"from": lag_from, "kept": len(lag_kept), "left_out": 0}
                                       if lag_kept is not None else None),
               "changed": sel.changed, "unlisted_tests": sel.unlisted_tests,
               "removed_tests": sel.removed_tests, "not_listed": sel.not_listed,
               # test classes no runner of the last whole recording listed: selected on every change
               "unrecorded_tests": test_impact.never_listed_tests(graph, project)}
        if with_known:  # the runner ids (not their cases), and the whole graph's size
            doc.update(known_ids=sorted(units), failing_ids=sorted(failing),
                       graph_nodes=graph.ro_query("MATCH (n) RETURN count(n)").result_set[0][0],
                       graph_edges=graph.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0])
        click.echo(_json.dumps(doc, indent=2))
    else:
        ids = sorted(sel.tests)
        if sel.run_all:  # never a list: empty reads as "no test needed", one runner's as the whole suite
            click.echo(f"# run every test: {run_all_reason} (exit 3)", err=True)
            raise SystemExit(3)
        from auryn.core.source_filter import is_storable_path

        for rid in ids:  # a name that isn't UTF-8 (lone surrogates) as its own bytes, for the runner to open
            click.echo(rid if is_storable_path(rid) else rid.encode("utf-8", "surrogateescape"))
        for fid in sel.uncovered:
            click.echo(f"# no test runs {fid}", err=True)
    if fail_on_uncovered and sel.uncovered:
        raise SystemExit(2)


def _run_all_rest(rows, sel, listed, units: dict[str, list[str]], code: list[str]) -> dict | None:
    """`tests-for --json`'s "run_all_rest": when every file needing the whole suite is no code
    (`run_all_code` empty), the selection without them -- `selected_tests` counted as `known_tests`
    is (each parameter case), the suite's `known_tests` with the new tests it selects, and its `time`
    -- for a recording that keeps the other tests' coverage. None otherwise."""
    if not sel.run_all or code:
        return None
    import dataclasses

    rest = dataclasses.replace(sel, run_all=[])
    picked = _selected_units(rest.tests, units)
    known = sum(len(u) for u in units.values()) + len(picked - {u for us in units.values() for u in us})
    return {"selected_tests": len(picked), "known_tests": known, "time": _selection_time(rows, rest, listed)}


# files that change how a suite is run, built or deployed, not what a test's functions do: CI and
# deployment configuration, lockfiles and requirements, plugin manifests. Not a package manifest
# (pyproject.toml, package.json): its entry points, scripts and settings can change what runs
_ENV_FOLDERS = (".github/", ".gitlab/", ".circleci/", ".buildkite/", ".claude-plugin/")
_ENV_NAMES = re.compile(
    r"^(\.gitlab-ci\.ya?ml|Jenkinsfile|azure-pipelines\.ya?ml|\.travis\.ya?ml|bitbucket-pipelines\.yml"
    r"|\.?codecov\.ya?ml|\.pre-commit-config\.yaml|railway\.(json|toml)|vercel\.json|netlify\.toml|fly\.toml"
    r"|Procfile|marketplace\.json|plugin\.json|go\.sum)$")


_MANIFESTS = ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "Gemfile", "composer.json", "setup.py",
              "setup.cfg")


def _environment_only(path: str, submodules: frozenset[str] = frozenset()) -> bool:
    """A path whose change alters how the suite runs (CI, deployment, dependencies), not which of the
    project's functions a test runs. Never a package manifest, wherever it is, nor a submodule (its
    code is outside the graph)."""
    from auryn.core import test_impact

    name = path.rpartition("/")[2]
    if name in _MANIFESTS or path in submodules:
        return False
    return (any(path.startswith(f) or f"/{f}" in path for f in _ENV_FOLDERS) or bool(_ENV_NAMES.match(name))
            or test_impact.is_ci_workflow(path)
            or bool(test_impact._DEPENDENCY_NAME.search(name)) or name in ("yarn.lock", "package-lock.json",
                                                                            "pnpm-lock.yaml"))


def _submodules(root, rev) -> frozenset[str]:
    """The submodule paths at `rev` (the index's when it is "" or None)."""
    import subprocess

    cmd = ["ls-tree", "-r", "-z", rev] if rev else ["ls-files", "-s", "-z"]
    p = subprocess.run(["git", "-C", str(root), *cmd], capture_output=True)
    out = set()
    for entry in p.stdout.decode("utf-8", "surrogateescape").split("\0"):
        meta, _, path = entry.partition("\t")
        if meta.startswith("160000"):
            out.add(path)
    return frozenset(out)


def _dependency_file(path: str) -> bool:
    """A dependency declaration or lockfile (`pyproject.toml`, `package.json`, `uv.lock`,
    `requirements.txt`...)."""
    from auryn.core import test_impact

    name = path.rpartition("/")[2]
    return (name in ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "go.sum", "Gemfile", "composer.json",
                     "yarn.lock", "package-lock.json", "pnpm-lock.yaml")
            or bool(test_impact._DEPENDENCY_NAME.search(name)))


def _run_all_code(graph, project, run_all: list[str], submodules: frozenset[str] = frozenset()) -> list[str]:
    """`tests-for --json`'s "run_all_code": the entries of `run_all` that may change which functions a
    test runs, and so its recorded coverage -- all but the files that only change how the suite runs
    (`_environment_only`: a workflow, a lockfile, a manifest) and aren't code the graph holds. An
    entry with a reason (`path (its code runs once per process)`) or no file (the coverage's commit
    missing) counts as code; so does any other file (a data or configuration file the code may
    read). A recording can keep the coverage of the tests the others don't otherwise select (the
    GitHub Action's `full-recording: code`)."""
    from auryn.core import test_impact

    if not run_all:
        return []
    modules = test_impact.module_nodes(graph, project)
    code = [e for e in run_all
            if e.startswith("(") or " (" in e or e in modules or not _environment_only(e, submodules)]
    deps = [e for e in run_all if e not in code and _dependency_file(e)]
    if deps and any(test_impact.in_project(i, project) for (i,) in graph.ro_query(
            "MATCH (n:Entity) WHERE n._order_dependent = true OR n._order_scope IS NOT NULL RETURN n.id").result_set):  # (every one: a shared
        # graph's other projects may have many)
        # dependencies, and code that runs once per process or is shared setup: its coverage names
        # only the first test to reach it, whatever a dependency changes in it (a manifest or a requirements file may
        # serve the whole repository, not only its folder)
        code += deps
    return [e for e in run_all if e in code]


def _changed_files(root, a, b) -> set[str]:
    """Every path a..b changes, on either side: deleted and renamed files too."""
    import subprocess

    p = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "--no-renames", "-z", a, b], capture_output=True)
    if p.returncode != 0:
        raise click.ClickException(f"couldn't list the files changed in {a}..{b}")
    # (a name git leaves raw, not UTF-8: as git_diff reads it)
    return {f for f in p.stdout.decode("utf-8", "surrogateescape").split("\0") if f}


def _is_ancestor(root, a, b) -> bool:
    """Whether commit `a` is `b` or an ancestor of it, as far as this clone's history shows. A
    shallow clone may lack the history between them: False then, never a guess."""
    import subprocess

    if _commit(root, a) == _commit(root, b):
        return True
    if _git(root, "rev-parse", "--is-shallow-repository") != "false":
        return False
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", a, b], capture_output=True,
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}).returncode == 0


def _listed_or_unspoken(rid: str, listed: list[str] | None, go_dirs: frozenset[str] | set[str] = frozenset()) -> bool:
    """Whether the runner takes `rid`: no list given, the list has it (or its test, of a case; or
    cases of it, when it is a whole test), or the list names no test in its language (another
    runner's). A Go id names its package's folder (`go_dirs`), whatever that folder's name ends in."""
    from auryn.core import test_impact

    if listed is None:
        return True
    bare = test_impact._PARAMS.sub("", rid)
    if any(i == rid or test_impact._PARAMS.sub("", i) == bare for i in listed):
        return True

    def lang(i: str) -> str:
        where = i.split("::", 1)[0]
        return ".go" if where in go_dirs else test_impact._lang(posixpath.splitext(where)[1])  # (`.ts` speaks for `.tsx`)
    mine = lang(rid)
    # (no suffix, not Go: a custom runner's id, which no list is known to speak for)
    return not mine or not any(lang(i) == mine for i in listed)


def _lagging_tests(root, graph, project, lag_from, old_rev, new_rev, read, listed, test_files, by_case):
    """`tests-for --own-changes`: what the changes between the coverage's commit and the base select
    (test_impact_lag): their tests (with their reasons), their whole-suite causes that are code (not a
    lockfile or a workflow), the tests' measured cases, whether they change any code, whether the
    graph is known to hold the head, and the code they touch that no recorded test runs."""
    from auryn.core import impact as impact_mod
    from auryn.core import test_impact

    lag_diff = impact_mod.git_diff(str(root), lag_from, old_rev)
    read_lag, read_base = read(lag_from), read(old_rev)
    lag_changed = test_impact.code_changes(lag_diff, read_lag, read_base)
    # a test file the base added that a runner's `tests` pattern declares (`tests/new.tcl`): a test,
    # coverage or not, as for the change's own (see tests_for)
    lag_new = impact_mod.git_new_paths(str(root), lag_from, old_rev) if test_files else []
    lag_declared, _ = test_impact.declared_test_files(lag_new, test_files, listed)
    lag_sel = test_impact.select_tests(graph, lag_changed, source_root=read_base, test_list=listed, project=project,
                                       old_root=read_lag, declared_tests=lag_declared, test_patterns=test_files,
                                       cases=by_case, repo=str(root),
                                       sides=impact_mod.DiffSides(lag_diff, lag_from, old_rev, False),
                                       gone_in=set())  # (what the base removed: no test of it runs there)
    if test_files:
        test_impact.add_test_files(graph, lag_sel, lag_new, test_files, project, listed)
    # the graph holds the head only when it is known to be synced to it (`ingest repo`; a directory's
    # ingest records no commit: unknown, so not)
    # (one language's Project unstamped -- its sync failed, a `forget` -- isn't known to hold it either)
    recorded = {sha for pid, sha in graph.ro_query("MATCH (p:Project) RETURN p.id, p.commit_sha").result_set
                if test_impact.in_project(pid, project)}
    head_sha = _commit(root, new_rev) if new_rev else None
    synced_to_head = bool(head_sha) and recorded == {head_sha}
    # what of their run_all may change what a test runs (`run_all_code`: code, a data file the code
    # reads, a dependency file where coverage is order dependent), not a workflow or a lockfile alone
    lag_code = _run_all_code(graph, project, list(lag_sel.run_all),
                             _submodules(root, old_rev) if lag_sel.run_all else frozenset())
    kept = {rid: list(why) for rid, why in lag_sel.tests.items()}
    bases = {test_impact._PARAMS.sub("", r) for r in kept}  # (cases are kept by their test's bare id)
    cases = {rid: c for rid, c in lag_sel.measured_cases.items() if rid in kept or rid in bases}
    code_changed = bool(lag_sel.changed) or bool(lag_code) or bool(lag_sel.uncovered)
    return kept, lag_code, cases, code_changed, synced_to_head, list(lag_sel.uncovered)


def _selected_units(selected, units: dict[str, list[str]]) -> set[str]:
    """`tests-for --json`'s "selected_tests": what the selection runs, counted as `known_tests` is
    -- a test by its cases when selected by case, a file, class or folder by the known tests in
    it -- each once. A case of a test counted whole counts as that test; an id the graph doesn't
    know (a case no recording measured, a new test) counts as itself, and `known_tests` adds it."""
    from auryn.core import test_impact

    out: set[str] = set()
    for rid in selected:
        if rid in units:
            out.update(units[rid])
        elif test_impact._PARAMS.sub("", rid) in units:  # a case: of a test counted whole, the test
            whole = test_impact._PARAMS.sub("", rid)
            out.add(whole if units[whole] == [whole] else rid)
        else:
            inside = [u for b, us in units.items() if b.startswith((rid + "::", rid + "/")) for u in us]
            out.update(inside or [rid])
    return out


def _write_pytest_plugin(dest: str, ids: list[str], cases: list[str] = ()) -> None:
    """`tests-for --pytest-plugin DIR`: the selection plugin, the ids, their Python test files and the
    measured cases of the tests selected by case (`Selection.measured_cases`), in DIR. A name that
    isn't UTF-8 is written as its own bytes, as the ids are printed."""
    import shutil

    from auryn.core import auryn_select

    try:
        os.makedirs(dest, exist_ok=True)
        shutil.copyfile(auryn_select.__file__, os.path.join(dest, "auryn_select.py"))
        for name, lines in ((auryn_select.TESTS_FILE, ids), (auryn_select.TEST_FILES_FILE, auryn_select.selected_files(ids)),
                            (auryn_select.CASES_FILE, list(cases))):
            with open(os.path.join(dest, name), "w", encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
                fh.writelines(f"{line}\n" for line in lines)
    except OSError as e:
        raise click.ClickException(f"--pytest-plugin: can't write to {dest}: {e}") from e


def _selection_durations(rows, sel, listed: list[str] | None = None) -> dict[str, float]:
    """`tests-for --json`'s "durations": {runner id: seconds} of the tests this run will run, as the
    last recording measured them -- the selected ones, or on a full run every timed test (only the
    runner's own, with `listed`) -- for a CI job to split them across machines by time. An id is a
    whole test's, without a parameter case, its time every case of it: a test only some of whose
    cases are selected gets its whole time (more than its cases take). A test never timed is absent."""
    from auryn.core import test_impact

    secs: dict[str, float] = {}
    for ids, s in rows:
        secs.update(test_impact.test_seconds(ids, s))
    if listed is not None:
        runnable = {test_impact._PARAMS.sub("", rid) for rid in listed}
        secs = {rid: v for rid, v in secs.items() if rid in runnable}
    if sel.run_all:
        return dict(sorted(secs.items()))
    chosen = {test_impact._PARAMS.sub("", rid) for rid in sel.tests}
    # a Python file selected as a whole (its tests' ids unclear) runs every test of it: their
    # times summed under the file, and not also each on its own -- unless the file is a test of its
    # own with its own time (a command runner's script), kept as recorded
    files = {rid for rid in chosen if rid.endswith(".py") and "::" not in rid and rid not in secs}
    out = {rid: v for rid, v in sorted(secs.items()) if rid in chosen and rid.split("::", 1)[0] not in files}
    for f in sorted(files):
        timed = [v for rid, v in secs.items() if rid.split("::", 1)[0] == f and rid != f]
        if timed:
            out[f] = sum(timed)
    return dict(sorted(out.items()))


def _selection_time(rows, sel, listed: list[str] | None = None) -> dict | None:
    """`tests-for --json`'s "time": the seconds the last recording measured, for the known tests
    that have a time (`timed_tests`, `all_s`) and the selected ones among them (`selected_timed`,
    `selected_s`; all of them on a full run). None when no test has a time.

    A time is a whole test's, every parameter case of it. A test only some of whose cases are
    selected is left out of both sums: its cases' share is unknown, and counting it either way
    could make the time saved (`all_s - selected_s`) look larger than it is. With the runner's own
    list (`listed`, `--test-list`), only its tests count: a test removed since the recording would
    count as time saved."""
    from auryn.core import test_impact

    secs: dict[str, float] = {}
    for ids, s in rows:
        secs.update(test_impact.test_seconds(ids, s))
    if listed is not None:
        runnable = {test_impact._PARAMS.sub("", rid) for rid in listed}
        secs = {rid: v for rid, v in secs.items() if rid in runnable}
    chosen: dict[str, float] = {}
    if sel.run_all:
        chosen = dict(secs)
    else:
        def cases(ids):  # bare id -> its parameter cases among `ids`
            out: dict[str, set[str]] = {}
            for rid in ids:
                if test_impact._PARAMS.sub("", rid) != rid:
                    out.setdefault(test_impact._PARAMS.sub("", rid), set()).add(rid)
            return out
        picked, known_cases = cases(sel.tests), cases(listed or ())
        for rid, s in list(secs.items()):
            # the test itself, every case the runner lists of it, or its Python file as a whole
            where = rid.split("::", 1)[0]
            if (rid in sel.tests or (rid in picked and picked[rid] == known_cases.get(rid))
                    or (where != rid and where.endswith(".py") and where in sel.tests)):
                chosen[rid] = s
            elif rid in picked:  # some of its cases only
                del secs[rid]
    if not secs:
        return None
    return {"timed_tests": len(secs), "all_s": round(sum(secs.values()), 3),
            "selected_timed": len(chosen), "selected_s": round(sum(chosen.values()), 3)}


def _seconds(text: str) -> int:
    m = __import__("re").fullmatch(r"(\d+)([smhd]?)", text.strip())
    if not m:
        raise click.BadParameter(f"{text!r}: a number of seconds, or with s/m/h/d (7d, 12h)")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


@cli.group("graph")
def graph_group() -> None:
    """Whole graphs on the backend: copy one for a branch or pull request, expire it, delete it."""


@graph_group.command("copy")
@click.argument("source")
@click.argument("target")
@click.option("--expire", "expire", default=None, help="Delete the copy after this long unless refreshed (7d, 12h, seconds).")
@click.option("--replace", is_flag=True, default=False, help="Replace TARGET if it exists.")
@_conn_options
def graph_copy(source, target, expire, replace, host, port, username, password, ssl) -> None:
    """Copy graph SOURCE to TARGET (GRAPH.COPY: atomic, a consistent snapshot), recording on the copy
    where it came from and at which commit (`auryn graph info`). Then move the copy to the branch's
    commit with `auryn sync` (delta sync)."""
    import uuid

    if source == target:  # --replace would delete the very graph it copies
        raise click.ClickException("SOURCE and TARGET are the same graph")
    ttl = _seconds(expire) if expire else None  # a bad --expire fails here, before anything is copied
    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    names = client.list_graphs()
    if source not in names:
        raise click.ClickException(f"no graph {source!r}")
    if target in names and not replace:
        raise click.ClickException(f"graph {target!r} exists (--replace to overwrite it)")
    # Copy beside TARGET and rename it into place once whole (copied and stamped): a failure leaves
    # TARGET as it was -- an existing one never deleted with nothing in its place, a new one never
    # half-made (no provenance, no expiry) for a retry to trip over.
    dest = f"{target}.auryn-copy-{uuid.uuid4().hex[:8]}"
    try:
        client.connection.execute_command("GRAPH.COPY", source, dest)
        g = client.select_graph(dest)
        rows = g.query("MATCH (p:Project) SET p._copied_from = $src, p._copied_from_sha = p.commit_sha "
                       "RETURN p.commit_sha", {"src": source}).result_set
        if ttl is not None:  # set on the copy before it is published: RENAME keeps it
            client.connection.execute_command("EXPIRE", dest, ttl)
        # Without --replace, RENAMENX: a TARGET another job created since the check above is not overwritten.
        if not client.connection.execute_command("RENAME" if replace else "RENAMENX", dest, target) and not replace:
            raise click.ClickException(f"graph {target!r} was created meanwhile (--replace to overwrite it)")
    except Exception:
        if dest in client.list_graphs():
            client.select_graph(dest).delete()
        raise
    click.echo(f"copied {source} -> {target} at {', '.join(sorted({str(r[0]) for r in rows})) or '?'}"
               + (f"; expires in {expire}" if expire else ""))


@graph_group.command("rename")
@click.argument("source")
@click.argument("target")
@click.option("--replace", is_flag=True, default=False, help="Replace TARGET if it exists, in the same atomic step.")
@_conn_options
def graph_rename(source, target, replace, host, port, username, password, ssl) -> None:
    """Rename graph SOURCE to TARGET in one atomic step, dropping any expiry. The way to publish a
    graph updated on the side: copy TARGET to a staging graph, update the staging graph, then
    rename it over TARGET -- a reader (`graph copy`) never sees TARGET half-updated."""
    if source == target:  # nothing to rename; checked before the writes below touch SOURCE
        raise click.ClickException("SOURCE and TARGET are the same graph")
    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    names = client.list_graphs()
    if source not in names:
        raise click.ClickException(f"no graph {source!r}")
    if target in names and not replace:
        raise click.ClickException(f"graph {target!r} exists (--replace to overwrite it)")
    # A staging copy of TARGET was stamped as copied from it; that stamp is meaningless once it IS target.
    ttl = client.connection.execute_command("TTL", source)
    stamps = client.select_graph(source).query(
        "MATCH (p:Project) WHERE p._copied_from = $t WITH p, p._copied_from_sha AS sha "
        "REMOVE p._copied_from, p._copied_from_sha RETURN p.id, sha", {"t": target}).result_set
    client.connection.execute_command("PERSIST", source)  # RENAME keeps a TTL; the staging one must not survive

    def restore():  # SOURCE as it was: its stamps and its expiry back
        client.select_graph(source).query(
            "UNWIND $rows AS r MATCH (p:Project {id: r[0]}) SET p._copied_from = $t, p._copied_from_sha = r[1]",
            {"rows": stamps, "t": target})
        if ttl and ttl > 0:
            client.connection.execute_command("EXPIRE", source, ttl)

    # Without --replace, RENAMENX: a TARGET another job created since the check above is not overwritten.
    try:
        renamed = client.connection.execute_command("RENAME" if replace else "RENAMENX", source, target)
    except Exception:
        try:  # restored only if SOURCE is known to be still there: the rename may have been done
            still = client.connection.execute_command("EXISTS", source)
        except Exception:  # can't tell: leave it
            still = False
        if still:
            restore()
        raise
    if not renamed and not replace:
        restore()
        raise click.ClickException(f"graph {target!r} was created meanwhile (--replace to overwrite it)")
    click.echo(f"renamed {source} -> {target}")


@graph_group.command("expire")
@click.argument("name")
@click.argument("after")
@_conn_options
def graph_expire(name, after, host, port, username, password, ssl) -> None:
    """Delete graph NAME AFTER this long (7d, 12h, seconds) unless expired again later. Writes do
    not extend it: refresh it on every run that uses the graph."""
    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    if not client.connection.execute_command("EXPIRE", name, _seconds(after)):
        raise click.ClickException(f"no graph {name!r}")
    click.echo(f"{name} expires in {after}")


@graph_group.command("delete")
@click.argument("name")
@click.option("--missing-ok", is_flag=True, default=False, help="No error when the graph does not exist.")
@_conn_options
def graph_delete(name, missing_ok, host, port, username, password, ssl) -> None:
    """Delete graph NAME, all of it."""
    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    if name not in client.list_graphs():
        if missing_ok:
            return
        raise click.ClickException(f"no graph {name!r}")
    client.select_graph(name).delete()
    click.echo(f"deleted {name}")


@graph_group.command("info")
@click.argument("name")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
@_conn_options
def graph_info(name, as_json, host, port, username, password, ssl) -> None:
    """Where graph NAME was copied from and at which commit, the commit it is at now, and when it
    expires: what a CI job needs to decide whether to copy the default branch's graph again."""
    import json as _json

    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    if name not in client.list_graphs():
        raise click.ClickException(f"no graph {name!r}")
    rows = client.select_graph(name).ro_query(
        "MATCH (p:Project) RETURN p.name, p.commit_sha, p._copied_from, p._copied_from_sha, "
        "collect(DISTINCT p._coverage_sha) ORDER BY p.name").result_set  # one Project node per language: show each once
    ttl = client.connection.execute_command("TTL", name)
    info = {"graph": name, "expires_in": None if ttl < 0 else ttl,
            "projects": [{"name": n, "commit": c, "copied_from": f, "copied_from_commit": fc, "coverage_commit": cc[0] if len(cc) == 1 else None}
                         for n, c, f, fc, cc in rows]}
    if as_json:
        click.echo(_json.dumps(info, indent=2))
        return
    click.echo(f"{name}: " + ("no expiry" if ttl < 0 else f"expires in {ttl}s"))
    for p in info["projects"]:
        click.echo(f"  {p['name']} at {p['commit']}" + (f", copied from {p['copied_from']} at {p['copied_from_commit']}"
                                                         if p["copied_from"] else "")
                   + (f", coverage of {p['coverage_commit']}" if p["coverage_commit"] else ""))


@cli.command("list")
@_conn_options
def list_repos(host, port, username, password, ssl) -> None:
    """List the repos ingested into the graph backend, with their languages, commit, and size."""
    from auryn.core import lifecycle

    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    graphs = lifecycle.list_ingested(client)
    if not graphs:
        click.echo("No repos ingested yet.")
        return
    for gi in graphs:
        click.echo(f"graph {gi.graph_name}  ({gi.nodes} nodes, {gi.edges} edges)")
        embedded_with = _embedded_with(GraphWriter(client.select_graph(gi.graph_name)))
        if embedded_with:
            click.echo(f"  embeddings: {embedded_with}")
        for p in gi.projects:
            shas = ", ".join(f"{lang} {sha}" for lang, sha in p.commit_shas.items())
            click.echo(f"  - {p.name}  [{', '.join(p.languages)}]  {shas}")
            for lang, why in sorted(p.deep_unavailable.items()):
                click.secho(f"      {lang}: shallow (depth=fast) -- {why}", fg="yellow")


def _embedded_with(writer) -> str | None:
    """Which model made a graph's vectors, for `auryn list`: the recorded model, or the index's
    vector size for a graph embedded before graphs recorded it. None when it has no vectors."""
    try:
        models = sorted(writer.recorded_embed_models())
        if models:
            return ", ".join(models)
        dim = writer.vector_index_dim()
        return f"{dim}-dimension vectors, model not recorded" if dim else None
    except Exception:  # noqa: BLE001 -- a listing line must never break `list`
        return None


@cli.command("stats")
@click.option("--since", default=None, help="Only events within a window (e.g. 30m, 24h, 7d) or since an ISO date.")
@click.option("--graph", default=None, help="Only events for this graph name.")
@click.option("--by", "group_by", type=click.Choice(["tool", "op", "session", "graph"]),
              default="tool", show_default=True, help="How to group the breakdown.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the raw summary as JSON.")
def stats(since, graph, group_by, as_json) -> None:
    """How an agent is using the code graph: how many times it called the MCP tools and which
    operations -- visibility into how well the graph is being used. Reads the local usage log
    (~/.auryn/usage.jsonl); nothing is sent anywhere."""
    import json

    from auryn.core import usage

    events = usage.read_events(since=since, graph=graph)
    if not events:
        extra = f" (since={since}, graph={graph})" if (since or graph) else ""
        click.echo("No graph usage recorded yet." + extra)
        return

    summary = usage.summarize(events)
    if as_json:
        click.echo(json.dumps(summary, indent=2))
        return

    reads, writes = summary["by_op"].get("read", 0), summary["by_op"].get("write", 0)
    total, errs = summary["total"], summary["errors"]
    rate = f"{100 * errs / total:.0f}%" if total else "0%"
    click.echo(f"Code graph accesses: {total}   ({reads} read, {writes} write)")
    click.echo(f"Sessions: {summary['sessions']}   Errors: {errs} ({rate})   Graphs: {len(summary['graphs'])}")
    if summary["first"]:
        click.echo(f"Window: {summary['first']} → {summary['last']}")
    click.echo("")

    if group_by == "tool":
        click.echo(f"  {'operation':<22}{'op':<7}{'calls':>6}{'err':>5}{'avg ms':>8}{'avg result':>12}")
        for name, d in sorted(summary["by_tool"].items(), key=lambda kv: -kv[1]["count"]):
            avg_ms = d["ms"] / d["count"] if d["count"] else 0
            res = f"{d['result'] / d['result_n']:.0f}" if d["result_n"] else "-"
            click.echo(f"  {name:<22}{d['op']:<7}{d['count']:>6}{d['errors']:>5}{avg_ms:>8.0f}{res:>12}")
    else:
        click.echo(f"  {group_by:<40}{'calls':>6}")
        for key, n in usage.group_counts(events, group_by).items():
            click.echo(f"  {key:<40}{n:>6}")


@cli.command("forget")
@click.argument("path", required=False)
@click.option("--graph", "graph_opt", default=None, help="Forget by graph name instead of a path.")
@click.option("--project", default=None, help="In a shared multi-repo graph, the project to forget.")
@_conn_options
@click.option("--keep-registration", is_flag=True, default=False,
              help="Delete the graph data but keep the repo's registration (graph name, project name, "
                   "trigger, filters, disabled hooks) and resync hooks, so `auryn sync` rebuilds it as it was.")
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
@click.option("--dry-run", is_flag=True, default=False, help="Show what would be deleted, then stop.")
def forget(path, graph_opt, project, host, port, username, password, ssl, keep_registration, yes, dry_run) -> None:
    """Delete an ingested repo from the graph -- the counter to `ingest`.

    Targets the repo at PATH (default: the current directory), or a graph by --graph. A
    dedicated graph (the default one-graph-per-repo) is dropped wholesale; in a shared graph,
    pass --project to remove just that repo's subgraph (inbound cross-repo edges are cleaned up
    too, and so are the placeholders, routes and seams only it used). Pass --keep-registration to
    drop the graph data while preserving the repo's saved registration (graph name, project name,
    trigger, filters, disabled hooks): `auryn sync PATH` then rebuilds it into the same graph and
    project (e.g. after a schema upgrade). Your files are never touched."""
    from auryn.core import lifecycle
    from auryn.core.app_config import get_repo, load_config, registered_project_name, unregister_repo
    from auryn.core.project import default_graph_name, pinned_graph, resolve_project_root

    client = connect_client(_resolve_connection(host, port, username, password, ssl))
    # Resolve the target graph the same way `sync` does: the registry is authoritative (a repo may
    # have been ingested into a shared/renamed graph via --graph-name), falling back to the derived
    # per-repo graph. For a registered repo in a shared graph, default --project to its name so
    # `forget <path>` just works instead of demanding --project. `AURYN_GRAPH` pins it to that graph,
    # like --graph: the registration (and its hooks) belong to another graph and stay.
    graph_opt = graph_opt or pinned_graph()
    if graph_opt:
        graph_name = graph_opt
    else:
        root = resolve_project_root(path)
        reg = get_repo(str(root))
        if reg and reg.graph_name:
            graph_name = reg.graph_name
            if project is None:
                project = registered_project_name(reg)
        else:
            graph_name = default_graph_name(root)
    try:
        plan = lifecycle.plan_forget(client, graph_name, project)
    except lifecycle.ForgetError as e:
        # An ingest that failed before the graph held the repo leaves only the no to a missing tool (_ask_deep_tools).
        if (isinstance(e, lifecycle.NothingToForget)
                and not graph_opt and reg is None and not dry_run and not keep_registration
                and any(folder == str(root) for folder, _ in load_config().declined_tools)):
            unregister_repo(str(root))
            _say(f"{root} has no graph to delete. Auryn will ask about its missing tools again.")
            return
        raise click.ClickException(str(e)) from e

    target = (f"graph {plan.graph_name!r}" if plan.mode == "drop_graph"
              else f"project {plan.project_name!r} in graph {plan.graph_name!r}")
    click.echo(f"Will delete {target}: {plan.nodes} nodes, languages [{', '.join(plan.languages)}].")
    if dry_run:
        return
    if not yes and not click.confirm("Proceed?", default=False):
        click.echo("Aborted.")
        return
    kept: list[str] = []
    if keep_registration:  # the registrations and their hooks stay, so `sync` rebuilds them as they were
        from auryn.core.app_config import get_repo as _get_repo

        local_dirs, kept = [], [d for d in _target_dirs(path, graph_opt, plan) if _get_repo(d)]
    else:
        local_dirs = _unhook_repo(path, graph_opt, plan)
    try:
        lifecycle.execute_forget(client, plan, source_roots=_forgotten_roots(local_dirs or kept, plan))
    except Exception:
        from auryn.core import hooks

        for local_dir in local_dirs:  # still registered; resynced on commit only through hooks a sibling still runs
            state = ("kept, since another registered worktree still runs them"
                     if hooks.is_installed(local_dir) else "already removed")
            click.echo(f"The resync hooks of {local_dir} are {state} -- run `auryn forget` again "
                       "to finish.", err=True)
        raise
    for local_dir in local_dirs:
        unregister_repo(local_dir)
    click.echo(f"Forgot {target}.")
    if keep_registration:
        for k in kept:
            click.echo(f"Kept the registration of {k}: `auryn sync {k}` rebuilds it into the same "
                       "graph and project.")
        if not kept:
            click.echo("(no registered repo maps there, so there was no registration to keep)")


def _target_dirs(path, graph_opt, plan) -> list[str]:
    """The registered folders `forget` targets: PATH's own, or forgetting by --graph, every entry
    that maps to the forgotten project. An entry stores no project name when it is the folder's
    own, so the match is on the name the graph holds (`registered_project_name`), not on the
    stored field -- which is empty for a repo indexed without `--project-name` and for every repo
    the MCP index tools register. Such an entry would stay, and its hook or watcher re-ingest the
    repo on the next commit or save."""
    from auryn.core import app_config
    from auryn.core.project import resolve_project_root

    if not graph_opt:
        return [str(resolve_project_root(path))]
    return [r.local_dir for r in app_config.load_config().repos
            if r.graph_name == plan.graph_name
            and (plan.mode == "drop_graph" or app_config.registered_project_name(r) == plan.project_name)]


def _forgotten_roots(local_dirs, plan) -> list[str]:
    """The checkout folders that are the forgotten project's own source: only a folder registered
    to that very project. `forget /path/A --project B` must not hand A's folder to the post hooks,
    which would drop A's declarations; an unknown folder leaves its declarations behind instead."""
    from auryn.core import app_config

    if plan.mode == "drop_graph":
        return list(local_dirs)
    roots = []
    for d in local_dirs:
        reg = app_config.get_repo(d)
        if reg is not None and app_config.registered_project_name(reg) == plan.project_name:
            roots.append(d)
    return roots


def _unhook_repo(path, graph_opt, plan) -> list[str]:
    """Take a repo's resync block out of its git hooks ahead of `forget`'s delete, and return its
    folders, whose registry entries go once the delete is done (empty when no repo maps there). A
    hook we can't clean stops `forget` here, with nothing deleted, so running it again retries.
    Hooks that another registered worktree of the repo still runs stay (see
    lifecycle.unwire_commit_hooks)."""
    from auryn.core import lifecycle

    local_dirs = _target_dirs(path, graph_opt, plan)
    for local_dir in local_dirs:
        try:
            lifecycle.unwire_commit_hooks(local_dir, leaving=set(local_dirs) - {local_dir})
        except (OSError, ValueError) as e:  # a hook we may not write, or a stray marker
            raise click.ClickException(f"Could not remove the resync hooks from {local_dir} ({e}). Nothing was "
                                       "deleted: fix that, then run `auryn forget` again.") from e
    return local_dirs


@cli.command("sync")
@click.argument("path", required=False)
@_conn_options
@click.option("--deep", type=click.Choice(["off", "inline", "background"]), default="off",
              help="Deep pass (default: off = fast incremental, the freshness path).")
@click.option("--if-registered", is_flag=True, default=False,
              help="Resync only what is registered with the commit trigger at PATH or inside its "
                   "work tree, if anything. What the git hooks run.")
def sync(path, host, port, username, password, ssl, deep, if_registered) -> None:
    """Resync a repo's graph incrementally — the target of the commit hook / save watcher, and
    runnable by hand. Re-ingests the working directory; only the change's blast radius is touched."""
    import dataclasses

    from auryn.core.app_config import get_repo
    from auryn.core.dep_policy import ingest_deps_override
    from auryn.core.ingest import embed_after_ingest, ingest_directory
    from auryn.core.project import repo_graph_name, resolve_project_root
    from auryn.core.sync_lock import sync_lock

    if if_registered:  # the git hooks' form, run in whichever linked worktree committed
        from auryn.core.lifecycle import commit_resync_targets

        failed = []
        for target in commit_resync_targets(resolve_project_root(path)):
            try:  # one target failing (its folder gone, a language erroring) doesn't skip the rest
                sync.callback(target, host, port, username, password, ssl, deep, if_registered=False)
            except (Exception, SystemExit) as e:  # noqa: BLE001 -- reported below, after every target ran
                if isinstance(e, SystemExit) and not e.code:
                    continue
                click.echo(f"Resync of {target} failed: {e}", err=True)
                failed.append(target)
        if failed:
            raise SystemExit(1)
        return
    _migrate_schema_if_stale(host, port, username, password, ssl)  # #851: one-time notice across a schema upgrade
    root = resolve_project_root(path)
    # One sync per repo at a time: the git hooks fire a burst of these (a rebase starts one per
    # commit) and overlapping syncs of one project corrupt its subgraph. See core/sync_lock.py.
    # Only the plain hook-shaped sync may step aside for a queued one -- a deep pass or another
    # server is work the queued sync won't do, so that request waits for its own turn.
    plain = deep == "off" and not any((host, port, username, password, ssl))
    with sync_lock(root, queue_one=plain) as my_turn:
        if not my_turn:
            click.echo(f"A sync of {root} is already queued; it will pick up this change.")
            return
        reg = get_repo(str(root))
        graph = repo_graph_name(reg, root)
        project = reg.project_name if reg else None
        config = dataclasses.replace(_resolve_connection(host, port, username, password, ssl), graph_name=graph)
        # An explicit --host is an ad-hoc connection the background daemon (which reconnects via
        # the configured backend) might not match, so embed inline there; otherwise let it resolve to
        # the default (background). The vector pass is DEFERRED past the lock (defer_embed ->
        # embed_after_ingest below) so a slow inline embed can't block a queued resync. The context
        # manager holds the lock for any `--deep background` writers (as a finally would) and collects
        # which failed, so a failed background pass is surfaced like an inline one (#857).
        embed = "inline" if host else None
        writer = GraphWriter(connect(config))
        filters = (reg.ingest_filters() or {}) if reg else {}
        # Keep the recorded dependency policy in effect until the deep threads have joined.
        with ingest_deps_override(reg.include_deps if reg else None), _surfaced_background_deep() as bg:
            report = ingest_directory(writer, str(root), project_name=project, deep=deep,
                                      auto_install=False, embed=embed, defer_embed=True, **filters)
    embed_after_ingest(writer, deep, embed)  # lock released -> the vector pass is off the critical path
    if _echo_ingest_report(report, background_failures=bg["failed"]):
        raise SystemExit(1)  # a language or its deep pass failed -> signal it, don't exit 0 (#857, #975)


@cli.command("watch")
@click.option("--foreground", is_flag=True, default=False,
              help="Run the watcher in this process (blocks); default: manage the background daemon.")
@click.option("--stop", "stop_", is_flag=True, default=False, help="Stop the background watcher.")
@click.option("--status", is_flag=True, default=False, help="Report whether the watcher is running.")
def watch(foreground, stop_, status) -> None:
    """The save-trigger watcher: resyncs a repo's graph when its files change. Started
    automatically for `save`-triggered repos; this command manages it explicitly."""
    from auryn.core import watcher

    if status:
        click.echo("Watcher is running." if watcher.is_watcher_running() else "Watcher is not running.")
        return
    if stop_:
        click.echo("Watcher stopped." if watcher.stop_watcher() else "Watcher was not running.")
        return
    if foreground:
        watcher.run_watcher()  # blocks until SIGTERM/SIGINT
        return
    if watcher.ensure_watcher():
        click.echo("Watcher is running.")
    else:
        click.echo("No save-triggered repos to watch.")


def _repo_basename(uri: str) -> str:
    """The directory `git clone <uri>` would create: the last path segment, minus a `.git`."""
    base = uri.rstrip("/").replace("\\", "/").rsplit("/", 1)[-1]
    return base[:-4] if base.endswith(".git") else (base or "repo")


def _wire_trigger(local_dir, graph_name: str, project_name: str | None, trigger: str,
                  filters: dict | None = None) -> None:
    """Register the repo and install its resync trigger (ADR 0003), echoing what happened. Thin
    wrapper over `lifecycle.wire_trigger` so the CLI and the MCP index tools share ONE
    implementation -- the MCP can't drift from the CLI (e.g. silently skip hook installation)."""
    from auryn.core import lifecycle

    status = lifecycle.wire_trigger(local_dir, graph_name, project_name, trigger, filters=filters)
    if not status["registered"]:
        click.echo(f"({status['note']})")
        return
    _echo_trigger(status)


def _echo_trigger(status: dict) -> None:
    """Say what lifecycle.set_up_trigger did, from the status dict it returned."""
    from auryn.core.home import resync_log_path

    if "note" in status and "hooks_installed" not in status:  # nothing was set up: the repo keeps its trigger
        click.echo(f"({status['note']})")
    elif status["trigger"] == "commit":
        if status.get("hooks_installed"):
            click.echo(f"Resync on commit: git hooks installed (a failed resync is logged to {resync_log_path()}).")
        else:
            click.echo(f"({status.get('note', 'commit hook skipped')})")
    elif status["trigger"] == "save":
        if status.get("watcher_running"):
            click.echo("Resync on save: watcher daemon running.")
        else:
            click.echo("(save trigger recorded; watcher will start when watchable)")


@click.group("git-sync")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--graph-name", default=None, help="Target graph name. Default: AURYN_GRAPH, else 'auryn'.")
@click.pass_context
def git_sync(
    ctx: click.Context,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    ssl: bool,
    graph_name: str | None,
) -> None:
    """Ingest, or move to a different commit/branch/tag, a git-tracked project's graph."""
    ctx.obj = _LazyConnection(host, port, username, password, ssl, graph_name)


@git_sync.command("csharp")
@click.option("--repo-uri", required=True, help="Git repository URI to clone/fetch (anything `git` itself understands).")
@click.option(
    "--project-name", required=True, help="Logical name for this project, used to build the Project node's id."
)
@click.option("--solution-name", default=None, help="Optional: wraps the Project in a Solution node.")
@click.option("--target-framework", default=None, help="Free-text, e.g. net8.0 -- informational only.")
@click.option(
    "--ref", default=None, help="Branch, tag, or commit sha to sync to. Default: the repo's current default branch."
)
@click.option(
    "--dto-suffix",
    "dto_suffixes",
    multiple=True,
    help="DTO name-suffix heuristic (repeatable). Default: Dto, Request, Response, ViewModel.",
)
@click.option(
    "--workers", default=None, type=int, help="Process pool size for parallel per-file parsing. Default: os.cpu_count()."
)
@click.option(
    "--engine",
    type=click.Choice(["roslyn", "treesitter"]),
    default="roslyn",
    show_default=True,
    help="C# extractor: 'roslyn' (semantic + DI resolution; needs the .NET SDK + extractor tool, "
    "falls back to tree-sitter if unavailable) or 'treesitter' (syntax-only).",
)
@click.pass_context
def git_sync_csharp(
    ctx: click.Context,
    repo_uri: str,
    project_name: str,
    solution_name: str | None,
    target_framework: str | None,
    ref: str | None,
    dto_suffixes: tuple[str, ...],
    workers: int | None,
    engine: str,
) -> None:
    """Ingest (first run) or move (every run after) a git-tracked C# project's graph to --ref."""
    from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync

    writer = GraphWriter(connect(ctx.obj["falkordb_config"]))
    config = GitCSharpProjectConfig(
        repo_uri=repo_uri,
        project_name=project_name,
        solution_name=solution_name,
        target_framework=target_framework,
        dto_name_suffixes=tuple(dto_suffixes) or GitCSharpProjectConfig.dto_name_suffixes,
        workers=workers,
    )
    stats = sync(writer, config, ref, engine=engine)
    click.echo(
        f"Synced to commit {stats.commit_sha} in {stats.elapsed_seconds:.2f}s: "
        f"nodes +{stats.nodes_added}/-{stats.nodes_removed}/~{stats.nodes_updated}, "
        f"edges +{stats.edges_added}/-{stats.edges_removed}/~{stats.edges_updated}"
    )


@git_sync.command("plsql")
@click.option("--repo-uri", required=True, help="Git repository URI to clone/fetch (anything `git` itself understands).")
@click.option("--project-name", required=True, help="Logical name for this project, used to build node ids.")
@click.option("--solution-name", default=None, help="Optional: wraps the Project in a Solution node.")
@click.option(
    "--ref", default=None, help="Branch, tag, or commit sha to sync to. Default: the repo's current default branch."
)
@click.option(
    "--workers", default=None, type=int, help="Process pool size for parallel per-file parsing. Default: os.cpu_count()."
)
@click.pass_context
def git_sync_plsql(
    ctx: click.Context,
    repo_uri: str,
    project_name: str,
    solution_name: str | None,
    ref: str | None,
    workers: int | None,
) -> None:
    """Ingest (first run) or move (every run after) a git-tracked PL/SQL project's graph to --ref."""
    from auryn.ingestors.plsql.config import GitPLSQLProjectConfig
    from auryn.ingestors.plsql.git_sync import sync as plsql_sync

    writer = GraphWriter(connect(ctx.obj["falkordb_config"]))
    config = GitPLSQLProjectConfig(
        repo_uri=repo_uri, project_name=project_name, solution_name=solution_name, workers=workers
    )
    stats = plsql_sync(writer, config, ref)
    click.echo(
        f"Synced to commit {stats.commit_sha} in {stats.elapsed_seconds:.2f}s: "
        f"nodes +{stats.nodes_added}/-{stats.nodes_removed}/~{stats.nodes_updated}, "
        f"edges +{stats.edges_added}/-{stats.edges_removed}/~{stats.edges_updated}"
    )


@click.group("ingest")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--graph-name", default=None,
              help="Target graph. Default: one per repo/dir. Set it to ingest several codebases into one graph.")
@click.option("--include-deps/--no-include-deps", "include_deps", default=None,
              help="Override the machine-wide default FOR THIS INGEST: also ingest (or skip) dependency "
                   "SOURCE in the tree (vendor, node_modules, site-packages, .venv, Pods, ...), including "
                   "gitignored ones, so call/reachability traversals can follow app -> dependency paths. "
                   "Default: the `[ingest] deps` config (off unless set). Makes the graph much larger.")
@click.pass_context
def ingest_group(
    ctx: click.Context,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    ssl: bool,
    graph_name: str | None,
    include_deps: bool | None,
) -> None:
    """Ingest every supported language from one source into a graph, in a single pass.

    The CLI twin of the MCP ingest tools: auto-detects each installed file-based
    language plugin (currently C, C++, C#, Python, Java, Go, Rust, TypeScript/JavaScript,
    Ruby, PHP, Kotlin, Swift, Julia, Bash, PL/SQL) and ingests them all, then runs the
    enrichment passes. Progress is logged live to stderr as each language runs."""
    # Stash raw options only -- do NOT resolve the connection here: click runs this group
    # callback even for `ingest dir --help`, and resolving would start the local daemon. The
    # subcommand resolves it (and the per-repo graph name) once it's actually about to ingest.
    if include_deps is not None:  # per-ingest override; env so deep-pass subprocesses (scip-*) inherit it
        import os

        from auryn.core import dep_policy
        os.environ[dep_policy.ENV] = "1" if include_deps else "0"
    ctx.obj = {"host": host, "port": port, "username": username, "password": password,
               "ssl": ssl, "graph_name": graph_name}


def _ingest_writer(ctx: click.Context, graph_name: str) -> GraphWriter:
    """Resolve the connection (lazily starting the local daemon if needed) and bind a writer to
    `graph_name`. Called from the subcommands, so the daemon starts only for a real ingest."""
    import dataclasses

    o = ctx.obj
    config = dataclasses.replace(
        _resolve_connection(o["host"], o["port"], o["username"], o["password"], o["ssl"]),
        graph_name=graph_name,
    )
    return GraphWriter(connect(config))


def _surfaced_background_deep():
    """A `--deep background` failure must be surfaced + exit non-zero like an inline one (#857).
    Thin alias for ingest.deep_failure_scope() (which collects THIS ingest's deep threads race-free
    and exposes the failed ones on exit) -- kept so the call sites read locally. Use as
    `with _surfaced_background_deep() as bg: report = ...` then pass bg["failed"] to the report."""
    from auryn.core import ingest as _ingest
    return _ingest.deep_failure_scope()


def _echo_ingest_report(report, background_failures: "set[str] | None" = None) -> list[str]:
    """A compact end-of-run summary echoed to stdout. The blow-by-blow progress has
    already streamed to stderr via the `auryn.ingest` logger (setup_logging on the
    top-level group), so this is just the final tally.

    Returns the languages that FAILED: their whole pass errored (no or stale subgraph for that
    language), or their DEEP (semantic) pass did, leaving a SHALLOW graph (`depth=fast`) that otherwise
    looks fine in the summary. Both are surfaced loudly here and the caller exits non-zero -- otherwise a
    timed-out pass is invisible and an agent or user queries an incomplete graph without knowing (#857,
    #975: a read timeout that failed the whole Python pass still exited 0).

    `background_failures` are languages whose `--deep background` pass failed AFTER the report was
    built (collected by ingest.deep_failure_scope()); the report still records them as "background",
    so the caller passes them in here to be surfaced as failures too."""
    bg_failed = background_failures or set()
    d = report.to_dict()
    click.echo(f"Ingested {report.project_name!r} ({report.commit_sha[:12]}) in {d['elapsed_seconds']:.2f}s")
    deep_failed: list[str] = []
    errored: list[str] = []
    for lang in d["languages"]:
        if "error" in lang:
            errored.append(lang["language"])
            click.echo(f"  {lang['language']}: ERROR {lang['error']}")
            continue
        line = (
            f"  {lang['language']}: nodes +{lang['nodes_added']}/-{lang['nodes_removed']}/~{lang['nodes_updated']}, "
            f"edges +{lang['edges_added']}/-{lang['edges_removed']}/~{lang['edges_updated']} "
            f"({lang['files_parsed']} parsed, {lang['files_cached']} cached)"
        )
        ds = lang.get("deep_status")
        if ds == "error" or lang["language"] in bg_failed:
            deep_failed.append(lang["language"])
            line += "  [deep: FAILED -> shallow]"
            if lang.get("deep_error"):  # not known here for a background pass
                line += "  " + _plain(" ".join(lang["deep_error"].split()))
        elif ds and ds != "inline":  # inline success is the norm; surface async/background/off/skipped
            line += f"  [deep: {ds}]"
        click.echo(line)
    if d["unsupported_detected"]:
        detail = ", ".join(f"{u['language']} ({u['files']})" for u in d["unsupported_detected"])
        click.echo(f"  detected-but-unsupported: {detail}")
    if d["enrichments"]:
        click.echo(f"  enrichments: {d['enrichments']}")
    t = d["totals"]
    click.echo(
        f"Totals: nodes +{t['nodes_added']}/-{t['nodes_removed']}/~{t['nodes_updated']}, "
        f"edges +{t['edges_added']}/-{t['edges_removed']}/~{t['edges_updated']}"
    )
    if deep_failed:
        click.secho(
            f"\nWARNING: the deep (semantic) pass FAILED for {', '.join(deep_failed)} -- the graph is "
            "SHALLOW (depth=fast). Call resolution is name-based, so any CALLS-based query (related / "
            "path_between / impact_of_diff / ask over the call graph) is INCOMPLETE. See the error above.",
            fg="yellow", err=True,
        )
        click.secho(
            "  Auryn already gives writes a long per-query timeout (clamped to the server's "
            "TIMEOUT_MAX) and splits-and-retries a timed-out batch, so a persistent FalkorDB 'Query "
            "timed out' here means the server is overloaded or stuck -- reduce concurrent load, or if "
            "a low TIMEOUT_MAX is pinning the budget raise it (GRAPH.CONFIG SET TIMEOUT_MAX 0), then "
            "re-ingest.",
            fg="yellow", err=True,
        )
    if errored:
        click.secho(
            f"\nERROR: ingestion FAILED for {', '.join(errored)} -- the graph is missing or stale for "
            "that language. See the error above, fix it, then re-ingest.",
            fg="red", err=True,
        )
    return errored + deep_failed


_REPORT_LANGUAGE_FILES = re.compile(r"^  (\S+): nodes \+.*\((\d+) parsed, (\d+) cached\)")
_REPORT_LANGUAGE_FAILED = re.compile(r"^  \S+: (ERROR |nodes \+.*\[deep: FAILED)")


def _files_in_report(lines) -> dict[str, int]:
    """Each language's file count (parsed plus cached) in the lines _echo_ingest_report printed, for
    a reader that has only an ingest's output: `install`, following the index it started."""
    files: dict[str, int] = {}
    for line in lines:
        found = _REPORT_LANGUAGE_FILES.match(line)
        if found and int(found[2]) + int(found[3]):
            files[found[1]] = int(found[2]) + int(found[3])
    return files


def _report_has_language(lines) -> bool:
    """Whether the report in `lines` (see _files_in_report) holds a language whose pass got
    through: a line of counts, where a pass that failed has a line with its error."""
    return any(_REPORT_LANGUAGE_FILES.match(line) for line in lines)


# Repeatable allow/deny filters (folders + file types), shared by `dir` and `repo`. Directory
# names match at any path level; extensions may be given with or without a leading dot.
def _filter_options(fn):
    fn = click.option("--include-dir", "include_dirs", multiple=True,
                      help="Only ingest files under a directory with this name (repeatable; whitelist).")(fn)
    fn = click.option("--exclude-dir", "exclude_dirs", multiple=True,
                      help="Skip files under a directory with this name, e.g. deps (repeatable; blacklist).")(fn)
    fn = click.option("--include-ext", "include_suffixes", multiple=True,
                      help="Only ingest files with this extension, e.g. .c or py (repeatable; whitelist).")(fn)
    fn = click.option("--exclude-ext", "exclude_suffixes", multiple=True,
                      help="Skip files with this extension (repeatable; blacklist).")(fn)
    return fn


# Per-run post-hook overrides, shared by `ingest dir`/`ingest repo`. These layer on top of the
# persisted install-wide/per-repo disables (see `auryn hooks`): --skip-hook adds to the skip
# set for this run; --only-hook runs exactly those, ignoring any disable.
def _hook_options(fn):
    fn = click.option("--only-hook", "only_hooks", multiple=True,
                      help="Run only these post hook(s) after ingest, repeatable (overrides disables).")(fn)
    fn = click.option("--skip-hook", "skip_hooks", multiple=True,
                      help="Skip these post hook(s) after ingest, repeatable.")(fn)
    fn = click.option("--force-hooks", is_flag=True, default=False, expose_value=False, callback=_set_force_hooks,
                      help="Run the selected post hooks even when nothing changed (a no-op resync "
                           "skips the built-in ones).")(fn)
    return fn


def _set_force_hooks(_ctx, _param, value: bool) -> None:
    if value:
        from auryn.core import ingest

        ingest.FORCE_HOOKS = True  # this process only (see ingest.FORCE_HOOKS)


def _validate_hook_names(names) -> None:
    """Clean CLI error for a hook name that isn't registered (typo-catch)."""
    if not names:
        return
    from auryn.core.registry import discover_graph_enrichments
    known = discover_graph_enrichments()
    unknown = [n for n in names if n not in known]
    if unknown:
        avail = ", ".join(sorted(known)) or "(none registered)"
        raise click.ClickException(f"unknown hook(s): {', '.join(unknown)}. Available: {avail}")


_DEEP_OPTION = click.option(
    "--deep", type=click.Choice(["inline", "background", "async", "off"]), default="async",
    help="Deep semantic pass for two-phase languages (Python via Jedi, C# via Roslyn, Rust via "
         "rust-analyzer): async=return on the fast graph, deepen in a detached daemon that survives "
         "this process exiting (default -- the graph is queryable immediately; an explicit --host "
         "connection the daemon can't reach falls back to inline); inline=fast then deep, synchronous; "
         "off=fast structural only (much quicker on large repos); background=deepen in an in-process "
         "thread (long-lived processes only -- a one-shot CLI would kill it; prefer async).",
)

# Unified parse-pool size for the whole run. Sets AURYN_PARSE_WORKERS (see core.parallel.resolve_workers),
# which EVERY pool-based parser honours (Python, C#, PL/SQL, oraschema) -- so one knob caps parallelism
# across all languages an ingest touches. Default (unset) = os.cpu_count(). Useful to spare CPU/RAM on a
# shared box (the Jedi/Roslyn deep pass starts one worker per core).
_WORKERS_OPTION = click.option(
    "--workers", type=int, default=None,
    help="Parse-pool size (all languages). Default: CPU count. Lower it to spare CPU/RAM on a shared box.",
)


def _effective_deep(deep: str, host: str | None) -> str:
    """`deep="async"` hands the pass to a detached daemon that reconnects to the CONFIGURED backend;
    an explicit `--host` is an ad-hoc connection the daemon may not match, so deepen inline instead
    (mirrors the embed-mode fallback). Any other mode passes through unchanged."""
    return "inline" if deep == "async" and host else deep


@ingest_group.command("dir")
@click.argument("path")
@click.option("--project-name", default=None, help="Logical name for this project. Default: the directory's name.")
@click.option("--solution-name", default=None, help="Optional: wraps the Project in a Solution node.")
@click.option("--trigger", type=click.Choice(["manual", "commit", "save"]), default=None,
              help="Resync trigger for this repo. Default: the install-wide setting.")
@_filter_options
@_hook_options
@_DEEP_OPTION
@_WORKERS_OPTION
@click.pass_context
def ingest_dir(ctx: click.Context, path: str, project_name: str | None, solution_name: str | None,
               trigger: str | None, include_dirs, exclude_dirs, include_suffixes, exclude_suffixes,
               only_hooks, skip_hooks, deep: str, workers: int | None) -> None:
    """Ingest every supported file under a local directory PATH, recursively (all
    nested subfolders) -- no git required."""
    import os

    from auryn.core import ingest
    from auryn.core.app_config import load_config
    from auryn.core.project import default_graph_name, resolve_project_root
    from auryn.core.sync_lock import sync_lock

    if workers is not None:
        os.environ["AURYN_PARSE_WORKERS"] = str(workers)  # one knob for every language's parse pool
    _validate_hook_names(only_hooks + skip_hooks)
    o = ctx.obj
    _migrate_schema_if_stale(o["host"], o["port"], o["username"], o["password"], o["ssl"])  # #851
    graph = ctx.obj["graph_name"] or default_graph_name(resolve_project_root(path))
    filters = dict(include_dirs=include_dirs, exclude_dirs=exclude_dirs,
                   include_suffixes=include_suffixes, exclude_suffixes=exclude_suffixes)
    tools = _offer_deep_tools(resolve_project_root(path), deep, filters)
    writer = _ingest_writer(ctx, graph)
    try:
        # Its turn among this repo's hook / watcher syncs, which write the same project subgraph
        # (core/sync_lock.py) -- e.g. a deep re-ingest while a commit hook fires.
        # The context manager holds the lock for `--deep background` writers, as `sync` does, and
        # collects any that failed so a failed background pass is surfaced like an inline one (#857).
        eff_deep = _effective_deep(deep, ctx.obj.get("host"))
        embed = "inline" if ctx.obj.get("host") else None
        with sync_lock(resolve_project_root(path), queue_one=False), _surfaced_background_deep() as bg:
            report = ingest.ingest_directory(
                writer, path, project_name=project_name, solution_name=solution_name,
                deep=eff_deep,
                # Explicit --host is an ad-hoc connection the background daemon may not match -> inline.
                # The vector pass runs after the lock is released (embed_after_ingest below).
                embed=embed, defer_embed=True, **filters,
                enrichment_only=only_hooks, enrichment_skip=skip_hooks,
            )
    except ValueError as e:  # missing path / not a directory -- a clean CLI error, not a traceback
        raise click.ClickException(str(e)) from e
    ingest.embed_after_ingest(writer, eff_deep, embed)  # lock released -> off the critical path
    failed = _echo_ingest_report(report, background_failures=bg["failed"])
    _wire_trigger(str(resolve_project_root(path)), graph, project_name, trigger or load_config().resync_trigger,
                  filters=filters)
    _echo_missing_deep_tools(resolve_project_root(path), tools)
    if failed:
        raise SystemExit(1)  # a language or its deep pass failed; signal it AFTER wiring the trigger (#857)


@ingest_group.command("repo")
@click.argument("repo_uri")
@click.option("--ref", default=None, help="Branch, tag, or commit sha. Default: the repo's current default branch.")
@click.option("--project-name", default=None, help="Logical name for this project. Default: the repo's name.")
@click.option("--solution-name", default=None, help="Optional: wraps the Project in a Solution node.")
@click.option("--trigger", type=click.Choice(["manual", "commit", "save"]), default=None,
              help="Resync trigger for this repo. Default: the install-wide setting.")
@_filter_options
@_hook_options
@_DEEP_OPTION
@_WORKERS_OPTION
@click.pass_context
def ingest_repo(
    ctx: click.Context, repo_uri: str, ref: str | None, project_name: str | None, solution_name: str | None,
    trigger: str | None, include_dirs, exclude_dirs, include_suffixes, exclude_suffixes,
    only_hooks, skip_hooks, deep: str, workers: int | None
) -> None:
    """Ingest a git repository REPO_URI at --ref. A REMOTE URI is `git clone`d into the current
    directory (like `git clone`), then that working copy is ingested — so save/commit triggers
    attach to a real local checkout. A local path is ingested in place."""
    import os
    import subprocess
    from pathlib import Path

    import git

    from auryn.core import hooks, ingest
    from auryn.core.app_config import load_config
    from auryn.core.plugins import _shell_command
    from auryn.core.project import default_graph_name, graph_name_for_repo, resolve_project_root

    if workers is not None:
        os.environ["AURYN_PARSE_WORKERS"] = str(workers)  # one knob for every language's parse pool
    _validate_hook_names(only_hooks + skip_hooks)
    o = ctx.obj
    _migrate_schema_if_stale(o["host"], o["port"], o["username"], o["password"], o["ssl"])  # #851
    _filters = dict(include_dirs=include_dirs, exclude_dirs=exclude_dirs,
                    include_suffixes=include_suffixes, exclude_suffixes=exclude_suffixes,
                    enrichment_only=only_hooks, enrichment_skip=skip_hooks)

    if not os.path.isdir(repo_uri):
        # Remote URI: clone into CWD (like `git clone`), then ingest the working checkout (ADR 0003).
        dest = Path.cwd() / _repo_basename(repo_uri)
        if dest.resolve().parent != Path.cwd().resolve() or dest.name in ("", ".", ".."):
            raise click.ClickException(f"can't clone {repo_uri!r} into the current directory: "
                                       "its last path segment isn't a folder name")
        if dest.exists() or dest.is_symlink():
            raise click.ClickException(f"destination path {dest.name!r} already exists")
        try:
            subprocess.run(["git", "clone", repo_uri, str(dest)], check=True)
            if ref:
                subprocess.run(["git", "-C", str(dest), "checkout", ref], check=True)
        except subprocess.CalledProcessError as e:
            raise click.ClickException(f"git clone failed ({e.returncode})") from e
        click.echo(f"Cloned {repo_uri} → {dest}")
        graph = ctx.obj["graph_name"] or default_graph_name(dest)
        tools = _offer_deep_tools(dest.resolve(), deep, _filters)
        writer = _ingest_writer(ctx, graph)
        with _surfaced_background_deep() as bg:
            report = ingest.ingest_directory(writer, str(dest), project_name=project_name,
                                             solution_name=solution_name,
                                             deep=_effective_deep(deep, ctx.obj.get("host")),
                                             embed=("inline" if ctx.obj.get("host") else None), **_filters)
        failed = _echo_ingest_report(report, background_failures=bg["failed"])
        _wire_trigger(str(dest.resolve()), graph, project_name, trigger or load_config().resync_trigger,
                      filters=_filters)
        # `sync` keeps the graph, the project name and the filters that were just registered. The server
        # isn't registered, so it is named here; a password is left to the user, not printed.
        server = [] if not o["host"] else ["--host", o["host"], "--port", str(o["port"] or 6379),
                                           *(["--username", o["username"]] if o["username"] else []),
                                           *(["--ssl"] if o["ssl"] else [])]
        again = _shell_command(["auryn", "sync", "--deep", "inline", *server, str(dest)])
        _echo_missing_deep_tools(dest, tools, f"Then run:  {again}")
        if failed:
            raise SystemExit(1)  # a language or its deep pass failed -> signal it (#857, #975)
        return

    # Local path: ingest at --ref (bare-clone cache), then wire the trigger onto the checkout.
    graph = ctx.obj["graph_name"] or graph_name_for_repo(repo_uri)
    tools = _offer_deep_tools(resolve_project_root(repo_uri), deep, _filters, commit=ref or "HEAD")
    writer = _ingest_writer(ctx, graph)
    try:
        with _surfaced_background_deep() as bg:
            report = ingest.ingest_repository(
                writer, repo_uri, ref=ref, project_name=project_name, solution_name=solution_name,
                deep=_effective_deep(deep, ctx.obj.get("host")),
                embed=("inline" if ctx.obj.get("host") else None), **_filters
            )
    except (ValueError, RuntimeError, git.GitCommandError) as e:  # bad ref / corrupt / unreachable repo -> clean CLI error
        raise click.ClickException(str(e)) from e
    failed = _echo_ingest_report(report, background_failures=bg["failed"])
    local_dir = str(resolve_project_root(repo_uri)) if hooks.is_git_repo(repo_uri) else None
    # The project name the graph holds (derived from REPO_URI when none was given), so sync and
    # forget find the same project.
    _wire_trigger(local_dir, graph, report.project_name, trigger or load_config().resync_trigger,
                  filters=_filters)
    _echo_missing_deep_tools(resolve_project_root(repo_uri), tools)
    if failed:
        raise SystemExit(1)  # a language or its deep pass failed -> signal it (#857, #975)


@cli.command("quickstart")
@click.argument("path", required=False)
@click.option("--db-path", default=None,
              help="File the embedded graph persists to. Default: <path>/.auryn/graph.db "
                   "(or a temp dir for the bundled sample).")
@click.option("--graph-name", default="auryn", show_default=True, help="Graph to ingest into and open.")
@click.option("--project-name", default=None, help="Logical project name. Default: the directory's name.")
@click.option("--host", default="127.0.0.1", show_default=True, help="Host the viewer binds to.")
@click.option("--port", default=8080, show_default=True, type=int, help="Port the viewer binds to.")
@click.option("--no-open", is_flag=True, default=False, help="Don't open the viewer in a browser.")
@_filter_options
@_DEEP_OPTION
def quickstart(path: str | None, db_path: str | None, graph_name: str, project_name: str | None, host: str, port: int,
               no_open: bool, include_dirs, exclude_dirs, include_suffixes, exclude_suffixes, deep: str) -> None:
    """Zero-setup: ingest PATH into an embedded FalkorDB and open the viewer -- no server, no Docker.

    With no PATH, graphs a tiny bundled sample app (a payments API shipped inside the
    package) so the first run is always instant and self-contained -- pass a PATH to graph
    your own code instead.

    One self-contained command: boots an in-process FalkorDB (the optional `embedded`
    extra -- falkordblite, auto-installed on first use), ingests every supported language
    under PATH, then serves the viewer over that same in-process graph. Ingestion and the
    viewer share one process on purpose: an embedded FalkorDB is owned by a single process,
    so this can't be split into separate `ingest`+`view` runs against the one file. For a
    shared/long-lived setup, run a real FalkorDB and use `ingest` + `view` instead."""
    from pathlib import Path

    from auryn.core import ingest
    from auryn.core.platform_support import unsupported_platform
    from auryn.viewer.app import create_app

    unsupported = unsupported_platform()
    if unsupported:  # no embedded falkordb-lite here; quickstart has no remote fallback
        where, alternative = unsupported
        raise click.ClickException(
            f"quickstart needs the embedded falkordb-lite, which isn't supported on {where}. "
            + (f"Either {alternative}, or use" if alternative else "Use")
            + " a remote FalkorDB with the split workflow:\n"
            "  auryn install --backend remote --host HOST --port PORT\n"
            "  auryn ingest PATH  &&  auryn view"
        )

    if path is None:  # no PATH -> graph the bundled sample so `quickstart` is always fast & self-contained
        root = Path(__file__).resolve().parent / "assets" / "quickstart_sample"
        project_name = project_name or "quickstart"
        click.echo("No PATH given -- graphing the bundled sample app (a tiny payments API).")
        click.echo("Point it at your own code with:  auryn quickstart /path/to/your/repo\n")
    else:
        root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise click.ClickException(f"Not a directory: {root}")

    if db_path:
        db_file = Path(db_path).expanduser().resolve()
    elif path is None:
        # The bundled sample lives in read-only site-packages; keep its graph file out of there.
        import tempfile
        db_file = Path(tempfile.gettempdir()) / "auryn-quickstart" / "graph.db"
    else:
        db_file = root / ".auryn" / "graph.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)

    config = FalkorDBConfig(embedded=True, db_path=str(db_file), graph_name=graph_name)
    try:
        client = connect_client(config)  # may auto-install falkordblite on first run
    except ImportError as e:  # auto-install disabled/failed -> clean CLI error, not a traceback
        raise click.ClickException(str(e)) from e
    click.echo(f"Embedded FalkorDB (serverless) at {db_file}")

    writer = GraphWriter(client.select_graph(graph_name))
    deep = "inline" if deep == "async" else deep
    try:
        # Surface a failed `--deep background` pass too (warn only -- quickstart goes on to serve the
        # graph rather than exit non-zero like the ingest/sync commands do). See #857.
        with _surfaced_background_deep() as bg:
            report = ingest.ingest_directory(
                writer, str(root), project_name=project_name,
                # Serverless/embedded DB lives in THIS process -- a detached daemon (deep=async /
                # background embed) couldn't reach it, so deepen AND embed inline here rather than
                # enqueuing a job that would find nothing. The vector pass is deferred to the thread
                # below, so the viewer opens on the built graph without waiting for it.
                deep=deep,
                embed="inline", defer_embed=True,
                include_dirs=include_dirs, exclude_dirs=exclude_dirs,
                include_suffixes=include_suffixes, exclude_suffixes=exclude_suffixes,
            )
    except ValueError as e:  # nothing ingestable / bad path -> clean CLI error
        raise click.ClickException(str(e)) from e
    _echo_ingest_report(report, background_failures=bg["failed"])

    # Embed on a thread of this process (the only one that can reach the embedded DB) while the
    # viewer serves. Until the vector index exists, the viewer's semantic search returns keyword
    # matches only. Stopping the viewer stops the pass; the next run embeds what is left.
    import threading
    threading.Thread(target=ingest.embed_after_ingest, args=(writer, deep, "inline"),
                     name="quickstart-embed", daemon=True).start()

    url = f"http://{host}:{port}"
    click.echo(f"Serving graph viewer on {url}  (graph: {graph_name})")
    # Launch the browser just before app.run() blocks; the SPA fetches once the server is
    # up (a fraction of a second later) -- a refresh covers the rare bind race.
    if not no_open:
        click.launch(url)
    create_app(client, host).run(host=host, port=port)


@cli.command("enrich")
@click.argument("path")
@click.option("--only", "only", multiple=True,
              help="Run only the named enrichment(s), repeatable (e.g. --only grpc-contract). Default: all registered.")
@click.option("--skip", "skip", multiple=True,
              help="Skip the named enrichment(s), repeatable. Applied after --only.")
@click.option("--host", default=None, help="FalkorDB host. Default: the configured backend (local starts on demand).")
@click.option("--port", default=None, type=int, help="FalkorDB port (only with --host).")
@click.option("--username", default=None, help="FalkorDB username, if auth is enabled.")
@click.option("--password", default=None, help="FalkorDB password, if auth is enabled.")
@click.option("--ssl", is_flag=True, default=False, help="Connect to FalkorDB over TLS.")
@click.option("--graph-name", "graph_name", default=None,
              help="Target graph. Default: the per-directory name (same as `ingest dir` for this PATH).")
def enrich(path: str, only: tuple[str, ...], skip: tuple[str, ...], host: str | None, port: int | None,
           username: str | None, password: str | None, ssl: bool, graph_name: str | None) -> None:
    """Run post-ingestion enrichment passes over an already-ingested graph.

    Enrichments (e.g. the gRPC/Protobuf contract seam) read any input they need from
    PATH and synthesize derived edges onto the graph the language/DB ingestors already
    populated -- so run this AFTER `run sql`/`run oracle` and `ingest`.

    Unlike the automatic pass at the tail of `ingest`, this reads PATH *unfiltered*: it
    still finds its input (e.g. a `.proto` contract) even when you excluded that
    file's extension from `ingest` (e.g. --exclude-ext .proto). Each enrichment is
    idempotent -- it recomputes its own layer, so re-running is safe."""
    import dataclasses
    from pathlib import Path

    from auryn.core.local_source import LocalDirectorySource, WorkingTreeSource
    from auryn.core.project import default_graph_name, resolve_project_root
    from auryn.core.registry import discover_graph_enrichments

    root = Path(path).expanduser()
    if not root.is_dir():
        raise click.ClickException(f"Not a directory: {root}")

    enrichments = discover_graph_enrichments()
    unknown = [n for n in (*only, *skip) if n not in enrichments]
    if unknown:
        available = ", ".join(sorted(enrichments)) or "(none registered)"
        raise click.ClickException(f"unknown enrichment(s): {', '.join(unknown)}. Available: {available}")
    if only:
        enrichments = {n: enrichments[n] for n in only}
    if skip:
        enrichments = {n: e for n, e in enrichments.items() if n not in set(skip)}
    if not enrichments:
        raise click.ClickException("no enrichments are registered (is the providing plugin installed?)")

    graph = graph_name or default_graph_name(resolve_project_root(path))
    config = dataclasses.replace(_resolve_connection(host, port, username, password, ssl), graph_name=graph)
    writer = GraphWriter(connect(config))

    # Deliberately no file_filter: an enrichment targets a specific known file, so the
    # `ingest` language suffix filter (which may have excluded that file's extension) must
    # not hide it here -- that's the whole reason this is a separate command.
    source = WorkingTreeSource(root) if WorkingTreeSource.is_git_worktree(root) else LocalDirectorySource(root)
    target_sha = source.tree_sha()

    ran_any = False
    # in run order, as after an ingest (registry.select_enrichments): a stitch may read what an earlier
    # one wrote (the message-bus stitch keeps the pairs the HTTP and GraphQL stitches link)
    for name, enrichment in sorted(enrichments.items(), key=lambda item: (item[1].order, item[0])):
        report = enrichment.run(writer, source, target_sha)
        if report is None:
            click.echo(f"{name}: nothing to do (its input file was not found under {root})")
        else:
            click.echo(f"{name}: {report}")
            ran_any = True
    if not ran_any:
        click.echo("No enrichment produced changes.", err=True)


_HOOK_TEMPLATE = '''"""{name} -- an Auryn post hook.

Runs after ingestion (full AND incremental resync); reads the finished graph and synthesizes
derived nodes/edges. MUST be idempotent: delete your own layer first so re-running is a no-op.
Auto-discovered from ~/.auryn/hooks/ -- no install needed. Toggle with `auryn hooks`.
"""
from auryn.core.graph_model import GraphEdge, GraphNode  # noqa: F401

NAME = "{name}"     # the hook's registered name (what `auryn hooks enable/disable` takes)
# ORDER = 100       # optional; hooks run in ascending order (default 100)


def run(writer, repo, target_sha):
    # 1) clear this hook's own layer (idempotency), e.g.:
    #    writer.query("MATCH ()-[r:MY_EDGE]->() DELETE r")
    # 2) read what the language ingestors produced, e.g.:
    #    rows = writer.ro_query("MATCH (f:Function) RETURN f.id").result_set
    # 3) synthesize + merge, e.g.:
    #    writer.merge_edges([GraphEdge("MY_EDGE", "Function", {{"id": a}},
    #                                  "Function", {{"id": b}}) for a, b in ...])
    return {{"note": "TODO: implement {name}"}}
'''


@click.group("hook")
def hook_group() -> None:
    """Agent hooks -- run by the agent (registered by `auryn install`), not by hand."""


@hook_group.command("session-start")
@click.option("--agent", type=click.Choice(["codex", "copilot", "cursor"]), default=None,
              help="The agent running the hook, when it isn't Claude Code.")
def hook_session_start(agent) -> None:
    """SessionStart hook of Claude Code, Codex, Copilot and Cursor: print a short rule naming the `ask` tool when this repo has
    a code graph; print nothing otherwise. Always exits 0."""
    from auryn.core.session_hook import main

    raise SystemExit(main(agent))


@hook_group.command("pre-tool-use")
@click.option("--agent", type=click.Choice(HOOK_AGENTS), default=None,
              help="The agent running the hook, when it isn't Claude Code.")
def hook_pre_tool_use(agent) -> None:
    """PreToolUse hook of Claude Code, Codex, Copilot and Cursor: on an agent's first Grep/Glob/grep/rg/find that names a symbol
    or file in this repo's graph, add a one-line pointer to `ask`. Never blocks; always exits 0."""
    from auryn.core.nudge_hook import main

    raise SystemExit(main(agent))


@click.group("hooks")
def hooks_group() -> None:
    """List and toggle post-ingestion hooks (graph enrichments).

    Hooks run after every ingest AND every incremental resync. Author one as a drop-in file with
    `auryn hooks new` (lands in ~/.auryn/hooks/), or ship one as an `auryn.enrichments`
    plugin. Disabling persists to config.toml -- install-wide, or per-repo with --repo."""


@hooks_group.command("list")
@click.option("--repo", "repo", default=None, help="Show enabled/disabled as it applies to this repo's working dir.")
def hooks_list(repo: str | None) -> None:
    """Show registered post hooks: name, phase, run order, source (plugin|local), and state."""
    from auryn.core.app_config import effective_disabled_hooks
    from auryn.core.project import resolve_project_root
    from auryn.core.registry import discover_graph_enrichments, local_hook_errors

    hooks = discover_graph_enrichments()
    local_dir = str(resolve_project_root(repo)) if repo else None
    disabled = effective_disabled_hooks(local_dir)
    errors = local_hook_errors()
    if not hooks and not errors:
        click.echo("No hooks registered. Author one with: auryn hooks new <name>")
        return
    width = max((len(n) for n in hooks), default=4)
    for name, h in sorted(hooks.items(), key=lambda kv: (kv[1].order, kv[0])):
        state = "disabled" if name in disabled else "enabled"
        click.echo(f"  {name:<{width}}  {h.phase:<4}  order={h.order:<5} {h.source:<6}  {state}")
    for stem, err in sorted(errors.items()):
        click.echo(f"  {stem}: BROKEN -- {err}", err=True)


@hooks_group.command("new")
@click.argument("name")
@click.option("--force", is_flag=True, default=False, help="Overwrite an existing hook file of the same name.")
def hooks_new(name: str, force: bool) -> None:
    """Scaffold a new local hook at ~/.auryn/hooks/<name>.py from a starter template."""
    from auryn.core.home import hooks_dir

    stem = name.replace("-", "_")
    d = hooks_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{stem}.py"
    if path.exists() and not force:
        raise click.ClickException(f"{path} already exists (use --force to overwrite)")
    path.write_text(_HOOK_TEMPLATE.format(name=name))
    click.echo(f"Created {path} (hook name: {name!r})\nEdit run(), then verify with: auryn hooks list")


@hooks_group.command("disable")
@click.argument("name")
@click.option("--repo", "repo", default=None, help="Scope to this repo's working dir; default: install-wide.")
def hooks_disable(name: str, repo: str | None) -> None:
    """Stop a hook from running, on every ingest/resync (install-wide, or for --repo only)."""
    _toggle_hook(name, disabled=True, repo=repo)


@hooks_group.command("enable")
@click.argument("name")
@click.option("--repo", "repo", default=None, help="Scope to this repo's working dir; default: install-wide.")
def hooks_enable(name: str, repo: str | None) -> None:
    """Re-enable a previously disabled hook (install-wide, or for --repo only)."""
    _toggle_hook(name, disabled=False, repo=repo)


def _toggle_hook(name: str, *, disabled: bool, repo: str | None) -> None:
    from auryn.core.app_config import set_hook_disabled
    from auryn.core.project import resolve_project_root
    from auryn.core.registry import discover_graph_enrichments

    # Validate on disable (typo-catch); on enable, allow removing a stale name whose plugin is
    # no longer installed.
    if disabled and name not in discover_graph_enrichments():
        avail = ", ".join(sorted(discover_graph_enrichments())) or "(none registered)"
        raise click.ClickException(f"unknown hook {name!r}. Available: {avail}")
    local_dir = str(resolve_project_root(repo)) if repo else None
    set_hook_disabled(name, disabled, local_dir=local_dir)
    scope = f"repo {local_dir}" if local_dir else "install-wide"
    click.echo(f"{'Disabled' if disabled else 'Enabled'} hook {name!r} ({scope}).")


# ── embedder: the built-in local model, or the user's own embedding API ─────────────────────
@click.group("embedder")
def embedder_group() -> None:
    """Choose what makes the embeddings behind semantic search: the built-in local model, or your
    own embedding API (OpenAI, Ollama, vLLM, LM Studio, Hugging Face TEI, a LiteLLM proxy -- anything
    that answers `POST <url>/embeddings`). The choice is saved in ~/.auryn/config.toml, which every
    Auryn process reads: the CLI, the MCP server, the background embedder and the hooks."""


@embedder_group.command("set")
@click.option("--url", required=True, help="The API's base URL, e.g. http://localhost:11434/v1 or https://api.openai.com/v1.")
@click.option("--model", required=True, help="The model name the API expects, e.g. nomic-embed-text or text-embedding-3-small.")
@click.option("--api-key-env", default=None,
              help="NAME of the environment variable that holds the API key (the key itself is never saved).")
@click.option("--query-prefix", default="", help="Text put before each search question (some models need one, e.g. 'search_query: ').")
@click.option("--document-prefix", default="", help="Text put before each piece of code embedded (e.g. 'search_document: ').")
@click.option("--reembed/--no-reembed", default=None,
              help="Re-embed graphs built with another model now. Default: ask.")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="Don't ask: allow sending code to a remote API, and re-embed unless --no-reembed.")
@_conn_options
def embedder_set(url, model, api_key_env, query_prefix, document_prefix, reembed, yes,
                 host, port, username, password, ssl) -> None:
    """Use your own embedding API. Tests it with one call before saving anything, and asks before
    code leaves this machine."""
    import time
    from urllib.parse import urlsplit

    from auryn.core.app_config import EmbedEndpoint, endpoint_url_problem, set_embed_endpoint
    from auryn.core.embeddings import configured_model
    from auryn.core.embeddings.http import EmbeddingAPIError, HttpEmbedder, endpoint_host, is_local_url, redact_url
    from auryn.core.home import config_path

    if not model.strip():
        raise click.ClickException("--model is empty. Nothing was saved.")
    problem = endpoint_url_problem(url) if url.strip() else "it is empty"
    if problem:
        raise click.ClickException(f"--url {redact_url(url)!r}: {problem}. Nothing was saved.")
    endpoint = EmbedEndpoint(url=url.strip(), model=model.strip(), api_key_env=(api_key_env or "").strip() or None,
                             query_prefix=query_prefix, document_prefix=document_prefix)
    # Warn and ask before the test call: it already sends a code sample and the key.
    where = endpoint_host(endpoint.url)
    if is_local_url(endpoint.url):
        click.echo("Local server: your code stays on this machine.")
    elif not yes:
        click.confirm(
            f"Your code will be sent to {where} to make embeddings: every function, class and file "
            "Auryn embeds, and every change after this. Continue?", abort=True)
    if endpoint.api_key_env and not is_local_url(endpoint.url) and urlsplit(endpoint.url).scheme.lower() == "http":
        click.secho(f"Warning: {where} is plain http://, so the API key in ${endpoint.api_key_env} crosses the "
                    "network unencrypted, readable by anyone who can see that traffic. Use https:// unless "
                    "this network is trusted.", fg="yellow", err=True)
    if endpoint.api_key_env:
        click.echo(f"The key is read from ${endpoint.api_key_env} by every Auryn process. The MCP server your "
                   "agent starts, the background embedder and the git hooks need it in their environment too.")

    probe = HttpEmbedder(endpoint, timeout=30.0, max_retries=0)
    click.echo(f"Testing {endpoint.model} at {redact_url(endpoint.url)} ...")
    started = time.monotonic()
    try:
        probe.embed(["def greet(name):\n    return f'hello {name}'"])
    except EmbeddingAPIError as exc:
        raise click.ClickException(f"{exc}. Nothing was saved.") from None
    ms = round((time.monotonic() - started) * 1000)
    click.echo(f"Connected: {endpoint.model}, {probe.dim} dimensions, {ms} ms per call.")

    set_embed_endpoint(dataclasses.replace(endpoint, dim=probe.dim))
    click.echo(f"Saved to {config_path()}.")
    override = configured_model()
    if override:
        # get_embedder() puts AURYN_EMBED_MODEL first, so this API is not used here yet. Re-embedding
        # graphs with it now would leave them mismatched with every search run under the override.
        click.echo(f"AURYN_EMBED_MODEL={override} is set in this environment and takes precedence: Auryn "
                   "processes that see it keep using that local model. Unset it there, then run "
                   "`auryn embedder set` again (or `auryn embed --reembed`) to move graphs to this API.")
        return
    _offer_reembed(HttpEmbedder(dataclasses.replace(endpoint, dim=probe.dim)), reembed, yes,
                   host, port, username, password, ssl)


@embedder_group.command("reset")
@click.option("--reembed/--no-reembed", default=None, help="Re-embed graphs built with another model now. Default: ask.")
@click.option("--yes", "-y", is_flag=True, default=False, help="Don't ask: re-embed unless --no-reembed.")
@_conn_options
def embedder_reset(reembed, yes, host, port, username, password, ssl) -> None:
    """Go back to the built-in local model."""
    from auryn.core.app_config import load_config, set_embed_endpoint
    from auryn.core.embeddings import configured_model, get_embedder

    if load_config().embed_endpoint is None:
        override = configured_model()
        click.echo(f"No embedding API is configured; embeddings use {override} (from AURYN_EMBED_MODEL in this "
                   "environment)." if override else "Already using the built-in model.")
        return
    set_embed_endpoint(None)
    embedder = get_embedder()
    source = " (from AURYN_EMBED_MODEL in this environment)" if configured_model() else ""
    click.echo(f"Removed the embedding API. Embeddings now use {embedder.model_id}{source}.")
    _offer_reembed(embedder, reembed, yes, host, port, username, password, ssl)


@embedder_group.command("show")
def embedder_show() -> None:
    """Show which embedder Auryn uses, and where that comes from."""
    from auryn.core.embeddings import DEFAULT_LOCAL_MODEL, configured_endpoint, configured_model
    from auryn.core.embeddings.http import redact_url

    override = configured_model()
    endpoint = configured_endpoint()
    if override:
        click.echo(f"Local model {override} (from AURYN_EMBED_MODEL in this environment).")
        if endpoint is not None:
            click.echo(f"  It overrides the embedding API in config.toml ({endpoint.model} at {redact_url(endpoint.url)}).")
        return
    if endpoint is None:
        click.echo(f"Built-in local model {DEFAULT_LOCAL_MODEL}. Use `auryn embedder set` for your own API.")
        return
    click.echo(f"Embedding API: {endpoint.model} at {redact_url(endpoint.url)}")
    click.echo(f"  dimensions: {endpoint.dim or 'not known yet'}")
    if endpoint.api_key_env:
        import os

        state = "set" if os.environ.get(endpoint.api_key_env, "").strip() else "NOT set in this shell"
        click.echo(f"  API key: ${endpoint.api_key_env} ({state})")
    if endpoint.query_prefix or endpoint.document_prefix:
        click.echo(f"  prefixes: query {endpoint.query_prefix!r}, document {endpoint.document_prefix!r}")


def _offer_reembed(embedder, reembed, yes, host, port, username, password, ssl) -> None:
    """After the embedder changed: find the graphs whose vectors another model made, then re-embed
    them (asked, or as --reembed/--yes say), or print the command that does."""
    from auryn.core.embeddings.worker import model_conflict, reembed_all
    from auryn.core.lifecycle import list_ingested

    try:
        client = connect_client(_resolve_connection(host, port, username, password, ssl))
        stale = []
        for info in list_ingested(client):
            writer = GraphWriter(client.select_graph(info.graph_name))
            if model_conflict(writer, embedder):
                stale.append((info.graph_name, writer))
    except Exception as exc:  # noqa: BLE001 -- the setting is saved; the graph check is a courtesy
        click.echo(f"Could not check your graphs ({type(exc).__name__}: {exc}). Graphs embedded with another "
                   "model need `auryn embed --graph-name <graph> --reembed`, with the same connection options you used here.")
        return
    if not stale:
        return
    names = ", ".join(name for name, _ in stale)
    click.echo(f"{len(stale)} graph(s) were embedded with another model: {names}.")
    if reembed is None:
        reembed = True if yes else click.confirm(f"Re-embed them with {embedder.model_id} now?", default=True)
    if not reembed:
        click.echo("Semantic search on them stays off until you run, for each: "
                   "auryn embed --graph-name <graph> --reembed (with the same connection options you used here)")
        return
    for name, writer in stale:
        click.echo(f"Re-embedding {name} ...")
        try:
            stats = reembed_all(writer, embedder)
        except Exception as exc:  # noqa: BLE001 -- report and go on with the next graph
            click.secho(f"  failed: {exc}", fg="red")
            continue
        click.echo(f"  {stats.embedded} node(s) embedded.")


_attach_ingestor_commands()
cli.add_command(run)
cli.add_command(git_sync)
cli.add_command(ingest_group)
cli.add_command(hooks_group)
cli.add_command(hook_group)
cli.add_command(embedder_group)
