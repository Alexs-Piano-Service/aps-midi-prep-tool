"""Inspection's audible sustain follows resets and same-tick source order."""

from array import array
from itertools import permutations
import wave

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.preview_audio_cache import PreviewAudioCache
from test_file_inspection_actions import _item, application, dialog_factory
from test_pedal_playback_timeline import _midi


RESETS = [
    b"\xB0\x79\x00",  # Reset All Controllers
    b"\xF0\x05\x7E\x7F\x09\x01\xF7",  # GM System On
    b"\xF0\x05\x7E\x10\x09\x03\xF7",  # GM2 System On
    b"\xF0\x0A\x41\x10\x42\x12\x40\x00\x7F\x00\x41\xF7",  # GS Reset
    b"\xF0\x08\x43\x12\x4C\x00\x00\x7E\x00\xF7",  # XG System On
    b"\xF7\x01\xFF",  # Escaped System Reset
]


def _render_dialog_preview(source, path, dialog_factory):
    path.write_bytes(source)
    dialog = dialog_factory([_item(path)])
    preview_notes = dialog._notes_for_preview_render()
    output = path.with_suffix(".wav")
    worker = main_window.MidiPreviewRenderWorker(
        dialog._filtered_midi_bytes_for_preview(), preview_notes,
        dialog._preview_duration(), str(output),
    )
    errors = []
    worker.previewFailed.connect(errors.append)
    worker.run()
    assert not errors
    with wave.open(str(output), "rb") as audio:
        rate = audio.getframerate()
        samples = array("h", audio.readframes(audio.getnframes()))
    assert path.read_bytes() == source
    return dialog, preview_notes, rate, samples


@pytest.mark.parametrize("release_events", [[reset] for reset in RESETS] + [[b"\xB0\x40\x7F", b"\xB0\x40\x00"]],
                         ids=["cc121", "gm", "gm2", "gs", "xg", "system", "same-tick-on-off"])
def test_dialog_builtin_preview_releases_sustain_like_explicit_pedal_off(
        dialog_factory, tmp_path, monkeypatch, release_events):
    monkeypatch.setattr(main_window, "_find_preview_soundfont", lambda: "")
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "")
    monkeypatch.setattr(main_window, "_preview_audio_cache", lambda: PreviewAudioCache(tmp_path / "cache"))

    def source(final_events):
        return _midi([
            (0, b"\xFF\x21\x01\x07"), (0, b"\x90\x3C\x64"),
            (120, b"\xB0\x40\x7F"), (240, b"\x80\x3C\x00"),
            *((480, event) for event in final_events),
        ], format_type=0, end_tick=960)

    dialog, notes, rate, samples = _render_dialog_preview(
        source(release_events), tmp_path / "reset.mid", dialog_factory,
    )
    _control, control_notes, control_rate, control_samples = _render_dialog_preview(
        source([b"\xB0\x40\x00"]), tmp_path / "control.mid", dialog_factory,
    )
    assert dialog.current_notes[0]["end_sec"] == .25
    assert [(note["start_sec"], note["end_sec"]) for note in notes] == [(0, .5)]
    assert notes == control_notes
    assert rate == control_rate and samples == control_samples
    assert any(samples[int(rate * .3):int(rate * .4)])
    assert not any(samples[int(rate * .65):int(rate * .75)])


@pytest.mark.parametrize("release", [b"\xB0\x40\x00", RESETS[0], RESETS[1]],
                         ids=["pedal-off", "channel-reset", "device-reset"])
@pytest.mark.parametrize("repeat_press_first", [False, True], ids=["release-repress", "press-release-repress"])
def test_same_tick_release_then_repress_does_not_recapture_held_notes(
        dialog_factory, tmp_path, monkeypatch, release, repeat_press_first):
    monkeypatch.setattr(main_window, "_find_preview_soundfont", lambda: "")
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "")
    monkeypatch.setattr(main_window, "_preview_audio_cache", lambda: PreviewAudioCache(tmp_path / "cache"))
    source = _midi([
        (0, b"\x90\x3C\x64"), (120, b"\xB0\x40\x7F"),
        (240, b"\x80\x3C\x00"),
        *([(480, b"\xB0\x40\x7F")] if repeat_press_first else []),
        (480, release), (480, b"\xB0\x40\x7F"),
        (600, b"\x90\x40\x64"), (720, b"\x80\x40\x00"),
        (840, b"\xB0\x40\x00"),
    ], format_type=0, end_tick=960)
    _dialog, notes, rate, samples = _render_dialog_preview(source, tmp_path / "repress.mid", dialog_factory)
    assert [(note["pitch"], note["end_sec"]) for note in notes] == [(60, .5), (64, .875)]
    assert not any(samples[int(rate * .55):int(rate * .6)])
    assert any(samples[int(rate * .8):int(rate * .85)])


def test_continuous_pressed_value_changes_keep_sustaining_until_release():
    source = _midi([
        (0, b"\x90\x3C\x64"), (120, b"\xB0\x40\x7F"),
        (240, b"\x80\x3C\x00"), (480, b"\xB0\x40\x50"),
        (720, b"\xB0\x40\x00"),
    ], format_type=0, end_tick=960)
    inspected = main_window._inspect_midi_bytes(source)
    notes = main_window._notes_with_sustain_pedal(inspected["notes"], inspected["pedals"])
    assert notes[0]["end_sec"] == .75


