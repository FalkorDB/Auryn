"""Which functions keep their result on the object they are read from, and whether each such object was
only ever one test's. A pytest plugin (`-p auryn_objects`, a copy of this file: standard library only,
beside pytest itself), and the reader of what it writes.

A cache makes a function run once: its coverage names the first test to call it, not the later ones that
read the kept value, so test impact selects every test that may reach it. A cache on the *object*
(`functools.cached_property`, and other libraries' like it) is different when each test makes its own
object: every test that reads the value also computes it, and the coverage names them all. When the
object outlives the test (at module level, in a wider fixture, held by another cache) the coverage is
as incomplete as any cache's. The source can't tell which it is, so the recording watches.

Watched: the `__get__`, written in Python, of a descriptor that wraps one function and returns what the
instance then holds under that function's name. A descriptor that is a property (it takes writes too) is
asked on every read: a value read again in a later test than its first makes the function *shared*. Another
one may be asked once (functools': the instance's own attribute answers from then on; or the class has its
own `__getattribute__`), so an instance still
alive as the next test starts makes it shared: no one can see who reads it. So does whatever can't be told:
an instance without weak references, a value kept elsewhere, one read while a module was being imported or in another thread, a
garbage collection there is no time for. The tests that read each function's value are reported, to be held
against the coverage: one it doesn't name got the value without running the function (from another cache,
which the descriptor copied to the new instance), or its coverage was left out (`[report] contexts`, a
`no_cover` mark). The functions a value was read under are reported too: one that is itself cached for the
process may keep what it made of the value, after the object is gone. Child processes aren't watched: an
object alive as one is forked is shared, and so is a function one ran. A function not seen this way is not
reported, and nothing is inferred for it.

Not seen: a copy of the object (`copy.copy`) carrying the kept value along to later tests, where the
descriptor isn't asked again (functools'); one that another object's `__del__` brings back as both are
collected.

Each process appends to $AURYN_OBJECTS_OUT.<pid>, one JSON object per line: {"start": whether it can watch
(sys.monitoring, Python 3.12)}; {"at": [file, line], "shared", "lines": its body's,
"tests": [node id, ...], "under": [[file, line], ...]}; {"end": true}.
One that started and never ended (a crash) told only part: the recording then tells nothing."""
from __future__ import annotations

import contextlib
import gc
import json
import os
import sys
import time
import types
import weakref

if __name__ == "auryn_objects":
    from pytest import hookimpl
else:  # read by Auryn: no pytest there, or its import to pay for
    def hookimpl(**_):
        return lambda f: f

OUT = "AURYN_OBJECTS_OUT"
_TOOL_IDS = (4, 3)  # sys.monitoring's ids no kind of tool is assigned (debuggers, coverage, profilers have theirs)
_GC_FREE_S, _GC_SHARE = 5.0, 0.05  # full collections may take this long, and this share of the run


