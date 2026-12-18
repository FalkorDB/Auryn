"""Regression: a scope/file whose id is a STRING PREFIX of a sibling's must not be swept when the
sibling is resynced. The scoped read-back/delete bound the id range at the child separator; without
that, editing ``…repocard`` deletes ``…repocard_data`` (Tier-0, id-prefix engine) and editing
``mod.c`` deletes ``mod.config.c`` (authored/Tier-2 engine) -- a silent incremental != full-recompute
data loss. These were found resyncing huggingface_hub (python) and reproduced for C.

Both engines are covered: python exercises `read_scoped_fingerprints`, C exercises
`read_authored_fingerprints` + `_delete_subgraph`.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, assert_graphs_equal, dump, fresh_graph, ingest_repo


def _run(conn, tmp_path, files: dict[str, str], edit: dict[str, str], project: str):
    repo = GitRepo.init(tmp_path / "repo")
    repo.write(files)
    s1 = repo.commit("c1")
    cache = tmp_path / "cache"
    incr = fresh_graph(conn, "sib_incr")
    full = fresh_graph(conn, "sib_full")
    try:
        ingest_repo(GraphWriter(incr), repo, s1, cache, project)   # baseline into the incremental graph
        repo.write(edit)
        s2 = repo.commit("c2")
        ingest_repo(GraphWriter(incr), repo, s2, cache, project)   # incremental resync c1 -> c2
        ingest_repo(GraphWriter(full), repo, s2, cache, project)   # full recompute of c2
        assert_graphs_equal(dump(full), dump(incr), f"{project} prefix-sibling")
    finally:
        for g in (incr, full):
            try:
                g.delete()
            except Exception:
                pass


def test_tier0_prefix_sibling_module_not_swept(falkordb_connection, tmp_path):
    # `pkg.repocard` is a string prefix of `pkg.repocard_data`; editing the former must not delete the
    # latter's module/class/method/param nodes.
    _run(
        falkordb_connection, tmp_path,
        files={
            "pkg/__init__.py": "",
            "pkg/repocard.py": "def card():\n    return 1\n",
            "pkg/repocard_data.py": "class CardData:\n    def to_dict(self):\n        return {}\n",
        },
        edit={"pkg/repocard.py": "def card():\n    return 111\n"},
        project="sib_py",
    )


def test_authored_prefix_sibling_file_not_swept(falkordb_connection, tmp_path):
    # Authored (C) engine: the file id `…/mod.c` is a string prefix of `…/mod.config.c`; resyncing
    # mod.c must not read+delete mod.config.c's File/static nodes.
    _run(
        falkordb_connection, tmp_path,
        files={
            "mod.c": "static int modhelper(void){ return 1; }\nint mod_entry(void){ return modhelper(); }\n",
            "mod.config.c": "static int cfghelper(void){ return 2; }\nint cfg_entry(void){ return cfghelper(); }\n",
        },
        edit={"mod.c": "static int modhelper(void){ return 100; }\nint mod_entry(void){ return modhelper(); }\n"},
        project="sib_c",
    )



def _walk(conn, tmp_path, steps: list[tuple[dict[str, str], list[str]]], project: str, gone: str | None = None):
    """Commit each (writes, removals) step; after each, the incremental graph equals a full ingest --
    or, with `gone`, holds no node of that label:id suffix (a new file that fails to parse differs from
    a full ingest anyway: the full one writes its Module stub, the resync keeps "last-good", none)."""
    repo = GitRepo.init(tmp_path / "repo")
    cache = tmp_path / "cache"
    incr = fresh_graph(conn, "sib_incr")
    try:
        for n, (writes, removes) in enumerate(steps, 1):
            if writes:
                repo.write(writes)
            if removes:
                repo.rm(*removes)
            sha = repo.commit(f"c{n}")
            ingest_repo(GraphWriter(incr), repo, sha, cache, project)
            if gone is not None:
                label, suffix = gone.split(":", 1)
                assert incr.query(f"MATCH (x:{label}) WHERE x.id ENDS WITH $s RETURN count(x)",
                                  {"s": suffix}).result_set[0][0] == (0 if n == len(steps) else 1), f"c{n}"
            elif n > 1:
                full = fresh_graph(conn, "sib_full")
                try:
                    ingest_repo(GraphWriter(full), repo, sha, cache, project)
                    assert_graphs_equal(dump(full), dump(incr), f"{project} c{n}")
                finally:
                    full.delete()
    finally:
        incr.delete()


_BROKEN = "def (:\n"


def test_a_new_broken_file_shields_no_removed_node_of_its_id(falkordb_connection, tmp_path):
    """`foo.py`'s class Bar is `…/module/foo.class.bar` -- the module id of a file `foo.class.bar.py`.
    Deleting foo.py while that file arrives broken: it has no last-good state, so it must not keep
    the class (the full ingest has none)."""
    _walk(falkordb_connection, tmp_path, [
        ({"foo.py": "class Bar:\n    pass\n"}, []),
        ({"foo.class.bar.py": _BROKEN}, ["foo.py"]),
    ], "sib_py_broken_new", gone="Class:/module/foo.class.bar")


def test_a_file_broken_since_it_arrived_stays_unestablished(falkordb_connection, tmp_path):
    """The broken file arrived a sync earlier (no longer new, still never parsed): deleting foo.py
    later still deletes its class."""
    _walk(falkordb_connection, tmp_path, [
        ({"foo.py": "class Bar:\n    pass\n"}, []),
        ({"foo.class.bar.py": _BROKEN}, []),
        ({}, ["foo.py"]),
    ], "sib_py_broken_old", gone="Class:/module/foo.class.bar")


def test_editing_a_file_keeps_a_sibling_that_continues_its_name(falkordb_connection, tmp_path):
    """Authored engine: re-emitting `foo.c` must not read `foo.c.test.c`'s nodes as its own (and
    delete them as gone)."""
    _walk(falkordb_connection, tmp_path, [
        ({"foo.c": "static int s(void) { return 1; }\nint f(void) { return s(); }\n",
          "foo.c.test.c": "static int t(void) { return 2; }\nint g(void) { return t(); }\n"}, []),
        ({"foo.c": "static int s(void) { return 3; }\nint f(void) { return s() + 1; }\n"}, []),
    ], "sib_c_edit")


def test_deleting_a_hidden_file_keeps_its_hidden_sibling(falkordb_connection, tmp_path):
    """`.foo.c` and `.foo.c.test.c`: the sibling's File stores its path without the leading dot, and
    must still count as established when `.foo.c` goes."""
    _walk(falkordb_connection, tmp_path, [
        ({".foo.c": "static int s(void) { return 1; }\nint f(void) { return s(); }\n",
          ".foo.c.test.c": "static int t(void) { return 2; }\nint g(void) { return t(); }\n"}, []),
        ({}, [".foo.c"]),
    ], "sib_c_hidden")
