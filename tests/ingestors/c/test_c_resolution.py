"""Unit tests for the project-wide C resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Focused here on the shared `doc` property (leading comment) surviving the
per-file -> graph-node transition for callables and named types."""

from __future__ import annotations

from auryn.ingestors.c import resolution
from auryn.ingestors.c.file_parser import parse_source
from auryn.ingestors.c.ids import project_id

_PROJ = project_id("demo")


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    return [i for i in items if type(i).__name__ == "GraphNode"]


def _by_name(nodes, label, name):
    return next(n for n in nodes if n.label == label and n.properties.get("name") == name)


def _edges(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    return [i for i in items if type(i).__name__ == "GraphEdge"]


def test_calls_deduped_per_caller_callee():
    """One CALLS edge per (caller, callee) pair even when the call appears at several sites -- a
    graph models 'a calls b', not the site count, and parallel edges share the (type,from,to) key
    the delta reconciler diffs on, so an unreconcilable multiplicity change would strand a stale
    duplicate on resync. Holds for both resolved callees and extern:// placeholders."""
    edges = _edges({
        "a.c": """
        int helper(int x) { return x; }
        int run(void) {
            helper(1); helper(2); helper(3);     /* resolved: 3 sites -> 1 edge */
            missing_fn(); missing_fn();          /* extern:   2 sites -> 1 edge */
            return 0;
        }
        """
    })
    calls = [e for e in edges if e.rel_type == "CALLS"
             and e.from_key["id"].endswith("/run")]
    targets = [e.to_key["id"] for e in calls]
    assert sorted(targets) == [f"{_PROJ}/func/helper", "extern://c/missing_fn"]


def test_doc_property_reaches_nodes():
    nodes = _resolve({
        "widget.c": """
        // widget_new allocates a Widget.
        struct Widget *widget_new(void) { return 0; }
        // Widget is a drawable thing.
        struct Widget { int id; };
        /*
         * handle_t is an opaque handle.
         */
        typedef struct Widget *handle_t;
        // Color enumerates the palette.
        enum Color { RED, GREEN };
        """
    })
    assert _by_name(nodes, "Function", "widget_new").properties["doc"] == "widget_new allocates a Widget."
    assert _by_name(nodes, "Struct", "Widget").properties["doc"] == "Widget is a drawable thing."
    assert _by_name(nodes, "TypeAlias", "handle_t").properties["doc"] == "handle_t is an opaque handle."
    assert _by_name(nodes, "Enum", "Color").properties["doc"] == "Color enumerates the palette."


def _lines_by_target(files: dict[str, str], caller: str) -> dict[str, list | None]:
    out = {}
    for e in _edges(files):
        if e.rel_type == "CALLS" and e.from_key["id"].endswith(f"/{caller}"):
            out[e.to_key["id"].rsplit("/", 1)[-1]] = e.properties.get("lines", "ABSENT")  # None must be present, not omitted
    return out


def test_calls_edge_lines_union_call_sites_at_the_callee_identifier():
    """A CALLS edge carries the sorted lines of every site; a call whose arguments span lines is
    reported at its callee identifier, and sites of one callee are unioned onto the single edge (#950)."""
    got = _lines_by_target({
        "a.c": ("int helper(int x) { return x; }\n"          # 1
                "int run(void) {\n"                          # 2
                "  int a = 1 +\n"                            # 3
                "    helper(\n"                              # 4  identifier line
                "      2);\n"                                # 5
                "  return a + helper(3);\n"                  # 6
                "}\n"),
    }, "run")
    assert got == {"helper": [4, 6]}


def test_calls_edge_lines_come_only_from_the_defining_body():
    """A prototype in a header has no body, so the edge's lines are the .c definition's alone."""
    got = _lines_by_target({
        "u.h": "int helper(void);\nint run(void);\n",
        "u.c": '#include "u.h"\nint helper(void) { return 1; }\n\nint run(void) {\n  return helper();\n}\n',
    }, "run")
    assert got == {"helper": [5]}


def test_calls_edge_has_no_lines_when_two_files_define_the_caller():
    """Two .c files defining the same extern id have no single body: a line would point into whichever
    file wrote last, so the edge carries none (keeps full == incremental)."""
    got = _lines_by_target({
        "a.c": "int helper(void) { return 1; }\nint dup(void) { return helper(); }\n",
        "b.c": "int helper(void);\nint dup(void) {\n  return helper();\n}\n",
    }, "dup")
    assert got == {"helper": None}


def test_a_function_used_as_a_value_is_called_by_the_function_handing_it_on():
    """A thread's entry, a callback argument, a handler stored in a struct, `&fn`, `return fn`:
    the function runs on behalf of the one handing it on -- a CALLS edge (`resolution: reference`)
    at the lines it is named, so a change to it reaches that function's callers and tests. A
    variable or a libc name in the same positions is no edge and no placeholder."""
    src = ("void *worker(void *arg) { return arg; }\n"                   # 1
           "int on_event(int x) { return x; }\n"                         # 2
           "int on_close(int x) { return x; }\n"                         # 3
           "typedef int (*handler)(int);\n"                              # 4
           "struct ops { handler h; };\n"                                # 5
           "int start(void) {\n"                                         # 6
           "    int local = 0;\n"                                        # 7
           "    pthread_create(0, 0, worker, &local);\n"                 # 8
           "    struct ops o = { .h = on_event };\n"                     # 9
           "    handler h2 = &on_close;\n"                               # 10
           "    h2 = on_close;\n"                                        # 11
           "    qsort(0, 0, 0, free);\n"                                 # 12
           "    return o.h(local) + h2(1);\n"                            # 13
           "}\n"
           "handler pick(void) { return on_event; }\n")                  # 15
    got = _lines_by_target({"a.c": src}, "start")
    assert got["worker"] == [8] and got["on_event"] == [9] and got["on_close"] == [10, 11]
    # no edge for `local` or `free` (h2 is called through the pointer: an ordinary call, as before)
    assert set(got) == {"pthread_create", "worker", "on_event", "on_close", "qsort", "h2"}, got
    by = {(e.to_key["id"].rsplit("/", 1)[-1]): e.properties["resolution"] for e in _edges({"a.c": src})
          if e.rel_type == "CALLS" and e.from_key["id"].endswith("/start")}
    assert by["worker"] == by["on_event"] == "reference" and by["pthread_create"] == "external"
    assert _lines_by_target({"a.c": src}, "pick") == {"on_event": [15]}
    assert not any(n.properties.get("name") in ("free", "local") for n in _resolve({"a.c": src}))


def test_a_direct_call_and_a_reference_share_one_edge():
    """One edge; a call's lines are its call sites (handoffs never crowd them out of the cap)."""
    got = _lines_by_target({"a.c": "int f(int x) { return x; }\nint g(void) {\n  register_cb(f);\n  return f(1);\n}\n"}, "g")
    assert got["f"] == [4]
    many = "int f(int x) { return x; }\nint g(void) {\n" + "  register_cb(f);\n" * 25 + "  return f(1);\n}\n"
    assert _lines_by_target({"a.c": many}, "g")["f"] == [28]


def test_a_parameter_or_local_of_a_functions_name_is_no_reference():
    src = ("int worker(void) { return 0; }\n"
           "int by_param(int worker) { return use(worker); }\n"
           "int by_local(void) { int worker = 1; return use(worker); }\n"
           "int by_ptr(void) { int (*worker)(void) = 0; return use(worker); }\n")
    for caller in ("by_param", "by_local", "by_ptr"):
        assert "worker" not in _lines_by_target({"a.c": src}, caller), caller


def test_a_reference_through_parentheses_or_a_conditional_branch():
    src = ("int first(void) { return 1; }\nint second(void) { return 2; }\nint flag(void) { return 0; }\n"
           "int pick(int f) { register_cb((first)); return use(f ? second : first); }\n"
           "int cond(void) { return use(flag ? 1 : 2); }\n")
    assert {"first", "second"} <= set(_lines_by_target({"a.c": src}, "pick"))
    assert "flag" not in _lines_by_target({"a.c": src}, "cond")  # a condition is read, not handed on


def test_a_reference_through_a_comma_expressions_value():
    """`(setup(), worker)` evaluates to `worker`: it is handed on; the discarded left operand isn't."""
    src = ("int worker(void) { return 0; }\nint other(void) { return 1; }\nint setup(void) { return 2; }\n"
           "int reg(void) {\n  register_cb((setup(), worker));\n  register_cb((other, setup()));\n  return 0;\n}\n")
    got = _lines_by_target({"a.c": src}, "reg")
    assert got.get("worker") == [5], got
    assert "other" not in got, got  # the left operand is evaluated and dropped, not handed on


def test_shadowing_and_prototypes_and_file_objects():
    src = {"a.c": ("int worker(void) { return 0; }\n"
                   "int by_fp_param(int (*worker)(void)) { return use(worker); }\n"
                   "int by_proto(void) { int worker(void); return use(worker); }\n"),
           "b.c": "static int worker;\nint by_object(void) { return use(worker); }\n"}
    assert "worker" not in _lines_by_target(src, "by_fp_param")
    assert "worker" in _lines_by_target(src, "by_proto")  # a prototype declares the function itself
    assert "worker" not in _lines_by_target(src, "by_object")  # this file's object of that name


def test_value_refs_union_every_definition_of_a_function():
    nodes = _resolve({"a.c": "int start(void) { return spawn(worker_a); }\n",
                      "z.c": "int start(void) { return spawn(worker_z); }\n"})
    assert _by_name(nodes, "Function", "start").properties["_value_refs"] == ["worker_a", "worker_z"]


def test_a_direct_call_in_any_body_makes_the_edge_a_call():
    edges = _edges({"w.c": "int w(void) { return 0; }\n",
                    "a.c": "int start(void) { return spawn(w); }\n",
                    "z.c": "int start(void) { return w(); }\n"})
    res = [e.properties["resolution"] for e in edges if e.rel_type == "CALLS"
           and e.from_key["id"].endswith("/start") and e.to_key["id"].endswith("/w")]
    assert res == ["name"]


def test_every_file_scope_object_shadows_a_function_of_its_name():
    for decl in ("int a, worker;", "static int (*worker)(void);", "int (*worker)[3];"):
        src = {"w.c": "int worker(void) { return 0; }\n",
               "b.c": f"{decl}\nint use_it(void) {{ return use(worker); }}\n"}
        assert "worker" not in _lines_by_target(src, "use_it"), decl


def test_a_pointer_returning_prototype_is_no_object():
    src = {"w.c": "void *worker(void *a) { return a; }\n",
           "b.c": "void *worker(void *);\nint start(void) { return spawn(worker); }\n",
           "c.c": "int start2(void) { void *worker(void *); return spawn(worker); }\n"}
    assert "worker" in _lines_by_target(src, "start") and "worker" in _lines_by_target(src, "start2")


def test_enum_constants_shadow_a_function_of_their_name():
    """`worker` as an enum constant, block-local or file-scope (named or anonymous), is no reference
    to the function `worker`."""
    block = {"a.c": "int worker(void) { return 0; }\n"
                    "int start(void) {\n  enum { worker = 1 };\n  return use(worker);\n}\n"}
    assert "worker" not in _lines_by_target(block, "start")
    for enum in ("enum Mode { worker = 1 };", "enum { worker = 1 };", "typedef enum { worker } mode_t;"):
        files = {"a.c": "int worker(void) { return 0; }\n",
                 "b.c": enum + "\nint start(void) {\n  return use(worker);\n}\n"}
        assert "worker" not in _lines_by_target(files, "start"), enum


def test_a_prototype_only_function_clears_its_value_refs():
    """A function no definition backs carries an explicit null `_value_refs`: one whose definition
    became a prototype must not keep the names it used to hand on (writes merge properties)."""
    raw = [parse_source(b"int worker(void);\nint start(void) { return use(worker); }\n", "a.c")]
    nodes = {i.key["id"].rsplit("/", 1)[-1]: i.properties for i in resolution.resolve(raw, _PROJ)
             if type(i).__name__ == "GraphNode" and i.label == "Function"}
    assert "_value_refs" in nodes["worker"] and nodes["worker"]["_value_refs"] is None
    assert nodes["start"]["_value_refs"] == ["worker"]


def test_a_function_handing_itself_on_references_itself():
    """`register_cb(worker)` inside `worker` keeps its reference edge, as a recursive call keeps its own."""
    got = _lines_by_target({"a.c": "void worker(void) {\n  register_cb(worker);\n}\n"}, "worker")
    assert got.get("worker") == [2], got
