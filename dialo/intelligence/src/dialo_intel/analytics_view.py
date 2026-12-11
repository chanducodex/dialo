"""Leadership and rep analytics, worked out from stored meeting reports and cached talk statistics.

Everything here is pure: the web layer reads the stores, calls these functions and renders the result.
A rep is a Dialo account; their meetings are the reports whose engine owner is that account.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from dialo_intel.models import Analysis, StoredAnalysis
from dialo_intel.stats_store import CachedStats

WINDOWS = (7, 30, 90)
DEFAULT_WINDOW = 30
DIMENSIONS = (("budget", "Budget"), ("authority", "Authority"), ("need", "Need"), ("timeline", "Timeline"),
              ("champion", "Champion"), ("process", "Decision process"), ("competition", "Competition"))
SORTS = ("score", "meetings", "meddicc", "positive", "talk", "questions", "monologue", "followups")
METRICS = ("all", "external", "positive", "at_risk", "followup")
PLACEHOLDERS = {"", "none", "n/a", "na", "-", "—", "tbd", "unclear", "unknown"}
NAME_NOISE = {"guest", "external", "unverified", "admin", "the", "and", "mr", "mrs", "ms", "dr"}
TREND_STEP = 3                   # points of average lead score before the arrow moves


@dataclass(frozen=True)
class Filters:
    days: int = DEFAULT_WINDOW
    rep: int | None = None       # Dialo user id
    product: str = ""
    meeting_type: str = ""


@dataclass(frozen=True)
class Rep:
    user_id: int
    engine_user_id: int
    name: str
    tokens: frozenset[str]


@dataclass(frozen=True)
class RepRow:
    user_id: int
    name: str
    meetings: int
    avg_score: int
    meddicc_pct: int
    positive_pct: int
    neutral_pct: int
    negative_pct: int
    talk_share: int | None
    questions_per_call: float | None
    longest_ms: int | None
    followups: int
    trend: str | None            # "up", "down", "flat", or None with no earlier period
    score_delta: int | None


@dataclass(frozen=True)
class Kpi:
    key: str
    label: str
    value: float | int | None
    delta: float | int | None
    unit: str
    metric: str                  # the click-through filter for the meetings behind it


@dataclass(frozen=True)
class WeekPoint:
    start: datetime
    meetings: int
    avg_score: int | None


@dataclass(frozen=True)
class Bar:
    x: float
    y: float
    w: float
    h: float
    label: str
    value: float


@dataclass(frozen=True)
class Dot:
    x: float
    y: float
    value: int
    when: datetime


@dataclass(frozen=True)
class LineChart:
    path: str
    dots: tuple[Dot, ...]


# ---- reading one report ---------------------------------------------------------------------------
def known(text: str | None) -> bool:
    value = (text or "").strip().lower()
    # "No competing vendor was named" is the model saying it doesn't know, not an answer
    return value not in PLACEHOLDERS and not value.startswith(("not ", "unknown", "no ", "none "))


def dimensions(analysis: Analysis) -> dict[str, bool]:
    bant, meddicc = analysis.bant, analysis.meddicc
    return {"budget": known(bant.budget), "authority": known(bant.authority) or known(meddicc.economic_buyer),
            "need": known(bant.need) or known(meddicc.identify_pain), "timeline": known(bant.timeline),
            "champion": known(meddicc.champion),
            "process": known(meddicc.decision_process) or known(meddicc.decision_criteria),
            "competition": known(meddicc.competition)}


def meddicc_share(analysis: Analysis) -> float:
    fields = analysis.meddicc.model_dump().values()
    return sum(1 for value in fields if known(value)) / 7


def when(stored: StoredAnalysis) -> datetime:
    return stored.meeting.started_at or stored.analyzed_at


def is_external(stored: StoredAnalysis) -> bool:
    return stored.analysis.meeting_type.strip().lower() != "internal"


def at_risk(stored: StoredAnalysis) -> bool:
    a = stored.analysis
    return bool(a.risk_flags) and (a.lead_score.score < 50 or a.sentiment.overall.lower() == "negative")


def drafted_followup(stored: StoredAnalysis) -> bool:
    return bool(stored.analysis.follow_up_email.body.strip())


def matches_metric(stored: StoredAnalysis, metric: str) -> bool:
    checks = {"external": is_external, "at_risk": at_risk, "followup": drafted_followup,
              "positive": lambda s: s.analysis.sentiment.overall.lower() == "positive"}
    check = checks.get(metric)
    return True if check is None else check(stored)


def _same_label(text: str, label: str) -> bool:
    return " ".join(text.split()).lower() == " ".join(label.split()).lower()


def matches_label(stored: StoredAnalysis, risk: str = "", competitor: str = "") -> bool:
    """Whether a report names this risk and this competitor (each as the Dashboard's pills count them; '' = any)."""
    a = stored.analysis
    named_risk = not risk or any(_same_label(f.flag, risk) for f in a.risk_flags)
    named_rival = not competitor or _same_label(a.meddicc.competition, competitor)     # as `competitors` counts
    return named_risk and named_rival


# ---- choosing the reports ---------------------------------------------------------------------------
def parse_filters(days: str, rep: str, product: str, meeting_type: str) -> Filters:
    window = int(days) if days.isdigit() and int(days) in WINDOWS else DEFAULT_WINDOW
    return Filters(window, int(rep) if rep.isdigit() else None, product.strip()[:60], meeting_type.strip()[:40])


def owner_rep(stored: StoredAnalysis, reps: list[Rep]) -> Rep | None:
    return next((r for r in reps if r.engine_user_id == stored.meeting.owner_id), None)


def _keep(stored: StoredAnalysis, filters: Filters, reps: list[Rep]) -> bool:
    if filters.rep is not None and getattr(owner_rep(stored, reps), "user_id", None) != filters.rep:
        return False
    if filters.product and filters.product.lower() not in {p.lower() for p in stored.analysis.products_discussed}:
        return False
    return not filters.meeting_type or stored.analysis.meeting_type.lower() == filters.meeting_type.lower()


def select(analyses: list[StoredAnalysis], filters: Filters, reps: list[Rep],
           now: datetime) -> tuple[list[StoredAnalysis], list[StoredAnalysis]]:
    """(this period, the period before it), newest first, after the filters."""
    span = timedelta(days=filters.days)
    kept = sorted((s for s in analyses if _keep(s, filters, reps)), key=when, reverse=True)
    return ([s for s in kept if now - span <= when(s) <= now],
            [s for s in kept if now - 2 * span <= when(s) < now - span])


# ---- matching a rep to their voice in the transcript ---------------------------------------------------
def _tokens(text: str) -> frozenset[str]:
    return frozenset(t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) >= 2 and t not in NAME_NOISE)


