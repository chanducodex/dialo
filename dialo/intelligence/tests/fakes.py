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
LEGACY_CALENDAR = "6b7a1c0e-3f2d-5a41-9c8e-1d2b3c4d5e6f"     # the engine's id for a feed connected the old way


class FakeEngine:
    """One engine account's view: only its own meetings."""

    def __init__(self, rows=None, account=OPERATOR):
        self.sent, self.rows, self.stopped = [], list(rows if rows is not None else [ROW]), None
        self.account, self.key_works, self.down, self.closed = account, True, False, False
        self.deleted, self.arming, self.arming_fails = [], [], set()
        self.hook = {"webhook_url": None, "webhook_secret_set": False}
        self.calendar_config = {"ics_url_set": False, "ics_url_masked": None, "auto_join": True, "bot_name": "Vexa"}
        self.calendar_calls, self.sync_result = [], {"last_sync": "2026-12-07T10:00:00+00:00", "last_error": None}
        # the plural calendars (None: derived from the singular config, as the engine does for a legacy feed)
        self.calendar_list, self.calendar_updates, self.calendar_sync_results, self.synced = None, [], {}, []

    def live_feed(self):
        return "ws://engine.test/ws", f"key-{self.account}-live"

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

    def meetings(self, limit=50, offset=0):
        self._check()
        return self.rows[offset:offset + limit]

    def planned_meetings(self, limit=100, max_pages=5):
        self._check()
        return [r for r in self.rows if r.get("status") == "scheduled"]

    def set_auto_join(self, meeting_id, on):
        self._check()
        if meeting_id in self.arming_fails:
            raise EngineError("The Dialo meeting engine refused that (503).", 503)
        self.arming.append((meeting_id, on))
        self.rows = [{**r, "data": {**(r.get("data") or {}), "auto_join": on, "auto_join_user_set": True}}
                     if r.get("id") == meeting_id else r for r in self.rows]
        return {"id": meeting_id}

    def meeting(self, meeting_id):
        self._check()
        for row in self.rows:
            if row["id"] == meeting_id:
                return row
        raise EngineError("The Dialo meeting engine answered 404 for /meetings.", 404)

    def segments(self, meeting_id):
        return [{"speaker": "Sam", "text": "Our CAQH backlog is hurting us", "start": 1, "completed": True}]

    def send_bot(self, url, name, language="en", passcode=None):
        self.sent.append((url, name))
        self.join_options = {"language": language, "passcode": passcode}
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
        if self.calendar_list is not None:            # the singular API edits the first active calendar
            first = next((c for c in self.calendar_list if not c.get("deleted")), None)
            if first is not None:
                first.update({k: v for k, v in changes.items() if v is not None})
                if ics_url == "":
                    first.update({"deleted": True, "enabled": False, "ics_url_set": False})
        return dict(self.calendar_config)

    def calendar_sync(self):
        return dict(self.sync_result)

    def running_bots(self, timeout=None):
        """/bots/status rows: the engine's meeting row (`id`, `user_id`, ...); there is no `meeting_id` field."""
        self._check()
        return [{"id": r["id"], "user_id": r.get("user_id"), "status": r.get("status"),
                 "platform": r["platform"], "native_meeting_id": r["native_meeting_id"]}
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

    def save_webhook(self, url, *, secret=None, events=None):
        self._check()
        changes = {"webhook_url": url or None, **({"webhook_secret": secret, "webhook_secret_set": True} if secret else {}),
                   **({"webhook_events": dict(events)} if events is not None else {})}
        self.hook = {**self.hook, **changes}
        return {k: v for k, v in self.hook.items() if k != "webhook_secret"}

    def transcription(self):
        self._check()
        return {"url": None, "token_set": False}

    def webhook_deliveries(self, limit=20):
        self._check()
        return []

    def calendar_status(self):
        return dict(self.sync_result)

    # ---- plural calendars (/user/calendars); the singular view is the first active one ----------------
    def _connections(self):
        if self.calendar_list is None:
            cfg = self.calendar_config
            return ([{"id": LEGACY_CALENDAR, "name": "Calendar", "ics_url_set": True,
                      "ics_url_masked": cfg.get("ics_url_masked") or "outlook.office365.com/…f00d",
                      "auto_join": bool(cfg.get("auto_join", True)), "bot_name": cfg.get("bot_name") or "Vexa",
                      "enabled": True}] if cfg.get("ics_url_set") else [])
        return [dict(c) for c in self.calendar_list if not c.get("deleted")]

    def _keep(self, connections):
        self.calendar_list = [dict(c) for c in connections]
        first = next((c for c in self.calendar_list if not c.get("deleted")), None)
        mirror = {"auto_join": first["auto_join"], "bot_name": first["bot_name"]} if first else {}
        self.calendar_config = {**self.calendar_config, "ics_url_set": first is not None,
                                "ics_url_masked": first["ics_url_masked"] if first else None, **mirror}

    def _target(self, calendar_id):
        live = self._connections()
        if not any(c["id"] == calendar_id for c in live):
            raise EngineError("The Dialo meeting engine refused that (404).", 404)
        return live

    def calendars(self):
        self._check()
        return self._connections()

    def add_calendar(self, name, ics_url, auto_join=True, bot_name=None):
        self._check()
        live = self._connections()
        if "broken" in ics_url:
            raise EngineError("The Dialo meeting engine refused that (422).", 422)
        if len(live) >= 10:
            raise EngineError("The Dialo meeting engine refused that (409).", 409)
        created = {"id": f"00000000-0000-4000-8000-{len(live) + 1:012d}", "name": name, "ics_url_set": True,
                   "ics_url_masked": "outlook.office365.com/…" + ics_url[-4:], "auto_join": bool(auto_join),
                   "bot_name": bot_name or "Vexa", "enabled": True}
        self._keep([*live, created])
        return dict(created)

    def update_calendar(self, calendar_id, **changes):
        self._check()
        live = self._target(calendar_id)
        if "broken" in str(changes.get("ics_url") or ""):
            raise EngineError("The Dialo meeting engine refused that (422).", 422)
        self.calendar_updates.append((calendar_id, dict(changes)))
        masked = {"ics_url_masked": "outlook.office365.com/…" + changes["ics_url"][-4:]} if changes.get("ics_url") else {}
        plain = {k: v for k, v in changes.items() if k != "ics_url" and v is not None}
        self._keep([{**c, **plain, **masked} if c["id"] == calendar_id else c for c in live])
        return next(c for c in self._connections() if c["id"] == calendar_id)

    def remove_calendar(self, calendar_id):
        self._check()
        live = self._target(calendar_id)
        self._keep([c for c in live if c["id"] != calendar_id])
        return {}

    def calendar_sync_one(self, calendar_id):
        self._check()
        self._target(calendar_id)
        self.synced.append(calendar_id)
        return dict(self.calendar_sync_results.get(calendar_id, self.sync_result))

    def calendar_status_one(self, calendar_id):
        self._check()
        return dict(self.calendar_sync_results.get(calendar_id, self.sync_result))

    # ---- meeting extras: transcript search (owner-scoped, like the engine), chat, plans by hand ----
    def search_transcripts(self, query, limit=20, meeting_id=None):
        self._check()
        self.searches = [*getattr(self, "searches", []), (query, meeting_id)]
        own = {r["id"] for r in self.rows}
        hits = [h for h in getattr(self, "hits", []) if h["meeting_db_id"] in own]
        return [h for h in hits if meeting_id is None or h["meeting_db_id"] == meeting_id][:limit]

    def meeting_chat(self, platform, native_id):
        self._check()
        return list(getattr(self, "chat", []))

    def plan_meeting(self, *, title, scheduled_at, meeting_url):
        self._check()
        new_id = max([r["id"] for r in self.rows] + [100]) + 1
        row = {"id": new_id, "user_id": self.account, "platform": "teams", "native_meeting_id": "777",
               "status": "scheduled", "start_time": None, "end_time": None, "constructed_meeting_url": meeting_url,
               "data": {"title": title, "scheduled_at": scheduled_at, "auto_join": True,
                        "constructed_meeting_url": meeting_url}}
        self.rows = [*self.rows, row]
        return row

    def update_plan(self, meeting_id, *, title, scheduled_at, meeting_url):
        self._check()
        changed = {"title": title, "scheduled_at": scheduled_at, "constructed_meeting_url": meeting_url}
        self.rows = [{**r, "constructed_meeting_url": meeting_url, "data": {**(r.get("data") or {}), **changed}}
                     if r["id"] == meeting_id else r for r in self.rows]
        return next(r for r in self.rows if r["id"] == meeting_id)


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

    def create_new_user(self, email):
        """Like the engine: a new account (201), or None when the address already has one (200)."""
        self._check()
        if any(a["email"] == email for a in self.accounts.values()):
            return None
        return self.create_user(email)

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
        # `sign_in` is the engine's email sign-in (not on the web), which creates people as they first arrive
        settings = {"allow_registrations": True, **settings}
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

    PASSWORD = "plum-orbit-ladder-7"

    def add_person(self, email: str, role: str = "member"):
        """Add someone the way an admin's invite does (by the first active admin)."""
        admin = next(u for u in self.accounts.users.all() if u.role == "admin" and u.active)
        return self.accounts.invite(admin, email, role)

    def give_password(self, email: str, password: str = PASSWORD) -> None:
        """Give an existing account a password directly (as a set-password link would)."""
        from dialo_intel.passwords import hash_password
        user = self.accounts.users.by_email(email)
        if user is not None and not self.accounts.users.has_password(user.id):
            self.accounts.users.set_password_hash(user.id, hash_password(password), verified=True)

    def use_router(self, router) -> None:
        """Swap in a router built with test doubles: the app's own routes for the same paths go first."""
        paths = {getattr(route, "path", None) for route in router.routes} - {None}

        def serves_them(entry) -> bool:
            # FastAPI keeps included routers nested (entry.original_router); older versions flatten them
            inner = getattr(entry, "original_router", None)
            found = {getattr(r, "path", None) for r in inner.routes} if inner is not None else {getattr(entry, "path", None)}
            return bool(found & paths)

        self.app.router.routes = [r for r in self.app.router.routes if not serves_them(r)]
        self.app.include_router(router)

    def client(self, email: str | None = None) -> TestClient:
        """A browser, signed in as `email` with email + password when given. The very first sign-in also gives
        the setup code; anyone else new is added as an admin's invite adds them, then given a password."""
        browser = TestClient(self.app, base_url="http://127.0.0.1:3220")
        if email:
            if not self.accounts.needs_setup() and self.accounts.users.by_email(email) is None:
                self.add_person(email)
            self.give_password(email)
            response = browser.post("/login", data={"email": email, "password": self.PASSWORD,
                                                    "setup_code": self.code()}, headers=ORIGIN,
                                    follow_redirects=False)
            assert response.status_code == 303, response.text
        return browser
