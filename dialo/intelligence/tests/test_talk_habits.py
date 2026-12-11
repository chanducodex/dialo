"""Talk habits beside the talk-time stats, from the transcript alone (no AI, no cost): questions per five minutes,
filler words, and the Dialo user's own talk share, longest monologue and longest listen."""
import pytest

from dialo_intel.call_stats import call_stats
from dialo_intel.models import Line

WORDS_10 = "one two three four five six seven eight nine ten"


def line(speaker, start_s, text):
    return Line(speaker=speaker, text=text, start_ms=int(start_s * 1000))


def by_name(stats):
    return {s.speaker: s for s in stats.speakers}


def test_questions_are_lines_ending_in_a_question_mark_per_five_minutes():
    lines = [line("Asha", 0, "What is the budget?"), line("Sam", 60, "About ten thousand"),
             line("Asha", 120, "Who signs? And when?"), line("Asha", 300, "Is that firm ?"),
             line("Sam", 400, "Is it? We think so."), line("Asha", 595, WORDS_10)]
    stats = by_name(call_stats(lines, "whisper"))              # the call runs ten minutes
    assert stats["Asha"].questions_per_5min == pytest.approx(1.5)   # three asking lines in ten minutes
    assert stats["Sam"].questions_per_5min == 0                 # a question mid-line doesn't end the line


def test_a_call_shorter_than_five_minutes_counts_its_questions_as_they_are():
    stats = by_name(call_stats([line("Asha", 0, "Ready?"), line("Sam", 5, "Yes"), line("Asha", 10, "Shall we?")],
                               "whisper"))
    assert stats["Asha"].questions_per_5min == 2


def test_filler_words_per_hundred_words():
    text = "um so I like the plan you know and basically it is sort of ready actually uh " + WORDS_10
    stats = by_name(call_stats([line("Asha", 0, text), line("Sam", 30, WORDS_10)], "whisper"))
    words = len(text.split())
    assert stats["Asha"].fillers == 7                           # um, like, you know, basically, sort of, actually, uh
    assert stats["Asha"].filler_rate == pytest.approx(round(7 * 100 / words, 1))
    assert stats["Sam"].fillers == 0 and stats["Sam"].filler_rate == 0


def test_filler_words_are_whole_words_only():
    stats = by_name(call_stats([line("Asha", 0, "Umbrella likely factually humdrum kindly")], "whisper"))
    assert stats["Asha"].fillers == 0


def test_the_dialo_users_talk_share_longest_monologue_and_longest_listen():
    lines = [line("Rep", 0, WORDS_10), line("Rep", 4, WORDS_10),            # 8 s of the rep in a row
             line("Pat", 20, WORDS_10), line("Lee", 24, WORDS_10), line("Pat", 28, WORDS_10),   # 12 s of listening
             line("Rep", 40, WORDS_10), line("Pat", 44, "yes")]
    stats = call_stats(lines, "whisper", rep="Rep")
    assert stats.rep.speaker == "Rep"
    assert stats.rep.share == by_name(stats)["Rep"].share
    assert stats.rep.longest_monologue_ms == 8000 and stats.rep.monologue_seek_s == 0
    assert stats.rep.longest_listen_ms == 12000 and stats.rep.listen_seek_s == 20


def test_listening_before_the_rep_first_speaks_counts():
    lines = [line("Pat", 0, " ".join([WORDS_10] * 3)), line("Rep", 12, "ok")]
    assert call_stats(lines, "whisper", rep="Rep").rep.longest_listen_ms == 12000


def test_no_rep_numbers_when_the_dialo_user_isnt_a_speaker():
    lines = [line("Pat", 0, WORDS_10), line("Lee", 5, WORDS_10)]
    assert call_stats(lines, "whisper").rep is None
    assert call_stats(lines, "whisper", rep="Rep").rep is None
