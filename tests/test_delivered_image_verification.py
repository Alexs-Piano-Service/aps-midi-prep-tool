import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from aps_midi_prep_tool_app import disk_session_worker, emulator_image_builder, floppy_image
from aps_midi_prep_tool_app.helpers import file_batch
from test_fat12_directory_cycles import _set_fat


@pytest.fixture
def prepared_image(tmp_path):
    disk_format = next(item for item in floppy_image.DISK_FORMATS if item.key == "ibm.720")
    image = tmp_path / "prepared.img"
    song = tmp_path / "SONG.MID"
    song.write_bytes(b"original song payload")
    floppy_image.create_blank_floppy_image(image, disk_format)
    floppy_image._copy_host_file_into_image(image, song, "SONG.MID")
    return image, disk_format


@pytest.fixture
def nested_prepared_image(tmp_path):
    path = tmp_path / "nested.img"
    floppy_image._create_blank_fat12_image_from_layout(path, floppy_image._PROTECTED_FAT12_LAYOUTS[0], "NESTED")
    data = bytearray(path.read_bytes())
    geometry = floppy_image._geometry_from_boot_sector(data[:512])
    for cluster in (2, 3):
        _set_fat(data, geometry, cluster, 0xFFF)
    data[geometry.root_offset:geometry.root_offset + 32] = floppy_image._dos_directory_entry(b"FOLDER     ", 2, 0, 0x10)
    directory = floppy_image._cluster_offset(geometry, 2)
    data[directory:directory + 96] = b"".join([
        floppy_image._dos_directory_entry(b".          ", 2, 0, 0x10),
        floppy_image._dos_directory_entry(b"..         ", 0, 0, 0x10),
        floppy_image._dos_directory_entry(b"SONG    MID", 3, len(b"original song payload")),
    ])
    start = floppy_image._cluster_offset(geometry, 3)
    data[start:start + len(b"original song payload")] = b"original song payload"
    path.write_bytes(data)
    return path, floppy_image.DISK_FORMAT_BY_KEY["ibm.720"]


def _damage_song(path):
    payload = bytearray(Path(path).read_bytes())
    index = payload.index(b"original song payload")
    payload[index] ^= 1
    Path(path).write_bytes(payload)


def test_verification_reopens_payload_and_rejects_same_name_same_size_damage(tmp_path, prepared_image):
    prepared, disk_format = prepared_image
    delivered = tmp_path / "delivered.img"
    shutil.copy2(prepared, delivered)

    result = floppy_image.verify_image_payloads(delivered, prepared, disk_format)

    assert result["confidence"] == "contents_verified"
    assert result["files_verified"] == 1
    assert result["hardware_tested"] is False
    _damage_song(delivered)
    with pytest.raises(floppy_image.FloppyImageError, match="contents differ for SONG.MID"):
        floppy_image.verify_image_payloads(delivered, prepared, disk_format)


def test_hfe_verification_decodes_delivered_container(tmp_path, prepared_image, monkeypatch):
    prepared, disk_format = prepared_image
    delivered = tmp_path / "delivered.hfe"
    delivered.write_bytes(b"HFE container")
    conversions = []

    def decode(source, output, format_key, **kwargs):
        assert Path(source).read_bytes() == b"HFE container"
        conversions.append((source, format_key))
        shutil.copy2(prepared, output)

    monkeypatch.setattr(floppy_image, "_gw_convert", decode)

    result = floppy_image.verify_image_payloads(delivered, prepared, disk_format)

    assert result["files_verified"] == 1
    assert conversions == [(delivered, disk_format.key)]


