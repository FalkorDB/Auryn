"""The Celery pass of the message-bus stitch (auryn-events): a task's sender is linked to the task's
body through the task name -- sender -PUBLISHES_TO-> Topic(name) <-SUBSCRIBES_TO- task, plus a derived
sender -INVOKES {via: "celery"}-> task. End to end over the real Python ingestor. Needs FalkorDB (the
conftest fixture)."""

from __future__ import annotations

import textwrap

import git
import pytest

from auryn.core import graph_queries, ingest
from auryn.core.graph_client import GraphWriter
from auryn.core.impact import impact_of_diff

CELERY_APP = """\
from celery import Celery

app = Celery("proj")
"""


def _write(root, files):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))


def _ingest(graph, root, files=None, name="proj", deep="off"):
    if files:
        _write(root, files)
    return ingest.ingest_directory(GraphWriter(graph), str(root), project_name=name, deep=deep,
                                   auto_install=False)


def _links(graph):
    """(qualified name or module path, relation, task name, how) for every Celery edge."""
    return sorted(
        (str(r[0]), r[1], r[2], tuple(r[3] or ())) for r in graph.query(
            "MATCH (a)-[r:PUBLISHES_TO|SUBSCRIBES_TO]->(t:Topic) WHERE r.provenance = 'celery' "
            "RETURN coalesce(a.qualified_name, a.dotted_path), type(r), t.name, r.how").result_set
    )


def _subs(graph):
    return {(r[0], r[1]) for r in graph.query(
        "MATCH (a)-[r:SUBSCRIBES_TO {provenance: 'celery'}]->(t:Topic) RETURN a.qualified_name, t.name").result_set}


def _pubs(graph):
    return {(r[0], r[1]) for r in graph.query(
        "MATCH (a)-[r:PUBLISHES_TO {provenance: 'celery'}]->(t:Topic) "
        "RETURN coalesce(a.qualified_name, a.dotted_path), t.name").result_set}


def _hops(graph):
    return {(r[0], r[1]) for r in graph.query(
        "MATCH (a)-[r:INVOKES {via: 'celery'}]->(b) RETURN coalesce(a.qualified_name, a.dotted_path), "
        "b.qualified_name").result_set}


@pytest.mark.parametrize("deep", ["off", "inline"])
def test_task_definitions_are_subscribers(graph, tmp_path, deep):
    _ingest(graph, tmp_path, {
        "proj/__init__.py": "",
        "proj/celery.py": CELERY_APP,
        "proj/tasks.py": """\
            from celery import shared_task
            from proj.celery import app

            @app.task
            def plain(x):
                return x

            @app.task(bind=True, name="custom.email", queue="mail")
            def email(self, to):
                return to

            @shared_task
            def cleanup():
                pass

            @shared_task(ignore_result=True)
            def report():
                pass
            """,
        "proj/more.py": """\
            import celery

            @celery.shared_task
            def other():
                pass
            """,
    }, deep=deep)
    assert _subs(graph) == {
        ("proj.tasks.plain", "proj.tasks.plain"),
        ("proj.tasks.email", "custom.email"),
        ("proj.tasks.cleanup", "proj.tasks.cleanup"),
        ("proj.tasks.report", "proj.tasks.report"),
        ("proj.more.other", "proj.more.other"),
    }
    row = graph.query("MATCH (:Function {name: 'email'})-[r:SUBSCRIBES_TO]->() RETURN r.resolution, r.queues, "
                      "r.how").result_set
    assert row == [["explicit", ["mail"], ["decorator"]]]
    assert graph.query("MATCH (t:Topic {name: 'proj.tasks.plain'}) RETURN t.id, t.provenance").result_set == \
        [["topic://celery/proj.tasks.plain", "celery"]]


