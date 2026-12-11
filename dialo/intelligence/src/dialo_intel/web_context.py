"""Company context page (admins): the seller, its products, its meeting types with the sections each one's analysis
answers, and the key terms transcription listens for. Each save is a new version; analyses from then on use it and
record its number.

Also the meeting page's "Meeting type" choice: someone who may act on a meeting sets its type, and Dialo analyses it
again as that type.
"""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.company_context import (MAX_KEYTERMS, MAX_PRODUCTS, MAX_SECTIONS, MAX_TYPES, CompanyContext,
                                         ContextError, clean_context, clean_keyterms, keyterms_heard)
from dialo_intel.config import Settings
from dialo_intel.context_store import ContextStore, ensure_keyterms_file, write_keyterms
from dialo_intel.engine_client import EngineError
from dialo_intel.service import DialoService
from dialo_intel.web_accounts import accounts_from
from dialo_intel.web_common import Pages, current_user, go, require
from dialo_intel.web_meetings import LIVE_STATES, NOT_FOUND, MeetingAccess

HERE = "/settings/context"
SUGGESTED_ACCOUNTS = 20
SPARE_ROWS = 2                     # empty rows under the products and meeting types, for adding new ones


def suggested_terms(service: DialoService, accounts: Accounts, settings: Settings, access: MeetingAccess,
                    request: Request, current: CompanyContext) -> tuple[str, ...]:
    """The saved key terms, plus the company and product names and the most-met accounts this admin may see."""
    seen = access.privacy.analyses(current_user(request), service.store.all())
    busiest = sorted(accounts_from(service, accounts, settings, seen), key=lambda a: -len(a.meetings))
    names = [a.name for a in busiest[:SUGGESTED_ACCOUNTS]]
    return clean_keyterms("\n".join([*current.keyterms, current.seller, *current.product_names, *names]))


def context_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                   access: MeetingAccess) -> APIRouter:
    router = APIRouter()
    if service.company_context is None:     # the page, the analysis and the meeting page share this store
        service.company_context = ContextStore(settings.data_dir / "dialo.db")
    store: ContextStore = service.company_context
    page.templates.env.globals["company_meeting_types"] = lambda: store.current().type_names
    ensure_keyterms_file(settings.keyterms_file, store.current().keyterms)

    @router.get(HERE, response_class=HTMLResponse)
    def context_page(request: Request, suggest: str = ""):
        require(request, "users.manage")
        current = store.current()
        terms = (suggested_terms(service, accounts, settings, access, request, current) if suggest
                 else current.keyterms)
        return page(request, "context.html", context=current, keyterms=terms, suggested=bool(suggest),
                    heard=keyterms_heard(terms),
                    history=store.history(), keyterms_file=bool(settings.keyterms_file), spare=SPARE_ROWS,
                    limits={"products": MAX_PRODUCTS, "types": MAX_TYPES, "sections": MAX_SECTIONS,
                            "keyterms": MAX_KEYTERMS})

    @router.post(HERE)
    def save_context(request: Request, seller: str = Form(""), short_name: str = Form(""), about: str = Form(""),
                     product_name: list[str] = Form([]), product_line: list[str] = Form([]),
                     product_hints: list[str] = Form([]), type_name: list[str] = Form([]),
                     type_sections: list[str] = Form([]), keyterms: str = Form("")):
        actor = require(request, "users.manage")
        form = {"seller": seller, "short_name": short_name, "about": about[:2000], "product_name": product_name,
                "product_line": product_line, "product_hints": product_hints, "type_name": type_name,
                "type_sections": [s[:4000] for s in type_sections], "keyterms": keyterms[:20000]}
        try:
            saved = store.save(clean_context(form), actor.email)
        except ContextError as error:
            return go(HERE, error=str(error))
        accounts.users.log(actor.email, "company context saved", f"version {saved.version}")
        note = f"Saved as version {saved.version}. Meetings analysed from now on use it."
        if settings.keyterms_file and not write_keyterms(settings.keyterms_file, saved.keyterms):
            return go(HERE, message=note, error="The key terms couldn't be written for transcription; see the log.")
        return go(HERE, message=note)

    @router.post("/meetings/{meeting_id}/meeting-type")
    def choose_meeting_type(request: Request, meeting_id: int, meeting_type: str = Form("")):
        here = f"/meetings/{meeting_id}"
        try:
            engine, row = access(request, meeting_id, write=True)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        found = store.current().type_named(meeting_type)
        if found is None:
            return go(here, error="Pick one of the meeting types.")
        if (row.get("status") or "").lower() in LIVE_STATES:     # notes from part of a call would stick
            return go(here, error="The call is still going. Change the type once it ends.")
        if service.is_busy(meeting_id):
            return go(here, message="Already analysing this meeting. Change the type once it's done.")
        store.choose_type(meeting_id, found.name, current_user(request).email)
        service.analyze_in_background(engine, meeting_id)
        return go(here, message=f"Meeting type set to {found.name}. Analysing again: this takes about a minute.")

    return router
