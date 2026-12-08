"""How Chat shows a conversation: answers as a safe subset of Markdown, quote chips that open the moment in the
meeting, the meetings cited so far, and the chat list grouped by day."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.chat_store import Chat, Message
from dialo_intel.chat_view import answer_html, chat_groups, cited_meetings, matching, seconds_at, shown_messages

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)


# ---- answers ------------------------------------------------------------------------------------------
def test_paragraphs_bold_and_line_breaks():
    html = str(answer_html("Three deals need you.\n\n**Northwind** first.\nThen Harbor."))
    assert html == "<p>Three deals need you.</p>\n<p><strong>Northwind</strong> first.<br>Then Harbor.</p>"


def test_numbered_lists_keep_their_numbers_around_bullets():
    html = str(answer_html("1. **Northwind**: pricing\n- ROI due Friday\n- CFO wants payback\n\n2. **Harbor** is strong"))
    assert "<ol><li><strong>Northwind</strong>: pricing</li></ol>" in html
    assert "<ul><li>ROI due Friday</li><li>CFO wants payback</li></ul>" in html
    assert '<ol start="2"><li><strong>Harbor</strong> is strong</li></ol>' in html


def test_indented_bullets_nest_under_their_item():
    html = str(answer_html("1. Northwind\n   - ROI due Friday\n   - CFO wants payback\n2. Harbor"))
    assert html == ("<ol><li>Northwind<ul><li>ROI due Friday</li><li>CFO wants payback</li></ul></li>"
                    "<li>Harbor</li></ol>")


def test_headings_quotes_rules_code_and_italics():
    html = str(answer_html("## Next steps\n> \"We need it by March\"\n\n---\nUse `ROI v2` *soon*\n```\na < b\n```"))
    assert "<h3>Next steps</h3>" in html and "<blockquote><p>&#34;We need it by March&#34;</p></blockquote>" in html
    assert "<hr>" in html and "<code>ROI v2</code> <em>soon</em>" in html and "<pre><code>a &lt; b</code></pre>" in html


def test_tables_scroll_inside_the_answer():
    html = str(answer_html("| Deal | Stage |\n|---|:--:|\n| Northwind | Proposal |\n| Harbor | Demo |"))
    assert html.startswith('<div class="table-scroll"><table>')
    assert "<thead><tr><th>Deal</th><th>Stage</th></tr></thead>" in html
    assert "<tbody><tr><td>Northwind</td><td>Proposal</td></tr><tr><td>Harbor</td><td>Demo</td></tr></tbody>" in html


@pytest.mark.parametrize("text", [
    "<script>alert(1)</script>", "[click](javascript:alert(1))", "[site](data:text/html,x)", "[s](//evil.example)",
    "<img src=x onerror=alert(1)>", "**<b>x</b>**", "| <i>a</i> |\n|---|\n| x |", "`<svg onload=x>`",
])
def test_nothing_in_an_answer_becomes_markup_dialo_did_not_write(text):
    html = str(answer_html(text))
    for tag in ("<script", "<img", "<b>", "<i>", "<svg", "href", "<a "):
        assert tag not in html, (text, html)


def test_links_go_only_to_the_web_or_to_dialo_itself():
    html = str(answer_html("[deck](https://acme.example/deck) and [the call](/meetings/6?t=4) but [x](javascript:alert(1)) "
                           "or [y](//evil.example/a)"))
    assert '<a href="https://acme.example/deck" rel="noopener noreferrer" target="_blank">deck</a>' in html
    assert '<a href="/meetings/6?t=4">the call</a>' in html
    assert "but x or y" in html and "javascript" not in html and "evil" not in html     # the link is dropped, its words stay


NORTHWIND = ("Pricing questions from customers in the reports: - Northwind Health Plan (meeting 1, most recent): Dana "
             "asked about payback - Bluepeak Financial (meeting 6): Nina wanted a discount - 3 others asked nothing")


def test_a_list_written_on_one_line_is_unfolded():
    assert str(answer_html(NORTHWIND)) == (
        "<p>Pricing questions from customers in the reports:</p>\n<ul><li>Northwind Health Plan (meeting 1, most recent): "
        "Dana asked about payback</li><li>Bluepeak Financial (meeting 6): Nina wanted a discount</li>"
        "<li>3 others asked nothing</li></ul>")
    bold = str(answer_html("**Harbor Valley Clinics (7 Dec)** - Who: Ana - Need: speed - Promised: **a demo**"))
    assert bold.startswith("<p><strong>Harbor Valley Clinics (7 Dec)</strong></p>")
    assert "<ul><li>Who: Ana</li><li>Need: speed</li><li>Promised: <strong>a demo</strong></li></ul>" in bold
    assert str(answer_html("- Who: Ana - Need: speed - Promised: x")) == (
        "<ul><li>Who: Ana</li><li>Need: speed</li><li>Promised: x</li></ul>")
    assert str(answer_html("- Dana Whitfield - CFO")) == "<ul><li>Dana Whitfield - CFO</li></ul>"     # one dash: prose


@pytest.mark.parametrize("prose", [
    "a first-year price - and a discount", "Asked about price - Dana - and terms", "Lead-in: - Only one item",
    "Northwind wants the ROI model - Dana asked - Sam agreed", "The well-known, long-term - plan - stays",
])
def test_ordinary_dashes_stay_prose(prose):
    assert str(answer_html(prose)) == f"<p>{prose}</p>"


def test_unpaired_markers_stay_as_typed():
    assert str(answer_html("Costs 5 * 3 and a ` tick")) == "<p>Costs 5 * 3 and a ` tick</p>"
    assert str(answer_html("")) == "" and str(answer_html("   \n\n")) == ""


# ---- quotes and sources ------------------------------------------------------------------------------------
@pytest.mark.parametrize("where, seconds", [("[03:12]", 192), ("[1:02:03]", 3723), ("03:12", 192),
                                            ("meeting 2", None), ("file", None), ("[99]", None)])
def test_timestamps_become_seconds(where, seconds):
    assert seconds_at(where) == seconds


def message(id, role, content, citations=(), links=None):
    return Message(id=id, role=role, content=content, citations=tuple(citations), links=links or {})


def test_quote_chips_name_the_meeting_and_open_the_moment():
    messages = [message(1, "user", "What hurts?"),
                message(2, "assistant", "**Backlog**", [{"where": "meeting 1", "quote": "Our backlog hurts"},
                                                        {"where": "[03:12]", "quote": "Budget is 50k"},
                                                        {"where": "attachment: terms.txt", "quote": "Net 30"}],
                        {"meeting 1": 6, "[03:12]": 9})]
    shown = shown_messages(messages, {6: "Acme discovery", 9: "Acme demo"})
    assert shown[0].html == "" and shown[0].content == "What hurts?"
    assert str(shown[1].html) == "<p><strong>Backlog</strong></p>"
    chips = [(s.quote, s.label, s.href) for s in shown[1].sources]
    assert chips == [("Our backlog hurts", "Acme discovery", "/meetings/6"),
                     ("Budget is 50k", "Acme demo · 03:12", "/meetings/9?t=192"),
                     ("Net 30", "terms.txt", None)]


def test_a_meeting_without_a_known_title_keeps_its_citation_name():
    shown = shown_messages([message(2, "assistant", "x", [{"where": "meeting 3", "quote": "q"}], {"meeting 3": 12})], {})
    assert [(s.label, s.href) for s in shown[0].sources] == [("meeting 3", "/meetings/12")]


def test_sources_in_the_conversation_list_each_meeting_once():
    messages = [message(2, "assistant", "a", [{"where": "meeting 1", "quote": "x"}, {"where": "[00:10]", "quote": "y"}],
                        {"meeting 1": 6, "[00:10]": 6}),
                message(4, "assistant", "b", [{"where": "meeting 2", "quote": "z"}], {"meeting 2": 7})]
    cited = cited_meetings(shown_messages(messages, {6: "Acme discovery", 7: "Acme demo"}))
    assert [(c.label, c.href, c.quotes) for c in cited] == [("Acme discovery", "/meetings/6", 2), ("Acme demo", "/meetings/7", 1)]


# ---- the chat list -----------------------------------------------------------------------------------------
def chat(id, title, when):
    return Chat(id=id, user_id=1, title=title, updated_at=when.isoformat())


def test_chats_are_grouped_by_how_recent_they_are():
    chats = [chat(1, "Now", NOW - timedelta(hours=1)), chat(2, "Late last night", NOW - timedelta(hours=16)),
             chat(3, "Earlier", NOW - timedelta(days=3)), chat(4, "Old", NOW - timedelta(days=40)),
             Chat(id=5, user_id=1, title="Bad date", updated_at="")]
    groups = chat_groups(chats, NOW)
    assert [(label, [c.title for c in items]) for label, items in groups] == [
        ("Today", ["Now"]), ("Yesterday", ["Late last night"]), ("Previous 7 days", ["Earlier"]),
        ("Older", ["Old", "Bad date"])]
    assert chat_groups([], NOW) == []


def test_searching_chats_matches_words_in_the_title_in_any_case():
    chats = [chat(1, "Northwind pricing", NOW), chat(2, "Harbor demo", NOW), chat(3, "PRICING at Bluepeak", NOW)]
    assert [c.id for c in matching(chats, "pricing")] == [1, 3]
    assert [c.id for c in matching(chats, "  ")] == [1, 2, 3]
    assert matching(chats, "nothing like it") == []
