from datetime import timedelta

import pytest

from dialo_intel.accounts import AccountError, PermissionDenied, SignInError, normalise_email
from dialo_intel.users import UserStore, can
from tests.fakes import OPERATOR, World

ADMIN, SAM = "admin@example.test", "sam@example.test"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_emails_are_checked_and_folded():
    assert normalise_email("  Sam.Lee@Example.TEST ") == "sam.lee@example.test"
    for bad in ("", "sam", "sam@", "@example.test", "sam@example", "a b@example.test", "x" * 250 + "@ex.test"):
        assert normalise_email(bad) is None


def test_role_permissions():
    assert can("member", "meetings.own") and not can("member", "team.read")
    assert can("manager", "team.read") and not can("manager", "users.manage")
    assert can("admin", "users.manage") and can("admin", "hubspot.setup") and not can("ghost", "meetings.own")


def test_first_sign_in_becomes_admin_and_keeps_the_earlier_meetings(world):
    user, token = world.sign_in(ADMIN)
    assert user.role == "admin" and user.engine_user_id == OPERATOR and user.engine_key.startswith("key-1-")
    assert world.accounts.user_for_session(token).email == ADMIN
    assert world.accounts.engine_for(user) is world.operator_engine
    assert world.accounts.users.audit()[-1]["action"] == "became the first admin"


def test_later_sign_ins_are_members_with_their_own_engine_account(world):
    world.sign_in(ADMIN)
    sam, _ = world.sign_in("Sam@Example.test")
    assert sam.role == "member" and sam.email == SAM and sam.engine_user_id != OPERATOR
    again, _ = world.sign_in(SAM)
    assert again.id == sam.id and again.engine_key == sam.engine_key        # one key, reused
    assert len(world.accounts.active_engines()) == 2


def test_without_an_operator_account_the_first_admin_gets_a_fresh_one(tmp_path):
    world = World(tmp_path, operator=None)
    user, _ = world.sign_in(ADMIN)
    assert user.role == "admin" and user.engine_user_id != OPERATOR


def test_registration_rules(tmp_path):
    closed = World(tmp_path / "a", allow_registrations=False)
    assert closed.sign_in(ADMIN)[0].role == "admin"                  # the first admin always can
    with pytest.raises(SignInError, match="invite-only"):
        closed.sign_in(SAM)
    domains = World(tmp_path / "b", allowed_email_domains=("atlas.test",))
    with pytest.raises(SignInError, match="@atlas.test"):
        domains.sign_in(ADMIN)
    assert domains.sign_in("boss@atlas.test")[0].role == "admin"
    with pytest.raises(SignInError, match="valid"):
        domains.sign_in("not-an-email")
    from dialo_intel.config import Settings
    assert Settings().allow_registrations is False                    # invite-only by default


def test_the_first_sign_in_needs_the_setup_code(world):
    code = world.accounts.setup_code()
    assert world.accounts.setup_code_path.read_text(encoding="utf-8").strip() == code
    with pytest.raises(SignInError, match="setup code"):
        world.accounts.sign_in(ADMIN)
    with pytest.raises(SignInError, match="setup code"):
        world.accounts.sign_in(ADMIN, "0000-0000-0000")
    admin, _ = world.accounts.sign_in(ADMIN, code.lower().replace("-", " "))
    assert admin.role == "admin" and not world.accounts.setup_code_path.exists()
    assert world.accounts.sign_in(SAM)[0].role == "member"            # no code after the first


def test_the_first_admin_waits_for_the_engine_instead_of_losing_the_old_meetings(tmp_path):
    def engine_down():
        raise RuntimeError("connection refused")

    world = World(tmp_path, operator=engine_down)
    with pytest.raises(SignInError, match="reach the meeting engine"):
        world.sign_in(ADMIN)
    assert world.accounts.needs_setup()


def test_a_key_the_engine_refuses_is_replaced_at_sign_in(world):
    admin, _ = world.sign_in(ADMIN)
    world.operator_engine.key_works = False                           # e.g. the engine was reset
    again, _ = world.sign_in(ADMIN)
    assert again.engine_key != admin.engine_key and admin.engine_key_id in world.admin.revoked
    world.operator_engine.key_works = True
    world.operator_engine.down = True                                 # engine down: keep the key
    assert world.sign_in(ADMIN)[0].engine_key == again.engine_key


def test_invited_people_can_sign_in_when_sign_ups_are_closed(tmp_path):
    world = World(tmp_path, allow_registrations=False)
    admin = world.accounts.users.add(ADMIN, None, "admin", OPERATOR)
    world.accounts.invite(admin, SAM, "manager")
    sam, _ = world.sign_in(SAM)
    assert sam.role == "manager" and sam.engine_key


def test_an_engine_account_cannot_belong_to_two_people(world):
    world.sign_in(ADMIN)
    with pytest.raises(SignInError, match="another Dialo user"):
        world.sign_in("operator@example.test")          # the operator account's own email


def test_sessions_expire_and_end_on_sign_out(world):
    user, token = world.sign_in(ADMIN)
    world.accounts.sign_out(token)
    assert world.accounts.user_for_session(token) is None
    short = world.accounts.users.create_session(user.id, timedelta(seconds=-1))
    assert world.accounts.user_for_session(short) is None
    assert world.accounts.user_for_session("") is None and world.accounts.user_for_session("x" * 300) is None


