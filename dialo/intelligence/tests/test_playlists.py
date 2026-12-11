"""Playlists: a call library of whole meetings and moments, each with a note, kept private, shared with named
colleagues or open to the team. Every item is checked against the reader's own access to its meeting, and a
meeting made private leaves the team's playlists."""
import re
import time
from datetime import datetime, timezone
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel.playlists_store import MAX_ITEMS, PlaylistError, PlaylistStore
from tests.collab_world import (ADMIN, ANA, BEN, GIA, MANAGER, MEETING, SAM, TITLE, browser, make_private,
                                make_world, user)
from tests.fakes import ORIGIN, World

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def world(tmp_path, monkeypatch):
    built = make_world(tmp_path, monkeypatch)
    built.playlists = PlaylistStore(built.settings.data_dir / "dialo.db")
    return built


def create(client, name: str, visibility: str = "private", about: str = "") -> int:
    done = client.post("/playlists", data={"name": name, "visibility": visibility, "about": about}, headers=ORIGIN,
                       follow_redirects=False)
    assert done.status_code == 303, done.text
    return int(re.match(r"/playlists/(\d+)", done.headers["location"]).group(1))


def add(client, playlist_id, meeting_id: int = MEETING, **fields):
    data = {"meeting_id": str(meeting_id), "playlist_id": str(playlist_id), **fields}
    return client.post("/playlists/add", data=data, headers=ORIGIN, follow_redirects=False)


def banner(response) -> str:
    return unquote_plus(response.headers["location"])


def page_of(client, playlist_id: int) -> str:
    response = client.get(f"/playlists/{playlist_id}")
    assert response.status_code == 200, response.status_code
    return unescape(response.text)


# ---- the store ------------------------------------------------------------------------------------------------------
def test_a_playlist_keeps_its_items_in_order_with_their_notes(tmp_path):
    store = PlaylistStore(tmp_path / "dialo.db")
    playlist = store.create(owner_id=1, name="  Discovery done well ", about="", visibility="team", now=NOW)
    assert playlist.name == "Discovery done well" and playlist.visibility == "team"
    first = store.add_item(playlist.id, meeting_id=40, start_s=None, end_s=None, note="Great opener", added_by=1, now=NOW)
    second = store.add_item(playlist.id, meeting_id=41, start_s=65.0, end_s=130.5, note="", added_by=1, now=NOW)
    assert [i.id for i in store.items(playlist.id)] == [first.id, second.id]
    assert (first.kind, second.kind) == ("meeting", "clip")
    assert store.move(playlist.id, second.id, "up") and [i.id for i in store.items(playlist.id)] == [second.id, first.id]
    assert not store.move(playlist.id, second.id, "up")                     # already first
    store.set_note(playlist.id, first.id, "Listen for the pause")
    assert store.items(playlist.id)[1].note == "Listen for the pause"
    assert store.remove_item(playlist.id, first.id) and [i.id for i in store.items(playlist.id)] == [second.id]


@pytest.mark.parametrize("start, end, words", [(None, 30.0, "start"), (90.0, 30.0, "before"), (-1.0, 3.0, "start")])
def test_a_moment_needs_a_start_before_its_end(tmp_path, start, end, words):
    store = PlaylistStore(tmp_path / "dialo.db")
    playlist = store.create(owner_id=1, name="Objections", about="", visibility="private", now=NOW)
    with pytest.raises(PlaylistError, match=words):
        store.add_item(playlist.id, meeting_id=40, start_s=start, end_s=end, note="", added_by=1, now=NOW)


def test_names_visibility_and_size_are_checked(tmp_path):
    store = PlaylistStore(tmp_path / "dialo.db")
    with pytest.raises(PlaylistError, match="name"):
        store.create(owner_id=1, name="   ", about="", visibility="private", now=NOW)
    with pytest.raises(PlaylistError):
        store.create(owner_id=1, name="Wins", about="", visibility="everyone", now=NOW)
    playlist = store.create(owner_id=1, name="Wins", about="", visibility="private", now=NOW)
    for n in range(MAX_ITEMS):
        store.add_item(playlist.id, meeting_id=n + 1, start_s=None, end_s=None, note="", added_by=1, now=NOW)
    with pytest.raises(PlaylistError, match=str(MAX_ITEMS)):
        store.add_item(playlist.id, meeting_id=999, start_s=None, end_s=None, note="", added_by=1, now=NOW)


