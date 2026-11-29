"""Protection evidence remains visible independently of consent and read phase."""

from types import SimpleNamespace

import pytest

from aps_midi_prep_tool_app import disk_session_worker as workers, floppy_image as image
from aps_midi_prep_tool_app.eseq_pianodir import build_pianodir_bytes
from aps_midi_prep_tool_app.read_progress import ReadProgressMessage
from test_disk_yamaha_consent import _session
from test_floppy_targeted_read import _blank, _device, _set_fat
from test_smart_pianosoft import _pdisk_bytes


USB_PROTECTION = "Possible Yamaha-protected disk recognized; creating working copy..."
GW_PROTECTION = "Reading T0.0 (1/160)... Yamaha copy protection?"


@pytest.mark.parametrize("message", [USB_PROTECTION, GW_PROTECTION])
def test_observed_protection_is_reported_once_before_any_consent(qt_application, message):
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    worker.yamaha_consent_required = True
    events = []
    worker.yamahaProtectionDetected.connect(lambda: events.append("detected"))
    worker.readPhaseChanged.connect(lambda phase: events.append(phase))
    worker.progressChanged.connect(lambda *_args: events.append("progress"))

    def approve(request):
        events.append("consent")
        request.resolve(True)

    worker.yamahaConsentRequested.connect(approve)
    worker._emit_progress(0, 100, ReadProgressMessage("Inspecting...", "inspect"))
    worker._emit_progress(10, 100, message)
    worker._emit_progress(25, 100, ReadProgressMessage("Reading...", "read"))
    worker._emit_progress(30, 100, message)
    assert events.count("detected") == 1
    assert events.index("inspect") < events.index("detected") < events.index("read")
    if message == GW_PROTECTION:
        assert events.count("consent") == 1
        assert events.index("detected") < events.index("consent")
    else:
        # USB consent still occurs after the completed session is classified.
        assert "consent" not in events


@pytest.mark.parametrize("message", [
    "Reading first track; checking possible Yamaha copy protection...",
    "Reading T0.0 (1/160)... checking possible Yamaha copy protection",
    "No Yamaha copy-protection repair needed.",
    "Fast floppy read: FAT12 boot sector recognized...",
])
def test_checking_is_not_detection(qt_application, message):
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    detected = []
    worker.yamahaProtectionDetected.connect(lambda: detected.append(True))
    worker._emit_progress(1, 100, message)
    assert not detected


def test_fast_usb_read_reports_protection_during_inspection(tmp_path, monkeypatch, qt_application):
    _source, data, geometry = _blank(tmp_path)
    _set_fat(data, geometry, 2, 0xFFF)
    data[geometry.root_offset:geometry.root_offset + 32] = image._dos_directory_entry(b"SONG    MID", 2, 4)
    start = image._cluster_offset(geometry, 2)
    data[start:start + 4] = b"SONG"
    data[:512] = bytes(512)
    device = _device(monkeypatch, data, set())
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    phases, detections = [], []
    worker.readPhaseChanged.connect(phases.append)
    worker.yamahaProtectionDetected.connect(lambda: detections.append((phases[-1], list(device.calls))))

    image._read_floppy_device_fast_image(
        "mock", tmp_path / "working.img", len(data), progress_callback=worker._emit_progress,
    )

    assert phases == ["inspect", "read", "organize"]
    assert len(detections) == 1
    phase, calls = detections[0]
    assert phase == "inspect"
    assert calls and not any(offset == start for offset, _size in calls)


@pytest.mark.parametrize("boot_repaired,catalog,sector_map,expected", [
    (False, "PIANODIR.FIL", False, False),
    (False, "PSONG.MNG", False, False),
    (True, "SONG.MID", False, False),
    (True, "PIANODIR.FIL", False, True),
    (True, "PSONG.MNG", False, True),
    (False, "SONG.MID", True, True),
])
def test_late_session_evidence_is_independent_of_remembered_consent(
    qt_application, boot_repaired, catalog, sector_map, expected,
):
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    detected, phases = [], []
    worker.yamahaProtectionDetected.connect(lambda: detected.append(True))
    worker.readPhaseChanged.connect(phases.append)
    listing = image.ImageListing([image.ImageEntry(catalog, 0, 0)], 0, 512)
    session = SimpleNamespace(
        source_boot_sector_repaired=boot_repaired,
        gw_sector_reports=[{"sector_map": {"expected_yamaha_protection": 1}}] if sector_map else [],
        extract_file=lambda name: (
            "missing-optional-album-catalog" if name.casefold() == "pianodir.fil"
            else pytest.fail("Remembered consent must not parse Smart fingerprints")
        ),
    )
    worker._confirm_yamaha_session(session, listing)
    worker._confirm_yamaha_session(session, listing)
    assert detected == ([True] if expected else [])
    assert not phases  # Late detection must not rewind the read phase.
    assert session._yamaha_consent_granted is True


