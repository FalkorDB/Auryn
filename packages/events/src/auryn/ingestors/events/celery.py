"""Celery pass of the message-bus stitch: ties the code that sends a Celery task to the task's body, a
connection Celery makes through its broker and no call edge holds. A Python call graph sees
`send_email.delay(to)` as a call to Celery's own `Task.delay` (or to an unresolved `delay` placeholder),
never to `send_email`, and `app.send_task("proj.tasks.send_email")` names the task only by a string.

The join key is the TASK NAME -- what Celery itself routes a message by -- as a `Topic`:

    sender -PUBLISHES_TO {provenance: "celery", how, resolution}-> Topic(name) <-SUBSCRIBES_TO- task body
    sender -INVOKES {via: "celery", topics}-> task body                 (derived, as for every broker)

A task (the subscriber) is

- a module-level function decorated `@app.task`, `@app.task(...)`, `@shared_task`, `@celery.task` (any
  Celery app's `.task`): its name is the decorator's literal `name=`, else Celery's default
  `<module dotted path>.<function>`;
- a class deriving from Celery's `Task` (directly, or from a project class that does) with a `run`
  method: the subscriber is `run`, the name the class's literal `name = "..."`, else
  `<module>.<Class>`;
- `x = app.task(fn)` / `app.task(name="n")(fn)` / `app.register_task(Cls())` in a module's top-level
  code (read from the Module's hidden `_toplevel_source`, graph_model.TOPLEVEL_SOURCE).

A decorator only counts in a module that uses Celery: it imports from `celery`, it creates the `Celery()`
app, or it imports from a module that does (or from a package re-exporting it) -- so Huey's
`@huey.task()` or Invoke's `@task` is not a Celery task.

A send (the publisher) is

- `t.delay()`, `t.apply_async()`, `t.apply()`, `t.s()`, `t.si()`, `t.signature()`, `t.subtask()`,
  `t.map()`, `t.starmap()`, `t.chunks()` on a task OBJECT that resolves statically: through the Python
  ingestor's own call resolution (the CALLS edge to the `<task>.delay` placeholder it already writes:
  import aliases included), or through the caller module's imports or its own tasks; `self.apply_async()`
  in a bound task or a task class re-sends that task. Inside `chain()`/`group()`/`chord()`, a `|` pipe,
  a `link=`/`link_error=` callback or an `add_periodic_task()` the edge says so in `how`;
- `app.send_task("name")`, `current_app.send_task("name")`, `signature("name")`, `app.signature("name")`
  with a COMPLETE string-literal name;
- a `beat_schedule` / `CELERYBEAT_SCHEDULE` / `CELERY_BEAT_SCHEDULE` entry's `"task": "name"` (the
  module, or the function, that declares it publishes; `how: ["beat"]`).

A literal `queue=` on a send, a task decorator or a `task_routes` entry rides on the edge as `queues`.
Only a statically clear name is linked: a name held in a variable, an f-string or a concatenation is
not, nor is `.delay()` on anything that doesn't resolve to a task (a non-Celery `.delay()` or `.s()`).
Comments are never read (sources are parsed with `ast`). Everything is re-derived from the graph on each
run, so a producer in one repo meets its consumer in another by name, in whichever order they are
ingested (the stitch owns its whole layer; see stitch.py)."""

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
TOPIC_PREFIX = "topic://celery/"

_PY = "python://"
_CELERY_MODULE = "extern://python/celery"
# A task object's sending methods (all of them put the task on the broker, `apply` runs it eagerly).
_OBJECT_METHODS = frozenset({"delay", "apply_async", "apply", "s", "si", "signature", "subtask",
                             "map", "starmap", "chunks"})
_TASK_DECORATORS = frozenset({"task", "shared_task", "periodic_task"})
_SIGNATURE_FUNCS = frozenset({"signature", "subtask", "Signature"})
_CANVAS = frozenset({"chain", "group", "chord"})
_BEAT_KEYS = ("beat_schedule", "CELERYBEAT_SCHEDULE", "CELERY_BEAT_SCHEDULE")
_ROUTE_KEYS = ("task_routes", "CELERY_ROUTES", "CELERY_TASK_ROUTES")
# Substrings a source must hold to be parsed at all (the cheap pre-filter, as the broker pass's).
_SEND_KEYWORDS = tuple(f".{m}(" for m in sorted(_OBJECT_METHODS)) + (
    "send_task(", "signature(", "subtask(", "Signature(", "add_periodic_task(") + _BEAT_KEYS
