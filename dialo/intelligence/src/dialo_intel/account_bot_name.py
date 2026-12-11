"""The notetaker's name in the meeting engine. Each engine account has a default name that its notetakers use when
nobody gives one, as for meetings planned by hand: Dialo makes it its own (settings.bot_name) whenever a person gets
a new engine key (their first sign-in, and the first after being turned back on) and once at startup for every
active account. A person who can't be reached is logged and skipped, never fatal. System health lists anyone whose
default differs, without showing the other name."""
from __future__ import annotations

import logging
from functools import partial

from dialo_intel.engine_fanout import PAGE_DEADLINE_S, fan_out
from dialo_intel.log_redact import describe_error
from dialo_intel.users import User

log = logging.getLogger("dialo.accounts")


class AccountBotName:
    """Bot-name methods for Accounts (see the module docstring)."""

    # Provided by Accounts: users, settings, engine_for

    def ensure_bot_name(self, user: User) -> bool:
        """Make this person's engine default notetaker name Dialo's own; True when it had to change. Without an
        engine key there is nothing to change yet (the next key brings it into line)."""
        if not (user.active and user.engine_key):
            return False
        engine = self.engine_for(user)
        if (engine.calendar() or {}).get("bot_name") == self.settings.bot_name:
            return False
        engine.set_calendar(bot_name=self.settings.bot_name)
        self.users.log("Dialo", "set the notetaker name", user.email, self.settings.bot_name)
        return True

    def _ensure_bot_name_quietly(self, user: User) -> str:
        """"changed", "same" or "failed" (logged with the person, never the engine's answer)."""
        try:
            return "changed" if self.ensure_bot_name(user) else "same"
        except Exception as error:                # one person's engine trouble never stops anyone else
            log.warning("could not set the notetaker name for %s: %s", user.email, describe_error(error))
            return "failed"

    def ensure_bot_names(self) -> dict:
        """Every active account with an engine key (at startup): {"changed": n, "failed": n}. Never raises."""
        outcomes = [self._ensure_bot_name_quietly(u) for u in self.users.all() if u.active and u.engine_key]
        return {"changed": outcomes.count("changed"), "failed": outcomes.count("failed")}

    def bot_name_report(self, deadline_s: float = PAGE_DEADLINE_S) -> dict:
        """For System health: {"name", "different": [User], "unreadable": [User]} over active accounts with a key,
        read side by side: an account that errs or doesn't answer within `deadline_s` is unreadable. The other
        names themselves are left out: they may be the engine's own."""
        people = [user for user in self.users.all() if user.active and user.engine_key]
        reads = fan_out([partial(lambda u: (self.engine_for(u).calendar() or {}).get("bot_name"), user)
                         for user in people], deadline_s=deadline_s)
        different = [u for u, read in zip(people, reads) if read.ok and read.value != self.settings.bot_name]
        unreadable = [u for u, read in zip(people, reads) if not read.ok]
        return {"name": self.settings.bot_name, "different": different, "unreadable": unreadable}
