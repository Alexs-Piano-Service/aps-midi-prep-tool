import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QTabWidget

from aps_midi_prep_tool_app.disk_session_worker import EmulatorImageBuildWorker
from aps_midi_prep_tool_app.emulator_image_builder import (
    EmulatorAlbumPreview, EmulatorBuildPreview, EmulatorDiskPreview, _PreparedSong,
    build_emulator_disk_images,
)
from aps_midi_prep_tool_app.emulator_preview_dialog import EmulatorPreviewDialog
from aps_midi_prep_tool_app import emulator_preview_dialog
from aps_midi_prep_tool_app.floppy_image import DISK_FORMAT_BY_KEY, FloppyImageSession, FloppyOperationCancelled
from aps_midi_prep_tool_app.midi_metadata import read_first_title_from_midi
from test_inspection_staging import window


def _midi(title):
    title = title.encode("ascii")
    track = b"\x00\xff\x03" + bytes([len(title)]) + title + b"\x00\x90\x3c\x40\x60\x80\x3c\x00\x00\xff\x2f\x00"
    return b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x00\x60MTrk" + len(track).to_bytes(4, "big") + track


def _source(tmp_path):
    source = tmp_path / "source"
    for album in ("Alpha", "Beta", "Gamma"):
        folder = source / album
        folder.mkdir(parents=True)
        (folder / "song.mid").write_bytes(_midi(album))
    (source / "Alpha" / "INDEX.csv").write_text("filename,title\nsong.mid,Index title\n", encoding="utf-8")
    return source


def test_review_rebuilds_exclusions_order_and_titles_before_any_output_is_committed(tmp_path):
    source = _source(tmp_path)
    output = tmp_path / "output"
    original_beta = (source / "Beta" / "song.mid").read_bytes()
    previews = []

    def review(preview):
        assert list(output.iterdir()) == []
        previews.append(preview)
        if len(previews) == 1:
            assert len(preview.disks) == 3
            assert preview.disks[0].songs[0].title == "Index title"
            assert preview.disks[0].songs[0].title_source == "INDEX.csv"
            return {
                "action": "revise",
                "included_folders": [str(source / "Beta"), str(source / "Alpha")],
                "album_titles": {str(source / "Beta"): "New album"},
                "title_overrides": {str(source / "Beta" / "song.mid"): "Corrected song"},
            }
        assert len(preview.disks) == 2
        song = preview.disks[0].songs[0]
        assert song.source_path == str(source / "Beta" / "song.mid")
        assert song.album_title == "New album"
        assert song.title == "Corrected song"
        assert song.title_source == "Preview edit"
        assert song.conversion_report.notes_changed is False
        assert song.conversion_report.pedals_changed is False
        assert song.conversion_report.after.notes == 1
        assert preview.albums[-1].included is False
        return {"action": "build"}

    result = build_emulator_disk_images(
        source, output, output_ext="img", output_content="midi", disk_layout="folders",
        disk_format=DISK_FORMAT_BY_KEY["ibm.720"], include_song_lists=True, review_callback=review,
    )
    assert len(previews) == 2
    assert result.images_created == 2
    assert result.contents_verified
    assert (source / "Beta" / "song.mid").read_bytes() == original_beta
    session = FloppyImageSession.load(result.output_paths[0])
    try:
        song_entry = next(entry for entry in session.list_entries().entries if entry.path.upper().endswith(".MID"))
        assert read_first_title_from_midi(session.extract_file(song_entry.path)) == "Corrected song"
    finally:
        session.cleanup()
    song_list = Path(result.song_list_path).read_text(encoding="utf-8")
    assert "New album" in song_list
    assert "Corrected song" in song_list
    assert "Gamma" not in song_list


