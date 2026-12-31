"""forget/list (ADR 0003): drop a dedicated graph, project-scoped delete in a shared graph
(prefix-collision safe), and DETACH cleanup of inbound cross-repo edges."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from auryn.core import lifecycle
from auryn.core.graph_client import GraphWriter
from auryn.core.ingest import ingest_directory


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def _ingest(client, graph_name: str, path: Path, project: str) -> None:
    ingest_directory(GraphWriter(client.select_graph(graph_name)), str(path),
                     project_name=project, deep="off", auto_install=False)


def _count(g, cypher: str, params=None) -> int:
    return g.ro_query(cypher, params or {}).result_set[0][0]


def test_forget_dedicated_graph_is_dropped(falkordb_connection, tmp_path):
    client = falkordb_connection
    gname = f"ded_{uuid4().hex}"
    _write(tmp_path / "a", {"a.py": "def f():\n    return 1\n"})
    _ingest(client, gname, tmp_path / "a", "a")

    infos = {gi.graph_name: gi for gi in lifecycle.list_ingested(client)}
    assert gname in infos and any(p.name == "a" for p in infos[gname].projects)

    plan = lifecycle.plan_forget(client, gname)
    assert plan.mode == "drop_graph"
    lifecycle.execute_forget(client, plan)
    assert gname not in client.list_graphs()


def test_forget_project_in_shared_graph_is_prefix_safe(falkordb_connection, tmp_path):
    client = falkordb_connection
    gname = f"shared_{uuid4().hex}"
    _write(tmp_path / "acme", {"m.py": "def f():\n    return 1\n"})
    _write(tmp_path / "acmeapi", {"m.py": "def g():\n    return 2\n"})
    _ingest(client, gname, tmp_path / "acme", "acme")
    _ingest(client, gname, tmp_path / "acmeapi", "acme-api")  # "acme" is a string prefix of "acme-api"
    g = client.select_graph(gname)
    try:
        # forgetting the whole graph is ambiguous (two repos) -> must name the project
        with pytest.raises(lifecycle.ForgetError):
            lifecycle.plan_forget(client, gname)

        plan = lifecycle.plan_forget(client, gname, "acme")
        assert plan.mode == "drop_project" and plan.nodes > 0
        lifecycle.execute_forget(client, plan)

        names = {r[0] for r in g.ro_query("MATCH (p:Project) RETURN p.name").result_set}
        assert names == {"acme-api"}, "forget acme must leave acme-api (prefix-collision safe)"
        assert _count(g, "MATCH (n) WHERE n.id STARTS WITH 'python://acme/' RETURN count(n)") == 0
        assert _count(g, "MATCH (n) WHERE n.id STARTS WITH 'python://acme-api/' RETURN count(n)") > 0
    finally:
        g.delete()


def test_forget_demotes_inbound_cross_repo_edges(falkordb_connection, tmp_path):
    # ADR 0004: forgetting the target repo does NOT orphan the caller's edge -- it demotes the
    # target to a placeholder so the caller keeps an (now unresolved) reference.
    client = falkordb_connection
    gname = f"xrepo_{uuid4().hex}"
    _write(tmp_path / "aa", {"m.py": "def af():\n    return 1\n"})
    _write(tmp_path / "bb", {"n.py": "def bf():\n    return 2\n"})
    _ingest(client, gname, tmp_path / "aa", "aa")
    _ingest(client, gname, tmp_path / "bb", "bb")
    g = client.select_graph(gname)
    try:
        aid = g.ro_query("MATCH (f:Function) WHERE f.id STARTS WITH 'python://aa/' RETURN f.id LIMIT 1").result_set[0][0]
        bid = g.ro_query("MATCH (f:Function) WHERE f.id STARTS WITH 'python://bb/' RETURN f.id LIMIT 1").result_set[0][0]
        blink = g.ro_query("MATCH (f:Function {id:$b}) RETURN f.linkage_key", {"b": bid}).result_set[0][0]
        # a cross-repo call edge aa.af -> bb.bf (what real cross-repo resolution would create)
        g.query("MATCH (a:Function {id:$a}), (b:Function {id:$b}) MERGE (a)-[:CALLS]->(b)", {"a": aid, "b": bid})

        lifecycle.execute_forget(client, lifecycle.plan_forget(client, gname, "bb"))

        assert _count(g, "MATCH (f:Function {id:$a}) RETURN count(f)", {"a": aid}) == 1   # caller repo survives
        assert _count(g, "MATCH (f:Function {id:$b}) RETURN count(f)", {"b": bid}) == 0   # target repo gone
        # the caller keeps its call -- demoted onto a placeholder at the target's linkage
        rows = g.ro_query(
            "MATCH (:Function {id:$a})-[e:CALLS]->(t) RETURN t.id, t.resolved, e.resolution", {"a": aid}
        ).result_set
        assert len(rows) == 1
        tid, resolved, resn = rows[0]
        assert tid == blink and resolved is False and resn == "external"
    finally:
        g.delete()


# Three repos in two languages, joined through every seam a shared graph stitches: a TS caller ->
# HTTP -> a FastAPI handler (a `pyapi://` route), a cross-repo Python call, a Kafka topic between a
# publisher and a subscriber, and `extern://` placeholders used by one repo (json, uuid) or two (kafka).
_SYSTEM = {
    "web": {
        "src/client.ts": (
            "export async function placeOrder(items: string[]) {\n"
            '  return fetch("/api/orders", { method: "POST", body: JSON.stringify(items) });\n'
            "}\n"
            "export async function getOrder(id: string) {\n"
            "  return fetch(`/api/orders/${id}`);\n"
            "}\n"
        ),
    },
    "orders": {
        "orders/__init__.py": "",
        "orders/api.py": (
            "from fastapi import FastAPI\n"
            "from orders.service import place_order\n\n"
            "app = FastAPI()\n\n\n"
            '@app.post("/api/orders")\n'
            "def create_order(payload):\n"
            "    return place_order(payload)\n\n\n"
            '@app.get("/api/orders/{order_id}")\n'
            "def read_order(order_id):\n"
            "    return order_id\n"
        ),
        "orders/service.py": (
            "import json\n"
            "from kafka import KafkaProducer\n"
            "from pay.charges import charge\n\n\n"
            "def place_order(payload):\n"
            "    charge(payload, 100)\n"
            '    KafkaProducer().send("order.placed", json.dumps(payload))\n'
        ),
    },
    "pay": {
        "pay/__init__.py": "",
        "pay/charges.py": (
            "import uuid\n"
            "from kafka import KafkaConsumer\n\n\n"
            "def charge(customer, amount):\n"
            "    return str(uuid.uuid4())\n\n\n"
            "def listen():\n"
            '    KafkaConsumer().subscribe(["order.placed"])\n'
        ),
    },
}


def _shape(g) -> tuple[set, set, dict]:
    """What two graphs must agree on: node ids, (source, type, target) edges, and each HTTP
    endpoint's `resolved` flag."""
    nodes = {r[0] for r in g.ro_query("MATCH (n) RETURN n.id").result_set}
    edges = {tuple(r) for r in g.ro_query("MATCH (a)-[e]->(b) RETURN a.id, type(e), b.id").result_set}
    resolved = dict(g.ro_query("MATCH (e:APIEndpoint) RETURN e.id, e.resolved").result_set)
    return nodes, edges, resolved


