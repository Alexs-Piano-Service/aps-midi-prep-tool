"""Song List image selection, session isolation, and worker shutdown behavior."""

from pathlib import Path
import threading
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit

from aps_midi_prep_tool_app import floppy_image, song_list_dialog as dialog_module
from aps_midi_prep_tool_app.image_song_list import ImageSong, ImageSongFolder, ImageSongListResult
from test_inspection_staging import _edit_title, _load_folder, _open_image, _song, window  # noqa: F401


def _wait(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(10)
    QApplication.processEvents()
    assert condition(), "Song List worker did not finish in time"


@pytest.fixture(autouse=True)
def finish_song_list_workers(window):
    # Keep the Qt parent alive until every worker exits, including failed tests.
    yield
    for worker in window.findChildren(dialog_module.ImageSongListWorker):
        worker.cancel()
        assert worker.wait(10000), "Song List worker did not stop during cleanup"
    QApplication.processEvents()
    for dialog in window.findChildren(dialog_module.SongListDialog):
        dialog.close()
    # Offscreen Qt keeps MIME clipboard ownership until interpreter shutdown;
    # release it while QApplication is alive, as with the widgets above.
    QApplication.clipboard().clear()


def _open_dialog(window):
    window.show_song_list_tool()
    dialog = window.songListDialog
    assert isinstance(dialog, dialog_module.SongListDialog)
    assert dialog.isVisible()
    return dialog


def _image(tmp_path, filename, title):
    source = tmp_path / (Path(filename).stem + ".MID")
    source.write_bytes(_song(title))
    target = tmp_path / filename
    floppy_image.create_blank_floppy_image(target, floppy_image.DISK_FORMAT_BY_KEY["ibm.720"])
    floppy_image._copy_host_file_into_image(target, source, "SONG.MID")
    return target


def test_song_list_opens_without_loaded_songs_and_reuses_visible_dialog(window):
    assert not window._current_song_rows_for_listing()
    window._update_menu_actions()
    assert window.utilitiesSongListAction.isEnabled()
    dialog = _open_dialog(window)
    assert dialog.select_images_button.isEnabled()
    assert not dialog.copy_button.isEnabled()
    assert not dialog.save_button.isEnabled()
    assert not dialog.is_busy
    window.show_song_list_tool()
    assert window.songListDialog is dialog


def test_multi_image_picker_lists_images_without_replacing_current_staged_songs(window, tmp_path, monkeypatch):
    source, other = _load_folder(window, tmp_path)
    _edit_title(window, source, monkeypatch, title="Current edited song")
    signature = window._staged_signature()
    original_paths = [window.table.item(row, 1).text() for row in window._current_song_rows_for_listing()]
    image1 = _image(tmp_path, "First.IMG", "First selected song")
    image2 = _image(tmp_path, "Second.img", "Second selected song")
    originals = {path: path.read_bytes() for path in (source, other, image1, image2)}
    dialog = _open_dialog(window)
    calls = []

    def choose_images(*args, **kwargs):
        calls.append((args, kwargs))
        return [str(image1), str(image2)], ""

    monkeypatch.setattr(dialog_module.QFileDialog, "getOpenFileNames", choose_images)
    dialog.select_images_button.click()
    _wait(lambda: not dialog.is_busy)
    assert len(calls) == 1
    assert "*.img" in calls[0][0][3]
    assert "*.IMG" in calls[0][0][3]
    assert "*.a2r" in calls[0][0][3]
    assert "*.IPF" in calls[0][0][3]
    assert "*.evt" not in calls[0][0][3]
    assert len(dialog.results) == 2
    report = dialog.text_box.toPlainText()
    assert "First.IMG" in report and "Second.img" in report
    assert "First selected song" in report and "Second selected song" in report
    assert "Current edited song" not in report
    assert window._staged_signature() == signature
    assert window.image_session is None
    assert [window.table.item(row, 1).text() for row in window._current_song_rows_for_listing()] == original_paths
    assert {path: path.read_bytes() for path in originals} == originals


def test_current_list_refreshes_staged_titles_after_scanning_and_copies_saves_report(window, tmp_path, monkeypatch):
    source, _ = _load_folder(window, tmp_path)
    dialog = _open_dialog(window)
    image = _image(tmp_path, "Selected.img", "Selected song")
    dialog.start_image_scan([str(image)])
    _wait(lambda: not dialog.is_busy)
    _edit_title(window, source, monkeypatch, title="Latest staged title")
    dialog.current_list_button.click()
    report = dialog.text_box.toPlainText()
    assert report == window._build_song_list_text()
    assert "Latest staged title" in report
    assert "Selected song" not in report
    assert dialog.copy_button.isEnabled() and dialog.save_button.isEnabled()
    dialog.copy_button.click()
    assert QApplication.clipboard().text() == report
    output = tmp_path / "song-list.txt"
    monkeypatch.setattr(dialog_module.QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(output), ""))
    dialog.save_button.click()
    assert output.read_text(encoding="utf-8").rstrip("\n") == report.rstrip("\n")
    assert window.pendingEdits[str(source)] == "Latest staged title"


