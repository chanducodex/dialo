"""This week: what changed. The card at the top of the weekly digest and the dashboard.

A page shows the card at once: the kept story, or the templated sentences while the page's script asks `/week-story`
for the written one (Claude takes about half a minute, so a page never waits for it). The team's story is built
without any private meeting, whoever is looking; a person's own story is built from their own meetings only.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import APIRouter, Request

from dialo_intel import week_story as ws
from dialo_intel.accounts import Accounts
from dialo_intel.accounts_view import action_key
from dialo_intel.config import Settings
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.notes_overlay import edited_all
from dialo_intel.service import DialoService
from dialo_intel.week_story_store import WeekStoryStore
from dialo_intel.web_accounts import accounts_from
from dialo_intel.web_analytics import team_without_private
from dialo_intel.web_common import Pages, current_user
from dialo_intel.web_meeting_tools import ASK_GATE
from dialo_intel.web_meetings import MeetingAccess

log = logging.getLogger("dialo.week_story")
SHORT_SENTENCES = 2                # the dashboard's short version


@dataclass(frozen=True)
class Card:
    sentences: tuple[str, ...]
    source: str                    # ai | template
    pending: bool                  # the written story is still to come
    scope: str                     # team | mine
    short: bool

    @property
    def shown(self) -> tuple[str, ...]:
        return self.sentences[:SHORT_SENTENCES] if self.short else self.sentences

    @property
    def src(self) -> str:
        return f"/week-story?scope={self.scope}" + ("&short=1" if self.short else "")

    @property
    def digest(self) -> str:
        return "/digest?scope=team" if self.scope == "team" else "/digest"


def week_story_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                      access: MeetingAccess) -> APIRouter:
    router = APIRouter()
    store = WeekStoryStore(settings.data_dir / "dialo.db")
    fallback_followups = FollowUpStore(settings.data_dir / "dialo.db")

    def facts_for(request: Request, asked: str, now: datetime) -> tuple[ws.WeekFacts, str, int]:
        user = current_user(request)
        team = asked == "team" and user.can("team.read")
        analyses = edited_all(service, team_without_private(service, access) if team    # with people's edits
                              else service.store.all(owner_id=user.engine_user_id))
        found = accounts_from(service, accounts, settings, analyses)
        styles = getattr(service, "follow_up_styles", None) or fallback_followups
        done = styles.done_keys(action_key(m, i) for a in found for m, i in a.action_items)
        scope = "team" if team else "mine"
        return ws.week_facts(analyses, found, done, now, "the team" if team else "you"), scope, user.id

    def card(request: Request, asked: str, short: bool) -> Card:
        """What a page shows now: the kept story, or the templated one with the written one on its way."""
        now = datetime.now(timezone.utc)
        facts, scope, user_id = facts_for(request, asked, now)
        kept = ws.cached_story(store, facts, user_id, scope, now)
        story = kept or ws.templated(facts)
        return Card(story.sentences, story.source, kept is None and not facts.quiet, scope, short)

    def week_story_card(request: Request, scope: str = "mine", short: bool = False) -> Card | None:
        """For the digest and the dashboard; a page never fails because of its card."""
        try:
            return card(request, scope, bool(short))
        except Exception as error:                 # noqa: BLE001
            log.warning("the week's story card is unavailable: %s", error.__class__.__name__)
            return None

    page.templates.env.globals["week_story_card"] = week_story_card

    @router.get("/week-story")
    def week_story(request: Request, scope: str = "mine", short: int = 0):
        now = datetime.now(timezone.utc)
        facts, shown_scope, user_id = facts_for(request, scope, now)
        story = ws.cached_story(store, facts, user_id, shown_scope, now)
        if story is None:
            try:
                with ASK_GATE.turn(user_id, wait_s=0):          # Claude is busy with others: show the templated one
                    story = ws.story_for(store, service.ask_llm, facts, user_id, shown_scope, now)
            except RuntimeError:
                story = ws.templated(facts)
        return page.templates.TemplateResponse(request, "_week_story.html", {
            "story": Card(story.sentences, story.source, False, shown_scope, bool(short)), "standalone": True})

    return router
