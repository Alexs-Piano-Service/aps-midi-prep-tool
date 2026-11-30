"""Live capture evidence is distinct from decoded sector locations."""

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from aps_midi_prep_tool_app.disk_session_worker import DiskSessionLoadWorker


def _read_lines(lines, *, disk_format="ibm.720", raw=False):
    state = {
        "disk_format": image.GW_FORMAT_BY_KEY.get(disk_format),
        "total_tracks": image._gw_expected_track_total(disk_format),
        "raw_capture": raw,
    }
    events = []
    for line in lines:
        image._handle_gw_read_progress_line(lambda *event: events.append(event), state, line)
    return events, state


@pytest.mark.parametrize("key,cylinders,heads,sectors", [
    ("ibm.160", 40, 1, 8), ("ibm.180", 40, 1, 9),
    ("ibm.320", 40, 2, 8), ("ibm.360", 40, 2, 9),
    ("ibm.720", 80, 2, 9), ("ibm.800", 80, 2, 10),
    ("ibm.1200", 80, 2, 15), ("ibm.1440", 80, 2, 18),
    ("ibm.2880", 80, 2, 36),
])
def test_selected_format_supplies_physical_geometry(key, cylinders, heads, sectors):
    assert image.greaseweazle_read_geometry(image.DISK_FORMAT_BY_KEY[key]) == {
        "disk_format": key, "cylinders": cylinders, "heads": heads, "sectors_per_track": sectors,
    }


def test_unknown_geometry_does_not_invent_sectors():
    assert image.greaseweazle_read_geometry(None) == {
        "disk_format": "", "cylinders": 0, "heads": 0, "sectors_per_track": 0,
    }


def test_macintosh_800_geometry_has_five_sector_zones():
    geometry = image.greaseweazle_read_geometry(image.GW_FORMAT_BY_KEY["mac.800"])
    assert geometry == {
        "disk_format": "mac.800", "cylinders": 80, "heads": 2, "sectors_per_track": 0,
        "sectors_per_cylinder": (12,) * 16 + (11,) * 16 + (10,) * 16 + (9,) * 16 + (8,) * 16,
    }
    assert sum(geometry["sectors_per_cylinder"]) * geometry["heads"] == 1600
    assert "mac.800" not in image.DISK_FORMAT_TRACK_LAYOUTS


@pytest.mark.parametrize("cylinder,sectors", [(0, 12), (16, 11), (32, 10), (48, 9), (79, 8)])
@pytest.mark.parametrize("raw", [False, True])
def test_macintosh_progress_carries_zoned_sector_geometry(cylinder, sectors, raw):
    status = "Raw Flux (123 flux)" if raw else f"Macintosh GCR ({sectors}/{sectors} sectors)"
    events, _state = _read_lines([f"T{cylinder}.1: {status}"], disk_format="mac.800", raw=raw)
    detail = events[-1][2].greaseweazle_progress
    assert detail["cylinders"] == 80
    assert detail["heads"] == 2
    assert detail["total_tracks"] == 160
    assert detail["sectors_per_track"] == 0
    assert detail["sectors_per_cylinder"][cylinder] == sectors
    assert detail["track"] == {
        "cylinder": cylinder, "head": 1, "found": None if raw else sectors, "total": sectors,
    }
    assert detail["raw_capture"] is raw


def test_macintosh_missing_sector_diagnostic_uses_current_zone():
    events, _state = _read_lines(["T32.1: Giving up: 1 sectors missing"], disk_format="mac.800")
    assert events[-1][2].greaseweazle_progress["track"] == {
        "cylinder": 32, "head": 1, "found": 9, "total": 10,
    }


def test_retries_update_same_track_even_when_protection_message_stays_the_same():
    events, state = _read_lines([
        "Reading c=0-79:h=0-1 revs=3",
        "T0.0: IBM MFM (8/9 sectors) from Raw Flux (123 flux)",
        "T0.0: IBM MFM (9/9 sectors) from Raw Flux (123 flux)",
        "T0.1: IBM MFM (9/9 sectors) from Raw Flux (123 flux)",
    ])
    details = [message.greaseweazle_progress for _step, _total, message in events]
    assert [detail["completed_tracks"] for detail in details] == [0, 1, 1, 2]
    assert [detail["reset"] for detail in details] == [True, False, False, False]
    assert details[1]["track"] == {"cylinder": 0, "head": 0, "found": 8, "total": 9}
    assert details[2]["track"] == {"cylinder": 0, "head": 0, "found": 9, "total": 9}
    assert details[3]["track"] == {"cylinder": 0, "head": 1, "found": 9, "total": 9}
    assert len(state["seen_tracks"]) == 2
    assert str(events[1][2]) == str(events[2][2])


@pytest.mark.parametrize("first_result", [None, "T0.0: IBM MFM (8/9 sectors) from Raw Flux (123 flux)"])
def test_giving_up_reports_missing_sector_count_instead_of_found_count(first_result):
    transcript = ["Reading c=0-79:h=0-1 revs=2.5"]
    if first_result:
        transcript.append(first_result)
    transcript.append("T0.0: Giving up: 1 sectors missing")
    events, _state = _read_lines(transcript)
    detail = events[-1][2].greaseweazle_progress
    assert detail["track"] == {"cylinder": 0, "head": 0, "found": 8, "total": 9}
    assert detail["completed_tracks"] == 1


@pytest.mark.parametrize("revs", ["1.1", "2.0", "2.5", "3"])
def test_fractional_revolution_header_preserves_actual_capture_geometry(revs):
    events, _state = _read_lines([f"Reading c=0-81:h=0-1 revs={revs}"])
    detail = events[-1][2].greaseweazle_progress
    assert detail["cylinders"] == 82
    assert detail["heads"] == 2
    assert detail["total_tracks"] == 164
    assert detail["reset"] is True


