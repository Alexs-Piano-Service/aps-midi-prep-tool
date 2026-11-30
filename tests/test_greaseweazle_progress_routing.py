"""Physical Greaseweazle reads feed their circular display through Qt signals."""

import pytest
from PySide6.QtWidgets import QApplication, QProgressBar, QProgressDialog, QPushButton

from aps_midi_prep_tool_app import floppy_image, main_window
from aps_midi_prep_tool_app.disk_read_progress import DiskReadStages
from aps_midi_prep_tool_app.greaseweazle_read_progress import GreaseweazleReadStages
from test_save_as_overwrite import window
from test_ui_font_scaling import make_window


@pytest.mark.parametrize("operation", ["load", "raw", "recover", "capture"])
def test_greaseweazle_read_routes_track_events_and_cancellation(window, tmp_path, monkeypatch, operation):
    disk_format = floppy_image.DISK_FORMAT_BY_KEY["ibm.720"]
    source = floppy_image.GreaseweazleFloppySource("COM42", "A", disk_format)
    for cls in (main_window.DiskSessionLoadWorker, main_window.DiskSessionRecoveryWorker,
                main_window.DiskImageCaptureWorker):
        monkeypatch.setattr(cls, "start", lambda self: None)
    monkeypatch.setattr(window, "_set_disk_load_busy", lambda busy: None)
    if operation in {"load", "raw"}:
        window._start_disk_load_worker(
            load_kind="floppy_gw" if operation == "load" else "floppy_gw_capture_only",
            source=source if operation == "load" else {"gw_source": source},
            progress_title="Reading floppy", progress_total=4,
            initial_message="Reading floppy...", final_message="Opening files...", failure_title="Read failed",
        )
        worker, dialog = window.diskLoadWorker, window.diskLoadProgressDialog
    elif operation == "recover":
        window._start_disk_recovery_worker({"load_kind": "floppy_gw", "source": source})
        worker, dialog = window.diskRecoveryWorker, window.diskRecoveryProgressDialog
    else:
        window._start_floppy_image_capture_worker("floppy_gw", source, str(tmp_path / "disk.hfe"))
        worker, dialog = window.diskImageCaptureWorker, window.diskImageCaptureProgressDialog

    stages = dialog._aps_disk_read_stages
    assert isinstance(stages, GreaseweazleReadStages)
    stages.animation.stop()
    QApplication.processEvents()
    original = dialog.size()
    label = dialog._aps_stable_progress_label
    bar = dialog.findChild(QProgressBar)
    assert label.geometry().bottom() < bar.geometry().top()

    state = {"disk_format": disk_format, "raw_capture": operation == "raw"}
    worker.readPhaseChanged.emit("read")
    floppy_image._handle_gw_read_progress_line(worker._emit_progress, state, "Reading c=0-79:h=0-1")
    before = stages.grab().toImage()
    track_status = "Raw Flux (100000 flux in 1000ms)" if operation == "raw" else "IBM MFM (9/9 sectors)"
    floppy_image._handle_gw_read_progress_line(worker._emit_progress, state, f"T0.0: {track_status}")
    after = stages.grab().toImage()
    assert after != before
    assert dialog.size() == original
    assert "1 of 160 tracks read" in stages.accessibleDescription()

    # Post-acquisition counters can reset while opening/organizing the files.
    worker.progressChanged.emit(0, 0, "Opening files...")
    worker.readPhaseChanged.emit("organize")
    assert "1 of 160 tracks read" in stages.accessibleDescription()
    assert dialog.size() == original
    dialog.findChild(QPushButton).click()
    QApplication.processEvents()
    assert worker._cancel_requested() and stages.stopped
    stopped = stages.grab().toImage()
    worker.greaseweazleProgressChanged.emit({
        **floppy_image.greaseweazle_read_geometry(disk_format), "reset": True,
        "completed_tracks": 0, "total_tracks": 160,
    })
    assert stages.grab().toImage() == stopped


@pytest.mark.parametrize("load_kind", ["floppy_usb", "floppy_gw_capture"])
def test_usb_and_saved_capture_do_not_show_a_live_greaseweazle_map(window, monkeypatch, load_kind):
    monkeypatch.setattr(main_window.DiskSessionLoadWorker, "start", lambda self: None)
    monkeypatch.setattr(window, "_set_disk_load_busy", lambda busy: None)
    source = floppy_image.GreaseweazleFloppySource("COM42", "A", floppy_image.DISK_FORMAT_BY_KEY["ibm.720"])
    window._start_disk_load_worker(
        load_kind=load_kind,
        source="A:" if load_kind == "floppy_usb" else {
            "gw_source": source, "capture_path": "saved.scp", "disk_format": source.disk_format,
        },
        progress_title="Opening capture", progress_total=4,
        initial_message="Opening capture...", final_message="Opening files...", failure_title="Load failed",
    )
    assert type(window.diskLoadProgressDialog._aps_disk_read_stages) is DiskReadStages


@pytest.mark.parametrize("language", ["en", "de", "ja"])
@pytest.mark.parametrize("point_size", [9, 16])
@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_greaseweazle_dialog_layout_fits_translated_text(make_window, monkeypatch, language, point_size, appearance):
    parent = make_window(point_size, language=language)
    parent._apply_appearance_mode(appearance, persist=False)
    source = floppy_image.GreaseweazleFloppySource("COM42", "A", floppy_image.DISK_FORMAT_BY_KEY["ibm.1440"])
    dialog = QProgressDialog("Reading floppy...", "Cancel", 0, 160, parent)
    parent._prepare_disk_read_progress_dialog(dialog, greaseweazle_source=source)
    parent._show_centered_progress_dialog(dialog)
    stages = dialog._aps_disk_read_stages
    monkeypatch.setattr(stages, "NOTICE_DELAY_MS", 0)
    stages.confirm_yamaha_pianosoft("Piano Favorites / ピアノ曲集")
    QApplication.processEvents()
    original = dialog.size()
    assert stages.protection_notice.isVisible()
    for caption in stages.captions + stages.side_labels + stages.legend_labels + [stages.protection_notice]:
        assert stages.rect().contains(caption.geometry())
        assert caption.heightForWidth(caption.width()) <= caption.height()
    label = dialog._aps_stable_progress_label
    bar = dialog.findChild(QProgressBar)
    button = dialog.findChild(QPushButton)
    assert stages.geometry().bottom() < label.contentsRect().top()
    assert label.geometry().bottom() < bar.geometry().top() < button.geometry().top()
    assert dialog.height() <= dialog.screen().availableGeometry().height()
    stages.update_capture({"completed_tracks": 1, "track": {"cylinder": 0, "head": 0, "found": 18, "total": 18}})
    stages.set_phase("organize")
    QApplication.processEvents()
    assert dialog.size() == original
    dialog.close()
