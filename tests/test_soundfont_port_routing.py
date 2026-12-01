"""SoundFont rendering must not combine independently addressed MIDI ports."""

import io
import hashlib
import json
from pathlib import Path
import time
import wave

import mido
import pytest
from PySide6.QtTest import QTest

from aps_midi_prep_tool_app import main_window
from test_file_inspection_actions import application, dialog_factory, _item


def _note_track(port=7, *, note=60):
    events = [] if port is None else [mido.MetaMessage("midi_port", port=port)]
    return mido.MidiTrack(events + [
        mido.Message("note_on", channel=0, note=note, velocity=80),
        mido.Message("note_off", channel=0, note=note, time=480),
    ])


def _port_midi(case):
    song = mido.MidiFile(type=1, ticks_per_beat=480)
    song.tracks.append(_note_track())
    if case == "second_notes":
        song.tracks.append(_note_track(8, note=67))
    elif case == "second_controller":
        song.tracks.append(mido.MidiTrack([
            mido.MetaMessage("midi_port", port=8),
            mido.Message("control_change", channel=0, control=120, value=0, time=120),
        ]))
    elif case == "second_sysex":
        song.tracks.append(mido.MidiTrack([
            mido.MetaMessage("midi_port", port=8),
            mido.Message("sysex", data=[0x7E, 0x7F, 0x09, 0x01], time=120),
        ]))
    elif case == "port_switch":
        song.tracks[0].extend([
            mido.MetaMessage("midi_port", port=8),
            mido.Message("control_change", channel=0, control=64, value=127),
        ])
    elif case == "implicit_default":
        song.tracks.append(_note_track(None, note=67))
    elif case == "shared_nonzero":
        song.tracks.append(_note_track(7, note=67))
    elif case == "unused_declarations":
        song.tracks.append(mido.MidiTrack([
            mido.MetaMessage("midi_port", port=8),
            mido.MetaMessage("track_name", name="Metadata only"),
            mido.MetaMessage("midi_port", port=9),
        ]))
    elif case == "switch_before_use":
        song.tracks[0].insert(0, mido.MetaMessage("midi_port", port=8))
        song.tracks[0].append(mido.MetaMessage("midi_port", port=9))
    elif case == "default_only":
        song.tracks[:] = [_note_track(None)]
    elif case == "second_escaped_sysex":
        # Append a raw F7 escape below; mido serializes normal SysEx as F0.
        pass
    else:
        raise AssertionError(case)
    output = io.BytesIO()
    song.save(file=output)
    payload = output.getvalue()
    if case == "second_escaped_sysex":
        second_track = (
            b"\x00\xff\x21\x01\x08"  # Port 8.
            b"\x78\xf7\x06\xf0\x7e\x7f\x09\x01\xf7"  # Escaped GM Reset at tick 120.
            b"\x00\xff\x2f\x00"
        )
        payload = (payload[:10] + (2).to_bytes(2, "big") + payload[12:]
                   + b"MTrk" + len(second_track).to_bytes(4, "big") + second_track)
    return payload


@pytest.fixture
def synth_probe(tmp_path, monkeypatch):
    """Replace only process launch; keep validation, workers, and publication real."""
    soundfont = tmp_path / "test.sf2"
    soundfont.write_bytes(b"test font")
    starts = []

    class Synth:
        returncode = 0

        def __init__(self, args, **_kwargs):
            starts.append(args)
            Path(args[args.index("-F") + 1]).write_bytes(b"complete rendered audio")

        def communicate(self, timeout=None):
            return "", ""

    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "test-fluidsynth")
    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "test-lame")
    monkeypatch.setattr(main_window, "_deprioritize_preview_process", lambda _process: None)
    monkeypatch.setattr(main_window.subprocess, "Popen", Synth)
    return soundfont, starts


