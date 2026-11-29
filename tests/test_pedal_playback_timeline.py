"""Pedal preparation preserves independently routed playback threshold changes."""

import struct

import pytest

from aps_midi_prep_tool_app.midi_type0_converter import (
    _build_raw_midi_track,
    _events_with_midi_ports,
    _is_midi_system_reset,
    _merge_track_event_groups,
    _parse_midi_chunks,
    _read_track_event_groups,
    analyze_pedal_softening_midi_bytes,
    apply_pedal_compatibility_to_midi_bytes,
)


def _midi(*tracks, format_type=1, end_tick=1800, division=480):
    chunks = []
    for events in tracks:
        data = _build_raw_midi_track(
            [(tick, order, raw) for order, (tick, raw) in enumerate(events)],
            end_tick=end_tick,
        )
        chunks.append(b"MTrk" + len(data).to_bytes(4, "big") + data)
    return struct.pack(">4sIHHH", b"MThd", 6, format_type, len(tracks), division) + b"".join(chunks)


def _routed_events(data):
    _, format_type, _, chunks = _parse_midi_chunks(data)
    groups, _ = _read_track_event_groups(data, [c for c in chunks if c["id"] == b"MTrk"])
    return format_type, list(_events_with_midi_ports(_merge_track_event_groups(groups)))


def _threshold_changes(data):
    """Read effective receiver state, including resets, across source tracks."""
    format_type, events = _routed_events(data)
    states = {}
    changes = {}
    for event, port in events:
        tick, track, _order, raw = event
        sequence = track if format_type == 2 else 0
        if len(raw) == 3 and raw[0] & 0xF0 == 0xB0 and raw[1] in (64, 121):
            targets = [(sequence, port, raw[0] & 0x0F)]
            value = raw[2] >= 64 if raw[1] == 64 else False
        elif _is_midi_system_reset(raw):
            targets = [key for key in states if key[:2] == (sequence, port)]
            value = False
        else:
            continue
        for key in targets:
            if states.get(key, False) != value:
                changes.setdefault(key, []).append((tick, value))
            states[key] = value
    return changes


def _pedals(data):
    return [
        (event[0], port, event[-1])
        for event, port in _routed_events(data)[1]
        if len(event[-1]) == 3 and event[-1][0] & 0xF0 == 0xB0
        and event[-1][1] in (64, 66, 67)
    ]


def test_softening_preserves_release_from_another_track_on_shared_destination():
    source = _midi(
        [(0, b"\xB0\x40\x00"), (480, b"\xB0\x40\x7F")],
        [(0, b"\xB0\x40\x00"), (120, b"\xB0\x40\x7F"),
         (240, b"\xB0\x40\x00"), (720, b"\xB0\x40\x00")],
    )
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source) == {
        (0, 0, 0): [(120, True), (240, False), (480, True), (720, False)],
    }
    assert analyze_pedal_softening_midi_bytes(source)["stream_count"] == 1


@pytest.mark.parametrize("division", [12, 96, 480])
@pytest.mark.parametrize("release_track", [0, 1])
@pytest.mark.parametrize("ticks", [(2, 3), (3, 4), (480, 481)])
def test_softening_rounding_preserves_adjacent_tick_transitions_across_tracks(
    division, release_track, ticks,
):
    press, release = ticks
    tracks = [[(press, b"\xB0\x40\x7F")]]
    tracks.insert(release_track, [(release, b"\xB0\x40\x00")])
    source = _midi(*tracks, division=division)
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source) == {
        (0, 0, 0): [(press, True), (release, False)],
    }


@pytest.mark.parametrize("reset", [b"\xB0\x79\x00", b"\xF0\x05\x7E\x7F\x09\x01\xF7"])
@pytest.mark.parametrize("separate_track", [False, True])
def test_softening_preserves_press_after_reset_and_does_not_ramp_across_it(reset, separate_track):
    events = [(0, b"\xB0\x40\x00"), (480, b"\xB0\x40\x7F")]
    if not separate_track:
        events.append((500, reset))
    events += [(510, b"\xB0\x40\x7F"), (1440, b"\xB0\x40\x00")]
    source = _midi(events, *([[(500, reset)]] if separate_track else []))
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source) == {
        (0, 0, 0): [(480, True), (500, False), (510, True), (1440, False)],
    }


def test_softening_keeps_type_two_sequences_independent_on_same_port_and_channel():
    source = _midi(
        [(480, b"\xB0\x40\x7F"), (960, b"\xB0\x40\x00")],
        [(480, b"\xB0\x40\x7F"), (720, b"\xB0\x79\x00"), (960, b"\xB0\x40\x7F")],
        format_type=2,
    )
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source)
    assert analyze_pedal_softening_midi_bytes(source)["stream_count"] == 2


