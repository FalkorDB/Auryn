"""Picklable dataclasses produced by file_parser (phase-1, per-file, no shared state -- safe
under a ProcessPoolExecutor). resolution.py turns these into graph nodes/edges once every file has
been parsed.

What one Tcl file can say on its own: the procs it defines, the command names each proc body
invokes, the command names its top-level code invokes (a Tcl test suite runs its tests there), and
the files it `source`s. Whether a name is a project proc or an external command, and whether a
`source`d path names a project file, are cross-file decisions made in resolution.py.

line_start/line_end are 1-based inclusive (matching the other ingestors); 0 means not captured."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawCall:
    name: str  # the invoked command word (a project proc, a built-in or an external command), `::` stripped
    namespace: str = ""  # the namespace the call runs in ("" = global, or an absolute `::name`)
    rooted: bool = False  # written `::name`: only the proc of exactly that name, never a namespace tail
    line_start: int = 0
    lines: list[int] = field(default_factory=list)
    """1-based line of the command word at every call site of this name in the function (one RawCall
    stands for all of them), in source order -- the CALLS edge's `lines` call-site evidence."""
    reference: bool = False
    """Not invoked here but named as a value: a literal argument word (`lappend tests [list
    test_big_hash ...]`, `set cb check_log`, `after 100 tick`) that a dynamic call (`$test_proc`,
    `{*}$cmd`) may run. It binds to a proc of that name in the same file only (a CALLS edge with
    `resolution: reference`); any other word is data, no edge."""


@dataclass
class RawFunction:
    name: str
    calls: list[RawCall] = field(default_factory=list)
    source: str = ""
    doc: str = ""  # shared `doc` property: the `#` comment lines directly above the `proc`
    line_start: int = 0
    line_end: int = 0
    speculative: bool = False
    """Defined in a braced argument of a command not known to run it (`test "x" {proc h ...}`, or
    list data passed to a user proc): it may never be defined, so it doesn't shadow a same-named
    proc of another file for its own file's calls."""


@dataclass
class RawSource:
    """A `source PATH` include. `is_dynamic` is True when PATH holds a `$variable` or a `[...]`
    substitution (`source [file join $dir util.tcl]`): the fast pass can't resolve it, so it skips it."""

    path: str
    is_dynamic: bool = False
    line_start: int = 0


@dataclass
class RawFile:
    path: str
    functions: list[RawFunction] = field(default_factory=list)
    sources: list[RawSource] = field(default_factory=list)
    calls: list[RawCall] = field(default_factory=list)
    """The calls of the file's own code, outside any proc: what runs when the file is sourced."""
