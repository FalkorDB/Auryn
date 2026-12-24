"""The MCP `impact_of_diff` tool, driven through the real in-process MCP client. Uses the raw
`diff` argument so the test needs no git repo -- just a seeded two-service graph."""

from __future__ import annotations

import asyncio

from mcp.client import Client

from auryn.mcp.server import create_server

DIFF = "diff --git a/orders/db.py b/orders/db.py\n--- a/orders/db.py\n+++ b/orders/db.py\n@@ -10,3 +10,2 @@\n-old\n+new\n"


def _call_tool(server, name, args):
    async def run():
        async with Client(server) as c:
            return await c.call_tool(name, args)
    return asyncio.run(run())


def _seed(graph):
    graph.query(
        "CREATE "
        "(gc:Function {id:'orders://orders/db.get_connection', name:'get_connection', file_path:'orders/db.py', line_start:10, line_end:14}),"
        "(place:Function {id:'orders://orders/svc.place_order', name:'place_order', file_path:'orders/svc.py', line_start:20, line_end:40}),"
        "(cancel:Function {id:'orders://orders/svc.cancel_order', name:'cancel_order', file_path:'orders/svc.py', line_start:42, line_end:55}),"
        "(ep:APIEndpoint {id:'orders://orders/ep.post_orders', name:'POST /orders'}),"
        "(charge:Function {id:'billing://billing/svc.charge', name:'charge', file_path:'billing/svc.py', line_start:12, line_end:30}) "
        "CREATE (place)-[:CALLS]->(gc), (cancel)-[:CALLS]->(gc),"
        "(place)-[:EXPOSES_ENDPOINT]->(ep), (charge)-[:CALLS]->(place)"
    )


def test_impact_of_diff_tool_from_raw_diff(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")
    content = _call_tool(server, "impact_of_diff", {"diff": DIFF}).structured_content

    assert content["graph"] == graph.name
    assert [s["name"] for s in content["changed_symbols"]] == ["get_connection"]
    imp = content["impact"]
    assert set(imp["direct_callers"]) == {"place_order", "cancel_order"}
    assert imp["api_endpoints_reached"] == ["POST /orders"]
    assert imp["cross_service_consumers"] == ["billing://billing"]
    assert any("cross-service" in f for f in content["flags"])
    # ids present for pivoting
    assert all("id" in a for a in imp["affected"])


def test_impact_of_diff_tool_empty_diff(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")
    content = _call_tool(server, "impact_of_diff", {"diff": ""}).structured_content
    assert content["impact"]["total_affected"] == 0
    assert "hint" in content
    # the same paging envelope as every other answer, so a client needs no special case
    assert (content["offset"], content["next_offset"], content["truncated"]) == (0, None, False)
    assert content["impact"]["affected"] == []


def test_impact_of_diff_tool_scopes_its_own_git_diff_to_the_repo(falkordb_connection, graph, tmp_path, monkeypatch):
    """With no `diff`, the tool runs git in the project folder, so it knows which repo the paths
    are in: in a graph where two repos both have `src/app.py`, only the one indexed from that
    folder is matched."""
    import subprocess

    repo = tmp_path / "alpha"
    (repo / "src").mkdir(parents=True)
    def git(*a): subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (repo / "src" / "app.py").write_text("def run():\n    return 1\n")
    git("add", "."); git("commit", "-m", "init")
    (repo / "src" / "app.py").write_text("def run():\n    return 2\n")
    graph.query(
        f"CREATE (:Project {{id:'python://alpha', name:'alpha', repo_uri:'{repo.resolve().as_posix()}'}}),"
        "(:Project {id:'python://beta', name:'beta', repo_uri:'/elsewhere/beta'}),"
        "(ma:Module {id:'python://alpha/module/src.app', file_path:'src/app.py'}),"
        "(mb:Module {id:'python://beta/module/src.app', file_path:'src/app.py'}),"
        "(fa:Function {id:'python://alpha/module/src.app.func.run()', name:'run_alpha', line_start:1, line_end:2}),"
        "(fb:Function {id:'python://beta/module/src.app.func.run()', name:'run_beta', line_start:1, line_end:2}) "
        "CREATE (ma)-[:HAS_FUNCTION]->(fa), (mb)-[:HAS_FUNCTION]->(fb)"
    )
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo / "src"))  # a subfolder: paths are the top's
    server = create_server(falkordb_connection, graph.name, tools="all")

    content = _call_tool(server, "impact_of_diff", {}).structured_content

    assert [s["name"] for s in content["changed_symbols"]] == ["run_alpha"]


def test_impact_of_diff_tool_answers_for_a_change_to_a_file_whose_name_is_not_utf8(
        falkordb_connection, graph, tmp_path, monkeypatch, commit_raw_names):
    """A committed file named in bytes that aren't UTF-8 comes out of git as lone surrogates, which
    no graph query can carry: the tool still answers, with the rest of the change mapped."""
    import subprocess

    repo = tmp_path / "alpha"
    (repo / "src").mkdir(parents=True)
    def git(*a): subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("config", "core.quotePath", "false")
    (repo / "src" / "app.py").write_text("def run():\n    return 1\n")
    git("add", "."); git("commit", "-m", "init")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "src" / "app.py").write_text("def run():\n    return 2\n")
    git("add", ".")
    head = commit_raw_names(repo, {b"src/caf\xe9.py": b"x = 1\n"}, "an edit and a non-UTF-8 name")
    graph.query(
        f"CREATE (:Project {{id:'python://alpha', name:'alpha', repo_uri:'{repo.resolve().as_posix()}'}}),"
        "(ma:Module {id:'python://alpha/module/src.app', file_path:'src/app.py'}),"
        "(fa:Function {id:'python://alpha/module/src.app.func.run()', name:'run', line_start:1, line_end:2}) "
        "CREATE (ma)-[:HAS_FUNCTION]->(fa)"
    )
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    server = create_server(falkordb_connection, graph.name, tools="all")

    content = _call_tool(server, "impact_of_diff", {"base": base, "head": head}).structured_content

    assert "error" not in content, content
    assert [s["name"] for s in content["changed_symbols"]] == ["run"]


