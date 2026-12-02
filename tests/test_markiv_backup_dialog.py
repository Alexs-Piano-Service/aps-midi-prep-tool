"""Mark IV utility workflows and worker lifecycle through the Qt interface."""

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit

from aps_midi_prep_tool_app import markiv_backup_dialog as dialog_module
from aps_midi_prep_tool_app.audio_preparation import ENCODED_WAV, MIDI_MP3, audio_playback_note_key
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.message_catalog import SUPPORTED_LANGUAGES, tr


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


def _wait(application, condition, *, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        application.processEvents()
        # Release the GIL while Python workers import or process audio modules.
        time.sleep(0.01)
    application.processEvents()
    assert condition(), "The Mark IV worker did not finish in time"


def _midi():
    track = b"\x00\x90\x3c\x50\x60\x80\x3c\x00\x00\xff\x2f\x00"
    return b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x00\x60MTrk" + len(track).to_bytes(4, "big") + track


@pytest.fixture
def volume(tmp_path):
    source = tmp_path / "source"
    album = source / "songs" / "user" / "001"
    album.mkdir(parents=True)
    original = convert_midi_bytes_to_eseq_bytes(_midi(), title_override="Legacy performance")
    song = album / "SONG.FIL"
    song.write_bytes(original)
    return source, song, original


@pytest.fixture
def dialog(application, tmp_path):
    settings = QSettings(str(tmp_path / "markiv.ini"), QSettings.IniFormat)
    settings.setValue(dialog_module.SETTING_ARCHIVAL, True)
    instance = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    yield instance
    if instance.is_busy:
        instance.cancel_operation()
        _wait(application, lambda: not instance.is_busy)
    instance.close()
    application.processEvents()


def test_immediate_close_prevents_deferred_drive_discovery(application, tmp_path, monkeypatch):
    discoveries = []
    monkeypatch.setattr(dialog_module, "discover_mounted_sources",
                        lambda **_kwargs: discoveries.append(True) or [])
    settings = QSettings(str(tmp_path / "immediate-close.ini"), QSettings.IniFormat)
    instance = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=True)
    try:
        instance.close()
        application.processEvents()
        QTest.qWait(10)
        assert not discoveries
        assert not instance.is_busy
    finally:
        if instance.is_busy:
            instance.cancel_operation()
            _wait(application, lambda: not instance.is_busy)
        instance.close()


@pytest.mark.parametrize("convert", (False, True))
def test_scan_backup_and_verify_copied_volume(application, dialog, volume, tmp_path, monkeypatch,
                                            convert):
    source, song, original = volume
    assert not dialog.convert_checkbox.isChecked()
    assert not dialog.backup_button.isEnabled()
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "backups"))
    dialog.convert_checkbox.setChecked(convert)

    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.plan is not None, dialog.details.toPlainText()
    assert dialog.album_table.topLevelItemCount() == 1
    assert len(dialog.plan.files) == 1
    assert dialog.backup_button.isEnabled()
    assert "SONG" in dialog.details.toPlainText()
    assert "E-SEQ" in dialog.details.toPlainText()
    album_text = dialog.details.toPlainText()

    dialog.start_backup()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.result_folder is not None, dialog.details.toPlainText()
    result = Path(dialog.result_folder)
    assert result.is_dir()
    assert not (result / ".incomplete").exists(), dialog.details.toPlainText()
    copied = list(result.rglob("*.FIL"))
    assert len(copied) == 1
    if copied:
        assert copied[0].read_bytes() == original
    assert song.read_bytes() == original
    midis = [path for path in result.rglob("*") if path.suffix.lower() == ".mid"]
    assert len(midis) == int(convert)
    if convert:
        assert midis[0].read_bytes().startswith(b"MThd")
    assert dialog.open_button.isEnabled()

    monkeypatch.setattr(dialog_module.QFileDialog, "getExistingDirectory", lambda *_args, **_kwargs: str(result))
    dialog.verify_existing_backup()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.status_label.text() == dialog._t("markiv.verified"), dialog.details.toPlainText()
    assert dialog.details.toPlainText() == album_text
    assert dialog._t("markiv.verified") not in album_text


def test_archival_mode_preserves_options_and_remembers_choice(application, dialog):
    assert dialog.archival_checkbox.isChecked()
    assert not dialog.convert_checkbox.isChecked()
    dialog.convert_checkbox.setChecked(True)
    dialog.archival_checkbox.setChecked(False)
    assert dialog.convert_checkbox.isChecked()
    assert not dialog.convert_checkbox.isEnabled()
    assert dialog.format_combo.currentData() == MIDI_MP3
    assert not dialog.format_combo.isEnabled()
    dialog.archival_checkbox.setChecked(True)
    assert dialog.convert_checkbox.isEnabled()
    assert dialog.convert_checkbox.isChecked()
    assert dialog.format_combo.currentData() == ENCODED_WAV
    dialog._save_settings()
    reopened = dialog_module.MarkIVBackupDialog(dialog.settings, refresh_on_open=False)
    try:
        assert reopened.archival_checkbox.isChecked()
        assert reopened.convert_checkbox.isChecked()
        assert reopened.convert_checkbox.isEnabled()
    finally:
        reopened.close()


