"""The Markdown parser (pulldown-cmark, through pyromark): headings (ATX + setext), sections and their line
spans, GitHub anchors, fences/comments, code spans and links; and the link-target helpers. Pure -- no
FalkorDB."""

from __future__ import annotations

import time

import pytest

from auryn.core.graph_model import GraphEdge
from auryn.ingestors.docs.build import build_graph
from auryn.ingestors.docs.file_parser import parse_source
from auryn.ingestors.docs.links import line_range, resolve_path, split_target


def _titles(doc):
    return [(s.level, s.title) for s in doc.sections]


def test_atx_headings_and_section_spans():
    doc = parse_source("# Billing\n\nCharges cards.\n\n## Refunds ##\nGive money back.\n\n")
    assert _titles(doc) == [(1, "Billing"), (2, "Refunds")]
    billing, refunds = doc.sections
    assert (billing.line_start, billing.line_end) == (1, 3)  # trailing blank lines are not the section's
    assert (refunds.line_start, refunds.line_end) == (5, 6)
    assert refunds.text == "## Refunds ##\nGive money back."


def test_not_headings():
    doc = parse_source("#hashtag\n    # indented code\n#5 bolt\n")
    assert doc.sections == ()


def test_setext_headings():
    doc = parse_source("Billing\n=======\n\nRefunds\nand returns\n---\ntext\n")
    assert _titles(doc) == [(1, "Billing"), (2, "Refunds and returns")]
    assert doc.sections[1].line_start == 4


def test_thematic_break_is_not_a_heading():
    doc = parse_source("# A\n\n---\n\n- item\n---\n")
    assert _titles(doc) == [(1, "A")]


def test_fences_and_comments_hide_headings_spans_and_links():
    doc = parse_source(
        "# Real\n"
        "```python\n# not a heading\nx = `not_a_span` [x](y.py)\n```\n"
        "~~~~\n```\n# still code\n~~~~\n"
        "<!--\n# hidden\n-->\n"
        "after `kept`\n"
    )
    assert _titles(doc) == [(1, "Real")]
    assert doc.sections[0].code_spans == ("kept",)
    assert doc.sections[0].links == ()


def test_front_matter_title_and_preamble():
    doc = parse_source("---\ntitle: \"Billing guide\"\ntags: [a]\n---\nIntro naming `charge()`.\n\n# Billing\n")
    assert doc.title == "Billing guide"
    assert doc.preamble == "Intro naming `charge()`."
    assert doc.preamble_code_spans == ("charge()",)
    assert doc.sections[0].line_start == 7  # line numbers count the front matter


def test_a_leading_thematic_break_is_not_front_matter():
    doc = parse_source("---\n# Intro\nText naming `charge()`.\n\n---\n\n# Billing\n")
    assert [s.title for s in doc.sections] == ["Intro", "Billing"]
    assert doc.sections[0].code_spans == ("charge()",)
    assert parse_source("---\n---\n# One\n").sections[0].line_start == 3  # empty front matter is still one


def test_front_matter_in_the_yaml_forms_a_parser_accepts():
    doc = parse_source('---\ntitle: Guide\n"og:image": yes\ntags: [\n  a, b\n]\n---\n# Body\n')
    assert doc.title == "Guide" and [s.title for s in doc.sections] == ["Body"]
    # A comment and a key read as YAML: front matter, as GitHub, Jekyll and Hugo read it too.
    assert [s.title for s in parse_source("---\n# Intro\nStatus: stable\n---\n# Body\n").sections] == ["Body"]


@pytest.mark.parametrize("line", ['"title": Guide', "'title': Guide", 'title : Guide', '"title": "Guide"'])
def test_front_matter_title_is_read_however_its_key_is_written(line):
    # Regression: only a bare `title:` was read, so these pages took their first heading as the title.
    assert parse_source(f"---\nsubtitle: No\n{line}\n---\n# Body\n").title == "Guide"


def test_after_a_blank_line_a_heading_is_no_yaml_comment():
    # Regression: `## Install` passed for a comment and `Note:` for a key, so the section was dropped.
    doc = parse_source("---\n\n## Install\n\nNote: run `install_all`.\n\n---\n\n## Next\n")
    assert [(s.title, s.code_spans) for s in doc.sections] == [("Install", ("install_all",)), ("Next", ())]
    # Keys alone are front matter there too: Hugo reads them, and sites open their pages this way.
    doc = parse_source('---\n\ntitle: "Tasks"\nweight: 6\n\n---\n\n# Body\n')
    assert doc.title == "Tasks" and [s.title for s in doc.sections] == ["Body"]
    # So is a key with a comment after it.
    doc = parse_source('---\n\ntitle: "Tasks"\n# description: hidden\n---\n\n# Body\n')
    assert doc.title == "Tasks" and [s.title for s in doc.sections] == ["Body"]


