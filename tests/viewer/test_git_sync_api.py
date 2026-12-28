"""Integration test for the viewer's one write-capable endpoint (POST .../git-sync)
-- every other endpoint in tests/viewer/test_api.py stays exactly as read-only as
it was before this feature."""

from __future__ import annotations

import git
import pytest

from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphNode
from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync
from auryn.viewer.app import create_app

_WIDGET_CS = """
namespace Acme
{
    public class Widget
    {
        public int Id { get; set; }
    }
}
"""

_CONTROLLER_CS = """
using Microsoft.AspNetCore.Mvc;

namespace Acme
{
    [ApiController]
    [Route("api/[controller]")]
    public class WidgetsController : ControllerBase
    {
        [HttpGet]
        public Widget GetOne()
        {
            return new Widget();
        }
    }
}
"""


@pytest.fixture
def origin_repo(tmp_path):
    origin_path = tmp_path / "origin"
    repo = git.Repo.init(str(origin_path), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")

    (origin_path / "src").mkdir()
    (origin_path / "src" / "Widget.cs").write_text(_WIDGET_CS)
    repo.index.add(["src/Widget.cs"])
    first_commit = repo.index.commit("plain Widget class").hexsha

    (origin_path / "src" / "WidgetsController.cs").write_text(_CONTROLLER_CS)
    repo.index.add(["src/WidgetsController.cs"])
    second_commit = repo.index.commit("add endpoint returning Widget").hexsha

    return origin_path, first_commit, second_commit


def _seeded_client(origin_repo, graph, falkordb_connection, tmp_path):
    origin_path, first_commit, second_commit = origin_repo
    config = GitCSharpProjectConfig(repo_uri=str(origin_path), project_name="Widgets", workers=1)
    sync(GraphWriter(graph), config, ref=first_commit, cache_root=tmp_path / "cache")
    app = create_app(falkordb_connection)
    return app.test_client(), graph.name, second_commit


def test_git_projects_endpoint_lists_only_git_tracked_projects(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)
    GraphWriter(graph).merge_node(GraphNode("Project", {"id": "csharp://NotGitTracked"}, {"name": "NotGitTracked"}))

    resp = client.get(f"/api/graphs/{graph_name}/git-projects")

    assert resp.status_code == 200
    names = [p["name"] for p in resp.get_json()]
    assert names == ["Widgets"]


def _seed_unsyncable_projects(origin_repo, graph, tmp_path):
    """Two Project nodes the Sources tab lists but can't sync: one indexed from a plain folder
    (as `auryn quickstart` does), one from a git repo but not C#."""
    plain = tmp_path / "plain"
    plain.mkdir()
    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Project", {"id": "python://sample"}, {"name": "sample", "repo_uri": str(plain)}))
    writer.merge_node(GraphNode("Project", {"id": "python://Widgets"}, {"name": "Widgets", "repo_uri": str(origin_repo[0])}))


def test_git_projects_endpoint_says_which_projects_the_viewer_cannot_sync(origin_repo, graph, falkordb_connection, tmp_path):
    """The Sources tab's Sync is the C# git-sync. A project indexed from a plain folder has no
    branch or tag to move to, and another language's would be re-ingested as C#: both are listed
    with the reason, instead of a ref picker and a Sync button that can only fail."""
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)
    _seed_unsyncable_projects(origin_repo, graph, tmp_path)
    GraphWriter(graph).merge_node(GraphNode("Project", {"id": "csharp://Numbered"}, {"name": "Numbered", "repo_uri": 123}))

    projects = {p["id"]: p for p in client.get(f"/api/graphs/{graph_name}/git-projects").get_json()}

    assert "sync_unavailable" not in projects["csharp://Widgets"]
    assert "sync_unavailable" not in projects["csharp://Numbered"]  # not a path to judge: listed, as on main
    assert "isn't the root of a git repository" in projects["python://sample"]["sync_unavailable"]
    assert "C# projects only" in projects["python://Widgets"]["sync_unavailable"]


