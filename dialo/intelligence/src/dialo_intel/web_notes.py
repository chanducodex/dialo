"""Everything about a meeting's notes beyond reading them, as one router: edits and tick boxes (web_notes_edit.py),
the customer follow-up (web_followup.py), exports (web_notes_export.py) and Enhance my notes (web_notes_enhance.py)."""
from __future__ import annotations

from fastapi import APIRouter

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages
from dialo_intel.web_followup import followup_router
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_notes_edit import notes_edit_router
from dialo_intel.web_notes_enhance import notes_enhance_router
from dialo_intel.web_notes_export import notes_export_router


def notes_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                 access: MeetingAccess) -> APIRouter:
    router, edits = notes_edit_router(service, accounts, settings, page, access)
    router.include_router(followup_router(edits, settings, page))
    router.include_router(notes_export_router(edits, page))
    router.include_router(notes_enhance_router(edits, settings, page))
    return router
