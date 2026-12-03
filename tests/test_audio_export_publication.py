"""Audio exports approve the final filename and publish only complete files."""

import errno
import os
from pathlib import Path
import sys
import threading

import pytest

from aps_midi_prep_tool_app import audio_export, main_window
from aps_midi_prep_tool_app.helpers import atomic_file
from test_file_inspection_actions import application, dialog_factory, _item, _midi


@pytest.mark.parametrize("output_format", ["wav", "mp3"])
@pytest.mark.parametrize("decision", [
    "decline", "accept", "new", "appears_during_render", "replaced_during_render",
    "replaced_during_confirmation", "edited_during_render",
])
def test_selected_action_approves_final_filename_and_keeps_that_approval(
        application, dialog_factory, tmp_path, monkeypatch, output_format, decision):
    source = tmp_path / "source.mid"
    source.write_bytes(_midi())
    original_midi = source.read_bytes()
    soundfont = tmp_path / "piano.sf2"
    soundfont.write_bytes(b"test SoundFont")
    selected = tmp_path / "customer.backup"
    destination = tmp_path / f"customer.backup.{output_format}"
    original_audio = b"previous complete recording"
    competing_audio = b"another complete recording!"
    if decision in {
        "decline", "accept", "replaced_during_render", "replaced_during_confirmation",
        "edited_during_render",
    }:
        destination.write_bytes(original_audio)
    dialog = dialog_factory([_item(source)])
    dialog.soundfont_combo.addItem("Test piano", str(soundfont))
    dialog.soundfont_combo.setCurrentIndex(dialog.soundfont_combo.count() - 1)
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "fluidsynth")
    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "lame")
    confirmations, render_threads, notices, warnings, temporary_paths = [], [], [], [], []
    gui_thread = threading.get_ident()

    def choose(*_args, **kwargs):
        # APS must ask about the resolved name itself, once, rather than
        # relying on Qt's confirmation of the unextended name.
        assert kwargs["options"] & main_window.QFileDialog.DontConfirmOverwrite
        return str(selected), f"{output_format.upper()} Audio (*.{output_format})"

    def confirm(_parent, _title, prompt, _buttons, default):
        assert not render_threads
        assert str(destination.parent) in prompt and destination.name in prompt
        assert default == main_window.QMessageBox.No
        confirmations.append(prompt)
        if decision == "replaced_during_confirmation":
            destination.unlink()
            destination.write_bytes(competing_audio)
        return main_window.QMessageBox.No if decision == "decline" else main_window.QMessageBox.Yes

    def render(midi_path, _soundfont, wav_path, **_kwargs):
        render_threads.append(threading.get_ident())
        temporary_paths.extend([Path(midi_path), Path(wav_path)])
        assert Path(midi_path).read_bytes().startswith(b"MThd")
        if decision == "replaced_during_render":
            destination.unlink()
        if decision in {"appears_during_render", "replaced_during_render"}:
            destination.write_bytes(competing_audio)
        if decision == "edited_during_render":
            info = destination.stat()
            assert len(original_audio) == len(competing_audio)
            destination.write_bytes(competing_audio)
            os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))
        Path(wav_path).write_bytes(b"rendered WAV")

    def convert(_wav_path, output_path, actual_format, **_kwargs):
        assert actual_format == output_format
        temporary_paths.append(Path(output_path))
        assert Path(output_path) != destination
        Path(output_path).write_bytes(b"complete exported audio")

    def information(parent, _title, message):
        assert parent is dialog
        assert threading.get_ident() == gui_thread
        notices.append(message)

    def warning(parent, _title, message, **kwargs):
        assert parent is dialog
        assert threading.get_ident() == gui_thread
        warnings.append((message, kwargs.get("detailed_text")))

    # Keep the QObject-bound receivers intact. Replacing them with list.append
    # changes the connection context and bypasses the real GUI-thread handlers.
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(main_window.QMessageBox, "question", confirm)
    monkeypatch.setattr(main_window.QMessageBox, "information", information)
    monkeypatch.setattr(main_window.QMessageBox, "warning", warning)
    monkeypatch.setattr(main_window, "_render_midi_file_to_wav", render)
    monkeypatch.setattr(main_window, "_convert_wav_for_audio_export", convert)

    dialog.render_selected_song_action.trigger()

    # Exercise native QThread startup and finished delivery. Running run() on
    # the GUI thread and emitting finished ourselves bypasses Qt's lifecycle.
    worker = dialog.inspection_render_worker
    should_render = decision not in {"decline", "replaced_during_confirmation"}
    assert (worker is not None) == should_render
    if worker is not None:
        assert worker.parent() is dialog
        assert worker.wait(5000), "Audio export worker did not finish"
        application.processEvents()
    assert dialog.inspection_render_worker is None
    assert dialog.render_selected_song_action.isEnabled()

    assert len(confirmations) == (1 if decision in {
        "decline", "accept", "replaced_during_render", "replaced_during_confirmation",
        "edited_during_render",
    } else 0)
    assert len(render_threads) == int(should_render)
    assert all(thread_id != gui_thread for thread_id in render_threads)
    expected_success = decision in {"accept", "new"}
    assert len(notices) == int(expected_success)
    if expected_success:
        assert str(destination) in notices[0]
        assert dialog.preview_progress_label.text() == f"Rendered song: {destination}"
    render_failed = decision in {
        "appears_during_render", "replaced_during_render", "edited_during_render",
    }
    assert len(warnings) == int(render_failed or decision == "replaced_during_confirmation")
    if render_failed:
        assert warnings[0][1], "Publication failure must retain its error details"
        assert dialog.preview_progress_label.text() == "Song render failed."
    elif warnings:
        assert "The output changed" in warnings[0][0]
        assert warnings[0][1] is None
    expected_audio = (
        b"complete exported audio" if expected_success else
        original_audio if decision == "decline" else competing_audio
    )
    assert destination.read_bytes() == expected_audio
    assert not selected.exists()
    assert source.read_bytes() == original_midi
    assert all(not path.exists() for path in temporary_paths)
    assert not list(tmp_path.glob(".aps_*"))


