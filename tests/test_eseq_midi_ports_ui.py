"""The conversion and Save As workflow keeps rejected multiport songs as MIDI."""

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.preparation_profiles import SETTING_PROFILE
from test_eseq_midi_ports import _midi, _notes, _port
from test_zip_drop import application, window


@pytest.mark.parametrize("controller_port", [7, 8])
def test_conversion_action_and_save_as_respect_independent_destinations(
    window, tmp_path, monkeypatch, controller_port,
):
    source = tmp_path / "PORTS.MID"
    original = _midi(_notes(), [(0, _port(controller_port)), (240, b"\xb0\x78\x00")])
    source.write_bytes(original)
    window.settings.setValue(SETTING_PROFILE, "custom")
    window._load_regular_files([str(source)], "Imported", prepare_destination=False)
    errors = []
    monkeypatch.setattr(window, "_show_error_list", lambda _title, _text, messages, **_kw: errors.extend(messages))

    window.convert_all_midi_to_eseq()

    rejected = controller_port != 7
    assert bool(errors) is rejected
    assert bool(window.pendingRegularConversions) is not rejected
    assert window.pendingGeneratePianodir is not rejected
    if rejected:
        assert "multiple MIDI ports (7, 8)" in errors[0]
        assert "independent notes and controllers" in errors[0]
        assert window.table.item(0, 3).text() == "PORTS.MID"
        assert window._listed_file_title_mode(str(source)) == "midi"

    destination = tmp_path / "saved"
    destination.mkdir()
    window.album_subfolder_checkbox.setChecked(False)
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *_a, **_kw: str(destination))
    window.save_as_changes()

    assert source.read_bytes() == original
    names = {path.name for path in destination.iterdir()}
    if rejected:
        assert names == {"PORTS.MID"}
        assert (destination / "PORTS.MID").read_bytes() == original
    else:
        assert names == {"PORTS.FIL", "PIANODIR.FIL"}
        assert main_window.is_eseq_file(str(destination / "PORTS.FIL"))
