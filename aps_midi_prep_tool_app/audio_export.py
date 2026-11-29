"""Publish complete audio files with destination-bound replacement approval."""

import os
import shutil

from .helpers.atomic_file import PublishedFile, publish_new_file
from .helpers.file_batch import _checked_file_hash


def capture_audio_output(path):
    """Snapshot the exact regular file shown in the replacement prompt."""
    path = os.path.abspath(os.fsdecode(path))
    parent = os.stat(os.path.dirname(path))
    digest, identity = _checked_file_hash(path)
    approval = PublishedFile(
        path, identity[:4], bytes.fromhex(digest),
        (parent.st_dev, parent.st_ino), ctime_ns=identity[4],
    )
    approval.check_unchanged(path)
    return approval


def publish_audio_output(staged_path, destination, *, expected_output=None, cancel_callback=None):
    """Publish on the destination filesystem, without exposing a partial copy."""
    destination = os.path.abspath(os.fsdecode(destination))

    def check_cancel():
        if cancel_callback is not None and cancel_callback():
            raise RuntimeError("Audio rendering cancelled.")

    check_cancel()
    if expected_output is None:
        if os.name == "nt":
            # Windows rename is atomic and refuses existing destinations,
            # including on FAT/exFAT where hard links are unavailable.
            os.rename(staged_path, destination)
        else:
            publish_new_file(staged_path, destination, check_cancel=check_cancel,
                             allow_copy=False, consume_staged=True)
        return

    expected_output.check_unchanged(destination)
    # Honor read-only flags and permissions before an approved replacement.
    descriptor = os.open(destination, os.O_WRONLY)
    os.close(descriptor)
    shutil.copymode(destination, staged_path)
    check_cancel()
    expected_output.check_unchanged(destination)
    os.replace(staged_path, destination)
