#!/usr/bin/env python3
"""How many tests Auryn's test-impact analysis saves on a real project, and whether it is safe there.

    replay.py PROJECT --auryn AURYN --out OUT.json [--changes 20] [--faults 8]

PROJECT is one of projects.json: an open source repository pinned at a commit.

Savings: coverage is recorded once, at the commit before the oldest change. Each change is then applied to that
commit on its own, as a pull request, and `tests-for` says which tests it needs. What counts is the share of the
tests selected; none of them is run. A change that doesn't apply there (it builds on a later one) is left out.

A change is one commit of the default branch that touches code and no build, dependency or CI file: such a
file runs every test on purpose. Changes to documentation alone are left out as well: they would save
everything and flatter the number.

Safety: functions of the files those changes touch are made to fail, one at a time (faults.py), and every test that
then fails must have been selected. Which tests fail is the project's, not Auryn's: it is found once, by running the
whole suite with each fault, and kept in failing/PROJECT.json. Without that file, or with another starting commit,
it is found again and written to --failing-out.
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
AS_OF = "2026-12-30T00:00:00Z"   # the projects' dependencies as they were then: a new release of one changes nothing
sys.path[:0] = [str(HERE), str(HERE.parent / "ci")]
import faults  # noqa: E402
import tia  # noqa: E402  (benchmarks/ci/tia.py: which tests fail, and whether a selection keeps one)

CODE = re.compile(r"\.(py|go|java)$")
BUILD = re.compile(r"(^|/)(\.github/|\.circleci/|.*\.lock$|requirements[^/]*(/|$)|pyproject\.toml$|setup\.(py|cfg)$|go\.(mod|sum|work)$"
                   r"|pom\.xml$|build\.gradle|tox\.ini$|pytest\.ini$|noxfile\.py$|Makefile$|\.pre-commit-config\.yaml$)")
LOOK_BACK = 60
SUITE_LIMIT = 1800   # seconds, for a project's whole suite the first time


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
    ap.add_argument("--changes", type=int, default=20)
    ap.add_argument("--faults", type=int, default=8)
    ap.add_argument("--failing-out", type=Path, default=Path("failing.json"))
    a = ap.parse_args()
    spec = json.loads((HERE / "projects.json").read_text())[a.project]
    work = a.work.resolve()
    root, py = work / a.project, work / "venv" / "bin" / "python"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AURYN_", "PYTEST_", "PYTHONPATH", "VIRTUAL_ENV"))}
    env.update(AURYN_HOME=str(work / "home"), AURYN_AUTO_INSTALL="0", AURYN_EMBED="0",
               UV_EXCLUDE_NEWER=AS_OF,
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
        """The selection as the action hands it on: pytest's with the plugin, which also runs the cases of a
        test selected by case that no recording measured (auryn_cases.txt: the measured ones)."""
        shutil.rmtree(plugin := work / "plugin", ignore_errors=True)
        sel = json.loads(sh(a.auryn, "tests-for", "--base", frm, "--head", git("rev-parse", "HEAD"), "--json",
                            *(["--pytest-plugin", str(plugin)] if spec["kind"] == "pytest" else []),
                            ok=(0, 3), graph=graph))   # exit code 3: every test
        cases = plugin / "auryn_cases.txt"
        sel["measured"] = set(cases.read_text(encoding="utf-8").splitlines()) if cases.exists() else set()
        return sel

    def count(sel):
        """(tests selected, tests the project has): pytest's by case, as pytest itself lists them."""
        if spec["kind"] != "pytest":
            known = sel.get("known_tests") or 1
            return (known if sel["run_all"] else sel["selected_tests"]), known
        try:
            ids = set(tia._pytest_ids(root))
        except RuntimeError:   # a change that doesn't load on its own
            ids = listed
        return len(runs(sel, ids)), len(ids)

    def runs(sel, ids):
        """Those of the pytest cases `ids` the selection runs, by the plugin's rules (auryn_select.py)."""
        files = {t.split("::")[0] for t in sel["tests"]}
        if sel["run_all"] or any(not (root / f).exists() for f in files):   # (a selected file that isn't there: every test)
            return ids
        kept = set(tia._kept(set(sel["tests"]), sel["measured"], ids))
        whole = files - {t.split("::")[0] for t in kept}   # none of its tests are named (stale ids): the whole file
        return kept | {t for t in ids if t.split("::")[0] in whole}

    log(f"{a.project} at {base[:10]}, {len(picked)} changes")
    os.environ.clear()
    os.environ.update(env)   # tia's runs take `python`, `go`, `mvn` from PATH: the project's
    listed = set(tia._pytest_ids(root)) if spec["kind"] == "pytest" else set()
    ingest("main")
    collect()

    def ask():
        """What a pull request at the checked-out commit runs, by a copy of main's graph brought to it."""
        sh(a.auryn, "graph", "copy", "main", "pr", "--replace")
        ingest("pr")
        return select("pr", base)

    def commit(message):
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", message, "--no-verify")

    changes, left_out = [], []
    for sha in picked:
        subject = git("log", "-1", "--format=%s", sha)[:80]
        patch = work / "change.patch"
        sh("git", "diff", "--binary", f"--output={patch}", f"{sha}^1", sha, "--", ".", ":(exclude)*.md", ":(exclude)*.rst")
        if subprocess.run(["git", "apply", "--3way", "--index", str(patch)], cwd=root, capture_output=True).returncode:
            left_out.append(sha[:10])
            git("reset", "-q", "--hard", base)
            continue
        commit("change")
        sel = ask()
        every = bool(sel["run_all"])
        n, known = count(sel)
        changes.append(c := {"sha": sha[:10], "subject": subject, "selected": n, "known": known,
                             "test_share": min(1.0, n / known),
                             "run_all": str(sel["run_all"][0])[:120] if every else None, "why": why(sel)})
        log(f"{c['sha']} {n}/{known} tests{' EVERY TEST: ' + c['run_all'] if every else ''} | {subject}")
        git("reset", "-q", "--hard", base)
    log(f"{len(left_out)} changes don't apply on their own: {' '.join(left_out)}")

    def save(broken):
        got = {"project": a.project, "repo": spec["repo"], "base": base, **summarize(changes, broken),
               "seconds": round(time.time() - t0), "left_out": left_out, "detail": changes, "fault_detail": broken}
        a.out.write_text(json.dumps(got, indent=1) + "\n")
        return got

    save([])   # the savings, whatever happens to a suite with a fault in it
    kept = HERE / "failing" / f"{a.project}.json"
    # (a case's id may hold the checkout's own path: kept as `{root}`)
    known_faults = json.loads(kept.read_text().replace("{root}", str(root))) if kept.exists() else {}
    stale = {t for f in known_faults.get("faults", ()) for t in f["failing"]} - listed if listed else set()
    if stale:
        log(f"{len(stale)} kept failing tests are not the suite's, such as {sorted(stale)[0]}: finding them again")
    if known_faults.get("base") != base or stale:
        known_faults = {"base": base, "faults": find_failing(a, root, picked, git, log, listed)}
        a.failing_out.write_text(json.dumps(known_faults, indent=1).replace(str(root), "{root}") + "\n")
    broken = []
    for f in known_faults["faults"]:
        path = root / f["path"]
        path.write_text(faults.insert(path.read_text(), f["line"], f["statement"]))
        commit("fault")
        sel = ask()
        every = bool(sel["run_all"])
        kept = runs(sel, listed)
        missed = [] if every else [t for t in f["failing"] if t not in kept and not tia._keeps(set(sel["tests"]), sel["measured"], t)]
        broken.append({**f, "run_all": every, "selected": len(sel["tests"]), "missed": missed})
        log(f"fault at {f['path']}:{f['line']}: {len(f['failing'])} tests fail, {len(missed)} MISSED, "
            f"{'every test' if every else len(sel['tests'])} selected {missed[:3] or ''}")
        git("reset", "-q", "--hard", base)
    result = save(broken)
    print(json.dumps({k: v for k, v in result.items() if not k.endswith("detail")}))
    sh(a.auryn, "stop", ok=(0, 1, 2))
    return 0


