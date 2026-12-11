"""Editable notes on the meeting page: summary and action items edited, removed, added and restored; the edits shown
everywhere the notes go (Home, the digest, the recap email, the HubSpot plan, exports); one tick-box route for action
items. Fictional people and companies only."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from types import SimpleNamespace

import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.notify import Brand
from dialo_intel.routines import RoutineRunner
from dialo_intel.routines_store import RoutineStore
from dialo_intel.web_meeting_tools import visible_analyses
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World
from tests.test_analyze import SAMPLE
from tests.test_recap_format import planned
from tests.test_routines import AnswerLlm, spec

ADMIN, SAM, MAX = "admin@example.test", "sam@example.test", "max@example.test"
FETCH = {**ORIGIN, "x-requested-with": "fetch"}


def analysed(meeting_id=6, days_ago=1, actions=(("Atlas", "Send proposal", "Friday"),), owner=1,
             title="Northwind discovery"):
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    data = {**SAMPLE, "action_items": [{"owner": o, "task": t, "due": d, "quote": f"we said {t.lower()}"}
                                       for o, t, d in actions]}
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=meeting_id, owner_id=owner,
                                             title=title, started_at=when, ended_at=when + timedelta(minutes=30)),
                          transcript_source="whisper", analysis=Analysis.model_validate(data), analyzed_at=when)


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    made.operator_engine.rows = [dict(made.operator_engine.rows[0])]
    made.service.store.save(analysed(actions=(("Atlas", "Send proposal", "Friday"),
                                              ("Dana (Northwind)", "Share the roster", ""))))
    return made


def page_of(browser, path="/meetings/6"):
    return unescape(browser.get(path).text)


def notes_panel(page):
    return page.split('data-panel="notes"', 1)[1].split('data-panel="transcript"', 1)[0]


def item_refs(page):
    """Each action item's edit address on the page, by its task."""
    return {task: ref for ref, task in re.findall(
        r'action="/meetings/6/notes/items/([^"]+)"[^>]*>\s*(?:<[^>]*>\s*)*?<input[^>]*name="task"[^>]*value="([^"]*)"',
        page)}


def done_keys(page):
    return {task: key for key, task in re.findall(
        r'action="/actions/([0-9a-f]{16})/done"[^>]*>(?:(?!</form>).)*?aria-label="Done: ([^"]*)"', page, re.S)}


def promises_of(page):
    return page.split('id="promises"', 1)[1].split("</section>", 1)[0]


def edit_item(browser, ref, task, owner="Atlas", due="Monday", action="save"):
    return browser.post(f"/meetings/6/notes/items/{ref}", data={"task": task, "owner": owner, "due": due,
                                                               "action": action}, headers=ORIGIN,
                        follow_redirects=False)


# ---- editing --------------------------------------------------------------------------------------------------
def test_the_owner_edits_an_action_item_and_the_page_says_who_did(world):
    admin = world.client(ADMIN)
    ref = item_refs(page_of(admin))["Send proposal"]
    done = edit_item(admin, ref, "Send the revised proposal")
    assert done.status_code == 303 and done.headers["location"].startswith("/meetings/6")
    panel = notes_panel(page_of(admin))
    assert "Send the revised proposal" in panel and "Monday" in panel
    name = world.accounts.users.by_email(ADMIN).display_name
    assert f"Edited by {name}" in panel
    assert world.service.store.get(6).analysis.action_items[0].task == "Send proposal"   # Claude's notes stay as saved


def test_edits_persist_across_reloads_and_can_be_restored(world):
    admin = world.client(ADMIN)
    ref = item_refs(page_of(admin))["Send proposal"]
    edit_item(admin, ref, "Send the revised proposal")
    assert "Send the revised proposal" in notes_panel(page_of(world.client(ADMIN)))
    edit_item(admin, ref, "Send the revised proposal", action="restore")
    panel = notes_panel(page_of(admin))
    assert "Send the revised proposal" not in panel and "Send proposal" in panel and "Edited by" not in panel


