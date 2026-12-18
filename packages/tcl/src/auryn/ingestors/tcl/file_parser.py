"""parse_file(path) -> RawFile: the parallelizable phase-1 unit (pure function, no shared state,
safe under a ProcessPoolExecutor; only picklable raw_model dataclasses are returned).
parse_source(source, path_label) holds the logic and takes raw bytes, so a git blob can be parsed
without touching disk.

A small dependency-free Tcl reader (no tree-sitter grammar for Tcl is published on PyPI). Tcl's
syntax is a dozen rules (Tcl(n), "the dodekalogue"), and the graph needs only its command
structure, so the reader implements just those rules:

- a script is commands separated by newlines or `;`; a `#` where a command starts is a comment
  to the end of the line (a backslash-newline continues it);
- a command is words separated by blanks; a backslash-newline is a blank;
- a word in braces runs to the matching close brace (nested braces count, backslash-escaped
  ones don't) and is taken literally; a word in double quotes runs to the next unescaped quote;
  any other word runs to the next blank, newline or `;`; brackets (`[...]`, a command
  substitution) nest inside a quoted or bare word, blanks included; `{*}` before a word is
  argument expansion and is skipped.

What it reads off that structure:

- `proc NAME ARGS BODY`: a Function; its body is a script, and the commands in it are its calls.
  Inside `namespace eval NS {...}` the name is `NS::NAME` (a relative NS nests in the enclosing
  namespace; `::NS` is absolute), and the body runs in the proc's own namespace.
- a call: a command's first word when it is static (braced, or with no `$` variable, `[...]`
  substitution or backslash escape in it -- any string, `+` included: Tcl names are arbitrary),
  with the namespace it runs in (resolution prefers `NS::NAME`) and whether it is rooted (`::x`).
  A `[...]` substitution anywhere in a non-braced word is a script too. `proc`, `namespace eval`
  and `source` are recognized by the same static-word test, whatever their delimiters.
- code outside any proc is the file's own: Tcl test suites (Valkey's, Redis's) run their tests
  at the top level of a file, so the file calls what its tests call.
- `source PATH`: an include (IMPORTS), when PATH is a static word (a braced word always is).
- nesting deeper than `_MAX_NESTING` (scripts in scripts, or `[...]` in `[...]`) is not read: a
  fixed bound, so the result never depends on the Python stack the parse happens to run on.

Control structures take their scripts as braced words (`if {...} {...}`, `foreach x $l {...}`,
and a suite's own `test "name" {...}` or `start_server {...} {...}`), and a braced script looks
just like a braced list. So a braced word is read as a script, except as an argument of a built-in
that takes data or an expression (`set`, `list`, `dict`, `expr`, ...: `_DATA_COMMANDS`), whose braced
words are literal (only `expr` and `subst` run the `[...]` in them) -- but `dict for/map/update/with`
runs its last word as a script, and `lsort -command` its callback. A static script given unbraced
(`catch helper`, `after 100 tick`, `if {$x} "helper"`) is read too, at the built-ins' script
positions (`_control_positions`). A
list passed to any other command (a test's braced name, a helper's list argument) still reads as a
script: an over-approximation that adds edges (to a project proc whose name it happens to start
with, or to an external-command placeholder), never one that loses one.

Line numbers are 1-based (matching the other ingestors)."""

from __future__ import annotations

import re
from pathlib import Path

from auryn.ingestors.tcl.raw_model import RawCall, RawFile, RawFunction, RawSource

# Tcl's built-in commands (and Tcl 8.6's ensemble commands, and the common Tclx/Tcllib ones): a
# call to one of these gets no CALLS edge unless the project defines a proc of that name (Tcl lets a
# script replace a built-in) -- resolution.py decides, after it sees every file. `source` and `proc`
# are handled apart (an include and a definition).
BUILTIN_COMMANDS = frozenset({
    "after", "append", "apply", "array", "binary", "break", "catch", "cd", "chan", "clock", "close",
    "concat", "continue", "coroutine", "dict", "encoding", "eof", "error", "eval", "exec", "exit",
    "expr", "fblocked", "fconfigure", "fcopy", "file", "fileevent", "flush", "for", "foreach",
    "format", "gets", "glob", "global", "if", "incr", "info", "interp", "join", "lappend",
    "lassign", "lindex", "linsert", "list", "llength", "lmap", "load", "lrange", "lrepeat",
    "lreplace", "lreverse", "lsearch", "lset", "lsort", "namespace", "open", "package", "pid",
    "proc", "puts", "pwd", "read", "regexp", "regsub", "rename", "return", "scan", "seek", "set",
    "socket", "source", "split", "string", "subst", "switch", "tailcall", "tell", "throw", "time",
    "trace", "try", "unload", "unset", "update", "uplevel", "upvar", "variable", "vwait", "while",
    "yield", "yieldto", "zlib", "else", "elseif", "then", "default", "auto_load", "auto_import",
    "lpop", "ledit", "lseq", "max", "min", "kill", "wait", "fork", "signal", "sleep", "lcontain",
})

