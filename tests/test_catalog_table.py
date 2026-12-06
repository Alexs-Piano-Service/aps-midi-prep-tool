"""Catalog status rows describe delivery without becoming input files."""

import pytest

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from aps_midi_prep_tool_app.catalog_table import (
    is_catalog_preview_row, is_yamaha_catalog_row,
)
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyImageSession, create_floppy_images_from_files,
)
from aps_midi_prep_tool_app.message_catalog import translate_text
from aps_midi_prep_tool_app.smart_pianosoft import parse_smart_pianosoft_song_catalog
from test_prepared_image_delivery import _apply, _song, window
from test_smart_pianosoft import _pdisk_bytes, _psong_bytes


def _load_album(window, tmp_path, image_mode, *, catalogs, song_title="Original title"):
    source = tmp_path / "source"
    source.mkdir()
    song = source / "SONG.MID"
    song.write_bytes(_song(song_title))
    paths = [song]
    if catalogs:
        disk = source / "PDISK.MNG"
        disk.write_bytes(_pdisk_bytes("Original album"))
        songs = source / "PSONG.MNG"
        songs.write_bytes(_psong_bytes([(song.name, song_title)]))
        paths.extend((disk, songs))
    if image_mode:
        image = tmp_path / "original.img"
        create_floppy_images_from_files(
            [(str(path), path.name) for path in paths], str(image), "img", DISK_FORMAT_BY_KEY["ibm.720"],
        )
        session = FloppyImageSession.load(image)
        window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
        paths.append(image)
    else:
        window._load_regular_files([str(path) for path in paths], "", prepare_destination=False)
    return {path: path.read_bytes() for path in paths}


def _catalog_rows(window):
    return {window.table.item(row, 3).text(): row for row in range(window.table.rowCount())
            if is_yamaha_catalog_row(window, row)}


def _settle_catalog_refresh(window):
    # Exercise the application's deferred update, including retries while an
    # automatic destination-preparation operation still owns the song rows.
    for _attempt in range(100):
        QApplication.processEvents()
        if not getattr(window, "_catalog_table_refresh_queued", False):
            return
        QTest.qWait(10)
    pytest.fail("The queued catalog presentation refresh did not finish")


