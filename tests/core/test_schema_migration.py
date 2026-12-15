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
        # graphs[name] is [languages] (built before graphs carried a version) or ([languages], version)
        spec = self.client.graphs[self.name]
        langs, built = spec if isinstance(spec, tuple) else (spec, None)
        rows = [[f"{lang}://{self.name}", built] for lang in langs]
        return type("R", (), {"result_set": rows})()

    def delete(self):
        self.client.deleted.append(self.name)

    def query(self, *a, **k):
        self.client.written.append(self.name)


class _Client:
    """A fake DB: {graph: [languages] or ([languages], built version)}; records any delete or write."""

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


def test_an_explicit_host_still_checks_older_graphs_when_local_stamp_is_current(monkeypatch, caplog):
    # #1027: once the machine's stamp is current, an explicit --host command must still inspect
    # that remote DB's graphs and warn about any built under an older schema.
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    _stamp(GRAPH_SCHEMA_VERSION)
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        client = _run_cli(
            monkeypatch,
            {"old_remote": (["rust"], 1), "fresh_remote": (["rust"], GRAPH_SCHEMA_VERSION)},
            host="remote.example.com",
        )
    assert client.deleted == []
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1
    assert "'old_remote'" in msgs[0] and "remote.example.com:6379" in msgs[0]
    assert _version() == GRAPH_SCHEMA_VERSION


def test_an_unreadable_db_keeps_the_stamp_for_a_later_check(monkeypatch, caplog):
    _stamp(1)

    def _boom():
        raise ConnectionError("down")

    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        assert schema_migration.warn_if_stale(_boom, target="x", stamps=True) == []
    assert _version() == 1 and "couldn't be listed" in caplog.records[0].getMessage()


def test_an_unreadable_explicit_host_with_a_current_stamp_claims_no_schema_change(caplog):
    # With the stamp current, a failed --host read knows of no schema change: say so neutrally.
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    _stamp(GRAPH_SCHEMA_VERSION)

    def _boom():
        raise ConnectionError("down")

    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        assert schema_migration.warn_if_stale(_boom, target="h:6379", stamps=False) == []
    msg = caplog.records[0].getMessage()
    assert "couldn't be listed" in msg and "schema changed" not in msg and "h:6379" in msg
    assert _version() == GRAPH_SCHEMA_VERSION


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


# -- the graph's own schema version: a fresh CI runner, a shared graph -----------------------------------

def test_a_fresh_machine_is_quiet_about_a_graph_this_schema_built(monkeypatch, caplog):
    # a CI runner has no stamp: the graph the same Auryn built a minute ago must not be called stale
    with caplog.at_level(logging.WARNING):
        _run_cli(monkeypatch, {"app": (["rust", "go"], _version_now())})
    assert not caplog.records


