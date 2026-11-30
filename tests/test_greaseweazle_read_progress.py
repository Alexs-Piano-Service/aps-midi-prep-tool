"""The physical disk map preserves track evidence and its reserved layout."""

import math

import pytest
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication, QWidget

from aps_midi_prep_tool_app.greaseweazle_read_progress import GreaseweazleReadStages


def _widget(*, cylinders=80, heads=2, sectors=9, raw=False, point_size=12, dark=False,
            sectors_per_cylinder=()):
    parent = QWidget()
    font = QFont(parent.font())
    font.setPointSize(point_size)
    parent.setFont(font)
    if dark:
        palette = parent.palette()
        palette.setColor(QPalette.Window, QColor("#242424"))
        palette.setColor(QPalette.WindowText, QColor("#eeeeee"))
        palette.setColor(QPalette.Highlight, QColor("#77b6f8"))
        parent.setPalette(palette)
    geometry = {"cylinders": cylinders, "heads": heads, "sectors_per_track": sectors,
                "total_tracks": cylinders * heads, "raw_capture": raw,
                "sectors_per_cylinder": sectors_per_cylinder}
    widget = GreaseweazleReadStages(parent, lambda text: text, 576, geometry)
    widget.setFixedWidth(576)
    parent.resize(576, widget.height())
    parent.show()
    QApplication.processEvents()
    return parent, widget


def _report(widget, cylinder, head, found, total, *, completed=1, **extra):
    widget.update_capture({"completed_tracks": completed,
                           "track": {"cylinder": cylinder, "head": head,
                                     "found": found, "total": total, **extra}})


def _face_image(widget, head=0):
    x = round(widget._face_centers()[head] - widget._disk_diameter / 2)
    return widget.grab(QRect(x, widget._top_padding,
                            widget._disk_diameter, widget._disk_diameter)).toImage()


@pytest.mark.parametrize("sectors", [9, 18])
def test_each_surface_fills_only_its_reported_physical_track(sectors):
    parent, widget = _widget(cylinders=8, sectors=sectors)
    left_before, right_before = _face_image(widget), _face_image(widget, 1)
    _report(widget, 0, 1, sectors, sectors)
    assert _face_image(widget) == left_before
    assert _face_image(widget, 1) != right_before
    # The hub and unreported inner tracks do not fill with the outer track.
    middle = widget._disk_diameter // 4
    unchanged = QRect(middle, middle, middle * 2, middle * 2)
    assert _face_image(widget, 1).copy(unchanged) == right_before.copy(unchanged)
    assert f"{sectors} of {16 * sectors} sectors recovered" in widget.accessibleDescription()


def test_retry_replaces_track_evidence_without_accumulating_sector_counts():
    parent, widget = _widget()
    _report(widget, 12, 1, 4, 9)
    _report(widget, 12, 1, 7, 9)
    assert len(widget.tracks) == 1
    assert "7 of 1440 sectors recovered" in widget.accessibleDescription()
    _report(widget, 12, 1, 9, 9)
    assert widget.tracks[(12, 1)]["found"] == 9
    assert "9 of 1440 sectors recovered" in widget.accessibleDescription()


@pytest.mark.parametrize("dark", [False, True])
def test_partial_tracks_mark_the_entire_ring_without_claiming_sector_ids(dark):
    parent, widget = _widget(cylinders=4, dark=dark)
    before = _face_image(widget)
    _report(widget, 0, 0, 1, 9)
    partial = _face_image(widget)
    half = partial.height() // 2
    assert partial.copy(0, 0, partial.width(), half) != before.copy(0, 0, before.width(), half)
    assert partial.copy(0, half, partial.width(), half) != before.copy(0, half, before.width(), half)
    _report(widget, 0, 0, 9, 9)
    assert _face_image(widget) != partial
    assert "9 of 72 sectors recovered" in widget.accessibleDescription()


def test_raw_capture_is_distinct_from_decoding_and_failed_capture():
    parent, widget = _widget(cylinders=4, raw=True)
    _report(widget, 0, 0, None, None)
    captured = _face_image(widget)
    assert "1 of 8 tracks read" in widget.accessibleDescription()
    assert "sectors recovered" not in widget.accessibleDescription()
    _report(widget, 0, 0, 0, 9, failed=True)
    assert _face_image(widget) != captured
    assert widget.tracks[(0, 0)]["failed"]
    _report(widget, 0, 0, None, None)
    assert _face_image(widget) == captured
    widget.update_capture({"raw_capture": False})
    _report(widget, 0, 0, 9, 9)
    assert _face_image(widget) != captured
    assert "9 of 72 sectors recovered" in widget.accessibleDescription()


def test_unknown_raw_geometry_does_not_invent_sector_boundaries():
    parent, widget = _widget(cylinders=4, sectors=0, raw=True)
    no_sector_grid = _face_image(widget)
    widget.update_capture({"sectors_per_track": 9})
    assert _face_image(widget) != no_sector_grid
    assert "sectors recovered" not in widget.accessibleDescription()