@pytest.mark.parametrize("profile", ("custom", "enspire"))
@pytest.mark.parametrize("saved_archival", (None, False, True))
def test_usb_mode_defaults_and_target_override_reach_real_worker(
        application, tmp_path, volume, monkeypatch, profile, saved_archival):
    settings = QSettings(str(tmp_path / "usb-mode.ini"), QSettings.IniFormat)
    settings.setValue(dialog_module.SETTING_PROFILE, profile)
    # Old retention preferences must not make an archive discard originals.
    settings.setValue(dialog_module.SETTING_KEEP_ORIGINALS, False)
    if saved_archival is not None:
        settings.setValue(dialog_module.SETTING_ARCHIVAL, saved_archival)
    instance = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    calls = []

    def backup(plan, target, **options):
        calls.append(options)
        return SimpleNamespace(folder=target, status="complete", copied=0, verified=1,
                               converted=1, decoded=0, audio_skipped=0, errors=[])

    monkeypatch.setattr(dialog_module, "run_backup", backup)
    archival = profile != "enspire" and saved_archival is True
    try:
        assert instance.archival_checkbox.isChecked() is archival
        assert instance.archival_checkbox.isEnabled() == (profile != "enspire")
        assert instance.convert_checkbox.isChecked() is (not archival)
        assert instance.convert_checkbox.isEnabled() is archival
        assert instance.format_combo.currentData() == (ENCODED_WAV if archival else MIDI_MP3)
        assert instance.format_combo.isEnabled() is archival
        assert instance.playback_note.text() == instance._t(
            "markiv.playback_note" if archival else "markiv.usb_note")
        instance.plan = dialog_module.scan_library(volume[0])
        instance.destination_edit.setText(str(tmp_path / "output"))
        instance.start_backup()
        assert not instance.archival_checkbox.isEnabled()
        _wait(application, lambda: not instance.is_busy)
        assert len(calls) == 1
        assert calls[0]["archival_mode"] is archival
        assert calls[0]["keep_originals"] is True
        assert calls[0]["convert_eseq"] is (not archival)
        assert calls[0]["audio_output"] == (ENCODED_WAV if archival else MIDI_MP3)
        assert instance.backup_button.text() == instance._t("markiv.backup" if archival else "markiv.prepare")
    finally:
        if instance.is_busy:
            instance.cancel_operation()
            _wait(application, lambda: not instance.is_busy)
        instance.close()
    if saved_archival is True and profile == "enspire":
        assert settings.value(dialog_module.SETTING_ARCHIVAL, type=bool) is True


def test_usb_preparation_from_drive_converts_into_one_album_folder(
        application, dialog, volume, tmp_path):
    source, song, original = volume
    diagnostics = source / "songs" / "diag" / "001"
    diagnostics.mkdir(parents=True)
    (diagnostics / "CHECK.FIL").write_bytes(original)
    dialog.archival_checkbox.setChecked(False)
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "usb"))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    dialog.start_backup()
    _wait(application, lambda: not dialog.is_busy)

    result = dialog.result_folder
    assert result is not None, dialog._report_messages
    assert not (result / ".incomplete").exists(), dialog._report_messages
    midis = list(result.rglob("*.mid"))
    assert len(midis) == 1
    assert len(midis[0].relative_to(result).parts) == 2
    assert not list(result.rglob("*.FIL"))
    assert dialog_module.verify_backup(result) == []
    assert song.read_bytes() == original
    assert (diagnostics / "CHECK.FIL").read_bytes() == original


@pytest.mark.parametrize('profile', ['enspire', 'e3_850', 'mark_iii'])
@pytest.mark.parametrize('source_format', ['midi', 'eseq'])
def test_cataloged_markiv_usb_output_uses_target_filename_and_catalog_policy(
        application, dialog, tmp_path, profile, source_format):
    from aps_midi_prep_tool_app.smart_pianosoft import (
        build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
        parse_smart_pianosoft_song_catalog, update_smart_pianosoft_disk_title,
    )

    source = tmp_path / 'drive'
    album = source / 'songs/user/001'
    album.mkdir(parents=True)
    title = 'Descriptive performance title'
    name = 'SONG.MID' if source_format == 'midi' else 'SONG.FIL'
    payload = _midi() if source_format == 'midi' else convert_midi_bytes_to_eseq_bytes(_midi())
    (album / name).write_bytes(payload)
    catalog = bytearray(build_smart_pianosoft_song_catalog(
        b'', [build_smart_pianosoft_song_record(name, title)]))
    # Mark IV stores the remaining header bytes on one line.
    catalog[0x30:0x80] = b' ' * 78 + b'\r\n'
    (album / 'PSONG.MNG').write_bytes(catalog)
    (album / 'PDISK.MNG').write_bytes(update_smart_pianosoft_disk_title(b'', 'Descriptive album'))
    originals = {path: path.read_bytes() for path in album.iterdir()}
    dialog.settings.setValue(dialog_module.SETTING_PROFILE, profile)
    # A stale manual preference cannot re-enable catalogs on modern targets;
    # legacy targets still preserve supplied catalogs with generation disabled.
    dialog.settings.setValue('generate_yamaha_catalogs', profile != 'mark_iii')
    dialog.archival_checkbox.setChecked(False)
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / 'usb'))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    dialog.start_backup()
    _wait(application, lambda: not dialog.is_busy)

    result = dialog.result_folder
    assert result is not None, dialog._report_messages
    assert not (result / '.incomplete').exists(), dialog._report_messages
    midis = [path for path in result.rglob('*') if path.suffix.lower() == '.mid']
    assert len(midis) == 1
    assert len(midis[0].relative_to(result).parts) == 2
    if profile == 'mark_iii':
        assert len(midis[0].stem) <= 8
        catalog_song, = parse_smart_pianosoft_song_catalog((midis[0].parent / 'PSONG.MNG').read_bytes())
        assert catalog_song.filename == midis[0].name
        assert catalog_song.title == title
        assert (midis[0].parent / 'PDISK.MNG').exists()
    else:
        assert title in midis[0].stem
        assert not list(result.rglob('*.MNG'))
    assert dialog_module.verify_backup(result) == []
    assert {path: path.read_bytes() for path in album.iterdir()} == originals


def test_e3_archival_mode_keeps_original_catalog_bytes(application, dialog, volume, tmp_path):
    from aps_midi_prep_tool_app.smart_pianosoft import (
        build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
        update_smart_pianosoft_disk_title,
    )

    source, song, original = volume
    catalogs = {
        'PSONG.MNG': build_smart_pianosoft_song_catalog(
            b'', [build_smart_pianosoft_song_record(song.name, 'Catalog performance title')]),
        'PDISK.MNG': update_smart_pianosoft_disk_title(b'', 'Original album'),
    }
    for name, payload in catalogs.items():
        (song.parent / name).write_bytes(payload)
    dialog.settings.setValue(dialog_module.SETTING_PROFILE, 'e3_850')
    dialog.settings.setValue('generate_yamaha_catalogs', True)
    dialog.archival_checkbox.setChecked(True)
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / 'archive'))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    dialog.start_backup()
    _wait(application, lambda: not dialog.is_busy)

    result = dialog.result_folder
    assert result is not None, dialog._report_messages
    manifest = json.loads((result / 'manifest.json').read_text())
    assert manifest['status'] == 'complete', dialog._report_messages
    assert not manifest['options']['generate_yamaha_catalogs']
    assert not manifest['options']['preserve_yamaha_catalogs']
    for name, payload in catalogs.items():
        record, = [item for item in manifest['files'] if Path(item['source']).name == name]
        assert (result / record['destination']).read_bytes() == payload
        assert (song.parent / name).read_bytes() == payload
    assert song.read_bytes() == original
    assert dialog_module.verify_backup(result) == []


