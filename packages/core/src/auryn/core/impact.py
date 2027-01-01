"""Diff / PR-aware impact -- "what will this break?".

Turns a git diff into a blast-radius report:
  1. parse the diff into changed line ranges per file (`parse_unified_diff`);
  2. map those ranges to graph symbols by line-span overlap (`symbols_in_ranges`), first turning
     the diff's line numbers into those of the version of the file the graph holds (`_as_synced`);
  3. walk the reverse-dependency closure -- who transitively CALLS/DEPENDS_ON the changed
     symbols -- and enrich it with API endpoints reached, tests covering it, and cross-service
     consumers (`impact_of_diff`).

Reuses the same edge set as graph_queries.impact_of (less the message-bus hops, see _ASYNC_HOP)
and the graph's existing `line_start`/`line_end` + cross-repo id-prefix convention; only the
diff->symbol mapping and report assembly are new.
The symbol mapping handles the ways ingestors attach a file to a symbol: a `file_path`
on the symbol itself (C/C++/TS), a containing `Module`/`File` via `HAS_*` (Python, PL/SQL), an
outgoing `DEFINED_IN` (the types of Java/Kotlin/C#/Go/Rust/PHP/Ruby/Swift, and the functions of
Kotlin/PHP), an incoming `DEFINES` from the `File` (C/C++/Go/Java/Rust functions and methods), and
the members a type in the file holds (`HAS_METHOD`, ...; Kotlin/PHP/Ruby/Swift/Python/C# methods).
A change inside a method body is that method's change, not its class's (see _innermost).

A diff path is matched against the paths each project stores, which are relative to the folder
the project was indexed from (see _resolve_paths). A diff taken above that folder -- a monorepo,
or a workspace that holds several repos -- has a prefix; it is stripped, and the match is then
scoped to the project indexed from that folder.
"""

from __future__ import annotations

import json
import re
import subprocess
from bisect import bisect
from collections.abc import Iterator
from functools import cache, partial
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from auryn.core.graph_client import (
    SHARED_NODE_LABEL,
    GraphWriter,
    read_cap,
    ro_rows_chunked,
    semantic_label,
)
from auryn.core.graph_queries import ASYNC_VIA, DEFAULT_IMPACT_EDGE_TYPES, check_page, page_bounds
from auryn.core.source_filter import is_storable_path

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_FULL_SPAN = (0, 10**9)  # a deleted file: treat every symbol it held as changed
_DEFAULT_MAX_DEPTH = 4
_DEFAULT_LIMIT = 500
# The reverse-dependency walk reads every edge as "dep uses the changed symbol". A message-bus hop
# (INVOKES via "message-bus" or "celery", publisher -> subscriber) is not one: a publisher does not depend on its
# subscribers, so a change to a listener must not report the publisher and its callers as broken.
_ASYNC_HOP = "coalesce(r.via, '') IN [" + ", ".join(f"'{v}'" for v in ASYNC_VIA) + "]"  # our constants: safe

_CALLABLE_KINDS = frozenset({"Function", "Method", "Procedure", "Constructor", "Routine"})
"""Kinds whose span is a body of code. A change inside one is its own change, never its type's."""

_MEMBER_EDGES = "HAS_METHOD|HAS_FUNCTION|HAS_PROCEDURE|HAS_TYPE|HAS_NESTED_TYPE"
"""Edges from a type to what it declares in its own body (a method, a nested type)."""

_ROUTE_PARAM = re.compile(r"\{[^}]*\}")
_STITCH_PROVENANCE = "http-stitch"  # the HTTP stitch's EXPOSES_ENDPOINT edges (auryn-http)


# ── diff parsing ───────────────────────────────────────────────────────────────────────
def _strip_ab(path: str) -> str | None:
    """A diff path -> repo-relative path, or None for /dev/null (an add/delete side)."""
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(("a/", "b/")) else path


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def diff_header_path(raw: str) -> str | None:
    """The path of a `--- ` / `+++ ` header (the text after that prefix), repo-relative, or None
    for /dev/null. git quotes a path holding non-ASCII or control characters C-style
    (`"b/caf\\303\\251.py"`) and ends one holding a space with a tab (`b/test space.py\\t`); a
    plain `diff -u` puts a tab and a timestamp there. Bytes that aren't UTF-8 decode as lone
    surrogates (surrogateescape), as `git_diff` and `git_new_paths` read a name git leaves raw, so
    a file has one name however git wrote it."""
    if not raw.startswith('"'):
        return _strip_ab(raw.split("\t", 1)[0].rstrip("\r"))
    out, i = bytearray(), 1
    while i < len(raw) and raw[i] != '"':
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            octal = raw[i + 1:i + 4]
            if len(octal) == 3 and all(c in "01234567" for c in octal):
                out.append(int(octal, 8) & 0xFF)
                i += 4
                continue
            if raw[i + 1] in _C_ESCAPES:
                out.append(_C_ESCAPES[raw[i + 1]])
                i += 2
                continue
        out += ch.encode("utf-8", "surrogateescape")  # a byte git left raw (core.quotePath off)
        i += 1
    return _strip_ab(out.decode("utf-8", errors="surrogateescape"))


def parse_unified_diff(text: str) -> tuple[dict[str, list[tuple[int, int]]], list[str]]:
    """Parse `git diff` output into ({new_path: [(lo, hi) changed line ranges]}, [deleted_paths]).

    Only the `+`/`-` lines count, never the context lines around them, so a diff taken with any
    `-U` gives the ranges of a `-U0` one. Ranges are in the NEW file: a block of added or
    rewritten lines is its new lines, and a block of removed lines alone is the line just above
    where they were -- git's own anchor for a `-U0` deletion. A deleted file gets a full-span
    range so all its symbols count as changed. A pure-add file contributes no reverse-dependency
    impact (nothing references brand-new code yet), so its ranges are recorded but usually map to
    nothing upstream. A hunk ends when its header's line counts are used up, so a removed SQL
    comment (`--- ...` in the diff) is never read as a file header."""
    changed: dict[str, list[tuple[int, int]]] = {}
    deleted: list[str] = []
    old_path: str | None = None
    new_path: str | None = None
    old_left = new_left = 0  # body lines of each side the current hunk has still to show
    line_no = 0  # the new-file line the next body line is at
    block: list[int] | None = None  # the +/- run being read: [first, last] new line, [] if only `-`

    def close_block() -> None:
        nonlocal block
        if block is not None and new_path is not None:
            lo, hi = block if block else (line_no - 1, line_no - 1)
            changed.setdefault(new_path, []).append((lo, hi))
        block = None

    # Split on LF alone, as git counts the lines of a hunk: `splitlines()` also breaks at a form feed
    # or a U+2028 inside a changed line, and the extra piece ends the hunk early. A CR before the LF
    # (a diff saved with CRLF endings) is dropped, so a header path never carries it.
    lines = text.split("\n")
    if lines and not lines[-1]:
        lines.pop()  # the empty piece after the final newline is not a line
    for line in lines:
        line = line.removesuffix("\r")
        if old_left or new_left:
            tag, body = line[:1], True
            if tag == "\\":  # "\ No newline at end of file"
                continue
            if tag in (" ", "") and old_left and new_left:  # context (an editor may strip its space)
                close_block()
                old_left, new_left, line_no = old_left - 1, new_left - 1, line_no + 1
            elif tag == "-" and old_left:
                block = block if block is not None else []
                old_left -= 1
            elif tag == "+" and new_left:
                block = [block[0] if block else line_no, line_no]
                new_left, line_no = new_left - 1, line_no + 1
            else:  # the hunk is shorter than its header says: read this line as a header
                old_left = new_left = 0
                body = False
            if not (old_left or new_left):
                close_block()
            if body:
                continue
        if line.startswith("--- "):
            old_path = diff_header_path(line[4:])
        elif line.startswith("+++ "):
            new_path = diff_header_path(line[4:])
            if new_path is None and old_path is not None:  # +++ /dev/null -> file deleted
                deleted.append(old_path)
        elif line.startswith("@@"):
            m = _HUNK.match(line)
            if not m:
                continue
            _old_start, old_left, start, new_left = (1 if v is None else int(v) for v in m.groups())
            line_no = start if new_left else start + 1  # `+N,0`: N is the line above the removal
    close_block()
    for path in deleted:
        changed.setdefault(path, []).append(_FULL_SPAN)
    return changed, deleted