def test_cancel_preview_keeps_existing_output_untouched(tmp_path):
    source = _source(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    original = output / "DSKA0000.img"
    original.write_bytes(b"original output")
    with pytest.raises(FloppyOperationCancelled):
        build_emulator_disk_images(
            source, output, output_ext="img", output_content="midi", review_callback=lambda _preview: None,
            overwrite_existing=True,
        )
    assert original.read_bytes() == b"original output"
    assert list(output.iterdir()) == [original]


def _preview():
    songs = (
        _PreparedSong("/source/Alpha/a.mid", "00A.MID", "/temp/a.mid", "A", album_title="Alpha"),
        _PreparedSong("/source/Beta/b.mid", "01B.MID", "/temp/b.mid", "B", album_title="Beta"),
    )
    return EmulatorBuildPreview(
        "/source", "/output",
        (EmulatorDiskPreview("/output/DSKA0001.img", 600000, songs),),
        (EmulatorAlbumPreview("/source/Alpha", "Alpha", 1, True, "Folder name"),
         EmulatorAlbumPreview("/source/Beta", "Beta", 1, True, "Folder name")),
        (), {}, {}, "midi", "folders",
    )


def test_preview_requires_repacking_after_title_order_or_exclusion_edits():
    app = QApplication.instance() or QApplication([])
    dialog = EmulatorPreviewDialog(_preview())
    try:
        assert dialog.build_button.isEnabled()
        dialog.songs_table.item(0, 3).setText("Edited A")
        assert not dialog.build_button.isEnabled()
        dialog.albums_table.setCurrentCell(1, 1)
        dialog.up_button.click()
        assert dialog.albums_table.item(0, 1).text() == "Beta"
        dialog.albums_table.item(1, 0).setCheckState(Qt.Unchecked)
        dialog.albums_table.item(0, 1).setText("New Beta")
        dialog.update_button.click()
        assert dialog.result() == QDialog.Accepted
        assert dialog.decision == {
            "action": "revise", "included_folders": ["/source/Beta"],
            "album_titles": {"/source/Beta": "New Beta"},
            "title_overrides": {"/source/Alpha/a.mid": "Edited A"},
        }
    finally:
        dialog.close()


@pytest.mark.parametrize("edit_song", (False, True))
def test_album_selection_revision_preserves_unchanged_and_edited_song_spaces(edit_song):
    app = QApplication.instance() or QApplication([])
    preview = _preview()
    disk, = preview.disks
    spaced_title = "  Original    Song"
    preview = replace(preview, disks=(replace(disk, songs=(
        replace(disk.songs[0], title=spaced_title), disk.songs[1],
    )),))
    dialog = EmulatorPreviewDialog(preview)
    try:
        assert dialog.songs_table.item(0, 3).text() == spaced_title
        dialog.albums_table.setCurrentCell(1, 1)
        dialog.up_button.click()
        dialog.albums_table.item(1, 0).setCheckState(Qt.Unchecked)
        edited_title = "  Edited    Song  "
        if edit_song:
            dialog.songs_table.item(1, 3).setText(edited_title)
        dialog.update_button.click()
        assert dialog.result() == QDialog.Accepted
        assert dialog.decision["included_folders"] == ["/source/Beta"]
        assert dialog.decision["title_overrides"] == (
            {"/source/Beta/b.mid": edited_title} if edit_song else {}
        )
    finally:
        dialog.close()
        app.processEvents()


@pytest.mark.parametrize("title", ("", "   ", "\t  "))
def test_preview_rejects_whitespace_only_song_edits(monkeypatch, title):
    app = QApplication.instance() or QApplication([])
    notices = []
    monkeypatch.setattr(emulator_preview_dialog.QMessageBox, "warning", lambda *_args: notices.append(_args[2]))
    dialog = EmulatorPreviewDialog(_preview())
    try:
        dialog.songs_table.item(0, 3).setText(title)
        dialog.update_button.click()
        assert dialog.decision is None
        assert dialog.result() != QDialog.Accepted
        assert len(notices) == 1
    finally:
        dialog.close()
        app.processEvents()


@pytest.mark.qt_gc
def test_worker_preview_handshake_passes_decision_and_honors_cancellation():
    worker = EmulatorImageBuildWorker(
        "source", "output", prefix="DSKA", starting_number=1, safety_margin_bytes=0,
        album_title="", disk_format=DISK_FORMAT_BY_KEY["ibm.720"], output_ext="img",
    )
    worker.previewRequested.connect(lambda _preview: worker.resolve_preview_request({"action": "build"}))
    assert worker._request_preview(_preview()) == {"action": "build"}
    worker.cancel()
    with pytest.raises(FloppyOperationCancelled):
        worker._request_preview(_preview())


@pytest.mark.parametrize("font_size", [9, 14])
def test_live_preview_keeps_user_geometry_during_resizing_tabs_and_edits(window, monkeypatch, font_size):
    app = QApplication.instance()
    original_font = QFont(app.font())
    app.setFont(QFont(original_font.family(), font_size))
    decisions = []
    window.emulatorImageWorker = SimpleNamespace(resolve_preview_request=decisions.append)
    window.emulatorImageProgressDialog = None
    execute = window._exec_child_dialog
    failures = []

    def inspect(dialog, **kwargs):
        def resize_and_edit():
            try:
                assert len(dialog.findChildren(QDialogButtonBox)) == 1
                tabs = dialog.findChild(QTabWidget)
                minimum = dialog.minimumSizeHint()
                for width, height in ((1180, 800), (700, 500), (960, 680)):
                    size = max(width, minimum.width()), max(height, minimum.height())
                    dialog.resize(*size)
                    dialog.move(20, 30)
                    QTest.qWait(120)
                    assert dialog.size().toTuple() == size
                    geometry = dialog.geometry()
                    for index in (1, 2, 0):
                        tabs.setCurrentIndex(index)
                        QTest.qWait(60)
                        assert dialog.geometry() == geometry
                        assert dialog.rect().contains(dialog.buttons.geometry())
                    dialog.albums_table.item(0, 1).setText(f"Edited album {width}")
                    QTest.qWait(60)
                    assert dialog.geometry() == geometry
                    assert dialog.update_button.isEnabled()
                    assert not dialog.build_button.isEnabled()
            except BaseException as exc:
                failures.append(exc)
            finally:
                dialog.reject()

        QTimer.singleShot(150, resize_and_edit)
        return execute(dialog, **kwargs)

    monkeypatch.setattr(window, "_exec_child_dialog", inspect)
    try:
        window._on_emulator_preview_requested(_preview())
    finally:
        app.setFont(original_font)
    if failures:
        raise failures[0]
    assert decisions == [None]
    app.processEvents()
