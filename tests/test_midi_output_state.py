"""USB MIDI silence and unmute must preserve receiver controller semantics."""

import pytest

from aps_midi_prep_tool_app.main_window import MidiOutputWorker
from test_midi_output_identity import _Output


def _toggle(worker, output, state, enabled):
    worker.set_channel_enabled(5, enabled)
    worker._drain_commands(output, 100, {}, state)


def _play(worker, output, state, messages):
    for raw in messages:
        worker._send_recorded_event(output, bytes(raw), {}, state, worker.enabled_channels, worker.channel_levels)


def test_stop_and_mute_release_all_pedals_before_notes():
    output = _Output([])
    worker = MidiOutputWorker(b"", "Test output")
    _toggle(worker, output, {}, False)
    assert output.messages == [[0xB4, cc, 0] for cc in (64, 66, 67, 123)]
    output.messages.clear()
    worker._silence(output)
    assert output.messages == [[0xB0 | channel, cc, 0]
                               for channel in range(16) for cc in (64, 66, 67, 123)]


@pytest.mark.parametrize("during_mute", [False, True])
def test_reset_clears_pedal_and_bend_without_discarding_bank_volume_and_pan(during_mute):
    output, state = _Output([]), {}
    worker = MidiOutputWorker(b"", "Test output", channel_levels={5: 50})
    _play(worker, output, state, [
        [0xB4, 0, 4], [0xB4, 32, 2], [0xC4, 34], [0xB4, 7, 88], [0xB4, 10, 47],
        [0xB4, 64, 127], [0xB4, 66, 127], [0xB4, 67, 127], [0xE4, 56, 100], [0xD4, 77],
    ])
    if during_mute:
        _toggle(worker, output, state, False)
    _play(worker, output, state, [[0xB4, 121, 0], [0xB4, 66, 71]])
    if not during_mute:
        _toggle(worker, output, state, False)
    output.messages.clear()
    _toggle(worker, output, state, True)
    assert output.messages[:3] == [[0xB4, 0, 4], [0xB4, 32, 2], [0xC4, 34]]
    assert output.messages.count([0xB4, 121, 0]) == int(during_mute)
    assert not any([0xB4, cc, 127] in output.messages for cc in (64, 66, 67))
    for message in ([0xB4, 7, 44], [0xB4, 10, 47], [0xB4, 66, 71], [0xE4, 0, 64], [0xD4, 0]):
        assert message in output.messages
    if during_mute:
        assert output.messages.index([0xB4, 121, 0]) < output.messages.index([0xB4, 66, 71])


@pytest.mark.parametrize("value", [(0, 64), (31, 127), (1, 0)])
def test_unmute_applies_the_last_pitch_bend_including_center(value):
    output, state = _Output([]), {}
    worker = MidiOutputWorker(b"", "Test output")
    _play(worker, output, state, [[0xE4, 1, 85]])
    _toggle(worker, output, state, False)
    output.messages.clear()
    _play(worker, output, state, [[0xE4, 2, 77], [0xE4, *value]])
    assert not output.messages
    _toggle(worker, output, state, True)
    assert [msg for msg in output.messages if msg[0] == 0xE4] == [[0xE4, *value]]


@pytest.mark.parametrize("start_muted", [True, False])
def test_parameter_writes_keep_selector_and_data_order_and_relative_writes_are_not_repeated(start_muted):
    output, state = _Output([]), {}
    worker = MidiOutputWorker(b"", "Test output", enabled_channels=set() if start_muted else {5})
    selectors = [[0xB4, 101, 0], [0xB4, 100, 1]]
    _play(worker, output, state, selectors)
    if not start_muted:
        _toggle(worker, output, state, False)
    output.messages.clear()
    writes = [
        [0xB4, 6, 1], [0xB4, 38, 5], [0xB4, 96, 0], [0xB4, 96, 0],
        [0xB4, 99, 2], [0xB4, 98, 3], [0xB4, 6, 7], [0xB4, 97, 0],
        [0xB4, 121, 0],
        [0xB4, 101, 0], [0xB4, 100, 0], [0xB4, 6, 12], [0xB4, 101, 127], [0xB4, 100, 127],
    ]
    _play(worker, output, state, writes)
    assert not output.messages
    _toggle(worker, output, state, True)
    assert output.messages[3:3 + len(selectors + writes)] == selectors + writes
    _toggle(worker, output, state, False)
    output.messages.clear()
    _toggle(worker, output, state, True)
    assert not [msg for msg in output.messages if msg[0] == 0xB4 and msg[1] in {6, 38, 96, 97, 121}]