def test_smart_fingerprints_without_protection_do_not_set_indicator(qt_application, tmp_path):
    session, listing, _cleaned = _session(tmp_path, smart=True)
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    worker.yamaha_consent_required = True
    detected, requests = [], []
    worker.yamahaProtectionDetected.connect(lambda: detected.append(True))

    def approve(request):
        requests.append(request)
        request.resolve(True)

    worker.yamahaConsentRequested.connect(approve)
    worker._confirm_yamaha_session(session, listing)
    assert len(requests) == 1
    assert not detected


@pytest.mark.parametrize("already_accepted", [False, True])
def test_capture_sector_evidence_remains_available_after_agreement(
    qt_application, tmp_path, monkeypatch, already_accepted,
):
    worker = workers.DiskSessionLoadWorker("floppy_gw_capture_only", object())
    worker.yamaha_consent_required = already_accepted
    worker._yamaha_consent_accepted = already_accepted
    detected, requests = [], []
    worker.yamahaProtectionDetected.connect(lambda: detected.append(True))
    worker.yamahaConsentRequested.connect(requests.append)
    monkeypatch.setattr(workers.FloppyImageSession, "load", lambda *_a, **_k: pytest.fail("Extra capture classification"))
    sector_map = {"expected_yamaha_protection": 1}
    worker._confirm_yamaha_capture(str(tmp_path / "capture.img"), sector_map)
    worker._confirm_yamaha_capture(str(tmp_path / "capture.img"), sector_map)
    assert detected == [True]
    assert not requests


def test_capture_boot_evidence_is_reported_before_consent(qt_application, tmp_path, monkeypatch):
    session, _listing, cleaned = _session(tmp_path)
    worker = workers.DiskSessionLoadWorker("floppy_usb", object())
    worker.yamaha_consent_required = True
    events = []
    worker.yamahaProtectionDetected.connect(lambda: events.append("detected"))

    def approve(request):
        events.append("consent")
        request.resolve(True)

    worker.yamahaConsentRequested.connect(approve)
    monkeypatch.setattr(workers.FloppyImageSession, "load", lambda *_args, **_kwargs: session)
    worker._confirm_yamaha_capture(str(tmp_path / "capture.img"), {"boot_sector_reconstructed": True})
    assert events == ["detected", "consent"]
    assert cleaned == [True]


def test_cancelled_worker_does_not_report_new_evidence(qt_application):
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    detected = []
    worker.yamahaProtectionDetected.connect(lambda: detected.append(True))
    worker.cancel()
    with pytest.raises(image.FloppyOperationCancelled):
        worker._emit_progress(10, 100, USB_PROTECTION)
    assert not detected


@pytest.mark.parametrize("protected_boot", [False, True])
@pytest.mark.parametrize("name,attr,expected", [
    (b"PIANODIRFIL", 0x20, True),
    (b"PDISK   MNG", 0x20, True),
    (b"pSong   mNg", 0x20, True),
    (b"MUSIC   DIR", 0x20, False),
    (b"SONG    MID", 0x20, False),
    (b"PIANODIRFIL", 0x10, False),
])
def test_fast_usb_catalog_confirmation_precedes_file_data(
    tmp_path, monkeypatch, qt_application, protected_boot, name, attr, expected,
):
    _source, data, geometry = _blank(tmp_path)
    _set_fat(data, geometry, 2, 0xFFF)
    size = 0 if attr & 0x10 else 4
    data[geometry.root_offset:geometry.root_offset + 32] = image._dos_directory_entry(name, 2, size, attr)
    start = image._cluster_offset(geometry, 2)
    data[start:start + geometry.cluster_size] = bytes(geometry.cluster_size)
    if protected_boot:
        data[:512] = bytes(512)
    device = _device(monkeypatch, data, set())
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    phases, confirmations, evidence = [], [], []
    worker.readPhaseChanged.connect(phases.append)
    worker.yamahaPianoSoftConfirmed.connect(
        lambda title: confirmations.append((title, phases[-1], list(device.calls)))
    )

    def progress(step, total, message):
        if getattr(message, "yamaha_pianosoft_confirmed", False):
            evidence.append(message)
        worker._emit_progress(step, total, message)

    image._read_floppy_device_fast_image(
        "mock", tmp_path / "working.img", len(data), progress_callback=progress,
    )
    assert phases == ["inspect", "read", "organize"]
    assert len(confirmations) == len(evidence) == int(expected)
    if expected:
        title, phase, calls = confirmations[0]
        assert title == "" and phase == "inspect"
        assert not any(offset == start for offset, _size in calls)
        assert isinstance(evidence[0], str) and evidence[0].read_phase is None


