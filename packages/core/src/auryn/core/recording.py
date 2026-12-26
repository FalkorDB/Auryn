"""A recording saved to files instead of a graph, and several merged into one (issue #1232).

A suite CI splits across a matrix (pytest markers, files, runners) is recorded in shards: each shard
job runs `coverage collect --save DIR`, which writes what the run collected (`test_collect.Collected`)
to DIR and touches no graph. One job then runs `coverage collect --merge DIR...`, which ingests the
shards as one run that listed and ran every shard's tests (`merge`).

DIR holds standard files wherever a standard holds the data, and a small sidecar for the rest:

  * `coverage.db` -- a coverage.py data file (SQLite; `coverage.CoverageData`), one dynamic context
    per test id, as `coverage collect` credits the lines: what the test ran itself, in its fixtures'
    setup (a shared fixture's lines in every user's context), in the child processes it started,
    and the import of its own modules. Code run outside every test (at import, collected first) is
    under the empty context, as coverage.py records code no context covers. Paths are
    repository-relative with `/`. Shards combine with coverage.py's own `CoverageData.update` (what
    `coverage combine` does), and coverage.py's tools read the file (`coverage report --contexts`).
    Not `.coverage`: upload-artifact leaves hidden files out by default.
  * `junit.xml` -- JUnit XML: a <testcase> per test (a parameter case's own id) each runner ran,
    with its `time` when it passed and the runner timed it, `<failure>` when it failed, `<skipped>`
    when a parameter case was skipped. A case the run recorded under an id its listing didn't have
    (built from a repr), or that the runner didn't time tests by, has the property
    `auryn.counted=false`: not counted towards its test's time.
  * `auryn-recording.json` (`SIDECAR`) -- what no standard file holds: `format`/`version`; the run's
    `commit`, `clean` checkout, `runners` run and `all_runners`, `subset` (`--tests`), `since`,
    `listed_any` (False: `--tests` named none, nothing listed); the tests the runners `listed` (a test
    no shard lists is no longer listed); the per-test marks Auryn derives per runner -- `measured`
    and `unmeasured` (a case of it ran / every case skipped, by its id without a case), `unrecorded`
    (started a process whose coverage wasn't recorded), `skipped` (listed, gone before it ran);
    `no_lines` (tests recorded with no line: coverage.py keeps no context without one); `errors`.
    Written last: a folder without it holds no finished recording.
"""

from __future__ import annotations

import json
import os
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core import test_collect, test_impact

COVERAGE = "coverage.db"
JUNIT = "junit.xml"
SIDECAR = "auryn-recording.json"
FILES = (COVERAGE, JUNIT, SIDECAR)
FORMAT = "auryn-recording"
VERSION = 1
_UNCOUNTED = "auryn.counted"


@dataclass
class Saved:
    """One shard's recording, as `save` wrote it."""
    collected: test_collect.Collected
    commit: str | None = None       # HEAD when the run started
    clean: bool = False             # the checkout had no uncommitted change
    subset: bool = False            # `--tests`: only some tests ran (the rest keep their coverage)
    since: str | None = None        # `--since`, with `--tests`
    runners: list[str] = field(default_factory=list)      # the runners it ran
    all_runners: list[str] = field(default_factory=list)  # every runner of the repository
    listed_any: bool = True         # False: `--tests` was empty, nothing was listed or run
    where: str = ""                 # the folder it was read from, for messages


def _coverage_data(path: str):
    try:
        from coverage import CoverageData
    except ImportError as e:  # a dependency of auryn-core; an install without it is broken
        raise ValueError("coverage.py is needed to save or merge recordings: pip install coverage") from e
    return CoverageData(path)


def _path(p: str) -> str:
    return p.replace("\\", "/")


def _write_coverage(path: str, c: test_collect.Collected) -> None:
    data = _coverage_data(path)
    data.set_context("")
    data.add_lines({_path(p): sorted(ls) for p, ls in c.everywhere.items()})
    for rid in sorted(c.coverage):
        files = {_path(p): sorted(ls) for p, ls in c.coverage[rid].items() if ls}
        if files:
            data.set_context(rid)
            data.add_lines(files)
    data.write()


