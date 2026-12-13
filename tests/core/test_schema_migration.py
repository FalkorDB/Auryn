"""#851/#860: on a schema-incompatible Auryn upgrade, the first ingest/sync warns once about each graph
holding a language whose graph changed -- with the manual forget + ingest steps -- and advances the
machine's stamp. No graph is ever deleted or rebuilt automatically."""

from __future__ import annotations

import dataclasses
import logging

import pytest

from auryn.core import schema_migration
from auryn.core.app_config import Backend, Config, RepoRegistration


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    from auryn.core import app_config

    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    monkeypatch.setattr(schema_migration, "_warned", set())


def _stamp(version):
    from auryn.core import app_config
    app_config.save_config(Config(backend=Backend(mode="local"), schema_version=version))


def _version():
    from auryn.core import app_config
    return app_config.load_config().schema_version


class _Graph:
    def __init__(self, client, name):
        self.client, self.name = client, name

    def ro_query(self, q, params=None):
        rows = [[f"{lang}://{self.name}", self.name, None, None] for lang in self.client.graphs[self.name]]
        return type("R", (), {"result_set": rows})()

    def delete(self):
        self.client.deleted.append(self.name)

    def query(self, *a, **k):
        self.client.written.append(self.name)


class _Client:
    """A fake DB: {graph: [languages of its projects]}; records any delete or write."""

    def __init__(self, graphs):
        self.graphs, self.deleted, self.written = graphs, [], []

    def list_graphs(self):
        return list(self.graphs)

    def select_graph(self, name):
        return _Graph(self, name)


def _run_cli(monkeypatch, graphs, host=None):
    import auryn.cli as cli
    from auryn.core import ingest as ingest_mod

    client = _Client(graphs)
    monkeypatch.setattr(cli, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli, "connect_client", lambda config: client)
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: pytest.fail("must not re-ingest"))
    cli._migrate_schema_if_stale(host, None, None, None, False)
    return client


def test_an_affected_graph_is_warned_about_left_untouched_and_the_stamp_advances(monkeypatch, caplog):
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    _stamp(1)
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        client = _run_cli(monkeypatch, {"gRs": ["rust", "go"], "gGo": ["go"], "other": []})
    assert client.deleted == [] and client.written == []
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1 and "'gRs'" in msgs[0] and "holds rust," in msgs[0]  # Go-only graph: silent
    assert _version() == GRAPH_SCHEMA_VERSION

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        _run_cli(monkeypatch, {"gRs": ["rust"]})
    assert caplog.records == []  # shown once: the stamp is current now


def test_the_warning_names_forget_then_ingest(monkeypatch, caplog):
    # Ingesting an unchanged repo again is skipped (stored commit matches), so it keeps its old ids: the
    # warning must give the forget-then-ingest procedure, not "re-ingest".
    _stamp(1)
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        _run_cli(monkeypatch, {"g": ["rust"]})
    (msg,) = [r.getMessage() for r in caplog.records]
    assert "auryn forget" in msg and "same connection flags" in msg and "--project" in msg
    assert "embeddings" in msg and "then ingest it again" in msg and "NOT rebuilt automatically" in msg


def test_a_pre_851_machine_hears_about_every_graph(monkeypatch, caplog):
    _stamp(0)  # never stamped: v1 changed every language
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        client = _run_cli(monkeypatch, {"gGo": ["go"], "gPy": ["python"]})
    assert len(caplog.records) == 2 and client.deleted == []


def test_an_explicit_host_warns_about_that_db_but_keeps_the_stamp(monkeypatch, caplog):
    # The stamp records the configured backend: an ad-hoc --host target is warned about, but the
    # configured backend's graphs must still get their notice later.
    _stamp(1)
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        client = _run_cli(monkeypatch, {"g": ["rust"]}, host="remote.example.com")
    (msg,) = [r.getMessage() for r in caplog.records]
    assert "remote.example.com:6379" in msg and client.deleted == []
    assert _version() == 1


def test_an_unreadable_db_keeps_the_stamp_for_a_later_check(monkeypatch, caplog):
    _stamp(1)

    def _boom():
        raise ConnectionError("down")

    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        assert schema_migration.warn_if_stale(_boom, target="x", stamps=True) == []
    assert _version() == 1 and "couldn't be listed" in caplog.records[0].getMessage()


def test_up_to_date_reads_nothing():
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    _stamp(GRAPH_SCHEMA_VERSION)
    assert schema_migration.warn_if_stale(lambda: pytest.fail("no read when current"), target="x",
                                          stamps=True) == []


def test_affected_graphs_follow_the_changed_languages():
    graphs = {"a": {"rust"}, "b": {"go"}, "c": set(), "d": {"rust", "python"}}
    assert schema_migration.affected_graphs(graphs, 1, 2) == ["a", "d"]
    assert schema_migration.affected_graphs(graphs, 0, 2) == ["a", "b", "d"]
    assert schema_migration.affected_graphs(graphs, 2, 2) == []


def test_config_schema_version_round_trips(tmp_path):
    from auryn.core import app_config
    app_config.save_config(dataclasses.replace(Config(), schema_version=3))
    assert app_config.load_config().schema_version == 3
    (tmp_path / "config.toml").write_text('[backend]\nmode = "local"\n')
    assert app_config.load_config().schema_version == 0  # absent key -> 0 (pre-#851 / fresh)


def test_registration_records_filters_and_round_trips(tmp_path, monkeypatch):
    from auryn.core import app_config, lifecycle

    monkeypatch.setenv("AURYN_INGEST_DEPS", "1")
    app_config.save_config(Config(resync_trigger="manual"))
    lifecycle.wire_trigger(str(tmp_path / "a"), "gA", None, filters={"exclude_dirs": ("private",),
                                                                      "include_dirs": ()})
    lifecycle.wire_trigger(str(tmp_path / "b"), "gB", None)
    a, b = (app_config.get_repo(str(tmp_path / n)) for n in "ab")
    assert a.filters == (("exclude_dirs", ("private",)),) and a.include_deps is True
    assert a.ingest_filters()["exclude_dirs"] == ("private",)
    assert b.filters == () and b.ingest_filters() == {k: () for k in app_config.FILTER_KEYS}
    # a registration from before filters were recorded reads back as unrecorded
    app_config.save_config(Config(repos=(RepoRegistration(local_dir="/old"),)))
    assert app_config.get_repo("/old").filters is None and app_config.get_repo("/old").ingest_filters() is None
