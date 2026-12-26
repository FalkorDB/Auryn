"""Credit a test with the functions it compiles from their source (issue #1234).

`torch.jit.script(fn_or_module)` reads the Python source of the function (of a module's `forward`,
the methods it exports, the functions and TorchScript classes they reach) and runs the compiled code
in the TorchScript interpreter: no Python line of it runs, so coverage.py credits the test with none
of it, and a change to such a function selects none of the tests that script it.

While `coverage collect` records a pytest run, this module (copied next to its plugins as
`auryn_srccompile.py`, installed by the run's `sitecustomize` in the test run and in every Python it
starts) writes, for each function a compiler reads, the lines of its body to $AURYN_COMPILED_OUT
.<pid> under the context coverage records under then (`<test>|run`, a shared fixture's, a child
process's `|child`). `test_impact.read_pytest_json` counts them as lines that context ran. Each line
is written as it is read, so a process that ends with `os._exit` (a `--forked` test) loses none.

TorchScript caches what it compiled: a function scripted again (by another test, or reached from a
module scripted again) isn't read again. So each `script` call remembers the functions read while it
ran, by what it scripted (a function, a module's class), and a later call for the same thing credits
them again, read or not.

A compiler is hooked only once its package is imported (watched at `importlib`'s `_load_unlocked`,
one name check per import): a run that never imports it pays nothing, and Auryn needs none of them.
`_COMPILERS` maps a package to the function hooking it. Numba isn't one: it compiles from bytecode,
not source, and a compiled function runs no Python at all when called -- another seam (#1235).

Runs under the project's Python, with no Auryn imports, like `coverage_reader` and `child_coverage`.
"""

from __future__ import annotations

import json
import os
import sys

OUT = "AURYN_COMPILED_OUT"     # where each process writes the lines it compiled: <OUT>.<pid>
CTX = "AURYN_COV_CONTEXT"      # the context coverage records under now (child_coverage.CTX)

_seen: set = set()             # (pid, context, file, first, last) written already
_local = None                  # threading.local(): each thread's `script` calls in progress
_closure: dict = {}            # what was compiled -> the spans read while compiling it
_done: set = set()             # packages hooked


def _stack():
    """This thread's compilations in progress, one set of spans each (outermost first)."""
    global _local
    if _local is None:
        import threading
        _local = threading.local()
    stack = getattr(_local, "stack", None)
    if stack is None:
        stack = _local.stack = []
    return stack


def _context():
    """The context coverage records under now: a measured child's own (`child_coverage`), else the
    test run's (set by the fixtures plugin for each phase of a test; none outside a test)."""
    child = sys.modules.get("auryn_childcov")
    st = getattr(child, "_st", None)
    if st and st.get("cov") is not None and st.get("pid") == os.getpid() and not st.get("done"):
        return st.get("cur") or ""
    return os.environ.get(CTX, "")


def _write(span):
    out = os.environ.get(OUT)
    if not out:
        return
    ctx = _context()
    key = (os.getpid(), ctx) + span
    if key in _seen:
        return
    try:
        with open("%s.%d" % (out, os.getpid()), "a") as fh:
            fh.write(json.dumps({"ctx": ctx, "file": span[0], "lines": [span[1], span[2]]}) + "\n")
    except OSError:
        return  # not marked written: the next read of it tries again
    _seen.add(key)


def body_span(fn):
    """(file, first line, last line) of the body of the function `fn` (or of a parsed definition
    with `.ast`, `.filename` and `.file_lineno`, as TorchScript's `parse_def` returns), else None."""
    import ast
    import inspect
    import textwrap
    try:
        if hasattr(fn, "file_lineno") and hasattr(fn, "ast"):
            tree, start, filename = fn.ast, fn.file_lineno, fn.filename
        else:
            target = inspect.unwrap(getattr(fn, "__func__", fn))
            lines, start = inspect.getsourcelines(target)
            filename = inspect.getsourcefile(target)
            tree = ast.parse(textwrap.dedent("".join(lines)))
        node = next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
        if node is None or not filename or not node.body:
            return None
        return (os.path.abspath(filename), node.body[0].lineno + start - 1, node.end_lineno + start - 1)
    except Exception:
        return None


def _credit(spans):
    """The current context ran `spans`, and so does every compilation in progress in this thread."""
    for frame in _stack():
        frame.update(spans)
    for span in spans:
        _write(span)


def _named_classes(fn):
    """The classes compiled before that `fn` names (globals, closure): a compiler finds a class it
    compiled already in its own cache, reading none of it again (TorchScript's C++ resolver)."""
    fn = getattr(fn, "__func__", fn)
    code = getattr(fn, "__code__", None)
    if code is None:
        return []
    found = []
    env = getattr(fn, "__globals__", {})
    cells = dict(zip(code.co_freevars, getattr(fn, "__closure__", None) or ()))
    for name in set(code.co_names) | set(code.co_freevars):
        try:
            value = cells[name].cell_contents if name in cells else env.get(name)
        except ValueError:  # an empty cell
            continue
        if isinstance(value, type) and value in _closure:
            found.append(value)
    return found


