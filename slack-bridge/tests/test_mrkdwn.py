"""HTML (Plane) <-> mrkdwn (Slack)."""
from bridge.mrkdwn import (
    html_to_mrkdwn,
    mrkdwn_to_html,
    plane_mention_ids,
    slack_mention_ids,
    slack_text_to_plain,
)

PLANE_COMMENT = (
    '<p>hey <mention-component entity_name="user_mention" entity_identifier="u-1" id="m1"></mention-component> '
    '<strong>look </strong>at <a href="https://example.com/x" rel="noopener noreferrer">this</a> &amp; a &lt;tag&gt;</p>'
    "<ul><li><p>one</p></li><li><p>two</p><ul><li><p>nested</p></li></ul></li></ul>"
    "<ol><li>first</li><li>second</li></ol>"
    "<blockquote><p>quoted<br>line2</p></blockquote>"
    "<pre><code>x = 1 &lt; 2\n  y</code></pre>"
    "<h2>Head</h2><p>a <code>b</code> <em>c</em> <s>d</s></p>"
)


def test_html_to_mrkdwn_covers_plane_editor_output():
    out = html_to_mrkdwn(PLANE_COMMENT, lambda uid: "<@U1>" if uid == "u-1" else "@x")
    assert out == (
        "hey <@U1> *look* at <https://example.com/x|this> &amp; a &lt;tag&gt;\n\n"
        "• one\n• two\n    • nested\n\n"
        "1. first\n2. second\n\n"
        "> quoted\n> line2\n\n"
        "```\nx = 1 &lt; 2\n  y\n```\n\n"
        "*Head*\n\n"
        "a `b` _c_ ~d~"
    )


def test_html_to_mrkdwn_edge_cases():
    assert html_to_mrkdwn("") == ""
    assert html_to_mrkdwn("<p></p>") == ""
    assert html_to_mrkdwn("plain <b>bold</b>") == "plain *bold*"
    assert html_to_mrkdwn("<p>a</p><p>b</p>") == "a\n\nb"
    assert html_to_mrkdwn("<p>1 < 2 & 3 > 2</p>") == "1 &lt; 2 &amp; 3 &gt; 2"  # never raw <, >, &
    assert html_to_mrkdwn('<a href="javascript:alert(1)">x</a>') == "x"  # unsafe scheme: text only
    assert html_to_mrkdwn('<a href="https://a.b">https://a.b</a>') == "<https://a.b>"
    assert html_to_mrkdwn("<p><strong></strong>x</p>") == "x"  # empty marks vanish
    assert html_to_mrkdwn("<p><strong>unclosed</p>") == "unclosed"
    assert html_to_mrkdwn('<img src="https://a.b/i.png">') == "<https://a.b/i.png|image>"
    assert html_to_mrkdwn('<ul data-type="taskList"><li data-checked="true"><p>done</p></li>'
                          '<li data-checked="false"><p>todo</p></li></ul>') == "☑ done\n☐ todo"
    assert html_to_mrkdwn('<p><mention-component entity_name="user_mention" entity_identifier="u"></mention-component></p>') == "@someone"
    long = html_to_mrkdwn("<p>" + "x" * 5000 + "</p>", limit=100)
    assert len(long) == 100 and long.endswith("…")


def test_mrkdwn_to_html_formats_and_escapes():
    text = (
        "Hello *bold* and _it_ and ~no~ `co*de*` <https://a.b/c?x=1&amp;y=2|link> <@U1> <@U2> <#C1|general> "
        "<!here> a &lt; b\nsecond line\n\n• one\n• two\n1. n1\n2. n2\n&gt; quote\n```\ncode *x*\n```\n"
        "after 2*3*4 snake_case_name"
    )
    out = mrkdwn_to_html(text, {"U1": ("Alice", "pl-1"), "U2": ("Bob", None)})
    assert out == (
        "<p>Hello <strong>bold</strong> and <em>it</em> and <s>no</s> <code>co*de*</code> "
        '<a href="https://a.b/c?x=1&amp;y=2">link</a> '
        '<mention-component entity_name="user_mention" entity_identifier="pl-1"></mention-component> '
        "@Bob #general @here a &lt; b<br>second line</p>"
        "<ul><li><p>one</p></li><li><p>two</p></li></ul>"
        "<ol><li><p>n1</p></li><li><p>n2</p></li></ol>"
        "<blockquote><p>quote</p></blockquote>"
        "<pre><code>code *x*</code></pre>"
        "<p>after 2*3*4 snake_case_name</p>"
    )


def test_mrkdwn_to_html_cannot_inject_markup():
    out = mrkdwn_to_html('&lt;script&gt;alert(1)&lt;/script&gt; <javascript:alert(1)|x> "q"')
    assert "<script" not in out and "<a " not in out
    assert out.startswith("<p>&lt;script&gt;")
    assert mrkdwn_to_html("") == "<p></p>"
    assert mrkdwn_to_html("<https://a.b>") == '<p><a href="https://a.b">https://a.b</a></p>'
    quoted = mrkdwn_to_html('<https://a.b/"onmouseover="x|y>')
    assert 'href="https://a.b/&quot;onmouseover=&quot;x"' in quoted


def test_bare_urls_typed_into_a_modal_become_links():
    out = mrkdwn_to_html("see https://a.b/c?x=1&y=2, and (https://c.d/e_(f)) or `https://no.link` done.")
    assert out == (
        '<p>see <a href="https://a.b/c?x=1&amp;y=2">https://a.b/c?x=1&amp;y=2</a>, and '
        '(<a href="https://c.d/e_(f)">https://c.d/e_(f)</a>) or <code>https://no.link</code> done.</p>'
    )
    assert mrkdwn_to_html("<https://a.b|https://a.b>") == '<p><a href="https://a.b">https://a.b</a></p>'  # not doubled


def test_round_trip_keeps_meaning():
    html = mrkdwn_to_html("*Deploy* failed on `api`\n• retry\n• page <https://x.y|oncall>")
    assert html_to_mrkdwn(html) == "*Deploy* failed on `api`\n\n• retry\n• page <https://x.y|oncall>"


def test_plain_text_for_modal_prefill():
    text = "Fix <@U1> &amp; <@U9> see <https://a.b|doc> <https://c.d> <#C1|ops> <!channel>"
    assert slack_text_to_plain(text, {"U1": ("Alice", None)}) == "Fix @Alice & @U9 see doc (https://a.b) https://c.d #ops @channel"


def test_mention_extraction():
    assert slack_mention_ids("<@U1> and <@W2|bob> and <@U1> <#C1> <!here>") == ["U1", "W2"]
    html = (
        '<p><mention-component entity_name="user_mention" entity_identifier="a"></mention-component>'
        '<mention-component entity_identifier="b" entity_name="user_mention" id="z"></mention-component>'
        '<mention-component entity_name="issue_mention" entity_identifier="c"></mention-component>'
        '<mention-component entity_name="user_mention" entity_identifier="a"></mention-component></p>'
    )
    assert plane_mention_ids(html) == ["a", "b"]
    assert plane_mention_ids("") == [] and plane_mention_ids(None) == []