@pytest.mark.parametrize("events", list(permutations(("note-off", "release", "press"))))
@pytest.mark.parametrize("release", [b"\xB0\x40\x00", RESETS[0], RESETS[1]])
def test_note_release_order_at_reset_and_repress_boundary(events, release):
    messages = {"note-off": b"\x80\x3C\x00", "release": release, "press": b"\xB0\x40\x7F"}
    source = _midi([
        (0, b"\x90\x3C\x64"), (120, b"\xB0\x40\x7F"),
        *((480, messages[event]) for event in events),
        (840, b"\xB0\x40\x00"),
    ], format_type=0, end_tick=960)
    inspected = main_window._inspect_midi_bytes(source)
    notes = main_window._notes_with_sustain_pedal(inspected["notes"], inspected["pedals"])
    assert notes[0]["end_sec"] == (.875 if events == ("release", "press", "note-off") else .5)


@pytest.mark.parametrize("press_first", [False, True])
@pytest.mark.parametrize("separate_tracks", [False, True])
def test_pedal_press_cannot_recapture_note_released_earlier_at_same_tick(press_first, separate_tracks):
    events = [b"\xB0\x40\x7F", b"\x80\x3C\x00"] if press_first else [b"\x80\x3C\x00", b"\xB0\x40\x7F"]
    tracks = (
        [[(0, b"\x90\x3C\x64"), (480, events[0])], [(480, events[1]), (840, b"\xB0\x40\x00")]]
        if separate_tracks else
        [[(0, b"\x90\x3C\x64"), *((480, event) for event in events), (840, b"\xB0\x40\x00")]]
    )
    inspected = main_window._inspect_midi_bytes(_midi(*tracks, end_tick=960))
    notes = main_window._notes_with_sustain_pedal(inspected["notes"], inspected["pedals"])
    assert notes[0]["end_sec"] == (.875 if press_first else .5)


@pytest.mark.parametrize("format_type", [1, 2])
@pytest.mark.parametrize("reset", [RESETS[0], RESETS[1]], ids=["channel-reset", "device-reset"])
def test_reset_only_closes_pedals_for_its_sequence_port_and_channels(format_type, reset):
    source = _midi(
        [(0, b"\xFF\x21\x01\x07"),
         (0, b"\x90\x3C\x64"), (0, b"\x91\x40\x64"),
         (120, b"\xB0\x40\x7F"), (120, b"\xB1\x40\x7F"),
         (240, b"\x80\x3C\x00"), (240, b"\x81\x40\x00"),
         (480, reset)],
        [(0, b"\xFF\x21\x01\x07"), (0, b"\x90\x43\x64"),
         (120, b"\xB0\x40\x7F"), (240, b"\x80\x43\x00")],
        [(0, b"\xFF\x21\x01\x08"), (0, b"\x90\x48\x64"),
         (120, b"\xB0\x40\x7F"), (240, b"\x80\x48\x00")],
        format_type=format_type, end_tick=960,
    )
    inspected = main_window._inspect_midi_bytes(source)
    notes = main_window._notes_with_sustain_pedal(inspected["notes"], inspected["pedals"])
    assert {note["pitch"]: note["end_sec"] for note in notes} == {
        60: .5, 64: 1 if reset == RESETS[0] else .5,
        67: .5 if format_type == 1 else 1, 72: 1,
    }


@pytest.mark.parametrize("controller", [64, 66, 67])
@pytest.mark.parametrize("release_first", [False, True])
def test_same_tick_pedals_keep_source_order_without_fabricating_duration(controller, release_first):
    press, release = bytes([0xB0, controller, 127]), bytes([0xB0, controller, 0])
    source = _midi([(480, release if release_first else press),
                    (480, press if release_first else release)],
                   format_type=0, end_tick=960)
    pedals = main_window._inspect_midi_bytes(source)["pedals"]
    assert [(pedal["start_sec"], pedal["end_sec"]) for pedal in pedals] == (
        [(.5, 1)] if release_first else []
    )


@pytest.mark.parametrize("release_track", [0, 1])
def test_same_tick_pedals_keep_original_track_order_on_shared_destination(release_track):
    tracks = [[(480, b"\xB0\x40\x7F")]]
    tracks.insert(release_track, [(480, b"\xB0\x40\x00")])
    pedals = main_window._inspect_midi_bytes(_midi(*tracks, end_tick=960))["pedals"]
    assert [(pedal["start_sec"], pedal["end_sec"]) for pedal in pedals] == (
        [(.5, 1)] if release_track == 0 else []
    )


def test_reset_segments_use_sequence_tempo_and_preserve_short_intervals():
    source = _midi(
        [(0, b"\xFF\x51\x03\x0F\x42\x40"), (120, b"\xB0\x40\x7F"),
         (121, RESETS[0])],
        [(0, b"\xFF\x51\x03\x03\xD0\x90"), (120, b"\xB0\x40\x7F"),
         (121, RESETS[1])],
        format_type=2, end_tick=960,
    )
    pedals = sorted(main_window._inspect_midi_bytes(source)["pedals"], key=lambda p: p["sequence"])
    assert [(pedal["start_tick"], pedal["end_tick"]) for pedal in pedals] == [(120, 121), (120, 121)]
    assert [pedal["end_sec"] - pedal["start_sec"] for pedal in pedals] == pytest.approx([1 / 480, .25 / 480])


@pytest.mark.parametrize("raw", [b"\xB0\x7B\x00", b"\xFF\x01\x01\xFF",
                                b"\xF0\x07\x7F\x7F\x04\x01\x00\x40\xF7"])
def test_unrelated_events_do_not_reset_pedals(raw):
    source = _midi([(120, b"\xB0\x40\x7F"), (480, raw)], format_type=0, end_tick=960)
    pedals = main_window._inspect_midi_bytes(source)["pedals"]
    assert [(pedal["start_sec"], pedal["end_sec"]) for pedal in pedals] == [(.125, 1)]
