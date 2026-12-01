"""Cancellation and failed verification never discard a competing image."""

import builtins
import errno
import os
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import boot_sector_repair as repair
from aps_midi_prep_tool_app.helpers import atomic_file
from test_boot_sector_repair import song_image, protect, visible_song_image


def competing_image(data, geometry):
    # Change an unused sector, retaining a valid filesystem and its songs.
    revised = bytearray(visible_song_image(data, geometry))
    revised[-1] ^= 1
    return bytes(revised)


def revise(output, payload, method):
    if method == "replace":
        other = output.with_suffix(".other")
        other.write_bytes(payload)
        other.replace(output)
    else:
        output.write_bytes(payload)


@pytest.mark.parametrize("method", ["replace", "in_place"])
def test_cancel_after_competing_output_preserves_it_and_reports_conflict(tmp_path, method):
    source, data, geometry = song_image(tmp_path)
    original = protect(data, geometry, "blank")
    source.write_bytes(original)
    output = source.with_suffix(".ima")
    competing = competing_image(data, geometry)

    def cancel():
        if output.exists():
            revise(output, competing, method)
            return True
        return False

    reported = []
    result = repair.repair_boot_sector_batch(source, target_format="ima", cancel_callback=cancel,
                                            result_callback=reported.append)
    assert result.cancelled
    assert output.read_bytes() == competing
    assert source.read_bytes() == original
    assert len(result.results) == 1 and reported == list(result.results)
    assert str(output) in result.results[0].error
    assert "changed" in result.results[0].error.lower()


@pytest.mark.parametrize("method", ["replace", "in_place"])
def test_output_verification_failure_preserves_competing_file(tmp_path, monkeypatch, method):
    source, data, geometry = song_image(tmp_path)
    original = protect(data, geometry, "blank")
    source.write_bytes(original)
    output = source.with_suffix(".ima")
    competing = competing_image(data, geometry)
    publish = repair.atomic_write_bytes

    def publish_with_competitor(path, payload, **kwargs):
        callback = kwargs["published_callback"]

        def published(receipt):
            callback(receipt)
            revise(Path(path), competing, method)

        kwargs["published_callback"] = published
        return publish(path, payload, **kwargs)

    monkeypatch.setattr(repair, "atomic_write_bytes", publish_with_competitor)
    result = repair.repair_boot_sector_batch(source, target_format="ima")
    assert not result.cancelled
    assert output.read_bytes() == competing
    assert source.read_bytes() == original
    assert str(output) in result.results[0].error
    assert "changed" in result.results[0].error.lower()


def test_ordinary_cancel_quarantines_only_aps_output_and_reports_recovery(tmp_path):
    source, data, geometry = song_image(tmp_path)
    original = protect(data, geometry, "blank")
    source.write_bytes(original)
    output = source.with_suffix(".ima")
    result = repair.repair_boot_sector_batch(source, target_format="ima", cancel_callback=output.exists)
    assert result.cancelled and not output.exists()
    assert source.read_bytes() == original
    retained, = tmp_path.glob(".aps_rollback_*/captured")
    assert retained.read_bytes()[512:] == visible_song_image(data, geometry)[512:]
    assert repair._geometry_from_boot_sector(retained.read_bytes()[:512]) == geometry
    assert str(retained) in result.results[0].error


def test_verification_failure_before_publication_leaves_no_output(tmp_path, monkeypatch):
    source, data, geometry = song_image(tmp_path)
    original = protect(data, geometry, "blank")
    source.write_bytes(original)
    output = source.with_suffix(".ima")
    publish = repair.atomic_write_bytes

    def reject_private_stage(path, payload, **kwargs):
        def reject(_written):
            raise OSError("Injected verification failure")
        return publish(path, payload, validate=reject, **kwargs)

    monkeypatch.setattr(repair, "atomic_write_bytes", reject_private_stage)
    result = repair.repair_boot_sector_batch(source, target_format="ima")
    assert "verification failure" in result.results[0].error
    assert not output.exists() and source.read_bytes() == original


@pytest.mark.skipif(os.name == "nt", reason="Windows boot repair uses exclusive rename")
@pytest.mark.parametrize("method", ["in_place", "replace"])
def test_copy_fallback_keeps_image_revised_before_verification_and_reports_path(
    tmp_path, monkeypatch, method,
):
    source, data, geometry = song_image(tmp_path)
    original = protect(data, geometry, "blank")
    source.write_bytes(original)
    output = source.with_suffix(".ima")
    competing = competing_image(data, geometry)
    revised = []
    reported = []

    def no_links(*_args, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links are unavailable")

    def open_file(path, mode="r", *args, **kwargs):
        if Path(path) == output and mode == "rb" and not revised:
            before = output.stat()
            revise(output, competing, method)
            if method == "in_place":
                os.utime(output, ns=(before.st_atime_ns, before.st_mtime_ns))
                assert output.stat().st_ino == before.st_ino
            revised.append(True)
        return builtins.open(path, mode, *args, **kwargs)

    monkeypatch.setattr(atomic_file.os, "link", no_links)
    monkeypatch.setattr(atomic_file, "open", open_file, raising=False)
    result = repair.repair_boot_sector_batch(
        source, target_format="ima", result_callback=reported.append,
    )

    assert revised and not result.cancelled
    assert len(result.results) == 1 and reported == list(result.results)
    assert output.read_bytes() == competing
    assert source.read_bytes() == original
    assert str(output) in result.results[0].error
    assert "kept" in result.results[0].error
    assert repair._geometry_from_boot_sector(output.read_bytes()[:512]) == geometry


@pytest.mark.skipif(os.name == "nt", reason="Windows boot repair uses exclusive rename")
@pytest.mark.parametrize("cancelled", [False, True])
def test_copy_fallback_failure_quarantines_partial_and_reports_batch_recovery(
    tmp_path, monkeypatch, cancelled,
):
    source, data, geometry = song_image(tmp_path)
    original = protect(data, geometry, "blank")
    source.write_bytes(original)
    output = source.with_suffix(".ima")
    reported = []

    def no_links(*_args, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links are unavailable")

    class FailingWriter:
        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, payload):
            self.handle.write(payload[:512])
            self.handle.flush()
            if cancelled:
                raise repair.FloppyOperationCancelled("Cancelled during copy")
            raise OSError(errno.ENOSPC, "No space left")

    def open_file(path, mode="r", *args, **kwargs):
        handle = builtins.open(path, mode, *args, **kwargs)
        return FailingWriter(handle) if Path(path) == output and mode == "xb" else handle

    monkeypatch.setattr(atomic_file.os, "link", no_links)
    monkeypatch.setattr(atomic_file, "open", open_file, raising=False)
    result = repair.repair_boot_sector_batch(
        source, target_format="ima", result_callback=reported.append,
    )

    assert result.cancelled == cancelled
    assert len(result.results) == 1 and reported == list(result.results)
    assert not output.exists() and source.read_bytes() == original
    retained, = tmp_path.glob(".aps_rollback_*/captured")
    assert repair._geometry_from_boot_sector(retained.read_bytes()) == geometry
    assert str(retained) in result.results[0].error
    assert "kept" in result.results[0].error