def test_impact_of_diff_tool_caps_measured_coverage_per_symbol(falkordb_connection, graph):
    """A function the whole suite runs: the MCP answer keeps the count, lists at most 20 test ids and
    says how to get every id (`tests_per_symbol=0`, which works for raw diff text too); the Python API
    still returns every id."""
    from auryn.core.impact import MEASURED_TESTS_PER_SYMBOL, impact_of_diff

    _seed(graph)
    graph.query(
        "MATCH (gc {id: 'orders://orders/db.get_connection'}) UNWIND range(1, 25) AS i "
        "CREATE (:Function {id: 'orders://t' + toString(i), name: 'test_' + toString(i), is_test: true, "
        "test_ids: ['tests/test_x.py::test_' + right('0' + toString(i), 2)]})-[:COVERS]->(gc)"
    )
    sym = "orders://orders/db.get_connection"
    full = impact_of_diff(graph, {"orders/db.py": [(10, 12)]})["impact"]
    assert len(full["tests_covering_by_symbol"][sym]) == 25

    server = create_server(falkordb_connection, graph.name, tools="all")
    imp = _call_tool(server, "impact_of_diff", {"diff": DIFF}).structured_content["impact"]
    entry = imp["tests_covering_by_symbol"][sym]
    assert entry["count"] == 25
    assert entry["tests"] == full["tests_covering_by_symbol"][sym][:MEASURED_TESTS_PER_SYMBOL]
    assert len(imp["tests_covering_measured"]) == MEASURED_TESTS_PER_SYMBOL
    assert imp["tests_covering_measured_count"] == 25
    assert "tests_per_symbol=0" in imp["tests_covering_truncated"]

    uncapped = _call_tool(server, "impact_of_diff", {"diff": DIFF, "tests_per_symbol": 0}).structured_content["impact"]
    assert uncapped["tests_covering_by_symbol"][sym] == full["tests_covering_by_symbol"][sym]
    assert "tests_covering_truncated" not in uncapped


def test_impact_of_diff_tool_under_the_cap_lists_every_covering_test(falkordb_connection, graph):
    _seed(graph)
    graph.query("MATCH (gc {id: 'orders://orders/db.get_connection'}) "
                "CREATE (:Function {id: 'orders://t1', name: 't1', test_ids: ['t.py::t1']})-[:COVERS]->(gc)")
    server = create_server(falkordb_connection, graph.name, tools="all")
    imp = _call_tool(server, "impact_of_diff", {"diff": DIFF}).structured_content["impact"]
    assert imp["tests_covering_by_symbol"] == {"orders://orders/db.get_connection": {"count": 1, "tests": ["t.py::t1"]}}
    assert imp["tests_covering_measured"] == ["t.py::t1"]
    assert "tests_covering_truncated" not in imp


def test_impact_of_diff_tool_pages_affected_and_caps_measured_tests_together(falkordb_connection, graph):
    """The two size controls are independent: `limit`/`offset` page the blast radius (`affected`), and
    `tests_per_symbol` trims the measured coverage of the changed symbols, which is not paged -- every
    page carries the same capped coverage and the same whole-radius totals."""
    _seed(graph)
    graph.query(
        "MATCH (gc {id: 'orders://orders/db.get_connection'}) UNWIND range(1, 5) AS i "
        "CREATE (:Function {id: 'orders://t' + toString(i), name: 'test_' + toString(i), "
        "test_ids: ['t.py::test_' + toString(i)]})-[:COVERS]->(gc)"
    )
    server = create_server(falkordb_connection, graph.name, tools="all")
    sym = "orders://orders/db.get_connection"
    pages, offset = [], 0
    while offset is not None:
        c = _call_tool(server, "impact_of_diff",
                       {"diff": DIFF, "limit": 2, "offset": offset, "tests_per_symbol": 2}).structured_content
        imp = c["impact"]
        assert imp["total_affected"] == 3 and imp["cross_service_consumers"] == ["billing://billing"]
        assert imp["tests_covering_by_symbol"][sym]["count"] == 5
        assert len(imp["tests_covering_by_symbol"][sym]["tests"]) == 2 and "tests_covering_truncated" in imp
        pages.append([a["id"] for a in imp["affected"]])
        offset = c["next_offset"]
    assert [len(p) for p in pages] == [2, 1] and len(set(sum(pages, []))) == 3


def test_impact_of_diff_tool_refuses_a_bad_page_on_an_empty_diff_too(falkordb_connection, graph):
    # the empty-diff early return used to echo a negative offset back as a success
    _seed(graph)
    server = create_server(falkordb_connection, graph.name, tools="all")
    for bad in ({"offset": -1}, {"limit": -1}):
        try:
            result = _call_tool(server, "impact_of_diff", {"diff": "", **bad})
        except Exception as e:  # noqa: BLE001 -- the client raises a tool error
            assert "non-negative" in str(e)
        else:
            assert result.is_error and "non-negative" in result.content[0].text
