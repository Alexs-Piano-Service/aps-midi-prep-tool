"""Save As Image approves the final destination and preserves unapproved images."""

from pathlib import Path

import pytest
from PySide6.QtWidgets import QComboBox, QDialog

from aps_midi_prep_tool_app import floppy_image as image, main_window
from test_save_as_overwrite import _song, window


def _make_image(song, destination):
    image.create_floppy_images_from_files(
        [(str(song), song.name)], str(destination), "img", image.DISK_FORMAT_BY_KEY["ibm.720"],
    )


@pytest.mark.parametrize("source_mode", ["files", "image"])
@pytest.mark.parametrize("destination_kind", ["album_folder", "rewritten_extension"])
@pytest.mark.parametrize("decision", ["decline", "accept", "appears_during_write"])
def test_save_as_image_confirms_final_destination(
    window, tmp_path, monkeypatch, source_mode, destination_kind, decision,
):
    song = tmp_path / "SONG.MID"
    song.write_bytes(_song("Current song", 60))
    source = tmp_path / "source.img"
    if source_mode == "image":
        _make_image(song, source)
        session = image.FloppyImageSession.load(source)
        window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    else:
        window._load_regular_files([str(song)], "Image overwrite test", prepare_destination=False)
    window.disengage_preparation_profile()
    original_song = song.read_bytes()
    original_source = source.read_bytes() if source.exists() else None
    window.imagePianodirTitleEdit.setText("Customer Album")
    window.imagePianodirCatalogEdit.clear()
    window.fileCreateImageAlbumSubfolderAction.setChecked(destination_kind == "album_folder")
    selected = tmp_path / "exports" / ("disk.img" if destination_kind == "album_folder" else "disk.backup")
    destination = (
        selected.parent / "Customer Album" / "disk.img"
        if destination_kind == "album_folder" else selected.with_suffix(".img")
    )
    destination.parent.mkdir(parents=True)
    old_song = tmp_path / "OLDSONG.MID"
    old_song.write_bytes(_song("Old song", 72))
    old_image = tmp_path / "previous.img"
    _make_image(old_song, old_image)
    previous = old_image.read_bytes()
    if decision != "appears_during_write":
        destination.write_bytes(previous)
    assert not selected.exists()
    questions = []

    def select_options(dialog):
        image_type, disk = dialog.findChildren(QComboBox)
        image_type.setCurrentIndex(image_type.findData("img"))
        disk.setCurrentIndex(next(index for index in range(disk.count())
                                  if disk.itemData(index).key == "ibm.720"))
        return QDialog.Accepted

    def select_filename(*_args, **kwargs):
        assert kwargs["options"] & main_window.QFileDialog.DontConfirmOverwrite
        return str(selected), "IMG image (*.img)"

    def confirm(_parent, _title, prompt, _buttons, default):
        questions.append(prompt)
        assert default == main_window.QMessageBox.No
        assert destination.name in prompt and str(destination.parent) in prompt
        return main_window.QMessageBox.Yes if decision == "accept" else main_window.QMessageBox.No

    writer = window.image_session if source_mode == "image" else image
    original_write = writer._write_image_direct

    def write_then_create_competitor(*args, **kwargs):
        result = original_write(*args, **kwargs)
        if decision == "appears_during_write":
            destination.write_bytes(previous)
        return result

    monkeypatch.setattr(window, "_exec_child_dialog", select_options)
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", select_filename)
    monkeypatch.setattr(main_window.QMessageBox, "question", confirm)
    monkeypatch.setattr(window, "_show_save_as_image_complete", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(writer, "_write_image_direct", write_then_create_competitor)

    outputs = window.save_as_image()

    assert len(questions) == (0 if decision == "appears_during_write" else 1)
    assert bool(window._test_errors) == (decision == "appears_during_write")
    assert not selected.exists()
    assert song.read_bytes() == original_song
    if original_source is not None:
        assert source.read_bytes() == original_source
    assert list(destination.parent.iterdir()) == [destination]
    if decision == "accept":
        assert outputs == (str(destination),)
        saved = image.FloppyImageSession.load(destination)
        try:
            assert [entry.name for entry in saved.list_entries().entries] == ["SONG.MID"]
            assert Path(saved.extract_file("SONG.MID")).read_bytes() == original_song
        finally:
            saved.cleanup()
    else:
        assert outputs is None
        assert destination.read_bytes() == previous
        assert window.is_image_mode() == (source_mode == "image")


@pytest.mark.parametrize("operation", ["create", "write", "export", "export_same_size", "export_resized"])
def test_image_export_requires_explicit_replacement(tmp_path, operation):
    song = tmp_path / "SONG.MID"
    song.write_bytes(_song("Source song", 60))
    source = tmp_path / "source.img"
    _make_image(song, source)
    destination = tmp_path / "existing.img"
    original = b"The previous image must survive without overwrite consent"
    destination.write_bytes(original)
    session = image.FloppyImageSession.load(source)
    try:
        with pytest.raises((FileExistsError, image.FloppyImageError)):
            if operation == "create":
                _make_image(song, destination)
            elif operation == "write":
                session.write_image(source, destination, "img")
            elif operation == "export":
                session.export_to(destination, "img")
            else:
                disk = image.DISK_FORMAT_BY_KEY["ibm.1440"] if operation == "export_resized" else session.disk_format
                session.export_to_images(destination, "img", disk)
        assert destination.read_bytes() == original
    finally:
        session.cleanup()
