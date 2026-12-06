"""Imported-file renames own the filename that folder exports actually use."""

from pathlib import Path
import time

import mido
import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.dos83_renamer import is_dos83_filename
from aps_midi_prep_tool_app.eseq_pianodir import PianodirMetadata, PianodirTrackEntry, build_pianodir_bytes
from aps_midi_prep_tool_app.floppy_image import FloppyImageError
from aps_midi_prep_tool_app.smart_pianosoft import parse_smart_pianosoft_song_catalog
from aps_midi_prep_tool_app.yamaha_catalog_delivery import image_catalog_payloads
from aps_midi_prep_tool_app.yamaha_catalogs import yamaha_metadata_from_pianodir_bytes
from aps_midi_prep_tool_app.preparation_profiles import get_preparation_profile, get_preparation_medium
from test_preparation_file_output import (  # noqa: F401
    _catalog_image, _digest, _load_floppy, _make_image, _settle_import, _song, destination_window,
)


def _stage_read_names(window):
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadConvertToMidi = False
    assert window._apply_pending_floppy_read_long_filenames()


@pytest.mark.parametrize("eseq", (False, True))
def test_import_rename_replaces_automatic_export_name_and_undo_restores_it(
    destination_window, monkeypatch, tmp_path, eseq,
):
    window = destination_window("midi_export")
    source_image, original_digest, _original_song = _catalog_image(tmp_path / "source", eseq=eseq)
    _load_floppy(window, source_image)
    _stage_read_names(window)
    row, source, kind, _filename = next(window._preparation_song_rows())
    assert kind == "midi"
    automatic_name = window.pendingImageExportFilenames[source]
    prompted = []

    def rename(current_name, **kwargs):
        prompted.append((current_name, kwargs["dialog_title"]))
        return "My chosen song.mid", True

    monkeypatch.setattr(window, "_prompt_for_image_filename", rename)
    window.edit_image_filename(row)

    assert prompted == [(automatic_name, "Rename File")]
    assert source not in window.pendingImageExportFilenames
    assert window.table.item(row, 3).text() == "My chosen song.mid"
    exported = window._export_image_session_files_to_folder(str(tmp_path / "renamed"))
    assert [Path(path).name for path in exported] == ["My chosen song.mid"]
    assert not (tmp_path / "renamed" / automatic_name).exists()

    window.undo_last_staged_batch()

    assert window.pendingImageExportFilenames[source] == automatic_name
    assert window.table.item(row, 3).text() == automatic_name
    restored = window._export_image_session_files_to_folder(str(tmp_path / "restored"))
    assert [Path(path).name for path in restored] == [automatic_name]
    assert _digest(source_image) == original_digest


def test_import_rename_to_original_filename_clears_automatic_export_name(
    destination_window, monkeypatch, tmp_path,
):
    window = destination_window("midi_export")
    source_image, original_digest, _original_song = _catalog_image(tmp_path / "source")
    _load_floppy(window, source_image)
    _stage_read_names(window)
    row, source, _kind, _filename = next(window._preparation_song_rows())
    assert window.pendingImageExportFilenames[source] != "SONG.MID"
    monkeypatch.setattr(window, "_prompt_for_image_filename", lambda *_a, **_k: ("SONG.MID", True))

    window.edit_image_filename(row)

    assert source not in window.pendingImageExportFilenames
    assert window.table.item(row, 3).text() == "SONG.MID"
    exported = window._export_image_session_files_to_folder(str(tmp_path / "renamed"))
    assert [Path(path).name for path in exported] == ["SONG.MID"]
    assert _digest(source_image) == original_digest


@pytest.mark.parametrize("use_export_name", (False, True))
def test_import_rename_rejects_another_songs_filename(
    destination_window, monkeypatch, tmp_path, use_export_name,
):
    window = destination_window("midi_export")
    songs = [tmp_path / "FIRST.MID", tmp_path / "SECOND.MID"]
    for path in songs:
        path.write_bytes(_song())
    source_image = _make_image(tmp_path, songs)
    original_digest = _digest(source_image)
    _load_floppy(window, source_image)
    _stage_read_names(window)
    rows = list(window._preparation_song_rows())
    row, source = rows[0][:2]
    other_source = rows[1][1]
    original_name = window.pendingImageExportFilenames[source]
    other_name = window.pendingImageExportFilenames[other_source]
    assert other_name != Path(window._final_image_path(other_source)).name
    conflict_name = other_name if use_export_name else Path(window._final_image_path(other_source)).name
    monkeypatch.setattr(window, "_prompt_for_image_filename", lambda *_a, **_k: (conflict_name, True))
    warnings = []
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *_args: warnings.append(_args[2]))

    window.edit_image_filename(row)

    assert len(warnings) == 1
    assert conflict_name in warnings[0]
    assert window.table.item(row, 3).text() == original_name
    assert window.pendingImageExportFilenames[source] == original_name
    assert source not in window.pendingImageRenames
    exported = window._export_image_session_files_to_folder(str(tmp_path / "unchanged"))
    assert {Path(path).name for path in exported} == {original_name, other_name}
    assert _digest(source_image) == original_digest


