"""core.doclinks: the links to code each language's standard doc parser finds in a cleaned doc comment.

Each case is one the language's own doc tool (javac, Roslyn, tsc, rustdoc, go/doc, Dokka, swift-markdown,
Documenter, Sphinx / mkdocs-autorefs) decides the same way: a link it makes is found, text it leaves as
text is not."""

from __future__ import annotations

import sys

import pytest

from auryn.core.doclinks import (
    STANDARDS,
    _ts_language,
    doc_links,
    doc_links_property,
    doc_properties,
    link_targets,
    signature_key,
)


def targets(doc: str, standard: str) -> list[str]:
    return [link.target for link in doc_links(doc, standard)]


# --------------------------------------------------------------------------- javadoc

def test_javadoc_links_see_and_throws():
    doc = ("Converts it; see {@link Foo#bar(int, String) the bar} and {@linkplain Baz}.\n"
           "Not {@code Qux} or <code>Quux</code>.\n\n"
           "@see Other#thing\n@see \"a book\"\n@see <a href=\"https://x\">x</a>\n"
           "@throws IOException if it fails")
    assert targets(doc, "javadoc") == ["Foo#bar(int,String)", "Baz", "Other#thing", "IOException"]
    assert [link.kind for link in doc_links(doc, "javadoc")] == ["link", "link", "see", "throws"]


def test_javadoc_parameters_keep_types_only():
    """A parameter may carry a name after its type; only the type picks the overload."""
    doc = "See {@link java.util.List#add(int index, E element)} and {@link #Gson()}."
    assert targets(doc, "javadoc") == ["java.util.List#add(int,E)", "#Gson()"]


def test_javadoc_reference_wrapped_over_two_lines():
    doc = "Calls {@link Gson#toJson(Object,\nAppendable)} here."
    assert targets(doc, "javadoc") == ["Gson#toJson(Object,Appendable)"]


@pytest.mark.parametrize(("doc", "standard", "links"), [
    ("Fails.\n\n@exception IOException when closed", "javadoc", [("IOException", "throws")]),
    ("Fails.\n\n@exception IllegalStateException when closed", "kdoc", [("IllegalStateException", "throws")]),
    ("Use {@linkplain Foo the foo}.", "jsdoc", [("Foo", "link")]),
    ('<permission cref="Acct.Open">who may</permission>', "xmldoc", [("Acct.Open", "cref")]),
])
def test_tag_forms_in_the_module_table(doc, standard, links):
    assert [(link.target, link.kind) for link in doc_links(doc, standard)] == links


def test_javadoc_link_line_is_the_doc_line():
    assert [link.line for link in doc_links("First.\n\nThen {@link Foo}.", "javadoc")] == [2]


# --------------------------------------------------------------------------- JSDoc / TSDoc

def test_jsdoc_links():
    doc = ("Use {@link Foo.bar}, {@link Baz | the baz}, {@linkcode Qux label} and {@link module:pkg/mod}.\n"
           "Not {@link https://example.com} or {@link #anchor}.\n"
           "@see Other\n@see {@link Wrapped}")
    assert targets(doc, "jsdoc") == ["Foo.bar", "Baz", "Qux", "pkg/mod", "Other", "Wrapped"]


# --------------------------------------------------------------------------- C# XML doc

def test_xmldoc_crefs():
    doc = ('<summary>See <see cref="T:System.Object"/> and <see cref="Close(int)"/>.</summary>\n'
           '<seealso cref="M:Acme.Account.Open(System.Int32,System.String)"/>\n'
           '<exception cref="ArgumentException">bad</exception>\n'
           '<see href="https://example.com">not code</see> <see langword="null"/>\n'
           '<see cref="List{T}.Add(T)"/>')
    assert targets(doc, "xmldoc") == ["System.Object", "Close(int)", "Acme.Account.Open(System.Int32,System.String)",
                                      "ArgumentException", "List.Add(T)"]


