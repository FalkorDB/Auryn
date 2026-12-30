"""Phase 1 of the `ast` fallback engine: parse one .py file into the raw model.

Pure syntax, stdlib `ast` only -- no type inference, no cross-file work (that's
resolution.py). A file that doesn't parse (syntax error) yields an empty module rather
than aborting the ingest, mirroring the endpoint's "one bad subgraph never aborts the
source" contract.
"""

from __future__ import annotations

import ast
import contextlib
import logging
import os
import re
import signal
import threading
from collections.abc import Iterator
from itertools import accumulate
from typing import NamedTuple

from auryn.core.docstrings import leading_comment_from_source
from auryn.ingestors.python import ids
from auryn.ingestors.python.raw_model import (
    RawAttribute,
    RawCall,
    RawClass,
    RawFunction,
    RawImport,
    RawModule,
    RawParameter,
)

logger = logging.getLogger(__name__)


def _max_parse_seconds() -> int:
    """Per-file parse budget (SIGALRM, Unix only). A pathological file -- typically a huge
    generated module -- is skipped instead of stalling the whole ingest. Read from the env each
    call so it's overridable per run; 0/negative disables the cap. Mirrors the PL/SQL ingestor's
    --max-parse-seconds guard (see plsql/file_ingestor.parse_plsql_file)."""
    try:
        return int(os.environ.get("AURYN_PY_MAX_PARSE_SECONDS", "30"))
    except ValueError:
        return 30


class _ParseTimeout(BaseException):
    """Raised from the per-file SIGALRM handler. A BaseException (not Exception) so the
    per-node parse work's own error handling can't accidentally swallow it."""


