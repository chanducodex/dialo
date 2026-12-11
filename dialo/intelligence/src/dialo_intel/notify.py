"""Compose Dialo's emails: the post-meeting recap, the pre-meeting prep, the customer draft and the three
weekly summaries.

The recap follows the order sales teams know from Proshort (AI summary band, recommended actions, summary,
action items, prospect, use case, competitors, reactions, pain points, product, questions, risks, decision
process), and adds the lead score and next steps. Every email has an HTML body (inline styles, the Dialo
maroon) and a plain-text one; meeting text is escaped; links point at Dialo. Nothing here sends anything.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, tzinfo
from html import escape
from typing import Callable

from dialo_intel.meeting_view import stored_title
from dialo_intel.account_prep import Prep
from dialo_intel.digest import build_digest
from dialo_intel.email_layout import Frame, Section, layout, plain
from dialo_intel.meeting_templates import type_notes
from dialo_intel.models import StoredAnalysis
from dialo_intel.user_tz import as_datetime

KINDS = {"recap": "Post-meeting recap", "prep": "Pre-meeting notes", "customer": "Customer recap draft",
         "rep_weekly": "Weekly summary", "manager_weekly": "Manager digest", "leadership_weekly": "Leadership digest"}
TOP = 5
NOT_STATED = ("", "not stated", "unknown")


@dataclass(frozen=True)
class Brand:
    base_url: str
    logo_url: str = ""
    support_email: str = ""

    def url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}{path}"

    def footer(self) -> tuple[tuple[str, str], ...]:
        support = (("Questions? " + self.support_email, f"mailto:{self.support_email}"),) if self.support_email else ()
        return (*support, ("Email preferences", self.url("/emails#preferences")))


@dataclass(frozen=True)
class Email:
    kind: str
    key: str                      # what the send log uses to refuse a second copy
    to: tuple[str, ...]
    subject: str
    html: str
    text: str
    from_name: str = ""           # "Asha via Dialo": the name the email shows it is from


def _title(s: StoredAnalysis) -> str:
    return stored_title(s)


def _link(brand: Brand, s: StoredAnalysis) -> str:
    mid = s.meeting.meeting_id
    return brand.url(f"/meetings/{int(mid)}") if mid is not None else brand.base_url


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def week_of(now: datetime) -> str:
    """The ISO week of `now` as given: pass local time, so a Monday 9:00 send can't straddle two weeks."""
    year, week, _ = now.isocalendar()
    return f"{year}-W{week:02d}"


def _minutes(s: StoredAnalysis) -> str:
    start, end = s.meeting.started_at, s.meeting.ended_at
    return f"{max(1, round((end - start).total_seconds() / 60))} min" if start and end and end > start else ""


def _email(kind: str, key: str, to, subject: str, heading: str, intro: str, sections: list[Section],
           brand: Brand, button: tuple[str, str] | None = None, frame: Frame | None = None,
           from_name: str = "") -> Email:
    frame = frame or Frame(buttons=(button,) if button else (), footer=brand.footer())
    return Email(kind, key, tuple(to), subject, layout(heading, intro, sections, brand.logo_url, frame=frame),
                 plain(heading, intro, sections, frame=frame), from_name)


# ---- after a meeting --------------------------------------------------------------------------------
def _recap_sections(s: StoredAnalysis) -> list[Section]:
    a = s.analysis
    stated = a.decision_process_summary.strip()
    type_heading, type_answers = type_notes(a)       # the meeting type's own questions (Company context)
    return [
        Section("🤖 Recommended Action", chips=[(r.action, r.type) for r in a.recommended_actions], hide_empty=True),
        Section("📅 Summary", paragraphs=[a.summary]),
        Section("✅ Action Items", items=[f"{i.owner} - {i.task} - {i.due or 'no date'}" for i in a.action_items]),
        Section("🧭 Next Steps", items=a.next_steps, hide_empty=True),
        Section(f"🗂 {type_heading}", items=type_answers, hide_empty=True),
        Section("👤 Prospect Info", items=a.prospect_info, hide_empty=True),
        Section("💼 Use Case", items=a.use_case, hide_empty=True),
        Section("⚠️ Competitors Mentioned", items=[f"{c.name} -> {c.context}" if c.context else c.name
                                                  for c in a.competitors], hide_empty=True),
        Section("💬 Customer Reactions", items=a.customer_reactions, hide_empty=True),
        Section("💊 Pain Points", items=a.pain_points, hide_empty=True),
        Section("🗣 Product Discussion", items=a.product_discussion, hide_empty=True),
        Section("❓ Questions Asked", items=[f"{q.speaker}{' (seller)' if q.by_seller else ''}: {q.question}"
                                            for q in a.questions_asked], hide_empty=True),
        Section("⛔ Risks Obstacles", items=[f"{r.flag} - {r.impact}" if r.impact else r.flag for r in a.risk_flags],
                hide_empty=True),
        Section("⚙ Decision Process", paragraphs=[stated] if stated.lower() not in NOT_STATED else [],
                hide_empty=True),
    ]


