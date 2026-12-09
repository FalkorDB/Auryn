"""Jedi-backed semantic oracle -- the default deep engine for Python.

Jedi is a pure-Python, pip-installable static-analysis library (the engine behind many
IDEs). It runs in-process, so unlike an out-of-process type checker it needs no second
runtime, no build step, and no vendored toolchain -- `uv sync` gets it. This oracle wraps
a Jedi `Project` + per-file `Script`s and answers the two queries resolution.py needs:
inferred types at a position, and the resolved dotted target of a call.

Jedi reads source from disk, so the caller materializes a working tree first (git_sync's
_jedi_sync_at) and hands this oracle that directory; module paths are repo-relative under it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from pathlib import Path

import jedi

from auryn.core.parallel import make_process_pool, resolve_workers
from auryn.ingestors.python.raw_model import RawFunction, RawModule

logger = logging.getLogger(__name__)


def _dotted_by_file(source_dir: str, modules: Sequence[RawModule]) -> dict[str, str]:
    """Absolute file path (the form Jedi reports as a definition's `module_path`) -> the
    dotted name the ast pass gave that file."""
    root = Path(source_dir).absolute()
    return {str(root / m.path): m.dotted for m in modules}


def _callee_name(full_name: str, module_name: str, module_path: str, dotted_by_file: dict[str, str]) -> str:
    """Jedi's dotted name for a callee, re-anchored at the name the ast pass gave the file
    defining it. Jedi names a module by its path under the *project* root (`src/pkg/db.py`
    -> 'src.pkg.db'); ids.dotted_module_path anchors it at its *import* root ('pkg.db'), and
    that is the name resolution's index is keyed by -- left as-is, a same-module or
    relative-import callee in a `src/` layout misses the index and degrades to an
    `extern://` placeholder. A callee defined outside the project keeps Jedi's name, and so
    does one Jedi names as an importer spelled it rather than under its module (it stopped at
    an import inside a project file) -- there is no module prefix to swap."""
    dotted = dotted_by_file.get(module_path)
    if dotted is None or not (full_name + ".").startswith(module_name + "."):
        return full_name
    return dotted + full_name[len(module_name):]


def _import_roots(source_dir: str, modules: Sequence[RawModule]) -> list[str]:
    """The folders the project's modules are imported from, other than the root itself -- for a
    folder of several repos, `pydantic/` (holding `pydantic/type_adapter.py`) next to `fastapi/`
    -- most modules first. Jedi only searches the project root and its environment's
    site-packages, so without these a call into a sibling repo (`from pydantic import TypeAdapter`
    in fastapi) binds only if that library happens to be installed where the ingest runs, and
    then to the installed copy (whose version may differ), never to the project's own source."""
    root = Path(source_dir).absolute()
    counts: dict[Path, int] = {}
    for m in modules:
        parts = [p for p in m.dotted.split(".") if p]
        rel = Path(m.path)
        rel = rel.parent if m.is_package else rel.with_suffix("")
        if not parts or list(rel.parts[-len(parts):]) != parts:
            continue
        base = root.joinpath(*rel.parts[: len(rel.parts) - len(parts)])
        if base != root:
            counts[base] = counts.get(base, 0) + 1
    return [str(d) for d in sorted(counts, key=lambda d: (-counts[d], str(d)))]


def _jedi_project(source_dir: str, roots: Sequence[str]) -> jedi.Project:
    """A Jedi project that searches the project's own import roots BEFORE the environment's
    site-packages, so a library that is both in the project and installed resolves to the
    project's source (and to the index's nodes)."""
    if not roots:
        return jedi.Project(path=source_dir)
    try:
        env_path = list(jedi.get_default_environment().get_sys_path())
    except Exception as e:  # noqa: BLE001 -- no usable environment: the roots alone still cover the project
        logger.debug("jedi environment sys.path unavailable (%s)", e)
        env_path = []
    return jedi.Project(path=source_dir, sys_path=[*roots, *(p for p in env_path if p not in roots)])


class JediOracle:
    """Implements resolution.SemanticOracle over a materialized source directory. `modules` are
    the parsed modules of the same ingest: callee names are re-anchored at the dotted names the
    ast pass gave them (see _callee_name). Without them every callee keeps Jedi's own name."""

    def __init__(self, source_dir: str, modules: Sequence[RawModule] = ()):
        self._root = Path(source_dir)
        self._project = _jedi_project(str(self._root), _import_roots(source_dir, modules))
        self._scripts: dict[str, jedi.Script] = {}
        self._dotted_by_file = _dotted_by_file(source_dir, modules)

    def _script(self, module_path: str) -> jedi.Script:
        script = self._scripts.get(module_path)
        if script is None:
            script = jedi.Script(path=str(self._root / module_path), project=self._project)
            self._scripts[module_path] = script
        return script

    def infer_type(self, module_path: str, line: int, col: int) -> str | None:
        """The inferred type name at (line, col), e.g. 'str' / 'list' / 'Widget'. Jedi
        returns nothing for an un-inferrable name (unannotated param with no usable info),
        which becomes an honest `unresolved` in the graph."""
        if not line:
            return None
        try:
            for d in self._script(module_path).infer(line, col):
                if d.name:
                    return d.name
        except Exception as e:  # jedi can raise on odd positions; degrade to unresolved
            logger.debug("jedi.infer failed at %s:%d:%d (%s)", module_path, line, col, e)
        return None

    def resolve_call(self, module_path: str, line: int, col: int) -> str | None:
        """The callee's dotted full name at (line, col) via goto, following imports --
        reaches receiver-typed calls (`conn.execute` -> 'app.db.Connection.execute') as
        well as bare names. Returns None when Jedi can't bind it (dynamic dispatch)."""
        if not line:
            return None
        try:
            hit = _goto_callee(self._script(module_path), line, col)
            if hit:
                return _callee_name(hit[0], hit[1], hit[2], self._dotted_by_file)
        except Exception as e:
            logger.debug("jedi.goto failed at %s:%d:%d (%s)", module_path, line, col, e)
        return None


# -- parallel precompute -----------------------------------------------------------
#
# Jedi inference at every position is the ingestor's dominant cost (~130x the ast engine).
# It parallelizes cleanly: each file's queries are independent, so we fan the per-file Jedi
# work out across a process pool, then hand resolution.py a pure dict-lookup oracle. This is
# the same shape as the C# ingestor's ProcessPoolExecutor per-file parsing.


class PrecomputedOracle:
    """resolution.SemanticOracle backed by maps filled up front (in parallel), so
    resolution itself does no Jedi work -- just O(1) lookups keyed by (path, line, col)."""

    def __init__(self, types: dict[tuple[str, int, int], str], calls: dict[tuple[str, int, int], str]):
        self._types = types
        self._calls = calls

    def infer_type(self, module_path: str, line: int, col: int) -> str | None:
        return self._types.get((module_path, line, col))

    def resolve_call(self, module_path: str, line: int, col: int) -> str | None:
        return self._calls.get((module_path, line, col))


def _collect_queries(module: RawModule) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """The exact positions resolution.py will query the oracle at for this module -- must
    mirror resolution's oracle calls: infer_type at each *unannotated* attribute/param name,
    resolve_call at each call. (Querying a superset of attributes is harmless -- dedup on the
    resolution side just reads back the ones it needs.)"""
    type_positions: list[tuple[int, int]] = []
    call_positions: list[tuple[int, int]] = []

    def do_func(fn: RawFunction) -> None:
        for p in fn.params:
            if p.annotation is None:
                type_positions.append((p.name_line, p.name_col))
        for c in fn.calls:
            call_positions.append((c.line, c.col))
        for nested in fn.nested:  # nested defs are their own nodes -- query Jedi at their positions too
            do_func(nested)

    def do_class(cls) -> None:
        for a in cls.class_attrs:
            if a.annotation is None:
                type_positions.append((a.name_line, a.name_col))
        for method in cls.methods:
            for a in method.self_attrs:
                if a.annotation is None:
                    type_positions.append((a.name_line, a.name_col))
            do_func(method)
        for nested in cls.nested:
            do_class(nested)

    for fn in module.functions:
        do_func(fn)
    for cls in module.classes:
        do_class(cls)
    for c in module.calls:  # module-scope (top-level) calls -- resolved like a function body (#785)
        call_positions.append((c.line, c.col))
    return type_positions, call_positions


def _goto_callee(script: "jedi.Script", line: int, col: int) -> tuple[str, str, str] | None:
    """(full_name, module_name, module_path) of the callable a call at (line, col) binds to.
    goto stops at a module-level alias (`execute = utils.execute`), which is no callable node,
    so for an assignment we follow the value with infer to the function/class it names."""
    for d in script.goto(line, col, follow_imports=True):
        if not d.full_name:
            continue
        if d.type == "statement":
            for v in script.infer(line, col):
                if v.type in ("function", "class") and v.full_name:
                    return (v.full_name, v.module_name, str(v.module_path))
        return (d.full_name, d.module_name, str(d.module_path))
    return None


def _infer_one(script: "jedi.Script", type_positions, call_positions):
    types: dict[tuple[int, int], str] = {}
    for line, col in type_positions:
        if not line:
            continue
        try:
            for d in script.infer(line, col):
                if d.name:
                    types[(line, col)] = d.name
                    break
        except Exception:
            pass
    calls: dict[tuple[int, int], tuple[str, str, str]] = {}
    for line, col in call_positions:
        if not line:
            continue
        try:
            hit = _goto_callee(script, line, col)
            if hit:
                calls[(line, col)] = hit
        except Exception:
            pass
    return types, calls


def _infer_worker(payload):
    """Runs in a pool worker: answer the queries for a *batch* of files against ONE Jedi
    project, so its in-memory cross-module analysis is reused across the batch (files in a
    batch are same-package neighbours). Takes/returns only picklable primitives."""
    source_dir, batch, roots = payload
    project = _jedi_project(source_dir, roots)
    out = []
    for module_path, type_positions, call_positions in batch:
        script = jedi.Script(path=str(Path(source_dir) / module_path), project=project)
        types, calls = _infer_one(script, type_positions, call_positions)
        out.append((module_path, types, calls))
    return out


# Small contiguous batches: big enough that a worker's Jedi project caches shared imports
# across a handful of same-package files, small enough that there are many more tasks than
# workers so the pool load-balances dynamically (a few files carry very heavy inference, and
# a few huge static chunks would let one straggler gate the whole wall-time).
_BATCH_SIZE = 8


def _batches(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


_STALL_SECONDS = 900.0  # no batch finished for this long -> the pool is wedged, not slow


def _stall_seconds() -> float:
    try:
        return float(os.environ.get("AURYN_POOL_STALL_SECONDS", "")) or _STALL_SECONDS
    except ValueError:
        return _STALL_SECONDS


def _run_pool(source_dir: str, payloads: list, workers: int) -> list:
    """Run the batches on a process pool, in input order. If no batch finishes for
    `_stall_seconds()` (workers that never started or wedged: the pass used to sit at 0% CPU
    forever), abandon the pool and run the batches inline -- slower, but it finishes."""
    stall = _stall_seconds()
    # Preload this module (it imports jedi) into the forkserver control process so workers
    # inherit the heavy import via COW instead of re-importing it each -- see core.parallel.
    pool = make_process_pool(workers, preload=[__name__])
    try:
        futures = [pool.submit(_infer_worker, p) for p in payloads]
        pending = set(futures)
        while pending:
            done, pending = wait(pending, timeout=stall, return_when=FIRST_COMPLETED)
            if not done:
                logger.warning("Jedi worker pool made no progress for %.0fs; finishing the deep pass "
                               "inline on one worker instead", stall)
                _abandon(pool)
                return _infer_worker((source_dir, [f for _, batch, _ in payloads for f in batch],
                                      payloads[0][2]))
        return [r for f in futures for r in f.result()]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _abandon(pool) -> None:
    """Stop a wedged pool without waiting on it: cancel queued work, kill its workers."""
    pool.shutdown(wait=False, cancel_futures=True)
    for proc in list((getattr(pool, "_processes", None) or {}).values()):
        try:
            proc.kill()
        except Exception:
            pass


def build_precomputed_oracle(source_dir: str, modules: list[RawModule], workers: int | None = None) -> PrecomputedOracle:
    """Fan per-file Jedi inference across a process pool, then return a lookup-only oracle.
    `workers=1` (or a single file) runs inline, skipping pool overhead."""
    workers = resolve_workers(workers)
    per_file = [(m.path, *_collect_queries(m)) for m in modules]
    roots = _import_roots(source_dir, modules)

    results: list = []
    if workers <= 1 or len(per_file) <= 1:
        results = _infer_worker((source_dir, per_file, roots))
    else:
        payloads = [(source_dir, batch, roots) for batch in _batches(per_file, _BATCH_SIZE)]
        results = _run_pool(source_dir, payloads, workers)

    types: dict[tuple[str, int, int], str] = {}
    calls: dict[tuple[str, int, int], str] = {}
    # Callees are re-anchored here, in the parent: a worker returns each as Jedi named it plus
    # the file defining it, so the project-wide file map never rides along with every batch.
    dotted_by_file = _dotted_by_file(source_dir, modules)
    for module_path, file_types, file_calls in results:
        for (line, col), value in file_types.items():
            types[(module_path, line, col)] = value
        for (line, col), callee in file_calls.items():
            calls[(module_path, line, col)] = _callee_name(*callee, dotted_by_file)
    return PrecomputedOracle(types, calls)
