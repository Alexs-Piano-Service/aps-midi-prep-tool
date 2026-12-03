"""Exclusive publication also works on filesystems without hard links."""

import builtins
import errno
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aps_midi_prep_tool_app.helpers import atomic_file


@pytest.fixture
def unsupported_links(monkeypatch):
    def no_links(*_args, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links are unavailable")
    monkeypatch.setattr(atomic_file.os, "link", no_links)


def test_unsupported_links_copy_and_verify_without_consuming_stage(tmp_path, unsupported_links):
    staged, destination = tmp_path / "staged.wav", tmp_path / "output.wav"
    content = bytes(range(256)) * 10000
    staged.write_bytes(content)
    atomic_file.publish_new_file(staged, destination)
    assert staged.read_bytes() == content
    assert destination.read_bytes() == content


def test_fallback_preserves_requested_stage_timestamp_and_returns_valid_receipt(tmp_path, unsupported_links):
    staged, destination = tmp_path / 'staged.mid', tmp_path / 'output.mid'
    staged.write_bytes(b'prepared output')
    os.utime(staged, ns=(1600000000123456700, 1600000000123456700))
    receipts = []

    atomic_file.publish_new_file(staged, destination, preserve_timestamps=True,
                                 published_callback=receipts.append)

    assert destination.read_bytes() == staged.read_bytes()
    assert destination.stat().st_mtime_ns == staged.stat().st_mtime_ns
    assert len(receipts) == 1
    assert receipts[0].check_unchanged()


def test_destination_created_at_fallback_boundary_is_not_overwritten(tmp_path, monkeypatch):
    staged, destination = tmp_path / "staged.wav", tmp_path / "output.wav"
    staged.write_bytes(b"prepared")

    def competing_create(*_args, **_kwargs):
        destination.write_bytes(b"another operation")
        raise OSError(errno.EPERM, "No hard links")

    monkeypatch.setattr(atomic_file.os, "link", competing_create)
    with pytest.raises(FileExistsError):
        atomic_file.publish_new_file(staged, destination)
    assert destination.read_bytes() == b"another operation"
    assert staged.read_bytes() == b"prepared"


def test_cancel_during_fallback_quarantines_partial_and_reports_recovery(tmp_path, unsupported_links):
    staged, destination = tmp_path / "staged.wav", tmp_path / "output.wav"
    staged.write_bytes(b"x" * (2 * 1024 * 1024))

    def cancel():
        if destination.exists() and destination.stat().st_size:
            raise InterruptedError("Cancelled")

    with pytest.raises(atomic_file.FilePublicationCleanupError) as caught:
        atomic_file.publish_new_file(staged, destination, check_cancel=cancel)
    assert not destination.exists()
    assert staged.stat().st_size == 2 * 1024 * 1024
    assert isinstance(caught.value.original_exception, InterruptedError)
    retained, = caught.value.retained_paths
    assert Path(retained).read_bytes() == b"x" * (1024 * 1024)
    assert retained in str(caught.value)


def test_copy_error_quarantines_partial_and_preserves_stage(tmp_path, unsupported_links, monkeypatch):
    staged, destination = tmp_path / "staged.wav", tmp_path / "output.wav"
    staged.write_bytes(b"prepared output")

    class FailingWriter:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def write(self, data):
            self.handle.write(data[:3])
            self.handle.flush()
            raise OSError(errno.ENOSPC, "No space left")

    def open_file(path, mode, **kwargs):
        handle = builtins.open(path, mode, **kwargs)
        return FailingWriter(handle) if mode == "xb" else handle

    monkeypatch.setattr(atomic_file, "open", open_file, raising=False)
    with pytest.raises(atomic_file.FilePublicationCleanupError, match="No space") as caught:
        atomic_file.publish_new_file(staged, destination)
    assert not destination.exists()
    assert staged.read_bytes() == b"prepared output"
    retained, = caught.value.retained_paths
    assert Path(retained).read_bytes() == b"pre"
    assert retained in str(caught.value)
    assert caught.value.original_exception.errno == errno.ENOSPC


@pytest.mark.skipif(os.name == "nt", reason="Windows does not allow replacing the open output")
def test_cancel_does_not_remove_a_replacement_owned_by_someone_else(tmp_path, unsupported_links):
    staged, destination = tmp_path / "staged.wav", tmp_path / "output.wav"
    staged.write_bytes(b"x" * (2 * 1024 * 1024))

    def replace_then_cancel():
        if destination.exists() and destination.stat().st_size:
            destination.unlink()
            destination.write_bytes(b"concurrent replacement")
            raise InterruptedError("Cancelled")

    with pytest.raises(atomic_file.FilePublicationCleanupError) as caught:
        atomic_file.publish_new_file(staged, destination, check_cancel=replace_then_cancel)
    assert destination.read_bytes() == b"concurrent replacement"
    assert isinstance(caught.value.original_exception, InterruptedError)
    assert caught.value.retained_paths == (str(destination),)
    assert str(destination) in str(caught.value)


@pytest.mark.parametrize("with_receipt", [False, True])
@pytest.mark.parametrize("method", ["in_place", "replace"])
def test_copy_verification_failure_keeps_competing_output_before_receipt(
    tmp_path, unsupported_links, monkeypatch, with_receipt, method,
):
    staged, destination = tmp_path / "staged.img", tmp_path / "output.img"
    prepared = bytes(range(256)) * 4096
    competing = bytes(reversed(range(256))) * 4096
    staged.write_bytes(prepared)
    revised = []
    publications = []

    def open_file(path, mode="r", *args, **kwargs):
        if Path(path) == destination and mode == "rb" and not revised:
            before = destination.stat()
            if method == "replace":
                replacement = tmp_path / "competing.img"
                replacement.write_bytes(competing)
                replacement.replace(destination)
            else:
                destination.write_bytes(competing)
                # An unchanged inode, size, and restored timestamp must not
                # substitute for comparing the prepared and actual bytes.
                os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
                assert destination.stat().st_ino == before.st_ino
            revised.append(True)
        return builtins.open(path, mode, *args, **kwargs)

    monkeypatch.setattr(atomic_file, "open", open_file, raising=False)
    with pytest.raises(atomic_file.FilePublicationCleanupError) as caught:
        atomic_file.publish_new_file(
            staged, destination, published_callback=publications.append if with_receipt else None,
        )

    assert revised and not publications
    assert staged.read_bytes() == prepared
    assert destination.read_bytes() == competing
    assert caught.value.retained_paths == (str(destination),)
    assert str(destination) in str(caught.value)
    assert not list(tmp_path.glob(".aps_rollback_*"))


def test_partial_copy_revised_at_quarantine_boundary_is_retained_and_reported(
    tmp_path, unsupported_links, monkeypatch,
):
    staged, destination = tmp_path / "staged.img", tmp_path / "output.img"
    staged.write_bytes(b"x" * (2 * 1024 * 1024))
    competing = b"concurrent recording"
    rename = os.rename

    def revise_then_rename(source, target):
        if Path(source) == destination:
            destination.write_bytes(competing)
        return rename(source, target)

    def cancel():
        if destination.exists() and destination.stat().st_size:
            raise InterruptedError("Cancelled")

    monkeypatch.setattr(atomic_file.os, "rename", revise_then_rename)
    with pytest.raises(atomic_file.FilePublicationCleanupError) as caught:
        atomic_file.publish_new_file(staged, destination, check_cancel=cancel)

    assert not destination.exists()
    retained, = caught.value.retained_paths
    assert Path(retained).read_bytes() == competing
    assert retained in str(caught.value)
    assert isinstance(caught.value.original_exception, InterruptedError)


def test_non_filesystem_errors_do_not_create_destination(tmp_path, monkeypatch):
    staged, destination = tmp_path / "staged.wav", tmp_path / "output.wav"
    staged.write_bytes(b"prepared")

    def denied(*_args, **_kwargs):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(atomic_file.os, "link", denied)
    with pytest.raises(OSError, match="Permission denied"):
        atomic_file.publish_new_file(staged, destination)
    assert not destination.exists()


def test_copy_rollback_uses_timestamp_finalized_when_writer_closes(
    tmp_path, unsupported_links, monkeypatch,
):
    staged, destination = tmp_path / "staged.img", tmp_path / "output.img"
    staged.write_bytes(b"prepared output")
    finalized = []

    class DelayedTimestampWriter:
        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            before_close = os.fstat(self.handle.fileno())
            result = self.handle.__exit__(*args)
            # Windows filesystems need not finalize last-write time until
            # the last writing handle closes. Simulate that on every OS.
            final_mtime = before_close.st_mtime_ns + 4_000_000_000
            os.utime(destination, ns=(before_close.st_atime_ns, final_mtime))
            finalized.append(destination.stat().st_mtime_ns)
            return result

    def open_file(path, mode="r", *args, **kwargs):
        handle = builtins.open(path, mode, *args, **kwargs)
        return DelayedTimestampWriter(handle) if mode == "xb" else handle

    monkeypatch.setattr(atomic_file, "open", open_file, raising=False)
    publications = []

    atomic_file.publish_new_file(staged, destination, published_callback=publications.append)

    assert len(finalized) == len(publications) == 1
    assert destination.read_bytes() == b"prepared output"
    publications[0].remove_if_unchanged()
    assert not destination.exists()
    assert staged.read_bytes() == b"prepared output"


@pytest.mark.parametrize("recreate_parent", [False, True], ids=["missing-parent", "replaced-parent"])
def test_rollback_does_not_claim_missing_output_cleaned_when_parent_disappears(
    tmp_path, unsupported_links, recreate_parent,
):
    staged = tmp_path / "staged.img"
    staged.write_bytes(b"prepared output")
    parent, disconnected = tmp_path / "removable", tmp_path / "disconnected"
    parent.mkdir()
    destination = parent / "output.img"
    publications = []
    atomic_file.publish_new_file(staged, destination, published_callback=publications.append)

    # Model the original volume becoming inaccessible through its old path.
    parent.rename(disconnected)
    if recreate_parent:
        parent.mkdir()
        (parent / "unrelated.txt").write_bytes(b"another directory")

    with pytest.raises(OSError):
        publications[0].remove_if_unchanged()

    assert (disconnected / destination.name).read_bytes() == b"prepared output"
    assert staged.read_bytes() == b"prepared output"
    if recreate_parent:
        assert (parent / "unrelated.txt").read_bytes() == b"another directory"


@pytest.mark.parametrize("recreate_parent", [False, True], ids=["missing-parent", "replaced-parent"])
def test_partial_copy_reports_retained_output_when_parent_disappears(
    tmp_path, unsupported_links, monkeypatch, recreate_parent,
):
    staged = tmp_path / "staged.img"
    staged.write_bytes(b"prepared output")
    parent, disconnected = tmp_path / "removable", tmp_path / "disconnected"
    parent.mkdir()
    destination = parent / "output.img"

    class DisconnectingWriter:
        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def write(self, data):
            self.handle.write(data[:3])
            self.handle.flush()
            raise OSError(errno.ENOSPC, "No space left")

        def __exit__(self, *args):
            result = self.handle.__exit__(*args)
            # Closing first also permits this simulation on Windows.
            parent.rename(disconnected)
            if recreate_parent:
                parent.mkdir()
                (parent / "unrelated.txt").write_bytes(b"another directory")
            return result

    def open_file(path, mode="r", *args, **kwargs):
        handle = builtins.open(path, mode, *args, **kwargs)
        return DisconnectingWriter(handle) if mode == "xb" else handle

    monkeypatch.setattr(atomic_file, "open", open_file, raising=False)

    with pytest.raises(atomic_file.FilePublicationCleanupError) as caught:
        atomic_file.publish_new_file(staged, destination)

    assert caught.value.retained_paths == (str(destination),)
    assert caught.value.original_exception.errno == errno.ENOSPC
    assert caught.value.__cause__ is caught.value.original_exception
    assert (disconnected / destination.name).read_bytes() == b"pre"
    assert staged.read_bytes() == b"prepared output"
    if recreate_parent:
        assert (parent / "unrelated.txt").read_bytes() == b"another directory"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux renameat2 fallback")
def test_atomic_exclusive_rename_publishes_without_hardlinks(tmp_path, unsupported_links):
    staged, destination = tmp_path / "staged.MNG", tmp_path / "PDISK.MNG"
    staged.write_bytes(b"original catalog")
    publications = []

    atomic_file.publish_new_file(
        staged, destination, allow_copy=False, consume_staged=True,
        published_callback=publications.append,
    )

    assert not staged.exists()
    assert destination.read_bytes() == b"original catalog"
    assert len(publications) == 1
    assert publications[0].check_unchanged()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux renameat2 fallback")
@pytest.mark.parametrize("occupant", ["file", "directory", "symlink"])
def test_exclusive_rename_never_replaces_a_competing_entry(
    tmp_path, unsupported_links, occupant,
):
    staged, destination = tmp_path / "staged.MNG", tmp_path / "PDISK.MNG"
    staged.write_bytes(b"original catalog")
    if occupant == "file":
        destination.write_bytes(b"another application's catalog")
    elif occupant == "directory":
        destination.mkdir()
    else:
        destination.symlink_to(tmp_path / "missing-target")
    original = destination.lstat()
    publications = []

    with pytest.raises(FileExistsError):
        atomic_file.publish_new_file(
            staged, destination, allow_copy=False, consume_staged=True,
            published_callback=publications.append,
        )

    assert destination.lstat().st_ino == original.st_ino
    assert staged.read_bytes() == b"original catalog"
    assert publications == []
    if occupant == "file":
        assert destination.read_bytes() == b"another application's catalog"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux renameat2 fallback")
def test_exclusive_rename_reports_publication_before_final_cancellation(
    tmp_path, unsupported_links,
):
    staged, destination = tmp_path / "staged.MNG", tmp_path / "PDISK.MNG"
    staged.write_bytes(b"original catalog")
    publications = []

    def cancel_when_published():
        if destination.exists():
            raise InterruptedError("cancel after publication")

    with pytest.raises(InterruptedError):
        atomic_file.publish_new_file(
            staged, destination, allow_copy=False, consume_staged=True,
            published_callback=publications.append, check_cancel=cancel_when_published,
        )

    assert len(publications) == 1
    assert publications[0].check_unchanged()
    assert destination.read_bytes() == b"original catalog"


def test_atomic_publication_without_consuming_stage_does_not_rename(
    tmp_path, unsupported_links, monkeypatch,
):
    staged, destination = tmp_path / "staged.MNG", tmp_path / "PDISK.MNG"
    staged.write_bytes(b"original catalog")

    def unexpected_rename(*_args):
        pytest.fail("The caller did not permit moving its stage")

    monkeypatch.setattr(atomic_file, "_rename_noreplace", unexpected_rename)
    with pytest.raises(OSError, match="Atomic exclusive publication is unavailable"):
        atomic_file.publish_new_file(staged, destination, allow_copy=False)
    assert staged.read_bytes() == b"original catalog"
    assert not destination.exists()


@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP,
                                  errno.EXDEV, errno.EACCES, errno.EIO, errno.ENOSPC])
