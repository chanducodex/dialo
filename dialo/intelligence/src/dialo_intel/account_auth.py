"""How people prove who they are: email + password, Microsoft, and one-time set-password links.

Mixed into Accounts, which supplies the user store, the engine-account rules (_register, _ensure_key,
_target) and the settings. Every password failure gives the same message, costs one argon2 check, is
counted per email and is audited. Anyone can send failures for any email, so they never refuse the right
password: they only slow the email's sign-ins down (passwords.delay_s, applied by the sign-in page), and an
account locked again and again is reported to the admins. Change password allows CHANGE_TRIES tries at the current
password per person within 15 minutes, each counted before it is checked; the last wrong one ends the session that
made it.

Open sign-up never starts a session: it makes an account with no password and a set-password link that only
the address's mailbox sees, so nobody can hold a password for an address they don't read. A password that
never came through such a link (or the setup code) is removed when the person first signs in with Microsoft.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dialo_intel import passwords as pw
from dialo_intel.account_basics import AccountError, SignInError, normalise_email
from dialo_intel.sign_in_alerts import tell_admins
from dialo_intel.users import PROVEN_METHODS, User

ACCOUNT_OFF = "Your Dialo account is turned off. Ask a Dialo admin to turn it back on."
LINK_GONE = "That link has expired or was already used. Ask a Dialo admin for a new one."
NO_PASSWORD_YET = "You don't have a password yet. Ask a Dialo admin for a set-password link."
OTHER_MICROSOFT = ("This Dialo account is linked to a different Microsoft account. "
                   "Ask a Dialo admin.")
TAKEN_MICROSOFT = ("That Microsoft account is already linked to another Dialo account. "
                   "Ask a Dialo admin.")
ASK_FOR_ACCESS = "Ask a Dialo admin to add you"
SAME_AS_TEMPORARY = "Choose a different password from the temporary one."
WRONG_CURRENT = "Your current password is incorrect."
CHANGE_TRIES = 5                     # wrong current passwords per person within passwords.CHANGE_WINDOW
CHANGE_HELD = "Too many wrong passwords. Try again in 15 minutes."
SIGNED_OUT_FOR_GUESSING = "Too many wrong passwords, so Dialo signed you out. Sign in again."


class SessionEnded(SignInError):
    """The session that made this request was ended: the person must sign in again."""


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

    def _start_session(self, user: User, how: str, method: str = "password") -> tuple[User, str]:
        """`method` is how the person just proved who they are (users.PROVEN_METHODS says which prove the mailbox)."""
        if not user.active:
            raise SignInError(ACCOUNT_OFF)
        user = self._ensure_key(user)
        user = self.users.update(user.id, last_login_at=datetime.now(timezone.utc).isoformat())
        token = self.users.create_session(user.id, timedelta(days=self.settings.session_days), method)
        self.users.log(user.email, how, user.email)
        return user, token

    # ---- email + password ----------------------------------------------------------------------
    def _count_failure(self, email: str) -> None:
        """A failed sign-in for this email (a password, an emailed code, a current password). When it locks an
        existing account that was locked earlier today, the admins hear of it (once a day)."""
        if self.passwords.failed(email) and self.users.by_email(email) is not None and self.passwords.note_lock(email):
            self.users.log("Dialo", "sign-in locked repeatedly", email, "the admins were notified")
            tell_admins(self.users, self.settings.data_dir, email)

    def sign_in_password(self, raw_email: str, password: str) -> tuple[User, str]:
        email = normalise_email(raw_email) or ""
        if not email:
            pw.verify(None, password)                       # the same cost as a real check
            self.users.log("unknown", "sign-in refused", "unknown", "not an email address")
            raise SignInError(pw.GENERIC_FAILURE)
        user = self.users.by_email(email)
        if user is None and self.settings.allow_registrations:
            pw.verify(None, password)                       # the same cost as a real check
            raise SignUpNeeded(email)
        stored = self.users.password_hash(user.id) if user is not None else None
        if not pw.verify(stored, password) or user is None or not user.active:
            self._count_failure(email)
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
        self.users.set_must_change_password(user.id, False)   # they just chose their own
        self.users.delete_sessions_for(user.id)               # signed out everywhere else
        self.passwords.cleared(user.email)
        self.passwords.change_cleared(user.id)
        self.codes.clear_failures(user.id)                    # the mailbox is proven: emailed codes work again
        self.users.log(user.email, "password set", user.email, "with a set-password link")
        return self._start_session(user, "signed in with a password", "link")

    def needs_current_password(self, user: User, session: str) -> bool:
        """Whether changing the password asks for the current one. Always, except when a temporary password is
        being replaced right after the person proved their mailbox (an emailed code, Microsoft, a link): then
        they may not even know a password."""
        return not (user.must_change_password and self.users.session_method(session) in PROVEN_METHODS)

    def _check_current(self, user: User, stored: str | None, current: str, session: str) -> None:
        """The current password, at most CHANGE_TRIES tries per person within 15 minutes, each counted before it is
        checked: the last wrong one ends `session` (SessionEnded), and until the window passes no current password
        is checked. The right one starts the count again."""
        if stored is None:
            raise SignInError(NO_PASSWORD_YET)
        tried = self.passwords.change_try(user.id, CHANGE_TRIES)
        if tried is None:
            self.users.log(user.email, "password change refused", user.email, "too many wrong current passwords")
            raise SignInError(CHANGE_HELD)
        if pw.verify(stored, current):
            self.passwords.change_cleared(user.id)
            return
        self._count_failure(user.email)
        self.users.log(user.email, "password change refused", user.email, "wrong current password")
        if tried >= CHANGE_TRIES:
            self.users.delete_session(session)
            self.users.log(user.email, "signed out", user.email, f"{CHANGE_TRIES} wrong current passwords")
            raise SessionEnded(SIGNED_OUT_FOR_GUESSING)
        raise SignInError(WRONG_CURRENT)

    def change_password(self, user: User, current: str, new: str, keep_session: str) -> None:
        stored = self.users.password_hash(user.id)
        if self.needs_current_password(user, keep_session):
            self._check_current(user, stored, current, keep_session)
        issue = pw.problem(new, user.email)
        if issue:
            raise SignInError(issue)
        if user.must_change_password and stored is not None and pw.verify(stored, new):
            raise SignInError(SAME_AS_TEMPORARY)
        self.users.set_password_hash(user.id, pw.hash_password(new))
        self.users.set_must_change_password(user.id, False)
        self.users.delete_sessions_for(user.id, keep=keep_session)
        self.passwords.change_cleared(user.id)
        self.users.log(user.email, "password changed", user.email,
                       "replacing a temporary password" if user.must_change_password else "")

    def require_password_change(self, raw_email: str, actor: str = "command line") -> User:
        """Their password is now a temporary one: on their next page they must choose their own."""
        user = self.users.by_email(normalise_email(raw_email) or "")
        if user is None:
            raise AccountError("No Dialo account has that email.")
        self.users.set_must_change_password(user.id, True)
        self.users.log(actor, "required a password change", user.email)
        return self.users.by_id(user.id)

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
        self._drop_unproven_password(user)                  # Microsoft just proved the person
        return self._start_session(user, "signed in with Microsoft", "microsoft")

    def _drop_unproven_password(self, user: User) -> None:
        """Whoever chose a password that never came through a set-password link never proved this mailbox;
        signing in through the mailbox (Microsoft, an emailed code) removes it."""
        if self.users.has_password(user.id) and not self.users.password_verified(user.id):
            self.users.clear_password(user.id)
            self.users.delete_sessions_for(user.id)
            self.users.log(user.email, "password removed", user.email, "it never came through a set-password link")