@pytest.mark.parametrize("case", [
    "second_notes", "second_controller", "second_sysex", "second_escaped_sysex",
    "port_switch", "implicit_default",
])
def test_render_helper_rejects_multiple_used_ports_before_launch(tmp_path, synth_probe, case):
    soundfont, starts = synth_probe
    source = tmp_path / "source.mid"
    original = _port_midi(case)
    source.write_bytes(original)
    output = tmp_path / "existing.wav"
    output.write_bytes(b"previous recording")

    with pytest.raises(RuntimeError, match="MIDI ports?"):
        main_window._render_midi_file_to_wav(str(source), str(soundfont), str(output))

    assert starts == []
    assert source.read_bytes() == original
    assert output.read_bytes() == b"previous recording"


@pytest.mark.parametrize("case", [
    "shared_nonzero", "unused_declarations", "switch_before_use", "default_only",
])
def test_render_helper_allows_one_used_port_despite_other_metadata(tmp_path, synth_probe, case):
    soundfont, starts = synth_probe
    source = tmp_path / "source.mid"
    original = _port_midi(case)
    source.write_bytes(original)
    output = tmp_path / "output.wav"

    main_window._render_midi_file_to_wav(str(source), str(soundfont), str(output))

    assert len(starts) == 1
    assert output.read_bytes() == b"complete rendered audio"
    assert source.read_bytes() == original


def _finish_render(dialog, application):
    deadline = time.monotonic() + 10
    while dialog.inspection_render_worker is not None and time.monotonic() < deadline:
        QTest.qWait(10)
    worker = dialog.inspection_render_worker
    if worker is not None:
        worker.cancel()
        worker.wait(5000)
        application.processEvents()
    assert dialog.inspection_render_worker is None, "Audio worker did not finish"


@pytest.mark.parametrize("scope", ["selected", "batch"])
@pytest.mark.parametrize("output_format", ["wav", "mp3"])
@pytest.mark.parametrize("case", ["second_notes", "second_controller", "second_sysex"])
def test_export_action_rejects_used_ports_and_preserves_files(
        dialog_factory, application, tmp_path, monkeypatch, scope, output_format, case):
    source = tmp_path / "source.mid"
    original = _port_midi(case)
    source.write_bytes(original)
    output_dir = tmp_path / "exports"
    output_dir.mkdir()
    output = output_dir / f"source.{output_format}"
    output.write_bytes(b"previous recording")
    soundfont = tmp_path / "test.sf2"
    soundfont.write_bytes(b"test font")
    dialog = dialog_factory([_item(source)])
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "test-fluidsynth")
    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "test-lame")
    dialog.soundfont_combo.addItem("Test font", str(soundfont))
    dialog.soundfont_combo.setCurrentIndex(dialog.soundfont_combo.count() - 1)
    starts, warnings, successes = [], [], []

    def launch(*args, **kwargs):
        starts.append((args, kwargs))
        raise RuntimeError("Unexpected synthesizer launch")

    monkeypatch.setattr(main_window.subprocess, "Popen", launch)
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", lambda *_a, **_k: (
        str(output), f"{output_format.upper()} Audio (*.{output_format})",
    ))
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", lambda *_a, **_k: str(output_dir))
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a, **_k: main_window.QMessageBox.Yes)
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *a, **k: warnings.append((a, k)))
    monkeypatch.setattr(main_window.QMessageBox, "information", lambda *a, **k: successes.append((a, k)))

    if scope == "selected":
        dialog.render_selected_song_action.trigger()
    else:
        getattr(dialog, f"render_all_{output_format}_action").trigger()
    if scope == "batch":
        assert isinstance(dialog.inspection_render_worker, main_window.BatchAudioRenderWorker)
    _finish_render(dialog, application)

    assert not starts and not successes
    assert warnings and "MIDI port" in repr(warnings)
    assert output.read_bytes() == b"previous recording"
    assert list(output_dir.iterdir()) == [output]
    assert source.read_bytes() == original
    assert not list(tmp_path.rglob(".aps_*"))


