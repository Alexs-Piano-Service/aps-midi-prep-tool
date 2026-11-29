"""Disk reading keeps one geometry through status, range and visibility changes."""

import pytest
from PySide6.QtCore import QAbstractAnimation, QSize, Qt
from PySide6.QtGui import QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QProgressBar, QProgressDialog, QPushButton, QStyleFactory

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.disk_read_progress import DiskReadStages
from test_ui_font_scaling import make_window
from test_save_as_overwrite import window


def _settle_native_placement(dialog):
    if QApplication.platformName() != 'offscreen':
        assert QTest.qWaitForWindowExposed(dialog)
        # Native title-bar margins arrive asynchronously on X11/Windows.
        QTest.qWait(150)


@pytest.fixture
def fast_notice_updates(monkeypatch):
    # Geometry and signal tests need the event-loop handoff, not real-time waits.
    monkeypatch.setattr(DiskReadStages, 'NOTICE_DELAY_MS', 0)
    monkeypatch.setattr(DiskReadStages, 'NOTICE_MIN_VISIBLE_MS', 0)


@pytest.mark.parametrize('style', ['Fusion', 'Windows'])
@pytest.mark.parametrize('language', ['en', 'de', 'ja'])
@pytest.mark.parametrize('point_size,scale', [(9, 'compact'), (12, 'regular'), (16, 'large')])
def test_read_progress_geometry_is_fixed_across_stages(make_window, fast_notice_updates, style, point_size, scale, language):
    if style not in QStyleFactory.keys():
        pytest.skip(f'{style} is unavailable')
    parent = make_window(point_size, density=scale, language=language)
    QApplication.setStyle(style)
    dialog = QProgressDialog('Reading floppy...', 'Cancel', 0, 0, parent)
    parent._prepare_disk_read_progress_dialog(dialog)
    parent._show_centered_progress_dialog(dialog)
    _settle_native_placement(dialog)
    original = dialog.geometry()
    label = dialog._aps_stable_progress_label
    bar = dialog.findChild(QProgressBar)
    button = dialog.findChild(QPushButton)
    assert dialog.minimumSize() == dialog.maximumSize() == original.size()
    assert not dialog.autoClose() and not dialog.autoReset()
    assert label.textFormat() == Qt.PlainText
    assert label.alignment() & Qt.AlignLeft
    assert label.geometry().bottom() < bar.geometry().top()
    assert bar.geometry().bottom() < button.geometry().top()
    assert button.width() >= button.fontMetrics().horizontalAdvance(button.text())
    assert dialog.size().width() <= dialog.screen().availableGeometry().width()
    stages = dialog._aps_disk_read_stages
    assert stages.geometry().bottom() < label.contentsRect().top()
    for title, caption in zip(stages.TITLES, stages.captions):
        assert caption.text() == main_window.translate_text(title, language)
        required = caption.fontMetrics().boundingRect(caption.rect(), Qt.TextWordWrap, caption.text())
        assert required.height() <= caption.height()
        assert required.width() <= caption.width()

    notice = stages.protection_notice
    assert not stages.yamaha_protection_detected and not notice.isVisible()
    assert not stages.yamaha_pianosoft_confirmed
    assert notice.text() == main_window.translate_text('Possible Yamaha PianoSoft Disk', language)
    stages.note_yamaha_protection()
    QApplication.processEvents()
    assert stages.yamaha_protection_detected and notice.isVisible()
    assert stages.active_phase == 'inspect'
    assert dialog.geometry() == original
    assert notice.text() in stages.accessibleDescription()
    assert notice.heightForWidth(notice.width()) <= notice.height()
    assert all(caption.geometry().bottom() < notice.geometry().top() for caption in stages.captions)
    assert stages.rect().contains(notice.geometry())

    stages.confirm_yamaha_pianosoft()
    QApplication.processEvents()
    confirmed_text = main_window.translate_text('Yamaha PianoSoft Disk', language)
    assert stages.yamaha_pianosoft_confirmed and notice.isVisible()
    assert notice.text() == confirmed_text
    assert notice.text() in stages.accessibleDescription()
    assert notice.heightForWidth(notice.width()) <= notice.height()
    assert dialog.geometry() == original
    assert stages.active_phase == 'inspect'
    stages.note_yamaha_protection()
    assert notice.text() == confirmed_text

    album = ' / '.join(['Piano <Live> & 𝄞'] * 30)
    album_text = main_window.translate_text('Yamaha PianoSoft Disk: {album}', language).format(album=album)
    stages.confirm_yamaha_pianosoft(album)
    QApplication.processEvents()
    assert album_text in stages.accessibleDescription()
    assert notice.textFormat() == Qt.PlainText
    assert notice.heightForWidth(notice.width()) <= notice.height()
    assert dialog.geometry() == original
    tooltip = QTextDocument()
    tooltip.setHtml(notice.toolTip())
    assert tooltip.toPlainText() == album_text
    displayed_album = notice.text()
    stages.confirm_yamaha_pianosoft('')
    stages.note_yamaha_protection()
    assert notice.text() == displayed_album
    assert album_text in stages.accessibleDescription()

    for step, total, message in [
        (0, 100, 'Reading floppy image: 32 KB of 720 KB...'),
        (50, 100, 'Reading floppy...\n' + 'A long device description / ' * 60),
        (100, 100, 'Finishing capture...'),
        (0, 4, 'Converting raw SCP capture...'),
        (0, 0, 'Opening floppy contents...'),
        (0, 0, 'Cancelling...\nWaiting for the floppy drive to stop.'),
    ]:
        parent._apply_stage_progress(dialog, step, total, message)
        QApplication.processEvents()
        assert dialog.isVisible()
        assert dialog.geometry() == original
        assert len(label.text().splitlines()) <= 4
        assert all(label.fontMetrics().horizontalAdvance(line) <= label.width() for line in label.text().splitlines())
        assert label.geometry().bottom() < bar.geometry().top()
        assert bar.geometry().bottom() < button.geometry().top()
        assert notice.isVisible()
        assert notice.text() == displayed_album

    full_message = '<b>literal filename</b> & ' + 'long-name-𝄞🎹-' * 100
    parent._set_progress_dialog_message(dialog, full_message)
    tooltip = QTextDocument()
    tooltip.setHtml(label.toolTip())
    assert tooltip.toPlainText() == full_message
    assert label.accessibleDescription() == full_message
    assert '\u2026' in label.text()
    dialog.hide()
    parent._set_progress_dialog_message(dialog, 'Reading floppy...')
    parent._show_centered_progress_dialog(dialog)
    assert dialog.geometry() == original
    assert notice.isVisible()
    assert notice.text() == displayed_album
    dialog.resize(QSize(100, 100))
    assert dialog.geometry() == original
    dialog.close()


