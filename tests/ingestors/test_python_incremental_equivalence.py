"""Equivalence oracle for the Python `ast` incremental resync (ADR 0002).

The whole bet behind incremental resync is that git (what changed) + the graph (what's
affected) let us re-emit ONLY the blast radius and get a graph identical to a full
recompute. This test proves exactly that: for each scenario it builds two graphs --

  * G_full: a fresh full recompute of the mutated tree, and
  * G_inc:  a full recompute of the BASELINE tree, then `incremental_ast_sync` applying the
            scenario's ChangeSet --

and asserts they are node-for-node, edge-for-edge identical. A wrong/incomplete affected
set (the failure mode that would silently leave the graph stale) fails here loudly.

The baseline project deliberately has cross-module references (pkg/caller.py imports+calls
pkg/sentinel.py) so rename/signature/delete scenarios exercise the reverse-dep closure, not
just single-file edits.

The one xfail encodes a known, documented prototype gap: a *newly-satisfiable* reference
through an import (the `ast` engine records no breadcrumb -- no IMPORTS edge -- so a module
that only now resolves a name isn't rediscovered). See incremental.py's module docstring.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest

from auryn.core.graph_client import GraphWriter
from auryn.core.lifecycle import execute_forget, plan_forget
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.python.file_parser import parse_module
from auryn.ingestors.python.git_sync import GitPythonProjectConfig, sync_at
from auryn.ingestors.python.incremental import PYTHON_SPEC, ChangeSet, incremental_ast_sync
from sync._helpers import dump  # tests/ is on sys.path (rootdir conftest); shared with tests/sync

_PROJECT = "equiv"

_BASELINE: dict[str, str] = {
    "pkg/__init__.py": "",
    "pkg/sentinel.py": (
        "def alpha(x):\n    return x + 1\n\n\n"
        "def beta(x):\n    return x + 2\n\n\n"
        "def gamma(x):\n    return x + 3\n"
    ),
    "pkg/caller.py": (
        "from pkg.sentinel import alpha, beta\n\n\n"
        "def use():\n    return alpha(1) + beta(2)\n"
    ),
    "standalone.py": "def solo():\n    return 0\n",
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def _config() -> GitPythonProjectConfig:
    return GitPythonProjectConfig(repo_uri="test://equiv", project_name=_PROJECT)


def _full(graph, root: Path) -> None:
    src = LocalDirectorySource(root)
    sync_at(GraphWriter(graph), _config(), src, src.tree_sha(), None, engine="ast")


def _incremental(graph, root: Path, changes: ChangeSet) -> None:
    src = LocalDirectorySource(root)
    incremental_ast_sync(GraphWriter(graph), _config(), src, src.tree_sha(), changes)


def _diff(full: dict, inc: dict, kind: str) -> list[str]:
    msgs = []
    for key in full.keys() - inc.keys():
        msgs.append(f"  {kind} MISSING from incremental: {key}")
    for key in inc.keys() - full.keys():
        msgs.append(f"  {kind} EXTRA in incremental:   {key}")
    for key in full.keys() & inc.keys():
        if full[key] != inc[key]:
            msgs.append(f"  {kind} PROP DIFF {key}:\n     full={full[key]}\n     inc ={inc[key]}")
    return msgs


# -- scenarios ---------------------------------------------------------------------------


@dataclass
class Case:
    id: str
    mutate: Callable[[Path], None]
    changeset: ChangeSet
    extra_baseline: dict[str, str] = field(default_factory=dict)
    xfail: str | None = None
    expect: tuple[str, ...] = ()  # node ids the full graph must have (else the case proves nothing)


def _edit(root: Path, rel: str, old: str, new: str) -> None:
    p = root / rel
    text = p.read_text()
    assert old in text, f"{old!r} not in {rel}"
    p.write_text(text.replace(old, new, 1))


_SENT = "pkg/sentinel.py"

_GUARDED = "pkg/guarded.py"
_G = "python://equiv/module/pkg.guarded"
_GUARDED_BASELINE = {
    _GUARDED: (
        "import os\n\n"
        "if not os.environ.get('MODE'):\n"
        "    def g1(x):\n        return x + 1\n\n"
        "try:\n"
        "    class K:\n"
        "        if True:\n"
        "            def m(self):\n                return g1(1)\n"
        "except ImportError:\n    pass\n\n"
        "if os.name == 'nt':\n"
        "    def both(x):\n        return 'a'\n"
        "else:\n"
        "    def both(x):\n        return 'b'\n"
    ),
    "pkg/guser.py": (
        "from pkg.guarded import K, both, g1, g2\n\n\n"
        "def u():\n    return g1(1) + both(2) + g2(3) + K().m()\n"
    ),
}

CASES: list[Case] = [
    Case("edit_body",
         lambda r: _edit(r, _SENT, "return x + 1", "return x + 111"),
         ChangeSet(modified=[_SENT])),
    Case("comment_eof",
         lambda r: (r / _SENT).write_text((r / _SENT).read_text() + "\n# trailing\n"),
         ChangeSet(modified=[_SENT])),
    Case("comment_top",
         lambda r: (r / _SENT).write_text("# top\n" + (r / _SENT).read_text()),
         ChangeSet(modified=[_SENT])),
    Case("edit_signature_called",  # alpha is called by caller -> reverse-dep must move the edge
         lambda r: _edit(r, _SENT, "def alpha(x):", "def alpha(x, y):"),
         ChangeSet(modified=[_SENT])),
    Case("rename_symbol_called",  # rename alpha -> caller's edge must drop (now unresolved)
         lambda r: _edit(r, _SENT, "def alpha(x):", "def alpha_renamed(x):"),
         ChangeSet(modified=[_SENT])),
    Case("delete_function_called",  # delete beta (caller calls it)
         lambda r: _edit(r, _SENT, "def beta(x):\n    return x + 2\n\n\n", ""),
         ChangeSet(modified=[_SENT])),
    Case("delete_function_unref",  # delete gamma (nobody calls it)
         lambda r: _edit(r, _SENT, "def gamma(x):\n    return x + 3\n", ""),
         ChangeSet(modified=[_SENT])),
    Case("add_function_unref",
         lambda r: (r / _SENT).write_text((r / _SENT).read_text() + "\n\ndef added(x):\n    return x\n"),
         ChangeSet(modified=[_SENT])),
    Case("caller_edit_only",
         lambda r: _edit(r, "pkg/caller.py", "return alpha(1) + beta(2)", "return beta(2) + alpha(1)"),
         ChangeSet(modified=["pkg/caller.py"])),
    Case("add_file",
         lambda r: _write(r, {"pkg/newmod.py": "from pkg.sentinel import alpha\n\n\ndef g():\n    return alpha(9)\n"}),
         ChangeSet(added=["pkg/newmod.py"])),
    Case("delete_file",
         lambda r: (r / "standalone.py").unlink(),
         ChangeSet(deleted=["standalone.py"])),
    Case("rename_file",
         lambda r: (r / "standalone.py").rename(r / "renamed.py"),
         ChangeSet(renamed=[("standalone.py", "renamed.py")])),
    Case("add_newly_satisfied",  # lonely references a name that only now exists; IMPORTS edge
         lambda r: (r / _SENT).write_text((r / _SENT).read_text() + "\n\ndef zeta(x):\n    return x\n"),
         ChangeSet(modified=[_SENT]),  # closure finds lonely via IMPORTS -> pkg.sentinel
         extra_baseline={"lonely.py": "from pkg.sentinel import zeta\n\n\ndef f():\n    return zeta(1)\n"}),
    # Prefix-sibling scopes: the scoped read-back/delete must bound the id range at the child
    # separator, or editing `…repocard` sweeps `…repocard_data` (its id continues with `_`, not
    # `.`) and the incremental graph silently loses the sibling. Regression for the delta-sync
    # data-loss found on huggingface_hub (repocard vs repocard_data).
    Case("edit_prefix_sibling_module",
         lambda r: _edit(r, "pkg/repocard.py", "return 1", "return 111"),
         ChangeSet(modified=["pkg/repocard.py"]),
         extra_baseline={
             "pkg/repocard.py": "def card():\n    return 1\n",
             "pkg/repocard_data.py": (
                 "class CardData:\n    def to_dict(self):\n        return {}\n\n\n"
                 "def eval_results():\n    return 2\n"
             ),
         }),
    Case("delete_prefix_sibling_module",  # deleting `…repocard` must not DETACH DELETE `…repocard_data`
         lambda r: (r / "pkg/repocard.py").unlink(),
         ChangeSet(deleted=["pkg/repocard.py"]),
         extra_baseline={
             "pkg/repocard.py": "def card():\n    return 1\n",
             "pkg/repocard_data.py": (
                 "class CardData:\n    def to_dict(self):\n        return {}\n\n\n"
                 "def eval_results():\n    return 2\n"
             ),
         }),
    # Nested sub-package: editing a parent package `__init__` must not sweep a sub-package's nodes
    # (their ids continue the parent's dotted path with the separator -> excluded by longest-prefix
    # ownership, not by the range alone).
    Case("edit_parent_pkg_init_keeps_subpackage",
         lambda r: (r / "pkg/__init__.py").write_text("__version__ = '2'\n"),
         ChangeSet(modified=["pkg/__init__.py"]),
         extra_baseline={
             "pkg/sub/__init__.py": "",
             "pkg/sub/mod.py": "class SubThing:\n    def x(self):\n        return 1\n",
         }),
    # Defs under module- and class-level blocks (`if not settings.TEST_SERVER_MODE: def test_x()`)
    # are the module's / class's: adding or removing one must re-emit what calls it, as for a top-level def.
    Case("add_def_in_if",
         lambda r: _edit(r, _GUARDED, "    def g1(x):", "    def g2(x):\n        return x\n\n    def g1(x):"),
         ChangeSet(modified=[_GUARDED]),
         extra_baseline=_GUARDED_BASELINE, expect=(f"{_G}.func.g1(x)", f"{_G}.func.g2(x)")),
    Case("remove_def_in_if",  # g1 is called by guser
         lambda r: _edit(r, _GUARDED, "    def g1(x):\n        return x + 1\n", "    pass\n"),
         ChangeSet(modified=[_GUARDED]),
         extra_baseline=_GUARDED_BASELINE, expect=(f"{_G}.class.k.method.m(self)",)),
    Case("add_method_in_class_if",
         lambda r: _edit(r, _GUARDED, "        def m(self):", "        def m2(self):\n                return 2\n\n            def m(self):"),
         ChangeSet(modified=[_GUARDED]),
         extra_baseline=_GUARDED_BASELINE, expect=(f"{_G}.class.k.method.m2(self)",)),
    Case("edit_def_on_both_branches",
         lambda r: _edit(r, _GUARDED, "return 'b'", "return 'bb'"),
         ChangeSet(modified=[_GUARDED]),
         extra_baseline=_GUARDED_BASELINE, expect=(f"{_G}.func.both(x)",)),
]


# A `src/` layout: import-root detection (Option A) must anchor dotted paths at `pkg` (strip
# `src/`), and the full + incremental engines -- which each build the package context from the
# same complete file list -- must STILL produce byte-identical graphs. This pins that making the
# derivation context-sensitive did not break the equivalence bet.
_SRC_BASELINE: dict[str, str] = {
    "src/pkg/__init__.py": "",
    "src/pkg/sentinel.py": "def alpha(x):\n    return x + 1\n\n\ndef beta(x):\n    return x + 2\n",
    "src/pkg/caller.py": "from pkg.sentinel import alpha\n\n\ndef use():\n    return alpha(1)\n",
}


@pytest.mark.parametrize(
    "mutate,changes",
    [
        (lambda r: _edit(r, "src/pkg/sentinel.py", "return x + 1", "return x + 9"),
         ChangeSet(modified=["src/pkg/sentinel.py"])),
        (lambda r: _write(r, {"src/pkg/newmod.py": "from pkg.sentinel import beta\n\n\ndef g():\n    return beta(2)\n"}),
         ChangeSet(added=["src/pkg/newmod.py"])),
    ],
    ids=["edit_body", "add_file"],
)
def test_incremental_matches_full_for_src_layout(mutate, changes, falkordb_connection, tmp_path):
    root = tmp_path / "srclayout"
    _write(root, _SRC_BASELINE)
    g_inc = falkordb_connection.select_graph(f"equiv_src_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_src_full_{uuid4().hex}")
    try:
        _full(g_inc, root)
        mutate(root)
        _incremental(g_inc, root, changes)
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (src layout):\n" + "\n".join(problems)
        # the dotted path is import-root-anchored -- `src/` stripped (would be `src.pkg.sentinel` before)
        assert any(nid.endswith("module/pkg.sentinel") for _, nid in nf), "expected src/ stripped from dotted path"
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_incremental_matches_full_recompute(case: Case, falkordb_connection, tmp_path):
    root = tmp_path / case.id
    _write(root, {**_BASELINE, **case.extra_baseline})

    g_inc = falkordb_connection.select_graph(f"equiv_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_full_{uuid4().hex}")
    try:
        _full(g_inc, root)          # baseline into the incremental graph
        case.mutate(root)           # apply the edit
        _incremental(g_inc, root, case.changeset)
        _full(g_full, root)         # full recompute of the mutated tree

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")

        if case.xfail:
            if not problems:
                pytest.fail(f"xfail scenario {case.id!r} unexpectedly PASSED -- gap may be fixed: {case.xfail}")
            pytest.xfail(f"{case.xfail}; divergences:\n" + "\n".join(problems))
        assert not problems, f"incremental != full for {case.id!r}:\n" + "\n".join(problems)
        assert not set(case.expect) - {nid for _, nid in nf}, "the full graph lacks a node the case is about"
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


# A function handed on as a value before it exists leaves no edge and no placeholder: only the hidden
# resolution refs of the scope naming it lead a resync that defines it back there.
_WORK = "def work():\n    return 1\n"


@pytest.mark.parametrize("importer,source,defines", [
    ("user.py", "from pkg.jobs import work\n\nTABLE = [work]\n", "pkg/jobs.py"),
    ("user.py", "from pkg import jobs as j\n\n\ndef go(run):\n    run(j.work)\n", "pkg/jobs.py"),
    ("user.py", "import pkg.jobs as j\n\n\nclass C:\n    def go(self, run):\n        run(j.work)\n", "pkg/jobs.py"),
    ("pkg/user.py", "from . import jobs\n\n\ndef go(run):\n    run(jobs.work)\n", "pkg/jobs.py"),
    ("pkg/__init__.py", "from . import jobs\n\nTABLE = [jobs.work]\n", "pkg/jobs.py"),
    ("user.py", "from pkg.jobs import work\n\nTABLE = [work]\n", "pkg/jobs/__init__.py"),
    # against a root __init__.py
    ("user.py", "from . import jobs\n\nTABLE = [jobs.work]\n", "jobs.py"),
    ("__init__.py", "from . import jobs\n\nTABLE = [jobs.work]\n", "jobs.py"),
], ids=["from_module", "aliased", "import_as", "relative", "package_init", "subpackage", "root", "root_init"])
@pytest.mark.parametrize("before,after", [
    (None, _WORK), ("def other():\n    return 0\n", "def other():\n    return 0\n\n\n" + _WORK),
    ("def Work():\n    return 1\n", _WORK),  # its id stays: ids are lowercase
], ids=["new_module", "module_gains_it", "renamed_in_case"])
def test_defining_a_function_binds_the_scopes_already_handing_it_on(
        importer, source, defines, before, after, falkordb_connection, tmp_path):
    root = tmp_path / "refs"
    _write(root, {**_BASELINE, **({"__init__.py": ""} if defines == "jobs.py" else {}), importer: source,
                  **({defines: before} if before else {}),
                  # hands on another function of the package: not affected
                  "bystander.py": "from pkg import sentinel\n\nTABLE = [sentinel.alpha]\n"})
    g_inc = falkordb_connection.select_graph(f"equiv_refs_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_refs_full_{uuid4().hex}")
    bound = "MATCH (x)-[r:CALLS {resolution: 'reference'}]->({name: 'work'}) RETURN count(x)"
    try:
        _full(g_inc, root)
        assert g_inc.ro_query(bound).result_set == [[0]]
        _write(root, {defines: after})
        src = LocalDirectorySource(root)
        changes = ChangeSet(modified=[defines]) if before else ChangeSet(added=[defines])
        stats = incremental_ast_sync(GraphWriter(g_inc), _config(), src, src.tree_sha(), changes)
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (function defined after it is handed on):\n" + "\n".join(problems)
        assert g_inc.ro_query(bound).result_set == [[1]]
        # a new top-level module re-emits the root `__init__.py` too (_new_module_importers)
        root_init = before is None and (importer, defines) == ("user.py", "jobs.py")
        assert stats.files_parsed == 2 + root_init, "only the definer and the file handing its function on"
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


_REBOUND = _WORK + "\n\nwork = 5\n"


@pytest.mark.parametrize("source", [
    "from pkg.jobs import work\n\nTABLE = [work]\n",
    "from pkg import jobs\n\nTABLE = [jobs.work]\n",  # its IMPORTS edge names only the package
], ids=["from_module", "submodule"])
@pytest.mark.parametrize("changed,before,after,bound_after", [
    ("pkg/jobs.py", _WORK, _REBOUND, 0),
    ("pkg/jobs.py", _REBOUND, _WORK, 1),
    ("user.py", _REBOUND, None, 0),  # the definer isn't parsed: the graph has to say it rebinds the name
], ids=["definer_rebinds_it", "definer_stops", "only_the_user_changes"])
def test_a_function_its_module_rebinds_is_bound_as_by_a_full_ingest(
        source, changed, before, after, bound_after, falkordb_connection, tmp_path):
    root = tmp_path / "rebound"
    _write(root, {**_BASELINE, "pkg/jobs.py": before, "user.py": source})
    g_inc = falkordb_connection.select_graph(f"equiv_rebound_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_rebound_full_{uuid4().hex}")
    bound = "MATCH (x)-[r:CALLS {resolution: 'reference'}]->({name: 'work'}) RETURN count(x)"
    try:
        _full(g_inc, root)
        _write(root, {changed: after if after is not None else source + "OTHER = 1\n"})
        src = LocalDirectorySource(root)
        incremental_ast_sync(GraphWriter(g_inc), _config(), src, src.tree_sha(), ChangeSet(modified=[changed]))
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (rebound function):\n" + "\n".join(problems)
        assert g_inc.ro_query(bound).result_set == [[bound_after]]
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


# The ingested directory is itself a package (a root `__init__.py`, dotted path ""). A caller's
# `from . import exported` must depend on the root Package whether or not the root defines
# `exported` yet, so an edit that only adds (or drops) it in `__init__.py` re-emits the caller.
_ROOT_CALLER = "from . import exported\n\n\ndef call_root():\n    return exported()\n"
_ROOT_DEFINES = "def exported():\n    return 1\n"


@pytest.mark.parametrize("before,after,extra", [
    ("", _ROOT_DEFINES, {}),
    (_ROOT_DEFINES, "", {}),
    # `exported.py` exists too: the import names the module until the root defines `exported`
    ("", _ROOT_DEFINES, {"exported.py": "def other():\n    return 2\n"}),
], ids=["added", "removed", "added_over_a_same_named_module"])
def test_incremental_matches_full_for_a_root_package_member(before, after, extra, falkordb_connection, tmp_path):
    root = tmp_path / "rootpkg"
    _write(root, {"__init__.py": before, "caller.py": _ROOT_CALLER, **extra})
    g_inc = falkordb_connection.select_graph(f"equiv_root_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_root_full_{uuid4().hex}")
    try:
        _full(g_inc, root)
        (root / "__init__.py").write_text(after)
        _incremental(g_inc, root, ChangeSet(modified=["__init__.py"]))
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (root package member):\n" + "\n".join(problems)
        calls = g_full.ro_query("MATCH (:Function {name: 'call_root'})-[:CALLS]->(t) RETURN t.name").result_set
        assert calls == ([["exported"]] if after else [])
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


def test_adding_a_root_initializer_matches_full_recompute(falkordb_connection, tmp_path):
    """A root `__init__.py` that appears turns `from . import exported` from an import of an
    external module `exported` into one of the root package; no edge ties the caller to the new
    file, so the git-routed resync re-emits every file rather than leave it stale."""
    import git

    from auryn.ingestors.python.git_sync import sync

    root = tmp_path / "rootinit"
    _write(root, {"caller.py": _ROOT_CALLER})
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@example.com")
        cw.set_value("user", "name", "T")
    repo.git.add(A=True)
    repo.index.commit("init")
    cfg = GitPythonProjectConfig(repo_uri=str(root), project_name=_PROJECT)
    g_inc = falkordb_connection.select_graph(f"equiv_rootinit_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_rootinit_full_{uuid4().hex}")
    try:
        sync(GraphWriter(g_inc), cfg, "main", cache_root=tmp_path / "c_inc", engine="ast")
        _write(root, {"__init__.py": _ROOT_DEFINES})
        repo.git.add(A=True)
        repo.index.commit("add a root __init__")
        sync(GraphWriter(g_inc), cfg, "main", cache_root=tmp_path / "c_inc", engine="ast")
        sync(GraphWriter(g_full), cfg, "main", cache_root=tmp_path / "c_full", engine="ast")

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (root __init__ added):\n" + "\n".join(problems)
        calls = g_full.ro_query("MATCH (:Function {name: 'call_root'})-[:CALLS]->(t) RETURN t.name").result_set
        assert calls == [["exported"]]
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


def test_any_change_to_the_root_initializer_reemits_every_file():
    """The working-tree route reports an added root `__init__.py` as modified, so the widening can't
    wait for `added`; a nested package's initializer stays on the blast radius."""
    from auryn.ingestors.python.incremental import PYTHON_SPEC

    widens = PYTHON_SPEC.reemit_all_on_changes
    assert widens(ChangeSet(modified=["__init__.py"]))
    assert widens(ChangeSet(added=["__init__.py"]))
    assert widens(ChangeSet(deleted=["__init__.py"]))
    assert widens(ChangeSet(renamed=[("__init__.py", "core.py")]))
    assert not widens(ChangeSet(modified=["pkg/__init__.py", "caller.py"], added=["pkg/new.py"]))


