"""Incomplete reads and failed refreshes must never overwrite a better image."""

from pathlib import Path
import shutil

import pytest
from PySide6.QtWidgets import QCheckBox, QLabel

from aps_midi_prep_tool_app import floppy_image as image
from test_floppy_recovery_geometry import FORMAT, _fragmented_image
from test_save_as_overwrite import window


def test_real_hfe_missing_music_sectors_require_separate_image(tmp_path):
    if not image._find_gw():
        pytest.skip("Greaseweazle is required")
    source, _, geometry, song = _fragmented_image(tmp_path)
    assert image._cluster_offset(geometry, 4) == 18 * 512  # Cylinder 1, head 0
    hfe = source.with_suffix(".hfe")
    image._gw_convert(str(source), str(hfe), FORMAT.key)
    damaged = bytearray(hfe.read_bytes())
    # HFE interleaves the two heads in half-blocks. Erase just the side
    # containing the second fragment, leaving the FAT and directory intact.
    table = int.from_bytes(damaged[18:20], "little") * 512
    start = int.from_bytes(damaged[table + 4:table + 6], "little") * 512
    end = int.from_bytes(damaged[table + 8:table + 10], "little") * 512
    for block in range(start, end, 512):
        damaged[block:block + 256] = bytes(256)
    hfe.write_bytes(damaged)

    session = image.FloppyImageSession.load(hfe)
    try:
        partial = Path(session.extract_file("SONG.MID")).read_bytes()
        assert partial != song and session.unresolved_sector_failures
        with pytest.raises(image.FloppyImageError, match="Save As Image"):
            session.commit_to_source(renames={"SONG.MID": "NEW.MID"})
        output = tmp_path / "recovered.img"
        session.export_to(output, "img", renames={"SONG.MID": "NEW.MID"})
        assert image._read_fat12_file_bytes(output, "NEW.MID") == partial
        assert not session.latest_gw_sector_reports
        with pytest.raises(image.FloppyImageError, match="separate copy"):
            session.commit_to_source()
        assert hfe.read_bytes() == damaged
    finally:
        session.cleanup()


def _converted_session(tmp_path, monkeypatch, output, *, recover=False):
    source, _, _, _ = _fragmented_image(tmp_path)
    hfe = source.with_suffix(".hfe")
    hfe.write_bytes(b"original track data")

    def convert(input_path, candidate, key, **kwargs):
        if Path(input_path) == hfe:
            assert kwargs["allow_sector_failures"]
            shutil.copy2(source, candidate)
            return output
        # Model a clean encode and readback of the edited working image.
        shutil.copy2(input_path, candidate)
        return "Found 1440 sectors of 1440"

    monkeypatch.setattr(image, "_gw_convert", convert)
    if recover:
        session = image.FloppyImageSession.recover("image", image.ImageRecoverySource(str(hfe), FORMAT))
    else:
        session = image.FloppyImageSession.load(image.ImageLoadSource(str(hfe), FORMAT))
    return hfe, session


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("alias", [False, True])
def test_no_sector_rows_still_protects_original_and_aliases(tmp_path, monkeypatch, recover, alias):
    hfe, session = _converted_session(tmp_path, monkeypatch, "Found 1439 sectors of 1440", recover=recover)
    try:
        assert session.unresolved_sector_failures
        target = hfe
        if alias:
            target = tmp_path / "alias.hfe"
            try:
                target.hardlink_to(hfe)
            except OSError as exc:
                pytest.skip(f"Hard links unavailable: {exc}")
        with pytest.raises(image.FloppyImageError, match="separate copy"):
            session.export_to(target, "hfe", replace_existing=True)
        with pytest.raises(image.FloppyImageError, match="separate copy"):
            session.export_to_images(target, "hfe", FORMAT, replace_existing=True)
        with pytest.raises(image.FloppyImageError, match="separate copy"):
            session.write_image(session.working_img_path, target, "img", replace_existing=True)
        assert target.read_bytes() == hfe.read_bytes() == b"original track data"
    finally:
        session.cleanup()


@pytest.mark.parametrize("additional_failure", [False, True])
def test_yamaha_exemption_covers_only_the_protected_sector(tmp_path, monkeypatch, additional_failure):
    output = "0.0: x...\n0.1: " + (".x.." if additional_failure else "....")
    hfe, session = _converted_session(tmp_path, monkeypatch, output)
    try:
        assert session.gw_sector_reports[0]["sector_map"]["expected_yamaha_protection"] == 1
        assert session.unresolved_sector_failures is additional_failure
        if additional_failure:
            with pytest.raises(image.FloppyImageError, match="Some sectors"):
                session.commit_to_source()
        else:
            expected = Path(session.extract_file("SONG.MID")).read_bytes()
            session.commit_to_source(renames={"SONG.MID": "NEW.MID"})
            assert image._read_fat12_file_bytes(hfe, "NEW.MID") == expected
    finally:
        session.cleanup()


