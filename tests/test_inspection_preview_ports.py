"""Inspection adjustments initialize the receivers addressed by the source."""

import pytest

from aps_midi_prep_tool_app import main_window
from test_file_inspection_actions import application, dialog_factory, _item
from test_pedal_playback_timeline import _midi, _routed_events


def _port(number):
    return bytes([0xFF, 0x21, 1, number])


def _notes(port=7, channel=0):
    return [(0, _port(port)), (0, bytes([0xC0 | channel, 0])),
            (120, bytes([0x90 | channel, 60, 80])),
            (480, bytes([0x80 | channel, 60, 0]))]


def _channel_events(payload):
    return [(event[0], event[1], port, event[-1])
            for event, port in _routed_events(payload)[1]
            if 0x80 <= event[-1][0] <= 0xEF]


def _note_events(payload):
    return [event for event in _channel_events(payload)
            if event[-1][0] & 0xF0 in (0x80, 0x90)]


def _adjust(dialog, adjustment):
    if adjustment in ("level", "both"):
        dialog.tie_channel_levels_checkbox.setChecked(False)
        dialog.channel_level_sliders[1].setValue(50)
    if adjustment in ("program", "both"):
        combo = dialog.channel_program_combos[1]
        combo.setCurrentIndex(combo.findData(40))
        combo.activated.emit(combo.currentIndex())


@pytest.mark.parametrize("adjustment", ["level", "program", "both"])
@pytest.mark.parametrize("layout", ["single", "conductor", "shared", "switch-before-use"])
def test_inspection_preparation_keeps_nonzero_single_port_after_adjustments(
    dialog_factory, tmp_path, adjustment, layout,
):
    tracks = [_notes()]
    if layout == "conductor":
        tracks.insert(0, [(0, b"\xFF\x51\x03\x07\xA1\x20")])
    elif layout == "shared":
        tracks.append(_notes())
    elif layout == "switch-before-use":
        tracks[0].insert(0, (0, _port(8)))
    original = _midi(*tracks)
    source = tmp_path / "source.mid"
    source.write_bytes(original)
    dialog = dialog_factory([_item(source)])
    _adjust(dialog, adjustment)

    prepared = dialog._inspection_render_midi_bytes()

    assert source.read_bytes() == original
    assert _note_events(prepared) == _note_events(original)
    channel_events = _channel_events(prepared)
    assert {port for _tick, _track, port, _raw in channel_events} == {7}
    if adjustment in ("level", "both"):
        assert [(port, raw) for tick, _track, port, raw in channel_events
                if raw[:2] == b"\xB0\x07"] == [(7, b"\xB0\x07\x40")]
    if adjustment in ("program", "both"):
        assert [(port, raw) for tick, _track, port, raw in channel_events
                if raw[0] == 0xC0] == [(7, b"\xC0\x28")]
        assert [(port, raw) for tick, _track, port, raw in channel_events
                if raw[:2] in (b"\xB0\x00", b"\xB0\x20")] == [
                    (7, b"\xB0\x00\x00"), (7, b"\xB0\x20\x00"),
                ]


@pytest.mark.parametrize("receiver", ["notes", "controller", "sysex", "switch"])
def test_adjustments_preserve_other_receivers_and_soundfont_rejection(
    dialog_factory, tmp_path, receiver,
):
    tracks = [_notes()]
    if receiver == "notes":
        tracks.append(_notes(8))
    elif receiver == "controller":
        tracks.append([(0, _port(8)), (240, b"\xB0\x40\x7F")])
    elif receiver == "sysex":
        tracks.append([(0, _port(8)), (240, b"\xF0\x05\x7E\x7F\x09\x01\xF7")])
    else:
        tracks[0].extend([(600, _port(8)), (720, b"\x90\x40\x50"),
                          (960, b"\x80\x40\x00")])
    original = _midi(*tracks)
    source = tmp_path / "source.mid"
    source.write_bytes(original)
    dialog = dialog_factory([_item(source)])
    _adjust(dialog, "both")
    prepared = dialog._filtered_midi_bytes_for_preview()

    assert _note_events(prepared) == _note_events(original)
    with pytest.raises(RuntimeError, match=r"MIDI ports \(7, 8\)"):
        dialog._inspection_render_midi_bytes()
    assert source.read_bytes() == original
    used = [(port, event[-1]) for event, port in _routed_events(prepared)[1]
            if 0x80 <= event[-1][0] <= 0xEF or event[-1][0] in (0xF0, 0xF7)]
    assert {port for port, _raw in used} == {7, 8}
    if receiver == "sysex":
        assert (8, b"\xF0\x05\x7E\x7F\x09\x01\xF7") in used
    else:
        assert (8, b"\xB0\x07\x40") in used
        assert (8, b"\xC0\x28") in used


def test_type2_initialization_stays_with_each_sequence_and_original_routing():
    original = _midi(_notes(), _notes(), format_type=2)
    prepared = main_window._filter_midi_bytes_to_channels(original, {1}, {1: 50}, {1: 40})
    assert _note_events(prepared) == _note_events(original)
    assert [(track, port, raw) for _tick, track, port, raw in _channel_events(prepared)
            if raw[0] == 0xC0] == [(0, 7, b"\xC0\x28"), (1, 7, b"\xC0\x28")]
    main_window._validate_soundfont_midi_ports(prepared)


def test_initialization_restores_implicit_port_before_original_messages():
    original = _midi([(0, b"\xF0\x05\x7E\x7F\x09\x01\xF7"), *_notes()])
    prepared = main_window._filter_midi_bytes_to_channels(original, {1}, {1: 50}, {1: 40})
    assert _note_events(prepared) == _note_events(original)
    assert [(event[0], port, event[-1]) for event, port in _routed_events(prepared)[1]
            if event[-1][0] == 0xF0] == [(0, 0, b"\xF0\x05\x7E\x7F\x09\x01\xF7")]
    with pytest.raises(RuntimeError, match=r"MIDI ports \(0, 7\)"):
        main_window._validate_soundfont_midi_ports(prepared)