_NEWMOD = (
    "def fn():\n    return 1\n\n\n"
    "class Thing:\n    def __init__(self):\n        self.x = 1\n"
)


def _uses(import_line: str, receiver: str) -> str:
    # `missing` is a name the module does not define: a dangling reference once the module exists
    return (f"{import_line}\n\n\ndef use():\n    {receiver}.missing()\n"
            f"    return {receiver}.fn(), {receiver}.Thing()\n")


@pytest.mark.parametrize("importer,source,new_file", [
    ("user.py", _uses("from pkg import newmod", "newmod"), "pkg/newmod.py"),
    ("user.py", _uses("from pkg import newmod as nm", "nm"), "pkg/newmod.py"),
    ("pkg/user.py", _uses("from . import newmod", "newmod"), "pkg/newmod.py"),
    ("pkg/__init__.py", _uses("from . import newmod", "newmod"), "pkg/newmod.py"),
    ("user.py", _uses("from pkg import newmod", "newmod"), "pkg/newmod/__init__.py"),
    ("user.py", _uses("import pkg.newmod as nm", "nm"), "pkg/newmod.py"),
    ("user.py", "from pkg.newmod import Thing\n\n\nclass Sub(Thing):\n    pass\n\n\ndef make() -> Thing:\n"
                "    return Thing()\n", "pkg/newmod.py"),
    # against a root __init__.py, whose importers leave no placeholder for the module itself
    ("user.py", _uses("from . import newmod", "newmod"), "newmod.py"),
    ("user.py", _uses("from . import newmod as nm", "nm"), "newmod.py"),
    ("user.py", "from . import newmod as nm\n", "newmod.py"),
    ("__init__.py", _uses("from . import newmod", "newmod"), "newmod.py"),
    ("__init__.py", "from .newmod import Thing\n\n\ndef use():\n    return Thing()\n", "newmod.py"),
    ("__init__.py", "from . import newmod\n", "newmod/__init__.py"),
], ids=["from_package", "aliased", "relative", "package_init", "subpackage", "import_as", "from_module",
        "root", "root_aliased", "root_import_only", "root_init", "root_init_from_module", "root_init_subpackage"])
