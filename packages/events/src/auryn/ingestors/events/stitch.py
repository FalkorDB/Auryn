"""Message/event-bus stitch -- ties a PUBLISHER to a SUBSCRIBER through the topic/queue they share, an
edge that otherwise does NOT exist in the graph at all (there is no call between them -- they are
decoupled by the broker). Unlike the gRPC/HTTP seams there is no generated contract to key off, so the
join key is the TOPIC NAME as written in the pub/sub call, and detection is deliberately a curated set
of higher-confidence broker patterns (Kafka/RabbitMQ/NATS/Redis/SNS-style) rather than every `.send(`.

Go callables (`go://` ids) get a second pattern set (see _extract_go): Go's broker APIs are capitalised
(`nc.Publish("order.placed", data)`, `rdb.Subscribe(ctx, "a", "b")`) and its Kafka clients name the topic
in a composite literal (`kafka.Message{Topic: "orders"}`, `sarama.ProducerMessage{Topic: "orders"}`) -- only
under the client's own package name, so another package's `Topic` field is no publish.
That set never runs on other languages, where a capitalised `Publish("x", ...)` is not reliably a broker
call.

Python Celery tasks get a pass of their own (celery.py): a task's sender is linked to the task through a
Topic keyed by the task name (`topic://celery/<name>`), with `provenance: "celery"` and a `celery` INVOKES.

Golden path:

    publisher -PUBLISHES_TO-> Topic <-SUBSCRIBES_TO- subscriber
    publisher -INVOKES {via: "message-bus", topics}-> subscriber   (derived, like the HTTP seam's)

Reads each callable's stored `source` (no file I/O, like auryn-orm). Comments are stripped first (a
commented-out publish must not mint an edge), only a COMPLETE string literal is accepted as a topic (a
concatenated `"orders." + tenant` is ignored, not captured as `orders.`), and a multi-topic
`subscribe(['a','b'])` / `@KafkaListener(topics={'a','b'})` links to EVERY topic. Idempotent +
order-independent (owns its whole Topic + PUBLISHES_TO/SUBSCRIBES_TO layer and its `message-bus` and
`celery` INVOKES edges). Heuristic by nature: only a string-literal topic is resolved (a topic held in a
variable/constant is not)."""

from __future__ import annotations

import logging
import re
from collections import defaultdict

from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, ro_rows_chunked, semantic_label
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from auryn.ingestors.events import celery

logger = logging.getLogger("auryn.events")

_SCHEMA = [NodeSchema(label="Topic", indexed_properties=("name",))]
_OWN_PROVENANCES = ("message-bus", celery.PROVENANCE)  # the INVOKES edges this stitch writes (and clears)

# A COMPLETE string-literal argument/element: a quoted run bounded on BOTH sides by an arg/list delimiter
# (or string ends), so a concatenation is never captured -- neither a trailing `"orders." + x` (no right
# delimiter) nor a leading `prefix + "orders"` inside a list (no left delimiter). The left boundary char
# is consumed; finditer's non-overlap shares the comma between adjacent list elements.
_ARG_STR = re.compile(r"""(?:^|[(\[{,=])\s*["']([^"']+)["']\s*(?=[)\]},]|$)""")
# Publish calls: producer.send/produce + generic/NATS/Redis .publish, each with a complete first string.
_SEND = re.compile(r"""\.(?:send|produce|publish)\s*\(\s*["']([^"']+)["']\s*(?=[,)])""")
_CONVERT = re.compile(r"\bconvertAndSend\s*\(([^)]*)\)")                         # Spring AMQP (routing key = last string)
_BASIC_PUB = re.compile(r"""\bbasic_publish\s*\([^)]*routing_key\s*=\s*["']([^"']+)["']""")  # pika
# Subscribe calls: a list or single topic; @KafkaListener/@RabbitListener topic/queue set; pika consume.
_SUBSCRIBE = re.compile(r"""\.subscribe\s*\(\s*(\[[^\]]*\]|["'][^"']*["'])""")
# Go-style CAPITALISED broker calls (NATS `nc.Publish("s", d)`, go-redis `rdb.Publish(ctx, "ch", m)`,
# `nc.Subscribe("s", cb)` / `nc.QueueSubscribe("s", "q", cb)`). The optional leading slot skips ONLY a
# `ctx`/`context.X()` first parameter (go-redis puts the topic 2nd) -- NOT an arbitrary variable, so
# `Publish(subject, "payload")` (variable topic, deferred) doesn't mis-capture the payload. The
# `(?=[,)])` after the closing quote (like `_SEND`) requires a COMPLETE literal, so a concatenated
# `"orders." + tenant` is ignored rather than captured as `orders.`. `_valid_topic` still gates junk.
_CTX = r"(?:ctx\w*|context\.\w+\([^)]*\))"  # a leading Go context argument
_SEND_CAP = re.compile(rf"""\.(?:Publish|Produce)\s*\(\s*(?:{_CTX}\s*,\s*)?["']([^"']+)["']\s*(?=[,)])""")
_SUBSCRIBE_CAP = re.compile(rf"""\.(?:Subscribe|QueueSubscribe)\s*\(\s*(?:{_CTX}\s*,\s*)?["']([^"']+)["']\s*(?=[,)])""")
_LISTENER = re.compile(r"""@(?:KafkaListener|RabbitListener)\s*\([^)]*(?:topics|queues)\s*=\s*(\{[^}]*\}|["'][^"']*["'])""")
_BASIC_CONSUME = re.compile(r"""\bbasic_consume\s*\([^)]*queue\s*=\s*["']([^"']+)["']""")

