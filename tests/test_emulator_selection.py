"""Emulator discovery, catalog matching and packing use the selected songs."""

import hashlib
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import emulator_image_builder as builder
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import PIANODIR_FILENAME, build_pianodir_bytes
from aps_midi_prep_tool_app.floppy_image import create_blank_floppy_image, read_image_listing
from aps_midi_prep_tool_app.smart_pianosoft import parse_smart_pianosoft_song_catalog
from test_emulator_image_builder import (
    _disk_format, _image_files, _image_songs_and_metadata, _midi_bytes,
    _write_eseq_catalog_album, _write_index_csv, _write_mng_catalogs,
)
from test_prepared_image_delivery import _song, window


@pytest.mark.parametrize("layout", ["fill", "folders"])
def test_marked_backups_are_opt_in_and_unmarked_album_remains_visible(window, tmp_path, layout):
    source = tmp_path / "collection"
    source.mkdir()
    song = source / "Song.mid"
    song.write_bytes(_midi_bytes("Original"))
    window.backup_checkbox.setChecked(True)
    assert window._create_backup_if_enabled(str(song)) is None
    song.write_bytes(_midi_bytes("Edited"))
    backup = source / "backup"
    copies = backup / "copies"
    copies.mkdir()
    (copies / song.name).write_bytes(_midi_bytes("Older"))
    own_album = source / "Another folder" / "backup"
    own_album.mkdir(parents=True)
    (own_album / song.name).write_bytes(_midi_bytes("Other album"))
    assert set(builder.discover_midi_files(backup)) == {str(backup / song.name), str(copies / song.name)}

    for include in (False, True):
        result = builder.build_emulator_disk_images(
            source, tmp_path / str(include), disk_layout=layout, output_content="midi", output_ext="img",
            **({"include_backups": True} if include else {}),
        )
        titles = [title for path in result.output_paths for title in _image_songs_and_metadata(path, "midi")[0]]
        assert set(titles) == {"Edited", "Other album"} | ({"Original", "Older"} if include else set())
        assert result.images_created == (len(titles) if layout == "folders" else 1)


@pytest.mark.parametrize("reference", [
    {"output_folder": "album", "output_file": "Song.mid"},
    {"output_file": "album/Song.mid"},
    {"source_path": r"album\Song.mid", "output_file": "Song.mid"},
])
def test_qualified_index_row_does_not_also_title_the_root_song(tmp_path, reference):
    source = tmp_path / "collection"
    album = source / "album"
    album.mkdir(parents=True)
    (source / "Song.mid").write_bytes(_song("Root", 60))
    (album / "Song.mid").write_bytes(_song("Nested", 65))
    _write_index_csv(source, [{**reference, "title": "Indexed"}])
    result = builder.build_emulator_disk_images(
        source, tmp_path / "images", output_content="midi", output_ext="img", generate_yamaha_catalogs=True,
    )
    tracks = parse_smart_pianosoft_song_catalog(_image_files(result.output_paths[0])["PSONG.MNG"])
    assert [track.title for track in tracks] == ["Root", "Indexed"]
    # Excluding nested folders cannot make the unrelated root song a match.
    assert builder._load_index_title_overrides(source, [str(source / "Song.mid")]) == {}


def test_bare_index_filename_only_falls_back_to_one_song(tmp_path):
    _write_index_csv(tmp_path, [{"output_file": "Song.mid", "source_path": "Old/Original.FIL", "title": "Indexed"}])
    songs = [str(tmp_path / album / "Song.mid") for album in ("First", "Second")]
    assert builder._load_index_title_overrides(tmp_path, songs) == {}
    assert builder._load_index_title_overrides(tmp_path, songs[:1]) == {songs[0]: "Indexed"}


def test_index_hash_cannot_disambiguate_identical_songs(tmp_path):
    data = _midi_bytes("Original")
    for name in ("A.mid", "B.mid"):
        (tmp_path / name).write_bytes(data)
    _write_index_csv(tmp_path, [
        {"output_file": "A.mid", "title": "Known"},
        {"output_file": "Missing.mid", "sha256": hashlib.sha256(data).hexdigest(), "title": "Ambiguous"},
    ])
    songs = builder.discover_song_files(tmp_path)
    assert builder._load_index_title_overrides(tmp_path, songs) == {str(tmp_path / "A.mid"): "Known"}


@pytest.mark.parametrize("exact", [True, False])
def test_catalog_stem_never_claims_a_second_performance(tmp_path, exact):
    source = tmp_path / "album"
    source.mkdir()
    _write_mng_catalogs(source, "Album", [("Song.mid", "Catalog")])
    (source / "Song.fil").write_bytes(convert_midi_bytes_to_eseq_bytes(_song("E-SEQ", 67)))
    (source / ("Song.mid" if exact else "Song.midi")).write_bytes(_song("MIDI", 60))
    result = builder.build_emulator_disk_images(
        source, tmp_path / "images", output_content="midi", output_ext="img", generate_yamaha_catalogs=True,
    )
    tracks = parse_smart_pianosoft_song_catalog(_image_files(result.output_paths[0])["PSONG.MNG"])
    assert [track.title for track in tracks] == ["E-SEQ", "Catalog" if exact else "MIDI"]


@pytest.mark.parametrize("layout", ["fill", "folders"])
@pytest.mark.parametrize("shuffle", [False, True])
def test_source_pianodir_order_applies_before_midi_disk_splits_unless_shuffled(
    tmp_path, monkeypatch, layout, shuffle,
):
    source = tmp_path / "songs"
    tracks = _write_eseq_catalog_album(source)
    (source / PIANODIR_FILENAME).write_bytes(build_pianodir_bytes(reversed(tracks)))
    # Only one song and two generated catalogs fit above the reserve.
    blank = tmp_path / "blank.img"
    create_blank_floppy_image(blank, _disk_format())
    listing = read_image_listing(blank)
    monkeypatch.setattr(builder.random, "shuffle", lambda paths: paths.sort())
    result = builder.build_emulator_disk_images(
        source, tmp_path / "images", output_content="midi", output_ext="img", disk_layout=layout,
        generate_yamaha_catalogs=True, shuffle=shuffle, include_song_lists=True,
        safety_margin_bytes=listing.free_space - 3 * listing.cluster_size,
    )
    assert result.images_created == 2
    expected = ["Embedded 1", "Embedded 2"] if shuffle else ["Embedded 2", "Embedded 1"]
    for path, title in zip(result.output_paths, expected):
        files = _image_files(path)
        song, = parse_smart_pianosoft_song_catalog(files["PSONG.MNG"])
        assert song.title == title and song.filename in files
        assert _image_songs_and_metadata(path, "midi")[0] == [title]
    report = Path(result.song_list_path).read_text(encoding="utf-8")
    assert report.index(expected[0]) < report.index(expected[1])
