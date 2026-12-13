"""Inspection settings survive receiver resets without changing source routing."""

import pytest

from aps_midi_prep_tool_app import main_window
from test_pedal_playback_timeline import _midi, _routed_events


GM_RESET = b"\xf0\x05\x7e\x7f\x09\x01\xf7"
RESETS = [
    GM_RESET,
    b"\xf0\x05\x7e\x7f\x09\x03\xf7",  # GM2
    b"\xf0\x0a\x41\x10\x42\x12\x40\x00\x7f\x00\x41\xf7",  # GS
    b"\xf0\x08\x43\x10\x4c\x00\x00\x7e\x00\xf7",  # XG
    b"\xf7\x06\xf0\x7e\x7f\x09\x01\xf7",  # Escaped GM
    b"\xf7\x01\xff",  # Escaped System Reset
]


def _port(number):
    return bytes([0xff, 0x21, 1, number])


def _settings_at_notes(payload):
    format_type, events = _routed_events(payload)
    state, notes = {}, []
    for (tick, track, _order, raw), port in events:
        sequence = track if format_type == 2 else 0
        if main_window._is_midi_system_reset(raw):
            state = {key: value for key, value in state.items() if key[:2] != (sequence, port)}
        channel = main_window._channel_event_channel(raw)
        if not channel:
            continue
        receiver = state.setdefault((sequence, port, channel), {"program": 0, "volume": 100})
        if raw[0] & 0xf0 == 0xc0:
            receiver["program"] = raw[1]
        elif raw[0] & 0xf0 == 0xb0 and raw[1] == 7:
            receiver["volume"] = raw[2]
        elif raw[0] & 0xf0 == 0x90 and raw[2]:
            notes.append((tick, sequence, port, channel, dict(receiver)))
    return notes


@pytest.mark.parametrize("reset", RESETS)
@pytest.mark.parametrize("conductor", [False, True])
def test_overrides_survive_startup_and_later_resets(reset, conductor):
    notes = [(0, _port(7)), (0, b"\xc0\x00"), (0, b"\x90\x3c\x50"),
             (240, b"\x80\x3c\x00"), (480, b"\xc0\x00"),
             (480, b"\x90\x40\x50"), (720, b"\x80\x40\x00")]
    resets = [(0, _port(7)), (0, reset), (480, reset)]
    tracks = [resets, notes] if conductor else [sorted(resets + notes, key=lambda item: item[0])]
    original = _midi(*tracks)

    prepared = main_window._filter_midi_bytes_to_channels(original, {1}, {1: 0}, {1: 16})

    assert _settings_at_notes(prepared) == [
        (tick, 0, 7, 1, {"program": 16, "volume": 0}) for tick in (0, 480)
    ]
    assert [(event[0], port, event[-1]) for event, port in _routed_events(prepared)[1]
            if event[-1] in RESETS] == [(0, 7, reset), (480, 7, reset)]
    assert main_window._used_midi_ports(prepared) == {7}


@pytest.mark.parametrize("format_type", [1, 2])
def test_reset_only_reapplies_settings_to_its_sequence_port_and_selected_channels(format_type):
    tracks = [
        [(0, _port(7)), (0, b"\x90\x3c\x50"), (240, b"\x80\x3c\x00"),
         (480, GM_RESET), (480, b"\x90\x3e\x50"), (720, b"\x80\x3e\x00")],
        [(0, _port(8)), (0, b"\x90\x40\x50"), (240, b"\x80\x40\x00"),
         (480, b"\x90\x43\x50"), (720, b"\x80\x43\x00")],
        [(0, _port(7)), (0, b"\x91\x45\x50"), (720, b"\x81\x45\x00")],
    ]
    original = _midi(*tracks, format_type=format_type)
    prepared = main_window._filter_midi_bytes_to_channels(original, {1}, {1: 50}, {1: 16})
    assert all(note[-1] == {"program": 16, "volume": 64} for note in _settings_at_notes(prepared))
    late_settings = [(track, port, raw) for (tick, track, _order, raw), port in _routed_events(prepared)[1]
                     if tick == 480 and raw[0] & 0xf0 in (0xb0, 0xc0)]
    assert late_settings == [(0, 7, raw) for raw in
                             (b"\xb0\x00\x00", b"\xb0\x20\x00", b"\xc0\x10", b"\xb0\x07\x40")]
    assert all(note[3] == 1 for note in _settings_at_notes(prepared))


def test_recorded_volume_after_reset_is_still_scaled():
    source = _midi([(0, GM_RESET), (0, b"\xb0\x07\x50"),
                    (0, b"\x90\x3c\x50"), (240, b"\x80\x3c\x00")])
    prepared = main_window._filter_midi_bytes_to_channels(source, {1}, {1: 50})
    assert _settings_at_notes(prepared)[0][-1] == {"program": 0, "volume": 40}


def test_split_reset_releases_sustain_and_restores_overrides_only_after_termination():
    packets = [(360, b"\xF0\x02\x7E\x7F"), (480, b"\xF7\x03\x09\x01\xF7")]
    source = _midi(packets, [
        (0, b"\x90\x3C\x64"), (120, b"\xB0\x40\x7F"), (240, b"\x80\x3C\x00"),
        (600, b"\xB0\x40\x7F"), (720, b"\xB0\x40\x00"),
    ])
    inspected = main_window._inspect_midi_bytes(source)
    notes = main_window._notes_with_sustain_pedal(inspected["notes"], inspected["pedals"])
    assert notes[0]["end_sec"] == .5
    prepared = main_window._filter_midi_bytes_to_channels(source, {1}, {1: 50}, {1: 16})
    late_events = [(event[0], event[-1]) for event, port in _routed_events(prepared)[1]
                   if 360 <= event[0] <= 480]
    assert late_events == packets + [(480, raw) for raw in
                                      (b"\xb0\x00\x00", b"\xb0\x20\x00", b"\xc0\x10", b"\xb0\x07\x40")]
