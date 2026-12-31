"""Whether a release may go out, by the replay of every project (replay.py).

    gate.py RESULTS_DIR [--summary FILE]

RESULTS_DIR holds one folder per project with its result.json. A release is stopped when, on any project:
  - there is no result (its recording failed, or it hung);
  - a test that fails was not selected;
  - fewer tests are saved than by the last release (history.json);
  - under half of the tests are saved. A project known to be under says why in projects.json (`under_floor`):
    it is reported, and still may not get worse.
The replay gives the same numbers for the same Auryn, so the allowance is small.

After a release, add the line it prints to history.json under the new version.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FLOOR, ALLOWANCE = 0.5, 0.01


def last_release(history: dict) -> tuple[str | None, dict]:
    versions = sorted(history, key=lambda v: tuple(int(x) for x in v.split(".")))
    return (versions[-1], history[versions[-1]]) if versions else (None, {})


def judge(projects: dict, results: dict, history: dict) -> list[dict]:
    """One row per project: its numbers, what stops the release (`stops`), and what is only said (`notes`)."""
    version, before = last_release(history)
    rows = []
    for name, spec in projects.items():
        r, was = results.get(name), before.get(name)
        row = {"project": name, "saved": None, "was": was and was["tests_saved"], "missed": None, "failing": None,
               "stops": [], "notes": []}
        rows.append(row)
        if not r:
            row["stops"].append("no result: the replay failed")
            continue
        row.update(saved=r["tests_saved"], missed=r["missed"], failing=r["failing"])
        if not r["changes"] or not r["failing"]:
            row["stops"].append("nothing was measured")
        if r["missed"]:
            row["stops"].append(f"{r['missed']} failing tests were not selected")
        if was and (was["base"], was["changes"]) != (r["base"], r["changes"]):
            row["stops"].append(f"measured over other changes than {version}: measure that release again")
        elif was and r["tests_saved"] < was["tests_saved"] - ALLOWANCE:
            row["stops"].append(f"saves less than {version} did")
        if r["tests_saved"] < FLOOR:
            known = spec.get("under_floor")
            row["notes" if known else "stops"].append(f"under {FLOOR:.0%}" + (f" (known: {known})" if known else ""))
        elif spec.get("under_floor"):
            row["notes"].append(f"over {FLOOR:.0%} now: remove `under_floor` from projects.json")
    return rows


def table(rows: list[dict], version: str | None) -> str:
    def pct(v):
        return "–" if v is None else f"{v:.0%}"
    out = [f"| Project | Tests saved | {version or 'Last release'} | Missed | |", "|---|---|---|---|---|"]
    for r in rows:
        missed = "–" if r["missed"] is None else f"{r['missed']} of {r['failing']}"
        said = "; ".join([*(f"**{s}**" for s in r["stops"]), *r["notes"]]) or "ok"
        out.append(f"| {r['project']} | {pct(r['saved'])} | {pct(r['was'])} | {missed} | {said} |")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path)
    ap.add_argument("--summary", type=Path)
    a = ap.parse_args()
    results = {r["project"]: r for f in a.results.glob("*/result.json") for r in [json.loads(f.read_text())]}
    history = json.loads((HERE / "history.json").read_text())
    rows = judge(json.loads((HERE / "projects.json").read_text()), results, history)
    text = table(rows, last_release(history)[0])
    print(text)
    print("\nfor history.json:", json.dumps({n: {k: r[k] for k in ("base", "changes", "tests_saved")}
                                             for n, r in sorted(results.items())}))
    if a.summary:
        with a.summary.open("a") as fh:
            fh.write(text + "\n")
    stopped = [r["project"] for r in rows if r["stops"]]
    print("\nstopped by: " + ", ".join(stopped) if stopped else "\npassed")
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
