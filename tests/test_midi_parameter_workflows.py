"""Exercise parameter preservation through the edit actions and saved files."""

from pathlib import Path

import mido
import pytest

from aps_midi_prep_tool_app import audio_output_routing, main_window
from test_audio_output_routing import _FakeMediaDevices
from test_file_inspection_actions import _SilentAudioOutput, _SilentPlayer
from test_inspection_staging import _item, window  # noqa: F401
from test_midi_parameter_context import _cc, _midi, _parameter_operations, _select


@pytest.mark.parametrize("action", ["inspection_merge", "type0_piano"])
def test_parameter_writes_survive_edit_and_save(window, tmp_path, monkeypatch, action):
    original = _midi(
        [*[(0, message) for message in _select(1, "rpn", 0, 0)],
         *[(10, message) for message in _select(2, "rpn", 0, 1)],
         (20, _cc(1, 6, 12)), (20, _cc(1, 38, 0))],
        [(40, mido.Message("note_on", channel=1, note=60, velocity=80)),
         (480, mido.Message("note_off", channel=1, note=60))],
    )
    source = tmp_path / "parameters.mid"
    source.write_bytes(original)
    window._load_regular_files([str(source)], "Parameter regression", prepare_destination=False)

    if action == "inspection_merge":
        monkeypatch.setattr(main_window, "QMediaPlayer", _SilentPlayer)
        monkeypatch.setattr(main_window, "QAudioOutput", _SilentAudioOutput)
        monkeypatch.setattr(audio_output_routing, "QMediaDevices", _FakeMediaDevices)
        window.show_file_inspection_tool()
        dialog = window.fileInspectionDialog
        dialog.merge_piano_button.click()
        dialog.close()
    else:
        monkeypatch.setattr(window, "_confirm_type0_conversion", lambda *_args, **_kwargs: True)
        window.convert_all_to_type0()

    staged = Path(_item(window, source)["path"]).read_bytes()
    assert _parameter_operations(staged) == _parameter_operations(original)
    assert source.read_bytes() == original

    window.save_pending_changes()

    assert source.read_bytes() == staged
    assert (tmp_path / "backup" / source.name).read_bytes() == original
    assert not window.pendingRegularConversions
