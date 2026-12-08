"""Who talked, for how long and when: worked out from the transcript, no AI involved."""
import pytest

from dialo_intel.call_stats import call_stats, clock
from dialo_intel.models import Line


def line(speaker, start_s, text):
    return Line(speaker=speaker, text=text, start_ms=int(start_s * 1000))


WORDS_10 = "one two three four five six seven eight nine ten"


def test_nothing_to_count_without_a_transcript():
    assert call_stats([], "whisper") is None


def test_talk_time_shares_and_order_follow_who_spoke_most():
    lines = [line("Asha", 0, WORDS_10), line("Sam", 4, WORDS_10 + " " + WORDS_10), line("Asha", 20, "ok?")]
    stats = call_stats(lines, "whisper")
    assert [s.speaker for s in stats.speakers] == ["Sam", "Asha"]
    sam, asha = stats.speakers
    assert sam.talk_ms == 8000 and asha.talk_ms == 4000 + 1000         # 2.5 words a second, at least 1 s
    assert sam.share + asha.share == 100 and sam.share == 62
    assert asha.questions == 1 and stats.questions == 1 and stats.switches == 2


def test_a_line_never_runs_past_the_next_speaker():
    stats = call_stats([line("Asha", 0, WORDS_10 * 3), line("Sam", 2, "yes")], "whisper")
    assert {s.speaker: s.talk_ms for s in stats.speakers}["Asha"] == 2000


def test_the_longest_monologue_joins_one_speakers_lines_in_a_row():
    lines = [line("Asha", 0, WORDS_10), line("Asha", 5, WORDS_10), line("Sam", 9, "right"),
             line("Asha", 30, "fine")]
    stats = call_stats(lines, "whisper")
    assert stats.longest.speaker == "Asha" and stats.longest.ms == 9000 and stats.longest.seek_s == 0


def test_colours_match_the_transcript_and_timeline_spans_seek_into_the_recording():
    lines = [line("Asha", 100, WORDS_10), line("Sam", 110, WORDS_10)]
    stats = call_stats(lines, "teams-captions")                   # caption times count from the first caption
    rows = {r.speaker.speaker: r for r in stats.rows}
    assert rows["Asha"].speaker.colour == 0 and rows["Sam"].speaker.colour == 1
    span = rows["Sam"].spans[0]
    assert span.seek_s == 10 and span.start_pct == pytest.approx(10 / 14 * 100) and span.width_pct > 0


def test_whisper_spans_seek_to_their_own_time():
    stats = call_stats([line("Asha", 30, WORDS_10)], "whisper")
    assert stats.rows[0].spans[0].seek_s == 30


def test_neighbouring_lines_of_one_speaker_merge_into_one_span():
    lines = [line("Asha", 0, WORDS_10), line("Asha", 4, WORDS_10), line("Sam", 60, WORDS_10)]
    spans = {r.speaker.speaker: r.spans for r in call_stats(lines, "whisper").rows}
    assert len(spans["Asha"]) == 1


@pytest.mark.parametrize("ms, text", [(0, "0:00"), (65_000, "1:05"), (3_725_000, "1:02:05")])
def test_clock_reads_like_a_player(ms, text):
    assert clock(ms) == text


def test_a_long_silence_ends_a_monologue_but_not_a_turn():
    lines = [line("Asha", 0, WORDS_10), line("Asha", 60, WORDS_10), line("Sam", 64, "yes")]
    stats = call_stats(lines, "whisper")
    assert stats.longest.ms == 4000 and stats.longest.seek_s in (0, 60)
    assert stats.switches == 1


def test_shares_always_add_up_to_100():
    lines = [line("A", 0, "one two three"), line("B", 10, "one two three"), line("C", 20, "one two three")]
    shares = [s.share for s in call_stats(lines, "whisper").speakers]
    assert sum(shares) == 100 and sorted(shares) == [33, 33, 34]


def test_caption_times_count_from_the_first_line_like_the_transcript():
    lines = [line("Asha", 100, WORDS_10), line("Sam", 90, WORDS_10)]       # captions can arrive out of order
    stats = call_stats(lines, "teams-captions")
    rows = {r.speaker.speaker: r for r in stats.rows}
    assert rows["Asha"].spans[0].seek_s == 0
