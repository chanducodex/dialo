"""A faithful Python port of the engine's per-speaker confirm loop (speaker-streams.ts), driven over HTTP.

Port notes (source: gmeet-pipeline/src/speaker-streams.ts, buffer/src/local-agreement.ts):
  * every `tick_frames` (2 s) the WHOLE unconfirmed buffer is re-sent, with `prompt` = last confirmed text;
  * windows below the RMS gate are not sent;
  * words = all segment texts split on whitespace; prefix = longest common word prefix with the previous result;
  * confirm only when 0 < prefix < len(words); only segments entirely inside the prefix confirm;
  * the window then advances to the end of the last confirmed segment and the agreement state resets;
  * when the turn closes, one final submit is emitted whole.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from helpers import FRAME_BYTES, FRAME_SAMPLES, SAMPLE_RATE, make_wav, post_transcription


def words_of(text: str) -> list[str]:
    return text.split()


def common_prefix(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def is_silent(pcm: bytes) -> bool:
    return not any(pcm)


@dataclass
class ReplayResult:
    confirmed: list[str] = field(default_factory=list)  # segment texts confirmed mid-turn
    flushed: list[str] = field(default_factory=list)  # emitted by the final submit
    requests: int = 0
    sent_s: float = 0.0
    ticks: int = 0
    prompts: list[str] = field(default_factory=list)
    steps: list[list[str]] = field(default_factory=list)  # confirmed words after each confirm

    @property
    def all_words(self) -> list[str]:
        return words_of(" ".join(self.confirmed + self.flushed))


def replay(client, frames: list[bytes], *, tick_frames: int = 5, language: str = "en") -> ReplayResult:
    result = ReplayResult()
    pcm = b"".join(frames)
    total = len(frames)
    window_start = 0  # in frames
    end = 0
    last_words: list[str] = []
    last_confirmed_text = ""

    def submit(window_frames_pcm: bytes):
        result.requests += 1
        result.sent_s += len(window_frames_pcm) / (2 * SAMPLE_RATE)
        result.prompts.append(last_confirmed_text)
        r = post_transcription(
            client, make_wav(window_frames_pcm), language=language, prompt=last_confirmed_text or None,
            response_format="verbose_json",
        )
        assert r.status_code == 200, r.text
        return r.json()

    while end < total:
        end = min(end + tick_frames, total)
        result.ticks += 1
        window = pcm[window_start * FRAME_BYTES : end * FRAME_BYTES]
        if is_silent(window):
            continue
        data = submit(window)
        segments = data["segments"]
        current = [w for s in segments for w in words_of(s["text"])]
        prefix = common_prefix(current, last_words)
        last_words = current
        if 0 < prefix < len(current):
            remaining, count = prefix, 0
            for seg in segments:
                n = len(words_of(seg["text"]))
                if remaining >= n:
                    remaining -= n
                    count += 1
                else:
                    break
            if count:
                for seg in segments[:count]:
                    result.confirmed.append(seg["text"].strip())
                    last_confirmed_text = seg["text"].strip()
                result.steps.append(words_of(" ".join(result.confirmed)))
                # the fake's words tile whole frames, so segment ends land on the frame grid
                window_start += round(segments[count - 1]["end"] * SAMPLE_RATE / FRAME_SAMPLES)
                last_words = []

    # turn closes: idle flush emits whatever is left, whole
    tail = pcm[window_start * FRAME_BYTES : total * FRAME_BYTES]
    if tail and not is_silent(tail):
        data = submit(tail)
        text = " ".join(s["text"].strip() for s in data["segments"])
        if text:
            result.flushed.append(text)
    return result
