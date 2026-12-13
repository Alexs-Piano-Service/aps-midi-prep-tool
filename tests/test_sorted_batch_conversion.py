"""Batch conversions keep each performance paired with its current title."""

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.eseq_converter import parse_eseq_bytes
from test_eseq_output_filtering import _catalog_tracks, _export, _load
from test_save_as_overwrite import _midi, _performance, _song, _stage_title, _title, window
from test_smart_pianosoft import _pdisk_bytes, _psong_bytes


@pytest.mark.parametrize("route", ["folder", "image_to_folder"])
def test_filename_sort_keeps_eseq_titles_with_their_songs(window, tmp_path, route, monkeypatch):
    # Converting the first name to DOS 8.3 moves it past the second name in a
    # live sorted table. Check both the table and the exported playback list.
    files = {"A 1.mid": _song("First", 60), "A2.mid": _song("Second", 67)}
    _load(window, tmp_path, files, route)
    window.table.setSortingEnabled(True)
    window.table.sortItems(3, Qt.AscendingOrder)

    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_args: main_window.QMessageBox.Yes)
    window.convert_all_midi_to_eseq()

    assert not window._test_errors
    rows = window._current_eseq_rows()
    assert len(rows) == 2
    assert {Path(window.table.item(row, 1).text()).name.lower(): window._row_raw_title(row).strip()
            for row in rows} == {"a 1.mid": "First", "a2.mid": "Second"}
    assert not window.table.isSortingEnabled()
    displayed = [(window.table.item(row, 3).text(), window._row_raw_title(row).strip()) for row in rows]
    assert displayed == [("A_1.FIL", "First"), ("A2.FIL", "Second")]
    output = _export(window, tmp_path, route)
    assert _catalog_tracks(output["PIANODIR.FIL"]) == displayed
    for (name, title), note in zip(displayed, (60, 67)):
        song = parse_eseq_bytes(output[name])
        assert song.title == title
        assert {raw[1] for _, _, raw in song.events if raw[0] & 0xF0 == 0x90} == {note}


@pytest.mark.parametrize("route", ["folder", "image_to_folder"])
def test_declined_conversion_restores_midi_sorting(window, tmp_path, monkeypatch, route):
    files = {"A 1.mid": _song("First", 60), "A2.mid": _song("Second", 67)}
    _load(window, tmp_path, files, route)
    window.table.setSortingEnabled(True)
    window.table.sortItems(3, Qt.DescendingOrder)
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_args: main_window.QMessageBox.No)

    window.convert_all_midi_to_eseq()

    assert window.table.isSortingEnabled()
    assert window.table.horizontalHeader().sortIndicatorSection() == 3
    assert window.table.horizontalHeader().sortIndicatorOrder() == Qt.DescendingOrder
    assert [window._row_raw_title(row) for row in range(2)] == ["Second", "First"]


def test_type0_saves_the_pending_title_and_original_performance(window, tmp_path, monkeypatch):
    files = {"A.mid": _song("First", 60), "B.mid": _song("Second", 67)}
    first, second = _load(window, tmp_path, files, "folder")
    _stage_title(window, first, monkeypatch, title="Updated")
    window.table.setSortingEnabled(True)
    window.table.sortItems(4, Qt.DescendingOrder)
    window.backup_checkbox.setChecked(False)
    monkeypatch.setattr(window, "_confirm_type0_conversion", lambda *args, **kwargs: False)

    window.convert_all_to_type0()

    assert not window._test_errors
    assert window.table.isSortingEnabled()
    assert window.table.horizontalHeader().sortIndicatorOrder() == Qt.DescendingOrder
    assert not window.pendingEdits
    assert _title(Path(window._regular_source_material_path(str(first))).read_bytes()) == "Updated"
    assert first.read_bytes() == files[first.name]
    window.save_pending_changes()
    assert not window._test_errors
    for path, title in ((first, "Updated"), (second, "Second")):
        saved = path.read_bytes()
        assert _midi(saved).type == 0
        assert _title(saved) == title
        assert _performance(saved) == _performance(files[path.name])


def test_type0_failed_title_write_keeps_edit_and_converts_other_songs(window, tmp_path, monkeypatch):
    files = {"A.mid": _song("First", 60), "B.mid": _song("Second", 67)}
    first, second = _load(window, tmp_path, files, "folder")
    _stage_title(window, first, monkeypatch, title="Updated")
    monkeypatch.setattr(window, "_confirm_type0_conversion", lambda *args, **kwargs: False)
    monkeypatch.setattr(main_window, "update_midi_title_to_path", lambda *_args: "title write failed")

    window.convert_all_to_type0()

    assert not window.table.isSortingEnabled()
    assert window.pendingEdits == {str(first): "Updated"}
    assert set(window.pendingRegularConversions) == {str(second)}
    assert "A.mid: title write failed" in str(window._test_errors)
    assert first.read_bytes() == files[first.name]


def test_type0_title_edit_survives_subsequent_eseq_conversion(window, tmp_path, monkeypatch):
    files = {
        "FIRST.MID": _song("First", 60),
        "PDISK.MNG": _pdisk_bytes("Album"),
        "PSONG.MNG": _psong_bytes([("FIRST.MID", "Old catalog title")]),
    }
    originals = _load(window, tmp_path, files, "folder")
    _stage_title(window, tmp_path / "source" / "FIRST.MID", monkeypatch, title="Updated")
    monkeypatch.setattr(window, "_confirm_type0_conversion", lambda *args, **kwargs: False)

    window.convert_all_to_type0()
    window._convert_all_regular_rows("midi", "eseq", confirm=False)
    output = _export(window, tmp_path, "folder")

    assert not window._test_errors
    assert parse_eseq_bytes(output["FIRST.FIL"]).title == "Updated"
    assert _catalog_tracks(output["PIANODIR.FIL"]) == [("FIRST.FIL", "Updated")]
    assert {path: path.read_bytes() for path in originals} == originals