@pytest.mark.parametrize('point_size', [9, 14])
@pytest.mark.parametrize('album', [
    'ピアノの美しい旋律' * 25,
    ' / '.join(['موسيقى البيانو الجميلة'] * 25),
], ids=['japanese_album', 'arabic_album'])
def test_multilingual_album_fallback_fonts_fit_fixed_notice(make_window, fast_notice_updates, point_size, album):
    parent = make_window(point_size, language='en')
    dialog = QProgressDialog('Reading floppy...', 'Cancel', 0, 100, parent)
    parent._prepare_disk_read_progress_dialog(dialog)
    parent._show_centered_progress_dialog(dialog)
    _settle_native_placement(dialog)
    original = dialog.geometry()
    stages = dialog._aps_disk_read_stages
    try:
        stages.confirm_yamaha_pianosoft(album)
        QApplication.processEvents()
        notice = stages.protection_notice
        assert notice.isVisible()
        assert len(notice.text().splitlines()) == 2
        assert notice.heightForWidth(notice.width()) <= notice.height()
        assert stages.rect().contains(notice.geometry())
        assert dialog.geometry() == original
        full_text = f'Yamaha PianoSoft Disk: {album}'
        assert full_text in stages.accessibleDescription()
        tooltip = QTextDocument()
        tooltip.setHtml(notice.toolTip())
        assert tooltip.toPlainText() == full_text
    finally:
        dialog.close()


