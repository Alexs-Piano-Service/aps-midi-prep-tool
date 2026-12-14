"""Publish prepared files together, restoring earlier writes after a failure."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

from ..rename_recovery import ensure_recovery_root, sync_directory, sync_file
from .atomic_file import FilePublicationCleanupError, _parent_identity, atomic_write_bytes
from .batch_recovery import BatchJournal, batch_lock, recovery_root, restore_record


class FileBatchWriteError(OSError):
    """A batch failed, with locations of any preserved rollback files."""

    def __init__(
        self, message, *, rollback_errors=None, recovery_directory="",
        original_exception=None, retained_paths=(),
    ):
        super().__init__(message)
        self.rollback_errors = list(rollback_errors or ())
        self.recovery_directory = str(recovery_directory or "")
        self.original_exception = original_exception
        self.retained_paths = tuple(retained_paths)


def _freeze(source, destination):
    shutil.copyfile(source, destination)
    sync_file(destination)
    return _checked_file_hash(destination)[0]


def _checked_file_hash(path):
    """Hash a stable regular file without accepting a final-component symlink."""
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Destination is not a regular file: {path}")
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                             info.st_mtime_ns, info.st_ctime_ns)
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        opened = os.fstat(handle.fileno())
        # Windows path and handle queries can report different ctime values
        # for the same unchanged file. Match the file and its contents across
        # queries, then keep the complete timestamp checks within each query
        # type so a change during hashing still fails.
        if (not stat.S_ISREG(opened.st_mode) or
                identity(opened)[:-1] != identity(before)[:-1]):
            raise OSError(f"Destination changed while being checked: {path}")
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
        if identity(os.fstat(handle.fileno())) != identity(opened):
            raise OSError(f"Destination changed while being checked: {path}")
    after = os.lstat(path)
    if not stat.S_ISREG(after.st_mode) or identity(after) != identity(before):
        raise OSError(f"Destination changed while being checked: {path}")
    return digest.hexdigest(), identity(before)


def publish_file_batch(prepared_files, *, backup_callback=None, progress_callback=None,
                       delete_files=(), expected_hashes=None, recovery_parent=None):
    """Publish (staged_path, destination) pairs, or undo earlier writes.

    Staged files must already contain the complete output and remain available
    until this call returns. Existing destinations are copied to private recovery
    storage before backups or publication. The backup callback runs for every
    existing target and may return an error string or raise. Progress receives
    a one-based completed count, total, and the caller's destination.

    ``recovery_parent`` selects an existing parent directory for private
    recovery storage. By default both files and the journal live in persistent
    application state. Destination-local packages still have a private
    journal on the computer so they can be discovered at startup.

    Destination symlinks keep their existing meaning. New targets are created
    exclusively so that a file appearing during publication is never replaced.
    Optional persistent backups are retained even when publication rolls back.
    ``delete_files`` are retired in the same transaction, after writes. Each
    requires a SHA-256 entry in ``expected_hashes``. Optional expectations for
    writes protect approval-time contents too; None requires an absent target.
    Checked destinations must be regular files, never symlinks.
    Retirement captures each entry in private storage on the same filesystem
    before checking it again. Only verified captures are deleted, after all
    publication callbacks finish; conflicts retain the capture for recovery.
    Rollback moves writes to private quarantine before checking their identity
    and contents. Captured inodes are retained even on success to preserve
    writes through existing handles. Originals are restored exclusively;
    conflicts keep both the competing file and recovery data.
    """
    records = []
    published = []
    recovery_directory = ""
    journal = None
    locks = ExitStack()
    retain_recovery = False
    retain_journal = False
    try:
        if expected_hashes is not None:
            expected_hashes = {os.fsdecode(path): digest for path, digest in expected_hashes.items()}
        destination_keys = set()
        for staged_path, destination in prepared_files:
            destination = os.fsdecode(destination)
            resolved = os.path.realpath(destination)
            key = os.path.normcase(resolved)
            if key in destination_keys:
                raise ValueError(f"Duplicate output destination: {destination}")
            destination_keys.add(key)
            records.append({
                "staged_path": os.fsdecode(staged_path),
                "destination": destination,
                "resolved_destination": resolved,
                "existed": False,
                "operation": "write",
            })
        for destination in delete_files:
            destination = os.fsdecode(destination)
            resolved = os.path.realpath(destination)
            key = os.path.normcase(resolved)
            if key in destination_keys:
                raise ValueError(f"Duplicate output destination: {destination}")
            destination_keys.add(key)
            if expected_hashes is None or not expected_hashes.get(destination):
                raise ValueError(f"Deletion requires an expected file hash: {destination}")
            records.append({"destination": destination, "resolved_destination": resolved,
                            "existed": False, "operation": "delete"})
        if not records:
            return

        def check_expected(record):
            destination = record["destination"]
            if expected_hashes is None or destination not in expected_hashes:
                return
            expected = expected_hashes[destination]
            if expected is None:
                if os.path.lexists(destination):
                    raise FileExistsError(f"Output appeared after approval: {destination}")
                return
            actual, identity = _checked_file_hash(destination)
            if actual != expected or ("checked_identity" in record and
                                      record["checked_identity"] != identity):
                raise OSError(f"Output changed after approval: {destination}")
            record["checked_identity"] = identity

        def check_captured_retirement(record):
            captured = record["retained_paths"][0]
            try:
                actual, identity = _checked_file_hash(captured)
            except (OSError, ValueError) as exc:
                raise OSError(f"Retirement ownership conflict; captured file was kept: {captured}") from exc
            # Rename may change ctime. Device, inode, size, mtime and digest
            # must still match the file checked before capture.
            if (not identity[1] or identity[:-1] != record["checked_identity"][:-1]
                    or actual != expected_hashes[record["destination"]]):
                raise OSError(f"Retirement ownership conflict; captured file was kept: {captured}")

        def retire(record):
            destination = record["resolved_destination"]
            directory = tempfile.mkdtemp(
                prefix=".aps_retire_", dir=os.path.dirname(destination),
            )
            captured = os.path.join(directory, "captured")
            record["quarantine_directory"] = directory
            # Keep a discoverable mapping even if the process stops after the
            # rename, before the batch recovery manifest can be updated.
            try:
                with open(os.path.join(directory, "recovery.json"), "x", encoding="utf-8") as handle:
                    json.dump({"destination": destination, "captured": captured,
                               "identity": record["checked_identity"],
                               "sha256": expected_hashes[record["destination"]]}, handle)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                shutil.rmtree(directory, ignore_errors=True)
                record.pop("quarantine_directory", None)
                raise
            # Record both locations before the syscall: a failed rename can
            # be ambiguous on removable or network storage. Never clean up a
            # possibly captured entry based only on the syscall's outcome.
            record["retained_paths"] = [captured, destination]
            sync_directory(directory)
            sync_directory(os.path.dirname(destination))
            journal.save("publishing")
            os.rename(destination, captured)
            record["retained_paths"] = [captured]
            record["published"] = True
            published.append(record)
            check_captured_retirement(record)
            sync_directory(directory)
            sync_directory(os.path.dirname(destination))
            journal.save("publishing")

        root = recovery_root()
        ensure_recovery_root(root)
        recovery_directory = tempfile.mkdtemp(
            prefix="aps_file_batch_",
            dir=os.path.abspath(os.fsdecode(recovery_parent)) if recovery_parent is not None else root,
        )
        storage = Path(recovery_directory)
        directory = root / storage.name
        if directory != storage:
            directory.mkdir(mode=0o700)
        journal = BatchJournal(directory, storage, records)
        locks.enter_context(batch_lock(directory))
        sync_directory(root)
        if storage.parent != root:
            sync_directory(storage.parent)
        for index, record in enumerate(records):
            record.update(original_file=None, prepared_file=None, original_mode=None,
                          published=False, restored=False, publication=None,
                          retained_paths=[], quarantine_directory=None,
                          parent_identity=_parent_identity(record["resolved_destination"]))
            check_expected(record)
            # Freeze prepared input too: callers may prepare a rename swap
            # directly from files that are also destinations in this batch.
            if record["operation"] == "write":
                record["prepared_file"] = f"prepared-{index:04d}.bin"
                record["prepared_sha256"] = _freeze(
                    record["staged_path"],
                    os.path.join(recovery_directory, record["prepared_file"]),
                )
            destination = record["resolved_destination"]
            try:
                destination_stat = os.stat(destination)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(destination_stat.st_mode):
                raise ValueError(f"Destination is not a regular file: {record['destination']}")
            record["existed"] = True
            record["original_mode"] = stat.S_IMODE(destination_stat.st_mode)
            record["original_file"] = f"original-{index:04d}.bin"
            # Keep the snapshot writable for cleanup on Windows even when
            # the destination itself has the read-only flag.
            record["original_sha256"] = _freeze(destination, storage / record["original_file"])
            check_expected(record)
        journal.save("publishing")

        if backup_callback is not None:
            for record in records:
                if record["existed"]:
                    error = backup_callback(record["destination"])
                    if error:
                        raise OSError(str(error))

        for index, record in enumerate(records, start=1):
            check_expected(record)
            if record["operation"] == "delete":
                retire(record)
            else:
                with open(os.path.join(recovery_directory, record["prepared_file"]), "rb") as handle:
                    payload = handle.read()

                def plan_publication(receipt):
                    if receipt.sha256.hex() != record["prepared_sha256"]:
                        raise OSError("The prepared file changed before publication.")
                    record["publication"] = receipt
                    journal.save("publishing")

                def remember_publication(receipt):
                    record["publication"] = receipt
                    record["published"] = True
                    published.append(record)
                    sync_directory(os.path.dirname(receipt.destination))
                    journal.save("publishing")

                atomic_write_bytes(
                    record["resolved_destination"], payload,
                    replace_existing=record["existed"],
                    publishing_callback=plan_publication,
                    published_callback=remember_publication,
                )
            if progress_callback is not None:
                progress_callback(index, len(records), record["destination"])

        for record in published:
            if record["operation"] == "delete":
                # Only private, verified captures may be discarded. A new
                # occupant of the public destination is never unlinked.
                check_captured_retirement(record)
                captured = record["retained_paths"][0]
                os.unlink(captured)
                record["retained_paths"] = [record["quarantine_directory"]]
                os.unlink(os.path.join(record["quarantine_directory"], "recovery.json"))
                os.rmdir(record["quarantine_directory"])
                record["retained_paths"] = []
                record.pop("quarantine_directory", None)
                sync_directory(os.path.dirname(record["resolved_destination"]))
        journal.save("committed")
    except BaseException as exc:
        # An exclusive copy may fail before it yields a publication receipt.
        # If its own cleanup cannot be verified, keep the recovery package too.
        rollback_errors = [str(exc)] if isinstance(exc, FilePublicationCleanupError) else []
        retained_paths = list(getattr(exc, "retained_paths", ()))
        retained_paths.extend(path for record in records for path in record.get("retained_paths", ()))

        def checkpoint():
            try:
                journal.save("restoring")
            except OSError as checkpoint_error:
                # A full journal volume must not prevent in-process rollback.
                issue = f"Could not checkpoint rollback: {checkpoint_error}"
                if issue not in rollback_errors:
                    rollback_errors.append(issue)

        for record in reversed(published):
            destination = record["resolved_destination"]
            try:
                record["restoring"] = True
                checkpoint()
                restore_record(recovery_directory, record, checkpoint=checkpoint, write=atomic_write_bytes)
                checkpoint()
            except BaseException as rollback_error:
                paths = list(getattr(rollback_error, "retained_paths", ()))
                if getattr(rollback_error, "recovery_directory", None):
                    record["quarantine_directory"] = rollback_error.recovery_directory
                if os.path.lexists(destination):
                    paths.append(destination)
                record["retained_paths"] = list(dict.fromkeys(record.get("retained_paths", []) + paths))
                rollback_errors.append(f"{record['destination']}: {rollback_error}")
            finally:
                retained_paths.extend(record.get("retained_paths", ()))
        if rollback_errors or retained_paths:
            retain_recovery = True
            try:
                journal.save("failed" if rollback_errors else "restored", rollback_errors)
            except BaseException as manifest_error:
                retain_journal = True
                rollback_errors.append(f"Could not update recovery manifest: {manifest_error}")
        raise FileBatchWriteError(
            str(exc), rollback_errors=rollback_errors,
            recovery_directory=recovery_directory if retain_recovery else "",
            original_exception=exc, retained_paths=dict.fromkeys(retained_paths),
        ) from exc
    finally:
        locks.close()
        if journal is not None and journal.directory != journal.storage and not retain_journal:
            shutil.rmtree(journal.directory, ignore_errors=True)
        if recovery_directory and not retain_recovery:
            shutil.rmtree(recovery_directory, ignore_errors=True)
