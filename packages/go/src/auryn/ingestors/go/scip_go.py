"""Deep Go call resolution via Sourcegraph's scip-go indexer (the `deep_sync` engine, mirroring Rust's
rust-analyzer, C#'s Roslyn, Python's jedi, and TypeScript's scip-typescript deep passes).

The fast tree-sitter pass resolves CALLS *by name*, so a method on an interface/inferred receiver, or a
cross-package callee that collides with a same-named local, is dropped or guessed. scip-go resolves them
precisely via go/types. We ask it for a SCIP index (`scip-go index`); the index is turned into resolved
CALLS by the shared, language-agnostic `core.scip_resolve` (occurrence containment over the fast pass's
`CallableLocation`s) -- the same code the Rust/TS deep passes use. This module is just the Go-specific
RUNNER: locate scip-go and produce the `index.scip` bytes.

Graceful degradation is the contract (as with the other deep engines): if scip-go isn't available or the
module can't be loaded, `ScipGoUnavailable` is raised and git_sync falls back to the tree-sitter fast
pass. v1 resolves INTRA-project calls only over a single module (`--module-root`); a nested/multi-module
repo whose SCIP paths don't line up with the repo-relative paths simply resolves fewer calls and is a
follow-up. Needs a Go toolchain (>=1.26, or GOTOOLCHAIN=auto to auto-provision one)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

from auryn.core import scip_runner

_SCIP_TIMEOUT_SECONDS = int(os.environ.get("AURYN_SCIP_GO_TIMEOUT", "900"))

_INSTALL_HINT = (
    "scip-go not found on PATH. Install it with "
    "`go install github.com/scip-code/scip-go/cmd/scip-go@latest` (needs Go >=1.26, or GOTOOLCHAIN=auto), "
    "or set AURYN_SCIP_GO to its path."
)


class ScipGoUnavailable(scip_runner.ScipIndexerUnavailable):
    """scip-go could not be located or failed to produce a SCIP index -- the signal for git_sync to fall
    back to the tree-sitter fast pass."""


def _tool_command() -> list[str]:
    """Locate a usable scip-go from a TRUSTED location: `AURYN_SCIP_GO` override, else `scip-go` on PATH
    (a user-controlled `go install`). See scip_runner.resolve_trusted_tool for the trust model."""
    return scip_runner.resolve_trusted_tool(
        env_var="AURYN_SCIP_GO", which="scip-go", unavailable=ScipGoUnavailable, hint=_INSTALL_HINT)


def ensure_tool() -> None:
    """Raise ScipGoUnavailable if scip-go can't be located AT ALL -- lets a multi-module caller tell the
    "tool missing" case (fall back to the fast pass entirely) from a per-module index failure (skip that
    module, keep the rest). A no-op when scip-go is present."""
    _tool_command()


def workspace_call(module_dir: str, module_path: str, checkout: str) -> "tuple[list[str], str] | None":
    """How to index the module in `module_dir` from the folder of the `go.work` that lists it: the arguments for
    `run_scip`, and the folder relative to `checkout`, where the index's document paths then start. None = index
    the module from its own folder, as always.

    A workspace gives its modules no version, so for every package that a module imports from a sibling, scip-go
    checks whether the sibling belongs to the same repo. Inside its `--module-root` it takes that for granted.
    For a sibling anywhere else it asks the web, one request after the other, unless the module paths are on
    github.com. In a big repo that takes minutes.

    Go is asked which `go.work` is in effect and what it lists, so the user's `GOWORK=off` counts, also one saved
    with `go env -w`. One outside `checkout` is not used. A module in a folder named `.x` or `_x` stays with its
    own folder: Go leaves such a folder out of a pattern that starts above it."""
    go = shutil.which("go")
    if go is None or scip_runner.is_inside(go, checkout):  # never run a `go` that lives inside the checkout
        return None

    def ask(*question: str) -> bytes:  # "local": a question is no reason to download the Go that a go.work wants
        return subprocess.run([os.path.abspath(go), *question], cwd=module_dir, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60, check=False,
                              env={**os.environ, "GOTOOLCHAIN": "local"}).stdout

    try:
        gowork = os.path.normpath(os.fsdecode(ask("env", "GOWORK")).strip())
        if not os.path.isabs(gowork) or not scip_runner.is_inside(gowork, checkout):  # empty = none, or "off"
            return None
        uses = json.loads(ask("work", "edit", "-json", gowork)).get("Use") or ()
        folder = os.path.dirname(gowork)
        module = os.path.relpath(os.path.realpath(module_dir), os.path.realpath(folder))
    except (OSError, ValueError, subprocess.SubprocessError):  # ValueError: no JSON, or a folder on another drive
        return None
    # Go compares these paths as they are written: a link in an absolute one is not resolved, so not here either.
    listed = {os.path.normpath(os.path.join(folder, use["DiskPath"])) for use in uses}
    if (os.path.join(folder, module) not in listed or module.startswith("..")
            or os.path.basename(module).startswith((".", "_"))):
        return None  # not listed, beside or above the go.work, or in its folder (".") where nothing is asked
    args = [f"--module-root={folder}", f"--module-path={module_path}", f"./{module.replace(os.sep, '/')}/..."]
    return args, os.path.relpath(os.path.realpath(folder), os.path.realpath(checkout))


def run_scip(root: str, containment_root: str | None = None, patterns: "tuple[str, ...]" = (),
             processors: int | None = None, workspace_args: "list[str] | None" = None) -> bytes:
    """Run `scip-go index` over the module at `root` and return the raw `index.scip` bytes. Raises
    ScipGoUnavailable on any failure (tool missing, timeout, no output) so the caller can fall back to the
    fast pass. `root` must be a Go module directory (a go.mod) on disk.

    `patterns` = extra package patterns to index BEYOND the module's own `./...`. scip-go's default
    (`./...`) EXCLUDES `vendor/` (Go tooling treats it specially), so a vendored dependency's functions are
    never INDEXED -- a call into one is marked `external` and can't resolve to the vendored node the fast
    pass ingested (the app->dep reachability gap). Passing each required module's `<path>/...` pattern makes
    scip-go emit SCIP documents for those (vendored) packages too, so calls into them resolve. Only passed
    when the graph actually HAS the dep nodes (`--include-deps`); indexing deps is the dominant cost, so it
    is opt-in per that.

    `containment_root` (default `root`) is the trust boundary for the tool-location check: we refuse a
    scip-go binary that lives inside it. The per-module caller passes the WHOLE repo checkout here, so a
    binary planted at the repo root or in a sibling module is still rejected when indexing one module --
    without it, narrowing the check to `root` would re-admit repo-supplied tools (CodeRabbit/Copilot #895).

    `processors` = how many processors scip-go, and the `go list` it starts, may use; the default leaves the
    choice to Go. `go list` runs one compiler per processor, so this limits the memory as well. The user's own
    `GOMAXPROCS` wins, and so does a `-p` in their `GOFLAGS`: Go takes the number of compilers from there.

    `workspace_args` = the arguments from `workspace_call`, in place of `--module-root=root`. scip-go still starts
    in `root`, where it reads the module's version from git.

    `--module-root=root -o <tmp>` keeps the output out of the indexed tree (scip-go writes no stray files,
    unlike scip-typescript); `-q` keeps stdout clean. scip-go's exit code is lenient (it emits a partial
    index even when some packages don't type-check), so success is gated on a non-empty index file
    existing -- whether that index actually analyzed our callables is decided downstream (git_sync falls
    back if SCIP covered nothing). GOTOOLCHAIN=auto lets a host Go older than scip-go's floor (>=1.26)
    provision the required toolchain. (We deliberately pass no --module-version/--repository-remote: those
    made scip-go emit an occurrence-less index here; it defaults version to the git short-sha, or "." with
    no git, which is fine for the containment join -- paths, not versions, drive it.)"""
    cmd = _tool_command()
    guard_root = containment_root if containment_root is not None else root
    if scip_runner.is_inside(cmd[0], guard_root):  # never run a scip-go that lives inside the (untrusted) tree
        raise ScipGoUnavailable(f"refusing to run scip-go from inside the indexed tree: {cmd[0]}")
    env = {**os.environ}
    env.setdefault("GOTOOLCHAIN", "auto")
    if processors:
        env.setdefault("GOMAXPROCS", str(processors))
    with tempfile.TemporaryDirectory() as tmp:
        out_path = os.path.join(tmp, "index.scip")
        argv = [*cmd, "index", "-q", "-o", out_path, *(workspace_args or [f"--module-root={root}"])]
        if patterns:  # explicit patterns must re-list the module's own packages (./...) alongside the deps
            argv += ["./...", *patterns]
            # The dep patterns only pay off against the VENDORED copies (their SCIP paths must be
            # `vendor/<import-path>/...` to join the fast pass's vendored nodes). Go uses the vendored
            # tree automatically only for a module whose go directive is >=1.14 and when -mod isn't
            # overridden; an older directive or a `GOFLAGS=-mod=mod` would load from the module CACHE
            # instead, whose `$GOPATH/pkg/mod/...` paths don't match and so resolve nothing (cubic #909).
            # Force vendor mode for this run -- we only get here when the graph HAS vendored code, so a
            # vendor/ dir is guaranteed. PRESERVE any other GOFLAGS the caller set (-tags/-gcflags/-modfile)
            # and override ONLY -mod: drop an existing -mod=... token and append -mod=vendor last (Copilot #909).
            goflags = [tok for tok in env.get("GOFLAGS", "").split() if not tok.startswith("-mod=")]
            env["GOFLAGS"] = " ".join([*goflags, "-mod=vendor"])
        return scip_runner.run_indexer(argv, cwd=root, out_path=out_path, timeout=_SCIP_TIMEOUT_SECONDS,
                                       tool="scip-go", unavailable=ScipGoUnavailable, env=env)
