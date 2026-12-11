"""Deepgram pre-recorded `POST /v1/listen`: raw WAV body, one stateless call per window."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from ..config import Settings
from ..errors import AdapterError
from ..keyterms import KeytermSource, supports_keyterms
from ..logsafe import log_event
from ..models import Transcript, Word
from ._http import Sleep, bad_response, call_provider, json_object, number

URL = "https://api.deepgram.com/v1/listen"
log = logging.getLogger("stt_adapter.provider")


class DeepgramProvider:
    name = "deepgram"
    hosted = True

    def __init__(self, client: httpx.AsyncClient, settings: Settings, *, sleep: Sleep = asyncio.sleep) -> None:
        self._client = client
        self._settings = settings
        self._sleep = sleep
        self.model = settings.deepgram_model
        self._keyterms = KeytermSource(settings.keyterms, settings.keyterms_file)
        self._refused_terms: tuple[str, ...] = ()  # a list Deepgram refused: left out until the list changes

    def _params(self, language: str | None) -> dict[str, str | list[str]]:
        params: dict[str, str | list[str]] = {
            "model": self.model,
            "utterances": "true",
            "smart_format": "true",
            "mip_opt_out": "true",  # Deepgram's opt-out of model improvement: always on, never a client option
        }
        if language and self._settings.language_mode == "pinned":
            params["language"] = language
        else:
            params["detect_language"] = "true"
        terms = self._keyterms.terms() if supports_keyterms(self.model) else ()
        if terms and terms != self._refused_terms:
            params["keyterm"] = list(terms)  # repeated, one term each: a joined list would boost nothing
        return params

    async def transcribe(self, wav: bytes, *, language: str | None, duration_s: float) -> Transcript:
        params = self._params(language)
        try:
            response = await self._listen(params, wav)
        except AdapterError as error:
            # Key terms only help: a request Deepgram refuses with them (over its token limit, say) is sent again
            # without them, so the list can never stop transcription. When that one goes through, the list was the
            # problem: it stays out of later requests until it changes.
            if "keyterm" not in params or error.code != "provider_rejected_request":
                raise
            log_event(log, logging.WARNING, "keyterms_refused", provider=self.name, ok=False)
            response = await self._listen({k: v for k, v in params.items() if k != "keyterm"}, wav)
            self._refused_terms = tuple(params["keyterm"])
        return _parse(json_object(response, self.name), duration_s)

    async def _listen(self, params: dict[str, str | list[str]], wav: bytes) -> httpx.Response:
        headers = {"Authorization": f"Token {self._settings.deepgram_api_key}", "Content-Type": "audio/wav"}
        return await call_provider(
            self._client, URL, provider=self.name, settings=self._settings, sleep=self._sleep,
            build=lambda: {"params": params, "headers": headers, "content": wav},
        )


def _words(items: Any) -> tuple[Word, ...]:
    out: list[Word] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        token = item.get("punctuated_word") or item.get("word")
        start, end = number(item.get("start")), number(item.get("end"))
        if not isinstance(token, str) or not token.strip() or start is None or end is None:
            continue
        out.append(Word(token.strip(), start, max(end, start), number(item.get("confidence"))))
    return tuple(out)


def _parse(data: dict[str, Any], duration_s: float) -> Transcript:
    try:
        results = data["results"]
        channel = results["channels"][0]
        alternative = channel["alternatives"][0]
    except (KeyError, IndexError, TypeError):
        raise bad_response("deepgram") from None
    if not isinstance(channel, dict) or not isinstance(alternative, dict):
        raise bad_response("deepgram")

    words = _words(alternative.get("words"))
    if not words:
        # Utterance-level words, if the channel carried none.
        for utterance in results.get("utterances") or []:
            words += _words(utterance.get("words") if isinstance(utterance, dict) else None)

    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    language = channel.get("detected_language")
    transcript = alternative.get("transcript")
    return Transcript(
        words=words,
        language=language if isinstance(language, str) and language else None,
        language_probability=number(channel.get("language_confidence")),
        duration=number(metadata.get("duration")) or duration_s,
        text=transcript.strip() if isinstance(transcript, str) else "",
    )