def test_scanning_other_images_preserves_loaded_image_session_and_pending_edits(window, tmp_path, monkeypatch):
    source = tmp_path / "LOADED.MID"
    source.write_bytes(_song("Loaded image song"))
    current_path, session = _open_image(window, tmp_path, [(source, source.name)])
    row = window._current_song_rows_for_listing()[0]
    monkeypatch.setattr(window, "_prompt_for_title", lambda *_a, **_k: ("Pending image title", True))
    window.edit_image_title(row)
    assert window.pendingImageTitleEdits
    signature = window._staged_signature()
    original = current_path.read_bytes()
    selected = _image(tmp_path, "Selected.img", "Separate image title")
    dialog = _open_dialog(window)
    dialog.start_image_scan([str(selected)])
    _wait(lambda: not dialog.is_busy)
    assert "Separate image title" in dialog.text_box.toPlainText()
    assert window.image_session is session
    assert window._staged_signature() == signature
    assert current_path.read_bytes() == original


def test_bad_image_reports_failure_and_keeps_other_images_results(window, tmp_path):
    image = _image(tmp_path, "Good.img", "Readable song")
    invalid = tmp_path / "Invalid.img"
    invalid.write_bytes(b"This is not a disk image")
    dialog = _open_dialog(window)
    dialog.start_image_scan([str(invalid), str(image)])
    _wait(lambda: not dialog.is_busy)
    assert len(dialog.results) == 2
    report = dialog.text_box.toPlainText()
    assert "Invalid.img" in report
    assert "Readable song" in report
    assert dialog.copy_button.isEnabled() and dialog.save_button.isEnabled()


@pytest.mark.parametrize("close_method", ["close", "reject", "accept", "escape"])
def test_dialog_close_waits_for_worker_after_completion_signal(window, tmp_path, monkeypatch, close_method):
    delivered, release = threading.Event(), threading.Event()

    def run(worker):
        worker.completed.emit(False)
        delivered.set()
        release.wait(5)

    monkeypatch.setattr(dialog_module.ImageSongListWorker, "run", run)
    dialog = _open_dialog(window)
    finished = []
    dialog.finished.connect(finished.append)
    dialog.start_image_scan([str(tmp_path / "mock.img")])
    try:
        _wait(delivered.is_set)
        worker = dialog.worker
        assert worker is not None and worker.isRunning()
        if close_method == "escape":
            QTest.keyClick(dialog, Qt.Key_Escape)
        else:
            getattr(dialog, close_method)()
        assert dialog.is_busy and dialog.isVisible()
        assert worker.isInterruptionRequested()
        assert not finished
        assert not dialog.select_images_button.isEnabled()
    finally:
        release.set()
        _wait(lambda: not dialog.is_busy)
    assert not dialog.isVisible()
    assert finished == [QDialog.Accepted if close_method == "accept" else QDialog.Rejected]