def test_added_file_cannot_take_an_existing_imports_hidden_source_identity(
    destination_window, monkeypatch, tmp_path,
):
    window = destination_window("midi_export")
    source_image, original_digest, original_song = _catalog_image(tmp_path / "source", catalog=False)
    _load_floppy(window, source_image)
    original_row, original_source, _kind, _name = next(window._preparation_song_rows())
    assert window._stage_image_filename_change(original_row, "Original renamed.mid")
    addition = tmp_path / "ADDED.MID"
    added_song = _song(note=72)
    addition.write_bytes(added_song)
    window.queue_image_additions([str(addition)])
    _settle_import()
    _stage_read_names(window)
    row, source, _kind, _name = next(
        entry for entry in window._preparation_song_rows() if entry[1] in window.pendingImageAdditions
    )
    original_export = window.pendingImageExportFilenames[original_source]
    added_export = window.pendingImageExportFilenames[source]
    monkeypatch.setattr(window, "_prompt_for_image_filename", lambda *_a, **_k: ("SONG.MID", True))
    warnings = []
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *_args: warnings.append(_args[2]))

    window.edit_image_filename(row)

    assert len(warnings) == 1
    assert source in window.pendingImageAdditions
    assert original_source not in window.pendingImageAdditions
    assert Path(window._pending_or_extracted_image_path(original_source)).read_bytes() == original_song
    assert Path(window._pending_or_extracted_image_path(source)).read_bytes() == added_song
    exported = window._export_image_session_files_to_folder(str(tmp_path / "safe-export"))
    assert {Path(path).name for path in exported} == {original_export, added_export}
    assert (tmp_path / "safe-export" / original_export).read_bytes() == original_song
    assert (tmp_path / "safe-export" / added_export).read_bytes() == added_song
    assert _digest(source_image) == original_digest


@pytest.mark.parametrize("eseq", (False, True))
@pytest.mark.parametrize("long_names", (False, True))
@pytest.mark.parametrize("profile", ("enspire", "e3_850"))
def test_floppy_read_naming_option_controls_catalog_backed_folder_export(
    destination_window, tmp_path, eseq, long_names, profile,
):
    window = destination_window(profile, persisted=True)
    source_image, original_digest, _original_song = _catalog_image(tmp_path / "source", eseq=eseq)
    window._set_long_midi_filenames_enabled(long_names)
    window.pendingFloppyReadLongFilenames = long_names
    window.pendingFloppyReadConvertToMidi = True
    window.pendingFloppyReadTrimTitles = True
    _load_floppy(window, source_image)

    row, source, kind, _filename = next(window._preparation_song_rows())
    assert kind == "midi"
    expected_name = "01 - Automatic preparation.mid" if long_names else "SONG.MID"
    assert window.table.item(row, 3).text() == expected_name
    assert not window.pendingFloppyReadLongFilenames
    assert not window.pendingFloppyReadConvertToMidi
    # Modern USB targets omit management files regardless of filename choice.
    assert image_catalog_payloads(window) == {}
    output = tmp_path / "yamaha-export"
    exported = window._export_image_session_files_to_folder(str(output))

    assert {Path(path).name for path in exported} == {expected_name}
    assert main_window.extract_first_title_from_midi(output / expected_name) == 'Automatic preparation'
    assert _digest(source_image) == original_digest


@pytest.mark.parametrize("profile, dos83", (("enspire", False), ("e3_850", False), ("custom", True), ("custom", False)))
def test_floppy_read_names_existing_and_converted_midi_in_one_sequence(destination_window, tmp_path, profile, dos83):
    window = destination_window(profile)
    window.settings.setValue(window.SETTING_USE_DOS83_FILENAMES, dos83)
    midi = tmp_path / "FIRST.MID"
    midi.write_bytes(_song())
    eseq = tmp_path / "SECOND.FIL"
    eseq.write_bytes(convert_midi_bytes_to_eseq_bytes(_song(0, note=72)))
    pianodir = tmp_path / "PIANODIR.FIL"
    pianodir.write_bytes(build_pianodir_bytes(
        [PianodirTrackEntry(eseq.name, str(eseq), "Automatic preparation")],
        metadata=PianodirMetadata(disk_title="Mixed album"),
    ))
    image_path = _make_image(tmp_path, [midi, eseq, pianodir])
    original = _digest(image_path)
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadConvertToMidi = True
    _load_floppy(window, image_path)

    rows = list(window._preparation_song_rows())
    expected = ["01 - Automatic preparation.mid", "02 - Automatic preparation.mid"]
    assert [window.table.item(row, 3).text() for row, *_ in rows] == expected
    assert all(kind == "midi" for _row, _path, kind, _name in rows)
    exported = window._export_image_session_files_to_folder(str(tmp_path / "mixed-output"))
    assert {Path(path).name for path in exported} == set(expected)
    assert {message.note for path in exported for track in mido.MidiFile(path).tracks
            for message in track if message.type == "note_on"} == {60, 72}
    assert _digest(image_path) == original


