"""The `docs` stitch across every ingested language: one small file per language -- a documented type
with a method and a documented top-level function -- and a README with one section per check, through
the real ingest endpoint. Each language's symbols reach the graph in its own shape (a `file_path` on the
symbol, a file that DEFINES or HAS it, a DEFINED_IN edge, a stored qualified name or none), and the
stitch must resolve them all the same way. Needs FalkorDB and every language plugin."""

from __future__ import annotations

import pytest

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from auryn.ingestors.docs.stitch import ALL_LINKS_ENV, stitch
from sync._helpers import GitRepo, drop, fresh_graph, ingest_repo  # tests/ is on sys.path (rootdir conftest)


@pytest.fixture(autouse=True)
def _every_kind(monkeypatch):
    """Every language's names resolve the same way, the kinds of mention that are off by default included
    (test_docs_stitch covers the default)."""
    monkeypatch.setenv(ALL_LINKS_ENV, "all")


# lang -> (path, source, function, qualified method or "", extra files)
LANGUAGES: dict[str, tuple[str, str, str, str, dict[str, str]]] = {}
LANGUAGES["python"] = ("src/py/ledger.py", '''class LedgerPy:
    """A ledger (python)."""

    def post_entry_py(self, amount):
        """Post one entry (python)."""
        return amount


def compute_total_py(xs):
    """Sum the entries (python)."""
    return sum(xs)
''', "compute_total_py", "LedgerPy.post_entry_py", {})

LANGUAGES["typescript"] = ("src/ts/ledger.ts", '''/** A ledger (typescript). */
export class LedgerTs {
  /** Post one entry (typescript). */
  postEntryTs(amount: number): number {
    return amount;
  }
}

/** Sum the entries (typescript). */
export function computeTotalTs(xs: number[]): number {
  return xs.reduce((a, b) => a + b, 0);
}
''', "computeTotalTs", "LedgerTs.postEntryTs", {})

LANGUAGES["javascript"] = ("src/js/ledger.js", '''/** A ledger (javascript). */
export class LedgerJs {
  /** Post one entry (javascript). */
  postEntryJs(amount) {
    return amount;
  }
}

/** Sum the entries (javascript). */
export function computeTotalJs(xs) {
  return xs.reduce((a, b) => a + b, 0);
}
''', "computeTotalJs", "LedgerJs.postEntryJs", {})

LANGUAGES["java"] = ("src/java/com/acme/LedgerJava.java", '''package com.acme;

/** A ledger (java). */
public class LedgerJava {
    /** Post one entry (java). */
    public int postEntryJava(int amount) {
        return amount;
    }

    /** Sum the entries (java). */
    public static int computeTotalJava(int[] xs) {
        int t = 0;
        for (int x : xs) t += x;
        return t;
    }
}
''', "computeTotalJava", "LedgerJava.postEntryJava", {})

LANGUAGES["kotlin"] = ("src/kt/Ledger.kt", '''package acme

/** A ledger (kotlin). */
class LedgerKt {
    /** Post one entry (kotlin). */
    fun postEntryKt(amount: Int): Int {
        return amount
    }
}

/** Sum the entries (kotlin). */
fun computeTotalKt(xs: List<Int>): Int {
    return xs.sum()
}
''', "computeTotalKt", "LedgerKt.postEntryKt", {})

LANGUAGES["go"] = ("src/go/ledger/ledger.go", '''package ledger

// LedgerGo is a ledger (go).
type LedgerGo struct{ n int }

// PostEntryGo posts one entry (go).
func (l *LedgerGo) PostEntryGo(amount int) int {
	return amount
}

// ComputeTotalGo sums the entries (go).
func ComputeTotalGo(xs []int) int {
	t := 0
	for _, x := range xs {
		t += x
	}
	return t
}
''', "ComputeTotalGo", "LedgerGo.PostEntryGo", {"go.mod": "module example.com/acme\n\ngo 1.21\n"})

LANGUAGES["rust"] = ("src/rs/src/lib.rs", '''/// A ledger (rust).
pub struct LedgerRs {
    n: i32,
}

impl LedgerRs {
    /// Post one entry (rust).
    pub fn post_entry_rs(&self, amount: i32) -> i32 {
        amount
    }
}

/// Sum the entries (rust).
pub fn compute_total_rs(xs: &[i32]) -> i32 {
    xs.iter().sum()
}
''', "compute_total_rs", "LedgerRs.post_entry_rs",
    {"src/rs/Cargo.toml": '[package]\nname = "acme"\nversion = "0.1.0"\nedition = "2021"\n'})

LANGUAGES["c"] = ("src/c/ledger.c", '''/** A ledger (c). */
struct ledger_c {
    int n;
};

/** Sum the entries (c). */
int compute_total_c(const int *xs, int n) {
    int t = 0;
    for (int i = 0; i < n; i++) t += xs[i];
    return t;
}
''', "compute_total_c", "", {})