@pytest.mark.parametrize("output_format", ["wav", "mp3"])
def test_selected_worker_does_not_approve_an_existing_output_by_default(
        tmp_path, monkeypatch, output_format):
    destination = tmp_path / f"recording.{output_format}"
    destination.write_bytes(b"previous complete recording")
    worker = main_window.InspectionAudioRenderWorker(
        _midi(), "piano.sf2", str(destination), output_format,
    )
    successes, failures, temporary_paths = [], [], []
    worker.renderFinished.connect(successes.append)
    worker.renderFailed.connect(failures.append)

    def render(midi_path, _soundfont, wav_path, **_kwargs):
        temporary_paths.extend([Path(midi_path), Path(wav_path)])
        Path(wav_path).write_bytes(b"rendered WAV")

    def convert(_wav_path, output_path, _format, **_kwargs):
        temporary_paths.append(Path(output_path))
        Path(output_path).write_bytes(b"complete exported audio")

    monkeypatch.setattr(main_window, "_render_midi_file_to_wav", render)
    monkeypatch.setattr(main_window, "_convert_wav_for_audio_export", convert)
    worker.run()

    assert not successes and failures
    assert destination.read_bytes() == b"previous complete recording"
    assert all(not path.exists() for path in temporary_paths)
    assert not list(tmp_path.glob(".aps_*"))


@pytest.fixture
def batch_export(tmp_path, monkeypatch):
    source = tmp_path / "source.mid"
    source.write_bytes(_midi())
    output_dir = tmp_path / "exports"
    output_dir.mkdir()
    temporary_paths = []

    def render(midi_path, _soundfont, wav_path, **_kwargs):
        temporary_paths.extend([Path(midi_path), Path(wav_path)])
        Path(wav_path).write_bytes(b"complete rendered WAV" * 20)

    monkeypatch.setattr(main_window, "_render_midi_file_to_wav", render)

    def create(output_format):
        worker = main_window.BatchAudioRenderWorker(
            [{"path": str(source), "label": source.name}],
            "piano.sf2", str(output_dir), output_format,
        )
        completed, failed = [], []
        worker.renderFinished.connect(lambda count, failures: completed.append((count, failures)))
        worker.renderFailed.connect(failed.append)
        return worker, completed, failed

    yield create, output_dir, temporary_paths
    assert source.read_bytes() == _midi()
    assert all(not path.exists() for path in temporary_paths)
    assert not list(output_dir.glob(".aps_*"))


