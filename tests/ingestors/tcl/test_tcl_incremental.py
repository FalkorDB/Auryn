"""Equivalence oracle + incrementality proof for the Tcl incremental resync (ADR 0002), as for
Bash: for each scenario an incremental resync must produce a graph node-for-node, edge-for-edge
identical to a full recompute of the same final state.

The baseline has the cross-file references the Tcl model has -- `source` includes (IMPORTS),
name-resolved calls from procs AND from a file's own top-level code (a test file), a namespaced
proc called both by its qualified name and by its last segment, and external-command
placeholders -- so the scenarios exercise the reverse-dep + IMPORTS closure, the
placeholder-satisfaction closure, and orphan-placeholder reclamation."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest
from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.tcl.git_sync import sync_at
from auryn.ingestors.tcl.incremental import ChangeSet, incremental_tcl_sync
from sync._helpers import dump  # tests/ is on sys.path (rootdir conftest); shared with tests/sync

_PROJECT = "equiv_tcl"

_LIB = "src/lib.tcl"
_UTIL = "src/util.tcl"
_MAIN = "src/main.tcl"
_STANDALONE = "src/standalone.tcl"
_ORPHAN = "src/orphan.tcl"
_TEST = "tests/unit/basic.tcl"

_BASELINE: dict[str, str] = {
    # lib defines helper, logmsg and a namespaced ns::fmt (puts is a builtin -> no CALLS out).
    _LIB: "proc helper {} {\n    puts ok\n}\n\nproc logmsg {msg} {\n    puts $msg\n}\n\n"
          "namespace eval ns {\n    proc fmt {x} {\n        return [format %s $x]\n    }\n}\n",
    # util sources lib; greet calls helper, logmsg and ns::fmt (qualified).
    _UTIL: "source src/lib.tcl\n\nproc greet {} {\n    helper\n    logmsg hi\n    ns::fmt x\n}\n",
    # main sources util; run calls greet (project) and kubectl (external, main is its only caller).
    _MAIN: "source src/util.tcl\n\nproc run {} {\n    greet\n    kubectl apply\n}\n",
    # standalone calls curl (a different extern) and is the file-delete/rename subject.
    _STANDALONE: "proc solo {} {\n    curl https://example.com\n}\n",
    # orphan calls zeta without sourcing anything -> extern until some file defines it.
    _ORPHAN: "proc start {} {\n    zeta\n}\n",
    # a test file: its tests run at the top level, inside a framework command's braced body.
    _TEST: "source src/util.tcl\n\nstart_server {} {\n    test {greets} {\n        greet\n        assert [helper]\n    }\n}\n",
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def _full(graph, root: Path) -> None:
    src = LocalDirectorySource(root)
    sync_at(GraphWriter(graph), src, src.tree_sha(), project_name=_PROJECT, repo_uri="test://tcl", ref=None)


def _incremental(graph, root: Path, changes: ChangeSet):
    src = LocalDirectorySource(root)
    return incremental_tcl_sync(
        GraphWriter(graph), src, src.tree_sha(), changes, project_name=_PROJECT, repo_uri="test://tcl"
    )


def _diff(full: dict, inc: dict, kind: str) -> list[str]:
    msgs = []
    for key in full.keys() - inc.keys():
        msgs.append(f"  {kind} MISSING from incremental: {key}  {full[key]}")
    for key in inc.keys() - full.keys():
        msgs.append(f"  {kind} EXTRA in incremental:   {key}  {inc[key]}")
    for key in full.keys() & inc.keys():
        if full[key] != inc[key]:
            msgs.append(f"  {kind} PROP DIFF {key}:\n     full={full[key]}\n     inc ={inc[key]}")
    return msgs


def _edit(root: Path, rel: str, old: str, new: str) -> None:
    p = root / rel
    text = p.read_text()
    assert old in text, f"{old!r} not in {rel}"
    p.write_text(text.replace(old, new, 1))


@dataclass
class Case:
    id: str
    mutate: Callable[[Path], None]
    changeset: ChangeSet
    extra_baseline: dict[str, str] = field(default_factory=dict)


CASES: list[Case] = [
    Case("edit_body",
         lambda r: _edit(r, _LIB, "puts ok", "puts okay"),
         ChangeSet(modified=[_LIB])),
    Case("comment_eof",
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\n# trailing\n"),
         ChangeSet(modified=[_LIB])),
    Case("comment_top",
         lambda r: (r / _LIB).write_text("# top\n" + (r / _LIB).read_text()),
         ChangeSet(modified=[_LIB])),
    Case("rename_called",  # greet renamed; main and the test file must re-resolve -> extern greet
         lambda r: _edit(r, _UTIL, "proc greet {}", "proc welcome {}"),
         ChangeSet(modified=[_UTIL])),
    Case("delete_called",
         lambda r: _edit(r, _UTIL, "\n\nproc greet {} {\n    helper\n    logmsg hi\n    ns::fmt x\n}\n", "\n"),
         ChangeSet(modified=[_UTIL])),
    Case("rename_namespaced",  # ns::fmt -> ns::fmt2: util's qualified call becomes an extern
         lambda r: _edit(r, _LIB, "proc fmt {x}", "proc fmt2 {x}"),
         ChangeSet(modified=[_LIB])),
    Case("add_function",
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\nproc extra {} {\n    puts x\n}\n"),
         ChangeSet(modified=[_LIB])),
    Case("caller_edit_only",
         lambda r: _edit(r, _MAIN, "    greet\n    kubectl apply", "    kubectl apply\n    greet"),
         ChangeSet(modified=[_MAIN])),
    Case("test_file_edit",  # the test file's top-level code changes what it calls
         lambda r: _edit(r, _TEST, "        greet\n", "        logmsg x\n"),
         ChangeSet(modified=[_TEST])),
    Case("add_file",
         lambda r: _write(r, {"src/newmod.tcl": "source src/lib.tcl\n\nproc nm {} {\n    helper\n}\n"}),
         ChangeSet(added=["src/newmod.tcl"])),
    Case("delete_file",  # solo gone -> curl (its only caller) must be reclaimed
         lambda r: (r / _STANDALONE).unlink(),
         ChangeSet(deleted=[_STANDALONE])),
    Case("rename_file",
         lambda r: (r / _STANDALONE).rename(r / "src/renamed.tcl"),
         ChangeSet(renamed=[(_STANDALONE, "src/renamed.tcl")])),
    Case("remove_extern_call",  # ORPHAN RECLAMATION: main stops calling kubectl -> kubectl vanishes
         lambda r: _edit(r, _MAIN, "    greet\n    kubectl apply", "    greet"),
         ChangeSet(modified=[_MAIN])),
    Case("add_newly_satisfied_no_source",  # PLACEHOLDER-SAT: define zeta in lib; orphan (no source) must re-bind
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\nproc zeta {} {\n    puts z\n}\n"),
         ChangeSet(modified=[_LIB])),
    Case("add_newly_satisfied_namespaced",  # a namespaced definition satisfies a bare-tail call
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\nnamespace eval z {\n    proc zeta {} {}\n}\n"),
         ChangeSet(modified=[_LIB])),
    Case("add_missing_sourced_file",  # a sourced file appears (no procs): its importer leaves the placeholder
         lambda r: _write(r, {"src/missing.tcl": "set v 1\n"}),
         ChangeSet(added=["src/missing.tcl"]),
         extra_baseline={"src/needs.tcl": "source src/missing.tcl\n"}),
    Case("add_basename_twin",  # `source vendor/lib.tcl` bound by unique basename becomes ambiguous
         lambda r: _write(r, {"x/lib.tcl": ""}),
         ChangeSet(added=["x/lib.tcl"]),
         extra_baseline={"src/bn.tcl": "source vendor/lib.tcl\n"}),
    Case("delete_basename_twin",  # ...and binds again when the twin goes
         lambda r: (r / "x/lib.tcl").unlink(),
         ChangeSet(deleted=["x/lib.tcl"]),
         extra_baseline={"src/bn.tcl": "source vendor/lib.tcl\n", "x/lib.tcl": ""}),
    Case("dotted_prefix_sibling",  # lib.tcl's emit must not hide the untouched lib.tcl.test.tcl
         lambda r: (r / _LIB).write_text((r / _LIB).read_text()
                                         + "\nsource src/lib.tcl.test.tcl\nproc usesdotted {} {\n    dotted\n}\n"),
         ChangeSet(modified=[_LIB]),
         extra_baseline={"src/lib.tcl.test.tcl": "proc dotted {} {}\n"}),
    Case("delete_dotted_prefix_sibling",  # deleting lib2.tcl must not delete lib2.tcl.test.tcl
         lambda r: (r / "src/lib2.tcl").unlink(),
         ChangeSet(deleted=["src/lib2.tcl"]),
         extra_baseline={"src/lib2.tcl": "proc p2 {} {}\n", "src/lib2.tcl.test.tcl": "proc dotted {} {}\n"}),
    Case("add_second_definition",  # an untouched caller of `h` now reaches both definitions
         lambda r: _write(r, {"src/b.tcl": "proc h {} {}\n"}),
         ChangeSet(added=["src/b.tcl"]),
         extra_baseline={"src/a.tcl": "proc h {} {}\n", "src/t.tcl": "h\n"}),
    Case("add_namespace_preferred",  # inside ns::run, a new ns::h2 out-ranks the global h2
         lambda r: _write(r, {"src/b.tcl": "namespace eval ns {\n    proc h2 {} {}\n}\n"}),
         ChangeSet(added=["src/b.tcl"]),
         extra_baseline={"src/a.tcl": "proc h2 {} {}\nnamespace eval ns {\n    proc run {} {\n        h2\n    }\n}\n"}),
    Case("add_builtin_replacement",  # a project `sleep` takes the calls the built-in had (no edge before)
         lambda r: _write(r, {"src/mysleep.tcl": "proc sleep {ms} {}\n"}),
         ChangeSet(added=["src/mysleep.tcl"]),
         extra_baseline={"src/sl.tcl": "sleep 1\n"}),
    Case("add_shorter_tail_of_a_qualified_call",  # `other::qh` stays external when a global qh appears
         lambda r: _write(r, {"src/qh.tcl": "proc qh {} {}\n"}),
         ChangeSet(added=["src/qh.tcl"]),
         extra_baseline={"src/q.tcl": "other::qh\n"}),
    Case("add_non_identifier_proc",  # `+ 1 2` had no edge at all until a `proc +` appears
         lambda r: _write(r, {"src/plus.tcl": "proc + {a b} {}\n"}),
         ChangeSet(added=["src/plus.tcl"]),
         extra_baseline={"src/useplus.tcl": "+ 1 2\n"}),
    Case("add_non_identifier_namespace",  # `1ns::helper` had no edge (no placeholder) until defined
         lambda r: _write(r, {"src/ns1.tcl": "proc 1ns::helper {} {}\n"}),
         ChangeSet(added=["src/ns1.tcl"]),
         extra_baseline={"src/use1.tcl": "1ns::helper\n"}),
    Case("edit_beside_speculative",  # the seed keeps ns::sh speculative: usesh's `sh` still reaches the global sh
         lambda r: _edit(r, "src/usesh.tcl", "    sh\n", "    sh\n    # edited\n"),
         ChangeSet(modified=["src/usesh.tcl"]),
         extra_baseline={"src/spec.tcl": "accept_data {proc ns::sh {} {}}\n", "src/glob.tcl": "proc sh {} {}\n",
                         "src/usesh.tcl": "namespace eval ns {\n    sh\n}\n"}),
    Case("edit_own_file_beside_an_aliased_twin",  # a.tcl's bare `h` keeps only its own ns::h, as in full
         lambda r: _edit(r, "src/oa.tcl", "    h\n", "    h\n    # edited\n"),
         ChangeSet(modified=["src/oa.tcl"]),
         extra_baseline={"src/oa.tcl": "namespace eval ns {\n    proc h {} {}\n}\nproc top {} {\n    h\n}\n",
                         "src/ob.tcl": "namespace eval ns {\n    proc h {} {}\n}\n"}),
    Case("add_leading_dot_twin",  # `.lib.tcl` is its own file, not `lib.tcl`
         lambda r: _write(r, {"src/.lib.tcl": "proc dotlib {} {}\n"}),
         ChangeSet(added=["src/.lib.tcl"])),
    # a proc named as a value binds in its own file only: another file defining the name changes nothing
    Case("add_proc_named_by_a_handed_on_word_elsewhere",
         lambda r: _write(r, {"src/cbdef.tcl": "proc later {} {}\nproc check_one {} {}\n"}),
         ChangeSet(added=["src/cbdef.tcl"]),
         extra_baseline={"src/table.tcl": "proc check_one {} { helper }\n"
                                          "set procs [list check_one later]\nforeach p $procs { $p }\n"}),
    Case("edit_drops_a_handed_on_proc",
         lambda r: _edit(r, "src/table.tcl", "proc check_one {} { helper }\n", "# gone\n"),
         ChangeSet(modified=["src/table.tcl"]),
         extra_baseline={"src/table.tcl": "proc check_one {} { helper }\n"
                                          "set procs [list check_one]\nforeach p $procs { $p }\n"}),
]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_incremental_matches_full_recompute(case: Case, falkordb_connection, tmp_path):
    root = tmp_path / case.id
    _write(root, {**_BASELINE, **case.extra_baseline})

    g_inc = falkordb_connection.select_graph(f"equiv_tcl_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_tcl_full_{uuid4().hex}")
    try:
        _full(g_inc, root)          # baseline into the incremental graph
        case.mutate(root)
        _incremental(g_inc, root, case.changeset)
        _full(g_full, root)         # full recompute of the mutated tree

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, f"incremental != full for {case.id!r}:\n" + "\n".join(problems)
    finally:
        for g in (g_inc, g_full):
            with suppress(Exception):
                g.delete()


@pytest.mark.parametrize("other_name", [_PROJECT + "2", _PROJECT + "/library", _PROJECT + "/file/library"])
def test_incremental_sees_only_its_own_project(other_name, falkordb_connection, tmp_path):
    """Another project whose name extends this one's (`equiv_tcl2`, or `equiv_tcl/library`) shares
    the graph: an incremental resync must not resolve against its files, as a full one doesn't."""
    other = tmp_path / "other"
    _write(other, {"src/only2.tcl": "proc only2 {} {}\n"})
    root = tmp_path / "own"
    _write(root, {**_BASELINE, "src/needs2.tcl": "source src/only2.tcl\n"})

    def full_other(graph):
        src = LocalDirectorySource(other)
        sync_at(GraphWriter(graph), src, src.tree_sha(), project_name=other_name, repo_uri="test://tcl2", ref=None)

    g_inc = falkordb_connection.select_graph(f"equiv_tcl_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_tcl_full_{uuid4().hex}")
    try:
        full_other(g_inc)
        _full(g_inc, root)
        _edit(root, "src/needs2.tcl", "source", "\nsource")
        _incremental(g_inc, root, ChangeSet(modified=["src/needs2.tcl"]))
        full_other(g_full)
        _full(g_full, root)
        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full with a prefix-named project:\n" + "\n".join(problems)
    finally:
        for g in (g_inc, g_full):
            with suppress(Exception):
                g.delete()