def test_xmldoc_broken_xml_keeps_the_links_before_the_break():
    assert targets('<see cref="Foo"/> <b>unclosed <see cref="Bar"/>', "xmldoc") == ["Foo", "Bar"]
    assert targets('<see cref="Foo"/> </i> <see cref="Bar"/>', "xmldoc") == ["Foo"]


# --------------------------------------------------------------------------- Markdown family

def test_kdoc_brackets_and_tags():
    doc = ("Opens it; see [close], [the account][Account] and [Account.balance].\n"
           "Not `[inCode]`, not [a link](https://x).\n\n"
           "```kotlin\nval x = list[index]\n```\n\n"
           "@see Ledger\n@throws IllegalStateException when closed\n@sample samples.openSample")
    assert targets(doc, "kdoc") == ["close", "Account", "Account.balance", "Ledger", "IllegalStateException",
                                    "samples.openSample"]


def test_kdoc_a_tag_inside_an_indented_example_is_code():
    doc = "Example, é:\n\n    @throws Ignored in the example\n\n```\n@see AlsoIgnored\n```\n\n@see Ledger"
    links = doc_links(doc, "kdoc")
    assert [(link.target, link.line) for link in links] == [("Ledger", 8)]


def test_kdoc_backticks_only_quote_a_name():
    """Dokka reads [`when`] as the name `when`: the backticks are not part of the target."""
    doc = "See [`when`] and [Account.`open`].\n\n@see `close`"
    assert targets(doc, "kdoc") == ["when", "Account.open", "close"]


def test_rustdoc_intra_doc_links():
    doc = ("See [`Self::close`], [Account], [the ledger](crate::ledger::Ledger) and [struct@Account].\n"
           "Also [`Vec<T>`], [`open()`] and [`u32`] (a primitive) and [web](https://example.com).\n\n"
           "    let not_a_link = [Account];\n")
    assert targets(doc, "rustdoc") == ["Self::close", "Account", "Account", "crate::ledger::Ledger", "Vec", "open()"]


def test_rustdoc_reference_definitions_name_the_path():
    """rustdoc resolves a reference definition's destination as a path, like an inline link's."""
    doc = ("Use the [`set_len`] method, [the buffer][buf], [`Chain`][] and [the site].\n\n"
           "[`set_len`]: BytesMut::set_len\n[buf]: crate::buf::Buf\n[`Chain`]: Chain\n"
           "[the site]: https://example.com\n")
    assert targets(doc, "rustdoc") == ["BytesMut::set_len", "crate::buf::Buf", "Chain"]
    assert [link.line for link in doc_links(doc, "rustdoc")] == [0, 0, 0]


def test_rustdoc_macro_and_function_links_keep_their_kind():
    """`seq!` names a macro and `parse()` a function, not a same-named module (rustdoc's reading)."""
    assert targets("[`seq!`], [dispatch!()], [macro@args] and [`crate::seq!`].", "rustdoc") == [
        "seq!", "dispatch!", "args!", "crate::seq!"]
    assert targets("[`parse()`], [fn@parse] and [crate::parse()].", "rustdoc") == [
        "parse()", "parse()", "crate::parse()"]


def test_godoc_links():
    doc = ("Open opens it; see [Account.Close], [bytes.Buffer] and [*Ledger].\n"
           "Not [lowercase words] or [1].\n\n    x := m[Key]\n")
    assert targets(doc, "godoc") == ["Account.Close", "bytes.Buffer", "Ledger"]


def test_godoc_brackets_inside_code_words_are_not_links():
    """go/doc links brackets set off by a space or punctuation only, and a name without a dot only
    when it is exported: an index or a map type in a doc comment is code."""
    doc = "Gets s[i] from a map[ast.Expr]T, see ([Account.Close]), [Ledger](x) and [json] or [count].\n"
    assert targets(doc, "godoc") == ["Account.Close", "Ledger"]


