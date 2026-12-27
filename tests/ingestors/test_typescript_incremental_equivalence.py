"""Equivalence oracle for the TypeScript incremental resync (ADR 0002), mirroring the Python
one: for each scenario, an incremental resync must produce a graph node-for-node,
edge-for-edge identical to a full recompute of the same final state.

The baseline has cross-module references (imports + import-bound calls + inheritance) so
rename/signature/delete scenarios exercise the reverse-dep + IMPORTS closure. The
newly-satisfiable-import case passes here (unlike Python's original xfail) because TS has an
IMPORTS edge from the start.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest

from auryn.core.graph_client import GraphWriter
from auryn.core.local_source import LocalDirectorySource
from auryn.ingestors.typescript.git_sync import sync_at
from auryn.ingestors.typescript.incremental import ChangeSet, incremental_ts_sync
from sync._helpers import dump  # tests/ is on sys.path (rootdir conftest); shared with tests/sync

_PROJECT = "equiv_ts"
_UTIL = "src/util.ts"
_SERVICE = "src/service.ts"

_BASELINE: dict[str, str] = {
    "src/models.ts": "export class Base {}\n\n\nexport class User extends Base {\n  label(): number {\n    return 1;\n  }\n}\n",
    _UTIL: "export function helper(x: number): number {\n  return x + 1;\n}\n",
    _SERVICE: (
        "import { helper } from './util';\n"
        "import { User } from './models';\n\n\n"
        "export function make(): User {\n  return new User();\n}\n\n\n"
        "export function greet(v: number): number {\n  return helper(v);\n}\n"
    ),
    "src/main.ts": (
        "import { make, greet } from './service';\n"
        "import { helper } from './util';\n\n\n"
        "export function run(): number {\n  return greet(1) + helper(2);\n}\n"
    ),
    "src/standalone.ts": "export function solo(): number {\n  return 0;\n}\n",
}

_CARD = "src/Card.tsx"
_PAGE = "src/page.tsx"
_SPEC = "src/util.test.tsx"
_REACT: dict[str, str] = {
    _CARD: "export function Card() {\n  return <div />;\n}\n",
    "src/Panel.tsx": "export class Panel {\n  render() {\n    return null;\n  }\n}\n",
    _PAGE: (
        "import { Card } from './Card';\n"
        "import { Panel } from './Panel';\n\n\n"
        "export function Page() {\n  return <main><Card /><Panel /></main>;\n}\n"
    ),
    _SPEC: (
        "import { helper } from './util';\n"
        "import { greet } from './service';\n"
        "import { Page } from './page';\n\n\n"
        "describe('helper', () => {\n  it('works', () => {\n    helper(1);\n    render(<Page />);\n  });\n});\n"
    ),
}


_NS = "src/ns.ts"
# A namespace member named like a project-wide function (`helper`): it must stay out of the seed index, or an
# incremental resync of `main.ts` would see `helper` as ambiguous and drop the `run -> helper` edge a full
# ingest makes.
_NAMESPACED: dict[str, str] = {
    _NS: (
        "export namespace Ev {\n"
        "  export function helper(x: number): number {\n    return x;\n  }\n"
        "  export function use(): number {\n    return helper(1);\n  }\n"
        "  export class Box {\n    constructor() {}\n  }\n"
        "}\n"
    ),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def _full(graph, root: Path) -> None:
    src = LocalDirectorySource(root)
    sync_at(GraphWriter(graph), src, src.tree_sha(), project_name=_PROJECT, repo_uri="test://ts", ref=None)


def _incremental(graph, root: Path, changes: ChangeSet) -> None:
    src = LocalDirectorySource(root)
    incremental_ts_sync(GraphWriter(graph), src, src.tree_sha(), changes, project_name=_PROJECT, repo_uri="test://ts")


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
         lambda r: _edit(r, _UTIL, "return x + 1;", "return x + 111;"),
         ChangeSet(modified=[_UTIL])),
    Case("comment_eof",
         lambda r: (r / _UTIL).write_text((r / _UTIL).read_text() + "\n// trailing\n"),
         ChangeSet(modified=[_UTIL])),
    Case("comment_top",
         lambda r: (r / _UTIL).write_text("// top\n" + (r / _UTIL).read_text()),
         ChangeSet(modified=[_UTIL])),
    Case("edit_signature_called",
         lambda r: _edit(r, _UTIL, "export function helper(x: number): number {",
                         "export function helper(x: number, y: number): number {"),
         ChangeSet(modified=[_UTIL])),
    Case("rename_symbol_called",
         lambda r: _edit(r, _SERVICE, "export function greet(", "export function welcome("),
         ChangeSet(modified=[_SERVICE])),
    Case("delete_function_called",
         lambda r: _edit(r, _SERVICE, "\n\nexport function greet(v: number): number {\n  return helper(v);\n}\n", "\n"),
         ChangeSet(modified=[_SERVICE])),
    Case("add_function",
         lambda r: (r / _UTIL).write_text((r / _UTIL).read_text() + "\n\nexport function extra(z: number): number {\n  return z;\n}\n"),
         ChangeSet(modified=[_UTIL])),
    Case("caller_edit_only",
         lambda r: _edit(r, "src/main.ts", "return greet(1) + helper(2);", "return helper(2) + greet(1);"),
         ChangeSet(modified=["src/main.ts"])),
    Case("add_file",
         lambda r: _write(r, {"src/newmod.ts": "import { helper } from './util';\n\n\nexport function nm(): number {\n  return helper(9);\n}\n"}),
         ChangeSet(added=["src/newmod.ts"])),
    Case("delete_file",
         lambda r: (r / "src/standalone.ts").unlink(),
         ChangeSet(deleted=["src/standalone.ts"])),
    Case("rename_file",
         lambda r: (r / "src/standalone.ts").rename(r / "src/renamed.ts"),
         ChangeSet(renamed=[("src/standalone.ts", "src/renamed.ts")])),
    Case("add_newly_satisfied",  # lonely imports a name that only now exists -> IMPORTS closure
         lambda r: (r / _UTIL).write_text((r / _UTIL).read_text() + "\n\nexport function zeta(n: number): number {\n  return n;\n}\n"),
         ChangeSet(modified=[_UTIL]),
         extra_baseline={"src/lonely.ts": "import { zeta } from './util';\n\n\nexport function f(): number {\n  return zeta(1);\n}\n"}),
    # JSX component usage + module-scope callers: a renamed component must retire the page's edge, an
    # edited page must re-resolve a class component's `render` from the seed index (its file is not
    # re-emitted), and a module-scope caller must follow a callee whose id changed.
    Case("jsx_rename_component",
         lambda r: _edit(r, _CARD, "export function Card(", "export function Tile("),
         ChangeSet(modified=[_CARD]),
         extra_baseline=_REACT),
    Case("jsx_caller_edit_only",
         lambda r: _edit(r, _PAGE, "<Card /><Panel />", "<Panel /><Card />"),
         ChangeSet(modified=[_PAGE]),
         extra_baseline=_REACT),
    Case("module_scope_callee_signature",
         lambda r: _edit(r, _UTIL, "export function helper(x: number): number {",
                         "export function helper(x: number, y: number): number {"),
         ChangeSet(modified=[_UTIL]),
         extra_baseline=_REACT),
    Case("module_scope_caller_edit",
         lambda r: _edit(r, _SPEC, "helper(1);", "helper(1);\n    greet(2);"),
         ChangeSet(modified=[_SPEC]),
         extra_baseline=_REACT),
    Case("namespace_member_not_in_seed",
         lambda r: _edit(r, "src/main.ts", "return greet(1) + helper(2);", "return helper(2) + greet(1);"),
         ChangeSet(modified=["src/main.ts"]),
         extra_baseline=_NAMESPACED),
    Case("namespace_member_edit",
         lambda r: _edit(r, _NS, "    return helper(1);", "    return helper(1) + helper(2);"),
         ChangeSet(modified=[_NS]),
         extra_baseline=_NAMESPACED),
    # `import { Real as Base }`: heritage resolves by the EXPORTED name, so a body-only edit of the importer
    # must seed `Real` (not just the local `Base`) or the untouched provider's class is missing from the index
    # and the EXTENDS / IMPLEMENTS edges are deleted.
    Case("renamed_import_heritage_body_edit",
         lambda r: _edit(r, "src/w.ts", "return 1;", "return 2;"),
         ChangeSet(modified=["src/w.ts"]),
         extra_baseline={
             "src/a.ts": "export class Real {}\nexport interface IReal {}\n",
             "src/other.ts": "export class Real {}\nexport interface IReal {}\n",
             "src/w.ts": ("import { Real as Base, IReal as IBase } from './a';\n\n\n"
                          "export class W extends Base implements IBase {\n  m(): number {\n    return 1;\n  }\n}\n"
                          "export interface J extends IBase {}\n"),
         }),
    # `super.m()` / `this.m()` take the base method of the caller's kind (static / instance); a body-only edit of the
    # subclass must read each base method's `is_static` back from the graph. `n` is a static + instance pair
    # with the same parameters: one id, one node, so both paths must key it by the node's (last) kind.
    # `this.gm()` is a grandparent's method (unique-name fallback); `this.gs()` there is the wrong kind.
    Case("super_static_instance_body_edit",
         lambda r: _edit(r, "src/sub.ts", "return 1;", "return 2;"),
         ChangeSet(modified=["src/sub.ts"]),
         extra_baseline={
             "src/base.ts": ("export class G {\n  gm() {}\n  static gs() {}\n}\n"
                             "export class B extends G {\n  static m(x: number) {}\n  m() {}\n  static n() {}\n  n() {}\n}\n"),
             "src/sub.ts": ("import { B } from './base';\n\n\n"
                            "export class S extends B {\n  static s() {\n    super.m(1);\n    super.n();\n    this.m(1);\n  }\n"
                            "  i(): number {\n    super.m();\n    super.n();\n    this.m();\n    this.gm();\n    this.gs();\n    return 1;\n  }\n}\n"),
         }),
    # A has_error file whose only recovered content is module-scope calls (Vitest's partial-mock
    # idiom sets has_error on valid TS): _ts_is_broken must count module_calls, else incremental
    # keeps the last-good subgraph while a full ingest emits the file (PR #854 review).
    Case("module_only_has_error_file",
         lambda r: _edit(r, "src/mocked.test.ts", "helper(1);", "helper(1);\n    greet(2);"),
         ChangeSet(modified=["src/mocked.test.ts"]),
         extra_baseline={"src/mocked.test.ts": (
             "import { helper } from './util';\n"
             "import { greet } from './service';\n\n"
             "vi.mock('./util', async (importOriginal) => ({\n"
             "  ...(await importOriginal<typeof import('./util')>()),\n"
             "}));\n\n"
             "describe('x', () => {\n  it('y', () => {\n    helper(1);\n  });\n});\n"
         )}),
]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_incremental_matches_full_recompute(case: Case, falkordb_connection, tmp_path):
    root = tmp_path / case.id
    _write(root, {**_BASELINE, **case.extra_baseline})

    g_inc = falkordb_connection.select_graph(f"equiv_ts_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_ts_full_{uuid4().hex}")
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


def test_incremental_ignores_a_project_whose_id_starts_with_this_one(falkordb_connection, tmp_path):
    """Two copies of a repo in one graph, one project id a prefix of the other: a changed file still
    binds to its own project's symbols, not to the same-named ones of the copy."""
    root, other_root = tmp_path / "app", tmp_path / "app2"
    _write(root, _BASELINE)
    _write(other_root, _BASELINE)
    g_inc = falkordb_connection.select_graph(f"equiv_ts_prefix_inc_{uuid4().hex}")
    g_full = falkordb_connection.select_graph(f"equiv_ts_prefix_full_{uuid4().hex}")
    try:
        _full(g_inc, root)
        src = LocalDirectorySource(other_root)
        sync_at(GraphWriter(g_inc), src, src.tree_sha(), project_name=_PROJECT + "2", repo_uri="test://ts", ref=None)
        _edit(root, "src/main.ts", "greet(1) + helper(2)", "greet(3) + helper(4)")
        _incremental(g_inc, root, ChangeSet(modified=["src/main.ts"]))
        _full(g_full, root)

        prefix = f"ts://{_PROJECT}/"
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
