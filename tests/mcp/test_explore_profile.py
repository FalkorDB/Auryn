"""The `explore` tool profile (AURYN_MCP_TOOLS=explore): the server advertises `ask` alone and answers
it with the code itself (core/explore.py), checked against the registered checkouts on disk; the
installed skill points at that one tool. Every other profile keeps its tools."""

from __future__ import annotations

import asyncio

import git
import pytest

from mcp.client import Client

from auryn.core import agents, explore_profile
from auryn.core.app_config import RepoRegistration, register_repo
from auryn.core.graph_client import GraphWriter
from auryn.core.project import default_graph_name
from auryn.core import explore as explore_mod
from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync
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
    disk = explore_mod.Disk([tmp_path], owners={"python://a": str(tmp_path)}, projects=["python://a", "python://b"],
                            claimed=[tmp_path])
    assert disk.copies("pkg/svc.py", "python://b/pkg.svc.save") == []
    assert disk.copies("pkg/svc.py", "python://a/pkg.svc.save") == [["def save(x):", "    pass"]]
    assert disk.copies("pkg/svc.py") == []  # an owner unknown: a registered checkout is not read as the graph's


PRICE_OLD = "int current_price() { return 7; }"


def _seed_priced(graph, *, projects: bool = True) -> None:
    """`current_price` of project `b`, stored with the body `return 7`. A C++ id continues its project at a `.`
    (`cpp://b.func.current_price()`), not a `/`. `projects` False: a graph with no Project node at all."""
    head = ("CREATE (:Project {id:'cpp://a', name:'a'}), (:Project {id:'cpp://b', name:'b'}), " if projects
            else "CREATE ")
    graph.query(head + "(:Function:Entity {id:'cpp://b.func.current_price()', name:'current_price', "
                       "qualified_name:'current_price', signature:'current_price()', line_start:1, "
                       "file_path:'price.cpp', source:$s})", {"s": PRICE_OLD})


def _register(graph, tmp_path, names, project_name=None) -> None:
    for name in names:
        register_repo(RepoRegistration(local_dir=str(tmp_path / name), graph_name=graph.name,
                                       project_name=project_name))


def _ask(falkordb_connection, graph, query: str) -> str:
    server = create_server(falkordb_connection, graph.name)
    return _client_call(server, lambda c: c.call_tool("ask", {"query": query})).content[0].text


