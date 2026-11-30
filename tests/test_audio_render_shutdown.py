"""Escape and main-window shutdown keep real render threads alive until finished."""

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

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog
from aps_midi_prep_tool_app import main_window

mode, directory = sys.argv[1:]
started, release, finished = threading.Event(), threading.Event(), threading.Event()

def render(self):
    started.set()
    # Cancellation can take time inside the renderer. Keep the real QThread
    # running until the GUI event loop explicitly permits completion.
    if not release.wait(8):
        return
    self.renderFailed.emit("Audio rendering cancelled.")

main_window.BatchAudioRenderWorker.run = render
main_window.MidiTitleWindow._log_event = lambda *a, **k: None
main_window._available_soundfonts = lambda: []
main_window._find_fluidsynth_command = lambda: "test-fluidsynth"
app = QApplication([])
app.setQuitOnLastWindowClosed(True)
window = main_window.MidiTitleWindow(settings=QSettings(str(Path(directory) / "settings.ini"), QSettings.IniFormat))
dialog = main_window.BatchAudioRenderDialog([{"path": "test.mid"}], window)
window.audioRenderDialog = dialog
window.show()
dialog.show()
dialog.start_render()
worker = dialog.render_worker
assert worker is not None
worker.finished.connect(finished.set, Qt.DirectConnection)
failures, heartbeats = [], []
heartbeat = QTimer()
heartbeat.setInterval(5)

def check_shutdown_progress():
    try:
        assert window.isVisible(), "main window closed before rendering stopped"
        assert worker.isRunning() and worker.isInterruptionRequested()
        assert dialog.render_worker is worker
        assert not finished.is_set(), "worker finished before GUI responsiveness was checked"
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
        if mode == "escape":
            QTest.keyClick(dialog, Qt.Key_Escape)
        elif mode == "reject":
            dialog.reject()
        elif mode == "done":
            dialog.done(QDialog.Rejected)
        elif mode == "close":
            dialog.close()
        elif mode in ("hidden", "older-hidden"):
            dialog.hide()
            if mode == "older-hidden":
                # Main-window shutdown must inspect older dialogs too.
                window.audioRenderDialog = main_window.BatchAudioRenderDialog([], window)
        elif mode == "cancel":
            dialog.cancel_button.click()
        if mode not in ("hidden", "older-hidden", "main"):
            assert worker.isInterruptionRequested(), "dismissal did not request cancellation"
            assert dialog.isVisible(), "dialog closed while rendering"
        window.close()
        # Repeated requests must not discard the owner or add another worker.
        window.close()
        assert time.monotonic() - start < 1.0, "closing blocked the GUI thread"
        assert window.isVisible(), "main window closed while rendering"
        assert worker.isRunning() and worker.isInterruptionRequested()
        assert dialog.render_worker is worker
        assert not finished.is_set()
    except BaseException as exc:
        failures.append(repr(exc))
    # Observe GUI callbacks after the close request before releasing the
    # worker. Timer delivery can be delayed or coalesced on a busy runner, so
    # do not race a callback count against an independent release timer.
    heartbeat.start()

def watchdog():
    failures.append("shutdown did not finish")
    release.set()
    QTimer.singleShot(100, app.quit)

QTimer.singleShot(5000, watchdog)
QTimer.singleShot(20, attempt_close)
app.exec()
assert finished.is_set(), "event loop exited before QThread finished"
assert not failures, failures
assert dialog.render_worker is None
assert not dialog.isVisible()
assert len(heartbeats) == 5, f"Only {len(heartbeats)} GUI callbacks ran during shutdown"
print("audio shutdown finished safely", flush=True)
'''


@pytest.mark.parametrize("mode", ["escape", "reject", "done", "close", "hidden", "older-hidden", "main", "cancel"])
def test_render_cancellation_keeps_dialog_and_main_event_loop_alive(tmp_path, mode):
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT, mode, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "audio shutdown finished safely" in result.stdout
    assert "QThread: Destroyed" not in result.stderr
