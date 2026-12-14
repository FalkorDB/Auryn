"""Diff / PR-aware impact -- "what will this break?".

Turns a git diff into a blast-radius report:
  1. parse the diff into changed line ranges per file (`parse_unified_diff`);
  2. map those ranges to graph symbols by line-span overlap (`symbols_in_ranges`);
  3. walk the reverse-dependency closure -- who transitively CALLS/DEPENDS_ON the changed
     symbols -- and enrich it with API endpoints reached, tests covering it, and cross-service
     consumers (`impact_of_diff`).

Reuses the same edge set as graph_queries.impact_of and the graph's existing `line_start`/
`line_end` + cross-repo id-prefix convention; only the diff->symbol mapping and report assembly
are new. The symbol mapping handles the four ways ingestors attach a file to a symbol: a
`file_path` on the symbol itself (C/C++/TS), a containing `Module`/`File` via `HAS_*` (Python,
PL/SQL), an incoming `DEFINED_IN` (Go/Java/Rust/PHP types), or an outgoing `DEFINES` from the
File (Go/Java/Rust functions and methods).
"""

from __future__ import annotations

import re
import subprocess

from auryn.core.graph_client import (
    SHARED_NODE_LABEL,
    GraphWriter,
    ro_rows_chunked,
    semantic_label,
)
from auryn.core.graph_queries import DEFAULT_IMPACT_EDGE_TYPES, check_page, page_bounds

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_FULL_SPAN = (0, 10**9)  # a deleted file: treat every symbol it held as changed
_DEFAULT_MAX_DEPTH = 4
_DEFAULT_LIMIT = 500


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
    plain `diff -u` puts a tab and a timestamp there."""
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
        out += ch.encode("utf-8")
        i += 1
    return _strip_ab(out.decode("utf-8", errors="replace"))


def parse_unified_diff(text: str) -> tuple[dict[str, list[tuple[int, int]]], list[str]]:
    """Parse `git diff` output (ideally `-U0`) into ({new_path: [(lo, hi) changed line ranges]},
    [deleted_paths]). Ranges are in the NEW file; a deleted file gets a full-span range so all its
    symbols count as changed. A pure-add file contributes no reverse-dependency impact (nothing
    references brand-new code yet), so its ranges are recorded but usually map to nothing upstream."""
    changed: dict[str, list[tuple[int, int]]] = {}
    deleted: list[str] = []
    old_path: str | None = None
    new_path: str | None = None
    for line in text.splitlines():
        if line.startswith("--- "):
            old_path = diff_header_path(line[4:])
        elif line.startswith("+++ "):
            new_path = diff_header_path(line[4:])
            if new_path is None and old_path is not None:  # +++ /dev/null -> file deleted
                deleted.append(old_path)
        elif line.startswith("@@") and new_path is not None:
            m = _HUNK.match(line)
            if not m:
                continue
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            hi = start if count == 0 else start + count - 1  # count 0 = deletion at `start`
            changed.setdefault(new_path, []).append((start, hi))
    for path in deleted:
        changed.setdefault(path, []).append(_FULL_SPAN)
    return changed, deleted


def git_toplevel(path: str) -> str:
    """The top folder of the git work tree `path` is in. Raises CalledProcessError outside one."""
    return subprocess.run(
        ["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
    ).stdout.rstrip("\n")  # only git's newline: a folder name may end in a space


def git_diff(repo_dir: str, base: str | None = None, head: str | None = None, *, staged: bool = False,
             relative: bool = False) -> str:
    """Unified diff (`-U0`, exact changed lines) for the requested range: `base..head` if both
    given, `base` vs the working tree if only base, staged changes with `staged=True`, else all
    uncommitted changes vs HEAD. Paths are relative to the top of the repository, wherever in it
    `repo_dir` is. `relative=True` is for a caller that has resolved `repo_dir` to the folder its
    graph was indexed from: paths are then relative to that folder, and the diff is limited to
    it -- a graph indexed from a subfolder stores its paths that way. Raises CalledProcessError
    if git fails."""
    cmd = ["git", "-C", repo_dir, "diff", "-U0", "--no-color", *(["--relative"] if relative else [])]
    if base and head:
        cmd += [base, head]
    elif base:
        cmd += [base]
    elif staged:
        cmd += ["--staged"]
    else:
        cmd += ["HEAD"]
    # `base`/`head` come from the caller (the impact_of_diff MCP tool, --base/--head). One that
    # starts with `-` would run as a git option (`--output=<file>` overwrites that file), so it is
    # refused here the way git refuses any other bad revision. Checked in Python rather than with
    # git's `--end-of-options`: that flag needs git 2.24, and this must hold on any git.
    for rev in (base, head):
        if rev and rev.startswith("-"):
            raise subprocess.CalledProcessError(129, cmd, stderr=f"fatal: bad revision '{rev}'")
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


# ── symbol mapping ─────────────────────────────────────────────────────────────────────
def _project_of(node_id: str) -> str:
    """A node's owning project id -- `scheme://name`, the stable prefix every one of a project's
    ids carries. Two symbols with different project ids belong to different repos/services."""
    if "://" not in node_id:
        return ""
    scheme, rest = node_id.split("://", 1)
    return f"{scheme}://{rest.split('/', 1)[0]}"


def symbols_in_ranges(graph, changed: dict[str, list[tuple[int, int]]]) -> tuple[list[dict], set[str]]:
    """(symbols, mapped_paths): graph symbols whose source span overlaps any changed line range
    (deduped), and the set of diff paths that produced at least one symbol. Covers the four
    file<->symbol attachments used across ingestors (see module docstring); a path that yields
    nothing (config/docs, or an unindexed file) is absent from `mapped_paths`."""
    found: dict[str, dict] = {}
    mapped_paths: set[str] = set()
    for path, ranges in changed.items():
        for lo, hi in ranges:
            params = {"p": path, "lo": lo, "hi": hi}
            for q in (
                # (a) file_path directly on the symbol (C/C++/TS)
                "MATCH (n) WHERE n.file_path = $p AND n.line_start <= $hi AND n.line_end >= $lo "
                "AND n.line_start > 0 RETURN n.id, n.name, " + semantic_label("n"),
                # (b) symbol under a Module/File container (Python, PL/SQL)
                "MATCH (m)-[:HAS_FUNCTION|HAS_METHOD|HAS_PROCEDURE|HAS_TYPE]->(n) "
                "WHERE (m.file_path = $p OR m.path = $p) AND n.line_start <= $hi AND n.line_end >= $lo "
                "RETURN n.id, n.name, " + semantic_label("n"),
                # (c) symbol -> File via DEFINED_IN (Go/Java/Rust/PHP)
                "MATCH (n)-[:DEFINED_IN]->(f) WHERE (f.path = $p OR f.file_path = $p) "
                "AND n.line_start <= $hi AND n.line_end >= $lo RETURN n.id, n.name, " + semantic_label("n"),
                # (d) File -> symbol via DEFINES (Go/Rust/Java functions and methods)
                "MATCH (f)-[:DEFINES]->(n) WHERE (f.path = $p OR f.file_path = $p) "
                "AND n.line_start <= $hi AND n.line_end >= $lo RETURN n.id, n.name, " + semantic_label("n"),
            ):
                for nid, name, kind in graph.ro_query(q, params).result_set:
                    if nid is not None:
                        found[nid] = {"id": nid, "name": name, "kind": kind}
                        mapped_paths.add(path)
    return list(found.values()), mapped_paths


# ── impact ─────────────────────────────────────────────────────────────────────────────
def _looks_like_test(name: str, node_id: str) -> bool:
    n = (name or "").lower()
    return n.startswith("test") or n.endswith("_test") or "/test" in node_id.lower()


def impact_of_diff(
    graph,
    changed: dict[str, list[tuple[int, int]]],
    *,
    max_depth: int = _DEFAULT_MAX_DEPTH,
    limit: int | None = _DEFAULT_LIMIT,
    offset: int = 0,
) -> dict:
    """Blast-radius report for a parsed diff. `changed` is {path: [(lo, hi)]} (see
    parse_unified_diff). Returns the changed symbols, the reverse-dependency closure (with
    direct-vs-transitive split), API endpoints reached, tests covering it, cross-service
    consumers, and human-readable flags. Pure graph reads.

    The closure is always walked in full, so every summary -- `total_affected`, the endpoints,
    tests and cross-service consumers, the flags -- covers the WHOLE blast radius. Only the
    `affected` detail list (and the direct/transitive name lists drawn from it) is paged:
    `limit` entries from `offset`, ordered by hop then id, so pages are stable. `next_offset`
    is where the next page starts, None on the last; `limit` None or 0 returns them all."""
    check_page(limit, offset)
    changed_syms, mapped_paths = symbols_in_ranges(graph, changed)
    changed_ids = [s["id"] for s in changed_syms]
    unmapped = sorted(p for p in changed if p not in mapped_paths)

    if not changed_ids:
        return {
            "changed_symbols": [],
            "unmapped_files": unmapped,
            "impact": _empty_impact(),
            "flags": ["no graph symbols overlap the changed lines (config/docs-only change, or graph not indexed for these files)"],
            "truncated": False,
            "offset": offset or 0,
            "next_offset": None,
        }

    base_projects = {_project_of(i) for i in changed_ids}
    pattern = "|".join(DEFAULT_IMPACT_EDGE_TYPES)  # edge types are our own constants -> safe to interpolate
    reader = graph if isinstance(graph, GraphWriter) else GraphWriter(graph)  # reads carry the query timeout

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
            f"MATCH (dep:{SHARED_NODE_LABEL})-[:{pattern}]->(c) "
            f"RETURN DISTINCT c.id, {semantic_label('c')}, dep.id, dep.name, {semantic_label('dep')}",
            {"ids": sorted({i for i, _k in frontier})},
            "ids",
        )
        for cid, ckind, nid, name, kind in sorted(rows, key=lambda r: tuple(str(v) for v in r)):
            if nid is None or (cid, ckind) not in frontier or (nid, kind) in visited:
                continue
            visited.add((nid, kind))
            nxt.add((nid, kind))
            if nid not in changed_set and nid not in found:
                found[nid] = (nid, name, kind, hop)
        frontier = nxt

    everything = sorted(found.values(), key=lambda r: (r[3], r[0]))
    all_ids = [r[0] for r in everything]
    total = len(everything)
    start, end, next_offset = page_bounds(limit, offset, total)
    page = everything[start:end]

    affected = [{"id": nid, "name": name, "kind": kind, "direct": hop == 1} for nid, name, kind, hop in page]

    endpoints = sorted(
        {
            r[0]
            for r in ro_rows_chunked(
                reader,
                f"MATCH (m:{SHARED_NODE_LABEL}) WHERE m.id IN $ids "
                "MATCH (m)-[:EXPOSES_ENDPOINT]->(e) RETURN DISTINCT e.name",
                {"ids": all_ids + changed_ids},
                "ids",
            )
            if r[0]
        }
    )
    tests = sorted({name for nid, name, _k, _h in everything if _looks_like_test(name, nid)})
    cross = sorted({_project_of(i) for i in all_ids} - base_projects - {""})

    flags: list[str] = []
    if cross:
        flags.append(f"cross-service: change reaches {len(cross)} other service(s): {', '.join(cross)}")
    if endpoints:
        flags.append(f"reaches {len(endpoints)} API endpoint(s)")
    if all_ids and not tests:
        flags.append("no test coverage found on the blast radius")
    if next_offset is not None:
        flags.append(f"listing {len(affected)} of {total} affected nodes -- the next page starts at offset "
                     f"{next_offset}; the summaries above cover all {total}")

    return {
        "changed_symbols": changed_syms,
        "unmapped_files": unmapped,
        "impact": {
            "total_affected": total,
            "direct_count": sum(1 for r in everything if r[3] == 1),
            "direct_callers": sorted(a["name"] for a in affected if a["direct"]),
            "transitive": sorted(a["name"] for a in affected if not a["direct"]),
            "api_endpoints_reached": endpoints,
            "tests_covering": tests,
            "cross_service_consumers": cross,
            "affected": affected,  # this page, with ids -> pivot via who_calls/get_context
        },
        "flags": flags,
        "offset": start,
        "next_offset": next_offset,
        "truncated": start > 0 or next_offset is not None,  # this page is not the whole list; see next_offset
    }


def _empty_impact() -> dict:
    return {
        "total_affected": 0,
        "direct_callers": [],
        "transitive": [],
        "api_endpoints_reached": [],
        "tests_covering": [],
        "cross_service_consumers": [],
        "affected": [],
        "direct_count": 0,
    }