_TOPLEVEL_KEYWORDS = _SEND_KEYWORDS + (".task(", "shared_task(", "register_task(") + _ROUTE_KEYS
_MAX_NAME = 200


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


def _valid_name(name: str) -> bool:
    return bool(name) and len(name) <= _MAX_NAME and not any(c.isspace() for c in name) and "/" not in name


# -- reading the graph --------------------------------------------------------------------------


def _rows(writer: GraphWriter, cypher: str, params: dict | None = None) -> list:
    return writer.ro_query(cypher, params or {}).result_set


def _celery_modules(writer: GraphWriter) -> list[str]:
    """The `extern://python/celery[.x]` module placeholders: the graph imports Celery somewhere. None --
    the common case -- ends the pass after this one query."""
    return [str(mid) for (mid,) in _rows(
        writer, "MATCH (m:Module) WHERE m.id STARTS WITH $p RETURN m.id", {"p": _CELERY_MODULE})
        if str(mid) == _CELERY_MODULE or str(mid).startswith(_CELERY_MODULE + ".")]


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


def _literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kwarg(call: ast.Call, name: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


class _Context:
    """Who uses Celery: the module ids that import it (with the names they import), create the app, or
    import from a module that does."""

    def __init__(self, writer: GraphWriter, celery_ids: list[str], modules: dict[str, str]):
        self.imported: dict[str, set[str]] = defaultdict(set)  # module id -> names imported from celery
        for mid, names in ro_rows_chunked(
                writer, f"MATCH (x:{E}) WHERE x.id IN $ids MATCH (m)-[r:IMPORTS]->(x) RETURN m.id, r.names",
                {"ids": celery_ids}, "ids"):
            self.imported[str(mid)].update(str(n) for n in names or ())
        # `app = Celery(...)`, at module scope or in a factory function of the module
        apps = {_module_of(str(cid), modules) for label in ("Function", "Class") for (cid,) in _rows(
            writer, f"MATCH (f:{label} {{name: 'Celery'}}) WHERE f.id STARTS WITH $p "
            "MATCH (c)-[:CALLS]->(f) RETURN DISTINCT c.id", {"p": _CELERY_MODULE})} - {None}
        exporters = set(apps)
        if apps:  # a package re-exporting the app (`from .celery import app as celery_app`) shares it
            exporters.update(str(mid) for (mid,) in ro_rows_chunked(
                writer, f"MATCH (a:{E}) WHERE a.id IN $ids MATCH (p)-[:IMPORTS]->(a) RETURN DISTINCT p.id", {"ids": sorted(apps)},
                "ids"))
        self.aware = set(self.imported) | exporters
        if exporters:
            self.aware.update(str(mid) for (mid,) in ro_rows_chunked(
                writer, f"MATCH (e:{E}) WHERE e.id IN $ids MATCH (m)-[:IMPORTS]->(e) RETURN DISTINCT m.id",
                {"ids": sorted(exporters)}, "ids"))


def _is_task_decorator(expr: ast.expr, names: set[str], aware: bool) -> bool:
    """`@shared_task` / `@task` (imported from celery), or any `@<app>.task` / `@celery.shared_task` in a
    module that uses Celery."""
    if isinstance(expr, ast.Name):
        return expr.id in _TASK_DECORATORS and expr.id in names
    return isinstance(expr, ast.Attribute) and expr.attr in _TASK_DECORATORS and aware \
        and _dotted(expr) is not None


def _decorator_task(text: str, names: set[str], aware: bool) -> tuple[bool, str | None, str | None, bool]:
    """(is a task decorator, literal name=, literal queue=, name= given but not a literal)."""
    try:
        expr = ast.parse(text, mode="eval").body
    except SyntaxError:
        return False, None, None, False
    call = expr if isinstance(expr, ast.Call) else None
    if not _is_task_decorator(call.func if call else expr, names, aware):
        return False, None, None, False
    if call is None:
        return True, None, None, False
    name_node = _kwarg(call, "name")
    return True, _literal(name_node), _literal(_kwarg(call, "queue")), name_node is not None \
        and _literal(name_node) is None


# -- the pass -----------------------------------------------------------------------------------


def extract(writer: GraphWriter) -> CeleryLayer | None:
    """The Celery layer of the whole graph, or None when nothing imports Celery."""
    celery_ids = _celery_modules(writer)
    if not celery_ids:
        return None
    modules = {str(mid): str(dotted or "") for mid, dotted in _rows(
        writer, "MATCH (m) WHERE (m:Module OR m:Package) AND m.id STARTS WITH $p RETURN m.id, m.dotted_path",
        {"p": _PY})}
    ctx = _Context(writer, celery_ids, modules)
    layer = CeleryLayer()
    tasks: dict[str, _Task] = {}   # task object's qualified name -> task
    bound: dict[str, str] = {}     # subscriber id of a bound task / a task class's method owner -> object qname

    _function_tasks(writer, ctx, tasks, bound)
    _class_tasks(writer, ctx, modules, tasks, bound)
    toplevel = _toplevel_sources(writer)
    for mid, src in toplevel.items():
        if mid in ctx.aware:
            _toplevel_tasks(mid, modules.get(mid, ""), src, ctx, writer, tasks)
    settings = _settings_classes(writer)  # django-configurations style: settings as class attributes
    routes = _routes([*toplevel.values(), *(src for src, _ in settings.values())])
    for task in tasks.values():
        queue = task.queue or _route_queue(routes, task.name)
        layer.add("subscribes", task.node, task.name, task.how, task.resolution, queue)

    senders = _senders(writer)
    for mid, label in _module_labels(writer, toplevel):  # module-scope code sends too (a beat schedule)
        if _sends(toplevel[mid]):
            senders[(mid, label)] = toplevel[mid]
    placeholders = _placeholder_targets(writer, tasks)
    imports = _imports(writer, {_module_of(cid, modules) for cid, _ in senders} - {None})
    for (cid, label), src in senders.items():
        tree = _parse(src)
        if tree is None:
            continue
        mid = _module_of(cid, modules)
        _scan(tree, (cid, label), mid, modules.get(mid, "") if mid else "", ctx, tasks, bound,
              imports.get(mid, []), placeholders.get((cid, label), {}), layer)
    for node, (_, body) in settings.items():
        _beat(body, node, layer)
    for (cid, label), by_method in placeholders.items():  # resolved calls no parsed source accounted for
        for method, qnames in by_method.items():
            for q in qnames:
                layer.add("publishes", (cid, label), tasks[q].name, method, "object")
    return layer


def _function_tasks(writer: GraphWriter, ctx: _Context, tasks: dict[str, _Task], bound: dict[str, str]) -> None:
    for mid, fid, label, qname, decorators in _rows(
            writer,
            "MATCH (m)-[:HAS_FUNCTION]->(f:Function) WHERE f.id STARTS WITH $p AND f.decorators IS NOT NULL "
            "AND any(d IN f.decorators WHERE d CONTAINS 'task') "
            f"RETURN m.id, f.id, {semantic_label('f')}, f.qualified_name, f.decorators", {"p": _PY}):
        mid, qname = str(mid), str(qname or "")
        for text in decorators or ():
            is_task, name, queue, dynamic = _decorator_task(str(text), ctx.imported.get(mid, set()), mid in ctx.aware)
            if not is_task or dynamic or not qname:
                continue
            tasks[qname] = _Task(name or qname, (str(fid), str(label)), "decorator",
                                 "explicit" if name else "default", queue)
            if "bind=True" in str(text).replace(" ", ""):
                bound[str(fid)] = qname
            break


def _class_tasks(writer: GraphWriter, ctx: _Context, modules: dict[str, str], tasks: dict[str, _Task],
                 bound: dict[str, str]) -> None:
    """Classes deriving from Celery's Task, directly (`Task`, `celery.Task`, `app.Task` in a module using
    Celery) or through project classes (EXTENDS), with a `run` -- their own or inherited."""
    roots = {}
    for mid, cid, qname, bases, src in _rows(
            writer,
            "MATCH (m)-[:HAS_TYPE]->(c:Class) WHERE c.id STARTS WITH $p AND c.bases IS NOT NULL "
            "AND any(b IN c.bases WHERE b ENDS WITH 'Task') RETURN m.id, c.id, c.qualified_name, c.bases, c.source",
            {"p": _PY}):
        mid = str(mid)
        names = ctx.imported.get(mid, set())
        if any((b == "Task" and "Task" in names) or (str(b).endswith(".Task") and mid in ctx.aware)
               for b in map(str, bases or ())):
            roots[str(cid)] = (mid, str(qname or ""), src)
    if not roots:
        return
    classes = dict(roots)
    parent: dict[str, str] = {}
    frontier = set(roots)
    for _ in range(8):  # project subclasses of a task class, a few levels down
        rows = ro_rows_chunked(
            writer, f"MATCH (c:{E}) WHERE c.id IN $ids MATCH (m)-[:HAS_TYPE]->(s:Class)-[:EXTENDS]->(c:Class) "
            "RETURN s.id, c.id, m.id, s.qualified_name, s.source", {"ids": sorted(frontier)}, "ids")
        frontier = set()
        for sid, cid, mid, qname, src in rows:
            sid = str(sid)
            if sid not in classes:
                classes[sid] = (str(mid), str(qname or ""), src)
                parent[sid] = str(cid)
                frontier.add(sid)
        if not frontier:
            break
    runs = {str(cid): (str(rid), str(lbl)) for cid, rid, lbl in ro_rows_chunked(
        writer, f"MATCH (c:{E}) WHERE c.id IN $ids MATCH (c:Class)-[:HAS_METHOD]->(r:Method {{name: 'run'}}) "
        f"RETURN c.id, r.id, {semantic_label('r')}", {"ids": sorted(classes)}, "ids")}
    methods = defaultdict(list)
    for cid, rid in ro_rows_chunked(
            writer, f"MATCH (c:{E}) WHERE c.id IN $ids MATCH (c:Class)-[:HAS_METHOD]->(r:Method) RETURN c.id, r.id",
            {"ids": sorted(classes)}, "ids"):
        methods[str(cid)].append(str(rid))
    for cid, (mid, qname, src) in classes.items():
        run, cur = runs.get(cid), cid
        while run is None and cur in parent:
            cur = parent[cur]
            run = runs.get(cur)
        if run is None or not qname:
            continue  # an abstract base: no body to run
        name = _class_name(src)
        tasks[qname] = _Task(name or qname, run, "class", "explicit" if name else "default")
        for rid in methods.get(cid, ()):
            bound[rid] = qname


def _class_name(src) -> str | None:
    tree = _parse(str(src or ""))
    cls = tree.body[0] if tree and tree.body and isinstance(tree.body[0], ast.ClassDef) else None
    for stmt in cls.body if cls else ():
        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "name" for t in stmt.targets):
            return _literal(stmt.value)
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
        body = ast.Module(body=[s for s in cls.body if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                                             ast.ClassDef))], type_ignores=[])
        out[(str(cid), str(lbl))] = (ast.unparse(body), body)
    return out


