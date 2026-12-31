"""The `docs` stitch (ADR 0009): LINKS_TO from a document or section to the code it names, through the
real ingest endpoint (Python ingestor + Markdown producer + the enrichment). Needs FalkorDB."""

from __future__ import annotations

import pytest

from auryn.core import compact, ingest
from auryn.core.graph_client import GraphWriter
from auryn.ingestors.docs.stitch import ALL_LINKS_ENV, MAX_LINKED_CANDIDATES, PROVENANCE, stitch


@pytest.fixture(autouse=True)
def _every_kind(monkeypatch):
    """These tests cover how every kind of mention resolves, the kinds that are off by default included
    (test_by_default_only_explicit_mentions_link clears it)."""
    monkeypatch.setenv(ALL_LINKS_ENV, "all")


_BILLING = (
    '"""Billing."""\n'
    "\n"
    "class Billing:\n"
    "    def charge(self, amount):\n"
    "        return amount\n"
    "\n"
    "    def refund(self, amount):\n"
    "        return -amount\n"
    "\n"
    "\n"
    "def charge_card(amount):\n"
    "    return Billing().charge(amount)\n"
    "\n"
    "\n"
    "def run():\n"
    "    return 1\n"
)
_ORDERS = "class Orders:\n    def refund(self, order):\n        return order\n\n\ndef run():\n    return 2\n"
_GUIDE = (
    "Start with `charge_card()`.\n"
    "\n"
    "# Billing\n"
    "Use `charge_card(amount)`; it calls `Billing.charge`.\n"
    "`refund` is ambiguous, `Billing.refund` is not, and neither is `run()`.\n"
    "The module `app.billing` lives in `app/billing.py`.\n"
    "\n"
    "## Deep link\n"
    "See [charge](../app/billing.py#L5), [orders](../app/orders.py) and [the web](https://example.com/x.py).\n"
    "\n"
    "## Short\n"
    "`run` `None` `Bil` `pip install auryn` `charge`\n"
)
_FILES = {
    "app/__init__.py": "",
    "app/billing.py": _BILLING,
    "app/orders.py": _ORDERS,
    "docs/guide.md": _GUIDE,
}


def _write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _ingest(graph, root, files=None, project="demo"):
    if files:
        _write(root, files)
    return ingest.ingest_directory(GraphWriter(graph), str(root), project_name=project, deep="off")


def _mentions(graph, source_name):
    """The real code a document or section links to (placeholders excluded)."""
    rows = graph.query(
        "MATCH (d {name: $n})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t) WHERE NOT t:CodeRef "
        "RETURN coalesce(t.qualified_name, t.dotted_path), r.via, r.resolution, r.text",
        {"n": source_name},
    ).result_set
    return sorted(tuple(r) for r in rows)


def _placeholders(graph, source_name):
    """The placeholders a document or section links to: (name, reason, span)."""
    rows = graph.query(
        "MATCH (d {name: $n})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t:CodeRef) RETURN t.name, t.reason, r.text",
        {"n": source_name},
    ).result_set
    return sorted(tuple(r) for r in rows)


def _held_back(graph):
    """How many names the stitch left unlinked, by why, for the ones it writes no node for."""
    report = stitch(GraphWriter(graph))
    return {k: report[k] for k in ("kind_off", "ambiguous", "external")}


def test_end_to_end_mentions(graph, tmp_path):
    report = _ingest(graph, tmp_path, _FILES)
    assert "docs" in report.enrichments  # the hook ran on the full path

    assert _mentions(graph, "Billing") == [
        ("app.billing", "code_span", "name", "app.billing"),        # a module, by its dotted name
        ("app.billing.Billing.charge", "code_span", "name", "Billing.charge"),
        ("app.billing.Billing.refund", "code_span", "name", "Billing.refund"),
        ("app.billing.charge_card", "code_span", "name", "charge_card(amount)"),
        ("app.billing.run", "code_span", "several", "run()"),
        ("app.orders.run", "code_span", "several", "run()"),
    ]  # `app/billing.py` is the module already linked
    # `run()` names two functions (app.billing.run, app.orders.run): it links to both, marked as one of 2.
    rows = graph.query(
        "MATCH ({name: 'Billing'})-[r:LINKS_TO {provenance: 'docs-stitch', resolution: 'several'}]->(t) RETURN t.qualified_name, r.candidates"
    ).result_set
    assert sorted(map(tuple, rows)) == [("app.billing.run", 2), ("app.orders.run", 2)]
    assert _placeholders(graph, "Billing") == []


def test_by_default_only_explicit_mentions_link(graph, tmp_path, monkeypatch):
    """Paths, links, qualified names and an import in an example link; a bare name and a name several
    symbols share link to nothing and leave no node: the stitch counts them as `kind_off`."""
    monkeypatch.delenv(ALL_LINKS_ENV)
    files = {**_FILES, "docs/example.md": "# Example\n```python\nfrom app.billing import Billing\n```\n"}
    _ingest(graph, tmp_path, files)
    assert _mentions(graph, "Billing") == [
        ("app.billing", "code_span", "name", "app.billing"),
        ("app.billing.Billing.charge", "code_span", "name", "Billing.charge"),
        ("app.billing.Billing.refund", "code_span", "name", "Billing.refund"),
    ]
    assert _placeholders(graph, "Billing") == []
    assert _held_back(graph)["kind_off"] == 2  # charge_card(amount), run()
    assert _mentions(graph, "Example") == [("app.billing.Billing", "import", "name", "app.billing.Billing")]
    assert _placeholders(graph, "Example") == []
    assert _mentions(graph, "Deep link") == [
        ("app.billing.Billing.charge", "link", "line", "../app/billing.py#L5"),  # the innermost symbol at L5
        ("app.orders", "link", "path", "../app/orders.py"),
    ]


def test_a_line_range_links_the_innermost_symbol_holding_all_of_it(graph, tmp_path):
    guide = ("# Ranges\nSee [the class](../app/billing.py#L3-L8), [its methods](../app/billing.py#L4-L8) "
             "and [across](../app/billing.py#L7-L12).\n")
    _ingest(graph, tmp_path, {**_FILES, "docs/guide.md": guide})
    assert _mentions(graph, "Ranges") == [
        ("app.billing", "link", "path", "../app/billing.py#L7-L12"),  # no one symbol holds it: the file
        ("app.billing.Billing", "link", "line", "../app/billing.py#L3-L8"),  # not `charge`, which only overlaps
    ]


