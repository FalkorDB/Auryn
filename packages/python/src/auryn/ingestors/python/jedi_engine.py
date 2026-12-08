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
import re
from collections.abc import Callable, Sequence
from pathlib import Path

import jedi
import parso.cache

from auryn.core.parallel import make_process_pool, resolve_workers
from auryn.ingestors.python.raw_model import RawFunction, RawModule

logger = logging.getLogger(__name__)


def _tolerate_torn_parso_cache() -> None:
    """Make an unreadable parso cache file a cache miss, as a missing one already is.

    parso writes its on-disk pickle cache in place (open 'wb', then dump), and every Jedi process
    on the machine shares it -- our pool workers, and an editor's language server. A process can
    so read a file another is still writing, typically a typeshed stub (builtins.pyi, functools.pyi)
    on a cold cache. parso lets that EOFError / UnpicklingError escape, Jedi passes it up, and the
    call being resolved silently lost its edge: which edges went missing depended on timing. On a
    miss parso parses the source again, so the answer no longer depends on the cache.
    Installed on import, so the forkserver and every worker started from it carry it. The function
    is private to parso: a release without it skips the patch (a torn file then fails as before)
    rather than breaking the import of this module."""
    load = getattr(parso.cache, "_load_from_file_system", None)
    if load is None:
        logger.debug("parso.cache._load_from_file_system is gone; torn cache files aren't tolerated")
        return
    if getattr(load, "_auryn_tolerant", False):
        return

    def load_or_miss(hashed_grammar, path, p_time, cache_path=None):
        try:
            return load(hashed_grammar, path, p_time, cache_path=cache_path)
        except Exception as exc:  # a torn or foreign file: any failure to read a cache is a miss
            logger.debug("unreadable parso cache file for %s (%r); parsing the source", path, exc)
            return None

    load_or_miss._auryn_tolerant = True
    parso.cache._load_from_file_system = load_or_miss


_tolerate_torn_parso_cache()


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


class JediOracle:
    """Implements resolution.SemanticOracle over a materialized source directory. `modules` are
    the parsed modules of the same ingest: callee names are re-anchored at the dotted names the
    ast pass gave them (see _callee_name). Without them every callee keeps Jedi's own name."""

    def __init__(self, source_dir: str, modules: Sequence[RawModule] = ()):
        self._root = Path(source_dir)
        self._project = jedi.Project(path=str(self._root))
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
            hit = _goto_callee(self._script(module_path), line, col, self._project, self._script)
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


def _goto_callee(script: "jedi.Script", line: int, col: int, project: "jedi.Project",
                 script_for: Callable[[str], "jedi.Script"]) -> tuple[str, str, str] | None:
    """(full_name, module_name, module_path) of the callable a call at (line, col) binds to.
    goto stops at a module-level alias (`execute = utils.execute`), which is no callable node,
    so for such an alias we bind where calling its right-hand side directly would. `script_for`
    gives the (cached) Script of the alias's file."""
    first = None
    for _ in range(_ALIAS_HOPS + 1):  # the call site's own goto, then one per alias followed
        named = [d for d in script.goto(line, col, follow_imports=True) if d.full_name]
        if not named:
            # nothing at the call site, or an alias whose right-hand side leads nowhere: never
            # answer with the alias statement, whose name may be a project def it rebinds
            return None
        target = named[0]
        if first is None:
            first = target
        elif target.type == "property":
            # `_ = factory.primary`: the call runs what the getter returned, not the getter. Bind
            # nothing: the alias's own name may also be a project def it rebinds (`f = x.prop`).
            return None
        several = len({(str(d.module_path), d.line) for d in named}) > 1
        if several and target is not first:
            # an alias's right-hand side names several definitions (its module imported two ways
            # in try/except): picking one would be a guess, even when they infer to one value
            return None
        if several and any(_project_module_alias_rhs(d, script, line, col, project) is not None
                           for d in named):
            # the name is (re)bound by a project alias on some path (`def f` then `f = a.x` on
            # one branch): goto lists the def and the assignments in no fixed order, and
            # answering with any one of them would be a guess
            return None
        rhs = _project_module_alias_rhs(target, script, line, col, project)
        if rhs is _UNCERTAIN:
            # an alias with no single value (assigned on several branches, or to something Jedi
            # can't infer): goto's answer would be the alias's own name, maybe a def it rebinds
            return None
        if rhs is None:
            return (target.full_name, target.module_name, str(target.module_path))
        path, line, col = rhs
        script = script_for(path)
    # out of hops on a longer chain (or a cycle): bind nothing rather than the alias statement,
    # whose name may be a project def it rebinds (`def f5(): ...` then `f5 = a4.f4`)
    return None


