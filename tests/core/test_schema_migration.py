"""#851: on a schema-incompatible Auryn upgrade, a LOCAL machine re-ingests its registered repos from
scratch (one-time), while a REMOTE/shared DB is never destroyed. Detection is a pure version
comparison: Config.schema_version vs GRAPH_SCHEMA_VERSION for the local migration; a graph's own
`_schema_version` (check_graph / stamp_graph) for the warning about a shared graph.

Pure-unit over monkeypatched load_config/set_schema_version + an injected local_migrate."""

from __future__ import annotations

import dataclasses

import pytest

from auryn.core import schema_migration
from auryn.core.app_config import Backend, Config, RepoRegistration


@pytest.fixture
def harness(monkeypatch):
    """Drives schema_migration with an in-memory config: records set_schema_version calls and whether
    local_migrate ran. `run(cfg)` returns (migrated, calls, bumped_to)."""
    state = {"cfg": None, "bumped": [], "migrated_repos": None}

    import contextlib

    monkeypatch.setattr(schema_migration, "load_config", lambda: state["cfg"])
    monkeypatch.setattr(schema_migration, "set_schema_version", lambda v: state["bumped"].append(v))
    monkeypatch.setattr(schema_migration, "GRAPH_SCHEMA_VERSION", 2)  # pretend current is v2
    monkeypatch.setattr(schema_migration, "_migration_lock", contextlib.nullcontext)  # no real flock in unit tests
    # reset the module-level re-entry guard between tests
    schema_migration._state = type(schema_migration._state)()

    def run(cfg, migrate_ok=True):
        state["cfg"] = cfg

        def local_migrate(repos):
            state["migrated_repos"] = list(repos)
            return migrate_ok  # True iff every repo rebuilt cleanly

        migrated = schema_migration.migrate_schema_if_stale(is_local=cfg.backend.mode == "local",
                                                            local_migrate=local_migrate, current_version=2)
        return migrated, state

    return run


def _cfg(version, mode="local", repos=()):
    return Config(backend=Backend(mode=mode), schema_version=version, repos=repos)


_REPO = RepoRegistration(local_dir="/x/repoA", graph_name="repoA")


def test_up_to_date_is_a_noop(harness):
    migrated, st = harness(_cfg(version=2, repos=(_REPO,)))
    assert migrated is False
    assert st["bumped"] == [] and st["migrated_repos"] is None  # nothing touched


def test_local_stale_with_repos_reingests_and_bumps(harness):
    migrated, st = harness(_cfg(version=1, mode="local", repos=(_REPO,)))
    assert migrated is True
    assert st["migrated_repos"] == [_REPO]        # the destructive local rebuild ran...
    assert st["bumped"] == [2]                    # ...and the version was bumped afterward


def test_remote_stale_machine_is_not_destroyed_nor_warned(harness, caplog):
    # A shared graph carries its own schema version (check_graph judges it at ingest time): this
    # machine's stamp says nothing about it -- a fresh CI runner has none -- so no warning here.
    import logging
    with caplog.at_level(logging.WARNING):
        migrated, st = harness(_cfg(version=0, mode="remote", repos=(_REPO,)))
    assert migrated is False
    assert st["migrated_repos"] is None           # a shared DB is NEVER auto-destroyed
    assert st["bumped"] == []                      # must NOT advance the local-graph stamp from a remote cmd
    assert not caplog.records


# -- the graph's own schema version (check_graph / stamp_graph) -----------------------------------------

def _project(graph, name, version=None):
    for lang in ("python", "go"):
        graph.query("CREATE (p:Project {id: $id, name: $n})", {"id": f"{lang}://{name}", "n": name})
    if version is not None:
        graph.query("MATCH (p:Project {name: $n}) SET p._schema_version = $v", {"n": name, "v": version})


def _check(graph, project, machine, monkeypatch):
    from auryn.core.graph_client import GraphWriter
    monkeypatch.setattr(schema_migration, "load_config", lambda: _cfg(version=machine, mode="remote"))
    return schema_migration.check_graph(GraphWriter(graph), project, current_version=2)


def test_a_graph_built_by_this_schema_is_current_on_a_fresh_machine(graph, monkeypatch, caplog):
    import logging
    _project(graph, "app", version=2)
    with caplog.at_level(logging.WARNING):
        assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is True   # a fresh CI runner
    assert not caplog.records