@pytest.mark.parametrize('profile,expected,preserve', [
    ('mark_ii_xg', True, True), ('mark_iii', True, True), ('mark_iv', True, True),
    ('enspire', False, False), ('e3_850', False, False),
    ('midi_export', False, False), ('pianodisc_prodigy', False, False), ('unsure', False, False),
])
def test_backup_catalogs_follow_current_preparation_profile(application, dialog, volume,
                                                          tmp_path, monkeypatch, profile, expected, preserve):
    calls = []
    dialog.plan = dialog_module.scan_library(volume[0])
    dialog.destination_edit.setText(str(tmp_path / 'backup'))
    dialog.settings.setValue(dialog_module.SETTING_PROFILE, profile)
    monkeypatch.setattr(dialog, '_start', lambda operation, **kwargs: calls.append((operation, kwargs)))
    dialog.start_backup()
    assert calls[0][0] == 'backup'
    assert calls[0][1]['generate_yamaha_catalogs'] is expected
    assert calls[0][1]['preserve_yamaha_catalogs'] is preserve


@pytest.mark.parametrize('profile,enabled,preserve', [
    ('enspire', True, False), ('e3_850', True, False), ('mark_iii', False, True), ('custom', True, False),
])
def test_backup_uses_persisted_manual_catalog_setting_and_reads_updates(
        application, dialog, volume, tmp_path, monkeypatch, profile, enabled, preserve):
    dialog.settings.setValue(dialog_module.SETTING_PROFILE, profile)
    dialog.settings.setValue('generate_yamaha_catalogs', enabled)
    dialog.settings.sync()
    settings = QSettings(dialog.settings.fileName(), QSettings.IniFormat)
    reopened = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    calls = []
    monkeypatch.setattr(reopened, '_start', lambda operation, **kwargs: calls.append(kwargs))
    try:
        reopened.plan = dialog_module.scan_library(volume[0])
        reopened.destination_edit.setText(str(tmp_path / 'backup'))
        reopened.start_backup()
        settings.setValue('generate_yamaha_catalogs', not enabled)
        reopened.start_backup()
        expected = [False, False] if profile in {'enspire', 'e3_850'} else [enabled, not enabled]
        assert [options['generate_yamaha_catalogs'] for options in calls] == expected
        assert all(options['preserve_yamaha_catalogs'] is preserve for options in calls)
    finally:
        reopened.close()


@pytest.mark.parametrize("saved_suffixes", (None, True, False))
def test_backup_uses_persisted_global_suffix_preference_and_reads_updates(
        application, dialog, volume, tmp_path, monkeypatch, saved_suffixes):
    if saved_suffixes is not None:
        dialog.settings.setValue("random_output_suffixes", saved_suffixes)
    dialog.settings.sync()
    settings = QSettings(dialog.settings.fileName(), QSettings.IniFormat)
    reopened = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    forwarded = []
    backup = dialog_module.run_backup

    def record_backup(plan, target, **kwargs):
        forwarded.append(kwargs["random_suffixes"])
        return backup(plan, target, **kwargs)

    monkeypatch.setattr(dialog_module, "run_backup", record_backup)
    expected = saved_suffixes is not False
    try:
        reopened.plan = dialog_module.scan_library(volume[0])
        reopened.destination_edit.setText(str(tmp_path / "backups"))
        reopened.start_backup()
        _wait(application, lambda: not reopened.is_busy)
        assert forwarded == [expected]
        assert reopened.result_folder is not None

        settings.setValue("random_output_suffixes", not expected)
        reopened.start_backup()
        _wait(application, lambda: not reopened.is_busy)
        assert forwarded == [expected, not expected]
    finally:
        if reopened.is_busy:
            reopened.cancel_operation()
            _wait(application, lambda: not reopened.is_busy)
        reopened.close()


@pytest.mark.parametrize("profile,expected", (
    ("enspire", MIDI_MP3), ("mark_iv", ENCODED_WAV), ("mark_iii", ENCODED_WAV),
    ("e3_850", ENCODED_WAV), ("midi_export", ENCODED_WAV), ("custom", ENCODED_WAV),
    ("pianodisc_prodigy", ENCODED_WAV), ("unknown-profile", ENCODED_WAV),
))
def test_playback_format_default_follows_target_on_open(application, tmp_path, profile, expected):
    settings = QSettings(str(tmp_path / "audio-target.ini"), QSettings.IniFormat)
    settings.setValue("preparation_profile", profile)
    settings.setValue(dialog_module.SETTING_ARCHIVAL, True)
    # A prior global preference must never override a new destination default.
    settings.setValue("markiv_backup_split_audio", expected != MIDI_MP3)
    settings.setValue("markiv_backup_audio_output", ENCODED_WAV if expected == MIDI_MP3 else MIDI_MP3)
    instance = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    try:
        assert instance.format_combo.count() == 2
        assert instance.format_combo.currentData() == expected
        assert instance.format_combo.isEnabled() == (profile != "enspire")
        assert instance.format_combo.toolTip() == instance._t(
            "sps." + audio_playback_note_key(instance.profile.key, expected))
    finally:
        instance.close()


def test_playback_override_is_separate_from_eseq_and_resets_for_new_target(application, dialog):
    assert dialog.format_combo.currentData() == ENCODED_WAV
    dialog.format_combo.setCurrentIndex(dialog.format_combo.findData(MIDI_MP3))
    dialog.convert_checkbox.setChecked(True)
    dialog.convert_checkbox.setChecked(False)
    assert dialog.format_combo.isEnabled()
    assert dialog.format_combo.currentData() == MIDI_MP3
    dialog._save_settings()
    dialog.settings.setValue("preparation_profile", "mark_iv")
    reopened = dialog_module.MarkIVBackupDialog(dialog.settings, refresh_on_open=False)
    try:
        assert reopened.format_combo.currentData() == ENCODED_WAV
    finally:
        reopened.close()
    dialog.settings.setValue("preparation_profile", "enspire")
    reopened = dialog_module.MarkIVBackupDialog(dialog.settings, refresh_on_open=False)
    try:
        assert reopened.format_combo.currentData() == MIDI_MP3
        assert reopened.convert_checkbox.isChecked()
        assert not reopened.convert_checkbox.isEnabled()
        assert not reopened.archival_checkbox.isChecked()
        assert not reopened.archival_checkbox.isEnabled()
    finally:
        reopened.close()


