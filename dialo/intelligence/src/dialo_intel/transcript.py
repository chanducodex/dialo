"""Build the meeting transcript Dialo analyses, from the engine's Whisper segments or Teams captions."""
from __future__ import annotations

from dialo_intel.models import Line

UNKNOWN = "Unknown speaker"


def lines_from_engine_segments(segments: list[dict]) -> list[Line]:
    """Confirmed Whisper segments from the engine's transcript API, in time order."""
    lines = []
    for segment in segments:
        text = (segment.get("text") or "").strip()
        if not text or segment.get("completed") is False:
            continue
        start = float(segment.get("start") or 0)
        lines.append(Line(speaker=(segment.get("speaker") or "").strip() or UNKNOWN,
                          text=text, start_ms=int(start * 1000)))
    return sorted(lines, key=lambda line: line.start_ms)


def word_count(lines: list[Line]) -> int:
    return sum(len(line.text.split()) for line in lines)


def choose_transcript(whisper: list[Line], captions: list[Line]) -> tuple[str, list[Line]]:
    """Use whichever source captured more of the meeting.

    Teams audio for an anonymous bot is occasionally silent on a join; the captions then carry the
    meeting. When both work, captions win ties because they carry punctuation and reliable names.
    """
    if captions and word_count(captions) >= word_count(whisper):
        return "teams-captions", captions
    if whisper:
        return "whisper", whisper
    return "none", []


def rename_speakers(lines: list[Line], names: dict[str, str]) -> list[Line]:
    """The lines with each named speaker label replaced by the person's name; other labels stay as they are."""
    if not names:
        return list(lines)
    return [line.model_copy(update={"speaker": names[line.speaker]}) if names.get(line.speaker) else line
            for line in lines]


def render_for_prompt(lines: list[Line]) -> str:
    """'[mm:ss] Speaker: text' per line, timed from the first line."""
    if not lines:
        return ""
    origin = lines[0].start_ms
    out = []
    for line in lines:
        seconds = max(0, (line.start_ms - origin) // 1000)
        out.append(f"[{seconds // 60:02d}:{seconds % 60:02d}] {line.speaker}: {line.text}")
    return "\n".join(out)