_KEYWORDS = (".send(", ".produce(", ".publish(", "convertAndSend", "basic_publish",
             ".subscribe(", "KafkaListener", "RabbitListener", "basic_consume",
             ".Publish(", ".Produce(", ".Subscribe(", ".QueueSubscribe(")  # Go-style capitalised

# Go -- run on `go://` callables only (see _extract), in place of the capitalised `_SEND_CAP` /
# `_SUBSCRIBE_CAP` pair, which it covers. Go calls are read argument by argument (_go_args: string-,
# rune- and bracket-aware), so a topic is only ever a WHOLE string-literal argument in the slot the
# client API gives it: a concatenation, a variable or a string inside an expression
# (`strings.ToUpper("orders")`) is never captured. A leading context argument is skipped: go-redis,
# JetStream and amqp091 take `(ctx, ...)` (`ctx`, `ctx1`, `s.ctx`, `r.Context()`, `context.Background()`).
# The receiver is a name chain (`nc.`, `s.nc.`) or an expression (`s.conn().`, `conns[i].`); group 1 is a
# name chain's first name (for the `expvar` exclusion).
_GO_CALL = re.compile(
    r"(?:(?<![\w.])(?:(\w+)\.)?(?:\w+\.)*|(?<=[)\]]\.)(?:\w+\.)*)"
    r"(Publish|PublishAsync|PublishWithContext|Produce|Subscribe|SubscribeSync|QueueSubscribe"
    r"|QueueSubscribeSync|ChanSubscribe|ChanQueueSubscribe|PullSubscribe|ConsumePartition|Consume"
    r"|ConsumeWithContext|SubscribeTopics|ConsumeTopics)\s*\(")
_GO_PUB_CALLS = frozenset({"Publish", "PublishAsync", "PublishWithContext", "Produce"})
# The first argument only (NATS QueueSubscribe's second string is the queue group).
_GO_FIRST_ARG_SUBS = frozenset({"SubscribeSync", "QueueSubscribe", "QueueSubscribeSync", "ChanSubscribe",
                                "ChanQueueSubscribe", "PullSubscribe", "ConsumePartition"})
_GO_CTX_ARG = re.compile(r"^(?:[\w.]*[cC]tx|(?:[\w.]*\.)?ctx\w*|context\.\w+\(.*\)|[\w.]+\.Context\(\))$",
                         re.DOTALL)
