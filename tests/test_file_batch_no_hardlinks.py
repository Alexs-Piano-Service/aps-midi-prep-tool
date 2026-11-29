"""Catalog rollback restores originals on Linux volumes without hard links."""

import builtins
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest

from aps_midi_prep_tool_app.helpers import atomic_file, file_batch


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux renameat2 fallback")


def _failed_catalog_batch(directory, monkeypatch, *, competitor=False):
    first, second = directory / "PDISK.MNG", directory / "PSONG.MNG"
    first.write_bytes(b"original disk catalog")
    second.write_bytes(b"original song catalog")
    prepared = directory / "prepared.mng"
    prepared.write_bytes(b"prepared catalog")
    original_atomic = file_batch.atomic_write_bytes
    original_rename = atomic_file._rename_noreplace
    renamed = []

    def fail_second(destination, data, **kwargs):
        if Path(destination) == second:
            assert first.read_bytes() == b"prepared catalog"
            raise OSError("Second catalog write failed")
        return original_atomic(destination, data, **kwargs)

    def observe_rename(source, destination):
        # The original must become visible in a single no-replace operation,
        # after the replacement has moved into recoverable quarantine.
        assert Path(destination) == first
        assert not first.exists()
        assert Path(source).read_bytes() == b"original disk catalog"
        if competitor:
            first.write_bytes(b"another application's catalog")
        renamed.append((source, destination))
        return original_rename(source, destination)

    def no_streaming_restore(path, mode="r", *args, **kwargs):
        assert not (Path(path) == first and mode == "xb")
        return builtins.open(path, mode, *args, **kwargs)

    monkeypatch.setattr(file_batch, "atomic_write_bytes", fail_second)
    monkeypatch.setattr(atomic_file, "_rename_noreplace", observe_rename)
    monkeypatch.setattr(atomic_file, "open", no_streaming_restore, raising=False)
    with pytest.raises(file_batch.FileBatchWriteError, match="Second catalog write failed") as caught:
        file_batch.publish_file_batch(
            [(prepared, first), (prepared, second)], recovery_parent=directory,
        )

    error = caught.value
    assert len(renamed) == 1
    assert first.read_bytes() == (b"another application's catalog" if competitor
                                  else b"original disk catalog")
    assert second.read_bytes() == b"original song catalog"
    assert prepared.read_bytes() == b"prepared catalog"
    assert bool(error.rollback_errors) == competitor
    recovery = Path(error.recovery_directory)
    manifest = json.loads((recovery / "manifest.json").read_text())
    record = next(item for item in manifest["files"] if item["destination"] == str(first))
    assert record["restored"] != competitor
    assert (recovery / record["original_file"]).read_bytes() == b"original disk catalog"
    assert (recovery / record["prepared_file"]).read_bytes() == b"prepared catalog"
    assert any(Path(path).is_file() and Path(path).read_bytes() == b"prepared catalog"
               for path in error.retained_paths)
    assert not list(directory.glob(".aps_write_*.tmp"))


@pytest.mark.parametrize("competitor", [False, True])
def test_failed_second_catalog_write_restores_first_without_hardlinks(
    tmp_path, monkeypatch, competitor,
):
    def no_hardlinks(*_args, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links are unavailable")

    monkeypatch.setattr(atomic_file.os, "link", no_hardlinks)
    _failed_catalog_batch(tmp_path, monkeypatch, competitor=competitor)


def test_failed_catalog_batch_on_mounted_fat_or_exfat(monkeypatch):
    """Opt in with APS_TEST_FAT_EXFAT_DIR pointing to a writable test mount."""
    mount = os.environ.get("APS_TEST_FAT_EXFAT_DIR")
    if not mount:
        pytest.skip("Set APS_TEST_FAT_EXFAT_DIR to a mounted FAT/exFAT test directory")
    findmnt = shutil.which("findmnt")
    if not findmnt:
        pytest.skip("findmnt is required to verify the FAT/exFAT test mount")
    filesystem = subprocess.check_output(
        [findmnt, "--noheadings", "--output", "FSTYPE", "--target", mount], text=True,
    ).strip()
    assert filesystem in {"vfat", "exfat", "fuse.exfat", "fuseblk"}, filesystem
    # All fixture data and rollback captures stay inside our own temporary
    # directory; the supplied mount's existing files are never touched.
    with tempfile.TemporaryDirectory(prefix="aps-rollback-test-", dir=mount) as temporary:
        directory = Path(temporary)
        probe = directory / "hardlink-probe"
        probe.write_bytes(b"probe")
        with pytest.raises(OSError) as caught:
            os.link(probe, directory / "hardlink-target")
        assert caught.value.errno in {errno.EPERM, errno.EOPNOTSUPP}
        _failed_catalog_batch(directory, monkeypatch)