@pytest.mark.parametrize("output_format", ["wav", "mp3"])
@pytest.mark.parametrize("case", ["second_notes", "second_controller", "second_sysex"])
def test_async_selected_worker_refuses_used_ports_even_without_action_preflight(
        application, tmp_path, synth_probe, output_format, case):
    soundfont, starts = synth_probe
    source = tmp_path / "source.mid"
    original = _port_midi(case)
    source.write_bytes(original)
    output = tmp_path / f"existing.{output_format}"
    output.write_bytes(b"previous recording")
    worker = main_window.InspectionAudioRenderWorker(
        original, str(soundfont), str(output), output_format,
        expected_output=main_window.capture_audio_output(output),
    )
    successes, failures = [], []
    worker.renderFinished.connect(successes.append)
    worker.renderFailed.connect(failures.append)

    worker.start()
    deadline = time.monotonic() + 10
    while worker.isRunning() and time.monotonic() < deadline:
        QTest.qWait(10)
    if worker.isRunning():
        worker.cancel()
    assert worker.wait(5000), "Selected render worker did not stop"
    application.processEvents()

    assert not starts and not successes
    assert len(failures) == 1 and "MIDI port" in failures[0]
    assert output.read_bytes() == b"previous recording"
    assert source.read_bytes() == original
    assert not list(tmp_path.rglob(".aps_*"))


@pytest.mark.parametrize("case", ["shared_nonzero", "unused_declarations"])
def test_selected_action_keeps_one_used_nonzero_port_renderable(
        dialog_factory, application, tmp_path, monkeypatch, synth_probe, case):
    soundfont, starts = synth_probe
    source = tmp_path / "source.mid"
    original = _port_midi(case)
    source.write_bytes(original)
    output = tmp_path / "rendered.wav"
    dialog = dialog_factory([_item(source)])
    dialog.soundfont_combo.addItem("Test font", str(soundfont))
    dialog.soundfont_combo.setCurrentIndex(dialog.soundfont_combo.count() - 1)
    successes = []
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", lambda *_a, **_k: (
        str(output), "WAV Audio (*.wav)",
    ))
    monkeypatch.setattr(main_window.QMessageBox, "information", lambda *a, **k: successes.append((a, k)))

    dialog.render_selected_song_action.trigger()
    assert isinstance(dialog.inspection_render_worker, main_window.InspectionAudioRenderWorker)
    _finish_render(dialog, application)

    assert successes and len(starts) == 1
    assert output.read_bytes() == b"complete rendered audio"
    assert source.read_bytes() == original


@pytest.mark.parametrize("case", ["second_notes", "second_controller", "second_sysex"])
def test_preview_reports_builtin_fallback_and_does_not_reuse_old_merged_audio(
        tmp_path, monkeypatch, synth_probe, case):
    soundfont, starts = synth_probe
    source = tmp_path / "source.mid"
    original = _port_midi(case)
    source.write_bytes(original)
    details = main_window._inspect_midi_bytes(original)
    notes, duration = details["notes"], details["duration"]
    output = tmp_path / "preview.wav"
    cache = main_window.PreviewAudioCache(tmp_path / "cache")
    monkeypatch.setattr(main_window, "_preview_audio_cache", lambda: cache)
    identity = main_window._preview_renderer_identity(str(soundfont))
    legacy_digest = hashlib.sha256(original)
    legacy_digest.update(json.dumps(
        [1, notes, duration, identity], sort_keys=True, separators=(",", ":"),
    ).encode("utf-8"))
    legacy_audio = tmp_path / "old-merged.wav"
    with wave.open(str(legacy_audio), "wb") as audio:
        audio.setparams((1, 2, 44100, 4410, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 4410)
    cache.store(legacy_digest.hexdigest(), legacy_audio, "FluidSynth + old merged performance")
    assert list(cache.directory.glob("*.wav")), "Legacy cache fixture was not populated"
    worker = main_window.MidiPreviewRenderWorker(original, notes, duration, str(output), str(soundfont))
    completed, failed, progress = [], [], []
    worker.previewReady.connect(lambda path, engine: completed.append((path, engine)))
    worker.previewFailed.connect(failed.append)
    worker.progressChanged.connect(lambda _step, _total, text: progress.append(text))

    worker.run()

    assert not starts and not failed
    assert completed == [(str(output), "Built-in piano preview")]
    assert any("MIDI port" in text for text in progress)
    assert output.read_bytes() != legacy_audio.read_bytes()
    assert source.read_bytes() == original
    assert worker._process is None
