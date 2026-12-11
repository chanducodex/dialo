"""Deal warnings and Teams channels on the pages.

A person saves their own Teams workflow link and chooses warning emails on Profile; an admin sets the team channel,
what Teams posts may include and how warnings work on Settings > Deal warnings and Teams. A saved link is never shown
again or logged: pages and the audit log show its label (`teams_post.channel_label`).

Warnings shown on Accounts, an account and the Dashboard are worked out from the account as the reader sees it (only
meetings they may read), so they can never reveal a meeting the reader can't open. The bell, email and Teams notices
come from the hub (`alerts_hub`), whose loop starts with the real server.
"""
from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from jinja2 import pass_context

from dialo_intel import audit_log, teams_post
from dialo_intel.accounts import Accounts
from dialo_intel.alerts_hub import EVERY_S, AlertsHub, alerts_loop, build_hub
from dialo_intel.config import Settings
from dialo_intel.deal_alert_store import AlertSettings
from dialo_intel.deal_alerts import QUIET_RANGE, RULES, account_warnings, clean_quiet_days
from dialo_intel.email_log import REFUSALS, EmailLog
from dialo_intel.service import DialoService
from dialo_intel.teams_cards import test_card
from dialo_intel.teams_post import TEAM, channel_label, clean_teams_url, personal
from dialo_intel.web_accounts import accounts_from
from dialo_intel.web_common import Pages, current_user, go, require
from dialo_intel.web_meeting_tools import visible_analyses
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.workers import start_watched

ADMIN_PAGE = "/settings/alerts"
PROFILE = "/profile"
NOT_A_LINK = ("That isn't a Teams workflow link. In Teams, add the workflow \"Post to a channel when a webhook request "
              "is received\" and paste the link it gives you.")
NO_LINK = "Save a Teams workflow link first."
TEST_GAP_S = 5.0
DASHBOARD_ROWS = 8
POSTS_SHOWN = 20
SWITCH_NAMES = ("warnings", "email", "teams_recaps", "teams_warnings", "teams_quotes", "teams_scores")
WARNING_EMAIL = "deal_risk"            # the send log's kind (and key prefix) of a deal warning email


class _Throttle:
    """One test post per person every few seconds."""

    def __init__(self) -> None:
        self._last: dict[int, float] = {}
        self._lock = threading.Lock()

    def allow(self, key: int) -> bool:
        now = time.monotonic()
        with self._lock:
            if now - self._last.get(key, -TEST_GAP_S) < TEST_GAP_S:
                return False
            self._last = {**self._last, key: now}
            return True


def _send_test(url: str, base_url: str, back: str, anchor: str):
    result = teams_post.post_card(url, test_card(base_url))
    if result.ok:
        return go(back, message="Test posted. Check the channel in Teams.", anchor=anchor)
    return go(back, error=f"The test wasn't posted: {result.message}", anchor=anchor)


def _email_again(hub: AlertsHub, accounts: Accounts, user, key: str):
    """An admin's retry of a deal warning email, through the email sender's claim (never twice)."""
    worker = hub.delivery.mail_worker
    if worker is None:
        return go(ADMIN_PAGE, error="Email isn't set up yet, so Dialo can't send it.", anchor="#posts")
    email = hub.delivery.email_for_key(key)
    if email is None:
        return go(ADMIN_PAGE, error="That email can't be rebuilt now: its warning or person is gone, the meeting is "
                                    "private, or the person can't see the warning.", anchor="#posts")
    ok, why = worker.send(email, list(email.to), user.email, key=email.key, manual=True)
    audit_log.record(accounts.users, user, "sent a deal warning email again", target=", ".join(email.to),
                     detail=WARNING_EMAIL)
    return go(ADMIN_PAGE, message="Sent again.", anchor="#posts") if ok else go(
        ADMIN_PAGE, error=why or REFUSALS["sending"], anchor="#posts")


def _options_for(hub: AlertsHub, request: Request | None) -> AlertSettings:
    """The admin's warning settings, read once per page (the Accounts list asks for them on every row)."""
    if request is None:
        return hub.settings()
    known = getattr(request.state, "alert_options", None)
    if known is None:
        known = hub.settings()
        request.state.alert_options = known
    return known


def _warnings_of(account, options: AlertSettings) -> tuple:
    if not options.warnings:
        return ()
    return account_warnings(account, datetime.now(timezone.utc), options.quiet_days)


