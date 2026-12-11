"""A person's own sign-in sessions: the list on Profile and "Sign out other sessions". Mixed into Accounts, which
supplies the user store and the settings. Sessions end on their own after `session_days`, or after
`session_idle_hours` without use (users.UserStore.session_user)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dialo_intel.users import User

METHOD_LABELS = {"password": "Password", "code": "Emailed code", "microsoft": "Microsoft",
                 "link": "Set-password link"}


def idle_words(hours: int) -> str:
    """The idle timeout as people say it: "1 hour", "24 hours", "3 days"."""
    if hours % 24 == 0 and hours > 24:
        return f"{hours // 24} days"
    return f"{hours} hour{'' if hours == 1 else 's'}"


class AccountSessions:
    """Session methods for Accounts (see the module docstring)."""

    # Provided by Accounts: users, settings

    @property
    def session_idle(self) -> timedelta:
        return timedelta(hours=self.settings.session_idle_hours)

    def user_for_session(self, token: str) -> User | None:
        return self.users.session_user(token, idle=self.session_idle)

    def _live_sessions(self, user: User, now: datetime | None = None) -> list[dict]:
        """The person's sessions that still work: unexpired and used within the idle time (a session from before
        last_seen existed counts as used)."""
        cutoff = (now or datetime.now(timezone.utc)) - self.session_idle
        return [s for s in self.users.sessions_of(user.id)
                if s["last_seen"] is None or datetime.fromisoformat(s["last_seen"]) >= cutoff]

    def sessions_of(self, user: User, current: str, now: datetime | None = None) -> list[dict]:
        """The person's working sessions for Profile, newest first: how each was signed in, when, when last used
        (None when not seen since last_seen existed), and whether it is `current` (the browser asking). Never the
        session tokens or their hashes."""
        here = self.users.session_key(current)
        return [{"method": METHOD_LABELS.get(s["method"], "Password"), "created_at": s["created_at"],
                 "last_seen": s["last_seen"], "current": bool(here) and s["key"] == here}
                for s in self._live_sessions(user, now)]

    def sign_out_others(self, user: User, keep: str) -> int:
        """End every session of this person except `keep`; how many working ones ended."""
        ended = len([s for s in self._live_sessions(user) if s["key"] != self.users.session_key(keep)])
        self.users.delete_sessions_for(user.id, keep=keep)
        self.users.log(user.email, "signed out other sessions", user.email, f"{ended} ended")
        return ended
