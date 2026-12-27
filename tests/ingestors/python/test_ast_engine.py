"""Offline tests for the stdlib-`ast` engine (file_parser + resolution, no oracle).

Runs the engine over the demo sample source with no FalkorDB and no third-party deps, and
asserts what static analysis honestly can and cannot do: it resolves cross-file EXTENDS +
MRO and an import-bound call, but its types are only `annotated`/`unresolved` (never
`inferred`) and it cannot reach the receiver-typed `conn.execute()` call. The Jedi engine
(test_jedi_engine.py) upgrades exactly those gaps.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.python import resolution
from auryn.ingestors.python.file_parser import parse_module

_SAMPLE = Path(__file__).resolve().parents[3] / "demo" / "python-ingestor" / "sample"
_PROJ = "python://demo"


def test_syntax_error_reports_source_path(caplog):
    module = parse_module("print 'Python 2'\n", "deps/legacy.py")
    assert module.parse_ok is False
    assert "legacy.py, line 1" in caplog.text
    assert "<unknown>" not in caplog.text


def test_syntax_warning_reports_source_path():
    with pytest.warns(SyntaxWarning, match="invalid escape sequence") as caught:
        module = parse_module("pattern = '\\s'\n", "src/patterns.py")
    assert module.parse_ok is True
    assert caught[0].filename == "src/patterns.py"
    assert caught[0].lineno == 1


def test_leading_utf8_bom_is_parsed_not_skipped():
    # Python accepts a leading BOM; ast.parse() on a str rejects it, so a BOM-prefixed file used to
    # be skipped ("invalid non-printable character U+FEFF"). It must now parse normally.
    module = parse_module("\ufeffdef foo():\n    return 1\n", "src/bom.py")
    assert module.parse_ok is True
    assert [f.name for f in module.functions] == ["foo"]


def test_leading_utf8_bom_as_bytes_is_parsed():
    # Real ingests hand parse_module the file's bytes; a UTF-8 BOM (EF BB BF) decodes to a leading
    # U+FEFF and must be handled the same way.
    data = b"\xef\xbb\xbfclass Widget:\n    pass\n"
    module = parse_module(data, "src/bom_bytes.py")
    assert module.parse_ok is True
    assert [c.name for c in module.classes] == ["Widget"]


def _resolve(oracle=None):
    files = sorted(_SAMPLE.rglob("*.py"))
    modules = [parse_module(f.read_bytes(), str(f.relative_to(_SAMPLE))) for f in files]
    return list(resolution.resolve(modules, _PROJ, oracle=oracle))


@pytest.fixture
def items():
    return _resolve()


def _nodes(items):
    return [i for i in items if isinstance(i, GraphNode)]


def _edges_of(items, rel):
    return [i for i in items if isinstance(i, GraphEdge) and i.rel_type == rel]


def _node(items, node_id):
    for n in _nodes(items):
        if n.key["id"] == node_id:
            return n
    raise AssertionError(f"no node {node_id}")


def test_backbone_ids_follow_the_scheme(items):
    ids = {str(n.key["id"]) for n in _nodes(items)}
    assert "python://demo/package/app" in ids
    assert "python://demo/module/app.widget" in ids
    assert "python://demo/module/app.widget.class.widget" in ids
    # method id keys on param NAMES, never types (id-stability rule)
    assert "python://demo/module/app.widget.class.widget.method.render(self)" in ids
    assert "python://demo/module/app.db.func.get_connection()" in ids


def test_cross_file_inheritance_resolves_with_mro(items):
    widget = _node(items, "python://demo/module/app.widget.class.widget")
    assert widget.properties["mro"] == ["app.widget.Widget", "app.models.Entity", "object"]
    extends = _edges_of(items, "EXTENDS")
    assert len(extends) == 1
    assert extends[0].to_key["id"] == "python://demo/module/app.models.class.entity"
    assert extends[0].properties == {"resolution": "resolved", "mro_index": 1}


def test_only_import_bound_calls_resolve_and_never_inferred(items):
    targets = [str(e.to_key["id"]) for e in _edges_of(items, "CALLS")]
    assert "python://demo/module/app.db.func.get_connection()" in targets  # import-bound
    assert not any("execute" in t for t in targets)  # receiver-typed: ast can't reach it
    resolutions = {e.properties["resolution"] for e in _edges_of(items, "CALLS")}
    # ast: project calls are "resolved"; an instantiation is "constructor" (statically bound to the
    # class's __init__); unresolved-but-nameable ones (stdlib/builtin) are "external" placeholders
    # (ADR 0004). Never "inferred" -- that value is the Jedi engine's signal.
    assert resolutions <= {"resolved", "constructor", "external"}
    assert "inferred" not in resolutions


def test_types_are_only_annotated_or_unresolved(items):
    sources = set()
    for n in _nodes(items):
        if n.properties.get("resolved") is False:
            continue  # ADR 0004 placeholders are shallow (no type provenance)
        if n.label in ("Field", "Parameter"):
            sources.add(n.properties["type_source"])
        if n.label in ("Method", "Function"):
            sources.add(n.properties["return_type_source"])
    assert sources <= {"annotated", "unresolved"}
    assert "inferred" not in sources


def test_method_qualified_name_includes_its_class(items):
    render = _node(items, "python://demo/module/app.widget.class.widget.method.render(self)")
    assert render.properties["qualified_name"] == "app.widget.Widget.render"


def test_external_refs_surface_as_placeholder_nodes(items):
    # ADR 0004: stdlib/builtin/third-party references the resolver can name become placeholder
    # nodes (resolved=false + origin), reached by ordinary CALLS/IMPORTS edges -- not dropped.
    render = "python://demo/module/app.widget.class.widget.method.render(self)"
    ext_calls = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
                 if e.from_key["id"] == render and e.properties["resolution"] == "external"}
    assert {"extern://python/json::dumps", "extern://python/builtins::getattr"} <= ext_calls

    dumps = _node(items, "extern://python/json::dumps")
    assert (dumps.label, dumps.properties["resolved"], dumps.properties["origin"]) == ("Function", False, "stdlib")
    assert dumps.properties["linkage_key"] == "extern://python/json::dumps"  # == a real definer's key
    assert _node(items, "extern://python/builtins::getattr").properties["origin"] == "builtin"

    # external imports keep the "came from module B" provenance as placeholder Module nodes
    ext_imports = {str(e.to_key["id"]) for e in _edges_of(items, "IMPORTS")
                   if e.properties["resolution"] == "external"}
    assert {"extern://python/json", "extern://python/fastapi"} <= ext_imports
    assert _node(items, "extern://python/fastapi").properties["origin"] == "external"  # third-party


def test_real_callables_carry_a_linkage_key(items):
    # A real definition's `linkage_key` is the project-independent key a consumer in another repo
    # would compute -- the hinge that lets a later ingest upgrade a placeholder in place.
    get_conn = _node(items, "python://demo/module/app.db.func.get_connection()")
    assert get_conn.properties["linkage_key"] == "extern://python/app.db::get_connection"
    widget = _node(items, "python://demo/module/app.widget.class.widget")
    assert widget.properties["linkage_key"] == "extern://python/app.widget::Widget"


# -- doc comments (shared `doc` property via core.docstrings.leading_comment_from_source) ---


def _module(src: str):
    return parse_module(src.encode(), "m.py")


def test_leading_hash_comment_on_function():
    m = _module(
        "\n".join(
            [
                "# Connect to the database.",
                "# Retries on failure.",
                "def connect():",
                "    return 1",
            ]
        )
    )
    (fn,) = m.functions
    assert fn.doc == "Connect to the database.\nRetries on failure."


def test_leading_comment_sits_above_decorators():
    m = _module(
        "\n".join(
            [
                "# Cache the result.",
                "@lru_cache",
                "@staticmethod",
                "def compute():",
                "    return 2",
            ]
        )
    )
    (fn,) = m.functions
    assert fn.doc == "Cache the result."


def test_class_doc_and_method_doc():
    m = _module(
        "\n".join(
            [
                "# Widget renders things.",
                "class Widget:",
                "    # Draw the widget.",
                "    def draw(self):",
                "        ...",
            ]
        )
    )
    (cls,) = m.classes
    assert cls.doc == "Widget renders things."
    (method,) = cls.methods
    assert method.doc == "Draw the widget."


def test_no_leading_comment_is_empty():
    m = _module("def bare():\n    return 0\n")
    assert m.functions[0].doc == ""


def test_doc_property_reaches_resolution_nodes():
    m = _module(
        "\n".join(
            [
                "# A top-level helper.",
                "def helper():",
                "    ...",
            ]
        )
    )
    nodes = _nodes(list(resolution.resolve([m], "python://demo")))
    fn = next(n for n in nodes if n.label == "Function" and n.properties.get("name") == "helper")
    assert fn.properties["doc"] == "A top-level helper."


@pytest.mark.parametrize("sep", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_non_ast_line_separators_do_not_shift_doc_or_call_code(sep):
    # str.splitlines() treats these characters as line breaks, whereas Python's ast only breaks on
    # \n, \r\n, and \r. Earlier separators must not shift later lines' doc comments or call.code.
    m = _module(
        f'MARKER = "a{sep}b"\n'
        "\n"
        "# Documented after separator.\n"
        "def after():\n"
        "    return 1\n"
        "\n"
        "after()\n"
        "x = 1"
    )
    (fn,) = m.functions
    assert fn.doc == "Documented after separator."
    (call,) = m.calls
    assert (call.line, call.code) == (7, "after()")


def test_form_feed_page_break_and_cr_line_endings():
    m = _module(
        "# Section 1\r"
        "\x0c\r\n"
        "# Class doc.\r\n"
        "class Widget:\r"
        "    # Method doc.\r\n"
        "    def draw(self):\r"
        "        pass\r\n"
        "Widget()"
    )
    (cls,) = m.classes
    assert cls.doc == "Class doc."
    assert cls.methods[0].doc == "Method doc."
    (call,) = m.calls
    assert (call.line, call.code) == (8, "Widget()")


# -- instantiation -> constructor (a call resolving to a project class edges to its __init__) ---


def _calls_from(items, src_id):
    return {
        (e.to_key["id"], e.properties["resolution"])
        for e in _edges_of(items, "CALLS")
        if e.from_key["id"] == src_id
    }


def test_same_module_instantiation_edges_to_constructor():
    m = _module(
        "\n".join(
            [
                "class Service:",
                "    def __init__(self):",
                "        self.ready = True",
                "    def run(self):",
                "        pass",
                "",
                "def boot():",
                "    Service()",  # in-function instantiation
                "",
                "Service()",  # module-level (top-level) instantiation
            ]
        )
    )
    items = list(resolution.resolve([m], "python://demo"))
    init_id = "python://demo/module/m.class.service.method.__init__(self)"
    # both the module node and the function node edge to __init__, tagged `constructor`
    assert (init_id, "constructor") in _calls_from(items, "python://demo/module/m")
    assert (init_id, "constructor") in _calls_from(items, "python://demo/module/m.func.boot()")
    ctor_edge = next(
        e for e in _edges_of(items, "CALLS")
        if e.to_key["id"] == init_id and e.from_key["id"] == "python://demo/module/m"
    )
    assert ctor_edge.properties["receiver_type"] == "Service"


def test_instantiation_without_init_edges_to_the_class_node():
    # A class with no local __init__ has no __init__ method to point at, so the constructor edge
    # targets the CLASS node itself -- the instantiation is still captured for who_calls/impact (#785).
    m = _module("class Bare:\n    def run(self):\n        pass\n\nBare()\n")
    items = list(resolution.resolve([m], "python://demo"))
    ctor = [e for e in _edges_of(items, "CALLS") if e.properties["resolution"] == "constructor"]
    assert len(ctor) == 1
    assert ctor[0].to_label == "Class"
    assert str(ctor[0].to_key["id"]) == "python://demo/module/m.class.bare"
    assert ctor[0].properties["receiver_type"] == "Bare"


def test_inherited_constructor_edges_to_class_node():
    # a subclass that only INHERITS __init__ has no local one -> the constructor edge targets the
    # subclass's Class node (previously no edge at all) (#785)
    m = _module("class Base:\n    def __init__(self):\n        pass\n\nclass Derived(Base):\n    pass\n\nDerived()\n")
    items = list(resolution.resolve([m], "python://demo"))
    ctor = [e for e in _edges_of(items, "CALLS") if e.properties["resolution"] == "constructor"]
    assert [(e.to_label, str(e.to_key["id"])) for e in ctor] == [("Class", "python://demo/module/m.class.derived")]


def test_raise_of_project_exception_edges_to_class_node():
    # `raise Refused(...)` instantiates a project class with no local __init__ -> edge to its Class node (#785)
    m = _module("class Refused(Exception):\n    pass\n\ndef deny():\n    raise Refused('no')\n")
    items = list(resolution.resolve([m], "python://demo"))
    assert ("python://demo/module/m.class.refused", "constructor") in _calls_from(items, "python://demo/module/m.func.deny()")


# -- lambdas & nested functions (#785) -------------------------------------------


def test_lambda_body_calls_attributed_to_enclosing_function():
    # a call inside a lambda (`observe(lambda: helper())`) is anonymous -> attributed to the enclosing
    # function, not dropped (#785)
    m = _module(
        "def helper():\n    return 1\n\n"
        "def observe(fn):\n    return fn()\n\n"
        "def in_lambda():\n    return observe(lambda: helper())\n"
    )
    items = list(resolution.resolve([m], "python://demo"))
    targets = {tid for tid, _ in _calls_from(items, "python://demo/module/m.func.in_lambda()")}
    assert "python://demo/module/m.func.helper()" in targets      # the lambda's helper() isn't lost
    assert "python://demo/module/m.func.observe(fn)" in targets


def test_nested_function_is_a_node_and_its_calls_resolve():
    # a nested `def` is a first-class Function node; its calls originate there (who_calls finds it),
    # not in the enclosing function (#785)
    m = _module(
        "def helper():\n    return 1\n\n"
        "def outer():\n    def tool():\n        return helper()\n    return tool\n"
    )
    items = list(resolution.resolve([m], "python://demo"))
    outer_id = "python://demo/module/m.func.outer()"
    tool_id = "python://demo/module/m.func.outer().func.tool()"
    tool = _node(items, tool_id)
    assert tool.label == "Function"
    assert tool.properties["qualified_name"] == "m.outer.tool"
    assert any(e.from_key["id"] == outer_id and e.to_key["id"] == tool_id
               for e in _edges_of(items, "HAS_NESTED_FUNCTION"))
    assert ("python://demo/module/m.func.helper()", "resolved") in _calls_from(items, tool_id)
    assert "python://demo/module/m.func.helper()" not in {t for t, _ in _calls_from(items, outer_id)}


def test_ast_engine_leaves_nested_sibling_calls_unresolved():
    # The ast FALLBACK does no enclosing-scope resolution (it would risk shadowing false edges): a
    # nested def's call to a SIBLING nested def is left UNRESOLVED (never a WRONG edge) -- the default
    # jedi engine resolves those by inference. A call to a MODULE-level function still resolves.
    m = _module(
        "def helper():\n    return 1\n\n"
        "def outer():\n"
        "    def sibling():\n        return 1\n"
        "    def run():\n        return sibling() + helper()\n"
        "    return run\n"
    )
    items = list(resolution.resolve([m], "python://demo"))
    targets = {t for t, _ in _calls_from(items, "python://demo/module/m.func.outer().func.run()")}
    assert "python://demo/module/m.func.helper()" in targets                      # module fn -> resolved
    assert "python://demo/module/m.func.outer().func.sibling()" not in targets    # sibling -> unresolved


def test_nested_call_shadowed_by_enclosing_def_is_not_bound_to_module():
    # the module has `helper` AND `outer` defines a nested `helper`; a call to `helper()` in a sibling
    # nested def is shadowed by outer's helper -> NOT bound to the module helper (no WRONG edge) (#786 review)
    m = _module(
        "def helper():\n    return 1\n\n"
        "def outer():\n"
        "    def helper():\n        return 2\n"
        "    def run():\n        return helper()\n"
        "    return run\n"
    )
    items = list(resolution.resolve([m], "python://demo"))
    assert "python://demo/module/m.func.helper()" not in {
        t for t, _ in _calls_from(items, "python://demo/module/m.func.outer().func.run()")
    }


def test_lambda_param_shadowing_a_module_function_is_not_an_edge():
    # a lambda arg named like a module function: `lambda helper: helper()` calls the ARG, not the
    # function -> no false CALLS edge (#786 review)
    m = _module("def helper():\n    return 1\n\ndef use():\n    f = lambda helper: helper()\n    return f\n")
    items = list(resolution.resolve([m], "python://demo"))
    assert "python://demo/module/m.func.helper()" not in {
        t for t, _ in _calls_from(items, "python://demo/module/m.func.use()")
    }


def test_lambda_param_receiver_shadowing_an_import_is_not_an_edge():
    # `lambda client: client.send()` calls through the lambda arg, not the imported `client` module
    # (receiver is lambda-bound) -> no false edge (#786 review)
    m = _module("import services as client\n\ndef use():\n    f = lambda client: client.send()\n    return f\n")
    items = list(resolution.resolve([m], "python://demo"))
    assert _calls_from(items, "python://demo/module/m.func.use()") == set()


def test_param_shadows_sibling_function_no_false_edge():
    # `run`'s parameter `helper` shadows the sibling nested `helper` -- the call is the local param, so
    # no false CALLS edge to outer.helper (#786 review)
    m = _module(
        "def outer():\n"
        "    def helper():\n        return 1\n"
        "    def run(helper):\n        return helper()\n"
        "    return run\n"
    )
    items = list(resolution.resolve([m], "python://demo"))
    run_id = "python://demo/module/m.func.outer().func.run(helper)"
    helper_id = "python://demo/module/m.func.outer().func.helper()"
    assert helper_id not in {t for t, _ in _calls_from(items, run_id)}


def test_param_shadows_module_function_no_false_edge():
    # a module-level param shadowing a module function: `f(helper)` calling `helper()` is the param
    m = _module("def helper():\n    return 1\n\ndef f(helper):\n    return helper()\n")
    items = list(resolution.resolve([m], "python://demo"))
    assert "python://demo/module/m.func.helper()" not in {
        t for t, _ in _calls_from(items, "python://demo/module/m.func.f(helper)")
    }


def test_nested_function_carries_file_path_for_impact():
    # nested Function nodes carry file_path so impact's single-containment-hop symbols_in_ranges can
    # reach them directly (#786 review)
    m = _module("def outer():\n    def tool():\n        return 1\n    return tool\n")
    items = list(resolution.resolve([m], "python://demo"))
    tool = _node(items, "python://demo/module/m.func.outer().func.tool()")
    assert tool.properties["file_path"] == "m.py"


def test_a_dotted_import_binds_the_package_not_the_submodule():
    # `import pkg.core` binds `pkg`: `pkg.helper()` is the package's own `helper`. It was looked up
    # under the import's target, so it bound to `pkg.core.helper` -- and `os.getcwd()` after
    # `import os.path` became an `os.path::getcwd` placeholder.
    pkg = parse_module(b"def helper():\n    return 0\n", "pkg/__init__.py")
    core = parse_module(b"def helper():\n    return 1\n\n\ndef only_here():\n    return 2\n", "pkg/core.py")
    main = parse_module(
        b"import os.path\nimport pkg.core\n\n\ndef t():\n    pkg.helper()\n    pkg.only_here()\n    os.getcwd()\n",
        "main.py",
    )
    items = list(resolution.resolve([pkg, core, main], "python://demo"))
    assert _calls_from(items, "python://demo/module/main.func.t()") == {
        ("python://demo/package/pkg.func.helper()", "resolved"),
        ("extern://python/os::getcwd", "external"),
    }
    # `import pkg.core as pkg` binds the submodule itself, under the package's name
    aliased = parse_module(b"import pkg.core as pkg\n\n\ndef t():\n    pkg.helper()\n", "aliased.py")
    items = list(resolution.resolve([pkg, core, aliased], "python://demo"))
    assert _calls_from(items, "python://demo/module/aliased.func.t()") == {
        ("python://demo/module/pkg.core.func.helper()", "resolved"),
    }


def test_import_bound_instantiation_resolves_to_constructor():
    svc = parse_module(b"class Service:\n    def __init__(self, x):\n        self.x = x\n", "svc.py")
    main = parse_module(b"from svc import Service\n\nService(1)\n", "main.py")
    items = list(resolution.resolve([svc, main], "python://demo"))
    init_id = "python://demo/module/svc.class.service.method.__init__(self,x)"
    assert (init_id, "constructor") in _calls_from(items, "python://demo/module/main")


# -- scope-correct call extraction: a scope owns only the calls its own code makes --------------


def test_decorator_call_is_not_attributed_to_the_decorated_function():
    # `@deco()` executes in the enclosing scope at def time -- the decorated function does NOT
    # "call" its decorator. (Regression: ast.walk used to sweep the decorator_list into _calls.)
    m = _module("def deco(f):\n    return f\n\n@deco()\ndef handler():\n    pass\n")
    items = list(resolution.resolve([m], "python://demo"))
    assert _calls_from(items, "python://demo/module/m.func.handler()") == set()


def test_nested_def_body_calls_do_not_fold_into_the_enclosing_function():
    # A call inside a nested def runs when the nested def runs -- it is NOT a call of the outer
    # function. (Regression: ast.walk used to fold the inner body's calls onto the enclosing def.)
    m = _module(
        "def target():\n    pass\n\ndef outer():\n    def inner():\n        target()\n    return inner\n"
    )
    items = list(resolution.resolve([m], "python://demo"))
    assert _calls_from(items, "python://demo/module/m.func.outer()") == set()


def test_local_names_are_the_names_a_body_binds_itself():
    # What the jedi engine's fallback must not bind through (see resolution._resolve_call): every
    # way a body binds a name, an `import` in it included -- but not its parameters (kept apart),
    # a nested scope's own names, or a name it only reads. A nested def's defaults and decorators
    # run in this body, and so do a class's bases and a lambda's body (its calls count as this
    # body's). A `del` target is a local too.
    m = _module(
        "def f(param, items):\n"
        "    a = b, (c, *d) = param\n"
        "    for e in items:\n"
        "        pass\n"
        "    with open(a) as g:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except ValueError as h:\n"
        "        pass\n"
        "    if (i := len(items)):\n"
        "        pass\n"
        "    match param:\n"
        "        case [j, *k]:\n"
        "            pass\n"
        "        case {'key': 1, **l}:\n"
        "            pass\n"
        "    m = [n for n in items]\n"
        "    def nested(inner_param):\n"
        "        inner_local = 1\n"
        "    class Local:\n"
        "        attr = 1\n"
        "    import json\n"
        "    from os import path as p, sep\n"
        "    print(unbound)\n"
        "    def with_default(x=(q := make())):\n"
        "        pass\n"
        "    @(r := deco)\n"
        "    def decorated():\n"
        "        pass\n"
        "    run(lambda: (s := make()))\n"
        "    del t\n"
        "    class Sub((u := make()), metaclass=(v := Meta)):\n"
        "        pass\n"
    )
    assert set(m.functions[0].local_names) == (
        set("abcdeghijklmnpqrstuv") | {"nested", "Local", "json", "sep", "with_default", "decorated", "Sub"}
    )


def test_module_local_names_are_only_what_the_top_level_code_rebinds():
    # At module scope a def, a class and an import are the module's own names -- what a top-level
    # call resolves to. Only a rebinding shadows one: `db = make()` after `from pkg import db`, or
    # a second def / class / import under a name one of them already took. A class's bases run
    # here too. A module-level `del` only ends a name (`del _os` once it's used): not a rebinding.
    # A def that declares a name `global`, at any depth, rebinds it when it runs.
    m = _module(
        "import json\n"
        "import os.path\n"
        "import os\n"  # `os` again, and the same package: not a rebinding
        "import yaml as yaml\n"
        "import yaml\n"  # the same module under the same name: not a rebinding
        "from pkg import db\n"
        "from lib import fetch, cached, Base\n"
        "\n"
        "def helper():\n"
        "    local = 1\n"
        "\n"
        "class K:\n"
        "    attr = 1\n"
        "\n"
        "db = make()\n"
        "json: object\n"  # declares, doesn't bind: not a rebinding
        "for i in range(3):\n"
        "    helper()\n"
        "\n"
        "def fetch():\n"
        "    pass\n"
        "\n"
        "try:\n"
        "    from otherlib import cached\n"
        "except ImportError:\n"
        "    class Base:\n"
        "        pass\n"
        "\n"
        "class Sub((w := make())):\n"
        "    pass\n"
        "\n"
        "del K\n"
        "\n"
        "def init(make):\n"
        "    def inner():\n"
        "        global conf\n"
        "        conf = make()\n"
        "    inner()\n"
    )
    assert m.local_names == ["Base", "cached", "conf", "db", "fetch", "i", "w"]


@pytest.mark.parametrize("mode", ["full", "streaming", "incremental"])
def test_root_initializer_has_a_package_node(mode):
    texts = {
        "__init__.py": "from .helper import work\n\ndef exported():\n    return work()\n\nwork()\n",
        "helper.py": "def work():\n    return 1\n",
    }

    def load(path, _blob):
        return parse_module(texts[path], path)

    modules = [load(path, None) for path in texts]
    if mode == "incremental":
        items = list(resolution.resolve_incremental(
            modules[:1], _PROJ, resolution.GraphIndex(
                module_dotteds={"helper"},
                callable_by_qname={"helper.work": (f"{_PROJ}/module/helper.func.work()", "Function")},
            ),
        ))
    elif mode == "streaming":
        plan = resolution.build_plan([(path, None) for path in texts], load, _PROJ)
        items = list(resolution.emit_streaming(plan, load, _PROJ))
    else:
        items = list(resolution.resolve(modules, _PROJ))

    root = f"{_PROJ}/package/"
    package = _node(items, root)
    assert package.label == "Package"
    assert package.properties["file_path"] == "__init__.py"
    assert not package.properties.get("linkage_key")
    assert any(e.from_key["id"] == _PROJ and e.to_key["id"] == root
               for e in _edges_of(items, "HAS_PACKAGE"))
    for rel, target in [
        ("HAS_FUNCTION", f"{root}.func.exported()"),
        ("IMPORTS", f"{_PROJ}/module/helper"),
        ("CALLS", f"{_PROJ}/module/helper.func.work()"),
    ]:
        assert any(e.from_key["id"] == root and e.to_key["id"] == target
                   for e in _edges_of(items, rel))


@pytest.mark.parametrize("mode", ["full", "streaming", "incremental"])
def test_import_from_the_root_initializer_binds_to_its_symbols(mode):
    """`from . import exported` against a root `__init__.py` names `.exported` (the root package's
    dotted path is empty): the call binds to it and the import edges to the root Package, rather
    than the call being dropped and the import pointing at a placeholder module `exported`."""
    texts = {
        "__init__.py": "def exported():\n    return 1\n",
        "caller.py": "from . import exported\n\ndef call_root():\n    return exported()\n",
    }

    def load(path, _blob):
        return parse_module(texts[path], path)

    root = f"{_PROJ}/package/"
    exported = f"{root}.func.exported()"
    if mode == "incremental":
        items = list(resolution.resolve_incremental(
            [load("caller.py", None)], _PROJ, resolution.GraphIndex(
                packages={""}, module_dotteds={""},
                callable_by_qname={".exported": (exported, "Function")},
            ),
        ))
    elif mode == "streaming":
        plan = resolution.build_plan([(path, None) for path in texts], load, _PROJ)
        items = list(resolution.emit_streaming(plan, load, _PROJ))
    else:
        items = list(resolution.resolve([load(path, None) for path in texts], _PROJ))

    caller = f"{_PROJ}/module/caller"
    assert [(e.from_key["id"], e.to_key["id"]) for e in _edges_of(items, "CALLS")] == [
        (f"{caller}.func.call_root()", exported),
    ]
    assert [(e.from_key["id"], e.to_key["id"]) for e in _edges_of(items, "IMPORTS")] == [(caller, root)]
    assert not [n for n in _nodes(items) if n.key["id"].startswith("extern://")]


@pytest.mark.parametrize("mode", ["full", "streaming", "incremental"])
def test_root_member_import_prefers_the_root_definition_over_a_same_named_module(mode):
    """`from . import exported` binds the root package's `exported` even when `exported.py` exists
    (Python looks up the package attribute before the submodule), while `from . import helper`
    names module `helper` -- and still depends on the root Package, so an incremental resync that
    makes the root define `helper` re-emits this importer."""
    texts = {
        "__init__.py": "def exported():\n    return 1\n",
        "exported.py": "def other():\n    return 2\n",
        "helper.py": "def work():\n    return 3\n",
        "caller.py": "from . import exported, helper\n\ndef call_root():\n    exported()\n    helper.work()\n",
    }

    def load(path, _blob):
        return parse_module(texts[path], path)

    root = f"{_PROJ}/package/"
    exported = f"{root}.func.exported()"
    work = f"{_PROJ}/module/helper.func.work()"
    if mode == "incremental":
        items = list(resolution.resolve_incremental(
            [load("caller.py", None)], _PROJ, resolution.GraphIndex(
                packages={""}, module_dotteds={"exported", "helper"},
                callable_by_qname={".exported": (exported, "Function"), "helper.work": (work, "Function")},
            ),
        ))
    elif mode == "streaming":
        plan = resolution.build_plan([(path, None) for path in texts], load, _PROJ)
        items = list(resolution.emit_streaming(plan, load, _PROJ))
    else:
        items = list(resolution.resolve([load(path, None) for path in texts], _PROJ))

    caller = f"{_PROJ}/module/caller"
    assert sorted((e.from_key["id"], e.to_key["id"]) for e in _edges_of(items, "CALLS")) == sorted([
        (f"{caller}.func.call_root()", exported),
        (f"{caller}.func.call_root()", work),
    ])
    assert sorted(e.to_key["id"] for e in _edges_of(items, "IMPORTS") if e.from_key["id"] == caller) == [
        f"{_PROJ}/module/helper", root,
    ]


class _NoAnswerOracle:
    """An oracle that binds nothing -- what Jedi answers for imports it can't follow -- so every call
    takes the jedi engine's ast fallback."""

    def infer_type(self, module_path, line, col):
        return None

    def resolve_call(self, module_path, line, col):
        return None


