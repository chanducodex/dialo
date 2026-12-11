"""Settings → Recording policy (admins): the company's default rule and ceiling, the meetings that are never recorded,
and the recording notice. Also the check every manual send makes against the policy.

A manual send (Send now, Send again, a pasted link) to a meeting the policy excludes, or to an occurrence a guest asked
not to be recorded in, is refused; an admin may send it anyway after confirming, and that override is on the audit log
(the kind of exclusion, never the meeting's title).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from dialo_intel import audit_log
from dialo_intel.consent import ConsentStore, clean_notice
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.meeting_extras_view import meeting_link
from dialo_intel.meeting_link import parse_meeting_url
from dialo_intel.policy_store import (SUGGESTED_KEYWORDS, PolicyError, PolicyStore, narrow_rules, policy_at,
                                      policy_from_form)
from dialo_intel.recording_plan import OBJECTED, POLICY_PREFIX, planned_from_row
from dialo_intel.web_common import Pages, current_user, go, require

PAGE = "/settings/recording-policy"
CHANGED_POLICY = "changed the recording policy"
CHANGED_NOTICE = "changed the recording notice"
OVERRODE = "overrode the recording policy"
GUEST_OBJECTION = "guest objection"                      # the override's kind when a guest asked not to be recorded
PASTED = "a pasted meeting link"                         # the override's target when no calendar meeting has the link
RULE_LABELS = {"all": "All meetings with a Teams, Meet or Zoom link",
               "external": "Only meetings with people from outside the company (recommended)",
               "manual": "Only the meetings each person switches on"}
NEAR_NOW = (timedelta(hours=3), timedelta(hours=24))     # a pasted link is checked against today's calendar meetings


def _policy_detail(policy) -> str:
    return (f"default {policy.default_rule}; wider rules {'allowed' if policy.allow_wider else 'not allowed'}; "
            f"{len(policy.domains)} domains, {len(policy.emails)} addresses, {len(policy.keywords)} title words; "
            f"private invites {'skipped' if policy.skip_private else 'recorded'}")


def _saved_message(moved: int | None) -> str:
    """`moved`: how many people were moved down to the default (None: the admin didn't ask for it)."""
    text = "Recording policy saved. Upcoming meetings follow it within a minute."
    if moved is None:
        return text
    return f"{text} Moved to the default: {'1 person' if moved == 1 else f'{moved} people'}."


def policy_router(service, accounts, settings, page: Pages, access, planner) -> APIRouter:
    router = APIRouter()
    data = settings.data_dir / "dialo.db"
    policies, consent = PolicyStore(data), ConsentStore.at(settings.data_dir)

    def show(request: Request, problem: str = "", status_code: int = 200):
        return page(request, "recording_policy.html", status_code=status_code, policy=policies.load(),
                    rules=RULE_LABELS, notice=consent.notice(), bot_name=settings.bot_name, problem=problem,
                    suggested=SUGGESTED_KEYWORDS, objections=consent.objections(limit=20),
                    planning=planner.enabled, default_say=consent.notice().say_for(settings.bot_name))

    @router.get(PAGE, response_class=HTMLResponse)
    def policy_page(request: Request):
        require(request, "users.manage")
        return show(request)

    @router.post(PAGE)
    def save_policy(request: Request, default_rule: str = Form(""), allow_wider: str = Form(""),
                    domains: str = Form(""), emails: str = Form(""), keywords: str = Form(""),
                    skip_private: str = Form(""), apply_now: str = Form("")):
        user = require(request, "users.manage")
        try:
            policy = policy_from_form(default_rule=default_rule, allow_wider=allow_wider, domains=domains,
                                      emails=emails, keywords=keywords, skip_private=skip_private)
        except PolicyError as error:
            return show(request, problem=str(error), status_code=400)
        policies.save(policy)
        moved = narrow_rules(planner.plans, policy.default_rule) if apply_now == "on" else None
        detail = _policy_detail(policy) + (f"; {moved} moved to it" if moved is not None else "")
        audit_log.record(accounts.users, user, CHANGED_POLICY, target="recording policy", detail=detail)
        planner.request()
        return go(PAGE, message=_saved_message(moved))

    @router.post(f"{PAGE}/notice")
    def save_notice(request: Request, notice: str = Form(""), say: str = Form(""), contact: str = Form(""),
                    disclose: str = Form("")):
        user = require(request, "users.manage")
        try:
            cleaned = clean_notice(notice, say, contact, disclose)
        except ValueError as error:
            return show(request, problem=str(error), status_code=400)
        consent.save_notice(cleaned)
        audit_log.record(accounts.users, user, CHANGED_NOTICE, target="recording notice",
                         detail=f"guest emails {'on' if cleaned.disclose and cleaned.active else 'off'}")
        return go(PAGE, message="Recording notice saved.", anchor="#notice")

    return router


# ---- the check manual sends make --------------------------------------------------------------------------------
def kept_out(data_dir, row: dict) -> tuple[str, str] | None:
    """(kind, for the audit log; reason, to show) when the company policy or a guest's objection keeps the notetaker
    out of this meeting; None when it may go."""
    item = planned_from_row(row, 0)
    found = policy_at(data_dir).exclusion(item)
    if found is not None:
        return found[0], f"{POLICY_PREFIX}: {found[1]}"
    guests = ConsentStore.at(data_dir)
    return (GUEST_OBJECTION, OBJECTED) if guests.objected(item.row_id, item.at, item.platform, item.native_id) else None


def policy_refusal(request: Request, page: Pages, settings, users, row: dict | None, *, action: str, back: str,
                   fields: dict, override: str) -> Response | None:
    """None when the notetaker may go to this meeting. Otherwise: a member is sent back with the reason; an admin
    is asked to confirm, and a confirmed override is written to the audit log."""
    if not row or row.get("id") is None:
        return None
    found = kept_out(settings.data_dir, row)
    if found is None:
        return None
    return _held(request, page, settings, users, found, int(row["id"]), action=action, back=back, fields=fields,
                 override=override)


def _held(request: Request, page: Pages, settings, users, found: tuple[str, str], meeting_id: int | None, *,
          action: str, back: str, fields: dict, override: str) -> Response | None:
    """A member is sent back with the reason; an admin is asked to confirm, and a confirmed override is written to
    the audit log (None: the admin confirmed it)."""
    kind, reason = found
    user = current_user(request)
    if not user.can("users.manage"):
        return go(back, error=f"{reason}. Ask an admin if it should be recorded.")
    if override != "1":
        return page(request, "policy_confirm.html", reason=reason, action=action, back=back,
                    fields={k: v for k, v in fields.items() if v}, bot_name=settings.bot_name)
    audit_log.record(users, user, OVERRODE, meeting_id, target="" if meeting_id is not None else PASTED, detail=kind)
    return None


def link_refusal(request: Request, page: Pages, settings, users, engine, url: str, **asked) -> Response | None:
    """`policy_refusal` for a pasted link: checked against the person's calendar meeting with that link, if any;
    with none, against guests' objections to any colleague's copy of that meeting from a little before now to later
    today (the calendar is read only while the policy excludes something or a guest has objected)."""
    guests = ConsentStore.at(settings.data_dir)
    if not policy_at(settings.data_dir).excludes_anything and not guests.has_objections():
        return None
    row = planned_row_for(engine, url)
    if row is not None:
        return policy_refusal(request, page, settings, users, row, **asked)
    if not link_objected(guests, url):
        return None
    return _held(request, page, settings, users, (GUEST_OBJECTION, OBJECTED), None, **asked)


def link_objected(guests: ConsentStore, url: str, now: datetime | None = None) -> bool:
    """A guest objected to the meeting with this link, on anyone's copy of the invite, for an occurrence starting
    around now (the same span a pasted link is matched to the person's calendar in)."""
    parsed = parse_meeting_url(url)
    if parsed is None:
        return False
    now = now or datetime.now(timezone.utc)
    return guests.objected_between(*parsed, now - NEAR_NOW[0], now + NEAR_NOW[1])


def _same_link(row: dict, url: str, parsed) -> bool:
    platform, native = str(row.get("platform") or "").lower(), str(row.get("native_meeting_id") or "")
    return (parsed is not None and (platform, native) == parsed) or meeting_link(row) == url


def planned_row_for(engine, url: str, now: datetime | None = None) -> dict | None:
    """The person's own calendar meeting with this link that is on now or later today, the soonest first."""
    now = now or datetime.now(timezone.utc)
    try:
        rows = engine.planned_meetings()
    except EngineError:
        return None
    parsed = parse_meeting_url(url)
    found = []
    for row in (r for r in rows if isinstance(r, dict) and isinstance(r.get("data") or {}, dict)):
        at = parse_time((row.get("data") or {}).get("scheduled_at") or row.get("start_time"))
        if at is not None and _same_link(row, url, parsed) and now - NEAR_NOW[0] <= at <= now + NEAR_NOW[1]:
            found.append((abs(at - now), row))
    return min(found, key=lambda pair: pair[0])[1] if found else None
