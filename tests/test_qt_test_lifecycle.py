"""Exercise shared Qt font setup and teardown across real pytest boundaries."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest
from PySide6.QtGui import QFontDatabase, QFontMetrics


def test_layout_tests_have_real_fonts(qt_application):
    assert QFontDatabase.families(), "Qt has no fonts; check QT_QPA_FONTDIR before testing layouts"
    metrics = QFontMetrics(qt_application.font())
    assert all(metrics.inFont(char) for char in "Inspecting Disk"), "Qt is measuring missing-glyph boxes"


LIFECYCLE_SUITE = """
import gc
import weakref

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QWidget
from shiboken6 import isValid

retained = []
callbacks = []
deleted_wrapper = None
shared_cleanup_wrapper = None


@pytest.fixture(scope="module", autouse=True)
def explicit_collection_only():
    # Make collection at the test boundary deterministic, independent of the
    # allocation count that would otherwise trigger GC in a later Qt call.
    enabled = gc.isenabled()
    gc.disable()
    yield
    gc.collect()
    if enabled:
        gc.enable()


@pytest.fixture(scope="module")
def shared_widget(qt_application):
    widget = QWidget()
    yield widget
    assert isValid(widget), "module fixture was destroyed by per-test cleanup"
    widget.deleteLater()


def test_01_leave_closed_and_deferred_widgets(qt_application, shared_widget):
    global shared_cleanup_wrapper
    cyclic = QWidget()
    cyclic.cycle = cyclic
    shared_cleanup_wrapper = weakref.ref(cyclic)

    closed = QWidget()
    child = QDialog(closed)
    closed.cycle = child
    child.cycle = closed
    closed.close()

    deferred = QWidget()
    deferred.cycle = deferred
    deferred.deleteLater()
    qt_application.processEvents()
    assert isValid(deferred), "the reproduction must leave DeferredDelete pending"

    # Keep explicit references, so ordinary Python collection cannot make the
    # next test pass without the fixture disposing of these C++ objects.
    retained.extend((closed, child, deferred))
    QTimer.singleShot(0, lambda: callbacks.append("timer escaped its test"))


def test_02_previous_widgets_are_deleted(qt_application, shared_widget):
    assert isValid(shared_widget)
    assert QApplication.instance() is qt_application
    assert isValid(qt_application)
    assert not callbacks, "cleanup dispatched an unrelated timer"
    assert all(not isValid(widget) for widget in retained), "test widgets survived teardown"
    assert shared_cleanup_wrapper() is None, "cleanup retained a deleted Qt wrapper"


def test_03_module_fixture_still_survives(qt_application, shared_widget):
    assert isValid(shared_widget)
    assert QApplication.instance() is qt_application


class PatchedWidget(QWidget):
    def description(self):
        return "original"


@pytest.fixture
def self_cleaning_widget(monkeypatch):
    global deleted_wrapper
    widget = PatchedWidget()
    widget.callbacks = [widget.description]
    deleted_wrapper = weakref.ref(widget)
    yield widget
    # Like dialog_factory, this fixture deletes C++ widgets before monkeypatch
    # restores their instance methods. No top-level widget remains for shared
    # cleanup to find, but Python callback state still contains a wrapper cycle.
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not isValid(widget)


def test_04_patch_widget_with_its_own_teardown(self_cleaning_widget, monkeypatch):
    monkeypatch.setattr(self_cleaning_widget, "description", lambda: "patched")
    assert self_cleaning_widget.description() == "patched"


def test_05_deleted_wrapper_does_not_escape_into_next_test(shared_widget):
    assert isValid(shared_widget)
    assert deleted_wrapper() is None, "deleted Qt wrapper survived teardown"
"""


@pytest.mark.parametrize("with_cleanup", [False, True], ids=["baseline", "shared-cleanup"])
def test_widgets_are_disposed_between_tests_without_destroying_shared_fixtures(tmp_path, with_cleanup):
    suite = tmp_path / "test_lifetime.py"
    suite.write_text(textwrap.dedent(LIFECYCLE_SUITE), encoding="utf-8")
    conftest = tmp_path / "conftest.py"
    if with_cleanup:
        conftest.write_text(Path(__file__).with_name("conftest.py").read_text(encoding="utf-8"), encoding="utf-8")
    else:
        conftest.write_text(textwrap.dedent("""
            import pytest
            from PySide6.QtWidgets import QApplication

            @pytest.fixture(scope="session")
            def qt_application():
                return QApplication.instance() or QApplication([])
        """), encoding="utf-8")

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--confcutdir", str(tmp_path), str(suite)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    output = completed.stdout + completed.stderr
    if with_cleanup:
        assert completed.returncode == 0, output
        assert "5 passed" in output
    else:
        assert completed.returncode == 1, output
        assert "test widgets survived teardown" in output
        assert "deleted Qt wrapper survived teardown" in output
        assert "2 failed, 3 passed" in output
