"""Package acceptance runs the real app entry point and binds reports to its executable."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from aps_midi_prep_tool_app import app, package_smoke

ROOT = Path(__file__).resolve().parents[1]
IMAGE_TOOLS = ("mformat", "mcopy", "mdir", "mren", "mdel")


def _require_tools(names):
    missing = [name for name in names if not shutil.which(name)]
    if missing:
        pytest.skip("Native image/audio tools unavailable: " + ", ".join(missing))


def _invoke(tmp_path, *args, code=None):
    working = tmp_path / "fresh working directory"
    working.mkdir()
    command = ([sys.executable, "-c", code] if code else
               [sys.executable, str(ROOT / "aps_midi_prep_tool.py")])
    return subprocess.run(
        [*command, *map(str, args)], cwd=working, capture_output=True, text=True,
        timeout=45, env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )


@pytest.fixture
def appimage_acceptance_report(tmp_path):
    artifact = tmp_path / "APSMidiPrepTool-1.2.3-x86_64.AppImage"
    artifact.write_bytes(b"packaged application")
    identity = {"commit": "a" * 40, "dirty": False,
                "package_kind": "linux-appimage", "architecture": "x86_64"}
    binary_directory = tmp_path / "AppDir" / "usr" / "bin"
    report = {
        "status": "passed", "frozen": True, "schema_version": 1,
        "platform": "linux", "app_version": "1.2.3", "build_identity": identity,
        "executable": str(binary_directory / "APSMidiPrepTool"),
        "cases": {name: {"status": "passed"} for name in package_smoke.CASE_NAMES},
    }
    for case, tool in (("image_source_changes", "mcopy"), ("hfe", "greaseweazle"),
                       ("mp3", "lame")):
        report["cases"][case][tool] = str(binary_directory / tool)
    return artifact, identity, report


def _validate_appimage_acceptance(tmp_path, artifact, identity, report):
    # Execute the real build's report validator without rebuilding an AppImage.
    # This catches an older binary reporting success without every current case.
    script = (ROOT / "scripts/build_appimage.sh").read_text(encoding="utf-8")
    validator = script.split('python3 - "$APPIMAGE_PATH" "$SMOKE_RESULTS/package-smoke.json"', 1)[1]
    validator = validator.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    report_path = tmp_path / "package-smoke.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    identity_path = tmp_path / "build-info.json"
    identity_path.write_text(json.dumps(identity), encoding="utf-8")
    evidence_path = tmp_path / "appimage-acceptance.json"
    completed = subprocess.run(
        [sys.executable, "-c", validator, str(artifact), str(report_path),
         str(evidence_path), "1.2.3", str(identity_path)],
        capture_output=True, text=True, timeout=15,
    )
    return completed, evidence_path


def test_appimage_build_accepts_complete_report_and_records_artifact_hash(tmp_path, appimage_acceptance_report):
    artifact, identity, report = appimage_acceptance_report

    completed, evidence_path = _validate_appimage_acceptance(tmp_path, artifact, identity, report)

    assert completed.returncode == 0, completed.stderr
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert evidence["checks"] == report["cases"]
    assert evidence["build_identity"] == identity
    assert evidence["clean_machine"] is False


@pytest.mark.parametrize("case", package_smoke.CASE_NAMES)
@pytest.mark.parametrize("status", (None, "failed", "skipped"))
def test_appimage_build_rejects_incomplete_case_evidence(tmp_path, appimage_acceptance_report, case, status):
    artifact, identity, report = appimage_acceptance_report
    if status is None:
        del report["cases"][case]
    else:
        report["cases"][case]["status"] = status

    completed, evidence_path = _validate_appimage_acceptance(tmp_path, artifact, identity, report)

    assert completed.returncode != 0
    assert "AppImage acceptance report is incomplete or failed" in completed.stderr
    assert not evidence_path.exists()


def test_real_app_smoke_exercises_all_released_workflows(tmp_path):
    _require_tools((*IMAGE_TOOLS, "lame", "gw"))
    results = tmp_path / "new results é"

    completed = _invoke(tmp_path, package_smoke.SMOKE_ARGUMENT, results)

    report = json.loads((results / package_smoke.REPORT_FILENAME).read_text(encoding="utf-8"))
    assert completed.returncode == 0, completed.stderr + json.dumps(report, indent=2)
    assert report["status"] == "passed"
    assert set(report["cases"]) == set(package_smoke.CASE_NAMES)
    assert all(case["status"] == "passed" for case in report["cases"].values())
    assert report["frozen"] is False
    assert report["build_identity"]["commit"]
    assert report["executable_sha256"] == hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    assert Path(report["cases"]["ui"]["settings_file"]).is_relative_to(results / "settings")
    assert (results / "Package test é.img").stat().st_size == 737280
    assert (results / "Restored from HFE.img").stat().st_size == 737280
    assert report["cases"]["mp3"]["renderer"] == "built-in piano"
    assert report["cases"]["ui"]["smart_pianosoft_utility_available"] is True
    assert report["cases"]["ui"]["disklavier_wav_player_available"] is True
    assert report["cases"]["smart_pianosoft"]["originals_preserved"] is True
    assert report["cases"]["smart_pianosoft"]["decoded_piano_and_accompaniment_verified"] is True
    assert report["cases"]["smart_pianosoft"]["mark_iv_audio_decoding_verified"] is True
    assert report["cases"]["smart_pianosoft"]["paired_midi_mp3_verified"] is True
    assert (results / "Synthetic Smart PianoSoft source").is_dir()
    source_changes = report["cases"]["image_source_changes"]
    assert source_changes["stale_writes_rejected"] == [
        "commit_to_source", "export_to_source", "export_to_images_source",
    ]
    assert source_changes["external_source_bytes_preserved"] is True
    assert source_changes["external_file_preserved"] is True
    assert source_changes["pending_edits_recovered_to_new_image"] is True
    assert source_changes["reload_and_repeat_save_succeeded"] is True
    recovered = Path(source_changes["recovered_image"])
    assert recovered.is_relative_to(results)
    assert source_changes["recovered_image_sha256"] == hashlib.sha256(recovered.read_bytes()).hexdigest()


def test_former_smart_opt_in_remains_compatible(tmp_path):
    _require_tools((*IMAGE_TOOLS, "lame", "gw"))
    results = tmp_path / "developer results"

    completed = _invoke(tmp_path, package_smoke.SMOKE_ARGUMENT, results,
                        package_smoke.SMART_PIANOSOFT_ARGUMENT)

    report = json.loads((results / package_smoke.REPORT_FILENAME).read_text(encoding="utf-8"))
    assert completed.returncode == 0, completed.stderr + json.dumps(report, indent=2)
    assert report["status"] == "passed"
    assert set(report["cases"]) == set(package_smoke.CASE_NAMES)
    assert report["cases"]["ui"]["smart_pianosoft_utility_available"] is True
    smart = report["cases"]["smart_pianosoft"]
    assert smart["dialog_shown_and_closed"] is True
    assert smart["loaded_image_list_verified"] is True
    assert smart["automatic_scan_verified"] is True
    assert smart["source_reread_not_required"] is True
    assert smart["snapshot_workspace_cleaned"] is True
    assert smart["album_title"] == "Original package album"
    assert smart["catalog_track"] == 1
    assert smart["song_title"] == "Original package phrase"
    assert smart["song_filename"] == "01.MID"
    assert smart["source_image_sha256"] == hashlib.sha256(Path(smart["source_image"]).read_bytes()).hexdigest()
    original_folder = results / "Synthetic Smart PianoSoft source"
    assert set(smart["original_hashes"]) == {"01.MID", "PSONG.MNG", "PDISK.MNG"}
    for name, digest in smart["original_hashes"].items():
        assert digest == hashlib.sha256((original_folder / name).read_bytes()).hexdigest()
    assert smart["originals_preserved"] is True
    assert smart["synthetic_audio_only"] is True
    assert smart["confidence"] > .98
    assert smart["hardware_verified"] is False
    assert smart["mark_iv_audio_decoding_verified"] is True
    assert smart["paired_midi_mp3_verified"] is True
    assert Path(smart["paired_midi"]).is_file()
    assert Path(smart["paired_audio"]).is_file()


def test_source_change_case_preserves_external_edits_and_recovers_pending_edits(tmp_path):
    _require_tools(IMAGE_TOOLS)
    state = {}
    package_smoke._check_img(tmp_path, state)

    details = package_smoke._check_image_source_changes(tmp_path, state)

    assert details["stale_writes_rejected"] == [
        "commit_to_source", "export_to_source", "export_to_images_source",
    ]
    assert details["external_source_bytes_preserved"] is True
    assert details["external_file_preserved"] is True
    assert details["pending_edits_recovered_to_new_image"] is True
    assert details["reload_and_repeat_save_succeeded"] is True
    assert details["mcopy"] == shutil.which("mcopy")


def test_source_change_case_detects_a_missing_guard(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app.floppy_image import FloppyImageSession

    _require_tools(IMAGE_TOOLS)
    state = {}
    package_smoke._check_img(tmp_path, state)
    monkeypatch.setattr(FloppyImageSession, "_assert_source_unchanged", lambda _self: None)

    with pytest.raises(RuntimeError, match="Stale image save was accepted by commit_to_source"):
        package_smoke._check_image_source_changes(tmp_path, state)

    # Demonstrate that bypassing the safeguard actually reproduces data loss,
    # so acceptance cannot silently pass when an old implementation is bundled.
    with package_smoke._opened_image(tmp_path / "Externally changed é.img") as overwritten:
        names = {entry.path for entry in overwritten.list_entries().entries}
    assert "OUTSIDE.MID" not in names
    assert "STAGED.MID" in names


def test_existing_results_are_never_reused_or_overwritten(tmp_path):
    results = tmp_path / "old results"
    results.mkdir()
    previous = results / package_smoke.REPORT_FILENAME
    previous.write_text("previous acceptance evidence")

    completed = _invoke(tmp_path, package_smoke.SMOKE_ARGUMENT, results)

    assert completed.returncode == 2
    assert list(results.iterdir()) == [previous]
    assert previous.read_text() == "previous acceptance evidence"


@pytest.mark.parametrize("failed_case", ("hfe", "image_source_changes", "smart_pianosoft"))
def test_a_failed_check_is_recorded_and_cli_exits_unsuccessfully(tmp_path, failed_case):
    results = tmp_path / "failed results"
    code = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
from aps_midi_prep_tool_app import app, package_smoke
def missing_tool(*args):
    raise OSError('The bundled image converter could not start')
package_smoke._check_ui = lambda *args: {{}}
package_smoke._check_img = lambda *args: {{}}
package_smoke._check_image_source_changes = lambda *args: {{}}
package_smoke._check_hfe = lambda *args: {{}}
package_smoke._check_mp3 = lambda *args: {{}}
package_smoke._check_smart_pianosoft = lambda *args: {{}}
setattr(package_smoke, {"_check_" + failed_case!r}, missing_tool)
app.main()
"""

    optional = [package_smoke.SMART_PIANOSOFT_ARGUMENT] if failed_case == "smart_pianosoft" else []
    completed = _invoke(tmp_path, package_smoke.SMOKE_ARGUMENT, results, *optional, code=code)

    report = json.loads((results / package_smoke.REPORT_FILENAME).read_text(encoding="utf-8"))
    assert completed.returncode == 1
    assert report["status"] == "failed"
    assert report["cases"][failed_case]["status"] == "failed"
    assert "could not start" in report["cases"][failed_case]["error"]
    assert report["cases"]["mp3"]["status"] == "passed"


