"""Telling the admins when someone's sign-in keeps getting locked: a notification under the bell for every active
admin, at most one a day per account (passwords.PasswordStore.note_lock decides when). It names the account and
nothing that was typed."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.notifications_store import NotificationStore
from dialo_intel.users import UserStore

KIND = "security"


def lock_text(email: str) -> str:
    return (f"Many wrong passwords or codes were entered for {email} again today, so Dialo is slowing down sign-in "
            "to it. If it wasn't them, someone may be guessing: check the activity on Users.")


def tell_admins(users: UserStore, data_dir: Path, email: str, now: datetime | None = None) -> int:
    """Notify every active admin; how many were notified (none twice on the same day for the same account)."""
    store, day = NotificationStore(data_dir / "dialo.db"), (now or datetime.now(timezone.utc)).date().isoformat()
    admins = [u for u in users.all() if u.can("users.manage")]
    return sum(store.add(admin.id, KIND, lock_text(email), dedupe=f"sign-in-lock:{email}:{day}:{admin.id}")
               for admin in admins)
