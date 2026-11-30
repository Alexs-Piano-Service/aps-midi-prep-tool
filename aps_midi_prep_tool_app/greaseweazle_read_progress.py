"""A disk surface map for the physical tracks reported by Greaseweazle."""

import math

from PySide6.QtCore import QPointF, QRectF, Qt, Slot
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QLabel

from .disk_read_progress import DiskReadStages


class GreaseweazleReadStages(DiskReadStages):
    """Keep acquisition evidence visible through inspection and organization.

    Greaseweazle reports sector counts, not the IDs of recovered sectors. A
    partial track therefore shades its entire ring instead of inventing which
    sector wedges succeeded. Repeated reports replace that track's evidence.
    """

    def __init__(self, parent, translate, text_width, geometry):
        self._translate = translate
        self.cylinders = max(0, int(geometry.get("cylinders", 0)))
        self.heads = max(0, min(2, int(geometry.get("heads", 0))))
        self.sectors_per_track = max(0, int(geometry.get("sectors_per_track", 0)))
        self.sectors_per_cylinder = tuple(max(0, int(count)) for count in
                                          (geometry.get("sectors_per_cylinder") or ()))
        self.total_tracks = max(0, int(geometry.get("total_tracks", self.cylinders * self.heads)))
        self.completed_tracks = 0
        self.raw_capture = bool(geometry.get("raw_capture", False))
        self.tracks = {}
        self._summary = ""
        super().__init__(parent, translate, text_width)
        for caption in self.captions:
            caption.hide()

        # Reserve two face widths even for a single-sided disk. A raw capture
        # can discover its second head without changing the dialog's geometry.
        self._disk_diameter = max(64, min(round(self._unit * 9), 220,
                                           (text_width - self._unit * 3) // 2))
        self._side_top = self._top_padding + self._disk_diameter + round(self._unit * .25)
        self.side_labels = []
        for number in (1, 2):
            label = QLabel(translate("Side {number}").format(number=number), self)
            label.setTextFormat(Qt.PlainText)
            label.setAlignment(Qt.AlignCenter)
            self.side_labels.append(label)
        self.legend_labels = []
        for title in ("Read sectors", "Partial track", "Raw capture"):
            label = QLabel(translate(title), self)
            label.setTextFormat(Qt.PlainText)
            label.setAlignment(Qt.AlignCenter)
            label.setWordWrap(True)
            self.legend_labels.append(label)
        self._legend_top = self._side_top + round(self._unit * 1.6)
        self._legend_swatch_size = round(self._unit * .7)
        self._legend_label_offset = round(self._unit * 1.15)
        self._legend_item_gap = round(self._unit * 1.4)
        self._legend_height = max(self._unit * 2,
                                  *(label.heightForWidth(width) for label, width in
                                    zip(self.legend_labels, self._legend_label_widths(text_width))))
        self._caption_top = self._legend_top + self._legend_height + round(self._unit * .5)
        self._notice_top = self._caption_top
        self.setFixedHeight(self._notice_top + self.protection_notice.height())
        self._update_summary()

    @Slot(object)
    def update_capture(self, payload):
        if self.stopped or self.completed or not isinstance(payload, dict):
            return
        if payload.get("reset"):
            self.tracks.clear()
            self.completed_tracks = 0
        for name in ("cylinders", "heads", "sectors_per_track", "total_tracks"):
            if name in payload:
                value = int(payload[name])
                setattr(self, name, max(0, value))
        if "sectors_per_cylinder" in payload or "sectors_per_track" in payload:
            self.sectors_per_cylinder = tuple(max(0, int(count)) for count in
                                              (payload.get("sectors_per_cylinder") or ()))
        self.heads = min(2, self.heads)
        self.raw_capture = bool(payload.get("raw_capture", self.raw_capture))
        self.completed_tracks = min(self.total_tracks, max(0, int(
            payload.get("completed_tracks", self.completed_tracks))))
        track = payload.get("track")
        if isinstance(track, dict):
            cylinder, head = int(track["cylinder"]), int(track["head"])
            if 0 <= cylinder < self.cylinders and 0 <= head < self.heads:
                found = max(0, int(track.get("found") or 0))
                total = max(0, int(track.get("total") or self._sectors_for_cylinder(cylinder)))
                self.tracks[(cylinder, head)] = {
                    "found": min(found, total) if total else found,
                    "total": total,
                    "raw": self.raw_capture,
                    "failed": bool(track.get("failed", False)),
                }
        self._update_summary()
        self._position_surface_labels()
        self.update()

    def _sectors_for_cylinder(self, cylinder):
        if self.sectors_per_cylinder:
            return self.sectors_per_cylinder[cylinder] if cylinder < len(self.sectors_per_cylinder) else 0
        return self.sectors_per_track

    def _sector_zones(self):
        """Coalesce adjacent cylinders with the same angular sector grid."""
        start = 0
        for cylinder in range(1, self.cylinders + 1):
            count = self._sectors_for_cylinder(start)
            if cylinder == self.cylinders or self._sectors_for_cylinder(cylinder) != count:
                if count:
                    yield start, cylinder, count
                start = cylinder

    def _expected_sector_total(self):
        if not self.sectors_per_cylinder:
            return self.total_tracks * self.sectors_per_track
        # Extra raw cylinders and partial track selections have no known
        # whole-disk sector total. Do not invent counts for those cylinders.
        if self.total_tracks != self.cylinders * self.heads:
            return 0
        counts = [self._sectors_for_cylinder(cylinder) for cylinder in range(self.cylinders)]
        return sum(counts) * self.heads if counts and all(counts) else 0

    def _update_summary(self):
        self._summary = (self._translate("{completed} of {total} tracks read").format(
            completed=self.completed_tracks, total=self.total_tracks) if self.total_tracks else "")
        expected_sectors = self._expected_sector_total()
        if expected_sectors and not self.raw_capture:
            found = sum(track["found"] for track in self.tracks.values() if not track["raw"])
            self._summary += ". " + self._translate("{found} of {total} sectors recovered").format(
                found=found, total=expected_sectors)
        self.setToolTip(self._summary)
        self._update_accessibility()

    def _update_accessibility(self):
        super()._update_accessibility()
        if self._summary:
            self.setAccessibleDescription(self.accessibleDescription() + ". " + self._summary)

    def _face_centers(self):
        if self.heads <= 1:
            return [self.width() / 2]
        return [self.width() / 2 - self._disk_diameter / 2 - self._unit,
                self.width() / 2 + self._disk_diameter / 2 + self._unit]

    def _legend_label_widths(self, width):
        available = max(1, (width - 2 * self._legend_item_gap) // 3 - self._legend_label_offset)
        return [min(available, label.fontMetrics().boundingRect(label.text()).width() + 2)
                for label in self.legend_labels]

    def _position_surface_labels(self):
        if not hasattr(self, "side_labels"):
            return
        centers = self._face_centers()
        for index, label in enumerate(self.side_labels):
            label.setVisible(index < self.heads)
            if index < len(centers):
                label.setGeometry(round(centers[index] - self._disk_diameter / 2),
                                  self._side_top, self._disk_diameter, round(self._unit * 1.4))
        widths = self._legend_label_widths(self.width())
        total_width = sum(widths) + 3 * self._legend_label_offset + 2 * self._legend_item_gap
        left = round((self.width() - total_width) / 2)
        for label, width in zip(self.legend_labels, widths):
            label.setGeometry(left + self._legend_label_offset, self._legend_top, width, self._legend_height)
            left += self._legend_label_offset + width + self._legend_item_gap

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_surface_labels()

    def showEvent(self, event):
        super().showEvent(event)
        # The map changes with captured tracks, not with the standard dialog's
        # pulsing icons. Keep its protection-notice timer without idle redraws.
        self.animation.stop()

    @staticmethod
    def _ring(center, outer, inner):
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        path.addEllipse(center, outer, outer)
        path.addEllipse(center, inner, inner)
        return path

    def _surface_colors(self):
        palette = self.palette()
        accent = self._illustration_color(palette)
        dark = self._luminance(palette.color(QPalette.Window)) < .18
        partial = QColor("#e9ad42" if dark else "#875400")
        raw = palette.color(QPalette.WindowText)
        return accent, partial, raw

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        palette = self.palette()
        accent, partial, raw = self._surface_colors()
        background = palette.color(QPalette.Window)
        outline = self._color(palette.color(QPalette.WindowText), .38)
        radius = self._disk_diameter / 2 - 2
        inner_radius = radius * .24
        band_width = (radius - inner_radius) / max(1, self.cylinders)
        center_y = self._top_padding + self._disk_diameter / 2
        for head, center_x in enumerate(self._face_centers()):
            center = QPointF(center_x, center_y)
            surface = self._ring(center, radius, inner_radius)
            painter.setPen(Qt.NoPen)
            painter.setBrush(self._color(palette.color(QPalette.WindowText), .07))
            painter.drawPath(surface)
            for (cylinder, track_head), result in self.tracks.items():
                if track_head != head or cylinder >= self.cylinders:
                    continue
                outer = radius - cylinder * band_width
                ring = self._ring(center, outer, outer - band_width)
                if result["failed"]:
                    painter.setBrush(self._color(partial, .32))
                    painter.drawPath(ring)
                    painter.setBrush(QBrush(partial, Qt.BDiagPattern))
                elif result["raw"]:
                    painter.setBrush(self._color(raw, .46))
                    painter.drawPath(ring)
                    painter.setBrush(QBrush(self._color(background, .65), Qt.Dense6Pattern))
                elif result["total"] and result["found"] >= result["total"]:
                    painter.setBrush(accent)
                else:
                    painter.setBrush(self._color(partial, .32))
                    painter.drawPath(ring)
                    painter.setBrush(QBrush(partial, Qt.BDiagPattern))
                painter.drawPath(ring)

            # Exact radial positions retain one band per cylinder. Thin minor
            # boundaries avoid turning 80 narrow tracks into a heavy mesh.
            painter.setBrush(Qt.NoBrush)
            for cylinder in range(1, self.cylinders):
                track_radius = radius - cylinder * band_width
                painter.setPen(QPen(self._color(background, .55), .2 if cylinder % 10 else .7))
                painter.drawEllipse(center, track_radius, track_radius)
            painter.setPen(QPen(outline, .8))
            for first_cylinder, end_cylinder, sectors in self._sector_zones():
                outer = radius - first_cylinder * band_width
                inner = radius - end_cylinder * band_width
                for sector in range(sectors):
                    angle = sector * 2 * math.pi / sectors - math.pi / 2
                    vector = QPointF(math.cos(angle), math.sin(angle))
                    painter.drawLine(center + vector * inner, center + vector * outer)
                if first_cylinder:
                    painter.drawEllipse(center, outer, outer)
            painter.drawEllipse(center, radius, radius)
            painter.drawEllipse(center, inner_radius, inner_radius)
            painter.setBrush(background)
            painter.drawEllipse(center, inner_radius * .48, inner_radius * .48)

        size = self._legend_swatch_size
        for index, (color, pattern) in enumerate(((accent, Qt.SolidPattern),
                                                  (partial, Qt.BDiagPattern),
                                                  (self._color(raw, .6), Qt.Dense4Pattern))):
            swatch = QRectF(self.legend_labels[index].x() - self._legend_label_offset,
                           self._legend_top + (self._legend_height - size) / 2, size, size)
            painter.setPen(QPen(color, .8))
            painter.setBrush(QBrush(color, pattern))
            painter.drawRoundedRect(swatch, 1, 1)