def test_private_meetings_leave_team_playlists_only(tmp_path):
    store = PlaylistStore(tmp_path / "dialo.db")
    team = store.create(owner_id=1, name="Team wins", about="", visibility="team", now=NOW)
    mine = store.create(owner_id=1, name="My notes", about="", visibility="private", now=NOW)
    for playlist in (team, mine):
        store.add_item(playlist.id, meeting_id=40, start_s=None, end_s=None, note="", added_by=1, now=NOW)
        store.add_item(playlist.id, meeting_id=41, start_s=None, end_s=None, note="", added_by=1, now=NOW)
    assert store.drop_private_from_team(frozenset({40})) == 1
    assert [i.meeting_id for i in store.items(team.id)] == [41]
    assert [i.meeting_id for i in store.items(mine.id)] == [40, 41]


# ---- making and filling playlists ------------------------------------------------------------------------------------
def test_a_rep_adds_a_moment_from_the_meeting_page_and_the_playlist_shows_it(world):
    sam = browser(world, SAM)
    playlist = create(sam, "Pricing objections", "team", about="Calls where price came up")
    meeting_page = unescape(sam.get(f"/meetings/{MEETING}").text)
    assert 'action="/playlists/add"' in meeting_page and "Pricing objections" in meeting_page
    done = add(sam, playlist, clip_start="65", clip_end="130.5", note="Handles the discount ask well")
    assert done.headers["location"].startswith(f"/meetings/{MEETING}") and "Added to" in banner(done)
    page = page_of(sam, playlist)
    assert TITLE in page and "Handles the discount ask well" in page and "1:05–2:10" in page
    assert f'href="/meetings/{MEETING}?t=65' in page


def test_a_new_playlist_can_be_made_while_adding(world):
    sam = browser(world, SAM)
    done = add(sam, "new", new_name="Onboarding: first calls", note="")
    assert "Added to" in banner(done)
    mine = world.playlists.owned_by(user(world, SAM).id)
    assert [p.name for p in mine] == ["Onboarding: first calls"] and mine[0].visibility == "private"
    assert [i.kind for i in world.playlists.items(mine[0].id)] == ["meeting"]


def test_adding_needs_access_to_the_meeting(world):
    ben = browser(world, BEN)
    playlist = create(ben, "Ben's picks")
    refused = add(ben, playlist)
    assert "isn't yours" in banner(refused) and world.playlists.items(playlist) == []


def test_only_the_owner_changes_a_playlist(world):
    sam, manager = browser(world, SAM), browser(world, MANAGER)
    playlist = create(sam, "Team wins", "team")
    add(sam, playlist)
    item = world.playlists.items(playlist)[0]
    for path, data in ((f"/playlists/{playlist}/items/{item.id}/remove", {}),
                       (f"/playlists/{playlist}/items/{item.id}/note", {"note": "mine now"}),
                       (f"/playlists/{playlist}/edit", {"name": "Hijacked", "visibility": "team"}),
                       (f"/playlists/{playlist}/share", {"user_id": user(world, BEN).id}),
                       (f"/playlists/{playlist}/items/{item.id}/move", {"direction": "down"}),
                       (f"/playlists/{playlist}/delete", {})):
        manager.post(path, data=data, headers=ORIGIN)
    assert world.playlists.get(playlist).name == "Team wins" and len(world.playlists.items(playlist)) == 1
    assert world.playlists.shares(playlist) == []
    assert world.playlists.items(playlist)[0].note == ""
    assert add(manager, playlist).status_code == 303 and len(world.playlists.items(playlist)) == 1


