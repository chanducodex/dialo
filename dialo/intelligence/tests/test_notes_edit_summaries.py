"""People's edits to the notes and their ticked action items reach the week's story, the Dashboard's rep page and the
weekly emails, as they reach the meeting page. Fictional people and companies only."""
from datetime import datetime, timezone

import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.notify import Brand
from tests.fakes import ORIGIN, World
from tests.test_notes_edit_web import ADMIN, FETCH, analysed, done_keys, edit_item, item_refs, notes_panel, page_of
from tests.test_week_story import card_of


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    made.operator_engine.rows = [dict(made.operator_engine.rows[0])]
    made.service.store.save(analysed(days_ago=2, actions=(("Atlas", "Send proposal", "today"),
                                                          ("Dana (Northwind)", "Share the roster", ""))))
    return made


def with_a_customer(world):
    """The meeting had a guest from Northwind, so it belongs to an account."""
    row = {**world.operator_engine.rows[0], "data": {"attendees": [{"email": "dana@northwind.test", "name": "Dana"}]}}
    world.operator_engine.rows = [row]
    world.service.store.remember_meetings([row])


def tick(browser, task):
    key = done_keys(notes_panel(page_of(browser)))[task]
    ticked = browser.post(f"/actions/{key}/done", data={"meeting": "6", "done": "1"}, headers=FETCH)
    assert ticked.json() == {"done": True}


def open_actions(html):
    return html.split("<h2>Open action items</h2>", 1)[1].split("</div>", 1)[0]


def test_an_item_edited_then_ticked_off_is_not_overdue_in_the_weeks_story(world):
    admin = world.client(ADMIN)
    with_a_customer(world)
    assert "1 follow-up is overdue." in card_of(admin.get("/digest").text)
    edit_item(admin, item_refs(page_of(admin))["Send proposal"], "Send the revised proposal", due="today")
    tick(admin, "Send the revised proposal")
    assert "No follow-ups are overdue." in card_of(admin.get("/digest").text)


def test_the_rep_page_lists_the_edited_items_and_leaves_out_removed_and_ticked_ones(world):
    admin = world.client(ADMIN)
    refs = item_refs(page_of(admin))
    edit_item(admin, refs["Send proposal"], "Send the revised proposal")
    edit_item(admin, refs["Share the roster"], "", action="remove")
    admin.post("/meetings/6/notes/items", data={"task": "Book the pilot kickoff", "owner": "Atlas", "due": ""},
               headers=ORIGIN)
    rep_page = f"/analytics/rep/{world.accounts.users.by_email(ADMIN).id}"
    listed = open_actions(page_of(admin, rep_page))
    assert "Send the revised proposal" in listed and "Book the pilot kickoff" in listed
    assert "Share the roster" not in listed and "Send proposal" not in listed
    tick(admin, "Book the pilot kickoff")
    listed = open_actions(page_of(admin, rep_page))
    assert "Book the pilot kickoff" not in listed and "Send the revised proposal" in listed


def test_a_ticked_item_is_not_open_in_the_weekly_email_or_its_preview(world, tmp_path):
    admin = world.client(ADMIN)
    tick(admin, "Share the roster")
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), None,
                         Brand("http://dialo.localhost:3220"))
    rep = next(e for e in worker.weekly(datetime.now(timezone.utc)) if e.kind == "rep_weekly" and ADMIN in e.to)
    assert "Send proposal" in rep.text and "Share the roster" not in rep.text
    preview = page_of(admin, "/emails/weekly/rep")
    assert "Send proposal" in preview and "Share the roster" not in preview
    assert "Share the roster" not in page_of(admin, "/digest")                  # the same as the digest