_ALIAS_HOPS = 4  # `a = b.f` re-exported again as `c = a.f`: follow a short chain, never a cycle
_PLAIN_ALIAS = re.compile(r"\s*[A-Za-z_]\w*\s*=\s*(?P<rhs>[A-Za-z_][\w.]*)\s*(#.*)?")


_UNCERTAIN = object()  # an alias statement in a project module with no single value to follow


def _project_module_alias_rhs(d, script, line: int, col: int, project) -> tuple[str, int, int] | object | None:
    """(path, line, col) of the last name on the right of `name = some.dotted.name` (or a plain
    `name = other`, the same re-export of a function defined in or imported into that module) when
    `d` is such a statement at module scope in a project file and has one value; _UNCERTAIN when
    it is such a statement without one value (a branch-dependent alias); else None. An assignment
    inside a function or a `self.x` callback is no such statement, and the stdlib's own aliases
    (`Lock = _allocate_lock`) lie outside the project root, so they keep goto's answer. The path is Jedi's own (unresolved):
    under a symlinked root (macOS temp dirs) a resolved path would fall outside the project."""
    if d.type != "statement" or d.parent().type != "module" or not d.module_path:
        return None
    path, root = Path(d.module_path).resolve(), Path(project.path).resolve()
    if not path.is_relative_to(root) or "site-packages" in path.relative_to(root).parts:
        return None
    m = _PLAIN_ALIAS.fullmatch(d.get_line_code().rstrip("\n"))
    # (line, col) in `script` is the reference whose goto gave `d`, so this infers every value
    # the alias's name can hold. Inferring at d's own right-hand side would see one value per
    # branch and follow `if win: f = a.x else: f = a.y` as if it were certain.
    if not m:
        return None
    if len(script.infer(line, col)) != 1:
        return _UNCERTAIN
    return str(d.module_path), d.line, m.start("rhs") + m.group("rhs").rfind(".") + 1


def _infer_one(script: "jedi.Script", type_positions, call_positions, project: "jedi.Project",
                script_for: Callable[[str], "jedi.Script"]):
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
            hit = _goto_callee(script, line, col, project, script_for)
            if hit:
                calls[(line, col)] = hit
        except Exception:
            pass
    return types, calls


def _infer_worker(payload):
    """Runs in a pool worker: answer the queries for a *batch* of files against ONE Jedi
    project, so its in-memory cross-module analysis is reused across the batch (files in a
    batch are same-package neighbours). Takes/returns only picklable primitives."""
    source_dir, batch = payload
    project = jedi.Project(path=source_dir)
    scripts: dict[str, jedi.Script] = {}  # alias files, shared across the batch

    def script_for(path: str) -> jedi.Script:
        if path not in scripts:
            scripts[path] = jedi.Script(path=path, project=project)
        return scripts[path]

    out = []
    for module_path, type_positions, call_positions in batch:
        script = jedi.Script(path=str(Path(source_dir) / module_path), project=project)
        types, calls = _infer_one(script, type_positions, call_positions, project, script_for)
        out.append((module_path, types, calls))
    return out


# Small contiguous batches: big enough that a worker's Jedi project caches shared imports
# across a handful of same-package files, small enough that there are many more tasks than
# workers so the pool load-balances dynamically (a few files carry very heavy inference, and
# a few huge static chunks would let one straggler gate the whole wall-time).
_BATCH_SIZE = 8


def _batches(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def build_precomputed_oracle(source_dir: str, modules: list[RawModule], workers: int | None = None) -> PrecomputedOracle:
    """Fan per-file Jedi inference across a process pool, then return a lookup-only oracle.
    `workers=1` (or a single file) runs inline, skipping pool overhead."""
    workers = resolve_workers(workers)
    per_file = [(m.path, *_collect_queries(m)) for m in modules]

    results: list = []
    if workers <= 1 or len(per_file) <= 1:
        results = _infer_worker((source_dir, per_file))
    else:
        payloads = [(source_dir, batch) for batch in _batches(per_file, _BATCH_SIZE)]
        # Preload this module (it imports jedi) into the forkserver control process so workers
        # inherit the heavy import via COW instead of re-importing it each -- see core.parallel.
        with make_process_pool(workers, preload=[__name__]) as pool:
            for batch_result in pool.map(_infer_worker, payloads):
                results.extend(batch_result)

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