@pytest.mark.parametrize('operation', ['load', 'recover', 'capture'])
def test_disk_read_entrypoints_use_fixed_progress_and_keep_cancel_wired(window, tmp_path, monkeypatch, fast_notice_updates, operation):
    worker_type, worker_attr, dialog_attr = {
        'load': (main_window.DiskSessionLoadWorker, 'diskLoadWorker', 'diskLoadProgressDialog'),
        'recover': (main_window.DiskSessionRecoveryWorker, 'diskRecoveryWorker', 'diskRecoveryProgressDialog'),
        'capture': (main_window.DiskImageCaptureWorker, 'diskImageCaptureWorker', 'diskImageCaptureProgressDialog'),
    }[operation]
    monkeypatch.setattr(worker_type, 'start', lambda _worker: None)
    monkeypatch.setattr(window, '_set_disk_load_busy', lambda _busy: None)
    if operation == 'load':
        window._start_disk_load_worker(
            load_kind='floppy_usb', source='A:', progress_title='Reading floppy', progress_total=100,
            initial_message='Reading floppy...', final_message='Opening floppy contents...', failure_title='Read failed',
        )
    elif operation == 'recover':
        window._start_disk_recovery_worker({'load_kind': 'floppy_usb', 'source': 'A:'})
    else:
        window._start_floppy_image_capture_worker('floppy_usb', 'A:', str(tmp_path / 'disk.img'))
    worker, dialog = getattr(window, worker_attr), getattr(window, dialog_attr)
    _settle_native_placement(dialog)
    original = dialog.geometry()
    assert dialog.minimumSize() == dialog.maximumSize()
    stages = dialog._aps_disk_read_stages
    assert not stages.yamaha_protection_detected
    worker.yamahaProtectionDetected.emit()
    QApplication.processEvents()
    assert stages.yamaha_protection_detected and stages.protection_notice.isVisible()
    assert stages.active_phase == 'inspect'
    assert dialog.geometry() == original
    worker.yamahaPianoSoftConfirmed.emit('')
    QApplication.processEvents()
    assert stages.yamaha_pianosoft_confirmed
    assert stages.protection_notice.text() == window._lt('Yamaha PianoSoft Disk')
    assert dialog.geometry() == original
    worker.readPhaseChanged.emit('read')
    assert stages.active_phase == 'read'
    assert stages.protection_notice.isVisible()
    worker.progressChanged.emit(70, 100, 'Reading floppy...\n' + 'Read diagnostics ' * 30)
    assert dialog.geometry() == original
    dialog.findChild(QPushButton).click()
    QApplication.processEvents()
    assert worker._cancel_requested()
    assert stages.stopped and not stages.completed
    assert stages.animation.state() == QAbstractAnimation.Stopped
    assert dialog.geometry() == original
    assert stages.yamaha_protection_detected
    assert stages.yamaha_pianosoft_confirmed


