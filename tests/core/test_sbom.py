"""SBOM reader: dependency manifests/lockfiles in a tree -> (ecosystem, package, version)."""

from __future__ import annotations

from auryn.core.sbom import Dependency, read_sbom


def _write(root, files: dict[str, str]):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _as_set(deps):
    return {(d.ecosystem, d.name, d.version) for d in deps}


def test_reads_each_ecosystem(tmp_path):
    _write(tmp_path, {
        "services/api/go.mod": (
            "module crapi/api\n\ngo 1.21\n\n"
            "require (\n"
            "\tgithub.com/dgrijalva/jwt-go v3.2.0+incompatible\n"
            "\tgithub.com/gin-gonic/gin v1.9.1\n"
            ")\n\nrequire golang.org/x/crypto v0.14.0 // indirect\n"
        ),
        "services/worker/requirements.txt": "Django==4.1.13\nrequests>=2.30.0\n# a comment\n-r other.txt\nPyYAML==6.0\n",
        "web/package.json": '{"dependencies": {"jsonwebtoken": "9.0.2", "lodash": "^4.17.0"}, "devDependencies": {"jest": "29.0.0"}}',
        "rust/Cargo.lock": (
            '[[package]]\nname = "myapp"\nversion = "0.1.0"\n\n'  # first-party (no source) -> skipped
            '[[package]]\nname = "serde"\nversion = "1.0.190"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n\n'
            '[[package]]\nname = "tokio"\nversion = "1.33.0"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        ),
    })
    got = _as_set(read_sbom(tmp_path))

    # Go: leading `v` stripped for OSV; replace/comment lines excluded
    assert ("Go", "github.com/dgrijalva/jwt-go", "3.2.0+incompatible") in got
    assert ("Go", "github.com/gin-gonic/gin", "1.9.1") in got
    assert ("Go", "golang.org/x/crypto", "0.14.0") in got
    # PyPI: pinned + ranged; `-r`/comment skipped
    assert ("PyPI", "Django", "4.1.13") in got
    assert ("PyPI", "PyYAML", "6.0") in got
    assert any(e == "PyPI" and n == "requests" for e, n, _ in got)
    # npm: runtime deps only, NOT devDependencies
    assert ("npm", "jsonwebtoken", "9.0.2") in got
    assert ("npm", "lodash", "^4.17.0") in got
    assert not any(n == "jest" for _, n, _ in got)
    # crates.io: registry deps only; the first-party crate (no `source`) is excluded
    assert ("crates.io", "serde", "1.0.190") in got
    assert ("crates.io", "tokio", "1.33.0") in got
    assert not any(n == "myapp" for _, n, _ in got)


def test_lockfile_pin_beats_loose_manifest(tmp_path):
    # a package.json range AND a package-lock.json exact pin for the same package -> the pin wins
    _write(tmp_path, {
        "package.json": '{"dependencies": {"lodash": "^4.0.0"}}',
        "package-lock.json": '{"packages": {"node_modules/lodash": {"version": "4.17.21"}}}',
    })
    deps = {d.name: d.version for d in read_sbom(tmp_path) if d.ecosystem == "npm"}
    assert deps["lodash"] == "4.17.21"  # exact pin, not ^4.0.0


def test_installed_dist_info_metadata(tmp_path):
    _write(tmp_path, {
        ".venv/lib/python3.11/site-packages/requests-2.30.0.dist-info/METADATA":
            "Metadata-Version: 2.1\nName: requests\nVersion: 2.30.0\n\nThe body is ignored.\n",
    })
    assert ("PyPI", "requests", "2.30.0") in _as_set(read_sbom(tmp_path))


def test_monorepo_keeps_distinct_pinned_versions_of_one_package(tmp_path):
    # two sub-projects install different exact versions of lodash -> BOTH are kept (each may have its own
    # CVEs); they must not collapse to whichever was read first.
    _write(tmp_path, {
        "a/package-lock.json": '{"packages": {"node_modules/lodash": {"version": "4.17.20"}}}',
        "b/package-lock.json": '{"packages": {"node_modules/lodash": {"version": "4.17.21"}}}',
    })
    versions = {d.version for d in read_sbom(tmp_path) if d.name == "lodash"}
    assert versions == {"4.17.20", "4.17.21"}


def test_ranged_requirement_keeps_its_operator(tmp_path):
    # a non-`==` requirement must read as a RANGE (operator retained), so the advisory step can tell it
    # apart from an exact pin and query OSV without a bogus exact version.
    _write(tmp_path, {"requirements.txt": "requests>=2.30.0\nflask==2.0.1\nbare-pkg\n"})
    deps = {d.name: d.version for d in read_sbom(tmp_path) if d.ecosystem == "PyPI"}
    assert deps["requests"] == ">=2.30.0"   # range, not stripped to 2.30.0
    assert deps["flask"] == "2.0.1"         # exact pin kept bare
    assert deps["bare-pkg"] is None         # no version at all


def test_reads_installed_manifests_without_choking_on_vendored_trees(tmp_path):
    # a dep's own node_modules manifest IS read (its installed name@version is the best version source),
    # but a malformed manifest is skipped, never fatal.
    _write(tmp_path, {
        "package.json": '{"dependencies": {"a": "1.0.0"}}',
        "node_modules/a/package.json": '{"name": "a", "version": "1.0.0", "dependencies": {"b": "2.0.0"}}',
        "broken/go.mod": "require (\n  not a real line\n",
    })
    deps = read_sbom(tmp_path)
    assert isinstance(deps, list) and all(isinstance(d, Dependency) for d in deps)
    assert ("npm", "a", "1.0.0") in _as_set(deps)


def test_malformed_manifest_is_recorded_in_errors_not_silently_dropped(tmp_path):
    # a malformed manifest means the SBOM is incomplete; the caller must be able to tell, so the scan
    # isn't presented as clean. Valid manifests alongside it are still read.
    _write(tmp_path, {
        "good/package.json": '{"dependencies": {"lodash": "4.17.21"}}',
        "bad/package.json": '{"dependencies": {"lodash": ',  # truncated JSON
    })
    errors: list[str] = []
    deps = read_sbom(tmp_path, errors=errors)
    assert ("npm", "lodash", "4.17.21") in _as_set(deps)   # the valid one survives
    # the broken one is reported (path separator is OS-specific, so match the parts, not the slash)
    assert errors and "bad" in errors[0] and "package.json" in errors[0]


def test_package_lock_excludes_dev_workspace_and_root(tmp_path):
    # v2/v3 lock: only installed third-party packages under node_modules/ — not the root, a workspace
    # member, a `link` symlink, or a `dev` dependency.
    _write(tmp_path, {
        "package-lock.json": (
            '{"packages": {'
            '"": {"name": "root", "version": "9.9.9"},'
            '"packages/web": {"name": "web", "version": "1.0.0"},'
            '"node_modules/lodash": {"version": "4.17.21"},'
            '"node_modules/jest": {"version": "29.0.0", "dev": true},'
            '"node_modules/web": {"link": true, "resolved": "packages/web"}'
            '}}'
        ),
    })
    got = {(d.name, d.version) for d in read_sbom(tmp_path) if d.ecosystem == "npm"}
    assert got == {("lodash", "4.17.21")}  # root, workspace member, dev dep, and symlink all excluded


def test_package_lock_v1_captures_nested_dependencies(tmp_path):
    # the legacy v1 `dependencies` tree nests transitive installs; they must not be missed.
    _write(tmp_path, {
        "package-lock.json": (
            '{"lockfileVersion": 1, "dependencies": {'
            '"express": {"version": "4.18.2", "dependencies": {'
            '"cookie": {"version": "0.5.0"}}},'
            '"jest": {"version": "29.0.0", "dev": true}'
            '}}'
        ),
    })
    got = {(d.name, d.version) for d in read_sbom(tmp_path) if d.ecosystem == "npm"}
    assert ("express", "4.18.2") in got
    assert ("cookie", "0.5.0") in got   # nested transitive, captured
    assert not any(n == "jest" for n, _ in got)  # dev dep excluded