def _module_labels(writer: GraphWriter, toplevel: dict[str, str]) -> list[tuple[str, str]]:
    if not toplevel:
        return []
    return [(str(mid), str(lbl)) for mid, lbl in ro_rows_chunked(
        writer, f"MATCH (m:{E}) WHERE m.id IN $ids RETURN m.id, {semantic_label('m')}", {"ids": sorted(toplevel)}, "ids")
        if lbl in ("Module", "Package")]


def _toplevel_tasks(mid: str, dotted: str, src: str, ctx: _Context, writer: GraphWriter,
                    tasks: dict[str, _Task]) -> None:
    """`x = app.task(fn)`, `x = app.task(name="n")(fn)`, `app.register_task(Cls())` at module scope."""
    tree = _parse(src)
    if tree is None:
        return
    names = ctx.imported.get(mid, set())
    found: list[tuple[str | None, str, str | None, str | None, str]] = []  # (alias, target, name, queue, how)
    for stmt in tree.body:
        value = stmt.value if isinstance(stmt, (ast.Assign, ast.Expr)) else None
        alias = stmt.targets[0].id if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
            and isinstance(stmt.targets[0], ast.Name) else None
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        if isinstance(func, ast.Attribute) and func.attr == "register_task" and value.args \
                and isinstance(value.args[0], ast.Call) and isinstance(value.args[0].func, ast.Name):
            found.append((alias, value.args[0].func.id, None, None, "register_task"))
        elif isinstance(func, ast.Call) and _is_task_decorator(func.func, names, True) and value.args \
                and isinstance(value.args[0], ast.Name):       # app.task(name="n")(fn)
            if _kwarg(func, "name") is None or _literal(_kwarg(func, "name")):
                found.append((alias, value.args[0].id, _literal(_kwarg(func, "name")),
                              _literal(_kwarg(func, "queue")), "app.task()"))
        elif _is_task_decorator(func, names, True) and value.args and isinstance(value.args[0], ast.Name):
            if _kwarg(value, "name") is None or _literal(_kwarg(value, "name")):
                found.append((alias, value.args[0].id, _literal(_kwarg(value, "name")),
                              _literal(_kwarg(value, "queue")), "app.task()"))
    if not found:
        return
    qnames = [f"{dotted}.{target}" if dotted else target for _, target, _, _, _ in found]
    nodes = {str(q): (str(i), str(lbl)) for q, i, lbl in ro_rows_chunked(
        writer, f"MATCH (m:{E} {{id: $mid}})-[:HAS_FUNCTION]->(f:Function) WHERE f.qualified_name IN $q "
        f"RETURN f.qualified_name, f.id, {semantic_label('f')}", {"mid": mid, "q": qnames}, "q")}
    for (alias, target, name, queue, how), q in zip(found, qnames):
        if how == "register_task":
            task = tasks.get(q)  # the class is a task already (it derives from Task)
            if task and alias:
                tasks[f"{dotted}.{alias}" if dotted else alias] = task
            continue
        node = nodes.get(q)
        if node is None:
            continue
        task = tasks.get(q) or _Task(name or q, node, how, "explicit" if name else "default", queue)
        tasks[q] = task
        if alias:
            tasks[f"{dotted}.{alias}" if dotted else alias] = task


