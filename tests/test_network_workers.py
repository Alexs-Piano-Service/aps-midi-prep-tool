"""Interruptible networking preserves update parsing and submission semantics."""

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from aps_midi_prep_tool_app import main_window


@pytest.mark.parametrize("updater_handoff", [False, True])
def test_scheduled_startup_check_cannot_start_after_close(tmp_path, monkeypatch, updater_handoff):
    from PySide6.QtCore import QSettings

    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat)
    window = main_window.MidiTitleWindow(settings=settings)
    scheduled = []
    monkeypatch.setattr(main_window.QTimer, "singleShot", lambda delay, callback: scheduled.append(callback))
    monkeypatch.setattr(main_window.UpdateCheckWorker, "start", lambda self: pytest.fail("Request started after closure"))
    window.show()
    window.schedule_startup_update_check()
    assert len(scheduled) == 1
    window._self_update_close_pending = updater_handoff
    assert window.close()
    assert not window.isVisible()
    scheduled[0]()
    assert window.updateCheckWorker is None


@pytest.mark.parametrize("accept_close", [False, True])
def test_unsaved_changes_prompt_blocks_network_until_close_decision(tmp_path, monkeypatch, accept_close):
    from PySide6.QtCore import QSettings

    window = main_window.MidiTitleWindow(settings=QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat))
    monkeypatch.setattr(window, "is_image_mode", lambda: True)

    def confirm_close():
        # A startup timer delivered while this modal prompt is open must wait.
        window.check_for_updates(manual=False)
        assert window.updateCheckWorker is None
        return accept_close

    monkeypatch.setattr(window, "_confirm_discard_image_changes", confirm_close)
    started = []
    monkeypatch.setattr(main_window.UpdateCheckWorker, "start", lambda self: started.append(self))
    window.show()
    assert window.close() is accept_close
    if accept_close:
        assert not window.isVisible()
        window.check_for_updates(manual=False)
        assert window.updateCheckWorker is None
        return
    assert window.isVisible()
    assert not window._network_close_pending
    window.check_for_updates(manual=False)
    assert started == [window.updateCheckWorker]
    window._on_update_check_finished()


@pytest.mark.parametrize("kind,status,content_type,body,error", [
    ("update", 200, "application/json", b'{"latest_version":"99.1"}', ""),
    ("update", 200, "application/json", b'{}', "latest_version"),
    ("update", 200, "application/json", b'[]', "JSON object"),
    ("update", 500, "text/plain", b"service unavailable", "Internal Server Error"),
    ("report", 202, "application/json", b'{"report_id":"synthetic-result"}', ""),
    ("report", 200, "text/plain", b"accepted", ""),
    ("report", 500, "text/plain", b"service unavailable", "HTTP 500: service unavailable"),
])
def test_network_worker_results(monkeypatch, kind, status, content_type, body, error):
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            request_body = self.rfile.read(int(self.headers["Content-Length"]))
            timestamp = self.headers["X-APS-Timestamp"]
            signature = "sha256=" + hmac.new(
                b"synthetic-secret", timestamp.encode() + b"." + request_body, hashlib.sha256,
            ).hexdigest()
            received.append((request_body, self.headers["X-APS-Signature"] == signature))
            self.do_GET()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    url = f"http://localhost:{server.server_port}/synthetic-test"
    results, errors = [], []
    if kind == "update":
        worker = main_window.UpdateCheckWorker(url)
        worker.updateChecked.connect(results.append)
        worker.updateCheckFailed.connect(errors.append)
    else:
        worker = main_window.BugReportSubmitWorker(url, {"kind": "synthetic-test"}, "synthetic-secret")
        worker.reportSubmitted.connect(results.append)
        worker.reportFailed.connect(errors.append)
    try:
        worker.run()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(1)

    if error:
        assert not results
        assert len(errors) == 1 and error in errors[0]
    else:
        assert not errors
        assert len(results) == 1
        if kind == "update":
            assert results[0] == {"latest_version": "99.1"}
        else:
            assert results[0]["status"] == status
            assert results[0]["response_text"] == body.decode()
    if kind == "report":
        assert received == [(b'{"kind":"synthetic-test"}', True)]
