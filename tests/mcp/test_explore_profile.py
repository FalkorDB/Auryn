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
    assert server_mod._source_roots(other_graph, own_graph="here-graph") == [str(other.resolve())]
    assert server_mod._source_roots("here-graph", own_graph="here-graph") == [str(here)]
    register_repo(RepoRegistration(local_dir=str(here)))  # the agent's repo, registered: its graph is its own
    assert str(here) in server_mod._source_roots(default_graph_name(here.resolve()))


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
    assert server_mod._source_roots(graph) == [str(project)]
    assert server_mod._source_roots(graph, own_graph=graph) == [str(project)]
    # The session's own graph, registered nowhere: named from CLAUDE_PROJECT_DIR, so that directory only.
    assert server_mod._source_roots("own-graph", own_graph="own-graph") == [str(project)]
