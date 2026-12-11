"""The Meetings list screen: remembers Mine/Team, folds repeat failed joins, one search box, one H1, and
untitled meetings that never show an engine id."""
import re
from datetime import datetime, timezone
from html import unescape

from dialo_intel import meeting_view as view
from dialo_intel.web_meetings import scope_cookie
from tests.fakes import ROW, World

ADMIN, SAM, ANA = "admin@example.test", "sam@example.test", "ana@example.test"
RAW_ID = "pqs-afxa-ycq"


def failed(row_id, day, hour=12, native=RAW_ID, platform="google_meet", reason="join_failure", **extra):
    return {**ROW, "id": row_id, "platform": platform, "native_meeting_id": native, "status": "failed",
            "start_time": f"2026-12-{day:02d}T{hour:02d}:00:00", "end_time": f"2026-12-{day:02d}T{hour:02d}:01:00",
            "data": {"completion_reason": reason}, **extra}


def done(row_id, day, title=None, native="2908", platform="teams"):
    return {**ROW, "id": row_id, "platform": platform, "native_meeting_id": native, "status": "completed",
            "start_time": f"2026-12-{day:02d}T12:00:00", "end_time": f"2026-12-{day:02d}T12:30:00",
            "data": {"title": title} if title else {}}


def team_world(tmp_path):
    world = World(tmp_path)
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    sam.rows = [dict(ROW, id=40, user_id=sam.account, native_meeting_id="777", data={"title": "Sam's renewal call"})]
    world.service.store.remember_meetings(sam.rows)       # the Team list reads colleagues' meetings from Dialo's table
    return world


def team_is_on(html: str) -> bool:
    return bool(re.search(r'class="on"[^>]*>Team<', html))


def mine_is_on(html: str) -> bool:
    return bool(re.search(r'class="on"[^>]*>Mine<', html))


# ---- 1. Mine / Team is remembered --------------------------------------------------------------------
def test_the_scope_you_chose_is_still_there_next_visit(tmp_path):
    world = team_world(tmp_path)
    admin = world.client(ADMIN)
    assert mine_is_on(admin.get("/").text)                            # first visit: Mine
    assert team_is_on(admin.get("/?scope=team").text)
    page = admin.get("/").text                                          # no scope in the URL: last choice
    assert team_is_on(page) and "Sam&#39;s renewal call" in page
    assert mine_is_on(admin.get("/?scope=mine").text)                   # choosing Mine again is remembered too
    page = admin.get("/").text
    assert mine_is_on(page) and "Sam&#39;s renewal call" not in page


def test_an_explicit_scope_in_the_url_beats_the_remembered_one(tmp_path):
    world = team_world(tmp_path)
    admin = world.client(ADMIN)
    admin.get("/?scope=team")
    assert mine_is_on(admin.get("/?scope=mine").text)


def test_the_remembered_scope_belongs_to_the_person_not_the_browser(tmp_path):
    world = team_world(tmp_path)
    admin = world.client(ADMIN)
    admin.get("/?scope=team")
    admin_user = world.accounts.users.by_email(ADMIN)
    sam_user = world.accounts.users.by_email(SAM)
    assert scope_cookie(world.settings, admin_user) != scope_cookie(world.settings, sam_user)
    sam = world.client(SAM)
    sam.cookies.set(scope_cookie(world.settings, admin_user), "team")  # someone else's choice, in this browser
    assert "Sam&#39;s renewal call" in sam.get("/").text and ">Team<" not in sam.get("/").text


def test_a_remembered_team_never_widens_a_members_list(tmp_path):
    world = team_world(tmp_path)
    world.client(ANA)
    ana = world.client(ANA)
    ana.cookies.set(scope_cookie(world.settings, world.accounts.users.by_email(ANA)), "team")
    page = ana.get("/").text
    assert ">Team<" not in page and "Sam&#39;s renewal call" not in page
    assert scope_cookie(world.settings, world.accounts.users.by_email(ANA)) not in ana.get("/?scope=team").headers.get(
        "set-cookie", "")                                                # nothing to remember for a member


def test_a_junk_scope_value_is_ignored(tmp_path):
    world = team_world(tmp_path)
    admin = world.client(ADMIN)
    admin.get("/?scope=team")
    assert team_is_on(admin.get("/?scope=whatever").text)                # not mine/team: the remembered one stands


def test_the_filters_keep_the_scope(tmp_path):
    world = team_world(tmp_path)
    page = world.client(ADMIN).get("/?scope=team").text
    assert '<input type="hidden" name="scope" value="team">' in page
    assert '<input type="hidden" name="scope" value="mine">' in world.client(ADMIN).get("/?scope=mine").text


# ---- 2. repeat failed joins fold into one row --------------------------------------------------------
def test_consecutive_failed_runs_of_one_link_fold_into_one_row(tmp_path):
    rows = [done(1, 8, title="Northwind demo"), *[failed(10 + n, 7 - n) for n in range(5)]]
    world = World(tmp_path, rows=rows)
    page = unescape(world.client(ADMIN).get("/").text)
    assert page.count("Couldn't join · 5 tries") == 1                    # one row for the five
    for n in range(5):
        assert f'href="/meetings/{10 + n}"' in page                       # a link to each try
    assert "Northwind demo" in page
    assert RAW_ID not in page


def test_a_single_failure_stays_an_ordinary_row(tmp_path):
    world = World(tmp_path, rows=[failed(10, 7)])
    page = unescape(world.client(ADMIN).get("/").text)
    assert "tries" not in page and 'href="/meetings/10"' in page


