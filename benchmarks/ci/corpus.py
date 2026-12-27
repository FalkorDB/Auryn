"""The benchmark corpus: small slices of real public code, pinned to exact commits.

Pinned so a number only moves when Auryn changes, never because upstream code did. Fetched (not
vendored) from GitHub's tarball endpoint; CI caches the result keyed on this file, so the network is
touched once per change to the spec. A spec change is safe for the PR gate (both sides are measured on
the PR's corpus) but breaks the continuity of the history charts, so make it on purpose.

    python benchmarks/ci/corpus.py DEST     # materialize the corpus into DEST (idempotent)
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

# (corpus dir, repo, pinned commit, path inside the repo, include globs, exclude globs). Globs match
# the path RELATIVE to that directory, so "*/*" excludes every subdirectory. `main/` is what every
# stage but `deep` ingests; `deep/` is a separate project for the deep (SCIP) pass: the languages
# whose deep analysis is a SCIP indexer, laid out so the indexers that recorded `scip/*.scip.gz`
# could build them (go.mod and a minimal Cargo.toml; Auryn infers a tsconfig for TypeScript). Sized for the CI budget:
# cold ingest under cachegrind is one single-threaded process and the critical path (~5 B instructions
# for these ~60 files on the GitHub runner).
_MUX, _MUX_SHA = "gorilla/mux", "db9d1d0073d27a0a2d9a8c1bc52aa0af4374d265"
_KY, _KY_SHA = "sindresorhus/ky", "3541888878c4d303a8bc2ad61815f4e048f55a5d"
_SEMVER, _SEMVER_SHA = "dtolnay/semver", "280ebcb6edac3aa4cdc545dbff8a26c5ac4861fe"
_PY_FILES = tuple(f"{m}.py" for m in (
    "ingest", "graph_client", "graph_queries", "compact", "ask", "linkage", "local_source",
    "source_filter", "registry", "hooks"))
SPEC: tuple[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("main/pycore", "FalkorDB/Auryn", "1a95a0abece8ecf9670a2cb8c61bd6912bcaf693",  # v0.8.16
     "packages/core/src/auryn/core", _PY_FILES, ("*/*",)),
    ("main/go", _MUX, _MUX_SHA, "", ("*.go",), ("*_test.go", "*/*")),
    ("main/ts", _KY, _KY_SHA, "source", ("index.ts", "core/*.ts", "utils/*.ts"), ()),
    ("main/rust", _SEMVER, _SEMVER_SHA, "src", ("*.rs",), ()),
    ("main/java", "google/gson", "33f760fa9e8de65ea0baebd017bb16074025f9b5",
     "gson/src/main/java/com/google/gson", ("Gson*.java", "Json*.java"), ("*/*",)),
    ("main/c", "DaveGamble/cJSON", "6d9f2443ab071f86e5d9b43025a40929ec41c46c", "", ("cJSON*.c", "cJSON*.h"), ("*/*",)),
    ("deep/go", _MUX, _MUX_SHA, "", ("*.go", "go.mod"), ("*_test.go", "*/*")),
    ("deep/rust", _SEMVER, _SEMVER_SHA, "", ("src/*.rs",), ()),
    ("deep/ts", _KY, _KY_SHA, "", ("source/index.ts", "source/core/*.ts", "source/utils/*.ts"), ()),
    # Test-impact projects (the tia_* stages): code WITH its tests, small suites that run in seconds.
    # toolz's test_package (needs toolz installed) and test_tlz (needs the tlz package) are left out.
    ("tia/py", "pytoolz/toolz", "451af60dec590a6010e2babdbf391ea8f815122f", "", ("toolz/*.py",),
     ("toolz/tests/test_package.py", "toolz/tests/test_tlz.py")),
    ("tia/go", _MUX, _MUX_SHA, "", ("*.go", "go.mod"), ("*/*",)),
    # JUnit 5 on Maven (797 tests, ~6 s): commons-cli 1.9.0, built with the minimal pom below.
    ("tia/java", "apache/commons-cli", "be78abd93d5f4ad7e82acdcc13ccc7243aae5806", "",
     ("src/main/java/*.java", "src/test/java/*.java", "src/test/resources/*"), ()),
)
# Corpus dirs whose tests are kept (everywhere else a path with a `test` directory is dropped).
_WITH_TESTS = ("tia/",)
# Written as-is (minimal manifests: semver's own Cargo.toml declares benches and a registry
# dependency that a sliced checkout can't satisfy).
EXTRA_FILES = {
    "tia/py/pytest.ini": "[pytest]\ntestpaths = toolz\n",
    # A test whose code runs in a spawned child (issue #1223): the child imports all of toolz but calls
    # only `identity`. The py-child-imports-only scenario edits `join`, which the child imports and
    # never calls: what the child ran as it imported toolz (`join`'s signature defaults) is no test's.
    "tia/py/toolz/tests/test_child_process.py": """\