def test_read_stage_animation_tracks_work_not_percentage(window, fast_notice_updates):
    from aps_midi_prep_tool_app.disk_session_worker import DiskSessionLoadWorker

    dialog = QProgressDialog('Reading floppy...', 'Cancel', 0, 100, window)
    window._prepare_disk_read_progress_dialog(dialog)
    worker = DiskSessionLoadWorker('floppy_usb', 'A:')
    window._connect_disk_read_stages(dialog, worker, worker.sessionLoaded)
    window._show_centered_progress_dialog(dialog)
    _settle_native_placement(dialog)
    stages = dialog._aps_disk_read_stages
    original = dialog.geometry()
    assert stages.active_phase == 'inspect'
    assert stages.animation.state() == QAbstractAnimation.Running
    assert not stages.yamaha_protection_detected
    worker.yamahaPianoSoftConfirmed.emit('')
    QApplication.processEvents()
    assert stages.yamaha_pianosoft_confirmed
    assert stages.protection_notice.isVisible()
    confirmed_text = window._lt('Yamaha PianoSoft Disk')
    assert stages.protection_notice.text() == confirmed_text
    assert confirmed_text in stages.accessibleDescription()
    worker.readPhaseChanged.emit('read')
    worker.yamahaPianoSoftConfirmed.emit('Autumn Favorites')
    QApplication.processEvents()
    confirmed_text = window._lt('Yamaha PianoSoft Disk: {album}').format(album='Autumn Favorites')
    assert stages.protection_notice.text() == confirmed_text
    worker.yamahaPianoSoftConfirmed.emit('')
    worker.yamahaProtectionDetected.emit()  # Later uncertainty cannot erase catalog evidence.
    QApplication.processEvents()
    assert stages.protection_notice.text() == confirmed_text
    stages.animation.setCurrentTime(0)
    dim = stages.grab().toImage()
    stages.animation.setCurrentTime(1300)
    bright = stages.grab().toImage()
    assert bright != dim
    # The completed inspection graphic stays lit while the read graphic pulses.
    assert bright.copy(0, 0, bright.width() // 3, bright.height()) == dim.copy(0, 0, dim.width() // 3, dim.height())
    window._apply_stage_progress(dialog, 100, 100, 'Read completed; decoding capture...')
    window._apply_stage_progress(dialog, 0, 0, 'Preparing files...')
    assert stages.active_phase == 'read' and not stages.completed
    worker.readPhaseChanged.emit('organize')
    worker.readPhaseChanged.emit('read')  # A queued older event cannot regress the strip.
    assert stages.active_phase == 'organize'
    assert stages.protection_notice.isVisible()
    assert stages.protection_notice.text() == confirmed_text
    assert stages.protection_notice.text() in stages.accessibleDescription()
    dialog.hide()
    assert stages.animation.state() == QAbstractAnimation.Stopped
    dialog.show()
    assert stages.animation.state() == QAbstractAnimation.Running
    worker.sessionLoaded.emit(object(), object())
    assert stages.completed
    assert stages.animation.state() == QAbstractAnimation.Stopped
    assert stages.protection_notice.isVisible()
    assert stages.yamaha_pianosoft_confirmed
    assert stages.protection_notice.text() == confirmed_text
    worker.readPhaseChanged.emit('inspect')
    assert stages.active_phase == 'organize'
    assert dialog.geometry() == original
    dialog.close()


def test_pianosoft_notices_coalesce_and_keep_visible_text_readable(window):
    dialog = QProgressDialog('Reading floppy...', 'Cancel', 0, 100, window)
    window._prepare_disk_read_progress_dialog(dialog)
    dialog.show()
    stages = dialog._aps_disk_read_stages
    notice = stages.protection_notice
    try:
        stages.note_yamaha_protection()
        QTest.qWait(80)
        assert not notice.isVisible()
        stages.confirm_yamaha_pianosoft('')
        stages.set_phase('read')
        assert stages.active_phase == 'read'
        QTest.qWait(80)
        assert not notice.isVisible()
        stages.confirm_yamaha_pianosoft('Autumn Favorites')
        QTest.qWait(DiskReadStages.NOTICE_DELAY_MS)
        first_text = window._lt('Yamaha PianoSoft Disk: {album}').format(album='Autumn Favorites')
        assert notice.isVisible() and notice.text() == first_text

        stages.confirm_yamaha_pianosoft('Intermediate Album')
        QTest.qWait(80)
        stages.confirm_yamaha_pianosoft('Latest Album')
        # An already-visible message remains readable while richer evidence
        # arrives; intermediate titles do not each receive a display interval.
        QTest.qWait(max(0, DiskReadStages.NOTICE_MIN_VISIBLE_MS - stages._notice_elapsed.elapsed() - 100))
        assert notice.text() == first_text
        QTest.qWait(200)
        latest_text = window._lt('Yamaha PianoSoft Disk: {album}').format(album='Latest Album')
        assert notice.text() == latest_text
        assert latest_text in stages.accessibleDescription()
        stages.confirm_yamaha_pianosoft('Still Pending')
        stages.complete()
        assert stages.completed and stages.active_phase == 'organize'
        assert notice.text() == latest_text  # Completion neither waits nor forces a flash.
    finally:
        dialog.close()


@pytest.mark.parametrize('action', ['stop', 'hide'])
def test_pending_pianosoft_notice_timer_stops_with_dialog(window, monkeypatch, action):
    monkeypatch.setattr(DiskReadStages, 'NOTICE_DELAY_MS', 40)
    dialog = QProgressDialog('Reading floppy...', 'Cancel', 0, 100, window)
    window._prepare_disk_read_progress_dialog(dialog)
    dialog.show()
    stages = dialog._aps_disk_read_stages
    try:
        stages.confirm_yamaha_pianosoft('Autumn Favorites')
        assert stages._notice_timer.isActive()
        if action == 'stop':
            stages.stop()
        else:
            dialog.hide()
        assert not stages._notice_timer.isActive()
        QTest.qWait(80)
        assert stages.protection_notice.isHidden()
        if action == 'hide':
            dialog.show()
            QTest.qWait(80)
            assert stages.protection_notice.isVisible()
        else:
            stages.note_yamaha_protection()
            stages.confirm_yamaha_pianosoft('Late Album')
            QTest.qWait(80)
            assert not stages._notice_timer.isActive()
            assert stages.protection_notice.isHidden()
    finally:
        dialog.close()


def test_failed_read_stops_pulsing_without_claiming_completion(window):
    from aps_midi_prep_tool_app.disk_session_worker import DiskSessionLoadWorker

    dialog = QProgressDialog('Reading floppy...', 'Cancel', 0, 100, window)
    window._prepare_disk_read_progress_dialog(dialog)
    worker = DiskSessionLoadWorker('floppy_usb', 'A:')
    window._connect_disk_read_stages(dialog, worker, worker.sessionLoaded)
    dialog.show()
    stages = dialog._aps_disk_read_stages
    worker.readPhaseChanged.emit('read')
    worker.finished.emit()
    dialog.hide()
    dialog.show()
    worker.readPhaseChanged.emit('organize')
    worker.sessionLoaded.emit(object(), object())
    assert stages.active_phase == 'read'
    assert stages.stopped and not stages.completed
    assert stages.animation.state() == QAbstractAnimation.Stopped
    dialog.close()


def test_drive_discovery_has_no_disk_read_stages(window):
    dialog = QProgressDialog('Finding drives...', 'Cancel', 0, 0, window)
    window._prepare_disk_read_progress_dialog(dialog, show_stages=False)
    assert not hasattr(dialog, '_aps_disk_read_stages')
    dialog.close()

