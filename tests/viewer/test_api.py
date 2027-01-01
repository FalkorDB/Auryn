"""Integration test: seed a graph via SQLIngestor, then drive the viewer's Flask API
against a real FalkorDB -- reusing the same fixtures as the SQL ingestor tests."""

from __future__ import annotations

import sqlalchemy as sa

from auryn.core.embeddings import FastEmbedEmbedder
from auryn.core.embeddings.worker import build_lexical_index
from auryn.core.graph_client import GraphWriter
from auryn.ingestors.sql.config import SQLSourceConfig
from auryn.ingestors.sql.ingestor import SQLIngestor
from auryn.viewer import app as viewer_app
from auryn.viewer.app import create_app


def _build_sample_db(db_path) -> str:
    dsn = f"sqlite:///{db_path}"
    engine = sa.create_engine(dsn)
    metadata = sa.MetaData()

    sa.Table(
        "authors",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
    )
    sa.Table(
        "books",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column(
            "author_id",
            sa.Integer,
            sa.ForeignKey("authors.id", name="fk_books_author_id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    metadata.create_all(engine)
    engine.dispose()
    return dsn


def _seeded_client(tmp_path, graph, falkordb_connection):
    """Ingests the sample DB into `graph`, returns (Flask test client, graph name)."""
    dsn = _build_sample_db(tmp_path / "sample.db")
    SQLIngestor(SQLSourceConfig(dsn=dsn, database_name="sample")).run(GraphWriter(graph))
    app = create_app(falkordb_connection)
    return app.test_client(), graph.name


def test_list_graphs_includes_seeded_graph(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get("/api/graphs")

    assert resp.status_code == 200
    assert graph_name in resp.get_json()


def test_loopback_viewer_serves_loopback_host_names_only(falkordb_connection):
    """DNS rebinding: a page that resolves its own name to 127.0.0.1 reaches the viewer with THAT
    name in Host. Bound to loopback (the default) it answers only to loopback names; bound
    elsewhere on purpose (`--host 0.0.0.0`) it serves whatever name it is reached under."""
    client = create_app(falkordb_connection).test_client()
    for host in ("localhost", "LOCALHOST:8080", "localhost.:8080", "127.0.0.1:8080", "127.0.0.2:8080", "[::1]:8080", "[::1]"):
        assert client.get("/api/graphs", headers={"Host": host}).status_code == 200, host
    for host in ("evil.example", "evil.example:8080", "localhost.evil.example:8080", "10.0.0.5:8080"):
        assert client.get("/api/graphs", headers={"Host": host}).status_code == 403, host
    assert b"Host not allowed" in client.get("/api/graphs", headers={"Host": "evil.example"}).data  # says why

    # a loopback bind is one whatever its spelling -- the guard must not depend on the literal
    for bind in ("localhost", "127.0.0.2", "::1", "0:0:0:0:0:0:0:1"):
        other = create_app(falkordb_connection, bind).test_client()
        assert other.get("/api/graphs", headers={"Host": "evil.example:8080"}).status_code == 403, bind
        assert other.get("/api/graphs", headers={"Host": "127.0.0.1:8080"}).status_code == 200, bind

    # ...including spellings only the OS resolver accepts (all bind 127.0.0.1); an unresolvable
    # bind name fails closed
    for bind in ("127.1", "2130706433", "0x7f.1", "no-such-host.invalid"):
        other = create_app(falkordb_connection, bind).test_client()
        assert other.get("/api/graphs", headers={"Host": "evil.example:8080"}).status_code == 403, bind
        assert other.get("/api/graphs", headers={"Host": f"{bind}:8080"}).status_code == 200, bind

    exposed = create_app(falkordb_connection, "0.0.0.0").test_client()
    assert exposed.get("/api/graphs", headers={"Host": "box.lan:8080"}).status_code == 200


def test_an_ipv4_mapped_loopback_bind_keeps_the_host_check(falkordb_connection, monkeypatch):
    """`--host ::ffff:127.0.0.1` binds IPv4 loopback, but the `ipaddress` of older Python 3.12
    releases calls that address not loopback (as patched here). The check reads its IPv4 form."""
    import ipaddress

    monkeypatch.setattr(ipaddress.IPv6Address, "is_loopback", property(lambda self: self._ip == 1))
    client = create_app(falkordb_connection, "::ffff:127.0.0.1").test_client()
    assert client.get("/api/graphs", headers={"Host": "evil.example:8080"}).status_code == 403


def test_overview_reports_correct_counts(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/overview")

    assert resp.status_code == 200
    data = resp.get_json()
    node_counts = {row["label"]: row["count"] for row in data["nodes"]}
    edge_counts = {row["type"]: row["count"] for row in data["edges"]}
    # authors/books each have an (anonymous, single-column) primary key, which the SQL
    # ingestor now models as its own Constraint node rather than just a Column flag.
    assert node_counts == {"Database": 1, "Schema": 1, "Table": 2, "Column": 5, "Constraint": 2}
    assert edge_counts == {
        "HAS_SCHEMA": 1,
        "HAS_TABLE": 2,
        "HAS_COLUMN": 5,
        "REFERENCES": 1,
        "HAS_CONSTRAINT": 2,
        "CONSTRAINS": 2,
    }


def test_all_returns_every_node_and_edge_untruncated(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/all")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["truncated"] is False
    # Database, Schema, 2 Table, 5 Column, 2 Constraint (see test_overview above)
    assert len(data["nodes"]) == 11
    assert len(data["edges"]) == sum(
        [1, 2, 5, 1, 2, 2]
    )  # HAS_SCHEMA, HAS_TABLE, HAS_COLUMN, REFERENCES, HAS_CONSTRAINT, CONSTRAINS


def test_all_respects_a_limit_and_reports_truncation(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/all", query_string={"limit": 3})

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["truncated"] is True
    assert len(data["nodes"]) == 3
    included_ids = {n["id"] for n in data["nodes"]}
    # Every edge's endpoints must be among the 3 nodes actually returned -- an edge
    # to a node outside the cap would make vis-network error out client-side.
    for edge in data["edges"]:
        assert edge["from"] in included_ids
        assert edge["to"] in included_ids


def test_roots_returns_only_the_database_node(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/roots")

    assert resp.status_code == 200
    roots = resp.get_json()
    assert len(roots) == 1
    assert roots[0]["label"] == "Database"
    assert roots[0]["id"] == "sqlite://sample"


def test_search_finds_table_by_name(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/search", query_string={"label": "Table", "q": "book"})

    assert resp.status_code == 200
    assert [row["name"] for row in resp.get_json()] == ["books"]


def test_node_detail_returns_full_properties(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/node", query_string={"id": "sqlite://sample"})

    assert resp.status_code == 200
    node = resp.get_json()
    assert node["label"] == "Database"
    assert node["properties"]["name"] == "sample"


def test_node_detail_missing_node_returns_404(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/node", query_string={"id": "does-not-exist"})

    assert resp.status_code == 404


def test_neighbors_expands_database_to_schema(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/neighbors", query_string={"id": "sqlite://sample"})

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["center"]["label"] == "Database"
    assert [n["label"] for n in data["nodes"]] == ["Schema"]
    assert data["edges"] == [
        {
            "from": "sqlite://sample",
            "to": "sqlite://sample.main",
            "type": "HAS_SCHEMA",
            "properties": {},
        }
    ]


def test_path_finds_directed_connection(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(
        f"/api/graphs/{graph_name}/path",
        query_string={"from": "sqlite://sample", "to": "sqlite://sample.main"},
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["found"] is True
    assert data["hops"] == 1
    assert [n["id"] for n in data["nodes"]] == ["sqlite://sample", "sqlite://sample.main"]
    assert (data["edges"][0]["from"], data["edges"][0]["type"], data["edges"][0]["to"]) == (
        "sqlite://sample", "HAS_SCHEMA", "sqlite://sample.main",
    )


def test_path_direction_matters(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    # the schema doesn't point back up to the database, so directed finds nothing...
    directed = client.get(
        f"/api/graphs/{graph_name}/path",
        query_string={"from": "sqlite://sample.main", "to": "sqlite://sample", "directed": "true"},
    ).get_json()
    assert directed["found"] is False

    # ...but undirected traverses the HAS_SCHEMA edge backwards and connects them.
    undirected = client.get(
        f"/api/graphs/{graph_name}/path",
        query_string={"from": "sqlite://sample.main", "to": "sqlite://sample", "directed": "false"},
    ).get_json()
    assert undirected["found"] is True
    assert undirected["hops"] == 1


def test_path_requires_both_endpoints(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(f"/api/graphs/{graph_name}/path", query_string={"from": "sqlite://sample"})

    assert resp.status_code == 400


def test_path_missing_node_is_404(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)

    resp = client.get(
        f"/api/graphs/{graph_name}/path",
        query_string={"from": "sqlite://sample", "to": "does-not-exist"},
    )

    assert resp.status_code == 404


def test_query_refuses_json_booleans_as_page_bounds(tmp_path, graph, falkordb_connection):
    # isinstance(False, int) is True: `"limit": false` would have meant "every row"
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)
    for bad in ({"limit": False}, {"offset": True}):
        resp = client.post(f"/api/graphs/{graph_name}/query", json={"cypher": "MATCH (n) RETURN n", **bad})
        assert resp.status_code == 400, bad
    ok = client.post(f"/api/graphs/{graph_name}/query", json={"cypher": "MATCH (n) RETURN n", "limit": 0})
    assert ok.status_code == 200


def test_a_public_viewer_serves_graph_reads_only(tmp_path, graph, falkordb_connection, monkeypatch):
    """A viewer anyone can reach: no git sync, git endpoints or AI naming, no embedding model, and no
    request returns more than PUBLIC_MAX_RESULTS results."""
    from auryn.viewer import app as viewer_app

    dsn = _build_sample_db(tmp_path / "sample.db")
    SQLIngestor(SQLSourceConfig(dsn=dsn, database_name="sample")).run(GraphWriter(graph))
    monkeypatch.setattr(viewer_app, "PUBLIC_MAX_RESULTS", 2)
    client = create_app(falkordb_connection, "0.0.0.0", public=True).test_client()
    g = f"/api/graphs/{graph.name}"
    assert client.get("/api/graphs").status_code == 200
    assert client.get(f"{g}/overview").status_code == 200
    for method, path in (("get", "git-projects"), ("get", "git-refs?project_id=x"), ("post", "git-sync"),
                         ("post", "community-names")):
        resp = getattr(client, method)(f"{g}/{path}", json={"communities": [{"members": ["a"]}]})
        assert resp.status_code == 404 and resp.get_json()["sync_unavailable"], path  # a git card says why
    # every request is capped, whatever limit it asks for
    whole = client.get(f"{g}/all?limit=100").get_json()
    assert len(whole["nodes"]) == 2 and len(whole["edges"]) <= 2
    assert len(client.get(f"{g}/search?q=a&limit=100").get_json()) <= 2
    page = client.post(f"{g}/query", json={"cypher": "MATCH (n) RETURN n", "limit": 0}).get_json()  # 0: all
    assert len(page["rows"]) == 2 and page["truncated"]
    # a public query never changes the server's RESULTSET_SIZE, a setting every client shares
    from auryn.core import graph_client

    lifts = []  # recorded, not raised: read_cap swallows a failed lift
    monkeypatch.setattr(graph_client, "lift_resultset_cap", lambda *a, **k: lifts.append(a))
    assert client.post(f"{g}/query", json={"cypher": "RETURN 1"}).status_code == 200
    assert lifts == []
    # ... and so are the nodes in a row: one collection can hold the whole graph
    resp = client.post(f"{g}/query", json={"cypher": "MATCH (n) RETURN collect(n)"})
    assert resp.status_code == 400 and "narrow the query" in resp.get_json()["error"]
    resp = client.post(f"{g}/query", json={"cypher": "MATCH (n) RETURN {items: collect(n)}"})  # ... or a map
    assert resp.status_code == 400 and "narrow the query" in resp.get_json()["error"]
    # ... or one node repeated: the answer's size is bounded, not only its distinct nodes
    monkeypatch.setattr(viewer_app, "PUBLIC_MAX_QUERY_BYTES", 20_000)
    resp = client.post(f"{g}/query", json={"cypher": "MATCH (n) WITH n LIMIT 1 UNWIND range(1, 500) AS i RETURN collect(n)"})
    assert resp.status_code == 400 and "narrow the query" in resp.get_json()["error"]
    monkeypatch.setattr(viewer_app, "PUBLIC_MAX_QUERY_BYTES", 4 * 1024 * 1024)
    # nor a body over the cap
    monkeypatch.setattr(viewer_app, "PUBLIC_MAX_BODY_BYTES", 100)
    big = create_app(falkordb_connection, "0.0.0.0", public=True).test_client()
    assert big.post(f"{g}/query", json={"cypher": "RETURN 1", "pad": "x" * 200}).status_code == 413
    # community assignments: only for the canvas's nodes, never the whole graph at once
    assert client.post(f"{g}/communities", json={}).status_code == 400
    assert client.post(f"{g}/communities", json={"ids": ["a", "b", "c"]}).status_code == 400
    assert client.post(f"{g}/communities", json={"ids": ["sqlite://sample"]}).status_code in (200, 400)
    # semantic search loads no model: keyword ranking only
    monkeypatch.setattr("auryn.core.embeddings.get_embedder", lambda *a: (_ for _ in ()).throw(AssertionError("model loaded")))
    hits = client.get(f"{g}/search-semantic?q=books").get_json()
    assert [h["name"] for h in hits] == ["books"]  # no index here: found by name


def test_semantic_search_loads_no_model_for_a_graph_without_vectors(graph, falkordb_connection, monkeypatch):
    loaded = []
    monkeypatch.setattr(FastEmbedEmbedder, "_ensure_model", lambda self: loaded.append(self.model_id))
    graph.query("CREATE (:Function {id: 'f', name: 'connect', doc: 'Open a connection.'})")
    build_lexical_index(GraphWriter(graph))
    client = create_app(falkordb_connection).test_client()
    hits = client.get(f"/api/graphs/{graph.name}/search-semantic?q=connection").get_json()
    assert [h["id"] for h in hits] == ["f"] and loaded == []


def test_a_private_viewer_keeps_its_git_endpoints(tmp_path, graph, falkordb_connection):
    client, graph_name = _seeded_client(tmp_path, graph, falkordb_connection)
    assert client.get(f"/api/graphs/{graph_name}/git-projects").status_code == 200


def test_a_public_viewer_keeps_the_databases_errors_to_its_log(graph, falkordb_connection, monkeypatch, caplog):
    """A visitor gets a fixed message; the database's own goes to the server log. So does a local viewer's user."""
    graph.query("CREATE (:Table {id: 'a'})")
    g = f"/api/graphs/{graph.name}"
    db_error = "Something broke: secret_detail"
    calls = [
        ("shortest_path", lambda c: c.get(f"{g}/path?from=a&to=a")),
        ("detect_communities", lambda c: c.post(f"{g}/communities", json={"ids": ["a"]})),
        ("run_read_query", lambda c: c.post(f"{g}/query", json={"cypher": "RETURN 1"})),
    ]
    public = create_app(falkordb_connection, "0.0.0.0", public=True).test_client()
    local = create_app(falkordb_connection, "0.0.0.0").test_client()

    for name, call in calls:
        def fail(*args, message=db_error, **kwargs):
            raise RuntimeError(message)

        monkeypatch.setattr(f"auryn.viewer.app.queries.{name}", fail)
        caplog.clear()
        resp = call(public)
        assert (resp.status_code, resp.get_json()) == (400, {"error": "query failed"}), name
        [record] = [r for r in caplog.records if r.name == "auryn.viewer.app"]
        assert repr(RuntimeError(db_error)) in record.getMessage(), name
        assert record.exc_info is None, name  # a visitor can fail queries at will: no traceback each time
        resp = call(local)
        assert (resp.status_code, resp.get_json()) == (400, {"error": viewer_app.LOCAL_QUERY_FAILED}), name

        monkeypatch.setattr(f"auryn.viewer.app.queries.{name}",
                            lambda *a, **k: fail(message="Query timed out: secret_detail"))
        resp = call(public)
        assert resp.status_code == 400, name
        if name == "shortest_path":  # the path search's own hint, which names no database detail
            assert resp.get_json()["error"].startswith("path search timed out"), name
            assert "secret_detail" not in resp.get_json()["error"], name
        else:
            assert resp.get_json() == {"error": "query timed out"}, name

    # an encoded line break in the path stays on the log line it belongs to
    caplog.clear()
    assert public.post("/api/graphs/x%0D%0Aforged/communities", json={"ids": ["a"]}).status_code == 400
    assert [r.getMessage() for r in caplog.records if r.name == "auryn.viewer.app"] == [
        r"POST '/api/graphs/x\r\nforged/communities': graph query failed: RuntimeError('Query timed out: secret_detail')"
    ]

    # a ValueError from the database layer is the database's, not a bad argument: it stays in the log too
    def value_error(*args, **kwargs):
        raise ValueError(db_error)

    monkeypatch.setattr("auryn.viewer.app.queries.shortest_path", value_error)
    caplog.clear()
    resp = public.get(f"{g}/path?from=a&to=a")
    assert (resp.status_code, resp.get_json()) == (400, {"error": "query failed"})
    assert [repr(ValueError(db_error)) in r.getMessage() for r in caplog.records if r.name == "auryn.viewer.app"] == [True]

    # a bad argument is the caller's own, and says what to change
    monkeypatch.undo()
    for depth in (100000, 0):  # 0 too: it is out of range, not "the default"
        resp = public.get(f"{g}/path?from=a&to=a&max_depth={depth}")
        assert resp.status_code == 400, depth
        assert "max_depth must be between" in resp.get_json()["error"], depth


def test_a_public_viewer_still_expands_to_everything(tmp_path, graph, falkordb_connection, monkeypatch):
    """Each public request is capped, but expanding is not: paging through a node's neighbors, or
    through the whole graph, returns all of them -- every node and every edge, once."""
    from auryn.viewer import app as viewer_app

    dsn = _build_sample_db(tmp_path / "sample.db")
    SQLIngestor(SQLSourceConfig(dsn=dsn, database_name="sample")).run(GraphWriter(graph))
    monkeypatch.setattr(viewer_app, "PUBLIC_MAX_RESULTS", 2)
    client = create_app(falkordb_connection, "0.0.0.0", public=True).test_client()
    g = f"/api/graphs/{graph.name}"
    want_nodes = {r[0] for r in graph.ro_query("MATCH (n) RETURN n.id").result_set}
    want_edges = sorted(tuple(r) for r in graph.ro_query("MATCH (a)-[r]->(b) RETURN a.id, type(r), b.id").result_set)
    assert len(want_nodes) > 2  # more than one page

    nodes, after, pages = set(), -1, 0
    while after is not None:  # its nodes, a capped page at a time ...
        page = client.get(f"{g}/all?limit=100&after={after}").get_json()
        assert len(page["nodes"]) <= 2
        nodes |= {n["id"] for n in page["nodes"]}
        after, pages = page["next"], pages + 1
    assert nodes == want_nodes and pages > 1
    edges, after, pages = [], -1, 0
    while after is not None:  # ... then its edges
        page = client.get(f"{g}/all?limit=100&edges_after={after}").get_json()
        assert len(page["edges"]) <= 2
        edges += [(e["from"], e["type"], e["to"]) for e in page["edges"]]
        after, pages = page["next"], pages + 1
    assert sorted(edges) == want_edges and pages > 1

    # the busiest node: all of its neighbors, a capped page at a time
    hub = graph.ro_query("MATCH (n)--(m) RETURN n.id, count(m) AS c ORDER BY c DESC LIMIT 1").result_set[0][0]
    want = {r[0] for r in graph.ro_query("MATCH (n:Entity {id: $id})--(m) RETURN m.id", {"id": hub}).result_set}
    assert len(want) > 2
    got, offset = set(), 0
    for _ in range(50):  # bounded: a server that ignores `offset` must fail, not hang
        page = client.get(f"{g}/neighbors?id={hub}&limit=100&offset={offset}").get_json()
        assert len(page["nodes"]) <= 2  # both directions together
        got |= {n["id"] for n in page["nodes"]}
        if not page["truncated"]:
            break
        offset += page["page_size"]
    assert got == want


def test_the_viewer_names_the_graph_to_open_on(falkordb_connection):
    """A visitor who hasn't picked a graph sees `default_graph`; without one the page waits for a pick."""
    assert create_app(falkordb_connection).test_client().get("/api/viewer").get_json()["default_graph"] is None
    client = create_app(falkordb_connection, public=True, default_graph="shop").test_client()
    assert client.get("/api/viewer").get_json() == {"default_graph": "shop", "public": True}


def test_a_failed_query_answers_what_kind_of_mistake_it_was_never_the_databases_text(
        graph, falkordb_connection, caplog):
    """Real FalkorDB errors: each answers a fixed message by its kind, on a local and a public viewer
    alike, and the database's own text (which names the query's parts) stays in the server log."""
    graph.query("CREATE (:Table {id: 'a'})")
    g = f"/api/graphs/{graph.name}"
    cases = {
        "MATCH (zz_secret RETURN zz_secret": "the query has a syntax error",
        "RETURN zz_secret(1)": "the query calls a function or procedure the database doesn't have",
        "RETURN zz_secret": "the query uses a variable it doesn't define",
        "CREATE (:zz_secret)": "only read queries run here: the query would change the graph",
        "RETURN toInteger([1]) AS zz_secret": "the query applies a function or operator to a value of the wrong type",
        "RETURN 1/0 AS zz_secret": "the query divides by zero",
    }
    for public in (False, True):
        client = create_app(falkordb_connection, "0.0.0.0", public=public).test_client()
        for cypher, want in cases.items():
            caplog.clear()
            resp = client.post(f"{g}/query", json={"cypher": cypher})
            assert (resp.status_code, resp.get_json()) == (400, {"error": want}), (public, cypher)
            assert "zz_secret" not in resp.get_data(as_text=True), (public, cypher)
            logged = [r.getMessage() for r in caplog.records if r.name == "auryn.viewer.app"]
            assert len(logged) == 1 and "graph query failed" in logged[0], (public, cypher)
    assert graph.ro_query("MATCH (n:zz_secret) RETURN count(n)").result_set == [[0]]  # refused, not written


def test_ai_naming_failures_answer_a_fixed_message(graph, falkordb_connection, monkeypatch, caplog):
    """The LLM call's error (an SDK message, a request id, an account detail) goes to the log only."""
    client = create_app(falkordb_connection, "0.0.0.0").test_client()
    url = f"/api/graphs/{graph.name}/community-names"
    body = {"communities": [{"samples": ["a"], "size": 1}]}

    def boom(*args, **kwargs):
        raise RuntimeError("401 invalid x-api-key sk-ant-zz_secret")

    def missing(*args, **kwargs):
        raise ImportError("No module named 'anthropic' (zz_secret)")

    for fail, want in ((boom, "no API credential"), (missing, "anthropic package isn't installed")):
        monkeypatch.setattr("auryn.viewer.community_names.label_communities", fail)
        caplog.clear()
        resp = client.post(url, json=body)
        assert resp.status_code == 503 and want in resp.get_json()["error"]
        assert "zz_secret" not in resp.get_data(as_text=True)
        assert any("AI naming unavailable" in r.getMessage() for r in caplog.records if r.name == "auryn.viewer.app")


def test_an_unreachable_remote_is_named_without_its_credentials():
    tail = ": the details are in the viewer's log"
    for uri, shown in [
        ("https://user:tok_zz@example.com/a/b.git", "the remote at example.com"),
        ("https://example.com/a.git?access_token=tok_zz#frag_zz", "the remote at example.com"),
        ("ssh://git@example.com:2222/a.git", "the remote at example.com"),
        ("https://[2001:db8::1]/a.git", "the remote at [2001:db8::1]"),
        ("private_user@example.com:a/b.git", "the remote at example.com"),
        ("https://user:tok_zz@[broken/repo.git", "the project's remote"),  # doesn't parse: not shown
        ("https:/alice:tok_zz@example.com/repo.git", "the project's remote"),  # no authority
        ("https::https://user:tok_zz@example.com/a.git", "the project's remote"),  # helper-qualified
        ("https:/example.com/a.git?access_token=tok_zz", "the project's remote"),
        ("example.com:repos/a.git?access_token=tok_zz", "the remote at example.com"),
        ("relative/repo?token=tok_zz", "the project's remote"),
        ("/srv/repo", "'/srv/repo'"),
        ("C:\\repos\\a", "'C:\\repos\\a'"),
    ]:
        assert viewer_app._unreachable(uri) == f"couldn't reach {shown}{tail}", uri


def test_a_logged_error_carries_no_credentials():
    for message in ("git fetch https://user:tok_zz@example.com/a.git?access_token=tok_zz&x=1 failed",
                    "git fetch https://alice:p'tok_zz@example.com/a.git failed",
                    "401 invalid x-api-key sk-ant-tok_zz_abcdef", "Authorization: Bearer tok_zz",
                    "fetch https://example.com/a.git?access_token='tok_zz' failed",
                    "x" * 1990 + " https://user:tok_zz@example.com/a.git"):  # a cut mid-URL
        logged = viewer_app._redacted(repr(RuntimeError(message)))
        assert "tok_zz" not in logged, message
    assert "example.com/a.git" in viewer_app._redacted("https://u:p@example.com/a.git")
    assert len(viewer_app._redacted("a" * 100_000)) == viewer_app._LOG_CHARS  # a huge value costs nothing


def test_a_quoted_name_in_the_query_doesnt_pick_the_message(graph, falkordb_connection):
    """A variable named `unknown function` is an undefined variable, whatever its name says."""
    graph.query("CREATE (:Table {id: 'a'})")
    client = create_app(falkordb_connection, "0.0.0.0").test_client()
    resp = client.post(f"/api/graphs/{graph.name}/query", json={"cypher": "RETURN `unknown function`"})
    assert resp.get_json() == {"error": "the query uses a variable it doesn't define"}
