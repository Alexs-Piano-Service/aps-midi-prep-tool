"""Inspect/Preview retains real render workers through dismissal and app exit."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


_SCRIPT = r'''
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import mido
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton
from aps_midi_prep_tool_app import main_window

# Device discovery is independent of worker ownership and needs host sockets
# on some platforms. Keep it silent while retaining the real Qt event loop.
sys.path.insert(0, str(Path("tests").resolve()))
from test_file_inspection_actions import _SilentPlayer, _SilentAudioOutput
from test_audio_output_routing import _FakeMediaDevices
from aps_midi_prep_tool_app import audio_output_routing
main_window.QMediaPlayer = _SilentPlayer
main_window.QAudioOutput = _SilentAudioOutput
audio_output_routing.QMediaDevices = _FakeMediaDevices

if sys.platform != "win32":
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

render_mode, close_path, directory = sys.argv[1:]
directory = Path(directory)
started, release, finished = threading.Event(), threading.Event(), threading.Event()
failures, messages, temporary_paths, heartbeats = [], [], [], []

def render(midi_path, soundfont_path, wav_path, cancel_callback=None, **kwargs):
    assert mido.MidiFile(midi_path).tracks
    assert Path(soundfont_path).is_file()
    temporary_paths.extend([Path(midi_path), Path(wav_path)])
    started.set()
    if not release.wait(8):
        raise RuntimeError("Test renderer timed out")
    assert cancel_callback(), "Renderer did not receive cancellation"
    raise RuntimeError("Audio rendering cancelled.")

source = directory / "song.mid"
song = mido.MidiFile(type=0)
song.tracks.append(mido.MidiTrack([
    mido.Message("note_on", note=60, velocity=80),
    mido.Message("note_off", note=60, time=480),
]))
song.save(source)
original = source.read_bytes()
font = directory / "test.sf2"
font.write_bytes(b"test font")
output = directory / "selected.wav"
output.write_bytes(b"previous output")
main_window._render_midi_file_to_wav = render
main_window._preview_audio_cache = lambda: main_window.PreviewAudioCache(directory / "cache")
main_window.MidiPreviewRenderWorker._render_with_fluidsynth = lambda self, midi, font: render(
    midi, font, self.output_path, cancel_callback=self._cancel_requested,
)
main_window._available_soundfonts = lambda: [{"name": "Test piano", "path": str(font)}]
main_window._find_fluidsynth_command = lambda: "test-fluidsynth"
main_window._midi_output_ports = lambda: ([], "")
if render_mode == "midi":
    class MidiOutput:
        closed = False

        def get_current_api(self):
            return 3

        def get_ports(self):
            return ["Test MIDI"]

        def open_port(self, index):
            started.set()
            assert release.wait(8), "Test MIDI device timed out"
            assert worker.isInterruptionRequested()

        def send_message(self, message):
            pass

        def close_port(self):
            self.closed = True

    midi_output = MidiOutput()
    sys.modules["rtmidi"] = SimpleNamespace(MidiOut=lambda **kwargs: midi_output)
    main_window._midi_output_ports = lambda: ([(3, "Test MIDI")], "")
main_window.MidiTitleWindow._log_event = lambda *a, **k: None
main_window.QFileDialog.getSaveFileName = lambda *a, **k: (str(output), "WAV audio (*.wav)")
main_window.QFileDialog.getExistingDirectory = lambda *a, **k: str(directory)
main_window.QMessageBox.question = lambda *a, **k: main_window.QMessageBox.Yes
for name in ("information", "warning", "critical"):
    setattr(main_window.QMessageBox, name, lambda *a, **k: messages.append(a))

app = QApplication([])
app.setQuitOnLastWindowClosed(True)
window = main_window.MidiTitleWindow(settings=QSettings(str(directory / "settings.ini"), QSettings.IniFormat))
window._load_regular_files([str(source)], "", prepare_destination=False)
window.show()
window.show_file_inspection_tool()
dialog = window.fileInspectionDialog
assert dialog.isVisible()
if render_mode == "selected":
    dialog.render_selected_song_action.trigger()
elif render_mode == "all":
    dialog.render_all_wav_action.trigger()
else:
    if render_mode == "midi":
        index = next(index for index in range(dialog.output_combo.count())
                     if dialog.output_combo.itemData(index) == ("midi", 3, "Test MIDI"))
        dialog.output_combo.setCurrentIndex(index)
    dialog.play_button.click()
worker_attribute, expected_class = {
    "selected": ("inspection_render_worker", main_window.InspectionAudioRenderWorker),
    "all": ("inspection_render_worker", main_window.BatchAudioRenderWorker),
    "preview": ("preview_render_worker", main_window.MidiPreviewRenderWorker),
    "midi": ("midi_output_worker", main_window.MidiOutputWorker),
}[render_mode]
worker = getattr(dialog, worker_attribute)
assert isinstance(worker, expected_class)
worker.finished.connect(finished.set, Qt.DirectConnection)
heartbeat = QTimer()
heartbeat.setInterval(5)

def check_shutdown_progress():
    try:
        assert window.isVisible(), "Main window closed before rendering stopped"
        assert worker.isRunning() and worker.isInterruptionRequested()
        assert getattr(dialog, worker_attribute) is worker
        assert not finished.is_set(), "Worker finished before GUI responsiveness was checked"
        heartbeats.append(1)
    except BaseException as exc:
        failures.append(repr(exc))
    if failures or len(heartbeats) == 5:
        heartbeat.stop()
        release.set()

heartbeat.timeout.connect(check_shutdown_progress)

def attempt_close():
    if not started.is_set():
        QTimer.singleShot(10, attempt_close)
        return
    try:
        start = time.monotonic()
        if close_path in ("escape", "dialog-only"):
            QTest.keyClick(dialog, Qt.Key_Escape)
        elif close_path == "reject":
            dialog.reject()
        elif close_path == "done":
            dialog.done(QDialog.Accepted)
        elif close_path == "close":
            dialog.close()
        elif close_path == "button":
            next(button for button in dialog.findChildren(QPushButton) if button.text() == "Close").click()
        elif close_path in ("hidden", "older-hidden"):
            dialog.hide()
            if close_path == "older-hidden":
                window.show_file_inspection_tool()
                assert window.fileInspectionDialog is not dialog
        cancelled_on_dismissal = worker.isInterruptionRequested()
        visible_on_dismissal = dialog.isVisible()
        if close_path == "dialog-only":
            dialog.finished.connect(window.close)
        else:
            window.close()
            window.close()
        if close_path not in ("hidden", "older-hidden", "main"):
            assert cancelled_on_dismissal, "Dismissal did not cancel rendering"
            assert visible_on_dismissal, "Dialog disappeared while rendering"
        assert time.monotonic() - start < 1.0, "Closing blocked the GUI thread"
        assert window.isVisible(), "Main window closed before rendering stopped"
        assert worker.isRunning() and worker.isInterruptionRequested()
        assert getattr(dialog, worker_attribute) is worker
        assert not finished.is_set()
    except BaseException as exc:
        failures.append(repr(exc))
    # Observe GUI callbacks after the close request before releasing the
    # worker. Timer delivery can be delayed or coalesced on a busy runner, so
    # do not race a callback count against an independent release timer.
    heartbeat.start()

def watchdog():
    failures.append("Shutdown did not finish")
    release.set()
    QTimer.singleShot(100, app.quit)

QTimer.singleShot(5000, watchdog)
QTimer.singleShot(20, attempt_close)
app.exec()
assert finished.is_set(), "Event loop exited before QThread finished"
assert not failures, failures
assert not messages, messages
assert getattr(dialog, worker_attribute) is None, "Finished handler did not run"
assert not dialog.isVisible()
if close_path == "done":
    assert dialog.result() == QDialog.Accepted
assert len(heartbeats) == 5, f"Only {len(heartbeats)} GUI callbacks ran during shutdown"
if render_mode == "midi":
    assert midi_output.closed
else:
    assert temporary_paths and all(not path.exists() for path in temporary_paths)
assert source.read_bytes() == original
assert output.read_bytes() == b"previous output"
print("inspection shutdown finished safely", flush=True)
'''


@pytest.mark.parametrize("render_mode", ["selected", "all", "preview", "midi"])
@pytest.mark.parametrize("close_path", [
    "escape", "reject", "done", "close", "button", "main", "hidden", "older-hidden", "dialog-only",
])
def test_inspection_render_action_defers_dialog_and_application_shutdown(tmp_path, render_mode, close_path):
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT, render_mode, close_path, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "inspection shutdown finished safely" in result.stdout
    assert "QThread: Destroyed" not in result.stderr
