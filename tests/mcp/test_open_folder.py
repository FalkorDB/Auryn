"""An MCP server its client starts in the plugin's own folder (Google Antigravity does): each call
works on the folder the client says is open, and indexing sets up only the resync it may."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from types import SimpleNamespace

import git
import pytest
from click.testing import CliRunner
from mcp.client import Client
from mcp_types import ErrorData, ListRootsResult, Root

from auryn.cli import cli
from auryn.core.app_config import RepoRegistration, get_repo, register_repo
from auryn.core.project import default_graph_name, started_in_plugin_folder
from auryn.mcp.server import _uri_path, create_server


@pytest.fixture(autouse=True)
def _in_the_plugin_folder(monkeypatch, tmp_path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    for name in ("CLAUDE_PROJECT_DIR", "AURYN_GRAPH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PLUGIN_ROOT", str(plugin))
    monkeypatch.chdir(plugin)


@pytest.fixture
def repos(falkordb_connection, tmp_path):
    made = {}
    for name, body in {"one repo": "def charge(a):\n    return a\n",
                       "two": "def charge(b):\n    return b\n\n\ndef refund(b):\n    return charge(b)\n"}.items():
        root = tmp_path / name
        root.mkdir()
        (root / "pay.py").write_text(body)
        git.Repo.init(root).close()
        made[name] = root
    yield made
    held = set(falkordb_connection.list_graphs())
    for root in made.values():
        if default_graph_name(root) in held:
            falkordb_connection.select_graph(default_graph_name(root)).delete()


def _call(server, tool, args, *folders, mode="auto"):
    async def roots(_context):
        return ListRootsResult(roots=[Root(uri=f.as_uri()) for f in folders])

    async def run():
        async with Client(server, mode=mode, list_roots_callback=roots if folders else None) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(run())


def _follower(connection, graph, **kwargs):
    return create_server(connection, graph.name, follow_open_folder=True, **kwargs)


def _hooks(root):
    return [p.name for p in (root / ".git" / "hooks").iterdir() if p.suffix != ".sample"]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_each_open_folder_has_its_own_graph(falkordb_connection, graph, repos, mode):
    server = _follower(falkordb_connection, graph)
    for root in repos.values():
        done = _call(server, "index_repository", {"deep": "off"}, root, mode=mode)
        assert not done.is_error, done.content
        assert done.structured_content["graph"] == default_graph_name(root)
        assert done.structured_content["repo_uri"] == str(root)

    one, two = (
        [r["id"] for r in _call(server, "locate", {"name": "charge", "format": "json"}, root, mode=mode)
         .structured_content["results"]] for root in repos.values())
    assert len(one) == len(two) == 1 and one != two
    assert not graph.query("MATCH (n) RETURN n").result_set  # nothing went to the plugin folder's graph


def test_a_folder_indexed_into_a_named_graph_keeps_it(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph)
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, root)
    assert _call(server, "auryn_status", {}, root).structured_content["graph"] == graph.name


def test_use_graph_wins_over_the_open_folder(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all")
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, repos["one repo"])
    _call(server, "use_graph", {"name": graph.name}, root)
    assert _call(server, "auryn_status", {}, root).structured_content["graph"] == graph.name
    # ... for that folder only: the server may be serving other projects too
    other = _call(server, "index_repository", {"deep": "off"}, repos["one repo"]).structured_content
    assert other["graph"] == graph.name  # registered there above
    fresh = root.parent / "fresh"
    fresh.mkdir()
    assert _call(server, "auryn_status", {}, fresh).structured_content["graph"] == default_graph_name(fresh)


def test_an_open_subfolder_indexed_into_a_named_graph_keeps_it(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph)
    part = repos["two"] / "part"
    part.mkdir()
    (part / "a.py").write_text("def a():\n    return 1\n")
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, part)
    assert _call(server, "auryn_status", {}, part).structured_content["graph"] == graph.name


def test_with_no_open_folder_it_asks_for_a_path_and_never_indexes_the_plugin(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all")
    assert not _call(server, "list_graphs", {}).is_error
    for tool, args in (("index_repository", {}), ("locate", {"name": "charge"})):
        refused = _call(server, tool, args)
        assert refused.is_error and "no project folder" in refused.content[0].text
    root = repos["two"]
    done = _call(server, "index_repository", {"path": str(root), "deep": "off"}).structured_content
    assert done["graph"] == default_graph_name(root)
    found = _call(server, "locate", {"name": "refund", "graph": done["graph"]})
    assert "refund" in found.content[0].text


def test_the_open_folder_is_not_an_argument_the_agent_sees(falkordb_connection, graph):
    async def schemas(server):
        async with Client(server) as client:
            return {t.name: t.input_schema for t in (await client.list_tools()).tools}

    assert asyncio.run(schemas(_follower(falkordb_connection, graph))) == \
        asyncio.run(schemas(create_server(falkordb_connection, graph.name)))


def test_only_a_server_started_in_the_plugin_folder_follows(monkeypatch, tmp_path):
    assert started_in_plugin_folder()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    assert not started_in_plugin_folder()
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    monkeypatch.chdir(tmp_path)  # a client that starts plugin servers in the project
    assert not started_in_plugin_folder()
    monkeypatch.delenv("PLUGIN_ROOT")
    assert not started_in_plugin_folder()


def test_resync_manual_adds_no_git_hooks_and_a_reindex_remembers_it(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph)
    root = repos["two"]
    for args in ({"resync": "manual"}, {}):
        done = _call(server, "index_repository", {"deep": "off", **args}, root).structured_content
        assert done["resync"]["trigger"] == "manual"
        assert _hooks(root) == []


def test_a_servers_own_resync_default_adds_hooks_only_when_asked(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, resync="manual")
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off"}, root)
    assert _hooks(root) == []
    for args in ({"resync": "commit"}, {}):  # the user said yes, and is not asked again
        done = _call(server, "index_repository", {"deep": "off", **args}, root).structured_content
        assert done["resync"]["trigger"] == "commit"
        assert "post-commit" in _hooks(root)


def test_a_repo_already_kept_fresh_stays_so(falkordb_connection, graph, repos):
    root = repos["two"]
    _call(_follower(falkordb_connection, graph), "index_repository", {"deep": "off"}, root)  # install default: commit
    again = _call(_follower(falkordb_connection, graph, resync="manual"), "index_repository", {"deep": "off"}, root)
    assert again.structured_content["resync"]["trigger"] == "commit"
    assert get_repo(str(root)).trigger is None


def test_an_unknown_resync_is_refused_before_indexing(falkordb_connection, graph, repos):
    root = repos["two"]
    refused = _call(_follower(falkordb_connection, graph), "index_repository", {"resync": "never"}, root)
    assert refused.is_error and "resync" in refused.content[0].text
    assert get_repo(str(root)) is None


def test_ingest_repository_of_the_open_checkout_adds_no_hooks_either(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    root = repos["two"]
    git.Repo(root).git.add(A=True)
    git.Repo(root).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    done = _call(server, "ingest_repository", {"repo_uri": ".", "deep": "off"}, root)
    assert not done.is_error, done.content
    assert done.structured_content["resync"]["trigger"] == "manual"
    assert _hooks(root) == []


def test_ingest_repository_never_takes_the_plugins_own_folder(falkordb_connection, graph, repos, tmp_path):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    plugin = tmp_path / "plugin"
    for root in (plugin, plugin / "child"):  # a relative path must not be read from here
        root.mkdir(exist_ok=True)
        (root / "own.py").write_text("def plugins_own():\n    return 1\n")
        with git.Repo.init(root) as repo:
            repo.git.add("own.py")
            repo.git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    refused = _call(server, "ingest_repository", {"repo_uri": ".", "graph": graph.name, "deep": "off"})
    assert refused.is_error and "no project folder" in refused.content[0].text
    missing = _call(server, "ingest_repository", {"repo_uri": "child", "graph": graph.name, "deep": "off"}, repos["two"])
    assert missing.is_error
    assert not graph.query("MATCH (n) RETURN n").result_set


@pytest.mark.parametrize("uri", ["https://127.0.0.1/a/b.git", "ssh://git@127.0.0.1/a/b.git", "git@127.0.0.1:a/b.git"])
def test_a_remote_repository_needs_no_open_folder(falkordb_connection, graph, uri):
    server = _follower(falkordb_connection, graph, tools="all")
    refused = _call(server, "ingest_repository", {"repo_uri": uri, "graph": graph.name, "deep": "off"})
    # a private host, so the remote guard answers: the address reached it as it was given
    assert refused.is_error and "no project folder" not in refused.content[0].text
    assert "127.0.0.1" in refused.content[0].text


def test_use_graph_without_an_open_folder_is_refused(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all")
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, repos["two"])
    refused = _call(server, "use_graph", {"name": graph.name})
    assert refused.is_error and "graph=" in refused.content[0].text
    # so another session without a folder is not sent to that graph
    assert _call(server, "locate", {"name": "charge"}).is_error


def test_a_file_uri_becomes_this_systems_path():
    for host in ("", "localhost"):
        assert _uri_path(f"file://{host}/share/a%20project") == str(Path("/share/a project"))
    # a network share on Windows; elsewhere another machine's folder has no local path
    share = "\\\\fileserver\\share\\project" if os.name == "nt" else None
    assert _uri_path("file://fileserver/share/project") == share
    assert _uri_path("https://example.com/share/project") is None


def test_with_several_open_folders_it_asks_which_one(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    both = list(repos.values())
    for tool, args in (("locate", {"name": "charge"}), ("index_repository", {}), ("ingest_repository", {"repo_uri": "."})):
        refused = _call(server, tool, args, *both)
        assert refused.is_error
        for root in both:  # what to pass instead
            assert str(root) in refused.content[0].text and default_graph_name(root) in refused.content[0].text
    assert get_repo(str(both[0])) is get_repo(str(both[1])) is None

    for root in both:
        done = _call(server, "index_repository", {"path": str(root), "deep": "off"}, *both).structured_content
        assert done["graph"] == default_graph_name(root)
    found = _call(server, "locate", {"name": "refund", "graph": default_graph_name(repos["two"])}, *both)
    assert "refund" in found.content[0].text
    assert _call(server, "use_graph", {"name": default_graph_name(repos["two"])}, *both).is_error
    assert not _call(server, "list_graphs", {}, *both).is_error


def test_a_named_graph_says_which_open_folders_changes_to_read(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    root, both = repos["two"], list(repos.values())
    git.Repo(root).git.add(A=True)
    git.Repo(root).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    _call(server, "index_repository", {"path": str(root), "deep": "off"}, *both)
    (root / "pay.py").write_text((root / "pay.py").read_text().replace("return b", "return b + 1"))
    assert _call(server, "impact_of_diff", {}, *both).is_error
    done = _call(server, "impact_of_diff", {"graph": default_graph_name(root)}, *both)
    assert not done.is_error, done.content
    assert "charge" in str(done.structured_content["changed_symbols"])


def test_a_folder_reported_twice_is_one_folder(falkordb_connection, graph, repos):
    root = repos["two"]
    status = _call(_follower(falkordb_connection, graph), "auryn_status", {}, root, root)
    assert status.structured_content["graph"] == default_graph_name(root)


def test_a_graph_the_user_named_is_the_default_and_paths_still_follow(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, fixed_graph=True)
    refused = _call(server, "index_repository", {"deep": "off"})
    assert refused.is_error and "no project folder" in refused.content[0].text  # not the plugin's own folder
    assert _call(server, "index_repository", {"deep": "off"}, *repos.values()).is_error
    done = _call(server, "index_repository", {"deep": "off"}, repos["two"]).structured_content
    assert done["graph"] == graph.name and done["repo_uri"] == str(repos["two"])
    assert "refund" in _call(server, "locate", {"name": "refund"}).content[0].text


@pytest.mark.parametrize("args, env, fixed", [([], None, False), (["--graph-name", "g"], None, True), ([], "g", True)])
def test_the_command_follows_the_open_folder_even_with_a_named_graph(monkeypatch, args, env, fixed):
    made = {}
    monkeypatch.setattr("auryn.mcp.server.create_server", lambda *a, **kw: made.update(kw) or SimpleNamespace(run=str))
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: None)
    if env:
        monkeypatch.setenv("AURYN_GRAPH", env)
    done = CliRunner().invoke(cli, ["mcp", *args])
    assert done.exit_code == 0, done.output
    assert (made["follow_open_folder"], made["fixed_graph"]) == (True, fixed)


def test_an_index_that_waited_keeps_the_choice_made_meanwhile(falkordb_connection, graph, repos, monkeypatch):
    root = repos["two"]
    kept_in_turn = []

    @contextlib.contextmanager
    def another_index_first(*_args, **_kwargs):
        register_repo(RepoRegistration(local_dir=str(root), graph_name=default_graph_name(root), trigger="manual"))
        yield True
        kept_in_turn.append(get_repo(str(root)).trigger)

    register_repo(RepoRegistration(local_dir=str(root), graph_name=default_graph_name(root)))  # the install default
    monkeypatch.setattr("auryn.mcp.server.sync_lock", another_index_first)
    monkeypatch.setattr("auryn.core.watcher.ensure_watcher", lambda: True)  # starts no process here
    server = _follower(falkordb_connection, graph)
    done = _call(server, "index_repository", {"deep": "off"}, root).structured_content
    assert done["resync"]["trigger"] == "manual" and _hooks(root) == []
    _call(server, "index_repository", {"deep": "off", "resync": "save"}, root)
    assert kept_in_turn == ["manual", "save"]  # written before the next index gets its turn


def test_an_index_that_waited_uses_the_graph_chosen_meanwhile(falkordb_connection, graph, repos, monkeypatch):
    root = repos["two"]

    @contextlib.contextmanager
    def another_index_first(*_args, **_kwargs):  # it put this repo into a named graph
        register_repo(RepoRegistration(local_dir=str(root), graph_name=graph.name))
        yield True

    register_repo(RepoRegistration(local_dir=str(root), graph_name=default_graph_name(root)))
    monkeypatch.setattr("auryn.mcp.server.sync_lock", another_index_first)
    server = _follower(falkordb_connection, graph, resync="manual")
    for args, folders in (({}, [root]), ({"path": str(root)}, list(repos.values()))):
        done = _call(server, "index_repository", {"deep": "off", **args}, *folders).structured_content
        assert done["graph"] == graph.name
        assert get_repo(str(root)).graph_name == graph.name
    assert default_graph_name(root) not in falkordb_connection.list_graphs()


def test_ingest_repository_of_a_full_path_uses_that_repos_graph(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    root = repos["two"]
    git.Repo(root).git.add(A=True)
    git.Repo(root).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    for folders in ([], list(repos.values())):
        done = _call(server, "ingest_repository", {"repo_uri": str(root), "deep": "off"}, *folders)
        assert not done.is_error, done.content
        assert done.structured_content["graph"] == default_graph_name(root)


def test_a_client_that_fails_to_list_its_folders_can_still_name_a_target(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, resync="manual")
    root = repos["two"]

    async def broken(_context):
        return ErrorData(code=-32603, message="no roots today")

    async def run(tool, args):
        async with Client(server, mode="legacy", list_roots_callback=broken) as client:
            return await client.call_tool(tool, args)

    refused = asyncio.run(run("locate", {"name": "charge"}))
    assert refused.is_error and "no project folder" in refused.content[0].text
    done = asyncio.run(run("index_repository", {"path": str(root), "deep": "off"}))
    assert not done.is_error and done.structured_content["graph"] == default_graph_name(root)


@pytest.mark.parametrize("tool, arg", [("index_repository", "path"), ("ingest_repository", "repo_uri")])
def test_a_repo_outside_the_open_folder_goes_to_its_own_graph(falkordb_connection, graph, repos, tool, arg):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    here, other = repos["one repo"], repos["two"]
    git.Repo(other).git.add(A=True)
    git.Repo(other).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    done = _call(server, tool, {arg: str(other), "deep": "off"}, here)
    assert not done.is_error, done.content
    assert done.structured_content["graph"] == default_graph_name(other)
    _call(server, "index_repository", {"path": str(other), "deep": "off", "graph": graph.name}, other)
    again = _call(server, tool, {arg: str(other), "deep": "off"}, here).structured_content
    assert again["graph"] == get_repo(str(other)).graph_name == graph.name  # the one it was put in, kept
    # a graph the user chose for the session takes both
    _call(server, "use_graph", {"name": default_graph_name(other)}, here)
    chosen = _call(server, tool, {arg: str(other), "deep": "off"}, here).structured_content
    assert chosen["graph"] == default_graph_name(other)


def test_a_part_of_the_open_folder_goes_to_the_folders_graph(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, resync="manual")
    root = repos["two"]
    for name in ("part", "own"):
        (root / name).mkdir()
        (root / name / "a.py").write_text("def a():\n    return 1\n")
    part = _call(server, "index_repository", {"path": "part", "deep": "off"}, root).structured_content
    assert part["graph"] == default_graph_name(root)
    # ... unless it was indexed into a graph of its own
    register_repo(RepoRegistration(local_dir=str(root / "own"), graph_name=graph.name))
    own = _call(server, "index_repository", {"path": "own", "deep": "off"}, root).structured_content
    assert own["graph"] == graph.name


def test_a_graph_chosen_for_a_folder_is_kept_when_several_are_open(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, tools="all", resync="manual")
    root = repos["two"]
    _call(server, "index_repository", {"deep": "off", "graph": graph.name}, repos["one repo"])
    _call(server, "use_graph", {"name": graph.name}, root)
    done = _call(server, "index_repository", {"path": str(root), "deep": "off"}, *repos.values()).structured_content
    assert done["graph"] == graph.name


def test_a_part_goes_to_the_open_folder_around_it_whatever_else_is_open(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, resync="manual")
    root, part = repos["two"], repos["two"] / "part"
    part.mkdir()
    (part / "a.py").write_text("def a():\n    return 1\n")
    done = _call(server, "index_repository", {"path": str(part), "deep": "off"}, repos["one repo"], root)
    assert done.structured_content["graph"] == default_graph_name(root)


def test_a_repo_inside_the_open_folder_is_a_project_of_its_own(falkordb_connection, graph, repos):
    server = _follower(falkordb_connection, graph, resync="manual")
    root = repos["two"]
    done = _call(server, "index_repository", {"path": root.name, "deep": "off"}, root.parent).structured_content
    assert done["graph"] == default_graph_name(root)


def test_a_local_ingest_repository_takes_its_turn_too(falkordb_connection, graph, repos, monkeypatch):
    root = repos["two"]
    git.Repo(root).git.add(A=True)
    git.Repo(root).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])
    registered_in_turn = []

    @contextlib.contextmanager
    def another_index_first(local_dir, **_kwargs):
        assert Path(local_dir) == root
        register_repo(RepoRegistration(local_dir=str(root), graph_name=graph.name, trigger="manual"))
        yield True
        registered_in_turn.append(get_repo(str(root)))

    register_repo(RepoRegistration(local_dir=str(root), graph_name=default_graph_name(root)))
    monkeypatch.setattr("auryn.mcp.server.sync_lock", another_index_first)
    server = _follower(falkordb_connection, graph, tools="all")
    done = _call(server, "ingest_repository", {"repo_uri": ".", "deep": "off"}, root).structured_content
    assert (done["graph"], done["resync"]["trigger"]) == (graph.name, "manual")
    assert [(r.graph_name, r.trigger) for r in registered_in_turn] == [(graph.name, "manual")]
    assert _hooks(root) == []


def test_a_local_ingest_repository_embeds_after_its_turn(falkordb_connection, graph, repos, monkeypatch):
    root, events = repos["two"], []
    git.Repo(root).git.add(A=True)
    git.Repo(root).git.execute(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"])

    @contextlib.contextmanager
    def turn(*_args, **_kwargs):
        yield True
        events.append("turn over")

    def embed(_writer, _deep, embed=None, *, lexical=True):
        if embed != "off":  # "off" builds the text index only
            events.append(("vectors", embed))
        return True

    monkeypatch.setattr("auryn.mcp.server.sync_lock", turn)
    monkeypatch.setattr("auryn.core.ingest._maybe_embed", embed)
    server = _follower(falkordb_connection, graph, tools="all", resync="manual", embed="inline")
    done = _call(server, "ingest_repository", {"repo_uri": ".", "deep": "off"}, root)
    assert not done.is_error, done.content
    assert events == ["turn over", ("vectors", "inline")]
