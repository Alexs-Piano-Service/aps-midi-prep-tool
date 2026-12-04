"""A single USB receiver must not inherit messages from independent SMF ports."""

import sys
import time
from types import SimpleNamespace

import pytest
from PySide6.QtTest import QTest

from aps_midi_prep_tool_app import main_window
from test_file_inspection_actions import application, dialog_factory, _item
from test_midi_output_identity import _Output, BACKEND
from test_soundfont_port_routing import _port_midi


@pytest.fixture
def receiver(monkeypatch):
    outputs, warnings = [], []

    def create(**kwargs):
        output = _Output(["Test receiver"])
        outputs.append(output)
        return output

    monkeypatch.setitem(sys.modules, "rtmidi", SimpleNamespace(MidiOut=create))
    monkeypatch.setattr(main_window, "_midi_output_ports", lambda: ([(BACKEND, "Test receiver")], ""))
    monkeypatch.setattr(main_window.QMessageBox, "warning",
                        lambda *a, **k: warnings.append(k.get("detailed_text", a[-1])))
    return outputs, warnings


def _wait(worker, application):
    """Wait for a test-owned worker that has no automatic deletion handler."""
    deadline = time.monotonic() + 5
    while worker.isRunning() and time.monotonic() < deadline:
        QTest.qWait(10)
    if worker.isRunning():
        worker.requestInterruption()
    assert worker.wait(5000)
    application.processEvents()


@pytest.mark.parametrize("case", ["second_notes", "second_controller", "second_sysex",
                                 "second_escaped_sysex", "port_switch", "implicit_default"])
def test_worker_rejects_independent_ports_before_creating_device(application, receiver, case):
    outputs, _warnings = receiver
    worker = main_window.MidiOutputWorker(_port_midi(case), "Test receiver", backend_api=BACKEND)
    errors, started = [], []
    worker.playbackFailed.connect(errors.append)
    worker.playbackStarted.connect(lambda *a: started.append(a))
    worker.start()
    _wait(worker, application)
    assert not outputs and not started
    assert len(errors) == 1 and "multiple used MIDI ports" in errors[0]


@pytest.mark.parametrize("case", ["second_notes", "second_controller", "second_sysex"])
def test_play_action_reports_routing_error_and_restores_controls(
        application, dialog_factory, receiver, tmp_path, case):
    outputs, warnings = receiver
    source = tmp_path / "song.mid"
    source.write_bytes(_port_midi(case))
    dialog = dialog_factory([_item(source)])
    dialog.refresh_midi_outputs()
    dialog.output_combo.setCurrentIndex(1)
    assert dialog.output_combo.currentData() == ("midi", BACKEND, "Test receiver")
    dialog.play_button.click()
    assert isinstance(dialog.midi_output_worker, main_window.MidiOutputWorker)
    # The finished handler clears this reference and schedules worker deletion.
    # qWait can process that deletion, so don't poll a retained worker wrapper.
    deadline = time.monotonic() + 5
    while dialog.midi_output_worker is not None and time.monotonic() < deadline:
        QTest.qWait(10)
    assert dialog.midi_output_worker is None, "MIDI output cleanup did not finish"
    assert not outputs
    assert warnings and "multiple used MIDI ports" in warnings[0]
    assert dialog.play_button.isEnabled() and dialog.output_combo.isEnabled()
    assert dialog.refresh_outputs_button.isEnabled()
    assert source.read_bytes() == _port_midi(case)


@pytest.mark.parametrize("case", ["shared_nonzero", "unused_declarations", "switch_before_use", "default_only"])
def test_worker_allows_one_used_port(application, receiver, case):
    outputs, _warnings = receiver
    worker = main_window.MidiOutputWorker(_port_midi(case), "Test receiver", backend_api=BACKEND,
                                          tempo_percent=400)
    errors = []
    worker.playbackFailed.connect(errors.append)
    worker.start()
    _wait(worker, application)
    assert not errors and len(outputs) == 1
    assert outputs[0].opened == [(0, "Test receiver")]
    assert any(message[0] & 0xf0 == 0x90 and message[2] for message in outputs[0].messages)
    assert outputs[0].closed
