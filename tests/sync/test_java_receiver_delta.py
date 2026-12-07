"""Delta-sync oracle for Java's typed call receivers (locals, parameters, fields, static types).

A receiver typed from a local's declaration binds a CALLS edge to a project method -- or, while the
type isn't in the project, to an `extern://java/<fqcn>#<m>` placeholder. Every hop below changes what
such a receiver resolves to WITHOUT touching the calling file (the type is added, gains/loses the
member, is deleted), so incremental == full only holds if the delta re-resolves the untouched caller.
walk_and_assert checks node-for-node / edge-for-edge equality with a fresh full ingest at every hop,
forward and backward."""

from __future__ import annotations

from ._helpers import GitRepo, walk_and_assert

_USE = (
    "package app;\n\nimport com.lib.Client;\n\npublic class Use {\n"
    "    public void run(Client client) {\n"
    "        Store s = new Store();\n"       # same-package type, no import: bare name until it exists
    "        s.put(1);\n"
    "        var c = new Cache();\n"
    "        c.put(2);\n"
    "        client.send();\n"
    "    }\n}\n"
)
_STORE = "package app;\n\npublic class Store {\n    public Store() {}\n    public void put(int v) {}\n}\n"
_STORE_NO_PUT = "package app;\n\npublic class Store {\n    public Store() {}\n    public void other() {}\n}\n"
_CACHE = "package app;\n\npublic class Cache {\n    public Cache() {}\n    public void put(int v) {}\n}\n"
_CLIENT = "package com.lib;\n\npublic class Client {\n    public void send() {}\n}\n"


def _build(repo: GitRepo) -> list[str]:
    shas = []
    repo.write({"app/Use.java": _USE, "app/Cache.java": _CACHE})
    shas.append(repo.commit("c1 Store missing: s.put -> extern placeholder; c.put -> Cache.put"))
    repo.write({"app/Store.java": _STORE})
    shas.append(repo.commit("c2 add Store: untouched caller's s.put now resolves to Store.put"))
    repo.write({"app/Store.java": _STORE_NO_PUT})
    shas.append(repo.commit("c3 Store loses put: the edge is dropped (project type, missing member)"))
    repo.write({"com/lib/Client.java": _CLIENT})
    shas.append(repo.commit("c4 add com.lib.Client: the parameter receiver's placeholder heals"))
    repo.rm("app/Store.java", "app/Cache.java")
    shas.append(repo.commit("c5 delete Store + Cache: both receivers fall back to placeholders"))
    return shas


def test_java_typed_receivers_track_incremental(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas, project="jrecv", label="java recv fwd")
    idx = [0, 4, 1, 3, 0, 2, 4, 1]
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [shas[i] for i in idx],
                    project="jrecv", label="java recv leap")