def test_class_based_tasks(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "proj/__init__.py": "",
        "proj/celery.py": CELERY_APP,
        "proj/tasks.py": """\
            from celery import Task
            from proj.celery import app

            class Base(Task):
                def on_failure(self, *a):
                    pass

            class Resize(Base):
                name = "images.resize"
                def run(self, img):
                    return img

            class Crop(Resize):
                pass

            class Thumb(app.Task):
                def run(self, img):
                    return img

            resize = app.register_task(Resize())

            def go(img):
                resize.delay(img)
                Thumb().delay(img)
            """,
    })
    subs = _subs(graph)
    assert ("proj.tasks.Resize.run", "images.resize") in subs
    assert ("proj.tasks.Thumb.run", "proj.tasks.Thumb") in subs
    assert not any(t == "proj.tasks.Crop" for _, t in subs)      # Crop inherits run AND name
    assert ("proj.tasks.Resize.run", "images.resize") in subs
    assert not any(t == "proj.tasks.Base" for _, t in subs)       # no run: an abstract base
    assert ("proj.tasks.go", "images.resize") in _pubs(graph)    # through the register_task alias


def test_a_task_class_of_another_framework_is_not_a_celery_task(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "flow.py": """\
            import luigi
            from huey import RedisHuey
            from invoke import task

            huey = RedisHuey()

            class Load(luigi.Task):
                def run(self):
                    pass

            @huey.task()
            def ping():
                pass

            @task
            def build(c):
                pass

            def go():
                ping.delay()
                ping.s()
            """,
        "other.py": "import celery\n",  # Celery is imported somewhere else in the graph
    })
    assert _links(graph) == []


def test_function_call_form_and_module_scope_registration(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "proj/__init__.py": "",
        "proj/celery.py": CELERY_APP,
        "proj/tasks.py": """\
            from celery import shared_task
            from proj.celery import app

            def _send(to):
                return to

            def _purge():
                pass

            send = app.task(_send)
            purge = app.task(name="ops.purge")(_purge)
            again = shared_task(_purge)
            """,
        "proj/views.py": """\
            from proj.tasks import send, purge

            def signup(user):
                send.delay(user)
                purge.apply_async()
            """,
    })
    subs = _subs(graph)
    assert ("proj.tasks._send", "proj.tasks._send") in subs
    assert ("proj.tasks._purge", "ops.purge") in subs
    assert _hops(graph) >= {("proj.views.signup", "proj.tasks._send"), ("proj.views.signup", "proj.tasks._purge")}


TASKS = {
    "proj/__init__.py": "",
    "proj/celery.py": CELERY_APP,
    "proj/tasks.py": """\
        from celery import shared_task

        @shared_task
        def add(x, y):
            return x + y

        @shared_task
        def mul(x, y):
            return x * y

        @shared_task(bind=True)
        def retry_me(self):
            self.apply_async(countdown=5)

        @shared_task
        def on_error(*a):
            pass
        """,
}


