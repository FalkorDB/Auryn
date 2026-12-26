"""A recording saved to files instead of a graph, and several merged into one (issue #1232).

A suite CI splits across a matrix (pytest markers, files, runners) is recorded in shards: each shard
job runs `coverage collect --save DIR`, which writes what the run collected (`test_collect.Collected`:
each test's coverage, the import-time pass, fixture users' and child processes' coverage, the tests
listed, skipped, failed and measured, their times) to `DIR/` and touches no graph. One job then runs
`coverage collect --merge DIR...`, which ingests the shards as one run that listed and ran every
shard's tests (`merge`).

The file (`FILE`) is gzipped JSON, compact and deterministic: keys sorted, lists sorted, line sets
as range strings (`"1-4,9"`), paths repository-relative with `/`, the gzip header without a time.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import os
from dataclasses import dataclass, field

from auryn.core import test_collect, test_impact

FILE = "auryn-recording.json.gz"
FORMAT = "auryn-recording"
VERSION = 1

# how each `Collected` field merges across shards; a field missing here is refused by `merge` (a new
# field must say how it merges, not be dropped)
_UNION = {"failed", "listed", "skipped", "unmeasured", "measured", "unrecorded", "skipped_cases"}
_HANDLED = _UNION | {"coverage", "everywhere", "durations", "errors", "commands"}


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


def _ranges(lines) -> str:
    out, run = [], None
    for n in sorted(set(lines)):
        if run and n == run[1] + 1:
            run[1] = n
        else:
            run = [n, n]
            out.append(run)
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def _lines(text: str) -> set[int]:
    out: set[int] = set()
    for part in filter(None, text.split(",")):
        a, _, b = part.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out


def _path(p: str) -> str:
    return p.replace("\\", "/")


def _files(files: dict) -> dict[str, str]:
    return {_path(p): _ranges(ls) for p, ls in files.items()}


def _encode(c: test_collect.Collected) -> dict:
    out = {}
    for f in dataclasses.fields(c):
        v = getattr(c, f.name)
        if f.name == "coverage":
            v = {t: _files(files) for t, files in v.items()}
        elif f.name == "everywhere":
            v = _files(v)
        elif f.name in ("commands", "errors"):
            v = list(v)  # in the order they ran
        elif isinstance(v, list):
            v = sorted(set(v))
        out[f.name] = v
    return out


def _decode(d: dict) -> test_collect.Collected:
    known = {f.name for f in dataclasses.fields(test_collect.Collected)}
    unknown = set(d) - known
    if unknown:
        raise ValueError(f"fields this Auryn doesn't know: {', '.join(sorted(unknown))} (saved by a newer Auryn?)")
    kw = dict(d)
    kw["coverage"] = {t: {_path(p): _lines(r) for p, r in files.items()} for t, files in d.get("coverage", {}).items()}
    kw["everywhere"] = {_path(p): _lines(r) for p, r in d.get("everywhere", {}).items()}
    kw["durations"] = {t: float(s) for t, s in d.get("durations", {}).items()}
    return test_collect.Collected(**kw)


def save(dest: str, saved: Saved) -> str:
    """Write `saved` to `dest/FILE` (the folder made if missing), atomically: a run that stops while
    writing leaves no file, not half of one. Returns the file's path."""
    os.makedirs(dest, exist_ok=True)
    doc = {"format": FORMAT, "version": VERSION, "commit": saved.commit, "clean": saved.clean,
           "subset": saved.subset, "since": saved.since, "runners": sorted(saved.runners),
           "all_runners": sorted(saved.all_runners), "listed_any": saved.listed_any,
           "collected": _encode(saved.collected)}
    data = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    path = os.path.join(dest, FILE)
    tmp = path + ".part"
    with open(tmp, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        gz.write(data)
    os.replace(tmp, path)
    return path


def discard(dest: str) -> None:
    """Remove a recording `save` wrote in `dest`, if any: a rerun into the same folder that stops
    before saving must not leave the earlier run's to be merged."""
    for name in (FILE, FILE + ".part"):
        try:
            os.remove(os.path.join(dest, name))
        except FileNotFoundError:
            pass


def load(src: str) -> Saved:
    """Read the recording `save` wrote in folder `src` (or the file itself)."""
    path = src if os.path.isfile(src) else os.path.join(src, FILE)
    if not os.path.isfile(path):
        raise ValueError(f"{src}: no saved recording ({FILE}): did its `coverage collect --save` run finish?")
    try:
        with gzip.open(path, "rb") as fh:
            doc = json.loads(fh.read().decode("utf-8"))
    except (OSError, EOFError, ValueError) as e:
        raise ValueError(f"{path}: not a readable saved recording ({e})") from e
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError(f"{path}: not a saved recording")
    if doc.get("version") != VERSION:
        raise ValueError(f"{path}: saved recording version {doc.get('version')}, this Auryn reads {VERSION}")
    return Saved(collected=_decode(doc["collected"]), commit=doc.get("commit"), clean=bool(doc.get("clean")),
                 subset=bool(doc.get("subset")), since=doc.get("since"), runners=list(doc.get("runners") or []),
                 all_runners=list(doc.get("all_runners") or []), listed_any=bool(doc.get("listed_any", True)),
                 where=src)


def find(paths: list[str]) -> list[str]:
    """The saved recordings among `paths`: a folder holding one, or a folder whose subfolders do (as
    a CI job downloads several shards' artifacts, one folder each). Sorted, each once."""
    out: list[str] = []
    for p in paths:
        if os.path.isfile(p) or os.path.isfile(os.path.join(p, FILE)):
            out.append(p)
            continue
        subs = sorted(os.path.join(p, d) for d in os.listdir(p)) if os.path.isdir(p) else []
        found = [s for s in subs if os.path.isfile(os.path.join(s, FILE))]
        if not found:
            raise ValueError(f"{p}: no saved recording ({FILE}) in it or in its subfolders")
        # a subfolder without one is a shard whose run never finished: refused by `load`
        out += [s for s in subs if os.path.isdir(s)]
    unique: dict[str, str] = {}  # by the file itself: a folder and its file are one recording
    for p in out:
        unique.setdefault(os.path.realpath(p if os.path.isfile(p) else os.path.join(p, FILE)), p)
    return sorted(unique.values())


def _durations(shards: list[test_collect.Collected]) -> dict[str, float]:
    """Each test's time across shards. A test whose cases the shards split (each listed others) took
    their sum -- when every shard listing a case of it timed it, as one run times a test only when
    every listed case of it was (`test_collect._family_times`). A test two shards both listed (run
    twice) took the longer of the times of the shards that listed and timed every case of it."""
    seen: dict[str, list[tuple[set[str], float | None]]] = {}  # test -> (cases listed, time) per shard
    for c in shards:
        per: dict[str, set[str]] = {}
        for rid in c.listed:
            per.setdefault(test_impact._PARAMS.sub("", rid), set()).add(rid)
        for bare in set(per) | set(c.durations):
            seen.setdefault(bare, []).append((per.get(bare, set()), c.durations.get(bare)))
    out: dict[str, float] = {}
    for bare in sorted({t for c in shards for t in c.durations}):
        sets = [s for s, _ in seen[bare]]
        timed = [t for _, t in seen[bare] if t is not None]
        every = set().union(*sets)
        if sum(map(len, sets)) != len(every):  # a case listed twice: run twice
            whole = [t for s, t in seen[bare] if t is not None and s == every]
            if whole:  # the longer of the runs that timed every case
                out[bare] = max(whole)
        elif len(timed) == len(sets):
            out[bare] = sum(timed)
        # else a shard listing some of its cases didn't time them: unknown, as in one run
    return out


def merge(saved: list[Saved]) -> test_collect.Collected:
    """One `Collected` for several shards, as one run that listed and ran every shard's tests would
    have collected: the tests listed, failed, skipped, measured... unioned (a test measured in one
    shard is measured, though another skipped it); coverage unioned by test, file and line (a test
    two shards ran keeps what both ran); the import-time code unioned; times as `_durations`.
    Refuses a shard whose run had errors: its recording is partial, and so would the graph be."""
    if not saved:
        raise ValueError("no saved recordings to merge")
    bad = [s for s in saved if s.collected.errors]
    if bad:
        raise ValueError("; ".join(f"{s.where}: its run failed ({'; '.join(s.collected.errors)})" for s in bad))
    fields = {f.name for f in dataclasses.fields(test_collect.Collected)}
    if fields - _HANDLED:
        raise ValueError(f"no merge rule for {', '.join(sorted(fields - _HANDLED))}")
    shards = [s.collected for s in saved]
    out = test_collect.Collected()
    for name in sorted(fields & _UNION):
        setattr(out, name, sorted({x for c in shards for x in getattr(c, name)}))
    ran = {test_impact._PARAMS.sub("", r) for r in out.measured}
    out.unmeasured = [r for r in out.unmeasured if test_impact._PARAMS.sub("", r) not in ran]
    for c in shards:
        test_collect._merge_coverage(out.coverage, c.coverage)
        for path, lines in c.everywhere.items():
            out.everywhere.setdefault(path, set()).update(lines)
        out.commands += c.commands
    out.durations = _durations(shards)
    return out
