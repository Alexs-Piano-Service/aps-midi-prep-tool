"""Channel collapse must preserve the parameter addressed by every data write."""

from io import BytesIO

import mido
import pytest

from aps_midi_prep_tool_app.midi_channel_merger import merge_midi_channels_to_channel0_bytes
from aps_midi_prep_tool_app.midi_type0_converter import _convert_midi_bytes_to_type0


def _cc(channel, control, value):
    return mido.Message("control_change", channel=channel, control=control, value=value)


def _select(channel, family, msb, lsb):
    controls = (101, 100) if family == "rpn" else (99, 98)
    return [_cc(channel, control, value) for control, value in zip(controls, (msb, lsb))]


def _midi(*tracks, midi_type=None):
    midi = mido.MidiFile(type=(1 if len(tracks) > 1 else 0) if midi_type is None else midi_type)
    for events in tracks:
        track = mido.MidiTrack()
        previous = 0
        for tick, message in events:
            track.append(message.copy(time=tick - previous))
            previous = tick
        track.append(mido.MetaMessage("end_of_track", time=960 - previous))
        midi.tracks.append(track)
    output = BytesIO()
    midi.save(file=output)
    return output.getvalue()


def _parameter_operations(data):
    """Interpret the address of each write as a receiver of the routed MIDI."""
    midi = mido.MidiFile(file=BytesIO(data))
    events = []
    for track_index, track in enumerate(midi.tracks):
        tick, port = 0, 0
        for order, message in enumerate(track):
            tick += message.time
            if message.type == "midi_port":
                port = message.port
            events.append((tick, track_index, order, port, message))
        assert tick == 960
    states = {}
    operations = []
    for tick, track_index, _order, port, message in sorted(events):
        destination = (track_index, port) if midi.type == 2 else port
        if message.type == "sysex":
            # Test fixtures only contain device-reset SysEx messages.
            states = {key: state for key, state in states.items() if key[0] != destination}
        if message.type != "control_change":
            continue
        key = (destination, message.channel)
        if message.control == 121:
            states.pop(key, None)
            continue
        state = states.setdefault(key, {"rpn": [127, 127], "nrpn": [127, 127], "active": None})
        if message.control in (98, 99, 100, 101):
            family = "rpn" if message.control >= 100 else "nrpn"
            state[family][0 if message.control % 2 else 1] = message.value
            state["active"] = family
        elif message.control in (6, 38, 96, 97):
            family = state["active"]
            target = None if family is None or state[family] == [127, 127] else (family, *state[family])
            operations.append((tick, destination, message.control, message.value, target))
    return operations


@pytest.fixture(params=["merge", "type0", "type0_normalized"])
def convert(request):
    if request.param == "merge":
        return merge_midi_channels_to_channel0_bytes
    return lambda data: _convert_midi_bytes_to_type0(
        data, remap_all_instruments_to_channel0=True,
        normalize_disklavier=request.param == "type0_normalized",
    )


def _assert_preserved(convert, source):
    converted, changed = convert(source)
    assert changed
    assert _parameter_operations(converted) == _parameter_operations(source)
    assert convert(converted)[0] == converted
    return converted


@pytest.mark.parametrize("family", ["rpn", "nrpn"])
@pytest.mark.parametrize("interfering_family", ["rpn", "nrpn"])
@pytest.mark.parametrize("control", [6, 38, 96, 97])
def test_intervening_channel_selection_cannot_redirect_parameter_operation(
    convert, family, interfering_family, control,
):
    source = _midi([
        *[(0, message) for message in _select(1, family, 0, 0)],
        *[(10, message) for message in _select(2, interfering_family, 0, 1)],
        (20, _cc(1, control, 12)), (30, _cc(2, control, 9)),
    ])

    _assert_preserved(convert, source)


def test_partial_selectors_and_alternating_families_keep_each_source_pair(convert):
    source = _midi([
        (0, _cc(1, 101, 0)), (5, _cc(2, 101, 1)),
        (10, _cc(1, 100, 0)), (15, _cc(2, 100, 2)),
        (20, _cc(1, 6, 12)), (25, _cc(2, 6, 9)),
        *[(30, message) for message in _select(1, "nrpn", 3, 4)],
        (40, _cc(2, 38, 5)), (50, _cc(1, 96, 0)),
        (60, _cc(1, 100, 1)), (70, _cc(1, 97, 0)),
        (80, _cc(2, 101, 2)), (90, _cc(2, 6, 8)),
    ])

    _assert_preserved(convert, source)


