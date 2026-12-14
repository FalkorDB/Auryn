"""OSV advisory client: SBOM -> known vulnerabilities. Hermetic (a fake opener, no network)."""

from __future__ import annotations

import json
import urllib.error

from auryn.core.osv import query_vulns
from auryn.core.sbom import Dependency

# Two OSV records for one dependency: the SAME advisory surfaced under its GHSA and CVE ids (must dedup),
# plus a distinct one. The GHSA record carries Go import symbols + a GitHub qualitative severity.
_DETAILS = {
    "GHSA-xxxx": {
        "id": "GHSA-xxxx", "aliases": ["CVE-2020-26160"],
        "summary": "Authorization bypass in jwt-go",
        "database_specific": {"severity": "HIGH"},
        "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N"}],
        "affected": [{"package": {"name": "github.com/dgrijalva/jwt-go", "ecosystem": "Go"},
                      "ecosystem_specific": {"imports": [{"path": "github.com/dgrijalva/jwt-go",
                                                          "symbols": ["Parser.Parse", "Parse"]}]}}],
    },
    "CVE-2020-26160": {  # same advisory, CVE-id view -> dedups against GHSA-xxxx
        "id": "CVE-2020-26160", "aliases": ["GHSA-xxxx"], "summary": "Authorization bypass in jwt-go",
        "database_specific": {"severity": "HIGH"}, "severity": [], "affected": [],
    },
    "GHSA-yyyy": {"id": "GHSA-yyyy", "aliases": ["CVE-2024-0001"], "summary": "Another issue",
                  "database_specific": {"severity": "CRITICAL"}, "affected": []},
}


def _fake_opener(batch_results):
    def opener(url, data):
        if data is not None:  # the POST querybatch
            return json.dumps({"results": batch_results}).encode()
        vid = url.rsplit("/", 1)[-1]  # GET /v1/vulns/<id>
        return json.dumps(_DETAILS[vid]).encode()
    return opener


def test_resolves_cve_severity_and_symbols_with_dedup():
    dep = Dependency("Go", "github.com/dgrijalva/jwt-go", "3.2.0", "go.mod")
    # OSV returns the same advisory twice (GHSA + CVE ids) for the one dep
    opener = _fake_opener([{"vulns": [{"id": "GHSA-xxxx"}, {"id": "CVE-2020-26160"}]}])
    vulns = query_vulns([dep], opener=opener)

    assert len(vulns) == 1  # deduped to one advisory
    v = vulns[0]
    assert v.cve == "CVE-2020-26160" and v.id == "CVE-2020-26160"
    assert v.severity == "HIGH"
    assert v.cvss_vector.startswith("CVSS:3.1/")
    assert ("github.com/dgrijalva/jwt-go", "Parse") in v.symbols
    assert v.dep is dep


def test_multiple_deps_and_clean_dep():
    deps = [Dependency("Go", "github.com/dgrijalva/jwt-go", "3.2.0", "go.mod"),
            Dependency("PyPI", "safe-pkg", "1.0", "requirements.txt")]
    opener = _fake_opener([{"vulns": [{"id": "GHSA-xxxx"}]}, {}])  # second dep: no vulns
    vulns = query_vulns(deps, opener=opener)
    assert [v.dep.name for v in vulns] == ["github.com/dgrijalva/jwt-go"]
    assert vulns[0].severity == "HIGH"


def test_network_failure_degrades_to_empty():
    def boom(url, data):
        raise urllib.error.URLError("offline")
    deps = [Dependency("npm", "left-pad", "1.0.0", "package.json")]
    assert query_vulns(deps, opener=boom) == []  # advisory report is best-effort, never load-bearing


def test_network_failure_is_reported_via_errors_not_silently_clean():
    # a dropped OSV lookup means the scan is INCOMPLETE; the caller must be able to tell that apart from
    # a genuine "no vulnerabilities" so a security report never shows a partial result as clean.
    def boom(url, data):
        raise urllib.error.URLError("offline")
    errors: list[str] = []
    assert query_vulns([Dependency("npm", "left-pad", "1.0.0", "p.json")], opener=boom, errors=errors) == []
    assert errors and "OSV lookup failed" in errors[0]


def test_ranged_version_is_omitted_from_the_osv_query():
    # OSV's `version` is an exact-version query; a range string matches nothing. An exact pin is sent with
    # a version; a ranged/unpinned dep is sent WITHOUT one (OSV returns all advisories for the package).
    sent = {}

    def opener(url, data):
        if data is not None:
            for q in json.loads(data)["queries"]:
                sent[q["package"]["name"]] = q
            return json.dumps({"results": [{} for _ in sent]}).encode()
        return json.dumps(_DETAILS[url.rsplit("/", 1)[-1]]).encode()

    deps = [
        Dependency("PyPI", "flask", "2.0.1", "requirements.txt"),       # exact pin
        Dependency("PyPI", "requests", ">=2.30.0", "requirements.txt"),  # range
        Dependency("npm", "lodash", "^4.17.0", "package.json"),          # range
        Dependency("PyPI", "bare", None, "requirements.txt"),            # no version
    ]
    query_vulns(deps, opener=opener)
    assert sent["flask"].get("version") == "2.0.1"      # exact pin -> sent
    assert "version" not in sent["requests"]            # range -> omitted
    assert "version" not in sent["lodash"]              # range -> omitted
    assert "version" not in sent["bare"]                # unpinned -> omitted