def test_cancel_retains_completed_images_and_leaves_dialog_open(window, tmp_path, monkeypatch):
    delivered = threading.Event()
    result = ImageSongListResult(str(tmp_path / "Complete.img"), folders=(
        ImageSongFolder("", songs=(ImageSong("SONG.MID", "Completed song", "MIDI Type 0", 1),)),
    ))

    def run(worker):
        worker.progressChanged.emit(1, 2, "Second.img")
        worker.itemFinished.emit(result)
        delivered.set()
        deadline = time.monotonic() + 5
        while not worker.isInterruptionRequested() and time.monotonic() < deadline:
            time.sleep(0.005)
        worker.completed.emit(True)

    monkeypatch.setattr(dialog_module.ImageSongListWorker, "run", run)
    dialog = _open_dialog(window)
    dialog.start_image_scan([result.source_path, str(tmp_path / "Second.img")])
    _wait(lambda: delivered.is_set() and bool(dialog.results))
    assert dialog.progress_bar.value() == 1 and dialog.progress_bar.maximum() == 2
    assert "Second.img" in dialog.status_label.text()
    assert not dialog.current_list_button.isEnabled()
    dialog.cancel_button.click()
    _wait(lambda: not dialog.is_busy)
    assert dialog.isVisible()
    assert dialog.results == [result]
    assert "Completed song" in dialog.text_box.toPlainText()
    assert "cancelled" in dialog.status_label.text().lower()
    assert dialog.copy_button.isEnabled() and dialog.save_button.isEnabled()
    assert dialog.select_images_button.isEnabled()


def test_parent_close_keeps_running_dialog_worker_alive(window, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def run(worker):
        entered.set()
        release.wait(5)
        worker.completed.emit(True)

    monkeypatch.setattr(dialog_module.ImageSongListWorker, "run", run)
    window.show()
    dialog = _open_dialog(window)
    dialog.start_image_scan([str(tmp_path / "mock.img")])
    try:
        _wait(entered.is_set)
        worker = dialog.worker
        window.close()
        assert window.isVisible() and dialog.isVisible()
        assert worker.isRunning() and worker.isInterruptionRequested()
    finally:
        release.set()
        _wait(lambda: not dialog.is_busy)
    assert not dialog.isVisible()


def test_picker_cancellation_preserves_existing_report(window, monkeypatch):
    dialog = _open_dialog(window)
    dialog.text_box.setPlainText("Existing report")
    monkeypatch.setattr(dialog_module.QFileDialog, "getOpenFileNames", lambda *_a, **_k: ([], ""))
    dialog.select_images_button.click()
    assert dialog.text_box.toPlainText() == "Existing report"
    assert not dialog.is_busy


def test_save_failure_preserves_existing_file_and_report(window, tmp_path, monkeypatch):
    _load_folder(window, tmp_path)
    dialog = _open_dialog(window)
    report = dialog.text_box.toPlainText()
    output = tmp_path / "report.txt"
    output.write_text("Existing list", encoding="utf-8")
    monkeypatch.setattr(dialog_module.QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(output), ""))

    def fail_write(*_args, **_kwargs):
        raise OSError("Disk full")

    warnings = []
    monkeypatch.setattr(dialog_module, "atomic_write_bytes", fail_write)
    monkeypatch.setattr(dialog_module.QMessageBox, "warning", lambda *_args: warnings.append(_args))
    dialog.save_button.click()
    assert warnings and "Disk full" in warnings[0][-1]
    assert output.read_text(encoding="utf-8") == "Existing list"
    assert dialog.text_box.toPlainText() == report


def _scan_result(dialog, result, monkeypatch):
    def run(worker):
        worker.itemFinished.emit(result)
        worker.completed.emit(False)

    monkeypatch.setattr(dialog_module.ImageSongListWorker, "run", run)
    dialog.start_image_scan([result.source_path])
    _wait(lambda: not dialog.is_busy)


def _sample_result(tmp_path):
    return ImageSongListResult(str(tmp_path / "Selected.img"), folders=(
        ImageSongFolder(
            "ALBUM", album_title="Album <A> & B", catalog_number="P-123",
            catalog_files=("PIANODIR.FIL", "PDISK.MNG", "PSONG.MNG", "MUSIC.DIR"),
            songs=(ImageSong("ALBUM/SONG.MID", "<First> & Second", "MIDI Type 0", 1),),
        ),
    ))


