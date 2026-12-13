"""Piano Roll Vector marker pairs retain each independent MIDI destination."""

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.midi_type0_converter import (
    _events_with_midi_ports,
    add_virtual_piano_roll_pedal_notes_to_midi_events,
    apply_pedal_compatibility_to_midi_bytes,
)
from test_pedal_playback_timeline import _midi, _pedals, _routed_events
from test_save_as_overwrite import window


def _port(number):
    return bytes([0xFF, 0x21, 1, number])


def _markers(data):
    return [
        (event[0], port, event[-1][0] & 0x0F, event[-1][0] & 0xF0 == 0x90)
        for event, port in _routed_events(data)[1]
        if len(event[-1]) == 3 and event[-1][0] & 0xF0 in (0x80, 0x90)
        and event[-1][1] == 18
    ]


def _original_performance(data):
    return [
        (event[0], event[1], port, event[-1])
        for event, port in _routed_events(data)[1]
        if 0x80 <= event[-1][0] < 0xF0
        and not (len(event[-1]) == 3 and event[-1][0] & 0xF0 in (0x80, 0x90)
                 and event[-1][1] == 18)
    ]


def _convert(source):
    result, changed = apply_pedal_compatibility_to_midi_bytes(
        source, virtual_piano_roll_pedal=True,
    )
    assert changed
    assert _pedals(result) == _pedals(source)
    assert _original_performance(result) == _original_performance(source)
    # Existing markers protect precisely their own destinations on a second pass.
    assert apply_pedal_compatibility_to_midi_bytes(
        result, virtual_piano_roll_pedal=True,
    ) == (result, False)
    return result


def _separate_ports():
    return _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB0\x40\x7F"), (480, b"\xB0\x40\x00"),
         (960, b"\x80\x3C\x00")],
        [(0, _port(8)), (0, b"\x90\x40\x50"),
         (240, b"\xB0\x40\x7F"), (720, b"\xB0\x40\x00"),
         (960, b"\x80\x40\x00")],
    ), [(120, 7, 0, True), (240, 8, 0, True),
        (480, 7, 0, False), (720, 8, 0, False)]


def _changing_port():
    return _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB0\x40\x7F"), (200, b"\x80\x3C\x00"),
         (240, _port(8)), (240, b"\x90\x40\x50"),
         (240, b"\xB0\x40\x7F"), (720, b"\xB0\x40\x00"),
         (960, b"\x80\x40\x00")],
        format_type=0, end_tick=1000,
    ), [(120, 7, 0, True), (240, 8, 0, True),
        (720, 8, 0, False), (1000, 7, 0, False)]


def _reset_pedal(reset=b"\xB0\x79\x00"):
    return _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB0\x40\x7F"), (240, reset),
         (360, b"\xB0\x40\x7F"), (480, b"\xB0\x40\x00"),
         (960, b"\x80\x3C\x00")],
    ), [(120, 7, 0, True), (240, 7, 0, False),
        (360, 7, 0, True), (480, 7, 0, False)]


def _device_reset_pedal():
    return _reset_pedal(b"\xF0\x05\x7E\x7F\x09\x01\xF7")


@pytest.mark.parametrize("reset", [
    b"\xB0\x79\x00",  # Reset All Controllers
    b"\xF0\x05\x7E\x7F\x09\x01\xF7",  # GM System On
    b"\xF0\x05\x7E\x10\x09\x03\xF7",  # GM2 System On
    b"\xF0\x0A\x41\x10\x42\x12\x40\x00\x7F\x00\x41\xF7",  # GS Reset
    b"\xF0\x08\x43\x12\x4C\x00\x00\x7E\x00\xF7",  # XG System On
    b"\xF7\x01\xFF",  # Escaped System Reset
])
def test_reset_closes_marker_and_allows_another_press(reset):
    source, expected = _reset_pedal(reset)
    assert _markers(_convert(source)) == expected


@pytest.mark.parametrize("reset", [b"\xB0\x79\x00", b"\xF0\x05\x7E\x7F\x09\x01\xF7"])
def test_cross_track_reset_releases_only_its_affected_destination(reset):
    source = _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB0\x40\x7F"), (200, _port(8)),
         (200, b"\x90\x40\x50"), (200, b"\xB0\x40\x7F"),
         (720, b"\xB0\x40\x00")],
        [(0, _port(7)), (0, b"\x91\x43\x50"),
         (120, b"\xB1\x40\x7F"), (240, reset),
         (360, b"\xB0\x40\x7F"), (480, b"\xB0\x40\x00"),
         (600, b"\xB1\x40\x00")],
    )
    expected = [(120, 7, 0, True), (120, 7, 1, True),
                (200, 8, 0, True), (240, 7, 0, False)]
    if reset[0] == 0xF0:
        expected.append((240, 7, 1, False))
    expected += [(360, 7, 0, True), (480, 7, 0, False)]
    if reset[0] == 0xB0:
        expected.append((600, 7, 1, False))
    expected.append((720, 8, 0, False))
    assert _markers(_convert(source)) == expected


