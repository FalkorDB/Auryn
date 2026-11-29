"""`ask` on the explore surface (core/explore.py): the compact map plus the verbatim, line-numbered
source of what the question names, checked against the files on disk.

Seeds a graph shaped like the Python ingestor's output (callables carry `source` + `line_start`,
their Module carries `file_path`, CALLS edges carry call `lines`, a method's stored source starts at
`def`, so its first line has no indent) and writes the same files to a
temporary repo, so the disk check sees matching lines unless a test edits them.
"""

from __future__ import annotations

import pytest

from auryn.core import explore

UTIL = '''"""util"""

import json


# helpers
def sanitize(label: str) -> str:
    cleaned = label.strip()
    return json.dumps(cleaned)
'''

SVC = '''from pkg.util import sanitize


class Store:
    """A store."""

    def save(self, x: int) -> None:
        y = x + 1
        z = y * 2
        w = z - 3
        return sanitize(str(w))


def helper() -> str:
    return sanitize("a")


def route():
    s = Store()
    return s.save(1)
'''


def _span(text: str, first: int, last: int) -> str:
    return "\n".join(text.splitlines()[first - 1:last])


@pytest.fixture()
def repo(tmp_path, graph):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "util.py").write_text(UTIL)
    (tmp_path / "pkg" / "svc.py").write_text(SVC)
    graph.query(
        """
        CREATE (m1:Module {id:'m1', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'m2', name:'svc', file_path:'pkg/svc.py'}),
               (t:Function {id:'t', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7, source:$t}),
               (c:Class {id:'c', name:'Store', qualified_name:'pkg.svc.Store', line_start:4, source:$c}),
               (a:Method {id:'a', name:'save', qualified_name:'pkg.svc.Store.save',
                          signature:'save(self, x: int) -> None', line_start:7, source:$a}),
               (b:Function {id:'b', name:'helper', qualified_name:'pkg.svc.helper',
                            signature:'helper() -> str', line_start:14, source:$b}),
               (r:Function {id:'r', name:'route', qualified_name:'pkg.svc.route',
                            signature:'route()', line_start:18, source:$r})
        CREATE (m1)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_CLASS]->(c), (c)-[:HAS_METHOD]->(a),
               (m2)-[:HAS_FUNCTION]->(b), (m2)-[:HAS_FUNCTION]->(r),
               (a)-[:CALLS {resolution:'resolved', lines:[11]}]->(t),
               (b)-[:CALLS {resolution:'resolved', lines:[15]}]->(t),
               (r)-[:CALLS {resolution:'resolved', lines:[20]}]->(a)
        """,
        {"t": _span(UTIL, 7, 9), "c": _span(SVC, 4, 11), "a": _span(SVC, 7, 11).lstrip(),
         "b": _span(SVC, 14, 15), "r": _span(SVC, 18, 20)},
    )
    return tmp_path


def test_a_symbol_comes_with_its_source_numbered_like_read(graph, repo):
    text = explore.explore(graph, "sanitize", roots=[repo])
    head, _, source = text.partition("\n\nsource -- ")
    assert head.startswith("pkg.util.sanitize(label: str) -> str  pkg/util.py:7")  # the compact map
    assert "== pkg/util.py" in source
    assert "7\tdef sanitize(label: str) -> str:\n8\t    cleaned = label.strip()\n9\t    return json.dumps(cleaned)" in source


def test_who_calls_shows_each_caller_cut_to_its_call(graph, repo):
    text = explore.explore(graph, "who calls sanitize", roots=[repo])
    source = text.split("\n\nsource -- ", 1)[1]
    # save: its first line, a gap, then the call line with two lines either side (clipped to the body)
    assert "-- Store.save  calls it at L11\n7\t    def save(self, x: int) -> None:\n…\n9\t        z = y * 2\n" in source
    assert "11\t        return sanitize(str(w))" in source
    assert "-- helper  calls it at L15\n14\tdef helper() -> str:\n15\t    return sanitize(\"a\")" in source


def test_how_does_x_work_adds_the_functions_it_calls_in_call_order(graph, repo):
    text = explore.explore(graph, "how does route work", roots=[repo])
    source = text.split("\n\nsource -- ", 1)[1]
    assert "18\tdef route():" in source
    assert "-- Store.save  called at L20, L7-11" in source and "7\t    def save(self, x: int) -> None:" in source


def test_a_file_changed_since_the_sync_gets_a_warning_not_stale_lines(graph, repo):
    (repo / "pkg" / "util.py").write_text(UTIL.replace("label.strip()", "label.strip().lower()"))
    text = explore.explore(graph, "who calls sanitize", roots=[repo])
    assert "⚠ pkg/util.py changed since the last sync" in text
    assert "cleaned = label.strip()" not in text  # the graph's old line is never handed over
    assert "15\t    return sanitize(\"a\")" in text  # unchanged files still come with source