def test_items_move_get_notes_and_go(world):
    sam = browser(world, SAM)
    playlist = create(sam, "Coaching")
    add(sam, playlist, note="first")
    add(sam, playlist, clip_start="10", clip_end="20", note="second")
    first, second = world.playlists.items(playlist)
    sam.post(f"/playlists/{playlist}/items/{second.id}/move", data={"direction": "up"}, headers=ORIGIN)
    assert [i.id for i in world.playlists.items(playlist)] == [second.id, first.id]
    sam.post(f"/playlists/{playlist}/items/{first.id}/note", data={"note": "<b>listen</b>"}, headers=ORIGIN)
    raw = sam.get(f"/playlists/{playlist}").text
    assert "&lt;b&gt;listen&lt;/b&gt;" in raw and "<b>listen</b>" not in raw
    sam.post(f"/playlists/{playlist}/items/{second.id}/remove", headers=ORIGIN)
    assert [i.id for i in world.playlists.items(playlist)] == [first.id]
    sam.post(f"/playlists/{playlist}/delete", headers=ORIGIN)
    assert world.playlists.get(playlist) is None


# ---- who sees what ---------------------------------------------------------------------------------------------------
def test_a_colleague_without_access_sees_the_item_as_unavailable(world):
    sam = browser(world, SAM)
    playlist = create(sam, "Team wins", "team")
    add(sam, playlist, note="Secret pricing detail")
    ben_page = page_of(browser(world, BEN), playlist)
    assert "You don't have access to this meeting" in ben_page
    assert TITLE not in ben_page and "Secret pricing detail" not in ben_page and f"/meetings/{MEETING}" not in ben_page
    manager_page = page_of(browser(world, MANAGER), playlist)
    assert TITLE in manager_page and "Secret pricing detail" in manager_page


def test_making_a_meeting_private_removes_it_from_team_playlists(world):
    sam = browser(world, SAM)
    team, own = create(sam, "Team wins", "team"), create(sam, "My keepers")
    add(sam, team)
    add(sam, own)
    make_private(world)
    manager_page = page_of(browser(world, MANAGER), team)
    assert TITLE not in manager_page and world.playlists.items(team) == []
    assert TITLE in page_of(sam, own)                                     # the owner's own list keeps it
    refused = add(sam, team)
    assert "private" in banner(refused) and world.playlists.items(team) == []


def test_turning_a_playlist_team_wide_takes_private_meetings_out(world):
    sam = browser(world, SAM)
    playlist = create(sam, "Keepers")
    add(sam, playlist)
    make_private(world)
    done = sam.post(f"/playlists/{playlist}/edit", data={"name": "Keepers", "visibility": "team"}, headers=ORIGIN,
                    follow_redirects=False)
    assert "1 item" in banner(done) and world.playlists.items(playlist) == []


def test_a_private_playlist_is_shared_with_named_colleagues_only(world):
    sam = browser(world, SAM)
    playlist = create(sam, "For Gia")
    add(sam, playlist)
    assert browser(world, GIA).get(f"/playlists/{playlist}").status_code == 404
    sam.post(f"/playlists/{playlist}/share", data={"user_id": user(world, GIA).id}, headers=ORIGIN)
    gia = browser(world, GIA)
    assert "For Gia" in unescape(gia.get("/playlists").text)
    assert "You don't have access to this meeting" in page_of(gia, playlist)   # the playlist, not the meeting
    assert browser(world, BEN).get(f"/playlists/{playlist}").status_code == 404
    assert "For Gia" not in unescape(browser(world, BEN).get("/playlists").text)
    sam.post(f"/playlists/{playlist}/share/{user(world, GIA).id}/remove", headers=ORIGIN)
    assert gia.get(f"/playlists/{playlist}").status_code == 404


def test_the_list_page_groups_mine_shared_and_team(world):
    sam, ana = browser(world, SAM), browser(world, ANA)
    create(sam, "Sam's team picks", "team")
    create(sam, "Sam's private picks")
    page = unescape(ana.get("/playlists").text)
    assert "Sam's team picks" in page and "Sam's private picks" not in page
    assert "Your playlists" in page and 'action="/playlists"' in page


