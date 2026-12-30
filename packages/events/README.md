# auryn-events

Language-agnostic message/event-bus stitch for Auryn: a post-ingestion hook that ties a publisher to a subscriber through the topic/queue they share (publisher -PUBLISHES_TO-> Topic <-SUBSCRIBES_TO- subscriber) across Kafka/RabbitMQ/NATS/Redis-style brokers and Celery tasks -- a decoupled connection that has no call edge in the graph. It also writes a derived publisher -INVOKES {via: "message-bus", topics}-> subscriber edge, the same shortcut the HTTP and GraphQL seams write, so directed traversals (`related`, `path_between`, `ask`'s traces and impact answers) cross the topic. A publisher does not depend on its subscribers, so `impact_of_diff` leaves this hop out ([ADR 0006](https://github.com/FalkorDB/Auryn/blob/main/docs/adr/0006-http-call-endpoint-seam.md)). Depends only on auryn-core.

Go services are linked too: NATS/JetStream, go-redis, RabbitMQ (amqp091) and the Kafka clients kafka-go, sarama, confluent-kafka-go and franz-go, so a Go publisher and a Java or Python subscriber meet on one Topic. As in every language, only a string-literal topic is linked; a topic held in a variable (confluent-kafka-go's producer always takes `Topic: &topic`) is not.

## Celery

Python [Celery](https://docs.celeryq.dev/) tasks are linked the same way, keyed by the **task name** Celery routes a message by: `sender -PUBLISHES_TO-> Topic(task name) <-SUBSCRIBES_TO- task`, plus `sender -INVOKES {via: "celery", topics}-> task`. A Celery topic's id is `topic://celery/<task name>`, so a task and a Kafka topic of the same name stay apart. Like a message-bus hop, `impact_of_diff` leaves the `celery` hop out; a sender that runs the task in its own process (`.apply()`) depends on it, so its edge is `via: "celery-eager"`, which `impact_of_diff` follows.

- **Tasks:** a module-level function decorated `@app.task`, `@app.task(...)`, `@shared_task` or `@celery.task` (`bind=True` too), a class deriving from Celery's `Task` (directly or through project classes) with a `run` method, and `x = app.task(fn)` / `app.register_task(Cls())` in a module's top-level code. The name is a literal `name=` (or the class's own or inherited `name = "..."`), else Celery's default, `<module>.<function>`; a name given but not as a literal leaves the task out. Celery is recognised by the names a module binds to it: what it imports from `celery`, the app it creates (`app = Celery()` or `app = make_app()`), and names it imports from a module that does. `@x.task`, an `x.Task` base, `x.send_task()` and `x.signature()` count only on such a name, so Huey's `@huey.task()`, Invoke's `@task` or a `luigi.Task` is no Celery task, even next to Celery code.
- **Sends:** `.delay()`, `.apply_async()`, `.apply()`, `.s()`, `.si()`, `.signature()`, `.map()`, `.starmap()`, `.chunks()` on a task object that resolves statically (the Python ingestor's own resolution of that call, import aliases included; a function-level import; the module's own task; a module-level import; `self` in a bound task). A name the function binds itself (a parameter, a local) is not the module's task, and a nested function's sends are its own. `from pkg import mod as m; m.task.delay()` is not linked: the import edge keeps the local name `m`, not which module it is; `send_task("name")`, `signature("name")`, `app.signature("name")` with a string literal; `chain`/`group`/`chord`/`|` pipes, `link=`/`link_error=` callbacks and `add_periodic_task()` are named in the edge's `how`.
- **Periodic:** each `"task": "name"` of a `beat_schedule` / `CELERYBEAT_SCHEDULE` / `CELERY_BEAT_SCHEDULE`, in a module's top-level code, a function or a settings class: the module (or function, or class) publishes, `how: ["beat"]`.
- **Routing:** a literal `queue=` (on a send, a task decorator, a beat entry's `options`) or a `task_routes` entry (globs too) is the edge's `queues`.

Each edge says how sure it is: a publish edge's `resolution` is `object` (a resolved task object) or `name` (a string literal), a task's is `explicit` (a literal name) or `default` (the module path). A name in a variable, an f-string or a concatenation is not linked, nor is a `.delay()` on anything that isn't a task. The layer is re-derived from the whole graph on every run, so a producer repo's `send_task("svc.tasks.charge")` meets the consumer repo's `charge` task in whichever order the two are ingested.

Part of [Auryn](https://github.com/FalkorDB/Auryn), which turns a codebase into a queryable knowledge graph for AI agents.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[events]"            # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/events/LICENSE).
