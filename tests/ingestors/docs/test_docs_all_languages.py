"""The `docs` stitch across every ingested language: one small file per language -- a documented type
with a method and a documented top-level function -- and a README with one section per check, through
the real ingest endpoint. Each language's symbols reach the graph in its own shape (a `file_path` on the
symbol, a file that DEFINES or HAS it, a DEFINED_IN edge, a stored qualified name or none), and the
stitch must resolve them all the same way. Needs FalkorDB and every language plugin."""

from __future__ import annotations

import pytest

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from auryn.ingestors.docs.stitch import ALL_LINKS_ENV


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

LANGUAGES["plsql"] = ("db/ledger.pkb", '''CREATE OR REPLACE PACKAGE BODY ledger_pkg AS
  -- Sum the entries (plsql).
  FUNCTION compute_total_plsql(p_id NUMBER) RETURN NUMBER IS
  BEGIN
    RETURN p_id;
  END compute_total_plsql;
END ledger_pkg;
/
''', "compute_total_plsql", "ledger_pkg.compute_total_plsql", {})


# Ingestor gaps, not stitch gaps -- the symbol has no tie to its file the stitch could follow, so a
# line link falls back to the file:
#   - Kotlin top-level functions hang off the package with no DEFINED_IN (Ruby and Swift callables carry
#     their `file_path`, so a line link reaches them);
#   - the C# fast pass records no line numbers.
_LINE_FALLS_BACK_TO_FILE = {"kotlin", "csharp"}
# The PL/SQL file ingestor writes no File node and no line numbers: only names resolve.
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
        expect(f"{lang} line", file_hit if lang in _LINE_FALLS_BACK_TO_FILE else [(function, "line")])

    assert not problems, "\n".join(problems)


def _file_node_name(lang: str, file_name: str) -> str:
    """The `name` of the node standing for a source file: a Python file is a Module named after the
    module (`ledger`); every other language's file node is named after the file."""
    return file_name.removesuffix(".py") if lang == "python" else file_name