@pytest.mark.parametrize("gone", ["web", "orders", "pay"])
def test_forget_in_shared_graph_leaves_what_the_other_repos_build_alone(falkordb_connection, tmp_path, gone):
    # Regression: forget used to delete only the `<lang>://<repo>/` ids, so the repo's placeholders,
    # routes, topics and HTTP seams stayed, and the endpoints it served still read `resolved`.
    client = falkordb_connection
    shared, alone = f"sys_{uuid4().hex}", f"rest_{uuid4().hex}"
    for name, files in _SYSTEM.items():
        _write(tmp_path / name, files)
        _ingest(client, shared, tmp_path / name, name)
        if name != gone:
            _ingest(client, alone, tmp_path / name, name)
    g, ref = client.select_graph(shared), client.select_graph(alone)
    try:
        # Every seam is in the shared graph, so the comparison below covers each of them.
        assert _count(g, "MATCH (:Topic)<-[:SUBSCRIBES_TO]-() RETURN count(*)") == 1
        assert _count(g, "MATCH (e:APIEndpoint) WHERE e.id STARTS WITH 'pyapi://' RETURN count(e)") == 2
        assert _count(g, "MATCH ()-[r:INVOKES]->() WHERE r.via = 'http' RETURN count(*)") == 2
        assert _count(g, "MATCH ()-[r:INVOKES]->() WHERE r.via = 'message-bus' RETURN count(*)") == 1
        assert _count(g, "MATCH (a)-[:CALLS]->(b) WHERE a.id STARTS WITH 'python://orders/' "
                         "AND b.id STARTS WITH 'python://pay/' RETURN count(*)") == 1

        lifecycle.execute_forget(client, lifecycle.plan_forget(client, shared, gone))

        assert _shape(g) == _shape(ref)
    finally:
        g.delete()
        ref.delete()


