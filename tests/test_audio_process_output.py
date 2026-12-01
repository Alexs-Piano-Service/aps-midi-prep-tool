"""Offline audio subprocesses drain diagnostics and are reaped on cancellation."""

from pathlib import Path
import subprocess
import sys
import time

import pytest

from aps_midi_prep_tool_app import main_window


@pytest.mark.parametrize("renderer", ["export", "preview", "mp3"])
@pytest.mark.parametrize("cancel", [False, True])
def test_noisy_audio_process_drains_both_pipes_and_closes_handles(tmp_path, monkeypatch, renderer, cancel):
    source = tmp_path / "input.mid"
    source.write_bytes(bytes.fromhex(
        "4d54686400000006000000010060"  # Type 0, one track, 96 PPQ.
        "4d54726b0000000c00903c6060803c0000ff2f00"
    ))
    soundfont = tmp_path / "piano.sf2"
    soundfont.write_bytes(b"test font")
    output = tmp_path / "audio.wav"
    ready = tmp_path / "diagnostics-written"
    processes = []
    real_popen = subprocess.Popen
    script = '''
from pathlib import Path
import sys
import time

for _ in range(512):
    sys.stdout.buffer.write(b"diagnostic " * 256 + b"\\xff\\n")
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"warning " * 256 + b"\\xff\\n")
    sys.stderr.buffer.flush()
Path(sys.argv[1]).write_bytes(b"complete audio")
Path(sys.argv[2]).touch()
if sys.argv[3] == "cancel":
    time.sleep(60)
'''

    def launch(_args, **kwargs):
        process = real_popen(
            [sys.executable, "-c", script, str(output), str(ready), "cancel" if cancel else "finish"],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(main_window.subprocess, "Popen", launch)
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "fluidsynth")
    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "lame")
    deadline = time.monotonic() + 5

    def cancelled():
        return (cancel and ready.exists()) or time.monotonic() >= deadline

    worker = main_window.MidiPreviewRenderWorker(b"", [], 1, str(output))
    monkeypatch.setattr(worker, "_cancel_requested", cancelled)

    def render():
        if renderer == "export":
            main_window._render_midi_file_to_wav(str(source), str(soundfont), str(output), cancelled)
        elif renderer == "preview":
            rendered, engine = worker._render_with_fluidsynth(str(source), str(soundfont))
            assert rendered and engine.startswith("FluidSynth")
        else:
            main_window._convert_wav_for_audio_export(str(source), str(output), "mp3", cancelled)

    try:
        if cancel:
            with pytest.raises(RuntimeError, match="cancelled"):
                render()
        else:
            render()
        assert ready.exists(), "Child blocked before it could finish writing its diagnostics"
        assert output.read_bytes() == b"complete audio"
        assert len(processes) == 1
        assert processes[0].poll() is not None
        assert processes[0].stdout.closed and processes[0].stderr.closed
        assert worker._process is None
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()
