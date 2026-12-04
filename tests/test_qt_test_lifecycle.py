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


COLLECTION_TRACKING = """
import gc
import collection_state


@pytest.fixture(scope="session", autouse=True)
def track_explicit_collection():
    enabled = gc.isenabled()
    original = gc.collect
    gc.disable()

    def collect(*args, **kwargs):
        collection_state.calls += 1
        return original(*args, **kwargs)

    gc.collect = collect
    yield
    gc.collect = original
    if enabled:
        gc.enable()
"""


def _run_collection_suite(directory, suites):
    directory.joinpath("collection_state.py").write_text("calls = 0\n", encoding="utf-8")
    cleanup = Path(__file__).with_name("conftest.py").read_text(encoding="utf-8")
    directory.joinpath("conftest.py").write_text(
        cleanup + "\n" + textwrap.dedent(COLLECTION_TRACKING), encoding="utf-8",
    )
    for filename, source in suites.items():
        directory.joinpath(filename).write_text(textwrap.dedent(source), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--confcutdir", str(directory), str(directory)],
        cwd=directory, capture_output=True, text=True, timeout=30,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )


def test_collection_is_scoped_to_widget_activity_and_explicit_qobject_tests(tmp_path):
    completed = _run_collection_suite(tmp_path, {"test_activity.py": """
        import weakref

        import pytest
        from PySide6.QtCore import QObject
        from PySide6.QtWidgets import QWidget
        from shiboken6 import delete

        import collection_state as state


        def test_01_pure_test_needs_no_collection():
            assert state.calls == 0


        def test_02_another_pure_test_needs_no_collection():
            assert state.calls == 0


        def test_03_hidden_widget_deleted_inside_the_test():
            widget = QWidget()
            widget.cycle = widget
            state.widget = weakref.ref(widget)
            delete(widget)
            del widget
            assert state.widget() is not None, "reproduction needs a surviving Python cycle"
            assert state.calls == 0


        def test_04_deleted_wrapper_is_collected_before_a_pure_test():
            assert state.widget() is None
            assert state.calls == 1


        def test_05_collection_does_not_repeat_without_widget_activity():
            assert state.calls == 1


        @pytest.mark.qt_gc
        def test_06_explicit_marker_handles_a_nonwidget_qobject():
            assert state.calls == 2
            obj = QObject()
            obj.cycle = obj
            state.obj = weakref.ref(obj)
            delete(obj)
            del obj
            assert state.obj() is not None


        def test_07_marked_qobject_cycle_is_collected_at_the_next_boundary():
            assert state.obj() is None
            assert state.calls == 3


        def test_08_subsequent_pure_tests_skip_collection():
            assert state.calls == 3
    """})
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert "8 passed" in output


@pytest.mark.parametrize("defer_delete", [False, True], ids=["release-cycle", "deferred-delete"])
def test_module_fixture_cycles_are_collected_before_the_next_module(tmp_path, defer_delete):
    first_module = """
        import weakref

        import pytest
        from PySide6.QtWidgets import QWidget
        from shiboken6 import isValid

        import collection_state as state


        @pytest.fixture(scope="module")
        def shared_widget(qt_application):
            widget = QWidget()
            widget.cycle = widget
            state.widget = weakref.ref(widget)
            yield widget
            assert isValid(widget), "per-test cleanup destroyed a shared fixture"
            if DEFER_DELETE:
                widget.deleteLater()


        def test_01_use_shared_widget(shared_widget):
            assert isValid(shared_widget)


        def test_02_finish_module_without_widget_events():
            # A pure final test leaves no new widget activity. Teardown must
            # still collect the module fixture once pytest releases it.
            state.calls_at_module_end = state.calls
    """.replace("DEFER_DELETE", repr(defer_delete))
    completed = _run_collection_suite(tmp_path, {
        "test_01_shared.py": first_module,
        "test_02_pure.py": """
            import collection_state as state


            def test_01_shared_wrapper_was_collected():
                assert state.widget() is None, "module widget cycle escaped into the next module"
                assert state.calls == state.calls_at_module_end + 1


            def test_02_no_more_collection_is_needed():
                assert state.calls == state.calls_at_module_end + 1
        """,
    })
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert "4 passed" in output
