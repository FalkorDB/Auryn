"""Stage 3+4 of the reachable-CVE layer: keep only the dependency CVEs your code can actually REACH.

SCA flags every CVE in the lockfile; the graph answers the question that matters -- *do you reach it?* A
dependency is reachable when a function reachable from an ENTRYPOINT (an HTTP/gRPC handler or a `main`)
calls into that dependency's code. That call surfaces as an `extern://<lang>/<package>...` placeholder
(ADR 0004) -- the deliberate, uniform cross-language seam external calls key under -- and reachability is
judged at that package boundary. When an advisory additionally names the vulnerable SYMBOLS (OSV carries
these for Go), an exact hit on a reached placeholder RAISES confidence to symbol-level; a miss never
lowers it (our call graph can under-capture a call, and for a security report a package-level reach is
still a reach -- we never hide a reachable package behind a symbol we failed to resolve).

Scope: this reads the `extern://` placeholder layer, which is present on a normally-ingested graph. A
graph built with `--include-deps` resolves those calls to the real in-graph dependency functions instead
(the placeholder is healed away), so into-dependency symbol reachability over real nodes is a documented
follow-up, not covered here. All of this runs at report time -- nothing CVE-specific is persisted.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from auryn.core.graph_client import GraphWriter
from auryn.core.osv import Vuln
from auryn.core.sbom import Dependency

# OSV ecosystem -> the `extern://<lang>/` scheme the ingestors key external calls under. The token is the
# INGESTOR LANGUAGE, not the ecosystem short-name: npm calls land under `extern://typescript/` (the TS
# ingestor owns the whole JS/TS family), crates under `extern://rust/`. Maven/Java is intentionally
# absent: there is no Maven SBOM reader yet, and a `groupId:artifactId` coordinate doesn't map cleanly to
# a Java package prefix -- added when both land together.
_ECOSYSTEM_LANG = {"Go": "go", "PyPI": "python", "npm": "typescript", "crates.io": "rust"}

# Characters that terminate a package name inside an extern id, across languages: path `/`, dotted-module
# `.`, and symbol separators `:`/`::` (Python `pkg::sym`, Rust `crate::sym`, TS `module:sym`). Used so a
# prefix match respects the package boundary -- `foo` must not match `foobar`.
_BOUNDARY = ("/", ".", ":")


@dataclass
class ReachableVuln:
    vuln: Vuln
    reachable: bool
    via: str | None            # a reached extern id that proves it (None when unreachable)
    symbol_confirmed: bool = False  # the exact vulnerable symbol was on a reached call (higher confidence)


def reachable_cves(writer: GraphWriter, vulns: list[Vuln]) -> list[ReachableVuln]:
    """Each vuln tagged reachable / not, by matching its package (and, when confident, its affected
    symbols) against the external call targets reachable from an entrypoint. Sorted reachable-first,
    then symbol-confirmed, then by severity."""
    reached = reachable_externs(writer)
    out = [ReachableVuln(v, *_match(v, reached)) for v in vulns]
    out.sort(key=lambda r: (not r.reachable, not r.symbol_confirmed, -_sev_rank(r.vuln.severity), r.vuln.dep.name))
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


def _match(vuln: Vuln, reached: set[str]) -> tuple[bool, str | None, bool]:
    """(reachable, via, symbol_confirmed). Reachable when a reached extern falls under the package
    boundary. If the advisory names symbols and one is the exact suffix of a reached extern, the match is
    symbol-confirmed (higher confidence); a symbol miss does NOT make a reached package unreachable."""
    prefix = _extern_prefix(vuln.dep)
    if prefix is None:
        return False, None, False
    under = [e for e in reached if _under(e, prefix)]
    if not under:
        return False, None, False
    for e in under:  # does a reached call land on the exact vulnerable symbol? -> symbol-confirmed
        for path, sym in vuln.symbols:
            if _symbol_hit(e, path, sym):
                return True, e, True
    return True, under[0], False  # package-boundary: the vulnerable package is reached


def _under(extern_id: str, prefix: str) -> bool:
    """Is `extern_id` the package `prefix` itself or something under it, respecting the package boundary?
    `extern://go/foo` matches `extern://go/foo` and `extern://go/foo/bar`/`extern://go/foo.Bar`, but NOT
    `extern://go/foobar` (the char after the prefix must terminate the package name)."""
    return extern_id == prefix or (extern_id.startswith(prefix) and extern_id[len(prefix):len(prefix) + 1] in _BOUNDARY)


def _symbol_hit(extern_id: str, path: str, symbol: str) -> bool:
    """Does `extern_id` land on the exact vulnerable symbol? The FULL advisory symbol must be a complete
    trailing component (`Client.Database`, not just `Database`, so `Parser.Parse` ≠ `Other.Parse`), AND
    when the advisory names an import path that path must appear in the id -- so a same-named symbol in a
    DIFFERENT subpackage of the dependency (`.../bson.Parse` vs the advisory's `.../mongo.Parse`) isn't
    falsely symbol-confirmed."""
    if not any(extern_id.endswith(sep + symbol) for sep in _BOUNDARY):
        return False
    return (not path) or (path in extern_id)


def _extern_prefix(dep: Dependency) -> str | None:
    """The `extern://<lang>/<package>` prefix external calls into `dep` key under. Go uses the module path
    verbatim; Rust normalises the crate name to its code form (`openssl-sys` -> `openssl_sys`); Python/npm
    use the import name, which for most packages is the lowercased dist name (a known fuzzy spot --
    `PyYAML`->`yaml` etc. -- tightened later)."""
    lang = _ECOSYSTEM_LANG.get(dep.ecosystem)
    if lang is None:
        return None
    if dep.ecosystem == "Go":
        pkg = dep.name
    elif dep.ecosystem == "crates.io":
        pkg = dep.name.replace("-", "_").lower()
    else:  # PyPI, npm
        pkg = dep.name.lower()
    return f"extern://{lang}/{pkg}"


def _sev_rank(sev: str | None) -> int:
    return {"CRITICAL": 4, "HIGH": 3, "MODERATE": 2, "MEDIUM": 2, "LOW": 1}.get((sev or "").upper(), 0)
