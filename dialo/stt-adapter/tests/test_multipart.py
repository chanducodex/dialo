"""The upload must stay in memory: audio is never written to disk by the adapter."""

import pytest
from starlette.datastructures import Headers

from helpers import engine_multipart, make_wav, silence_pcm
from stt_adapter.multipart import parse_upload


async def _stream(body: bytes, chunk: int = 16384):
    for i in range(0, len(body), chunk):
        yield body[i : i + chunk]


@pytest.mark.anyio
async def test_large_upload_never_rolls_over_to_a_temp_file():
    wav = make_wav(silence_pcm(36.0))  # 1.15 MB, above Starlette's 1 MiB spool default
    body, ctype = engine_multipart(wav, language="en", prompt="hi")
    form = await parse_upload(Headers({"content-type": ctype}), _stream(body))
    upload = form["file"]
    assert upload.file._rolled is False
    assert await upload.read() == wav
    assert form["language"] == "en"
    assert form["prompt"] == "hi"


@pytest.mark.anyio
async def test_second_file_part_is_rejected():
    body, ctype = engine_multipart(b"abc")
    extra = body.replace(b"--" + b"----FormBoundarylx4k2m9--", b"") + (
        b'------FormBoundarylx4k2m9\r\nContent-Disposition: form-data; name="file2"; filename="b.wav"\r\n\r\nzzz\r\n'
        b"------FormBoundarylx4k2m9--\r\n"
    )
    from stt_adapter.errors import AdapterError

    with pytest.raises(AdapterError) as e:
        await parse_upload(Headers({"content-type": ctype}), _stream(extra))
    assert e.value.status == 400