@pytest.mark.parametrize("audio_output", (ENCODED_WAV, MIDI_MP3))
@pytest.mark.parametrize("random_suffixes", (False, True))
def test_playback_format_reaches_backup_worker(application, dialog, volume, tmp_path,
                                              monkeypatch, audio_output, random_suffixes):
    source, _song, _original = volume
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "backups"))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    calls = []

    def backup(plan, target, **kwargs):
        calls.append((plan, target, kwargs))
        return SimpleNamespace(folder=target, status="complete", copied=1, verified=1,
                               converted=0, decoded=1, audio_skipped=0, errors=[])

    monkeypatch.setattr(dialog_module, "run_backup", backup)
    dialog.settings.setValue("random_output_suffixes", random_suffixes)
    dialog.format_combo.setCurrentIndex(dialog.format_combo.findData(audio_output))
    dialog.start_backup()
    assert not dialog.format_combo.isEnabled()
    _wait(application, lambda: not dialog.is_busy)
    assert len(calls) == 1
    plan, target, options = calls[0]
    assert plan is dialog.plan
    assert target == tmp_path / "backups"
    assert options["audio_output"] == audio_output
    assert options["random_suffixes"] is random_suffixes
    assert options["convert_eseq"] is False
    assert options["keep_originals"] is True
    assert options["archival_mode"] is True
    assert dialog.format_combo.isEnabled()
    assert dialog._t("markiv.audio_summary", decoded=1, skipped=0) in dialog.status_label.text()


@pytest.mark.parametrize("event", ("audio_decode", "audio_prepare"))
def test_audio_decode_progress_counts_attempts_including_skips(application, dialog, event):
    dialog._progress({"event": event, "completed": 3, "audio_total": 4,
                      "decoded": 1, "audio_skipped": 2})
    assert dialog.status_label.text() == dialog._t("markiv.decoding_audio")
    assert dialog.progress_label.text() == dialog._t("markiv.file_progress", completed=3, total=4)
    assert dialog.progress_bar.value() == 750


def test_pairing_phase_replaces_finished_verification_progress(application, dialog):
    dialog._progress({"event": "progress", "completed": 4, "total": 4})
    assert dialog.progress_bar.value() == 1000
    dialog._progress({"event": "audio_prepare", "completed": 0, "audio_total": 0})
    assert dialog.status_label.text() == dialog._t("markiv.decoding_audio")
    assert dialog.progress_label.text() == ""
    assert dialog.progress_bar.minimum() == dialog.progress_bar.maximum() == 0


@pytest.mark.parametrize("language", [entry.code for entry in SUPPORTED_LANGUAGES])
def test_matching_progress_separates_songs_from_recording_candidates(application, dialog, language):
    dialog.language_code = language
    event = {"event": "audio_prepare", "phase": "matching", "completed": 6,
             "total": 28, "audio_total": 28, "song_index": 7, "song_total": 90,
             "songs_completed": 6, "album_name": "Finley <Live>",
             "song_name": "Pictures at an Exhibition", "candidate_index": 7,
             "candidate_total": 28}
    dialog._progress(event)
    assert dialog.status_label.text() == dialog._t("markiv.progress_matching")
    assert dialog.progress_label.text().splitlines() == [
        dialog._t("markiv.song_progress", current=7, total=90),
        dialog._t("markiv.album_progress", album="Finley <Live>"),
        dialog._t("markiv.song_name", song="Pictures at an Exhibition"),
        dialog._t("markiv.accompaniment_progress", current=7, total=28),
    ]
    assert dialog.progress_bar.value() == 66
    assert dialog.progress_label.textFormat() == Qt.PlainText
    assert dialog.progress_label.wordWrap()
    # Starting another candidate search must advance the song, not reset its bar.
    dialog._progress({**event, "song_index": 8, "songs_completed": 7,
                      "completed": 0, "candidate_index": 1})
    assert dialog.progress_bar.value() == 77
    assert dialog._t("markiv.song_progress", current=8, total=90) in dialog.progress_label.text()


@pytest.mark.parametrize("phase,event,status_key", (
    ("paired", "audio_prepare", "markiv.progress_paired"),
    ("solo", "audio_prepare", "markiv.progress_solo"),
    ("conversion", "conversion", "markiv.converting"),
    ("decode", "audio_decode", "markiv.progress_decode"),
))
def test_song_progress_counts_failed_attempts_without_losing_context(application, dialog, phase, event,
                                                                   status_key):
    dialog._progress({"event": event, "phase": phase, "song_index": 3, "song_total": 4,
                      "songs_completed": 3, "album_name": "Album Two", "song_name": "Last song.mid",
                      "completed": 3, "audio_total": 4, "converted": 1, "conversion_total": 4})
    assert dialog.status_label.text() == dialog._t(status_key)
    assert dialog.progress_bar.value() == 750
    assert dialog._t("markiv.song_progress", current=3, total=4) in dialog.progress_label.text()
    previous_text = dialog.progress_label.text()
    dialog._progress({"event": "error", "message": "Other song.mid: Cannot decode key signature"})
    assert dialog.progress_label.text() == previous_text
    assert dialog.progress_bar.value() == 750
    assert "Other song.mid" in dialog._report_messages[-1]


def test_source_progress_names_album_and_keeps_metadata_as_files(application, dialog):
    dialog._progress({"event": "progress", "phase": "source_verify", "completed": 1, "total": 4,
                      "files_completed": 2, "file_total": 4, "album_name": "Album One",
                      "file_name": "PDISK.MNG", "bytes_done": 250, "bytes_total": 1000})
    assert dialog.status_label.text() == dialog._t("markiv.progress_source_verify")
    assert dialog.progress_label.text().splitlines() == [
        dialog._t("markiv.file_progress", completed=2, total=4),
        dialog._t("markiv.album_progress", album="Album One"),
        "PDISK.MNG",
    ]
    assert dialog.progress_bar.value() == 250


