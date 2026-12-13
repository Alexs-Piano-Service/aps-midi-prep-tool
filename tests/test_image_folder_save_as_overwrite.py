"""Image Save As publishes a complete, approved export without losing old files."""

import copy
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyImageSession, create_floppy_images_from_files,
)
from aps_midi_prep_tool_app.helpers import file_batch
from aps_midi_prep_tool_app.helpers.file_backup import BACKUP_DIRECTORY_MARKER
from test_file_batch import recovery_locations
from test_save_as_overwrite import _choose_destination, _song, _title, _tree, window


def _load_image(window, tmp_path):
    sources = []
    for name, note in (("A.MID", 60), ("B.MID", 67)):
        path = tmp_path / name
        path.write_bytes(_song(f"Source {name}", note))
        sources.append(path)
    image = tmp_path / "source.img"
    create_floppy_images_from_files([(str(path), path.name) for path in sources],
                                   str(image), "img", DISK_FORMAT_BY_KEY["ibm.720"])
    session = FloppyImageSession.load(image)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window.disengage_preparation_profile()
    window.table.setSortingEnabled(False)
    return image


def _pending(window):
    return (copy.deepcopy(window.pendingImageTitleEdits),
            copy.deepcopy(window.pendingImageRenames),
            copy.deepcopy(window.pendingImageExportFilenames),
            tuple(id(entry) for entry in window._staged_undo_stack),
            [(window.table.item(row, 1).text(), window._row_raw_title(row))
             for row in range(window.table.rowCount())])


def _existing_output(tmp_path):
    destination = tmp_path / "output"
    destination.mkdir()
    for name, note in (("A.MID", 72), ("B.MID", 79)):
        (destination / name).write_bytes(_song(f"Destination {name}", note))
    return destination


@pytest.mark.parametrize("command", ("save_as_changes", "save_prepared_delivery"))
def test_image_folder_decline_keeps_files_edits_and_image_context(window, tmp_path, monkeypatch, command):
    image = _load_image(window, tmp_path)
    source_before = image.read_bytes()
    window._stage_image_title_edit("A.MID", "Unsaved title")
    pending = _pending(window)
    destination = _existing_output(tmp_path)
    before = _tree(destination)
    questions = _choose_destination(monkeypatch, destination, yes=False)

    getattr(window, command)()

    assert len(questions) == 1
    assert "A.MID" in questions[0][0][2] and "B.MID" in questions[0][0][2]
    assert _tree(destination) == before
    assert image.read_bytes() == source_before
    assert window.is_image_mode() and _pending(window) == pending
    assert not window._test_errors


@pytest.mark.parametrize("backups", (False, True))
def test_image_folder_approved_replacement_honors_backup_preference(window, tmp_path, monkeypatch, backups):
    image = _load_image(window, tmp_path)
    source_before = image.read_bytes()
    window._stage_image_title_edit("A.MID", "Saved title")
    window.backup_checkbox.setChecked(backups)
    destination = _existing_output(tmp_path)
    before = _tree(destination)
    questions = _choose_destination(monkeypatch, destination, yes=True)

    window.save_as_changes()

    assert len(questions) == 1 and not window._test_errors
    assert _title((destination / "A.MID").read_bytes()) == "Saved title"
    assert _title((destination / "B.MID").read_bytes()) == "Source B.MID"
    assert image.read_bytes() == source_before
    assert not window.is_image_mode()
    if backups:
        assert _tree(destination / "backup") == {**before, BACKUP_DIRECTORY_MARKER: b""}
    else:
        assert not (destination / "backup").exists()


