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
    under the empty context, as coverage.py records code no context covers; the part of it that is
    fixture code every test of the shard used is also under `|suite-fixture` (the suite's only if
    every shard's tests used it). Paths are
    repository-relative with `/`. Shards combine with coverage.py's own `CoverageData.update` (what
    `coverage combine` does), and coverage.py's tools read the file (`coverage report --contexts`).
    Not `.coverage`: upload-artifact leaves hidden files out by default.
  * `junit.xml` -- JUnit XML, a <testsuite> per runner: a <testcase> per test (a parameter case's own id) it ran,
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
    `no_lines` (tests recorded with no line: coverage.py keeps no context without one); `errors`;
    `untested_files`, by runner run, the files its coverage measured that no line of ran; `ran_files`,
    the files a line of which ran.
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
VERSION = 2  # 2: `STATE` contexts (an older Auryn would read them as tests)
_READS = (1, 2)
_UNCOUNTED = "auryn.counted"
FIXTURES = "|suite-fixture"  # the coverage context of `Collected.fixture_everywhere`
STATE = "|state|"  # + a test id: the coverage context of its `Collected.state_lines`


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
    return p.replace(os.sep, "/")  # this system's separator; a `\\` in a POSIX name is the name's


def _write_coverage(path: str, c: test_collect.Collected) -> None:
    data = _coverage_data(path)
    for ctx, files in ([("", c.everywhere), (FIXTURES, c.fixture_everywhere)] + sorted(c.coverage.items())
                       + sorted((STATE + rid, files) for rid, files in c.state_lines.items())):
        lines = {_path(p): sorted(ls) for p, ls in files.items() if ls}
        if lines or not ctx:  # the empty context always: coverage.py writes no file without one
            data.set_context(ctx)
            data.add_lines(lines)
    data.write()


def _read_coverage(data) -> tuple[dict[str, dict[str, set[int]]], dict[str, set[int]], dict[str, set[int]]]:
    """A CoverageData (read) -> ({test id: {path: lines}}, the empty context's {path: lines}, the
    `FIXTURES` context's)."""
    cov: dict[str, dict[str, set[int]]] = defaultdict(dict)
    for path in sorted(data.measured_files()):
        for line, contexts in data.contexts_by_lineno(path).items():
            for ctx in contexts:
                cov[ctx].setdefault(path.replace("\\", "/") if os.sep == "\\" else path, set()).add(line)
    every, fixtures = cov.pop("", {}), cov.pop(FIXTURES, {})
    return dict(cov), every, fixtures


def _pop_state(cov: dict[str, dict[str, set[int]]]) -> dict[str, dict[str, set[int]]]:
    """Take the `STATE` contexts out of a recording's coverage: {test id: its state lines}."""
    return {ctx[len(STATE):]: cov.pop(ctx) for ctx in [c for c in cov if c.startswith(STATE)]}


def _runs_of(c: test_collect.Collected) -> set[str]:
    return {r for runs, _ in c.timing.values() for r in runs}


def _skipped_ids(c: test_collect.Collected) -> set[str]:
    """The ids that were skipped: the skipped parameter cases, and each run of a test every case of
    which was skipped (by the runner's listing, or its coverage: JVM runners time no test)."""
    ran = {test_impact._PARAMS.sub("", r) for r in c.measured}
    whole = {r for r in c.unmeasured if r not in ran}
    return set(c.skipped_cases) | {r for r in _runs_of(c) | set(c.coverage) if test_impact._PARAMS.sub("", r) in whole}


def _case(suite, rid: str, secs: float | None, counted: bool, failed: set[str], skipped: set[str]) -> None:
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


def _write_junit(path: str, c: test_collect.Collected) -> None:
    """A <testsuite> per runner (its runs, in its order: `durations` are per runner), and one, `""`,
    for the tests recorded that no runner timed runs of (failed, skipped, a JVM runner's)."""
    failed, skipped = set(c.failed), _skipped_ids(c)
    root = ET.Element("testsuites")
    for runner, (ran, pairs) in c.timing.items():
        suite = ET.SubElement(root, "testsuite", name=runner)
        times: dict[str, list[float]] = defaultdict(list)
        for rid, secs in pairs:
            times[rid].append(secs)
        for rid in sorted(ran):
            _case(suite, rid, times[rid].pop(0) if times.get(rid) else None, True, failed, skipped)
        for rid in sorted(r for r, ts in times.items() if ts):  # timed under an id not listed, or more often
            for secs in times[rid]:
                _case(suite, rid, secs, False, failed, skipped)
    timed = {rid for _, pairs in c.timing.values() for rid, _ in pairs}  # each written above
    rest = sorted((failed | set(c.coverage) | skipped) - _runs_of(c) - timed)
    if rest:
        suite = ET.SubElement(root, "testsuite", name="")
        for rid in rest:
            _case(suite, rid, None, False, failed, skipped)
    for suite in root:
        cases = suite.findall("testcase")
        suite.set("tests", str(len(cases)))
        suite.set("failures", str(sum(1 for tc in cases if tc.find("failure") is not None)))
        suite.set("skipped", str(sum(1 for tc in cases if tc.find("skipped") is not None)))
        suite.set("errors", "0")
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _read_junit(path: str):
    """-> (timing, failed, skipped cases): by runner, its counted runs and timed runs; the failed
    ids; the skipped parameter cases."""
    timing: dict[str, tuple[list[str], list[tuple[str, float]]]] = {}
    failed, skipped = set(), set()
    for suite in ET.parse(path).iter("testsuite"):
        runner = suite.get("name") or ""
        for tc in suite.iter("testcase"):
            rid = tc.get("name") or ""
            if runner:
                ran, times = timing.setdefault(runner, ([], []))
                if not any(p.get("name") == _UNCOUNTED and p.get("value") == "false" for p in tc.iter("property")):
                    ran.append(rid)
                if tc.get("time") is not None:
                    times.append((rid, float(tc.get("time"))))
            if tc.find("failure") is not None or tc.find("error") is not None:
                failed.add(rid)
            elif tc.find("skipped") is not None and rid != test_impact._PARAMS.sub("", rid):
                skipped.add(rid)
    return timing, sorted(failed), sorted(skipped)


def _durations(timing: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for ran, times in timing.values():  # runner by runner, in their order, as a run updates them
        out.update(test_collect._family_times(ran, times))
    return out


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
        "subset": saved.subset, "since": saved.since, "runners": list(saved.runners),
        "all_runners": list(saved.all_runners), "listed_any": saved.listed_any,
        "listed": sorted(set(c.listed)), "measured": sorted(set(c.measured)),
        "unmeasured": sorted(set(c.unmeasured)), "unrecorded": sorted(set(c.unrecorded)),
        "skipped": sorted(set(c.skipped)), "errors": list(c.errors),
        "no_lines": sorted(rid for rid, files in c.coverage.items() if not any(files.values())),
        "untested_files": {r: sorted(fs) for r, fs in c.untested_files.items()},
        "ran_files": sorted(c.ran_files)})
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
    if doc.get("version") not in _READS:
        raise ValueError(f"{path}: saved recording version {doc.get('version')}, this Auryn reads {' or '.join(map(str, _READS))}")
    for name in (COVERAGE, JUNIT):
        if not os.path.isfile(os.path.join(src, name)):
            raise ValueError(f"{src}: its recording lacks {name}")
    return doc