def test_dispatch_propagates_failure_before_regular_startup(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["aps", package_smoke.SMOKE_ARGUMENT, "unused"])
    monkeypatch.setattr(package_smoke, "run_package_smoke", lambda _: 1)

    with pytest.raises(SystemExit) as exit_code:
        app.main()

    assert exit_code.value.code == 1


def test_invalid_command_arguments_fail_without_running_checks(monkeypatch):
    monkeypatch.setattr(package_smoke, "run_package_smoke", lambda _: pytest.fail("Checks must not run"))
    assert package_smoke.run_package_smoke_from_argv(["aps"]) is None
    assert package_smoke.run_package_smoke_from_argv(["aps", package_smoke.SMOKE_ARGUMENT]) == 2
    assert package_smoke.run_package_smoke_from_argv(["aps", package_smoke.SMOKE_ARGUMENT, "a", "b"]) == 2
    assert package_smoke.run_package_smoke_from_argv([
        "aps", package_smoke.SMOKE_ARGUMENT, "a", "--include-smart-pianosoft", "b",
    ]) == 2


def test_release_ui_smoke_rejects_missing_smart_utility(tmp_path, monkeypatch, qt_application):
    from aps_midi_prep_tool_app.main_window import MidiTitleWindow

    monkeypatch.setattr(MidiTitleWindow, "ENABLE_SMART_PIANOSOFT_UTILITY", False)
    with pytest.raises(RuntimeError, match="Smart PianoSoft utility is missing"):
        package_smoke._check_ui(tmp_path, {"application": qt_application})