@contextlib.contextmanager
def _parse_deadline(max_seconds: int):
    """Bound the wrapped parse to `max_seconds` via SIGALRM, restoring any prior handler after.
    A no-op where the cap is disabled, SIGALRM is unavailable (Windows), or we're off the main
    thread -- signal.signal() only works on the main thread, and the deep=background path parses
    in a worker thread. So behaviour is unchanged except a would-be-hanging file on the main
    thread (the fast serial path, and future pool workers' own main thread) is interrupted."""
    if (
        max_seconds <= 0
        or not hasattr(signal, "SIGALRM")
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    def _on_timeout(signum, frame):
        raise _ParseTimeout

    previous = signal.signal(signal.SIGALRM, _on_timeout)
    signal.alarm(int(max_seconds))
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


_LINE_END = re.compile(rb"\r\n?|\n")
_TRAILING_BYTES = bytes(range(0x80, 0xC0))  # the bytes of a UTF-8 character after its first
_BLOCK = 1024  # bytes of a file whose trailing bytes are counted together


def _split_source_lines(data: bytes) -> tuple[list[int], list[str]]:
    """Return `(starts, lines)` split only on `\\r\\n`, `\\r`, and `\\n` (matching `ast`).

    Computed once per file so source extraction and leading-comment lookup are O(1) and stay
    aligned with `ast` line numbers even when `str.splitlines()` would split on `\\x0c`, U+2028,
    or other Unicode line separators."""
    starts = [0]
    lines: list[str] = []
    pos = 0
    for m in _LINE_END.finditer(data):
        lines.append(data[pos:m.start()].decode("utf-8", "replace"))
        pos = m.end()
        starts.append(pos)
    if pos < len(data):
        lines.append(data[pos:].decode("utf-8", "replace"))
    return starts, lines


_MAX_SITE_CODE = 200  # chars of a module-scope call's source line kept for its CALLS edge


def _count_trailing(data: bytes) -> int:
    return len(data) - len(data.translate(None, _TRAILING_BYTES))


class _Source:
    """A file's text prepared once for cheap, repeated source extraction.

    `ast.get_source_segment` and `leading_comment_from_source` each re-split the whole file on
    every call -- O(file) per declaration, i.e. O(n^2) over a module (373s on a 162k-line generated
    file; see the parse-hang fix). This precomputes line byte-offsets and the split line list once,
    turning both into O(1)-setup lookups. `segment` mirrors ast.get_source_segment's byte-offset
    semantics (CPython col_offset is a UTF-8 byte offset)."""

    __slots__ = ("text", "_data", "_starts", "_lines", "_trailing")

    def __init__(self, text: str) -> None:
        self.text = text
        self._data = text.encode("utf-8")
        self._starts, self._lines = _split_source_lines(self._data)
        self._trailing: list[int] | None = None  # see _trailing_before

    def segment(self, node: ast.AST) -> str:
        end_lineno = getattr(node, "end_lineno", None)
        end_col = getattr(node, "end_col_offset", None)
        if end_lineno is None or end_col is None:
            return ""
        start = self._starts[node.lineno - 1] + node.col_offset
        end = self._starts[end_lineno - 1] + end_col
        return self._data[start:end].decode("utf-8", "replace")

    def leading_comment(self, top_line: int) -> str:
        return leading_comment_from_source(self.text, top_line, lines=self._lines)

    def character_column(self, line: int, col: int) -> int:
        """The column of the character that `col`, counted in UTF-8 bytes as `ast` does, falls in."""
        start = self._starts[line - 1]
        return col - (self._trailing_before(start + col + 1) - self._trailing_before(start))

    def _trailing_before(self, offset: int) -> int:
        """How many of the file's first `offset` bytes are trailing ones. The counts are kept per block,
        as one line can hold many names (don't count it for each) or megabytes (don't keep every byte)."""
        if self._trailing is None:
            blocks = (self._data[i:i + _BLOCK] for i in range(0, len(self._data), _BLOCK))
            self._trailing = [0, *accumulate(map(_count_trailing, blocks))]
        block, rest = divmod(offset, _BLOCK)
        return self._trailing[block] + _count_trailing(self._data[offset - rest:offset])


def parse_module(source: bytes | str, path: str, package_dirs: frozenset[str] | None = None) -> RawModule:
    dotted = ids.dotted_module_path(path, package_dirs)
    module = RawModule(path=path, dotted=dotted, is_package=ids.is_package_init(path))
    text = source.decode("utf-8", "replace") if isinstance(source, bytes) else source
    if text.startswith("\ufeff"):
        # Python accepts a leading UTF-8 BOM, but ast.parse() on a str rejects it with
        # "invalid non-printable character U+FEFF", which would skip the whole file. Drop the
        # single leading BOM so BOM-prefixed source is parsed. _Source sees the same stripped
        # text below, so byte offsets/segments stay consistent.
        text = text[1:]
    try:
        with _parse_deadline(_max_parse_seconds()):
            tree = ast.parse(text, filename=path)
            src = _Source(text)
            http_imports = _http_import_names(tree)  # local names for requests/httpx; empty -> no HTTP calls
            for node in tree.body:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    module.imports.extend(_imports(node, dotted, module.is_package))
            for node in _scope_defs(tree.body):
                if isinstance(node, ast.ClassDef):
                    module.classes.append(_class(node, src, http_imports))
                else:
                    module.functions.append(_function(node, src, http_imports=http_imports))
            module.calls = _module_calls(tree, http_imports)
            _mark_memoized(module, _cache_fills(tree), _import_aliases(tree))
            names, rebound = _bound_names(tree.body, module_scope=True)
            module.local_names, module.value_rebound = sorted(names), sorted(rebound)
            for call in module.calls:  # module-scope callers store no source: keep each call's line
                if 0 < call.line <= len(src._lines):
                    call.code = src._lines[call.line - 1].strip()[:_MAX_SITE_CODE]
            module.toplevel_source = _toplevel_source(tree.body, src._lines)
            if module.is_package:
                module.reexports = _reexports(tree, dotted)
            if not text.isascii():
                _count_columns_in_characters(module, src)
        return module
    except SyntaxError as e:
        # Broken (mid-edit) code: flag it so the resync can preserve the file's last-good
        # subgraph instead of wiping it to this empty module. See core/incremental_scoped.
        logger.warning("Skipping %s: could not parse (%s)", path, e)
        module.parse_ok = False
        return module
    except _ParseTimeout:
        # Pathological (usually generated) file: skip rather than stall the whole ingest.
        # Return a fresh empty module marked broken -- same contract as a syntax error, so the
        # resync preserves the file's last-good subgraph instead of half-parsed noise.
        lines = text.count("\n") + 1
        logger.warning(
            "Skipping %s: parse exceeded %ss (%d lines) -- likely generated; marked broken",
            path, _max_parse_seconds(), lines,
        )
        broken = RawModule(path=path, dotted=dotted, is_package=module.is_package)
        broken.parse_ok = False
        return broken


_MAX_TOPLEVEL_SOURCE = 64 * 1024  # chars of a module's top-level code kept (a generated data table stops here)
_TOPLEVEL_SKIP = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _toplevel_source(body: list[ast.stmt], lines: list[str]) -> str | None:
    """The source lines of a module's top-level statements other than its imports, defs, classes and
    docstring: what it runs at import and no Function/Method/Class `source` holds (a settings dict, an
    `app = Celery()`, a `send = app.task(fn)`). Each statement's lines verbatim (a line that looks like a
    comment may be inside a string), in source order, cut at a statement once over _MAX_TOPLEVEL_SOURCE.
    None when there are none."""
    out: list[str] = []
    size = last = 0  # `last`: the last line taken (statements may share a line: `a = 1; b = {`)
    for i, stmt in enumerate(body):
        if isinstance(stmt, _TOPLEVEL_SKIP):
            continue
        if i == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                and isinstance(stmt.value.value, str):
            continue  # the module docstring
        end = getattr(stmt, "end_lineno", None) or stmt.lineno
        chunk = lines[max(stmt.lineno, last + 1) - 1:end]
        last = max(last, end)
        size += sum(len(ln) + 1 for ln in chunk)
        if size > _MAX_TOPLEVEL_SOURCE:
            break
        out.extend(chunk)
    return "\n".join(out) or None


def parse_blob(args: tuple[str, bytes, frozenset[str] | None]) -> RawModule:
    """ProcessPoolExecutor worker: parse one ``(path, source_bytes, package_dirs)`` tuple. A
    module-level function (so it's picklable for the pool) living in this light module (so a
    spawned worker imports cheaply -- not the heavy git_sync). It runs in the worker's own main
    thread, so ``parse_module``'s per-file SIGALRM timeout still applies (the guard only no-ops
    off the main thread). Mirrors the C# ingestor's ``_parse_blob`` worker."""
    path, data, package_dirs = args
    return parse_module(data, path, package_dirs)


# -- imports -----------------------------------------------------------------------


def _imports(node: ast.Import | ast.ImportFrom, current_dotted: str, is_package: bool) -> list[RawImport]:
    out: list[RawImport] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            out.append(RawImport(local=local, target=alias.name, is_module=True, aliased=bool(alias.asname)))
        return out

    base = _resolve_from_base(node, current_dotted, is_package)
    for alias in node.names:
        if alias.name == "*":
            continue
        target = f"{base}.{alias.name}" if base else alias.name
        out.append(RawImport(local=alias.asname or alias.name, target=target, is_module=False))
    return out


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _dynamic_import_entries(value: ast.expr, package: str) -> list[RawImport]:
    """`{'Name': (<anything>, '.sub.mod'), ...}` -- the lazy-import table some packages (pydantic)
    resolve in `__getattr__`. Read as a literal only; nothing is imported or evaluated. A relative
    module ('.x', '..x') is resolved against `package`; '__module__' (the entry IS a submodule) and
    any non-literal entry are skipped."""
    out: list[RawImport] = []
    if not isinstance(value, ast.Dict):
        return out
    for key, val in zip(value.keys, value.values):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            continue
        if not (isinstance(val, ast.Tuple) and len(val.elts) == 2):
            continue
        mod = val.elts[1]
        if not (isinstance(mod, ast.Constant) and isinstance(mod.value, str)) or mod.value == "__module__":
            continue
        name = mod.value
        # The tuple's FIRST item names the package a relative module resolves against: a literal
        # string (pydantic 2.11's `('pydantic_core', '.')`) overrides the declaring package, so the
        # entry links to `pydantic_core.ValidationError`, not a discarded self-ref. The recognized
        # `__spec__.parent` form and any other non-literal fall back to the declaring package.
        pkg_node = val.elts[0]
        base_pkg = pkg_node.value if isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) else package
        if name.startswith("."):
            level = len(name) - len(name.lstrip("."))
            base = base_pkg
            for _ in range(level - 1):
                base = base.rsplit(".", 1)[0] if "." in base else ""
            rest = name[level:]
            module_path = f"{base}.{rest}" if base and rest else (base or rest)
        else:
            module_path = name
        if module_path:
            out.append(RawImport(local=key.value, target=f"{module_path}.{key.value}", is_module=False))
    return out