# amqp091's `mandatory, immediate` flags (3rd and 4th argument) are any bool expression (`false`, `m`,
# `!m`). A JetStream `js.Publish(subj, data, opts...)` with three options passes `nats.`/`jetstream.`
# option calls or a spread instead, so five arguments alone don't make a call amqp091.
_GO_JS_OPTION = re.compile(r"^(?:(?:nats|jetstream)\.\w+\s*\(.*|.*\.\.\.)$", re.DOTALL)
_GO_STRING = re.compile(r'^"((?:[^"\\\n]|\\.)*)"$|^`([^`]*)`$')
_GO_STRING_LIST = re.compile(r"^\[\]string\s*\{")
# Kafka composite literals, qualified by the client's own package name: kafka-go `kafka.Message{Topic: "x"}`, `kafka.Writer{...}`
# and `kafka.WriterConfig{...}`, sarama `sarama.ProducerMessage{...}` and franz-go `kgo.Record{...}`
# publish; kafka-go `kafka.ReaderConfig{Topic: "x"}` (or `GroupTopics: []string{...}`) subscribes. Only
# the literal's OWN top-level fields count. confluent-kafka-go takes the topic by pointer
# (`TopicPartition{Topic: &topic}`), a variable, so it is not resolved. Any other package's type with a
# `Topic` field (`pb.Message{Topic: "x"}`, a domain struct) is not a broker call, so only these
# package/type pairs count (an aliased client import is not followed).
_GO_LITERAL = re.compile(r"(?<![\w.])(kafka|sarama|kgo)\.(\w+)\s*\{")
_GO_LITERAL_TYPES = {
    "kafka": frozenset({"Message", "Writer", "WriterConfig", "Reader", "ReaderConfig"}),
    "sarama": frozenset({"ProducerMessage"}),
    "kgo": frozenset({"Record"}),
}
_GO_SUB_LITERALS = frozenset({"Reader", "ReaderConfig"})
_GO_FIELD = re.compile(r"^(\w+)\s*:\s*(.*)$", re.DOTALL)

_GO_KEYWORDS = (".Publish", ".Produce", "Subscribe", "Consume", "Topic")  # `Topic` also covers `Topic :`

_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT = re.compile(r"(?m)^[ \t]*(?:#|//).*$")       # a FULL-line comment (a commented-out call)
_TOPIC_RE = re.compile(r"^[A-Za-z0-9_][\w.\-:]{0,127}$")    # a topic name, not a path/URL; 1-char allowed


def _valid_topic(t: str) -> bool:
    """A captured string is plausibly a topic/queue name, not an HTTP route or arbitrary arg -- keeps the
    broader `.send(`/`.publish(` patterns from minting junk Topic nodes."""
    return bool(_TOPIC_RE.match(t)) and not t.lower().startswith(("http:", "https:"))


def _strip_comments(src: str) -> str:
    """Remove block comments and full-line `#`/`//` comments so a commented-out publish/subscribe call
    doesn't mint an edge. A trailing comment after real code is left (its line isn't comment-only)."""
    return _LINE_COMMENT.sub("", _BLOCK_COMMENT.sub(" ", src))


def _extract(src: str, go: bool = False) -> tuple[set[str], set[str]]:
    """(published topics, subscribed topics) for one callable's source -- comment-stripped, complete
    literals only, multi-topic lists expanded. `go` swaps the capitalised pair for the Go set (_extract_go)."""
    masked = None
    if go:
        src, masked = _go_lex(src)  # Go-aware: drops every comment, keeps `"/*"` and `"//"` in strings
    else:
        src = _strip_comments(src)
    pubs: set[str] = set()
    subs: set[str] = set()

    def scan(rx):  # Go: a shared-pattern match that starts inside a string literal is not code
        return (m for m in rx.finditer(src) if masked is None or masked[m.start()] == src[m.start()])

    for m in scan(_SEND):
        pubs.add(m.group(1))
    for m in () if go else _SEND_CAP.finditer(src):  # Go: the argument-aware _extract_go instead
        pubs.add(m.group(1))
    for m in scan(_CONVERT):
        strs = _ARG_STR.findall(m.group(1))
        if strs:
            pubs.add(strs[-1])  # convertAndSend(exchange, routingKey, msg): the routing key is the last string
    for m in scan(_BASIC_PUB):
        pubs.add(m.group(1))
    for m in scan(_SUBSCRIBE):
        subs.update(_ARG_STR.findall(m.group(1)))
    for m in () if go else _SUBSCRIBE_CAP.finditer(src):
        subs.add(m.group(1))
    for m in scan(_LISTENER):
        subs.update(_ARG_STR.findall(m.group(1)))
    for m in scan(_BASIC_CONSUME):
        subs.add(m.group(1))
    if go:
        _extract_go(src, masked, pubs, subs)
    return {t for t in pubs if _valid_topic(t)}, {t for t in subs if _valid_topic(t)}