def test_every_way_of_sending_a_task(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from celery import chain, chord, current_app, group, signature
        from proj.celery import app
        from proj.tasks import add, mul, on_error

        def delay():
            add.delay(1, 2)

        def apply_async():
            add.apply_async((1, 2), queue="hipri", link_error=on_error.s())

        def eager():
            mul.apply((1, 2))

        def sigs():
            return add.s(1), mul.si(2), add.signature((1, 2)), add.subtask((1, 2))

        def maps():
            add.map([(1, 2)])
            add.starmap([(1, 2)])
            add.chunks(zip(range(10), range(10)), 2)

        def by_name():
            app.send_task("proj.tasks.add", args=(1, 2))
            current_app.send_task("proj.tasks.mul")
            signature("proj.tasks.add")
            app.signature("proj.tasks.mul")

        def canvas():
            chain(add.s(1, 2), mul.s(3))()
            group(add.s(i, i) for i in range(3))()
            chord([add.s(1, 1)], mul.s(2))()
            (add.s(1, 2) | mul.s(4)).delay()
        """})
    links = {(a, t): how for a, rel, t, how in _links(graph) if rel == "PUBLISHES_TO"}
    assert links[("proj.views.delay", "proj.tasks.add")] == ("delay",)
    assert links[("proj.views.apply_async", "proj.tasks.add")] == ("apply_async",)
    assert links[("proj.views.apply_async", "proj.tasks.on_error")] == ("link_error", "s")
    assert links[("proj.views.eager", "proj.tasks.mul")] == ("apply",)
    assert links[("proj.views.sigs", "proj.tasks.add")] == ("s", "signature", "subtask")
    assert links[("proj.views.sigs", "proj.tasks.mul")] == ("si",)
    assert links[("proj.views.maps", "proj.tasks.add")] == ("chunks", "map", "starmap")
    assert links[("proj.views.by_name", "proj.tasks.add")] == ("send_task", "signature")
    assert links[("proj.views.by_name", "proj.tasks.mul")] == ("send_task", "signature")
    assert set(links[("proj.views.canvas", "proj.tasks.add")]) == {"chain", "chord", "group", "s"}
    assert set(links[("proj.views.canvas", "proj.tasks.mul")]) == {"chain", "chord", "s"}
    # a bound task re-sending itself publishes to its own topic (no self-loop INVOKES)
    assert ("proj.tasks.retry_me", "proj.tasks.retry_me") in links
    assert ("proj.tasks.retry_me", "proj.tasks.retry_me") not in _hops(graph)
    queues = graph.query("MATCH (:Function {name: 'apply_async'})-[r:PUBLISHES_TO]->(:Topic {name: 'proj.tasks.add'}) "
                         "RETURN r.queues, r.resolution").result_set
    assert queues == [[["hipri"], "object"]]
    assert graph.query("MATCH (:Function {name: 'by_name'})-[r:PUBLISHES_TO]->() RETURN DISTINCT r.resolution"
                       ).result_set == [["name"]]


def test_cross_module_imports_and_aliases(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        import proj.tasks
        import proj.tasks as tt
        from proj import tasks
        from proj import tasks as pt
        from proj.tasks import add as plus

        def go():
            proj.tasks.add.delay(1, 2)
            tt.mul.delay(1, 2)
            tasks.on_error.delay()
            plus.delay(3, 4)

        def aliased_package():
            pt.mul.delay(1, 2)  # `from a import b as m`: the edge doesn't say m is a.b, so no guess

        def local_imports():
            from proj.tasks import add as total
            from .tasks import on_error
            total.s(1, 2)
            on_error.delay()
        """, "proj/alias.py": """\
        from proj.tasks import mul as add

        def go():
            add.delay(1, 2)   # the ingestor's resolution of this call: mul, not the task named add
        """})
    pubs = _pubs(graph)
    assert {(a, t) for a, t in pubs if a == "proj.views.go"} == {
        ("proj.views.go", "proj.tasks.add"), ("proj.views.go", "proj.tasks.mul"),
        ("proj.views.go", "proj.tasks.on_error")}
    assert {t for a, t in pubs if a == "proj.views.aliased_package"} == set()
    assert {t for a, t in pubs if a == "proj.views.local_imports"} == {"proj.tasks.add", "proj.tasks.on_error"}
    assert {t for a, t in pubs if a == "proj.alias.go"} == {"proj.tasks.mul"}


