"""The deep Lean pass: Lean itself says what every declaration uses.

For each Lake project in the tree (a directory with `lakefile.lean` / `lakefile.toml`), run `lake build` IN
PLACE -- the project's own `.lake/` -- then load the built modules with the bundled exporter (`Export.lean`,
run by `lake env lean --run`, so the project's pinned toolchain runs it) and read its JSON lines. A project
whose build fails keeps the modules that did build; one whose toolchain or exporter fails is left to the fast
pass (`resolution` covers a module only when Lean exported it)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import posixpath
import re
import signal
import subprocess
from pathlib import Path

from auryn.core import scip_runner
from auryn.ingestors.lean.resolution import DeepExport

logger = logging.getLogger(__name__)

EXPORTER = Path(__file__).with_name("Export.lean")
LAKEFILES = ("lakefile.lean", "lakefile.toml")
# Seconds one project's `lake build` may take; the first build of a large proof project is minutes.
_BUILD_TIMEOUT = int(os.environ.get("AURYN_LEAN_BUILD_TIMEOUT", "3600"))
_EXPORT_TIMEOUT = int(os.environ.get("AURYN_LEAN_EXPORT_TIMEOUT", "900"))


class LeanUnavailable(scip_runner.ScipIndexerUnavailable):
    """No (opted-in) Lean toolchain to run: the caller keeps the fast pass and records why."""


_LAKE_ENV = "AURYN_LEAN_LAKE"
_INSTALL_HINT = (
    "deep Lean analysis is OFF: set AURYN_LEAN_LAKE to a `lake` binary (e.g. ~/.elan/bin/lake) to opt in. "
    "It is not auto-discovered on PATH because `lake build` runs the project's lakefile and builds its code "
    "-- for a git URL, code from that remote. Install Lean via elan (https://github.com/leanprover/elan)."
)


def find_lake() -> str:
    """The `lake` to run, from the explicit AURYN_LEAN_LAKE opt-in only -- never PATH or ~/.elan
    auto-discovery: like scip-java / scip-clang, a deep pass that executes the repo's build is a deliberate
    per-environment opt-in (core.scip_runner.resolve_trusted_tool, `which=None`).

    The path is returned as GIVEN (absolute, symlinks NOT resolved): elan's `~/.elan/bin/lake` is a symlink to
    the elan proxy, which picks the tool by argv[0], so running its realpath would run `elan`, not `lake`.
    The containment check (`scip_runner.is_inside`) still realpaths it."""
    scip_runner.resolve_trusted_tool(env_var=_LAKE_ENV, which=None, unavailable=LeanUnavailable,
                                     hint=_INSTALL_HINT)  # validates: set, and an existing file
    lake = os.path.abspath(os.environ[_LAKE_ENV])
    if not os.access(lake, os.X_OK):
        raise LeanUnavailable(f"AURYN_LEAN_LAKE ({lake}) is not executable")
    return lake


def lake_roots(paths: list[str]) -> list[str]:
    """The Lake project directories among repo-relative file paths (those holding a lakefile), outermost
    first. A dependency Lake checked out under `.lake/packages` is not one of ours."""
    roots = {p.rsplit("/", 1)[0] if "/" in p else "" for p in paths
             if p.rsplit("/", 1)[-1] in LAKEFILES and ".lake/" not in p}
    return sorted(roots, key=lambda r: (r.count("/"), r))


_SRC_DIR = re.compile(r"""\bsrcDir\s*(?::=|=)\s*"([^"]+)\"""")


def src_dirs(lakefile_text: str) -> list[str]:
    """The library source directories a lakefile configures (`srcDir := "src"` in lakefile.lean,
    `srcDir = "src"` in lakefile.toml), normalised; empty = Lake's default (the project dir itself)."""
    out = set()
    for d in _SRC_DIR.findall(lakefile_text):
        norm = posixpath.normpath(d.replace("\\", "/")).lstrip("/")  # `./src/` -> `src`; `.src` stays `.src`
        if norm and norm != ".":
            out.add(norm)
    return sorted(out, key=len, reverse=True)


def module_of(path: str, roots: list[str], srcdirs: dict[str, list[str]] | None = None) -> str:
    """A `.lean` file's module name: its path under the innermost Lake project holding it, below the
    library's `srcDir` when one is configured and the file lies under it (Lake's default: the project dir),
    dots for slashes."""
    root = max((r for r in roots if r == "" or path.startswith(r + "/")), key=len, default="")
    rel = path[len(root) + 1:] if root else path
    for d in (srcdirs or {}).get(root, []):
        if rel.startswith(d + "/"):
            rel = rel[len(d) + 1:]
            break
    return rel[:-len(".lean")].replace("/", ".")


def root_of(path: str, roots: list[str]) -> str:
    """The innermost Lake root holding `path` ("" when none)."""
    return max((r for r in roots if r == "" or path.startswith(r + "/")), key=len, default="")


