"""Stage 3+4 of the reachable-CVE layer: keep only the dependency CVEs your code can actually REACH.

SCA flags every CVE in the lockfile; the graph answers the question that matters -- *do you reach it?* A
dependency is reachable when a function reachable from an ENTRYPOINT (an HTTP/gRPC handler or a `main`)
calls into that dependency's code. Without the dependency's source in the graph that call surfaces as an
`extern://<lang>/<package>...` placeholder (package-boundary tier); with `--include-deps` it is the real
dependency function, and an advisory's affected symbols pin it exactly (symbol-precise tier).

All of this runs at report time against an already-ingested graph -- nothing CVE-specific is persisted.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from auryn.core.graph_client import GraphWriter
from auryn.core.osv import Vuln
from auryn.core.sbom import Dependency

# OSV ecosystem -> the `extern://<lang>/` scheme the ingestors key external calls under.
_ECOSYSTEM_LANG = {"Go": "go", "PyPI": "python", "npm": "js", "crates.io": "rust", "Maven": "java"}


@dataclass
class ReachableVuln:
    vuln: Vuln
    reachable: bool
    via: str | None  # a reached extern id that proves it (None when unreachable)


def reachable_cves(writer: GraphWriter, vulns: list[Vuln]) -> list[ReachableVuln]:
    """Each vuln tagged reachable / not, by matching its package (or affected symbols) against the set of
    external call targets reachable from an entrypoint. Sorted reachable-first, then by severity."""
    reached = reachable_externs(writer)
    out = [ReachableVuln(v, *_match(v, reached)) for v in vulns]
    out.sort(key=lambda r: (not r.reachable, -_sev_rank(r.vuln.severity), r.vuln.dep.name))
    return out


def reachable_externs(writer: GraphWriter) -> set[str]:
    """Every `extern://` call target reachable from an entrypoint. Entrypoints are HTTP/gRPC handlers
    (anything with an outgoing EXPOSES_ENDPOINT / IMPLEMENTS_RPC) and `main` functions. Done as a BFS over
    the CALLS graph read once -- cheaper and more controllable than a variable-length Cypher path."""
    entries = {str(r[0]) for r in writer.ro_query(
        "MATCH (e) WHERE (e)-[:EXPOSES_ENDPOINT]->() OR (e)-[:IMPLEMENTS_RPC]->() OR e.name = 'main' "
        "RETURN DISTINCT e.id"
    ).result_set}
    adj: dict[str, list[str]] = defaultdict(list)
    for a, b in writer.ro_query("MATCH (a)-[:CALLS]->(b) RETURN a.id, b.id").result_set:
        adj[str(a)].append(str(b))
    seen, stack, reached = set(entries), list(entries), set()
    while stack:
        for nxt in adj.get(stack.pop(), ()):
            if nxt.startswith("extern://"):
                reached.add(nxt)
            elif nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return reached


def _match(vuln: Vuln, reached: set[str]) -> tuple[bool, str | None]:
    """Is `vuln`'s package reached? Symbol-precise when the advisory names affected symbols AND the dep
    code is in the graph (a reached extern ending in that symbol); otherwise package-boundary (any reached
    extern under the package prefix)."""
    prefix = _extern_prefix(vuln.dep)
    if prefix is None:
        return False, None
    under = [e for e in reached if e.startswith(prefix)]
    if not under:
        return False, None
    if vuln.symbols:
        syms = {s for _, s in vuln.symbols} | {s.rsplit(".", 1)[-1] for _, s in vuln.symbols}
        precise = next((e for e in under if e.rsplit(".", 1)[-1] in syms), None)
        if precise:
            return True, precise
        # advisory had symbols but none reached -> the vulnerable function isn't called (NOT reachable)
        return False, None
    return True, under[0]  # package-boundary: the vulnerable package is reached


def _extern_prefix(dep: Dependency) -> str | None:
    """The `extern://<lang>/<package>` prefix external calls into `dep` key under. Go/crates/Maven use the
    module path verbatim; Python/npm use the import name, which for most packages is the lowercased
    dist name (a known fuzzy spot -- `PyYAML`->`yaml` etc. -- tightened later)."""
    lang = _ECOSYSTEM_LANG.get(dep.ecosystem)
    if lang is None:
        return None
    pkg = dep.name if dep.ecosystem in ("Go", "crates.io", "Maven") else dep.name.lower()
    return f"extern://{lang}/{pkg}"


def _sev_rank(sev: str | None) -> int:
    return {"CRITICAL": 4, "HIGH": 3, "MODERATE": 2, "MEDIUM": 2, "LOW": 1}.get((sev or "").upper(), 0)