@pytest.mark.parametrize("second_name", ("Same.mid", "SAME.MID"))
def test_image_folder_export_rejects_duplicate_names_before_writing(destination_window, tmp_path, second_name):
    window = destination_window("custom")
    sources = [tmp_path / "FIRST.MID", tmp_path / "SECOND.MID"]
    for index, path in enumerate(sources):
        path.write_bytes(_song(note=60 + index))
    image_path = _make_image(tmp_path, sources)
    original = _digest(image_path)
    _load_floppy(window, image_path)
    window.pendingImageExportFilenames = {"FIRST.MID": "Same.mid", "SECOND.MID": second_name}
    output = tmp_path / "export"
    output.mkdir()
    existing = output / "Same.mid"
    existing.write_bytes(b"existing destination song")

    with pytest.raises(FloppyImageError, match="Several songs would be exported"):
        window._export_image_session_files_to_folder(str(output))

    assert list(output.iterdir()) == [existing]
    assert existing.read_bytes() == b"existing destination song"
    assert _digest(image_path) == original


def test_switch_to_mark_iv_replaces_folder_aliases_with_catalog_compatible_names(destination_window, tmp_path):
    window = destination_window("enspire")
    image, original, _song_bytes = _catalog_image(tmp_path / "source")
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadConvertToMidi = True
    _load_floppy(window, image)
    assert window.pendingImageExportFilenames
    profile = get_preparation_profile("mark_iv")
    window._apply_preparation_profile(profile, get_preparation_medium(profile, "usb"))
    _settle_import()

    assert window._preparation_requires_dos83_filenames()
    assert not window.pendingImageExportFilenames
    row, _path, _kind, _name = next(window._preparation_song_rows())
    short_name = window.table.item(row, 3).text()
    assert short_name == "SONG.MID"
    assert is_dos83_filename(short_name)
    exported = window._export_image_session_files_to_folder(str(tmp_path / "mark-iv"))
    assert {Path(path).name for path in exported} == {short_name, "PSONG.MNG", "PDISK.MNG"}
    songs = parse_smart_pianosoft_song_catalog((tmp_path / "mark-iv" / "PSONG.MNG").read_bytes())
    assert songs[0].filename == short_name
    assert _digest(image) == original


@pytest.mark.parametrize("eseq, slow_conversion", (
    (False, False), (True, False), (True, True),
), ids=("midi-source", "eseq-source", "slow-eseq-source"))
@pytest.mark.parametrize("profile_key", ("mark_iv", "mark_iii", "mark_ii_xg", "mark_ii", "mark_i"))
def test_switch_from_descriptive_floppy_import_restores_source_stem_and_undo(
    destination_window, monkeypatch, tmp_path, eseq, slow_conversion, profile_key,
):
    if slow_conversion:
        convert = main_window.convert_eseq_file_to_midi_path

        def delayed_conversion(*args, **kwargs):
            # Exceed the old fixed wait without processing the naming retry.
            time.sleep(0.25)
            return convert(*args, **kwargs)

        monkeypatch.setattr(main_window, "convert_eseq_file_to_midi_path", delayed_conversion)
    window = destination_window("enspire")
    image, original_digest, _original_song = _catalog_image(tmp_path / "source", eseq=eseq)
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadConvertToMidi = True
    _load_floppy(window, image)
    initial_row, source, kind, _filename = next(window._preparation_song_rows())
    descriptive_name = window.table.item(initial_row, 3).text()
    assert kind == "midi"
    assert descriptive_name == "01 - Automatic preparation.mid"
    assert not window.pendingFloppyReadConvertToMidi
    assert not window.pendingFloppyReadLongFilenames
    assert window.pendingImageExportFilenames[source] == descriptive_name
    profile = get_preparation_profile(profile_key)
    expected_name = "SONG.FIL" if profile.song_format == "eseq" else "SONG.MID"

    def switch_and_check():
        window._apply_preparation_profile(profile, get_preparation_medium(profile, profile.default_medium))
        _settle_import()
        row, _source, kind, filename = next(window._preparation_song_rows())
        assert kind == profile.song_format
        assert filename == expected_name
        assert window.table.item(row, 3).text() == expected_name
        assert not window.pendingImageExportFilenames
        assert _digest(image) == original_digest

    switch_and_check()
    window.undo_last_staged_batch()
    _settle_import()
    restored_row, restored_source, restored_kind, _filename = next(window._preparation_song_rows())
    assert window._preparation_profile().key == "enspire"
    assert restored_source == source
    assert restored_kind == "midi"
    assert window.table.item(restored_row, 3).text() == descriptive_name
    assert window.pendingImageExportFilenames[restored_source] == descriptive_name
    assert _digest(image) == original_digest

    switch_and_check()
    exported = window._export_image_session_files_to_folder(str(tmp_path / "export"))
    files = {Path(path).name: Path(path) for path in exported}
    assert expected_name in files
    if profile.song_format == "midi":
        songs = parse_smart_pianosoft_song_catalog(files["PSONG.MNG"].read_bytes())
    else:
        songs = yamaha_metadata_from_pianodir_bytes(files["PIANODIR.FIL"].read_bytes()).songs
    assert [song.filename for song in songs] == [expected_name]
    assert _digest(image) == original_digest


