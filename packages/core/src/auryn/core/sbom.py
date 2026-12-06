"""Read a repository tree's SOFTWARE BILL OF MATERIALS -- the third-party dependencies it declares,
as `(ecosystem, package, version)` -- from the dependency-manifest / lockfile text already in the tree.

This is the first half of the reachable-CVE layer (the other halves: an advisory lookup that maps a
`package@version` to known CVEs + affected symbols, and a graph reachability query that keeps only the
ones your code actually reaches). The SBOM itself carries NO vulnerability data and touches no network
-- it is a cheap, deterministic read of files like `go.mod`, `package.json`, `*.dist-info/METADATA`,
and `Cargo.lock`, so the heavy, fast-moving CVE data can live outside the graph entirely.

`ecosystem` uses the OSV identifiers (`PyPI`, `npm`, `Go`, `crates.io`) so the output feeds the OSV batch
API directly. (Maven is a valid OSV ecosystem but has no reader here yet.) Versions are best-effort: a
lockfile gives an exact pin; a loose manifest range (`^1.2.0`) is returned verbatim (operator kept, so it
reads as a range, not a pin) and the advisory step queries the package without a version. A dependency
with no resolvable version is still listed (version `None`) -- the caller decides whether to report it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

# Output / VCS / editor dirs that never hold a dependency manifest -- skipped for speed. We DO walk
# dependency dirs (node_modules, site-packages, vendor): their installed manifests (a package's own
# `package.json`/`*.dist-info/METADATA`) are the most accurate version source. We only ever READ
# manifest files, never source, so descending a vendored tree is safe.
_SKIP_DESCENT = frozenset({".git", "build", "dist", "target", "out", ".idea", ".vscode", ".tox", "__pycache__"})


@dataclass(frozen=True)
class Dependency:
    """One declared third-party dependency. `ecosystem` is an OSV identifier; `version` is None when the
    manifest pins none. `manifest` is the tree-relative file it came from (for citing the source)."""
    ecosystem: str
    name: str
    version: str | None
    manifest: str


def read_sbom(root: str | Path, *, errors: list[str] | None = None) -> list[Dependency]:
    """Every third-party dependency declared anywhere under `root`. DISTINCT exact-pinned versions of a
    package are all kept (a monorepo can install two versions of one dependency -- each may have its own
    CVEs); a ranged/unpinned record is kept only as a FALLBACK, when no exact pin for that package is seen
    anywhere. So `package-lock.json`/`Cargo.lock` pins supersede the ranges in `package.json`/`Cargo.toml`,
    but two different pins don't collapse into one.

    A manifest that can't be read or parsed is SKIPPED but RECORDED: pass an `errors` list and it collects
    one message per skipped file. A non-empty `errors` means the SBOM is incomplete, which the caller must
    not present as a clean result (same contract as osv.query_vulns)."""
    root = Path(root)
    pinned: dict[tuple[str, str, str], Dependency] = {}   # (eco, name, exact version) -> dep (all kept)
    ranged: dict[tuple[str, str], Dependency] = {}        # (eco, name) -> a ranged/unpinned fallback

    def offer(dep: Dependency, is_pinned: bool) -> None:
        if is_pinned and dep.version:
            pinned.setdefault((dep.ecosystem, dep.name.lower(), dep.version), dep)
        else:
            ranged.setdefault((dep.ecosystem, dep.name.lower()), dep)

    for path in _walk_manifests(root):
        rel = str(path.relative_to(root))
        try:
            text = path.read_text("utf-8", "replace")
        except OSError as e:
            if errors is not None:
                errors.append(f"unreadable manifest {rel}: {type(e).__name__}")
            continue
        try:  # a malformed manifest must not silently vanish -- record it, then carry on
            for dep, is_pinned in _READERS[path.name](text, rel):
                offer(dep, is_pinned)
        except Exception as e:
            if errors is not None:
                errors.append(f"unparsable manifest {rel}: {type(e).__name__}")

    have_pin = {(eco, name) for (eco, name, _) in pinned}
    deps = list(pinned.values()) + [d for (eco, name), d in ranged.items() if (eco, name) not in have_pin]
    return sorted(deps, key=lambda d: (d.ecosystem, d.name.lower(), d.version or ""))


def _walk_manifests(root: Path):
    """Yield every supported manifest/lockfile path under `root`, not descending into installed-dep dirs
    (their own manifests are read where they ARE a dep target, not re-walked as source)."""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.is_dir():
                if e.name not in _SKIP_DESCENT:
                    stack.append(e)
            elif e.name in _READERS or e.name.endswith(".dist-info") or e.suffix == ".dist-info":
                yield e
        # a *.dist-info is a DIRECTORY holding METADATA; surface its METADATA file
        for e in entries:
            if e.is_dir() and e.name.endswith(".dist-info"):
                meta = e / "METADATA"
                if meta.is_file():
                    yield meta


def _looks_ranged(version: str | None) -> bool:
    return bool(version) and bool(re.search(r"[\^~*><= ]|\.x", version or ""))


# -- per-manifest readers: (text, manifest_rel_path) -> iterator of (Dependency, is_pinned) -----------

def _read_go_mod(text: str, rel: str):
    """`require ( module vX.Y.Z )` and single-line `require module vX.Y.Z`. Versions are exact (`v` is
    dropped for OSV's Go ecosystem, which uses the module semver without the leading `v`... actually OSV
    wants the leading `v`-less semver; we keep the module path as the package name)."""
    in_block = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("require ("):
            in_block = True
            continue
        if in_block and s == ")":
            in_block = False
            continue
        m = re.match(r"(?:require\s+)?([^\s]+)\s+(v[0-9][^\s/]*)", s) if (in_block or s.startswith("require ")) else None
        if m and "=>" not in s and not s.startswith("//"):
            yield Dependency("Go", m.group(1), m.group(2).lstrip("v"), rel), True


def _read_package_json(text: str, rel: str):
    """A ROOT `package.json` lists its `dependencies` as ranges; an INSTALLED one inside `node_modules`
    names ITS OWN exact `version` -- so for the latter we take the installed pin, not the ranges it
    requires. devDependencies are excluded (not shipped). A lockfile, if present, supersedes ranges.
    Malformed JSON raises to read_sbom, which records the skipped file."""
    data = json.loads(text)
    if not isinstance(data, dict):
        return
    if "/node_modules/" in rel or rel.startswith("node_modules/"):  # an installed package: own name@version
        name, ver = data.get("name"), data.get("version")
        if isinstance(name, str) and isinstance(ver, str):
            yield Dependency("npm", name, ver, rel), True
        return
    for field in ("dependencies", "optionalDependencies", "peerDependencies"):
        deps = data.get(field)
        if isinstance(deps, dict):
            for name, spec in deps.items():
                ver = spec if isinstance(spec, str) else None
                yield Dependency("npm", str(name), ver, rel), not _looks_ranged(ver)


def _read_package_lock(text: str, rel: str):
    """`package-lock.json` v2/v3 (`packages` keyed by node_modules path) or v1 (`dependencies`): exact
    pins. Installed third-party packages only -- the root/self, workspace members (not under a
    `node_modules/`), `link` symlinks to workspace packages, and `dev` dependencies are all excluded.
    Malformed JSON raises to read_sbom, which records the skipped file."""
    data = json.loads(text)
    if not isinstance(data, dict):
        return
    pkgs = data.get("packages")
    if isinstance(pkgs, dict):
        for loc, info in pkgs.items():
            if not isinstance(info, dict) or "version" not in info:
                continue
            if "node_modules/" not in loc:   # root ("") and workspace members (e.g. "packages/app")
                continue
            if info.get("dev") or info.get("link"):  # not shipped / a symlink to a workspace package
                continue
            name = info.get("name") or loc.rsplit("node_modules/", 1)[-1]
            yield Dependency("npm", str(name), str(info["version"]), rel), True
        return
    # v1: a recursively-nested `dependencies` tree -- walk it so transitive installs aren't missed.
    yield from _walk_lock_v1(data.get("dependencies"), rel)


def _walk_lock_v1(deps, rel: str):
    if not isinstance(deps, dict):
        return
    for name, info in deps.items():
        if not isinstance(info, dict):
            continue
        if "version" in info and not info.get("dev"):
            yield Dependency("npm", str(name), str(info["version"]), rel), True
        yield from _walk_lock_v1(info.get("dependencies"), rel)  # nested installs


def _read_requirements(text: str, rel: str):
    """`requirements.txt`: `name==X`, `name>=X`, bare `name`. `-r`/`-e`/`--option` lines skipped."""
    for raw in text.splitlines():
        s = raw.split("#", 1)[0].strip()
        if not s or s.startswith("-"):
            continue
        m = re.match(r"([A-Za-z0-9._-]+)\s*(==|>=|~=|<=|!=|<|>)?\s*([^\s;,]+)?", s)
        if not m:
            continue
        name, op, ver = m.group(1), m.group(2), m.group(3)
        if op == "==" and ver:            # exact pin
            yield Dependency("PyPI", name, ver, rel), True
        elif ver:                         # ranged: keep the operator so it reads as a range, not a pin
            yield Dependency("PyPI", name, f"{op}{ver}", rel), False
        else:                             # bare name, no version
            yield Dependency("PyPI", name, None, rel), False


def _read_dist_metadata(text: str, rel: str):
    """An installed package's `*.dist-info/METADATA` (RFC-822 headers): `Name:` / `Version:` -- an exact
    installed pin, the most reliable Python source."""
    name = version = None
    for line in text.splitlines():
        if line.startswith("Name:") and name is None:
            name = line[5:].strip()
        elif line.startswith("Version:") and version is None:
            version = line[8:].strip()
        if line == "":  # headers end at the first blank line
            break
    if name:
        yield Dependency("PyPI", name, version, rel), bool(version)


def _read_cargo_lock(text: str, rel: str):
    """`Cargo.lock`: `[[package]] name/version/source` -- exact pins. Only packages with a `source`
    (a registry or git URL) are third-party; a workspace/path crate has no `source`, so it is skipped
    (it would otherwise read as a phantom crates.io dependency of itself)."""
    name = version = source = None

    def flush():
        if name and version and source:  # source present -> fetched from a registry/git -> third-party
            return Dependency("crates.io", name, version, rel)
        return None

    for line in text.splitlines():
        s = line.strip()
        if s == "[[package]]":
            dep = flush()
            if dep:
                yield dep, True
            name = version = source = None
        elif s.startswith("name = "):
            name = s.split("=", 1)[1].strip().strip('"')
        elif s.startswith("version = "):
            version = s.split("=", 1)[1].strip().strip('"')
        elif s.startswith("source = "):
            source = s.split("=", 1)[1].strip().strip('"')
    dep = flush()
    if dep:
        yield dep, True


_READERS = {
    "go.mod": _read_go_mod,
    "package.json": _read_package_json,
    "package-lock.json": _read_package_lock,
    "requirements.txt": _read_requirements,
    "METADATA": _read_dist_metadata,
    "Cargo.lock": _read_cargo_lock,
}
