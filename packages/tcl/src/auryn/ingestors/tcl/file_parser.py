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
positions (`_control_positions`); `eval`, `uplevel`, `after` and `namespace eval` concatenate
their script words into one script, `switch` runs its branch bodies (not its patterns) and
`tailcall` its first word. A
list passed to any other command (a test's braced name, a helper's list argument) still reads as a
script: an over-approximation that adds edges (to a project proc whose name it happens to start
with, or to an external-command placeholder), never one that loses one. A proc defined there is
`speculative`: it doesn't shadow another file's proc of that name for its own file's calls.

Line numbers are 1-based (matching the other ingestors)."""

from __future__ import annotations

import bisect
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

    def _eol_cont(self, i: int, end: int) -> int:
        s = self.s
        if s[i] == "\\":
            if i + 2 < end and s[i + 1] == "\r" and s[i + 2] == "\n":
                return 3
            if i + 1 < end and s[i + 1] == "\n":
                return 2
        return 0

    def commands(self, start: int = 0, end: int | None = None):
        """Yield (words, line offsets) for every command of s[start:end]: each word as
        (kind, text, start offset), kind one of "brace" | "quote" | "bare"."""
        s, i = self.s, start
        end = self.n if end is None else end
        while i < end:
            # skip blanks, newlines and `;` between commands
            while i < end:
                if s[i] in _BLANK or s[i] in "\n;":
                    i += 1
                elif cont := self._eol_cont(i, end):
                    i += cont
                else:
                    break
            if i >= end:
                break
            if s[i] == "#":  # a comment, to the end of the line (a backslash-newline continues it)
                while i < end and s[i] != "\n":
                    cont = self._eol_cont(i, end)
                    i += cont if cont else (2 if s[i] == "\\" else 1)
                continue
            words = []
            while i < end and s[i] not in "\n;":
                if s[i] in _BLANK:
                    i += 1
                    continue
                if cont := self._eol_cont(i, end):
                    i += cont
                    continue
                expanded = False
                if (
                    s.startswith("{*}", i)
                    and i + 3 < end
                    and s[i + 3] not in _BLANK + "\n;"
                    and not self._eol_cont(i + 3, end)
                ):
                    expanded = True
                    i += 3  # argument expansion: the word follows
                w0 = i
                if s[i] == "{":
                    j = self._close_brace(i, end)
                    kind, wtext, wstart = "brace", s[i + 1:j], i + 1
                    i = j + 1
                elif s[i] == '"':
                    j = self._close_quote(i, end)
                    kind, wtext, wstart = "quote", s[i + 1:j], i + 1
                    i = j + 1
                else:
                    j = self._bare_end(i, end)
                    kind, wtext, wstart = "bare", s[i:j], w0
                    i = j
                elems = self.list_words(wstart, wstart + len(wtext)) if expanded and _static(kind, wtext) is not None else None
                if elems is not None and not any(k != "brace" and "\\" in t for k, t, _ in elems):
                    # a static list's elements are literal values: no substitution runs in them, so
                    # one that looks like one (`[helper]`, `$x`) is kept as a braced word. A list
                    # with a backslash escape outside braces (decoded by the list) isn't expanded.
                    words.extend(("bare" if k != "brace" and _static("bare", t) is not None else "brace", t, o)
                                 for k, t, o in elems)
                else:
                    words.append((kind, wtext, wstart))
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
                    cont = self._eol_cont(i, end)
                    i += cont if cont else (2 if s[i] == "\\" else 1)
                continue
            if cont := self._eol_cont(i, end):
                word_start = True
                i += cont
                continue
            if c == "\\":
                i += 2
            elif c == "{" and word_start:  # a braced word holds its brackets literally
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
            if self._eol_cont(i, end):  # a backslash-newline is a blank: the word ends
                return i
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

    def list_words(self, start: int, end: int):
        """The elements of the Tcl list in s[start:end], as (kind, text, start offset): words
        separated by any whitespace, newlines included."""
        s, i, out = self.s, start, []
        while i < end:
            c = s[i]
            if c in _BLANK or c == "\n":
                i += 1
            elif cont := self._eol_cont(i, end):
                i += cont
            elif c == "{":
                j = self._close_brace(i, end)
                out.append(("brace", s[i + 1:j], i + 1))
                i = j + 1
            elif c == '"':
                j = self._close_quote(i, end)
                out.append(("quote", s[i + 1:j], i + 1))
                i = j + 1
            else:
                j = i
                while j < end and s[j] not in _BLANK and s[j] != "\n" and not self._eol_cont(j, end):
                    j += 2 if s[j] == "\\" else 1
                out.append(("bare", s[i:j], i))
                i = j
        return out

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


def _control_positions(name: str, words) -> tuple[set[int], set[int], int | None]:
    """(scripts, expressions, tail): where a built-in takes a script or a command prefix among its
    words -- read even when the word isn't braced (`catch helper`; a braced word of a non-data
    command reads as a script anyway) -- where it takes an expression (`if {$x > 0}`), of which
    only the `[...]` substitutions run, so `if {ready}` is no call to `ready`, and the index from
    which its words are concatenated into one script (`eval`, `uplevel`, `after`), or None."""
    n = len(words)
    lit = [_static(k, w) for k, w, _ in words]
    if name == "dict":  # `dict for/map/update/with ... SCRIPT`
        return ({n - 1} if n >= 4 and lit[1] in _DICT_SCRIPT_SUBCOMMANDS else set()), set(), None
    if name == "lsort":  # `lsort -command CMD list`
        return {i + 1 for i in range(1, n - 1) if lit[i] == "-command"}, set(), None
    if name in ("catch", "time", "tailcall"):  # `tailcall CMD ?arg ...?`: CMD is a call
        return {1}, set(), None
    if name == "coroutine":  # `coroutine NAME CMD ?arg ...?`
        return ({2} if n >= 3 else set()), set(), None
    if name == "fileevent":  # `fileevent CHANNEL EVENT ?SCRIPT?`
        return ({3} if n >= 4 else set()), set(), None
    if name == "try":  # `try BODY ?on CODE VARLIST BODY ...? ?trap PAT VARLIST BODY ...? ?finally BODY?`
        scripts = {1} if n >= 2 else set()
        exprs: set[int] = set()
        i = 2
        while i < n:
            if lit[i] in ("on", "trap"):
                if i + 3 < n:
                    if lit[i + 3] != "-":  # `-` (or `{-}`): falls through to the next handler's body
                        scripts.add(i + 3)
                    i += 4
                else:
                    break
            elif lit[i] == "finally":
                if i + 1 < n:
                    scripts.add(i + 1)
                break
            else:
                break
        return scripts, exprs, None
    if name == "eval":
        return set(), set(), 1
    if name == "uplevel":
        return set(), set(), 2 if n > 2 and re.fullmatch(r"#?\d+", lit[1] or "") else 1
    if name == "after":  # `after MS|idle SCRIPT...` (not cancel/info); a `$delay` is a delay too
        delay = lit[1] if n > 2 else "cancel"
        return set(), set(), 2 if delay is None or delay == "idle" or delay.isdigit() else None
    if name == "switch":  # `switch ?opts? STRING PAT BODY ...` (the one-list form: walk())
        i = 1
        while i < n - 2 and (lit[i] or "").startswith("-"):
            if lit[i] == "--":
                i += 1
                break
            i += 2 if lit[i] in ("-matchvar", "-indexvar") else 1
        return set(range(i + 2, n, 2)) if n - i > 2 else {-i}, set(), None
    if name in ("foreach", "lmap"):
        return {n - 1}, set(), None
    if name == "while":
        return {2}, {1}, None
    if name == "for":
        return {1, 3, 4}, {2}, None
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
        return scripts, exprs, None
    return set(), set(), None


class _Src:
    """The text a script is read from: the file itself, or a script Tcl builds by concatenating
    static words (`eval a {b c}`), each offset of which maps back to its word's own line."""

    def __init__(self, text: str, line):
        self.reader, self.text, self.line = _Reader(text), text, line