def _read_coverage(data) -> tuple[dict[str, dict[str, set[int]]], dict[str, set[int]]]:
    """A CoverageData (read) -> ({test id: {path: lines}}, the empty context's {path: lines})."""
    cov: dict[str, dict[str, set[int]]] = defaultdict(dict)
    for path in sorted(data.measured_files()):
        for line, contexts in data.contexts_by_lineno(path).items():
            for ctx in contexts:
                cov[ctx].setdefault(_path(path), set()).add(line)
    every = cov.pop("", {})
    return dict(cov), every


def _skipped_ids(c: test_collect.Collected) -> set[str]:
    """The run ids that were skipped: the skipped parameter cases, and every run of a test every case
    of which was skipped."""
    ran = {test_impact._PARAMS.sub("", r) for r in c.measured}
    whole = {r for r in c.unmeasured if r not in ran}
    return set(c.skipped_cases) | {r for r in c.ran if test_impact._PARAMS.sub("", r) in whole}


def _write_junit(path: str, c: test_collect.Collected) -> None:
    times: dict[str, list[float]] = defaultdict(list)
    for rid, secs in c.times:
        times[rid].append(secs)
    cases: list[tuple[str, float | None, bool]] = []  # (id, time, counted): one per run
    for rid in sorted(c.ran):
        cases.append((rid, times[rid].pop(0) if times.get(rid) else None, True))
    # runs no listed id stands for: timed under another id, more often than listed, or not timed
    for rid in sorted(set(times) | set(c.failed) | set(c.coverage) | _skipped_ids(c)):
        cases += [(rid, t, False) for t in times.get(rid, ())]
        if rid not in c.ran and not times.get(rid):
            cases.append((rid, None, False))
    failed, skipped = set(c.failed), _skipped_ids(c)
    suite = ET.Element("testsuite", name="auryn", tests=str(len(cases)),
                       failures=str(sum(1 for r, _, _ in cases if r in failed)),
                       skipped=str(sum(1 for r, _, _ in cases if r in skipped)), errors="0")
    for rid, secs, counted in cases:
        tc = ET.SubElement(suite, "testcase", name=rid, classname=rid.split("::", 1)[0])
        if secs is not None:
            tc.set("time", repr(float(secs)))
        if not counted:
            props = ET.SubElement(tc, "properties")
            ET.SubElement(props, "property", name=_UNCOUNTED, value="false")
        if rid in failed:
            ET.SubElement(tc, "failure", message="failed")
        elif rid in skipped:
            ET.SubElement(tc, "skipped", message="skipped")
    root = ET.Element("testsuites")
    root.append(suite)
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _read_junit(path: str) -> tuple[list[str], list[tuple[str, float]], list[str], list[str]]:
    """-> (ran, times, failed, skipped cases): the run ids counted, each timed run, the failed ids,
    the skipped parameter cases."""
    ran, times, failed, skipped = [], [], set(), set()
    for tc in ET.parse(path).iter("testcase"):
        rid = tc.get("name") or ""
        counted = not any(p.get("name") == _UNCOUNTED and p.get("value") == "false" for p in tc.iter("property"))
        if counted:
            ran.append(rid)
        if tc.get("time") is not None:
            times.append((rid, float(tc.get("time"))))
        if tc.find("failure") is not None or tc.find("error") is not None:
            failed.add(rid)
        elif tc.find("skipped") is not None and rid != test_impact._PARAMS.sub("", rid):
            skipped.add(rid)
    return ran, times, sorted(failed), sorted(skipped)


def _dump(path: str, doc: dict) -> None:
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, sort_keys=True, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def discard(dest: str) -> None:
    """Remove a recording `save` wrote in `dest`, if any: a rerun into the same folder that stops
    before saving must not leave the earlier run's to be merged."""
    for name in (SIDECAR, *FILES):  # the sidecar first: without it the folder holds no recording
        for p in (name, name + ".part"):
            try:
                os.remove(os.path.join(dest, p))
            except FileNotFoundError:
                pass


