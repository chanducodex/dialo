"""Emails: the post-meeting recap, the pre-meeting notes and the weekly summaries, previewed and sent;
and each person's follow-up email template.

Everyone can preview their own recaps and weekly summary, and choose what they receive. Admins see every
recap, the manager and leadership digests, turn automatic sending on or off, and can send any email to
themselves as a test. Nothing is sent unless a mail transport (Microsoft Graph or Gmail) is set up (see `mailer`).
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.email_log import AUDIENCES, PREP_HOURS, REFUSALS, EmailLog
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.followup_store import TONES, FollowUpStore, StyleError, clean_style
from dialo_intel.email_worker import EmailWorker, worker_loop
from dialo_intel.mailer import load_mail_config, valid_address
from dialo_intel.mailer import make_mailer as transport_mailer
from dialo_intel.models import StoredAnalysis
from dialo_intel.notes_overlay import edited, edited_all
from dialo_intel.notify import KINDS, Brand, Email, customer_draft, leadership_weekly, manager_weekly, rep_weekly
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user, go, require
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.workers import start_watched

RECENT = timedelta(days=14)
PREP_AHEAD = timedelta(days=7)
WORKER_EVERY_S = 120
WEEKLY = {"rep": None, "manager": "team.read", "leadership": "users.manage"}   # kind -> permission needed
NOT_FOUND = "That email doesn't exist, or it isn't yours."
BORROWED = ("These credentials belong to another app. Use a dedicated Entra app with only Mail.Send, limited to "
            "Dialo's mailbox by an application access policy.")
_GUARD = threading.Lock()
_RUNNING: set[str] = set()        # one automatic sender per process, however many apps are built


def _claim_sender() -> bool:
    with _GUARD:
        if _RUNNING:
            return False
        _RUNNING.add("sender")
        return True


def _release_sender() -> None:
    with _GUARD:
        _RUNNING.clear()


def _number(ref: str) -> bool:
    return ref.isascii() and ref.isdigit()


def make_mailer(config):
    return transport_mailer(config)


def notify_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess) -> APIRouter:
    email_log = EmailLog(settings.data_dir / "dialo.db")
    config = load_mail_config()
    support = os.environ.get("DIALO_SUPPORT_EMAIL", "").strip()
    brand = Brand(os.environ.get("DIALO_PUBLIC_URL", "").strip() or f"http://dialo.localhost:{settings.port}",
                  config.logo_url, support if valid_address(support) else "")
    mailer = make_mailer(config) if config.configured else None
    if service.follow_up_styles is None:      # built without one (tests): the page and the analysis share this
        service.follow_up_styles = FollowUpStore(settings.data_dir / "dialo.db")
    styles: FollowUpStore = service.follow_up_styles
    worker = EmailWorker(service, accounts, settings, email_log, mailer, brand)

    @asynccontextmanager
    async def lifespan(_app):
        """Automatic sending runs while the app serves: one sender per process (and, through the
        database lease, one across processes)."""
        done = threading.Event()
        running = mailer is not None and _claim_sender()
        if running:
            start_watched(_app, threading.Thread(target=worker_loop, args=(worker, WORKER_EVERY_S, done), daemon=True,
                                                 name="dialo-emails"))      # joined with Dialo's workers at shutdown
        try:
            yield
        finally:
            done.set()
            if running:
                worker.stop()
                _release_sender()

    router = APIRouter(prefix="/emails", lifespan=lifespan)

    def stored_for(request: Request, meeting_id: int) -> StoredAnalysis | None:
        user, stored = current_user(request), service.store.get(meeting_id)
        mine = stored is not None and stored.meeting.owner_id == user.engine_user_id
        if stored is None or not (mine or user.can("users.manage")):
            return None
        return None if access.privacy.hides(user, meeting_id, stored.meeting.owner_id) else stored

    def weekly_email(request: Request, kind: str) -> Email | None:
        user = current_user(request)
        if kind not in WEEKLY or (WEEKLY[kind] and not user.can(WEEKLY[kind])):
            return None
        now = datetime.now(timezone.utc).astimezone(worker.zone_of(user))         # the reader's own week
        analyses = edited_all(service, access.privacy.analyses(user, service.store.all()))     # with people's edits
        if kind == "rep":
            return rep_weekly(analyses, user.engine_user_id, user.display_name, (user.email,), brand, now,
                              styles.done_keys)
        if kind == "manager":
            names = {u.engine_user_id: u.display_name for u in accounts.users.all()}
            return manager_weekly(analyses, names, (user.email,), brand, now)
        return leadership_weekly(analyses, (user.email,), brand, now)

    def prep_for(request: Request, ref: str) -> Email | None:
        """The notes before one of this person's own upcoming meetings."""
        user = current_user(request)
        try:
            row = accounts.engine_for(user).meeting(int(ref))
        except EngineError:
            return None
        if (row.get("status") or "").lower() not in ("scheduled", "idle"):
            return None
        return worker.prep.email(user, row, "preview")

    def email_for(request: Request, kind: str, ref: str) -> Email | None:
        if kind == "prep":
            return prep_for(request, ref) if _number(ref) else None
        if kind in ("recap", "customer"):
            stored = stored_for(request, int(ref)) if _number(ref) else None
            if stored is None:
                return None
            if kind == "customer":
                return customer_draft(edited(service, stored))        # the draft as the rep edited it
            return worker.recap(stored, email_log.settings()["recap_audience"])
        return weekly_email(request, ref) if kind == "weekly" else None

    @router.get("", response_class=HTMLResponse)
    def emails(request: Request):
        user = current_user(request)
        admin = user.can("users.manage")
        since = datetime.now(timezone.utc) - RECENT
        recent = [s for s in access.privacy.analyses(user, service.store.all(None if admin else user.engine_user_id))
                  if s.analyzed_at >= since]
        recaps = [{"stored": s, "sent": email_log.already_sent(f"recap:{s.meeting.meeting_id}")} for s in recent]
        weekly = [k for k, need in WEEKLY.items() if need is None or user.can(need)]
        return page(request, "emails.html", recaps=recaps, weekly=weekly, configured=config.configured,
                    preps=upcoming_preps(user), style=styles.get(user.engine_user_id), tones=TONES,
                    prep_hours=PREP_HOURS,
                    borrowed=BORROWED if config.borrowed and admin else "",
                    unsettled=email_log.unsettled() if admin else [],
                    sender=config.sender_label if config.configured else "", provider=config.provider,
                    transport=config.transport, admin=admin, settings=email_log.settings(),
                    audiences=AUDIENCES, prefs=email_log.preferences(user.id),
                    log=email_log.entries(None if admin else user.email, limit=30))

    def upcoming_preps(user) -> list[dict]:
        now, out = datetime.now(timezone.utc), []
        for row in worker.prep.upcoming(user):
            at = parse_time((row.get("data") or {}).get("scheduled_at"))
            if at is None or not now <= at <= now + PREP_AHEAD or worker.prep.brief(user, row).internal:
                continue
            out.append({"id": row["id"], "title": (row.get("data") or {}).get("title") or "Upcoming meeting", "at": at})
        return sorted(out, key=lambda r: r["at"])[:8]

    @router.get("/{kind}/{ref}", response_class=HTMLResponse)
    def preview(request: Request, kind: str, ref: str):
        email = email_for(request, kind, ref)
        if email is None:
            return page(request, "error.html", status_code=404, problem=NOT_FOUND)
        # The page's own title is the H1: the email's title is an H2 here (its inline style keeps the size), and stays an H1 in the mail
        body = (email.html or "").replace("<h1", "<h2").replace("</h1>", "</h2>")
        return page(request, "email_preview.html", email=email, body=body, kind=kind, ref=ref, label=KINDS[email.kind],
                    configured=config.configured, admin=current_user(request).can("users.manage"))

    @router.post("/test")
    def send_test(request: Request, kind: str = Form(""), ref: str = Form("")):
        user = require(request, "users.manage")
        back = f"/emails/{kind}/{ref}" if kind in ("recap", "prep", "customer", "weekly") and ref.isascii() and ref.isalnum() \
            else "/emails"
        if mailer is None:
            return go(back, error="Email isn't set up yet, so Dialo can only preview. See Emails for what's needed.")
        email = email_for(request, kind, ref)
        if email is None:
            return go("/emails", error=NOT_FOUND)
        key = f"test:{email.key}:{user.id}:{time.time_ns()}"       # every test is its own send
        ok, error = worker.send(email, [user.email], user.email, key=key)
        return go(back, message="Test sent to your own inbox.") if ok else go(back, error=error)

    @router.post("/retry")
    def retry(request: Request, key: str = Form("")):
        """An admin's retry of an email whose outcome is unknown, or that Dialo gave up on."""
        user = require(request, "users.manage")
        if key.startswith(("teams:", "deal_risk:")):      # Teams posts and deal warning emails retry on their own page
            return go("/settings/alerts", message="Post or send it again from this page.", anchor="#posts")
        if mailer is None:
            return go("/emails", error="Email isn't set up yet, so Dialo can only preview.")
        email = worker.email_for_key(key[:200])
        if email is None or not email.to:
            return go("/emails", error="That email can't be rebuilt now (a weekly email from an earlier week?).")
        ok, error = worker.send(email, list(email.to), user.email, key=email.key, manual=True)
        return go("/emails", message="Sent again.") if ok else go("/emails", error=error or REFUSALS["sending"])

    @router.post("/settings")
    def save_settings(request: Request, auto_recaps: str = Form(""), recap_audience: str = Form("rep"),
                      auto_weekly: str = Form(""), auto_prep: str = Form(""), prep_hours: str = Form("24"),
                      prep_half_hour: str = Form("")):
        user = require(request, "users.manage")
        if recap_audience not in AUDIENCES:
            return go("/emails", error="Choose who gets the recap.")
        hours = int(prep_hours) if _number(prep_hours) else 0
        if hours not in PREP_HOURS:
            return go("/emails", error="Choose when the pre-meeting notes go out.")
        email_log.save_settings(auto_recaps=auto_recaps == "on", recap_audience=recap_audience,
                                auto_weekly=auto_weekly == "on", auto_prep=auto_prep == "on", prep_hours=hours,
                                prep_half_hour=prep_half_hour == "on")
        accounts.users.log(user.email, "email settings", "automatic emails",
                           f"recaps {'on' if auto_recaps == 'on' else 'off'}, weekly {'on' if auto_weekly == 'on' else 'off'}")
        note = "" if config.configured else " Nothing is sent until email is set up."
        return go("/emails", message=f"Email settings saved.{note}")

    @router.post("/preferences")
    def save_preferences(request: Request, recaps: str = Form(""), weekly: str = Form(""), prep: str = Form("")):
        user = current_user(request)
        email_log.save_preferences(user.id, recaps=recaps == "on", weekly=weekly == "on", prep=prep == "on")
        return go("/emails", message="Your email choices are saved.", anchor="#preferences")

    @router.post("/style")
    def save_style(request: Request, tone: str = Form("warm"), greeting: str = Form(""), sign_off: str = Form(""),
                   next_steps: str = Form(""), calendar_url: str = Form(""), extra: str = Form(""),
                   action: str = Form("save")):
        """Each person's follow-up email template: Claude drafts their customer follow-ups in it."""
        user = current_user(request)
        if action == "clear":
            styles.clear(user.engine_user_id)
            return go("/emails", message="Your follow-up template is cleared.", anchor="#style")
        try:
            style = clean_style({"tone": tone, "greeting": greeting, "sign_off": sign_off, "next_steps": next_steps,
                                 "calendar_url": calendar_url, "extra": extra})
        except StyleError as error:
            return go("/emails", error=str(error), anchor="#style")
        styles.save(user.engine_user_id, style)
        return go("/emails", message="Saved. Your next meetings' follow-up drafts use this template.", anchor="#style")

    return router