def _routes(sources) -> list[tuple[str, str]]:
    """(task name or glob, queue) from literal `task_routes` dicts: `{"proj.tasks.add": {"queue": "q"}}`
    or `{"proj.tasks.*": "q"}`."""
    out = []
    for src in sources:
        if not any(k in src for k in _ROUTE_KEYS):
            continue
        tree = _parse(src)
        for node in ast.walk(tree) if tree else ():
            target = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.keyword) and node.arg in _ROUTE_KEYS:
                target, value = node, node.value
            else:
                continue
            key = target.arg if isinstance(target, ast.keyword) else (_dotted(target) or "").rsplit(".", 1)[-1]
            if key not in _ROUTE_KEYS or not isinstance(value, ast.Dict):
                continue
            for k, v in zip(value.keys, value.values):
                pattern = _literal(k)
                queue = _literal(v) or (_literal(_dict_get(v, "queue")) if isinstance(v, ast.Dict) else None)
                if pattern and queue:
                    out.append((pattern, queue))
    return out


def _dict_get(d: ast.Dict, key: str) -> ast.expr | None:
    return next((v for k, v in zip(d.keys, d.values) if _literal(k) == key), None)


def _route_queue(routes: list[tuple[str, str]], name: str) -> str | None:
    for pattern, queue in routes:
        if pattern == name or (any(c in pattern for c in "*?[") and fnmatch.fnmatchcase(name, pattern)):
            return queue
    return None


