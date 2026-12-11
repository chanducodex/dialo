"""Times are shown in the reader's own time zone (their browser's), else the server's; Teams captions are timed from
the meeting's start; saved caption files are read per meeting."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import available_timezones

import pytest

from dialo_intel.engine_client import CaptionsFolder
from dialo_intel.models import Line
from dialo_intel.segment_time import has_clock_time, lines_in_meeting_time
from dialo_intel.user_tz import TZ_COOKIE, as_datetime, format_local, request_zone, server_zone, zone_named
from dialo_intel.web_common import local_time

STAMP = "2026-12-08T19:32:00"              # stored times are UTC
needs_zones = pytest.mark.skipif(not available_timezones(), reason="no time zone database on this machine")


def _request(zone: str | None):
    return SimpleNamespace(cookies={TZ_COOKIE: zone} if zone is not None else {})


@needs_zones
def test_only_real_zone_names_are_accepted():
    assert zone_named("Asia/Kolkata") is not None
    assert zone_named("America/Argentina/Buenos_Aires") is not None
    for bad in ("", "UTC; rm", "../etc/passwd", "Asia/Nowhere", "A" * 80, None, 5, "/Asia"):
        assert zone_named(bad) is None, bad


@needs_zones
def test_the_browser_zone_wins_and_a_bad_or_missing_one_falls_back(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    assert str(request_zone(_request("America/New_York"))) == "America/New_York"
    assert str(request_zone(_request("America%2FNew_York"))) == "America/New_York"      # as the cookie arrives
    assert str(request_zone(_request("Mars/Base"))) == "Asia/Kolkata"
    assert str(request_zone(_request(None))) == "Asia/Kolkata"
    assert str(server_zone()) == "Asia/Kolkata"


def test_stored_times_read_as_utc():
    assert as_datetime(STAMP) == datetime(2026, 12, 8, 19, 32, tzinfo=timezone.utc)
    assert as_datetime("2026-12-08T19:32:00Z") == datetime(2026, 12, 8, 19, 32, tzinfo=timezone.utc)
    assert as_datetime(datetime(2026, 12, 8, 19, 32)).tzinfo == timezone.utc
    for bad in (None, "", "yesterday", 5):
        assert as_datetime(bad) is None


@needs_zones
def test_times_print_in_the_readers_zone():
    assert format_local(STAMP, zone_named("Asia/Kolkata")) == "09 Dec 2026, 01:02"
    assert format_local(STAMP, zone_named("America/New_York"), "%H:%M") == "14:32"
    assert format_local(None, zone_named("Asia/Kolkata"), missing="never") == "never"


@needs_zones
def test_the_template_filter_uses_the_request_cookie(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    assert local_time({"request": _request("Asia/Kolkata")}, STAMP, "%H:%M") == "01:02"
    assert local_time({}, STAMP, "%H:%M") == "19:32"                         # no request: the server's zone
    assert local_time({"request": _request(None)}, "", missing="never") == "never"


def test_captions_with_clock_time_are_timed_from_the_meeting_start():
    start = 1_796_740_000.0
    lines = [Line(speaker="A", text="hi", start_ms=int((start + 12.5) * 1000)),
             Line(speaker="B", text="yo", start_ms=int((start + 70) * 1000))]
    assert has_clock_time(lines) and not has_clock_time([Line(speaker="A", text="x", start_ms=4000)])
    timed = lines_in_meeting_time(lines, start)
    assert [line.start_ms for line in timed] == [12_500, 70_000]
    assert lines[0].start_ms > 10 ** 12                                        # the input is untouched
    assert [line.start_ms for line in lines_in_meeting_time(lines, None)] == [0, 57_500]   # first line is the zero


def test_saved_caption_files_are_read_per_meeting(tmp_path):
    folder = tmp_path / "13"
    folder.mkdir()
    records = [{"type": "sidecar_header", "v": 1},
               {"type": "caption", "t": 1_796_740_338_768, "name": "Ana", "text": "Hello there"},
               {"type": "caption", "t": 1_796_740_339_705, "name": "Ana", "text": "Hello there, everyone"},
               {"type": "caption", "t": 1_796_740_350_000, "name": "Raj", "text": "Hi Ana"}]
    (folder / "s1.captions.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\nnot json\n",
                                              encoding="utf-8")
    (folder / ".s2.captions.jsonl.part").write_text(json.dumps(records[1]), encoding="utf-8")   # mid-copy: ignored
    captions = CaptionsFolder(tmp_path)
    lines = captions.lines(13)
    assert [(l.speaker, l.text) for l in lines] == [("Ana", "Hello there, everyone"), ("Raj", "Hi Ana")]
    assert captions.lines(14) == []