def test_batch_wav_copy_failure_leaves_no_truncated_final_file(batch_export, monkeypatch):
    create, output_dir, temporary_paths = batch_export
    worker, completed, failed = create("wav")
    previous = output_dir / "source.wav"
    previous.write_bytes(b"previous complete recording")

    def disk_full(_source, output_path, *_args, **_kwargs):
        temporary_paths.append(Path(output_path))
        Path(output_path).write_bytes(b"x" * 64)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(main_window.shutil, "copy2", disk_full)
    worker.run()

    assert completed and completed[0][0] == 0
    assert "No space" in completed[0][1][0]
    assert not failed
    assert previous.read_bytes() == b"previous complete recording"
    assert list(output_dir.iterdir()) == [previous]


@pytest.mark.parametrize("ignore_terminate", [False, True], ids=["terminate", "kill-fallback"])
def test_batch_mp3_cancellation_removes_partial_encoder_output(batch_export, monkeypatch, ignore_terminate):
    create, output_dir, temporary_paths = batch_export
    worker, completed, failed = create("mp3")
    processes = []

    class Encoder:
        def __init__(self, args, **_kwargs):
            self.returncode = None
            self.terminated = False
            self.reaped = False
            self.output = Path(args[-1])
            temporary_paths.append(self.output)
            self.output.write_bytes(b"partial playable MP3")
            processes.append(self)

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            if not ignore_terminate:
                self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

        def communicate(self, timeout=None):
            assert self.output.exists(), "The encoder must exit before staging is removed"
            if self.returncode is None:
                raise main_window.subprocess.TimeoutExpired("lame", timeout)
            self.reaped = True
            return "", ""

    monkeypatch.setattr(worker, "_cancel_requested", lambda: bool(processes))
    monkeypatch.setattr(main_window, "_find_lame_command", lambda: "lame")
    monkeypatch.setattr(main_window.subprocess, "Popen", Encoder)
    worker.run()

    assert not completed
    assert failed and "cancelled" in failed[0].lower()
    assert len(processes) == 1 and processes[0].terminated and processes[0].reaped
    assert processes[0].returncode == (-9 if ignore_terminate else -15)
    assert not list(output_dir.iterdir())


@pytest.mark.parametrize("output_format", ["wav", "mp3"])
def test_batch_cancellation_after_conversion_does_not_publish(batch_export, monkeypatch, output_format):
    create, output_dir, temporary_paths = batch_export
    worker, completed, failed = create(output_format)
    cancelled = [False]
    monkeypatch.setattr(worker, "_cancel_requested", lambda: cancelled[0])

    def convert(_wav_path, output_path, _format, **_kwargs):
        temporary_paths.append(Path(output_path))
        Path(output_path).write_bytes(b"complete export")
        cancelled[0] = True

    monkeypatch.setattr(main_window, "_convert_wav_for_audio_export", convert)
    worker.run()

    assert not completed
    assert failed and "cancelled" in failed[0].lower()
    assert not list(output_dir.iterdir())


@pytest.mark.parametrize("output_format", ["wav", "mp3"])
def test_batch_preserves_destination_created_while_rendering(batch_export, monkeypatch, output_format):
    create, output_dir, temporary_paths = batch_export
    worker, completed, failed = create(output_format)
    destination = output_dir / f"source.{output_format}"

    def convert(_wav_path, output_path, _format, **_kwargs):
        destination.write_bytes(b"another complete recording")
        if Path(output_path) != destination:
            temporary_paths.append(Path(output_path))
        Path(output_path).write_bytes(b"complete APS export")

    monkeypatch.setattr(main_window, "_convert_wav_for_audio_export", convert)
    worker.run()

    assert destination.read_bytes() == b"another complete recording"
    assert not failed and len(completed) == 1
    count, failures = completed[0]
    other_outputs = [path for path in output_dir.iterdir() if path != destination]
    if count:
        assert count == 1 and not failures
        assert len(other_outputs) == 1
        assert other_outputs[0].read_bytes() == b"complete APS export"
    else:
        assert failures and not other_outputs


@pytest.mark.parametrize("output_format", ["wav", "mp3"])
def test_batch_publishes_completed_output_from_private_destination_staging(
        batch_export, monkeypatch, output_format):
    create, output_dir, temporary_paths = batch_export
    worker, completed, failed = create(output_format)
    destination = output_dir / f"source.{output_format}"

    def convert(_wav_path, output_path, _format, **_kwargs):
        stage = Path(output_path)
        temporary_paths.append(stage)
        assert output_dir in stage.parents
        assert stage != destination
        stage.write_bytes(b"part")
        assert not destination.exists()
        stage.write_bytes(b"complete APS export")
        assert not destination.exists()

    monkeypatch.setattr(main_window, "_convert_wav_for_audio_export", convert)
    worker.run()

    assert not failed and completed == [(1, [])]
    assert destination.read_bytes() == b"complete APS export"
    assert list(output_dir.iterdir()) == [destination]


