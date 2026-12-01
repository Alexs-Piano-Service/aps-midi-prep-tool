"""Source ingestion never mutates originals or publishes incomplete audio."""

from pathlib import Path
from types import SimpleNamespace
import errno
import os
import subprocess
import sys
import threading
import time
import wave

import pytest

from aps_midi_prep_tool_app import smart_pianosoft_media as media
from aps_midi_prep_tool_app.floppy_image import (
    DISK_FORMAT_BY_KEY, FloppyOperationCancelled, GreaseweazleFloppySource, ImageEntry, ImageListing,
)


TOC = """Table of contents (audio tracks only):
track        length               begin        copy pre ch
===========================================================
  1.       75 [00:01.00]        0 [00:00.00]    no   no  2
  3.      150 [00:02.00]      300 [00:04.00]    OK  yes  2
TOTAL 225 [00:03.00] (audio only)
"""


def _wav(path, sectors=1, *, channels=2, width=2, rate=44100):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(b"\0" * sectors * 588 * channels * width)


@pytest.fixture
def cd(monkeypatch):
    track = media.CDTrack(1, 0, 1)
    monkeypatch.setattr(media, "_linux_required", lambda: None)
    monkeypatch.setattr(media, "_device_identity", lambda _device: ("drive", 1))
    monkeypatch.setattr(media, "_cdparanoia", lambda: "cdparanoia")
    monkeypatch.setattr(media, "read_cd_toc", lambda _device, cancel=None: (track,))
    return track


def test_toc_keeps_actual_track_numbers_and_preemphasis_without_inventing_data_tracks():
    assert media._parse_cd_toc(TOC) == (
        media.CDTrack(1, 0, 75, False), media.CDTrack(3, 300, 150, True),
    )


@pytest.mark.parametrize("copy_permission", ["OK", "no", "yes"])
@pytest.mark.parametrize("pre_emphasis", ["yes", "no"])
def test_toc_copy_permission_is_independent_of_preemphasis(copy_permission, pre_emphasis):
    text = (
        "Table of contents (audio tracks only):\n"
        f"  1. 16727 [03:43.02] 0 [00:00.00] {copy_permission} {pre_emphasis} 2\n"
    )
    assert media._parse_cd_toc(text) == (media.CDTrack(1, 0, 16727, pre_emphasis == "yes"),)


@pytest.mark.parametrize("toc", [
    "", TOC.replace("audio tracks only", "all tracks"),
    TOC.replace("OK  yes  2", "maybe  yes  2"),
    TOC.replace("OK  yes  2", "OK  maybe  2"),
    TOC.replace("OK  yes  2", "OK  yes  4"),
    TOC.replace("300 [00:04.00]", "50 [00:04.00]"),
    TOC.replace("3.", "1."),
])
def test_ambiguous_or_unsupported_toc_is_rejected(toc):
    with pytest.raises(media.SmartPianoSoftMediaError):
        media._parse_cd_toc(toc)


def test_cd_toc_query_is_bounded_and_checks_device_identity(monkeypatch):
    monkeypatch.setattr(media, "_linux_required", lambda: None)
    monkeypatch.setattr(media, "_cdparanoia", lambda: "reader")
    identities = iter([("drive", 1), ("drive", 2)])
    monkeypatch.setattr(media, "_device_identity", lambda _device: next(identities))

    def query(args, **options):
        assert args == ["reader", "-Q", "-d", "/dev/sr0"]
        assert options["timeout"] == 30
        return TOC

    monkeypatch.setattr(media, "_run_command", query)
    with pytest.raises(media.SmartPianoSoftMediaError, match="drive changed"):
        media.read_cd_toc("/dev/sr0")


def test_secure_rip_publishes_validated_audio(cd, tmp_path, monkeypatch):
    destination = tmp_path / "track.wav"
    calls = []

    def rip(args, **options):
        calls.append(args)
        assert not destination.exists()
        assert options["timeout"] >= 180
        _wav(args[-1])
        return ""

    monkeypatch.setattr(media, "_run_command", rip)
    assert media.rip_cd_track("/dev/sr0", cd, destination) == destination
    assert calls[0][:7] == ["cdparanoia", "-w", "-X", "-z", "-d", "/dev/sr0", "1"]
    media._validate_cd_wav(destination, cd)
    assert list(tmp_path.iterdir()) == [destination]


