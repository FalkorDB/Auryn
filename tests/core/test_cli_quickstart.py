"""`auryn quickstart` opens the viewer on the built graph and builds the vector index behind it. The
embedded DB lives in the quickstart process, so no daemon can embed it; the vector pass runs on a
thread of that process instead of before the viewer starts. Pure CLI wiring -- no database, no model."""

from __future__ import annotations

import threading

from click.testing import CliRunner

import auryn.cli as cli_module
import auryn.core.ingest as ingest_mod
import auryn.core.platform_support as platform_support
import auryn.viewer.app as viewer_app
from auryn import cli


def test_quickstart_serves_the_viewer_while_the_vector_pass_runs(tmp_path, monkeypatch):
    seen: dict = {}
    graph = object()
    serving = threading.Event()
    embedded = threading.Event()

    class _Client:
        def select_graph(self, _name):
            return graph

    def fake_ingest_directory(_writer, _path, **kwargs):
        seen["ingest"] = kwargs
        return object()

    def fake_embed_after_ingest(writer, deep, embed):
        # An embed that ran before the viewer would wait here for good.
        seen["viewer_first"] = serving.wait(10)
        seen["embed"] = (writer, deep, embed)
        embedded.set()

    class _App:
        def run(self, host, port):
            serving.set()
            embedded.wait(10)  # stands in for serving until Ctrl-C

    monkeypatch.setattr(platform_support, "unsupported_platform", lambda: None)
    monkeypatch.setattr(cli_module, "connect_client", lambda _cfg: _Client())
    monkeypatch.setattr(cli_module, "GraphWriter", lambda g: g)
    monkeypatch.setattr(cli_module, "_echo_ingest_report", lambda *a, **k: [])
    monkeypatch.setattr(ingest_mod, "ingest_directory", fake_ingest_directory)
    monkeypatch.setattr(ingest_mod, "embed_after_ingest", fake_embed_after_ingest)
    monkeypatch.setattr(viewer_app, "create_app", lambda _client, _host: _App())

    result = CliRunner().invoke(
        cli.cli, ["quickstart", str(tmp_path), "--no-open", "--db-path", str(tmp_path / "g.db")])

    assert result.exit_code == 0, result.output
    assert seen["ingest"]["embed"] == "inline" and seen["ingest"]["defer_embed"] is True
    assert seen["viewer_first"] is True
    # The default --deep async deepens inline here, and the vector pass is told so.
    assert seen["embed"] == (graph, "inline", "inline")
