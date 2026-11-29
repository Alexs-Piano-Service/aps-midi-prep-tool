"""Legacy pedal repair retains each port's releases through the action and Save."""

import pytest

from aps_midi_prep_tool_app import main_window
from test_pedal_playback_timeline import _midi, _pedals
from test_save_as_overwrite import window


@pytest.mark.parametrize("reset", [
    b"\xF0\x05\x7E\x7F\x09\x01\xF7",  # GM reset
    b"\xB2\x79\x00",  # Channel 3 Reset All Controllers
], ids=["gm", "cc121"])
@pytest.mark.parametrize("same_port", [False, True], ids=["other-port", "same-port"])
@pytest.mark.parametrize("controller", [64, 66, 67])
def test_legacy_pedal_releases_are_scoped_to_reset_port_after_save(
        window, tmp_path, monkeypatch, reset, same_port, controller):
    port = 7 if same_port else 8
    source = tmp_path / "legacy.mid"
    source.write_bytes(_midi(
        [(0, b"\xFF\x21\x01\x07"), (0, b"\xC0\x00"),
         (0, b"\x90\x3C\x50"), (120, bytes([0xB2, controller, 127])),
         (720, b"\xB2\x79\x00"), (960, b"\x80\x3C\x00")],
        [(0, bytes([0xFF, 0x21, 1, port])), (240, reset)],
    ))
    original = source.read_bytes()
    window._load_regular_files([str(source)], "", prepare_destination=False)
    monkeypatch.setattr(window, "_pedal_compatibility_options_dialog", lambda _rows: {
        "repair_disklavier_pedal": True,
        "binary_pedal": False,
        "pedal_cleanup": False,
        "virtual_piano_roll_pedal": False,
        "soften_sustain_pedal": False,
    })
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a: main_window.QMessageBox.Yes)
    window.utilitiesPedalCompatibilityAction.trigger()
    assert str(source) in window.pendingRegularConversions
    assert source.read_bytes() == original

    window.save_pending_changes()

    assert not window._test_errors
    assert not window.pendingRegularConversions
    expected = [(120, 7, bytes([0xB0, controller, 127]))]
    if not same_port:
        expected.append((720, 7, bytes([0xB0, controller, 0])))
    elif reset == b"\xB2\x79\x00":
        expected.append((240, 7, bytes([0xB0, controller, 0])))
    assert _pedals(source.read_bytes()) == expected
