"""The Windows MP3 stage must start without borrowing build-host DLLs."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def lame_tools(request):
    source = os.environ.get("APS_WINDOWS_LAME_DIR")
    pwsh = shutil.which("pwsh")
    if not source or not (Path(source) / "lame.exe").is_file() or not pwsh:
        message = "Stage LAME and install PowerShell to test the Windows runtime"
        if request.config.getoption("--windows-require-tools"):
            pytest.fail(message)
        pytest.skip(message)
    return Path(source), pwsh


@pytest.fixture
def lame_source(tmp_path, lame_tools):
    stage, _ = lame_tools
    prefix = tmp_path / "MSYS2 source é"
    binaries = prefix / "bin"
    binaries.mkdir(parents=True)
    for path in stage.iterdir():
        if path.suffix.lower() in {".exe", ".dll"}:
            shutil.copy2(path, binaries / path.name)
    shutil.copytree(stage / "licenses", prefix / "share/licenses")
    shutil.copytree(stage / "doc", prefix / "share/doc/lame")
    return binaries


def run_script(script, args, lame_tools, cwd):
    complete_stage, pwsh = lame_tools
    env = os.environ.copy()
    # Deliberately make the full runtime available through both legacy search
    # paths. Verification must still reject an incomplete copied stage.
    env["PATH"] = str(complete_stage) + os.pathsep + env.get("PATH", "")
    env.pop("GITHUB_PATH", None)
    env.pop("GITHUB_ENV", None)
    return subprocess.run(
        [pwsh, "-NoProfile", "-File", str(REPO / script), *map(str, args)],
        cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=30,
    )


def test_stage_preserves_decoder_runtime_and_notices(tmp_path, lame_source, lame_tools):
    destination = tmp_path / "APS release é" / "bin"
    result = run_script(
        "scripts/stage_windows_lame.ps1",
        ["-SourceDirectory", lame_source, "-Destination", destination],
        lame_tools, lame_tools[0],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("lame.exe", "libmp3lame-0.dll", "libiconv-2.dll", "libcharset-1.dll"):
        assert (destination / name).read_bytes() == (lame_source / name).read_bytes()
    if (lame_source / "libmpg123-0.dll").is_file():
        assert (destination / "libmpg123-0.dll").read_bytes() == (
            lame_source / "libmpg123-0.dll"
        ).read_bytes()
        assert (destination / "licenses/mpg123/COPYING").read_bytes() == (
            lame_source.parent / "share/licenses/mpg123/COPYING"
        ).read_bytes()


@pytest.mark.parametrize("entrypoint", ["stage", "verify"])
def test_missing_decoder_is_rejected_despite_complete_runtime_on_path(
    tmp_path, lame_source, lame_tools, entrypoint,
):
    complete_stage, _ = lame_tools
    # An older encoder can be staged from an MSYS2 installation that happens
    # to include mpg123 for another tool, without importing that DLL itself.
    if b"libmpg123-0.dll" not in (complete_stage / "lame.exe").read_bytes().lower():
        pytest.skip("LAME 3.100 does not require the mpg123 decoder")
    if entrypoint == "stage":
        (lame_source / "libmpg123-0.dll").unlink()
        script = "scripts/stage_windows_lame.ps1"
        args = ["-SourceDirectory", lame_source, "-Destination", tmp_path / "incomplete"]
    else:
        destination = tmp_path / "incomplete"
        shutil.copytree(complete_stage, destination)
        (destination / "libmpg123-0.dll").unlink()
        script = "scripts/verify_windows_lame_stage.ps1"
        args = ["-Directory", destination]
    result = run_script(script, args, lame_tools, complete_stage)
    assert result.returncode != 0
    assert "Staged LAME failed without MSYS2 on PATH" in result.stdout + result.stderr


def test_decoder_without_redistribution_notice_is_rejected(tmp_path, lame_tools):
    complete_stage, _ = lame_tools
    if not (complete_stage / "libmpg123-0.dll").is_file():
        pytest.skip("LAME 3.100 does not require the mpg123 decoder")
    destination = tmp_path / "incomplete notices"
    shutil.copytree(complete_stage, destination)
    (destination / "licenses/mpg123/COPYING").unlink()
    result = run_script(
        "scripts/verify_windows_lame_stage.ps1", ["-Directory", destination],
        lame_tools, complete_stage,
    )
    assert result.returncode != 0
    assert "Missing staged mpg123 license" in result.stdout + result.stderr
