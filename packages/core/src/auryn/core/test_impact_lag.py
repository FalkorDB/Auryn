"""Test impact when the coverage lags the change's base (`tests-for --own-changes`).

The coverage is of one commit (C), the change is base..head, and C isn't the base: on a pull
request, the default branch moved on while its coverage was still being recorded. Counting the
change from C (`tests-for`'s default) also counts every change the base branch took since C, and
with them its lockfiles, workflows and the other pull requests' code: the whole suite runs for files
the pull request never touched.

Those changes were tested where they landed. What they can still do to this change's selection is
make the coverage say less than the code now does: a test's run at the base differs from its
recorded run only from the first function it enters that changed between C and the base (or when
the test itself changed). So a test outside the change's own selection can reach the change's code
only through such a function. `lagging_tests` takes the tests C..base selects and keeps those where
that function can reach this change's code:

  * over CALLS, any number of hops back from a function the change touches; or
  * by name: its code (its file's, when the graph may not hold the head's lines) names a function
    the change touches, one it deletes or renames (no graph synced to the change holds it), a file
    it touches, or a function that reaches its code over CALLS and that no other function is named
    like -- a call through a value or a fixture the fast pass couldn't resolve is still written by
    name. A name many functions share (`run`, `get`) would match nearly any code: it is left to CALLS.
  * a function the base branch deleted reaches nothing: no test runs it there.

A test whose selection names no function or file it could be traced to is kept: never fewer tests
than are needed, only fewer than everything the base branch changed. The selection of base..head
itself is unchanged, and the files C..base changes never ask for the whole suite.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Iterable

from auryn.core.coverage_graph import COVERS, Span, _chunks, in_project

# CALLS hops walked back from the change's functions; past it (or past _MAX_REACH functions) every
# function the base branch changed counts as reaching the change
_MAX_DEPTH = 64
_MAX_REACH = 50_000
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# what a test's selection reason names: a function (by name) or a file (by path)
_REASON_WORDS = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# a reason naming code outside any function of a file (`path:line outside any function...`, `path:line
# is set up once...`)
_OUTSIDE = re.compile(r"^(.+?):\d+ (?:outside any function|is set up once)")
# the reasons that say the test itself changed or is new: its own code is the change
_OWN = ("changed test", "new test")
# a name a removed line defines or calls (`def f(`, `f(`): what code may still name the change by
# when the graph, synced past it, no longer holds the function (deleted or renamed)
_REMOVED_NAME = re.compile(r"(?:\b(?:def|class|func|fn|function|sub|proc|struct|interface|trait|enum)\s+"
                           r"([A-Za-z_][A-Za-z0-9_]*))|([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def diff_lines(diff: str) -> dict[str, list[str]]:
    """{path: the lines a `git diff -U0` adds or removes in it}, under the old path and the new."""
    from auryn.core.impact import _HUNK, diff_header_path

    out: dict[str, list[str]] = {}
    paths: list[str] = []
    old = None
    rem = add = 0
    for line in diff.split("\n"):
        if rem and line.startswith("-"):
            rem -= 1
        elif add and line.startswith("+"):
            add -= 1
        elif line.startswith("--- "):
            old = diff_header_path(line[4:])
            continue
        elif line.startswith("+++ "):
            paths = [p for p in {old, diff_header_path(line[4:])} if p]
            for p in paths:
                out.setdefault(p, [])
            continue
        elif m := _HUNK.match(line):
            a, b, c, d = (1 if v is None else int(v) for v in m.groups())
            rem, add = b, d
            continue
        else:
            continue
        for p in paths:
            out[p].append(line[1:])
    return out


def added_definitions(diff: str) -> set[str]:
    """The names the added lines of a `git diff` may define: after `def`/`func`/`class`..., or before
    `(` (`int f(` in C or Java; a call too -- `_block` then finds no definition of it)."""
    out: set[str] = set()
    for line in diff.split("\n"):
        if line.startswith("+") and not line.startswith("+++"):
            out.update(a or b for a, b in _REMOVED_NAME.findall(line[1:]))
    return out


def enclosing_names(diff: str, read_new: Callable[[str], str | None],
                    read_old: Callable[[str], str | None]) -> set[str]:
    """The names of the definitions enclosing the lines a `git diff -U0` changes, on either side: the
    nearest line above each, indented less, that names something before `(` (`def f(`, `int f(`) --
    a function the graph may not have yet (it is older than the function)."""
    from auryn.core.impact import _hunks, _old_paths

    out: set[str] = set()
    old_paths = _old_paths(diff)
    for path, hunks in _hunks(diff).items():
        for side, read, spans in ((path, read_new, [(h.new_start, h.new_count) for h in hunks]),
                                  (old_paths.get(path, path), read_old, [(h.start, h.count) for h in hunks])):
            lines = (read(side) or "").split("\n")
            for start, count in spans:
                for ln in range(start, start + max(count, 1)):
                    if not 1 <= ln <= len(lines):
                        continue
                    line = lines[ln - 1]
                    indent = len(line) - len(line.lstrip()) if line.strip() else 10 ** 6
                    for up in range(ln - 1, -1, -1):
                        above = lines[up]
                        if (not above.strip() or len(above) - len(above.lstrip()) >= indent
                                or above.strip()[:1] in ")]}{"):  # (a signature's `):`, a brace)
                            continue
                        found = _definition_name(above)
                        if found:  # (the nearest definition above: indentation between may lie -- a
                            out.add(found)  # string's lines at the margin)
                            break
    return out


_CONTROL = re.compile(r"^\s*(if|elif|else|while|for|return|switch|catch|case|throw|yield|await|assert|with|"
                      r"print|raise|del|not|and|or|in|new|delete|sizeof)\b")
_DEF_CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_GO_METHOD = re.compile(r"^\s*func\s*\([^)]*\)\s*([A-Za-z_][A-Za-z0-9_]*)\s*[\[(]")


def _definition_name(line: str) -> str | None:
    """The name `line` defines, if it looks like a definition: after `def`/`func`/`class`..., or a
    name before `(` that a type or modifier precedes (`static int g(`), not a call."""
    m = _REMOVED_NAME.search(line)
    if m and m.group(1):
        return m.group(1)
    m = _GO_METHOD.match(line)
    if m:
        return m.group(1)
    if _CONTROL.match(line):
        return None
    for m in _DEF_CALL.finditer(line):
        before = line[:m.start()].strip()
        if before and re.search(r"[A-Za-z0-9_>\]*&]$", before) and not before.endswith(("return", "await")):
            return m.group(1)
        return None
    return None


def removed_definitions(diff: str) -> set[str]:
    """The names a `git diff`'s removed lines define (`def f(`, `static int g(`): a function it
    deletes, renames or re-declares -- what code elsewhere may still call by that name. (An added
    definition of the same name, maybe in another file, doesn't repair those callers.)"""
    gone: set[str] = set()
    for line in diff.split("\n"):
        if line.startswith("-") and not line.startswith("---"):
            name = _definition_name(line[1:])
            if name:
                gone.add(name)
    return gone


def removed_names(diff: str) -> set[str]:
    """The names the removed lines of a `git diff` define or call."""
    out: set[str] = set()
    for line in diff.split("\n"):
        if line.startswith("-") and not line.startswith("---"):
            out.update(a or b for a, b in _REMOVED_NAME.findall(line[1:]))
    return out


def _short(name: str | None) -> str:
    """`Class.method()` -> `method`: the name a call writes."""
    return re.sub(r"\(.*$", "", name or "").rpartition(".")[2].rpartition("::")[2]


def _block(lines: list[str], name: str) -> list[str] | None:
    """The lines of every definition of `name` in a file's `lines` (`def name(`, `func name(`, `void
    name(`...), together; None when none defines it. One runs from the first line that names it
    followed by `(` and starts no call of it to the next line indented no deeper that starts
    something else -- a signature's closing `):`, a brace on a line of its own and a closing `}`
    are its own."""
    pat = re.compile(rf"\b{re.escape(name)}\s*\(")
    out: list[str] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "*")):
            continue
        kw = _REMOVED_NAME.search(line)
        if not (kw and kw.group(1) == name):  # (`def k` with no parentheses: Ruby)
            hit = pat.search(line)
            if not hit:
                continue
            before = line[:hit.start()].strip()
            if not before or before.endswith(("=", "(", ",", "return", "+", "-", "*", "/", ".", "await", "!")):
                continue  # a call of it, not its definition
        indent = len(line) - len(line.lstrip())
        out.append(line)
        for nxt in lines[i + 1:]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent and nxt.strip()[:1] not in ")]}{":
                break
            out.append(nxt)
    return out or None


