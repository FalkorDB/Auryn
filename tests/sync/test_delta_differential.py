"""Differential delta-sync oracle: `apply_delta(full(A), diff A→B) == full(B)`.

The freshness claim ("the graph tracks HEAD") is only worth as much as the incremental
resync is *correct*: a delta bug doesn't throw, it leaves a silently-wrong graph (a stale
node, an orphaned edge, a caller pointed at a symbol that moved) and the agent then answers
confidently wrong. That is the failure mode this file exists to catch.

Rather than enumerate hand-picked before/after states (test_git_commit / test_git_checkout do
that), this drives ONE persistent graph through a *sequence* of commits — forward advances,
backward jumps, long leaps, and repeats — and at every hop asserts the incrementally-synced
graph is node-for-node / edge-for-edge identical to a graph that ingested that commit from
scratch. Because the target state is always recomputed in full and diffed against live state,
the invariant holds in every direction; residue left behind on a *backward* switch is exactly
what a linear "advance only" test misses.

THE DELTA-SYNC GATE. This file (single-repo) + test_delta_cross_repo.py (multi/cross-repo) are the
contract every language that gains delta-sync support MUST pass. A language plugs in a corpus and
inherits the whole battery: the forward walk, the adversarial backward/leap/repeat walk, and the
incremental-path-taken guard — each asserting `incremental == full` node-for-node / edge-for-edge.
`test_delta_languages_are_gated` fails if a language ships an `incremental` engine module but no
corpus here, so support can't be added without coverage.

Every language's corpus MUST exercise the CANONICAL CHANGE-TYPE MATRIX (see `_REQUIRED_CHANGE_TYPES`);
`test_corpus_covers_all_change_types` enforces it. The universal types (all languages):
  add_symbol, remove_symbol, retarget_call (A→B ⇒ A→C), add_file (+ a cross-file ref into it),
  delete_file, rename_file (symbol moves), call_becomes_unresolved (callee removed → placeholder),
  call_newly_resolves (callee added), aggregate_type (a class/struct/record + a member/reference),
  noop (docs-only → empty delta). The adversarial walk adds backward jumps, long leaps and repeats.
Authored-shared languages additionally exercise, in their corpus and cross-repo, the header/impl
(decl/def) split, the multi-definition collision (two `main`), and definition-removed-declaration-
remains; cross-repo bidirectional export/import + demote/upgrade lives in test_delta_cross_repo.py.

Currently gated: python, typescript, bash, c, go (and every language in `_CORPORA`).

NOT covered here (by design): commits with *broken* files. Last-known-good keeps the prior
symbols on a parse failure, so delta != full at a broken commit — that invariant lives in
test_broken_code.py. Every commit below is syntactically valid in its language.
"""

from __future__ import annotations

import pytest

from ._helpers import GitRepo, lang_report, walk_and_assert


# ── corpora ──────────────────────────────────────────────────────────────────────────
def _build_python(repo: GitRepo) -> list[str]:
    """12 valid commits exercising cross-file calls, retarget, add/delete file, rename, class, and
    functions handed on as values."""
    shas = []

    repo.write({
        "pkg/__init__.py": "",
        "pkg/util.py": "def helper(x):\n    return x + 1\n",
        "pkg/service.py": "from pkg.util import helper\n\n\ndef greet(v):\n    return helper(v)\n",
        "main.py": "from pkg.service import greet\n\n\ndef run():\n    return greet(1)\n",
    })
    shas.append(repo.commit("c1 base: greet->helper, run->greet (cross-file)"))

    # add a second symbol, retarget greet's call helper -> helper2
    repo.write({
        "pkg/util.py": "def helper(x):\n    return x + 1\n\n\ndef helper2(y):\n    return y * 2\n",
        "pkg/service.py": "from pkg.util import helper2\n\n\ndef greet(v):\n    return helper2(v)\n",
    })
    shas.append(repo.commit("c2 add helper2; greet retargets helper->helper2"))

    # add a new file + a new cross-file call into it
    repo.write({
        "pkg/extra.py": "def extra():\n    return 7\n",
        "pkg/service.py": "from pkg.util import helper2\nfrom pkg.extra import extra\n\n\n"
        "def greet(v):\n    return helper2(v) + extra()\n",
    })
    shas.append(repo.commit("c3 add extra.py; greet also calls extra"))

    # delete that file + remove its usage
    repo.rm("pkg/extra.py")
    repo.write({
        "pkg/service.py": "from pkg.util import helper2\n\n\ndef greet(v):\n    return helper2(v)\n",
    })
    shas.append(repo.commit("c4 delete extra.py; greet stops calling extra"))

    # rename util.py -> core.py (every symbol id under it moves) + fix the import
    repo.mv("pkg/util.py", "pkg/core.py")
    repo.write({
        "pkg/service.py": "from pkg.core import helper2\n\n\ndef greet(v):\n    return helper2(v)\n",
    })
    shas.append(repo.commit("c5 rename util.py->core.py; update import"))

    # add a class + method with its own call
    repo.write({
        "pkg/core.py": "def helper(x):\n    return x + 1\n\n\ndef helper2(y):\n    return y * 2\n\n\n"
        "class Widget:\n    def render(self):\n        return helper2(3)\n",
    })
    shas.append(repo.commit("c6 add Widget.render()->helper2"))

    # functions handed on as values before their modules exist (no edge, no placeholder), then defined:
    # the untouched pool.py now binds to them, as a full resolve does
    repo.write({"pool.py": "from pkg import jobs as j\nfrom pkg.cron import tick\n\nTABLE = [tick]\n\n\n"
                           "def start(run):\n    return run(j.work)\n"})
    shas.append(repo.commit("c7 pool hands on pkg.jobs.work and pkg.cron.tick, defined nowhere yet"))
    repo.write({"pkg/jobs.py": "def other():\n    return 0\n", "pkg/cron.py": "def tick():\n    return 0\n"})
    shas.append(repo.commit("c8 cron.tick defined (TABLE binds); jobs exists without work"))
    repo.write({"pkg/jobs.py": "def other():\n    return 0\n\n\ndef work():\n    return 1\n"})
    shas.append(repo.commit("c9 jobs gains work: start's reference binds"))
    # a direct call joins the reference on the same edge, and a parameter shadows the other name
    repo.write({"pool.py": "from pkg import jobs as j\nfrom pkg.cron import tick\n\n\n"
                           "def start(run):\n    return run(j.work) or j.work()\n\n\ndef beat(run, tick):\n    run(tick)\n"})
    shas.append(repo.commit("c10 start also calls work; tick shadowed by a parameter"))
    repo.rm("pkg/jobs.py")
    shas.append(repo.commit("c11 delete jobs.py: only the call keeps a placeholder"))

    # docs-only: no code change at all -> python delta must be empty
    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c12 docs-only (no python change)"))

    return shas


def _build_bash(repo: GitRepo) -> list[str]:
    """6 valid commits: function add/remove, call retarget, source add/drop, file rename."""
    shas = []

    repo.write({
        "lib.sh": "helper() {\n    echo hi\n}\n",
        "app.sh": "source ./lib.sh\n\nfoo() {\n    bar\n}\n\nbar() {\n    echo b\n}\n",
    })
    shas.append(repo.commit("c1 foo->bar; app sources lib"))

    repo.write({"app.sh": "foo() {\n    baz\n}\n\nbaz() {\n    echo z\n}\n"})
    shas.append(repo.commit("c2 remove bar, add baz; foo->baz; drop source"))

    repo.write({
        "util.sh": "util() {\n    echo u\n}\n",
        "app.sh": "source ./util.sh\n\nfoo() {\n    baz\n    util\n}\n\nbaz() {\n    echo z\n}\n",
    })
    shas.append(repo.commit("c3 add util.sh; foo also calls util; source util"))

    repo.rm("util.sh")
    repo.write({"app.sh": "foo() {\n    baz\n}\n\nbaz() {\n    echo z\n}\n"})
    shas.append(repo.commit("c4 delete util.sh; foo stops calling util"))

    repo.mv("app.sh", "main.sh")
    shas.append(repo.commit("c5 rename app.sh->main.sh"))

    repo.write({"main.sh": "foo() {\n    baz\n    qux\n}\n\nbaz() {\n    echo z\n}\n\nqux() {\n    echo q\n}\n"})
    shas.append(repo.commit("c6 add qux; foo calls qux"))

    repo.write({"README.md": "# demo\n"})  # docs-only: no bash change -> empty delta (noop coverage)
    shas.append(repo.commit("c7 docs-only (no bash change)"))

    return shas


def _build_tcl(repo: GitRepo) -> list[str]:
    """9 valid commits: proc add/remove, call retarget, source add/drop, a test file's top-level
    calls, a namespaced proc, file rename, a second definition of a called name, a sourced file
    appearing."""
    shas = []

    repo.write({
        "lib.tcl": "proc helper {} {\n    puts hi\n}\n",
        "app.tcl": "source lib.tcl\n\nproc foo {} {\n    bar\n}\n\nproc bar {} {\n    puts b\n}\n",
        "t.tcl": "source app.tcl\n\ntest {x} {\n    foo\n}\n",
    })
    shas.append(repo.commit("c1 foo->bar; app sources lib; t.tcl's test calls foo"))

    repo.write({"app.tcl": "proc foo {} {\n    baz\n}\n\nproc baz {} {\n    puts z\n}\n"})
    shas.append(repo.commit("c2 remove bar, add baz; foo->baz; drop source"))

    repo.write({
        "util.tcl": "namespace eval u {\n    proc util {} {\n        puts u\n    }\n}\n",
        "app.tcl": "source util.tcl\n\nproc foo {} {\n    baz\n    u::util\n}\n\nproc baz {} {\n    puts z\n}\n",
    })
    shas.append(repo.commit("c3 add util.tcl (namespaced); foo also calls u::util; source util"))

    repo.rm("util.tcl")
    repo.write({"app.tcl": "proc foo {} {\n    baz\n}\n\nproc baz {} {\n    puts z\n}\n"})
    shas.append(repo.commit("c4 delete util.tcl; foo stops calling util"))

    repo.mv("app.tcl", "main.tcl")
    shas.append(repo.commit("c5 rename app.tcl->main.tcl"))

    repo.write({"t.tcl": "test {x} {\n    baz\n    helper\n}\n"})
    shas.append(repo.commit("c6 the test file now calls baz and helper"))

    repo.write({"dup.tcl": "proc helper {} {\n    puts dup\n}\n"})
    shas.append(repo.commit("c6b a second helper: t.tcl (untouched) now reaches both"))

    repo.write({"t.tcl": "source missing.tcl\n\ntest {x} {\n    baz\n    helper\n}\n"})
    shas.append(repo.commit("c6c t.tcl sources a file that doesn't exist yet"))

    repo.write({"missing.tcl": "set v 1\n"})
    shas.append(repo.commit("c6d the sourced file appears (no procs): t.tcl's IMPORTS binds"))

    repo.write({"README.md": "# demo\n"})  # docs-only: no tcl change -> empty delta (noop coverage)
    shas.append(repo.commit("c7 docs-only (no tcl change)"))

    return shas


def _build_typescript(repo: GitRepo) -> list[str]:
    """7 valid commits mirroring the python corpus: cross-file import+call, call retarget, add/delete
    file, rename file (path-keyed ids move), a class + method, and a docs-only no-op. c3 also adds an
    HTTP call (CALLS_API -> a route-keyed `extern://http/` endpoint, ADR 0006) that c4 removes."""
    shas = []

    repo.write({
        "util.ts": "export function helper(x: number): number {\n  return x + 1;\n}\n",
        "service.ts": 'import { helper } from "./util";\n\nexport function greet(v: number): number {\n  return helper(v);\n}\n',
        "main.ts": 'import { greet } from "./service";\n\nexport function run(): number {\n  return greet(1);\n}\n',
    })
    shas.append(repo.commit("c1 base: run->greet->helper (cross-file import+call)"))

    repo.write({
        "util.ts": "export function helper(x: number): number {\n  return x + 1;\n}\n\n"
        "export function helper2(y: number): number {\n  return y * 2;\n}\n",
        "service.ts": 'import { helper2 } from "./util";\n\nexport function greet(v: number): number {\n  return helper2(v);\n}\n',
    })
    shas.append(repo.commit("c2 add helper2; greet retargets helper->helper2"))

    repo.write({
        "extra.ts": "export function extra(): number {\n  return 7;\n}\n",
        "service.ts": 'import { helper2 } from "./util";\nimport { extra } from "./extra";\n\n'
        'export function greet(v: number): number {\n  fetch("/api/extra");\n  return helper2(v) + extra();\n}\n',
    })
    shas.append(repo.commit("c3 add extra.ts; greet also calls extra and fetches /api/extra"))

    repo.rm("extra.ts")
    repo.write({"service.ts": 'import { helper2 } from "./util";\n\nexport function greet(v: number): number {\n  return helper2(v);\n}\n'})
    shas.append(repo.commit("c4 delete extra.ts; greet stops calling extra and fetching /api/extra"))

    repo.mv("util.ts", "core.ts")
    repo.write({"service.ts": 'import { helper2 } from "./core";\n\nexport function greet(v: number): number {\n  return helper2(v);\n}\n'})
    shas.append(repo.commit("c5 rename util.ts->core.ts; update import"))

    repo.write({
        "core.ts": "export function helper(x: number): number {\n  return x + 1;\n}\n\n"
        "export function helper2(y: number): number {\n  return y * 2;\n}\n\n"
        "export class Widget {\n  render(): number {\n    return helper2(3);\n  }\n}\n",
    })
    shas.append(repo.commit("c6 add Widget.render()->helper2"))

    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c7 docs-only (no ts change)"))

    return shas


def _build_c(repo: GitRepo) -> list[str]:
    """7 valid commits exercising C's program-global (authored-shared) model: a function
    declared in a .h and defined in a .c (one node, DECLARES+DEFINES from two files), cross-file
    calls, call retarget, add/delete file, header/impl split, file rename (DEFINES moves — prop
    reduction), and a struct + REFERENCES."""
    shas = []

    repo.write({
        "util.h": "int helper(int x);\n",
        "util.c": '#include "util.h"\nint helper(int x) { return x + 1; }\n',
        "service.c": '#include "util.h"\nint greet(int v) { return helper(v); }\n',
        "main.c": "int greet(int v);\nint run(void) { return greet(1); }\n",
    })
    shas.append(repo.commit("c1 base: run->greet->helper (cross-file, .h/.c split)"))

    # add helper2 (declared in .h, defined in .c); greet retargets helper -> helper2
    repo.write({
        "util.h": "int helper(int x);\nint helper2(int y);\n",
        "util.c": '#include "util.h"\nint helper(int x) { return x + 1; }\n'
        "int helper2(int y) { return y * 2; }\n",
        "service.c": '#include "util.h"\nint greet(int v) { return helper2(v); }\n',
    })
    shas.append(repo.commit("c2 add helper2; greet retargets helper->helper2"))

    # add a new file + a new cross-file call into it
    repo.write({
        "extra.h": "int extra(void);\n",
        "extra.c": '#include "extra.h"\nint extra(void) { return 7; }\n',
        "service.c": '#include "util.h"\n#include "extra.h"\n'
        "int greet(int v) { return helper2(v) + extra(); }\n",
    })
    shas.append(repo.commit("c3 add extra.[ch]; greet also calls extra"))

    # delete that file pair + remove its usage
    repo.rm("extra.c", "extra.h")
    repo.write({"service.c": '#include "util.h"\nint greet(int v) { return helper2(v); }\n'})
    shas.append(repo.commit("c4 delete extra.[ch]; greet stops calling extra"))

    # rename util.c -> core.c: the DEFINES edges for helper/helper2 move to a new file (the
    # program-global Function nodes and their ids are unchanged; file_path prop re-reduces).
    repo.mv("util.c", "core.c")
    shas.append(repo.commit("c5 rename util.c->core.c (DEFINES moves file)"))

    # add a struct + a function that REFERENCES it
    repo.write({
        "types.h": "struct Point { int x; int y; };\n",
        "geom.c": '#include "types.h"\nint area(struct Point p) { return p.x * p.y; }\n',
    })
    shas.append(repo.commit("c6 add struct Point + area(struct Point)"))

    # call-site `lines` (#950): service.c grows a leading comment (greet's call line shifts, util/types
    # untouched), and TWO .c files define the same extern `dup` (no single body -> its CALLS carry no lines).
    repo.write({
        "service.c": '#include "util.h"\n/* shifted */\n\n'
        "int greet(int v) {\n  return\n    helper2(v);\n}\n",
        "dup_a.c": "int helper2(int y);\nint dup(void) { return helper2(1); }\n",
        "dup_b.c": "int helper2(int y);\nint dup(void) {\n  return helper2(2);\n}\n",
    })
    shas.append(repo.commit("c7 service.c call line shifts; dup defined in two .c files (no lines)"))

    # a SECOND definer of `greet` (whose greet->helper2 edge already carries lines) arrives in a LATER commit
    # than the first: the edge must lose its lines (explicit None -- `SET r +=` never removes an absent key).
    repo.write({"greet_dup.c": "int greet(int v) { return v; }\n"})
    shas.append(repo.commit("c8 second file defines greet (an already-lined caller) -> its edges lose lines"))

    # a callback handed on before any project function has its name (no edge), then defined in a
    # file of its own: the untouched caller now binds to it (`_value_refs`), as a full resolve does
    repo.write({"pool.c": "int start(void) { return spawn(worker_main); }\n"})
    shas.append(repo.commit("c9 start hands on worker_main, defined nowhere yet"))
    repo.write({"worker.c": "int worker_main(void) { return 0; }\n"})
    shas.append(repo.commit("c10 worker_main defined: start's reference binds"))
    # the reference becomes a parameter of that name: the edge goes
    repo.write({"pool.c": "int start(int worker_main) { return spawn(worker_main); }\n"})
    shas.append(repo.commit("c11 worker_main shadowed by a parameter"))

    # a callback named before anything declares it, then only a prototype arrives (a header):
    # a full resolve binds to the prototype, so must the delta
    repo.write({"loop.c": "int tick(void) { return every(on_tick); }\n"})
    shas.append(repo.commit("c12 tick hands on on_tick, declared nowhere"))
    repo.write({"tick.h": "int on_tick(void);\n"})
    shas.append(repo.commit("c13 a header declares on_tick: tick's reference binds"))

    # docs-only: no C change at all -> C delta must be empty
    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c14 docs-only (no C change)"))

    return shas


