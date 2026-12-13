"""Packaged LAME discovery and cancellable music-file conversion.

These helpers do not import the Qt main window. Callers use private staging
paths; public delivery is performed only after the complete output is checked.
"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import wave

from .subprocess_utils import windows_subprocess_kwargs


def resource_roots():
    roots = [str(Path(__file__).resolve().parent)]
    executable = getattr(sys, "executable", "")
    if executable:
        folder = str(Path(executable).parent)
        roots.extend([os.path.join(folder, "aps_midi_prep_tool_app"), folder])
    bundle = getattr(sys, "_MEIPASS", "")
    if bundle:
        roots.extend([os.path.join(bundle, "aps_midi_prep_tool_app"), bundle])
    appdir = os.environ.get("APPDIR", "")
    if appdir:
        roots.extend([os.path.join(appdir, "usr", "share", "aps-midi-prep-tool"),
                      os.path.join(appdir, "usr", "share", "sounds")])
    return roots


def find_lame_command(roots=None):
    override = os.environ.get("APS_MIDI_PREP_LAME", "").strip()
    candidates = [override] if override else []
    for root in resource_roots() if roots is None else roots:
        for folder in ("bin", "", os.path.join("usr", "bin")):
            candidates.extend(os.path.join(root, folder, name) for name in ("lame.exe", "lame"))
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("lame") or shutil.which("lame.exe") or ""


def check_cancel(cancel):
    if cancel is not None:
        stopped = cancel.is_set() if hasattr(cancel, "is_set") else cancel()
        if stopped:
            raise InterruptedError("Audio conversion cancelled.")


def _check_decoded_mp3(source, destination):
    """LAME can return success at premature EOF. Check the first frame's index."""
    with Path(source).open("rb") as stream:
        # ID3v2 sizes use seven bits per byte and exclude the header/footer.
        tag = stream.read(10)
        offset = 0
        if len(tag) == 10 and tag[:3] == b"ID3" and max(tag[6:]) < 128:
            offset = 10 + sum(value << shift for value, shift in zip(tag[6:], (21, 14, 7, 0)))
            if tag[3] == 4 and tag[5] & 0x10:
                offset += 10
        stream.seek(offset)
        header = stream.read(64)
        if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE6 != 0xE2:
            return  # No Layer III header at the start of the audio.
        version = (header[1] >> 3) & 3
        if version == 1:
            return
        mono = header[3] >> 6 == 3
        side_info = (17 if mono else 32) if version == 3 else (9 if mono else 17)
        start = 4 + side_info
        if header[start:start + 4] not in (b"Xing", b"Info"):
            return
        fields = header[start + 4:]
        flags = int.from_bytes(fields[:4], "big")
        fields = fields[4:]
        frames = None
        if flags & 1:
            frames = int.from_bytes(fields[:4], "big")
            fields = fields[4:]
        if flags & 2:
            expected = int.from_bytes(fields[:4], "big")
            available = os.fstat(stream.fileno()).st_size - offset
            if available < expected:
                raise RuntimeError(
                    f"Truncated MP3 audio in {Path(source).name}: expected {expected} bytes, found {available}."
                )
    if frames:
        # One encoder delay and trailing padding can trim up to two MPEG-1
        # frames from gapless output. Compare samples, independent of bitrate.
        expected = frames * (1152 if version == 3 else 576)
        with wave.open(str(destination), "rb") as pcm:
            decoded = pcm.getnframes()
        if decoded + 2 * 1152 < expected:
            raise RuntimeError(
                f"Incomplete MP3 audio in {Path(source).name}: the index declares {frames} frames "
                f"({expected} samples), but only {decoded} samples were decoded."
            )


def _run_lame(arguments, destination, *, cancel=None, decoded_from=None):
    check_cancel(cancel)
    command = find_lame_command()
    if not command:
        raise RuntimeError("LAME is required to read or export MP3 audio.")
    destination = Path(destination)
    if os.path.lexists(destination):
        raise FileExistsError(f"Output already exists: {destination}")
    process = subprocess.Popen([command, *map(str, arguments)], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True,
                               **windows_subprocess_kwargs())
    try:
        while True:
            check_cancel(cancel)
            try:
                stdout, stderr = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
        check_cancel(cancel)
        if process.returncode:
            detail = (stderr or stdout or "").strip().splitlines()
            raise RuntimeError("LAME audio conversion failed" + (": " + detail[-1] if detail else "."))
        if not destination.is_file() or not destination.stat().st_size:
            raise RuntimeError("LAME did not create an audio file.")
        if decoded_from is not None:
            _check_decoded_mp3(decoded_from, destination)
    except BaseException:
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        # The caller supplies a fresh private staging destination.
        destination.unlink(missing_ok=True)
        raise


def encode_mp3(wav_path, mp3_path, *, cancel=None):
    """Encode 44.1 kHz PCM as MPEG-1 Layer III, CBR 192 kbps.

    Keep the Info/LAME frame: its encoder delay and padding fields allow
    gapless-aware players to retain the PCM timeline. Hardware that ignores
    those fields requires playback calibration, not a universal MIDI offset.
    """
    _run_lame(["--silent", "--cbr", "-b", "192", "-q", "2", wav_path, mp3_path],
              mp3_path, cancel=cancel)


def decode_mp3(mp3_path, wav_path, *, cancel=None):
    """Decode using LAME's encoder-delay/padding handling into private PCM."""
    _run_lame(["--silent", "--decode", mp3_path, wav_path], wav_path,
              cancel=cancel, decoded_from=mp3_path)