def test_forget_takes_dot_continued_ids_but_not_a_nested_project(falkordb_connection, tmp_path):
    # Regression: a PL/SQL table is `plsql://db.table.t` -- after a ".", not a "/" -- so forget
    # left every table behind. Project `db.v2` sits inside that "." range and must survive.
    client = falkordb_connection
    gname, alone = f"dot_{uuid4().hex}", f"dotref_{uuid4().hex}"
    for name in ("db", "db.v2", "db-x"):
        _write(tmp_path / name, {"schema.sql": f"CREATE TABLE {name.replace('.', '_').replace('-', '_')}_t (id INTEGER PRIMARY KEY);\n"})
        _ingest(client, gname, tmp_path / name, name)
        if name != "db":
            _ingest(client, alone, tmp_path / name, name)
    g, ref = client.select_graph(gname), client.select_graph(alone)
    try:
        assert _count(g, "MATCH (t:Table) WHERE t.id STARTS WITH 'plsql://db.table.' RETURN count(t)") == 1

        plan = lifecycle.plan_forget(client, gname, "db")
        own = _count(g, "MATCH (n) WHERE n.id = 'plsql://db' OR n.id STARTS WITH 'plsql://db.' "
                        "AND NOT n.id STARTS WITH 'plsql://db.v2' RETURN count(n)")
        assert plan.nodes == own
        lifecycle.execute_forget(client, plan)

        assert _shape(g) == _shape(ref)
    finally:
        g.delete()
        ref.delete()


def test_cli_forget_by_graph_removes_a_registration_without_a_project_name(falkordb_connection, tmp_path, monkeypatch):
    # Regression: `forget --graph G --project P` matched the stored `project_name`, which is empty
    # for a repo indexed under its folder's name (always, through the MCP index tools), so the entry
    # -- and its resync trigger -- stayed.
    from click.testing import CliRunner

    from auryn.cli import cli
    from auryn.core.app_config import load_config

    client = falkordb_connection
    gname = f"reg_{uuid4().hex}"
    for name in ("aa", "bb"):
        _write(tmp_path / name, {"m.py": "def f():\n    return 1\n"})
        _ingest(client, gname, tmp_path / name, name)
        lifecycle.wire_trigger(str(tmp_path / name), gname, None, "manual")  # what the MCP tools pass
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *conn: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: client)
    try:
        res = CliRunner().invoke(cli, ["forget", "--graph", gname, "--project", "aa", "--yes"])

        assert res.exit_code == 0, res.output
        assert [r.local_dir for r in load_config().repos] == [str(tmp_path / "bb")]
    finally:
        client.select_graph(gname).delete()


