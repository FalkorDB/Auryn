"""Read a coverage.py data file with per-test contexts (`pytest --cov-context=test`) into a compact
report: for each measured file, its executed lines grouped by the contexts that ran them.

What `coverage json -i --show-contexts` reports -- the same files, the same lines, the same
contexts -- without its cost: one process writing every context name again for every line (and
again for every function and class region), which on a suite of a few thousand tests is a JSON of
gigabytes and minutes on one core (Auryn's own suite: 6.9 GB, 170 s, then 190 s to read it back).
Most of the rest is its analysis of each file's source, which decides only whether the file is
reported (a source found that parses); here a Python file just has to compile. The files are read
in parallel, each worker opening the data file itself, and a context's lines in a file are written
once: contexts that ran the same lines share one entry.

It runs under the PROJECT's Python, where coverage.py is installed (not Auryn's): Auryn copies this
file next to its pytest plugins and runs `python auryn_covread.py DATA OUT JOBS` in the project's
folder, so coverage.py reads the project's own configuration ([report] include/omit/contexts, its
file tracers), as `coverage json` would. Hence plain Python with no Auryn imports, and spawn-safe
(no fork assumptions: Windows, macOS).

Exit 0: OUT holds {"auryn_contexts": 1, "contexts": [name, ...], "files": [[path, [[lines,
[context index, ...]], ...]], ...]}, `path` as `coverage json` names the file. Exit 2: nothing to
report (as `coverage json` fails then). Exit 3: this coverage.py can't be read this way (too old,
an API moved) or a [paths] remapping is configured -- the caller falls back to `coverage json`.
"""

from __future__ import annotations

import json
import os
import sys

_cov = None
_report = None
_no_data = None


def _setup(data_file: str) -> None:
    """One Coverage per process, as the `coverage` command builds it, the report errors ignored
    (`-i`): a file whose source can't be found or parsed is skipped, not fatal."""
    global _cov, _report, _no_data
    import coverage

    try:
        from coverage.report_core import get_analysis_to_report
    except ImportError:  # coverage.py < 7.5
        from coverage.report import get_analysis_to_report
    try:
        from coverage.exceptions import NoDataError
    except ImportError:  # coverage.py < 6.2
        from coverage.misc import NoDataError
    _report, _no_data = get_analysis_to_report, NoDataError
    _cov = coverage.Coverage(data_file=data_file, check_preimported=True, messages=False)
    _cov.load()
    _cov.config.from_args(ignore_errors=True)
    _cov.get_data().set_query_contexts(_cov.config.report_contexts)


def _reportable(files: list[str]):
    """(file reporter, the file name its data is under) for those of `files` the report includes, as
    `coverage json -i` picks them, or None when its include/omit settings leave none of them. A file is reported when
    coverage.py can read and parse its source; for Python that is: its source is found and compiles
    (coverage.py's analysis compiles it too, then works out its statements and branches, which
    is most of a report's time and none of what's read here). Other files (a file tracer's: Cython,
    templates) are analysed as the report does."""
    try:
        from coverage.files import GlobMatcher, prep_patterns
        from coverage.python import PythonFileReporter
        fr_morfs, mapper = _cov._get_file_reporters(files), _cov._file_mapper
    except (ImportError, AttributeError):  # internals moved: the report's own way, all of it
        return [(fr, analysis.filename) for fr, analysis in _report(_cov, files)]
    config = _cov.config
    if config.report_include:
        match = GlobMatcher(prep_patterns(config.report_include), "report_include")
        fr_morfs = [(fr, m) for fr, m in fr_morfs if match.match(fr.filename)]
    if config.report_omit:
        match = GlobMatcher(prep_patterns(config.report_omit), "report_omit")
        fr_morfs = [(fr, m) for fr, m in fr_morfs if not match.match(fr.filename)]
    if not fr_morfs:
        return None
    out = []
    for fr, morf in sorted(fr_morfs):
        try:
            if isinstance(fr, PythonFileReporter):
                compile(fr.source(), fr.filename, "exec", dont_inherit=True)
            else:
                _cov._analyze(morf, file_reporter=fr)
        except Exception:  # noqa: BLE001 -- `-i`: no source, not parseable -- skipped, not fatal
            continue
        out.append((fr, mapper(fr.filename)))
    return out


def _read(files: list[str]):
    """[(path, [(lines, contexts)])] for those of `files` the report includes, or None when its
    include/omit settings leave none of them."""
    data = _cov.get_data()
    try:
        reportable = _reportable(files)
    except _no_data:
        return None
    if reportable is None:
        return None
    out = []
    for fr, filename in reportable:
        by_ctx: dict[str, list[int]] = {}
        for line, ctxs in data.contexts_by_lineno(filename).items():
            for c in ctxs:
                by_ctx.setdefault(c, []).append(line)
        groups: dict[tuple, list[str]] = {}
        for c, lines in by_ctx.items():
            groups.setdefault(tuple(sorted(lines)), []).append(c)
        out.append((fr.relative_filename(), [(list(k), sorted(v)) for k, v in groups.items()]))
    return out


def main(argv: list[str]) -> int:
    data_file, dest, jobs = argv[0], argv[1], int(argv[2]) if len(argv) > 2 else 0
    try:
        _setup(data_file)
        if _cov.config.paths:
            # [paths] remapping: the report remaps file names (chained groups too) in steps the data
            # file alone doesn't hold -- let `coverage json` do it rather than report a stale name
            print("auryn: [paths] remapping is configured; using coverage json", file=sys.stderr)
            return 3
        files = sorted(_cov.get_data().measured_files())
        jobs = min(jobs or os.cpu_count() or 1, len(files))
        if jobs > 1 and len(files) >= 20:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor

            # one file at a time, the biggest first: a few large modules hold most of the lines
            files.sort(key=lambda f: -len(_cov.get_data().lines(f) or ()))
            with ProcessPoolExecutor(jobs, mp_context=multiprocessing.get_context("spawn"),
                                     initializer=_setup, initargs=(data_file,)) as pool:
                parts = list(pool.map(_read, [[f] for f in files]))
        else:
            parts = [_read(files)]
    except (ImportError, AttributeError, TypeError) as e:  # an API this coverage.py doesn't have
        print(f"auryn: can't read coverage data this way: {e!r}", file=sys.stderr)
        return 3
    if all(p is None for p in parts):
        print("No data to report.", file=sys.stderr)
        return 2
    names: dict[str, int] = {}
    report: dict[str, list] = {}  # as `coverage json`: a later file of the same name replaces it
    for path, groups in sorted((x for p in parts if p for x in p), key=lambda x: x[0]):
        report[path] = [[lines, [names.setdefault(c, len(names)) for c in ctxs]] for lines, ctxs in groups]
    with open(dest, "w") as fh:
        # `filtered`: [report] contexts narrowed the contexts read, so a file with none may have run
        json.dump({"auryn_contexts": 1, "contexts": list(names), "files": list(report.items()),
                   "filtered": bool(_cov.config.report_contexts)}, fh,
                  separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
