"""Compare a PR's benchmark result against its base commit's, and decide pass/fail.

    python benchmarks/ci/compare.py --base base.json --head head.json \
        [--summary summary.md] [--history history.json] [--accept]

A metric REGRESSES when the PR is worse than the base by more than its threshold (10%) AND by more
than its noise floor -- an absolute minimum, so a tiny metric can't fail on a few units (3 -> 4
queries is +33% and meaningless). Exit code 1 on any regression unless `--accept` (the PR carries the
`perf-regression-accepted` label), in which case regressions are reported but pass.

Only work counts are gated -- instructions, database records/queries/writes, answer bytes, Python
peak memory. Wall-clock time is shown for context and recorded in the history, never gated: on a
shared CI runner it varies far more than 10% between identical runs.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

THRESHOLD = 0.10


@dataclass(frozen=True)
class Metric:
    label: str
    unit: str
    floor: float          # absolute change below which a difference is noise
    gated: bool = True


METRICS: dict[str, Metric] = {
    "instructions": Metric("CPU instructions", "instr", 20_000_000),
    "db_read_records": Metric("DB records read", "records", 500),
    "db_read_queries": Metric("DB read queries", "queries", 5),
    "db_write_queries": Metric("DB write queries", "queries", 5),
    "db_write_items": Metric("DB items written", "items", 500),
    "answer_bytes": Metric("Answer size", "bytes", 1_000),
    "py_peak_bytes": Metric("Python peak memory", "bytes", 1_048_576),  # repeats to ~0.1 MB
    "wall_s": Metric("Wall time (not gated)", "s", 0, gated=False),
}
STAGE_TITLES = {
    "ingest_cold": "Cold ingest", "resync_noop": "No-op resync", "resync_edit": "One-commit resync",
    "deep": "Deep pass (SCIP)", "embed": "Embeddings", "queries": "Agent queries (MCP)", "startup": "Hook startup",
}


@dataclass(frozen=True)
class Row:
    stage: str
    metric: str
    base: float | None
    head: float | None
    status: str  # "regression" | "missing" | "improvement" | "ok" | "new" | "info"

    @property
    def change(self) -> float | None:
        if self.base is None or self.head is None:
            return None
        if self.base == 0:  # growth from nothing has no ratio: infinite, or no change at all
            return float("inf") if self.head > 0 else 0.0
        return (self.head - self.base) / self.base


def compare(base: dict | None, head: dict) -> list[Row]:
    rows: list[Row] = []
    base_stages = (base or {}).get("stages", {})
    order = {s: i for i, s in enumerate(STAGE_TITLES)}
    stages = set(head["stages"]) | set(base_stages)
    for stage in sorted(stages, key=lambda s: (order.get(s, len(order)), s)):
        metrics = head["stages"].get(stage, {})
        for name, spec in METRICS.items():
            value = metrics.get(name)
            b = base_stages.get(stage, {}).get(name)
            if not isinstance(value, (int, float)):
                # Measured on the base but not on the PR: a measurement broke (or a metric was
                # renamed). Failing is the only safe reading -- skipping it would drop the gate.
                if spec.gated and isinstance(b, (int, float)):
                    rows.append(Row(stage, name, b, None, "missing"))
                continue
            if b is None:
                rows.append(Row(stage, name, None, value, "new"))
                continue
            delta = value - b
            # Relative to the base, or -- from a base of zero -- any growth past the noise floor.
            worse = delta > spec.floor and (b == 0 or delta / b > THRESHOLD)
            better = -delta > spec.floor and b > 0 and -delta / b > THRESHOLD
            if not spec.gated:
                status = "info"
            elif worse:
                status = "regression"
            elif better:
                status = "improvement"
            else:
                status = "ok"
            rows.append(Row(stage, name, b, value, status))
    return rows


def output_changed(base: dict | None, head: dict) -> list[str]:
    """Stages whose resulting graph differs from the base's (see harness._graph_hash)."""
    if not base:
        return []
    return [stage for stage, m in head["stages"].items()
            if "graph_hash" in m and base["stages"].get(stage, {}).get("graph_hash") not in (None, m["graph_hash"])]


def _fmt(value: float | None, unit: str) -> str:
    if value is None:
        return "—"
    if unit == "s":
        return f"{value:.2f}s"
    if unit == "bytes":
        return f"{value / 1024:,.0f} KiB" if value >= 1024 else f"{value:,.0f} B"
    if unit == "instr":
        return f"{value / 1e6:,.1f}M"
    return f"{value:,.0f}"


