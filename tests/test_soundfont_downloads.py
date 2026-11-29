import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import ssl
import threading
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

from aps_midi_prep_tool_app import main_window, soundfont_network


@pytest.mark.parametrize("empty_system_roots", [False, True])
def test_https_supplements_system_roots_and_keeps_verification(monkeypatch, empty_system_roots):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if empty_system_roots else ssl.create_default_context()
    original_count = len(context.get_ca_certs())
    monkeypatch.setattr(soundfont_network.ssl, "create_default_context", lambda: context)
    urlopen = Mock()
    monkeypatch.setattr(soundfont_network.urllib.request, "urlopen", urlopen)
    request = urllib.request.Request("https://ftp.osuosl.org/MuseScore_General.sf3")
    soundfont_network.open_soundfont_url(request, timeout=30)
    urlopen.assert_called_once_with(request, timeout=30, context=context)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert len(context.get_ca_certs()) >= original_count
    assert context.get_ca_certs()


def test_certificate_failures_are_never_retried_without_verification(monkeypatch):
    error = urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))
    urlopen = Mock(side_effect=error)
    monkeypatch.setattr(soundfont_network.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.URLError):
        soundfont_network.open_soundfont_url("https://invalid.example/font.sf3", timeout=30)
    assert urlopen.call_count == 1
    assert urlopen.call_args.kwargs["context"].verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize("trust", ["custom-root", "untrusted", "wrong-host"])
def test_cancellable_https_preserves_certificate_and_hostname_verification(monkeypatch, trust):
    # This public test-only key/certificate serves localhost exclusively.
    fixture_dir = Path(__file__).parent / "fixtures" / "soundfont_tls"
    certificate = fixture_dir / "localhost-cert.pem"
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, fixture_dir / "localhost-key.pem")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"RIFF")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    if trust != "untrusted":
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    else:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    host = "127.0.0.1" if trust == "wrong-host" else "localhost"
    try:
        def request():
            return soundfont_network.open_soundfont_url(
                f"https://{host}:{server.server_port}/font.sf3", timeout=2,
                cancellation=soundfont_network.SoundFontRequestCancellation(),
            )

        if trust == "custom-root":
            with request() as response:
                assert response.read() == b"RIFF"
        else:
            with pytest.raises(urllib.error.URLError) as error:
                request()
            assert isinstance(error.value.reason, ssl.SSLCertVerificationError)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(1)


class DownloadResponse(io.BytesIO):
    def __init__(self, payload, total=None):
        super().__init__(payload)
        self.headers = {"Content-Length": str(len(payload) if total is None else total)}


@pytest.mark.parametrize("failure", [None, "truncated", "hash", "certificate"])
def test_soundfont_download_publishes_only_complete_verified_payload(tmp_path, monkeypatch, failure):
    payload = b"RIFFtest-soundfont-data"
    output = tmp_path / "MuseScore_General.sf3"
    output.write_bytes(b"existing font")
    monkeypatch.setattr(main_window, "_downloaded_soundfont_path", lambda filename: str(output))
    opener = Mock(return_value=DownloadResponse(payload, len(payload) + 10 if failure == "truncated" else None))
    if failure == "certificate":
        opener.side_effect = urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))
    monkeypatch.setattr(main_window, "open_soundfont_url", opener)
    entry = {
        "url": "https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/MuseScore_General.sf3",
        "filename": output.name,
        "sha256": "bad" if failure == "hash" else hashlib.sha256(payload).hexdigest(),
    }
    worker = main_window.SoundFontDownloadWorker(entry)
    ready, errors = [], []
    worker.downloadFinished.connect(ready.append)
    worker.downloadFailed.connect(errors.append)
    worker.run()
    if failure:
        assert errors and not ready
        assert output.read_bytes() == b"existing font"
    else:
        assert not errors and ready == [str(output)]
        assert output.read_bytes() == payload
    assert not output.with_suffix(".sf3.download").exists()
