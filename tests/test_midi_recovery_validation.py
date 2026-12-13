"""Questionable MIDI bytes survive recovery without becoming playable songs."""

import hashlib
import json
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from test_floppy_recovery_deduplication import _fat_image_with_songs
from test_midi_recovery_boundaries import UNKNOWN_CHUNK, _header, _midi, _track


def _raw_track(events):
    return b"MTrk" + len(events).to_bytes(4, "big") + events


def _damaged_midi(size=32):
    return _header(1, format_type=0) + _raw_track(bytes(size))


@pytest.fixture(autouse=True)
def retained_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(image.tempfile, "tempdir", str(tmp_path))


@pytest.mark.parametrize("events, error", [
    (bytes(32), "Invalid running status"),
    (b"\0\x90\x3c", "Channel event exceeds track bounds"),
    (b"\0\x90\x3c\xff", "Invalid data byte"),
    (b"\x81\x81\x81\x81\0", "too many bytes"),
    (b"\0\xff\x01\x05text", "Meta event exceeds track bounds"),
    (b"\0\xf0\x05\x43", "SysEx event exceeds track bounds"),
    (b"\0\x90\x3c\x50", "Missing End of Track"),
    (b"", "Missing End of Track"),
    (b"\0\xff\x2f\0\0\x90\x3c\x50", "after End of Track"),
])
def test_carved_midi_event_failures_preserve_candidate_bytes(events, error):
    payload = _header(1, format_type=0) + _raw_track(events)

    candidates = image._carve_recovery_files_from_bytes(payload + _midi(67))

    assert [item.data for item in candidates] == [payload, _midi(67)]
    assert error in candidates[0].validation_error
    assert not candidates[1].validation_error
    counts = image._recovery_file_kind_counts(candidates)
    assert counts["recovered_files"] == counts["recovered_midi_files"] == 1
    assert counts["damaged_midi_files"] == 1


@pytest.mark.parametrize("format_type", [0, 1, 2])
def test_validation_preserves_supported_midi_packets_and_unknown_chunks(format_type):
    # Valid running status, timed split SysEx and standalone F7 escape packets
    # must not inherit Type 0 merge or paired-playback restrictions.
    events = (
        b"\0\x90\x3c\x50\x10\x3c\0"
        b"\0\xf0\x02\x43\x01\x20\xf7\x02\x02\xf7"
        b"\0\xf7\x02\xf8\xfa\0\xff\x2f\0"
    )
    payload = _header(1, format_type=format_type) + UNKNOWN_CHUNK + _raw_track(events)

    candidate, = image._carve_recovery_files_from_bytes(payload)

    assert candidate.data == payload
    assert not candidate.validation_error


def test_validation_checks_every_declared_track():
    payload = _header(2) + _track(60) + _raw_track(bytes(32))
    candidate, = image._carve_recovery_files_from_bytes(payload)
    assert candidate.validation_error == "Track 2: Invalid running status in track data."
    assert candidate.data == payload


def test_fat_candidates_retain_invalid_music_and_report_it_separately(tmp_path):
    payload = _damaged_midi()
    _source, data, geometry, offsets = _fat_image_with_songs(
        tmp_path, [payload, _midi(67)], names=(b"DAMAGED MID", b"VALID   MID"),
    )

    files = image._recover_files_from_fat_context(bytes(data), geometry)
    diagnostics = {}
    deduped = image._recover_files_from_raw_image_bytes(bytes(data), diagnostics=diagnostics)

    assert [item.data for item in files] == [payload, _midi(67)]
    assert files[0].validation_error and not files[1].validation_error
    assert [(item.data, item.source_offset) for item in deduped] == list(zip([payload, _midi(67)], offsets))
    assert diagnostics["recovery_candidates"] == 2
    assert diagnostics["recovered_midi_files"] == diagnostics["damaged_midi_files"] == 1
    assert "Structurally validated MIDI files: 1" in diagnostics["human_report"]
    assert "Damaged MIDI candidates (excluded from image): 1" in diagnostics["human_report"]


@pytest.mark.parametrize("damaged", [
    _midi(60) + _raw_track(bytes(32)),  # Undeclared track after complete music.
    _header(2) + _track(60),  # Missing declared track; carving salvages the first.
])
def test_damaged_fat_extent_does_not_suppress_valid_carved_salvage(tmp_path, damaged):
    _source, data, _geometry, _offsets = _fat_image_with_songs(
        tmp_path, [damaged], names=(b"DAMAGED MID",),
    )

    candidates = image._recover_files_from_raw_image_bytes(bytes(data))

    assert len(candidates) == 2
    assert candidates[0].data == damaged and candidates[0].validation_error
    assert candidates[1].data == _midi(60) and not candidates[1].validation_error
    assert candidates[0].source_offset == candidates[1].source_offset


