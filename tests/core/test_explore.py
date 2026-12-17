"""`ask` under the explore tool profile (core/explore.py): the compact map plus the verbatim, line-numbered
source of what the question names, checked against the files on disk.

Seeds a graph shaped like the Python ingestor's output (callables carry `source` + `line_start`,
their Module carries `file_path`, CALLS edges carry call `lines`, a method's stored source starts at
`def`, so its first line has no indent) and writes the same files to a
temporary repo, so the disk check sees matching lines unless a test edits them.
"""

from __future__ import annotations

import pytest

from auryn.core import ask as ask_mod
from auryn.core import compact as cx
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


def test_a_path_two_repos_share_is_checked_against_the_copy_that_matches(graph, repo, tmp_path_factory):
    # A graph holding two repos can hold one path twice: the first root to have it may be the other repo.
    other = tmp_path_factory.mktemp("other")
    (other / "pkg").mkdir()
    (other / "pkg" / "util.py").write_text("def unrelated():\n    pass\n")
    text = explore.explore(graph, "sanitize", roots=[other, repo])
    assert "changed since the last sync" not in text
    assert "8\t    cleaned = label.strip()" in text
    (repo / "pkg" / "util.py").write_text(UTIL.replace("label.strip()", "label.strip().lower()"))
    text = explore.explore(graph, "sanitize", roots=[other, repo])
    assert "⚠ pkg/util.py changed since the last sync" in text  # no copy matches: still a warning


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


def test_a_named_file_two_repos_share_is_read_from_the_copy_the_graph_holds(graph, repo, tmp_path_factory):
    # The other repo's pkg/svc.py is not in the graph: naming the file shows this repo's copy, not the first root's.
    other = tmp_path_factory.mktemp("other")
    (other / "pkg").mkdir()
    (other / "pkg" / "svc.py").write_text("def unrelated():\n    pass\n")
    text = explore.explore(graph, "pkg/svc.py", roots=[other, repo])
    assert "def unrelated" not in text
    assert "source -- pkg/svc.py, current on disk" in text and "18\tdef route():" in text
    # The same first lines with another body: only a copy holding every symbol line for line is the graph's.
    (other / "pkg" / "svc.py").write_text(SVC.replace("w = z - 3", "w = z - 4"))
    text = explore.explore(graph, "pkg/svc.py", roots=[other, repo])
    assert "w = z - 4" not in text and "10\t        w = z - 3" in text
    # Neither copy holds the graph's symbols any more, or this repo's file is gone: none is shown as the graph's.
    (other / "pkg" / "svc.py").write_text("def unrelated():\n    pass\n")
    (repo / "pkg" / "svc.py").write_text("def rewritten():\n    pass\n")
    for _ in range(2):
        text = explore.explore(graph, "pkg/svc.py", roots=[other, repo])
        assert "current on disk" not in text and "def unrelated" not in text and "def rewritten" not in text
        assert "source: pkg/svc.py is not shown: no single copy on disk here holds its symbols" in text
        (repo / "pkg" / "svc.py").unlink(missing_ok=True)
    # One checkout: its copy is the graph's file, edited or not.
    (repo / "pkg" / "svc.py").write_text("def rewritten():\n    pass\n")
    text = explore.explore(graph, "pkg/svc.py", roots=[repo])
    assert "source -- pkg/svc.py, current on disk" in text and "1\tdef rewritten():" in text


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


def test_only_a_bodys_first_and_last_line_may_be_part_of_the_disk_line():
    assert explore._same_line("({", "const Panel = ({", True, False)
    assert explore._same_line("}", "};", False, True)
    assert explore._same_line("def f(): return 1", "def f(): return 1  # note", True, True, "pkg/f.py")
    assert not explore._same_line("return a;", "return b;", False, False)
    assert not explore._same_line("({", "const Panel = ({ x", True, False)


def test_a_one_line_definition_changed_in_place_is_stale_not_verified():
    """`return 42` is no part of `return 420`, nor `x = 1` of `ax = 1`. In Python `42 // 2` is division and
    `42,` a tuple, and in JS a `/* */` may hide code after it: each stays stale. A trailing `# note`, or a
    `;`, is still the definition."""
    py = "pkg/cost.py"
    assert not explore._same_line("def total_cost(): return 42", "def total_cost(): return 420", True, True, py)
    assert not explore._same_line("x = 1", "ax = 1", True, True, py)
    assert not explore._same_line("return 42", "return 42 // 2", True, True, py)
    assert not explore._same_line("return 42", "return 42//2", True, True, py)
    assert not explore._same_line("def total_cost(): return 42", "def total_cost(): return 42,", True, True, py)
    assert not explore._same_line("return 42", "return 42 /* note */ + 1 /* note */", True, True, "pkg/cost.js")
    assert not explore._same_line("return 42", "return 42 /* cents */", True, True, "pkg/cost.js")
    assert not explore._same_line("return 42", "return 42 // 2", True, True, "pkg/unknown.xyz")
    assert explore._same_line("def total_cost(): return 42", "def total_cost(): return 42  # cents", True, True, py)
    assert explore._same_line("x = 1", "x = 1;", True, True, py)