def test_a_line_number_no_file_has_links_the_file(graph, tmp_path):
    href = "../app/billing.py#L" + "9" * 5_000
    _ingest(graph, tmp_path, {**_FILES, "docs/guide.md": f"# Far\nSee [it]({href}) and `Billing.charge`.\n"})
    assert _mentions(graph, "Far") == [
        ("app.billing", "link", "path", href),
        ("app.billing.Billing.charge", "code_span", "name", "Billing.charge"),
    ]


def test_a_link_wins_over_its_own_code_span_text(graph, tmp_path):
    _ingest(graph, tmp_path, {**_FILES, "docs/guide.md": "# Both\nSee [`app/orders.py`](../app/orders.py).\n"})
    assert _mentions(graph, "Both") == [("app.orders", "link", "path", "../app/orders.py")]


def test_short_words_keywords_and_commands_name_nothing(graph, tmp_path):
    """`charge` names one method, but a plain lowercase word in backticks is usually a property or a
    config key in prose -- it needs a call's parentheses to count. No link, and no placeholder."""
    _ingest(graph, tmp_path, _FILES)
    assert _mentions(graph, "Short") == []
    assert _placeholders(graph, "Short") == []


def test_identifier_shaped_bare_names(graph, tmp_path):
    _ingest(graph, tmp_path, {**_FILES, "docs/guide.md": "# Types\n`Billing` holds `charge()`.\n"})
    assert _mentions(graph, "Types") == [
        ("app.billing.Billing", "code_span", "name", "Billing"),           # a capital: a type name
        ("app.billing.Billing.charge", "code_span", "name", "charge()"),   # a call: code, not a word
    ]


@pytest.mark.parametrize("links", ["all", "default"])
def test_a_bare_name_only_a_member_has_is_held_back_not_missing(graph, tmp_path, monkeypatch, links):
    """`EXECUTABLE_LANGUAGES` is a class's field: a bare member name doesn't link, but the code exists, so
    it is held back (`kind_off`, no node), not stale (`not_found`). A name nothing has stays missing."""
    if links == "default":
        monkeypatch.delenv(ALL_LINKS_ENV)
    config = "class Extractor:\n    EXECUTABLE_LANGUAGES = {'python'}\n"
    guide = "# Fields\nAdd it to `EXECUTABLE_LANGUAGES`, not `RUNNABLE_LANGUAGES`.\n"
    _ingest(graph, tmp_path, {**_FILES, "app/extractor.py": config, "docs/guide.md": guide})
    assert _mentions(graph, "Fields") == []
    assert _placeholders(graph, "Fields") == [("RUNNABLE_LANGUAGES", "not_found", "RUNNABLE_LANGUAGES")]
    assert _held_back(graph)["kind_off"] == 1


def test_preamble_mentions_start_at_the_file(graph, tmp_path):
    _ingest(graph, tmp_path, _FILES)
    rows = graph.query(
        "MATCH (f:Document {path: 'docs/guide.md'})-[:LINKS_TO {provenance: 'docs-stitch'}]->(t) RETURN t.qualified_name"
    ).result_set
    assert rows == [["app.billing.charge_card"]]


def test_path_span_resolves_by_suffix(graph, tmp_path):
    _ingest(graph, tmp_path, {**_FILES, "docs/guide.md": "# Paths\nSee `billing.py` and `app/orders.py`.\n"})
    assert _mentions(graph, "Paths") == [
        ("app.billing", "code_span", "path", "billing.py"),
        ("app.orders", "code_span", "path", "app/orders.py"),
    ]


def test_mentions_stay_inside_the_project(graph, tmp_path):
    """Two repos in one graph: a document of `demo` never links to `other`'s code."""
    other = tmp_path / "other"
    _write(other, {"lib/only.py": "def only_in_other():\n    return 1\n"})
    _ingest(graph, other, project="other")
    _ingest(graph, tmp_path / "demo", {
        "app/__init__.py": "", "app/billing.py": _BILLING,
        "README.md": "# Readme\nCalls `only_in_other()` and `charge_card()`.\n",
    })
    assert _mentions(graph, "Readme") == [("app.billing.charge_card", "code_span", "name", "charge_card()")]
    assert _placeholders(graph, "Readme") == [("only_in_other", "not_found", "only_in_other()")]


def test_a_nested_projects_code_is_not_the_projects_own(graph, tmp_path):
    """A project nested under another's name is its own: `Acme.Core.Tests` continues `Acme.Core` at a `.`,
    as a C++ global function's id continues its project, yet a document of `Acme.Core` never links to it."""
    _write(tmp_path / "tests", {"helpers.py": "def only_in_tests():\n    return 1\n"})
    _ingest(graph, tmp_path / "tests", project="Acme.Core.Tests")
    _ingest(graph, tmp_path / "core", {
        "app/__init__.py": "", "app/billing.py": _BILLING,
        "README.md": "# Readme\nCalls `only_in_tests()` and `charge_card()`.\n",
    }, project="Acme.Core")
    assert _mentions(graph, "Readme") == [("app.billing.charge_card", "code_span", "name", "charge_card()")]
    assert _placeholders(graph, "Readme") == [("only_in_tests", "not_found", "only_in_tests()")]


def test_a_macro_is_a_symbol_a_name_can_mean(graph, tmp_path):
    """A C macro is named like any other symbol."""
    _ingest(graph, tmp_path, {
        "src/limits.c": "#define MAX_RETRIES 3\n\nint retries(void) { return MAX_RETRIES; }\n",
        "README.md": "# Limits\nAt most `MAX_RETRIES` tries.\n",
    })
    assert _targets(graph, "Limits") == [("Macro", "MAX_RETRIES", "code_span", "name")]


class _FailingGraph:
    """A graph whose every read fails with `message`."""

    def __init__(self, message: str) -> None:
        self.message = message

    def ro_query(self, *_args, **_kwargs):
        raise RuntimeError(self.message)


def test_an_empty_graph_has_nothing_to_stitch_and_any_other_failure_is_raised(graph):
    assert stitch(GraphWriter(graph)) is None
    assert stitch(_FailingGraph("Invalid graph operation on empty key")) is None
    # Any other failure is raised for the ingest to report: a silent None would leave stale links.
    with pytest.raises(RuntimeError, match="timed out"):
        stitch(_FailingGraph("Query timed out"))


def test_a_graph_with_no_documents_reads_no_edges(graph, tmp_path):
    """Code alone: the stitch reads the documents (none) and the placeholders, nothing else -- no schema and no
    edge read, which on a graph that never had the layer's edge index scans every node."""
    _ingest(graph, tmp_path, {"app/__init__.py": "", "app/billing.py": _BILLING})
    reads: list[str] = []
    writer = GraphWriter(graph)
    read = writer.ro_query
    writer.ro_query = lambda q, *a, **k: (reads.append(q), read(q, *a, **k))[1]
    assert stitch(writer) is None
    assert reads and not [q for q in reads if "LINKS_TO" in q or "db." in q]


