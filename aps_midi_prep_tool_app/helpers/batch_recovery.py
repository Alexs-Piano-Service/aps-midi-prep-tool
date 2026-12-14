"""Durable file-batch journals and restartable, ownership-checked restoration."""

import hashlib
import json
import os
from pathlib import Path
import stat

from ..rename_recovery import application_state_root, recovery_lock, sync_directory, write_manifest
from .atomic_file import PublishedFile, _check_parent, _parent_identity, atomic_write_bytes


_PREFIX = "aps_file_batch_"
_BUSY = "Another APS save or recovery is running."
_PENDING = {"publishing", "restoring"}


def recovery_root():
    override = os.environ.get("APS_MIDI_BATCH_RECOVERY_DIR")
    if override:
        return Path(override).expanduser().absolute()
    return application_state_root().absolute() / "batch-recovery"


def batch_lock(directory):
    return recovery_lock(directory, busy_message=_BUSY)


def _serialize(record):
    data = dict(record)
    data.pop("staged_path", None)
    receipt = data.get("publication")
    if receipt is not None:
        data["publication"] = dict(vars(receipt), sha256=receipt.sha256.hex())
    return data


class BatchJournal:
    def __init__(self, directory, storage, records, *, storage_identity=None):
        self.directory = Path(directory)
        self.storage = Path(storage)
        self.records = records
        self.storage_identity = (tuple(storage_identity) if storage_identity is not None
                                 else _parent_identity(self.storage / "manifest.json"))

    def save(self, phase, errors=()):
        manifest = {
            "version": 2, "phase": phase, "storage": str(self.storage),
            "storage_identity": self.storage_identity,
            "files": [_serialize(record) for record in self.records],
            "rollback_errors": list(errors),
        }
        # Keep the trusted journal on the computer even for destination-local
        # recovery packages. Never follow a removable drive's journal on startup.
        if self.directory != self.storage:
            _check_parent(self.storage / "manifest.json", self.storage_identity)
            write_manifest(self.storage, manifest, exclusive_stage=True)
        write_manifest(self.directory, manifest)


def _read_manifest(directory):
    path = directory / "manifest.json"
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Invalid recovery journal in {directory}")
    with path.open(encoding="utf-8") as handle:
        manifest = json.load(handle)
    if (manifest.get("version") != 2 or not isinstance(manifest.get("files"), list)
            or manifest.get("phase") not in _PENDING | {"committed", "restored", "failed"}):
        raise ValueError(f"Unsupported recovery journal in {directory}")
    return manifest


def find_pending_file_batches():
    """List interrupted saves. A running publisher holds its transaction lock."""
    root = recovery_root()
    if not root.exists():
        return []
    pending = []
    for directory in sorted(root.glob(_PREFIX + "*")):
        if directory.is_symlink() or not directory.is_dir():
            continue
        if not (directory / "manifest.json").exists():
            # No public name can change before the first flushed journal.
            continue
        try:
            with batch_lock(directory):
                if _read_manifest(directory)["phase"] not in _PENDING:
                    continue
        except RuntimeError:
            continue
        except (OSError, ValueError, AttributeError, TypeError):
            # Surface unreadable packages without trying to repair them here.
            pass
        pending.append(str(directory))
    return pending


def _load_transaction(directory):
    manifest = _read_manifest(directory)
    if manifest["phase"] not in _PENDING:
        raise ValueError("This save is no longer pending.")
    storage = Path(manifest["storage"])
    if not storage.is_absolute() or storage.name != directory.name or storage.is_symlink():
        raise ValueError("Invalid batch recovery location.")
    records = manifest["files"]
    destinations = set()
    for index, record in enumerate(records):
        path = record["resolved_destination"]
        key = os.path.normcase(path)
        if (not os.path.isabs(path) or os.path.normpath(path) != path or key in destinations
                or record["operation"] not in ("write", "delete")
                or any(type(record[field]) is not bool for field in ("existed", "published", "restored"))
                or type(record.get("restoring", False)) is not bool
                or (record["existed"] and not 0 <= record["original_mode"] <= 0o7777)
                or record["original_file"] != (f"original-{index:04d}.bin" if record["existed"] else None)
                or record["prepared_file"] != (f"prepared-{index:04d}.bin" if record["operation"] == "write" else None)):
            raise ValueError("Invalid batch recovery paths.")
        destinations.add(key)
        receipt = record.get("publication")
        if record["operation"] == "delete":
            if receipt or not record["existed"]:
                raise ValueError("Invalid retirement journal.")
        elif receipt is not None:
            if (receipt["destination"] != path or receipt["parent_identity"] != record["parent_identity"]
                    or receipt["sha256"] != record["prepared_sha256"]):
                raise ValueError(f"Publication does not match the planned output: {path}")
            record["publication"] = PublishedFile(
                path, tuple(receipt["identity"]), bytes.fromhex(receipt["sha256"]),
                tuple(receipt["parent_identity"]), receipt["ctime_ns"],
            )
        elif record["published"]:
            raise ValueError(f"Missing publication receipt: {path}")
    return BatchJournal(directory, storage, records, storage_identity=manifest["storage_identity"])


