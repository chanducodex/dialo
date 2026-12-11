import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import PATH, TOKEN, engine_multipart, make_wav, post_transcription, settings_for, silence_pcm, tone_pcm
from stt_adapter.app import create_app
from stt_adapter.models import Transcript, Word

WAV = make_wav(tone_pcm(2.0))


class CountingProvider:
    name = "stub"
    hosted = False
    model = "stub"

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.calls = 0
        self.active = 0
        self.peak = 0

    async def transcribe(self, wav, *, language, duration_s):
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            return Transcript(words=(Word("Hi.", 0.0, 0.3, 0.9),), language="en", duration=duration_s)
        finally:
            self.active -= 1


def client_for(provider, **overrides):
    return TestClient(create_app(settings_for("fake", **overrides), provider=provider), raise_server_exceptions=False)


# ------------------------------------------------------------------ auth


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token-value-1234567890"}, {"Authorization": f"Basic {TOKEN}"},
     {"Authorization": TOKEN}, {"Authorization": "Bearer "}],
)
def test_auth_is_required_and_provider_is_never_called(headers):
    p = CountingProvider()
    body, ctype = engine_multipart(WAV)
    r = client_for(p).post(PATH, content=body, headers={"Content-Type": ctype, **headers})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert p.calls == 0


def test_correct_token_is_accepted():
    p = CountingProvider()
    assert post_transcription(client_for(p), WAV).status_code == 200
    assert p.calls == 1


def test_health_does_not_need_auth_but_transcription_does():
    c = client_for(CountingProvider())
    assert c.get("/health").status_code == 200
    assert post_transcription(c, WAV, token=None).status_code == 401


def test_token_comparison_is_constant_time_compare():
    import inspect

    from stt_adapter import app

    assert "compare_digest" in inspect.getsource(app)


# ------------------------------------------------------------------ size and duration limits


def test_declared_content_length_over_the_limit_is_413_without_reading():
    p = CountingProvider()
    c = client_for(p, max_audio_bytes=50_000)
    r = post_transcription(c, make_wav(tone_pcm(3.0)))  # ~96 kB
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "payload_too_large"
    assert p.calls == 0


def test_chunked_body_without_content_length_is_still_capped():
    p = CountingProvider()
    c = client_for(p, max_audio_bytes=50_000)
    body, ctype = engine_multipart(make_wav(tone_pcm(3.0)))

    def chunks():
        for i in range(0, len(body), 8192):
            yield body[i : i + 8192]

    r = c.post(PATH, content=chunks(), headers={"Content-Type": ctype, "Authorization": f"Bearer {TOKEN}"})
    assert "content-length" not in r.request.headers
    assert r.status_code == 413
    assert p.calls == 0


def test_audio_over_the_duration_limit_is_413():
    p = CountingProvider()
    r = post_transcription(client_for(p), make_wav(silence_pcm(36.0)))
    assert r.status_code == 413 and r.json()["error"]["code"] == "audio_too_long"
    assert p.calls == 0


def test_audio_at_the_default_limit_is_accepted():
    p = CountingProvider()
    assert post_transcription(client_for(p), make_wav(silence_pcm(35.0))).status_code == 200


def test_many_form_fields_are_refused():
    boundary = "B"
    parts = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="f{i}"\r\n\r\nx\r\n'.encode() for i in range(40)
    )
    body = parts + f"--{boundary}--\r\n".encode()
    r = client_for(CountingProvider()).post(
        PATH, content=body, headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 400


def test_oversized_text_field_is_refused():
    body, ctype = engine_multipart(WAV, prompt="p" * 200_000)
    r = client_for(CountingProvider()).post(
        PATH, content=body, headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": ctype})
    assert r.status_code == 400


# ------------------------------------------------------------------ bounded concurrency and timeouts


@pytest.mark.anyio
async def test_concurrency_never_exceeds_the_limit():
    p = CountingProvider(delay=0.05)
    app = create_app(settings_for("fake", max_concurrency=2, queue_wait_seconds=5.0), provider=p)
    body, ctype = engine_multipart(WAV)
    headers = {"Content-Type": ctype, "Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        rs = await asyncio.gather(*(c.post(PATH, content=body, headers=headers) for _ in range(8)))
    assert all(r.status_code == 200 for r in rs)
    assert p.calls == 8
    assert p.peak == 2


@pytest.mark.anyio
async def test_queue_wait_expiry_is_429_with_retry_after():
    p = CountingProvider(delay=0.3)
    app = create_app(settings_for("fake", max_concurrency=1, queue_wait_seconds=0.05), provider=p)
    body, ctype = engine_multipart(WAV)
    headers = {"Content-Type": ctype, "Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        rs = await asyncio.gather(*(c.post(PATH, content=body, headers=headers) for _ in range(2)))
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 429]
    busy = next(r for r in rs if r.status_code == 429)
    assert busy.json()["error"]["code"] == "adapter_busy"
    assert busy.headers["retry-after"] == "1"
    assert p.calls == 1


def test_a_hung_provider_is_cut_off_with_504():
    p = CountingProvider(delay=5.0)
    r = post_transcription(client_for(p, total_timeout_seconds=0.1, provider_timeout_seconds=0.1), WAV)
    assert r.status_code == 504
    assert r.json()["error"]["code"] == "provider_timeout"
    assert r.json()["error"]["provider"] == "stub"


def test_slot_is_released_after_a_failure():
    p = CountingProvider(delay=5.0)
    c = client_for(p, max_concurrency=1, total_timeout_seconds=0.1, provider_timeout_seconds=0.1, queue_wait_seconds=0.5)
    assert post_transcription(c, WAV).status_code == 504
    assert post_transcription(c, WAV).status_code == 504  # would be 429 if the slot leaked