def _file_names(path: str) -> set[str]:
    """What code names a file by when it imports or reads it: its stem (`config` for config.py), and
    its folder's for a package's `__init__`/`index`/`mod` file."""
    stem = posixpath.splitext(posixpath.basename(path))[0]
    if stem in ("__init__", "index", "mod", "main", "lib"):
        stem = posixpath.basename(posixpath.dirname(path)) or stem
    return {stem} if _WORD.fullmatch(stem) else set()


def reaching(graph, start: Iterable[str], project: str | None = None) -> tuple[set[str], dict[str, str], bool]:
    """Every function with a CALLS path to one of `start` (them included), with its short name.
    False as the last value when the walk stopped at its bounds (everything may reach)."""
    seen = {s for s in start if in_project(s, project)}
    names: dict[str, str] = {}
    for rows in _chunks(sorted(seen), 500):
        for nid, name in graph.ro_query("UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id, n.name",
                                        {"ids": rows}).result_set:
            names[nid] = _short(name)
    frontier = set(seen)
    for _ in range(_MAX_DEPTH):
        if not frontier:
            return seen, names, True
        nxt: set[str] = set()
        for rows in _chunks(sorted(frontier), 500):
            for cid, name in graph.ro_query(
                    "UNWIND $ids AS id MATCH (c:Entity)-[:CALLS]->(:Entity {id: id}) RETURN DISTINCT c.id, c.name",
                    {"ids": rows}).result_set:
                if cid not in seen and in_project(cid, project):
                    seen.add(cid)
                    names[cid] = _short(name)
                    nxt.add(cid)
        if len(seen) > _MAX_REACH:
            return seen, names, False
        frontier = nxt
    return seen, names, not frontier


