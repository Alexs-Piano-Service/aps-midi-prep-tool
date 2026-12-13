"""Late source failures and malformed timing cannot become successful omissions."""

import json

import mido
import pytest

from aps_midi_prep_tool_app import paired_audio
from aps_midi_prep_tool_app.audio_preparation import MIDI_MP3
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.markiv_backup.solo_export import _contains_performance
from aps_midi_prep_tool_app.midi_type0_converter import _encode_vlq
from test_markiv_usb_export import _audio, _midi, _write, _input
from test_pedal_playback_timeline import _midi as _raw_midi


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("failure", ["missing", "signature", "unreadable"])
def test_scanned_eseq_stays_required_after_source_verification(tmp_path, monkeypatch, archive, failure):
    source = tmp_path / "source"
    control = _midi()
    _write(source, "songs/user/1/Control.mid", control)
    _write(source, "songs/user/1/Legacy.FIL", convert_midi_bytes_to_eseq_bytes(_midi(67)))
    selected = _input(source, tmp_path, archive)
    plan = scan_library(selected)
    legacy = next(item for item in plan.files if item.convertible_eseq)
    legacy_path = selected / legacy.source
    changed = False
    real_open = backup.os.open

    def guarded_open(path, *args, **kwargs):
        if changed and failure == "unreadable" and str(path) == str(legacy_path):
            raise PermissionError("Simulated source read failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(backup.os, "open", guarded_open)

    def progress(event):
        nonlocal changed
        if changed or event.get("message") != f"Verified {len(plan.files)} of {len(plan.files)} files":
            return
        changed = True
        if failure == "missing":
            legacy_path.unlink()
        elif failure == "signature":
            legacy_path.write_bytes(b"BAD!" + legacy_path.read_bytes()[4:])

    result = backup.run_backup(plan, tmp_path / "output", archival_mode=False, progress=progress)

    assert changed and result.status == "incomplete"
    assert result.converted == 0 and result.decoded == 1
    assert any(legacy.source in error and "E-SEQ conversion failed" in error for error in result.errors)
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    failed = [row for row in manifest["derivatives"] if row["status"] == "failed"]
    assert len(failed) == 1 and failed[0]["source"] == legacy.source
    outputs = [result.folder / row["destination"] for row in manifest["derivatives"]
               if row["status"] == "verified"]
    assert len(outputs) == 1 and outputs[0].read_bytes() == control
    readme = (result.folder / "README.txt").read_text()
    assert "INCOMPLETE" in readme and "Legacy" in readme
    assert backup.verify_backup(result.folder)


@pytest.mark.parametrize("tempo", [b"", b"\x00\x00\x00", b"\x07\xa1", b"\x07\xa1\x20\x01"])
@pytest.mark.parametrize("position", ["before", "after", "other-track"])
def test_standalone_timing_validation_checks_every_tempo(tempo, position):
    invalid = (120, b"\xff\x51" + bytes([len(tempo)]) + tempo)
    notes = [(0, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00")]
    tracks = [notes, [invalid]] if position == "other-track" else [
        ([(0, invalid[1])] + notes) if position == "before" else [notes[0], invalid, notes[1]]
    ]
    with pytest.raises(ValueError, match="Invalid MIDI tempo"):
        _contains_performance(_raw_midi(*tracks), None)


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("archival_output", [False, True])
def test_invalid_standalone_tempo_is_omitted_but_archive_keeps_original(tmp_path, archive, archival_output):
    source = tmp_path / "source"
    control = _midi()
    invalid = control.replace(b"\xff\x51\x03\x0f\x42\x40", b"\xff\x51\x03\x00\x00\x00")
    assert invalid != control
    _write(source, "songs/user/1/Control.mid", control)
    _write(source, "songs/user/1/ZeroTempo.mid", invalid)
    selected = _input(source, tmp_path, archive)
    plan = scan_library(selected)
    snapshots = {item.source: (selected / item.source).read_bytes() for item in plan.files}
    result = backup.run_backup(plan, tmp_path / "output", archival_mode=archival_output,
                               audio_output=MIDI_MP3)

    assert (result.status, result.decoded) == ("incomplete", 1)
    assert any("ZeroTempo" in error and "Invalid MIDI tempo" in error for error in result.errors)
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    derivative, = manifest["derivatives"]
    assert derivative["status"] == "verified"
    assert (result.folder / derivative["destination"]).read_bytes() == control
    invalid_record = next(row for row in manifest["files"] if "ZeroTempo" in row["source"])
    assert invalid_record["playback_prepare"]["status"] == "failed"
    if archival_output and not archive:
        assert (result.folder / invalid_record["destination"]).read_bytes() == invalid
    assert all((selected / path).read_bytes() == data for path, data in snapshots.items())
    assert "INCOMPLETE" in (result.folder / "README.txt").read_text()


PRESERVED_PACKETS = [
    pytest.param([(0, b"\xf0\x02\x7e\x7f"), (120, b"\xf7\x03\x09\x01\xf7")], id="split-sysex"),
    pytest.param([(120, b"\xf7\x01\xf8")], id="escaped-timing-clock"),
    pytest.param([(120, b"\xf7\x01\xff")], id="escaped-system-reset"),
]


@pytest.mark.parametrize("packets", PRESERVED_PACKETS)
@pytest.mark.parametrize("format_type", [0, 1])
@pytest.mark.parametrize("archive", [False, True])
def test_standalone_export_preserves_packets_and_default_tempo(tmp_path, packets, format_type, archive):
    source = tmp_path / "source"
    notes = [(240, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00")]
    tracks = [packets, notes] if format_type == 1 else [[*packets, *notes]]
    original = _raw_midi(*tracks, format_type=format_type)
    source_path = _write(source, "songs/user/1/Song.mid", original)
    selected = _input(source, tmp_path, archive)

    result = backup.run_backup(scan_library(selected), tmp_path / "output", archival_mode=False)

    assert (result.status, result.decoded, result.audio_skipped) == ("complete", 1, 0), result.errors
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    derivative, = manifest["derivatives"]
    assert derivative["status"] == "verified"
    assert (result.folder / derivative["destination"]).read_bytes() == original
    assert manifest["files"][0]["playback_prepare"]["source_preserved"] is True
    assert source_path.read_bytes() == original
    assert backup.verify_backup(result.folder) == []


@pytest.mark.parametrize("packets", PRESERVED_PACKETS)
def test_paired_export_still_rejects_preserved_packets(tmp_path, monkeypatch, packets):
    source = tmp_path / "source"
    original = _raw_midi([*packets, (240, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00")])
    source_path = _write(source, "songs/user/1/Song.mid", original)
    _audio(source_path.with_suffix(".wav"))
    monkeypatch.setattr(paired_audio, "encode_mp3", lambda *a, **kw: pytest.fail("encoded rejected MIDI"))

    result = backup.run_backup(scan_library(source), tmp_path / "output", archival_mode=False)

    assert result.status == "incomplete" and result.decoded == 0
    assert any("does not support split SysEx or F7 escape packets" in error for error in result.errors)
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    assert not manifest["derivatives"]
    assert not list(result.folder.rglob("*.mp3"))
    assert source_path.read_bytes() == original


@pytest.mark.parametrize("events,expected", [
    ([(0, b"\x90\x3c\x00"), (120, b"\x3d\x50")], True),  # Running status.
    ([(0, b"\x9f\x3c\x50")], True),
    ([(0, b"\x90\x3c\x00"), (120, b"\x3d\x00")], False),
    ([(0, b"\x80\x3c\x50")], False),
    ([(0, b"\xf7\x03\x90\x3c\x50")], False),  # Packet data is not an SMF Note On.
])
def test_standalone_performance_requires_positive_velocity_note_on(events, expected):
    assert _contains_performance(_raw_midi(events), None) is expected


@pytest.mark.parametrize("format_type,division,error", [
    (2, 480, "type 0 or 1 MIDI with beat-based timing"),
    (1, 0xE728, "type 0 or 1 MIDI with beat-based timing"),
    (1, 0, "invalid time division of zero"),
])
def test_standalone_performance_retains_header_restrictions(format_type, division, error):
    source = _raw_midi([(0, b"\x90\x3c\x50")], format_type=format_type, division=division)
    with pytest.raises(ValueError, match=error):
        _contains_performance(source, None)


@pytest.mark.parametrize("other_track", [False, True])
@pytest.mark.parametrize("invalid,error", [
    (b"\x90\x3c\xff", "Invalid data byte in a MIDI channel event"),
    (b"\xf7\x7f\xf8", "SysEx event exceeds track bounds"),
    (b"\xff\x21\x00", "Invalid MIDI-port metadata"),
    (b"\xff\x2f\x00", "Unexpected MIDI data after End of Track"),
])
def test_standalone_validation_continues_after_played_notes(other_track, invalid, error):
    notes = [(0, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00")]
    tracks = [notes, [(120, invalid)]] if other_track else [[notes[0], (120, invalid), notes[1]]]
    with pytest.raises(ValueError, match=error):
        _contains_performance(_raw_midi(*tracks), None)


@pytest.mark.parametrize("other_track", [False, True])
@pytest.mark.parametrize("invalid,exception", [
    (b"\xff\x59\x02\xfe\xff", mido.KeySignatureError),
    (b"\xff\x58\x03\x04\x02\x18", IndexError),
    (b"\xff\x54\x04\x00\x00\x00\x00", IndexError),
    (b"\xff\x20\x00", IndexError),
    (b"\xff\x00\x01\x00", IndexError),
])
def test_standalone_metadata_validation_continues_after_played_notes(other_track, invalid, exception):
    notes = [(0, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00")]
    tracks = [notes, [(120, invalid)]] if other_track else [[notes[0], (120, invalid), notes[1]]]
    with pytest.raises(exception):
        _contains_performance(_raw_midi(*tracks), None)


@pytest.mark.parametrize("meta_type", [0x01, 0x03, 0x7F])
@pytest.mark.parametrize("length", [127, 128, 129, 191, 255, 16384])
def test_standalone_metadata_accepts_multibyte_lengths(meta_type, length):
    data = b"\x80" + b"A" * (length - 2) + b"\xff"
    metadata = b"\xff" + bytes([meta_type]) + _encode_vlq(length) + data
    original = _raw_midi([
        (0, metadata), (240, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00"),
    ])

    assert _contains_performance(original, None)


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("archival_output", [False, True])
def test_standalone_export_preserves_long_metadata_byte_exactly(tmp_path, archive, archival_output):
    source = tmp_path / "source"
    # The affected Yamaha songs have 191-byte track names (VLQ 81 3F).
    metadata = b"\xff\x03\x81\x3f" + b"A" * 191
    original = _raw_midi([
        (0, metadata), (240, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00"),
    ])
    source_path = _write(source, "songs/user/1/Song.mid", original)
    selected = _input(source, tmp_path, archive)

    result = backup.run_backup(scan_library(selected), tmp_path / "output",
                               archival_mode=archival_output, audio_output=MIDI_MP3)

    assert (result.status, result.decoded, result.audio_skipped) == ("complete", 1, 0), result.errors
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    derivative, = manifest["derivatives"]
    assert derivative["status"] == "verified"
    assert (result.folder / derivative["destination"]).read_bytes() == original
    assert source_path.read_bytes() == original
    assert backup.verify_backup(result.folder) == []


def test_long_metadata_does_not_mask_later_invalid_key_signature():
    original = _raw_midi([
        (0, b"\xff\x03\x81\x3f" + b"A" * 191),
        (0, b"\x90\x3c\x50"), (120, b"\xff\x59\x02\xfe\xff"),
    ])
    with pytest.raises(mido.KeySignatureError):
        _contains_performance(original, None)
