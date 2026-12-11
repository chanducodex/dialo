"""Transcript downloads: plain text, SRT and WebVTT subtitles, and JSON."""
from __future__ import annotations

import json

from dialo_intel.meeting_view import display_title
from dialo_intel.models import Line, MeetingRef

LAST_CUE_MS = 4000          # a cue with no next line still needs an end time
FORMATS = {"txt": "text/plain", "srt": "application/x-subrip", "vtt": "text/vtt", "json": "application/json"}


def _offsets(lines: list[Line], source: str = "") -> list[tuple[int, int, Line]]:
    """(start, end) in ms, each line ending where the next one starts. Whisper times count from the start
    of the recording already; caption times are clock times, so they count from the first caption."""
    if not lines:
        return []
    lines = sorted(lines, key=lambda line: line.start_ms)
    origin = 0 if source == "whisper" else lines[0].start_ms
    starts = [max(0, line.start_ms - origin) for line in lines]
    ends = [max(starts[i] + 500, starts[i + 1]) for i in range(len(starts) - 1)] + [starts[-1] + LAST_CUE_MS]
    return list(zip(starts, ends, lines))


def _clock(ms: int, separator: str) -> str:
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _cue_text(text: str) -> str:
    """Text a subtitle player won't read as markup or as a timing line."""
    return _one_line(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("-->", "->")


def to_txt(ref: MeetingRef, lines: list[Line], source: str = "") -> str:
    title = display_title(ref.title, ref.platform, ref.started_at)       # never the engine's meeting id
    body = [f"[{_clock(start, '.')[:8]}] {line.speaker}: {_one_line(line.text)}"
            for start, _end, line in _offsets(lines, source)]
    return "\n".join([title, *([f"Started {ref.started_at:%Y-%m-%d %H:%M} UTC"] if ref.started_at else []), "", *body]) + "\n"


def to_srt(ref: MeetingRef, lines: list[Line], source: str = "") -> str:
    cues = [f"{n}\n{_clock(start, ',')} --> {_clock(end, ',')}\n{_cue_text(line.speaker)}: {_cue_text(line.text)}\n"
            for n, (start, end, line) in enumerate(_offsets(lines, source), start=1)]
    return "\n".join(cues)


def to_vtt(ref: MeetingRef, lines: list[Line], source: str = "") -> str:
    cues = [f"{_clock(start, '.')} --> {_clock(end, '.')}\n<v {_cue_text(line.speaker)}>{_cue_text(line.text)}\n"
            for start, end, line in _offsets(lines, source)]
    return "WEBVTT\n\n" + "\n".join(cues)


def to_json(ref: MeetingRef, lines: list[Line], source: str = "") -> str:
    return json.dumps({"meeting": json.loads(ref.model_dump_json()),
                       "lines": [{"speaker": line.speaker, "text": line.text, "start_ms": start, "end_ms": end}
                                 for start, end, line in _offsets(lines, source)]}, indent=2, ensure_ascii=False)


EXPORTERS = {"txt": to_txt, "srt": to_srt, "vtt": to_vtt, "json": to_json}


def export(fmt: str, ref: MeetingRef, lines: list[Line], source: str = "") -> str:
    if fmt not in EXPORTERS:
        raise ValueError(f"Unknown transcript format: {fmt}")
    return EXPORTERS[fmt](ref, lines, source)