@pytest.fixture()
def cpp_checkouts(graph, monkeypatch, tmp_path):
    """Checkouts a and b of one graph: a's price.cpp has the stored body with a marker on the next line; b's
    body is edited to 42."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "price.cpp").write_text(PRICE_OLD + "\n// COPY FROM A\n")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "price.cpp").write_text("int current_price() { return 42; }\n")
    return tmp_path


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_a_cpp_symbol_reads_its_own_projects_checkout_in_either_registration_order(
        falkordb_connection, graph, cpp_checkouts, order):
    _register(graph, cpp_checkouts, order)
    _seed_priced(graph)
    text = _ask(falkordb_connection, graph, "current_price")
    assert "COPY FROM A" not in text
    assert "⚠ price.cpp changed since the last sync" in text  # b's edit is flagged, not a's matching lines


def test_a_cpp_file_named_reads_its_own_projects_checkout_only(falkordb_connection, graph, cpp_checkouts):
    _register(graph, cpp_checkouts, ("a", "b"))
    _seed_priced(graph)
    text = _ask(falkordb_connection, graph, "price.cpp")
    assert "COPY FROM A" not in text and "1\tint current_price() { return 42; }" in text


def test_a_cpp_symbol_whose_project_has_no_file_here_never_takes_another_projects(
        falkordb_connection, graph, cpp_checkouts):
    (cpp_checkouts / "b" / "price.cpp").unlink()
    _register(graph, cpp_checkouts, ("a", "b"))
    _seed_priced(graph)
    text = _ask(falkordb_connection, graph, "current_price")
    assert "COPY FROM A" not in text
    assert "(graph copy: file not on disk here)" in text


def test_a_failed_ownership_lookup_reads_no_registered_checkout(falkordb_connection, graph, cpp_checkouts,
                                                                monkeypatch):
    from falkordb import Graph

    _register(graph, cpp_checkouts, ("a", "b"))
    _seed_priced(graph)
    real = Graph.ro_query

    def failing_project_lookup(self, query, *args, **kwargs):
        if query.startswith("MATCH (p:Project) RETURN p.id"):  # explore's Project lookup, and only that
            raise RuntimeError("lookup failed")
        return real(self, query, *args, **kwargs)

    monkeypatch.setattr(Graph, "ro_query", failing_project_lookup)
    text = _ask(falkordb_connection, graph, "current_price")
    assert "COPY FROM A" not in text and "current on disk" not in text
    assert "(graph copy: file not on disk here)" in text


def test_no_project_node_with_two_checkouts_reads_no_copy_as_the_graphs(falkordb_connection, graph,
                                                                        cpp_checkouts):
    _register(graph, cpp_checkouts, ("a", "b"))
    _seed_priced(graph, projects=False)
    text = _ask(falkordb_connection, graph, "current_price")
    assert "(graph copy: file not on disk here)" in text  # the graph's own lines, no checkout's as current


@pytest.fixture()
def unregistered_a(falkordb_connection, graph, monkeypatch, tmp_path):
    """The agent's own checkout `a`, unregistered, as its CLAUDE_PROJECT_DIR; the graph is named for it, as an
    ingest from `a` would name it, and `b` may be ingested into it too."""
    from redis.exceptions import ResponseError

    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "a"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a").mkdir()
    named = falkordb_connection.select_graph(default_graph_name((tmp_path / "a").resolve()))
    yield named
    try:
        named.delete()
    except ResponseError:  # nothing was written
        pass


@pytest.mark.parametrize("b_checkout", ["registered_without_the_file", "not_registered"])
def test_an_unregistered_checkout_is_never_another_projects_current_source(falkordb_connection, unregistered_a,
                                                                           tmp_path, b_checkout):
    """`a` is unregistered and is the graph's own name; `b` was ingested into the same graph and its
    price.cpp is gone (or its checkout never registered here). a's copy, with its marker, is never b's."""
    (tmp_path / "a" / "price.cpp").write_text(PRICE_OLD + "\n// A-ONLY, NOT B\n")
    if b_checkout == "registered_without_the_file":
        (tmp_path / "b").mkdir()
        _register(unregistered_a, tmp_path, ("b",))
    _seed_priced(unregistered_a)
    for query in ("price.cpp", "current_price"):
        text = _ask(falkordb_connection, unregistered_a, query)
        assert "A-ONLY" not in text and "current on disk" not in text


def test_a_single_project_graphs_unregistered_checkout_still_shows_its_current_file(falkordb_connection,
                                                                                    unregistered_a, tmp_path):
    (tmp_path / "a" / "price.cpp").write_text("int current_price() { return 42; }\n")
    _seed_priced(unregistered_a, projects=False)
    unregistered_a.query("CREATE (:Project {id:'cpp://b', name:'b'})")
    text = _ask(falkordb_connection, unregistered_a, "price.cpp")
    assert "source -- price.cpp, current on disk" in text and "1\tint current_price() { return 42; }" in text


@pytest.mark.parametrize("query", ["price.cpp", "current_price"])
def test_a_single_project_whose_repo_uri_names_another_checkout_never_reads_the_agents(falkordb_connection,
                                                                                      unregistered_a, tmp_path,
                                                                                      query):
    """Only project `b` is indexed, into the graph named for the agent's checkout `a`. b's repo_uri names b's
    own checkout, where price.cpp is missing: a known mismatching identity overrides the single-project fallback."""
    (tmp_path / "a" / "price.cpp").write_text(PRICE_OLD + " // A-ONLY, NOT B\n")
    (tmp_path / "b").mkdir()
    _seed_priced(unregistered_a, projects=False)
    unregistered_a.query("CREATE (:Project {id:'cpp://b', name:'b', repo_uri:$uri})",
                         {"uri": str((tmp_path / "b").resolve())})
    text = _ask(falkordb_connection, unregistered_a, query)
    assert "A-ONLY" not in text and "current on disk" not in text


def test_an_unregistered_checkout_serves_the_project_its_repo_uri_names(falkordb_connection, unregistered_a,
                                                                        tmp_path):
    (tmp_path / "a" / "only_a.cpp").write_text("int only_a() { return 1; }\n")
    _seed_priced(unregistered_a)
    unregistered_a.query("MATCH (p:Project {id:'cpp://a'}) SET p.repo_uri = $uri",
                         {"uri": str((tmp_path / "a").resolve())})
    unregistered_a.query("CREATE (:Function:Entity {id:'cpp://a.func.only_a()', name:'only_a', "
                         "qualified_name:'only_a', signature:'only_a()', line_start:1, file_path:'only_a.cpp', "
                         "source:'int only_a() { return 1; }'})")
    text = _ask(falkordb_connection, unregistered_a, "only_a.cpp")
    assert "source -- only_a.cpp, current on disk" in text and "1\tint only_a() { return 1; }" in text


_CSHARP_ONE, _CSHARP_TWO = "csharp://OneSolution/Core", "csharp://TwoSolution/Core"


@pytest.fixture()
def csharp_checkouts(graph, monkeypatch, tmp_path):
    """Two checkouts, registered as project `Core`: One and Two, each with its own Price.cs."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    for name, line in (("one", "// ONE COPY"), ("two", "// TWO COPY")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "Price.cs").write_text(line + "\n")
    _register(graph, tmp_path, ("one", "two"), project_name="Core")
    return tmp_path


