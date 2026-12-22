"""Deep Rust call resolution via rust-analyzer's SCIP index (the `deep_sync` engine, mirroring C#'s
Roslyn and Python's jedi deep passes).

The fast tree-sitter pass resolves CALLS *by name*, so a method on a `dyn`/`impl`/generic receiver, an
untyped local, or a cross-module/crate callee is dropped or guessed (see `unresolved_calls`, #792/#794).
rust-analyzer resolves them precisely. We ask it for a SCIP index (`rust-analyzer scip <root>`); the
index is then turned into resolved CALLS by the shared, language-agnostic `core.scip_resolve` (occurrence
containment over the fast pass's `CallableLocation`s) -- the same code scip-typescript and other SCIP
indexers use. This module is just the Rust-specific RUNNER: locate rust-analyzer and produce the
`index.scip` bytes.

Graceful degradation is the contract (as with Roslyn's `RoslynUnavailable`): if rust-analyzer isn't
available or the crate can't be analyzed, `RustAnalyzerUnavailable` is raised and git_sync falls back to
the tree-sitter fast pass. v1 resolves INTRA-project calls only and leaves the fast pass's `extern://`
placeholders untouched (so stdlib/other-crate edges and cross-repo reconciliation are preserved)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from auryn.core.scip_runner import ScipIndexerUnavailable, is_inside

# The SCIP->CALLS derivation (resolve_calls and the symbol helpers) is shared infrastructure -- import it
# from core.scip_resolve directly at the call sites (git_sync / tests), not via this runner module.

_SCIP_TIMEOUT_SECONDS = int(os.environ.get("AURYN_RUST_ANALYZER_TIMEOUT", "900"))


class RustAnalyzerUnavailable(ScipIndexerUnavailable):
    """rust-analyzer could not be located or failed to produce a SCIP index -- the signal for git_sync
    to fall back to the tree-sitter fast pass. (rust-analyzer is a trusted toolchain binary resolved via
    rustup, so this runner keeps its own discovery and output-fallback rather than using scip_runner's
    PATH/opt-in helpers.)"""


def _tool_command(root: str | None = None) -> list[str]:
    """Locate a usable rust-analyzer, in priority order (mirrors roslyn._tool_command):
      1. `AURYN_RUST_ANALYZER` env override (an explicit binary path);
      2. `rustup which rust-analyzer` in the indexed workspace -- respects its toolchain pin and
         resolves the real binary only when the component is installed;
      3. a plain `rust-analyzer` on PATH (Homebrew, a manual install, or a working rustup proxy).
    Raises RustAnalyzerUnavailable (with the one-line `rustup component add` hint) if none resolve. The
    chosen command is still validated by use -- a proxy whose component is missing fails at scip time
    and is turned into RustAnalyzerUnavailable there."""
    override = os.environ.get("AURYN_RUST_ANALYZER")
    if override:
        return [override]

    # Ingesting one crate still gives the rest of its checkout control over sibling
    # files. A linked worktree has a .git file instead of a directory.
    checkout = None
    if root:
        source = Path(root).resolve()
        checkout = next((p for p in (source, *source.parents) if (p / ".git").exists()), source)

    def external(path: str) -> str:
        # Normalize '..' only for the lexical check. Collapsing it in the command
        # itself could change which file runs when a preceding component is a symlink.
        candidate = Path(path).absolute()
        if checkout and (Path(os.path.abspath(candidate)).is_relative_to(checkout)
                         or is_inside(str(candidate.parent), str(checkout))
                         or is_inside(str(candidate), str(checkout))):
            raise RustAnalyzerUnavailable(f"refusing to run a tool inside the indexed workspace: {path}")
        return str(candidate)

    rustup = shutil.which("rustup")
    if rustup:
        try:
            got = subprocess.run([external(rustup), "which", "rust-analyzer"], cwd=root,
                                 capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            pass  # rustup missing/broken -> fall through to a plain PATH lookup below
        else:
            if got.returncode == 0:
                # A PATH proxy would repeat the workspace selection we couldn't validate.
                path = got.stdout.strip()
                if not os.path.isabs(path) or not os.path.isfile(path) or not os.access(path, os.X_OK):
                    raise RustAnalyzerUnavailable(f"rustup returned an unusable rust-analyzer path: {path!r}")
                # rustup which selects a concrete component. Keep its target stable across chdir.
                return [os.path.realpath(external(path))]
    found = shutil.which("rust-analyzer")
    if found:
        return [external(found)]
    raise RustAnalyzerUnavailable(
        "rust-analyzer not found. Install it with `rustup component add rust-analyzer`, "
        "or set AURYN_RUST_ANALYZER to its path."
    )


def run_scip(root: str) -> bytes:
    """Run `rust-analyzer scip <root>` and return the raw `index.scip` bytes. Raises
    RustAnalyzerUnavailable on any failure (tool missing, non-zero exit, unbuildable crate, no output)
    so the caller can fall back to the fast pass. `root` must be a cargo project directory on disk."""
    cmd = _tool_command(root)
    with tempfile.TemporaryDirectory() as tmp:
        out_path = os.path.join(tmp, "index.scip")
        argv = [*cmd, "scip", root, "--output", out_path]
        try:
            proc = subprocess.run(
                argv, cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=_SCIP_TIMEOUT_SECONDS, check=False,
            )
        except OSError as exc:  # FileNotFoundError, PermissionError (non-executable override), etc.
            raise RustAnalyzerUnavailable(f"could not execute {argv[0]!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RustAnalyzerUnavailable(f"rust-analyzer scip timed out after {_SCIP_TIMEOUT_SECONDS}s") from exc
        # Older rust-analyzer ignores --output and writes index.scip into CWD; accept either.
        produced = out_path if os.path.exists(out_path) else os.path.join(root, "index.scip")
        if proc.returncode != 0 or not os.path.exists(produced):
            tail = (proc.stderr or b"").decode("utf-8", "replace")[-600:]
            raise RustAnalyzerUnavailable(f"rust-analyzer scip exited {proc.returncode}: {tail}")
        with open(produced, "rb") as fh:
            data = fh.read()
        if produced != out_path:  # clean up the CWD artifact from the fallback path
            try:
                os.remove(produced)
            except OSError:
                pass  # best-effort cleanup -- a leftover index.scip in the checkout is harmless
    return data
