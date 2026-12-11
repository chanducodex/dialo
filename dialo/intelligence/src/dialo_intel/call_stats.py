"""Who talked, for how long and when, worked out from the transcript (no AI, no cost).

Transcript lines carry a start time only, so each line's length is estimated from its words (about 150
words a minute) and never runs past the next line. The same speaker colours as the transcript are used,
and every timeline span knows where to seek in the recording.

Talk habits come from the same lines: questions asked per five minutes (lines ending in a question mark),
filler words per hundred words, and for the Dialo user on the call their longest monologue and longest
listen (the longest stretch of others talking without a word from them).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from dialo_intel.models import Line

SPEAKER_COLOURS = 8
WORDS_PER_SECOND = 2.5
SHORTEST_LINE_MS = 1000
MERGE_GAP_MS = 3000            # a speaker's spans this close together draw as one
QUESTION_WINDOW_MS = 5 * 60_000    # questions per five minutes of call; a shorter call counts them as they are
FILLER = re.compile(r"\b(?:u+m+|u+h+|like|you know|sort of|kind of|basically|actually)\b", re.IGNORECASE)


@dataclass(frozen=True)
class SpeakerStats:
    speaker: str
    colour: int
    talk_ms: int
    share: int                 # % of all talk time
    words: int
    questions: int
    asked: int = 0                     # lines ending in a question mark
    questions_per_5min: float = 0.0
    fillers: int = 0                   # um, uh, like, you know, sort of, kind of, basically, actually
    filler_rate: float = 0.0           # filler words per 100 words


@dataclass(frozen=True)
class RepTalk:
    """The Dialo user's own talk numbers on one call."""
    speaker: str
    share: int
    longest_monologue_ms: int
    monologue_seek_s: float
    longest_listen_ms: int
    listen_seek_s: float


@dataclass(frozen=True)
class Span:
    start_pct: float
    width_pct: float
    seek_s: float


@dataclass(frozen=True)
class TimelineRow:
    speaker: SpeakerStats
    spans: tuple[Span, ...]


@dataclass(frozen=True)
class Monologue:
    speaker: str
    ms: int
    seek_s: float


@dataclass(frozen=True)
class CallStats:
    total_ms: int
    speakers: tuple[SpeakerStats, ...]       # most talk first
    rows: tuple[TimelineRow, ...]            # in the same order
    longest: Monologue
    questions: int
    switches: int                            # how often the speaker changed
    rep: RepTalk | None = None               # the Dialo user on the call, when Dialo knows which speaker they are


