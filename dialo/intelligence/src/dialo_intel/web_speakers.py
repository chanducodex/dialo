"""Naming a meeting's speakers from the chips on the meeting page.

Changing a name needs what changing the meeting needs (its owner, or an admin; never through the team path into
a private meeting): MeetingAccess with write. Building the router also wires the names into every transcript the
service reads, and clears a deleted meeting's names with the rest of it.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Form, Request

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.service import DialoService, is_settled
from dialo_intel.speakers_store import SpeakersStore, link_of
from dialo_intel.speakers_view import person_from_input
from dialo_intel.stats_store import StatsStore
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess

MAX_LABEL = 200
ANCHOR = "#speakers"
log = logging.getLogger("dialo.speakers")


def install(service: DialoService, store: SpeakersStore) -> None:
    """Every transcript the service reads uses these names; deleting a meeting forgets its own."""
    service.speaker_names = store
    service.forget_listeners = (*getattr(service, "forget_listeners", ()), store.forget_meeting)


def _refresh_talk(service: DialoService, talk: StatsStore, engine, meeting_id: int, source: str) -> None:
    """Keep the meeting's talk numbers under the new names. The name is saved either way: when the engine can't be
    read now, the numbers follow the next time the meeting's page is opened."""
    try:
        talk.remember(meeting_id, source, service.transcript(engine, meeting_id, settled=True)[1])
    except EngineError:
        log.warning("talk stats of meeting %s wait for its next page view: the engine didn't answer", meeting_id)


def _saved_note(service: DialoService, meeting_id: int, cleared: bool) -> str:
    done = "Speaker name removed." if cleared else "Speaker named."
    return f"{done} Re-analyse to use it in the AI notes." if service.store.get(meeting_id) is not None else done


def speakers_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess) -> APIRouter:
    router = APIRouter()
    store = SpeakersStore(settings.data_dir / "dialo.db", private_ids=access.private.private_ids)
    talk = StatsStore(settings.data_dir / "dialo.db")
    install(service, store)

    @router.post("/meetings/{meeting_id}/speakers")
    def name_speaker(request: Request, meeting_id: int, label: str = Form(""), person: str = Form(""),
                     action: str = Form("save")):
        here, label = f"/meetings/{meeting_id}", label[:MAX_LABEL]        # exactly as the transcript has it
        try:
            engine, row = access(request, meeting_id, write=True)
            service.store.remember_meetings([row])           # so later reads find the meeting's link
            source, _lines = service.transcript(engine, meeting_id, settled=is_settled(row))
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        if not label or label not in store.labels(meeting_id):
            return go(here, error="That speaker isn't in this meeting's transcript.", anchor=ANCHOR)
        cleared = action == "clear"
        if cleared:
            store.clear(meeting_id, label, link_of(row))
        else:
            chosen = person_from_input(person, accounts.users.all(), row)
            if chosen is None:
                return go(here, error="Type who this speaker is.", anchor=ANCHOR)
            store.set_name(meeting_id, label, chosen, by_user_id=current_user(request).id, link=link_of(row))
        if is_settled(row):                                  # the dashboards' talk numbers follow the new name
            _refresh_talk(service, talk, engine, meeting_id, source)
        return go(here, message=_saved_note(service, meeting_id, cleared), anchor=ANCHOR)

    return router