def test_turning_someone_off_signs_them_out_and_revokes_their_key(world):
    admin, _ = world.sign_in(ADMIN)
    sam, sam_token = world.sign_in(SAM)
    sams_engine = world.engine_of(SAM)
    sams_engine.calendar_config = {**sams_engine.calendar_config, "ics_url_set": True}
    sams_engine.add_calendar("Personal", "https://calendar.google.com/calendar/ical/x/private-y/basic.ics")
    off = world.accounts.set_active(admin, sam.id, False)
    assert not off.active and off.engine_key == "" and sam.engine_key_id in world.admin.revoked
    assert sams_engine.calendars() == []                              # every calendar stops sending bots
    assert (sam.engine_user_id, 0) in world.admin.limits_set
    assert world.accounts.user_for_session(sam_token) is None
    with pytest.raises(SignInError, match="turned off"):
        world.sign_in(SAM)
    world.accounts.set_active(admin, sam.id, True)
    back, _ = world.sign_in(SAM)
    assert back.active and back.engine_key and back.engine_key != sam.engine_key    # a fresh key
    assert world.accounts.set_active(admin, sam.id, True).active                     # no change is fine


def test_admins_cannot_lock_themselves_out(world):
    admin, _ = world.sign_in(ADMIN)
    with pytest.raises(AccountError, match="your own"):
        world.accounts.set_active(admin, admin.id, False)
    with pytest.raises(AccountError, match="at least one admin"):
        world.accounts.set_role(admin, admin.id, "member")
    sam, _ = world.sign_in(SAM)
    world.accounts.set_role(admin, sam.id, "admin")
    assert world.accounts.set_role(admin, admin.id, "manager").role == "manager"   # another admin exists


def test_only_admins_manage_people(world):
    world.sign_in(ADMIN)
    sam, _ = world.sign_in(SAM)
    for attempt in (lambda: world.accounts.invite(sam, "x@example.test", "member"),
                    lambda: world.accounts.set_role(sam, sam.id, "admin"),
                    lambda: world.accounts.directory(sam), lambda: world.accounts.audit(sam)):
        with pytest.raises(PermissionDenied):
            attempt()


def test_invites_roles_and_bot_limits(world):
    admin, _ = world.sign_in(ADMIN)
    with pytest.raises(AccountError):
        world.accounts.invite(admin, "bad", "member")
    with pytest.raises(AccountError):
        world.accounts.invite(admin, SAM, "owner")
    sam = world.accounts.invite(admin, SAM, "member")
    with pytest.raises(AccountError, match="already"):
        world.accounts.invite(admin, SAM, "member")
    with pytest.raises(AccountError, match="Unknown role"):
        world.accounts.set_role(admin, sam.id, "owner")
    with pytest.raises(AccountError, match="No such user"):
        world.accounts.set_role(admin, 999, "member")
    world.accounts.set_bot_limit(admin, sam.id, 5)
    with pytest.raises(AccountError, match="0 to 20"):
        world.accounts.set_bot_limit(admin, sam.id, 21)
    people = {p["user"].email: p["bot_limit"] for p in world.accounts.directory(admin)}
    assert people == {ADMIN: 3, SAM: 5}
    assert [a["action"] for a in world.accounts.audit(admin)][:2] == ["changed bot limit", "added user"]


def test_the_directory_survives_an_unreachable_engine(world):
    admin, _ = world.sign_in(ADMIN)
    world.admin.fail = True
    assert [p["bot_limit"] for p in world.accounts.directory(admin)] == [None]


def test_a_person_without_a_key_has_no_meeting_access(world):
    admin, _ = world.sign_in(ADMIN)
    keyless = world.accounts.users.update(admin.id, engine_key="")
    with pytest.raises(PermissionDenied):
        world.accounts.engine_for(keyless)
    assert world.accounts.engine_for_account(OPERATOR) is None


def test_user_store_refuses_unknown_columns(tmp_path):
    store = UserStore(tmp_path / "u.db")
    user = store.add(ADMIN, "Admin", "admin", 1)
    with pytest.raises(ValueError):
        store.update(user.id, email="other@example.test")
    with pytest.raises(KeyError):
        store.update(999, role="member")
    assert store.add(SAM, None, "member", 2, only_if_first=True) is None     # the table isn't empty
    assert user.display_name == "Admin" and user.role_label == "Admin"


def test_turning_off_still_happens_when_the_engine_is_down(world):
    admin, _ = world.sign_in(ADMIN)
    sam, sam_token = world.sign_in(SAM)
    world.admin.fail = True
    off = world.accounts.set_active(admin, sam.id, False)
    assert not off.active and world.accounts.user_for_session(sam_token) is None
    assert "FAILED" in world.accounts.users.audit()[0]["detail"]


def test_two_admins_demoting_each_other_keep_one_admin(world):
    admin, _ = world.sign_in(ADMIN)
    sam, _ = world.sign_in(SAM)
    world.accounts.set_role(admin, sam.id, "admin")
    store = world.accounts.users
    assert store.set_role_keeping_an_admin(admin.id, "member")
    assert not store.set_role_keeping_an_admin(sam.id, "member")     # the second demotion is refused
    assert not store.deactivate_keeping_an_admin(sam.id)
    assert store.count_admins() == 1


def test_a_second_key_from_a_racing_sign_in_is_not_stored(world):
    admin, _ = world.sign_in(ADMIN)
    assert not world.accounts.users.set_key_if_missing(admin.id, "key-1-999", 999)