def test_periodic_tasks(graph, tmp_path):
    _ingest(graph, tmp_path, {
        **TASKS,
        "proj/celery.py": """\
            from celery import Celery
            from celery.schedules import crontab
            from proj.tasks import mul

            app = Celery("proj")
            app.conf.beat_schedule = {
                "add-every-30": {"task": "proj.tasks.add", "schedule": 30.0, "options": {"queue": "beat"}},
            }

            @app.on_after_configure.connect
            def setup_periodic_tasks(sender, **kwargs):
                sender.add_periodic_task(10.0, mul.s(2, 2), name="every 10")
            """,
        "settings.py": """\
            CELERY_BEAT_SCHEDULE = {
                "nightly": {"task": "proj.tasks.on_error", "schedule": 3600},
            }
            CELERYBEAT_SCHEDULE = dict(old=dict(task="proj.tasks.mul", schedule=60))

            class Production:
                CELERY_BEAT_SCHEDULE = {"hourly": {"task": "proj.tasks.add", "schedule": 3600}}

                def unrelated(self):
                    return {"task": "proj.tasks.on_error"}
            """,
    })
    links = {(a, t): how for a, rel, t, how in _links(graph) if rel == "PUBLISHES_TO"}
    assert links[("proj.celery", "proj.tasks.add")] == ("beat",)
    assert links[("settings", "proj.tasks.on_error")] == ("beat",)
    assert links[("settings", "proj.tasks.mul")] == ("beat",)
    assert links[("proj.celery.setup_periodic_tasks", "proj.tasks.mul")] == ("periodic", "s")
    assert links[("settings.Production", "proj.tasks.add")] == ("beat",)   # a settings class's attribute
    assert ("settings.Production", "proj.tasks.on_error") not in links    # a dict in a method is no schedule
    assert ("proj.celery", "proj.tasks.add") in _hops(graph)
    assert graph.query("MATCH (m:Module {dotted_path: 'proj.celery'})-[r:PUBLISHES_TO]->() RETURN r.queues"
                       ).result_set == [[["beat"]]]


def test_task_routes_ride_on_the_task(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/celery.py": CELERY_APP + textwrap.dedent("""\
        app.conf.task_routes = {"proj.tasks.add": {"queue": "math"}, "proj.tasks.m*": "slow"}
        """)})
    rows = dict(graph.query("MATCH (a)-[r:SUBSCRIBES_TO {provenance: 'celery'}]->(t) RETURN t.name, r.queues"
                            ).result_set)
    assert rows["proj.tasks.add"] == ["math"] and rows["proj.tasks.mul"] == ["slow"]
    assert rows["proj.tasks.on_error"] is None


def test_what_is_not_statically_clear_is_not_linked(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from proj.celery import app
        from proj.tasks import add

        class Throttle:
            def delay(self, n):
                return n

            def s(self):
                return self

        def go(name, tenant):
            Throttle().delay(5)          # a .delay() that isn't Celery's
            Throttle().s()
            app.send_task(name)           # a name held in a variable
            app.send_task(f"proj.tasks.{name}")
            app.send_task("proj.tasks." + tenant)
            # add.delay(1, 2)
            # app.send_task("proj.tasks.mul")
        """})
    assert not [p for p in _pubs(graph) if p[0] == "proj.views.go"]
    assert graph.query("MATCH (t:Topic) WHERE t.name STARTS WITH 'proj.tasks.' AND NOT (t)<-[:SUBSCRIBES_TO]-() "
                       "RETURN t.name").result_set == []


def test_no_celery_in_the_graph_writes_nothing(graph, tmp_path):
    _ingest(graph, tmp_path, {"app.py": "def delay(x):\n    return x.delay(1)\n"})
    assert graph.query("MATCH (t:Topic) RETURN count(t)").result_set == [[0]]


def test_a_celery_task_and_a_kafka_topic_of_one_name_stay_apart(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "bus.py": """\
        def ship(producer):
            producer.send("proj.tasks.add", b"x")
        """})
    assert sorted(graph.query("MATCH (t:Topic {name: 'proj.tasks.add'}) RETURN t.id, t.provenance").result_set) == [
        ["topic://celery/proj.tasks.add", "celery"], ["topic://proj.tasks.add", "message-bus"]]


