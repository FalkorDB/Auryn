"""A project function named as a value (a table entry, a callback argument, `return fn`) is called by
the scope handing it on: a CALLS edge with `resolution: "reference"`, as for C.

Offline: both engines over in-memory or tmp_path sources, no FalkorDB. The incremental side is in
tests/ingestors/test_python_incremental_equivalence.py and tests/sync/test_delta_differential.py."""

from __future__ import annotations

import pytest

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.incremental_scoped import RESOLUTION_REFS
from auryn.ingestors.python import ids, resolution
from auryn.ingestors.python.file_parser import parse_module
from auryn.ingestors.python.jedi_engine import JediOracle, build_precomputed_oracle

_PROJ = "python://demo"


def _short(node_id) -> str:
    return str(node_id).replace(f"{_PROJ}/module/", "").replace(f"{_PROJ}/package/", "")


def _resolve(files, tmp_path=None, engine="ast"):
    modules = [parse_module(src, path, ids.package_dirs_from_paths(files)) for path, src in sorted(files.items())]
    if engine == "ast":
        return list(resolution.resolve(modules, _PROJ))
    for path, src in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(src)
    oracle = (JediOracle(str(tmp_path), modules) if engine == "inline"
              else build_precomputed_oracle(str(tmp_path), modules, workers=1))
    return list(resolution.resolve(modules, _PROJ, oracle=oracle))


def _calls(items, caller):
    """{callee: (resolution, lines)} for one caller, ids without the project prefix."""
    return {_short(e.to_key["id"]): (e.properties["resolution"], e.properties["lines"]) for e in items
            if isinstance(e, GraphEdge) and e.rel_type == "CALLS" and _short(e.from_key["id"]) == caller}


def _refs(items, caller):
    return {callee: lines for callee, (res, lines) in _calls(items, caller).items() if res == "reference"}


# -- which positions hand a function on (the parser, shared by both engines) -----------------------

_HANDED_ON = [
    "run(fn)", "run(cb=fn)", "run(*[fn])", "functools.partial(fn, 1)", "x = [fn, 1]", "x = (1, (fn,))", "x = {fn}",
    "x = {'k': fn}", "x = {fn: 'k'}", "x = fn", "x: object = fn", "x += [fn]", "o.attr = fn", "o['k'] = fn",
    "run(x := fn)", "return fn", "yield fn", "return fn if o else None", "return o or fn", "return [o] + [fn]",
    "for f in (fn,):\n        f()", "{'k': fn}[o]()", "{'k': fn}.get(o)()", "run(lambda: fn)",
    "run(lambda cb=fn: cb())", "return [fn for _ in o]", "return {k: fn for k in o}", "with o(fn):\n        pass",
    "return [fn]", "for f in [fn, o]:\n        f()", "return not o([fn])", "return f'{o(fn)}'", "return f'{o([fn])}'",
    "return o and fn", "return o and o or fn",
]
_NOT_HANDED_ON = [
    "if fn:\n        pass", "return fn is o", "return o in (fn, None)", "x = o[fn]", "x = o[fn, 1]", "x: fn = 1",
    "x: o[[fn], fn] = 1", "return fn.__name__", "return f'{fn}'", "del o[fn]", "fn", "return not fn",
    "return o if fn else None", "x = '%s' % fn", "return o - fn", "run(fn * 2)",
    "return fn and o", "return o and fn and o", "x = fn and [o]",
    "if [fn]:\n        pass", "while [fn]:\n        break", "assert [fn]", "assert o, [fn]", "[fn]", "(fn, o)",
    "return o if [fn] else None",
    "return not [fn]", "return not {'k': fn}", "return not [[fn], o]", "return not (o or [fn])",
    "return f'{[fn]}'", "return f'{(o, {fn})}'", "return f'{o:{[fn]}}'",
]


