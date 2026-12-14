"""Private file versions shared by undo snapshots and preparation layers."""

import hashlib
import os
import shutil
import tempfile
import uuid
import weakref


class StagingStorageError(OSError):
    """An undo capture or restore failed before its new state was installed."""


def _digest(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").digest()


def _copy(source, destination, digest):
    try:
        shutil.copy2(source, destination)
        if _digest(destination) != digest:
            raise OSError(f"Staged file changed while copying: {source}")
    except BaseException:
        try:
            os.unlink(destination)
        except FileNotFoundError:
            pass
        raise


class _Directory:
    """Allocate a private directory only when a snapshot needs new bytes."""

    def __init__(self):
        self.name = os.path.join(tempfile.gettempdir(), "aps_undo_" + uuid.uuid4().hex)
        self.cleanup = None

    def allocate(self):
        if self.cleanup is None:
            os.mkdir(self.name, mode=0o700)
            self.cleanup = weakref.finalize(self, shutil.rmtree, self.name, ignore_errors=True)


class _Version:
    def __init__(self, directory, source, digest):
        # Keep the owning directory alive even if its first snapshot goes away.
        self.directory = directory
        self.digest = digest
        self.suffix = os.path.splitext(source)[1]
        directory.allocate()
        self.path = self._new_path()
        self.working = None
        _copy(source, self.path, digest)

    def _new_path(self):
        return os.path.join(self.directory.name, uuid.uuid4().hex + self.suffix)

    def working_copy(self):
        # Image editing can remove or overwrite a restored path. Never hand
        # a live editor the immutable file, or a hard link to its inode.
        if self.working and os.path.isfile(self.working) and _digest(self.working) == self.digest:
            return self.working
        path = self._new_path()
        _copy(self.path, path, self.digest)
        self.working = path
        return path


class StagedFileStore:
    """Indexes don't extend the lifetime of snapshots or their files."""

    def __init__(self):
        self.versions = weakref.WeakValueDictionary()
        self.frozen = weakref.WeakValueDictionary()

    def working_path(self, path, *, original=None):
        version = self.frozen.get(path)
        if version is None:
            return path
        try:
            # An operation that ran out of space may have only dropped its
            # references. Reattach intact staged files without allocating.
            if original and original != path and os.path.isfile(original) and _digest(original) == version.digest:
                return original
            working = version.working_copy()
        except OSError as exc:
            raise StagingStorageError(str(exc)) from exc
        self.versions[working, version.digest] = version
        return working


class SnapshotAssets:
    def __init__(self, store, paths):
        directory = _Directory()
        self.name = directory.name
        self._versions = {}
        self.copies = {}
        try:
            for source in dict.fromkeys(paths):
                if not source or not os.path.isfile(source):
                    continue
                # Paths can be reused, even with the same size and timestamp.
                # Keep independent sources distinct when restoring editable files.
                key = source, _digest(source)
                version = store.versions.get(key)
                if version is None:
                    version = _Version(directory, *key)
                self._versions[source] = version
                self.copies[source] = version.path
        except BaseException:
            if directory.cleanup is not None:
                directory.cleanup()
            self.cleanup()
            raise
        # A failed capture must never register a partial or deleted file.
        for source, version in self._versions.items():
            if version.directory is directory:
                store.versions[source, version.digest] = version
                store.frozen[version.path] = version

    def changed(self):
        try:
            return any(_digest(path) != version.digest for path, version in self._versions.items())
        except OSError:
            return True

    def cleanup(self):
        self._versions.clear()
