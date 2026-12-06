"""Regenerating PIANODIR preserves catalog titles without changing song bytes."""

from pathlib import Path

import pytest

from aps_midi_prep_tool_app import floppy_image
from aps_midi_prep_tool_app.eseq_pianodir import (
    PIANODIR_HEADER, PianodirTrackEntry, build_eseq_order_key_from_path,
    build_pianodir_bytes,
)
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyImageSession, create_floppy_images_from_files,
)
from aps_midi_prep_tool_app.yamaha_catalogs import yamaha_metadata_from_pianodir_bytes
from test_eseq_metadata_preservation import _external_eseq


RAW_TITLE = b"    Caf\xe9   Song\x00opaque field".ljust(32, b" ")


@pytest.mark.parametrize("title_bytes", (None, b"", b"    Spaced   title", RAW_TITLE))
def test_catalog_title_override_changes_only_catalog_title_field(tmp_path, title_bytes):
    song = tmp_path / "ORIGINAL.FIL"
    original = _external_eseq()
    song.write_bytes(original)

    payload = build_pianodir_bytes([
        PianodirTrackEntry(song.name, str(song), "Ignored display title", catalog_title_bytes=title_bytes),
    ])

    record = payload[len(PIANODIR_HEADER):len(PIANODIR_HEADER) + 80]
    assert record[:0x30] == original[0x27:0x57]
    assert record[0x30:0x50] == (original[0x57:0x77] if title_bytes is None else title_bytes.ljust(32, b" "))
    assert song.read_bytes() == original


def test_catalog_title_override_rejects_oversized_field(tmp_path):
    song = tmp_path / "ORIGINAL.FIL"
    song.write_bytes(_external_eseq())
    with pytest.raises(ValueError, match="32 bytes"):
        build_pianodir_bytes([
            PianodirTrackEntry(song.name, str(song), "", catalog_title_bytes=b"x" * 33),
        ])


def test_catalog_title_capture_cancels_mtools_extraction_and_cleans_partial_files(tmp_path, monkeypatch):
    song = tmp_path / "ORIGINAL.FIL"
    song.write_bytes(_external_eseq())
    catalog = tmp_path / "PIANODIR.FIL"
    catalog.write_bytes(build_pianodir_bytes([PianodirTrackEntry(song.name, str(song), "")]))
    image = tmp_path / "source.img"
    create_floppy_images_from_files(
        [(str(path), path.name) for path in (song, catalog)], str(image), "img",
        DISK_FORMAT_BY_KEY["ibm.720"],
    )
    original = image.read_bytes()
    session = FloppyImageSession.load(image)
    requested = False
    extracted = []

    def cancelled():
        return requested

    def require_mtools(*_args):
        raise floppy_image.FloppyImageError("Use the mtools reader")

    def cancel_during_copy(args, _message, cancel_callback=None):
        nonlocal requested
        assert cancel_callback is cancelled
        partial = Path(args[-1])
        partial.write_bytes(b"partial catalog")
        extracted.append(partial)
        requested = True
        floppy_image._raise_if_cancelled(cancel_callback)

    monkeypatch.setattr(floppy_image, "_read_fat12_file_bytes", require_mtools)
    monkeypatch.setattr(session, "_run_mtools", cancel_during_copy)
    try:
        with pytest.raises(floppy_image.FloppyOperationCancelled):
            session.create_modified_image(generate_pianodir=True, cancel_callback=cancelled)
        assert extracted and not any(path.exists() for path in extracted)
        assert not list(Path(session.temp_dir).glob("modified_*.img"))
        assert image.read_bytes() == original
    finally:
        session.cleanup()


@pytest.mark.parametrize("clean_delivery", (False, True), ids=("save", "export"))
@pytest.mark.parametrize("operation", ("none", "rename", "case_rename", "order", "title", "replace", "delete_readd"))
def test_native_image_catalog_titles_follow_unchanged_songs_and_explicit_edits(
    tmp_path, clean_delivery, operation,
):
    song = tmp_path / "ORIGINAL.FIL"
    original = _external_eseq()
    song.write_bytes(original)
    catalog = tmp_path / "PIANODIR.FIL"
    catalog.write_bytes(build_pianodir_bytes([
        PianodirTrackEntry(song.name, str(song), "", catalog_title_bytes=RAW_TITLE),
    ]))
    image = tmp_path / "source.img"
    create_floppy_images_from_files(
        [(str(path), path.name) for path in (song, catalog)], str(image), "img",
        DISK_FORMAT_BY_KEY["ibm.720"],
    )
    originals = {path: path.read_bytes() for path in (song, catalog, image)}
    options = {}
    filename = song.name
    expected_song = original
    expected_title = RAW_TITLE
    if operation in {"rename", "case_rename"}:
        filename = "original.fil" if operation == "case_rename" else "RENAMED.FIL"
        options["renames"] = {song.name: filename}
    elif operation == "order":
        order = build_eseq_order_key_from_path("CHANGED.FIL")
        options["order_key_edits"] = {song.name: order}
        expected_song = original[:0x27] + order + original[0x33:]
    elif operation in {"title", "replace", "delete_readd"}:
        expected_title = b"Explicit replacement title".ljust(32, b" ")
        expected_song = original[:0x57] + expected_title + original[0x77:]
        if operation == "title":
            options["title_edits"] = {song.name: expected_title.decode("ascii").rstrip()}
        else:
            replacement = tmp_path / "replacement.fil"
            replacement.write_bytes(expected_song)
            if operation == "replace":
                options["replacements"] = {song.name: str(replacement)}
            else:
                options["deletes"] = {song.name}
                options["additions"] = {song.name: str(replacement)}

    session = FloppyImageSession.load(image)
    try:
        modified = session.create_modified_image(
            **options, generate_pianodir=True, clean_eseq_delivery=clean_delivery,
        )
        saved = FloppyImageSession.load(modified)
        try:
            assert filename in {entry.path for entry in saved.list_entries().entries}
            assert Path(saved.extract_file(filename)).read_bytes() == expected_song
            payload = Path(saved.extract_file("PIANODIR.FIL")).read_bytes()
            metadata = yamaha_metadata_from_pianodir_bytes(payload)
            assert len(metadata.songs) == 1
            # The catalog stores the raw short name; lowercase FAT display
            # flags are separate directory metadata, absent from PIANODIR.
            assert metadata.songs[0].filename.casefold() == filename.casefold()
            assert metadata.songs[0].pianodir_title_bytes == expected_title
        finally:
            saved.cleanup()
    finally:
        session.cleanup()
    assert {path: path.read_bytes() for path in originals} == originals