@pytest.mark.parametrize("image_count, corrupt_image", [(1, None), (1, 1), (2, None), (2, 1), (2, 2)])
def test_packed_hfe_images_are_verified_before_any_publication(
    tmp_path, monkeypatch, image_count, corrupt_image,
):
    disk_format = floppy_image.DISK_FORMAT_BY_KEY["ibm.720"]
    specs = []
    original_songs = {}
    for index in range(1, image_count + 1):
        song = tmp_path / f"SONG{index}.MID"
        # Two songs must use different disks, exercising actual FAT packing.
        payload = b"original song payload" + bytes([index]) * (400 * 1024)
        song.write_bytes(payload)
        specs.append((str(song), song.name))
        original_songs[song] = payload

    output_dir = tmp_path / "delivery"
    output_dir.mkdir()
    destination = output_dir / "Collection.hfe"
    previous = b"previous good delivery"
    destination.write_bytes(previous)
    expected_paths = [destination] if image_count == 1 else [
        output_dir / f"Collection_{index:02d}.hfe" for index in range(1, image_count + 1)
    ]
    prepared_images = {}
    conversions = []

    def convert(source, output, format_key, **kwargs):
        assert format_key == disk_format.key
        # Every conversion and readback must precede publishing any output.
        assert list(output_dir.glob("Collection*")) == [destination]
        assert destination.read_bytes() == previous
        if Path(output).suffix == ".hfe":
            image_index = len(prepared_images) + 1
            prepared_images[str(output)] = (image_index, Path(source).read_bytes())
            Path(output).write_bytes(f"converted image {image_index}".encode())
            conversions.append(("encode", image_index))
        else:
            image_index, prepared = prepared_images[str(source)]
            Path(output).write_bytes(prepared)
            if image_index == corrupt_image:
                _damage_song(output)
            conversions.append(("decode", image_index))
        return ""

    monkeypatch.setattr(floppy_image, "_gw_convert", convert)

    if corrupt_image is None:
        written_paths = floppy_image.create_floppy_images_from_files(
            specs, destination, "hfe", disk_format, replace_existing=True,
        )
        assert written_paths == [str(path) for path in expected_paths]
        for index, path in enumerate(expected_paths, start=1):
            assert path.read_bytes() == f"converted image {index}".encode()
        if image_count > 1:
            assert destination.read_bytes() == previous
        assert set(output_dir.iterdir()) == set(expected_paths) | {destination}
    else:
        with pytest.raises(floppy_image.FloppyImageError, match=f"contents differ for SONG{corrupt_image}.MID"):
            floppy_image.create_floppy_images_from_files(
                specs, destination, "hfe", disk_format, replace_existing=True,
            )
        assert destination.read_bytes() == previous
        assert list(output_dir.iterdir()) == [destination]

    completed_images = corrupt_image or image_count
    assert conversions == [
        (operation, index)
        for index in range(1, completed_images + 1)
        for operation in ("encode", "decode")
    ]
    for song, payload in original_songs.items():
        assert song.read_bytes() == payload


