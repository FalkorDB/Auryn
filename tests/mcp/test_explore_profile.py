"""The `explore` tool profile (AURYN_MCP_TOOLS=explore): the server advertises `ask` alone and answers
it with the code itself (core/explore.py), checked against the registered checkouts on disk; the
installed skill points at that one tool. Every other profile keeps its tools."""

from __future__ import annotations

import asyncio

import pytest

from mcp.client import Client

from auryn.core import agents, explore_profile
from auryn.core.app_config import RepoRegistration, register_repo
from auryn.core.project import default_graph_name
from auryn.core import explore as explore_mod
from auryn.mcp import server as server_mod
from auryn.mcp.server import EXPLORE_INSTRUCTIONS, INSTRUCTIONS, create_server


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (m1:Module {id:'m1', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'m2', name:'svc', file_path:'pkg/svc.py'}),
               (t:Function {id:'t', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7,
                            source:'def sanitize(label: str) -> str:\\n    return label.strip()'}),
               (a:Function {id:'a', name:'save', qualified_name:'pkg.svc.save', signature:'save(x)',
                            line_start:20, source:'def save(x):\\n    y = 1\\n    return sanitize(x)'})
        CREATE (m1)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a),
               (a)-[:CALLS {resolution:'resolved', lines:[22]}]->(t)
        """
    )


def _client_call(server, fn):
    async def run():
        async with Client(server) as c:
            return await fn(c)
    return asyncio.run(run())


def test_explore_advertises_ask_alone_and_answers_with_source(falkordb_connection, graph, monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    register_repo(RepoRegistration(local_dir=str(tmp_path), graph_name=graph.name))  # the checkout of the graph
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "svc.py").write_text("\n" * 19 + "def save(x):\n    y = 1\n    return sanitize(x)\n")
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)
    assert server.instructions == EXPLORE_INSTRUCTIONS
    tools = _client_call(server, lambda c: c.list_tools()).tools
    assert [t.name for t in tools] == ["ask"]
    assert "treat it as already Read" in tools[0].description
    result = _client_call(server, lambda c: c.call_tool("ask", {"query": "who calls sanitize"}))
    text = result.content[0].text
    assert text.startswith("callers of pkg.util.sanitize")
    assert "== pkg/svc.py" in text and "22\t    return sanitize(x)" in text  # current on disk
    assert "(graph copy: file not on disk here)" in text  # pkg/util.py isn't in the temp repo


def test_other_profiles_keep_their_tools_and_the_compact_ask(falkordb_connection, graph, monkeypatch):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)  # default profile
    assert server.instructions == INSTRUCTIONS
    assert "ask" not in {t.name for t in _client_call(server, lambda c: c.list_tools()).tools}
    monkeypatch.setenv("AURYN_MCP_TOOLS", "all")
    server = create_server(falkordb_connection, graph.name)
    assert server.instructions == INSTRUCTIONS
    tools = {t.name: t for t in _client_call(server, lambda c: c.list_tools()).tools}
    assert "locate" in tools and "treat it as already Read" not in tools["ask"].description
    text = _client_call(server, lambda c: c.call_tool("ask", {"query": "who calls sanitize"})).content[0].text
    assert "source -- verbatim" not in text  # the compact answer, no source block


def test_install_ships_the_skill_of_the_profile(monkeypatch):
    assert not explore_profile.enabled()
    assert "Its answer is the code itself" not in (agents._skill_source() / "SKILL.md").read_text()
    monkeypatch.setenv("AURYN_MCP_TOOLS", " Explore ")
    assert explore_profile.enabled()
    skill = (agents._skill_source() / "SKILL.md").read_text()
    assert "Its answer is the code itself" in skill and "ToolSearch" not in skill


def test_source_roots_find_a_checkout_registered_by_a_symlink_or_a_home_path(tmp_path, monkeypatch):
    # The graph name comes from the resolved directory, as indexing derives it.
    real = tmp_path / "home" / "real"
    real.mkdir(parents=True)
    try:
        (tmp_path / "link").symlink_to(real)
    except OSError:  # Windows without the symlink privilege
        pytest.skip("can't make a symlink here")
    register_repo(RepoRegistration(local_dir=str(tmp_path / "link")))
    assert str(real.resolve()) in server_mod._source_roots(default_graph_name(real.resolve()))
    other = tmp_path / "home" / "other"
    other.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))  # what `~` expands to on Windows
    register_repo(RepoRegistration(local_dir="~/other"))
    assert str(other.resolve()) in server_mod._source_roots(default_graph_name(other.resolve()))
    assert server_mod._source_roots("no-such-graph") == []


def test_another_graphs_files_are_never_read_from_the_agents_repo(tmp_path, monkeypatch):
    """`ask(graph=<other>)` must not show the agent's own `setup.py` as the other graph's."""
    here, other = tmp_path / "here", tmp_path / "other"
    here.mkdir()
    other.mkdir()
    monkeypatch.chdir(here)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    register_repo(RepoRegistration(local_dir=str(other)))
    other_graph = default_graph_name(other.resolve())
    assert server_mod._source_roots(other_graph) == [str(other.resolve())]
    # Unregistered: the graph indexed from this directory (its default name) reads it; a graph named
    # otherwise has nothing that says where it was indexed from.
    assert server_mod._source_roots(default_graph_name(here.resolve())) == [str(here.resolve())]
    assert server_mod._source_roots("here-graph") == []
    register_repo(RepoRegistration(local_dir=str(here)))  # the agent's repo, registered: its graph is its own
    assert str(here.resolve()) in server_mod._source_roots(default_graph_name(here.resolve()))


def test_the_module_the_hooks_read_imports_no_graph_stack():
    import subprocess
    import sys

    code = ("import sys; from auryn.core import explore_profile; "
            "print(sorted(m for m in ('falkordb', 'redis', 'auryn.core.explore', 'auryn.core.compact') "
            "if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_each_of_the_agents_directories_is_judged_on_its_own(tmp_path, monkeypatch):
    """The project directory is registered to the graph; the cwd is another checkout with the same paths.
    Only the first is the graph's: the cwd's `src/main.py` is never read as the graph's own."""
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.chdir(elsewhere)
    register_repo(RepoRegistration(local_dir=str(project)))
    graph = default_graph_name(project.resolve())
    assert server_mod._source_roots(graph) == [str(project.resolve())]
    assert server_mod._source_roots("named-otherwise") == []