def _reexports(tree: ast.Module, package: str) -> list[RawImport]:
    """A package `__init__`'s re-exported names (see RawModule.reexports): top-level and
    `if TYPE_CHECKING:` `from ... import` names, plus a literal `_dynamic_imports` table.
    Three runtime precedences, highest last (add_reexports keeps a name's LAST entry): a
    TYPE_CHECKING-only import stands only for a name with NO runtime binding; a lazy
    `_dynamic_imports`/`__getattr__` entry is reached only when normal lookup misses, so an EAGER
    `from ... import Foo` (incl. the `else:` of a TYPE_CHECKING guard, which runs at runtime) wins
    over both."""
    eager: list[RawImport] = []
    lazy: list[RawImport] = []
    typing_only: list[RawImport] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            eager.extend(_imports(node, package, True))
        elif isinstance(node, ast.If) and _is_type_checking(node.test):
            for sub in node.body:  # the `if TYPE_CHECKING:` branch is typing-only
                if isinstance(sub, ast.ImportFrom):
                    typing_only.extend(_imports(sub, package, True))
            for sub in node.orelse:  # its `else:` runs at runtime -- an eager binding
                if isinstance(sub, ast.ImportFrom):
                    eager.extend(_imports(sub, package, True))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "_dynamic_imports" for t in targets) and node.value is not None:
                lazy.extend(_dynamic_import_entries(node.value, package))
    eager_names = {ri.local for ri in eager}
    runtime_names = eager_names | {ri.local for ri in lazy}
    # Order low->high precedence so the winning binding is each name's last entry: typing-only
    # (unbound names) < lazy `__getattr__` entries (no eager binder) < eager imports.
    return ([ri for ri in typing_only if ri.local not in runtime_names]
            + [ri for ri in lazy if ri.local not in eager_names]
            + eager)


def _resolve_from_base(node: ast.ImportFrom, current_dotted: str, is_package: bool) -> str:
    """Absolute dotted prefix a `from ... import` names hang off, resolving relative
    (`level > 0`) imports against the current module's package."""
    if not node.level:
        return node.module or ""
    # The current module's package: for a regular module a.b.c it's a.b; for a package's
    # own __init__ (dotted already == the package) it's the package itself.
    package = current_dotted if is_package else current_dotted.rsplit(".", 1)[0] if "." in current_dotted else ""
    # level 1 = current package, each extra level strips one more trailing segment.
    for _ in range(node.level - 1):
        package = package.rsplit(".", 1)[0] if "." in package else ""
    if node.module:
        return f"{package}.{node.module}" if package else node.module
    return package


# -- classes & functions -----------------------------------------------------------


def _count_columns_in_characters(module: RawModule, src: _Source) -> None:
    """Make every name's column the one Jedi counts, characters, instead of `ast`'s UTF-8 bytes: past an
    `é` earlier on the line the two differ, and Jedi would be asked about another name or none (#1201).
    Done here, on the parsed file, so that the queries the deep pass precomputes and the lookups
    resolution makes of their answers are keyed by the same position. That is a character of the name,
    not always its first: an attribute's column is its end less its length, and `é` is two bytes."""
    def names(found: list[RawParameter] | list[RawAttribute]) -> None:
        for name in found:
            name.name_col = src.character_column(name.name_line, name.name_col)

    def calls(found: list[RawCall]) -> None:
        for call in found:
            call.col = src.character_column(call.line, call.col)

    def functions(found: list[RawFunction]) -> None:
        for fn in found:
            names(fn.params)
            names(fn.self_attrs)
            calls(fn.calls)
            functions(fn.nested)

    def classes(found: list[RawClass]) -> None:
        for cls in found:
            names(cls.class_attrs)
            functions(cls.methods)
            classes(cls.nested)

    calls(module.calls)
    functions(module.functions)
    classes(module.classes)


def _decl_top_line(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """The declaration's first source line -- above any decorators, since a leading comment
    sits above the whole `@decorator`/`def` block, not between the decorators and the def."""
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


_Def = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef


def _scope_defs(body: list[ast.stmt]) -> Iterator[_Def]:
    """The classes and functions a module or class body defines, in source order: its direct
    children and those inside its `if`/`elif`/`else`, `try`/`except`/`else`/`finally`, `with` and
    `match` blocks (`if not settings.TEST_SERVER_MODE: def test_x(): ...` defines a module-level
    `test_x`). A def's own body is never entered -- its defs are nested ones (_nested_functions).
    The typing-only branch of `if TYPE_CHECKING:` defines nothing at runtime and is skipped; its
    `else:` is not. A name defined on two branches yields both defs, as two top-level defs do."""
    for stmt in body:
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt
        elif isinstance(stmt, ast.If):
            if not _is_type_checking(stmt.test):
                yield from _scope_defs(stmt.body)
            yield from _scope_defs(stmt.orelse)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            yield from _scope_defs(stmt.body)
            for handler in stmt.handlers:
                yield from _scope_defs(handler.body)
            yield from _scope_defs(stmt.orelse)
            yield from _scope_defs(stmt.finalbody)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _scope_defs(stmt.body)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _scope_defs(case.body)


def _class(node: ast.ClassDef, src: _Source, http_imports: frozenset[str] = frozenset()) -> RawClass:
    cls = RawClass(
        name=node.name,
        bases=[ast.unparse(b) for b in node.bases],
        decorators=[ast.unparse(d) for d in node.decorator_list],
        line_start=node.lineno,
        line_end=node.end_lineno or node.lineno,
        source=src.segment(node),
        doc=src.leading_comment(_decl_top_line(node)),
    )
    for stmt in _scope_defs(node.body):
        if isinstance(stmt, ast.ClassDef):
            cls.nested.append(_class(stmt, src, http_imports))
        else:
            cls.methods.append(_function(stmt, src, in_class=True, http_imports=http_imports))
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            cls.class_attrs.append(
                RawAttribute(stmt.target.id, ast.unparse(stmt.annotation), "class_body", True,
                             name_line=stmt.target.lineno, name_col=stmt.target.col_offset, bound=stmt.value is not None)
            )
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    cls.class_attrs.append(
                        RawAttribute(tgt.id, None, "class_body", True, name_line=tgt.lineno, name_col=tgt.col_offset)
                    )
    return cls


class _Names(NamedTuple):
    """What the function bodies around a name bind themselves: there it isn't the module's."""

    variables: frozenset[str] = frozenset()  # to a value: a parameter, an assignment, a loop target
    defs: frozenset[str] = frozenset()  # by a def, a class or an import


def _function(node: ast.FunctionDef | ast.AsyncFunctionDef, src: _Source, *, in_class: bool = False,
              http_imports: frozenset[str] = frozenset(), outer: _Names = _Names()) -> RawFunction:
    calls, names = _calls(node, http_imports, outer)
    fn = RawFunction(
        name=node.name,
        params=_params(node.args),
        returns=ast.unparse(node.returns) if node.returns else None,
        decorators=[ast.unparse(d) for d in node.decorator_list],
        is_async=isinstance(node, ast.AsyncFunctionDef),
        is_generator=_is_generator(node),
        line_start=node.lineno,
        line_end=node.end_lineno or node.lineno,
        calls=calls,
        local_names=_local_names(node.body),
        source=src.segment(node),
        doc=src.leading_comment(_decl_top_line(node)),
        nested=_nested_functions(node.body, src, http_imports, names),
    )
    if in_class and fn.params:
        fn.self_attrs = _self_attrs(node, self_name=fn.params[0].name)
    return fn


_CACHE_NAME = re.compile(r"cache|memo", re.IGNORECASE)


def _cache_fills(tree: ast.Module) -> set[str]:
    """The names of the functions whose results the module keeps in a cache of its own: called in
    what is stored under a key of a container named like one (`self._memo[key] = self._build(key)`,
    `_CACHE.setdefault(key, compute(key))`). Such a function runs once per key and process, as a
    memoized one does (see _mark_memoized)."""
    def cache_like(node: ast.expr) -> bool:
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
        return bool(_CACHE_NAME.search(name))

    def called(value: ast.AST) -> Iterator[str]:
        for n in ast.walk(value):
            if isinstance(n, ast.Call):
                if isinstance(n.func, ast.Name):
                    yield n.func.id
                elif isinstance(n.func, ast.Attribute):
                    yield n.func.attr
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Subscript) and cache_like(t.value) for t in targets):
                out.update(called(node.value))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setdefault"
              and cache_like(node.func.value) and len(node.args) == 2):
            out.update(called(node.args[1]))
    return out