def test_a_python_floor_division_on_a_changed_line_is_stale_in_explore(graph, repo):
    """Indexed `def total_cost(): return 42`, then the disk line divides: the warning, not the old line."""
    (repo / "pkg" / "cost.py").write_text("def total_cost(): return 42 // 2\n")
    graph.query("CREATE (:Function {id:'tc', name:'total_cost', qualified_name:'pkg.cost.total_cost', "
                "file_path:'pkg/cost.py', line_start:1, source:$s})", {"s": "def total_cost(): return 42"})
    text = explore.explore(graph, "total_cost", roots=[repo])
    assert "⚠ pkg/cost.py changed since the last sync" in text
    assert "return 42 // 2" not in text


def test_a_trailing_comment_on_an_indexed_line_still_verifies_in_explore(graph, repo):
    (repo / "pkg" / "cost.py").write_text("def total_cost(): return 42  # cents\n")
    graph.query("CREATE (:Function {id:'tc', name:'total_cost', qualified_name:'pkg.cost.total_cost', "
                "file_path:'pkg/cost.py', line_start:1, source:$s})", {"s": "def total_cost(): return 42"})
    text = explore.explore(graph, "total_cost", roots=[repo])
    assert "⚠" not in text
    assert "def total_cost(): return 42  # cents" in text


def test_a_definition_commented_out_on_disk_is_stale_not_verified(graph, repo):
    """`def total_cost(): return 42` is indexed, then commented out: the stored line is still inside the
    disk's line, after the `# `, so it is not the definition any more."""
    assert not explore._same_line("def total_cost(): return 42", "# def total_cost(): return 42", True, True)
    assert not explore._same_line("({", "// const Panel = ({", True, False)
    (repo / "pkg" / "cost.py").write_text("# def total_cost(): return 42\n")
    graph.query("CREATE (:Function {id:'tc', name:'total_cost', qualified_name:'pkg.cost.total_cost', "
                "file_path:'pkg/cost.py', line_start:1, source:$s})", {"s": "def total_cost(): return 42"})
    text = explore.explore(graph, "total_cost", roots=[repo])
    assert "⚠ pkg/cost.py changed since the last sync" in text
    assert "def total_cost(): return 42" not in text


def test_a_failing_query_is_an_error_not_an_empty_graph(graph):
    with pytest.raises(RuntimeError, match="Query timed out"):
        explore.explore(_Recording(graph, fail=True), "sanitize")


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
    graph.query("CREATE (:Class {id:'extern://python/psycopg2::SQL', name:'SQL', qualified_name:'psycopg2.sql.SQL', "
                "resolved:false})")
    # the compact `ask` takes the first name that resolves, wherever it is defined
    assert ask_mod.route(graph, "what does SQL do in helper").sym.qualified == "psycopg2.sql.SQL"
    plan = ask_mod.route(graph, "what does SQL do in helper", explore=True)
    assert plan.sym.qualified == "pkg.svc.helper"
    text = explore.explore(graph, "what does SQL do in helper", roots=[repo])
    assert "15\t    return sanitize(\"a\")" in text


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
    assert len(text) <= cx.budget_chars(explore.DEFAULT_BUDGET)


class _Recording:
    """A graph that records the queries sent to it, and fails each one when `fail` is set."""

    def __init__(self, graph, fail=False):
        self.graph, self.fail, self.queries = graph, fail, []

    def ro_query(self, query, *args, **kwargs):
        self.queries.append(query)
        if self.fail:
            raise RuntimeError("Query timed out")
        return self.graph.ro_query(query, *args, **kwargs)


def test_only_a_word_with_a_slash_or_a_source_suffix_is_looked_up_as_a_file(graph, repo):
    words = ("pkg/svc.py", "svc.py", "pkg/data.bin", "Store.save", "e.g", "os.path")
    assert [w for w in words if explore._is_path(w)] == ["pkg/svc.py", "svc.py", "pkg/data.bin"]
    looked_up = _Recording(graph)
    assert explore._named_file(looked_up, "what does Store.save do, e.g. with os.path") is None
    assert looked_up.queries == []  # no scan of every file path for a dotted name or an abbreviation
    assert explore._named_file(_Recording(graph), "svc.py") == ("pkg/svc.py", None)  # no Project: owner unknown


