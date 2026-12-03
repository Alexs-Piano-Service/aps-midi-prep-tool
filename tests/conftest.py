"""Configure Qt fonts and keep widgets within the tests that create them."""

import gc
import os
from pathlib import Path
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform == "win32" and os.environ["QT_QPA_PLATFORM"].split(":", 1)[0] == "offscreen":
    # Windows offscreen Qt uses FreeType, which does not discover system fonts.
    # Without this it measures placeholder boxes instead of real text.
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))

import PySide6
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, qVersion
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication


def pytest_report_header():
    # Keep native-crash reports useful even when pytest cannot finish its XML.
    return (
        f"Qt runtime: PySide6 {PySide6.__version__}, Qt {qVersion()}, "
        f"shiboken6 {shiboken6.__version__}; "
        f"QT_QPA_PLATFORM={os.environ['QT_QPA_PLATFORM']}"
    )


@pytest.fixture(scope="session")
def qt_application():
    # Retain one application throughout the run. Do not explicitly destroy it:
    # PySide owns its shutdown and other session fixtures may still reference it.
    application = QApplication.instance() or QApplication([])
    if sys.platform == "win32" and application.platformName() == "offscreen":
        # FreeType's directory scan omits collections, including Windows' CJK
        # fonts. Register them explicitly for translated layout tests.
        for path in Path(os.environ["QT_QPA_FONTDIR"]).glob("*.ttc"):
            QFontDatabase.addApplicationFont(str(path))
        if "Segoe UI" in QFontDatabase.families():
            font = QFont(application.font())
            font.setFamily("Segoe UI")
            application.setFont(font)
    return application


@pytest.fixture(autouse=True)
def _clean_up_test_widgets(qt_application):
    # Pytest retains fixture values until after teardown. Collect at the next
    # test's setup, once those references and monkeypatch's saved bound methods
    # have been released. Otherwise deleted Qt wrapper cycles can be collected
    # during a later QObject constructor or by a worker thread.
    gc.collect()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    # Broader-scoped fixtures are already initialized. Retaining the wrappers
    # also prevents Python IDs from being reused during this test.
    existing_widgets = set(qt_application.topLevelWidgets())
    yield

    created_widgets = [
        widget for widget in qt_application.topLevelWidgets()
        if widget not in existing_widgets
    ]
    for widget in created_widgets:
        # close() can open discard prompts and does not normally destroy a
        # widget. Hide it and request deletion after its test fixture finishes.
        widget.hide()
        widget.deleteLater()

    # processEvents() alone leaves DeferredDelete queued outside a Qt event
    # loop. Dispatch only deletions here, not timers left behind by a test whose
    # monkeypatches have already been undone.
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
