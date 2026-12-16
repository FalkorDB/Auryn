"""The reStructuredText parser (docutils): section titles and levels, section spans, skipped
literal/code/comment blocks, code names (literals, roles, default role, kernel auto-markup, kernel-doc
and C-domain directives), links (:doc:, toctree, include, :ref:) and labels. Pure -- no FalkorDB."""

from __future__ import annotations

from auryn.ingestors.docs.rst_parser import make_id, parse_rst, parse_rst_labels


def _titles(doc):
    return [(s.level, s.title) for s in doc.sections]


_GUIDE = """\
.. SPDX-License-Identifier: GPL-2.0

=============
Socket guide
=============

Intro text.

Setup
=====

Call ``sock_init()`` first.

Tuning
------

Use :c:func:`sock_tune` on a :c:type:`struct sock_opts <sock_opts>`.

Limits
======

Done.
"""


def test_titles_levels_and_spans():
    doc = parse_rst(_GUIDE)
    # Levels follow first appearance: overlined `=` first, then underlined `=`, then `-`.
    assert _titles(doc) == [(1, "Socket guide"), (2, "Setup"), (3, "Tuning"), (2, "Limits")]
    assert doc.title == "Socket guide"
    guide, setup, tuning, limits = doc.sections
    assert (guide.line_start, guide.line_end) == (3, 7)  # starts at the overline; trailing blanks dropped
    assert (setup.line_start, setup.line_end) == (9, 12)
    assert setup.text == "Setup\n=====\n\nCall ``sock_init()`` first."
    assert (limits.line_start, limits.line_end) == (19, 22)


def test_comment_is_not_preamble_text():
    doc = parse_rst(_GUIDE)
    assert doc.preamble == "" and doc.preamble_line == 0


def test_ids_like_docutils():
    assert make_id("Temporary access") == "temporary-access"
    assert make_id("/proc/sys/net/ipv4/* Variables") == "proc-sys-net-ipv4-variables"
    assert make_id("Café & Co.") == "cafe-co"
    doc = parse_rst("Setup\n=====\n\nSetup\n=====\n")
    assert [s.key for s in doc.sections] == ["setup", "setup-1"]


def test_code_names_from_literals_roles_and_auto_markup():
    doc = parse_rst(_GUIDE)
    assert doc.sections[1].code_spans == ("sock_init()",)
    assert doc.sections[2].code_spans == ("sock_tune", "sock_opts")
    prose = parse_rst("Title\n=====\n\nThe ``struct sk_buff`` goes to dev_queue_xmit(); see struct net_device and `skb->len`.\n")
    assert prose.sections[0].code_spans == ("sk_buff", "dev_queue_xmit()", "net_device", "skb->len")


def test_hyperlink_references_are_not_code():
    doc = parse_rst("Title\n=====\n\nSee `the RFC <https://example.org/rfc>`_ and `Foo`_.\n")
    assert doc.sections[0].code_spans == ()


def test_literal_blocks_code_blocks_and_comments_are_skipped():
    text = """\
Title
=====

Example::

    Not a title
    ===========
    call_me()

.. code-block:: c

    hidden_call();

..
   A comment naming secret_call()

Visible visible_call().
"""
    doc = parse_rst(text)
    assert _titles(doc) == [(1, "Title")]
    assert doc.sections[0].code_spans == ("visible_call()",)


def test_prose_directives_keep_their_body():
    doc = parse_rst("Title\n=====\n\n.. note::\n   :class: x\n\n   Use ``noted_call()`` here.\n")
    assert doc.sections[0].code_spans == ("noted_call()",)


def test_kernel_doc_and_c_domain_directives_name_code():
    text = """\
API
===

.. kernel-doc:: net/core/dev.c
   :functions: dev_open dev_close

.. c:function:: int netif_rx(struct sk_buff *skb)

   Receive a packet.

.. c:macro:: NETIF_F_SG
"""
    doc = parse_rst(text)
    assert doc.sections[0].code_spans == (
        "net/core/dev.c", "dev_open()", "dev_close()", "netif_rx()", "NETIF_F_SG",
    )


