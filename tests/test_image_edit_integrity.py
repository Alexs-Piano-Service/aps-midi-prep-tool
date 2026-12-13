"""Check intended file identities and folder-local catalogs on real FAT12 images."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import (
    PianodirMetadata, PianodirTrackEntry, build_pianodir_bytes, parse_pianodir_metadata,
)
from aps_midi_prep_tool_app.yamaha_catalogs import yamaha_metadata_from_pianodir_bytes
from test_eseq_output_filtering import window
from test_save_as_overwrite import _song


FORMAT = image.DISK_FORMAT_BY_KEY["ibm.720"]


def _make_image(tmp_path, files):
    source = tmp_path / "source.img"
    image.create_blank_floppy_image(source, FORMAT)
    for parent in sorted({path.rpartition("/")[0] for path in files} - {""}):
        image._run_command(
            [image._require_command("mmd"), "-i", str(source), image.mtools_path(parent)],
            "Could not create test folder",
        )
    for name, payload in files.items():
        host = tmp_path / "payload.bin"
        host.write_bytes(payload)
        image._copy_host_file_into_image(source, host, name)
    return source


def _contents(session):
    return {entry.path: Path(session.extract_file(entry.path)).read_bytes()
            for entry in session.list_entries().entries}


@pytest.mark.parametrize("extension", ["img", "hfe"])
def test_delete_bracketed_vfat_song_preserves_similar_names_after_reopening(tmp_path, extension):
    files = {f"Song {suffix}.mid": _song(suffix, note)
             for note, suffix in enumerate(("1", "2", "[12]"), 60)}
    source = _make_image(tmp_path, files)
    if extension == "hfe":
        if not image._find_gw():
            pytest.skip("Greaseweazle is required")
        hfe = source.with_suffix(".hfe")
        image._gw_convert(str(source), str(hfe), FORMAT.key)
        source = hfe
    session = image.FloppyImageSession.load(source)
    try:
        assert _contents(session) == files
        session.commit_to_source(deletes={"Song [12].mid"})
    finally:
        session.cleanup()
    reopened = image.FloppyImageSession.load(source)
    try:
        del files["Song [12].mid"]
        assert _contents(reopened) == files
    finally:
        reopened.cleanup()


def test_mcopy_extraction_fallback_reads_brackets_literally(tmp_path, monkeypatch):
    name = "Song [12].mid"
    payload = _song("Correct", 70)
    source = _make_image(tmp_path, {name: payload, "Song 1.mid": _song("Wrong", 61)})
    session = image.FloppyImageSession.load(source)

    def require_mcopy(*args):
        raise image.FloppyImageError("Use the mtools reader")

    try:
        monkeypatch.setattr(image, "_read_fat12_file_bytes", require_mcopy)
        assert Path(session.extract_file(name)).read_bytes() == payload
    finally:
        session.cleanup()


@pytest.mark.parametrize("destination", ["Recovered song.mid", "Café.mid"])
def test_mcopy_fallback_to_host_path_with_or_without_staging(tmp_path, monkeypatch, destination):
    payload = _song("Recovered", 70)
    source = _make_image(tmp_path, {"SONG.MID": payload})
    session = image.FloppyImageSession.load(source)
    output = tmp_path / "Output [12]" / destination
    output.parent.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(image.tempfile, "tempdir", str(staging))

    def require_mcopy(*args):
        raise image.FloppyImageError("Use the mtools reader")

    try:
        monkeypatch.setattr(image, "_read_fat12_file_bytes", require_mcopy)
        session._extract_from_image(session.working_img_path, "SONG.MID", output)
        assert output.read_bytes() == payload
        assert not list(staging.iterdir())
    finally:
        session.cleanup()


def test_ambiguous_short_alias_stops_before_deletion(tmp_path, monkeypatch):
    name = "Song [12].mid"
    source = _make_image(tmp_path, {name: _song("First", 60), "OTHER.MID": _song("Second", 61)})
    directory, slots = image._fat12_directory_slots(source, "")
    entries = {item["name"]: item for item in image._iter_fat_directory_entries(directory)}
    with source.open("r+b") as handle:
        handle.seek(slots[entries["OTHER.MID"]["offset"] // 32])
        handle.write(entries[name]["short_name_bytes"])
    before = source.read_bytes()
    session = image.FloppyImageSession.load(source)
    try:
        monkeypatch.setattr(session, "_run_mtools", lambda *a, **kw: pytest.fail("Ambiguous alias reached mtools"))
        with pytest.raises(image.AmbiguousDosFilenameError):
            session.commit_to_source(deletes={name})
        assert source.read_bytes() == before
    finally:
        session.cleanup()


@pytest.mark.parametrize("operation", ["delete", "rename", "title", "replace", "add"])
def test_nested_brackets_select_exact_folder_and_song(tmp_path, operation):
    files = {f"Album {album}/Song {song}.mid": _song(f"{album} {song}", 60 + i * 3 + j)
             for i, album in enumerate(("1", "2", "[12]"))
             for j, song in enumerate(("1", "2", "[12]"))}
    path = "Album [12]/Song [12].mid"
    replacement = tmp_path / "new.mid"
    replacement.write_bytes(_song("Replacement", 79))
    if operation == "add":
        del files[path]
    source = _make_image(tmp_path, files)
    session = image.FloppyImageSession.load(source)
    try:
        options = {
            "delete": {"deletes": {path}},
            "rename": {"renames": {path: "Album [12]/New [12].mid"}},
            "title": {"title_edits": {path: "Changed"}},
            "replace": {"replacements": {path: str(replacement)}},
            "add": {"additions": {path: str(replacement)}},
        }[operation]
        session.commit_to_source(**options)
        if operation == "delete":
            del files[path]
        elif operation == "rename":
            files["Album [12]/New [12].mid"] = files.pop(path)
        elif operation == "title":
            files[path] = _song("Changed", 68)
        else:
            files[path] = replacement.read_bytes()
        assert _contents(session) == files
    finally:
        session.cleanup()


@pytest.mark.parametrize("fault", ["wrong deletion", "silent success", "damaged neighbor"])
def test_unexpected_mtools_effects_abort_publication(tmp_path, monkeypatch, fault):
    files = {"ONE.MID": _song("One", 60), "TWO.MID": _song("Two", 69)}
    source = _make_image(tmp_path, files)
    before = source.read_bytes()
    session = image.FloppyImageSession.load(source)
    run = session._run_mtools

    def broken(args, message, **kwargs):
        if fault == "silent success":
            return
        if fault == "wrong deletion":
            args[-1] = image.mtools_path("TWO.MID")
        run(args, message, **kwargs)
        if fault == "damaged neighbor":
            private = Path(args[args.index("-i") + 1])
            private.write_bytes(private.read_bytes().replace(files["TWO.MID"], files["ONE.MID"]))

    monkeypatch.setattr(session, "_run_mtools", broken)
    try:
        with pytest.raises(image.FloppyImageError, match="verification"):
            session.commit_to_source(deletes={"ONE.MID"})
        assert source.read_bytes() == before
        assert _contents(session) == files
        assert not list(Path(session.temp_dir).glob("modified_*.img"))
    finally:
        session.cleanup()


@pytest.mark.parametrize("length", [190, 227, 255])
def test_long_vfat_song_can_be_extracted_and_edited(tmp_path, length):
    name = "A" * (length - 4) + ".mid"
    payload = _song("Before", 65)
    source = _make_image(tmp_path, {name: payload})
    session = image.FloppyImageSession.load(source)
    try:
        assert Path(session.extract_file(name)).read_bytes() == payload
        session.commit_to_source(title_edits={name: "After"})
        assert _contents(session) == {name: _song("After", 65)}
    finally:
        session.cleanup()


def _catalog_image(tmp_path):
    files = {}
    for index, directory in enumerate(("", "BACKUP/")):
        name = directory + "SONG.FIL"
        title = ("Root", "Backup")[index]
        song = tmp_path / "SONG.FIL"
        song.write_bytes(convert_midi_bytes_to_eseq_bytes(_song(title, 60 + index), title_override=title))
        files[name] = song.read_bytes()
        catalog = bytearray(build_pianodir_bytes(
            [PianodirTrackEntry(name, str(song), title)],
            metadata=PianodirMetadata(disk_title=title),
        ))
        catalog[-1] = 0xA5  # Unrelated catalogs must survive byte-for-byte.
        files[directory + "PIANODIR.FIL"] = bytes(catalog)
    return _make_image(tmp_path, files), files


@pytest.mark.parametrize("folders", [("",), ("BACKUP/",), ("", "BACKUP/")])
def test_title_edits_rebuild_only_the_affected_catalogs(tmp_path, folders):
    source, original = _catalog_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    try:
        session.commit_to_source(
            title_edits={folder + "SONG.FIL": "Changed " + str(i) for i, folder in enumerate(folders)},
            generate_pianodir=True,
            pianodir_metadata=parse_pianodir_metadata(original["PIANODIR.FIL"]),
        )
        result = _contents(session)
        assert set(result) == set(original)
        for folder in ("", "BACKUP/"):
            catalog = folder + "PIANODIR.FIL"
            if folder not in folders:
                assert result[catalog] == original[catalog]
                assert result[folder + "SONG.FIL"] == original[folder + "SONG.FIL"]
            else:
                assert parse_pianodir_metadata(result[catalog]) == parse_pianodir_metadata(original[catalog])
                song, = yamaha_metadata_from_pianodir_bytes(result[catalog]).songs
                assert song.filename == "SONG.FIL"
                assert song.title == "Changed " + str(folders.index(folder))
    finally:
        session.cleanup()


@pytest.mark.parametrize("folder", ["", "BACKUP/"])
def test_editor_keeps_folder_labels_and_capacity_when_saving_a_title(window, tmp_path, monkeypatch, folder):
    source, original = _catalog_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window.disengage_preparation_profile()
    window.pendingImageTitleEdits[folder + "SONG.FIL"] = "Changed"
    assert window.loadedImagePianodirMetadata.disk_title == "Root"
    free = window._pending_image_space_remaining()
    monkeypatch.setattr(window, "_original_write_is_allowed", lambda: True)
    window.save_image_changes()
    assert window.image_session.list_entries().free_space == free
    result = _contents(window.image_session)
    untouched = "" if folder else "BACKUP/"
    for name in ("SONG.FIL", "PIANODIR.FIL"):
        assert result[untouched + name] == original[untouched + name]
    catalog = result[folder + "PIANODIR.FIL"]
    song, = yamaha_metadata_from_pianodir_bytes(catalog).songs
    assert song.title == "Changed"
    assert parse_pianodir_metadata(catalog).disk_title == ("Backup" if folder else "Root")


def test_move_song_updates_both_catalogs_and_clears_last_record(tmp_path):
    source, original = _catalog_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    try:
        session.commit_to_source(
            renames={"BACKUP/SONG.FIL": "OTHER.FIL"}, generate_pianodir=True,
        )
        result = _contents(session)
        assert result["OTHER.FIL"] == original["BACKUP/SONG.FIL"]
        assert not yamaha_metadata_from_pianodir_bytes(result["BACKUP/PIANODIR.FIL"]).songs
        records = yamaha_metadata_from_pianodir_bytes(result["PIANODIR.FIL"]).songs
        assert {record.filename: record.title for record in records} == {"SONG.FIL": "Root", "OTHER.FIL": "Backup"}
    finally:
        session.cleanup()


def test_clean_delivery_writes_one_catalog_for_each_song_folder(tmp_path):
    source, original = _catalog_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    try:
        output = tmp_path / "out.img"
        session.export_to(output, "img", generate_pianodir=True)
        for folder in ("", "BACKUP/"):
            name = folder + "PIANODIR.FIL"
            catalog = image._read_fat12_file_bytes(output, name)
            song, = yamaha_metadata_from_pianodir_bytes(catalog).songs
            assert song.filename == "SONG.FIL"
            assert parse_pianodir_metadata(catalog) == parse_pianodir_metadata(original[name])
    finally:
        session.cleanup()