def _extract_go(src: str, masked: str, pubs: set[str], subs: set[str]) -> None:
    """Add the topics the Go client calls and Kafka literals in `src` (comment-free) name. Calls and
    literals are found in `masked` (string contents blanked, same offsets), so one written inside a string
    (`` `kafka.Message{Topic: "x"}` ``) is not code; their arguments are read from `src`."""
    for m in _GO_CALL.finditer(masked):
        recv, name = m.group(1), m.group(2)
        if recv == "expvar":  # `expvar.Publish("name", v)` names a metric, not a topic
            continue
        args = _go_args(src, m.end() - 1)
        had_ctx = bool(args) and bool(_GO_CTX_ARG.match(args[0]))
        if had_ctx:
            args = args[1:]
        if not args:
            continue
        if name in _GO_PUB_CALLS:
            # amqp091 `ch.Publish(exchange, key, mandatory, immediate, msg)` (also `PublishWithContext`
            # after its ctx): five arguments, the routing key second -- never the exchange.
            amqp = (len(args) == 5 and name in ("Publish", "PublishWithContext")
                    and not any(_GO_STRING.match(a) or _GO_JS_OPTION.match(a) for a in args[2:]))
            slot = 1 if amqp else 0
            pubs.update(_go_strings(args[slot:slot + 1]))
        elif name in ("ConsumeTopics",) or (name == "Subscribe" and had_ctx):
            subs.update(_go_strings(args))  # franz-go / go-redis: every channel argument
        elif name in ("SubscribeTopics", "Consume") and _GO_STRING_LIST.match(args[0]):
            subs.update(_go_string_list(args[0]))  # confluent / sarama group
        elif name in _GO_FIRST_ARG_SUBS or name in ("Subscribe", "Consume", "ConsumeWithContext"):
            subs.update(_go_strings(args[:1]))  # NATS, confluent `Subscribe("t", nil)`, amqp091 queue
    for m in _GO_LITERAL.finditer(masked):
        if m.group(2) not in _GO_LITERAL_TYPES[m.group(1)]:
            continue
        found = subs if m.group(2) in _GO_SUB_LITERALS else pubs
        for field in _go_args(src, m.end() - 1):
            fm = _GO_FIELD.match(field)
            if fm is None:
                continue
            key, value = fm.group(1), fm.group(2).strip()
            if key == "Topic":
                found.update(_go_strings([value]))
            elif key == "GroupTopics" and found is subs:
                subs.update(_go_string_list(value))


def _go_string_list(expr: str) -> list[str]:
    """The string-literal elements of `expr` when ALL of it is one `[]string{...}` literal; an
    expression built from one (`[]string{"a", "b"}[1:]`) names topics we can't tell, so none."""
    if not _GO_STRING_LIST.match(expr):
        return []
    pieces, close = _go_args_span(expr, expr.index("{"))
    return _go_strings(pieces) if close == len(expr) - 1 else []


def _go_strings(args) -> list[str]:
    """The values of the arguments that are each one complete Go string literal (interpreted or raw)."""
    out = []
    for a in args:
        m = _GO_STRING.match(a)
        if m:
            out.append(m.group(1) if m.group(1) is not None else m.group(2))
    return out


