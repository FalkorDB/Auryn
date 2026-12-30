"""Celery pass of the message-bus stitch: ties the code that sends a Celery task to the task's body, a
connection Celery makes through its broker and no call edge holds. A Python call graph sees
`send_email.delay(to)` as a call to Celery's own `Task.delay` (or to an unresolved `delay` placeholder),
never to `send_email`, and `app.send_task("proj.tasks.send_email")` names the task only by a string.

The join key is the TASK NAME -- what Celery itself routes a message by -- as a `Topic`:

    sender -PUBLISHES_TO {provenance: "celery", how, resolution}-> Topic(name) <-SUBSCRIBES_TO- task body
    sender -INVOKES {via: "celery", topics}-> task body                 (derived, as for every broker)

The INVOKES is `via: "celery-eager"` when the sender runs the task in its own process (`.apply()`): that
one is a dependency, so impact_of_diff follows it, while it leaves the asynchronous `celery` hop out.

A task (the subscriber) is

- a module-level function decorated `@app.task`, `@app.task(...)`, `@shared_task`, `@celery.task`: its
  name is the decorator's literal `name=`, else Celery's default `<module dotted path>.<function>`;
- a class deriving from Celery's `Task` (directly, or from a project class that does) with a `run`
  method, its own or inherited: the subscriber is that `run`, the name the class's literal
  `name = "..."` (inherited, as Python resolves it), else `<module>.<Class>`;
- `x = app.task(fn)` / `app.task(name="n")(fn)` / `app.register_task(Cls())` in a module's top-level
  code (read from the Module's hidden `_toplevel_source`, graph_model.TOPLEVEL_SOURCE).

A task whose name is given but isn't a literal (`name=TASK_NAME`) is left out: its name is unknown.

Celery is recognised by the names a module binds to it (_Context.receivers): what it imports from
`celery`, the app it creates (`app = Celery()`, or `app = make_app()` where its own `make_app` calls
`Celery()`), and the names it imports from a module that does either (or from a package re-exporting
one). `@app.task`, a `Task` base, `app.send_task(...)` and `app.signature(...)` count only on such a
name, so Huey's `@huey.task()`, Invoke's `@task` or a `luigi.Task` is no Celery task, even in a module
that uses Celery too.

A send (the publisher) is

- `t.delay()`, `t.apply_async()`, `t.apply()`, `t.s()`, `t.si()`, `t.signature()`, `t.subtask()`,
  `t.map()`, `t.starmap()`, `t.chunks()` on a task OBJECT that resolves statically: the Python
  ingestor's own resolution of that call (its CALLS edge to the `<task>.delay` placeholder on the same
  line: import aliases included), an import written in the function, the module's own task, or a
  module-level import; `self.apply_async()` in a bound task or a task class re-sends that task. A name
  the function binds itself (a parameter, an assignment) is not the module's task. Inside
  `chain()`/`group()`/`chord()`, a `|` pipe, a `link=`/`link_error=` callback or an
  `add_periodic_task()` the edge says so in `how`;
- `app.send_task("name")`, `current_app.send_task("name")`, `signature("name")`, `app.signature("name")`
  with a COMPLETE string-literal name;
- a `beat_schedule` / `CELERYBEAT_SCHEDULE` / `CELERY_BEAT_SCHEDULE` entry's `"task": "name"` (the
  module, function or settings class that declares it publishes; `how: ["beat"]`).

A literal `queue=` on a send, a task decorator or a `task_routes` entry rides on the edge as `queues`.
Only a statically clear name is linked: a name held in a variable, an f-string or a concatenation is
not, nor is `.delay()` on anything that doesn't resolve to a task (a non-Celery `.delay()` or `.s()`).
Comments are never read (sources are parsed with `ast`), and a nested function's body is its own
node's. Everything is re-derived from the graph on each run, so a producer in one repo meets its
consumer in another by name, in whichever order they are ingested (the stitch owns its whole layer; see
stitch.py). A task object is found in the sender's own project first (two repos may both have a
`tasks.charge`), else in any."""

from __future__ import annotations

import ast
import fnmatch
import logging
import textwrap
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core.graph_client import SHARED_NODE_LABEL as E
from auryn.core.graph_client import GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import TOPLEVEL_SOURCE

logger = logging.getLogger("auryn.events")

PROVENANCE = "celery"
EAGER_VIA = "celery-eager"  # the INVOKES of a sender that runs the task in its own process (`.apply()`)
TOPIC_PREFIX = "topic://celery/"

_PY = "python://"
_CELERY_MODULE = "extern://python/celery"
# A task object's sending methods (all put the task on the broker but `apply`, which runs it eagerly).
_OBJECT_METHODS = frozenset({"delay", "apply_async", "apply", "s", "si", "signature", "subtask",
                             "map", "starmap", "chunks"})
EAGER_METHODS = frozenset({"apply"})
_TASK_DECORATORS = frozenset({"task", "shared_task", "periodic_task"})
_SIGNATURE_FUNCS = frozenset({"signature", "subtask", "Signature"})
_CANVAS = frozenset({"chain", "group", "chord"})
_BEAT_KEYS = ("beat_schedule", "CELERYBEAT_SCHEDULE", "CELERY_BEAT_SCHEDULE")
_ROUTE_KEYS = ("task_routes", "CELERY_ROUTES", "CELERY_TASK_ROUTES")
# Substrings a source must hold to be parsed at all (the cheap pre-filter, as the broker pass's).
# A call may have blanks before its `(` (`add.delay (1)`): both spellings pass.
_SEND_KEYWORDS = tuple(f".{m}{p}" for m in sorted(_OBJECT_METHODS) for p in ("(", " (")) + (
    "send_task", "signature", "subtask", "Signature", "add_periodic_task") + _BEAT_KEYS
