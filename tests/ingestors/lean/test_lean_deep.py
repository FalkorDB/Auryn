"""The deep pass's own logic, with a fake `lake` (no toolchain needed): which modules count as built, and
how a broken exporter or a stale upstream is handled."""

from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest
from auryn.ingestors.lean import deep


def _olean(root, module, *, src_mtime, olean_mtime, src_dir=""):
    rel = module.replace(".", "/")
    src = root / src_dir / f"{rel}.lean" if src_dir else root / f"{rel}.lean"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("-- x\n")
    os.utime(src, (src_mtime, src_mtime))
    ol = root / ".lake" / "build" / "lib" / "lean" / f"{rel}.olean"
    ol.parent.mkdir(parents=True, exist_ok=True)
    ol.write_bytes(b"")
    os.utime(ol, (olean_mtime, olean_mtime))


def _fake_lake(monkeypatch, export_stdout):
    calls = []

    def run(cmd, cwd, timeout):
        calls.append(cmd)
        out = export_stdout if "--run" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(deep, "find_lake", lambda: "/fake/lake")
    monkeypatch.setattr(deep, "_run", run)
    return calls


def test_a_stale_upstream_keeps_its_importers_out(tmp_path, monkeypatch):
    """A failed rebuild of `A` leaves its old .olean: `B` (fresh itself, importing A) must not be exported
    against it."""
    _olean(tmp_path, "A", src_mtime=200, olean_mtime=100)  # stale
    _olean(tmp_path, "B", src_mtime=100, olean_mtime=200)
    _olean(tmp_path, "C", src_mtime=100, olean_mtime=200)
    calls = _fake_lake(monkeypatch, '{"m": "C", "n": "c", "p": false, "k": "def", "s": 1, "e": 1, "u": []}\n')
    out = deep.export(str(tmp_path), [""], {"": ["A", "B", "C"]}, imports={"": {"B": ["A"], "C": []}})
    assert out.modules == {("", "C")}
    assert calls[-1][-1:] == ["C"]  # only C goes to the exporter
    assert out.incomplete == [""] and all(r["r"] == "" for r in out.rows)


def test_malformed_exporter_output_falls_back(tmp_path, monkeypatch):
    _olean(tmp_path, "A", src_mtime=100, olean_mtime=200)
    _fake_lake(monkeypatch, '{"m": "A", "n": "a", truncated\n')
    out = deep.export(str(tmp_path), [""], {"": ["A"]})
    assert out.modules == set() and out.rows == [] and out.incomplete == [""]


def test_src_dir_modules_and_artifacts(tmp_path, monkeypatch):
    """A library with `srcDir = "src"`: `src/Foo/Bar.lean` is module `Foo.Bar`, found as built."""
    assert deep.src_dirs('lean_lib Foo where\n  srcDir := "src"\n') == ["src"]
    assert deep.module_of("p/src/Foo/Bar.lean", ["p"], {"p": ["src"]}) == "Foo.Bar"
    _olean(tmp_path, "Foo.Bar", src_mtime=100, olean_mtime=200, src_dir="src")
    _fake_lake(monkeypatch, "")
    out = deep.export(str(tmp_path), [""], {"": ["Foo.Bar"]}, srcdirs={"": ["src"]})
    assert out.modules == {("", "Foo.Bar")}


def _alive(pid: int) -> bool:
    """Running, not merely a zombie awaiting a reaper (a container's PID 1 may never reap orphans)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                          check=False).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


@pytest.mark.skipif(os.name != "posix" or shutil.which("ps") is None,
                    reason="process-group kill is POSIX-only; the liveness check needs `ps`")
def test_run_kills_the_whole_process_group_on_timeout(tmp_path):
    """`lake` starts `lean` workers as children: a timeout must take them down too."""
    pidfile = tmp_path / "child.pid"
    # the worker doesn't hold the pipes, so only a group kill -- not the timeout itself -- can end it early
    script = f"sleep 30 >/dev/null 2>&1 & echo $! > {pidfile}; wait"
    with pytest.raises(subprocess.TimeoutExpired):  # the timeout is the scenario under test
        deep._run(["sh", "-c", script], tmp_path, timeout=1)
    child = int(pidfile.read_text())
    for _ in range(50):
        if not _alive(child):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the child worker survived the timeout")


def test_a_built_module_the_exporter_skipped_is_not_covered(tmp_path, monkeypatch):
    """`B` built, but the exporter returned nothing for it although it has declarations: B keeps the
    fast pass, and the root is incomplete (so a retry runs)."""
    _olean(tmp_path, "A", src_mtime=100, olean_mtime=200)
    _olean(tmp_path, "B", src_mtime=100, olean_mtime=200)
    _fake_lake(monkeypatch, '{"m": "A", "n": "a", "p": false, "k": "def", "s": 1, "e": 1, "u": []}\n')
    out = deep.export(str(tmp_path), [""], {"": ["A", "B"]}, nonempty={("", "A"), ("", "B")})
    assert out.modules == {("", "A")} and out.incomplete == [""]


def test_a_toolchain_that_cannot_launch_is_unavailable(tmp_path):
    import pytest as _pt
    with _pt.raises(deep.LeanUnavailable):
        deep._run([str(tmp_path / "missing-lake"), "build"], tmp_path, timeout=5)