def save(dest: str, saved: Saved) -> str:
    """Write `saved` to `dest` (made if missing): the coverage, the JUnit report, then the sidecar,
    last, so a run that stops while writing leaves no finished recording. Returns `dest`."""
    os.makedirs(dest, exist_ok=True)
    discard(dest)
    c = saved.collected
    _write_coverage(os.path.join(dest, COVERAGE), c)
    _write_junit(os.path.join(dest, JUNIT), c)
    _dump(os.path.join(dest, SIDECAR), {
        "format": FORMAT, "version": VERSION, "commit": saved.commit, "clean": saved.clean,
        "subset": saved.subset, "since": saved.since, "runners": sorted(saved.runners),
        "all_runners": sorted(saved.all_runners), "listed_any": saved.listed_any,
        "listed": sorted(set(c.listed)), "measured": sorted(set(c.measured)),
        "unmeasured": sorted(set(c.unmeasured)), "unrecorded": sorted(set(c.unrecorded)),
        "skipped": sorted(set(c.skipped)), "errors": list(c.errors),
        "no_lines": sorted(rid for rid, files in c.coverage.items() if not any(files.values()))})
    return dest


def _sidecar(src: str) -> dict:
    path = os.path.join(src, SIDECAR)
    if not os.path.isfile(path):
        raise ValueError(f"{src}: no saved recording ({SIDECAR}): did its `coverage collect --save` run finish?")
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as e:
        raise ValueError(f"{path}: not a readable saved recording ({e})") from e
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError(f"{path}: not a saved recording")
    if doc.get("version") != VERSION:
        raise ValueError(f"{path}: saved recording version {doc.get('version')}, this Auryn reads {VERSION}")
    for name in (COVERAGE, JUNIT):
        if not os.path.isfile(os.path.join(src, name)):
            raise ValueError(f"{src}: its recording lacks {name}")
    return doc


def _collected(src: str, doc: dict, data) -> test_collect.Collected:
    cov, every = _read_coverage(data)
    try:
        ran, times, failed, skipped_cases = _read_junit(os.path.join(src, JUNIT))
    except ET.ParseError as e:
        raise ValueError(f"{src}: its {JUNIT} is not readable ({e})") from e
    c = test_collect.Collected(coverage=cov, everywhere=every, failed=failed, ran=ran, times=times,
                               listed=list(doc.get("listed") or []), measured=list(doc.get("measured") or []),
                               unmeasured=list(doc.get("unmeasured") or []),
                               unrecorded=list(doc.get("unrecorded") or []), skipped=list(doc.get("skipped") or []),
                               errors=list(doc.get("errors") or []))
    c.skipped_cases = skipped_cases
    c.passed_cases = {rid for rid, _ in times}
    for rid in doc.get("no_lines") or []:
        c.coverage.setdefault(rid, {})
    c.durations = test_collect._family_times(c.ran, c.times)
    return c


def _saved(src: str, doc: dict, collected: test_collect.Collected) -> Saved:
    return Saved(collected=collected, commit=doc.get("commit"), clean=bool(doc.get("clean")),
                 subset=bool(doc.get("subset")), since=doc.get("since"), runners=list(doc.get("runners") or []),
                 all_runners=list(doc.get("all_runners") or []), listed_any=bool(doc.get("listed_any", True)),
                 where=src)


def load(src: str) -> Saved:
    """Read the recording `save` wrote in folder `src`."""
    doc = _sidecar(src)
    data = _coverage_data(os.path.join(src, COVERAGE))
    try:
        data.read()
    except Exception as e:  # coverage.py's DataError, sqlite3 errors: an unreadable file
        raise ValueError(f"{src}: its {COVERAGE} is not a readable coverage.py data file ({e})") from e
    return _saved(src, doc, _collected(src, doc, data))