def _seed_csharp(graph, *, repo_uris: dict[str, str] | None = None, both: bool = False) -> None:
    """Both C# projects of one name, `Price.cs` indexed under Two (and under One too when `both`)."""
    uris = repo_uris or {}
    one = f", repo_uri:'{uris[_CSHARP_ONE]}'" if _CSHARP_ONE in uris else ""
    two = f", repo_uri:'{uris[_CSHARP_TWO]}'" if _CSHARP_TWO in uris else ""
    graph.query(f"CREATE (:Project {{id:'{_CSHARP_ONE}', name:'Core'{one}}}), "
                f"(:Project {{id:'{_CSHARP_TWO}', name:'Core'{two}}}), "
                f"(:File:Entity {{id:'{_CSHARP_TWO}/file/Price.cs', name:'Price.cs', path:'Price.cs'}})")
    if both:
        graph.query(f"CREATE (:File:Entity {{id:'{_CSHARP_ONE}/file/Price.cs', name:'Price.cs', path:'Price.cs'}})")


def test_two_csharp_projects_named_alike_never_show_the_other_checkouts_file(falkordb_connection, graph,
                                                                             csharp_checkouts):
    _seed_csharp(graph)
    text = _ask(falkordb_connection, graph, "Price.cs")
    assert "ONE COPY" not in text and "TWO COPY" not in text  # no checkout here is known to be Two
    assert _CSHARP_TWO in text and "whose checkout is not known here" in text


def test_a_csharp_project_with_its_repo_uri_shows_its_own_current_file(falkordb_connection, graph,
                                                                       csharp_checkouts):
    _seed_csharp(graph, repo_uris={_CSHARP_ONE: str((csharp_checkouts / "one").resolve()),
                                   _CSHARP_TWO: str((csharp_checkouts / "two").resolve())})
    text = _ask(falkordb_connection, graph, "Price.cs")
    assert "1\t// TWO COPY" in text and "ONE COPY" not in text


def test_a_bare_path_indexed_under_two_csharp_projects_is_ambiguous(falkordb_connection, graph, csharp_checkouts):
    _seed_csharp(graph, both=True)
    text = _ask(falkordb_connection, graph, "Price.cs")
    assert "ONE COPY" not in text and "TWO COPY" not in text