def test_the_last_document_going_removes_its_placeholders(graph, tmp_path):
    _ingest(graph, tmp_path, {"app/__init__.py": "", "README.md": "# Readme\nCall `settle_invoice()`.\n"})
    assert graph.query("MATCH (p:CodeRef) RETURN count(p)").result_set == [[1]]
    (tmp_path / "README.md").unlink()
    _ingest(graph, tmp_path)
    assert graph.query("MATCH (p:CodeRef) RETURN count(p)").result_set == [[0]]
    assert graph.query("MATCH ()-[r:LINKS_TO]->() RETURN count(r)").result_set == [[0]]


def test_a_rename_drops_the_edge(graph, tmp_path):
    _ingest(graph, tmp_path, _FILES)
    _write(tmp_path, {"app/billing.py": _BILLING.replace("def charge_card", "def charge_cc")})
    _ingest(graph, tmp_path)
    names = [r[0] for r in _mentions(graph, "Billing")]
    assert "app.billing.charge_card" not in names
    assert "app.billing.charge_cc" not in names  # the document still says charge_card
    # ... so `charge_card` is now a stale mention: a placeholder nothing defines.
    assert ("charge_card", "not_found", "charge_card(amount)") in _placeholders(graph, "Billing")


def test_a_later_ingest_resolves_a_placeholder(graph, tmp_path):
    """Docs first, code later: the name waits as a placeholder, then folds into the symbol once it exists."""
    _ingest(graph, tmp_path, {"app/__init__.py": "", "README.md": "# Readme\nCall `settle_invoice()`.\n"})
    assert _placeholders(graph, "Readme") == [("settle_invoice", "not_found", "settle_invoice()")]

    _write(tmp_path, {"app/invoices.py": "def settle_invoice():\n    return 1\n"})
    _ingest(graph, tmp_path)
    assert _mentions(graph, "Readme") == [("app.invoices.settle_invoice", "code_span", "name", "settle_invoice()")]
    assert graph.query("MATCH (p:CodeRef) RETURN count(p)").result_set == [[0]]


def test_one_placeholder_per_name(graph, tmp_path):
    """Every section of a project that names the same unknown name points at one placeholder."""
    _ingest(graph, tmp_path, {
        "app/__init__.py": "",
        "README.md": "# One\nSee `MissingThing`.\n\n# Two\nAgain `MissingThing`.\n",
    })
    rows = graph.query("MATCH (s)-[:LINKS_TO {provenance: 'docs-stitch'}]->(p:CodeRef) RETURN p.id, count(s)").result_set
    assert rows == [["extern://doc/demo/MissingThing", 2]]


def test_get_context_lists_the_sections_that_mention_a_symbol(graph, tmp_path):
    from auryn.core import graph_queries as gq

    _ingest(graph, tmp_path, _FILES)
    (fid,) = graph.query("MATCH (f:Function {name: 'charge_card'}) RETURN f.id").result_set[0]
    ctx = gq.neighbors(graph, fid)
    mentioned_by = sorted(e["from"] for e in ctx["edges"] if e["type"] == "LINKS_TO")
    assert mentioned_by == ["docs://demo/doc/docs/guide.md", "docs://demo/doc/docs/guide.md#billing"]


def test_a_global_cpp_function_is_in_the_project(graph, tmp_path):
    """A C++ global function's id continues the project at a `.` (`cpp://demo.func.add_numbers(...)`),
    not a `/`, and still belongs to the document's project."""
    _ingest(graph, tmp_path, {
        "src/math.cpp": "int add_numbers(int a, int b) { return a + b; }\n",
        "README.md": "# Math\nCall `add_numbers()`.\n",
    })
    rows = graph.query("MATCH (:Section {name: 'Math'})-[:LINKS_TO {provenance: 'docs-stitch'}]->(f) RETURN f.id").result_set
    assert len(rows) == 1 and rows[0][0].startswith("cpp://demo.func.add_numbers")


def test_case_must_match_unless_the_name_is_stored_upper_case(graph, tmp_path):
    """`MERGE` in prose is the Cypher keyword, not a lower-case `merge` function; only a name stored in
    upper case (how PL/SQL folds identifiers) matches a document written in another case."""
    _ingest(graph, tmp_path, {**_FILES, "app/graph.py": "def merge_rows():\n    pass\n\n\ndef merge():\n    pass\n",
                              "docs/guide.md": "# Case\n`MERGE` and `Merge_Rows` and `merge_rows`.\n"})
    assert _mentions(graph, "Case") == [("app.graph.merge_rows", "code_span", "name", "merge_rows")]


_LEDGER = (
    "import functools\n"
    "from contextvars import ContextVar\n"
    "\n"
    "\n"
    "class Ledger:\n"
    "    def __init__(self, owner):\n"
    "        self.owner = owner\n"
    "\n"
    "    def post(self, amount):\n"
    "        return functools.partial(print, amount)\n"
    "\n"
    "\n"
    "class WebSocketSession:\n"
    "    def accept_frame(self):\n"
    "        return ContextVar('x')\n"
)
_LEDGER_DOC = (
    "# Ledger\n"
    "Create one with `Ledger(owner)`; `Ledger.owner` is who owns it.\n"
    "Then call `ledger.post(10)` and `web_socket_session.accept_frame()`.\n"
    "`__init__` is everywhere; `Ledger.__init__` is one method.\n"
    "It wraps `functools.partial` and keeps a `ContextVar`.\n"
    "\n"
    "## Example\n"
    "```python\n"
    "from app.ledger import Ledger\n"
    "from app import WebSocketSession\n"
    "```\n"
)


def _targets(graph, source_name):
    """The target label, target name, via and resolution of every real code link of a document or section."""
    rows = graph.query(
        "MATCH (d {name: $n})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t) WHERE NOT t:CodeRef "
        "RETURN [l IN labels(t) WHERE NOT l IN ['Entity', 'Embeddable']][0], t.name, r.via, r.resolution",
        {"n": source_name},
    ).result_set
    return sorted(tuple(r) for r in rows)


