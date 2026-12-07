"""Weekly digest: what happened in the last seven days of analysed meetings."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from dialo_intel.models import ActionItem, StoredAnalysis


@dataclass
class Digest:
    since: datetime
    until: datetime
    meetings: list[StoredAnalysis] = field(default_factory=list)
    action_items: list[tuple[StoredAnalysis, ActionItem]] = field(default_factory=list)
    top_risks: list[tuple[str, int]] = field(default_factory=list)
    hottest: list[StoredAnalysis] = field(default_factory=list)

    @property
    def meeting_count(self) -> int:
        return len(self.meetings)


def build_digest(analyses: list[StoredAnalysis], now: datetime | None = None, days: int = 7) -> Digest:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    recent = sorted((a for a in analyses if since <= a.analyzed_at <= now),
                    key=lambda a: a.analyzed_at, reverse=True)
    risks = Counter(flag.flag.lower().strip() for a in recent for flag in a.analysis.risk_flags)
    return Digest(
        since=since, until=now, meetings=recent,
        action_items=[(a, item) for a in recent for item in a.analysis.action_items],
        top_risks=risks.most_common(5),
        hottest=sorted(recent, key=lambda a: a.analysis.lead_score.score, reverse=True)[:5],
    )
