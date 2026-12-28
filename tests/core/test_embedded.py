"""The embedded, serverless FalkorDB path -- connect_client(config) with embedded=True,
backed by the optional `falkordblite` package (bundled Redis + FalkorDB module, in-process,
no server/Docker). Skipped unless falkordblite is importable: it's an optional extra, so a
lean checkout can still run the rest of the suite. The dev group installs it, so CI does
exercise this. Auto-install is force-disabled here so a missing wheel can never turn a unit
test into a surprise network install -- the importorskip already gates presence."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")

from auryn.core.graph_client import FalkorDBConfig, GraphWriter, connect_client
from auryn.core.graph_model import GraphNode, NodeSchema


def test_embedded_connect_and_write_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    db_file = tmp_path / "graph.db"
    config = FalkorDBConfig(embedded=True, db_path=str(db_file), graph_name="embedded_test")

    client = connect_client(config)
    # The whole GraphWriter surface (execute_command for RESULTSET_SIZE, unique constraint +
    # range index, MERGE) must work against the embedded client exactly as against a server.
    writer = GraphWriter(client.select_graph(config.graph_name))
    writer.setup_schema([NodeSchema(label="Widget", key_property="id", indexed_properties=("name",))])
    writer.merge_node(GraphNode("Widget", {"id": "w1"}, {"id": "w1", "name": "Alice"}))

    rows = client.select_graph(config.graph_name).ro_query("MATCH (n:Widget) RETURN n.id, n.name").result_set
    assert rows == [["w1", "Alice"]]


def test_embedded_persists_across_reconnect(tmp_path, monkeypatch):
    """Reusing the same db_path reuses the graph -- what makes a quickstart re-run cheap."""
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    db_file = tmp_path / "persist.db"
    config = FalkorDBConfig(embedded=True, db_path=str(db_file), graph_name="persist_test")

    writer = GraphWriter(connect_client(config).select_graph(config.graph_name))
    writer.setup_schema([NodeSchema(label="Widget", key_property="id")])
    writer.merge_node(GraphNode("Widget", {"id": "w1"}, {"id": "w1"}))

    # A fresh client on the same file (same process) still sees the node.
    rows = connect_client(config).select_graph(config.graph_name).ro_query("MATCH (n:Widget) RETURN n.id").result_set
    assert rows == [["w1"]]


@pytest.mark.parametrize("auto_install", ["0", "1"])
def test_embedded_rejects_old_driver_after_disabled_or_failed_upgrade(tmp_path, monkeypatch, auto_install):
    import importlib.metadata

    from auryn.core import graph_client, plugins

    for name in list(sys.modules):
        if name == "redislite" or name.startswith("redislite."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setenv("AURYN_AUTO_INSTALL", auto_install)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.14.0")
    monkeypatch.setattr(plugins, "install_plugin", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugins.importlib, "import_module", lambda name: SimpleNamespace())
    with pytest.raises(ImportError, match="requires falkordblite>=1.0.0"):
        graph_client.open_embedded(str(tmp_path / "store.db"))


def test_embedded_client_waits_out_a_server_that_is_silent_for_seconds(tmp_path, monkeypatch):
    """A large store keeps redis-server silent while FalkorDB decodes one graph (~18s for a
    400 MB store). redis-py 8's default 5s socket timeout made the startup ping fail and the
    daemon exit. DEBUG SLEEP reproduces the silence without a large store."""
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    from auryn.core.graph_client import open_embedded

    client = open_embedded(str(tmp_path / "slow.db"), serverconfig={"enable-debug-command": "local"})
    try:
        assert client.client.execute_command("DEBUG", "SLEEP", "6") in ("OK", b"OK", True)
        assert client.client.ping()
    finally:
        client.client.shutdown(nosave=True)
