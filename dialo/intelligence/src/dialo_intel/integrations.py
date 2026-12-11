"""What Dialo is set up to use, in one line each: email, the AI back end, HubSpot and dictation's speech-to-text.

Logged once when Dialo starts and shown on System health, so a deployment mistake (an unreadable token file, a
misspelt transport) is seen straight away instead of switching a feature off in silence. Each line names
settings and states, never a value: no key, token, secret or address.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Mapping

from dialo_intel import ai_backend
from dialo_intel.config import Settings
from dialo_intel.email_log import EmailLog
from dialo_intel.mailer import load_mail_config
from dialo_intel.stt_client import config_from_env

log = logging.getLogger("dialo.startup")


@dataclass(frozen=True)
class Integration:
    name: str
    ready: bool
    state: str
    reason: str = ""


def _mail(env: Mapping[str, str]) -> Integration:
    config = load_mail_config(env)
    if config.configured:
        return Integration("Email", True, f"set up through {config.provider}")
    return Integration("Email", False, "not set up, previews only", config.why_not)


def _ai(settings: Settings, env: Mapping[str, str]) -> Integration:
    chosen = ai_backend.choose(env)
    if chosen.problem:
        return Integration("AI", False, "can't run", chosen.problem)
    state = chosen.label if chosen.kind == ai_backend.API else f"{chosen.label} ({settings.claude_model})"
    return Integration("AI", True, state, chosen.terms)


def _hubspot(settings: Settings) -> Integration:
    if settings.hubspot_token:
        return Integration("HubSpot", True, "live")
    return Integration("HubSpot", False, "preview only", "Set HUBSPOT_TOKEN to send for real.")


def _stt(env: Mapping[str, str]) -> Integration:
    name = "Speech-to-text for dictation"
    if (env.get("DIALO_STT_URL") or "").strip():
        return Integration(name, True, "set up", "Dialo's own transcription service (DIALO_STT_URL).")
    if config_from_env(env) is not None:
        return Integration(name, True, "set up", "The meeting engine's transcription service.")
    return Integration(name, False, "not set up", "Dictation is off: set DIALO_STT_URL.")


def integrations(settings: Settings, env: Mapping[str, str] | None = None) -> list[Integration]:
    env = os.environ if env is None else env
    return [_mail(env), _ai(settings, env), _hubspot(settings), _stt(env)]


def log_report(settings: Settings, env: Mapping[str, str] | None = None) -> None:
    """One line per integration, then the notetaker cap, when Dialo starts."""
    for item in integrations(settings, env):
        log.info("%s: %s%s", item.name, item.state, f" ({item.reason})" if item.reason else "")
    cap = settings.max_live_notetakers
    log.info("Notetakers: %s", f"at most {cap} at once" if cap > 0 else "no limit (DIALO_MAX_LIVE_NOTETAKERS=0)")


def explain_interrupted_emails(settings: Settings) -> int:
    """Emails a stopped Dialo left half-sent get their reason on Emails (they are never retried by themselves)."""
    count = EmailLog(settings.data_dir / "dialo.db").mark_interrupted()
    if count:
        log.warning("%d email%s being sent when Dialo last stopped: %s may or may not have gone (see Emails)",
                    count, " was" if count == 1 else "s were", "it" if count == 1 else "they")
    return count
