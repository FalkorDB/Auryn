"""The git resync hooks keep working when the interpreter that installed them is gone or replaced
(core/hooks.py, lifecycle.refresh_resync_hooks): the block falls back to the `auryn` on PATH,
logs a failed run, and the MCP server re-points stale hooks at its own interpreter on start."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from auryn.core import app_config, hooks, lifecycle
from auryn.core.home import resync_log_path


# The commit-driven tests run a generated #!/bin/sh hook: on native Windows git runs it through
# git-for-windows' bundled sh, where the Windows paths in it don't round-trip.
_RUNS_HOOKS = pytest.mark.skipif(os.name == "nt", reason="the hook's Windows paths don't round-trip "
                                 "through git-for-windows' sh (as for test_hook_fires_on_commit)")


def _git(root: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    if env is None:  # a GIT_DIR inherited from an outer hook would point git at that repo instead
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "a.txt").write_text("x")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _commit(repo: Path, env: dict | None = None) -> None:
    n = len(list(repo.glob("f*.txt")))
    (repo / f"f{n}.txt").write_text("y")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {n}", env=env)


def _script(path: Path, body: str) -> Path:
    """An executable shell script at `path` -- a stand-in for an interpreter or for `auryn`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def _wait_for(path: Path, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return True
        time.sleep(0.05)
    return False


def _resync(python, repo) -> list[str]:
    return [str(python), "-m", "auryn", "sync", str(repo)]


def _path_env(tmp_path: Path, bin_dir: Path) -> dict:
    """An environment whose PATH is `bin_dir` (with git linked in) and the base system dirs -- so
    no `auryn` the developer installed can stand in for the one a test provides, or doesn't."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "git").symlink_to(shutil.which("git"))
    return {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}


@_RUNS_HOOKS
def test_hook_runs_the_recorded_interpreter(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    seen = tmp_path / "seen"
    python = _script(tmp_path / "venv" / "bin" / "python", f'echo "$@" > {seen}\n')

    hooks.install(repo, _resync(python, repo))
    _commit(repo)

    assert _wait_for(seen)
    assert seen.read_text().strip() == f"-m auryn sync {repo}"
    assert not resync_log_path().exists()  # a run that succeeds logs nothing


@_RUNS_HOOKS
def test_hook_falls_back_to_auryn_on_path_once_the_interpreter_is_gone(monkeypatch, tmp_path):
    """The uvx launcher's interpreter lives in the uv cache: `uv cache clean` deletes it, and the
    hook must still resync -- through whichever `auryn` the user's PATH has."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    seen = tmp_path / "seen"
    bin_dir = tmp_path / "bin"
    _script(bin_dir / "auryn", f'echo "$@" > {seen}\n')

    hooks.install(repo, _resync(tmp_path / "cleaned-cache" / "bin" / "python", repo))
    _commit(repo, env=_path_env(tmp_path, bin_dir))

    assert _wait_for(seen)
    assert seen.read_text().strip() == f"sync {repo}"


@_RUNS_HOOKS
def test_failed_resync_is_logged_with_its_output(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    log = resync_log_path()
    python = _script(tmp_path / "venv" / "bin" / "python", "echo 'no module named auryn' >&2\nexit 3\n")

    hooks.install(repo, _resync(python, repo))
    _commit(repo)

    assert _wait_for(log)
    text = log.read_text()
    assert f"post-commit in {repo.resolve()}: exit 3" in text
    assert "no module named auryn" in text


@_RUNS_HOOKS
def test_missing_interpreter_and_no_auryn_on_path_is_logged(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    log = resync_log_path()

    hooks.install(repo, _resync(tmp_path / "deleted-venv" / "bin" / "python", repo))
    _commit(repo, env=_path_env(tmp_path, tmp_path / "bin"))  # no `auryn` on PATH

    assert _wait_for(log)
    assert ": exit 127" in log.read_text()


@_RUNS_HOOKS
def test_hook_does_not_hold_gits_output_open(monkeypatch, tmp_path):
    """Whoever reads git's output (an IDE, `subprocess.run(capture_output=True)`) waits for every
    writer to close it: the backgrounded sync must not keep the hook's stdio."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    done = tmp_path / "done"
    python = _script(tmp_path / "venv" / "bin" / "python", f"echo working; sleep 8; echo x > {done}\n")
    hooks.install(repo, _resync(python, repo))

    start = time.monotonic()
    _commit(repo)  # capture_output=True: returns only once the pipes close
    assert time.monotonic() - start < 4
    assert not done.exists()


def test_refresh_repoints_a_stale_block_and_keeps_the_user_body(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    (d / "post-commit").write_text("#!/bin/sh\necho mine\n")
    (d / "post-commit").chmod(0o755)
    hooks.install(repo, _resync("/old/uv/archive/bin/python", repo))

    assert hooks.refresh(repo, _resync("/new/uv/archive/bin/python", repo)) is True

    for name in hooks.HOOKS:
        text = (d / name).read_text()
        assert "/new/uv/archive/bin/python" in text and "/old/" not in text
        assert text.count("# >>> auryn resync >>>") == 1
    assert "echo mine" in (d / "post-commit").read_text()
    assert hooks.refresh(repo, _resync("/new/uv/archive/bin/python", repo)) is False  # already current


def test_refresh_rewrites_the_earlier_block_format(monkeypatch, tmp_path):
    """Hooks written by earlier releases (no fallback, output to /dev/null) are brought to the
    current block by the first refresh."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    old = f"# >>> auryn resync >>>\n/old/python -m auryn sync {repo} >/dev/null 2>&1 &\n# <<< auryn resync <<<\n"
    for name in hooks.HOOKS:
        (d / name).write_text("#!/bin/sh\n" + old)
        (d / name).chmod(0o755)

    assert hooks.refresh(repo, _resync(sys.executable, repo)) is True
    text = (d / "post-commit").read_text()
    assert "/dev/null 2>&1 &\n#" not in text and "/old/python" not in text
    assert str(resync_log_path()) in text


def test_refresh_leaves_a_repo_without_our_block_alone(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    (d / "post-commit").write_text("#!/bin/sh\necho mine\n")

    assert hooks.refresh(repo, _resync(sys.executable, repo)) is False
    assert (d / "post-commit").read_text() == "#!/bin/sh\necho mine\n"
    assert not (d / "post-merge").exists()


def test_refresh_resync_hooks_rewrites_registered_commit_repos_only(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "executable", "/new/python")
    stale = _init_repo(tmp_path / "stale")
    saved = _init_repo(tmp_path / "save-trigger")  # carries a block, but its trigger is `save` now
    hooks.install(stale, _resync("/old/python", stale))
    hooks.install(saved, _resync("/old/python", saved))
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(stale)))
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(saved), trigger="save"))
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(tmp_path / "deleted")))

    assert lifecycle.refresh_resync_hooks() == [str(stale)]
    assert "/new/python" in (hooks.hooks_dir(stale) / "post-commit").read_text()
    assert "/old/python" in (hooks.hooks_dir(saved) / "post-commit").read_text()
    assert lifecycle.refresh_resync_hooks() == []  # nothing left to rewrite


