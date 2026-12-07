"""In-memory stand-ins for the engine (one per account) and the engine's admin API."""
from __future__ import annotations

from fastapi.testclient import TestClient

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.engine_client import EngineError
from dialo_intel.models import Line
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner
from dialo_intel.service import DialoService
from dialo_intel.store import Store
from dialo_intel.users import UserStore
from dialo_intel.web import create_app
from tests.test_analyze import SAMPLE, FakeLlm

OPERATOR = 1
ROW = {"id": 6, "user_id": OPERATOR, "platform": "teams", "native_meeting_id": "2908", "status": "completed",
       "start_time": "2026-12-07T10:25:50", "end_time": "2026-12-07T10:38:10", "data": {}}
ORIGIN = {"origin": "http://127.0.0.1:3220"}


class FakeEngine:
    """One engine account's view: only its own meetings."""

    def __init__(self, rows=None, account=OPERATOR):
        self.sent, self.rows, self.stopped = [], list(rows if rows is not None else [ROW]), None
        self.account, self.key_works, self.down, self.closed = account, True, False, False
        self.deleted, self.arming = [], []
        self.hook = {"webhook_url": None, "webhook_secret_set": False}
        self.calendar_config = {"ics_url_set": False, "ics_url_masked": None, "auto_join": True, "bot_name": "Vexa"}
        self.calendar_calls, self.sync_result = [], {"last_sync": "2026-12-07T10:00:00+00:00", "last_error": None}

    def _check(self):
        if self.down:
            raise EngineError("Cannot reach the Dialo meeting engine. Is the stack up?")
        if not self.key_works:
            raise EngineError("The Dialo meeting engine answered 401 for /auth/me.", 401)

    def me(self):
        self._check()
        return {"user_id": self.account, "email": f"account{self.account}@example.test", "scopes": ["bot", "tx"]}

    def close(self):
        self.closed = True

    def meetings(self, limit=50):
        self._check()
        return self.rows

    def planned_meetings(self, limit=100):
        self._check()
        return [r for r in self.rows if r.get("status") == "scheduled"]

    def set_auto_join(self, meeting_id, on):
        self._check()
        self.arming.append((meeting_id, on))
        self.rows = [{**r, "data": {**(r.get("data") or {}), "auto_join": on, "auto_join_user_set": True}}
                     if r["id"] == meeting_id else r for r in self.rows]
        return {"id": meeting_id}

    def meeting(self, meeting_id):
        self._check()
        for row in self.rows:
            if row["id"] == meeting_id:
                return row
        raise EngineError("The Dialo meeting engine answered 404 for /meetings.", 404)

    def segments(self, meeting_id):
        return [{"speaker": "Sam", "text": "Our CAQH backlog is hurting us", "start": 1, "completed": True}]

    def send_bot(self, url, name):
        self.sent.append((url, name))
        return {"status": "requested"}

    def stop_bot(self, platform, native_id):
        self.stopped = (platform, native_id)

    def recording_for(self, meeting_id):
        return {"id": 11, "media_id": 22, "format": "webm"} if meeting_id == 6 else None

    def media(self, recording_id, media_id, byte_range=None):
        return 200, {"content-type": "audio/webm", "content-length": "4"}, iter([b"OGG!"])

    def calendar(self):
        self._check()
        return dict(self.calendar_config)

    def set_calendar(self, *, ics_url=None, auto_join=None, bot_name=None):
        self.calendar_calls.append({"ics_url": ics_url, "auto_join": auto_join, "bot_name": bot_name})
        if ics_url == "https://outlook.office365.com/broken.ics":
            raise EngineError("The Dialo meeting engine refused that (422).")
        changes = {"auto_join": auto_join, "bot_name": bot_name}
        self.calendar_config = {**self.calendar_config, **{k: v for k, v in changes.items() if v is not None}}
        if ics_url is not None:
            self.calendar_config = {**self.calendar_config, "ics_url_set": bool(ics_url),
                                    "ics_url_masked": "outlook.office365.com/…f00d" if ics_url else None}
        return dict(self.calendar_config)

    def calendar_sync(self):
        return dict(self.sync_result)

    def running_bots(self):
        self._check()
        return [{"meeting_id": r["id"], "platform": r["platform"], "native_meeting_id": r["native_meeting_id"]}
                for r in self.rows if r.get("status") == "active"]

    def rename(self, meeting_id, title):
        self._check()
        self.rows = [{**r, "data": {**(r.get("data") or {}), "title": title}} if r["id"] == meeting_id
                     else r for r in self.rows]
        return {"title": title}

    def delete_meeting(self, meeting_id):
        self._check()
        if any(r["id"] == meeting_id and r.get("status") == "active" for r in self.rows):
            raise EngineError("The Dialo meeting engine refused that (409).", 409)
        self.deleted.append(meeting_id)
        self.rows = [r for r in self.rows if r["id"] != meeting_id]
        return {}

    def webhook(self):
        self._check()
        return dict(self.hook)

    def set_webhook(self, url, secret=None):
        self._check()
        self.hook = {**self.hook, "webhook_url": url or None, "webhook_secret_set": bool(secret) or self.hook["webhook_secret_set"]}
        return dict(self.hook)

    def webhook_deliveries(self, limit=20):
        self._check()
        return []

    def calendar_status(self):
        return dict(self.sync_result)