def recap_email(s: StoredAnalysis, rep_name: str, to, brand: Brand, zone: tzinfo | None = None) -> Email:
    """`zone`: the reader's time zone for the meeting's date (UTC when None)."""
    a, title, link = s.analysis, _title(s), _link(brand, s)
    started = as_datetime(s.meeting.started_at)
    started = started.astimezone(zone) if started and zone else started
    meta = tuple(m for m in ((started.strftime("%d %b, %Y") if started else "", ""), (_minutes(s), ""),
                             ("View Recording and Summary", link)) if m[0])
    frame = Frame(band=f"✨ AI Summary: {title}", meta=meta,
                  highlight=f"Call Sentiment: {a.sentiment.overall.capitalize()} · Lead score {a.lead_score.score}/100",
                  buttons=(("View Recording & Summary", link),), footer=brand.footer())
    subject = f"Meeting Notes for {title}" + (f" - {started.strftime('%b %d, %Y')}" if started else "")
    return _email("recap", f"recap:{s.meeting.meeting_id}", to, subject, title, "", _recap_sections(s), brand,
                  frame=frame, from_name=f"{rep_name} via Dialo")


def customer_draft(s: StoredAnalysis) -> Email:
    """The follow-up email Claude drafted, for the rep to review and send (from HubSpot or Outlook)."""
    mail = s.analysis.follow_up_email
    body = "".join(f"<p style=\"margin:0 0 12px\">{escape(p)}</p>" for p in mail.body.split("\n\n"))
    return Email("customer", f"customer:{s.meeting.meeting_id}", (), mail.subject, body, mail.body)


# ---- before a meeting -------------------------------------------------------------------------------
def _prep_sections(brief: Prep) -> list[Section]:
    if brief.internal:
        return [Section("📝 Notes", paragraphs=["An internal meeting: no customer history to prepare from."])]
    if brief.first_meeting:
        history = Section("📌 First meeting", paragraphs=[
            "Dialo has no earlier meetings with this company yet. Start with discovery: the agenda below covers it."])
    else:
        history = Section("📝 Last meeting", paragraphs=[brief.last_summary])
    guests = [f"{g.name or g.email}" + (f" ({g.role})" if g.role else "") for g in brief.guests]
    return [
        history,
        Section("👥 Who's coming", items=guests, hide_empty=True),
        Section("✅ Open action items", items=[f"{i.owner} - {i.task}" + (f" - {i.due}" if i.due else "")
                                              for _m, i in brief.action_items], hide_empty=True),
        Section("🎯 MEDDICC gaps to fill", items=[f"{g.label}: {g.question}" for g in brief.gaps], hide_empty=True),
        Section("⛔ Risks to address", items=[r.label for r in brief.risks], hide_empty=True),
        Section("🗒 Suggested agenda", items=list(brief.agenda), hide_empty=True),
    ]


def prep_email(brief: Prep, row_id: int, when_text: str, join_url: str, to, brand: Brand, key: str,
               extra: tuple[Section, ...] = ()) -> Email:
    """`extra`: sections after the brief's own (the company's recording notice)."""
    title = brief.title
    open_in_dialo = brand.url(f"/accounts/prep/{int(row_id)}")
    buttons = ((("Join Meeting", join_url),) if join_url else ()) + (("Open in Dialo", open_in_dialo),)
    frame = Frame(band="✨ Pre-meeting Notes by Dialo",
                  meta=((when_text, ""),) + ((("Join Meeting", join_url),) if join_url else ()),
                  buttons=buttons, footer=brand.footer())
    return _email("prep", key, to, f"Your Upcoming Meeting : 📅 {title}", title, "",
                  _prep_sections(brief) + list(extra), brand, frame=frame)


# ---- the weekly emails ---------------------------------------------------------------------------------
def _meeting_rows(analyses: list[StoredAnalysis]) -> list[tuple[str, ...]]:
    return [(_title(s), f"{s.analysis.lead_score.score}", s.analysis.sentiment.overall) for s in analyses]


def _none_done(keys: list[str]) -> frozenset[str]:
    return frozenset()


