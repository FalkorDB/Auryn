"""Hybrid retrieval: RRF fusion (pure) + full-text (lexical) search + hybrid_search fusing
lexical and vector against an embedded FalkorDB. A deterministic fake embedder keeps the vector
side reproducible (no model download)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from redis import exceptions as redis_errors

from auryn.core.embeddings.search import hybrid_search, rrf_fuse

falkordb = pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")

from auryn.core.embeddings.worker import build_lexical_index, embed_graph
from auryn.core.graph_client import FalkorDBConfig, GraphWriter, connect_client


# -- rrf_fuse (pure) -------------------------------------------------------------------------


def test_rrf_rewards_agreement():
    # 'a' is in BOTH lists (#1 and #2); 'c' is #1 in only one; 'b' is #2 in only one.
    # Presence in both lists beats a single top-1 vote.
    fused = rrf_fuse([["a", "b"], ["c", "a"]], k=1)
    ids = [i for i, _ in fused]
    assert ids[0] == "a"          # corroborated by both rankers -> wins over c's single #1
    assert set(ids) == {"a", "b", "c"}


def test_rrf_absent_from_a_list_contributes_nothing():
    fused = dict(rrf_fuse([["x"], ["y"]], k=60))
    assert fused["x"] == pytest.approx(1 / 61)
    assert fused["y"] == pytest.approx(1 / 61)


def test_rrf_empty():
    assert rrf_fuse([[], []]) == []


# -- integration -----------------------------------------------------------------------------


class FakeEmbedder:
    """3-dim toy space: [db/connection, auth/user, query] keyword presence."""

    model_id = "fake"
    dim = 3

    def _vec(self, t: str):
        t = t.lower()
        return [
            1.0 if ("connect" in t or "database" in t) else 0.0,
            1.0 if ("user" in t or "auth" in t) else 0.0,
            1.0 if ("query" in t or "sql" in t) else 0.0,
        ]

    def embed(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


@pytest.fixture
def writer(tmp_path):
    cfg = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "hy.db"), graph_name="hy")
    return GraphWriter(connect_client(cfg).select_graph(cfg.graph_name))


def _seed(writer):
    writer.query(
        "CREATE "
        "(:Function {id:'connect', name:'connect', qualified_name:'app.db.connect', doc:'Open a pooled connection to the Postgres database.', source:'def connect(): ...'}),"
        "(:Class {id:'Connection', name:'Connection', qualified_name:'app.db.Connection', doc:'A live database connection handle.', source:'class Connection: ...'}),"
        "(:Function {id:'login', name:'login', qualified_name:'app.auth.login', doc:'Authenticate a user and return a session token.', source:'def login(): ...'}),"
        "(:Function {id:'run_query', name:'run_query', qualified_name:'app.db.run_query', doc:'Execute a SQL query.', source:'def run_query(): ...'})"
    )


def test_fulltext_search_ranks_by_keywords(writer):
    _seed(writer)
    embed_graph(writer, FakeEmbedder())  # creates both the vector AND the full-text index
    hits = writer.fulltext_search("database connection", 5, return_properties=("name",))
    ids = [h["id"] for h in hits]
    assert "connect" in ids and "Connection" in ids
    assert "login" not in ids  # no keyword overlap
    assert all("score" in h and "kind" in h for h in hits)


def test_fulltext_search_empty_without_index(writer):
    _seed(writer)  # no embed pass and no lexical-index build -> no full-text index
    assert writer.fulltext_search("database", 5) == []
    # FalkorDB answers a missing full-text index with no rows, not an error -- so search_code reads
    # the index status on a miss to tell "no index" from "no match"
    assert writer.fulltext_search("database", 5, raise_on_error=True) == []
    assert writer.fulltext_index_status() is None


def test_build_lexical_index_enables_search_without_embeddings(writer):
    """#862: lexical search must work after an ingest done with embeddings off -- the full-text index
    needs no model. build_lexical_index labels the content nodes and creates the index on its own."""
    _seed(writer)
    assert writer.fulltext_search("database", 5) == []       # precondition: no index yet
    assert build_lexical_index(writer) is True               # builds label + full-text index, NO model
    assert writer.fulltext_index_status() == "OPERATIONAL"
    hits = writer.fulltext_search("database connection", 5, return_properties=("name",))
    ids = [h["id"] for h in hits]
    assert "connect" in ids and "Connection" in ids          # lexical hits, no embedder involved
    assert "login" not in ids                                # no keyword overlap
    # idempotent: a second build is a no-op and search still works
    assert build_lexical_index(writer) is True
    assert "connect" in [h["id"] for h in writer.fulltext_search("database", 5)]


def test_hybrid_fuses_lexical_and_vector(writer):
    _seed(writer)
    embed_graph(writer, FakeEmbedder())
    hits = hybrid_search(writer, FakeEmbedder(), "open a database connection", k=4)
    ids = [h["id"] for h in hits]
    assert set(ids[:2]) == {"connect", "Connection"}  # corroborated by both rankers -> top
    assert all("score" in h for h in hits)


def test_hybrid_degrades_to_lexical_without_embedder(writer):
    _seed(writer)
    embed_graph(writer, FakeEmbedder())
    hits = hybrid_search(writer, None, "database connection", k=4)  # embedder=None -> lexical only
    assert "connect" in [h["id"] for h in hits]


def test_hybrid_leaves_the_model_alone_until_there_are_vectors(writer):
    """Regression: the query was embedded before anything looked for vectors, so a search of a graph
    without any loaded the model (the first time: installed and downloaded it) and found nothing with it."""
    asked = []

    class Watched(FakeEmbedder):
        def embed_query(self, text):
            asked.append(text)
            return super().embed_query(text)

    def search():
        notes = []
        hits = hybrid_search(writer, Watched(), "database connection", k=4, notes=notes)
        return {h["id"] for h in hits}, notes

    _seed(writer)
    build_lexical_index(writer)
    found, notes = search()
    assert asked == [] and found == {"connect", "Connection"}
    assert len(notes) == 1 and "no embeddings yet" in notes[0]  # why these are keyword matches only

    embed_graph(writer, FakeEmbedder())
    found, notes = search()
    assert asked == ["database connection"] and notes == []
    assert found > {"connect", "Connection"}  # the vector ranker adds its neighbours


def test_hybrid_degrades_to_vector_without_fulltext_index(writer):
    # Build only the vector index (no full-text) -> hybrid must still work off the vector ranker.
    _seed(writer)
    emb = FakeEmbedder()
    docs = [("Function", "connect", emb.embed(["connect database"])[0], None)]
    writer.write_embeddings(docs)
    writer.create_vector_index(writer.SHARED_EMBEDDING_LABEL, writer.EMBEDDING_PROPERTY, emb.dim)
    assert writer.fulltext_search("database", 5) == []  # confirm no full-text index
    hits = hybrid_search(writer, emb, "database connection", k=4)
    assert "connect" in [h["id"] for h in hits]


@pytest.mark.parametrize("query, first", [
    ("ansi", "strip_ansi"),
    ("strip ansi", "strip_ansi"),  # not `strip`, which holds one of the two
    ("strip ansi codes", "strip_ansi"),
    ("strip ansi escape codes", "strip"),  # half the words: only after what matched a whole word
    ("lazy", "_LazyFile"),
    ("LazyFile", "_LazyFile"),
    ("lazy file", "_LazyFile"),
    ("OpenFile", "KeepOpenFile"),
    ("json", "toJSON"),
    ("strip", "strip"),  # a whole name before the names that hold it
])
def test_fulltext_search_finds_a_name_by_its_parts(graph, query, first):
    """The index keeps `strip_ansi` as one word, so only that exact word found it."""
    writer = GraphWriter(graph)
    graph.query("UNWIND ['strip', 'strip_ansi', 'test_strip_ansi', '_LazyFile', 'KeepOpenFile', 'toJSON', 'Popen'] AS name "
                "CREATE (:Function:Embeddable {id: name, name: name, doc: ''})")
    build_lexical_index(writer)
    assert writer.fulltext_search(query, 5)[0]["id"] == first


def test_fulltext_search_ranks_what_a_name_holds(graph):
    writer = GraphWriter(graph)
    graph.query("UNWIND ['open', 'open_url', 'reopen', 'Popen', 'strip_ansi', 'escape'] AS name "
                "CREATE (:Function:Embeddable {id: name, name: name, doc: ''})")
    build_lexical_index(writer)

    def names(query):
        return [h["id"] for h in writer.fulltext_search(query, 5)]

    assert names("open") == ["open", "open_url"]  # `reopen` and `Popen` hold it, but no part starts with it
    assert names("strip ansi escape codes") == ["escape", "strip_ansi"]


@pytest.mark.parametrize("query, expected", [
    ("get id", ["get_id", "userGetId"]),  # `id` counts, though it is too short to search for
    ("io buffer", ["IOBuffer"]),
    ("get or create", ["get_or_create", "get_create"]),  # the name itself, `or` and all
    ("open", ["open_file"]),  # REOPEN is one part, and so is JSON
    ("son", []),
    ("json", ["toJSON"]),
    ("__call__", ["__call__", "call"]),
])
def test_fulltext_search_splits_a_name_into_its_parts(graph, query, expected):
    """Reviews (#1276): a short word wasn't counted, and `OPEN` was found inside `REOPEN`."""
    writer = GraphWriter(graph)
    graph.query("UNWIND ['get_id', 'userGetId', 'get_user', 'IOBuffer', 'buffer_pool', 'get_create', 'get_or_create', "
                "'REOPEN', 'open_file', 'toJSON', '__call__', 'call'] AS name "
                "CREATE (:Function:Embeddable {id: name, name: name, doc: ''})")
    build_lexical_index(writer)
    assert [h["id"] for h in writer.fulltext_search(query, 5)] == expected


@pytest.mark.parametrize("name, error, raises", [
    ("strip_ansi", "Query timed out", True),
    ("ansi", "Query timed out", False),  # the whole-word hit still answers
    ("strip_ansi", "Syntax error at offset 7 near ansi", False),
])
def test_fulltext_search_raises_when_the_name_query_fails(graph, monkeypatch, name, error, raises):
    """Review (#1276): it answered "no match". An engine without `*word*` queries has a syntax error."""
    writer = GraphWriter(graph)
    graph.query("CREATE (:Function:Embeddable {id: 'a', name: $name, doc: ''})", {"name": name})
    build_lexical_index(writer)
    original = writer._graph.ro_query

    def ro_query(cypher, params):
        if "*" in params.get("q", ""):
            raise redis_errors.ResponseError(error)
        return original(cypher, params)

    monkeypatch.setattr(writer, "_graph", SimpleNamespace(ro_query=ro_query))
    whole_words = ["a"] if name == "ansi" else []
    assert [h["id"] for h in writer.fulltext_search("ansi", 5)] == whole_words
    if raises:
        with pytest.raises(redis_errors.ResponseError, match=error):
            writer.fulltext_search("ansi", 5, raise_on_error=True)
    else:
        assert [h["id"] for h in writer.fulltext_search("ansi", 5, raise_on_error=True)] == whole_words


def test_fulltext_search_reads_the_word_list_no_more_than_it_must(graph, monkeypatch):
    """A `*word*` reads the index's whole word list: only as many words as find every name are searched
    for, and none for a sentence."""
    writer = GraphWriter(graph)
    graph.query("UNWIND ['strip_ansi', 'ansi_codes', 'b_strip_codes'] AS name "
                "CREATE (:Function:Embeddable {id: name, name: name, doc: ''})")
    build_lexical_index(writer)
    sent, original = [], writer._graph.ro_query

    def ro_query(cypher, params):
        sent.append(params.get("q", ""))
        return original(cypher, params)

    monkeypatch.setattr(writer, "_graph", SimpleNamespace(ro_query=ro_query))

    def search(query):
        sent.clear()
        return {h["id"] for h in writer.fulltext_search(query, 5)}, sum(q.count("*") // 2 for q in sent)

    assert search("ansi") == ({"strip_ansi", "ansi_codes"}, 1)
    assert search("strip ansi") == ({"strip_ansi"}, 1)
    assert search("strip ansi codes") == ({"strip_ansi", "ansi_codes", "b_strip_codes"}, 2)
    assert search("strip ansi codes now") == ({"strip_ansi", "ansi_codes", "b_strip_codes"}, 3)
    assert search("strip ansi codes from text") == (set(), 0)
    assert search("strip the ansi for a") == (set(), 0)  # five words, though only two say anything


def test_fulltext_search_keeps_a_sentence_from_matching_names_that_share_one_word(graph):
    writer = GraphWriter(graph)
    graph.query("CREATE (:Function:Embeddable {id: 'want', name: 'connect', doc: 'Open a file handle for the user'}) "
                "WITH 1 AS _ UNWIND range(1, 20) AS i "
                "CREATE (:Function:Embeddable {id: 'n' + i, name: 'open_thing_' + i, doc: ''})")
    build_lexical_index(writer)
    assert [h["id"] for h in writer.fulltext_search("open a file handle for the user", 5)] == ["want"]