_GO_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _go_lex(src: str) -> tuple[str, str]:
    """(code, masked) for Go source, both the same length as `src`. `code` has every `//` and `/* */`
    comment blanked (newlines kept), so a trailing comment can't join an argument or a field and a
    commented-out call is gone, while a `"/*"` or `"//"` inside a string, raw string or rune survives.
    `masked` is `code` with those literals' contents blanked too, for finding calls and literals."""
    code, masked = list(src), list(src)
    i, n = 0, len(src)

    def blank(a: int, b: int, bufs) -> None:
        for k in range(a, b):
            if src[k] != "\n":
                for buf in bufs:
                    buf[k] = " "

    while i < n:
        c = src[i]
        if src.startswith("//", i):
            end = src.find("\n", i)
            end = n if end < 0 else end
            blank(i, end, (code, masked))
            i = end
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end, (code, masked))
            i = end
        elif c == "`":
            end = src.find("`", i + 1)
            end = n if end < 0 else end
            blank(i + 1, end, (masked,))
            i = end + 1
        elif c in "\"'":
            j = i + 1
            while j < n and src[j] != c and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            end = min(j, n)
            blank(i + 1, end, (masked,))
            i = end + 1
        else:
            i += 1
    return "".join(code), "".join(masked)


def _go_args(src: str, open_idx: int) -> list[str]:
    return _go_args_span(src, open_idx)[0]


def _go_args_span(src: str, open_idx: int) -> tuple[list[str], int]:
    """The top-level, comma-separated pieces between `src[open_idx]` (an opening `(` or `{`) and its
    matching closer, each stripped; an empty trailing piece (a trailing comma) is dropped. Skips the
    contents of interpreted strings (with escapes), raw strings and rune literals, so a `"}"` or `","` in
    a payload doesn't end the list. Also returns the closer's index; an unterminated list yields ([], -1)."""
    closer = _GO_CLOSE[src[open_idx]]
    depth, i, start, pieces = 0, open_idx + 1, open_idx + 1, []
    n = len(src)
    while i < n:
        c = src[i]
        if c in "\"'":
            i += 1
            while i < n and src[i] != c and src[i] != "\n":
                i += 2 if src[i] == "\\" else 1
        elif c == "`":
            end = src.find("`", i + 1)
            if end < 0:
                return [], -1
            i = end
        elif c in _GO_CLOSE:
            depth += 1
        elif c in ")]}":
            if depth == 0:
                if c != closer:
                    return [], -1
                pieces.append(src[start:i].strip())
                return ([p for p in pieces if p] if pieces[-1] == "" else pieces), i
            depth -= 1
        elif c == "," and depth == 0:
            pieces.append(src[start:i].strip())
            start = i + 1
        i += 1
    return [], -1


def run(writer: GraphWriter, source, target_sha: str) -> dict | None:
    """GraphEnrichment entrypoint. `source`/`target_sha` unused (reads callables' `source` from the graph)."""
    return stitch(writer)


def stitch(writer: GraphWriter) -> dict | None:
    _clear_prior_layer(writer)
    callables = _read_callables(writer)

    topics: set[str] = set()
    edges: list[GraphEdge] = []
    n_pub = n_sub = 0
    # topic -> the (id, label) of every callable that publishes / subscribes to it, for INVOKES
    ends = {"PUBLISHES_TO": defaultdict(set), "SUBSCRIBES_TO": defaultdict(set)}
    for cid, clabel, src in callables:
        pubs, subs = _extract(src, go=cid.startswith("go://"))
        for rel, found in (("PUBLISHES_TO", pubs), ("SUBSCRIBES_TO", subs)):
            for topic in found:
                topics.add(topic)
                edges.append(GraphEdge(rel, clabel, {"id": cid}, "Topic", {"id": f"topic://{topic}"},
                                       {"provenance": "message-bus", "topic": topic}))
                ends[rel][topic].add((cid, clabel))
                n_pub += rel == "PUBLISHES_TO"
                n_sub += rel == "SUBSCRIBES_TO"
    invokes = _invokes_edges(ends["PUBLISHES_TO"], ends["SUBSCRIBES_TO"])
    nodes = [GraphNode("Topic", {"id": f"topic://{t}"}, {"name": t, "provenance": "message-bus"})
             for t in sorted(topics)]

    failed = None
    try:
        layer = celery.extract(writer)
    except Exception as e:  # the broker layer still gets written: one pass can't take down the other
        logger.exception("message-bus stitch: the Celery pass failed")
        layer, failed = None, {"error": f"Celery pass: {type(e).__name__}: {e}"}  # the next run retries
    report_celery = _celery_edges(layer, nodes, edges, invokes) if layer else None
    if not edges:
        return failed

    invokes = _without_other_stitches_pairs(writer, invokes)
    writer.setup_schema(_SCHEMA)
    writer.merge_nodes(nodes)
    writer.merge_edges(edges + invokes)
    report = {"topics": len(topics), "publishes_edges": n_pub, "subscribes_edges": n_sub,
              "invokes_edges": sum(e.properties["provenance"] != celery.PROVENANCE for e in invokes)}
    if report_celery:
        report["celery"] = {**report_celery,
                            "invokes_edges": sum(e.properties["provenance"] == celery.PROVENANCE for e in invokes)}
    if failed:
        report.update(failed)
    logger.info("message-bus stitch: %s", report)
    return report


