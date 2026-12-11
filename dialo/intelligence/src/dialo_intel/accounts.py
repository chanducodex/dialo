"""Sign-in and user management, using the engine's own email sign-in.

Signing in with an email finds or creates that person's engine account (the same rule the engine's
own screens use), gives them a personal engine key, and starts a Dialo session. Email sign-in proves
nothing about who is typing, so Dialo only listens on this machine, and the very first sign-in (which
becomes the admin and takes over the operator account, holding every meeting recorded before sign-in
existed) also needs a one-time setup code that Dialo writes into its data folder.
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Callable

from dialo_intel.account_auth import AccountAuth
from dialo_intel.account_bot_name import AccountBotName
from dialo_intel.account_codes import AccountCodes
from dialo_intel.account_sessions import AccountSessions
from dialo_intel.account_basics import (AccountError, PermissionDenied, SignInError,  # noqa: F401 (re-exported)
                                        normalise_email)
from dialo_intel.config import Settings
from dialo_intel.engine_admin import EngineAdmin, EngineAdminError
from dialo_intel.engine_client import EngineClient, EngineError
from dialo_intel.login_codes import CodeStore
from dialo_intel.passwords import PasswordStore
from dialo_intel.users import ROLES, User, UserStore

log = logging.getLogger("dialo.accounts")
MAX_BOT_LIMIT = 20
DEFAULT_BOT_LIMIT = 3
SETUP_CODE_FILE = "first-admin-code.txt"
API_KEY_PREFIX = "dialo-api:"           # keys people create on their Profile page
EngineFactory = Callable[[str], EngineClient]


def _clean_code(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (raw or "").upper())


def _disconnect_calendars(engine) -> None:
    """Every calendar of a person who is turned off (the engine allows ten), not just the first one."""
    for found in engine.calendars():
        engine.remove_calendar(found["id"])


class Accounts(AccountAuth, AccountCodes, AccountSessions, AccountBotName):
    def __init__(self, users: UserStore, admin: EngineAdmin, settings: Settings,
                 engine_factory: EngineFactory, operator_account: Callable[[], int | None],
                 passwords: PasswordStore | None = None, codes: CodeStore | None = None) -> None:
        """`operator_account` returns the operator's engine account id, None when no operator key
        is configured, and raises when the engine can't be asked."""
        self.users, self.admin, self.settings = users, admin, settings
        self.passwords = passwords or PasswordStore(settings.data_dir / "dialo.db")
        self.codes = codes or CodeStore(settings.data_dir / "dialo.db")
        self._engine_factory, self._operator_account = engine_factory, operator_account
        self._engines: dict[int, tuple[str, EngineClient]] = {}
        self._lock = threading.Lock()

    # ---- first sign-in -----------------------------------------------------------------------
    @property
    def setup_code_path(self) -> Path:
        return self.settings.data_dir / SETUP_CODE_FILE

    def needs_setup(self) -> bool:
        return self.users.count() == 0

    def setup_code(self) -> str:
        """The one-time code for the first sign-in, created on first use and kept in the data folder."""
        with self._lock:
            path = self.setup_code_path
            existing = path.read_text(encoding="utf-8").strip() if path.exists() else ""
            if existing:
                return existing
            code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(code + "\n", encoding="utf-8")
            return code

    def _check_setup_code(self, raw: str) -> None:
        if not hmac.compare_digest(_clean_code(raw), _clean_code(self.setup_code())):
            raise SignInError(f"This is Dialo's first sign-in: enter the setup code from {self.setup_code_path}.")

    # ---- sign-in -----------------------------------------------------------------------------
    def sign_in(self, raw_email: str, setup_code: str = "") -> tuple[User, str]:
        """Find or create the person's account and start a session: (user, session token)."""
        email = normalise_email(raw_email)
        if email is None:
            raise SignInError("Enter a valid work email.")
        user = self.users.by_email(email) or self._register(email, setup_code)
        return self._start_session(user, "signed in")

    def _check_registration(self, email: str) -> None:
        domains = self.settings.allowed_email_domains
        if domains and email.rsplit("@", 1)[1] not in domains:
            raise SignInError(f"Dialo is open to {', '.join('@' + d for d in domains)} addresses only.")

    def _register(self, email: str, setup_code: str) -> User:
        self._check_registration(email)
        if self.needs_setup():
            self._check_setup_code(setup_code)
            first = self._claim_first_admin(email)
            if first is not None:
                return first
        if not self.settings.allow_registrations:
            raise SignInError("Dialo is invite-only. Ask a Dialo admin to add you.")
        account = self.admin.create_user(email)
        return self._link(email, account.get("name"), "member", int(account["id"]))

    def _claim_first_admin(self, email: str) -> User | None:
        try:
            operator = self._operator_account()
        except Exception as error:                   # never hand the old meetings to nobody
            log.warning("operator account lookup failed: %s", error)
            raise SignInError("Dialo can't reach the meeting engine right now. Try again in a minute.") from error
        engine_user_id = operator if operator is not None else int(self.admin.create_user(email)["id"])
        first = self.users.add(email, None, "admin", engine_user_id, only_if_first=True)
        if first is not None:
            first = self.users.update(first.id, vouched=1)
            self.setup_code_path.unlink(missing_ok=True)
            self.users.log(email, "became the first admin", email,
                           "took over the meetings recorded before sign-in" if operator is not None else "")
        return first

    def _link(self, email: str, name: str | None, role: str, engine_user_id: int) -> User:
        owner = self.users.by_engine_account(engine_user_id)
        if owner is not None and owner.email != email:
            raise SignInError("That email's meeting account already belongs to another Dialo user.")
        try:
            created = self.users.add(email, name, role, engine_user_id)
        except sqlite3.IntegrityError:          # the same person signing in twice at once
            created = self.users.by_email(email)
        if created is None or created.engine_user_id != engine_user_id:
            raise SignInError("Dialo could not create your account. Try again.")
        return created

    def _key_works(self, user: User) -> bool:
        try:
            me = self.engine_for(user).me()
        except EngineError as error:
            return not error.refused             # engine down: keep the key, don't block sign-in
        return me.get("user_id") == user.engine_user_id

    def _ensure_key(self, user: User) -> User:
        """A working personal engine key: kept if it works, replaced if the engine refuses it."""
        if user.engine_key and self._key_works(user):
            return user
        stale = user.engine_key_id if user.engine_key else None
        if user.engine_key:
            user = self.users.update(user.id, engine_key="", engine_key_id=None)
        key = self.admin.issue_key(user.engine_user_id, name="dialo-web")
        if not self.users.set_key_if_missing(user.id, key["token"], key["id"]):
            self._quietly(lambda: self.admin.revoke_key(key["id"]), "revoke a duplicate key")
        if stale is not None:
            self._quietly(lambda: self.admin.revoke_key(stale), "revoke a stale key")
        keyed = self.users.by_id(user.id)
        self._ensure_bot_name_quietly(keyed)            # a new key: the notetaker's default name becomes Dialo's
        return keyed

    @staticmethod
    def _quietly(step: Callable[[], object], what: str) -> bool:
        try:
            step()
            return True
        except (EngineError, EngineAdminError) as error:
            log.warning("could not %s: %s", what, error)
            return False

    def sign_out(self, token: str) -> None:
        self.users.delete_session(token)

    # ---- the engine, as each person -----------------------------------------------------------
    def engine_for(self, user: User) -> EngineClient:
        if not user.engine_key:
            raise PermissionDenied("This account has no meeting access. Sign out and in again.")
        with self._lock:
            cached = self._engines.get(user.id)
            if cached is not None and cached[0] == user.engine_key:
                return cached[1]
            client = self._engine_factory(user.engine_key)
            self._engines = {**self._engines, user.id: (user.engine_key, client)}
        if cached is not None and hasattr(cached[1], "close"):
            cached[1].close()                    # the person's key changed: drop the old connection
        return client

    def engine_for_account(self, engine_user_id: int) -> EngineClient | None:
        owner = self.users.by_engine_account(engine_user_id)
        return self.engine_for(owner) if owner is not None and owner.active and owner.engine_key else None

    def active_engines(self) -> list[EngineClient]:
        """One engine client per active person, for the background auto-analysis."""
        return [self.engine_for(u) for u in self.users.all() if u.active and u.engine_key]

    # ---- user management (admins) ------------------------------------------------------------
    @staticmethod
    def _require_admin(actor: User) -> None:
        if not actor.can("users.manage"):
            raise PermissionDenied("Only Dialo admins can manage users.")

    def _target(self, actor: User, user_id: int) -> User:
        self._require_admin(actor)
        target = self.users.by_id(user_id)
        if target is None:
            raise AccountError("No such user.")
        return target

    def invite(self, actor: User, raw_email: str, role: str) -> User:
        self._require_admin(actor)
        email = normalise_email(raw_email)
        if email is None or role not in ROLES:
            raise AccountError("Enter a valid email and role.")
        if self.users.by_email(email) is not None:
            raise AccountError(f"{email} already has a Dialo account.")
        account = self.admin.create_user(email)
        try:
            user = self.users.update(self._link(email, account.get("name"), role, int(account["id"])).id, vouched=1)
        except SignInError as error:
            raise AccountError(str(error)) from error
        self.users.log(actor.email, "added user", email, f"role {role}")
        return user

    def set_role(self, actor: User, user_id: int, role: str) -> User:
        target = self._target(actor, user_id)
        if role not in ROLES:
            raise AccountError("Unknown role.")
        if not self.users.set_role_keeping_an_admin(target.id, role):
            raise AccountError("Dialo needs at least one admin.")
        self.users.log(actor.email, "changed role", target.email, f"{target.role} -> {role}")
        return self.users.by_id(target.id)

    def set_active(self, actor: User, user_id: int, active: bool) -> User:
        target = self._target(actor, user_id)
        if active == target.active:
            return target
        if not active:
            return self._turn_off(actor, target)
        updated = self.users.update(target.id, active=1)
        restored = self._quietly(lambda: self.admin.set_bot_limit(target.engine_user_id, DEFAULT_BOT_LIMIT),
                                 "restore the bot limit")
        self.users.log(actor.email, "turned on", target.email,
                       f"bot limit {DEFAULT_BOT_LIMIT}" if restored else "bot limit not restored")
        self._ensure_bot_name_quietly(updated)          # with no engine key yet, their next key does it
        return updated

    def _turn_off(self, actor: User, target: User) -> User:
        if target.id == actor.id:
            raise AccountError("You can't turn off your own account.")
        if not self.users.deactivate_keeping_an_admin(target.id):
            raise AccountError("Dialo needs at least one admin.")
        self.users.delete_sessions_for(target.id)       # off and signed out before anything else
        steps = [("bot limit 0", lambda: self.admin.set_bot_limit(target.engine_user_id, 0))]
        if target.engine_key:                           # their calendars would keep sending the bot
            steps.insert(0, ("calendars disconnected", lambda: _disconnect_calendars(self.engine_for(target))))
        if target.engine_key_id is not None:
            steps.append(("key revoked", lambda: self.admin.revoke_key(target.engine_key_id)))
        steps.append(("API keys revoked", lambda: self._revoke_api_keys(target)))
        outcome = [label if self._quietly(step, label) else f"{label}: FAILED" for label, step in steps]
        updated = self.users.update(target.id, engine_key="", engine_key_id=None)
        self.users.log(actor.email, "turned off", target.email, ", ".join(["signed out", *outcome]))
        return updated

    def _revoke_api_keys(self, target: User) -> None:
        """Keys the person made on their Profile page stop working too (every one is tried)."""
        failed = []
        for key in self.admin.keys(target.engine_user_id):
            if str(key.get("name") or "").startswith(API_KEY_PREFIX):
                if not self._quietly(lambda key_id=int(key["id"]): self.admin.revoke_key(key_id), "revoke an API key"):
                    failed.append(key["id"])
        if failed:
            raise EngineAdminError(f"{len(failed)} API key(s) could not be revoked.")

    def set_bot_limit(self, actor: User, user_id: int, limit: int) -> None:
        target = self._target(actor, user_id)
        if not 0 <= limit <= MAX_BOT_LIMIT:
            raise AccountError(f"The notetaker limit is 0 to {MAX_BOT_LIMIT}.")
        self.admin.set_bot_limit(target.engine_user_id, limit)
        self.users.log(actor.email, "changed bot limit", target.email, str(limit))

    def directory(self, actor: User) -> list[dict]:
        """Everyone, with their engine bot limit (None when the engine can't be read)."""
        self._require_admin(actor)
        rows = []
        for user in self.users.all():
            try:
                account = self.admin.user(user.engine_user_id) or {}
            except EngineAdminError:
                account = {}
            rows.append({"user": user, "bot_limit": account.get("max_concurrent_bots")})
        return rows

    def audit(self, actor: User, limit: int = 50) -> list[dict]:
        self._require_admin(actor)
        return self.users.audit(limit)
