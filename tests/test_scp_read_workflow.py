"""The Read Floppy chooser must save acquired SCP bytes before decoding them."""

from pathlib import Path
import time
from types import SimpleNamespace

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox, QDialog, QFileDialog, QMessageBox

from aps_midi_prep_tool_app import floppy_image as image, main_window
from test_save_as_overwrite import window


CAPTURE = b"SCP acquired flux data"


def _choose_scp(window, monkeypatch, *, recovery=False, image_type="scp"):
    device = image.GreaseweazleDeviceInfo("mock-device")
    monkeypatch.setattr(window, "_discover_floppy_devices", lambda: ([], [device]))
    window.settings.setValue(window.SETTING_READ_FLOPPY_SOURCE_KIND, "floppy_gw")
    window.settings.setValue(window.SETTING_READ_FLOPPY_GW_IMAGE_TYPE, image_type)
    window.settings.setValue(window.SETTING_READ_FLOPPY_START_RECOVERY, recovery)

    def accept(dialog):
        combos = dialog.findChildren(QComboBox)
        assert any(combo.currentData() == "floppy_gw" for combo in combos)
        assert any(combo.currentData() == image_type for combo in combos)
        return QDialog.Accepted

    monkeypatch.setattr(window, "_exec_child_dialog", accept)


def _dispatch_synchronously(window, monkeypatch):
    kinds = []

    def start(worker):
        kinds.append(worker.load_kind)
        worker.run()
        worker.finished.emit()

    monkeypatch.setattr(main_window.DiskSessionLoadWorker, "start", start)
    monkeypatch.setattr(window, "_show_centered_progress_dialog", lambda *_: None)
    return kinds


def _wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


@pytest.mark.parametrize("replace", [False, True])
def test_read_floppy_scp_retains_saved_bytes_after_decoder_failure(
    window, tmp_path, monkeypatch, replace,
):
    _choose_scp(window, monkeypatch)
    kinds = _dispatch_synchronously(window, monkeypatch)
    selected = tmp_path / "archive"
    existing = tmp_path / "archive.scp"
    existing.write_bytes(b"previous capture")
    alternate = tmp_path / "alternate.scp"
    choices = iter([str(selected), str(alternate)])
    reads, conversions, confirmations, failures = [], [], [], []

    def read(_source, destination, **_kwargs):
        reads.append(Path(destination))
        Path(destination).write_bytes(CAPTURE)
        return {}

    def choose(*_args, **kwargs):
        assert reads[0].read_bytes() == CAPTURE
        assert not conversions
        assert kwargs.get("options") == QFileDialog.DontConfirmOverwrite
        return next(choices), ""

    def confirm(_parent, _title, text, _buttons, default):
        assert existing.name in text and default == QMessageBox.No
        assert existing.read_bytes() == b"previous capture"
        confirmations.append(text)
        return QMessageBox.Yes if replace else QMessageBox.No

    def fail_decode(source, _destination, *_args, **_kwargs):
        conversions.append(Path(source))
        assert Path(source).read_bytes() == CAPTURE
        raise image.GreaseweazleConversionError("Cannot decode this capture")

    monkeypatch.setattr(image, "_gw_read_floppy", read)
    monkeypatch.setattr(image, "_gw_convert", fail_decode)
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(main_window.QMessageBox, "question", confirm)
    monkeypatch.setattr(window, "_show_greaseweazle_sector_reports", lambda *_: None)
    monkeypatch.setattr(window, "_on_disk_load_failure_with_details", failures.append)

    window.load_floppy_drive()
    _wait_for(lambda: bool(failures))

    saved = existing if replace else alternate
    assert kinds == ["floppy_gw_capture_only", "floppy_gw_capture"]
    assert len(reads) == len(conversions) == len(confirmations) == 1
    assert saved.read_bytes() == CAPTURE
    assert Path(failures[0]["capture_path"]) == saved
    assert existing.read_bytes() == (CAPTURE if replace else b"previous capture")
    assert not reads[0].exists()
    assert not window._test_errors

    # The normal conversion-report retry consumes the same saved flux; it
    # never reacquires the physical floppy after a decoder/format failure.
    monkeypatch.setattr(window, "_choose_greaseweazle_retry_format", lambda _: image.DISK_FORMAT_BY_KEY["ibm.1440"])
    window._handle_greaseweazle_conversion_failure(failures[0])
    assert conversions == [saved, saved]
    assert len(reads) == 1 and len(failures) == 2
    assert Path(failures[1]["capture_path"]).read_bytes() == CAPTURE


