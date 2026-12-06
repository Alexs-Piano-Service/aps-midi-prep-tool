"""List the current songs or inspect multiple images without importing them."""

import os

from PySide6.QtCore import QMimeData, QThread, Signal, Slot
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
    QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout,
)

from .floppy_image import FloppyOperationCancelled
from .helpers.atomic_file import atomic_write_bytes
from .icon_utils import apply_window_icon
from .image_song_list import scan_image_song_lists
from .localized_dialogs import QMessageBox
from .song_list_report import render_image_song_list


class SongListTextEdit(QPlainTextEdit):
    def createMimeDataFromSelection(self):
        # Qt also copies document formats from a plain-text editor by default.
        mime = QMimeData()
        mime.setText(self.textCursor().selection().toPlainText())
        return mime


class ImageSongListWorker(QThread):
    progressChanged = Signal(int, int, str)
    itemFinished = Signal(object)
    completed = Signal(bool)
    failed = Signal(str)

    def __init__(self, paths, parent=None):
        super().__init__(parent)
        self.paths = tuple(paths)
        self._cancel_requested = False

    def cancel(self):
        self._cancel_requested = True
        self.requestInterruption()

    def run(self):
        try:
            scan_image_song_lists(
                self.paths, progress_callback=self.progressChanged.emit,
                result_callback=self.itemFinished.emit,
                cancel_callback=lambda: self._cancel_requested or self.isInterruptionRequested(),
            )
            self.completed.emit(False)
        except FloppyOperationCancelled:
            self.completed.emit(True)
        except Exception as exc:
            self.failed.emit(str(exc))