def rep_tokens(name: str | None, email: str) -> frozenset[str]:
    return _tokens(name or "") | _tokens(email.split("@")[0])


def speaker_for(tokens: frozenset[str], speakers) -> str | None:
    """The one speaker who is this rep: two shared name parts, or the very same name. Else None."""
    if not tokens:
        return None
    found = {name for name in speakers
             if len(tokens & _tokens(name)) >= 2 or (_tokens(name) and _tokens(name) == tokens)}
    return next(iter(found)) if len(found) == 1 else None


def rep_speaker(rep: Rep, names: list[str], linked: dict[int, str] | None = None) -> str | None:
    """Which of a meeting's speakers is this rep: the one named as them on the meeting page (`linked`: Dialo user
    id -> the name shown), else the one whose name matches theirs and isn't named as someone else."""
    linked = linked or {}
    if linked.get(rep.user_id) in names:
        return linked[rep.user_id]
    others = {name for user_id, name in linked.items() if user_id != rep.user_id}
    return speaker_for(rep.tokens, [n for n in names if n not in others])


def _talk(rep: Rep, mine: list[StoredAnalysis], stats: dict[int, CachedStats],
          linked: dict[int, dict[int, str]] | None = None):
    facts = []
    for stored in mine:
        cached = stats.get(stored.meeting.meeting_id)
        name = (rep_speaker(rep, [s.name for s in cached.speakers], (linked or {}).get(stored.meeting.meeting_id))
                if cached else None)
        if name is not None:
            facts.append(next(s for s in cached.speakers if s.name == name))
    if not facts:
        return None, None, None
    return (round(sum(f.share for f in facts) / len(facts)), round(sum(f.questions for f in facts) / len(facts), 1),
            max(f.longest_ms for f in facts))