@pytest.mark.parametrize("renamed_in", [False, True], ids=["added", "renamed_in"])
def test_adding_a_module_reemits_the_files_that_import_it(
        importer, source, new_file, renamed_in, falkordb_connection, tmp_path):
    root = tmp_path / "newmod"
    # the root initializer is always re-emitted: its own import of the module leaves no trace
    emitted = {new_file, importer} | ({"__init__.py"} if new_file.startswith("newmod") else set())
    _write(root, {**_BASELINE, **({"__init__.py": ""} if "__init__.py" in emitted else {}), importer: source,
                  # imports another submodule of the same package: not affected
                  "bystander.py": "from pkg import sentinel\n\n\ndef b():\n    return sentinel.alpha(1)\n"})
    if renamed_in:
        _write(root, {"oldmod.py": _NEWMOD})
    g_inc = falkordb_connection.select_graph(f"equiv_newmod_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_newmod_full_{uuid4().hex}")
    try:
        _full(g_inc, root)
        _write(root, {new_file: _NEWMOD})
        if renamed_in:
            (root / "oldmod.py").unlink()
        changes = ChangeSet(renamed=[("oldmod.py", new_file)]) if renamed_in else ChangeSet(added=[new_file])
        src = LocalDirectorySource(root)
        stats = incremental_ast_sync(GraphWriter(g_inc), _config(), src, src.tree_sha(), changes)
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (module added after its importer):\n" + "\n".join(problems)
        assert stats.files_parsed == len(emitted), "only the new module and its importers are re-emitted"
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


