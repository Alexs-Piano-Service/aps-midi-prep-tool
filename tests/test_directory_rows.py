"""Directory rows stay below songs and describe automatic catalog saves."""

from pathlib import Path

import pytest
from PySide6.QtCore import QLocale, Qt
from PySide6.QtWidgets import QTableWidgetItem

from aps_midi_prep_tool_app import directory_rows, main_window
from aps_midi_prep_tool_app.drop_table_widget import DropTableWidget
from aps_midi_prep_tool_app.eseq_converter import (
    ESEQ_CONTAINER_CLAVINOVA_MDA, convert_midi_bytes_to_eseq_bytes,
)
from aps_midi_prep_tool_app.eseq_pianodir import (
    PIANODIR_HEADER, PianodirTrackEntry, build_pianodir_bytes, parse_music_dir,
)
from test_eseq_output_filtering import window, _load, _catalog_tracks
from test_save_as_overwrite import _song


@pytest.mark.parametrize("locale", ("C", "en_US", "de_DE"))
def test_song_sorting_retains_native_text_order(locale):
    original = QLocale()
    try:
        QLocale.setDefault(QLocale(locale))
        for first in ("A", "z", "a", "Ä", "a2", "a10"):
            for second in ("A", "z", "a", "Ä", "a2", "a10"):
                assert (directory_rows.FileTableItem(first) < directory_rows.FileTableItem(second)) == (
                    QTableWidgetItem(first) < QTableWidgetItem(second)
                )
    finally:
        QLocale.setDefault(original)


@pytest.mark.parametrize("locale", ("C", "en_US", "de_DE"))
@pytest.mark.parametrize("values", (
    ("A", "z", "a", "Ä", "a2", "a10"),
    (10, 2, -1, 2.5, 10.5),
), ids=("text", "numbers"))
def test_table_sorting_retains_native_order_with_directories_last(locale, values):
    original = QLocale()
    try:
        QLocale.setDefault(QLocale(locale))
        table = DropTableWidget(len(values) * 2, 1)
        native_items = []
        for index, value in enumerate(values):
            native = QTableWidgetItem()
            native.setData(Qt.DisplayRole, value)
            native_items.append(native)
            for offset, directory in enumerate((True, False)):
                item = directory_rows.FileTableItem()
                item.setData(Qt.DisplayRole, value)
                item.setData(directory_rows.DIRECTORY_ROW_ROLE, directory)
                table.setItem(index * 2 + offset, 0, item)

        for order in (Qt.AscendingOrder, Qt.DescendingOrder):
            expected = sorted(native_items, reverse=order == Qt.DescendingOrder)
            table.sortItems(0, order)
            assert [
                (table.item(row, 0).data(directory_rows.DIRECTORY_ROW_ROLE),
                 table.item(row, 0).data(Qt.DisplayRole))
                for row in range(table.rowCount())
            ] == [
                (directory, item.data(Qt.DisplayRole))
                for directory in (False, True) for item in expected
            ]
    finally:
        QLocale.setDefault(original)


