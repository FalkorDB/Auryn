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


# handler -> uses mongo (reached); an unreachable helper -> uses a vulnerable logging lib (NOT reached).
_WRITER = _FakeWriter(
    entries=["app/handler"],
    calls=[
        ("app/handler", "app/service"),
        ("app/service", "extern://go/go.mongodb.org/mongo-driver/mongo.Client.Database"),
        ("app/service", "extern://python/requests.get"),
        ("app/orphan", "extern://npm/lodash.merge"),          # orphan: not reached from any entrypoint
        ("app/handler", "extern://python/jinja2.Template.render"),
    ],
)


def _vuln(eco, name, sev="HIGH", symbols=()):
    return Vuln(Dependency(eco, name, "1.0", "m"), f"OSV-{name}", f"CVE-{name}", "", sev, None, list(symbols))


def test_reachable_externs_bfs():
    reached = reachable_externs(_WRITER)
    assert "extern://go/go.mongodb.org/mongo-driver/mongo.Client.Database" in reached
    assert "extern://python/requests.get" in reached
    assert "extern://python/jinja2.Template.render" in reached
    assert "extern://npm/lodash.merge" not in reached  # orphan, no entrypoint path


def test_package_boundary_reachability_filters_unreached():
    vulns = [
        _vuln("Go", "go.mongodb.org/mongo-driver"),     # reached
        _vuln("PyPI", "requests", sev="CRITICAL"),       # reached
        _vuln("npm", "lodash"),                          # NOT reached (orphan)
        _vuln("PyPI", "urllib3"),                        # not even present
    ]
    rv = reachable_cves(_WRITER, vulns)
    reached = {r.vuln.dep.name for r in rv if r.reachable}
    assert reached == {"go.mongodb.org/mongo-driver", "requests"}
    # reachable + highest severity sorts first
    assert rv[0].vuln.dep.name == "requests" and rv[0].reachable
    assert all(r.via and r.via.startswith("extern://") for r in rv if r.reachable)


def test_symbol_precise_requires_the_vulnerable_symbol_to_be_reached():
    # jinja2.Template.render IS reached; an advisory naming it is reachable, one on a DIFFERENT symbol is not.
    hit = reachable_cves(_WRITER, [_vuln("PyPI", "jinja2", symbols=[("jinja2", "Template.render")])])[0]
    assert hit.reachable and hit.via.endswith("Template.render")
    miss = reachable_cves(_WRITER, [_vuln("PyPI", "jinja2", symbols=[("jinja2", "evalcontextfilter")])])[0]
    assert not miss.reachable  # the vulnerable symbol isn't among the reached calls, even though the package is
