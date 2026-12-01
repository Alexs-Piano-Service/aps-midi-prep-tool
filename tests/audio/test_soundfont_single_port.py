"""A nonzero MIDI port shared across tracks remains a valid SoundFont export."""

from array import array
import time
import wave

import mido

from aps_midi_prep_tool_app import main_window


def test_real_fluidsynth_renders_tracks_on_one_nonzero_port(audio_tools, tmp_path, monkeypatch):
    command, soundfont = audio_tools
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: command)
    source = tmp_path / "shared-port.mid"
    song = mido.MidiFile(type=1, ticks_per_beat=480)
    for note in (60, 67):
        song.tracks.append(mido.MidiTrack([
            mido.MetaMessage("midi_port", port=7),
            mido.Message("note_on", channel=0, note=note, velocity=80),
            mido.Message("note_off", channel=0, note=note, time=480),
        ]))
    song.save(source)
    original = source.read_bytes()
    output = tmp_path / "shared-port.wav"
    deadline = time.monotonic() + 10

    main_window._render_midi_file_to_wav(
        str(source), str(soundfont), str(output), cancel_callback=lambda: time.monotonic() >= deadline,
    )

    assert source.read_bytes() == original
    with wave.open(str(output), "rb") as audio:
        assert audio.getnframes() > 0
        assert audio.getsampwidth() == 2
        samples = array("h", audio.readframes(audio.getnframes()))
    assert max(abs(sample) for sample in samples) > 100, "Single-port control rendered silence"