@pytest.mark.parametrize("path,is_directory,expected", [
    ("PIANODIR.FIL", False, True),
    ("pDisk.mNg", False, True),
    ("PSONG.MNG", False, True),
    ("MUSIC.DIR", False, False),
    ("PIANODIR.FIL", True, False),
    ("PSONG.MNG", True, False),
    ("ALBUMS", True, False),
    ("ARCHIVE/PIANODIR.FIL", False, False),
])
def test_session_catalog_confirmation_uses_actual_root_files(qt_application, tmp_path, path, is_directory, expected):
    worker = workers.DiskSessionLoadWorker("floppy_gw", object())
    confirmations, phases = [], []
    worker.yamahaPianoSoftConfirmed.connect(confirmations.append)
    worker.readPhaseChanged.connect(phases.append)
    listing = image.ImageListing([image.ImageEntry(path, 0, 0, is_directory=is_directory)], 0, 512)
    session = SimpleNamespace(extract_file=lambda _name: str(tmp_path / "absent-optional-catalog"))
    worker._confirm_yamaha_session(session, listing)
    worker._confirm_yamaha_session(session, listing)
    assert confirmations == ([""] if expected else [])
    assert not phases


@pytest.mark.parametrize("catalog", ["PIANODIR.FIL", "pDisk.mNg"])
def test_album_metadata_upgrades_confirmation_without_duplicate_signals(qt_application, tmp_path, catalog):
    title = "Evening Album"
    payload = (build_pianodir_bytes([], disk_title=title) if catalog == "PIANODIR.FIL"
               else _pdisk_bytes("  " + title + "  "))
    source = tmp_path / catalog
    source.write_bytes(payload)
    listing = image.ImageListing([image.ImageEntry(catalog, len(payload), len(payload))], 0, 512)
    session = SimpleNamespace(extract_file=lambda _name: str(source))
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    confirmations, protection = [], []
    worker.yamahaPianoSoftConfirmed.connect(confirmations.append)
    worker.yamahaProtectionDetected.connect(lambda: protection.append(True))
    worker._emit_progress(10, 100, ReadProgressMessage("Reading file map...", yamaha_pianosoft_confirmed=True))
    worker._confirm_yamaha_session(session, listing)
    worker._confirm_yamaha_session(session, listing)
    worker._emit_progress(20, 100, ReadProgressMessage("Reading file map...", yamaha_pianosoft_confirmed=True))
    assert confirmations == ["", title]
    assert not protection


@pytest.mark.parametrize("catalog,payload", [
    ("PIANODIR.FIL", b"malformed"),
    ("PIANODIR.FIL", bytes(500)),
    ("PDISK.MNG", b"malformed"),
    ("PDISK.MNG", _pdisk_bytes("")),
    ("PIANODIR.FIL", build_pianodir_bytes([])),
    ("PSONG.MNG", b"The song catalog does not contain the album title"),
])
def test_invalid_or_missing_album_keeps_plain_confirmation(qt_application, tmp_path, catalog, payload):
    source = tmp_path / catalog
    source.write_bytes(payload)
    listing = image.ImageListing([image.ImageEntry(catalog, len(payload), len(payload))], 0, 512)
    session = SimpleNamespace(extract_file=lambda _name: str(source))
    worker = workers.DiskSessionLoadWorker("floppy_usb", "A:")
    confirmations = []
    worker.yamahaPianoSoftConfirmed.connect(confirmations.append)
    worker._confirm_yamaha_session(session, listing)
    assert confirmations == [""]