def lagging_tests(graph, lag_sel, own_sel, spans: dict[str, list[Span]], own_files: Iterable[str],
                  lag_files: Iterable[str], read_base: Callable[[str], str | None],
                  read_head: Callable[[str], str | None] | None = None, project: str | None = None,
                  own_removed: Iterable[str] = (), lag_diff: str | None = None,
                  own_diff: str | None = None,
                  read_new: Callable[[str], str | None] | None = None,
                  lag_run_all: Iterable[str] = (),
                  read_graph: Callable[[str], str | None] | None = None) -> tuple[dict[str, list[str]], int, list[str]]:
    """The tests of `lag_sel` (the selection of the changes from the coverage's commit to the base)
    that can reach the code of `own_sel` (the selection of base..head), each with its reasons; and
    how many of `lag_sel`'s tests were left out.

    `spans`: the graph's functions by file. `own_files`/`lag_files`: the files each diff touches.
    `read_base`: a file's text at the base. `read_head`: a file's text at the head, given when the
    graph is known to be synced to the head: its lines are then the head's, and a function's own
    lines are read (a function the change edits reaches it anyway); without it, a function's whole
    file at the base. `own_removed`: the names the change's removed lines define or call
    (`removed_names`): a function it deletes or renames is in no graph synced to it, yet the code the
    base branch added may call it by name. `lag_diff`: the `git diff` from the coverage's commit to
    the base: a test selected for a file's code outside any function (or a test file the base branch
    added or changed) reaches the change only if what changed there -- its added or removed lines,
    a monkeypatch dropped included -- names it; without it, the file's whole text is read.
    `own_diff`: the change's own `git diff`: a test the base branch added or changed that the change
    edits too is kept (the graph may not know it, so the change's own selection may not have it);
    `read_new`: a file's text at the head, to find that test there. `lag_run_all`: the entries of
    `lag_sel.run_all` that are code (code that runs once per process, say): one whose file can
    reach the change needs every test -- its coverage names only the first test to run it -- and is
    returned as the third value. `read_graph`: a file's text at the commit the graph holds, when known
    (the coverage's commit, the head): its functions' own lines are read for the names they use."""
    own_files = set(own_files)
    lag_files = set(lag_files)
    lag_changed = set(lag_sel.changed)
    by_id = {s.id: s for ss in spans.values() for s in ss}
    # code outside any function the change touched (a constant, an import, setup): every function of
    # its file may read it, as the change's own selection took (`... outside any function`)
    loaded = {m.group(1) for whys in own_sel.tests.values() for why in whys
              if (m := _OUTSIDE.match(why)) and m.group(1) in own_files}
    start = set(own_sel.changed) | {s.id for p in loaded for s in spans.get(p, ())}
    # a function the change deletes or renames is in no graph synced to it, nor are the edges to it:
    # the functions whose code still names it (a wrapper the change didn't update) start the walk too
    gone = removed_definitions(own_diff) if own_diff is not None else set()
    if gone:
        for path, file_spans in spans.items():
            text = read_base(path) or ""
            if gone.isdisjoint(_WORD.findall(text)):
                continue
            src = ((read_head(path) if read_head is not None else None) or "").split("\n")
            for sp in file_spans:
                body = src[max(sp.lo - 1, 0):sp.hi] if read_head is not None else None
                if body is None or not gone.isdisjoint(_WORD.findall("\n".join(body))):
                    start.add(sp.id)
    reach, names, bounded = reaching(graph, start, project)
    if not bounded:
        return {rid: list(why) for rid, why in lag_sel.tests.items()}, 0, list(lag_run_all)
    defined: dict[str, int] = {}  # a short name -> how many functions have it
    for s in by_id.values():
        defined[_short(s.name)] = defined.get(_short(s.name), 0) + 1
    # by name: the change's own functions, what it removes and its files; of the functions reaching
    # it over CALLS, those whose name no other function has -- a call to them unresolved still names
    # them, while a name many functions share (`run`, `get`) is left to CALLS
    own_ids = set(own_sel.changed)
    wanted = ({names.get(i) or _short(i) for i in own_ids} | {n for p in own_files for n in _file_names(p)}
              | set(own_removed) | {n for i, n in names.items() if n and defined.get(n, 0) <= 1})
    wanted.discard("")
    present: set[str] = set()  # the changed ids the graph (synced past the base) still has
    for rows in _chunks(sorted(lag_changed), 500):
        present.update(i for (i,) in graph.ro_query(
            "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id", {"ids": rows}).result_set)
    texts: dict[tuple[str, bool | str], list[str]] = {}

    def lines_of(path: str, head: bool = False) -> list[str]:
        if (path, head) not in texts:
            texts[path, head] = ((read_head if head else read_base)(path) or "").split("\n")
        return texts[path, head]

    def names_wanted(text: str) -> bool:
        return not wanted.isdisjoint(_WORD.findall(text))

    changed_text: dict[str, list[str]] = {}  # a file -> the lines the base branch added or removed in it
    if lag_diff is not None:
        changed_text = diff_lines(lag_diff)

    # the lines the change itself adds or removes, by file (blank ones match anything: left out)
    edited = {p: {ln.strip() for ln in ls if ln.strip()} for p, ls in diff_lines(own_diff).items()} \
        if own_diff is not None else {}

    def new_lines(path: str) -> list[str]:  # the file at the head
        if read_new is None:
            return []
        if (path, "new") not in texts:
            texts[path, "new"] = (read_new(path) or "").split("\n")
        return texts[path, "new"]

    def change_reaches(path: str) -> bool:
        """What the base branch changed in `path` names the change (or the change touches it)."""
        if path in own_files:
            return True
        if lag_diff is None or path not in changed_text:
            return file_reaches(path)
        return names_wanted("\n".join(changed_text[path]))

    tests_ids = {i for (i,) in graph.ro_query("MATCH (t:Entity) WHERE t.is_test = true RETURN t.id").result_set}

    def file_in_reach(path: str) -> bool:
        """One of its functions (not a test: another test's reach isn't this one's) reaches the
        change over CALLS."""
        return any(sp.id in reach and sp.id not in tests_ids for sp in spans.get(path, ()))

    def file_reaches(path: str) -> bool:
        return path in own_files or names_wanted("\n".join(lines_of(path)))

    def at_base(name: str) -> list[str] | None:
        """The definition of `name` in a file the base branch changed, at the base."""
        out: list[str] = []  # every definition of it: which one a caller means is not known
        for path in sorted(lag_files):
            if name in "\n".join(changed_text.get(path, ())) or lag_diff is None:
                out += _block(lines_of(path), name) or []
        return out or None

    def fn_reaches(fid: str) -> bool:
        if fid in reach:
            return True
        s = by_id.get(fid)
        if s is None:
            if fid in present:  # in the graph but not placed: can't tell
                return True
            # not in the graph: a function the base branch added (the graph older than it: read its
            # definition there), or one it deleted (no test runs it there; what replaced it is a
            # change of its own)
            found = at_base(_short(fid))
            return found is not None and names_wanted("\n".join(found))
        if read_head is not None:
            return names_wanted("\n".join(lines_of(s.path, head=True)[max(s.lo - 1, 0):s.hi]))
        return file_reaches(s.path)

    tokens: dict[str, set[str]] = {}

    def span_tokens() -> dict[str, set[str]]:
        """The names each function's own code uses (not a test's: another test's code isn't this
        one's), from the graph's commit's text; its whole file's when that isn't known."""
        if not tokens:
            for path, file_spans in spans.items():
                text = (read_graph(path) if read_graph is not None else None)
                if text is None:
                    whole = set(_WORD.findall(read_base(path) or ""))
                    for sp in file_spans:
                        if sp.id not in tests_ids:
                            tokens[sp.id] = whole
                    continue
                src = text.split("\n")
                for sp in file_spans:
                    if sp.id not in tests_ids:
                        tokens[sp.id] = set(_WORD.findall("\n".join(src[max(sp.lo - 1, 0):sp.hi])))
        return tokens

    # to a fixpoint: a function the base branch changed that reaches the change -- by a call it added
    # the graph may not hold -- is part of the change's reach, with the functions calling it
    reaching_changed: set[str] = set()
    # functions the base branch defined that the graph may not have yet (it is older than them): one
    # whose definition names the change's reach is part of it, by name
    pending = added_definitions(lag_diff) - wanted if lag_diff is not None else set()
    while True:
        named = {n for n in pending if (found := at_base(n)) is not None and names_wanted("\n".join(found))}
        pending -= named
        wanted |= named
        new = {fid for fid in lag_changed - reaching_changed if fn_reaches(fid)}
        if not new and not named:
            # by name through code nobody changed: a function whose own code names what reaches the
            # change -- a call the graph couldn't resolve (`getattr(lib, "g")`, a fixture) -- reaches
            # it too
            new = {i for i, toks in span_tokens().items() if i not in reach and not wanted.isdisjoint(toks)}
            if len(reach) + len(new) > _MAX_REACH:
                return {rid: list(why) for rid, why in lag_sel.tests.items()}, 0, list(lag_run_all)
            if not new:
                break
            reach |= new
            more, more_names, bounded = reaching(graph, new, project)
            if not bounded or len(reach | more) > _MAX_REACH:
                return {rid: list(why) for rid, why in lag_sel.tests.items()}, 0, list(lag_run_all)
            reach |= more
            # (only a name no other function has: a shared one would match nearly any code)
            wanted |= {_short(by_id[f].name) for f in new if f in by_id and defined.get(_short(by_id[f].name), 0) <= 1}
            wanted |= {n for n in more_names.values() if n and defined.get(n, 0) <= 1}
            wanted.discard("")
            continue
        if not new:
            continue
        reaching_changed |= new
        more, more_names, bounded = reaching(graph, new, project)
        if not bounded:
            return {rid: list(why) for rid, why in lag_sel.tests.items()}, 0, list(lag_run_all)
        reach |= more
        wanted |= {_short(by_id[f].name) if f in by_id else _short(f) for f in new}
        wanted |= {n for n in more_names.values() if n and defined.get(n, 0) <= 1}
        wanted.discard("")
    changed_names: dict[str, set[str]] = {}  # a short name -> the changed functions so named
    for fid in lag_changed:
        s = by_id.get(fid)
        changed_names.setdefault(_short(s.name if s else fid.rpartition("/")[2]), set()).add(fid)
    covering: dict[str, set[str]] = {}  # a runner id -> the changed functions it ran, as recorded
    for rows in _chunks(sorted(lag_changed), 500):
        for fid, tids in graph.ro_query(
                f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN f.id, t.test_ids",
                {"ids": rows}).result_set:
            for rid in tids or ():
                covering.setdefault(rid, set()).add(fid)
    ran_reach: set[str] = set()  # the tests whose recorded coverage ran a function that reaches the change
    for rows in _chunks(sorted(i for i in reach if i not in tests_ids), 500):
        for (tids,) in graph.ro_query(
                f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN DISTINCT t.test_ids",
                {"ids": rows}).result_set:
            ran_reach.update(tids or ())
    own_fns: dict[tuple[str, str], list[str]] = {}  # (file, short name) -> changed functions there
    for fid in lag_changed:
        s = by_id.get(fid)
        if s is not None:
            own_fns.setdefault((s.path, _short(s.name)), []).append(fid)

    def reason_reaches(rid: str, why: str) -> bool | None:
        """Whether this reason ties the test to code that can reach the change: True/False, or None
        when it names nothing it can be traced to."""
        hits = [p for p in lag_files if p and p in why]
        if hits:  # what the base changed there names the change, or the file's code reaches it
            return any(change_reaches(p) or file_in_reach(p) for p in hits)
        if why.startswith(_OWN):
            file, _, rest = rid.partition("::")
            fns = own_fns.get((file, _short(re.sub(r"\[.*$", "", rest))))
            if fns:
                return any(f in reaching_changed for f in fns)
            if not file:
                return None
            # a test the graph doesn't have (new, or renamed): its own code, wherever the base
            # branch's change to it was (a rename changes only its name)
            found = _block(lines_of(file), _short(re.sub(r"\[.*$", "", rest))) if rest else None
            if found is None:
                return file_reaches(file)
            if file in own_files:  # the change edits it too: its lines, either side, among the change's
                name = _short(re.sub(r"\[.*$", "", rest))
                mine = set(found) | set(_block(new_lines(file), name) or ())
                if own_diff is None or edited.get(file, set()) & {ln.strip() for ln in mine}:
                    return True
            return names_wanted("\n".join(found))
        named = {f for w in _REASON_WORDS.findall(why) for f in changed_names.get(w, ())}
        if named:
            return any(f in reaching_changed for f in named)
        return None

    def test_names_change(rid: str) -> bool:
        """The test's own code (its definition's, or its whole file's when a file is the test)
        names what reaches the change: a call its coverage didn't record may still be made."""
        file, _, rest = rid.partition("::")
        name = _short(re.sub(r"\[.*$", "", rest.rpartition("::")[2])) if rest else ""
        if not name:
            return bool(file) and file_reaches(file)
        found = _block(lines_of(file), name)
        return found is not None and names_wanted("\n".join(found))

    run_all = [e for e in lag_run_all if file_in_reach(e.split(" (", 1)[0])
               or change_reaches(e.split(" (", 1)[0]) or file_reaches(e.split(" (", 1)[0])]
    kept: dict[str, list[str]] = {}
    for rid, whys in lag_sel.tests.items():
        if covering.get(rid, set()) & reaching_changed or rid in ran_reach or test_names_change(rid):
            kept[rid] = list(whys)
            continue
        verdicts = [reason_reaches(rid, why) for why in whys]
        if any(v is not False for v in verdicts):
            kept[rid] = list(whys)
    return kept, len(lag_sel.tests) - len(kept), run_all