# Decorators that keep a function's result for the rest of the process (or the object's life), by their
# own name: functools' `lru_cache`/`cache`/`cached_property`, and the like of other libraries
# (`cachetools.cached`, `cachedmethod`, a `memoize`, pyramid's `reify`, `cache_readonly`)
_MEMO_DECORATORS = frozenset({"lru_cache", "cache", "cached", "cachedmethod", "cached_property", "memoize",
                              "memoized", "reify", "cache_readonly", "lazy_property", "lazyproperty"})


def _import_aliases(tree: ast.Module) -> dict[str, set[str]]:
    """Every name an import of the module binds, anywhere in it (inside a `try:` or an `if` too), ->
    what it names: `memo` -> {`functools.lru_cache`}, `ft` -> {`functools`}. A name two imports bind
    (one in a function, another at the top) names both: more marked, never less."""
    out: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.setdefault(a.asname or a.name.split(".", 1)[0], set()).add(
                    a.name if a.asname else a.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                out.setdefault(a.asname or a.name, set()).add(f"{node.module or ''}.{a.name}")
    return out


def _memoizes(decorator: str, aliases: dict[str, set[str]]) -> bool:
    """A decorator that caches what the function returns, named directly, through its module
    (`functools.cache`, `ft.cache`) or under an alias (`from functools import lru_cache as memo`)."""
    head = decorator.split("(", 1)[0].strip()
    first, _, rest = head.partition(".")
    for full in [(f"{t}.{rest}" if rest else t) for t in aliases.get(first, ())] or [head]:
        name = full.rsplit(".", 1)[-1]
        if name in _MEMO_DECORATORS or name.startswith(("cached_", "memoize")):
            return True
    return False


def _mark_memoized(module: RawModule, filled: set[str], aliases: dict[str, set[str]]) -> None:
    """`memoized`: a call may answer from a cache instead of running the function -- a memoizing
    decorator (`_memoizes`), or a cache of the module keeping its results (`_cache_fills`). Its
    coverage names only the first test to call it with each key; test impact selects every test
    that can reach it (`auryn.core.test_impact._memo_anchors`)."""
    def mark(fns: list[RawFunction]) -> None:
        for fn in fns:
            fn.memoized = fn.name in filled or any(_memoizes(d, aliases) for d in fn.decorators)
            mark(fn.nested)

    def mark_classes(classes: list[RawClass]) -> None:
        for cls in classes:
            mark(cls.methods)
            mark_classes(cls.nested)
    mark(module.functions)
    mark_classes(module.classes)


def _nested_functions(body: list[ast.stmt], src: _Source, http_imports: frozenset[str] = frozenset(),
                      outer: _Names = _Names()) -> list[RawFunction]:
    """The functions declared inside a scope's OWN body -- so a nested `def` (a tool/handler
    registered inside a `register(app)` factory, a closure) becomes its own node and its calls
    aren't lost. Mirrors `_calls_in_body`'s scope rules: it finds defs at any statement depth in
    the body (inside `if`/`for`/...) but stops at a deeper `def`/`class` -- those own their inner
    defs. A nested `def` is always a plain function, never a method (even inside a method body)."""
    out: list[RawFunction] = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(_function(child, src, http_imports=http_imports, outer=outer))  # nested defs recurse there
                continue  # don't descend -- that scope owns its inner defs
            if isinstance(child, ast.ClassDef):
                continue  # a nested class's methods aren't this scope's nested functions
            walk(child)

    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(_function(stmt, src, http_imports=http_imports, outer=outer))
            continue
        if isinstance(stmt, ast.ClassDef):
            continue
        walk(stmt)
    return out


def _params(args: ast.arguments) -> list[RawParameter]:
    params: list[RawParameter] = []
    pos = 0

    def add(arg: ast.arg, kind: str, has_default: bool):
        nonlocal pos
        params.append(
            RawParameter(
                name=arg.arg,
                annotation=ast.unparse(arg.annotation) if arg.annotation else None,
                kind=kind,
                position=pos,
                has_default=has_default,
                name_line=arg.lineno,
                name_col=arg.col_offset,
            )
        )
        pos += 1

    positional = list(args.posonlyargs) + list(args.args)
    n_defaults = len(args.defaults)
    first_default = len(positional) - n_defaults
    for i, arg in enumerate(args.posonlyargs):
        add(arg, "positional_only", i >= first_default)
    for j, arg in enumerate(args.args):
        add(arg, "positional_or_keyword", (len(args.posonlyargs) + j) >= first_default)
    if args.vararg:
        add(args.vararg, "var_positional", False)
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        add(arg, "keyword_only", default is not None)
    if args.kwarg:
        add(args.kwarg, "var_keyword", False)
    return params


def _is_generator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for child in ast.walk(node):
        if isinstance(child, (ast.Yield, ast.YieldFrom)):
            return True
        # Don't descend into nested functions' yields.
        if child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return False
    return False


# -- HTTP-client calls (CALLS_API seam, ADR 0006) -----------------------------------------------
# Verb -> method for `requests.post(url)` / `httpx.get(url)` / `session.put(url)`. Precise on purpose:
# only fire when the RECEIVER is a known HTTP client -- a local name BOUND to the `requests`/`httpx`
# module by THIS file's imports (so `import requests as r` -> `r`), or a var bound to a
# `requests.Session()` / `httpx.(Async)Client()` -- and NOT shadowed by a param or a local rebinding, so
# `dict.get`, `QuerySet.get`, `os.environ.get`, `cache.get`, `def f(requests): requests.get(...)` never
# masquerade as HTTP calls.
_HTTP_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "delete": "DELETE",
               "patch": "PATCH", "head": "HEAD", "options": "OPTIONS"}