@pytest.mark.parametrize("statement", _HANDED_ON)
def test_a_function_used_as_a_value_is_called_by_the_one_handing_it_on(statement):
    items = _resolve({"m.py": f"def fn():\n    pass\n\n\ndef go(o):\n    {statement}\n"})
    assert _refs(items, "m.func.go(o)") == {"m.func.fn()": [6]}


@pytest.mark.parametrize("statement", _NOT_HANDED_ON)
def test_a_function_only_looked_at_is_not_handed_on(statement):
    items = _resolve({"m.py": f"def fn():\n    pass\n\n\ndef go(o):\n    {statement}\n"})
    assert _refs(items, "m.func.go(o)") == {}


@pytest.mark.parametrize("statement", [
    "lib.fn, lib.g = o, o", "for lib.fn, x in o:\n        pass", "with o as (lib.fn, x):\n        pass", "del (lib.fn, x)",
])
def test_an_attribute_written_or_deleted_is_not_handed_on(statement):
    items = _resolve({"lib.py": "def fn():\n    pass\n\n\ndef g():\n    pass\n",
                      "m.py": f"import lib\n\n\ndef go(o, x):\n    {statement}\n"})
    assert _refs(items, "m.func.go(o,x)") == {}


def test_an_http_module_keeps_its_references():
    # `import requests` switches the collector to its position-aware assignment branch
    items = _resolve({"m.py": "import requests\n\n\ndef fn():\n    pass\n\n\ndef go():\n    x = fn\n"})
    assert _refs(items, "m.func.go()") == {"m.func.fn()": [9]}