@pytest.mark.parametrize("raw,line", [
    (True, "T3.1: Raw Flux (123 flux in 600ms)"),
    (True, "T3.1: IBM MFM (9/9 sectors) from Raw Flux (123 flux)"),
    (False, "T3.1: Raw Flux (123 flux in 600ms)"),
])
def test_flux_capture_does_not_claim_decoded_sectors(raw, line):
    events, _state = _read_lines([line], raw=raw)
    detail = events[-1][2].greaseweazle_progress
    assert detail["raw_capture"] is raw
    assert detail["track"] == {"cylinder": 3, "head": 1, "found": None, "total": 9}


def test_header_resets_retry_evidence_and_uses_captured_track_extent():
    events, _state = _read_lines([
        "Reading c=0-79:h=0-1 revs=3",
        "T0.0: IBM MFM (8/9 sectors)",
        "Reading c=0-81:h=0-1 revs=3",
        "T0.0: IBM MFM (9/9 sectors)",
    ])
    reset = events[2][2].greaseweazle_progress
    assert reset["reset"] is True
    assert reset["track"] is None
    assert reset["completed_tracks"] == 0
    assert reset["total_tracks"] == 164
    assert reset["cylinders"] == 82
    assert reset["heads"] == 2
    assert "Yamaha copy protection?" not in events[3][2]


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("status", ["No flux detected", "Read failed", "Read error"])
def test_explicit_track_failure_is_never_shown_as_captured(raw, status):
    events, _state = _read_lines([f"T0.0: {status}"], raw=raw)
    detail = events[-1][2].greaseweazle_progress
    assert detail["track"] == {"cylinder": 0, "head": 0, "found": 0, "total": 9, "failed": True}


@pytest.mark.parametrize("status,found", [("8/9 sectors", 8), ("9/9 sectors", 9), ("Read failed", 0)])
def test_informational_retry_preserves_evidence_even_after_visiting_another_track(status, found):
    events, _state = _read_lines([
        f"T0.0: {status}", "T0.1: IBM MFM (9/9 sectors)", "T0.0: Retrying...",
    ])
    before = events[0][2].greaseweazle_progress
    after = events[-1][2].greaseweazle_progress
    assert after["track"] == before["track"]
    assert after["track"]["found"] == found
    assert after["completed_tracks"] == 2


@pytest.mark.parametrize("raw", [False, True])
def test_successful_retry_clears_prior_failed_track(raw):
    success = "Raw Flux (123 flux)" if raw else "IBM MFM (9/9 sectors)"
    events, _state = _read_lines(["T0.0: No flux detected", f"T0.0: {success}"], raw=raw)
    after = events[-1][2].greaseweazle_progress["track"]
    assert not after.get("failed", False)
    assert after["found"] == (None if raw else 9)


def test_reading_status_without_track_spec_does_not_reset_track_map():
    events, _state = _read_lines(["T0.0: IBM MFM (9/9 sectors)", "Reading the next track"])
    assert events[-1][2].greaseweazle_progress["reset"] is False


def test_writes_and_conversion_progress_do_not_claim_physical_reads():
    _events, state = _read_lines(["T0.0: IBM MFM (8/9 sectors)"])
    events = []
    image._handle_gw_write_progress_line(lambda *event: events.append(event), state, "T0.0: Writing track")
    image._notify_progress(lambda *event: events.append(event), 1, 4, "Converting captured flux...")
    assert len(events) == 2
    assert all(getattr(message, "greaseweazle_progress", None) is None for _, _, message in events)


@pytest.mark.parametrize("raw", [False, True])
def test_each_physical_read_resets_even_without_cli_header(tmp_path, monkeypatch, raw):
    monkeypatch.setattr(image, "_find_gw", lambda: "gw")
    monkeypatch.setattr(image, "_gw_reset_device", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(image, "_normalize_nalbantov_hfe_header", lambda *_args: None)

    def stream(_args, _message, *, line_callback, **_kwargs):
        line = "T0.0: Raw Flux (123 flux)" if raw else "T0.0: IBM MFM (9/9 sectors)"
        line_callback(line)
        return line

    monkeypatch.setattr(image, "_run_streaming_command", stream)
    source = image.GreaseweazleFloppySource("", "A", image.DISK_FORMAT_BY_KEY["ibm.720"], archival_quality=raw)
    events = []
    for _attempt in range(2):
        image._gw_read_floppy(source, str(tmp_path / "capture.img"), lambda *event: events.append(event))
    details = [message.greaseweazle_progress for _step, _total, message in events]
    assert [detail["completed_tracks"] for detail in details] == [0, 1, 0, 1]
    assert [detail["reset"] for detail in details] == [True, False, True, False]
    assert events[0][2].read_phase == events[2][2].read_phase == "read"
    assert all(detail["raw_capture"] is raw for detail in details)


def test_worker_preserves_capture_metadata_before_plain_status(qt_application):
    worker = DiskSessionLoadWorker("floppy_gw", None)
    messages, _state = _read_lines(["T0.1: IBM MFM (9/9 sectors)"])
    events = []
    worker.greaseweazleProgressChanged.connect(lambda detail: events.append(("capture", detail)))
    worker.progressChanged.connect(lambda _step, _total, message: events.append(("message", message)))
    worker._emit_progress(*messages[0])
    assert events == [
        ("capture", messages[0][2].greaseweazle_progress),
        ("message", str(messages[0][2])),
    ]
    worker.cancel()
    with pytest.raises(image.FloppyOperationCancelled):
        worker._emit_progress(*messages[0])
    assert len(events) == 2