def test_the_summary_can_be_edited_and_restored(world):
    admin = world.client(ADMIN)
    saved = admin.post("/meetings/6/notes/summary", data={"summary": "Northwind wants a January pilot.",
                                                         "action": "save"}, headers=ORIGIN, follow_redirects=False)
    assert saved.status_code == 303
    panel = notes_panel(page_of(admin))
    assert "Northwind wants a January pilot." in panel and "Edited by" in panel
    admin.post("/meetings/6/notes/summary", data={"action": "restore"}, headers=ORIGIN)
    assert "Acme Health wants faster provider credentialing." in notes_panel(page_of(admin))


def test_items_can_be_removed_added_and_brought_back(world):
    admin = world.client(ADMIN)
    refs = item_refs(page_of(admin))
    edit_item(admin, refs["Share the roster"], "Share the roster", action="remove")
    added = admin.post("/meetings/6/notes/items", data={"task": "Book the pilot kickoff", "owner": "Atlas",
                                                       "due": "next week"}, headers=ORIGIN, follow_redirects=False)
    assert added.status_code == 303
    page = page_of(admin)
    table = page.split('id="sec-action-items"', 1)[1].split("</table>", 1)[0]
    assert "Share the roster" not in table and "Book the pilot kickoff" in table and "Added by" in table
    assert "Removed" in notes_panel(page)
    edit_item(admin, refs["Share the roster"], "", action="restore")
    assert "Share the roster" in page_of(admin).split('id="sec-action-items"', 1)[1].split("</table>", 1)[0]


def test_people_who_cant_act_on_the_meeting_cant_edit_its_notes(world):
    world.client(ADMIN)
    ref = item_refs(page_of(world.client(ADMIN)))["Send proposal"]
    world.accounts.invite(world.accounts.users.by_email(ADMIN), MAX, "manager")
    manager = world.client(MAX)
    panel = notes_panel(page_of(manager))
    assert "Send proposal" in panel and "/notes/items/" not in panel          # read only: no edit forms
    edit_item(manager, ref, "Sneaky change")
    edit_item(world.client(SAM), ref, "Sneaky change")
    assert "Sneaky change" not in notes_panel(page_of(world.client(ADMIN)))


def test_a_bad_edit_is_refused_with_a_reason(world):
    admin = world.client(ADMIN)
    ref = item_refs(page_of(admin))["Send proposal"]
    refused = edit_item(admin, ref, "   ")
    assert "error=" in refused.headers["location"]
    assert edit_item(admin, "0" * 16, "Send it").headers["location"].find("error=") > 0


# ---- the edits go wherever the notes go ------------------------------------------------------------------------
def test_an_edited_action_item_goes_into_the_recap_email_and_the_hubspot_plan(world):
    admin = world.client(ADMIN)
    edit_item(admin, item_refs(page_of(admin))["Send proposal"], "Send the revised proposal")
    recap = page_of(admin, "/emails/recap/6")
    assert "Send the revised proposal" in recap and "Edited by" in recap
    admin.post("/meetings/6/hubspot", data={"action": "preview"}, headers=ORIGIN)
    subjects = [s["body"]["properties"]["hs_task_subject"] for s in world.service.store.last_sync(6)["plan"]["steps"]
                if s["kind"] == "create-task"]
    assert subjects == ["Send the revised proposal", "Share the roster"]


def test_dialo_ai_home_and_accounts_read_the_edited_notes(world):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/notes/summary", data={"summary": "Northwind wants a January pilot.", "action": "save"},
               headers=ORIGIN)
    edit_item(admin, item_refs(page_of(admin))["Send proposal"], "Send the revised proposal")
    request = SimpleNamespace(state=SimpleNamespace(user=world.accounts.users.by_email(ADMIN)))
    seen = visible_analyses(world.service, MeetingAccess(world.service, world.accounts), request)
    report = next(s for s in seen if s.meeting.meeting_id == 6)                 # what Dialo AI and Accounts read
    assert report.analysis.summary == "Northwind wants a January pilot."
    assert report.analysis.action_items[0].task == "Send the revised proposal"
    assert world.service.store.get(6).analysis.summary.startswith("Acme Health")
    assert "Send the revised proposal" in promises_of(page_of(admin, "/home"))
    assert "Send the revised proposal" in page_of(admin, "/digest")


