"""Windows-generated names are also valid ordinary FAT12 song paths."""

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from test_eseq_image_contents import _midi
from test_fat12_block_listing_directories import _disk
from test_image_edit_integrity import FORMAT, _make_image


@pytest.mark.parametrize("folder,filename", [
    ("SET1/SYSTEM~1", "SONG.MID"),
    ("SET1/System Volume Information", "SONG.MID"),
    ("SYSTEM~1", "SONG.MID"),
    ("SYSTEM~1", "WPSETT~1.DAT"),
    ("", "WPSETTINGS.DAT"),
    ("SET1", "INDEXE~1"),
])
def test_ordinary_metadata_lookalikes_are_included_and_verified(tmp_path, folder, filename):
    source = _make_image(tmp_path, {"VISIBLE.MID": _midi()})
    delivered = tmp_path / "delivered.img"
    delivered.write_bytes(source.read_bytes())
    parent = ""
    for component in folder.split("/") if folder else ():
        parent = f"{parent}/{component}" if parent else component
        image._run_command(
            [image._require_command("mmd"), "-i", str(source), image.mtools_path(parent)],
            "Could not create the test directory",
        )
    host = tmp_path / "song.mid"
    host.write_bytes(_midi().replace(b"<", b"@"))
    song_path = f"{folder}/{filename}" if folder else filename
    image._copy_host_file_into_image(source, host, song_path)
    assert {item.path for item in image.read_image_listing(source).entries} == {"VISIBLE.MID", song_path}
    assert image._read_fat12_file_bytes(source, song_path) == host.read_bytes()
    assert image.verify_image_payloads(source, source, FORMAT)["files_verified"] == 2
    with pytest.raises(image.FloppyImageError, match="missing files") as error:
        image.verify_image_payloads(delivered, source, FORMAT)
    assert song_path in str(error.value)
    if folder == "SET1/SYSTEM~1" and image._find_gw():
        hfe = delivered.with_suffix(".hfe")
        image._gw_convert(str(delivered), str(hfe), FORMAT.key)
        with pytest.raises(image.FloppyImageError, match="SYSTEM~1/SONG.MID"):
            image.verify_image_payloads(hfe, source, FORMAT)


def test_real_windows_metadata_stays_out_of_editor_but_is_still_verified(tmp_path):
    path, data, geometry = _disk(tmp_path, 0)
    assert [item.path for item in image.read_image_listing(path).entries] == ["SONG.MID"]
    delivered = tmp_path / "delivered.img"
    offset = image._cluster_offset(geometry, 4)
    data[offset] ^= 1
    delivered.write_bytes(data)
    with pytest.raises(image.FloppyImageError, match="contents differ"):
        image.verify_image_payloads(delivered, path, FORMAT)
