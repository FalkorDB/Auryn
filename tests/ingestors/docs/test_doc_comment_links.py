"""Links inside doc comments (ADR 0009): each language ingestor stores the targets its standard doc syntax
links to as `doc_links` (core.doclinks), and the `docs` stitch resolves each one from the documented
symbol's own scope outward into a `MENTIONS {via: doc_link}` edge -- or keeps it as a placeholder.
Through the real ingest endpoint. Needs FalkorDB and every language plugin."""

from __future__ import annotations

import pytest

from auryn.core import graph_queries as gq
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

# lang -> (path, source, documented symbol, its expected doc_links, {(target name, target label)})
LANGUAGES: dict[str, tuple[str, str, str, list[str], set[tuple[str, str]]]] = {}

LANGUAGES["java"] = ("src/java/com/acme/AccountJava.java", """package com.acme;

/** An account. {@link AccountJava} is its own name: no edge. */
public class AccountJava {
    public AccountJava() {}

    /** Opens it; see {@link #close(int)} and {@link AccountJava}. */
    public void open(int id) {}

    public void close(int id) {}

    public void close(String reason) {}
}
""", "open", ["#close(int)", "AccountJava"], {("close", "Method"), ("AccountJava", "Class")})

LANGUAGES["kotlin"] = ("src/kt/AccountKt.kt", """package acme

class AccountKt {
    /** Opens it; see [close] and [AccountKt]. */
    fun open(id: Int) {}

    fun close(id: Int) {}
}
""", "open", ["close", "AccountKt"], {("close", "Method"), ("AccountKt", "Class")})

LANGUAGES["csharp"] = ("src/cs/AccountCs.cs", """namespace Acme
{
    public class AccountCs
    {
        /// <summary>Opens it; see <see cref="Close(int)"/>.</summary>
        /// <seealso cref="AccountCs"/>
        public void Open(int id) { }

        public void Close(int id) { }

        public void Close(string reason) { }
    }
}
""", "Open", ["Close(int)", "AccountCs"], {("Close", "Method"), ("AccountCs", "Class")})

LANGUAGES["rust"] = ("src/rs/src/lib.rs", """pub struct AccountRs;

impl AccountRs {
    /// Opens it; see [`Self::close`] and [`AccountRs`].
    pub fn open(&self) {}

    pub fn close(&self) {}
}
""", "open", ["Self::close", "AccountRs"], {("close", "Method"), ("AccountRs", "Struct")})

LANGUAGES["go"] = ("src/go/bank/account.go", """package bank

// AccountGo is an account.
type AccountGo struct{}

// Open opens it; see [AccountGo.Close] and [AccountGo].
func (a *AccountGo) Open() {}

// Close closes it.
func (a *AccountGo) Close() {}
""", "Open", ["AccountGo.Close", "AccountGo"], {("Close", "Method"), ("AccountGo", "Struct")})

LANGUAGES["swift"] = ("src/swift/AccountSwift.swift", """public struct AccountSwift {
    /// Opens it; see ``close()`` and ``AccountSwift``.
    public func open() {}

    public func close() {}
}
""", "open", ["close", "AccountSwift"], {("close", "Method"), ("AccountSwift", "Struct")})

LANGUAGES["julia"] = ("src/jl/Bank.jl", '''module Bank

struct AccountJl end

"""
    open_account(a)

Opens it; see [`close_account`](@ref) and [`AccountJl`](@ref).
"""
open_account(a) = a

close_account(a) = a

end
''', "open_account", ["close_account", "AccountJl"], {("close_account", "Function"), ("AccountJl", "Struct")})

LANGUAGES["typescript"] = ("src/ts/account.ts", """export class AccountTs {
  /** Opens it; see {@link AccountTs.close} and {@link AccountTs}. */
  open(): void {}

  close(): void {}
}
""", "open", ["AccountTs.close", "AccountTs"], {("close", "Method"), ("AccountTs", "Class")})

