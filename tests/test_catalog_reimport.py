"""Explicitly restoring an omitted catalog must restore its delivery too."""

import pytest

from aps_midi_prep_tool_app import main_window
from test_catalog_removal import _click_remove, _omitted_names, confirm_image_removal
from test_catalog_table import _catalog_rows, _load_album, _settle_catalog_refresh
from test_prepared_image_delivery import _apply, window
from test_zip_drop import _drop


@pytest.mark.parametrize("filename", ("PDISK.MNG", "PSONG.MNG"))
@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_removed_catalog_drop_restores_visible_and_saved_catalog(
        window, tmp_path, monkeypatch, filename, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, "enspire", "usb")
    _settle_catalog_refresh(window)
    window.album_subfolder_checkbox.setChecked(False)
    window._clear_staging_history()

    _click_remove(window, filename)
    assert filename in _omitted_names(window, image_mode)
    assert filename not in _catalog_rows(window)

    _drop(window.table, tmp_path / "source" / filename)
    _settle_catalog_refresh(window)

    row = _catalog_rows(window)[filename]
    assert window.table.item(row, 4).text().startswith("Present")
    assert filename not in _omitted_names(window, image_mode)
    if image_mode:
        assert filename not in window.pendingImageDeletes
        assert filename not in window.pendingImageCatalogRemovals
        assert filename in window.pendingImageReplacements
        assert filename not in window.pendingImageAdditions
        _renames, deletes, additions, replacements, *_rest = window._collect_image_operations()
        assert filename not in deletes | additions.keys()
        assert filename in replacements
    else:
        assert str(tmp_path / "source" / filename) not in window.pendingRegularCatalogDeletes

    # Re-import is a single undoable operation, including its omission state.
    window.undo_last_staged_batch()
    _settle_catalog_refresh(window)
    assert filename not in _catalog_rows(window)
    assert filename in _omitted_names(window, image_mode)
    _drop(window.table, tmp_path / "source" / filename)
    _settle_catalog_refresh(window)

    output = tmp_path / "saved"
    output.mkdir()
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *_a, **_k: str(output))
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a, **_k: main_window.QMessageBox.Yes)
    window.save_as_changes()
    _settle_catalog_refresh(window)

    assert {path.name for path in output.iterdir()} == {"SONG.MID", "PDISK.MNG", "PSONG.MNG"}
    assert window.table.item(_catalog_rows(window)[filename], 4).text() == "Present"
    assert not _omitted_names(window, False)
    assert {path: path.read_bytes() for path in originals} == originals
    assert not window.delivery_errors


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
@pytest.mark.parametrize("partial_row", (False, True), ids=("before-row", "after-row"))
def test_failed_catalog_drop_retains_removal_and_undo_history(
        window, tmp_path, monkeypatch, image_mode, partial_row):
    _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, "enspire", "usb")
    _settle_catalog_refresh(window)
    _click_remove(window, "PSONG.MNG")
    signature = window._staged_signature()
    undo_count = len(window._staged_undo_stack)

    method = ("add_image_table_row" if image_mode else "add_table_row") if partial_row else (
        "_stage_image_addition_host_file" if image_mode else "add_table_row"
    )
    original_method = getattr(window, method)

    def fail(*args, **kwargs):
        if partial_row:
            original_method(*args, **kwargs)
        raise OSError("Catalog import failed")

    monkeypatch.setattr(window, method, fail)
    errors = []
    monkeypatch.setattr(window, "_show_error_list", lambda *args, **kwargs: errors.append(args))
    _drop(window.table, tmp_path / "source" / "PSONG.MNG")
    _settle_catalog_refresh(window)

    assert errors and "Catalog import failed" in str(errors)
    assert window._staged_signature() == signature
    assert len(window._staged_undo_stack) == undo_count
    assert "PSONG.MNG" not in _catalog_rows(window)
    assert _omitted_names(window, image_mode) == {"PSONG.MNG"}


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_cancelled_catalog_drop_retains_removal(window, tmp_path, monkeypatch, image_mode):
    _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, "enspire", "usb")
    _settle_catalog_refresh(window)
    _click_remove(window, "PSONG.MNG")
    signature = window._staged_signature()
    undo_count = len(window._staged_undo_stack)
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    disk = incoming / "PDISK.MNG"
    disk.write_bytes((tmp_path / "source" / "PDISK.MNG").read_bytes())
    prompts = []

    def cancel(**options):
        prompts.append(options)
        return "cancel", False

    monkeypatch.setattr(window, "_prompt_drop_filename_conflict", cancel)
    _drop(window.table, disk, tmp_path / "source" / "PSONG.MNG")
    _settle_catalog_refresh(window)

    assert len(prompts) == 1
    assert window._staged_signature() == signature
    assert len(window._staged_undo_stack) == undo_count
    assert "PSONG.MNG" not in _catalog_rows(window)
    assert _omitted_names(window, image_mode) == {"PSONG.MNG"}