def test_image_report_omits_catalog_files_and_only_shows_song_filenames_on_request(window, tmp_path, monkeypatch):
    dialog = _open_dialog(window)
    result = _sample_result(tmp_path)
    _scan_result(dialog, result, monkeypatch)
    assert not dialog.include_filenames_checkbox.isChecked()
    report = dialog.text_box.toPlainText()
    assert result.folders[0].album_title in report
    assert result.songs[0].title in report
    assert result.songs[0].path not in report
    assert "SONG.MID" not in report
    for catalog in result.folders[0].catalog_files:
        assert catalog not in report

    dialog.include_filenames_checkbox.setChecked(True)
    report = dialog.text_box.toPlainText()
    assert "SONG.MID" in report
    for catalog in result.folders[0].catalog_files:
        assert catalog not in report
    dialog.include_filenames_checkbox.setChecked(False)
    assert "SONG.MID" not in dialog.text_box.toPlainText()


def test_image_report_display_copy_and_save_use_same_plain_text(window, tmp_path, monkeypatch):
    dialog = _open_dialog(window)
    result = _sample_result(tmp_path)
    _scan_result(dialog, result, monkeypatch)
    assert isinstance(dialog.text_box, QPlainTextEdit)
    report = dialog.text_box.toPlainText()
    assert "Album <A> & B" in report
    assert "<First> & Second" in report
    dialog.copy_button.click()
    mime = QApplication.clipboard().mimeData()
    assert mime.hasText() and not mime.hasHtml()
    assert mime.text() == dialog._plain_text() == report
    dialog.text_box.setFocus()
    QTest.keyClick(dialog.text_box, Qt.Key_A, Qt.ControlModifier)
    QTest.keyClick(dialog.text_box, Qt.Key_C, Qt.ControlModifier)
    mime = QApplication.clipboard().mimeData()
    assert mime.hasText() and not mime.hasHtml()
    assert mime.text() == report
    output = tmp_path / "image-songs.txt"
    monkeypatch.setattr(dialog_module.QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(output), ""))
    dialog.save_button.click()
    assert output.read_text(encoding="utf-8").rstrip("\n") == report.rstrip("\n")


@pytest.mark.parametrize("accepted", [False, True], ids=["cancel", "print"])
def test_print_uses_plain_text_only_after_acceptance(window, tmp_path, monkeypatch, accepted):
    dialog = _open_dialog(window)
    _scan_result(dialog, _sample_result(tmp_path), monkeypatch)
    choices, printed = [], []

    class PrintDialog:
        def __init__(self, printer, parent):
            choices.append((printer, parent))

        def exec(self):
            return QDialog.Accepted if accepted else QDialog.Rejected

    monkeypatch.setattr(dialog_module, "QPrintDialog", PrintDialog)
    monkeypatch.setattr(QPlainTextEdit, "print_", lambda editor, printer: printed.append((editor, printer)))
    assert dialog.print_button.isEnabled()
    dialog.print_button.click()
    assert len(choices) == 1 and choices[0][1] is dialog
    if accepted:
        assert printed == [(dialog.text_box, choices[0][0])]
        assert "<First> & Second" in printed[0][0].toPlainText()
    else:
        assert not printed


def test_reopening_refreshes_current_list_and_preserves_selected_image_report(window, tmp_path, monkeypatch):
    source, _ = _load_folder(window, tmp_path)
    dialog = _open_dialog(window)
    original_report = dialog.text_box.toPlainText()
    dialog.close()
    _edit_title(window, source, monkeypatch, title="Updated while closed")
    assert _open_dialog(window) is dialog
    assert dialog.text_box.toPlainText() != original_report
    assert "Updated while closed" in dialog.text_box.toPlainText()

    result = _sample_result(tmp_path)
    _scan_result(dialog, result, monkeypatch)
    image_report = dialog.text_box.toPlainText()
    dialog.close()
    _edit_title(window, source, monkeypatch, title="Another current title")
    assert _open_dialog(window) is dialog
    assert dialog.results == [result]
    assert dialog.text_box.toPlainText() == image_report
    assert "Another current title" not in dialog.text_box.toPlainText()