@pytest.mark.parametrize("importer,source", [
    ("user.py", "from pkg import newmod\n\n\ndef use():\n    return newmod.fn()\n"),
    ("user.py", "from pkg import newmod as nm\n\n\ndef use():\n    return nm.fn()\n"),
    ("user.py", "from pkg import newmod as nm\n\n\ndef use():\n    return nm.Thing()\n"),
    ("user.py", "import pkg.newmod as nm\n"),
    ("user.py", "from pkg.newmod import Thing\n\n\ndef use():\n    return Thing()\n"),
    ("pkg/__init__.py", "from . import newmod\n\n\ndef use():\n    return newmod.fn()\n"),
], ids=["from_package", "aliased", "aliased_class", "import_only", "from_module", "package_init"])
@pytest.mark.parametrize("elsewhere", [
    "pkg/newmod.py",  # the very path that is added here
    "libs/pkg/newmod.py",  # the same with a longer prefix
], ids=["same_path", "longer_path"])
def test_a_new_module_reemits_importers_bound_to_another_project(
        importer, source, elsewhere, falkordb_connection, tmp_path):
    """The placeholders an importer left may be gone: folded into the one matching definition in the
    shared graph. No reference here stays dangling, so only the folded edges lead to the importer."""
    root, other = tmp_path / "app", tmp_path / "other"
    _write(root, {"pkg/__init__.py": "", importer: source})
    _write(other, {elsewhere: _NEWMOD})
    g_inc = falkordb_connection.select_graph(f"equiv_shared_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_shared_full_{uuid4().hex}")
    try:
        other_src = LocalDirectorySource(other)
        for g in (g_inc, g_full):
            sync_at(GraphWriter(g), GitPythonProjectConfig(repo_uri="test://other", project_name="other"),
                    other_src, other_src.tree_sha(), None, engine="ast")
        _full(g_inc, root)
        refs = "MATCH (x)-[:CALLS|IMPORTS]->(t) WHERE x.id STARTS WITH 'python://equiv/' RETURN t.id"
        bound = [i for (i,) in g_inc.ro_query(refs).result_set]
        assert any(i.startswith("python://other/") for i in bound), bound
        _write(root, {"pkg/newmod.py": _NEWMOD})
        _incremental(g_inc, root, ChangeSet(added=["pkg/newmod.py"]))
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (importer bound to another project):\n" + "\n".join(problems)
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


