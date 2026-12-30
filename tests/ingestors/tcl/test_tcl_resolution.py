"""Tcl resolution: calls bind to project procs by qualified name, then by last segment; a file's
top-level code calls from its File node; unresolved calls and sources become placeholders."""

from __future__ import annotations

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.tcl.file_parser import parse_source
from auryn.ingestors.tcl.resolution import resolve

_P = "tcl://p"


def _graph(files: dict[str, str]):
    raws = [parse_source(text.encode(), path) for path, text in files.items()]
    out = list(resolve(raws, _P))
    nodes = {n.key["id"]: n for n in out if isinstance(n, GraphNode)}
    edges = {(e.rel_type, e.from_key["id"], e.to_key["id"]): e for e in out if isinstance(e, GraphEdge)}
    return nodes, edges


def _calls(edges) -> set[tuple[str, str]]:
    return {(a, b) for (rel, a, b) in edges if rel == "CALLS"}


def test_test_file_reaches_helpers_through_its_file_node():
    _, edges = _graph({
        "tests/support/util.tcl": "proc assert_equal {a b} {}\nproc wait_for {c} { assert_equal 1 1 }\n",
        "tests/unit/list.tcl": "start_server {} {\n    test {x} {\n        wait_for {ok}\n    }\n}\n",
    })
    util = f"{_P}/file/tests/support/util.tcl"
    test_file = f"{_P}/file/tests/unit/list.tcl"
    assert (test_file, f"{util}.func.wait_for") in _calls(edges)
    assert (f"{util}.func.wait_for", f"{util}.func.assert_equal") in _calls(edges)
    # start_server/test aren't project procs here: external placeholders, called by the file
    assert (test_file, "extern://tcl/start_server") in _calls(edges)


def test_namespaced_proc_by_qualified_name_and_by_tail():
    _, edges = _graph({
        "lib.tcl": "namespace eval fmt {\n    proc pad {x} {}\n    proc line {x} { pad $x }\n}\n",
        "use.tcl": "fmt::pad 1\n",
    })
    lib = f"{_P}/file/lib.tcl"
    assert (f"{lib}.func.fmt::line", f"{lib}.func.fmt::pad") in _calls(edges)  # by tail, inside ns
    assert (f"{_P}/file/use.tcl", f"{lib}.func.fmt::pad") in _calls(edges)    # qualified


def test_call_edges_carry_resolution_and_lines():
    _, edges = _graph({"a.tcl": "proc h {} {}\nproc c {} {\n    h\n    h\n    ext_cmd\n}\n"})
    a = f"{_P}/file/a.tcl"
    resolved = edges[("CALLS", f"{a}.func.c", f"{a}.func.h")].properties
    assert resolved == {"resolution": "name", "lines": [3, 4]}
    assert edges[("CALLS", f"{a}.func.c", "extern://tcl/ext_cmd")].properties["resolution"] == "external"


def test_source_resolves_to_a_project_file_or_a_placeholder():
    nodes, edges = _graph({
        "tests/support/util.tcl": "",
        "tests/test_helper.tcl": "source tests/support/util.tcl\nsource /usr/lib/tcl/x.tcl\nsource $dyn\n",
    })
    helper = f"{_P}/file/tests/test_helper.tcl"
    imports = {b for (rel, a, b) in edges if rel == "IMPORTS" and a == helper}
    assert imports == {f"{_P}/file/tests/support/util.tcl", "extern://tcl/file//usr/lib/tcl/x.tcl"}
    assert nodes["extern://tcl/file//usr/lib/tcl/x.tcl"].properties["resolved"] is False


def test_procs_are_functions_under_their_file():
    nodes, edges = _graph({"a.tcl": "# Doc.\nproc h {x} {\n    return $x\n}\n"})
    fn = nodes[f"{_P}/file/a.tcl.func.h"].properties
    assert (fn["name"], fn["kind"], fn["doc"], fn["line_start"], fn["line_end"]) == ("h", "FUNCTION", "Doc.", 2, 4)
    assert fn["linkage_key"] == "extern://tcl/h"
    assert ("HAS_FUNCTION", f"{_P}/file/a.tcl", f"{_P}/file/a.tcl.func.h") in edges