def batch_recovery_details(directory):
    journal = _load_transaction(Path(directory))
    locations = [str(journal.directory)]
    if journal.storage != journal.directory:
        locations.append(str(journal.storage))
    return locations, [record["resolved_destination"] for record in journal.records]


def _original(storage, record):
    snapshot = Path(storage) / record["original_file"]
    if not stat.S_ISREG(snapshot.lstat().st_mode):
        raise ValueError(f"Invalid recovery copy: {snapshot}")
    payload = snapshot.read_bytes()
    if hashlib.sha256(payload).hexdigest() != record["original_sha256"]:
        raise ValueError(f"Damaged recovery copy: {snapshot}")
    return payload


def _needs_restore(journal, record):
    """Reconcile an interruption on either side of a publication or restore."""
    receipt = record.get("publication")
    if not (record["published"] or receipt or record.get("quarantine_directory")):
        return False
    path = record["resolved_destination"]
    _check_parent(path, tuple(record["parent_identity"]))
    if record["existed"]:
        _original(journal.storage, record)
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        if not record["existed"]:
            record["restored"] = record["published"]
            record["restoring"] = False
            return False
        if not record["restored"] and (record["operation"] == "delete" or record.get("restoring")):
            return True
        raise OSError(f"Published output missing: {path}") from None
    if not stat.S_ISREG(current.st_mode):
        raise OSError(f"Unexpected file at {path}")
    if record["existed"]:
        with open(path, "rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() == record["original_sha256"]:
                # The intent may not have run, or restoration finished just
                # before its checkpoint. Never modify an already original file.
                record["restored"] = record["published"]
                record["restoring"] = False
                return False
    if record["restored"] or receipt is None:
        raise OSError(f"File changed since the interrupted save: {path}")
    receipt.check_unchanged(path)
    return True


def restore_record(storage, record, *, checkpoint, write=atomic_write_bytes, detached=False):
    """Restore exclusively, retaining detached inodes for already-open writers."""
    destination = record["resolved_destination"]
    receipt = None if detached else record.get("publication")

    def remember(paths):
        record["retained_paths"] = list(paths)
        record["quarantine_directory"] = os.path.dirname(paths[0]) if paths else None

    def before_move(captured):
        remember([captured])
        sync_directory(record["quarantine_directory"])
        sync_directory(os.path.dirname(destination))
        checkpoint()

    def before_restore(actual_destination):
        if receipt is None:
            _check_parent(actual_destination, tuple(record["parent_identity"]))
            return
        try:
            remember(receipt.quarantine_if_unchanged(actual_destination, before_move=before_move))
        except BaseException as exc:
            # Record capture locations before atomic stage cleanup can fail.
            remember(getattr(exc, "retained_paths", ()))
            raise

    if record["existed"]:
        if receipt is not None:
            receipt.check_unchanged(destination)
        write(destination, _original(storage, record), replace_existing=False, allow_copy=False,
              mode=record["original_mode"], before_replace=before_restore)
    else:
        remember(receipt.remove_if_unchanged(before_move=before_move))
    sync_directory(os.path.dirname(destination))
    record["restored"] = True
    record["restoring"] = False


def recover_file_batch(directory):
    """Validate every affected output before starting a restartable rollback."""
    directory = Path(directory).absolute()
    if (directory.parent != recovery_root().absolute() or not directory.name.startswith(_PREFIX)
            or directory.is_symlink() or not directory.is_dir()):
        raise ValueError("Invalid batch recovery directory.")
    with batch_lock(directory):
        journal = _load_transaction(directory)
        pending = [record for record in reversed(journal.records) if _needs_restore(journal, record)]

        def checkpoint():
            journal.save("restoring")

        for record in pending:
            path = record["resolved_destination"]
            _check_parent(path, tuple(record["parent_identity"]))
            # A prior recovery may have detached the publication just before
            # it stopped. The exclusive restore must still refuse a new arrival.
            detached = record.get("restoring") and not os.path.lexists(path) and record["existed"]
            record["published"] = True
            record["restoring"] = True
            checkpoint()
            restore_record(journal.storage, record, checkpoint=checkpoint, detached=detached)
            checkpoint()
        journal.save("restored")
        return [path for record in journal.records for path in record.get("retained_paths", ())
                if path != record["resolved_destination"] and os.path.lexists(path)]
