"""A failed replacement must retain the current staged song, not just its source."""

import copy
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QMimeData, QPointF, QSettings, QTimer, Qt, QUrl
from PySide6.QtGui import QDropEvent

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.pending_changes import staged_batch
from aps_midi_prep_tool_app.preparation_profiles import get_preparation_medium, get_preparation_profile


def _midi(title, *, truncated=False):
    encoded = title.encode("ascii")
    track = b"\x00\xff\x03" + bytes([len(encoded)]) + encoded
    track += b"\x00\x90\x3c" if truncated else b"\x00\x90\x3c\x40\x60\x80\x3c\x00\x00\xff\x2f\x00"
    return b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x00\x60MTrk" + len(track).to_bytes(4, "big") + track


@pytest.fixture
def window(tmp_path, monkeypatch, qt_application):
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat)
    monkeypatch.setattr(main_window, "QSettings", lambda *_args: settings)
    monkeypatch.setattr(main_window.MidiTitleWindow, "_log_event", lambda *_a, **_k: None)
    monkeypatch.setattr(main_window.MidiTitleWindow, "_schedule_destination_preparation", lambda *_a: None)
    instance = main_window.MidiTitleWindow()
    profile = get_preparation_profile("custom")
    instance._apply_preparation_profile(profile, get_preparation_medium(profile, "original"))
    assert instance._preparation_profile().key == "custom"
    yield instance
    instance._clear_staging_history()
    instance._cleanup_midi_scratch_dir()
    instance.deleteLater()
    qt_application.processEvents()


def _edited_song(window, tmp_path):
    source = tmp_path / "ORIGINAL.FIL"
    original = convert_midi_bytes_to_eseq_bytes(_midi("Existing tune"))
    source.write_bytes(original)
    other = tmp_path / "OTHER.FIL"
    other.write_bytes(convert_midi_bytes_to_eseq_bytes(_midi("Other tune")))
    window._load_regular_files([str(source), str(other)], "Loaded", prepare_destination=False)
    prepared = tmp_path / "pending.FIL"
    prepared.write_bytes(convert_midi_bytes_to_eseq_bytes(_midi("Prepared tune")))

    @staged_batch
    def edit(window):
        row = window._find_regular_row_for_path(str(source))
        window._apply_regular_row_pending_conversion(row, str(source), "ORIGINAL.FIL", str(prepared), "eseq")
        window._stage_regular_row_pending_rename(row, str(source), "SONG.FIL")
        window._stage_trimmed_title_for_row(row, "My unsaved title", "eseq")
        window.pendingRegularOrderKeyEdits[str(source)] = b"UNSAVED "
        window.imagePianodirTitleEdit.setText("My unsaved album")
        window.imagePianodirCatalogEdit.setText("12345")

    edit(window)
    window._move_table_row(window._find_regular_row_for_path(str(source)),
                           window._find_regular_row_for_path(str(other)))
    window.table.setCurrentCell(window._find_regular_row_for_path(str(source)), 4)
    return source, original, prepared


def _selection_state(window):
    return (
        [(item.row(), item.column()) for item in window.table.selectedItems()],
        (window.table.currentRow(), window.table.currentColumn()),
        (window.table.isSortingEnabled(), window.table.horizontalHeader().sortIndicatorSection(),
         window.table.horizontalHeader().sortIndicatorOrder()),
    )


def _drop_with_replacement(window, incoming, monkeypatch):
    prompts = []
    execute = window._exec_child_dialog

    def choose_replacement(dialog):
        assert dialog.windowTitle() == "Replace Existing File?"
        prompts.append(dialog.text())
        button = next(button for button in dialog.buttons() if button.text() == "Use Dropped File")
        QTimer.singleShot(0, button.click)
        return execute(dialog)

    monkeypatch.setattr(window, "_exec_child_dialog", choose_replacement)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(incoming))])
    event = QDropEvent(QPointF(1, 1), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    window.table.dropEvent(event)
    assert event.isAccepted()
    assert len(prompts) == 1


@pytest.mark.parametrize("failure", ("conversion", "row_application"))
def test_failed_drop_conversion_preserves_all_latest_staged_changes(window, tmp_path, monkeypatch, failure):
    source, original, prepared = _edited_song(window, tmp_path)
    incoming = tmp_path / "SONG.MID"
    incoming.write_bytes(_midi("Incoming tune", truncated=failure == "conversion"))
    expected_error = "Channel event exceeds track bounds"
    if failure == "row_application":
        apply_conversion = window._apply_regular_row_pending_conversion

        def fail_after_applying(*args, **kwargs):
            apply_conversion(*args, **kwargs)
            raise RuntimeError("Row update failed")

        monkeypatch.setattr(window, "_apply_regular_row_pending_conversion", fail_after_applying)
        expected_error = "Row update failed"
    errors = []
    monkeypatch.setattr(window, "_show_error_list", lambda *args, **kwargs: errors.append(args))
    signature = copy.deepcopy(window._staged_signature())
    selection = _selection_state(window)
    staged_bytes = prepared.read_bytes()
    undo_count = len(window._staged_undo_stack)

    _drop_with_replacement(window, incoming, monkeypatch)

    assert errors and expected_error in str(errors)
    assert window._staged_signature() == signature
    assert _selection_state(window) == selection
    assert window._row_raw_title(window._find_regular_row_for_path(str(source))) == "My unsaved title"
    assert len(window._staged_undo_stack) == undo_count
    assert source.read_bytes() == original
    assert prepared.read_bytes() == staged_bytes


def test_successful_drop_replacement_is_one_undoable_operation(window, tmp_path, monkeypatch):
    source, original, prepared = _edited_song(window, tmp_path)
    incoming = tmp_path / "SONG.MID"
    incoming.write_bytes(_midi("Incoming tune"))
    staged = copy.deepcopy(window.pendingRegularConversions[str(source)])
    selection = _selection_state(window)
    undo_count = len(window._staged_undo_stack)

    _drop_with_replacement(window, incoming, monkeypatch)

    assert window._find_regular_row_for_path(str(source)) == -1
    assert window._row_raw_title(window._find_regular_row_for_path(str(incoming))) == "Incoming tune"
    assert len(window._staged_undo_stack) == undo_count + 1

    window.undo_last_staged_batch()

    row = window._find_regular_row_for_path(str(source))
    assert row >= 0 and window._find_regular_row_for_path(str(incoming)) == -1
    assert window._row_raw_title(row) == "My unsaved title"
    assert window.pendingEdits[str(source)] == "My unsaved title"
    assert window.pendingRegularRenames[str(source)] == "SONG.FIL"
    assert window.pendingRegularOrderKeyEdits[str(source)] == b"UNSAVED "
    restored = dict(window.pendingRegularConversions[str(source)])
    restored_path = restored.pop("temp_path")
    staged.pop("temp_path")
    assert restored == staged
    assert Path(restored_path).read_bytes() == prepared.read_bytes()
    assert window.imagePianodirTitleEdit.text() == "My unsaved album"
    assert window.imagePianodirCatalogEdit.text() == "12345"
    assert len(window._staged_undo_stack) == undo_count
    assert _selection_state(window) == selection
    assert source.read_bytes() == original