def test_a_good_recording_in_between_breaks_the_streak(tmp_path):
    rows = [failed(10, 9), done(2, 8, title="Real call"), failed(11, 7)]
    page = unescape(World(tmp_path, rows=rows).client(ADMIN).get("/").text)
    assert "tries" not in page


def test_failed_runs_of_different_links_are_not_folded_together(tmp_path):
    rows = [failed(10, 9), failed(11, 8, native="aaa-bbbb-ccc"), failed(12, 7), failed(13, 6, native="aaa-bbbb-ccc")]
    page = unescape(World(tmp_path, rows=rows).client(ADMIN).get("/").text)
    assert "tries" not in page


def test_runs_already_folded_by_time_still_count_as_tries():
    one = {"row": failed(10, 9, hour=12), "status": "not_recorded", "link": True, "runs": 2, "other_runs": (9,),
           "ref": None}
    two = {"row": failed(11, 5), "status": "not_recorded", "link": True, "runs": 1, "other_runs": (), "ref": None}
    folded = view.fold_failed([one, two])
    assert len(folded) == 1 and folded[0]["tries"] == 3
    assert [e["row"]["id"] for e in folded[0]["attempts"]] == [10, 11]


def test_fold_failed_leaves_other_rows_alone():
    ok = {"row": done(1, 8), "status": "completed", "link": True}
    other = {"row": failed(2, 7), "status": "not_recorded", "link": True}
    assert view.fold_failed([ok, other]) == [ok, other]
    assert view.fold_failed([]) == []


def test_the_count_beside_the_heading_counts_meetings_not_rows(tmp_path):
    rows = [done(1, 8, title="Northwind demo"), *[failed(10 + n, 7 - n) for n in range(5)]]
    page = unescape(World(tmp_path, rows=rows).client(ADMIN).get("/").text)
    assert re.search(r'class="count[^"]*"[^>]*>6<', page)


# ---- 3. one search box -------------------------------------------------------------------------------
def test_there_is_one_search_box_and_one_search_button(tmp_path):
    world = World(tmp_path, rows=[done(1, 8, title="Northwind demo"), done(2, 7, title="Contoso kickoff")])
    page = world.client(ADMIN).get("/?q=northwind").text
    form = re.search(r'<form[^>]*role="search".*?</form>', page, re.S).group(0)
    assert form.count('type="search"') == 1
    assert len(re.findall(r'type="submit"', form)) == 1 and "formaction" not in form
    assert "Search transcripts" not in form and "what was said" not in form.split("placeholder=")[1].split('"')[1]
    assert "Northwind demo" in page and "Contoso kickoff" not in page      # the name filter still works


def test_the_transcript_search_is_one_click_from_the_same_query(tmp_path):
    world = World(tmp_path, rows=[done(1, 8, title="Northwind demo")])
    page = world.client(ADMIN).get("/?q=northwind").text
    assert 'href="/search?q=northwind"' in page
    assert 'href="/search"' in world.client(ADMIN).get("/").text


def test_the_transcript_link_keeps_the_team_scope(tmp_path):
    world = team_world(tmp_path)
    assert 'href="/search?q=sam&amp;scope=team"' in world.client(ADMIN).get("/?scope=team&q=sam").text


def test_the_search_still_matches_ids_and_platforms(tmp_path):
    world = World(tmp_path, rows=[done(1, 8, title="Northwind demo", native="2908"),
                                  done(2, 7, title="Contoso kickoff", native="5551", platform="zoom")])
    client = world.client(ADMIN)
    assert "Contoso kickoff" in client.get("/?q=5551").text and "Northwind demo" not in client.get("/?q=5551").text
    assert "Contoso kickoff" in client.get("/?platform=zoom").text


# ---- 4. exactly one H1 -------------------------------------------------------------------------------
def test_the_page_has_exactly_one_h1_and_it_says_meetings(tmp_path):
    browser = World(tmp_path, rows=[done(1, 8, title="Northwind demo")]).client(ADMIN)
    for url in ("/", "/?scope=team", "/?q=nothing-matches"):
        headings = re.findall(r"<h1(?:\s[^>]*)?>(.*?)</h1>", browser.get(url).text, re.S)
        assert len(headings) == 1 and re.sub(r"<[^>]+>", " ", headings[0]).split()[0] == "Meetings"


# ---- 5. untitled meetings ----------------------------------------------------------------------------
def test_an_untitled_meeting_is_named_by_platform_and_date():
    when = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    assert view.untitled_label("google_meet", when, tz=timezone.utc) == "Untitled meeting · Google Meet · 07 Dec"
    assert view.untitled_label("", when, tz=timezone.utc) == "Untitled meeting · 07 Dec"
    assert view.untitled_label("zoom", None) == "Untitled meeting · Zoom"
    assert view.untitled_label("", None) == "Untitled meeting"


def test_untitled_meetings_never_show_the_engine_id(tmp_path):
    rows = [done(1, 7, native=RAW_ID, platform="google_meet"), done(2, 6, title="Named call", native="named-xyz")]
    page = unescape(World(tmp_path, rows=rows).client(ADMIN).get("/").text)
    assert "Untitled meeting · Google Meet · 07 Dec" in page
    assert RAW_ID not in page
    assert "Named call" in page


def test_an_untitled_failed_meeting_is_named_the_same_way(tmp_path):
    page = unescape(World(tmp_path, rows=[failed(10, 7), failed(11, 3)]).client(ADMIN).get("/").text)
    assert "Untitled meeting · Google Meet" in page and RAW_ID not in page