LANGUAGES["python"] = ("src/py/account.py", '''class AccountPy:
    # A comment, not the doc: the docstring wins.
    def open(self):
        """Opens it; see :meth:`AccountPy.close` and :class:`AccountPy`."""

    def close(self):
        """Closes it."""
''', "open", ["AccountPy.close", "AccountPy"], {("close", "Method"), ("AccountPy", "Class")})


def _write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _ingest(graph, root, files, project="acme"):
    _write(root, files)
    return ingest.ingest_directory(GraphWriter(graph), str(root), project_name=project, deep="off", embed="off")


def _documented(graph, name, path_part):
    rows = graph.query("MATCH (n) WHERE n.name = $n AND n.doc_links IS NOT NULL RETURN n.id, n.doc_links",
                       {"n": name}).result_set
    return [r for r in rows if path_part in r[0].lower()] or rows


def _links(graph, src_id):
    """The target name, target label, resolution and text of each doc-comment link from one symbol."""
    rows = graph.query(
        "MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
        "RETURN t.name, [l IN labels(t) WHERE NOT l IN ['Entity', 'Embeddable']][0], r.resolution, r.text",
        {"id": src_id},
    ).result_set
    return sorted(tuple(r) for r in rows)


def test_every_language_stores_and_resolves_its_doc_links(graph, tmp_path):
    _ingest(graph, tmp_path, {path: source for path, source, *_ in LANGUAGES.values()})
    problems = []
    for lang, (path, _source, name, want_links, want_targets) in LANGUAGES.items():
        found = [r for r in _documented(graph, name, path.split("/")[1]) if r[1] == want_links]
        if len(found) != 1:
            problems.append(f"{lang}: doc_links of {name}: want {want_links}, got "
                            f"{[r[1] for r in _documented(graph, name, path.split('/')[1])]}")
            continue
        got = {(t, label) for t, label, _how, _text in _links(graph, found[0][0])}
        if got != want_targets:
            problems.append(f"{lang}: links from {name}: want {sorted(want_targets)}, got {sorted(got)}")
    assert not problems, "\n".join(problems)


def test_overload_by_parameters_and_a_class_over_its_constructor(graph, tmp_path):
    path, source, *_ = LANGUAGES["java"]
    _ingest(graph, tmp_path, {path: source})
    ((open_id, _),) = _documented(graph, "open", "java")
    rows = graph.query(
        "MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' RETURN t.id, r.resolution",
        {"id": open_id},
    ).result_set
    ids = sorted(r[0].rsplit(".", 1)[-1] for r in rows)
    # `#close(int)` is the int overload alone; `AccountJava` the class, not its constructor.
    assert ids == ["accountjava", "close(int)"]
    assert {r[1] for r in rows} == {"member", "scope"}
    # The class's doc names the class itself: resolved, no edge, no placeholder.
    (cls_id,) = graph.query("MATCH (c:Class {name: 'AccountJava'}) RETURN c.id").result_set[0]
    assert _links(graph, cls_id) == []


_SCOPE = {
    "src/main/java/a/Helper.java": "package a;\n\npublic class Helper {}\n",
    "src/main/java/b/Helper.java": "package b;\n\npublic class Helper {}\n",
    "src/main/java/a/User.java": """package a;

public class User {
    /** Uses {@link Helper}, {@link java.util.Map} and {@link Number}. */
    public void run() {}

    /** Also {@link java.util.Map}. */
    public void walk() {}
}
""",
    "src/main/java/c/Other.java": """package c;

public class Other {
    /** Which {@link Helper}? Two packages are equally far. */
    public void run() {}
}
""",
    "src/main/java/a/Token.java": "package a;\n\npublic enum Token { NUMBER, STRING }\n",
}


