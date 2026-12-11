"""Sign in with a one-time emailed code. Mixed into Accounts next to AccountAuth, which supplies the user
store and `_start_session`.

Only an existing, active person can get a code: this never creates an account. Asking for a code for any
other address does the same work and gives the same answer, so nobody can use it to find out who has an
account. Every refusal at the sign-in step says the same thing, whether the address is unknown, the person
is turned off, or the code is wrong, expired, used up or never asked for.

When Dialo is limited to company domains (DIALO_ALLOWED_EMAIL_DOMAINS) a code is never made for, or accepted
from, an address outside them: the domain must match exactly (so a.company.test.evil.test and
evilcompany.test don't), whatever case it was typed in.

A code is bound to the browser that asked for it (`browser`, a random value from that browser's cookie). Every
failure counts as a sign-in failure for the email, like a wrong password. A person who has used up the day's
wrong guesses (login_codes.DAILY_FAILURES) is sent no more codes until the day has passed or an admin's
set-password link is used; asking still gives the same answer.
"""
from __future__ import annotations

from dialo_intel import passwords as pw
from dialo_intel.account_basics import SignInError, normalise_email
from dialo_intel.login_codes import CODE_TTL, clean_code
from dialo_intel.users import User

CODE_REFUSED = "That code is incorrect or has expired. Ask for a new one."
CODE_MINUTES = int(CODE_TTL.total_seconds() // 60)


class AccountCodes:
    """Issue and redeem one-time sign-in codes (see the module docstring)."""

    # Provided by Accounts: users, codes (a CodeStore), _start_session, _drop_unproven_password

    def _on_allowed_domain(self, email: str) -> bool:
        domains = self.settings.allowed_email_domains
        return not domains or email.rsplit("@", 1)[-1].lower() in domains

    def issue_sign_in_code(self, raw_email: str, browser: str = "") -> tuple[User, str] | None:
        """(person, code) for an existing active person, usable from `browser` only; None for anyone else, and
        for a person with no wrong guesses left today, after the same hashing work."""
        email = normalise_email(raw_email)
        user = self.users.by_email(email) if email else None
        if user is None or not user.active or self.needs_setup() or not self._on_allowed_domain(user.email):
            pw.hash_password("000000")                       # the same cost as issuing a real code
            return None
        if self.codes.capped(user.id):
            pw.hash_password("000000")
            self.users.log(user.email, "sign-in code not sent", user.email, "too many wrong codes today")
            return None
        code = self.codes.issue(user.id, browser=browser)
        self.users.log(user.email, "sign-in code sent", user.email, f"valid for {CODE_MINUTES} minutes")
        return user, code

    def sign_in_with_code(self, raw_email: str, raw_code: str, browser: str = "") -> tuple[User, str]:
        email, code = normalise_email(raw_email), clean_code(raw_code)
        user = self.users.by_email(email) if email else None
        found = user is not None and user.active and self._on_allowed_domain(user.email)
        if not (found and code and self.codes.redeem(user.id, code, browser=browser)):
            if not found or not code:
                pw.verify(None, raw_code)                    # the same cost as a real check
            if email:
                self._count_failure(email)                   # like a wrong password, for any address
            self.users.log(email or "unknown", "sign-in failed", email or "unknown", "emailed code")
            raise SignInError(CODE_REFUSED)
        self._drop_unproven_password(user)                   # a mailbox was just proven
        return self._start_session(user, "signed in with an emailed code", "code")