def test_a_producer_repo_meets_the_consumer_repo_by_name_in_either_order(graph, tmp_path):
    consumer = {"svc/__init__.py": "", "svc/tasks.py": """\
        from celery import shared_task

        @shared_task
        def charge(order_id):
            pass
        """}
    producer = {"web/checkout.py": """\
        from celery import Celery

        app = Celery("web")

        def pay(order_id):
            app.send_task("svc.tasks.charge", args=(order_id,))
        """}
    _ingest(graph, tmp_path / "producer", producer, name="web")
    assert _hops(graph) == set()
    _ingest(graph, tmp_path / "consumer", consumer, name="svc")
    assert _hops(graph) == {("web.checkout.pay", "svc.tasks.charge")}
    first = _links(graph)
    _ingest(graph, tmp_path / "producer", name="web")  # re-run from the other side: same layer
    assert _links(graph) == first


def test_traversals_cross_the_task_and_impact_leaves_the_hop_out(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from proj.tasks import add

        def checkout():
            charge()

        def charge():
            add.delay(1, 2)
        """})
    ids = dict(graph.query("MATCH (f:Function) WHERE f.name IN ['checkout', 'charge', 'add'] RETURN f.name, f.id"
                           ).result_set)
    rel = graph_queries.related(graph, ids["add"], "in", ["CALLS", "INVOKES"], max_depth=2)
    assert {n["id"] for n in rel["related"]} == {ids["charge"], ids["checkout"]}
    path = graph_queries.shortest_path(graph, ids["checkout"], ids["add"], directed=True)
    assert path["found"] and [e["type"] for e in path["edges"]] == ["CALLS", "INVOKES"]
    edge = next(e for e in path["edges"] if e["type"] == "INVOKES")
    assert edge["properties"]["via"] == "celery" and edge["properties"]["topics"] == ["proj.tasks.add"]
    # a sender does not depend on its task: changing the task does not report the sender as broken
    line = graph.query("MATCH (f:Function {name: 'add'}) RETURN f.line_start").result_set[0][0]
    report = impact_of_diff(graph, {"proj/tasks.py": [(line, line + 1)]})
    assert "charge" not in {a["name"] for a in report["impact"]["affected"]}


def _commit(repo_dir, message):
    repo = git.Repo.init(str(repo_dir), initial_branch="main") if not (repo_dir / ".git").exists() \
        else git.Repo(str(repo_dir))
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    repo.git.add(A=True)
    repo.index.commit(message)


def _layer(graph):
    queues = sorted((str(a), t, tuple(q or ())) for a, t, q in graph.query(
                        "MATCH (a)-[r:PUBLISHES_TO|SUBSCRIBES_TO {provenance: 'celery'}]->(t:Topic) "
                        "RETURN a.id, t.name, r.queues").result_set)
    return (_links(graph), sorted(_hops(graph)), queues,
            sorted(map(tuple, graph.query("MATCH (t:Topic) RETURN t.id, t.name").result_set)))


def test_incremental_resync_equals_a_full_ingest(graph, tmp_path):
    """A resync that re-parses only the changed files leaves the same Celery layer a full ingest of the
    final tree does: a renamed task, a removed send, a new beat entry, a changed route."""
    repo = tmp_path / "repo"
    _write(repo, {**TASKS, "proj/views.py": """\
        from proj.tasks import add, mul

        def go():
            add.delay(1, 2)
            mul.delay(1, 2)
        """, "settings.py": 'CELERY_BEAT_SCHEDULE = {"a": {"task": "proj.tasks.add"}}\n'})
    _commit(repo, "v1")
    _ingest(graph, repo)
    _write(repo, {
        "proj/views.py": """\
            from proj.tasks import add

            def go():
                add.delay(1, 2)
            """,
        "settings.py": 'CELERY_BEAT_SCHEDULE = {"a": {"task": "proj.tasks.mul"}}\n'
                       'CELERY_TASK_ROUTES = {"proj.tasks.mul": "slow"}\n',
        "proj/tasks.py": textwrap.dedent(TASKS["proj/tasks.py"]).replace(
            "@shared_task\ndef add", '@shared_task(name="math.add")\ndef add'),
    })
    _commit(repo, "v2")
    report = _ingest(graph, repo)
    py = next(r for r in report.languages if r.language == "python")
    assert py.result.files_cached >= 1  # the resync was incremental
    incremental = _layer(graph)

    graph.query("MATCH (n) DETACH DELETE n")
    _ingest(graph, repo)
    assert _layer(graph) == incremental
    assert ("proj.tasks.add", "SUBSCRIBES_TO", "math.add", ("decorator",)) in incremental[0]


def test_eager_apply_is_a_dependency(graph, tmp_path):
    """`.apply()` runs the task in the sender's process: its INVOKES is `celery-eager`, which
    impact_of_diff follows, while it leaves an asynchronous `.delay()` out."""
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from proj.tasks import add, mul

        def eager():
            return add.apply((1, 2)).get()

        def later():
            mul.delay(1, 2)
        """})
    vias = dict(((a, b), v) for a, b, v in graph.query(
        "MATCH (a)-[r:INVOKES]->(b) WHERE r.provenance = 'celery' RETURN a.name, b.name, r.via").result_set)
    assert vias[("eager", "add")] == "celery-eager" and vias[("later", "mul")] == "celery"
    lines = dict(graph.query("MATCH (f:Function) WHERE f.name IN ['add', 'mul'] RETURN f.name, f.line_start"
                             ).result_set)
    affected = {a["name"] for a in impact_of_diff(graph, {"proj/tasks.py": [(lines["add"] + 1, lines["add"] + 1)]}
                                                  )["impact"]["affected"]}
    assert "eager" in affected
    affected = {a["name"] for a in impact_of_diff(graph, {"proj/tasks.py": [(lines["mul"] + 1, lines["mul"] + 1)]}
                                                  )["impact"]["affected"]}
    assert "later" not in affected


