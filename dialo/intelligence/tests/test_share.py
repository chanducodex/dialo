"""Sharing a meeting: grants to colleagues, and expiring links (password, scope, who may open, clips)."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.share_store import (EXPIRY_DAYS, LinkOptions, ShareError, ShareStore, clean_restriction,
                                     viewer_allowed)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    return ShareStore(tmp_path / "s.db")


def options(**changes):
    return LinkOptions(**{"days": 7, "password": "", "show_recording": True, "allow_download": False,
                          "restrict_to": (), "clip_start": None, "clip_end": None, **changes})


# ---- grants -------------------------------------------------------------------------------------------
def test_grants_are_listed_checked_and_revoked(store):
    store.grant(6, user_id=2, owner_id=1, granted_by=1, now=NOW)
    store.grant(6, user_id=2, owner_id=1, granted_by=1, now=NOW)          # twice is one grant
    store.grant(7, user_id=3, owner_id=1, granted_by=1, now=NOW)
    assert store.granted(6, 2) and not store.granted(6, 3)
    assert [g["user_id"] for g in store.grants_for(6)] == [2]
    assert store.meetings_for(2) == [6]
    store.revoke_grant(6, 2)
    assert not store.granted(6, 2) and store.meetings_for(2) == []


# ---- links --------------------------------------------------------------------------------------------
def test_a_link_is_found_only_by_its_token_and_never_stores_it(store, tmp_path):
    token, link = store.create_link(6, owner_id=1, created_by=1, options=options(), now=NOW)
    assert len(token) >= 40 and store.find(token, now=NOW).id == link.id
    assert store.find(token + "x", now=NOW) is None and store.find("", now=NOW) is None
    raw = (tmp_path / "s.db").read_bytes()
    assert token.encode() not in raw                                     # only a hash is kept


def test_links_expire_and_can_be_revoked(store):
    token, link = store.create_link(6, owner_id=1, created_by=1, options=options(days=1), now=NOW)
    assert store.find(token, now=NOW + timedelta(hours=23)) is not None
    assert store.find(token, now=NOW + timedelta(days=1, seconds=1)) is None
    token2, link2 = store.create_link(6, owner_id=1, created_by=1, options=options(), now=NOW)
    store.revoke_link(link2.id, meeting_id=6, now=NOW)
    assert store.find(token2, now=NOW) is None
    assert [l.status(NOW) for l in store.links_for(6)] == ["revoked", "active"]


@pytest.mark.parametrize("days", [0, 2, 91, -1])
def test_only_the_offered_expiries_are_accepted(store, days):
    with pytest.raises(ShareError):
        store.create_link(6, owner_id=1, created_by=1, options=options(days=days), now=NOW)
    assert 90 in EXPIRY_DAYS


def test_passwords_are_hashed_and_checked(store):
    token, link = store.create_link(6, owner_id=1, created_by=1, options=options(password="blue harbour 42"), now=NOW)
    assert link.has_password and store.check_password(link, "blue harbour 42") and not store.check_password(link, "nope")
    with pytest.raises(ShareError):
        store.create_link(6, owner_id=1, created_by=1, options=options(password="short"), now=NOW)


def test_opens_are_counted_with_a_hashed_address(store):
    token, link = store.create_link(6, owner_id=1, created_by=1, options=options(), now=NOW)
    store.opened(link, "203.0.113.9", viewer_user_id=None, now=NOW)
    store.opened(link, "203.0.113.9", viewer_user_id=4, now=NOW + timedelta(minutes=1))
    found = store.links_for(6)[0]
    assert found.uses == 2 and found.last_opened_at.startswith("2026-12-08T09:01")
    assert "203.0.113.9" not in str(store._rows("SELECT * FROM share_opens"))


def test_clips_need_a_sensible_range(store):
    token, link = store.create_link(6, owner_id=1, created_by=1, options=options(clip_start=30.5, clip_end=90), now=NOW)
    assert (link.clip_start, link.clip_end) == (30.5, 90.0) and link.is_clip
    for start, end in ((90, 30), (-1, 10), (5, None), (0, 60 * 60 * 13)):
        with pytest.raises(ShareError):
            store.create_link(6, owner_id=1, created_by=1, options=options(clip_start=start, clip_end=end), now=NOW)


def test_forgetting_a_meeting_removes_its_grants_and_links(store):
    store.grant(6, user_id=2, owner_id=1, granted_by=1, now=NOW)
    token, _ = store.create_link(6, owner_id=1, created_by=1, options=options(), now=NOW)
    store.forget_meeting(6)
    assert not store.granted(6, 2) and store.find(token, now=NOW) is None and store.links_for(6) == []


# ---- who may open a restricted link --------------------------------------------------------------------
def test_restrictions_are_cleaned():
    assert clean_restriction(" Sam@Acme.test, @globex.test\nnorthwind.example ") == (
        "sam@acme.test", "globex.test", "northwind.example")
    for bad in ("not an address", "a@b", "x" * 300 + ".com", ",".join(f"a{i}.test" for i in range(60))):
        with pytest.raises(ShareError):
            clean_restriction(bad)


@pytest.mark.parametrize("email, allowed", [("sam@acme.test", True), ("SAM@ACME.TEST", True), ("ann@acme.test", False),
                                            ("lee@globex.test", True), ("lee@eu.globex.test", True),
                                            ("lee@globex.test.evil", False), (None, False)])
def test_viewer_matching(email, allowed):
    assert viewer_allowed(("sam@acme.test", "globex.test"), email) is allowed


def test_anyone_may_open_an_unrestricted_link():
    assert viewer_allowed((), None)
