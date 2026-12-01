"""Inspection and built-in playback keep independent MIDI receivers separate."""

import pytest

from aps_midi_prep_tool_app import main_window
from test_file_inspection_actions import _item, application, dialog_factory
from test_midi_timing_regressions import render
from test_pedal_playback_timeline import _midi


def _overlapping_notes(format_type):
    return _midi(
        [(0, b"\xFF\x21\x01\x07"), (0, b"\x90\x3C\x64"),
         (960, b"\x80\x3C\x00")],
        [(0, b"\xFF\x21\x01" + bytes([7 if format_type == 2 else 8])),
         (240, b"\x90\x3C\x20"), (480, b"\x80\x3C\x00")],
        format_type=format_type, end_tick=960,
    )


@pytest.mark.parametrize("format_type", [1, 2], ids=["independent-ports", "independent-sequences"])
def test_inspection_dialog_and_builtin_audio_keep_note_pairs_separate(
        dialog_factory, tmp_path, monkeypatch, format_type):
    source = _overlapping_notes(format_type)
    path = tmp_path / "independent.mid"
    path.write_bytes(source)
    dialog = dialog_factory([_item(path)])
    assert sorted((note["track"], note["start_sec"], note["end_sec"])
                  for note in dialog.current_notes) == [(1, 0, 1), (2, .25, .5)]

    _inspection, rate, samples = render(source, tmp_path, monkeypatch)
    reference = _midi([(0, b"\x90\x3C\x64"), (960, b"\x80\x3C\x00")],
                      format_type=0, end_tick=960)
    _inspection, reference_rate, reference_samples = render(reference, tmp_path, monkeypatch)
    assert rate == reference_rate
    # The louder first note, rather than the softer second note, must remain
    # audible once the second receiver has released its note.
    assert samples[int(rate * .6):int(rate * .9)] == reference_samples[int(rate * .6):int(rate * .9)]
    assert path.read_bytes() == source


def test_port_switches_preserve_pairing_and_shared_destination_cross_track_release():
    source = _midi(
        [(0, b"\xFF\x21\x01\x07"), (0, b"\x90\x3C\x64"),
         (120, b"\xFF\x21\x01\x08"), (240, b"\x90\x3C\x20"),
         (480, b"\x80\x3C\x00")],
        [(0, b"\xFF\x21\x01\x07"), (960, b"\x80\x3C\x00")],
        end_tick=960,
    )
    notes = main_window._inspect_midi_bytes(source)["notes"]
    assert sorted((n["port"], n["track"], n["start_sec"], n["end_sec"])
                  for n in notes) == [(7, 1, 0, 1), (8, 1, .25, .5)]


def test_type_two_sequences_have_independent_tempos_and_unclosed_note_endings():
    source = _midi(
        [(0, b"\xFF\x51\x03\x03\xD0\x90"), (0, b"\x90\x3C\x64")],
        [(0, b"\xFF\x51\x03\x0F\x42\x40"), (0, b"\x90\x3C\x20"),
         (1920, b"\x80\x3C\x00")],
        format_type=2, end_tick=960,
    )
    inspected = main_window._inspect_midi_bytes(source)
    assert sorted((n["track"], n["end_tick"], n["end_sec"])
                  for n in inspected["notes"]) == [(1, 960, .5), (2, 1920, 4)]
    assert inspected["duration"] == 4


@pytest.mark.parametrize("format_type", [1, 2])
def test_sustain_does_not_extend_notes_in_another_destination(format_type):
    source = _midi(
        [(0, b"\xFF\x21\x01\x07"), (0, b"\x90\x3C\x64"),
         (120, b"\xB0\x40\x7F"), (240, b"\x80\x3C\x00"),
         (960, b"\xB0\x40\x00")],
        [(0, b"\xFF\x21\x01" + bytes([7 if format_type == 2 else 8])),
         (0, b"\x90\x40\x64"), (240, b"\x80\x40\x00")],
        format_type=format_type, end_tick=960,
    )
    inspected = main_window._inspect_midi_bytes(source)
    sustained = main_window._notes_with_sustain_pedal(inspected["notes"], inspected["pedals"])
    assert sorted((n["track"], n["end_sec"]) for n in sustained) == [(1, 1), (2, .25)]
