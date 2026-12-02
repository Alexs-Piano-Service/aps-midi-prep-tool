"""Descriptive names retire incompatible catalogs only after explicit consent."""
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.helpers import file_batch
from aps_midi_prep_tool_app.floppy_image import DISK_FORMAT_BY_KEY, FloppyImageSession, create_floppy_images_from_files
from aps_midi_prep_tool_app.yamaha_catalog_delivery import regular_catalog_payloads, image_catalog_payloads
from test_prepared_image_delivery import window, _apply, _song, _title
from test_catalog_table import _catalog_rows, _settle_catalog_refresh
from test_smart_pianosoft import _psong_bytes, _pdisk_bytes


@pytest.fixture
def album(window, tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    _apply(window, 'custom', 'custom')
    window.toggle_yamaha_catalog_generation(True)
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'SONG.MID').write_bytes(_song('Embedded title'))
    (source / 'PSONG.MNG').write_bytes(_psong_bytes([('SONG.MID', 'Moon River')]))
    (source / 'PDISK.MNG').write_bytes(_pdisk_bytes('Album'))
    original = {path: path.read_bytes() for path in source.iterdir()}
    window._load_regular_files([str(path) for path in original], '', prepare_destination=False)
    window.settings.setValue(window.SETTING_SKIP_LONG_FILENAME_PROMPT, True)
    monkeypatch.setattr(main_window.QMessageBox, 'question', lambda *_a, **_k: main_window.QMessageBox.Yes)
    errors = []
    monkeypatch.setattr(window, '_show_error_list', lambda *a, **k: errors.append((a, k)))
    window.catalog_test_errors = errors
    return source, original


def _assert_originals(original):
    assert {path: path.read_bytes() for path in original} == original


def test_declining_catalog_removal_keeps_names_catalogs_and_settings(window, album, monkeypatch):
    source, original = album
    monkeypatch.setattr(main_window.QMessageBox, 'question', lambda *_a, **_k: main_window.QMessageBox.No)
    window.create_long_midi_filenames()
    assert not window.pendingRegularRenames
    assert not window.pendingRegularCatalogDeletes
    assert window.table.rowCount() == 3
    _assert_originals(original)


def test_long_names_stage_catalog_removal_and_save_together(window, album):
    source, original = album
    window.create_long_midi_filenames()
    assert window.pendingRegularRenames[str(source / 'SONG.MID')] == '01 - Moon River.mid'
    assert set(window.pendingRegularCatalogDeletes) == {str(source / name) for name in ('PSONG.MNG', 'PDISK.MNG')}
    assert regular_catalog_payloads(window) == {}
    _assert_originals(original)
    window.save_pending_changes()
    assert not window.catalog_test_errors
    assert (source / '01 - Moon River.mid').read_bytes() == original[source / 'SONG.MID']
    assert not any(path.exists() for path in original)
    assert not window.pendingRegularCatalogDeletes
    assert not window.pendingRegularRenames


def test_save_as_omits_catalogs_and_keeps_original_album(window, album, monkeypatch, tmp_path):
    source, original = album
    window.create_long_midi_filenames()
    output = tmp_path / 'export'
    monkeypatch.setattr(main_window.QFileDialog, 'getExistingDirectory', lambda *_a, **_k: str(output))
    window.save_as_changes()
    assert not window.catalog_test_errors
    assert list(output.rglob('01 - Moon River.mid'))
    assert not list(output.rglob('*.MNG'))
    _assert_originals(original)
    assert not window.pendingRegularCatalogDeletes


def test_undo_restores_names_and_catalog_removal_as_one_action(window, album):
    source, original = album
    window.create_long_midi_filenames()
    window.undo_last_staged_batch()
    assert not window.pendingRegularRenames
    assert not window.pendingRegularCatalogDeletes
    assert window.table.rowCount() == 3
    assert regular_catalog_payloads(window)
    _assert_originals(original)


def test_catalog_changed_after_confirmation_prevents_rename_and_deletion(window, album):
    source, original = album
    window.create_long_midi_filenames()
    changed = source / 'PSONG.MNG'
    changed.write_bytes(original[changed] + b'changed elsewhere')
    window.save_pending_changes()
    assert window.catalog_test_errors
    assert changed.read_bytes().endswith(b'changed elsewhere')
    assert (source / 'SONG.MID').read_bytes() == original[source / 'SONG.MID']
    assert (source / 'PDISK.MNG').read_bytes() == original[source / 'PDISK.MNG']
    assert not (source / '01 - Moon River.mid').exists()
    assert window.pendingRegularCatalogDeletes


