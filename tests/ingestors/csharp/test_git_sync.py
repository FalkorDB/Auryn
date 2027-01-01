"""Integration test for git_sync.sync() against the real `graph` fixture and a
local git repo built with GitPython in tmp_path (no network needed).

Commit 2 deliberately reproduces the DTO-reclassification-cascade scenario from
the feature's design discussion: an endpoint added in one file flips a *different*,
untouched file's Class to a DTO. This is the concrete case that proves the "full
recompute + diff" mechanism (chosen instead of deriving edits from a file-level git
diff) actually does what it's for.
"""

from __future__ import annotations

import git
import pytest

from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.registry import discover_git_languages
from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, _prune_stale_endpoint_edges, sync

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


@pytest.fixture
def config(origin_repo):
    origin_path, _, _ = origin_repo
    return GitCSharpProjectConfig(repo_uri=str(origin_path), project_name="Widgets", workers=1)


def test_files_parsed_and_cached_report_cold_then_warm_correctly(origin_repo, graph, tmp_path, config):
    _, first_commit, second_commit = origin_repo
    writer = GraphWriter(graph)
    cache_root = tmp_path / "cache"

    cold = sync(writer, config, ref=first_commit, cache_root=cache_root, engine="treesitter")
    assert cold.files_parsed == 1  # Widget.cs, never seen before
    assert cold.files_cached == 0

    warm = sync(writer, config, ref=second_commit, cache_root=cache_root, engine="treesitter")
    assert warm.files_parsed == 1  # only the new WidgetsController.cs
    assert warm.files_cached == 1  # Widget.cs reused verbatim from the parse cache


def test_first_sync_ingests_the_full_graph_and_records_the_commit(origin_repo, graph, tmp_path, config):
    _, first_commit, _ = origin_repo
    writer = GraphWriter(graph)

    stats = sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")

    assert stats.commit_sha == first_commit
    assert graph.query("MATCH (c:Class {name: 'Widget'}) RETURN c").result_set != []
    assert graph.query("MATCH (d:DTO) RETURN d").result_set == []
    assert graph.query(
        "MATCH (p:Project {id: 'csharp://Widgets'}) RETURN p.commit_sha"
    ).result_set == [[first_commit]]


def test_sync_forward_flips_an_untouched_files_class_to_dto(origin_repo, graph, tmp_path, config):
    _, first_commit, second_commit = origin_repo
    writer = GraphWriter(graph)
    sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")

    stats = sync(writer, config, ref=second_commit, cache_root=tmp_path / "cache", engine="treesitter")

    assert stats.commit_sha == second_commit
    # Widget.cs itself was never touched by the second commit -- only
    # WidgetsController.cs was added -- yet Widget must now be a DTO.
    assert graph.query("MATCH (c:Class {name: 'Widget'}) RETURN c").result_set == []
    assert graph.query("MATCH (d:DTO {name: 'Widget'}) RETURN d").result_set != []
    assert graph.query("MATCH (c:Class {name: 'WidgetsController'}) RETURN c").result_set != []
    assert graph.query(
        "MATCH (:Method {name: 'GetOne'})-[:EXPOSES_ENDPOINT]->(e:APIEndpoint)-[:RETURNS]->(d:DTO {name: 'Widget'}) RETURN e"
    ).result_set != []


def test_sync_backward_reverts_the_dto_flip(origin_repo, graph, tmp_path, config):
    _, first_commit, second_commit = origin_repo
    writer = GraphWriter(graph)
    sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")
    sync(writer, config, ref=second_commit, cache_root=tmp_path / "cache", engine="treesitter")

    stats = sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")

    assert stats.commit_sha == first_commit
    assert graph.query("MATCH (d:DTO) RETURN d").result_set == []
    assert graph.query("MATCH (c:Class {name: 'Widget'}) RETURN c").result_set != []
    assert graph.query("MATCH (c:Class {name: 'WidgetsController'}) RETURN c").result_set == []
    assert graph.query("MATCH (m:Method) RETURN m").result_set == []  # the controller's action is gone too
    # Every node the C# PROJECT owns reverts. The route-keyed APIEndpoint is a shared, cross-repo node
    # (deliberately outside any single project's id-prefix, so callers in other repos converge on it),
    # which is why this bare project sync can't reclaim it -- the http-endpoints stitch GCs it as a
    # global orphan on the next real ingest (see stitch._gc_orphan_endpoints). It's a stale endpoint,
    # never a duplicate.
    non_shared = graph.query("MATCH (n) WHERE NOT n:APIEndpoint RETURN count(n)").result_set[0][0]
    assert non_shared == 5  # Project/Namespace/File/Class/Property


