"""Accounts: every customer company's meetings, MEDDICC coverage, risks and a prep brief.

An account is built only from meeting reports the signed-in person may read (their own, colleagues'
recordings of meetings they were in, or the team's for managers and admins), so the Accounts pages
never show more than the meetings themselves would.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from dialo_intel.accounts import Accounts
from dialo_intel.account_prep import BRIEF_QUESTION, brief_account, next_prep, prep_brief
from dialo_intel.accounts_view import (MeetingFact, action_key, action_rows, build_accounts, find_account,
                                       outside_domains, own_domains, suggested_questions, trend_chart)
from dialo_intel.ask import ask_across, citation_number, clean_question
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.log_redact import describe_error
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.service import DialoService
from dialo_intel.store import meeting_key
from dialo_intel.web_calendar import upcoming
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.user_tz import request_zone
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_FAILED, ASK_GATE, visible_analyses
from dialo_intel.web_meetings import MeetingAccess

log = logging.getLogger("dialo.web")
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
NO_ACCOUNT = "There's no account by that name among the meetings you can see."
NO_MEETING = "That meeting isn't in your calendar."
NO_ITEM = "That action item isn't on this account."
DONE_VALUES = {"1", "on", "true", "yes"}


def _own(settings: Settings, accounts: Accounts) -> frozenset[str]:
    return own_domains(settings.allowed_email_domains, [u.email for u in accounts.users.all()])


def _names(accounts: Accounts) -> dict[int, str]:
    return {u.engine_user_id: u.display_name for u in accounts.users.all()}


def _visible_accounts(service: DialoService, accounts: Accounts, settings: Settings, access: MeetingAccess,
                      request: Request):
    return accounts_from(service, accounts, settings, visible_analyses(service, access, request))


def accounts_from(service: DialoService, accounts: Accounts, settings: Settings, analyses: list,
                  now: datetime | None = None) -> list:
    """The customer accounts in these meeting reports, which the caller has already limited to what the person
    may read (see `visible_analyses`), as they stand at `now` (the present when None)."""
    rows = service.store.meeting_rows(s.meeting.meeting_id for s in analyses)
    deals = service.store.deal_ids(analyses)
    facts = [MeetingFact(stored=s, row=rows.get(s.meeting.meeting_id), deal_id=deals.get(meeting_key(s)))
             for s in analyses]
    colleagues = tuple(u.display_name for u in accounts.users.all())     # their voices aren't the prospect's
    return build_accounts(facts, _own(settings, accounts), _names(accounts), colleagues, now=now)


def _history(service: DialoService, user_id: int, domain: str, meeting_ids: set[int]) -> list[dict]:
    """This person's earlier questions about the account, minus any citing a meeting they can't see now."""
    asked = service.store.questions(user_id, f"account:{domain}", limit=5)
    return [q for q in asked if set(q["answer"].get("cites") or []) <= meeting_ids]


def accounts_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess) -> APIRouter:
    router = APIRouter(prefix="/accounts")
    if service.follow_up_styles is None:      # built without one (tests): the follow-up templates share this store
        service.follow_up_styles = FollowUpStore(settings.data_dir / "dialo.db")
    styles: FollowUpStore = service.follow_up_styles
    # Coming up asks whether a planned meeting has customers on it, to offer the prep brief
    page.templates.env.globals["outside_guests"] = lambda row: bool(outside_domains(row, _own(settings, accounts)))

    def not_found(request: Request, problem: str):
        return page(request, "error.html", status_code=404, problem=problem)

    @router.get("", response_class=HTMLResponse)
    def account_list(request: Request, q: str = ""):
        q = " ".join(q.split())[:100]
        found = _visible_accounts(service, accounts, settings, access, request)
        shown = [a for a in found if all(w in f"{a.name} {a.domain}".lower() for w in q.lower().split())]
        return page(request, "accounts.html", accounts=shown, total=len(found), q=q)

    @router.get("/prep/{row_id}", response_class=HTMLResponse)
    def prep(request: Request, row_id: int):
        try:
            row = access.own(request).meeting(row_id)
        except EngineError as error:
            if error.refused:
                return not_found(request, NO_MEETING)
            return page(request, "error.html", status_code=502, problem=str(error))
        found = _visible_accounts(service, accounts, settings, access, request)
        return page(request, "prep.html", brief=prep_brief(row, found, _own(settings, accounts)), row_id=row_id)

    def in_place(request: Request) -> bool:
        """The account page's script asks for an answer to show on the page; anything else gets a redirect."""
        return request.headers.get("x-requested-with") == "fetch"

    def visible(request: Request, domain: str):
        domain = domain.strip().lower()
        if not DOMAIN.fullmatch(domain):
            return domain, None
        return domain, find_account(_visible_accounts(service, accounts, settings, access, request), domain)

    def prep_for(request: Request, domain: str):
        """The prep brief for the next customer call with this company, if one is on the calendar."""
        try:
            planned = access.own(request).planned_meetings()
        except EngineError:
            return None
        return next_prep(upcoming(planned, datetime.now(timezone.utc)), domain, _own(settings, accounts))

    @router.get("/{domain}", response_class=HTMLResponse)
    def account(request: Request, domain: str):
        domain, found = visible(request, domain)
        if found is None:
            return not_found(request, NO_ACCOUNT)
        ids = {m.meeting_id for m in found.meetings if m.meeting_id is not None}
        done = styles.done_keys(action_key(m, i) for m, i in found.action_items)
        return page(request, "account.html", a=found, history=_history(service, current_user(request).id, domain, ids),
                    chart=trend_chart(found.trend), suggestions=suggested_questions(found), prep=prep_for(request, domain),
                    action_rows=action_rows(found, done, datetime.now(request_zone(request)).date(),
                                            zone=request_zone(request)))

    @router.post("/{domain}/ask")
    def ask(request: Request, domain: str, question: str = Form("")):
        domain = domain.strip().lower()
        here = f"/accounts/{domain}" if DOMAIN.fullmatch(domain) else "/accounts"
        asked = clean_question(question)
        if asked is None:
            return go(here, error="Type a question first.", anchor="#ask")
        found = (find_account(_visible_accounts(service, accounts, settings, access, request), domain)
                 if DOMAIN.fullmatch(domain) else None)
        if found is None:
            return go("/accounts", error=NO_ACCOUNT)
        user = current_user(request)
        try:
            with ASK_GATE.turn(user.id):
                answer, links = ask_across(service.ask_llm, asked, [m.stored for m in found.meetings])
        except (RuntimeError, ValueError) as error:
            log.warning("Dialo AI about an account failed: %s", describe_error(error))
            return go(here, error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED, anchor="#ask")
        cited = [links.get(n) for n in (citation_number(c.where) for c in answer.citations)]
        service.store.save_question(user.id, f"account:{domain}", asked,
                                    {**answer.model_dump(), "meeting_ids": cited, "cites": sorted({i for i in cited if i})})
        return go(here, anchor="#ask")

    @router.post("/{domain}/brief")
    def brief(request: Request, domain: str):
        """Brief me: a pre-call brief from the account's reports. In place (the page's script) it answers with the
        brief as an HTML fragment, or one plain-text line when it can't; without script it is saved with the
        questions asked and the page reloads."""
        domain, found = visible(request, domain)
        here = f"/accounts/{domain}" if found else "/accounts"
        if found is None:
            return PlainTextResponse(NO_ACCOUNT, status_code=404) if in_place(request) else go("/accounts", error=NO_ACCOUNT)
        user = current_user(request)
        done = styles.done_keys(action_key(m, i) for m, i in found.action_items)
        try:
            with ASK_GATE.turn(user.id):
                answer, links = brief_account(service.ask_llm, found, done)
        except (RuntimeError, ValueError) as error:
            log.warning("Dialo AI brief for an account failed: %s", describe_error(error))
            busy = str(error) == ASK_BUSY
            if in_place(request):
                return PlainTextResponse(ASK_BUSY if busy else ASK_FAILED, status_code=429 if busy else 502)
            return go(here, error=ASK_BUSY if busy else ASK_FAILED)
        cited = [links.get(n) for n in (citation_number(c.where) for c in answer.citations)]
        if in_place(request):
            return page.templates.TemplateResponse(request, "_account_brief.html", {
                "brief": answer, "ids": cited, "meetings": len(found.meetings)})
        service.store.save_question(user.id, f"account:{domain}", BRIEF_QUESTION,
                                    {**answer.model_dump(), "meeting_ids": cited, "cites": sorted({i for i in cited if i})})
        return go(here, anchor="#ask")

    @router.post("/{domain}/actions/{key}/done")
    def mark_done(request: Request, domain: str, key: str, done: str = Form("")):
        domain, found = visible(request, domain)
        items = {action_key(m, i) for m, i in found.action_items} if found else set()
        if key not in items:
            return PlainTextResponse(NO_ITEM, status_code=404) if in_place(request) else go(
                f"/accounts/{domain}" if found else "/accounts", error=NO_ITEM if found else NO_ACCOUNT)
        finished = done.strip().lower() in DONE_VALUES
        styles.set_done(key, current_user(request).id, finished)
        if in_place(request):
            return JSONResponse({"done": finished})
        return go(f"/accounts/{domain}", anchor="#actions")

    return router
