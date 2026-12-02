"""Mark IV backup messages render in every supported application language."""

from string import Formatter

import pytest

from aps_midi_prep_tool_app.markiv_backup_translations import MARKIV_BACKUP_MESSAGES
from aps_midi_prep_tool_app.message_catalog import MESSAGES, SUPPORTED_LANGUAGES, tr


def _fields(template):
    return {field for _literal, field, _spec, _conversion in Formatter().parse(template) if field}


@pytest.mark.parametrize("language", [entry.code for entry in SUPPORTED_LANGUAGES])
def test_markiv_messages_cover_all_languages_and_preserve_values(language):
    expected_languages = {entry.code for entry in SUPPORTED_LANGUAGES}
    values = {
        "albums": 11,
        "files": 127,
        "size": "12.5 MiB",
        "verified": 126,
        "converted": 37,
        "count": 2,
        "completed": 85,
        "total": 128,
        "current": 7,
        "album": "Pictures at an Exhibition",
        "song": "The Old Castle",
        "target": "ENSPIRE / DKC-900",
        "decoded": 14,
        "skipped": 9,
    }
    for message_id, translations in MARKIV_BACKUP_MESSAGES.items():
        assert set(translations) == expected_languages
        assert MESSAGES[message_id] == translations
        template = translations[language]
        assert template.strip()
        assert _fields(template) == _fields(translations["en"])
        rendered = tr(message_id, language, **values)
        assert rendered == template.format(**values)
        for field in _fields(template):
            assert str(values[field]) in rendered


@pytest.mark.parametrize("language", [entry.code for entry in SUPPORTED_LANGUAGES if entry.code != "en"])
def test_markiv_descriptive_messages_are_translated(language):
    for message_id in (
        "markiv.action", "markiv.description", "markiv.source_note", "markiv.destination_note",
        "markiv.convert", "markiv.conversion_note", "markiv.complete", "markiv.incomplete", "markiv.tooltip",
        "markiv.split_audio", "markiv.split_audio_tooltip", "markiv.audio_target_enabled",
        "markiv.audio_target_disabled", "markiv.split_audio_note", "markiv.decoding_audio",
        "markiv.audio_summary", "markiv.playback_format", "markiv.playback_note", "markiv.prepare",
        "markiv.prepared_complete", "markiv.prepared_incomplete", "markiv.solo_note",
        "markiv.archival_mode", "markiv.archival_note", "markiv.usb_note",
        "markiv.archival_unavailable", "markiv.will_convert_usb",
        "markiv.progress_matching", "markiv.progress_paired", "markiv.progress_solo",
        "markiv.progress_decode", "markiv.progress_source_verify", "markiv.progress_source_copy",
        "markiv.song_progress", "markiv.song_name", "markiv.accompaniment_progress",
    ):
        assert tr(message_id, language) != tr(message_id, "en")
    assert "songs/" in tr("markiv.source_note", language)
    assert "manifest.json" in tr("markiv.source_note", language)
    assert "E-SEQ" in tr("markiv.convert", language)
    assert "MIDI" in tr("markiv.convert", language)
