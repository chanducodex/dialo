"""ElevenLabs Scribe batch `POST /v1/speech-to-text`: multipart file, one stateless call per window."""

from __future__ import annotations

import asyncio
import math
from typing import Any

import httpx

from ..config import Settings
from ..models import Transcript, Word
from ._http import Sleep, bad_response, call_provider, json_object, number

URL = "https://api.elevenlabs.io/v1/speech-to-text"

# Scribe is expected to report ISO 639-3 codes; the engine and Dialo use ISO 639-1. Unknown codes pass through.
_ISO3_TO_ISO1 = {
    "eng": "en", "spa": "es", "fra": "fr", "deu": "de", "ita": "it", "por": "pt", "nld": "nl", "pol": "pl",
    "rus": "ru", "ukr": "uk", "tur": "tr", "ara": "ar", "heb": "he", "hin": "hi", "jpn": "ja", "kor": "ko",
    "zho": "zh", "cmn": "zh", "swe": "sv", "dan": "da", "nor": "no", "fin": "fi", "ces": "cs", "ell": "el",
}


class ElevenLabsProvider:
    name = "elevenlabs"
    hosted = True

    def __init__(self, client: httpx.AsyncClient, settings: Settings, *, sleep: Sleep = asyncio.sleep) -> None:
        self._client = client
        self._settings = settings
        self._sleep = sleep
        self.model = settings.elevenlabs_model

    def _fields(self, language: str | None) -> dict[str, str]:
        fields = {
            "model_id": self.model,
            "timestamps_granularity": "word",
            "diarize": "false",
            "tag_audio_events": "false",
        }
        if language and self._settings.language_mode == "pinned":
            fields["language_code"] = language
        return fields

    async def transcribe(self, wav: bytes, *, language: str | None, duration_s: float) -> Transcript:
        fields = self._fields(language)
        headers = {"xi-api-key": self._settings.elevenlabs_api_key}
        # enable_logging=false asks for zero retention; ElevenLabs offers it to enterprise accounts only. It is
        # hard-coded: if the account is refused, the call fails loudly and is never repeated with logging on.
        params = {"enable_logging": "false"}
        response = await call_provider(
            self._client, URL, provider=self.name, settings=self._settings, sleep=self._sleep,
            build=lambda: {
                "params": params, "headers": headers, "data": fields,
                "files": {"file": ("audio.wav", wav, "audio/wav")},
            },
        )
        return _parse(json_object(response, self.name), duration_s)


def _probability(logprob: Any) -> float | None:
    value = number(logprob)
    return None if value is None else min(1.0, max(0.0, math.exp(value)))


def _parse(data: dict[str, Any], duration_s: float) -> Transcript:
    items = data.get("words", [])
    text = data.get("text", "")
    if not isinstance(items, list) or not isinstance(text, str):
        raise bad_response("elevenlabs")

    words: list[Word] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type", "word") != "word":
            continue  # drop spacing and audio events
        token, start, end = item.get("text"), number(item.get("start")), number(item.get("end"))
        if not isinstance(token, str) or not token.strip() or start is None or end is None:
            continue
        words.append(Word(token.strip(), start, max(end, start), _probability(item.get("logprob"))))

    code = data.get("language_code")
    language = (_ISO3_TO_ISO1.get(code.lower(), code.lower()) if isinstance(code, str) and code else None)
    return Transcript(
        words=tuple(words),
        language=language,
        language_probability=number(data.get("language_probability")),
        duration=duration_s,  # the API does not report one; the WAV's own length is exact
        text=text.strip(),
    )
