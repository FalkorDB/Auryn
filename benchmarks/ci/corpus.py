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
)
# Written as-is (minimal manifests: semver's own Cargo.toml declares benches and a registry
# dependency that a sliced checkout can't satisfy).
EXTRA_FILES = {
    "deep/rust/Cargo.toml": '[package]\nname = "semver"\nversion = "1.0.28"\nedition = "2021"\n\n[features]\n'
                            'default = ["std"]\nstd = []\nserde = []\n\n[lib]\npath = "src/lib.rs"\n',
}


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
    return f"{_MARKER_TAG} {hashlib.sha256(repr((SPEC, EXTRA_FILES)).encode()).hexdigest()[:16]}"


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
                if any(fnmatch.fnmatch(rel, g) for g in excludes) or "/test" in f"/{rel}":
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
    (build / ".complete").write_text(_fingerprint() + "\n")


if __name__ == "__main__":
    print(materialize(Path(sys.argv[1])))