# ---- the leaderboard and the tiles -------------------------------------------------------------------
def average(values) -> int | None:
    values = list(values)
    return round(sum(values) / len(values)) if values else None


def percent(part: int, whole: int) -> int:
    return round(part * 100 / whole) if whole else 0


def _trend(delta: int | None) -> str | None:
    if delta is None:
        return None
    return "up" if delta >= TREND_STEP else "down" if delta <= -TREND_STEP else "flat"


def _row(rep: Rep, mine: list[StoredAnalysis], before: list[StoredAnalysis], stats, linked=None) -> RepRow:
    score = average(s.analysis.lead_score.score for s in mine)
    earlier = average(s.analysis.lead_score.score for s in before)
    feel = Counter(s.analysis.sentiment.overall.lower() for s in mine)
    talk, questions, longest = _talk(rep, mine, stats, linked)
    delta = None if earlier is None else score - earlier
    return RepRow(rep.user_id, rep.name, len(mine), score, round(sum(meddicc_share(s.analysis) for s in mine) * 100 / len(mine)),
                  percent(feel["positive"], len(mine)), percent(feel["neutral"], len(mine)), percent(feel["negative"], len(mine)),
                  talk, questions, longest, sum(1 for s in mine if drafted_followup(s)), _trend(delta), delta)


def _sort_key(sort: str):
    keys = {"meetings": lambda r: r.meetings, "meddicc": lambda r: r.meddicc_pct, "positive": lambda r: r.positive_pct,
            "talk": lambda r: -1 if r.talk_share is None else r.talk_share,
            "questions": lambda r: -1 if r.questions_per_call is None else r.questions_per_call,
            "monologue": lambda r: -1 if r.longest_ms is None else r.longest_ms, "followups": lambda r: r.followups}
    return keys.get(sort, lambda r: r.avg_score)


def leaderboard(current: list[StoredAnalysis], previous: list[StoredAnalysis], reps: list[Rep],
                stats: dict[int, CachedStats], sort: str = "score",
                linked: dict[int, dict[int, str]] | None = None) -> list[RepRow]:
    """One row per rep with meetings. `linked`: per meeting, Dialo user id -> the speaker named as them
    (SpeakersStore.linked_users), so talk numbers follow the person, not a name match."""
    rows = []
    for rep in reps:
        mine = [s for s in current if s.meeting.owner_id == rep.engine_user_id]
        if mine:
            before = [s for s in previous if s.meeting.owner_id == rep.engine_user_id]
            rows.append(_row(rep, mine, before, stats, linked))
    return sorted(rows, key=lambda r: (_sort_key(sort)(r), r.avg_score, -r.user_id), reverse=True)


def kpis(current: list[StoredAnalysis], previous: list[StoredAnalysis], stats: dict[int, CachedStats]) -> list[Kpi]:
    def numbers(rows):
        asked = [stats[s.meeting.meeting_id].questions for s in rows if s.meeting.meeting_id in stats]
        positive = sum(1 for s in rows if s.analysis.sentiment.overall.lower() == "positive")
        return {"meetings": len(rows), "external": sum(1 for s in rows if is_external(s)),
                "score": average(s.analysis.lead_score.score for s in rows),
                "positive": percent(positive, len(rows)) if rows else None, "risk": sum(1 for s in rows if at_risk(s)),
                "questions": round(sum(asked) / len(asked), 1) if asked else None}
    now, before = numbers(current), numbers(previous)
    labels = (("meetings", "Meetings", "", "all"), ("external", "External meetings", "", "external"),
              ("score", "Average lead score", "", "all"), ("positive", "Positive sentiment", "%", "positive"),
              ("risk", "Calls with risks", "", "at_risk"), ("questions", "Questions per call, all speakers", "", "all"))
    return [Kpi(key, label, now[key], None if now[key] is None or before[key] is None or not previous
                else round(now[key] - before[key], 1) if isinstance(now[key], float) else now[key] - before[key],
                unit, metric) for key, label, unit, metric in labels]


def heatmap(current: list[StoredAnalysis], reps: list[Rep]) -> list[tuple[Rep, list[tuple[str, int]]]]:
    grid = []
    for rep in reps:
        mine = [dimensions(s.analysis) for s in current if s.meeting.owner_id == rep.engine_user_id]
        if mine:
            grid.append((rep, [(key, percent(sum(1 for d in mine if d[key]), len(mine))) for key, _ in DIMENSIONS]))
    return grid