_HTTP_METHODS = frozenset(_HTTP_VERBS.values())  # valid verbs for `requests.request("POST", url)`
_HTTP_CLIENT_MODULES = frozenset({"requests", "httpx"})
_HTTP_CLIENT_CTORS = frozenset({"Session", "Client", "AsyncClient"})  # requests.Session, httpx.(Async)Client
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}")  # a `str.format` field (`{}`, `{0}`, `{name}`) -> one param
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)  # an absolute-URL scheme at the START only


def _http_import_names(tree: ast.Module) -> frozenset[str]:
    """Local names bound to the `requests`/`httpx` modules by this file's TOP-LEVEL imports (so
    `import requests as r` -> {'r'}, `import httpx` -> {'httpx'}). Empty -> the file makes no HTTP calls,
    the per-file gate that keeps HTTP detection off the hot path. (A function-local `import requests` or
    `from requests import Session` is a documented limitation -- not seen here.)"""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(a.asname or a.name for a in node.names if a.name in _HTTP_CLIENT_MODULES)
    return frozenset(names)


def _route_from_expr(expr: ast.expr, consts: dict[str, str]) -> str | None:
    """A URL string from a (possibly composed) expression, with every runtime piece rendered as
    `{param}`: a str literal verbatim; an f-string's interpolations -> `{param}`; `"...{}...".format(..)`
    -> the template with each field a `{param}`; `A + B` string concatenation (an opaque value operand
    becomes `{param}` -- a base-URL prefix); a local Name resolved via `consts`. None if not string-like."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{param}"
                       for v in expr.values)
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "format"
            and isinstance(expr.func.value, ast.Constant) and isinstance(expr.func.value.value, str)):
        return _PLACEHOLDER_RE.sub("{param}", expr.func.value.value)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left, right = _route_or_param(expr.left, consts), _route_or_param(expr.right, consts)
        return None if left is None or right is None else left + right
    if isinstance(expr, ast.Name):
        return consts.get(expr.id)
    return None


def _route_or_param(expr: ast.expr, consts: dict[str, str]) -> str | None:
    """Like _route_from_expr but an unresolvable VALUE operand (a name/attr/call/subscript -- e.g. a
    base-URL variable) becomes `{param}`, so `BASE + "/api/x"` yields `{param}/api/x`. Only used inside
    a concatenation, never at top level (a bare unresolved url must stay None, not a bogus `{param}`)."""
    route = _route_from_expr(expr, consts)
    if route is not None:
        return route
    if isinstance(expr, (ast.Name, ast.Attribute, ast.Call, ast.Subscript)):
        return "{param}"
    return None


def _url_to_route(url: str) -> str | None:
    """Reduce a URL to the route the HTTP seam keys on: drop the query/fragment first, then for an
    absolute URL (scheme at the START only -- `/redirect?next=https://h/x` is NOT absolute) keep only the
    PATH (the `scheme://authority` is an opaque host). A relative url is kept as-is (a `{param}/...`
    base-URL prefix is tolerated by the stitch matcher). None for a host-only absolute URL or empty."""
    url = url.split("?", 1)[0].split("#", 1)[0]
    if _SCHEME_RE.match(url):
        after = _SCHEME_RE.sub("", url, count=1)
        slash = after.find("/")
        return after[slash:] if slash >= 0 else None
    return url or None


def _has_literal_segment(route: str) -> bool:
    """True if the route has at least one concrete (non-`{param}`) path segment. A pure `/{param}` route
    -- from `f"{url}"` / `f"{base}{path}"` -- is skipped: it would match ANY `/{id}` endpoint."""
    return any(seg and not (seg.startswith("{") and seg.endswith("}")) for seg in route.split("/"))


def _url_arg(call: ast.Call) -> ast.expr | None:
    """The request URL: first positional arg, else a `url=` keyword."""
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "url"), None)


def _is_http_client_ctor(call: ast.expr) -> bool:
    """`requests.Session()` / `httpx.Client()` / `httpx.AsyncClient()`."""
    return (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr in _HTTP_CLIENT_CTORS
            and isinstance(call.func.value, ast.Name) and call.func.value.id in _HTTP_CLIENT_MODULES)


def _http_verb_and_url(call: ast.Call, attr: str) -> tuple[str | None, ast.expr | None]:
    """(method, url-expr) for an HTTP-client call. The verb form `client.post(url)` takes the method from
    `attr` and the url from arg0/`url=`; the generic form `client.request("POST", url)` takes the method
    from arg0 (or `method=`) and the url from arg1 (or `url=`). (None, _) when the method is unknown."""
    if attr == "request":
        if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            method = call.args[0].value.upper()
        else:
            kw = next((k for k in call.keywords if k.arg == "method"), None)
            method = kw.value.value.upper() if (kw and isinstance(kw.value, ast.Constant)
                                                and isinstance(kw.value.value, str)) else None
        url = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "url"), None)
        return (method if method in _HTTP_METHODS else None), url
    verb = _HTTP_VERBS.get(attr)
    if not verb:
        return None, None
    url = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "url"), None)
    return verb, url


def _stamp_http(rc: RawCall, call: ast.Call, url_consts: dict[str, str]) -> None:
    """If `call` is an HTTP-client call (receiver already known to be a client), stamp its route + verb."""
    method, url_expr = _http_verb_and_url(call, rc.name)
    if method is None or url_expr is None:
        return
    raw = _route_from_expr(url_expr, url_consts)
    if not raw:
        return
    route = _url_to_route(raw)
    if route and _has_literal_segment(route):  # skip a pure-`{param}` route -- it matches any endpoint
        rc.http_url, rc.http_method = route, method


def _named(expr: ast.expr) -> RawCall | None:
    """`expr` as a RawCall -- a bare `name` or a `receiver.name` attribute access; anything else (a
    subscript, a call result) yields None. Shared by calls and references, and by the function-body
    and module-scope collectors, so all of them name a function identically."""
    if isinstance(expr, ast.Name):
        return RawCall(name=expr.id, receiver=None, is_simple_name=True, line=expr.lineno, col=expr.col_offset)
    if isinstance(expr, ast.Attribute):
        receiver = expr.value.id if isinstance(expr.value, ast.Name) else None
        end_col = expr.end_col_offset or 0
        return RawCall(
            name=expr.attr, receiver=receiver, is_simple_name=False,
            line=expr.end_lineno or expr.lineno, col=max(end_col - len(expr.attr), 0),
        )
    return None


def _raw_call(call: ast.Call, url_consts: dict[str, str], http_clients: set[str]) -> RawCall | None:
    """Build a RawCall from a call (see _named). When the RECEIVER is a live HTTP client
    (`http_clients`, maintained position-aware by the caller), the route + verb are stamped (CALLS_API)."""
    rc = _named(call.func)
    if rc is not None and not rc.is_simple_name and rc.receiver in http_clients:
        _stamp_http(rc, call, url_consts)
    return rc


# Which fields of a node hand on a function named there, to run wherever the value goes: a callback
# argument, a table entry, `x = fn`, `return fn` (True). A literal's elements do too, wherever it stands
# (`for fn in [a, b]:`, `{"put": put}[op]()`), and an operand's value is its expression's (`a if c else b`,
# `handlers + [fn]`).
# False is a place where even those are only looked at: `fn in (a, b)`, `cache[a, b]`, an annotation.
_ELEMENT, _OPERAND = "element", "operand"
_FIELD_USES: dict[type[ast.AST], dict[str, bool | str]] = {
    ast.Call: {"args": True, "keywords": True}, ast.keyword: {"value": True},
    ast.Assign: {"value": True}, ast.AugAssign: {"value": True}, ast.NamedExpr: {"value": True},
    ast.AnnAssign: {"value": True, "annotation": False},
    ast.Return: {"value": True}, ast.Yield: {"value": True},
    ast.List: {"elts": _ELEMENT}, ast.Tuple: {"elts": _ELEMENT}, ast.Set: {"elts": _ELEMENT},
    ast.Dict: {"keys": _ELEMENT, "values": _ELEMENT}, ast.DictComp: {"key": _ELEMENT, "value": _ELEMENT},
    ast.ListComp: {"elt": _ELEMENT}, ast.SetComp: {"elt": _ELEMENT}, ast.GeneratorExp: {"elt": _ELEMENT},
    ast.IfExp: {"test": False, "body": _OPERAND, "orelse": _OPERAND}, ast.BoolOp: {"values": _OPERAND},
    # a value tested or thrown away: `if [fn]:`, `assert [fn]`, a bare `[fn]`
    ast.If: {"test": False}, ast.While: {"test": False}, ast.Assert: {"test": False, "msg": False},
    ast.Expr: {"value": False},
    ast.BinOp: {"left": _OPERAND, "right": _OPERAND},
    ast.Compare: {"left": False, "comparators": False}, ast.Subscript: {"slice": False},
    ast.UnaryOp: {"operand": False}, ast.FormattedValue: {"value": False},  # `not x`, f"{x}": never x itself
}


_NO_USES: dict[str, bool | str] = {}
# A constant, `Load`, `+`: it names nothing, and most of a tree is these.
_INERT = (ast.Constant, ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop)


def _children(node: ast.AST, handed_on: bool | None) -> list[tuple[ast.AST, bool | None]]:
    """`node`'s children that can hold a name, each with whether a function named there is handed on:
    True, False (see _FIELD_USES), or None anywhere else, where only a literal's elements are. `handed_on`
    is `node`'s own."""
    if isinstance(node, ast.BinOp) and not isinstance(node.op, (ast.Add, ast.BitOr)):
        handed_on = None if handed_on else handed_on  # `'%s' % fn`: only `+` and `|` keep their operands
    if handed_on and isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        # `fn and x` is x: a function is always true, so only the last operand of `and` is ever the value
        return [(value, False) for value in node.values[:-1]] + [(node.values[-1], handed_on)]
    uses = _FIELD_USES.get(type(node), _NO_USES)
    children = []
    for name in node._fields:
        field = getattr(node, name, None)
        if not field or isinstance(field, _INERT):
            continue
        use = uses.get(name)
        if use is _ELEMENT:
            use = handed_on is not False
        elif use is _OPERAND:
            use = handed_on
        if isinstance(field, list):
            children += [(child, use) for child in field if isinstance(child, ast.AST) and not isinstance(child, _INERT)]
        elif isinstance(field, ast.AST):
            children.append((field, use))
    return children