def test_names_the_sender_binds_itself_and_nested_functions(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from proj.tasks import add, mul

        class Throttle:
            def delay(self, *a):
                return a

        def param(add):
            add.delay(1, 2)          # the parameter, not the task

        def local():
            mul = Throttle()
            mul.delay(1, 2)          # a local, not the task

        def outer():
            def inner():
                add.delay(1, 2)      # inner's send, not outer's
            return inner
        """})
    pubs = _pubs(graph)
    assert not {p for p in pubs if p[0] in ("proj.views.param", "proj.views.local", "proj.views.outer")}
    assert ("proj.views.outer.inner", "proj.tasks.add") in pubs


def test_a_name_that_is_not_a_literal_is_no_task(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "proj/__init__.py": "",
        "proj/celery.py": CELERY_APP,
        "proj/tasks.py": """\
            from celery import Task, shared_task
            from proj.celery import app

            NAME = "ops.dynamic"

            @shared_task(name=NAME)
            def dynamic():
                pass

            class Dyn(Task):
                name = NAME
                def run(self):
                    pass

            class Typed(Task):
                name: str = "ops.typed"
                def run(self):
                    pass
            """,
    })
    assert _subs(graph) == {("proj.tasks.Typed.run", "ops.typed")}


def test_one_function_registered_under_two_names(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "proj/__init__.py": "",
        "proj/celery.py": CELERY_APP,
        "proj/tasks.py": """\
            from proj.celery import app

            def _fn():
                pass

            first = app.task(name="first")(_fn)
            second = app.task(name="second")(_fn)

            def go():
                second.delay()
            """,
    })
    assert _subs(graph) == {("proj.tasks._fn", "first"), ("proj.tasks._fn", "second")}
    assert {t for a, t in _pubs(graph) if a == "proj.tasks.go"} == {"second"}


def test_only_names_bound_to_celery_count_in_a_module_using_another_framework_too(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/mixed.py": """\
        import luigi
        from celery import shared_task
        from huey import RedisHuey
        from proj.client import client

        huey = RedisHuey()

        @huey.task()
        def ping():
            pass

        class Load(luigi.Task):
            def run(self):
                pass

        @shared_task
        def real():
            pass

        def go():
            client.send_task("proj.tasks.add")      # someone else's send_task
            client.signature("proj.tasks.mul")
        """, "proj/client.py": "client = object()\n"})
    subs = {t for _, t in _subs(graph)}
    assert "proj.mixed.real" in subs and not {"proj.mixed.ping", "proj.mixed.Load"} & subs
    assert not [p for p in _pubs(graph) if p[0] == "proj.mixed.go"]


def test_an_app_re_exported_from_celery_counts(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "proj/__init__.py": "",
        "proj/celery.py": "from celery import current_app as app\n",
        "proj/tasks.py": """\
            from proj.celery import app

            @app.task
            def work():
                pass

            def go():
                app.send_task("proj.tasks.work")
            """,
    })
    assert _subs(graph) == {("proj.tasks.work", "proj.tasks.work")}
    assert ("proj.tasks.go", "proj.tasks.work") in _hops(graph)


def test_two_projects_with_one_qualified_name_keep_both_tasks(graph, tmp_path):
    for name, task in (("billing", "billing.charge"), ("shipping", "shipping.charge")):
        _ingest(graph, tmp_path / name, {"tasks.py": f"""\
            from celery import shared_task

            @shared_task(name="{task}")
            def charge():
                pass

            def go():
                charge.delay()
            """}, name=name)
    assert {t for _, t in _subs(graph)} == {"billing.charge", "shipping.charge"}
    rows = graph.query("MATCH (a)-[r:PUBLISHES_TO]->(t:Topic) RETURN a.id, t.name").result_set
    assert {(a.split("/")[2], t) for a, t in rows} == {("billing", "billing.charge"), ("shipping", "shipping.charge")}


def test_module_code_with_a_string_holding_a_comment_line(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "settings.py": '''\
        BANNER = """
        # not a comment
        """
        CELERY_BEAT_SCHEDULE = {"a": {"task": "proj.tasks.add"}}
        '''})
    assert ("settings", "proj.tasks.add") in _pubs(graph)


def test_a_failing_celery_pass_keeps_the_broker_layer_and_reports_the_error(graph, monkeypatch):
    from auryn.core.graph_model import GraphNode
    from auryn.ingestors.events import celery, stitch

    w = GraphWriter(graph)
    w.merge_node(GraphNode("Function", {"id": "py://a/ship"}, {"name": "ship",
                                                                "source": "def ship(p):\n    p.send('orders', x)\n"}))

    def boom(_writer):
        raise RuntimeError("down")

    monkeypatch.setattr(celery, "extract", boom)
    report = stitch.stitch(w)
    assert report["error"] == "Celery pass: RuntimeError: down" and report["publishes_edges"] == 1
    w.query("MATCH (n) DETACH DELETE n")
    assert stitch.stitch(w) == {"error": "Celery pass: RuntimeError: down"}


def test_review_round_two_edges(graph, tmp_path):
    """Spaced calls, an aliased Celery constructor, module-scope aliases, same-line sends, rebinding
    next to a function-level import, string sends through a parameter, a local `signature` import."""
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from celery import signature
        from proj.celery import app
        from proj.tasks import add, mul

        def spaced():
            add.delay (1, 2)

        def same_line():
            return add.apply_async((1,), queue="math"), mul.apply_async((2,), queue="mail")

        def rebound():
            from proj.tasks import add
            add = object()
            add.delay(1, 2)

        def by_param(app, signature):
            app.send_task("proj.tasks.add")
            signature("proj.tasks.mul")

        def local_signature():
            from celery import signature as sig
            sig("proj.tasks.on_error")

        def local_def():
            def add():
                pass
            add.delay()
        """, "other/__init__.py": "", "other/worker.py": """\
        from celery import Celery as C

        app = C("other")

        @app.task
        def job():
            pass

        send = app.task(name="other.send")(job)
        send.delay()
        """})
    pubs = _pubs(graph)
    assert ("proj.views.spaced", "proj.tasks.add") in pubs
    queues = {(a, t): qs for a, t, qs in graph.query(
        "MATCH (a)-[r:PUBLISHES_TO {provenance: 'celery'}]->(t:Topic) WHERE a.name = 'same_line' "
        "RETURN a.name, t.name, r.queues").result_set}
    assert queues == {("same_line", "proj.tasks.add"): ["math"], ("same_line", "proj.tasks.mul"): ["mail"]}
    assert not {p for p in pubs if p[0] in ("proj.views.rebound", "proj.views.by_param", "proj.views.local_def")}
    assert ("proj.views.local_signature", "proj.tasks.on_error") in pubs
    assert ("other.worker.job", "other.worker.job") in _subs(graph)
    assert ("other.worker", "other.send") in pubs