def _celery_edges(layer: celery.CeleryLayer, nodes: list[GraphNode], edges: list[GraphEdge],
                  invokes: list[GraphEdge]) -> dict | None:
    """Add the Celery pass's Topic nodes, PUBLISHES_TO/SUBSCRIBES_TO edges and its `celery` INVOKES to the
    lists the stitch writes. A Celery topic is keyed by the task name under its own `topic://celery/`
    prefix, so a task and a Kafka topic of the same name stay apart. A pair the broker pass already
    links keeps that edge (one INVOKES per pair). The pair's INVOKES is `via: "celery"`, an
    asynchronous hop impact_of_diff leaves out, unless the sender runs the task eagerly (`.apply()`):
    `via: "celery-eager"` is a dependency."""
    ends = {"PUBLISHES_TO": defaultdict(set), "SUBSCRIBES_TO": defaultdict(set)}
    names: set[str] = set()
    counts = {"PUBLISHES_TO": 0, "SUBSCRIBES_TO": 0}
    for rel, side in (("PUBLISHES_TO", layer.publishes), ("SUBSCRIBES_TO", layer.subscribes)):
        for (nid, label), by_name in sorted(side.items()):
            for name, facts in sorted(by_name.items()):
                props = {"provenance": celery.PROVENANCE, "topic": name, "how": sorted(facts["how"]),
                         "resolution": facts["resolution"]}
                if facts["queues"]:
                    props["queues"] = sorted(facts["queues"])
                edges.append(GraphEdge(rel, label, {"id": nid}, "Topic", {"id": celery.TOPIC_PREFIX + name}, props))
                ends[rel][name].add((nid, label))
                names.add(name)
                counts[rel] += 1
    if not names:
        return None
    nodes.extend(GraphNode("Topic", {"id": celery.TOPIC_PREFIX + n}, {"name": n, "provenance": celery.PROVENANCE})
                 for n in sorted(names))
    taken = {(e.from_label, e.from_key["id"], e.to_label, e.to_key["id"]): e for e in invokes}
    own = []
    for e in _invokes_edges(ends["PUBLISHES_TO"], ends["SUBSCRIBES_TO"], via=celery.PROVENANCE):
        sent = layer.publishes[(e.from_key["id"], e.from_label)]
        eager = any(sent[t]["how"] & celery.EAGER_METHODS for t in e.properties["topics"])
        broker = taken.get((e.from_label, e.from_key["id"], e.to_label, e.to_key["id"]))
        if broker is not None:  # one INVOKES per pair: the broker's, a dependency if the task runs eagerly
            if eager:
                broker.properties["via"] = celery.EAGER_VIA
            continue
        if eager:  # a sender that runs the task in its own process (`.apply()`) depends on it
            e.properties["via"] = celery.EAGER_VIA
        own.append(e)
    invokes.extend(own)
    return {"tasks": len({n for n in ends["SUBSCRIBES_TO"]}), "topics": len(names),
            "publishes_edges": counts["PUBLISHES_TO"], "subscribes_edges": counts["SUBSCRIBES_TO"]}


