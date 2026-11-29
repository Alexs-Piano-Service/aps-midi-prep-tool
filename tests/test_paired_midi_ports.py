"""Single-destination audio delivery must not combine independent MIDI ports."""

import json
import wave

import mido
import pytest

from aps_midi_prep_tool_app import paired_audio
from aps_midi_prep_tool_app.audio_preparation import MIDI_MP3
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.markiv_backup.playback import _read_midi
from aps_midi_prep_tool_app.smart_pianosoft_midi import parse_sps_midi


def _fingerprint(kind, seconds):
    return mido.Message("sysex", data=[
        0x43, 0x71, 0x7B, kind, 0, seconds, 0, 0, 0, 0, *([1, 126] * 128),
    ])


def _performance(port=None, *, program=0, channel=0):
    events = [] if port is None else [mido.MetaMessage("midi_port", port=port)]
    return mido.MidiTrack(events + [
        mido.Message("program_change", program=program, channel=channel),
        mido.Message("note_on", note=60, velocity=80, channel=channel, time=240),
        mido.Message("note_off", note=60, channel=channel, time=480),
    ])


def _source(path, tracks):
    midi = mido.MidiFile(type=1, ticks_per_beat=480)
    midi.tracks = [mido.MidiTrack([
        mido.MetaMessage("set_tempo", tempo=500000),
        _fingerprint(0, 2), _fingerprint(2, 10),
        mido.Message("sysex", data=[0x43, 0x71, 0x05, 1]),
        mido.Message("sysex", data=[0x43, 0x71, 0x7E, 1]),
        mido.MetaMessage("set_tempo", tempo=1000000, time=480),
    ]), *tracks]
    midi.save(path)
    return path


def _events(parser, path):
    if parser == "smart_pianosoft":
        return parse_sps_midi(path).events
    return _read_midi(path)[1]


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
@pytest.mark.parametrize("tracks", [
    [_performance(0, program=2), _performance(1, program=40)],
    [_performance(7, program=2), _performance(program=40)],
    [_performance(0, channel=0), _performance(1, channel=1)],
    [mido.MidiTrack([*_performance(0), *_performance(1, program=40)])],
])
def test_independent_ports_are_rejected_before_pair_output(tmp_path, monkeypatch, parser, tracks):
    source = _source(tmp_path / "source.mid", tracks)
    original = source.read_bytes()
    audio = tmp_path / "music.wav"
    audio.write_bytes(b"source audio must not be read or changed")
    destination = tmp_path / "output"
    destination.mkdir()
    sentinel = destination / "existing.mid"
    sentinel.write_bytes(b"existing output")
    monkeypatch.setattr(paired_audio, "encode_mp3", lambda *args, **kwargs: pytest.fail("encoded rejected routing"))

    with pytest.raises(ValueError, match="multiple MIDI ports.*one MIDI destination"):
        paired_audio.export_midi_mp3(_events(parser, source), audio, destination / "song")

    assert source.read_bytes() == original
    assert audio.read_bytes() == b"source audio must not be read or changed"
    assert list(destination.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"existing output"


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
@pytest.mark.parametrize("port", [None, 0, 7, 255])
def test_single_used_port_and_unused_declarations_keep_music_and_tempo(tmp_path, parser, port):
    first = _performance(port, program=2)
    # A declaration after the final music event must not create another route.
    first.append(mido.MetaMessage("midi_port", port=23))
    source = _source(tmp_path / "source.mid", [
        first, _performance(port, program=40),
        mido.MidiTrack([mido.MetaMessage("midi_port", port=99)]),
    ])

    events = _events(parser, source)
    wire_events = [(event.time_seconds, event.data) if hasattr(event, "time_seconds") else event
                   for event in events]
    musical = [(seconds, data) for seconds, data in wire_events if data[0] < 0xF0]
    assert [data for _seconds, data in musical] == [
        b"\xc0\x02", b"\xc0\x28", b"\x90\x3c\x50", b"\x90\x3c\x50",
        b"\x80\x3c\x40", b"\x80\x3c\x40",
    ]
    assert [seconds for seconds, _data in musical] == pytest.approx([0, 0, .25, .25, 1, 1])


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
def test_musical_sysex_uses_its_tracks_port(tmp_path, parser):
    source = _source(tmp_path / "source.mid", [
        _performance(2),
        mido.MidiTrack([mido.Message("sysex", data=[0x7E, 0x7F, 0x09, 0x01])]),
    ])
    with pytest.raises(ValueError, match="multiple MIDI ports"):
        _events(parser, source)


@pytest.mark.parametrize("parser", ["smart_pianosoft", "mark_iv"])
@pytest.mark.parametrize("port_payload", [b"", b"\x03\x04"])
def test_malformed_port_metadata_cannot_be_guessed(tmp_path, parser, port_payload):
    # Build the malformed meta event directly: mido normalizes both of these
    # payloads to one port value and would otherwise hide the invalid routing.
    track = b"\x00\xff\x21" + bytes([len(port_payload)]) + port_payload
    track += b"\x00\x90\x3c\x50\x01\x80\x3c\x00\x00\xff\x2f\x00"
    source = tmp_path / "source.mid"
    source.write_bytes(b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x01\xe0"
                       + b"MTrk" + len(track).to_bytes(4, "big") + track)

    with pytest.raises(ValueError, match="Invalid MIDI-port metadata"):
        _events(parser, source)


def test_mark_iv_recovery_keeps_originals_and_reports_unrepresentable_pair(tmp_path, monkeypatch):
    root = tmp_path / "source"
    album = root / "songs/user/1"
    album.mkdir(parents=True)
    source = _source(album / "Song.mid", [_performance(0), _performance(1, program=40)])
    # Native companion without synchronization avoids fingerprint/audio work.
    midi = mido.MidiFile(source)
    midi.tracks[0] = mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500000)])
    midi.save(source)
    audio = album / "Song.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((2, 2, 44100, 4410, "NONE", "not compressed"))
        stream.writeframes(bytes(4410 * 4))
    originals = {path: path.read_bytes() for path in (source, audio)}
    monkeypatch.setattr(paired_audio, "encode_mp3", lambda *args, **kwargs: pytest.fail("encoded rejected routing"))

    result = backup.run_backup(scan_library(root), tmp_path / "output", audio_output=MIDI_MP3)

    assert result.status == "incomplete"
    assert result.decoded == 0
    assert any("multiple MIDI ports" in error for error in result.errors)
    manifest = json.loads((result.folder / "manifest.json").read_text())
    assert not manifest["derivatives"]
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert backup.verify_backup(result.folder) == ["Backup is not complete (status: incomplete)"]
