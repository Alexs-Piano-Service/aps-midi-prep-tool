"""Preserve note lifetimes, event boundaries and controller order on import."""

from io import BytesIO

import mido
import pytest

from aps_midi_prep_tool_app.additional_formats import (
    mpc_seq_to_midi as mpc,
    pianodisc_system3 as pd,
    v50_nseq_to_midi as v50,
)
from aps_midi_prep_tool_app.bulk_extraction import bulk_extract_images
from test_pianodisc_system3 import _simple_song_stream, _system3_image


def _wire_events(track, *types):
    tick = 0
    events = []
    for message in track:
        tick += message.time
        if message.type in types:
            events.append((tick, *message.bytes()))
    return events


def _pianodisc_notes(*events):
    stream = b"".join(bytes(event) for event in events) + b"\x00\xFC"
    result = pd.convert_pianodisc_system3_image(_system3_image([("Overlap", stream)]))
    assert not result.errors
    track, = mido.MidiFile(file=BytesIO(result.files[0].data)).tracks
    return _wire_events(track, "note_on", "note_off")


@pytest.mark.parametrize("channel", [0, 1])
@pytest.mark.parametrize("note", [0, 60])
def test_pianodisc_overlapping_notes_retain_each_release(channel, note):
    assert _pianodisc_notes(
        (0, 0x90, note, 100), (5, 0x90 | channel, note, 80),
        (1, 0x82, note, 25),  # A stray release on an unrelated channel.
        (4, 0x80, note, 45), (5, 0x90 | channel, note, 0),
    ) == [(0, 0x90, note, 100), (5, 0x90 | channel, note, 80),
          (10, 0x80, note, 45), (15, 0x90 | channel, note, 0)]


def test_pianodisc_cancellation_markers_only_affect_their_own_channel_and_note():
    assert _pianodisc_notes(
        (0, 0x90, 60, 80), (1, 0xB1, 22, 0),  # Cannot cancel channel 0.
        (1, 0x91, 60, 90),
        (1, 0x90, 60, 95), (1, 0xB0, 22, 0),  # Cancel this retrigger.
        (1, 0xB0, 21, 60), (1, 0x81, 60, 55),
        (1, 0x80, 60, 35),  # Marked release belongs to the cancelled attack.
        (1, 0x80, 60, 45),
    ) == [(0, 0x90, 60, 80), (2, 0x91, 60, 90), (6, 0x81, 60, 55), (8, 0x80, 60, 45)]


