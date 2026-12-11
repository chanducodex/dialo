"""A Dialo for the deal-warning and Teams tests: an admin, a manager, Sam (a rep) and Ana (another rep), and helpers
that give Sam synthetic meetings with Acme (customer guests at acme.test)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dialo_intel.alerts_hub import build_hub
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.private_store import PrivateStore
from tests.fakes import World
from tests.test_analyze import SAMPLE

ADMIN, BOSS, SAM, ANA = "admin@atlas.test", "boss@atlas.test", "sam@atlas.test", "ana@atlas.test"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
GUESTS = ({"email": "sam.ortiz@acme.test", "name": "Sam Ortiz"}, {"email": "dana@acme.test", "name": "Dana Reyes"})
FLOW = ("https://prod-27.westeurope.logic.azure.com:443/workflows/0a1b/triggers/manual/paths/invoke"
        "?api-version=2016-06-01&sv=1.0&sig=SamsSecretSig")
TEAM_FLOW = ("https://prod-11.northeurope.logic.azure.com:443/workflows/9f8e/triggers/manual/paths/invoke"
             "?api-version=2016-06-01&sv=1.0&sig=TeamSecretSig")


def make_world(tmp_path) -> World:
    w = World(tmp_path)
    admin = w.sign_in(ADMIN)[0]
    for email, role in ((BOSS, "manager"), (SAM, "member"), (ANA, "member")):
        w.accounts.invite(admin, email, role)
    return w


def person(world: World, email: str):
    return world.accounts.users.by_email(email)


def hub(world: World, **options):
    return build_hub(world.service, world.accounts, world.settings, **options)


def acme_meeting(world: World, meeting_id: int, *, days_ago: float, owner: str = SAM, next_steps=("Book the demo",),
                 sentiment=60, ended=True, title=None, guests=GUESTS, **notes) -> StoredAnalysis:
    """Save one analysed meeting with Acme, recorded by `owner`, and its invite. `notes` replace parts of the notes."""
    engine_id = person(world, owner).engine_user_id
    started = NOW - timedelta(days=days_ago)
    payload = {**SAMPLE, "next_steps": list(next_steps), "meddicc": {**SAMPLE["meddicc"], "economic_buyer": "Dana Reyes"},
               "sentiment": {"overall": "neutral", "score": sentiment, "per_speaker": []}, **notes}
    stored = StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id, owner_id=engine_id,
                           title=title or f"Acme call {meeting_id}", started_at=started,
                           ended_at=started + timedelta(minutes=30) if ended else None),
        transcript_source="whisper", analysis=Analysis.model_validate(payload),
        analyzed_at=started + timedelta(minutes=40))
    row = {"id": meeting_id, "user_id": engine_id, "platform": "teams", "native_meeting_id": str(meeting_id),
           "status": "completed", "data": {"title": stored.meeting.title,
                                           "attendees": [*guests, {"email": owner, "name": owner.split("@")[0]}]}}
    world.service.store.remember_meetings([row])
    world.service.store.save(stored)
    return stored


def make_private(world: World, meeting_id: int, owner: str = SAM) -> None:
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(
        meeting_id, private=True, owner_engine_id=person(world, owner).engine_user_id, by_user_id=person(world, owner).id)


def bell(world: World, email: str) -> list:
    return [n for n in NotificationStore(world.settings.data_dir / "dialo.db").recent(person(world, email).id)
            if n.kind == "deal_risk"]