def git_toplevel(path: str) -> str:
    """The top folder of the git work tree `path` is in. Raises CalledProcessError outside one."""
    return subprocess.run(
        ["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
    ).stdout.rstrip("\n")  # only git's newline: a folder name may end in a space


def git_diff(repo_dir: str, base: str | None = None, head: str | None = None, *, staged: bool = False,
             relative: bool = False, paths: list[str] | None = None) -> str:
    """Unified diff (`-U0`, exact changed lines) for the requested range: `base..head` if both
    given, `base` vs the working tree if only base, staged changes with `staged=True` (against
    `base` when given, else HEAD), else all uncommitted changes vs HEAD. Paths are relative to the top of the repository, wherever in it
    `repo_dir` is. `relative=True` is for a caller that has resolved `repo_dir` to the folder its
    graph was indexed from: paths are then relative to that folder, and the diff is limited to
    it -- a graph indexed from a subfolder stores its paths that way. `paths` limits the diff to
    those files, named from `repo_dir`. Raises CalledProcessError if git fails."""
    cmd = ["git", "-C", repo_dir, "diff", "-U0", "--inter-hunk-context=0", "--no-color", *(["--relative"] if relative else [])]
    cmd += _diff_revs(base, head, staged)
    # `base`/`head` come from the caller (the impact_of_diff MCP tool, --base/--head). One that
    # starts with `-` would run as a git option (`--output=<file>` overwrites that file), so it is
    # refused here the way git refuses any other bad revision. Checked in Python rather than with
    # git's `--end-of-options`: that flag needs git 2.24, and this must hold on any git.
    for rev in (base, head):
        if rev and rev.startswith("-"):
            raise subprocess.CalledProcessError(129, cmd, stderr=f"fatal: bad revision '{rev}'")
    if paths is not None:
        cmd += ["--", *(f":(literal){p}" for p in paths)]
    # a file that isn't UTF-8 (a binary-ish config, a Latin-1 source) mustn't fail the whole diff:
    # its bytes survive as surrogates, as git_new_paths reads names; git's own errors stay text
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode:
        raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout,
                                            res.stderr.decode("utf-8", "replace"))
    return res.stdout.decode("utf-8", "surrogateescape")


def _diff_revs(base: str | None, head: str | None, staged: bool) -> list[str]:
    if base and head:
        return [base, head]
    if base and staged:  # the index against base
        return ["--staged", base]
    if base:
        return [base]
    return ["--staged"] if staged else ["HEAD"]


