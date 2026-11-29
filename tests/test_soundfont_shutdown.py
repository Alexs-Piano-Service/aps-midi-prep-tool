"""Exercise real socket cancellation and Qt teardown in isolated processes."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


_SHUTDOWN_SCRIPT = r'''
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer
import os
import ssl
import sys
import threading
import time

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from aps_midi_prep_tool_app import main_window

kind, phase, close_path, directory = sys.argv[1:]
started, release = threading.Event(), threading.Event()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if phase.endswith("body"):
            self.send_response(200)
            self.send_header("Content-Length", "1048576")
            self.end_headers()
            self.wfile.write(b"RIFF partial download")
            self.wfile.flush()
        started.set()
        release.wait(10)

    def log_message(self, *args):
        pass

class StalledTLSHandler(BaseRequestHandler):
    def handle(self):
        self.request.recv(1024)  # ClientHello; never complete the handshake.
        started.set()
        release.wait(10)

server = (ThreadingTCPServer(("127.0.0.1", 0), StalledTLSHandler)
          if phase == "tls" else ThreadingHTTPServer(("127.0.0.1", 0), Handler))
server.daemon_threads = True
if phase.startswith("https"):
    fixture_dir = Path("tests/fixtures/soundfont_tls").resolve()
    os.environ["SSL_CERT_FILE"] = str(fixture_dir / "localhost-cert.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(fixture_dir / "localhost-cert.pem", fixture_dir / "localhost-key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
thread.start()
scheme = "https" if phase == "tls" or phase.startswith("https") else "http"
url = "%s://localhost:%s/font.sf3" % (scheme, server.server_address[1])
app = QApplication([])
app.setQuitOnLastWindowClosed(True)
main_window.MidiTitleWindow._log_event = lambda *args, **kwargs: None
main_window._available_soundfonts = lambda: []
main_window._soundfont_catalog_url = lambda: url
output = Path(directory) / "font.sf3"
output.write_bytes(b"original SoundFont")
main_window._downloaded_soundfont_path = lambda filename: str(output)
if kind == "download":
    # Avoid a second, unrelated catalog request while testing the download.
    main_window.SoundFontManagerDialog.refresh_catalog = lambda self: None
window = main_window.MidiTitleWindow(settings=QSettings(str(Path(directory) / "settings.ini"), QSettings.IniFormat))
render = main_window.BatchAudioRenderDialog([], window)
manager = main_window.SoundFontManagerDialog(render)
window.show()
render.show()
manager.show()
if kind == "download":
    manager.catalog_entries = [{"name": "Test", "filename": "font.sf3", "url": url}]
    manager._populate_tree()
    manager.tree.setCurrentItem(manager.tree.topLevelItem(0))
    manager.download_selected()
    worker = manager.download_worker
else:
    manager.refresh_catalog()
    worker = manager.catalog_worker
assert worker is not None
finished = threading.Event()
worker.finished.connect(finished.set, Qt.DirectConnection)
failures = []
closed_at = []
heartbeats = []
heartbeat = QTimer()
heartbeat.setInterval(5)
heartbeat.timeout.connect(lambda: heartbeats.append(1))
heartbeat.start()

def attempt_close():
    if not started.is_set():
        QTimer.singleShot(10, attempt_close)
        return
    try:
        closed_at.append(time.monotonic())
        if close_path == "sequence":
            manager.close()
            render.close()
            window.close()
        elif close_path == "escape":
            QTest.keyClick(manager, Qt.Key_Escape)
            render.close()
            window.close()
        elif close_path == "render":
            render.reject()
            window.close()
        else:
            window.close()
        # No finished slot has run yet: every owner must still be alive/visible.
        assert time.monotonic() - closed_at[0] < 1.0
        assert manager.is_busy
        assert manager.isVisible() and render.isVisible() and window.isVisible()
    except BaseException as exc:
        failures.append(repr(exc))
        release.set()
        manager.reject()
        render.close()
        window.close()

def watchdog():
    failures.append("Application did not finish cancellation promptly")
    release.set()
    manager.reject()
    render.close()
    window.close()

watchdog_timer = QTimer()
watchdog_timer.setSingleShot(True)
watchdog_timer.timeout.connect(watchdog)
watchdog_timer.start(5000)
QTimer.singleShot(20, attempt_close)
app.exec()
elapsed = time.monotonic() - closed_at[0] if closed_at else 100
release.set()
server.shutdown()
server.server_close()
thread.join(1)
assert not failures, failures
assert elapsed < 3.0, elapsed
assert heartbeats
assert finished.is_set(), "event loop exited before QThread finished"
assert not manager.is_busy
assert output.read_bytes() == b"original SoundFont"
assert not output.with_suffix(".sf3.download").exists()
print("shutdown finished safely", flush=True)
'''


@pytest.mark.parametrize("kind", ["download", "catalog"])
@pytest.mark.parametrize("phase", ["headers", "body", "tls", "https-headers", "https-body"])
@pytest.mark.parametrize("close_path", ["sequence", "escape", "render", "main"])
def test_stalled_soundfont_request_keeps_owners_alive_until_cancelled(
    tmp_path, kind, phase, close_path
):
    environment = dict(
        os.environ, QT_QPA_PLATFORM="offscreen",
        no_proxy="localhost,127.0.0.1", NO_PROXY="localhost,127.0.0.1",
    )
    result = subprocess.run(
        [sys.executable, "-c", _SHUTDOWN_SCRIPT, kind, phase, close_path, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], env=environment,
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "shutdown finished safely" in result.stdout
    assert "QThread: Destroyed" not in result.stderr
