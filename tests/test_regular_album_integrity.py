"""Regular saves keep the album intact. Exports describe only their staged songs."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import floppy_image
from aps_midi_prep_tool_app.eseq_converter import ESEQ_CONTAINER_CLAVINOVA_MDA, convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import (
    PianodirMetadata, PianodirTrackEntry, build_music_dir_bytes, build_pianodir_bytes,
    parse_pianodir_metadata,
)
from test_preparation_automatic import _settle_import, destination_window
from test_prepared_image_delivery import _apply, _song
from test_regular_generated_outputs import _rename
from test_save_as_overwrite import _choose_destination, _stage_title, window
from test_split_eseq_catalogs import _catalog_records, _read_image_files


@pytest.fixture(autouse=True)
def isolate_rename_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _album(root, variant="disklavier", names=("B", "C", "A"), *, lowercase=False):
    root.mkdir()
    mda = variant == "clavinova"
    catalog = "MUSIC.DIR" if mda else "PIANODIR.FIL"
    path = root / (catalog.lower() if lowercase else catalog)
    songs = []
    entries = []
    for index, name in enumerate(names):
        song = root / (name + (".MDA" if mda else ".FIL"))
        options = {"container_variant": ESEQ_CONTAINER_CLAVINOVA_MDA} if mda else {}
        song.write_bytes(convert_midi_bytes_to_eseq_bytes(
            _song(name, 60 + index), filename_hint=song.name, title_override=name, **options,
        ))
        songs.append(song)
        entries.append(PianodirTrackEntry(
            song.name, str(song), name, catalog_title_bytes=f"Album {name}".encode().ljust(32, b" "),
        ))
    if mda:
        data = bytearray(build_music_dir_bytes(entries))
        data[0x20:0x26] = b"native"
    else:
        data = bytearray(build_pianodir_bytes(entries, PianodirMetadata("PDP-1234", "Original Album")))
        data[-6:] = b"native"
    path.write_bytes(data)
    return path, songs


def _drop(window, paths):
    paths = list(map(str, paths))
    window.prepare_regular_file_drop(paths)
    results = [window.add_regular_file_from_drop(path) for path in paths]
    assert all(result["status"] == "added" for result in results)
    window.finish_regular_file_drop(results)
    _settle_import(window)


def _names(window):
    return [window._regular_row_output_filename(row) for row in window._regular_eseq_rows()]


def _load(window, catalog, songs):
    window._load_regular_files([str(song) for song in reversed([catalog, *songs])], "", prepare_destination=False)


@pytest.mark.parametrize("profile", ["custom", "mark_ii"])
@pytest.mark.parametrize("lowercase", [False, True])
def test_single_drop_save_preserves_entire_album_and_exports_only_selection(
    tmp_path, destination_window, profile, lowercase,
):
    window = destination_window(profile)
    catalog, songs = _album(tmp_path / "source", lowercase=lowercase)
    original = {path: path.read_bytes() for path in [catalog, *songs]}
    window.backup_checkbox.setChecked(False)
    _drop(window, [songs[1]])
    assert window.imagePianodirTitleEdit.text() == "Original Album"
    assert window._row_raw_title(window._regular_eseq_rows()[0]) == "Album C"
    assert not window._should_generate_pianodir()
    window.save_pending_changes()
    assert {path: path.read_bytes() for path in catalog.parent.iterdir()} == original

    folder = tmp_path / "selected"
    errors, *_ = window._export_regular_files_to_folder(str(folder))
    assert not errors
    delivered = (folder / "PIANODIR.FIL").read_bytes()
    assert _catalog_records(delivered, "disklavier") == [_catalog_records(original[catalog], "disklavier")[1]]
    assert parse_pianodir_metadata(delivered).disk_title == "Original Album"
    assert {path.name for path in folder.iterdir()} == {"C.FIL", "PIANODIR.FIL"}
    assert catalog.read_bytes() == original[catalog]


@pytest.mark.parametrize("variant", ["disklavier", "clavinova"])
@pytest.mark.parametrize("drop", [False, True])
def test_catalog_playback_order_precedes_alphabetical_and_embedded_order(window, tmp_path, variant, drop):
    catalog, songs = _album(tmp_path / "source", variant, names=("B", "A"), lowercase=True)
    originals = {path: path.read_bytes() for path in songs}
    records = _catalog_records(catalog.read_bytes(), variant)
    if drop:
        _drop(window, reversed(songs))
    else:
        _load(window, catalog, songs)
    assert _names(window) == [song.name for song in songs]
    assert not window._eseq_order_changed()
    assert not window._regular_eseq_order_key_edits()
    if variant == "disklavier":
        window.imagePianodirTitleEdit.setText("Album title only")
    else:
        _rename(window, songs[0], "NEW.MDA")
    window.save_pending_changes()
    assert not window._test_errors
    assert [path.name for path in catalog.parent.iterdir() if path.name.upper() == catalog.name.upper()] == [catalog.name]
    result = catalog.read_bytes()
    if variant == "disklavier":
        assert parse_pianodir_metadata(result).disk_title == "Album title only"
        assert _catalog_records(result, variant) == records
        assert result.endswith(b"native")
        assert {path: path.read_bytes() for path in songs} == originals
    else:
        assert [name for name, _ in _catalog_records(result, variant)] == ["NEW.MDA", "A.MDA"]
        assert result[0x20:0x26] == b"native"


@pytest.mark.parametrize("variant", ["disklavier", "clavinova"])
@pytest.mark.parametrize("operation", ["rename", "title", "reorder"])
def test_save_subset_keeps_unlisted_record_and_slot(window, tmp_path, monkeypatch, variant, operation):
    catalog, songs = _album(tmp_path / "source", variant)
    original = catalog.read_bytes()
    records = _catalog_records(original, variant)
    untouched = songs[1].read_bytes()
    _load(window, catalog, [songs[0], songs[2]])
    if operation == "rename":
        _rename(window, songs[0], "NEW" + songs[0].suffix)
    elif operation == "title":
        if variant == "disklavier":
            _stage_title(window, songs[0], monkeypatch, title="New title")
        else:
            _rename(window, songs[2], "NEW.MDA")
    else:
        window.table.setCurrentCell(window._regular_eseq_rows()[1], 4)
        window.move_selected_eseq_row(-1)
    window.save_pending_changes()
    assert not window._test_errors
    result = _catalog_records(catalog.read_bytes(), variant)
    assert len(result) == 3
    assert result[1] == records[1]
    assert songs[1].read_bytes() == untouched
    assert all((catalog.parent / name).is_file() for name, _ in result)
    if operation == "rename":
        assert result[0][0] == "NEW" + songs[0].suffix
        assert result[0][1][11:] == records[0][1][11:]
    elif operation == "title":
        if variant == "disklavier":
            assert result[0][1][0x30:].rstrip() == b"New title"
        else:
            assert result[2][0] == "NEW.MDA"
    else:
        assert result == list(reversed(records))
    if variant == "disklavier":
        assert parse_pianodir_metadata(catalog.read_bytes()) == parse_pianodir_metadata(original)


@pytest.mark.parametrize("variant", ["disklavier", "clavinova"])
@pytest.mark.parametrize("operation", ["normalized", "manual", "unchanged"])
def test_export_catalog_resolves_against_actual_image_names(tmp_path, window, monkeypatch, variant, operation):
    catalog, songs = _album(tmp_path / "source", variant, ("01-SONG" if operation == "normalized" else "SONG",))
    _load(window, catalog, songs)
    if variant == "disklavier":
        _apply(window, "mark_ii")
    if operation == "manual":
        _rename(window, songs[0], "NEW" + songs[0].suffix)
    stage = tmp_path / "stage"
    stage.mkdir()
    specs = window._stage_files_for_image_export(str(stage))
    expected = {"normalized": "01_SONG", "manual": "NEW", "unchanged": "SONG"}[operation] + songs[0].suffix
    staged = {spec["image_path"]: Path(spec["host_path"]).read_bytes() for spec in specs}
    assert set(staged) == {expected, catalog.name}
    assert [name for name, _ in _catalog_records(staged[catalog.name], variant)] == [expected]
    if operation == "unchanged":
        assert staged[catalog.name] == catalog.read_bytes()
    if operation == "manual":
        output = tmp_path / "folder"
        errors, *_ = window._export_regular_files_to_folder(str(output))
        assert not errors
        assert (output / catalog.name).read_bytes() == staged[catalog.name]
    image_format = "hfe" if floppy_image._find_gw() else "img"
    output = tmp_path / f"delivered.{image_format}"
    window.fileCreateImageAlbumSubfolderAction.setChecked(False)
    monkeypatch.setattr(window, "_prompt_for_save_image_options", lambda: (
        str(output), image_format, floppy_image.DISK_FORMAT_BY_KEY["ibm.720"],
    ))
    monkeypatch.setattr(window, "_show_save_as_image_complete", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(window, "_show_greaseweazle_sector_report", lambda *_args, **_kwargs: False)
    assert window.save_as_image() == (str(output),), window._test_errors
    assert _read_image_files(output) == staged


def test_invalid_unlisted_record_blocks_in_place_rename_before_song_changes(window, tmp_path):
    catalog, songs = _album(tmp_path / "source")
    original = catalog.read_bytes()
    songs[1].unlink()
    _load(window, catalog, [songs[0]])
    _rename(window, songs[0], "NEW.FIL")
    window.save_pending_changes()
    assert "C.FIL" in str(window._test_errors)
    assert songs[0].exists() and not (catalog.parent / "NEW.FIL").exists()
    assert catalog.read_bytes() == original


def test_separate_drops_preserve_existing_playback_order_and_explicit_reordering(window, tmp_path):
    catalog, songs = _album(tmp_path / "source")
    _drop(window, [songs[2]])
    _drop(window, [songs[0]])
    assert _names(window) == ["B.FIL", "A.FIL"]
    assert not window._should_generate_pianodir()
    window.table.setCurrentCell(window._regular_eseq_rows()[1], 4)
    window.move_selected_eseq_row(-1)
    _drop(window, [songs[1]])
    assert _names(window) == ["A.FIL", "B.FIL", "C.FIL"]
    window.save_pending_changes()
    assert not window._test_errors
    assert [name for name, _ in _catalog_records(catalog.read_bytes(), "disklavier")] == _names(window)


def test_retry_catalog_after_successful_subset_rename_keeps_source_record(window, tmp_path, monkeypatch):
    catalog, songs = _album(tmp_path / "source")
    _drop(window, [songs[0]])
    _rename(window, songs[0], "NEW.FIL")
    original = catalog.read_bytes()

    def fail():
        raise OSError("temporary catalog write error")

    with monkeypatch.context() as failed:
        failed.setattr(window, "_write_regular_pianodir", fail)
        window.save_pending_changes()
    assert "temporary catalog write error" in str(window._test_errors)
    assert catalog.read_bytes() == original
    assert not songs[0].exists()
    window._test_errors.clear()
    window.save_pending_changes()
    assert not window._test_errors
    records = _catalog_records(catalog.read_bytes(), "disklavier")
    assert [name for name, _ in records] == ["NEW.FIL", "C.FIL", "A.FIL"]
    assert records[0][1][0x30:].rstrip() == b"Album B"
    assert not window._should_generate_pianodir()


@pytest.mark.parametrize("variant", ["disklavier", "clavinova"])
@pytest.mark.parametrize("approve", [False, True])
def test_save_as_over_existing_album_names_omitted_songs(window, tmp_path, monkeypatch, variant, approve):
    catalog, songs = _album(tmp_path / "source", variant, lowercase=True)
    _load(window, catalog, [songs[1]])
    original = catalog.read_bytes()
    questions = _choose_destination(monkeypatch, catalog.parent, yes=approve)
    window.save_as_changes()
    assert not window._test_errors
    assert len(questions) == 1
    prompt = questions[0][0][2]
    assert f"{catalog.name} will no longer list these songs" in prompt
    assert songs[0].name in prompt and songs[2].name in prompt
    if approve:
        assert _catalog_records(catalog.read_bytes(), variant) == [_catalog_records(original, variant)[1]]
    else:
        assert catalog.read_bytes() == original
    assert all(song.is_file() for song in songs)
    assert [path for path in catalog.parent.iterdir() if path.name.upper() == catalog.name.upper()] == [catalog]