def _key(obj):
    """What a `script` call compiles, as it is cached: a function itself, a module by its class."""
    try:
        hash(obj)
    except TypeError:
        return type(obj)
    import types
    return obj if isinstance(obj, (types.FunctionType, types.MethodType, type)) else type(obj)


def _compiling(orig, key_of=_key, frames_up=None):
    """Wrap a compilation entry point taking what it compiles first. `frames_up`: the position of
    its `_frames_up` argument, counting `obj`; raised by one for this wrapper's frame, so a scope
    TorchScript reads off its caller's frame is still the caller's."""
    def compile_(*args, **kwargs):
        obj = args[0] if args else kwargs.get("obj")
        if frames_up is not None:
            if len(args) > frames_up:
                args = args[:frames_up] + (args[frames_up] + 1,) + args[frames_up + 1:]
            else:
                kwargs["_frames_up"] = kwargs.get("_frames_up", 0) + 1
        key = key_of(obj)
        frame = set(_closure.get(key, ()))
        _credit(frame)  # compiled before (cached, or methods re-read): credited all the same
        stack = _stack()
        stack.append(frame)
        try:
            return orig(*args, **kwargs)
        finally:
            stack.pop()
            if frame:
                _closure.setdefault(key, set()).update(frame)
                for outer in stack:
                    outer.update(frame)
    compile_._auryn = True
    return compile_


def _reading(orig):
    def get_jit_def(fn, *args, **kwargs):
        span = body_span(fn)
        if span is not None:
            _credit([span])
        for cls in _named_classes(fn):
            _credit(_closure.get(cls, ()))
        return orig(fn, *args, **kwargs)
    get_jit_def._auryn = True
    return get_jit_def


def _replace(prefix, name, orig, new):
    """Every module under `prefix` holding `orig` as `name` (imported by name) holds `new` instead."""
    for mod_name, mod in list(sys.modules.items()):
        if (mod_name == prefix or mod_name.startswith(prefix + ".")) and getattr(mod, name, None) is orig:
            setattr(mod, name, new)


def _torch():
    """TorchScript: every function whose source it reads goes through `torch.jit.frontend
    .get_jit_def` (a function, a module's methods, a class's); every compilation of a function or a
    module, at the top or reached from another, through `torch.jit._script._script_impl` (torch 2.x;
    `script` itself before); every module's and submodule's, through `torch.jit._recursive
    .create_script_module_impl`, where its methods are compiled the first time its class is; every
    TorchScript class's, through `_compile_and_register_class`. A class compiled before is found in
    TorchScript's own cache, reading nothing: a function naming it is credited with it.

    Not covered: an `@torch.jit._overload` function compiled before, for another caller (its cache,
    `_get_overloads`, reads nothing again)."""
    frontend = sys.modules.get("torch.jit.frontend")
    scripted = sys.modules.get("torch.jit._script")
    recursive = sys.modules.get("torch.jit._recursive")
    if frontend is None or scripted is None:
        return False
    get = getattr(frontend, "get_jit_def", None)
    if get is not None and not getattr(get, "_auryn", False):
        new = _reading(get)
        _replace("torch.jit", "get_jit_def", get, new)
        _replace("torch._jit_internal", "get_jit_def", get, new)
    name = "_script_impl" if hasattr(scripted, "_script_impl") else "script"
    entry = getattr(scripted, name, None)
    if entry is not None and not getattr(entry, "_auryn", False):
        # (obj, optimize, _frames_up, ...); `torch.jit.script` too, before torch 2
        _replace("torch", name, entry, _compiling(entry, frames_up=2))
    for name, key_of in (("create_script_module_impl", type), ("_compile_and_register_class", None)):
        impl = getattr(recursive, name, None)
        if impl is not None and not getattr(impl, "_auryn", False):
            _replace("torch.jit", name, impl, _compiling(impl, key_of or _key))
    return True


_COMPILERS = {"torch": _torch}


def _hook(name):
    if name in _COMPILERS and name not in _done and name in sys.modules:
        try:
            if _COMPILERS[name]():
                _done.add(name)
        except Exception:
            pass


def _watch_imports():
    try:
        import importlib._bootstrap as boot
        orig = boot._load_unlocked
    except (ImportError, AttributeError):
        return
    if getattr(orig, "_auryn_compile", False):
        return

    def _load_unlocked(spec):
        module = orig(spec)
        if spec.name in _COMPILERS:
            _hook(spec.name)
        return module
    _load_unlocked._auryn_compile = True
    boot._load_unlocked = _load_unlocked


def setup():
    """In the test run and every Python it starts, while coverage collect records: hook each compiler
    imported already, and each one as it is imported."""
    if not os.environ.get(OUT):
        return
    for name in _COMPILERS:
        _hook(name)
    if len(_done) < len(_COMPILERS):
        _watch_imports()