def _assert_retained(diagnostics, damaged, original):
    directory = Path(diagnostics["damaged_midi_directory"])
    manifest = json.loads((directory / "manifest.json").read_text())
    record, = manifest["damaged_midi_candidates"]
    assert (directory / record["file"]).read_bytes() == damaged
    assert record["sha256"] == hashlib.sha256(damaged).hexdigest()
    assert "Invalid running status" in record["error"]
    assert Path(diagnostics["partial_capture_path"]).read_bytes() == original
    report = json.loads(Path(diagnostics["partial_capture_diagnostics_path"]).read_text())
    assert report["damaged_midi_files"] == 1
    assert report["damaged_midi_directory"] == str(directory)


@pytest.mark.parametrize("fat", [False, True], ids=["carve", "readable-filesystem"])
@pytest.mark.parametrize("damaged_first", [False, True])
@pytest.mark.parametrize("extension", [b"MID", b"FIL"])
def test_recovery_preserves_damaged_candidate_outside_playable_image(tmp_path, fat, damaged_first, extension):
    valid, damaged = _midi(67), _damaged_midi()
    payloads = [damaged, valid] if damaged_first else [valid, damaged]
    if fat:
        source, data, _geometry, _offsets = _fat_image_with_songs(
            tmp_path, payloads, names=(b"FIRST   " + extension, b"SECOND  " + extension),
        )
    else:
        source = tmp_path / "damaged.img"
        data = bytearray(720 * 1024)
        for offset, payload in zip((8192, 16384), payloads):
            data[offset:offset + len(payload)] = payload
    source.write_bytes(data)
    original = bytes(data)

    session = image.FloppyImageSession.recover("image", str(source))
    try:
        entry, = session.list_entries().entries
        assert Path(session.extract_file(entry.path)).read_bytes() == valid
        diagnostics = session.recovery_diagnostics
        assert diagnostics["recovered_files"] == diagnostics["recovered_midi_files"] == 1
        assert diagnostics["recovery_candidates"] == 2
        assert diagnostics["damaged_midi_files"] == 1
        assert "1 MIDI file(s) passed structural validation" in session.repair_note
        assert "1 damaged MIDI candidate(s) were excluded" in session.repair_note
        assert diagnostics["damaged_midi_directory"] in session.repair_note
    finally:
        session.cleanup()

    _assert_retained(diagnostics, damaged, original)
    assert source.read_bytes() == original


def test_large_damaged_candidate_cannot_crowd_valid_song_out_of_image(tmp_path, monkeypatch):
    source = tmp_path / "full.img"
    damaged, valid = _damaged_midi(730000), _midi(67)
    data = bytearray(720 * 1024)
    data[1024:1024 + len(damaged)] = damaged
    data[732000:732000 + len(valid)] = valid
    source.write_bytes(data)
    monkeypatch.setattr(image, "_preferred_recovery_formats_for_data", lambda *_a, **_kw: [
        image.DISK_FORMAT_BY_SIZE[len(data)],
    ])

    session = image.FloppyImageSession.recover("image", str(source))
    try:
        entry, = session.list_entries().entries
        assert Path(session.extract_file(entry.path)).read_bytes() == valid
        assert session.disk_format.size_bytes == len(data)
        diagnostics = session.recovery_diagnostics
    finally:
        session.cleanup()
    _assert_retained(diagnostics, damaged, bytes(data))
    assert source.read_bytes() == data


def test_only_damaged_candidates_are_retained_without_claiming_recovered_songs(tmp_path):
    source = tmp_path / "damaged.img"
    damaged = _damaged_midi()
    data = bytearray(720 * 1024)
    data[8192:8192 + len(damaged)] = damaged
    source.write_bytes(data)

    with pytest.raises(image.FloppyRecoveryError, match="only damaged MIDI candidates") as caught:
        image.FloppyImageSession.recover("image", str(source))

    diagnostics = caught.value.diagnostics
    assert diagnostics["recovered_files"] == diagnostics["recovered_midi_files"] == 0
    assert diagnostics["damaged_midi_directory"] in str(caught.value)
    _assert_retained(diagnostics, damaged, bytes(data))
    assert not list(tmp_path.glob("aps_recover_image_*"))
    assert source.read_bytes() == data
