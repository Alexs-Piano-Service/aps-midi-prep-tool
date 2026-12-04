"""Real selected/batch exports keep inspection settings after GM resets."""

from array import array
import io
import math
import sys
import wave

import mido
import pytest

from aps_midi_prep_tool_app import main_window
from test_file_inspection_actions import application, dialog_factory, _item
from test_soundfont_port_routing import _finish_render


def _song(reset):
    midi = mido.MidiFile(type=1, ticks_per_beat=480)
    track = mido.MidiTrack([mido.MetaMessage("midi_port", port=7)])
    midi.tracks.append(track)
    for index in range(2):
        if reset:
            track.append(mido.Message("sysex", data=[0x7e, 0x7f, 9, 1], time=480 if index else 0))
        track.extend([
            mido.Message("program_change", program=0, time=480 if index and not reset else 0),
            mido.Message("note_on", note=60, velocity=90, time=240),
            mido.Message("note_off", note=60, time=960),
        ])
    stream = io.BytesIO()
    midi.save(file=stream)
    return stream.getvalue()


def _rms(path, start, end):
    with wave.open(str(path), "rb") as audio:
        assert audio.getsampwidth() == 2
        rate = audio.getframerate()
        audio.setpos(round(start * rate))
        samples = array("h", audio.readframes(round((end - start) * rate)))
    if sys.byteorder != "little":
        samples.byteswap()
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


@pytest.mark.parametrize("scope", ["selected", "batch"])
def test_export_settings_survive_opening_and_mid_song_reset(
        audio_tools, application, dialog_factory, tmp_path, monkeypatch, scope):
    command, soundfont = audio_tools
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: command)
    successes = []
    monkeypatch.setattr(main_window.QMessageBox, "information", lambda *a, **k: successes.append(a))
    outputs = {}
    for setting in ("piano", "muted", "organ", "organ-without-reset"):
        source = tmp_path / f"{setting}.mid"
        original = _song(setting != "organ-without-reset")
        source.write_bytes(original)
        dialog = dialog_factory([_item(source)])
        dialog.soundfont_combo.addItem("Test font", str(soundfont))
        dialog.soundfont_combo.setCurrentIndex(dialog.soundfont_combo.count() - 1)
        dialog.tie_channel_levels_checkbox.setChecked(False)
        dialog.channel_level_sliders[1].setValue(0 if setting == "muted" else 100)
        if setting.startswith("organ"):
            combo = dialog.channel_program_combos[1]
            combo.setCurrentIndex(combo.findData(16))
            combo.activated.emit(combo.currentIndex())
        output_dir = tmp_path / f"{setting}-output"
        output_dir.mkdir()
        output = output_dir / f"{setting}.wav"
        monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName",
                            lambda *a, **k: (str(output), "WAV Audio (*.wav)"))
        monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *a, **k: str(output_dir))
        if scope == "selected":
            dialog.render_selected_song_action.trigger()
        else:
            dialog.render_all_wav_action.trigger()
        assert dialog.inspection_render_worker is not None
        _finish_render(dialog, application)
        assert source.read_bytes() == original
        outputs[setting] = output
    assert len(successes) == 4
    for start, end in ((0.5, 0.7), (2.25, 2.45)):
        levels = {setting: _rms(path, start, end) for setting, path in outputs.items()}
        assert levels["piano"] > 10, levels
        assert levels["muted"] < 2, levels
        assert levels["organ"] == pytest.approx(levels["organ-without-reset"], rel=0.15), levels
        assert abs(levels["organ"] - levels["piano"]) > levels["piano"] * 0.25, levels
