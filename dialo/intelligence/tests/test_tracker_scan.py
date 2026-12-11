"""Trackers: admin-defined phrases (with synonyms) found in transcripts, whole words only and ignoring case, plus
optional concept checks by the AI that are kept only when their quote is really in the transcript."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.models import Line
from dialo_intel.tracker_defs import CueCard, Tracker, TrackerError, clean_tracker
from dialo_intel.tracker_scan import concept_hits, phrase_hits
from dialo_intel.trackers_store import TrackerStore

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


def tracker(tracker_id=1, name="Rival Co", phrases=("Rival Co", "RivalCo"), **extra):
    return Tracker(id=tracker_id, name=name, category=extra.pop("category", "competitor"), phrases=tuple(phrases),
                   **extra)


def lines(*texts, speaker="Sam", step_ms=10_000, start_ms=0):
    return [Line(speaker=speaker, text=t, start_ms=start_ms + i * step_ms) for i, t in enumerate(texts)]


# ---- phrase matching --------------------------------------------------------------------------------------------
def test_phrases_match_whole_words_in_any_case():
    found = phrase_hits(lines("We looked at RIVAL CO last year.", "Rival Company is different",
                              "rival cobalt is a metal", "the rivalco team called"), [tracker()], "whisper")
    assert [(h.start_ms, h.phrase) for h in found] == [(0, "RIVAL CO"), (30_000, "rivalco")]


def test_a_phrase_inside_a_longer_word_is_not_a_hit():
    pricing = tracker(2, "Pricing", ("price", "discount"), category="pricing")
    found = phrase_hits(lines("That is priceless", "No discounts here", "What's the price?", "a discount, please"),
                        [pricing], "whisper")
    assert [h.quote for h in found] == ["What's the price?", "a discount, please"]


def test_synonyms_count_once_per_line_for_their_tracker():
    pricing = tracker(2, "Pricing", ("price", "cost", "budget"), category="pricing")
    found = phrase_hits(lines("The price and the cost and the budget", "Nothing here"), [pricing], "whisper")
    assert len(found) == 1 and found[0].tracker_id == 2 and found[0].phrase == "price"


def test_spaces_and_hyphens_in_a_phrase_are_interchangeable_and_symbols_are_literal():
    security = tracker(3, "Security review", ("SOC 2", "follow up", "C++"), category="security")
    found = phrase_hits(lines("Do you have SOC   2?", "We'll follow-up Friday", "It's written in C++.",
                              "SOC 22 is not a thing", "C+ grade"), [security], "whisper")
    assert [h.start_ms for h in found] == [0, 10_000, 20_000]


def test_straight_and_curly_apostrophes_match_each_other():
    objection = tracker(5, "Objections", ("can't afford",), category="objection")
    found = phrase_hits(lines("We can’t afford it", "We can't afford it", "We cant afford it"), [objection], "whisper")
    assert [h.start_ms for h in found] == [0, 10_000]
    curly = tracker(6, "Objections", ("can’t afford",), category="objection")
    assert len(phrase_hits(lines("We can't afford it"), [curly], "whisper")) == 1


def test_every_tracker_that_matches_a_line_gets_its_own_hit():
    pricing = tracker(2, "Pricing", ("price",), category="pricing")
    found = phrase_hits(lines("Rival Co has a lower price"), [tracker(), pricing], "whisper")
    assert sorted(h.tracker_id for h in found) == [1, 2]


def test_hit_times_count_like_the_transcript_on_the_meeting_page():
    timed = lines("hello", "Rival Co again", start_ms=5_000_000)
    [caption_hit] = phrase_hits(timed, [tracker()], "teams-captions")      # captions count from the first line
    [audio_hit] = phrase_hits(timed, [tracker()], "whisper")              # audio counts from the recording's start
    assert caption_hit.seconds == 10.0 and audio_hit.seconds == 5010.0


def test_disabled_trackers_and_empty_transcripts_find_nothing():
    assert phrase_hits(lines("Rival Co"), [tracker(enabled=False)], "whisper") == []
    assert phrase_hits([], [tracker()], "whisper") == []


def test_long_lines_are_quoted_around_the_phrase():
    text = "word " * 100 + "Rival Co" + " word" * 100
    [hit] = phrase_hits(lines(text), [tracker()], "whisper")
    assert "Rival Co" in hit.quote and len(hit.quote) <= 242 and hit.quote.startswith("…")


# ---- concept checks by the AI ----------------------------------------------------------------------------------
class ConceptLlm:
    def __init__(self, matches):
        self.matches, self.calls = matches, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return {"matches": self.matches}


def test_a_concept_hit_is_kept_only_when_its_quote_is_in_the_transcript():
    pushback = tracker(4, "Pricing pushback", (), category="objection",
                       concept="The customer says the price is too high")
    said = lines("Honestly this feels a bit steep for us", "We need to think", speaker="Ana")
    llm = ConceptLlm([{"topic": 1, "quote": "this feels a bit steep for us"},
                      {"topic": 1, "quote": "your price is outrageous"},           # nobody said that
                      {"topic": 7, "quote": "We need to think"}])                  # no such topic
    [hit] = concept_hits(said, [pushback], "whisper", llm)
    assert hit.kind == "concept" and hit.tracker_id == 4 and hit.speaker == "Ana" and hit.start_ms == 0
    assert hit.quote == "Honestly this feels a bit steep for us"                   # the real line, not the AI's words
    call = llm.calls[0]
    assert "this feels a bit steep" in call["stdin_text"] and "steep" not in call["prompt"]
    assert "The customer says the price is too high" in call["stdin_text"]


def test_concept_checks_survive_a_broken_answer_and_skip_trackers_without_a_concept():
    class Broken:
        def complete_json(self, **kwargs):
            raise RuntimeError("model down")
    pushback = tracker(4, "Pricing pushback", (), concept="Price objections")
    assert concept_hits(lines("too steep"), [pushback], "whisper", Broken()) == []
    llm = ConceptLlm([])
    assert concept_hits(lines("too steep"), [tracker()], "whisper", llm) == [] and llm.calls == []
    assert concept_hits(lines("too steep"), [pushback], "whisper", ConceptLlm("nonsense")) == []


# ---- the admin's form --------------------------------------------------------------------------------------------
def test_the_form_is_cleaned_into_a_tracker():
    made = clean_tracker({"name": "  Rival   Co ", "category": "competitor", "phrases": "Rival Co, RivalCo\nrival co\n\n",
                          "concept": "", "points": "We integrate natively\n\n", "proof": "Acme cut backlog 40%",
                          "links": "Battlecard | /workspace/rival\n/accounts/acme.test", "enabled": "on"})
    assert made.name == "Rival Co" and made.phrases == ("Rival Co", "RivalCo") and made.enabled
    assert made.card == CueCard(points=("We integrate natively",), proof=("Acme cut backlog 40%",),
                                links=(("Battlecard", "/workspace/rival"), ("/accounts/acme.test", "/accounts/acme.test")))


@pytest.mark.parametrize("form, problem", [
    ({"name": "", "phrases": "x"}, "name"),
    ({"name": "A", "category": "nonsense", "phrases": "x y"}, "category"),
    ({"name": "A", "phrases": ""}, "phrase"),
    ({"name": "A", "phrases": "!!"}, "phrase"),
    ({"name": "A", "phrases": "ok", "links": "Evil | https://evil.example.test/"}, "Dialo page"),
    ({"name": "A", "phrases": "ok", "links": "Evil | //evil.example.test/"}, "Dialo page"),
])
def test_bad_forms_are_refused_with_a_reason(form, problem):
    with pytest.raises(TrackerError) as raised:
        clean_tracker({"category": "other", **form})
    assert problem in str(raised.value)


# ---- the store ---------------------------------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    return TrackerStore(tmp_path / "t.db")


def test_trackers_are_saved_listed_changed_and_deleted(store):
    saved = store.save(clean_tracker({"name": "Rival Co", "category": "competitor", "phrases": "Rival Co"}), "a@x.test")
    assert saved.id and store.get(saved.id).phrases == ("Rival Co",)
    version = store.version()
    store.set_enabled(saved.id, False)
    assert not store.get(saved.id).enabled and store.enabled() == [] and store.version() != version
    with pytest.raises(TrackerError):
        store.save(clean_tracker({"name": "rival co", "category": "other", "phrases": "x y"}), "a@x.test")
    store.delete(saved.id)
    assert store.all() == []


def test_hits_are_replaced_per_meeting_and_counted_per_tracker(store):
    one = store.save(clean_tracker({"name": "Rival Co", "category": "competitor", "phrases": "Rival Co"}), "a@x.test")
    found = phrase_hits(lines("Rival Co", "Rival Co again"), [one], "whisper")
    store.save_scan(6, found, "k1")
    store.save_scan(6, found, "k1")                                          # a rescan replaces, never adds
    store.save_scan(7, found[:1], "k1")
    assert len(store.hits_for(6)) == 2 and store.scan_key(6) == "k1"
    assert store.counts(meeting_ids=[6, 7, 8]) == {one.id: {6: 2, 7: 1}}
    store.forget_meeting(6)
    assert store.hits_for(6) == [] and store.scan_key(6) is None and store.counts([6, 7]) == {one.id: {7: 1}}


def test_starters_are_offered_until_added(store):
    keys = [s.starter for s in store.starters_left()]
    assert keys == ["competitors", "pricing", "security", "next_steps", "objections"]
    added = store.add_starter("pricing", "a@x.test")
    assert added.enabled and added.category == "pricing" and "pricing" not in [s.starter for s in store.starters_left()]
    assert store.add_starter("pricing", "a@x.test") is None and store.add_starter("nope", "a@x.test") is None


def test_the_cue_log_remembers_which_cards_were_shown(store):
    one = store.save(clean_tracker({"name": "Rival Co", "category": "competitor", "phrases": "Rival Co",
                                    "points": "We integrate"}), "a@x.test")
    store.log_cue(6, user_id=3, tracker_id=one.id, at_ms=61_000, now=NOW)
    store.log_cue(6, user_id=4, tracker_id=one.id, at_ms=90_000, now=NOW + timedelta(seconds=5))
    assert store.last_cues(6, 3) == {one.id: 61_000}
    assert [(c["user_id"], c["name"], c["at_ms"]) for c in store.cues_for(6)] == [(3, "Rival Co", 61_000),
                                                                                   (4, "Rival Co", 90_000)]
