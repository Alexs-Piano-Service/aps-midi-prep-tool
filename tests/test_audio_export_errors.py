"""Preserve useful encoder diagnostics, including silent Windows loader errors."""

import subprocess
import sys

import pytest

from aps_midi_prep_tool_app import main_window


@pytest.mark.parametrize(
    ("platform", "returncode", "expected_code"),
    [
        ("win32", 0xC0000135, "0xC0000135"),
        ("win32", -1073741515, "0xC0000135"),
        ("linux", 3, None),
    ],
    ids=["unsigned-windows-missing-dll", "signed-windows-missing-dll", "posix-exit"],
)
def test_silent_lame_failure_reports_exit_status(
    monkeypatch, tmp_path, platform, returncode, expected_code,
):
    class Encoder:
        def __init__(self, *_args, **_kwargs):
            self.returncode = returncode

        def poll(self):
            return self.returncode

        def communicate(self, timeout=None):
            return "", ""

    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "lame")
    monkeypatch.setattr(main_window, "windows_subprocess_kwargs", lambda: {})
    monkeypatch.setattr(main_window.subprocess, "Popen", Encoder)
    monkeypatch.setattr(main_window.sys, "platform", platform)

    with pytest.raises(RuntimeError, match="LAME could not create MP3 audio") as error:
        main_window._convert_wav_for_audio_export(
            str(tmp_path / "input.wav"), str(tmp_path / "output.mp3"), "mp3",
        )

    assert f"exit code {returncode}" in str(error.value)
    if expected_code is not None:
        assert expected_code in str(error.value)
    else:
        assert "0x" not in str(error.value)


@pytest.mark.parametrize(
    ("stdout", "stderr", "detail"),
    [
        ("encoder banner", "encoder warning\nCannot open output file", "Cannot open output file"),
        ("encoder banner\nCannot open input file", "", "Cannot open input file"),
    ],
    ids=["stderr", "stdout-fallback"],
)
def test_lame_failure_keeps_encoder_error_detail(monkeypatch, tmp_path, stdout, stderr, detail):
    class Encoder:
        returncode = 1

        def __init__(self, *_args, **_kwargs):
            pass

        def poll(self):
            return self.returncode

        def communicate(self, timeout=None):
            return stdout, stderr

    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "lame")
    monkeypatch.setattr(main_window.subprocess, "Popen", Encoder)

    with pytest.raises(RuntimeError, match="LAME could not create MP3 audio") as error:
        main_window._convert_wav_for_audio_export(
            str(tmp_path / "input.wav"), str(tmp_path / "output.mp3"), "mp3",
        )

    assert "exit code 1" in str(error.value)
    assert str(error.value).endswith(detail)
    assert "encoder banner" not in str(error.value)


def test_lame_failure_with_non_utf8_output_keeps_exit_status(monkeypatch, tmp_path):
    popen = subprocess.Popen
    executable = sys.executable

    def encoder(_args, **kwargs):
        return popen(
            [executable, "-c", "import os; os.write(2, b'bad byte \\xff\\n'); raise SystemExit(7)"],
            **kwargs,
        )

    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "lame")
    monkeypatch.setattr(main_window.subprocess, "Popen", encoder)

    with pytest.raises(RuntimeError, match="LAME could not create MP3 audio") as error:
        main_window._convert_wav_for_audio_export(
            str(tmp_path / "input.wav"), str(tmp_path / "output.mp3"), "mp3",
        )

    assert "exit code 7" in str(error.value)
    assert "bad byte" in str(error.value)