def test_failed_rename_never_uses_ordinary_rename_or_streaming_copy(
    tmp_path, unsupported_links, monkeypatch, code,
):
    staged, destination = tmp_path / "staged.MNG", tmp_path / "PDISK.MNG"
    staged.write_bytes(b"original catalog")

    class UnavailableRename:
        def __call__(self, olddirfd, source, newdirfd, target, flags):
            assert (olddirfd, newdirfd, flags) == (-100, -100, 1)
            assert (source, target) == (os.fsencode(staged), os.fsencode(destination))
            atomic_file.ctypes.set_errno(code)
            return -1

    monkeypatch.setattr(atomic_file.sys, "platform", "linux")
    monkeypatch.setattr(atomic_file.ctypes, "CDLL", lambda *args, **kwargs:
                        SimpleNamespace(renameat2=UnavailableRename()))

    def unsafe_fallback(*_args, **_kwargs):
        pytest.fail("A failed exclusive rename must not fall back to ordinary rename or copy")

    monkeypatch.setattr(atomic_file, "os", SimpleNamespace(**(vars(os) | {
        "rename": unsafe_fallback, "replace": unsafe_fallback,
    })))
    original_open = builtins.open

    def no_streaming_output(path, mode="r", *args, **kwargs):
        if mode == "xb":
            unsafe_fallback()
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(atomic_file, "open", no_streaming_output, raising=False)
    with pytest.raises(OSError) as caught:
        atomic_file.publish_new_file(staged, destination, allow_copy=False, consume_staged=True)
    error = caught.value.__cause__ or caught.value
    assert error.errno == code
    assert staged.read_bytes() == b"original catalog"
    assert not destination.exists()


def test_missing_libc_renameat2_leaves_stage_available(tmp_path, unsupported_links, monkeypatch):
    staged, destination = tmp_path / "staged.MNG", tmp_path / "PDISK.MNG"
    staged.write_bytes(b"original catalog")
    monkeypatch.setattr(atomic_file.sys, "platform", "linux")
    monkeypatch.setattr(atomic_file.ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace())

    with pytest.raises(OSError, match="Atomic exclusive publication is unavailable") as caught:
        atomic_file.publish_new_file(staged, destination, allow_copy=False, consume_staged=True)
    assert caught.value.__cause__.errno == errno.ENOSYS
    assert staged.read_bytes() == b"original catalog"
    assert not destination.exists()