def _build_go(repo: GitRepo) -> list[str]:
    """13 valid commits exercising Go's authored-shared model with the go.mod/DIR package tier:
    import-path-keyed resolution, a go.mod Module over DIR-keyed Packages, cross-package call
    retarget, add/delete/rename file, a method on a struct, cross-package DEPENDS_ON, TWO
    `package main` files that collide on one `func main` id (order-independent winner + co-definer
    closure), the package LIFECYCLE (a single-file package created then fully removed -> Package GC'd
    via File-[:DEFINES]->Package), and the go.mod tier LIFECYCLE (a require added, a nested module
    added then removed -> Module tier + the full-recompute fallback on a module-path change)."""
    shas = []

    repo.write({
        "go.mod": "module x\n\ngo 1.22\n",
        "util/util.go": "package util\n\nfunc Helper(x int) int {\n\treturn x + 1\n}\n",
        "app.go": 'package main\n\nimport "x/util"\n\nfunc run() int {\n\treturn util.Helper(1)\n}\n\nfunc main() {\n\trun()\n}\n',
        "tool.go": 'package main\n\nimport "x/util"\n\nfunc toolRun() int {\n\treturn util.Helper(2)\n}\n\nfunc main() {\n\ttoolRun()\n}\n',
    })
    shas.append(repo.commit("c1 base: go.mod module x; two package-main files (main collision) call util.Helper"))

    repo.write({
        "util/util.go": "package util\n\nfunc Helper(x int) int {\n\treturn x + 1\n}\n\nfunc Helper2(y int) int {\n\treturn y * 2\n}\n",
        "app.go": 'package main\n\nimport "x/util"\n\nfunc run() int {\n\treturn util.Helper2(1)\n}\n\nfunc main() {\n\trun()\n}\n',
    })
    shas.append(repo.commit("c2 add util.Helper2; app.run retargets Helper->Helper2"))

    repo.write({
        "util/extra.go": "package util\n\nfunc Extra() int {\n\treturn 7\n}\n",
        "app.go": 'package main\n\nimport "x/util"\n\nfunc run() int {\n\treturn util.Helper2(1) + util.Extra()\n}\n\nfunc main() {\n\trun()\n}\n',
    })
    shas.append(repo.commit("c3 add util/extra.go; run also calls util.Extra"))

    repo.rm("util/extra.go")
    repo.write({"app.go": 'package main\n\nimport "x/util"\n\nfunc run() int {\n\treturn util.Helper2(1)\n}\n\nfunc main() {\n\trun()\n}\n'})
    shas.append(repo.commit("c4 delete util/extra.go; run stops calling Extra"))

    repo.mv("util/util.go", "util/core.go")  # Helper/Helper2 ids unchanged (package-keyed); DEFINES moves file
    shas.append(repo.commit("c5 rename util/util.go->util/core.go"))

    repo.write({
        "util/store.go": "package util\n\ntype Store struct {\n\tn int\n}\n\nfunc (s *Store) Inc() int {\n\ts.n = s.n + 1\n\treturn s.n\n}\n",
        "app.go": 'package main\n\nimport "x/util"\n\nfunc run() int {\n\treturn util.Helper2(1)\n}\n\nfunc use(s *util.Store) int {\n\treturn util.Helper2(2)\n}\n\nfunc main() {\n\trun()\n}\n',
    })
    shas.append(repo.commit("c6 add util.Store + method Inc; app.use DEPENDS_ON *util.Store"))

    # package LIFECYCLE: a new single-file package created then fully removed -> its Package node must
    # be reclaimed (the gap a package-scoped aggregation node exposed before File-DEFINES-Package).
    repo.write({"svc/svc.go": "package svc\n\nfunc Do() int {\n\treturn 1\n}\n"})
    shas.append(repo.commit("c7 add package svc (svc/svc.go)"))

    repo.rm("svc/svc.go")  # last (only) file of package svc -> Package svc must be GC'd
    shas.append(repo.commit("c8 delete svc/svc.go (Package svc fully removed)"))

    # go.mod tier LIFECYCLE: a require is added (an external dep -> recorded on the Module); then a
    # SECOND (nested) module is added and removed. Adding/removing a go.mod shifts untouched
    # packages' import paths, so git_sync forces a FULL recompute on those hops -- the oracle checks
    # full == that full, and that the Module tier (go version, external_requires) is reconciled on
    # both the incremental (require-only change) and full-fallback (module add/remove) paths.
    repo.write({
        "go.mod": "module x\n\ngo 1.22\n\nrequire github.com/pkg/errors v0.9.1\n",
        "util/wrap.go": 'package util\n\nimport "github.com/pkg/errors"\n\n'
                        'func Wrap() error {\n\treturn errors.Wrap(nil, "x")\n}\n',
    })
    shas.append(repo.commit("c9 root go.mod requires github.com/pkg/errors; util.Wrap uses it"))

    repo.write({
        "sub/go.mod": "module x/sub\n\ngo 1.22\n",
        "sub/sub.go": "package sub\n\nfunc Sub() int {\n\treturn 2\n}\n",
    })
    shas.append(repo.commit("c10 add nested module x/sub (second go.mod -> full-recompute fallback)"))

    # Remove the module's last .go file but KEEP its go.mod: the manifest-backed Module must SURVIVE
    # (a full ingest still emits it from the go.mod set), while its now-empty Package is GC'd. The
    # go.mod set is unchanged, so NO full fallback -- this exercises the incremental refcount GC of a
    # Package + the Module re-MERGE directly.
    repo.rm("sub/sub.go")
    shas.append(repo.commit("c11 remove sub/sub.go, keep sub/go.mod (Module survives, Package GC'd)"))

    repo.rm("sub/go.mod")
    shas.append(repo.commit("c12 remove sub/go.mod (module fully gone -> full-recompute fallback)"))

    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c13 docs-only (no Go change)"))

    # TYPE MOVES OFF A SURVIVING FILE: a type's DEFINED_IN (type->File) is source-owned by the type, so
    # when the type moves to another file while its OLD file SURVIVES (keeps other defs), the stale
    # DEFINED_IN into the old file must be diffed away. The old file isn't deleted, so the removed-file
    # cleanup can't reach it -- only reading DEFINED_IN back with the type does (regression: spf13/viper
    # moved error types into a new errors.go, leaving 4 stale DEFINED_IN->viper.go edges).
    repo.write({
        "mv/a.go": "package mv\n\ntype Moved struct {\n\tn int\n}\n\nfunc Filler() int {\n\treturn 0\n}\n",
        "mv/b.go": "package mv\n\nfunc Other() int {\n\treturn 1\n}\n",
    })
    shas.append(repo.commit("c14 add package mv: type Moved in a.go, Other in b.go"))

    repo.write({
        "mv/a.go": "package mv\n\nfunc Filler() int {\n\treturn 0\n}\n",  # a.go SURVIVES (keeps Filler)
        "mv/b.go": "package mv\n\ntype Moved struct {\n\tn int\n}\n\nfunc Other() int {\n\treturn 1\n}\n",  # Moved now here
    })
    shas.append(repo.commit("c15 move type Moved a.go->b.go (a.go kept); DEFINED_IN must retarget, no stale edge"))

    # call-site `lines` (#950) on a METHOD a later file also defines (build-tagged twins): `func (c *Conn) Fd()`
    # lives in fd_linux.go (its CALLS carry lines), then fd_windows.go -- a NEW file, Conn's own file untouched --
    # defines the same method id. Full gives the conflated caller `lines: None`; incremental must pull the
    # untouched fd_linux.go (an existing definer of a METHOD id the new file defines) to clear its lines too.
    repo.write({
        "tw/conn.go": "package tw\n\ntype Conn struct {\n\tn int\n}\n\nfunc sys() int {\n\treturn 1\n}\n",
        "tw/fd_linux.go": "//go:build linux\n\npackage tw\n\nfunc (c *Conn) Fd() int {\n\treturn sys()\n}\n",
    })
    shas.append(repo.commit("c16 add package tw: Conn + method Fd (fd_linux.go) calling sys (lined)"))

    repo.write({"tw/fd_windows.go": "//go:build windows\n\npackage tw\n\nfunc (c *Conn) Fd() int {\n\n\treturn sys()\n}\n"})
    shas.append(repo.commit("c17 build-tag twin fd_windows.go defines Conn.Fd again -> its CALLS lose lines"))

    # PACKAGE-VAR-TYPED CALLS: `mu.Lock()` on `var mu *sync.Mutex` is placeholdered from the var's own
    # file only. Retyping the var touches lock.go alone, so send.go (which imports sync too) is not
    # re-emitted -- the full recompute must agree that its `mu.Lock()` stays unresolved.
    repo.write({
        "bus/lock.go": 'package bus\n\nimport "sync"\n\nvar mu *sync.Mutex\n\nfunc Acquire() {\n\tmu.Lock()\n}\n',
        "bus/send.go": 'package bus\n\nimport "sync"\n\nfunc Send(wg *sync.WaitGroup) {\n\tmu.Lock()\n\twg.Done()\n}\n',
    })
    shas.append(repo.commit("c18 add package bus: var mu *sync.Mutex in lock.go, used by lock.go and send.go"))

    repo.write({
        "bus/lock.go": 'package bus\n\nimport "sync"\n\nvar mu *sync.RWMutex\n\nfunc Acquire() {\n\tmu.Lock()\n}\n',
    })
    shas.append(repo.commit("c19 retype var mu in lock.go only (send.go untouched)"))

    return shas


def _build_java(repo: GitRepo) -> list[str]:
    """9 valid commits, class-per-file (Java's file==public-class rule): cross-file static call,
    call retarget, add/delete file, a file+class rename (type id changes -> callers retarget), an
    IMPLEMENTS relationship, and -- the package LIFECYCLE -- a class in a deeper package `app.sub`
    created then removed, so Package `app.sub` must be GC'd while `app` survives (its other files
    remain): the prefix-chain aggregation nodes are provenance-owned (File-[:DEFINES]->Package, ADR
    0005), one edge per declaring file to every prefix."""
    shas = []

    repo.write({
        "Util.java": "package app;\n\npublic class Util {\n    public static int helper(int x) {\n        return x + 1;\n    }\n}\n",
        "Service.java": "package app;\n\npublic class Service {\n    public int greet(int v) {\n        return Util.helper(v);\n    }\n}\n",
        "Main.java": "package app;\n\npublic class Main {\n    public int run() {\n        return new Service().greet(1);\n    }\n}\n",
    })
    shas.append(repo.commit("c1 base: run->greet->Util.helper (cross-file static call)"))

    repo.write({
        "Util.java": "package app;\n\npublic class Util {\n    public static int helper(int x) {\n        return x + 1;\n    }\n\n"
        "    public static int helper2(int y) {\n        return y * 2;\n    }\n}\n",
        "Service.java": "package app;\n\npublic class Service {\n    public int greet(int v) {\n        return Util.helper2(v);\n    }\n}\n",
    })
    shas.append(repo.commit("c2 add Util.helper2; greet retargets helper->helper2"))

    repo.write({
        "Extra.java": "package app;\n\npublic class Extra {\n    public static int extra() {\n        return 7;\n    }\n}\n",
        "Service.java": "package app;\n\npublic class Service {\n    public int greet(int v) {\n        return Util.helper2(v) + Extra.extra();\n    }\n}\n",
    })
    shas.append(repo.commit("c3 add Extra.java; greet also calls Extra.extra"))

    repo.rm("Extra.java")
    repo.write({"Service.java": "package app;\n\npublic class Service {\n    public int greet(int v) {\n        return Util.helper2(v);\n    }\n}\n"})
    shas.append(repo.commit("c4 delete Extra.java; greet stops calling Extra"))

    # rename the file AND the public class (Java couples them): Util -> Core. The type id changes,
    # so this is a type remove + add + caller retarget.
    repo.mv("Util.java", "Core.java")
    repo.write({
        "Core.java": "package app;\n\npublic class Core {\n    public static int helper(int x) {\n        return x + 1;\n    }\n\n"
        "    public static int helper2(int y) {\n        return y * 2;\n    }\n}\n",
        "Service.java": "package app;\n\npublic class Service {\n    public int greet(int v) {\n        return Core.helper2(v);\n    }\n}\n",
    })
    shas.append(repo.commit("c5 rename Util->Core (class+file); greet retargets to Core.helper2"))

    repo.write({
        "Shape.java": "package app;\n\npublic interface Shape {\n    int area();\n}\n",
        "Circle.java": "package app;\n\npublic class Circle implements Shape {\n    public int area() {\n        return 3;\n    }\n}\n",
    })
    shas.append(repo.commit("c6 add interface Shape + Circle implements Shape (IMPLEMENTS)"))

    # package LIFECYCLE: a class in a DEEPER package, then removed -> Package app.sub must be GC'd
    # while app survives (Service/Main/etc. keep it) -- prefix-chain provenance (File-DEFINES-Package).
    repo.write({"Deep.java": "package app.sub;\n\npublic class Deep {\n    public int d() {\n        return 9;\n    }\n}\n"})
    shas.append(repo.commit("c7 add class Deep in package app.sub"))

    repo.rm("Deep.java")  # only file in app.sub -> Package app.sub reclaimed; app kept
    shas.append(repo.commit("c8 delete Deep.java (Package app.sub removed, app kept)"))

    # module LIFECYCLE: a Maven/Gradle SUBPROJECT (its own src/main/java layout) declaring package
    # `app` with a class `Store` -> a distinct, module-scoped Package/Module tier that must not collide
    # with the ROOT files' `app` (which are Project-scoped: the root has no Module node). Added then
    # removed, so Module `libs/data` and its module-scoped Package `app` are GC'd while the root `app`
    # (Service/Main/etc.) survives.
    repo.write({"libs/data/src/main/java/app/Store.java":
                "package app;\n\npublic class Store {\n    public int size() {\n        return 0;\n    }\n}\n"})
    shas.append(repo.commit("c9 add subproject libs/data (src/main/java, package app) -> module scope root"))

    repo.rm("libs/data/src/main/java/app/Store.java")  # last file of libs/data -> Module + its app GC'd
    shas.append(repo.commit("c10 delete libs/data's Store (Module libs/data + its Package app removed)"))

    # SIBLING-MODULE GC (the dot-prefix hazard): two subprojects whose module names are dot-prefixed
    # siblings -- `api` and `api.v2`, both package `lib`. Removing `api`'s last file must reclaim ONLY
    # Module `api` (+ its `lib`), leaving `api.v2` fully intact. A range/subtree delete keyed on
    # `api` + `.` would wrongly sweep `api.v2`'s whole subtree; the reclaim must point-delete by id.
    repo.write({
        "api/src/main/java/lib/A.java": "package lib;\n\npublic class A {\n    public int a() {\n        return 1;\n    }\n}\n",
        "api.v2/src/main/java/lib/B.java": "package lib;\n\npublic class B {\n    public int b() {\n        return 2;\n    }\n}\n",
    })
    shas.append(repo.commit("c11 add sibling modules api + api.v2 (both package lib)"))

    repo.rm("api/src/main/java/lib/A.java")  # last file of module api -> reclaim api ONLY; api.v2 lives
    shas.append(repo.commit("c12 delete api's A.java (Module api GC'd; sibling api.v2 survives)"))

    # CROSS-MODULE DISPLACEMENT: two subprojects share package `svc`. modB's Client EXTENDS `Helper`,
    # which (no local Helper yet) binds cross-module to modA's svc.Helper. Then modB adds its OWN
    # svc.Helper, which a full resolve prefers (same module) -- so Client must RETARGET to modB's. The
    # incremental closure wouldn't revisit Client on its own (it's no one's reverse-dep); the
    # displacement hook pulls it. This is the whole full==incremental point of ADR 0005.
    repo.write({
        "modA/src/main/java/svc/Helper.java": "package svc;\n\npublic class Helper {\n    public int work() {\n        return 1;\n    }\n}\n",
        "modB/src/main/java/svc/Client.java": "package svc;\n\npublic class Client extends Helper {\n}\n",
    })
    shas.append(repo.commit("c13 add modA.svc.Helper + modB.svc.Client extends Helper (binds cross-module)"))

    repo.write({"modB/src/main/java/svc/Helper.java":
                "package svc;\n\npublic class Helper {\n    public int work() {\n        return 9;\n    }\n}\n"})
    shas.append(repo.commit("c14 add modB.svc.Helper -> Client retargets to modB's (displacement)"))

    # CROSS-PACKAGE, SAME-MODULE displacement (PR #9 #2): modQ's `beta.Sub extends Base` binds (no local
    # Base) cross-module to modP's `alpha.Base`. Adding modQ's OWN `gamma.Base` -- a DIFFERENT package
    # but the SAME module as Sub -- makes a full resolve prefer it (same-module bias beats "anywhere"),
    # so Sub must retarget. The displaced reference shares only the SIMPLE name with the added type, not
    # its fully-qualified name, so detection must key on the simple name + resolver precedence.
    repo.write({
        "mp/src/main/java/alpha/Base.java": "package alpha;\n\npublic class Base {\n}\n",
        "mq/src/main/java/beta/Sub.java": "package beta;\n\npublic class Sub extends Base {\n}\n",
    })
    shas.append(repo.commit("c15 add mp.alpha.Base + mq.beta.Sub extends Base (binds cross-module)"))

    repo.write({"mq/src/main/java/gamma/Base.java": "package gamma;\n\npublic class Base {\n}\n"})
    shas.append(repo.commit("c16 add mq.gamma.Base -> Sub retargets same-module cross-package"))

    # ROOT-SCOPED caller displaced by a ROOT add (PR #9 #1): a root-level `app.Leaf` with a FIELD of
    # type `Node` binds (no local Node) to subproject `lib`'s `tree.Node`. Adding a ROOT `tree.Node`
    # makes a full resolve prefer it (both root -> same-module bias), so Leaf's field DEPENDS_ON must
    # retarget. A root-scoped caller has no Module node, so a module-keyed lookup would miss it. Using a
    # field (not `extends`) also exercises the DEPENDS_ON path, whose source is a Field under a Type.
    repo.write({
        "lib/src/main/java/tree/Node.java": "package tree;\n\npublic class Node {\n}\n",
        "Leaf.java": "package app;\n\npublic class Leaf {\n    Node n;\n}\n",
    })
    shas.append(repo.commit("c17 add lib.tree.Node + root app.Leaf with field Node n (binds to subproject)"))

    repo.write({"tree/Node.java": "package tree;\n\npublic class Node {\n}\n"})  # ROOT tree.Node
    shas.append(repo.commit("c18 add root tree.Node -> root Leaf retargets to it (root displacement)"))

    # CONSTRUCTOR-ONLY caller displaced (PR #9 follow-up #1): modR's `app.Maker` only does `new Widget()`
    # -- Widget appears in no field/param/extends, so the caller has a CALLS to Widget's CONSTRUCTOR and
    # NO DEPENDS_ON. It binds cross-module to modS's `box.Widget`. Adding modR's OWN `gui.Widget` (same
    # module) makes a full resolve prefer its constructor, so Maker must retarget. Detection must follow
    # the constructor CALLS (through the ctor's owning type), not just type-reference edges.
    repo.write({
        "ms/src/main/java/box/Widget.java": "package box;\n\npublic class Widget {\n    public Widget(int n) {\n    }\n}\n",
        "mr/src/main/java/app/Maker.java": "package app;\n\npublic class Maker {\n    public void make() {\n        new Widget(1);\n    }\n}\n",
    })
    shas.append(repo.commit("c19 add ms.box.Widget + mr.app.Maker (new Widget() -> ctor, binds cross-module)"))

    repo.write({"mr/src/main/java/gui/Widget.java": "package gui;\n\npublic class Widget {\n    public Widget(int n) {\n    }\n}\n"})
    shas.append(repo.commit("c20 add mr.gui.Widget -> Maker's new Widget() retargets same-module (ctor displacement)"))

    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c21 docs-only (no java change)"))

    # TYPE MOVES OFF A SURVIVING FILE (DEFINED_IN is source-owned by the type; see the Go corpus note).
    # Java couples a PUBLIC class to its file, but a package-private top-level class can move between files
    # whose public class survives. `Moved` (package-private) moves MvHolder.java->MvOther.java; both files
    # keep their public class, so neither is deleted -- the stale DEFINED_IN->MvHolder.java must be diffed off.
    repo.write({
        "MvHolder.java": "package app;\n\npublic class MvHolder {\n    public int h() {\n        return 0;\n    }\n}\n\nclass Moved {\n    int n;\n}\n",
        "MvOther.java": "package app;\n\npublic class MvOther {\n    public int o() {\n        return 1;\n    }\n}\n",
    })
    shas.append(repo.commit("c22 add MvHolder (public + package-private Moved) + MvOther"))

    repo.write({
        "MvHolder.java": "package app;\n\npublic class MvHolder {\n    public int h() {\n        return 0;\n    }\n}\n",  # survives
        "MvOther.java": "package app;\n\npublic class MvOther {\n    public int o() {\n        return 1;\n    }\n}\n\nclass Moved {\n    int n;\n}\n",
    })
    shas.append(repo.commit("c23 move class Moved MvHolder.java->MvOther.java (both kept); DEFINED_IN retargets"))

    # call-site `lines` (#950) on a type id two files define (javac rejects it; source trees still carry it):
    # the first file by path wins the node, and with no single body its CALLS carry `lines: None`. Then ONLY the
    # winner changes: incremental must still see the losing definer (else it re-emits the winner alone, with
    # numeric lines); then the winner goes, and the loser's copy must take over as in a full build.
    dup = "package app;\n\nclass Dup {{\n{pad}    int f() {{\n        return Util.helper2(1);\n    }}\n}}\n"
    repo.write({"DupA.java": dup.format(pad=""), "DupB.java": dup.format(pad="\n")})
    shas.append(repo.commit("c24 DupA.java + DupB.java both define app.Dup (no single body -> no lines)"))

    repo.write({"DupA.java": dup.format(pad="\n\n")})
    shas.append(repo.commit("c25 only the winning definer DupA.java changes (loser untouched)"))

    repo.rm("DupA.java")
    shas.append(repo.commit("c26 the winning definer goes; DupB.java's Dup takes over (with lines)"))

    return shas