@pytest.mark.parametrize("source", [
    "class A:\n    actions = [fn]\n", "@o(on_error=fn)\ndef go():\n    pass\n", "def go(db=o(fn)):\n    pass\n",
    "TABLE = [fn]\nxs = [fn for fn in ()]\n",
], ids=["class_body", "decorator_argument", "default", "module_level_comprehension_target"])
def test_a_function_named_as_a_value_is_missed_here_for_now(source):
    items = _resolve({"m.py": f"def fn():\n    pass\n\n\n{source}"})
    if not [e for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS"]:
        pytest.xfail("see `Functions handed on as values` in the ingestor's LIMITATIONS.md")


# -- one edge per pair, from the scope that names the function ------------------------------------


def test_a_module_level_table_calls_its_entries_with_their_code():
    items = _resolve({"m.py": "def put():\n    pass\n\n\ndef get():\n    pass\n\n\n"
                              "TABLE = {\n    'put': put,\n    'get': get,\n}\n"})
    assert _refs(items, "m") == {"m.func.put()": [10], "m.func.get()": [11]}
    edge = next(e for e in items if isinstance(e, GraphEdge) and e.properties and e.properties.get("lines") == [10])
    assert (edge.from_label, edge.properties["site_code"]) == ("Module", ["10:'put': put,"])


def test_a_direct_call_wins_the_shared_edge_and_keeps_its_own_lines():
    items = _resolve({"m.py": "def fn():\n    pass\n\n\ndef go(run):\n    run(fn)\n    fn()\n    return fn\n\n\n"
                              "def hand(run):\n    run(fn)\n    return fn\n"})
    assert _calls(items, "m.func.go(run)") == {"m.func.fn()": ("resolved", [7])}
    assert _calls(items, "m.func.hand(run)") == {"m.func.fn()": ("reference", [12, 13])}


# -- names that aren't a project function ----------------------------------------------------------


@pytest.mark.parametrize("engine", ["ast", "inline"])
def test_other_values_add_no_edge_and_no_placeholder(tmp_path, engine):
    items = _resolve({"m.py": "import json\nfrom missing_lib import remote\n\nLIMIT = 3\n\n\nclass Box:\n"
                              "    def __init__(self):\n        pass\n\n\n"
                              "def go(run):\n    return [run, Box, LIMIT, len, json.dumps, json, remote, nowhere]\n"},
                     tmp_path, engine)
    assert _calls(items, "m.func.go(run)") == {}
    assert not [n for n in items if isinstance(n, GraphNode) and "::" in str(n.key["id"])]
    go = next(n for n in items if isinstance(n, GraphNode) and n.properties.get("name") == "go")
    assert go.properties["unresolved_calls"] == []


_SHADOWED = {
    "parameter": "def go(run, fn):\n    run(fn)\n",
    "type_parameter": "def go[fn](run):\n    run(fn)\n",
    "variable": "def go(run):\n    fn = 1\n    run(fn)\n",
    "loop_target": "def go(run):\n    for fn in run():\n        run(fn)\n",
    "comprehension": "def go(run):\n    return [fn for fn in run()]\n",
    "case_sequence": "def go(run):\n    match run():\n        case [fn]:\n            run(fn)\n",
    "case_star": "def go(run):\n    match run():\n        case [*fn]:\n            run(fn)\n",
    "case_mapping": "def go(run):\n    match run():\n        case {'k': 1, **fn}:\n            run(fn)\n",
    "case_as": "def go(run):\n    match run():\n        case int() as fn:\n            run(fn)\n",
    "with": "def go(run):\n    with run() as fn:\n        run(fn)\n",
    "except": "def go(run):\n    try:\n        run()\n    except ValueError as fn:\n        run(fn)\n",
    "lambda": "def go(run):\n    run(lambda fn: run(fn))\n",
    "body_import": "def go(run):\n    from missing_lib import fn\n    run(fn)\n",
    "enclosing_parameter": "def outer(fn):\n    def go(run):\n        run(fn)\n",
    "enclosing_variable": "def outer(run):\n    fn = run()\n\n    def go():\n        run(fn)\n",
    "with_in_an_http_module": "import requests\n\n\ndef go(run):\n    with run() as (fn, x):\n        run(fn)\n",
    "module_rebinding": "fn = 1\n\n\ndef go(run):\n    run(fn)\n",
    "global": "def go(run):\n    run(fn)\n\n\ndef init():\n    global fn\n    fn = 1\n",
    "comprehension_walrus": "def go(run):\n    [(fn := x) for x in run()]\n    run(fn)\n",
    "def_then_variable": "def fn():\n    pass\n\n\nfn = 1\n\n\ndef go(run):\n    run(fn)\n",
}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
@pytest.mark.parametrize("case", sorted(_SHADOWED))
def test_a_shadowed_name_is_no_reference(tmp_path, case, engine):
    items = _resolve({"m.py": f"def fn():\n    pass\n\n\n{_SHADOWED[case]}"}, tmp_path, engine)
    assert "m.func.fn()" not in {c for n in items if isinstance(n, GraphNode) for c in _refs(items, _short(n.key["id"]))}


# a name bound elsewhere, or not at all, hides nothing here -> the lines `fn` is handed on at
_NOT_SHADOWED = {
    "deleted_after_use": ("TABLE = [fn]\ndel fn\n", "m", 5),
    "bare_annotation": ("TABLE = [fn]\nfn: object\n", "m", 5),
    "comprehension_target": ("def go(run, xs):\n    run(fn)\n    return [fn for fn in xs]\n", "m.func.go(run,xs)", 6),
    "first_iterable": ("def go():\n    return [\n        fn\n        for fn in (fn,)\n    ]\n", "m.func.go()", 8),
    "lambda_walrus": ("def go(run):\n    run(lambda: (fn := 1) and run(fn))\n    run(fn)\n", "m.func.go(run)", 7),
}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
@pytest.mark.parametrize("case", sorted(_NOT_SHADOWED))
def test_a_binding_that_does_not_reach_the_name_keeps_the_reference(tmp_path, case, engine):
    source, caller, line = _NOT_SHADOWED[case]
    items = _resolve({"m.py": f"def fn():\n    pass\n\n\n{source}"}, tmp_path, engine)
    assert _refs(items, caller) == {"m.func.fn()": [line]}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
def test_a_nested_def_is_no_attribute_of_its_function(tmp_path, engine):
    items = _resolve({"lib.py": "def fn():\n    def cache():\n        pass\n",
                      "m.py": "from lib import fn\n\n\ndef go():\n    return fn.cache\n"}, tmp_path, engine)
    assert _refs(items, "m.func.go()") == {}


# -- names from other modules ----------------------------------------------------------------------

_LIB = {
    "pkg/__init__.py": "from .lib import exported\n",
    "pkg/lib.py": "def fn():\n    pass\n\n\ndef exported():\n    pass\n",
}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
def test_imported_functions_bind_to_their_definition(tmp_path, engine):
    items = _resolve({**_LIB, "use.py": "import pkg.lib as aliased\nfrom pkg import lib\nfrom pkg.lib import fn\n"
                                        "from pkg.lib import fn as renamed\n\n\n"
                                        "def go():\n    return [\n        fn,\n        renamed,\n        lib.fn,\n"
                                        "        aliased.fn,\n    ]\n"}, tmp_path, engine)
    assert _calls(items, "use.func.go()") == {"pkg.lib.func.fn()": ("reference", [9, 10, 11, 12])}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_the_deep_pass_follows_a_reexport_and_an_import_in_the_body(tmp_path, engine):
    items = _resolve({**_LIB, "use.py": "from pkg import exported\n\n\ndef go(run):\n    from pkg.lib import fn as f\n"
                                        "    run(exported, f)\n"}, tmp_path, engine)
    assert _refs(items, "use.func.go(run)") == {"pkg.lib.func.exported()": [6], "pkg.lib.func.fn()": [6]}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_the_deep_pass_follows_the_name_a_module_gives_a_function(tmp_path, engine):
    items = _resolve({"pkg/__init__.py": "from .lib import fn as public\n",
                      "pkg/lib.py": "def fn():\n    pass\n\n\nexported = fn\n",
                      "use.py": "import pkg\nfrom pkg import lib\n\n\ndef go(run):\n    run(pkg.public)\n"
                                "    run(lib.exported)\n"}, tmp_path, engine)
    assert _refs(items, "use.func.go(run)") == {"pkg.lib.func.fn()": [6, 7]}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_function_binding_again_what_the_module_rebinds_is_followed(tmp_path, engine):
    items = _resolve({**_LIB, "use.py": "fn = 1\nwork = 2\n\n\ndef go(run):\n    from pkg.lib import fn\n\n"
                                        "    def work(): pass\n    run(fn, work)\n"}, tmp_path, engine)
    assert _refs(items, "use.func.go(run)") == {"pkg.lib.func.fn()": [9], "use.func.go(run).func.work()": [9]}


_GLOBAL_BINDS = {
    "assignment": "fn = 1", "augmented": "fn += 1", "loop_target": "for fn in run():\n        pass",
    "with": "with run() as fn:\n        pass", "walrus": "run(fn := 1)", "import": "from missing_lib import fn",
    "except": "try:\n        run()\n    except ValueError as fn:\n        pass", "def": "def fn(): pass",
    "class": "class fn: pass", "del": "del fn",
}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
def test_a_global_a_function_only_reads_is_no_rebinding(tmp_path, engine):
    items = _resolve({"m.py": "def fn():\n    pass\n\n\ndef go():\n    global fn\n    return fn\n\n\nTABLE = [fn]\n"},
                     tmp_path, engine)
    assert _refs(items, "m.func.go()") == {"m.func.fn()": [7]}
    assert _refs(items, "m") == {"m.func.fn()": [10]}


@pytest.mark.parametrize("case", sorted(_GLOBAL_BINDS))
def test_a_global_a_function_binds_is_a_rebinding(case):
    items = _resolve({"m.py": f"def fn():\n    pass\n\n\ndef init(run):\n    global fn\n    {_GLOBAL_BINDS[case]}\n\n\n"
                              "TABLE = [fn]\n"})
    assert _refs(items, "m") == {}


# -- a function its own module rebinds -------------------------------------------------------------

_REBOUND = {"definer.py": "def work():\n    pass\n\n\nwork = 5\n"}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
@pytest.mark.parametrize("files", [
    {"use.py": "from definer import work\nTABLE = [work]\n"},
    {"use.py": "import definer\nTABLE = [definer.work]\n"},
    {"pkg/__init__.py": "from definer import work\n", "use.py": "from pkg import work\nTABLE = [work]\n"},
    {"use.py": "from definer import work\n\n\ndef go():\n    return work\n"},
], ids=["from_import", "module_attribute", "reexport", "in_a_function"])
def test_a_function_its_own_module_rebinds_is_not_handed_on(tmp_path, files, engine):
    items = _resolve({**_REBOUND, **files}, tmp_path, engine)
    assert not [e for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS"]


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
@pytest.mark.parametrize("rewrap", [
    "work = deco(work)", "work = deco(work, 1)", "alias = work = deco(work)", "work = deco(deco(work))",
    "work = deco(fn=work)", "work: object = deco(work)",
])
def test_a_function_its_own_module_wraps_again_is_still_handed_on(tmp_path, rewrap, engine):
    definer = f"def deco(fn, n=0):\n    return fn\n\n\ndef work():\n    pass\n\n\n{rewrap}\n"
    items = _resolve({"definer.py": definer, "use.py": "from definer import work\nTABLE = [work]\n"}, tmp_path, engine)
    assert _refs(items, "use") == {"definer.func.work()": [2]}
    assert _refs(items, "definer") == {"definer.func.work()": [9]}


def test_a_function_wrapped_again_through_a_global_is_still_handed_on():
    definer = "def work():\n    pass\n\n\ndef install(traced):\n    global work\n    work = traced(work)\n"
    items = _resolve({"definer.py": definer, "use.py": "from definer import work\nTABLE = [work]\n"})
    assert _refs(items, "use") == {"definer.func.work()": [2]}
    assert _refs(items, "definer.func.install(traced)") == {"definer.func.work()": [7]}


@pytest.mark.parametrize("rebind", ["work = work()", "work = deco(work())", "work = deco(1)", "work = [work]"])
def test_a_function_replaced_by_a_value_is_not_handed_on(rebind):
    definer = f"def deco(fn):\n    return fn\n\n\ndef work():\n    pass\n\n\n{rebind}\n"
    items = _resolve({"definer.py": definer, "use.py": "from definer import work\nTABLE = [work]\n"})
    assert _refs(items, "use") == {}


def test_a_direct_call_of_a_function_its_module_rebinds_keeps_its_edge():
    items = _resolve({**_REBOUND, "use.py": "from definer import work\nwork()\n"})
    assert _calls(items, "use") == {"definer.func.work()": ("resolved", [2])}


# -- methods: the deep pass infers the receiver ----------------------------------------------------

_STORE = '''import functools


class Base:
    def inherited(self): pass

    @classmethod
    def build(cls): pass

    @staticmethod
    def helper(): pass


class Store(Base):
    handler = None

    def own(self): pass

    @property
    def size(self): pass

    @functools.cached_property
    def total(self): pass

    def bound(self):
        return [self.own, self.inherited, self.size, self.total, self.handler]

    @classmethod
    def by_class(cls):
        return [cls.build, Store.own, Base.helper]


def outside(store: Store, unknown):
    return [store.own, unknown.own, Store().own, store.size]


class Other:
    def size(self): pass
'''
_OWN, _BASE = "m.class.store.method.own(self)", "m.class.base.method."


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_method_handed_on_binds_but_a_property_reads_as_its_result(tmp_path, engine):
    items = _resolve({"m.py": _STORE}, tmp_path, engine)
    assert _calls(items, "m.class.store.method.bound(self)") == {
        _OWN: ("reference", [26]), f"{_BASE}inherited(self)": ("reference", [26])}
    assert _calls(items, "m.class.store.method.by_class(cls)") == {
        f"{_BASE}build(cls)": ("reference", [30]), _OWN: ("reference", [30]), f"{_BASE}helper()": ("reference", [30])}
    assert _refs(items, "m.func.outside(store,unknown)") == {_OWN: [34]}
    edge = next(e for e in items if isinstance(e, GraphEdge) and _short(e.to_key["id"]) == _OWN and e.rel_type == "CALLS")
    assert edge.properties["receiver_type"] == "Store"


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_decorators_arguments_do_not_make_a_property(tmp_path, engine):
    items = _resolve({"m.py": "def route(path):\n    return lambda f: f\n\n\nclass View:\n    @route('/property/list')\n"
                              "    def listing(self): pass\n\n    def go(self, run):\n        run(self.listing)\n"},
                     tmp_path, engine)
    assert _refs(items, "m.class.view.method.go(self,run)") == {"m.class.view.method.listing(self)": [10]}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
@pytest.mark.parametrize("decorator,is_property", [
    ("log_property_access", False), ("property_setter_hook", False), ("cached_property", True),
    ("hybrid_property", True), ("abc.abstractproperty", True), ("classproperty", True),
    ("cached_property_with_ttl(ttl=5)", True), ("threaded_cached_property_with_ttl(ttl=5)", True),
])
def test_only_a_decorator_named_a_property_makes_one(tmp_path, decorator, is_property, engine):
    items = _resolve({"m.py": f"class View:\n    @{decorator}\n    def close(self): pass\n\n"
                              "    def go(self, run):\n        run(self.close)\n"}, tmp_path, engine)
    expected = {} if is_property else {"m.class.view.method.close(self)": [6]}
    assert _refs(items, "m.class.view.method.go(self,run)") == expected


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_method_replacing_a_property_is_handed_on(tmp_path, engine):
    items = _resolve({"m.py": "class View:\n    @property\n    def close(self): pass\n\n    def close(self): pass\n\n"
                              "    def go(self, run):\n        run(self.close)\n"}, tmp_path, engine)
    assert _refs(items, "m.class.view.method.go(self,run)") == {"m.class.view.method.close(self)": [8]}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
@pytest.mark.parametrize("after,handed_on", [
    ("close = 1", False), ("close: int = 1", False), ("close: object", True),  # an annotation alone assigns nothing
])
def test_a_method_the_class_body_then_assigns_is_not_handed_on(tmp_path, engine, after, handed_on):
    items = _resolve({"m.py": f"class View:\n    def close(self): pass\n    {after}\n\n"
                              "    def go(self, run):\n        run(self.close)\n"}, tmp_path, engine)
    expected = {"m.class.view.method.close(self)": [6]} if handed_on else {}
    assert _refs(items, "m.class.view.method.go(self,run)") == expected


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_decorator_hands_its_wrapper_on(tmp_path, engine):
    items = _resolve({"m.py": "def deco(fn):\n    def wrapper():\n        return fn()\n    return wrapper\n"},
                     tmp_path, engine)
    assert _calls(items, "m.func.deco(fn)") == {"m.func.deco(fn).func.wrapper()": ("reference", [4])}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
def test_a_def_wrapped_under_its_own_name_is_left_to_inference(tmp_path, engine):
    """`wrapper = 5` is not the def any more; `wraps(fn)(wrapper)` still runs it."""
    items = _resolve({"m.py": "import functools\n\n\ndef deco(fn):\n    def wrapper():\n        return fn()\n"
                              "    wrapper = functools.wraps(fn)(wrapper)\n    return wrapper\n\n\n"
                              "def replaced():\n    def wrapper(): pass\n    wrapper = 5\n    return wrapper\n"},
                     tmp_path, engine)
    expected = {} if engine == "ast" else {"m.func.deco(fn).func.wrapper()": [7, 8]}
    assert _refs(items, "m.func.deco(fn)") == expected
    assert _refs(items, "m.func.replaced()") == {}


@pytest.mark.parametrize("engine", ["ast", "inline", "precomputed"])
def test_repeated_defs_of_a_name_are_no_rebinding(tmp_path, engine):
    """The edge goes where a direct call's does: to the last def."""
    items = _resolve({"m.py": "from typing import overload\n\n\n@overload\ndef fn(a): ...\ndef fn(a, b=None): pass\n\n\n"
                              "TABLE = [fn]\n\n\ndef go(run):\n    run(fn)\n"}, tmp_path, engine)
    assert _refs(items, "m") == {"m.func.fn(a,b)": [9]}
    assert _refs(items, "m.func.go(run)") == {"m.func.fn(a,b)": [13]}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_method_under_reify_or_a_descriptor_class_reads_as_its_result(tmp_path, engine):
    items = _resolve({"m.py": "from pyramid.decorator import reify\n\n\nclass lazy:\n    def __init__(self, f): pass\n"
                              "    def __get__(self, obj, cls): pass\n\n\nclass View:\n    @reify\n"
                              "    def a(self): pass\n\n    @lazy\n    def b(self): pass\n\n"
                              "    def go(self, run):\n        run(self.a, self.b)\n"}, tmp_path, engine)
    assert _refs(items, "m.class.view.method.go(self,run)") == {}


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_pytest_fixture_parameter_is_the_fixtures_result(tmp_path, engine):
    """The name is the test's parameter, not the fixture function of that name in the same module."""
    items = _resolve({"test_m.py": "import pytest\n\n\n@pytest.fixture\ndef client():\n    return 1\n\n\n"
                                   "def use(x): pass\n\n\ndef test_it(client):\n    use(client)\n\n"
                                   "    def later():\n        use(client)\n"}, tmp_path, engine)
    assert not [e for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS"
                and e.properties["resolution"] == "reference"]


@pytest.mark.parametrize("engine", ["inline", "precomputed"])
def test_a_call_through_a_loop_target_makes_no_placeholder(tmp_path, engine):
    """Jedi names the loop's `fn` `m.Store.ensure.fn`: a variable of a project method, not a symbol
    of another repo. The methods it runs are the ones the list hands on."""
    items = _resolve({"m.py": "class Store:\n    def a(self): pass\n\n    def b(self): pass\n\n    def ensure(self):\n"
                              "        for fn in [self.a, self.b]:\n            fn()\n"}, tmp_path, engine)
    assert _calls(items, "m.class.store.method.ensure(self)") == {
        "m.class.store.method.a(self)": ("reference", [7]), "m.class.store.method.b(self)": ("reference", [7])}
    assert not [n for n in items if isinstance(n, GraphNode) and str(n.key["id"]).startswith("extern://")]
    ensure = next(n for n in items if isinstance(n, GraphNode) and n.properties.get("name") == "ensure")
    assert ensure.properties["unresolved_calls"] == ["fn()"]


# -- the resync handle -----------------------------------------------------------------------------


def test_a_scope_records_the_imported_names_it_hands_on():
    """What a resync follows to a scope when one of them is defined later. Calls have their placeholder."""
    items = _resolve({
        "pkg/__init__.py": "from . import later\nTABLE = [later.work]\n",
        "pkg/mod.py": "import pkg.sub\nfrom pkg.gone import a, b\n\nTABLE = [a]\n\n\n"
                      "def go(run):\n    b()\n    run(pkg.make, b.x)\n\n\ndef quiet():\n    b()\n",
    })
    refs = {_short(n.key["id"]): n.properties[RESOLUTION_REFS] for n in items
            if isinstance(n, GraphNode) and RESOLUTION_REFS in n.properties}
    assert refs == {"pkg": ["pkg.later.work"], "pkg.mod": ["pkg.gone.a"],
                    "pkg.mod.func.go(run)": ["pkg.gone.b.x", "pkg.make"], "pkg.mod.func.quiet()": None}
