"""Open Image offers the same song preparation choices as Read Floppy."""

import io
import mido
import pytest
from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLabel, QLineEdit, QPushButton

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.eseq_pianodir import PianodirTrackEntry, build_pianodir_bytes
from aps_midi_prep_tool_app.floppy_image import FloppyImageSession
from aps_midi_prep_tool_app.preparation_profiles import PIANO_PROFILES
from test_preparation_file_output import (  # noqa: F401
    _digest, _make_image, _settle_import, _song, destination_window,
)


def _controls(window, dialog):
    checkboxes = {item.text(): item for item in dialog.findChildren(QCheckBox)}
    return {
        "convert_to_midi": checkboxes[window._lt("Convert E-SEQ files to MIDI after reading")],
        "long_filenames": checkboxes[window._lt("Name MIDI files by track number and song title")],
        "trim_titles": checkboxes[window._lt("Trim title spaces after reading")],
    }


def _open_button(dialog):
    buttons = dialog.findChild(QDialogButtonBox)
    return buttons.button(QDialogButtonBox.Open) or buttons.button(QDialogButtonBox.Ok)


@pytest.mark.parametrize("profile_key", [profile.key for profile in PIANO_PROFILES])
def test_image_options_follow_preparation_without_drive_controls(
    destination_window, monkeypatch, tmp_path, profile_key,
):
    window = destination_window(profile_key)
    profile = window._preparation_profile()
    screen_profile = profile_key in {"mark_i", "mark_ii", "mark_ii_xg", "mark_iii"}
    manual_trim = screen_profile
    window.settings.setValue(window.SETTING_READ_FLOPPY_CONVERT_TO_MIDI, False)
    window.settings.setValue(window.SETTING_READ_FLOPPY_TRIM_TITLES, manual_trim)
    window.settings.setValue(window.SETTING_LONG_MIDI_FILENAMES, True)
    source = tmp_path / "disk.img"
    source.touch()
    monkeypatch.setattr(window, "_discover_floppy_devices", lambda: pytest.fail("Opening an image must not discover drives"))

    def inspect(dialog):
        controls = _controls(window, dialog)
        assert len(dialog.findChildren(QCheckBox)) == 3
        assert not dialog.findChildren(QComboBox)
        assert controls["convert_to_midi"].isEnabled() is (not bool(profile.song_format))
        assert controls["convert_to_midi"].isChecked() is (profile.song_format == "midi")
        assert controls["long_filenames"].isEnabled() is (not window._preparation_requires_dos83_filenames())
        assert controls["long_filenames"].isChecked() is (not window._preparation_requires_dos83_filenames())
        assert controls["trim_titles"].isEnabled() is (not (screen_profile or profile.trim_title_spaces))
        assert controls["trim_titles"].isChecked() is profile.trim_title_spaces
        for control in controls.values():
            if not control.isEnabled():
                assert profile.label in control.toolTip()
                assert "Custom" in control.toolTip()
        hints = [label.text() for label in dialog.findChildren(QLabel) if "Preparing for" in label.text()]
        assert hints == ([window._preparation_options_hint()] if profile.song_format else [])
        dialog.findChild(QLineEdit, "imagePath").setText(str(source))
        return QDialog.Accepted

    monkeypatch.setattr(window, "_exec_child_dialog", inspect)
    result = window._choose_image_open_options()

    assert result["source"] == str(source)
    assert result["convert_to_midi"] is (profile.song_format == "midi")
    assert result["long_filenames"] is (not window._preparation_requires_dos83_filenames())
    assert result["trim_titles"] is profile.trim_title_spaces
    assert not window.settings.value(window.SETTING_READ_FLOPPY_CONVERT_TO_MIDI, type=bool)
    assert window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool) is manual_trim
    assert window.settings.value(window.SETTING_LONG_MIDI_FILENAMES, type=bool)


@pytest.mark.parametrize("accepted", (False, True))
def test_image_options_save_editable_choices_only_after_accepting(
    destination_window, monkeypatch, tmp_path, accepted,
):
    window = destination_window("custom")
    window.settings.setValue(window.SETTING_READ_FLOPPY_CONVERT_TO_MIDI, False)
    window.settings.setValue(window.SETTING_READ_FLOPPY_TRIM_TITLES, False)
    window._set_long_midi_filenames_enabled(True)
    source = tmp_path / "disk.img"
    source.touch()

    def inspect(dialog):
        dialog.findChild(QLineEdit, "imagePath").setText(str(source))
        for control in _controls(window, dialog).values():
            assert control.isEnabled()
            control.setChecked(not control.isChecked())
        return QDialog.Accepted if accepted else QDialog.Rejected

    monkeypatch.setattr(window, "_exec_child_dialog", inspect)
    result = window._choose_image_open_options()

    if accepted:
        assert result == {"source": str(source), "convert_to_midi": True, "long_filenames": False, "trim_titles": True}
    else:
        assert result is None
    assert window.settings.value(window.SETTING_READ_FLOPPY_CONVERT_TO_MIDI, type=bool) is accepted
    assert window.settings.value(window.SETTING_READ_FLOPPY_TRIM_TITLES, type=bool) is accepted
    assert window.settings.value(window.SETTING_LONG_MIDI_FILENAMES, type=bool) is not accepted


