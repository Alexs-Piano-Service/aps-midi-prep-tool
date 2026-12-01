"""Real FluidSynth warning bursts must finish through every offline renderer."""

import subprocess
import time
import wave

import mido
import pytest

from aps_midi_prep_tool_app import main_window


@pytest.fixture
def noisy_midi(tmp_path):
    source = tmp_path / "warnings.mid"
    midi = mido.MidiFile(type=0)
    track = mido.MidiTrack([
        mido.Message("control_change", control=0, value=127),
        mido.Message("control_change", control=32, value=127),
    ])
    track.extend(mido.Message("program_change", program=index % 128) for index in range(4000))
    track.extend([
        mido.Message("note_on", note=60, velocity=80),
        mido.Message("note_off", note=60, time=96),
    ])
    midi.tracks.append(track)
    midi.save(source)
    return source


def test_fixture_produces_more_diagnostics_than_a_pipe_can_hold(audio_tools, noisy_midi, tmp_path, monkeypatch):
    command, soundfont = audio_tools
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    output = tmp_path / "control.wav"
    result = subprocess.run(
        [command, "-ni", "-q", "-F", str(output), "-T", "wav", "-r", "44100",
         str(soundfont), str(noisy_midi)],
        capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert len(result.stderr) > 256 * 1024
    with wave.open(str(output), "rb") as audio:
        assert audio.getnframes() > 0


@pytest.mark.parametrize("renderer", ["helper", "selected", "batch", "preview"])
def test_real_fluidsynth_warning_burst_finishes_offline_render(
        audio_tools, noisy_midi, tmp_path, monkeypatch, renderer):
    command, soundfont = audio_tools
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: command)
    monkeypatch.setattr(main_window, "_preview_audio_cache", lambda: main_window.PreviewAudioCache(tmp_path / "cache"))
    output = tmp_path / "output.wav"
    original = noisy_midi.read_bytes()
    failures, completed = [], []
    deadline = time.monotonic() + 10
    cancelled = lambda: time.monotonic() >= deadline

    if renderer == "helper":
        main_window._render_midi_file_to_wav(str(noisy_midi), str(soundfont), str(output), cancelled)
    else:
        if renderer == "selected":
            output.write_bytes(b"previous recording")
            worker = main_window.InspectionAudioRenderWorker(
                original, str(soundfont), str(output), "wav",
                expected_output=main_window.capture_audio_output(output),
            )
            worker.renderFinished.connect(completed.append)
            worker.renderFailed.connect(failures.append)
        elif renderer == "batch":
            output = tmp_path / "batch" / "warnings.wav"
            worker = main_window.BatchAudioRenderWorker(
                [{"path": str(noisy_midi)}], str(soundfont), str(output.parent), "wav",
            )
            worker.renderFinished.connect(lambda count, errors: (completed.append(count), failures.extend(errors)))
            worker.renderFailed.connect(failures.append)
        else:
            worker = main_window.MidiPreviewRenderWorker(original, [], .1, str(output), str(soundfont))
            worker.previewReady.connect(lambda path, engine: completed.append(engine))
            worker.previewFailed.connect(failures.append)
        monkeypatch.setattr(worker, "_cancel_requested", cancelled)
        worker.run()
        assert not failures, failures
        assert completed
        if renderer == "batch":
            assert completed == [1]
        if renderer == "preview":
            assert completed[0].startswith("FluidSynth")
            assert worker._process is None
    assert noisy_midi.read_bytes() == original
    with wave.open(str(output), "rb") as audio:
        assert audio.getnframes() > 0
    assert not list(tmp_path.rglob(".aps_*"))
