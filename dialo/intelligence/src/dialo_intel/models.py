"""Data shapes shared by the pipeline: transcript lines, the AI analysis, stored results."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


LIST_CAPS = {"key_points": 12, "decisions": 12, "action_items": 15, "next_steps": 10,
             "risk_flags": 10, "buying_signals": 10, "products_discussed": 6, "custom_fields": 20,
             "recommended_actions": 8, "prospect_info": 10, "use_case": 8, "competitors": 8,
             "customer_reactions": 8, "pain_points": 10, "product_discussion": 10, "questions_asked": 15,
             "type_sections": 12}
TITLE_WORDS = 10                       # the prompt asks for about 8; this is the most one may keep
TITLE_CHARS = 80
ACTION_TYPES = ("SET_UP_MEETING", "SEND_EMAIL", "SHARE_DOCUMENT", "SEND_PROPOSAL", "FOLLOW_UP_CALL", "UPDATE_CRM",
                "MISCELLANEOUS")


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
    impact: str = Field(default="", description="What this risk could do to the deal, in a few words")


class RecommendedAction(Strict):
    action: str = Field(description="What the Atlas rep should do next, one short sentence")
    type: str = Field(default="MISCELLANEOUS", description=" | ".join(ACTION_TYPES))

    @field_validator("type", mode="before")
    @classmethod
    def known_type(cls, value) -> str:
        text = str(value or "").strip().upper().replace(" ", "_").replace("-", "_")
        return text if text in ACTION_TYPES else "MISCELLANEOUS"


class Competitor(Strict):
    name: str
    context: str = Field(default="", description="What was said about them")


class QuestionAsked(Strict):
    speaker: str
    question: str
    by_seller: bool = Field(default=False, description="True when an Atlas person asked it")


class BuyingSignal(Evidence):
    signal: str


class FollowUpEmail(Strict):
    subject: str
    body: str


class TypeSection(Strict):
    section: str = Field(description="The section's name, exactly as the meeting type lists it")
    answer: str = Field(description="What the call said about it, or 'Not discussed'")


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
    ai_title: str = Field(default="", description=(
        "A short plain-words title for the meeting, at most 8 words, from the transcript only"))
    # The recap sections (Proshort's order). Optional, so analyses made before them still load.
    recommended_actions: list[RecommendedAction] = Field(
        default_factory=list, description="2-5 concrete next actions for the Atlas rep, each with an action type")
    prospect_info: list[str] = Field(default_factory=list, description=(
        "Facts about the customer as stated: company, size, current tools, stakeholders and their roles"))
    use_case: list[str] = Field(default_factory=list, description="What the customer wants to use Atlas for")
    competitors: list[Competitor] = Field(default_factory=list, description="Competitors or alternatives named")
    customer_reactions: list[str] = Field(default_factory=list, description="How the customer reacted to what they saw")
    pain_points: list[str] = Field(default_factory=list, description="The customer's problems, in their terms")
    product_discussion: list[str] = Field(default_factory=list, description="What was discussed about Atlas products")
    questions_asked: list[QuestionAsked] = Field(default_factory=list, description=(
        "Notable questions, with who asked them; by_seller is true for Atlas people"))
    decision_process_summary: str = Field(default="", description=(
        "How the customer will decide: steps, people, timing. 'not stated' if unknown"))
    # The meeting type's own sections from the company context, in its order. Optional, so older analyses still load.
    type_sections: list[TypeSection] = Field(default_factory=list, description=(
        "The sections listed for this meeting type, each answered from the transcript or 'Not discussed'"))
    # Filled from custom_fields' {value, quote} answers, never asked for directly (scope MAP-07: every value
    # keeps its source quote and where it was said, in seconds from the first transcript line)
    custom_field_quotes: dict[str, str] = Field(default_factory=dict)
    custom_field_seconds: dict[str, int] = Field(default_factory=dict)

    @field_validator("ai_title", mode="before")
    @classmethod
    def clean_title(cls, value) -> str:
        """The model's title as one short line: no quotes, no "Title:" lead-in, no closing full stop."""
        text = " ".join(str(value if value is not None else "").split())
        if text.lower().startswith("title:"):
            text = text[6:].strip()
        text = text.strip("\"'“”‘’ ").rstrip(".").strip()
        text = " ".join(text.split()[:TITLE_WORDS])
        return text[:TITLE_CHARS].rstrip()

    @model_validator(mode="before")
    @classmethod
    def split_custom_fields(cls, data):
        """custom_fields may come back as [{key, value}] (no field definitions) or {key: {value, quote}}
        (the admin's fields); store the values and keep each quote beside them."""
        if not isinstance(data, dict):
            return data
        raw, quotes = data.get("custom_fields"), dict(data.get("custom_field_quotes") or {})
        if isinstance(raw, list):
            pairs = [(str(i.get("key", "")).strip(), i.get("value", ""), i.get("quote", "")) for i in raw
                     if isinstance(i, dict)]
        elif isinstance(raw, dict):
            pairs = [(str(k).strip(), v.get("value", "") if isinstance(v, dict) else v,
                      v.get("quote", "") if isinstance(v, dict) else "") for k, v in raw.items()]
        else:
            return data
        values = {k: str(v if v is not None else "") for k, v, _ in pairs if k}
        quotes.update({k: str(q) for k, _, q in pairs if k and q})
        return {**data, "custom_fields": values, "custom_field_quotes": quotes}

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



class StoredAnalysis(Strict):
    meeting: MeetingRef
    transcript_source: str
    analysis: Analysis
    analyzed_at: datetime
    model: str = "claude"
    context_version: int | None = None     # the company context version the analysis used (0: built-in defaults)
