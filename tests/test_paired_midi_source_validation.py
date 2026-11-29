"""Paired delivery must reject source semantics its timed wire events lose."""

import json
import struct
import wave

import pytest

from aps_midi_prep_tool_app import paired_audio
from aps_midi_prep_tool_app.audio_preparation import MIDI_MP3
from aps_midi_prep_tool_app.audio_tools import find_lame_command
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.markiv_backup.playback import _read_midi
from aps_midi_prep_tool_app.midi_type0_converter import _encode_vlq
from aps_midi_prep_tool_app.smart_pianosoft_midi import parse_sps_midi, validate_sps_fingerprints


GM_RESET = b"\x7e\x7f\x09\x01\xf7"
YAMAHA_SETUP = b"\x43\x10\x4c\x00\x00\x7e\x00\xf7"
NOTES = [(480, b"\x90\x3c\x50"), (960, b"\x80\x3c\x00")]
TEMPO = b"\xff\x51\x03\x07\xa1\x20"
SYSEX_ERROR = "does not support split SysEx or F7 escape packets"
TEMPO_ERROR = "Invalid MIDI tempo: expected exactly 3 bytes and a nonzero value"


def _packet(status, payload):
    return bytes([status]) + _encode_vlq(len(payload)) + payload


def _split(payload):
    return [(0, _packet(0xF0, payload[:2])), (240, _packet(0xF7, payload[2:]))]


def _midi(events, *, fingerprints=True, format_type=1):
    metadata = []
    if fingerprints:
        for kind, seconds in ((0, 2), (2, 10)):
            metadata.append((0, _packet(0xF0, bytes([
                0x43, 0x71, 0x7B, kind, 0, seconds, 0, 0, 0, 0, *([1, 126] * 128), 0xF7,
            ]))))
    tracks = [metadata, events] if format_type == 1 else [[*metadata, *events]]
    result = struct.pack(">4sIHHH", b"MThd", 6, format_type, len(tracks), 480)
    for events in tracks:
        track, previous = bytearray(), 0
        for tick, data in events:
            track.extend(_encode_vlq(tick - previous) + data)
            previous = tick
        track.extend(b"\x00\xff\x2f\x00")
        result += b"MTrk" + len(track).to_bytes(4, "big") + track
    return result


def _events(parser, source):
    if parser == "smart_pianosoft":
        return tuple((event.time_seconds, event.data) for event in parse_sps_midi(source).events)
    return _read_midi(source)[1]


