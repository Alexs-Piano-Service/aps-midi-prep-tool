"""Image Floppy and recovery/conversion saves approve their resolved filename."""

import os
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import disk_session_worker as workers, floppy_image as image, main_window
from test_save_as_overwrite import window


@pytest.fixture
def capture_source(tmp_path, monkeypatch):
    disk_format = image.DISK_FORMAT_BY_KEY["ibm.720"]
    source = tmp_path / "source.img"
    image.create_blank_floppy_image(source, disk_format)
    captured = source.read_bytes()
    destination = [None]

    def write(stage):
        Path(stage).write_bytes(captured)
        if destination[0] is not None:
            destination[0].write_bytes(b"previous good capture")

    def read(_source, stage, _size, **_kwargs):
        write(stage)

    def logical(_source, stage, _size, **_kwargs):
        write(stage)
        return image.YamahaRepairResult("Reconstructed boot", True, boot_sector_repaired=True)

    def flux(_source, stage, **_kwargs):
        write(stage)
        return {}

    def convert(_source, stage, _format, **_kwargs):
        write(stage)
        return ""

    monkeypatch.setattr(image, "_read_block_device", read)
    monkeypatch.setattr(image, "_read_floppy_device_fast_image", logical)
    monkeypatch.setattr(image, "_gw_read_floppy", flux)
    monkeypatch.setattr(image, "_gw_convert", convert)
    monkeypatch.setattr(image, "_parse_gw_sector_map", lambda *_args: {})
    drive = image.FloppyDriveInfo("A:" if os.name == "nt" else str(source), disk_format.size_bytes)
    sources = {
        "floppy_usb": drive,
        "floppy_usb_recovery": drive,
        "floppy_gw": image.GreaseweazleFloppySource("fake-device", "A", disk_format, archival_quality=True),
        "image_convert": str(source),
    }
    return sources, disk_format, captured, destination


@pytest.mark.parametrize("source_kind", ("floppy_usb", "floppy_gw", "floppy_usb_recovery", "image_convert"))
@pytest.mark.parametrize("decision", ("decline", "accept", "new", "appears_during_write"))
def test_capture_entrypoints_confirm_destination_before_reading(
        window, tmp_path, monkeypatch, capture_source, source_kind, decision):
    sources, disk_format, captured, racing_destination = capture_source
    output_ext = "scp" if source_kind == "floppy_gw" else "img"
    selected = tmp_path / "capture"
    output = selected.with_suffix("." + output_ext)
    if decision == "appears_during_write":
        racing_destination[0] = output
    elif decision != "new":
        output.write_bytes(b"previous good capture")
    confirmations, starts, successes, failures = [], [], [], []

    def confirm(_parent, _title, prompt, _buttons, default):
        assert not starts
        assert default == main_window.QMessageBox.No
        assert str(output.parent) in prompt and output.name in prompt
        confirmations.append(prompt)
        return main_window.QMessageBox.Yes if decision == "accept" else main_window.QMessageBox.No

    def run(worker):
        starts.append(worker.replace_existing)
        worker.yamaha_consent_required = False
        worker.run()

    def pick_filename(*_args, **kwargs):
        assert kwargs["options"] & main_window.QFileDialog.DontConfirmOverwrite
        return str(selected), ""

    monkeypatch.setattr(main_window.QMessageBox, "question", confirm)
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", pick_filename)
    monkeypatch.setattr(workers.DiskImageCaptureWorker, "start", run)
    monkeypatch.setattr(window, "_set_disk_load_busy", lambda _busy: None)
    monkeypatch.setattr(window, "_show_centered_progress_dialog", lambda _dialog: None)
    monkeypatch.setattr(window, "_on_floppy_image_capture_success", successes.append)
    monkeypatch.setattr(window, "_on_floppy_image_capture_failure", failures.append)
    if source_kind in {"floppy_usb", "floppy_gw"}:
        monkeypatch.setattr(window, "_choose_floppy_image_capture_options", lambda: {
            "source_kind": source_kind, "source": sources[source_kind],
            "disk_format": disk_format, "output_ext": output_ext,
        })
        window.image_floppy_disk()
    else:
        # These dialogs also resolve their suffix before reaching the same
        # worker boundary; recovery must ask again for its new destination.
        window._start_floppy_image_capture_worker(
            source_kind, sources[source_kind], str(output), disk_format=disk_format,
        )

    assert len(confirmations) == (1 if decision in {"decline", "accept"} else 0)
    assert starts == ([] if decision == "decline" else [decision == "accept"])
    assert len(successes) == (1 if decision in {"accept", "new"} else 0)
    assert bool(failures) == (decision == "appears_during_write")
    assert output.read_bytes() == (captured if decision in {"accept", "new"} else b"previous good capture")
    assert not selected.exists()
    assert not list(tmp_path.glob(".aps_capture_*"))
    assert bool(list(tmp_path.glob("*.recovery*.json"))) == (
        source_kind == "floppy_usb_recovery" and decision in {"accept", "new"}
    )
    if window.diskImageCaptureProgressDialog is not None:
        window.diskImageCaptureProgressDialog.close()
        window.diskImageCaptureProgressDialog = None
    window.diskImageCaptureWorker = None


@pytest.mark.parametrize("source_kind", ("floppy_usb", "floppy_gw", "floppy_usb_recovery", "image_convert"))
def test_capture_worker_defaults_to_exclusive_publication(
        qt_application, tmp_path, capture_source, source_kind):
    sources, disk_format, _captured, _racing_destination = capture_source
    output = tmp_path / ("capture.scp" if source_kind == "floppy_gw" else "capture.img")
    output.write_bytes(b"previous good capture")
    worker = workers.DiskImageCaptureWorker(source_kind, sources[source_kind], str(output), disk_format=disk_format)
    worker.yamaha_consent_required = False
    successes, failures = [], []
    worker.captureFinished.connect(successes.append)
    worker.captureFailed.connect(failures.append)
    worker.run()

    assert not worker.replace_existing
    assert not successes and failures
    assert output.read_bytes() == b"previous good capture"
    assert not list(tmp_path.glob(".aps_capture_*"))
    assert not list(tmp_path.glob("*.recovery*.json"))