def _register_globals(page: Pages, hub: AlertsHub, service: DialoService, accounts: Accounts, settings: Settings,
                      access: MeetingAccess) -> None:
    @pass_context
    def deal_warnings(context, account) -> tuple:
        return _warnings_of(account, _options_for(hub, context.get("request")))

    @pass_context
    def dashboard_deal_warnings(context) -> list | None:
        """(account, warnings) for the reader's accounts with warnings: high ones first, then the most warnings.
        None when warnings are switched off (the Dashboard then has no card for them). Built from the reports the
        page already read for this reader (`reports`, web_analytics.readable) when it gives them."""
        request = context.get("request")
        options = _options_for(hub, request)
        if request is None or not options.warnings:
            return None
        reports = context.get("reports")
        if reports is None:
            reports = visible_analyses(service, access, request)
        found = [(a, _warnings_of(a, options)) for a in accounts_from(service, accounts, settings, reports)]
        rows = sorted(((a, ws) for a, ws in found if ws), key=lambda pair: (-sum(w.high for w in pair[1]), -len(pair[1])))
        return rows[:DASHBOARD_ROWS]

    def teams_channel(user) -> dict:
        url = hub.channels.url(personal(user.id)) if user is not None else ""
        return {"label": channel_label(url) if url else "", "emails": hub.store.emails_wanted(user.id) if user else True,
                "emails_on": hub.settings().email}

    page.templates.env.globals.update(deal_warnings=deal_warnings, dashboard_deal_warnings=dashboard_deal_warnings,
                                      teams_channel=teams_channel,
                                      warning_tone=lambda w: {"high": "bad", "medium": "warn"}.get(w.severity, ""))


def _profile_routes(router: APIRouter, hub: AlertsHub, accounts: Accounts, settings: Settings,
                    tests: _Throttle) -> None:
    @router.post("/profile/teams")
    def save_own(request: Request, url: str = Form("")):
        user, clean = current_user(request), clean_teams_url(url)
        if clean is None:
            return go(PROFILE, error=NOT_A_LINK, anchor="#teams")
        hub.channels.save(personal(user.id), clean, user.id)
        audit_log.record(accounts.users, user, "saved a Teams channel", target="own channel", detail=channel_label(clean))
        return go(PROFILE, message="Teams channel saved. Send a test to check it.", anchor="#teams")

    @router.post("/profile/teams/remove")
    def remove_own(request: Request):
        user = current_user(request)
        if hub.channels.remove(personal(user.id)):
            audit_log.record(accounts.users, user, "removed a Teams channel", target="own channel")
        return go(PROFILE, message="Teams channel removed.", anchor="#teams")

    @router.post("/profile/teams/test")
    def test_own(request: Request):
        user = current_user(request)
        url = hub.channels.url(personal(user.id))
        if not url:
            return go(PROFILE, error=NO_LINK, anchor="#teams")
        if not tests.allow(user.id):
            return go(PROFILE, error="Wait a few seconds between tests.", anchor="#teams")
        return _send_test(url, settings.public_url, PROFILE, "#teams")

    @router.post("/profile/deal-warnings")
    def email_choice(request: Request, emails: str = Form("")):
        hub.store.set_emails_wanted(current_user(request).id, emails == "on")
        return go(PROFILE, message="Saved.", anchor="#teams")


def _admin_routes(router: APIRouter, hub: AlertsHub, accounts: Accounts, settings: Settings, page: Pages) -> None:
    email_log = EmailLog(settings.data_dir / "dialo.db")

    @router.get(ADMIN_PAGE, response_class=HTMLResponse)
    def admin_page(request: Request):
        require(request, "users.manage")
        url = hub.channels.url(TEAM)
        posts = [e for e in email_log.entries(None, limit=500) if e["kind"].startswith("teams")][:POSTS_SHOWN]
        stuck = [u for u in email_log.unsettled() if u["kind"].startswith("teams") or u["kind"] == WARNING_EMAIL]
        hidden = hub.alerts.privacy.private.private_ids()          # made private since: gone at the next evaluation
        open_now = [w for w in hub.alerts.active() if w.meeting_id not in hidden]
        return page(request, "alerts_settings.html", options=hub.settings(), team_label=channel_label(url) if url else "",
                    rules=RULES.values(), quiet_range=QUIET_RANGE, warnings=open_now, posts=posts,
                    stuck=stuck, mail_on=hub.delivery.mail_worker is not None)

    @router.post(ADMIN_PAGE)
    def save(request: Request, quiet_days: str = Form(""), warnings: str = Form(""), email: str = Form(""),
             teams_recaps: str = Form(""), teams_warnings: str = Form(""), teams_quotes: str = Form(""),
             teams_scores: str = Form("")):
        user = require(request, "users.manage")
        days = clean_quiet_days(quiet_days)
        if days is None:
            return go(ADMIN_PAGE, error=f"Choose between {QUIET_RANGE[0]} and {QUIET_RANGE[1]} days without a meeting.")
        ticked = dict(zip(SWITCH_NAMES, (warnings, email, teams_recaps, teams_warnings, teams_quotes, teams_scores)))
        chosen = replace(AlertSettings(), quiet_days=days, **{name: value == "on" for name, value in ticked.items()})
        hub.save_settings(chosen)
        on = ", ".join(name for name in SWITCH_NAMES if getattr(chosen, name)) or "all off"
        audit_log.record(accounts.users, user, "changed deal warning settings", target="deal warnings and Teams",
                         detail=f"{on}; quiet after {days} days")
        return go(ADMIN_PAGE, message="Settings saved.")