_TOPLEVEL_KEYWORDS = _SEND_KEYWORDS + (".task", "shared_task", "register_task") + _ROUTE_KEYS
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_MAX_NAME = 200
_DYNAMIC = object()  # a name that is given but isn't a literal


@dataclass
class CeleryLayer:
    """What the pass found: (node id, label) -> {task name -> edge facts}, per side."""
    publishes: dict[tuple[str, str], dict[str, dict]] = field(default_factory=lambda: defaultdict(dict))
    subscribes: dict[tuple[str, str], dict[str, dict]] = field(default_factory=lambda: defaultdict(dict))

    def add(self, side: str, node: tuple[str, str], name: str, how: str, resolution: str,
            queue: str | None = None) -> None:
        if not _valid_name(name):
            return
        facts = getattr(self, side)[node].setdefault(name, {"how": set(), "resolution": resolution,
                                                            "queues": set()})
        facts["how"].add(how)
        if resolution == "object":  # a resolved task object is the stronger evidence
            facts["resolution"] = resolution
        if queue:
            facts["queues"].add(queue)


@dataclass
class _Task:
    name: str
    node: tuple[str, str]         # the subscriber: the function, or the class's `run`
    how: str
    resolution: str               # "explicit" name= / "default" module path
    queue: str | None = None

    @property
    def project(self) -> str:
        return _project(self.node[0])


class _Tasks:
    """Task objects by qualified name -- a list, as two projects may hold the same qualified name -- and
    every registration, which subscribes."""

    def __init__(self):
        self.by_qname: dict[str, list[_Task]] = defaultdict(list)
        self.registered: list[_Task] = []

    def add(self, qname: str | None, task: _Task) -> None:
        if task not in self.registered:
            self.registered.append(task)
        if qname and task not in self.by_qname[qname]:
            self.by_qname[qname].append(task)

    def __contains__(self, qname: str) -> bool:
        return qname in self.by_qname

    def get(self, qname: str, project: str | None = None) -> list[_Task]:
        found = self.by_qname.get(qname, [])
        return [t for t in found if t.project == project] or found


def _project(nid: str) -> str:
    """`python://proj` of `python://proj/module/...`."""
    cut = nid.find("/", len(_PY))
    return nid[:cut] if cut != -1 else nid


def _valid_name(name: str) -> bool:
    return bool(name) and len(name) <= _MAX_NAME and not any(c.isspace() for c in name) and "/" not in name


# -- reading sources ----------------------------------------------------------------------------


def _rows(writer: GraphWriter, cypher: str, params: dict | None = None) -> list:
    return writer.ro_query(cypher, params or {}).result_set


def _parse(src: str) -> ast.Module | None:
    try:
        return ast.parse(textwrap.dedent(src))
    except (SyntaxError, ValueError):
        return None


