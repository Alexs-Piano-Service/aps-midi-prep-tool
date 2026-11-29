"""Piano initialization must use the same destination as the prepared notes."""

from io import BytesIO
from pathlib import Path

import mido
import pytest

from aps_midi_prep_tool_app.markiv_backup.playback import _read_midi
from aps_midi_prep_tool_app.midi_channel_merger import merge_midi_channels_to_channel0_bytes
from aps_midi_prep_tool_app.midi_type0_converter import _convert_midi_bytes_to_type0
from aps_midi_prep_tool_app.smart_pianosoft_midi import parse_sps_midi


def _performance(port, *, note=60, program=40):
    events = [] if port is None else [mido.MetaMessage("midi_port", port=port)]
    if program is not None:
        events.append(mido.Message("program_change", program=program))
    return mido.MidiTrack(events + [
        mido.Message("note_on", note=note, velocity=80, time=240),
        mido.Message("note_off", note=note, time=480),
    ])


def _midi(*tracks, format_type=1, fingerprints=True):
    midi = mido.MidiFile(type=format_type, ticks_per_beat=480)
    conductor = [mido.MetaMessage("set_tempo", tempo=500000)]
    if fingerprints:
        for kind, seconds in ((0, 2), (2, 10)):
            conductor.append(mido.Message("sysex", data=[
                0x43, 0x71, 0x7B, kind, 0, seconds, 0, 0, 0, 0, *([1, 126] * 128),
            ]))
    if format_type == 0:
        assert len(tracks) == 1
        midi.tracks = [mido.MidiTrack(conductor + list(tracks[0]))]
    else:
        midi.tracks = [mido.MidiTrack(conductor), *tracks]
    stream = BytesIO()
    midi.save(file=stream)
    return stream.getvalue()


def _routed_channel_events(data):
    routed = []
    for track_index, track in enumerate(mido.MidiFile(file=BytesIO(data)).tracks):
        port = tick = 0
        for order, message in enumerate(track):
            tick += message.time
            if message.type == "midi_port":
                port = message.port
            elif not message.is_meta and hasattr(message, "channel"):
                routed.append((tick, track_index, order, port, message))
    return sorted(routed, key=lambda event: event[:3])


def _assert_piano_routes(source, prepared, *, independent_tracks=False):
    before = _routed_channel_events(source)
    after = _routed_channel_events(prepared)
    notes_before = [(tick, port, tuple(message.bytes())) for tick, _, _, port, message in before
                    if message.type in ("note_on", "note_off")]
    notes_after = [(tick, port, tuple(message.bytes())) for tick, _, _, port, message in after
                   if message.type in ("note_on", "note_off")]
    assert notes_after == notes_before
    programs = {}
    note_destinations = set()
    for tick, track, order, port, message in after:
        assert message.channel == 0
        destination = (track, port) if independent_tracks else port
        if message.type == "program_change":
            assert tick == 0
            assert message.program == 0
            assert destination not in programs
            programs[destination] = (tick, track, order)
        elif message.type in ("note_on", "note_off"):
            note_destinations.add(destination)
            assert destination in programs
            assert programs[destination] < (tick, track, order)
    assert programs.keys() == note_destinations
    return after


@pytest.fixture(params=["merge", "type0", "normalized_type0"])
def convert(request):
    if request.param == "merge":
        return merge_midi_channels_to_channel0_bytes
    return lambda data: _convert_midi_bytes_to_type0(
        data, remap_all_instruments_to_channel0=True,
        normalize_disklavier=request.param == "normalized_type0",
    )


@pytest.mark.parametrize("port", [None, 0, 7, 255])
@pytest.mark.parametrize("format_type", [0, 1])
def test_single_port_piano_preparation_remains_accepted_by_both_audio_parsers(
    tmp_path, convert, port, format_type,
):
    source = _midi(_performance(port), format_type=format_type)
    path = tmp_path / "song.mid"
    path.write_bytes(source)
    assert parse_sps_midi(path).events
    assert _read_midi(path)[1]

    prepared, changed = convert(source)

    assert changed
    routed = _assert_piano_routes(source, prepared)
    assert {event[3] for event in routed} == {port or 0}
    assert convert(prepared) == (prepared, False)
    path.write_bytes(prepared)
    assert parse_sps_midi(path).events
    assert _read_midi(path)[1]