def test_refresh_resync_hooks_settles_on_one_worktree_of_a_shared_hooks_dir(monkeypatch, tmp_path):
    """Linked worktrees share one hooks directory. It is refreshed once, to the worktree-agnostic
    `sync --if-registered .` block (#826), which also replaces a pre-#826 block naming one
    worktree."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "executable", "/new/python")
    main = _init_repo(tmp_path / "main")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    for repo in (main, wt):  # each ingest installs into the shared directory; the last one wins
        app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
        hooks.install(repo, _resync("/old/python", repo))

    assert lifecycle.refresh_resync_hooks() == [str(wt)]
    text = (hooks.hooks_dir(main) / "post-commit").read_text()
    assert "/new/python -P -m auryn sync --if-registered ." in text
    assert "else auryn sync --if-registered .; fi" in text  # the PATH fallback survives `-P`
    assert str(wt) not in text.split("logged to")[0] and f"sync {shlex.quote(str(wt))}" not in text
    assert lifecycle.refresh_resync_hooks() == []


@_RUNS_HOOKS
def test_a_newline_in_the_home_path_cannot_add_a_line_to_the_hook(monkeypatch, tmp_path):
    """The block names the resync log in a `#` comment. A newline in AURYN_HOME ended that comment,
    and the rest of the path ran as a line of the hook."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home\ntouch INJECTED\n#"))
    block = hooks._block(["true"])

    subprocess.run(["sh", "-c", block], cwd=tmp_path, check=True)

    assert not (tmp_path / "INJECTED").exists()