# Built-ins whose braced arguments are data or expressions, never scripts: their braced words are
# searched for `[...]` substitutions (which run: `expr {[llength $l] > 0}`) but not read as
# commands, so a literal list (`set l {foo bar}`) doesn't read as a call to `foo`. Script-taking
# built-ins (`if`, `foreach`, `catch`, `eval`, ...) and every other command keep the script reading.
_DATA_COMMANDS = frozenset({
    "append", "array", "binary", "clock", "concat", "dict", "encoding", "error", "expr", "format",
    "global", "incr", "info", "join", "lappend", "lassign", "lindex", "linsert", "list", "llength",
    "lrange", "lrepeat", "lreplace", "lreverse", "lsearch", "lset", "lsort", "puts", "regexp",
    "regsub", "return", "scan", "set", "split", "string", "subst", "throw", "unset", "upvar",
    "variable", "lpop", "ledit", "lseq", "max", "min", "source",
})

# The data built-ins that do run the `[...]` substitutions in their braced words.
_SUBST_BRACED = frozenset({"expr", "subst"})

# `dict` subcommands whose last argument is a script (`dict for {k v} $d {body}`); the rest of
# `dict` takes data.
_DICT_SCRIPT_SUBCOMMANDS = frozenset({"for", "map", "update", "with"})

_BLANK = " \t\r"

# How deep scripts and `[...]` substitutions are read into each other. Real code nests a handful of
# levels; the bound keeps a pathological file from exhausting the Python stack, and being fixed, it
# reads a file identically in a full ingest and an incremental one.
_MAX_NESTING = 64


class _Reader:
    """Tcl words and commands over one script's text (a whole file, or a braced body)."""

    def __init__(self, text: str):
        self.s = text
        self.n = len(text)

    def commands(self, start: int = 0, end: int | None = None):
        """Yield (words, line offsets) for every command of s[start:end]: each word as
        (kind, text, start offset), kind one of "brace" | "quote" | "bare"."""
        s, i = self.s, start
        end = self.n if end is None else end
        while i < end:
            # skip blanks, newlines and `;` between commands
            while i < end and (s[i] in _BLANK or s[i] in "\n;" or (s[i] == "\\" and i + 1 < end and s[i + 1] == "\n")):
                i += 2 if s[i] == "\\" else 1
            if i >= end:
                break
            if s[i] == "#":  # a comment, to the end of the line (a backslash-newline continues it)
                while i < end and s[i] != "\n":
                    i += 2 if s[i] == "\\" else 1
                continue
            words = []
            while i < end and s[i] not in "\n;":
                if s[i] in _BLANK or (s[i] == "\\" and i + 1 < end and s[i + 1] == "\n"):
                    i += 2 if s[i] == "\\" else 1
                    continue
                if s.startswith("{*}", i) and i + 3 < end and s[i + 3] not in _BLANK + "\n;":
                    i += 3  # argument expansion: the word follows
                w0 = i
                if s[i] == "{":
                    j = self._close_brace(i, end)
                    words.append(("brace", s[i + 1:j], i + 1))
                    i = j + 1
                elif s[i] == '"':
                    j = self._close_quote(i, end)
                    words.append(("quote", s[i + 1:j], i + 1))
                    i = j + 1
                else:
                    j = self._bare_end(i, end)
                    words.append(("bare", s[i:j], w0))
                    i = j
            if words:
                yield words
            i += 1

    def _close_brace(self, i: int, end: int) -> int:
        depth, s = 0, self.s
        while i < end:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return end  # unbalanced: the rest of the script

    def _close_bracket(self, i: int, end: int, depth: int = 0) -> int:
        """The `]` closing the command substitution opened at s[i]. Its body is a script, so a `]`
        inside one of its quoted words, braced words or comments doesn't close it. Past
        `_MAX_NESTING` levels the substitution runs to the end (as an unbalanced one does)."""
        if depth > _MAX_NESTING:
            return end
        s, i = self.s, i + 1
        word_start = cmd_start = True
        while i < end:
            c = s[i]
            if c == "]":
                return i
            if c in _BLANK or c in "\n;":
                word_start, cmd_start = True, cmd_start or c in "\n;"
                i += 1
                continue
            if c == "#" and cmd_start:  # a comment, to the end of the line
                while i < end and s[i] != "\n":
                    i += 2 if s[i] == "\\" else 1
                continue
            if c == "\\":
                i += 2
            elif c == "{":  # braces inside a substitution hold their brackets literally
                i = self._close_brace(i, end) + 1
            elif c == "[":
                i = self._close_bracket(i, end, depth + 1) + 1
            elif c == '"' and word_start:
                i = self._close_quote(i, end, depth + 1) + 1
            else:
                i += 1
            word_start = cmd_start = False
        return end

    def _close_quote(self, i: int, end: int, depth: int = 0) -> int:
        s, i = self.s, i + 1
        while i < end:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "[":
                i = self._close_bracket(i, end, depth + 1) + 1
                continue
            if c == '"':
                return i
            i += 1
        return end

    def _bare_end(self, i: int, end: int) -> int:
        s = self.s
        while i < end:
            c = s[i]
            if c == "\\":
                if i + 1 < end and s[i + 1] == "\n":  # a backslash-newline is a blank: the word ends
                    return i
                i += 2
                continue
            if c == "[":
                i = self._close_bracket(i, end) + 1
                continue
            if c in _BLANK or c in "\n;":
                return i
            i += 1
        return end

    def substitutions(self, start: int, end: int):
        """(start, end) of every top-level `[...]` command substitution in s[start:end] (a quoted
        or bare word's text)."""
        s, i = self.s, start
        while i < end:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "[":
                j = self._close_bracket(i, end)
                yield i + 1, j
                i = j + 1
                continue
            i += 1