class _Watch:
    def __init__(self, config=None) -> None:
        self.config, self.pid, self.tool = config, os.getpid(), None
        # the files loaded already: an object of theirs may hold a value no one saw it get
        self.before = {getattr(m, "__file__", None) for m in list(sys.modules.values())}
        self.held: dict = {}  # (id of the object, function) -> a weak reference to it, since the test began
        self.first: dict = {}  # the same, asked on every read -> the reference, and the test that read it first
        self.test, self.name = 0, None  # the test running: a number, its node id
        self.tests: dict[tuple, set] = {}  # function -> the tests that read its value
        self.lines: dict[tuple, list] = {}
        self.under: dict[tuple, set] = {}  # function -> the code its value was read under
        self.shared: set = set()
        self.started, self.gc_s = time.monotonic(), 0.0

    def begin(self) -> bool:
        from _pytest.runner import runtestprotocol

        self.runner = runtestprotocol.__code__  # where a test's callers end
        mon = getattr(sys, "monitoring", None)
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(before=self._fork)
        self.tool = next((t for t in _TOOL_IDS if mon.get_tool(t) is None), None) if mon else None
        if self.tool is None:
            return False
        mon.use_tool_id(self.tool, "auryn")
        mon.register_callback(self.tool, mon.events.PY_START, self._start)
        mon.register_callback(self.tool, mon.events.PY_RETURN, self._returned)
        mon.set_events(self.tool, mon.events.PY_START)
        return True

    def end(self) -> bool:
        """Stop. False if something took the tool away meanwhile: what ran since went unseen."""
        mon = sys.monitoring
        if mon.get_tool(self.tool) != "auryn" or not mon.get_events(self.tool):
            return False
        mon.set_events(self.tool, 0)
        mon.free_tool_id(self.tool)
        return True

    def _fork(self) -> None:
        """A child gets a copy of every object alive, its kept values too, and may outlive the test."""
        self.shared.update(key for _, key in [*self.held, *(k for k, (ref, _) in list(self.first.items()) if ref() is not None)])

    def _start(self, code, _offset):
        # once per code object: all but such a `__get__` are then left alone
        if code.co_name == "__get__" and code.co_argcount >= 2:
            with contextlib.suppress(Exception):
                if _function(sys._getframe(1).f_locals[code.co_varnames[0]]) is not None:
                    sys.monitoring.set_local_events(self.tool, code, sys.monitoring.events.PY_RETURN)
        return sys.monitoring.DISABLE

    def _returned(self, code, _offset, value):
        key = None
        try:
            frame = sys._getframe(1)
            me, obj = (frame.f_locals.get(n) for n in code.co_varnames[:2])
            fn = _function(me)
            if fn is None or value is me:  # (read from the class: the descriptor itself)
                return
            key = _place(fn)
            under = self.under.setdefault(key, set())
            self.lines[key] = _lines(fn)
            # read before the first test, or maybe before it was watched: no test's coverage says who keeps it.
            # And one with a `__del__` may come back to life, unseen, as it is collected
            if self.name is None or fn.co_filename in self.before or hasattr(type(obj), "__del__"):
                self.shared.add(key)
            if key in self.shared:
                return
            self.tests.setdefault(key, set()).add(self.name)
            frame = frame.f_back
            while frame is not None and frame.f_code is not self.runner:
                if frame.f_code.co_name == "<module>":  # an import, once per process: it may keep the value
                    self.shared.add(key)
                under.add(frame.f_code)
                frame = frame.f_back
            if frame is None:  # another thread's (or greenlet's) stack: a cache may have started it
                self.shared.add(key)
            if not _kept_on(obj, value, me, fn.co_name):
                self.shared.add(key)
            elif not hasattr(type(me), "__set__") or type(obj).__getattribute__ is not object.__getattribute__:
                self.held[(id(obj), key)] = weakref.ref(obj)
            else:
                ref, test = self.first.get((id(obj), key), (None, None))
                if ref is None or ref() is not obj:  # (or another object's, gone, that had this id)
                    self.first[(id(obj), key)] = weakref.ref(obj), self.test
                elif test != self.test:
                    self.shared.add(key)
        except Exception:  # no weak references to it, an object that answers nothing: can't tell
            if key is not None:
                self.shared.add(key)

    def settle(self, name: str | None = None) -> None:
        """The last test is over, torn down: the objects it read a kept value from are gone, or shared."""
        self.test, self.name = self.test + 1, name
        held, self.held = self.held, {}
        left = list(held.items())
        if left := self._alive(left):
            gc.collect(1)  # the test's own reference cycles are young
            left = self._alive(left)
        if left and self.gc_s < _GC_FREE_S + _GC_SHARE * (time.monotonic() - self.started):
            t = time.monotonic()
            gc.collect()
            self.gc_s += time.monotonic() - t
            left = self._alive(left)
        self.shared.update(key for (_, key), _ in left)

    def _alive(self, held: list) -> list:
        return [(k, ref) for k, ref in held if k[1] not in self.shared and ref() is not None]


def _function(descriptor):
    """The code of the one function a descriptor wraps; None when it wraps none, or several."""
    values = [getattr(descriptor, "fget", None), *getattr(descriptor, "__dict__", {}).values()]
    found = {v.__code__ for v in values if isinstance(v, types.FunctionType)}
    return found.pop() if len(found) == 1 else None


def _lines(code) -> list[int]:
    """The lines of its own body (its first line is the `def`'s, or a decorator's)."""
    lines = {ln for _, _, ln in code.co_lines() if ln}
    return sorted(lines - {code.co_firstlineno} or {code.co_firstlineno})


def _place(code) -> tuple[str, int]:
    """Its file and a line of its body."""
    return code.co_filename, _lines(code)[-1]


