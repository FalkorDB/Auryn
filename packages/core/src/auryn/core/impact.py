"""Diff / PR-aware impact -- "what will this break?".

Turns a git diff into a blast-radius report:
  1. parse the diff into changed line ranges per file (`parse_unified_diff`);
  2. map those ranges to graph symbols by line-span overlap (`symbols_in_ranges`);
  3. walk the reverse-dependency closure -- who transitively CALLS/DEPENDS_ON the changed
     symbols -- and enrich it with API endpoints reached, tests covering it, and cross-service
     consumers (`impact_of_diff`).

Reuses the same edge set as graph_queries.impact_of and the graph's existing `line_start`/
`line_end` + cross-repo id-prefix convention; only the diff->symbol mapping and report assembly
are new. The symbol mapping handles the five ways ingestors attach a file to a symbol: a
`file_path` on the symbol itself (C/C++/TS), a containing `Module`/`File` via `HAS_*` (Python,
PL/SQL), an incoming `DEFINED_IN` (Go/Java/Rust/PHP types), an outgoing `DEFINES` from the
File (Go/Java/Rust functions and methods), or -- for a method with no file link of its own --
the `DEFINED_IN` of the type that holds it (PHP methods).
"""

from __future__ import annotations

import re
import subprocess

from auryn.core import graph_client
from auryn.core.graph_client import (
    SHARED_NODE_LABEL,
    GraphWriter,
    list_slices,
    ro_rows_chunked,
    ro_rows_each,
    semantic_label,
)
from auryn.core.graph_queries import DEFAULT_IMPACT_EDGE_TYPES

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
    (deduped), and the set of diff paths that produced at least one symbol. Covers the five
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
                # (e) a method with NO file link of its own, under a type DEFINED_IN the File (PHP: only
                # the class carries the link). A method with any own link -- `file_path`, `DEFINED_IN` or
                # an incoming `DEFINES` -- is left to (a)/(c)/(d): a Go/Rust/C++ method can sit in another
                # file than its type, and its line numbers say nothing about the type's file.
                "MATCH (o)-[:DEFINED_IN]->(f) WHERE (f.path = $p OR f.file_path = $p) "
                "MATCH (o)-[:HAS_METHOD]->(n) WHERE n.file_path IS NULL AND NOT (n)-[:DEFINED_IN]->() "
                "AND NOT ()-[:DEFINES]->(n) "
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
    limit: int = _DEFAULT_LIMIT,
) -> dict:
    """Blast-radius report for a parsed diff. `changed` is {path: [(lo, hi)]} (see
    parse_unified_diff). Returns the changed symbols, the reverse-dependency closure (with
    direct-vs-transitive split), API endpoints reached, tests covering it, cross-service
    consumers, and human-readable flags. Pure graph reads."""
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
        }

    base_projects = {_project_of(i) for i in changed_ids}
    pattern = "|".join(DEFAULT_IMPACT_EDGE_TYPES)  # edge types are our own constants -> safe to interpolate

    # #975: start from the changed symbols' :Entity id index (chunked `c.id IN $ids` seeks) and walk to
    # their dependents; the `NOT dep.id IN $ids` exclusion and the cross-slice dedupe are applied here,
    # since a membership test per traversed row is list-sized. Rows are distinct dependent NODES, each
    # with its own name and label. Two nodes can share an id under different labels, so a slice's rows
    # can hold fewer ids than rows: a slice that fills its cap may have stopped short, and counts as
    # truncated. The cap is limit+1 plus room for changed symbols the exclusion drops, at most one
    # slice's worth: room for every changed symbol would let each slice of a huge diff return a
    # repo-sized result. A slice of mutually dependent changes may then fill its cap early; that is
    # reported as truncated, never silently cut.
    changed_set = set(changed_ids)
    reader = graph if isinstance(graph, GraphWriter) else GraphWriter(graph)  # reads carry the query timeout
    lim = limit + 1 + min(len(changed_ids), graph_client._LIST_CHUNK)
    param_sets = [{**p, "slice": i} for i, p in enumerate(list_slices({"ids": changed_ids, "lim": lim}, "ids"))]
    rows = ro_rows_each(
        reader,
        f"MATCH (c:{SHARED_NODE_LABEL}) WHERE c.id IN $ids "
        f"MATCH (dep:{SHARED_NODE_LABEL})-[:{pattern}*1..{max_depth}]->(c) "
        "WITH DISTINCT dep LIMIT $lim "
        "RETURN dep.id, dep.name, " + semantic_label("dep") + ", $slice",
        param_sets,
    )
    per_slice: dict = {}
    seen: set = set()
    all_rows = []
    for nid, name, kind, slice_no in rows:
        per_slice[slice_no] = per_slice.get(slice_no, 0) + 1
        if nid not in changed_set and nid not in seen:
            seen.add(nid)
            all_rows.append((nid, name, kind))
    truncated = len(all_rows) > limit or any(n >= lim for n in per_slice.values())
    all_rows = all_rows[:limit]
    direct_ids = {
        r[0]
        for r in ro_rows_chunked(
            reader,
            f"MATCH (c:{SHARED_NODE_LABEL}) WHERE c.id IN $ids "
            f"MATCH (dep:{SHARED_NODE_LABEL})-[:{pattern}]->(c) RETURN DISTINCT dep.id",
            {"ids": changed_ids},
            "ids",
        )
        if r[0] not in changed_set
    }

    affected = [
        {"id": nid, "name": name, "kind": kind, "direct": nid in direct_ids}
        for nid, name, kind in all_rows
    ]
    affected_ids = [a["id"] for a in affected]

    endpoints = sorted(
        {
            r[0]
            for r in ro_rows_chunked(
                reader,
                f"MATCH (m:{SHARED_NODE_LABEL}) WHERE m.id IN $ids "
                "MATCH (m)-[:EXPOSES_ENDPOINT]->(e) RETURN DISTINCT e.name",
                {"ids": affected_ids + changed_ids},
                "ids",
            )
            if r[0]
        }
    )
    tests = sorted({a["name"] for a in affected if _looks_like_test(a["name"], a["id"])})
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
    cross = sorted({_project_of(i) for i in affected_ids} - base_projects - {""})

    flags: list[str] = []
    if cross:
        flags.append(f"cross-service: change reaches {len(cross)} other service(s): {', '.join(cross)}")
    if endpoints:
        flags.append(f"reaches {len(endpoints)} API endpoint(s)")
    if affected_ids and not (tests or tests_measured):
        flags.append("no test coverage found on the blast radius")
    if truncated:
        flags.append(f"blast radius exceeded {limit} nodes -- report truncated")

    return {
        "changed_symbols": changed_syms,
        "unmapped_files": unmapped,
        "impact": {
            "total_affected": len(affected),
            "direct_callers": sorted(a["name"] for a in affected if a["direct"]),
            "transitive": sorted(a["name"] for a in affected if not a["direct"]),
            "api_endpoints_reached": endpoints,
            "tests_covering": tests,
            "tests_covering_measured": tests_measured,
            "tests_covering_by_symbol": tests_by_symbol,
            "cross_service_consumers": cross,
            "affected": affected,  # full list with ids -> pivot via who_calls/get_context
        },
        "flags": flags,
        "truncated": truncated,
    }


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
    }
