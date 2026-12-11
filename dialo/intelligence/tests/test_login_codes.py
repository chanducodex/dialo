"""One-time sign-in codes: generation, hashing, expiry, the try limit, single use, and the account rules."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel import login_codes
from dialo_intel.accounts import SignInError
from dialo_intel.login_codes import CODE_TTL, MAX_TRIES, CodeStore, clean_code, new_code
from tests.fakes import World

ADMIN, SAM = "admin@example.test", "sam@example.test"
PASSWORD = "plum-orbit-ladder-7"
T0 = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    return CodeStore(tmp_path / "codes.db")


def wrong(code: str) -> str:
    return f"{(int(code) + 1) % 10 ** 6:06d}"


# ---- generation and typing ---------------------------------------------------------------------------
def test_codes_are_six_digits_and_zero_padded(monkeypatch):
    assert all(len(code) == 6 and code.isdigit() for code in (new_code() for _ in range(50)))
    monkeypatch.setattr(login_codes.secrets, "randbelow", lambda n: 42 if n == 10 ** 6 else 0)
    assert new_code() == "000042"


def test_codes_use_the_whole_range_not_a_narrow_one():
    assert len({new_code() for _ in range(200)}) > 150


@pytest.mark.parametrize("typed, cleaned", [("123456", "123456"), (" 123 456 ", "123456"), ("123-456", "123456"),
                                            ("12345", None), ("1234567", None), ("12345a", None), ("", None),
                                            ("١٢٣٤٥٦", None), ("123456\n", "123456")])
def test_typed_codes_are_cleaned_or_refused(typed, cleaned):
    assert clean_code(typed) == cleaned


# ---- storage ------------------------------------------------------------------------------------------
def test_only_a_salted_hash_is_stored(store, tmp_path):
    code = store.issue(1, T0)
    with sqlite3.connect(tmp_path / "codes.db") as db:
        row = db.execute("SELECT * FROM sign_in_codes").fetchone()
    assert row[1].startswith("$argon2id$") and not any(code == str(part) for part in row)
    assert code not in row[1] and len(row) == 6 and row[5] == ""          # the last: the asking browser, if any


def test_the_same_code_for_two_people_gets_different_hashes(store, tmp_path, monkeypatch):
    monkeypatch.setattr(login_codes, "new_code", lambda: "123456")
    store.issue(1, T0)
    store.issue(2, T0)
    with sqlite3.connect(tmp_path / "codes.db") as db:
        hashes = [row[0] for row in db.execute("SELECT code_hash FROM sign_in_codes")]
    assert len(set(hashes)) == 2


def test_a_code_works_once(store):
    code = store.issue(1, T0)
    assert store.redeem(1, code, T0 + timedelta(minutes=1))
    assert not store.redeem(1, code, T0 + timedelta(minutes=1))


def test_a_code_belongs_to_one_person(store, monkeypatch):
    codes = iter(["111111", "222222"])
    monkeypatch.setattr(login_codes, "new_code", lambda: next(codes))
    store.issue(1, T0)
    store.issue(2, T0)
    assert not store.redeem(2, "111111", T0) and not store.redeem(3, "111111", T0)
    assert store.redeem(1, "111111", T0)


def test_a_code_expires_after_ten_minutes(store):
    assert CODE_TTL == timedelta(minutes=10)
    code = store.issue(1, T0)
    assert store.active(1, T0 + timedelta(minutes=9, seconds=59))
    assert not store.redeem(1, code, T0 + CODE_TTL)
    assert not store.active(1, T0 + CODE_TTL)
    late = store.issue(1, T0)
    assert store.redeem(1, late, T0 + CODE_TTL - timedelta(seconds=1))


def test_five_wrong_tries_use_the_code_up_even_if_the_sixth_is_right(store):
    code = store.issue(1, T0)
    assert [store.redeem(1, wrong(code), T0) for _ in range(MAX_TRIES)] == [False] * MAX_TRIES
    assert not store.redeem(1, code, T0)
    assert not store.active(1, T0)


def test_four_wrong_tries_still_leave_the_right_code_working(store):
    code = store.issue(1, T0)
    assert not any(store.redeem(1, wrong(code), T0) for _ in range(MAX_TRIES - 1))
    assert store.redeem(1, code, T0)


def test_one_active_code_per_person(store, tmp_path):
    for _ in range(3):
        store.issue(1, T0)
    store.issue(2, T0)
    with sqlite3.connect(tmp_path / "codes.db") as db:
        assert db.execute("SELECT user_id, COUNT(*) FROM sign_in_codes GROUP BY user_id").fetchall() == [(1, 1), (2, 1)]


def test_a_fresh_code_has_all_its_tries(store, monkeypatch):
    monkeypatch.setattr(login_codes, "new_code", lambda: "111111")
    store.issue(1, T0)
    for _ in range(MAX_TRIES - 1):
        store.redeem(1, "999999", T0)
    store.issue(1, T0)
    assert store.redeem(1, "111111", T0)


def test_old_codes_replaced_stop_working(store, monkeypatch):
    codes = iter(["111111", "222222"])
    monkeypatch.setattr(login_codes, "new_code", lambda: next(codes))
    store.issue(1, T0)
    store.issue(1, T0)
    assert not store.redeem(1, "111111", T0)
    assert store.redeem(1, "222222", T0)


def test_nothing_to_redeem_costs_one_hash_check_too(store, monkeypatch):
    calls = []
    real = login_codes.pw.verify
    monkeypatch.setattr(login_codes.pw, "verify", lambda stored, code: calls.append(stored) or real(stored, code))
    assert not store.redeem(9, "123456", T0)
    assert calls == [None]


def test_a_discarded_code_is_gone(store):
    code = store.issue(1, T0)
    store.discard(1)
    assert not store.redeem(1, code, T0)


# ---- the account rules ---------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, allow_registrations=True)
    w.accounts.first_admin(ADMIN, PASSWORD, w.code())
    return w


def test_only_existing_active_people_get_a_code(world):
    world.add_person(SAM)
    assert world.accounts.issue_sign_in_code("nobody@example.test") is None
    assert world.accounts.issue_sign_in_code("not an email") is None
    assert world.accounts.users.by_email("nobody@example.test") is None            # never auto-created
    user, code = world.accounts.issue_sign_in_code(" SAM@Example.test ")
    assert user.email == SAM and len(code) == 6
    world.accounts.set_active(world.accounts.users.by_email(ADMIN), user.id, False)
    assert world.accounts.issue_sign_in_code(SAM) is None


def test_no_code_before_the_first_admin_exists(tmp_path):
    empty = World(tmp_path)
    assert empty.accounts.issue_sign_in_code("anyone@example.test") is None


def test_a_right_code_starts_a_session_and_is_audited_without_the_code(world):
    world.add_person(SAM)
    user, code = world.accounts.issue_sign_in_code(SAM)
    signed_in, token = world.accounts.sign_in_with_code("Sam@example.test", f"{code[:3]} {code[3:]}")
    assert signed_in.id == user.id and world.accounts.user_for_session(token).id == user.id
    audit = str(world.accounts.users.audit())
    assert "signed in with an emailed code" in audit and "sign-in code sent" in audit and code not in audit
    with pytest.raises(SignInError):
        world.accounts.sign_in_with_code(SAM, code)                                   # single use


def test_every_refusal_says_the_same_thing(world):
    world.add_person(SAM)
    _user, code = world.accounts.issue_sign_in_code(SAM)
    off = world.add_person("off@example.test")
    _off_user, off_code = world.accounts.issue_sign_in_code(off.email)
    world.accounts.set_active(world.accounts.users.by_email(ADMIN), off.id, False)
    messages = set()
    for email, typed in [(SAM, wrong(code)), ("nobody@example.test", "123456"), (SAM, "12345"), (SAM, ""),
                         (off.email, off_code), ("garbage", "123456")]:
        with pytest.raises(SignInError) as caught:
            world.accounts.sign_in_with_code(email, typed)
        messages.add(str(caught.value))
    assert len(messages) == 1 and "incorrect or has expired" in messages.pop()


def test_a_wrong_code_never_creates_an_account(world):
    before = len(world.accounts.users.all())
    for _ in range(3):
        with pytest.raises(SignInError):
            world.accounts.sign_in_with_code("stranger@example.test", "123456")
    assert len(world.accounts.users.all()) == before


def test_signing_in_by_code_removes_a_password_nobody_proved(world):
    sam = world.add_person(SAM)
    world.accounts.users.set_password_hash(sam.id, "x" * 20, verified=False)      # chosen at an old open sign-up
    _user, code = world.accounts.issue_sign_in_code(SAM)
    world.accounts.sign_in_with_code(SAM, code)
    assert not world.accounts.users.has_password(sam.id)
    assert any(a["action"] == "password removed" for a in world.accounts.users.audit())
