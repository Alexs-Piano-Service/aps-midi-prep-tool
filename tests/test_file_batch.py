"""Batch publication protects sources, existing outputs, and recovery data."""

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from aps_midi_prep_tool_app.helpers import file_batch


def _file(directory, name, contents):
    path = directory / name
    path.write_bytes(contents)
    return path


def _stat_with(info, **changes):
    values = {name: getattr(info, name) for name in (
        "st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
    )}
    return SimpleNamespace(**(values | changes))


def _mock_stat_queries(monkeypatch, **queries):
    # Keep the simulated Windows metadata local to this module; pytest and
    # temporary-directory cleanup must retain their real os functions.
    monkeypatch.setattr(file_batch, "os", SimpleNamespace(**(vars(os) | queries)))


def test_hash_accepts_stable_windows_path_and_handle_ctime_difference(tmp_path, monkeypatch):
    path = _file(tmp_path, "staged.img", b"unchanged image")
    before = path.stat()
    _mock_stat_queries(
        monkeypatch,
        fstat=lambda fd: _stat_with(os.fstat(fd), st_ctime_ns=before.st_ctime_ns - 1),
    )

    digest, identity = file_batch._checked_file_hash(path)

    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert identity == (before.st_dev, before.st_ino, before.st_size,
                        before.st_mtime_ns, before.st_ctime_ns)


@pytest.mark.parametrize("query", ["lstat", "fstat"])
def test_hash_rejects_ctime_changes_within_each_query_type(tmp_path, monkeypatch, query):
    path = _file(tmp_path, "staged.img", b"unchanged image")
    calls = 0

    def changing_stat(value):
        nonlocal calls
        calls += 1
        info = getattr(os, query)(value)
        return _stat_with(info, st_ctime_ns=info.st_ctime_ns + calls)

    _mock_stat_queries(monkeypatch, **{query: changing_stat})
    with pytest.raises(OSError, match="changed while being checked"):
        file_batch._checked_file_hash(path)
    assert calls == 2


@pytest.mark.parametrize("field", ["st_dev", "st_ino", "st_size", "st_mtime_ns"])
def test_hash_rejects_different_path_and_handle_identity(tmp_path, monkeypatch, field):
    path = _file(tmp_path, "staged.img", b"unchanged image")

    def different_file(fd):
        info = os.fstat(fd)
        return _stat_with(info, **{field: getattr(info, field) + 1})

    _mock_stat_queries(monkeypatch, fstat=different_file)
    with pytest.raises(OSError, match="changed while being checked"):
        file_batch._checked_file_hash(path)