import multiprocessing


def _child(q):
    from toolz import identity
    q.put(identity(1))


def test_spawned_child():
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=_child, args=(q,))
    p.start()
    assert q.get(timeout=60) == 1
    p.join()
    assert p.exitcode == 0
""",
    # A test parametrized by module (#1229), as a model zoo's tests are by model: each case runs one
    # module's function. The py-bug-by-module scenario breaks recipes' `countby`: of this test, only the
    # `recipes` case runs it -- the other cases are not selected.
    "tia/py/toolz/tests/test_by_module.py": """\
import pytest

from toolz import dicttoolz, functoolz, itertoolz, recipes


def _dicttoolz():
    return dicttoolz.valmap(lambda v: v + 1, {"a": 1}) == {"a": 2}


def _functoolz():
    return functoolz.juxt(len, sum)([1, 2]) == (2, 3)


def _itertoolz():
    return list(itertoolz.interpose(0, [1, 2])) == [1, 0, 2]


def _recipes():
    return recipes.countby(len, ["a", "bb", "cc"]) == {1: 1, 2: 2}


CASES = {"dicttoolz": _dicttoolz, "functoolz": _functoolz, "itertoolz": _itertoolz, "recipes": _recipes}


@pytest.mark.parametrize("module", sorted(CASES))
def test_module(module):
    assert CASES[module]()
""",
    # commons-cli's own pom inherits commons-parent and binds release checks to the build: this one
    # only compiles and runs the tests (Auryn adds its agents to the test JVMs itself).
    "tia/java/pom.xml": """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>bench</groupId>
  <artifactId>commons-cli</artifactId>
  <version>1</version>
  <properties>
    <maven.compiler.release>11</maven.compiler.release>
    <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
  </properties>
  <dependencies>
    <dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId><version>5.11.4</version><scope>test</scope></dependency>
    <dependency><groupId>org.mockito</groupId><artifactId>mockito-core</artifactId><version>5.14.2</version><scope>test</scope></dependency>
    <dependency><groupId>commons-io</groupId><artifactId>commons-io</artifactId><version>2.18.0</version><scope>test</scope></dependency>
  </dependencies>
  <build>
    <plugins>
      <plugin><artifactId>maven-compiler-plugin</artifactId><version>3.13.0</version></plugin>
      <plugin><artifactId>maven-surefire-plugin</artifactId><version>3.5.2</version></plugin>
    </plugins>
  </build>