def _sends(src: str) -> bool:
    return any(k in src for k in _SEND_KEYWORDS)


def _senders(writer: GraphWriter) -> dict[tuple[str, str], str]:
    conds = " OR ".join(f"c.source CONTAINS '{k}'" for k in _SEND_KEYWORDS)
    return {(str(cid), str(lbl)): str(src) for cid, lbl, src in _rows(
        writer, "MATCH (c) WHERE (c:Function OR c:Method) AND c.id STARTS WITH $p AND c.source IS NOT NULL "
        f"AND ({conds}) RETURN c.id, {semantic_label('c')}, c.source", {"p": _PY}) if src}


def _placeholder_targets(writer: GraphWriter, tasks: dict[str, _Task]) -> dict[tuple[str, str], dict[str, set[str]]]:
    """caller -> method -> task object qnames, from the Python ingestor's own CALLS to a `<task>.<method>`
    placeholder (it resolved the receiver, through import aliases too)."""
    if not tasks:
        return {}
    out: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for cid, lbl, method, qname in _rows(
            writer, "MATCH (c)-[:CALLS]->(p:Function) WHERE p.name IN $m AND p.id STARTS WITH 'extern://python/' "
            f"RETURN c.id, {semantic_label('c')}, p.name, p.qualified_name", {"m": sorted(_OBJECT_METHODS)}):
        q = str(qname or "").removesuffix(f".{method}")
        if q in tasks:
            out[(str(cid), str(lbl))][str(method)].add(q)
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