def test_fields_variables_dunders_and_libraries(graph, tmp_path):
    _ingest(graph, tmp_path, {"app/__init__.py": "", "app/ledger.py": _LEDGER, "docs/ledger.md": _LEDGER_DOC})
    assert _targets(graph, "Ledger") == [
        ("Class", "Ledger", "code_span", "name"),                     # `Ledger(owner)`
        ("Field", "owner", "code_span", "name"),                      # a member: `Ledger.owner`
        ("Method", "__init__", "code_span", "name"),                  # a qualified dunder is one method
        ("Method", "accept_frame", "code_span", "variable"),          # `web_socket_session.` -> WebSocketSession
        ("Method", "post", "code_span", "variable"),                  # `ledger.` -> Ledger
    ]
    # A bare `__init__` names nothing; library names (`ContextVar`, `functools.partial`) are `external`,
    # not missing: counted, no node.
    assert _placeholders(graph, "Ledger") == []
    assert _held_back(graph)["external"] == 2


def test_imports_in_code_blocks_link(graph, tmp_path):
    _ingest(graph, tmp_path, {"app/__init__.py": "", "app/ledger.py": _LEDGER, "docs/ledger.md": _LEDGER_DOC})
    assert _targets(graph, "Example") == [
        ("Class", "Ledger", "import", "name"),               # the module path matches
        ("Class", "WebSocketSession", "import", "import"),  # `from app import ...`: a re-export, by its name
    ]


def test_a_js_import_names_only_the_symbol_of_the_module_it_imports_from(graph, tmp_path):
    """`import { Widget } from './missing'` names nothing, though `ui/unrelated.ts` defines a `Widget`: the
    module the example imports from is the one that decides. A relative import of a module that exists
    links the `Widget` it defines."""
    _ingest(graph, tmp_path, {
        "ui/unrelated.ts": "export class Widget {\n  draw(): void {}\n}\n",
        "docs/missing.md": "# Missing\n```ts\nimport { Widget } from './missing';\n```\n",
        "docs/present.md": "# Present\n```ts\nimport { Widget } from '../ui/unrelated';\n```\n",
    })
    assert _linked_ids(graph, "Missing") == []
    assert _targets(graph, "Present") == [("Class", "Widget", "import", "import")]


def test_a_js_import_picks_its_module_when_another_file_exports_the_same_name(graph, tmp_path):
    """`a.ts` and `b.ts` both export `runTask`: `import { runTask } from "./a"` links the one in `a.ts`, not
    both and not neither -- the module the example names breaks the tie."""
    _ingest(graph, tmp_path, {
        "src/a.ts": "export function runTask(): number {\n  return 1;\n}\n",
        "src/b.ts": "export function runTask(): number {\n  return 2;\n}\n",
        "src/guide.md": "# Guide\n```ts\nimport { runTask } from './a';\n```\n",
    })
    rows = graph.query(
        "MATCH (:Section {name: 'Guide'})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t) WHERE NOT t:CodeRef RETURN t.id, r.resolution"
    ).result_set
    assert rows == [["ts://demo/module/src/a.ts.func.runTask()", "import"]]


def test_a_js_import_names_no_python_file_and_no_unexported_symbol(graph, tmp_path):
    """`from './other.py'` is no JavaScript module, and a declaration the TypeScript file does not export is
    no named export: both stay unresolved, while the exported class of the same file still links."""
    _ingest(graph, tmp_path, {
        "pkg/other.py": "class Gadget:\n    pass\n",
        "ui/hidden.ts": "class Hidden {\n  draw(): void {}\n}\n\nexport class Shown {}\n",
        "docs/py.md": "# Py\n```ts\nimport { Gadget } from '../pkg/other.py';\n```\n",
        "docs/hidden.md": "# Hidden\n```ts\nimport { Hidden } from '../ui/hidden';\n```\n",
        "docs/shown.md": "# Shown\n```ts\nimport { Shown } from '../ui/hidden';\n```\n",
    })
    assert _targets(graph, "Py") == []
    assert _targets(graph, "Hidden") == []
    assert _targets(graph, "Shown") == [("Class", "Shown", "import", "import")]


def test_a_js_import_finds_its_name_as_typescript_resolves_the_module(graph, tmp_path):
    """`./a.js` is `a.ts`, the file it is built from; `./m` may be `m.mts`; and a folder is its `index.ts`, the
    repo's root (`..`) too. With `both.js` next to `both.ts`, the import means the file it writes. `./ui` is
    `ui.ts` and `./ui/` the folder beside it. A `.d.ts` and its JavaScript are one module."""
    imports = {
        "Built": ("runIt", "../src/a.js"), "Folder": ("start", "../src"), "Esm": ("inEsm", "../src/m"),
        "EsmBuilt": ("inEsm", "../src/m.mjs"), "CommonBuilt": ("inCommon", "../src/c.cjs"),
        "Both": ("twice", "../src/both.js"), "Root": ("atRoot", ".."), "RootIndex": ("atRoot", "../index"),
        "File": ("shape", "../src/ui"), "Slash": ("shape", "../src/ui/"),
        "Typed": ("typed", "../src/typed"), "TypedBuilt": ("Options", "../src/typed.js"),
    }
    _ingest(graph, tmp_path, {
        "src/a.ts": "export function runIt(): number {\n  return 1;\n}\n",
        "src/m.mts": "export function inEsm(): number {\n  return 1;\n}\n",
        "src/c.cts": "export function inCommon(): number {\n  return 1;\n}\n",
        "src/index.ts": "export function start(): number {\n  return 1;\n}\n",
        "src/both.ts": "export function twice(): number {\n  return 1;\n}\n",
        "src/both.js": "export function twice() {\n  return 1;\n}\n",
        "index.ts": "export function atRoot(): number {\n  return 1;\n}\n",
        "src/ui.ts": "export function shape(): number {\n  return 1;\n}\n",
        "src/ui/index.ts": "export function shape(): number {\n  return 2;\n}\n",
        "src/typed.js": "export function typed() {\n  return 1;\n}\n",
        "src/typed.d.ts": "export interface Options {\n  deep: boolean;\n}\nexport declare function typed(): number;\n",
        "README.md": "# Readme\n```ts\nimport { atRoot } from '.';\n```\n",
        **{f"docs/{doc}.md": f"# {doc}\n```ts\nimport {{ {name} }} from '{module}';\n```\n"
           for doc, (name, module) in imports.items()},
    })
    assert {doc: _linked_ids(graph, doc) for doc in imports} == {
        "Built": ["ts://demo/module/src/a.ts.func.runIt()"],
        "Folder": ["ts://demo/module/src/index.ts.func.start()"],
        "Esm": ["ts://demo/module/src/m.mts.func.inEsm()"],
        "EsmBuilt": ["ts://demo/module/src/m.mts.func.inEsm()"],
        "CommonBuilt": ["ts://demo/module/src/c.cts.func.inCommon()"],
        "Both": ["ts://demo/module/src/both.js.func.twice()"],
        "Root": ["ts://demo/module/index.ts.func.atRoot()"],
        "RootIndex": ["ts://demo/module/index.ts.func.atRoot()"],
        "File": ["ts://demo/module/src/ui.ts.func.shape()"],
        "Slash": ["ts://demo/module/src/ui/index.ts.func.shape()"],
        "Typed": ["ts://demo/module/src/typed.js.func.typed()"],
        "TypedBuilt": ["ts://demo/module/src/typed.d.ts.iface.Options"],
    }
    assert _linked_ids(graph, "Readme") == ["ts://demo/module/index.ts.func.atRoot()"]