def _collected(src: str, doc: dict, data) -> test_collect.Collected:
    cov, every, fixtures = _read_coverage(data)
    state = _pop_state(cov)
    try:
        timing, failed, skipped_cases = _read_junit(os.path.join(src, JUNIT))
    except ET.ParseError as e:
        raise ValueError(f"{src}: its {JUNIT} is not readable ({e})") from e
    c = test_collect.Collected(coverage=cov, everywhere=every, fixture_everywhere=fixtures, failed=failed,
                               timing=timing, listed=list(doc.get("listed") or []),
                               measured=list(doc.get("measured") or []), unmeasured=list(doc.get("unmeasured") or []),
                               unrecorded=list(doc.get("unrecorded") or []), skipped=list(doc.get("skipped") or []),
                               errors=list(doc.get("errors") or []), skipped_cases=skipped_cases)
    c.passed_cases = {rid for _, times in timing.values() for rid, _ in times}
    c.state_lines = state
    for rid in doc.get("no_lines") or []:
        c.coverage.setdefault(rid, {})
    # (a recording saved before #1240 has none: no file is known untested by its runners)
    c.ran_files = set(doc.get("ran_files") or [])
    c.untested_files = ({r: set(fs) for r, fs in doc["untested_files"].items()} if "untested_files" in doc
                        else {r: set() for r in doc.get("runners") or []})
    c.durations = _durations(timing)
    return c


def _saved(src: str, doc: dict, collected: test_collect.Collected) -> Saved:
    return Saved(collected=collected, commit=doc.get("commit"), clean=bool(doc.get("clean")),
                 subset=bool(doc.get("subset")), since=doc.get("since"), runners=list(doc.get("runners") or []),
                 all_runners=list(doc.get("all_runners") or []), listed_any=bool(doc.get("listed_any", True)),
                 where=src)


def load(src: str) -> Saved:
    """Read the recording `save` wrote in folder `src`."""
    doc = _sidecar(src)
    if os.path.getsize(os.path.join(src, COVERAGE)) == 0:  # coverage.py would read it as no coverage
        raise ValueError(f"{src}: its {COVERAGE} is empty (cut short?)")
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