@pytest.mark.parametrize("project_id", ["python://sample", "python://Widgets"])
def test_git_refs_and_git_sync_refuse_a_project_the_viewer_cannot_sync(
    origin_repo, graph, falkordb_connection, tmp_path, project_id
):
    """...and the endpoints behind that card refuse it with the same plain reason: a raw
    `git clone` failure for the folder, or a C# sync run against a Python project, is neither."""
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)
    _seed_unsyncable_projects(origin_repo, graph, tmp_path)
    before = graph.query("MATCH (n) RETURN count(n)").result_set

    listed = {p["id"]: p for p in client.get(f"/api/graphs/{graph_name}/git-projects").get_json()}
    refs = client.get(f"/api/graphs/{graph_name}/git-refs", query_string={"project_id": project_id})
    synced = client.post(f"/api/graphs/{graph_name}/git-sync", json={"project_id": project_id})

    for resp in (refs, synced):
        assert resp.status_code == 400
        assert resp.get_json()["error"] == listed[project_id]["sync_unavailable"]  # one reason, everywhere
        assert resp.get_json()["sync_unavailable"] == resp.get_json()["error"]  # a refusal, not a failed request
    assert graph.query("MATCH (n) RETURN count(n)").result_set == before  # nothing was synced


def test_a_refusal_does_not_need_the_csharp_plugin(origin_repo, graph, falkordb_connection, tmp_path, monkeypatch):
    """`auryn-core` with another language's plugin serves the viewer too (`pip install
    auryn-python`). Refusing a project that isn't C# must not start by importing the C# sync it
    is refusing to run -- that was a 500, and the inspector's Sync button stayed enabled."""
    import sys

    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)
    _seed_unsyncable_projects(origin_repo, graph, tmp_path)
    monkeypatch.setitem(sys.modules, "auryn.ingestors.csharp.git_sync", None)  # "not installed"

    refs = client.get(f"/api/graphs/{graph_name}/git-refs", query_string={"project_id": "python://Widgets"})
    synced = client.post(f"/api/graphs/{graph_name}/git-sync", json={"project_id": "python://Widgets"})

    for resp in (refs, synced):
        assert resp.status_code == 400 and "C# projects only" in resp.get_json()["sync_unavailable"]


@pytest.mark.parametrize("repo_uri", [
    "https://github.com/org/Widgets.git", "git@github.com:org/Widgets.git", ".", "../Widgets",
])
def test_a_csharp_project_the_viewer_cannot_judge_is_not_refused(repo_uri, tmp_path, monkeypatch):
    """Only an absolute path that exists can be called "not a git repository" from here. A remote
    or scp-style URI is git's to open; a relative path (`auryn ingest repo .` stores it as given)
    was relative to where the ingest ran -- judged against the viewer's own folder, a real C# git
    project lost its Sync."""
    from auryn.viewer.app import _sync_blocker

    monkeypatch.chdir(tmp_path)  # a plain folder: `.` must not be probed here
    assert _sync_blocker({"id": "csharp://Widgets", "properties": {"repo_uri": repo_uri}}) is None


def test_sync_blocker_names_a_subfolder_of_a_repo_and_a_missing_source(origin_repo):
    from auryn.viewer.app import _sync_blocker

    subfolder = origin_repo[0] / "src"
    subfolder.mkdir(exist_ok=True)
    inside = _sync_blocker({"id": "csharp://Widgets", "properties": {"repo_uri": str(subfolder)}})
    assert "a subfolder of the git repository" in inside and f"Re-ingest from {origin_repo[0]}" in inside

    for empty in ("", None):
        assert "No source is recorded" in _sync_blocker({"id": "csharp://Widgets", "properties": {"repo_uri": empty}})

    gone = _sync_blocker({"id": "csharp://Widgets", "properties": {"repo_uri": str(origin_repo[0] / "deleted")}})
    assert "no longer exists" in gone  # it used to offer Sync and fail on a raw `git clone` error


def test_git_projects_endpoint_unknown_graph_returns_404(falkordb_connection):
    app = create_app(falkordb_connection)
    client = app.test_client()

    resp = client.get("/api/graphs/totally_nonexistent_graph_xyz/git-projects")

    assert resp.status_code == 404


