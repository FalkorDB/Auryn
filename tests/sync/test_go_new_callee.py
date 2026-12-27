"""An untouched Go file is re-resolved when what it names first appears, or is overtaken, elsewhere.

Such a reference left no edge (or an edge to another definition), so nothing pointed the resync back
at its file: see go.incremental._go_displaced_caller_files."""

import pytest

from ._helpers import GitRepo, lang_report, walk_and_assert

_BASE = {
    "go.mod": "module x.y/p\n",
    "a/a.go": 'package a\n\nimport "x.y/p/b"\n\nfunc Go(t T, o b.O) {\n\thelper(1)\n\tb.Build(1)\n\tb.Never(1)\n'
              "\tt.Frob(1)\n\to.Run(1)\n}\n\ntype E struct {\n\tT\n\tb.O\n\tf []T\n}\n",
    # no edge at all while a file of b exists, so only its record leads back here
    "a/n.go": 'package a\n\nimport "x.y/p/b"\n\nfunc N() { b.Never(1) }\n',
    "a/t.go": "package a\n\ntype T struct{}\n",
    "b/b.go": "package b\n\nvar V = 1\n\ntype O struct{}\n",
    "c/c.go": "package c\n\nfunc Unrelated() { helper(1) }\n",  # another package's helper is never bound
}
_HELPER = "package a\n\nfunc helper(x %s) {}\n"
_NO_MODULE = 'package a\n\nimport "b"\n\ntype E struct{ b.O }\n\nfunc Go(o b.O) { o.Run(1) }\n'
_USES_T = "package a\n\nfunc Go(t T) { t.Frob(1) }\n"
_OWNER = "package a\n\ntype Owner struct{ v %s }\n"
_B_FULL = "package b\n\ntype O struct{}\n\nfunc (o O) Run(x int) {}\n\nfunc Build(x int) {}\n"

# case -> (files before, files after); None removes a file. Go and E sit in a/a.go, which never changes.
_CASES = {
    "function of the same package": ({}, {"a/h.go": _HELPER % "int"}),
    "function of another package": ({}, {"b/h.go": "package b\n\nfunc Build(x int) {}\n"}),
    "method of a type of the same package": ({}, {"a/h.go": "package a\n\nfunc (t T) Frob(x int) {}\n"}),
    "method of a type of another package": ({}, {"b/h.go": "package b\n\nfunc (o O) Run(x int) {}\n"}),
    "type": ({"a/t.go": None}, {}),
    "type with its method": ({"a/t.go": None}, {"a/t.go": "package a\n\ntype T struct{}\n\nfunc (t T) Frob(x int) {}\n"}),
    "interface with its method": ({"a/t.go": None}, {"a/t.go": "package a\n\ntype T interface{ Frob(x int) }\n"}),
    # b.Never is external while no file of b exists, and dropped once one does
    "package": ({"b/b.go": None}, {"b/b.go": _B_FULL}),
    "package lost by editing its clause": ({"b/b.go": _B_FULL}, {"b/b.go": _B_FULL.replace("package b", "package b_test")}),
    "package lost by emptying its file": ({"b/b.go": _B_FULL}, {"b/b.go": "// nothing left\n"}),
    # a field has no DEFINES edge of its own, so removing its type doesn't lead back to the struct's file
    "type only a field names": ({"a/o.go": _OWNER % "Late"}, {"a/o.go": _OWNER % "Late", "a/h.go": "package a\n\ntype Late struct{}\n"}),
    # one node for both definitions: it records what each of them names
    "type only the second twin names": (
        {"a/o.go": "package a\n\ntype Owner struct{}\n", "a/o2.go": _OWNER % "Late"},
        {"a/o.go": "package a\n\ntype Owner struct{}\n", "a/o2.go": _OWNER % "Late", "a/h.go": "package a\n\ntype Late struct{}\n"}),
    # `helper(uintptr)` was the only one; `helper(int)` sorts first
    "build-tagged twin function": ({"a/h2.go": _HELPER % "uintptr"}, {"a/h2.go": _HELPER % "uintptr", "a/h1.go": _HELPER % "int"}),
    "build-tagged twin method": (
        {"a/h2.go": "package a\n\nfunc (t T) Frob(x uintptr) {}\n"},
        {"a/h2.go": "package a\n\nfunc (t T) Frob(x uintptr) {}\n", "a/h1.go": "package a\n\nfunc (t T) Frob(x int) {}\n"}),
    "build-tagged twin interface method": (
        {"a/t.go": None, "a/h2.go": "package a\n\ntype T interface{ Frob(x uintptr) }\n"},
        {"a/t.go": None, "a/h2.go": "package a\n\ntype T interface{ Frob(x uintptr) }\n",
         "a/h1.go": "package a\n\ntype T interface{ Frob(x int) }\n"}),
    # another kind (or arity) is another type id: `T` now means the struct, which has no Frob
    "build-tagged twin type of another kind": (
        {"a/t.go": None, "a/a.go": _USES_T, "a/h2.go": "package a\n\ntype T interface{ Frob(x int) }\n"},
        {"a/t.go": None, "a/a.go": _USES_T, "a/h2.go": "package a\n\ntype T interface{ Frob(x int) }\n",
         "a/h1.go": "package a\n\ntype T struct{}\n"}),
    "package of a project without go.mod": (
        {"go.mod": None, "b/b.go": None, "a/a.go": _NO_MODULE}, {"go.mod": None, "b/b.go": _B_FULL, "a/a.go": _NO_MODULE}),
    # resolved to itself (no edge) until the twin came
    "twin of a function that calls its own name": (
        {"a/h2.go": "package a\n\nfunc helper(x uintptr) { helper(1) }\n"},
        {"a/h2.go": "package a\n\nfunc helper(x uintptr) { helper(1) }\n", "a/h1.go": _HELPER % "int"}),
    "route handler": (
        {"a/r.go": 'package a\n\nimport "net/http"\n\nfunc Routes() { http.HandleFunc("/", home) }\n'},
        {"a/r.go": 'package a\n\nimport "net/http"\n\nfunc Routes() { http.HandleFunc("/", home) }\n',
         "a/h.go": "package a\n\nfunc home(w http.ResponseWriter, r *http.Request) {}\n"}),
}