@pytest.mark.parametrize("language", [language.code for language in SUPPORTED_LANGUAGES])
@pytest.mark.parametrize("status", ("complete", "incomplete", "cancelled"))
@pytest.mark.parametrize("source_backup", (False, True))
def test_playback_result_summary_is_localized(application, dialog, tmp_path, language, status, source_backup):
    dialog.language_code = language
    dialog._operation = "backup"
    dialog.plan = SimpleNamespace(warnings=[], source_backup=source_backup)
    dialog.format_combo.setCurrentIndex(dialog.format_combo.findData(MIDI_MP3))
    result = SimpleNamespace(folder=tmp_path, status=status, verified=5, converted=1,
                             decoded=2, audio_skipped=3, errors=[])
    dialog._succeeded(result)
    summary = dialog.status_label.text()
    key = "prepared_" + status if source_backup and status != "cancelled" else status
    assert summary == (dialog._t("markiv." + key, verified=5, converted=1) + " "
                       + dialog._t("markiv.audio_summary", decoded=2, skipped=3))
    assert "{" not in summary


def test_existing_backup_scan_switches_to_preparation_flow(application, dialog, tmp_path, monkeypatch):
    source = tmp_path / "existing-backup"
    source.mkdir()
    plan = SimpleNamespace(source=source, source_backup=True, albums=[], files=[],
                           warnings=[], total_bytes=0)
    monkeypatch.setattr(dialog_module, "resolve_source", lambda path: Path(path))
    monkeypatch.setattr(dialog_module, "scan_library", lambda *_args, **_kwargs: plan)
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "prepared"))
    dialog.convert_checkbox.setChecked(True)
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.plan is plan
    assert dialog.backup_button.text() == dialog._t("markiv.prepare")
    assert dialog.backup_button.isEnabled()
    assert dialog.archival_checkbox.isChecked()
    assert dialog.convert_checkbox.isEnabled()
    dialog.source_combo.setEditText(str(tmp_path / "different-source"))
    assert dialog.backup_button.text() == dialog._t("markiv.backup")
    assert dialog.archival_checkbox.isChecked()
    assert dialog.convert_checkbox.isEnabled()


@pytest.mark.parametrize("language", [language.code for language in SUPPORTED_LANGUAGES])
def test_playback_choices_and_source_guidance_are_localized(application, tmp_path, language):
    settings = QSettings(str(tmp_path / "playback-language.ini"), QSettings.IniFormat)
    settings.setValue("language", language)
    settings.setValue(dialog_module.SETTING_ARCHIVAL, True)
    instance = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    try:
        assert instance.playback_note.text() == tr("markiv.playback_note", language)
        assert instance.archival_checkbox.text() == tr("markiv.archival_mode", language)
        assert instance.playback_note.toolTip() == tr("markiv.solo_note", language)
        assert instance.source_combo.toolTip() == tr("markiv.source_note", language)
        assert "manifest.json" in instance.source_combo.toolTip()
        for output_format in (ENCODED_WAV, MIDI_MP3):
            instance.format_combo.setCurrentIndex(instance.format_combo.findData(output_format))
            assert instance.format_combo.currentText() == tr("sps.output_" + output_format, language)
            assert instance.format_combo.toolTip() == tr(
                "sps." + audio_playback_note_key(instance.profile.key, output_format), language)
    finally:
        instance.close()


def test_album_selection_shows_matching_files_even_with_duplicate_album_names(
        application, dialog, volume, monkeypatch):
    from aps_midi_prep_tool_app.markiv_backup.metadata import MetadataCatalog

    source, _song, original = volume
    second = source / "songs/user/002/SECOND.FIL"
    second.parent.mkdir()
    second.write_bytes(original)
    warning = "Catalog contains a missing title"
    catalog = MetadataCatalog(
        albums={f"songs/user/{number}": {"title": "Shared album"} for number in ("001", "002")},
        warnings=[warning],
    )
    monkeypatch.setattr("aps_midi_prep_tool_app.markiv_backup.metadata.load_metadata", lambda _: catalog)
    dialog.source_combo.setEditText(str(source))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.album_table.topLevelItemCount() == 2
    details = dialog.details.toPlainText()
    assert "SONG" in details
    assert "SECOND" not in details
    assert warning not in details
    assert not dialog.report_button.isHidden()
    assert warning in dialog._report_messages

    dialog.album_table.setCurrentItem(dialog.album_table.topLevelItem(1))
    details = dialog.details.toPlainText()
    assert "SECOND" in details
    assert "SONG" not in details
    assert warning not in details
    expanded = dialog._album_text(dialog.album_table.currentItem(), expanded=True)
    assert "songs/user/002/SECOND.FIL" in expanded
    assert "Shared album (2)/SECOND.FIL" in expanded

    dialog.source_combo.setEditText(str(source / "elsewhere"))
    assert not dialog.details.toPlainText()


def test_conversion_notes_use_content_and_follow_options_without_reading_on_selection(
        application, dialog, volume, monkeypatch):
    from aps_midi_prep_tool_app.markiv_backup import library

    source, song, original = volume
    album = song.parent
    (album / "AUDIO.WAV").write_bytes(b"RIFF audio")
    (album / "NORMAL.MID").write_bytes(_midi())
    (album / "MISNAMED.FIL").write_bytes(_midi())
    (album / "PACKAGE.pspg").write_bytes(original)
    (album / "UNKNOWN.BIN").write_bytes(original)
    (album / "cover.bmp").write_bytes(b"album artwork")
    dialog.source_combo.setEditText(str(source))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    assert {file.source for file in dialog.plan.files if file.convertible_eseq} == {
        "songs/user/001/SONG.FIL", "songs/user/001/UNKNOWN.BIN",
    }

    def no_read(*_args):
        pytest.fail("Album selection or option changes must not read source files on the GUI thread")

    monkeypatch.setattr(library, "is_eseq_file", no_read)
    keep = dialog._t("markiv.will_convert_keep")
    replace = dialog._t("markiv.will_convert_replace")
    assert keep not in dialog.details.toPlainText()
    dialog.convert_checkbox.setChecked(True)
    text = dialog.details.toPlainText()
    assert text.count(keep) == 2
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if keep in line:
            assert "SONG" in lines[index - 1] or "UNKNOWN" in lines[index - 1]
    assert "cover.bmp" not in text
    assert dialog._t("markiv.album_assets") in text

    dialog.archival_checkbox.setChecked(False)
    assert dialog.details.toPlainText().count(dialog._t("markiv.will_convert_usb")) == 2
    assert keep not in dialog.details.toPlainText()
    dialog.archival_checkbox.setChecked(True)
    dialog.convert_checkbox.setChecked(False)
    assert replace not in dialog.details.toPlainText()