def test_bulk_pianodisc_rejects_sysex_that_swallows_notes_and_keeps_later_songs(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    valid = b"\x00\xF0\x43\x12\xF7" + _simple_song_stream()
    bad = b"\x00\xF0\x43\x00\x90\x3C\x64" + valid
    (source / "disc.img").write_bytes(_system3_image([("Broken", bad), ("Good", valid)]))
    output = tmp_path / "output"
    result = bulk_extract_images(source, output)

    assert result.files_extracted == 1
    error, = result.errors
    assert "Track 01 (Broken)" in error and "SysEx" in error
    song, = (path for path in output.rglob("*") if path.suffix.lower() == ".mid")
    assert song.name == "PIANO002.MID"
    track, = mido.MidiFile(song).tracks
    assert _wire_events(track, "sysex", "note_on", "note_off") == [
        (0, 0xF0, 0x43, 0x12, 0xF7), (0, 0x90, 60, 100), (240, 0x80, 60, 64),
    ]


def test_pianodisc_reparses_the_generated_midi_before_accepting_a_song(monkeypatch):
    original = pd._channel_event

    def corrupt_one(delta, status, payload):
        if status == 0x90 and payload[0] == 61:
            payload = b"\x3D\xFF"
        return original(delta, status, payload)

    monkeypatch.setattr(pd, "_channel_event", corrupt_one)
    good = _simple_song_stream()
    result = pd.convert_pianodisc_system3_image(_system3_image([
        ("Broken", good.replace(b"\x3C", b"\x3D")), ("Good", good),
    ]))
    assert [song.song.number for song in result.files] == [2]
    error, = result.errors
    assert "Track 01 (Broken)" in error and "converted MIDI" in error


def _v50_header():
    return v50.V50SEQ_SIGNATURE + bytes([0, 0, 0, 120]) + b"Song    " + bytes(range(8)) + b"\xff" * 6


@pytest.mark.parametrize("suffix", [".ALL", ".raw_nseq"])
@pytest.mark.parametrize("middle", [b"\x81\xF2", b"\xC0\x01\xF2"])
def test_v50_f2_note_operand_survives_complete_file_import(tmp_path, middle, suffix):
    first = b"\xF0\x00\x81\x3C\x50\x10" + middle + b"\x10\xC0\x01\x40\x5A\xF2"
    second = b"\xF0\x01\x81\xF2\xF2"
    data = first + second
    source = tmp_path / ("test" + suffix)
    source.write_bytes((_v50_header() if suffix == ".ALL" else b"") + data)
    output = tmp_path / "output"
    args = v50.build_arg_parser().parse_args([str(source), str(output)])
    args.initial_program_overrides = v50.parse_initial_program_overrides(args.initial_programs)
    v50.process_input(source, output, args)

    song, = (output / "midi").glob("*.mid")
    _, track_one, track_two = mido.MidiFile(song).tracks
    assert _wire_events(track_one, "note_on") == [
        (0, 0x90, 60, 80), (16, 0x90, 114, 64), (32, 0x90, 64, 90),
    ]
    assert _wire_events(track_two, "note_on") == [(0, 0x91, 114, 64)]
    raw, = (output / "raw_slots").glob("*.raw_nseq")
    assert raw.read_bytes() == data


def test_v50_operand_without_terminator_never_absorbs_another_slot():
    incomplete = b"\xF0\x00\x81\xF2"
    complete = b"\xF0\x01\x81\xBC\xF2"
    first, second = v50.scan_v50_sequence_slots(_v50_header() + incomplete + _v50_header() + complete)
    assert first.tracks == []
    assert second.tracks[0].raw == complete
    assert v50.split_raw_nseq_tracks(incomplete) == []


def test_v50_skips_control_operands_and_preserves_timing_groups():
    data = b"\xF0\x01\xF5\xF8\x01\x02\xFB\x40\xF2\xFC\x06\x81\xC0\x07\xF2"
    track, = v50.split_raw_nseq_tracks(data)
    assert track.raw == data
    result = v50.parse_nseq_track(track.raw)
    assert [ev.kind for ev in result.events] == [
        "measure_mark", "noop", "control_change", "program_change", "note",
    ]
    assert result.events[-1].time_units == 130
    assert result.final_time_units == 137
    assert len(result.warnings) == 1 and "control_change" in result.warnings[0]


def _mpc_sequence(events):
    header = bytearray(mpc.TRACK_TABLE_OFFSET)
    header[9:25] = b"Performance".ljust(16)
    header[0x1C] = 2
    header[0x22:0x24] = (1200).to_bytes(2, "little")
    table = bytes([1, 0, 0, 0, 0]) + b"Piano".ljust(16) + b"\xFF"
    return bytes(header) + table + events + b"\xFF"


def _bar(number, note, sustain):
    return bytes([0xA8, number, 0, 4, 4, 0xB0, 1, 64, sustain, 0x98, 1, note, 80, 0, 24, 0])


@pytest.mark.parametrize("suffix", [".SEQ", ".ALL"])
@pytest.mark.parametrize("trailing", [True, False])
def test_mpc_import_stays_within_the_selected_bar_run(tmp_path, suffix, trailing):
    sequence = _bar(1, 48, 10) + _bar(1, 60, 127) + _bar(2, 62, 0)
    if trailing:
        sequence += _bar(1, 72, 50)
    source = tmp_path / ("test" + suffix)
    source.write_bytes(_mpc_sequence(sequence))
    output = tmp_path / "output"
    if suffix == ".ALL":
        (result,), errors = mpc.convert_all(source, output)
        assert not errors
    else:
        result = mpc.convert_one(source, output)
    assert result.notes_written == result.control_changes_written == 2
    _, track = mido.MidiFile(result.output).tracks
    assert _wire_events(track, "note_on", "control_change") == [
        (0, 0xB0, 64, 127), (0, 0x90, 60, 80),
        (384, 0xB0, 64, 0), (384, 0x90, 62, 80),
    ]


def test_mpc_same_tick_repedaling_and_repeated_commands_survive_export(tmp_path):
    events = _bar(1, 60, 0) + bytes([12])
    states = [(64, 127), (64, 127), (64, 0), (64, 127), (96, 1), (96, 1)]
    events += b"".join(bytes([0xB0, 1, cc, value]) for cc, value in states)
    result = mpc.convert_bytes(_mpc_sequence(events), "test", tmp_path)
    _, track = mido.MidiFile(result.output).tracks
    assert _wire_events(track, "control_change") == [
        (0, 0xB0, 64, 0),
        (12, 0xB0, 64, 127), (12, 0xB0, 64, 0), (12, 0xB0, 64, 127),
        (12, 0xB0, 96, 1), (12, 0xB0, 96, 1),
    ]