def test_install_rewrites_a_hook_in_one_step(monkeypatch, tmp_path):
    """Two `auryn mcp` that start together both refresh a stale hook. Rewritten in place, the hook
    is empty for a moment, and the other process, reading it then, writes it back without the
    user's lines. Until the new text lands, a reader must still see the whole old hook."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    hook = hooks.hooks_dir(repo) / "post-commit"
    hook.write_text("#!/bin/sh\necho mine\n")
    hook.chmod(0o750)
    hooks.install(repo, _resync("/old/python", repo))
    before = hook.read_text()
    seen = {}
    real_replace = os.replace

    def replace(src, dst):
        seen.setdefault(Path(dst).name, Path(dst).read_text())  # what a concurrent reader gets
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    hooks.install(repo, _resync("/new/python", repo))

    assert seen["post-commit"] == before
    assert "echo mine" in hook.read_text() and "/new/python" in hook.read_text()
    if os.name != "nt":
        assert hook.stat().st_mode & 0o777 == 0o750  # the mode the user gave it
    assert not [p for p in hook.parent.iterdir() if p.name.endswith(".auryn")]  # no temp file left


def test_a_new_hook_is_executable_the_moment_it_appears(monkeypatch, tmp_path):
    """A new hook's mode is set before the rename publishes it: a concurrent install that copied
    the mode of a just-published 0600 file would otherwise leave the hook disabled for good."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    hook = hooks.hooks_dir(repo) / "post-commit"
    hook.unlink(missing_ok=True)
    modes = {}
    real_replace = os.replace

    def replace(src, dst):
        modes.setdefault(Path(dst).name, os.stat(src).st_mode & 0o777)  # the mode it is published with
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    hooks.install(repo, _resync("/new/python", repo))
    if os.name != "nt":
        assert modes["post-commit"] == 0o755


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="POSIX directory permissions; root ignores them")
def test_a_writable_hook_in_a_read_only_hooks_directory_is_rewritten_in_place(monkeypatch, tmp_path):
    """No temp file can go beside a hook in a directory we may not write: the hook, writable
    itself, is rewritten in place as before rather than failing the ingest."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    hooks.install(repo, _resync("/old/python", repo))
    for name in hooks.HOOKS:
        assert (d / name).exists()
    d.chmod(0o555)
    try:
        hooks.install(repo, _resync("/new/python", repo))
        assert "/new/python" in (d / "post-commit").read_text()
    finally:
        d.chmod(0o755)


def test_mcp_server_refreshes_hooks_on_start_and_starts_when_that_fails(monkeypatch):
    import auryn.cli as cli_mod
    import auryn.mcp.server as server_mod

    calls = []

    def failing_refresh():
        calls.append("refresh")
        raise RuntimeError("unreadable config")

    class _Server:
        def run(self, transport):
            calls.append(f"run:{transport}")

    monkeypatch.setattr(lifecycle, "refresh_resync_hooks", failing_refresh)
    monkeypatch.setattr(cli_mod, "_resolve_connection", lambda *a: None)
    monkeypatch.setattr(cli_mod, "connect_client", lambda config: None)
    monkeypatch.setattr(server_mod, "create_server", lambda *a, **k: _Server())

    res = CliRunner().invoke(cli_mod.cli, ["mcp", "--graph-name", "g"])
    for t in threading.enumerate():
        if t.name == "refresh-resync-hooks":
            t.join(5)

    assert res.exit_code == 0, res.output
    assert sorted(calls) == ["refresh", "run:stdio"]


def test_refresh_rewrites_a_hook_holding_the_current_block_and_another(monkeypatch, tmp_path):
    """Regression: a hook carrying the current block AND an older (or a duplicate) one is not up
    to date -- every commit would run two resyncs. Refresh leaves exactly one, the current one."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    cmd = _resync("/new/python", repo)
    hooks.install(repo, cmd)
    old = f"# >>> auryn resync >>>\n/old/python -m auryn sync {repo} >/dev/null 2>&1 &\n# <<< auryn resync <<<\n"
    for name in hooks.HOOKS:
        (d / name).write_text((d / name).read_text() + old)
    (d / "post-merge").write_text((d / "post-merge").read_text() + hooks._block(cmd))  # a duplicate

    assert hooks.refresh(repo, cmd) is True
    for name in hooks.HOOKS:
        text = (d / name).read_text()
        assert text.count("# >>> auryn resync >>>") == 1 and "/old/python" not in text
        assert hooks._block(cmd) in text
    assert hooks.refresh(repo, cmd) is False


def test_refresh_spares_the_common_hooks_a_registered_sibling_runs(monkeypatch, tmp_path):
    """Regression: worktree B moved to its own `core.hooksPath` (.husky), which still holds a stale
    block. Refreshing B cleans .husky, but must not sweep the shared `.git/hooks` that registered
    worktree A still runs (the protection `forget` uses, #826)."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "executable", "/new/python")
    main = _init_repo(tmp_path / "main")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(main)))
    hooks.install(main, lifecycle.commit_hook_command())  # A: current block in the shared hooks
    _git(main, "config", "extensions.worktreeConfig", "true")
    _git(wt, "config", "--worktree", "core.hooksPath", ".husky")
    husky = wt / ".husky"
    husky.mkdir()
    old = "# >>> auryn resync >>>\n/old/python -m auryn sync . >/dev/null 2>&1 &\n# <<< auryn resync <<<\n"
    (husky / "post-commit").write_text("#!/bin/sh\n" + old + "echo husky\n")
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(wt)))

    lifecycle.refresh_resync_hooks()

    shared = hooks.hooks_dir(main) / "post-commit"
    assert hooks._block(lifecycle.commit_hook_command()) in shared.read_text()  # A still resyncs
    assert (husky / "post-commit").read_text() == "#!/bin/sh\necho husky\n"  # B's stale block is gone