def test_git_refs_endpoint_lists_branches_and_tags(origin_repo, graph, falkordb_connection, tmp_path):
    origin_path, _, _ = origin_repo
    origin = git.Repo(str(origin_path))
    origin.create_tag("v1.0")
    origin.git.checkout("-b", "feature")
    origin.git.checkout("main")

    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.get(f"/api/graphs/{graph_name}/git-refs", query_string={"project_id": "csharp://Widgets"})

    assert resp.status_code == 200
    data = resp.get_json()
    assert set(data["branches"]) == {"main", "feature"}
    assert data["tags"] == ["v1.0"]
    assert data["default_branch"] == "main"


def test_git_refs_endpoint_requires_project_id(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.get(f"/api/graphs/{graph_name}/git-refs")

    assert resp.status_code == 400


def test_git_refs_endpoint_rejects_a_project_without_repo_uri(graph, falkordb_connection):
    GraphWriter(graph).merge_node(GraphNode("Project", {"id": "csharp://NotGitTracked"}, {"name": "NotGitTracked"}))
    app = create_app(falkordb_connection)
    client = app.test_client()

    resp = client.get(f"/api/graphs/{graph.name}/git-refs", query_string={"project_id": "csharp://NotGitTracked"})

    assert resp.status_code == 400
    assert "No source is recorded" in resp.get_json()["sync_unavailable"]  # the refusal git-projects lists


def _seed_unreachable_project(graph):
    GraphWriter(graph).merge_node(
        GraphNode(
            "Project",
            {"id": "csharp://Unreachable"},
            # a URI, not a bare path: a missing local FOLDER is refused up front (see _sync_blocker)
            {"name": "Unreachable", "repo_uri": "file:///nonexistent/path/to/a/repo"},
        )
    )


@pytest.fixture
def remotes_unchecked(monkeypatch):
    """A remote the policy would allow (file:// stands in for one: no network in a test)."""
    from auryn.core import remote_guard

    monkeypatch.setattr(remote_guard, "refusal", lambda uri: None)
    monkeypatch.setattr(remote_guard, "git_env", lambda uri: {})


def test_git_refs_endpoint_returns_502_not_500_for_an_unreachable_repo(graph, falkordb_connection, remotes_unchecked):
    _seed_unreachable_project(graph)
    app = create_app(falkordb_connection)
    client = app.test_client()

    resp = client.get(f"/api/graphs/{graph.name}/git-refs", query_string={"project_id": "csharp://Unreachable"})

    assert resp.status_code == 502
    assert "Unreachable" not in resp.get_json()["error"]  # sanity: it's the repo_uri, not the project name, in the message
    # git's own output (its command line, stderr) stays in the server log
    assert resp.get_json()["error"] == "couldn't reach the project's remote: the details are in the viewer's log"


def test_git_sync_endpoint_returns_502_not_500_for_an_unreachable_repo(graph, falkordb_connection, remotes_unchecked):
    _seed_unreachable_project(graph)
    app = create_app(falkordb_connection)
    client = app.test_client()

    resp = client.post(f"/api/graphs/{graph.name}/git-sync", json={"project_id": "csharp://Unreachable"})

    assert resp.status_code == 502
    assert resp.get_json()["error"] == "couldn't reach the project's remote: the details are in the viewer's log"


def test_git_sync_endpoint_returns_400_not_500_for_an_unresolvable_ref(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.post(
        f"/api/graphs/{graph_name}/git-sync",
        json={"project_id": "csharp://Widgets", "ref": "not-a-real-ref"},
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "'not-a-real-ref' does not match any branch, tag, or commit in the repository"


def test_git_sync_endpoint_keeps_other_failures_to_its_log(origin_repo, graph, falkordb_connection, tmp_path,
                                                            monkeypatch, caplog):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    def boom(*args, **kwargs):
        raise ValueError("bad value at /home/zz_secret/repo")

    monkeypatch.setattr("auryn.ingestors.csharp.git_sync.sync", boom)
    resp = client.post(f"/api/graphs/{graph_name}/git-sync", json={"project_id": "csharp://Widgets"})

    assert (resp.status_code, resp.get_json()) == (400, {"error": "sync failed: the details are in the viewer's log"})
    assert any("zz_secret" in r.getMessage() for r in caplog.records if r.name == "auryn.viewer.app")


def test_git_sync_endpoint_advances_the_graph_to_the_given_ref(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, second_commit = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.post(f"/api/graphs/{graph_name}/git-sync", json={"project_id": "csharp://Widgets", "ref": second_commit})

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["commit_sha"] == second_commit
    assert data["nodes_added"] > 0

    node_resp = client.get(f"/api/graphs/{graph_name}/search", query_string={"label": "DTO"})
    assert [n["name"] for n in node_resp.get_json()] == ["Widget"]


def test_git_sync_endpoint_defaults_ref_to_the_default_branch(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, second_commit = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.post(f"/api/graphs/{graph_name}/git-sync", json={"project_id": "csharp://Widgets"})

    assert resp.status_code == 200
    assert resp.get_json()["commit_sha"] == second_commit


def test_git_sync_endpoint_requires_project_id(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.post(f"/api/graphs/{graph_name}/git-sync", json={})

    assert resp.status_code == 400


def test_git_sync_endpoint_unknown_project_returns_404(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.post(f"/api/graphs/{graph_name}/git-sync", json={"project_id": "csharp://DoesNotExist"})

    assert resp.status_code == 404


def test_git_sync_endpoint_rejects_a_non_project_node(origin_repo, graph, falkordb_connection, tmp_path):
    client, graph_name, _ = _seeded_client(origin_repo, graph, falkordb_connection, tmp_path)

    resp = client.post(
        f"/api/graphs/{graph_name}/git-sync",
        json={"project_id": "csharp://Widgets/ns/acme.class.widget"},
    )

    assert resp.status_code == 404


def test_git_sync_endpoint_rejects_a_project_without_repo_uri(graph, falkordb_connection):
    GraphWriter(graph).merge_node(GraphNode("Project", {"id": "csharp://NotGitTracked"}, {"name": "NotGitTracked"}))
    app = create_app(falkordb_connection)
    client = app.test_client()

    resp = client.post(f"/api/graphs/{graph.name}/git-sync", json={"project_id": "csharp://NotGitTracked"})

    assert resp.status_code == 400
    assert "No source is recorded" in resp.get_json()["sync_unavailable"]  # the refusal git-projects lists


def test_git_sync_endpoint_unknown_graph_returns_404(falkordb_connection):
    app = create_app(falkordb_connection)
    client = app.test_client()

    resp = client.post("/api/graphs/totally_nonexistent_graph_xyz/git-sync", json={"project_id": "csharp://Widgets"})

    assert resp.status_code == 404


@pytest.mark.parametrize("repo_uri,why", [
    ("file:///etc", "file:// remotes are not allowed"),
    ("http://example.com/a.git", "http:// remotes are not allowed"),
    ("https://169.254.169.254/latest/meta-data", "resolves to a link-local address"),
    ("https://127.0.0.1/a.git", "resolves to a private, loopback or reserved address"),
    ("https://[::1]/a.git", "resolves to a private, loopback or reserved address"),
    ("https://inside.example/a.git", "resolves to a private, loopback or reserved address"),
    ("ext::sh -c touch% /tmp/pwned", "not a git remote"),
])
def test_git_endpoints_refuse_remotes_outside_the_policy_before_any_git_call(
        graph, falkordb_connection, monkeypatch, repo_uri, why):
    """The viewer fetches for whoever sends the request: only https/ssh remotes on public hosts."""
    import socket

    from auryn.core import git_source, remote_guard

    real = socket.getaddrinfo
    monkeypatch.setattr(remote_guard.socket, "getaddrinfo", lambda host, *a, **k: (
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))] if host == "inside.example" else real(host, *a, **k)))
    monkeypatch.delenv(remote_guard.ALLOW_PRIVATE_ENV, raising=False)
    monkeypatch.setattr(git_source.git.Repo, "clone_from", lambda *a, **k: pytest.fail("cloned"))
    GraphWriter(graph).merge_node(GraphNode("Project", {"id": "csharp://Remote"}, {"name": "Remote", "repo_uri": repo_uri}))
    client = create_app(falkordb_connection).test_client()

    refs = client.get(f"/api/graphs/{graph.name}/git-refs", query_string={"project_id": "csharp://Remote"})
    synced = client.post(f"/api/graphs/{graph.name}/git-sync", json={"project_id": "csharp://Remote"})

    for resp in (refs, synced):
        assert resp.status_code == 400
        assert why in resp.get_json()["error"]