def test_playlist_changes_are_in_the_audit_log_by_id(world):
    sam = browser(world, SAM)
    playlist = create(sam, "Pricing call highlights", "team")
    add(sam, playlist)
    sam.post(f"/playlists/{playlist}/share", data={"user_id": user(world, GIA).id}, headers=ORIGIN)
    rows = world.accounts.users.audit(20)
    actions = [r["action"] for r in rows]
    assert "created a playlist" in actions and "added to a playlist" in actions and "shared a playlist" in actions
    assert not any("Pricing call highlights" in f"{r['target']} {r['detail']}" for r in rows)
    added = next(r for r in rows if r["action"] == "added to a playlist")
    assert added["target"] == f"playlist {playlist}" and added["meeting_id"] == MEETING


def test_a_playlist_made_while_adding_is_in_the_audit_log(world):
    sam = browser(world, SAM)
    add(sam, "new", new_name="Pricing call highlights")
    made = world.playlists.owned_by(user(world, SAM).id)[0]
    rows = world.accounts.users.audit(20)
    created = [r for r in rows if r["action"] == "created a playlist"]
    assert [r["target"] for r in created] == [f"playlist {made.id}"]
    assert not any("Pricing call highlights" in f"{r['target']} {r['detail']}" for r in rows)


def test_a_private_meeting_offers_only_private_playlists(world):
    sam = browser(world, SAM)
    create(sam, "Team wins", "team")
    create(sam, "My keepers")
    make_private(world)
    card = re.search(r'<details id="add-to-playlist">(.*?)</details>', unescape(sam.get(f"/meetings/{MEETING}").text),
                     re.S).group(1)
    assert "My keepers" in card and "Team wins" not in card and "private" in card


def test_an_access_check_that_runs_late_says_so_instead_of_no_access(world, monkeypatch):
    from dialo_intel import playlists_view

    sam = browser(world, SAM)
    playlist = create(sam, "Team wins", "team")
    add(sam, playlist, note="Listen for the pause")
    engine = world.engine_of(SAM)
    slow = engine.meeting
    monkeypatch.setattr(engine, "meeting", lambda meeting_id: (time.sleep(0.6), slow(meeting_id))[1])
    monkeypatch.setattr(playlists_view, "ACCESS_DEADLINE_S", 0.05)
    page = page_of(sam, playlist)
    assert "couldn't check" in page and "You don't have access" not in page and "Listen for the pause" not in page


class CountingAccess:
    """can_read for the access tests: `open` meetings may be read, `broken` ones raise; every ask is counted."""

    def __init__(self, open_ids=(), broken=()):
        self.open, self.broken, self.asked, self.locked = set(open_ids), set(broken), [], set()
        self.private = self

    def private_ids(self):
        return frozenset(self.locked)

    def can_read(self, user, meeting_id):
        self.asked.append(meeting_id)
        if meeting_id in self.broken:
            raise ValueError("unexpected answer")
        return meeting_id in self.open


def reader(role: str = "member"):
    from types import SimpleNamespace
    return SimpleNamespace(id=7, role=role)


def test_each_meeting_is_asked_once_and_answers_stand_for_a_minute():
    from dialo_intel.playlists_view import ACCESS_KEPT_S, CLOSED, OPEN, RecentAccess, readable

    access, now = CountingAccess(open_ids={40}), [100.0]
    recent = RecentAccess(now=lambda: now[0])
    assert readable(access, reader(), [40, 41, 40, 41, 40], recent) == {40: OPEN, 41: CLOSED}
    assert sorted(access.asked) == [40, 41]                              # each meeting once in a view
    assert readable(access, reader(), [41, 40], recent) == {40: OPEN, 41: CLOSED}
    assert sorted(access.asked) == [40, 41]                              # opened again soon after: not asked again
    assert readable(access, reader("manager"), [40], recent) == {40: OPEN} and access.asked[-1] == 40   # new role
    now[0] += ACCESS_KEPT_S + 1
    readable(access, reader(), [40, 41], recent)
    assert sorted(access.asked) == [40, 40, 40, 41, 41]                  # a minute later: asked again