def _linked_ids(graph, source_name):
    """The ids of all a document or section links to, placeholders included."""
    return [nid for nid, in graph.query(
        "MATCH (d {name: $n})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t) RETURN t.id ORDER BY t.id",
        {"n": source_name}).result_set]


@pytest.mark.parametrize("module, name", [
    ("export const LIMIT = 5;\n", "LIMIT"),  # a constant is no node
    ("import { other } from './mid';\nexport * from './mid';\n", "runIt"),
    ("export { runIt as hidden } from './a';\n", "hidden"),  # not the `hidden` of `a.ts`
    ("export { runIt } from './a';\n", "hidden"),
    ("import { debounce } from 'lodash';\nexport { debounce };\n", "debounce"),
    ("function Button() {\n  return 1;\n}\nexport { Button };\n", "Button"),
    ("function go() {\n  return 1;\n}\nexport { go as start };\n", "start"),
    ("export namespace NS {\n  export function deep() {\n    return 1;\n  }\n}\nexport { deep } from './a';\n", "deep"),
])
def test_a_js_name_the_graph_cant_tell_about_is_held_back(graph, tmp_path, module, name):
    """The graph keeps no list of what a module exports: a name its module doesn't define and export in one
    statement, at its top level, links to nothing and is no sign of a stale doc. Nor is it the name of the next
    file the import could be (`src/index/index.ts`)."""
    _ingest(graph, tmp_path, {
        "src/a.ts": "export function runIt() {\n  return 1;\n}\nexport function hidden() {\n  return 2;\n}\n"
                    "export function other() {\n  return 3;\n}\n",
        "src/mid.ts": "export * from './a';\n",
        "src/index.ts": module,
        "src/index/index.ts": f"export function {name}() {{\n  return 4;\n}}\n",
        "docs/known.md": f"# Known\n```ts\nimport {{ {name} }} from '../src/index';\n```\n",
    })
    assert _linked_ids(graph, "Known") == []
    assert _held_back(graph)["kind_off"] == 1


def test_a_js_import_of_a_file_the_graph_doesnt_have_is_held_back(graph, tmp_path):
    """An alias (`@/`, `~/`) has no base to resolve it, and the graph has no node for a `.vue` or `.json` file or
    for one the ingest skips (`dist/`), so it can't tell them from a file that isn't there: none is marked."""
    modules = ["@/components/button", "~/components/button", "../src/Comp.vue", "../src/data.json",
               "../dist/gen.js", "../src/gone", "../../outside"]
    _ingest(graph, tmp_path, {
        "src/components/button.tsx": "export function Button() {\n  return null;\n}\n",
        "src/Comp.vue": "<script>\nexport function Button() {}\n</script>\n",
        "src/data.json": '{"Button": 1}\n',
        "dist/gen.js": "export function Button() {\n  return 1;\n}\n",
        **{f"docs/d{i}.md": f"# D{i}\n```ts\nimport {{ Button }} from '{module}';\n```\n"
           for i, module in enumerate(modules)},
    })
    assert {m: _linked_ids(graph, f"D{i}") for i, m in enumerate(modules)} == {m: [] for m in modules}
    assert graph.query("MATCH (p:CodeRef) RETURN count(p)").result_set == [[0]]
    assert _held_back(graph)["kind_off"] == len(modules)


def test_a_js_import_of_one_project_is_not_anothers(graph, tmp_path):
    """`library/x` in the project `app` and `x` in the project `app/library` are two names, though a project's
    name and a path both hold a `/`."""
    code = "export function runIt(): number {\n  return 1;\n}\n"
    example = "# {}\n```ts\nimport {{ runIt }} from './{}';\n```\n"
    _ingest(graph, tmp_path / "one", {"a.ts": code, "one.md": example.format("One", "library/x")}, project="app")
    _ingest(graph, tmp_path / "two", {"x.ts": code, "two.md": example.format("Two", "x")}, project="app/library")
    stitch(GraphWriter(graph))  # reads the documents of both
    assert _linked_ids(graph, "One") == []
    assert _linked_ids(graph, "Two") == ["ts://app/library/module/x.ts.func.runIt()"]


def test_a_python_modules_constant_is_not_marked(graph, tmp_path):
    """The Python ingestor makes no node of `MAX_N = 3`, so a doc naming it by its module is no sign of a stale
    doc, in a code span or an import. A constant of a module or a class that doesn't exist is, and so is a
    function the module lacks."""
    _ingest(graph, tmp_path, {
        "app/__init__.py": "__version__ = '1'\n",
        "app/core.py": "MAX_N = 3\n\n\nclass Config:\n    DEPTH = 1\n",
        "docs/known.md": "# Known\n`app.core.MAX_N`, `core.MAX_N` and `app.__version__`.\n"
                         "```python\nfrom app.core import MAX_N\n```\n",
        "docs/gone.md": "# Gone\n`app.gone.MAX_N`, `Config.WIDTH` and `app.core.settle`.\n",
    })
    assert _linked_ids(graph, "Known") == []
    assert _held_back(graph)["kind_off"] == 4
    assert [name for name, _reason, _text in _placeholders(graph, "Gone")] == [
        "Config.WIDTH", "app.core.settle", "app.gone.MAX_N"]


def test_a_document_is_found_by_its_path(graph, tmp_path):
    """`docs/setup.md` names the document, as `docs/setup.md#setup` names its section: a file name alone is
    often shared."""
    from auryn.core.graph_queries import find_symbol, name_search

    _ingest(graph, tmp_path, {"docs/setup.md": "# Setup\n", "api/setup.md": "# Setup\n"})
    doc = "docs://demo/doc/docs/setup.md"
    assert [n.properties["id"] for n in find_symbol(graph, "docs/setup.md")] == [doc]
    assert [n.properties["id"] for n in find_symbol(graph, "docs/setup.md#setup")] == [f"{doc}#setup"]
    assert doc in [n.properties["id"] for n, _key in name_search(graph, "docs/setup.md")]