def test_a_file_not_on_disk_is_shown_from_the_graph_and_labelled(graph, repo, tmp_path_factory):
    text = explore.explore(graph, "sanitize", roots=[tmp_path_factory.mktemp("elsewhere")])
    assert "(graph copy: file not on disk here)" in text
    assert "8\t    cleaned = label.strip()" in text


def test_the_answer_stays_inside_its_budget_and_says_what_it_cut(graph, repo):
    long_body = "def big():\n" + "\n".join(f"    x{i} = {i}" for i in range(400))
    (repo / "pkg" / "big.py").write_text(long_body + "\n")
    graph.query("CREATE (:Module {id:'mb', name:'big', file_path:'pkg/big.py'})-[:HAS_FUNCTION]->"
                "(:Function {id:'g', name:'big', qualified_name:'pkg.big.big', signature:'big()', "
                "line_start:1, source:$s})", {"s": long_body})
    text = explore.explore(graph, "big", budget=1000, roots=[repo])
    assert len(text) <= 4000
    assert "not shown" in text and "1\tdef big():" in text


def test_the_path_between_two_symbols_shows_each_step(graph, repo):
    text = explore.explore(graph, "path from route to sanitize", roots=[repo])
    source = text.split("\n\nsource -- ", 1)[1]
    assert "-- route  step 1: calls the next at L20" in source
    assert "-- Store.save  step 2: calls the next at L11" in source
    assert "-- sanitize  step 3, L7-9" in source


def test_a_class_longer_than_its_cap_is_shown_as_an_outline(graph, repo):
    body = "class Big:\n    \"\"\"Many methods.\"\"\"\n\n" + "\n".join(
        f"    def m{i}(self):\n        a = {i}\n        b = a + 1\n        return b\n" for i in range(30))
    (repo / "pkg" / "bigc.py").write_text(body)
    graph.query("CREATE (:Module {id:'mc', name:'bigc', file_path:'pkg/bigc.py'})-[:HAS_CLASS]->"
                "(:Class {id:'bc', name:'Big', qualified_name:'pkg.bigc.Big', line_start:1, source:$s})",
                {"s": body.rstrip("\n")})
    text = explore.explore(graph, "Big", budget=600, roots=[repo])  # too little room for the whole class
    assert "1\tclass Big:" in text
    assert "9\t    def m1(self):" in text  # each method's first line ...
    assert "10\t        a = 1" not in text  # ... not its body
    assert "outline of L1-" in text


def test_a_short_class_is_shown_whole(graph, repo):
    text = explore.explore(graph, "Store", roots=[repo])
    assert "-- Store  L4-11" in text and "8\t        y = x + 1" in text


def test_naming_a_file_returns_its_symbols_and_its_current_source(graph, repo):
    text = explore.explore(graph, "pkg/svc.py", roots=[repo])
    assert text.startswith("file pkg/svc.py: ")
    assert "L7  Store.save(x: int) -> None" in text
    assert "source -- pkg/svc.py, current on disk" in text and "18\tdef route():" in text


def test_a_question_about_a_symbol_in_a_file_is_about_the_symbol(graph, repo):
    text = explore.explore(graph, "who calls sanitize in pkg/util.py", roots=[repo])
    assert text.startswith("callers of pkg.util.sanitize")


def test_an_empty_graph_says_to_use_the_built_in_tools(graph):
    assert "isn't indexed" in explore.explore(graph, "sanitize")


def test_a_method_whose_stored_first_line_lost_its_indent_still_matches_disk(graph, repo):
    text = explore.explore(graph, "Store.save", roots=[repo])
    assert "⚠" not in text
    assert "7\t    def save(self, x: int) -> None:" in text  # the disk's line, indent and all


def test_a_plain_english_question_is_answered_from_the_symbols_its_words_name(graph, repo):
    text = explore.explore(graph, "how does the label get sanitized before writing", roots=[repo])
    assert text.startswith("no symbol named exactly; best matches for label, sanitiz")
    assert "7\tdef sanitize(label: str) -> str:" in text


def test_a_module_named_alone_returns_its_file(graph, repo):
    text = explore.explore(graph, "util", roots=[repo])
    assert text.startswith("file pkg/util.py: ")
    assert "9\t    return json.dumps(cleaned)" in text


def test_the_symbol_asked_about_is_shown_whole_when_it_fits(graph, repo):
    body = "def long_one():\n" + "\n".join(f"    v{i} = {i}" for i in range(120))
    (repo / "pkg" / "lng.py").write_text(body + "\n")
    graph.query("CREATE (:Module {id:'ml', name:'lng', file_path:'pkg/lng.py'})-[:HAS_FUNCTION]->"
                "(:Function {id:'lo', name:'long_one', qualified_name:'pkg.lng.long_one', signature:'long_one()', "
                "line_start:1, source:$s})", {"s": body})
    whole = explore.explore(graph, "long_one", roots=[repo])  # 121 lines, ~1.7K chars: fits
    assert "121\t    v119 = 119" in whole and "not shown" not in whole
    cut = explore.explore(graph, "long_one", budget=300, roots=[repo])  # 1.2K chars: doesn't
    assert "not shown" in cut


