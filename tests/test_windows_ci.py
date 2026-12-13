"""Signing can reuse Windows regressions only for the tested commit and environment."""

import hashlib
import json
import sys

import pytest

from scripts import windows_ci


SHA = "a" * 40
REPO = "example/aps-midi-prep-tool"


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("ImageVersion", "20261129.326.1")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    monkeypatch.setattr(windows_ci.subprocess, "check_output", lambda *a, **kw: SHA + "\n")
    monkeypatch.setattr(windows_ci.shutil, "which", lambda name: tmp_path / name)
    for name in (*windows_ci.MTOOLS_COMMANDS, "gw", "lame"):
        (tmp_path / name).write_bytes(name.encode())
    (tmp_path / "test-results").mkdir()
    (tmp_path / "test-results/dependencies.txt").write_text("pytest==9.2.0\nmido==1.3.3\n")
    monkeypatch.setattr(sys, "argv", ["windows_ci", "--record"])
    windows_ci.main()
    report = (tmp_path / "windows-environment.json").read_bytes()
    assert json.loads(report)["commit"] == SHA
    return {
        "name": "windows-environment.json",
        "workflow_run": {"id": 123, "head_sha": SHA},
        "expired": False,
        "digest": "sha256:" + hashlib.sha256(report).hexdigest(),
    }


def matches(*artifacts):
    def get(path, params):
        assert path == f"repos/{REPO}/actions/runs/123/artifacts"
        assert params == {"name": "windows-environment.json"}
        return {"artifacts": list(artifacts)}

    return windows_ci.matches_ci(REPO, 123, windows_ci.environment(), get=get)


def test_identical_runtime_matches_independent_of_package_order(recorded, tmp_path):
    (tmp_path / "test-results/dependencies.txt").write_bytes(b"mido==1.3.3\r\npytest==9.2.0\r\n")
    assert matches(recorded)


@pytest.mark.parametrize("change", ["python", "runner", "package", "tool"])
def test_environment_change_requires_full_retest(recorded, tmp_path, monkeypatch, change):
    if change == "python":
        monkeypatch.setattr(sys, "version", "different interpreter")
    elif change == "runner":
        monkeypatch.setenv("ImageVersion", "another image")
    elif change == "package":
        (tmp_path / "test-results/dependencies.txt").write_text("pytest==9.2.0\nmido==1.3.4\n")
    else:
        (tmp_path / "mcopy").write_bytes(b"changed binary")
    assert not matches(recorded)


@pytest.mark.parametrize("change", [
    {"name": "other.json"}, {"expired": True}, {"digest": None},
    {"workflow_run": {"id": 124, "head_sha": SHA}},
    {"workflow_run": {"id": 123, "head_sha": "b" * 40}},
])
def test_invalid_evidence_requires_full_retest(recorded, change):
    assert not matches({**recorded, **change})


def test_missing_ambiguous_or_inaccessible_evidence_requires_full_retest(recorded):
    def unavailable(*args):
        raise windows_ci.ReleaseGateError("Unavailable")

    assert not matches()
    assert not matches(recorded, recorded)
    assert not windows_ci.matches_ci(REPO, 123, windows_ci.environment(), get=unavailable)
