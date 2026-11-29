"""Mark III MIDI exports retain album titles and the current catalog number."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import (
    PianodirMetadata, PianodirTrackEntry, build_pianodir_bytes,
)
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyImageSession, create_floppy_images_from_files,
)
from aps_midi_prep_tool_app.smart_pianosoft import (
    parse_smart_pianosoft_disk_title, parse_smart_pianosoft_song_catalog,
    update_smart_pianosoft_disk_title,
)
from test_prepared_image_delivery import _apply, _song, window


def _load_pianodir_album(window, tmp_path, image_source, *, profile="mark_iii"):
    source = tmp_path / "source"
    source.mkdir()
    song = source / "SONG.FIL"
    song.write_bytes(convert_midi_bytes_to_eseq_bytes(_song("Original phrase")))
    catalog = source / "PIANODIR.FIL"
    catalog.write_bytes(build_pianodir_bytes(
        [PianodirTrackEntry(song.name, str(song), "Original phrase")],
        metadata=PianodirMetadata(catalog_number="PSS-1234", disk_title="Original album"),
    ))
    if image_source:
        image = tmp_path / "source.img"
        create_floppy_images_from_files([(str(path), path.name) for path in (song, catalog)],
                                       str(image), "img", DISK_FORMAT_BY_KEY["ibm.720"])
        session = FloppyImageSession.load(image)
        window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    else:
        window._load_regular_files([str(song), str(catalog)], "", prepare_destination=False)
    _apply(window, profile)
    assert window.imagePianodirCatalogEdit.text() == "PSS-1234"
    window.imagePianodirTitleEdit.setText("Edited album")
    window.show()
    return source


def _assert_visible_album(window):
    assert window.imagePianodirTitleEdit.isVisible()
    assert window.albumTitleLabel.isVisible()
    assert window.imagePianodirTitleEdit.text() == "Edited album"


@pytest.mark.parametrize("image_source", (False, True))
@pytest.mark.parametrize("overwrite", (False, True))
def test_mark_iii_save_as_keeps_catalog_number_and_pdisk_album(window, tmp_path, monkeypatch,
                                                              image_source, overwrite):
    _load_pianodir_album(window, tmp_path, image_source)
    output = tmp_path / "output"
    if overwrite:
        output.mkdir()
        (output / "PDISK.MNG").write_bytes(update_smart_pianosoft_disk_title(b"", "Old destination"))
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *a, **k: str(output))
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *a, **k: main_window.QMessageBox.Yes)
    monkeypatch.setattr(window, "_destination_with_album_subfolder", lambda path: path)
    monkeypatch.setattr(window, "_show_error_list", lambda *a, **k: pytest.fail(str(a)))

    window.save_as_changes()

    assert not window.delivery_errors
    pdisk = output / "PDISK.MNG"
    assert parse_smart_pianosoft_disk_title(pdisk.read_bytes()) == "Edited album"
    songs = parse_smart_pianosoft_song_catalog((output / "PSONG.MNG").read_bytes())
    assert len(songs) == 1
    assert (output / songs[0].filename).is_file()
    assert not window.is_image_mode()
    _assert_visible_album(window)
    assert window.imagePianodirCatalogEdit.text() == "PSS-1234"

    # A fresh load obtains its album from the exported PDISK, independently of
    # the source PIANODIR or metadata retained by the previous editing session.
    window._load_regular_files([str(path) for path in output.iterdir()], "", prepare_destination=False)
    _assert_visible_album(window)


@pytest.mark.parametrize("image_source", (False, True))
def test_mark_iii_save_keeps_catalog_number_and_reopens_pdisk_album(window, tmp_path, monkeypatch,
                                                                  image_source):
    source = _load_pianodir_album(window, tmp_path, image_source)
    window.toggle_original_write_protection(False)
    monkeypatch.setattr(window, "_confirm_image_save_deletions", lambda: True)
    monkeypatch.setattr(window, "_show_error_list", lambda *a, **k: pytest.fail(str(a)))

    window.save_pending_changes()

    assert not window.delivery_errors
    _assert_visible_album(window)
    assert window.imagePianodirCatalogEdit.text() == "PSS-1234"
    if image_source:
        saved = FloppyImageSession.load(tmp_path / "source.img")
        pdisk = Path(saved.extract_file("PDISK.MNG"))
        assert parse_smart_pianosoft_disk_title(pdisk.read_bytes()) == "Edited album"
        window._activate_disk_session(saved, saved.list_entries(), prepare_destination=False)
    else:
        assert parse_smart_pianosoft_disk_title((source / "PDISK.MNG").read_bytes()) == "Edited album"
        # Loading just the MIDI set prevents the old E-SEQ catalog from masking
        # the saved PDISK title in this fresh-load check.
        window._load_regular_files([str(path) for path in source.iterdir()
                                    if path.suffix.upper() in {".MID", ".MNG"}],
                                   "", prepare_destination=False)
    _assert_visible_album(window)


@pytest.mark.parametrize("image_source", (False, True))
def test_mark_iii_save_as_image_keeps_catalog_number_and_pdisk_album(window, tmp_path, monkeypatch,
                                                                   image_source):
    _load_pianodir_album(window, tmp_path, image_source)
    output = tmp_path / "saved.img"
    monkeypatch.setattr(window, "_prompt_for_save_image_options",
                        lambda **kwargs: (str(output), "img", DISK_FORMAT_BY_KEY["ibm.720"]))
    monkeypatch.setattr(window, "_image_output_with_album_subfolder", lambda path: path)
    monkeypatch.setattr(window, "_show_save_as_image_complete", lambda *a, **k: None)

    window.save_as_image()

    assert not window.delivery_errors
    assert Path(window.image_session.source_path) == output
    _assert_visible_album(window)
    assert window.imagePianodirCatalogEdit.text() == "PSS-1234"
    pdisk = Path(window.image_session.extract_file("PDISK.MNG"))
    assert parse_smart_pianosoft_disk_title(pdisk.read_bytes()) == "Edited album"


def test_eseq_save_reload_preserves_original_pianodir_label_bytes(window, tmp_path):
    _load_pianodir_album(window, tmp_path, True, profile="mark_ii")
    original_metadata = window.loadedImagePianodirMetadata
    assert original_metadata.raw_label_bytes
    window.imagePianodirTitleEdit.setText(original_metadata.disk_title)
    window.toggle_original_write_protection(False)
    window._stage_image_title_edit("SONG.FIL", "Changed phrase")

    window.save_pending_changes()

    assert not window.delivery_errors
    assert window.loadedImagePianodirMetadata == original_metadata
    assert window.loadedImagePianodirMetadata.raw_label_bytes == original_metadata.raw_label_bytes

