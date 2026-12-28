"""Stage 3+4 of the reachable-CVE layer: keep only the dependency CVEs your code can actually REACH.

SCA flags every CVE in the lockfile; the graph answers the question that matters -- *do you reach it?* A
dependency is reachable when a function reachable from an ENTRYPOINT (an HTTP/gRPC handler or a `main`)
calls into that dependency's code. That call surfaces as an `extern://<lang>/<package>...` placeholder
(ADR 0004) -- the deliberate, uniform cross-language seam external calls key under -- and reachability is
judged at that package boundary. When an advisory additionally names the vulnerable SYMBOLS (OSV carries
these for Go), an exact hit on a reached placeholder RAISES confidence to symbol-level; a miss never
lowers it (our call graph can under-capture a call, and for a security report a package-level reach is
still a reach -- we never hide a reachable package behind a symbol we failed to resolve).

Three verdicts, not two. "Not reachable" is a claim (a team may file it as "not affected"), so it is only
made when the analysis could actually have found a path. When it couldn't, the verdict is UNKNOWN, with a
reason: the package's ecosystem has no call mapping yet (e.g. Maven/NuGet), or the graph has no
entrypoint to start from (a library, or a framework whose handlers we don't detect). An unknown is never
counted as filtered noise.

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


REACHABLE, UNREACHABLE, UNKNOWN = "reachable", "unreachable", "unknown"


@dataclass
class ReachableVuln:
    vuln: Vuln
    reachable: bool
    via: str | None            # a reached extern id that proves it (None when unreachable)
    symbol_confirmed: bool = False  # the exact vulnerable symbol was on a reached call (higher confidence)
    unknown_reason: str | None = None  # set when the analysis could not decide (status == "unknown")

    @property
    def status(self) -> str:
        """`reachable`, `unreachable` (a path was looked for and none exists), or `unknown` (the analysis
        could not look -- see `unknown_reason`). Only `unreachable` may be read as "not affected"."""
        if self.reachable:
            return REACHABLE
        return UNKNOWN if self.unknown_reason else UNREACHABLE


def reachable_cves(writer: GraphWriter, vulns: list[Vuln]) -> list[ReachableVuln]:
    """Each vuln tagged reachable / unreachable / unknown, by matching its package (and, when confident,
    its affected symbols) against the external call targets reachable from an entrypoint. Sorted
    reachable-first, then unknown (undecided must not sink below the noise), then by severity."""
    entries = _entrypoints(writer)
    reached = _bfs_externs(writer, entries) if entries else set()
    out = []
    for v in vulns:
        if _extern_prefix(v.dep) is None:
            out.append(ReachableVuln(v, False, None, unknown_reason=(
                f"no call mapping for the {v.dep.ecosystem} ecosystem yet -- reachability not analysed")))
        elif not entries:
            out.append(ReachableVuln(v, False, None, unknown_reason=(
                "no entrypoint found in the graph (no HTTP/gRPC handler or main) -- nothing to trace from")))
        else:
            out.append(ReachableVuln(v, *_match(v, reached)))
    order = {REACHABLE: 0, UNKNOWN: 1, UNREACHABLE: 2}
    out.sort(key=lambda r: (order[r.status], not r.symbol_confirmed, -_sev_rank(r.vuln.severity), r.vuln.dep.name))
    return out


def _entrypoints(writer: GraphWriter) -> set[str]:
    """HTTP/gRPC handlers (anything with an outgoing EXPOSES_ENDPOINT / IMPLEMENTS_RPC) and program
    entries: a project function/method named `main` (Go/Rust/C/C++/Java/Python), C#'s `Main` (only
    C# spells it that way, so `Main` elsewhere is just a name), and an executable Python script module
    `main` (`main.py`, whose top-level calls hang off the Module; only Python runs a module as a script). A class named `main`/`Main` or an
    `extern://` placeholder for a library's entry is not where this program starts -- counting it would
    turn "unknown" into "unreachable"."""
    return {str(r[0]) for r in writer.ro_query(
        "MATCH (e) WHERE (e)-[:EXPOSES_ENDPOINT]->() OR (e)-[:IMPLEMENTS_RPC]->() "
        "OR (NOT e.id STARTS WITH 'extern://' AND ("
        "((e:Function OR e:Method) AND e.name = 'main') "
        "OR (e:Module AND e.name = 'main' AND e.id STARTS WITH 'python://') "
        "OR (e:Method AND e.name = 'Main' AND e.id STARTS WITH 'csharp://'))) "
        "RETURN DISTINCT e.id"
    ).result_set}


def reachable_externs(writer: GraphWriter) -> set[str]:
    """Every `extern://` call target reachable from an entrypoint (see `_entrypoints`)."""
    return _bfs_externs(writer, _entrypoints(writer))


def _bfs_externs(writer: GraphWriter, entries: set[str]) -> set[str]:
    """BFS over the CALLS graph read once -- cheaper and more controllable than a variable-length Cypher
    path -- collecting the `extern://` targets reached from `entries`."""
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