def test_resyncing_the_same_ref_is_a_zero_delta_noop(origin_repo, graph, tmp_path, config):
    _, first_commit, _ = origin_repo
    writer = GraphWriter(graph)
    sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")

    stats = sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")

    assert stats == type(stats)(commit_sha=first_commit, elapsed_seconds=stats.elapsed_seconds)


def test_parallel_parsing_produces_the_same_graph_as_sequential(origin_repo, graph, falkordb_connection, tmp_path):
    """workers=2 forces both .cs files to parse concurrently via ProcessPoolExecutor
    (a fresh cache dir per run, so neither hits the blob-sha parse cache) --
    proves the parallelism doesn't change the result, same reasoning as the plain
    CSharpIngestor's own workers=1 vs workers=2+ parity test."""
    from uuid import uuid4

    origin_path, _, second_commit = origin_repo
    sequential_config = GitCSharpProjectConfig(repo_uri=str(origin_path), project_name="Widgets", workers=1)
    sync(GraphWriter(graph), sequential_config, ref=second_commit, cache_root=tmp_path / "cache_sequential", engine="treesitter")
    sequential_shape = sorted(
        graph.query("MATCH (n) RETURN labels(n)[0], n.name, count(*) ORDER BY 1, 2").result_set
    )

    parallel_graph = falkordb_connection.select_graph(f"ingestor_test_{uuid4().hex}")
    try:
        parallel_config = GitCSharpProjectConfig(repo_uri=str(origin_path), project_name="Widgets", workers=2)
        sync(GraphWriter(parallel_graph), parallel_config, ref=second_commit, cache_root=tmp_path / "cache_parallel", engine="treesitter")
        parallel_shape = sorted(
            parallel_graph.query("MATCH (n) RETURN labels(n)[0], n.name, count(*) ORDER BY 1, 2").result_set
        )
        assert sequential_shape == parallel_shape
    finally:
        parallel_graph.delete()


def test_cross_repo_call_heals_to_the_real_method_in_a_shared_graph(graph, tmp_path):
    """ADR 0004: two C# repos ingested into ONE graph. A call in the consumer to a method the
    producer defines starts as a placeholder (no definer yet) and heals onto the real method once
    the producer is ingested -- the reconcile step wired into git_sync._apply, exercised end-to-end
    with the fast tree-sitter engine."""
    def _repo(name, filename, content):
        path = tmp_path / name
        path.mkdir()
        repo = git.Repo.init(str(path), initial_branch="main")
        with repo.config_writer() as cw:
            cw.set_value("user", "email", "t@e.com")
            cw.set_value("user", "name", "T")
        (path / filename).write_text(content)
        repo.index.add([filename])
        return str(path), repo.index.commit("init").hexsha

    consumer_src = (
        "namespace Shop {\n"
        "    public class Checkout {\n"
        "        private Acme.Billing _billing;\n"
        "        public void Place() { _billing.Charge(); }\n"
        "    }\n"
        "}\n"
    )
    producer_src = (
        "namespace Acme {\n"
        "    public class Billing {\n"
        "        public void Charge() { }\n"
        "    }\n"
        "}\n"
    )
    consumer_path, consumer_sha = _repo("web", "Checkout.cs", consumer_src)
    producer_path, producer_sha = _repo("lib", "Billing.cs", producer_src)
    writer = GraphWriter(graph)

    # Consumer first: the cross-repo call has no definer yet -> a placeholder keyed by linkage.
    sync(writer, GitCSharpProjectConfig(repo_uri=consumer_path, project_name="Web", workers=1),
         ref=consumer_sha, cache_root=tmp_path / "cache", engine="treesitter")
    assert graph.query(
        "MATCH (:Method {name:'Place'})-[:CALLS]->(m:Method {resolved:false}) RETURN m.id"
    ).result_set == [["extern://csharp/Acme.Billing.Charge"]]

    # Producer next: reconcile folds the placeholder into the real Acme.Billing.Charge.
    sync(writer, GitCSharpProjectConfig(repo_uri=producer_path, project_name="Lib", workers=1),
         ref=producer_sha, cache_root=tmp_path / "cache", engine="treesitter")

    # The call now reaches the real, project-scoped method (no `resolved:false`), and no
    # placeholder Method survives anywhere in the graph.
    assert graph.query(
        "MATCH (:Method {name:'Place'})-[:CALLS]->(m:Method {name:'Charge'}) RETURN m.id, m.resolved"
    ).result_set == [["csharp://Lib/ns/acme.class.billing.method.charge()", None]]
    assert graph.query("MATCH (m:Method {resolved:false}) RETURN count(m)").result_set == [[0]]


