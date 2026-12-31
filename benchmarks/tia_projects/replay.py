#!/usr/bin/env python3
"""How many tests Auryn's test-impact analysis saves on a real project, and whether it is safe there.

    replay.py PROJECT --auryn AURYN --out OUT.json [--changes 12] [--faults 5]

PROJECT is one of projects.json: an open source repository pinned at a commit.

Savings: coverage is recorded at the commit before the oldest change replayed; then each change is taken in
order as the GitHub Action takes a pull request (copy main's graph, bring it to the change, `tests-for`), and
main moves on as a push moves it (the tests the change selected are recorded again, or all of them). What
counts is the share of the tests selected. How long they take is the project's, not Auryn's.

A change is one commit of the default branch that touches code and no build, dependency or CI file: such a
file runs every test on purpose. Changes to documentation alone are left out as well: they would save
everything and flatter the number.

Safety: functions of the files those changes touched are then made to fail, one at a time (faults.py). The
whole suite runs, and every test that fails must have been selected. Selecting nothing would save the most.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "ci")]
import faults  # noqa: E402
import tia  # noqa: E402  (benchmarks/ci/tia.py: which tests fail, and whether a selection keeps one)

CODE = re.compile(r"\.(py|go|java)$")
BUILD = re.compile(r"(^|/)(\.github/|\.circleci/|.*\.lock$|requirements[^/]*(/|$)|pyproject\.toml$|setup\.(py|cfg)$|go\.(mod|sum|work)$"
                   r"|pom\.xml$|build\.gradle|tox\.ini$|pytest\.ini$|noxfile\.py$|Makefile$|\.pre-commit-config\.yaml$)")
LOOK_BACK = 60


def is_change(files: list[str]) -> bool:
    return any(CODE.search(f) for f in files) and not any(BUILD.search(f) for f in files)


def summarize(changes: list[dict], faults: list[dict]) -> dict:
    """The project's numbers: means over the changes, each change counting the same."""
    shares = [c["test_share"] for c in changes]
    scored = [f for f in faults if f.get("failing")]
    return {"changes": len(changes), "tests_saved": round(1 - statistics.mean(shares), 4),
            "median_tests_saved": round(1 - statistics.median(shares), 4),
            "every_test": sum(s == 1.0 for s in shares), "faults": len(scored),
            "failing": sum(len(f["failing"]) for f in scored), "missed": sum(len(f["missed"]) for f in scored)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project")
    ap.add_argument("--auryn", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, default=Path("tia-work"))
    ap.add_argument("--changes", type=int, default=12)
    ap.add_argument("--faults", type=int, default=5)
    a = ap.parse_args()
    spec = json.loads((HERE / "projects.json").read_text())[a.project]
    work = a.work.resolve()
    root, py = work / a.project, work / "venv" / "bin" / "python"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AURYN_", "PYTEST_", "PYTHONPATH", "VIRTUAL_ENV"))}
    env.update(AURYN_HOME=str(work / "home"), AURYN_AUTO_INSTALL="0", AURYN_EMBED="0",
               PATH=os.pathsep.join([str(py.parent), env["PATH"]]))

    def sh(*cmd, cwd=root, ok=(0,), graph="main", quiet=True):
        p = subprocess.run(cmd, cwd=cwd, env={**env, "AURYN_GRAPH": graph}, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT if not quiet else subprocess.PIPE)
        if p.returncode not in ok:
            raise SystemExit(f"{' '.join(map(str, cmd))[:300]} exited {p.returncode}\n{(p.stdout + (p.stderr or ''))[-4000:]}")
        return p.stdout

    def git(*args):
        return sh("git", *args).strip()

    def log(msg):
        print(f"[{time.time() - t0:5.0f} s] {msg}", flush=True)

    t0 = time.time()
    sh("git", "clone", "-q", f"https://github.com/{spec['repo']}", str(root), cwd=work)
    git("checkout", "-q", spec["head"])
    picked = []
    for sha in git("log", "--first-parent", f"-{LOOK_BACK}", "--format=%H").split():
        if len(picked) < a.changes and is_change(git("diff", "--name-only", f"{sha}^1", sha).split("\n")):
            picked.append(sha)
    picked.reverse()
    base = git("rev-parse", f"{picked[0]}^1")
    git("checkout", "-q", base)
    sh("uv", "venv", "-q", "--python", "3.12", str(work / "venv"))
    for cmd in spec["setup"]:
        sh("bash", "-c", cmd.format(py=py))
    (root / ".git/info/exclude").open("a").write("\n.auryn/\n")

    def ingest(graph):
        sh(a.auryn, "ingest", "repo", ".", "--ref", git("rev-parse", "HEAD"), "--project-name", a.project,
           "--trigger", "manual", "--deep", "off", graph=graph)

    def collect(*args):
        out = sh(a.auryn, "coverage", "collect", "--path", ".",
                 *(x for r in spec.get("runners", []) for x in ("--runner", r)), *args, quiet=False)
        log(out.strip().splitlines()[-1][:400] if out.strip() else "recorded")

    def select(graph, frm):
        # exit code 3: every test
        return json.loads(sh(a.auryn, "tests-for", "--base", frm, "--head", git("rev-parse", "HEAD"), "--json",
                             ok=(0, 3), graph=graph))

    log(f"{a.project} at {base[:10]}, {len(picked)} changes")
    ingest("main")
    collect()
    changes = []
    for sha in picked:
        parent = git("rev-parse", f"{sha}^1")
        if git("rev-parse", "HEAD") != parent:  # commits left out in between: main moves over them
            at = git("rev-parse", "HEAD")
            git("checkout", "-q", parent)
            ingest("main")
            advance(collect, select("main", at), work)
        git("checkout", "-q", sha)
        sh(a.auryn, "graph", "copy", "main", "pr", "--replace")
        ingest("pr")
        sel = select("pr", parent)
        every = bool(sel["run_all"])
        known = sel.get("known_tests") or 1
        n = known if every else sel.get("selected_tests", len(sel["tests"]))
        changes.append({
            "sha": sha[:10], "subject": git("log", "-1", "--format=%s")[:80], "selected": n, "known": known,
            "test_share": min(1.0, n / known),
            "run_all": str(sel["run_all"][0])[:120] if every else None,
            "why": why(sel)})
        c = changes[-1]
        log(f"{c['sha']} {c['selected']}/{c['known']} tests"
            f"{' EVERY TEST: ' + c['run_all'] if every else ''} | {c['subject']}")
        ingest("main")
        advance(collect, sel, work)

    def save(broken):
        got = {"project": a.project, "repo": spec["repo"], "head": spec["head"], **summarize(changes, broken),
               "seconds": round(time.time() - t0), "detail": changes, "fault_detail": broken}
        a.out.write_text(json.dumps(got, indent=1) + "\n")
        return got

    save([])   # the savings, whatever happens to a suite with a fault in it
    result = save(safety(a, spec, root, work, picked, git, sh, ingest, select, log, env))
    print(json.dumps({k: v for k, v in result.items() if not k.endswith("detail")}))
    sh(a.auryn, "stop", ok=(0, 1, 2))
    return 0


def safety(a, spec, root, work, picked, git, sh, ingest, select, log, env) -> list[dict]:
    """Each fault: the tests that fail because of it, and those of them the selection left out."""
    os.environ.clear()
    os.environ.update(env)   # tia's suite runs take `python`, `go`, `mvn` from PATH: the project's
    touched = {f for sha in picked for f in git("diff", "--name-only", f"{sha}^1", sha).split("\n") if CODE.search(f)}
    files = {f: (root / f).read_text() for f in touched if (root / f).is_file()}
    main, before = git("rev-parse", "HEAD"), set(tia._failing(root))
    log(f"safety: {len(before)} tests fail with no fault")
    out = []
    for path, line, statement in faults.pick(files, a.faults, a.project):
        name = files[path].split("\n")[max(0, line - 2)].strip()[:80]
        (root / path).write_text(faults.insert(files[path], line, statement))
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "fault", "--no-verify")
        got = {"at": f"{path}:{line}", "code": name}
        try:
            failing = sorted(set(tia._failing(root)) - before)
        except RuntimeError as e:   # nothing runs at all (the module no longer loads): no test to name
            got["not_scored"] = str(e)[:200]
        else:
            sh(a.auryn, "graph", "copy", "main", "pr", "--replace")
            ingest("pr")
            sel = select("pr", main)
            got.update(failing=failing, run_all=bool(sel["run_all"]), selected=len(sel["tests"]),
                       missed=[] if sel["run_all"] else [t for t in failing if not tia._keeps(set(sel["tests"]), set(), t)])
        out.append(got)
        log(f"fault at {got['at']}: " + (f"{len(got['failing'])} tests fail, {len(got['missed'])} MISSED, "
            f"{'every test' if got['run_all'] else got['selected']} selected {got['missed'][:3] or ''}"
            if "failing" in got else "not scored: " + got["not_scored"][:80]))
        git("reset", "-q", "--hard", main)
    return out


def why(sel: dict) -> dict[str, int]:
    """How many selected tests give each reason alone, the largest first: where over-selection comes from."""
    out: dict[str, int] = {}
    tests = sel["tests"] if isinstance(sel["tests"], dict) else {}
    for reasons in tests.values():
        kinds = {re.sub(r"[`'\"].*|\S*[/.]\S*.*", "...", str(r))[:60] for r in reasons}
        k = kinds.pop() if len(kinds) == 1 else "several"
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1])[:5])


def advance(collect, sel, work):
    """main after the change landed: its coverage as the Action's push run leaves it."""
    if sel["run_all"]:
        collect()
        return
    tests = work / "tests.txt"
    tests.write_text("".join(f"{t}\n" for t in sel["tests"]))
    collect("--tests", str(tests), *(["--since", sel["diffed_from"]] if sel.get("diffed_from") else []))


if __name__ == "__main__":
    sys.exit(main())