def test_dismissed_sector_map_cannot_hide_data_loss_or_authorize_overwrite(window, tmp_path, monkeypatch):
    hfe, session = _converted_session(tmp_path, monkeypatch, "Found 1439 sectors of 1440")
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window.disengage_preparation_profile()
    window._set_gw_sector_report_hidden("convert", True)
    window._reset_gw_sector_report_dedupe()
    summaries = []

    def display(dialog):
        assert not dialog.findChildren(QCheckBox)
        summaries.extend(label.text() for label in dialog.findChildren(QLabel))

    monkeypatch.setattr(window, "_exec_child_dialog", display)
    assert window._show_greaseweazle_sector_reports(session.gw_sector_reports)
    assert any("Songs may be damaged" in summary for summary in summaries)
    assert window._gw_sector_report_hidden("convert")
    window.pendingImageRenames["SONG.MID"] = "NEW.MID"
    window.fileWriteProtectOriginalAction.setChecked(False)
    window.save_image_changes()
    monkeypatch.setattr(window, "_prompt_for_save_image_options", lambda **kwargs: (str(hfe), "hfe", FORMAT))
    window.save_image_as()
    assert len(window._test_errors) == 2
    assert all("separate copy" in args[2] for args, _ in window._test_errors)
    assert hfe.read_bytes() == b"original track data"
    assert window.pendingImageRenames == {"SONG.MID": "NEW.MID"}


def _lock_working_copy(monkeypatch, session):
    replace = image.os.replace

    def locked(source, target):
        if Path(target) == Path(session.working_img_path):
            raise PermissionError("Working image is locked")
        return replace(source, target)

    monkeypatch.setattr(image.os, "replace", locked)


@pytest.mark.parametrize("cleanup_locked", [False, True])
def test_published_rename_cannot_be_reverted_by_a_stale_session(tmp_path, monkeypatch, cleanup_locked):
    source, _, _, payload = _fragmented_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    old_fingerprint = session._source_fingerprint
    try:
        session.extract_file("SONG.MID")
        with monkeypatch.context() as patch:
            _lock_working_copy(patch, session)
            if cleanup_locked:
                remove = image.os.remove

                def locked_stage(path):
                    if Path(path).name.startswith("modified_"):
                        raise PermissionError("Cannot clean up stage")
                    remove(path)

                patch.setattr(image.os, "remove", locked_stage)
            with pytest.raises(image.ImageSessionRefreshError, match="image was saved"):
                session.commit_to_source(renames={"SONG.MID": "NEW.MID"})
        assert any(Path(session.temp_dir).glob("modified_*.img")) is cleanup_locked
        assert session.reload_required and not session._extracted_files
        assert session.last_floppy_save_diagnostics["status"] == "saved_reload_required"
        assert session._source_fingerprint == old_fingerprint
        assert image._read_fat12_file_bytes(source, "NEW.MID") == payload
        written = source.read_bytes()
        with pytest.raises(image.ImageSessionRefreshError, match="Reopen"):
            session.commit_to_source()
        with pytest.raises(image.ImageSessionRefreshError):
            session.export_to(tmp_path / "stale.img", "img")
        with pytest.raises(image.ImageSessionRefreshError):
            session.write_image(session.working_img_path, source, "img", replace_existing=True)
        assert source.read_bytes() == written
        assert not (tmp_path / "stale.img").exists()
    finally:
        session.cleanup()
    fresh = image.FloppyImageSession.load(source)
    try:
        fresh.commit_to_source(renames={"NEW.MID": "FINAL.MID"})
        assert image._read_fat12_file_bytes(source, "FINAL.MID") == payload
    finally:
        fresh.cleanup()


@pytest.mark.parametrize("failure", ["working-copy", "table"])
def test_ui_closes_saved_session_instead_of_offering_a_retry(window, tmp_path, monkeypatch, failure):
    source, _, _, payload = _fragmented_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window.disengage_preparation_profile()
    window.fileWriteProtectOriginalAction.setChecked(False)
    window.pendingImageRenames["SONG.MID"] = "NEW.MID"
    if failure == "working-copy":
        _lock_working_copy(monkeypatch, session)
    else:
        def fail_refresh():
            raise OSError("Could not reload the listing")
        monkeypatch.setattr(window, "_reload_image_table_after_commit", fail_refresh)
    window.save_image_changes()
    assert image._read_fat12_file_bytes(source, "NEW.MID") == payload
    assert window.image_session is None and window.table.rowCount() == 0
    assert not window.pendingImageRenames
    (args, _), = window._test_errors
    assert args[1] == "Image Saved" and "Reopen" in args[2]


def test_cancellation_after_publication_cannot_leave_a_stale_copy(tmp_path):
    source, data, _, payload = _fragmented_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    try:
        session.commit_to_source(
            renames={"SONG.MID": "NEW.MID"}, cancel_callback=lambda: source.read_bytes() != data,
        )
        assert image._read_fat12_file_bytes(session.working_img_path, "NEW.MID") == payload
        session.commit_to_source()
        assert image._read_fat12_file_bytes(source, "NEW.MID") == payload
    finally:
        session.cleanup()


def test_last_cancellation_check_cannot_bypass_source_change_detection(tmp_path, monkeypatch):
    source, data, _, _ = _fragmented_image(tmp_path)
    session = image.FloppyImageSession.load(source)
    synced = False
    sync = image.os.fsync

    def mark_sync(descriptor):
        nonlocal synced
        sync(descriptor)
        synced = True

    def check_cancel():
        if synced:
            source.write_bytes(b"external change")
        return False

    try:
        monkeypatch.setattr(image.os, "fsync", mark_sync)
        with pytest.raises(image.FloppyImageError, match="Source image changed"):
            session.commit_to_source(
                renames={"SONG.MID": "NEW.MID"}, cancel_callback=check_cancel,
            )
        assert source.read_bytes() == b"external change"
        assert Path(session.working_img_path).read_bytes() == data
        assert not session.reload_required
    finally:
        session.cleanup()