def test_hash_rejects_same_size_edit_during_read(tmp_path, monkeypatch):
    path = _file(tmp_path, "staged.img", b"original")
    before = path.stat()
    calls = 0

    def edit_before_final_handle_check(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            path.write_bytes(b"modified")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        return os.fstat(fd)

    _mock_stat_queries(monkeypatch, fstat=edit_before_final_handle_check)
    with pytest.raises(OSError, match="changed while being checked"):
        file_batch._checked_file_hash(path)
    assert path.read_bytes() == b"modified"


@pytest.mark.parametrize("when", ["before_open", "after_read"])
def test_hash_rejects_replacement_with_same_bytes_and_mtime(tmp_path, monkeypatch, when):
    path = _file(tmp_path, "staged.img", b"same contents")
    replacement = _file(tmp_path, "replacement.img", path.read_bytes())
    before = path.stat()
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    calls = 0

    def replace_at_path_check(value):
        nonlocal calls
        calls += 1
        if when == "after_read" and calls == 2:
            os.replace(replacement, path)
        info = os.lstat(value)
        if when == "before_open" and calls == 1:
            os.replace(replacement, path)
        return info

    _mock_stat_queries(monkeypatch, lstat=replace_at_path_check)
    with pytest.raises(OSError, match="changed while being checked"):
        file_batch._checked_file_hash(path)
    assert path.read_bytes() == b"same contents"


@pytest.mark.parametrize("when", ["before_check", "after_read"])
def test_hash_rejects_symlinks(tmp_path, monkeypatch, when):
    target = _file(tmp_path, "actual.img", b"same contents")
    path = tmp_path / "staged.img"
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("Symbolic links are unavailable")
    if not path.is_symlink():
        pytest.skip("This environment did not create the requested symbolic link")
    if when == "after_read":
        path.unlink()
        path.write_bytes(target.read_bytes())
        calls = 0

        def replace_with_symlink(value):
            nonlocal calls
            calls += 1
            if calls == 2:
                path.unlink()
                path.symlink_to(target)
            return os.lstat(value)

        _mock_stat_queries(monkeypatch, lstat=replace_with_symlink)

    expected = "not a regular file" if when == "before_check" else "changed while being checked"
    with pytest.raises((ValueError, OSError), match=expected):
        file_batch._checked_file_hash(path)
    assert target.read_bytes() == b"same contents"


@pytest.fixture
def recovery_locations(monkeypatch):
    locations = []
    original = file_batch.tempfile.mkdtemp

    def create(*args, **kwargs):
        result = original(*args, **kwargs)
        locations.append(Path(result))
        return result

    monkeypatch.setattr(file_batch.tempfile, "mkdtemp", create)
    yield locations
    for path in locations:
        shutil.rmtree(path, ignore_errors=True)


def _assert_retained_publications(error, expected_contents):
    """Rollback retains moved inodes so already-open writers cannot lose data."""
    retained = [Path(path) for path in error.retained_paths]
    assert sorted(path.read_bytes() for path in retained) == sorted(expected_contents)
    recovery = Path(error.recovery_directory)
    assert recovery.is_dir()
    manifest = json.loads((recovery / "manifest.json").read_text())
    assert manifest["rollback_errors"] == error.rollback_errors
    recorded_paths = {
        path for record in manifest["files"] for path in record.get("retained_paths", [])
    }
    assert recorded_paths == set(error.retained_paths)


def test_swapped_prepared_inputs_are_frozen_before_any_destination_changes(tmp_path, recovery_locations):
    first = _file(tmp_path, "first.mid", b"original first")
    second = _file(tmp_path, "second.mid", b"original second")
    progress = []
    backups = []

    def backup(destination):
        path = Path(destination)
        backups.append((path.name, path.read_bytes()))

    file_batch.publish_file_batch(
        iter([(first, second), (second, first)]),
        backup_callback=backup,
        progress_callback=lambda index, total, destination: progress.append((index, total, Path(destination).name)),
    )

    assert first.read_bytes() == b"original second"
    assert second.read_bytes() == b"original first"
    assert backups == [("second.mid", b"original second"), ("first.mid", b"original first")]
    assert progress == [(1, 2, "second.mid"), (2, 2, "first.mid")]
    assert recovery_locations and not any(path.exists() for path in recovery_locations)


@pytest.mark.parametrize("destination_local", [False, True])
def test_later_failure_restores_replacements_removes_created_outputs_and_keeps_backups(
    tmp_path, monkeypatch, recovery_locations, destination_local,
):
    first = _file(tmp_path, "first.mid", b"original first")
    second = tmp_path / "new.mid"
    third = _file(tmp_path, "third.mid", b"original third")
    unrelated = _file(tmp_path, "unrelated.txt", b"untouched")
    inputs = [_file(tmp_path, f"prepared-{index}", f"new {index}".encode()) for index in range(3)]
    original_atomic = file_batch.atomic_write_bytes
    backup_paths = []

    def backup(destination):
        source = Path(destination)
        path = source.with_name(source.name + ".backup")
        shutil.copyfile(source, path)
        backup_paths.append(path)

    def fail_third(destination, payload, **kwargs):
        if Path(destination) == third and payload == b"new 2":
            raise OSError("Destination became unavailable")
        return original_atomic(destination, payload, **kwargs)

    monkeypatch.setattr(file_batch, "atomic_write_bytes", fail_third)
    with pytest.raises(file_batch.FileBatchWriteError, match="Destination became unavailable") as caught:
        file_batch.publish_file_batch(
            zip(inputs, [first, second, third]), backup_callback=backup,
            recovery_parent=tmp_path if destination_local else None,
        )

    assert first.read_bytes() == b"original first"
    assert not second.exists()
    assert third.read_bytes() == b"original third"
    assert unrelated.read_bytes() == b"untouched"
    assert [path.read_bytes() for path in backup_paths] == [b"original first", b"original third"]
    assert caught.value.rollback_errors == []
    assert isinstance(caught.value.original_exception, OSError)
    _assert_retained_publications(caught.value, [b"new 0", b"new 1"])
    if destination_local:
        assert Path(caught.value.recovery_directory).parent == tmp_path


def test_unavailable_recovery_parent_fails_before_destination_changes(tmp_path):
    original = _file(tmp_path, "song.mid", b"original")
    staged = _file(tmp_path, "prepared.mid", b"replacement")
    with pytest.raises(file_batch.FileBatchWriteError) as caught:
        file_batch.publish_file_batch(
            [(staged, original)], recovery_parent=tmp_path / "unavailable",
        )
    assert isinstance(caught.value.original_exception, FileNotFoundError)
    assert not caught.value.recovery_directory
    assert not caught.value.rollback_errors
    assert original.read_bytes() == b"original"
    assert staged.read_bytes() == b"replacement"


@pytest.mark.parametrize("raised", [False, True])
def test_backup_failure_prevents_all_publication(tmp_path, recovery_locations, raised):
    targets = [_file(tmp_path, f"song-{index}", f"old {index}".encode()) for index in range(2)]
    inputs = [_file(tmp_path, f"staged-{index}", f"new {index}".encode()) for index in range(2)]
    backup_calls = []
    progress = []

    def backup(destination):
        backup_calls.append(Path(destination))
        if len(backup_calls) == 2:
            if raised:
                raise PermissionError("Backup folder is unavailable")
            return "Backup folder is unavailable"

    with pytest.raises(file_batch.FileBatchWriteError, match="Backup folder is unavailable"):
        file_batch.publish_file_batch(
            zip(inputs, targets), backup_callback=backup,
            progress_callback=lambda *args: progress.append(args),
        )

    assert backup_calls == targets
    assert [path.read_bytes() for path in targets] == [b"old 0", b"old 1"]
    assert progress == []
    assert not any(path.exists() for path in recovery_locations)


@pytest.mark.parametrize("alias_kind", ["relative", "symlink"])
def test_duplicate_resolved_destinations_fail_before_backups_or_writes(tmp_path, monkeypatch, recovery_locations, alias_kind):
    destination = _file(tmp_path, "song.mid", b"original")
    staged = _file(tmp_path, "prepared", b"new")
    monkeypatch.chdir(tmp_path)
    alias = Path("song.mid")
    if alias_kind == "symlink":
        alias = tmp_path / "alias.mid"
        try:
            alias.symlink_to(destination)
        except OSError:
            pytest.skip("Symbolic links are unavailable")
        if not alias.is_symlink():
            pytest.skip("This environment did not create the requested symbolic link")
    backups = []

    with pytest.raises(file_batch.FileBatchWriteError, match="Duplicate output destination"):
        file_batch.publish_file_batch([(staged, destination), (staged, alias)], backup_callback=backups.append)

    assert destination.read_bytes() == b"original"
    assert backups == []
    assert recovery_locations == []


def test_new_destination_race_keeps_the_arriving_file_and_rolls_back_previous_output(tmp_path, monkeypatch, recovery_locations):
    first = _file(tmp_path, "existing.mid", b"original")
    late = tmp_path / "late.mid"
    staged = _file(tmp_path, "prepared", b"new")
    original_atomic = file_batch.atomic_write_bytes
    publish_flags = []

    def create_race(destination, payload, **kwargs):
        publish_flags.append((Path(destination).name, kwargs.get("replace_existing", True)))
        if Path(destination) == late:
            late.write_bytes(b"another program's file")
        return original_atomic(destination, payload, **kwargs)

    monkeypatch.setattr(file_batch, "atomic_write_bytes", create_race)
    with pytest.raises(file_batch.FileBatchWriteError) as caught:
        file_batch.publish_file_batch([(staged, first), (staged, late)])

    assert isinstance(caught.value.original_exception, FileExistsError)
    assert first.read_bytes() == b"original"
    assert late.read_bytes() == b"another program's file"
    assert ("late.mid", False) in publish_flags
    assert caught.value.rollback_errors == []
    _assert_retained_publications(caught.value, [b"new"])


def test_publication_preserves_destination_symlink_and_existing_permissions(tmp_path, recovery_locations):
    target = _file(tmp_path, "actual.mid", b"original")
    alias = tmp_path / "song.mid"
    try:
        alias.symlink_to(target)
    except OSError:
        pytest.skip("Symbolic links are unavailable")
    if not alias.is_symlink():
        pytest.skip("This environment did not create the requested symbolic link")
    target.chmod(stat.S_IREAD | stat.S_IWRITE)
    original_mode = stat.S_IMODE(target.stat().st_mode)
    staged = _file(tmp_path, "prepared", b"new")
    backups = []
    progress = []

    file_batch.publish_file_batch(
        [(staged, alias)],
        backup_callback=lambda path: backups.append((path, Path(path).read_bytes())),
        progress_callback=lambda index, total, path: progress.append((index, total, path)),
    )

    assert alias.is_symlink()
    assert alias.read_bytes() == target.read_bytes() == b"new"
    assert stat.S_IMODE(target.stat().st_mode) == original_mode
    assert backups == [(str(alias), b"original")]
    assert progress == [(1, 1, str(alias))]
    assert not any(path.exists() for path in recovery_locations)


def test_read_only_later_destination_restores_earlier_write(tmp_path, recovery_locations):
    first = _file(tmp_path, "first.mid", b"original first")
    protected = _file(tmp_path, "protected.mid", b"original protected")
    staged = _file(tmp_path, "prepared", b"new")
    protected.chmod(stat.S_IREAD)
    try:
        if os.access(protected, os.W_OK):
            pytest.skip("Current privileges can write read-only files")
        with pytest.raises(file_batch.FileBatchWriteError) as caught:
            file_batch.publish_file_batch([(staged, first), (staged, protected)])
        assert first.read_bytes() == b"original first"
        assert protected.read_bytes() == b"original protected"
        _assert_retained_publications(caught.value, [b"new"])
    finally:
        protected.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_rollback_failure_keeps_manifest_and_original_bytes_for_recovery(tmp_path, monkeypatch, recovery_locations):
    first = _file(tmp_path, "first.mid", b"original first")
    second = _file(tmp_path, "second.mid", b"original second")
    staged = _file(tmp_path, "prepared", b"new")
    original_atomic = file_batch.atomic_write_bytes

    def fail_commit_and_restore(destination, payload, **kwargs):
        if Path(destination) == second:
            raise OSError("Storage disconnected")
        if Path(destination) == first and payload == b"original first":
            raise PermissionError("Original destination cannot be restored")
        return original_atomic(destination, payload, **kwargs)

    monkeypatch.setattr(file_batch, "atomic_write_bytes", fail_commit_and_restore)
    with pytest.raises(file_batch.FileBatchWriteError, match="Storage disconnected") as caught:
        file_batch.publish_file_batch([(staged, first), (staged, second)])

    error = caught.value
    assert len(error.rollback_errors) == 1
    assert str(first) in error.rollback_errors[0]
    recovery = Path(error.recovery_directory)
    assert recovery.is_dir()
    manifest = json.loads((recovery / "manifest.json").read_text())
    assert manifest["rollback_errors"] == error.rollback_errors
    first_record = next(record for record in manifest["files"] if record["destination"] == str(first))
    assert first_record["published"] and not first_record["restored"]
    assert (recovery / first_record["original_file"]).read_bytes() == b"original first"
    assert (recovery / first_record["prepared_file"]).read_bytes() == b"new"
    assert first.read_bytes() == b"new"
    assert second.read_bytes() == b"original second"


def test_progress_failure_also_rolls_back_the_completed_write(tmp_path, recovery_locations):
    destination = _file(tmp_path, "song.mid", b"original")
    staged = _file(tmp_path, "prepared", b"new")

    def progress(_index, _total, _destination):
        assert destination.read_bytes() == b"new"
        raise RuntimeError("Progress callback failed")

    with pytest.raises(file_batch.FileBatchWriteError, match="Progress callback failed") as caught:
        file_batch.publish_file_batch([(staged, destination)], progress_callback=progress)

    assert destination.read_bytes() == b"original"
    _assert_retained_publications(caught.value, [b"new"])


def test_unreadable_prepared_file_or_directory_target_cannot_publish_anything(tmp_path, recovery_locations):
    destination = _file(tmp_path, "song.mid", b"original")
    staged = _file(tmp_path, "prepared", b"new")
    missing = tmp_path / "missing"

    with pytest.raises(file_batch.FileBatchWriteError):
        file_batch.publish_file_batch([(staged, destination), (missing, tmp_path / "next.mid")])
    assert destination.read_bytes() == b"original"

    directory = tmp_path / "folder"
    directory.mkdir()
    with pytest.raises(file_batch.FileBatchWriteError, match="not a regular file"):
        file_batch.publish_file_batch([(staged, destination), (staged, directory)])
    assert destination.read_bytes() == b"original"
    assert not any(path.exists() for path in recovery_locations)


def test_empty_batch_does_not_create_recovery_storage_or_call_callbacks(recovery_locations):
    calls = []
    file_batch.publish_file_batch([], backup_callback=calls.append, progress_callback=lambda *args: calls.append(args))
    assert calls == []
    assert recovery_locations == []


def test_batch_retirement_is_restored_after_later_progress_failure(tmp_path, recovery_locations):
    import hashlib
    old = _file(tmp_path, "retired.img", b"original disk")
    current = _file(tmp_path, "current.img", b"previous disk")
    staged = _file(tmp_path, "new.img", b"new disk")
    original_mode = stat.S_IMODE(old.stat().st_mode)

    def fail_after_removal(_index, _total, destination):
        if Path(destination) == old:
            assert not old.exists()
            raise RuntimeError("cancel after retirement")

    with pytest.raises(file_batch.FileBatchWriteError, match="cancel after retirement") as caught:
        file_batch.publish_file_batch(
            [(staged, current)], delete_files=[old],
            expected_hashes={old: hashlib.sha256(old.read_bytes()).hexdigest()},
            progress_callback=fail_after_removal,
        )
    assert old.read_bytes() == b"original disk"
    assert stat.S_IMODE(old.stat().st_mode) == original_mode
    assert current.read_bytes() == b"previous disk"
    assert not caught.value.rollback_errors
    _assert_retained_publications(caught.value, [b"new disk", b"original disk"])


def test_retirement_rollback_never_overwrites_new_file_at_retired_name(tmp_path, recovery_locations):
    import hashlib
    old = _file(tmp_path, "retired.img", b"original disk")

    def competing_file(_index, _total, _destination):
        old.write_bytes(b"new unrelated file")
        raise RuntimeError("cancel after retirement")

    with pytest.raises(file_batch.FileBatchWriteError) as caught:
        file_batch.publish_file_batch(
            [], delete_files=[old],
            expected_hashes={old: hashlib.sha256(old.read_bytes()).hexdigest()},
            progress_callback=competing_file,
        )
    assert old.read_bytes() == b"new unrelated file"
    assert caught.value.rollback_errors
    recovery = Path(caught.value.recovery_directory)
    manifest = json.loads((recovery / "manifest.json").read_text())
    record = manifest["files"][0]
    assert record["operation"] == "delete"
    assert record["prepared_file"] is None
    assert (recovery / record["original_file"]).read_bytes() == b"original disk"


def test_retirement_rejects_changes_after_snapshot_before_removal(tmp_path, recovery_locations):
    import hashlib
    old = _file(tmp_path, "retired.img", b"original disk")
    staged = _file(tmp_path, "new.img", b"new disk")
    current = tmp_path / "current.img"

    def change_retired_after_first_write(_index, _total, destination):
        if Path(destination) == current:
            old.write_bytes(b"user edit")

    with pytest.raises(file_batch.FileBatchWriteError, match="changed after approval"):
        file_batch.publish_file_batch(
            [(staged, current)], delete_files=[old],
            expected_hashes={old: hashlib.sha256(old.read_bytes()).hexdigest()},
            progress_callback=change_retired_after_first_write,
        )
    assert old.read_bytes() == b"user edit"
    assert not current.exists()


def test_retirement_requires_expected_ownership_hash(tmp_path, recovery_locations):
    old = _file(tmp_path, "retired.img", b"original disk")
    with pytest.raises(file_batch.FileBatchWriteError, match="requires an expected file hash"):
        file_batch.publish_file_batch([], delete_files=[old])
    assert old.read_bytes() == b"original disk"
    assert not recovery_locations