def _kept_on(obj, value, descriptor, function: str) -> bool:
    """Whether the object holds the value, in an attribute the descriptor names or named after the function:
    `level`, or a private one ending in it (`_level`, `_cache_level`, `_Config__level`)."""
    names = {function} | {v for v in getattr(descriptor, "__dict__", {}).values() if isinstance(v, str) and v.isidentifier()}

    def named(attribute) -> bool:
        return isinstance(attribute, str) and (attribute in names or attribute.startswith("_") and any(
            attribute.endswith("_" + n) for n in names))
    if any(v is value and named(k) for k, v in list(getattr(obj, "__dict__", {}).items())):
        return True
    return any(isinstance(slot, types.MemberDescriptorType) and named(k) and getattr(obj, k, None) is value
               for cls in type(obj).__mro__ for k, slot in list(vars(cls).items()))


# -- the plugin ------------------------------------------------------------------------------------
_watch: _Watch | None = None
if __name__ == "auryn_objects" and os.environ.get(OUT):  # as pytest loads it (`-p`), before conftest.py
    _watch = _Watch()
    _started = _watch.begin()


def _write(*records) -> None:
    with open(f"{os.environ[OUT]}.{os.getpid()}", "a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in records)


def pytest_configure(config):
    if _watch is not None and _watch.config is None:  # (once: a test may run pytest inside this process)
        _watch.config = config
        _write({"start": _started})


def _mine(config) -> bool:
    return _watch is not None and _watch.tool is not None and _watch.config is config and _watch.pid == os.getpid()


@hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item):  # not at its setup: another plugin's wrapper of that would run before
    if _mine(item.config):
        _watch.settle(item.nodeid)
    yield


@hookimpl(trylast=True)
def pytest_sessionfinish(session):  # not at unconfigure: once this is over, xdist may kill its worker
    if not _mine(session.config):
        return
    _watch.settle()
    if _watch.end():
        _write(*({"at": at, "shared": at in _watch.shared, "lines": _watch.lines[at],
                  "tests": sorted(_watch.tests.get(at, ())), "under": sorted({_place(c) for c in codes})}
                 for at, codes in sorted(_watch.under.items())),
               # line 0, the whole file: what was read of it before the watch, no other process can vouch for
               *({"at": [f, 0], "shared": True, "lines": [], "tests": [], "under": []}
                 for f in sorted(filter(None, _watch.before))), {"end": True})
    _watch.tool = None


# -- read back -------------------------------------------------------------------------------------
Place = tuple[str, int]


def combine(a: dict[Place, set[Place] | None] | None,
            b: dict[Place, set[Place] | None] | None) -> dict[Place, set[Place] | None] | None:
    """Two processes' findings, runs' or shards': shared in one is shared, and one that can't tell
    leaves nothing told."""
    if a is None or b is None:
        return None
    out = dict(a)
    for at, under in b.items():
        had = out.get(at, set())
        out[at] = None if had is None or under is None else had | under
    return out


def read(prefix: str, root: str, ran=None) -> dict[Place, set[Place] | None] | None:
    """The plugin's files -> {(path under `root`, line) of a function seen to keep its result on the
    object: the same of the code it was read under; None if on a shared object}; line 0: any of the file's.
    None: can't tell.
    `ran(node id, path, lines)`: whether the coverage shows any of these lines run by that test. A
    function it is false for, for one of its readers, counts as shared."""
    folder, base = os.path.split(prefix)
    root = os.path.realpath(root)
    paths: dict[str, str | None] = {}

    def place(at) -> Place | None:
        if at[0] not in paths:
            full = os.path.realpath(at[0])
            paths[at[0]] = os.path.relpath(full, root).replace(os.sep, "/") if full.startswith(root + os.sep) else None
        return (paths[at[0]], at[1]) if paths[at[0]] else None
    out: dict[Place, set[Place] | None] | None = None
    for name in sorted(os.listdir(folder)):
        if not name.startswith(base + "."):
            continue
        found: dict[Place, set[Place] | None] = {}
        with open(os.path.join(folder, name), encoding="utf-8") as fh:
            try:
                records = [json.loads(line) for line in fh]
            except ValueError:  # cut short
                return None
        if not records or records[0] != {"start": True} or records[-1] != {"end": True}:
            return None
        for rec in records[1:-1]:
            if at := place(rec["at"]):
                unnamed = ran is not None and not all(ran(t, at[0], rec["lines"]) for t in rec["tests"])
                found[at] = None if rec["shared"] or unnamed else {p for u in rec["under"] if (p := place(u))}
        out = combine({} if out is None else out, found)
    return out
