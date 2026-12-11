from stt_adapter.models import Word
from stt_adapter.segmenter import build_segments, is_sentence_end, normalize_word


def w(text, start, end):
    return Word(word=text, start=start, end=end)


def run(tokens, step=0.4, gap_after=None):
    """tokens evenly spaced `step` apart; gap_after = {index: extra seconds of pause after that word}."""
    gap_after = gap_after or {}
    t = 0.0
    out = []
    for i, tok in enumerate(tokens):
        out.append(w(tok, round(t, 3), round(t + step * 0.9, 3)))
        t += step + gap_after.get(i, 0.0)
    return out


def texts(segments):
    return [s.text for s in segments]


def test_empty_input_gives_no_segments():
    assert build_segments([]) == []


def test_splits_on_terminal_punctuation():
    segs = build_segments(run("Hello team. How are you? Fine!".split()))
    assert texts(segs) == [" Hello team.", " How are you?", " Fine!"]


def test_segment_times_come_from_first_and_last_word():
    segs = build_segments(run("Hello team. Next one".split()))
    assert segs[0].start == 0.0
    assert segs[0].end == segs[0].words[-1].end
    assert segs[1].start == segs[1].words[0].start


def test_splits_on_pause_longer_than_threshold():
    words = run("we start now and then continue".split(), gap_after={3: 1.0})
    assert texts(build_segments(words)) == [" we start now and", " then continue"]


def test_pause_exactly_at_threshold_does_not_split():
    # gap = step*0.1 (inside the word spacing) + extra; make the gap exactly 0.8
    words = [w("one", 0.0, 0.3), w("two", 1.1, 1.4)]
    assert len(build_segments(words, pause_s=0.8)) == 1
    words = [w("one", 0.0, 0.3), w("two", 1.2, 1.5)]
    assert len(build_segments(words, pause_s=0.8)) == 2


def test_caps_segment_length():
    tokens = [f"w{i}" for i in range(80)]  # 80 * 0.4 = 32 s without any punctuation
    segs = build_segments(run(tokens), max_segment_s=15.0)
    assert len(segs) >= 3
    assert all(s.end - s.start <= 15.0 for s in segs)
    assert sum(len(s.words) for s in segs) == 80


def test_a_single_overlong_word_is_kept_whole():
    segs = build_segments([w("a", 0.0, 20.0), w("b", 20.1, 20.3)], max_segment_s=15.0)
    assert texts(segs) == [" a", " b"]


def test_abbreviations_and_numbers_do_not_end_a_sentence():
    segs = build_segments(run("Dr. Smith paid 3.5 dollars, e.g. twice. Done.".split()))
    assert texts(segs) == [" Dr. Smith paid 3.5 dollars, e.g. twice.", " Done."]


def test_is_sentence_end_handles_closing_quotes_and_unicode():
    assert is_sentence_end("done.")
    assert is_sentence_end('said."')
    assert is_sentence_end("really?)")
    assert is_sentence_end("好的。")
    assert not is_sentence_end("Mr.")
    assert not is_sentence_end("J.")
    assert not is_sentence_end("hello,")
    assert not is_sentence_end("")


def test_prefix_stability_for_every_growing_window():
    """The property the engine's LocalAgreement needs: a longer window never re-cuts earlier segments."""
    tokens = (
        "Okay so welcome everyone. Today we will cover the budget the timeline and the risks and then "
        "some more words without any stop at all for a long while so the cap has to cut this run "
        "somewhere in the middle of it all and keep going until it ends. Then a question? Yes! "
        "And finally Dr. Smith will speak about e.g. costs. Thanks"
    ).split()
    words = run(tokens, gap_after={12: 1.2, 30: 0.9})
    full = build_segments(words, max_segment_s=8.0)
    assert len(full) >= 6
    for n in range(1, len(words) + 1):
        part = build_segments(words[:n], max_segment_s=8.0)
        closed, tail = part[:-1], part[-1]
        assert [s.words for s in closed] == [s.words for s in full[: len(closed)]]
        grown = full[len(closed)]
        assert grown.words[: len(tail.words)] == tail.words


def test_same_words_give_same_boundaries_regardless_of_time_offset():
    tokens = "One two three. Four five six seven eight. Nine".split()
    a = build_segments(run(tokens))
    shifted = [Word(x.word, x.start + 123.0, x.end + 123.0) for x in run(tokens)]
    b = build_segments(shifted)
    assert texts(a) == texts(b)


def test_normalize_word_styles():
    assert normalize_word("Hello,", "punctuated") == "Hello,"
    assert normalize_word("Hello,", "plain") == "hello"
    assert normalize_word("don't", "plain") == "don't"
    assert normalize_word("3.5", "plain") == "3.5"
    assert normalize_word("...", "plain") == ""


def test_plain_style_drops_empty_tokens_but_keeps_boundaries():
    segs = build_segments(run("Hello team. Next".split()), text_style="plain")
    assert texts(segs) == [" hello team", " next"]