def test_image_options_browse_uses_saved_location_and_existing_filters(destination_window, monkeypatch, tmp_path):
    window = destination_window("custom")
    window.settings.setValue(window.SETTING_OPEN_IMAGE_LOCATION, str(tmp_path))
    source = tmp_path / "selected.img"
    source.touch()
    selections = []

    def browse(_parent, _title, directory, filters):
        assert directory == str(tmp_path)
        assert filters == window._image_open_filters()
        selections.append(str(source))
        return str(source), ""

    def inspect(dialog):
        path = dialog.findChild(QLineEdit, "imagePath")
        assert not path.text()
        assert not _open_button(dialog).isEnabled()
        browse_button = next(button for button in dialog.findChildren(QPushButton) if "Browse" in button.text())
        browse_button.click()
        assert path.text() == str(source)
        assert _open_button(dialog).isEnabled()
        return QDialog.Accepted

    monkeypatch.setattr(main_window.QFileDialog, "getOpenFileName", browse)
    monkeypatch.setattr(window, "_exec_child_dialog", inspect)

    assert window._choose_image_open_options()["source"] == str(source)
    assert selections == [str(source)]


def test_image_options_invalid_path_keeps_dialog_open(destination_window, monkeypatch, tmp_path):
    window = destination_window("custom")
    notices = []
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *_args: notices.append(_args[2]))

    def inspect(dialog):
        dialog.findChild(QLineEdit, "imagePath").setText(str(tmp_path / "missing.img"))
        _open_button(dialog).click()
        assert dialog.result() != QDialog.Accepted
        return QDialog.Rejected

    monkeypatch.setattr(window, "_exec_child_dialog", inspect)
    assert window._choose_image_open_options() is None
    assert len(notices) == 1


def test_cancelling_image_options_does_not_load_or_change_pending_options(destination_window, monkeypatch):
    window = destination_window("custom")
    window.pendingFloppyReadConvertToMidi = True
    window.pendingFloppyReadLongFilenames = True
    window.pendingFloppyReadTrimTitles = True
    monkeypatch.setattr(window, "_choose_image_open_options", lambda: None)
    monkeypatch.setattr(window, "load_image_file", lambda *_a, **_k: pytest.fail("Cancelled image selection must not load"))

    window.open_image_dialog()

    assert window.pendingFloppyReadConvertToMidi
    assert window.pendingFloppyReadLongFilenames
    assert window.pendingFloppyReadTrimTitles


@pytest.mark.parametrize("eseq", (False, True))
@pytest.mark.parametrize("enabled", (False, True))
def test_open_image_applies_selected_song_options_to_real_image(
    destination_window, monkeypatch, tmp_path, eseq, enabled,
):
    window = destination_window("custom")
    midi = mido.MidiFile(file=io.BytesIO(_song(0)))
    midi.tracks[0][0].name = "  Moon   River  "
    stream = io.BytesIO()
    midi.save(file=stream)
    song = tmp_path / ("SONG.FIL" if eseq else "SONG.MID")
    song.write_bytes(convert_midi_bytes_to_eseq_bytes(stream.getvalue()) if eseq else stream.getvalue())
    files = [song]
    if eseq:
        catalog = tmp_path / "PIANODIR.FIL"
        catalog.write_bytes(build_pianodir_bytes([PianodirTrackEntry(song.name, str(song), "  Moon   River  ")]))
        files.append(catalog)
    image_path = _make_image(tmp_path, files)
    original = _digest(image_path)
    options = {"source": str(image_path), "convert_to_midi": enabled and eseq,
               "long_filenames": enabled, "trim_titles": enabled}
    def choose_image(dialog):
        dialog.findChild(QLineEdit, "imagePath").setText(str(image_path))
        for key, control in _controls(window, dialog).items():
            control.setChecked(options[key])
        return QDialog.Accepted

    monkeypatch.setattr(window, "_exec_child_dialog", choose_image)
    monkeypatch.setattr(window, "_offer_post_load_sequence_conversions", lambda: None)

    def load_image(**kwargs):
        assert kwargs["load_kind"] == "image"
        assert window.pendingFloppyReadConvertToMidi is (enabled and eseq)
        assert window.pendingFloppyReadLongFilenames is enabled
        assert window.pendingFloppyReadTrimTitles is enabled
        session = FloppyImageSession.load(kwargs["source"])
        window.diskLoadContext = {"load_kind": "image"}
        window._set_disk_load_busy(True)
        window._on_disk_load_success(session, session.list_entries())
        window._on_disk_load_finished()
        return True

    monkeypatch.setattr(window, "_start_disk_load_worker", load_image)
    window.open_image_dialog()
    _settle_import()

    row, _source, kind, _filename = next(window._preparation_song_rows())
    assert kind == ("eseq" if eseq and not enabled else "midi")
    if enabled:
        assert window._row_raw_title(row) == "Moon River"
        assert window.table.item(row, 3).text() == "01 - Moon River.mid"
    else:
        assert window.table.item(row, 3).text() == song.name
        if not eseq:
            assert window._row_raw_title(row) == "  Moon   River  "
    assert _digest(image_path) == original
    assert window.settings.value(window.SETTING_OPEN_IMAGE_LOCATION) == str(tmp_path)
