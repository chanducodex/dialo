from dialo_intel.analyze import analyze_meeting, analysis_schema
from dialo_intel.models import Analysis, Line, MeetingRef

SAMPLE = {
    "meeting_type": "discovery",
    "summary": "Acme Health wants faster provider credentialing.",
    "key_points": ["400 providers", "CAQH backlog"],
    "decisions": ["Demo next Tuesday"],
    "action_items": [{"owner": "Atlas", "task": "Send proposal", "due": "Friday", "quote": "I'll send a proposal by Friday"}],
    "next_steps": ["Book demo with VP Ops"],
    "bant": {"budget": "not stated", "authority": "VP Operations", "need": "credentialing backlog", "timeline": "Q2"},
    "meddicc": {"metrics": "", "economic_buyer": "VP Operations", "decision_criteria": "", "decision_process": "",
                "identify_pain": "CAQH backlog", "champion": "", "competition": ""},
    "lead_score": {"score": 140, "reasons": ["clear pain", "timeline set"]},
    "sentiment": {"overall": "positive", "score": -5, "per_speaker": [{"speaker": "Sam", "label": "positive"}]},
    "risk_flags": [{"flag": "budget not confirmed", "quote": "budget is not decided"}],
    "buying_signals": [{"signal": "asked about pricing", "quote": "what does it cost?"}],
    "products_discussed": ["PRIME"],
    "custom_fields": {"payer_type": "commercial", "number_of_providers": "400"},
    "follow_up_email": {"subject": "Next steps", "body": "Hi Sam, ..."},
}


class FakeLlm:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return self.payload


def test_scores_are_clamped_into_range():
    analysis = Analysis.model_validate(SAMPLE)
    assert analysis.lead_score.score == 100
    assert analysis.sentiment.score == 0


def test_analyze_meeting_sends_the_transcript_on_stdin_and_returns_a_validated_analysis():
    llm = FakeLlm(SAMPLE)
    lines = [Line(speaker="Sam", text="Our CAQH backlog hurts", start_ms=0)]
    result = analyze_meeting(MeetingRef(platform="teams", native_id="123"), lines, "teams-captions", llm)
    assert result.analysis.summary.startswith("Acme Health")
    assert result.transcript_source == "teams-captions"
    call = llm.calls[0]
    assert "Our CAQH backlog hurts" in call["stdin_text"]
    assert "Our CAQH backlog hurts" not in call["prompt"]
    assert call["schema"] == analysis_schema()


def test_empty_transcript_is_refused_before_calling_the_model():
    llm = FakeLlm(SAMPLE)
    try:
        analyze_meeting(MeetingRef(platform="teams", native_id="1"), [], "none", llm)
    except ValueError as error:
        assert "no transcript" in str(error).lower()
    else:
        raise AssertionError("expected ValueError")
    assert llm.calls == []


def test_schema_is_strict_so_the_cli_can_enforce_it():
    schema = analysis_schema()
    assert schema["type"] == "object" and schema.get("additionalProperties") is False
    assert "summary" in schema["required"]
