"""Install / remove Auryn's git resync hooks in a repo (ADR 0003, `commit` trigger).

When a repo's trigger is `commit`, we drop a small block into its post-commit / post-checkout /
post-merge / post-rewrite hooks that fires an incremental resync in the background. Chained
politely: the block is fenced by markers, appended to (never overwriting) any existing hook,
and removed cleanly on forget/uninstall. The hooks directory is resolved via git itself, so
`core.hooksPath` and linked worktrees are honored.

The block names the interpreter that installed it, which can go away under it -- a deleted venv,
a cleaned uv cache (the `uvx` launcher runs from one), a new `uvx` pin -- while the hook stays.
So the block falls back to the `auryn` on PATH when that interpreter is gone, logs a failed run
to the resync log (it runs in the background, where a failure is otherwise never seen), and
`refresh` re-points a hook at a newer interpreter -- the MCP server calls it on start (see
lifecycle.refresh_resync_hooks).
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

from auryn.core.home import resync_log_path

HOOKS = ("post-commit", "post-checkout", "post-merge", "post-rewrite")
_BEGIN = "# >>> auryn resync >>>"
_END = "# <<< auryn resync <<<"
_BARE = ("", "#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash")


def is_git_repo(local_dir) -> bool:
    try:
        return subprocess.run(
            ["git", "-C", str(local_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True,
        ).stdout.strip() == "true"
    except Exception:
        return False


def hooks_dir(local_dir) -> Path:
    """The repo's hooks directory, per git (honors core.hooksPath and worktrees)."""
    out = subprocess.run(
        ["git", "-C", str(local_dir), "rev-parse", "--git-path", "hooks"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    p = Path(out)
    return p if p.is_absolute() else Path(local_dir) / p


def _block(sync_cmd: list[str]) -> str:
    # Backgrounded from a subshell with its stdio detached from the hook's, so neither git nor
    # whatever reads git's output (an IDE) waits for the sync. Its output is kept only on failure.
    run = " ".join(shlex.quote(c) for c in sync_cmd)
    if len(sync_cmd) > 3 and sync_cmd[1:3] == ["-m", "auryn"]:  # `<python> -m auryn ...`: see the module docstring
        rest = " ".join(shlex.quote(c) for c in sync_cmd[3:])
        run = f"if [ -x {shlex.quote(sync_cmd[0])} ]; then {run}; else auryn {rest}; fi"
    log = resync_log_path()
    return (
        f"{_BEGIN}\n"
        f"# Resyncs Auryn's graph in the background; a failed run is logged to {log}\n"
        f"({{ out=$({run} 2>&1) || {{\n"
        f"  rc=$?; mkdir -p {shlex.quote(str(log.parent))}\n"
        f"  printf '%s %s in %s: exit %s\\n%s\\n' \"$(date '+%Y-%m-%d %H:%M:%S')\" \"${{0##*/}}\" \"$PWD\""
        f" \"$rc\" \"$out\" >>{shlex.quote(str(log))}\n"
        f"}}; }} </dev/null >/dev/null 2>&1 &)\n"
        f"{_END}\n"
    )


def _strip_block(text: str) -> str:
    out, skip = [], False
    for ln in text.splitlines(keepends=True):
        s = ln.strip()
        if s == _BEGIN:
            skip = True
        elif s == _END:
            skip = False
        elif not skip:
            out.append(ln)
    return "".join(out)


def install(local_dir, sync_cmd: list[str]) -> None:
    """Add (or refresh) our resync block in every hook, preserving any existing hook body."""
    d = hooks_dir(local_dir)
    d.mkdir(parents=True, exist_ok=True)
    block = _block(sync_cmd)
    for name in HOOKS:
        path = d / name
        if path.exists():
            base = _strip_block(path.read_text()) or "#!/bin/sh\n"
            text = (base if base.endswith("\n") else base + "\n") + block
        else:
            text = "#!/bin/sh\n" + block
        path.write_text(text)
        path.chmod(0o755)


def refresh(local_dir, sync_cmd: list[str]) -> bool:
    """Re-install our block when a hook carries it with another command -- typically another
    interpreter, from before an upgrade or a reinstall. Returns whether it did. A repo none of
    whose hooks carries our block is left alone (its hooks were removed on purpose); one that
    lost the block from only some of its hooks gets it back in all of them, as from `install`."""
    d = hooks_dir(local_dir)
    ours = [t for t in ((d / n).read_text() for n in HOOKS if (d / n).is_file()) if _BEGIN in t]
    block = _block(sync_cmd)
    if not ours or all(block in t for t in ours):
        return False
    install(local_dir, sync_cmd)
    return True


def uninstall(local_dir) -> None:
    """Remove our block from every hook; delete a hook file that was only ours."""
    try:
        d = hooks_dir(local_dir)
    except Exception:
        return
    for name in HOOKS:
        path = d / name
        if not path.exists():
            continue
        stripped = _strip_block(path.read_text())
        if stripped.strip() in _BARE:
            path.unlink()
        else:
            path.write_text(stripped)


def is_installed(local_dir) -> bool:
    try:
        d = hooks_dir(local_dir)
    except Exception:
        return False
    return any((d / n).exists() and _BEGIN in (d / n).read_text() for n in HOOKS)