@pytest.mark.parametrize("result", ["intact", "altered_song", "decode_failure", "cancelled", "cancelled_after_verification"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("operation", ["save_as", "commit"])
def test_save_verifies_converted_payloads_before_replacing_destination(
    tmp_path, request, monkeypatch, result, nested, operation,
):
    prepared, disk_format = request.getfixturevalue("nested_prepared_image" if nested else "prepared_image")
    song_path = "FOLDER/SONG.MID" if nested else "SONG.MID"
    original = prepared.read_bytes()
    output_dir = tmp_path / "delivery"
    output_dir.mkdir()
    destination = output_dir / "saved.hfe"
    destination.write_bytes(b"previous good delivery")
    conversions = []
    session = object.__new__(floppy_image.FloppyImageSession)
    session.disk_format = disk_format
    cancelled = False
    cancel_callback = lambda: cancelled
    if operation == "commit":
        modified = tmp_path / "commit-modified.img"
        working = tmp_path / "working.img"
        shutil.copyfile(prepared, modified)
        working.write_bytes(b"previous working image")
        session.source_kind = "image"
        session.source_path = str(destination)
        session.source_ext = "hfe"
        session.working_img_path = str(working)
        session._source_fingerprint = fingerprint = floppy_image._image_source_fingerprint(destination)
        session._extracted_files = {song_path: "previous extracted file"}
        session.repair_changed = True
        session.create_modified_image = lambda **kwargs: str(modified)

    def save():
        if operation == "commit":
            session.commit_to_source(cancel_callback=cancel_callback)
        else:
            session.write_image(prepared, destination, "hfe", cancel_callback=cancel_callback,
                                replace_existing=True)

    def convert(source, output, format_key, **kwargs):
        assert format_key == disk_format.key
        assert destination.read_bytes() == b"previous good delivery"
        if Path(output).suffix == ".hfe":
            conversions.append("encode")
            Path(output).write_bytes(b"new converted image")
        else:
            conversions.append("decode")
            assert Path(source).read_bytes() == b"new converted image"
            if result == "decode_failure":
                raise floppy_image.FloppyImageError("Cannot decode staged image")
            if result == "cancelled":
                raise floppy_image.FloppyOperationCancelled("Cancelled verification")
            shutil.copyfile(prepared, output)
            if result == "altered_song":
                _damage_song(output)
        return ""

    verify = floppy_image.verify_image_payloads

    def verify_then_cancel(*args, **kwargs):
        nonlocal cancelled
        verification = verify(*args, **kwargs)
        if result == "cancelled_after_verification":
            cancelled = True
        return verification

    monkeypatch.setattr(floppy_image, "_gw_convert", convert)
    monkeypatch.setattr(floppy_image, "verify_image_payloads", verify_then_cancel)
    if result == "intact":
        save()
        assert destination.read_bytes() == b"new converted image"
    else:
        error, message = {
            "altered_song": (floppy_image.FloppyImageError, f"contents differ for {song_path}"),
            "decode_failure": (floppy_image.FloppyImageError, "Cannot decode"),
            "cancelled": (floppy_image.FloppyOperationCancelled, "Cancelled verification"),
            "cancelled_after_verification": (floppy_image.FloppyOperationCancelled, "cancelled"),
        }[result]
        with pytest.raises(error, match=message):
            save()
        assert destination.read_bytes() == b"previous good delivery"
    assert conversions == ["encode", "decode"]
    assert prepared.read_bytes() == original
    assert list(output_dir.iterdir()) == [destination]
    if operation == "commit":
        assert not modified.exists()
        if result == "intact":
            assert working.read_bytes() == original
            assert session._source_fingerprint == floppy_image._image_source_fingerprint(destination)
            assert session._extracted_files == {}
            assert session.repair_changed is False
        else:
            assert working.read_bytes() == b"previous working image"
            assert session._source_fingerprint == fingerprint
            assert session._extracted_files == {song_path: "previous extracted file"}
            assert session.repair_changed is True


def test_failed_final_verification_preserves_changed_delivery_and_recovery(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    title = b"Delivery Song"
    track = b"\x00\xff\x03" + bytes([len(title)]) + title + b"\x00\xff\x2f\x00"
    (source / "SONG.MID").write_bytes(
        b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x00\x60"
        + b"MTrk" + len(track).to_bytes(4, "big") + track
    )
    output = tmp_path / "delivery"
    output.mkdir()
    previous = output / "DSKA0000.img"
    previous.write_bytes(b"previous customer delivery")
    recovery_root = tmp_path / "recovery"
    recovery_root.mkdir()
    real_mkdtemp = file_batch.tempfile.mkdtemp

    def make_recovery_directory(suffix=None, prefix=None, dir=None):
        return real_mkdtemp(suffix=suffix, prefix=prefix, dir=dir or recovery_root)

    monkeypatch.setattr(file_batch.tempfile, "mkdtemp", make_recovery_directory)
    real_write = file_batch.atomic_write_bytes
    delivered = {}

    def corrupt_delivery(output_path, prepared_payload, **kwargs):
        real_write(output_path, prepared_payload, **kwargs)
        if title in prepared_payload:
            delivered["prepared"] = prepared_payload
            payload = bytearray(Path(output_path).read_bytes())
            payload[payload.index(title)] ^= 1
            Path(output_path).write_bytes(payload)
            delivered["changed"] = bytes(payload)

    monkeypatch.setattr(file_batch, "atomic_write_bytes", corrupt_delivery)

    with pytest.raises(floppy_image.FloppyImageError, match="contents differ") as caught:
        emulator_image_builder.build_emulator_disk_images(
            source, output, output_content="midi", output_ext="img", overwrite_existing=True,
        )

    assert previous.read_bytes() == delivered["changed"]
    assert list(output.iterdir()) == [previous]
    error = caught.value
    assert "could not be restored" in str(error)
    assert len(error.rollback_errors) == 1
    assert str(previous) in error.rollback_errors[0]
    recovery = Path(error.recovery_directory)
    assert str(recovery) in str(error)
    assert list(recovery_root.iterdir()) == [recovery]
    manifest = json.loads((recovery / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["rollback_errors"] == error.rollback_errors
    record = next(item for item in manifest["files"] if item["destination"] == str(previous))
    assert record["published"] is True
    assert record["restored"] is False
    assert (recovery / record["original_file"]).read_bytes() == b"previous customer delivery"
    assert (recovery / record["prepared_file"]).read_bytes() == delivered["prepared"]


@pytest.mark.parametrize("verify", [False, True])
def test_physical_write_readback_is_optional_and_reports_confidence(tmp_path, prepared_image, monkeypatch, verify):
    prepared, disk_format = prepared_image
    modified = tmp_path / "modified.img"
    shutil.copy2(prepared, modified)
    target = floppy_image.FloppyDriveInfo(str(tmp_path / "fake-drive"), disk_format.size_bytes)
    session = SimpleNamespace(create_modified_image=lambda **kwargs: str(modified), disk_format=disk_format)
    reads = []
    monkeypatch.setattr(floppy_image, "_write_block_device", lambda source, target, **kwargs: shutil.copy2(source, target))

    def read(source, output, size, **kwargs):
        reads.append(source)
        shutil.copy2(source, output)

    monkeypatch.setattr(floppy_image, "_read_block_device", read)

    floppy_image.FloppyImageSession.write_to_floppy_target(
        session, "floppy_usb", target, verify_after_write=verify,
    )

    assert reads == ([target.path] if verify else [])
    assert session.last_write_verification["confidence"] == ("contents_verified" if verify else "written")
    assert session.last_write_verification["hardware_tested"] is False


def test_physical_readback_failure_does_not_report_verified(tmp_path, prepared_image, monkeypatch):
    prepared, disk_format = prepared_image
    modified = tmp_path / "modified.img"
    shutil.copy2(prepared, modified)
    session = SimpleNamespace(create_modified_image=lambda **kwargs: str(modified), disk_format=disk_format)
    target = floppy_image.FloppyDriveInfo("fake-drive", disk_format.size_bytes)
    monkeypatch.setattr(floppy_image, "_write_block_device", lambda *args, **kwargs: None)

    def bad_read(source, output, size, **kwargs):
        shutil.copy2(prepared, output)
        _damage_song(output)

    monkeypatch.setattr(floppy_image, "_read_block_device", bad_read)

    with pytest.raises(floppy_image.FloppyImageError, match="Files were written, but readback verification failed"):
        floppy_image.FloppyImageSession.write_to_floppy_target(
            session, "floppy_usb", target, verify_after_write=True,
        )

    assert session.last_write_verification["confidence"] == "written"
    assert not modified.exists()


def test_write_worker_forwards_readback_choice():
    calls = []
    session = SimpleNamespace(write_to_floppy_target=lambda *args, **kwargs: calls.append(kwargs))
    worker = disk_session_worker.DiskSessionWriteTargetWorker(session, "floppy_usb", object(), {}, verify_after_write=True)

    worker.run()

    assert calls[0]["verify_after_write"] is True


@pytest.mark.parametrize("verify", [False, True])
def test_commit_to_open_physical_floppy_honors_readback_choice(tmp_path, prepared_image, monkeypatch, verify):
    prepared, disk_format = prepared_image
    modified = tmp_path / "commit-modified.img"
    working = tmp_path / "working.img"
    target = floppy_image.FloppyDriveInfo(str(tmp_path / "fake-device"), disk_format.size_bytes)
    shutil.copy2(prepared, modified)
    session = SimpleNamespace(
        source_kind="floppy_usb", source_path=target.path, drive_info=target,
        disk_format=disk_format, working_img_path=str(working), _extracted_files={},
        create_modified_image=lambda **kwargs: str(modified),
        _sync_modified_image_files_to_floppy_drive=lambda source, target, **kwargs: shutil.copy2(source, target),
    )
    reads = []

    def read(source, output, size, **kwargs):
        reads.append(source)
        shutil.copy2(source, output)

    monkeypatch.setattr(floppy_image, "_read_block_device", read)

    floppy_image.FloppyImageSession.commit_to_source(session, verify_after_write=verify)

    assert reads == ([target.path] if verify else [])
    assert working.read_bytes() == prepared.read_bytes()
    assert session.last_write_verification["confidence"] == ("contents_verified" if verify else "written")


@pytest.mark.parametrize("corrupt", [False, True])
def test_unsupported_flush_forces_independent_readback(tmp_path, prepared_image, monkeypatch, corrupt):
    prepared, disk_format = prepared_image
    modified = tmp_path / "modified.img"
    shutil.copyfile(prepared, modified)
    session = SimpleNamespace(create_modified_image=lambda **kw: str(modified), disk_format=disk_format)
    target = floppy_image.FloppyDriveInfo("fake-drive", disk_format.size_bytes)
    monkeypatch.setattr(floppy_image, "_write_block_device", lambda *a, **kw: {"confidence": "flush_unconfirmed", "winerror": 1})
    reads = []
    def read(source, output, size, **kw):
        reads.append(source)
        shutil.copyfile(prepared, output)
        if corrupt:
            _damage_song(output)
    monkeypatch.setattr(floppy_image, "_read_block_device", read)
    if corrupt:
        with pytest.raises(floppy_image.FloppyImageError, match="readback verification failed"):
            floppy_image.FloppyImageSession.write_to_floppy_target(session, "floppy_usb", target)
        assert session.last_write_verification["confidence"] == "flush_unconfirmed"
        assert session.last_floppy_save_diagnostics["stage"] == "readback"
    else:
        floppy_image.FloppyImageSession.write_to_floppy_target(session, "floppy_usb", target)
        assert session.last_write_verification["confidence"] == "contents_verified"
    assert reads == [target.path]


def test_partial_raw_failure_updates_session_write_state(tmp_path, prepared_image, monkeypatch):
    prepared, disk_format = prepared_image
    modified = tmp_path / "modified.img"
    shutil.copyfile(prepared, modified)
    session = SimpleNamespace(create_modified_image=lambda **kw: str(modified), disk_format=disk_format)
    target = floppy_image.FloppyDriveInfo("fake-drive", disk_format.size_bytes)
    def write(*a, **kw):
        error = floppy_image.FloppyImageError("[WinError 21] not ready")
        error.diagnostics = {"stage": "flush", "target_mutation_attempted": True, "bytes_written": disk_format.size_bytes, "winerror": 21}
        raise error
    monkeypatch.setattr(floppy_image, "_write_block_device", write)
    with pytest.raises(floppy_image.FloppyImageError, match="21"):
        floppy_image.FloppyImageSession.write_to_floppy_target(session, "floppy_usb", target)
    assert session.last_write_verification["confidence"] == "partial_or_uncertain"
    assert session.last_floppy_save_diagnostics["stage"] == "flush"
    assert session.last_floppy_save_diagnostics["bytes_written"] == disk_format.size_bytes


@pytest.mark.parametrize("corrupt", [False, True])
def test_usb_format_verifies_physical_bytes_even_when_prepared_image_is_valid(tmp_path, monkeypatch, corrupt):
    disk_format = next(item for item in floppy_image.DISK_FORMATS if item.key == "ibm.720")
    target_path = tmp_path / "target.img"
    target = floppy_image.FloppyDriveInfo(str(target_path), disk_format.size_bytes)
    monkeypatch.setattr(floppy_image.FloppyImageSession, "_try_prepare_existing_usb_floppy", classmethod(lambda *a, **kw: None))
    def write(source, destination, **kw):
        shutil.copyfile(source, destination)
        if corrupt:
            data = bytearray(Path(destination).read_bytes())
            data[100] ^= 1  # Still a readable blank FAT image; bytes differ.
            Path(destination).write_bytes(data)
    monkeypatch.setattr(floppy_image, "_write_block_device", write)
    reads = []
    def read(source, destination, size, **kw):
        reads.append(source)
        shutil.copyfile(source, destination)
    monkeypatch.setattr(floppy_image, "_read_block_device", read)
    if corrupt:
        with pytest.raises(floppy_image.FloppyImageError, match="physical floppy differs"):
            floppy_image.FloppyImageSession.format_usb_floppy(target, disk_format)
    else:
        session = floppy_image.FloppyImageSession.format_usb_floppy(target, disk_format)
        try:
            assert session.last_write_verification["confidence"] == "contents_verified"
        finally:
            session.cleanup()
    assert reads == [target.path]