@pytest.mark.parametrize("reset_track", [0, 1])
def test_softening_preserves_same_tick_reset_and_press_order_across_tracks(reset_track):
    pedals = [(480, b"\xB0\x40\x7F"), (720, b"\xB0\x40\x7F"), (960, b"\xB0\x40\x00")]
    tracks = [pedals]
    tracks.insert(reset_track, [(720, b"\xB0\x79\x00")])
    source = _midi(*tracks)
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source)


def test_softening_analyzes_continuous_sustain_across_tracks_before_changing_anything():
    source = _midi(
        [(0, b"\xB0\x40\x00"), (360, b"\xB0\x40\x60"), (960, b"\xB0\x40\x00")],
        [(120, b"\xB0\x40\x18"), (240, b"\xB0\x40\x3A"), (480, b"\xB0\x40\x7F")],
    )
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert not changed
    assert result is source
    assert analyze_pedal_softening_midi_bytes(source)["continuous_stream_count"] == 1


@pytest.mark.parametrize("reset", [b"\xB0\x79\x00", b"\xF0\x05\x7E\x7F\x09\x01\xF7"])
def test_softening_reset_on_another_port_does_not_release_shared_channel(reset):
    source = _midi(
        [(480, b"\xB0\x40\x7F"), (960, b"\xB0\x40\x7F"), (1440, b"\xB0\x40\x00")],
        [(0, b"\xFF\x21\x01\x01"), (240, b"\xB0\x40\x7F"), (720, reset)],
    )
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source)


def test_softening_keeps_ports_independent_when_track_changes_destination():
    source = _midi([
        (0, b"\xFF\x21\x01\x00"),
        (480, b"\xB0\x40\x7F"),
        (481, b"\xFF\x21\x01\x01"),
        (482, b"\xB0\x40\x7F"),
        (720, b"\xB0\x40\x00"),
        (721, b"\xFF\x21\x01\x00"),
        (722, b"\xB0\x40\x00"),
    ])
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, soften_sustain_pedal=True)
    assert changed
    assert _threshold_changes(result) == _threshold_changes(source) == {
        (0, 0, 0): [(480, True), (722, False)],
        (0, 1, 0): [(482, True), (720, False)],
    }
    assert analyze_pedal_softening_midi_bytes(source)["stream_count"] == 2


@pytest.mark.parametrize("controller", [64, 66, 67])
def test_cleanup_preserves_identical_pedals_on_independent_ports(controller):
    source = _midi(*[
        [(0, b"\xFF\x21\x01" + bytes([port])),
         (480, bytes([0xB0, controller, 127])), (960, bytes([0xB0, controller, 0]))]
        for port in (0, 1)
    ])
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, pedal_cleanup=True)
    assert not changed
    assert result == source
    assert len(_pedals(result)) == 4


@pytest.mark.parametrize("reset", [b"\xB0\x79\x00", b"\xF0\x05\x7E\x7F\x09\x01\xF7"])
def test_cleanup_reset_only_affects_its_port_and_final_release_targets_original_port(reset):
    source = _midi([
        (0, b"\xFF\x21\x01\x00"), (480, b"\xB0\x40\x7F"),
        (490, b"\xFF\x21\x01\x01"), (500, b"\xB0\x40\x7F"),
        (720, reset), (960, b"\xB0\x40\x7F"), (1000, b"\xB0\x40\x00"),
    ])
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, pedal_cleanup=True)
    assert changed
    assert _threshold_changes(result) == {
        (0, 0, 0): [(480, True), (1800, False)],
        (0, 1, 0): [(500, True), (720, False), (960, True), (1000, False)],
    }
    assert (1800, 0, b"\xB0\x40\x00") in _pedals(result)


def test_cleanup_generates_independent_final_releases_after_multiple_port_switches():
    source = _midi([
        (0, b"\xFF\x21\x01\x02"), (480, b"\xB0\x40\x7F"),
        (490, b"\xFF\x21\x01\x01"), (500, b"\xB0\x40\x7F"),
        (510, b"\xFF\x21\x01\x00"), (520, b"\xB0\x40\x7F"),
    ])
    result, changed = apply_pedal_compatibility_to_midi_bytes(source, pedal_cleanup=True)
    assert changed
    assert _threshold_changes(result) == {
        (0, 0, 0): [(520, True), (1800, False)],
        (0, 1, 0): [(500, True), (1800, False)],
        (0, 2, 0): [(480, True), (1800, False)],
    }