def test_task_routes_stay_in_their_project(graph, tmp_path):
    for name, queue in (("billing", "billing-q"), ("shipping", None)):
        routes = f'\napp.conf.task_routes = {{"*": {{"queue": "{queue}"}}}}\n' if queue else "\n"
        _ingest(graph, tmp_path / name, {"tasks.py": f"""\
            from celery import Celery

            app = Celery("{name}")
            {routes.strip()}

            @app.task(name="charge")
            def charge():
                pass
            """}, name=name)
    rows = graph.query("MATCH (f)-[r:SUBSCRIBES_TO {provenance: 'celery'}]->() RETURN f.id, r.queues").result_set
    assert {(fid.split("/")[2], tuple(q or ())) for fid, q in rows} == {("billing", ("billing-q",)), ("shipping", ())}


def test_review_round_three_edges(graph, tmp_path):
    """A lambda's parameter binds only in the lambda; module code that rebinds a task name; a
    function-level import of the project's app."""
    _ingest(graph, tmp_path, {**TASKS, "proj/views.py": """\
        from proj.tasks import add, mul

        def with_lambda():
            identity = lambda mul: mul.delay()   # the lambda's mul: not the task
            add.delay(1, 2)                      # the task (a lambda's parameter doesn't shadow it)
            return identity

        def local_app():
            from proj.celery import app
            app.send_task("proj.tasks.mul")
        """, "proj/rebind.py": """\
        from proj.tasks import add

        class Throttle:
            def delay(self):
                pass

        add = Throttle()
        add.delay()
        """})
    pubs = _pubs(graph)
    assert {t for a, t in pubs if a == "proj.views.with_lambda"} == {"proj.tasks.add"}
    assert ("proj.views.local_app", "proj.tasks.mul") in pubs
    assert not [p for p in pubs if p[0] == "proj.rebind"]


def test_review_round_four_edges(graph, tmp_path):
    _ingest(graph, tmp_path, {**TASKS, "proj/script.py": """\
        from celery import Celery
        from proj.tasks import add

        app = Celery("script"); app.conf.beat_schedule = {
            "job": {"task": "proj.tasks.retry_me", "kwargs": {"task": "proj.tasks.mul"}},
        }
        app.send_task("proj.tasks.on_error")
        later = lambda app: app.send_task("proj.tasks.mul")   # the lambda's app
        add.rate_limit = "10/m"
        add.delay(1, 2)

        def resend(self):
            self.apply_async(countdown=5)

        resend_task = app.task(bind=True)(resend)
        """, "proj/replaced.py": """\
        from proj.tasks import mul

        class Throttle:
            def delay(self):
                pass

        mul = Throttle()

        def go():
            mul.delay()
        """})
    pubs = _pubs(graph)
    assert {t for a, t in pubs if a == "proj.script"} == {"proj.tasks.retry_me", "proj.tasks.on_error", "proj.tasks.add"}
    assert ("proj.script.resend", "proj.script.resend") in pubs
    assert not [p for p in pubs if p[0].startswith("proj.replaced")]