def test_routines_and_the_weekly_emails_read_the_edited_notes(world, tmp_path):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/notes/summary", data={"summary": "Northwind wants a January pilot.", "action": "save"},
               headers=ORIGIN)
    refs = item_refs(page_of(admin))
    edit_item(admin, refs["Send proposal"], "Send the revised proposal")
    edit_item(admin, refs["Share the roster"], "", action="remove")
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), None,
                         Brand("http://dialo.localhost:3220"))
    rep = next(e for e in worker.weekly(datetime.now(timezone.utc)) if e.kind == "rep_weekly" and ADMIN in e.to)
    assert "Send the revised proposal" in rep.text and "Share the roster" not in rep.text
    preview = page_of(admin, "/emails/weekly/rep")
    assert "Send the revised proposal" in preview and "Share the roster" not in preview
    world.service.ask_llm = AnswerLlm()
    runner = RoutineRunner(world.service, world.accounts, world.settings, RoutineStore(tmp_path / "r.db"),
                           MeetingAccess(world.service, world.accounts))
    owner = world.accounts.users.by_email(ADMIN).id
    assert runner.run(runner.store.add(owner, spec(), "2026-12-07T01:00:00+00:00")).ok
    material = world.service.ask_llm.calls[0]["stdin_text"]
    assert "Northwind wants a January pilot." in material and "Send the revised proposal" in material
    assert "Share the roster" not in material


def test_the_prep_email_before_the_next_call_reads_the_edited_notes(world):
    admin = world.client(ADMIN)
    refs = item_refs(page_of(admin))
    row = {**world.operator_engine.rows[0], "data": {"attendees": [{"email": "dana@northwind.test", "name": "Dana"}]}}
    world.operator_engine.rows = [row, planned(30, datetime.now(timezone.utc) + timedelta(hours=20))]
    world.service.store.remember_meetings([row])
    assert "Share the roster" in page_of(admin, "/emails/prep/30")
    edit_item(admin, refs["Send proposal"], "Send the revised proposal")
    edit_item(admin, refs["Share the roster"], "", action="remove")
    prep = page_of(admin, "/emails/prep/30")
    assert "Send the revised proposal" in prep and "Share the roster" not in prep


# ---- ticking items off -----------------------------------------------------------------------------------------
def test_ticking_on_the_meeting_page_removes_it_from_home(world):
    admin = world.client(ADMIN)
    assert "Send proposal" in promises_of(page_of(admin, "/home"))
    key = done_keys(notes_panel(page_of(admin)))["Send proposal"]
    ticked = admin.post(f"/actions/{key}/done", data={"meeting": "6", "done": "1"}, headers=FETCH)
    assert ticked.status_code == 200 and ticked.json() == {"done": True}
    assert "Send proposal" not in promises_of(page_of(admin, "/home"))
    box = re.search(r'<input[^>]*aria-label="Done: Send proposal"[^>]*>', notes_panel(page_of(admin))).group(0)
    assert "checked" in box
    admin.post(f"/actions/{key}/done", data={"meeting": "6", "done": "0"}, headers=FETCH)
    assert "Send proposal" in promises_of(page_of(admin, "/home"))


def test_home_promises_and_the_digest_have_tick_boxes(world):
    admin = world.client(ADMIN)
    home = promises_of(page_of(admin, "/home"))
    key = done_keys(home)["Send proposal"]
    digest = page_of(admin, "/digest")
    assert done_keys(digest)["Send proposal"] == key
    plain = admin.post(f"/actions/{key}/done", data={"meeting": "6", "done": "1", "next": "/digest"},
                       headers=ORIGIN, follow_redirects=False)
    assert plain.status_code == 303 and plain.headers["location"] == "/digest"
    assert "Send proposal" not in page_of(admin, "/digest")


def test_the_tick_route_checks_the_key_and_who_may_see_the_meeting(world):
    admin = world.client(ADMIN)
    key = done_keys(notes_panel(page_of(admin)))["Send proposal"]
    assert admin.post(f"/actions/{'0' * 16}/done", data={"meeting": "6", "done": "1"}, headers=FETCH).status_code == 404
    assert admin.post("/actions/not-a-key/done", data={"meeting": "6", "done": "1"}, headers=FETCH).status_code == 404
    assert world.client(SAM).post(f"/actions/{key}/done", data={"meeting": "6", "done": "1"},
                                  headers=FETCH).status_code == 404
    assert world.client(SAM).post(f"/actions/{key}/done", data={"done": "1"}, headers=FETCH).status_code == 404
    found = admin.post(f"/actions/{key}/done", data={"done": "1"}, headers=FETCH)       # found among what you can see
    assert found.status_code == 200
    unsafe = admin.post(f"/actions/{key}/done", data={"meeting": "6", "done": "1", "next": "//evil.example"},
                        headers=ORIGIN, follow_redirects=False)
    assert not unsafe.headers["location"].startswith("//")