def test_cli_forget_by_graph_removes_a_registration_whose_project_is_not_the_folder_name(
        falkordb_connection, tmp_path, monkeypatch):
    # A local `ingest repo .` names its project "." (and `x.git` names it "x"): the name the graph
    # holds differs from the folder's. The registration keeps it, so `forget --project .` finds the
    # entry; a folder-named project still stores no name.
    from click.testing import CliRunner

    from auryn.cli import cli
    from auryn.core.app_config import get_repo, load_config

    client = falkordb_connection
    gname = f"reg_{uuid4().hex}"
    for folder, project in (("aa", "."), ("bb", "bb")):
        _write(tmp_path / folder, {"m.py": "def f():\n    return 1\n"})
        _ingest(client, gname, tmp_path / folder, project)
        lifecycle.wire_trigger(str(tmp_path / folder), gname, project, "manual")
    assert (get_repo(str(tmp_path / "aa")).project_name, get_repo(str(tmp_path / "bb")).project_name) == (".", None)
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *conn: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: client)
    try:
        res = CliRunner().invoke(cli, ["forget", "--graph", gname, "--project", ".", "--yes"])

        assert res.exit_code == 0, res.output
        assert [r.local_dir for r in load_config().repos] == [str(tmp_path / "bb")]
    finally:
        client.select_graph(gname).delete()


# --- wire_trigger: the shared post-ingest step (CLI == MCP), honouring the install-time choice ---


def _git_repo(root: Path):
    import git

    root.mkdir(parents=True, exist_ok=True)
    git.Repo.init(str(root), initial_branch="main")
    return root


def test_list_reports_deep_unavailable_only_at_the_current_commit_while_fast(falkordb_connection):
    # `auryn list` shows why a project stayed shallow, but only while the stamp still holds: the Project
    # is still `fast` and still at the commit the reason was recorded at.
    client = falkordb_connection
    gname = f"du_{uuid4().hex}"
    client.select_graph(gname).query(
        "CREATE (:Project {id: 'rust://p', name: 'p', commit_sha: 's1', depth: 'fast', "
        "               deep_unavailable: 'no cargo', deep_unavailable_sha: 's1'}), "
        "       (:Project {id: 'go://p', name: 'p', commit_sha: 's2', depth: 'fast', "
        "               deep_unavailable: 'stale', deep_unavailable_sha: 's1'}), "
        "       (:Project {id: 'java://p', name: 'p', commit_sha: 's1', depth: 'deep', "
        "               deep_unavailable: 'deepened since', deep_unavailable_sha: 's1'}), "
        "       (:Project {id: 'cpp://p', name: 'p', commit_sha: 's1', depth: 'fast'})")
    try:
        (info,) = [gi for gi in lifecycle.list_ingested(client) if gi.graph_name == gname]
        (proj,) = info.projects
        assert proj.deep_unavailable == {"rust": "no cargo"}
    finally:
        client.select_graph(gname).delete()


