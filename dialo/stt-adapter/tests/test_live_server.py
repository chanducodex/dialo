"""Through a real socket: an early refusal must arrive as JSON, not as a reset connection.

TestClient does not model this. A server that replies before reading the body and then closes the socket
shows the client a connection reset on some platforms, which the engine would read as a network fault
(retried) instead of a typed 401/413.
"""

import socket
import threading
import time

import httpx
import pytest
import uvicorn

from helpers import PATH, TOKEN, engine_multipart, make_wav, settings_for, silence_pcm, tone_pcm
from stt_adapter.app import create_app


@pytest.fixture(scope="module")
def server():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(create_app(settings_for("fake", max_audio_bytes=1_500_000)), host="127.0.0.1", port=port,
                            log_config=None)
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(timeout=5)


def test_a_normal_request_works_over_a_socket(server):
    body, ctype = engine_multipart(make_wav(tone_pcm(1.0)), response_format="json")
    r = httpx.post(server + PATH, content=body, headers={"Content-Type": ctype, "Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200


CRLF = chr(13) + chr(10)


def raw_post(server: str, body: bytes, headers: dict[str, str]) -> bytes:
    """Send the whole request, then read the reply to EOF over a bare socket (no client-side buffering help)."""
    host, port = server.removeprefix("http://").split(":")
    lines = [f"POST {PATH} HTTP/1.1", "Host: t", f"Content-Length: {len(body)}", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    head = CRLF.join(lines) + CRLF + CRLF
    with socket.create_connection((host, int(port)), timeout=10) as s:
        s.sendall(head.encode() + body)
        reply = b""
        while chunk := s.recv(65536):
            reply += chunk
    return reply


def test_unauthorised_large_upload_gets_a_clean_401(server):
    body, ctype = engine_multipart(make_wav(silence_pcm(30.0)))  # 960 kB, the engine's largest window
    reply = raw_post(server, body, {"Content-Type": ctype})
    assert reply.startswith(b"HTTP/1.1 401")
    assert b'"code":"unauthorized"' in reply


def test_oversized_upload_gets_a_clean_413(server):
    body, ctype = engine_multipart(make_wav(silence_pcm(52.0)))  # 1.66 MB > 1.5 MB + overhead, under the drain cap
    reply = raw_post(server, body, {"Content-Type": ctype, "Authorization": f"Bearer {TOKEN}"})
    assert reply.startswith(b"HTTP/1.1 413")
    assert b'"code":"payload_too_large"' in reply