INVALID_EVENTS = [
    pytest.param(_split(GM_RESET), SYSEX_ERROR, id="split-gm-reset"),
    pytest.param(_split(YAMAHA_SETUP), SYSEX_ERROR, id="split-yamaha-setup"),
    pytest.param([(0, _packet(0xF7, b"\xf0" + GM_RESET))], SYSEX_ERROR, id="escaped-complete-sysex"),
    pytest.param([(0, _packet(0xF7, b"\x09\x01\xf7"))], SYSEX_ERROR, id="standalone-f7"),
    pytest.param([(0, _packet(0xF0, b"\x43\x10"))], SYSEX_ERROR, id="unterminated-sysex"),
    pytest.param([(0, b"\xff\x51\x03\x00\x00\x00")], TEMPO_ERROR, id="zero-tempo"),
    pytest.param([(0, b"\xff\x51\x00")], TEMPO_ERROR, id="empty-tempo"),
    pytest.param([(0, b"\xff\x51\x02\x07\xa1")], TEMPO_ERROR, id="short-tempo"),
    pytest.param([(0, b"\xff\x51\x04\x07\xa1\x20\x01")], TEMPO_ERROR, id="oversized-tempo"),
]


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
@pytest.mark.parametrize("format_type", [0, 1])
@pytest.mark.parametrize("events,error", INVALID_EVENTS)
def test_unsupported_source_is_rejected_before_paired_output(
    tmp_path, monkeypatch, parser, format_type, events, error,
):
    source = tmp_path / "source.mid"
    original = _midi([*events, *NOTES], format_type=format_type)
    source.write_bytes(original)
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio should not be read")
    destination = tmp_path / "output"
    destination.mkdir()
    sentinel = destination / "existing.mid"
    sentinel.write_bytes(b"existing output")
    monkeypatch.setattr(paired_audio, "encode_mp3", lambda *a, **kw: pytest.fail("encoded rejected MIDI"))

    with pytest.raises(ValueError, match=error):
        paired_audio.export_midi_mp3(_events(parser, source), audio, destination / "song")

    assert source.read_bytes() == original
    assert audio.read_bytes() == b"audio should not be read"
    assert list(destination.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"existing output"


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
@pytest.mark.parametrize("format_type", [0, 1])
def test_complete_sysex_and_positive_tempo_changes_retain_source_music(tmp_path, parser, format_type):
    source = tmp_path / "source.mid"
    source.write_bytes(_midi([
        (0, TEMPO), (120, _packet(0xF0, GM_RESET)), (240, _packet(0xF0, YAMAHA_SETUP)),
        NOTES[0], (720, b"\xff\x51\x03\x0f\x42\x40"), NOTES[1],
    ], format_type=format_type))

    events = [(seconds, wire) for seconds, wire in _events(parser, source)
              if not wire.startswith(b"\xf0\x43\x71\x7b")]

    assert [wire for _seconds, wire in events] == [b"\xf0" + GM_RESET, b"\xf0" + YAMAHA_SETUP,
                                                NOTES[0][1], NOTES[1][1]]
    assert [seconds for seconds, _wire in events] == pytest.approx([.125, .25, .5, 1.25])


def test_fingerprint_consent_remains_independent_of_playback_packet_support(tmp_path):
    source = tmp_path / "source.mid"
    source.write_bytes(_midi([*_split(GM_RESET), *NOTES]))

    assert validate_sps_fingerprints(source) is None
    with pytest.raises(ValueError, match=SYSEX_ERROR):
        parse_sps_midi(source)


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
@pytest.mark.parametrize("trailing", [_split(GM_RESET), [(0, b"\xff\x51\x03\x00\x00\x00")]])
def test_events_after_track_end_cannot_escape_source_validation(tmp_path, parser, trailing):
    source = tmp_path / "source.mid"
    source.write_bytes(_midi([(0, b"\xff\x2f\x00"), *trailing, *NOTES]))

    with pytest.raises(ValueError, match="Unexpected MIDI data after End of Track"):
        _events(parser, source)


@pytest.mark.parametrize("events,error", [INVALID_EVENTS[0], INVALID_EVENTS[1], *INVALID_EVENTS[5:]])
def test_mark_iv_recovery_rejects_without_verified_or_published_derivatives(tmp_path, monkeypatch, events, error):
    root = tmp_path / "source"
    album = root / "songs/user/1"
    album.mkdir(parents=True)
    source = album / "Song.mid"
    source.write_bytes(_midi([*events, *NOTES], fingerprints=False))
    audio = album / "Song.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((2, 2, 44100, 4410, "NONE", "not compressed"))
        stream.writeframes(bytes(4410 * 4))
    originals = {path: path.read_bytes() for path in (source, audio)}
    monkeypatch.setattr(paired_audio, "encode_mp3", lambda *a, **kw: pytest.fail("encoded rejected MIDI"))

    result = backup.run_backup(scan_library(root), tmp_path / "output", audio_output=MIDI_MP3)

    assert result.status == "incomplete"
    assert result.decoded == 0
    assert any(error in message for message in result.errors), result.errors
    manifest = json.loads((result.folder / "manifest.json").read_text())
    assert not manifest["derivatives"]
    for row in manifest["files"]:
        original = root / row["source"]
        assert (result.folder / row["destination"]).read_bytes() == originals[original]
    assert not list(result.folder.rglob("*.mp3"))
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert backup.verify_backup(result.folder) == ["Backup is not complete (status: incomplete)"]


def test_eseq_split_packets_are_rejected_by_mark_iv_reader_without_changing_original(tmp_path):
    original = convert_midi_bytes_to_eseq_bytes(
        _midi([*_split(YAMAHA_SETUP), *NOTES], fingerprints=False), timing_policy="preserve")
    source = tmp_path / "Song.FIL"
    source.write_bytes(original)

    with pytest.raises(ValueError, match=SYSEX_ERROR):
        _read_midi(source)

    assert source.read_bytes() == original


def test_mark_iv_recovery_accepts_complete_sysex_with_real_mp3_encoding(tmp_path):
    if not find_lame_command():
        pytest.skip("LAME is required for real paired export")
    root = tmp_path / "source"
    album = root / "songs/user/1"
    album.mkdir(parents=True)
    source = album / "Song.mid"
    original = _midi([(0, TEMPO), (120, _packet(0xF0, GM_RESET)),
                      (240, _packet(0xF0, YAMAHA_SETUP)), *NOTES], fingerprints=False)
    source.write_bytes(original)
    with wave.open(str(album / "Song.wav"), "wb") as stream:
        stream.setparams((2, 2, 44100, 4410, "NONE", "not compressed"))
        stream.writeframes(bytes(4410 * 4))

    result = backup.run_backup(scan_library(root), tmp_path / "output", audio_output=MIDI_MP3)

    assert result.status == "complete", result.errors
    assert result.decoded == 1
    manifest = json.loads((result.folder / "manifest.json").read_text())
    assert [row["kind"] for row in manifest["derivatives"]] == ["MIDI", "MP3"]
    midi = result.folder / manifest["derivatives"][0]["destination"]
    assert _read_midi(midi)[1] == _read_midi(source)[1]
    assert backup.verify_backup(result.folder) == []
    assert source.read_bytes() == original
