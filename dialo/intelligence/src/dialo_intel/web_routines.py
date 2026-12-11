"""Routines page: saved questions on a schedule (daily or weekly), their results, and Run now.

Each routine belongs to one person and reads only what that person may see when it runs; "the team's
meetings" needs a manager or admin. Results can be emailed to the owner once Microsoft 365 mail is set up.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.email_layout import Section, layout, plain
from dialo_intel.email_log import EmailLog
from dialo_intel.engine_client import parse_time
from dialo_intel.mailer import MailError, MailUncertain, load_mail_config, make_mailer
from dialo_intel.notify import Email
from dialo_intel.routines import (CADENCES, SCOPES, TEMPLATES, WEEKDAYS, RoutineRunner, clean_spec, next_run,
                                  schedule_text)
from dialo_intel.routines_store import RoutineStore
from dialo_intel.service import DialoService
from dialo_intel.untrusted_links import for_email
from dialo_intel.user_tz import request_zone
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_GATE
from dialo_intel.web_meetings import MeetingAccess

log = logging.getLogger("dialo.routines")
NO_ROUTINE = "That routine doesn't exist, or it isn't yours."


def routine_email(routine, run, to: str, base_url: str) -> Email:
    answer = run.answer or {}
    sources = [for_email(f'{c.get("label") or c.get("where", "")}: "{c.get("quote", "")}"')
               for c in answer.get("citations") or []]                  # Claude's words: no query strings
    sections = [Section("Answer", paragraphs=[for_email(answer.get("answer") or "")]), Section("Sources", items=sources)]
    heading, intro = routine.spec.name, f"{schedule_text(routine.spec)} · your question: {routine.spec.question}"
    button = ("Open in Dialo", f"{base_url.rstrip('/')}/routines?id={int(routine.id)}")
    return Email("routine", f"routine:{routine.id}:{run.id}", (to,), f"Dialo: {routine.spec.name}",
                 layout(heading, intro, sections, "", button), plain(heading, intro, sections, button))


def mail_delivery(settings: Settings, email_log: EmailLog | None = None, mailer=None):
    """Emails one routine result to its owner, once; None when mail isn't set up."""
    if mailer is None:
        config = load_mail_config()
        if not config.configured:
            return None
        mailer = make_mailer(config)
    sent_log = email_log or EmailLog(settings.data_dir / "dialo.db")
    base = os.environ.get("DIALO_PUBLIC_URL", "").strip() or f"http://dialo.localhost:{settings.port}"

    def deliver(user, routine, run) -> bool:
        email = routine_email(routine, run, user.email, base)
        # claimed before Microsoft is called, so no result is ever emailed twice (see email_log)
        if sent_log.reserve(email.key, email.kind, [user.email], email.subject, "routine") is not None:
            return False
        try:
            mailer.send(email, [user.email])
        except MailUncertain as error:
            sent_log.finish(email.key, False, str(error), uncertain=True)
            return False
        except MailError as error:
            sent_log.finish(email.key, False, str(error))
            return False
        sent_log.finish(email.key, True)
        return True

    return deliver


def build_runner(service: DialoService, accounts: Accounts, settings: Settings, access: MeetingAccess) -> RoutineRunner:
    return RoutineRunner(service, accounts, settings, RoutineStore(settings.data_dir / "dialo.db"), access,
                         deliver=mail_delivery(settings))


