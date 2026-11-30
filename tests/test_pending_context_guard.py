"""Replacing a folder editing session requires an explicit discard decision."""

import copy
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.pending_changes import staged_batch
from test_save_as_overwrite import _load, _song, _stage_title, window


def _stage_folder_edits(window, tmp_path, monkeypatch):
    paths = _load(window, tmp_path)
    originals = {path: path.read_bytes() for path in paths}
    _stage_title(window, paths[0], monkeypatch)
    monkeypatch.setattr(window, "_confirm_type0_conversion", lambda *args, **kwargs: False)
    window.convert_all_to_type0()
    assert window.pendingRegularConversions
    assert window.editUndoAction.isEnabled()
    return paths, originals


@pytest.mark.parametrize("action", ["quit", "folder", "image"])
def test_declining_context_change_preserves_folder_edits_and_undo(window, tmp_path, monkeypatch, action):
    paths, originals = _stage_folder_edits(window, tmp_path, monkeypatch)
    pending_titles = dict(window.pendingEdits)
    pending_conversions = copy.deepcopy(window.pendingRegularConversions)
    staged = {Path(item["temp_path"]): Path(item["temp_path"]).read_bytes()
              for item in pending_conversions.values()}
    undo = list(window._staged_undo_stack)
    rows = [window.table.item(row, 1).text() for row in window._regular_file_rows()]
    questions = []

    def decline(*args):
        questions.append(args)
        assert args[-1] == main_window.QMessageBox.No
        return main_window.QMessageBox.No

    monkeypatch.setattr(main_window.QMessageBox, "question", decline)
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory",
                        lambda *args: pytest.fail("Folder picker opened after declining discard"))
    window.show()
    QApplication.processEvents()
    if action == "quit":
        window.fileQuitAction.trigger()
        assert window.isVisible()
        assert not window._network_close_pending
    elif action == "folder":
        window.browse_directory()
    else:
        assert not window._prepare_for_disk_load("another image")
    assert len(questions) == 1
    assert window.pendingEdits == pending_titles
    assert window.pendingRegularConversions == pending_conversions
    assert window._staged_undo_stack == undo
    assert window.editUndoAction.isEnabled()
    assert [window.table.item(row, 1).text() for row in window._regular_file_rows()] == rows
    assert {path: path.read_bytes() for path in staged} == staged
    assert {path: path.read_bytes() for path in paths} == originals
    window.undo_last_staged_batch()
    assert not window.pendingRegularConversions
    assert window.pendingEdits == {str(paths[0]): "Edited song A"}


@pytest.mark.parametrize("action", ["quit", "folder"])
def test_approving_discard_allows_context_change(window, tmp_path, monkeypatch, action):
    paths, originals = _stage_folder_edits(window, tmp_path, monkeypatch)
    staged = [Path(item["temp_path"]) for item in window.pendingRegularConversions.values()]
    questions = []
    monkeypatch.setattr(main_window.QMessageBox, "question",
                        lambda *args: questions.append(args) or main_window.QMessageBox.Yes)
    window.show()
    if action == "quit":
        window.fileQuitAction.trigger()
        assert not window.isVisible()
    else:
        directory = tmp_path / "another folder"
        directory.mkdir()
        replacement = directory / "NEXT.MID"
        replacement.write_bytes(_song("Next song", 72))
        monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *args: str(directory))
        window.browse_directory()
        assert [window.table.item(row, 1).text() for row in window._regular_file_rows()] == [str(replacement)]
        assert not window.pendingEdits and not window.pendingRegularConversions
    assert len(questions) == 1
    assert not window._staged_undo_stack
    assert all(not path.exists() for path in staged)
    assert {path: path.read_bytes() for path in paths} == originals


def test_cancelling_folder_picker_after_approval_preserves_pending_work(window, tmp_path, monkeypatch):
    _stage_folder_edits(window, tmp_path, monkeypatch)
    pending = copy.deepcopy(window.pendingRegularConversions)
    undo = list(window._staged_undo_stack)
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *args: main_window.QMessageBox.Yes)
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *args: "")
    window.browse_directory()
    assert window.pendingRegularConversions == pending
    assert window._staged_undo_stack == undo
    assert all(Path(item["temp_path"]).is_file() for item in pending.values())