def parse_file(path: str) -> RawFile:
    return parse_source(Path(path).read_bytes(), path)


def parse_source(source: bytes, path_label: str) -> RawFile:
    text = source.decode("utf-8", "replace")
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

    main = _Src(text, line_of)
    # literal argument words that may hand on a proc of this file, read once every proc is known:
    # (the calls they'd join, the word, its namespace, its source)
    pending_refs: list[tuple[dict, tuple, str, _Src]] = []
    proc_calls: list[tuple[dict, RawFunction]] = []  # each proc's calls, for the references added last

    def note_call(calls: dict[tuple, RawCall], name: str, line: int, ns: str, reference: bool = False):
        # `::name` is rooted: it never resolves in the calling namespace, nor by a namespace tail.
        rooted = name.startswith("::")
        name, ns = (name[2:], "") if rooted else (name, ns)
        if not name:
            return
        key = (ns, name, rooted, True) if reference else (ns, name, rooted)
        call = calls.get(key)
        if call is None:
            call = calls[key] = RawCall(name=name, namespace=ns, rooted=rooted, line_start=line, reference=reference)
        call.lines.append(line)

    def note_refs(src: _Src, word, calls, ns: str):
        """Keep a literal argument word for `bind_refs`: it may name a proc handed on as a value."""
        k, w, _ = word
        if _static(k, w) is not None:
            pending_refs.append((calls, word, ns, src))

    def bind_refs():
        """The procs of this file the kept words name -- the word, or each element of the Tcl list it
        is (`{test_a {test_b}}`) -- as references of the code holding them (RawCall.reference)."""
        own = {fn.name for fn in rf.functions}
        if not own:
            return
        tails = {n.rsplit("::", 1)[-1] for n in own}

        def owned(el: str, ns: str) -> bool:
            if el.startswith("::"):
                return el[2:] in own
            return el in own or bool(ns) and f"{ns}::{el}" in own

        for calls, (k, w, woff), ns, src in pending_refs:
            if owned(w, ns):  # the whole word (`set cb {run one}` for `proc {run one}`)
                note_call(calls, w, src.line(woff), ns, reference=True)
            if not any(x.strip('{}"').rsplit("::", 1)[-1] in tails for x in w.split()):
                continue  # (the common case: no element can name one)
            for ek, el, eoff in src.reader.list_words(woff, woff + len(w)):
                if _static(ek, el) is not None and owned(el, ns):
                    note_call(calls, el, src.line(eoff), ns, reference=True)

    def subst(src: _Src, word, calls, ns: str, depth: int, spec: bool):
        """Read the `[...]` substitutions of a word: they run in the enclosing scope."""
        _, w, woff = word
        for a, b in src.reader.substitutions(woff, woff + len(w)):
            walk(src, a, b, calls, ns, depth + 1, spec)

    def walk_concat(src: _Src, ws, calls, ns: str, inner_ns: str, depth: int, spec: bool):
        """Read words Tcl concatenates (with blanks) into one script, run in `inner_ns`: when all
        are static, the script they make (`eval {set x 1;} helper` runs `helper`); otherwise each
        static word as a script (an over-approximation) and the others' substitutions."""
        lits = [_static(k, w) for k, w, _ in ws]
        if len(ws) > 1 and all(lit is not None for lit in lits):
            frags: list[tuple[int, str]] = []
            for (_, _, woff), lit in zip(ws, lits):
                assert lit is not None
                lead = len(lit) - len(lit.lstrip(_BLANK))
                body = lit[lead:].rstrip(_BLANK)
                if len(body) < len(lit) - lead and (len(body) - len(body.rstrip("\\"))) % 2:
                    body = lit[lead:lead + len(body) + 1]  # an escaped blank stays (Tcl's concat)
                trimmed = body
                if not trimmed:
                    continue
                frags.append((woff + lead, trimmed))
            if not frags:
                return
            joined = " ".join(trimmed for _, trimmed in frags)
            starts, at = [], 0  # each fragment's offset in `joined`, mapped back to its own word
            for _, trimmed in frags:
                starts.append(at)
                at += len(trimmed) + 1

            def line_of(o: int) -> int:
                i = bisect.bisect_right(starts, o) - 1
                foff, trimmed = frags[i]
                return src.line(foff + min(o - starts[i], max(len(trimmed) - 1, 0)))

            walk(_Src(joined, line_of), 0, len(joined), calls, inner_ns, depth + 1, spec)
            return
        for (k, w, woff), lit in zip(ws, lits):
            if lit is not None:
                walk(src, woff, woff + len(w), calls, inner_ns, depth + 1, spec)
            else:  # a script built by substitution: only the substitutions run here
                subst(src, (k, w, woff), calls, ns, depth, spec)

    def walk(src: _Src, start: int, end: int, calls: dict[tuple[str, str, bool], RawCall], ns: str,
             depth: int = 0, spec: bool = False):
        """Read the script in src.text[start:end]: calls go to `calls` (the enclosing proc's, or the
        file's), procs it defines become functions of their own. `spec`: the script is a braced
        argument of a command not known to run it (`test "x" {...}`, or a list passed as data)."""
        if depth > _MAX_NESTING:
            return
        for words in src.reader.commands(start, end):
            kind, head, off = words[0]
            head_lit = _static(kind, head)
            name = head_lit[2:] if head_lit and head_lit.startswith("::") else head_lit
            if name == "proc" and len(words) >= 4:
                define_proc(src, words, ns, calls, depth, spec)
                continue
            if name == "namespace" and len(words) >= 4 and _static(*words[1][:2]) == "eval" \
                    and _static(*words[2][:2]):
                # A relative namespace name is relative to the enclosing one; `::b` is absolute.
                inner = _static(*words[2][:2])
                absolute, inner = inner.startswith("::"), inner.strip(":")
                inner = inner if absolute or not ns else f"{ns}::{inner}"
                walk_concat(src, words[3:], calls, ns, inner, depth, spec)
                continue
            if name == "source" and len(words) >= 2:
                k, path, poff = words[-1]
                rf.sources.append(RawSource(path=path, is_dynamic=_static(k, path) is None, line_start=src.line(poff)))
            if head_lit is not None:  # a dynamic name (`$cmd`, `[get]`) is no static call
                note_call(calls, head_lit, src.line(off), ns)
            # try: only its bodies are scripts; a pattern, a variable list or `-` is data
            data = name in _DATA_COMMANDS or name in ("switch", "try")
            scripts, exprs, tail = _control_positions(name, words) if name else (set(), set(), None)
            if name == "switch" and min(scripts) < 0:  # `switch ?opts? STRING {PAT BODY ...}`
                k, w, woff = words[-1]
                if _static(k, w) is not None:
                    for body in src.reader.list_words(woff, woff + len(w))[1::2]:
                        if body[1] != "-" and (_static(*body[:2]) is not None or body[0] == "quote"):
                            walk(src, body[2], body[2] + len(body[1]), calls, ns, depth + 1, spec)
            # `subst -nocommands {[x]}` runs no command.
            subst_cmds = name != "subst" or all(_static(k, w) != "-nocommands" for k, w, _ in words[1:-1])
            for idx, (k, w, woff) in enumerate(words[:tail]):
                if (
                    idx in scripts
                    and (_static(k, w) is not None or (name == "switch" and k == "quote"))
                    and not (name == "switch" and w == "-")
                ):
                    if _static(k, w) is None:  # a quoted body: its substitutions run first, as it's built
                        subst(src, (k, w, woff), calls, ns, depth, spec)
                    walk(src, woff, woff + len(w), calls, ns, depth + 1, spec)
                elif k == "brace" and idx and not data and idx not in exprs:
                    walk(src, woff, woff + len(w), calls, ns, depth + 1, True)
                elif k != "brace" or idx in exprs or (name in _SUBST_BRACED and subst_cmds):
                    # braces are literal, but not in `expr {[x]}`
                    subst(src, (k, w, woff), calls, ns, depth, spec)
                    if idx and idx not in exprs:
                        note_refs(src, (k, w, woff), calls, ns)
                elif idx:  # a braced data word (`set procs {test_a test_b}`)
                    note_refs(src, (k, w, woff), calls, ns)
            if tail is not None and tail < len(words):
                walk_concat(src, words[tail:], calls, ns, ns, depth, spec)

    def define_proc(src: _Src, words, ns: str, outer_calls: dict[tuple[str, str, bool], RawCall],
                    depth: int, spec: bool):
        # The name and formals are words of the `proc` command: their substitutions run when it does.
        for word in words[1:3]:
            if word[0] != "brace":
                subst(src, word, outer_calls, ns, depth, spec)
        name = _static(*words[1][:2])
        body_kind, body, boff = words[3]
        # A literal name may be bare, braced or quoted (`proc {helper} ...`, `proc "helper" ...`).
        if not name or not name.strip(":"):
            # A name built at run time: no proc to attach the body to, so its calls are the
            # defining scope's (the code that makes the proc is the likeliest to call it).
            if _static(body_kind, body) is not None:
                walk(src, boff, boff + len(body), outer_calls, ns, depth + 1, spec)
            else:
                subst(src, words[3], outer_calls, ns, depth, spec)
            return
        qual = name[2:] if name.startswith("::") else (f"{ns}::{name}" if ns else name)
        # The body runs in the proc's own namespace (`proc ns::run` runs in `ns`).
        body_ns = qual.rsplit("::", 1)[0] if "::" in qual else ""
        calls: dict[tuple[str, str, bool], RawCall] = {}
        if _static(body_kind, body) is not None:
            walk(src, boff, boff + len(body), calls, body_ns, depth + 1, spec)
        else:
            # A body built by substitution (`proc p {} [make_body]`): its substitutions run once,
            # when `proc` itself runs -- the enclosing code's calls; the script they build is unknown.
            subst(src, words[3], outer_calls, ns, depth, spec)
        start = words[0][2] - (words[0][0] != "bare")  # a quoted or braced `proc` keeps its delimiter
        stop = boff + len(body) + (1 if body_kind != "bare" else 0)
        rf.functions.append(RawFunction(
            name=qual,
            calls=[],
            source=src.text[start:stop],
            doc=_leading_comment(src.text, start),
            line_start=src.line(start),
            line_end=src.line(max(start, stop - 1)),
            speculative=spec,
        ))
        proc_calls.append((calls, rf.functions[-1]))

    top: dict[tuple, RawCall] = {}
    walk(main, 0, len(text), top, "")
    bind_refs()
    rf.calls = list(top.values())
    for calls, fn in proc_calls:
        fn.calls = list(calls.values())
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
