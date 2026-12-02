"""Optional catalog rows can be omitted without silently returning on export."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.catalog_table import is_catalog_preview_row
from aps_midi_prep_tool_app.floppy_image import DISK_FORMAT_BY_KEY, FloppyImageSession
from test_catalog_table import _catalog_rows, _load_album, _settle_catalog_refresh
from test_prepared_image_delivery import _apply, window
from test_smart_pianosoft import _pdisk_bytes
from test_zip_drop import _drop


@pytest.fixture(autouse=True)
def confirm_image_removal(window, monkeypatch):
    monkeypatch.setattr(window, "_confirm_with_optional_skip", lambda **_kwargs: True)


def _click_remove(window, filename):
    row = _catalog_rows(window)[filename]
    assert window.table.item(row, 0).text() == "X"
    window.table.cellClicked.emit(row, 0)
    _settle_catalog_refresh(window)


def _omitted_names(window, image_mode):
    paths = window.pendingImageCatalogOmissions if image_mode else window.pendingRegularCatalogOmissions
    return {Path(path).name.upper() for path in paths}


def _export(window, output, image_mode):
    if image_mode:
        window._export_image_session_files_to_folder(str(output))
    else:
        errors, *_ = window._export_regular_files_to_folder(str(output))
        assert not errors
    assert not window.delivery_errors
    return {path.name.upper() for path in output.rglob("*") if path.is_file()}


@pytest.mark.parametrize("profile", ("enspire", "e3_850", "custom"))
@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_optional_existing_catalog_x_removal_survives_refresh_undo_and_save_as(
        window, tmp_path, profile, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, profile, "usb")
    _settle_catalog_refresh(window)
    window._clear_staging_history()

    _click_remove(window, "PSONG.MNG")

    assert set(_catalog_rows(window)) == {"PDISK.MNG"}
    assert _omitted_names(window, image_mode) == {"PSONG.MNG"}
    assert window._can_undo_staged_changes()
    assert {path: path.read_bytes() for path in originals} == originals
    window.undo_last_staged_batch()
    _settle_catalog_refresh(window)
    assert set(_catalog_rows(window)) == {"PDISK.MNG", "PSONG.MNG"}
    assert not _omitted_names(window, image_mode)

    _click_remove(window, "PSONG.MNG")
    # Repeated UI refresh and delivery planning must respect the explicit X.
    window._update_menu_actions()
    _settle_catalog_refresh(window)
    names = _export(window, tmp_path / "output", image_mode)
    assert "PSONG.MNG" not in names
    assert ("PDISK.MNG" in names) is (profile not in {"e3_850", "enspire"})
    assert "SONG.MID" in names
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_optional_generated_catalog_preview_can_be_omitted_individually(window, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=False)
    _apply(window, "custom", "custom")
    window.toggle_yamaha_catalog_generation(True)
    _settle_catalog_refresh(window)
    assert all(is_catalog_preview_row(window, row) for row in _catalog_rows(window).values())
    window._clear_staging_history()

    _click_remove(window, "PDISK.MNG")

    assert set(_catalog_rows(window)) == {"PSONG.MNG"}
    assert _omitted_names(window, image_mode) == {"PDISK.MNG"}
    assert window.settingsGenerateYamahaCatalogsAction.isChecked()
    names = _export(window, tmp_path / "output", image_mode)
    assert "PDISK.MNG" not in names
    assert {"PSONG.MNG", "SONG.MID"} <= names
    assert {path: path.read_bytes() for path in originals} == originals

    window.undo_last_staged_batch()
    _settle_catalog_refresh(window)
    assert set(_catalog_rows(window)) == {"PDISK.MNG", "PSONG.MNG"}
    assert not _omitted_names(window, image_mode)


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
@pytest.mark.parametrize("partial_save", (False, True), ids=("save", "partial-save"))
def test_save_as_context_handoff_keeps_optional_generated_catalog_omitted(
        window, monkeypatch, tmp_path, image_mode, partial_save):
    originals = _load_album(window, tmp_path, image_mode, catalogs=False)
    _apply(window, "custom", "custom")
    window.toggle_yamaha_catalog_generation(True)
    _settle_catalog_refresh(window)
    _click_remove(window, "PDISK.MNG")
    output = tmp_path / "saved-folder"
    output.mkdir()
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *_a, **_k: str(output))
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a, **_k: main_window.QMessageBox.Yes)

    window.save_as_changes()
    _settle_catalog_refresh(window)

    assert not window.is_image_mode()
    assert set(_catalog_rows(window)) == {"PSONG.MNG"}
    assert _omitted_names(window, False) == {"PDISK.MNG"}
    assert all(Path(path).parent == output for path in window.pendingRegularCatalogOmissions)
    assert {path.name for path in output.iterdir()} == {"SONG.MID", "PSONG.MNG"}
    assert all(Path(path).parent == output for path in window.listedFileInfo)
    assert {path: path.read_bytes() for path in originals} == originals
    assert not window.delivery_errors

    # Omissions in this saved context are committed preferences, not changes
    # to discard when a later ordinary Save invalidates the undo snapshots.
    monkeypatch.setattr(window, "_prompt_for_title", lambda *_a, **_k: ("Saved song title", True))
    window.edit_via_dialog(window._find_regular_row_for_path(str(output / "SONG.MID")))
    write_catalogs = main_window.write_catalog_payloads
    errors = []
    if partial_save:
        def fail_catalogs(*_a, **_k):
            raise OSError("Catalog file is locked")
        monkeypatch.setattr(main_window, "write_catalog_payloads", fail_catalogs)
        monkeypatch.setattr(window, "_show_error_list", lambda *args, **_kwargs: errors.append(args))
    window.save_pending_changes()
    assert bool(errors) is partial_save
    assert window.editUndoAllAction.isEnabled() is partial_save
    window.undo_all_staged_changes()
    _settle_catalog_refresh(window)
    assert not window.editUndoAllAction.isEnabled()
    assert not window._pending_changes_to_discard()
    assert _omitted_names(window, False) == {"PDISK.MNG"}
    assert set(_catalog_rows(window)) == {"PSONG.MNG"}
    monkeypatch.setattr(main_window, "write_catalog_payloads", write_catalogs)
    window.save_pending_changes()
    assert not (output / "PDISK.MNG").exists()


@pytest.mark.parametrize("restore", ("drop", "regenerate"))
def test_restored_saved_omission_can_be_removed_and_undone_after_partial_save(
        window, monkeypatch, tmp_path, restore):
    _load_album(window, tmp_path, False, catalogs=False)
    _apply(window, "custom", "custom")
    window.toggle_yamaha_catalog_generation(True)
    _settle_catalog_refresh(window)
    _click_remove(window, "PDISK.MNG")
    output = tmp_path / "saved-folder"
    output.mkdir()
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *_a, **_k: str(output))
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a, **_k: main_window.QMessageBox.Yes)
    window.save_as_changes()
    catalog = output / "PDISK.MNG"

    if restore == "drop":
        catalog.write_bytes(_pdisk_bytes(""))
        _drop(window.table, catalog)
        _settle_catalog_refresh(window)
        assert "PDISK.MNG" in _catalog_rows(window)
        window.undo_last_staged_batch()
        _settle_catalog_refresh(window)
        assert _omitted_names(window, False) == {"PDISK.MNG"}
        assert window.loadedRegularCatalogOmissions == {str(catalog)}
        _drop(window.table, catalog)
    else:
        _apply(window, "mark_iv", "usb")
        window.save_pending_changes()
        assert catalog.exists()
        _apply(window, "custom", "custom")
    _settle_catalog_refresh(window)
    assert not _omitted_names(window, False)
    assert "PDISK.MNG" in _catalog_rows(window)
    window._clear_staging_history()

    _click_remove(window, "PDISK.MNG")
    monkeypatch.setattr(window, "_prompt_for_title", lambda *_a, **_k: ("Saved song title", True))
    window.edit_via_dialog(window._find_regular_row_for_path(str(output / "SONG.MID")))
    errors = []

    def fail_catalogs(*_a, **_k):
        raise OSError("Catalog file is locked")

    monkeypatch.setattr(main_window, "write_catalog_payloads", fail_catalogs)
    monkeypatch.setattr(window, "_show_error_list", lambda *args, **_kwargs: errors.append(args))
    window.save_pending_changes()
    assert errors and window.pendingYamahaCatalogPayloads
    window.undo_all_staged_changes()
    _settle_catalog_refresh(window)

    assert not _omitted_names(window, False)
    assert set(_catalog_rows(window)) == {"PDISK.MNG", "PSONG.MNG"}
    assert not window.editUndoAllAction.isEnabled()


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_save_as_image_context_keeps_omission_without_false_pending_changes(
        window, monkeypatch, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=False)
    _apply(window, "custom", "custom")
    window.toggle_yamaha_catalog_generation(True)
    _settle_catalog_refresh(window)
    _click_remove(window, "PDISK.MNG")
    output = tmp_path / "saved.img"
    monkeypatch.setattr(window, "_prompt_for_save_image_options",
                        lambda **_kwargs: (str(output), "img", DISK_FORMAT_BY_KEY["ibm.720"]))
    monkeypatch.setattr(window, "_image_output_with_album_subfolder", lambda path: path)
    monkeypatch.setattr(window, "_show_save_as_image_complete", lambda *_a, **_k: None)

    window.save_as_image()
    _settle_catalog_refresh(window)

    assert window.is_image_mode()
    assert Path(window.image_session.source_path) == output
    assert set(_catalog_rows(window)) == {"PSONG.MNG"}
    assert window.pendingImageCatalogOmissions == {"PDISK.MNG"}
    assert not window._has_pending_image_changes()
    assert {entry.path for entry in window.image_session.list_entries().entries} == {"SONG.MID", "PSONG.MNG"}
    assert {path: path.read_bytes() for path in originals} == originals
    assert not window.delivery_errors


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_mark_iv_restores_required_catalogs_and_blocks_their_removal(window, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, "enspire", "usb")
    _settle_catalog_refresh(window)
    _click_remove(window, "PDISK.MNG")
    _click_remove(window, "PSONG.MNG")
    assert not _catalog_rows(window)

    _apply(window, "mark_iv", "usb")
    _settle_catalog_refresh(window)

    assert set(_catalog_rows(window)) == {"PDISK.MNG", "PSONG.MNG"}
    assert not _omitted_names(window, image_mode)
    for filename in ("PDISK.MNG", "PSONG.MNG"):
        row = _catalog_rows(window)[filename]
        assert window.table.item(row, 0).text() == ""
        window.table.cellClicked.emit(row, 0)
        _settle_catalog_refresh(window)
        assert filename in _catalog_rows(window)
    names = _export(window, tmp_path / "output", image_mode)
    assert {"PDISK.MNG", "PSONG.MNG", "SONG.MID"} <= names
    assert {path: path.read_bytes() for path in originals} == originals


def test_declining_image_catalog_removal_preserves_rows_and_staged_state(window, monkeypatch, tmp_path):
    originals = _load_album(window, tmp_path, True, catalogs=True)
    _apply(window, "custom", "custom")
    _settle_catalog_refresh(window)
    confirmations = []

    def decline(**options):
        confirmations.append(options)
        return False

    monkeypatch.setattr(window, "_confirm_with_optional_skip", decline)
    window._clear_staging_history()
    signature = window._staged_signature()
    _click_remove(window, "PSONG.MNG")

    assert len(confirmations) == 1
    assert set(_catalog_rows(window)) == {"PDISK.MNG", "PSONG.MNG"}
    assert window._staged_signature() == signature
    assert not window._can_undo_staged_changes()
    assert not window.pendingImageCatalogOmissions
    assert not window.pendingImageDeletes
    assert {path: path.read_bytes() for path in originals} == originals


def test_image_catalog_removal_reaches_saved_image_without_recreation(window, tmp_path):
    originals = _load_album(window, tmp_path, True, catalogs=True)
    _apply(window, "custom", "custom")
    _settle_catalog_refresh(window)
    _click_remove(window, "PSONG.MNG")

    renames, deletes, additions, replacements, title_edits, _ = window._collect_image_operations()
    assert "PSONG.MNG" in deletes
    assert "PSONG.MNG" not in additions
    assert "PSONG.MNG" not in replacements
    outputs = window.image_session.export_to_images(
        str(tmp_path / "saved.img"), "img", DISK_FORMAT_BY_KEY["ibm.720"],
        renames=renames, deletes=deletes, additions=additions,
        replacements=replacements, title_edits=title_edits,
    )
    saved = FloppyImageSession.load(outputs[0])
    try:
        names = {entry.path for entry in saved.list_entries().entries}
        assert names == {"PDISK.MNG", "SONG.MID"}
    finally:
        saved.cleanup()
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("profile", ("custom", "enspire"))
def test_image_song_title_edits_use_embedded_midi_after_only_psong_is_removed(window, tmp_path, profile):
    originals = _load_album(window, tmp_path, True, catalogs=True)
    _apply(window, profile, "usb")
    _settle_catalog_refresh(window)
    _click_remove(window, "PSONG.MNG")
    assert set(_catalog_rows(window)) == {"PDISK.MNG"}

    assert window._stage_image_title_edit("SONG.MID", "Edited without PSONG") == "embedded_title"
    assert window.pendingImageTitleEdits["SONG.MID"] == "Edited without PSONG"
    assert "PSONG.MNG" not in window.pendingImageReplacements
    output = tmp_path / "output"
    names = _export(window, output, True)
    assert "PSONG.MNG" not in names
    assert ("PDISK.MNG" in names) is (profile != "enspire")
    song, = output.rglob("SONG.MID")
    assert main_window.extract_first_title_from_midi(song) == "Edited without PSONG"
    assert {path: path.read_bytes() for path in originals} == originals
