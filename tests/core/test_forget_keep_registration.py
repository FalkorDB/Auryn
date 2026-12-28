"""Tests for `auryn forget --keep-registration` (#1028)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from click.testing import CliRunner

from auryn import cli as cli_module
from auryn.cli import cli


def _make_plan(graph_name: str = "shared", project_name: str = "app"):
    return SimpleNamespace(
        mode="delete_project",
        graph_name=graph_name,
        project_name=project_name,
        nodes=42,
        languages=["python"],
    )


def test_forget_keep_registration_preserves_registration_and_hooks(tmp_path):
    repo_dir = tmp_path / "app"
    repo_dir.mkdir()
    reg = SimpleNamespace(graph_name="shared", project_name="app")
    plan = _make_plan()

    with (
        patch("auryn.cli._resolve_connection", return_value=object()),
        patch("auryn.cli.connect_client", return_value=MagicMock()),
        patch("auryn.core.app_config.get_repo", return_value=reg),
        patch("auryn.core.app_config.unregister_repo") as mock_unregister,
        patch("auryn.cli._unhook_repo") as mock_unhook,
        patch("auryn.core.lifecycle.plan_forget", return_value=plan),
        patch("auryn.core.lifecycle.execute_forget") as mock_execute,
    ):
        result = CliRunner().invoke(
            cli,
            ["forget", str(repo_dir), "--keep-registration", "--yes"],
        )

    assert result.exit_code == 0, result.output
    mock_execute.assert_called_once()
    mock_unhook.assert_not_called()
    mock_unregister.assert_not_called()
    assert f"Kept the registration of {repo_dir}" in result.output
    # the post hooks still get the kept repo's folder, so its own declarations are cleaned (CodeRabbit #818)
    assert mock_execute.call_args.kwargs["source_roots"] == [str(repo_dir)]


def test_forget_default_unregisters_and_unhooks(tmp_path):
    repo_dir = tmp_path / "app"
    repo_dir.mkdir()
    reg = SimpleNamespace(graph_name="shared", project_name="app")
    plan = _make_plan()

    with (
        patch("auryn.cli._resolve_connection", return_value=object()),
        patch("auryn.cli.connect_client", return_value=MagicMock()),
        patch("auryn.core.app_config.get_repo", return_value=reg),
        patch("auryn.core.app_config.unregister_repo") as mock_unregister,
        patch("auryn.cli._unhook_repo", return_value=[str(repo_dir)]) as mock_unhook,
        patch("auryn.core.lifecycle.plan_forget", return_value=plan),
        patch("auryn.core.lifecycle.execute_forget") as mock_execute,
    ):
        result = CliRunner().invoke(
            cli,
            ["forget", str(repo_dir), "--yes"],
        )

    assert result.exit_code == 0, result.output
    mock_execute.assert_called_once()
    mock_unhook.assert_called_once()
    mock_unregister.assert_called_once_with(str(repo_dir))


def test_forget_keep_registration_then_sync_rebuilds_into_the_registered_graph(monkeypatch, falkordb_connection,
                                                                               tmp_path):
    """End to end on a real graph: a repo registered in a shared graph under its own project name
    is forgotten with --keep-registration, and `auryn sync` rebuilds it there, not in the default
    per-repo graph; the registration (trigger, disabled hooks, filters) is unchanged throughout."""
    from auryn.core import app_config
    from auryn.core.graph_client import FalkorDBConfig, GraphWriter
    from auryn.core.ingest import ingest_directory

    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "mod.py").write_text("def f():\n    return 1\n")
    shared, other = f"g_shared_{uuid4().hex[:8]}", f"g_default_{uuid4().hex[:8]}"
    monkeypatch.setattr(cli_module, "connect_client", lambda cfg: falkordb_connection)
    monkeypatch.setattr(cli_module, "_resolve_connection", lambda *a: FalkorDBConfig(graph_name=other))
    monkeypatch.setattr(cli_module, "connect", lambda cfg: falkordb_connection.select_graph(cfg.graph_name))
    g = falkordb_connection.select_graph(shared)
    try:
        g.query("CREATE (:Project {id: 'python://other', name: 'other'})")  # another repo shares the graph
        ingest_directory(GraphWriter(g), str(repo), project_name="renamed", deep="off", embed="off")
        reg = app_config.RepoRegistration(local_dir=str(repo), graph_name=shared, project_name="renamed",
                                          trigger="manual", disabled_hooks=("http-endpoints",),
                                          filters=(("exclude_dirs", ("build",)),))
        app_config.register_repo(reg)

        def names():
            return sorted(r[0] for r in g.ro_query("MATCH (p:Project) RETURN p.name").result_set)

        assert names() == ["other", "renamed"]
        res = CliRunner().invoke(cli, ["forget", str(repo), "--keep-registration", "--yes"])
        assert res.exit_code == 0, res.output
        assert names() == ["other"] and app_config.get_repo(str(repo)) == reg
        assert f"auryn sync {repo}" in res.output

        res = CliRunner().invoke(cli, ["sync", str(repo)])
        assert res.exit_code == 0, res.output
        assert names() == ["other", "renamed"]
        assert g.ro_query("MATCH (f:Function {name: 'f'}) RETURN count(f)").result_set[0][0] == 1
        assert other not in falkordb_connection.list_graphs()
        assert app_config.get_repo(str(repo)) == reg
    finally:
        for name in (shared, other):
            if name in falkordb_connection.list_graphs():
                falkordb_connection.select_graph(name).delete()


def test_keep_registration_without_a_registration_says_there_was_none(tmp_path):
    repo_dir = tmp_path / "app"
    repo_dir.mkdir()
    with (
        patch("auryn.cli._resolve_connection", return_value=object()),
        patch("auryn.cli.connect_client", return_value=MagicMock()),
        patch("auryn.core.lifecycle.plan_forget", return_value=SimpleNamespace(**{**vars(_make_plan()), "mode": "drop_graph"})),
        patch("auryn.core.lifecycle.execute_forget"),
        patch("auryn.cli._unhook_repo") as mock_unhook,
    ):
        result = CliRunner().invoke(cli, ["forget", str(repo_dir), "--keep-registration", "--yes"])
    assert result.exit_code == 0, result.output
    mock_unhook.assert_not_called()
    assert "no registration to keep" in result.output
