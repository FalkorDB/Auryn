"""The deep Lean pass: Lean itself says what every declaration uses.

For each Lake project in the tree (a directory with `lakefile.lean` / `lakefile.toml`), run `lake build` IN
PLACE -- the project's own `.lake/` -- then load the built modules with the bundled exporter (`Export.lean`,
run by `lake env lean --run`, so the project's pinned toolchain runs it) and read its JSON lines. A project
whose build fails keeps the modules that did build; one whose toolchain or exporter fails is left to the fast
pass (`resolution` covers a module only when Lean exported it)."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

from auryn.ingestors.lean.resolution import DeepExport

logger = logging.getLogger(__name__)

EXPORTER = Path(__file__).with_name("Export.lean")
LAKEFILES = ("lakefile.lean", "lakefile.toml")
# Seconds one project's `lake build` may take; the first build of a large proof project is minutes.
_BUILD_TIMEOUT = int(os.environ.get("AURYN_LEAN_BUILD_TIMEOUT", "3600"))
_EXPORT_TIMEOUT = int(os.environ.get("AURYN_LEAN_EXPORT_TIMEOUT", "900"))


class LeanUnavailable(RuntimeError):
    """No Lean toolchain (`lake`) to run: the caller keeps the fast pass and records why."""


def find_lake() -> str:
    lake = shutil.which("lake") or str(Path.home() / ".elan" / "bin" / "lake")
    if not Path(lake).is_file():
        raise LeanUnavailable("no `lake` on PATH or in ~/.elan/bin (install Lean via elan)")
    return lake


def lake_roots(paths: list[str]) -> list[str]:
    """The Lake project directories among repo-relative file paths (those holding a lakefile), outermost
    first. A dependency Lake checked out under `.lake/packages` is not one of ours."""
    roots = {p.rsplit("/", 1)[0] if "/" in p else "" for p in paths
             if p.rsplit("/", 1)[-1] in LAKEFILES and ".lake/" not in p}
    return sorted(roots, key=lambda r: (r.count("/"), r))


def module_of(path: str, roots: list[str]) -> str:
    """A `.lean` file's module name: its path under the innermost Lake project holding it (`srcDir` = the
    project dir, Lake's default), dots for slashes."""
    root = max((r for r in roots if r == "" or path.startswith(r + "/")), key=len, default="")
    rel = path[len(root) + 1:] if root else path
    return rel[:-len(".lean")].replace("/", ".")


def export(workdir: str, roots: list[str], modules_by_root: dict[str, list[str]]) -> DeepExport:
    """Build each Lake project in place and export what Lean knows about its modules."""
    lake = find_lake()
    out = DeepExport()
    for root in roots:
        mods = modules_by_root.get(root, [])
        if not mods:
            continue
        cwd = Path(workdir, root)
        try:
            build = subprocess.run([lake, "build"], cwd=cwd, capture_output=True, text=True, timeout=_BUILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            logger.warning("lean deep pass: `lake build` in %s took over %ss; using what built", root or ".",
                           _BUILD_TIMEOUT)
        else:
            if build.returncode != 0:
                logger.warning("lean deep pass: `lake build` in %s failed; using the modules that built:\n%s",
                               root or ".", (build.stdout + build.stderr)[-2000:])
        built = [m for m in mods if _built(cwd, m)]
        if not built:
            continue
        try:
            run = subprocess.run([lake, "env", "lean", "--run", str(EXPORTER), *built], cwd=cwd, capture_output=True,
                                 text=True, timeout=_EXPORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            logger.warning("lean deep pass: the exporter timed out in %s", root or ".")
            continue
        if run.returncode != 0:
            logger.warning("lean deep pass: the exporter failed in %s:\n%s", root or ".", run.stderr[-2000:])
            continue
        out.rows.extend(json.loads(line) for line in run.stdout.splitlines() if line.startswith("{"))
        out.modules.update(built)
    return out


def _built(cwd: Path, module: str) -> bool:
    """Whether `module` has an .olean no older than its source (a stale one would export old declarations)."""
    rel = module.replace(".", "/")
    olean, src = cwd / ".lake" / "build" / "lib" / "lean" / f"{rel}.olean", cwd / f"{rel}.lean"
    return olean.is_file() and src.is_file() and olean.stat().st_mtime >= src.stat().st_mtime
