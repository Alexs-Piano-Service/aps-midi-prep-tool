"""FAT directory damage must neither truncate songs nor append other files."""

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from aps_midi_prep_tool_app.eseq_converter import (
    ESEQ_CONTAINER_CLAVINOVA_MDA, convert_midi_bytes_to_eseq_bytes,
)
from test_eseq_image_contents import _midi
from test_floppy_nested_recovery import _nested_fragmented_image
from test_image_edit_integrity import _make_image


def _mda(notes):
    track = b"\x00\x90\x3C\x50\x01\x80\x3C\x00" * notes + b"\x00\xFF\x2F\x00"
    midi = _midi()[:18] + len(track).to_bytes(4, "big") + track
    return convert_midi_bytes_to_eseq_bytes(
        midi, filename_hint="ORIG.MDA", container_variant=ESEQ_CONTAINER_CLAVINOVA_MDA,
    )


def _damage(path, name, field, value):
    parent, _, leaf = name.rpartition("/")
    directory, slots = image._fat12_directory_slots(path, parent)
    entry = image._find_fat12_entry(directory, leaf, original_path=name)
    with path.open("r+b") as handle:
        handle.seek(slots[entry["offset"] // 32] + field)
        handle.write(value)


@pytest.mark.parametrize("notes,size", [(1, 98), (8, 154)])
def test_mda_carving_uses_total_length_preserving_actual_short_and_long_songs(tmp_path, notes, size):
    song = _mda(notes)
    assert len(song) == size
    neighbor = b"independent recording" * 4096
    for data in (song, song + neighbor):
        candidate, = image._carve_recovery_files_from_bytes(data)
        assert candidate.data == song
        assert candidate.image_path == "ORIG.MDA"
    # The independent FAT name differs from the original embedded name.
    source = _make_image(tmp_path, {"ACTUAL.MDA": song, "OTHER.BIN": neighbor, "BROKEN.DAT": b"!"})
    _damage(source, "BROKEN.DAT", 26, b"\x00\x00")
    original = source.read_bytes()
    session = image.FloppyImageSession.recover("image", str(source))
    try:
        assert image._fat12_edit_payloads(session.working_img_path) == {"ACTUAL.MDA": song}
    finally:
        session.cleanup()
    assert source.read_bytes() == original


@pytest.mark.parametrize("parent", ["", "MUSIC/"])
@pytest.mark.parametrize("damage", ["size", "zero-size", "premature-end"])
def test_recovery_supplements_partial_directory_with_intact_allocated_songs(tmp_path, parent, damage):
    songs = {parent + name: _midi().replace(b"<", bytes([note]))
             for note, name in enumerate(("A.MID", "B.MID", "C.MID"), 60)}
    other = b"Keep this file, too."
    source = _make_image(tmp_path, {"INFO.BIN": other, **songs})
    if damage == "premature-end":
        _damage(source, parent + "B.MID", 0, b"\x00")
    else:
        _damage(source, parent + "B.MID", 28, (10 if damage == "size" else 0).to_bytes(4, "little"))
    original = source.read_bytes()
    session = image.FloppyImageSession.recover("image", str(source))
    try:
        files = image._fat12_edit_payloads(session.working_img_path)
        assert files.pop("INFO.BIN") == other
        assert sorted(files.values()) == sorted(songs.values())
        assert files[parent + "A.MID"] == songs[parent + "A.MID"]
        assert "allocated data" in session.repair_note
        if damage != "premature-end":
            assert files == songs
    finally:
        session.cleanup()
    assert source.read_bytes() == original


def test_healthy_directory_does_not_restore_free_cluster_remnants(tmp_path):
    files = {"GOOD.MID": _midi(), "SIBLING.BIN": b"untouched"}
    source = _make_image(tmp_path, files)
    data, geometry, fat, _ = image._read_fat12_image_context(source)
    unused = next(c for c in range(2, 20) if not image._fat12_next_cluster(fat, c))
    offset = image._cluster_offset(geometry, unused)
    source.write_bytes(data[:offset] + _midi() + data[offset + len(_midi()):])
    session = image.FloppyImageSession.recover("image", str(source))
    try:
        assert image._fat12_edit_payloads(session.working_img_path) == files
    finally:
        session.cleanup()


@pytest.mark.parametrize("kind", ["MIDI", "E-SEQ"])
@pytest.mark.parametrize("damage", ["size", "premature-end"])
def test_fragmented_song_and_directory_are_reconnected_without_adjacent_clusters(tmp_path, kind, damage):
    source, data, geometry, payload, name, entry = _nested_fragmented_image(tmp_path, kind)
    data[geometry.root_offset + 32] = 0xE5  # Remove the fixture's unrelated invalid entry.
    if damage == "size":
        data[entry + 28:entry + 32] = (10).to_bytes(4, "little")
    else:
        data[entry] = 0
    source.write_bytes(data)
    session = image.FloppyImageSession.recover("image", str(source))
    try:
        files = image._fat12_edit_payloads(session.working_img_path)
        # Only the MIDI track chunks can be confirmed once the trailer size is lost.
        assert list(files.values()) == [payload.removesuffix(b"Opaque trailer")]
        if damage == "size":
            assert name in files
    finally:
        session.cleanup()
    assert source.read_bytes() == data
