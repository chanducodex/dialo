"""What a person reads when the meeting service, the account service or Dialo AI fails: one plain sentence with a
next step.

The meeting service's errors (EngineError) and the account service's (EngineAdminError) carry these sentences as their
message, so every page that shows an error shows plain words. The technical detail (status, endpoint, exception
class) goes to the log, and rides on an EngineError as `detail`: analysis failures keep that detail in
analysis_attempts, where System health reads it; the meeting page shows `analysis_failure` instead.
"""
from __future__ import annotations

ENGINE_DOWN = "Dialo can't reach its meeting service right now. Try again in a minute; if it keeps happening, tell your admin."
ENGINE_TROUBLE = ("Dialo's meeting service had a problem. Try again in a minute; if it keeps happening, ask an admin "
                  "to check System health.")
ENGINE_SIGNED_OUT = ("Dialo couldn't open your meetings with your account's access. Sign out and in again; if it keeps "
                     "happening, tell your admin.")
ENGINE_NOT_YOURS = "Dialo couldn't find that, or it isn't yours."
ENGINE_REFUSED = "Dialo's meeting service couldn't do that. Check what you entered and try again."

SEND_TROUBLE = ("Dialo couldn't start the notetaker. Try again in a minute; if it keeps failing, ask an admin to check "
                "System health.")
AT_LIMIT = "You're at your limit of notetakers in calls. Stop one or wait for a call to end."
ALREADY_THERE = "A Dialo notetaker is already in that meeting."
BAD_LINK = "Dialo couldn't read that meeting link. Copy the whole join link from the invite and try again."
NOT_SENT = "The notetaker couldn't be sent. Check the meeting link and try again."
ALREADY_LEFT = "The notetaker had already left the meeting."
NOT_STOPPED = ("The notetaker couldn't be stopped. Try again in a minute; if it stays, remove it from the meeting's "
               "participants.")

ACCOUNTS_DOWN = ("Dialo can't reach its account service right now. Try again in a minute; if it keeps happening, tell "
                 "your admin.")
ACCOUNTS_KEY_REFUSED = "Dialo's account service refused the admin key, so Dialo can't set up access. Tell your admin."

AI_OUTAGE = ("Dialo AI or the meeting service didn't answer in time. Dialo tries again on its own in a few minutes, "
             "or you can try again now.")                   # an outage of either (analysis_attempts.OUTAGE)
AI_FAILED = "Dialo AI couldn't write notes for this meeting. Try again; if it fails again, your admin can see why in System health."


def engine_status(status: int) -> str:
    """A read or change the meeting service answered with an error status."""
    if status >= 500:
        return ENGINE_TROUBLE
    if status == 401:
        return ENGINE_SIGNED_OUT
    if status in (403, 404):
        return ENGINE_NOT_YOURS
    return ENGINE_REFUSED


def send_refused(status: int) -> str:
    """Sending the notetaker was refused."""
    if status >= 500:
        return SEND_TROUBLE
    return {403: AT_LIMIT, 409: ALREADY_THERE, 422: BAD_LINK}.get(status, NOT_SENT)


def stop_refused(status: int) -> str:
    return ALREADY_LEFT if status == 404 else NOT_STOPPED


def accounts_failed(what: str, unreadable: bool = False) -> str:
    """The account service (accounts and keys, behind sign-in and the Users page) failed to `what`."""
    how = "gave an unreadable answer when asked to" if unreadable else "couldn't"
    return (f"Dialo's account service {how} {what}. Try again in a minute; if it keeps happening, tell your admin.")


def notetaker_limit(running: int | None) -> str:
    """The limit refusal, with how many notetakers the person has in calls when that is known."""
    if not running:
        return AT_LIMIT
    return f"You already have {running} notetaker{'' if running == 1 else 's'} in calls. Stop one or wait for a call to end."


def for_send(error, engine, timeout_s: float = 2.0) -> str:
    """What to tell someone whose notetaker wasn't sent: at the limit, how many of theirs are in calls now."""
    if getattr(error, "status", None) != 403:
        return str(error)
    try:
        rows = engine.running_bots(timeout=timeout_s)
    except Exception:                       # the count is a courtesy: the refusal stands without it
        return AT_LIMIT
    running = sum(1 for row in rows or [] if isinstance(row, dict)
                  and str(row.get("status") or "").lower() not in ("completed", "failed"))
    return notetaker_limit(running)


def analysis_failure(service, meeting_id: int) -> str:
    """Why this meeting has no fresh notes, for the meeting page ('' when its last analysis didn't fail)."""
    from dialo_intel.analysis_attempts import OUTAGE      # local: analysis_attempts imports engine_client, which imports this

    if not service.last_error.get(meeting_id, ""):
        return ""
    attempts = getattr(service, "attempts", None)
    found = attempts.get(int(meeting_id)) if attempts is not None else None
    return AI_OUTAGE if found is not None and found.kind == OUTAGE else AI_FAILED