def _assert_status(window, status, *, language="en", preview=False):
    rows = _catalog_rows(window)
    assert set(rows) == {"PDISK.MNG", "PSONG.MNG"}
    for row in rows.values():
        assert window.table.item(row, 6).text() == "DIR"
        title = window.table.item(row, 4)
        assert title.text() == translate_text(status, language)
        assert title.font().italic()
        assert title.data(window.TITLE_RAW_ROLE) == ""
        assert is_catalog_preview_row(window, row) is preview
        if preview:
            assert window.table.item(row, 1) is None
    return rows


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_existing_catalogs_show_italic_status_and_retranslate_live(window, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, "custom", "usb")
    window.toggle_yamaha_catalog_generation(False)
    _settle_catalog_refresh(window)
    _assert_status(window, "Present")

    _apply(window)
    song_row, song_path, *_ = next(window._preparation_song_rows())
    if image_mode:
        window._stage_image_title_edit(song_path, "Changed song")
    else:
        window.pendingEdits[song_path] = "Changed song"
        window.table.item(song_row, 4).setData(window.TITLE_RAW_ROLE, "Changed song")
    window.imagePianodirTitleEdit.setText("Changed album")
    window.imagePianodirTitleEdit.textEdited.emit("Changed album")
    signature = window._staged_signature()
    undo_count = len(window._staged_undo_stack)
    _settle_catalog_refresh(window)
    _assert_status(window, "Present - will refresh on save")
    assert window._staged_signature() == signature
    assert len(window._staged_undo_stack) == undo_count

    window._set_language("de")
    _settle_catalog_refresh(window)
    _assert_status(window, "Present - will refresh on save", language="de")
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_deferred_catalog_descriptors_never_become_title_edits_when_profiles_change(
        window, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=True)
    _apply(window, "custom", "usb")
    window.toggle_yamaha_catalog_generation(False)
    _settle_catalog_refresh(window)
    _assert_status(window, "Present")

    _apply(window, "mark_iii")
    window.imagePianodirTitleEdit.setText("Prepared album")
    window.imagePianodirTitleEdit.textEdited.emit("Prepared album")
    before_refresh = {name: window.table.item(row, 4).text()
                      for name, row in _catalog_rows(window).items()}
    _settle_catalog_refresh(window)
    after_refresh = {name: window.table.item(row, 4).text()
                     for name, row in _catalog_rows(window).items()}
    assert before_refresh != after_refresh
    assert "Present - will refresh on save" in after_refresh.values()

    for profile, medium in (("mark_iv", "usb"), ("enspire", "usb"),
                            ("mark_iii", "flashfloppy_img")):
        _apply(window, profile, medium)
        _settle_catalog_refresh(window)
        for edits in (window.pendingEdits, window.pendingImageTitleEdits,
                      window.pendingSmartPianoSoftTitleEdits):
            assert not any(path.upper().endswith(".MNG") for path in edits)
        assert all(window._row_raw_title(row) == "" for row in _catalog_rows(window).values())
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_translated_catalog_status_sorting_does_not_create_staged_changes(window, tmp_path, image_mode):
    _load_album(window, tmp_path, image_mode, catalogs=True, song_title="Song")
    _apply(window, "custom", "usb")
    window.toggle_yamaha_catalog_generation(False)
    _settle_catalog_refresh(window)
    window.table.setSortingEnabled(True)
    window.table.sortItems(4, Qt.AscendingOrder)
    window._clear_staging_history()
    before_order = [window.table.item(row, 3).text() for row in range(window.table.rowCount())]
    signature = window._staged_signature()

    window._set_language("de")
    _settle_catalog_refresh(window)

    after_order = [window.table.item(row, 3).text() for row in range(window.table.rowCount())]
    assert before_order == after_order == ["SONG.MID", "PDISK.MNG", "PSONG.MNG"]
    assert window._staged_signature() == signature
    assert not window._can_undo_staged_changes()
    _assert_status(window, "Present", language="de")


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
@pytest.mark.parametrize("catalogs", (False, True), ids=("planned", "existing"))
def test_catalogs_stay_below_songs_when_sorting_and_restoring(window, tmp_path, image_mode, catalogs):
    originals = _load_album(window, tmp_path, image_mode, catalogs=catalogs)
    _apply(window)
    _settle_catalog_refresh(window)
    snapshot = window._capture_staged_state()
    try:
        window._restore_staged_snapshot(snapshot)
    finally:
        snapshot["assets"].cleanup()
    _settle_catalog_refresh(window)
    window.table.setSortingEnabled(True)

    for column in (0, 2, 3, 4, 5, 6):
        for order in (Qt.DescendingOrder, Qt.AscendingOrder):
            window.table.sortItems(column, order)
            # Also exercise the header-driven sorting used by a mouse click.
            window.table.horizontalHeader().setSortIndicator(column, order)
            assert window.table.item(0, 3).text() == "SONG.MID"
            assert set(_catalog_rows(window).values()) == {1, 2}
            for row in _catalog_rows(window).values():
                assert is_catalog_preview_row(window, row) is not catalogs
                if not catalogs:
                    assert window.table.item(row, 1) is None

    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_missing_catalog_previews_follow_generation_and_undo_without_creating_sources(
        window, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=False)
    _apply(window)
    original_inputs = set(window.imageEntriesByPath if image_mode else window.listedFileInfo)
    pending_additions = dict(window.pendingImageAdditions)
    pending_replacements = dict(window.pendingImageReplacements)
    pending_catalogs = dict(window.pendingYamahaCatalogPayloads)

    window._clear_staging_history()
    signature = window._staged_signature()
    _settle_catalog_refresh(window)
    _assert_status(window, "Missing - will generate on save", preview=True)
    assert window._staged_signature() == signature
    assert not window._can_undo_staged_changes()
    assert len(tuple(window._preparation_song_rows())) == 1
    if not image_mode:
        assert len(tuple(window._regular_file_rows())) == 1
    assert set(window.imageEntriesByPath if image_mode else window.listedFileInfo) == original_inputs
    assert window.pendingImageAdditions == pending_additions
    assert window.pendingImageReplacements == pending_replacements
    assert window.pendingYamahaCatalogPayloads == pending_catalogs

    window._clear_staging_history()
    window.toggle_yamaha_catalog_generation(False)
    _settle_catalog_refresh(window)
    assert not _catalog_rows(window)
    window.undo_last_staged_batch()
    _settle_catalog_refresh(window)
    _assert_status(window, "Missing - will generate on save", preview=True)
    assert set(window.imageEntriesByPath if image_mode else window.listedFileInfo) == original_inputs
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_catalog_refresh_waits_for_operations_retaining_source_rows(window, tmp_path, image_mode):
    _load_album(window, tmp_path, image_mode, catalogs=False)
    with window.table.retain_zip_imports():
        _apply(window)
        assert window._catalog_table_refresh_queued
        row_count = window.table.rowCount()
        QApplication.processEvents()
        QTest.qWait(35)
        assert window._catalog_table_refresh_queued
        assert window.table.rowCount() == row_count
        assert not _catalog_rows(window)
    _settle_catalog_refresh(window)
    _assert_status(window, "Missing - will generate on save", preview=True)


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
def test_save_as_with_generated_previews_writes_real_catalogs_without_touching_sources(
        window, tmp_path, image_mode):
    originals = _load_album(window, tmp_path, image_mode, catalogs=False)
    _apply(window)
    _settle_catalog_refresh(window)
    _assert_status(window, "Missing - will generate on save", preview=True)
    output = tmp_path / "output"
    if image_mode:
        window._export_image_session_files_to_folder(str(output))
    else:
        errors, *_ = window._export_regular_files_to_folder(str(output))
        assert not errors
    catalogs = list(output.rglob("PSONG.MNG"))
    assert len(catalogs) == 1
    assert catalogs[0].with_name("PDISK.MNG").is_file()
    song, = parse_smart_pianosoft_song_catalog(catalogs[0].read_bytes())
    assert song.title == "Original title"
    assert catalogs[0].with_name(song.filename).is_file()
    assert not list((tmp_path / "source").glob("*.MNG"))
    assert {path: path.read_bytes() for path in originals} == originals
    assert not window.delivery_errors