def test_the_account_page_ticks_through_the_same_route_as_everywhere_else(world):
    admin = world.client(ADMIN)
    row = {**world.operator_engine.rows[0], "data": {"attendees": [{"email": "dana@northwind.test", "name": "Dana"}]}}
    world.operator_engine.rows = [row]
    world.service.store.remember_meetings([row])
    account = page_of(admin, "/accounts/northwind.test")
    key = done_keys(account)["Send proposal"]
    assert key == done_keys(notes_panel(page_of(admin)))["Send proposal"]
    assert admin.post(f"/actions/{key}/done", data={"done": "1"}, headers=FETCH).json() == {"done": True}  # account.js
    box = re.search(r'<input[^>]*aria-label="Done: Send proposal"[^>]*>', notes_panel(page_of(admin))).group(0)
    assert "checked" in box


def test_a_ticked_item_stays_ticked_when_its_words_are_edited(world):
    admin = world.client(ADMIN)
    key = done_keys(notes_panel(page_of(admin)))["Send proposal"]
    admin.post(f"/actions/{key}/done", data={"meeting": "6", "done": "1"}, headers=FETCH)
    edit_item(admin, item_refs(page_of(admin))["Send proposal"], "Send the revised proposal")
    box = re.search(r'<input[^>]*aria-label="Done: Send the revised proposal"[^>]*>', notes_panel(page_of(admin)))
    assert "checked" in box.group(0)
    assert "Send the revised proposal" not in promises_of(page_of(admin, "/home"))


def test_removed_items_leave_home_and_the_digest(world):
    admin = world.client(ADMIN)
    edit_item(admin, item_refs(page_of(admin))["Send proposal"], "", action="remove")
    assert "Send proposal" not in promises_of(page_of(admin, "/home"))
    assert "Send proposal" not in page_of(admin, "/digest")


# ---- export ----------------------------------------------------------------------------------------------------
def test_the_notes_export_as_markdown_with_the_edited_text(world):
    admin = world.client(ADMIN)
    edit_item(admin, item_refs(page_of(admin))["Send proposal"], "Send the revised proposal")
    response = admin.get("/meetings/6/notes.md")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/markdown")
    assert 'attachment; filename="dialo-notes-6.md"' == response.headers["content-disposition"]
    text = response.text
    assert text.startswith("# Northwind discovery")
    assert "## Summary" in text and "Acme Health wants faster provider credentialing." in text
    assert "- [ ] Send the revised proposal" in text and "Edited by" in text
    assert "Send proposal —" not in text


def test_the_print_page_shows_the_edited_notes_without_the_app_frame(world):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/notes/summary", data={"summary": "Northwind wants a January pilot.", "action": "save"},
               headers=ORIGIN)
    page = admin.get("/meetings/6/notes/print")
    html = unescape(page.text)
    assert page.status_code == 200 and "Northwind wants a January pilot." in html and "Share the roster" in html
    assert "<script>" not in html and " style=" not in html and 'class="side' not in html
    assert "/static/notes-print.css" in html


def test_exports_need_access_to_the_meeting_and_are_on_the_audit_log(world):
    admin = world.client(ADMIN)
    assert admin.get("/meetings/6/notes.md").status_code == 200
    assert world.client(SAM).get("/meetings/6/notes.md").status_code == 404
    assert world.client(SAM).get("/meetings/6/notes/print").status_code == 404
    audit = unescape(admin.get("/admin/audit").text)
    assert "exported the notes" in audit


def test_the_meeting_page_offers_the_exports(world):
    page = page_of(world.client(ADMIN))
    assert 'href="/meetings/6/notes.md"' in page and 'href="/meetings/6/notes/print"' in page
