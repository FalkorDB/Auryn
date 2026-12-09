"""The explaining comments read out of a function's stored source (core/comments.py): which comment
blocks count as explaining, where each starts, and the one quoted as the reason for a match."""

from __future__ import annotations

from auryn.core import comments

PY = '''def pick(request, response):
    """Return the URL to follow.

    # Not a comment: a line of the docstring.
    """
    # helpers
    location = response.headers["Location"]
    # Facilitate relative 'Location' headers, as allowed by RFC 7231.
    # (e.g. '/path' instead of 'http://host/path')
    url = join(request.url, location)  # an end-of-line note is not a block
    # NOTE: keep the fragment
    url = url.with_fragment(location)
    # noqa: E501
    # type: ignore
    check(url)
    # x = old_join(url)
    # return x
    return url
'''


def test_explaining_python_blocks_are_kept_with_their_line():
    found = comments.blocks(PY, "pkg/client.py")
    assert [b.offset for b in found] == [7, 10]
    assert found[0].text == ("Facilitate relative 'Location' headers, as allowed by RFC 7231. "
                             "(e.g. '/path' instead of 'http://host/path')")
    assert found[1].text == "NOTE: keep the fragment"  # one short line, but it has a marker


def test_labels_pragmas_docstring_lines_and_commented_out_code_are_not_kept():
    texts = " | ".join(b.text for b in comments.blocks(PY, "pkg/client.py"))
    for gone in ("helpers", "Not a comment", "noqa", "type: ignore", "old_join", "end-of-line"):
        assert gone not in texts


def test_slash_and_star_blocks_in_c_like_languages():
    java = '''public Channel bind(SocketAddress local) {
        // Bind on the event loop: a bind from another thread would race
        // with the registration that is still in flight.
        ChannelPromise promise = newPromise();
        // eslint-disable-next-line
        check(promise);
        /* The promise is completed by the loop,
         * never by the caller. */
        return loop.bind(local);
    }'''
    found = comments.blocks(java, "transport/Channel.java")
    assert [(b.offset, b.text) for b in found] == [
        (1, ("Bind on the event loop: a bind from another thread would race with the registration that is "
             "still in flight.")),
        (6, "The promise is completed by the loop, never by the caller."),
    ]
    go = "func Serve() {\n\t// Serve until the listener closes; Accept errors after that are expected and ignored.\n}"
    assert [b.offset for b in comments.blocks(go, "srv/serve.go")] == [1]  # one line, but 12+ words


def test_a_block_offset_counts_newlines_only_as_the_file_lines_do():
    # a form feed between functions is no line break to Read or to the ingestor's line numbers
    source = "def pick():\n    x = 1\n\f\n    # NOTE: keep the fragment\n    return x"
    assert [b.offset for b in comments.blocks(source, "pkg/client.py")] == [3]


def test_a_file_type_without_known_comment_syntax_gives_none():
    assert comments.blocks("x = 1\n# a long comment of many words that would otherwise count here\n", "a.unknown") == []
    assert comments.blocks("x\n# long enough comment of twelve words or so to be kept here\n", None) == []


def test_best_picks_the_block_sharing_most_words_then_the_rarer_ones():
    found = comments.blocks(PY, "pkg/client.py")
    block, said = comments.best(found, ["relative", "header", "fragment"])
    assert block is found[0] and said == ["relative", "header"]
    one = [comments.Block(1, "handle the header here"), comments.Block(5, "the relative path")]
    assert comments.best(one, ["handl", "relative"])[0] is one[1]  # one word each: the longer word wins
    assert comments.best(found, ["missing"]) == (None, [])


def test_quote_gives_the_file_line_and_cuts_long_text_at_a_word():
    b = comments.blocks(PY, "pkg/client.py")[0]
    assert comments.quote(b, 517) == ("comment L524: Facilitate relative 'Location' headers, as allowed by RFC "
                                      "7231. (e.g. '/path' instead of …")
    assert comments.quote(b, None).startswith("comment in the body: Facilitate")


def test_a_triple_quote_inside_a_trailing_comment_opens_no_string():
    src = ('def f():\n    x = 1  # a """ in a comment\n'
           "    # Retry once: the first call can race the cache warm-up after a deploy.\n    return x\n")
    assert [b.offset for b in comments.blocks(src, "pkg/m.py")] == [2]


def test_a_hash_inside_a_python_string_starts_no_comment():
    src = ('def f():\n    """Return the #1 item."""\n    x = "a # b"\n'
           "    # NOTE: retry once\n    return x\n")
    assert [b.text for b in comments.blocks(src, "pkg/m.py")] == ["NOTE: retry once"]