def test_jedi_fallback_prefers_a_root_reexport_over_a_same_named_module():
    """`from .helper import helper` in the root `__init__.py` makes `from . import helper` bind the
    function (the package attribute wins over the submodule); the ast engine leaves it unbound
    (it follows no re-exports), and either way the import depends on the root Package."""
    texts = {
        "__init__.py": "from .helper import helper\n",
        "helper.py": "def helper():\n    return 1\n",
        "caller.py": "from . import helper\n\ndef call_root():\n    return helper()\n",
    }
    modules = [parse_module(text, path) for path, text in texts.items()]
    caller = f"{_PROJ}/module/caller"
    for oracle, expected in [(_NoAnswerOracle(), [f"{_PROJ}/module/helper.func.helper()"]), (None, [])]:
        items = list(resolution.resolve(modules, _PROJ, oracle=oracle))
        assert [e.to_key["id"] for e in _edges_of(items, "CALLS")] == expected
        # The root Package, and module `helper` too: the import binds the root's re-export (in the
        # jedi fallback) but `_root_member_import` decides the target from the definition tables an
        # incremental resync seeds, not the root's re-export table, so incremental == full holds.
        assert {e.to_key["id"] for e in _edges_of(items, "IMPORTS") if e.from_key["id"] == caller} == {
            f"{_PROJ}/package/", f"{_PROJ}/module/helper"}


