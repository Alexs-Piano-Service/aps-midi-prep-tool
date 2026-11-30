"""Folder Save As binds every final destination to its approval-time state."""

from pathlib import Path

import pytest
from PySide6.QtCore import QTimer

from test_file_batch import recovery_locations
from test_save_as_overwrite import (
    _choose_destination, _item, _load, _pending, _song, _stage_title, _title, window,
)


@pytest.mark.parametrize("backups", (False, True))
@pytest.mark.parametrize("change", ("unapproved_file_appears", "approved_file_changes"))
def test_folder_save_as_rejects_destination_changes_while_question_is_open(
    window, tmp_path, monkeypatch, backups, change,
):
    first, second = _load(window, tmp_path)
    _stage_title(window, first, monkeypatch)
    window._stage_inspected_midi_action(_item(window, first), "type0")
    window.backup_checkbox.setChecked(backups)
    originals = {path: path.read_bytes() for path in (first, second)}
    pending = _pending(window)
    staged = Path(window.pendingRegularConversions[str(first)]["temp_path"])
    staged_bytes = staged.read_bytes()
    output = tmp_path / "output"
    output.mkdir()
    approved = output / first.name
    approved_bytes = _song("Previous export", 72)
    approved.write_bytes(approved_bytes)
    competing = output / (second.name if change == "unapproved_file_appears" else first.name)
    competing_bytes = _song("Another writer's recording", 81)
    questions = _choose_destination(
        monkeypatch, output, yes=True,
        before_answer=lambda: competing.write_bytes(competing_bytes),
    )

    window.save_as_changes()

    assert len(questions) == 1
    assert first.name in questions[0][0][2] and second.name not in questions[0][0][2]
    assert len(window._test_errors) == 1
    expected_error = "appeared after approval" if change == "unapproved_file_appears" else "changed after approval"
    assert expected_error in repr(window._test_errors)
    assert competing.read_bytes() == competing_bytes
    if change == "unapproved_file_appears":
        assert approved.read_bytes() == approved_bytes
    else:
        assert not (output / second.name).exists()
    assert {path: path.read_bytes() for path in originals} == originals
    assert _pending(window) == pending and staged.read_bytes() == staged_bytes
    assert not list((first.parent / "backup").glob("*"))


@pytest.mark.parametrize("new_destination", ("B.MID", "A.tags.txt", "metadata_summary.txt"))
def test_empty_folder_save_as_preserves_file_created_by_progress_event(
    window, tmp_path, monkeypatch, recovery_locations, new_destination,
):
    first, second = _load(window, tmp_path)
    _stage_title(window, first, monkeypatch)
    window.backup_checkbox.setChecked(False)
    window.fileCreateTagSidecarsAction.setChecked(new_destination.endswith(".tags.txt"))
    window.settings.setValue(window.SETTING_WRITE_METADATA_SUMMARY, new_destination == "metadata_summary.txt")
    originals = {path: path.read_bytes() for path in (first, second)}
    pending = _pending(window)
    output = tmp_path / "output"
    output.mkdir()
    competing = output / new_destination
    competing_bytes = (_song("Another writer's recording", 81)
                       if new_destination.endswith(".MID") else b"Another writer's metadata")
    questions = _choose_destination(monkeypatch, output, yes=True)
    stage_progress = window._make_stage_progress_callback
    events = []

    def progress_with_competing_writer(dialog):
        callback = stage_progress(dialog)

        def progress(step, total, message):
            if not events and (output / first.name).exists():
                events.append("queued")

                def create_output():
                    assert _title((output / first.name).read_bytes()) == "Edited song A"
                    competing.write_bytes(competing_bytes)
                    events.append("created")

                QTimer.singleShot(0, create_output)
            callback(step, total, message)

        return progress

    monkeypatch.setattr(window, "_make_stage_progress_callback", progress_with_competing_writer)

    window.save_as_changes()

    assert not questions
    assert events == ["queued", "created"]
    assert len(window._test_errors) == 1
    assert "appeared after approval" in repr(window._test_errors)
    assert competing.read_bytes() == competing_bytes
    assert not (output / first.name).exists()
    assert {path: path.read_bytes() for path in originals} == originals
    assert _pending(window) == pending


def test_empty_folder_save_as_publishes_all_outputs_and_loads_saved_context(window, tmp_path, monkeypatch):
    first, second = _load(window, tmp_path)
    _stage_title(window, first, monkeypatch)
    window.fileCreateTagSidecarsAction.setChecked(True)
    window.settings.setValue(window.SETTING_WRITE_METADATA_SUMMARY, True)
    output = tmp_path / "output"
    questions = _choose_destination(monkeypatch, output, yes=True)

    window.save_as_changes()

    assert not questions and not window._test_errors
    assert _title((output / first.name).read_bytes()) == "Edited song A"
    assert (output / second.name).read_bytes() == second.read_bytes()
    assert {path.name for path in output.iterdir()} == {
        "A.MID", "B.MID", "A.tags.txt", "B.tags.txt", "metadata_summary.txt",
    }
    assert set(window.listedFileInfo) == {str(output / path.name) for path in (first, second)}
    assert not window.pendingEdits and not window._staged_undo_stack