def clock(ms: int) -> str:
    whole = max(0, int(ms) // 1000)
    hours, rest = divmod(whole, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def speaker_colours(lines: list[Line]) -> dict[str, int]:
    """Colour per speaker, in order of first appearance (the transcript uses the same)."""
    colours: dict[str, int] = {}
    for line in lines:
        colours.setdefault(line.speaker, len(colours) % SPEAKER_COLOURS)
    return colours


def _timed(lines: list[Line]) -> list[tuple[Line, int, int]]:
    ordered = sorted(lines, key=lambda line: line.start_ms)
    out = []
    for index, line in enumerate(ordered):
        guess = max(SHORTEST_LINE_MS, int(len(line.text.split()) / WORDS_PER_SECOND * 1000))
        end = line.start_ms + guess
        if index + 1 < len(ordered) and ordered[index + 1].start_ms > line.start_ms:
            end = min(end, ordered[index + 1].start_ms)
        out.append((line, line.start_ms, end))
    return out


def _questions(text: str) -> int:
    return text.count("?")


def _tally(timed: list[tuple[Line, int, int]]) -> dict[str, dict[str, int]]:
    """Per speaker: talk time, words, question marks, lines ending in one, filler words."""
    found: dict[str, dict[str, int]] = {}
    for line, start, end in timed:
        counts = found.setdefault(line.speaker, {"talk": 0, "words": 0, "questions": 0, "asked": 0, "fillers": 0})
        counts["talk"] += end - start
        counts["words"] += len(line.text.split())
        counts["questions"] += _questions(line.text)
        counts["asked"] += line.text.rstrip().endswith("?")
        counts["fillers"] += len(FILLER.findall(line.text))
    return found


def _speaker(name: str, colour: int, counts: dict[str, int], share: int, total_ms: int) -> SpeakerStats:
    per_window = counts["asked"] * QUESTION_WINDOW_MS / max(total_ms, QUESTION_WINDOW_MS)
    rate = counts["fillers"] * 100 / counts["words"] if counts["words"] else 0.0
    return SpeakerStats(name, colour, counts["talk"], share, counts["words"], counts["questions"],
                        asked=counts["asked"], questions_per_5min=round(per_window, 1), fillers=counts["fillers"],
                        filler_rate=round(rate, 1))


def _listens(runs: list[tuple[str, int, int]], rep: str) -> list[tuple[int, int]]:
    """Stretches of others talking with no word from `rep` in between: (start, end)."""
    out: list[tuple[int, int]] = []
    before = rep
    for who, start, end in runs:
        if who != rep and before != rep:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        elif who != rep:
            out.append((start, end))
        before = who
    return out


def _rep_talk(rep: str | None, runs: list[tuple[str, int, int]], speakers, origin: int) -> RepTalk | None:
    mine = next((s for s in speakers if rep is not None and s.speaker == rep), None)
    if mine is None:
        return None
    talk_start, talk_end = max(((s, e) for who, s, e in runs if who == rep), key=lambda run: run[1] - run[0])
    heard_start, heard_end = max(_listens(runs, rep), key=lambda run: run[1] - run[0], default=(origin, origin))
    return RepTalk(rep, mine.share, talk_end - talk_start, max(0, talk_start - origin) / 1000,
                   heard_end - heard_start, max(0, heard_start - origin) / 1000)


def _runs(timed: list[tuple[Line, int, int]]) -> list[tuple[str, int, int]]:
    """Unbroken talk by one speaker: (speaker, start, end). A pause longer than MERGE_GAP_MS ends it."""
    runs: list[tuple[str, int, int]] = []
    for line, start, end in timed:
        if runs and runs[-1][0] == line.speaker and start - runs[-1][2] <= MERGE_GAP_MS:
            runs[-1] = (line.speaker, runs[-1][1], end)
        else:
            runs.append((line.speaker, start, end))
    return runs


def _spans(runs, speaker: str, origin: int, total: int) -> tuple[Span, ...]:
    merged: list[tuple[int, int]] = []
    for who, start, end in runs:
        if who != speaker:
            continue
        if merged and start - merged[-1][1] <= MERGE_GAP_MS:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return tuple(Span(start_pct=max(0, start - origin) / total * 100, width_pct=max(end - start, 1) / total * 100,
                      seek_s=max(0, start - origin) / 1000) for start, end in merged)


def _shares(talk: dict[str, int]) -> dict[str, int]:
    """Whole percentages that always add up to 100 (largest remainder)."""
    total = sum(talk.values())
    if total <= 0:
        return {s: 0 for s in talk}
    exact = {s: t * 100 / total for s, t in talk.items()}
    shares = {s: int(v) for s, v in exact.items()}
    for s in sorted(exact, key=lambda k: (-(exact[k] - shares[k]), k))[:100 - sum(shares.values())]:
        shares[s] += 1
    return shares


def call_stats(lines: list[Line], source: str, rep: str | None = None) -> CallStats | None:
    """The call's talk numbers. `rep`: the speaker who is the Dialo user on the call, for their own numbers."""
    if not lines:
        return None
    timed = _timed(lines)
    # Whisper times count from the start of the recording; Teams caption times from the first caption
    origin = 0 if source == "whisper" else lines[0].start_ms        # the transcript counts from its first line
    total = max(1, max(end for _line, _start, end in timed) - origin)
    colours = speaker_colours(lines)
    tally = _tally(timed)
    shares = _shares({s: counts["talk"] for s, counts in tally.items()})
    speakers = tuple(sorted((_speaker(s, colours[s], counts, shares[s], total) for s, counts in tally.items()),
                            key=lambda s: (-s.talk_ms, s.speaker)))
    runs = _runs(timed)
    who, start, end = max(runs, key=lambda run: run[2] - run[1])
    switches = sum(1 for before, after in zip(timed, timed[1:]) if before[0].speaker != after[0].speaker)
    return CallStats(total_ms=total, speakers=speakers,
                     rows=tuple(TimelineRow(s, _spans(runs, s.speaker, origin, total)) for s in speakers),
                     longest=Monologue(who, end - start, max(0, start - origin) / 1000),
                     questions=sum(s.questions for s in speakers), switches=switches,
                     rep=_rep_talk(rep, runs, speakers, origin))
