"""The company recording policy as admins save it (in dialo_settings), and what the planner reads each pass.

Keys: policy.default_rule, policy.allow_wider, policy.domains, policy.emails, policy.keywords, policy.skip_private.
Nothing saved means `Policy()`: everyone's own rule, no exclusions. Lists are cleaned on the way in (lower-case
domains and addresses, keywords as typed), so what is stored is always usable.
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dialo_intel.recording_plan import RULE_WIDTH, RULES, Policy
from dialo_intel.settings_store import SettingsStore

MAX_ENTRIES = 200
MAX_KEYWORD = 60
DOMAIN = re.compile(r"^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{3,253}$")
SPLIT = re.compile(r"[\n,;]+")
SUGGESTED_KEYWORDS = ("HR", "legal", "interview", "1:1", "privileged")


class PolicyError(ValueError):
    """A policy an admin can't save; the message says what to change."""


def _entries(text: str) -> list[str]:
    return [part.strip() for part in SPLIT.split(text or "") if part.strip()][:MAX_ENTRIES]


def clean_domains(text: str) -> frozenset[str]:
    """Domains, one per line or comma-separated; a leading @ is dropped, anything that isn't a domain is left out."""
    found = (entry.lower().lstrip("@") for entry in _entries(text))
    return frozenset(d for d in found if DOMAIN.fullmatch(d))


def clean_emails(text: str) -> frozenset[str]:
    found = (entry.lower() for entry in _entries(text))
    return frozenset(e for e in found if EMAIL.fullmatch(e) and DOMAIN.fullmatch(e.rsplit("@", 1)[1]))


def clean_keywords(text: str) -> tuple[str, ...]:
    """Title words as typed (matching ignores case), each once, in the order given."""
    words = (" ".join(entry.split())[:MAX_KEYWORD] for entry in _entries(text))
    return tuple(dict.fromkeys(w for w in words if w and w.lower() not in ("", "-")))


def policy_from_form(*, default_rule: str, allow_wider: str, domains: str, emails: str, keywords: str,
                     skip_private: str) -> Policy:
    if default_rule not in RULES:
        raise PolicyError("Pick which meetings are recorded for people who haven't chosen.")
    return Policy(default_rule=default_rule, allow_wider=allow_wider == "on", domains=clean_domains(domains),
                  emails=clean_emails(emails), keywords=clean_keywords(keywords), skip_private=skip_private == "on")


def _listed(value: str | None) -> list[str]:
    try:
        found = json.loads(value or "[]")
    except ValueError:
        return []
    return [str(v) for v in found if isinstance(v, str)] if isinstance(found, list) else []


@dataclass(frozen=True)
class PolicyStore:
    """The policy in dialo.db's settings table."""
    path: Path

    @property
    def _settings(self) -> SettingsStore:
        return _settings_at(self.path)

    def load(self) -> Policy:
        get = self._settings.get
        rule = get("policy.default_rule")
        return Policy(default_rule=rule if rule in RULES else Policy.default_rule,
                      allow_wider=get("policy.allow_wider") != "0",
                      domains=clean_domains("\n".join(_listed(get("policy.domains")))),
                      emails=clean_emails("\n".join(_listed(get("policy.emails")))),
                      keywords=clean_keywords("\n".join(_listed(get("policy.keywords")))),
                      skip_private=get("policy.skip_private") == "1")

    def saved(self) -> bool:
        """Whether an admin ever saved a policy."""
        return self._settings.get("policy.default_rule") is not None

    def save(self, policy: Policy) -> None:
        values = {"policy.allow_wider": "1" if policy.allow_wider else "0",
                  "policy.domains": json.dumps(sorted(policy.domains)),
                  "policy.emails": json.dumps(sorted(policy.emails)),
                  "policy.keywords": json.dumps(list(policy.keywords)),
                  "policy.skip_private": "1" if policy.skip_private else "0",
                  "policy.default_rule": policy.default_rule}           # last: `saved` means the whole set is there
        for key, value in values.items():
            self._settings.set(key, value)


_OPEN: dict[str, SettingsStore] = {}
_OPEN_LOCK = threading.Lock()


def _settings_at(path: Path) -> SettingsStore:
    """One settings connection per database file for the whole process (the planner reads it every minute)."""
    key = str(Path(path).resolve())
    with _OPEN_LOCK:
        if key not in _OPEN:
            _OPEN[key] = SettingsStore(Path(path))
        return _OPEN[key]


def policy_at(data_dir: Path) -> Policy:
    return PolicyStore(Path(data_dir) / "dialo.db").load()


def narrow_rules(plans, rule: str) -> int:
    """Move everyone whose saved rule records more than `rule` down to it, never anyone up. Everyone who connected a
    calendar has a saved rule, so this is how an admin's default reaches them. Returns how many moved."""
    wider = [user_id for user_id, saved in plans.rules().items() if RULE_WIDTH.get(saved, 0) > RULE_WIDTH[rule]]
    for user_id in wider:
        plans.set_rule(user_id, rule)
    return len(wider)


def planning_inputs(data_dir: Path, now: datetime) -> dict:
    """What the planner passes to `recording_plan.plan` besides everyone's meetings: the company policy and the
    occurrences guests asked not to be recorded in."""
    from dialo_intel.consent import ConsentStore      # the consent store reads the planner's own types

    return {"policy": policy_at(data_dir), "objections": ConsentStore.at(data_dir).objected_occurrences(now)}
