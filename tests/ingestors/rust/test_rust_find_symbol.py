"""A Rust symbol is found by the path Rust code writes for it: `Store::commit`, `shop::store::Store`.
The Rust ingestor gives each type, function and method a `qualified_name` (crate, modules, owning type,
name), so core's find_symbol and `locate` need no Rust-specific query. End to end through the fast pass."""

from __future__ import annotations

import pytest

from auryn.core import compact, ingest
from auryn.core import graph_queries as gq
from auryn.core.graph_client import GraphWriter
from auryn.ingestors.rust.incremental import read_rust_index

_FILES = {
    "shop/Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n',
    "shop/src/lib.rs": "pub mod store;\npub mod cart;\npub fn open() {}\n",
    "shop/src/store.rs": (
        "pub struct Store;\n"
        "impl Store {\n    pub fn commit(&self) {}\n    fn hidden(&self) {}\n}\n"
        "pub trait Sink { fn put(&self); }\n"
        "impl Sink for Store { fn put(&self) {} }\n"
        "mod inner { pub fn helper() {} }\n"
    ),
    "shop/src/cart.rs": (
        "use crate::store::Sink;\n"
        "pub struct Cart;\n"
        "impl Cart { pub fn commit(&self) {} }\n"
        "impl Sink for outside::Remote { fn put(&self) {} }\n"
    ),
}


@pytest.fixture
def shop(graph, tmp_path):
    for rel, src in _FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="ws")
    return graph


def _names(nodes) -> list[str]:
    return sorted(n.properties["qualified_name"] for n in nodes)


def test_rust_symbols_carry_their_full_path(shop):
    rows = shop.query(
        "MATCH (n) WHERE n:Struct OR n:Interface OR n:Function OR n:Method RETURN n.qualified_name").result_set
    assert sorted(r[0] for r in rows) == [
        "outside::Remote", "outside::Remote::put",  # a type of another crate: the path this one writes
        "shop::cart::Cart", "shop::cart::Cart::commit",
        "shop::open",
        "shop::store::Sink", "shop::store::Sink::put",
        "shop::store::Store", "shop::store::Store::commit", "shop::store::Store::hidden",
        "shop::store::Store::put",
        "shop::store::inner::helper",
    ]


@pytest.mark.parametrize(("ref", "expected"), [
    ("Store::commit", "shop::store::Store::commit"),
    ("Store::hidden", "shop::store::Store::hidden"),  # not `pub`: it never had a linkage_key
    ("store::Store", "shop::store::Store"),
    ("shop::open", "shop::open"),
])
def test_a_path_names_one_symbol(shop, ref, expected):
    assert _names(gq.find_symbol(shop, ref)) == [expected]
    # `locate` takes the same path, and counts it as an exact match
    text = compact.locate(shop, ref)
    assert text.startswith(f"1 symbol(s) named like {ref!r}; 1 exact")
    assert _names(n for n, _ in gq.name_search(shop, ref)) == [expected]


def test_a_bare_method_name_still_lists_every_owner(shop):
    assert _names(gq.find_symbol(shop, "commit")) == ["shop::cart::Cart::commit", "shop::store::Store::commit"]
    body = [line for line in compact.locate(shop, "commit").splitlines() if line.startswith("  ")]
    # each line shows its owner, without the module path its file header already gives
    assert body == ["  L3  Cart::commit  Method", "  L3  Store::commit  Method"]


def test_a_resync_names_a_method_by_a_type_in_an_untouched_file(tmp_path, falkordb_connection):
    from sync._helpers import GitRepo, walk_and_assert  # tests/ is on sys.path (rootdir conftest)

    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "src/lib.rs": "pub mod store; pub mod extra;\n",
        "src/store.rs": "pub struct Store;\n",
        "src/extra.rs": "use crate::store::Store;\nimpl Store { pub fn a(&self) {} }\n",
    }).commit("base")]
    # only extra.rs is re-read: Store's own path has to come from the graph
    refs.append(repo.write({
        "src/extra.rs": "use crate::store::Store;\nimpl Store { pub fn a(&self) {} pub fn b(&self) {} }\n",
    }).commit("add a method away from its type"))

    def check(graph, ref):
        rows = graph.ro_query("MATCH (m:Method) RETURN m.qualified_name ORDER BY m.name").result_set
        assert [r[0].split("::", 1)[1] for r in rows] == ["store::Store::a", "store::Store::b"][:refs.index(ref) + 1]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", refs,
                    project="qnames", label="Rust qualified names", check_hop=check)


def test_a_resync_names_a_method_in_a_graph_older_than_the_names(shop):
    # The untouched type has no qualified_name of its own yet: its module gives it.
    shop.query("MATCH (t) WHERE t:Struct OR t:Interface REMOVE t.qualified_name")
    idx = read_rust_index(GraphWriter(shop), "rust://ws", {"shop/src/cart.rs"}, set())
    assert sorted(t.raw.name + " " + t.qualified for t in idx.types) == [
        "Sink shop::store::Sink", "Store shop::store::Store"]
