"""Private meetings: only the people who were part of a meeting may see it, by any path."""
from datetime import datetime, timezone
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.notify import Brand
from dialo_intel.private_store import Privacy, PrivateStore
from dialo_intel.routines import RoutineRunner
from dialo_intel.routines_store import RoutineStore, Spec
from tests.collab_world import (ADMIN, ANA, BEN, GIA, MANAGER, MEETING, SAM, TITLE, browser, comment, make_private,
                                make_world, user)
from tests.fakes import ORIGIN


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


def sees(world, email: str) -> bool:
    return browser(world, email).get(f"/meetings/{MEETING}").status_code == 200


def test_managers_and_admins_see_a_team_meeting_until_it_is_made_private(world):
    for email in (MANAGER, ADMIN):
        assert sees(world, email)
        assert TITLE in unescape(browser(world, email).get("/?scope=team").text)
    done = make_private(world)
    assert done.status_code == 303 and "Private" in unquote_plus(done.headers["location"])
    for email in (MANAGER, ADMIN):
        page_of = browser(world, email)
        assert page_of.get(f"/meetings/{MEETING}").status_code == 404
        for path in ("/?scope=team", "/home", "/digest?scope=team", "/ask"):
            assert TITLE not in unescape(page_of.get(path).text), (email, path)


def test_participants_keep_access_and_others_never_had_it(world):
    make_private(world)
    browser(world, SAM).post(f"/meetings/{MEETING}/share/grant", data={"user_id": user(world, GIA).id}, headers=ORIGIN)
    assert sees(world, SAM) and sees(world, ANA) and sees(world, GIA)
    assert not sees(world, BEN)


def test_admins_cant_act_on_or_unlock_a_private_meeting_they_werent_part_of(world):
    make_private(world)
    admin = browser(world, ADMIN)
    unlock = admin.post(f"/meetings/{MEETING}/private", data={"private": ""}, headers=ORIGIN, follow_redirects=False)
    assert unlock.headers["location"].startswith("/?") and world.access.private.is_private(MEETING)
    admin.post(f"/meetings/{MEETING}/rename", data={"title": "Hijacked"}, headers=ORIGIN)
    assert world.engine_of(SAM).rows[0]["data"]["title"] == TITLE
    assert admin.get(f"/meetings/{MEETING}/share").status_code == 404
    assert admin.post(f"/meetings/{MEETING}/share/link", data={"days": "7"}, headers=ORIGIN).status_code == 404
    assert comment(admin, "peek").headers["location"].startswith("/?")
    assert world.notifier.comments.count(MEETING) == 0


def test_making_it_private_ends_its_public_links_and_new_ones_need_the_owner_on_purpose(world):
    sam = browser(world, SAM)
    sam.post(f"/meetings/{MEETING}/share/link", data={"days": "7"}, headers=ORIGIN)
    assert [l.status(datetime.now(timezone.utc)) for l in world.access.grants.links_for(MEETING)] == ["active"]
    done = make_private(world)
    assert "1 share link ended" in unquote_plus(done.headers["location"])
    assert [l.status(datetime.now(timezone.utc)) for l in world.access.grants.links_for(MEETING)] == ["revoked"]
    refused = sam.post(f"/meetings/{MEETING}/share/link", data={"days": "7"}, headers=ORIGIN)
    assert refused.status_code == 400 and "private" in unescape(refused.text)
    ok = sam.post(f"/meetings/{MEETING}/share/link", data={"days": "7", "confirm_private": "yes"}, headers=ORIGIN,
                  follow_redirects=False)
    assert ok.status_code == 303 and len(world.access.grants.links_for(MEETING)) == 2


def test_team_search_routines_and_weekly_digests_leave_it_out(world):
    world.engine_of(SAM).hits = [{"meeting_db_id": MEETING, "text": "the price is fine", "speaker": "Sam", "start": 3}]
    manager = browser(world, MANAGER)
    assert TITLE in unescape(manager.get("/search?q=price&scope=team").text)
    make_private(world)
    assert TITLE not in unescape(manager.get("/search?q=price&scope=team").text)
    boss = user(world, MANAGER)
    runner = RoutineRunner(world.service, world.accounts, world.settings, RoutineStore(world.settings.data_dir / "r.db"),
                           world.access)
    spec = Spec("Risks", "Which deals are at risk?", "team", "", "weekly", 0, "09:00", False)
    assert [s.meeting.meeting_id for s in runner.material(boss, spec)] == []
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(world.settings.data_dir / "e.db"),
                         None, Brand("http://dialo.localhost:3220"))
    digests = [e for e in worker.weekly(datetime.now().astimezone()) if e.to == (MANAGER,) or e.to == (ADMIN,)]
    assert digests and all(TITLE not in e.text for e in digests if e.kind != "rep_weekly")
    own = [e for e in worker.weekly(datetime.now().astimezone()) if e.to == (SAM,)]
    assert own and TITLE in own[0].text                              # the owner's own summary keeps it


def test_making_it_visible_again_gives_the_team_back(world):
    make_private(world)
    make_private(world, on=False)
    assert sees(world, MANAGER) and not world.access.private.is_private(MEETING)
    audit = [a["action"] for a in world.accounts.users.audit(20)]
    assert "made a meeting private" in audit and "made a meeting visible to the team" in audit


def test_the_lock_shows_in_lists_and_on_the_page(world):
    make_private(world)
    sam = browser(world, SAM)
    page = unescape(sam.get(f"/meetings/{MEETING}").text)
    assert "Private" in page and "Make visible to team" in page
    assert 'title="Private"' in sam.get("/").text


def test_privacy_filters_without_engine_calls(world):
    privacy = Privacy(world.access.private, world.access.grants, world.service.store)
    stored = world.service.store.all()
    boss, ana = user(world, MANAGER), user(world, ANA)
    assert len(privacy.analyses(boss, stored)) == 1
    world.access.private.set_private(MEETING, private=True, owner_engine_id=None, by_user_id=1)
    assert privacy.analyses(boss, stored) == [] and len(privacy.analyses(ana, stored)) == 1
    assert privacy.rows(boss, world.engine_of(SAM).rows) == []
    assert not privacy.hides(boss, None, None)


def test_the_private_flag_is_idempotent_and_forgotten_with_the_meeting(tmp_path):
    store = PrivateStore(tmp_path / "p.db")
    assert store.set_private(7, private=True, owner_engine_id=2, by_user_id=1)
    assert not store.set_private(7, private=True, owner_engine_id=2, by_user_id=1)
    assert store.private_ids() == {7} and store.is_private(7) and not store.is_private(None)
    store.forget(7)
    assert not store.is_private(7)