FAILING = ("regression", "missing")
_ICON = {"regression": "🔴 regression", "missing": "🔴 not measured", "improvement": "🟢 improvement", "new": "new", "ok": "", "info": ""}


def render(rows: list[Row], *, base_ok: bool, accepted: bool, changed: list[str], head_env: dict) -> str:
    regressions = [r for r in rows if r.status in FAILING]
    if not base_ok:
        verdict = "⚪ **No baseline** — the base commit couldn't be measured, so nothing is gated this run."
    elif regressions and accepted:
        verdict = f"🟡 **{len(regressions)} regression(s), accepted** via the `perf-regression-accepted` label."
    elif regressions:
        verdict = (f"🔴 **{len(regressions)} regression(s) over {THRESHOLD:.0%}.** If this is an intended "
                   "trade-off, add the `perf-regression-accepted` label and re-run.")
    else:
        verdict = f"🟢 **No regression over {THRESHOLD:.0%}.**"
    lines = ["## Benchmarks", "", verdict, ""]
    if changed:
        lines += [(f"ℹ️ The resulting graph differs from the base in: {', '.join(changed)} — read any big drop in "
                  "work as an output change, not only a speedup."), ""]
    if not head_env.get("instructions"):
        lines += ["⚠️ Instruction counts unavailable (no valgrind on this runner).", ""]
    def table(subset: list[Row]) -> list[str]:
        out = ["| Stage | Metric | Base | PR | Change | |", "|---|---|---:|---:|---:|---|"]
        for r in subset:
            spec = METRICS[r.metric]
            change = "—" if r.change is None else "from 0" if r.change == float("inf") else f"{r.change:+.1%}"
            out.append(f"| {STAGE_TITLES.get(r.stage, r.stage)} | {spec.label} | {_fmt(r.base, spec.unit)} | "
                       f"{_fmt(r.head, spec.unit)} | {change} | {_ICON[r.status]} |")
        return out

    # Up front: what moved (gated metrics beyond 1%, plus anything flagged); everything else folded.
    notable = [r for r in rows if r.status in (*FAILING, "improvement")
               or (METRICS[r.metric].gated and r.change is not None and abs(r.change) >= 0.01)]
    if notable:
        lines += table(notable)
    elif base_ok:
        lines += ["Every gated metric is within 1% of the base."]
    lines += ["", "<details><summary>All metrics</summary>", "", *table(rows), "", "</details>"]
    lines += ["", (f"Gate: a work count >{THRESHOLD:.0%} worse than the merge-base (and above its noise floor) "
              "fails. Details: `benchmarks/ci/README.md`.")]
    return "\n".join(lines) + "\n"


def history(head: dict) -> list[dict]:
    """github-action-benchmark's `customSmallerIsBetter` format: one series per stage/metric."""
    out = []
    for stage, metrics in sorted(head["stages"].items()):
        for name, value in sorted(metrics.items()):
            spec = METRICS.get(name)
            if spec and isinstance(value, (int, float)):
                out.append({"name": f"{STAGE_TITLES.get(stage, stage)} — {spec.label}", "unit": spec.unit,
                            "value": value})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", type=Path, help="base result; missing or unreadable -> no baseline")
    ap.add_argument("--head", type=Path, required=True)
    ap.add_argument("--summary", type=Path)
    ap.add_argument("--history", type=Path)
    ap.add_argument("--accept", action="store_true")
    args = ap.parse_args(argv)

    head = json.loads(args.head.read_text())
    try:
        base = json.loads(args.base.read_text()) if args.base else None
    except (OSError, ValueError):
        base = None
    vg = (base or {}).get("env", {}).get("valgrind"), head.get("env", {}).get("valgrind")
    if base and vg[0] and vg[1] and vg[0] != vg[1]:
        # Measured on two runners: instruction counts are only comparable under one valgrind.
        print(f"valgrind differs ({vg[0]} vs {vg[1]}): instruction counts not compared this run")
        for metrics in base.get("stages", {}).values():
            metrics.pop("instructions", None)
    rows = compare(base, head)
    text = render(rows, base_ok=base is not None, accepted=args.accept, changed=output_changed(base, head),
                  head_env=head.get("env", {}))
    print(text)
    if args.summary:
        args.summary.write_text(text)
    if args.history:
        args.history.write_text(json.dumps(history(head), indent=2))
    failed = base is not None and not args.accept and any(r.status in FAILING for r in rows)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