def _build_rust(repo: GitRepo) -> list[str]:
    """17 valid commits exercising Rust's authored-shared model with a hierarchical MODULE tier:
    crate-root free functions (now crate-scoped ids), an inline `mod geo` (Module tier + a Struct/
    Field + a Trait + `impl Shape for Point` -> IMPLEMENTS + a supertrait -> EXTENDS + a Method),
    cross-file calls, call retarget, add/delete file, a crate-root file rename (DEFINES moves; ids
    stable), an enum + DEPENDS_ON, TWO crate-root `fn main` files that collide on one `main` id
    (order-independent winner + co-definer closure), the module LIFECYCLE -- a `mod feature_*`
    created, RENAMED and DELETED -- and (issue #5) the CARGO tier lifecycle: a Cargo workspace +
    a second crate are added, a crate->crate dependency is added then dropped, and the crate is
    removed. Module/Crate/Package are all provenance-owned aggregation nodes (File-[:DEFINES]->,
    ADR 0005), so a renamed/deleted one must be reclaimed exactly like a full recompute; the Cargo
    tier (Package props + DEPENDS_ON) is reconciled deterministically from the manifests, so it too
    must stay incremental == full at every hop."""
    shas = []

    shapes = (
        "pub mod geo {\n"
        "    pub struct Point {\n        pub x: i32,\n    }\n\n"
        "    pub trait Shape {\n        fn area(&self) -> i32;\n    }\n\n"
        "    pub trait Colored: Shape {}\n\n"
        "    impl Shape for Point {\n        fn area(&self) -> i32 {\n            self.x\n        }\n    }\n"
        "}\n"
    )
    repo.write({
        "util.rs": "pub fn helper(x: i32) -> i32 {\n    x + 1\n}\n",
        "app.rs": "fn run() -> i32 {\n    helper(1)\n}\n\nfn main() {\n    run();\n}\n",
        "tool.rs": "fn tool_run() -> i32 {\n    helper(2)\n}\n\nfn main() {\n    tool_run();\n}\n",
        "shapes.rs": shapes,
    })
    shas.append(repo.commit("c1 base: two crate-root fn main (collision) call helper; mod geo (IMPLEMENTS/EXTENDS)"))

    # add helper2 (crate root); app.run retargets helper -> helper2 (tool still calls helper)
    repo.write({
        "util.rs": "pub fn helper(x: i32) -> i32 {\n    x + 1\n}\n\npub fn helper2(y: i32) -> i32 {\n    y * 2\n}\n",
        "app.rs": "fn run() -> i32 {\n    helper2(1)\n}\n\nfn main() {\n    run();\n}\n",
    })
    shas.append(repo.commit("c2 add helper2; app.run retargets helper->helper2"))

    # add a new file + a new cross-file call into it
    repo.write({
        "extra.rs": "pub fn extra() -> i32 {\n    7\n}\n",
        "app.rs": "fn run() -> i32 {\n    helper2(1) + extra()\n}\n\nfn main() {\n    run();\n}\n",
    })
    shas.append(repo.commit("c3 add extra.rs; app.run also calls extra"))

    # delete that file + remove its usage
    repo.rm("extra.rs")
    repo.write({"app.rs": "fn run() -> i32 {\n    helper2(1)\n}\n\nfn main() {\n    run();\n}\n"})
    shas.append(repo.commit("c4 delete extra.rs; app.run stops calling extra"))

    # rename util.rs -> core.rs: helper/helper2 ids unchanged (crate-root scope); DEFINES moves file
    repo.mv("util.rs", "core.rs")
    shas.append(repo.commit("c5 rename util.rs->core.rs (DEFINES moves file)"))

    # add an enum (aggregate type) + a function returning it (DEPENDS_ON)
    repo.write({
        "colors.rs": "pub enum Color {\n    Red,\n    Green,\n}\n\npub fn pick() -> Color {\n    Color::Red\n}\n",
    })
    shas.append(repo.commit("c6 add enum Color + pick()->Color (DEPENDS_ON)"))

    # module LIFECYCLE (the aggregation tier is provenance-owned now): create an inline module.
    repo.write({"feature.rs": "pub mod feature_a {\n    pub fn fa() -> i32 {\n        1\n    }\n}\n"})
    shas.append(repo.commit("c7 add inline mod feature_a"))

    # RENAME the module: old Module feature_a (+ its fn fa, whose id is scoped by it) must be GC'd and
    # feature_b created -- the exact rename/delete gap a real Rust repo exposed before File-DEFINES->Module.
    repo.write({"feature.rs": "pub mod feature_b {\n    pub fn fb() -> i32 {\n        2\n    }\n}\n"})
    shas.append(repo.commit("c8 rename mod feature_a -> feature_b (old Module GC'd)"))

    # DELETE the module file entirely -> Module feature_b + its fn fully removed.
    repo.rm("feature.rs")
    shas.append(repo.commit("c9 delete feature.rs (Module fully removed)"))

    # docs-only: no Rust change at all -> Rust delta must be empty
    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c10 docs-only (no Rust change)"))

    # -- Cargo tier lifecycle (issue #5) ---------------------------------------------------
    # Introduce a workspace: the repo root becomes package `demo`, plus a second crate `helperlib`
    # under crates/ with its own src/lib.rs (a new Package + Crate + Module/fn). The root .rs files
    # stay in the root crate; both crates now carry reconciled edition/version.
    repo.write({
        "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n\n'
                      '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/helperlib/Cargo.toml": '[package]\nname = "helperlib"\nversion = "0.2.0"\nedition = "2018"\n',
        "crates/helperlib/src/lib.rs": "pub mod util {\n    pub fn lib_fn() -> i32 {\n        42\n    }\n}\n",
    })
    shas.append(repo.commit("c11 add Cargo workspace + crate helperlib (Package/Crate tier)"))

    # Add a crate->crate dependency: Package demo DEPENDS_ON Package helperlib (reconciled from the
    # manifest, not from any .rs file -- the delta path must still pick it up).
    repo.write({
        "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n\n'
                      '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n\n'
                      '[dependencies]\nhelperlib = { path = "crates/helperlib" }\n',
    })
    shas.append(repo.commit("c12 demo depends on helperlib (Package DEPENDS_ON Package)"))

    # Drop the dependency -> the DEPENDS_ON edge must be pruned (manifest-only change, no .rs diff).
    repo.write({
        "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n\n'
                      '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
    })
    shas.append(repo.commit("c13 drop the helperlib dependency (DEPENDS_ON pruned)"))

    # Remove the crate entirely -> its Package/Crate/Module/fn are refcount-GC'd like a full recompute.
    repo.rm("crates/helperlib/src/lib.rs")
    repo.rm("crates/helperlib/Cargo.toml")
    shas.append(repo.commit("c14 remove crate helperlib (Package/Crate GC'd)"))

    # -- methodless cross-file impl, orphan in a THIRD file (PR #13 Copilot finding) --------------
    # `Base`'s method lives in shape_impl.rs (cross-file). That file ALSO declares `Widget`. `Widget`'s
    # ONLY contribution is a METHODLESS `impl Draw for Widget {}` that lives in shape_orphan.rs -- a file
    # that defines NEITHER Widget (shape_impl.rs) NOR the trait Draw (shape_traits.rs). So no closure can
    # reach shape_orphan.rs from Widget: it has no method node, and the edge's endpoints are defined
    # elsewhere. Editing Base's file (c16) pulls shape_impl.rs via the co-member closure (Base's method),
    # which re-authors Widget; the read-back then sees Widget's IMPLEMENTS edge. Only the `_src_file` stamp
    # (= shape_orphan.rs, outside the emit set) lets the read-back keep it in place instead of deleting it
    # (incremental != full). c15 adds all four together (no trigger); c16 touches ONLY Base.
    repo.write({
        "shape_base.rs": "pub struct Base {\n    pub v: i32,\n}\n",
        "shape_impl.rs": "impl Base {\n    pub fn val(&self) -> i32 {\n        self.v\n    }\n}\n\npub struct Widget;\n",
        "shape_traits.rs": "pub trait Draw {}\n",
        "shape_orphan.rs": "impl Draw for Widget {}\n",
    })
    shas.append(repo.commit("c15 add Base (+cross-file method), Widget, trait Draw, orphan impl in a THIRD file"))

    # touch ONLY Base's declaration -> co-member pulls shape_impl.rs (Base's method) -> Widget re-authored
    # -> its IMPLEMENTS edge (authored only by the unpulled shape_orphan.rs) must be preserved.
    repo.write({"shape_base.rs": "pub struct Base {\n    pub v: i32,\n    pub w: i32,\n}\n"})
    shas.append(repo.commit("c16 touch Base -> transitively re-author Widget; its orphan IMPLEMENTS survives"))

    # DELETE the orphan impl file: Widget (its source type) isn't otherwise touched and the methodless
    # impl leaves no node, so the DETACH DELETE of shape_orphan.rs can't reach the IMPLEMENTS edge --
    # `_delete_authored_edges` must drop it by its `_src_file` stamp so incremental == full (edge gone).
    repo.rm("shape_orphan.rs")
    shas.append(repo.commit("c17 delete shape_orphan.rs -> Widget's orphan IMPLEMENTS edge is GC'd"))

    # TYPE MOVES OFF A SURVIVING FILE (DEFINED_IN is source-owned by the type; see the Go corpus note).
    # Moving a struct to another file while its old file survives must retarget DEFINED_IN with no stale edge.
    repo.write({
        "mv_a.rs": "pub struct Moved {\n    pub n: i32,\n}\n\npub fn filler() -> i32 {\n    0\n}\n",
        "mv_b.rs": "pub fn other() -> i32 {\n    1\n}\n",
    })
    shas.append(repo.commit("c18 add Moved in mv_a.rs, other in mv_b.rs"))

    repo.write({
        "mv_a.rs": "pub fn filler() -> i32 {\n    0\n}\n",  # mv_a.rs SURVIVES (keeps filler)
        "mv_b.rs": "pub struct Moved {\n    pub n: i32,\n}\n\npub fn other() -> i32 {\n    1\n}\n",  # Moved now here
    })
    shas.append(repo.commit("c19 move struct Moved mv_a.rs->mv_b.rs (mv_a kept); DEFINED_IN retargets, no stale edge"))

    # PROJECT-MODULE guard across the seed/emit split: an unresolved `mod_seg::fn()` whose leading segment
    # names a PROJECT MODULE is an intra-project dangling ref the full path DROPS (no placeholder). The
    # incremental must recognize that module even when it's declared in a NON-emit file -- else it
    # materializes a stale `extern://rust/mod_seg::fn` the full recompute never creates (clap's `mod str` +
    # a reparsed file calling `str::from_utf8`). modhost.rs declares `mod widgets`; caller.rs calls a
    # nonexistent `widgets::missing()`. Editing ONLY caller.rs later keeps modhost.rs in the seed.
    repo.write({
        "modhost.rs": "pub mod widgets {\n    pub fn make() -> i32 {\n        0\n    }\n}\n",
        "caller.rs": "pub fn use_it() -> i32 {\n    widgets::missing()\n}\n",
    })
    shas.append(repo.commit("c20 add mod widgets (modhost.rs) + caller.rs calling unresolved widgets::missing()"))

    repo.write({"caller.rs": "pub fn use_it() -> i32 {\n    widgets::missing() + 1\n}\n"})  # edit caller ONLY; modhost stays seed
    shas.append(repo.commit("c21 edit caller.rs only -> widgets (seed module) guard must drop the call, no stale extern"))

    # -- impl-for-FOREIGN-type lifecycle (#861) ---------------------------------------------
    # `impl LocalTrait for orx_tree::DynNode` lands its methods on a per-crate foreign-type STUB
    # (resolved=false Struct). The stub must stay incremental == full through: creation, a
    # caller-only edit (the impl file stays in the SEED -- the receiver-typed call must resolve
    # through the graph-seeded method index, and the stub must NOT leak into the seeded type
    # stubs), a method rename (old method GC'd under the same stub), and deletion of the impl
    # file (stub + methods refcount-GC'd).
    repo.write({
        "foreign_impl.rs": (
            "use orx_tree::DynNode;\n\n"
            "pub trait GetVars {\n    fn get_vars(&self) -> i32;\n}\n\n"
            "impl GetVars for DynNode {\n    fn get_vars(&self) -> i32 {\n        7\n    }\n}\n"
        ),
        "foreign_caller.rs": (
            "use orx_tree::DynNode;\n\n"
            "pub fn consume(node: DynNode) -> i32 {\n    node.get_vars()\n}\n"
        ),
    })
    shas.append(repo.commit("c22 add impl GetVars for orx_tree::DynNode (foreign stub) + receiver-typed caller"))

    repo.write({"foreign_caller.rs": (
        "use orx_tree::DynNode;\n\n"
        "pub fn consume(node: DynNode) -> i32 {\n    node.get_vars() + 1\n}\n"
    )})
    shas.append(repo.commit("c23 edit foreign_caller.rs ONLY -> call resolves via the seeded stub methods"))

    repo.write({"foreign_impl.rs": (
        "use orx_tree::DynNode;\n\n"
        "pub trait GetVars {\n    fn get_vars(&self) -> i32;\n    fn get_more(&self) -> i32;\n}\n\n"
        "impl GetVars for DynNode {\n    fn get_vars(&self) -> i32 {\n        8\n    }\n"
        "    fn get_more(&self) -> i32 {\n        9\n    }\n}\n"
    )})
    shas.append(repo.commit("c24 grow the foreign impl (new method under the same stub)"))

    repo.rm("foreign_impl.rs")
    repo.write({"foreign_caller.rs": "pub fn consume() -> i32 {\n    2\n}\n"})
    shas.append(repo.commit("c25 delete the foreign impl -> stub + its methods refcount-GC'd"))

    # -- type alias lifecycle -----------------------------------------------------------------
    # `P::make()` resolves THROUGH `type P = Pool` to `Pool::make`. The alias lives in its OWN file, so
    # changing it touches neither the types nor the caller. Editing only the caller keeps the alias in
    # the SEED (its target must come back from the graph); retargeting only the alias must re-resolve
    # the untouched caller (its DEPENDS_ON -> TypeAlias puts it in the alias's reverse-dependency
    # closure, and an alias always counts as changed: its id survives a retarget); deleting the alias leaves no stale TypeAlias, DEPENDS_ON or CALLS.
    repo.write({
        "alias_types.rs": (
            "pub struct Pool;\nimpl Pool {\n    pub fn make() -> i32 {\n        1\n    }\n}\n\n"
            "pub struct Other;\nimpl Other {\n    pub fn make() -> i32 {\n        2\n    }\n}\n"
        ),
        "alias_def.rs": "pub type P = Pool;\n",
        "alias_caller.rs": "pub fn go() -> i32 {\n    P::make()\n}\n",
    })
    shas.append(repo.commit("c26 add type P = Pool (own file) + a caller of P::make() (resolves to Pool::make)"))

    repo.write({"alias_caller.rs": "pub fn go() -> i32 {\n    P::make() + 1\n}\n"})
    shas.append(repo.commit("c27 edit alias_caller.rs ONLY -> P resolves via the seeded alias"))

    repo.write({"alias_def.rs": "pub type P = Other;\n"})
    shas.append(repo.commit("c28 retarget type P = Other (alias file ONLY) -> the untouched caller re-resolves"))

    repo.rm("alias_def.rs")
    shas.append(repo.commit("c29 delete the alias file -> no stale TypeAlias, DEPENDS_ON or CALLS"))

    repo.write({
        "alias_q.rs": "pub type Q = Pool;\n",
        "alias_impl.rs": "impl Q {\n    pub fn extra() -> i32 {\n        3\n    }\n}\n",
    })
    shas.append(repo.commit("c30 add type Q = Pool + `impl Q` in a third file (extra() lands on Pool)"))

    repo.write({"alias_q.rs": "pub type Q = Other;\n"})
    shas.append(repo.commit("c31 retarget type Q = Other (alias file ONLY) -> extra() moves to Other"))

    repo.write({
        "alias_m.rs": "pub type M = std::collections::HashMap<u8, u8>;\n",
        "alias_m_caller.rs": "pub fn fill() {\n    M::new();\n}\n",
    })
    shas.append(repo.commit("c32 add type M = HashMap (foreign) + caller M::new() -> extern HashMap::new"))

    repo.write({"alias_m.rs": "pub type M = std::collections::BTreeMap<u8, u8>;\n"})
    shas.append(repo.commit("c33 retarget M = BTreeMap (alias file ONLY) -> the caller's extern follows"))

    repo.write({
        "alias_chain_b.rs": "pub type B2 = Pool;\n",
        "alias_chain_a.rs": "pub type A2 = B2;\n",
        "alias_chain_caller.rs": "pub fn chain() -> i32 {\n    A2::make()\n}\n",
    })
    shas.append(repo.commit("c34 add a chain A2 = B2 = Pool (one file each) + a caller of A2::make()"))

    repo.write({"alias_chain_b.rs": "pub type B2 = Other;\n"})
    shas.append(repo.commit("c35 retarget the INNER link B2 = Other -> the caller through A2 re-resolves"))

    repo.write({
        "alias_marker.rs": "pub trait Marker {}\n",
        "alias_r.rs": "pub type R = Pool;\n",
        "alias_r_impl.rs": "impl Marker for R {}\n",
    })
    shas.append(repo.commit("c36 add a METHODLESS impl Marker for R (R = Pool): Pool IMPLEMENTS Marker"))

    repo.write({"alias_r.rs": "pub type R = Other;\n"})
    shas.append(repo.commit("c37 retarget R = Other (alias file ONLY) -> Other IMPLEMENTS Marker, not Pool"))

    repo.write({
        "alias_d.rs": "pub type D = Pool;\n",
        "alias_d_caller.rs": "pub fn disp() -> i32 {\n    D::make()\n}\n",
    })
    shas.append(repo.commit("c38 add type D = Pool + a caller of D::make()"))

    repo.write({"alias_d_struct.rs": "pub mod dmod {\n    pub struct D;\n    impl D {\n        pub fn make() -> i32 {\n            9\n        }\n    }\n}\n"})
    shas.append(repo.commit("c39 add a real struct D (new file) -> it wins the name; the caller re-binds to it"))

    repo.rm("alias_d_struct.rs")
    shas.append(repo.commit("c40 delete the real D -> the caller falls back to the alias"))

    repo.write({"impl_move.rs": "pub trait Marker2 {}\nimpl Marker2 for Pool {}\n"})
    shas.append(repo.commit("c41 add a methodless impl Marker2 for Pool in its own file"))

    repo.write({"impl_move.rs": "pub trait Marker2 {}\nimpl Marker2 for Other {}\n"})
    shas.append(repo.commit("c42 the impl file moves the impl to Other (no alias) -> Pool's edge goes"))

    repo.write({
        "alias_tuple.rs": "pub type T2 = (u8, u8);\n",
        "alias_tuple_caller.rs": "pub fn tup() -> i32 {\n    T2::extra()\n}\n",
    })
    shas.append(repo.commit("c43 add a tuple alias T2 + a caller of T2::extra() (dropped: T2 names no type)"))

    repo.write({"alias_tuple.rs": "pub type T2 = Other;\n"})
    shas.append(repo.commit("c44 retarget T2 = Other -> the once-dropped call now reaches Other::extra"))

    repo.write({
        "alias_ren.rs": "pub type RR = Pool;\n",
        "alias_ren_impl.rs": "pub trait Marker3 {}\nimpl Marker3 for RR {}\n",
    })
    shas.append(repo.commit("c45 add type RR = Pool + a methodless impl Marker3 for RR (its own file)"))

    repo.write({"alias_ren.rs": "pub type RS = Pool;\n"})
    shas.append(repo.commit("c46 rename RR -> RS in place -> impl Marker3 for RR names nothing; Pool's edge goes"))

    repo.write({"ph_caller.rs": "pub fn ph() -> i32 {\n    PH::extra()\n}\n"})
    shas.append(repo.commit("c47 a caller of PH::extra() with no PH yet -> an extern PH::extra placeholder"))

    repo.write({"ph_alias.rs": "pub type PH = Other;\n"})
    shas.append(repo.commit("c48 add type PH = Other -> the untouched caller leaves the placeholder for Other::extra"))

    repo.write({"ph2_caller.rs": "pub fn ph2() -> i32 {\n    PH2::build()\n}\n"})
    shas.append(repo.commit("c49 a caller of PH2::build() with no PH2 yet -> an extern placeholder"))

    repo.write({"ph2.rs": "pub struct PH2;\nimpl PH2 {\n    pub fn build() -> i32 {\n        3\n    }\n}\n"})
    shas.append(repo.commit("c50 add a real struct PH2 -> the untouched caller reaches PH2::build"))

    # PATH-CALL QUALIFIER: `qf::write()` binds a project free fn `write` only once `qf` is a project
    # module. A same-named fn in an unrelated module never captures it; adding module `qf` must
    # re-resolve the untouched caller off its extern placeholder.
    repo.write({
        "qf_caller.rs": "pub fn qfc() -> i32 {\n    qf::write()\n}\n",
        "qf_other.rs": "pub mod qa {\n    pub fn write() -> i32 {\n        5\n    }\n}\n",
    })
    shas.append(repo.commit("c51 a caller of qf::write() + an unrelated qa::write() -> an extern qf::write"))

    repo.write({"qf.rs": "pub mod qf {\n    pub fn write() -> i32 {\n        6\n    }\n}\n"})
    shas.append(repo.commit("c52 add inline mod qf with write() -> the untouched caller reaches qf::write"))

    # Removing module `qf` (the caller and `qa::write` untouched) must put the caller back on the extern
    # placeholder. `qa::write` sorts first, so a qualifier-blind pick would have bound the caller to it in
    # c52 -- an edge no removed id leads back to.
    repo.write({"qf.rs": "pub fn unrelated() -> i32 {\n    7\n}\n"})
    shas.append(repo.commit("c53 remove mod qf -> the untouched caller is back on extern qf::write"))

    # A module `qf` WITHOUT `write` drops `qf::write()` (an intra-project dangling ref: no edge, no
    # placeholder), so its later removal leaves nothing a closure follows -- only the caller's
    # `_module_refs` lead back to it.
    repo.write({"qf.rs": "pub mod qf {\n    pub fn other() -> i32 {\n        8\n    }\n}\n"})
    shas.append(repo.commit("c54 add mod qf without write() -> the untouched caller's call is dropped"))

    repo.write({"qf.rs": "pub fn unrelated() -> i32 {\n    7\n}\n"})
    shas.append(repo.commit("c55 remove that mod qf -> the dropped call is back on extern qf::write"))

    # `mod qf;` loads a file module, whose functions sit at the crate root, so `qf::write()` binds the
    # crate-root `write`. Deleting the declaration's file keeps that target, yet `qf` is no module now.
    repo.write({"qf_decl.rs": "pub mod qf;\n", "qf_root.rs": "pub fn write() -> i32 {\n    9\n}\n"})
    shas.append(repo.commit("c56 declare mod qf + a crate-root write() -> the caller binds it"))

    repo.rm("qf_decl.rs")
    shas.append(repo.commit("c57 delete the mod qf declaration -> the caller is back on extern qf::write"))

    # A dropped or fallback-bound path call re-decides when a FUNCTION of its name is added, with no
    # removed id or placeholder to follow -- only the caller's `_resolution_refs` lead back to it.
    repo.rm("qf_root.rs")
    repo.write({"qf.rs": "pub mod qf {\n    pub fn other() -> i32 {\n        8\n    }\n}\n"})
    shas.append(repo.commit("c58 an existing mod qf without write() -> the caller's call is dropped"))

    repo.write({"qf.rs": "pub mod qf {\n    pub fn other() -> i32 {\n        8\n    }\n\n"
                         "    pub fn write() -> i32 {\n        6\n    }\n}\n"})
    shas.append(repo.commit("c59 add write() to that existing mod qf -> the untouched caller binds it"))

    # A rooted `crate::qr::write()` names no module the caller can lead with; it rests on `write` alone.
    repo.write({"qr_caller.rs": "pub fn qrc() -> i32 {\n    crate::qr::write()\n}\n"})
    shas.append(repo.commit("c60 a caller of crate::qr::write() with no mod qr -> dropped"))

    repo.write({"qr.rs": "pub mod qr {\n    pub fn write() -> i32 {\n        10\n    }\n}\n"})
    shas.append(repo.commit("c61 add mod qr with write() -> the untouched rooted caller binds it"))

    # `use qv::util as u; u::write()` before any `qv` is an extern `u::write`; adding `mod qv` makes the
    # alias project code. The placeholder is named by `u`, so only the recorded alias head `qv` finds it.
    repo.write({"qu_caller.rs": "use qv::util as u;\n\npub fn quc() -> i32 {\n    u::write()\n}\n"})
    shas.append(repo.commit("c62 a caller of u::write() through use qv::util as u, no qv -> extern u::write"))

    repo.write({"qv.rs": "pub mod qv {\n    pub mod util {\n        pub fn write() -> i32 {\n"
                         "            11\n        }\n    }\n}\n"})
    shas.append(repo.commit("c63 add mod qv::util with write() -> the aliased caller binds it"))

    # Workspace crates: `util::parse()` in crate wb falls back to crate wa's `util::parse` while wb has
    # none, and `wa::late()` is a placeholder while wa has no `late`.
    repo.write({
        "crates/wa/src/lib.rs": "pub mod util {\n    pub fn parse() -> i32 {\n        1\n    }\n}\n",
        "crates/wb/src/lib.rs": "pub mod util {\n    pub fn other() -> i32 {\n        2\n    }\n}\n",
        "crates/wb/src/caller.rs": "pub fn wbc() -> i32 {\n    util::parse() + wa::late()\n}\n",
    })
    shas.append(repo.commit("c64 crate wb calls util::parse() (only wa has it) and wa::late() (extern)"))

    repo.write({"crates/wb/src/lib.rs": "pub mod util {\n    pub fn other() -> i32 {\n        2\n    }\n\n"
                                        "    pub fn parse() -> i32 {\n        3\n    }\n}\n"})
    shas.append(repo.commit("c65 wb adds its own util::parse -> the untouched caller leaves wa's for it"))

    repo.write({"crates/wa/src/lib.rs": "pub mod util {\n    pub fn parse() -> i32 {\n        1\n    }\n}\n\n"
                                        "pub fn late() -> i32 {\n    4\n}\n"})
    shas.append(repo.commit("c66 wa adds late() -> the untouched caller's extern wa::late binds it"))

    # One callable id, two definers: the node keeps the first definer's props, but the second's
    # `mq::write()` (dropped: mq has no write) must still lead a resync back when `mq` goes.
    repo.write({
        "md_a.rs": "pub fn mdup() -> i32 {\n    1\n}\n",
        "md_b.rs": "pub fn mdup() -> i32 {\n    mq::write()\n}\n",
        "mq.rs": "pub mod mq {\n    pub fn other() -> i32 {\n        12\n    }\n}\n",
    })
    shas.append(repo.commit("c67 two definers of mdup(); the second calls mq::write() (dropped)"))

    repo.rm("mq.rs")
    shas.append(repo.commit("c68 remove mod mq -> the shared mdup() is on extern mq::write"))

    # `PZ::make()` is dropped while `PZ` is a project type (no placeholder for a project name); deleting
    # the type makes it a placeholder, with no edge or placeholder to lead the resync back.
    repo.write({"pz.rs": "pub struct PZ;\n", "pz_caller.rs": "pub fn pzc() -> i32 {\n    PZ::make()\n}\n"})
    shas.append(repo.commit("c69 a caller of PZ::make() while PZ is a project type -> dropped"))

    repo.rm("pz.rs")
    shas.append(repo.commit("c70 delete type PZ -> the untouched caller is on extern PZ::make"))

    # `wa::late()` from crate wb binds crate wa's root `late`; once a project MODULE `wa` exists, the path
    # is module-led and wb's own root `late` wins -- only the recorded leading name `wa` finds the caller.
    repo.write({"crates/wb/src/lib.rs": "pub mod util {\n    pub fn other() -> i32 {\n        2\n    }\n\n"
                                        "    pub fn parse() -> i32 {\n        3\n    }\n}\n\n"
                                        "pub fn late() -> i32 {\n    5\n}\n"})
    shas.append(repo.commit("c71 wb adds its own root late(); wa::late() still names crate wa"))

    repo.write({"wa_mod.rs": "pub mod wa {}\n"})
    shas.append(repo.commit("c72 add a project mod wa -> wa::late() is module-led, wb's own late wins"))

    # `use wc::util as w; w::parse()` is an extern `w::parse` until a workspace crate `wc` exists.
    repo.write({"qd_caller.rs": "use wc::util as w;\n\npub fn qdc() -> i32 {\n    w::parse()\n}\n"})
    shas.append(repo.commit("c73 a caller of w::parse() through use wc::util as w, no crate wc -> extern"))

    repo.write({"crates/wc/src/lib.rs": "pub mod util {\n    pub fn parse() -> i32 {\n        13\n    }\n}\n"})
    shas.append(repo.commit("c74 add workspace crate wc with util::parse -> the aliased caller binds it"))

    # A root alias `use wd as d` names no project code until a crate `wd` exists: `d::top()` stays the
    # extern `d::top`, and only the recorded head `wd` leads the resync back once it does.
    repo.write({"qe_caller.rs": "use wd as d;\n\npub fn qec() -> i32 {\n    d::top()\n}\n"})
    shas.append(repo.commit("c75 a caller of d::top() through use wd as d, no crate wd -> extern d::top"))

    repo.write({"crates/wd/src/lib.rs": "pub fn top() -> i32 {\n    14\n}\n"})
    shas.append(repo.commit("c76 add workspace crate wd with top() -> the root-aliased caller binds it"))

    # `struct PT` wins the name over `type PT = HashMap<..>`, so `PT::make()` is dropped (a project type
    # without `make`). Deleting the struct leaves the alias: the call now names `HashMap::make`, though
    # a definition named `PT` survives.
    repo.write({"pt.rs": "pub struct PT;\n",
                "pt_alias.rs": "pub type PT = std::collections::HashMap<i32, i32>;\n",
                "pt_caller.rs": "pub fn ptc() -> i32 {\n    PT::make()\n}\n"})
    shas.append(repo.commit("c77 struct PT + alias PT; PT::make() is dropped"))

    repo.rm("pt.rs")
    shas.append(repo.commit("c78 delete struct PT -> the alias wins; PT::make() names HashMap::make"))

    # Specialized impls (`impl Sp<String>` beside `impl<T> Sp<T>`) have distinct method ids, and a call
    # they tie on stays unresolved. Adding one unbinds an untouched caller of its sibling (followed by
    # the CALLS edge); removing it binds the call again (followed by the caller's recorded `Sp::sread`).
    repo.write({"sp.rs": "pub struct Sp<T>(pub T);\n\nimpl<T> Sp<T> {\n    pub fn sread(&self) -> i32 {\n"
                         "        1\n    }\n}\n",
                "sp_caller.rs": "pub fn spc(s: &Sp<u8>) -> i32 {\n    s.sread()\n}\n"})
    shas.append(repo.commit("c79 one generic Sp::sread; the caller binds it"))

    repo.write({"sp_text.rs": "impl Sp<String> {\n    pub fn sread(&self) -> i32 {\n        2\n    }\n}\n"})
    shas.append(repo.commit("c80 add impl Sp<String>::sread -> the untouched caller's call ties, no edge"))

    repo.rm("sp_text.rs")
    shas.append(repo.commit("c81 remove it -> the untouched caller binds the generic sread again"))

    # A receiver of unknown type (`let u = ..; u.ur()`) is decided by every project method of its name,
    # across owners: the caller records `*::ur`. Adding a second owner's method unbinds it (plain, then
    # specialized), removing a non-specialized one binds it again.
    repo.write({"ur_b.rs": "pub struct UrB;\n\nimpl UrB {\n    pub fn ur(&self) -> i32 {\n        1\n    }\n}\n",
                "ur_a.rs": "pub struct UrA<T>(pub T);\n\nimpl UrA<u8> {\n    pub fn ur() -> i32 {\n        2\n    }\n}\n",
                "ur_caller.rs": "pub fn urc(b: UrB) -> i32 {\n    let u = b;\n    u.ur()\n}\n"})
    shas.append(repo.commit("c82 UrB::ur(&self) + associated UrA<u8>::ur; the unknown receiver binds UrB::ur"))

    repo.write({"ur_a_bool.rs": "impl UrA<bool> {\n    pub fn ur(&self) -> i32 {\n        3\n    }\n}\n"})
    shas.append(repo.commit("c83 add UrA<bool>::ur(&self) on another owner -> the caller ties, no edge"))

    repo.rm("ur_a_bool.rs")
    shas.append(repo.commit("c84 remove it -> the caller binds UrB::ur again"))

    repo.write({"ur_c.rs": "pub struct UrC;\n\nimpl UrC {\n    pub fn ur(&self) -> i32 {\n        4\n    }\n}\n"})
    shas.append(repo.commit("c85 add plain UrC::ur(&self) -> the caller ties"))

    repo.rm("ur_c.rs")
    shas.append(repo.commit("c86 remove the non-specialized UrC::ur -> the caller binds UrB::ur again"))

    # A foreign-type stub is named after its first impl's spelling (`Bytes`); an impl written as
    # `std::vec::Vec<u16>` reaches the same stub only by its id.
    repo.write({"lr_trait.rs": "pub trait LocalRead {\n    fn lread(&self) -> i32;\n}\n",
                "lr_left.rs": "use std::vec::Vec as Bytes;\n\nimpl LocalRead for Bytes<u8> {\n"
                              "    fn lread(&self) -> i32 {\n        1\n    }\n}\n",
                "lr_caller.rs": "pub fn lrc(v: &std::vec::Vec<u8>) -> i32 {\n    v.lread()\n}\n"})
    shas.append(repo.commit("c87 impl LocalRead for Bytes<u8> (use Vec as Bytes); the caller binds it"))

    repo.write({"lr_right.rs": "impl LocalRead for std::vec::Vec<u16> {\n    fn lread(&self) -> i32 {\n"
                               "        2\n    }\n}\n"})
    shas.append(repo.commit("c88 add impl LocalRead for std::vec::Vec<u16> -> the same stub ties"))

    repo.rm("lr_right.rs")
    shas.append(repo.commit("c89 remove it -> the caller binds Bytes<u8>::lread again"))

    # cfg alternatives: `impl Cs<u8>` and `impl Cs<u16>` are two ids, so an unknown-receiver `v.cm()`
    # ties. Respelling the second as `Cs<u8>` folds them onto one id (same shape, same file count) and
    # the call binds; only the ids changed, so the caller's `*::cm` must still be re-decided.
    repo.write({"cs_a.rs": "pub struct Cs<T>(pub T);\n\n#[cfg(unix)]\nimpl Cs<u8> {\n"
                           "    pub fn cm(&self) -> i32 {\n        1\n    }\n}\n",
                "cs_b.rs": "#[cfg(not(unix))]\nimpl Cs<u16> {\n    pub fn cm(&self) -> i32 {\n        2\n    }\n}\n",
                "cs_caller.rs": "pub fn csc(c: Cs<u8>) -> i32 {\n    let v = c;\n    v.cm()\n}\n"})
    shas.append(repo.commit("c90 cfg impls Cs<u8>::cm + Cs<u16>::cm; the unknown receiver ties"))

    repo.write({"cs_b.rs": "#[cfg(not(unix))]\nimpl Cs<u8> {\n    pub fn cm(&self) -> i32 {\n        2\n    }\n}\n"})
    shas.append(repo.commit("c91 respell the second as Cs<u8> -> one id, the caller binds"))

    repo.write({"cs_b.rs": "#[cfg(not(unix))]\nimpl Cs<u16> {\n    pub fn cm(&self) -> i32 {\n        2\n    }\n}\n"})
    shas.append(repo.commit("c92 back to Cs<u16> -> two ids, the caller ties again"))

    # Retargeting an alias across owners moves the method an `impl RaAlias` block defines: from RaBar
    # to (lexically later) RaFoo, where a cfg alternative already has `ram` -> one id, the call binds.
    # The post-edit owner must come from the emitted alias, not the pre-edit one still in the graph.
    repo.write({"ra_types.rs": "pub struct RaBar;\n\npub struct RaFoo;\n\n#[cfg(unix)]\nimpl RaFoo {\n"
                               "    pub fn ram(&self) -> i32 {\n        1\n    }\n}\n",
                "ra_alias.rs": "pub type RaAlias = RaBar;\n",
                "ra_impl.rs": "#[cfg(not(unix))]\nimpl RaAlias {\n    pub fn ram(&self) -> i32 {\n        2\n    }\n}\n",
                "ra_caller.rs": "pub fn rac(f: RaFoo) -> i32 {\n    let v = f;\n    v.ram()\n}\n"})
    shas.append(repo.commit("c93 RaFoo::ram + impl RaAlias (= RaBar)::ram; the unknown receiver ties"))

    repo.write({"ra_alias.rs": "pub type RaAlias = RaFoo;\n"})
    shas.append(repo.commit("c94 retarget RaAlias to RaFoo -> one id, the caller binds"))

    repo.write({"ra_alias.rs": "pub type RaAlias = RaBar;\n"})
    shas.append(repo.commit("c95 retarget it back to RaBar -> two ids, the caller ties again"))


    # CALL-SITE LINES (#950) on a callable id that gains a second definer in a LATER commit: a full
    # recompute gives the shared node's edges no `lines` (a line is meaningless without its file), so the
    # incremental must re-emit the first, untouched definer too rather than keep its old lines.
    repo.write({"ln_a.rs": "pub fn lnshared() -> i32 {\n    lnhelp()\n}\n",
                "ln_h.rs": "pub fn lnhelp() -> i32 {\n    1\n}\n"})
    shas.append(repo.commit("c-ln1 lnshared() calls lnhelp() -> its edge carries lines [2]"))

    repo.write({"ln_b.rs": "pub fn lnshared() -> i32 {\n\n    lnhelp()\n}\n"})
    shas.append(repo.commit("c-ln2 a second file defines lnshared() -> the shared edge carries no lines"))

    # The same for a METHOD id (cfg-gated twins in two files): methods are not in the v2 defined-symbol ids,
    # so the late definer must still reach the first one some other way.
    repo.write({"lm_t.rs": "pub struct Lm;\n", "lm_a.rs": "#[cfg(unix)]\nimpl Lm {\n    pub fn go(&self) -> i32 {\n        lnhelp()\n    }\n}\n"})
    shas.append(repo.commit("c-ln3 Lm::go() calls lnhelp() -> its edge carries lines [4]"))

    repo.write({"lm_b.rs": "#[cfg(not(unix))]\nimpl Lm {\n    pub fn go(&self) -> i32 {\n\n        lnhelp()\n    }\n}\n"})
    shas.append(repo.commit("c-ln4 a second file defines Lm::go() -> the shared edge carries no lines"))

    # -- file-module lifecycle (#860) -------------------------------------------------------
    # Two sibling file modules under src/ defining same-named `fn register`: distinct module-scoped
    # ids, incremental edit of one sibling, and deletion + Module refcount-GC of the other.
    repo.write({
        "src/runtime/functions/mod.rs": (
            "pub mod agg;\n"
            "pub mod algo;\n"
            "pub fn register_all(f: &mut Functions) {\n"
            "    agg::register(f);\n"
            "    algo::register(f);\n"
            "}\n"
        ),
        "src/runtime/functions/agg.rs": "pub fn register(f: &mut Functions) {\n    let _ = 1;\n}\n",
        "src/runtime/functions/algo.rs": "pub fn register(f: &mut Functions) {\n    let _ = 2;\n}\n",
    })
    shas.append(repo.commit("c26 add sibling file modules under src/runtime/functions with same-named register"))

    repo.write({"src/runtime/functions/agg.rs": "pub fn register(f: &mut Functions) {\n    let _ = 10;\n}\n"})
    shas.append(repo.commit("c27 edit agg.rs only -> distinct module-scoped id stays incremental == full"))

    repo.rm("src/runtime/functions/algo.rs")
    repo.write({
        "src/runtime/functions/mod.rs": (
            "pub mod agg;\n"
            "pub fn register_all(f: &mut Functions) {\n"
            "    agg::register(f);\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c28 delete algo.rs -> algo Module + register GC'd, runtime.functions survives"))

    # -- same-named items across file modules (#860 review) ---------------------------------------------
    # Once sibling file modules key their items apart, a reference picks among same-named candidates by
    # the module it reads (own, `use`d, glob-imported), else by id order. A NEW same-named definition can
    # take an untouched referrer over without removing any id it points at: it must still re-resolve.
    lxq = "pub fn lxhelp() {}\npub struct LxCfg;\nimpl LxCfg {\n    pub fn new() -> LxCfg {\n        LxCfg\n    }\n}\n"
    lx_user = "pub fn lone() {\n    lxhelp();\n    LxCfg::new();\n}\n"
    repo.write({"src/lex/mod.rs": "pub mod p;\npub mod q;\npub mod user;\n", "src/lex/q.rs": lxq,
                "src/lex/user.rs": lx_user})
    shas.append(repo.commit("c29 lex::user names lxhelp/LxCfg unqualified -> bound to the only (q) ones"))

    repo.write({"src/lex/p.rs": lxq})
    shas.append(repo.commit("c30 add same-named lex::p items -> untouched user rebinds to p by id order"))

    repo.write({"src/lex/user.rs": "use super::q::{lxhelp, LxCfg};\n" + lx_user})
    shas.append(repo.commit("c31 user imports q's items -> bound to q although p sorts first"))

    repo.rm("src/lex/p.rs")
    repo.write({"src/lex/user.rs": "use super::p::{lxhelp, LxCfg};\n" + lx_user})
    shas.append(repo.commit("c32 user imports p's items while p is absent -> the only (q) ones"))

    repo.write({"src/lex/p.rs": lxq})
    shas.append(repo.commit("c33 p comes back -> untouched user binds the p items it imports"))

    lx_impl = ("impl LxCfg {\n    pub fn zz(&self) {\n        lxhelp();\n    }\n}\n"
               "pub struct LxH {\n    c: LxCfg,\n}\npub trait LxTr {}\nimpl LxTr for LxH {}\n"
               "pub fn mk(c: LxCfg) {\n    c.zz();\n}\n")
    repo.write({"src/lex/r.rs": lx_impl})
    shas.append(repo.commit("c34 lex::r: impl, field, param and trait bound to p's LxCfg by id order"))

    repo.write({"src/lex/a.rs": lxq + "pub trait LxTr {}\n"})
    shas.append(repo.commit("c35 add lex::a (sorts first) -> r's impl methods, field, param, trait move to a"))

    repo.write({"src/lex/r.rs": "use super::q::LxCfg;\n" + lx_impl})
    shas.append(repo.commit("c36 r imports q's LxCfg -> its impl methods re-key under q"))

    repo.rm("src/lex/a.rs")
    shas.append(repo.commit("c37 drop lex::a -> r's trait and body calls fall back to p"))

    # -- a written path resolves by that path; a field's type where its struct declares it (#860) ------
    fx_item = "pub struct FxChild;\nimpl FxChild {\n    pub fn load(&self) {}\n}\npub trait FxT {}\n"
    fx_b = (fx_item + "impl super::a::FxCfg {\n    pub fn go(&self, other: FxChild) {\n        self.child.load();\n"
            "        other.load();\n    }\n}\npub struct FxX;\nimpl super::c::FxT for FxX {}\n"
            "pub trait FxD: crate::fx::c::FxT {}\npub fn fxq(c: super::c::FxChild) {\n    c.load();\n}\n")
    repo.write({"src/fx/mod.rs": "pub mod a;\npub mod b;\npub mod c;\n",
                "src/fx/a.rs": "use super::c::FxChild;\npub struct FxCfg {\n    pub child: FxChild,\n}\n",
                "src/fx/b.rs": fx_b, "src/fx/c.rs": fx_item})
    shas.append(repo.commit("c38 fx: b's impl of a::FxCfg reads self.child as c's (a's import); qualified paths to c"))

    repo.write({"src/fx/b.rs": fx_b + "\n"})
    shas.append(repo.commit("c39 edit b only -> the untouched a::FxCfg seed stub still reads its field via a's import"))

    repo.write({"src/fx/a.rs": "use super::b::FxChild;\npub struct FxCfg {\n    pub child: FxChild,\n}\n"})
    shas.append(repo.commit("c40 a imports b's FxChild -> untouched b's self.child.load() moves to b"))

    # -- a file alone makes a module: `src/late.rs` is module `late` with no `mod late;` written anywhere --
    repo.write({"src/late_user.rs": "pub fn lu() {\n    late::missing();\n}\n"})
    shas.append(repo.commit("c41 a caller of late::missing() while no module late exists (extern placeholder)"))

    repo.write({"src/late.rs": "pub fn other() {}\n"})
    shas.append(repo.commit("c42 add src/late.rs only -> module late is the project's; untouched lu's call re-decides"))

    # -- `#[path]` modules: items keep their file's path-derived ids, code reaches them by the declared name --
    pm_fn = "pub fn pmf() {}\n"
    repo.write({"src/pm/mod.rs": '#[path = "real.rs"]\npub mod logical;\npub mod other;\npub mod user;\n',
                "src/pm/real.rs": pm_fn, "src/pm/other.rs": pm_fn,
                "src/pm/user.rs": "pub fn use_it() {\n    super::logical::pmf();\n}\n"})
    shas.append(repo.commit("c43 pm::user calls super::logical::pmf() -> real.rs's pmf via #[path]"))

    repo.write({"src/pm/user.rs": "pub fn use_it() {\n    super::logical::pmf();\n}\n\n"})
    shas.append(repo.commit("c44 edit user only -> the untouched mod.rs's #[path] still routes the call"))

    repo.write({"src/pm/mod.rs": '#[path = "real2.rs"]\npub mod logical;\npub mod other;\npub mod user;\n',
                "src/pm/real2.rs": pm_fn})
    shas.append(repo.commit("c45 retarget #[path] to real2.rs -> untouched user's call moves to real2"))

    repo.write({"src/pm/mod.rs": "pub mod other;\npub mod user;\n"})
    shas.append(repo.commit("c46 drop the #[path] module -> untouched user's call has no logical module"))

    # -- an alias target reads its own module's imports --
    al_cfg = "pub struct AlCfg;\nimpl AlCfg {\n    pub fn new() -> AlCfg {\n        AlCfg\n    }\n}\n"
    repo.write({"src/al/mod.rs": "pub mod a;\npub mod p;\npub mod user;\npub mod z;\n",
                "src/al/a.rs": al_cfg, "src/al/z.rs": al_cfg,
                "src/al/p.rs": "use super::z::AlCfg;\npub type AlPool = AlCfg;\n",
                "src/al/user.rs": "pub fn mk() {\n    super::p::AlPool::new();\n}\n"})
    shas.append(repo.commit("c47 AlPool = AlCfg under use z::AlCfg -> z's though a's sorts first"))

    repo.write({"src/al/user.rs": "pub fn mk() {\n    super::p::AlPool::new();\n}\n\n"})
    shas.append(repo.commit("c48 edit user only -> the untouched alias seed stub still reads p's import"))

    repo.write({"src/al/p.rs": "use super::a::AlCfg;\npub type AlPool = AlCfg;\n"})
    shas.append(repo.commit("c49 p imports a's AlCfg instead -> untouched user's call moves to a"))

    # -- a retargeted `#[path]` module re-decides a methodless impl and a field typed through it --
    pq_items = "pub trait PqMarker {}\npub struct PqCfg;\n"
    pq_mod = '#[path = "{}"]\npub mod logical;\npub mod holder;\npub mod orphan;\npub mod types;\n'
    repo.write({"src/pq/mod.rs": pq_mod.format("m1.rs"), "src/pq/m1.rs": pq_items, "src/pq/m2.rs": pq_items,
                "src/pq/types.rs": "pub struct PqX;\n",
                "src/pq/orphan.rs": "impl crate::pq::logical::PqMarker for crate::pq::types::PqX {}\n",
                "src/pq/holder.rs": "pub struct PqHolder {\n    pub c: crate::pq::logical::PqCfg,\n}\n"})
    shas.append(repo.commit("c50 orphan impl + field typed through #[path] logical -> m1's trait and struct"))

    repo.write({"src/pq/mod.rs": pq_mod.format("m2.rs")})
    shas.append(repo.commit("c51 retarget logical to m2.rs only -> untouched orphan's IMPLEMENTS and holder's field move"))

    repo.write({"src/pq/mod.rs": pq_mod.format("m1.rs")})
    shas.append(repo.commit("c52 retarget logical back to m1.rs"))

    pq_mod2 = pq_mod.replace("pub mod types;\n", "pub mod types;\npub mod inh;\n")
    repo.write({"src/pq/mod.rs": pq_mod2.format("m1.rs"),
                "src/pq/inh.rs": "impl crate::pq::logical::PqCfg {\n    pub fn pq_f(&self) {}\n}\n"})
    shas.append(repo.commit("c53 inherent impl through #[path] logical -> method on m1's PqCfg"))

    repo.write({"src/pq/mod.rs": pq_mod2.format("m2.rs")})
    shas.append(repo.commit("c54 retarget logical to m2.rs only -> untouched inh's method moves to m2's PqCfg"))

    repo.write({"src/pq/mod.rs": pq_mod2.format("m1.rs")})
    shas.append(repo.commit("c55 retarget logical back to m1.rs"))

    # A parameter named like the field: `self.child` keeps the field's type read where a::FxCfg declares
    # it, the bare `child` its own type read where the method does.
    fx_b2 = fx_b.replace("other: FxChild", "child: FxChild").replace("other.load()", "child.load()")
    repo.write({"src/fx/a.rs": "use super::c::FxChild;\npub struct FxCfg {\n    pub child: FxChild,\n}\n",
                "src/fx/b.rs": fx_b2})
    shas.append(repo.commit("c56 param `child` shadows the field: self.child.load() is c's, child.load() b's"))

    repo.write({"src/fx/b.rs": fx_b2 + "\n"})
    shas.append(repo.commit("c57 edit b only -> the seeded a::FxCfg stub still types self.child, not the param"))

    repo.write({"src/fx/a.rs": "use super::b::FxChild;\npub struct FxCfg {\n    pub child: FxChild,\n}\n"})
    shas.append(repo.commit("c58 a imports b's FxChild -> untouched b's self.child.load() moves to b"))

    return shas


def _build_cpp(repo: GitRepo) -> list[str]:
    """18 valid commits exercising C++'s authored-shared model -- the structural union of C and Java PLUS
    the feature no other authored language has: OUT-OF-LINE method definitions (a method declared in a
    class body in a .hpp, defined `Class::method(){..}` in a separate .cc, so one method node is
    co-authored by two files). Headers use `.hpp` so the C++ ingestor OWNS them (plain `.h` is the C
    ingestor's on this branch), which is what actually exercises the class/method/EXTENDS machinery.

    Key hops: EDIT ONLY the .cc of an existing method (reverse member-owner closure pulls the .hpp);
    ADD A NEW .cc defining a method the .hpp only DECLARED, header untouched (the new-file member-owner
    pull -- graph provenance alone can't find the owner, so a parse-driven pull brings in the owner type's
    whole contributor set); RENAME the .cc (out-of-line DEFINES moves file); plus namespace tier, inline
    method, free-function proto/def split, cross-file EXTENDS, add/delete file, and a docs-only no-op.
    c9-c12: member/constructor calls into a class outside the project (extern placeholders) whose class
    then ENTERS the project in a new header the untouched caller already #includes, loses a member, and
    leaves again. c13-c17: re-bindings no removed id and no direct #include leads to -- a class reached only
    through a TRANSITIVE include gains a member and then leaves the project, a same-named class and free
    function in the caller's own namespace displace the global ones, and a class named through a namespace
    alias enters the project; c18 a free function takes over a `Widget2(1)` constructor call, c19 the same
    through a qualified definition; c20 a class displaces a `Q::f()` namespace-function binding; c21 a
    vexing-parse argument becomes a type; c22 an out-of-line definition alone adds a member; c23 a class
    goes and its out-of-line member becomes a free function; c24-c25 the namespace a qualified definition
    names goes and comes back.
    `test_cpp_member_call_corpus_binds_as_claimed` pins what each hop binds."""
    shas = []

    repo.write({
        "geo.hpp": (
            "#pragma once\n"
            "namespace geo {\n"
            "class Shape {\n"
            "public:\n"
            "  double area() const;\n"            # declared in-class, defined out-of-line in geo.cc
            "  void render() const;\n"            # DECLARATION-ONLY until c6 adds its def in a NEW .cc
            "  int sides() const { return 4; }\n"  # inline-defined in the header
            "};\n"
            "double scale(double x);\n"            # free-function prototype
            "}\n"
        ),
        "geo.cc": (
            '#include "geo.hpp"\n'
            "namespace geo {\n"
            "double Shape::area() const { return scale(3.14); }\n"  # out-of-line def; calls free scale
            "double scale(double x) { return x * 2.0; }\n"          # free-function definition
            "}\n"
        ),
        "main.cc": (
            '#include "geo.hpp"\n'
            "int run() {\n"
            "  geo::Shape s;\n"
            "  return (int) s.area();\n"           # receiver call -> Shape::area
            "}\n"
        ),
    })
    shas.append(repo.commit("c1 base: namespace, out-of-line method, free fn, decl-only render(), cross-file calls"))

    # EDIT ONLY geo.cc: area() now also calls a brand-new free function clamp(). The reverse member-owner
    # closure MUST pull geo.hpp so Shape's node + sides() + the HAS_METHOD(Shape->area) edge survive and
    # the method merges its in-class declaration -- without it, area's containment edge would be diffed away.
    repo.write({
        "geo.cc": (
            '#include "geo.hpp"\n'
            "namespace geo {\n"
            "double clamp(double x) { return x < 0.0 ? 0.0 : x; }\n"
            "double Shape::area() const { return clamp(scale(3.14)); }\n"
            "double scale(double x) { return x * 2.0; }\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c2 edit ONLY geo.cc: area calls new free clamp() (reverse closure pulls geo.hpp)"))

    # add Shape::perimeter -- declared in geo.hpp, defined out-of-line in geo.cc (add_symbol across .hpp/.cc).
    repo.write({
        "geo.hpp": (
            "#pragma once\n"
            "namespace geo {\n"
            "class Shape {\n"
            "public:\n"
            "  double area() const;\n"
            "  double perimeter() const;\n"
            "  void render() const;\n"
            "  int sides() const { return 4; }\n"
            "};\n"
            "double scale(double x);\n"
            "}\n"
        ),
        "geo.cc": (
            '#include "geo.hpp"\n'
            "namespace geo {\n"
            "double clamp(double x) { return x < 0.0 ? 0.0 : x; }\n"
            "double Shape::area() const { return clamp(scale(3.14)); }\n"
            "double Shape::perimeter() const { return 4.0 * scale(1.0); }\n"
            "double scale(double x) { return x * 2.0; }\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c3 add Shape::perimeter (decl in .hpp + out-of-line def in .cc)"))

    # add a new file pair: class Circle : public Shape (cross-file EXTENDS) + its own out-of-line method.
    repo.write({
        "circle.hpp": (
            "#pragma once\n"
            '#include "geo.hpp"\n'
            "namespace geo {\n"
            "class Circle : public Shape {\n"
            "public:\n"
            "  double radius() const;\n"
            "};\n"
            "}\n"
        ),
        "circle.cc": (
            '#include "circle.hpp"\n'
            "namespace geo {\n"
            "double Circle::radius() const { return scale(1.0); }\n"
            "}\n"
        ),
        "main.cc": (
            '#include "geo.hpp"\n'
            '#include "circle.hpp"\n'
            "int run() {\n"
            "  geo::Shape s;\n"
            "  geo::Circle c;\n"
            "  return (int) (s.area() + c.radius());\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c4 add Circle : Shape (cross-file EXTENDS + new file pair)"))

    # delete the Circle file pair; main stops using it (delete_file + removed nodes/edges).
    repo.rm("circle.hpp", "circle.cc")
    repo.write({
        "main.cc": (
            '#include "geo.hpp"\n'
            "int run() {\n"
            "  geo::Shape s;\n"
            "  return (int) s.area();\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c5 delete circle.[hpp/cc]; main stops using Circle"))

    # ADD A NEW .cc defining Shape::render() -- declared in geo.hpp since c1, never defined until now, and
    # geo.hpp is UNCHANGED this commit. The owner type lives in a file with no fresh git change, so only a
    # parse-driven member-owner pull (not graph provenance of the new .cc) can bring geo.hpp into the emit
    # set to merge render's body. Without it, render stays declaration-only -> incremental != full.
    repo.write({
        "render.cc": (
            '#include "geo.hpp"\n'
            "namespace geo {\n"
            "void Shape::render() const { (void) scale(2.0); }\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c6 add render.cc: first out-of-line def for an existing-declared method (header untouched)"))

    # rename geo.cc -> geo_impl.cc: every out-of-line method/free-function DEFINES edge moves to a new file
    # (the program-global node ids are unchanged; the closures pull geo.hpp so each method re-merges).
    repo.mv("geo.cc", "geo_impl.cc")
    shas.append(repo.commit("c7 rename geo.cc->geo_impl.cc (out-of-line DEFINES moves file)"))

    # docs-only: no C++ change at all -> C++ delta must be empty.
    repo.write({"README.md": "# demo\n"})
    shas.append(repo.commit("c8 docs-only (no C++ change)"))

    # Receiver-typed member calls + constructor calls on a class that is NOT in the project yet: each one
    # is an `extern://cpp/<Type>::<member>` placeholder, named as written (qualified, via a using-declaration,
    # and bare inside the namespace).
    repo.write({
        "use.cc": (
            '#include "thing.hpp"\n'
            "using ext::Thing;\n"
            "int use(ext::Thing& r) {\n"
            "  ext::Thing t(1);\n"                    # ctor -> extern ext::Thing::Thing
            "  Thing* p = new Thing(2);\n"
            "  return t.go() + p->go() + r.gone();\n"  # gone() is never defined
            "}\n"
            "namespace ext { int near(Thing& t) { return t.go(); } }\n"
        ),
        # only a `T(..)`-initialized auto local: a call typed by a GUESS, bound once T is a project class
        "guess.cc": '#include "thing.hpp"\nint guess() { auto g = ext::Thing(3); return g.go(); }\n',
    })
    shas.append(repo.commit("c9 calls into a class that isn't in the project -> extern placeholders"))

    # ADD the class in a NEW header -- use.cc is untouched and its #include was dangling, so neither the
    # import closure nor a linkage key finds it: the type-placeholder pull must, so go()/the ctor bind to
    # the real members and gone() (a member Thing lacks) is dropped, exactly as a full recompute does.
    repo.write({
        "thing.hpp": (
            "#pragma once\n"
            "namespace ext {\n"
            "class Thing {\n"
            "public:\n"
            "  Thing(int n);\n"
            "  int go();\n"
            "};\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c10 add thing.hpp: the placeholders' class enters the project"))

    # remove go() from the class -> its callers re-resolve (reverse-dep) to nothing (a member Thing lacks).
    repo.write({
        "thing.hpp": (
            "#pragma once\n"
            "namespace ext {\n"
            "class Thing {\n"
            "public:\n"
            "  Thing(int n);\n"
            "};\n"
            "}\n"
        ),
    })
    shas.append(repo.commit("c11 drop Thing::go"))

    # delete the header -> back to placeholders for every call into Thing.
    repo.rm("thing.hpp")
    shas.append(repo.commit("c12 delete thing.hpp: Thing leaves the project again"))

    # Callers that reach their classes only through a TRANSITIVE #include (so editing the class's header
    # pulls no caller by INCLUDES), plus global names an `app` namespace will shadow and a namespace alias.
    repo.write({
        "ext/widget.hpp": "#pragma once\nnamespace ext {\nclass Widget {\npublic:\n  int spin();\n};\n}\n",
        "ext/all.hpp": '#pragma once\n#include "widget.hpp"\n',
        "wuse.cc": '#include "ext/all.hpp"\nint wuse() { ext::Widget w; return w.spin() + w.later(); }\n',
        "wmiss.cc": '#include "ext/all.hpp"\nint wmiss() { ext::Widget w; return w.never(); }\n',
        "common.hpp": ("#pragma once\nclass Gadget {\npublic:\n  void m();\n};\nvoid helper();\n"
                       "class Widget2 {\npublic:\n  Widget2(int n);\n};\n"
                       "class Widget3 {\npublic:\n  Widget3(int n);\n};\n"),
        # `Widget2(1)` binds the constructor only for want of a function named Widget2 (see c18)
        "app4.cc": '#include "common.hpp"\nnamespace app {\nvoid run4() { Widget2(1); }\n}\n',
        "app.cc": '#include "common.hpp"\nnamespace app {\nvoid run() { Gadget g; g.m(); helper(); }\n}\n',
        # only a local of the global class: no DEPENDS_ON / EXTENDS ties it to ::Gadget -- only its resolution refs
        "app2.cc": '#include "common.hpp"\nnamespace app {\nvoid run2() { Gadget g; g.m(); }\n}\n',
        # a call no project function answers yet: the bare placeholder extern://cpp/helper2
        "app3.cc": "namespace app {\nint run3() { return helper2(); }\n}\n",
        "alias.cc": "namespace al = ext2;\nint al_use() { auto g = al::Gizmo(3); return g.go(); }\n",
        # c19-c21 setups: a constructor call a qualified DEFINITION will take over, a `Q::f()` bound to namespace
        # Q's function, and a vexing-parse construction whose argument isn't a type yet
        "app5.cc": '#include "common.hpp"\nnamespace app {\nvoid run5() { Widget3(1); }\n}\n',
        "qf.hpp": "#pragma once\nnamespace Q {\nvoid f();\n}\n",
        "app6.cc": '#include "qf.hpp"\nnamespace app {\nvoid run6() { Q::f(); }\n}\n',
        "app7.cc": '#include "common.hpp"\nnamespace app {\nvoid run7() { Widget2 w(Arg7); }\n}\n',
        # c22-c23 setups: a class whose new member only an out-of-line definition will add, and a class whose
        # out-of-line member becomes a free function when the class goes
        "gear.hpp": "#pragma once\nclass Gear {\npublic:\n  int spin();\n};\n",
        "guse.cc": '#include "gear.hpp"\nint guse() { Gear g; return g.extra(); }\n',
        "foo8.hpp": "#pragma once\nclass Foo8 {\npublic:\n  void bar8();\n};\n",
        "foo8.cc": '#include "foo8.hpp"\nvoid Foo8::bar8() {}\n',
        "app8.cc": "int run8() { bar8(); return 0; }\n",
        # c24-c25 setup: a namespace-qualified definition whose namespace only another header declares
        "nsz.hpp": "#pragma once\nnamespace zed {\nclass Z1 {};\n}\n",
        "zdef.cc": "void zed::z2() {}\n",
        "zcall.cc": "int zc() { z2(); return 0; }\n",
    })
    shas.append(repo.commit("c13 callers behind a transitive include, global names, an aliased class"))

    # Widget GAINS later(): wuse.cc had no edge for it and isn't a direct includer -- only its DEPENDS_ON on
    # Widget (recorded for the body's receiver type) finds it.
    repo.write({"ext/widget.hpp": (
        "#pragma once\nnamespace ext {\nclass Widget {\npublic:\n  int spin();\n  int later();\n};\n}\n")})
    shas.append(repo.commit("c14 Widget gains a member an untouched caller already calls"))

    # Widget LEAVES: wmiss.cc never bound a Widget member (never() doesn't exist) and doesn't include
    # widget.hpp; its DEPENDS_ON is its only link, and a full ingest now names extern ext::Widget::never.
    repo.rm("ext/widget.hpp")
    shas.append(repo.commit("c15 delete widget.hpp: a class with a member-less caller leaves"))

    # app::Gadget / app::helper appear in a header nobody includes: run() (in namespace app) now prefers
    # them over the global ones it is bound to, though nothing it points at was removed.
    repo.write({"app_gadget.hpp": (
        "#pragma once\nnamespace app {\nclass Gadget {\npublic:\n  void m();\n};\nvoid helper();\nint helper2();\n}\n")})
    shas.append(repo.commit("c16 same-named class + free function in the caller's namespace"))

    # ext2::Gizmo enters the project: `al::Gizmo(3)` was the placeholder extern://cpp/ext2::Gizmo (the alias
    # expanded), which is how the untouched alias.cc is found.
    repo.write({"gizmo.hpp": (
        "#pragma once\nnamespace ext2 {\nclass Gizmo {\npublic:\n  Gizmo(int n);\n  int go();\n};\n}\n")})
    shas.append(repo.commit("c17 a class named through a namespace alias enters the project"))

    # A free function `app::Widget2(int)` appears in a header nobody includes: a full resolve now prefers it
    # over Widget2's constructor for the untouched run4(), though the class didn't change -- only the
    # caller's recorded constructor-call name finds it.
    repo.write({"app_fn.hpp": "#pragma once\nnamespace app {\nvoid Widget2(int n);\n}\n"})
    shas.append(repo.commit("c18 a free function takes over a constructor-bound call"))

    # The same through a QUALIFIED definition `void app::Widget3(int)` (a member def whose owner is no class):
    # the added-function scan must classify it as resolution does to find run5()'s constructor-call name.
    repo.write({"app_fn2.cc": "void app::Widget3(int n) {}\n"})
    shas.append(repo.commit("c19 a qualified free-function definition takes over a constructor-bound call"))

    # A class app::Q appears in a header nobody includes: run6()'s `Q::f()` now names app::Q::f, not the
    # namespace function ::Q::f it is bound to -- only the caller's recorded type name finds it.
    repo.write({"app_q.hpp": "#pragma once\nnamespace app {\nclass Q {\npublic:\n  static void f();\n};\n}\n"})
    shas.append(repo.commit("c20 a class displaces a qualified free-function binding"))

    # Arg7 becomes a type: `Widget2 w(Arg7);` now declares a function, so run7() constructs nothing.
    repo.write({"arg7.hpp": "#pragma once\nclass Arg7 {};\n"})
    shas.append(repo.commit("c21 a vexing-parse argument becomes a type"))

    # Gear GROWS through an out-of-line definition alone (gear.hpp untouched): guse()'s `g.extra()` now binds.
    repo.write({"gear_extra.cc": '#include "gear.hpp"\nint Gear::extra() { return 1; }\n'})
    shas.append(repo.commit("c22 an out-of-line definition adds a member an untouched caller calls"))

    # Foo8 leaves: `void Foo8::bar8() {}` is now namespace Foo8's free function, and run8()'s bare `bar8()`
    # binds it -- the owner check must not see the class the removed header held.
    repo.rm("foo8.hpp")
    shas.append(repo.commit("c23 a class goes; its out-of-line member becomes a free function"))

    # namespace zed goes: the untouched `void zed::z2() {}` now lives where it is written (the global namespace)
    repo.rm("nsz.hpp")
    shas.append(repo.commit("c24 the namespace a qualified definition names goes"))

    # ...and comes back: z2 is zed's again
    repo.write({"nsz.hpp": "#pragma once\nnamespace zed {\nclass Z1 {};\n}\n"})
    shas.append(repo.commit("c25 the namespace a qualified definition names appears"))

    # (Appended after the receiver-typing hops so their indices -- test_cpp_member_call_corpus_binds_as_claimed --
    # stay put.) call-site `lines` (#950): geo_impl.cc grows two leading lines so every out-of-line method's call
    # line shifts while geo.hpp is UNTOUCHED (the lines must follow the .cc body, not the header), and two
    # .cc files define the same free function `twice` (no single body -> its CALLS carry no lines).
    repo.write({
        "geo_impl.cc": (
            '#include "geo.hpp"\n'
            "// shifted\n"
            "\n"
            "namespace geo {\n"
            "double clamp(double x) { return x < 0.0 ? 0.0 : x; }\n"
            "double Shape::area() const {\n  return clamp(\n    scale(3.14));\n}\n"
            "double Shape::perimeter() const { return 4.0 * scale(1.0); }\n"
            "double scale(double x) { return x * 2.0; }\n"
            "}\n"
        ),
        "twice_a.cc": '#include "geo.hpp"\nnamespace geo { double twice(double x) { return scale(x); } }\n',
        "twice_b.cc": '#include "geo.hpp"\nnamespace geo { double twice(double x) {\n  return scale(x);\n} }\n',
    })
    shas.append(repo.commit("c26 geo_impl.cc call lines shift (header untouched); twice defined in two .cc (no lines)"))

    # a SECOND .cc defining Shape::perimeter (whose perimeter->scale edge already carries lines) arrives in a
    # LATER commit than the first definer: the edge must lose its lines (explicit None, see above).
    repo.write({"perim2.cc": '#include "geo.hpp"\nnamespace geo {\ndouble Shape::perimeter() const { return scale(2.0); }\n}\n'})
    shas.append(repo.commit("c27 second .cc defines Shape::perimeter (already-lined caller) -> edges lose lines"))

    # an INLINE method body in two headers (`W::go()` in w_a.hpp, then a second copy in a new w_b.hpp): two type
    # entries for one W, each merging its own one body -- the method id has two bodies, so no lines.
    w = '#pragma once\n#include "geo.hpp"\nnamespace geo {\nclass W {\n public:\n{pad}  double go() const { return scale(1.0); }\n};\n}\n'
    repo.write({"w_a.hpp": w.replace("{pad}", "")})
    shas.append(repo.commit("c28 w_a.hpp: inline W::go (one body -> lined)"))

    repo.write({"w_b.hpp": w.replace("{pad}", "\n")})
    shas.append(repo.commit("c29 w_b.hpp: a second inline W::go body -> its CALLS lose lines"))


    return shas


def _build_lean(repo: GitRepo) -> list[str]:
    """Lean binds names globally (namespaces, `open`s, a dotted declaration's own prefix), so beyond the shared
    matrix the corpus changes a DEFINING file while the file whose binding moves (App.lean) stays untouched --
    the cases no edge leads a resync to, one mechanism per hop so none masks another: a field making
    `Box.extra` resolve (c2), a module appearing for an existing `import` (c4), new names -- one shadowing an
    `open`ed binding, one resolving a dangling reference (c5), a def turning theorem (c8), a name two files
    declare losing its first declarer (c11), and a lakefile renaming an untouched file's module (c12: the
    resync must fall back to a full recompute; c13 edits it, which must not make it a module), then a shared
    name gaining an earlier (c15) and a later (c18) declarer, the winning type dropping a member (c16), and a
    module dropping an import an untouched importer relied on (c17); then a binding through a non-winning
    declarer (c19), a deleted module hiding names from a transitive importer (c20), an existing name gaining a
    declarer an unresolved user can see (c22), a new module exposing names two imports up (c24), a
    non-winning declarer's own members surviving a caller-only resync (c26) and changing (c27), a module
    dropping a name others still declare (c28), a name written through a renaming open whose target
    appears (c30), and two Lake projects' same-named modules each keeping their own private declaration,
    also when bound again untouched (c31-c33)."""
    shas = []
    lib = ("namespace Lib\n\nprivate def secret (n : Nat) : Nat := n\n\n"
           "def helper (n : Nat) : Nat := secret n + 1\n\nstructure Box where\n  val : Nat\n{extra}\nend Lib\n{tail}")
    app = ("import Lib\nimport Extra\n{imports}\nopen Lib\n\n"
           "def run (n : Nat) : Nat := {run}\n\n"
           "def get (n : Nat) : Nat := Box.extra n\n\n"
           "def Foo.go (n : Nat) : Nat := helper n\n\n"
           "theorem run_pos (n : Nat) : 0 < run n + 1 := by simp [run, later]\n")
    extra = "  extra : Nat\n"
    repo.write({
        "Lib.lean": lib.format(extra="", tail=""),
        "App.lean": app.format(imports="", run="helper n"),
    })
    shas.append(repo.commit("c1 base: run->Lib.helper via open; Box.extra, later and module Extra unresolved"))

    repo.write({"Lib.lean": lib.format(extra=extra, tail="")})
    shas.append(repo.commit("c2 Lib only: Box gains extra, so App.get's Box.extra binds Box"))

    repo.write({
        "Util.lean": "import Lib\n\nnamespace Util\n\ndef twice (n : Nat) : Nat := Lib.helper (Lib.helper n)\n\nend Util\n",
        "Spec.lean": "theorem Util.twice.ok : True := trivial\n",
        "App.lean": app.format(imports="import Util\n", run="Util.twice n"),
    })
    shas.append(repo.commit("c3 add Util.lean (+ Spec.lean's Util.twice.ok); run retargets helper -> Util.twice"))

    repo.write({"Extra.lean": "def Extra.unused : Nat := 0\n"})
    shas.append(repo.commit("c4 add Extra.lean: App's `import Extra` resolves"))

    repo.write({
        "Extra.lean": "def Extra.unused : Nat := 0\n\ndef Foo.helper (n : Nat) : Nat := n\n",
        "Lib.lean": lib.format(extra=extra, tail="\ndef Lib.later : Nat := 0\n"),
    })
    shas.append(repo.commit("c5 new names: Foo.helper shadows Lib.helper in Foo.go; later resolves in run_pos"))

    repo.rm("Util.lean")
    shas.append(repo.commit("c6 delete Util.lean: run's call goes; Util.twice.ok (a name under it) stays"))

    repo.mv("Lib.lean", "Core/Lib.lean")
    # App also imports `Core.Lib` (the template keeps `import Lib`, which c12's lakefile makes resolve again):
    # a module sees only what it imports, as in Lean
    repo.write({"App.lean": app.format(imports="import Util\nimport Core.Lib\n", run="Util.twice n")})
    shas.append(repo.commit("c7 rename Lib.lean -> Core/Lib.lean: module Lib -> Core.Lib, private id moves"))

    later_thm = "\ntheorem Lib.later : True := trivial\n"
    repo.write({"Core/Lib.lean": lib.format(extra=extra, tail=later_thm)})
    shas.append(repo.commit("c8 later turns def -> theorem (App untouched)"))

    repo.write({
        "Core/Lib.lean": lib.format(extra=extra, tail=later_thm + "\ndef Shared.x : Nat := Lib.helper 1\n"),
        "Extra.lean": "def Extra.unused : Nat := 0\n\ndef Foo.helper (n : Nat) : Nat := n\n\ndef Shared.x : Nat := 2\n",
    })
    shas.append(repo.commit("c9 two files declare Shared.x (Core/Lib.lean, first by path, wins)"))

    repo.write({"README.md": "# demo\n"})  # docs-only: no Lean change -> empty delta (noop coverage)
    shas.append(repo.commit("c10 docs-only (no Lean change)"))

    repo.write({"Core/Lib.lean": lib.format(extra=extra, tail=later_thm)})
    shas.append(repo.commit("c11 Shared.x loses its first declarer: Extra.lean's becomes the node"))

    repo.write({"Core/lakefile.lean": "import Lake\nopen Lake DSL\n\npackage core\n\nlean_lib Lib\n"})
    shas.append(repo.commit("c12 add Core/lakefile.lean: untouched Core/Lib.lean's module Core.Lib -> Lib (full)"))

    repo.write({"Core/lakefile.lean": "import Lake\nopen Lake DSL\n\npackage core\n\n@[default_target]\nlean_lib Lib\n"})
    shas.append(repo.commit("c13 edit the lakefile, same roots: incremental, and still not a module"))

    # Declarer order, winner members and import visibility -- each changed in a file the binding user
    # (Use.lean / Top.lean) doesn't touch.
    repo.write({
        "Zed.lean": "def Shared.y : Nat := 1\n\nstructure Shared.S where\n  a : Nat\n",
        "Use.lean": "import Zed\nimport Aaa\n\ndef useY : Nat := Shared.y\n\ndef useA := Shared.S.a\n",
        "Mid.lean": "import Zed\n\ndef mid : Nat := 0\n",
        "Top.lean": "import Mid\n\ndef topY : Nat := Shared.y\n",
    })
    shas.append(repo.commit("c14 Zed declares Shared.y / Shared.S; Top sees Zed through Mid"))

    repo.write({"Aaa.lean": "def Shared.y : Nat := 2\n\nstructure Shared.S where\n  a : Nat\n"})
    shas.append(repo.commit("c15 Aaa (earlier by path) also declares Shared.y / Shared.S: it becomes the winner"))

    repo.write({"Aaa.lean": "def Shared.y : Nat := 2\n\nstructure Shared.S where\n  b : Nat\n"})
    shas.append(repo.commit("c16 the winning Shared.S drops field a: Use's Shared.S.a stops binding"))

    repo.write({"Mid.lean": "def mid : Nat := 0\n"})
    shas.append(repo.commit("c17 Mid drops `import Zed`: Top no longer sees Shared.y"))

    repo.write({"Zzz.lean": "/-- the last declarer by path -/\ndef Shared.y : Nat := 3\n"})
    shas.append(repo.commit("c18 Zzz (last by path) also declares Shared.y: Aaa stays the node's declarer"))

    repo.write({"Mid.lean": "import Zed\n\ndef mid : Nat := 0\n"})
    shas.append(repo.commit("c19 Mid re-imports Zed: Top binds Shared.y through Zed, a NON-winning declarer"))

    repo.rm("Mid.lean")
    shas.append(repo.commit("c20 delete Mid: Top (untouched) no longer sees Zed's Shared.y"))

    repo.write({"Bee.lean": "def filler : Nat := 0\n", "Only.lean": "import Bee\n\ndef onlyY : Nat := Shared.y\n"})
    shas.append(repo.commit("c21 Only sees only Bee, which doesn't declare Shared.y: unresolved"))

    repo.write({"Bee.lean": "def filler : Nat := 0\n\ndef Shared.y : Nat := 4\n"})
    shas.append(repo.commit("c22 Bee declares the EXISTING Shared.y: Only (untouched) now binds it"))

    repo.write({"Q.lean": "def Shared.q : Nat := 0\n", "Low.lean": "import Bridge\n\ndef low : Nat := 0\n",
                "Hi.lean": "import Low\n\ndef hiQ : Nat := Shared.q\n"})
    shas.append(repo.commit("c23 Hi -> Low -> (missing) Bridge: Shared.q in Q unseen"))

    repo.write({"Bridge.lean": "import Q\n"})
    shas.append(repo.commit("c24 add Bridge (imports Q): Hi, two imports up and untouched, now sees Shared.q"))

    zonly = "import Zed\n\ndef zA := Shared.S.a\n\ndef zC := Shared.S.c\n{extra}"
    repo.write({"Zonly.lean": zonly.format(extra="")})
    shas.append(repo.commit("c25 Zonly sees only Zed: Shared.S.a binds through Zed's own S (Aaa's has b)"))

    repo.write({"Zonly.lean": zonly.format(extra="\ndef zz : Nat := 0\n")})
    shas.append(repo.commit("c26 a caller-only edit of Zonly: Zed's S keeps its own members on resync"))

    repo.write({"Zed.lean": "def Shared.y : Nat := 1\n\nstructure Shared.S where\n  a : Nat\n  c : Nat\n"})
    shas.append(repo.commit("c27 Zed (a non-winning declarer) adds S.c: Zonly's zC (untouched) binds"))

    repo.write({"Aaa.lean": "def Shared.y : Nat := 20\n\nstructure Shared.S where\n  b : Nat\n",
                "Bee.lean": "def filler : Nat := 0\n"})
    shas.append(repo.commit("c28 Bee stops declaring Shared.y (Aaa edits it): Only (sees only Bee) unbinds"))

    repo.write({"RenLib.lean": "def N2.other : Nat := 0\n",
                "RenUse.lean": "import RenLib\n\nopen N2 renaming x \u2192 y\n\ndef useRen : Nat := y\n"})
    shas.append(repo.commit("c29 RenUse writes `y`, renamed from N2.x, which doesn't exist yet: unresolved"))

    repo.write({"RenLib.lean": "def N2.other : Nat := 0\n\ndef N2.x : Nat := 1\n"})
    shas.append(repo.commit("c30 RenLib adds N2.x: RenUse's renamed `y` (untouched) binds it"))

    # A Lake project (Core/, which has a lakefile) and the repository root (outside any Lake project) each
    # with a module `Main` and its own private
    # `helper`: Lean keeps them apart, so the graph must too (#974). Core/Main also names `Dep.later`,
    # which its import Dep doesn't declare yet; c32 adds it, so untouched Core/Main is bound again and its
    # helper must come back from the graph with its project; c33 drops that helper.
    core_main = "import Dep\n\nprivate def helper : Nat := 2\n\ndef goCore : Nat := helper + Dep.later\n"
    repo.write({"Main.lean": "private def helper : Nat := 1\n\ndef goTop : Nat := helper\n",
                "Core/Main.lean": core_main,
                "Core/Dep.lean": "def Dep.now : Nat := 0\n"})
    shas.append(repo.commit("c31 Main and Core/Main each declare a private helper: two nodes, each called by its own"))

    repo.write({"Core/Dep.lean": "def Dep.now : Nat := 0\n\ndef Dep.later : Nat := 1\n"})
    shas.append(repo.commit("c32 Dep gains Dep.later: untouched Core/Main, bound again, keeps its own helper"))

    repo.write({"Core/Main.lean": "import Dep\n\ndef goCore : Nat := 2 + Dep.later\n"})
    shas.append(repo.commit("c33 Core/Main drops its helper: the root project's helper and its caller stay"))

    # Imports are per Lake project: only Core/Main imports Dep, so the root project's Main (same module
    # name, no imports) must not see Dep.later -- in a full ingest, or a resync re-reading it (#979).
    top_main = "private def helper : Nat := 1\n\ndef goTop : Nat := helper\n\ndef topLater : Nat := Dep.later\n{x}"
    repo.write({"Main.lean": top_main.format(x="")})
    shas.append(repo.commit("c34 the root Main writes Dep.later but doesn't import Dep: no edge"))

    repo.write({"Main.lean": top_main.format(x="\ndef more : Nat := 0\n")})
    shas.append(repo.commit("c35 a caller-only edit of the root Main: still not bound through Core/Main's imports"))

    # A per-FILE import change the module-level check can't see: the root Main already imports B, so when
    # Core/Main switches A -> B the shared Module node's imports look unchanged. Core/Top (untouched, imports
    # Core/Main) must flip from AA.v to BB.v (#982).
    repo.write({"Core/A.lean": "def AA.v : Nat := 0\n", "Core/B.lean": "def BB.v : Nat := 0\n",
                "Core/Main.lean": "import A\n\ndef goCore : Nat := 2\n",
                "Core/Top.lean": "import Main\n\ndef topA : Nat := AA.v\n\ndef topB : Nat := BB.v\n",
                "Main.lean": "import B\n\nprivate def helper : Nat := 1\n\ndef goTop : Nat := helper\n"})
    shas.append(repo.commit("c36 Core/Main imports A (Core/Top sees AA.v); the root Main imports B"))

    repo.write({"Core/Main.lean": "import B\n\ndef goCore : Nat := 2\n"})
    shas.append(repo.commit("c37 Core/Main switches A -> B: untouched Core/Top now sees BB.v, not AA.v"))

    return shas


_CORPORA = {
    "python": (_build_python, "diff_py"),
    "typescript": (_build_typescript, "diff_ts"),
    "bash": (_build_bash, "diff_bash"),
    "tcl": (_build_tcl, "diff_tcl"),
    "c": (_build_c, "diff_c"),
    "cpp": (_build_cpp, "diff_cpp"),
    "go": (_build_go, "diff_go"),
    "java": (_build_java, "diff_java"),
    "rust": (_build_rust, "diff_rust"),
    "lean": (_build_lean, "diff_lean"),
}


@pytest.fixture(params=sorted(_CORPORA))
def corpus(request, tmp_path):
    lang = request.param
    builder, project = _CORPORA[lang]
    repo = GitRepo.init(tmp_path / "repo")
    shas = builder(repo)
    return lang, repo, shas, tmp_path / "cache", project


# ── the oracle, three ways ─────────────────────────────────────────────────────────────
def test_forward_walk_matches_full(corpus, falkordb_connection):
    """Advance c1→c2→…→cN; every hop's delta must equal a full ingest at that commit AND the corpus
    must exercise every delta SHAPE. The equality oracle alone can pass *vacuously* on a lazy corpus
    (e.g. one that never removes a node); these assertions make the gate meaningful -- a corpus that
    doesn't add, remove, retarget, and no-op isn't comprehensive enough to certify a language."""
    lang, repo, shas, cache, project = corpus
    reports = walk_and_assert(falkordb_connection, repo, cache, shas, project=project, label=f"{lang} forward")

    hops = [lang_report(r, lang) for r in reports[1:]]  # skip the cold c1 (full) ingest
    results = [h.result for h in hops if h is not None and h.result is not None]
    assert results, f"{lang}: language produced no per-hop result"
    assert any(r.nodes_added for r in results), f"{lang}: no hop ADDED a node (add symbol / add file)"
    assert any(r.nodes_removed for r in results), f"{lang}: no hop REMOVED a node (remove symbol / delete file)"
    assert any(r.edges_added for r in results), f"{lang}: no hop ADDED an edge (new / newly-resolved call)"
    assert any(r.edges_removed for r in results), f"{lang}: no hop REMOVED an edge (retarget / removed call)"
    # (The docs-only NO-OP hop is validated directly by walk_and_assert's equality check at that
    # commit -- its "empty" delta still re-stamps the Project node's commit_sha, so it isn't an
    # all-zero *stat*, hence no separate stat assertion for it.)
    # The delta path was actually taken (a cached file == it wasn't reparsed). At minimum the
    # docs-only hop caches every file; a real delta hop caches all-but-the-blast-radius.
    assert any(r.files_cached for r in results), f"{lang}: no hop cached a file -- delta path not exercised"


def test_backward_and_leap_walk_matches_full(corpus, falkordb_connection):
    """Backward jumps, long leaps and repeats — where stale-residue bugs hide. Full-ingest
    oracles are cached per commit inside walk_and_assert, so revisits are cheap and the walk
    can be long: 11 transitions over 6 distinct commits, including big leaps (c1→c6, c6→c2,
    c6→c4), a rename boundary in both directions (…→c5→…), and repeated commits."""
    lang, repo, shas, cache, project = corpus
    # indices bounded by 5 so the same walk is valid across all corpora (all now have ≥7 commits).
    idx = [0, 2, 0, 5, 1, 5, 3, 4, 1, 5, 0]  # c1,c3,c1,c6,c2,c6,c4,c5,c2,c6,c1
    refs = [shas[i] for i in idx]
    walk_and_assert(falkordb_connection, repo, cache, refs, project=project, label=f"{lang} adversarial")


def test_authored_delete_keeps_a_dotted_prefix_sibling(tmp_path, falkordb_connection):
    """Deleting `foo.c` must not delete `foo.c.test.c`, whose File id continues `foo.c`'s past the
    child separator (the authored engine's delete honours the present-scope longest-prefix rule)."""
    repo = GitRepo.init(tmp_path / "repo")
    repo.write({
        "foo.c": "static int s(void) { return 1; }\nint f(void) { return s(); }\n",
        "foo.c.test.c": "static int t(void) { return 2; }\nint g(void) { return t(); }\n",
    })
    c1 = repo.commit("c1 foo.c + its dotted-prefix sibling")
    repo.rm("foo.c")
    c2 = repo.commit("c2 delete foo.c")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [c1, c2], project="diff_c_dotted",
                    label="c dotted sibling")


def test_cpp_member_call_corpus_binds_as_claimed(tmp_path, falkordb_connection):
    """The c9-c25 hops are only a meaningful incremental==full check if a full ingest binds what each hop
    claims; an implementation that drops every receiver-typed edge would otherwise pass vacuously."""
    from auryn.core.graph_client import GraphWriter

    from ._helpers import drop, fresh_graph, ingest_repo

    repo = GitRepo.init(tmp_path / "repo")
    shas = _build_cpp(repo)
    expected = {  # commit index -> (caller id fragment, callee id) pairs that must / must not be CALLS edges
        8: ({("func.use(", "extern://cpp/ext::Thing::go"), ("func.use(", "extern://cpp/ext::Thing::Thing"),
             ("func.use(", "extern://cpp/ext::Thing::gone"), ("func.near(", "extern://cpp/ext::Thing::go")}, set()),
        9: ({("func.use(", "ext.class.thing.method.go()"), ("func.use(", "ext.class.thing.method.thing(int)"),
             ("func.guess(", "ext.class.thing.method.go()")}, {("func.use(", "extern://cpp/ext::Thing::gone")}),
        10: (set(), {("func.use(", "ext.class.thing.method.go()"), ("func.guess(", "ext.class.thing.method.go()")}),
        11: ({("func.use(", "extern://cpp/ext::Thing::go"), ("func.use(", "extern://cpp/ext::Thing::Thing")}, set()),
        12: ({("func.wuse(", "ext.class.widget.method.spin()"), ("app.func.run(", "diff_cpp.class.gadget.method.m()"),
              ("app.func.run(", "diff_cpp.func.helper()"), ("func.al_use(", "extern://cpp/ext2::Gizmo"),
              ("app.func.run2(", "diff_cpp.class.gadget.method.m()"), ("app.func.run3(", "extern://cpp/helper2")},
             {("func.wuse(", "ext.class.widget.method.later()")}),
        13: ({("func.wuse(", "ext.class.widget.method.later()")}, set()),
        14: ({("func.wmiss(", "extern://cpp/ext::Widget::never")}, set()),
        15: ({("app.func.run(", "namespace/app.class.gadget.method.m()"),
              ("app.func.run(", "namespace/app.func.helper()"),
              ("app.func.run2(", "namespace/app.class.gadget.method.m()"),
              ("app.func.run3(", "namespace/app.func.helper2()")},
             {("app.func.run(", "diff_cpp.class.gadget.method.m()"),
              ("app.func.run2(", "diff_cpp.class.gadget.method.m()")}),
        16: ({("func.al_use(", "ext2.class.gizmo.method.gizmo(int)"), ("func.al_use(", "ext2.class.gizmo.method.go()"),
              ("app.func.run4(", "diff_cpp.class.widget2.method.widget2(int)")},
             set()),
        17: ({("app.func.run4(", "namespace/app.func.widget2(int)"),
              ("app.func.run5(", "diff_cpp.class.widget3.method.widget3(int)"),
              ("app.func.run6(", "namespace/q.func.f()"),
              ("app.func.run7(", "diff_cpp.class.widget2.method.widget2(int)")},
             {("app.func.run4(", "diff_cpp.class.widget2.method.widget2(int)")}),
        18: ({("app.func.run5(", "diff_cpp/namespace/app.func.widget3(int)")},
             {("app.func.run5(", "diff_cpp.class.widget3.method.widget3(int)")}),
        19: ({("app.func.run6(", "namespace/app.class.q.method.f()")}, {("app.func.run6(", "namespace/q.func.f()")}),
        20: (set(),
             {("app.func.run7(", "diff_cpp.class.widget2.method.widget2(int)"), ("func.guse(", "class.gear.method.extra()")}),
        21: ({("func.guse(", "diff_cpp.class.gear.method.extra()")}, set()),
        22: ({("func.run8(", "diff_cpp.func.bar8()"), ("func.zc(", "diff_cpp/namespace/zed.func.z2()")},
             {("func.run8(", "extern://cpp/bar8")}),
        23: ({("func.zc(", "diff_cpp.func.z2()")}, set()),
        24: ({("func.zc(", "diff_cpp/namespace/zed.func.z2()")}, set()),
    }
    for i, (present, absent) in expected.items():
        g = fresh_graph(falkordb_connection, "cpp_claims")
        try:
            ingest_repo(GraphWriter(g), repo, shas[i], tmp_path / "cache", "diff_cpp")
            calls = {(str(a), str(b)) for a, b in g.ro_query(
                "MATCH (a)-[:CALLS]->(b) RETURN a.id, b.id").result_set}
        finally:
            drop(g)

        def has(frag: str, callee: str) -> bool:
            return any(frag in a and b.endswith(callee) for a, b in calls)

        missing = [pair for pair in present if not has(*pair)]
        unexpected = [pair for pair in absent if has(*pair)]
        assert not missing and not unexpected, f"c{i + 1}: missing {missing}, unexpected {unexpected}\n{sorted(calls)}"


def test_lean_corpus_binds_as_claimed(tmp_path, falkordb_connection):
    """Each Lean hop is only a meaningful incremental==full check if a full ingest binds what it claims -- a
    resolver that bound nothing would pass the oracle vacuously."""
    from auryn.core.graph_client import GraphWriter

    from ._helpers import drop, fresh_graph, ingest_repo

    repo = GitRepo.init(tmp_path / "repo")
    shas = _build_lean(repo)
    p = "lean://diff_lean/"
    expected = {  # commit index -> facts that must / must not hold: (rel, from id, to id, lines or None)
        0: ({("CALLS", "decl/run", "decl/Lib.helper", None)},
            {("DEPENDS_ON", "decl/get", "decl/Lib.Box", None), ("CALLS", "decl/run_pos", "decl/Lib.later", None),
             ("IMPORTS", "module/App", "module/Extra", None)}),
        1: ({("DEPENDS_ON", "decl/get", "decl/Lib.Box", (8,))}, set()),
        2: ({("CALLS", "decl/run", "decl/Util.twice", None), ("IMPORTS", "module/App", "module/Util", None)},
            {("CALLS", "decl/run", "decl/Lib.helper", None)}),
        3: ({("IMPORTS", "module/App", "module/Extra", None), ("CALLS", "decl/Foo.go", "decl/Lib.helper", None)},
            {("CALLS", "decl/run_pos", "decl/Lib.later", None)}),
        4: ({("CALLS", "decl/Foo.go", "decl/Foo.helper", None), ("CALLS", "decl/run_pos", "decl/Lib.later", None)},
            {("CALLS", "decl/Foo.go", "decl/Lib.helper", None)}),
        5: (set(), {("CALLS", "decl/run", "decl/Util.twice", None)}),
        6: ({("CALLS", "decl/Lib.helper", "decl/Core.Lib/private/Lib.secret", None)}, set()),
        7: ({("CALLS", "decl/run_pos", "decl/Lib.later", None)}, set()),
        8: ({("CALLS", "decl/Shared.x", "decl/Lib.helper", None)}, set()),
        10: (set(), {("CALLS", "decl/Shared.x", "decl/Lib.helper", None)}),
        11: (set(), set()),
        12: (set(), set()),
        13: ({("CALLS", "decl/useY", "decl/Shared.y", None), ("CALLS", "decl/topY", "decl/Shared.y", None),
              ("DEPENDS_ON", "decl/useA", "decl/Shared.S", None)}, set()),
        14: ({("CALLS", "decl/useY", "decl/Shared.y", None), ("DEPENDS_ON", "decl/useA", "decl/Shared.S", None)},
             set()),
        15: ({("CALLS", "decl/useY", "decl/Shared.y", None)}, {("DEPENDS_ON", "decl/useA", "decl/Shared.S", None)}),
        16: (set(), {("CALLS", "decl/topY", "decl/Shared.y", None)}),
        17: ({("CALLS", "decl/useY", "decl/Shared.y", None)}, set()),
        18: ({("CALLS", "decl/topY", "decl/Shared.y", None)}, set()),
        19: (set(), {("CALLS", "decl/topY", "decl/Shared.y", None)}),
        20: (set(), {("CALLS", "decl/onlyY", "decl/Shared.y", None)}),
        21: ({("CALLS", "decl/onlyY", "decl/Shared.y", None)}, set()),
        22: (set(), {("CALLS", "decl/hiQ", "decl/Shared.q", None)}),
        23: ({("CALLS", "decl/hiQ", "decl/Shared.q", None)}, set()),
        24: ({("DEPENDS_ON", "decl/zA", "decl/Shared.S", None)}, {("DEPENDS_ON", "decl/zC", "decl/Shared.S", None)}),
        25: ({("DEPENDS_ON", "decl/zA", "decl/Shared.S", None)}, set()),
        26: ({("DEPENDS_ON", "decl/zC", "decl/Shared.S", None)}, set()),
        27: (set(), {("CALLS", "decl/onlyY", "decl/Shared.y", None)}),
        28: (set(), {("CALLS", "decl/useRen", "decl/N2.x", None)}),
        29: ({("CALLS", "decl/useRen", "decl/N2.x", None)}, set()),
        30: ({("CALLS", "decl/goTop", "decl/Main/private/helper", None),
              ("CALLS", "decl/goCore", "decl/Core::Main/private/helper", None)},
             {("CALLS", "decl/goCore", "decl/Main/private/helper", None)}),
        31: ({("CALLS", "decl/goTop", "decl/Main/private/helper", None),
              ("CALLS", "decl/goCore", "decl/Core::Main/private/helper", None),
              ("CALLS", "decl/goCore", "decl/Dep.later", None)},
             {("CALLS", "decl/goCore", "decl/Main/private/helper", None)}),
        32: ({("CALLS", "decl/goTop", "decl/Main/private/helper", None),
              ("CALLS", "decl/goCore", "decl/Dep.later", None)},
             {("CALLS", "decl/goCore", "decl/Core::Main/private/helper", None),
              ("CALLS", "decl/goCore", "decl/Main/private/helper", None)}),
        33: ({("CALLS", "decl/goCore", "decl/Dep.later", None)}, {("CALLS", "decl/topLater", "decl/Dep.later", None)}),
        34: (set(), {("CALLS", "decl/topLater", "decl/Dep.later", None)}),
        35: ({("CALLS", "decl/topA", "decl/AA.v", None)}, {("CALLS", "decl/topB", "decl/BB.v", None)}),
        36: ({("CALLS", "decl/topB", "decl/BB.v", None)}, {("CALLS", "decl/topA", "decl/AA.v", None)}),
    }
    for i, (present, absent) in expected.items():
        g = fresh_graph(falkordb_connection, "lean_claims")
        try:
            ingest_repo(GraphWriter(g), repo, shas[i], tmp_path / "cache", "diff_lean")
            edges = {(str(r), str(a), str(b)): ln for r, a, b, ln in g.ro_query(
                "MATCH (a)-[r]->(b) RETURN type(r), a.id, b.id, r.lines").result_set}
            nodes = dict(g.ro_query("MATCH (n) WHERE n.id STARTS WITH $p RETURN n.id, labels(n)", {"p": p}).result_set)
        finally:
            drop(g)

        def holds(rel: str, a: str, b: str, lines) -> bool:
            got = edges.get((rel, p + a, p + b), False)
            return got is not False and (lines is None or tuple(got or ()) == lines)

        missing = [f for f in present if not holds(*f)]
        unexpected = [f for f in absent if holds(*f)]
        assert not missing and not unexpected, f"c{i + 1}: missing {missing}, unexpected {unexpected}\n{edges}"
        if i == 4:  # the `Foo` namespace is declared by two files, the namespace chain hangs off the Project
            assert ("HAS_NAMESPACE", "lean://diff_lean", p + "ns/Foo") in edges
            assert ("HAS_FUNCTION", p + "ns/Foo", p + "decl/Foo.helper") in edges
            assert ("DEFINES", p + "file/Extra.lean", p + "ns/Foo") in edges
            assert ("DEFINES", p + "file/App.lean", p + "ns/Foo") in edges
        if i == 5:
            assert p + "decl/Util.twice.ok" in nodes and p + "decl/Util.twice" not in nodes
        if i in (14, 17):  # the first declarer by path supplies a shared name's properties
            g2 = fresh_graph(falkordb_connection, "lean_claims")
            try:
                ingest_repo(GraphWriter(g2), repo, shas[i], tmp_path / "cache", "diff_lean")
                fp = g2.ro_query("MATCH (n {id: $id}) RETURN n.file_path", {"id": p + "decl/Shared.y"}).result_set
            finally:
                drop(g2)
            assert fp == [["Aaa.lean"]]
        if i == 7:
            assert "Theorem" in nodes[p + "decl/Lib.later"]
        if i == 8:  # both declarers DEFINE the shared node; the first by path supplies it
            assert ("DEFINES", p + "file/Core/Lib.lean", p + "decl/Shared.x") in edges
            assert ("DEFINES", p + "file/Extra.lean", p + "decl/Shared.x") in edges
        if i in (11, 12):
            assert p + "module/Lib" in nodes and p + "module/Core.Lib" not in nodes
            assert not any("lakefile" in n for n in nodes)


def test_delta_languages_are_gated():
    """The gate's teeth: any registered language that ships an `incremental` engine module (i.e. has
    delta-sync support) MUST have a corpus here. Fails loudly if delta support is added to a language
    without adding it to this gate -- so coverage can never silently lag the feature."""
    import importlib.util

    from auryn.core.ingest import discover_git_languages

    gated = set(_CORPORA)
    delta_capable = []
    for name in discover_git_languages():
        try:
            has_incremental = importlib.util.find_spec(f"auryn.ingestors.{name}.incremental") is not None
        except (ImportError, ValueError):
            has_incremental = False
        if has_incremental:
            delta_capable.append(name)
    ungated = sorted(set(delta_capable) - gated)
    assert not ungated, (
        f"languages with an incremental engine but NO delta-sync gate corpus: {ungated}. "
        f"Add a _build_<lang> corpus (covering the full change-type matrix) to _CORPORA."
    )
    # Sanity: the known-gated set is actually present (guards a typo/regression in _CORPORA).
    assert {"python", "typescript", "bash", "c", "go"} <= gated


def test_http_callers_own_calls_api_in_delta():
    """A delta language whose schema declares CALLS_API (an outbound HTTP call, ADR 0006) must list it
    among its spec's `lateral_rels`, so a file that drops a call diffs the edge away just as a full
    recompute does (graph_client._edge_fingerprint_query). Without it a call removed in a delta resync
    stays in the graph and keeps tracing to its handler -- a gap the corpora above only catch for the
    languages whose corpus makes an HTTP call."""
    import importlib
    import importlib.util

    from auryn.core.incremental_scoped import ScopedSpec
    from auryn.core.ingest import discover_git_languages

    callers = []
    for name in discover_git_languages():
        try:
            has_incremental = importlib.util.find_spec(f"auryn.ingestors.{name}.incremental") is not None
        except (ImportError, ValueError):
            has_incremental = False
        if not has_incremental:
            continue
        schema = importlib.import_module(f"auryn.ingestors.{name}.schema")
        if not any(e.rel_type == "CALLS_API" for e in schema.EDGE_SCHEMAS):
            continue
        callers.append(name)
        incremental = importlib.import_module(f"auryn.ingestors.{name}.incremental")
        specs = [v for v in vars(incremental).values() if isinstance(v, ScopedSpec)]
        assert specs and all("CALLS_API" in s.lateral_rels for s in specs), (
            f"{name}: its schema declares CALLS_API but its ScopedSpec.lateral_rels doesn't list it"
        )
    assert "typescript" in callers  # sanity: the check ran on a known HTTP-caller language
