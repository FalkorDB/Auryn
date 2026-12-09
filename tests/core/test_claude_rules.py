"""The Auryn rule block in the user's CLAUDE.md (core/claude_rules.py): added at the end, refreshed
in place, taken out exactly, and wired into the Claude Code adapter's register/deregister."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from auryn.core import claude_rules


def test_install_creates_the_file_with_only_the_block(tmp_path):
    path = tmp_path / ".claude" / "CLAUDE.md"
    claude_rules.install(path)
    text = path.read_text()
    assert text == claude_rules.RULE
    for cmd in ("auryn def NAME", "auryn callers NAME", "auryn callees NAME", "auryn path FROM TO"):
        assert cmd in text
    assert "[auryn] ... has an Auryn code graph" in text  # its trigger: the SessionStart note
    assert "mcp__auryn__" in text  # the fallback when a sandboxed shell can't reach the database


def test_install_appends_after_the_users_text_and_is_idempotent(tmp_path):
    path = tmp_path / "CLAUDE.md"
    path.write_text("# My rules\n\n- be terse\n")
    claude_rules.install(path)
    once = path.read_text()
    assert once.startswith("# My rules\n\n- be terse\n\n" + claude_rules.BEGIN)
    claude_rules.install(path)
    assert path.read_text() == once


def test_a_reinstall_refreshes_an_old_block_in_place(tmp_path):
    path = tmp_path / "CLAUDE.md"
    path.write_text(f"top\n\n{claude_rules.BEGIN}\nold wording\n{claude_rules.END}\n\nbottom\n")
    claude_rules.install(path)
    text = path.read_text()
    assert "old wording" not in text and text.count(claude_rules.BEGIN) == 1
    assert text.startswith("top\n") and "bottom\n" in text


def test_uninstall_restores_the_users_file_byte_for_byte(tmp_path):
    path = tmp_path / "CLAUDE.md"
    original = "# My rules\n\n- be terse\n"
    path.write_text(original)
    claude_rules.install(path)
    claude_rules.uninstall(path)
    assert path.read_text() == original


def test_uninstall_deletes_a_file_that_held_only_the_block(tmp_path):
    path = tmp_path / "CLAUDE.md"
    claude_rules.install(path)
    claude_rules.uninstall(path)
    assert not path.exists()
    claude_rules.uninstall(path)  # nothing there: a no-op


def test_a_begin_marker_without_its_end_keeps_the_users_lines(tmp_path):
    path = tmp_path / "CLAUDE.md"
    text = f"mine\n{claude_rules.BEGIN}\nalso mine\n"
    path.write_text(text)
    claude_rules.uninstall(path)
    assert path.read_text() == text


def _ok(cmd):
    return subprocess.CompletedProcess(cmd, 0, "", "")


def test_claude_code_register_adds_the_block_and_deregister_removes_it(tmp_path):
    from auryn.core.agents import ClaudeCode

    settings = Path(os.environ["AURYN_CLAUDE_SETTINGS"])  # conftest points it into tmp_path
    rules = settings.parent / "CLAUDE.md"
    rules.write_text("# keep me\n")
    cc = ClaudeCode(run=_ok, skills_dir=tmp_path / "skills", config_path=tmp_path / "claude.json")
    reg = cc.register(["PY", "-m", "auryn", "mcp"])
    assert claude_rules.is_installed(rules)
    cc.deregister(reg)
    assert rules.read_text() == "# keep me\n"