class SongListDialog(QDialog):
    def __init__(self, parent, initial_text="", image_filter="", initial_directory=""):
        super().__init__(parent)
        apply_window_icon(self)
        self._lt = parent._lt
        self._current_list = parent._build_song_list_text
        self.settings = parent.settings
        self.image_filter = image_filter
        self.initial_directory = str(self.settings.value("song_list_image_location", initial_directory) or "")
        self.worker = None
        self.results = []
        self.showing_images = False
        self._closing = False
        self._close_result = QDialog.Rejected
        self.setWindowTitle(self._lt("Song List"))
        self.setModal(False)
        self.resize(720, 540)
        layout = QVBoxLayout(self)

        sources = QHBoxLayout()
        self.select_images_button = QPushButton(self._lt("Select Images..."), self)
        self.current_list_button = QPushButton(self._lt("Current List"), self)
        sources.addWidget(self.select_images_button)
        sources.addWidget(self.current_list_button)
        sources.addStretch()
        self.include_filenames_checkbox = QCheckBox(self._lt("Include filenames"), self)
        sources.addWidget(self.include_filenames_checkbox)
        layout.addLayout(sources)

        self.text_box = SongListTextEdit(self)
        self.text_box.setObjectName("songListText")
        self.text_box.setReadOnly(True)
        self.text_box.setPlaceholderText(self._lt("Choose images to list their songs and files."))
        self.text_box.setPlainText(initial_text)
        layout.addWidget(self.text_box, 1)
        self.status_label = QLabel(self)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        actions = QHBoxLayout()
        self.copy_button = QPushButton(self._lt("Copy to Clipboard"), self)
        self.save_button = QPushButton(self._lt("Save List..."), self)
        self.print_button = QPushButton(self._lt("Print..."), self)
        self.cancel_button = QPushButton(self._lt("Cancel"), self)
        self.close_button = QPushButton(self._lt("Close"), self)
        actions.addWidget(self.copy_button)
        actions.addWidget(self.save_button)
        actions.addWidget(self.print_button)
        actions.addStretch()
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)

        self.select_images_button.clicked.connect(self._select_images)
        self.current_list_button.clicked.connect(self._show_current_list)
        self.copy_button.clicked.connect(self._copy_list)
        self.save_button.clicked.connect(self._save_list)
        self.print_button.clicked.connect(self._print_list)
        self.include_filenames_checkbox.toggled.connect(self._render_results)
        self.cancel_button.clicked.connect(self.cancel_operation)
        self.close_button.clicked.connect(self.close)
        self._update_buttons()

    @property
    def is_busy(self):
        return self.worker is not None

    def _update_buttons(self):
        idle = not self.is_busy
        self.select_images_button.setEnabled(idle)
        self.current_list_button.setEnabled(idle)
        self.include_filenames_checkbox.setEnabled(idle and self.showing_images)
        has_text = bool(self.text_box.toPlainText())
        self.copy_button.setEnabled(idle and has_text)
        self.save_button.setEnabled(idle and has_text)
        self.print_button.setEnabled(idle and has_text)
        self.cancel_button.setVisible(not idle)
        self.cancel_button.setEnabled(not idle)

    def _select_images(self):
        paths, _selected_filter = QFileDialog.getOpenFileNames(
            self, self._lt("Select Images for Song List"), self.initial_directory, self.image_filter,
        )
        if paths:
            self.initial_directory = os.path.dirname(os.path.abspath(paths[0]))
            self.settings.setValue("song_list_image_location", self.initial_directory)
            self.start_image_scan(paths)

    def start_image_scan(self, paths):
        if self.is_busy or not paths:
            return
        self.showing_images = True
        self.results = []
        self.text_box.clear()
        self.status_label.setText(self._lt("Listing selected images..."))
        self.progress_bar.setRange(0, len(paths))
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.worker = ImageSongListWorker(paths, self)
        self.worker.progressChanged.connect(self._progress)
        self.worker.itemFinished.connect(self._item_finished)
        self.worker.completed.connect(self._completed)
        self.worker.failed.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self._update_buttons()
        self.worker.start()

    def _show_current_list(self):
        if self.is_busy:
            return
        self.showing_images = False
        self.results = []
        self.text_box.setPlainText(self._current_list())
        self.status_label.clear()
        self.progress_bar.setVisible(False)
        self._update_buttons()

    def _render_results(self):
        if not self.showing_images:
            return
        report = render_image_song_list(
            self.results, include_filenames=self.include_filenames_checkbox.isChecked(), translate=self._lt,
        )
        position = self.text_box.verticalScrollBar().value()
        self.text_box.setPlainText(report)
        self.text_box.verticalScrollBar().setValue(position)

    def _plain_text(self):
        return self.text_box.toPlainText()

    def _copy_list(self):
        QApplication.clipboard().setText(self._plain_text())

    def _print_list(self):
        if self.is_busy or not self._plain_text():
            return
        printer = QPrinter(QPrinter.HighResolution)
        printer.setDocName(self._lt("Song List"))
        dialog = QPrintDialog(printer, self)
        if dialog.exec() == QDialog.Accepted:
            self.text_box.print_(printer)

    @Slot(object)
    def _item_finished(self, result):
        self.results.append(result)
        self._render_results()

    @Slot(int, int, str)
    def _progress(self, current, total, message):
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(current)
        self.status_label.setText(self._lt(message))

    @Slot(bool)
    def _completed(self, cancelled):
        summary = self._lt(
            "{count} image(s), {songs} song(s), {failed} failed.", count=len(self.results),
            songs=sum(len(result.songs) for result in self.results),
            failed=sum(bool(result.error) for result in self.results),
        )
        if cancelled:
            summary = self._lt("Listing cancelled. Completed images are shown below.") + "\n" + summary
        self.status_label.setText(summary)

    @Slot(str)
    def _failed(self, error):
        self.status_label.setText(f"{self._lt('Error')}: {self._lt(error)}")

    @Slot()
    def _finished(self):
        worker = self.worker
        self.worker = None
        worker.deleteLater()
        self.progress_bar.setVisible(False)
        self._update_buttons()
        if self._closing:
            super().done(self._close_result)

    def cancel_operation(self):
        if self.worker is not None:
            self.worker.cancel()
            self.status_label.setText(self._lt("Cancelling..."))
            self.cancel_button.setEnabled(False)

    def _save_list(self):
        if self.is_busy or not self.text_box.toPlainText():
            return
        destination, _selected_filter = QFileDialog.getSaveFileName(
            self, self._lt("Save Song List"), os.path.join(self.initial_directory, "song-list.txt"),
            self._lt("Text files (*.txt);;All Files (*)"),
        )
        if not destination:
            return
        try:
            atomic_write_bytes(destination, (self._plain_text() + "\n").encode("utf-8"))
        except OSError as exc:
            QMessageBox.warning(self, self._lt("Song List"), self._lt("Could not save the song list: {error}", error=exc))
            return
        self.status_label.setText(self._lt("Song list saved to {path}.", path=destination))

    def done(self, result):
        self._closing = True
        self._close_result = result
        if self.is_busy:
            self.cancel_operation()
            return
        super().done(result)

    def closeEvent(self, event):
        if self.is_busy:
            event.ignore()
            self.reject()
        else:
            super().closeEvent(event)