def test_a_fresh_machine_still_hears_about_a_graph_an_older_schema_built(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        _run_cli(monkeypatch, {"old": (["rust"], 1), "new": (["rust"], _version_now())})
    (rec,) = caplog.records
    assert "'old'" in rec.getMessage() and "v1 ->" in rec.getMessage()


def test_a_graph_judged_by_its_own_version_follows_the_changed_languages(monkeypatch, caplog):
    _stamp(0)
    with caplog.at_level(logging.WARNING):
        _run_cli(monkeypatch, {"go_only": (["go"], 1)})               # v1 -> v2 changed only Rust
    assert not caplog.records


def _project(graph, name, langs=("rust", "go"), version=None):
    for lang in langs:
        graph.query("CREATE (p:Project {id: $id, name: $n})", {"id": f"{lang}://{name}", "n": name})
    if version is not None:
        graph.query("MATCH (p:Project {name: $n}) SET p._schema_version = $v", {"n": name, "v": version})


def _check(graph, project, machine, monkeypatch):
    from auryn.core.graph_client import GraphWriter
    monkeypatch.setattr(schema_migration, "load_config", lambda: Config(backend=Backend(mode="remote"),
                                                                        schema_version=machine))
    return schema_migration.check_graph(GraphWriter(graph), project, current_version=2)


def _version_now():
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION
    return GRAPH_SCHEMA_VERSION


def test_check_graph_a_graph_built_by_this_schema_is_current_on_a_fresh_machine(graph, monkeypatch, caplog):
    _project(graph, "app", version=2)
    with caplog.at_level(logging.WARNING):
        assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is True   # a fresh CI runner
    assert not caplog.records


def test_check_graph_an_older_rust_graph_is_named_whatever_the_machine_says(graph, monkeypatch, caplog):
    _project(graph, "app", version=1)
    with caplog.at_level(logging.WARNING):
        assert _check(graph, "app", machine=2, monkeypatch=monkeypatch) is False
        assert _check(graph, "app", machine=2, monkeypatch=monkeypatch) is False  # warned once, not twice
    (rec,) = caplog.records
    assert graph.name in rec.getMessage() and "rust" in rec.getMessage() and "auryn forget" in rec.getMessage()


def test_check_graph_an_older_graph_without_a_changed_language_is_current(graph, monkeypatch):
    _project(graph, "app", langs=("go", "python"), version=1)
    assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is True


def test_check_graph_a_project_new_to_the_graph_is_current(graph, monkeypatch):
    _project(graph, "other", version=1)                                  # another repo's staleness is its own
    assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is True


def test_check_graph_an_unversioned_graph_falls_back_to_the_machine_stamp(graph, monkeypatch):
    _project(graph, "app")                                               # built before graphs carried one
    assert _check(graph, "app", machine=2, monkeypatch=monkeypatch) is True
    assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is False


def test_stamp_graph_marks_only_that_project(graph):
    from auryn.core.graph_client import GraphWriter
    _project(graph, "app")
    _project(graph, "other")
    schema_migration.stamp_graph(GraphWriter(graph), "app", current_version=2)
    rows = graph.ro_query("MATCH (p:Project) RETURN p.name, p._schema_version ORDER BY p.name, p.id").result_set
    assert rows == [["app", 2], ["app", 2], ["other", None], ["other", None]]


def test_an_ingest_stamps_the_graph_and_a_fresh_machine_then_sees_it_current(graph, tmp_path, monkeypatch, caplog):
    # the CI case: one runner builds the graph, the next (no local stamp at all) syncs it, quietly
    from auryn.core import app_config
    from auryn.core.graph_client import GraphWriter
    from auryn.core.ingest import ingest_directory

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def f():\n    return 1\n")
    ingest_directory(GraphWriter(graph), str(tmp_path / "src"), project_name="app", deep="off")
    rows = graph.ro_query("MATCH (p:Project {name: 'app'}) RETURN DISTINCT p._schema_version").result_set
    assert rows == [[_version_now()]]

    app_config.save_config(Config(backend=Backend(mode="remote"), schema_version=0))  # a fresh runner
    with caplog.at_level(logging.WARNING):
        ingest_directory(GraphWriter(graph), str(tmp_path / "src"), project_name="app", deep="off")
    assert not [r for r in caplog.records if "schema" in r.getMessage()]


def _versions(graph, versions):
    """Project `app`'s :Project nodes, one per language: {language: _schema_version or None}."""
    for lang, v in versions.items():
        graph.query("CREATE (p:Project {id: $id, name: 'app'})", {"id": f"{lang}://app"})
        if v is not None:
            graph.query("MATCH (p:Project {id: $id}) SET p._schema_version = $v", {"id": f"{lang}://app", "v": v})


def test_check_graph_an_unversioned_language_does_not_hide_an_older_one(graph, monkeypatch):
    # Rust built under v1 beside Go files whose plugin is new (no version yet): the machine stamp (2)
    # stands in for Go only, and Rust's own v1 still makes the project stale
    _versions(graph, {"rust": 1, "go": None})
    assert _check(graph, "app", machine=2, monkeypatch=monkeypatch) is False


def test_graph_schema_keeps_each_languages_version(graph):
    # a Rust project rebuilt under v2 beside a Go one still at v1: v1 -> v2 changed only Rust, so the
    # graph is current; collapsed to its oldest (v1), its Rust would be called stale
    graph.query("CREATE (:Project {id: 'rust://a', name: 'a', _schema_version: 2}), "
                "(:Project {id: 'go://b', name: 'b', _schema_version: 1})")
    built = schema_migration.graph_schema(graph)
    assert built == {"rust": 2, "go": 1}
    assert schema_migration.affected_graphs({"g": built}, 0, 2) == []