def test_a_kept_answer_does_not_open_a_meeting_made_private_since():
    from dialo_intel.playlists_view import CLOSED, OPEN, RecentAccess, readable

    access, recent = CountingAccess(open_ids={40}), RecentAccess()
    assert readable(access, reader(), [40], recent) == {40: OPEN}
    access.locked, access.open = {40}, set()                              # private now: this reader wasn't in it
    assert readable(access, reader(), [40], recent) == {40: CLOSED} and access.asked == [40, 40]


def test_a_failed_check_is_not_kept():
    from dialo_intel.playlists_view import CLOSED, RecentAccess, readable

    access, recent = CountingAccess(broken={40}), RecentAccess()
    assert readable(access, reader(), [40], recent) == {40: CLOSED}
    readable(access, reader(), [40], recent)
    assert access.asked == [40, 40]


def test_opening_a_playlist_again_soon_after_does_not_ask_the_engine_again(world, monkeypatch):
    sam = browser(world, SAM)
    playlist = create(sam, "Team wins", "team")
    add(sam, playlist, note="Listen for the pause")
    reads = []

    def counted(real):
        def meeting(meeting_id):
            reads.append(meeting_id)
            return real(meeting_id)
        return meeting
    for email in (SAM, MANAGER):
        engine = world.engine_of(email)
        monkeypatch.setattr(engine, "meeting", counted(engine.meeting))
    manager = browser(world, MANAGER)
    assert TITLE in page_of(manager, playlist) and reads
    asked = len(reads)
    assert TITLE in page_of(manager, playlist) and len(reads) == asked


def test_a_meeting_made_private_closes_at_once_in_a_playlist_seen_before(world):
    sam, manager = browser(world, SAM), browser(world, MANAGER)
    playlist = create(sam, "For my manager")
    add(sam, playlist, note="Listen for the pause")
    sam.post(f"/playlists/{playlist}/share", data={"user_id": user(world, MANAGER).id}, headers=ORIGIN)
    assert TITLE in page_of(manager, playlist)
    make_private(world)
    page = page_of(manager, playlist)
    assert "You don't have access to this meeting" in page and TITLE not in page and "Listen for the pause" not in page


def test_an_empty_playlist_tells_only_its_owner_how_to_fill_it(world):
    sam = browser(world, SAM)
    playlist = create(sam, "Team wins", "team")
    assert "Add to playlist" in page_of(sam, playlist)
    other = page_of(browser(world, BEN), playlist)
    assert "Nothing here yet." in other and "Add to playlist" not in other


def test_playlists_is_in_the_menu(world):
    html = browser(world, SAM).get("/home").text
    assert 'href="/playlists"' in html


def test_a_deleted_meeting_leaves_every_playlist(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    playlist = create(admin, "Best moments", "team")
    add(admin, playlist, meeting_id=6)
    admin.post("/meetings/6/delete", data={"confirm": "delete"}, headers=ORIGIN)
    assert world.operator_engine.deleted == [6] and PlaylistStore(tmp_path / "dialo.db").items(playlist) == []


# ---- the clip form ---------------------------------------------------------------------------------------------------
def test_the_clip_form_can_add_the_clip_to_a_playlist(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    playlist = create(admin, "Best moments")
    page = admin.get("/meetings/6").text
    clip_form = re.search(r'<form method="post" action="/meetings/6/share/link" class="clipbar[^"]*">(.*?)</form>',
                          page, re.S).group(1)
    assert 'formaction="/playlists/add"' in clip_form and f'value="{playlist}"' in clip_form
    done = admin.post("/playlists/add", data={"meeting_id": "6", "playlist_id": str(playlist), "clip_start": "4",
                                              "clip_end": "9", "days": "7", "show_recording": "on"},
                      headers=ORIGIN, follow_redirects=False)
    assert "Added to" in banner(done)
    assert [(i.start_s, i.end_s) for i in PlaylistStore(tmp_path / "dialo.db").items(playlist)] == [(4.0, 9.0)]