@pytest.mark.parametrize("image_mode", (False, True), ids=("folder", "image"))
@pytest.mark.parametrize("clavinova, catalog_state", (
    (False, "missing"), (False, "present"), (False, "empty"), (True, "missing"),
), ids=("generate-pianodir", "update-pianodir", "populate-pianodir", "generate-musicdir"))
def test_eseq_directory_is_pinned_and_saved_without_clicking(
        window, tmp_path, monkeypatch, image_mode, catalog_state, clavinova):
    monkeypatch.setattr(directory_rows, "is_dark_theme", lambda: False)
    present = catalog_state != "missing"
    name = "SONG.MDA" if clavinova else "SONG.FIL"
    catalog_name = "MUSIC.DIR" if clavinova else "PIANODIR.FIL"
    options = {"container_variant": ESEQ_CONTAINER_CLAVINOVA_MDA} if clavinova else {}
    files = {name: convert_midi_bytes_to_eseq_bytes(_song("Original", 60), filename_hint=name, **options)}
    if present:
        song = tmp_path / name
        song.write_bytes(files[name])
        entries = [PianodirTrackEntry(name, str(song), "Original")]
        files[catalog_name] = PIANODIR_HEADER if catalog_state == "empty" else build_pianodir_bytes(entries)
    _load(window, tmp_path, files, "image_to_image" if image_mode else "folder")
    refresh = window._refresh_pianodir_row if image_mode else window._refresh_regular_pianodir_row

    if catalog_state == "present":
        song_row, = window._current_eseq_rows()
        source = window.table.item(song_row, 1).text()
        if image_mode:
            window._stage_image_title_edit(source, "Changed")
        else:
            window.pendingEdits[source] = "Changed"
        window.table.setItem(song_row, 4, window._make_title_item("Changed", title_mode="eseq", edited=True))
        refresh()

    directory_row = window._find_pianodir_row()
    assert directory_row == window.table.rowCount() - 1
    assert window.table.item(directory_row, 3).text() == catalog_name
    assert window.table.item(directory_row, 4).text() == (
        "Present - will refresh on save" if present else "Missing - will generate on save"
    )
    assert window._should_generate_pianodir()
    for column in range(window.table.columnCount()):
        assert window.table.item(directory_row, column).background().color().name() == (
            "#fff1b8" if clavinova else "#d9f2d9"
        )

    # Sorting and refreshing must preserve both the directory position and songs.
    for order in (Qt.AscendingOrder, Qt.DescendingOrder):
        window.table.sortItems(3, order)
        refresh()
        assert window._find_pianodir_row() == window.table.rowCount() - 1
        assert window.table.item(0, 3).text() == name

    monkeypatch.setattr(window, "_original_write_is_allowed", lambda: True)
    window.save_pending_changes()
    if image_mode:
        saved = Path(window.image_session.extract_file(catalog_name)).read_bytes()
    else:
        saved = (tmp_path / "source" / catalog_name).read_bytes()
    if clavinova:
        assert [entry["filename"] for entry in parse_music_dir(saved)] == [name]
    else:
        assert _catalog_tracks(saved) == [(name, "Changed" if catalog_state == "present" else "Original")]
    assert window._find_pianodir_row() == window.table.rowCount() - 1
    assert window.table.item(window._find_pianodir_row(), 4).text() == "Present"

    # Single clicks stay informational; double clicks open File Inspection.
    monkeypatch.setattr(main_window.QMessageBox, "information", lambda *a, **k: pytest.fail("Directory click opened a dialog"))
    inspected = []
    monkeypatch.setattr(window, "show_file_inspection_tool", lambda selected_row: inspected.append(selected_row))
    for column in (0, 3, 4):
        window.handle_cell_clicked(window._find_pianodir_row(), column)
        window.handle_cell_double_clicked(window._find_pianodir_row(), column)
    assert inspected == [window._find_pianodir_row()] * 2


def test_pin_directory_rows_preserves_song_order_selection_and_identity(window):
    table = window.table
    table.setSortingEnabled(False)
    names = ["PIANODIR.FIL", "Z.FIL", "PDISK.MNG", "A.FIL", "MUSIC.DIR", "PSONG.MNG"]
    table.setRowCount(len(names))
    for row, name in enumerate(names):
        for column in range(table.columnCount()):
            table.setItem(row, column, directory_rows.FileTableItem(name))
        directory_rows.style_directory_row(table, row)
    selected = table.item(3, 3)
    table.setCurrentItem(selected)
    table.selectRow(3)
    current = table.currentItem()

    directory_rows.pin_directory_rows(table)

    assert [table.item(row, 3).text() for row in range(table.rowCount())] == [
        "Z.FIL", "A.FIL", "PIANODIR.FIL", "PDISK.MNG", "MUSIC.DIR", "PSONG.MNG",
    ]
    assert table.currentItem() is current
    assert selected.isSelected()
    assert selected.row() == 1
    assert directory_rows.file_insertion_row(table, "NEW.FIL") == 2
