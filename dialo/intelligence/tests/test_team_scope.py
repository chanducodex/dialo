"""Managers and admins can list the whole team's meetings; members can't."""
from tests.fakes import ROW, World

ADMIN, SAM, ANA = "admin@example.test", "sam@example.test", "ana@example.test"


def setup_world(tmp_path):
    world = World(tmp_path)
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    sam.rows = [dict(ROW, id=40, user_id=sam.account, native_meeting_id="777", data={"title": "Sam's renewal call"})]
    world.service.store.remember_meetings(sam.rows)       # as the background pass keeps everyone's meetings for Team
    return world


def test_admins_switch_to_the_team_list_and_see_who_recorded(tmp_path):
    world = setup_world(tmp_path)
    admin = world.client(ADMIN)
    assert "Sam&#39;s renewal call" not in admin.get("/").text
    team = admin.get("/?scope=team").text
    assert "Sam&#39;s renewal call" in team and "Recorded by" in team and ">Team<" in team
    assert admin.get("/meetings/40").status_code == 200          # and can open it


def test_members_get_only_their_own_list(tmp_path):
    world = setup_world(tmp_path)
    world.client(ANA)
    page = world.client(ANA).get("/?scope=team").text
    assert "Sam&#39;s renewal call" not in page and ">Team<" not in page


def test_one_unreachable_account_doesnt_empty_the_team_list(tmp_path):
    world = setup_world(tmp_path)
    world.client(ANA)
    world.engine_of(ANA).down = True
    assert "Sam&#39;s renewal call" in world.client(ADMIN).get("/?scope=team").text