def _resolve(recv: str, dotted: str, imports: list[tuple[str, str]], local: dict[str, str],
             tasks: dict[str, _Task]) -> set[str]:
    """The task objects a receiver expression names: through an import in the function itself (`local`:
    name -> what it binds, exact), the module's own (`send` -> `<module>.send`), or through a module-level
    import (`imports`, whose names are the LOCAL ones -- the Module's IMPORTS edges): `from a.b import x`
    (`x` -> `a.b.x`), `import a.b` (`a.b.x`), `import a.b as m` (`m.x` -> `a.b.x`), `from a import b`
    (`b.x` -> `a.b.x`). `from a import b as m` keeps only `m`: `m.x` links when exactly one module right
    under `a` has a task `x`."""
    head, _, rest = recv.partition(".")
    if head in local:  # a function-level import shadows the module's names
        q = f"{local[head]}.{rest}" if rest else local[head]
        return {q} if q in tasks else set()
    found = set()
    own = f"{dotted}.{recv}" if dotted else recv
    if own in tasks:
        found.add(own)
    for name, target in imports:
        if name != head:
            continue
        cands = {f"{target}.{recv}"}
        if target == name or target.startswith(name + "."):
            cands.add(recv)                      # `import a.b`: the receiver is the full path
        if rest:
            cands.add(f"{target}.{rest}")        # `import a.b as m`: m.x
        hits = {c for c in cands if c in tasks}
        if not hits and rest and "." not in rest:  # `from a import b as m`: m.x is a.<one module>.x
            under = [q for q in tasks if q.startswith(f"{target}.") and q.endswith(f".{rest}")
                     and "." not in q[len(target) + 1:-len(rest) - 1]]
            hits = set(under) if len(under) == 1 else set()
        found.update(hits)
    return found


def _local_imports(tree: ast.Module, dotted: str, is_package: bool) -> dict[str, str]:
    """name -> the dotted path it binds, for the imports written inside a function (`from a.b import x
    as y` -> y: a.b.x; `import a.b as m` -> m: a.b; `import a.b` -> a: a; relative ones against the
    caller's module)."""
    out: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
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
                    out[a.asname or a.name] = f"{base}.{a.name}"
    return out