def _run(cmd: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    """`subprocess.run`, but in its own process group, and on timeout the WHOLE group is killed: `lake` starts
    `lean` workers as ordinary children, which a plain timeout would leave running (and building into the
    shared checkout after its lock is released)."""
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=os.name == "posix")
    except OSError as exc:  # the toolchain can't be launched: keep the fast pass, never abort the ingest
        raise LeanUnavailable(f"could not run {cmd[0]!r}: {exc}") from exc
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:  # a timeout, or the sync itself cancelled (Ctrl-C): never leave workers behind
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def export(workdir: str, roots: list[str], modules_by_root: dict[str, list[str]],
           imports: dict[str, dict[str, list[str]]] | None = None,
           srcdirs: dict[str, list[str]] | None = None, nonempty: set[tuple[str, str]] | None = None) -> DeepExport:
    """Build each Lake project in place and export what Lean knows about its modules. `imports` (module ->
    the modules it imports) lets a module count as built only when everything it imports, transitively, is
    built too: the exporter loads the whole closure, and a stale upstream .olean would export old
    declarations under a fresh-looking module. `imports` is per Lake root (two projects may each have a
    `Main`). A module counts as covered only when the exporter returned rows for it -- or it has no
    declarations to return (`nonempty` lists the (root, module)s the scanner saw declarations in)."""
    lake = find_lake()
    if scip_runner.is_inside(lake, workdir):  # a `lake` shipped inside the tree being built must never run
        raise LeanUnavailable(f"refusing a `lake` inside the indexed tree ({lake})")
    out = DeepExport()
    for root in roots:
        mods = modules_by_root.get(root, [])
        if not mods:
            continue
        cwd = Path(workdir, root)
        try:
            build = _run([lake, "build"], cwd, _BUILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            logger.warning("lean deep pass: `lake build` in %s took over %ss; using what built", root or ".",
                           _BUILD_TIMEOUT)
        else:
            if build.returncode != 0:
                logger.warning("lean deep pass: `lake build` in %s failed; using the modules that built:\n%s",
                               root or ".", (build.stdout + build.stderr)[-2000:])
        fresh = _Freshness(cwd, set(mods), (imports or {}).get(root, {}), (srcdirs or {}).get(root, []))
        built = [m for m in mods if fresh(m)]
        if len(built) < len(mods):
            out.incomplete.append(root)
        if not built:
            continue
        try:
            run = _run([lake, "env", "lean", "--run", str(EXPORTER), *built], cwd, _EXPORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            logger.warning("lean deep pass: the exporter timed out in %s", root or ".")
            out.incomplete.append(root)
            continue
        if run.returncode != 0:
            logger.warning("lean deep pass: the exporter failed in %s:\n%s", root or ".", run.stderr[-2000:])
            out.incomplete.append(root)
            continue
        try:
            rows = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
        except json.JSONDecodeError as exc:
            logger.warning("lean deep pass: unreadable exporter output in %s (%s); keeping the fast pass",
                           root or ".", exc)
            out.incomplete.append(root)
            continue
        for row in rows:
            row["r"] = root
        exported = {r.get("m") for r in rows}
        covered = [m for m in built if m in exported or nonempty is None or (root, m) not in nonempty]
        if len(covered) < len(built):  # Lean built it but exported nothing for it: keep the fast pass
            logger.warning("lean deep pass: no export for %s in %s; they keep the fast pass",
                           sorted(set(built) - set(covered)), root or ".")
            if root not in out.incomplete:
                out.incomplete.append(root)
        out.rows.extend(r for r in rows if r.get("m") in covered)
        out.modules.update((root, m) for m in covered)
    return out


class _Freshness:
    """Whether a module's .olean is current: no older than its source, and every module of this project it
    imports (transitively) current too."""

    def __init__(self, cwd: Path, mods: set[str], imports: dict[str, list[str]], srcdirs: list[str]):
        self.cwd, self.mods, self.imports, self.srcdirs = cwd, mods, imports, srcdirs
        self.memo: dict[str, bool] = {}

    def __call__(self, module: str) -> bool:
        if module in self.memo:
            return self.memo[module]
        self.memo[module] = False  # an import cycle can't build: never fresh
        ok = self._own(module) and all(self(m) for m in self.imports.get(module, ()) if m in self.mods)
        self.memo[module] = ok
        return ok

    def _own(self, module: str) -> bool:
        rel = module.replace(".", "/")
        olean = self.cwd / ".lake" / "build" / "lib" / "lean" / f"{rel}.olean"
        srcs = [self.cwd / d / f"{rel}.lean" for d in self.srcdirs] + [self.cwd / f"{rel}.lean"]
        src = next((p for p in srcs if p.is_file()), None)
        return olean.is_file() and src is not None and olean.stat().st_mtime >= src.stat().st_mtime