def _timing(saved: list[Saved]) -> dict[str, tuple[list[str], list[tuple[str, float]]]]:
    """The runs one run of every shard's tests would have timed, by runner (in the repository's
    order of runners): each id's runs from one shard -- a case two shards both ran (run twice) from
    the shard whose runs took longer."""
    order = list(dict.fromkeys([n for s in saved for n in s.all_runners]
                               + sorted({n for s in saved for n in s.collected.timing})))
    out: dict[str, tuple[list[str], list[tuple[str, float]]]] = {}
    for runner in order:
        best: dict[str, tuple[float, int, list[str], list[tuple[str, float]]]] = {}
        for i, s in enumerate(saved):
            runs, pairs = s.collected.timing.get(runner, ([], []))
            ran: dict[str, list[str]] = defaultdict(list)
            timed: dict[str, list[tuple[str, float]]] = defaultdict(list)
            for rid in runs:
                ran[rid].append(rid)
            for rid, secs in pairs:
                timed[rid].append((rid, secs))
            for rid in set(ran) | set(timed):
                key = (sum(t for _, t in timed[rid]), -i, ran[rid], timed[rid])
                if rid not in best or key[:2] > best[rid][:2]:
                    best[rid] = key
        if best:
            out[runner] = ([r for rid in sorted(best) for r in best[rid][2]],
                           [t for rid in sorted(best) for t in best[rid][3]])
    return out


def _fixture_code(out: test_collect.Collected, saved: list[Saved]) -> None:
    """Fixture code every test of a shard used (`Collected.fixture_everywhere`) is the suite's only
    if every shard's tests used it too; else it is the tests' of the shards that ran it, as one run
    credits a fixture's lines to the tests that used it."""
    # pytest's: its fixtures, and its tests (`path.py::name`) -- a shard of other runners only says
    # nothing of them
    shards = [s.collected for s in saved if any(".py::" in rid for rid in s.collected.listed)]
    keys = {(p, ln) for c in shards for p, ls in c.fixture_everywhere.items() for ln in ls}
    for p, ln in sorted(keys):
        users = [c for c in shards if ln in c.fixture_everywhere.get(p, ())]
        if len(users) == len(shards):
            out.fixture_everywhere.setdefault(p, set()).add(ln)
            continue
        # import-time code of a shard (in its `everywhere`, not from a fixture) stays the suite's
        if not any(ln in c.everywhere.get(p, ()) and ln not in c.fixture_everywhere.get(p, ()) for c in shards):
            out.everywhere.get(p, set()).discard(ln)
        for c in users:
            for rid in c.listed:
                if ".py::" in rid:
                    out.coverage.setdefault(rid, {}).setdefault(p, set()).add(ln)
    for p in [p for p, ls in out.everywhere.items() if not ls]:
        del out.everywhere[p]


def merge(saved: list[Saved], dirs: list[str] | None = None) -> test_collect.Collected:
    """One `Collected` for several shards, as one run that listed and ran every shard's tests would
    have collected: the coverage combined by coverage.py (`CoverageData.update`: by test, file and
    line), the tests listed, failed, skipped, measured... unioned (a test measured in one shard is
    measured, though another skipped it), fixture code as `_fixture_code`, times as one run would
    give them (`_timing`). Refuses a shard whose run had errors: its recording is partial, and so
    would the graph be."""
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
            out.coverage, out.everywhere, _ = _read_coverage(combined)
            out.state_lines = _pop_state(out.coverage)
            if hasattr(combined, "close"):  # coverage.py 7.10+: let the folder go (Windows)
                combined.close()
    else:
        for c in shards:
            test_collect._merge_coverage(out.coverage, c.coverage)
            test_collect._merge_coverage(out.state_lines, c.state_lines)
            for path, lines in c.everywhere.items():
                out.everywhere.setdefault(path, set()).update(lines)
    _fixture_code(out, saved)
    for c in shards:  # a test recorded with no line, failed before one or skipped: still recorded
        for rid, files in c.coverage.items():
            if not any(files.values()):
                out.coverage.setdefault(rid, {})
    # a test every case of which one shard skipped is recorded there by its bare id: not where
    # another shard ran a case of it (one run records it by its cases)
    cased = {test_impact._PARAMS.sub("", r) for r in out.coverage if r != test_impact._PARAMS.sub("", r)}
    for rid in [r for r, files in out.coverage.items() if r in cased and not any(files.values())]:
        del out.coverage[rid]
    out.timing = _timing(saved)
    out.durations = _durations(out.timing)
    out.ran_files = {f for c in shards for f in c.ran_files}
    for c in shards:  # a runner's untested files: those no shard that ran it ran a line of
        for r, fs in c.untested_files.items():
            out.untested_files[r] = out.untested_files[r] & set(fs) if r in out.untested_files else set(fs)
    return out
