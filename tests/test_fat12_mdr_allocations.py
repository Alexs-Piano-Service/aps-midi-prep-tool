"""MDR compatibility must not turn unrelated corrupt chains into file contents."""

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from test_fat12_directory_cycles import _directory_entry, _set_fat
from test_fat12_mirror_validation import _fragmented_image, _no_external_fallback, _set_fat as _set_copy_fat


def _mixed_image(tmp_path):
    source, data, geometry, song = _fragmented_image(tmp_path)
    mdr = bytes(256) + b"\x90\x3c\x50\x80\x3c\x00"
    _set_fat(data, geometry, 6, 0xfff)
    data[geometry.root_offset + 32:geometry.root_offset + 64] = image._dos_directory_entry(
        b"MDR_00  EVT", 6, len(mdr),
    )
    start = image._cluster_offset(geometry, 6)
    data[start:start + len(mdr)] = mdr
    return source, data, geometry, song, mdr


@pytest.mark.parametrize("suffix", [b"MID", b"FIL"])
@pytest.mark.parametrize("following", [0xfff, 2, 0, 0xff7, 0xff0],
                         ids=["short-chain", "cycle", "free", "bad", "reserved"])
def test_mdr_file_does_not_enable_inference_for_unrelated_corrupt_file(
        tmp_path, monkeypatch, suffix, following):
    source, data, geometry, song, _mdr = _mixed_image(tmp_path)
    data[geometry.root_offset + 8:geometry.root_offset + 11] = suffix
    _set_fat(data, geometry, 2, following)
    source.write_bytes(data)
    _no_external_fallback(monkeypatch)
    name = "SONG." + suffix.decode()

    # Adjacent clusters are in bounds and unshared, but contain different data
    # from the fragmented song. The filename beside it cannot establish a chain.
    assert image._fat12_contiguous_file_bytes(data, geometry, 2, len(song)) != song
    with pytest.raises(image._Fat12CorruptionError, match="FAT12.*corrupt"):
        image.read_image_listing(source)
    working = tmp_path / "working.img"
    with pytest.raises(image._Fat12CorruptionError):
        image.prepare_yamaha_image(source, working)
    assert not working.exists()
    output = tmp_path / name
    session = object.__new__(image.FloppyImageSession)
    with pytest.raises(image._Fat12CorruptionError):
        session._extract_from_image(source, name, output)
    assert not output.exists()
    assert source.read_bytes() == data


def test_mixed_disk_keeps_verified_fragmented_midi_and_mdr_files(tmp_path):
    source, data, _geometry, song, mdr = _mixed_image(tmp_path)
    source.write_bytes(data)
    diagnostics = {}
    listing = image.read_image_listing(source, diagnostics=diagnostics)
    assert {entry.allocation_source for entry in listing.entries} == {"fat12_chain"}
    assert diagnostics["fat_copies_structurally_valid"] == [1, 2]
    assert diagnostics["fat_contiguous_fallback_files"] == []
    assert image._read_fat12_file_bytes(source, "SONG.MID") == song
    assert image._read_fat12_file_bytes(source, "MDR_00.EVT") == mdr


def test_mdr_neighbor_does_not_make_a_damaged_mirror_viable(tmp_path):
    source, data, geometry, song, _mdr = _mixed_image(tmp_path)
    _set_copy_fat(data, geometry, 0, 2, 0xfff)
    source.write_bytes(data)
    diagnostics = {}
    image.read_image_listing(source, diagnostics=diagnostics)
    assert diagnostics["fat_selected_copy"] == 2
    assert diagnostics["fat_copies_structurally_valid"] == [2]
    assert diagnostics["fat_copies_mdr_compatible"] == []
    assert "chain ended" in diagnostics["fat_copy_errors"][0]
    assert image._read_fat12_file_bytes(source, "SONG.MID") == song


def test_mdr_file_with_valid_fragmented_chain_uses_fat_not_adjacent_bytes(tmp_path):
    source, data, geometry, song, _mdr = _mixed_image(tmp_path)
    data[geometry.root_offset:geometry.root_offset + 11] = b"MDR_01  EVT"
    source.write_bytes(data)
    listing = image.read_image_listing(source)
    assert all(entry.allocation_source == "fat12_chain" for entry in listing.entries)
    assert image._read_fat12_file_bytes(source, "MDR_01.EVT") == song