def _csharp_repo(path, files: dict[str, str]) -> str:
    """A git repo at `path` with `files` committed; returns its HEAD commit."""
    repo = git.Repo.init(str(path), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    for name, text in files.items():
        (path / name).write_text(text)
    repo.index.add(list(files))
    return repo.index.commit("init").hexsha


def _ingest_csharp(graph, tmp_path, repo_uri: str, solution: str, commit: str) -> None:
    """A real C# ingest (tree-sitter engine) of one repo as project `Core` of `solution`."""
    config = GitCSharpProjectConfig(repo_uri=repo_uri, project_name="Core", solution_name=solution, workers=1)
    sync(GraphWriter(graph), config, ref=commit, cache_root=tmp_path / "cache", engine="treesitter")


@pytest.fixture()
def real_csharp(graph, monkeypatch, tmp_path):
    """Two real ingests: TwoSolution indexes `Price.cs`, OneSolution indexes only `Other.cs`. Each checkout
    is registered as project `Core`, and One's working tree then gets its own `Price.cs` on disk."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    one_commit = _csharp_repo(tmp_path / "one", {"Other.cs": "class Other {}\n"})
    two_commit = _csharp_repo(tmp_path / "two", {"Price.cs": "// TWO COPY\n"})
    _ingest_csharp(graph, tmp_path, str(tmp_path / "one"), "OneSolution", one_commit)
    _ingest_csharp(graph, tmp_path, str(tmp_path / "two"), "TwoSolution", two_commit)
    (tmp_path / "one" / "Price.cs").write_text("// ONE COPY\n")
    return tmp_path


@pytest.mark.parametrize("order", [("one", "two"), ("two", "one")])
def test_a_real_csharp_ingest_shows_its_own_checkouts_file_in_either_order(falkordb_connection, graph, real_csharp,
                                                                           order):
    _register(graph, real_csharp, order, project_name="Core")
    text = _ask(falkordb_connection, graph, "Price.cs")
    assert "1\t// TWO COPY" in text and "ONE COPY" not in text


def test_a_real_csharp_ingest_with_its_checkout_missing_shows_no_other_copy(falkordb_connection, graph, real_csharp):
    _register(graph, real_csharp, ("one",), project_name="Core")  # Two's checkout is not registered here
    text = _ask(falkordb_connection, graph, "Price.cs")
    assert "ONE COPY" not in text and "TWO COPY" not in text


def test_a_real_csharp_ingest_is_identified_by_its_origin_url(falkordb_connection, graph, tmp_path, monkeypatch):
    """Project.repo_uri is the origin URL of the checkout (a local bare remote here), not its path."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    remote = tmp_path / "remote-two.git"
    git.Repo.init(str(remote), bare=True)
    commit = _csharp_repo(tmp_path / "two", {"Price.cs": "// TWO COPY\n"})
    checkout = git.Repo(str(tmp_path / "two"))
    checkout.create_remote("origin", str(remote)).push("main")
    _ingest_csharp(graph, tmp_path, str(remote), "TwoSolution", commit)
    other = _csharp_repo(tmp_path / "one", {"Other.cs": "class Other {}\n"})
    _ingest_csharp(graph, tmp_path, str(tmp_path / "one"), "OneSolution", other)
    (tmp_path / "one" / "Price.cs").write_text("// ONE COPY\n")
    _register(graph, tmp_path, ("one", "two"), project_name="Core")
    text = _ask(falkordb_connection, graph, "Price.cs")
    assert "1\t// TWO COPY" in text and "ONE COPY" not in text


def _py_repo(path) -> str:
    """A git repo at `path` with one committed Python file; returns its HEAD commit."""
    path.mkdir(parents=True)
    repo = git.Repo.init(str(path), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    (path / "pkg").mkdir()
    (path / "pkg" / "svc.py").write_text("def save(x):\n    return x\n")
    repo.index.add(["pkg/svc.py"])
    return repo.index.commit("init").hexsha


def _ingest_ref(graph, repo_uri: str, commit: str, cache) -> None:
    from auryn.core.ingest import ingest_repository

    ingest_repository(GraphWriter(graph), repo_uri, ref=commit, cache_root=cache, deep="off", embed="off",
                      auto_install=False)


@pytest.mark.parametrize("typed", ["./svc", "link"])
def test_a_repo_ingested_by_another_spelling_of_its_path_shows_its_own_file(falkordb_connection, graph, tmp_path,
                                                                            monkeypatch, typed):
    """`auryn ingest repo ./svc --ref <sha>` (or through a symlink): the Project stores the checkout's full
    path, so explore finds the registered checkout and shows its file, not "checkout is not known here"."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    code = tmp_path / "code"
    commit = _py_repo(code / "svc")
    (code / "link").symlink_to(code / "svc")
    monkeypatch.chdir(code)
    _ingest_ref(graph, typed, commit, tmp_path / "cache")
    # what `auryn ingest repo` registers: the resolved checkout, named by the folder
    register_repo(RepoRegistration(local_dir=str(code / "svc"), graph_name=graph.name,
                                   project_name=None if typed == "./svc" else "link"))
    monkeypatch.chdir(tmp_path)
    text = _ask(falkordb_connection, graph, "pkg/svc.py")
    assert "current on disk" in text and "1\tdef save(x):" in text, text
    uris = {r[0] for r in graph.ro_query("MATCH (p:Project) RETURN p.repo_uri").result_set}
    assert uris == {str((code / "svc").resolve())}


def test_a_local_remote_reached_through_a_symlink_still_names_its_checkout(falkordb_connection, graph, tmp_path,
                                                                           monkeypatch):
    """A bare repo ingested through a symlinked path is stored by its full path; a checkout whose origin is
    the symlinked path is still the one that holds it (its origin is compared in full form too)."""
    monkeypatch.setenv("AURYN_MCP_TOOLS", "explore")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "store").mkdir()
    git.Repo.init(str(tmp_path / "store" / "svc.git"), bare=True)
    (tmp_path / "links").mkdir()
    (tmp_path / "links" / "svc.git").symlink_to(tmp_path / "store" / "svc.git")
    commit = _py_repo(tmp_path / "work" / "svc")
    checkout = git.Repo(str(tmp_path / "work" / "svc"))
    checkout.create_remote("origin", str(tmp_path / "links" / "svc.git")).push("main")
    _ingest_ref(graph, str(tmp_path / "links" / "svc.git"), commit, tmp_path / "cache")
    register_repo(RepoRegistration(local_dir=str(tmp_path / "work" / "svc"), graph_name=graph.name))
    text = _ask(falkordb_connection, graph, "pkg/svc.py")
    assert "current on disk" in text and "1\tdef save(x):" in text, text
