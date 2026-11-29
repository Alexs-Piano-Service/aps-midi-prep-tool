"""Partial captures require approval for both final outputs and reject collisions."""

import json
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import floppy_image, main_window
from aps_midi_prep_tool_app.helpers import file_batch
from test_save_as_overwrite import window


def _capture(window, tmp_path, monkeypatch, filename):
    retained = tmp_path / "retained.img"
    retained.write_bytes(b"retained recovery capture")
    selected = tmp_path / filename
    image, report = map(Path, floppy_image.floppy_recovery_capture_output_paths(selected))
    window.lastPartialRecoveryDiagnostics = {"partial_capture_path": str(retained), "sector_states": [1, 0]}
    window._update_menu_actions()
    assert window.savePartialCaptureAction.isEnabled()
    def choose(*args, **kwargs):
        assert kwargs["options"] & main_window.QFileDialog.DontConfirmOverwrite
        return str(selected), ""

    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", choose)
    return retained, image, report


@pytest.mark.parametrize("filename", ["disk.backup", "disk.img", "disk.IMG"])
@pytest.mark.parametrize("existing", ["image", "report", "both"])
@pytest.mark.parametrize("accept", [False, True])
def test_menu_confirms_every_normalized_output(window, tmp_path, monkeypatch, filename, existing, accept):
    retained, image, report = _capture(window, tmp_path, monkeypatch, filename)
    originals = {}
    for path, kind in ((image, "image"), (report, "report")):
        if existing in (kind, "both"):
            originals[path] = ("previous " + kind).encode()
            path.write_bytes(originals[path])
    prompts = []

    def answer(_parent, _title, message, buttons, default):
        prompts.append(message)
        assert all(path.name in message for path in originals)
        assert buttons == main_window.QMessageBox.Yes | main_window.QMessageBox.No
        assert default == main_window.QMessageBox.No
        assert {path: path.read_bytes() for path in originals} == originals
        return main_window.QMessageBox.Yes if accept else main_window.QMessageBox.No

    monkeypatch.setattr(main_window.QMessageBox, "question", answer)
    window.savePartialCaptureAction.trigger()

    assert len(prompts) == 1 and not window._test_errors
    assert retained.read_bytes() == b"retained recovery capture"
    assert window.lastPartialRecoveryDiagnostics["partial_capture_path"] == str(retained)
    if accept:
        assert image.read_bytes() == retained.read_bytes()
        assert json.loads(report.read_text())["partial_capture_path"] == str(image)
    else:
        assert {path: path.read_bytes() for path in originals} == originals
        assert all(not path.exists() for path in (image, report) if path not in originals)


@pytest.mark.parametrize("target", ["image", "report"])
@pytest.mark.parametrize("existing", [False, True])
def test_collision_during_approval_preserves_capture_and_outputs(
        window, tmp_path, monkeypatch, target, existing):
    retained, image, report = _capture(window, tmp_path, monkeypatch, "disk.backup")
    changed, other = (image, report) if target == "image" else (report, image)
    other.write_bytes(b"other approved output")
    if existing:
        changed.write_bytes(b"original approved output")

    def answer(*args):
        changed.write_bytes(b"unapproved concurrent output")
        return main_window.QMessageBox.Yes

    monkeypatch.setattr(main_window.QMessageBox, "question", answer)
    window.savePartialCaptureAction.trigger()

    assert window._test_errors
    assert retained.read_bytes() == b"retained recovery capture"
    assert changed.read_bytes() == b"unapproved concurrent output"
    assert other.read_bytes() == b"other approved output"


@pytest.mark.parametrize("target", ["image", "report"])
def test_collision_during_staging_is_not_overwritten(window, tmp_path, monkeypatch, target):
    retained, image, report = _capture(window, tmp_path, monkeypatch, "disk.img")
    changed, other = (image, report) if target == "image" else (report, image)
    real_copy = floppy_image.shutil.copy2

    def appear(source, destination):
        result = real_copy(source, destination)
        changed.write_bytes(b"unapproved output")
        return result

    monkeypatch.setattr(floppy_image.shutil, "copy2", appear)
    window.savePartialCaptureAction.trigger()

    assert window._test_errors
    assert changed.read_bytes() == b"unapproved output"
    assert not other.exists()
    assert retained.read_bytes() == b"retained recovery capture"


def test_helper_requires_explicit_replacement_approval(tmp_path):
    retained = tmp_path / "retained.img"
    retained.write_bytes(b"capture")
    output = tmp_path / "existing.img"
    output.write_bytes(b"unapproved")

    with pytest.raises(FileExistsError):
        floppy_image.save_floppy_recovery_capture({"partial_capture_path": str(retained)}, output)

    assert output.read_bytes() == b"unapproved"
    assert retained.read_bytes() == b"capture"
    assert not Path(str(output) + ".json").exists()


@pytest.mark.parametrize("existing_image", [False, True])
@pytest.mark.parametrize("existing_report", [False, True])
def test_report_collision_after_image_publication_rolls_back_image(
        window, tmp_path, monkeypatch, existing_image, existing_report):
    retained, image, report = _capture(window, tmp_path, monkeypatch, "disk.img")
    if existing_image:
        image.write_bytes(b"original image")
    if existing_report:
        report.write_bytes(b"original report")
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *_a: main_window.QMessageBox.Yes)
    real_publish = file_batch.atomic_write_bytes

    def publish_then_collide(destination, payload, **kwargs):
        result = real_publish(destination, payload, **kwargs)
        if Path(destination) == image and payload == retained.read_bytes():
            report.write_bytes(b"concurrent report")
        return result

    monkeypatch.setattr(file_batch, "atomic_write_bytes", publish_then_collide)
    window.savePartialCaptureAction.trigger()

    assert window._test_errors
    assert report.read_bytes() == b"concurrent report"
    if existing_image:
        assert image.read_bytes() == b"original image"
    else:
        assert not image.exists()
    assert retained.read_bytes() == b"retained recovery capture"
