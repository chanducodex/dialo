from dialo_intel.models import Line
from dialo_intel.transcript import choose_transcript, lines_from_engine_segments, render_for_prompt


def test_engine_segments_keep_only_confirmed_text_in_time_order():
    segments = [
        {"speaker": "B", "text": "second", "start": 12.0, "completed": True},
        {"speaker": "A", "text": "draft only", "start": 5.0, "completed": False},
        {"speaker": "A", "text": "first", "start": 3.0, "completed": True},
        {"speaker": None, "text": "  ", "start": 4.0, "completed": True},
    ]
    lines = lines_from_engine_segments(segments)
    assert [(line.speaker, line.text) for line in lines] == [("A", "first"), ("B", "second")]
    assert lines[0].start_ms == 3000


def test_unknown_speakers_are_labelled():
    lines = lines_from_engine_segments([{"speaker": "", "text": "hi", "start": 1, "completed": True}])
    assert lines[0].speaker == "Unknown speaker"


def test_captions_win_when_they_hold_more_words_than_whisper():
    whisper = [Line(speaker="A", text="hi", start_ms=0)]
    captions = [Line(speaker="A", text="hi there, thanks for joining the call today", start_ms=0)]
    source, lines = choose_transcript(whisper, captions)
    assert source == "teams-captions" and lines == captions


def test_whisper_is_used_when_it_is_the_richer_source():
    whisper = [Line(speaker="A", text="a long and detailed whisper transcript of the meeting", start_ms=0)]
    source, lines = choose_transcript(whisper, [])
    assert source == "whisper" and lines == whisper


def test_render_for_prompt_numbers_lines_with_relative_timestamps():
    lines = [Line(speaker="A", text="hello", start_ms=1_000_000), Line(speaker="B", text="hi", start_ms=1_065_000)]
    assert render_for_prompt(lines) == "[00:00] A: hello\n[01:05] B: hi"
