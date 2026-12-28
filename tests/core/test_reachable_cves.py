"""Reachability stage: keep only the CVEs whose package is reached from an entrypoint. Hermetic
(a fake GraphWriter returns canned entrypoint + CALLS rows)."""

from __future__ import annotations

import auryn.core.osv as osv_mod
import auryn.core.sbom as sbom_mod
from auryn.core.reachable_cves import reachable_cves, reachable_externs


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
    return osv_mod.Vuln(sbom_mod.Dependency(eco, name, "1.0", "m"), f"OSV-{name}", f"CVE-{name}", "", sev, None, list(symbols))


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


def test_unsupported_ecosystem_is_unknown_not_unreachable():
    # Maven has no extern-scheme mapping yet. We did not look, so we must not claim "not reachable":
    # a team could file that as "not affected".
    r = reachable_cves(_WRITER, [_vuln("Maven", "org.apache:commons-lang3")])[0]
    assert not r.reachable
    assert r.status == "unknown"
    assert "Maven" in r.unknown_reason


def test_a_graph_with_no_entrypoint_makes_every_verdict_unknown():
    # A library (or a framework whose handlers we don't detect) has no entrypoint, so there is nothing to
    # trace from. Even a package the code calls must not read as "unreachable".
    no_entries = _FakeWriter(entries=[], calls=[("lib/f", "extern://python/requests::get")])
    rv = reachable_cves(no_entries, [_vuln("PyPI", "requests"), _vuln("PyPI", "leftpad")])
    assert {r.status for r in rv} == {"unknown"}
    assert all("entrypoint" in r.unknown_reason for r in rv)


def test_status_splits_reachable_unknown_and_unreachable_and_sorts_unknown_above_noise():
    rv = reachable_cves(_WRITER, [
        _vuln("PyPI", "leftpad", sev="CRITICAL"),   # genuinely unreachable
        _vuln("NuGet", "Newtonsoft.Json", sev="LOW"),  # unknown: no mapping
        _vuln("PyPI", "requests", sev="LOW"),       # reachable
    ])
    assert [r.status for r in rv] == ["reachable", "unknown", "unreachable"]
    assert rv[2].unknown_reason is None


def test_csharp_Main_is_an_entrypoint(graph):
    # Real-graph check of the entrypoint query (the fake writer doesn't evaluate Cypher): C#'s `Main`
    # must count as an entrypoint just like `main`.
    from auryn.core.graph_client import GraphWriter
    from auryn.core.reachable_cves import reachable_externs

    graph.query(
        "CREATE (m:Method {id:'csharp://App.Program.Main', name:'Main'}), "
        "(h:Method {id:'csharp://App.Svc.Run', name:'Run'}), "
        "(x:Method {id:'extern://csharp/Newtonsoft.Json.JsonConvert.DeserializeObject', name:'DeserializeObject'}), "
        "(m)-[:CALLS]->(h), (h)-[:CALLS]->(x)")
    assert reachable_externs(GraphWriter(graph)) == {"extern://csharp/Newtonsoft.Json.JsonConvert.DeserializeObject"}


def test_cli_text_report_with_nothing_reachable_does_not_crash(monkeypatch, tmp_path):
    # Regression: the "nothing reachable" branch referenced an undefined name and crashed with a
    # NameError. Also checks that unknown verdicts are surfaced, not counted as filtered noise.
    from click.testing import CliRunner

    import auryn.cli as cli_mod

    deps = [sbom_mod.Dependency("PyPI", "leftpad", "1.0", "m"), sbom_mod.Dependency("Maven", "org.x:y", "1.0", "m")]
    vulns = [_vuln("PyPI", "leftpad"), _vuln("Maven", "org.x:y")]

    class _Client:
        def list_graphs(self):
            return ["g"]

        def select_graph(self, name):
            return _WRITER  # GraphWriter(g).ro_query delegates to g; the fake already speaks ro_query

    monkeypatch.setattr(sbom_mod, "read_sbom", lambda root, errors=None: deps)
    monkeypatch.setattr(osv_mod, "query_vulns", lambda d, errors=None: vulns)
    monkeypatch.setattr(cli_mod, "connect_client", lambda *a, **k: _Client())
    monkeypatch.setattr(cli_mod, "_resolve_connection", lambda *a, **k: None)
    monkeypatch.setattr(cli_mod, "GraphWriter", lambda g: g)
    monkeypatch.setattr(cli_mod, "_fast_depth_projects", lambda g: [])

    res = CliRunner().invoke(cli_mod.cli, ["reachable-cves", str(tmp_path), "--graph-name", "g", "--all"])
    assert res.exit_code == 0, res.output
    assert "0 reachable" in res.output and "1 unknown" in res.output and "1 filtered as unreachable" in res.output
    assert "[unknown] org.x:y" in res.output and "[not reachable] leftpad" in res.output