def _team_channel_routes(router: APIRouter, hub: AlertsHub, accounts: Accounts, settings: Settings,
                         tests: _Throttle) -> None:
    @router.post(f"{ADMIN_PAGE}/teams")
    def save_team(request: Request, url: str = Form("")):
        user, clean = require(request, "users.manage"), clean_teams_url(url)
        if clean is None:
            return go(ADMIN_PAGE, error=NOT_A_LINK, anchor="#team-channel")
        hub.channels.save(TEAM, clean, user.id)
        audit_log.record(accounts.users, user, "saved a Teams channel", target="team channel", detail=channel_label(clean))
        return go(ADMIN_PAGE, message="Team channel saved. Send a test to check it.", anchor="#team-channel")

    @router.post(f"{ADMIN_PAGE}/teams/remove")
    def remove_team(request: Request):
        user = require(request, "users.manage")
        if hub.channels.remove(TEAM):
            audit_log.record(accounts.users, user, "removed a Teams channel", target="team channel")
        return go(ADMIN_PAGE, message="Team channel removed.", anchor="#team-channel")

    @router.post(f"{ADMIN_PAGE}/teams/test")
    def test_team(request: Request):
        user = require(request, "users.manage")
        url = hub.channels.url(TEAM)
        if not url:
            return go(ADMIN_PAGE, error=NO_LINK, anchor="#team-channel")
        if not tests.allow(user.id):
            return go(ADMIN_PAGE, error="Wait a few seconds between tests.", anchor="#team-channel")
        return _send_test(url, settings.public_url, ADMIN_PAGE, "#team-channel")

    @router.post(f"{ADMIN_PAGE}/retry")
    def post_again(request: Request, key: str = Form("")):
        """An admin's retry of a Teams post or deal warning email whose outcome is unknown, or that Dialo gave up on."""
        user = require(request, "users.manage")
        if key.startswith(f"{WARNING_EMAIL}:"):
            return _email_again(hub, accounts, user, key[:200])
        post = hub.delivery.post_for_key(key[:200])
        if post is None:
            return go(ADMIN_PAGE, error="That post can't be rebuilt now: its meeting or channel is gone, it's private, "
                                        "or the channel's owner can't see the warning.", anchor="#posts")
        ok, why = hub.delivery.post(post, datetime.now(timezone.utc), manual=True)
        audit_log.record(accounts.users, user, "posted to Teams again", target=post.label, detail=post.kind)
        return go(ADMIN_PAGE, message="Posted again.", anchor="#posts") if ok else go(ADMIN_PAGE, error=why,
                                                                                     anchor="#posts")


def alerts_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess, hub: AlertsHub | None = None) -> APIRouter:
    hub = hub or build_hub(service, accounts, settings, privacy=access.privacy, with_mail=True)
    service.analysis_listeners = (*getattr(service, "analysis_listeners", ()), hub.alerts.after_analysis)
    service.forget_listeners = (*getattr(service, "forget_listeners", ()), hub.store.forget_meeting)
    _register_globals(page, hub, service, accounts, settings, access)

    @asynccontextmanager
    async def lifespan(app):
        """The delivery loop runs in the real server only (tests switch background work off)."""
        done = threading.Event()
        if settings.auto_analyze:
            start_watched(app, threading.Thread(target=alerts_loop, args=(hub, EVERY_S, done), daemon=True,
                                                name="dialo-alerts"))
        try:
            yield
        finally:
            done.set()

    router = APIRouter(lifespan=lifespan)
    tests = _Throttle()
    _profile_routes(router, hub, accounts, settings, tests)
    _admin_routes(router, hub, accounts, settings, page)
    _team_channel_routes(router, hub, accounts, settings, tests)
    return router
