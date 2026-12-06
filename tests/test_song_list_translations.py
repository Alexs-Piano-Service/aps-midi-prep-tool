"""Song-list controls and reports are available in every supported language."""

from string import Formatter

import pytest

from aps_midi_prep_tool_app.message_catalog import SUPPORTED_LANGUAGES, translate_text
from aps_midi_prep_tool_app.song_list_translations import SONG_LIST_TRANSLATIONS


SOURCES = {
    "Select Images...", "Current List", "Include filenames", "Print...",
    "Choose images to list their songs and files.",
    "Select Images for Song List", "Save List...", "Save Song List",
    "Text files (*.txt);;All Files (*)", "Image: {path}", "Folder: {path}",
    "{count} song(s)", "Other files:", "No songs found.",
    "Listing selected images...", "{count} image(s), {songs} song(s), {failed} failed.",
    "Listing cancelled. Completed images are shown below.",
    "Could not save the song list: {error}", "Song list saved to {path}.",
    "Warnings", "Error",
}


@pytest.mark.parametrize("language", [option.code for option in SUPPORTED_LANGUAGES])
def test_song_list_translations_cover_controls_reports_and_placeholders(language):
    assert set(SONG_LIST_TRANSLATIONS) == SOURCES
    for source, copies in SONG_LIST_TRANSLATIONS.items():
        translated = translate_text(source, language)
        assert translated == (source if language == "en" else copies[language])
        assert sorted(
            (name, spec, conversion)
            for _, name, spec, conversion in Formatter().parse(translated)
            if name is not None
        ) == sorted(
            (name, spec, conversion)
            for _, name, spec, conversion in Formatter().parse(source)
            if name is not None
        )
        translated.format(path="/albums/Test.img", count=2, songs=5, failed=1, error="test")


@pytest.mark.parametrize("language", [option.code for option in SUPPORTED_LANGUAGES])
def test_song_list_save_filter_preserves_file_patterns(language):
    translated = translate_text("Text files (*.txt);;All Files (*)", language)
    text_filter, all_filter = translated.split(";;")
    assert text_filter.endswith("(*.txt)")
    assert all_filter.endswith("(*)")