def test_a_new_module_reemits_importers_left_on_a_forgotten_projects_placeholder(falkordb_connection, tmp_path):
    """Forgetting the project an importer was bound to demotes its edge to a placeholder with a name
    but no dotted path. Adding the module here must still find that importer."""
    root, other = tmp_path / "app", tmp_path / "other"
    _write(root, {"pkg/__init__.py": "", "user.py": "from pkg.newmod import Thing\n\n\nclass Sub(Thing):\n    pass\n"})
    _write(other, {"pkg/newmod.py": _NEWMOD})
    g_inc = falkordb_connection.select_graph(f"equiv_forgot_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_forgot_full_{uuid4().hex}")
    try:
        other_src = LocalDirectorySource(other)
        for g in (g_inc, g_full):
            sync_at(GraphWriter(g), GitPythonProjectConfig(repo_uri="test://other", project_name="other"),
                    other_src, other_src.tree_sha(), None, engine="ast")
            _full(g, root)
            execute_forget(falkordb_connection, plan_forget(falkordb_connection, g.name, "other"))
        _write(root, {"pkg/newmod.py": _NEWMOD})
        _incremental(g_inc, root, ChangeSet(added=["pkg/newmod.py"]))
        _full(g_full, root)

        nf, ef = dump(g_full)
        ni, ei = dump(g_inc)
        problems = _diff(nf, ni, "node") + _diff(ef, ei, "edge")
        assert not problems, "incremental != full (importer left on a demoted placeholder):\n" + "\n".join(problems)
        assert any("EXTENDS" in str(e) for e in ei), "Sub extends the added module's Thing"
    finally:
        for g in (g_inc, g_full):
            try:
                g.delete()
            except Exception:
                pass