def find_failing(a, root, picked, git, log, listed) -> list[dict]:
    """The faults of a project and the tests each makes fail, by running its whole suite with each. A fault no
    test notices, or that lets nothing run or end (a module that no longer loads, a test waiting for ever), says nothing and is left out."""
    touched = {f for sha in picked for f in git("diff", "--name-only", f"{sha}^1", sha).split("\n") if CODE.search(f)}
    files = {f: (root / f).read_text() for f in touched if (root / f).is_file()}
    has_xdist = subprocess.run(["python", "-c", "import xdist"], cwd=root, capture_output=True).returncode == 0
    args = ("-n", "auto") if (root / "pyproject.toml").exists() and has_xdist else ()
    began = time.time()
    before = set(tia._failing(root, SUITE_LIMIT, args, listed))
    limit = 2 * (time.time() - began) + 60   # a fault can leave a test waiting for ever
    before |= set(tia._failing(root, limit, args, listed))   # twice: a flaky test's failure is no fault's
    log(f"finding faults: {len(before)} tests fail with none")
    out = []
    for path, line, statement in faults.pick(files, a.faults, a.project):
        (root / path).write_text(faults.insert(files[path], line, statement))
        try:
            failing = sorted(set(tia._failing(root, limit, args, listed)) - before)
        except RuntimeError as e:
            failing = []
            log(f"{path}:{line}: {str(e)[:120]}")
        (root / path).write_text(files[path])
        log(f"{path}:{line}: {len(failing)} tests fail")
        if failing:
            out.append({"path": path, "line": line, "statement": statement, "failing": failing})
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


if __name__ == "__main__":
    sys.exit(main())
