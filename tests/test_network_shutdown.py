"""Local stalled requests must not outlive their Qt owners or the event loop."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


_SCRIPT = r'''
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer
import json
import os
import socket
import ssl
import sys
import threading
import time

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtWidgets import QApplication
from aps_midi_prep_tool_app import main_window

if sys.platform != "win32":
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

operation, phase, directory = sys.argv[1:]
started, release = threading.Event(), threading.Event()
requests, failures, messages, closed_at, heartbeats = [], [], [], [], []
expected_requests = 3 if operation == "all" else 1
request_lock = threading.Lock()

def mark_started():
    with request_lock:
        requests.append(1)
        if len(requests) >= expected_requests:
            started.set()

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        assert json.loads(body) == {"report_id": "synthetic-test", "kind": "test"}
        assert self.headers["X-APS-Signature"].startswith("sha256=")
        assert self.headers["Content-Type"] == "application/json"
        self.do_GET()

    def do_GET(self):
        if phase.endswith("body"):
            self.send_response(500 if phase == "error-body" and self.command == "POST" else 200)
            self.send_header("Content-Length", "1048576")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"partial":')
            self.wfile.flush()
        elif phase == "finished":
            mark_started()
            assert release.wait(5)
            payload = b'{"latest_version":"9999.0","report_id":"synthetic-test"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            return
        mark_started()
        if phase != "finished":
            release.wait(10)

    def log_message(self, *args):
        pass

class StalledTLSHandler(BaseRequestHandler):
    def handle(self):
        self.request.recv(1024)
        mark_started()
        release.wait(10)

server = (ThreadingTCPServer(("127.0.0.1", 0), StalledTLSHandler)
          if phase == "tls" else ThreadingHTTPServer(("127.0.0.1", 0), Handler))
server.daemon_threads = True
if phase == "https-body":
    fixture_dir = Path("tests/fixtures/soundfont_tls").resolve()
    os.environ["SSL_CERT_FILE"] = str(fixture_dir / "localhost-cert.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(fixture_dir / "localhost-cert.pem", fixture_dir / "localhost-key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
server_thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
server_thread.start()
if phase == "dns":
    original_getaddrinfo = socket.getaddrinfo
    def delayed_getaddrinfo(*args, **kwargs):
        mark_started()
        assert release.wait(5)
        return original_getaddrinfo(*args, **kwargs)
    socket.getaddrinfo = delayed_getaddrinfo
scheme = "https" if phase in ("tls", "https-body") else "http"
url = "%s://localhost:%s/test" % (scheme, server.server_address[1])
main_window.UPDATE_CHECK_URL = url
main_window.MidiTitleWindow._bug_report_url = lambda self: url
main_window.MidiTitleWindow._feedback_url = lambda self: url
main_window.MidiTitleWindow._bug_report_secret = lambda self: "synthetic secret"
main_window.MidiTitleWindow._feedback_secret = lambda self: "synthetic secret"
main_window.MidiTitleWindow._log_event = lambda *args, **kwargs: None
main_window._available_soundfonts = lambda: []
for name in ("_show_update_available_dialog", "_show_operation_error", "_show_bug_report_message"):
    setattr(main_window.MidiTitleWindow, name, lambda *args, **kwargs: messages.append(args))
main_window.QMessageBox.information = lambda *args, **kwargs: messages.append(args)

app = QApplication([])
app.setQuitOnLastWindowClosed(True)
window = main_window.MidiTitleWindow(settings=QSettings(str(Path(directory) / "settings.ini"), QSettings.IniFormat))
window.show()
render = None
if operation in ("audio-first", "network-first"):
    render_release, render_finished = threading.Event(), threading.Event()
    class RenderWorker(main_window.BatchAudioRenderWorker):
        def run(self):
            assert render_release.wait(5)
            assert self.isInterruptionRequested()
    render = main_window.BatchAudioRenderDialog([], window)
    render.render_worker = RenderWorker([], "", directory, "wav", render)
    render.render_worker.finished.connect(render_finished.set, Qt.DirectConnection)
    render.render_worker.finished.connect(render._on_render_worker_finished)
    render.render_worker.start()
    render.show()
payload = {"report_id": "synthetic-test", "kind": "test"}
if operation in ("manual", "all", "audio-first", "network-first"):
    window.helpCheckUpdatesAction.trigger()
elif operation == "startup":
    window.schedule_startup_update_check()
if operation in ("bug", "all"):
    window._submit_bug_report(payload)
if operation in ("feedback", "all"):
    window._submit_feedback(payload)

worker_names = {
    "manual": ["updateCheckWorker"], "startup": ["updateCheckWorker"],
    "bug": ["bugReportWorker"], "feedback": ["feedbackWorker"],
    "all": ["updateCheckWorker", "bugReportWorker", "feedbackWorker"],
    "audio-first": ["updateCheckWorker"], "network-first": ["updateCheckWorker"],
}[operation]
finished_events = []
heartbeat = QTimer()
heartbeat.setInterval(5)
heartbeat.timeout.connect(lambda: heartbeats.append(1))
heartbeat.start()

def check_startup_during_render_shutdown():
    if window.updateCheckWorker is not None:
        QTimer.singleShot(10, check_startup_during_render_shutdown)
        return
    try:
        assert render.render_worker is not None
        window.check_for_updates(manual=False)
        assert window.updateCheckWorker is None, "Startup check restarted while render shutdown was pending"
    except BaseException as exc:
        failures.append(repr(exc))
    finally:
        render_release.set()

def attempt_close():
    if not started.is_set():
        QTimer.singleShot(10, attempt_close)
        return
    try:
        workers = [getattr(window, name) for name in worker_names]
        assert all(worker is not None for worker in workers)
        for worker in workers:
            finished = threading.Event()
            worker.finished.connect(finished.set, Qt.DirectConnection)
            finished_events.append(finished)
        if phase == "finished":
            # Finished is queued to the GUI, but its owner cleanup has not run.
            release.set()
            for worker in workers:
                assert worker.wait(3000)
        closed_at.append(time.monotonic())
        window.close()
        window.close()
        assert time.monotonic() - closed_at[0] < 1.0
        assert window.isVisible(), "Main window closed before finished handlers ran"
        assert all(getattr(window, name) is worker for name, worker in zip(worker_names, workers))
        # A scheduled startup check must not launch a replacement during close.
        window.check_for_updates(manual=False)
        assert window.updateCheckWorker is (workers[0] if worker_names[0] == "updateCheckWorker" else None)
        if render is not None:
            assert render.isVisible() and render.render_worker is not None
            if operation == "audio-first":
                QTimer.singleShot(50, render_release.set)
            else:
                QTimer.singleShot(10, check_startup_during_render_shutdown)
        if phase == "dns":
            QTimer.singleShot(150 if operation == "audio-first" else 100, release.set)
    except BaseException as exc:
        failures.append(repr(exc))
        release.set()
        if render is not None:
            render_release.set()
        window.close()

def watchdog():
    failures.append("Application did not finish request cancellation promptly")
    release.set()
    if render is not None:
        render_release.set()
    window.close()

watchdog_timer = QTimer()
watchdog_timer.setSingleShot(True)
watchdog_timer.timeout.connect(watchdog)
watchdog_timer.start(6000)
QTimer.singleShot(20, attempt_close)
app.exec()
elapsed = time.monotonic() - closed_at[0] if closed_at else 100
release.set()
server.shutdown()
server.server_close()
server_thread.join(1)
assert not failures, failures
assert elapsed < 3.0, elapsed
assert heartbeats
assert not messages, messages
assert all(getattr(window, name) is None for name in worker_names)
assert not window._network_workers()
assert window._network_shutdown_complete
if render is not None:
    assert render_finished.is_set()
    assert render.render_worker is None and not render.isVisible()
if phase != "finished":
    assert all(event.is_set() for event in finished_events), "event loop exited before QThread finished"
assert len(requests) == expected_requests
print("network shutdown finished safely", flush=True)
'''


@pytest.mark.parametrize("operation,phase", [
    (operation, phase)
    for phase in ("headers", "body", "error-body", "https-body", "tls", "dns", "finished")
    for operation in ("manual", "startup", "feedback", "bug", "all")
] + [("audio-first", "dns"), ("network-first", "body")])
def test_network_requests_keep_main_window_alive_until_finished(tmp_path, operation, phase):
    environment = dict(
        os.environ, QT_QPA_PLATFORM="offscreen",
        no_proxy="localhost,127.0.0.1", NO_PROXY="localhost,127.0.0.1",
    )
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT, operation, phase, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], env=environment,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "network shutdown finished safely" in result.stdout
    assert "QThread: Destroyed" not in result.stderr