def test_double_click_opens_clicked_album_tracks_and_further_details(application, dialog, volume, monkeypatch):
    from aps_midi_prep_tool_app.markiv_backup.metadata import MetadataCatalog

    source, _song, original = volume
    second = source / "songs/user/002"
    second.mkdir()
    (second / "ALPHA.FIL").write_bytes(original)
    (second / "ZETA.FIL").write_bytes(original)
    (second / "cover.bmp").write_bytes(b"artwork")
    catalog = MetadataCatalog(
        albums={"songs/user/002": {"title": "Other album", "subtitle": "Album subtitle", "album_id": 2}},
        tracks={
            "songs/user/002/ALPHA.FIL": {"title": "First filename", "track_number": 2},
            "songs/user/002/ZETA.FIL": {"title": "First track", "track_number": 1,
                                      "artist": "Performer", "copyright": "Rights holder", "song_id": 5},
        },
    )
    monkeypatch.setattr("aps_midi_prep_tool_app.markiv_backup.metadata.load_metadata", lambda _: catalog)
    dialog.source_combo.setEditText(str(source))
    dialog.convert_checkbox.setChecked(True)
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    captured = []

    def inspect(child):
        captured.append(child)
        assert child.objectName() == "markivAlbumDetails"
        assert "Other album" in child.windowTitle()
        editor = child.findChild(QPlainTextEdit)
        assert editor.isReadOnly()
        text = editor.toPlainText()
        assert "Album subtitle" in text
        assert text.index("01. First track") < text.index("02. First filename")
        assert "Performer" in text and "Rights holder" in text
        assert "songs/user/002/ZETA.FIL" in text
        assert "Other album/01 - First track.FIL" in text
        assert "cover.bmp" in text
        assert "songs/user/001/SONG.FIL" not in text
        assert text.count(dialog._t("markiv.will_convert_keep")) == 2
        return QDialog.Accepted

    monkeypatch.setattr(QDialog, "exec", inspect)
    dialog.show()
    application.processEvents()
    item = dialog.album_table.topLevelItem(1)
    point = dialog.album_table.visualItemRect(item).center()
    QTest.mouseClick(dialog.album_table.viewport(), Qt.LeftButton, pos=point)
    QTest.mouseDClick(dialog.album_table.viewport(), Qt.LeftButton, pos=point)
    application.processEvents()
    assert len(captured) == 1


def test_warnings_and_errors_open_report_without_replacing_album_details(application, dialog, volume, monkeypatch):
    source, _song, _original = volume
    dialog.source_combo.setEditText(str(source))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    details = dialog.details.toPlainText()
    dialog._failed("Destination is full")
    assert dialog.details.toPlainText() == details
    assert not dialog.report_button.isHidden()
    captured = []

    def inspect(child):
        assert child.objectName() == "markivBackupReportDetails"
        text = child.findChild(QPlainTextEdit).toPlainText()
        captured.append(text)
        assert "Destination is full" in text
        assert details not in text
        return QDialog.Accepted

    monkeypatch.setattr(QDialog, "exec", inspect)
    dialog.report_button.click()
    assert len(captured) == 1
    dialog._operation = "verify"
    dialog._succeeded(["Backup file changed"])
    assert dialog.details.toPlainText() == details
    assert dialog._report_messages == ["Backup file changed"]
    dialog._succeeded([])
    assert dialog.report_button.isHidden()
    assert dialog.details.toPlainText() == details


def test_completed_preparation_shows_result_warnings_without_mutating_scan(application, dialog, tmp_path):
    dialog._operation = "backup"
    scan_warnings = ["An original catalog is unavailable"]
    dialog.plan = SimpleNamespace(warnings=scan_warnings.copy(), source_backup=True)
    result = SimpleNamespace(folder=tmp_path, status="incomplete", verified=5, converted=0,
                             decoded=2, audio_skipped=1, errors=["A fingerprint did not match"],
                             warnings=[*scan_warnings, "A required audio companion is missing"])
    dialog._succeeded(result)
    assert dialog.plan.warnings == scan_warnings
    assert dialog._report_messages == [*result.warnings, *result.errors]
    assert not dialog.report_button.isHidden()


def test_editing_source_discards_previous_scan(application, dialog, volume, tmp_path):
    source, _song, _original = volume
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "backups"))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.plan is not None
    assert dialog.backup_button.isEnabled()

    dialog.source_combo.setEditText(str(tmp_path / "other-source"))

    assert dialog.plan is None
    assert dialog.album_table.topLevelItemCount() == 0
    assert not dialog.backup_button.isEnabled()


