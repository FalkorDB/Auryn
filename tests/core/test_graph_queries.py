"""Tests for the multi-hop traversal queries added for the MCP tool layer
(impact_of, trace_entrypoint), plus the scale-related fixes to root_nodes
and neighbors (see their docstrings in graph_queries.py for the real-graph
failure these fix). serialize_node/search_nodes/node_detail's basic behavior is
already exercised indirectly via tests/viewer/test_api.py (the Flask app calls
straight into this same module); these tests cover only what's new/changed
here.
"""

from __future__ import annotations

import pytest

from auryn.core import graph_queries as gq


def _seed_call_and_data_graph(graph) -> None:
    """A-calls-B-calls-C chain (B also reachable a second way from A, to
    exercise DISTINCT-dedup), where C writes a table two hops away from A --
    the shape trace_entrypoint/impact_of need to cross correctly."""
    graph.query(
        """
        CREATE (a:Procedure {id: 'a', name: 'TransferEmployee'}),
               (b:Procedure {id: 'b', name: 'LogChange'}),
               (c:Function {id: 'c', name: 'DeepHelper'}),
               (t1:Table {id: 't1', name: 'EMPLOYEES'}),
               (t2:Table {id: 't2', name: 'AUDIT_LOG'})
        CREATE (a)-[:CALLS]->(b), (a)-[:CALLS]->(c), (b)-[:CALLS]->(c)
        CREATE (a)-[:WRITES]->(t1), (c)-[:READS]->(t2)
        """
    )