def test_failed_catalog_retirement_rolls_back_renames_and_keeps_edits(window, album, monkeypatch):
    source, original = album
    window.create_long_midi_filenames()
    rename = file_batch.os.rename
    def fail_catalog(path, target):
        if Path(path).name.upper() == 'PSONG.MNG':
            raise OSError('catalog locked')
        return rename(path, target)
    monkeypatch.setattr(file_batch.os, 'rename', fail_catalog)
    window.save_pending_changes()
    assert window.catalog_test_errors
    _assert_originals(original)
    assert not (source / '01 - Moon River.mid').exists()
    assert window.pendingRegularRenames
    assert window.pendingRegularCatalogDeletes


@pytest.mark.parametrize('backups', [False, True])
@pytest.mark.parametrize('edit_after_save', [False, True])
@pytest.mark.parametrize('omit_catalog_first', [False, True])
def test_undo_all_after_partial_save_cancels_catalog_retirement(
        window, album, monkeypatch, backups, edit_after_save, omit_catalog_first):
    source, original = album
    song = source / 'SONG.MID'
    window.backup_checkbox.setChecked(backups)
    if omit_catalog_first:
        window.handle_cell_clicked(window._find_regular_row_for_path(str(source / 'PSONG.MNG')), 0)
        assert window.pendingRegularCatalogOmissions
    monkeypatch.setattr(window, '_prompt_for_title', lambda *_a, **_k: ('Saved title', True))
    window.edit_via_dialog(window._find_regular_row_for_path(str(song)))
    window.create_long_midi_filenames()
    collision = source / window.pendingRegularRenames[str(song)]
    collision.write_bytes(b'Unrelated file created after staging the rename')
    collision_bytes = collision.read_bytes()

    window.save_pending_changes()

    assert window.catalog_test_errors
    assert _title(song) == 'Saved title'
    saved_song = song.read_bytes()
    assert not window.pendingEdits
    assert window.pendingRegularRenames and window.pendingRegularCatalogDeletes
    assert window.editUndoAllAction.isEnabled()
    if edit_after_save:
        monkeypatch.setattr(window, '_prompt_for_title', lambda *_a, **_k: ('Unfinished title', True))
        window.edit_via_dialog(window._find_regular_row_for_path(str(song)))
    window.editUndoAllAction.trigger()
    _settle_catalog_refresh(window)

    assert not window.pendingRegularCatalogDeletes
    assert not window.pendingRegularCatalogOmissions
    assert not window.pendingYamahaCatalogPayloads
    assert not window.pendingRegularRenames
    assert not window.pendingEdits
    assert not window.editUndoAction.isEnabled()
    assert not window.editUndoAllAction.isEnabled()
    assert not window._pending_changes_to_discard()
    assert window._row_raw_title(window._find_regular_row_for_path(str(song))) == 'Saved title'
    for name in ('PSONG.MNG', 'PDISK.MNG'):
        row = _catalog_rows(window)[name]
        assert window.table.item(row, 1).text() == str(source / name)
        assert window.table.item(row, 4).text() == 'Present'

    window.catalog_test_errors.clear()
    window.save_pending_changes()

    assert not window.catalog_test_errors
    assert song.read_bytes() == saved_song
    assert collision.read_bytes() == collision_bytes
    for name in ('PSONG.MNG', 'PDISK.MNG'):
        assert (source / name).read_bytes() == original[source / name]


@pytest.mark.parametrize('backups', [False, True])
def test_undo_all_discards_failed_catalog_update_after_song_title_commits(
        window, album, monkeypatch, backups):
    source, original = album
    song = source / 'SONG.MID'
    window.backup_checkbox.setChecked(backups)
    monkeypatch.setattr(window, '_prompt_for_title', lambda *_a, **_k: ('Saved title', True))
    window.edit_via_dialog(window._find_regular_row_for_path(str(song)))
    window.imagePianodirTitleEdit.setText('Unfinished album title')
    write_catalogs = main_window.write_catalog_payloads

    def fail_catalogs(*_a, **_k):
        raise OSError('Catalog files are locked')

    monkeypatch.setattr(main_window, 'write_catalog_payloads', fail_catalogs)
    window.save_pending_changes()
    assert window.catalog_test_errors
    assert window.pendingYamahaCatalogPayloads
    assert _title(song) == 'Saved title'
    assert window.editUndoAllAction.isEnabled()
    assert 'catalog' in window.editReviewChangesAction.toolTip().lower()
    saved_song = song.read_bytes()

    window.editUndoAllAction.trigger()
    _settle_catalog_refresh(window)

    assert not window.pendingYamahaCatalogPayloads
    assert not window._pending_changes_to_discard()
    assert not window.editUndoAllAction.isEnabled()
    assert window.imagePianodirTitleEdit.text() == 'Album'
    for row in _catalog_rows(window).values():
        assert window.table.item(row, 4).text() == 'Present'
    monkeypatch.setattr(main_window, 'write_catalog_payloads', write_catalogs)
    window.catalog_test_errors.clear()
    window.save_pending_changes()
    assert not window.catalog_test_errors
    assert song.read_bytes() == saved_song
    for name in ('PSONG.MNG', 'PDISK.MNG'):
        assert (source / name).read_bytes() == original[source / name]