def rep_weekly(analyses: list[StoredAnalysis], engine_user_id: int, name: str, to, brand: Brand,
               now: datetime, done_of: Callable[[list[str]], frozenset[str]] = _none_done) -> Email:
    """`done_of` says which action keys people ticked off (`FollowUpStore.done_keys`): those items are not open."""
    own = [s for s in analyses if s.meeting.owner_id == engine_user_id]
    digest = build_digest(own, now, done=done_of(build_digest(own, now).action_keys()))
    at_risk = [f"{_title(s)}: {', '.join(r.flag for r in s.analysis.risk_flags[:2])}" for s in digest.meetings
               if s.analysis.risk_flags]
    sections = [
        Section("Your meetings", table=(("Meeting", "Lead score", "Sentiment"), _meeting_rows(digest.meetings))),
        Section("Deals moving forward", items=[f"{_title(s)} ({s.analysis.lead_score.score})" for s in digest.hottest
                                               if s.analysis.lead_score.score >= 70]),
        Section("Deals at risk", items=at_risk[:TOP]),
        Section("Open action items", table=(("Task", "Owner", "Due"),
                                            [(i.task, i.owner, i.due or "—") for _, i in digest.action_items])),
    ]
    return _email("rep_weekly", f"weekly:rep:{engine_user_id}:{week_of(now)}", to, f"Your week in Dialo: "
                  f"{_count(digest.meeting_count, 'meeting')}", f"Your week, {name}",
                  f"{_count(digest.meeting_count, 'meeting')} recorded and analysed in the last 7 days.", sections,
                  brand, ("Open Dialo", brand.base_url))


def manager_weekly(analyses: list[StoredAnalysis], names: dict[int, str], to, brand: Brand, now: datetime) -> Email:
    digest = build_digest(analyses, now)
    per_rep: dict[str, list[StoredAnalysis]] = {}
    for s in digest.meetings:
        per_rep.setdefault(names.get(s.meeting.owner_id or -1, "Someone"), []).append(s)
    rows = [(rep, str(len(items)), str(round(sum(i.analysis.lead_score.score for i in items) / len(items))),
             f"{round(100 * sum(1 for i in items if i.analysis.next_steps) / len(items))}%",
             str(sum(len(i.analysis.action_items) for i in items))) for rep, items in sorted(per_rep.items())]
    sections = [
        Section("By rep", table=(("Rep", "Meetings", "Avg lead score", "Next step agreed", "Action items"), rows)),
        Section("Top risks", items=[f"{risk} × {count}" for risk, count in digest.top_risks]),
        Section("No next step agreed", items=[_title(s) for s in digest.meetings if not s.analysis.next_steps]),
    ]
    return _email("manager_weekly", f"weekly:manager:{week_of(now)}", to,
                  f"Team digest: {_count(digest.meeting_count, 'meeting')} this week", "Your team's week",
                  f"{_count(digest.meeting_count, 'meeting')} across the team in the last 7 days.", sections, brand,
                  ("Open the team digest", brand.url("/digest?scope=team")))


def leadership_weekly(analyses: list[StoredAnalysis], to, brand: Brand, now: datetime) -> Email:
    digest = build_digest(analyses, now)
    scores = [s.analysis.lead_score.score for s in digest.meetings]
    products = Counter(p for s in digest.meetings for p in s.analysis.products_discussed)
    competitors = Counter([c.name for s in digest.meetings for c in s.analysis.competitors]
                          + [v for s in digest.meetings for k, v in s.analysis.custom_fields.items()
                             if k in ("competitor", "competitors") and v])
    objections = Counter(r.flag.lower() for s in digest.meetings for r in s.analysis.risk_flags)
    sections = [
        Section("This week", pairs=[("Meetings", str(digest.meeting_count)),
                                    ("Average lead score", str(round(sum(scores) / len(scores))) if scores else "—"),
                                    ("Hot deals (70+)", str(sum(1 for x in scores if x >= 70)))]),
        Section("Products discussed", items=[f"{p} × {n}" for p, n in products.most_common(TOP)]),
        Section("Competitor mentions", items=[f"{c} × {n}" for c, n in competitors.most_common(TOP)]),
        Section("Objections and risks", items=[f"{o} × {n}" for o, n in objections.most_common(TOP)]),
        Section("Hottest deals", table=(("Meeting", "Lead score", "Sentiment"), _meeting_rows(digest.hottest))),
    ]
    return _email("leadership_weekly", f"weekly:leadership:{week_of(now)}", to,
                  f"Leadership digest: {_count(digest.meeting_count, 'customer meeting')}", "The week in sales",
                  "Pipeline signals from every recorded meeting in the last 7 days.", sections, brand,
                  ("Open Dialo", brand.base_url))
