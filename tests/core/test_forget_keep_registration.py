"""Tests for `auryn forget --keep-registration` (#1028)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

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
    assert "kept repo registration" in result.output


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
        patch("auryn.cli._unhook_repo", return_value=str(repo_dir)) as mock_unhook,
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