def _shadow(calls: list[RawCall], names: _Names) -> list[RawCall]:
    """`calls` without the references to one of `names`' variables, whose value no name says. A reference
    to one of its defs, or through any of its names (`store.close`), is `local`: only inference can follow it."""
    kept = []
    for call in calls:
        if call.reference:
            if call.is_simple_name and call.name in names.variables:
                continue
            name = call.name if call.is_simple_name else call.receiver
            call.local = call.local or name in names.variables or name in names.defs
        kept.append(call)
    return kept


def _calls_in_body(body: list[ast.stmt], http_import_names: frozenset[str] = frozenset(),
                   scope_params: frozenset[str] = frozenset()) -> tuple[list[RawCall], _Names]:
    """Calls executed when a scope's OWN code runs: every call in these statements and the
    control-flow nested in them (if/for/while/with/try), but NOT inside a nested def/class/lambda
    body -- each of those is its own scope and owns its own calls.

    Shared by a module body and a function/method body. Because it walks the *body* only, a
    function's decorators and default-argument expressions -- which hang off the `def` node, not
    its body, and execute in the ENCLOSING scope at definition time (`@deco`, `def f(x=compute())`)
    -- are correctly excluded from the function's own calls. Document order; a call's arguments are
    descended into so `print(load())` captures both.

    A `lambda` body is NOT skipped: a lambda is anonymous and never becomes its own graph node, so
    the calls inside it (`observe(lambda: helper(x))` -> `helper`) would otherwise vanish. They're
    attributed to the enclosing scope -- EXCEPT a call to one of the lambda's OWN parameters, which is
    a local (`lambda helper: helper()` calls the arg, not a same-named function), so it's dropped.
    A nested `def`/`class` IS skipped here -- it gets its own node and its calls are collected there
    (see `_function`'s nested recursion).

    A name used as a value (see _FIELD_USES) is collected as well, as a `reference`: a function named
    there runs on this scope's behalf. The second result is what the scope binds itself, for _shadow.

    HTTP-caller state (`http_clients`, `url_consts`) is updated INLINE during this single walk, in
    source order, before each statement's calls -- so a `requests.get(url)` sees the url/client bindings
    AS OF its position (no retro-change from a later reassignment), and a reassignment to an unresolvable
    value or a non-client forgets the binding. `http_import_names` empty (the file imports neither
    requests nor httpx) is the per-file gate: HTTP tracking is skipped entirely. A session bound at MODULE
    scope is not seen inside a function (`scope_params` carries only the enclosing function's params, for
    shadowing) -- a documented limitation."""
    out: list[RawCall] = []
    variables, defs, declared = set(scope_params), set(), set()
    rewrapped: set[ast.expr] = set()  # targets of `wrapper = wraps(fn)(wrapper)`: the name stays the def's
    detect_http = bool(http_import_names)
    http_clients: set[str] = (set(http_import_names) - scope_params) if detect_http else set()
    url_consts: dict[str, str] = {}

    def register(targets, value) -> None:
        # Apply an assignment's binding to the live HTTP state (after its RHS has been visited): a
        # url-string sets url_consts (else forgets the name); a client ctor marks a client (else unmarks).
        route = _route_from_expr(value, url_consts) if value is not None else None
        is_client = value is not None and _is_http_client_ctor(value)
        for t in targets:
            if not isinstance(t, ast.Name):
                continue
            if route is not None:
                url_consts[t.id] = route
            else:
                url_consts.pop(t.id, None)
            http_clients.add(t.id) if is_client else http_clients.discard(t.id)

    def refer(node: ast.Name | ast.Attribute, bound: frozenset[str]) -> None:
        ref = _named(node)
        if (ref.name if ref.is_simple_name else ref.receiver) not in bound:
            ref.reference = True
            out.append(ref)

    def visit(node: ast.AST, bound: frozenset[str], handed_on: bool | None = None) -> None:
        if isinstance(node, ast.Name):  # by far the most common node: first
            if isinstance(node.ctx, ast.Store):
                if node not in rewrapped:
                    variables.add(node.id)
            elif handed_on and isinstance(node.ctx, ast.Load):
                refer(node, bound)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.add(node.name)
            return  # a nested def/class -- its own node owns its calls
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            wrapped = _passed_on(node.value) & defs
            rewrapped.update(t for t in node.targets if isinstance(t, ast.Name) and t.id in wrapped)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # its targets are variables too, but in here only
            targets = {n.id for g in node.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}
            first = node.generators[0]
            visit(first.iter, bound)  # evaluated in the enclosing scope, before the targets exist
            only_here, start = targets - variables, len(out)
            for child, use in _children(node, handed_on):
                if child is first:
                    for part in (first.target, *first.ifs):
                        visit(part, bound)
                else:
                    visit(child, bound, use)
            variables.difference_update(only_here)
            out[start:] = _shadow(out[start:], _Names(frozenset(targets)))
            return
        if isinstance(node, ast.Lambda):
            # defaults run in THIS scope (at definition time); the body runs with the lambda's params
            # bound, so a call to one of those params is a local, not a project function.
            for default in [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]:
                visit(default, bound, True)
            before, start = set(variables), len(out)
            visit(node.body, bound | _lambda_param_names(node.args), True)
            walrus = variables - before  # `lambda: (x := f())`: the lambda's own variable
            variables.difference_update(walrus)
            out[start:] = _shadow(out[start:], _Names(frozenset(walrus)))
            return
        if detect_http and isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:  # `with httpx.Client() as c:` binds c BEFORE the block's calls
                visit(item.context_expr, bound)
                if isinstance(item.optional_vars, ast.Name):
                    (http_clients.add if _is_http_client_ctor(item.context_expr)
                     else http_clients.discard)(item.optional_vars.id)
                if item.optional_vars is not None:
                    visit(item.optional_vars, bound)
            for stmt in node.body:
                visit(stmt, bound)
            return
        if detect_http and isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is not None:
                visit(node.value, bound, True)  # RHS calls resolve against the bindings in effect BEFORE this one
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            register(targets, node.value)
            for t in targets:
                visit(t, bound)  # a subscript/attribute target can itself contain a call
            return
        if isinstance(node, ast.Call):
            rc = _raw_call(node, url_consts, http_clients)
            # Drop a call bound to a lambda parameter: a simple-name call to it (`lambda f: f()`), OR a
            # `receiver.attr()` whose RECEIVER is the param (`lambda client: client.send()` -- the arg,
            # not a same-named import). An unbound receiver still resolves normally.
            if rc is not None and not (rc.is_simple_name and rc.name in bound) and not (rc.receiver and rc.receiver in bound):
                out.append(rc)
        elif isinstance(node, ast.Attribute):
            if handed_on and isinstance(node.ctx, ast.Load):
                refer(node, bound)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            variables.add(node.rest if isinstance(node, ast.MatchMapping) else node.name)  # None: binds nothing
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            defs.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.Global):
            declared.update(node.names)
        for child, use in _children(node, handed_on):
            visit(child, bound, use)

    for stmt in body:
        visit(stmt, frozenset())
    # a `global` name is the module's: whether binding it rebinds the function is _bound_names' call
    return out, _Names(frozenset(variables - declared), frozenset(defs))