def _git(*args, cwd):
    import subprocess

    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                   check=True, capture_output=True)


def test_a_subdirectory_reads_from_its_repos_top_and_a_worktree_from_itself(tmp_path, monkeypatch):
    """The agent in `repo/sub` of a registered repo: `src/x.py` is the repo's, so it is read from the
    repo's top, never from `repo/sub/src/x.py`. A linked worktree of the repo reads its own files, not the
    main checkout's."""
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    _git("init", "-q", cwd=repo)
    _git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
    register_repo(RepoRegistration(local_dir=str(repo)))
    graph = default_graph_name(repo.resolve())
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo / "sub"))
    monkeypatch.chdir(tmp_path)
    assert server_mod._source_roots(graph) == [str(repo.resolve())]
    _git("worktree", "add", "-q", str(tmp_path / "wt"), cwd=repo)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "wt"))
    assert server_mod._source_roots(graph) == [str((tmp_path / "wt").resolve())]
    # The server started in the main checkout: the project directory's worktree still stands in for it.
    for cwd in (repo, repo / "sub"):
        monkeypatch.chdir(cwd)
        assert server_mod._source_roots(graph) == [str((tmp_path / "wt").resolve())]
    # Another worktree of the repo, registered to the graph too: one repo gives one checkout, the agent's.
    _git("worktree", "add", "-q", str(tmp_path / "wt2"), cwd=repo)
    register_repo(RepoRegistration(local_dir=str(tmp_path / "wt2"), graph_name=graph))
    assert server_mod._source_roots(graph) == [str((tmp_path / "wt").resolve())]


