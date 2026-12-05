"""The benchmark corpus: small slices of real public code, pinned to exact commits.

Pinned so a number only moves when Auryn changes, never because upstream code did. Fetched (not
vendored) from GitHub's tarball endpoint; CI caches the result keyed on this file, so the network is
touched once per change to the spec. Change the spec only on purpose: it resets every baseline.

    python benchmarks/ci/corpus.py DEST     # materialize the corpus into DEST (idempotent)
"""

from __future__ import annotations

import fnmatch
import io
import shutil
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

# (corpus dir, repo, pinned commit, path inside the repo, include globs, exclude globs). Globs match
# the path RELATIVE to that directory, so "*/*" excludes every subdirectory. Sized so the whole run
# stays inside the CI budget under valgrind (~1.5 s of native work): ~150 files, six languages.
_PY_FILES = tuple(f"{m}.py" for m in (
    "ingest", "graph_client", "graph_queries", "graph_sync", "incremental_scoped", "compact", "ask",
    "linkage", "local_source", "git_source", "source_filter", "registry", "plugins", "parallel",
    "project", "hooks", "impact", "lifecycle", "app_config", "progress"))
SPEC: tuple[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("pycore", "FalkorDB/Auryn", "1a95a0abece8ecf9670a2cb8c61bd6912bcaf693",  # v0.8.16
     "packages/core/src/auryn/core", _PY_FILES, ("*/*",)),
    ("go", "gorilla/mux", "db9d1d0073d27a0a2d9a8c1bc52aa0af4374d265", "", ("*.go",), ("*_test.go", "*/*")),
    ("ts", "sindresorhus/ky", "3541888878c4d303a8bc2ad61815f4e048f55a5d", "source", ("*.ts",), ()),
    ("rust", "dtolnay/semver", "280ebcb6edac3aa4cdc545dbff8a26c5ac4861fe", "src", ("*.rs",), ()),
    ("java", "google/gson", "33f760fa9e8de65ea0baebd017bb16074025f9b5",
     "gson/src/main/java/com/google/gson", ("*.java",), ("*/*",)),
    ("c", "DaveGamble/cJSON", "6d9f2443ab071f86e5d9b43025a40929ec41c46c", "", ("cJSON*.c", "cJSON*.h"), ("*/*",)),
)


def _download(repo: str, sha: str) -> bytes:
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


def materialize(dest: Path) -> Path:
    marker = dest / ".complete"
    if marker.exists():
        return dest
    if dest.exists():
        shutil.rmtree(dest)
    for name, repo, sha, sub, globs, excludes in SPEC:
        out = dest / name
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
                target = out / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
    marker.write_text("ok\n")
    return dest


if __name__ == "__main__":
    print(materialize(Path(sys.argv[1])))
