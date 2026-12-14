"""Map an SBOM to known vulnerabilities via the public OSV database (https://osv.dev).

The second stage of the reachable-CVE layer. CVE data never enters the graph (it is cheap to fetch and
fast-moving): this is a stateless, report-time lookup. The only outbound traffic is the SBOM's PUBLIC
`package@version` list -- no code, nothing private. OSV does the version-range matching server-side, so a
returned vuln already applies to that exact version.

`query_vulns(deps)` returns one `Vuln` per (dependency, advisory) pair, carrying the CVE id, a short
summary, a CVSS score when published, and -- where the advisory provides them -- the AFFECTED SYMBOLS
(Go advisories list `imports[].symbols`; most ecosystems give package-level only). Those symbols let the
reachability stage RAISE confidence to symbol level when the exact function is reached; reachability
itself is judged at the package boundary.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from auryn.core.sbom import Dependency, _looks_ranged

_BATCH_URL = "https://api.osv.dev/v1/querybatch"
_VULN_URL = "https://api.osv.dev/v1/vulns/"
_BATCH_MAX = 1000  # OSV's per-request query cap
_TIMEOUT = 30


@dataclass
class Vuln:
    """One advisory affecting one dependency. `cve` is the CVE alias when present (else the OSV id).
    `symbols` are `(import_path, symbol)` pairs the advisory names as vulnerable -- empty when the
    advisory is package-level only (then reachability is judged at the package boundary)."""
    dep: Dependency
    osv_id: str
    cve: str
    summary: str
    severity: str | None              # qualitative level (LOW/MODERATE/HIGH/CRITICAL) when published
    cvss_vector: str | None = None    # the CVSS:3.x vector string, when published (score left to the caller)
    symbols: list[tuple[str, str]] = field(default_factory=list)  # (import path, symbol)

    @property
    def id(self) -> str:
        return self.cve or self.osv_id


def query_vulns(deps: list[Dependency], *, opener=None, errors: list[str] | None = None) -> list[Vuln]:
    """Every known vulnerability affecting `deps`, from OSV. Network failures degrade gracefully to an
    empty result for the affected batch -- but a dropped batch means the report is INCOMPLETE, not clean,
    so for a security report the caller MUST know: pass an `errors` list and it collects one message per
    failed lookup; a non-empty `errors` means "some deps weren't checked", which must never be shown as
    "0 vulnerabilities". `opener` is injectable for tests (a callable `url, data -> bytes`)."""
    fetch = opener or _http
    out: list[Vuln] = []
    seen: set[tuple] = set()  # (ecosystem, name, version, cve-or-osv-id) -- the same advisory can surface
    # under both its GHSA and CVE ids; collapse to one row per (dependency, advisory).
    for chunk in _chunks(deps, _BATCH_MAX):
        # OSV's `version` is an EXACT-version query it range-matches server-side; sending a range string
        # (`^4.17.0`, `>=2.30`) matches nothing and silently drops the dep. So pass version only for an
        # exact pin; for a range/unpinned dep omit it -> OSV returns every advisory for the package (the
        # reachability stage still filters, and over-reporting beats missing).
        queries = [{"package": {"name": d.name, "ecosystem": d.ecosystem},
                    **({"version": d.version} if _exact(d.version) else {})}
                   for d in chunk]
        try:
            resp = json.loads(fetch(_BATCH_URL, json.dumps({"queries": queries}).encode()))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            if errors is not None:  # the report is now partial -- surface it, don't pretend clean
                errors.append(f"OSV lookup failed for {len(chunk)} dependencies: {type(e).__name__}")
            continue
        for dep, result in zip(chunk, resp.get("results", [])):
            for v in (result or {}).get("vulns", []) or []:
                detail = _vuln_detail(v["id"], fetch)
                if detail is None:
                    if errors is not None:
                        errors.append(f"OSV detail fetch failed for {v['id']} ({dep.name})")
                    continue
                vuln = _to_vuln(dep, detail)
                key = (dep.ecosystem, dep.name.lower(), dep.version or "", vuln.id)
                if key not in seen:
                    seen.add(key)
                    out.append(vuln)
    return out


def _exact(version: str | None) -> bool:
    """An OSV version query is only valid for a concrete pin -- a version that exists and is not a range."""
    return bool(version) and not _looks_ranged(version)


def _vuln_detail(osv_id: str, fetch) -> dict | None:
    try:
        return json.loads(fetch(_VULN_URL + osv_id, None))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def _to_vuln(dep: Dependency, rec: dict) -> Vuln:
    cve = next((a for a in rec.get("aliases", []) if a.startswith("CVE-")), "")
    vector = next((s.get("score") for s in rec.get("severity", []) if str(s.get("score", "")).startswith("CVSS:")), None)
    return Vuln(
        dep=dep,
        osv_id=rec.get("id", ""),
        cve=cve,
        summary=(rec.get("summary") or rec.get("details") or "")[:200],
        severity=_qualitative_severity(rec),
        cvss_vector=vector,
        symbols=_affected_symbols(dep, rec),
    )


def _affected_symbols(dep: Dependency, rec: dict) -> list[tuple[str, str]]:
    """(import path, symbol) pairs the advisory marks vulnerable for THIS package. Go advisories carry
    `affected[].ecosystem_specific.imports[].{path, symbols}`; other ecosystems rarely do, so this is
    usually empty (package-level fallback). Only reads entries whose package name matches `dep`."""
    out: list[tuple[str, str]] = []
    for aff in rec.get("affected", []):
        pkg = aff.get("package", {})
        if pkg.get("name") and pkg["name"] != dep.name:
            continue
        for imp in aff.get("ecosystem_specific", {}).get("imports", []):
            path = imp.get("path", dep.name)
            for sym in imp.get("symbols", []):
                out.append((path, sym))
    return out


_SEVERITY_LEVELS = frozenset({"LOW", "MODERATE", "MEDIUM", "HIGH", "CRITICAL"})


def _qualitative_severity(rec: dict) -> str | None:
    """The advisory's qualitative level (LOW/MODERATE/HIGH/CRITICAL). GitHub-sourced OSV records carry it
    at `database_specific.severity`; absent for many others (then the CVSS vector is the only signal, and
    computing the numeric base score from it is left as a refinement)."""
    level = str(rec.get("database_specific", {}).get("severity", "")).upper()
    return level if level in _SEVERITY_LEVELS else None


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _http(url: str, data: bytes | None) -> bytes:
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        return r.read()