def test_wire_trigger_commit_installs_git_hook(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core import hooks
    from auryn.core.app_config import get_repo, set_resync_trigger

    repo = _git_repo(tmp_path / "r")
    set_resync_trigger("commit")

    status = lifecycle.wire_trigger(str(repo), "g", "proj")

    assert status == {"registered": True, "trigger": "commit", "hooks_installed": True}
    assert hooks.is_installed(str(repo))
    assert get_repo(str(repo)).graph_name == "g"


def test_wire_trigger_under_a_pinned_graph_keeps_the_registered_graph(monkeypatch, tmp_path):
    """`AURYN_GRAPH=pr-42 auryn ingest repo .` must not make pr-42 the checkout's graph: a later
    unpinned `sync` still goes to the graph it had (CodeRabbit #1025)."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import get_repo, set_resync_trigger

    repo = _git_repo(tmp_path / "r")
    set_resync_trigger("manual")
    lifecycle.wire_trigger(str(repo), "main-graph", "proj")
    monkeypatch.setenv("AURYN_GRAPH", "pr-42")
    lifecycle.wire_trigger(str(repo), "pr-42", None)  # no --project-name in the job either
    assert (get_repo(str(repo)).graph_name, get_repo(str(repo)).project_name) == ("main-graph", "proj")
    fresh = _git_repo(tmp_path / "fresh")  # never registered: no graph of its own is recorded
    lifecycle.wire_trigger(str(fresh), "pr-42", "proj")
    assert get_repo(str(fresh)).graph_name is None


@pytest.mark.parametrize("saved, asked", [(None, "manual"), ("commit", "manual"), ("manual", "commit"), ("save", "manual")])
def test_under_a_pinned_graph_the_trigger_reported_is_the_one_in_force(monkeypatch, tmp_path, saved, asked):
    """The registration keeps its trigger under `AURYN_GRAPH`, so asking for another one changes nothing: say
    so, instead of reporting `manual` while each commit still resyncs (galshubeli, #1425)."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("auryn.core.watcher.ensure_watcher", lambda: True)
    from auryn.core import hooks
    from auryn.core.app_config import get_repo, set_resync_trigger

    repo = _git_repo(tmp_path / "r")
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(repo), "main-graph", "proj", saved)
    before = hooks.is_installed(str(repo)), lifecycle.commit_resync_targets(repo)
    monkeypatch.setenv("AURYN_GRAPH", "pr-42")

    status = lifecycle.wire_trigger(str(repo), "pr-42", "proj", asked)

    in_force = saved or "commit"
    assert status["trigger"] == in_force and "AURYN_GRAPH" in status["note"]
    assert (hooks.is_installed(str(repo)), lifecycle.commit_resync_targets(repo)) == before
    assert (get_repo(str(repo)).trigger or "commit") == in_force
    assert "note" not in lifecycle.wire_trigger(str(repo), "pr-42", "proj", in_force)


@pytest.mark.parametrize("skipped", [1, 4])
def test_wire_trigger_commit_is_not_reported_when_post_commit_was_left_alone(monkeypatch, tmp_path, skipped):
    """The repo's own post-commit hook is a Python script: it is skipped, so an ordinary commit
    won't resync -- even though the other three hooks were wired. Say so instead of "installed",
    and name the hook as the reason also when all four were skipped (not `core.hooksPath`)."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core import hooks
    from auryn.core.app_config import set_resync_trigger

    repo = _git_repo(tmp_path / "r")
    for name in hooks.HOOKS[:skipped]:  # post-commit first
        hook = hooks.hooks_dir(repo) / name
        hook.write_text("#!/usr/bin/env python3\nprint('mine')\n")
        hook.chmod(0o755)
    set_resync_trigger("commit")

    status = lifecycle.wire_trigger(str(repo), "g", "proj")

    assert status["hooks_installed"] is False
    assert "post-commit" in status["note"] and "auryn sync" in status["note"]
    assert "hooksPath" not in status["note"]


def test_wire_trigger_save_starts_watcher_and_no_hook(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core import hooks, watcher
    from auryn.core.app_config import set_resync_trigger

    repo = _git_repo(tmp_path / "r")
    set_resync_trigger("save")
    calls = []
    monkeypatch.setattr(watcher, "ensure_watcher", lambda: calls.append(True) or True)

    status = lifecycle.wire_trigger(str(repo), "g")

    assert status["trigger"] == "save" and status["watcher_running"] is True
    assert calls == [True]              # the folder watcher was set up...
    assert not hooks.is_installed(str(repo))  # ...and NO git hook for the save trigger


def test_wire_trigger_manual_registers_only(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core import hooks
    from auryn.core.app_config import get_repo, set_resync_trigger

    repo = _git_repo(tmp_path / "r")
    set_resync_trigger("manual")

    status = lifecycle.wire_trigger(str(repo), "g")

    assert status == {"registered": True, "trigger": "manual"}
    assert not hooks.is_installed(str(repo))
    assert get_repo(str(repo)) is not None   # still registered, just no auto-resync


def test_wire_trigger_no_local_checkout_is_skipped(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    status = lifecycle.wire_trigger(None, "g")
    assert status["registered"] is False and status["trigger"] is None


# A GraphQL contract shared by three repos: `schema` declares it (an SDL file -- ownership lives in the
# endpoint's `declared_by`, not in an edge), `web` calls Query.user, `api` resolves Query.user and
# Query.orders (nobody calls Query.orders).
_GQL_SDL = "type Query {\n  user(id: ID!): User\n  orders: [Order]\n}\ntype User { id: ID! }\ntype Order { id: ID! }\n"
_GQL_SYSTEM = {
    "schema": {"schema.graphql": _GQL_SDL, "meta.py": "def version():\n    return 1\n"},
    "web": {
        "package.json": '{"dependencies": {"@apollo/client": "^3"}}',
        "src/user.ts": (
            "import { gql } from '@apollo/client';\n\n"
            "export function loadUser(client: any, id: string) {\n"
            "  return client.query({ query: gql`query GetUser($id: ID!) { user(id: $id) { id } }` });\n"
            "}\n"
        ),
    },
    "api": {
        "requirements.txt": "ariadne==0.23\n",
        "api/resolvers.py": (
            "from ariadne import QueryType\n\n"
            "query = QueryType()\n\n\n"
            '@query.field("user")\n'
            "def resolve_user(obj, info, id):\n    return {'id': id}\n\n\n"
            '@query.field("orders")\n'
            "def resolve_orders(obj, info):\n    return []\n"
        ),
    },
}


def _gql_shape(g) -> tuple[set, set, dict, dict]:
    nodes, edges, _ = _shape(g)
    resolved = dict(g.ro_query("MATCH (e:APIEndpoint {protocol: 'graphql'}) RETURN e.id, e.resolved").result_set)
    declared = {r[0]: sorted(r[1] or []) for r in g.ro_query(
        "MATCH (e:APIEndpoint {protocol: 'graphql'}) RETURN e.id, e.declared_by").result_set}
    return nodes, edges, resolved, declared


@pytest.mark.parametrize("gone", ["api", "web", "schema"])
def test_forget_in_shared_graph_rebuilds_the_graphql_seam(falkordb_connection, tmp_path, gone):
    # Regressions: forgetting `api` (the only resolver of both operations) deleted Query.orders -- a
    # contract `schema` still declares, with no edge left once `api` is gone -- and left Query.user
    # `resolved` (the GraphQL hook saw an empty source and stopped before recomputing it). Forgetting
    # `schema` must drop just its declarations.
    client = falkordb_connection
    shared, alone = f"gql_{uuid4().hex}", f"gqlref_{uuid4().hex}"
    for name, files in _GQL_SYSTEM.items():
        _write(tmp_path / name, files)
        _ingest(client, shared, tmp_path / name, name)
        if name != gone:
            _ingest(client, alone, tmp_path / name, name)
    g, ref = client.select_graph(shared), client.select_graph(alone)
    try:
        assert _count(g, "MATCH (e:APIEndpoint {protocol: 'graphql', resolved: true}) RETURN count(e)") == 2
        assert _count(g, "MATCH ()-[:CALLS_API]->(:APIEndpoint {protocol: 'graphql'}) RETURN count(*)") == 1

        lifecycle.execute_forget(client, lifecycle.plan_forget(client, shared, gone),
                                 source_roots=[tmp_path / gone])

        assert _gql_shape(g) == _gql_shape(ref)
    finally:
        g.delete()
        ref.delete()