def _counted(texts, limit: int) -> list[tuple[str, int]]:
    counts, shown = Counter(), {}
    for text in texts:
        key = " ".join(text.split()).lower()
        if known(key):
            counts[key] += 1
            shown.setdefault(key, " ".join(text.split()))
    return [(shown[key], n) for key, n in counts.most_common(limit)]


def top_risks(current: list[StoredAnalysis], limit: int = 6) -> list[tuple[str, int]]:
    return _counted((f.flag for s in current for f in s.analysis.risk_flags), limit)


def competitors(current: list[StoredAnalysis], limit: int = 6) -> list[tuple[str, int]]:
    return _counted((s.analysis.meddicc.competition for s in current), limit)


# ---- charts ----------------------------------------------------------------------------------------------
def weekly_series(analyses: list[StoredAnalysis], now: datetime, weeks: int = 8) -> list[WeekPoint]:
    """Rolling seven-day buckets ending now, oldest first."""
    points = []
    for back in range(weeks - 1, -1, -1):
        end, start = now - timedelta(days=7 * back), now - timedelta(days=7 * (back + 1))
        inside = [s for s in analyses if start <= when(s) < end or (back == 0 and when(s) == end)]
        points.append(WeekPoint(start, len(inside), average(s.analysis.lead_score.score for s in inside)))
    return points


def bar_chart(values: list[tuple[str, float]], width: float, height: float, label_space: float = 20,
              top_pad: float = 0) -> list[Bar]:
    """Bars scaled to the tallest; label_space below for the labels, top_pad above for the values."""
    tallest = max((v for _, v in values), default=0) or 1
    slot = width / max(len(values), 1)
    plot = height - label_space - top_pad
    return [Bar(x=i * slot + slot * 0.15, y=top_pad + plot - v / tallest * plot, w=slot * 0.7, h=v / tallest * plot,
                label=label, value=v) for i, (label, v) in enumerate(values)]


def line_chart(points: list[tuple[datetime, int]], width: float, height: float, top: int = 100,
               pad: float = 8) -> LineChart:
    if not points:
        return LineChart("", ())
    ordered = sorted(points, key=lambda p: p[0])
    first, last = ordered[0][0], ordered[-1][0]
    span = (last - first).total_seconds() or 1
    dots = tuple(Dot(x=pad + (at - first).total_seconds() / span * (width - 2 * pad) if len(ordered) > 1 else width / 2,
                     y=pad + (1 - max(0, min(value, top)) / top) * (height - 2 * pad), value=value, when=at)
                 for at, value in ordered)
    return LineChart("M" + " L".join(f"{d.x:.1f},{d.y:.1f}" for d in dots), dots)


# ---- trackers ----------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class TrackerRow:
    tracker_id: int
    name: str
    category: str
    calls: int                   # calls in the period where it came up
    mentions: int                # how many times, across those calls
    delta: int | None            # calls against the period before (None with nothing to compare)
    weeks: tuple[tuple[datetime, int], ...]      # (week start, calls), oldest first


def tracker_rows(trackers, counts: dict[int, dict[int, int]], current: list[StoredAnalysis],
                 previous: list[StoredAnalysis], everything: list[StoredAnalysis], now: datetime,
                 weeks: int = 8) -> list[TrackerRow]:
    """One row per tracker: the calls in the period where it came up, the change, and calls per week.
    `counts` is tracker id -> meeting id -> hits (TrackerStore.counts) for the reports given."""
    rows = []
    for tracker in trackers:
        found = counts.get(tracker.id, {})
        hit = [s for s in current if s.meeting.meeting_id in found]
        before = sum(1 for s in previous if s.meeting.meeting_id in found)
        series = tuple((week.start, week.meetings) for week in
                       weekly_series([s for s in everything if s.meeting.meeting_id in found], now, weeks))
        rows.append(TrackerRow(tracker.id, tracker.name, tracker.category_label, len(hit),
                               sum(found[s.meeting.meeting_id] for s in hit),
                               len(hit) - before if previous else None, series))
    return sorted(rows, key=lambda r: (-r.calls, r.name.lower()))