def test_explore_in_a_subdirectory_reads_the_repos_file_not_a_same_path_one_below(
        falkordb_connection, graph, monkeypatch, tmp_path):
    """The agent runs in `repo/sub`, which happens to hold its own `pkg/svc.py`: the graph's file is the
    repo's, so that one is read and checked, not the one below."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    repo = tmp_path / "repo"
    for base, body in ((repo, "    y = 1\n"), (repo / "sub", "    y = 2\n")):
        (base / "pkg").mkdir(parents=True)
        (base / "pkg" / "svc.py").write_text("\n" * 19 + "def save(x):\n" + body + "    return sanitize(x)\n")
    _git("init", "-q", cwd=repo)
    register_repo(RepoRegistration(local_dir=str(repo), graph_name=graph.name))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo / "sub"))
    monkeypatch.chdir(tmp_path)
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)
    text = _client_call(server, lambda c: c.call_tool("ask", {"query": "who calls sanitize"})).content[0].text
    assert "21\t    y = 1" in text and "y = 2" not in text



def test_an_edit_in_the_agents_worktree_is_not_hidden_by_the_main_checkouts_copy(
        falkordb_connection, graph, monkeypatch, tmp_path):
    """The graph was indexed from the main checkout; the agent edits `save` in a linked worktree. The
    worktree's file is the one checked: the main checkout's unedited copy is never shown as current."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "svc.py").write_text("\n" * 19 + "def save(x):\n    y = 1\n    return sanitize(x)\n")
    _git("init", "-q", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "base", cwd=repo)
    _git("worktree", "add", "-q", str(tmp_path / "wt"), cwd=repo)
    (tmp_path / "wt" / "pkg" / "svc.py").write_text("\n" * 19 + "def save(x):\n    y = 2\n    return sanitize(x)\n")
    register_repo(RepoRegistration(local_dir=str(repo), graph_name=graph.name))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "wt"))
    monkeypatch.chdir(tmp_path)
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)
    for cwd in (tmp_path, repo):  # the server's cwd: elsewhere, or the main checkout itself
        monkeypatch.chdir(cwd)
        text = _client_call(server, lambda c: c.call_tool("ask", {"query": "who calls sanitize"})).content[0].text
        assert "y = 1" not in text
        assert "pkg/svc.py changed since the last sync" in text


def _seed_owned(graph) -> None:
    """`save` of project `b`, in a graph that holds project `a` too."""
    graph.query(
        """
        CREATE (:Project {id:'python://a', name:'a'}), (:Project {id:'python://b', name:'b'}),
               (m1:Module {id:'python://b/pkg.util', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'python://b/pkg.svc', name:'svc', file_path:'pkg/svc.py'}),
               (t:Function {id:'python://b/pkg.util.sanitize', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7,
                            source:'def sanitize(label: str) -> str:\\n    return label.strip()'}),
               (a:Function {id:'python://b/pkg.svc.save', name:'save', qualified_name:'pkg.svc.save',
                            signature:'save(x)', line_start:20,
                            source:'def save(x):\\n    y = 1\\n    return sanitize(x)'})
        CREATE (m1)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a),
               (a)-[:CALLS {resolution:'resolved', lines:[22]}]->(t)
        """
    )


def test_explore_reads_a_file_from_its_own_projects_checkout(falkordb_connection, graph, monkeypatch, tmp_path):
    """Repos `a` and `b` share `pkg/svc.py`; the graph's `save` is b's. a's copy is what the graph stored, and
    b's was edited since: b's copy is the one checked, so the edit is flagged, and a's is never shown -- for a
    symbol or for the file. With b's file gone, still nothing of a's is shown as current."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    for name, body in (("a", "    y = 1\n"), ("b", "    y = 2\n")):
        (tmp_path / name / "pkg").mkdir(parents=True)
        (tmp_path / name / "pkg" / "svc.py").write_text("\n" * 19 + "def save(x):\n" + body + "    return sanitize(x)\n")
        register_repo(RepoRegistration(local_dir=str(tmp_path / name), graph_name=graph.name))
    _seed_owned(graph)
    server = create_server(falkordb_connection, graph.name)

    def ask(query: str) -> str:
        return _client_call(server, lambda c: c.call_tool("ask", {"query": query})).content[0].text

    text = ask("who calls sanitize")
    assert "y = 1" not in text and "pkg/svc.py changed since the last sync" in text
    text = ask("pkg/svc.py")
    assert "y = 1" not in text and "source -- pkg/svc.py, current on disk" in text and "21\t    y = 2" in text
    (tmp_path / "b" / "pkg" / "svc.py").unlink()
    text = ask("who calls sanitize")
    assert "21\t    y = 1" in text and "(graph copy: file not on disk here)" in text  # the graph's own lines, labelled
    assert "current on disk" not in ask("pkg/svc.py")


def test_a_project_with_no_checkout_here_reads_no_other_projects_file(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "svc.py").write_text("def save(x):\n    pass\n")
    disk = explore_mod.Disk([tmp_path], owners={"a": str(tmp_path)}, projects=["python://a", "python://b"])
    assert disk.copies("pkg/svc.py", "python://b/pkg.svc.save") == []
    assert disk.copies("pkg/svc.py", "python://a/pkg.svc.save") == [["def save(x):", "    pass"]]
    assert disk.copies("pkg/svc.py") == [["def save(x):", "    pass"]]  # an owner unknown: every checkout