class TestImpactOf:
    def test_downstream_traversal_follows_default_edge_types(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.impact_of(graph, "a", direction="downstream", max_depth=3)

        names = {i["node"]["name"] for i in result["impacted"]}
        assert names == {"LogChange", "DeepHelper", "AUDIT_LOG", "EMPLOYEES"}
        assert all(i["direction"] == "downstream" for i in result["impacted"])
        assert result["truncated"] is False

    def test_upstream_traversal_from_a_table(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.impact_of(graph, "t2", direction="upstream", max_depth=3)

        names = {i["node"]["name"] for i in result["impacted"]}
        assert names == {"TransferEmployee", "LogChange", "DeepHelper"}

    def test_both_directions_reported_separately_not_merged(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.impact_of(graph, "b", direction="both", max_depth=2)

        by_direction = {i["node"]["name"]: i["direction"] for i in result["impacted"]}
        assert by_direction["DeepHelper"] == "downstream"
        assert by_direction["TransferEmployee"] == "upstream"

    def test_diamond_dependency_deduped_within_one_direction(self, graph):
        # b is reachable from a both directly and via nothing else here, but c is
        # reachable from a both directly (a->c) and via b (a->b->c) -- exactly the
        # diamond shape that would duplicate rows without DISTINCT.
        _seed_call_and_data_graph(graph)

        result = gq.impact_of(graph, "a", direction="downstream", max_depth=3)

        deep_helper_hits = [i for i in result["impacted"] if i["node"]["name"] == "DeepHelper"]
        assert len(deep_helper_hits) == 1

    def test_missing_node_returns_none(self, graph):
        # FalkorDB's RO_QUERY errors against a graph key that's never been
        # written to at all ("Invalid graph operation on empty key") -- the
        # graph needs to exist, just not contain this particular id, to
        # actually exercise the not-found path rather than that unrelated one.
        _seed_call_and_data_graph(graph)
        assert gq.impact_of(graph, "does-not-exist") is None

    def test_rejects_invalid_direction(self, graph):
        _seed_call_and_data_graph(graph)
        with pytest.raises(ValueError, match="direction"):
            gq.impact_of(graph, "a", direction="sideways")

    def test_rejects_out_of_range_max_depth(self, graph):
        _seed_call_and_data_graph(graph)
        with pytest.raises(ValueError, match="max_depth"):
            gq.impact_of(graph, "a", max_depth=999)

    def test_rejects_edge_type_that_isnt_a_plain_identifier(self, graph):
        """The relationship-type allowlist is a Cypher-injection guard, not just
        input validation -- edge_types reaches this function as an MCP tool
        argument, i.e. attacker-influenceable, and rel types can't be bound
        params in Cypher (only values can)."""
        _seed_call_and_data_graph(graph)
        with pytest.raises(ValueError, match="invalid relationship type"):
            gq.impact_of(graph, "a", edge_types=["CALLS] -[r]-() DELETE r //"])

    def test_truncated_flag_set_when_limit_hit(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.impact_of(graph, "a", direction="downstream", max_depth=3, limit=1)

        assert result["truncated"] is True
        assert len(result["impacted"]) == 1


class TestBehavioralInventory:
    def test_closure_crosses_multiple_call_hops_and_both_table_edges(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.trace_entrypoint(graph, "a")

        assert {f["name"] for f in result["functions"]} == {"LogChange", "DeepHelper"}
        assert {t["name"] for t in result["tables_written"]} == {"EMPLOYEES"}
        assert {t["name"] for t in result["tables_read"]} == {"AUDIT_LOG"}

    def test_validations_is_explicitly_null_with_a_reason(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.trace_entrypoint(graph, "a")

        assert result["validations"] is None
        assert "validations_note" in result and result["validations_note"]

    def test_missing_entry_returns_none(self, graph):
        _seed_call_and_data_graph(graph)
        assert gq.trace_entrypoint(graph, "does-not-exist") is None

    def test_max_depth_none_is_unbounded_by_default(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.trace_entrypoint(graph, "a")

        assert result["max_depth"] is None

    def test_rejects_out_of_range_max_depth(self, graph):
        _seed_call_and_data_graph(graph)
        with pytest.raises(ValueError, match="max_depth"):
            gq.trace_entrypoint(graph, "a", max_depth=0)

    def test_truncated_flag_set_when_function_limit_hit(self, graph):
        _seed_call_and_data_graph(graph)

        result = gq.trace_entrypoint(graph, "a", limit=1)

        assert result["truncated"] is True
        assert len(result["functions"]) == 1


class TestRootNodes:
    def test_finds_the_root_even_when_its_label_isnt_the_smallest(self, graph):
        """root_nodes checks labels smallest-first as a speed heuristic (real
        roots are near-universally small "container" labels) but must still
        find a root that happens to live in the *largest* label -- correctness
        can never depend on that heuristic being right, only its speed in the
        common case."""
        graph.query(
            """
            CREATE (small1:Tiny {id: 't1', name: 'T1'}), (small2:Tiny {id: 't2', name: 'T2'})
            CREATE (small1)-[:REL]->(small2), (small2)-[:REL]->(small1)
            WITH 1 AS x
            UNWIND range(1, 50) AS i
            CREATE (:Big {id: 'b' + toString(i), name: 'B' + toString(i)})
            """
        )
        # Exactly one Big node (b1) is the true root; every other Big node and
        # both Tiny nodes have an incoming edge, so a smallest-first scan has
        # to fall through past the (rootless) Tiny label to find it in Big.
        graph.query(
            """
            MATCH (b1:Big {id: 'b1'})
            UNWIND range(2, 50) AS i
            MATCH (bi:Big {id: 'b' + toString(i)})
            CREATE (b1)-[:REL]->(bi)
            """
        )

        roots = gq.root_nodes(graph, limit=200)

        assert [r["id"] for r in roots] == ["b1"]

    def test_respects_limit_across_labels(self, graph):
        graph.query(
            """
            UNWIND range(1, 5) AS i
            CREATE (:Root {id: 'r' + toString(i), name: 'R' + toString(i)})
            """
        )

        roots = gq.root_nodes(graph, limit=2)

        assert len(roots) == 2


class TestNeighbors:
    def _seed_hub_and_spokes(self, graph, spoke_count: int) -> None:
        graph.query(
            """
            CREATE (hub:Hub {id: 'hub', name: 'Hub'})
            WITH hub
            UNWIND range(1, $n) AS i
            CREATE (hub)-[:REL]->(:Spoke {id: 'spoke' + toString(i), name: 'Spoke' + toString(i)})
            """,
            {"n": spoke_count},
        )

    def test_returns_every_neighbor_when_under_the_limit(self, graph):
        self._seed_hub_and_spokes(graph, 5)

        result = gq.neighbors(graph, "hub", limit=200)

        assert len(result["nodes"]) == 5
        assert result["truncated"] is False

    def test_truncates_a_high_fan_out_node_and_reports_it(self, graph):
        """A node with a huge fan-out (e.g. a real Project with thousands of
        HAS_FILE edges) must never return every neighbor unbounded -- that was
        itself a real, separate scale bug (2s+ for ~195k edges in testing
        against a large-graph shape) on top of root_nodes' timeout."""
        self._seed_hub_and_spokes(graph, 10)

        result = gq.neighbors(graph, "hub", limit=3)

        assert len(result["nodes"]) == 3
        assert result["truncated"] is True

    def test_lean_per_type_cap_bounds_each_type_and_reports_counts(self, graph):
        # A hot File: many CHANGED commits (the new provenance layer) + a few structural DEFINES.
        # get_context's lean + per_type_cap must bound EACH type so the commit flood can't crowd out
        # the structural neighbours, and must report the true fan-out + drop bulky props.
        graph.query("CREATE (f:File {id: 'f', name: 'f'})")
        graph.query("UNWIND range(1, 3) AS j MATCH (f:File {id: 'f'}) "
                    "CREATE (f)-[:DEFINES]->(:Function {id: 'fn' + toString(j), name: 'fn' + toString(j)})")
        graph.query("UNWIND range(1, 30) AS i MATCH (f:File {id: 'f'}) "
                    "CREATE (:GitCommit {id: 'c' + toString(i), sha: toString(i), message: $m})-[:CHANGED]->(f)",
                    {"m": "m" * 300})

        result = gq.neighbors(graph, "f", lean=True, per_type_cap=5)

        changed = [e for e in result["edges"] if e["type"] == "CHANGED"]
        assert len(changed) == 5                                   # the 30 CHANGED are capped at 5
        assert result["edge_counts"]["in"]["CHANGED"] == 30        # true fan-out still reported
        assert result["edge_counts"]["out"]["DEFINES"] == 3
        assert result["truncated"] is True
        assert any(e["type"] == "DEFINES" for e in result["edges"])  # structural neighbours survive the flood
        commits = [n for n in result["nodes"] if n["label"] == "GitCommit"]
        assert commits and all("message" not in n["properties"] for n in commits)  # lean dropped the >200-char message


class TestShortestPath:
    """The single path primitive behind the viewer's Path finder and the MCP
    find_path tool, with an optional edge_types filter (a CALLS-only chain is
    just a parameter). A meaningful directed chain (a->b->c->d) plus a
    disconnected orphan; direction matters, so the same pair resolves
    differently directed vs. undirected."""

    def _seed(self, graph) -> None:
        graph.query(
            """
            CREATE (a:Class {id: 'a', name: 'FastAPI'}),
                   (b:Class {id: 'b', name: 'DefaultPlaceholder'}),
                   (c:Method {id: 'c', name: 'get_request_handler'}),
                   (d:Class {id: 'd', name: 'ModelField'}),
                   (z:Class {id: 'z', name: 'Orphan'})
            CREATE (a)-[:REFERENCES]->(b), (b)-[:CALLS]->(c), (c)-[:REFERENCES]->(d)
            """
        )

    def test_directed_path_follows_the_arrows(self, graph):
        self._seed(graph)

        result = gq.shortest_path(graph, "a", "d", max_depth=6, directed=True)

        assert result["found"] is True
        assert result["hops"] == 3
        assert [n["name"] for n in result["nodes"]] == [
            "FastAPI", "DefaultPlaceholder", "get_request_handler", "ModelField",
        ]
        assert [(e["from"], e["type"], e["to"]) for e in result["edges"]] == [
            ("a", "REFERENCES", "b"),
            ("b", "CALLS", "c"),
            ("c", "REFERENCES", "d"),
        ]

    def test_directed_finds_nothing_against_the_arrows(self, graph):
        self._seed(graph)
        result = gq.shortest_path(graph, "d", "a", directed=True)
        assert result["found"] is False
        assert result["nodes"] == [] and result["edges"] == []

    def test_undirected_ignores_direction(self, graph):
        self._seed(graph)

        result = gq.shortest_path(graph, "d", "a", directed=False)

        assert result["found"] is True
        assert result["hops"] == 3
        assert [n["name"] for n in result["nodes"]] == [
            "ModelField", "get_request_handler", "DefaultPlaceholder", "FastAPI",
        ]
        # even walked backwards, each edge is reported in its real stored direction
        assert {(e["from"], e["type"], e["to"]) for e in result["edges"]} == {
            ("a", "REFERENCES", "b"),
            ("b", "CALLS", "c"),
            ("c", "REFERENCES", "d"),
        }

    def test_no_path_within_depth_bound(self, graph):
        self._seed(graph)
        result = gq.shortest_path(graph, "a", "d", max_depth=2, directed=True)
        assert result["found"] is False

    def test_disconnected_nodes_have_no_undirected_path(self, graph):
        self._seed(graph)
        result = gq.shortest_path(graph, "a", "z", directed=False)
        assert result["found"] is False

    def test_undirected_sends_no_variable_length_pattern(self, graph):
        # #891: `MATCH p = (a {id: $from})-[*d..d]-(b {id: $to})` segfaults FalkorDB 4.22, so the
        # undirected search must stick to one-hop queries.
        self._seed(graph)
        real_ro_query = graph.ro_query
        sent = []

        def spy(q, *args, **kwargs):
            sent.append(q)
            return real_ro_query(q, *args, **kwargs)

        graph.ro_query = spy
        assert gq.shortest_path(graph, "d", "a", max_depth=6, directed=False)["found"] is True
        # The file-path lookup run on the found nodes is a directed walk up from one bound
        # node (`<-[...*1..8]-`), not the crashing undirected two-endpoint pattern.
        search = [q for q in sent if "file_path" not in q]
        assert search and not [q for q in search if "*" in q]

    def test_undirected_prefers_the_shortest_of_several_paths(self, graph):
        # a long route s->x1->x2->x3->t and a short one with arrows pointing both ways s<-m->t
        graph.query(
            """
            CREATE (s:Class {id: 's', name: 'S'}), (t:Class {id: 't', name: 'T'}),
                   (x1:Class {id: 'x1', name: 'X1'}), (x2:Class {id: 'x2', name: 'X2'}),
                   (x3:Class {id: 'x3', name: 'X3'}), (m:Class {id: 'm', name: 'M'})
            CREATE (s)-[:CALLS]->(x1), (x1)-[:CALLS]->(x2), (x2)-[:CALLS]->(x3), (x3)-[:CALLS]->(t)
            CREATE (m)-[:REFERENCES]->(s), (m)-[:IMPORTS]->(t)
            """
        )

        result = gq.shortest_path(graph, "s", "t", max_depth=6, directed=False)
        assert result["hops"] == 2
        assert [n["name"] for n in result["nodes"]] == ["S", "M", "T"]
        assert [(e["from"], e["type"], e["to"]) for e in result["edges"]] == [
            ("m", "REFERENCES", "s"), ("m", "IMPORTS", "t"),
        ]

        # restricting to CALLS forces the long route, walked in order
        calls = gq.shortest_path(graph, "t", "s", max_depth=6, directed=False, edge_types=["CALLS"])
        assert calls["hops"] == 4
        assert [n["name"] for n in calls["nodes"]] == ["T", "X3", "X2", "X1", "S"]
        assert gq.shortest_path(graph, "t", "s", max_depth=3, directed=False, edge_types=["CALLS"])["found"] is False

    def test_undirected_expansion_returns_one_row_per_neighbour_in_batches(self, graph, monkeypatch):
        # s has 6 neighbours n1..n6, each linked to s by 21 parallel edges; t has 6 leaves w1..w6
        # plus u, and the only route is s - n6 - u - t. Each expansion reply must be bounded by the
        # distinct nodes reached (not by edges), and a frontier wider than the batch is paged.
        graph.query(
            """
            CREATE (s:Class {id: 's', name: 'S'}), (t:Class {id: 't', name: 'T'}),
                   (u:Class {id: 'u', name: 'U'})
            CREATE (u)-[:CALLS]->(t)
            WITH s, t
            UNWIND range(1, 6) AS k
            CREATE (s)-[:CALLS]->(:Class {id: 'n' + toString(k), name: 'N'}),
                   (t)-[:CALLS]->(:Class {id: 'w' + toString(k), name: 'W'})
            """
        )
        graph.query("MATCH (s {id: 's'}), (n:Class) WHERE n.id STARTS WITH 'n' "
                    "UNWIND range(1, 20) AS _ CREATE (s)-[:REFERENCES]->(n)")
        graph.query("MATCH (n {id: 'n6'}), (u {id: 'u'}) CREATE (n)-[:CALLS]->(u)")
        monkeypatch.setattr(gq, "_PATH_EXPAND_BATCH", 2)
        real_ro_query = graph.ro_query
        expansions = []

        def spy(q, params=None, *args, **kwargs):
            result = real_ro_query(q, params, *args, **kwargs)
            if q.startswith("UNWIND $ids"):
                expansions.append((len(params["ids"]), len(result.result_set)))
            return result

        graph.ro_query = spy
        result = gq.shortest_path(graph, "s", "t", max_depth=4, directed=False)
        assert [n["id"] for n in result["nodes"]] == ["s", "n6", "u", "t"]
        assert [(e["from"], e["type"], e["to"]) for e in result["edges"]][1:] == [
            ("n6", "CALLS", "u"), ("u", "CALLS", "t"),
        ]
        assert all(batch <= 2 for batch, _ in expansions)
        assert len(expansions) >= 5  # the 6-wide frontier of s's neighbours went out in 3 batches
        assert expansions[0][1] == 6  # s: 126 incident edges, but one row per distinct neighbour

    def test_undirected_expansion_reply_is_paged_below_the_result_set_cap(self, graph, monkeypatch):
        # FalkorDB truncates a reply at RESULTSET_SIZE without an error, so a hub with more distinct
        # neighbours than one page must be read page by page -- here the route's middle node sorts last.
        graph.query(
            """
            CREATE (s:Class {id: 's', name: 'S'}), (t:Class {id: 't', name: 'T'}),
                   (m:Class {id: 'z_mid', name: 'M'})
            CREATE (s)-[:CALLS]->(m), (m)-[:CALLS]->(t)
            WITH s
            UNWIND range(1, 7) AS k
            CREATE (s)-[:CALLS]->(:Class {id: 'leaf' + toString(k), name: 'L'})
            """
        )
        monkeypatch.setattr(gq, "_PATH_EXPAND_PAGE", 3)
        real_ro_query = graph.ro_query
        replies = []

        def spy(q, params=None, *args, **kwargs):
            result = real_ro_query(q, params, *args, **kwargs)
            if q.startswith("UNWIND $ids"):
                replies.append(len(result.result_set))
            return result

        graph.ro_query = spy
        result = gq.shortest_path(graph, "s", "t", max_depth=2, directed=False)
        assert [n["id"] for n in result["nodes"]] == ["s", "z_mid", "t"]
        assert max(replies) <= 3

    def test_undirected_expansion_pages_by_key_not_offset(self, graph, monkeypatch):
        # A neighbour removed by a concurrent sync between two pages must not shift the next page
        # past a neighbour that is still there (it would with SKIP).
        graph.query(
            """
            CREATE (s:Class {id: 's', name: 'S'}), (t:Class {id: 't', name: 'T'}),
                   (m:Class {id: 'n3', name: 'M'})
            CREATE (s)-[:CALLS]->(m), (m)-[:CALLS]->(t)
            WITH s
            UNWIND [1, 2, 4] AS k
            CREATE (s)-[:CALLS]->(:Class {id: 'n' + toString(k), name: 'L'})
            """
        )
        monkeypatch.setattr(gq, "_PATH_EXPAND_PAGE", 2)
        real_ro_query = graph.ro_query
        pages = []

        def spy(q, params=None, *args, **kwargs):
            if q.startswith("UNWIND $ids") and params["ids"] == ["s"]:
                pages.append(1)
                if len(pages) == 2:  # after the first page (n1, n2): a sync drops n1
                    graph.query("MATCH (n {id: 'n1'}) DETACH DELETE n")
            return real_ro_query(q, params, *args, **kwargs)

        graph.ro_query = spy
        result = gq.shortest_path(graph, "s", "t", max_depth=2, directed=False)
        assert result["found"] is True
        assert [n["id"] for n in result["nodes"]] == ["s", "n3", "t"]

    def test_undirected_self_loop_is_a_one_hop_path(self, graph):
        graph.query("CREATE (a:Method {id: 'a', name: 'recurse'}) CREATE (a)-[:CALLS]->(a)")
        result = gq.shortest_path(graph, "a", "a", max_depth=1, directed=False, edge_types=["CALLS"])
        assert result["found"] is True and result["hops"] == 1
        assert [(e["from"], e["type"], e["to"]) for e in result["edges"]] == [("a", "CALLS", "a")]
        assert gq.shortest_path(graph, "a", "a", directed=False, edge_types=["REFERENCES"])["found"] is False

    def test_undirected_search_retries_when_a_sync_removes_the_route(self, graph):
        # Two equal routes s-a-t and s-b-t. Between the search and the final fetch a concurrent
        # sync deletes the route the search chose; the other route is still there, so the answer
        # must still be found.
        graph.query(
            """
            CREATE (s:Class {id: 's', name: 'S'}), (a:Class {id: 'a', name: 'A'}),
                   (b:Class {id: 'b', name: 'B'}), (t:Class {id: 't', name: 'T'})
            CREATE (s)-[:CALLS]->(a), (a)-[:CALLS]->(t), (s)-[:CALLS]->(b), (b)-[:CALLS]->(t)
            """
        )
        real_ro_query = graph.ro_query
        removed = []

        def spy(q, params=None, *args, **kwargs):
            if q.startswith("UNWIND range(") and not removed:
                mid = params["ids"][1]
                graph.query("MATCH (n {id: $id})-[r]-() DELETE r", {"id": mid})
                removed.append(mid)
            return real_ro_query(q, params, *args, **kwargs)

        graph.ro_query = spy
        result = gq.shortest_path(graph, "s", "t", max_depth=4, directed=False)
        assert removed and result["found"] is True
        assert [n["id"] for n in result["nodes"]][1] not in removed

    def test_undirected_depth_bound_is_inclusive(self, graph):
        self._seed(graph)
        assert gq.shortest_path(graph, "d", "a", max_depth=3, directed=False)["hops"] == 3
        assert gq.shortest_path(graph, "d", "a", max_depth=2, directed=False)["found"] is False

    def test_undirected_search_reports_the_visited_cap_not_a_missing_path(self, graph, monkeypatch):
        # Undirected search crosses hubs, so a no-path search on a big graph can visit most of
        # it. Past the cap it stops -- and must say so, not report the route as absent.
        self._seed(graph)
        monkeypatch.setattr(gq, "_PATH_MAX_VISITED", 2)
        result = gq.shortest_path(graph, "a", "z", max_depth=6, directed=False)
        assert result["found"] is False and result["stopped_at_limit"] is True

    def test_undirected_search_reports_the_overall_deadline(self, graph, monkeypatch):
        self._seed(graph)
        monkeypatch.setattr(gq, "_PATH_SEARCH_BUDGET_S", 0.0)
        result = gq.shortest_path(graph, "d", "a", max_depth=6, directed=False)
        assert result["found"] is False and result["stopped_at_limit"] is True

    def test_a_search_within_the_limits_is_not_marked_stopped(self, graph):
        self._seed(graph)
        assert gq.shortest_path(graph, "d", "a", directed=False)["stopped_at_limit"] is False
        assert gq.shortest_path(graph, "a", "z", directed=False)["stopped_at_limit"] is False
        assert gq.shortest_path(graph, "a", "d", directed=True)["stopped_at_limit"] is False

    def test_undirected_search_that_keeps_losing_its_route_is_stopped_not_absent(self, graph, monkeypatch):
        # Every fetch finds the route changed under it: after the last retry the search hasn't
        # finished, so it must not read as "no path".
        self._seed(graph)
        monkeypatch.setattr(gq, "_fetch_route", lambda *a, **k: None)
        result = gq.shortest_path(graph, "d", "a", directed=False)
        assert result["found"] is False and result["stopped_at_limit"] is True

    def test_undirected_query_timeout_is_a_stopped_search_not_an_error(self, graph):
        from redis.exceptions import ResponseError

        self._seed(graph)
        real_ro_query = graph.ro_query

        def slow(q, params=None, *args, **kwargs):
            if q.startswith("UNWIND $ids"):
                raise ResponseError("Query timed out")
            return real_ro_query(q, params, *args, **kwargs)

        graph.ro_query = slow
        result = gq.shortest_path(graph, "d", "a", directed=False)
        assert result["found"] is False and result["stopped_at_limit"] is True

    def test_undirected_queries_get_only_the_remaining_budget(self, graph, monkeypatch):
        # A query started near the deadline must not get a fresh full timeout of its own.
        self._seed(graph)
        monkeypatch.setattr(gq, "_PATH_SEARCH_BUDGET_S", 2.0)
        real_ro_query = graph.ro_query
        timeouts = []

        def spy(q, params=None, *args, **kwargs):
            if q.startswith(("UNWIND", "MATCH (a:Entity {id: $id})-[r")):
                timeouts.append(kwargs.get("timeout"))
            return real_ro_query(q, params, *args, **kwargs)

        graph.ro_query = spy
        assert gq.shortest_path(graph, "d", "a", directed=False)["found"] is True
        assert gq.shortest_path(graph, "a", "a", directed=False)["found"] is False
        assert timeouts and all(t is not None and 0 < t <= 2000 for t in timeouts), timeouts

    def test_a_self_loop_search_respects_the_budget(self, graph, monkeypatch):
        graph.query("CREATE (a:Method {id: 'a', name: 'recurse'}) CREATE (a)-[:CALLS]->(a)")
        monkeypatch.setattr(gq, "_PATH_SEARCH_BUDGET_S", 0.0)
        result = gq.shortest_path(graph, "a", "a", directed=False)
        assert result["found"] is False and result["stopped_at_limit"] is True

    def test_missing_endpoint_returns_none(self, graph):
        self._seed(graph)
        assert gq.shortest_path(graph, "a", "does-not-exist") is None
        assert gq.shortest_path(graph, "does-not-exist", "d") is None

    def test_rejects_out_of_range_max_depth(self, graph):
        self._seed(graph)
        with pytest.raises(ValueError):
            gq.shortest_path(graph, "a", "d", max_depth=0)
        with pytest.raises(ValueError):
            gq.shortest_path(graph, "a", "d", max_depth=gq.MAX_ALLOWED_DEPTH + 1)

    def test_edge_types_restricts_traversal(self, graph):
        self._seed(graph)
        # only b->c is a CALLS edge, so a CALLS-only search can't span a..d...
        assert gq.shortest_path(graph, "a", "d", edge_types=["CALLS"])["found"] is False
        # ...but it does connect the single CALLS hop b->c.
        calls_only = gq.shortest_path(graph, "b", "c", edge_types=["CALLS"])
        assert calls_only["found"] is True
        assert calls_only["edge_types"] == ["CALLS"]

    def test_rejects_edge_type_that_isnt_a_plain_identifier(self, graph):
        self._seed(graph)
        with pytest.raises(ValueError):
            gq.shortest_path(graph, "a", "d", edge_types=["CALLS|DROP"])


class TestDetectCommunities:
    """Label-propagation community detection (FalkorDB algo.labelPropagation).
    Two fully-connected clusters with no edge between them -> LPA converges to
    one community per connected component."""

    def _seed(self, graph) -> None:
        graph.query(
            """
            CREATE (a1:Function {id: 'a1', name: 'a1'}), (a2:Function {id: 'a2', name: 'a2'}),
                   (a3:Function {id: 'a3', name: 'a3'}),
                   (b1:Function {id: 'b1', name: 'b1'}), (b2:Function {id: 'b2', name: 'b2'}),
                   (b3:Function {id: 'b3', name: 'b3'})
            CREATE (a1)-[:CALLS]->(a2), (a2)-[:CALLS]->(a3), (a3)-[:CALLS]->(a1)
            CREATE (b1)-[:CALLS]->(b2), (b2)-[:CALLS]->(b3), (b3)-[:CALLS]->(b1)
            """
        )

    def test_two_clusters_get_two_communities(self, graph):
        self._seed(graph)

        result = gq.detect_communities(graph)

        comm = result["communities"]
        assert result["community_count"] == 2
        # each cluster shares one community id; the two clusters differ
        assert comm["a1"] == comm["a2"] == comm["a3"]
        assert comm["b1"] == comm["b2"] == comm["b3"]
        assert comm["a1"] != comm["b1"]

    def test_ids_scope_the_returned_map(self, graph):
        self._seed(graph)

        result = gq.detect_communities(graph, ids=["a1", "b1"])

        # algorithm still runs graph-wide, but only the requested ids come back
        assert set(result["communities"].keys()) == {"a1", "b1"}

    def test_deterministic_across_runs(self, graph):
        self._seed(graph)
        assert gq.detect_communities(graph)["communities"] == gq.detect_communities(graph)["communities"]

def test_all_nodes_and_edges_keeps_only_edges_between_returned_nodes(graph, monkeypatch):
    # #975: edges are fetched from the page's nodes in id slices; the far endpoint is tested in Cypher for
    # a page up to one slice and in Python above it. Either way an edge leaving the page is dropped.
    import auryn.core.graph_client as gc

    graph.query(
        "CREATE (a:Function:Entity {id:'a'}), (b:Function:Entity {id:'b'}), (c:Function:Entity {id:'c'}) "
        "CREATE (a)-[:CALLS {line: 3}]->(b), (b)-[:CALLS]->(c), (c)-[:CALLS]->(a)"
    )

    def edges(limit):
        out = gq.all_nodes_and_edges(graph, limit=limit)
        return {n["id"] for n in out["nodes"]}, {(e["from"], e["type"], e["to"]) for e in out["edges"]}, out

    ids, full, _ = edges(10)
    assert full == {("a", "CALLS", "b"), ("b", "CALLS", "c"), ("c", "CALLS", "a")}
    monkeypatch.setattr(gc, "_LIST_CHUNK", 1)
    assert edges(10)[1] == full
    page, kept, out = edges(2)
    assert out["truncated"] is True and len(page) == 2
    assert kept == {e for e in full if e[0] in page and e[2] in page}
    monkeypatch.setattr(gq, "_LIST_WARN", 1)                     # a "large" page: far end tested in Python
    assert edges(2)[1] == kept and edges(10)[1] == full


def test_run_read_query_resolves_edge_endpoints_it_did_not_return(graph):
    # the follow-up lookup of edge endpoints by internal id (UNWIND + id seek, #975)
    graph.query("CREATE (:Function:Entity {id:'x'})-[:CALLS]->(:Function:Entity {id:'y'})")
    res = gq.run_read_query(graph, "MATCH ()-[r:CALLS]->() RETURN r")
    assert {n["id"] for n in res["nodes"]} == {"x", "y"}
    assert [(e["from"], e["to"]) for e in res["edges"]] == [("x", "y")]


def test_edge_endpoint_lookup_is_chunked(graph, monkeypatch):
    # the endpoints come from every returned edge, before the row cap: a repo-sized list, so it is
    # read in slices like any other (#975)
    from auryn.core import graph_client as gc
    graph.query("CREATE (:Function:Entity {id:'x'})-[:CALLS]->(:Function:Entity {id:'y'})"
                "-[:CALLS]->(:Function:Entity {id:'z'})")
    monkeypatch.setattr(gc, "_LIST_CHUNK", 1)
    sizes = []
    real = gc.ro_rows_each
    monkeypatch.setattr(gq, "ro_rows_chunked", lambda r, q, p, k: (sizes.extend(len(s[k]) for s in gc.list_slices(p, k)),
                                                                   real(r, q, gc.list_slices(p, k)))[1])
    res = gq.run_read_query(graph, "MATCH ()-[r:CALLS]->() RETURN r")
    assert {n["id"] for n in res["nodes"]} == {"x", "y", "z"} and len(res["edges"]) == 2
    assert sizes == [1, 1, 1]


class TestSearchNodesRanking:
    """`locate`'s ranking. Regression: results came back in storage order, so `charge` was listed
    after `charges` and `submit_charge`, and `limit=2` left the exact match out."""

    def _seed(self, graph):
        # stored in the order the Harbor graph holds them: the exact match last
        graph.query(
            """
            CREATE (:Function {id: 'python://pay/charges', name: 'charges'}),
                   (:Function {id: 'python://pay/submit_charge', name: 'submit_charge'}),
                   (:Function {id: 'extern://python/pay::charge', name: 'charge', resolved: false}),
                   (:Table {id: 'sql://db/CHARGE_LOG', name: 'CHARGE_LOG'}),
                   (:Function {id: 'python://pay/charge', name: 'charge'})
            """
        )

    def test_exact_then_prefix_then_substring(self, graph):
        self._seed(graph)

        ids = [n["id"] for n in gq.search_nodes(graph, None, "Charge", 10)]

        assert ids == [
            "python://pay/charge",          # exact, a real definition before its placeholder
            "extern://python/pay::charge",
            "python://pay/charges",         # prefix, shorter first
            "sql://db/CHARGE_LOG",
            "python://pay/submit_charge",   # substring
        ]

    def test_limit_keeps_the_exact_match(self, graph):
        self._seed(graph)

        assert [n["id"] for n in gq.search_nodes(graph, None, "charge", 1)] == ["python://pay/charge"]

    def test_kind_matches_in_any_case(self, graph):
        self._seed(graph)

        assert [n["id"] for n in gq.search_nodes(graph, "table", "charge", 10)] == ["sql://db/CHARGE_LOG"]

    @pytest.mark.parametrize("kind", ["Entity", "Embeddable", "Trigger", "Nope"])
    def test_system_labels_and_unknown_kinds_find_nothing(self, graph, kind):
        self._seed(graph)
        graph.query("MATCH (n:Function {id: 'python://pay/charge'}) SET n:Embeddable")
        graph.create_node_range_index("Trigger", "id")  # a label with an index but no nodes

        assert gq.search_nodes(graph, kind, "charge", 10) == []
        assert gq.resolve_kind(graph, kind) is None
        assert gq.node_kinds(graph) == ["Function", "Table"]

    def test_kinds_without_engine_stats_skip_index_only_labels(self, graph, monkeypatch):
        # The db.labels() fallback (no db.meta.stats) also lists a label only an index was made on.
        self._seed(graph)
        graph.create_node_range_index("Trigger", "id")
        monkeypatch.setattr(gq, "_meta_stats", lambda _graph: None)

        assert gq.node_kinds(graph) == ["Function", "Table"]
        assert gq.resolve_kind(graph, "trigger") is None and gq.resolve_kind(graph, "TABLE") == "Table"


def test_returned_entities_never_include_embedding(graph):
    """The `embedding` vector is stored on nodes for semantic search but must never ride along
    on a returned entity (any serialization path: lean list results + full/raw-cypher nodes)."""
    graph.query(
        "CREATE (:Function {id:'f1', name:'connect', source:'def connect(): ...', "
        "embedding:[0.1, 0.2, 0.3], _fingerprint:'abc'})"
    )
    # lean path (search / who_calls / impact / path lists)
    lean = gq.search_nodes(graph, None, "connect", 10)
    assert lean and lean[0]["properties"].get("name") == "connect"
    assert "embedding" not in lean[0]["properties"]
    assert "_fingerprint" not in lean[0]["properties"]

    # full path (get_context/neighbors center) and raw run_cypher both go through serialize_node
    detail = gq.run_read_query(graph, "MATCH (n:Function {id:'f1'}) RETURN n")
    node = next(n for n in detail["nodes"] if n["id"] == "f1")
    assert node["properties"].get("source")  # real properties are preserved
    assert "embedding" not in node["properties"]
    assert "_fingerprint" not in node["properties"]


def test_graph_schema_does_not_advertise_embedding_key(graph):
    """get_schema's property-key list must omit the internal `embedding` (and `_fingerprint`)
    keys, so an agent isn't even tempted to query the vector."""
    graph.query(
        "CREATE (:Function {id:'f1', name:'connect', source:'...', "
        "embedding:[0.1, 0.2], _fingerprint:'abc'})"
    )
    schema = gq.graph_schema(graph)
    fn_keys = schema["properties_by_label"].get("Function", [])
    assert "name" in fn_keys and "source" in fn_keys  # real keys advertised
    assert "embedding" not in fn_keys
    assert "_fingerprint" not in fn_keys


class TestCallersCalleesEdges:
    """callers()/callees() now return the connecting CALLS edges in the canonical directed shape
    (from -> to = caller -> callee, whichever way we traversed), so the result shows the actual
    call chain, not just a flat node set. Additive to the existing `nodes`/`direction` output."""

    def test_callees_return_directed_call_edges(self, graph):
        _seed_call_and_data_graph(graph)
        res = gq.callees(graph, "a", max_depth=2)
        assert {n["id"] for n in res["nodes"]} == {"b", "c"}
        assert {(e["from"], e["type"], e["to"]) for e in res["edges"]} == {
            ("a", "CALLS", "b"), ("a", "CALLS", "c"), ("b", "CALLS", "c"),
        }

    def test_callers_edges_always_point_caller_to_callee(self, graph):
        _seed_call_and_data_graph(graph)
        res = gq.callers(graph, "c", max_depth=2)
        assert {n["id"] for n in res["nodes"]} == {"a", "b"}
        # traversal was inward (<-CALLS-), but every edge is still emitted caller -> callee
        assert {(e["from"], e["type"], e["to"]) for e in res["edges"]} == {
            ("a", "CALLS", "c"), ("b", "CALLS", "c"), ("a", "CALLS", "b"),
        }

    def test_edge_resolution_provenance_is_surfaced_top_level(self, graph):
        graph.query("CREATE (x:Function {id:'x'})-[:CALLS {resolution:'inferred'}]->(y:Function {id:'y'})")
        edge = gq.callees(graph, "x", max_depth=1)["edges"][0]
        assert (edge["from"], edge["to"], edge["resolution"]) == ("x", "y", "inferred")


class TestCompactTraversalResponses:
    """The traversal tools (who_calls/callees/impact_of/find_path) must NOT echo the full
    `source` of the node the caller already identified by id, nor the full per-edge property
    bag -- that echo, repeated across a multi-call investigation, was the single largest
    avoidable token cost. get_context(id) remains the full-source escape hatch."""

    def test_center_echo_omits_source(self, graph):
        graph.query(
            "CREATE (x:Function {id:'x', name:'charge', source:'def charge(): ...body...'})"
            "-[:CALLS]->(y:Function {id:'y', name:'authorize', source:'def authorize(): ...'})"
        )
        for res in (
            gq.callers(graph, "y"),
            gq.callees(graph, "x"),
            gq.impact_of(graph, "x", direction="downstream"),
        ):
            assert res["center"]["name"]  # still self-describing (id/name/label kept)
            assert "source" not in res["center"]["properties"]
        # get_context (neighbors) is the detail tool -- it DOES keep the center source.
        assert gq.neighbors(graph, "x")["center"]["properties"].get("source")

    def test_find_path_endpoints_omit_source(self, graph):
        graph.query(
            "CREATE (x:Function {id:'x', source:'...body...'})-[:CALLS]->(y:Function {id:'y', source:'...'})"
        )
        res = gq.shortest_path(graph, "x", "y")
        assert res["found"]
        assert "source" not in res["from"]["properties"] and "source" not in res["to"]["properties"]

    def test_traversal_list_nodes_drop_duplication_and_internal_keys(self, graph):
        graph.query(
            "CREATE (a:Function {id:'a', name:'a', qualified_name:'m.a', linkage_key:'extern://a', "
            "signature:'a()', is_async:false, decorators:[], line_start:1})"
            "-[:CALLS]->(b:Function {id:'b', name:'b'})"
        )
        node = gq.callers(graph, "b", max_depth=1)["nodes"][0]
        assert node["id"] == "a" and node["name"] == "a"            # top-level identity preserved
        p = node["properties"]
        assert "id" not in p and "name" not in p                    # the top-level duplication is gone
        assert "linkage_key" not in p and "qualified_name" not in p  # internal / redundant dropped
        assert "is_async" not in p and "decorators" not in p        # empty / low-value dropped
        assert p.get("signature") == "a()" and p.get("line_start") == 1  # locating props survive

    def test_lean_edges_drop_the_full_property_bag(self, graph):
        graph.query(
            "CREATE (x:Function {id:'x'})-[:CALLS {resolution:'resolved', via:'http', "
            "argument_types:['int','str'], type_arguments:['T']}]->(y:Function {id:'y'})"
        )
        edge = gq.callees(graph, "x", max_depth=1)["edges"][0]
        assert (edge["from"], edge["to"], edge["type"]) == ("x", "y", "CALLS")
        assert edge["resolution"] == "resolved" and edge["via"] == "http"
        assert "properties" not in edge  # the full bag (argument_types/type_arguments) is gone


class TestTraceCrossesHttpSeam:
    """trace_entrypoint's closure follows CALLS AND transitively crosses the HTTP seam
    (caller -[:CALLS_API]-> APIEndpoint <-[:EXPOSES_ENDPOINT]- handler), so 'what does this
    endpoint do end to end' spans services/languages instead of stopping at the first repo."""

    def _seed_two_hop_system(self, graph):
        # web/gateway endpoint -> C# controller Method -> service Method -CALLS_API-> platform
        # endpoint <- Python Function handler -> billing.charge -> ledger.record
        graph.query(
            """
            CREATE (e1:APIEndpoint {id:'extern://http/POST:/api/orders', route:'/api/orders',
                                    http_method:'POST', provenance:'http-derived', resolved:true}),
                   (h1:Method   {id:'csharp://gw/ctrl.method.placeorder', name:'PlaceOrder'}),
                   (s1:Method   {id:'csharp://gw/svc.method.checkout',    name:'Checkout'}),
                   (e2:APIEndpoint {id:'extern://http/POST:/charge', route:'/charge',
                                    http_method:'POST', provenance:'http-derived', resolved:true}),
                   (h2:Function {id:'python://pc/module/api.func.charge_endpoint', name:'charge_endpoint'}),
                   (c1:Function {id:'python://pc/module/billing.func.charge', name:'charge'}),
                   (c2:Function {id:'python://pc/module/ledger.func.record', name:'record'})
            CREATE (h1)-[:EXPOSES_ENDPOINT]->(e1),
                   (h1)-[:CALLS]->(s1),
                   (s1)-[:CALLS_API]->(e2),
                   (h2)-[:EXPOSES_ENDPOINT]->(e2),
                   (h2)-[:CALLS]->(c1),
                   (c1)-[:CALLS]->(c2)
            """
        )

    def test_trace_from_endpoint_reaches_across_the_seam(self, graph):
        self._seed_two_hop_system(graph)

        result = gq.trace_entrypoint(graph, "extern://http/POST:/api/orders")

        names = {f["name"] for f in result["functions"]}
        # the gateway handler + service AND, across the HTTP seam, the Python handler and its callees
        assert names == {"PlaceOrder", "Checkout", "charge_endpoint", "charge", "record"}
        assert result["truncated"] is False

    def test_trace_seam_crossing_is_additive_when_no_seam(self, graph):
        # A plain CALLS chain with no CALLS_API behaves exactly as the old single-query closure.
        _seed_call_and_data_graph(graph)
        result = gq.trace_entrypoint(graph, "a")
        assert {f["name"] for f in result["functions"]} == {"LogChange", "DeepHelper"}


class TestTraceOrmMappedTables:
    """trace_entrypoint follows the ORM stitch's Class -MAPS_TO-> Table from the models in its
    closure into `tables_mapped`. Regression: ORM-backed code used to report no tables at all,
    because the trace collected them from READS/WRITES edges only."""

    def _seed_orm_service(self, graph):
        # place_order constructs Order (no __init__: CALLS -> the Class) and Payment (its own
        # __init__: CALLS -> the Method); Customer maps to a table but nothing in the closure uses it.
        graph.query(
            """
            CREATE (f:Function {id:'python://app/module/service.func.place_order', name:'place_order'}),
                   (o:Class    {id:'python://app/module/models.class.order', name:'Order'}),
                   (p:Class    {id:'python://app/module/models.class.payment', name:'Payment'}),
                   (pinit:Method {id:'python://app/module/models.class.payment.method.__init__', name:'__init__'}),
                   (c:Class    {id:'python://app/module/models.class.customer', name:'Customer'}),
                   (t1:Table  {id:'sql://db/table/orders', name:'orders'}),
                   (k1:Column {id:'sql://db/table/orders/column/id', name:'id'}),
                   (t2:Table  {id:'sql://db/table/payments', name:'payments'}),
                   (t3:Table  {id:'sql://db/table/customers', name:'customers'})
            CREATE (f)-[:CALLS]->(o), (f)-[:CALLS]->(pinit), (p)-[:HAS_METHOD]->(pinit),
                   (o)-[:MAPS_TO]->(t1), (o)-[:MAPS_TO]->(k1), (p)-[:MAPS_TO]->(t2), (c)-[:MAPS_TO]->(t3)
            """
        )

    def test_models_in_the_closure_report_their_tables(self, graph):
        self._seed_orm_service(graph)

        result = gq.trace_entrypoint(graph, "python://app/module/service.func.place_order")

        # Order through the Class, Payment through its __init__; not the unused Customer's table,
        # and never a mapped Column.
        assert {t["name"] for t in result["tables_mapped"]} == {"orders", "payments"}
        # MAPS_TO carries no read/write direction, so neither directed list guesses one.
        assert result["tables_read"] == [] and result["tables_written"] == []
        assert result["truncated"] is False

    def test_truncated_flag_set_when_mapped_limit_hit(self, graph):
        # One model mapped to the same table name in two schemas: one closure node, two tables.
        graph.query(
            """
            CREATE (f:Function {id:'f', name:'save'}), (o:Class {id:'o', name:'Order'}),
                   (t1:Table {id:'oracle://db.ORDERS', name:'ORDERS'}),
                   (t2:Table {id:'postgresql://db.orders', name:'orders'})
            CREATE (f)-[:CALLS]->(o), (o)-[:MAPS_TO]->(t1), (o)-[:MAPS_TO]->(t2)
            """
        )

        result = gq.trace_entrypoint(graph, "f", limit=1)

        assert result["truncated"] is True
        assert len(result["tables_mapped"]) == 1


class TestRunReadQueryTabular:
    """run_read_query returns `columns`/`rows` for result data that isn't a graph entity
    (projected properties, aggregations), while still returning graph nodes/edges for the canvas."""

    def _seed(self, graph):
        graph.query(
            "CREATE (:Function {id:'f1', name:'charge', origin:'project'}), "
            "(:Function {id:'f2', name:'eval', origin:'builtin'})"
        )

    def test_scalar_projection_returns_rows_keyed_by_column(self, graph):
        self._seed(graph)
        res = gq.run_read_query(graph, "MATCH (n:Function) RETURN n.name AS name, n.origin AS origin ORDER BY name")
        assert res["columns"] == ["name", "origin"]
        assert res["rows"] == [
            {"name": "charge", "origin": "project"},
            {"name": "eval", "origin": "builtin"},
        ]
        assert res["row_count"] == 2

    def test_aggregation_returns_rows(self, graph):
        self._seed(graph)
        res = gq.run_read_query(graph, "MATCH (n:Function) RETURN count(n) AS c")
        assert res["rows"] == [{"c": 2}]

    def test_nodes_and_scalars_coexist(self, graph):
        self._seed(graph)
        res = gq.run_read_query(graph, "MATCH (n:Function {id:'f1'}) RETURN n, n.name AS name")
        # backward-compat: the graph node is still harvested for the canvas view
        assert any(nd["id"] == "f1" for nd in res["nodes"])
        # tabular view carries both the (compacted) node and the scalar, keyed by column
        assert res["rows"][0]["name"] == "charge"
        assert res["rows"][0]["n"]["id"] == "f1"


def test_run_read_query_pages_through_the_whole_result(graph):
    # a capped answer says where the next page starts; the pages together are the whole result
    graph.query("UNWIND range(1, 7) AS i CREATE (:Function:Entity {id: 'f' + toString(i), n: i})")
    q = "MATCH (f:Function) RETURN f.n AS n ORDER BY n"
    pages, offset = [], 0
    while offset is not None:
        res = gq.run_read_query(graph, q, 3, offset=offset)
        assert res["row_count"] == 7
        pages.append([r["n"] for r in res["rows"]])
        offset = res["next_offset"]
    assert pages == [[1, 2, 3], [4, 5, 6], [7]]
    whole = gq.run_read_query(graph, q, 0)                     # 0: everything at once
    assert [r["n"] for r in whole["rows"]] == list(range(1, 8))
    assert whole["next_offset"] is None and whole["truncated"] is False
    nodes = gq.run_read_query(graph, "MATCH (f:Function) RETURN f ORDER BY f.n", 5, offset=5)
    assert [n["id"] for n in nodes["nodes"]] == ["f6", "f7"] and nodes["next_offset"] is None
    assert nodes["truncated"] is True                          # the last page is still not the whole result
    for bad in ({"limit": -1}, {"offset": -1}):                # would page forever on a negative next_offset
        with pytest.raises(ValueError):
            gq.run_read_query(graph, q, **bad)


def test_read_past_tests_restarts_in_order_after_an_unordered_first_read():
    # An unordered first read is an arbitrary subset: its highest key bounds nothing, so a production
    # symbol with a LOWER id than every test it returned must still be found. Reading on restarts in key
    # order (cursor ()) instead of continuing after the highest key seen (CodeRabbit, #1013).
    from auryn.core import graph_queries as gq

    nodes = {1: "prod", **{i: f"test{i}" for i in range(2, 12)}}
    cursors = []

    def read(cursor, size):
        cursors.append(cursor)
        if cursor is None:  # unordered: the engine happened to return the high-id tests
            return [(nodes[i], (i,)) for i in range(11, 11 - size, -1)]
        after = cursor[0] if cursor else 0
        return [(nodes[i], (i,)) for i in sorted(nodes) if i > after][:size]

    def classify(batch):
        return [(n, n.startswith("test")) for n in batch]

    kept, hidden, capped = gq.read_past_tests(read, classify, limit=1, size=3, include_tests=False,
                                              first_ordered=False)
    assert (kept, hidden, capped) == (["prod"], 2, False)  # the restart recounts: tests 2, 3 only
    assert cursors == [None, ()]

    # Every match a test: the cap stops a full read short of the end -- reported, not exhaustive.
    everything_tests = [(f"test{i}", (i,)) for i in range(1, 100)]
    kept, hidden, capped = gq.read_past_tests(
        lambda c, s: [r for r in everything_tests if r[1] > (c or (0,))][:s],
        classify, limit=1, size=3, include_tests=False)
    assert (kept, hidden, capped) == ([], 3 * gq.LOCATE_MAX_READS, True)
    kept, hidden, capped = gq.read_past_tests(  # a short read is the end: exhaustive, not capped
        lambda c, s: [r for r in everything_tests[:4] if r[1] > (c or (0,))][:s],
        classify, limit=1, size=3, include_tests=False)
    assert (kept, hidden, capped) == ([], 4, False)

    cursors.clear()  # an ordered first read continues after its highest key
    kept, _hidden, _capped = gq.read_past_tests(
        lambda c, s: [(nodes[i], (i,)) for i in sorted(nodes) if i > (c[0] if c else 0)][:s],
        classify, limit=1, size=3, include_tests=False)
    assert kept == ["prod"]


def test_run_read_query_pages_edges_with_their_rows(graph):
    # A page carries only the edges its rows hold (not every edge of the result, on every page), and
    # the nodes those edges join, so it draws on its own; together the pages hold every edge once.
    graph.query("UNWIND range(1, 6) AS i CREATE (:Function:Entity {id: 'f' + toString(i), n: i})")
    graph.query("MATCH (a:Function), (b:Function) WHERE b.n = a.n + 1 CREATE (a)-[:CALLS]->(b)")
    q = "MATCH (a:Function)-[r:CALLS]->(b:Function) RETURN r ORDER BY a.n"
    seen, offset = [], 0
    while offset is not None:
        res = gq.run_read_query(graph, q, 2, offset=offset)
        assert res["edge_count"] == 5 and len(res["edges"]) <= 2
        ids = {n["id"] for n in res["nodes"]}
        assert all(e["from"] in ids and e["to"] in ids for e in res["edges"])
        seen += [(e["from"], e["to"]) for e in res["edges"]]
        offset = res["next_offset"]
    assert seen == [(f"f{i}", f"f{i + 1}") for i in range(1, 6)]


def test_page_bounds_refuse_json_booleans():
    # isinstance(False, int) is True: `"limit": false` would mean "all", `"offset": true` would skip one
    for bad in ({"limit": False}, {"limit": True}, {"offset": True}, {"offset": 1.0}):
        with pytest.raises(ValueError):
            gq.check_page(bad.get("limit"), bad.get("offset"))
    gq.check_page(0, 0)
    gq.check_page(None, None)


class _CantLiftCap:
    """A graph whose connection may not change the server's config (a read-only ACL user)."""

    def __init__(self, g):
        self._g = g
        self._graph = self

    def __getattr__(self, name):
        return getattr(self._g, name)

    def execute_command(self, *args):
        if args[:2] == ("GRAPH.CONFIG", "SET"):
            from redis.exceptions import ResponseError
            raise ResponseError("NOPERM this user has no permissions to run the 'graph.config' command")
        return self._g.execute_command(*args)


@pytest.fixture
def server_cap_3(graph):
    """The server's RESULTSET_SIZE set to 3, as a restart puts back its default (10,000); restored after."""
    graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", 3)
    try:
        yield graph
    finally:
        graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", -1)


def test_run_read_query_lifts_the_server_result_cap(server_cap_3):
    graph = server_cap_3
    graph.query("UNWIND range(1, 7) AS i CREATE (:Function:Entity {id: 'f' + toString(i), n: i})")
    res = gq.run_read_query(graph, "MATCH (f:Function) RETURN f.n AS n ORDER BY n", 0)
    assert res["row_count"] == 7 and res["truncated"] is False and "server_capped" not in res


def test_run_read_query_reports_a_server_cap_it_cannot_lift(server_cap_3):
    graph = server_cap_3
    graph.query("UNWIND range(1, 7) AS i CREATE (:Function:Entity {id: 'f' + toString(i), n: i})")
    res = gq.run_read_query(_CantLiftCap(graph), "MATCH (f:Function) RETURN f.n AS n ORDER BY n", 0)
    assert res["row_count"] == 3                               # the server cut it ...
    assert res["server_capped"] is True and res["truncated"] is True and "RESULTSET_SIZE" in res["note"]
    small = gq.run_read_query(_CantLiftCap(graph), "MATCH (f:Function) RETURN f.n AS n ORDER BY n LIMIT 2", 0)
    assert small["truncated"] is False and "server_capped" not in small   # ... under the cap is whole


def test_run_read_query_next_offset_counts_rows_not_nodes(graph):
    # 3 disjoint edges = 3 rows but 6 endpoint nodes: the cursor must stop after the rows, not after the nodes
    graph.query("UNWIND range(1, 3) AS i CREATE (:Function:Entity {id: 'a' + toString(i), n: i})"
                "-[:CALLS]->(:Function:Entity {id: 'b' + toString(i)})")
    q = "MATCH (a:Function)-[r:CALLS]->() RETURN r ORDER BY a.n"
    offsets, offset = [], 0
    while offset is not None:
        offsets.append(offset)
        res = gq.run_read_query(graph, q, 2, offset=offset)
        assert res["rows"] and res["edges"]                    # no empty trailing page
        offset = res["next_offset"]
    assert offsets == [0, 2]
    one = gq.run_read_query(graph, "MATCH (a {id: 'a1'})-[r]->() RETURN r", 1)
    assert one["next_offset"] is None and one["truncated"] is False and len(one["nodes"]) == 2


def test_run_read_query_repeats_an_edge_on_every_page_whose_rows_hold_it(graph):
    graph.query("CREATE (:Function:Entity {id: 'a'})-[:CALLS]->(:Function:Entity {id: 'b'})")
    q = "MATCH ()-[r:CALLS]->() UNWIND [1, 2] AS k RETURN r, k ORDER BY k"
    for off in (0, 1):
        res = gq.run_read_query(graph, q, 1, offset=off)
        assert [(e["from"], e["to"]) for e in res["edges"]] == [("a", "b")], off
        assert {n["id"] for n in res["nodes"]} == {"a", "b"}
    whole = gq.run_read_query(graph, q, 0)
    assert len(whole["edges"]) == 1 and whole["edge_count"] == 1   # once per page, counted once


def test_run_read_query_counts_a_capped_endpoint_lookup(server_cap_3):
    # 2 rows fit under the cap, but their 4 endpoints don't: a cut lookup silently dropped an edge
    graph = server_cap_3
    graph.query("UNWIND range(1, 2) AS i CREATE (:Function:Entity {id: 'a' + toString(i)})"
                "-[:CALLS]->(:Function:Entity {id: 'b' + toString(i)})")
    res = gq.run_read_query(_CantLiftCap(graph), "MATCH ()-[r:CALLS]->() RETURN r", 0)
    assert res["row_count"] == 2
    assert res["server_capped"] is True and res["truncated"] is True