def test_reset_matches_source_controller_channel_when_marker_is_rerouted():
    source = _midi([
        (0, _port(7)), (0, b"\x90\x3C\x50"),
        (120, b"\xB2\x40\x7F"), (200, b"\xB0\x79\x00"),
        (240, b"\xB2\x79\x00"), (360, b"\xB2\x40\x7F"),
        (480, b"\xB2\x40\x00"),
    ])
    assert _markers(_convert(source)) == [
        (120, 7, 0, True), (240, 7, 0, False),
        (360, 7, 0, True), (480, 7, 0, False),
    ]


@pytest.mark.parametrize("unmatched", [b"\xB1\x40\x00", b"\xB1\x79\x00"])
def test_unmatched_release_cannot_end_another_channels_marker(unmatched):
    source = _midi([
        (0, b"\x90\x3C\x50"), (60, b"\xB0\x40\x7F"),
        (120, unmatched), (480, b"\xB0\x40\x00"), (960, b"\x80\x3C\x00"),
    ], format_type=0)
    assert _markers(_convert(source)) == [(60, 0, 0, True), (480, 0, 0, False)]


@pytest.mark.parametrize("release", [0x40, 0x79], ids=["pedal-off", "controller-reset"])
@pytest.mark.parametrize("first", [0, 1])
def test_marker_remains_active_until_both_sources_clear(first, release):
    # Both channels address the only piano channel on this port. A second
    # nonzero sample on one channel does not need an extra pedal-up.
    tracks = []
    for channel in (0, 1):
        status = 0xB0 | channel
        tracks.append([
            (0, _port(7)), (60 + channel * 60, bytes([status, 64, 127])),
            (180, bytes([status, 64, 90])),
            (240 if channel == first else 480, bytes([status, release, 0])),
        ])
    source = _midi([(0, _port(7)), (0, b"\x90\x3C\x50"), (960, b"\x80\x3C\x00")], *tracks)
    assert _markers(_convert(source)) == [(60, 7, 0, True), (480, 7, 0, False)]


def test_shared_marker_is_closed_once_on_reset_or_end_of_track():
    source = _midi([
        (0, b"\x90\x3C\x50"), (60, b"\xB0\x40\x7F"), (90, b"\xB1\x40\x7F"),
        (120, b"\xF0\x05\x7E\x7F\x09\x01\xF7"), (240, b"\xB0\x40\x7F"),
        (300, b"\xB1\x40\x7F"), (480, b"\xB0\x40\x00"), (600, _port(5)),
    ], end_tick=960)
    assert _markers(_convert(source)) == [
        (60, 0, 0, True), (120, 0, 0, False), (240, 0, 0, True), (960, 0, 0, False),
    ]


@pytest.mark.parametrize("tuple_size", [3, 4])
@pytest.mark.parametrize("reset", [b"\xB0\x79\x00", b"\xF0\x05\x7E\x7F\x09\x01\xF7"])
def test_reset_and_same_tick_repress_keep_order_and_no_duplicate_final_release(tuple_size, reset):
    source = [(120, b"\xB0\x40\x7F"), (240, reset),
              (240, b"\xB0\x40\x7F"), (480, reset)]
    events = [(tick, order, raw) if tuple_size == 3 else (tick, 2, order, raw)
              for order, (tick, raw) in enumerate(source)]
    output, changed = add_virtual_piano_roll_pedal_notes_to_midi_events(events, end_tick=960)
    assert changed
    assert [(event[0], event[-1]) for event in output] == [
        (120, b"\xB0\x40\x7F"), (120, b"\x90\x12\x01"),
        (240, reset), (240, b"\x80\x12\x01"),
        (240, b"\xB0\x40\x7F"), (240, b"\x90\x12\x01"),
        (480, reset), (480, b"\x80\x12\x01"),
    ]


@pytest.mark.parametrize("source_factory", [_separate_ports, _changing_port],
                         ids=["separate-tracks", "mid-track-port-change"])
def test_markers_pair_on_each_destination(source_factory):
    source, expected = source_factory()
    assert _markers(_convert(source)) == expected