</project>
""",
    "deep/rust/Cargo.toml": '[package]\nname = "semver"\nversion = "1.0.28"\nedition = "2021"\n\n[features]\n'
                            'default = ["std"]\nstd = []\nserde = []\n\n[lib]\npath = "src/lib.rs"\n',
}


# The changes the tia_select stage asks `auryn tests-for` about, each one commit on top of the
# project's corpus commit: (name, project, [(file, old, new)], why). The bugs each break known tests
# (found by running the suite at that commit -- a test that fails there and isn't selected is a
# missed test, which fails the gate outright); the harmless edits should select little or nothing
# (any growth in tests selected is gated like a slowdown). `old` must occur exactly once.
_CLI_OPTION, _CLI_HELP = (f"src/main/java/org/apache/commons/cli/{c}.java" for c in ("Option", "HelpFormatter"))
TIA_SCENARIOS: tuple[tuple[str, str, tuple[tuple[str, str, str], ...], str], ...] = (
    ("py-bug-get-in", "py", (("toolz/dicttoolz.py", "    except (KeyError, IndexError, TypeError):",
                              "    except (KeyError, IndexError):"),), "a narrowed except: 1 test fails"),
    ("py-bug-merge-with", "py", (("toolz/dicttoolz.py", "        result[k] = func(v.__self__)",
                                  "        result[k] = func(v.__self__[1:])"),), "drops a value: ~10 tests fail"),
    ("py-bug-frequencies", "py", (("toolz/itertoolz.py", "        d[item] += 1", "        d[item] += 2"),),
     "a helper another module uses: 2 tests fail, one in another file"),
    ("py-comment", "py", (("toolz/functoolz.py", "            return self._partial(*args, **kwargs)\n",
                           "            # a comment only\n            return self._partial(*args, **kwargs)\n"),),
     "no code changed (in curry.__call__, which nearly every test runs)"),
    ("py-bug-by-module", "py", (("toolz/recipes.py", "    return frequencies(map(key, seq))\n",
                                 "    return frequencies(map(key, list(seq)[1:]))\n"),),
     "a function one case of a parametrized test runs: that case is selected, not the test's other cases"),
    ("py-new-function", "py", (("toolz/utils.py", "def raises(err, lamda):",
                                "def unused_helper(x):\n    return x\n\n\ndef raises(err, lamda):"),),
     "a function nothing calls"),
    ("py-child-imports-only", "py", (("toolz/itertoolz.py", "    d = groupby(leftkey, leftseq)\n",
                                      "    d = dict(groupby(leftkey, leftseq))\n"),),
     "a function a spawned child imports and never calls: join's own tests, not the spawning test's"),
    ("go-bug-strict-slash", "go", (("mux.go", "\tr.strictSlash = value\n", "\tr.strictSlash = !value\n"),),
     "an inverted flag: 3 tests fail"),
    ("go-bug-methods", "go", (("route.go", "\t\tmethods[k] = strings.ToUpper(v)", "\t\tmethods[k] = strings.ToLower(v)"),),
     "method matching broken"),
    ("go-comment", "go", (("mux.go", "\tr.strictSlash = value\n", "\t// a comment only\n\tr.strictSlash = value\n"),),
     "no code changed"),
    ("go-new-function", "go", (("mux.go", "// Router registers routes", "func unusedHelper() int { return 1 }\n\n// Router registers routes"),),
     "a function nothing calls"),
    ("java-bug-has-arg", "java", ((_CLI_OPTION, "        return argCount > 0 || argCount == UNLIMITED_VALUES;",
                                   "        return argCount > 1 || argCount == UNLIMITED_VALUES;"),),
     "an off-by-one every parser path reads: ~176 tests fail"),
    ("java-bug-width", "java", ((_CLI_HELP, "    public static final int DEFAULT_WIDTH = 74;",
                                 "    public static final int DEFAULT_WIDTH = 80;"),),
     "a constant javac inlines into its readers: 1 test fails"),
    ("java-comment", "java", ((_CLI_OPTION, "    public boolean isRequired() {\n        return required;",
                               "    public boolean isRequired() {\n        // a comment only\n        return required;"),),
     "no code changed"),
    ("java-new-method", "java", ((_CLI_OPTION, "    public boolean isRequired() {",
                                  "    public int unusedHelper() {\n        return 1;\n    }\n\n    public boolean isRequired() {"),),
     "a method nothing calls"),
)


_TARBALLS: dict[tuple[str, str], bytes] = {}


def _download(repo: str, sha: str) -> bytes:
    if (repo, sha) in _TARBALLS:  # main/ and deep/ slice the same repos
        return _TARBALLS[(repo, sha)]
    _TARBALLS[(repo, sha)] = _fetch(repo, sha)
    return _TARBALLS[(repo, sha)]


def _fetch(repo: str, sha: str) -> bytes:
    url = f"https://codeload.github.com/{repo}/tar.gz/{sha}"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read()
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


_MARKER_TAG = "auryn-bench-corpus"


def _fingerprint() -> str:
    return f"{_MARKER_TAG} {hashlib.sha256(repr((SPEC, EXTRA_FILES, TIA_SCENARIOS)).encode()).hexdigest()[:16]}"


def materialize(dest: Path) -> Path:
    """Build the corpus into DEST (idempotent). The `.complete` marker records the spec it was built
    from: a different spec rebuilds it. DEST is only ever deleted when it holds a corpus this script
    built (a marker), never an unrelated directory; the build goes to a sibling and is renamed into
    place, so an interrupted run leaves no half-built corpus behind (and never touches a directory it didn't
    create)."""
    marker = dest / ".complete"
    if marker.exists():
        written = marker.read_text(errors="replace").strip()
        if written == _fingerprint():
            return dest
        if not written.startswith(_MARKER_TAG + " "):  # someone else's `.complete`: not ours to delete
            raise SystemExit(f"{dest} exists and isn't a benchmark corpus: refusing to overwrite it")
        shutil.rmtree(dest)  # a corpus this script built from an older spec
    elif dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"{dest} exists and isn't a benchmark corpus: refusing to overwrite it")
    dest.parent.mkdir(parents=True, exist_ok=True)
    build = Path(tempfile.mkdtemp(prefix=dest.name + ".partial-", dir=dest.parent))  # ours alone
    try:
        _fill(build)
    except BaseException:
        shutil.rmtree(build, ignore_errors=True)
        raise
    if dest.exists():
        dest.rmdir()  # empty (checked above)
    build.rename(dest)
    return dest


def _fill(build: Path) -> None:
    for name, repo, sha, sub, globs, excludes in SPEC:
        out = (build / name).resolve()
        count = 0
        with tarfile.open(fileobj=io.BytesIO(_download(repo, sha)), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                rel = member.name.split("/", 1)[1] if "/" in member.name else ""
                if sub:
                    if not rel.startswith(sub + "/"):
                        continue
                    rel = rel[len(sub) + 1:]
                if not any(fnmatch.fnmatch(rel, g) for g in globs):
                    continue
                if any(fnmatch.fnmatch(rel, g) for g in excludes) or (
                        "/test" in f"/{rel}" and not name.startswith(_WITH_TESTS)):
                    continue
                target = (out / rel).resolve()
                if not target.is_relative_to(out):  # a "../" member: never write outside the corpus
                    raise SystemExit(f"{repo}: archive member {member.name!r} escapes the corpus")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
                count += 1
        if not count:  # a wrong path or glob must not shrink the corpus silently
            raise SystemExit(f"{repo}@{sha[:8]}: no file matched {sub or '.'}/{globs}")
    for rel, text in EXTRA_FILES.items():
        (build / rel).parent.mkdir(parents=True, exist_ok=True)
        (build / rel).write_text(text)
    write_scenarios(build / "tia", TIA_SCENARIOS)
    (build / ".complete").write_text(_fingerprint() + "\n")


def write_scenarios(tia: Path, scenarios) -> None:
    """tia/scenarios.json, which the harness reads (so a test can hand it a corpus of its own)."""
    import json

    for name, project, edits, _why in scenarios:
        for rel, old, _new in edits:
            text = (tia / project / rel).read_text()
            if text.count(old) != 1:  # a pin moved or an edit is wrong: never a silently empty scenario
                raise SystemExit(f"scenario {name}: {old!r} occurs {text.count(old)} times in {project}/{rel}")
    (tia / "scenarios.json").write_text(json.dumps(
        [{"name": n, "project": p, "edits": [list(e) for e in edits], "why": w} for n, p, edits, w in scenarios],
        indent=2))


if __name__ == "__main__":
    print(materialize(Path(sys.argv[1])))