def _lambda_param_names(args: ast.arguments) -> frozenset[str]:
    """Every parameter name a lambda binds (positional, keyword-only, *args, **kwargs)."""
    names = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return frozenset(names)


def _calls(node: ast.FunctionDef | ast.AsyncFunctionDef, http_imports: frozenset[str] = frozenset(),
           outer: _Names = _Names()) -> tuple[list[RawCall], _Names]:
    """The calls a function/method body makes -- scope-respecting (see _calls_in_body): excludes
    the decorators/defaults on the `def` (they run in the enclosing scope) and any nested def's
    body (its own scope). The function's params are passed as `scope_params` so a param named like an
    HTTP-client import (`def f(requests): requests.get(...)`) shadows it and is not an HTTP call.
    Returned with the names bound here or in the `outer` functions, for the defs nested in this one."""
    params = _lambda_param_names(node.args).union(t.name for t in node.type_params)  # `def f[T](x: T)`
    calls, own = _calls_in_body(node.body, http_imports, params)
    names = _Names(own.variables | (outer.variables - own.defs), own.defs | outer.defs)
    return _shadow(calls, names), names


def _passed_on(value: ast.expr | None) -> set[str]:
    """The names a call takes as arguments, directly or through another call: `log(retry(fn))`."""
    if not isinstance(value, ast.Call):
        return set()
    args = [*value.args, *(k.value for k in value.keywords)]
    return {a.id for a in args if isinstance(a, ast.Name)}.union(*map(_passed_on, args))