def test_a_graph_built_by_an_older_schema_is_named_in_the_warning(graph, monkeypatch, caplog):
    import logging
    _project(graph, "app", version=1)
    with caplog.at_level(logging.WARNING):
        assert _check(graph, "app", machine=2, monkeypatch=monkeypatch) is False  # whatever the machine says
    (rec,) = caplog.records
    assert graph.name in rec.getMessage() and "'app'" in rec.getMessage() and "v1" in rec.getMessage()


def test_a_project_new_to_the_graph_is_current(graph, monkeypatch):
    _project(graph, "other", version=1)                                  # another repo's staleness is its own
    assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is True


def test_an_unversioned_graph_falls_back_to_the_machine_stamp(graph, monkeypatch, caplog):
    import logging
    _project(graph, "app")                                               # built before graphs carried one
    assert _check(graph, "app", machine=2, monkeypatch=monkeypatch) is True
    with caplog.at_level(logging.WARNING):
        assert _check(graph, "app", machine=0, monkeypatch=monkeypatch) is False
    assert "carries no schema version" in caplog.records[0].getMessage()


def test_stamp_graph_marks_only_that_project(graph):
    from auryn.core.graph_client import GraphWriter
    _project(graph, "app")
    _project(graph, "other")
    schema_migration.stamp_graph(GraphWriter(graph), "app", current_version=2)
    rows = graph.ro_query("MATCH (p:Project) RETURN p.name, p._schema_version ORDER BY p.name, p.id").result_set
    assert rows == [["app", 2], ["app", 2], ["other", None], ["other", None]]


def test_local_stale_rebuild_failure_does_not_advance_version(harness):
    # If a rebuild did not fully succeed, the stamp must stay put so the migration retries.
    migrated, st = harness(_cfg(version=1, mode="local", repos=(_REPO,)), migrate_ok=False)
    assert migrated is False
    assert st["migrated_repos"] == [_REPO]  # it attempted...
    assert st["bumped"] == []               # ...but did NOT advance the version


def test_local_stale_no_repos_just_adopts_version(harness):
    migrated, st = harness(_cfg(version=0, mode="local", repos=()))
    assert migrated is False
    assert st["migrated_repos"] is None           # nothing ingested here yet -> nothing to rebuild
    assert st["bumped"] == [2]                     # just adopt the current version


def test_reentry_guard_blocks_nested_migration(harness, monkeypatch):
    # While a migration is running, a nested call (e.g. the re-ingest it launches) must not recurse.
    schema_migration._state.active = True
    try:
        migrated, st = harness(_cfg(version=0, mode="local", repos=(_REPO,)))
    finally:
        schema_migration._state.active = False
    assert migrated is False and st["migrated_repos"] is None and st["bumped"] == []


def test_config_schema_version_round_trips(tmp_path, monkeypatch):
    # schema_version persists through save/load (so detection survives across process runs).
    from auryn.core import app_config
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    app_config.save_config(dataclasses.replace(Config(), schema_version=3))
    assert app_config.load_config().schema_version == 3
    # absent key -> 0 (pre-#851 / fresh)
    (tmp_path / "config.toml").write_text('[backend]\nmode = "local"\n')
    assert app_config.load_config().schema_version == 0


def test_cli_local_migrate_deletes_graphs_and_reingests(monkeypatch, tmp_path):
    # The CLI closure: a stale LOCAL machine drops each registered graph and re-ingests each repo,
    # then the stored version is current. (connect/ingest are faked; no DB.)
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    schema_migration._state = type(schema_migration._state)()  # clear re-entry guard
    repo_dir = tmp_path / "repoA"
    repo_dir.mkdir()
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    app_config.save_config(Config(backend=Backend(mode="local"), schema_version=0,
                                  repos=(RepoRegistration(local_dir=str(repo_dir), graph_name="gA"),)))

    deleted, reingested = [], []

    class _FakeGraph:
        def __init__(self, name):
            self.name = name

        def delete(self):
            deleted.append(self.name)

    class _FakeClient:
        def list_graphs(self):
            return ["gA"]  # graph exists -> eligible for deletion

        def select_graph(self, name):
            return _FakeGraph(name)

    class _OkReport:
        languages = []  # no per-language errors -> a clean rebuild

    def _fake_ingest(writer, path, **k):
        reingested.append(path)
        return _OkReport()

    monkeypatch.setattr(cli, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli, "connect_client", lambda config: _FakeClient())
    monkeypatch.setattr(ingest_mod, "ingest_directory", _fake_ingest)

    cli._migrate_schema_if_stale(None, None, None, None, False)

    assert deleted == ["gA"]
    assert reingested == [str(repo_dir)]
    assert app_config.load_config().schema_version == GRAPH_SCHEMA_VERSION


