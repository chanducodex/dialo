"""How people prove who they are: email + password, Microsoft, and one-time set-password links.

Mixed into Accounts, which supplies the user store, the engine-account rules (_register, _ensure_key,
_target) and the settings. Every password failure gives the same message, costs one argon2 check, is
counted per email (10 within 15 minutes lock that email for 15 minutes) and is audited.

Open sign-up never starts a session: it makes an account with no password and a set-password link that only
the address's mailbox sees, so nobody can hold a password for an address they don't read. A password that
never came through such a link (or the setup code) is removed when the person first signs in with Microsoft.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dialo_intel import passwords as pw
from dialo_intel.account_basics import AccountError, SignInError, normalise_email
from dialo_intel.users import User

ACCOUNT_OFF = "Your Dialo account is turned off. Ask a Dialo admin to turn it back on."
LINK_GONE = "That link has expired or was already used. Ask a Dialo admin for a new one."
NO_PASSWORD_YET = "You don't have a password yet. Ask a Dialo admin for a set-password link."
OTHER_MICROSOFT = ("This Dialo account is linked to a different Microsoft account. "
                   "Ask a Dialo admin.")
TAKEN_MICROSOFT = ("That Microsoft account is already linked to another Dialo account. "
                   "Ask a Dialo admin.")
ASK_FOR_ACCESS = "Ask a Dialo admin to add you"


class SignUpNeeded(SignInError):
    """An address Dialo doesn't know while open sign-up is on: offer `sign_up` (a link to its mailbox)."""

    def __init__(self, email: str) -> None:
        super().__init__(pw.GENERIC_FAILURE)
        self.email = email


class SignUpRefused(SignInError):
    """Open sign-up can't prove this address safely: only an admin's invite (or Microsoft) can add it."""

    def __init__(self) -> None:
        super().__init__(ASK_FOR_ACCESS + ".")