def test_a_body_stored_from_its_start_column_matches_disk(graph, repo):
    # The TypeScript ingestor stores `({` for `const Panel = ({` and `}` for `};`.
    (repo / "pkg" / "panel.tsx").write_text("import x from 'y';\n\nconst Panel = ({\n  a,\n}) => {\n  return a;\n};\n")
    graph.query("CREATE (:Function {id:'pn', name:'Panel', qualified_name:'pkg/panel.tsx:Panel', "
                "file_path:'pkg/panel.tsx', line_start:3, source:$s})",
                {"s": "({\n  a,\n}) => {\n  return a;\n}"})
    text = explore.explore(graph, "Panel", roots=[repo])
    assert "⚠" not in text
    assert "3\tconst Panel = ({" in text and "7\t};" in text  # the disk's whole lines


def test_a_changed_middle_line_is_still_caught(graph, repo):
    assert explore._same_line("({", "const Panel = ({", True, False)
    assert explore._same_line("}", "};", False, True)
    assert not explore._same_line("return a;", "return b;", False, False)
    assert not explore._same_line("({", "const Panel = ({ x", True, False)


def test_left_over_room_brings_cut_bodies_back_whole(graph, repo):
    body = "def wide():\n" + "\n".join(f"    w{i} = {i}" for i in range(70)) + "\n    return sanitize('w')"
    (repo / "pkg" / "wide.py").write_text(body + "\n")
    graph.query("MATCH (t {id:'t'}) CREATE (:Module {id:'mw', name:'wide', file_path:'pkg/wide.py'})-[:HAS_FUNCTION]->"
                "(w:Function {id:'w', name:'wide', qualified_name:'pkg.wide.wide', signature:'wide()', "
                "line_start:1, source:$s})-[:CALLS {resolution:'resolved', lines:[72]}]->(t)", {"s": body})
    # `wide` is named second, so it starts under the 40-line cap; the budget has room for all of it
    text = explore.explore(graph, "how do sanitize and pkg.wide.wide work", roots=[repo])
    assert "71\t    w69 = 69" in text and "not shown" not in text


def test_explore_routing_tries_code_names_first_and_skips_external_ones(graph, repo):
    from auryn.core import ask as ask_mod

    graph.query("CREATE (:Class {id:'extern://python/psycopg2::SQL', name:'SQL', qualified_name:'psycopg2.sql.SQL', "
                "resolved:false})")
    assert ask_mod.route(graph, "what does SQL do in helper").sym.qualified == "psycopg2.sql.SQL"  # as before
    plan = ask_mod.route(graph, "what does SQL do in helper", explore=True)
    assert plan.sym.qualified == "pkg.svc.helper"
    text = explore.explore(graph, "what does SQL do in helper", roots=[repo])
    assert "15\t    return sanitize(\"a\")" in text


def test_the_explore_session_rule_has_no_tool_loading_step(tmp_path, monkeypatch):
    from pathlib import Path

    from auryn.core import session_hook

    monkeypatch.setenv("AURYN_SURFACE", "explore")
    assert "ToolSearch" not in session_hook.note(Path(tmp_path / "repo"))


def test_only_code_like_names_bring_in_other_symbols(graph, repo):
    # "route" is a plain word here: it must not pull route() into an answer about Store.save
    text = explore.explore(graph, "Store.save and the default route behaviour", roots=[repo])
    assert "7\t    def save(self, x: int) -> None:" in text
    assert "-- route" not in text
    both = explore.explore(graph, "Store.save and pkg.svc.route", roots=[repo])
    assert "-- route" in both


def test_a_long_callers_list_is_complete_at_the_default_budget(graph, repo):
    lines = []
    for i in range(40):
        lines += [f"def user_{i:02d}():", f"    return sanitize('{i}')", ""]
    (repo / "pkg" / "users.py").write_text("\n".join(lines) + "\n")
    for i in range(40):
        graph.query("MATCH (m:Module {id:'m2'}), (t {id:'t'}) "
                    "CREATE (m)-[:HAS_FUNCTION]->(:Function {id:$id, name:$n, qualified_name:'pkg.svc.'+$n, "
                    "signature:$n+'()', line_start:$ls, source:$src})-[:CALLS {resolution:'resolved', lines:[$cl]}]->(t)",
                    {"id": f"u{i}", "n": f"user_{i:02d}", "ls": 3 * i + 1, "cl": 3 * i + 2,
                     "src": f"def user_{i:02d}():\n    return sanitize('{i}')"})
    text = explore.explore(graph, "who calls sanitize", roots=[repo])
    head = text.split("\n\nsource -- ", 1)[0]
    assert all(f"user_{i:02d}()" in head for i in range(40))  # every caller, in the map
    assert "more (" not in head
    assert len(text) <= explore.cx.budget_chars(explore.DEFAULT_BUDGET)