LANGUAGES["cpp"] = ("src/cpp/ledger.cpp", '''/// A ledger (cpp).
class LedgerCpp {
public:
    /// Post one entry (cpp).
    int postEntryCpp(int amount) { return amount; }
};

/// Sum the entries (cpp).
int computeTotalCpp(const int *xs, int n) {
    int t = 0;
    for (int i = 0; i < n; i++) t += xs[i];
    return t;
}
''', "computeTotalCpp", "LedgerCpp.postEntryCpp", {})

LANGUAGES["cuda"] = ("src/cu/ledger.cu", '''/// Sum the entries (cuda).
__global__ void computeTotalCu(const int *xs, int *out, int n) {
    int i = threadIdx.x;
    if (i < n) atomicAdd(out, xs[i]);
}
''', "computeTotalCu", "", {})

LANGUAGES["csharp"] = ("src/cs/Ledger.cs", '''namespace Acme
{
    /// <summary>A ledger (csharp).</summary>
    public class LedgerCs
    {
        /// <summary>Post one entry (csharp).</summary>
        public int PostEntryCs(int amount)
        {
            return amount;
        }

        /// <summary>Sum the entries (csharp).</summary>
        public static int ComputeTotalCs(int[] xs)
        {
            int t = 0;
            foreach (var x in xs) t += x;
            return t;
        }
    }
}
''', "ComputeTotalCs", "LedgerCs.PostEntryCs",
    {"src/cs/Acme.csproj": '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>\n</Project>\n'})

LANGUAGES["php"] = ("src/php/Ledger.php", '''<?php
namespace Acme;

/** A ledger (php). */
class LedgerPhp
{
    /** Post one entry (php). */
    public function postEntryPhp($amount)
    {
        return $amount;
    }
}

/** Sum the entries (php). */
function compute_total_php($xs)
{
    return array_sum($xs);
}
''', "compute_total_php", "LedgerPhp.postEntryPhp", {})

LANGUAGES["ruby"] = ("src/rb/ledger.rb", '''# A ledger (ruby).
class LedgerRb
  # Post one entry (ruby).
  def post_entry_rb(amount)
    amount
  end
end

# Sum the entries (ruby).
def compute_total_rb(xs)
  xs.sum
end
''', "compute_total_rb", "LedgerRb.post_entry_rb", {})

LANGUAGES["swift"] = ("src/swift/Ledger.swift", '''/// A ledger (swift).
class LedgerSwift {
    /// Post one entry (swift).
    func postEntrySwift(amount: Int) -> Int {
        return amount
    }
}

/// Sum the entries (swift).
func computeTotalSwift(xs: [Int]) -> Int {
    return xs.reduce(0, +)
}
''', "computeTotalSwift", "LedgerSwift.postEntrySwift", {})

LANGUAGES["julia"] = ("src/jl/LedgerJl.jl", '''module LedgerJl

"""
Sum the entries (julia).
"""
function compute_total_jl(xs)
    return sum(xs)
end

end
''', "compute_total_jl", "LedgerJl.compute_total_jl", {})

LANGUAGES["bash"] = ("scripts/ledger.sh", '''#!/usr/bin/env bash
# Sum the entries (bash).
compute_total_sh() {
  local t=0
  for x in "$@"; do t=$((t + x)); done
  echo "$t"
}
''', "compute_total_sh", "", {})

LANGUAGES["tcl"] = ("scripts/ledger.tcl", '''# Sum the entries (tcl).
proc compute_total_tcl {xs} {
    set t 0
    foreach x $xs { incr t $x }
    return $t
}
''', "compute_total_tcl", "", {})

LANGUAGES["lean"] = ("src/lean/Ledger.lean", '''/-- A ledger (lean). -/
inductive LedgerLean where
  | empty : LedgerLean

/-- Post one entry (lean). -/
def LedgerLean.postEntryLean (_ : LedgerLean) (amount : Nat) : Nat :=
  amount

/-- No entries sum to zero (lean). -/
theorem computeTotalLean :
    ([] : List Nat).foldl Nat.add 0 = 0 := rfl
''', "computeTotalLean", "LedgerLean.postEntryLean", {})

LANGUAGES["plsql"] = ("db/ledger.pkb", '''CREATE OR REPLACE PACKAGE BODY ledger_pkg AS
  -- Sum the entries (plsql).
  FUNCTION compute_total_plsql(p_id NUMBER) RETURN NUMBER IS
  BEGIN
    RETURN p_id;
  END compute_total_plsql;
END ledger_pkg;
/
''', "compute_total_plsql", "ledger_pkg.compute_total_plsql", {})


# The PL/SQL file ingestor writes no File node, no line numbers and no other tie to a file: only names resolve,
# and a sync can't tell which names a changed file holds (ADR 0009, Consequences).
_NO_FILE = {"plsql"}


