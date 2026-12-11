import struct

import pytest

from helpers import make_wav, silence_pcm, tone_pcm
from stt_adapter.errors import AdapterError
from stt_adapter.wavcheck import inspect_wav, pcm_data


def test_valid_wav_reports_duration():
    info = inspect_wav(make_wav(tone_pcm(2.0)), max_seconds=35)
    assert info.duration_s == pytest.approx(2.0)
    assert info.sample_rate == 16000


def test_not_riff_is_415():
    with pytest.raises(AdapterError) as e:
        inspect_wav(b"ID3\x04" + b"\x00" * 100, max_seconds=35)
    assert (e.value.status, e.value.code) == (415, "unsupported_audio")


def test_truncated_header_is_415():
    with pytest.raises(AdapterError) as e:
        inspect_wav(b"RIFF\x00\x00", max_seconds=35)
    assert e.value.status == 415


@pytest.mark.parametrize(
    "kwargs",
    [{"channels": 2}, {"rate": 8000}, {"bits": 8}, {"fmt": 3}],
)
def test_wrong_format_is_415(kwargs):
    with pytest.raises(AdapterError) as e:
        inspect_wav(make_wav(silence_pcm(1.0), **kwargs), max_seconds=35)
    assert e.value.status == 415
    assert "16 kHz mono 16-bit PCM" in e.value.message


def test_empty_audio_is_400():
    with pytest.raises(AdapterError) as e:
        inspect_wav(make_wav(b""), max_seconds=35)
    assert (e.value.status, e.value.code) == (400, "empty_audio")


def test_too_long_is_413():
    with pytest.raises(AdapterError) as e:
        inspect_wav(make_wav(silence_pcm(36.0)), max_seconds=35)
    assert (e.value.status, e.value.code) == (413, "audio_too_long")


def test_extra_chunks_before_data_are_skipped():
    pcm = tone_pcm(1.0)
    plain = make_wav(pcm)
    fmt_chunk = plain[12:36]
    list_chunk = b"LIST" + struct.pack("<I", 4) + b"INFO"
    wav = b"RIFF" + struct.pack("<I", 0) + b"WAVE" + fmt_chunk + list_chunk + b"data" + struct.pack("<I", len(pcm)) + pcm
    assert inspect_wav(wav, max_seconds=35).duration_s == pytest.approx(1.0)
    assert pcm_data(wav) == pcm


def test_streaming_header_with_unknown_data_size_uses_actual_bytes():
    pcm = tone_pcm(1.5)
    wav = bytearray(make_wav(pcm))
    wav[40:44] = struct.pack("<I", 0xFFFFFFFF)
    assert inspect_wav(bytes(wav), max_seconds=35).duration_s == pytest.approx(1.5)
    assert pcm_data(bytes(wav)) == pcm


def test_declared_size_larger_than_payload_is_clamped():
    pcm = tone_pcm(1.0)
    wav = bytearray(make_wav(pcm))
    wav[40:44] = struct.pack("<I", len(pcm) + 5000)
    assert inspect_wav(bytes(wav), max_seconds=35).duration_s == pytest.approx(1.0)