@pytest.mark.parametrize("ports", [(7, 7), (None, 7), (7, 8)])
def test_piano_program_is_selected_once_per_used_destination(tmp_path, convert, ports):
    source = _midi(*[_performance(port, note=60 + index) for index, port in enumerate(ports)])

    prepared, _changed = convert(source)

    _assert_piano_routes(source, prepared)
    assert convert(prepared) == (prepared, False)
    path = tmp_path / "prepared.mid"
    path.write_bytes(prepared)
    for parser in (parse_sps_midi, _read_midi):
        if len(set(ports)) > 1:
            with pytest.raises(ValueError, match="multiple MIDI ports"):
                parser(path)
        else:
            parser(path)


def test_midtrack_port_changes_keep_programs_and_notes_on_their_destinations(convert):
    source = _midi(mido.MidiTrack([
        *_performance(7), *_performance(8, note=64), *_performance(7, note=67),
    ]))

    prepared, _changed = convert(source)

    _assert_piano_routes(source, prepared)
    assert convert(prepared) == (prepared, False)


def test_type2_initializes_each_independent_sequence_and_port():
    source = _midi(_performance(7), _performance(7, note=64), _performance(8, note=67),
                   format_type=2, fingerprints=False)

    prepared, changed = merge_midi_channels_to_channel0_bytes(source)

    assert changed
    _assert_piano_routes(source, prepared, independent_tracks=True)
    assert merge_midi_channels_to_channel0_bytes(prepared) == (prepared, False)


def test_previous_unrouted_piano_initialization_is_repaired(convert):
    # These bytes match the former bug: a canonical-looking piano program
    # precedes port 7, although all notes belong to port 7.
    track = _performance(7, program=None)
    track.insert(0, mido.Message("program_change", program=0))
    source = _midi(track)

    prepared, changed = convert(source)

    assert changed
    assert {event[3] for event in _assert_piano_routes(source, prepared)} == {7}


def test_normalization_missing_program_uses_the_notes_nonzero_port(tmp_path):
    source = _midi(_performance(7, program=None))

    prepared, changed = _convert_midi_bytes_to_type0(source, normalize_disklavier=True)

    assert changed
    _assert_piano_routes(source, prepared)
    path = tmp_path / "normalized.mid"
    path.write_bytes(prepared)
    assert parse_sps_midi(path).events
    assert _read_midi(path)[1]


def test_edit_merge_command_stages_a_playable_single_port_file(qt_application, tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from aps_midi_prep_tool_app import main_window

    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat)
    settings.setValue("language", "en")
    monkeypatch.setattr(main_window, "QSettings", lambda *args, **kwargs: settings)
    window = main_window.MidiTitleWindow()
    monkeypatch.setattr(window, "_channel_merging_options_dialog", lambda _rows: -1)
    monkeypatch.setattr(window, "_piano_overlap_behavior", lambda *_args: "off")
    monkeypatch.setattr(window, "_show_error_list", lambda *args, **kwargs: pytest.fail(str(args)))
    source = tmp_path / "SONG.MID"
    original = _midi(_performance(7))
    source.write_bytes(original)
    window._load_regular_files([str(source)], "Ready", prepare_destination=False)

    window.utilitiesMergeChannelsAction.trigger()

    assert "Piano channel merge staged for 1 file(s)." in window.status_label.text()
    prepared_path = window.pendingRegularConversions[str(source)]["temp_path"]
    prepared = Path(prepared_path).read_bytes()
    _assert_piano_routes(original, prepared)
    assert parse_sps_midi(prepared_path).events
    assert _read_midi(prepared_path)[1]
    assert source.read_bytes() == original