def _dotted(node: ast.expr) -> str | None:
    """`a.b.c` for a Name/Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _head(node: ast.expr) -> str | None:
    d = _dotted(node)
    return d.split(".", 1)[0] if d else None


def _literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kwarg(call: ast.Call, name: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _given_name(node: ast.expr | None):
    """A literal name, None when absent, _DYNAMIC when given but not a literal."""
    if node is None:
        return None
    return _literal(node) or _DYNAMIC


def _scope(tree: ast.Module) -> tuple[ast.AST, list[ast.AST]]:
    """(the scope's root, every node of its own code): a function source's body, or a module's
    statements, never entering a nested def or class (its own node holds its code)."""
    root = tree.body[0] if len(tree.body) == 1 and isinstance(tree.body[0], _SCOPES[:2]) else tree
    out, stack = [], [c for c in root.body if not isinstance(c, _SCOPES)]
    while stack:
        n = stack.pop()
        out.append(n)
        stack.extend(c for c in ast.iter_child_nodes(n) if not isinstance(c, _SCOPES))
    return root, [n for n in out if not isinstance(n, _SCOPES)]


def _bound_names(root: ast.AST, nodes: list[ast.AST]) -> set[str]:
    """The names the scope binds itself, not by an import: its parameters, assignment targets and the
    defs and classes it holds (a lambda's parameters bind only inside it: _Scan._in_lambda)."""
    out: set[str] = set()

    def params(a: ast.arguments) -> None:
        out.update(x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x)

    if isinstance(root, _SCOPES[:2]):
        params(root.args)
    for n in [root, *nodes]:
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            out.add(n.id)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.add(n.name)
        out.update(c.name for c in ast.iter_child_nodes(n) if isinstance(c, _SCOPES))
    return out


# -- who uses Celery ----------------------------------------------------------------------------


class _Context:
    """The names each module binds to Celery: imported from `celery`, the app it creates, or imported
    from a module that does either (or from a package re-exporting one)."""

    def __init__(self, writer: GraphWriter, celery_ids: list[str], modules: dict[str, str]):
        self.imported: dict[str, set[str]] = defaultdict(set)  # module id -> names imported from celery
        for mid, names in ro_rows_chunked(
                writer, f"MATCH (x:{E}) WHERE x.id IN $ids MATCH (m)-[r:IMPORTS]->(x) RETURN m.id, r.names",
                {"ids": celery_ids}, "ids"):
            self.imported[str(mid)].update(str(n) for n in names or ())
        self.by_dotted: dict[str, str] = {}
        for mid, dotted in modules.items():
            if dotted:
                self.by_dotted.setdefault(dotted, mid)
        self.receivers: dict[str, set[str]] = defaultdict(set)
        for mid, names in self.imported.items():
            self.receivers[mid].update(names)
        apps = self.apps = self._apps(writer, modules, self.imported)
        for mid, names in apps.items():
            self.receivers[mid].update(names)
        exporters = set(apps) | set(self.imported)
        if exporters:  # a package re-exporting the app (`from .celery import app as celery_app`) shares it
            exporters.update(str(pid) for (pid,) in ro_rows_chunked(
                writer, f"MATCH (a:{E}) WHERE a.id IN $ids MATCH (p:Package)-[:IMPORTS]->(a) RETURN DISTINCT p.id",
                {"ids": sorted(exporters)}, "ids"))
            for mid, names in ro_rows_chunked(
                    writer, f"MATCH (e:{E}) WHERE e.id IN $ids MATCH (m)-[r:IMPORTS]->(e) RETURN m.id, r.names",
                    {"ids": sorted(exporters)}, "ids"):
                self.receivers[str(mid)].update(str(n) for n in names or ())

    @staticmethod
    def _apps(writer: GraphWriter, modules: dict[str, str], imported: dict[str, set[str]]) -> dict[str, set[str]]:
        """module id -> the names its top-level code binds to a Celery app: `app = Celery(...)` (or
        `C(...)` after `from celery import Celery as C`: the import edge keeps only `C`), or
        `app = make_app()` where `make_app` is one of its functions that calls `Celery()`."""
        factories: dict[str, set[str]] = defaultdict(set)
        for label in ("Function", "Class"):
            for cid, cname in _rows(
                    writer, f"MATCH (f:{label} {{name: 'Celery'}}) WHERE f.id STARTS WITH $p "
                    "MATCH (c)-[:CALLS]->(f) RETURN DISTINCT c.id, c.name", {"p": _CELERY_MODULE}):
                mid = _module_of(str(cid), modules)
                if mid is not None:
                    factories[mid].add("Celery")
                    if "Celery" not in imported.get(mid, ()):  # imported under another name
                        factories[mid].update(imported.get(mid, ()))
                    if str(cid) != mid and cname:
                        factories[mid].add(str(cname))
        if not factories:
            return {}
        out: dict[str, set[str]] = {}
        for mid, src in ro_rows_chunked(
                writer, f"MATCH (m:{E}) WHERE m.id IN $ids RETURN m.id, m.{TOPLEVEL_SOURCE}",
                {"ids": sorted(factories)}, "ids"):
            names = set()
            tree = _parse(str(src)) if src else None
            for stmt in tree.body if tree else ():
                value = stmt.value if isinstance(stmt, (ast.Assign, ast.AnnAssign)) else None
                if isinstance(value, ast.Call) and (_dotted(value.func) or "").rsplit(".", 1)[-1] \
                        in factories[str(mid)]:
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    names.update(t.id for t in targets if isinstance(t, ast.Name))
            out[str(mid)] = names
        return out

    def receivers_of(self, dotted: str) -> set[str]:
        """The Celery names of the module at `dotted` (a project module a function imports from)."""
        mid = self.by_dotted.get(dotted)
        return self.receivers.get(mid, set()) if mid else set()

    def is_receiver(self, mid: str | None, expr: ast.expr) -> bool:
        """`expr` (`app`, `celery`, `self.app`...) starts with a name the module binds to Celery."""
        head = _head(expr)
        return bool(mid and head and head in self.receivers.get(mid, ()))


def _is_task_decorator(expr: ast.expr, mid: str | None, ctx: _Context) -> bool:
    """`@shared_task` / `@task` imported from celery, or `@<celery name>.task` / `.shared_task`."""
    if isinstance(expr, ast.Name):
        return expr.id in _TASK_DECORATORS and expr.id in ctx.imported.get(mid or "", ())
    return isinstance(expr, ast.Attribute) and expr.attr in _TASK_DECORATORS and ctx.is_receiver(mid, expr.value)


def _decorator_task(text: str, mid: str, ctx: _Context):
    """(is a Celery task decorator, name (literal / None / _DYNAMIC), literal queue=)."""
    try:
        expr = ast.parse(text, mode="eval").body
    except SyntaxError:
        return False, None, None
    call = expr if isinstance(expr, ast.Call) else None
    if not _is_task_decorator(call.func if call else expr, mid, ctx):
        return False, None, None
    if call is None:
        return True, None, None
    return True, _given_name(_kwarg(call, "name")), _literal(_kwarg(call, "queue"))


# -- the pass -----------------------------------------------------------------------------------


def extract(writer: GraphWriter) -> CeleryLayer | None:
    """The Celery layer of the whole graph, or None when nothing imports Celery."""
    celery_ids = [str(mid) for (mid,) in _rows(
        writer, "MATCH (m:Module) WHERE m.id STARTS WITH $p RETURN m.id", {"p": _CELERY_MODULE})
        if str(mid) == _CELERY_MODULE or str(mid).startswith(_CELERY_MODULE + ".")]
    if not celery_ids:  # the common case: one query and done
        return None
    modules = {str(mid): str(dotted or "") for mid, dotted in _rows(
        writer, "MATCH (m) WHERE (m:Module OR m:Package) AND m.id STARTS WITH $p RETURN m.id, m.dotted_path",
        {"p": _PY})}
    ctx = _Context(writer, celery_ids, modules)
    layer = CeleryLayer()
    tasks = _Tasks()
    bound: dict[str, str] = {}  # a bound task's id / a task class's method id -> the task object's qname

    _function_tasks(writer, ctx, tasks, bound)
    _class_tasks(writer, ctx, tasks, bound)
    toplevel = _toplevel_sources(writer)
    for mid, src in toplevel.items():
        if ctx.receivers.get(mid):
            _toplevel_tasks(mid, modules.get(mid, ""), src, ctx, writer, tasks, bound)
    settings = _settings_classes(writer)  # django-configurations style: settings as class attributes
    routes = _routes([*((_project(mid), src) for mid, src in toplevel.items()),
                      *((_project(cid), src) for (cid, _), (src, _) in settings.items())])
    for task in tasks.registered:
        layer.add("subscribes", task.node, task.name, task.how, task.resolution,
                  task.queue or _route_queue(routes, task.name, task.project))

    senders = _senders(writer)
    for mid, label in _module_labels(writer, toplevel):  # module-scope code sends too (a beat schedule)
        if any(k in toplevel[mid] for k in _SEND_KEYWORDS):
            senders[(mid, label)] = (toplevel[mid], None)
    placeholders = _placeholder_targets(writer, tasks)
    sender_mids = {_module_of(cid, modules) for cid, _ in senders} - {None}
    imports = _imports(writer, sender_mids)
    rebound = {str(m): _module_rebound(tree) for m, src in ro_rows_chunked(
        writer, f"MATCH (m:{E}) WHERE m.id IN $ids AND m.{TOPLEVEL_SOURCE} IS NOT NULL "
        f"RETURN m.id, m.{TOPLEVEL_SOURCE}", {"ids": sorted(sender_mids)}, "ids") if (tree := _parse(str(src)))}
    for (cid, label), (src, line_start) in senders.items():
        tree = _parse(src)
        if tree is None:
            continue
        mid = _module_of(cid, modules)
        _Scan(tree, (cid, label), mid, modules.get(mid, "") if mid else "", line_start, ctx, tasks, bound,
              imports.get(mid, []), placeholders.get((cid, label), {}), layer, rebound.get(mid, frozenset())).run()
    for node, (_, body) in settings.items():
        _beat(_scope(body)[1], node, layer)
    return layer


def _function_tasks(writer: GraphWriter, ctx: _Context, tasks: _Tasks, bound: dict[str, str]) -> None:
    for mid, fid, label, qname, decorators in _rows(
            writer,
            "MATCH (m)-[:HAS_FUNCTION]->(f:Function) WHERE f.id STARTS WITH $p AND f.decorators IS NOT NULL "
            "AND any(d IN f.decorators WHERE d CONTAINS 'task') "
            f"RETURN m.id, f.id, {semantic_label('f')}, f.qualified_name, f.decorators", {"p": _PY}):
        mid, qname = str(mid), str(qname or "")
        for text in decorators or ():
            is_task, name, queue = _decorator_task(str(text), mid, ctx)
            if not is_task:
                continue
            if name is not _DYNAMIC and qname:  # a name we can't read is no name to link by
                tasks.add(qname, _Task(name or qname, (str(fid), str(label)), "decorator",
                                       "explicit" if name else "default", queue))
                if "bind=True" in str(text).replace(" ", ""):
                    bound[str(fid)] = qname
            break


def _class_tasks(writer: GraphWriter, ctx: _Context, tasks: _Tasks, bound: dict[str, str]) -> None:
    """Classes deriving from Celery's Task, directly (`Task` imported from celery, `celery.Task`,
    `app.Task`) or through project classes (EXTENDS), with a `run` -- their own or inherited."""
    roots = {}
    for mid, cid, qname, bases, src in _rows(
            writer,
            "MATCH (m)-[:HAS_TYPE]->(c:Class) WHERE c.id STARTS WITH $p AND c.bases IS NOT NULL "
            "AND any(b IN c.bases WHERE b ENDS WITH 'Task') RETURN m.id, c.id, c.qualified_name, c.bases, c.source",
            {"p": _PY}):
        mid = str(mid)
        for base in map(str, bases or ()):
            expr = _parse_expr(base)
            if expr is not None and _is_task_base(expr, mid, ctx):
                roots[str(cid)] = (str(qname or ""), src)
                break
    if not roots:
        return
    classes = dict(roots)
    parent: dict[str, str] = {}
    frontier = set(roots)
    for _ in range(8):  # project subclasses of a task class, a few levels down
        rows = ro_rows_chunked(
            writer, f"MATCH (c:{E}) WHERE c.id IN $ids MATCH (s:Class)-[:EXTENDS]->(c:Class) "
            "RETURN s.id, c.id, s.qualified_name, s.source", {"ids": sorted(frontier)}, "ids")
        frontier = set()
        for sid, cid, qname, src in rows:
            sid = str(sid)
            if sid not in classes:
                classes[sid] = (str(qname or ""), src)
                parent[sid] = str(cid)
                frontier.add(sid)
        if not frontier:
            break
    methods: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for cid, rid, rname, lbl in ro_rows_chunked(
            writer, f"MATCH (c:{E}) WHERE c.id IN $ids MATCH (c:Class)-[:HAS_METHOD]->(r:Method) "
            f"RETURN c.id, r.id, r.name, {semantic_label('r')}", {"ids": sorted(classes)}, "ids"):
        methods[str(cid)].append((str(rid), str(rname), str(lbl)))

    def inherited(cid: str, find):
        cur = cid
        while cur is not None:
            got = find(cur)
            if got is not None:
                return got
            cur = parent.get(cur)
        return None

    for cid, (qname, _) in classes.items():
        run = inherited(cid, lambda c: next(((r, lbl) for r, n, lbl in methods.get(c, ()) if n == "run"), None))
        if run is None or not qname:
            continue  # an abstract base: no body to run
        name = inherited(cid, lambda c: _class_name(classes[c][1]))
        if name is _DYNAMIC:
            continue
        task = _Task(name or qname, run, "class", "explicit" if name else "default")
        tasks.add(qname, task)
        for rid, _, _ in methods.get(cid, ()):
            bound[rid] = qname


def _parse_expr(text: str) -> ast.expr | None:
    try:
        return ast.parse(text, mode="eval").body
    except SyntaxError:
        return None


def _is_task_base(expr: ast.expr, mid: str, ctx: _Context) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id == "Task" and "Task" in ctx.imported.get(mid, ())
    return isinstance(expr, ast.Attribute) and expr.attr == "Task" and ctx.is_receiver(mid, expr.value)


def _class_name(src):
    """The class body's own `name = ...`: the literal, _DYNAMIC when not a literal, None when absent."""
    tree = _parse(str(src or ""))
    cls = tree.body[0] if tree and tree.body and isinstance(tree.body[0], ast.ClassDef) else None
    for stmt in reversed(cls.body) if cls else ():  # the last binding wins
        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "name" for t in stmt.targets):
            return _given_name(stmt.value)
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "name" \
                and stmt.value is not None:
            return _given_name(stmt.value)
    return None


def _toplevel_sources(writer: GraphWriter) -> dict[str, str]:
    conds = " OR ".join(f"m.{TOPLEVEL_SOURCE} CONTAINS '{k}'" for k in _TOPLEVEL_KEYWORDS)
    return {str(mid): str(src) for mid, src in _rows(
        writer, f"MATCH (m) WHERE (m:Module OR m:Package) AND m.id STARTS WITH $p AND ({conds}) "
        f"RETURN m.id, m.{TOPLEVEL_SOURCE}", {"p": _PY}) if src}


def _settings_classes(writer: GraphWriter) -> dict[tuple[str, str], tuple[str, ast.Module]]:
    """(class id, label) -> (source, its body less its methods) for the classes whose body names a beat
    schedule or task routes (`class Settings: CELERY_BEAT_SCHEDULE = {...}`)."""
    conds = " OR ".join(f"c.source CONTAINS '{k}'" for k in _BEAT_KEYS + _ROUTE_KEYS)
    out = {}
    for cid, lbl, src in _rows(writer, f"MATCH (c:Class) WHERE c.id STARTS WITH $p AND ({conds}) "
                               f"RETURN c.id, {semantic_label('c')}, c.source", {"p": _PY}):
        tree = _parse(str(src or ""))
        cls = tree.body[0] if tree and tree.body and isinstance(tree.body[0], ast.ClassDef) else None
        if cls is None:
            continue
        body = ast.Module(body=[s for s in cls.body if not isinstance(s, _SCOPES)], type_ignores=[])
        out[(str(cid), str(lbl))] = (ast.unparse(body), body)
    return out


def _module_labels(writer: GraphWriter, toplevel: dict[str, str]) -> list[tuple[str, str]]:
    if not toplevel:
        return []
    return [(str(mid), str(lbl)) for mid, lbl in ro_rows_chunked(
        writer, f"MATCH (m:{E}) WHERE m.id IN $ids RETURN m.id, {semantic_label('m')}", {"ids": sorted(toplevel)}, "ids")
        if lbl in ("Module", "Package")]


def _toplevel_tasks(mid: str, dotted: str, src: str, ctx: _Context, writer: GraphWriter, tasks: _Tasks,
                    bound: dict[str, str]) -> None:
    """`x = app.task(fn)`, `x = app.task(name="n")(fn)`, `app.register_task(Cls())` at module scope. Each
    registration is a task of its own (one function may be registered under two names)."""
    tree = _parse(src)
    if tree is None:
        return
    found: list[tuple] = []  # (alias, target, name, queue, how, bind=True)
    for stmt in tree.body:
        value = stmt.value if isinstance(stmt, (ast.Assign, ast.Expr)) else None
        alias = stmt.targets[0].id if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
            and isinstance(stmt.targets[0], ast.Name) else None
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        if isinstance(func, ast.Attribute) and func.attr == "register_task" and ctx.is_receiver(mid, func.value) \
                and value.args and isinstance(value.args[0], ast.Call) and isinstance(value.args[0].func, ast.Name):
            found.append((alias, value.args[0].func.id, None, None, "register_task", False))
            continue
        decorator = func.func if isinstance(func, ast.Call) else func   # app.task(name="n")(fn) / app.task(fn)
        options = func if isinstance(func, ast.Call) else value
        if _is_task_decorator(decorator, mid, ctx) and value.args and isinstance(value.args[0], ast.Name):
            bind = _kwarg(options, "bind")
            found.append((alias, value.args[0].id, _given_name(_kwarg(options, "name")),
                          _literal(_kwarg(options, "queue")), "app.task()",
                          isinstance(bind, ast.Constant) and bind.value is True))
    if not found:
        return

    def qname_of(name: str) -> str:
        return f"{dotted}.{name}" if dotted else name

    nodes = {str(q): (str(i), str(lbl)) for q, i, lbl in ro_rows_chunked(
        writer, f"MATCH (m:{E} {{id: $mid}})-[:HAS_FUNCTION]->(f:Function) WHERE f.qualified_name IN $q "
        f"RETURN f.qualified_name, f.id, {semantic_label('f')}", {"mid": mid, "q": [qname_of(t) for _, t, *_ in found]},
        "q")}
    for alias, target, name, queue, how, bind in found:
        q = qname_of(target)
        if how == "register_task":  # the class is a task already (it derives from Task)
            for task in tasks.get(q, _project(mid)) if alias else ():
                tasks.add(qname_of(alias), task)
            continue
        if q not in nodes or name is _DYNAMIC:
            continue
        task = _Task(name or q, nodes[q], how, "explicit" if name else "default", queue)
        tasks.add(qname_of(alias) if alias else None, task)
        if bind and alias:  # `self.apply_async()` in the bound body re-sends this registration
            bound[nodes[q][0]] = qname_of(alias)


def _routes(sources) -> list[tuple[str, str, str]]:
    """(project, task name or glob, queue) from literal `task_routes` dicts:
    `{"proj.tasks.add": {"queue": "q"}}` or `{"proj.tasks.*": "q"}`."""
    out = []
    for project, src in sources:
        if not any(k in src for k in _ROUTE_KEYS):
            continue
        tree = _parse(src)
        for node in ast.walk(tree) if tree else ():
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                key, value = (_dotted(node.targets[0]) or "").rsplit(".", 1)[-1], node.value
            elif isinstance(node, ast.keyword):
                key, value = node.arg, node.value
            else:
                continue
            if key not in _ROUTE_KEYS or not isinstance(value, ast.Dict):
                continue
            for k, v in zip(value.keys, value.values):
                pattern = _literal(k)
                queue = _literal(v) or (_literal(_dict_get(v, "queue")) if isinstance(v, ast.Dict) else None)
                if pattern and queue:
                    out.append((project, pattern, queue))
    return out


def _dict_get(d: ast.Dict, key: str) -> ast.expr | None:
    return next((v for k, v in zip(d.keys, d.values) if _literal(k) == key), None)


def _route_queue(routes: list[tuple[str, str, str]], name: str, project: str) -> str | None:
    """The queue the task's own project routes it to (each Celery app reads its own `task_routes`)."""
    for owner, pattern, queue in routes:
        if owner == project and (pattern == name or (any(c in pattern for c in "*?[")
                                                     and fnmatch.fnmatchcase(name, pattern))):
            return queue
    return None


def _senders(writer: GraphWriter) -> dict[tuple[str, str], tuple[str, int | None]]:
    conds = " OR ".join(f"c.source CONTAINS '{k}'" for k in _SEND_KEYWORDS)
    return {(str(cid), str(lbl)): (str(src), line if isinstance(line, int) else None)
            for cid, lbl, src, line in _rows(
                writer, "MATCH (c) WHERE (c:Function OR c:Method) AND c.id STARTS WITH $p AND c.source IS NOT NULL "
                f"AND ({conds}) RETURN c.id, {semantic_label('c')}, c.source, c.line_start", {"p": _PY}) if src}


def _placeholder_targets(writer: GraphWriter, tasks: _Tasks) -> dict[tuple[str, str], dict]:
    """caller -> {(line, method) or method: task object qnames}, from the Python ingestor's own CALLS to
    a `<task>.<method>` placeholder (it resolved the receiver, through import aliases too)."""
    if not tasks.by_qname:
        return {}
    out: dict[tuple[str, str], dict] = defaultdict(lambda: defaultdict(set))
    for cid, lbl, method, qname, lines in _rows(
            writer, "MATCH (c)-[r:CALLS]->(p:Function) WHERE p.name IN $m AND p.id STARTS WITH 'extern://python/' "
            f"RETURN c.id, {semantic_label('c')}, p.name, p.qualified_name, r.lines", {"m": sorted(_OBJECT_METHODS)}):
        q = str(qname or "").removesuffix(f".{method}")
        if q in tasks:
            sites = out[(str(cid), str(lbl))]
            sites[str(method)].add(q)
            for line in lines or ():
                sites[(int(line), str(method))].add(q)
    return out


def _module_of(cid: str, modules: dict[str, str]) -> str | None:
    """The module id a callable's id lives under (`<module id>.func...` / `<module id>.class...`)."""
    if cid in modules:
        return cid
    for sep in (".func.", ".class."):
        i = cid.find(sep)
        while i != -1:
            if cid[:i] in modules:
                return cid[:i]
            i = cid.find(sep, i + 1)
    return None


def _imports(writer: GraphWriter, mids: set[str]) -> dict[str, list[tuple[str, str]]]:
    """module id -> [(local name, imported module's dotted path)]."""
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if not mids:
        return out
    for mid, dotted, names in ro_rows_chunked(
            writer, f"MATCH (m:{E}) WHERE m.id IN $ids MATCH (m)-[r:IMPORTS]->(t) WHERE t.dotted_path IS NOT NULL "
            "RETURN m.id, t.dotted_path, r.names", {"ids": sorted(mids)}, "ids"):
        out[str(mid)].extend((str(n), str(dotted)) for n in names or ())
    return out


def _local_imports(nodes: list[ast.AST], dotted: str, is_package: bool) -> dict[str, str]:
    """name -> the dotted path it binds, for the imports written in the scope itself (`from a.b import x
    as y` -> y: a.b.x; `import a.b as m` -> m: a.b; `import a.b` -> a: a; relative ones against the
    caller's module)."""
    out: dict[str, str] = {}
    seen: dict[str, set[str]] = defaultdict(set)
    for n in nodes:
        if isinstance(n, ast.Import):
            for a in n.names:
                seen[a.asname or a.name.split(".")[0]].add(a.name if a.asname else a.name.split(".")[0])
        elif isinstance(n, ast.ImportFrom):
            base = n.module or ""
            if n.level:
                parts = dotted.split(".") if dotted else []
                keep = len(parts) - n.level + (1 if is_package else 0)
                if keep < 0:
                    continue
                base = ".".join(parts[:keep] + ([base] if base else []))
            for a in n.names:
                if a.name != "*" and base:
                    seen[a.asname or a.name].add(f"{base}.{a.name}")
    out.update((name, next(iter(targets))) for name, targets in seen.items()
               if len(targets) == 1)  # a name imported twice, as two things, is not clear
    return out


def _module_rebound(tree: ast.Module) -> set[str]:
    """The names module code assigns to something other than a task registration (`add = Throttle()`
    replaces an imported or decorated `add`; `send = app.task(fn)` is the task's own alias)."""
    out: set[str] = set()
    for stmt in tree.body:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else \
            [stmt.target] if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)) else []
        value = getattr(stmt, "value", None)
        func = value.func if isinstance(value, ast.Call) else None
        func = func.func if isinstance(func, ast.Call) else func   # app.task(name="n")(fn)
        if isinstance(func, (ast.Attribute, ast.Name)) and \
                (func.attr if isinstance(func, ast.Attribute) else func.id) in (*_TASK_DECORATORS, "register_task"):
            continue
        out.update(n.id for t in targets for n in ast.walk(t)
                   if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))  # not `add.rate_limit = ...`
    return out