def test_godoc_an_import_path_is_a_package_link():
    doc = "Decodes with [encoding/json] and [encoding/json.Decoder], not m[a/b].\n"
    assert targets(doc, "godoc") == ["encoding/json", "encoding/json.Decoder"]


def test_docc_symbol_links():
    doc = "Opens it; see ``close()``, ``Account/balance-swift.property`` and ``init(_:)``.\nNot `single` backticks."
    assert targets(doc, "docc") == ["close", "Account/balance", "init"]


def test_docc_kind_suffixes_with_or_without_swift_are_dropped():
    doc = "See ``Color/red-enum.case``, ``Size/zero-type.property``, ``Foo/bar-swift.method`` and ``init(_:)-3xyz``."
    assert targets(doc, "docc") == ["Color/red", "Size/zero", "Foo/bar", "init"]


def test_documenter_ref_links():
    doc = "    open_account(a)\n\nSee [`close_account`](@ref), [the type](@ref AccountJl) and [`Base.sum`](@ref).\n"
    assert targets(doc, "documenter") == ["close_account", "Base.sum", "AccountJl"]


def test_pydoc_sphinx_roles_and_autorefs():
    doc = ("Opens it; see :meth:`AccountPy.close`, :py:class:`~bank.Ledger`, :func:`the f <bank.f>` and\n"
           ":class:`!NotLinked`. Also [the account][bank.AccountPy] and [`close`][] and [plain words].\n")
    assert targets(doc, "pydoc") == ["AccountPy.close", "bank.Ledger", "bank.f", "bank.AccountPy", "close"]


def test_pydoc_bracketed_words_without_a_reference_are_not_autorefs():
    """mkdocs-autorefs reads `[x][]` and `[text][x]`, never a lone `[x]`: an index in a docstring is not a
    link."""
    doc = "Reads settings[self.name] and [bank.Ledger], then [the ledger][bank.Ledger] and [`post`][]."
    assert targets(doc, "pydoc") == ["bank.Ledger", "post"]


def test_pydoc_reads_roles_inside_sphinx_prose_directives():
    """docutils does not know `seealso`, `deprecated` or the `version*` directives; their argument and body
    are prose, and their roles are links on their own lines."""
    doc = ("Summary.\n\n.. seealso:: :class:`bank.Ledger`\n\n.. deprecated:: 2.0\n   Use :func:`bank.open` instead.\n"
           "\n.. versionchanged:: 1.1 Takes :meth:`Acct.close`.\n")
    assert [(link.target, link.line) for link in doc_links(doc, "pydoc")] == [
        ("bank.Ledger", 2), ("bank.open", 5), ("Acct.close", 7)]


def test_pydoc_role_line_is_its_own_line():
    """docutils hands over a role with its paragraph's first line; the role keeps the line it is on."""
    doc = "Summary.\n\nOpens the account and\ncloses :class:`Ledger` and\n:meth:`Ledger.post`, :class:`Ledger`."
    assert [(link.target, link.line) for link in doc_links(doc, "pydoc")] == [
        ("Ledger", 3), ("Ledger.post", 4), ("Ledger", 4)]


def test_pydoc_roles_leave_docutils_tables_alone():
    """docutils' role and directive tables are process-wide, and the markdown plugin's `.rst` parse reads
    them: reading a docstring's Sphinx roles must register none there."""
    from docutils.parsers.rst import directives, roles

    before = (dict(roles._roles), dict(directives._directives))
    assert targets("The :property:`Acct.balance`, a :py:type:`Money`.", "pydoc") == ["Acct.balance", "Money"]
    assert (dict(roles._roles), dict(directives._directives)) == before
    # a docstring's own `.. role::` and `.. default-role::` register a role: put back after the parse
    assert targets(".. role:: custom\n.. default-role:: literal\n\nSee :class:`Acct`.", "pydoc") == ["Acct"]
    assert (dict(roles._roles), dict(directives._directives)) == before
    assert "property" not in roles._roles and "py:type" not in roles._roles