def test_the_nearest_scope_wins_and_ties_link_to_each(graph, tmp_path):
    _ingest(graph, tmp_path, _SCOPE)
    (user_run,) = [r[0] for r in _documented(graph, "run", "class.user")]
    links = _links(graph, user_run)
    helpers = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t:Class {name: 'Helper'}) RETURN t.id",
                          {"id": user_run}).result_set
    assert [h[0].split("/package/")[1] for h in helpers] == ["a.class.helper"]
    # Nothing in the code is `java.util.Map`: a placeholder, shared by every doc that names it. And
    # `Number` is not the enum constant `NUMBER`: names in doc comments match in their exact case.
    assert ("java.util.Map", "CodeRef", "placeholder", "java.util.Map") in links
    assert ("Number", "CodeRef", "placeholder", "Number") in links
    assert graph.query("MATCH (s)-[:MENTIONS]->(:CodeRef {name: 'java.util.Map'}) RETURN count(s)").result_set == [[2]]

    (other_run,) = [r[0] for r in _documented(graph, "run", "class.other")]
    shared = [(t, how) for t, _label, how, _text in _links(graph, other_run)]
    assert shared == [("Helper", "several"), ("Helper", "several")]


_IMPORTS = {
    "src/main/java/a/Helper.java": "package a;\n\npublic class Helper {}\n",
    "src/main/java/b/Helper.java": "package b;\n\npublic class Helper {}\n",
    "src/main/java/e/List.java": "package e;\n\npublic class List {}\n",
    # A project `util.List` is a tail of `java.util.List`: javadoc still reads the import as the JDK's.
    "src/main/java/util/List.java": "package util;\n\npublic class List {}\n",
    "src/main/java/c/Other.java": """package c;

import b.Helper;
import java.util.List;

public class Other {
    /** The imported {@link Helper}; the library's {@link List}, not the project's {@code e.List}. */
    public void run() {}
}
""",
    "src/main/java/d/Wild.java": """package d;

import a.*;

public class Wild {
    /** The {@link Helper} of the package imported whole. */
    public void run() {}
}
""",
}


def test_imports_decide_what_a_link_names(graph, tmp_path):
    """javadoc's order: a single-type import names one class; a package imported whole breaks a tie the
    scope leaves; an imported library type keeps its full name, even when the project has its own, or one
    whose path is a tail of the import's (`util.List` for `java.util.List`)."""
    _ingest(graph, tmp_path, _IMPORTS)
    (other_run,) = [r[0] for r in _documented(graph, "run", "class.other")]
    rows = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
                       "RETURN r.text, r.resolution, t.id, t.name", {"id": other_run}).result_set
    assert sorted((text, how, tid.split("://", 1)[1].split("/package/")[-1], name)
                  for text, how, tid, name in rows) == [
        ("Helper", "qualified", "b.class.helper", "Helper"),
        ("List", "placeholder", "doc/acme/java.util.List", "java.util.List")]
    (wild_run,) = [r[0] for r in _documented(graph, "run", "class.wild")]
    helpers = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t:Class) RETURN t.id, r.resolution",
                          {"id": wild_run}).result_set
    assert [(t.split("/package/")[1], how) for t, how in helpers] == [("a.class.helper", "scope")]


_INHERITED = {
    "src/main/java/a/Base.java": """package a;

public class Base {
    public void close() {}
}
""",
    "src/main/java/a/Closer.java": """package a;

public interface Closer {
    default void flush() {}
}
""",
    "src/main/java/a/Child.java": """package a;

public class Child extends Base implements Closer {
    /** Ends with {@link #close()} and {@link #flush()}. */
    public void open() {}

    /** Same as {@link Child#close()}. */
    public void shut() {}

    /** Called by {@link #open()} of the enclosing class. */
    interface Hook {}
}
""",
}