class _Scan:
    """One sender's source: its task sends, string sends and beat entries."""

    def __init__(self, tree, node, mid, dotted, line_start, ctx, tasks, bound, imports, placeholders, layer,
                 module_rebound=frozenset()):
        self.node, self.mid, self.dotted, self.ctx, self.tasks = node, mid, dotted, ctx, tasks
        self.bound, self.imports, self.placeholders, self.layer = bound, imports, placeholders, layer
        self.root, self.nodes = _scope(tree)
        # the source's first line is the def's (its decorators are not in it): `line_start`
        self.offset = line_start - self.root.lineno if line_start is not None and self.root is not tree else None
        self.local = _local_imports(self.nodes, dotted, "/package/" in (mid or ""))
        # a name the function also binds itself (`add = Throttle()`) is not clearly the import or the
        # module's task; module-scope code's own names ARE the module's (`send = app.task(fn)`)
        apps = ctx.apps.get(mid, set()) if mid else set()
        self.module_rebound = module_rebound - apps  # module code's own `add = Throttle()`
        self.shadowed = _bound_names(self.root, self.nodes) if self.root is not tree else \
            _module_rebound(tree) - apps  # `app = Celery()` binds the app, it doesn't replace it
        self.parents = {id(c): p for p in [self.root, *self.nodes] for c in ast.iter_child_nodes(p)}

    def run(self) -> None:
        for call in (n for n in self.nodes if isinstance(n, ast.Call)):
            func = call.func
            if isinstance(func, ast.Attribute) and func.attr in _OBJECT_METHODS:
                targets = self._targets(call, func)
                if targets:
                    self._object_send(call, func.attr, targets)
                    continue
            if isinstance(func, ast.Attribute) and func.attr == "send_task":
                if self._celery_name(func.value, call) or \
                        (_head(func.value) == "self" and self.node[0] in self.bound and not self._in_lambda(call, "self")):
                    self._string_send(call, "send_task", _literal(call.args[0]) if call.args else
                                      _literal(_kwarg(call, "name")))
            elif (isinstance(func, ast.Name) and self._celery_signature(func.id) and not self._in_lambda(call, func.id)) \
                    or (isinstance(func, ast.Attribute) and func.attr in _SIGNATURE_FUNCS
                        and self._celery_name(func.value, call)):
                self._string_send(call, "signature", _literal(call.args[0]) if call.args else None)
        _beat(self.nodes, self.node, self.layer)

    def _in_lambda(self, node: ast.AST, name: str) -> bool:
        """`node` sits in a lambda that takes a parameter `name`."""
        while id(node) in self.parents:
            node = self.parents[id(node)]
            if isinstance(node, ast.Lambda):
                a = node.args
                if name in {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x}:
                    return True
        return False

    def _celery_import(self, name: str) -> bool:
        """`name` is imported from celery, in the function itself or at module level (and not rebound)."""
        if name in self.local:
            module, _, attr = self.local[name].rpartition(".")
            return name not in self.shadowed and (self.local[name].split(".", 1)[0] == "celery"
                                                  or attr in self.ctx.receivers_of(module))
        return name not in self.shadowed and name in self.ctx.imported.get(self.mid or "", ())

    def _celery_signature(self, name: str) -> bool:
        """`name` is Celery's `signature` (a function-level import may rename it)."""
        spelled = self.local[name].rsplit(".", 1)[-1] if name in self.local else name
        return spelled in _SIGNATURE_FUNCS and self._celery_import(name)

    def _celery_name(self, expr: ast.expr, call: ast.AST) -> bool:
        """`expr` starts with a name bound to Celery (`app`, `celery_app.control`) the function doesn't rebind."""
        head = _head(expr)
        if head is None or head in self.shadowed or self._in_lambda(call, head):
            return False
        if head in self.local:
            return self._celery_import(head)
        return self.ctx.is_receiver(self.mid, expr)

    def _targets(self, call: ast.Call, func: ast.Attribute) -> list[_Task]:
        recv = _dotted(func.value)
        if recv is None:
            return []
        project = _project(self.node[0])
        if recv == "self" and self.node[0] in self.bound:
            return self.tasks.get(self.bound[self.node[0]], project)
        head, _, rest = recv.partition(".")
        if head in self.shadowed or self._in_lambda(call, head):  # a parameter or a local: not clearly the task
            return []
        if head in self.local:  # an import in the function itself
            q = f"{self.local[head]}.{rest}" if rest else self.local[head]
            return self.tasks.get(q, project)
        if head in self.module_rebound:  # module code replaced the import / the task (`add = Throttle()`)
            return []
        if self.offset is not None:  # the ingestor's own resolution of this very call (import aliases)
            line = getattr(func, "end_lineno", None) or call.lineno
            hit = self.placeholders.get((line + self.offset, func.attr), set())
            if len(hit) > 1:  # two such calls on one line: the one whose task this receiver names
                last = recv.rsplit(".", 1)[-1]
                hit = {q for q in hit if q.rsplit(".", 1)[-1] == last}
            if hit:
                return [t for q in sorted(hit) for t in self.tasks.get(q, project)]
        found = [t for q in sorted(self._module_names(recv, head, rest)) for t in self.tasks.get(q, project)]
        if found or self.offset is not None:
            return found
        # module-scope code (its lines aren't the file's): the ingestor's resolution, by method and name
        last = recv.rsplit(".", 1)[-1]
        return [t for q in sorted(self.placeholders.get(func.attr, ())) if q.rsplit(".", 1)[-1] == last
                for t in self.tasks.get(q, project)]

    def _module_names(self, recv: str, head: str, rest: str) -> set[str]:
        """The module's own task (`send` -> `<module>.send`), or one through a module-level import --
        whose names are the LOCAL ones (the IMPORTS edge): `from a.b import x` (`x` -> `a.b.x`),
        `import a.b` (`a.b.x`), `import a.b as m` (`m.x` -> `a.b.x`), `from a import b` (`b.x` ->
        `a.b.x`)."""
        cands = {f"{self.dotted}.{recv}" if self.dotted else recv}
        for name, target in self.imports:
            if name != head:
                continue
            cands.add(f"{target}.{recv}")
            if target == name or target.startswith(name + "."):
                cands.add(recv)                      # `import a.b`: the receiver is the full path
            if rest:
                cands.add(f"{target}.{rest}")        # `import a.b as m`: m.x
        return {c for c in cands if c in self.tasks}

    def _contexts(self, n: ast.AST) -> list[str]:
        out, cur = [], n
        while id(cur) in self.parents:
            par = self.parents[id(cur)]
            if isinstance(par, ast.keyword) and par.arg in ("link", "link_error"):
                out.append(par.arg)
            elif isinstance(par, ast.BinOp) and isinstance(par.op, ast.BitOr):
                out.append("chain")
            elif isinstance(par, ast.Call) and cur is not par.func:
                last = (_dotted(par.func) or "").rsplit(".", 1)[-1]
                if last in _CANVAS:
                    out.append(last)
                elif last == "add_periodic_task":
                    out.append("periodic")
            cur = par
        return out

    def _object_send(self, call: ast.Call, method: str, targets: list[_Task]) -> None:
        opts = _kwarg(call, "options")
        queue = _literal(_kwarg(call, "queue")) or \
            (_literal(_dict_get(opts, "queue")) if isinstance(opts, ast.Dict) else None)
        for task in targets:
            for how in [method, *self._contexts(call)]:
                self.layer.add("publishes", self.node, task.name, how, "object", queue)

    def _string_send(self, call: ast.Call, how: str, name: str | None) -> None:
        if name:
            for h in [how, *self._contexts(call)]:
                self.layer.add("publishes", self.node, name, h, "name", _literal(_kwarg(call, "queue")))