def test_partial_save_undo_all_restores_only_catalogs_still_on_disk(window, album, monkeypatch):
    source, original = album
    song = source / 'SONG.MID'
    monkeypatch.setattr(window, '_prompt_for_title', lambda *_a, **_k: ('Saved title', True))
    window.edit_via_dialog(window._find_regular_row_for_path(str(song)))
    window.create_long_midi_filenames()
    (source / window.pendingRegularRenames[str(song)]).write_bytes(b'Collision')
    window.save_pending_changes()
    assert window.catalog_test_errors
    (source / 'PDISK.MNG').unlink()

    window.editUndoAllAction.trigger()
    _settle_catalog_refresh(window)

    assert set(_catalog_rows(window)) == {'PSONG.MNG'}
    assert not window.pendingRegularCatalogDeletes
    window.catalog_test_errors.clear()
    window.save_pending_changes()
    assert not window.catalog_test_errors
    assert not (source / 'PDISK.MNG').exists()
    assert (source / 'PSONG.MNG').read_bytes() == original[source / 'PSONG.MNG']


def test_required_catalog_profile_cancels_pending_removal(window, album):
    source, original = album
    window.create_long_midi_filenames()
    _apply(window, 'mark_iii', 'original')
    assert not window.pendingRegularCatalogDeletes
    assert regular_catalog_payloads(window)
    window.save_pending_changes()
    assert not window.catalog_test_errors
    assert (source / 'PDISK.MNG').exists()
    assert (source / 'PSONG.MNG').exists()


def test_image_names_remove_catalogs_only_in_saved_output(window, album, tmp_path):
    source, original = album
    image = create_floppy_images_from_files([(str(path), path.name) for path in original], str(tmp_path / 'album.img'), 'img', DISK_FORMAT_BY_KEY['ibm.720'])[0]
    before = Path(image).read_bytes()
    session = FloppyImageSession.load(image)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window.create_long_midi_filenames()
    assert {'PSONG.MNG', 'PDISK.MNG'} <= window.pendingImageDeletes
    assert image_catalog_payloads(window) == {}
    output = tmp_path / 'image-export'
    window._export_image_session_files_to_folder(str(output))
    assert (output / '01 - Moon River.mid').exists()
    assert not list(output.rglob('*.MNG'))
    assert Path(image).read_bytes() == before
    window.undo_last_staged_batch()
    assert not window.pendingImageDeletes
    assert image_catalog_payloads(window)


@pytest.mark.parametrize('accept', [False, True])
def test_naming_prompt_remembers_skip_only_after_yes(window, tmp_path, monkeypatch, accept):
    path = tmp_path / 'SONG.MID'
    path.write_bytes(_song('Moon River'))
    window._load_regular_files([str(path)], '', prepare_destination=False)
    dialogs = []
    def execute(dialog, **_kwargs):
        dialogs.append(dialog.windowTitle())
        assert dialog.checkBox() is not None
        dialog.checkBox().setChecked(True)
        return main_window.QMessageBox.Yes if accept else main_window.QMessageBox.No
    monkeypatch.setattr(window, '_exec_child_dialog', execute)
    window.create_long_midi_filenames()
    assert window.settings.value(window.SETTING_SKIP_LONG_FILENAME_PROMPT, False, type=bool) is accept
    assert bool(window.pendingRegularRenames) is accept
    window.create_long_midi_filenames()
    assert len(dialogs) == (1 if accept else 2)
    window.reset_hidden_dialog_settings()
    assert not window.settings.value(window.SETTING_SKIP_LONG_FILENAME_PROMPT, False, type=bool)


def test_unlisted_lowercase_catalogs_still_require_confirmation(window, album, monkeypatch):
    source, original = album
    for name in ('PDISK.MNG', 'PSONG.MNG'):
        temporary = source / (name + '.temporary')
        (source / name).rename(temporary)
        temporary.rename(source / name.lower())
    window._load_regular_files([str(source / 'SONG.MID')], '', prepare_destination=False)
    prompts = []
    monkeypatch.setattr(main_window.QMessageBox, 'question',
                        lambda *args: prompts.append(args[2]) or main_window.QMessageBox.Yes)
    window.create_long_midi_filenames()
    assert len(prompts) == 1
    assert {Path(path).name for path in window.pendingRegularCatalogDeletes} == {'pdisk.mng', 'psong.mng'}
    window.save_pending_changes()
    assert not window.catalog_test_errors
    assert not (source / 'pdisk.mng').exists()
    assert not (source / 'psong.mng').exists()