def test_image_folder_partial_preparation_copy_preserves_existing_files(window, tmp_path, monkeypatch):
    image = _load_image(window, tmp_path)
    source_before = image.read_bytes()
    destination = _existing_output(tmp_path)
    before = _tree(destination)
    pending = _pending(window)
    questions = _choose_destination(monkeypatch, destination, yes=True)
    original_copy = main_window.shutil.copy2

    def interrupted_copy(source, target, *args, **kwargs):
        if Path(target).name == "B.MID":
            Path(target).write_bytes(b"MThd partial new song")
            raise OSError("Injected disk-full copy failure")
        return original_copy(source, target, *args, **kwargs)

    monkeypatch.setattr(main_window.shutil, "copy2", interrupted_copy)
    window.save_as_changes()

    assert window._test_errors and "disk-full" in repr(window._test_errors)
    assert not questions
    assert _tree(destination) == before
    assert image.read_bytes() == source_before
    assert window.is_image_mode() and _pending(window) == pending


def test_image_folder_publication_failure_restores_earlier_replacements(
    window, tmp_path, monkeypatch, recovery_locations,
):
    _load_image(window, tmp_path)
    window._stage_image_title_edit("A.MID", "Keep this pending edit")
    destination = _existing_output(tmp_path)
    before = _tree(destination)
    pending = _pending(window)
    window.backup_checkbox.setChecked(False)
    questions = _choose_destination(monkeypatch, destination, yes=True)
    original_write = file_batch.atomic_write_bytes

    def fail_second(target, payload, **kwargs):
        if Path(target) == destination / "B.MID":
            raise OSError("Injected publication failure")
        return original_write(target, payload, **kwargs)

    monkeypatch.setattr(file_batch, "atomic_write_bytes", fail_second)
    window.save_as_changes()

    assert len(questions) == 1 and window._test_errors
    assert {name: (destination / name).read_bytes() for name in before} == before
    assert window.is_image_mode() and _pending(window) == pending


@pytest.mark.parametrize("approved", (False, True))
def test_image_folder_catalogs_and_summary_join_confirmation_and_backups(
    window, tmp_path, monkeypatch, approved,
):
    from test_prepared_image_delivery import _apply
    from aps_midi_prep_tool_app.smart_pianosoft import parse_smart_pianosoft_disk_title

    _load_image(window, tmp_path)
    _apply(window, "mark_iii", "usb")
    window.imagePianodirTitleEdit.setText("Exported album")
    window.album_subfolder_checkbox.setChecked(False)
    window.toggle_metadata_summary_writing(True)
    destination = tmp_path / "output"
    destination.mkdir()
    # Existing lowercase catalog names must be replaced, not duplicated.
    for name in ("pdisk.mng", "psong.mng", "metadata_summary.txt"):
        (destination / name).write_bytes(f"Original {name}".encode())
    before = _tree(destination)
    questions = _choose_destination(monkeypatch, destination, yes=approved)

    window.save_as_changes()

    assert len(questions) == 1 and not window._test_errors
    assert all(name in questions[0][0][2] for name in before)
    if approved:
        assert _tree(destination / "backup") == {**before, BACKUP_DIRECTORY_MARKER: b""}
        assert parse_smart_pianosoft_disk_title((destination / "pdisk.mng").read_bytes()) == "Exported album"
        summary = (destination / "metadata_summary.txt").read_text()
        assert "Files: 2" in summary and "Path: A.MID" in summary and "Path: B.MID" in summary
        assert "aps_image_export_" not in summary
        assert [path.name for path in destination.iterdir()
                if path.name.casefold() == "pdisk.mng"] == ["pdisk.mng"]
    else:
        assert _tree(destination) == before
        assert window.is_image_mode()


@pytest.mark.parametrize("existing_target", (False, True))
def test_image_folder_destination_changed_during_confirmation_is_preserved(
    window, tmp_path, monkeypatch, existing_target,
):
    _load_image(window, tmp_path)
    destination = _existing_output(tmp_path)
    if not existing_target:
        (destination / "B.MID").unlink()
    old_first = (destination / "A.MID").read_bytes()
    newcomer = b"Contents written by another application"
    questions = _choose_destination(
        monkeypatch, destination, yes=True,
        before_answer=lambda: (destination / "B.MID").write_bytes(newcomer),
    )

    window.save_as_changes()

    assert len(questions) == 1 and window._test_errors
    assert (destination / "A.MID").read_bytes() == old_first
    assert (destination / "B.MID").read_bytes() == newcomer
    assert window.is_image_mode()