def test_saved_backup_is_not_the_result_of_a_new_project(application, volume, tmp_path, monkeypatch):
    settings = QSettings(str(tmp_path / "previous-project.ini"), QSettings.IniFormat)
    previous = tmp_path / "old-project" / "MarkIV-Backup-previous"
    target = tmp_path / "new-project"
    settings.setValue(dialog_module.SETTING_LAST_FOLDER, str(previous))
    settings.setValue(dialog_module.SETTING_SOURCE, str(tmp_path / "old-source"))
    settings.setValue(dialog_module.SETTING_OUTPUT, str(previous.parent))
    opened = []
    monkeypatch.setattr(dialog_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    instance = dialog_module.MarkIVBackupDialog(settings, refresh_on_open=False)
    try:
        assert instance.result_folder is None
        assert instance.result_label.text() == ""
        assert instance.result_label.isHidden()
        assert not instance.open_button.isEnabled()
        instance._open_result()
        assert opened == []

        instance.source_combo.setEditText(str(volume[0]))
        instance.destination_edit.setText(str(target))
        instance.start_scan()
        _wait(application, lambda: not instance.is_busy)
        assert instance.plan.source == volume[0]
        assert instance.result_folder is None
        assert instance.result_label.text() == ""
        assert not instance.open_button.isEnabled()
        assert settings.value(dialog_module.SETTING_LAST_FOLDER) == str(previous)

        instance.start_backup()
        _wait(application, lambda: not instance.is_busy)
        assert instance.result_folder.parent == target
        assert instance.result_label.text() == str(instance.result_folder)
        assert instance.open_button.isEnabled()
        instance.open_button.click()
        # Qt uses forward slashes even for Windows local file URLs.
        assert [Path(folder) for folder in opened] == [instance.result_folder]
        assert settings.value(dialog_module.SETTING_LAST_FOLDER) == str(instance.result_folder)
        assert volume[1].read_bytes() == volume[2]
    finally:
        if instance.is_busy:
            instance.cancel_operation()
            _wait(application, lambda: not instance.is_busy)
        instance.close()


def test_invalid_key_metadata_keeps_other_exports_and_reports_the_song(
        application, dialog, volume, tmp_path):
    source, original_song, original_bytes = volume
    track = b"\x00\xff\x59\x02\xfe\xff" + _midi()[22:]
    invalid_bytes = _midi()[:18] + len(track).to_bytes(4, "big") + track
    invalid_song = original_song.with_name("Unsupported-key.mid")
    invalid_song.write_bytes(invalid_bytes)
    dialog.archival_checkbox.setChecked(False)
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "prepared"))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)

    dialog.start_backup()
    _wait(application, lambda: not dialog.is_busy)

    result = dialog.result_folder
    assert result is not None, dialog._report_messages
    manifest = json.loads((result / "manifest.json").read_text())
    assert manifest["status"] == "incomplete"
    assert (result / ".incomplete").is_file()
    exported, = list(result.rglob("*.mid"))
    assert exported.read_bytes().startswith(b"MThd")
    assert not any(row["source"].endswith(invalid_song.name) for row in manifest["derivatives"])
    assert any(invalid_song.name in message and "mode 255" in message for message in dialog._report_messages)
    assert dialog.open_button.isEnabled()
    assert not dialog.report_button.isHidden()
    assert dialog.result_label.text() == str(result)
    assert original_song.read_bytes() == original_bytes
    assert invalid_song.read_bytes() == invalid_bytes


@pytest.mark.parametrize("next_action", ("source", "destination", "rescan", "failed_preparation"))
def test_new_work_clears_previous_output_without_losing_scan_or_history(
        application, dialog, volume, tmp_path, monkeypatch, next_action):
    dialog.source_combo.setEditText(str(volume[0]))
    dialog.destination_edit.setText(str(tmp_path / "output"))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    plan = dialog.plan
    dialog.start_backup()
    _wait(application, lambda: not dialog.is_busy)
    previous = dialog.result_folder
    assert previous is not None and dialog.open_button.isEnabled()
    dialog._set_report(["Previous operation report"])

    if next_action == "source":
        dialog.source_combo.setEditText(str(tmp_path / "another-source"))
        assert dialog.plan is None
        assert not dialog._report_messages
    elif next_action == "destination":
        dialog.destination_edit.setText(str(tmp_path / "another-output"))
        assert dialog.plan is plan
        assert dialog.album_table.topLevelItemCount() == len(plan.albums)
        assert dialog.backup_button.isEnabled()
        assert dialog._report_messages == plan.warnings
    elif next_action == "rescan":
        dialog.start_scan()
        assert dialog.result_folder is None
        _wait(application, lambda: not dialog.is_busy)
        assert dialog.plan is not None
        assert dialog.backup_button.isEnabled()
        assert dialog._report_messages == dialog.plan.warnings
    else:
        def fail(*_args, **_kwargs):
            raise ValueError("New destination is unavailable")

        monkeypatch.setattr(dialog_module, "run_backup", fail)
        dialog.start_backup()
        assert dialog.result_folder is None
        _wait(application, lambda: not dialog.is_busy)
        assert dialog.plan is plan
        assert "New destination is unavailable" in dialog._report_messages
        assert "Previous operation report" not in dialog._report_messages

    assert dialog.result_folder is None
    assert dialog.result_label.text() == ""
    assert dialog.result_label.isHidden()
    assert not dialog.open_button.isEnabled()
    assert dialog.settings.value(dialog_module.SETTING_LAST_FOLDER) == str(previous)
    assert previous.is_dir()
    if next_action in ("source", "destination"):
        assert dialog.progress_bar.value() == 0
        assert dialog.progress_label.text() == ""
        assert dialog.status_label.text() == ""


@pytest.mark.parametrize("has_destination", (False, True))
def test_verify_picker_uses_history_only_as_fallback_and_shows_selected_folder(
        application, dialog, tmp_path, monkeypatch, has_destination):
    previous = tmp_path / "previous-project"
    destination = tmp_path / "new-project"
    selected = tmp_path / "explicitly-selected-backup"
    dialog.settings.setValue(dialog_module.SETTING_LAST_FOLDER, str(previous))
    if has_destination:
        dialog.destination_edit.setText(str(destination))
    picker_defaults, verified = [], []

    def choose(_parent, _title, initial):
        picker_defaults.append(initial)
        return str(selected)

    def verify(path, **_kwargs):
        verified.append(path)
        return ["A selected backup file changed"]

    monkeypatch.setattr(dialog_module.QFileDialog, "getExistingDirectory", choose)
    monkeypatch.setattr(dialog_module, "verify_backup", verify)
    dialog.verify_existing_backup()
    _wait(application, lambda: not dialog.is_busy)
    assert picker_defaults == [str(destination if has_destination else previous)]
    assert verified == [selected]
    assert dialog.result_folder == selected
    assert dialog.result_label.text() == str(selected)
    assert dialog.open_button.isEnabled()
    assert dialog._report_messages == ["A selected backup file changed"]


@pytest.mark.parametrize("source_already_selected", (False, True))
def test_drive_refresh_clears_result_only_when_it_selects_a_new_source(
        application, dialog, volume, tmp_path, monkeypatch, source_already_selected):
    source = volume[0]
    previous = tmp_path / "explicitly-verified-backup"
    if source_already_selected:
        dialog.source_combo.setEditText(str(source))
    monkeypatch.setattr(dialog_module.QFileDialog, "getExistingDirectory", lambda *_args: str(previous))
    monkeypatch.setattr(dialog_module, "verify_backup", lambda *_args, **_kwargs: [])
    dialog.verify_existing_backup()
    _wait(application, lambda: not dialog.is_busy)
    assert dialog.result_folder == previous
    monkeypatch.setattr(dialog_module, "discover_mounted_sources", lambda **_kwargs: [
        SimpleNamespace(mountpoint=source, device="test-drive", is_mark_iv=True),
    ])

    dialog.refresh_drives()
    _wait(application, lambda: not dialog.is_busy)

    assert dialog.source_combo.currentText() == str(source)
    assert dialog.result_folder == (previous if source_already_selected else None)
    assert dialog.result_label.text() == (str(previous) if source_already_selected else "")
    assert dialog.open_button.isEnabled() is source_already_selected
    assert dialog.settings.value(dialog_module.SETTING_LAST_FOLDER) == str(previous)