def test_a_failing_file_lookup_leaves_the_question_to_the_symbol_routes(graph, repo):
    assert explore._named_file(_Recording(graph, fail=True), "pkg/svc.py") is None


def test_lines_split_at_newlines_only_as_read_numbers_them():
    assert explore._split_lines("a\r\nb\fc d\n\n") == ["a", "b\fc d", ""]
    assert explore._split_lines("") == []


def test_a_form_feed_between_functions_does_not_shift_the_line_numbers(graph, repo):
    # Read and the ingestor count `\n` only: `second` is at line 4, and its lines match the disk
    (repo / "pkg" / "ff.py").write_text("def first():\n    return 1\n\f\ndef second():\n    return 2\n")
    graph.query("CREATE (:Module {id:'mf', name:'ff', file_path:'pkg/ff.py'})-[:HAS_FUNCTION]->"
                "(:Function {id:'sf', name:'second', qualified_name:'pkg.ff.second', signature:'second()', "
                "line_start:4, source:$s})", {"s": "def second():\n    return 2"})
    text = explore.explore(graph, "second", roots=[repo])
    assert "⚠" not in text
    assert "4\tdef second():\n5\t    return 2" in text


def test_source_with_no_room_left_still_names_what_it_left_out(graph, repo):
    (sanitize,) = cx.hits_by_id(graph, ["t"])
    text = explore.render_source([explore.Piece(sanitize, "L7-9")], explore.Disk([repo]), room=50)
    assert text.endswith("+1 more not shown (sanitize pkg/util.py:7) -- ask about one of them, or budget=<more>")


def test_a_callee_without_a_stored_call_line_says_so(graph, repo):
    graph.query("MATCH (m:Module {id:'m2'}), (b {id:'b'}) CREATE (m)-[:HAS_FUNCTION]->(:Function {id:'c2', "
                "name:'caller2', qualified_name:'pkg.svc.caller2', signature:'caller2()', line_start:23, "
                "source:'def caller2():\\n    return helper()'})-[:CALLS {resolution:'resolved'}]->(b)")
    (caller,) = cx.hits_by_id(graph, ["c2"])
    assert [p.note for p in explore._callee_pieces(graph, caller, depth=1)] == ["called (no call line stored), L14-15"]


def test_the_symbol_asked_about_keeps_its_matching_lines_when_lines_past_its_cap_changed(graph, repo):
    body = "def long_one():\n" + "\n".join(f"    v{i} = {i}" for i in range(99))
    (repo / "pkg" / "lng.py").write_text(body.replace("v95 = 95", "v95 = 0") + "\n")
    graph.query("CREATE (:Module {id:'ml', name:'lng', file_path:'pkg/lng.py'})-[:HAS_FUNCTION]->"
                "(:Function {id:'lo', name:'long_one', qualified_name:'pkg.lng.long_one', signature:'long_one()', "
                "line_start:1, source:$s})", {"s": body})
    text = explore.explore(graph, "long_one", roots=[repo])
    assert "1\tdef long_one():" in text and "80\t    v78 = 78" in text
    assert "… L81-100 not shown (20 lines)" in text and "v95 = 0" not in text
    # ... and says that a line it left out changed: the graph's facts about it may be out of date
    assert "⚠ pkg/lng.py changed since the last sync: only the lines shown above still match it" in text


@pytest.mark.parametrize("line", [
    "def save(self):", "async def load(self):", "public void save() {", "func (s *Store) Save() error {",
    "fn save(&self) {", "pub fn save(&self) {", "pub(crate) async fn load(&self) {", "unsafe fn raw() {",
    "fun save(row: Row) {", "override fun load(id: Int): Row {", "suspend fun fetch() {",
    "save(row: Row): void {", "async load(id: string) {", "get total(): number {", "constructor(db: Db) {",
])
def test_a_members_first_line_in_each_language_is_an_outline_entry(line):
    assert explore._MEMBER.match(line)


@pytest.mark.parametrize("line", [
    "if (row) {", "for (const r of rows) {", "while (busy) {", "} else {", "switch (kind) {", "return save(row);",
    "save(row);", "x = save(row)", "val a = db.get(id)", "self.update({",
])
def test_statements_are_not_outline_entries(line):
    assert not explore._MEMBER.match(line)