def test_releasing_controller_on_another_track_uses_its_own_port():
    source = _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB0\x40\x7F"), (200, b"\x80\x3C\x00"),
         (240, _port(8)), (480, b"\x90\x40\x50"),
         (960, b"\x80\x40\x00")],
        [(0, _port(7)), (360, b"\xB0\x40\x7F"), (480, b"\xB0\x40\x00")],
    )
    assert _markers(_convert(source)) == [(120, 7, 0, True), (480, 7, 0, False)]


def test_target_channel_eligibility_is_local_to_the_pedal_port():
    source = _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB2\x40\x7F"), (480, b"\xB2\x40\x00"),
         (960, b"\x80\x3C\x00")],
        [(0, _port(8)), (0, b"\x94\x40\x50"),
         (240, b"\xB2\x40\x7F"), (720, b"\xB2\x40\x00"),
         (960, b"\x84\x40\x00")],
    )
    assert _markers(_convert(source)) == [
        (120, 7, 0, True), (240, 8, 4, True),
        (480, 7, 0, False), (720, 8, 4, False),
    ]


def test_existing_marker_excludes_only_its_own_port_and_channel():
    source = _midi(
        [(0, _port(7)), (0, b"\x90\x3C\x50"),
         (120, b"\xB0\x40\x7F"), (120, b"\x90\x12\x40"),
         (480, b"\xB0\x40\x00"), (480, b"\x80\x12\x40")],
        [(0, _port(8)), (0, b"\x90\x40\x50"),
         (240, b"\xB0\x40\x7F"), (720, b"\xB0\x40\x00")],
        [(0, _port(7)), (0, b"\x91\x43\x50"),
         (360, b"\xB1\x40\x7F"), (960, b"\xB1\x40\x00")],
    )
    assert _markers(_convert(source)) == [
        (120, 7, 0, True), (240, 8, 0, True), (360, 7, 1, True),
        (480, 7, 0, False), (720, 8, 0, False), (960, 7, 1, False),
    ]


@pytest.mark.parametrize("tuple_size", [3, 4])
@pytest.mark.parametrize("first_port", [0, 7], ids=["implicit-port-zero", "declared-port"])
def test_final_releases_restore_each_port_on_the_original_track(tuple_size, first_port):
    events = ([(0, _port(first_port))] if first_port else []) + [
        (120, b"\xB0\x40\x7F"), (240, _port(8)),
        (240, b"\xB0\x40\x7F"), (480, b"\xC0\x00"),
    ]
    source = [(tick, order, raw) if tuple_size == 3 else (tick, 2, order, raw)
              for order, (tick, raw) in enumerate(events)]
    result, changed = add_virtual_piano_roll_pedal_notes_to_midi_events(source, end_tick=960)
    assert changed
    markers = [(event[0], port, event[-1][0] & 0xF0)
               for event, port in _events_with_midi_ports(result)
               if event[-1][0] & 0xF0 in (0x80, 0x90)]
    assert markers == [(120, first_port, 0x90), (240, 8, 0x90),
                       (960, first_port, 0x80), (960, 8, 0x80)]


@pytest.mark.parametrize("source_factory", [_separate_ports, _changing_port, _reset_pedal, _device_reset_pedal],
                         ids=["separate-tracks", "mid-track-port-change", "controller-reset", "device-reset"])
def test_real_pedal_option_and_save_preserve_marker_destinations(
        window, tmp_path, monkeypatch, source_factory):
    source, expected = source_factory()
    path = tmp_path / "ports.mid"
    path.write_bytes(source)
    window._load_regular_files([str(path)], "", prepare_destination=False)

    def choose_markers(dialog):
        checkboxes = dialog.findChildren(main_window.QCheckBox)
        assert all(not checkbox.isChecked() for checkbox in checkboxes)
        marker_option = next(checkbox for checkbox in checkboxes
                             if "note-18" in checkbox.text())
        button = dialog.findChild(main_window.QDialogButtonBox).button(
            main_window.QDialogButtonBox.Ok,
        )
        assert not button.isEnabled()
        marker_option.click()
        assert button.isEnabled()
        button.click()
        return dialog.result()

    monkeypatch.setattr(window, "_exec_child_dialog", choose_markers)
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a: main_window.QMessageBox.Yes)
    window.utilitiesPedalCompatibilityAction.trigger()
    assert str(path) in window.pendingRegularConversions
    assert path.read_bytes() == source
    window.save_pending_changes()

    assert not window._test_errors
    assert not window.pendingRegularConversions
    assert _markers(path.read_bytes()) == expected
    assert _pedals(path.read_bytes()) == _pedals(source)
    assert _original_performance(path.read_bytes()) == _original_performance(source)