def test_a_member_link_reaches_an_inherited_or_enclosing_member(graph, tmp_path):
    """javadoc looks a member up in the enclosing classes, then the superclasses and interfaces."""
    _ingest(graph, tmp_path, _INHERITED)
    ((open_id, _),) = _documented(graph, "open", "child")
    rows = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
                       "RETURN r.text, r.resolution, t.id", {"id": open_id}).result_set
    assert sorted((text, how, tid.split("/package/")[1]) for text, how, tid in rows) == [
        ("#close()", "member", "a.class.base.method.close()"),
        ("#flush()", "member", "a.interface.closer.method.flush()")]
    ((shut_id, _),) = _documented(graph, "shut", "child")
    assert [(how, tid.split("/package/")[1]) for _t, how, tid in graph.query(
        "MATCH (s {id: $id})-[r:MENTIONS]->(t) RETURN r.text, r.resolution, t.id", {"id": shut_id}).result_set] == [
        ("qualified", "a.class.base.method.close()")]
    (hook_id,) = graph.query("MATCH (n {name: 'Hook'}) RETURN n.id").result_set[0]
    assert [(how, tid.split("/package/")[1]) for _t, how, tid in graph.query(
        "MATCH (s {id: $id})-[r:MENTIONS]->(t) RETURN r.text, r.resolution, t.id", {"id": hook_id}).result_set] == [
        ("member", "a.class.child.method.open()")]


_GO_PACKAGES = {
    "go.mod": "module example.com/acme\n\ngo 1.21\n",
    "a/doc.go": """// Package a builds a [Helper] and writes it with [json.Marshal].
package a

import "encoding/json"

var _ = json.Marshal
""",
    "a/helper.go": "package a\n\ntype Helper struct{}\n",
    "b/helper.go": "package b\n\ntype Helper struct{}\n",
}


def test_a_go_package_doc_resolves_in_its_package(graph, tmp_path):
    """go/doc: a package comment's `[Name]` is a name of that package (its folder), `[pkg.Name]` an
    imported package's -- outside the project, so a placeholder named by the import path."""
    _ingest(graph, tmp_path, _GO_PACKAGES)
    ((doc_file,),) = graph.query("MATCH (f:File) WHERE f.path = 'a/doc.go' AND f.doc_links IS NOT NULL "
                                 "RETURN f.id").result_set
    rows = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t) RETURN r.text, r.resolution, t.id",
                       {"id": doc_file}).result_set
    paths = gq._file_paths(graph, [r[2] for r in rows])
    assert sorted((text, how, paths.get(tid) or tid) for text, how, tid in rows) == [
        ("Helper", "scope", "a/helper.go"),
        ("json.Marshal", "placeholder", "extern://doc/acme/encoding.json.Marshal")]


def test_a_qualified_link_is_read_through_its_own_files_imports_only(graph, tmp_path):
    """A link reads through the imports of its own file only: `{@link Other.Helper}` is a `Helper` nested in
    `Other`, and that `c/Other.java` imports `b.Helper` does not make it `b.Helper`. `User` shares
    `Other`'s package, so it sees `Other`."""
    files = {**_IMPORTS, "src/main/java/c/User.java": """package c;

public class User {
    /** See {@link Other.Helper}. */
    public void run() {}
}
"""}
    _ingest(graph, tmp_path, files)
    (user_run,) = [r[0] for r in _documented(graph, "run", "class.user")]
    assert _links(graph, user_run) == [("Other.Helper", "CodeRef", "placeholder", "Other.Helper")]


def test_a_java_link_never_names_a_python_symbol_of_the_same_name(graph, tmp_path):
    """A polyglot repo: javadoc's `{@link PyOnly}` is no Python class of that name -- unresolved, while a
    Java class of the name still links."""
    _ingest(graph, tmp_path, {
        "src/java/com/acme/Caller.java": "package com.acme;\n\npublic class Caller {\n"
                                         "    /** Uses {@link PyOnly} and {@link JavaToo}. */\n"
                                         "    public void run() {}\n}\n",
        "src/java/com/acme/JavaToo.java": "package com.acme;\n\npublic class JavaToo {}\n",
        "src/py/pyonly.py": "class PyOnly:\n    pass\n\n\nclass JavaToo:\n    pass\n",
    })
    ((run, _),) = _documented(graph, "run", "java")
    assert _links(graph, run) == [
        ("JavaToo", "Class", "scope", "JavaToo"),
        ("PyOnly", "CodeRef", "placeholder", "PyOnly"),
    ]