def test_sync_never_touches_another_projects_nodes_in_the_same_graph(origin_repo, graph, tmp_path, config):
    _, first_commit, second_commit = origin_repo
    writer = GraphWriter(graph)
    writer.merge_node(GraphNode("Table", {"id": "oracle://other/employees"}, {"name": "employees"}))

    sync(writer, config, ref=first_commit, cache_root=tmp_path / "cache", engine="treesitter")
    sync(writer, config, ref=second_commit, cache_root=tmp_path / "cache", engine="treesitter")

    assert graph.query("MATCH (t:Table {id: 'oracle://other/employees'}) RETURN t.name").result_set == [
        ["employees"]
    ]


class TestTwoPhaseDepth:
    """C# now shares Python's fast/deep contract: `--deep off` runs tree-sitter (records
    depth='fast'); the deep pass layers Roslyn (depth='deep'); and a fast re-run never
    downgrades a deep graph, thanks to the depth-aware short-circuit in sync_at()."""

    @staticmethod
    def _depth(graph):
        rows = graph.query("MATCH (p:Project {id:'csharp://Widgets'}) RETURN p.depth").result_set
        return rows[0][0] if rows else None

    def test_treesitter_pass_records_fast_depth(self, origin_repo, graph, tmp_path, config):
        _, first_commit, _ = origin_repo
        sync(GraphWriter(graph), config, ref=first_commit, cache_root=tmp_path / "c", engine="treesitter")
        assert self._depth(graph) == "fast"

    def test_fast_rerun_does_not_downgrade_a_deep_graph(self, origin_repo, graph, tmp_path, config):
        _, first_commit, _ = origin_repo
        writer = GraphWriter(graph)
        sync(writer, config, ref=first_commit, cache_root=tmp_path / "c", engine="treesitter")
        # Simulate a completed deep (Roslyn) pass without needing the .NET SDK in this environment:
        # deep, by the installed extractor (core/parser_version.py)
        graph.query("MATCH (p:Project {id:'csharp://Widgets'}) SET p.depth='deep', p._deep_parse_version=$v",
                    {"v": discover_git_languages()["csharp"].deep_parser_version()})
        stats = sync(writer, config, ref=first_commit, cache_root=tmp_path / "c", engine="treesitter")
        # deep >= fast, so the fast re-run short-circuits to a no-op and leaves the deep graph intact
        assert stats == type(stats)(commit_sha=first_commit, elapsed_seconds=stats.elapsed_seconds)
        assert self._depth(graph) == "deep"

    def test_a_fast_graph_another_parser_made_is_redone_at_the_same_commit(self, origin_repo, graph, tmp_path,
                                                                           config):
        """`auryn git-sync csharp` and the viewer call sync() directly: the parser check applies there too."""
        _, first_commit, _ = origin_repo
        writer = GraphWriter(graph)
        sync(writer, config, ref=first_commit, cache_root=tmp_path / "c", engine="treesitter")
        same = sync(writer, config, ref=first_commit, cache_root=tmp_path / "c", engine="treesitter")
        assert same.files_parsed == same.files_cached == 0  # this parser's graph: nothing to redo
        # as an older grammar left it: no types at all
        graph.query("MATCH (p:Project {id:'csharp://Widgets'}) SET p._parse_version = '7'")
        graph.query("MATCH (n) WHERE NOT n:Project AND NOT n:File DETACH DELETE n")
        redone = sync(writer, config, ref=first_commit, cache_root=tmp_path / "c", engine="treesitter")
        assert redone.files_parsed + redone.files_cached > 0
        assert graph.query("MATCH (n:Class) RETURN count(n)").result_set[0][0] > 0
        assert graph.query("MATCH (p:Project {id:'csharp://Widgets'}) RETURN p._parse_version").result_set[0][0] != "7"