class AccountAuth:
    """Sign-in and credential methods for Accounts (see the module docstring)."""

    # Provided by Accounts: users, settings, passwords, _register, _ensure_key, _target, needs_setup

    def _start_session(self, user: User, how: str) -> tuple[User, str]:# one error type for every sign-in path
        if not user.active:
            raise SignInError(ACCOUNT_OFF)
        user = self._ensure_key(user)
        user = self.users.update(user.id, last_login_at=datetime.now(timezone.utc).isoformat())
        token = self.users.create_session(user.id, timedelta(days=self.settings.session_days))
        self.users.log(user.email, how, user.email)
        return user, token

    # ---- email + password ----------------------------------------------------------------------
    def sign_in_password(self, raw_email: str, password: str) -> tuple[User, str]:
        email = normalise_email(raw_email) or ""
        if not email or self.passwords.locked(email):
            pw.verify(None, password)                       # the same cost as a real check
            self.users.log(email or "unknown", "sign-in refused", email or "unknown",
                        "locked for 15 minutes" if email else "not an email address")
            raise SignInError(pw.GENERIC_FAILURE)
        user = self.users.by_email(email)
        if user is None and self.settings.allow_registrations:
            pw.verify(None, password)                       # the same cost as a real check
            raise SignUpNeeded(email)
        stored = self.users.password_hash(user.id) if user is not None else None
        if not pw.verify(stored, password) or user is None or not user.active:
            self.passwords.failed(email)
            self.users.log(email, "sign-in failed", email, "email and password")
            raise SignInError(pw.GENERIC_FAILURE)
        self.passwords.cleared(email)
        if pw.needs_rehash(stored):
            self.users.set_password_hash(user.id, pw.hash_password(password))
        return self._start_session(user, "signed in with a password")

    def _register_with_password(self, email: str, password: str, setup_code: str) -> tuple[User, str]:
        issue = pw.problem(password, email)
        if issue:
            raise SignInError(issue)
        user = self._register(email, setup_code)
        self.users.set_password_hash(user.id, pw.hash_password(password), verified=True)
        self.users.log(email, "password set", email, "when the account was created")
        return self._start_session(user, "signed in with a password")

    def first_admin(self, raw_email: str, password: str, setup_code: str) -> tuple[User, str]:
        """The very first sign-in: email, a new password and the setup code from the data folder."""
        email = normalise_email(raw_email)
        if email is None:
            raise SignInError("Enter a valid work email.")
        if not self.needs_setup():
            raise SignInError(pw.GENERIC_FAILURE)
        return self._register_with_password(email, password, setup_code)

    def sign_up(self, raw_email: str) -> tuple[User, str]:
        """Open sign-up: a new member with no password and a set-password link (user, link token) that only the
        address's mailbox may see. Never an engine account the address already had: nobody has proven it."""
        email = normalise_email(raw_email)
        if email is None:
            raise SignInError("Enter a valid work email.")
        if not self.settings.allow_registrations or self.needs_setup() or self.users.by_email(email) is not None:
            raise SignInError(pw.GENERIC_FAILURE)
        self._check_registration(email)
        account = self.admin.create_new_user(email)
        if account is None:
            self.users.log(email, "sign-up refused", email, "the meeting engine already has this address")
            raise SignUpRefused()
        user = self._link(email, account.get("name"), "member", int(account["id"]))
        token = self.passwords.create_link(user.id)
        self.users.log(email, "signed up", email, "a set-password link was sent to the address")
        return user, token

    # ---- set-password links (admins create them; the person uses one once) ------------------------
    def password_link(self, actor: User, user_id: int) -> tuple[User, str]:
        target = self._target(actor, user_id)                # admins only
        token = self.passwords.create_link(target.id)
        self.users.log(actor.email, "created a set-password link", target.email)
        return target, token

    def recovery_link(self, raw_email: str) -> str:
        """A set-password link from the command line (whoever runs it can read Dialo's data already)."""
        user = self.users.by_email(normalise_email(raw_email) or "")
        if user is None or not user.active:
            raise AccountError("No active Dialo account has that email.")
        token = self.passwords.create_link(user.id)
        self.users.log("command line", "created a set-password link", user.email)
        return token

    def link_owner(self, token: str) -> User | None:
        user_id = self.passwords.link_user(token)
        user = self.users.by_id(user_id) if user_id is not None else None
        return user if user is not None and user.active else None

    def set_password_with_link(self, token: str, password: str) -> tuple[User, str]:
        user = self.link_owner(token)
        if user is None:
            raise SignInError(LINK_GONE)
        issue = pw.problem(password, user.email)
        if issue:
            raise SignInError(issue)                          # the link stays usable for another try
        if self.passwords.use_link(token) != user.id:
            raise SignInError(LINK_GONE)
        self.users.set_password_hash(user.id, pw.hash_password(password), verified=True)
        self.users.delete_sessions_for(user.id)               # signed out everywhere else
        self.passwords.cleared(user.email)
        self.users.log(user.email, "password set", user.email, "with a set-password link")
        return self._start_session(user, "signed in with a password")

    def change_password(self, user: User, current: str, new: str, keep_session: str) -> None:
        stored = self.users.password_hash(user.id)
        if stored is None:
            raise SignInError(NO_PASSWORD_YET)
        if not pw.verify(stored, current):
            self.users.log(user.email, "password change refused", user.email, "wrong current password")
            raise SignInError("Your current password is incorrect.")
        issue = pw.problem(new, user.email)
        if issue:
            raise SignInError(issue)
        self.users.set_password_hash(user.id, pw.hash_password(new))
        self.users.delete_sessions_for(user.id, keep=keep_session)
        self.users.log(user.email, "password changed", user.email)

    # ---- Microsoft ------------------------------------------------------------------------------
    def sign_in_microsoft(self, raw_email: str, oid: str, setup_code: str = "") -> tuple[User, str]:
        """Match by email, then hold the account to the Microsoft object id it was first used with."""
        email = normalise_email(raw_email)
        if email is None or not oid:
            raise SignInError("Microsoft didn't say which work account signed in.")
        user = self.users.by_email(email) or self._register(email, setup_code)
        if user.entra_oid and user.entra_oid != oid:
            self.users.log(email, "sign-in refused", email, "a different Microsoft account")
            raise SignInError(OTHER_MICROSOFT)
        if not user.entra_oid:
            if not self.users.bind_entra_oid(user.id, oid):
                self.users.log(email, "sign-in refused", email, "Microsoft account linked elsewhere")
                raise SignInError(TAKEN_MICROSOFT)
            self.users.log(email, "linked a Microsoft account", email)
            user = self.users.by_id(user.id)
        if self.users.has_password(user.id) and not self.users.password_verified(user.id):
            # whoever chose it never proved this mailbox; Microsoft just proved the person
            self.users.clear_password(user.id)
            self.users.delete_sessions_for(user.id)
            self.users.log(email, "password removed", email, "it never came through a set-password link")
        return self._start_session(user, "signed in with Microsoft")
