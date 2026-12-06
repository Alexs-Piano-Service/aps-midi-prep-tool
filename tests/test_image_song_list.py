"""Image song lists preserve source metadata and never prepare or write songs."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import floppy_image, image_song_list as song_list
from aps_midi_prep_tool_app.eseq_converter import (
    ESEQ_CONTAINER_CLAVINOVA_MDA, convert_midi_bytes_to_eseq_bytes,
)
from aps_midi_prep_tool_app.eseq_pianodir import (
    PIANODIR_HEADER, PianodirTrackEntry, build_music_dir_bytes, build_pianodir_bytes,
    update_eseq_order_key,
)
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyImageError, FloppyImageSession,
    FloppyOperationCancelled, create_floppy_images_from_files,
)
from aps_midi_prep_tool_app.smart_pianosoft import (
    build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
    update_smart_pianosoft_disk_title,
)


def _midi(title, *, prefix=b""):
    title = title.encode("latin1")
    track = (prefix + b"\x00\xff\x03" + bytes([len(title)]) + title
             + b"\x00\x90\x3c\x50\x83\x60\x80\x3c\x00\x00\xff\x2f\x00")
    return b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x01\xe0MTrk" + len(track).to_bytes(4, "big") + track


def _image(tmp_path, files, name="songs.img"):
    source_dir = tmp_path / (Path(name).stem + "_files")
    source_dir.mkdir()
    inputs = []
    for index, (relative, payload) in enumerate(files.items()):
        source = source_dir / f"{index}_{Path(relative).name}"
        source.write_bytes(payload)
        inputs.append((str(source), relative))
    image = tmp_path / name
    if any("/" in relative for _source, relative in inputs):
        floppy_image.create_blank_floppy_image(str(image), DISK_FORMAT_BY_KEY["ibm.720"])
        directories = {str(Path(relative).parent) for _source, relative in inputs if "/" in relative}
        for directory in sorted(directories):
            floppy_image._run_command(
                [floppy_image._require_command("mmd"), "-i", str(image), floppy_image.mtools_path(directory)],
                "Could not create test folder",
            )
        for source, relative in inputs:
            floppy_image._copy_host_file_into_image(str(image), source, relative)
    else:
        create_floppy_images_from_files(inputs, str(image), "img", DISK_FORMAT_BY_KEY["ibm.720"])
    return image


def _capture_sessions(monkeypatch):
    original_load = FloppyImageSession.load
    sessions = []

    def load(*args, **kwargs):
        session = original_load(*args, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(song_list.FloppyImageSession, "load", load)
    return sessions


def test_multiple_images_use_folder_catalog_titles_order_and_keep_sources(tmp_path, monkeypatch):
    psong = build_smart_pianosoft_song_catalog(b"", [
        build_smart_pianosoft_song_record("SECOND.MID", "    Second   title"),
        build_smart_pianosoft_song_record("FIRST.MID", "First catalog title"),
    ])
    first = _image(tmp_path, {
        "ALBUM/FIRST.MID": _midi("First embedded"),
        "ALBUM/SECOND.MID": _midi("Second embedded"),
        "ALBUM/THIRD.MID": _midi("  Third  embedded"),
        "ALBUM/PSONG.MNG": psong,
        "ALBUM/PDISK.MNG": update_smart_pianosoft_disk_title(b"", "An album"),
        "ALBUM/NOTES.TXT": b"Read me",
        "ROOT.MID": _midi("Root song"),
    }, "first.img")
    second = _image(tmp_path, {"SILENT.MID": _midi("")}, "second.img")
    original = {path: path.read_bytes() for path in (first, second)}
    sessions = _capture_sessions(monkeypatch)
    delivered, progress = [], []

    def completed(result):
        assert not Path(sessions[-1].temp_dir).exists()
        delivered.append(result)

    results = song_list.scan_image_song_lists(
        (first, second), result_callback=completed,
        progress_callback=lambda *args: progress.append(args),
    )

    assert tuple(delivered) == results
    assert [result.source_path for result in results] == [str(first), str(second)]
    assert not any(result.error or result.warnings for result in results)
    root, album = results[0].folders
    assert root.path == ""
    assert [(song.path, song.title) for song in root.songs] == [("ROOT.MID", "Root song")]
    assert album.path == "ALBUM" and album.album_title == "An album"
    assert [(song.path, song.title) for song in album.songs] == [
        ("ALBUM/SECOND.MID", "    Second   title"),
        ("ALBUM/FIRST.MID", "First catalog title"),
        ("ALBUM/THIRD.MID", "  Third  embedded"),
    ]
    assert [song.track_number for song in album.songs] == [1, 2, 3]
    assert album.catalog_files == ("ALBUM/PDISK.MNG", "ALBUM/PSONG.MNG")
    assert album.other_files == ("ALBUM/NOTES.TXT",)
    assert results[1].songs[0].title == "SILENT"
    assert results[1].songs[0].format_label == "MIDI Type 0"
    assert progress[-1][:2] == (200, 200)
    assert {path: path.read_bytes() for path in original} == original
    assert all(not Path(session.temp_dir).exists() for session in sessions)


def test_pianodir_metadata_and_title_take_precedence_over_embedded_title(tmp_path):
    eseq = convert_midi_bytes_to_eseq_bytes(_midi("Embedded title"))
    local = tmp_path / "original.fil"
    local.write_bytes(eseq)
    catalog = bytearray(build_pianodir_bytes([
        PianodirTrackEntry("SECOND.FIL", str(local), ""),
        PianodirTrackEntry("FIRST.FIL", str(local), ""),
    ], catalog_number="ABC123", disk_title="E-SEQ album"))
    offset = len(PIANODIR_HEADER) + 0x30
    catalog[offset:offset + 32] = b"    Catalog   title".ljust(32, b" ")
    image = _image(tmp_path, {"FIRST.FIL": eseq, "SECOND.FIL": eseq, "PIANODIR.FIL": bytes(catalog)})

    result, = song_list.scan_image_song_lists([image])

    assert not result.error and not result.warnings
    folder, = result.folders
    assert folder.album_title == "E-SEQ album"
    assert folder.catalog_number == "ABC-123"
    assert [(song.path, song.title, song.format_label) for song in folder.songs] == [
        ("SECOND.FIL", "    Catalog   title", "E-SEQ"),
        ("FIRST.FIL", "Embedded title", "E-SEQ"),
    ]


@pytest.mark.parametrize("include_sharp_s", [True, False])
def test_catalog_matching_keeps_distinct_dos_names_that_unicode_casefold_merges(tmp_path, include_sharp_s):
    first, second = tmp_path / "first.fil", tmp_path / "second.fil"
    first.write_bytes(convert_midi_bytes_to_eseq_bytes(_midi("First catalog title")))
    second.write_bytes(convert_midi_bytes_to_eseq_bytes(_midi("Second catalog title")))
    catalog = build_pianodir_bytes([
        PianodirTrackEntry("ß.FIL", str(first), ""),
        PianodirTrackEntry("SS.FIL", str(second), ""),
    ])
    files = {"B.FIL": second.read_bytes(), "PIANODIR.FIL": catalog}
    if include_sharp_s:
        files["A.FIL"] = first.read_bytes()
    image = _image(tmp_path, files)
    # Write the original OEM directory name bytes directly so host locale and
    # mtools Unicode uppercasing cannot change the distinct on-disk filenames.
    data, geometry, _fat, root = floppy_image._read_fat12_image_context(image)
    renamed = {b"A       FIL": b"\xe1       FIL", b"B       FIL": b"SS      FIL"}
    data = bytearray(data)
    for entry in floppy_image._iter_fat_directory_entries(root):
        name = renamed.get(entry["short_name_bytes"])
        if name is not None:
            start = geometry.root_offset + entry["offset"]
            data[start:start + 11] = name
    image.write_bytes(data)
    original = image.read_bytes()

    result, = song_list.scan_image_song_lists([image])

    assert not result.error
    if include_sharp_s:
        assert [(song.path, song.title) for song in result.songs] == [
            ("ß.FIL", "First catalog title"), ("SS.FIL", "Second catalog title"),
        ]
        assert not result.warnings
    else:
        assert [(song.path, song.title) for song in result.songs] == [("SS.FIL", "Second catalog title")]
        assert len(result.warnings) == 1 and "ß.FIL" in result.warnings[0]
    assert image.read_bytes() == original


def test_musicdir_slot_order_and_mda_filename_fallback(tmp_path):
    mda = convert_midi_bytes_to_eseq_bytes(
        _midi("MDA has no title"), filename_hint="SONG.MDA", container_variant=ESEQ_CONTAINER_CLAVINOVA_MDA,
    )
    local = tmp_path / "original.mda"
    local.write_bytes(mda)
    catalog = bytearray(build_music_dir_bytes([
        PianodirTrackEntry("FIRST.MDA", str(local), ""),
        PianodirTrackEntry("SECOND.MDA", str(local), ""),
    ]))
    catalog[0x60:0x62] = b"\x01\x00"
    image = _image(tmp_path, {"FIRST.MDA": mda, "SECOND.MDA": mda, "MUSIC.DIR": bytes(catalog)})

    result, = song_list.scan_image_song_lists([image])

    assert not result.error and not result.warnings
    assert [(song.path, song.title, song.track_number) for song in result.songs] == [
        ("SECOND.MDA", "SECOND", 1), ("FIRST.MDA", "FIRST", 2),
    ]


def test_uncataloged_eseq_songs_use_embedded_order_keys(tmp_path):
    files = {}
    for name, title, key in [("ALPHA.FIL", "Alpha", b"00000002FIL"), ("ZULU.FIL", "Zulu", b"00000001FIL")]:
        local = tmp_path / name
        local.write_bytes(convert_midi_bytes_to_eseq_bytes(_midi(title)))
        assert update_eseq_order_key(str(local), key) is None
        files[name] = local.read_bytes()
    image = _image(tmp_path, files)

    result, = song_list.scan_image_song_lists([image])

    assert [(song.path, song.title) for song in result.songs] == [("ZULU.FIL", "Zulu"), ("ALPHA.FIL", "Alpha")]


def test_pianodir_metadata_reader_failure_keeps_song_fallbacks(tmp_path, monkeypatch):
    local = tmp_path / "song.fil"
    local.write_bytes(convert_midi_bytes_to_eseq_bytes(_midi("Embedded title")))
    image = _image(tmp_path, {
        "SONG.FIL": local.read_bytes(),
        "PIANODIR.FIL": build_pianodir_bytes([PianodirTrackEntry("SONG.FIL", str(local), "")]),
    })

    def malformed(_data):
        raise ValueError("Unrecognized catalog metadata")

    monkeypatch.setattr(song_list, "yamaha_metadata_from_pianodir_bytes", malformed)

    result, = song_list.scan_image_song_lists([image])

    assert not result.error
    assert [song.title for song in result.songs] == ["Embedded title"]
    assert result.warnings == ("PIANODIR.FIL: Unrecognized catalog metadata",)


@pytest.mark.parametrize("escape", [b"\xf8", b"\xff"])
def test_valid_f7_escape_packets_do_not_prevent_title_reading(tmp_path, escape):
    image = _image(tmp_path, {"SONG.MID": _midi("  Escaped song", prefix=b"\x00\xf7\x01" + escape)})

    result, = song_list.scan_image_song_lists([image])

    assert not result.error and not result.warnings
    assert result.songs[0].title == "  Escaped song"


def test_malformed_catalog_and_song_warn_without_discarding_other_files_or_images(tmp_path):
    broken = _image(tmp_path, {
        "PSONG.MNG": b"invalid catalog", "BAD.MID": b"MThd\x00", "GOOD.MID": _midi("Good song"),
    }, "broken.img")
    invalid = tmp_path / "unreadable.img"
    invalid.write_bytes(b"not an image")
    good = _image(tmp_path, {"OK.MID": _midi("Next image")}, "good.img")

    first, error, last = song_list.scan_image_song_lists([broken, invalid, good])

    assert not first.error
    assert [song.title for song in first.songs] == ["BAD", "Good song"]
    assert any("PSONG.MNG" in warning for warning in first.warnings)
    assert any("BAD.MID" in warning for warning in first.warnings)
    assert error.error and error.source_path == str(invalid)
    assert last.songs[0].title == "Next image"


def test_missing_catalog_reference_is_reported_without_inventing_a_song(tmp_path):
    catalog = build_smart_pianosoft_song_catalog(b"", [
        build_smart_pianosoft_song_record("MISSING.MID", "Missing"),
    ])
    image = _image(tmp_path, {"PSONG.MNG": catalog, "ACTUAL.MID": _midi("Actual")})

    result, = song_list.scan_image_song_lists([image])

    assert [song.title for song in result.songs] == ["Actual"]
    assert len(result.warnings) == 1 and "MISSING.MID" in result.warnings[0]


def test_extraction_failure_is_local_and_cancellation_reaches_extractor(tmp_path, monkeypatch):
    image = _image(tmp_path, {"BAD.MID": _midi("Bad"), "GOOD.MID": _midi("Good")})
    original_extract = FloppyImageSession._extract_from_image
    cancelled = lambda: False
    calls = []

    def extract(self, source, path, dest, cancel_callback=None):
        calls.append(cancel_callback)
        if path == "BAD.MID":
            raise FloppyImageError("Unreadable file cluster")
        return original_extract(self, source, path, dest, cancel_callback=cancel_callback)

    monkeypatch.setattr(FloppyImageSession, "_extract_from_image", extract)
    sessions = _capture_sessions(monkeypatch)

    result, = song_list.scan_image_song_lists([image], cancel_callback=cancelled)

    assert all(callback is cancelled for callback in calls)
    assert [song.title for song in result.songs] == ["BAD", "Good"]
    assert result.warnings == ("BAD.MID: Unreadable file cluster",)
    assert not Path(sessions[0].temp_dir).exists()


def test_cancellation_during_extraction_cleans_session_and_keeps_completed_results(tmp_path, monkeypatch):
    first = _image(tmp_path, {"ONE.MID": _midi("One")}, "one.img")
    second = _image(tmp_path, {"TWO.MID": _midi("Two")}, "two.img")
    sessions = _capture_sessions(monkeypatch)
    original_extract = FloppyImageSession._extract_from_image
    cancelled = False
    delivered = []

    def extract(self, source, path, dest, cancel_callback=None):
        nonlocal cancelled
        if path == "TWO.MID":
            cancelled = True
        return original_extract(self, source, path, dest, cancel_callback=cancel_callback)

    monkeypatch.setattr(FloppyImageSession, "_extract_from_image", extract)

    with pytest.raises(FloppyOperationCancelled):
        song_list.scan_image_song_lists(
            [first, second], cancel_callback=lambda: cancelled, result_callback=delivered.append,
        )

    assert len(delivered) == 1 and delivered[0].songs[0].title == "One"
    assert len(sessions) == 2 and all(not Path(session.temp_dir).exists() for session in sessions)


def test_listing_failure_still_cleans_session(tmp_path, monkeypatch):
    image = _image(tmp_path, {"ONE.MID": _midi("One")})
    sessions = _capture_sessions(monkeypatch)
    monkeypatch.setattr(FloppyImageSession, "list_entries", lambda self: (_ for _ in ()).throw(ValueError("Bad directory")))

    result, = song_list.scan_image_song_lists([image])

    assert result.error == "Bad directory"
    assert len(sessions) == 1 and not Path(sessions[0].temp_dir).exists()


def test_cancellation_reaches_mtools_fallback_and_cleans_session(tmp_path, monkeypatch):
    image = _image(tmp_path, {"ONE.MID": _midi("One")})
    sessions = _capture_sessions(monkeypatch)
    cancelled = lambda: False
    calls = []

    def cannot_read_natively(*_args, **_kwargs):
        raise FloppyImageError("Use fallback")

    def mtools(self, args, message, cancel_callback=None):
        calls.append(cancel_callback)
        raise FloppyOperationCancelled("Cancelled while extracting")

    monkeypatch.setattr(floppy_image, "_read_fat12_file_bytes", cannot_read_natively)
    monkeypatch.setattr(FloppyImageSession, "_run_mtools", mtools)

    with pytest.raises(FloppyOperationCancelled, match="Cancelled while extracting"):
        song_list.scan_image_song_lists([image], cancel_callback=cancelled)

    assert calls == [cancelled]
    assert len(sessions) == 1 and not Path(sessions[0].temp_dir).exists()


def test_pre_cancelled_scan_does_not_load_any_image(monkeypatch):
    monkeypatch.setattr(FloppyImageSession, "load", lambda *_a, **_k: pytest.fail("Must not open a cancelled image"))

    with pytest.raises(FloppyOperationCancelled):
        song_list.scan_image_song_lists(["unused.img"], cancel_callback=lambda: True)

    assert song_list.scan_image_song_lists([]) == ()
