"""The customer follow-up the rep sends: an editable draft, 'Open in email' to the customer's own invitees, copy, and
'Mark as sent' that clears Home's nudge. Dialo itself never emails a customer. Fictional people and companies only."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.followup_store import DISMISSED, SENT, FollowUpStore
from dialo_intel.followup_view import MAILTO_MAX, copy_text, external_invitees, mailto
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"
OWN = frozenset({"example.test", "atlas.test"})
ATTENDEES = [{"email": "dana@northwind.test", "name": "Dana", "partstat": "ACCEPTED"},
             {"email": "lee.ops+cred@northwind.test", "name": "Lee", "partstat": "TENTATIVE"},
             {"email": "ben@example.test", "name": "Ben", "partstat": "ACCEPTED"},
             {"email": "kim@contoso.test", "name": "Kim", "partstat": "DECLINED"},
             {"email": "Dana@Northwind.test", "partstat": "ACCEPTED"},
             {"email": "not an address", "partstat": "ACCEPTED"}]


# ---- who it goes to, and the link ------------------------------------------------------------------------------
def test_only_the_customers_on_the_invite_are_recipients():
    assert external_invitees(ATTENDEES, OWN) == ("dana@northwind.test", "lee.ops+cred@northwind.test")
    assert external_invitees([{"email": "sam@example.test", "response_status": "accepted"}], OWN) == ()
    assert external_invitees([{"email": "x@sub.atlas.test"}], OWN) == ()             # our own subdomains too
    assert external_invitees(None, OWN) == ()


def test_a_customer_who_hosts_the_call_is_a_recipient_too():
    guests = [{"email": "ben@example.test"}, {"email": "lee@northwind.test"}]
    assert external_invitees(guests, OWN, "Dana@Northwind.test") == ("dana@northwind.test", "lee@northwind.test")
    assert external_invitees(guests, OWN, "sam@example.test") == ("lee@northwind.test",)      # our own host isn't
    assert external_invitees([], OWN, "") == ()


def test_the_mailto_link_carries_recipients_subject_and_body_encoded():
    link = mailto(("dana@northwind.test", "lee.ops+cred@northwind.test"), "Next steps & pricing",
                  "Hi Dana,\n\nThanks for today: 50% off?")
    assert link == ("mailto:dana@northwind.test,lee.ops+cred@northwind.test?subject=Next%20steps%20%26%20pricing"
                    "&body=Hi%20Dana%2C%0D%0A%0D%0AThanks%20for%20today%3A%2050%25%20off%3F")
    assert mailto((), "Hi", "Body") == "mailto:?subject=Hi&body=Body"


def test_a_draft_too_long_for_a_mail_link_falls_back_to_copy():
    assert mailto(("dana@northwind.test",), "Next steps", "word " * (MAILTO_MAX // 4)) is None
    assert copy_text("Next steps", "Hi Dana") == "Subject: Next steps\n\nHi Dana"


# ---- the sent and dismissed marks ------------------------------------------------------------------------------
def test_a_follow_up_can_be_marked_sent_or_dismissed_and_undone(tmp_path):
    store = FollowUpStore(tmp_path / "d.db")
    store.mark_follow_up(6, SENT, 3)
    store.mark_follow_up(7, DISMISSED, 3)
    assert store.settled_follow_ups([6, 7, 8]) == frozenset({6, 7})
    assert store.follow_up_mark(6).state == SENT and store.follow_up_mark(6).user_id == 3
    store.clear_follow_up(6)
    assert store.follow_up_mark(6) is None and FollowUpStore(tmp_path / "d.db").settled_follow_ups([7]) == {7}
    store.forget_meeting(7)
    assert store.settled_follow_ups([7]) == frozenset()
    with pytest.raises(ValueError):
        store.mark_follow_up(6, "emailed", 3)


# ---- the pages -------------------------------------------------------------------------------------------------
def analysed(meeting_id=6, days_ago=1, owner=1):
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=meeting_id, owner_id=owner,
                                             title="Northwind discovery", started_at=when),
                          transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE), analyzed_at=when)


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    made.operator_engine.rows = [dict(ROW, data={"attendees": ATTENDEES, "title": "Northwind discovery"})]
    made.service.store.save(analysed())
    return made


def followup_of(page):
    return page.split('id="sec-followup"', 1)[1].split("</details>", 1)[0]


def nudge_on(world):
    return 'href="/emails/customer/6"' in world.client(ADMIN).get("/home").text


def save_draft(browser, subject, body, action="save"):
    return browser.post("/meetings/6/follow-up", data={"subject": subject, "body": body, "action": action},
                        headers=ORIGIN, follow_redirects=False)


def test_the_draft_is_an_editable_box_with_writing_help_and_send_tools(world):
    section = followup_of(unescape(world.client(ADMIN).get("/meetings/6").text))
    assert re.search(r'<textarea[^>]*name="body"[^>]*data-ai-assist="follow-up"', section)
    assert 'name="subject"' in section and 'value="Next steps"' in section and "Hi Sam, ..." in section
    link = re.search(r'<a[^>]*href="(mailto:[^"]*)"[^>]*>(?:[^<]|<[^>]*>)*?Open in email', section).group(1)
    assert link.startswith("mailto:dana@northwind.test,lee.ops+cred@northwind.test?subject=Next%20steps&body=")
    assert "ben@" not in link and "contoso" not in link
    assert "Copy subject and body" in section and "Mark as sent" in section
    assert "/static/followup.js" in unescape(world.client(ADMIN).get("/meetings/6").text)


def test_an_edited_draft_persists_across_reloads_and_can_be_restored(world):
    admin = world.client(ADMIN)
    saved = save_draft(admin, "Pilot next steps", "Hi Dana,\r\n\r\nGreat to meet you.")
    assert saved.status_code == 303 and saved.headers["location"].endswith("#sec-followup")
    section = followup_of(unescape(world.client(ADMIN).get("/meetings/6").text))
    assert 'value="Pilot next steps"' in section and "Hi Dana,\n\nGreat to meet you." in section
    assert "Edited by" in section and "subject=Pilot%20next%20steps" in section
    assert world.service.store.get(6).analysis.follow_up_email.subject == "Next steps"
    save_draft(admin, "", "", action="restore")
    assert 'value="Next steps"' in followup_of(unescape(admin.get("/meetings/6").text))


def test_mark_as_sent_clears_the_home_nudge_and_can_be_undone(world):
    admin = world.client(ADMIN)
    assert nudge_on(world)
    marked = admin.post("/meetings/6/follow-up/sent", data={"next": "/meetings/6"}, headers=ORIGIN,
                        follow_redirects=False)
    assert marked.status_code == 303
    assert not nudge_on(world)
    section = followup_of(unescape(admin.get("/meetings/6").text))
    assert "Marked as sent by" in section
    admin.post("/meetings/6/follow-up/sent", data={"action": "undo"}, headers=ORIGIN)
    assert nudge_on(world)


def test_mark_as_sent_keeps_the_draft_as_it_was_typed_and_sent(world):
    admin = world.client(ADMIN)
    section = followup_of(unescape(admin.get("/meetings/6").text))
    button = re.search(r'<button[^>]*>(?:[^<]|<[^>]*>)*?Mark as sent', section).group(0)
    form_id = re.search(r'<form[^>]*action="/meetings/6/follow-up"[^>]*id="([^"]+)"', section).group(1)
    assert f'form="{form_id}"' in button and 'formaction="/meetings/6/follow-up/sent"' in button
    assert re.search(r'<input type="hidden" name="draft" value="1">', section)       # the draft goes with the mark
    marked = admin.post("/meetings/6/follow-up/sent", data={"draft": "1", "subject": "Pilot next steps",
                                                            "body": "Hi Dana,\r\nSent.", "next": "/meetings/6"},
                        headers=ORIGIN, follow_redirects=False)
    assert marked.status_code == 303 and "error=" not in marked.headers["location"]
    section = followup_of(unescape(admin.get("/meetings/6").text))
    assert 'value="Pilot next steps"' in section and "Hi Dana,\nSent." in section and "Marked as sent by" in section
    assert not nudge_on(world)
    emptied = admin.post("/meetings/6/follow-up/sent", data={"draft": "1", "subject": "", "body": ""}, headers=ORIGIN,
                         follow_redirects=False)
    assert "error=" in emptied.headers["location"]                     # said, and the kept draft is unchanged
    assert 'value="Pilot next steps"' in followup_of(unescape(admin.get("/meetings/6").text))


def test_undoing_a_mark_is_on_the_audit_log(world):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/follow-up/sent", headers=ORIGIN)
    admin.post("/meetings/6/follow-up/sent", data={"action": "undo"}, headers=ORIGIN)
    audit = unescape(admin.get("/admin/audit").text)
    assert "marked a follow-up as sent" in audit and "reopened a follow-up" in audit


def test_a_customer_who_hosts_the_call_is_in_the_mail_link(world):
    world.operator_engine.rows = [dict(ROW, data={"attendees": ATTENDEES[2:3], "organizer": {"email": "amy@fabrikam.test"},
                                                  "title": "Northwind discovery"})]
    world.service.store.remember_meetings(world.operator_engine.rows)
    section = followup_of(unescape(world.client(ADMIN).get("/meetings/6").text))
    assert 'href="mailto:amy@fabrikam.test?subject=' in section and "To: amy@fabrikam.test." in section


def test_the_home_nudge_can_be_dismissed(world):
    admin = world.client(ADMIN)
    home = unescape(admin.get("/home").text)
    assert re.search(r'<form[^>]*action="/meetings/6/follow-up/dismiss"', home) and "Dismiss" in home
    assert "Dialo hasn't sent it" not in home
    admin.post("/meetings/6/follow-up/dismiss", data={"next": "/home"}, headers=ORIGIN)
    assert not nudge_on(world)


def test_dialo_never_emails_the_customer_itself(world):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/follow-up/sent", headers=ORIGIN)
    log = EmailLog(world.settings.data_dir / "dialo.db")
    assert log.entries(None, limit=10) == [] and not log.already_sent("customer:6")


def test_only_people_who_can_act_on_the_meeting_change_the_draft_or_its_mark(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    save_draft(sam, "Sneaky", "Sneaky body")
    sam.post("/meetings/6/follow-up/sent", headers=ORIGIN)
    assert nudge_on(world)
    assert "Sneaky" not in unescape(world.client(ADMIN).get("/meetings/6").text)


def test_the_chip_reads_draft_follow_up_and_its_page_has_the_same_tools(world):
    world.service.store.save(analysed().model_copy(update={"analysis": Analysis.model_validate(
        {**SAMPLE, "recommended_actions": [{"action": "Send the recap", "type": "SEND_EMAIL"}]})}))
    admin = world.client(ADMIN)
    page = unescape(admin.get("/meetings/6").text)
    assert re.search(r'<a class="chip"[^>]*href="/emails/customer/6"[^>]*>\s*Draft follow-up', page)
    save_draft(admin, "Pilot next steps", "Hi Dana")
    world.service.store.remember_meetings(world.operator_engine.rows)
    preview = unescape(admin.get("/emails/customer/6").text)
    assert 'value="Pilot next steps"' in preview and "Open in email" in preview and "Mark as sent" in preview
    assert "mailto:dana@northwind.test" in preview and "Dialo never sends" not in preview
    assert "Dialo never emails customers" in preview
