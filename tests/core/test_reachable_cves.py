"""Reachability stage: keep only the CVEs whose package is reached from an entrypoint. Hermetic
(a fake GraphWriter returns canned entrypoint + CALLS rows)."""

from __future__ import annotations

from auryn.core.osv import Vuln
from auryn.core.reachable_cves import reachable_cves, reachable_externs
from auryn.core.sbom import Dependency


class _Rows:
    def __init__(self, rows):
        self.result_set = rows


class _FakeWriter:
    """Serves two queries: the entrypoint lookup (EXPOSES_ENDPOINT/...) and the CALLS edge dump."""
    def __init__(self, entries, calls):
        self._entries, self._calls = entries, calls

    def ro_query(self, q, *a, **k):
        if "EXPOSES_ENDPOINT" in q:
            return _Rows([[e] for e in self._entries])
        return _Rows([list(c) for c in self._calls])


# handler -> service -> several deps (all reached); a disconnected orphan -> leftpad (NOT reached). Extern
# ids use each ingestor's real scheme: Go `extern://go/<import-path>.<sym>`, Python `<mod>::<sym>`, npm
# `extern://typescript/<pkg>:<sym>`.
_WRITER = _FakeWriter(
    entries=["app/handler"],
    calls=[
        ("app/handler", "app/service"),
        ("app/service", "extern://go/go.mongodb.org/mongo-driver/mongo.Client.Database"),
        ("app/service", "extern://go/go.mongodb.org/mongo-driver/bson.Marshal"),  # same dep, other subpkg
        ("app/service", "extern://python/requests::get"),
        ("app/service", "extern://typescript/lodash:merge"),        # npm call -> exercises npm->typescript
        ("app/handler", "extern://python/jinja2::Template.render"),
        ("app/orphan",  "extern://python/leftpad::pad"),            # orphan: no path from an entrypoint
    ],
)


def _vuln(eco, name, sev="HIGH", symbols=()):
    return Vuln(Dependency(eco, name, "1.0", "m"), f"OSV-{name}", f"CVE-{name}", "", sev, None, list(symbols))


def test_reachable_externs_bfs():
    reached = reachable_externs(_WRITER)
    assert "extern://go/go.mongodb.org/mongo-driver/mongo.Client.Database" in reached
    assert "extern://python/requests::get" in reached
    assert "extern://typescript/lodash:merge" in reached
    assert "extern://python/jinja2::Template.render" in reached
    assert "extern://python/leftpad::pad" not in reached  # orphan, no entrypoint path


def test_package_boundary_reachability_filters_unreached():
    vulns = [
        _vuln("Go", "go.mongodb.org/mongo-driver"),      # reached
        _vuln("PyPI", "requests", sev="CRITICAL"),        # reached
        _vuln("npm", "lodash"),                           # reached (npm -> extern://typescript/)
        _vuln("PyPI", "leftpad"),                         # orphan, not reached
        _vuln("PyPI", "urllib3"),                         # not even present
    ]
    rv = reachable_cves(_WRITER, vulns)
    reached = {r.vuln.dep.name for r in rv if r.reachable}
    assert reached == {"go.mongodb.org/mongo-driver", "requests", "lodash"}
    # reachable + highest severity sorts first
    assert rv[0].vuln.dep.name == "requests" and rv[0].reachable
    assert all(r.via and r.via.startswith("extern://") for r in rv if r.reachable)


def test_package_boundary_respects_the_name_boundary():
    # an advisory for `request` (singular) must NOT match the reached `requests` package.
    rv = reachable_cves(_WRITER, [_vuln("PyPI", "request")])
    assert not rv[0].reachable


def test_npm_maps_to_typescript_scheme():
    # regression: npm used to map to extern://js/, so every npm dep read as unreachable.
    assert reachable_cves(_WRITER, [_vuln("npm", "lodash")])[0].reachable


def test_symbol_confirmation_raises_confidence_but_a_miss_never_hides_a_reached_package():
    # the exact vulnerable symbol IS reached -> reachable AND symbol-confirmed.
    hit = reachable_cves(_WRITER, [_vuln("PyPI", "jinja2", symbols=[("jinja2", "Template.render")])])[0]
    assert hit.reachable and hit.symbol_confirmed and hit.via.endswith("Template.render")
    # a DIFFERENT symbol isn't reached, but the package IS -> still reachable, just not symbol-confirmed
    # (a security report never hides a reached package behind a symbol the call graph didn't capture).
    miss = reachable_cves(_WRITER, [_vuln("PyPI", "jinja2", symbols=[("jinja2", "evalcontextfilter")])])[0]
    assert miss.reachable and not miss.symbol_confirmed


def test_symbol_match_is_the_full_dotted_component_not_the_last_segment():
    # advisory for `Other.Database` must not be satisfied by the reached `Client.Database` (same `.Database`).
    v = reachable_cves(_WRITER, [_vuln("Go", "go.mongodb.org/mongo-driver",
                                       symbols=[("go.mongodb.org/mongo-driver/mongo", "Other.Database")])])[0]
    assert v.reachable and not v.symbol_confirmed  # package reached, but not that exact symbol


def test_symbol_confirmation_respects_the_advisory_import_path():
    # `bson.Marshal` is reached, but an advisory for the SAME symbol name in the `mongo` subpackage must
    # not symbol-confirm against it -- the package is still reachable, just not symbol-confirmed.
    v = reachable_cves(_WRITER, [_vuln("Go", "go.mongodb.org/mongo-driver",
                                       symbols=[("go.mongodb.org/mongo-driver/mongo", "Marshal")])])[0]
    assert v.reachable and not v.symbol_confirmed
    # the advisory for the symbol in its OWN subpackage IS confirmed
    hit = reachable_cves(_WRITER, [_vuln("Go", "go.mongodb.org/mongo-driver",
                                         symbols=[("go.mongodb.org/mongo-driver/bson", "Marshal")])])[0]
    assert hit.reachable and hit.symbol_confirmed


def test_unsupported_ecosystem_is_unreachable():
    # Maven has no extern-scheme mapping (no reader yet) -> never matched.
    assert not reachable_cves(_WRITER, [_vuln("Maven", "org.apache:commons-lang3")])[0].reachable