_GUARDED = """\
import os
from typing import TYPE_CHECKING


def helper():
    return 1


if not os.environ.get("SERVER_MODE"):
    def test_guarded():
        return helper()
elif os.name == "nt":
    def test_elif():
        return helper()
else:
    def test_else():
        pass

try:
    class Tried:
        if True:
            def method_in_if(self):
                return helper()
        with open(os.devnull):
            class Inner:
                pass
except ImportError:
    def fallback():
        pass
else:
    def no_error():
        pass
finally:
    def last():
        pass

with open(os.devnull):
    async def in_with():
        pass

match os.name:
    case "posix":
        def on_posix():
            pass
    case _:
        def elsewhere():
            pass

if TYPE_CHECKING:
    def typing_only():
        pass


def outer():
    if True:
        def nested():
            pass
    return nested()


test_guarded()
"""


def test_defs_in_module_and_class_level_blocks_are_collected():
    m = _module(_GUARDED)
    assert [f.name for f in m.functions] == ["helper", "test_guarded", "test_elif", "test_else", "fallback",
                                             "no_error", "last", "in_with", "on_posix", "elsewhere", "outer"]
    (tried,) = m.classes
    assert [x.name for x in tried.methods] == ["method_in_if"] and [c.name for c in tried.nested] == ["Inner"]
    # a def's own body is its nested defs', never the module's
    assert [n.name for n in m.functions[-1].nested] == ["nested"]
    items = list(resolution.resolve([m], "python://demo"))
    helper = "python://demo/module/m.func.helper()"
    assert (helper, "resolved") in _calls_from(items, "python://demo/module/m.func.test_guarded()")
    assert (helper, "resolved") in _calls_from(items, "python://demo/module/m.class.tried.method.method_in_if(self)")
    # module code calling a guarded def reaches its node
    assert ("python://demo/module/m.func.test_guarded()", "resolved") in _calls_from(items, "python://demo/module/m")


def test_a_def_on_both_branches_is_one_node_like_two_top_level_defs():
    two_branches = _module("import os\nif os.name:\n    def f(x):\n        return 1\nelse:\n    def f(x):\n        return 2\n")
    top_level = _module("def f(x):\n    return 1\n\n\ndef f(x):\n    return 2\n")

    def fs(m):
        return [n.key["id"] for n in _nodes(resolution.resolve([m], "python://demo")) if n.key["id"].endswith(".f(x)")]
    assert fs(two_branches) == fs(top_level) and len(set(fs(two_branches))) == 1
