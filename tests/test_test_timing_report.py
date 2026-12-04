"""Exercise optional timing reports through a real, isolated pytest run."""

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.fixture
def timing_suite(tmp_path):
    conftest = Path(__file__).with_name("conftest.py").read_text(encoding="utf-8")
    conftest += textwrap.dedent("""

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(item, call):
            outcome = yield
            report = outcome.get_result()
            # Use real setup/call/teardown reports, with deterministic durations
            # so scheduler load cannot change the expected sums or file order.
            durations = {
                "test_a_fast.py": {"setup": 0.5, "call": 0.25, "teardown": 0.75},
                "test_m_outcomes.py": {"setup": 1.0, "call": 2.0, "teardown": 3.0},
                "test_z_slow.py": {"setup": 2.0, "call": 3.0, "teardown": 5.0},
            }
            report.duration = durations[item.path.name][report.when]
    """)
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    (tmp_path / "test_a_fast.py").write_text(textwrap.dedent("""
        import unittest

        class TestFast(unittest.TestCase):
            def test_subtests(self):
                for value in (1, 2):
                    with self.subTest(value=value):
                        self.assertGreater(value, 0)
    """), encoding="utf-8")
    (tmp_path / "test_m_outcomes.py").write_text(textwrap.dedent("""
        import pytest

        @pytest.mark.skip(reason="intentional setup skip")
        def test_setup_skipped():
            raise AssertionError("a setup-skipped test must not run")

        def test_call_skipped():
            pytest.skip("intentional call skip")

        @pytest.fixture
        def broken_fixture():
            pytest.fail("intentional fixture failure")

        def test_setup_error(broken_fixture):
            raise AssertionError("a failed setup must not run the test")
    """), encoding="utf-8")
    (tmp_path / "test_z_slow.py").write_text(textwrap.dedent("""
        import pytest

        @pytest.mark.parametrize("value", [1, 2])
        def test_passes(value):
            assert value > 0
    """), encoding="utf-8")
    return tmp_path


def _run_suite(suite, *, with_report, with_setup_error):
    report_path = suite / "reports" / "timing.json"
    command = [sys.executable, "-m", "pytest", "-q", "--confcutdir", str(suite)]
    if with_report:
        command.extend(["--timing-report", str(report_path)])
    if not with_setup_error:
        command.extend(["-k", "not setup_error"])
    environment = {
        **os.environ,
        "QT_QPA_PLATFORM": "offscreen",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONPATH": os.pathsep.join(dict.fromkeys(sys.path)),
    }
    completed = subprocess.run(
        command, cwd=suite, env=environment, capture_output=True, text=True, timeout=30,
    )
    return completed, report_path


@pytest.mark.parametrize("with_setup_error", [False, True], ids=["success", "setup-error"])
def test_timing_report_aggregates_phases_counts_outcomes_and_sorts_files(timing_suite, with_setup_error):
    completed, report_path = _run_suite(timing_suite, with_report=True, with_setup_error=with_setup_error)
    output = completed.stdout + completed.stderr
    assert completed.returncode == int(with_setup_error), output
    assert "3 passed, 2 skipped" in output
    if with_setup_error:
        assert "intentional fixture failure" in output

    report = json.loads(report_path.read_text(encoding="utf-8"))
    # Skips and setup failures count as attempted tests even without a call
    # report. Subtest durations are included by the parent call only once.
    assert report == {
        "exitstatus": int(with_setup_error),
        "totals": {
            "tests": 5 + int(with_setup_error),
            "setup": 6.5 + int(with_setup_error),
            "call": 8.25,
            "teardown": 16.75 + 3 * int(with_setup_error),
        },
        "files": [
            {"path": "test_z_slow.py", "tests": 2, "setup": 4.0, "call": 6.0, "teardown": 10.0},
            {"path": "test_m_outcomes.py", "tests": 2 + int(with_setup_error),
             "setup": 2.0 + int(with_setup_error), "call": 2.0,
             "teardown": 6.0 + 3 * int(with_setup_error)},
            {"path": "test_a_fast.py", "tests": 1, "setup": 0.5, "call": 0.25, "teardown": 0.75},
        ],
    }


def test_timing_report_is_opt_in(timing_suite):
    completed, report_path = _run_suite(timing_suite, with_report=False, with_setup_error=False)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not report_path.parent.exists()
    assert not list(timing_suite.rglob("*.json"))