def test_a_line_link_into_a_file_names_only_a_symbol_defined_there(graph, tmp_path):
    """`types.go` L5 is a comment, but `Post`, a method of `Ledger` defined in `ops.go`, spans lines 3-5 by
    its own numbers: the link is the file, not a method of another file."""
    _ingest(graph, tmp_path, {
        "shop/types.go": "package shop\n\n// Ledger keeps the books.\ntype Ledger struct{}\n// Notes follow.\n",
        "shop/ops.go": "package shop\n\nfunc (l *Ledger) Post() int {\n\treturn 1\n}\n",
        "docs/guide.md": "# Types\nSee [the notes](../shop/types.go#L5).\n",
    })
    rows = graph.query(
        "MATCH ({name: 'Types'})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t) WHERE NOT t:CodeRef "
        "RETURN t.id, [l IN labels(t) WHERE NOT l IN ['Entity', 'Embeddable']][0], r.via, r.resolution"
    ).result_set
    assert [(tid.rsplit("/", 1)[-1], label, via, how) for tid, label, via, how in rows] == [
        ("types.go", "File", "link", "path")]


def test_a_line_link_names_the_macro_constant_or_field_on_that_line(graph, tmp_path):
    """The line of a macro, a constant or a field links to that one. The line after a macro doesn't, a line that
    declares two fields links to their type, and so does a type written on one line."""
    files = {
        "src/limits.c": "#define MAX_RETRIES 3\n/* seconds */\n#define WAIT(n) \\\n    ((n) * 2)\n/* end */\n",
        "src/node.hpp": "#define MAX_DEPTH 8\n// a tree\nstruct Node {\n  int left;\n  int right;\n};\n",
        "shop/limits.go": ("package shop\n\nconst MaxTries = 3\n\ntype Ledger struct {\n\tTotal int\n"
                           "\tLow, High int\n}\n\ntype Point struct{ X int }\n"),
    }
    cases = {
        "src/limits.c#L1": ("Macro", "MAX_RETRIES", "link", "line"),
        "src/limits.c#L2": ("File", "limits.c", "link", "path"),
        "src/limits.c#L3-L4": ("Macro", "WAIT", "link", "line"),
        "src/limits.c#L4": ("Macro", "WAIT", "link", "line"),
        "src/limits.c#L5": ("File", "limits.c", "link", "path"),
        "src/node.hpp#L1": ("Macro", "MAX_DEPTH", "link", "line"),
        "src/node.hpp#L2": ("File", "node.hpp", "link", "path"),
        "src/node.hpp#L4": ("Field", "left", "link", "line"),
        "src/node.hpp#L4-L5": ("Struct", "Node", "link", "line"),
        "shop/limits.go#L3": ("Const", "MaxTries", "link", "line"),
        "shop/limits.go#L6": ("Field", "Total", "link", "line"),
        "shop/limits.go#L7": ("Struct", "Ledger", "link", "line"),
        "shop/limits.go#L10": ("Struct", "Point", "link", "line"),
    }
    readme = "".join(f"# Case {i}\nSee [here]({href}).\n\n" for i, href in enumerate(cases))
    _ingest(graph, tmp_path, {**files, "README.md": readme})
    assert {href: _targets(graph, f"Case {i}") for i, href in enumerate(cases)} == {
        href: [target] for href, target in cases.items()}


def test_a_line_link_never_names_a_constant_of_the_class_in_another_file(graph, tmp_path):
    """`LIMIT` is on line 2 of `more.rb`, where the class of `base.rb` goes on. Its node names no file, only the
    class does (`base.rb`): line 2 of `base.rb` is the class's."""
    _ingest(graph, tmp_path, {
        "lib/base.rb": "class Shelf\n  # notes\nend\n",
        "lib/more.rb": "class Shelf\n  LIMIT = 3\nend\n",
        "README.md": "# Notes\nSee [the notes](lib/base.rb#L2).\n",
    })
    assert _targets(graph, "Notes") == [("Class", "Shelf", "link", "line")]


def test_an_import_never_links_a_same_named_symbol_outside_its_module(graph, tmp_path):
    """`from typing import get_origin` is the standard library's, though the project has a `typing` module
    and a `get_origin` of its own; `from app.reports import Ledger` names no `Ledger` under `app.reports`.
    `from app import WebSocketSession` still links: the class is under `app`."""
    example = ("# Imports\n```python\nfrom typing import get_origin\nfrom app.reports import Ledger\n"
               "from app import WebSocketSession\n```\n")
    _ingest(graph, tmp_path, {"app/__init__.py": "", "app/ledger.py": _LEDGER, "app/typing.py": "ALIAS = int\n",
                              "app/generics.py": "def get_origin(tp):\n    return tp\n",
                              "docs/example.md": example})
    assert _targets(graph, "Imports") == [("Class", "WebSocketSession", "import", "import")]


def test_an_import_from_the_repos_namesake_package_stays_in_that_package(graph, tmp_path):
    """The project node carries the repo's name: in a repo named `app`, `from app import Handler` is not the
    `Handler` of its `app_core` package, though the project node named `app` sits above both."""
    example = "# Imports\n```python\nfrom app import Handler\n```\n"
    _ingest(graph, tmp_path, {"app/__init__.py": "", "app_core/__init__.py": "",
                              "app_core/handlers.py": "class Handler:\n    pass\n",
                              "docs/example.md": example}, project="app")
    assert _targets(graph, "Imports") == []


def test_a_rerun_writes_nothing_and_a_change_writes_only_it(graph, tmp_path):
    _ingest(graph, tmp_path, _FILES)
    report = stitch(GraphWriter(graph))
    writes = ("edges_written", "edges_removed", "placeholders_written", "placeholders_removed")
    assert [report[k] for k in writes] == [0, 0, 0, 0]

    # One of the two `run` definitions goes (its edge with it): the other is now the only one, so its
    # edge is rewritten from "one of 2" to an exact link -- one write, nothing else.
    graph.query("MATCH (f:Function {name: 'run'}) WHERE f.id CONTAINS 'orders' DETACH DELETE f")
    report = stitch(GraphWriter(graph))
    assert [report[k] for k in writes] == [1, 0, 0, 0]
    assert ("app.billing.run", "code_span", "name", "run()") in _mentions(graph, "Billing")


def test_a_name_too_many_symbols_share_links_to_nothing(graph, tmp_path):
    n = MAX_LINKED_CANDIDATES + 1
    code = "".join(f"class C{i}:\n    def handle_it(self):\n        return {i}\n\n\n" for i in range(n))
    _ingest(graph, tmp_path, {"app/__init__.py": "", "app/many.py": code, "README.md": "# Readme\nCall `handle_it()`.\n"})
    assert _mentions(graph, "Readme") == []
    assert _placeholders(graph, "Readme") == []
    assert _held_back(graph)["ambiguous"] == 1