def _local_names(body: list[ast.stmt]) -> list[str]:
    """The names a function's own code binds (see _bound_names)."""
    return sorted(_bound_names(body)[0])


def _bound_names(body: list[ast.stmt], *, module_scope: bool = False,
                 module_bound: dict[str, object] | None = None) -> tuple[set[str], set[str]]:
    """The names a scope's own code binds, parameters aside: an assignment / `for` / `with` /
    walrus target, `except ... as e`, a `case` capture -- and, in a function body, a nested def or
    class, an `import` and a `del` target. There such a name is that local, whatever the module
    imports or defines under the same name (see the jedi engine's fallback in
    resolution._resolve_call). At `module_scope` a def, a class and an import ARE the module's
    names -- what the ast rules resolve to -- so only a name the top-level code rebinds counts:
    `db = make()` after `from pkg import db`, or a second def / class / import of a name one of
    them already bound (`def helper` then `from lib import helper`; `from pkg import db` and, under
    an `if` or a `try`, `from otherlib import db`) -- the rules don't know which of the two is
    live -- and a name a def at any depth declares `global` (`global db; db = make()`). A nested
    def or class body is its own scope, as in _calls_in_body, but its decorators, defaults and a
    class's bases run here, and so does a lambda's body, whose calls _calls_in_body counts as this
    scope's. A comprehension's targets are counted although they end with it -- a call through
    one, inside it, is just as dynamic.

    The second set is the same for a name used as a value: those of the names that may not be the function
    of that name. A def of a name only defs have bound (`@overload` stubs, a def on each branch) isn't in
    it: every one of them is a function. Nor is a function wrapped again (`fn = deco(fn)`; `module_bound`
    says so of a module's function that a def wraps as a `global`), or a `global` its def only reads."""
    names: set[str] = set()
    rebound: set[str] = set()
    rewrapped: set[ast.AST] = set()  # targets of `fn = deco(fn)`
    bound = module_bound or {}  # module scope: what a def / class / import first bound a name to
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)

    def bind(name: str) -> None:
        names.add(name)
        rebound.add(name)

    def visit(n: ast.AST) -> None:
        nested_scope = isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        if module_scope and isinstance(n, ast.AnnAssign) and n.value is None:
            return  # `fetch: Callable` declares the name, it doesn't bind it (in a function it does)
        if bound and isinstance(n, (ast.Assign, ast.AnnAssign)) and isinstance(n.value, ast.Call):
            wrapped = {name for name in _passed_on(n.value) if isinstance(bound.get(name), functions)}
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            rewrapped.update(t for t in targets if isinstance(t, ast.Name) and t.id in wrapped)
        if isinstance(n, ast.Name):
            if isinstance(n.ctx, ast.Store) or isinstance(n.ctx, ast.Del) and not module_scope:
                names.add(n.id)  # module-level `del _os` only ends a name
                if n not in rewrapped:
                    rebound.add(n.id)
            return
        if isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            bind(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            bind(n.rest)
        elif nested_scope:
            prior = bound.setdefault(n.name, n) if module_scope else None
            if prior is not n:
                names.add(n.name)
                if not (isinstance(n, functions) and isinstance(prior, functions)):
                    rebound.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for alias in n.names:
                local = (alias.asname or alias.name).split(".")[0]
                # `import a.b` and `import a.c` both bind `a`, to the same package: no rebinding;
                # nor does `import a as a`, which is `import a`
                plain = isinstance(n, ast.Import) and alias.asname in (None, alias.name)
                to = local if plain else (getattr(n, "module", None), getattr(n, "level", 0), alias.name)
                if not module_scope or bound.setdefault(local, to) != to:
                    bind(local)
        if nested_scope or isinstance(n, ast.Lambda):  # what its definition evaluates, here
            args = getattr(n, "args", None)
            here = [*getattr(n, "decorator_list", []), *getattr(n, "bases", []),
                    *(k.value for k in getattr(n, "keywords", [])),
                    *(args.defaults + args.kw_defaults if args else [])]
            for child in here + ([n.body] if isinstance(n, ast.Lambda) else []):
                if child is not None:  # a keyword-only parameter without a default
                    visit(child)
        else:
            for child in ast.iter_child_nodes(n):
                visit(child)

    for stmt in body:
        visit(stmt)
    if module_scope:  # a def's `global db` rebinds the module's `db` when the def runs
        declared = {g for stmt in body for n in ast.walk(stmt) if isinstance(n, ast.Global) for g in n.names}
        if declared:  # rare: which of them does the def declaring it bind too?
            names |= declared
            for n in (n for stmt in body for n in ast.walk(stmt)):
                if isinstance(n, (*functions, ast.ClassDef)):
                    rebound |= _rebound_globals(n, bound)
    return names, rebound


def _rebound_globals(scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
                     module_bound: dict[str, object]) -> set[str]:
    """The names `scope` declares `global` and also binds; a def nested in it speaks for itself."""
    declared: set[str] = set()
    todo: list[ast.AST] = list(scope.body)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Global):
            declared.update(node.names)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            todo.extend(ast.iter_child_nodes(node))
    return declared & _bound_names(scope.body, module_bound=module_bound)[1] if declared else declared


def _module_calls(tree: ast.Module, http_imports: frozenset[str] = frozenset()) -> list[RawCall]:
    """Call sites in module-scope (top-level) code -- what makes the Module node a CALLS source for
    a script's driver code (e.g. `main()` under `if __name__ == '__main__':`). Same scope rules as
    a function body."""
    return _calls_in_body(tree.body, http_imports)[0]


def _self_attrs(node: ast.FunctionDef | ast.AsyncFunctionDef, self_name: str) -> list[RawAttribute]:
    out: list[RawAttribute] = []

    def record(target: ast.expr, annotation: str | None):
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == self_name
        ):
            end_col = target.end_col_offset or 0
            out.append(
                RawAttribute(
                    target.attr, annotation, node.name, False,
                    name_line=target.end_lineno or target.lineno,
                    name_col=max(end_col - len(target.attr), 0),
                )
            )

    for stmt in ast.walk(node):
        if isinstance(stmt, ast.AnnAssign):
            record(stmt.target, ast.unparse(stmt.annotation))
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                record(tgt, None)
    return out