def _body_line(source: str, function: str) -> int:
    """The line after the function's declaration -- inside its body."""
    lines = source.splitlines()
    decl = next(i for i, line in enumerate(lines, 1)
                if function in line and not line.lstrip().startswith(("//", "#", "--", "/*", "*")))
    return decl + 1


def _readme() -> str:
    out = ["# Ledger docs", ""]
    for lang, (path, source, function, method, _extra) in LANGUAGES.items():
        out += [f"## {lang} bare", f"`{function}`", ""]
        if method:
            out += [f"## {lang} qualified", f"`{method}`", ""]
        out += [f"## {lang} path", f"`{path}`", ""]
        out += [f"## {lang} line", f"[here]({path}#L{_body_line(source, function)})", ""]
    return "\n".join(out)


def _write(root):
    files = {"README.md": _readme()}
    for path, source, _function, _method, extra in LANGUAGES.values():
        files[path] = source
        files.update(extra)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def test_every_language_resolves(graph, tmp_path):
    _write(tmp_path)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="acme", deep="off", embed="off")

    def mentions(section):
        return graph.query(
            "MATCH (:Section {name: $s})-[r:LINKS_TO {provenance: 'docs-stitch'}]->(t) RETURN t.name, r.resolution",
            {"s": section},
        ).result_set

    problems = []

    def expect(section, want):
        got = sorted(tuple(r) for r in mentions(section))
        if got != want:
            problems.append(f"{section}: expected {want}, got {got}")

    for lang, (path, _source, function, method, _extra) in LANGUAGES.items():
        name_of = lambda n: n.upper() if lang == "plsql" else n  # noqa: E731 -- PL/SQL stores names upper-case
        expect(f"{lang} bare", [(name_of(function), "name")])
        if method:
            expect(f"{lang} qualified", [(name_of(method.rsplit(".", 1)[-1]), "name")])
        if lang in _NO_FILE:
            expect(f"{lang} path", [])
            expect(f"{lang} line", [])
            continue
        file_hit = [(_file_node_name(lang, path.rsplit("/", 1)[-1]), "path")]
        expect(f"{lang} path", file_hit)
        expect(f"{lang} line", [(function, "line")])

    assert not problems, "\n".join(problems)


def _file_node_name(lang: str, file_name: str) -> str:
    """The `name` of the node standing for a source file: a Python file is a Module named after the
    module (`ledger`); every other language's file node is named after the file."""
    return file_name.removesuffix(".py") if lang == "python" else file_name


def _linked(graph) -> set[str]:
    """The documents with a link into code (not to a placeholder), by file name."""
    return {path.removeprefix("docs/").removesuffix(".md") for path, in graph.query(
        "MATCH (d:Document)-[:LINKS_TO {provenance: 'docs-stitch'}]->(t) WHERE NOT t:CodeRef "
        "RETURN DISTINCT d.path").result_set}


def _assert_a_commit_links_as_a_full_read(conn, tmp_path, first, second, linked, gone=()):
    """Two commits, each synced: `first`, then `second` with the `gone` files removed. Only after the second do
    the `linked` documents have code to link to, and its own sync must find that out as reading every document
    again does."""
    repo = GitRepo.init(tmp_path / "repo")
    commits = [repo.write(first).commit("first")]
    if gone:
        repo.rm(*gone)
    commits.append(repo.write(second).commit("second"))
    g = fresh_graph(conn, "stitch_languages")
    found = []
    try:
        for sha in commits:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "acme")
            found.append(_linked(g))
        stitch(GraphWriter(g), full=True)
        found.append(_linked(g))
    finally:
        drop(g)
    assert found == [set(), linked, linked], "after the first commit, after the second, after a full read"


@pytest.mark.parametrize("lang, links", [*((lang, "all") for lang in LANGUAGES if lang not in _NO_FILE), ("php", "")],
                         ids=lambda v: v or "default")
def test_a_commit_that_adds_code_links_the_documents_that_name_it(falkordb_connection, tmp_path, monkeypatch, lang,
                                                                  links):
    """However the language ties a symbol to its file. One document per name: a document is read as a whole, so
    a name the sync finds would hide one it misses."""
    monkeypatch.setenv(ALL_LINKS_ENV, links)
    path, source, function, method, extra = LANGUAGES[lang]
    owner, _, member = method.rpartition(".")
    names = {"function": function, **({"type": owner, "method": method} if method else {})}
    if lang == "julia":
        del names["type"]  # its `LedgerJl` is a module: a bare module name links to nothing
    draft = source
    for i, name in enumerate(filter(None, (function, owner, member))):
        draft = draft.replace(name, f"Draft{i}")
    documents = {f"docs/{kind}.md": f"Later: `{name}`.\n" for kind, name in names.items()}
    _assert_a_commit_links_as_a_full_read(falkordb_connection, tmp_path, {path: draft, **extra, **documents},
                                          {path: source}, linked=set(names) if links else {"method"})


