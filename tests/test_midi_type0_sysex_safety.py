"""Flattening tracks must preserve each split SysEx packet sequence."""

import struct

import pytest

from aps_midi_prep_tool_app.midi_type0_converter import (
    _convert_midi_bytes_to_type0,
    _encode_vlq,
    _events_with_midi_ports,
    _parse_track_events,
    convert_midi_file_to_type0_path,
    convert_midi_files_to_type0,
)


PORT_0 = b"\xff\x21\x01\x00"
PORT_1 = b"\xff\x21\x01\x01"
START = b"\xf0\x02\x43\x12"
FINISH = b"\xf7\x02\x34\xf7"
COMPLETE = b"\xf0\x03\x43\x12\xf7"
NOTE_ON = b"\x90\x3c\x64"
NOTE_OFF = b"\x80\x3c\x00"
ERROR = "SysEx packet boundaries in Type 0"


def _midi(*tracks):
    result = bytearray(struct.pack(">4sIHHH", b"MThd", 6, 1, len(tracks), 480))
    for events in tracks:
        track = bytearray()
        previous_tick = 0
        for tick, raw in events:
            track.extend(_encode_vlq(tick - previous_tick))
            track.extend(raw)
            previous_tick = tick
        track.extend(b"\x00\xff\x2f\x00")
        result.extend(b"MTrk" + len(track).to_bytes(4, "big") + track)
    return bytes(result)


def _unsafe_midi():
    return _midi(
        [(0, PORT_0), (0, START), (240, FINISH)],
        [(0, PORT_1), (120, NOTE_ON), (360, NOTE_OFF)],
    )


def _output_events(source, **options):
    converted, changed = _convert_midi_bytes_to_type0(source, **options)
    assert changed
    assert struct.unpack(">HH", converted[8:12]) == (0, 1)
    return _parse_track_events(converted[22:])


@pytest.mark.parametrize("normalize", [False, True])
@pytest.mark.parametrize("remap", [False, True])
def test_rejects_channel_events_on_another_port_during_split_sysex(normalize, remap):
    with pytest.raises(ValueError, match=ERROR) as error:
        _convert_midi_bytes_to_type0(
            _unsafe_midi(), normalize_disklavier=normalize,
            remap_all_instruments_to_channel0=remap,
        )
    assert "port" in str(error.value)
    assert "track" in str(error.value)
    assert "tick" in str(error.value)


@pytest.mark.parametrize("destination_mode", ["new", "existing", "in_place"])
def test_unsafe_merge_preserves_source_and_destination(tmp_path, destination_mode):
    original = _unsafe_midi()
    source = tmp_path / "source.mid"
    source.write_bytes(original)
    destination = source if destination_mode == "in_place" else tmp_path / "output.mid"
    if destination_mode == "existing":
        destination.write_bytes(b"Existing customer song")

    with pytest.raises(ValueError, match=ERROR):
        convert_midi_file_to_type0_path(source, destination)

    assert source.read_bytes() == original
    if destination_mode == "new":
        assert not destination.exists()
    elif destination_mode == "existing":
        assert destination.read_bytes() == b"Existing customer song"
    assert set(tmp_path.iterdir()) == (
        {source, destination} if destination_mode == "existing" else {source}
    )


@pytest.mark.parametrize("backups", [False, True])
def test_batch_reports_failure_before_writing_or_backing_up(tmp_path, backups):
    source = tmp_path / "source.mid"
    original = _unsafe_midi()
    source.write_bytes(original)

    result = convert_midi_files_to_type0([str(source)], create_backups=backups)

    assert result.converted == result.unchanged == result.backups_created == []
    assert len(result.failed) == 1
    failed_path, message = result.failed[0]
    assert failed_path == str(source)
    assert ERROR in message
    assert source.read_bytes() == original
    assert set(tmp_path.iterdir()) == {source}


@pytest.mark.parametrize("intervening", [
    pytest.param(NOTE_ON, id="channel-event"),
    pytest.param(COMPLETE, id="new-f0"),
    pytest.param(FINISH, id="foreign-f7-cannot-close-message"),
    pytest.param(b"\xf7\x01\xf8", id="foreign-escape-cannot-become-continuation"),
    pytest.param(PORT_1, id="port-declaration-without-channel-event"),
])
def test_rejects_other_tracks_events_inside_pending_sequence(intervening):
    source = _midi([(0, START), (240, FINISH)], [(120, intervening)])
    with pytest.raises(ValueError, match=ERROR):
        _convert_midi_bytes_to_type0(source)


