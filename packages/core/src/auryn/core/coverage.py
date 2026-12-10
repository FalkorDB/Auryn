"""Test coverage as evidence on graph symbols.

A coverage report says which lines ran; the graph knows which function owns each line. This
module joins them: a format parser turns a report into `FileCoverage` records (one shape for every
language), and `attribute` maps those lines onto symbols by file and line span. The result per
symbol is `covered` / `total` executable lines, so a blast-radius report can say "covered",
"not covered" or "unknown" (the report did not mention the file) for each function it reaches.

Pilot scope: lcov (Rust and Swift via `llvm-cov export`, C/C++/CUDA via gcov, TypeScript via c8,
Ruby, Julia, Python via coverage.py). Cobertura, JaCoCo and Go profiles are the next parsers; they
produce the same `FileCoverage` records, so nothing downstream changes.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class FileCoverage:
    """Line hits for one source file. `lines` maps a 1-based line to its hit count (executable
    lines only). `tests` is the set of test names that reported the file, when the format records
    them (lcov `TN:`); empty for an aggregate report."""

    path: str
    lines: dict[int, int] = field(default_factory=dict)
    tests: set[str] = field(default_factory=set)


def parse_lcov(text: str) -> list[FileCoverage]:
    """Parse an lcov tracefile. A file may appear in several records (one per test, or one per
    object); hits are summed per line so the result has one record per path."""
    files: dict[str, FileCoverage] = {}
    cur: FileCoverage | None = None
    test = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("TN:"):
            test = line[3:].strip()
        elif line.startswith("SF:"):
            path = line[3:]
            cur = files.setdefault(path, FileCoverage(path))
            if test:
                cur.tests.add(test)
        elif line.startswith("DA:") and cur is not None:
            parts = line[3:].split(",")
            if len(parts) < 2:
                continue
            try:
                ln, hits = int(parts[0]), int(float(parts[1]))
            except ValueError:
                continue
            cur.lines[ln] = cur.lines.get(ln, 0) + hits
        elif line == "end_of_record":
            cur = None
            test = ""  # TN: names one record only
    return list(files.values())


def covered_lines(records: list[FileCoverage], symbols: list[dict], *, root: str = "") -> dict[str, int]:
    """Per symbol, how many of its lines ran in these records. For one test's report: the weight
    of that test's COVERS edge. A symbol the report does not touch is absent."""
    out: dict[str, int] = {}
    by_path = {_normalise(r.path, root): r for r in records}
    for s in symbols:
        rec = by_path.get(s["path"])
        if rec is None:
            continue
        n = sum(1 for ln, h in rec.lines.items() if h > 0 and s["line_start"] <= ln <= s["line_end"])
        if n:
            out[s["id"]] = n
    return out


@dataclass
class SymbolCoverage:
    id: str
    name: str
    covered: int  # executable lines in the span that ran
    total: int  # executable lines in the span

    @property
    def verdict(self) -> str:
        """covered: every executable line ran. partial: some did. not_covered: none did.
        Never "unknown" here: a symbol whose file the report does not mention is absent from the
        attribute() result, and the caller reports that as unknown."""
        if self.covered == 0:
            return "not_covered"
        return "covered" if self.covered == self.total else "partial"


def _normalise(path: str, root: str) -> str:
    """A report path -> repo-relative path with forward slashes."""
    p = path.replace("\\", "/")
    root = root.replace("\\", "/").rstrip("/")
    if root and p.startswith(root + "/"):
        p = p[len(root) + 1 :]
    return p[2:] if p.startswith("./") else p


def attribute(
    records: list[FileCoverage],
    symbols: list[dict],
    *,
    root: str = "",
) -> dict[str, SymbolCoverage]:
    """Map coverage lines onto symbols. `symbols` are dicts with `id`, `name`, `path`,
    `line_start`, `line_end` (the graph's own span). `root` is stripped from report paths so an
    absolute path in the report matches the repo-relative path in the graph. A symbol is returned
    only when the report mentions its file and at least one executable line falls in its span;
    anything else is unknown. Nested symbols (a closure inside a function) each count the lines
    in their own span, so the outer one includes the inner."""
    by_path = {_normalise(r.path, root): r for r in records}
    out: dict[str, SymbolCoverage] = {}
    for s in symbols:
        rec = by_path.get(s["path"])
        if rec is None:
            continue
        lo, hi = s["line_start"], s["line_end"]
        in_span = [h for ln, h in rec.lines.items() if lo <= ln <= hi]
        if in_span:
            out[s["id"]] = SymbolCoverage(s["id"], s["name"], sum(1 for h in in_span if h > 0), len(in_span))
    return out


def symbols_with_spans(graph, paths: list[str]) -> list[dict]:
    """Graph symbols (id, name, path, line_start, line_end) defined in `paths`. Uses the file<->symbol
    attachments `impact.symbols_in_ranges` documents, plus `File -DEFINES->` (Rust)."""
    found: dict[str, dict] = {}
    queries = (
        "MATCH (n) WHERE n.file_path IN $ps AND n.line_start > 0 AND n.line_end >= n.line_start "
        "RETURN n.id, n.name, n.file_path, n.line_start, n.line_end",
        "MATCH (m)-[:HAS_FUNCTION|HAS_METHOD|HAS_PROCEDURE|HAS_TYPE]->(n) "
        "WHERE (m.file_path IN $ps OR m.path IN $ps) AND n.line_start > 0 AND n.line_end >= n.line_start "
        "RETURN n.id, n.name, coalesce(m.file_path, m.path), n.line_start, n.line_end",
        "MATCH (n)-[:DEFINED_IN]->(f) WHERE (f.path IN $ps OR f.file_path IN $ps) "
        "AND n.line_start > 0 AND n.line_end >= n.line_start "
        "RETURN n.id, n.name, coalesce(f.path, f.file_path), n.line_start, n.line_end",
        # File -DEFINES-> symbol: how the Rust ingestor attaches functions and methods
        "MATCH (f:File)-[:DEFINES]->(n) WHERE (f.path IN $ps OR f.file_path IN $ps) "
        "AND n.line_start > 0 AND n.line_end >= n.line_start "
        "RETURN n.id, n.name, coalesce(f.path, f.file_path), n.line_start, n.line_end",
    )
    for q in queries:
        for nid, name, path, lo, hi in graph.ro_query(q, {"ps": paths}).result_set:
            if nid is not None:
                found[nid] = {"id": nid, "name": name, "path": path, "line_start": lo, "line_end": hi}
    return list(found.values())


def coverage_for_graph(graph, records: list[FileCoverage], *, root: str = "") -> dict[str, SymbolCoverage]:
    """Coverage per graph symbol for a parsed report."""
    paths = sorted({_normalise(r.path, root) for r in records})
    return attribute(records, symbols_with_spans(graph, paths), root=root)


__all__ = [
    "FileCoverage",
    "SymbolCoverage",
    "attribute",
    "covered_lines",
    "coverage_for_graph",
    "parse_lcov",
    "symbols_with_spans",
]
