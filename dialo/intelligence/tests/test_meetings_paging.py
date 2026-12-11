"""The Meetings list pages through every recording (not just the newest 50), its search matches what people see
(the AI title, the people on the invite and their companies), and pages name a meeting the way the list does,
never by the engine's meeting id."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from zoneinfo import available_timezones

import pytest

from dialo_intel import meeting_view as view
from dialo_intel.user_tz import TZ_COOKIE
from dialo_intel.engine_client import EngineClient
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.fakes import ROW, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"
START = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
RAW_ID = "abc-defg-hij"


def run(n: int, *, title: str | None = None, owner: int = 1, attendees=None, native: str | None = None,
        platform: str = "teams") -> dict:
    """Recording n: a larger n started later. Titled 'Call 007' unless told otherwise."""
    at = START + timedelta(hours=n)
    data = {"title": title if title is not None else f"Call {n:03d}"} if title != "" else {}
    if attendees:
        data = {**data, "attendees": attendees}
    return {**ROW, "id": n, "user_id": owner, "platform": platform, "native_meeting_id": native or f"n{n}",
            "status": "completed", "start_time": at.strftime("%Y-%m-%dT%H:%M:%S"),
            "end_time": (at + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S"), "data": data}


def newest_first(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: r["start_time"], reverse=True)


def world_with(tmp_path, rows) -> World:
    return World(tmp_path, rows=newest_first(rows))


def listed_ids(html: str) -> set[int]:
    return {int(i) for i in re.findall(r'data-href="/meetings/(\d+)"', html)}


# ---- the engine client pages with an offset --------------------------------------------------------------
def test_the_engine_client_asks_for_a_page_by_offset():
    import httpx
    asked = []

    def handler(request: httpx.Request):
        asked.append(dict(request.url.params))
        return httpx.Response(200, json={"meetings": []})

    client = httpx.Client(base_url="http://engine", transport=httpx.MockTransport(handler))
    EngineClient("http://engine", "key", client=client).meetings(limit=100, offset=200)
    assert asked == [{"limit": "100", "offset": "200"}]


# ---- paging ---------------------------------------------------------------------------------------------
def test_page_three_of_120_meetings_shows_the_oldest(tmp_path):
    browser = world_with(tmp_path, [run(n) for n in range(1, 121)]).client(ADMIN)
    first, third = browser.get("/").text, browser.get("/?page=3").text
    assert listed_ids(first) == set(range(71, 121))
    assert listed_ids(browser.get("/?page=2").text) == set(range(21, 71))
    assert listed_ids(third) == set(range(1, 21))
    assert "Showing 1–50" in first and "Showing 101–120 of 120" in third


def test_older_and_newer_links_move_between_pages(tmp_path):
    browser = world_with(tmp_path, [run(n) for n in range(1, 121)]).client(ADMIN)
    first, second, third = (browser.get(f"/?page={n}").text for n in (1, 2, 3))
    assert 'href="/?page=2"' in first and ">Newer<" not in first
    assert 'href="/?page=1"' in second and 'href="/?page=3"' in second
    assert ">Older<" not in third and 'href="/?page=2"' in third


def test_a_short_list_has_no_pager_links(tmp_path):
    page = world_with(tmp_path, [run(n) for n in range(1, 4)]).client(ADMIN).get("/").text
    assert ">Older<" not in page and ">Newer<" not in page and "Showing 1–3 of 3" in page


def test_a_nonsense_or_far_page_number_is_safe(tmp_path):
    browser = world_with(tmp_path, [run(n) for n in range(1, 61)]).client(ADMIN)
    assert listed_ids(browser.get("/?page=abc").text) == set(range(11, 61))
    assert listed_ids(browser.get("/?page=-4").text) == set(range(11, 61))
    assert listed_ids(browser.get("/?page=40").text) == set(range(1, 11))      # past the end: the last page


def test_the_heading_counts_meetings_only_once_it_has_read_them_all(tmp_path):
    browser = world_with(tmp_path, [run(n) for n in range(1, 121)]).client(ADMIN)
    assert 'class="count' not in browser.get("/").text                 # older ones not read yet: no guess
    assert re.search(r'class="count muted small">120</span>', browser.get("/?page=3").text)


def test_a_page_number_in_other_digits_or_far_too_long_is_safe(tmp_path):
    browser = world_with(tmp_path, [run(n) for n in range(1, 61)]).client(ADMIN)
    superscript = browser.get("/", params={"page": "²"})                 # a digit to str.isdigit, not to int()
    assert superscript.status_code == 200 and listed_ids(superscript.text) == set(range(11, 61))
    huge = browser.get("/", params={"page": "9" * 5000})                 # past what int() reads from text
    assert huge.status_code == 200 and listed_ids(huge.text) == set(range(1, 11))


def test_an_engine_that_ignores_the_offset_still_lists_each_meeting_once(tmp_path):
    world = world_with(tmp_path, [run(n) for n in range(1, 121)])
    rows, calls = world.operator_engine.rows, []

    def first_page_only(limit=50, offset=0):
        calls.append(offset)
        return rows[:limit]

    world.operator_engine.meetings = first_page_only
    browser = world.client(ADMIN)
    calls.clear()
    page = browser.get("/?page=3").text
    ids = [int(i) for i in re.findall(r'data-href="/meetings/(\d+)"', page)]
    assert ids and len(ids) == len(set(ids)) and len(calls) <= 2
    assert ">Older<" not in page                                         # no link to a page it can't read


def test_paging_keeps_the_filters_and_scope(tmp_path):
    rows = [run(n, platform="zoom") for n in range(1, 61)]
    page = world_with(tmp_path, rows).client(ADMIN).get("/?platform=zoom&q=call").text
    assert re.search(r'href="/\?[^"]*q=call[^"]*page=2"', unescape(page))
    assert re.search(r'href="/\?[^"]*platform=zoom[^"]*page=2"', unescape(page))


# ---- searching what the list shows ---------------------------------------------------------------------------
GUEST = [{"email": "pat.lee@northwindhealth.example", "name": "Pat Lee"}]


def test_searching_a_customer_domain_finds_an_untitled_ad_hoc_meeting(tmp_path):
    rows = [run(1, title="", attendees=GUEST, native=RAW_ID, platform="google_meet"),
            *[run(n) for n in range(2, 121)]]                       # the untitled one is the oldest of 120
    browser = world_with(tmp_path, rows).client(ADMIN)
    for query in ("northwindhealth.example", "northwindhealth", "Pat Lee", "pat.lee@northwindhealth.example"):
        page = unescape(browser.get("/", params={"q": query}).text)
        assert listed_ids(page) == {1}, query
        assert "Untitled meeting · Google Meet" in page and RAW_ID not in page


def test_search_matches_the_ai_title_the_list_shows(tmp_path):
    world = world_with(tmp_path, [run(1, title=""), run(2, title="Contoso kickoff")])
    world.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id="n1", meeting_id=1, owner_id=1, started_at=START),
        transcript_source="whisper", analysis=Analysis.model_validate({**SAMPLE, "ai_title": "Globex pricing review"}),
        analyzed_at=START))
    page = unescape(world.client(ADMIN).get("/?q=globex pricing").text)
    assert listed_ids(page) == {1} and "Globex pricing review" in page


def test_the_search_box_says_what_it_matches(tmp_path):
    page = unescape(world_with(tmp_path, [run(1)]).client(ADMIN).get("/").text)
    assert 'placeholder="Search by meeting, company or person"' in page
    assert "name or ID" not in page


def test_matches_reads_the_invite_and_the_shown_title():
    row = run(1, title="", attendees=GUEST)
    assert view.matches(row, "northwind", "", "", title="Untitled meeting")
    assert view.matches(row, "lee", "", "") and not view.matches(row, "globex", "", "")
    assert view.matches(row, "globex", "", "", title="Globex pricing review")


# ---- Team pages from Dialo's own table of meetings ------------------------------------------------------------
def test_the_team_list_pages_from_dialos_own_table_not_each_persons_engine(tmp_path):
    world = World(tmp_path, rows=[])
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    theirs = newest_first([run(n, owner=sam.account, title=f"Sam call {n:03d}") for n in range(1, 61)])
    world.service.store.remember_meetings(theirs)               # as the background pass keeps them
    sam.down = True                                             # the list never asks Sam's engine
    browser = world.client(ADMIN)
    first, second = browser.get("/?scope=team").text, browser.get("/?scope=team&page=2").text
    assert listed_ids(first) == set(range(11, 61)) and listed_ids(second) == set(range(1, 11))
    assert "Recorded by" in first and 'href="/?scope=team&amp;page=2"' in first


def test_the_team_list_leaves_out_a_turned_off_colleagues_meetings(tmp_path):
    world = World(tmp_path, rows=[])
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    world.service.store.remember_meetings([run(5, owner=sam.account, title="Sam's old renewal")])
    admin = world.accounts.users.by_email(ADMIN)
    world.accounts.set_active(admin, world.accounts.users.by_email(SAM).id, False)
    page = unescape(world.client(ADMIN).get("/?scope=team").text)
    assert "Sam's old renewal" not in page                    # their key is revoked: the meeting couldn't open


def test_the_team_list_orders_colleagues_meetings_by_the_time_the_list_shows(tmp_path):
    world = World(tmp_path, rows=[])
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    rows = [run(n, owner=sam.account, title=f"Sam call {n:03d}") for n in range(1, 61)]
    late_start = {**run(61, owner=sam.account, title="Planned for today"), "start_time": rows[0]["start_time"]}
    late_start["data"] = {**late_start["data"], "scheduled_at": (START + timedelta(hours=61)).isoformat()}
    world.service.store.remember_meetings([*rows, late_start])     # the list dates it by its calendar time
    browser = world.client(ADMIN)
    shown = listed_ids(browser.get("/?scope=team").text) | listed_ids(browser.get("/?scope=team&page=2").text)
    assert 61 in listed_ids(browser.get("/?scope=team").text) and shown == set(range(1, 62))


def test_calendar_meetings_ahead_of_the_recordings_dont_empty_the_first_page(tmp_path):
    later = START + timedelta(days=30)
    planned = [{**ROW, "id": 1000 + n, "status": "scheduled", "native_meeting_id": f"p{n}", "start_time": None,
                "end_time": None, "data": {"title": f"Planned {n}", "scheduled_at": (later + timedelta(hours=n)).isoformat()}}
               for n in range(150)]                              # the engine lists calendar rows among the runs
    world = World(tmp_path, rows=[*planned, *newest_first([run(n) for n in range(1, 61)])])
    page = world.client(ADMIN).get("/").text
    assert listed_ids(page) == set(range(11, 61)) and 'href="/?page=2"' in page


def test_a_search_that_reads_only_the_latest_recordings_says_so(tmp_path):
    browser = world_with(tmp_path, [run(n) for n in range(1, 521)]).client(ADMIN)
    page = unescape(browser.get("/?q=call").text)
    assert "searched the latest 500 recordings" in page


def test_the_team_table_never_shows_a_private_meeting_to_someone_who_wasnt_there(tmp_path):
    world = World(tmp_path, rows=[])
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    world.service.store.remember_meetings([run(5, owner=sam.account, title="Secret board prep")])
    from dialo_intel.private_store import PrivateStore
    PrivateStore(tmp_path / "dialo.db").set_private(5, private=True, owner_engine_id=sam.account, by_user_id=2)
    assert "Secret board prep" not in world.client(ADMIN).get("/?scope=team").text


# ---- every page names a meeting the way the list does ----------------------------------------------------------
def analysed(world: World, ai_title: str = "") -> None:
    world.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=6, owner_id=1,
                           started_at=datetime.now(timezone.utc) - timedelta(days=1)),
        transcript_source="whisper", analysis=Analysis.model_validate({**SAMPLE, "ai_title": ai_title}),
        analyzed_at=datetime.now(timezone.utc)))


def h1_and_title(html: str) -> tuple[str, str]:
    heading = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S).group(1)
    return unescape(heading).strip(), unescape(re.search(r"<title>(.*?)</title>", html, re.S).group(1))


def test_the_meeting_page_never_puts_the_engine_id_in_its_heading(tmp_path):
    world = World(tmp_path)
    browser = world.client(ADMIN)
    heading, title = h1_and_title(browser.get("/meetings/6").text)
    assert heading == "Untitled meeting · Teams · 07 Dec" and "2908" not in heading and "2908" not in title
    analysed(world, "Acme CAQH backlog discovery")
    heading, title = h1_and_title(browser.get("/meetings/6").text)
    assert heading == "Acme CAQH backlog discovery" and title.startswith("Acme CAQH backlog discovery")


@pytest.mark.skipif(not available_timezones(), reason="no time zone database on this machine")
def test_an_untitled_meetings_date_is_the_readers_own(tmp_path):
    world = World(tmp_path)                                 # started 7 Dec 10:25 UTC: 8 Dec at UTC+14
    browser = world.client(ADMIN)
    browser.cookies.set(TZ_COOKIE, "Pacific/Kiritimati")
    heading, _title = h1_and_title(browser.get("/meetings/6").text)
    assert heading == "Untitled meeting · Teams · 08 Dec"
    assert "Untitled meeting · Teams · 08 Dec" in unescape(browser.get("/").text)


def test_the_share_page_names_the_meeting_without_its_engine_id(tmp_path):
    page = unescape(World(tmp_path).client(ADMIN).get("/meetings/6/share").text)
    title = re.search(r"<title>(.*?)</title>", page, re.S).group(1)
    assert "2908" not in title and "Untitled meeting · Teams · 07 Dec" in page


def test_ref_title_dates_an_untitled_meeting_in_the_zone_given():
    ref = MeetingRef(platform="teams", native_id="2908", started_at=datetime(2026, 12, 7, 10, 25, tzinfo=timezone.utc))
    assert view.ref_title(ref) == "Untitled meeting · Teams · 07 Dec"
    assert view.ref_title(ref, timezone(timedelta(hours=14))) == "Untitled meeting · Teams · 08 Dec"


@pytest.mark.skipif(not available_timezones(), reason="no time zone database on this machine")
def test_the_share_page_and_digest_date_an_untitled_meeting_in_the_readers_zone(tmp_path):
    world = World(tmp_path)                                 # started 7 Dec 10:25 UTC: 8 Dec at UTC+14
    browser = world.client(ADMIN)
    browser.cookies.set(TZ_COOKIE, "Pacific/Kiritimati")
    assert "Untitled meeting · Teams · 08 Dec" in unescape(browser.get("/meetings/6/share").text)
    world.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=6, owner_id=1,
                           started_at=datetime(2026, 12, 7, 10, 25, tzinfo=timezone.utc)),
        transcript_source="whisper", analysis=Analysis.model_validate({**SAMPLE, "ai_title": ""}),
        analyzed_at=datetime.now(timezone.utc)))
    assert "Untitled meeting · Teams · 08 Dec" in unescape(browser.get("/digest").text)


def test_home_names_a_promises_meeting_the_way_the_list_does(tmp_path):
    world = World(tmp_path)
    browser = world.client(ADMIN)
    analysed(world, "Acme CAQH backlog discovery")
    promises = unescape(browser.get("/home").text).split('id="promises"', 1)[1].split("</section>", 1)[0]
    assert "Send proposal" in promises and "Acme CAQH backlog discovery" in promises


def test_the_digest_and_home_use_the_ai_title(tmp_path):
    world = World(tmp_path)
    browser = world.client(ADMIN)
    analysed(world, "Acme CAQH backlog discovery")
    digest = unescape(browser.get("/digest").text)
    assert "Acme CAQH backlog discovery" in digest and ">2908<" not in digest
    home = unescape(browser.get("/home").text)
    assert "Acme CAQH backlog discovery" in home
    assert 'href="/meetings/6"><strong>Meeting</strong>' not in home and '"/meetings/6">Meeting</a>' not in home