def test_rip_progress_distinguishes_reading_wav_checks_and_saving(cd, tmp_path, monkeypatch):
    updates = []
    total = cd.sectors * 2352

    class Reader:
        returncode = 0

        def __init__(self, args, **kwargs):
            self.output = Path(args[-1])
            self.polls = 0

        def poll(self):
            self.polls += 1
            if self.polls == 1:
                self.output.write_bytes(b"\0" * (44 + total // 2))
            elif self.polls == 2:
                _wav(self.output)
            else:
                return 0
            return None

    monkeypatch.setattr(media.subprocess, "Popen", Reader)
    monkeypatch.setattr(media.time, "sleep", lambda _seconds: None)
    validate, publish = media._validate_cd_wav, media._publish_new_file

    def check_wav(*args):
        assert updates[-1][2] == "Checking WAV format and length…"
        return validate(*args)

    def save(*args):
        assert updates[-1][2] == "Saving audio track…"
        return publish(*args)

    monkeypatch.setattr(media, "_validate_cd_wav", check_wav)
    monkeypatch.setattr(media, "_publish_new_file", save)
    destination = tmp_path / "track.wav"
    media.rip_cd_track("/dev/sr0", cd, destination,
                       progress=lambda *args: updates.append(args))
    assert [message for _step, _total, message in updates] == [
        "Checking CD track list…",
        *(["Reading with secure error correction…"] * 3),
        "Checking WAV format and length…",
        "Checking CD track list…",
        "Saving audio track…",
        "Audio track saved.",
    ]
    assert [(step, size) for step, size, message in updates if message.startswith("Reading")] == [
        (0, total), (total // 2, total), (total, total),
    ]
    validate(destination, cd)


def test_rip_syncs_through_writable_descriptor_without_changing_audio(cd, tmp_path, monkeypatch):
    destination = tmp_path / "track.wav"
    original = []
    synchronized = []
    fsync = media.os.fsync

    def rip(args, **_options):
        _wav(args[-1])
        original.append(Path(args[-1]).read_bytes())

    def writable_fsync(descriptor):
        # Enforce Windows' writable-descriptor requirement on every platform.
        # A zero-byte write checks access without modifying the validated WAV.
        assert media.os.write(descriptor, b"") == 0
        fsync(descriptor)
        synchronized.append(descriptor)

    monkeypatch.setattr(media, "_run_command", rip)
    monkeypatch.setattr(media.os, "fsync", writable_fsync)
    assert media.rip_cd_track("/dev/sr0", cd, destination) == destination
    assert synchronized
    assert destination.read_bytes() == original[0]
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("error", [errno.EBADF, errno.EIO, errno.ENOSPC])
def test_rip_sync_failure_is_propagated_without_publishing(cd, tmp_path, monkeypatch, error):
    destination = tmp_path / "track.wav"
    failure = OSError(error, "Unable to synchronize ripped audio")

    def failed_fsync(_descriptor):
        raise failure

    monkeypatch.setattr(media, "_run_command", lambda args, **_kwargs: _wav(args[-1]))
    monkeypatch.setattr(media.os, "fsync", failed_fsync)
    with pytest.raises(OSError) as caught:
        media.rip_cd_track("/dev/sr0", cd, destination)
    assert caught.value is failure
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["truncated", "wrong_rate", "changed_cd", "reader_error", "cancelled"])
def test_failed_rip_leaves_no_published_file(cd, tmp_path, monkeypatch, failure):
    destination = tmp_path / "track.wav"

    def rip(args, **_options):
        _wav(args[-1], rate=48000 if failure == "wrong_rate" else 44100)
        if failure == "truncated":
            path = Path(args[-1])
            path.write_bytes(path.read_bytes()[:-4])
        if failure == "changed_cd":
            monkeypatch.setattr(media, "read_cd_toc", lambda *_a, **_k: (media.CDTrack(2, 75, 1),))
        if failure == "reader_error":
            raise media.SmartPianoSoftMediaError("Read error")
        if failure == "cancelled":
            raise FloppyOperationCancelled("Cancelled")
        return ""

    monkeypatch.setattr(media, "_run_command", rip)
    with pytest.raises((media.SmartPianoSoftMediaError, FloppyOperationCancelled)):
        media.rip_cd_track("/dev/sr0", cd, destination)
    assert not list(tmp_path.iterdir())


def test_preemphasis_and_existing_destination_fail_before_ripping(cd, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "_run_command", lambda *_a, **_k: pytest.fail("Unexpected read"))
    with pytest.raises(media.SmartPianoSoftMediaError, match="pre-emphasis"):
        media.rip_cd_track("/dev/sr0", media.CDTrack(1, 0, 1, True), tmp_path / "new.wav")
    existing = tmp_path / "existing.wav"
    existing.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        media.rip_cd_track("/dev/sr0", cd, existing)
    assert existing.read_bytes() == b"original"


def test_destination_created_during_rip_is_preserved(cd, tmp_path, monkeypatch):
    destination = tmp_path / "track.wav"

    def rip(args, **_options):
        _wav(args[-1])
        destination.write_bytes(b"another operation")

    monkeypatch.setattr(media, "_run_command", rip)
    with pytest.raises(FileExistsError):
        media.rip_cd_track("/dev/sr0", cd, destination)
    assert destination.read_bytes() == b"another operation"
    assert list(tmp_path.iterdir()) == [destination]


def test_rip_publishes_on_filesystem_without_hardlinks(cd, tmp_path, monkeypatch):
    def no_links(*_args):
        raise OSError(errno.EOPNOTSUPP, "Hard links unavailable")

    monkeypatch.setattr(media.os, "link", no_links)
    monkeypatch.setattr(media, "_run_command", lambda args, **_kwargs: _wav(args[-1]))
    destination = tmp_path / "track.wav"
    assert media.rip_cd_track("/dev/sr0", cd, destination) == destination
    media._validate_cd_wav(destination, cd)
    assert list(tmp_path.iterdir()) == [destination]


def test_media_fallback_cancel_preserves_cancellation_cause_and_reports_recovery(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app.helpers.atomic_file import FilePublicationCleanupError

    def no_links(*_args):
        raise OSError(errno.EOPNOTSUPP, "Hard links unavailable")

    monkeypatch.setattr(media.os, "link", no_links)
    staged, destination = tmp_path / "stage.wav", tmp_path / "track.wav"
    staged.write_bytes(b"x" * (2 * 1024 * 1024))
    with pytest.raises(FilePublicationCleanupError) as caught:
        media._publish_new_file(staged, destination,
                                cancel=lambda: destination.exists() and destination.stat().st_size > 0)
    assert not destination.exists()
    assert staged.exists()
    assert isinstance(caught.value.original_exception, FloppyOperationCancelled)
    retained, = tmp_path.glob(".aps_rollback_*/captured")
    assert retained.read_bytes() == b"x" * (1024 * 1024)
    assert str(retained) in caught.value.retained_paths
    assert str(retained) in str(caught.value)


def test_folder_snapshot_preserves_long_names_and_exact_catalog_bytes(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    expected = {"PSONG.MNG": b"opaque\r\ncatalog\xff", "pdisk.mng": b"album",
                "01 - Don't Know Why.mid": b"MThd\0untouched", "02 Other.MIDI": b"second"}
    for name, content in expected.items():
        (source / name).write_bytes(content)
    (source / "cover.jpg").write_bytes(b"not a song")
    original = {path.name: path.read_bytes() for path in source.iterdir()}
    destination = media.read_floppy_source(source, tmp_path / "snapshot")
    assert {path.name: path.read_bytes() for path in destination.iterdir()} == expected
    assert {path.name: path.read_bytes() for path in source.iterdir()} == original


def test_cancelled_snapshot_does_not_publish_or_touch_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.mid").write_bytes(b"original")
    cancelled = False

    def progress(*_args):
        nonlocal cancelled
        cancelled = True

    with pytest.raises(FloppyOperationCancelled):
        media.read_floppy_source(source, tmp_path / "snapshot", cancel=lambda: cancelled, progress=progress)
    assert list(tmp_path.iterdir()) == [source]
    assert (source / "a.mid").read_bytes() == b"original"


def test_snapshot_accepts_worker_cancellation_events(tmp_path, monkeypatch):
    source = tmp_path / "disk.img"
    source.write_bytes(b"image")
    cancelled = threading.Event()

    def loader(_path, *, cancel_callback, progress_callback):
        assert callable(cancel_callback)
        assert not cancel_callback()
        cancelled.set()
        assert cancel_callback()
        raise FloppyOperationCancelled("Cancelled")

    monkeypatch.setattr(media.FloppyImageSession, "load", loader)
    with pytest.raises(FloppyOperationCancelled):
        media.read_floppy_source(source, tmp_path / "snapshot", cancel=cancelled)
    assert not (tmp_path / "snapshot").exists()


def test_cd_apis_accept_pre_cancelled_worker_events(cd, tmp_path):
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(FloppyOperationCancelled):
        media.rip_cd_track("/dev/sr0", cd, tmp_path / "track.wav", cancel=cancelled)


def test_snapshot_rejects_source_changes_between_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.mid").write_bytes(b"original")
    (source / "b.mid").write_bytes(b"second")

    def progress(step, _total, _message):
        if step == 1:
            (source / "a.mid").write_bytes(b"changed")

    with pytest.raises(media.SmartPianoSoftMediaError, match="changed"):
        media.read_floppy_source(source, tmp_path / "snapshot", progress=progress)
    assert not (tmp_path / "snapshot").exists()


def test_snapshot_rejects_links_duplicate_case_and_nested_destination(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside.mid"
    outside.write_bytes(b"do not follow")
    try:
        (source / "song.mid").symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation is unavailable")
    with pytest.raises(media.SmartPianoSoftMediaError, match="not links"):
        media.read_floppy_source(source, tmp_path / "snapshot")
    (source / "song.mid").unlink()
    (source / "song.mid").write_bytes(b"song")
    with pytest.raises(media.SmartPianoSoftMediaError, match="outside"):
        media.read_floppy_source(source, source / "snapshot")


def test_image_snapshot_uses_session_and_always_cleans_up(tmp_path, monkeypatch):
    source = tmp_path / "disk.img"
    source.write_bytes(b"image")
    original = tmp_path / "song.mid"
    original.write_bytes(b"original midi")
    calls = []
    session = SimpleNamespace(
        list_entries=lambda: ImageListing([ImageEntry("SONG.MID", 13, 13)], 0, 512),
        extract_file=lambda path: original,
        _assert_source_unchanged=lambda: calls.append("identity checked"),
        cleanup=lambda: calls.append("cleaned"),
    )
    monkeypatch.setattr(media.FloppyImageSession, "load", lambda *_a, **_k: session)
    destination = media.read_floppy_source(source, tmp_path / "snapshot")
    assert (destination / "SONG.MID").read_bytes() == b"original midi"
    assert calls == ["identity checked", "cleaned"]
    assert source.read_bytes() == b"image"


@pytest.mark.parametrize("cancel_read", [False, True])
def test_greaseweazle_snapshot_keeps_read_progress_and_cancellation(tmp_path, monkeypatch, cancel_read):
    source = GreaseweazleFloppySource("COM42", "B", DISK_FORMAT_BY_KEY["ibm.720"], revs=2, retries=3)
    original = tmp_path / "original.mid"
    original.write_bytes(b"original midi")
    cancelled = threading.Event()
    progress, cleaned = [], []
    session = SimpleNamespace(
        list_entries=lambda: ImageListing([ImageEntry("SONG.MID", 13, 13)], 0, 512),
        extract_file=lambda _path: original,
        cleanup=lambda: cleaned.append(True),
    )

    def load(selected, *, cancel_callback, progress_callback):
        assert selected is source
        assert callable(cancel_callback) and not cancel_callback()
        progress_callback(4, 80, "Reading cylinder 4 via Greaseweazle")
        return session

    def report(step, total, message):
        progress.append((step, total, message))
        if cancel_read:
            cancelled.set()

    monkeypatch.setattr(media.sys, "platform", "win32")
    monkeypatch.setattr(media.FloppyImageSession, "load_greaseweazle", load)
    monkeypatch.setattr(media.FloppyImageSession, "load", lambda *_a, **_k: pytest.fail("Treated serial port as image"))
    destination = tmp_path / "snapshot"
    if cancel_read:
        with pytest.raises(FloppyOperationCancelled):
            media.read_floppy_source(source, destination, cancel=cancelled, progress=report)
        assert not destination.exists()
    else:
        assert media.read_floppy_source(source, destination, cancel=cancelled, progress=report) == destination
        assert (destination / "SONG.MID").read_bytes() == b"original midi"
    assert progress[0] == (4, 80, "Reading cylinder 4 via Greaseweazle")
    assert cleaned == [True]
    assert original.read_bytes() == b"original midi"
    assert not list(tmp_path.glob(".aps_source_*"))


def test_image_path_traversal_is_rejected_and_session_cleaned(tmp_path, monkeypatch):
    source = tmp_path / "disk.img"
    source.write_bytes(b"image")
    cleaned = []
    session = SimpleNamespace(
        list_entries=lambda: ImageListing([ImageEntry("../SONG.MID", 1, 1)], 0, 512),
        cleanup=lambda: cleaned.append(True),
    )
    monkeypatch.setattr(media.FloppyImageSession, "load", lambda *_a, **_k: session)
    with pytest.raises(media.SmartPianoSoftMediaError, match="unsafe"):
        media.read_floppy_source(source, tmp_path / "snapshot")
    assert cleaned == [True]
    assert not (tmp_path / "snapshot").exists()


def test_helpers_are_terminated_on_timeout(monkeypatch):
    process = SimpleNamespace(poll=lambda: None, pid=123)
    monkeypatch.setattr(media.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(media.os, "killpg", lambda *_args: None, raising=False)
    ticks = iter([0.0, 2.0])
    monkeypatch.setattr(media.time, "monotonic", lambda: next(ticks))
    terminated = []
    monkeypatch.setattr(media, "_terminate_process", lambda child: terminated.append(child))
    with pytest.raises(media.SmartPianoSoftMediaError, match="within"):
        media._run_command(["helper"], timeout=1)
    assert terminated == [process]


def test_helpers_are_terminated_when_cancelled(monkeypatch):
    process = SimpleNamespace(poll=lambda: None, pid=123)
    monkeypatch.setattr(media.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(media.os, "killpg", lambda *_args: None, raising=False)
    checks = iter([False, True])
    terminated = []
    monkeypatch.setattr(media, "_terminate_process", lambda child: terminated.append(child))
    with pytest.raises(FloppyOperationCancelled):
        media._run_command(["helper"], timeout=30, cancel=lambda: next(checks))
    assert terminated == [process]


def test_physical_cd_unsupported_platform_has_manual_fallback_message(monkeypatch):
    monkeypatch.setattr(media.sys, "platform", "win32")
    assert media.discover_cd_drives() == []
    with pytest.raises(media.SmartPianoSoftMediaError, match="pair existing audio"):
        media.read_cd_toc("D:")


def test_helper_dispatch_does_not_intercept_normal_startup():
    assert media.run_media_helper_from_argv(["app"]) is None
    assert media.run_media_helper_from_argv(["app", media.MEDIA_HELPER_ARG]) == 2


def _fake_cd_reader(monkeypatch, poll, *, seconds_per_poll=1):
    """An independently clocked reader whose writes and exit are test-controlled."""
    state = SimpleNamespace(now=0.0, processes=[], terminated=[], killed=[])

    class Reader:
        pid = 123
        returncode = None

        def __init__(self, args, **options):
            self.output = Path(args[-1])
            self.log = options["stdout"]
            self.polls = 0
            state.processes.append(self)

        def poll(self):
            self.polls += 1
            self.returncode = poll(self)
            return self.returncode

    def advance(_seconds):
        state.now += seconds_per_poll

    monkeypatch.setattr(media.subprocess, "Popen", Reader)
    monkeypatch.setattr(media.time, "monotonic", lambda: state.now)
    monkeypatch.setattr(media.time, "sleep", advance)
    monkeypatch.setattr(media.os, "killpg", lambda *args: state.killed.append(args), raising=False)
    monkeypatch.setattr(media, "_terminate_process", lambda child: state.terminated.append(child))
    return state


def test_stalled_cd_read_stops_without_progress_callback_and_retry_starts_fresh(cd, tmp_path, monkeypatch):
    def stalled(reader):
        if reader.polls == 1:
            reader.output.write_bytes(b"RIFF" + b"\0" * 100)
        # A verbose error-correction loop is not evidence of new audio.
        reader.log.write(b"retrying damaged sector\n")

    state = _fake_cd_reader(monkeypatch, stalled, seconds_per_poll=10)
    destination = tmp_path / "track.wav"
    with pytest.raises(media.CDReadError, match="no audio progress for 60 seconds"):
        media.rip_cd_track("/dev/sr0", cd, destination)
    assert state.now == 60
    assert state.terminated == state.processes
    assert not list(tmp_path.iterdir())
    failed_stage = state.processes[0].output

    def retry(args, **_options):
        assert Path(args[-1]) != failed_stage
        assert Path(args[-1]).read_bytes() == b""
        _wav(args[-1])

    monkeypatch.setattr(media, "_run_command", retry)
    assert media.rip_cd_track("/dev/sr0", cd, destination) == destination
    media._validate_cd_wav(destination, cd)
    assert list(tmp_path.iterdir()) == [destination]


def test_slow_cd_read_with_continuing_audio_progress_does_not_time_out(cd, tmp_path, monkeypatch):
    def progressing(reader):
        if reader.polls == 5:
            return 0
        if reader.polls == 4:
            _wav(reader.output)
        else:
            reader.output.write_bytes(b"\0" * (44 + 100 * reader.polls))

    state = _fake_cd_reader(monkeypatch, progressing, seconds_per_poll=45)
    destination = tmp_path / "track.wav"
    assert media.rip_cd_track("/dev/sr0", cd, destination) == destination
    assert state.now > media.CD_STALL_TIMEOUT
    assert not state.terminated


@pytest.mark.parametrize("change", ["disconnected", "replaced"])
def test_cd_device_loss_interrupts_running_reader_even_with_complete_wav(cd, tmp_path, monkeypatch, change):
    def reading(reader):
        _wav(reader.output)

    state = _fake_cd_reader(monkeypatch, reading)
    identities = []

    def identity(_device):
        identities.append(True)
        if len(identities) == 1:
            return ("drive", 1)
        if change == "disconnected":
            raise FileNotFoundError("unplugged")
        return ("replacement drive", 2)

    monkeypatch.setattr(media, "_device_identity", identity)
    with pytest.raises(media.CDReadError, match="unavailable|drive changed"):
        media.rip_cd_track("/dev/sr0", cd, tmp_path / "track.wav")
    assert state.now == 0
    assert state.terminated == state.processes
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["missing_device", "query_failed", "invalid_toc"])
def test_cd_track_list_read_failures_are_retryable(monkeypatch, failure):
    monkeypatch.setattr(media, "_linux_required", lambda: None)
    monkeypatch.setattr(media, "_cdparanoia", lambda: "reader")

    def identity(_device):
        if failure == "missing_device":
            raise OSError(errno.ENODEV, "drive unplugged")
        return ("drive", 1)

    def query(*_args, **_options):
        if failure == "query_failed":
            raise media.SmartPianoSoftMediaError("drive not ready")
        return "No readable audio table"

    monkeypatch.setattr(media, "_device_identity", identity)
    monkeypatch.setattr(media, "_run_command", query)
    with pytest.raises(media.CDReadError):
        media.read_cd_toc("/dev/sr0")


@pytest.mark.parametrize("reader_exit", [0, 1])
def test_incomplete_cd_read_is_retryable_even_when_reader_reports_success(cd, tmp_path, monkeypatch, reader_exit):
    def incomplete(reader):
        _wav(reader.output)
        reader.output.write_bytes(reader.output.read_bytes()[:-4])
        reader.log.write(b"unrecoverable read error")
        return reader_exit

    _fake_cd_reader(monkeypatch, incomplete)
    with pytest.raises(media.CDReadError):
        media.rip_cd_track("/dev/sr0", cd, tmp_path / "track.wav")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("diagnostic,code", [
    ("No space left on device", errno.ENOSPC),
    ("Disk quota exceeded", getattr(errno, "EDQUOT", errno.ENOSPC)),
])
def test_reader_destination_failure_is_not_offered_as_cd_retry(cd, tmp_path, monkeypatch, diagnostic, code):
    def failed(reader):
        reader.log.write(b"old progress log\n" * 100000)
        reader.log.write(diagnostic.encode())
        return 1

    _fake_cd_reader(monkeypatch, failed)
    with pytest.raises(OSError) as failure:
        media.rip_cd_track("/dev/sr0", cd, tmp_path / "track.wav")
    assert failure.value.errno == code
    assert not list(tmp_path.iterdir())


def test_reader_error_retains_final_diagnostic_after_large_log(cd, tmp_path, monkeypatch):
    def failed(reader):
        reader.log.write(b"old progress log\n" * 100000)
        reader.log.write(b"the drive was disconnected")
        return 1

    _fake_cd_reader(monkeypatch, failed)
    with pytest.raises(media.CDReadError, match="the drive was disconnected"):
        media.rip_cd_track("/dev/sr0", cd, tmp_path / "track.wav")
    assert not list(tmp_path.iterdir())


def test_cancellation_stops_running_cd_reader_and_removes_partial_track(cd, tmp_path, monkeypatch):
    cancel = threading.Event()

    def reading(reader):
        reader.output.write_bytes(b"incomplete audio")
        cancel.set()

    state = _fake_cd_reader(monkeypatch, reading)
    with pytest.raises(FloppyOperationCancelled):
        media.rip_cd_track("/dev/sr0", cd, tmp_path / "track.wav", cancel=cancel)
    assert state.terminated == state.processes
    assert not list(tmp_path.iterdir())


def test_failed_process_group_shutdown_does_not_hide_cancellation(monkeypatch):
    process = SimpleNamespace(poll=lambda: None, pid=123)
    monkeypatch.setattr(media.subprocess, "Popen", lambda *_a, **_k: process)

    def failed_kill(*_args):
        raise PermissionError("cannot terminate process group")

    monkeypatch.setattr(media.os, "killpg", failed_kill, raising=False)
    checks = iter([False, True])
    terminated = []
    monkeypatch.setattr(media, "_terminate_process", lambda child: terminated.append(child))
    with pytest.raises(FloppyOperationCancelled):
        media._run_command(["helper"], timeout=30, cancel=lambda: next(checks))
    assert terminated == [process]


@pytest.mark.skipif(os.name == "nt", reason="CD ingestion and POSIX process groups are Linux-specific")
def test_actual_reader_is_reaped_after_timeout(monkeypatch):
    processes = []
    popen = subprocess.Popen

    def launch(*args, **options):
        process = popen(*args, **options)
        processes.append(process)
        return process

    monkeypatch.setattr(media.subprocess, "Popen", launch)
    started = time.monotonic()
    try:
        with pytest.raises(media.SmartPianoSoftMediaError, match="within"):
            media._run_command(
                [sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1,
            )
        assert processes[0].poll() is not None
        assert time.monotonic() - started < 5
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