def _static(kind: str, text: str) -> str | None:
    """A word's literal value when it needs no substitution (a braced word, or one with no `$`,
    `[` or backslash), else None."""
    if kind == "brace" or not any(c in text for c in "$[\\"):
        return text
    return None


def _control_positions(name: str, words) -> tuple[set[int], set[int]]:
    """(scripts, expressions): where a built-in takes a script or a command prefix among its words
    -- read even when the word isn't braced (`catch helper`; a braced word of a non-data command
    reads as a script anyway) -- and where it takes an expression (`if {$x > 0}`), of which only
    the `[...]` substitutions run, so `if {ready}` is no call to `ready`."""
    n = len(words)
    lit = [_static(k, w) for k, w, _ in words]
    if name == "dict":  # `dict for/map/update/with ... SCRIPT`
        return ({n - 1} if n >= 4 and lit[1] in _DICT_SCRIPT_SUBCOMMANDS else set()), set()
    if name == "lsort":  # `lsort -command CMD list`
        return {i + 1 for i in range(1, n - 1) if lit[i] == "-command"}, set()
    if name in ("catch", "eval", "time"):
        return {1}, set()
    if name == "uplevel":
        return {2 if n > 2 and re.fullmatch(r"#?\d+", lit[1] or "") else 1}, set()
    if name == "after":  # `after MS|idle SCRIPT...` (not cancel/info)
        return ({2} if n > 2 and (lit[1] == "idle" or (lit[1] or "").isdigit()) else set()), set()
    if name in ("foreach", "lmap"):
        return {n - 1}, set()
    if name == "while":
        return {2}, {1}
    if name == "for":
        return {1, 3, 4}, {2}
    if name == "if":  # if COND ?then? BODY ?elseif COND ?then? BODY ...? ?else? ?BODY?
        scripts, exprs, i = set(), {1}, 2
        while i < n:
            if lit[i] == "then":
                i += 1
            scripts.add(i)
            i += 1
            if i < n and lit[i] == "elseif":
                exprs.add(i + 1)
                i += 2
            elif i < n and lit[i] == "else":
                scripts.add(i + 1)
                break
            elif i < n:  # an implicit else
                scripts.add(i)
                break
        return scripts, exprs
    return set(), set()


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    text = source.decode("utf-8", "replace")
    reader = _Reader(text)
    rf = RawFile(path=path_label)
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line_of(offset: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    def note_call(calls: dict[tuple[str, str, bool], RawCall], name: str, offset: int, ns: str):
        # `::name` is rooted: it never resolves in the calling namespace, nor by a namespace tail.
        rooted = name.startswith("::")
        name, ns = (name[2:], "") if rooted else (name, ns)
        if not name:
            return
        line = line_of(offset)
        call = calls.get((ns, name, rooted))
        if call is None:
            call = calls[(ns, name, rooted)] = RawCall(name=name, namespace=ns, rooted=rooted, line_start=line)
        call.lines.append(line)

    def walk(start: int, end: int, calls: dict[tuple[str, str, bool], RawCall], ns: str, depth: int = 0):
        """Read the script in text[start:end]: calls go to `calls` (the enclosing proc's, or the
        file's), procs it defines become functions of their own."""
        if depth > _MAX_NESTING:
            return
        for words in reader.commands(start, end):
            kind, head, off = words[0]
            head_lit = _static(kind, head)
            name = head_lit[2:] if head_lit and head_lit.startswith("::") else head_lit
            if name == "proc" and len(words) >= 4:
                define_proc(words, ns, calls, depth)
                continue
            if name == "namespace" and len(words) >= 4 and _static(*words[1][:2]) == "eval" \
                    and _static(*words[2][:2]):
                # A relative namespace name is relative to the enclosing one; `::b` is absolute.
                inner = _static(*words[2][:2])
                absolute, inner = inner.startswith("::"), inner.strip(":")
                inner = inner if absolute or not ns else f"{ns}::{inner}"
                k, w, woff = words[3]
                if _static(k, w) is not None:
                    walk(woff, woff + len(w), calls, inner, depth + 1)
                else:  # a script built by substitution: only the substitutions run here
                    for a, b in reader.substitutions(woff, woff + len(w)):
                        walk(a, b, calls, ns, depth + 1)
                continue
            if name == "source" and len(words) >= 2:
                k, path, poff = words[-1]
                rf.sources.append(RawSource(path=path, is_dynamic=_static(k, path) is None, line_start=line_of(poff)))
            if head_lit is not None:  # a dynamic name (`$cmd`, `[get]`) is no static call
                note_call(calls, head_lit, off, ns)
            data = name in _DATA_COMMANDS
            scripts, exprs = _control_positions(name, words) if name else (set(), set())
            for idx, (k, w, woff) in enumerate(words):
                if (idx in scripts and _static(k, w) is not None) or \
                        (k == "brace" and idx and not data and idx not in exprs):
                    walk(woff, woff + len(w), calls, ns, depth + 1)
                elif k != "brace" or name in _SUBST_BRACED or idx in exprs:  # braces are literal, but not in `expr {[x]}`
                    for a, b in reader.substitutions(woff, woff + len(w)):
                        walk(a, b, calls, ns, depth + 1)

    def define_proc(words, ns: str, outer_calls: dict[tuple[str, str, bool], RawCall], depth: int):
        name = _static(*words[1][:2])
        body_kind, body, boff = words[3]
        # A literal name may be bare, braced or quoted (`proc {helper} ...`, `proc "helper" ...`).
        if not name or not name.strip(":"):
            return
        qual = name[2:] if name.startswith("::") else (f"{ns}::{name}" if ns else name)
        # The body runs in the proc's own namespace (`proc ns::run` runs in `ns`).
        body_ns = qual.rsplit("::", 1)[0] if "::" in qual else ""
        calls: dict[tuple[str, str, bool], RawCall] = {}
        if _static(body_kind, body) is not None:
            walk(boff, boff + len(body), calls, body_ns, depth + 1)
        else:
            # A body built by substitution (`proc p {} [make_body]`): its substitutions run once,
            # when `proc` itself runs -- the enclosing code's calls; the script they build is unknown.
            for a, b in reader.substitutions(boff, boff + len(body)):
                walk(a, b, outer_calls, ns, depth + 1)
        start = words[0][2]
        stop = boff + len(body) + (1 if body_kind != "bare" else 0)
        rf.functions.append(RawFunction(
            name=qual,
            calls=list(calls.values()),
            source=text[start:stop],
            doc=_leading_comment(text, start),
            line_start=line_of(start),
            line_end=line_of(max(start, stop - 1)),
        ))

    top: dict[tuple[str, str, bool], RawCall] = {}
    walk(0, len(text), top, "")
    rf.calls = list(top.values())
    return rf


def _leading_comment(text: str, start: int) -> str:
    """The `#` comment lines directly above a definition, without their `#`."""
    line_begin = text.rfind("\n", 0, start) + 1
    out: list[str] = []
    pos = line_begin - 1
    while pos > 0:
        prev_begin = text.rfind("\n", 0, pos) + 1
        line = text[prev_begin:pos].strip()
        if not line.startswith("#"):
            break
        out.append(line.lstrip("#").strip())
        pos = prev_begin - 1
    return "\n".join(reversed(out)).strip()