def _long_type(graph, repo, path: str, name: str, source: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(source + "\n")
    graph.query("CREATE (:Class {id:$name, name:$name, qualified_name:$name, file_path:$path, line_start:1, "
                "source:$s})", {"name": name, "path": path, "s": source})
    return explore.explore(graph, name, budget=600, roots=[repo])  # too little room for the whole type


def test_kotlin_and_typescript_types_are_outlined_by_their_methods(graph, repo):
    kotlin = ["class Repo(private val db: Db) {"]
    typescript = ["export class Cache {"]
    for i in range(30):
        kotlin += [f"    {('override ', 'suspend ', '')[i % 3]}fun m{i}(id: Int): Int {{", "        val a = db.get(id)",
                   f"        return a + {i}", "    }", ""]
        typescript += [f"  {('', 'async ', '')[i % 2]}m{i}(row: Row): number {{", "    const a = this.db.put(row);",
                       f"    return a + {i};", "  }", ""]
    text = _long_type(graph, repo, "src/Repo.kt", "Repo", "\n".join([*kotlin, "}"]))
    assert "7\t    suspend fun m1(id: Int): Int {" in text and "12\t    fun m2(id: Int): Int {" in text
    assert "8\t        val a = db.get(id)" not in text and "outline of L1-" in text
    text = _long_type(graph, repo, "src/cache.ts", "Cache", "\n".join([*typescript, "}"]))
    assert "7\t  async m1(row: Row): number {" in text and "12\t  m2(row: Row): number {" in text
    assert "8\t    const a = this.db.put(row);" not in text and "outline of L1-" in text


def test_a_long_type_with_no_member_is_cut_like_any_long_body(graph, repo):
    text = _long_type(graph, repo, "pkg/conf.py", "Settings",
                      "class Settings:\n" + "\n".join(f"    field_{i}: int = {i}" for i in range(120)))
    assert "1\tclass Settings:" in text and "6\t    field_4: int = 4" in text
    assert "… L7-121 not shown (115 lines)" in text and "outline of" not in text


REDIRECT = '''def pick_target(request, response):
    location = response.headers["Location"]
    # A relative Location header is allowed by RFC 7231:
    # it is joined onto the request URL.
    return request.url.join(location)


def outer():
    def inner(row):
        # Rows from the replica can lag behind the primary,
        # so the read retries once on a miss.
        return fetch(row)
    return inner
'''


@pytest.fixture()
def commented(repo, graph):
    (repo / "pkg" / "redirect.py").write_text(REDIRECT)
    graph.query(
        """
        CREATE (m:Module {id:'mr', name:'redirect', file_path:'pkg/redirect.py'}),
               (p:Function {id:'p', name:'pick_target', qualified_name:'pkg.redirect.pick_target',
                            signature:'pick_target(request, response)', line_start:1, source:$p}),
               (o:Function {id:'o', name:'outer', qualified_name:'pkg.redirect.outer',
                            signature:'outer()', line_start:8, source:$o}),
               (i:Function {id:'i', name:'inner', qualified_name:'pkg.redirect.outer.inner',
                            signature:'inner(row)', line_start:9, source:$i})
        CREATE (m)-[:HAS_FUNCTION]->(p), (m)-[:HAS_FUNCTION]->(o), (o)-[:HAS_FUNCTION]->(i)
        """,
        {"p": _span(REDIRECT, 1, 5), "o": _span(REDIRECT, 8, 13), "i": _span(REDIRECT, 9, 12).lstrip()},
    )
    return repo


def test_a_question_answered_by_a_comment_gets_its_function_and_the_comment_line(graph, commented):
    # no word of the question is in a symbol name: the comment inside pick_target is the match
    text = explore.explore(graph, "how are relative location headers resolved", roots=[commented])
    assert ("-- pick_target  comment L3: A relative Location header is allowed by RFC 7231: it is joined "
            "onto the request URL., L1-5\n1\tdef pick_target(request, response):") in text


def test_a_comment_belongs_to_the_innermost_function_that_holds_it(graph, commented):
    text = explore.explore(graph, "why does the read retry when replica rows lag", roots=[commented])
    assert "comment L10: Rows from the replica can lag behind the primary" in text
    assert "-- outer  " not in text  # its body holds the comment too, but the comment is inner's


def test_a_long_question_sharing_two_common_words_with_a_comment_does_not_match_it(graph, commented):
    # nine content words: a comment must share three of them to count
    text = explore.explore(graph, "how do the store, route and helper sanitize and save every label and "
                                  "json before replica rows", roots=[commented])
    assert "comment L10" not in text and "def inner(row):" not in text


def test_an_ambiguous_plain_word_in_a_longer_question_searches_the_words(graph, commented):
    # two functions are named `retry`: the question is about why reads retry, not about choosing one
    (commented / "pkg" / "jobs.py").write_text("def retry():\n    pass\n\n\ndef retry():\n    pass\n")
    graph.query("CREATE (m:Module {id:'mj', name:'jobs', file_path:'pkg/jobs.py'}), "
                "(m)-[:HAS_FUNCTION]->(:Function {id:'r1', name:'retry', qualified_name:'pkg.jobs.retry', "
                "signature:'retry()', line_start:1, source:'def retry():\\n    pass'}), "
                "(m)-[:HAS_FUNCTION]->(:Function {id:'r2', name:'retry', qualified_name:'pkg.jobs.Job.retry', "
                "signature:'retry()', line_start:5, source:'def retry():\\n    pass'})")
    assert ask_mod.route(graph, "why does the read retry when replica rows lag", explore=True).kind == "ambiguous"
    text = explore.explore(graph, "why does the read retry when replica rows lag", roots=[commented])
    assert "comment L10: Rows from the replica can lag behind the primary" in text
    assert explore.explore(graph, "retry", roots=[commented]).count("one of 2 named 'retry'") == 2  # alone: both


def test_a_name_only_a_field_has_is_a_word_in_a_longer_question(graph, commented):
    # `Replica` is only a struct's field: "replica rows lag" is about lagging rows, as a doc reads it
    graph.query("CREATE (m:Module {id:'mc', name:'cfg', file_path:'pkg/cfg.py'}), "
                "(m)-[:HAS_CLASS]->(c:Class {id:'cc', name:'Settings', qualified_name:'pkg.cfg.Settings', line_start:1}), "
                "(c)-[:HAS_FIELD]->(:Field {id:'cf', name:'Replica', qualified_name:'pkg.cfg.Settings.Replica', "
                "line_start:2}), "
                "(c)-[:HAS_FIELD]->(:Field {id:'cg', name:'Lag', qualified_name:'pkg.cfg.Settings.Lag', line_start:3}), "
                "(:Module {id:'md', name:'db', file_path:'pkg/db.py'})-[:HAS_CLASS]->(:Class {id:'cd', name:'Db', "
                "qualified_name:'pkg.db.Db', line_start:1})-[:HAS_FIELD]->(:Field {id:'ch', name:'Lag', "
                "qualified_name:'pkg.db.Db.Lag', line_start:2})")
    plan = ask_mod.route(graph, "why does the Replica read retry when rows lag", explore=True)
    assert plan.sym is not None and plan.sym.props["name"] == "Replica"
    text = explore.explore(graph, "why does the Replica read retry when rows lag", roots=[commented])
    assert "comment L10: Rows from the replica can lag behind the primary" in text
    # two fields named `Lag`, next to other content words: the words, not a choice of field
    assert explore._about_words(graph, ask_mod.route(graph, "which docs talk about Lag", explore=True))
    text = explore.explore(graph, "why does the read retry when replica rows Lag", roots=[commented])
    assert "matches 2 symbols" not in text and "comment L10: Rows from the replica can lag" in text
    # written as code, or alone, it is the field
    assert "pkg.cfg.Settings.Replica" in explore.explore(graph, "where is `Replica` set", roots=[commented])
    assert "pkg.cfg.Settings.Replica" in explore.explore(graph, "Replica", roots=[commented])


@pytest.fixture()
def documented(repo, graph):
    """Doc sections as the docs layer stores them (ADR 0009): one naming `sanitize`, three naming no code."""
    sections = [
        ("s1", "Label encoding", 12, "## Label encoding\n"
                                     "Labels are kept as JSON strings, so unicode survives the round trip.\n"
                                     "`sanitize` dumps each label to JSON before it is stored."),
        ("s2", "Retention", 30, "Old snapshots are pruned after thirty days.\nThe job runs nightly."),
        ("s3", "Backups", 44, "A backup is a full copy.\nSnapshots get pruned by the retention job too."),
        ("s4", "Restore", 58, "Restoring replaces the data.\nPruned snapshots cannot be restored."),
    ]
    for sid, name, line, doc in sections:
        graph.query("CREATE (:Section {id:$id, name:$name, path:'docs/storage.md', line_start:$line, doc:$doc})",
                    {"id": sid, "name": name, "line": line, "doc": doc})
    graph.query("MATCH (s:Section {id:'s1'}), (t:Function {id:'t'}) CREATE (s)-[:MENTIONS {resolution:'name'}]->(t)")
    return repo


def test_a_doc_section_brings_in_the_code_it_names_with_a_docs_line(graph, documented):
    # no word of the question is in a name or a comment: the section naming `sanitize` is the match
    text = explore.explore(graph, "why are labels kept as json strings", roots=[documented])
    assert '-- sanitize  docs: "Label encoding" (docs/storage.md:12), L7-9\n7\tdef sanitize(' in text
    assert ('docs -- the sections that match best; Read the rest there:\n'
            '  "Label encoding" (docs/storage.md:12), names sanitize: Labels are kept as JSON strings, '
            'so unicode survives the round trip.') in text


def test_code_a_doc_section_names_never_pushes_out_code_the_question_names(graph, documented):
    # `save` and `helper` are named by the question; `sanitize` only by the section: it waits for a free place
    q = "save helper labels kept as json strings"
    docs = explore._docs(graph, explore._words(q))
    assert {h.id for h, _why in explore._lexical(graph, q, limit=2, docs=docs)} == {"a", "b"}
    assert [h.id for h, _why in explore._lexical(graph, q, limit=3, docs=docs)][2] == "t"  # sanitize


def test_the_best_doc_sections_come_back_two_with_their_line_then_cited(graph, documented):
    # three sections share both words and name no code: the shortest first (a long one holds words by chance),
    # two with their line holding the words, the rest cited on one line
    text = explore.explore(graph, "when are snapshots pruned", roots=[documented])
    assert ("docs -- the sections that match best; Read the rest there:\n"
            '  "Restore" (docs/storage.md:58): Pruned snapshots cannot be restored.\n'
            '  "Retention" (docs/storage.md:30): Old snapshots are pruned after thirty days.\n'
            '  also: "Backups" (docs/storage.md:44)') in text


def test_text_before_the_first_heading_is_searched_like_a_section(graph, documented):
    # A README with no heading is all preamble, kept on its Document: a question finds it as it finds a section.
    graph.query("CREATE (:Document {id:'d', name:'README.md', title:'', path:'README.md', doc_line:1, "
                "doc:'To reverse a payment, call `helper` with the receipt.'})")
    graph.query("MATCH (d:Document {id:'d'}), (b:Function {id:'b'}) CREATE (d)-[:MENTIONS {resolution:'name'}]->(b)")
    text = explore.explore(graph, "how do I reverse a payment", roots=[documented])
    assert '"README.md" (README.md:1), names helper: To reverse a payment, call `helper` with the receipt.' in text
    # A Document whose text is all under headings has no preamble: its sections are the matches, not it.
    graph.query("CREATE (:Document {id:'e', name:'storage.md', title:'Storage', path:'docs/storage.md', "
                "doc_line:0, doc:''})")
    docs = explore._docs(graph, explore._words("storage snapshots pruned"))
    assert docs and all(d.heading != "storage.md" for d in docs)


def test_a_numbered_doc_is_found_by_its_number(graph, documented):
    """`ADR 0003` has no word of four letters: its number is the word. A short number (`12`) isn't one."""
    assert explore._words("Which ADR is 0003?") == ["0003"]
    assert explore._words("port 6379, item 12") == ["port", "6379", "item"]
    graph.query("CREATE (:Entity:Document {id:'doc:demo:docs/adr/0003-retries.md', name:'0003-retries.md', "
                "path:'docs/adr/0003-retries.md', doc_line:1, doc:'Retries reuse the request.'})")
    assert [d.path for d in explore._docs(graph, explore._words("ADR 0003"))] == ["docs/adr/0003-retries.md"]


def test_a_timeout_on_the_document_query_keeps_the_section_matches(graph, documented, monkeypatch):
    real = graph.ro_query

    def slow_documents(query, *args, **kwargs):
        if query.startswith("MATCH (s:Document)"):
            raise TimeoutError("Query timed out")
        return real(query, *args, **kwargs)

    monkeypatch.setattr(graph, "ro_query", slow_documents)
    assert [d.heading for d in explore._docs(graph, explore._words("when are snapshots pruned"))][:1] == ["Restore"]


def test_without_docs_in_the_graph_no_doc_section_matches(graph, commented):
    assert explore._docs(graph, ["label", "kept", "json", "string"]) == []


def test_a_question_nothing_matches_gets_the_no_symbol_note(graph, repo):
    text = explore.explore(graph, "when are snapshots pruned", roots=[repo])
    assert "source --" not in text and text.strip()


def test_a_question_about_a_symbol_gets_the_doc_sections_that_name_it(graph, documented):
    # quoted at its line naming the symbol; a heading line is never the quote
    text = explore.explore(graph, "how does `sanitize` work", roots=[documented])
    assert ("docs -- the sections that name sanitize; Read the rest there:\n"
            '  "Label encoding" (docs/storage.md:12): `sanitize` dumps each label to JSON before it is stored.') in text
    assert text.index("docs -- ") < text.index("source --")  # with the map, before the code


def test_who_calls_a_symbol_gets_the_doc_sections_that_name_it_too(graph, documented):
    text = explore.explore(graph, "what calls `sanitize`", roots=[documented])
    assert "docs -- the sections that name sanitize; Read the rest there:\n" in text
    assert '"Label encoding" (docs/storage.md:12)' in text
    assert text.index("docs -- ") < text.index("source --")  # after the caller list, before the code


def test_when_no_section_names_the_symbol_the_questions_other_words_find_docs(graph, documented):
    text = explore.explore(graph, "how does `helper` prune old snapshots", roots=[documented])
    assert "docs -- the sections that match best; Read the rest there:\n" in text
    assert '"Restore" (docs/storage.md:58)' in text
    # a bare name alone would bring every section that uses the word: no docs
    assert "docs -- " not in explore.explore(graph, "how does `helper` work", roots=[documented])


def test_a_path_outside_the_checkout_is_never_read(tmp_path_factory, repo):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.py").write_text("TOKEN = 1\n")
    disk = explore.Disk([repo])
    assert disk.copies("pkg/util.py")  # inside the checkout: read
    assert disk.copies(f"../{outside.name}/secret.py") == []
    assert disk.copies(str(outside / "secret.py")) == []
    try:
        (repo / "pkg" / "link.py").symlink_to(outside / "secret.py")
    except OSError:  # Windows without the symlink privilege
        return
    assert disk.copies("pkg/link.py") == []  # a tracked symlink that leads out


def test_a_symlink_loop_reads_as_no_file(repo):
    try:
        (repo / "pkg" / "loop.py").symlink_to(repo / "pkg" / "loop.py")
    except OSError:  # Windows without the symlink privilege
        pytest.skip("can't make a symlink here")
    assert explore.Disk([repo]).copies("pkg/loop.py") == []


def test_a_line_too_long_to_show_whole_is_marked_as_cut(graph, repo):
    body = "def long_line():\n    return '" + "x" * 530 + "'"
    (repo / "pkg" / "longline.py").write_text(body + "\n")
    graph.query("CREATE (:Module {id:'mll', name:'longline', file_path:'pkg/longline.py'})-[:HAS_FUNCTION]->"
                "(:Function {id:'ll', name:'long_line', qualified_name:'pkg.longline.long_line', "
                "signature:'long_line()', line_start:1, source:$s})", {"s": body})
    line = body.splitlines()[1]
    cut = f"2\t{line[:500]} … [line cut at 500 of {len(line)} chars: Read it before editing]"
    for question in ("long_line", "pkg/longline.py"):  # a symbol's source, and a file's
        text = explore.explore(graph, question, roots=[repo])
        assert cut in text and line not in text


def test_a_file_the_graph_keeps_by_path_is_found_by_its_name(graph, repo):
    # Java, Go and Rust keep a file's location on its File node's `path`, not on each symbol's `file_path`
    (repo / "pkg" / "run.go").write_text("package pkg\n\nfunc Run() {\n}\n")
    graph.query("CREATE (:File:Entity {id:'fg', name:'run.go', path:'pkg/run.go'})-[:DEFINES]->"
                "(:Function:Entity {id:'gf', name:'Run', qualified_name:'pkg.Run', signature:'Run()', "
                "line_start:3, source:'func Run() {\n}'})")
    text = explore.explore(graph, "pkg/run.go", roots=[repo])
    assert "file pkg/run.go: 1 symbol(s) in the graph" in text and "3\tfunc Run() {" in text


def test_a_stale_piece_after_a_checked_one_says_which_lines_still_match(graph, repo):
    (repo / "pkg" / "svc.py").write_text(SVC.replace('sanitize("a")', 'sanitize("b")'))
    save, helper = cx.hits_by_id(graph, ["a", "b"])
    text = explore.render_source([explore.Piece(save, ""), explore.Piece(helper, "")], explore.Disk([repo]),
                                 room=4000)
    assert "7\t    def save(self, x: int) -> None:" in text and 'sanitize("a")' not in text
    assert "⚠ pkg/svc.py changed since the last sync: only the lines shown above still match it" in text


def test_a_file_map_lists_only_that_files_symbols_not_its_packages(graph, repo):
    # Go: each File DEFINES its own symbols, and both files DEFINE the package that HAS_FUNCTION all of them
    (repo / "pkg" / "run.go").write_text("package pkg\n\nfunc Run() {\n}\n")
    graph.query("CREATE (fr:File:Entity {id:'fr', name:'run.go', path:'pkg/run.go'}), "
                "(fo:File:Entity {id:'fo', name:'other.go', path:'pkg/other.go'}), "
                "(p:Package:Entity {id:'gp', name:'pkg'}), "
                "(r:Function:Entity {id:'gr', name:'Run', qualified_name:'pkg.Run', signature:'Run()', line_start:3, "
                "source:'func Run() {\n}'}), "
                "(o:Function:Entity {id:'go', name:'Other', qualified_name:'pkg.Other', signature:'Other()', "
                "line_start:3, source:'func Other() {\n}'}) "
                "CREATE (fr)-[:DEFINES]->(r), (fo)-[:DEFINES]->(o), (fr)-[:DEFINES]->(p), (fo)-[:DEFINES]->(p), "
                "(p)-[:HAS_FUNCTION]->(r), (p)-[:HAS_FUNCTION]->(o)")
    # ... and a type declared in run.go with one method here and one in other.go (Go allows either)
    graph.query("MATCH (fr {id:'fr'}), (fo {id:'fo'}) "
                "CREATE (fr)-[:DEFINES]->(t:Struct:Entity {id:'gt', name:'Task', qualified_name:'pkg.Task', line_start:6}), "
                "(fr)-[:DEFINES]->(m1:Method:Entity {id:'gm1', name:'Start', qualified_name:'pkg.Task.Start', line_start:8}), "
                "(fo)-[:DEFINES]->(m2:Method:Entity {id:'gm2', name:'Stop', qualified_name:'pkg.Task.Stop', line_start:9}), "
                "(t)-[:HAS_METHOD]->(m1), (t)-[:HAS_METHOD]->(m2)")
    text = explore.explore(graph, "pkg/run.go", roots=[repo])
    assert "file pkg/run.go: 3 symbol(s) in the graph" in text and "Start" in text
    assert "Other" not in text and "Stop" not in text


def test_a_path_two_projects_share_is_not_read_as_one_file(graph, repo):
    # a shared graph: two repos both have src/main.py; the checkout found first is not taken for both
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("def start():\n    return 1\n")
    graph.query("CREATE (:Project {id:'python://a'}), (:Project {id:'python://b'}), "
                "(:Module:Entity {id:'python://a/module/main', name:'main', file_path:'src/main.py'}), "
                "(:Module:Entity {id:'python://b/module/main', name:'main', file_path:'src/main.py'})")
    assert explore._named_file(graph, "src/main.py") is None
    graph.query("MATCH (m {id:'python://b/module/main'}) DETACH DELETE m")
    assert explore._named_file(graph, "src/main.py") == ("src/main.py", "python://a")  # with its project


def test_two_csharp_projects_of_one_solution_are_two_owners_of_a_path(graph, repo):
    # C# ids are `csharp://<solution>/<project>/...` and file paths are relative to each project
    graph.query("CREATE (:Project {id:'csharp://Sol/Core'}), (:Project {id:'csharp://Sol/Web'}), "
                "(:File:Entity {id:'csharp://Sol/Core/file/Program.cs', name:'Program.cs', path:'Program.cs'}), "
                "(:File:Entity {id:'csharp://Sol/Web/file/Program.cs', name:'Program.cs', path:'Program.cs'})")
    assert explore._named_file(graph, "Program.cs") is None


def test_a_cpp_symbol_id_continues_its_project_at_a_dot(graph, repo):
    # C++ ids join a symbol to its project with `.` (`cpp://b.func.f()`): the file it names is project b's
    graph.query("CREATE (:Project {id:'cpp://a'}), (:Project {id:'cpp://b'}), "
                "(:Function:Entity {id:'cpp://b.func.current_price()', name:'current_price', file_path:'price.cpp'})")
    assert explore._named_file(graph, "price.cpp") == ("price.cpp", "cpp://b")


def test_a_checked_piece_after_a_stale_one_is_still_shown(graph, repo):
    (repo / "pkg" / "svc.py").write_text(SVC.replace('sanitize("a")', 'sanitize("b")'))
    save, helper = cx.hits_by_id(graph, ["a", "b"])
    text = explore.render_source([explore.Piece(helper, ""), explore.Piece(save, "")], explore.Disk([repo]),
                                 room=4000)
    assert "7\t    def save(self, x: int) -> None:" in text and 'sanitize("a")' not in text
    assert "only the lines shown above still match it" in text


def test_who_calls_two_names_shows_each_ones_callers(graph, repo):
    text = explore.explore(graph, "who calls `sanitize` and `helper`", roots=[repo])
    assert text.count("callers of ") == 2
    assert "-- helper  calls it at L15" in text  # sanitize's caller, with its source
