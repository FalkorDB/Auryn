"""The user's own embedding API (`[embeddings]` url/model in config.toml, `auryn embedder set`).

A fake `POST /embeddings` server on 127.0.0.1 stands in for OpenAI / Ollama / vLLM, so every test
runs offline. Covers: the config section, how `get_embedder` picks the embedder, the HTTP client's
answers to each kind of API failure, the guard that keeps two models' vectors out of one graph,
`search_code`'s messages, and the `auryn embedder` commands.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from auryn.core import app_config
from auryn.core.app_config import (
    EmbedEndpoint,
    load_config,
    set_embed_endpoint,
    set_embed_mode,
)
from auryn.core.embeddings import embedder_identity, get_embedder
from auryn.core.embeddings.embedder import FastEmbedEmbedder
from auryn.core.embeddings.http import EmbeddingAPIError, HttpEmbedder, is_local_url
from click.testing import CliRunner


# ── a fake embeddings API ──────────────────────────────────────────────────────────────────────
class FakeAPI:
    """Answers `POST /v1/embeddings` with `dim`-size vectors (one per input, in reverse `index`
    order to prove the client sorts). `script` is a list of (status, body, headers) answers used
    first, one per request; after it runs out every request succeeds."""

    def __init__(self, dim: int = 4):
        self.dim = dim
        self.script: list[tuple[int, object, dict]] = []
        self.requests: list[dict] = []
        self.too_long_over: int | None = None  # answer 400 "too long" for any input longer than this
        self.extra_length = 0  # advertise this many more body bytes than are sent (a cut-off answer)
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                api.requests.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})
                if api.script:
                    status, payload, headers = api.script.pop(0)
                elif api.too_long_over is not None and any(len(t) > api.too_long_over for t in body["input"]):
                    status, payload, headers = 400, {"error": {"message": "input length exceeds the context length"}}, {}
                else:
                    data = [{"index": i, "embedding": [float(len(t) % 7), 1.0] + [0.5] * (api.dim - 2)}
                            for i, t in enumerate(body["input"])]
                    status, payload, headers = 200, {"data": list(reversed(data))}, {}
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw) + api.extra_length))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def endpoint(self, **kw) -> EmbedEndpoint:
        return EmbedEndpoint(url=self.url, model=kw.pop("model", "fake-embed"), **kw)


@pytest.fixture
def api():
    fake = FakeAPI()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def _embedder(endpoint, **kw):
    sleeps: list[float] = []
    return HttpEmbedder(endpoint, sleep=sleeps.append, **kw), sleeps


# ── config ─────────────────────────────────────────────────────────────────────────────────────
def test_endpoint_round_trips_and_keeps_the_embed_mode():
    set_embed_mode("inline")
    set_embed_endpoint(EmbedEndpoint(url="http://localhost:11434/v1", model="nomic-embed-text", dim=768,
                                     api_key_env="MY_KEY", query_prefix="search_query: "))
    cfg = load_config()
    assert cfg.embed_mode == "inline"
    assert cfg.embed_endpoint == EmbedEndpoint(url="http://localhost:11434/v1", model="nomic-embed-text", dim=768,
                                               api_key_env="MY_KEY", query_prefix="search_query: ")
    assert "MY_KEY" in app_config.config_path().read_text()  # the variable's name, never a key

    set_embed_endpoint(None)
    assert load_config().embed_endpoint is None
    assert load_config().embed_mode == "inline"


@pytest.mark.parametrize("section", [
    'url = "http://x/v1"',  # no model
    'model = "m"',  # no url
    'url = 3\nmodel = "m"',  # wrong type
    'url = "not-a-url"\nmodel = "m"',  # no scheme, no host
    'url = "ftp://host/v1"\nmodel = "m"',  # not http(s)
    'url = "http://host:notaport/v1"\nmodel = "m"',  # bad port
    'url = "https://u:p@host/v1"\nmodel = "m"',  # credentials in the URL
])
def test_an_unusable_endpoint_falls_back_to_the_built_in_model(section):
    path = app_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[embeddings]\n{section}\n")
    assert load_config().embed_endpoint is None


# ── which embedder ─────────────────────────────────────────────────────────────────────────────
def test_get_embedder_order_env_then_config_then_built_in(monkeypatch, api):
    monkeypatch.delenv("AURYN_EMBED_MODEL", raising=False)
    assert isinstance(get_embedder(), FastEmbedEmbedder)
    before = embedder_identity()

    set_embed_endpoint(api.endpoint(dim=4))
    chosen = get_embedder()
    assert isinstance(chosen, HttpEmbedder)
    assert chosen.model_id == f"fake-embed@127.0.0.1:{api.server.server_address[1]}/v1"
    assert embedder_identity() != before  # long-lived callers notice the change

    monkeypatch.setenv("AURYN_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    assert get_embedder().model_id == "BAAI/bge-small-en-v1.5"  # the environment wins
    assert get_embedder("explicit/model").model_id == "explicit/model"


# ── the HTTP embedder ──────────────────────────────────────────────────────────────────────────
def test_embeds_in_batches_in_order_with_prefixes_and_key(api, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "sk-test")
    emb, _ = _embedder(api.endpoint(api_key_env="FAKE_KEY", document_prefix="doc: ", query_prefix="q: "), max_batch=2)
    vectors = emb.embed(["a", "bb", "ccc"])
    assert [v[0] for v in vectors] == [float(len("doc: a") % 7), float(len("doc: bb") % 7), float(len("doc: ccc") % 7)]
    assert emb.dim == 4  # learned from the first answer
    assert [len(r["body"]["input"]) for r in api.requests] == [2, 1]
    assert api.requests[0]["path"] == "/v1/embeddings"
    assert api.requests[0]["body"]["model"] == "fake-embed"
    assert api.requests[0]["auth"] == "Bearer sk-test"

    emb.embed_query("find x")
    assert api.requests[-1]["body"]["input"] == ["q: find x"]


def test_a_missing_key_variable_is_named(api, monkeypatch):
    monkeypatch.delenv("NOT_SET_KEY", raising=False)
    emb, _ = _embedder(api.endpoint(api_key_env="NOT_SET_KEY"))
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "no_key" and "NOT_SET_KEY" in str(err.value)
    assert api.requests == []  # nothing sent without the key


@pytest.mark.parametrize("status, body, kind", [
    (401, {"error": {"message": "Incorrect API key provided"}}, "auth"),
    (403, {"error": "forbidden"}, "auth"),
    (402, {"error": "payment required"}, "quota"),
    (429, {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}, "quota"),
    (404, {"error": "model 'nope' not found"}, "bad_response"),
    (200, b"<html>not an api</html>", "bad_response"),
    (200, {"data": "nope"}, "bad_response"),
])
def test_failures_that_wont_pass_on_their_own_stop_at_once(api, status, body, kind):
    api.script = [(status, body, {})]
    emb, sleeps = _embedder(api.endpoint())
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == kind
    assert not err.value.retryable and sleeps == [] and len(api.requests) == 1
    if kind == "auth":
        assert "127.0.0.1" in str(err.value) and str(status) in str(err.value)


def test_rate_limit_waits_as_asked_then_continues(api):
    api.script = [(429, {"error": "slow down"}, {"Retry-After": "7"})]
    emb, sleeps = _embedder(api.endpoint())
    assert len(emb.embed(["a"])) == 1
    assert sleeps == [7.0] and len(api.requests) == 2


def test_server_errors_retry_with_backoff_then_give_up(api):
    api.script = [(503, {"error": "busy"}, {})] * 4
    emb, sleeps = _embedder(api.endpoint(), max_retries=3)
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "server" and err.value.retryable
    assert sleeps == [1.0, 2.0, 4.0]


def test_unreachable_api_is_reported_without_a_traceback_dump():
    emb, sleeps = _embedder(EmbedEndpoint(url="http://127.0.0.1:9/v1", model="m"), max_retries=1)
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "unreachable" and "127.0.0.1:9" in str(err.value)
    assert sleeps == [1.0]


def test_too_long_text_is_found_and_cut(api):
    api.too_long_over = 600
    emb, _ = _embedder(api.endpoint())
    vectors = emb.embed(["short", "x" * 2000, "also short"])
    assert len(vectors) == 3
    sent = [len(r["body"]["input"][0]) for r in api.requests if len(r["body"]["input"]) == 1]
    assert 500 in sent  # 2000 -> 1000 -> 500 chars, then accepted


def test_a_size_change_is_refused(api):
    emb, _ = _embedder(api.endpoint(dim=8))
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "dim" and "4-dimension" in str(err.value) and "expects 8" in str(err.value)


def test_local_url():
    assert is_local_url("http://localhost:11434/v1")
    assert is_local_url("http://127.0.0.1:8080")
    assert is_local_url("http://ollama.localhost/v1")
    assert not is_local_url("https://api.openai.com/v1")


# ── one model per graph ────────────────────────────────────────────────────────────────────────
from auryn.core.embeddings.worker import (
    EmbedModelMismatch,
    embed_graph,
    model_conflict,
    reembed_all,
)
from auryn.core.graph_client import FalkorDBConfig, GraphWriter, connect_client


class Toy:
    """A local-model stand-in: `dim`-size vectors, a chosen model id."""

    def __init__(self, model_id="toy-a", dim=4):
        self.model_id, self.dim = model_id, dim

    def embed(self, texts):
        return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]

    def embed_query(self, text):
        return self.embed([text])[0]


@pytest.fixture
def writer(tmp_path):
    pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")
    config = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "e.db"), graph_name="endpoint_test")
    w = GraphWriter(connect_client(config).select_graph(config.graph_name))
    w.query("CREATE (:Project {id:'python://p', name:'p'}), "
            "(:Function {id:'f1', name:'connect', qualified_name:'db.connect', doc:'Open a connection.', source:'def connect(): ...'})")
    return w


def _add_function(writer, fid):
    writer.query(f"CREATE (:Function {{id:'{fid}', name:'{fid}', source:'def {fid}(): ...'}})")


def test_the_graph_records_its_model_and_refuses_another(writer):
    embed_graph(writer, Toy("toy-a"))
    assert writer.recorded_embed_models() == {"toy-a"}
    assert writer.vector_index_dim() == 4

    _add_function(writer, "f2")
    with pytest.raises(EmbedModelMismatch, match="toy-a.*--reembed"):
        embed_graph(writer, Toy("toy-b"))  # same size, other model: still refused
    assert writer.ro_query("MATCH (n {id:'f2'}) RETURN n.embedding IS NULL").result_set == [[True]]

    stats = reembed_all(writer, Toy("toy-b", dim=6))
    assert stats.embedded == 2
    assert writer.recorded_embed_models() == {"toy-b"} and writer.vector_index_dim() == 6


def test_a_graph_from_before_the_record_is_checked_by_size_and_source(writer, api):
    embed_graph(writer, Toy("toy-a"))
    writer.query("MATCH (p:Project) REMOVE p._embed_model")  # as graphs embedded before this change
    assert model_conflict(writer, Toy("toy-a")) is None
    assert "4-dimension" in model_conflict(writer, Toy("toy-a", dim=8))
    # An API embedder of the same size still conflicts: unrecorded vectors came from a local model.
    assert model_conflict(writer, HttpEmbedder(api.endpoint(dim=4))) == "was embedded with a local model"


def test_the_missing_index_is_not_rebuilt_for_an_api_over_unrecorded_local_vectors(writer, api):
    """Vectors from before the model record, and no index (a run stopped before building it): the
    repair must apply model_conflict's local-vs-API guard, not only the size check, or it builds
    the index for a same-size API embedder that can't share the local model's vector space."""
    embed_graph(writer, Toy("toy-a"))
    writer.query("MATCH (p:Project) REMOVE p._embed_model")
    writer.drop_vector_index(writer.SHARED_EMBEDDING_LABEL, writer.EMBEDDING_PROPERTY)
    assert writer.vector_index_dim() is None and writer.stored_vector_dim() == 4

    with pytest.raises(EmbedModelMismatch, match="was embedded with a local model.*--reembed"):
        embed_graph(writer, HttpEmbedder(api.endpoint(dim=4)))
    assert writer.vector_index_dim() is None

    stats = embed_graph(writer, Toy("toy-a"))  # the local model the vectors came from is fine
    assert stats.index_created and writer.vector_index_dim() == 4


def test_an_api_without_a_configured_size_is_checked_after_its_first_answer(writer, api):
    embed_graph(writer, Toy("toy-a", dim=3))
    writer.query("MATCH (p:Project) REMOVE p._embed_model")
    _add_function(writer, "f2")
    with pytest.raises(EmbedModelMismatch, match="3-dimension"):
        embed_graph(writer, HttpEmbedder(api.endpoint()))  # learns 4 from the answer, then refuses


# ── search_code ────────────────────────────────────────────────────────────────────────────────
def _search(falkordb_connection, graph, monkeypatch, embedder, mode):
    import asyncio

    import auryn.mcp.server as server_mod
    from mcp.client import Client

    monkeypatch.setattr(server_mod, "get_embedder", lambda *a, **k: embedder)
    server = server_mod.create_server(falkordb_connection, graph.name)

    async def run():
        async with Client(server) as client:
            return await client.call_tool("search_code", {"query": "connect", "mode": mode})

    return asyncio.run(run()).structured_content


def _seed_search(graph, model):
    graph.query("CREATE (:Project {id:'python://p', name:'p'}), "
                "(:Function {id:'f1', name:'connect', qualified_name:'db.connect', doc:'Open a connection.', "
                "source:'def connect(): ...'})")
    embed_graph(GraphWriter(graph), model)


def test_search_code_names_the_model_mismatch(falkordb_connection, graph, monkeypatch):
    _seed_search(graph, Toy("toy-a"))
    semantic = _search(falkordb_connection, graph, monkeypatch, Toy("toy-b"), "semantic")
    assert semantic["results"] == []
    assert "toy-a" in semantic["hint"] and "toy-b" in semantic["hint"] and "--reembed" in semantic["hint"]

    hybrid = _search(falkordb_connection, graph, monkeypatch, Toy("toy-b"), "hybrid")
    assert [r["id"] for r in hybrid["results"]] == ["f1"]  # keyword matches still come back
    assert "Showing keyword matches only" in hybrid["hint"] and "toy-a" in hybrid["hint"]


def test_search_code_says_why_the_api_was_skipped(falkordb_connection, graph, monkeypatch, api):
    endpoint = api.endpoint(dim=4)
    _seed_search(graph, HttpEmbedder(endpoint))
    api.script = [(401, {"error": {"message": "bad key"}}, {})]
    hybrid = _search(falkordb_connection, graph, monkeypatch, HttpEmbedder(endpoint), "hybrid")
    assert [r["id"] for r in hybrid["results"]] == ["f1"]
    assert hybrid["hint"].startswith("semantic search unavailable: key rejected (401)")
    assert hybrid["hint"].endswith("Showing keyword matches only.")


# ── auryn embedder ─────────────────────────────────────────────────────────────────────────────
def _cli(*args, input=None):
    from auryn import cli

    return CliRunner().invoke(cli.cli, ["embedder", *args], input=input)


@pytest.fixture
def no_graphs(monkeypatch):
    """The commands look for graphs to re-embed; give them an empty backend."""
    import auryn.cli as cli_module
    from auryn.core import lifecycle

    monkeypatch.setattr(cli_module, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli_module, "connect_client", lambda _cfg: object())
    monkeypatch.setattr(lifecycle, "list_ingested", lambda _client: [])


def test_set_tests_then_saves_with_the_size(api, no_graphs):
    result = _cli("set", "--url", api.url, "--model", "fake-embed")
    assert result.exit_code == 0, result.output
    assert "Connected: fake-embed, 4 dimensions" in result.output
    assert "your code stays on this machine" in result.output
    assert load_config().embed_endpoint == api.endpoint(dim=4)

    shown = _cli("show")
    assert "Embedding API: fake-embed" in shown.output and "dimensions: 4" in shown.output

    reset = _cli("reset")
    assert reset.exit_code == 0 and load_config().embed_endpoint is None


def test_set_saves_nothing_when_the_test_call_fails(api, no_graphs):
    api.script = [(401, {"error": {"message": "Incorrect API key"}}, {})]
    result = _cli("set", "--url", api.url, "--model", "fake-embed")
    assert result.exit_code != 0
    assert "key rejected (401)" in result.output and "Nothing was saved" in result.output
    assert load_config().embed_endpoint is None


def test_set_asks_before_code_leaves_the_machine(api, no_graphs, monkeypatch):
    from auryn.core.embeddings import http

    monkeypatch.setattr(http, "is_local_url", lambda _url: False)  # pretend the fake API is remote
    declined = _cli("set", "--url", api.url, "--model", "fake-embed", input="n\n")
    assert declined.exit_code != 0 and "Your code will be sent to 127.0.0.1" in declined.output
    assert load_config().embed_endpoint is None
    assert api.requests == []  # asked before the test call: declining sends nothing, key included

    accepted = _cli("set", "--url", api.url, "--model", "fake-embed", "--yes")
    assert accepted.exit_code == 0 and load_config().embed_endpoint is not None


def test_set_offers_to_reembed_graphs_of_another_model(api, writer, monkeypatch):
    import auryn.cli as cli_module
    from auryn.core import lifecycle
    from auryn.core.lifecycle import GraphInfo

    embed_graph(writer, Toy("toy-a"))

    class _Client:
        def select_graph(self, _name):
            return writer._graph

    monkeypatch.setattr(cli_module, "_resolve_connection", lambda *a, **k: object())
    monkeypatch.setattr(cli_module, "connect_client", lambda _cfg: _Client())
    monkeypatch.setattr(lifecycle, "list_ingested", lambda _client: [GraphInfo("endpoint_test", [], 0, 0)])

    result = _cli("set", "--url", api.url, "--model", "fake-embed", input="y\n")
    assert result.exit_code == 0, result.output
    assert "1 graph(s) were embedded with another model: endpoint_test" in result.output
    assert "Re-embedding endpoint_test" in result.output
    assert writer.recorded_embed_models() == {f"fake-embed@127.0.0.1:{api.server.server_address[1]}/v1"}


def test_daemon_drops_requests_a_retry_cant_fix():
    from auryn.core.embeddings.daemon import _is_permanent

    assert _is_permanent(EmbeddingAPIError("auth", "x"))
    assert _is_permanent(EmbedModelMismatch("x"))
    assert not _is_permanent(EmbeddingAPIError("rate", "x"))
    assert not _is_permanent(RuntimeError("db hiccup"))


# ── review follow-ups ──────────────────────────────────────────────────────────────────────────
def test_model_identity_covers_path_and_document_prefix_but_no_credentials():
    from auryn.core.embeddings.http import endpoint_model_id, redact_url

    base = EmbedEndpoint(url="http://proxy:4000/team-a/v1", model="m")
    assert endpoint_model_id(base) == "m@proxy:4000/team-a/v1"
    # the same request URL spelled in full, or with a trailing slash, is the same identity
    assert endpoint_model_id(EmbedEndpoint(url="http://proxy:4000/team-a/v1/embeddings/", model="m")) == \
        endpoint_model_id(base)
    # another path on the same proxy, or another document prefix, is another vector space
    assert endpoint_model_id(EmbedEndpoint(url="http://proxy:4000/team-b/v1", model="m")) != endpoint_model_id(base)
    with_prefix = endpoint_model_id(EmbedEndpoint(url=base.url, model="m", document_prefix="search_document: "))
    assert with_prefix != endpoint_model_id(base) and "search_document" not in with_prefix
    # the query prefix changes only query vectors, never stored ones
    assert endpoint_model_id(EmbedEndpoint(url=base.url, model="m", query_prefix="q: ")) == endpoint_model_id(base)
    secret = EmbedEndpoint(url="https://user:s3cret@Api.Example.com/v1", model="m")
    assert endpoint_model_id(secret) == "m@api.example.com/v1"
    assert "s3cret" not in redact_url(secret.url)


def test_a_redirect_is_refused_and_the_key_never_reaches_the_other_host(api, monkeypatch):
    other = FakeAPI()
    try:
        monkeypatch.setenv("FAKE_KEY", "sk-test")
        for code in (302, 307):
            api.script = [(code, b"", {"Location": other.url + "/embeddings"})]
            emb, sleeps = _embedder(api.endpoint(api_key_env="FAKE_KEY"))
            with pytest.raises(EmbeddingAPIError) as err:
                emb.embed(["a"])
            assert err.value.kind == "bad_response" and "redirect" in str(err.value)
            assert "sk-test" not in str(err.value) and sleeps == []
        assert other.requests == []  # nothing, and so no Authorization header, went to the other host
    finally:
        other.server.shutdown()
        other.server.server_close()


def test_a_malformed_url_is_a_typed_error_not_a_traceback():
    emb, _ = _embedder(EmbedEndpoint(url="not-a-url", model="m"), max_retries=0)
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "bad_response"


def test_set_refuses_a_malformed_url_before_any_call(no_graphs):
    result = _cli("set", "--url", "not-a-url", "--model", "m")
    assert result.exit_code != 0 and not isinstance(result.exception, ValueError)
    assert "http:// or https://" in result.output and "Nothing was saved" in result.output
    assert load_config().embed_endpoint is None


def test_retry_after_takes_seconds_or_an_http_date_and_is_never_cut_short(api):
    from auryn.core.embeddings.http import _retry_after

    assert _retry_after("7") == 7.0
    assert _retry_after("Wed, 21 Oct 2015 07:28:30 GMT", now=1445412480.0) == 30.0  # 07:28:00 + 30 s
    assert _retry_after("Wed, 21 Oct 2015 07:28:30 GMT", now=1445412600.0) == 0.0  # already past
    assert _retry_after("soon") is None

    api.script = [(429, {"error": "slow down"}, {"Retry-After": "600"})]
    emb, sleeps = _embedder(api.endpoint())
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "rate" and sleeps == [] and len(api.requests) == 1  # no retry before 600 s


def test_a_cut_off_answer_is_a_retryable_network_error(api):
    api.extra_length = 100
    emb, _ = _embedder(api.endpoint(), max_retries=0)
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "unreachable" and err.value.retryable


@pytest.mark.parametrize("indices", [[1, 1], [0, 2], [0, None], [True, 0]])
def test_answers_whose_indices_dont_pair_with_the_inputs_are_refused(api, indices):
    api.script = [(200, {"data": [{"index": i, "embedding": [1.0, 0.0]} for i in indices]}, {})]
    emb, _ = _embedder(api.endpoint())
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a", "b"])
    assert err.value.kind == "bad_response"


def test_answers_without_indices_keep_input_order(api):
    api.script = [(200, {"data": [{"embedding": [1.0, 0.0]}, {"embedding": [2.0, 0.0]}]}, {})]
    emb, _ = _embedder(api.endpoint())
    assert [v[0] for v in emb.embed(["a", "b"])] == [1.0, 2.0]


def test_a_noop_run_under_another_model_reports_the_mismatch(writer):
    embed_graph(writer, Toy("toy-a"))
    with pytest.raises(EmbedModelMismatch, match="toy-a"):
        embed_graph(writer, Toy("toy-b"))  # nothing left to embed, but the vectors are toy-a's
    assert embed_graph(writer, Toy("toy-a")).embedded == 0  # the graph's own model: a clean no-op


class _FailsAfterFirstBatch(Toy):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        if self.calls > 1:
            raise EmbeddingAPIError("quota", "quota or billing limit reached")
        return super().embed(texts)


def test_a_run_that_fails_part_way_has_already_recorded_its_model(writer):
    _add_function(writer, "f2")
    with pytest.raises(EmbeddingAPIError):
        embed_graph(writer, _FailsAfterFirstBatch("toy-a"), batch_size=1)
    written = writer.ro_query("MATCH (n) WHERE n.embedding IS NOT NULL RETURN count(n)").result_set[0][0]
    assert written == 1 and writer.recorded_embed_models() == {"toy-a"}
    with pytest.raises(EmbedModelMismatch):
        embed_graph(writer, Toy("toy-b"))  # can't finish the job with another model
    assert embed_graph(writer, Toy("toy-a")).embedded >= 1  # the same model resumes


def test_a_failed_reembed_keeps_keyword_search(writer):
    _add_function(writer, "f2")
    embed_graph(writer, Toy("toy-a"))
    label = writer.SHARED_EMBEDDING_LABEL
    with pytest.raises(EmbeddingAPIError):
        reembed_all(writer, _FailsAfterFirstBatch("toy-b"), batch_size=1)
    labelled = writer.ro_query(f"MATCH (n:Function:{label}) RETURN count(n)").result_set[0][0]
    assert labelled == 2  # every function is back under the keyword index's label
    assert writer.recorded_embed_models() == {"toy-b"}  # and the half-built vectors name their model


def test_model_metadata_reads_only_treat_a_missing_graph_as_empty(writer, monkeypatch):
    from redis.exceptions import ResponseError

    def boom(*_a, **_k):
        raise ResponseError("Query timed out")

    monkeypatch.setattr(writer, "ro_query", boom)
    with pytest.raises(ResponseError):
        writer.recorded_embed_models()
    with pytest.raises(ResponseError):
        writer.vector_index_dim()

    def empty(*_a, **_k):
        raise ResponseError("Invalid graph operation on empty key")

    monkeypatch.setattr(writer, "ro_query", empty)
    assert writer.recorded_embed_models() == set() and writer.vector_index_dim() is None


def test_set_offers_no_reembed_while_auryn_embed_model_overrides_it(api, writer, monkeypatch):
    import auryn.cli as cli_module

    embed_graph(writer, Toy("toy-a"))
    called = []
    monkeypatch.setattr(cli_module, "_offer_reembed", lambda *a, **k: called.append(a))
    monkeypatch.setenv("AURYN_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    result = _cli("set", "--url", api.url, "--model", "fake-embed", "--yes")
    assert result.exit_code == 0, result.output
    assert "AURYN_EMBED_MODEL=BAAI/bge-small-en-v1.5 is set" in result.output
    assert called == [] and load_config().embed_endpoint is not None
    assert writer.recorded_embed_models() == {"toy-a"}  # the working local vectors were left alone


# ── review round 2 ─────────────────────────────────────────────────────────────────────────────
def test_embeddings_url_appends_to_the_path_and_keeps_the_query():
    from auryn.core.embeddings.http import embeddings_url, endpoint_model_id

    assert embeddings_url("https://h/v1") == "https://h/v1/embeddings"
    assert embeddings_url("https://h/v1/?api-version=2") == "https://h/v1/embeddings?api-version=2"
    assert embeddings_url("https://h/v1/embeddings?api-version=2") == "https://h/v1/embeddings?api-version=2"
    assert endpoint_model_id(EmbedEndpoint(url="https://h/v1?api-version=2", model="m")) == "m@h/v1"


def test_the_query_string_reaches_the_server(api):
    emb, _ = _embedder(EmbedEndpoint(url=api.url + "?tenant=a", model="m"))
    emb.embed(["a"])
    assert api.requests[-1]["path"] == "/v1/embeddings?tenant=a"


def test_error_messages_carry_no_url_credentials(api):
    port = api.server.server_address[1]
    api.script = [(404, {"error": "nope"}, {}), (200, b"<html/>", {})]
    for _ in range(2):
        emb, _ = _embedder(EmbedEndpoint(url=f"http://127.0.0.1:{port}/v1?api-key=k3y", model="m"))
        with pytest.raises(EmbeddingAPIError) as err:
            emb.embed(["a"])
        assert "k3y" not in str(err.value)
        assert "api-key=***" in str(err.value)


def test_a_key_the_provider_echoes_back_is_redacted(api, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "sk-live-123456")
    api.script = [(401, {"error": {"message": "Incorrect API key provided: sk-live-123456"}}, {})]
    emb, _ = _embedder(api.endpoint(api_key_env="FAKE_KEY"))
    with pytest.raises(EmbeddingAPIError) as err:
        emb.embed(["a"])
    assert err.value.kind == "auth" and "sk-live-123456" not in str(err.value) and "***" in str(err.value)


def test_413_splits_the_batch_whatever_its_body_says(api):
    api.script = [(413, b"Request Entity Too Large", {})]
    emb, _ = _embedder(api.endpoint())
    assert len(emb.embed(["a", "b"])) == 2  # split in two, each half accepted
    assert [len(r["body"]["input"]) for r in api.requests] == [2, 1, 1]


@pytest.mark.parametrize("args, message", [
    (["--url", "", "--model", "m"], "--url"),
    (["--url", "http://localhost:1/v1", "--model", "  "], "--model is empty"),
])
def test_set_refuses_an_empty_url_or_model(no_graphs, args, message):
    result = _cli("set", *args)
    assert result.exit_code != 0 and message in result.output and "Nothing was saved" in result.output
    assert load_config().embed_endpoint is None


def test_set_warns_when_a_key_would_cross_the_network_in_clear(api, no_graphs, monkeypatch):
    from auryn.core.embeddings import http

    monkeypatch.setenv("FAKE_KEY", "sk-test")
    monkeypatch.setattr(http, "is_local_url", lambda _url: False)  # pretend the fake http:// API is remote
    result = _cli("set", "--url", api.url, "--model", "fake-embed", "--api-key-env", "FAKE_KEY", "--yes")
    assert result.exit_code == 0, result.output
    assert "plain http://" in result.output and "sk-test" not in result.output
    assert load_config().embed_endpoint is not None  # a warning, not a refusal


def test_a_successful_reembed_keeps_name_only_nodes_in_keyword_search(writer):
    label = writer.SHARED_EMBEDDING_LABEL
    writer.query("CREATE (:File {id:'f://ci.yml', name:'ci.yml'})")  # a name, nothing to embed
    embed_graph(writer, Toy("toy-a"))
    from auryn.core.embeddings.worker import build_lexical_index

    build_lexical_index(writer)
    reembed_all(writer, Toy("toy-b"))
    assert writer.ro_query(f"MATCH (n:File:{label}) RETURN count(n)").result_set == [[1]]


def test_a_failing_clear_still_restores_keyword_search(writer, monkeypatch):
    label = writer.SHARED_EMBEDDING_LABEL
    embed_graph(writer, Toy("toy-a"))

    def clear_then_fail():
        writer.query(f"MATCH (n:{label}) REMOVE n:{label}")
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(writer, "clear_all_embeddings", clear_then_fail)
    with pytest.raises(RuntimeError):
        reembed_all(writer, Toy("toy-b"))
    assert writer.ro_query(f"MATCH (n:Function:{label}) RETURN count(n)").result_set == [[1]]


def test_hook_skips_vectors_when_the_model_check_fails(monkeypatch):
    from auryn.core.embeddings import worker
    from auryn.hooks.postuse_enrich import GraphContext

    ctx = GraphContext.__new__(GraphContext)
    ctx._model_ok = None
    ctx.embedder = lambda: Toy("toy-b")

    def boom(*_a, **_k):
        raise RuntimeError("timeout")

    monkeypatch.setattr(worker, "model_conflict", boom)
    assert ctx.search_embedder(object()) is None  # unknown model: keyword only
    assert ctx._model_ok is None  # not cached: the next call checks again


def test_search_code_skips_vectors_when_the_model_check_fails(falkordb_connection, graph, monkeypatch):
    from auryn.core.embeddings import worker

    _seed_search(graph, Toy("toy-a"))
    monkeypatch.setattr(worker, "model_conflict", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("t")))
    out = _search(falkordb_connection, graph, monkeypatch, Toy("toy-a"), "semantic")
    assert out["results"] == [] and "could not be checked" in out["hint"]


@pytest.mark.parametrize("query", ["api-key=sk-1", "access_token=t", "sig=abc", "x=1&Api_Key=sk"])
def test_set_refuses_a_url_whose_query_holds_a_credential(no_graphs, query):
    """config.toml would keep the key verbatim; the key belongs in --api-key-env."""
    result = _cli("set", "--url", f"https://emb.example.com/v1?{query}", "--model", "m")
    assert result.exit_code != 0 and "--api-key-env" in result.output and "Nothing was saved" in result.output
    assert load_config().embed_endpoint is None


@pytest.mark.parametrize("query", ["api-version=2024-02-01", "author=team", "design=v2", "monkey=1", "authorName=x"])
def test_a_harmless_query_is_kept(query):
    from auryn.core.app_config import endpoint_url_problem

    assert endpoint_url_problem(f"https://x.openai.azure.com/openai/deployments/d?{query}") is None


@pytest.mark.parametrize("query", ["apikey=1", "X-Amz-Signature=1", "client_secret=1", "password=1",
                                   "accessToken=1", "clientSecret=1", "authToken=1", "accesstoken=1", "subscriptionKey=1"])
def test_more_credential_query_names_are_refused(query):
    from auryn.core.app_config import endpoint_url_problem

    assert "--api-key-env" in endpoint_url_problem(f"https://emb.example.com/v1?{query}")


def test_a_url_fragment_is_refused():
    from auryn.core.app_config import endpoint_url_problem

    assert "fragment" in endpoint_url_problem("https://emb.example.com/v1#access_token=sk-1")


def test_a_local_endpoint_never_goes_through_a_proxy(api, monkeypatch):
    """A proxy from the environment would carry code `embedder set` said stays on this machine."""
    import urllib.request

    from auryn.core.embeddings import http

    # The remote opener as an environment proxy would build it; nothing listens on :9, so using it fails.
    proxied = urllib.request.build_opener(http._NoRedirect, urllib.request.ProxyHandler({"http": "http://127.0.0.1:9"}))
    monkeypatch.setattr(http, "_OPENER", proxied)
    emb, _ = _embedder(api.endpoint(), max_retries=0)
    assert len(emb.embed(["a"])) == 1


def test_reset_without_an_api_names_the_override(no_graphs, monkeypatch):
    monkeypatch.setenv("AURYN_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    result = _cli("reset")
    assert result.exit_code == 0 and "BAAI/bge-small-en-v1.5" in result.output
    assert "built-in" not in result.output


@pytest.mark.parametrize("url", ["http://127.0.0.2:8080/v1", "http://[0:0:0:0:0:0:0:1]:8080/v1", "http://[::1]/v1"])
def test_every_loopback_address_is_local(url):
    from auryn.core.embeddings.http import is_local_url

    assert is_local_url(url)