@pytest.mark.parametrize("change", ["filename", "album", "catalog_number", "catalog_payload",
                                    "catalog_delete", "catalog_omission", "order_key"])
def test_non_title_folder_changes_use_the_same_discard_guard(window, tmp_path, monkeypatch, change):
    paths = _load(window, tmp_path)
    assert not window._pending_changes_to_discard()

    @staged_batch
    def stage(w):
        if change == "filename":
            w.pendingRegularRenames[str(paths[0])] = "RENAMED.MID"
        elif change == "album":
            w.imagePianodirTitleEdit.setText("Changed album")
        elif change == "catalog_number":
            w.imagePianodirCatalogEdit.setText("12345")
        elif change == "catalog_payload":
            w.pendingYamahaCatalogPayloads[str(paths[0].parent / "PDISK.MNG")] = b"updated catalog"
        elif change == "catalog_delete":
            w.pendingRegularCatalogDeletes[str(paths[0].parent / "PIANODIR.FIL")] = True
        elif change == "catalog_omission":
            w.pendingRegularCatalogOmissions.add(str(paths[0].parent / "PIANODIR.FIL"))
        else:
            w.pendingRegularOrderKeyEdits[str(paths[0])] = b"002"

    stage(window)
    assert window._pending_changes_to_discard()
    undo = list(window._staged_undo_stack)
    questions = []
    monkeypatch.setattr(main_window.QMessageBox, "question",
                        lambda *args: questions.append(args) or main_window.QMessageBox.No)
    assert not window._prepare_for_disk_load("another floppy")
    assert len(questions) == 1
    assert window._staged_undo_stack == undo
    assert window._pending_changes_to_discard()


def test_local_eseq_playback_order_is_pending_without_title_changes(window, tmp_path, monkeypatch):
    from aps_midi_prep_tool_app.eseq_converter import convert_midi_file_to_eseq_path
    from aps_midi_prep_tool_app.eseq_pianodir import update_eseq_order_key

    sources = _load(window, tmp_path)
    files = []
    for index, source in enumerate(sources, start=1):
        path = tmp_path / f"SONG{index}.FIL"
        convert_midi_file_to_eseq_path(source, path)
        update_eseq_order_key(path, f"{index:03d}")
        files.append(str(path))
    window._load_regular_files(files, "Playback order test", prepare_destination=False)
    window.table.setSortingEnabled(False)
    rows = window._regular_eseq_rows()
    window._move_table_row(rows[1], rows[0])
    assert not window.pendingEdits and not window.pendingRegularConversions
    questions = []
    monkeypatch.setattr(main_window.QMessageBox, "question",
                        lambda *args: questions.append(args) or main_window.QMessageBox.No)
    assert not window._confirm_discard_pending_changes()
    assert len(questions) == 1
    assert [window.table.item(row, 1).text() for row in rows] == files[::-1]


def test_unedited_folder_closes_without_discard_prompt(window, tmp_path):
    _load(window, tmp_path)
    window.show()
    assert window.close()


def test_empty_list_clear_preserves_album_edit_until_discard_is_approved(window, monkeypatch):
    assert window.table.rowCount() == 0

    @staged_batch
    def edit_album(w):
        w.imagePianodirTitleEdit.setText("Unsaved album")

    edit_album(window)
    undo = list(window._staged_undo_stack)
    questions = []
    answers = iter((main_window.QMessageBox.No, main_window.QMessageBox.Yes))
    monkeypatch.setattr(main_window.QMessageBox, "question",
                        lambda *args: questions.append(args) or next(answers))
    window.clear_list()
    assert window.imagePianodirTitleEdit.text() == "Unsaved album"
    assert window._staged_undo_stack == undo
    window.clear_list()
    assert window.imagePianodirTitleEdit.text() == ""
    assert not window._staged_undo_stack
    assert len(questions) == 2