@pytest.mark.parametrize("close_method", ("close", "escape"))
def test_closing_waits_for_worker_cancellation(application, dialog, volume, monkeypatch, close_method):
    source, _song, _original = volume
    entered = threading.Event()
    release = threading.Event()
    cancellation = []
    scan = dialog_module.scan_library

    def blocked_scan(path, progress=None, cancel=None):
        cancellation.append(cancel)
        entered.set()
        release.wait(10)
        return scan(path, progress=progress, cancel=cancel)

    monkeypatch.setattr(dialog_module, "scan_library", blocked_scan)
    dialog.source_combo.setEditText(str(source))
    dialog.show()
    dialog.start_scan()
    try:
        _wait(application, entered.is_set)
        assert dialog.is_busy
        assert not dialog.source_combo.isEnabled()
        assert not dialog.convert_checkbox.isEnabled()
        assert not dialog.archival_checkbox.isEnabled()
        assert not dialog.format_combo.isEnabled()
        assert not dialog.backup_button.isEnabled()
        if close_method == "close":
            dialog.close()
        else:
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
        application.processEvents()
        assert cancellation[0].is_set()
        assert dialog.is_busy
        assert dialog.isVisible()
    finally:
        release.set()
        _wait(application, lambda: not dialog.is_busy)
    _wait(application, lambda: not dialog.isVisible())


def test_close_during_backup_waits_for_file_cleanup_and_cancelled_manifest(
        application, dialog, volume, tmp_path, monkeypatch):
    source, song, original = volume
    entered = threading.Event()
    release = threading.Event()
    cancellation = []
    backup = dialog_module.run_backup

    def blocked_backup(plan, target, progress=None, cancel=None, **kwargs):
        cancellation.append(cancel)

        def copying(event):
            if event.get("bytes_done", 0) and not entered.is_set():
                entered.set()
                release.wait(10)
            progress(event)

        return backup(plan, target, progress=copying, cancel=cancel, **kwargs)

    monkeypatch.setattr(dialog_module, "run_backup", blocked_backup)
    dialog.source_combo.setEditText(str(source))
    dialog.destination_edit.setText(str(tmp_path / "backups"))
    dialog.start_scan()
    _wait(application, lambda: not dialog.is_busy)
    dialog.show()
    dialog.start_backup()
    try:
        _wait(application, entered.is_set)
        dialog.close()
        application.processEvents()
        assert cancellation[0].is_set()
        assert dialog.is_busy
        assert dialog.isVisible()
    finally:
        release.set()
        _wait(application, lambda: not dialog.is_busy)
    _wait(application, lambda: not dialog.isVisible())
    assert dialog.result_folder is not None
    manifest = json.loads((dialog.result_folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "cancelled"
    assert (dialog.result_folder / ".incomplete").exists()
    assert not list(dialog.result_folder.rglob("*.partial"))
    assert song.read_bytes() == original


@pytest.fixture
def window(application, tmp_path, monkeypatch):
    from aps_midi_prep_tool_app import main_window

    settings = QSettings(str(tmp_path / "main.ini"), QSettings.IniFormat)
    monkeypatch.setattr(main_window, "QSettings", lambda *_args: settings)
    monkeypatch.setattr(main_window.MidiTitleWindow, "_log_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dialog_module.MarkIVBackupDialog, "refresh_drives", lambda _self: None)
    instance = main_window.MidiTitleWindow()
    yield instance
    instance._confirm_discard_pending_changes = lambda **_kwargs: True
    instance.close()
    application.processEvents()


def test_utility_menu_opens_without_loaded_songs(application, window):
    opened = []

    def inspect(child, **kwargs):
        opened.append(child)
        assert isinstance(child, dialog_module.MarkIVBackupDialog)
        assert kwargs.get("resize_to_contents") is False
        assert child.convert_checkbox.isChecked()
        assert not child.convert_checkbox.isEnabled()
        assert not child.archival_checkbox.isChecked()
        assert child.windowTitle() == tr("markiv.title", window.currentLanguage)
        assert child.convert_checkbox.text() == tr("markiv.convert", window.currentLanguage)
        child.close()
        return QDialog.DialogCode.Rejected

    window._exec_child_dialog = inspect
    assert window.table.rowCount() == 0
    assert window.utilitiesMarkIVBackupAction.isEnabled()
    for language in SUPPORTED_LANGUAGES:
        window.currentLanguage = language.code
        window._refresh_translated_ui()
        assert window.utilitiesMarkIVBackupAction.text().replace("&", "") == tr("markiv.action", language.code)
        assert window.utilitiesMarkIVBackupAction.toolTip() == tr("markiv.tooltip", language.code)
    window.utilitiesMarkIVBackupAction.trigger()
    assert len(opened) == 1


def test_closing_main_window_keeps_backup_worker_alive(application, window, volume, monkeypatch):
    source, _song, _original = volume
    entered = threading.Event()
    release = threading.Event()
    cancellation = []
    scan = dialog_module.scan_library

    def blocked_scan(path, progress=None, cancel=None):
        cancellation.append(cancel)
        entered.set()
        release.wait(10)
        return scan(path, progress=progress, cancel=cancel)

    monkeypatch.setattr(dialog_module, "scan_library", blocked_scan)
    child = dialog_module.MarkIVBackupDialog(window.settings, window, refresh_on_open=False)
    window.markivBackupDialog = child
    window.show()
    child.source_combo.setEditText(str(source))
    child.show()
    child.start_scan()
    try:
        _wait(application, entered.is_set)
        window.close()
        application.processEvents()
        assert cancellation[0].is_set()
        assert window.isVisible()
        assert child.isVisible()
        assert child.is_busy
    finally:
        release.set()
        _wait(application, lambda: not child.is_busy)
    _wait(application, lambda: not child.isVisible())
    assert window.isVisible()