class FakeAdmin:
    """The engine's admin API: accounts by email, keys per account."""

    def __init__(self):
        self.accounts = {OPERATOR: {"id": OPERATOR, "email": "operator@example.test", "max_concurrent_bots": 3}}
        self.keys_, self.names, self.revoked, self.fail, self.limits_set = {}, {}, [], False, []

    def _check(self):
        if self.fail:
            raise EngineAdminError("Cannot reach Dialo's account service. Is the stack up?")

    def create_user(self, email, name=None):
        self._check()
        found = next((a for a in self.accounts.values() if a["email"] == email), None)
        if found:
            return found
        new_id = max(self.accounts) + 1
        self.accounts[new_id] = {"id": new_id, "email": email, "max_concurrent_bots": 3}
        return self.accounts[new_id]

    def user(self, user_id):
        self._check()
        return self.accounts.get(user_id)

    def set_bot_limit(self, user_id, limit):
        self._check()
        self.limits_set.append((user_id, limit))
        self.accounts[user_id] = {**self.accounts[user_id], "max_concurrent_bots": limit}
        return self.accounts[user_id]

    def issue_key(self, user_id, name="dialo", expires_in_s=None):
        self._check()
        key_id = len(self.keys_) + 100
        self.keys_[key_id], self.names[key_id] = user_id, name
        return {"id": key_id, "token": f"key-{user_id}-{key_id}"}

    def revoke_key(self, key_id):
        self._check()
        self.revoked.append(key_id)

    def keys(self, user_id):
        self._check()
        return [{"id": k, "name": self.names.get(k, "dialo-web"), "user_id": u, "created_at": "2026-12-07T10:00:00"}
                for k, u in self.keys_.items() if u == user_id and k not in self.revoked]


class FakeCaptions:
    def __init__(self):
        self.calls = 0

    def lines(self, meeting_id):
        self.calls += 1
        return [Line(speaker="Sam", text="hi", start_ms=0)]


class World:
    """A whole Dialo: service, accounts and web app over fakes, with one engine per account."""

    def __init__(self, tmp_path, rows=None, hubspot_token="", operator=OPERATOR, **settings):
        self.engines = {OPERATOR: FakeEngine(rows)}
        self.admin, self.captions = FakeAdmin(), FakeCaptions()
        settings = {"allow_registrations": True, **settings}       # most tests sign several people up
        self.settings = Settings(data_dir=tmp_path, auto_analyze=False, port=3220, hubspot_token=hubspot_token,
                                 **settings)
        self.service = DialoService(self.captions, FakeLlm(SAMPLE), Store(tmp_path / "d.db"), "fake",
                                    hubspot_token=hubspot_token)
        lookup = operator if callable(operator) else (lambda: operator)
        self.accounts = Accounts(UserStore(tmp_path / "d.db"), self.admin, self.settings,
                                 engine_factory=self.engine_for_key, operator_account=lookup)
        self.planner = RecordingPlanner(self.accounts, PlanStore(tmp_path / "d.db"), self.settings)
        self.app = create_app(self.service, self.accounts, self.settings, self.planner)

    @property
    def operator_engine(self) -> FakeEngine:
        return self.engines[OPERATOR]

    def engine_of(self, email: str) -> FakeEngine:
        return self.accounts.engine_for(self.accounts.users.by_email(email))

    def engine_for_key(self, key: str) -> FakeEngine:
        account = int(key.split("-")[1])
        return self.engines.setdefault(account, FakeEngine(rows=[], account=account))

    def code(self) -> str:
        return self.accounts.setup_code() if self.accounts.needs_setup() else ""

    def sign_in(self, email: str):
        """Sign in as `email` (with the setup code when it is the very first sign-in)."""
        return self.accounts.sign_in(email, self.code())

    def client(self, email: str | None = None) -> TestClient:
        """A browser, signed in as `email` when given."""
        browser = TestClient(self.app, base_url="http://127.0.0.1:3220")
        if email:
            response = browser.post("/login", data={"email": email, "setup_code": self.code()}, headers=ORIGIN,
                                    follow_redirects=False)
            assert response.status_code == 303, response.text
        return browser
