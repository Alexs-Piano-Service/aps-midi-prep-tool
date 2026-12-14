"""Configure Qt fonts and keep widgets within the tests that create them."""

import gc
import json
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
from PySide6.QtCore import QCoreApplication, QEvent, QObject, qVersion
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication, QWidget


class _TestTimings:
    def __init__(self, path):
        self.path = Path(path)
        self.files = {}

    def pytest_runtest_logreport(self, report):
        # Pytest 9 reports unittest subtests separately as well as inside the
        # enclosing call. Their durations are already included in that call.
        if hasattr(report, "context"):
            return
        filename = report.nodeid.split("::", 1)[0]
        totals = self.files.setdefault(filename, {"tests": 0, "setup": 0.0, "call": 0.0, "teardown": 0.0})
        totals[report.when] += report.duration
        if report.when == "setup":
            totals["tests"] += 1

    def pytest_sessionfinish(self, session, exitstatus):
        files = [{"path": path, **times} for path, times in self.files.items()]
        files.sort(key=lambda row: -(row["setup"] + row["call"] + row["teardown"]))
        report = {
            "exitstatus": int(exitstatus),
            "totals": {key: sum(row[key] for row in files) for key in ("tests", "setup", "call", "teardown")},
            "files": files,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def pytest_addoption(parser):
    parser.addoption("--timing-report", metavar="PATH", help="Write per-file setup, call and teardown timings as JSON")


def pytest_configure(config):
    config.addinivalue_line("markers", "qt_gc: collect Qt wrapper cycles before and after a test without widget events")
    path = config.getoption("--timing-report")
    if path:
        config.pluginmanager.register(_TestTimings(path), "aps-test-timings")


def pytest_report_header():
    # Keep native-crash reports useful even when pytest cannot finish its XML.
    return (
        f"Qt runtime: PySide6 {PySide6.__version__}, Qt {qVersion()}, "
        f"shiboken6 {shiboken6.__version__}; "
        f"QT_QPA_PLATFORM={os.environ['QT_QPA_PLATFORM']}"
    )


class _WidgetActivity(QObject):
    """Remember widget use even when a test deletes its own native widgets."""

    def __init__(self, application):
        super().__init__(application)
        self.pending = False

    def eventFilter(self, watched, event):
        # QWidget construction sends Create even for hidden widgets. Checking
        # only the surviving top-level windows would miss deleted wrappers
        # whose Python callback cycles still need collection.
        if not self.pending and isinstance(watched, QWidget):
            self.pending = True
        return False


@pytest.fixture(scope="session", autouse=True)
def _isolate_batch_recovery(tmp_path_factory):
    # Failure tests intentionally retain packages. Never mix these with a
    # developer's pending saves, including in child processes.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APS_MIDI_BATCH_RECOVERY_DIR", str(tmp_path_factory.mktemp("batch-recovery")))
        yield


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
    activity = _WidgetActivity(application)
    application._aps_test_widget_activity = activity
    application.installEventFilter(activity)
    yield application
    application.removeEventFilter(activity)


@pytest.fixture(autouse=True)
def _clean_up_test_widgets(qt_application, request):
    # Pytest retains fixture values until after teardown. Collect at the next
    # test's setup, once those references and monkeypatch's saved bound methods
    # have been released. Otherwise deleted Qt wrapper cycles can be collected
    # during a later QObject constructor or by a worker thread.
    activity = qt_application._aps_test_widget_activity
    # A module fixture can queue deletion after the previous per-test teardown.
    # Dispatch it before checking activity so its wrapper cycles are included.
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    force_collection = request.node.get_closest_marker("qt_gc") is not None
    # A broader-scoped widget fixture can release its last reference without
    # sending another event. Its cycle still needs collection at this boundary.
    has_widgets = bool(qt_application.topLevelWidgets())
    if activity.pending or has_widgets or force_collection:
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    # Pure Python tests do not need a full heap traversal. An explicit marker
    # covers QObject-only tests that need this boundary without widget events.
    activity.pending = force_collection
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