@pytest.mark.parametrize("value", [">", "|", ">-", "|2-", "> # folded"])
def test_a_title_written_as_a_block_is_the_lines_under_it(value):
    # Regression: the title was the indicator (`>`), and the first heading was not taken instead.
    assert parse_source(f"---\ntitle: {value}\n  Big\n\n  guide\ntags: a\n---\n# Body\n").title == "Big guide"
    assert parse_source(f"---\ntitle: {value}\ntags: a\n---\n# Body\n").title == "Body"


@pytest.mark.parametrize("read", [lambda text: ("\ufeff" + text).encode(), lambda text: "\ufeff" + text])
def test_a_byte_order_mark_is_no_part_of_the_first_line(read):
    # Regression: the first heading was lost, and front matter became a section of its own.
    doc = parse_source(read("# Setup\ntext\n"))
    assert doc.title == "Setup" and [(s.title, s.line_start) for s in doc.sections] == [("Setup", 1)]
    doc = parse_source(read("---\ntitle: Guide\n---\n# Body\n"))
    assert doc.title == "Guide" and [s.title for s in doc.sections] == ["Body"]


def test_title_falls_back_to_first_h1():
    assert parse_source("intro\n\n## Two\n# One\n").title == "One"


def test_document_without_headings_is_all_preamble():
    doc = parse_source("Just a note about `run_job()`.\n")
    assert doc.sections == ()
    assert doc.preamble == "Just a note about `run_job()`."


def test_anchors_follow_github():
    doc = parse_source("## Setup & Run\n## `charge_card()` [link](x.md)\n## Héllo Wörld\n## <em>Tagged</em> name\n")
    assert [s.anchor for s in doc.sections] == ["setup--run", "charge_card-link", "héllo-wörld", "tagged-name"]
    doc = parse_source("## Setup\n## Setup\n## Setup\n## !!!\n## ???\n")
    assert [s.anchor for s in doc.sections] == ["setup", "setup-1", "setup-2", "", ""]
    assert [s.key for s in doc.sections] == ["setup", "setup-1", "setup-2", "_", "_-1"]


def test_heading_titles_and_anchors_are_the_rendered_text():
    """A heading's title is the text as it renders -- `<T>` in a code span and an escaped `&lt;u8&gt;` are
    text, not tags -- and its anchor drops the brackets, as GitHub's does."""
    doc = parse_source("## `Option<T>`\n## Vec&lt;u8&gt;\n## [Guide](guide.md) <em>new</em>\n")
    assert [(s.title, s.anchor) for s in doc.sections] == [
        ("Option<T>", "optiont"), ("Vec<u8>", "vecu8"), ("Guide new", "guide-new")]


def test_code_spans_and_links():
    doc = parse_source(
        "# Use\n"
        "Call `` `quoted` `` and `charge_card(amount)` then `charge_card(amount)` again.\n"
        "See [the guide](docs/guide.md#install \"title\"), ![img](logo.png), and `[not](a-link.md)`.\n"
        "Billing is [here][ref].\n"
        "\n"
        "# Links\n"
        "[ref]: ../src/billing.py#L10\n"
        "[unused]: ../src/unused.py\n"
    )
    use, defs = doc.sections
    assert use.code_spans == ("`quoted`", "charge_card(amount)", "[not](a-link.md)")
    # A reference link belongs to the section that uses it; a definition nothing uses is no link.
    assert use.links == ("docs/guide.md#install", "../src/billing.py#L10")
    assert defs.links == ()


def test_heading_code_span_is_named_by_its_section():
    (s,) = parse_source("## `Billing.charge`\nbody\n").sections
    assert s.title == "Billing.charge"
    assert s.code_spans == ("Billing.charge",)


def test_crlf_input():
    doc = parse_source(b"# One\r\ntext\r\n## Two\r\n")
    assert _titles(doc) == [(1, "One"), (2, "Two")]


