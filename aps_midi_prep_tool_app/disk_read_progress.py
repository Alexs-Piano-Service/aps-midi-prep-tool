"""Fixed-size, palette-aware progress illustrations for disk acquisition."""

import html
import math

from PySide6.QtCore import QElapsedTimer, QEvent, QPointF, QRectF, Qt, QTimer, QVariantAnimation, Slot
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QLabel, QWidget

from .ui_utils import FixedProgressLabel


class DiskReadStages(QWidget):
    PHASES = ("inspect", "read", "organize")
    TITLES = ("Inspecting Disk", "Reading Disk", "Organizing Files")
    NOTICE_DELAY_MS = 300
    NOTICE_MIN_VISIBLE_MS = 800

    def __init__(self, parent, translate, text_width):
        super().__init__(parent)
        self.active_phase = "inspect"
        self.completed = False
        self.stopped = False
        self.yamaha_protection_detected = False
        self.yamaha_pianosoft_confirmed = False
        self._pianosoft_album = ""
        self._notice_message = ""
        self._pending_notice_message = ""
        self._notice_elapsed = QElapsedTimer()
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.setTimerType(Qt.PreciseTimer)
        self._notice_timer.timeout.connect(self._show_pending_notice)
        self._pulse = 0.0
        self._unit = max(12, self.fontMetrics().lineSpacing())
        self._icon_size = self._unit * 2.8
        self._top_padding = round(self._unit * .75)
        self._caption_top = self._top_padding + round(self._icon_size + self._unit * .7)
        self.captions = []
        for title in self.TITLES:
            label = QLabel(translate(title), self)
            label.setTextFormat(Qt.PlainText)
            label.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
            label.setWordWrap(True)
            self.captions.append(label)
        # Translated captions can use fallback fonts taller than the UI font.
        # Reserve their wrapped height before the progress dialog is frozen.
        caption_width = max(1, text_width // len(self.TITLES) - 8)
        self._caption_height = max(self._unit * 2, *(label.heightForWidth(caption_width) for label in self.captions))
        self.protection_notice = FixedProgressLabel(self, text_width - 8, line_count=2)
        self._possible_notice_text = translate("Possible Yamaha PianoSoft Disk")
        self._confirmed_notice_text = translate("Yamaha PianoSoft Disk")
        self._album_notice_template = translate("Yamaha PianoSoft Disk: {album}")
        self.protection_notice.setTextFormat(Qt.PlainText)
        self.protection_notice.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.protection_notice.setWordWrap(True)
        self.protection_notice.hide()
        self._notice_top = self._caption_top + self._caption_height + round(self._unit * .5)
        self.protection_notice.setText(self._possible_notice_text + "\nM")
        notice_height = max(self._unit * 2, self.protection_notice.heightForWidth(text_width - 8))
        self.protection_notice.setText(self._confirmed_notice_text + "\nM")
        notice_height = max(notice_height, self.protection_notice.heightForWidth(text_width - 8))
        # An album can use a different script from the interface language.
        # Reserve two lines of taller fallback fonts before freezing geometry.
        fallback_sample = "日本語 한국어 العربية हिन्दी 𝄞"
        self.protection_notice.setText(fallback_sample + "\n" + fallback_sample)
        notice_height = max(notice_height, self.protection_notice.heightForWidth(text_width - 8))
        self.protection_notice.setText(self._possible_notice_text)
        self.protection_notice.setFixedHeight(notice_height)
        # Reserve the result before the dialog is frozen, so a detection never
        # moves its progress bar or Cancel button, including in translations.
        self.setFixedHeight(self._notice_top + notice_height)
        self.animation = QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(2600)
        self.animation.setLoopCount(-1)
        self.animation.valueChanged.connect(self._animate)
        self._update_accessibility()

    def _animate(self, value):
        self._pulse = (1 - math.cos(float(value) * 2 * math.pi)) / 2
        self.update()

    @Slot()
    def note_yamaha_protection(self):
        if self.stopped or self.yamaha_protection_detected:
            return
        self.yamaha_protection_detected = True
        if not self.yamaha_pianosoft_confirmed:
            self._queue_notice(self._possible_notice_text)

    @Slot(str)
    def confirm_yamaha_pianosoft(self, album=""):
        if self.stopped:
            return
        self.yamaha_pianosoft_confirmed = True
        if album.strip():
            self._pianosoft_album = album.strip()
        message = (self._album_notice_template.format(album=self._pianosoft_album)
                   if self._pianosoft_album else self._confirmed_notice_text)
        self._queue_notice(message)

    def _queue_notice(self, message):
        # Keep only the latest evidence: a quick inspection can jump straight
        # to the album instead of flashing through two intermediate labels.
        self._pending_notice_message = message
        if message != self._notice_message and not self._notice_timer.isActive() and self.isVisible():
            delay = self.NOTICE_DELAY_MS
            if self._notice_elapsed.isValid():
                delay = max(delay, self.NOTICE_MIN_VISIBLE_MS - self._notice_elapsed.elapsed())
            self._notice_timer.start(delay)

    @Slot()
    def _show_pending_notice(self):
        if self.stopped or not self.isVisible():
            return
        if self._pending_notice_message == self._notice_message:
            return
        self._notice_message = self._pending_notice_message
        self._format_notice()
        self.protection_notice.setToolTip("<qt>" + html.escape(self._notice_message) + "</qt>")
        self.protection_notice.setAccessibleDescription(self._notice_message)
        self.protection_notice.show()
        self._notice_elapsed.start()
        self._update_accessibility()
        self.update()

    def _format_notice(self):
        self.protection_notice.setText(self.protection_notice.elided_message(self._notice_message))

    @Slot(str)
    def set_phase(self, phase):
        if self.completed or self.stopped or phase not in self.PHASES:
            return
        # A counter reset or a late event cannot unfinish a completed phase.
        if self.PHASES.index(phase) < self.PHASES.index(self.active_phase):
            return
        self.active_phase = phase
        self._update_accessibility()
        self.update()

    @Slot()
    def complete(self):
        if self.stopped:
            return
        self.completed = True
        self.active_phase = "organize"
        self.animation.stop()
        self._update_accessibility()
        self.update()

    @Slot()
    def stop(self):
        self.stopped = True
        self._notice_timer.stop()
        self.animation.stop()
        self._pulse = 0.0
        self.update()

    def _update_accessibility(self):
        # The captions stay readable regardless of animation or color vision.
        current = self.PHASES.index(self.active_phase)
        for index, label in enumerate(self.captions):
            label.setEnabled(self.completed or index <= current)
        self.setAccessibleName(" · ".join(label.text() for label in self.captions))
        description = self.captions[current].text()
        if self._notice_message:
            description += ". " + self._notice_message
        self.setAccessibleDescription(description)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.completed and not self.stopped:
            self.animation.start()
        if not self.stopped and self._pending_notice_message:
            self._queue_notice(self._pending_notice_message)

    def hideEvent(self, event):
        self.animation.stop()
        self._notice_timer.stop()
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Close and getattr(watched, "_aps_read_result_pending", False):
            # The hardware worker has handed off its result. Closing here
            # cannot cancel the local table update already being applied.
            event.ignore()
            return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cell = self.width() / 3
        top = self._caption_top
        for index, label in enumerate(self.captions):
            left = round(index * cell + 4)
            right = round((index + 1) * cell - 4)
            label.setGeometry(left, top, right - left, self._caption_height)
        self.protection_notice.setGeometry(4, self._notice_top, self.width() - 8,
                                          self.height() - self._notice_top)
        # Leave room for glyph bearings/rounding so an elided line does not
        # wrap again when QLabel lays out mixed-direction text.
        self.protection_notice._text_width = max(1, self.protection_notice.width() - 4)
        if self._notice_message:
            self._format_notice()

    @staticmethod
    def _color(color, alpha):
        color = QColor(color)
        color.setAlphaF(alpha)
        return color

    @staticmethod
    def _luminance(color):
        channels = (color.redF(), color.greenF(), color.blueF())
        linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4 for value in channels]
        return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))

    @classmethod
    def _illustration_color(cls, palette):
        # Selection backgrounds can be too pale in light themes or too dim in
        # dark themes to use for thin strokes. Keep their hue, with contrast.
        accent = palette.color(QPalette.Highlight)
        background = cls._luminance(palette.color(QPalette.Window))
        hue, saturation, lightness, alpha = accent.getHslF()
        for _ in range(30):
            foreground = cls._luminance(accent)
            if (max(foreground, background) + .05) / (min(foreground, background) + .05) >= 4.5:
                break
            lightness = max(0.0, min(1.0, lightness + (.035 if background < .18 else -.035)))
            accent.setHslF(hue, saturation, lightness, alpha)
        return accent

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        palette = self.palette()
        accent = self._illustration_color(palette)
        muted = palette.color(QPalette.Disabled, QPalette.WindowText)
        cell = self.width() / 3
        size = self._icon_size
        center_y = self._top_padding + size / 2 + self._unit * .25
        current = self.PHASES.index(self.active_phase)
        for index in range(2):
            color = accent if self.completed or index < current else muted
            painter.setPen(QPen(self._color(color, .35), 1.5))
            painter.drawLine(QPointF(cell * (index + .5) + size * .7, center_y),
                             QPointF(cell * (index + 1.5) - size * .7, center_y))
        for index in range(3):
            done = self.completed or index < current
            active = not self.completed and index == current
            color = accent if done or active else muted
            painter.save()
            painter.translate(cell * (index + .5), center_y)
            painter.scale(size / 48, size / 48)
            painter.setPen(Qt.NoPen)
            if active:
                painter.setBrush(self._color(accent, .06 + .12 * self._pulse))
                painter.drawEllipse(QRectF(-27, -27, 54, 54))
            painter.setBrush(self._color(color, .14 if done or active else .06))
            painter.drawEllipse(QRectF(-23, -23, 46, 46))
            opacity = 1.0 if done else .65 + .35 * self._pulse if active else .55
            painter.setPen(QPen(self._color(color, opacity), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.setBrush(Qt.NoBrush)
            if index == 0:
                painter.drawRoundedRect(QRectF(-12, -13, 21, 24), 2, 2)
                painter.drawRect(QRectF(-7, -13, 11, 7))
                painter.drawLine(QPointF(-7, 4), QPointF(-1, 4))
                painter.drawEllipse(QRectF(0, -1, 12, 12))
                painter.drawLine(QPointF(10, 9), QPointF(15, 14))
            elif index == 1:
                painter.drawRoundedRect(QRectF(-13, -14, 26, 28), 2, 2)
                painter.drawRect(QRectF(-7, -14, 14, 8))
                painter.drawLine(QPointF(0, -1), QPointF(0, 10))
                painter.drawLine(QPointF(-5, 5), QPointF(0, 10))
                painter.drawLine(QPointF(0, 10), QPointF(5, 5))
            else:
                path = QPainterPath(QPointF(-14, -8))
                for x, y in ((-14, -13), (-4, -13), (0, -9), (13, -9), (13, 12), (-14, 12), (-14, -8)):
                    path.lineTo(x, y)
                painter.drawPath(path)
                painter.drawLine(QPointF(-9, -4), QPointF(8, -4))
                painter.drawLine(QPointF(-9, 1), QPointF(8, 1))
                painter.drawLine(QPointF(-9, 6), QPointF(3, 6))
            if done:
                painter.setPen(Qt.NoPen)
                painter.setBrush(accent)
                painter.drawEllipse(QRectF(12, 10, 14, 14))
                check_color = Qt.black if self._luminance(accent) > .18 else Qt.white
                painter.setPen(QPen(check_color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                painter.drawLine(QPointF(15, 17), QPointF(18, 20))
                painter.drawLine(QPointF(18, 20), QPointF(23, 14))
            painter.restore()


class DiskReadProgressLabel(FixedProgressLabel):
    """Keep QProgressDialog's native status label beneath a reserved stage strip."""

    def __init__(self, dialog, text_width, translate, *, greaseweazle_geometry=None):
        super().__init__(dialog, text_width)
        if greaseweazle_geometry is None:
            self.stages = DiskReadStages(self, translate, text_width)
        else:
            from .greaseweazle_read_progress import GreaseweazleReadStages
            self.stages = GreaseweazleReadStages(self, translate, text_width, greaseweazle_geometry)
        strip_height = self.stages.height() + round(self.fontMetrics().lineSpacing() * .25)
        self.setContentsMargins(0, strip_height, 0, 0)
        self.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.setFixedHeight(self.height() + strip_height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.stages.setGeometry(0, 0, self.width(), self.stages.height())
