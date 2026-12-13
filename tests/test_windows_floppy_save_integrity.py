"""Windows file saves must stay bound to the approved disk and individual originals."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from aps_midi_prep_tool_app.disk_session_worker import DiskSessionWriteTargetWorker
from test_image_edit_integrity import _make_image
from test_save_as_overwrite import _song, window
from test_windows_floppy_media_change import media
from test_windows_floppy_save import _package, _prepared_save, _windows_error, mounted_drive, save_session


@pytest.mark.parametrize("stage", ["listing", "confirmation", "worker", "decline", "startup_error", "save"])
def test_regular_save_holds_one_guard_from_listing_through_completion(
    window, tmp_path, mounted_drive, media, monkeypatch, stage,
):
    source = tmp_path / "A.MID"
    source.write_bytes(_song("Song", 65))
    target = mounted_drive / "A.MID"
    original, independent = _song("Song", 60), _song("Song", 72)
    target.write_bytes(original)
    window._load_regular_files([str(source)], "Songs", prepare_destination=False)
    monkeypatch.setattr(window, "_choose_save_to_floppy_drive", lambda: {
        "target": SimpleNamespace(path="A:"), "target_name": "Test floppy", "target_kind": "floppy_usb",
    })
    monkeypatch.setattr(image, "_windows_drive_file_path", lambda root, path: str(Path(root) / path))
    read_listing = image._read_windows_filesystem_drive_listing
    events = []

    def exchange():
        media.swap()
        target.write_bytes(independent)

    def listing(*args, **kwargs):
        assert len(media.guards) == 1 and not media.guards[0].closed
        result = read_listing(*args, **kwargs)
        if stage == "listing":
            exchange()
        return result

    def confirm(_name, *, matching_files):
        assert matching_files == ["A.MID"]
        events.append("confirm")
        if stage == "confirmation":
            exchange()
        return stage != "decline"

    def start(kind, drive, _name, operations, *, session, temporary_directory, file_level):
        events.append("start")
        if stage == "startup_error":
            raise OSError("Worker startup failed")
        if stage == "worker":
            exchange()
        worker = DiskSessionWriteTargetWorker(
            session, kind, drive, operations, file_level=file_level, temporary_directory=temporary_directory,
        )
        worker.writeFailed.connect(events.append)
        worker.writeFinished.connect(lambda: events.append("complete"))
        worker.run()

    monkeypatch.setattr(image, "_read_windows_filesystem_drive_listing", listing)
    monkeypatch.setattr(window, "_confirm_save_to_floppy_files", confirm)
    monkeypatch.setattr(window, "_start_write_image_to_floppy_worker", start)
    monkeypatch.setattr(window, "_show_operation_error", lambda _title, _message, exc, **kw: events.append(str(exc)))

    window._save_regular_files_to_floppy()

    assert len(media.guards) == 1 and media.guards[0].closed
    if stage in ("listing", "confirmation", "worker"):
        assert "target floppy changed" in events[-1]
        assert ("confirm" in events) == (stage != "listing")
        assert ("start" in events) == (stage == "worker")
        assert target.read_bytes() == independent
        if stage == "worker":
            assert window.lastFileSaveSession.last_write_verification["confidence"] == "not_written"
    elif stage == "save":
        assert events == ["confirm", "start", "complete"]
        assert target.read_bytes() == source.read_bytes()
    else:
        assert target.read_bytes() == original
        assert events == (["confirm"] if stage == "decline" else ["confirm", "start", "Worker startup failed"])


@pytest.mark.parametrize("backup,check", [(True, True), (True, False), (False, True)])
@pytest.mark.parametrize("direct", [False, True])
def test_edit_at_final_open_is_never_deleted(
    tmp_path, save_session, mounted_drive, monkeypatch, backup, check, direct,
):
    path = mounted_drive / "OLD.MID"
    original, independent, prepared = (_song("Song", note) for note in (60, 72, 65))
    path.write_bytes(original)
    save_session.originals = {path.name: original}
    save_session.prepared = {path.name: prepared}
    job = _prepared_save(tmp_path, save_session.prepared, [path.name]) if direct else save_session
    kernel32 = image._windows_ctypes()[2]
    open_exclusive = kernel32.CreateFileW

    def change_and_open(*args):
        assert Path(args[0]) == path
        assert _package(job)[1]["actions"][-1]["operation"] == "delete"
        path.write_bytes(independent)
        return open_exclusive(*args)

    monkeypatch.setattr(kernel32, "CreateFileW", change_and_open)
    with pytest.raises(image.FloppyImageError, match="changed before deletion"):
        job._sync_modified_image_files_to_windows_drive(
            None if direct else "prepared.img", "A:", backup_originals=backup, check_originals=check,
        )

    assert path.read_bytes() == independent
    assert job.last_write_verification["confidence"] == "not_written"
    directory, manifest = _package(job)
    assert manifest["status"] == "failed"
    assert manifest["diagnostics"]["files_removed"] == 0
    assert manifest["diagnostics"]["files_copied"] == 0
    if backup:
        assert (directory / manifest["originals"][path.name]["file"]).read_bytes() == original


def test_duplicate_fat12_source_paths_block_real_image_delivery(tmp_path, mounted_drive):
    source = _make_image(tmp_path, {"A.MID": _song("First", 60), "B.MID": _song("Second", 65)})
    directory, slots = image._fat12_directory_slots(source, "")
    second = image._find_fat12_entry(directory, "B.MID", original_path="B.MID")
    offset = slots[second["offset"] // 32]
    with source.open("r+b") as handle:
        handle.seek(offset)
        handle.write(b"A")
        handle.seek(offset + 12)
        handle.write(b"\x08")
    assert [entry.path for entry in image.read_image_listing(source).entries] == ["A.MID", "a.MID"]
    session = image.FloppyImageSession.load(source)
    try:
        with pytest.raises(image.FloppyImageError, match="ambiguous filenames"):
            session._sync_modified_image_files_to_windows_drive(str(source), "A:")
        assert session.last_write_verification["confidence"] == "not_written"
        assert not list(mounted_drive.iterdir())
    finally:
        session.cleanup()


def test_confirmation_rejects_ambiguous_directory_and_closes_guard(tmp_path, mounted_drive, media, monkeypatch):
    job = _prepared_save(tmp_path, {"A.MID": b"music"})
    listing = image.ImageListing([image.ImageEntry(name, 4, 512) for name in ("A.MID", "a.MID")], 4096, 512)
    monkeypatch.setattr(image, "_read_windows_filesystem_drive_listing", lambda *a, **kw: listing)
    with pytest.raises(image.FloppyImageError, match="ambiguous filenames"):
        job.confirm_overwrites("A:", lambda _: pytest.fail("Ambiguous overwrite confirmation"))
    assert len(media.guards) == 1 and media.guards[0].closed


@pytest.mark.parametrize("operation", ["CreateFileW", "GetFileSizeEx", "ReadFile", "SetFileInformationByHandle"])
def test_failed_handle_operations_never_fall_back_to_deleting_by_name(
    save_session, mounted_drive, monkeypatch, operation,
):
    ctypes, wintypes, kernel32 = image._windows_ctypes()
    api = SimpleNamespace(**dict(vars(ctypes), get_last_error=lambda: 32, WinError=_windows_error))
    monkeypatch.setattr(image, "_windows_ctypes", lambda: (api, wintypes, kernel32))
    monkeypatch.setattr(kernel32, operation, lambda *_: None)
    close = kernel32.CloseHandle
    closes = []

    def observed_close(handle):
        closes.append(handle.path)
        return close(handle)

    monkeypatch.setattr(kernel32, "CloseHandle", observed_close)
    with pytest.raises(OSError) as failure:
        save_session._sync_modified_image_files_to_windows_drive("prepared.img", "A:")
    assert failure.value.winerror == 32
    assert len(closes) == int(operation != "CreateFileW")
    assert {p.name: p.read_bytes() for p in mounted_drive.iterdir()} == save_session.originals


def test_media_rechecked_after_locked_content_comparison(save_session, mounted_drive, media, monkeypatch):
    kernel32 = image._windows_ctypes()[2]
    read = kernel32.ReadFile

    def invalidate(*args):
        result = read(*args)
        media.generation += 1
        return result

    monkeypatch.setattr(kernel32, "ReadFile", invalidate)
    with pytest.raises(image.FloppyImageError, match="target floppy changed"):
        save_session._sync_modified_image_files_to_windows_drive("prepared.img", "A:")
    assert {p.name: p.read_bytes() for p in mounted_drive.iterdir()} == save_session.originals
    assert save_session.last_write_verification["confidence"] == "not_written"


@pytest.mark.parametrize("stage", ["baseline", "preflight", "recheck", "verification"])
def test_every_windows_save_listing_rejects_ambiguous_names(save_session, mounted_drive, monkeypatch, stage):
    listing = image.read_image_listing
    drive_reads = iter(["preflight", "recheck", "verification"])

    def duplicate(path, **kwargs):
        result = listing(path, **kwargs)
        current = next(drive_reads) if path == "A:" else ("baseline" if path == "baseline.img" else "source")
        if current == stage:
            # The final entry matches the expected name so a dict would silently discard the other.
            entry, = result.entries
            result.entries.insert(0, replace(entry, path=entry.path.lower()))
        return result

    monkeypatch.setattr(image, "read_image_listing", duplicate)
    with pytest.raises(image.FloppyImageError, match="ambiguous filenames"):
        save_session._sync_modified_image_files_to_windows_drive("prepared.img", "A:")
    changed = stage == "verification"
    assert save_session.last_write_verification["confidence"] == ("partial_or_uncertain" if changed else "not_written")
    assert {p.name: p.read_bytes() for p in mounted_drive.iterdir()} == (
        save_session.prepared if changed else save_session.originals
    )