def _invokes_edges(publishers: dict[str, set[tuple[str, str]]],
                    subscribers: dict[str, set[tuple[str, str]]], via: str = "message-bus") -> list[GraphEdge]:
    """A direct, traversable `publisher -[:INVOKES {via: "message-bus"}]-> subscriber` edge for every
    pair that shares a topic. The Topic node forms a "V" -- both sides point INTO it -- so a
    single-direction walk (`related`, `path_between`, traces, impact) stops at the topic. This collapses
    the V into one edge, as the HTTP and GraphQL seams do with their `INVOKES`. `via` tells it apart:
    the publisher never waits on, or depends on, its subscribers, so a dependency walk (impact_of_diff)
    leaves `via: "message-bus"` out (graph_queries.ASYNC_VIA) while the reachability walks follow it.
    Where an HTTP or GraphQL call also links the pair, the pair keeps that stitch's edge.

    One edge per pair, `topics` lists every topic they share. A callable that subscribes to its own
    topic gets no self-loop. Built from the same extraction as the raw edges, so it is a pure function
    of the current callables' source."""
    shared: dict[tuple[tuple[str, str], tuple[str, str]], set[str]] = defaultdict(set)
    for topic, pubs in publishers.items():
        for pub in pubs:
            for sub in subscribers.get(topic, ()):
                if pub != sub:  # (id, label): two nodes may share an id
                    shared[(pub, sub)].add(topic)
    return [
        GraphEdge("INVOKES", pub_label, {"id": pub_id}, sub_label, {"id": sub_id},
                  {"provenance": via, "via": via, "topics": sorted(found)})
        for ((pub_id, pub_label), (sub_id, sub_label)), found in sorted(shared.items())
    ]


def _without_other_stitches_pairs(writer: GraphWriter, invokes: list[GraphEdge]) -> list[GraphEdge]:
    """`invokes` less the pairs another stitch already links with its own INVOKES (an HTTP or GraphQL
    call between the same two callables). Those stitches run before this one (order), and a merge would
    take their edge over: its `via` would read "message-bus", so impact_of_diff would stop treating the
    call as a dependency, and this stitch's next clear would delete it. The pair keeps their edge."""
    if not invokes:
        return invokes
    rows = ro_rows_chunked(
        writer,
        f"MATCH (a:{SHARED_NODE_LABEL})-[r:INVOKES]->(b) WHERE a.id IN $ids "
        f"AND NOT coalesce(r.provenance, '') IN {list(_OWN_PROVENANCES)} "
        f"RETURN DISTINCT a.id, {semantic_label('a')}, b.id, {semantic_label('b')}",
        {"ids": sorted({e.from_key["id"] for e in invokes})},
        "ids",
    )
    taken = {tuple(row) for row in rows}  # (label, id) on both ends: two nodes may share an id
    return [e for e in invokes if (e.from_key["id"], e.from_label, e.to_key["id"], e.to_label) not in taken]


def _read_callables(writer: GraphWriter):
    """(id, label, source) for Function/Method nodes whose source mentions a broker call -- the cheap
    substring pre-filter keeps this from reading every function body in the graph. A Go callable also
    passes on a Go keyword."""
    conds = " OR ".join(f"c.source CONTAINS '{k}'" for k in _KEYWORDS)
    go_conds = " OR ".join(f"c.source CONTAINS '{k}'" for k in _GO_KEYWORDS)
    return [
        (str(cid), str(lbl), str(src)) for cid, lbl, src in writer.ro_query(
            f"MATCH (c) WHERE (c:Function OR c:Method) AND c.source IS NOT NULL "
            f"AND ({conds} OR (c.id STARTS WITH 'go://' AND ({go_conds}))) "
            f"RETURN c.id, {semantic_label('c')}, c.source"
        ).result_set if src
    ]


def _clear_prior_layer(writer: GraphWriter) -> None:
    """Drop this hook's whole layer so a re-run rebuilds from the current graph (idempotent). Runs
    before the early returns, so the last publish or subscribe removed from the code takes its
    derived INVOKES edges with it."""
    writer.query("MATCH ()-[r:PUBLISHES_TO]->() DELETE r")
    writer.query("MATCH ()-[r:SUBSCRIBES_TO]->() DELETE r")
    writer.query(f"MATCH ()-[r:INVOKES]->() WHERE r.provenance IN {list(_OWN_PROVENANCES)} DELETE r")
    writer.query("MATCH (n:Topic) DETACH DELETE n")