def test_the_stitch_reads_its_edges_back_through_an_index(graph, tmp_path):
    """Every sync the stitch reads back the LINKS_TO edges it wrote. An index on their `provenance` makes
    that read a seek, not a scan of every node."""
    _ingest(graph, tmp_path, _FILES)
    assert graph.query("MATCH ()-[r:LINKS_TO {provenance: 'docs-stitch'}]->() RETURN count(r)").result_set[0][0] > 0
    plan = str(graph.explain("MATCH (d)-[r:LINKS_TO]->(t) WHERE r.provenance = $p RETURN d.id, t.id",
                             {"p": PROVENANCE}))
    assert "Edge By Index Scan" in plan


def test_the_documents_a_change_reaches_are_found_through_an_index(graph, tmp_path):
    """A commit looks up the documents naming the changed code by each one's hidden list of names: a seek on
    that list's index, not a read of every document."""
    from auryn.core.incremental_scoped import RESOLUTION_REFS

    _ingest(graph, tmp_path, _FILES)
    for label in ("Document", "Section"):
        plan = str(graph.explain(f"UNWIND $keys AS k MATCH (d:{label}) WHERE k IN d.{RESOLUTION_REFS} "
                                 "AND d.id STARTS WITH $p RETURN d.id", {"keys": ["n:run"], "p": "docs://demo/doc/"}))
        assert "Node By Index Scan" in plan, plan


@pytest.mark.parametrize("project", ["demo", "Shop"])
def test_docs_link_to_csharp_code_indexed_under_a_solution(graph, tmp_path, project):
    """`--solution-name Shop` gives the C# code `csharp://Shop/demo/...` ids: it is still project demo's. A
    project named as its solution (`csharp://Shop/Shop/...`) is that project, not one nested under it."""
    _write(tmp_path, {
        "src/Acme.csproj": '<Project Sdk="Microsoft.NET.Sdk"></Project>\n',
        "src/Ledger.cs": "namespace Acme\n{\n    public class Ledger\n    {\n"
                         "        public int PostEntry(int amount) { return amount; }\n    }\n}\n",
        "docs/guide.md": "# Ledger\nCall `Ledger.PostEntry` to post.\n",
    })
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name=project, solution_name="Shop", deep="off")
    assert graph.query("MATCH (m:Method {name: 'PostEntry'}) RETURN m.id").result_set[0][0].startswith(
        f"csharp://Shop/{project}/")
    assert _targets(graph, "Ledger") == [("Method", "PostEntry", "code_span", "name")]


def test_locate_shows_the_symbol_a_document_names_not_its_placeholder(graph, tmp_path, monkeypatch):
    """A doc naming a function that is gone (`charge_card_v2()`) keeps a placeholder: locate lists the
    code only, and the placeholder when asked for by its label."""
    from auryn.core.graph_queries import locate_nodes

    monkeypatch.delenv(ALL_LINKS_ENV, raising=False)
    _ingest(graph, tmp_path, {"pkg/billing.py": "def charge_card():\n    return 1\n",
                              "docs/guide.md": "# Pay\nRun `charge_card_v2()`.\n"})
    assert graph.query("MATCH (p:CodeRef {name: 'charge_card_v2'}) RETURN count(p)").result_set[0][0] == 1
    assert [n["id"] for n in locate_nodes(graph, None, "charge_card")[0]] == [
        "python://demo/module/pkg.billing.func.charge_card()"]
    assert [n["id"] for n in locate_nodes(graph, "CodeRef", "charge_card")[0]] == ["extern://doc/demo/charge_card_v2"]
    # The text answer (locate's default format) lists the same: no placeholder as an "external" name.
    assert "charge_card_v2" not in compact.locate(graph, "charge_card")
    # the id to pass on, once
    assert compact.locate(graph, "charge_card", "CodeRef").count("extern://doc/demo/charge_card_v2") == 1


def test_a_file_name_or_an_abbreviation_that_names_nothing_gets_no_placeholder(graph, tmp_path):
    """`package.json` and `i.e` are not missing code; `Ledger.missing` is, and keeps its placeholder. A file
    name that is a symbol's name still links (`Ledger.py`, a member `py` of `Ledger`)."""
    _ingest(graph, tmp_path, {
        "pkg/ledger.py": "class Ledger:\n    py = 1\n",
        "docs/guide.md": "# Setup\nEdit `package.json`, `config.yaml` and `utils.py`, i.e. `i.e`. "
                         "Call `Ledger.missing()` or `Ledger.py`.\n",
    })
    names = [r[0] for r in graph.query("MATCH (p:CodeRef) RETURN p.name ORDER BY p.name").result_set]
    assert names == ["Ledger.missing"]
    assert _targets(graph, "Setup") == [("Field", "py", "code_span", "name")]


def test_a_heading_named_like_a_class_leaves_the_class_one_match(graph, tmp_path):
    """A section is named after its heading. The guide's "# Billing" must not make `Billing` two
    matches (the class and the section) for related or path_between; a name only a heading has
    still finds its section."""
    _ingest(graph, tmp_path, _FILES)
    assert graph.query("MATCH (s:Section {name: 'Billing'}) RETURN count(s)").result_set[0][0] == 1
    hit, ambiguous = compact.resolve(graph, "Billing")
    assert ambiguous is None and hit.label == "Class"
    hit, ambiguous = compact.resolve(graph, "Deep link")
    assert ambiguous is None and hit.label == "Section"


