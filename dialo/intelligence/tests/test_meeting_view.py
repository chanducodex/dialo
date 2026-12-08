"""Why a meeting wasn't recorded, in words that point at the real cause."""
import pytest

from dialo_intel.meeting_view import not_recorded, stop_reason

GOOGLE_REFUSED = ("google_meet_join_refused: Google Meet refused the join on 3 of 3 knocks (ResolveMeetingSpace "
                  "answered HTTP 403); the host never received a request to admit the bot")


def row(platform="google_meet", status="failed", **data) -> dict:
    return {"id": 26, "platform": platform, "status": status, "data": data}


def test_google_refusing_the_knock_is_not_blamed_on_a_person():
    # The engine says the platform refused before anyone saw a request: tell the host what to change
    refused = row(completion_reason="awaiting_admission_rejected", reason=GOOGLE_REFUSED, failure_stage="joining",
                  join_evidence={"reason": "awaiting_admission_rejected", "attribution": "exogenous_platform"})
    said = not_recorded(refused)
    assert said is not None and "declined" not in said
    assert "Google Meet" in said and "Host controls" in said and "Open" in said


def test_a_platform_refusal_on_another_platform_still_names_the_platform():
    refused = row(platform="teams", completion_reason="awaiting_admission_rejected",
                  join_evidence={"attribution": "exogenous_platform"})
    said = stop_reason(refused)
    assert "declined" not in said and "Teams" in said


def test_a_person_declining_is_still_said_as_such():
    declined = row(completion_reason="awaiting_admission_rejected",
                   join_evidence={"reason": "awaiting_admission_rejected", "attribution": "participant"})
    assert "declined" in stop_reason(declined)


@pytest.mark.parametrize(("reason", "words"), [("stopped", "Stopped from Dialo"),
                                               ("left_alone", "everyone else had gone")])
def test_ordinary_endings_keep_their_words(reason, words):
    assert words in stop_reason(row(status="completed", completion_reason=reason))
