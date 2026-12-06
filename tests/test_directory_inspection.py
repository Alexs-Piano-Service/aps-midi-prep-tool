"""Directory rows open the selected source or generated preview in inspection."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app.catalog_inspection import inspect_catalog, song_fields
from aps_midi_prep_tool_app.eseq_converter import ESEQ_CONTAINER_CLAVINOVA_MDA, convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import (
    CLAVINOVA_MUSICDIR_HEADER_SIZE, CLAVINOVA_MUSICDIR_RECORD_SIZE,
    PianodirTrackEntry, build_music_dir_bytes, build_pianodir_bytes,
)
from test_catalog_inspection import application, inspection_dialog
from test_catalog_table import _load_album, _settle_catalog_refresh
from test_eseq_output_filtering import window, _load
from test_prepared_image_delivery import _apply
from test_save_as_overwrite import _song


@pytest.mark.parametrize("image_mode", [False, True], ids=["folder", "image"])
@pytest.mark.parametrize("present", [False, True], ids=["planned", "existing"])
@pytest.mark.parametrize("name", ["PIANODIR.FIL", "MUSIC.DIR", "PDISK.MNG", "PSONG.MNG"])
def test_directory_double_click_selects_catalog_without_changing_sources(
        window, inspection_dialog, tmp_path, image_mode, present, name):
    if name.endswith(".MNG"):
        originals = _load_album(window, tmp_path, image_mode, catalogs=present)
        _apply(window)
        _settle_catalog_refresh(window)
    else:
        musicdir = name == "MUSIC.DIR"
        song_name = "SONG.MDA" if musicdir else "SONG.FIL"
        options = {"container_variant": ESEQ_CONTAINER_CLAVINOVA_MDA} if musicdir else {}
        song = tmp_path / song_name
        song.write_bytes(convert_midi_bytes_to_eseq_bytes(_song("Original", 60), filename_hint=song_name, **options))
        files = {song_name: song.read_bytes()}
        if present:
            builder = build_music_dir_bytes if musicdir else build_pianodir_bytes
            files[name] = builder([PianodirTrackEntry(song_name, str(song), "Original")])
        originals = _load(window, tmp_path, files, "image_to_image" if image_mode else "folder")
    row = next(row for row in range(window.table.rowCount()) if window.table.item(row, 3).text() == name)
    signature = window._staged_signature()

    window.table.cellDoubleClicked.emit(row, 3)

    dialog = window.fileInspectionDialog
    try:
        assert dialog._current_item()["row"] == row
        assert dialog._current_item()["display_name"] == name
        assert dialog.inspection_stack.currentWidget() is dialog.catalog_view
        assert dialog.catalog_view.inspection.kind == name
        assert not dialog.play_button.isEnabled()
        assert not dialog.render_song_button.isEnabled()
        if not present:
            assert dialog._current_item()["preview"]
            assert "will generate on save" in dialog.catalog_view.description.text()
            assert not dialog.catalog_view.apply_button.isEnabled()
        material = Path(dialog._current_item()["path"])
        original_material = material.read_bytes()
        dialog._refresh_inspection_items()
        assert Path(dialog._current_item()["path"]) == material
        assert dialog.catalog_view.inspection.raw == original_material
        if name != "PDISK.MNG":
            assert len(dialog.catalog_view.inspection.songs) == 1
        assert window._staged_signature() == signature
        assert {path: path.read_bytes() for path in originals} == originals
        if not present:
            assert not (tmp_path / "source" / name).exists()
        assert all(item.get("kind") != "catalog" for item in window._inspection_items())
    finally:
        dialog.close()


def test_musicdir_inspection_preserves_slot_order_raw_bytes_and_record_offsets(tmp_path):
    song = tmp_path / "SONG.MDA"
    song.write_bytes(convert_midi_bytes_to_eseq_bytes(
        _song("Original", 60), filename_hint=song.name, container_variant=ESEQ_CONTAINER_CLAVINOVA_MDA,
    ))
    raw = bytearray(build_music_dir_bytes([
        PianodirTrackEntry("FIRST.MDA", str(song), ""),
        PianodirTrackEntry("SECOND.MDA", str(song), ""),
    ]))
    raw[0x60:0x62] = b"\x01\x00"
    raw.extend(b"\r\n\x80opaque tail")

    inspected = inspect_catalog(raw)

    assert inspected.raw == raw
    assert not inspected.normalized_line_endings
    assert [song.filename for song in inspected.songs] == ["SECOND.MDA", "FIRST.MDA"]
    assert song_fields(inspected.songs[0])[0].offset == CLAVINOVA_MUSICDIR_HEADER_SIZE + CLAVINOVA_MUSICDIR_RECORD_SIZE
    assert song_fields(inspected.songs[1])[0].offset == CLAVINOVA_MUSICDIR_HEADER_SIZE
    raw[0x60] = 2
    with pytest.raises(ValueError, match="track index outside"):
        inspect_catalog(raw)
