"""Data shapes shared by the pipeline: transcript lines, the AI analysis, stored results."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


LIST_CAPS = {"key_points": 12, "decisions": 12, "action_items": 15, "next_steps": 10,
             "risk_flags": 10, "buying_signals": 10, "products_discussed": 6, "custom_fields": 20}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Line(Strict):
    speaker: str
    text: str
    start_ms: int = 0


class MeetingRef(Strict):
    platform: str
    native_id: str
    title: str | None = None
    meeting_id: int | None = None          # the engine's numeric meeting id, when known
    owner_id: int | None = None            # the engine account that recorded it
    started_at: datetime | None = None
    ended_at: datetime | None = None


class ActionItem(Strict):
    owner: str = Field(description="Person or side responsible, e.g. 'Atlas', 'Sam (Acme Health)'")
    task: str
    due: str = Field(description="Due date or timeframe as said in the call; empty if none")
    quote: str = Field(description="Short quote from the transcript that supports the item")


class Bant(Strict):
    budget: str
    authority: str
    need: str
    timeline: str


class Meddicc(Strict):
    metrics: str
    economic_buyer: str
    decision_criteria: str
    decision_process: str
    identify_pain: str
    champion: str
    competition: str


class LeadScore(Strict):
    score: int = Field(description="0-100 qualification score based on BANT/MEDDICC coverage")
    reasons: list[str]

    @field_validator("score")
    @classmethod
    def clamp(cls, value: int) -> int:
        return max(0, min(100, int(value)))


class SpeakerSentiment(Strict):
    speaker: str
    label: str


class Sentiment(Strict):
    overall: str = Field(description="positive | neutral | negative")
    score: int = Field(description="0-100, 50 = neutral")
    per_speaker: list[SpeakerSentiment]

    @field_validator("score")
    @classmethod
    def clamp(cls, value: int) -> int:
        return max(0, min(100, int(value)))


class Evidence(Strict):
    quote: str


class RiskFlag(Evidence):
    flag: str


class BuyingSignal(Evidence):
    signal: str


class FollowUpEmail(Strict):
    subject: str
    body: str


class Analysis(Strict):
    meeting_type: str = Field(description="discovery | demo | follow-up | QBR | internal | RFP review | other")
    summary: str
    key_points: list[str]
    decisions: list[str]
    action_items: list[ActionItem]
    next_steps: list[str]
    bant: Bant
    meddicc: Meddicc
    lead_score: LeadScore
    sentiment: Sentiment
    risk_flags: list[RiskFlag]
    buying_signals: list[BuyingSignal]
    products_discussed: list[str] = Field(description="Atlas products named: PRIME, ComplyScore, AInfinity, IT Services")
    custom_fields: dict[str, str] = Field(description="Product-specific fields, snake_case keys, empty string if unknown")
    follow_up_email: FollowUpEmail

    @model_validator(mode="after")
    def cap_lists(self) -> "Analysis":
        """A transcript is untrusted input: bound how much it can push into HubSpot and the UI."""
        for name, limit in LIST_CAPS.items():
            items = getattr(self, name)
            if isinstance(items, list) and len(items) > limit:
                setattr(self, name, items[:limit])
        if len(self.custom_fields) > LIST_CAPS["custom_fields"]:
            self.custom_fields = dict(list(self.custom_fields.items())[: LIST_CAPS["custom_fields"]])
        return self

    @field_validator("custom_fields", mode="before")
    @classmethod
    def fields_from_pairs(cls, value):
        """The model returns [{key, value}] (strict schemas can't hold open maps); store a dict."""
        if isinstance(value, list):
            return {str(item.get("key", "")).strip(): str(item.get("value", "")) for item in value
                    if isinstance(item, dict) and str(item.get("key", "")).strip()}
        return value


class StoredAnalysis(Strict):
    meeting: MeetingRef
    transcript_source: str
    analysis: Analysis
    analyzed_at: datetime
    model: str = "claude"