def test_a_name_several_files_define_links_the_callers_own_or_every_definition():
    """`R` defined in two helper files: a caller with no local definition gets an edge to each (a
    change to either reaches it); a file defining its own `R` calls that one."""
    _, edges = _graph({
        "a.tcl": "proc R {} { return 1 }\n",
        "b.tcl": "proc R {} { return 2 }\n",
        "t.tcl": "R\n",
        "own.tcl": "proc R {} { return 3 }\nR\n",
    })
    calls = _calls(edges)
    assert {b for a, b in calls if a == f"{_P}/file/t.tcl"} == {
        f"{_P}/file/a.tcl.func.R", f"{_P}/file/b.tcl.func.R", f"{_P}/file/own.tcl.func.R"}
    assert {b for a, b in calls if a == f"{_P}/file/own.tcl"} == {f"{_P}/file/own.tcl.func.R"}


def test_a_call_inside_a_namespace_prefers_the_namespace_proc():
    """Inside `ns::run`, `helper` is `ns::helper` -- even when the caller's own file defines a
    global `helper`."""
    _, edges = _graph({
        "a.tcl": "proc helper {} {}\nnamespace eval ns {\n    proc run {} {\n        helper\n    }\n}\n",
        "b.tcl": "namespace eval ns {\n    proc helper {} {}\n}\n",
    })
    a, b = f"{_P}/file/a.tcl", f"{_P}/file/b.tcl"
    assert {t for s, t in _calls(edges) if s == f"{a}.func.ns::run"} == {f"{b}.func.ns::helper"}


def test_a_project_proc_replaces_a_builtin_of_its_exact_name():
    _, edges = _graph({
        "a.tcl": "proc sleep {ms} {after $ms}\nsleep 1\nputs hi\n",
        "b.tcl": "namespace eval u {\n    proc set {} {}\n}\nset x 1\n",
    })
    a = f"{_P}/file/a.tcl"
    assert _calls(edges) == {(a, f"{a}.func.sleep")}  # no puts edge; `set` isn't `u::set`


def test_an_exact_name_wins_over_a_namespace_tail():
    """`helper` (and a rooted `::helper`) in a.tcl is the global `helper` b.tcl defines -- not a.tcl's
    own `ns::helper`, which a bare `helper` reaches only when no proc has that exact name."""
    _, edges = _graph({
        "a.tcl": "namespace eval ns {\n    proc helper {} {}\n}\nhelper\n::helper\n",
        "b.tcl": "proc helper {} {}\n",
    })
    a, b = f"{_P}/file/a.tcl", f"{_P}/file/b.tcl"
    assert {t for s, t in _calls(edges) if s == a} == {f"{b}.func.helper"}


def test_a_rooted_or_qualified_call_never_binds_by_a_shorter_tail():
    _, edges = _graph({
        "lib.tcl": "namespace eval ns {\n    proc only {} {}\n}\nnamespace eval a::b {\n    proc c {} {}\n}\n"
                   "proc helper {} {}\n",
        "use.tcl": "::only\nother::helper\nb::c\n",
    })
    lib, use = f"{_P}/file/lib.tcl", f"{_P}/file/use.tcl"
    assert {t for s, t in _calls(edges) if s == use} == {
        "extern://tcl/only", "extern://tcl/other::helper", f"{lib}.func.a::b::c"}


def test_a_leading_dot_is_part_of_a_file_name():
    nodes, _ = _graph({".helper.tcl": "proc h {} {}\n", "helper.tcl": "proc h {} {}\n", "./x.tcl": ""})
    files = {k for k, n in nodes.items() if n.label == "File"}
    assert files == {f"{_P}/file/.helper.tcl", f"{_P}/file/helper.tcl", f"{_P}/file/x.tcl"}


