"""Import title cleanup respects each destination and saved manual choices."""

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QLineEdit

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.preparation_profiles import (
    PIANO_PROFILES, get_preparation_medium, get_preparation_profile,
)
from test_preparation_option_locks import window  # noqa: F401


SCREEN_PROFILES = {"mark_i", "mark_ii", "mark_ii_xg", "mark_iii"}
CLEANUP_PROFILES = {"e3_850", "enspire", "midi_export"}


def _apply(window, profile_key, medium_key=None):
    profile = get_preparation_profile(profile_key)
    window._apply_preparation_profile(
        profile, get_preparation_medium(profile, medium_key or profile.default_medium),
    )


@pytest.mark.parametrize("profile", PIANO_PROFILES, ids=lambda profile: profile.key)
@pytest.mark.parametrize("manual_trim", (False, True))
def test_settings_show_effective_title_cleanup_for_every_destination_and_medium(
    window, profile, manual_trim,
):
    window.settings.setValue(window.SETTING_READ_FLOPPY_TRIM_TITLES, manual_trim)
    screen = profile.key in SCREEN_PROFILES
    cleanup = profile.key in CLEANUP_PROFILES
    effective = False if screen else (True if cleanup else manual_trim)
    for medium_key in profile.media:
        _apply(window, profile.key, medium_key)
        action = window.settingsTrimImportedTitleSpacesAction
        assert action in window.settingsMenu.actions()
        assert action.isCheckable()
        assert action.isChecked() is effective
        assert action.isEnabled() is not (screen or cleanup)
        assert window.format_disklavier_checkbox.isChecked() is screen
        assert window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool) is manual_trim
        if screen or cleanup:
            assert profile.label in action.toolTip()
            assert action.statusTip() == action.toolTip()
            action.trigger()
            assert action.isChecked() is effective
            assert window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool) is manual_trim


def test_import_cleanup_settings_action_persists_and_is_shared_with_image_options(
    window, monkeypatch, tmp_path,
):
    _apply(window, "custom")
    action = window.settingsTrimImportedTitleSpacesAction
    assert action.isEnabled()
    assert not action.isChecked()
    action.trigger()
    assert action.isChecked()
    stored = QSettings(window.settings.fileName(), QSettings.IniFormat)
    assert stored.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool)
    source = tmp_path / "disk.img"
    source.touch()

    def inspect(dialog):
        trim = next(item for item in dialog.findChildren(QCheckBox)
                    if item.text() == window._lt("Trim title spaces after reading"))
        assert trim.isChecked()
        assert trim.isEnabled()
        trim.setChecked(False)
        dialog.findChild(QLineEdit, "imagePath").setText(str(source))
        return QDialog.Accepted

    monkeypatch.setattr(window, "_exec_child_dialog", inspect)
    assert not window._choose_image_open_options()["trim_titles"]
    assert not action.isChecked()
    assert not window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool)
    action.trigger()
    reopened = main_window.MidiTitleWindow()
    try:
        assert reopened.settingsTrimImportedTitleSpacesAction.isChecked()
        assert reopened.settingsTrimImportedTitleSpacesAction.isEnabled()
    finally:
        reopened.close()
        reopened.deleteLater()
        QApplication.processEvents()


@pytest.mark.parametrize("profile_key", sorted(SCREEN_PROFILES | CLEANUP_PROFILES))
def test_custom_preserves_manual_trim_choice_after_destination_override(window, profile_key):
    window.settings.setValue(window.SETTING_READ_FLOPPY_TRIM_TITLES, True)
    _apply(window, profile_key)
    _apply(window, "custom")
    action = window.settingsTrimImportedTitleSpacesAction
    if profile_key in SCREEN_PROFILES:
        # Custom retains the display option, so explicitly disable it to release
        # the spacing requirement without losing the remembered cleanup choice.
        assert not action.isEnabled()
        assert not action.isChecked()
        window.toggle_format_disklavier_screen(False)
    assert action.isEnabled()
    assert action.isChecked()
    assert window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool)


@pytest.mark.parametrize("profile_key", ("custom", "e3_850", "enspire", "midi_export"))
def test_manual_disklavier_screen_format_overrides_import_and_conversion_cleanup(
    window, monkeypatch, tmp_path, profile_key,
):
    _apply(window, profile_key)
    window.settings.setValue(window.SETTING_READ_FLOPPY_TRIM_TITLES, True)
    window.settings.setValue(window.SETTING_ESEQ_TO_MIDI_TRIM_TITLE_SPACES, True)
    window.settings.setValue(window.SETTING_SKIP_ESEQ_TO_MIDI_CONVERSION_PROMPT, True)
    window.toggle_format_disklavier_screen(True)
    action = window.settingsTrimImportedTitleSpacesAction
    assert not action.isEnabled()
    assert not action.isChecked()
    source = tmp_path / "disk.img"
    source.touch()

    def inspect(dialog):
        trim = next(item for item in dialog.findChildren(QCheckBox)
                    if item.text() == window._lt("Trim title spaces after reading"))
        assert not trim.isChecked()
        assert not trim.isEnabled()
        assert "Disklavier screen" in trim.toolTip()
        dialog.findChild(QLineEdit, "imagePath").setText(str(source))
        return QDialog.Accepted

    monkeypatch.setattr(window, "_exec_child_dialog", inspect)
    assert not window._choose_image_open_options()["trim_titles"]
    assert window._confirm_eseq_to_midi_conversion(title="Convert", message="Convert songs")[2] is False
    assert window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool)
    assert window.settings.value(window.SETTING_ESEQ_TO_MIDI_TRIM_TITLE_SPACES, type=bool)


@pytest.mark.parametrize("profile_key", sorted(SCREEN_PROFILES) + ["custom"])
def test_stale_queued_import_cleanup_cannot_strip_disklavier_screen_titles(
    window, monkeypatch, profile_key,
):
    _apply(window, profile_key)
    window.toggle_format_disklavier_screen(True)
    window.pendingFloppyReadTrimTitles = True
    monkeypatch.setattr(
        window, "_stage_trim_title_spaces_for_all",
        lambda **_kwargs: pytest.fail("Disklavier screen titles must retain their spaces."),
    )
    assert window._apply_pending_floppy_read_title_trim() == 0
    assert not window.pendingFloppyReadTrimTitles