def test_only_a_project_callable_named_main_is_an_entrypoint(graph):
    # A class named `Main` and an extern placeholder for a library's `Main` are not where this program
    # starts: counting them would trace from nowhere and report "unreachable" instead of "unknown".
    from auryn.core.graph_client import GraphWriter
    from auryn.core.reachable_cves import _entrypoints

    graph.query(
        "CREATE (:Class {id:'python://lib.Main', name:'Main'}), "
        "(:Method {id:'extern://csharp/Vendor.Program.Main', name:'Main'}), "
        "(:Function {id:'go://app.main', name:'main'}), "
        "(:Module {id:'python://app/main', name:'main'}), "          # main.py: top-level calls live here
        "(:Module {id:'rust://app/crate/main', name:'main'}), "      # a Rust module named main is not an entry
        "(:Function {id:'python://lib.Main', name:'Main'}), "        # only C# spells the entry `Main`
        "(:Method {id:'csharp://App/App.Program.Main', name:'Main'})")
    assert _entrypoints(GraphWriter(graph)) == {"go://app.main", "python://app/main", "csharp://App/App.Program.Main"}


def _run_cli(monkeypatch, tmp_path, deps, vulns, *args):
    from click.testing import CliRunner

    import auryn.cli as cli_mod

    class _Client:
        def list_graphs(self):
            return ["g"]

        def select_graph(self, name):
            return _WRITER

    monkeypatch.setattr(sbom_mod, "read_sbom", lambda root, errors=None: deps)
    monkeypatch.setattr(osv_mod, "query_vulns", lambda d, errors=None: vulns)
    monkeypatch.setattr(cli_mod, "connect_client", lambda *a, **k: _Client())
    monkeypatch.setattr(cli_mod, "_resolve_connection", lambda *a, **k: None)
    monkeypatch.setattr(cli_mod, "GraphWriter", lambda g: g)
    monkeypatch.setattr(cli_mod, "_fast_depth_projects", lambda g: [])
    return CliRunner().invoke(cli_mod.cli, ["reachable-cves", str(tmp_path), "--graph-name", "g", *args])


def test_cli_json_keeps_unknown_rows_and_warns_on_stderr(monkeypatch, tmp_path):
    # A scan whose only CVE is undecided must not print a clean `[]`: the unknown row is in the default
    # JSON (possibly affected), and the warning still goes to stderr so stdout stays parseable.
    import json

    deps = [sbom_mod.Dependency("PyPI", "leftpad", "1.0", "m"), sbom_mod.Dependency("Maven", "org.x:y", "1.0", "m")]
    res = _run_cli(monkeypatch, tmp_path, deps, [_vuln("PyPI", "leftpad"), _vuln("Maven", "org.x:y")], "--json")
    assert res.exit_code == 0, res.output
    rows = json.loads(res.stdout)
    assert [(r["package"], r["status"]) for r in rows] == [("org.x:y", "unknown")]
    assert "not analysed" in res.stderr and "possibly affected" in res.stderr


def test_cli_text_lists_unknown_without_all_and_does_not_claim_nothing_reachable(monkeypatch, tmp_path):
    deps = [sbom_mod.Dependency("Maven", "org.x:y", "1.0", "m")]
    res = _run_cli(monkeypatch, tmp_path, deps, [_vuln("Maven", "org.x:y")])
    assert res.exit_code == 0, res.output
    assert "[unknown] org.x:y" in res.stdout
    assert "No CVEs were confirmed reachable; 1 could not be analysed" in res.stdout
    assert "None of the known CVEs" not in res.stdout
