"""How much of a suite's covered code no function node holds: the check to run when adding a
language or a test runner to test-impact analysis.

A covered line outside every Function/Method span is credited to its file's own node (Module, else
File), so a change to it selects every test that ran any such line of that file. That is right for
load-time code (a static initializer, Go's `init`, Python's module constants) and coarse for real
logic an ingestor gave no node (Java enum-constant bodies and Go package-level function literals were
such gaps). Lists the files with the most such lines, so a gap shows up by name.

Run, in the environment `auryn coverage collect` uses (the graph ingested at the coverage's commit):
    python benchmarks/tia/outside_functions.py COVERAGE.json GRAPH [REPO_DIR]
COVERAGE.json: {"coverage": {test id: {path: [lines]}}}, e.g. `auryn coverage collect`'s result
(test_collect.collect(...).coverage) dumped as JSON.
"""
from __future__ import annotations

import collections
import json
import sys

from auryn.cli import _resolve_connection
from auryn.core import test_impact as ti
from auryn.core.graph_client import connect_client


def main(cov_path: str, graph_name: str, repo: str | None = None) -> None:
    graph = connect_client(_resolve_connection(None, None, None, None, False)).select_graph(graph_name)
    spans = ti.callable_spans(graph)
    lines: dict[str, set[int]] = collections.defaultdict(set)
    for files in json.load(open(cov_path))["coverage"].values():
        for path, ls in files.items():
            lines[path].update(ls)
    inside = outside = 0
    per_file: collections.Counter[str] = collections.Counter()
    first: dict[str, int] = {}
    for path, ls in lines.items():
        file_spans = spans.get(path, [])
        for line in sorted(ls):
            if any(s.lo <= line <= s.hi for s in file_spans):
                inside += 1
            else:
                outside += 1
                per_file[path] += 1
                first.setdefault(path, line)
    total = inside + outside or 1
    print(f"covered lines: {inside} in a function, {outside} outside ({100 * outside / total:.1f}%)")
    for path, n in per_file.most_common(10):
        text = ""
        if repo:
            src = open(f"{repo}/{path}", errors="replace").read().splitlines()
            text = src[first[path] - 1].strip()[:70] if first[path] <= len(src) else ""
        print(f"  {n:6}  {path}  (first: L{first[path]} {text})")


if __name__ == "__main__":
    main(*sys.argv[1:4])