@pytest.mark.parametrize("case", _CASES)
def test_an_untouched_file_binds_what_appears_elsewhere(case, tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")

    def commit(changes: dict) -> str:
        for path in [*repo.root.rglob("*.go"), *repo.root.glob("go.mod")]:
            path.unlink()
        return repo.write({p: t for p, t in {**_BASE, **changes}.items() if t is not None}).commit(case)

    before, after = _CASES[case]
    shas = [commit(before), commit(after)]
    seen: list[set] = []

    def check(graph, _ref):
        seen.append({tuple(r) for r in graph.ro_query(
            "MATCH (x)-[r:CALLS|DEPENDS_ON|EMBEDS|EXPOSES_ENDPOINT]->(t) RETURN x.id, type(r), t.id"
        ).result_set})

    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*shas, *shas], project="go-late",
                              label=f"Go {case}", check_hop=check)
    assert seen[0] != seen[1]  # the case does change what the untouched file resolves to
    assert all(lang_report(r, "go").result.files_cached for r in reports[1:])  # every later hop is incremental


def test_only_project_names_are_recorded(tmp_path, falkordb_connection):
    """A builtin, a predeclared type, another module's package, a local value and a name that resolves
    record nothing: the handle is only for what a later file of this project could define."""
    repo = GitRepo.init(tmp_path / "repo")
    sha = repo.write({
        "go.mod": "module x.y/p\n",
        "a.go": 'package p\n\nimport (\n\t"fmt"\n\t"x.y/q"\n\t"x.y/p/gen"\n)\n\ntype T struct{ sub }\n\n'
                "func known(e error) {}\n\nfunc Go(t *T, e error, m map[string]T) {\n\tknown(e)\n\t_ = len(m)\n\te.Error()\n"
                "\tfmt.Println(1)\n\tq.Do()\n\tv := mk()\n\tv.Any()\n\t_ = T(1)\n\t_ = string(m)\n\tt.Lock()\n\tgen.Make()\n}\n",
    }).commit("one")

    def check(graph, _ref):
        rows = dict(graph.ro_query("MATCH (n) WHERE n.name IN ['Go', 'known', 'T'] RETURN n.name, n._resolution_refs").result_set)
        assert rows == {"Go": ["x.y/p#T.Lock", "x.y/p#mk", "x.y/p/gen#Make"], "known": None, "T": ["x.y/p#sub"]}

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [sha], project="go-refs", check_hop=check)