def test_a_non_identifier_name_binds_only_to_its_proc():
    _, edges = _graph({"a.tcl": "proc + {a b} {}\n+ 1 2\nlist_head {1 2}\n"})
    a = f"{_P}/file/a.tcl"
    assert {t for s, t in _calls(edges) if s == a} == {f"{a}.func.+", "extern://tcl/list_head"}


def test_a_definition_in_list_data_does_not_shadow_the_real_one():
    """`accept_data {proc helper {} {}}` may never define `helper`: the file's `helper` call also
    reaches the library's (an extra edge is safe, a missing one is not)."""
    _, edges = _graph({
        "lib.tcl": "proc helper {} {}\n",
        "t.tcl": "accept_data {proc helper {} {}}\nhelper\n",
    })
    assert (f"{_P}/file/t.tcl", f"{_P}/file/lib.tcl.func.helper") in _calls(edges)


def test_a_speculative_namespace_proc_hides_no_global_one():
    """`accept_data {proc ns::helper {} {}}` may never define `ns::helper`: a `helper` call inside
    `ns` keeps its edge to the real global `helper` beside it."""
    _, edges = _graph({
        "lib.tcl": "proc helper {} {}\n",
        "t.tcl": "accept_data {proc ns::helper {} {}}\nnamespace eval ns {\n    helper\n}\n",
    })
    got = {b for (a, b) in _calls(edges) if a == f"{_P}/file/t.tcl"}
    assert f"{_P}/file/lib.tcl.func.helper" in got, got
    assert f"{_P}/file/t.tcl.func.ns::helper" in got, got


def test_an_absolute_source_path_binds_no_file_by_basename():
    _, edges = _graph({"init.tcl": "proc i {} {}\n", "t.tcl": "source /usr/lib/tcl/init.tcl\n"})
    assert ("IMPORTS", f"{_P}/file/t.tcl", f"{_P}/file/init.tcl") not in edges


def test_a_callers_own_global_proc_keeps_a_speculative_namespace_one_beside_it():
    """The own-file preference picks among the definitions of one name: a.tcl's global `helper`
    doesn't drop b.tcl's speculative `ns::helper`, which runs if b's data is run."""
    _, edges = _graph({
        "a.tcl": "proc helper {} {}\nnamespace eval ns {\n    helper\n}\n",
        "b.tcl": "accept_data {proc ns::helper {} {}}\n",
    })
    got = {b for (a, b) in _calls(edges) if a == f"{_P}/file/a.tcl"}
    assert got == {f"{_P}/file/a.tcl.func.helper", f"{_P}/file/b.tcl.func.ns::helper"}, got


def test_a_unc_source_path_binds_no_file_by_basename():
    _, edges = _graph({"init.tcl": "proc i {} {}\n", "t.tcl": "source {\\\\srv\\share\\init.tcl}\n"})
    assert ("IMPORTS", f"{_P}/file/t.tcl", f"{_P}/file/init.tcl") not in edges


def test_a_proc_named_as_a_value_is_called_by_whoever_names_it():
    """A test table of proc names run through a variable (`$test_proc $type`), a callback in a
    variable: a dynamic call no static reading can follow. The literal word naming a proc of the
    same file is a CALLS edge (`resolution: reference`), so a change under that proc reaches the
    test; a word naming another file's proc, or none, is data."""
    _, edges = _graph({
        "tests/support/test.tcl": "proc assert_encoding {enc key} {}\nproc shared {} {}\n",
        "tests/unit/mem.tcl": (
            "run_solo {defrag} {\n"
            "    proc test_later {type} {\n        assert_encoding hashtable k\n    }\n"
            "    proc test_cb {} {}\n"
            "    set tests {}\n"
            "    lappend tests [list test_later standalone]\n"
            "    foreach t $tests {\n        lassign $t test_proc type\n        $test_proc $type\n    }\n"
            "}\n"
            "set cb {test_cb shared unknown}\n"
            "{*}$cb\n"
        ),
    })
    mem, sup = f"{_P}/file/tests/unit/mem.tcl", f"{_P}/file/tests/support/test.tcl"
    later = edges[("CALLS", mem, f"{mem}.func.test_later")].properties
    assert later == {"resolution": "reference", "lines": [7]}
    assert ("CALLS", mem, f"{mem}.func.test_cb") in edges  # an element of a braced list
    assert (f"{mem}.func.test_later", f"{sup}.func.assert_encoding") in _calls(edges)
    assert (mem, f"{sup}.func.shared") not in _calls(edges)  # another file's proc: data here
    assert not any(b.endswith("unknown") for _, b in _calls(edges))