def test_a_new_module_reads_only_its_own_projects_importers(falkordb_connection, tmp_path):
    """Other projects of a shared graph may import a module of the same name; `equiv2` also shares
    this project's id as a string prefix."""
    graph = falkordb_connection.select_graph(f"equiv_own_{uuid4().hex}")
    try:
        for name in (_PROJECT, "equiv2", "other"):
            root = tmp_path / name
            _write(root, {"pkg/__init__.py": "", "user.py": _uses("from pkg import newmod", "newmod"),
                          "dotted.py": _uses("import pkg.newmod as nm", "nm")})
            src = LocalDirectorySource(root)
            sync_at(GraphWriter(graph), GitPythonProjectConfig(repo_uri=f"test://{name}", project_name=name),
                    src, src.tree_sha(), None, engine="ast")
        found = PYTHON_SPEC.displaced_caller_files(
            GraphWriter(graph), f"python://{_PROJECT}", [parse_module(_NEWMOD.encode(), "pkg/newmod.py")], [])
        assert {i.split("/")[2] for i in found} == {_PROJECT}, found
        assert {i.split("/module/")[1].split(".")[0] for i in found} == {"user", "dotted"}, found
    finally:
        try:
            graph.delete()
        except Exception:
            pass


def test_incremental_ignores_a_project_whose_id_starts_with_this_one(falkordb_connection, tmp_path):
    """Two copies of a repo in one graph, one project id a prefix of the other: a changed file still
    binds to its own project's symbols, not to the same-named ones of the copy."""
    other = GitPythonProjectConfig(repo_uri="test://equiv", project_name=_PROJECT + "2")
    root, other_root = tmp_path / "app", tmp_path / "app2"
    _write(root, _BASELINE)
    _write(other_root, _BASELINE)
    g_inc = falkordb_connection.select_graph(f"equiv_prefix_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_prefix_full_{uuid4().hex}")
    try:
        _full(g_inc, root)
        src = LocalDirectorySource(other_root)
        sync_at(GraphWriter(g_inc), other, src, src.tree_sha(), None, engine="ast")
        _edit(root, "pkg/caller.py", "alpha(1) + beta(2)", "alpha(3) + beta(4)")
        _incremental(g_inc, root, ChangeSet(modified=["pkg/caller.py"]))
        _full(g_full, root)

        prefix = f"python://{_PROJECT}/"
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
