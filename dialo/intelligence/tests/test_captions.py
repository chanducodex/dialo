from dialo_intel.captions import collapse_captions, is_refinement


def rec(name, text, t):
    return {"type": "caption", "name": name, "text": text, "t": t, "stable": True}


def test_refinements_of_one_utterance_keep_only_the_last_version():
    records = [
        rec("Sam Lee", "Caption switched on on the 1st", 1000),
        rec("Sam Lee", "Caption switched on on the first attempt", 2000),
        rec("Sam Lee", "Caption Switched on on the first attempt, waiting.", 3000),
    ]
    lines = collapse_captions(records)
    assert [line.text for line in lines] == ["Caption Switched on on the first attempt, waiting."]
    assert lines[0].speaker == "Sam Lee"
    assert lines[0].start_ms == 1000  # the utterance starts when its first version appeared


def test_a_new_speaker_or_a_different_sentence_starts_a_new_line():
    records = [rec("A", "Hello there", 1000), rec("B", "Hello there", 1500), rec("B", "Agenda for today", 2500)]
    assert [(line.speaker, line.text) for line in collapse_captions(records)] == [
        ("A", "Hello there"), ("B", "Hello there"), ("B", "Agenda for today")]


def test_a_growing_caption_merges_even_when_its_first_version_was_short():
    records = [rec("A", "We need", 1000), rec("A", "We need to fix CAQH", 2200)]
    assert [line.text for line in collapse_captions(records)] == ["We need to fix CAQH"]


def test_ordinal_rewrites_count_as_the_same_caption():
    assert is_refinement("1st we", "First we review")


def test_two_sentences_with_the_same_opening_far_apart_stay_separate():
    records = [rec("A", "We need budget approval", 1000), rec("A", "We need a pilot first", 10_000)]
    assert len(collapse_captions(records)) == 2


def test_non_caption_and_empty_records_are_ignored():
    records = [{"type": "health"}, rec("A", "   ", 1), rec("A", "Real words", 2)]
    assert [line.text for line in collapse_captions(records)] == ["Real words"]