def find(paths: list[str]) -> list[str]:
    """The saved recordings among `paths`: a folder holding one, or a folder whose subfolders do (as
    a CI job downloads several shards' artifacts, one folder each). Sorted, each once."""
    out: list[str] = []
    for p in paths:
        if os.path.isfile(p):  # one of a recording's files: its folder
            p = os.path.dirname(p) or "."
        if os.path.isfile(os.path.join(p, SIDECAR)):
            out.append(p)
            continue
        subs = sorted(os.path.join(p, d) for d in os.listdir(p)) if os.path.isdir(p) else []
        if not any(os.path.isfile(os.path.join(s, SIDECAR)) for s in subs):
            raise ValueError(f"{p}: no saved recording ({SIDECAR}) in it or in its subfolders")
        # a subfolder without one is a shard whose run never finished: refused by `load`
        out += [s for s in subs if os.path.isdir(s)]
    unique: dict[str, str] = {}
    for p in out:
        unique.setdefault(os.path.realpath(p), p)
    return sorted(unique.values())


def _runs(shards: list[test_collect.Collected]) -> tuple[list[str], list[tuple[str, float]]]:
    """The runs one run of every shard's tests would have timed: each id's runs from one shard -- a
    case two shards both ran (run twice) from the shard whose runs took longer."""
    best: dict[str, tuple[float, int, list[str], list[tuple[str, float]]]] = {}
    for i, c in enumerate(shards):
        ran: dict[str, list[str]] = defaultdict(list)
        timed: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for rid in c.ran:
            ran[rid].append(rid)
        for rid, secs in c.times:
            timed[rid].append((rid, secs))
        for rid in set(ran) | set(timed):
            key = (sum(s for _, s in timed[rid]), -i, ran[rid], timed[rid])
            if rid not in best or key[:2] > best[rid][:2]:
                best[rid] = key
    return ([r for rid in sorted(best) for r in best[rid][2]],
            [t for rid in sorted(best) for t in best[rid][3]])


def merge(saved: list[Saved], dirs: list[str] | None = None) -> test_collect.Collected:
    """One `Collected` for several shards, as one run that listed and ran every shard's tests would
    have collected: the coverage combined by coverage.py (`CoverageData.update`: by test, file and
    line), the tests listed, failed, skipped, measured... unioned (a test measured in one shard is
    measured, though another skipped it), times as one run would give them (`_runs`). Refuses a
    shard whose run had errors: its recording is partial, and so would the graph be."""
    if not saved:
        raise ValueError("no saved recordings to merge")
    bad = [s for s in saved if s.collected.errors]
    if bad:
        raise ValueError("; ".join(f"{s.where}: its run failed ({'; '.join(s.collected.errors)})" for s in bad))
    shards = [s.collected for s in saved]
    out = test_collect.Collected()
    for name in ("failed", "listed", "skipped", "unmeasured", "measured", "unrecorded", "skipped_cases"):
        setattr(out, name, sorted({x for c in shards for x in getattr(c, name)}))
    # a case one shard skipped and another passed ran, as across a run's runners
    out.passed_cases = {x for c in shards for x in c.passed_cases}
    out.skipped_cases = [r for r in out.skipped_cases if r not in out.passed_cases]
    ran = {test_impact._PARAMS.sub("", r) for r in out.measured}
    out.unmeasured = [r for r in out.unmeasured if test_impact._PARAMS.sub("", r) not in ran]
    if dirs is not None:  # the files themselves: combined as coverage.py combines them
        # into a file, not coverage.py's in-memory database: that one is shared by name within the
        # process, and a coverage.py measuring this process (pytest-cov) holds it already
        with tempfile.TemporaryDirectory(prefix="auryn-merge-", ignore_cleanup_errors=True) as tmp:
            combined = _coverage_data(os.path.join(tmp, COVERAGE))
            for d in dirs:
                one = _coverage_data(os.path.join(d, COVERAGE))
                one.read()
                combined.update(one)
            out.coverage, out.everywhere = _read_coverage(combined)
            if hasattr(combined, "close"):  # coverage.py 7.10+: let the folder go (Windows)
                combined.close()
    else:
        for c in shards:
            test_collect._merge_coverage(out.coverage, c.coverage)
            for path, lines in c.everywhere.items():
                out.everywhere.setdefault(path, set()).update(lines)
    for c in shards:  # a test recorded with no line, failed before one or skipped: still recorded
        for rid, files in c.coverage.items():
            if not any(files.values()):
                out.coverage.setdefault(rid, {})
    out.ran, out.times = _runs(shards)
    out.durations = test_collect._family_times(out.ran, out.times)
    return out
