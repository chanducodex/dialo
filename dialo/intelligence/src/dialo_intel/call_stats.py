"""Who talked, for how long and when, worked out from the transcript (no AI, no cost).

Transcript lines carry a start time only, so each line's length is estimated from its words (about 150
words a minute) and never runs past the next line. The same speaker colours as the transcript are used,
and every timeline span knows where to seek in the recording.
"""
from __future__ import annotations

from dataclasses import dataclass

from dialo_intel.models import Line

SPEAKER_COLOURS = 8
WORDS_PER_SECOND = 2.5
SHORTEST_LINE_MS = 1000
MERGE_GAP_MS = 3000            # a speaker's spans this close together draw as one


@dataclass(frozen=True)
class SpeakerStats:
    speaker: str
    colour: int
    talk_ms: int
    share: int                 # % of all talk time
    words: int
    questions: int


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


def call_stats(lines: list[Line], source: str) -> CallStats | None:
    if not lines:
        return None
    timed = _timed(lines)
    # Whisper times count from the start of the recording; Teams caption times from the first caption
    origin = 0 if source == "whisper" else lines[0].start_ms        # the transcript counts from its first line
    total = max(1, max(end for _line, _start, end in timed) - origin)
    colours = speaker_colours(lines)
    talk: dict[str, int] = {}
    words: dict[str, int] = {}
    asked: dict[str, int] = {}
    for line, start, end in timed:
        talk[line.speaker] = talk.get(line.speaker, 0) + (end - start)
        words[line.speaker] = words.get(line.speaker, 0) + len(line.text.split())
        asked[line.speaker] = asked.get(line.speaker, 0) + _questions(line.text)
    shares = _shares(talk)
    speakers = tuple(sorted((SpeakerStats(s, colours[s], talk[s], shares[s], words[s], asked[s])
                             for s in talk), key=lambda s: (-s.talk_ms, s.speaker)))
    runs = _runs(timed)
    who, start, end = max(runs, key=lambda run: run[2] - run[1])
    switches = sum(1 for before, after in zip(timed, timed[1:]) if before[0].speaker != after[0].speaker)
    return CallStats(total_ms=total, speakers=speakers,
                     rows=tuple(TimelineRow(s, _spans(runs, s.speaker, origin, total)) for s in speakers),
                     longest=Monologue(who, end - start, max(0, start - origin) / 1000),
                     questions=sum(asked.values()), switches=switches)
