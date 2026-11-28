"""Dialog placement tolerates native windows disappearing before Qt widgets."""

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QDialog, QFileDialog
from shiboken6 import isValid

from aps_midi_prep_tool_app import ui_utils


def _dialog(dialog_type):
    dialog = dialog_type()
    if isinstance(dialog, QFileDialog):
        dialog.setOption(QFileDialog.DontUseNativeDialog, True)
        dialog.setFileMode(QFileDialog.Directory)
    dialog.resize(360, 180)
    ui_utils.center_dialog_on_parent(dialog, adjust_size=False)
    return dialog


def _dispose(dialog, placement):
    # Also clean up when an assertion fails against the unfixed implementation.
    dialog.removeEventFilter(placement)
    placement.frame_timer.stop()
    dialog.hide()
    dialog.deleteLater()


@pytest.mark.parametrize("dialog_type", [QDialog, QFileDialog])
def test_hide_cleans_up_placement_after_native_window_is_destroyed(dialog_type):
    dialog = _dialog(dialog_type)
    placement = dialog._aps_center_on_show
    try:
        dialog.show()
        assert placement.shown
        original_handle = dialog.windowHandle()
        dialog.destroy()
        assert isValid(dialog)
        assert not isValid(original_handle)

        # The QWidget can receive Hide after its original QWindow has gone.
        placement.eventFilter(dialog, QEvent(QEvent.Hide))

        assert dialog._aps_center_on_show is None
        assert not placement.frame_timer.isActive()
    finally:
        _dispose(dialog, placement)


def test_pending_positioning_stops_after_native_window_is_recreated(monkeypatch):
    dialog = _dialog(QDialog)
    placement = dialog._aps_center_on_show
    try:
        original_handle = dialog.windowHandle()
        dialog.destroy()
        dialog.show()
        assert dialog.isVisible()
        assert not isValid(original_handle)
        assert isValid(dialog.windowHandle())
        assert dialog.windowHandle() is not original_handle
        positions = []
        monkeypatch.setattr(ui_utils, "_position_dialog_on_parent", lambda *args: positions.append(args))
        placement.frame_timer.start(0)

        placement._finish_positioning()

        assert dialog._aps_center_on_show is None
        assert not placement.frame_timer.isActive()
        assert positions == []
    finally:
        _dispose(dialog, placement)


def test_detached_placement_ignores_repeated_cleanup_and_late_timeout(monkeypatch):
    dialog = _dialog(QDialog)
    placement = dialog._aps_center_on_show
    try:
        dialog.show()
        positions = []
        monkeypatch.setattr(ui_utils, "_position_dialog_on_parent", lambda *args: positions.append(args))
        placement.frame_timer.start(0)

        placement._detach()
        placement._detach()
        # A callback already queued before cancellation must not move the dialog.
        placement.frame_timer.timeout.emit()

        assert dialog._aps_center_on_show is None
        assert not placement.frame_timer.isActive()
        assert positions == []
    finally:
        _dispose(dialog, placement)