def test_an_inherited_overload_is_chosen_by_the_signature_written(graph, tmp_path):
    """`#close(int)` on `Child.open()` names the `int` overload `Base` declares, not the `String` overload
    `Child` declares under the same name: a written signature decides at every scope it searches."""
    _ingest(graph, tmp_path, {
        "src/main/java/a/Base.java": "package a;\n\npublic class Base {\n    public void close(int id) {}\n}\n",
        "src/main/java/a/Child.java": "package a;\n\npublic class Child extends Base {\n"
                                      "    /** See {@link #close(int)}. */\n    public void open() {}\n\n"
                                      "    public void close(String reason) {}\n}\n",
    })
    ((open_id, _),) = _documented(graph, "open", "child")
    rows = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
                       "RETURN t.id, r.resolution", {"id": open_id}).result_set
    assert len(rows) == 1 and rows[0][1] == "member"
    assert rows[0][0].endswith("close(int)") and "class.base" in rows[0][0].lower()


def test_an_explicit_signature_with_no_matching_overload_stays_unresolved(graph, tmp_path):
    """`#close(int)` names an `int` overload, but the only `close` in view takes a `String`: the same arity
    is no match, so the link names nothing."""
    _ingest(graph, tmp_path, {
        "src/main/java/a/Child.java": "package a;\n\npublic class Child {\n"
                                      "    /** See {@link #close(int)}. */\n    public void open() {}\n\n"
                                      "    public void close(String reason) {}\n}\n",
    })
    ((open_id, _),) = _documented(graph, "open", "child")
    rows = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
                       "RETURN t.id, r.resolution", {"id": open_id}).result_set
    assert not any(r[0].endswith("close(String)") for r in rows)
    assert not any(r[1] == "member" for r in rows)


def _link_targets(graph, src_id):
    """Each doc link of one symbol as (text, resolution, target id after its package)."""
    rows = graph.query("MATCH (s {id: $id})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
                       "RETURN r.text, r.resolution, t.id", {"id": src_id}).result_set
    return sorted((text, how, tid.split("://", 1)[-1].split("/package/")[-1]) for text, how, tid in rows)


_SHADOWED_LIST = {
    "src/main/java/util/List.java": "package util;\n\npublic class List {}\n",
    "src/main/java/shadow/java/util/List.java": "package shadow.java.util;\n\npublic class List {}\n",
    "src/main/java/c/Other.java": """package c;

import java.util.List;

public class Other {
    /** The library's {@link List}. */
    public void run() {}
}
""",
}


def test_a_single_type_import_names_its_exact_type_or_its_placeholder(graph, tmp_path):
    """`import java.util.List` names the JDK's List: a project `util.List` and `shadow.java.util.List` end
    the same way, but neither is it, so the link keeps the placeholder named by the full path."""
    _ingest(graph, tmp_path, _SHADOWED_LIST)
    ((run, _),) = _documented(graph, "run", "class.other")
    assert _link_targets(graph, run) == [("List", "placeholder", "doc/acme/java.util.List")]


def test_a_single_type_import_links_the_exact_type_when_it_is_indexed(graph, tmp_path):
    _ingest(graph, tmp_path, {**_SHADOWED_LIST,
                              "src/main/java/java/util/List.java": "package java.util;\n\npublic class List {}\n"})
    ((run, _),) = _documented(graph, "run", "class.other")
    assert _link_targets(graph, run) == [("List", "qualified", "java.util.class.list")]


_IMPORTED_HELPER = {
    "src/main/java/com/acme/tools/Helper.java": "package com.acme.tools;\n\npublic class Helper {\n"
                                                "    public void close() {}\n}\n",
    "src/main/java/com/acme/app/Use.java": "package com.acme.app;\n\nimport com.acme.tools.Helper;\n\n"
                                           "public class Use {\n"
                                           "    /** Uses {@link Helper} and {@link Helper#close()}. */\n"
                                           "    public void run() {}\n}\n",
}