# lang -> a second package (namespace, folder) for the language's sample: its own, and the other one
_OTHER_PACKAGE = {"python": ("", ""), "java": ("com.acme", "com.other"), "kotlin": ("package acme", "package other"),
                  "csharp": ("Acme", "Other"), "go": ("package ledger", "package other"),
                  "php": ("namespace Acme", "namespace Other")}


@pytest.mark.parametrize("lang", _OTHER_PACKAGE)
def test_a_commit_that_removes_one_of_two_same_named_symbols_links_the_other(falkordb_connection, tmp_path,
                                                                             monkeypatch, lang):
    """A name two symbols share links to neither by default, so the document loses no link when one goes."""
    monkeypatch.delenv(ALL_LINKS_ENV)
    path, source, _function, method, extra = LANGUAGES[lang]
    folder, _, file_name = path.rpartition("/")
    twin = f"{folder}/other/{file_name}"
    first = {path: source, twin: source.replace(*_OTHER_PACKAGE[lang]), **extra,
             "docs/method.md": f"Call `{method}`.\n"}
    _assert_a_commit_links_as_a_full_read(falkordb_connection, tmp_path, first, {}, linked={"method"}, gone=[twin])


# lang -> (the files, the later ones that open a package, the names of the package and of a parent that is new too)
_NEW_PACKAGES = {
    "python": ({"app/__init__.py": ""}, {"app/books/__init__.py": "", "app/books/ledger/__init__.py": "X = 1\n"},
               ("app.books.ledger", "app.books")),
    "java": ({"a/Base.java": "package com.base;\npublic class Base {}\n"},
             {"b/Entry.java": "package com.acme.ledger;\npublic class Entry {}\n"}, ("com.acme.ledger", "com.acme")),
    "kotlin": ({"a/Base.kt": "package com.base\nclass Base\n"},
               {"b/Entry.kt": "package com.acme.ledger\nfun entry() = 1\n"}, ("com.acme.ledger", "com.acme")),
    "csharp": ({"a/Base.cs": "namespace Base { public class B {} }\n"},
               {"b/Entry.cs": "namespace Acme.Books.Ledger { public class Entry {} }\n"},
               ("Acme.Books.Ledger", "Acme.Books")),
    "php": ({"a/Base.php": "<?php\nnamespace Base;\nclass B {}\n"},
            {"b/Entry.php": "<?php\nnamespace Acme\\Books\\Ledger;\nfunction entry() {}\n"},
            ("Acme.Books.Ledger", "Acme.Books")),
    "ruby": ({"a/base.rb": "module Base\nend\n"},
             {"b/entry.rb": "module Acme\n  module Books\n    module Ledger\n    end\n  end\nend\n"},
             ("Acme::Books::Ledger", "Acme::Books")),
    "cpp": ({"a/base.cpp": "namespace base { int b() { return 1; } }\n"},
            {"b/entry.cpp": "namespace acme { namespace books { namespace ledger { int entry() { return 1; } } } }\n"},
            ("acme::books::ledger", "acme::books")),
    "go": ({"go.mod": "module example.com/acme\n\ngo 1.21\n", "base/base.go": "package base\n\nfunc Base() {}\n"},
           {"ledger/entry.go": "package ledger\n\nfunc Entry() {}\n"}, ("acme.ledger",)),
    "rust": ({"Cargo.toml": '[package]\nname = "acme"\nversion = "0.1.0"\nedition = "2021"\n',
              "src/lib.rs": "pub mod base { pub fn b() {} }\n"},
             {"src/lib.rs": "pub mod base { pub fn b() {} }\npub mod books;\n",
              "src/books/mod.rs": "pub mod ledger { pub mod entries { pub fn entry() {} } }\n"},
             ("books::ledger::entries", "books::ledger")),
    "lean": ({"Base.lean": "def base : Nat := 1\n"}, {"Entry.lean": "def Acme.Books.Ledger.entry : Nat := 1\n"},
             ("Acme.Books.Ledger", "Acme.Books")),
}


@pytest.mark.parametrize("lang", _NEW_PACKAGES)
def test_a_commit_that_opens_a_package_links_the_documents_that_name_it(falkordb_connection, tmp_path, monkeypatch,
                                                                        lang):
    monkeypatch.delenv(ALL_LINKS_ENV)
    first, second, names = _NEW_PACKAGES[lang]
    documents = dict(zip(("package", "parent"), names))
    first = {**first, **{f"docs/{which}.md": f"See `{name}`.\n" for which, name in documents.items()}}
    _assert_a_commit_links_as_a_full_read(falkordb_connection, tmp_path, first, second, linked=set(documents))