def test_repeated_naming_does_not_reapprove_changed_catalog(window, album, monkeypatch):
    source, original = album
    window.create_long_midi_filenames()
    expected = dict(window.pendingRegularCatalogDeletes)
    (source / 'PDISK.MNG').write_bytes(b'changed after approval')
    monkeypatch.setattr(main_window.QMessageBox, 'question', lambda *_a, **_k: pytest.fail('unexpected reapproval'))
    window.create_long_midi_filenames()
    assert window.pendingRegularCatalogDeletes == expected
    window.save_pending_changes()
    assert window.catalog_test_errors
    assert (source / 'SONG.MID').exists()
    assert (source / 'PDISK.MNG').read_bytes() == b'changed after approval'


def test_catalog_free_export_rejects_existing_destination_catalog(window, album, tmp_path):
    source, original = album
    window.create_long_midi_filenames()
    output = tmp_path / 'export'
    output.mkdir()
    stale = output / 'psong.mng'
    stale.write_bytes(b'existing catalog')
    errors, *_ = window._export_regular_files_to_folder(str(output))
    assert errors
    assert list(output.iterdir()) == [stale]
    assert stale.read_bytes() == b'existing catalog'
    _assert_originals(original)


def test_direct_long_rename_uses_catalog_confirmation(window, album, monkeypatch):
    source, original = album
    monkeypatch.setattr(window, '_prompt_for_image_filename', lambda *_a, **_k: ('Descriptive name.mid', True))
    row = window._find_regular_row_for_path(str(source / 'SONG.MID'))
    window.edit_regular_filename(row)
    assert window.pendingRegularRenames[str(source / 'SONG.MID')] == 'Descriptive name.mid'
    assert window.pendingRegularCatalogDeletes
    window.save_pending_changes()
    assert not window.catalog_test_errors
    assert (source / 'Descriptive name.mid').read_bytes() == original[source / 'SONG.MID']
    assert not (source / 'PSONG.MNG').exists()


@pytest.mark.parametrize('accept', [False, True])
def test_direct_image_long_rename_confirms_catalog_removal(window, album, tmp_path, monkeypatch, accept):
    source, original = album
    image = create_floppy_images_from_files([(str(path), path.name) for path in original],
        str(tmp_path / 'album.img'), 'img', DISK_FORMAT_BY_KEY['ibm.720'])[0]
    before = Path(image).read_bytes()
    session = FloppyImageSession.load(image)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    monkeypatch.setattr(window, '_prompt_for_image_filename', lambda *_a, **_k: ('Long song name.mid', True))
    monkeypatch.setattr(main_window.QMessageBox, 'question', lambda *_a, **_k:
                        main_window.QMessageBox.Yes if accept else main_window.QMessageBox.No)
    row = next(row for row in range(window.table.rowCount()) if window.table.item(row, 1).text() == 'SONG.MID')
    window.edit_image_filename(row)
    assert bool(window.pendingImageDeletes) is accept
    assert bool(window.pendingImageRenames) is accept
    if accept:
        renames, deletes, additions, replacements, titles, _ = window._collect_image_operations()
        saved = window.image_session.create_modified_image(renames=renames, deletes=deletes,
            additions=additions, replacements=replacements, title_edits=titles)
        result = FloppyImageSession.load(saved)
        try:
            names = {entry.path for entry in result.list_entries().entries}
            assert 'Long song name.mid' in names
            assert not {'PSONG.MNG', 'PDISK.MNG'} & names
        finally:
            result.cleanup()
    assert Path(image).read_bytes() == before


def test_image_title_edits_survive_removing_their_catalog(window, album, tmp_path):
    source, original = album
    image = create_floppy_images_from_files([(str(path), path.name) for path in original],
        str(tmp_path / 'album.img'), 'img', DISK_FORMAT_BY_KEY['ibm.720'])[0]
    session = FloppyImageSession.load(image)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window._stage_image_title_edit('SONG.MID', 'Edited catalog title')
    window.create_long_midi_filenames()
    assert window.pendingImageTitleEdits['SONG.MID'] == 'Edited catalog title'
    assert window._stage_image_title_edit('SONG.MID', 'Final title') == 'embedded_title'
    output = tmp_path / 'export'
    window._export_image_session_files_to_folder(str(output))
    midi = next(output.glob('*.mid'))
    assert main_window.extract_first_title_from_midi(midi) == 'Final title'
    _, deletes, _, replacements, titles, _ = window._collect_image_operations()
    assert 'PSONG.MNG' in deletes
    assert 'PSONG.MNG' not in replacements
    assert titles['SONG.MID'] == 'Final title'