def test_unknown_geometry_has_no_fabricated_track_total_or_side_labels():
    parent, widget = _widget(cylinders=0, heads=0, sectors=0, raw=True)
    assert widget.toolTip() == ""
    assert "tracks read" not in widget.accessibleDescription()
    assert not any(label.isVisible() for label in widget.side_labels)
    _face_image(widget)
    before = widget.size()
    widget.update_capture({"cylinders": 82, "heads": 2, "total_tracks": 164})
    assert "0 of 164 tracks read" in widget.accessibleDescription()
    assert widget.size() == before


def _track_sample(widget, image, cylinder, angle):
    radius = widget._disk_diameter / 2 - 2
    inner = radius * .24
    track_radius = radius - (cylinder + .5) * (radius - inner) / widget.cylinders
    angle = math.radians(angle - 90)
    x = round(widget._disk_diameter / 2 + math.cos(angle) * track_radius)
    y = round(widget._disk_diameter / 2 + math.sin(angle) * track_radius)
    return image.copy(x - 1, y - 1, 3, 3)


def test_macintosh_sector_spokes_follow_each_recording_zone():
    parent, widget = _widget(sectors=0)
    before = _face_image(widget)
    widget.update_capture({"sectors_per_cylinder": (12,) * 16 + (11,) * 16 +
                           (10,) * 16 + (9,) * 16 + (8,) * 16})
    zoned = _face_image(widget)
    for cylinder, count in ((8, 12), (24, 11), (40, 10), (56, 9), (72, 8)):
        assert _track_sample(widget, zoned, cylinder, 360 / count) != _track_sample(
            widget, before, cylinder, 360 / count)
    # The outer zone's 30-degree division must stop before the eight-sector
    # inner zone; otherwise the map falsely shows 12 sectors on every track.
    assert _track_sample(widget, zoned, 72, 30) == _track_sample(widget, before, 72, 30)
    assert "0 of 1600 sectors recovered" in widget.accessibleDescription()


def test_macintosh_track_counts_retries_and_raw_capture_use_zoned_totals():
    parent, widget = _widget(sectors=0, sectors_per_cylinder=(12,) * 16 + (11,) * 16 +
                            (10,) * 16 + (9,) * 16 + (8,) * 16)
    _report(widget, 0, 0, 10, None)
    assert widget.tracks[(0, 0)]["total"] == 12
    _report(widget, 64, 1, 8, None, completed=2)
    assert widget.tracks[(64, 1)]["total"] == 8
    assert "18 of 1600 sectors recovered" in widget.accessibleDescription()
    _report(widget, 0, 0, 12, None, completed=2)
    assert "20 of 1600 sectors recovered" in widget.toolTip()
    widget.update_capture({"raw_capture": True})
    assert "sectors recovered" not in widget.accessibleDescription()


def test_zoned_geometry_does_not_invent_sectors_for_extra_raw_cylinders():
    parent, widget = _widget(sectors=0, sectors_per_cylinder=(12,) * 16 + (11,) * 16 +
                            (10,) * 16 + (9,) * 16 + (8,) * 16)
    before = widget.size()
    widget.update_capture({"cylinders": 82, "total_tracks": 164})
    assert widget.size() == before
    assert "sectors recovered" not in widget.accessibleDescription()
    _report(widget, 81, 0, None, None)
    assert widget.tracks[(81, 0)]["total"] == 0
    widget.update_capture({"reset": True, "sectors_per_track": 18,
                           "cylinders": 80, "total_tracks": 160})
    assert "0 of 2880 sectors recovered" in widget.accessibleDescription()


@pytest.mark.parametrize("finish", ["stop", "complete"])
def test_finish_preserves_missing_tracks_and_ignores_late_evidence(finish):
    parent, widget = _widget()
    _report(widget, 0, 0, 5, 9)
    before = _face_image(widget)
    getattr(widget, finish)()
    _report(widget, 0, 0, 9, 9)
    _report(widget, 1, 0, 9, 9)
    widget.update_capture({"reset": True})
    assert _face_image(widget) == before
    assert len(widget.tracks) == 1
    assert "5 of 1440 sectors recovered" in widget.accessibleDescription()


@pytest.mark.parametrize("point_size", [9, 12, 16])
def test_layout_is_reserved_across_retries_resets_geometry_and_phase_updates(point_size):
    parent, widget = _widget(point_size=point_size)
    before = widget.size()
    assert all(caption.isHidden() for caption in widget.captions)
    original_positions = [label.geometry() for label in widget.captions]
    for phase in widget.PHASES:
        widget.set_phase(phase)
        _report(widget, 0, 0, 3, 9)
        widget.update_capture({"reset": True, "heads": 2, "cylinders": 82,
                               "total_tracks": 164, "completed_tracks": 0})
        assert not widget.tracks
        assert widget.size() == before
        assert [label.geometry() for label in widget.captions] == original_positions
    for label in widget.side_labels + widget.legend_labels + widget.captions:
        assert widget.rect().contains(label.geometry())
        assert label.heightForWidth(label.width()) <= label.height()
    assert widget.height() < 500


def test_single_surface_retains_size_when_a_raw_capture_reports_second_head():
    parent, widget = _widget(heads=1, raw=True)
    before = widget.size()
    assert not widget.side_labels[1].isVisible()
    widget.update_capture({"heads": 2, "total_tracks": 160})
    _report(widget, 0, 1, None, None)
    assert widget.size() == before
    assert widget.side_labels[1].isVisible()
    assert (0, 1) in widget.tracks