def test_default_smoke_requires_smart_dependencies(tmp_path):
    results = tmp_path / "release results"
    code = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
from aps_midi_prep_tool_app import app, package_smoke
def missing_dependency(*args):
    raise ImportError('Smart PianoSoft dependency unavailable')
for name in package_smoke.CASE_NAMES:
    setattr(package_smoke, '_check_' + name, lambda *args: {{}})
package_smoke._check_smart_pianosoft = missing_dependency
app.main()
"""

    completed = _invoke(tmp_path, package_smoke.SMOKE_ARGUMENT, results, code=code)

    report = json.loads((results / package_smoke.REPORT_FILENAME).read_text(encoding="utf-8"))
    assert completed.returncode == 1, completed.stderr
    assert report["status"] == "failed"
    assert report["cases"]["smart_pianosoft"]["status"] == "failed"


def test_mp3_case_rejects_non_audio_encoder_output(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app import main_window

    def corrupt_output(_wav, output, _format, **_kwargs):
        Path(output).write_bytes(b"not an MP3" * 100)

    monkeypatch.setattr(main_window, "_convert_wav_for_audio_export", corrupt_output)
    with pytest.raises(RuntimeError, match="MPEG audio stream"):
        package_smoke._check_mp3(tmp_path, {})


def test_smart_pianosoft_case_rejects_missing_control_channel(tmp_path, monkeypatch, qt_application):
    import wave
    import numpy as np
    from aps_midi_prep_tool_app import disklavier_audio

    _require_tools(IMAGE_TOOLS)
    encode = disklavier_audio.encode_disklavier_wav

    def corrupt_control(events, audio_path, destination, **kwargs):
        result = encode(events, audio_path, destination, **kwargs)
        with wave.open(str(destination), "rb") as incoming:
            parameters = incoming.getparams()
            frames = np.frombuffer(incoming.readframes(incoming.getnframes()), dtype="<i2").copy()
        frames[1::2] = 0
        with wave.open(str(destination), "wb") as outgoing:
            outgoing.setparams(parameters)
            outgoing.writeframes(frames.tobytes())
        return result

    monkeypatch.setattr(disklavier_audio, "encode_disklavier_wav", corrupt_control)
    with pytest.raises(RuntimeError, match="music/control channels"):
        package_smoke._check_smart_pianosoft(tmp_path, {"application": qt_application})
    assert (tmp_path / "Synthetic Smart PianoSoft.img").is_file()
    assert not (tmp_path / "Synthetic Smart PianoSoft temporarily offline.img").exists()


def test_smart_pianosoft_case_rejects_missing_current_list_integration(tmp_path, monkeypatch, qt_application):
    from aps_midi_prep_tool_app.main_window import MidiTitleWindow

    _require_tools(IMAGE_TOOLS)
    monkeypatch.setattr(MidiTitleWindow, "_smart_pianosoft_loaded_source", lambda _self: None)
    with pytest.raises(RuntimeError, match="main song list did not supply"):
        package_smoke._check_smart_pianosoft(tmp_path, {"application": qt_application})
    assert (tmp_path / "Synthetic Smart PianoSoft.img").is_file()
    assert not (tmp_path / "Synthetic Smart PianoSoft temporarily offline.img").exists()


def test_smart_pianosoft_case_requires_paired_mp3_helper(tmp_path, monkeypatch, qt_application):
    from aps_midi_prep_tool_app import audio_tools

    _require_tools(IMAGE_TOOLS)
    monkeypatch.setattr(audio_tools, "find_lame_command", lambda: "")
    with pytest.raises(RuntimeError, match="LAME is required"):
        package_smoke._check_smart_pianosoft(tmp_path, {"application": qt_application})
    assert (tmp_path / "Synthetic Smart PianoSoft.img").is_file()
    assert not (tmp_path / "Synthetic Smart PianoSoft temporarily offline.img").exists()


def test_smart_pianosoft_case_rejects_silent_paired_mp3(tmp_path, monkeypatch, qt_application):
    import wave
    from aps_midi_prep_tool_app import audio_tools

    _require_tools((*IMAGE_TOOLS, "lame"))

    def decode_silence(_mp3, destination):
        with wave.open(str(destination), "wb") as audio:
            audio.setparams((2, 2, 44100, 14 * 44100, "NONE", "not compressed"))
            audio.writeframes(b"\0" * (14 * 44100 * 4))

    monkeypatch.setattr(audio_tools, "decode_mp3", decode_silence)
    with pytest.raises(RuntimeError, match="paired MP3 does not contain the original music"):
        package_smoke._check_smart_pianosoft(tmp_path, {"application": qt_application})
