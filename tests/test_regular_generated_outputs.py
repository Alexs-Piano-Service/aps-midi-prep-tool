"""In-place Save must reserve every generated output before modifying songs."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from test_prepared_image_delivery import _apply
from test_save_as_overwrite import _pending, _song, window


def _load(window, directory, names):
    songs = {}
    for i, name in enumerate(names):
        path = directory / name
        songs[path] = _song(f"Song {i + 1}", 60 + i)
        path.write_bytes(songs[path])
    window._load_regular_files([str(path) for path in songs], "Source", prepare_destination=False)
    window.table.setSortingEnabled(False)
    return songs


def _rename(window, path, name):
    row = window._find_regular_row_for_path(str(path))
    window._stage_regular_row_pending_rename(row, str(path), name)


@pytest.mark.parametrize("destination", ["PSONG.MNG", "pdisk.mng", "metadata_summary.txt"])
@pytest.mark.parametrize("backups", [False, True])
def test_song_cannot_claim_a_generated_name_at_edit_or_save(tmp_path, window, destination, backups):
    songs = _load(window, tmp_path, ["Song.mid"])
    song, = songs
    if destination.endswith(".txt"):
        _apply(window, "custom", "usb")
        window.settings.setValue(window.SETTING_WRITE_METADATA_SUMMARY, True)
    else:
        _apply(window, "mark_iii")
    window.backup_checkbox.setChecked(backups)
    assert window._validate_image_filename(destination, enforce_dos83=False) == window._lt(
        "{filename} is managed automatically.", filename=destination.upper(),
    )

    # Also exercise a staged name restored by Undo or a profile change.
    _rename(window, song, destination)
    window.pendingEdits[str(song)] = "Still pending"
    pending = _pending(window)
    window.save_pending_changes()

    assert len(window._test_errors) == 1
    assert destination.lower() in str(window._test_errors).lower()
    assert _pending(window) == pending
    assert {path: path.read_bytes() for path in tmp_path.glob("*") if path.suffix != ".ini"} == songs


@pytest.mark.parametrize("mode", ["same_stem", "case", "renamed", "song_as_tag"])
def test_sidecar_conflict_precedes_title_edits_renames_and_backups(tmp_path, window, mode):
    names = {"same_stem": ("Song.mid", "Song.midi"), "case": ("Song.mid", "SONG.MIDI"),
             "renamed": ("Song.mid", "Other.midi"), "song_as_tag": ("Song.mid", "Other.mid")}[mode]
    songs = _load(window, tmp_path, names)
    first, second = songs
    window.fileCreateTagSidecarsAction.setChecked(True)
    window.backup_checkbox.setChecked(True)
    if mode in {"renamed", "song_as_tag"}:
        _rename(window, second, "Song.midi" if mode == "renamed" else "Song.tags.txt")
    window.pendingEdits[str(first)] = "Still pending"
    pending = _pending(window)
    window.save_pending_changes()

    assert len(window._test_errors) == 1 and "song.tags.txt" in str(window._test_errors).lower()
    assert _pending(window) == pending
    assert {path: path.read_bytes() for path in tmp_path.glob("*") if path.suffix != ".ini"} == songs


def test_turning_on_catalogs_after_staging_a_rename_stops_before_writing(tmp_path, window):
    songs = _load(window, tmp_path, ["A.MID", "B.MID"])
    first, second = songs
    _apply(window, "custom", "usb")
    _rename(window, second, "PSONG.MNG")
    window.pendingEdits[str(first)] = "Keep pending"
    window.settings.setValue("generate_yamaha_catalogs", True)
    pending = _pending(window)
    window.save_pending_changes()
    assert len(window._test_errors) == 1 and "PSONG.MNG" in str(window._test_errors)
    assert _pending(window) == pending
    assert {path: path.read_bytes() for path in tmp_path.glob("*") if path.suffix != ".ini"} == songs


def test_identical_tag_names_in_separate_folders_are_independent(tmp_path, window):
    for folder in ("first", "second"):
        (tmp_path / folder).mkdir()
    _load(window, tmp_path, ["first/Song.mid", "second/Song.midi"])
    window.fileCreateTagSidecarsAction.setChecked(True)
    window.save_pending_changes()
    assert not window._test_errors
    for index, folder in enumerate(("first", "second"), 1):
        tags = (tmp_path / folder / "Song.tags.txt").read_text(encoding="utf-8-sig")
        assert f"TIT2=Song {index}\n" in tags


@pytest.mark.parametrize("backup_fails", [True, False])
def test_existing_tags_and_summary_are_backed_up_before_replacement(tmp_path, window, monkeypatch, backup_fails):
    songs = _load(window, tmp_path, ["Song.mid", "Other.mid"])
    window.backup_checkbox.setChecked(True)
    window.fileCreateTagSidecarsAction.setChecked(True)
    window.settings.setValue(window.SETTING_WRITE_METADATA_SUMMARY, True)
    previous = {}
    for name in ("Song.tags.txt", "Other.tags.txt", "metadata_summary.txt"):
        path = tmp_path / name
        previous[path] = b"manually edited " + name.encode()
        path.write_bytes(previous[path])
    if backup_fails:
        real_copy = main_window.copy_file_backup

        def fail(source, destination):
            if Path(source).name == "Other.tags.txt":
                raise OSError("backup failed")
            return real_copy(source, destination)

        monkeypatch.setattr(main_window, "copy_file_backup", fail)
    window.save_pending_changes()
    assert {song: song.read_bytes() for song in songs} == songs
    if backup_fails:
        assert "backup failed" in str(window._test_errors)
        assert {path: path.read_bytes() for path in previous} == previous
    else:
        assert not window._test_errors
        for path, data in previous.items():
            assert (tmp_path / "backup" / path.name).read_bytes() == data
            assert path.read_bytes() != data
        assert (tmp_path / "Song.tags.txt").read_bytes().startswith(b"\xef\xbb\xbfTIT2=Song 1\r\n")
