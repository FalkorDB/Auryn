"""Equivalence oracle + incrementality proof for the Bash incremental resync (ADR 0002), mirroring
the TypeScript/Python oracles: for each scenario an incremental resync must produce a graph
node-for-node, edge-for-edge identical to a full recompute of the same final state.

Bash is file-scoped (every entity nests under its `File` id) so it rides the shared engine
(core/incremental_scoped.py) via BASH_SPEC. The baseline has cross-file references -- `source`
includes (IMPORTS), bare-name project-wide calls (CALLS), and external-command placeholders
(`extern://bash/*`) -- so the scenarios exercise the reverse-dep + IMPORTS closure, the
placeholder-satisfaction closure (a bare-name call newly satisfied by a definition in a file it
does NOT `source`), and orphan-placeholder reclamation (the last caller of an external command
drops it).

Two invariants beyond node/edge equality:
  * `test_incremental_is_not_full_reparse` proves the resync parses only the blast radius, not the
    whole tree (the user's "must actually be a delta, not a re-ingest" bar).
  * the equivalence itself guarantees a commit round-trip restores the exact prior graph.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.bash.git_sync import sync_at
from auryn.ingestors.bash.incremental import ChangeSet, incremental_bash_sync
from sync._helpers import dump  # tests/ is on sys.path (rootdir conftest); shared with tests/sync

_PROJECT = "equiv_bash"

_LIB = "src/lib.sh"
_UTIL = "src/util.sh"
_MAIN = "src/main.sh"
_STANDALONE = "src/standalone.sh"
_ORPHAN = "src/orphan.sh"

_BASELINE: dict[str, str] = {
    # lib defines helper + logmsg (printf is a builtin -> dropped, so these have no CALLS out).
    _LIB: "helper() {\n    printf ok\n}\n\nlogmsg() {\n    printf log\n}\n",
    # util sources lib and defines greet, which calls both lib functions by bare name.
    _UTIL: "source ./lib.sh\n\ngreet() {\n    helper\n    logmsg\n}\n",
    # main sources util, defines run() calling greet (project fn) and kubectl (external command ->
    # extern placeholder that main is the SOLE caller of -- the clean orphan-reclamation subject).
    _MAIN: "source ./util.sh\n\nrun() {\n    greet\n    kubectl apply\n}\n",
    # standalone calls curl (a DIFFERENT extern) and is never touched by most cases -> curl must
    # survive; solo is the file-delete/rename subject.
    _STANDALONE: "solo() {\n    curl https://example.com\n}\n",
    # orphan calls zeta by bare name but does NOT source anything -> zeta is an extern placeholder
    # until some file defines it (the placeholder-satisfaction subject).
    _ORPHAN: "start() {\n    zeta\n}\n",
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def _full(graph, root: Path) -> None:
    src = LocalDirectorySource(root)
    sync_at(GraphWriter(graph), src, src.tree_sha(), project_name=_PROJECT, repo_uri="test://bash", ref=None)


def _incremental(graph, root: Path, changes: ChangeSet):
    src = LocalDirectorySource(root)
    return incremental_bash_sync(
        GraphWriter(graph), src, src.tree_sha(), changes, project_name=_PROJECT, repo_uri="test://bash"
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
         lambda r: _edit(r, _LIB, "printf ok", "printf okay"),
         ChangeSet(modified=[_LIB])),
    Case("comment_eof",
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\n# trailing\n"),
         ChangeSet(modified=[_LIB])),
    Case("comment_top",
         lambda r: (r / _LIB).write_text("# top\n" + (r / _LIB).read_text()),
         ChangeSet(modified=[_LIB])),
    Case("rename_called",  # greet renamed; main (caller + importer) must re-resolve -> extern greet
         lambda r: _edit(r, _UTIL, "greet() {", "welcome() {"),
         ChangeSet(modified=[_UTIL])),
    Case("delete_called",  # greet removed; main's call becomes an extern placeholder
         lambda r: _edit(r, _UTIL, "\n\ngreet() {\n    helper\n    logmsg\n}\n", "\n"),
         ChangeSet(modified=[_UTIL])),
    Case("add_function",
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\nextra() {\n    printf x\n}\n"),
         ChangeSet(modified=[_LIB])),
    Case("caller_edit_only",
         lambda r: _edit(r, _MAIN, "    greet\n    kubectl apply", "    kubectl apply\n    greet"),
         ChangeSet(modified=[_MAIN])),
    Case("add_file",
         lambda r: _write(r, {"src/newmod.sh": "source ./lib.sh\n\nnm() {\n    helper\n}\n"}),
         ChangeSet(added=["src/newmod.sh"])),
    Case("delete_file",  # solo gone -> curl (its only caller) must be reclaimed
         lambda r: (r / _STANDALONE).unlink(),
         ChangeSet(deleted=[_STANDALONE])),
    Case("rename_file",
         lambda r: (r / _STANDALONE).rename(r / "src/renamed.sh"),
         ChangeSet(renamed=[(_STANDALONE, "src/renamed.sh")])),
    Case("remove_extern_call",  # ORPHAN RECLAMATION: main stops calling kubectl -> kubectl vanishes
         lambda r: _edit(r, _MAIN, "    greet\n    kubectl apply", "    greet"),
         ChangeSet(modified=[_MAIN])),
    Case("add_newly_satisfied_no_source",  # PLACEHOLDER-SAT: define zeta in lib; orphan.sh (no source) must re-bind
         lambda r: (r / _LIB).write_text((r / _LIB).read_text() + "\nzeta() {\n    printf z\n}\n"),
         ChangeSet(modified=[_LIB])),
    # A call takes the first definition in id order: one added ahead takes over the callers (util).
    Case("add_file_with_earlier_definition",
         lambda r: _write(r, {"src/a.sh": "helper() {\n    printf a\n}\n"}),
         ChangeSet(added=["src/a.sh"])),
    Case("add_earlier_definition_to_a_file",
         lambda r: (r / "src/a.sh").write_text("helper() {\n    printf a\n}\n"),
         ChangeSet(modified=["src/a.sh"]), {"src/a.sh": "other() {\n    printf a\n}\n"}),
    Case("remove_earlier_definition",
         lambda r: (r / "src/a.sh").unlink(),
         ChangeSet(deleted=["src/a.sh"]), {"src/a.sh": "helper() {\n    printf a\n}\n"}),
    Case("add_later_definition",  # changes nothing for the callers
         lambda r: _write(r, {"src/z.sh": "helper() {\n    printf z\n}\n"}),
         ChangeSet(added=["src/z.sh"])),
    Case("wrapper_named_as_its_callee",  # `ls` in `ls()` is a self-call (no edge) until a.sh defines ls
         lambda r: _write(r, {"src/a.sh": "ls() {\n    printf a\n}\n"}),
         ChangeSet(added=["src/a.sh"]), {"src/wrap.sh": "ls() {\n    ls -G\n}\n"}),
    # `source` is matched against the file list: a file that comes or goes can change what it means.
    Case("add_sourced_file",
         lambda r: _write(r, {"src/late.sh": "late() {\n    printf l\n}\n"}),
         ChangeSet(added=["src/late.sh"]), {"src/user.sh": "source ./late.sh\n"}),
    Case("add_better_match_for_a_source",
         lambda r: _write(r, {"late.sh": "late() {\n    printf l\n}\n"}),
         ChangeSet(added=["late.sh"]), {"src/user.sh": "source ./late.sh\n", "src/late.sh": "one() {\n    printf 1\n}\n"}),
    Case("better_match_for_a_source_that_was_its_own_file",  # sourcing itself left no edge
         lambda r: _write(r, {"late.sh": "late() {\n    printf l\n}\n"}),
         ChangeSet(added=["late.sh"]), {"src/late.sh": "source ./late.sh\n"}),
    Case("second_file_makes_a_basename_ambiguous",
         lambda r: _write(r, {"b/late.sh": "two() {\n    printf 2\n}\n"}),
         ChangeSet(added=["b/late.sh"]), {"src/user.sh": "source /opt/late.sh\n", "a/late.sh": "one() {\n    printf 1\n}\n"}),
    Case("removed_file_makes_a_basename_unique",
         lambda r: (r / "b/late.sh").unlink(),
         ChangeSet(deleted=["b/late.sh"]),
         {"src/user.sh": "source /opt/late.sh\n", "a/late.sh": "one() {\n    printf 1\n}\n",
          "b/late.sh": "two() {\n    printf 2\n}\n"}),
]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_incremental_matches_full_recompute(case: Case, falkordb_connection, tmp_path):
    root = tmp_path / case.id
    _write(root, {**_BASELINE, **case.extra_baseline})

    g_inc = falkordb_connection.select_graph(f"equiv_bash_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_bash_full_{uuid4().hex}")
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
            try:
                g.delete()
            except Exception:
                pass


def test_incremental_is_not_full_reparse(falkordb_connection, tmp_path):
    """The whole point of a delta: a one-file edit parses only the blast radius, not the tree. The
    baseline has 5 files; editing lib.sh's body re-parses lib.sh plus its reverse-dep closure
    (util, main, newmod-style importers) -- but NEVER standalone.sh or orphan.sh, which don't
    reference it. Asserts files_parsed is a small fraction of the corpus (a full recompute would
    report all 5)."""
    root = tmp_path / "incrementality"
    _write(root, _BASELINE)
    g = falkordb_connection.select_graph(f"bash_incrementality_{uuid4().hex}")
    try:
        _full(g, root)
        _edit(root, _LIB, "printf ok", "printf okay")
        stats = _incremental(g, root, ChangeSet(modified=[_LIB]))
        # lib.sh + its callers (util via CALLS/IMPORTS). standalone.sh and orphan.sh are untouched
        # and unrelated, so they are NEVER re-parsed. A full recompute would parse all 5 files.
        assert stats.files_parsed < 5, f"expected a partial re-parse, parsed {stats.files_parsed}/5"
        assert stats.files_cached == 5 - stats.files_parsed
    finally:
        try:
            g.delete()
        except Exception:
            pass


def test_incremental_ignores_a_project_whose_id_starts_with_this_one(falkordb_connection, tmp_path):
    """Two copies of a repo in one graph, one project id a prefix of the other: a changed file still
    binds to its own project's functions, not to the same-named ones of the copy. Its id continues
    with a "-", which sorts before "/": the copy's functions would win the bare-name pick."""
    root, other_root = tmp_path / "app", tmp_path / "app2"
    _write(root, _BASELINE)
    _write(other_root, _BASELINE)
    g_inc = falkordb_connection.select_graph(f"equiv_bash_prefix_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_bash_prefix_full_{uuid4().hex}")
    try:
        _full(g_inc, root)
        src = LocalDirectorySource(other_root)
        sync_at(GraphWriter(g_inc), src, src.tree_sha(), project_name=_PROJECT + "-copy", repo_uri="test://bash", ref=None)
        _edit(root, _MAIN, "kubectl apply", "kubectl delete")
        _incremental(g_inc, root, ChangeSet(modified=[_MAIN]))
        _full(g_full, root)

        prefix = f"bash://{_PROJECT}/"
        nf, ef = dump(g_full, prefix)
        ni, ei = dump(g_inc, prefix)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full beside a project with a longer id:\n" + "\n".join(problems)
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass
