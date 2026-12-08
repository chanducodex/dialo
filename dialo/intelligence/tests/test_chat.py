"""Chat with history: pinned context, verified quotes, attachments, and chats that belong to one person; the
three-pane page (chats, conversation, context) with its composer and quote chips."""
import re
from datetime import datetime, timezone
from html import unescape

import pytest

from dialo_intel.chat_ai import (Turn, answer_turn, clean_attachment, file_material, meeting_material,
                                 reports_material, trimmed_history, with_attachments)
from dialo_intel.chat_store import ChatStore, clean_title
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.web_chat import chat_router, clean_context
from dialo_intel.web_common import HERE, Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"
SAID = "Our CAQH backlog is hurting us"


class ChatLlm:
    def __init__(self, quote=SAID, where="meeting 1", answer="They have a CAQH backlog.", fail=False):
        self.quote, self.where, self.answer, self.fail, self.calls = quote, where, answer, fail, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("claude timed out")
        return {"answer": self.answer, "citations": [{"where": self.where, "quote": self.quote},
                                                     {"where": "meeting 1", "quote": "words nobody said"}]}


def stored(meeting_id=6, title="Acme discovery"):
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=meeting_id, owner_id=1,
                                             title=title, started_at=datetime(2026, 12, 7, 10, tzinfo=timezone.utc)),
                          transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                          analyzed_at=datetime(2026, 12, 7, 11, tzinfo=timezone.utc))


# ---- pure pieces ------------------------------------------------------------------------------------
@pytest.mark.parametrize("args, expected", [
    (("12", "", ""), {"meeting": 12}), (("", "Acme.example", ""), {"account": "acme.example"}),
    (("", "", "people/jane.md"), {"file": "people/jane.md"}), (("²", "", ""), {}),
    (("", "not a domain", "../etc/passwd"), {}), (("", "", ""), {}),
])
def test_one_pinned_context_at_most(args, expected):
    assert clean_context(*args) == expected


@pytest.mark.parametrize("name, data, ok", [
    ("notes.txt", b"hello", True), ("C:\\x\\plan.MD", "caf\u00e9".encode(), True), ("data.csv", b"a,b\n1,2", True),
    ("run.exe", b"MZ", False), ("big.txt", b"x" * 200_001, False), ("bin.txt", b"\xff\xfe\x00", False),
    ("nul.txt", b"a\x00b", False), ("empty.txt", b"", False),
])
def test_only_small_text_files_attach(name, data, ok):
    assert (clean_attachment(name, data) is not None) is ok


def test_history_keeps_the_newest_turns_that_fit():
    turns = [Turn("user", "a" * 50), Turn("assistant", "b" * 50), Turn("user", "c" * 50)]
    assert trimmed_history(turns, budget=130) == turns[1:]
    assert trimmed_history([], budget=10) == []


def test_titles_are_tidy():
    assert clean_title("  long   name ") == "long name" and clean_title("") == "New chat"
    assert len(clean_title("x" * 200)) == 80


def test_answers_keep_only_real_quotes_and_link_meetings():
    llm = ChatLlm(quote="budget is not decided")
    material = reports_material([stored()], "All")
    answer, links = answer_turn(llm, "What hurts?", [Turn("user", "hi"), Turn("assistant", "hello")], material)
    assert [c.quote for c in answer.citations] == ["budget is not decided"] and links == {"meeting 1": 6}
    sent = llm.calls[0]["stdin_text"]
    assert sent.startswith("QUESTION:\nWhat hurts?") and "Person: hi\nDialo: hello" in sent


def test_meeting_files_and_attachments_are_material():
    lines = [Line(speaker="Sam", text=SAID, start_ms=4000)]
    meeting = meeting_material(MeetingRef(platform="teams", native_id="1", meeting_id=9, title="Call"), lines, None)
    answer, links = answer_turn(ChatLlm(where="[00:00]"), "q", [], meeting)
    assert [c.quote for c in answer.citations] == [SAID] and links == {"[00:00]": 9}
    both = with_attachments(file_material("a.md", "Budget is 50k"), [("terms.txt", "Net 30 payment")])
    answer, _ = answer_turn(ChatLlm(quote="Net 30 payment", where="attachment: terms.txt"), "q", [], both)
    assert [c.quote for c in answer.citations] == ["Net 30 payment"]


def test_the_store_scopes_everything_to_the_owner(tmp_path):
    store = ChatStore(tmp_path / "c.db")
    mine = store.create(1, "Pricing", {"account": "acme.example"})
    assert store.add_message(1, mine.id, "user", "hi") is not None and store.add_message(2, mine.id, "user", "x") is None
    assert store.add_message(1, mine.id, "system", "x") is None
    assert store.chat(2, mine.id) is None and store.messages(2, mine.id) == []
    assert not store.rename(2, mine.id, "taken") and not store.delete(2, mine.id) and store.attach(2, mine.id, "a.txt", "x") is None
    for n in range(5):
        assert store.attach(1, mine.id, f"{n}.txt", "x") is not None
    assert store.attach(1, mine.id, "6.txt", "x") is None
    assert store.chat(1, mine.id).context == {"account": "acme.example"}
    assert store.delete(1, mine.id) and store.chats(1) == [] and store.attachments(1, mine.id) == []


# ---- the pages ---------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.chats = ChatStore(tmp_path / "chat.db")
    w.use_router(chat_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                     MeetingAccess(w.service, w.accounts), w.chats))
    w.service.ask_llm = ChatLlm()
    return w


def ask(browser, question, **fields):
    return browser.post("/chat/send", data={"question": question, **fields}, headers=ORIGIN, follow_redirects=False)


def test_a_chat_about_a_meeting_remembers_the_conversation(world):
    browser = world.client(ADMIN)
    page = unescape(browser.get("/chat?meeting=6").text)
    assert "Meeting #6" in page and "Draft a follow-up email" in page and 'name="meeting" value="6"' in page
    first = ask(browser, "What hurts them?", meeting="6")
    chat_url = first.headers["location"].split("#")[0]
    assert chat_url.startswith("/chat/")
    shown = unescape(browser.get(chat_url).text)
    assert "What hurts them?" in shown and "They have a CAQH backlog." in shown and SAID in shown
    assert "words nobody said" not in shown and 'href="/meetings/6"' in shown
    ask(browser, "And who owns it?", chat_id=chat_url.rsplit("/", 1)[1])
    second = world.service.ask_llm.calls[-1]["stdin_text"]
    assert "Person: What hurts them?" in second and "Dialo: They have a CAQH backlog." in second
    assert "MEETING 1:" in second and SAID in second


def test_the_default_chat_reads_the_reports_you_may_see(world):
    browser = world.client(ADMIN)
    world.service.store.save(stored())
    ask(browser, "Which deals need attention?")
    assert "MEETING REPORTS" in world.service.ask_llm.calls[-1]["stdin_text"]


def test_other_people_cannot_open_or_change_your_chat(world):
    admin = world.client(ADMIN)
    chat_id = ask(admin, "hello").headers["location"].split("#")[0].rsplit("/", 1)[1]
    sam = world.client(SAM)
    assert sam.get(f"/chat/{chat_id}").status_code == 404
    for path in (f"/chat/{chat_id}/rename", f"/chat/{chat_id}/delete"):
        assert "isn't yours" in unescape(sam.post(path, data={"title": "x"}, headers=ORIGIN).text)
    assert ask(sam, "hi", chat_id=chat_id).headers["location"].startswith("/chat?")
    assert len(world.chats.messages(world.accounts.users.by_email(ADMIN).id, int(chat_id))) == 2


def test_a_meeting_you_cannot_see_is_refused(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    page = unescape(sam.post("/chat/send", data={"question": "q", "meeting": "6"}, headers=ORIGIN).text)
    assert "isn't yours" in page and world.service.ask_llm.calls == []


def test_attachments_and_failures(world):
    browser = world.client(ADMIN)
    done = browser.post("/chat/attach", data={"meeting": "6"}, files={"upload": ("terms.txt", b"Net 30 payment")},
                        headers=ORIGIN, follow_redirects=False)
    chat_id = done.headers["location"].split("?")[0].rsplit("/", 1)[1]
    owner = world.accounts.users.by_email(ADMIN).id
    assert [a.name for a in world.chats.attachments(owner, int(chat_id))] == ["terms.txt"]
    assert world.chats.chat(owner, int(chat_id)).context == {"meeting": 6}
    bad = browser.post("/chat/attach", data={"chat_id": chat_id}, files={"upload": ("x.exe", b"MZ")}, headers=ORIGIN)
    assert "UTF-8 .txt" in unescape(bad.text)
    ask(browser, "Payment terms?", chat_id=chat_id)
    assert "ATTACHMENT terms.txt:\nNet 30 payment" in world.service.ask_llm.calls[-1]["stdin_text"]
    world.service.ask_llm = ChatLlm(fail=True)
    failed = unescape(browser.post("/chat/send", data={"question": "again", "chat_id": chat_id}, headers=ORIGIN).text)
    assert "couldn't answer" in failed and len(world.chats.messages(owner, int(chat_id))) == 2
    gone = browser.post(f"/chat/{chat_id}/delete", headers=ORIGIN, follow_redirects=False)
    assert gone.headers["location"].startswith("/chat?") and world.chats.chats(owner) == []


# ---- the chat app: three panes, composer, quote chips --------------------------------------------------
STATIC = HERE / "static"


def part(html: str, opening: str, tag: str) -> str:
    """The element that starts with `opening`, up to its own closing tag (these parts don't nest their tag)."""
    start = html.index(opening)
    return html[start:html.index(f"</{tag}>", start)]


def chat_id_of(response) -> int:
    return int(response.headers["location"].split("#")[0].split("?")[0].rsplit("/", 1)[1])


def test_the_chat_page_is_three_panes_that_work_without_script(world):
    html = world.client(ADMIN).get("/chat?meeting=6").text
    assert '<main class="content chat-page" id="main" tabindex="-1">' in html
    rail = part(html, '<aside class="chat-rail" id="chat-rail"', "aside")
    assert 'href="/chat"' in rail and 'name="find"' in rail and "New chat" in rail
    composer = part(html, '<form method="post" action="/chat/send" class="chat-composer', "form")
    assert 'name="question"' in composer and 'name="meeting" value="6"' in composer and 'type="submit"' in composer
    assert "data-attach-pick" in composer and "data-dictate" in composer
    context = part(html, '<aside class="chat-context" id="chat-context"', "aside")
    assert 'action="/chat/attach"' in context and 'enctype="multipart/form-data"' in context and 'name="upload"' in context
    assert "Meeting #6" in context and 'href="/meetings/6"' in context and 'href="/chat"' in context   # open, unpin
    assert 'href="#chat-context"' in html and 'href="#chat-rail"' in html          # the panels open without script
    for script in ("chat", "chat-panels", "dictate"):
        assert re.search(rf'<script src="/static/{script}\.js\?v=[0-9a-f]{{10}}" defer></script>', html), script
    assert "<script>" not in html and not re.search(r"\son(click|submit|load|input|keydown)=", html)


def test_a_new_chat_shows_the_suggestions_as_chips_that_post_without_script(world):
    html = unescape(world.client(ADMIN).get("/chat").text)
    chips = part(html, '<form method="post" action="/chat/send" class="chat-suggestions"', "form")
    assert 'name="question" value="Which deals need my attention, and why?"' in chips
    assert "All the meetings you can see" in html and "Answers come from all the meetings you can see" in html
    assert '<template id="chat-pending">' in html and "Dialo is thinking" in html


def test_answers_render_as_prose_with_quote_chips_that_open_the_moment(world):
    browser = world.client(ADMIN)
    world.service.ask_llm = ChatLlm(where="[00:04]", answer="**Backlog** is the risk.\n- CAQH\n- Staffing")
    chat_id = chat_id_of(ask(browser, "What hurts them?", meeting="6"))
    html = unescape(browser.get(f"/chat/{chat_id}").text)
    assert "<strong>Backlog</strong> is the risk." in html and "<li>CAQH</li><li>Staffing</li>" in html
    assert re.search(r'<article class="msg user"[^>]*>.*?What hurts them\?', html, re.S)
    chip = re.search(r'<a class="quote-chip" href="([^"]+)"[^>]*>(.*?)</a>', html, re.S)
    assert chip.group(1) == "/meetings/6?t=4" and SAID in chip.group(2)
    context = part(html, '<aside class="chat-context" id="chat-context"', "aside")
    assert 'href="/meetings/6"' in context and "1 quote" in context            # sources in this conversation
    rail = part(html, '<aside class="chat-rail" id="chat-rail"', "aside")
    assert '<h2 class="rail-group">Today</h2>' in rail and 'aria-current="page"' in rail
    assert f'action="/chat/{chat_id}/rename"' in rail and f'action="/chat/{chat_id}/delete"' in rail   # behind ⋯


def test_the_page_script_is_told_where_to_go_as_json(world):
    browser, json_headers = world.client(ADMIN), {**ORIGIN, "accept": "application/json"}
    done = browser.post("/chat/send", data={"question": "What hurts?", "meeting": "6"}, headers=json_headers)
    assert done.status_code == 200 and re.fullmatch(r"/chat/\d+#latest", done.json()["location"])
    chat_id = done.json()["location"].split("#")[0].rsplit("/", 1)[1]
    world.service.ask_llm = ChatLlm(fail=True)
    failed = browser.post("/chat/send", data={"question": "again", "chat_id": chat_id}, headers=json_headers)
    assert failed.json()["location"].startswith(f"/chat/{chat_id}?error=")
    blank = browser.post("/chat/send", data={"question": " "}, headers=json_headers)
    assert blank.json()["location"].startswith("/chat?error=")


def test_the_context_can_be_changed_or_unpinned(world):
    browser = world.client(ADMIN)
    owner = world.accounts.users.by_email(ADMIN).id
    chat_id = chat_id_of(ask(browser, "What hurts?", meeting="6"))
    for pin, context in (("", {}), ("account:Acme.example", {"account": "acme.example"}), ("meeting:6", {"meeting": 6})):
        done = browser.post(f"/chat/{chat_id}/context", data={"pin": pin}, headers=ORIGIN, follow_redirects=False)
        assert done.status_code == 303 and world.chats.chat(owner, chat_id).context == context, pin
    refused = unescape(browser.post(f"/chat/{chat_id}/context", data={"pin": "account:not a domain"},
                                    headers=ORIGIN).text)
    assert "can't answer from that" in refused and world.chats.chat(owner, chat_id).context == {"meeting": 6}
    sam = world.client(SAM)
    assert "isn't yours" in unescape(sam.post(f"/chat/{chat_id}/context", data={"pin": ""}, headers=ORIGIN).text)
    fresh = unescape(browser.get("/chat?pin=account:acme.example").text)
    assert 'name="account" value="acme.example"' in fresh and "Account acme.example" in fresh


def test_the_store_changes_context_only_for_the_owner(tmp_path):
    store = ChatStore(tmp_path / "c.db")
    mine = store.create(1, "Pricing", {"meeting": 6})
    assert not store.set_context(2, mine.id, {}) and store.chat(1, mine.id).context == {"meeting": 6}
    assert store.set_context(1, mine.id, {"account": "acme.example"})
    assert store.chat(1, mine.id).context == {"account": "acme.example"}


def test_the_chat_list_can_be_searched_without_script(world):
    browser = world.client(ADMIN)
    ask(browser, "Pricing at Acme")
    ask(browser, "Who owns the demo?")
    rail = part(unescape(browser.get("/chat?find=pricing").text), '<aside class="chat-rail" id="chat-rail"', "aside")
    assert "Pricing at Acme" in rail and "Who owns the demo?" not in rail and 'value="pricing"' in rail
    none = part(unescape(browser.get("/chat?find=zebra").text), '<aside class="chat-rail" id="chat-rail"', "aside")
    assert "No chats match “zebra”." in none


def test_the_chat_scripts_never_write_html():
    chat = (STATIC / "chat.js").read_text(encoding="utf-8")
    panels = (STATIC / "chat-panels.js").read_text(encoding="utf-8")
    for script in (chat, panels):
        assert "innerHTML" not in script and "insertAdjacentHTML" not in script and "eval(" not in script
    assert '"Enter"' in chat and "shiftKey" in chat and "isComposing" in chat        # Enter sends, Shift+Enter: new line
    assert '"Accept": "application/json"' in chat and "pageshow" in chat             # no stale "thinking" row after Back
    assert "Escape" in panels and "aria-expanded" in panels


def test_dictation_keeps_its_icon_and_the_skill_menu_can_open_upwards():
    dictate = (STATIC / "dictate.js").read_text(encoding="utf-8")
    assert "button.textContent" not in dictate and '"aria-label"' in dictate
    assert "innerHeight" in (STATIC / "skills.js").read_text(encoding="utf-8")       # the composer sits at the bottom