def test_resolve_path():
    assert resolve_path("docs/guide.md", "../src/billing.py") == "src/billing.py"
    assert resolve_path("docs/guide.md", "/src/billing.py") == "src/billing.py"
    assert resolve_path("docs/guide.md", "") == "docs/guide.md"
    assert resolve_path("README.md", "../outside.py") is None


def test_split_target_decodes_the_path_and_the_fragment():
    assert split_target("../a%20b.md?x=1#h%C3%A9llo") == ("../a b.md", "héllo")


def test_an_escaped_fragment_links_its_heading():
    guide = parse_source("# Guide\n## Héllo\n")
    readme = parse_source("# Readme\nSee [it](guide.md#h%C3%A9llo).\n")
    links = [e.to_key["id"] for e in build_graph([("README.md", readme), ("guide.md", guide)], "docs://demo")
             if isinstance(e, GraphEdge) and e.rel_type == "LINKS_TO"]
    assert links == ["docs://demo/doc/guide.md#héllo"]


def test_line_range():
    assert line_range("L40") == (40, 40)
    assert line_range("L40-L52") == (40, 52)
    assert line_range("L40C3-L52C1") == (40, 52)
    assert line_range("install") is None


def test_mkdocs_notes_and_tabs_read_as_prose():
    doc = parse_source(
        "# Notes\n"
        "!!! note \"Use `charge()`\"\n"
        "    Call `inside_note()` here.\n"
        "\n"
        "=== \"Python\"\n"
        "\n"
        "    ```python\n"
        "    from pkg.mod import Thing\n"
        "    ```\n"
        "\n"
        "??? tip\n"
        "    Folded `folded_name`.\n"
    )
    (notes,) = doc.sections
    assert notes.code_spans == ("charge()", "inside_note()", "folded_name")
    assert notes.imports == ("pkg.mod.Thing",)
    assert (notes.line_start, notes.line_end) == (1, 12)


def test_fences_in_lists_spans_over_two_lines_and_html_blocks():
    doc = parse_source(
        "# List\n"
        "1. Step:\n"
        "\n"
        "    ```python\n"
        "    from a.b import C\n"
        "    ```\n"
        "\n"
        "2. A name broken `over\n"
        "   two` lines.\n"
        "\n"
        "<div>\n"
        "`not_in_html`\n"
        "</div>\n"
    )
    (s,) = doc.sections
    assert s.imports == ("a.b.C",)
    assert s.code_spans == ("over two",)


def test_a_js_import_over_several_lines_names_each_of_its_names():
    doc = parse_source(
        "# Usage\n"
        "```ts\n"
        "import {\n"
        "  Store,\n"
        "  save as persist,\n"
        '} from "./store";\n'
        "import type {\n"
        "  Row\n"
        "}\n"
        "  from './rows';\n"
        "import {\n"
        "  createRouter,\n"
        '} from "external-router";\n'
        "```\n"
    )
    (s,) = doc.sections
    assert s.imports == ("./store::Store", "./store::save", "./rows::Row")


def test_comments_in_a_js_import_hide_none_of_its_names():
    # Regression: the lines were joined with their comments, and only `A` and `D` were read.
    doc = parse_source(
        "# Usage\n"
        "```js\n"
        "import {\n"
        "  A, // the } first\n"
        "  B, /* } and\n"
        "  more */ C /* c */,\n"
        "  D\n"
        "} // from here\n"
        "  from './x//y' // done\n"
        "import { E /* e */ } from './e';\n"
        "```\n"
    )
    assert doc.sections[0].imports == ("./x//y::A", "./x//y::B", "./x//y::C", "./x//y::D", "./e::E")
    # `/*` outside an import is no comment to read on from: a glob in an example with no language.
    doc = parse_source("# Usage\n```\nrm -rf build/*\nimport { A } from './x'\n```\n")
    assert doc.sections[0].imports == ("./x::A",)