def _make_symlink(link, target):
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks are unavailable: {exc}")


@pytest.mark.parametrize("entry", ["file", "dangling-symlink"])
def test_audio_publication_refuses_an_entry_appearing_at_the_atomic_boundary(
        tmp_path, monkeypatch, entry):
    staged, destination = tmp_path / "stage.wav", tmp_path / "recording.wav"
    staged.write_bytes(b"complete APS export")
    operation = "rename" if os.name == "nt" else "link"
    original = getattr(os, operation)

    def occupy_then_publish(source, output, *_args, **kwargs):
        if entry == "file":
            destination.write_bytes(b"another complete recording")
        else:
            _make_symlink(destination, tmp_path / "missing.wav")
        return original(source, output, *_args, **kwargs)

    monkeypatch.setattr(audio_export.os, operation, occupy_then_publish)
    with pytest.raises(FileExistsError):
        audio_export.publish_audio_output(staged, destination)

    assert staged.read_bytes() == b"complete APS export"
    if entry == "file":
        assert destination.read_bytes() == b"another complete recording"
    else:
        assert destination.is_symlink()
        assert not (tmp_path / "missing.wav").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux exclusive rename fallback")
@pytest.mark.parametrize("racing_output", [False, True])
def test_audio_publication_without_hardlinks_stays_atomic_and_exclusive(
        tmp_path, monkeypatch, racing_output):
    staged, destination = tmp_path / "stage.wav", tmp_path / "recording.wav"
    staged.write_bytes(b"complete APS export")

    def no_links(*_args, **_kwargs):
        if racing_output:
            destination.write_bytes(b"another complete recording")
        raise OSError(errno.EOPNOTSUPP, "No hard links")

    monkeypatch.setattr(atomic_file.os, "link", no_links)
    if racing_output:
        with pytest.raises(FileExistsError):
            audio_export.publish_audio_output(staged, destination)
        assert destination.read_bytes() == b"another complete recording"
        assert staged.read_bytes() == b"complete APS export"
    else:
        audio_export.publish_audio_output(staged, destination)
        assert destination.read_bytes() == b"complete APS export"
        assert not staged.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows rename is already exclusive")
def test_audio_publication_does_not_stream_into_public_output_when_atomic_move_unavailable(
        tmp_path, monkeypatch):
    staged, destination = tmp_path / "stage.wav", tmp_path / "recording.wav"
    staged.write_bytes(b"complete APS export")

    def unsupported(*_args, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "Atomic publication unavailable")

    monkeypatch.setattr(atomic_file.os, "link", unsupported)
    monkeypatch.setattr(atomic_file, "_rename_noreplace", unsupported)
    with pytest.raises(OSError):
        audio_export.publish_audio_output(staged, destination)
    assert not destination.exists()
    assert staged.read_bytes() == b"complete APS export"


def test_audio_replacement_approval_is_bound_to_its_original_path(tmp_path):
    approved, other, staged = (tmp_path / name for name in ("approved.wav", "other.wav", "stage.wav"))
    approved.write_bytes(b"previous recording")
    other.write_bytes(b"previous recording")
    staged.write_bytes(b"complete APS export")
    approval = audio_export.capture_audio_output(approved)

    with pytest.raises(OSError, match="path changed"):
        audio_export.publish_audio_output(staged, other, expected_output=approval)

    assert approved.read_bytes() == other.read_bytes() == b"previous recording"
    assert staged.read_bytes() == b"complete APS export"


def test_audio_replacement_approval_does_not_follow_a_later_symlink(tmp_path):
    approved, target, staged = (tmp_path / name for name in ("approved.wav", "target.wav", "stage.wav"))
    approved.write_bytes(b"previous recording")
    target.write_bytes(b"unrelated recording")
    staged.write_bytes(b"complete APS export")
    approval = audio_export.capture_audio_output(approved)
    approved.unlink()
    _make_symlink(approved, target)

    with pytest.raises(OSError):
        audio_export.publish_audio_output(staged, approved, expected_output=approval)

    assert approved.is_symlink()
    assert target.read_bytes() == b"unrelated recording"
    assert staged.read_bytes() == b"complete APS export"
