"""Kill a publisher at real filesystem boundaries and recover from a new process."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from aps_midi_prep_tool_app.helpers import batch_recovery as recovery, file_batch


@pytest.fixture(autouse=True)
def persistent_recovery_location(tmp_path, monkeypatch):
    monkeypatch.setenv("APS_MIDI_BATCH_RECOVERY_DIR", str(tmp_path / "persistent"))


def _interrupt(tmp_path, when="progress", *, local=False):
    songs = tmp_path / "songs"
    songs.mkdir()
    targets = [songs / f"{index}.mid" for index in range(5)]
    for index, path in enumerate(targets):
        path.write_bytes(f"original {index}".encode())
    result = subprocess.run([sys.executable, "-c", """
import hashlib, os, sys
from pathlib import Path
from aps_midi_prep_tool_app.helpers import file_batch, atomic_file
songs, when = Path(sys.argv[1]), sys.argv[2]
targets = [songs / f"{index}.mid" for index in range(5)]
prepared = songs.parent / "prepared.mid"
prepared.write_bytes(b"replacement")
def progress(index, total, path):
    if index == 2 and when in ("progress", "mixed"):
        os._exit(57)
if when == "replace":
    replace = os.replace
    def replace_then_die(src, dst):
        replace(src, dst)
        if Path(dst) == targets[1]:
            os._exit(57)
    atomic_file.os.replace = replace_then_die
if when == "mixed":
    targets[0].unlink()
    file_batch.publish_file_batch([(prepared, targets[0])], delete_files=[targets[1]],
        expected_hashes={targets[1]: hashlib.sha256(targets[1].read_bytes()).hexdigest()},
        progress_callback=progress)
else:
    file_batch.publish_file_batch([(prepared, path) for path in targets],
        recovery_parent=songs if sys.argv[3] == "True" else None,
        progress_callback=progress)
""", str(songs), when, str(local)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 57, result.stderr
    directory, = recovery.find_pending_file_batches()
    return targets, Path(directory)


def _contents(targets):
    return [path.read_bytes() for path in targets]


@pytest.mark.parametrize("when", ["progress", "replace"])
@pytest.mark.parametrize("local", [False, True])
def test_process_death_after_second_publication(tmp_path, when, local):
    targets, directory = _interrupt(tmp_path, when, local=local)
    originals = [f"original {index}".encode() for index in range(5)]
    assert _contents(targets) == [b"replacement"] * 2 + originals[2:]
    manifest = json.loads((directory / "manifest.json").read_text())
    assert Path(manifest["storage"]).parent == (targets[0].parent if local else recovery.recovery_root())
    assert [record["published"] for record in manifest["files"]] == [True, when == "progress", False, False, False]
    assert manifest["files"][1]["publication"]["sha256"] == hashlib.sha256(b"replacement").hexdigest()
    untouched = [path.stat().st_ino for path in targets[2:]]
    retained = recovery.recover_file_batch(directory)
    assert _contents(targets) == originals
    assert [path.stat().st_ino for path in targets[2:]] == untouched
    assert len(retained) == 2 and all(Path(path).read_bytes() == b"replacement" for path in retained)
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["phase"] == "restored"
    assert json.loads((Path(manifest["storage"]) / "manifest.json").read_text()) == manifest
    assert [record["restored"] for record in manifest["files"]] == [True, True, False, False, False]
    assert recovery.find_pending_file_batches() == []


def test_interrupted_addition_and_retirement(tmp_path):
    targets, directory = _interrupt(tmp_path, "mixed")
    assert targets[0].exists() and not targets[1].exists()
    recovery.recover_file_batch(directory)
    assert not targets[0].exists()
    assert targets[1].read_bytes() == b"original 1"


@pytest.mark.parametrize("conflict", ["same-bytes", "changed", "damaged", "redirected"])
def test_conflicts_stop_recovery_before_any_output_changes(tmp_path, conflict):
    targets, directory = _interrupt(tmp_path)
    if conflict == "same-bytes":
        replacement = tmp_path / "other"
        replacement.write_bytes(targets[0].read_bytes())
        stamp = targets[0].stat()
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        os.replace(replacement, targets[0])
    elif conflict == "changed":
        targets[0].write_bytes(b"later user edit")
    elif conflict == "damaged":
        (directory / "original-0000.bin").write_bytes(b"corrupt")
    else:
        path = directory / "manifest.json"
        data = json.loads(path.read_text())
        data["files"][0]["original_file"] = "../unrelated"
        path.write_text(json.dumps(data))
    before = _contents(targets)
    with pytest.raises((OSError, ValueError)):
        recovery.recover_file_batch(directory)
    assert _contents(targets) == before
    assert recovery.find_pending_file_batches() == [str(directory)]


def test_recovery_can_itself_be_interrupted_after_quarantine(tmp_path):
    targets, directory = _interrupt(tmp_path)
    result = subprocess.run([sys.executable, "-c", """