def test_incremental_is_not_full_reparse(falkordb_connection, tmp_path):
    """The whole point of a delta: a one-file edit parses only the blast radius, not the tree. The
    baseline has 6 files; editing lib.tcl's body re-parses lib.tcl plus its reverse-dep closure --
    but NEVER standalone.tcl or orphan.tcl, which don't reference it."""
    root = tmp_path / "incrementality"
    _write(root, _BASELINE)
    g = falkordb_connection.select_graph(f"tcl_incrementality_{uuid4().hex}")
    try:
        _full(g, root)
        _edit(root, _LIB, "puts ok", "puts okay")
        stats = _incremental(g, root, ChangeSet(modified=[_LIB]))
        assert stats.files_parsed < 6, f"expected a partial re-parse, parsed {stats.files_parsed}/6"
        assert stats.files_cached == 6 - stats.files_parsed
    finally:
        with suppress(Exception):
            g.delete()


def test_removing_the_last_tcl_file_empties_its_subgraph(graph, tmp_path):
    """The last Tcl file going drops Tcl to zero files: the sync still runs and leaves no Tcl node."""
    import git as _git

    from auryn.core import ingest
    origin = tmp_path / "lasttcl"
    origin.mkdir()
    repo = _git.Repo.init(str(origin), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    (origin / "only.tcl").write_text("proc p {} {}\n")
    (origin / "README").write_text("x\n")
    repo.git.add(A=True)
    a = repo.index.commit("A").hexsha
    (origin / "only.tcl").unlink()
    repo.git.add(A=True)
    b = repo.index.commit("B").hexsha
    cache = tmp_path / "cache"
    # another project named beneath it (`lasttcl/library`) is none of its descendants
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "lib.tcl").write_text("proc q {} {}\n")
    ingest.ingest_directory(GraphWriter(graph), str(nested), project_name="lasttcl/library")
    ingest.ingest_repository(GraphWriter(graph), str(origin), ref=a, project_name="lasttcl", cache_root=cache)
    assert graph.query("MATCH (n:Project {id: 'tcl://lasttcl'}) RETURN count(n)").result_set[0][0] == 1
    ingest.ingest_repository(GraphWriter(graph), str(origin), ref=b, project_name="lasttcl", cache_root=cache)
    left = graph.query("MATCH (n) WHERE n.id STARTS WITH 'tcl://' AND NOT n.id STARTS WITH 'tcl://lasttcl/library' "
                       "RETURN labels(n), n.id").result_set
    assert left == [], left
