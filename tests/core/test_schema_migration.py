"""#851: on a schema-incompatible Auryn upgrade, a LOCAL machine re-ingests its registered repos from
scratch (one-time), while a REMOTE/shared DB is never destroyed (only warned about). Detection is a
pure version comparison (Config.schema_version vs GRAPH_SCHEMA_VERSION) -- the graph is never scanned.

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
    monkeypatch.setattr(schema_migration, "_remote_warned", False)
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


def test_remote_stale_is_warned_not_destroyed(harness, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        migrated, st = harness(_cfg(version=0, mode="remote", repos=(_REPO,)))
    assert migrated is False
    assert st["migrated_repos"] is None           # a shared DB is NEVER auto-destroyed
    assert st["bumped"] == []                      # must NOT advance the local-graph stamp from a remote cmd
    assert any("REMOTE/shared" in r.message or "remote" in r.message.lower() for r in caplog.records)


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


class _Graph:
    """A fake graph: its Project rows (language://name, name, repo_uri), and a delete that records."""

    def __init__(self, client, name):
        self.client, self.name = client, name

    def ro_query(self, q, params=None):
        return type("R", (), {"result_set": [list(r) for r in self.client.projects.get(self.name, [])]})()

    def delete(self):
        self.client.deleted.append(self.name)


class _Client:
    def __init__(self, projects):
        self.projects, self.deleted = projects, []

    def list_graphs(self):
        return list(self.projects)

    def select_graph(self, name):
        return _Graph(self, name)


def _ingest_recording(calls, built):
    """A fake ingest_directory that records (path, kwargs, dependency policy) and reports `built` languages."""
    def _fake_ingest(writer, path, **k):
        import os
        calls.append((path, k, os.environ.get("AURYN_INGEST_DEPS")))
        lang = type("L", (), {"error": None, "deep_status": None, "result": object()})
        return type("Rep", (), {"languages": [type("LR", (lang,), {"language": b}) for b in built]})()
    return _fake_ingest


def _migration(monkeypatch, tmp_path, version, repos, projects, built=("rust",), ingest=None):
    """Run the CLI migration closure over a fake client holding `projects` ({graph: [(id, name, uri)]}),
    for a machine stamped `version` with `repos` registered. Returns (client, ingest calls, config)."""
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod

    schema_migration._state = type(schema_migration._state)()  # clear re-entry guard
    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
    app_config.save_config(Config(backend=Backend(mode="local"), schema_version=version, repos=tuple(repos)))
    client = _Client(projects)
    calls = []
    monkeypatch.delenv("AURYN_INGEST_DEPS", raising=False)
    monkeypatch.setattr(cli, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli, "connect_client", lambda config: client)
    monkeypatch.setattr(ingest_mod, "ingest_directory", ingest or _ingest_recording(calls, built))
    cli._migrate_schema_if_stale(None, None, None, None, False)
    return client, calls, app_config.load_config()


def _reg(path, graph, **k):
    return RepoRegistration(local_dir=str(path), graph_name=graph, **({"filters": ()} | k))


def test_cli_local_migrate_deletes_graphs_and_reingests(monkeypatch, tmp_path):
    # The CLI closure: a stale LOCAL machine drops each affected registered graph and re-ingests each
    # repo, then the stored version is current. (connect/ingest are faked; no DB.)
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    repo_dir = tmp_path / "repoA"
    repo_dir.mkdir()
    client, calls, cfg = _migration(monkeypatch, tmp_path, 1, [_reg(repo_dir, "gA")],
                                    {"gA": [("rust://repoA", "repoA", str(repo_dir))]})

    assert client.deleted == ["gA"]
    assert [c[0] for c in calls] == [str(repo_dir)]
    assert cfg.schema_version == GRAPH_SCHEMA_VERSION


def test_cli_graph_holding_a_remote_uri_project_is_left_intact(monkeypatch, tmp_path):
    # A project ingested from a remote URI (MCP `ingest_repository`) has no registration to rebuild it
    # from: deleting its graph would lose it. The graph is left as it is and the stamp stays behind.
    repo_dir = tmp_path / "repoA"
    repo_dir.mkdir()
    client, calls, cfg = _migration(monkeypatch, tmp_path, 1, [_reg(repo_dir, "gA")], {"gA": [
        ("rust://repoA", "repoA", str(repo_dir)),
        ("rust://lib", "lib", "https://github.com/example/lib.git"),
    ]})

    assert client.deleted == [] and calls == []
    assert cfg.schema_version == 1


@pytest.mark.parametrize("uri", ["git@github.com:example/repoA.git", "https://example.com/repoA", None])
def test_cli_project_matching_a_registration_only_by_name_is_not_rebuilt_from_a_url(monkeypatch, tmp_path, uri):
    # Same name as the registered repo, but ingested from a URL: still not rebuildable. With no recorded
    # source (an importer's Project), the name match is what there is.
    repo_dir = tmp_path / "repoA"
    repo_dir.mkdir()
    client, _, _ = _migration(monkeypatch, tmp_path, 1, [_reg(repo_dir, "gA")],
                              {"gA": [("rust://repoA", "repoA", uri)]})
    assert client.deleted == ([] if uri else ["gA"])


def test_cli_registration_without_recorded_filters_is_not_rebuilt(monkeypatch, tmp_path, caplog):
    # A repo registered before Auryn recorded ingest filters may have been ingested with --exclude-dir:
    # a default-filter rebuild could index what it left out. Left as it is, with the manual steps.
    repo_dir = tmp_path / "repoA"
    repo_dir.mkdir()
    client, calls, cfg = _migration(monkeypatch, tmp_path, 1, [RepoRegistration(local_dir=str(repo_dir),
                                                                                 graph_name="gA")],
                                    {"gA": [("rust://repoA", "repoA", str(repo_dir))]})

    assert client.deleted == [] and calls == []
    assert cfg.schema_version == 1


def test_cli_rebuild_reuses_the_recorded_filters_and_dependency_policy(monkeypatch, tmp_path):
    repo_dir = tmp_path / "repoA"
    repo_dir.mkdir()
    reg = _reg(repo_dir, "gA", filters=(("exclude_dirs", ("private",)), ("include_suffixes", (".rs",))),
               include_deps=True)
    _, calls, _ = _migration(monkeypatch, tmp_path, 1, [reg], {"gA": [("rust://repoA", "repoA", str(repo_dir))]})

    ((path, kwargs, deps),) = calls
    assert kwargs["exclude_dirs"] == ("private",) and kwargs["include_suffixes"] == (".rs",)
    assert kwargs["include_dirs"] == () and kwargs["exclude_suffixes"] == ()
    assert deps == "1"  # the dependency policy the original ingest ran under
    # ...for the deep pass too: a queued (async) one would run later in the daemon, under its own policy
    assert kwargs["deep"] == "inline"
    import os
    assert "AURYN_INGEST_DEPS" not in os.environ  # restored after the rebuild


def test_cli_graph_without_a_changed_language_is_untouched(monkeypatch, tmp_path):
    # v1 -> v2 changed only Rust ids: a Go-only graph is still valid, so it's neither deleted nor rebuilt,
    # and the stamp advances. A Rust graph beside it is rebuilt.
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    go_dir, rs_dir = tmp_path / "goapp", tmp_path / "rsapp"
    go_dir.mkdir()
    rs_dir.mkdir()
    client, calls, cfg = _migration(monkeypatch, tmp_path, 1, [_reg(go_dir, "gGo"), _reg(rs_dir, "gRs")], {
        "gGo": [("go://goapp", "goapp", str(go_dir))],
        "gRs": [("rust://rsapp", "rsapp", str(rs_dir)), ("go://rsapp", "rsapp", str(rs_dir))],
    }, built=("rust", "go"))

    assert client.deleted == ["gRs"]
    assert [c[0] for c in calls] == [str(rs_dir)]
    assert cfg.schema_version == GRAPH_SCHEMA_VERSION


def test_cli_a_graph_rebuilt_while_another_is_left_is_not_rebuilt_again(monkeypatch, tmp_path):
    # One graph rebuilds, another is left behind (unrecorded filters): the stamp stays, and the next
    # attempt must not delete + rebuild the first graph again.
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    regs = [_reg(a, "gA"), RepoRegistration(local_dir=str(b), graph_name="gB")]
    projects = {"gA": [("rust://a", "a", str(a))], "gB": [("rust://b", "b", str(b))]}
    client, calls, cfg = _migration(monkeypatch, tmp_path, 1, regs, projects)
    assert client.deleted == ["gA"] and cfg.schema_version == 1 and cfg.schema_rebuilt == ("gA",)

    from auryn.core import app_config
    import auryn.cli as cli
    client2 = _Client(projects)
    monkeypatch.setattr(cli, "connect_client", lambda config: client2)
    schema_migration._state = type(schema_migration._state)()
    cli._migrate_schema_if_stale(None, None, None, None, False)
    assert client2.deleted == []  # gA already rebuilt; gB still left
    assert app_config.load_config().schema_version == 1


def test_cli_a_graph_whose_rebuild_raised_after_the_delete_is_rebuilt_next_time(monkeypatch, tmp_path):
    # The ingest raises after the graph was deleted: the graph is now absent. The next attempt must
    # rebuild it (not skip it as "never written") and only then advance the stamp.
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    a = tmp_path / "a"
    a.mkdir()

    def _boom(*args, **k):
        raise OSError("unreadable file")

    with pytest.raises(OSError):
        _migration(monkeypatch, tmp_path, 1, [_reg(a, "gA")], {"gA": [("rust://a", "a", str(a))]},
                   ingest=_boom)
    assert app_config.load_config().schema_version == 1

    client = _Client({})  # gA is gone now
    calls = []
    monkeypatch.setattr(cli, "connect_client", lambda config: client)
    monkeypatch.setattr(ingest_mod, "ingest_directory", _ingest_recording(calls, ("rust",)))
    schema_migration._state = type(schema_migration._state)()
    cli._migrate_schema_if_stale(None, None, None, None, False)
    assert [c[0] for c in calls] == [str(a)]
    assert app_config.load_config().schema_version == GRAPH_SCHEMA_VERSION


def test_cli_a_rebuild_that_lost_a_language_is_retried_not_skipped(monkeypatch, tmp_path):
    # A Rust+Go graph whose rebuild brought back only Go: the next attempt sees a Go-only graph, which
    # alone would be "unaffected". It must be rebuilt again, and the stamp holds until Rust is back.
    import auryn.cli as cli
    from auryn.core import app_config, ingest as ingest_mod
    from auryn.core.graph_model import GRAPH_SCHEMA_VERSION

    a = tmp_path / "a"
    a.mkdir()
    client, _, cfg = _migration(monkeypatch, tmp_path, 1, [_reg(a, "gA")],
                                {"gA": [("rust://a", "a", str(a)), ("go://a", "a", str(a))]}, built=("go",))
    assert client.deleted == ["gA"] and cfg.schema_version == 1

    for built, stamped in ((("go",), 1), (("go", "rust"), GRAPH_SCHEMA_VERSION)):
        client = _Client({"gA": [("go://a", "a", str(a))]})  # what the partial rebuild left
        calls = []
        monkeypatch.setattr(cli, "connect_client", lambda config, c=client: c)
        monkeypatch.setattr(ingest_mod, "ingest_directory", _ingest_recording(calls, built))
        schema_migration._state = type(schema_migration._state)()
        cli._migrate_schema_if_stale(None, None, None, None, False)
        assert client.deleted == ["gA"] and [c[0] for c in calls] == [str(a)]
        assert app_config.load_config().schema_version == stamped


def test_graph_plan_rules():
    regs = [RepoRegistration(local_dir="/w/app", filters=())]
    rust = frozenset({"rust"})
    assert schema_migration.graph_plan([], regs, rust) == ("skip", None)
    assert schema_migration.graph_plan([("go", "app", "/w/app")], regs, rust) == ("skip", None)
    assert schema_migration.graph_plan([("go", "app", "/w/app")], regs, None)[0] == "rebuild"
    assert schema_migration.graph_plan([("rust", "app", "/w/app")], regs, rust)[0] == "rebuild"
    # A recorded source that isn't the registered dir never maps -- whatever the OS spells a rootless
    # POSIX path as (Windows resolves `/w/app` onto the current drive, for both sides alike).
    assert schema_migration.graph_plan([("rust", "app", "/elsewhere/app")], regs, rust)[0] == "leave"
    assert schema_migration.graph_plan([("rust", "app", "/w/app/sub")], regs, rust)[0] == "leave"
    assert schema_migration.graph_plan([("rust", "app", "app")], regs, rust)[0] == "leave"  # relative: unpinnable
    assert schema_migration.graph_plan([("rust", "app", "/w/./app/")], regs, rust)[0] == "rebuild"
    assert schema_migration.graph_plan([("rust", "other", None)], regs, rust)[0] == "leave"
    legacy = [RepoRegistration(local_dir="/w/app")]
    assert schema_migration.graph_plan([("rust", "app", "/w/app")], legacy, rust)[0] == "leave"


def test_remote_warning_names_forget_then_ingest(harness, caplog):
    # Ingesting an unchanged repo again is skipped (stored commit matches), so it keeps its old ids: the
    # warning must give the forget-then-ingest procedure, not "re-ingest".
    import logging
    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        harness(_cfg(version=1, mode="remote", repos=(_REPO,)))
    (msg,) = [r.getMessage() for r in caplog.records]
    assert "auryn forget" in msg and "same connection flags" in msg and "--project" in msg
    assert "embeddings" in msg and "then ingest it again" in msg
    assert "Re-ingest your graph" not in msg


def test_registration_records_filters_and_round_trips(tmp_path, monkeypatch):
    from auryn.core import app_config, lifecycle

    monkeypatch.setattr(app_config, "config_path", lambda: tmp_path / "config.toml")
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