def test_a_call_and_a_mention_of_one_proc_make_one_call_edge():
    _, edges = _graph({"a.tcl": "proc h {} {}\nproc c {} {\n    h\n    after 10 [list h]\n}\n"})
    a = f"{_P}/file/a.tcl"
    assert edges[("CALLS", f"{a}.func.c", f"{a}.func.h")].properties == {"resolution": "name", "lines": [3, 4]}


def _refs(edges, src: str) -> dict[str, dict]:
    return {b.rsplit(".func.", 1)[-1]: e.properties for (rel, a, b), e in edges.items()
            if rel == "CALLS" and a == src and e.properties["resolution"] == "reference"}


def test_a_handed_on_proc_by_any_name_the_reader_accepts():
    """Any proc the reader defines can be handed on: a hyphenated name, one a quoted `"proc"`
    defines, one replacing a built-in (`sleep`), a namespaced one by its full name."""
    _, edges = _graph({"a.tcl": (
        'proc check-one {} {}\n"proc" quoted {} {}\nproc sleep {} {}\nnamespace eval ns {\n    proc read {} {}\n}\n'
        "set cbs [list check-one quoted sleep ns::read]\nforeach cb $cbs { $cb }\n")})
    assert set(_refs(edges, f"{_P}/file/a.tcl")) == {"check-one", "quoted", "sleep", "ns::read"}


def test_list_elements_are_read_by_tcl_list_rules_each_on_its_own_line():
    _, edges = _graph({"a.tcl": 'proc h {} {}\nproc j {} {}\nset cb {\n    {h}\n    "j"\n}\nforeach c $cb { $c }\n'})
    refs = _refs(edges, f"{_P}/file/a.tcl")
    assert refs == {"h": {"resolution": "reference", "lines": [4]}, "j": {"resolution": "reference", "lines": [5]}}


def test_a_call_in_another_definition_of_the_caller_makes_the_edge_a_call():
    _, edges = _graph({"a.tcl": "proc h {} {}\nproc c {} { set cb h }\nproc c {} { h }\n"})
    a = f"{_P}/file/a.tcl"
    assert edges[("CALLS", f"{a}.func.c", f"{a}.func.h")].properties == {"resolution": "name", "lines": [2, 3]}


def test_a_speculative_namespace_proc_keeps_the_global_one_beside_it_for_a_reference():
    _, edges = _graph({"a.tcl": (
        "proc helper {} {}\naccept_data {proc ns::helper {} {}}\nnamespace eval ns {\n    set cb helper\n    $cb\n}\n")})
    assert set(_refs(edges, f"{_P}/file/a.tcl")) == {"helper", "ns::helper"}


def test_a_handed_on_name_with_a_space_and_a_long_table():
    table = " ".join(["h"] * 1500)
    _, edges = _graph({"a.tcl": (
        "proc {run one} {} {}\nproc h {} {}\nset cb {run one}\n$cb\n"
        f"set cbs {{{table}}}\nforeach c $cbs {{ $c }}\n")})
    assert set(_refs(edges, f"{_P}/file/a.tcl")) == {"run one", "h"}


def test_a_word_naming_a_proc_whole_and_by_its_elements_hands_on_each():
    _, edges = _graph({"a.tcl": "proc {h j} {} {}\nproc h {} {}\nproc j {} {}\nset cbs {h j}\nforeach c $cbs { $c }\n$cbs\n"})
    assert set(_refs(edges, f"{_P}/file/a.tcl")) == {"h j", "h", "j"}