def test_an_imported_type_and_its_member_both_link_on_the_graph(graph, tmp_path):
    _ingest(graph, tmp_path, _IMPORTED_HELPER)
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Helper", "qualified", "com.acme.tools.class.helper"),
        ("Helper#close()", "qualified", "com.acme.tools.class.helper.method.close()")]


_OWN_CHILD = {
    "src/main/java/own/Base.java": "package own;\n\npublic class Base {\n    public void close() {}\n}\n",
    "src/main/java/own/Child.java": "package own;\n\npublic class Child extends Base {}\n",
    "src/main/java/app/Use.java": "package app;\n\nimport other.Child;\n\npublic class Use {\n"
                                  "    /** See {@link Child#close()}. */\n    public void run() {}\n}\n",
}


def test_a_member_of_an_imported_type_is_not_a_same_named_type_s_inherited_member(graph, tmp_path):
    """`other.Child` is imported and not indexed: `own.Child extends Base` has the `close()` the link wants,
    but it is not the imported type, so the link keeps its placeholder."""
    _ingest(graph, tmp_path, _OWN_CHILD)
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [("Child#close()", "placeholder", "doc/acme/other.Child.close")]


def test_an_imported_type_s_inherited_overload_links_to_the_declaration(graph, tmp_path):
    _ingest(graph, tmp_path, {
        "src/main/java/other/Base.java": "package other;\n\npublic class Base {\n    public void close(int id) {}\n\n"
                                         "    public void close(String reason) {}\n}\n",
        "src/main/java/other/Child.java": "package other;\n\npublic class Child extends Base {}\n",
        "src/main/java/app/Use.java": "package app;\n\nimport other.Child;\n\npublic class Use {\n"
                                      "    /** See {@link Child#close(int)} and {@link Child#close(boolean)}. */\n"
                                      "    public void run() {}\n}\n",
    })
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Child#close(boolean)", "placeholder", "doc/acme/other.Child.close"),
        ("Child#close(int)", "qualified", "other.class.base.method.close(int)")]


_NESTED = {
    "src/main/java/com/acme/tools/Outer.java": "package com.acme.tools;\n\npublic class Outer {\n"
                                               "    public static class Inner {\n"
                                               "        public void close() {}\n    }\n}\n",
}


def test_a_nested_type_imported_by_its_outer_path_links_it_and_its_member(graph, tmp_path):
    """`import com.acme.tools.Outer.Inner` names the nested Inner: stored as `com.acme.tools.Inner`, its
    qualified name spells no Outer, yet its `close()` is what `Inner#close()` means."""
    _ingest(graph, tmp_path, {**_NESTED, "src/main/java/com/acme/app/Use.java":
                              "package com.acme.app;\n\nimport com.acme.tools.Outer.Inner;\n\npublic class Use {\n"
                              "    /** Uses {@link Inner} and {@link Inner#close()}. */\n"
                              "    public void run() {}\n}\n"})
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Inner", "qualified", "com.acme.tools.class.outer.class.inner"),
        ("Inner#close()", "qualified", "com.acme.tools.class.outer.class.inner.method.close()")]


def test_a_nested_type_is_no_top_level_type_of_its_simple_import(graph, tmp_path):
    """`import com.acme.tools.Inner` names a top-level Inner, and there is none: the nested Inner (whose
    qualified name also reads `com.acme.tools.Inner`) and its `close()` are not what the link means."""
    _ingest(graph, tmp_path, {**_NESTED, "src/main/java/com/acme/app/Use.java":
                              "package com.acme.app;\n\nimport com.acme.tools.Inner;\n\npublic class Use {\n"
                              "    /** Uses {@link Inner} and {@link Inner#close()}. */\n"
                              "    public void run() {}\n}\n"})
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Inner", "placeholder", "doc/acme/com.acme.tools.Inner"),
        ("Inner#close()", "placeholder", "doc/acme/com.acme.tools.Inner.close")]


