"""Qt diagnostics keep their severity when combined with console output."""

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("capture_mode", ["native", "stream"])
def test_qt_messages_keep_severity_without_duplicate_stderr_entries(tmp_path, capture_mode):
    if capture_mode == "native" and os.name == "nt":
        pytest.skip("Windows captures Python console streams instead of native file descriptors")
    report_path = tmp_path / "console-log.json"
    script = textwrap.dedent("""
        import json
        from pathlib import Path
        import sys
        import threading
        import time

        from PySide6.QtCore import (
            QLoggingCategory, qCDebug, qCInfo, qCWarning, qCCritical,
        )
        from aps_midi_prep_tool_app import console_log

        if sys.argv[2] == "stream":
            console_log._install_fd_capture = lambda *_args: False
        bus = console_log.install_console_capture()
        assert console_log.install_console_capture() is bus
        QLoggingCategory.setFilterRules("qt.multimedia.ffmpeg.debug=true")
        category = QLoggingCategory("qt.multimedia.ffmpeg")
        qCInfo(category, "Using Qt multimedia with FFmpeg version 7.1.5")
        qCDebug(category, "Available HW decoding frameworks:")
        qCDebug(category, "    cuda")

        def worker():
            qCWarning(category, "decoder warning")
            qCCritical(category, "decoder failure")
            sys.stderr.write("Python stderr failure\\n")
            sys.stderr.flush()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        deadline = time.monotonic() + 5
        while "Python stderr failure\\n" not in bus.plain_text():
            assert time.monotonic() < deadline, bus.plain_text()
            time.sleep(0.01)

        Path(sys.argv[1]).write_text(json.dumps({
            "chunks": bus.chunks(), "text": bus.plain_text(),
        }), encoding="utf-8")
    """)
    repository = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([str(repository), *sys.path]))
    environment["QT_MESSAGE_PATTERN"] = "%{type}: %{category}: %{message}"
    result = subprocess.run(
        [sys.executable, "-c", script, str(report_path), capture_mode],
        cwd=repository, env=environment, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    expected = [
        ("info", "INFO", "info: qt.multimedia.ffmpeg: Using Qt multimedia with FFmpeg version 7.1.5"),
        ("debug", "DEBUG", "debug: qt.multimedia.ffmpeg: Available HW decoding frameworks:"),
        ("debug", "DEBUG", "debug: qt.multimedia.ffmpeg:     cuda"),
        ("warning", "WARN", "warning: qt.multimedia.ffmpeg: decoder warning"),
        ("error", "ERROR", "critical: qt.multimedia.ffmpeg: decoder failure"),
        ("stderr", "ERR", "Python stderr failure"),
    ]
    for stream, label, message in expected:
        assert sum(message in text for _timestamp, source, text in report["chunks"] if source == stream) == 1
        assert report["text"].count(message) == 1
        assert f"{label:<5} | {message}" in report["text"]
        assert result.stderr.count(message) == 1