class _FakeResult:
    def __init__(self, rows: list):
        self.result_set = rows


class _FakeEndpointGraphWriter:
    """Minimal GraphWriter double for _prune_stale_endpoint_edges that evaluates the
    `_owned_ids` (`$own` / `$sub` / `$dot`) filter shape."""

    def __init__(
        self,
        projects: list[str],
        exposes: list[tuple[str, str]],
        dtos: list[tuple[str, str, str]],
    ) -> None:
        self._projects = projects
        self._exposes = exposes
        self._dtos = dtos
        self.deleted_exposes: list[list[str]] = []
        self.deleted_dto: list[list[str]] = []

    @staticmethod
    def _matches(node_id: str, params: dict) -> bool:
        return (
            node_id == params["own"]
            or node_id.startswith(params["sub"])
            or node_id.startswith(params["dot"])
        )

    def ro_query(self, q: str, params: dict | None = None) -> _FakeResult:
        params = params or {}
        if "EXPOSES_ENDPOINT" in q:
            return _FakeResult([[m, e] for m, e in self._exposes if self._matches(m, params)])
        if "ACCEPTS|RETURNS" in q:
            return _FakeResult([[t, e, d] for t, e, d in self._dtos if self._matches(d, params)])
        raise AssertionError(f"Unexpected ro_query: {q}")

    def query(self, q: str, params: dict | None = None) -> _FakeResult:
        params = params or {}
        if "pairs" in params:
            self.deleted_exposes.extend(params["pairs"])
        if "keys" in params:
            self.deleted_dto.extend(params["keys"])
        return _FakeResult([])

    def _nested_projects(self, id_prefix: str) -> tuple[str, ...]:
        return tuple(p for p in self._projects if p.startswith((id_prefix + "/", id_prefix + ".")))


def test_prune_stale_endpoint_edges_leaves_nested_and_sibling_projects_intact():
    """Issue #1289: resyncing `csharp://app` must prune only `csharp://app`'s own stale
    EXPOSES_ENDPOINT / ACCEPTS / RETURNS edges -- never those owned by nested projects
    (`csharp://app/lib`, `csharp://app.Tests`) or same-prefix siblings (`csharp://app2`)."""
    writer = _FakeEndpointGraphWriter(
        projects=["csharp://app", "csharp://app/lib", "csharp://app.Tests", "csharp://app2"],
        exposes=[
            ("csharp://app/ns/app.class.ctrl.method.keep()", "extern://http/GET:/api/v2"),
            ("csharp://app/ns/app.class.ctrl.method.keep()", "extern://http/GET:/api/v1"),
            ("csharp://app/lib/ns/lib.class.ctrl.method.get()", "extern://http/GET:/api/lib"),
            ("csharp://app.Tests/ns/t.class.ctrl.method.get()", "extern://http/GET:/api/test"),
            ("csharp://app2/ns/app2.class.ctrl.method.get()", "extern://http/GET:/api/app2"),
        ],
        dtos=[
            ("RETURNS", "extern://http/GET:/api/v2", "csharp://app/ns/app.dto.v2"),
            ("RETURNS", "extern://http/GET:/api/v1", "csharp://app/ns/app.dto.v1"),
            ("ACCEPTS", "extern://http/GET:/api/v1", "csharp://app/ns/app.dto.v1req"),
            ("RETURNS", "extern://http/GET:/api/lib", "csharp://app/lib/ns/lib.dto.res"),
            ("ACCEPTS", "extern://http/GET:/api/lib", "csharp://app/lib/ns/lib.dto.req"),
            ("RETURNS", "extern://http/GET:/api/test", "csharp://app.Tests/ns/t.dto.res"),
            ("RETURNS", "extern://http/GET:/api/app2", "csharp://app2/ns/app2.dto.res"),
        ],
    )
    target_items = [
        GraphEdge(
            "EXPOSES_ENDPOINT",
            "Method",
            {"id": "csharp://app/ns/app.class.ctrl.method.keep()"},
            "APIEndpoint",
            {"id": "extern://http/GET:/api/v2"},
        ),
        GraphEdge(
            "RETURNS",
            "APIEndpoint",
            {"id": "extern://http/GET:/api/v2"},
            "DTO",
            {"id": "csharp://app/ns/app.dto.v2"},
        ),
    ]

    _prune_stale_endpoint_edges(writer, "csharp://app", target_items)

    assert writer.deleted_exposes == [
        ["csharp://app/ns/app.class.ctrl.method.keep()", "extern://http/GET:/api/v1"]
    ]
    assert sorted(writer.deleted_dto) == [
        ["ACCEPTS", "extern://http/GET:/api/v1", "csharp://app/ns/app.dto.v1req"],
        ["RETURNS", "extern://http/GET:/api/v1", "csharp://app/ns/app.dto.v1"],
    ]