_BUILDER_OPTIONS = {
    "src/main/java/api/Builder.java": "package api;\n\npublic class Builder {\n    public static class Options {\n"
                                      "        public void close() {}\n    }\n}\n",
    "src/main/java/api/Legacy.java": "package api;\n\npublic class Legacy {\n    public static class Builder {\n"
                                     "        public static class Options {\n            public void close() {}\n"
                                     "        }\n    }\n}\n",
    "src/main/java/app/Use.java": "package app;\n\nimport api.Builder.Options;\n\npublic class Use {\n"
                                  "    /** Uses {@link Options} and {@link Options#close()}. */\n"
                                  "    public void run() {}\n}\n",
}


def test_a_partial_enclosing_path_is_no_exact_nested_type(graph, tmp_path):
    """`import api.Builder.Options` names Builder's Options. `Legacy.Builder.Options` is stored under the same
    package and the same `Builder`, but its path is not the import's: only the intended type and its close()
    link, and the decoy's ids never appear."""
    _ingest(graph, tmp_path, _BUILDER_OPTIONS)
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Options", "qualified", "api.class.builder.class.options"),
        ("Options#close()", "qualified", "api.class.builder.class.options.method.close()")]


def test_a_partial_enclosing_path_alone_stays_a_placeholder(graph, tmp_path):
    """Only the decoy `Legacy.Builder.Options` is indexed: the import's `api.Builder.Options` is not it, so
    both links keep their placeholders and name no decoy id."""
    _ingest(graph, tmp_path, {k: v for k, v in _BUILDER_OPTIONS.items() if "Legacy" in k or "Use" in k})
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Options", "placeholder", "doc/acme/api.Builder.Options"),
        ("Options#close()", "placeholder", "doc/acme/api.Builder.Options.close")]


def _package_files(pkg, decoy, imported):
    """`pkg.Builder.Options` with a Use class importing `imported`; `decoy` adds a same-named top-level
    `Options` in another package (`other_package`) or a partial `Legacy.Builder.Options` (`partial`)."""
    path = pkg.replace(".", "/")
    files = {
        f"src/main/java/{path}/Builder.java": f"package {pkg};\n\npublic class Builder {{\n"
                                              "    public static class Options {\n        public void close() {}\n"
                                              "    }\n}\n",
        "src/main/java/app/Use.java": f"package app;\n\nimport {imported};\n\npublic class Use {{\n"
                                      "    /** Uses {@link Options} and {@link Options#close()}. */\n"
                                      "    public void run() {}\n}\n",
    }
    if decoy == "other_package":
        files[f"src/main/java/{path}/legacy/Options.java"] = (
            f"package {pkg}.legacy;\n\npublic class Options {{\n    public void close() {{}}\n}}\n")
    if decoy == "partial":
        files[f"src/main/java/{path}/Legacy.java"] = (
            f"package {pkg};\n\npublic class Legacy {{\n    public static class Builder {{\n"
            "        public static class Options {\n            public void close() {}\n        }\n    }\n}\n")
    return files


_PACKAGES = ["api", "com.acme.platform.orders.api"]
_DECOYS = [None, "other_package", "partial"]


@pytest.mark.parametrize("decoy", _DECOYS)
@pytest.mark.parametrize("pkg", _PACKAGES)
def test_a_nested_type_imported_by_its_exact_path_links_it_and_its_member_in_any_package(graph, tmp_path, pkg, decoy):
    _ingest(graph, tmp_path, _package_files(pkg, decoy, f"{pkg}.Builder.Options"))
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Options", "qualified", f"{pkg}.class.builder.class.options"),
        ("Options#close()", "qualified", f"{pkg}.class.builder.class.options.method.close()")]


@pytest.mark.parametrize("decoy", _DECOYS)
@pytest.mark.parametrize("pkg", _PACKAGES)
def test_a_top_level_import_names_no_nested_type_in_any_package(graph, tmp_path, pkg, decoy):
    """`import pkg.Options` names a top-level Options, and there is none: `Builder.Options` and its `close()`
    are not what it means, with or without a same-named type elsewhere."""
    _ingest(graph, tmp_path, _package_files(pkg, decoy, f"{pkg}.Options"))
    ((run, _),) = _documented(graph, "run", "use")
    assert _link_targets(graph, run) == [
        ("Options", "placeholder", f"doc/acme/{pkg}.Options"),
        ("Options#close()", "placeholder", f"doc/acme/{pkg}.Options.close")]


