"""Readable copied and printed reports omit catalog implementation details."""

from aps_midi_prep_tool_app.image_song_list import ImageSong, ImageSongFolder, ImageSongListResult
from aps_midi_prep_tool_app.song_list_report import render_image_song_list


def _song(title="Moon River", path="SONG.MID", number=1):
    return ImageSong(path, title, "MIDI Type 0", number)


def _album(*, songs=None, source="/private/long/location/album.img", **folder_values):
    folder = ImageSongFolder(
        "", album_title="Evening Songs", catalog_number="ABC-123",
        catalog_files=("PIANODIR.FIL", "PDISK.MNG", "PSONG.MNG", "MUSIC.DIR"),
        songs=tuple(songs) if songs is not None else (_song(),), **folder_values,
    )
    return ImageSongListResult(source, (folder,))


def test_album_heading_clean_numbered_titles_and_no_catalog_section():
    result = _album()

    report = render_image_song_list([result])

    assert report == "Evening Songs\nImage: album.img\nCatalog Number: ABC-123\n\n1. Moon River"
    for excluded in ("Catalog files", "PIANODIR.FIL", "PDISK.MNG", "PSONG.MNG", "MUSIC.DIR",
                     "SONG.MID", "MIDI Type 0", "/private/long/location"):
        assert excluded not in report


def test_filename_option_adds_secondary_line_without_format_codes():
    report = render_image_song_list([_album()], include_filenames=True)

    assert "1. Moon River\n   SONG.MID" in report
    assert "MIDI Type 0" not in report


def test_literal_user_text_is_preserved_without_markup_or_entities():
    folder = ImageSongFolder(
        "<folder>", album_title="<album & title>", catalog_number='"catalog"',
        songs=(_song('<script>alert("song")</script>', '<song>.MID'),),
        other_files=("<other>.TXT",),
    )
    result = ImageSongListResult("/private/<image>.img", (folder,), warnings=("Warning: <bad & worse>",))

    report = render_image_song_list([result], include_filenames=True)

    for literal in ("<folder>", "<album & title>", '"catalog"', '<script>alert("song")</script>',
                    "<song>.MID", "<other>.TXT", "<image>.img", "<bad & worse>"):
        assert literal in report
    assert "&lt;" not in report and "<html>" not in report


def test_title_spacing_is_cleaned_only_in_the_report():
    title = "    Leading   and repeated\t spaces in a title\x00  \n "
    album_title = "  Evening   Songs  "
    filename = "  SONG  NAME.MID"
    folder = ImageSongFolder(
        "", album_title=album_title, catalog_number="ABC-123",
        songs=(_song(title, filename),),
    )
    result = ImageSongListResult("/music/album.img", (folder,))

    report = render_image_song_list([result], include_filenames=True)

    assert report == (
        "Evening Songs\nImage: album.img\nCatalog Number: ABC-123\n\n"
        "1. Leading and repeated spaces in a title\n   " + filename
    )
    assert result.songs[0].title == title
    assert result.folders[0].album_title == album_title
    assert result.songs[0].path == filename


def test_multiple_images_have_blank_lines_and_multiple_folders_have_album_headings():
    one = ImageSongListResult("/private/first.img", folders=(
        ImageSongFolder("", songs=(_song("Root song"),)),
        ImageSongFolder("JAZZ", album_title="  Jazz   album  ", catalog_number="JAZZ-1", songs=(
            _song("Jazz song", "JAZZ/SONG.MID"),
        )),
        ImageSongFolder("CLASSICS", songs=(_song("Classical song", "CLASSICS/SONG.MID"),)),
    ))
    two = _album(source="/private/second.img")

    report = render_image_song_list([one, two])

    assert report.startswith("first.img\nImage: first.img\n\n1. Root song")
    assert "Jazz album\nFolder: JAZZ\nCatalog Number: JAZZ-1\n\n1. Jazz song" in report
    assert "Folder: CLASSICS\n\n1. Classical song" in report
    assert "1. Classical song\n\nEvening Songs" in report
    assert "-" * 40 not in report
    assert "/private/" not in report


def test_duplicate_basenames_include_paths_only_where_needed():
    results = [_album(source="/first/album.img"), _album(source="/second/ALBUM.IMG"),
               _album(source="/third/unique.img")]

    report = render_image_song_list(results)

    assert "Image: /first/album.img" in report
    assert "Image: /second/ALBUM.IMG" in report
    assert "Image: unique.img" in report
    assert "/third/" not in report


def test_windows_source_paths_show_only_basename_when_unambiguous():
    report = render_image_song_list([_album(source=r"C:\Users\Owner\Music\album.img")])

    assert "Image: album.img" in report
    assert "C:" not in report


def test_numbers_after_nine_remain_sequential_without_wide_text_padding():
    report = render_image_song_list([_album(songs=[_song(f"Title {index}", number=99) for index in range(1, 13)])])

    assert "9. Title 9\n10. Title 10\n11. Title 11\n12. Title 12" in report
    assert "99." not in report


def test_other_files_are_simple_bullets_and_warnings_end_the_image():
    base = _album(other_files=("README.TXT", "ART/PHOTO.JPG"))
    result = ImageSongListResult(base.source_path, base.folders, warnings=("A song could not be read.", "Another warning."))

    report = render_image_song_list([result])

    assert "Other files:\n• README.TXT\n• ART/PHOTO.JPG" in report
    assert report.endswith("Warnings:\n• A song could not be read.\n• Another warning.")


def test_empty_report_and_empty_image():
    assert render_image_song_list([]) == ""

    report = render_image_song_list([ImageSongListResult("/private/empty.img")])

    assert report == "empty.img\nImage: empty.img\n\nNo songs found."


def test_errors_are_readable_and_can_contain_literal_format_braces():
    result = ImageSongListResult("/private/broken.img", error="Cannot read {image} <directory>", warnings=("Check {source}.",))

    report = render_image_song_list([result])

    assert "Error: Cannot read {image} <directory>" in report
    assert "Check {source}." in report
    assert "No songs found." not in report


def test_translator_formats_labels_and_untitled_fallback():
    translated = {"Image: {path}": "Bild: {path}", "Catalog Number": "Katalognummer", "Untitled": "Ohne Titel"}

    def translate(text, **values):
        result = translated.get(text, text)
        return result.format(**values) if values else result

    report = render_image_song_list([_album(songs=[_song("  \t  ")])], translate=translate)

    assert "Bild: album.img" in report
    assert "Katalognummer: ABC-123" in report
    assert "1. Ohne Titel" in report