@pytest.mark.parametrize("source_selection", ["absent", "rpn_null", "nrpn_null", "reset"])
def test_unselected_source_operation_cannot_write_another_channels_parameter(convert, source_selection):
    preparation = []
    if source_selection != "absent":
        family = "nrpn" if source_selection == "nrpn_null" else "rpn"
        value = 0 if source_selection == "reset" else 127
        preparation = [(0, message) for message in _select(1, family, value, value)]
        if source_selection == "reset":
            preparation.append((5, _cc(1, 121, 0)))
    source = _midi([
        *preparation,
        *[(10, message) for message in _select(2, "rpn", 0, 1)],
        (20, _cc(1, 6, 12)), (30, _cc(2, 38, 10)), (40, _cc(1, 97, 0)),
    ])

    _assert_preserved(convert, source)


@pytest.mark.parametrize("reset_channel", [1, 2])
def test_controller_reset_after_context_restoration_keeps_source_selectors(convert, reset_channel):
    source = _midi([
        *[(0, message) for message in _select(1, "rpn", 0, 0)],
        *[(10, message) for message in _select(2, "nrpn", 3, 4)],
        (20, _cc(1, 6, 12)), (30, _cc(reset_channel, 121, 0)),
        (40, _cc(1, 38, 0)), (50, _cc(2, 96, 0)),
    ])

    _assert_preserved(convert, source)


def test_parameter_context_is_shared_across_tracks_for_the_same_source_channel(convert):
    source = _midi(
        [(0, message) for message in _select(1, "rpn", 0, 0)],
        [*[(10, message) for message in _select(2, "rpn", 0, 1)], (20, _cc(1, 6, 12))],
    )

    _assert_preserved(convert, source)


def test_parameter_context_is_independent_across_ports_and_port_changes(convert):
    source = _midi(
        [*[(0, message) for message in _select(1, "rpn", 0, 0)],
         *[(10, message) for message in _select(2, "rpn", 0, 1)],
         (40, _cc(1, 6, 12)),
         (50, mido.MetaMessage("midi_port", port=1)), (50, _cc(1, 38, 5)),
         (60, mido.MetaMessage("midi_port", port=0)), (60, _cc(1, 96, 0))],
        [(0, mido.MetaMessage("midi_port", port=1)),
         *[(5, message) for message in _select(1, "nrpn", 3, 4)],
         *[(15, message) for message in _select(2, "nrpn", 5, 6)],
         (30, _cc(1, 6, 9)), (70, _cc(2, 97, 0))],
    )

    _assert_preserved(convert, source)


@pytest.mark.parametrize("reset", [
    (0x7E, 0x7F, 9, 1), (0x7E, 0x7F, 9, 3),
    (0x41, 0x10, 0x42, 0x12, 0x40, 0, 0x7F, 0, 0x41),
    (0x43, 0x10, 0x4C, 0, 0, 0x7E, 0),
])
def test_device_reset_clears_only_its_ports_parameter_context(convert, reset):
    source = _midi(
        [*[(0, message) for message in _select(1, "rpn", 0, 0)],
         *[(10, message) for message in _select(2, "rpn", 0, 1)],
         (20, _cc(1, 6, 12)), (50, _cc(1, 38, 0))],
        [(0, mido.MetaMessage("midi_port", port=1)),
         *[(5, message) for message in _select(1, "nrpn", 3, 4)],
         (30, mido.Message("sysex", data=reset)),
         *[(40, message) for message in _select(2, "rpn", 0, 1)],
         (60, _cc(1, 6, 8)), (70, _cc(2, 97, 0))],
    )

    _assert_preserved(convert, source)


def test_type2_sequences_do_not_share_parameter_context():
    source = _midi(
        [*[(0, message) for message in _select(1, "rpn", 0, 0)],
         *[(10, message) for message in _select(2, "rpn", 0, 1)],
         (20, _cc(1, 6, 12))],
        [(30, _cc(1, 6, 5))], midi_type=2,
    )

    _assert_preserved(merge_midi_channels_to_channel0_bytes, source)