def test_cli_explicit_host_is_treated_as_remote_not_destroyed(monkeypatch, tmp_path):
    # Any explicit --host => remote/shared => never delete, even if the configured backend is local.
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod

    schema_migration._state = type(schema_migration._state)()
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    app_config.save_config(Config(backend=Backend(mode="local"), schema_version=0,
                                  repos=(RepoRegistration(local_dir=str(tmp_path), graph_name="gA"),)))
    deleted = []
    monkeypatch.setattr(cli, "connect_client", lambda config: type("C", (), {"select_graph": lambda s, n: None})())
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: deleted.append("INGEST"))

    cli._migrate_schema_if_stale("remote.example.com", 6379, None, None, False)

    assert deleted == []  # a --host target is never auto-destroyed/re-ingested


def test_cli_missing_source_dir_graph_is_preserved_not_destroyed(monkeypatch, tmp_path):
    # A registered repo whose source dir is GONE must NOT have its graph deleted (we can't rebuild it) --
    # it's left untouched and warned about. The stamp still advances (best-effort): a dead registry entry
    # must not force every future ingest to re-destroy+rebuild the healthy graphs.
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    schema_migration._state = type(schema_migration._state)()
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    gone = tmp_path / "gone"  # never created
    app_config.save_config(Config(backend=Backend(mode="local"), schema_version=0,
                                  repos=(RepoRegistration(local_dir=str(gone), graph_name="gG"),)))
    deleted = []

    class _Client:
        def list_graphs(self):
            return ["gG"]

        def select_graph(self, name):
            return type("G", (), {"delete": lambda s: deleted.append(name)})()

    monkeypatch.setattr(cli, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli, "connect_client", lambda config: _Client())
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda *a, **k: pytest.fail("must not re-ingest a gone repo"))

    cli._migrate_schema_if_stale(None, None, None, None, False)

    assert deleted == []  # the un-rebuildable graph was NOT destroyed (its data is preserved)
    assert app_config.load_config().schema_version == GRAPH_SCHEMA_VERSION  # advanced (no infinite re-migration)


def test_cli_shared_graph_with_a_missing_repo_is_not_destroyed(monkeypatch, tmp_path):
    # Two repos share one graph; one's source is gone. Rebuilding would delete the shared graph and lose
    # the gone repo's subgraph, so the graph is left untouched entirely (the live repo isn't rebuilt either).
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod

    schema_migration._state = type(schema_migration._state)()
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    live = tmp_path / "live"
    live.mkdir()
    gone = tmp_path / "gone"
    app_config.save_config(Config(backend=Backend(mode="local"), schema_version=0, repos=(
        RepoRegistration(local_dir=str(live), graph_name="shared"),
        RepoRegistration(local_dir=str(gone), graph_name="shared"),
    )))
    deleted, reingested = [], []

    class _Client:
        def list_graphs(self):
            return ["shared"]

        def select_graph(self, name):
            return type("G", (), {"delete": lambda s: deleted.append(name)})()

    monkeypatch.setattr(cli, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli, "connect_client", lambda config: _Client())
    monkeypatch.setattr(ingest_mod, "ingest_directory", lambda w, p, **k: reingested.append(p))

    cli._migrate_schema_if_stale(None, None, None, None, False)

    assert deleted == []        # the shared graph is NOT destroyed...
    assert reingested == []      # ...and neither repo (even the live one) is rebuilt into it


def test_an_ingest_stamps_the_graph_and_a_fresh_machine_then_sees_it_current(graph, tmp_path, monkeypatch, caplog):
    # the CI case: one runner builds the graph, the next (no local stamp at all) syncs it, quietly
    import logging

    from auryn.core import app_config
    from auryn.core.graph_client import GraphWriter
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION
    from auryn.core.ingest import ingest_directory

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def f():\n    return 1\n")
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    ingest_directory(GraphWriter(graph), str(tmp_path / "src"), project_name="app", deep="off")
    rows = graph.ro_query("MATCH (p:Project {name: 'app'}) RETURN DISTINCT p._schema_version").result_set
    assert rows == [[GRAPH_SCHEMA_VERSION]]

    app_config.save_config(Config(backend=Backend(mode="remote"), schema_version=0))  # a fresh runner
    with caplog.at_level(logging.WARNING):
        ingest_directory(GraphWriter(graph), str(tmp_path / "src"), project_name="app", deep="off")
    assert not [r for r in caplog.records if "schema" in r.getMessage()]
