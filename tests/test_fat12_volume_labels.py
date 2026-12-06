"""Volume labels share directory slots, but are not filename candidates."""

from pathlib import Path
import shutil

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from aps_midi_prep_tool_app.eseq_pianodir import build_pianodir_bytes


RAW_NAME = b"PIANODIRFIL"
FILE_NAME = "PIANODIR.FIL"


@pytest.mark.parametrize("label_attributes", [0x08, 0x28])
@pytest.mark.parametrize("file_attributes", [0x20, 0x10], ids=["file", "directory"])
@pytest.mark.parametrize("name", [FILE_NAME, FILE_NAME.lower()], ids=["exact", "folded"])
@pytest.mark.parametrize("label_first", [True, False])
def test_filename_lookup_excludes_volume_labels(label_attributes, file_attributes, name, label_first):
    label = image._dos_directory_entry(RAW_NAME, 0, 0, label_attributes)
    file = image._dos_directory_entry(RAW_NAME, 2, 0, file_attributes)
    directory = label + file if label_first else file + label

    entry = image._find_fat12_entry(directory, name, original_path=name)

    assert entry["attr"] == file_attributes
    assert entry["cluster"] == 2
    assert image._find_fat12_entry(label, name, original_path=name) is None


@pytest.fixture
def labelled_image(tmp_path):
    source = tmp_path / "source.img"
    image._create_blank_fat12_image_from_layout(source, image._PROTECTED_FAT12_LAYOUTS[0], "PIANODIRFIL")
    payload = build_pianodir_bytes([], disk_title="Volume label collision")
    host = tmp_path / FILE_NAME
    host.write_bytes(payload)
    image._copy_host_file_into_image(source, host, FILE_NAME)

    # Add the colliding volume record after copying the file so construction
    # does not depend on the filename lookup being tested.
    data, geometry, _fat, root = image._read_fat12_image_context(source)
    entry, = image._iter_fat_directory_entries(root)
    assert entry["short_name_bytes"] == RAW_NAME
    label = image._dos_directory_entry(RAW_NAME, 0, 0, 0x08)
    data = bytearray(data)
    data[geometry.root_offset:geometry.root_offset + 64] = label + root[:32]
    source.write_bytes(data)
    return source, payload, label


def test_colliding_label_does_not_prevent_listing_or_native_extraction(labelled_image, monkeypatch):
    source, payload, _label = labelled_image
    original = source.read_bytes()
    listing = image.read_image_listing(source)
    assert [entry.path for entry in listing.entries] == [FILE_NAME]
    assert listing.entries[0].size == len(payload)
    session = image.FloppyImageSession.load(source)
    try:
        monkeypatch.setattr(session, "_run_mtools", lambda *_a, **_k: pytest.fail("Native extraction must succeed"))
        assert Path(session.extract_file(FILE_NAME)).read_bytes() == payload
        assert image._read_fat12_file_bytes(source, FILE_NAME.lower()) == payload
        assert source.read_bytes() == original
    finally:
        session.cleanup()


@pytest.mark.parametrize("operation", ["rename", "replace", "delete"])
def test_modification_preserves_colliding_volume_label(labelled_image, tmp_path, operation):
    source, payload, label = labelled_image
    original = source.read_bytes()
    replacement = tmp_path / "replacement.fil"
    replacement.write_bytes(build_pianodir_bytes([], disk_title="Replacement catalog"))
    session = image.FloppyImageSession.load(source)
    try:
        kwargs = {
            "rename": {"renames": {FILE_NAME: "RENAMED.FIL"}},
            "replace": {"replacements": {FILE_NAME: str(replacement)}},
            "delete": {"deletes": {FILE_NAME}},
        }[operation]
        modified = session.create_modified_image(**kwargs)
        listing = image.read_image_listing(modified)
        expected_name = "RENAMED.FIL" if operation == "rename" else FILE_NAME
        assert [entry.path for entry in listing.entries] == ([] if operation == "delete" else [expected_name])
        if operation != "delete":
            assert image._read_fat12_file_bytes(modified, expected_name) == (
                replacement.read_bytes() if operation == "replace" else payload
            )
        directory, _offsets = image._fat12_directory_slots(modified, "")
        labels = [directory[entry["offset"]:entry["offset"] + 32]
                  for entry in image._iter_fat_directory_entries(directory) if entry["attr"] & 0x08]
        assert labels == [label]
        assert source.read_bytes() == original
        assert Path(session.working_img_path).read_bytes() == original
    finally:
        session.cleanup()


def test_delivered_content_verification_ignores_colliding_label(labelled_image, tmp_path):
    source, payload, _label = labelled_image
    delivered = tmp_path / "delivered.img"
    shutil.copy2(source, delivered)
    disk_format = image.DISK_FORMAT_BY_KEY["ibm.720"]

    result = image.verify_image_payloads(delivered, source, disk_format)

    assert result["confidence"] == "contents_verified"
    assert result["files_verified"] == 1
    # Verification must still compare the file's contents, not the empty label.
    data = bytearray(delivered.read_bytes())
    data[data.index(payload)] ^= 1
    delivered.write_bytes(data)
    with pytest.raises(image.FloppyImageError, match="contents differ for PIANODIR.FIL"):
        image.verify_image_payloads(delivered, source, disk_format)