def test_pydoc_reads_an_admonition_body_as_markdown():
    """MkDocs renders an indented admonition body as Markdown, not as a code block."""
    assert targets("!!! note \"Title [word]\"\n    Body with [bank.Ledger][] here.", "pydoc") == ["bank.Ledger"]


def test_pydoc_reads_google_sections_as_prose():
    """griffe (mkdocstrings) reads the block under `Attributes:`, `Args:`, `Example:` as prose, so a link
    after a blank line inside it is a link, not indented code; doctests and fenced code stay code."""
    doc = ("Summary.\n"
           "\n"
           "Attributes:\n"
           "    ledger: The [ledger][bank.Ledger].\n"
           "\n"
           "    owner: Whether it is a [`AccountPy`][bank.AccountPy].\n"
           "\n"
           "Args:\n"
           "    amount: How much.\n"
           "\n"
           "        Rounded by [bank.round_cents][].\n"
           "\n"
           "Examples:\n"
           "    Uses [bank.open][].\n"
           "\n"
           "    >>> accounts[bank.not_a_link]\n"
           "    ```python\n"
           "    x = [bank.not_in_fence][]\n"
           "    ```\n"
           "\n"
           "Not a section, so indented code:\n"
           "\n"
           "    y = [bank.not_in_code][]\n")
    links = doc_links(doc, "pydoc")
    assert [(link.target, link.line) for link in links] == [
        ("bank.Ledger", 3), ("bank.AccountPy", 5), ("bank.round_cents", 10), ("bank.open", 13)]


# --------------------------------------------------------------------------- API

@pytest.mark.parametrize("standard", sorted(STANDARDS))
def test_no_marker_no_parser_no_links(standard):
    assert doc_links("A plain sentence.", standard) == []
    assert doc_links("A plain sentence.\n@param x the value", standard) == []
    assert doc_links("", standard) == []


@pytest.fixture
def parsers_not_installed(monkeypatch):
    for module in ("pyromark", "tree_sitter_javadoc"):
        monkeypatch.setitem(sys.modules, module, None)  # importing it now raises ImportError
    _ts_language.cache_clear()
    yield
    _ts_language.cache_clear()


def test_a_parser_not_installed_gives_no_links(parsers_not_installed):
    """No parser is required: a missing one makes its standard read no links (`doc` is still stored)."""
    assert doc_links("See [Account] and [bank.Ledger].", "rustdoc") == []
    assert doc_links("See {@link Account}.", "javadoc") == []
    assert _ts_language("tree_sitter_javadoc") is None  # remembered: the import is not retried per doc
    assert targets('<see cref="Account"/>', "xmldoc") == ["Account"]  # the other standards still read


def test_unknown_standard_reads_nothing():
    assert doc_links("{@link Foo} [Foo]", "doxygen") == []


def test_property_is_distinct_targets_or_none():
    assert link_targets("[A] and [B] and [A]", "rustdoc") == ["A", "B"]
    assert doc_links_property("[A] and [B] and [A]", "rustdoc") == ["A", "B"]
    # None (not []) so a re-emitted node drops a stale list: graph writes merge properties.
    assert doc_links_property("no links", "rustdoc") is None
    assert doc_links_property(None, "rustdoc") is None
    assert doc_properties("[A] and [B]", "rustdoc") == {"doc": "[A] and [B]", "doc_links": ["A", "B"]}
    assert doc_properties(None, "rustdoc") == {"doc": None, "doc_links": None}


def test_signature_key_compares_doc_params_with_id_params():
    assert signature_key("Object, java.lang.reflect.Type") == signature_key("object,type") == ("object", "type")
    assert signature_key("typetoken<?>,map<k, v>") == ("typetoken", "map")
    assert signature_key("ref int, params string[]") == ("int", "string[]")
    assert signature_key("System.Int32,System.Boolean") == signature_key("int,bool")
    assert signature_key("String...") == signature_key("string[]")
    assert signature_key("") == ()