def _beat(nodes: list[ast.AST], node: tuple[str, str], layer: CeleryLayer) -> None:
    """`"task": "name"` in every dict a beat-schedule assignment, update or keyword holds."""
    for n in nodes:
        value = None
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if any(_names_beat(t) for t in targets):
                value = n.value
        elif isinstance(n, ast.keyword) and n.arg in _BEAT_KEYS:
            value = n.value
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("update", "setdefault") \
                and _names_beat(n.func.value):
            value = n
        elif isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if _literal(k) in _BEAT_KEYS:
                    _beat_entries(v, node, layer)
        if value is not None:
            _beat_entries(value, node, layer)


def _names_beat(target: ast.expr) -> bool:
    if isinstance(target, ast.Subscript):
        return _names_beat(target.value)
    d = _dotted(target)
    return d is not None and d.rsplit(".", 1)[-1] in _BEAT_KEYS


def _beat_entries(value: ast.AST, node: tuple[str, str], layer: CeleryLayer) -> None:
    """Each schedule entry -- a `{"task": "name", ...}` or `dict(task="name", ...)` -- once: an entry's
    own values (its `kwargs`, `args`, `options`) are the task's arguments, never more entries."""
    stack = [value]
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Dict) and _literal(_dict_get(n, "task")):
            opts = _dict_get(n, "options")
            queue = _literal(_dict_get(opts, "queue")) if isinstance(opts, ast.Dict) else None
            layer.add("publishes", node, _literal(_dict_get(n, "task")), "beat", "name", queue)
            continue
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "dict" \
                and _literal(_kwarg(n, "task")):
            layer.add("publishes", node, _literal(_kwarg(n, "task")), "beat", "name")
            continue
        stack.extend(ast.iter_child_nodes(n))