import os, sys
from aps_midi_prep_tool_app.helpers import batch_recovery
rename = os.rename
def detach(src, dst):
    rename(src, dst)
    if os.path.basename(dst) == "captured":
        os._exit(58)
os.rename = detach
batch_recovery.recover_file_batch(sys.argv[1])
""", str(directory)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 58, result.stderr
    assert not targets[1].exists()
    retained = recovery.recover_file_batch(directory)
    assert len(retained) == 2
    assert _contents(targets) == [f"original {index}".encode() for index in range(5)]
    assert not recovery.find_pending_file_batches()


def test_running_save_never_offered_for_restore(tmp_path):
    staged = tmp_path / "prepared"
    staged.write_bytes(b"output")
    def check_live(*_args):
        assert not recovery.find_pending_file_batches()
        directory, = recovery.recovery_root().glob("aps_file_batch_*")
        with pytest.raises(RuntimeError, match="Another APS"):
            recovery.recover_file_batch(directory)
    file_batch.publish_file_batch([(staged, tmp_path / "song.mid")], progress_callback=check_live)
    assert not list(recovery.recovery_root().iterdir())


def test_checkpoint_failure_rolls_back_before_progress(tmp_path, monkeypatch):
    staged = tmp_path / "prepared"
    staged.write_bytes(b"output")
    target = tmp_path / "existing.mid"
    target.write_bytes(b"original")
    save = recovery.write_manifest
    def fail_checkpoint(directory, manifest):
        if manifest["phase"] == "publishing" and manifest["files"][0]["published"]:
            raise OSError("checkpoint failed")
        save(directory, manifest)
    monkeypatch.setattr(recovery, "write_manifest", fail_checkpoint)
    progress = []
    with pytest.raises(file_batch.FileBatchWriteError, match="checkpoint failed"):
        file_batch.publish_file_batch([(staged, target)], progress_callback=lambda *args: progress.append(args))
    assert not progress
    assert target.read_bytes() == b"original"
    assert not recovery.find_pending_file_batches()


@pytest.mark.parametrize("restore", [False, True])
def test_startup_dialog_allows_deferral_and_explicit_restore(tmp_path, monkeypatch, qt_application, restore):
    from aps_midi_prep_tool_app import rename_recovery_dialog as dialogs
    from PySide6.QtWidgets import QMessageBox

    targets, directory = _interrupt(tmp_path)
    seen = []

    def inspect(dialog):
        seen.append(dialog.text())
        assert str(directory) in dialog.detailedText()
        if len(seen) == 1:
            assert str(targets[0]) in dialog.detailedText()
            assert dialog.defaultButton().text() == "Later"
            choice = "Restore originals" if restore else "Later"
            next(button for button in dialog.buttons() if button.text() == choice).click()
        return QMessageBox.Ok

    monkeypatch.setattr(QMessageBox, "exec", inspect)
    dialogs.show_batch_recovery_dialogs(None)
    assert len(seen) == (2 if restore else 1)
    assert recovery.find_pending_file_batches() == ([] if restore else [str(directory)])
    assert targets[0].read_bytes() == (b"original 0" if restore else b"replacement")


def test_default_recovery_uses_persistent_state_without_system_temp(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.delenv("APS_MIDI_BATCH_RECOVERY_DIR")
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("LOCALAPPDATA", str(state))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: state))
    def no_temp():
        raise OSError("system temp unavailable")
    monkeypatch.setattr(file_batch.tempfile, "gettempdir", no_temp)
    prepared = tmp_path / "prepared"
    target = tmp_path / "target"
    prepared.write_bytes(b"new")
    target.write_bytes(b"old")

    def inspect(*_args):
        root = recovery.recovery_root()
        assert root.is_relative_to(state)
        directory, = root.glob("aps_file_batch_*")
        assert (directory / "original-0000.bin").read_bytes() == b"old"
        assert (directory / "prepared-0000.bin").read_bytes() == b"new"

    file_batch.publish_file_batch([(prepared, target)], progress_callback=inspect)
    assert target.read_bytes() == b"new"
    assert not list(recovery.recovery_root().iterdir())


def test_replaced_destination_folder_is_never_adopted(tmp_path):
    targets, directory = _interrupt(tmp_path)
    songs = targets[0].parent
    moved = songs.with_name("disconnected")
    songs.rename(moved)
    songs.mkdir()
    for target in targets:
        target.write_bytes(b"unrelated")
    with pytest.raises(OSError, match="folder"):
        recovery.recover_file_batch(directory)
    assert _contents(targets) == [b"unrelated"] * 5
    assert recovery.find_pending_file_batches() == [str(directory)]