@pytest.mark.parametrize("info", ["ts", ""])
@pytest.mark.parametrize("code", [
    "/*\nimport { Old } from './old'\n*/\nimport { A } from './a'",
    "/* two\nlines */ import { A } from './a'",
    "import { A } from './a' /* was:\nimport { Old } from './old' */",
    "import {\n  A\n} from './a' /*\nimport { Old } from './old'\n*/",
    "import {\n  A\n}\nfrom './a' /*\nimport { Old } from './old'\n*/",
    "import { A/* was\nOld */ } from './a'",
    "const half = n! / 2 /* or\nimport { Old } from './old'\n*/\nimport { A } from './a'",
    "const half = n\n  / 2;/* or\nimport { Old } from './old'\n*/\nimport { A } from './a'",
    "<p>Don't</p> {/* was\nimport { Old } from './old'\n*/}\nimport { A } from './a'",
    "start()/* was\nimport { Old } from './old'\n*/\nimport { A } from './a'",
    "/* was\nimport { Old } from './old'\nconst all = 'src/*.ts' // or lib/*\n*/\nimport { A } from './a'",
    "/*\nimport { Old } from './old'\n * Files: src/*.ts\n*/\nimport { A } from './a'",
    "/**\nimport { Old } from './old' /* disabled */\nimport { A } from './a'",
    "const all = [/\\/*$/, `\n`] /* was\nimport { Old } from './old'\n*/\nimport { A } from './a'",
])
def test_a_js_import_inside_a_comment_names_nothing(info, code):
    # Regression: each line was read as if no comment were open.
    doc = parse_source(f"# Usage\n```{info}\n{code}\n```\n")
    assert doc.sections[0].imports == ("./a::A",)


@pytest.mark.parametrize("code", [
    "const all = `src/*.ts`", "const all = 'src/*.ts'", "// all of src/*", "/* see #12 */",
    'const all = "\\"src/*.ts\\""', "const all = '\\'src/*.ts\\''", "const all = `\\`src/*.ts\\``",
    "const all = `\n/*.ts\n`", "const all = `\nsrc/*.ts`", "const all = `in ${`src/*.ts`}`",
    "const all = `in ${`${dir}/*`}`", "const all = 'in \\\nsrc/*.ts'", 'const all = "in \\\nsrc/*.ts"',
    "const part = obj.return / 'a/b/*'.length",
    "const dir = path.replace(/\\/*$/, '')", "const isGlob = (path) => /[/*]/.test(path)", "return /[^/*]/", "  /[/*]/",
    "if (ready) /[/*]/.test(path)", "const all = 'in ' + /[/*]/.source", "const re = /[ /*]/",
    "const re = /[{/*]/", "rm build/*", "const all = 'in \\\n /*'", 'const all = "in \\\n /*"',
])
@pytest.mark.parametrize("end", [
    "/* the end */", "// it ends with */", "const end = '*/'", "glob('**/*.ts')", "ls **/*.ts",
])
def test_what_only_looks_like_an_open_comment_hides_no_import(code, end):
    for info in ("ts", ""):
        doc = parse_source(f"# Usage\n```{info}\n{code}\nimport {{ A }} from './a'\n{end}\n```\n")
        assert doc.sections[0].imports == ("./a::A",)


def test_a_backtick_in_a_regular_expression_hides_no_import():
    doc = parse_source("# Usage\n```ts\nconst tick = /`/\nimport { A /* one */ } from './a'\n```\n")
    assert doc.sections[0].imports == ("./a::A",)


def test_a_js_import_from_a_package_names_none_of_the_projects_code():
    doc = parse_source(
        "# Usage\n"
        "```ts\n"
        'import { buildRouter } from "external-router";\n'
        "import Local, { helper as h } from './local';\n"
        "import { up } from '../up';\n"
        'import { Button } from "@/components/Button";\n'
        "import { tool } from '~/lib/tool';\n"
        'import { Card } from "@acme/ui";\n'
        "```\n"
    )
    (s,) = doc.sections
    # not `buildRouter` or `Card`: another package's code; `@/` and `~/` are the project's path aliases.
    # Not `Local`: a default import's name is a local alias, not the name the module exports.
    assert s.imports == ("./local::helper", "../up::up", "@/components/Button::Button", "~/lib/tool::tool")


def test_a_long_run_of_spaces_in_an_import_is_read_quickly():
    """The import patterns allow any space between words; thousands of them (a crafted or a generated file)
    must not make a line take seconds."""
    gap = " " * 4000
    lines = [f'import {gap}{{ Store }}{gap}from "./store";', f"import {{{gap}", f"  save{gap}", f"}}{gap}from './save'",
             f"import {gap}type{gap}nothing{gap}"]
    started = time.monotonic()
    doc = parse_source("# Usage\n```ts\n" + "\n".join(lines) + "\n```\n")
    assert doc.sections[0].imports == ("./store::Store", "./save::save")
    assert time.monotonic() - started < 2