def test_a_heading_never_hides_the_code_it_names(graph, tmp_path):
    """A heading may be a symbol's qualified name ("### `Ledger.post`"), its name in another case
    ("## ledger"), or one many documents have: a lookup by that name still finds the code. `ask` takes the
    code a question names over an earlier word that is only a heading, and locate lists code first."""
    from auryn.core import ask
    from auryn.core.graph_queries import SYMBOL_LOOKUP_LIMIT, find_symbol, locate_nodes

    changes = "# Changes\n" + "\n".join(f"## settle\nRelease {i}.\n\n## settle notes {i}\n"
                                       for i in range(SYMBOL_LOOKUP_LIMIT + 10))
    _ingest(graph, tmp_path, {
        "app/__init__.py": "",
        "app/core.py": "class Ledger:\n    def post(self):\n        return 1\n\n\ndef settle():\n    return Ledger().post()\n",
        "docs/guide.md": "# Installation\nText.\n\n## ledger\nText.\n\n### `Ledger.post`\nText.\n",
        "docs/changes.md": changes,
    })
    assert graph.query("MATCH (s:Section {name: 'Ledger.post'}) RETURN count(s)").result_set == [[1]]
    for name, label in (("Ledger.post", "Method"), ("ledger", "Class"), ("settle", "Function")):
        hit, ambiguous = compact.resolve(graph, name)
        assert ambiguous is None and hit.label == label, name
    (section,) = find_symbol(graph, "installation")  # a name only a heading has
    assert section.properties["name"] == "Installation"
    assert find_symbol(graph, section.properties["id"])[0].id == section.id

    assert locate_nodes(graph, None, "settle", limit=1)[0][0]["name"] == "settle"
    assert locate_nodes(graph, None, "settl", limit=1)[0][0]["id"].startswith("python://demo/")
    assert "app/core.py" in compact.locate(graph, "settl", limit=1)

    assert ask.ask(graph, "after installation, who calls post").startswith("callers of app.core.Ledger.post")
    assert ask.ask(graph, "who calls installation or settle").startswith("callers of app.core.settle")


def test_locate_shows_the_id_of_a_heading_not_of_the_code_it_names(graph, tmp_path):
    """Passed back to a tool, `settle` is the function and `ledger` the class, so their lines need no id;
    the headings "Settle" and "ledger", printed the same way, do."""
    _ingest(graph, tmp_path, {
        "app/__init__.py": "",
        "app/core.py": "class Ledger:\n    pass\n\n\ndef settle():\n    return 1\n",
        "docs/guide.md": "# Guide\nText.\n\n## ledger\nText.\n\n## Settle\nText.\n",
    })
    for name, label in (("ledger", "Class"), ("settle", "Function")):
        lines = compact.locate(graph, name).splitlines()
        assert [line for line in lines if line.endswith(f"  {label}")], lines
        [section] = [line for line in lines if "  Section" in line]
        assert section.endswith(f"  id=docs://demo/doc/docs/guide.md#{name}")


def test_a_missing_name_is_no_symbol(graph, tmp_path):
    """A name the docs write and no code of their project defines keeps a placeholder. It answers no lookup by
    name: `ask` doesn't report "no callers" of it, and it doesn't hide another project's `shop.core.Ledger.post`."""
    from auryn.core import ask
    from auryn.core.graph_queries import find_symbol

    _ingest(graph, tmp_path / "demo", {"docs/a.md": "# Guide\nCall `Ledger.post` and `gone_helper()`.\n"})
    names = [n for n, in graph.query("MATCH (p:CodeRef) RETURN p.name ORDER BY p.name").result_set]
    assert names == ["Ledger.post", "gone_helper"]
    assert find_symbol(graph, "Ledger.post") == find_symbol(graph, "gone_helper") == []
    assert "callers" not in ask.ask(graph, "who calls gone_helper?")
    assert find_symbol(graph, "extern://doc/demo/gone_helper")[0].properties["reason"] == "not_found"

    _ingest(graph, tmp_path / "shop", {
        "shop/__init__.py": "", "shop/core.py": "class Ledger:\n    def post(self):\n        return 1\n"}, project="shop")
    hit, ambiguous = compact.resolve(graph, "Ledger.post")
    assert ambiguous is None and hit.label == "Method"


def test_a_heading_answers_when_the_question_names_it(graph, tmp_path):
    """A name several headings have is answered with the list of them, and each name in that list finds its
    section. `ask` shows the choice between two methods rather than answer about a heading, and takes a section
    written out (its id, its full name) over a plain word that is also a function (`describe`)."""
    from auryn.core import ask
    from auryn.core.graph_queries import SYMBOL_LOOKUP_LIMIT, find_symbol, locate_nodes

    _ingest(graph, tmp_path, {
        "app/__init__.py": "",
        "app/core.py": "def describe(config):\n    return 1\n\n\nclass A:\n    def post(self):\n        return 1\n\n\n"
                       "class B:\n    def post(self):\n        return 2\n",
        "a.md": "# Installation\nText.\n\n## config\nText.\n\n## configuring it\nText.\n",
        "b.md": "# Installation\nText.\n\n# installation\nText.\n",
        "c.md": "# Upgrade\nText.\n\n" * (SYMBOL_LOOKUP_LIMIT + 10),
        "d.md": "# upgrade\nText.\n",
    })
    hit, listed = compact.resolve(graph, "Installation")
    assert hit is None and "a.md#installation" in listed and "b.md#installation" in listed
    for name in ("a.md#installation", "b.md#installation"):
        hit, listed = compact.resolve(graph, name)
        assert listed is None and hit.id == f"docs://demo/doc/{name}"
    for name in ("installation", "upgrade"):  # the one written in that case, however many differ
        assert [n.properties["name"] for n in find_symbol(graph, name)] == [name]

    assert locate_nodes(graph, None, "config", limit=10)[0][0]["id"].startswith("python://demo/")
    question = "after installation, who calls post"
    assert ask.ask(graph, question) == ask.ask(graph, "who calls post") != ""
    assert "A.post" in ask.ask(graph, question) and "B.post" in ask.ask(graph, question)
    assert ".md" not in ask.ask(graph, "after installation, how does describe reach post")
    for section in ("docs://demo/doc/a.md#installation", "`a.md#installation`"):
        assert "installation" in ask.ask(graph, f"what does {section} describe").splitlines()[0].lower()


def test_a_project_named_under_another_one_keeps_its_documents(graph, tmp_path):
    """Projects `app` and `app/library` share a graph. The second one's documents link to its own code, and
    neither a full read nor a change of the first one's documents touches them."""
    code = "def settle():\n    return 1\n"
    doc = "# {}\nCall `core.settle`.\n"
    target = "MATCH (s:Section {name: $n})-[:LINKS_TO {provenance: 'docs-stitch'}]->(f:Function) RETURN f.id"
    outer, inner = [["python://app/module/core.func.settle()"]], [["python://app/library/module/core.func.settle()"]]
    _ingest(graph, tmp_path / "b", {"core.py": code, "docs/guide.md": doc.format("Inner")}, "app/library")
    _ingest(graph, tmp_path / "a", {"core.py": code, "docs/guide.md": doc.format("Outer")}, "app")
    assert (graph.query(target, {"n": "Outer"}).result_set, graph.query(target, {"n": "Inner"}).result_set) == (outer, inner)

    _ingest(graph, tmp_path / "a", {"docs/guide.md": doc.format("Renamed")}, "app")
    assert (graph.query(target, {"n": "Renamed"}).result_set, graph.query(target, {"n": "Inner"}).result_set) == (outer, inner)