@pytest.mark.parametrize("layout_index", [0, 2], ids=["720K", "1440K"])
@pytest.mark.parametrize("extension", [b"EVT", b"B00", b"R00", b"BAK"])
@pytest.mark.parametrize("reader", [
    pytest.param(image.read_image_listing, id="image"),
    # The POSIX physical reader must use the same bounded compatibility path
    # even without subdirectories; a regular file stands in for the device.
    pytest.param(
        image._read_fat12_block_device_listing,
        id="block-device",
        marks=pytest.mark.skipif(not hasattr(image.os, "pread"), reason="POSIX block-device reader"),
    ),
])
def test_supported_root_mdr_inference_is_preserved_and_identified(tmp_path, layout_index, extension, reader):
    source = tmp_path / "mdr.img"
    image._create_blank_fat12_image_from_layout(source, image._PROTECTED_FAT12_LAYOUTS[layout_index], "MDR")
    data = bytearray(source.read_bytes())
    geometry = image._geometry_from_boot_sector(data[:512])
    payload = bytes(256) + b"\x90\x3c\x50" * geometry.cluster_size
    data[geometry.root_offset:geometry.root_offset + 32] = image._dos_directory_entry(
        b"MDR_00  " + extension, 2, len(payload),
    )
    data[geometry.data_offset:geometry.data_offset + len(payload)] = payload
    source.write_bytes(data)  # Nonstandard MDR table: file clusters marked free.
    diagnostics = {}
    listing = reader(source, diagnostics=diagnostics)
    entry, = listing.entries
    assert entry.allocation_source == "mdr_contiguous"
    assert entry.allocation_note
    assert diagnostics["fat_copies_structurally_valid"] == []
    assert diagnostics["fat_copies_mdr_compatible"] == [1, 2]
    assert diagnostics["fat_contiguous_fallback_files"] == [entry.path]
    assert image._read_fat12_file_bytes(source, entry.path) == payload
    assert source.read_bytes() == data


@pytest.mark.parametrize("case", ["nested-midi", "nested-mdr", "unsupported-layout", "crosslink", "bounds"])
def test_mdr_inference_retains_location_geometry_and_allocation_protections(tmp_path, case):
    source, data, geometry, song, _mdr = _mixed_image(tmp_path)
    _set_fat(data, geometry, 2, 0xfff)
    if case.startswith("nested"):
        _set_fat(data, geometry, 8, 0xfff)
        name = b"SONG    MID" if case == "nested-midi" else b"MDR_01  EVT"
        start = image._cluster_offset(geometry, 8)
        data[start:start + 32] = image._dos_directory_entry(name, 2, len(song))
        data[geometry.root_offset:geometry.root_offset + 32] = _directory_entry("FOLDER", 8)
    else:
        data[geometry.root_offset:geometry.root_offset + 11] = b"MDR_01  EVT"
        if case == "unsupported-layout":
            # Valid FAT12 layout, but not one of the two known MDR layouts.
            data[19:21] = (geometry.total_sectors - 2).to_bytes(2, "little")
        elif case == "crosslink":
            data[geometry.root_offset + 32 + 26:geometry.root_offset + 32 + 28] = (3).to_bytes(2, "little")
        elif case == "bounds":
            _set_fat(data, geometry, 2, image._fat12_data_cluster_count(geometry) + 2)
    source.write_bytes(data)
    with pytest.raises(image._Fat12CorruptionError):
        image.read_image_listing(source)


@pytest.mark.parametrize("short_name,long_name", [
    (b"MDR_01  EVT", "Song.mid"),
    (b"SONG    MID", "MDR_01.EVT"),
])
def test_mdr_long_name_or_alias_cannot_disguise_an_unrelated_file(tmp_path, short_name, long_name):
    source, data, geometry, song, _mdr = _mixed_image(tmp_path)
    _set_fat(data, geometry, 2, 0xfff)
    lfn = bytearray(32)
    lfn[0], lfn[11], lfn[13] = 0x41, 0x0f, image._fat_lfn_checksum(short_name)
    encoded = (long_name.encode("utf-16-le") + b"\x00\x00").ljust(26, b"\xff")
    lfn[1:11], lfn[14:26], lfn[28:32] = encoded[:10], encoded[10:22], encoded[22:]
    mdr_entry = data[geometry.root_offset + 32:geometry.root_offset + 64]
    data[geometry.root_offset:geometry.root_offset + 96] = (
        lfn + image._dos_directory_entry(short_name, 2, len(song)) + mdr_entry
    )
    source.write_bytes(data)
    with pytest.raises(image._Fat12CorruptionError):
        image.read_image_listing(source)