def test_doc_and_toctree_links_resolve_to_rst_files():
    text = """\
Index
=====

See :doc:`ip-sysctl` and :doc:`the FAQ </process/faq>`.

.. toctree::
   :maxdepth: 2

   af_xdp
   Bonding <bonding>
   *
.. include:: ../disclaimer.rst
"""
    doc = parse_rst(text, "Documentation/networking/index.rst", "Documentation")
    assert doc.sections[0].links == (
        "/Documentation/networking/ip-sysctl.rst",
        "/Documentation/process/faq.rst",
        "/Documentation/networking/af_xdp.rst",
        "/Documentation/networking/bonding.rst",
        "/Documentation/disclaimer.rst",
    )


def test_doc_links_need_a_path():
    assert parse_rst("Index\n=====\n\nSee :doc:`ip-sysctl`.\n").sections[0].links == ()


def test_ref_links_and_labels():
    text = """\
.. _top:

Guide
=====

See :ref:`the tuning part <tuning>` and :ref:`elsewhere`.

.. _tuning:

Tuning
------

.. _inline-label:

Text.
"""
    doc, labels = parse_rst_labels(text, "docs/guide.rst", "docs")
    assert doc.sections[0].links == ("ref:tuning", "ref:elsewhere")
    assert labels == {"top": "guide", "tuning": "tuning", "inline-label": "tuning"}


def test_relative_embedded_targets_are_links():
    doc = parse_rst("Title\n=====\n\nRead `the guide <guide.rst>`_ or `site <https://x.org>`_.\n")
    assert doc.sections[0].links == ("guide.rst",)


def test_simple_table_rules_are_not_titles():
    doc = parse_rst("Title\n=====\n\n=====  =====\nA      B\n=====  =====\n1      2\n=====  =====\n")
    assert _titles(doc) == [(1, "Title")]


def test_no_titles_is_all_preamble():
    doc = parse_rst("Just text with ``a_call()``.\n")
    assert doc.sections == ()
    assert doc.preamble == "Just text with ``a_call()``."
    assert doc.preamble_code_spans == ("a_call()",)


def test_names_over_two_lines_and_kernel_doc_lists_over_two_lines():
    text = """\
API
===

The ``struct
sk_buff`` holds the packet.

.. kernel-doc:: net/core/dev.c
   :functions: dev_open
               dev_close
"""
    assert parse_rst(text).sections[0].code_spans == ("sk_buff", "net/core/dev.c", "dev_open()", "dev_close()")


def test_named_reference_is_a_link_where_it_is_used():
    text = "One\n===\n\nSee the guide_.\n\nTwo\n===\n\n.. _guide: guide.rst\n.. _unused: unused.rst\n"
    one, two = parse_rst(text).sections
    assert one.links == ("guide.rst",)
    assert two.links == ()


def test_parse_leaves_docutils_as_it_found_it():
    from docutils.parsers.rst import directives, roles

    before = (dict(directives._directives), dict(roles._roles))
    doc = parse_rst(".. default-role:: math\n.. role:: custom\n\nTitle\n=====\n\n`x_name` and :func:`f`.\n")
    assert (dict(directives._directives), dict(roles._roles)) == before
    assert doc.sections[0].code_spans == ("x_name", "f")


def test_a_docutils_crash_keeps_the_text_and_logs_a_warning(monkeypatch, caplog):
    from auryn.ingestors.docs import rst_parser

    def crash(text):
        raise RuntimeError("docutils bug")

    monkeypatch.setattr(rst_parser, "_doctree", crash)
    with caplog.at_level("WARNING", logger="auryn.ingestors.docs.rst_parser"):
        doc = parse_rst("Title\n=====\n\nSome ``text``.\n", "docs/guide.rst")
    assert (doc.title, doc.sections, doc.preamble) == ("", (), "Title\n=====\n\nSome ``text``.")
    assert [(r.levelname, r.exc_info is not None) for r in caplog.records] == [("WARNING", True)]
    assert "docs/guide.rst" in caplog.records[0].getMessage()