def _scan(tree: ast.Module, node: tuple[str, str], mid: str | None, dotted: str, ctx: _Context,
          tasks: dict[str, _Task], bound: dict[str, str], imports: list[tuple[str, str]],
          resolved: dict[str, set[str]], layer: CeleryLayer) -> None:
    names = ctx.imported.get(mid, set()) if mid else set()
    aware = mid in ctx.aware if mid else False
    local = _local_imports(tree, dotted, "/package/" in (mid or ""))
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent

    def contexts(n: ast.AST) -> list[str]:
        out, cur = [], n
        while id(cur) in parents:
            par = parents[id(cur)]
            if isinstance(par, ast.keyword) and par.arg in ("link", "link_error"):
                out.append(par.arg)
            elif isinstance(par, ast.BinOp) and isinstance(par.op, ast.BitOr):
                out.append("chain")
            elif isinstance(par, ast.Call) and cur is not par.func:
                fname = _dotted(par.func) or ""
                last = fname.rsplit(".", 1)[-1]
                if last in _CANVAS:
                    out.append(last)
                elif last == "add_periodic_task":
                    out.append("periodic")
            cur = par
        return out

    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        func = call.func
        queue = _literal(_kwarg(call, "queue"))
        if isinstance(func, ast.Attribute) and func.attr in _OBJECT_METHODS:
            recv = _dotted(func.value)
            targets: set[str] = set()
            if recv == "self" and node[0] in bound:
                targets.add(bound[node[0]])
            elif recv:
                targets = _resolve(recv, dotted, imports, local, tasks)
                if not targets:  # the ingestor's own resolution (an import alias), matched by method name
                    cands = resolved.get(func.attr, set())
                    targets = {q for q in cands if q.rsplit(".", 1)[-1] == recv.rsplit(".", 1)[-1]} or \
                        (set(cands) if len(cands) == 1 else set())
            if func.attr in ("signature", "subtask") and not targets:
                _string_send(call, node, "signature", names, aware, layer, contexts(call))
                continue
            for q in targets:
                opts = _kwarg(call, "options")
                q_queue = queue or (_literal(_dict_get(opts, "queue")) if isinstance(opts, ast.Dict) else None)
                for how in [func.attr, *contexts(call)]:
                    layer.add("publishes", node, tasks[q].name, how, "object", q_queue)
                resolved.get(func.attr, set()).discard(q)
        elif isinstance(func, ast.Attribute) and func.attr == "send_task":
            name = _literal(call.args[0]) if call.args else _literal(_kwarg(call, "name"))
            if name:
                for how in ["send_task", *contexts(call)]:
                    layer.add("publishes", node, name, how, "name", queue)
        elif (isinstance(func, ast.Name) and func.id in _SIGNATURE_FUNCS) or \
                (isinstance(func, ast.Attribute) and func.attr in _SIGNATURE_FUNCS):
            _string_send(call, node, "signature", names, aware, layer, contexts(call))
    _beat(tree, node, layer)


def _string_send(call: ast.Call, node: tuple[str, str], how: str, names: set[str], aware: bool,
                 layer: CeleryLayer, contexts: list[str] | None = None) -> None:
    """`signature("name")` (imported from celery) / `app.signature("name")` (a module using Celery)."""
    func = call.func
    ok = (isinstance(func, ast.Name) and func.id in names) or (isinstance(func, ast.Attribute) and aware)
    name = _literal(call.args[0]) if call.args else None
    if ok and name:
        for h in [how, *(contexts or [])]:
            layer.add("publishes", node, name, h, "name", _literal(_kwarg(call, "queue")))


def _beat(tree: ast.Module, node: tuple[str, str], layer: CeleryLayer) -> None:
    """`"task": "name"` in every dict a beat-schedule assignment, update or keyword holds."""
    for n in ast.walk(tree):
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
    for d in (n for n in ast.walk(value) if isinstance(n, ast.Dict)):
        name = _literal(_dict_get(d, "task"))
        if name:
            opts = _dict_get(d, "options")
            queue = _literal(_dict_get(opts, "queue")) if isinstance(opts, ast.Dict) else None
            layer.add("publishes", node, name, "beat", "name", queue)
    for call in (n for n in ast.walk(value) if isinstance(n, ast.Call)):  # dict(task="name", ...)
        if isinstance(call.func, ast.Name) and call.func.id == "dict":
            name = _literal(_kwarg(call, "task"))
            if name:
                layer.add("publishes", node, name, "beat", "name")