def test_prune_stale_endpoint_edges_fileless_cleanup_preserves_nested_project():
    """Issue #1289 / #1270: a fileless cleanup sync of `csharp://app` (empty target_items)
    must prune `csharp://app`'s own edges without deleting `csharp://app/lib`'s edges."""
    writer = _FakeEndpointGraphWriter(
        projects=["csharp://app", "csharp://app/lib"],
        exposes=[
            ("csharp://app/ns/app.class.ctrl.method.get()", "extern://http/GET:/api/app"),
            ("csharp://app/lib/ns/lib.class.ctrl.method.get()", "extern://http/GET:/api/lib"),
        ],
        dtos=[
            ("RETURNS", "extern://http/GET:/api/app", "csharp://app/ns/app.dto.res"),
            ("RETURNS", "extern://http/GET:/api/lib", "csharp://app/lib/ns/lib.dto.res"),
        ],
    )

    _prune_stale_endpoint_edges(writer, "csharp://app", [])

    assert writer.deleted_exposes == [
        ["csharp://app/ns/app.class.ctrl.method.get()", "extern://http/GET:/api/app"]
    ]
    assert writer.deleted_dto == [
        ["RETURNS", "extern://http/GET:/api/app", "csharp://app/ns/app.dto.res"]
    ]


def test_resync_parent_project_preserves_nested_project_endpoint_edges(origin_repo, graph, tmp_path):
    """End-to-end FalkorDB regression test for #1289: resyncing parent `csharp://app` backward
    must prune `csharp://app`'s own stale endpoint edges while leaving nested `csharp://app/lib`'s
    EXPOSES_ENDPOINT and RETURNS edges intact."""
    origin_path, first_commit, second_commit = origin_repo
    writer = GraphWriter(graph)
    cache_root = tmp_path / "cache"

    nested_cfg = GitCSharpProjectConfig(
        repo_uri=str(origin_path), project_name="lib", solution_name="app", workers=1
    )
    parent_cfg = GitCSharpProjectConfig(
        repo_uri=str(origin_path), project_name="app", workers=1
    )

    # Ingest nested `csharp://app/lib` and parent `csharp://app` with endpoints, then resync parent
    # backward to `first_commit` (no controller/endpoints).
    sync(writer, nested_cfg, ref=second_commit, cache_root=cache_root, engine="treesitter")
    sync(writer, parent_cfg, ref=second_commit, cache_root=cache_root, engine="treesitter")
    sync(writer, parent_cfg, ref=first_commit, cache_root=cache_root, engine="treesitter")

    assert graph.query(
        "MATCH (m:Method)-[:EXPOSES_ENDPOINT]->(e:APIEndpoint) "
        "WHERE m.id STARTS WITH 'csharp://app/ns/' RETURN count(e)"
    ).result_set == [[0]]
    assert graph.query(
        "MATCH (m:Method)-[:EXPOSES_ENDPOINT]->(e:APIEndpoint) "
        "WHERE m.id STARTS WITH 'csharp://app/lib/' RETURN count(e)"
    ).result_set == [[1]]
    assert graph.query(
        "MATCH (e:APIEndpoint)-[:RETURNS]->(d:DTO) "
        "WHERE d.id STARTS WITH 'csharp://app/lib/' RETURN count(d)"
    ).result_set == [[1]]
