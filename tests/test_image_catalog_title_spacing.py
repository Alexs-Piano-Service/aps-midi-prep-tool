"""Catalog display spacing survives real image import and destination export."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import (
    PIANODIR_HEADER, PianodirMetadata, PianodirTrackEntry, build_pianodir_bytes,
)
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyImageSession, create_floppy_images_from_files,
)
from aps_midi_prep_tool_app.midi_metadata import (
    read_eseq_title_from_file, read_first_title_from_midi,
)
from aps_midi_prep_tool_app.preparation_profiles import (
    get_preparation_medium, get_preparation_profile,
)
from aps_midi_prep_tool_app.smart_pianosoft import (
    build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
    parse_smart_pianosoft_song_catalog, update_smart_pianosoft_disk_title,
)
from aps_midi_prep_tool_app.yamaha_catalogs import yamaha_metadata_from_pianodir_bytes
from test_preparation_automatic import _settle_import, destination_window  # noqa: F401
from test_prepared_image_delivery import _song


SCREEN_PROFILES = ("mark_i", "mark_ii", "mark_ii_xg", "mark_iii")
MODERN_PROFILES = ("e3_850", "enspire", "midi_export")
CATALOG_TITLE = "    Moon   River"
EMBEDDED_TITLE = "Different embedded title"


def _catalog_image(directory, source_kind):
    directory.mkdir()
    midi = _song(EMBEDDED_TITLE)
    song = directory / ("SONG.FIL" if source_kind == "eseq" else "SONG.MID")
    song.write_bytes(convert_midi_bytes_to_eseq_bytes(midi) if source_kind == "eseq" else midi)
    if source_kind == "eseq":
        payload = bytearray(build_pianodir_bytes(
            [PianodirTrackEntry(song.name, str(song), EMBEDDED_TITLE)],
            metadata=PianodirMetadata(disk_title="Spaced title album"),
        ))
        offset = len(PIANODIR_HEADER) + 0x30
        payload[offset:offset + 32] = CATALOG_TITLE.encode("ascii").ljust(32, b" ")
        (directory / "PIANODIR.FIL").write_bytes(payload)
    else:
        (directory / "PSONG.MNG").write_bytes(build_smart_pianosoft_song_catalog(b"", [
            build_smart_pianosoft_song_record(song.name, CATALOG_TITLE),
        ]))
        (directory / "PDISK.MNG").write_bytes(update_smart_pianosoft_disk_title(b"", "Spaced title album"))
    originals = {path: path.read_bytes() for path in directory.iterdir()}
    image = directory / "source.img"
    create_floppy_images_from_files(
        [(str(path), path.name) for path in originals], str(image), "img",
        DISK_FORMAT_BY_KEY["ibm.720"],
    )
    originals[image] = image.read_bytes()
    return image, originals


def _import(window, image):
    # Simulate an older import preference carried over from a modern target.
    window.settings.setValue(window.SETTING_READ_FLOPPY_TRIM_TITLES, True)
    window.pendingFloppyReadTrimTitles = True
    session = FloppyImageSession.load(image)
    window._set_disk_load_busy(True)
    window._on_disk_load_success(session, session.list_entries())
    window._on_disk_load_finished()
    _settle_import()
    assert not window.pendingFloppyReadTrimTitles


def _assert_title(window, expected):
    (row, source, kind, filename), = window._preparation_song_rows()
    assert window._row_raw_title(row) == expected
    assert window.table.item(row, 4).text() == expected
    return source, kind, filename


@pytest.mark.parametrize("profile_key", SCREEN_PROFILES + MODERN_PROFILES)
@pytest.mark.parametrize("source_kind", ("eseq", "midi"))
def test_catalog_titles_keep_destination_spacing_through_image_import_and_export(
    destination_window, tmp_path, profile_key, source_kind,
):
    window = destination_window(profile_key, persisted=True)
    image, originals = _catalog_image(tmp_path / "source", source_kind)

    _import(window, image)

    expected = "Moon River" if profile_key in MODERN_PROFILES else CATALOG_TITLE
    _source, output_kind, _filename = _assert_title(window, expected)
    output = tmp_path / "export"
    paths = [Path(path) for path in window._export_image_session_files_to_folder(str(output))]
    songs = [path for path in paths if path.suffix.upper() in {".FIL", ".MID"}
             and path.name.upper() != "PIANODIR.FIL"]
    assert len(songs) == 1
    if output_kind == "eseq":
        embedded = EMBEDDED_TITLE if source_kind == "eseq" else expected
        assert read_eseq_title_from_file(songs[0]) == embedded
        catalog = yamaha_metadata_from_pianodir_bytes((output / "PIANODIR.FIL").read_bytes())
        assert [(song.filename, song.title) for song in catalog.songs] == [(songs[0].name, expected)]
    else:
        psong = output / "PSONG.MNG"
        # Source MIDI retains its independent embedded title when playback
        # still uses the exported catalog. Conversion/catalog-free delivery
        # puts the displayed title into the MIDI itself.
        embedded = (EMBEDDED_TITLE if source_kind == "midi" and profile_key in SCREEN_PROFILES
                    and psong.exists() else expected)
        assert read_first_title_from_midi(songs[0]) == embedded
        if profile_key in SCREEN_PROFILES:
            assert psong.is_file()
        if psong.is_file():
            catalog = parse_smart_pianosoft_song_catalog(psong.read_bytes())
            assert [(song.filename, song.title) for song in catalog] == [(songs[0].name, expected)]
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("profile_key", ("mark_i", "mark_ii"))
@pytest.mark.parametrize("delivery", ("image", "regular_folder", "regular_image", "preview"))
def test_native_eseq_catalog_regeneration_keeps_independent_source_title(
    destination_window, tmp_path, profile_key, delivery,
):
    from aps_midi_prep_tool_app.directory_inspection import _eseq_preview

    window = destination_window(profile_key)
    image, originals = _catalog_image(tmp_path / "source", "eseq")
    if delivery.startswith("regular_"):
        window._load_regular_files([str(path) for path in originals if path != image], "Source songs")
        _settle_import()
    else:
        _import(window, image)
    _assert_title(window, CATALOG_TITLE)

    if delivery == "image":
        result = window.image_session.create_modified_image(
            **window._collect_current_image_write_operations(for_export=True),
        )
        saved = FloppyImageSession.load(result)
        try:
            payload = Path(saved.extract_file("PIANODIR.FIL")).read_bytes()
            assert Path(saved.extract_file("SONG.FIL")).read_bytes() == originals[image.parent / "SONG.FIL"]
        finally:
            saved.cleanup()
    elif delivery == "regular_folder":
        output = tmp_path / "export"
        errors, *_ = window._export_regular_files_to_folder(str(output))
        assert not errors
        payload = (output / "PIANODIR.FIL").read_bytes()
        assert (output / "SONG.FIL").read_bytes() == originals[image.parent / "SONG.FIL"]
    elif delivery == "regular_image":
        output = tmp_path / "stage"
        output.mkdir()
        specs = window._stage_files_for_image_export(str(output))
        files = {spec["image_path"]: Path(spec["host_path"]).read_bytes() for spec in specs}
        payload = files["PIANODIR.FIL"]
        assert files["SONG.FIL"] == originals[image.parent / "SONG.FIL"]
    else:
        payload = _eseq_preview(window, "PIANODIR.FIL")
    catalog = yamaha_metadata_from_pianodir_bytes(payload)
    assert [(song.filename, song.title) for song in catalog.songs] == [("SONG.FIL", CATALOG_TITLE)]
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("source_kind", ("eseq", "midi"))
def test_switching_to_modern_preparation_and_undo_restores_catalog_display_spacing(
    destination_window, tmp_path, source_kind,
):
    window = destination_window("mark_ii_xg")
    image, originals = _catalog_image(tmp_path / "source", source_kind)
    _import(window, image)
    _assert_title(window, CATALOG_TITLE)

    profile = get_preparation_profile("enspire")
    window._apply_preparation_profile(profile, get_preparation_medium(profile, "usb"))
    _settle_import()
    _assert_title(window, "Moon River")

    window.undo_last_staged_batch()
    _settle_import()

    assert window._preparation_profile().key == "mark_ii_xg"
    _assert_title(window, CATALOG_TITLE)
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("retry_catalog", (False, True))
def test_regular_save_uses_explicit_title_after_song_commit_and_catalog_retry(
    destination_window, tmp_path, monkeypatch, retry_catalog,
):
    window = destination_window("mark_ii")
    image, originals = _catalog_image(tmp_path / "source", "eseq")
    window._load_regular_files([str(path) for path in originals if path != image], "Source songs")
    _settle_import()
    song = image.parent / "SONG.FIL"
    title = "  Explicit   title"
    monkeypatch.setattr(window, "_prompt_for_title", lambda *args, **kwargs: (title, True))
    window.edit_via_dialog(window._regular_eseq_rows()[0])

    write_catalog = window._write_regular_pianodir
    errors = []
    monkeypatch.setattr(window, "_show_error_list", lambda *args, **kwargs: errors.append(args))
    if retry_catalog:
        def fail_catalog():
            raise OSError("Temporary catalog failure")
        monkeypatch.setattr(window, "_write_regular_pianodir", fail_catalog)
    window.save_pending_changes()

    assert read_eseq_title_from_file(song) == title
    assert str(song) not in window.pendingEdits
    assert "pianodir_title_bytes" not in window.listedFileInfo[str(song)]
    if retry_catalog:
        assert errors
        assert window.pendingGeneratePianodir
        errors.clear()
        monkeypatch.setattr(window, "_write_regular_pianodir", write_catalog)
        window.save_pending_changes()
    assert not errors
    metadata = yamaha_metadata_from_pianodir_bytes((image.parent / "PIANODIR.FIL").read_bytes())
    assert metadata.songs[0].title == title
    assert image.read_bytes() == originals[image]