def git_new_paths(repo_dir: str, base: str | None = None, head: str | None = None, *,
                  staged: bool = False) -> list[str]:
    """The files the change leaves in place, as `git_diff` takes the range: added, edited, renamed
    or copied to (their new paths), or with a new mode -- every one but those it deletes, even with
    no changed line (a rename alone has no hunk). Paths from the top of the repository."""
    for rev in (base, head):
        if rev and rev.startswith("-"):
            raise subprocess.CalledProcessError(129, ["git", "diff"], stderr=f"fatal: bad revision '{rev}'")
    out = subprocess.run(["git", "-C", repo_dir, "diff", "--name-only", "-z", "--diff-filter=d",
                          *_diff_revs(base, head, staged)], capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def git_changed_paths(repo_dir: str, base: str | None = None, head: str | None = None, *,
                      staged: bool = False) -> list[str]:
    """Every path the change touches, as `git_diff` takes the range, on either side: deleted files and
    both names of a renamed one too. Paths from the top of the repository."""
    out = subprocess.run(["git", "-C", repo_dir, "diff", "--name-only", "--no-renames", "-z",
                          *_diff_revs(base, head, staged)], capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


# ── symbol mapping ─────────────────────────────────────────────────────────────────────
class _Project:
    """A project of the graph: its id, its name, and the parts of the folder it was indexed from
    (its `repo_uri`, a local path or a git URL; empty when the graph doesn't say)."""

    def __init__(self, pid: str, name: str | None, repo_uri: str | None,
                 commit: str | None = None, dirty: frozenset[str] = frozenset()):
        self.id, self.name = pid, name or pid.split("://", 1)[-1]
        self.commit, self.dirty = commit, dirty  # the commit last synced, and the files that differed from it then
        uri = (repo_uri or "").split("://", 1)[-1].replace("\\", "/").rstrip("/")
        self.folder = _parts(uri[:-4] if uri.endswith(".git") else uri)


def _parts(path: str) -> tuple[str, ...]:
    return tuple(p for p in path.split("/") if p)


_SHA1_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def is_commit_sha(sha: str | None, kind: str | None = None) -> bool:
    """Whether a Project's `commit_sha` records a git commit id rather than a directory hash.

    A directory ingest stores a 64-character SHA-256 content hash in the same property as a
    SHA-256 git commit id, so 64-character values only count when `_commit_kind == "commit"`.
    """
    if not sha:
        return False
    if _SHA1_RE.fullmatch(sha):
        return True
    return kind == "commit" and bool(_SHA256_RE.fullmatch(sha))


def _projects(graph) -> dict[str, _Project]:
    """The graph's projects by id."""
    projects = {}
    for pid, name, uri, base, dirty, sha, kind in graph.ro_query(
        "MATCH (p:Project) RETURN p.id, p.name, p.repo_uri, p.base_commit, p.dirty_paths, p.commit_sha, p._commit_kind"
    ).result_set:
        if not pid:
            continue
        # `commit_sha` is the last sync's: a commit's own id, or a content hash for a folder's, which
        # reads the working tree: `base_commit`, but for the files not committed (`dirty_paths`). A
        # commit's sync leaves those two as an earlier folder's sync set them.
        if is_commit_sha(sha, kind):
            base, dirty = sha, None
        try:
            edited = frozenset(json.loads(dirty or "[]"))
        except (ValueError, TypeError):
            base, edited = None, frozenset()  # which files the commit describes is unknown
        projects[pid] = _Project(pid, name, uri, base or None, edited)
    return projects


def _project_of(node_id: str, projects=()) -> str:
    """A node's owning project id: the longest of `projects` (the graph's project ids) that is the
    node's id or its prefix up to a `/` or a `.` -- C++ and PHP ids go on with a `.`
    (`cpp://demo.class.svc`) -- else `scheme://name`, the id up to its first `/`. Two symbols with
    different project ids belong to different repos/services."""
    owners = [p for p in projects if node_id == p or node_id.startswith((p + "/", p + "."))]
    if owners:
        return max(owners, key=len)
    if "://" not in node_id:
        return ""
    scheme, rest = node_id.split("://", 1)
    return f"{scheme}://{rest.split('/', 1)[0]}"


def _resolve_paths(graph, paths, projects: dict[str, _Project], repo: str | None = None
                   ) -> dict[str, tuple[str, set[str]]]:
    """{diff path: (the graph's path for it, ids of the projects it is scoped to)}, for each diff
    path that names a file of the graph.

    A project stores its paths relative to the folder it was indexed from, while a diff names
    them relative to the top of its repository or to wherever it was taken. So a path is tried as
    it is, then with its leading folders stripped one at a time, and the longest that names a
    file wins. As it is, it matches that file in every project that has one. Stripped, it matches
    only in a project indexed from a folder that ends with the stripped folders, or named after
    the last of them: `payments-lib/harbor_payments/charges.py` is `harbor_payments/charges.py`
    of the project indexed from `.../payments-lib`, never of another repo's. `repo`, the folder
    the diff was taken in, picks among several projects that have the file: the one indexed from
    `repo` (joined with the stripped folders) wins alone, and once any project is known to come
    from `repo`, a path only other repos' projects hold is not matched. A path no project holds is
    absent, and so is a name that isn't UTF-8 (lone surrogates): no graph can hold one (ingestion
    skips such files), and a query can't carry it."""
    tries = {p: ["/".join(_parts(p)[k:]) for k in range(len(_parts(p)))] for p in paths if is_storable_path(p)}
    wanted = sorted({t for ts in tries.values() for t in ts})
    holders: dict[str, set[str]] = {}
    pids = list(projects)
    wanted_set = set(wanted)
    for file_path, path, nid in graph.ro_query(
        "MATCH (n) WHERE n.file_path IN $c OR n.path IN $c RETURN n.file_path, n.path, n.id", {"c": wanted}
    ).result_set:
        for f in {file_path, path} & wanted_set:
            holders.setdefault(f, set()).add(_project_of(nid, pids))
    here = _parts(_resolved(repo)) if repo else None
    # The projects of `repo`: indexed from it, from a folder inside it, or from one it is inside.
    # When there are any, a path is matched in them alone; only a repo no project is known to come
    # from (or no repo) falls back to every project.
    ours = {pid for pid, pr in projects.items()
            if here is not None and pr.folder and (pr.folder[:len(here)] == here or here[:len(pr.folder)] == pr.folder)}

    def owners_of(p: str, k: int, t: str) -> set[str]:
        stripped = _parts(p)[:k]
        return {pid for pid in holders.get(t, ())
                if not k or _indexed_from(projects.get(pid) or _Project(pid, None, None), stripped)}

    resolved: dict[str, tuple[str, set[str]]] = {}
    for p, ts in tries.items():
        # The project indexed from `repo` (joined with the stripped folders) wins at any length:
        # a longer path only another project holds must not shadow the repo's own shorter one.
        if here is not None:
            for k, t in enumerate(ts):
                mine = {pid for pid in owners_of(p, k, t)
                        if pid in projects and projects[pid].folder == here + _parts(p)[:k]}
                if mine:
                    resolved[p] = (t, mine)
                    break
            if p in resolved:
                continue
        for k, t in enumerate(ts):
            owners = owners_of(p, k, t)
            if ours:  # the repo is indexed: a file it has but its projects lack is not another repo's
                owners &= ours
            if owners:
                resolved[p] = (t, owners)
                break
    return resolved


def _indexed_from(project: _Project, stripped: tuple[str, ...]) -> bool:
    return project.folder[-len(stripped):] == stripped or project.name == stripped[-1]


def _resolved(folder: str) -> str:
    return Path(folder).resolve().as_posix()


def _file_symbols(graph, path: str) -> list[dict]:
    """Every symbol with a line span in the file the graph stores as `path`: {id, name, kind,
    lo, hi}. Covers the file<->symbol attachments in the module docstring. A member is taken from
    its type only when it is inside the type's span and has no file of its own: a C++ method
    defined out of line, or a Go method in another file of its package, belongs to that file."""
    ret = (" AND n.line_start > 0 AND n.line_end IS NOT NULL "
           f"RETURN n.id, n.name, {semantic_label('n')}, n.line_start, n.line_end")
    found: dict[str, dict] = {}

    def add(rows) -> None:
        for nid, name, kind, lo, hi in rows:
            if nid is not None:
                found[nid] = {"id": nid, "name": name, "kind": kind, "lo": lo, "hi": hi}

    for q in (
        # (a) the symbol's own file: `file_path` (C/C++/TS; Ruby/Swift callables, whose type may be
        #     elsewhere) or Roslyn's `file` (C#: a partial class's methods are in several files)
        "MATCH (n) WHERE (n.file_path = $p OR n.file = $p)",
        # (b) symbol under a Module/File container (Python, PL/SQL)
        "MATCH (m)-[:HAS_FUNCTION|HAS_METHOD|HAS_PROCEDURE|HAS_TYPE]->(n) "
        "WHERE (m.file_path = $p OR m.path = $p)",
        # (c) a type (Java/Kotlin/C#/Go/Rust/PHP/Ruby/Swift) or a function (Kotlin/PHP) -> its File via
        #     DEFINED_IN
        "MATCH (n)-[:DEFINED_IN]->(f) WHERE (f.path = $p OR f.file_path = $p)",
        # (d) File -DEFINES-> its functions, methods and types (C/C++/Go/Java/Rust)
        "MATCH (f)-[:DEFINES]->(n) WHERE (f.path = $p OR f.file_path = $p)",
    ):
        add(graph.ro_query(q + ret, {"p": path}).result_set)
    # (e) the methods and nested types a type above declares in its own body
    add(graph.ro_query(
        f"MATCH (t)-[:{_MEMBER_EDGES}*1..3]->(n) WHERE t.id IN $ids "
        "AND n.line_start >= t.line_start AND n.line_end <= t.line_end AND n.file_path IS NULL AND n.file IS NULL "
        "AND NOT ()-[:DEFINES]->(n) AND NOT (n)-[:DEFINED_IN]->()" + ret,
        {"ids": list(found)},
    ).result_set)
    return list(found.values())


# ── the graph's lines ──────────────────────────────────────────────────────────────────
class _Hunk(NamedTuple):
    """`count` lines from `start` of the old side became `new_count` from `new_start` of the new."""

    start: int
    count: int
    new_start: int
    new_count: int
    removed: list[str]

    def reversed(self) -> _Hunk:
        return _Hunk(self.new_start, self.new_count, self.start, self.count, [])


def _hunks(diff: str) -> dict[str, list[_Hunk]]:
    """{new path: its hunks} of a `git diff -U0`."""
    out: dict[str, list[_Hunk]] = {}
    path, hunk, added = None, None, 0
    for line in diff.split("\n"):
        if hunk is not None and len(hunk.removed) < hunk.count and line.startswith("-"):
            hunk.removed.append(line[1:])
        elif added and line.startswith("+"):
            added -= 1
        elif line.startswith("+++ "):
            path = diff_header_path(line[4:])
        elif path is not None and (m := _HUNK.match(line)):
            a, b, c, d = (1 if v is None else int(v) for v in m.groups())
            hunk, added = _Hunk(a, b, c, d, []), d
            out.setdefault(path, []).append(hunk)
    return out


def _old_paths(diff: str) -> dict[str, str]:
    """{new path: old path} of the files a `git diff -U0` renames or copies."""
    out: dict[str, str] = {}
    old, removed, added = None, 0, 0
    for line in diff.split("\n"):
        if removed and line.startswith("-"):  # a removed `-- x` reads `--- x`: not a header
            removed -= 1
        elif added and line.startswith("+"):
            added -= 1
        elif line.startswith("--- "):
            old = diff_header_path(line[4:])
        elif line.startswith("+++ "):
            new = diff_header_path(line[4:])
            if old and new and old != new:
                out[new] = old
        elif m := _HUNK.match(line):
            removed, added = (1 if v is None else int(v) for v in (m[2], m[4]))
    return out


class _Between(NamedTuple):
    """A change between two lines of the version the graph holds."""

    above: int
    below: int


def _touches(s: dict, change) -> bool:
    """Whether `change`, a (first, last) line range or a `_Between`, is in the symbol `s`."""
    if isinstance(change, _Between):
        return s["lo"] <= change.above and change.below <= s["hi"]
    return s["lo"] <= change[1] and s["hi"] >= change[0]


# a blank line, a comment, a C preprocessor line; in JavaScript `#two() {` is a private method
_NO_CODE = re.compile(r"\s*(#(?!\[)|//|/\*|\*(?!\w)|--|$)")
_NO_CODE_JS = re.compile(r"\s*(//|/\*|\*(?!\w)|$)")
_CLOSES = re.compile(r"\s*([)\]}{]|end\b)")


def _closes_block(line: str) -> bool:
    """Whether `line` ends with a `}` (and maybe `;`), comments after it or not."""
    at = len(line)
    while (at := line.rfind("}", 0, at)) >= 0:
        rest = line[at + 1:].strip().removeprefix(";").lstrip()
        while rest.startswith("/*") and (end := rest.find("*/", 2)) >= 0:
            rest = rest[end + 2:].lstrip()
        if not rest or rest.startswith("//"):
            return True
    return False


_ATTRIBUTE = {".cs": "[", ".rs": "#[", ".php": "#["}  # what a decorator starts with, where that isn't `@`
# a declaration up to its parameters; a Go method has its receiver before its name
_DECLARED = re.compile(r"(?:\s*func\s*\([^)]*\)\s*)?[^(]*(?=\()")


def _no_code(path: str) -> re.Pattern:
    """What matches the lines of `path` that hold no code."""
    return _NO_CODE_JS if re.search(r"\.[cm]?[jt]sx?$", path) else _NO_CODE


def _depth(line: str) -> int:
    """How deep a line is indented. A `}` or `) -> int:` is deeper than the line it belongs to."""
    return 2 * (len(line) - len(line.lstrip())) + bool(_CLOSES.match(line))


class _Side:
    """One side of a diff of a file, beside the version the graph holds: `hunks` make this side of it.
    `starts`: the lines of that version a symbol starts on."""

    def __init__(self, lines: list[str], hunks: list[_Hunk], path: str, starts: set[int]):
        suffix = PurePosixPath(path).suffix
        self.lines, self.no_code = lines, _no_code(path)
        self.mark, self.python = _ATTRIBUTE.get(suffix, "@"), suffix in (".py", ".pyi")
        self.held: dict[int, int] = {}  # the line of that version each line is
        # a declaration that moved or whose signature changed is still that declaration
        gone: dict[str, set[int]] = {}
        for h in hunks:
            for i, text in enumerate(h.removed, h.start):
                if i in starts and (name := _DECLARED.match(text)):
                    gone.setdefault(name[0], set()).add(i)
        renamed: set[int] = set()  # lines in the place of a declaration, as deep as it was
        line = at = 1
        for h in hunks:
            until = h.new_start if h.new_count else h.new_start + 1
            self.held.update(zip(range(line, until), range(at, at + until - line)))
            line, at = until + h.new_count, h.start + h.count if h.count else h.start + 1
            depths = {_depth(text) for i, text in enumerate(h.removed, h.start) if i in starts}
            for i in range(until, min(line, len(lines) + 1)):
                name = _DECLARED.match(lines[i - 1])
                was = gone.get(name[0], set()) if name else set()
                was = {w for w in was if h.start <= w < h.start + h.count} or was
                if len(was) == 1:
                    self.held[i] = min(was)
                elif _depth(lines[i - 1]) in depths:
                    renamed.add(i)
        self.held.update(zip(range(line, len(lines) + 1), range(at, at + len(lines))))
        self.parent: dict[int, int | None] = {}  # the line each line is indented under
        above: list[int] = []
        for i, text in enumerate(lines, 1):
            depth = _depth(text)
            under = [a for a in above if _depth(lines[a - 1]) < depth]
            self.parent[i] = under[-1] if under else None
            if not self.no_code.match(text):
                above = [*under, i]
            # git pairs equal lines, also of two functions: the same line is under the same line, or is a
            # method of a class that was renamed
            if under and under[-1] not in self.held and not _CLOSES.match(text) and not (
                    under[-1] in renamed and self.held.get(i) in starts):
                self.held.pop(i, None)
        self._held_lines = sorted(self.held)
        self._decorated: dict[int, int | None] = {}  # _declaration's answers
        self.here = {held: line for line, held in self.held.items()}  # `held` the other way round

    def _within(self, line: int) -> list[int]:
        """`line`, the line it is indented under, the one that is under, ..."""
        out: list[int] = [line]
        while (up := self.parent[out[-1]]) is not None:
            out.append(up)
        return out

    def _decorates(self, line: int) -> bool:
        """Whether a decorator or an attribute starts on `line`, and nothing else is there."""
        text = self.lines[line - 1].strip()
        if self.python or not text.startswith(self.mark):
            return text.startswith(self.mark)
        while text.startswith(self.mark):  # `@Test void one() {` and `#[inline] fn one() {` are the declaration
            text = text.removeprefix("#") if "[" in self.mark else re.sub(r"^@[\w.:]*\s*", "", text)
            if text.startswith(("(", "[")):
                depth = 0
                for at, c in enumerate(text):
                    depth += (c in "([{") - (c in ")]}")
                    if not depth:
                        break
                else:
                    return True  # goes on below
                text = text[at + 1:].lstrip()
        return not text or text.startswith("//")

    def _declaration(self, start: int) -> int | None:
        """The line of the declaration below the decorator that starts on line `start`."""
        if start not in self._decorated:
            depth = _depth(self.lines[start - 1])
            self._decorated[start] = next(
                (i for i in range(start + 1, len(self.lines) + 1) if not self.no_code.match(self.lines[i - 1])
                 and _depth(self.lines[i - 1]) <= depth and not self._decorates(i)), None)
        return self._decorated[start]

    def change(self, line: int):
        """Where the graph's version has the changed `line` (see _touches); None for nowhere. A line of
        a decorator is a change of the declaration below it. One that version doesn't have belongs to
        the closest it does have of the lines it is indented under."""
        if line > len(self.lines):
            return None
        if not self.lines[line - 1].strip():  # a blank line: of what holds the lines around it (a string's)
            return (self.held[line],) * 2 if line in self.held else self._around(line)
        if start := next((i for i in self._within(line) if self._decorates(i)), None):
            line = self._declaration(start) or line
        within = self._within(line)
        if held := next((self.held[i] for i in within if i in self.held), None):
            return held, held
        if len(within) > 1:
            return None  # in a declaration that version doesn't have
        return self._around(line)

    def place(self, lo: int, hi: int) -> tuple[int, int] | None:
        """The lines of this side that are the declaration on lines `lo` to `hi` of the version the
        graph holds; None when nothing is left of it."""
        kept = (i for at in range(lo, hi + 1) if (i := self.here.get(at)) and not self.no_code.match(self.lines[i - 1]))
        first = self.here.get(lo) or next(kept, None)
        if first is None:
            return None
        # on through the lines indented under it, and those that were in it (a string's, at the margin),
        # up to the last of those at least: a line edited at the margin between them is in it too
        last, depth = first, _depth(self.lines[first - 1])
        tail = max((i for at in range(lo, hi + 1) if (i := self.here.get(at))), default=first)
        if (end := self.here.get(hi)) and end >= first and _closes_block(self.lines[end - 1]):
            return first, end  # its closing brace is still its last line: what follows isn't in it
        for i in range(first + 1, len(self.lines) + 1):
            text = self.lines[i - 1]
            if not self.python and text.lstrip().startswith("}") and _depth(text) == depth + 1 and _closes_block(text) \
                    and not lo <= self.held.get(i, 0) < hi:
                return first, i  # its closing brace, rewritten: what follows isn't in it
            if not self.no_code.match(text):
                # a `{` as deep as the `}` above it is another block (Java's `{ x = 1; }` in a class)
                block = text.lstrip().startswith("{") and _closes_block(self.lines[last - 1])  # `int one() { return 1; }` too
                if (block and _depth(text) == depth + 1 or i > tail and _depth(text) <= depth) \
                        and not lo <= self.held.get(i, 0) <= hi:
                    break
                last = i
        return first, last

    def _around(self, line: int) -> _Between | None:
        """Between the lines of that version nearest above and below `line`; None at the end."""
        at = bisect(self._held_lines, line)
        if at == len(self._held_lines):
            return None
        return _Between(self.held[self._held_lines[at - 1]] if at else 0, self.held[self._held_lines[at]])


def _translate(asked: list[_Hunk], old: _Side, new: _Side, no_code=((), ())) -> list:
    """The `asked` hunks, a diff's own, as changes to the version the graph holds: the lines they
    remove by the diff's old side, those they add by its new side. `no_code`: the lines of either
    side whose change doesn't count."""
    found = {old.change(i) for h in asked for i in range(h.start, h.start + h.count) if i not in no_code[0]}
    found |= {new.change(i) for h in asked for i in range(h.new_start, h.new_start + h.new_count) if i not in no_code[1]}
    return [c for c in found if c]


class DiffSides(NamedTuple):
    """A diff `git_diff` gave and what it was asked for, so impact_of_diff can compare either side
    of it with the version the graph holds."""

    diff: str
    base: str | None = None
    head: str | None = None
    staged: bool = False

    @property
    def new(self) -> str | None:
        """The new side as `git show <rev>:path` takes it; None for the working tree."""
        return self.head if self.base and self.head else ("" if self.staged else None)

    @property
    def old(self) -> str:
        return self.base or "HEAD"


def _file_lines(repo: str, rev: str | None, path: str) -> list[str]:
    """The lines of `path` (named from `repo`) at `rev`, "" for the index, None for the working
    tree; [] when it isn't there."""
    try:
        if rev is None:
            file = Path(repo) / path
            # a link to a device or a pipe would never end; one out of the folder isn't the change's
            if not file.is_file() or not file.resolve().is_relative_to(Path(repo).resolve()):
                return []
            raw = file.read_bytes()
        else:
            raw = subprocess.run(["git", "-C", repo, "cat-file", "blob", f"{rev}:./{path}"],
                                 capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return raw.decode("utf-8", "replace").split("\n")


def _as_synced(graph, symbols, resolved: dict[str, tuple[str, set[str]]], changed, projects: dict[str, _Project],
               repo: str, sides: DiffSides) -> tuple[dict[tuple[str, str], list], set[str]]:
    """({(diff path, project id): its changes in the lines of the version that project holds}, the
    paths whose version isn't known). `symbols`: the graph's _file_symbols, by path.

    A diff's line numbers are those of its new side, while the graph's are those of the last sync --
    by default the last commit, so an uncommitted edit shifts every line below it. git says how
    that version became each side, from the commit the project recorded (see _translate). A file
    that had uncommitted edits at the sync is in no commit: its lines are taken as they are, and the
    path is unsure unless the graph's symbols are still where it has them."""
    out: dict[tuple[str, str], list] = {}
    unsure: set[str] = set()
    asked, renamed = _hunks(sides.diff), _old_paths(sides.diff)
    files = {p: found for p, found in resolved.items() if changed[p] != [_FULL_SPAN]}  # deleted: every symbol, wherever it was
    for path, pid, known, from_old, from_new in _since_sync(files, projects, repo, sides):
        lines = _file_lines(repo, sides.new, path)
        if not known and not _in_place(graph, resolved[path][0], pid, projects, lines):
            unsure.add(path)
        hunks = asked.get(path, [])
        # no `from_new`: the graph holds the new side
        to_old = from_old if from_new else [h.reversed() for h in hunks]
        starts = {s["lo"] for s in symbols(resolved[path][0])}
        old_lines = _file_lines(repo, sides.old, renamed.get(path, path))  # a renamed file's old side
        out[path, pid] = _translate(hunks, _Side(old_lines, to_old, path, starts),
                                    _Side(lines, from_new, path, starts))
    return out, unsure


def _since_sync(files: dict[str, tuple[str, set[str]]], projects: dict[str, _Project], repo: str, sides: DiffSides
                ) -> Iterator[tuple[str, str, bool, list[_Hunk], list[_Hunk]]]:
    """(diff path, project id, whether a commit holds the version of the file that project holds, the
    hunks from that version to the diff's old side, those to its new side), for each project of each
    file. No hunks to the new side: that version is the new side, or isn't known."""
    by_commit: dict[str | None, list[tuple[str, str]]] = {}
    for path, (graph_path, owners) in files.items():
        for pid in owners:
            pr = projects.get(pid)
            commit = pr.commit if pr and graph_path not in pr.dirty else None
            by_commit.setdefault(commit, []).append((path, pid))
    for commit, pairs in by_commit.items():
        from_old = from_new = {}
        if commit:
            among = {"relative": True, "paths": sorted({p for p, _ in pairs})}
            try:
                from_new = _hunks(git_diff(repo, commit, sides.head if sides.base else None, staged=sides.staged, **among))
                if from_new:
                    from_old = _hunks(git_diff(repo, commit, sides.old, **among))
            except (subprocess.CalledProcessError, OSError):
                commit, from_old, from_new = None, {}, {}  # a commit this clone doesn't have
        for path, pid in pairs:
            yield path, pid, bool(commit), from_old.get(path, []), from_new.get(path, [])


def _in_place(graph, graph_path: str, pid: str, projects, lines: list[str]) -> bool:
    """Whether the project's symbols of a file are in `lines` where the graph has them."""
    syms = {s["id"]: s for s in _file_symbols(graph, graph_path) if _project_of(s["id"], projects) == pid}
    rows = graph.ro_query(
        f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids AND n.source IS NOT NULL RETURN n.id, n.source",
        {"ids": list(syms)}).result_set

    def grew(s: dict) -> bool:  # goes on below its end
        below = next((ln for ln in lines[s["hi"]:] if not _no_code(graph_path).match(ln)), "")
        return _depth(below) > _depth(lines[s["lo"] - 1]) + 1

    return bool(rows) and all(src.strip() in "\n".join(lines[syms[i]["lo"] - 1:syms[i]["hi"]])
                              and not grew(syms[i]) for i, src in rows if src.strip())


def _innermost(syms: list[dict], ranges, fields: dict[str, list[tuple[int, int]]] | None = None) -> list[dict]:
    """`syms` without each one that is not a callable and whose changed lines all lie inside
    callables it holds. A class's span holds its methods' spans, so a change inside a method body
    overlaps both -- but it is the method's change: whoever uses the class at all (a constructor
    that takes it, a field of its type) is not its blast radius. A type stays when a changed line
    is outside its callables (a field, its signature). A callable declared in the type's header --
    one that starts on the type's first line, or holds one of the type's `fields` (Kotlin's primary
    constructor, whose `val`s are the class's properties) -- is the header, not a body inside it."""
    fields = fields or {}
    bodies = sorted((s["lo"], s["hi"]) for s in syms if s["kind"] in _CALLABLE_KINDS)
    keep = []
    for s in syms:
        own = fields.get(s["id"], ())
        inner = [(lo, hi) for lo, hi in bodies if s["lo"] <= lo and hi <= s["hi"] and lo != s["lo"]
                 and not any(lo <= a and b <= hi for a, b in own)]

        def outside(change) -> bool:
            if isinstance(change, _Between):
                return not any(_touches({"lo": lo, "hi": hi}, change) for lo, hi in inner)
            return _line_outside(max(change[0], s["lo"]), min(change[1], s["hi"]), inner)

        if s["kind"] in _CALLABLE_KINDS or any(outside(c) for c in ranges if _touches(s, c)):
            keep.append(s)
    return keep


def _field_spans(graph, type_ids: list[str], path: str) -> dict[str, list[tuple[int, int]]]:
    """{type id: the line spans of its fields in the file `path`}, for the types that have fields
    with spans. A field that names its own file (a reopened Ruby class, a partial C# class) counts
    only in that file: its lines mean nothing against another file's."""
    spans: dict[str, list[tuple[int, int]]] = {}
    for tid, lo, hi in graph.ro_query(
        "MATCH (t)-[:HAS_FIELD]->(f) WHERE t.id IN $ids AND f.line_start > 0 AND f.line_end IS NOT NULL "
        "AND coalesce(f.file_path, f.file, $p) = $p RETURN t.id, f.line_start, f.line_end",
        {"ids": type_ids, "p": path},
    ).result_set:
        spans.setdefault(tid, []).append((lo, hi))
    return spans


def _line_outside(lo: int, hi: int, spans: list[tuple[int, int]]) -> bool:
    """Whether a line of lo..hi is in none of `spans` (sorted by start)."""
    for a, b in spans:
        if a > lo:
            return True
        lo = max(lo, b + 1)
        if lo > hi:
            return False
    return lo <= hi


class _Mapped(NamedTuple):
    symbols: list[dict]
    paths: set[str]  # the diff paths that produced a symbol
    ambiguous: dict[str, list[str]]  # {diff path: the projects it mapped symbols in}, where more than one
    indexed: set[str]  # the diff paths the graph has symbols with line spans in, changed or not
    unsure: set[str]  # those whose lines may not be the graph's (see _as_synced)


def _map_diff(graph, changed: dict[str, list[tuple[int, int]]], projects: dict[str, _Project],
              repo: str | None, sides: DiffSides | None = None) -> _Mapped:
    """See symbols_in_ranges and _Mapped. With `sides`, the diff's lines are turned into the graph's
    (see _as_synced); without, they are taken for the graph's."""
    pids = list(projects)
    found: dict[str, dict] = {}
    mapped_paths: set[str] = set()
    ambiguous: dict[str, list[str]] = {}
    resolved = _resolve_paths(graph, changed, projects, repo)
    symbols = cache(partial(_file_symbols, graph))
    synced, unsure = _as_synced(graph, symbols, resolved, changed, projects, repo, sides) if repo and sides else ({}, set())
    for path, (graph_path, owners) in resolved.items():
        by_project: dict[str, list[dict]] = {}
        for s in sorted(symbols(graph_path), key=lambda s: (s["lo"], s["id"])):
            owner = _project_of(s["id"], pids)
            if owner in owners or not pids:  # no Project nodes: nothing to scope by
                if any(_touches(s, c) for c in synced.get((path, owner), changed[path])):
                    by_project.setdefault(owner, []).append(s)
        types = [s["id"] for syms in by_project.values() for s in syms if s["kind"] not in _CALLABLE_KINDS]
        fields = _field_spans(graph, types, graph_path) if types else {}
        for owner, syms in by_project.items():
            for s in _innermost(syms, synced.get((path, owner), changed[path]), fields):
                found[s["id"]] = {"id": s["id"], "name": s["name"], "kind": s["kind"]}
                mapped_paths.add(path)
        if len(by_project) > 1:
            ambiguous[path] = sorted(by_project)
    # a file whose symbols have no line spans (C# without Roslyn) can't say no symbol changed: unmapped
    spanned = {p for p, (graph_path, _) in resolved.items() if symbols(graph_path)}
    return _Mapped(list(found.values()), mapped_paths, ambiguous, spanned, unsure)


def symbols_in_ranges(graph, changed: dict[str, list[tuple[int, int]]], *,
                      repo: str | None = None) -> tuple[list[dict], set[str]]:
    """(symbols, mapped_paths): graph symbols whose source span overlaps any changed line range
    (deduped), and the set of diff paths that produced at least one symbol. Covers the
    file<->symbol attachments used across ingestors (see module docstring), keeps only the
    innermost symbol a change is in (see _innermost), and matches each diff path to a project's
    file (see _resolve_paths; `repo` is the folder the diff was taken in, if known). A path that
    yields nothing (config/docs, or an unindexed file) is absent from `mapped_paths`."""
    mapped = _map_diff(graph, changed, _projects(graph), repo)
    return mapped.symbols, mapped.paths


# ── impact ─────────────────────────────────────────────────────────────────────────────
def _looks_like_test(name: str, node_id: str, test_role: str | None = None) -> bool:
    """Whether a symbol is a test: by the `test_role` its ingestor read from the code, else by its name
    or id. A `support` symbol only helps tests, so reaching it covers nothing."""
    if test_role:
        return test_role == "test"
    n = (name or "").lower()
    return n.startswith("test") or n.endswith("_test") or "/test" in node_id.lower()


def impact_of_diff(
    graph,
    changed: dict[str, list[tuple[int, int]]],
    *,
    max_depth: int = _DEFAULT_MAX_DEPTH,
    limit: int | None = _DEFAULT_LIMIT,
    offset: int = 0,
    repo: str | None = None,
    sides: DiffSides | None = None,
) -> dict:
    """Blast-radius report for a parsed diff. `changed` is {path: [(lo, hi)]} (see
    parse_unified_diff); `repo` is the folder the diff was taken in, when the caller ran git
    itself (see _resolve_paths), and `sides` what it asked for: with both, the diff's lines are
    matched to the graph's even when the graph is behind the change (see _as_synced). Returns the changed symbols, the reverse-dependency closure (with
    direct-vs-transitive split), API endpoints reached, tests covering it, cross-service
    consumers, and human-readable flags. Pure graph reads.

    The closure is always walked in full, so every summary -- `total_affected`, the endpoints,
    tests and cross-service consumers, the flags -- covers the WHOLE blast radius. Only the
    `affected` detail list (and the direct/transitive name lists drawn from it) is paged:
    `limit` entries from `offset`, ordered by hop then id, so pages are stable. `next_offset`
    is where the next page starts, None on the last; `limit` None or 0 returns them all. The
    measured coverage (`tests_covering_measured` / `_by_symbol`) is keyed by changed symbol, not by
    the blast radius, so it is never paged; the MCP tool trims its ids separately (cap_measured_tests)."""
    check_page(limit, offset)
    reader = graph if isinstance(graph, GraphWriter) else GraphWriter(graph)  # reads carry the query timeout
    # The server's RESULTSET_SIZE cap would silently drop rows past it -- a file's symbols, a hop's
    # callers: lift it, and if this connection can't, watch every read (the diff mapping's too) for one
    # that reached it, so the report says it is incomplete.
    reader = _CapWatch(reader, read_cap(graph))
    projects = _projects(reader)
    pids = list(projects)
    mapped = _map_diff(reader, changed, projects, repo, sides)
    changed_syms, ambiguous = mapped.symbols, mapped.ambiguous
    changed_ids = [s["id"] for s in changed_syms]
    # a name that isn't UTF-8 is shown with its stray bytes escaped (`caf\\xe9.py`): its lone
    # surrogates can't be written out (JSON, a terminal)
    unmapped = sorted(p if is_storable_path(p) else p.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
                      for p in changed if p not in mapped.indexed)
    # files the graph has, changed where it has no symbol: imports, comments, a function it hasn't seen
    no_symbol = sorted(mapped.indexed - mapped.paths)
    stale_files = sorted(mapped.unsure)
    stale = [stale_warning(stale_files)] if stale_files else []

    if not changed_ids:
        empty = {
            "changed_symbols": [],
            "unmapped_files": unmapped,
            "no_symbol_files": no_symbol,
            "stale_files": stale_files,
            "impact": _empty_impact(),
            "flags": ["no graph symbols overlap the changed lines ("
                      + ("only imports, comments or new code changed there" if no_symbol and not unmapped else
                         "config/docs-only change, or graph not indexed for these files") + ")", *stale],
            "truncated": reader.hit,
            "offset": offset or 0,
            "next_offset": None,
        }
        if reader.hit:
            empty["server_capped"] = True
            empty["flags"].append(_capped_flag(reader.cap))
        return empty

    base_projects = {_project_of(i, pids) for i in changed_ids}
    pattern = "|".join(DEFAULT_IMPACT_EDGE_TYPES)  # edge types are our own constants -> safe to interpolate

    # Breadth-first, one hop per query, from the changed symbols' :Entity id index (chunked
    # `c.id IN $ids` seeks, #975): each level's rows are distinct neighbours of the frontier, so no
    # variable-length pattern enumerates paths, and nothing is capped -- the closure is complete.
    # Two nodes may share an id under different labels, so the walk follows (id, label) pairs: a
    # node that merely shares a frontier node's id is not a step on the path, and its dependents
    # are not reached through it. The report lists each id once, at the hop it was first reached.
    frontier = {(s["id"], s.get("kind")) for s in changed_syms}
    visited = set(frontier)
    changed_set = set(changed_ids)
    found: dict[str, tuple] = {}
    for hop in range(1, max_depth + 1):
        if not frontier:
            break
        nxt: set[tuple] = set()
        rows = ro_rows_chunked(
            reader,
            f"MATCH (c:{SHARED_NODE_LABEL}) WHERE c.id IN $ids "
            f"MATCH (dep:{SHARED_NODE_LABEL})-[r:{pattern}]->(c) WHERE NOT {_ASYNC_HOP} "
            f"RETURN DISTINCT c.id, {semantic_label('c')}, dep.id, dep.name, {semantic_label('dep')}, dep.test_role",
            {"ids": sorted({i for i, _k in frontier})},
            "ids",
        )
        for cid, ckind, nid, name, kind, role in sorted(rows, key=lambda r: tuple(str(v) for v in r)):
            if nid is None or (cid, ckind) not in frontier or (nid, kind) in visited:
                continue
            visited.add((nid, kind))
            nxt.add((nid, kind))
            if nid not in changed_set and nid not in found:
                found[nid] = (nid, name, kind, hop, role)
        frontier = nxt

    everything = sorted(found.values(), key=lambda r: (r[3], r[0]))
    all_ids = [r[0] for r in everything]
    total = len(everything)
    start, end, next_offset = page_bounds(limit, offset, total)
    page = everything[start:end]

    affected = [{"id": nid, "name": name, "kind": kind, "direct": hop == 1} for nid, name, kind, hop, _role in page]

    endpoints = _endpoint_names(ro_rows_chunked(
        reader,
        f"MATCH (m:{SHARED_NODE_LABEL}) WHERE m.id IN $ids "
        "MATCH (m)-[r:EXPOSES_ENDPOINT]->(e) RETURN DISTINCT m.id, e.id, e.name, r.provenance",
        {"ids": all_ids + changed_ids},
        "ids",
    ))
    tests = sorted({name for nid, name, _k, _h, role in everything if _looks_like_test(name, nid, role)})
    # Measured coverage (#1029): the tests a coverage run saw execute each changed symbol, recorded as
    # `(test)-[:COVERS]->(symbol)` by `auryn coverage ingest`, named by their runner ids (`test_ids`,
    # what `tests-for` prints), else by name. Aggregated in the query -- one row per changed symbol,
    # never one per test -- so a function every test runs can't overflow the server's result-size cap.
    by_symbol: dict[str, set[str]] = {}
    for cid, runner_ids in ro_rows_chunked(
        reader,
        f"MATCH (c:{SHARED_NODE_LABEL}) WHERE c.id IN $ids "
        f"MATCH (t:{SHARED_NODE_LABEL})-[:COVERS]->(c) "
        "UNWIND coalesce(t.test_ids, [t.name]) AS rid "
        "RETURN c.id, collect(DISTINCT rid)",
        {"ids": changed_ids},
        "ids",
    ):
        by_symbol.setdefault(cid, set()).update(str(r) for r in runner_ids or () if r)
    tests_by_symbol = {cid: sorted(rids) for cid, rids in sorted(by_symbol.items()) if rids}
    tests_measured = sorted(set().union(*tests_by_symbol.values()))
    cross = sorted({_project_of(i, pids) for i in all_ids} - base_projects - {""})

    flags: list[str] = list(stale)
    if cross:
        flags.append(f"cross-service: change reaches {len(cross)} other service(s): {', '.join(cross)}")
    if endpoints:
        flags.append(f"reaches {len(endpoints)} API endpoint(s)")
    if all_ids and not (tests or tests_measured):
        flags.append("no test coverage found on the blast radius")
    if next_offset is not None:
        flags.append(f"listing {len(affected)} of {total} affected nodes -- the next page starts at offset "
                     f"{next_offset}; the summaries above cover all {total}")
    if reader.hit:
        flags.append(_capped_flag(reader.cap))
    if ambiguous:
        flags.append(
            f"{len(ambiguous)} changed file(s) exist in more than one project of this graph and were "
            f"mapped in each: {', '.join(sorted(ambiguous))} -- put the repo's folder in front of a "
            "path to pick its project")

    report = {
        "changed_symbols": changed_syms,
        "unmapped_files": unmapped,
        "no_symbol_files": no_symbol,
        "stale_files": stale_files,
        "impact": {
            "total_affected": total,
            "direct_count": sum(1 for r in everything if r[3] == 1),
            "direct_callers": sorted(a["name"] for a in affected if a["direct"]),
            "transitive": sorted(a["name"] for a in affected if not a["direct"]),
            "api_endpoints_reached": endpoints,
            "tests_covering": tests,
            "tests_covering_measured": tests_measured,
            "tests_covering_by_symbol": tests_by_symbol,
            "cross_service_consumers": cross,
            "affected": affected,  # this page, with ids -> pivot via who_calls/get_context
        },
        "flags": flags,
        "offset": start,
        "next_offset": next_offset,
        # this page is not the whole list (see next_offset), or the server's cap cut a read
        "truncated": start > 0 or next_offset is not None or reader.hit,
    }
    if reader.hit:
        report["server_capped"] = True
    return report


def stale_warning(files: list[str]) -> str:
    """What to say of a report's `stale_files`: see _as_synced."""
    named = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
    return (f"{named} changed since the graph was synced, from a version no commit holds: "
            "the changed symbols there may be wrong -- run `auryn sync`, then ask again")


def _capped_flag(cap: int | None) -> str:
    return (f"incomplete: a read reached the server's RESULTSET_SIZE cap ({cap}), which this connection can't "
            "lift -- the changed symbols or blast radius may be missing nodes (set RESULTSET_SIZE -1 on the server)")


class _CapWatch:
    """A reader that notes whether any read came back with as many rows as the server's RESULTSET_SIZE
    `cap` (None: no cap) -- i.e. may have been cut short by it."""

    def __init__(self, reader, cap: int | None) -> None:
        self._reader, self.cap, self.hit = reader, cap, False

    def ro_query(self, cypher: str, params: dict | None = None):
        result = self._reader.ro_query(cypher, params)
        if self.cap is not None and len(result.result_set) >= self.cap:
            self.hit = True
        return result


def _endpoint_names(rows) -> list[str]:
    """The names of the endpoints in `rows` ((handler id, endpoint id, name, edge provenance)), one
    per route. A handler exposes the route it declares (`GET /orders/{id}`) and, once the HTTP
    stitch has matched calls to it, the call sites' endpoints too (`http-stitch` edges to
    `GET /orders/42`, `ANY /orders/{param}`, ...): those are aliases of the declared route, so a
    handler's stitched endpoints count only when it declares none. Two declarations of one route
    (parameters named differently) are reported once, by the declared name -- across handlers too:
    one handler's stitched fallback never names a route another handler declares."""
    by_handler: dict = {}
    for mid, eid, name, prov in rows:
        if name:
            by_handler.setdefault(mid, []).append((eid, name, prov))
    picked = []  # (a stitched fallback?, an extern:// id?, name): declarations sort first
    for eps in by_handler.values():
        declared = [e for e in eps if e[2] != _STITCH_PROVENANCE]
        picked += [(not declared, str(eid).startswith("extern://"), str(name)) for eid, name, _ in declared or eps]
    names: dict[str, str] = {}
    for _fallback, _extern, name in sorted(picked):
        names.setdefault(_route_key(name), name)
    return sorted(names.values())


def _route_key(name: str) -> str:
    """An endpoint name with its path parameters blanked, its path lowercased and its empty
    segments dropped -- the way the HTTP stitch matches a call to a route. A name that is not
    `VERB route` (a GraphQL field, a gRPC method) is its own key, case and all: `user` and `User`
    are two fields."""
    verb, http, route = name.partition(" ")
    if not http:
        return name
    return f"{verb.upper()} /" + "/".join(_parts(_ROUTE_PARAM.sub("{}", route).lower()))


MEASURED_TESTS_PER_SYMBOL = 20  # covering-test ids an agent-facing answer lists per changed symbol


def cap_measured_tests(report: dict, per_symbol: int = MEASURED_TESTS_PER_SYMBOL) -> dict:
    """`report` (an impact_of_diff report) with its measured coverage cut to fit an agent's context:
    a function the whole suite runs has every test id of the suite. Each changed symbol keeps its
    count and at most `per_symbol` ids (`{"count", "tests"}`); `tests_covering_measured` keeps the
    union of those, with `tests_covering_measured_count` the real total, and a `tests_covering_truncated`
    note says how to ask for every id (`tests_per_symbol=0`). A report under the cap only gains the counts.
    The CLI and the Python API keep the full lists; this is for the MCP answer."""
    imp = report.get("impact") or {}
    by_symbol = imp.get("tests_covering_by_symbol")
    if not isinstance(by_symbol, dict):
        return report
    measured = imp.get("tests_covering_measured") or []
    capped = {sid: {"count": len(tests), "tests": tests[:per_symbol]} for sid, tests in by_symbol.items()}
    cut = any(len(tests) > per_symbol for tests in by_symbol.values())
    out_imp = {**imp, "tests_covering_by_symbol": capped, "tests_covering_measured_count": len(measured)}
    if cut:
        out_imp["tests_covering_measured"] = sorted({t for c in capped.values() for t in c["tests"]})
        out_imp["tests_covering_truncated"] = (
            f"at most {per_symbol} covering tests listed per symbol (see each symbol's count); "
            "call again with tests_per_symbol=0 for every id")
    return {**report, "impact": out_imp}


def _empty_impact() -> dict:
    return {
        "total_affected": 0,
        "direct_callers": [],
        "transitive": [],
        "api_endpoints_reached": [],
        "tests_covering": [],
        "tests_covering_measured": [],
        "tests_covering_by_symbol": {},
        "cross_service_consumers": [],
        "affected": [],
        "direct_count": 0,
    }