def routines_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess, runner: RoutineRunner | None = None) -> APIRouter:
    router = APIRouter(prefix="/routines")
    runner = runner or build_runner(service, accounts, settings, access)
    store = runner.store

    def spec_from(request: Request, form: dict):
        user = current_user(request)
        return clean_spec(form["name"], form["question"], form["scope"], form["account"], form["cadence"],
                          form["weekday"], form["at"], form["email"] == "on", user.can("team.read"))

    @router.get("", response_class=HTMLResponse)
    def routines_page(request: Request, id: int = 0, template: str = "", edit: int = 0):
        user = current_user(request)
        mine = store.routines(user.id)
        chosen = next((r for r in mine if r.id == id), mine[0] if mine else None)
        draft = next((t for t in TEMPLATES if t["key"] == template), None)
        return page(request, "routines.html", routines=mine, chosen=chosen,
                    runs=store.runs(user.id, chosen.id) if chosen else [], editing=store.routine(user.id, edit),
                    draft=draft, templates=TEMPLATES, scopes=SCOPES, cadences=CADENCES, weekdays=WEEKDAYS,
                    schedule_text=schedule_text, can_team=user.can("team.read"), can_email=runner.deliver is not None,
                    when=parse_time, zone_name=str(request_zone(request)))

    @router.post("")
    def create(request: Request, name: str = Form(""), question: str = Form(""), scope: str = Form("mine"),
               account: str = Form(""), cadence: str = Form("weekly"), weekday: str = Form("0"),
               at: str = Form("09:00"), email: str = Form("")):
        spec = spec_from(request, dict(name=name, question=question, scope=scope, account=account, cadence=cadence,
                                       weekday=weekday, at=at, email=email))
        if isinstance(spec, str):
            return go("/routines", error=spec)
        made = store.add(current_user(request).id, spec,
                         next_run(spec, datetime.now(timezone.utc), request_zone(request)).isoformat())
        if made is None:
            return go("/routines", error="You can have at most 20 routines.")
        return go(f"/routines/{made.id}", message=f"Saved. It runs {schedule_text(spec).lower()}.")

    @router.get("/{routine_id}", response_class=HTMLResponse)
    def show(request: Request, routine_id: int):
        return routines_page(request, id=routine_id)

    @router.post("/{routine_id}/edit")
    def edit(request: Request, routine_id: int, name: str = Form(""), question: str = Form(""),
             scope: str = Form("mine"), account: str = Form(""), cadence: str = Form("weekly"),
             weekday: str = Form("0"), at: str = Form("09:00"), email: str = Form("")):
        spec = spec_from(request, dict(name=name, question=question, scope=scope, account=account, cadence=cadence,
                                       weekday=weekday, at=at, email=email))
        if isinstance(spec, str):
            return go(f"/routines/{routine_id}", error=spec)
        if not store.update(current_user(request).id, routine_id, spec,
                            next_run(spec, datetime.now(timezone.utc), request_zone(request)).isoformat()):
            return go("/routines", error=NO_ROUTINE)
        return go(f"/routines/{routine_id}", message="Saved.")

    @router.post("/{routine_id}/toggle")
    def toggle(request: Request, routine_id: int):
        user = current_user(request)
        found = store.routine(user.id, routine_id)
        if found is None:
            return go("/routines", error=NO_ROUTINE)
        on = not found.enabled
        resume = next_run(found.spec, datetime.now(timezone.utc), request_zone(request)).isoformat() if on else None
        store.set_enabled(user.id, routine_id, on, resume)
        return go(f"/routines/{routine_id}", message="Turned on." if on else "Paused: it won't run until you turn it on.")

    @router.post("/{routine_id}/run")
    def run_now(request: Request, routine_id: int):
        user = current_user(request)
        found = store.routine(user.id, routine_id)
        if found is None:
            return go("/routines", error=NO_ROUTINE)
        try:
            with ASK_GATE.turn(user.id):
                result = runner.run(found)
        except RuntimeError:
            return go(f"/routines/{routine_id}", error=ASK_BUSY)
        return go(f"/routines/{routine_id}", **({"message": "Done: the newest result is below."} if result.ok
                                                else {"error": result.error}))

    @router.post("/{routine_id}/delete")
    def delete(request: Request, routine_id: int):
        if not store.delete(current_user(request).id, routine_id):
            return go("/routines", error=NO_ROUTINE)
        return go("/routines", message="Routine deleted, with its results.")

    return router