@pytest.mark.parametrize("eseq", (False, True), ids=("midi-source", "eseq-source"))
def test_switch_between_long_name_destinations_preserves_descriptive_floppy_export(
    destination_window, tmp_path, eseq,
):
    window = destination_window("enspire")
    image, original_digest, _original_song = _catalog_image(tmp_path / "source", eseq=eseq)
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadConvertToMidi = True
    _load_floppy(window, image)
    row, _source, _kind, _filename = next(window._preparation_song_rows())
    descriptive_name = window.table.item(row, 3).text()
    assert descriptive_name == "01 - Automatic preparation.mid"

    profile = get_preparation_profile("e3_850")
    window._apply_preparation_profile(profile, get_preparation_medium(profile, profile.default_medium))
    _settle_import()

    row, source, kind, filename = next(window._preparation_song_rows())
    assert kind == "midi"
    if eseq:
        # E3 names its newly converted MIDI from the title. Switching from
        # another destination must produce the same result as a fresh import.
        direct = destination_window("e3_850")
        direct.pendingFloppyReadLongFilenames = True
        direct.pendingFloppyReadConvertToMidi = True
        _load_floppy(direct, image)
        assert filename == next(direct._preparation_song_rows())[3]
    else:
        assert filename == "SONG.MID"
        assert window.pendingImageExportFilenames[source] == descriptive_name
    assert window.table.item(row, 3).text() == descriptive_name
    assert window._image_folder_export_path(source, window._final_image_path(source)) == descriptive_name
    exported = window._export_image_session_files_to_folder(str(tmp_path / "export"))
    assert [Path(path).name for path in exported] == [descriptive_name]
    assert _digest(image) == original_digest


@pytest.mark.parametrize("eseq", (False, True), ids=("midi-source", "eseq-source"))
def test_switch_after_descriptive_floppy_import_preserves_deliberate_filename(
    destination_window, monkeypatch, tmp_path, eseq,
):
    window = destination_window("enspire")
    image, original_digest, _original_song = _catalog_image(tmp_path / "source", eseq=eseq)
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadConvertToMidi = True
    _load_floppy(window, image)
    row, _source, _kind, _filename = next(window._preparation_song_rows())
    assert window.table.item(row, 3).text() == "01 - Automatic preparation.mid"
    monkeypatch.setattr(window, "_prompt_for_image_filename", lambda *_a, **_k: ("MYSONG.MID", True))
    window.edit_image_filename(row)
    assert window.table.item(row, 3).text() == "MYSONG.MID"

    profile = get_preparation_profile("mark_iv")
    window._apply_preparation_profile(profile, get_preparation_medium(profile, "usb"))
    _settle_import()

    row, _source, kind, filename = next(window._preparation_song_rows())
    assert kind == "midi"
    assert filename == "MYSONG.MID"
    assert window.table.item(row, 3).text() == "MYSONG.MID"
    assert not window.pendingImageExportFilenames
    exported = window._export_image_session_files_to_folder(str(tmp_path / "export"))
    assert {Path(path).name for path in exported} == {"MYSONG.MID", "PSONG.MNG", "PDISK.MNG"}
    songs = parse_smart_pianosoft_song_catalog((tmp_path / "export" / "PSONG.MNG").read_bytes())
    assert [song.filename for song in songs] == ["MYSONG.MID"]
    assert _digest(image) == original_digest
