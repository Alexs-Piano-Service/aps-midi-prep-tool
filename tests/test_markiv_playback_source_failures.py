"""Late source failures and malformed timing cannot become successful omissions."""

import json

import pytest

from aps_midi_prep_tool_app.audio_preparation import MIDI_MP3
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.markiv_backup.solo_export import _contains_performance
from test_markiv_usb_export import _midi, _write, _input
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


def test_standalone_copy_accepts_default_tempo_and_preserves_packetized_sysex():
    source = _raw_midi([(0, b"\xf0\x02\x7e\x7f"), (120, b"\xf7\x03\x09\x01\xf7"),
                        (240, b"\x90\x3c\x50"), (480, b"\x80\x3c\x00")])
    assert _contains_performance(source, None)