def test_a_macro_link_names_only_a_macro(graph, tmp_path):
    """rustdoc reads `limit!` as a macro and `limit()` as a function: the first links the C `#define`, the
    second the Rust function of the same name."""
    _ingest(graph, tmp_path, {
        "Cargo.toml": '[package]\nname = "acme"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "/// Checks with [`limit!`] and [`limit()`].\npub fn check() {}\n\npub fn limit() {}\n",
        "src/limit.c": "#define limit(x) ((x) > 3)\n",
    })
    ((check, _),) = _documented(graph, "check", "rust")
    assert _links(graph, check) == [("limit", "Function", "scope", "limit()"), ("limit", "Macro", "scope", "limit!")]


def test_a_removed_link_drops_its_edge(graph, tmp_path):
    path, source, *_ = LANGUAGES["kotlin"]
    _ingest(graph, tmp_path, {path: source})
    ((open_id, _),) = _documented(graph, "open", "kt")
    assert len(_links(graph, open_id)) == 2
    _ingest(graph, tmp_path, {path: source.replace("see [close] and [AccountKt]", "see the account")})
    assert graph.query("MATCH (n {id: $id}) RETURN n.doc_links", {"id": open_id}).result_set == [[None]]
    assert _links(graph, open_id) == []


def test_related_over_mentions_finds_doc_links_both_ways(graph, tmp_path):
    """What agents call for a symbol's docs: `related` over MENTIONS lists the code its doc names (and
    the names nothing defines, with why), and the doc sections and doc comments that name it."""
    files = dict(_SCOPE)
    files["README.md"] = "# Helpers\nStart with `a.Helper`.\n"
    _ingest(graph, tmp_path, files)
    (user_run,) = [r[0] for r in _documented(graph, "run", "class.user")]
    links = gq.related(graph, user_run, "out", ["MENTIONS"])["related"]
    assert sorted((e["label"], e["name"], e["properties"].get("file_path") or e["properties"].get("reason"))
                  for e in links) == [("Class", "Helper", "src/main/java/a/Helper.java"),
                                      ("CodeRef", "Number", "not_found"), ("CodeRef", "java.util.Map", "not_found")]
    (helper_a,) = graph.query(
        "MATCH (c:Class {name: 'Helper'}) WHERE c.id CONTAINS 'package/a.' RETURN c.id").result_set[0]
    mentioned = gq.related(graph, helper_a, "in", ["MENTIONS"])["related"]
    assert sorted((e["label"], e["properties"].get("file_path") or e["properties"].get("path"),
                   e["properties"]["line_start"]) for e in mentioned) == [
        ("Method", "src/main/java/a/User.java", 5), ("Method", "src/main/java/c/Other.java", 5),
        ("Section", "README.md", 1)]


@pytest.mark.parametrize("project", ["acme", "Shop"])
def test_a_csharp_cref_links_its_method_when_the_code_is_indexed_under_a_solution(graph, tmp_path, project):
    """`--solution-name Shop` writes the C# ids as `csharp://Shop/<project>/...`: a doc comment's link is still
    looked up in its project's symbols, not the solution's -- also when the project is named as the solution."""
    _write(tmp_path, {LANGUAGES["csharp"][0]: LANGUAGES["csharp"][1]})
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name=project, solution_name="Shop",
                            deep="off", embed="off")
    rows = graph.query("MATCH (s:Method {name: 'Open'})-[r:MENTIONS]->(t) WHERE r.via = 'doc_link' "
                       "RETURN r.text, r.resolution, t.id ORDER BY r.text").result_set
    prefix = f"csharp://Shop/{project}/ns/acme.class.accountcs"
    assert rows == [["AccountCs", "scope", prefix], ["Close(int)", "scope", prefix + ".method.close(int)"]]