@pytest.mark.parametrize("events", [
    pytest.param([(0, START), (120, PORT_1), (240, FINISH)], id="port-change"),
    pytest.param([(0, START), (120, NOTE_ON), (240, FINISH)], id="channel-event"),
    pytest.param([(0, START), (120, COMPLETE)], id="new-f0"),
    pytest.param([(0, START)], id="missing-f7"),
    pytest.param([(0, b"\xf0\x00"), (120, b"\xf7\x00")], id="empty-unfinished"),
])
def test_validates_source_sequences_before_merging(events):
    # A separate track's standalone F7 must not repair an invalid source.
    with pytest.raises(ValueError, match=ERROR):
        _convert_midi_bytes_to_type0(_midi(events, [(300, FINISH)]))


@pytest.mark.parametrize("option", ["normalize_disklavier", "remap_all_instruments_to_channel0"])
def test_generated_piano_initialization_cannot_interrupt_split_sysex(option):
    source = _midi(
        [(0, START), (240, FINISH)],
        [(480, NOTE_ON), (600, NOTE_OFF)],
    )
    _output_events(source)
    # Preparing the second track inserts its piano program at tick zero,
    # after the first track's unfinished F0 in the merged playback order.
    with pytest.raises(ValueError, match=ERROR):
        _convert_midi_bytes_to_type0(source, **{option: True})


@pytest.mark.parametrize("metadata", [
    b"\xff\x01\x04text", b"\xff\x51\x03\x07\xa1\x20",
    b"\xff\x58\x04\x03\x02\x18\x08", b"\xff\x20\x01\x02", PORT_0,
])
def test_preserves_timed_split_packets_and_noninterrupting_metadata(metadata):
    # Exercise multibyte lengths and empty continuation packets too.
    start = b"\xf0" + _encode_vlq(130) + b"\x43" * 130
    source = _midi(
        [(0, start), (60, b"\xf7\x00"), (240, FINISH), (300, NOTE_ON), (480, NOTE_OFF)],
        [(120, metadata)],
    )

    events, end_tick = _output_events(source)

    assert [(tick, raw) for tick, _order, raw in events] == [
        (0, start), (60, b"\xf7\x00"), (120, metadata),
        (240, FINISH), (300, NOTE_ON), (480, NOTE_OFF),
    ]
    assert end_tick == 480


@pytest.mark.parametrize("split", [False, True])
def test_completed_sysex_allows_subsequent_port_changes_and_preserves_routing(split):
    packets = [(0, START), (240, FINISH)] if split else [(0, COMPLETE)]
    source = _midi(
        [(0, PORT_1), *packets, (400, COMPLETE)],
        [(240, NOTE_ON), (480, NOTE_OFF)],
    )

    events, end_tick = _output_events(source)

    assert [(event[0], port, event[-1]) for event, port in _events_with_midi_ports(events)
            if event[-1][0] != 0xFF] == [
        *[(tick, 1, raw) for tick, raw in packets],
        (240, 0, NOTE_ON), (400, 1, COMPLETE), (480, 0, NOTE_OFF),
    ]
    assert end_tick == 480


@pytest.mark.parametrize("payload", [
    b"", b"\x01\x02", b"\x90\x3c\x64", b"\xf8", b"\xf2\x00\x00",
    b"\xf1\x00", b"\xf3\x01", b"\xf6", b"\xff", b"\xf0\x43\x12\xf7",
])
def test_preserves_standalone_f7_escapes_without_requiring_terminating_f7(payload):
    escape = b"\xf7" + _encode_vlq(len(payload)) + payload
    source = _midi(
        [(120, escape), (300, START), (360, FINISH), (400, escape)],
        [(0, NOTE_ON), (240, NOTE_OFF)],
    )

    events, end_tick = _output_events(source)

    assert [(tick, raw) for tick, _order, raw in events] == [
        (0, NOTE_ON), (120, escape), (240, NOTE_OFF),
        (300, START), (360, FINISH), (400, escape),
    ]
    assert end_tick == 400
