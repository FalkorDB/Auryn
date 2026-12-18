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
- a call: a command's first word, bare or quoted, when it is a static name (no `$` variable or
  `[...]` substitution in it), with the namespace it runs in (resolution prefers `NS::NAME`). A
  `[...]` substitution anywhere in a word is a script too.
- code outside any proc is the file's own: Tcl test suites (Valkey's, Redis's) run their tests
  at the top level of a file, so the file calls what its tests call.
- `source PATH`: an include (IMPORTS), when PATH is a static word (a braced word always is).

Control structures take their scripts as braced words (`if {...} {...}`, `foreach x $l {...}`,
and a suite's own `test "name" {...}` or `start_server {...} {...}`), and a braced script looks
just like a braced list. So a braced word is read as a script, except as an argument of a built-in
that takes data or an expression (`set`, `list`, `dict`, `expr`, ...: `_DATA_COMMANDS`), where only
its `[...]` substitutions are (but `dict for/map/update/with` runs its last word as a script). A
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
    "variable", "lpop", "ledit", "lseq", "max", "min",
})

# `dict` subcommands whose last argument is a script (`dict for {k v} $d {body}`); the rest of
# `dict` takes data.
_DICT_SCRIPT_SUBCOMMANDS = frozenset({"for", "map", "update", "with"})

_BLANK = " \t\r"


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

    def _close_bracket(self, i: int, end: int) -> int:
        """The `]` closing the command substitution opened at s[i]. Its body is a script, so a `]`
        inside one of its quoted words, braced words or comments doesn't close it."""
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
                i = self._close_bracket(i, end) + 1
            elif c == '"' and word_start:
                i = self._close_quote(i, end) + 1
            else:
                i += 1
            word_start = cmd_start = False
        return end

    def _close_quote(self, i: int, end: int) -> int:
        s, i = self.s, i + 1
        while i < end:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "[":
                i = self._close_bracket(i, end) + 1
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


_STATIC_NAME = re.compile(r"^[A-Za-z_:][\w:.\-]*$")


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

    def note_call(calls: dict[tuple[str, str], RawCall], name: str, offset: int, ns: str):
        # `::name` is absolute: it never resolves in the calling namespace.
        name, ns = (name[2:], "") if name.startswith("::") else (name, ns)
        if not name or not _STATIC_NAME.match(name):
            return
        line = line_of(offset)
        call = calls.get((ns, name))
        if call is None:
            call = calls[(ns, name)] = RawCall(name=name, namespace=ns, line_start=line)
        call.lines.append(line)

    def walk(start: int, end: int, calls: dict[tuple[str, str], RawCall], ns: str):
        """Read the script in text[start:end]: calls go to `calls` (the enclosing proc's, or the
        file's), procs it defines become functions of their own."""
        for words in reader.commands(start, end):
            kind, head, off = words[0]
            name = head[2:] if head.startswith("::") else head
            if kind == "bare" and name == "proc" and len(words) >= 4:
                define_proc(words, ns, calls)
                continue
            if kind == "bare" and name == "namespace" and len(words) >= 4 and words[1][1] == "eval" \
                    and words[2][0] == "bare" and _STATIC_NAME.match(words[2][1]) and words[3][0] == "brace":
                # A relative namespace name is relative to the enclosing one; `::b` is absolute.
                inner = words[2][1]
                absolute, inner = inner.startswith("::"), inner.strip(":")
                inner = inner if absolute or not ns else f"{ns}::{inner}"
                walk(words[3][2], words[3][2] + len(words[3][1]), calls, inner)
                continue
            if kind == "bare" and name == "source" and len(words) >= 2:
                k, path, poff = words[-1]
                dynamic = k != "brace" and ("$" in path or "[" in path)  # a braced word is literal
                rf.sources.append(RawSource(path=path, is_dynamic=dynamic, line_start=line_of(poff)))
            if kind != "brace":  # `"helper" 1` calls helper too; a dynamic name fails _STATIC_NAME
                note_call(calls, head, off, ns)
            data = kind == "bare" and name in _DATA_COMMANDS
            # `dict for/map/update/with ... SCRIPT`: dict's script-taking subcommands run their last word.
            script_at = len(words) - 1 if kind == "bare" and name == "dict" and len(words) >= 4 \
                and words[1][1] in _DICT_SCRIPT_SUBCOMMANDS else -1
            for idx, (k, w, woff) in enumerate(words):
                if idx == script_at or (k == "brace" and not data):
                    walk(woff, woff + len(w), calls, ns)
                else:
                    for a, b in reader.substitutions(woff, woff + len(w)):
                        walk(a, b, calls, ns)

    def define_proc(words, ns: str, outer_calls: dict[tuple[str, str], RawCall]):
        _, name, _ = words[1]
        body_kind, body, boff = words[3]
        # A literal name may be bare, braced or quoted (`proc {helper} ...`, `proc "helper" ...`).
        if not _STATIC_NAME.match(name.lstrip(":")):
            return
        qual = name[2:] if name.startswith("::") else (f"{ns}::{name}" if ns else name)
        # The body runs in the proc's own namespace (`proc ns::run` runs in `ns`).
        body_ns = qual.rsplit("::", 1)[0] if "::" in qual else ""
        calls: dict[tuple[str, str], RawCall] = {}
        if body_kind != "brace":
            # An unbraced body's substitutions run once, when `proc` itself runs: the enclosing
            # code's calls. Its text is still the proc's script (`proc p {} helper`).
            for a, b in reader.substitutions(boff, boff + len(body)):
                walk(a, b, outer_calls, ns)
        walk(boff, boff + len(body), calls, body_ns)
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

    top: dict[tuple[str, str], RawCall] = {}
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