def test_recovery_scp_saves_and_retries_without_reading_the_disk_again(
    window, tmp_path, monkeypatch,
):
    _choose_scp(window, monkeypatch, recovery=True)
    kinds = _dispatch_synchronously(window, monkeypatch)
    failed = tmp_path / "denied.scp"
    saved = tmp_path / "saved.scp"
    choices = iter([str(failed), str(saved)])
    reads, copies, recoveries = [], [], []
    copy = image._save_greaseweazle_capture_copy

    def read(_source, destination, **_kwargs):
        reads.append(Path(destination))
        Path(destination).write_bytes(CAPTURE)
        return {}

    def save(source, destination, **kwargs):
        assert Path(source).read_bytes() == CAPTURE
        copies.append(destination)
        if destination == str(failed):
            raise PermissionError("Destination unavailable")
        return copy(source, destination, **kwargs)

    monkeypatch.setattr(image, "_gw_read_floppy", read)
    monkeypatch.setattr(image, "_save_greaseweazle_capture_copy", save)
    monkeypatch.setattr(image, "_gw_convert", lambda *_a, **_k: pytest.fail("Recovery must own decoding"))
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", lambda *_a, **_k: (next(choices), ""))
    monkeypatch.setattr(window, "_show_greaseweazle_sector_reports", lambda *_: None)
    monkeypatch.setattr(window, "_start_disk_recovery_worker", recoveries.append)

    window.load_floppy_drive()
    _wait_for(lambda: bool(recoveries))

    assert kinds == ["floppy_gw_capture_only"]
    assert len(reads) == 1 and len(copies) == 2
    assert saved.read_bytes() == CAPTURE and not reads[0].exists()
    request = recoveries[0]
    assert request["load_kind"] == "image"
    assert request["source"].path == str(saved)
    assert request["source"].disk_format.key == "ibm.720"
    assert len(window._test_errors) == 1


def test_post_load_scp_save_uses_normalized_overwrite_consent(window, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    capture = scratch / "source.scp"
    capture.write_bytes(CAPTURE)
    selected = tmp_path / "existing"
    saved = tmp_path / "existing.scp"
    saved.write_bytes(b"previous capture")
    window.image_session = SimpleNamespace(
        source_kind="floppy_gw", capture_path=str(capture), capture_ext="scp",
        temp_dir=str(scratch), cleanup=lambda: None,
        gw_source=image.GreaseweazleFloppySource(
            "mock-device", "A", image.DISK_FORMAT_BY_KEY["ibm.720"],
            archival_quality=True, capture_output_ext="scp",
        ),
    )
    questions = []

    def confirm(*args):
        questions.append(args)
        return QMessageBox.Yes

    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(selected), ""))
    monkeypatch.setattr(main_window.QMessageBox, "question", confirm)
    monkeypatch.setattr(window, "_fill_blank_image_catalog_from_source", lambda *_: None)

    window._offer_save_greaseweazle_capture()

    assert saved.read_bytes() == CAPTURE
    assert capture.read_bytes() == CAPTURE
    assert len(questions) == 2 and saved.name in questions[1][2]
    assert not window._test_errors


def test_saved_scp_is_not_offered_again_after_conversion(window, tmp_path, monkeypatch):
    saved = tmp_path / "saved.scp"
    saved.write_bytes(CAPTURE)
    window.image_session = SimpleNamespace(
        source_kind="floppy_gw", capture_path=str(saved), capture_ext="scp",
        cleanup=lambda: None,
        gw_source=image.GreaseweazleFloppySource(
            "mock-device", "A", image.DISK_FORMAT_BY_KEY["ibm.720"],
            archival_quality=True, capture_save_path=str(saved), capture_output_ext="scp",
        ),
    )
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", lambda *_a, **_k: pytest.fail("Capture already saved"))

    window._offer_save_greaseweazle_capture()

    assert saved.read_bytes() == CAPTURE
    assert not window._test_errors


@pytest.mark.parametrize("image_type", ["none", "img", "hfe"])
@pytest.mark.parametrize("recovery", [False, True])
def test_non_scp_read_options_keep_direct_decode_and_recovery(
    window, monkeypatch, image_type, recovery,
):
    _choose_scp(window, monkeypatch, recovery=recovery, image_type=image_type)

    options = window._choose_floppy_read_options()

    assert options["load_kind"] == "floppy_gw"
    assert not options["source"].archival_quality
    assert options["recover"] is recovery
    assert options["offer_greaseweazle_capture"] is (not recovery and image_type != "none")
