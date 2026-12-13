import datetime
import errno
import hashlib
import json
import math
import ntpath
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from bisect import bisect_right
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field

from .read_progress import ReadProgressMessage, YAMAHA_PIANOSOFT_CATALOG_NAMES

from .eseq_pianodir import (
    ESEQ_VARIANT_CLAVINOVA,
    ESEQ_VARIANT_DISKLAVIER,
    ESEQ_ORDER_KEY_SIZE,
    CLAVINOVA_MUSICDIR_MAX_TRACKS,
    MUSICDIR_FILENAME,
    PIANODIR_COUNT_OFFSET,
    PIANODIR_FILENAME,
    PIANODIR_HEADER,
    PIANODIR_MAX_TRACKS,
    PIANODIR_TARGET_FILE_SIZE,
    PIANODIR_TRACK_SIZE,
    PIANODIR_TRACK_SOURCE_START,
    PIANODIR_TRACK_SOURCE_END,
    PianodirTrackEntry,
    build_eseq_directory_subset,
    build_music_dir_bytes,
    build_pianodir_bytes,
    build_eseq_order_key_from_path,
    dos_filename_key,
    decode_dos83_name,
    is_clavinova_mda_bytes,
    is_clavinova_mda_file,
    is_eseq_bytes,
    is_eseq_directory_path,
    is_pianodir_path,
    parse_music_dir,
    parse_pianodir_metadata,
    read_eseq_order_key_from_file,
    update_eseq_order_key,
)
from .eseq_converter import (
    CLAVINOVA_MDA_HEADER_SIZE, EseqConversionError, _eseq_event_stream_start,
    _legacy_eseq_recovery_end, _validated_eseq_stop, is_eseq_file,
)
from .dos83_renamer import is_dos83_filename
from .midi_metadata import (
    read_first_title_from_midi,
    extract_eseq_title_from_file,
    has_eseq_title_metadata,
    is_midi_file,
    update_eseq_title_to_path,
    update_midi_title_to_path,
)
from .smart_pianosoft import (
    SMART_PIANOSOFT_DISK_CATALOG_NAME, SMART_PIANOSOFT_SONG_CATALOG_NAME,
    build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
    parse_smart_pianosoft_song_catalog,
)
from .yamaha_catalogs import yamaha_metadata_from_pianodir_bytes
from .additional_formats import electone_mdr_to_midi, pianodisc_system3
from .subprocess_utils import WindowsProcessTreeWaiter, windows_subprocess_kwargs
from .helpers.atomic_file import publish_new_file
from . import floppy_save_recovery, windows_fat_directory, windows_media_guard, windows_write_guard


class FloppyImageError(Exception):
    """Raised when a floppy image cannot be loaded or edited."""

    def __init__(self, message="", *, winerror=None):
        super().__init__(message)
        if winerror is not None:
            self.winerror = int(winerror)


class FloppyDependencyError(FloppyImageError):
    """A required application helper is unavailable; media recovery cannot fix it."""


class ImageSessionRefreshError(FloppyImageError):
    """The source was saved but the editing session must be reopened."""


UNREADABLE_IMAGE_WARNING = (
    "Some sectors could not be read. Songs may be damaged. "
    "Keep the original and use Save As Image to create a separate copy."
)
IMAGE_RELOAD_WARNING = (
    "The image was saved, but the working copy could not be refreshed. "
    "Reopen the saved image before making further changes."
)


class FloppyWorkingCopyError(FloppyImageError):
    """Acquired bytes could not be saved locally; rereading sectors cannot fix it."""

    def __init__(self, output_path, error):
        directory = os.path.dirname(os.path.abspath(output_path))
        directory_exists = os.path.isdir(directory)
        self.working_copy_details = {
            "output_path": os.fspath(output_path),
            "directory_exists": directory_exists,
            "error": _read_failure_record(error),
        }
        reason = (
            "The local temporary working folder is no longer available."
            if not directory_exists else "The local working image could not be saved."
        )
        super().__init__(
            f"{reason} Check the computer's temporary storage and try Read Floppy again. "
            f"The floppy was not changed by this read.\n\nDetails: {error}"
        )


class AmbiguousDosFilenameError(FloppyImageError):
    """A filename cannot safely identify a single FAT directory entry."""


class _Fat12CorruptionError(FloppyImageError):
    """Known FAT corruption must not be bypassed by another image reader."""


class _Fat12DirectoryCorruptionError(_Fat12CorruptionError):
    """A directory chain is corrupt or overlaps another directory."""


class _Fat12ClusterBoundsError(_Fat12CorruptionError):
    """A cluster lies outside the data area, including on contiguous MDR disks."""


class _Fat12RecoveryAmbiguityError(_Fat12CorruptionError):
    """Viable FAT copies or catalog matches recover conflicting file contents."""


class FloppyOperationCancelled(FloppyImageError):
    """Raised when the user cancels a long floppy operation."""


class FloppyCaptureReadError(FloppyImageError):
    """An exact capture failed; logical recovery requires a separate choice."""

    def __init__(self, message, *, diagnostics=None):
        super().__init__(message)
        self.diagnostics = dict(diagnostics or {})


class GreaseweazleConversionError(FloppyImageError):
    """Raised when a Greaseweazle image conversion reports sector failures."""

    def __init__(
        self,
        message,
        *,
        sector_map=None,
        disk_format=None,
        capture_path="",
        reason="",
        suggested_format=None,
        details=None,
    ):
        super().__init__(message)
        self.sector_map = sector_map or {}
        self.disk_format = disk_format
        self.capture_path = capture_path or ""
        self.reason = reason or ("sector_failure" if self.sector_map.get("has_failures") else "")
        self.suggested_format = suggested_format
        self.details = details or {}


class BlankDiskImageError(FloppyImageError):
    """Raised when a converted image has no usable filesystem or recoverable Yamaha data."""

    def __init__(self, message, *, disk_format=None, sector_map=None, source_path=""):
        super().__init__(message)
        self.disk_format = disk_format
        self.sector_map = sector_map or {}
        self.source_path = source_path or ""


class ConvertedImageFormatMismatchError(FloppyImageError):
    """Raised when a converted image's boot sector points to another disk format."""

    def __init__(self, message, *, suggested_format=None, hinted_label=""):
        super().__init__(message)
        self.suggested_format = suggested_format
        self.hinted_label = hinted_label or ""


class FastFloppyReadError(FloppyImageError):
    """Raised when the file-level floppy reader cannot be used."""

    def __init__(self, message, *, fallback_allowed=False):
        super().__init__(message)
        self.fallback_allowed = bool(fallback_allowed)


class _FloppyReadStalled(FastFloppyReadError):
    """Stop a stalled read without starting another pass or filling it with zeros."""


class FloppyRecoveryError(FloppyImageError):
    """Raised when recovery fails with structured disk-level diagnostics."""

    def __init__(self, message, *, diagnostics=None):
        super().__init__(message)
        self.diagnostics = dict(diagnostics or {})


class _RecoveryReadDeadlineExceeded(FloppyImageError):
    """Raised when a bounded physical-floppy read reaches its deadline."""


def _raise_if_cancelled(cancel_callback=None):
    if cancel_callback is not None and cancel_callback():
        raise FloppyOperationCancelled("Operation cancelled.")


def _host_file_is_eseq(path):
    return os.path.isfile(path) and is_eseq_file(path) and has_eseq_title_metadata(path)


def _normalized_eseq_variant(eseq_variant):
    if eseq_variant == ESEQ_VARIANT_CLAVINOVA:
        return ESEQ_VARIANT_CLAVINOVA
    return ESEQ_VARIANT_DISKLAVIER


def _host_file_matches_eseq_variant(path, eseq_variant):
    if not _host_file_is_eseq(path):
        return False
    return is_clavinova_mda_file(path) == (
        _normalized_eseq_variant(eseq_variant) == ESEQ_VARIANT_CLAVINOVA
    )


def _eseq_directory_filename_for_variant(eseq_variant):
    return MUSICDIR_FILENAME if _normalized_eseq_variant(eseq_variant) == ESEQ_VARIANT_CLAVINOVA else PIANODIR_FILENAME


@dataclass(frozen=True)
class DiskFormat:
    key: str
    label: str
    size_bytes: int


@dataclass(frozen=True)
class ImageEntry:
    path: str
    size: int
    packed_size: int
    attributes: str = ""
    modified_time: float | None = None
    is_directory: bool = False
    short_name_bytes: bytes = b""
    # Empty for readers that do not report allocation provenance.
    allocation_source: str = ""
    allocation_note: str = ""

    @property
    def name(self):
        return os.path.basename(self.path)

    @property
    def directory(self):
        return os.path.dirname(self.path).replace("\\", "/")


@dataclass(frozen=True)
class ImageListing:
    entries: list[ImageEntry]
    free_space: int
    cluster_size: int


@dataclass(frozen=True)
class YamahaRepairResult:
    note: str
    changed: bool
    # Records boot-sector repair specifically; other recovery can also set changed.
    boot_sector_repaired: bool = False


@dataclass(frozen=True)
class RecoveredFile:
    image_path: str
    data: bytes
    kind: str
    source_offset: int = -1
    origin: str = ""
    source_entry_offset: int = -1
    validation_error: str = field(init=False, default="")

    def __post_init__(self):
        if self.kind == "MIDI":
            object.__setattr__(self, "validation_error", _midi_recovery_validation_error(self.data))


@dataclass(frozen=True)
class Fat12Geometry:
    bytes_per_sector: int
    sectors_per_cluster: int
    reserved_sectors: int
    num_fats: int
    root_entries: int
    total_sectors: int
    sectors_per_fat: int

    @property
    def root_dir_sectors(self):
        return int(math.ceil((self.root_entries * 32) / self.bytes_per_sector))

    @property
    def fat_offset(self):
        return self.reserved_sectors * self.bytes_per_sector

    @property
    def fat_size(self):
        return self.sectors_per_fat * self.bytes_per_sector

    @property
    def fat_area_size(self):
        return self.num_fats * self.fat_size

    @property
    def root_offset(self):
        return (self.reserved_sectors + self.num_fats * self.sectors_per_fat) * self.bytes_per_sector

    @property
    def root_size(self):
        return self.root_dir_sectors * self.bytes_per_sector

    @property
    def data_offset(self):
        return self.root_offset + self.root_size

    @property
    def cluster_size(self):
        return self.sectors_per_cluster * self.bytes_per_sector

    @property
    def total_size(self):
        return self.total_sectors * self.bytes_per_sector


@dataclass(frozen=True)
class FloppyDriveInfo:
    path: str
    size_bytes: int
    transport: str = ""
    model: str = ""
    label: str = ""
    mountpoints: tuple[str, ...] = ()

    @property
    def disk_format(self):
        return DISK_FORMAT_BY_SIZE.get(self.size_bytes)

    @property
    def display_name(self):
        parts = [self.path]
        if self.disk_format is not None:
            parts.append(self.disk_format.label)
        elif self.size_bytes <= 0:
            parts.append("size unknown")
        else:
            parts.append(display_bytes(self.size_bytes))
        if self.transport:
            parts.append(self.transport.upper())
        if self.model:
            parts.append(self.model.strip())
        if self.label:
            parts.append(f"Label: {self.label.strip()}")
        mounted = [mount for mount in self.mountpoints if mount]
        if mounted:
            parts.append(f"Mounted: {', '.join(mounted)}")
        return " - ".join(parts)


@dataclass(frozen=True)
class FloppyRecoverySource:
    drive_info: FloppyDriveInfo
    disk_format: DiskFormat

    @property
    def display_name(self):
        return f"{self.drive_info.path} ({self.disk_format.label})"


@dataclass(frozen=True)
class GreaseweazleDeviceInfo:
    path: str
    label: str = ""

    @property
    def display_name(self):
        if self.label:
            return f"{self.label} - {self.path}"
        return self.path


@dataclass(frozen=True)
class GreaseweazleFloppySource:
    device_path: str
    drive: str
    disk_format: DiskFormat
    archival_quality: bool = False
    revs: int = 0
    retries: int = 0
    capture_save_path: str = ""
    capture_output_ext: str = ""
    capture_replace_existing: bool = False

    @property
    def display_name(self):
        detail = self.disk_format.label
        if self.archival_quality:
            detail += ", raw SCP"
        elif self.capture_output_ext:
            detail += f", save {self.capture_output_ext.upper()}"
        extras = []
        if self.revs > 0:
            extras.append(f"{self.revs} revs")
        if self.retries > 0:
            extras.append(f"{self.retries} retries")
        if extras:
            detail += ", " + ", ".join(extras)
        return f"Greaseweazle {self.drive} on {self.device_path} ({detail})"


@dataclass(frozen=True)
class GreaseweazleCapture:
    gw_source: GreaseweazleFloppySource
    capture_path: str
    temp_dir: str
    sector_map: dict | None = None

    def cleanup(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)


@dataclass(frozen=True)
class ImageLoadSource:
    path: str
    disk_format: DiskFormat | None = None

    @property
    def display_name(self):
        name = os.path.basename(self.path)
        if self.disk_format is None:
            return f"{name} (autodetect)"
        return f"{name} ({self.disk_format.label})"


@dataclass(frozen=True)
class ImageRecoverySource:
    path: str
    disk_format: DiskFormat | None = None

    @property
    def display_name(self):
        name = os.path.basename(self.path)
        if self.disk_format is None:
            return f"{name} (autodetect)"
        return f"{name} ({self.disk_format.label})"


DISK_FORMATS = [
    DiskFormat("ibm.720", "IBM 720K DD", 737280),
    DiskFormat("ibm.800", "IBM 800K DD", 819200),
    DiskFormat("ibm.1440", "IBM 1.44M HD", 1474560),
    DiskFormat("ibm.1200", "IBM 1.2M HD", 1228800),
    DiskFormat("ibm.360", "IBM 360K DD", 368640),
    DiskFormat("ibm.320", "IBM 320K DD", 327680),
    DiskFormat("ibm.180", "IBM 180K", 184320),
    DiskFormat("ibm.160", "IBM 160K", 163840),
    DiskFormat("ibm.2880", "IBM 2.88M ED", 2949120),
]

DISK_FORMAT_BY_SIZE = {fmt.size_bytes: fmt for fmt in DISK_FORMATS}
DISK_FORMAT_BY_KEY = {fmt.key: fmt for fmt in DISK_FORMATS}
MAX_FLOPPY_DRIVE_BYTES = 100 * 1024 * 1024

NON_FAT_GW_FORMATS = [
    DiskFormat("mac.800", "Macintosh 800K GCR/HFS", 819200),
]

GW_IMAGE_FORMATS = DISK_FORMATS + NON_FAT_GW_FORMATS
GW_FORMAT_BY_KEY = {fmt.key: fmt for fmt in GW_IMAGE_FORMATS}
NON_FAT_GW_FORMAT_BY_KEY = {fmt.key: fmt for fmt in NON_FAT_GW_FORMATS}
SCP_DISK_TYPE_MACINTOSH = 0x80
NON_FAT_GW_FORMAT_BY_SCP_TYPE = {
    SCP_DISK_TYPE_MACINTOSH: NON_FAT_GW_FORMAT_BY_KEY["mac.800"],
}

DISK_FORMAT_TRACK_LAYOUTS = {
    "ibm.160": {"cylinders": 40, "heads": 1, "sectors_per_track": 8},
    "ibm.180": {"cylinders": 40, "heads": 1, "sectors_per_track": 9},
    "ibm.320": {"cylinders": 40, "heads": 2, "sectors_per_track": 8},
    "ibm.360": {"cylinders": 40, "heads": 2, "sectors_per_track": 9},
    "ibm.720": {"cylinders": 80, "heads": 2, "sectors_per_track": 9},
    "ibm.800": {"cylinders": 80, "heads": 2, "sectors_per_track": 10},
    "ibm.1200": {"cylinders": 80, "heads": 2, "sectors_per_track": 15},
    "ibm.1440": {"cylinders": 80, "heads": 2, "sectors_per_track": 18},
    "ibm.2880": {"cylinders": 80, "heads": 2, "sectors_per_track": 36},
}

RAW_IMAGE_EXTENSIONS = {"bin", "img", "ima", "vfd"}
DIRECT_FLOPPY_IMAGE_EXTENSIONS = RAW_IMAGE_EXTENSIONS | {"hfe"}
HFE_SIGNATURE = b"HXCPICFE"
HFE_TRACK_ENCODING_OFFSET = 0x0B
HFE_FLOPPY_INTERFACE_OFFSET = 0x10
HFE_ENCODING_ISOIBM_MFM = 0x00
HFE_INTERFACE_IBMPC_DD = 0x00
HFE_INTERFACE_IBMPC_HD = 0x01
HFE_INTERFACE_IBMPC_ED = 0x08
# HFE interface modes encode density separately from the track bitrate.
# https://hxc2001.com/floppy_drive_emulator/HFE-file-format.html
HFE_IBMPC_INTERFACE_BY_FORMAT = {
    "ibm.160": HFE_INTERFACE_IBMPC_DD,
    "ibm.180": HFE_INTERFACE_IBMPC_DD,
    "ibm.320": HFE_INTERFACE_IBMPC_DD,
    "ibm.360": HFE_INTERFACE_IBMPC_DD,
    "ibm.720": HFE_INTERFACE_IBMPC_DD,
    "ibm.800": HFE_INTERFACE_IBMPC_DD,
    "ibm.1200": HFE_INTERFACE_IBMPC_HD,
    "ibm.1440": HFE_INTERFACE_IBMPC_HD,
    "ibm.2880": HFE_INTERFACE_IBMPC_ED,
}

SUPPORTED_IMAGE_EXTENSIONS = {
    "a2r",
    "adf",
    "ads",
    "adm",
    "adl",
    "bin",
    "ctr",
    "d1m",
    "d2m",
    "d4m",
    "d64",
    "d71",
    "d81",
    "d88",
    "dcp",
    "dim",
    "dmk",
    "do",
    "dsd",
    "dsk",
    "edsk",
    "fd",
    "fdi",
    "hdm",
    "hfe",
    "ima",
    "img",
    "imd",
    "ipf",
    "mgt",
    "msa",
    "nfd",
    "nsi",
    "po",
    "raw",
    "sf7",
    "scp",
    "ssd",
    "st",
    "td0",
    "vfd",
    "xdf",
}

PREFERRED_OUTPUT_EXTENSIONS = [
    ("bin", "BIN raw sector image"),
    ("img", "IMG (Gotek) raw sector image"),
    ("hfe", "HFE (Nalbantov) image"),
    ("ima", "IMA raw sector image"),
    ("dsk", "DSK image"),
    ("st", "ST image"),
    ("adf", "ADF image"),
    ("adm", "ADM image"),
    ("adl", "ADL image"),
    ("ads", "ADS image"),
    ("d1m", "D1M image"),
    ("d2m", "D2M image"),
    ("d4m", "D4M image"),
    ("d88", "D88 image"),
    ("dim", "DIM image"),
    ("dmk", "DMK image"),
    ("do", "DO image"),
    ("dsd", "DSD image"),
    ("edsk", "EDSK image"),
    ("fdi", "FDI image"),
    ("hdm", "HDM image"),
    ("fd", "FD image"),
    ("imd", "IMD image"),
    ("mgt", "MGT image"),
    ("msa", "MSA image"),
    ("nfd", "NFD image"),
    ("nsi", "NSI image"),
    ("po", "PO image"),
    ("raw", "RAW image"),
    ("sf7", "SF7 image"),
    ("scp", "SCP image"),
    ("ssd", "SSD image"),
    ("td0", "TD0 image"),
    ("xdf", "XDF image"),
]

MFORMAT_SIZE_OPTIONS = {
    "ibm.160": ("-f", "160"),
    "ibm.180": ("-f", "180"),
    "ibm.320": ("-f", "320"),
    "ibm.360": ("-f", "360"),
    "ibm.720": ("-f", "720"),
    "ibm.1200": ("-f", "1200"),
    "ibm.1440": ("-f", "1440"),
    "ibm.2880": ("-f", "2880"),
}

_YAMAHA_BYTES_PER_SECTOR = 512
_YAMAHA_SECTORS_PER_CLUSTER = 2
_YAMAHA_RESERVED_SECTORS = 1
_YAMAHA_NUM_FATS = 2
_YAMAHA_ROOT_ENTRIES = 112
_YAMAHA_TOTAL_SECTORS = 1440
_YAMAHA_MEDIA_DESCRIPTOR = 0xF9
_YAMAHA_SECTORS_PER_FAT = 3
_YAMAHA_SECTORS_PER_TRACK = 9
_YAMAHA_NUM_HEADS = 2
_YAMAHA_TOTAL_SIZE = _YAMAHA_TOTAL_SECTORS * _YAMAHA_BYTES_PER_SECTOR
_YAMAHA_ROOT_DIR_SECTORS = 7
_YAMAHA_BOOT_SIGNATURE = b"\x55\xAA"
_YAMAHA_FAT_SIGNATURE = b"\xF9\xFF\xFF"

# POSIX recovery reads use synchronous pread calls. Windows recovery reads use
# overlapped I/O that can be cancelled at the deadline, although opening a
# device, submitting a read, or a driver that never completes cancellation can
# still overrun it. Keep the public limit described as a soft deadline.
USB_FLOPPY_RECOVERY_SECTOR_SIZE = _YAMAHA_BYTES_PER_SECTOR
USB_FLOPPY_RECOVERY_CHUNK_SIZE = 8 * 1024
USB_FLOPPY_RECOVERY_SOFT_DEADLINE_SECONDS = 5 * 60
USB_FLOPPY_RECOVERY_ALL_BAD_SAMPLE_SECTORS = 128
USB_FLOPPY_RECOVERY_MOSTLY_BAD_SAMPLE_SECTORS = 256
USB_FLOPPY_RECOVERY_MOSTLY_BAD_RATIO = 0.90
USB_FLOPPY_RECOVERY_CONSECUTIVE_BAD_SECTORS = 128
USB_FLOPPY_RECOVERY_BAD_MEDIA_MINIMUM_COVERAGE = 0.10
BLANK_FLOPPY_FILL_VALUES = frozenset({0x00, 0xE5, 0xF6, 0xFF})

_PROTECTED_FAT12_LAYOUTS = (
    {
        "label": "IBM 720K DD",
        "bytes_per_sector": 512,
        "sectors_per_cluster": 2,
        "reserved_sectors": 1,
        "num_fats": 2,
        "root_entries": 112,
        "total_sectors": 1440,
        "media_descriptor": 0xF9,
        "sectors_per_fat": 3,
        "sectors_per_track": 9,
        "num_heads": 2,
    },
    {
        "label": "IBM 800K DD",
        "bytes_per_sector": 512,
        "sectors_per_cluster": 2,
        "reserved_sectors": 1,
        "num_fats": 2,
        "root_entries": 112,
        "total_sectors": 1600,
        "media_descriptor": 0xF9,
        "sectors_per_fat": 3,
        "sectors_per_track": 10,
        "num_heads": 2,
    },
    {
        "label": "IBM 1.44M HD",
        "bytes_per_sector": 512,
        "sectors_per_cluster": 1,
        "reserved_sectors": 1,
        "num_fats": 2,
        "root_entries": 224,
        "total_sectors": 2880,
        "media_descriptor": 0xF0,
        "sectors_per_fat": 9,
        "sectors_per_track": 18,
        "num_heads": 2,
    },
)


def is_supported_image_path(file_path):
    return image_extension(file_path) in SUPPORTED_IMAGE_EXTENSIONS


def image_extension(file_path):
    return os.path.splitext(file_path)[1].lower().lstrip(".")


def display_bytes(size):
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


def _diagnostic_bool(value):
    if value is None:
        return "unknown"
    return "yes" if bool(value) else "no"


def _diagnostic_count(value):
    if value is None:
        return "unknown"
    try:
        return str(max(0, int(value)))
    except (TypeError, ValueError):
        return "unknown"


def _diagnostic_percent(numerator, denominator):
    try:
        numerator = max(0, int(numerator or 0))
        denominator = max(0, int(denominator or 0))
    except (TypeError, ValueError):
        return "unknown"
    if denominator <= 0:
        return "unknown"
    return f"{(numerator / denominator) * 100:.1f}%"


def _format_diagnostic_sector_ranges(ranges, *, limit=12):
    labels = []
    for start, end in list(ranges or ())[:limit]:
        start = int(start)
        end = int(end)
        labels.append(str(start) if start == end else f"{start}-{end}")
    if len(ranges or ()) > limit:
        labels.append(f"+{len(ranges) - limit} more ranges")
    return ", ".join(labels) or "none"


def _format_eseq_recovery_ambiguities(ambiguities):
    lines = []
    for group in ambiguities or ():
        candidates = ", ".join(
            f"{item['path']} (offset {item['source_offset']}, {item['origin'] or 'unknown origin'})"
            for item in group
        )
        lines.append(
            "E-SEQ header ambiguity: matching metadata identifies different payloads; "
            f"preserved {candidates}. Review song selection and catalog order."
        )
    return lines


def format_floppy_recovery_diagnostics(diagnostics):
    """Return a compact human-readable report for a JSON-safe diagnostic dict."""

    details = dict(diagnostics or {})
    selected_label = str(details.get("selected_format_label") or "Unknown")
    detected_label = str(details.get("detected_format_label") or "Unknown")
    drive_path = str(details.get("drive_path") or "Unknown")
    drive_model = str(details.get("drive_model") or "").strip()
    drive_transport = str(details.get("drive_transport") or "").strip().upper()
    drive_bits = [drive_path]
    if drive_transport:
        drive_bits.append(drive_transport)
    if drive_model:
        drive_bits.append(drive_model)

    expected = int(details.get("expected_sectors") or 0)
    attempted = int(details.get("attempted_sectors") or 0)
    readable = int(details.get("readable_sectors") or 0)
    unresolved = int(details.get("unresolved_sectors") or 0)
    duration = float(details.get("duration_seconds") or 0.0)
    deadline = float(details.get("soft_deadline_seconds") or 0.0)
    stop_reason = str(details.get("stop_reason") or "completed")
    lines = [
        "Floppy diagnostics",
        "------------------",
        f"Drive: {' | '.join(drive_bits)}",
        f"Drive-reported size: {display_bytes(int(details.get('drive_reported_bytes') or 0))}",
        f"Selected format: {selected_label} ({display_bytes(int(details.get('selected_bytes') or 0))})",
        f"Detected format: {detected_label}",
        f"Detection basis: {details.get('detection_basis') or 'none'}",
        f"Boot-sector geometry claim: {details.get('boot_claimed_format_label') or 'none'}",
        f"Geometry mismatch: {_diagnostic_bool(details.get('geometry_mismatch'))}",
        "Raw read:",
        f"  Expected sectors: {expected}",
        f"  Attempted sectors: {attempted}",
        f"  Good in chunk reads: {int(details.get('good_sectors') or 0)}",
        f"  Recovered after sector fallback: {int(details.get('recovered_after_fallback_sectors') or 0)}",
        f"  Readable sectors: {readable} ({_diagnostic_percent(readable, expected)})",
        f"  Bad sectors: {int(details.get('bad_sectors') or 0)}",
        f"  Attempted but unresolved sectors: {unresolved}",
        f"  Unattempted sectors: {int(details.get('unattempted_sectors') or 0)}",
        "  Bad sector ranges (zero-based): "
        f"{_format_diagnostic_sector_ranges(details.get('bad_sector_ranges'))}",
        "  Fallback-recovered ranges (zero-based): "
        f"{_format_diagnostic_sector_ranges(details.get('fallback_recovered_sector_ranges'))}",
        "  Attempted-but-unresolved ranges (zero-based): "
        f"{_format_diagnostic_sector_ranges(details.get('unresolved_sector_ranges'))}",
        "  Unattempted ranges (zero-based): "
        f"{_format_diagnostic_sector_ranges(details.get('unattempted_sector_ranges'))}",
        f"  Bytes recovered: {int(details.get('bytes_recovered') or 0):,}",
        f"  Partial-sector bytes retained: {int(details.get('partial_bytes_recovered') or 0):,} "
        f"across {int(details.get('partially_readable_sectors') or 0)} sector(s)",
        f"  Missing-sector fill: {details.get('fill_value') or '0x00'}",
        f"  Read calls: {int(details.get('read_calls') or 0)} "
        f"({int(details.get('fallback_read_calls') or 0)} sector fallback)",
        f"  Read passes used: {int(details.get('read_passes') or 0)}",
        "  Retry policy: one bulk attempt plus at most one per-sector fallback attempt",
        f"  Duration: {duration:.1f} seconds",
        f"  Stop reason: {stop_reason}",
        f"  Poor-media cutoff begins after: "
        f"{float(details.get('bad_media_minimum_coverage') or 0.0) * 100:.0f}% resolved coverage",
    ]
    if deadline > 0:
        if details.get("read_deadline_mode") == "windows_overlapped_cancel":
            lines.append(
                f"  Read deadline: {deadline:.0f} seconds "
                "(cancellation is requested for a pending Windows read at the deadline)"
            )
        else:
            lines.append(
                f"  Soft deadline: {deadline:.0f} seconds "
                "(checked between synchronous device reads)"
            )
    if details.get("windows_cancel_drain_incomplete"):
        lines.append(
            "  Windows cancellation warning: the driver did not confirm completion within the drain grace period"
        )

    read_errors = details.get("read_errors")
    if isinstance(read_errors, dict) and read_errors:
        lines.append("  Read errors:")
        for message, count in list(read_errors.items())[:8]:
            lines.append(f"    {int(count or 0)}x {message}")
        if len(read_errors) > 8:
            lines.append(f"    +{len(read_errors) - 8} more distinct error(s)")

    lines.extend(
        [
            "Filesystem:",
            f"  Boot sector readable: {_diagnostic_bool(details.get('boot_sector_readable'))}",
            f"  0x55AA signature: {_diagnostic_bool(details.get('boot_signature_present'))}",
            f"  Valid FAT copies: {int(details.get('fat_copies_valid') or 0)}/"
            f"{int(details.get('fat_copies_expected') or 0)}",
            f"  FAT area fully readable: {_diagnostic_bool(details.get('fat_area_readable'))}",
            f"  FAT copies consistent: {_diagnostic_bool(details.get('fat_copies_consistent'))}",
            f"  FAT allocated data clusters: "
            f"{_diagnostic_count(details.get('fat_allocated_data_clusters'))}",
            f"  FAT allocation empty: {_diagnostic_bool(details.get('fat_allocation_empty'))}",
            f"  Root directory fully readable: {_diagnostic_bool(details.get('root_directory_readable'))}",
            f"  Root directory structurally valid: "
            f"{_diagnostic_bool(details.get('root_directory_structurally_valid'))}",
            f"  Root directory plausible: {_diagnostic_bool(details.get('root_directory_plausible'))}",
            f"  Active root entries: {_diagnostic_count(details.get('root_directory_entries'))}",
            f"  PIANODIR.FIL directory entry: {_diagnostic_bool(details.get('pianodir_directory_entry_found'))}",
            "Raw scan:",
            f"  MIDI MThd signatures: {int(details.get('midi_header_signatures') or 0)}",
            f"  E-SEQ signatures: {int(details.get('eseq_signatures') or 0)}",
            f"  PIANODIR signatures: {int(details.get('pianodir_signatures') or 0)}",
            f"  Recognizable signatures: {int(details.get('recognizable_signatures') or 0)}",
            f"  Non-zero sectors: {int(details.get('nonzero_sectors') or 0)}",
            f"  Fill-only data: {_diagnostic_bool(details.get('blank_fill_only'))}",
            f"  Uniform fill byte: {details.get('blank_fill_value') or 'not detected'}",
            f"  Recovered files: {int(details.get('recovered_files') or 0)}",
            f"  Structurally validated MIDI files: {int(details.get('recovered_midi_files') or 0)}",
            f"  Damaged MIDI candidates (excluded from image): {int(details.get('damaged_midi_files') or 0)}",
            "Captured image:",
            f"  Bytes: {int(details.get('image_bytes') or 0):,}",
            f"  SHA256: {details.get('sha256') or 'not calculated'}",
        ]
    )

    lines.extend(_format_eseq_recovery_ambiguities(details.get("eseq_recovery_ambiguities")))
    for candidate in details.get("damaged_midi_candidates", ()):
        lines.append(f"  Damaged MIDI {candidate['path']}: {candidate['error']}")
    if details.get("damaged_midi_directory"):
        lines.append(f"  MIDI payloads retained for manual recovery: {details['damaged_midi_directory']}")

    geometry_scans = list(details.get("geometry_scans") or ())
    if geometry_scans:
        lines.append("Geometry scans:")
        for scan in geometry_scans:
            scan = dict(scan or {})
            label = str(scan.get("format_label") or scan.get("format_key") or "Unknown")
            scan_parts = [label]
            geometry = scan.get("geometry")
            if geometry:
                scan_parts.append(
                    f"{geometry['bytes_per_sector']} bytes/sector, "
                    f"{geometry['sectors_per_cluster']} sectors/cluster, "
                    f"reserved sectors {geometry['reserved_sectors']}, "
                    f"{geometry['num_fats']} FAT(s), "
                    f"{geometry['sectors_per_fat']} sectors/FAT, "
                    f"root entries {geometry['root_entries']}"
                )
            if scan.get("selected_hint"):
                scan_parts.append("selected")
            if scan.get("boot_hint"):
                scan_parts.append("boot-detected")
            if scan.get("attempted"):
                scan_parts.append("file recovery attempted")
            valid_fats = int(scan.get("fat_copies_valid") or 0)
            expected_fats = int(scan.get("fat_copies_expected") or 0)
            scan_parts.append(f"FAT {valid_fats}/{expected_fats}")
            if (
                scan.get("root_directory_structurally_valid")
                and scan.get("root_directory_entries") == 0
            ):
                scan_parts.append("root valid and empty")
            elif scan.get("root_directory_plausible"):
                scan_parts.append("root plausible")
            elif not scan.get("root_directory_readable"):
                scan_parts.append("root unreadable")
            else:
                scan_parts.append("root not recognized")
            recovered = int(scan.get("recovered_files") or 0)
            if recovered:
                scan_parts.append(f"{recovered} recovered file(s)")
            error = str(scan.get("error") or "").strip()
            if error:
                scan_parts.append(f"error: {error}")
            lines.append("  " + "; ".join(scan_parts))

    return "\n".join(lines)


def _new_usb_floppy_recovery_diagnostics(
    drive_info,
    disk_format,
    expected_bytes,
    *,
    sector_size,
    soft_deadline_seconds,
):
    expected_bytes = max(0, int(expected_bytes or 0))
    sector_size = max(1, int(sector_size or USB_FLOPPY_RECOVERY_SECTOR_SIZE))
    selected_format = disk_format if isinstance(disk_format, DiskFormat) else DISK_FORMAT_BY_SIZE.get(expected_bytes)
    details = {
        "schema_version": 1,
        "source_kind": "floppy_usb",
        "drive_path": str(getattr(drive_info, "path", "") or ""),
        "drive_model": str(getattr(drive_info, "model", "") or ""),
        "drive_transport": str(getattr(drive_info, "transport", "") or ""),
        "drive_reported_bytes": int(getattr(drive_info, "size_bytes", 0) or 0),
        "selected_format_key": str(getattr(selected_format, "key", "") or ""),
        "selected_format_label": str(getattr(selected_format, "label", "") or "Unknown"),
        "selected_bytes": expected_bytes,
        "detected_format_key": "",
        "detected_format_label": "",
        "detected_bytes": 0,
        "detection_basis": "",
        "geometry_mismatch": None,
        "boot_claimed_format_key": "",
        "boot_claimed_format_label": "",
        "boot_claimed_bytes": 0,
        "sector_size": sector_size,
        "expected_sectors": int(math.ceil(expected_bytes / sector_size)) if expected_bytes else 0,
        "attempted_sectors": 0,
        "good_sectors": 0,
        "recovered_after_fallback_sectors": 0,
        "readable_sectors": 0,
        "bad_sectors": 0,
        "unresolved_sectors": 0,
        "unattempted_sectors": int(math.ceil(expected_bytes / sector_size)) if expected_bytes else 0,
        "bad_sector_ranges": [],
        "fallback_recovered_sector_ranges": [],
        "unresolved_sector_ranges": [],
        "unattempted_sector_ranges": [],
        "sector_ranges_truncated": {},
        "bytes_recovered": 0,
        "partial_bytes_recovered": 0,
        "partially_readable_sectors": 0,
        "fill_value": "0x00",
        "read_calls": 0,
        "fallback_read_calls": 0,
        "read_passes": 0,
        "duration_seconds": 0.0,
        "soft_deadline_seconds": float(soft_deadline_seconds or 0.0),
        "read_deadline_mode": "",
        "windows_cancel_drain_incomplete": False,
        "bad_media_minimum_coverage": float(
            USB_FLOPPY_RECOVERY_BAD_MEDIA_MINIMUM_COVERAGE
        ),
        "stopped_early": False,
        "stop_reason": "",
        "read_errors": {},
        "boot_sector_readable": None,
        "boot_signature_present": None,
        "fat_copies_expected": 0,
        "fat_copies_valid": 0,
        "fat_area_readable": None,
        "fat_copies_consistent": None,
        "fat_allocated_data_clusters": None,
        "fat_allocation_empty": None,
        "root_directory_readable": None,
        "root_directory_structurally_valid": None,
        "root_directory_plausible": None,
        "root_directory_entries": None,
        "pianodir_directory_entry_found": None,
        "midi_header_signatures": 0,
        "eseq_signatures": 0,
        "pianodir_signatures": 0,
        "recognizable_signatures": 0,
        "nonzero_sectors": 0,
        "blank_fill_only": None,
        "blank_fill_value": "",
        "image_bytes": 0,
        "sha256": "",
        "geometry_scans": [],
        "recovered_files": 0,
        "recovered_midi_files": 0,
        "recovered_eseq_files": 0,
        "recovered_pianodir_files": 0,
        "human_report": "",
    }
    details["human_report"] = format_floppy_recovery_diagnostics(details)
    return details


def usb_floppy_format_capacity_error(drive_info, disk_format):
    if not isinstance(drive_info, FloppyDriveInfo) or not isinstance(
        disk_format,
        DiskFormat,
    ):
        return ""

    drive_size = int(drive_info.size_bytes or 0)
    format_size = int(disk_format.size_bytes or 0)
    if drive_size <= 0 or format_size <= drive_size:
        return ""

    return (
        f"The selected {disk_format.label} format requires {format_size:,} bytes, but "
        f"{drive_info.path} currently reports a capacity of only {drive_size:,} bytes. "
        "APS MIDI Prep Tool will not attempt an oversized raw write. Choose a format that "
        "fits the inserted disk and drive, or use compatible hardware such as an ED-capable "
        "drive and media for a 2.88 MB format."
    )


def allocated_size(size, cluster_size):
    cluster = max(1, int(cluster_size or 1))
    if size <= 0:
        return 0
    return int(math.ceil(size / cluster) * cluster)


def output_filters(default_ext):
    ordered = []
    seen = set()

    if default_ext:
        for ext, label in PREFERRED_OUTPUT_EXTENSIONS:
            if ext == default_ext:
                ordered.append((ext, label))
                seen.add(ext)
                break

    for ext, label in PREFERRED_OUTPUT_EXTENSIONS:
        if ext not in seen:
            ordered.append((ext, label))
            seen.add(ext)

    filters = [f"{label} (*.{ext})" for ext, label in ordered]
    return ";;".join(filters), ordered[0][0] if ordered else "img"


def _volume_label_for_mformat(label):
    return _normalize_label((label or "NO NAME").encode("ascii", errors="replace")).decode("ascii").strip()


def _terminate_process(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        # A bundled one-file helper can have its own child process. Stopping
        # only its launcher leaves that child holding files in _MEI directories.
        taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        descendants = None
        try:
            descendants = WindowsProcessTreeWaiter(process.pid)
        except OSError:
            # Snapshot access can fail; still attempt the existing tree shutdown.
            pass
        try:
            subprocess.run(
                [taskkill, "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=5,
                **windows_subprocess_kwargs(),
            )
            process.wait(timeout=2)
            if descendants is not None:
                # taskkill requests termination but children may still be closing
                # files after their parent exits. Wait before callers clean up.
                descendants.wait(timeout=2)
            return
        except Exception:
            pass
        finally:
            if descendants is not None:
                descendants.close()
    try:
        process.terminate()
        process.wait(timeout=2)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.wait(timeout=2)
        except Exception:
            pass


def _command_timeout_error(args, error_prefix, timeout):
    tool = os.path.basename(os.fspath(args[0]))
    return FloppyImageError(
        f"{error_prefix}. APS stopped waiting because the disk-image tool did not finish "
        f"within {timeout:g} seconds ({tool}). "
        "Try saving to a folder on this computer first. If you are reading an original "
        "floppy, try Read Floppy with Start in recovery mode."
    )


def _run_command(args, error_prefix, *, cancel_callback=None, timeout=120.0):
    _raise_if_cancelled(cancel_callback)
    process = subprocess.Popen(
        args,
        text=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **windows_subprocess_kwargs(),
    )
    stdout = ""
    stderr = ""
    communicate_error = None

    def _communicate():
        nonlocal stdout, stderr, communicate_error
        try:
            stdout, stderr = process.communicate()
        except Exception as exc:
            communicate_error = exc

    communicator = threading.Thread(target=_communicate, daemon=True)
    communicator.start()
    deadline = time.monotonic() + timeout
    try:
        while communicator.is_alive():
            _raise_if_cancelled(cancel_callback)
            if time.monotonic() >= deadline:
                raise _command_timeout_error(args, error_prefix, timeout)
            communicator.join(timeout=0.1)
    except BaseException:
        _terminate_process(process)
        communicator.join(timeout=2)
        raise

    if communicate_error is not None:
        _terminate_process(process)
        raise communicate_error

    _raise_if_cancelled(cancel_callback)
    if process.returncode != 0:
        detail = (stderr or stdout or "").strip()
        if detail:
            raise FloppyImageError(f"{error_prefix}: {detail}")
        raise FloppyImageError(f"{error_prefix}.")
    return (stdout or "") + (stderr or "")


def _run_streaming_command(args, error_prefix, *, line_callback=None, env=None, cancel_callback=None):
    _raise_if_cancelled(cancel_callback)
    process = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
        **windows_subprocess_kwargs(),
    )

    output_lines = []
    all_output_lines = []
    line_queue = queue.Queue()
    stream_done = object()

    def _read_output():
        try:
            if process.stdout is not None:
                for raw_line in process.stdout:
                    line_queue.put(raw_line)
        finally:
            line_queue.put(stream_done)

    reader = threading.Thread(target=_read_output, daemon=True)
    reader.start()

    try:
        while True:
            _raise_if_cancelled(cancel_callback)
            try:
                raw_line = line_queue.get(timeout=0.1)
            except queue.Empty:
                if process.poll() is not None and not reader.is_alive():
                    break
                continue
            if raw_line is stream_done:
                break
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            if stripped:
                all_output_lines.append(stripped)
                output_lines.append(stripped)
                if len(output_lines) > 40:
                    output_lines = output_lines[-40:]
            if line_callback is not None:
                line_callback(line)
            _raise_if_cancelled(cancel_callback)
        # EOF only means the helper closed its output pipe. It can still be
        # waiting on a floppy or cleaning up, so cancellation must remain live
        # until the process exits as well.
        while True:
            _raise_if_cancelled(cancel_callback)
            try:
                returncode = process.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
    except FloppyOperationCancelled:
        _terminate_process(process)
        raise
    except Exception:
        _terminate_process(process)
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()
        reader.join(timeout=0.2)

    _raise_if_cancelled(cancel_callback)
    if returncode != 0:
        detail = "\n".join(output_lines).strip()
        if detail:
            raise FloppyImageError(f"{error_prefix}: {detail}")
        raise FloppyImageError(f"{error_prefix}.")
    return "\n".join(all_output_lines)


def _find_gw():
    found = shutil.which("gw") or shutil.which("greaseweazle")
    if found:
        return found
    return _find_bundled_gw()


def _command_name_variants(command_name):
    name = str(command_name or "").strip()
    if not name:
        return []
    variants = [name]
    if os.name == "nt" and not os.path.splitext(name)[1]:
        variants.extend(f"{name}{suffix}" for suffix in (".exe", ".cmd", ".bat"))
    return variants


def _bundled_tool_search_dirs():
    package_dir = os.path.dirname(os.path.abspath(__file__))
    repo_or_bundle_root = os.path.dirname(package_dir)
    bases = [
        getattr(sys, "_MEIPASS", ""),
        os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else "",
        package_dir,
        repo_or_bundle_root,
    ]
    suffixes = (
        "",
        "bin",
        os.path.join("aps_midi_prep_tool_app", "bin"),
        *(os.path.join(root, tool) for root in ("bin", os.path.join("aps_midi_prep_tool_app", "bin"))
          for tool in ("mtools", "7zip", "greaseweazle", "fluidsynth", "lame")),
    )
    dirs = []
    seen = set()
    for base in bases:
        if not base:
            continue
        for suffix in suffixes:
            path = os.path.abspath(os.path.join(base, suffix))
            normalized = os.path.normcase(path)
            if normalized in seen:
                continue
            seen.add(normalized)
            dirs.append(path)
    return dirs


def _find_bundled_command(*command_names):
    for directory in _bundled_tool_search_dirs():
        for command_name in command_names:
            for filename in _command_name_variants(command_name):
                path = os.path.join(directory, filename)
                if os.path.isfile(path) and (os.name == "nt" or os.access(path, os.X_OK)):
                    return path
    return None


def _find_bundled_gw():
    return _find_bundled_command("gw", "greaseweazle")


def _dependency_command_message(command_name):
    command = str(command_name or "").strip()
    mtools_commands = {"mformat", "mcopy", "mdel", "mren", "mdir"}
    if command in mtools_commands:
        return (
            "APS could not find one of the tools needed to prepare this disk image "
            f"(mtools: {command}). "
            "Please download a complete APS build and try again. "
            "If you run APS from Python source, install mtools."
        )
    if command == "7z":
        return (
            "Required 7-Zip command '7z' was not found. "
            "Install 7-Zip/p7zip so this image type can be inspected."
        )
    if command == "dd":
        return (
            "Required system command 'dd' was not found. "
            "Direct floppy reads and writes on Linux need dd on PATH."
        )
    return f"Required command '{command}' was not found. Install it and make sure it is on PATH."


def _missing_greaseweazle_message(action):
    return (
        f"Greaseweazle CLI was not found, so the app cannot {action}. "
        "Install Greaseweazle or use a build that bundles gw.exe, and make sure "
        "the command is available as 'gw' or 'greaseweazle'."
    )


def _supported_image_type_hint():
    return "Supported floppy image types include IMG, BIN, IMA, and HFE."


def _unsupported_image_type_message(output_ext, *, for_output=False):
    ext = (output_ext or "").lower().lstrip(".")
    label = ext.upper() if ext else "(none)"
    action = "write" if for_output else "open"
    return f"Unsupported image type '{label}'. The app cannot {action} that format. {_supported_image_type_hint()}"


def _notify_progress(progress_callback, step, total, message, *, allow_cancel=True, read_phase=None,
                     yamaha_pianosoft_confirmed=False):
    if progress_callback is not None:
        try:
            if read_phase is not None or yamaha_pianosoft_confirmed:
                message = ReadProgressMessage(
                    message, read_phase, yamaha_pianosoft_confirmed=yamaha_pianosoft_confirmed,
                )
            progress_callback(step, total, message)
        except FloppyOperationCancelled:
            # Completion notices must not interrupt bookkeeping after the
            # physical write and any requested verification have succeeded.
            if allow_cancel:
                raise


def _floppy_progress_files(items, action, progress_callback, *, display_names=None):
    """Report the current file before I/O and count it only after completion."""
    items = list(items)
    for index, (key, entry) in enumerate(items, start=1):
        name = (display_names or {}).get(key, entry.path)
        message = f"{action}\nFile {index} of {len(items)}: {name}"
        _notify_progress(progress_callback, index - 1, len(items), message)
        yield key, entry
        _notify_progress(progress_callback, index, len(items), message)


FLOPPY_DRIVE_MODEL_HINTS = (
    "floppy",
    "fdd",
    "fd-05",
    "mitsumi",
    "teac",
    "uf000",
    "y-e data",
    "yedata",
)


def _model_looks_like_floppy(model):
    model_text = str(model or "").strip().lower()
    return any(hint in model_text for hint in FLOPPY_DRIVE_MODEL_HINTS)


def _size_exceeds_floppy_drive_limit(size_bytes):
    return int(size_bytes or 0) > MAX_FLOPPY_DRIVE_BYTES


def _list_linux_floppy_drives():
    lsblk = shutil.which("lsblk")
    if not lsblk:
        return []

    result = subprocess.run(
        [
            lsblk,
            "-J",
            "-b",
            "-o",
            "NAME,PATH,SIZE,RM,RO,TYPE,TRAN,MOUNTPOINTS,LABEL,MODEL",
        ],
        timeout=5.0,
        text=True,
        capture_output=True,
        check=False,
        **windows_subprocess_kwargs(),
    )
    if result.returncode != 0:
        return []

    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return []

    drives = []
    for device in payload.get("blockdevices", []):
        if device.get("type") != "disk":
            continue

        path = device.get("path") or ""
        transport = (device.get("tran") or "").strip().lower()
        model = (device.get("model") or "").strip()
        size_bytes = _parse_int(device.get("size"), 0)
        if _size_exceeds_floppy_drive_limit(size_bytes):
            continue
        supported_size = size_bytes in DISK_FORMAT_BY_SIZE
        removable = bool(device.get("rm"))
        looks_like_floppy = (
            path.startswith("/dev/fd")
            or _model_looks_like_floppy(model)
            or (supported_size and (removable or transport == "usb"))
        )
        if not looks_like_floppy:
            continue
        if size_bytes > 0 and not supported_size:
            continue

        mountpoints = tuple(
            mount
            for mount in (device.get("mountpoints") or [])
            if mount
        )
        drives.append(
            FloppyDriveInfo(
                path=path,
                size_bytes=size_bytes,
                transport=transport,
                model=model,
                label=(device.get("label") or "").strip(),
                mountpoints=mountpoints,
            )
        )

    drives.sort(key=lambda item: (item.path, item.size_bytes))
    return drives


def _windows_ctypes():
    import ctypes
    from ctypes import wintypes

    return ctypes, wintypes, ctypes.WinDLL("kernel32", use_last_error=True)


def _windows_io_buffer(size, payload=None):
    # Volume handles use noncached I/O. Keep the backing allocation alive via
    # from_buffer while aligning its address for 512-byte and 4K sectors.
    import ctypes
    backing = ctypes.create_string_buffer(int(size) + 4095)
    offset = (-ctypes.addressof(backing)) % 4096
    buffer = (ctypes.c_char * int(size)).from_buffer(backing, offset)
    if payload is not None:
        buffer.raw = payload
    return buffer


def _windows_last_error_message(prefix):
    ctypes, _wintypes, _kernel32 = _windows_ctypes()
    error_code = ctypes.get_last_error()
    if error_code:
        separator = " - " if str(prefix or "").endswith(":") else ": "
        return f"{prefix}{separator}[WinError {error_code}] {ctypes.FormatError(error_code).strip()}"
    return f"{prefix}."


def _windows_write_failure_message(
    device_path,
    *,
    image_size,
    written_before,
    requested_size,
    written_size,
    windows_error="",
):
    image_size = max(0, int(image_size or 0))
    written_before = max(0, int(written_before or 0))
    requested_size = max(0, int(requested_size or 0))
    written_size = max(0, int(written_size or 0))
    written_total = min(image_size, written_before + written_size)
    message = (
        f"Could not fully write floppy device {device_path}. Windows wrote "
        f"{written_total:,} of {image_size:,} image bytes; the unsuccessful write "
        f"requested {requested_size:,} bytes and wrote {written_size:,} bytes."
    )
    if windows_error:
        message += f"\n\nWindows error: {windows_error}"
    message += (
        "\n\nThe selected image may be larger than the floppy or drive capacity. "
        "Check that the selected disk format matches both the inserted media and the drive."
    )
    return message


def _windows_raw_volume_path(drive_path):
    drive_path = str(drive_path or "").strip()
    if drive_path.startswith("\\\\.\\"):
        return drive_path
    drive_path = drive_path.rstrip("\\/")
    if re.fullmatch(r"[A-Za-z]:", drive_path):
        return f"\\\\.\\{drive_path.upper()}"
    if re.fullmatch(r"[A-Za-z]", drive_path):
        return f"\\\\.\\{drive_path.upper()}:"
    return drive_path


def _windows_filesystem_root(drive_path):
    drive_path = str(drive_path or "").strip()
    raw_match = re.fullmatch(r"\\\\\.\\([A-Za-z]):", drive_path)
    if raw_match:
        return f"{raw_match.group(1).upper()}:\\"
    match = re.fullmatch(r"([A-Za-z]):[\\/]*", drive_path)
    if match:
        return f"{match.group(1).upper()}:\\"
    return None


def _windows_volume_identity(root_path):
    ctypes, wintypes, kernel32 = _windows_ctypes()
    kernel32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    kernel32.GetVolumeInformationW.restype = wintypes.BOOL
    label_buffer = ctypes.create_unicode_buffer(261)
    fs_buffer = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD()
    max_component = wintypes.DWORD()
    flags = wintypes.DWORD()
    ok = kernel32.GetVolumeInformationW(
        root_path,
        label_buffer,
        len(label_buffer),
        ctypes.byref(serial),
        ctypes.byref(max_component),
        ctypes.byref(flags),
        fs_buffer,
        len(fs_buffer),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return {"serial": serial.value, "label": label_buffer.value.strip(), "filesystem": fs_buffer.value}


def _windows_volume_label(root_path):
    try:
        return _windows_volume_identity(root_path)["label"]
    except Exception:
        return ""


def _windows_media_change_guard(drive_path):
    return windows_media_guard.WindowsMediaGuard(_windows_raw_volume_path(drive_path), _windows_ctypes())


def _posix_media_change_guard(drive_path):
    from .posix_media_guard import PosixMediaGuard

    return PosixMediaGuard(drive_path)


class _WindowsSaveTarget:
    """Keep one driver counter from the first directory read through cleanup."""

    def __init__(self, drive_path, diagnostics):
        self.root = _windows_filesystem_root(drive_path)
        if not self.root:
            raise FloppyImageError(f"Invalid Windows floppy drive path: {drive_path}")
        # Mount newly inserted media before taking the device counter baseline.
        self.identity = None
        try:
            self.identity = _windows_volume_identity(self.root)
        except (OSError, FloppyImageError) as exc:
            diagnostics["volume_identity_error"] = _disk_io_error_details(exc)
        diagnostics["stage"] = "check_media_changes"
        try:
            self.guard = _windows_media_change_guard(drive_path)
        except OSError as exc:
            raise FloppyImageError(
                "Windows could not monitor floppy media changes. No files were changed. "
                "Reinsert the disk and try again."
            ) from exc

    def check_media(self):
        try:
            if self.guard is None:
                raise OSError("The floppy media-change guard is closed.")
            self.guard.check()
        except OSError as exc:
            raise FloppyImageError(
                "The target floppy changed during save or Windows could no longer verify the inserted disk. "
                "Saving stopped."
            ) from exc

    def check_identity(self):
        self.check_media()
        if self.identity is not None and _windows_volume_identity(self.root) != self.identity:
            raise FloppyImageError("The target floppy changed during save preparation. Saving stopped.")
        self.check_media()

    def close(self):
        if self.guard is not None:
            guard, self.guard = self.guard, None
            guard.close()


def _windows_file_attributes(path):
    ctypes, wintypes, kernel32 = _windows_ctypes()
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    attributes = kernel32.GetFileAttributesW(os.fspath(path))
    if attributes == 0xFFFFFFFF:  # INVALID_FILE_ATTRIBUTES
        raise ctypes.WinError(ctypes.get_last_error())
    return attributes


def _set_windows_file_attributes(path, attributes):
    ctypes, wintypes, kernel32 = _windows_ctypes()
    kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.SetFileAttributesW.restype = wintypes.BOOL
    # FILE_ATTRIBUTE_NORMAL is valid only when no other flags are set.
    attributes = (attributes & ~0x80) or 0x80
    if not kernel32.SetFileAttributesW(os.fspath(path), attributes):
        raise ctypes.WinError(ctypes.get_last_error())
    if _windows_file_attributes(path) != attributes:
        raise FloppyImageError(f"Could not verify file attributes on the floppy: {path}")


def _windows_volume_total_size(root_path):
    root_path = _windows_filesystem_root(root_path) or str(root_path or "").strip()
    if not root_path:
        return 0
    try:
        ctypes, wintypes, kernel32 = _windows_ctypes()
        kernel32.GetDiskFreeSpaceExW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
        ]
        kernel32.GetDiskFreeSpaceExW.restype = wintypes.BOOL
        free_available = ctypes.c_ulonglong()
        total_bytes = ctypes.c_ulonglong()
        total_free = ctypes.c_ulonglong()
        if kernel32.GetDiskFreeSpaceExW(
            root_path,
            ctypes.byref(free_available),
            ctypes.byref(total_bytes),
            ctypes.byref(total_free),
        ):
            return int(total_bytes.value)
    except Exception:
        pass
    return 0


def _windows_device_io_control(handle, control_code, out_buffer=None):
    ctypes, wintypes, kernel32 = _windows_ctypes()
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.DeviceIoControl.restype = wintypes.BOOL
    bytes_returned = wintypes.DWORD()
    out_size = ctypes.sizeof(out_buffer) if out_buffer is not None else 0
    ok = kernel32.DeviceIoControl(
        handle,
        control_code,
        None,
        0,
        ctypes.byref(out_buffer) if out_buffer is not None else None,
        out_size,
        ctypes.byref(bytes_returned),
        None,
    )
    return bool(ok)


def _windows_detect_floppy_size(raw_path):
    if os.name != "nt":
        return 0

    ctypes, wintypes, _kernel32 = _windows_ctypes()

    class _DiskGeometry(ctypes.Structure):
        _fields_ = [
            ("Cylinders", ctypes.c_longlong),
            ("MediaType", wintypes.DWORD),
            ("TracksPerCylinder", wintypes.DWORD),
            ("SectorsPerTrack", wintypes.DWORD),
            ("BytesPerSector", wintypes.DWORD),
        ]

    class _LengthInfo(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_longlong)]

    try:
        with _WindowsVolumeHandle(raw_path, write=False) as volume:
            geometry = _DiskGeometry()
            if _windows_device_io_control(volume.handle, 0x00070000, geometry):
                size = int(
                    geometry.Cylinders
                    * geometry.TracksPerCylinder
                    * geometry.SectorsPerTrack
                    * geometry.BytesPerSector
                )
                if size > 0:
                    return size

            length_info = _LengthInfo()
            if _windows_device_io_control(volume.handle, 0x0007405C, length_info):
                size = int(length_info.Length)
                if size > 0:
                    return size

        with _WindowsRecoveryVolumeHandle(raw_path, write=False) as volume:
            for disk_format in sorted(DISK_FORMATS, key=lambda item: item.size_bytes, reverse=True):
                try:
                    sector_size = 512
                    data = volume.read_at_recovery(
                        disk_format.size_bytes - sector_size, sector_size, "floppy size probe",
                        deadline_at=time.monotonic() + 2.0,
                    )
                    if len(data) == sector_size:
                        return disk_format.size_bytes
                    if getattr(volume, "incomplete_cancel_drain", False):
                        return 0
                except FloppyImageError:
                    if getattr(volume, "incomplete_cancel_drain", False):
                        return 0
                    continue
    except FloppyImageError:
        return 0
    return 0


def _list_windows_floppy_drives():
    if os.name != "nt":
        return []
    try:
        ctypes, wintypes, kernel32 = _windows_ctypes()
        kernel32.GetLogicalDrives.restype = wintypes.DWORD
        kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetDriveTypeW.restype = wintypes.UINT
        drive_mask = int(kernel32.GetLogicalDrives())
    except Exception:
        return []

    drives = []
    DRIVE_REMOVABLE = 2
    for index in range(26):
        if not (drive_mask & (1 << index)):
            continue
        letter = chr(ord("A") + index)
        root_path = f"{letter}:\\"
        if kernel32.GetDriveTypeW(root_path) != DRIVE_REMOVABLE:
            continue

        volume_size_bytes = _windows_volume_total_size(root_path)
        if _size_exceeds_floppy_drive_limit(volume_size_bytes):
            continue

        raw_path = _windows_raw_volume_path(f"{letter}:")
        size_bytes = _windows_detect_floppy_size(raw_path)
        if _size_exceeds_floppy_drive_limit(size_bytes):
            continue
        # Protected or empty USB floppy drives may not look filesystem-ready to
        # Windows but can still be usable once the user chooses the disk size.
        if size_bytes > 0 and size_bytes not in DISK_FORMAT_BY_SIZE and letter not in {"A", "B"}:
            continue
        drives.append(
            FloppyDriveInfo(
                path=f"{letter}:",
                size_bytes=size_bytes,
                transport="usb",
                model=f"Windows removable drive {letter}:",
                label=_windows_volume_label(root_path),
                mountpoints=(),
            )
        )

    drives.sort(key=lambda item: (item.path, item.size_bytes))
    return drives


def list_floppy_drives():
    if os.name == "nt":
        return _list_windows_floppy_drives()
    return _list_linux_floppy_drives()


GREASEWEAZLE_USB_IDS = (
    ("1209", "4D69"),
)


def _hardware_id_looks_like_greaseweazle(text):
    normalized = str(text or "").upper()
    return any(f"VID_{vid}&PID_{pid}" in normalized for vid, pid in GREASEWEAZLE_USB_IDS)


def _normalize_windows_com_port(port_name):
    port = str(port_name or "").strip()
    if not port:
        return ""
    raw_match = re.fullmatch(r"\\\\\.\\(COM\d+)", port, flags=re.IGNORECASE)
    if raw_match:
        return raw_match.group(1).upper()
    if re.fullmatch(r"COM\d+", port, flags=re.IGNORECASE):
        return port.upper()
    return ""


def _extract_windows_com_port(text):
    match = re.search(r"\b(COM\d+)\b", str(text or ""), flags=re.IGNORECASE)
    return match.group(1).upper() if match else ""


def _windows_greaseweazle_device_from_info(name="", device_id="", status="", port_name=""):
    if device_id and not _hardware_id_looks_like_greaseweazle(device_id):
        return None
    port = _normalize_windows_com_port(port_name) or _extract_windows_com_port(name)
    if not port:
        return None

    label = str(name or "").strip() or "Greaseweazle USB Serial Device"
    if "greaseweazle" not in label.lower():
        label = f"Greaseweazle {label}"
    status_text = str(status or "").strip()
    if status_text and status_text.upper() != "OK":
        label = f"{label} [{status_text}]"
    return GreaseweazleDeviceInfo(path=port, label=label)


def _dedupe_greaseweazle_devices(devices):
    deduped = []
    seen_paths = set()
    for device in devices:
        if not isinstance(device, GreaseweazleDeviceInfo):
            continue
        path_key = os.path.normcase(str(device.path or "").strip())
        if not path_key or path_key in seen_paths:
            continue
        seen_paths.add(path_key)
        deduped.append(device)
    return deduped


def _list_windows_greaseweazle_devices_from_pnp():
    if os.name != "nt":
        return []
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        return []

    id_pattern = "|".join(f"VID_{vid}&PID_{pid}" for vid, pid in GREASEWEAZLE_USB_IDS)
    script = rf"""
$items = Get-CimInstance Win32_PnPEntity |
    Where-Object {{ $_.DeviceID -match '{id_pattern}' }} |
    ForEach-Object {{
        $portName = $null
        try {{
            $keyPath = 'HKLM:\SYSTEM\CurrentControlSet\Enum\' + $_.DeviceID + '\Device Parameters'
            $portName = (Get-ItemProperty -Path $keyPath -Name PortName -ErrorAction Stop).PortName
        }} catch {{}}
        [PSCustomObject]@{{
            Name = $_.Name
            DeviceID = $_.DeviceID
            Status = $_.Status
            PortName = $portName
        }}
    }}
@($items) | ConvertTo-Json -Depth 4 -Compress
"""
    try:
        result = subprocess.run(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            text=True,
            capture_output=True,
            check=False,
            timeout=5.0,
            **windows_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        # Registry discovery can still work when WMI or PowerShell is stuck.
        return []
    if result.returncode != 0:
        return []
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(payload, dict):
        payload = [payload]
    devices = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        device = _windows_greaseweazle_device_from_info(
            name=item.get("Name", ""),
            device_id=item.get("DeviceID", ""),
            status=item.get("Status", ""),
            port_name=item.get("PortName", ""),
        )
        if device is not None:
            devices.append(device)
    return _dedupe_greaseweazle_devices(devices)


def _winreg_query_value(key, value_name):
    try:
        import winreg

        value, _value_type = winreg.QueryValueEx(key, value_name)
    except OSError:
        return ""
    return str(value or "").strip()


def _winreg_subkey_names(key):
    try:
        import winreg
    except ImportError:
        return []

    names = []
    index = 0
    while True:
        try:
            names.append(winreg.EnumKey(key, index))
        except OSError:
            break
        index += 1
    return names


def _list_windows_greaseweazle_devices_from_registry():
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []

    devices = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB") as usb_key:
            hardware_keys = _winreg_subkey_names(usb_key)
    except OSError:
        return []

    for hardware_key_name in hardware_keys:
        if not _hardware_id_looks_like_greaseweazle(hardware_key_name):
            continue
        hardware_path = rf"SYSTEM\CurrentControlSet\Enum\USB\{hardware_key_name}"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, hardware_path) as hardware_key:
                instance_names = _winreg_subkey_names(hardware_key)
        except OSError:
            continue

        for instance_name in instance_names:
            instance_path = rf"{hardware_path}\{instance_name}"
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, instance_path) as instance_key:
                    friendly_name = _winreg_query_value(instance_key, "FriendlyName")
                    device_desc = _winreg_query_value(instance_key, "DeviceDesc")
            except OSError:
                continue
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{instance_path}\Device Parameters") as params_key:
                    port_name = _winreg_query_value(params_key, "PortName")
            except OSError:
                port_name = ""

            device = _windows_greaseweazle_device_from_info(
                name=friendly_name or device_desc,
                device_id=rf"USB\{hardware_key_name}\{instance_name}",
                port_name=port_name,
            )
            if device is not None:
                devices.append(device)
    return _dedupe_greaseweazle_devices(devices)


def _list_windows_greaseweazle_devices():
    return (
        _list_windows_greaseweazle_devices_from_pnp()
        or _list_windows_greaseweazle_devices_from_registry()
    )


def list_greaseweazle_devices():
    devices = []
    seen_paths = set()

    serial_dir = "/dev/serial/by-id"
    if os.path.isdir(serial_dir):
        for entry in sorted(os.listdir(serial_dir)):
            if "greaseweazle" not in entry.lower():
                continue
            symlink_path = os.path.join(serial_dir, entry)
            real_path = os.path.realpath(symlink_path)
            if real_path in seen_paths:
                continue
            seen_paths.add(real_path)
            devices.append(GreaseweazleDeviceInfo(path=real_path, label=entry))

    if devices:
        return devices

    if os.name == "nt":
        devices = _list_windows_greaseweazle_devices()
        if devices:
            return devices

    gw = _find_gw()
    if not gw:
        return []

    result = subprocess.run(
        [gw, "info"],
        timeout=5.0,
        text=True,
        capture_output=True,
        check=False,
        **windows_subprocess_kwargs(),
    )
    if result.returncode != 0:
        return []

    match = re.search(r"^\s*Port:\s*(\S+)", result.stdout or "", re.MULTILINE)
    if not match:
        return []

    default_path = match.group(1).strip()
    return [GreaseweazleDeviceInfo(path=default_path, label="Default Greaseweazle")]


def _require_command(command_name):
    path = shutil.which(command_name) or _find_bundled_command(command_name)
    if not path:
        raise FloppyDependencyError(_dependency_command_message(command_name))
    return path


def _mformat_args_for_disk_format(disk_format):
    if not isinstance(disk_format, DiskFormat):
        raise FloppyImageError("Invalid disk format.")
    args = MFORMAT_SIZE_OPTIONS.get(disk_format.key)
    if not args:
        raise FloppyImageError(
            f"Unsupported disk format for image creation: {disk_format.label}. "
            "Choose one of the IBM floppy formats listed in the dialog."
        )
    return list(args)


def _protected_layout_for_disk_format(disk_format):
    if not isinstance(disk_format, DiskFormat):
        disk_format = GW_FORMAT_BY_KEY.get(_disk_format_key(disk_format))
    if not isinstance(disk_format, DiskFormat):
        return None
    for layout in _PROTECTED_FAT12_LAYOUTS:
        if _layout_total_size(layout) == disk_format.size_bytes:
            return layout
    return None


def _create_blank_fat12_image_from_layout(output_path, layout, volume_label):
    total_size = _layout_total_size(layout)
    payload = bytearray(total_size)
    label_bytes = (volume_label or "NO NAME").encode("ascii", errors="replace")
    # A new disk needs its own volume ID even when format and label match.
    # Existing-image edits and recovery retain their original boot sectors.
    serial = uuid.uuid4().int & 0xFFFFFFFF
    payload[:_YAMAHA_BYTES_PER_SECTOR] = _build_standard_fat12_boot_sector(layout, serial, label_bytes)

    fat_signature = bytes([int(layout["media_descriptor"]) & 0xFF, 0xFF, 0xFF])
    fat_offset = _layout_fat_offset(layout)
    fat_size = _layout_fat_size(layout)
    for fat_index in range(int(layout["num_fats"])):
        offset = fat_offset + fat_index * fat_size
        payload[offset:offset + len(fat_signature)] = fat_signature

    with open(output_path, "wb") as handle:
        handle.write(payload)


def _write_image_direct(source_img, output_path, output_ext, disk_format, *, verify_contents=False):
    output_ext = output_ext.lower().lstrip(".")
    if output_ext in RAW_IMAGE_EXTENSIONS:
        shutil.copy2(source_img, output_path)
        return None
    if output_ext not in SUPPORTED_IMAGE_EXTENSIONS:
        raise FloppyImageError(_unsupported_image_type_message(output_ext, for_output=True))
    output = _gw_convert(source_img, output_path, disk_format.key)
    if verify_contents:
        verify_image_payloads(output_path, source_img, disk_format)
    return _gw_sector_report(
        "convert",
        _parse_gw_sector_map(output, disk_format),
        title="Greaseweazle Conversion Sector Map",
        summary=f"Converted the image to {output_ext.upper()} using {disk_format.label}.",
        disk_format=disk_format,
    )


def verify_image_sectors(delivered_path, captured_raw_path, disk_format, *, cancel_callback=None):
    """Decode an exact capture and compare every byte, including non-FAT sectors."""
    with tempfile.TemporaryDirectory(prefix="aps_verify_capture_") as temp_dir:
        _raise_if_cancelled(cancel_callback)
        readback = os.path.join(temp_dir, "readback.img")
        _gw_convert(delivered_path, readback, disk_format.key, cancel_callback=cancel_callback)
        _raise_if_cancelled(cancel_callback)
        with open(captured_raw_path, "rb") as captured, open(readback, "rb") as decoded:
            if captured.read() != decoded.read():
                raise FloppyImageError(
                    "Converted image verification failed: sector data differs from the captured floppy."
                )
        _raise_if_cancelled(cancel_callback)


def verify_image_payloads(delivered_path, prepared_raw_path, disk_format, *, cancel_callback=None):
    """Reopen delivered bytes, decoding HFE if needed, and compare all files.

    Conversion has already produced the prepared payloads, so byte equality at
    this boundary also protects their titles, musical events and catalog order.
    This cannot detect sectors lost while preparing the working image or
    establish compatibility with an instrument or physical playback.
    """
    with tempfile.TemporaryDirectory(prefix="aps_verify_image_") as temp_dir:
        _raise_if_cancelled(cancel_callback)
        delivered_raw = os.fspath(delivered_path)
        if image_extension(delivered_raw) not in RAW_IMAGE_EXTENSIONS:
            delivered_raw = os.path.join(temp_dir, "readback.img")
            _gw_convert(
                delivered_path, delivered_raw, disk_format.key,
                cancel_callback=cancel_callback,
            )
        # Verify every file, including records hidden from the editor's list.
        # One FAT traversal per image also catches duplicate directory paths.
        expected = _fat12_edit_payloads(prepared_raw_path)
        _raise_if_cancelled(cancel_callback)
        actual = _fat12_edit_payloads(delivered_raw)
        if set(expected) != set(actual):
            missing = sorted(set(expected) - set(actual))
            extra = sorted(set(actual) - set(expected))
            raise FloppyImageError(
                f"Delivered image verification failed: missing files {missing}; unexpected files {extra}."
            )
        digests = {}
        for expected_path, prepared in expected.items():
            _raise_if_cancelled(cancel_callback)
            delivered = actual[expected_path]
            if prepared != delivered:
                raise FloppyImageError(f"Delivered image verification failed: contents differ for {expected_path}.")
            digests[expected_path] = hashlib.sha256(delivered).hexdigest()
        return {"confidence": "contents_verified", "files_verified": len(digests), "sha256_by_file": digests,
                "hardware_tested": False}


def _verify_physical_floppy_contents(prepared_path, target_kind, target, disk_format,
                                    *, progress_callback=None, cancel_callback=None,
                                    verify_entire_image=False):
    _notify_progress(progress_callback, 0, 0, "Reading back floppy contents for verification...")
    with tempfile.TemporaryDirectory(prefix="aps_floppy_readback_") as verify_dir:
        readback_path = os.path.join(verify_dir, "readback.img")
        try:
            if target_kind == "floppy_usb":
                read_size = target.size_bytes or disk_format.size_bytes
                if verify_entire_image:
                    # A smaller logical volume may occupy only a prefix of the
                    # medium. Verify every byte we wrote, not its untouched tail.
                    read_size = os.path.getsize(prepared_path)
                    if read_size <= 0:
                        raise FloppyImageError("The prepared format image is empty.")
                    capacity = int(target.size_bytes or 0)
                    if capacity > 0 and read_size > capacity:
                        raise FloppyImageError(
                            "The prepared format image exceeds the reported floppy capacity."
                        )
                _read_block_device(
                    target.path, readback_path, read_size,
                    progress_callback=progress_callback, cancel_callback=cancel_callback,
                    uncached=True,
                )
            else:
                _gw_read_floppy(target, readback_path, progress_callback=progress_callback,
                                cancel_callback=cancel_callback)
            if verify_entire_image and floppy_save_recovery.digest(readback_path) != floppy_save_recovery.digest(prepared_path):
                raise FloppyImageError("The physical floppy differs from the prepared format image.")
            _notify_progress(progress_callback, 0, 0, "Verifying saved files...")
            return verify_image_payloads(readback_path, prepared_path, disk_format,
                                         cancel_callback=cancel_callback)
        except FloppyOperationCancelled:
            raise
        except Exception as exc:
            raise FloppyImageError(f"Files were written, but readback verification failed: {exc}") from exc


def _finish_temp_output(
    temp_path, output_path, *, before_replace=None, replace_existing=True,
    check_cancel=None, published_callback=None,
):
    temp_mode = stat.S_IMODE(os.stat(temp_path).st_mode)
    readonly_windows_stage = os.name == "nt" and not temp_mode & stat.S_IWUSR
    # Windows needs a writable descriptor to sync. copy2 may have inherited
    # read-only permissions from the source; change only this private stage.
    if readonly_windows_stage:
        os.chmod(temp_path, temp_mode | stat.S_IWUSR)
    try:
        with open(temp_path, "rb+" if os.name == "nt" else "rb") as handle:
            os.fsync(handle.fileno())
    finally:
        if readonly_windows_stage:
            os.chmod(temp_path, temp_mode)
    if not replace_existing:
        if before_replace is not None:
            before_replace(output_path)
        # Replacement was not approved for this destination. Exclusive
        # publication also protects files created after destination validation.
        # The caller owns cleanup of the stage retained by publish_new_file.
        publish_new_file(
            temp_path, output_path, check_cancel=check_cancel,
            published_callback=published_callback,
        )
        return output_path

    def check_replacement():
        if check_cancel is not None:
            check_cancel()
        if before_replace is not None:
            before_replace(output_path)

    check_replacement()
    try:
        os.replace(temp_path, output_path)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # Never copy directly onto an existing destination: a short write or
        # disconnected drive must leave the previous image intact.
        fd, local_temp = tempfile.mkstemp(
            prefix=".aps_image_", suffix=".tmp",
            dir=os.path.dirname(os.path.abspath(output_path)),
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                shutil.copy2(temp_path, local_temp)
                os.fsync(handle.fileno())
            check_replacement()
            os.replace(local_temp, output_path)
        finally:
            try:
                if os.name == "nt":
                    os.chmod(local_temp, stat.S_IRUSR | stat.S_IWUSR)
                os.remove(local_temp)
            except OSError:
                # A disconnected drive can prevent cleanup too; preserve the
                # original copy, sync, or replacement failure for the caller.
                pass
        # Once the replacement has succeeded, failure to clean up the
        # original stage must not be mistaken for an unpublished save.
        with suppress(OSError):
            if readonly_windows_stage:
                os.chmod(temp_path, temp_mode | stat.S_IWUSR)
            os.remove(temp_path)
    return output_path


def create_blank_floppy_image(output_path, disk_format, volume_label="NO NAME", cancel_callback=None):
    output_path = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    if os.path.exists(output_path):
        os.remove(output_path)

    _raise_if_cancelled(cancel_callback)
    layout = None
    if disk_format.key not in MFORMAT_SIZE_OPTIONS:
        layout = _protected_layout_for_disk_format(disk_format)

    if layout is not None:
        _create_blank_fat12_image_from_layout(output_path, layout, volume_label)
    else:
        mformat = _require_command("mformat")
        _run_command(
            [
                mformat,
                "-C",
                "-i",
                output_path,
                "-v",
                _volume_label_for_mformat(volume_label),
                *_mformat_args_for_disk_format(disk_format),
                "::",
            ],
            f"Could not create a blank {disk_format.label} image",
            cancel_callback=cancel_callback,
        )
    _raise_if_cancelled(cancel_callback)
    read_image_listing(output_path)
    return output_path


def _create_empty_pianodir_file(temp_dir, metadata=None):
    pianodir_path = os.path.join(temp_dir, f"{uuid.uuid4().hex}_{PIANODIR_FILENAME}")
    with open(pianodir_path, "wb") as handle:
        handle.write(build_pianodir_bytes([], metadata=metadata))
    return pianodir_path


def _delete_eseq_directory_entries_from_image(target_img, cancel_callback=None):
    listing = read_image_listing(target_img)
    mdel = _require_command("mdel")
    for entry in listing.entries:
        _raise_if_cancelled(cancel_callback)
        if not is_eseq_directory_path(entry.path):
            continue
        _run_mtools_image_command(
            _run_command,
            [mdel, "-i", target_img, mtools_path(entry.path)],
            f"Could not replace existing {entry.path} in image",
            cancel_callback=cancel_callback,
        )


def _write_empty_pianodir_to_image(target_img, temp_dir, metadata=None, cancel_callback=None):
    pianodir_path = _create_empty_pianodir_file(temp_dir, metadata=metadata)
    _delete_eseq_directory_entries_from_image(target_img, cancel_callback=cancel_callback)
    _copy_host_file_into_image(target_img, pianodir_path, PIANODIR_FILENAME, cancel_callback=cancel_callback)


def _delete_image_entries(target_img, entries, *, cancel_callback=None):
    entries = list(entries or ())
    if not entries:
        return
    mdel = _require_command("mdel")
    for entry in sorted(entries, key=lambda item: item.path.lower()):
        _raise_if_cancelled(cancel_callback)
        _run_mtools_image_command(
            _run_command,
            [mdel, "-i", target_img, mtools_path(entry.path)],
            f"Could not remove {entry.path} from image",
            cancel_callback=cancel_callback,
        )


def _prepare_existing_formatted_image(
    target_img,
    entries,
    temp_dir,
    *,
    eseq_disk=False,
    metadata=None,
    cancel_callback=None,
):
    _delete_image_entries(target_img, entries, cancel_callback=cancel_callback)
    if eseq_disk:
        pianodir_path = _create_empty_pianodir_file(temp_dir, metadata=metadata)
        _copy_host_file_into_image(
            target_img,
            pianodir_path,
            PIANODIR_FILENAME,
            cancel_callback=cancel_callback,
        )


def _prepare_existing_formatted_usb_floppy(
    drive_path,
    entries,
    temp_dir,
    *,
    eseq_disk=False,
    metadata=None,
    progress_callback=None,
    cancel_callback=None,
):
    entries = sorted(list(entries or ()), key=lambda item: item.path.lower())
    pianodir_path = _create_empty_pianodir_file(temp_dir, metadata=metadata) if eseq_disk else None
    total_steps = max(1, len(entries) + (1 if eseq_disk else 0) + 1)
    step = 0
    root = _windows_filesystem_root(drive_path) if os.name == "nt" else None
    permission_hint = (
        "Close File Explorer windows using the floppy, make sure the disk is not write-protected, "
        "and try again."
    )

    if root:
        for entry in entries:
            _raise_if_cancelled(cancel_callback)
            step += 1
            _notify_progress(progress_callback, step, total_steps, f"Clearing {entry.path} from floppy...")
            target_path = _windows_drive_file_path(root, entry.path)
            try:
                if os.path.isfile(target_path) or os.path.islink(target_path):
                    os.remove(target_path)
            except OSError as exc:
                raise FloppyImageError(
                    f"Could not remove {entry.path} from the floppy: {exc}\n\n{permission_hint}"
                ) from exc
        if pianodir_path:
            _raise_if_cancelled(cancel_callback)
            step += 1
            _notify_progress(progress_callback, step, total_steps, "Adding empty PIANODIR.FIL...")
            try:
                shutil.copy2(pianodir_path, _windows_drive_file_path(root, PIANODIR_FILENAME))
            except OSError as exc:
                raise FloppyImageError(
                    f"Could not add PIANODIR.FIL to the floppy: {exc}\n\n{permission_hint}"
                ) from exc
    else:
        mdel = _require_command("mdel") if entries else None
        for entry in entries:
            _raise_if_cancelled(cancel_callback)
            step += 1
            _notify_progress(progress_callback, step, total_steps, f"Clearing {entry.path} from floppy...")
            _run_command(
                [mdel, "-i", drive_path, mtools_path(entry.path)],
                f"Could not remove {entry.path} from the floppy",
                cancel_callback=cancel_callback,
            )
        if pianodir_path:
            _raise_if_cancelled(cancel_callback)
            step += 1
            _notify_progress(progress_callback, step, total_steps, "Adding empty PIANODIR.FIL...")
            _run_mcopy_host_to_image(
                _run_command,
                drive_path,
                pianodir_path,
                PIANODIR_FILENAME,
                "Could not add PIANODIR.FIL to the floppy",
                cancel_callback=cancel_callback,
            )

    _raise_if_cancelled(cancel_callback)
    _notify_progress(progress_callback, total_steps, total_steps, "Checking floppy directory...")
    read_image_listing(drive_path)


def _clean_ascii_temp_filename(filename, fallback="FILE"):
    cleaned = "".join(
        ch if ch.isascii() and (ch.isalnum() or ch in "._-") else "_"
        for ch in str(filename or "")
    ).strip("._")
    return cleaned or fallback


def _temporary_song_path(directory, filename):
    # Only the extension can affect format detection. A VFAT basename may
    # already occupy the entire host filename limit before adding a prefix.
    extension = os.path.splitext(os.path.basename(filename))[1]
    if len(extension) > 16 or not extension.isascii():
        extension = ""
    return os.path.join(directory, uuid.uuid4().hex + extension)


def _mtools_host_source_path(host_path, image_path):
    host_path = os.fsdecode(host_path)
    if host_path.isascii():
        return host_path, ""
    temp_dir = tempfile.mkdtemp(prefix="aps_mtools_host_")
    try:
        alias_path = _temporary_song_path(temp_dir, image_path or host_path)
        shutil.copy2(host_path, alias_path)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return alias_path, temp_dir


def _mtools_host_destination_path(dest_path, image_path):
    dest_path = os.fsdecode(dest_path)
    if dest_path.isascii():
        return dest_path, ""
    temp_dir = tempfile.mkdtemp(prefix="aps_mtools_dest_")
    return _temporary_song_path(temp_dir, image_path or dest_path), temp_dir


def _mcopy_destination_argument(path):
    if os.name != "nt":
        return path
    # mcopy treats a leading drive letter as an mtools volume, even for a
    # host output. Its Windows build recognizes absolute paths with slashes.
    absolute = ntpath.abspath(path).replace("\\", "/")
    return absolute if absolute.startswith("//") else "//?/" + absolute


def _run_mcopy_host_to_image(command_runner, target_img, host_path, image_path, error_message,
                             cancel_callback=None, *, preserve_mtime=False):
    mcopy = _require_command("mcopy")
    mcopy_host_path, cleanup_dir = _mtools_host_source_path(host_path, image_path)
    try:
        _run_mtools_image_command(
            command_runner,
            [mcopy, *(["-m"] if preserve_mtime else []), "-i", target_img, mcopy_host_path, mtools_path(image_path)],
            error_message,
            cancel_callback=cancel_callback,
        )
    finally:
        if cleanup_dir:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


def _copy_host_file_into_image(target_img, host_path, image_path, cancel_callback=None):
    if not os.path.isfile(host_path):
        raise FloppyImageError(f"File to add no longer exists: {host_path}")
    if is_eseq_file(host_path) and not is_dos83_filename(os.path.basename(image_path)):
        raise FloppyImageError(
            f"E-SEQ file '{os.path.basename(image_path)}' must use a DOS 8.3 filename."
        )
    _run_mcopy_host_to_image(
        _run_command,
        target_img,
        host_path,
        image_path,
        f"Could not add {os.path.basename(host_path)} to image",
        cancel_callback=cancel_callback,
    )


def _is_image_capacity_error(exc):
    message = str(exc).lower()
    return "disk full" in message or "no directory slots" in message


def _song_catalog_references(name, payload):
    if name == SMART_PIANOSOFT_SONG_CATALOG_NAME:
        return [song.filename for song in parse_smart_pianosoft_song_catalog(payload)]
    if name == MUSICDIR_FILENAME:
        return [entry["filename"] for entry in parse_music_dir(payload)]
    count = int.from_bytes(payload[PIANODIR_COUNT_OFFSET:PIANODIR_COUNT_OFFSET + 2], "little") - 1
    return [decode_dos83_name(payload[offset:offset + 11]) for offset in (
        len(PIANODIR_HEADER) + index * PIANODIR_TRACK_SIZE for index in range(count)
    )]


def _pack_split_catalog_images(
    file_specs, temp_dir, disk_format, *, volume_label, progress_callback=None,
    cancel_callback=None, capacity_split=False, allow_split=True,
):
    """Split for storage or track limits, reserving each disk's Yamaha catalogs.

    Leave sets that fit on one disk unchanged, preserving supplied catalog
    bytes exactly when neither storage nor catalog track limits require a split.
    """
    templates = {}
    explicit_midi_records = {}
    midi_template_records = {}
    disk_catalog = None
    files = []
    variants = {
        PIANODIR_FILENAME: (ESEQ_VARIANT_DISKLAVIER, PIANODIR_MAX_TRACKS),
        MUSICDIR_FILENAME: (ESEQ_VARIANT_CLAVINOVA, CLAVINOVA_MUSICDIR_MAX_TRACKS),
        SMART_PIANOSOFT_SONG_CATALOG_NAME: ("midi", 999),
    }
    for spec in file_specs:
        if isinstance(spec, dict):
            host_path, image_path = spec["host_path"], spec["image_path"]
            display_name = spec.get("display_name") or os.path.basename(image_path)
        else:
            host_path, image_path = spec[:2]
            display_name = spec[2] if len(spec) > 2 else os.path.basename(image_path)
        image_path = _normalize_image_path(image_path)
        name = dos_filename_key(image_path)
        if isinstance(spec, dict) and "yamaha_song_record" in spec:
            # An image collection can exceed one catalog's three-digit count.
            # Carry each full record beside its song until disks are planned;
            # the bounded template supplies only the shared header fields.
            record = spec["yamaha_song_record"]
            try:
                songs = parse_smart_pianosoft_song_catalog(
                    build_smart_pianosoft_song_catalog(b"", [record]),
                )
                if len(songs) != 1 or dos_filename_key(songs[0].filename) != name:
                    raise ValueError("song record does not match its image filename")
            except (TypeError, ValueError) as exc:
                raise FloppyImageError(f"Invalid Yamaha catalog record for {image_path}: {exc}") from exc
            explicit_midi_records[name] = songs[0].raw_record
        if name == SMART_PIANOSOFT_DISK_CATALOG_NAME:
            with open(host_path, "rb") as handle:
                disk_catalog = handle.read()
            disk_spec = (host_path, image_path, display_name)
            disk_index = len(files)
        elif name in variants:
            with open(host_path, "rb") as handle:
                templates[name] = handle.read()
        else:
            files.append((host_path, image_path, display_name))
    if not templates:
        return None
    if disk_catalog is not None and SMART_PIANOSOFT_SONG_CATALOG_NAME not in templates:
        files.insert(disk_index, disk_spec)
        disk_catalog = None

    def build_catalog(name, tracks):
        try:
            if name == SMART_PIANOSOFT_SONG_CATALOG_NAME:
                if name not in midi_template_records:
                    midi_template_records[name] = {
                        dos_filename_key(song.filename): song.raw_record
                        for song in parse_smart_pianosoft_song_catalog(templates[name])
                    }
                source_records = midi_template_records[name]
                records = []
                for track in tracks:
                    key = dos_filename_key(track.image_path)
                    record = explicit_midi_records.get(key, source_records.get(key))
                    if record is not None:
                        records.append(record)
                    else:
                        with open(track.local_path, "rb") as handle:
                            header = handle.read(14)
                        title = read_first_title_from_midi(track.local_path)
                        records.append(build_smart_pianosoft_song_record(
                            track.image_path, title or os.path.splitext(track.image_path)[0],
                            midi_format=int.from_bytes(header[8:10], "big"),
                        ))
                return build_smart_pianosoft_song_catalog(templates[name], records)
            return build_eseq_directory_subset(name, templates[name], tracks)
        except ValueError as exc:
            raise FloppyImageError(f"Could not prepare {name} for a split export: {exc}") from exc

    items = []
    for host_path, image_path, display_name in files:
        _raise_if_cancelled(cancel_callback)
        catalog = next((name for name in templates
                        if (is_midi_file(host_path) if variants[name][0] == "midi"
                            else _host_file_matches_eseq_variant(host_path, variants[name][0]))), None)
        items.append((host_path, image_path, display_name, os.path.getsize(host_path), catalog))
    if not capacity_split and all(
        sum(item[4] == name for item in items) <= variants[name][1]
        for name in templates
    ):
        return None
    if not allow_split:
        raise FloppyImageError(
            "The prepared songs do not fit on one floppy disk. "
            "Remove songs from the list and try again."
        )

    # Validate even catalogs whose songs occur only on a later disk. Nothing
    # from this set is converted or published until every disk is complete.
    for name in templates:
        build_catalog(name, [])
    for name in templates:
        if not any(item[4] == name for item in items):
            kind = "MIDI" if variants[name][0] == "midi" else "E-SEQ"
            raise FloppyImageError(f"Cannot split {name}: no matching {kind} songs were supplied.")
        if name == SMART_PIANOSOFT_SONG_CATALOG_NAME and explicit_midi_records:
            # Staged records already follow the editor's order, including songs
            # beyond the bounded template. Sorting by that partial template
            # would move songs without template entries to the end.
            continue
        order = {dos_filename_key(path): index for index, path in enumerate(
            _song_catalog_references(name, templates[name])
        )}
        ordered = iter(sorted(
            (item for item in items if item[4] == name),
            key=lambda item: order.get(dos_filename_key(item[1]), len(order)),
        ))
        # FAT directory order can differ from playback order. Keep playback
        # sequential across disks, leaving unrelated file positions intact.
        items = [next(ordered) if item[4] == name else item for item in items]

    def start_image(number):
        _raise_if_cancelled(cancel_callback)
        raw_path = os.path.join(temp_dir, f"catalog_part_{number:03d}.img")
        return create_blank_floppy_image(
            raw_path, disk_format, volume_label=volume_label, cancel_callback=cancel_callback,
        )

    first_image = start_image(1)
    blank = read_image_listing(first_image)
    with open(first_image, "rb") as handle:
        # create_blank_floppy_image reserves one root slot for its volume label.
        root_slots = _geometry_from_boot_sector(handle.read(512)).root_entries - 1

    def fitting_catalogs(group):
        catalogs = {}
        for name in templates:
            tracks = [PianodirTrackEntry(item[1], item[0], "")
                      for item in group if item[4] == name]
            if len(tracks) > variants[name][1]:
                return None
            if tracks:
                catalogs[name] = build_catalog(name, tracks)
        if SMART_PIANOSOFT_SONG_CATALOG_NAME in catalogs and disk_catalog is not None:
            catalogs[SMART_PIANOSOFT_DISK_CATALOG_NAME] = disk_catalog
        used_bytes = sum(allocated_size(item[3], blank.cluster_size) for item in group)
        used_bytes += sum(allocated_size(len(data), blank.cluster_size) for data in catalogs.values())
        used_slots = sum(_mtools_filename_root_slots(item[1]) for item in group) + len(catalogs)
        return catalogs if used_bytes <= blank.free_space and used_slots <= root_slots else None

    groups = []
    current = []
    current_catalogs = {}
    for item in items:
        _raise_if_cancelled(cancel_callback)
        catalogs = fitting_catalogs([*current, item])
        if catalogs is None and current:
            groups.append((current, current_catalogs))
            current = []
            catalogs = fitting_catalogs([item])
        if catalogs is None:
            description = ("its Yamaha MIDI catalogs" if item[4] == SMART_PIANOSOFT_SONG_CATALOG_NAME
                           else "its E-SEQ directory catalog")
            raise FloppyImageError(
                f"'{item[2]}' is too large to fit on a {disk_format.label} image "
                f"with {description}."
            )
        current.append(item)
        current_catalogs = catalogs
    if current:
        groups.append((current, current_catalogs))

    raw_images = []
    for number, (group, catalogs) in enumerate(groups, start=1):
        raw_path = first_image if number == 1 else start_image(number)
        for host_path, image_path, display_name, _size, _catalog in group:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(
                progress_callback, number - 1, len(groups),
                f"Packing {display_name} into image {number}...",
            )
            _copy_host_file_into_image(raw_path, host_path, image_path, cancel_callback=cancel_callback)
        for name, payload in catalogs.items():
            catalog_path = os.path.join(temp_dir, name)
            with open(catalog_path, "wb") as handle:
                handle.write(payload)
            _copy_host_file_into_image(raw_path, catalog_path, name, cancel_callback=cancel_callback)

        # Container verification compares against this raw disk; also verify
        # the catalogs themselves before they can become that reference.
        listing = read_image_listing(raw_path)
        actual_names = {dos_filename_key(entry.path) for entry in listing.entries}
        expected_names = {dos_filename_key(item[1]) for item in group} | set(catalogs)
        if actual_names != expected_names:
            raise FloppyImageError("Generated image verification failed: packed file names differ.")
        for name, expected_payload in catalogs.items():
            _raise_if_cancelled(cancel_callback)
            payload = _read_fat12_file_bytes(raw_path, name)
            if payload != expected_payload:
                raise FloppyImageError(f"Generated image verification failed: packed contents differ for {name}.")
            if name == SMART_PIANOSOFT_DISK_CATALOG_NAME:
                continue
            references = [dos_filename_key(path) for path in _song_catalog_references(name, payload)]
            songs = [dos_filename_key(item[1]) for item in group if item[4] == name]
            if references != songs:
                raise FloppyImageError(
                    f"Generated image verification failed: {name} song references or order differ from the prepared songs."
                )
        raw_images.append(raw_path)
    return raw_images


def create_floppy_images_from_files(
    file_specs,
    output_path,
    output_ext,
    disk_format,
    *,
    volume_label="NO NAME",
    progress_callback=None,
    sector_report_callback=None,
    allow_split=True,
    validate_output_path=None,
    cancel_callback=None,
    replace_existing=False,
):
    if not file_specs:
        raise FloppyImageError("There are no files to save into an image. Add MIDI or E-SEQ files first.")

    output_path = os.path.abspath(output_path)
    if validate_output_path is not None:
        validate_output_path(output_path)
    output_dir = os.path.dirname(output_path)
    os.makedirs(output_dir, exist_ok=True)

    total_files = len(file_specs)
    temp_dir = tempfile.mkdtemp(prefix="aps_new_floppy_image_")
    raw_images = []
    staged_outputs = []
    published_outputs = []
    current_img = None
    current_count = 0

    def start_new_image(image_number):
        _raise_if_cancelled(cancel_callback)
        raw_path = os.path.join(temp_dir, f"part_{image_number:03d}.img")
        _notify_progress(
            progress_callback,
            max(0, min(total_files, len(raw_images))),
            total_files,
            f"Preparing blank {disk_format.label} image {image_number}...",
        )
        return create_blank_floppy_image(raw_path, disk_format, volume_label=volume_label)

    try:
        current_img = start_new_image(1)

        for index, spec in enumerate(file_specs, start=1):
            _raise_if_cancelled(cancel_callback)
            if isinstance(spec, dict):
                host_path = spec["host_path"]
                image_path = spec["image_path"]
                display_name = spec.get("display_name") or os.path.basename(image_path)
            else:
                host_path, image_path = spec[:2]
                display_name = spec[2] if len(spec) > 2 else os.path.basename(image_path)

            _notify_progress(
                progress_callback,
                index - 1,
                total_files,
                f"Packing {display_name} into image {len(raw_images) + 1}...",
            )

            try:
                _copy_host_file_into_image(current_img, host_path, image_path, cancel_callback=cancel_callback)
                current_count += 1
                continue
            except FloppyImageError as exc:
                if not _is_image_capacity_error(exc):
                    raise

            if current_count == 0:
                raise FloppyImageError(
                    f"'{display_name}' is too large to fit on a {disk_format.label} image. "
                    "Remove the file, choose a larger disk format, or split the set across multiple images."
                )

            if not allow_split:
                raise FloppyImageError(
                    "The prepared songs do not fit on one floppy disk. "
                    "Remove songs from the list and try again."
                )

            raw_images.append(current_img)
            current_img = start_new_image(len(raw_images) + 1)
            current_count = 0

            try:
                _copy_host_file_into_image(current_img, host_path, image_path, cancel_callback=cancel_callback)
                current_count = 1
            except FloppyImageError as exc:
                if _is_image_capacity_error(exc):
                    raise FloppyImageError(
                        f"'{display_name}' is too large to fit on a {disk_format.label} image. "
                        "Remove the file, choose a larger disk format, or split the set across multiple images."
                    ) from exc
                raise

        if current_img is not None:
            raw_images.append(current_img)

        catalog_images = _pack_split_catalog_images(
            file_specs, temp_dir, disk_format, volume_label=volume_label,
            progress_callback=progress_callback, cancel_callback=cancel_callback,
            capacity_split=len(raw_images) > 1, allow_split=allow_split,
        )
        if catalog_images is not None:
            raw_images = catalog_images

        base_path, _ = os.path.splitext(output_path)
        total_images = len(raw_images)
        digits = max(2, len(str(total_images)))
        written_paths = []
        output_paths = [
            output_path if total_images == 1 else
            f"{base_path}_{index:0{digits}d}.{output_ext.lower().lstrip('.')}"
            for index in range(1, total_images + 1)
        ]
        if validate_output_path is not None:
            for final_path in output_paths:
                validate_output_path(final_path)

        collision_message = (
            "Image output already exists: {}. Choose a different output name or folder."
        )

        def validate_destination(path):
            if validate_output_path is not None:
                validate_output_path(path)
            if (total_images > 1 or not replace_existing) and os.path.lexists(path):
                raise FloppyImageError(collision_message.format(path))

        # Check the complete generated list before preparing or publishing any
        # outputs, including directories and dangling symlinks.
        for final_path in output_paths:
            validate_destination(final_path)

        for index, (raw_img, final_path) in enumerate(zip(raw_images, output_paths), start=1):
            _raise_if_cancelled(cancel_callback)
            _notify_progress(
                progress_callback,
                index,
                total_images,
                f"Writing image {index} of {total_images}...",
            )

            # Keep split stages in the private workspace. FAT/exFAT must copy
            # them during exclusive publication; destination-side stages would
            # consume space for both the prepared set and its delivered copies.
            staging_path = (
                os.path.join(temp_dir, os.path.basename(final_path))
                if total_images > 1 else final_path
            )
            temp_output = _capture_temp_output_path(
                staging_path, suffix=f".{output_ext.lower().lstrip('.')}",
            )
            staged_outputs.append((temp_output, final_path, None))
            report = _write_image_direct(
                raw_img, temp_output, output_ext, disk_format, verify_contents=True,
            )
            staged_outputs[-1] = (temp_output, final_path, report)

        # A corrupt later conversion must not leave an earlier disk published.
        # Recheck every destination after conversion, then publish exclusively
        # unless replacement of this single output was explicitly approved.
        for final_path in output_paths:
            validate_destination(final_path)
        for temp_output, final_path, report in staged_outputs:
            _raise_if_cancelled(cancel_callback)
            try:
                _finish_temp_output(
                    temp_output, final_path, before_replace=validate_destination,
                    replace_existing=total_images == 1 and replace_existing,
                    check_cancel=lambda: _raise_if_cancelled(cancel_callback),
                    published_callback=published_outputs.append,
                )
            except FileExistsError as exc:
                raise FloppyImageError(collision_message.format(final_path)) from exc
            if report is not None and sector_report_callback is not None:
                sector_report_callback(report)

            written_paths.append(final_path)

        return written_paths
    except BaseException as exc:
        # Roll back the set before discarding its private stages. Receipts
        # come from exclusive creation, not from inspecting a path afterward.
        # Ignore cancellation during cleanup so the entire set is considered.
        retained = list(getattr(exc, "retained_paths", ()))
        recovery_directories = []
        cleanup_errors = []
        for publication in reversed(published_outputs):
            try:
                retained.extend(publication.remove_if_unchanged())
            except OSError as cleanup_error:
                retained.extend(getattr(cleanup_error, "retained_paths", ()) or (publication.destination,))
                if getattr(cleanup_error, "recovery_directory", ""):
                    recovery_directories.append(cleanup_error.recovery_directory)
                cleanup_errors.append(f"{publication.destination}: {cleanup_error}")
        if retained:
            retained = list(dict.fromkeys(retained))
            error_type = (
                FloppyOperationCancelled
                if isinstance(getattr(exc, "original_exception", exc), FloppyOperationCancelled)
                and not cleanup_errors
                else FloppyImageError
            )
            message = (
                f"The image export failed: {exc}\n\n"
                "The numbered image set is incomplete. Files were retained for recovery at these paths:\n"
                + "\n".join(retained)
                + "\n\nReconnect the destination if needed and review these files before retrying, "
                "or choose a different output name or folder. Changed or unverified files were kept."
            )
            if cleanup_errors:
                message += "\n\nCleanup could not be completed:\n" + "\n".join(cleanup_errors)
            error = error_type(message)
            error.retained_paths = tuple(retained)
            error.recovery_directories = tuple(dict.fromkeys(recovery_directories))
            error.rollback_errors = tuple(cleanup_errors)
            raise error from exc
        raise
    finally:
        try:
            for temp_output, _final_path, _report in staged_outputs:
                if os.path.exists(temp_output):
                    os.remove(temp_output)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _disk_format_key(disk_format):
    if isinstance(disk_format, DiskFormat):
        return disk_format.key
    return str(disk_format or "")


def _gw_expected_sectors_per_track(disk_format):
    layout = DISK_FORMAT_TRACK_LAYOUTS.get(_disk_format_key(disk_format))
    if not layout:
        return 0
    return int(layout.get("sectors_per_track") or 0)


def _gw_expected_track_total(disk_format):
    layout = DISK_FORMAT_TRACK_LAYOUTS.get(_disk_format_key(disk_format))
    if not layout:
        return 0
    return int(layout.get("cylinders") or 0) * int(layout.get("heads") or 0)


_GW_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_GW_YAMAHA_COPY_PROTECTION_STATUS = "p"


def _clean_gw_output_line(line):
    cleaned = _GW_ANSI_ESCAPE_RE.sub("", str(line or ""))
    return cleaned.replace("\b", "").strip()


def _track_status_line_to_counts(clean_line, expected_sectors):
    track_match = re.match(r"^T(?P<cyl>\d+)\.(?P<head>\d+)(?:\s+<-.*)?\s*:\s*(?P<status>.*)$", clean_line)
    if not track_match:
        return None

    status_text = track_match.group("status") or ""
    found = None
    total = None
    pair_match = re.search(r"\b(\d+)\s*/\s*(\d+)\s+sectors?\b", status_text, flags=re.IGNORECASE)
    if pair_match:
        found = int(pair_match.group(1))
        total = int(pair_match.group(2))
    else:
        found_match = re.search(r"\b(\d+)\s+sectors?\b", status_text, flags=re.IGNORECASE)
        if found_match:
            found = int(found_match.group(1))
            total = expected_sectors or found

    if total is None:
        total = expected_sectors
    if found is None:
        failed = re.search(r"\b(?:fail|failed|error|bad|missing|lost|no\s+flux)\b", status_text, flags=re.IGNORECASE)
        found = 0 if failed else total
    if total <= 0:
        return None

    found = max(0, min(int(found), int(total)))
    return {
        "cylinder": int(track_match.group("cyl")),
        "head": int(track_match.group("head")),
        "found": found,
        "total": int(total),
    }


def _sector_rows_from_track_counts(track_counts, disk_format=None):
    if not track_counts:
        return []
    protected_layout = _protected_layout_for_disk_format(disk_format)
    max_cylinder = max(item["cylinder"] for item in track_counts)
    max_sector = max(item["total"] for item in track_counts)
    heads = sorted({item["head"] for item in track_counts})
    grid = {
        (head, sector): [" "] * (max_cylinder + 1)
        for head in heads
        for sector in range(max_sector)
    }
    for item in track_counts:
        cylinder = item["cylinder"]
        head = item["head"]
        found = item["found"]
        total = item["total"]
        missing_count = max(0, total - found)
        yamaha_protected_first_sector = bool(
            protected_layout
            and cylinder == 0
            and head == 0
            and missing_count == 1
        )
        for sector in range(total):
            grid.setdefault((head, sector), [" "] * (max_cylinder + 1))
            if yamaha_protected_first_sector:
                grid[(head, sector)][cylinder] = "x" if sector == 0 else "."
            else:
                grid[(head, sector)][cylinder] = "." if sector < found else "x"

    rows = []
    for head in heads:
        for sector in range(max_sector):
            statuses = "".join(grid.get((head, sector), [" "] * (max_cylinder + 1)))
            if statuses.strip():
                rows.append({"head": head, "sector": sector, "statuses": statuses})
    return rows


def _annotate_yamaha_copy_protection_sector(rows, disk_format=None):
    if not rows or not _protected_layout_for_disk_format(disk_format):
        return

    first_head_sectors = sorted(
        int(row.get("sector", 0))
        for row in rows
        if int(row.get("head", 0)) == 0
    )
    if not first_head_sectors:
        return
    if 0 in first_head_sectors:
        first_sector = 0
    elif 1 in first_head_sectors:
        first_sector = 1
    else:
        return

    for row in rows:
        if int(row.get("head", 0)) != 0 or int(row.get("sector", 0)) != first_sector:
            continue
        statuses = list(str(row.get("statuses", "")))
        if not statuses:
            return
        status = statuses[0]
        if status == "." or not str(status).strip():
            return
        statuses[0] = _GW_YAMAHA_COPY_PROTECTION_STATUS
        row["statuses"] = "".join(statuses)
        return


def _parse_gw_sector_map(output, disk_format=None):
    lines = str(output or "").splitlines()
    rows = []
    track_counts = []
    found = None
    total = None
    expected_sectors = _gw_expected_sectors_per_track(disk_format)
    for line in lines:
        clean_line = _clean_gw_output_line(line)
        found_match = re.search(r"\bFound\s+(\d+)\s+sectors\s+of\s+(\d+)", clean_line)
        if found_match:
            found = int(found_match.group(1))
            total = int(found_match.group(2))
            continue
        row_match = re.match(r"^(?P<head>\d+)\.\s*(?P<sector>\d+):\s*(?P<statuses>\S+)\s*$", clean_line)
        if row_match:
            statuses = row_match.group("statuses")
            rows.append(
                {
                    "head": int(row_match.group("head")),
                    "sector": int(row_match.group("sector")),
                    "statuses": statuses,
                }
            )
            continue
        track_count = _track_status_line_to_counts(clean_line, expected_sectors)
        if track_count is not None:
            track_counts.append(track_count)

    if not rows and track_counts:
        rows = _sector_rows_from_track_counts(track_counts, disk_format)
        found = sum(item["found"] for item in track_counts)
        total = sum(item["total"] for item in track_counts)

    if not rows and found is None and total is None:
        return {}

    _annotate_yamaha_copy_protection_sector(rows, disk_format)
    good = 0
    bad = 0
    protected = 0
    for row in rows:
        for char in row["statuses"]:
            if char == ".":
                good += 1
            elif char == _GW_YAMAHA_COPY_PROTECTION_STATUS:
                protected += 1
            elif str(char).strip():
                bad += 1
    if found is not None and total is not None and found < total:
        bad = max(bad, max(0, total - found - protected))

    return {
        "rows": rows,
        "found": found,
        "total": total,
        "good": good,
        "bad": bad,
        "expected_yamaha_protection": protected,
        "has_failures": bad > 0,
    }


def gw_report_has_unreadable_image_sectors(report):
    """Use the parsed failure count, which excludes Yamaha protection."""
    sector_map = report.get("sector_map") or {}
    return report.get("type") in {"convert", "recover"} and bool(
        sector_map.get("has_failures") or sector_map.get("bad")
    )


def _gw_sector_report(
    report_type,
    sector_map,
    *,
    title="",
    summary="",
    disk_format=None,
    allow_empty_rows=False,
):
    # Some conversions report only a sector count, without a graphical map.
    if report_type == "convert" and sector_map and sector_map.get("has_failures"):
        allow_empty_rows = True
    if not sector_map or (not allow_empty_rows and not sector_map.get("rows")):
        return None
    return {
        "type": str(report_type or "greaseweazle"),
        "title": title or "Greaseweazle Sector Map",
        "summary": summary or "",
        "sector_map": sector_map,
        "disk_format": disk_format,
        "allow_empty_rows": bool(allow_empty_rows),
    }


def _gw_sector_reports(*reports):
    return tuple(report for report in reports if report)


def _gw_recovery_sector_report(sector_map, *, summary="", disk_format=None):
    if not sector_map:
        return None
    return _gw_sector_report(
        "recover",
        sector_map,
        title="Greaseweazle Recovery Sector Map",
        summary=summary,
        disk_format=disk_format,
        allow_empty_rows=True,
    )


def _gw_recovery_no_sector_report(*, summary="", disk_format=None):
    return _gw_recovery_sector_report(
        {"rows": [], "found": None, "total": None, "good": 0, "bad": 0, "has_failures": False},
        summary=summary or "No Greaseweazle sector map was available for this recovery.",
        disk_format=disk_format,
    )


def _gw_recovery_sector_note(sector_map, disk_format):
    if not sector_map or not sector_map.get("has_failures"):
        return ""
    found = sector_map.get("found")
    total = sector_map.get("total")
    bad = int(sector_map.get("bad") or 0)
    format_label = disk_format.label if isinstance(disk_format, DiskFormat) else "the selected format"
    if found is not None and total is not None:
        return (
            f" Greaseweazle reported {found} of {total} expected sector position(s) "
            f"while converting as {format_label}; recovery continued using the partial image."
        )
    if bad:
        return (
            f" Greaseweazle reported {bad} bad or missing sector position(s) "
            f"while converting as {format_label}; recovery continued using the partial image."
        )
    return (
        f" Greaseweazle reported bad or missing sectors while converting as {format_label}; "
        "recovery continued using the partial image."
    )


def _gw_convert(input_path, output_path, disk_format, cancel_callback=None, *, allow_sector_failures=False):
    gw = _find_gw()
    if not gw:
        raise FloppyDependencyError(_missing_greaseweazle_message("convert this image format"))
    if os.path.exists(output_path):
        os.remove(output_path)
    try:
        output = _run_command(
            [gw, "convert", f"--format={disk_format}", input_path, output_path],
            "Image conversion failed",
            cancel_callback=cancel_callback,
        )
    except FloppyOperationCancelled:
        raise
    except FloppyImageError as exc:
        sector_map = _parse_gw_sector_map(str(exc), disk_format)
        raise GreaseweazleConversionError(
            str(exc),
            sector_map=sector_map,
            disk_format=GW_FORMAT_BY_KEY.get(_disk_format_key(disk_format)),
            capture_path=input_path,
        ) from exc

    sector_map = _parse_gw_sector_map(output, disk_format)
    if sector_map.get("has_failures") and not allow_sector_failures:
        found = sector_map.get("found")
        total = sector_map.get("total")
        summary = ""
        if found is not None and total is not None:
            summary = f" Greaseweazle found {found} of {total} expected sector(s)."
        raise GreaseweazleConversionError(
            f"Greaseweazle conversion reported unreadable or missing sectors.{summary}",
            sector_map=sector_map,
            disk_format=GW_FORMAT_BY_KEY.get(_disk_format_key(disk_format)),
            capture_path=input_path,
            reason="sector_failure",
        )
    _normalize_nalbantov_hfe_header(output_path, disk_format)
    return output


def _normalize_nalbantov_hfe_header(output_path, disk_format):
    if image_extension(output_path) != "hfe":
        return False
    interface_mode = HFE_IBMPC_INTERFACE_BY_FORMAT.get(_disk_format_key(disk_format))
    if interface_mode is None:
        return False
    try:
        with open(output_path, "r+b") as handle:
            header = bytearray(handle.read(32))
            if len(header) <= HFE_FLOPPY_INTERFACE_OFFSET or header[:8] != HFE_SIGNATURE:
                return False
            changed = False
            if header[HFE_TRACK_ENCODING_OFFSET] != HFE_ENCODING_ISOIBM_MFM:
                header[HFE_TRACK_ENCODING_OFFSET] = HFE_ENCODING_ISOIBM_MFM
                changed = True
            if header[HFE_FLOPPY_INTERFACE_OFFSET] != interface_mode:
                header[HFE_FLOPPY_INTERFACE_OFFSET] = interface_mode
                changed = True
            if not changed:
                return False
            handle.seek(0)
            handle.write(header)
            return True
    except OSError as exc:
        raise FloppyImageError(f"Could not update HFE compatibility header: {exc}") from exc


def _parse_gw_track_values(set_spec):
    values = []
    seen = set()

    for chunk in (set_spec or "").split(","):
        part = chunk.strip()
        if not part:
            continue

        if "-" in part:
            start_text, end_text = part.split("-", 1)
        else:
            start_text = part
            end_text = part

        try:
            start = int(start_text.strip())
            end = int(end_text.strip())
        except ValueError:
            continue

        step = 1 if end >= start else -1
        for value in range(start, end + step, step):
            if value in seen:
                continue
            seen.add(value)
            values.append(value)

    return values


def _extract_gw_track_total(track_spec):
    cyl_values = []
    head_values = []

    for segment in (track_spec or "").split(":"):
        part = segment.strip()
        if part.startswith("c="):
            cyl_values = _parse_gw_track_values(part[2:])
        elif part.startswith("h="):
            head_values = _parse_gw_track_values(part[2:])

    if not cyl_values or not head_values:
        return 0
    return len(cyl_values) * len(head_values)


def _gw_short_status(status_text):
    status = (status_text or "").strip()
    if not status:
        return ""
    if " from " in status:
        status = status.split(" from ", 1)[0].strip()
    return status


def greaseweazle_read_geometry(disk_format):
    """Selected physical layout; zero counts indicate an unknown geometry."""
    key = _disk_format_key(disk_format)
    if key == "mac.800":
        # Greaseweazle's mac.800 definition has five 16-cylinder GCR zones.
        # This is a display layout, not a constant-sector FAT disk geometry.
        return {
            "disk_format": key, "cylinders": 80, "heads": 2, "sectors_per_track": 0,
            "sectors_per_cylinder": tuple(12 - cylinder // 16 for cylinder in range(80)),
        }
    layout = DISK_FORMAT_TRACK_LAYOUTS.get(key, {})
    return {
        "disk_format": key,
        "cylinders": int(layout.get("cylinders") or 0),
        "heads": int(layout.get("heads") or 0),
        "sectors_per_track": int(layout.get("sectors_per_track") or 0),
    }


def _gw_read_progress_detail(state, *, reset=False):
    geometry = greaseweazle_read_geometry(state.get("disk_format"))
    return {
        **geometry,
        "cylinders": int(state.get("cylinders") or geometry["cylinders"]),
        "heads": int(state.get("heads") or geometry["heads"]),
        "total_tracks": int(state.get("total_tracks") or geometry["cylinders"] * geometry["heads"]),
        "completed_tracks": len(state.get("seen_tracks", ())),
        "raw_capture": bool(state.get("raw_capture")),
        "reset": bool(reset),
        "track": dict(state["current_track"]) if state.get("current_track") else None,
    }


def _notify_gw_progress(progress_callback, state, step, total, message, *, reset=False,
                        read_phase=None):
    detail = _gw_read_progress_detail(state, reset=reset) if state.get("read_progress") else None
    progress_key = (int(step or 0), int(total or 0), str(message or ""), detail)
    if state.get("last_progress") == progress_key:
        return
    state["last_progress"] = progress_key
    if detail is not None:
        message = ReadProgressMessage(message, read_phase, greaseweazle_progress=detail)
    _notify_progress(progress_callback, progress_key[0], progress_key[1], message)


def _gw_first_track_protection_status(clean_line, disk_format):
    if not _protected_layout_for_disk_format(disk_format):
        return ""
    expected_sectors = _gw_expected_sectors_per_track(disk_format)
    track_count = _track_status_line_to_counts(clean_line, expected_sectors)
    if not track_count:
        return ""
    if track_count["cylinder"] != 0 or track_count["head"] != 0:
        return ""
    if max(0, track_count["total"] - track_count["found"]) != 1:
        return ""
    return "Yamaha copy protection?"


def _gw_first_track_retrying(clean_line, disk_format, status_text):
    if not _protected_layout_for_disk_format(disk_format):
        return False
    expected_sectors = _gw_expected_sectors_per_track(disk_format)
    track_count = _track_status_line_to_counts(clean_line, expected_sectors)
    if (
        track_count
        and track_count["cylinder"] == 0
        and track_count["head"] == 0
        and track_count["found"] < track_count["total"]
    ):
        return True
    return bool(
        re.search(
            r"\b(?:retry|fail|failed|error|bad|missing|lost|no\s+flux)\b",
            status_text or "",
            flags=re.IGNORECASE,
        )
    )


def _gw_first_track_protection_message(action, completed_tracks, total_tracks, confirmed=False):
    status = "Yamaha copy protection?" if confirmed else "checking possible Yamaha copy protection"
    if total_tracks > 0:
        return f"{action} T0.0 ({completed_tracks}/{total_tracks})... {status}"
    return f"{action} T0.0... {status}"


def _gw_intermediate_progress_message(action, completed_tracks, total_tracks, disk_format):
    if (
        action == "Reading"
        and completed_tracks == 0
        and _protected_layout_for_disk_format(disk_format)
    ):
        return "Reading first track; checking possible Yamaha copy protection..."
    return f"{action} floppy via Greaseweazle ({completed_tracks}/{total_tracks} tracks)..."


def _gw_read_track_detail(state, track_key, clean_line, status_text):
    # Live counts identify how much of a track was decoded, not the recovered
    # sector IDs. Keep the last evidence when the CLI only announces a retry.
    geometry = greaseweazle_read_geometry(state.get("disk_format"))
    expected = geometry["sectors_per_track"]
    zones = geometry.get("sectors_per_cylinder", ())
    if 0 <= track_key[0] < len(zones):
        expected = zones[track_key[0]]
    previous = state.setdefault("track_progress", {}).get(track_key)
    detail = dict(previous) if previous else {
        "cylinder": track_key[0], "head": track_key[1], "found": None, "total": expected,
    }
    counts = None
    if not state.get("raw_capture"):
        pair = re.search(r"\b\d+\s*/\s*\d+\s+sectors?\b", status_text, flags=re.IGNORECASE)
        missing = re.search(r"\b(\d+)\s+sectors?\s+missing\b", status_text, flags=re.IGNORECASE)
        if pair:
            counts = _track_status_line_to_counts(clean_line, expected)
        elif missing:
            # Greaseweazle ends retries with "Giving up: N sectors missing".
            # That count describes the deficit, not successfully read sectors.
            total = detail["total"]
            if total > 0:
                counts = {"found": max(0, total - int(missing.group(1))), "total": total}
        elif re.search(r"\b\d+\s+sectors?\b", status_text, flags=re.IGNORECASE):
            counts = _track_status_line_to_counts(clean_line, expected)
    failed = bool(re.search(
        r"\b(?:fail|failed|error|bad|missing|lost|no\s+flux)\b", status_text, flags=re.IGNORECASE,
    ))
    if counts is not None:
        detail.update(found=counts["found"], total=counts["total"])
        detail.pop("failed", None)
    elif failed:
        detail.update(found=0, failed=True)
    elif re.search(r"\bRaw\s+Flux\s*\(", status_text, flags=re.IGNORECASE):
        # Captured flux is evidence of acquisition, even without a decoder.
        detail.update(found=None)
        detail.pop("failed", None)
    state["track_progress"][track_key] = detail
    return detail


def _handle_gw_track_progress_line(progress_callback, state, line, *, action="Reading"):
    clean_line = _clean_gw_output_line(line)
    if not clean_line:
        return
    if clean_line.startswith("*** "):
        return

    disk_format = state.get("disk_format")

    header_match = re.match(r"^(?:Reading|Writing)\s+(?P<trackspec>.+?)(?:\s+revs=\d+(?:\.\d+)?)?$", clean_line)
    if header_match:
        parsed_total_tracks = _extract_gw_track_total(header_match.group("trackspec"))
        total_tracks = parsed_total_tracks or int(state.get("total_tracks") or 0)
        state["total_tracks"] = total_tracks
        if parsed_total_tracks > 0:
            state["seen_tracks"] = set()
            state["track_progress"] = {}
            state["current_track"] = None
            state.pop("steady_track_message", None)
            state.pop("first_track_protection_active", None)
            state.pop("first_track_protection_confirmed", None)
            for segment in header_match.group("trackspec").split(":"):
                name, _separator, value = segment.strip().partition("=")
                values = _parse_gw_track_values(value)
                if values and name in {"c", "h"}:
                    state["cylinders" if name == "c" else "heads"] = max(values) + 1
        if total_tracks > 0:
            _notify_gw_progress(
                progress_callback,
                state,
                0,
                total_tracks,
                f"{action} floppy via Greaseweazle (0/{total_tracks} tracks)...",
                reset=parsed_total_tracks > 0,
            )
        else:
            _notify_gw_progress(progress_callback, state, 0, 1, clean_line, reset=parsed_total_tracks > 0)
        return

    if clean_line.startswith("Format "):
        return

    track_match = re.match(r"^T(?P<cyl>\d+)\.(?P<head>\d+)(?:\s+<-.*)?\s*:\s*(?P<status>.*)$", clean_line)
    if track_match:
        track_key = (int(track_match.group("cyl")), int(track_match.group("head")))
        first_track_candidate = bool(
            action == "Reading"
            and track_key == (0, 0)
            and _protected_layout_for_disk_format(disk_format)
        )
        status_text = track_match.group("status")
        if state.get("read_progress"):
            state["current_track"] = _gw_read_track_detail(state, track_key, clean_line, status_text)
        protection_status = _gw_first_track_protection_status(clean_line, disk_format)
        first_track_protection = bool(
            first_track_candidate
            and (
                protection_status
                or state.get("first_track_protection_active")
                or _gw_first_track_retrying(clean_line, disk_format, status_text)
            )
        )
        if protection_status:
            state["first_track_protection_confirmed"] = True
        if first_track_protection:
            state["first_track_protection_active"] = True
        else:
            state["first_track_protection_active"] = False
        seen_tracks = state.setdefault("seen_tracks", set())
        seen_tracks.add(track_key)
        completed_tracks = len(seen_tracks)
        total_tracks = state.get("total_tracks", 0)
        track_label = f"T{track_match.group('cyl')}.{track_match.group('head')}"
        status = protection_status
        if first_track_protection:
            status = "Yamaha copy protection?"
        elif not status:
            status = _gw_short_status(status_text)
        if total_tracks > 0:
            if first_track_protection:
                message = _gw_first_track_protection_message(
                    action,
                    completed_tracks,
                    total_tracks,
                    confirmed=bool(state.get("first_track_protection_confirmed")),
                )
            else:
                message = f"{action} {track_label} ({completed_tracks}/{total_tracks})..."
                if status:
                    message = f"{message} {status}"
            # Greaseweazle can print several retry/detail lines after a track
            # result. Keep the result visible while handling those lines instead
            # of briefly replacing it with a shorter generic message, which
            # makes an auto-sizing progress dialog visibly jump.
            state["steady_track_message"] = message
            _notify_gw_progress(progress_callback, state, completed_tracks, total_tracks, message)
        else:
            _notify_gw_progress(progress_callback, state, 0, 1, clean_line)
        return

    total_tracks = state.get("total_tracks", 0)
    completed_tracks = len(state.get("seen_tracks", set()))
    if total_tracks > 0:
        if state.get("first_track_protection_active"):
            message = _gw_first_track_protection_message(
                action,
                completed_tracks,
                total_tracks,
                confirmed=bool(state.get("first_track_protection_confirmed")),
            )
        else:
            message = state.get("steady_track_message") or _gw_intermediate_progress_message(
                action,
                completed_tracks,
                total_tracks,
                disk_format,
            )
        _notify_gw_progress(progress_callback, state, completed_tracks, total_tracks, message)
    else:
        _notify_gw_progress(progress_callback, state, 0, 1, clean_line)


def _handle_gw_read_progress_line(progress_callback, state, line):
    state["read_progress"] = True
    _handle_gw_track_progress_line(progress_callback, state, line, action="Reading")


def _handle_gw_write_progress_line(progress_callback, state, line):
    state["read_progress"] = False
    _handle_gw_track_progress_line(progress_callback, state, line, action="Writing")


def _gw_reset_device(gw, source, progress_callback=None, cancel_callback=None, *, operation_label="operation"):
    args = [gw, "reset"]
    device_path = str(getattr(source, "device_path", "") or "").strip()
    if device_path:
        args.append(f"--device={device_path}")

    _notify_progress(progress_callback, 0, 0, "Resetting Greaseweazle device...")
    try:
        _run_command(args, "Greaseweazle reset failed", cancel_callback=cancel_callback)
    except FloppyOperationCancelled:
        raise
    except FloppyImageError:
        _notify_progress(
            progress_callback,
            0,
            0,
            f"Greaseweazle reset failed; continuing with {operation_label}...",
        )
        return False
    _notify_progress(progress_callback, 0, 0, f"Greaseweazle reset complete; starting {operation_label}...")
    return True


def _gw_read_floppy(source, output_path, progress_callback=None, cancel_callback=None):
    gw = _find_gw()
    if not gw:
        raise FloppyDependencyError(_missing_greaseweazle_message("read from a floppy drive"))
    if os.path.exists(output_path):
        os.remove(output_path)
    _gw_reset_device(gw, source, progress_callback, cancel_callback, operation_label="read")

    raw_capture = (
        bool(source.archival_quality)
        or image_extension(output_path) == "scp"
        or str(getattr(source, "capture_output_ext", "") or "").lower().lstrip(".") == "scp"
    )
    args = [
        gw,
        "read",
        f"--drive={source.drive}",
    ]
    if raw_capture:
        args.append("--raw")
    elif source.disk_format is not None:
        args.append(f"--format={source.disk_format.key}")
    if source.revs > 0:
        args.append(f"--revs={source.revs}")
    if source.retries > 0:
        args.append(f"--retries={source.retries}")
    if source.device_path:
        args.append(f"--device={source.device_path}")
    args.append(output_path)

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    progress_state = {
        "total_tracks": _gw_expected_track_total(source.disk_format),
        "seen_tracks": set(),
        "command_failed": "",
        "disk_format": source.disk_format,
        "raw_capture": raw_capture,
        "read_progress": True,
    }

    def _progress_line_callback(line):
        clean_line = _clean_gw_output_line(line)
        if clean_line.startswith("Command Failed:"):
            progress_state["command_failed"] = clean_line
        _handle_gw_read_progress_line(progress_callback, progress_state, line)

    _notify_gw_progress(
        progress_callback, progress_state, 0, 100, "Reading floppy via Greaseweazle...",
        reset=True, read_phase="read",
    )
    output = _run_streaming_command(
        args,
        "Greaseweazle read failed",
        line_callback=_progress_line_callback,
        env=env,
        cancel_callback=cancel_callback,
    )
    _raise_if_cancelled(cancel_callback)
    if progress_state["command_failed"]:
        detail = progress_state["command_failed"].split(":", 1)[1].strip()
        raise FloppyImageError(
            f"Greaseweazle read failed: {detail}. "
            "Check the selected drive, disk format, cable orientation, and that a readable disk is inserted."
        )
    _normalize_nalbantov_hfe_header(output_path, source.disk_format)
    return _parse_gw_sector_map(output, source.disk_format)


def _gw_write_floppy(source, input_path, progress_callback=None, cancel_callback=None):
    gw = _find_gw()
    if not gw:
        raise FloppyDependencyError(_missing_greaseweazle_message("write to a floppy drive"))
    _gw_reset_device(gw, source, progress_callback, cancel_callback, operation_label="write")

    args = [
        gw,
        "write",
        f"--drive={source.drive}",
        f"--format={source.disk_format.key}",
    ]
    if source.device_path:
        args.append(f"--device={source.device_path}")
    args.append(input_path)

    progress_state = {
        "total_tracks": _gw_expected_track_total(source.disk_format),
        "seen_tracks": set(),
        "disk_format": source.disk_format,
    }

    def _progress_line_callback(line):
        _handle_gw_write_progress_line(progress_callback, progress_state, line)

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    output = _run_streaming_command(
        args,
        "Greaseweazle write failed",
        line_callback=_progress_line_callback,
        env=env,
        cancel_callback=cancel_callback,
    )
    return _parse_gw_sector_map(output, source.disk_format)


def _normalize_image_path(path):
    cleaned = path.replace("\\", "/")
    if cleaned.startswith("::"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


_WINDOWS_VOLUME_METADATA_DIR_NAMES = {
    "SYSTEM VOLUME INFORMATION",
    "SYSTEM~1",
}

_WINDOWS_VOLUME_METADATA_FILE_NAMES = {
    "INDEXERVOLUMEGUID",
    "INDEXE~1",
    "WPSETTINGS.DAT",
    "WPSETT~1.DAT",
}


def _fat12_windows_metadata_directories(root):
    """Only a hidden, system-marked root directory can own Windows metadata."""
    return {
        dos_filename_key(entry["name"]) for entry in _iter_fat_directory_entries(root)
        if entry["attr"] & 0x1E == 0x16 and dos_filename_key(entry["name"]) in _WINDOWS_VOLUME_METADATA_DIR_NAMES
    }


def _is_windows_volume_metadata_path(path, metadata_directories=()):
    # SYSTEM~1 is also an ordinary DOS name. Never infer a directory's
    # identity from its spelling alone, or suppress arbitrary files below it.
    parent, _, name = dos_filename_key(_normalize_image_path(path)).rpartition("/")
    return parent in metadata_directories and name in _WINDOWS_VOLUME_METADATA_FILE_NAMES


class _WindowsVolumeHandle:
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x00000080
    FILE_FLAG_OVERLAPPED = 0x40000000
    FILE_BEGIN = 0
    FSCTL_LOCK_VOLUME = 0x00090018
    FSCTL_UNLOCK_VOLUME = 0x0009001C
    FSCTL_DISMOUNT_VOLUME = 0x00090020
    ERROR_INVALID_FUNCTION = 1
    ERROR_NOT_READY = 21

    def __init__(self, path, *, write=False):
        if os.name != "nt":
            raise FloppyImageError("Windows raw volume access is only available on Windows.")
        self.path = _windows_raw_volume_path(path)
        self.write = bool(write)
        self._ctypes, self._wintypes, self._kernel32 = _windows_ctypes()
        self._configure_api()
        access = self.GENERIC_READ | (self.GENERIC_WRITE if self.write else 0)
        self.handle = self._kernel32.CreateFileW(
            self.path,
            access,
            self.FILE_SHARE_READ | self.FILE_SHARE_WRITE,
            None,
            self.OPEN_EXISTING,
            self._creation_flags(),
            None,
        )
        if self.handle == self._ctypes.c_void_p(-1).value:
            raise self._read_error(f"Could not open floppy device {self.path}")

    def _read_error(self, prefix):
        error_code = self._ctypes.get_last_error()
        return FloppyImageError(_windows_last_error_message(prefix), winerror=error_code)

    def _creation_flags(self):
        return self.FILE_ATTRIBUTE_NORMAL

    def _configure_api(self):
        self._kernel32.CreateFileW.argtypes = [
            self._wintypes.LPCWSTR,
            self._wintypes.DWORD,
            self._wintypes.DWORD,
            self._wintypes.LPVOID,
            self._wintypes.DWORD,
            self._wintypes.DWORD,
            self._wintypes.HANDLE,
        ]
        self._kernel32.CreateFileW.restype = self._wintypes.HANDLE
        self._kernel32.CloseHandle.argtypes = [self._wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = self._wintypes.BOOL
        self._kernel32.SetFilePointerEx.argtypes = [
            self._wintypes.HANDLE,
            self._ctypes.c_longlong,
            self._ctypes.POINTER(self._ctypes.c_longlong),
            self._wintypes.DWORD,
        ]
        self._kernel32.SetFilePointerEx.restype = self._wintypes.BOOL
        self._kernel32.ReadFile.argtypes = [
            self._wintypes.HANDLE,
            self._wintypes.LPVOID,
            self._wintypes.DWORD,
            self._ctypes.POINTER(self._wintypes.DWORD),
            self._wintypes.LPVOID,
        ]
        self._kernel32.ReadFile.restype = self._wintypes.BOOL
        self._kernel32.WriteFile.argtypes = [
            self._wintypes.HANDLE,
            self._wintypes.LPCVOID,
            self._wintypes.DWORD,
            self._ctypes.POINTER(self._wintypes.DWORD),
            self._wintypes.LPVOID,
        ]
        self._kernel32.WriteFile.restype = self._wintypes.BOOL
        self._kernel32.FlushFileBuffers.argtypes = [self._wintypes.HANDLE]
        self._kernel32.FlushFileBuffers.restype = self._wintypes.BOOL

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self.close()

    def close(self):
        handle = getattr(self, "handle", None)
        if handle and handle != self._ctypes.c_void_p(-1).value:
            self._kernel32.CloseHandle(handle)
            self.handle = None

    def _seek(self, offset, label):
        new_pos = self._ctypes.c_longlong()
        ok = self._kernel32.SetFilePointerEx(
            self.handle,
            int(offset),
            self._ctypes.byref(new_pos),
            self.FILE_BEGIN,
        )
        if not ok:
            raise self._read_error(f"Could not seek to {label}")

    def read_at(self, offset, size, label):
        self._seek(offset, label)
        buffer = _windows_io_buffer(size)
        bytes_read = self._wintypes.DWORD()
        ok = self._kernel32.ReadFile(
            self.handle,
            buffer,
            int(size),
            self._ctypes.byref(bytes_read),
            None,
        )
        if not ok:
            raise self._read_error(f"Could not read {label}")
        if bytes_read.value <= 0:
            return b""
        return buffer.raw[:bytes_read.value]

    def lock_for_write(self):
        if not self.write:
            return
        if not _windows_device_io_control(self.handle, self.FSCTL_LOCK_VOLUME):
            raise FloppyImageError(
                _windows_last_error_message(
                    "Could not lock the floppy volume for writing. Close Explorer or other programs using the drive and try again"
                )
            )
        _windows_device_io_control(self.handle, self.FSCTL_DISMOUNT_VOLUME)

    def unlock_after_write(self):
        if self.write:
            _windows_device_io_control(self.handle, self.FSCTL_UNLOCK_VOLUME)

    def write_file(self, input_path, progress_callback=None, cancel_callback=None, diagnostics=None):
        diagnostics = diagnostics if diagnostics is not None else {}
        diagnostics.update(stage="write", api="WriteFile", bytes_written=0, target_mutation_attempted=False)
        self._seek(0, "start of floppy device")
        total_size = os.path.getsize(input_path)
        written_total = 0
        chunk_size = 8 * 1024
        if progress_callback is not None and total_size > 0:
            progress_callback(0, 100, f"Writing floppy: 0 B of {display_bytes(total_size)}...")
        with open(input_path, "rb") as handle:
            while True:
                _raise_if_cancelled(cancel_callback)
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                buffer = _windows_io_buffer(len(chunk), chunk)
                bytes_written = self._wintypes.DWORD()
                diagnostics["target_mutation_attempted"] = True
                ok = self._kernel32.WriteFile(
                    self.handle,
                    buffer,
                    len(chunk),
                    self._ctypes.byref(bytes_written),
                    None,
                )
                diagnostics["bytes_written"] = written_total + bytes_written.value
                if not ok or bytes_written.value != len(chunk):
                    error_code = self._ctypes.get_last_error() if not ok else 0
                    diagnostics["winerror"] = error_code
                    windows_error = (
                        self._ctypes.FormatError(error_code).strip()
                        if error_code
                        else ""
                    )
                    raise FloppyImageError(
                        _windows_write_failure_message(
                            self.path,
                            image_size=total_size,
                            written_before=written_total,
                            requested_size=len(chunk),
                            written_size=bytes_written.value,
                            windows_error=windows_error,
                        )
                    )
                written_total += bytes_written.value
                if progress_callback is not None and total_size > 0:
                    progress = min(98, int((written_total / total_size) * 98))
                    progress_callback(progress, 100, f"Writing floppy: {display_bytes(written_total)} of {display_bytes(total_size)}...")
        _raise_if_cancelled(cancel_callback)
        if progress_callback is not None and total_size > 0:
            progress_callback(99, 100, "Finalizing floppy write...")
        diagnostics.update(stage="flush", api="FlushFileBuffers")
        if not self._kernel32.FlushFileBuffers(self.handle):
            error_code = self._ctypes.get_last_error()
            diagnostics["winerror"] = error_code
            if error_code == self.ERROR_INVALID_FUNCTION:
                if progress_callback is not None and total_size > 0:
                    progress_callback(
                        100,
                        100,
                        "Writing floppy complete; Windows did not confirm the final flush.",
                    )
                return {"confidence": "flush_unconfirmed", "bytes_written": written_total,
                        "api": "FlushFileBuffers", "winerror": error_code}
            error = FloppyImageError(_windows_last_error_message(f"Could not flush floppy device {self.path}"))
            error.diagnostics = {"stage": "flush", "bytes_written": written_total,
                                 "api": "FlushFileBuffers", "winerror": error_code,
                                 "confidence": "partial_or_uncertain"}
            raise error
        if progress_callback is not None and total_size > 0:
            progress_callback(100, 100, "Writing floppy complete.")
        diagnostics.update(stage="complete", flush_confirmed=True)
        return {"confidence": "written", "bytes_written": written_total, "flush_confirmed": True}


class _WindowsRecoveryVolumeHandle(_WindowsVolumeHandle):
    """Windows raw-volume handle whose recovery reads can be cancelled."""

    ERROR_HANDLE_EOF = 38
    ERROR_OPERATION_ABORTED = 995
    ERROR_IO_INCOMPLETE = 996
    ERROR_IO_PENDING = 997
    ERROR_NOT_FOUND = 1168
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 0x00000102
    WAIT_FAILED = 0xFFFFFFFF
    RECOVERY_WAIT_SLICE_MS = 100
    CANCEL_DRAIN_GRACE_SECONDS = 2.0
    _overlapped_type = None
    _retained_pending_reads = []
    _retained_pending_reads_lock = threading.Lock()

    def _creation_flags(self):
        return self.FILE_ATTRIBUTE_NORMAL | self.FILE_FLAG_OVERLAPPED

    def _configure_api(self):
        super()._configure_api()
        ctypes = self._ctypes
        wintypes = self._wintypes

        if type(self)._overlapped_type is None:
            class _OverlappedOffset(ctypes.Structure):
                _fields_ = [
                    ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD),
                ]

            class _OverlappedPosition(ctypes.Union):
                _anonymous_ = ("parts",)
                _fields_ = [
                    ("parts", _OverlappedOffset),
                    ("Pointer", wintypes.LPVOID),
                ]

            class _Overlapped(ctypes.Structure):
                _anonymous_ = ("position",)
                _fields_ = [
                    ("Internal", ctypes.c_size_t),
                    ("InternalHigh", ctypes.c_size_t),
                    ("position", _OverlappedPosition),
                    ("hEvent", wintypes.HANDLE),
                ]

            type(self)._overlapped_type = _Overlapped

        overlapped_pointer = ctypes.POINTER(type(self)._overlapped_type)
        self._kernel32.CreateEventW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        self._kernel32.CreateEventW.restype = wintypes.HANDLE
        self._kernel32.WaitForSingleObject.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        self._kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel32.GetOverlappedResult.argtypes = [
            wintypes.HANDLE,
            overlapped_pointer,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
        ]
        self._kernel32.GetOverlappedResult.restype = wintypes.BOOL
        self._kernel32.CancelIoEx.argtypes = [
            wintypes.HANDLE,
            overlapped_pointer,
        ]
        self._kernel32.CancelIoEx.restype = wintypes.BOOL

    def _error_message(self, prefix, error_code):
        detail = self._ctypes.FormatError(int(error_code or 0)).strip()
        return f"{prefix}: {detail}" if detail else f"{prefix}."

    def _wait_slice_ms(self, deadline_at):
        if deadline_at is None:
            return self.RECOVERY_WAIT_SLICE_MS
        remaining = float(deadline_at) - time.monotonic()
        if remaining <= 0:
            return 0
        return max(
            1,
            min(
                self.RECOVERY_WAIT_SLICE_MS,
                int(math.ceil(remaining * 1000.0)),
            ),
        )

    def _overlapped_result(self, overlapped):
        bytes_read = self._wintypes.DWORD()
        if self._kernel32.GetOverlappedResult(
            self.handle,
            self._ctypes.byref(overlapped),
            self._ctypes.byref(bytes_read),
            False,
        ):
            return True, True, int(bytes_read.value), 0
        error_code = int(self._ctypes.get_last_error() or 0)
        if error_code == self.ERROR_IO_INCOMPLETE:
            return False, False, 0, error_code
        return True, False, 0, error_code

    def _retain_pending_read(self, buffer, overlapped, event):
        # A pathological driver may ignore cancellation. Keep every object that
        # Windows could still touch alive instead of risking a use-after-free.
        retained = (buffer, overlapped, event)
        retained_type = type(self)
        with retained_type._retained_pending_reads_lock:
            retained_type._retained_pending_reads.append(retained)
        self.incomplete_cancel_drain = True

        kernel32 = self._kernel32

        def reap_when_signalled():
            while True:
                wait_result = int(
                    kernel32.WaitForSingleObject(
                        event,
                        self.RECOVERY_WAIT_SLICE_MS,
                    )
                )
                if wait_result == self.WAIT_TIMEOUT:
                    continue
                if wait_result != self.WAIT_OBJECT_0:
                    # Keep the objects rooted if Windows cannot confirm that it
                    # has stopped touching them.
                    return
                with retained_type._retained_pending_reads_lock:
                    retained_type._retained_pending_reads[:] = [
                        item
                        for item in retained_type._retained_pending_reads
                        if item is not retained
                    ]
                kernel32.CloseHandle(event)
                return

        try:
            threading.Thread(
                target=reap_when_signalled,
                name="aps-floppy-read-reaper",
                daemon=True,
            ).start()
        except Exception:
            # The tuple and event intentionally remain retained. Losing a small
            # amount of memory is safer than releasing objects a driver may
            # still be writing into.
            pass

    def _drain_cancelled_read(self, overlapped):
        # CancelIoEx requests cancellation; the OVERLAPPED, event, and buffer
        # must remain alive until Windows signals final completion.
        result = self._overlapped_result(overlapped)
        if result[0]:
            return result
        if not self._kernel32.CancelIoEx(
            self.handle,
            self._ctypes.byref(overlapped),
        ):
            error_code = self._ctypes.get_last_error()
            if error_code != self.ERROR_NOT_FOUND:
                # Still wait: the operation owns the Python buffers until its
                # completion is observed, even when cancellation reports an error.
                pass
        drain_deadline = time.monotonic() + self.CANCEL_DRAIN_GRACE_SECONDS
        while True:
            result = self._overlapped_result(overlapped)
            if result[0]:
                return result
            remaining = drain_deadline - time.monotonic()
            if remaining <= 0:
                return result
            wait_result = int(
                self._kernel32.WaitForSingleObject(
                    overlapped.hEvent,
                    max(
                        1,
                        min(
                            self.RECOVERY_WAIT_SLICE_MS,
                            int(math.ceil(remaining * 1000.0)),
                        ),
                    ),
                )
            )
            if wait_result in {self.WAIT_OBJECT_0, self.WAIT_TIMEOUT}:
                continue
            return self._overlapped_result(overlapped)

    def read_at_recovery(
        self,
        offset,
        size,
        label,
        *,
        cancel_callback=None,
        deadline_at=None,
        submitted_callback=None,
    ):
        self.last_read_error = None
        _raise_if_cancelled(cancel_callback)
        if deadline_at is not None and time.monotonic() >= float(deadline_at):
            raise _RecoveryReadDeadlineExceeded(
                "The physical-floppy recovery read reached its overall time limit."
            )

        offset = int(offset)
        size = int(size)
        if offset < 0 or size < 0:
            raise FloppyImageError(f"Invalid recovery read range for {label}.")
        if size == 0:
            return b""

        event = self._kernel32.CreateEventW(None, True, False, None)
        if not event:
            error_code = self._ctypes.get_last_error()
            raise FloppyImageError(
                self._error_message("Could not create a floppy read event", error_code),
                winerror=error_code,
            )

        buffer = _windows_io_buffer(size)
        overlapped = type(self)._overlapped_type()
        overlapped.Offset = offset & 0xFFFFFFFF
        overlapped.OffsetHigh = (offset >> 32) & 0xFFFFFFFF
        overlapped.hEvent = event
        operation_started = False
        completion_observed = False
        drain_attempted = False
        retain_event = False
        try:
            if submitted_callback is not None:
                submitted_callback()
            ok = self._kernel32.ReadFile(
                self.handle,
                buffer,
                size,
                None,
                self._ctypes.byref(overlapped),
            )
            if ok:
                operation_started = True
            else:
                error_code = self._ctypes.get_last_error()
                if error_code == self.ERROR_HANDLE_EOF:
                    self.last_read_error = FloppyImageError(
                        self._error_message(f"Could not read {label}", error_code), winerror=error_code,
                    )
                    return b""
                if error_code != self.ERROR_IO_PENDING:
                    raise FloppyImageError(
                        self._error_message(f"Could not read {label}", error_code),
                        winerror=error_code,
                    )
                operation_started = True
                while True:
                    _raise_if_cancelled(cancel_callback)
                    wait_slice_ms = self._wait_slice_ms(deadline_at)
                    wait_result = int(
                        self._kernel32.WaitForSingleObject(
                            event,
                            wait_slice_ms,
                        )
                    )
                    if wait_result == self.WAIT_OBJECT_0:
                        break
                    if wait_result == self.WAIT_TIMEOUT:
                        if (
                            deadline_at is not None
                            and time.monotonic() >= float(deadline_at)
                        ):
                            # CancelIoEx races with normal completion. Preserve
                            # valid bytes if the operation won that race at the
                            # deadline instead of reporting the range unresolved.
                            drain_attempted = True
                            (
                                terminal,
                                succeeded,
                                completed_bytes,
                                completion_error,
                            ) = self._drain_cancelled_read(overlapped)
                            completion_observed = terminal
                            if succeeded:
                                return buffer.raw[:completed_bytes]
                            if (
                                terminal
                                and completion_error == self.ERROR_HANDLE_EOF
                            ):
                                self.last_read_error = FloppyImageError(
                                    self._error_message(f"Could not finish reading {label}", completion_error),
                                    winerror=completion_error,
                                )
                                return b""
                            raise _RecoveryReadDeadlineExceeded(
                                "The physical-floppy recovery read reached its overall time limit."
                            )
                        continue
                    if wait_result == self.WAIT_FAILED:
                        error_code = self._ctypes.get_last_error()
                        raise FloppyImageError(
                            self._error_message(
                                f"Could not wait while reading {label}",
                                error_code,
                            ),
                            winerror=error_code,
                        )
                    raise FloppyImageError(
                        f"Could not wait while reading {label}: unexpected wait result {wait_result}."
                    )

            (
                completion_observed,
                succeeded,
                completed_bytes,
                error_code,
            ) = self._overlapped_result(overlapped)
            if not succeeded:
                if completion_observed and error_code == self.ERROR_HANDLE_EOF:
                    self.last_read_error = FloppyImageError(
                        self._error_message(f"Could not finish reading {label}", error_code), winerror=error_code,
                    )
                    return b""
                raise FloppyImageError(
                    self._error_message(f"Could not finish reading {label}", error_code),
                    winerror=error_code,
                )
            return buffer.raw[:completed_bytes]
        finally:
            try:
                if operation_started and not completion_observed:
                    if not drain_attempted:
                        completion_observed = self._drain_cancelled_read(overlapped)[0]
                    if not completion_observed:
                        retain_event = True
                        self._retain_pending_read(buffer, overlapped, event)
            finally:
                if not retain_event:
                    self._kernel32.CloseHandle(event)

    def read_at(self, offset, size, label):
        return self.read_at_recovery(offset, size, label)


class _LinuxFloppyReadHandle:
    """Read only the requested sectors, without Linux's buffered page reads.

    A protected/unreadable boot sector must not make a readable neighbouring
    FAT sector fail too. Even with readahead disabled, buffered block reads
    fetch whole pages. Direct I/O keeps that failure confined to its sector.
    Like ordinary POSIX reads, these calls remain synchronous.
    """

    def __init__(self, device_path):
        import array
        import fcntl

        self._descriptor = None
        if not getattr(os, "O_DIRECT", 0) or not hasattr(os, "preadv"):
            raise FloppyImageError("Sector-isolated Linux floppy reads require direct I/O support.")
        try:
            self._descriptor = os.open(
                device_path, os.O_RDONLY | os.O_DIRECT | getattr(os, "O_CLOEXEC", 0),
            )
            if not stat.S_ISBLK(os.fstat(self._descriptor).st_mode):
                raise FloppyImageError("The floppy source is no longer a Linux block device.")
            sector = array.array("I", [0])
            fcntl.ioctl(self._descriptor, 0x1268, sector, True)  # Linux BLKSSZGET.
            self.sector_size = int(sector[0])
            if (self.sector_size <= 0 or self.sector_size > 64 * 1024
                    or self.sector_size & (self.sector_size - 1)):
                raise FloppyImageError("The floppy reported an unsupported direct-I/O sector size.")
        except BaseException:
            self.close()
            raise

    def read_at(self, offset, size, label):
        import ctypes
        import mmap

        if self._descriptor is None:
            raise ValueError("The floppy read handle is closed.")
        offset, size = int(offset), int(size)
        if offset < 0 or size < 0:
            raise ValueError("Floppy read offset and size must be non-negative.")
        if not size:
            return b""
        sector = self.sector_size
        prefix = offset % sector
        aligned_offset = offset - prefix
        aligned_size = ((prefix + size + sector - 1) // sector) * sector
        # Shared memory is safe if another thread launches a subprocess while
        # the kernel is using this buffer; its address must also be aligned.
        with mmap.mmap(-1, aligned_size + sector, flags=mmap.MAP_SHARED) as buffer:
            address = ctypes.addressof(ctypes.c_char.from_buffer(buffer))
            start = (-address) % sector
            view = memoryview(buffer)[start:start + aligned_size]
            try:
                count = os.preadv(self._descriptor, [view], aligned_offset)
                if (not isinstance(count, int) or count <= 0 or count > aligned_size
                        or count % sector):
                    raise FloppyImageError(
                        f"Could not read {label}: the drive returned an incomplete or unaligned sector "
                        f"at byte {aligned_offset:,}."
                    )
                # Preserve short aligned reads; _read_device_exact reads the
                # remainder. Never expose the unused, zero-initialized buffer.
                return bytes(view[prefix:min(count, prefix + size)])
            finally:
                view.release()

    def close(self):
        if self._descriptor is not None:
            descriptor, self._descriptor = self._descriptor, None
            os.close(descriptor)


def _open_block_device_for_read(device_path):
    if os.name == "nt":
        return _WindowsRecoveryVolumeHandle(device_path, write=False)
    try:
        if sys.platform.startswith("linux") and stat.S_ISBLK(os.stat(device_path).st_mode):
            return _LinuxFloppyReadHandle(device_path)
        return os.open(device_path, os.O_RDONLY)
    except OSError as exc:
        detail = f"Could not open floppy device {device_path}: {exc}"
        lower = str(exc).lower()
        if "permission denied" in lower:
            detail += (
                "\n\nDirect floppy reads require read permission for the block device. "
                "Make sure the disk is not mounted and that your user has access to the device."
            )
        elif "no medium" in lower or "no media" in lower:
            detail += "\n\nInsert a floppy disk and try again."
        elif "busy" in lower:
            detail += "\n\nClose programs using the disk, unmount it if needed, and try again."
        raise FloppyImageError(detail) from exc


def _open_block_device_for_recovery_read(device_path):
    if os.name == "nt":
        return _WindowsRecoveryVolumeHandle(device_path, write=False)
    return _open_block_device_for_read(device_path)


def _close_block_device(device):
    if hasattr(device, "close"):
        device.close()
    else:
        os.close(device)


def _read_windows_block_device_bytes(device_path, size_bytes, progress_callback=None, cancel_callback=None, *, diagnostics=None):
    if os.name == "nt":
        if int(size_bytes or 0) <= 0:
            raise FloppyImageError(
                "Could not read the Windows floppy device because its disk size could not be detected. "
                "Insert a formatted 720K or 1.44M floppy, or use Greaseweazle with an explicit disk format."
            )
        chunks = []
        remaining = int(size_bytes)
        cursor = 0
        chunk_size = 64 * 1024
        sector_size = _YAMAHA_BYTES_PER_SECTOR
        last_progress = -1
        details = diagnostics if diagnostics is not None else {}
        details.update(requested_bytes=int(size_bytes), exact_capture_completed=False)
        details.setdefault("successful_ranges", [])
        details.setdefault("split_read_requests", 0)
        _notify_progress(progress_callback, 0, 100, "Reading floppy image...", read_phase="read")

        def read_range(device, offset, size):
            _raise_if_cancelled(cancel_callback)
            try:
                return _read_device_exact(
                    device, offset, size, "floppy image", cancel_callback=cancel_callback,
                )
            except FloppyOperationCancelled:
                raise
            except FloppyImageError as exc:
                record = _read_failure_record(exc, offset, size, "floppy image")
                first = details.setdefault("first_failed_read", record)
                details.setdefault("failed_read_offset_bytes", first["offset_bytes"])
                details.setdefault("failed_read_length_bytes", first["length_bytes"])
                details.setdefault("failed_sector_exact", (
                    first["length_bytes"] == sector_size and first["offset_bytes"] % sector_size == 0
                ))
                if isinstance(exc, _FloppyReadStalled) or size <= sector_size:
                    details["final_failed_read"] = record
                    raise
                # The failed request is retried once as disjoint, aligned halves.
                # At most 255 requests cover a 64 KiB range down to 512 B leaves;
                # a failing leaf aborts exact imaging without substituting bytes.
                left_size = max(sector_size, (size // sector_size // 2) * sector_size)
            # Leave the failed request's exception context before retrying, so
            # an EOF in a child read cannot inherit its parent's Windows code.
            details["split_read_requests"] += 1
            left = read_range(device, offset, left_size)
            details["split_read_requests"] += 1
            right = read_range(device, offset + left_size, size - left_size)
            return left + right

        try:
            with _WindowsRecoveryVolumeHandle(device_path, write=False) as volume:
                device = _DiagnosticReadDevice(volume, details)
                while remaining > 0:
                    _raise_if_cancelled(cancel_callback)
                    current_size = min(chunk_size, remaining)
                    chunk = read_range(device, cursor, current_size)
                    chunks.append(chunk)
                    cursor += len(chunk)
                    remaining -= len(chunk)
                    if progress_callback is not None and size_bytes > 0:
                        progress = min(70, int((cursor / int(size_bytes)) * 70))
                        if progress > last_progress:
                            last_progress = progress
                            progress_callback(
                                progress,
                                100,
                                f"Reading floppy image: {display_bytes(cursor)} of {display_bytes(size_bytes)}...",
                            )
            _raise_if_cancelled(cancel_callback)
        except (FloppyOperationCancelled, FloppyImageError) as exc:
            if not isinstance(exc, FloppyOperationCancelled):
                details["final_error"] = _read_failure_record(exc)
            exc.read_diagnostics = dict(details)
            raise
        details["exact_capture_completed"] = True
        return b"".join(chunks)
    raise FloppyImageError("Windows raw floppy byte reads are only available on Windows.")


def _read_linux_block_device_direct(
    device_path, output_path, size_bytes, progress_callback=None, cancel_callback=None, *, diagnostics=None,
):
    """Read verification bytes from a Linux block device without its page cache.

    fsync confirms writes but leaves cached pages available to ordinary reads.
    Direct I/O requires aligned buffers, lengths and offsets. Failure to perform
    it must fail verification instead of silently accepting cached bytes.
    """
    import array
    import ctypes
    import fcntl
    import mmap

    total_size = int(size_bytes or 0)
    details = diagnostics if diagnostics is not None else {}
    details.update(selected_capacity_bytes=total_size, exact_capture_completed=False,
                   read_method="linux_direct_io", os_cache_bypassed=False)
    descriptor = None
    copied = 0
    try:
        _raise_if_cancelled(cancel_callback)
        if not getattr(os, "O_DIRECT", 0) or not hasattr(os, "preadv"):
            raise FloppyImageError("Uncached Linux floppy verification requires direct I/O support.")
        descriptor = os.open(device_path, os.O_RDONLY | os.O_DIRECT | getattr(os, "O_CLOEXEC", 0))
        if not stat.S_ISBLK(os.fstat(descriptor).st_mode):
            raise FloppyImageError("The verification source is no longer a Linux block device.")
        sector = array.array("I", [0])
        fcntl.ioctl(descriptor, 0x1268, sector, True)  # Linux BLKSSZGET.
        sector_size = int(sector[0])
        chunk_size = 64 * 1024
        if sector_size <= 0 or sector_size > chunk_size or sector_size & (sector_size - 1):
            raise FloppyImageError("The floppy reported an unsupported direct-I/O sector size.")
        if total_size <= 0 or total_size % sector_size:
            raise FloppyImageError("Uncached floppy verification requires a positive, sector-aligned image size.")
        details.update(os_cache_bypassed=True, bytes_per_sector=sector_size)
        # MAP_SHARED also avoids the O_DIRECT/private-buffer restriction when
        # another application thread starts a subprocess during the read.
        with mmap.mmap(-1, chunk_size + sector_size, flags=mmap.MAP_SHARED) as buffer, open(output_path, "wb") as output:
            address = ctypes.addressof(ctypes.c_char.from_buffer(buffer))
            aligned_start = (-address) % sector_size
            while copied < total_size:
                _raise_if_cancelled(cancel_callback)
                current_size = min(chunk_size, total_size - copied)
                view = memoryview(buffer)[aligned_start:aligned_start + current_size]
                try:
                    count = os.preadv(descriptor, [view], copied)
                    if not isinstance(count, int) or count <= 0 or count > current_size or count % sector_size:
                        raise FloppyImageError(
                            f"Uncached floppy read returned an incomplete or unaligned sector at byte {copied:,}."
                        )
                except (OSError, FloppyImageError) as exc:
                    failure = _read_failure_record(exc, copied, current_size, "uncached floppy verification")
                    details.update(failed_read_offset_bytes=copied, failed_read_length_bytes=current_size,
                                   failed_sector_exact=current_size == sector_size,
                                   first_failed_read=failure, final_failed_read=failure)
                    raise
                finally:
                    view.release()
                output.write(buffer[aligned_start:aligned_start + count])
                _record_successful_read(details, copied, count)
                copied += count
                if progress_callback is not None:
                    progress_callback(min(70, int(copied / total_size * 70)), 100,
                                      f"Verifying floppy: {display_bytes(copied)} of {display_bytes(total_size)}...")
        _raise_if_cancelled(cancel_callback)
        details["exact_capture_completed"] = True
    except FloppyOperationCancelled as exc:
        details["cancelled"] = True
        exc.read_diagnostics = dict(details)
        raise
    except (OSError, FloppyImageError) as exc:
        details["final_error"] = _read_failure_record(exc)
        if isinstance(exc, FloppyImageError):
            exc.read_diagnostics = dict(details)
            raise
        error = FloppyImageError(f"Could not verify floppy device {device_path} with uncached direct I/O: {exc}")
        error.read_diagnostics = dict(details)
        raise error from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _read_block_device(device_path, output_path, size_bytes, progress_callback=None, cancel_callback=None, *, diagnostics=None, uncached=False):
    if os.name == "nt":
        data = _read_windows_block_device_bytes(
            device_path,
            size_bytes,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
            diagnostics=diagnostics,
        )
        with open(output_path, "wb") as output:
            output.write(data)
        return

    _notify_progress(progress_callback, 0, 100, "Reading floppy image...", read_phase="read")
    total_size = int(size_bytes or 0)
    details = diagnostics if diagnostics is not None else {}
    details.update(selected_capacity_bytes=total_size, exact_capture_completed=False)
    copied = 0
    chunk_size = 64 * 1024
    source = None
    try:
        source = open(device_path, "rb", buffering=0)
        if uncached and sys.platform.startswith("linux") and stat.S_ISBLK(os.fstat(source.fileno()).st_mode):
            source.close()
            return _read_linux_block_device_direct(
                device_path, output_path, size_bytes,
                progress_callback=progress_callback, cancel_callback=cancel_callback, diagnostics=diagnostics,
            )
    except OSError as exc:
        if source is not None:
            source.close()
        error = FloppyImageError(f"Could not open floppy device {device_path}: {exc}")
        details["open_error"] = _read_failure_record(exc)
        error.read_diagnostics = details
        raise error from exc
    with source, open(output_path, "wb") as output:
        while True:
            _raise_if_cancelled(cancel_callback)
            if total_size:
                remaining = total_size - copied
                if remaining <= 0:
                    break
                current_size = min(chunk_size, remaining)
            else:
                current_size = chunk_size
            try:
                chunk = source.read(current_size)
            except OSError as exc:
                error = FloppyImageError(f"Could not read floppy device {device_path}: {exc}")
                failure = _read_failure_record(exc, copied, current_size, "floppy image")
                details.update(
                    failed_read_offset_bytes=copied, failed_read_length_bytes=current_size,
                    failed_sector_exact=False, first_failed_read=failure, final_failed_read=failure,
                )
                error.read_diagnostics = details
                raise error from exc
            if not chunk:
                break
            # Destination failures must not invite another physical-media read.
            output.write(chunk)
            _record_successful_read(details, copied, len(chunk))
            copied += len(chunk)
            if progress_callback is not None and total_size > 0:
                progress = min(70, int((copied / total_size) * 70))
                progress_callback(
                    progress,
                    100,
                    f"Reading floppy image: {display_bytes(copied)} of {display_bytes(total_size)}...",
                )
    if total_size and copied < total_size:
        error = FloppyImageError(
            "Could not read floppy device: the drive stopped returning data before the full disk was read. "
            "Check that a disk is inserted and that the selected format matches the disk."
        )
        failure = _read_failure_record(error, copied, min(chunk_size, total_size - copied), "floppy image")
        details.update(first_failed_read=failure, final_failed_read=failure,
                       failed_read_offset_bytes=copied, failed_read_length_bytes=failure["length_bytes"],
                       failed_sector_exact=False)
        error.read_diagnostics = details
        raise error
    details["exact_capture_completed"] = True


def _capture_temp_output_path(output_path, *, suffix=None):
    output_path = os.path.abspath(output_path)
    output_dir = os.path.dirname(output_path) or os.getcwd()
    os.makedirs(output_dir, exist_ok=True)
    output_name = os.path.basename(output_path) or "floppy_image"
    temp_suffix = suffix if suffix is not None else os.path.splitext(output_name)[1]
    fd, temp_path = tempfile.mkstemp(
        prefix=f".aps_capture_{uuid.uuid4().hex}.",
        suffix=temp_suffix or ".tmp",
        dir=output_dir,
    )
    os.close(fd)
    os.remove(temp_path)
    return temp_path


def _finish_capture_output(temp_path, output_path, *, replace_existing=False):
    output_path = os.path.abspath(output_path)
    return _finish_temp_output(temp_path, output_path, replace_existing=replace_existing)


def _save_greaseweazle_capture_copy(
    source_path, output_path, *, cancel_callback=None, replace_existing=False,
):
    """Verify and sync a sibling copy; replacement requires explicit consent."""
    output_path = os.path.abspath(os.fspath(output_path))
    staged_path = _capture_temp_output_path(output_path, suffix=".scp")
    try:
        _raise_if_cancelled(cancel_callback)
        expected_size = os.path.getsize(source_path)
        expected_digest = floppy_save_recovery.digest(source_path)
        _raise_if_cancelled(cancel_callback)
        shutil.copy2(source_path, staged_path)

        def verify_staged(_destination):
            _raise_if_cancelled(cancel_callback)
            if (os.path.getsize(staged_path) != expected_size
                    or floppy_save_recovery.digest(staged_path) != expected_digest):
                raise FloppyImageError("The saved SCP capture copy did not match the acquired data.")
            _raise_if_cancelled(cancel_callback)

        return _finish_temp_output(
            staged_path, output_path, before_replace=verify_staged,
            replace_existing=replace_existing,
            check_cancel=lambda: _raise_if_cancelled(cancel_callback),
        )
    finally:
        try:
            if os.name == "nt" and os.path.isfile(staged_path):
                os.chmod(staged_path, stat.S_IRUSR | stat.S_IWUSR)
            os.remove(staged_path)
        except OSError:
            pass


def capture_floppy_drive_image(
    drive_info,
    output_path,
    disk_format=None,
    progress_callback=None,
    cancel_callback=None,
    *,
    before_publish=None,
    replace_existing=False,
):
    """Copy a physical floppy to an image without opening/scanning it."""
    if not isinstance(drive_info, FloppyDriveInfo):
        raise FloppyImageError("Invalid floppy drive selection.")

    output_ext = image_extension(output_path) or "img"
    if output_ext not in DIRECT_FLOPPY_IMAGE_EXTENSIONS:
        raise FloppyImageError(_unsupported_image_type_message(output_ext, for_output=True))

    read_size = 0
    if isinstance(disk_format, DiskFormat):
        read_size = disk_format.size_bytes
    else:
        read_size = int(drive_info.size_bytes or 0)
    if read_size <= 0:
        raise FloppyImageError(
            "Could not choose a floppy image size. Select the disk size before imaging the disk."
        )

    output_path = os.path.abspath(output_path)
    raw_output = output_ext in RAW_IMAGE_EXTENSIONS
    raw_temp_path = _capture_temp_output_path(
        output_path,
        suffix=None if raw_output else ".img",
    )
    converted_temp_path = ""
    try:
        _notify_progress(
            progress_callback,
            0,
            100,
            f"Imaging floppy: 0 B of {display_bytes(read_size)}...",
        )
        try:
            _read_block_device(
                drive_info.path,
                raw_temp_path,
                read_size,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
            )
        except FloppyOperationCancelled:
            raise
        except FloppyImageError as exc:
            raise FloppyCaptureReadError(str(exc), diagnostics={
                "source": drive_info.path, "source_label": drive_info.display_name,
                "requested_bytes": read_size, "exact_capture_completed": False,
                **dict(getattr(exc, "read_diagnostics", {}) or {}),
            }) from exc
        _raise_if_cancelled(cancel_callback)

        _notify_progress(progress_callback, 85, 100, "Preparing floppy contents...", read_phase="organize")
        if before_publish is not None:
            before_publish(raw_temp_path, {})
            _raise_if_cancelled(cancel_callback)

        if raw_output:
            _notify_progress(progress_callback, 95, 100, "Saving floppy image...")
            final_path = _finish_capture_output(raw_temp_path, output_path, replace_existing=replace_existing)
        else:
            if not isinstance(disk_format, DiskFormat):
                raise FloppyImageError(
                    "Could not choose a disk format for image conversion. "
                    "Select the disk size before imaging the disk."
                )
            converted_temp_path = _capture_temp_output_path(
                output_path,
                suffix=f".{output_ext}",
            )
            _notify_progress(
                progress_callback,
                88,
                100,
                f"Converting floppy image to {output_ext.upper()}...",
            )
            _write_image_direct(
                raw_temp_path,
                converted_temp_path,
                output_ext,
                disk_format,
            )
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 92, 100, "Verifying converted image contents...")
            verify_image_sectors(
                converted_temp_path, raw_temp_path, disk_format, cancel_callback=cancel_callback,
            )
            _raise_if_cancelled(cancel_callback)
            _notify_progress(
                progress_callback,
                95,
                100,
                "Saving converted floppy image...",
            )
            final_path = _finish_capture_output(converted_temp_path, output_path, replace_existing=replace_existing)

        _notify_progress(progress_callback, 100, 100, "Floppy image saved.")
        return final_path
    finally:
        for temp_path in (converted_temp_path, raw_temp_path):
            if not temp_path:
                continue
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _guard_logical_capture_destination(drive_info, output_path):
    """Reject the source volume before creating output, reports or scratch files."""
    if os.name == "nt":
        source_root = _windows_filesystem_root(drive_info.path)
        if source_root is None:
            raise FloppyImageError("Could not verify the source floppy volume. Choose a drive-letter source.")
        source_drive = ntpath.splitdrive(source_root)[0].casefold()
        destinations = (os.fspath(output_path), os.path.realpath(output_path))
        if any(ntpath.splitdrive(path.removeprefix("\\\\?\\"))[0].casefold() == source_drive for path in destinations):
            raise FloppyImageError("Save the logical image on a different device from the source floppy.")
        return
    source = os.stat(drive_info.path)
    if not stat.S_ISBLK(source.st_mode):
        return
    parent = os.path.realpath(os.path.dirname(os.path.abspath(output_path)))
    while not os.path.exists(parent):
        previous, parent = parent, os.path.dirname(parent)
        if parent == previous:
            raise FloppyImageError("Could not verify the output filesystem.")
    output_device = os.stat(parent).st_dev
    source_sys = os.path.realpath(f"/sys/dev/block/{os.major(source.st_rdev)}:{os.minor(source.st_rdev)}")
    output_sys = os.path.realpath(f"/sys/dev/block/{os.major(output_device)}:{os.minor(output_device)}")
    if output_device == source.st_rdev or output_sys.startswith(source_sys + os.sep):
        raise FloppyImageError("Save the logical image on a different device from the source floppy.")


def capture_logical_floppy_image(
    drive_info, output_path, *, disk_format=None, exact_failure=None,
    progress_callback=None, cancel_callback=None, before_publish=None, random_suffixes=True,
    replace_existing=False,
):
    """Explicitly reconstruct a readable IMG; never represent it as raw acquisition."""
    from .helpers.atomic_file import publish_new_file
    from .helpers.output_names import output_path_candidates

    if not isinstance(drive_info, FloppyDriveInfo):
        raise FloppyImageError("Invalid floppy drive selection.")
    if image_extension(output_path) != "img":
        raise FloppyImageError("Logical recovery must be saved as an IMG file.")
    _guard_logical_capture_destination(drive_info, output_path)
    output_path = os.path.abspath(output_path)
    stage = _capture_temp_output_path(output_path, suffix=".img")
    report_path = ""
    report_stage = ""
    report_published = False
    image_published = False
    session = None
    diagnostics = {
        "schema_version": 1, "capture_kind": "logical_recovery",
        "source": drive_info.path, "source_label": drive_info.display_name,
        "exact_raw_copy": False, "archival_capture": False,
        "source_modified": False, "files_independently_verified": False,
        "exact_capture_failure": dict(exact_failure or {}),
    }

    def candidate_progress(step, total, message):
        if getattr(message, "read_phase", None) == "organize":
            message = str(message)
        _notify_progress(progress_callback, step, total, message)

    try:
        try:
            repair = _read_floppy_device_fast_image(
                drive_info.path, stage,
                disk_format.size_bytes if isinstance(disk_format, DiskFormat) else drive_info.size_bytes,
                progress_callback=candidate_progress, cancel_callback=cancel_callback,
                diagnostics=diagnostics, allow_incomplete=True,
            )
            listing = read_image_listing(stage)
            diagnostics.update(repair_note=repair.note,
                               boot_sector_reconstructed=repair.boot_sector_repaired)
        except (FloppyOperationCancelled, _FloppyReadStalled, FloppyWorkingCopyError):
            raise
        except FloppyImageError as exc:
            diagnostics["fast_read_failure"] = str(exc)
            source = FloppyRecoverySource(drive_info, disk_format) if isinstance(disk_format, DiskFormat) else drive_info
            session = FloppyImageSession._recover_usb_floppy(
                source, progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                temporary_parent=os.path.dirname(output_path),
            )
            shutil.copyfile(session.working_img_path, stage)
            listing = read_image_listing(stage)
            diagnostics.update(
                read_method="bounded_full_disk_recovery",
                recovery_diagnostics=session.recovery_diagnostics,
                repair_note=session.repair_note,
                boot_sector_reconstructed=session.source_boot_sector_repaired,
            )
        _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 90, 100, "Preparing floppy contents...", read_phase="organize")
        if before_publish is not None:
            before_publish(stage, {
                "boot_sector_reconstructed": diagnostics.get("boot_sector_reconstructed", False),
            })
            _raise_if_cancelled(cancel_callback)
        diagnostics.update(
            output_path=output_path, files_listed=sum(not entry.is_directory for entry in listing.entries),
            image_bytes=os.path.getsize(stage), image_sha256=floppy_save_recovery.digest(stage),
            file_data_status=("read_without_sector_errors"
                              if diagnostics.get("read_method") == "allocated_files"
                              and diagnostics.get("allocated_file_data_complete")
                              and diagnostics.get("file_map_complete") else "incomplete_or_uncertain"),
            limitation="Logical reconstruction: free/unreadable sectors may be omitted or zero-filled; metadata may be repaired. This is not a bit-exact or archival capture.",
        )
        report_stage = _capture_temp_output_path(output_path, suffix=".json")
        with open(report_stage, "w", encoding="utf-8") as handle:
            json.dump(diagnostics, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _notify_progress(progress_callback, 98, 100, "Saving logical recovery image and diagnostics...")
        for candidate in output_path_candidates(
            os.path.dirname(output_path), os.path.basename(output_path) + ".recovery",
            suffix=".json", random_suffixes=random_suffixes,
        ):
            try:
                publish_new_file(report_stage, candidate, check_cancel=lambda: _raise_if_cancelled(cancel_callback))
            except FileExistsError:
                # A collision may appear after the name is chosen. Skip it
                # without overwriting a report, directory, or dangling link.
                if not os.path.lexists(candidate):
                    raise
                continue
            report_path = os.fspath(candidate)
            report_published = True
            break
        _raise_if_cancelled(cancel_callback)
        _finish_capture_output(stage, output_path, replace_existing=replace_existing)
        image_published = True
        return {"output_path": output_path, "diagnostics_path": report_path,
                "capture_kind": "logical_recovery", "diagnostics": diagnostics}
    finally:
        if session is not None:
            session.cleanup()
        for path in (stage, report_stage, report_path if report_published and not image_published else ""):
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass


def capture_greaseweazle_floppy_image(
    gw_source,
    output_path,
    progress_callback=None,
    cancel_callback=None,
    *,
    before_publish=None,
    replace_existing=False,
):
    """Read a Greaseweazle floppy image without converting/opening it afterward."""
    if not isinstance(gw_source, GreaseweazleFloppySource):
        raise FloppyImageError("Invalid Greaseweazle source selection.")

    output_path = os.path.abspath(output_path)
    output_ext = image_extension(output_path)
    raw_capture = (
        gw_source.archival_quality
        or output_ext == "scp"
        or str(getattr(gw_source, "capture_output_ext", "") or "").lower().lstrip(".") == "scp"
    )
    temp_suffix = ".scp" if raw_capture else f".{output_ext or 'hfe'}"
    temp_path = _capture_temp_output_path(output_path, suffix=temp_suffix)
    try:
        if raw_capture:
            capture_kind = "SCP flux capture"
        elif output_ext == "hfe":
            capture_kind = "HFE image"
        elif output_ext in RAW_IMAGE_EXTENSIONS:
            capture_kind = "raw sector image"
        else:
            capture_kind = f"{(output_ext or 'HFE').upper()} image"
        _notify_progress(
            progress_callback,
            0,
            100,
            f"Reading {capture_kind} via Greaseweazle drive {gw_source.drive}...",
        )
        sector_map = _gw_read_floppy(
            gw_source,
            temp_path,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
        )
        _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 90, 100, "Preparing floppy contents...", read_phase="organize")
        if before_publish is not None:
            before_publish(temp_path, sector_map)
            _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 95, 100, f"Saving {capture_kind}...")
        final_path = _finish_capture_output(temp_path, output_path, replace_existing=replace_existing)
        _notify_progress(progress_callback, 100, 100, "Floppy image saved.")
        return final_path, sector_map
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def convert_greaseweazle_image_file(
    source_path,
    output_path,
    disk_format,
    progress_callback=None,
    cancel_callback=None,
    *,
    allow_sector_failures=True,
    before_publish=None,
    replace_existing=False,
):
    if not isinstance(disk_format, DiskFormat):
        raise FloppyImageError("Invalid Greaseweazle conversion format.")
    if not os.path.isfile(source_path):
        raise FloppyImageError(f"The source image was not found: {source_path}")

    output_path = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    temp_path = _capture_temp_output_path(output_path, suffix=os.path.splitext(output_path)[1] or ".img")
    try:
        _notify_progress(
            progress_callback,
            0,
            100,
            f"Converting {os.path.basename(source_path)} as {disk_format.label}...",
        )
        conversion_output = _gw_convert(
            source_path,
            temp_path,
            disk_format.key,
            cancel_callback=cancel_callback,
            allow_sector_failures=allow_sector_failures,
        )
        sector_map = _parse_gw_sector_map(conversion_output, disk_format)
        _raise_if_cancelled(cancel_callback)
        if before_publish is not None:
            before_publish(temp_path, sector_map)
            _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 95, 100, "Saving converted image...")
        final_path = _finish_capture_output(temp_path, output_path, replace_existing=replace_existing)
        _notify_progress(progress_callback, 100, 100, "Converted image saved.")
        return final_path, sector_map
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _read_device_chunk_for_recovery(
    device,
    offset,
    size,
    *,
    cancel_callback=None,
    deadline_at=None,
    submitted_callback=None,
):
    bounded_reader = getattr(device, "read_at_recovery", None)
    if callable(bounded_reader):
        return bounded_reader(
            offset,
            size,
            "floppy recovery image",
            cancel_callback=cancel_callback,
            deadline_at=deadline_at,
            submitted_callback=submitted_callback,
        )
    if submitted_callback is not None:
        submitted_callback()
    if hasattr(device, "read_at"):
        return device.read_at(offset, size, "floppy recovery image")
    return os.pread(device, size, offset)


def _record_recovery_read_error(diagnostics, exc):
    errors = diagnostics.setdefault("read_errors", {})
    message = " ".join(str(exc or "read failed").split()) or "read failed"
    if len(message) > 200:
        message = message[:197].rstrip() + "..."
    if message not in errors and len(errors) >= 16:
        message = "additional distinct read errors"
    errors[message] = int(errors.get(message) or 0) + 1


def _update_usb_recovery_counts(
    diagnostics,
    sector_states,
    sector_size,
    total_size=None,
    partial_sector_bytes=None,
):
    good = sum(1 for state in sector_states if state == 1)
    recovered = sum(1 for state in sector_states if state == 2)
    bad = sum(1 for state in sector_states if state == 3)
    unresolved = sum(1 for state in sector_states if state == 4)
    expected = len(sector_states)
    attempted = good + recovered + bad + unresolved
    total_size = (
        expected * int(sector_size)
        if total_size is None
        else max(0, int(total_size))
    )
    complete_bytes = sum(
        max(0, min(int(sector_size), total_size - index * int(sector_size)))
        for index, state in enumerate(sector_states)
        if state in {1, 2}
    )
    if not isinstance(partial_sector_bytes, list):
        partial_sector_bytes = []
    partial_bytes = sum(
        max(
            0,
            min(
                int(value or 0),
                int(sector_size),
                total_size - index * int(sector_size),
            ),
        )
        for index, value in enumerate(partial_sector_bytes[:expected])
        if sector_states[index] not in {1, 2}
    )
    partially_readable = sum(
        1
        for index, value in enumerate(partial_sector_bytes[:expected])
        if int(value or 0) > 0 and sector_states[index] not in {1, 2}
    )
    diagnostics.update(
        {
            "expected_sectors": expected,
            "attempted_sectors": attempted,
            "good_sectors": good,
            "recovered_after_fallback_sectors": recovered,
            "readable_sectors": good + recovered,
            "bad_sectors": bad,
            "unresolved_sectors": unresolved,
            "unattempted_sectors": max(0, expected - attempted),
            "bytes_recovered": complete_bytes + partial_bytes,
            "partial_bytes_recovered": partial_bytes,
            "partially_readable_sectors": partially_readable,
        }
    )


def _sector_state_ranges(sector_states, target_state, *, max_ranges=256):
    ranges = []
    total_ranges = 0
    start = None
    previous = None
    for sector_index, state in enumerate(sector_states):
        if state == target_state:
            if start is None:
                start = previous = sector_index
            elif sector_index == previous + 1:
                previous = sector_index
            else:
                total_ranges += 1
                if len(ranges) < max_ranges:
                    ranges.append([start, previous])
                start = previous = sector_index
        elif start is not None:
            total_ranges += 1
            if len(ranges) < max_ranges:
                ranges.append([start, previous])
            start = previous = None
    if start is not None:
        total_ranges += 1
        if len(ranges) < max_ranges:
            ranges.append([start, previous])
    return ranges, max(0, total_ranges - len(ranges))


def _update_usb_recovery_sector_ranges(diagnostics, sector_states):
    truncated = {}
    for key, state in (
        ("unattempted_sector_ranges", 0),
        ("fallback_recovered_sector_ranges", 2),
        ("bad_sector_ranges", 3),
        ("unresolved_sector_ranges", 4),
    ):
        ranges, omitted = _sector_state_ranges(sector_states, state)
        diagnostics[key] = ranges
        if omitted:
            truncated[key] = omitted
    diagnostics["sector_ranges_truncated"] = truncated


def _set_recovery_boot_geometry(diagnostics, sector0):
    sector0 = bytes(sector0 or b"")
    geometry = _geometry_from_boot_sector(sector0)
    if geometry is None:
        return None
    claimed_bytes = int(geometry.total_size)
    claimed_format = DISK_FORMAT_BY_SIZE.get(claimed_bytes)
    diagnostics.update(
        {
            "boot_claimed_format_key": str(getattr(claimed_format, "key", "") or ""),
            "boot_claimed_format_label": str(
                getattr(claimed_format, "label", "")
                or f"FAT12 ({geometry.total_sectors} sectors)"
            ),
            "boot_claimed_bytes": claimed_bytes,
        }
    )
    if not _recovery_boot_geometry_is_known_layout(sector0, geometry):
        return geometry

    diagnostics.update(
        {
            "detected_format_key": diagnostics["boot_claimed_format_key"],
            "detected_format_label": diagnostics["boot_claimed_format_label"],
            "detected_bytes": claimed_bytes,
            "detection_basis": "validated_boot_sector",
        }
    )
    selected_bytes = int(diagnostics.get("selected_bytes") or 0)
    diagnostics["geometry_mismatch"] = bool(
        selected_bytes > 0 and claimed_bytes > 0 and selected_bytes != claimed_bytes
    )
    return geometry


def _recovery_boot_geometry_is_known_layout(sector0, geometry):
    if geometry is None:
        return False
    layout = _protected_layout_hint_from_boot_sector(bytes(sector0 or b""))
    return layout is not None and _layout_total_size(layout) == geometry.total_size


def _usb_recovery_read_note(diagnostics):
    details = dict(diagnostics or {})
    readable = int(details.get("readable_sectors") or 0)
    expected = int(details.get("expected_sectors") or 0)
    bad = int(details.get("bad_sectors") or 0)
    unresolved = int(details.get("unresolved_sectors") or 0)
    unattempted = int(details.get("unattempted_sectors") or 0)
    note = (
        f"Physical recovery read {readable} of {expected} selected sector(s) "
        f"({_diagnostic_percent(readable, expected)}), including "
        f"{int(details.get('recovered_after_fallback_sectors') or 0)} recovered after sector fallback."
    )
    if bad:
        note += f" {bad} sector(s) remained unreadable and were filled with zeros."
    if unresolved:
        note += (
            f" {unresolved} attempted sector(s) could not be resolved before recovery stopped; "
            "any missing bytes remain zero-filled."
        )
    if unattempted:
        note += f" {unattempted} sector(s) were not attempted because recovery stopped early."
    stop_reason = str(details.get("stop_reason") or "")
    if stop_reason == "soft_deadline":
        if details.get("read_deadline_mode") == "windows_overlapped_cancel":
            note += (
                " Recovery reached its five-minute read deadline and requested cancellation "
                "of the pending Windows device read."
            )
        else:
            note += (
                " The five-minute recovery deadline is soft because each operating-system "
                "read is synchronous."
            )
    return note


def _read_block_device_recovery_image(
    device_path,
    output_path,
    size_bytes,
    progress_callback=None,
    cancel_callback=None,
    *,
    diagnostics=None,
    soft_deadline_seconds=None,
    chunk_size=None,
    sector_size=None,
    all_bad_sample_sectors=None,
    mostly_bad_sample_sectors=None,
    mostly_bad_ratio=None,
    consecutive_bad_sectors=None,
    bad_media_minimum_coverage=None,
):
    """Best-effort raw USB read with bounded fallback and structured diagnostics.

    POSIX pread calls are synchronous, so one call can overrun the time limit.
    Windows recovery reads use cancellable overlapped I/O, but device open,
    read submission, or an unresponsive driver can still overrun it. The
    deadline and cancellation state are also checked between every call.
    """

    requested_size = int(size_bytes or 0)
    if requested_size <= 0:
        requested_size = _YAMAHA_TOTAL_SIZE
    sector_size = max(
        1,
        int(
            USB_FLOPPY_RECOVERY_SECTOR_SIZE
            if sector_size is None
            else sector_size
        ),
    )
    chunk_size = max(
        sector_size,
        int(USB_FLOPPY_RECOVERY_CHUNK_SIZE if chunk_size is None else chunk_size),
    )
    chunk_size = max(sector_size, (chunk_size // sector_size) * sector_size)
    soft_deadline_seconds = max(
        0.0,
        float(
            USB_FLOPPY_RECOVERY_SOFT_DEADLINE_SECONDS
            if soft_deadline_seconds is None
            else soft_deadline_seconds
        ),
    )
    all_bad_sample_sectors = max(
        1,
        int(
            USB_FLOPPY_RECOVERY_ALL_BAD_SAMPLE_SECTORS
            if all_bad_sample_sectors is None
            else all_bad_sample_sectors
        ),
    )
    mostly_bad_sample_sectors = max(
        1,
        int(
            USB_FLOPPY_RECOVERY_MOSTLY_BAD_SAMPLE_SECTORS
            if mostly_bad_sample_sectors is None
            else mostly_bad_sample_sectors
        ),
    )
    mostly_bad_ratio = min(
        1.0,
        max(
            0.0,
            float(
                USB_FLOPPY_RECOVERY_MOSTLY_BAD_RATIO
                if mostly_bad_ratio is None
                else mostly_bad_ratio
            ),
        ),
    )
    consecutive_bad_sectors = max(
        1,
        int(
            USB_FLOPPY_RECOVERY_CONSECUTIVE_BAD_SECTORS
            if consecutive_bad_sectors is None
            else consecutive_bad_sectors
        ),
    )
    bad_media_minimum_coverage = min(
        1.0,
        max(
            0.0,
            float(
                USB_FLOPPY_RECOVERY_BAD_MEDIA_MINIMUM_COVERAGE
                if bad_media_minimum_coverage is None
                else bad_media_minimum_coverage
            ),
        ),
    )

    if diagnostics is None:
        diagnostics = _new_usb_floppy_recovery_diagnostics(
            None,
            DISK_FORMAT_BY_SIZE.get(requested_size),
            requested_size,
            sector_size=sector_size,
            soft_deadline_seconds=soft_deadline_seconds,
        )
        diagnostics["drive_path"] = str(device_path or "")
    else:
        diagnostics = dict(diagnostics)
        diagnostics["selected_bytes"] = requested_size
        diagnostics["sector_size"] = sector_size
        diagnostics["soft_deadline_seconds"] = soft_deadline_seconds
    diagnostics["bad_media_minimum_coverage"] = bad_media_minimum_coverage

    expected_sectors = int(math.ceil(requested_size / sector_size))
    sector_states = [0] * expected_sectors
    partial_sector_bytes = [0] * expected_sectors
    diagnostics["_sector_states"] = sector_states
    image = bytearray(requested_size)
    read_limit = requested_size
    detected_smaller_geometry = False
    started_at = time.monotonic()
    deadline_at = (
        started_at + soft_deadline_seconds
        if soft_deadline_seconds > 0
        else None
    )
    last_progress_state = None
    consecutive_bad = 0

    def deadline_reached():
        return bool(
            soft_deadline_seconds > 0
            and time.monotonic() - started_at >= soft_deadline_seconds
        )

    def stop(reason):
        diagnostics["stopped_early"] = True
        diagnostics["stop_reason"] = str(reason)

    def update_counts():
        _update_usb_recovery_counts(
            diagnostics,
            sector_states,
            sector_size,
            requested_size,
            partial_sector_bytes,
        )

    def mark_attempted_range(start_offset, end_offset, *, fallback=False):
        diagnostics["read_calls"] = int(diagnostics.get("read_calls") or 0) + 1
        if fallback:
            diagnostics["fallback_read_calls"] = int(
                diagnostics.get("fallback_read_calls") or 0
            ) + 1
            diagnostics["read_passes"] = max(
                2,
                int(diagnostics.get("read_passes") or 0),
            )
        else:
            diagnostics["read_passes"] = max(
                1,
                int(diagnostics.get("read_passes") or 0),
            )
        first_sector = max(0, int(start_offset) // sector_size)
        sector_end = min(
            expected_sectors,
            int(math.ceil(int(end_offset) / sector_size)),
        )
        for sector_index in range(first_sector, sector_end):
            if sector_states[sector_index] == 0:
                sector_states[sector_index] = 4

    def inspect_boot_sector():
        nonlocal read_limit, detected_smaller_geometry
        sector0 = bytes(image[:sector_size])
        if len(sector0) < sector_size:
            return
        diagnostics["boot_sector_readable"] = True
        diagnostics["boot_signature_present"] = (
            sector0[-2:] == _YAMAHA_BOOT_SIGNATURE
        )
        boot_geometry = _set_recovery_boot_geometry(diagnostics, sector0)
        if (
            boot_geometry is not None
            and _recovery_boot_geometry_is_known_layout(sector0, boot_geometry)
            and 0 < boot_geometry.total_size < read_limit
            and boot_geometry.total_size in DISK_FORMAT_BY_SIZE
        ):
            read_limit = int(boot_geometry.total_size)
            first_sector_beyond_geometry = int(
                math.ceil(read_limit / sector_size)
            )
            for sector_index in range(
                first_sector_beyond_geometry,
                expected_sectors,
            ):
                sector_states[sector_index] = 0
                partial_sector_bytes[sector_index] = 0
            detected_smaller_geometry = True
            diagnostics["stopped_early"] = True
            diagnostics["stop_reason"] = "detected_smaller_geometry"

    def detect_smaller_geometry_at_eof(eof_offset, attempted_start, attempted_end):
        nonlocal read_limit, detected_smaller_geometry
        eof_offset = int(eof_offset)
        detected_format = DISK_FORMAT_BY_SIZE.get(eof_offset)
        prefix_sectors = eof_offset // sector_size
        if (
            detected_format is None
            or eof_offset <= 0
            or eof_offset >= read_limit
            or eof_offset % sector_size
            or prefix_sectors <= 0
        ):
            return False
        prefix_states = sector_states[:prefix_sectors]
        resolved = sum(1 for state in prefix_states if state in {1, 2, 3})
        readable = sum(1 for state in prefix_states if state in {1, 2})
        if (
            resolved != prefix_sectors
            or readable / prefix_sectors < 0.90
        ):
            return False

        for sector_index in range(
            max(0, attempted_start // sector_size),
            min(expected_sectors, int(math.ceil(attempted_end / sector_size))),
        ):
            if sector_states[sector_index] == 4 and not partial_sector_bytes[sector_index]:
                sector_states[sector_index] = 0
        diagnostics.update(
            {
                "detected_format_key": str(detected_format.key),
                "detected_format_label": str(detected_format.label),
                "detected_bytes": eof_offset,
                "detection_basis": "device_eof_after_readable_prefix",
                "geometry_mismatch": bool(
                    requested_size > 0 and requested_size != eof_offset
                ),
                "stopped_early": True,
                "stop_reason": "detected_smaller_geometry",
            }
        )
        read_limit = eof_offset
        detected_smaller_geometry = True
        return True

    def notify_read_progress():
        nonlocal last_progress_state
        if progress_callback is None or expected_sectors <= 0:
            return
        attempted = int(diagnostics.get("attempted_sectors") or 0)
        readable = int(diagnostics.get("readable_sectors") or 0)
        bad = int(diagnostics.get("bad_sectors") or 0)
        unresolved = int(diagnostics.get("unresolved_sectors") or 0)
        progress_state = (attempted, readable, bad, unresolved)
        if progress_state == last_progress_state:
            return
        last_progress_state = progress_state
        progress_callback(
            min(70, int((attempted / expected_sectors) * 70)),
            100,
            "Copying floppy for recovery: "
            f"{attempted} of {expected_sectors} sector(s) attempted; "
            f"{readable} readable, {bad} bad, {unresolved} unresolved...",
        )

    def check_bad_media_cutoff():
        readable = int(diagnostics.get("readable_sectors") or 0)
        bad = int(diagnostics.get("bad_sectors") or 0)
        resolved = readable + bad
        if expected_sectors > 0 and resolved / expected_sectors < bad_media_minimum_coverage:
            return False
        if resolved >= all_bad_sample_sectors and readable <= 0:
            stop("all_sectors_bad")
            return True
        if (
            resolved >= mostly_bad_sample_sectors
            and resolved > 0
            and (bad / resolved) >= mostly_bad_ratio
        ):
            stop("mostly_bad_media")
            return True
        if consecutive_bad >= consecutive_bad_sectors:
            stop("consecutive_bad_sectors")
            return True
        return False

    def attach_cancelled_diagnostics(exc):
        stop("cancelled")
        diagnostics["duration_seconds"] = round(time.monotonic() - started_at, 3)
        update_counts()
        _update_usb_recovery_sector_ranges(diagnostics, sector_states)
        diagnostics.pop("_sector_states", None)
        diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)
        exc.diagnostics = dict(diagnostics)

    try:
        _raise_if_cancelled(cancel_callback)
        device = _open_block_device_for_recovery_read(device_path)
        diagnostics["read_deadline_mode"] = (
            "windows_overlapped_cancel"
            if callable(getattr(device, "read_at_recovery", None))
            else "synchronous_soft"
        )
    except FloppyOperationCancelled as exc:
        attach_cancelled_diagnostics(exc)
        raise
    except (OSError, FloppyImageError) as exc:
        diagnostics["stop_reason"] = "device_open_failed"
        diagnostics["stopped_early"] = True
        diagnostics["duration_seconds"] = round(time.monotonic() - started_at, 3)
        _record_recovery_read_error(diagnostics, exc)
        update_counts()
        _update_usb_recovery_sector_ranges(diagnostics, sector_states)
        diagnostics.pop("_sector_states", None)
        diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)
        raise FloppyRecoveryError(
            f"Could not open floppy device {device_path} for recovery: {exc}\n\n"
            f"{diagnostics['human_report']}",
            diagnostics=diagnostics,
        ) from exc

    cancelled_error = None
    try:
        offset = 0
        while offset < read_limit:
            _raise_if_cancelled(cancel_callback)
            if deadline_reached():
                stop("soft_deadline")
                break

            current_size = min(chunk_size, read_limit - offset)
            first_target_sector = offset // sector_size
            fallback_start = offset
            try:
                chunk = _read_device_chunk_for_recovery(
                    device,
                    offset,
                    current_size,
                    cancel_callback=cancel_callback,
                    deadline_at=deadline_at,
                    submitted_callback=lambda start=offset, end=offset + current_size: mark_attempted_range(
                        start,
                        end,
                    ),
                )
                chunk = bytes(chunk or b"")
                if not chunk and detect_smaller_geometry_at_eof(
                    offset,
                    offset,
                    offset + current_size,
                ):
                    break
                if len(chunk) != current_size:
                    if chunk:
                        image[offset:offset + len(chunk)] = chunk
                        complete_length = (len(chunk) // sector_size) * sector_size
                        complete_sector_end = min(
                            expected_sectors,
                            (offset + complete_length) // sector_size,
                        )
                        for sector_index in range(
                            first_target_sector,
                            complete_sector_end,
                        ):
                            sector_states[sector_index] = 1
                            partial_sector_bytes[sector_index] = 0
                        if complete_length > 0:
                            consecutive_bad = 0
                        partial_length = len(chunk) - complete_length
                        if partial_length:
                            partial_index = (offset + complete_length) // sector_size
                            if 0 <= partial_index < expected_sectors:
                                partial_sector_bytes[partial_index] = max(
                                    partial_sector_bytes[partial_index],
                                    partial_length,
                                )
                                sector_states[partial_index] = 4
                        fallback_start = offset + complete_length
                        if offset == 0 and complete_length >= sector_size:
                            inspect_boot_sector()
                        if (
                            len(chunk) % sector_size == 0
                            and detect_smaller_geometry_at_eof(
                                offset + len(chunk),
                                offset + len(chunk),
                                offset + current_size,
                            )
                        ):
                            break
                    raise FloppyImageError(
                        f"short read at byte {offset}: expected {current_size}, received {len(chunk)}"
                    )
                image[offset:offset + current_size] = chunk
                sector_count = int(math.ceil(current_size / sector_size))
                for sector_index in range(
                    first_target_sector,
                    min(expected_sectors, first_target_sector + sector_count),
                ):
                    sector_states[sector_index] = 1
                    partial_sector_bytes[sector_index] = 0
                consecutive_bad = 0

                if offset == 0 and len(chunk) >= sector_size:
                    inspect_boot_sector()
            except _RecoveryReadDeadlineExceeded:
                stop("soft_deadline")
                break
            except FloppyOperationCancelled:
                raise
            except (OSError, FloppyImageError) as chunk_exc:
                _record_recovery_read_error(diagnostics, chunk_exc)
                sector_end = min(offset + current_size, read_limit)
                sector_offset = fallback_start
                while sector_offset < sector_end:
                    _raise_if_cancelled(cancel_callback)
                    if deadline_reached():
                        stop("soft_deadline")
                        break
                    sector_read_size = min(sector_size, sector_end - sector_offset)
                    sector_index = sector_offset // sector_size
                    try:
                        sector = _read_device_chunk_for_recovery(
                            device,
                            sector_offset,
                            sector_read_size,
                            cancel_callback=cancel_callback,
                            deadline_at=deadline_at,
                            submitted_callback=lambda start=sector_offset, end=(
                                sector_offset + sector_read_size
                            ): mark_attempted_range(start, end, fallback=True),
                        )
                        sector = bytes(sector or b"")
                        if len(sector) != sector_read_size:
                            if sector:
                                image[
                                    sector_offset:sector_offset + len(sector)
                                ] = sector
                                if 0 <= sector_index < expected_sectors:
                                    partial_sector_bytes[sector_index] = max(
                                        partial_sector_bytes[sector_index],
                                        len(sector),
                                    )
                                    sector_states[sector_index] = 4
                            raise FloppyImageError(
                                f"short sector read at byte {sector_offset}: "
                                f"expected {sector_read_size}, received {len(sector)}"
                            )
                        image[
                            sector_offset:sector_offset + sector_read_size
                        ] = sector
                        if 0 <= sector_index < expected_sectors:
                            sector_states[sector_index] = 2
                            partial_sector_bytes[sector_index] = 0
                        consecutive_bad = 0
                        if sector_index == 0:
                            inspect_boot_sector()
                            sector_end = min(sector_end, read_limit)
                    except _RecoveryReadDeadlineExceeded:
                        stop("soft_deadline")
                        break
                    except FloppyOperationCancelled:
                        raise
                    except (OSError, FloppyImageError) as sector_exc:
                        _record_recovery_read_error(diagnostics, sector_exc)
                        if 0 <= sector_index < expected_sectors:
                            sector_states[sector_index] = (
                                4 if partial_sector_bytes[sector_index] else 3
                            )
                        consecutive_bad += 1

                    update_counts()
                    notify_read_progress()
                    if check_bad_media_cutoff():
                        break
                    sector_offset += sector_read_size

                if diagnostics.get("stopped_early") and diagnostics.get("stop_reason") != "detected_smaller_geometry":
                    break

            update_counts()
            notify_read_progress()
            offset += current_size

        _raise_if_cancelled(cancel_callback)
    except FloppyOperationCancelled as exc:
        cancelled_error = exc
    finally:
        _close_block_device(device)
        diagnostics["windows_cancel_drain_incomplete"] = bool(
            getattr(device, "incomplete_cancel_drain", False)
        )
        diagnostics["duration_seconds"] = round(time.monotonic() - started_at, 3)

    update_counts()
    _update_usb_recovery_sector_ranges(diagnostics, sector_states)
    # This complete map remains useful even when the human-readable range list
    # is truncated. Never mistake zero-filled unread sectors for recovered data.
    diagnostics["sector_states"] = list(sector_states)
    diagnostics["sector_state_labels"] = {
        "0": "unattempted", "1": "readable", "2": "recovered_after_fallback",
        "3": "unreadable", "4": "unresolved",
    }
    diagnostics["partial_sector_bytes"] = list(partial_sector_bytes)
    if cancelled_error is not None:
        stop("cancelled")
    if not diagnostics.get("stop_reason"):
        diagnostics["stop_reason"] = "completed"
    if detected_smaller_geometry:
        output_image = bytes(image[:read_limit])
    else:
        output_image = bytes(image)
    diagnostics["image_bytes"] = len(output_image)
    diagnostics["sha256"] = hashlib.sha256(output_image).hexdigest()
    diagnostics["nonzero_sectors"] = sum(
        1
        for offset in range(0, len(output_image), sector_size)
        if any(output_image[offset:offset + sector_size])
    )
    if diagnostics.get("boot_sector_readable") is None and sector_states:
        diagnostics["boot_sector_readable"] = sector_states[0] in {1, 2}
    diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)

    try:
        with open(output_path, "wb") as output:
            output.write(output_image)
    except OSError as exc:
        _record_recovery_read_error(diagnostics, exc)
        diagnostics["stop_reason"] = "output_write_failed"
        diagnostics.pop("_sector_states", None)
        diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)
        raise FloppyRecoveryError(
            f"Could not save the temporary floppy recovery image: {exc}\n\n"
            f"{diagnostics['human_report']}",
            diagnostics=diagnostics,
        ) from exc

    if cancelled_error is not None:
        attach_cancelled_diagnostics(cancelled_error)
        raise cancelled_error
    return diagnostics


def _recovery_affected_files(image_path, diagnostics):
    """Only attribute damage when readable FAT and directories support a chain."""
    states = diagnostics.get("sector_states", [])
    sector_size = int(diagnostics.get("sector_size") or 512)

    def unread_in_range(offset, size):
        return [
            index for index in range(offset // sector_size, math.ceil((offset + size) / sector_size))
            if index >= len(states) or states[index] not in (1, 2)
        ]

    try:
        fat_diagnostics = {}
        unreadable_ranges = [
            (index * sector_size, sector_size)
            for index, state in enumerate(states) if state not in (1, 2)
        ]
        data, geometry, fat, root_dir = _read_fat12_image_context(
            image_path, diagnostics=fat_diagnostics, unreadable_ranges=unreadable_ranges,
        )
        selected_copy = fat_diagnostics["fat_selected_copy"]
        selected_fat_offset = geometry.fat_offset + (selected_copy - 1) * geometry.fat_size
        if unread_in_range(0, sector_size) or unread_in_range(selected_fat_offset, geometry.fat_size):
            return [], "Song damage cannot be mapped because the boot sector or FAT was not fully read."
        if unread_in_range(geometry.root_offset, geometry.root_size):
            return [], "Song damage cannot be mapped because the root directory was not fully read."
        affected = []
        seen_directories = set()

        def visit(directory, prefix=""):
            for entry in _iter_fat_directory_entries(directory):
                if entry["attr"] & 0x08:
                    continue
                path = prefix + entry["name"]
                if entry["attr"] & 0x10:
                    cluster = entry["cluster"]
                    if cluster in seen_directories:
                        continue
                    seen_directories.add(cluster)
                    clusters = _fat12_cluster_chain_from_start(fat, cluster, geometry)
                    if any(unread_in_range(_cluster_offset(geometry, item), geometry.cluster_size) for item in clusters):
                        affected.append({"path": path, "status": "directory unreadable; contained songs unknown"})
                    else:
                        visit(_read_directory_chain_from_image(data, geometry, fat, cluster), path + "/")
                    continue
                try:
                    clusters = _fat12_cluster_chain(fat, entry["cluster"], entry["size"], geometry)
                except FloppyImageError:
                    affected.append({"path": path, "status": "invalid allocation chain"})
                    continue
                unread = []
                remaining = entry["size"]
                for cluster in clusters:
                    size = min(remaining, geometry.cluster_size)
                    unread.extend(unread_in_range(_cluster_offset(geometry, cluster), size))
                    remaining -= size
                if unread:
                    affected.append({"path": path, "status": "contains unread sectors", "unread_sectors": unread})

        visit(root_dir)
        return affected, f"Mapped against readable FAT {selected_copy} and directory entries; unlisted/deleted songs may remain unknown."
    except (OSError, FloppyImageError, ValueError) as exc:
        return [], f"Song damage could not be mapped: {exc}"


def retain_floppy_recovery_capture(source_path, diagnostics, *, temporary_parent=None):
    """Retain useful acquisition data independently of an editable session."""
    details = dict(diagnostics or {})
    if not os.path.isfile(source_path):
        return details
    capture_path = details.get("partial_capture_path", "")
    if not os.path.isfile(capture_path):
        retained_dir = tempfile.mkdtemp(prefix="aps_partial_floppy_", dir=temporary_parent)
        capture_path = os.path.join(retained_dir, "partial.img")
        shutil.copy2(source_path, capture_path)
    details["partial_capture_path"] = capture_path
    details["partial_capture_diagnostics_path"] = capture_path + ".json"
    details["affected_files"], details["affected_files_note"] = _recovery_affected_files(capture_path, details)
    details.pop("_sector_states", None)
    with open(capture_path + ".json", "w", encoding="utf-8") as handle:
        json.dump(details, handle, ensure_ascii=False, indent=2)
    return details


def floppy_recovery_capture_output_paths(output_path):
    """Resolve both capture outputs before checking replacement approval."""
    output_path = os.path.abspath(os.fspath(output_path))
    if not output_path.lower().endswith(".img"):
        output_path += ".img"
    return output_path, output_path + ".json"


def save_floppy_recovery_capture(diagnostics, output_path, *, expected_hashes=None):
    """Export a retained acquisition and coverage report without rereading media."""
    from .helpers.file_batch import FileBatchWriteError, publish_file_batch

    details = dict(diagnostics or {})
    source = details.get("partial_capture_path", "")
    if not source or not os.path.isfile(source):
        raise FloppyImageError("No retained partial capture is available.")
    output_path, report_path = floppy_recovery_capture_output_paths(output_path)
    # Every destination needs an expectation. Omitting approval must never
    # silently authorize replacement, including the generated report.
    approved = {os.path.abspath(os.fspath(path)): digest
                for path, digest in (expected_hashes or {}).items()}
    expected = {path: approved.get(path) for path in (output_path, report_path)}
    image_temp = _capture_temp_output_path(output_path, suffix=".img")
    report_temp = _capture_temp_output_path(report_path, suffix=".json")
    try:
        shutil.copy2(source, image_temp)
        details["partial_capture_path"] = output_path
        details["partial_capture_diagnostics_path"] = report_path
        with open(report_temp, "w", encoding="utf-8") as handle:
            json.dump(details, handle, ensure_ascii=False, indent=2)
        try:
            publish_file_batch(
                ((image_temp, output_path), (report_temp, report_path)), expected_hashes=expected,
            )
        except FileBatchWriteError as exc:
            retained_paths = tuple(getattr(exc, "retained_paths", ()))
            if not exc.rollback_errors and not exc.recovery_directory and not retained_paths:
                raise exc.original_exception from exc
            message = f"Partial capture export failed: {exc}"
            if exc.rollback_errors:
                message += "\n\nSome output files could not be restored:\n" + "\n".join(exc.rollback_errors)
            if retained_paths:
                message += "\n\nFiles retained for recovery:\n" + "\n".join(retained_paths)
            if exc.recovery_directory:
                message += "\n\nRecovery copies and a manifest have been retained in:\n" + exc.recovery_directory
            error_type = (
                FloppyOperationCancelled
                if isinstance(exc.original_exception, FloppyOperationCancelled) and not exc.rollback_errors
                else FloppyImageError
            )
            error = error_type(message)
            error.rollback_errors = exc.rollback_errors
            error.recovery_directory = exc.recovery_directory
            error.retained_paths = retained_paths
            raise error from exc
    finally:
        for path in (image_temp, report_temp):
            if os.path.exists(path):
                os.remove(path)
    return output_path, report_path


_WINDOWS_RAW_WRITE_HELPER_ARG = "--aps-raw-floppy-write-helper"


def _write_block_device(input_path, device_path, progress_callback=None, cancel_callback=None):
    if os.name == "nt":
        permission_hint = (
            "Direct floppy writes on Windows require permission to lock and write the raw drive. "
            "Close Explorer windows using the drive and run the app as administrator if Windows denies access. "
            "You can also use Save As Image as a safer fallback."
        )
        try:
            return _write_block_device_windows_helper(
                input_path,
                device_path,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
            )
        except FloppyOperationCancelled:
            raise
        except FloppyImageError as exc:
            detail = str(exc)
            failure_diagnostics = getattr(exc, "diagnostics", {})
            if _windows_raw_write_denied(exc) and not failure_diagnostics.get("target_mutation_attempted"):
                try:
                    return _write_block_device_windows_elevated(
                        input_path,
                        device_path,
                        progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                    )
                except FloppyOperationCancelled:
                    raise
                except FloppyImageError as elevated_exc:
                    failure_diagnostics = getattr(elevated_exc, "diagnostics", {})
                    detail = (
                        f"{detail}\n\n"
                        f"Administrator retry failed: {elevated_exc}"
                    )
            if "Access is denied" in detail or "denied" in detail.lower() or "lock" in detail.lower():
                detail = f"{detail}\n\n{permission_hint}"
            error = FloppyImageError(detail)
            error.diagnostics = failure_diagnostics
            raise error from exc

    permission_hint = (
        "Direct floppy writes require write permission for the block device. "
        "On Linux, make sure the disk is not mounted and that your user has write "
        "access to the device, or run the app with appropriate elevated permissions. "
        "You can also use Save As Image as a safer fallback."
    )
    if os.name == "posix" and not os.access(device_path, os.W_OK):
        raise FloppyImageError(
            f"Could not write floppy device {device_path}: permission denied.\n\n{permission_hint}"
        )
    try:
        total_size = os.path.getsize(input_path)
        written = 0
        chunk_size = 8 * 1024
        if progress_callback is not None and total_size > 0:
            progress_callback(0, 100, f"Writing floppy: 0 B of {display_bytes(total_size)}...")
        with open(input_path, "rb") as source, open(device_path, "r+b", buffering=0) as target:
            while True:
                _raise_if_cancelled(cancel_callback)
                chunk = source.read(chunk_size)
                if not chunk:
                    break
                remaining = memoryview(chunk)
                while remaining:
                    _raise_if_cancelled(cancel_callback)
                    count = target.write(remaining)
                    if not isinstance(count, int) or count <= 0 or count > len(remaining):
                        raise FloppyImageError(
                            f"Could not write floppy device {device_path}: "
                            f"invalid write result after {written:,} of {total_size:,} bytes."
                        )
                    written += count
                    remaining = remaining[count:]
                if progress_callback is not None and total_size > 0:
                    progress = min(98, int((written / total_size) * 98))
                    progress_callback(
                        progress,
                        100,
                        f"Writing floppy: {display_bytes(written)} of {display_bytes(total_size)}...",
                    )
            if progress_callback is not None and total_size > 0:
                progress_callback(99, 100, "Finalizing floppy write...")
            target.flush()
            os.fsync(target.fileno())
        if progress_callback is not None and total_size > 0:
            progress_callback(100, 100, "Writing floppy complete.")
        _raise_if_cancelled(cancel_callback)
    except OSError as exc:
        detail = f"Could not write floppy device {device_path}: {exc}"
        if "Permission denied" in detail or "Text file busy" in detail or "Device or resource busy" in detail:
            detail = f"{detail}\n\n{permission_hint}"
        raise FloppyImageError(detail) from exc
    except FloppyOperationCancelled:
        raise
    except FloppyImageError as exc:
        detail = str(exc)
        if "Permission denied" in detail or "Text file busy" in detail or "Device or resource busy" in detail:
            detail = f"{detail}\n\n{permission_hint}"
        raise FloppyImageError(detail) from exc


def _write_block_device_windows_direct(input_path, device_path, progress_callback=None, cancel_callback=None, diagnostics=None):
    if os.name != "nt":
        raise FloppyImageError("Windows raw floppy writes are only available on Windows.")
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.update(stage="open", api="CreateFileW", bytes_written=0, target_mutation_attempted=False)
    try:
        with _WindowsVolumeHandle(device_path, write=True) as volume:
            diagnostics.update(stage="lock", api="FSCTL_LOCK_VOLUME")
            volume.lock_for_write()
            try:
                return volume.write_file(
                    input_path, progress_callback=progress_callback,
                    cancel_callback=cancel_callback, diagnostics=diagnostics,
                )
            finally:
                volume.unlock_after_write()
    except Exception as exc:
        diagnostics["error"] = _disk_io_error_details(exc)
        exc.diagnostics = dict(diagnostics)
        raise


def _windows_raw_write_helper_command(input_path, device_path, result_path, cancel_path=""):
    helper_args = [
        _WINDOWS_RAW_WRITE_HELPER_ARG,
        os.path.abspath(input_path),
        str(device_path),
        os.path.abspath(result_path),
        cancel_path,
    ]
    if getattr(sys, "frozen", False):
        return sys.executable, subprocess.list2cmdline(helper_args)

    script_path = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if not script_path:
        raise FloppyImageError("Could not find the app entry point for administrator retry.")
    return sys.executable, subprocess.list2cmdline([script_path, *helper_args])


def _run_windows_process_as_admin(executable, parameters, cancel_callback=None, cancel_path="", poll_callback=None):
    ctypes, wintypes, _kernel32 = _windows_ctypes()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    class _ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", wintypes.LPVOID),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102
    WAIT_FAILED = 0xFFFFFFFF
    INFINITE_SLICE_MS = 100

    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(_ShellExecuteInfo)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.hwnd = None
    info.lpVerb = "runas"
    info.lpFile = executable
    info.lpParameters = parameters
    info.lpDirectory = None
    info.nShow = SW_HIDE

    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        raise FloppyImageError(_windows_last_error_message("Could not request administrator approval for floppy writing"))

    try:
        deadline = time.monotonic() + windows_write_guard.WRITE_TIMEOUT_SECONDS + 10
        while True:
            if poll_callback is not None:
                poll_callback()
            if (cancel_callback and cancel_callback()) or time.monotonic() >= deadline:
                # Never abandon the helper. Its watchdog acknowledges the request
                # or terminates blocked I/O, and we wait for the process to exit.
                _request_raw_writer_stop(cancel_path)
            result = kernel32.WaitForSingleObject(info.hProcess, INFINITE_SLICE_MS)
            if result == WAIT_OBJECT_0:
                break
            if result == WAIT_TIMEOUT:
                continue
            if result == WAIT_FAILED:
                _request_raw_writer_stop(cancel_path)
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code)) and exit_code.value != 259:
                    return int(exit_code.value)
                time.sleep(0.1)
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code)):
            raise FloppyImageError(_windows_last_error_message("Could not read administrator floppy write result"))
        return int(exit_code.value)
    finally:
        if info.hProcess:
            kernel32.CloseHandle(info.hProcess)


_WINDOWS_RAW_WRITE_LOCK = threading.Lock()


def _request_raw_writer_stop(cancel_path):
    if cancel_path:
        try:
            with open(cancel_path, "ab"):
                pass
        except OSError:
            # The helper's own deadline still applies. Do not release an active
            # writer simply because its cancellation marker cannot be created.
            pass


def _write_block_device_windows_helper(input_path, device_path, progress_callback=None, cancel_callback=None, *, elevated=False):
    if os.name != "nt":
        raise FloppyImageError("Windows raw floppy writes are only available on Windows.")
    with _WINDOWS_RAW_WRITE_LOCK, tempfile.TemporaryDirectory(prefix="aps_raw_writer_") as work:
        _raise_if_cancelled(cancel_callback)
        result_path = os.path.join(work, "result.json")
        cancel_path = os.path.join(work, "cancel")
        executable, parameters = _windows_raw_write_helper_command(input_path, device_path, result_path, cancel_path)
        last_progress = None

        def poll_progress():
            nonlocal last_progress
            try:
                with open(result_path, encoding="utf-8") as handle:
                    progress = json.load(handle).get("progress")
                if progress and progress != last_progress:
                    last_progress = progress
                    if progress_callback is not None:
                        progress_callback(*progress)
            except (OSError, ValueError):
                pass
            except Exception:
                # A UI callback must not release a helper that is still writing.
                _request_raw_writer_stop(cancel_path)

        if elevated:
            _notify_progress(progress_callback, 0, 100, "Requesting administrator approval for direct floppy write...")
            exit_code = _run_windows_process_as_admin(
                executable, parameters, cancel_callback=cancel_callback, cancel_path=cancel_path,
                poll_callback=poll_progress,
            )
        else:
            _notify_progress(progress_callback, 0, 100, "Writing floppy image...")
            process = subprocess.Popen(
                subprocess.list2cmdline([executable]) + " " + parameters,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **windows_subprocess_kwargs(),
            )
            deadline = time.monotonic() + windows_write_guard.WRITE_TIMEOUT_SECONDS + 10
            while process.poll() is None:
                poll_progress()
                if (cancel_callback and cancel_callback()) or time.monotonic() >= deadline:
                    _request_raw_writer_stop(cancel_path)
                time.sleep(0.1)
            exit_code = process.wait()
        try:
            with open(result_path, encoding="utf-8") as handle:
                result = json.load(handle)
        except (OSError, ValueError):
            result = {}
        if exit_code == 0 and result.get("ok"):
            return result.get("verification", {"confidence": "written"})
        diagnostics = result.get("diagnostics", {})
        # A killed/crashed helper may not have published its latest progress.
        # Never interpret missing state as proof that the disk was untouched.
        if not result or exit_code not in (0, 1):
            diagnostics["target_mutation_attempted"] = True
        diagnostics.update(method="windows_raw_helper", helper_exit_code=exit_code)
        message = str(result.get("error") or "The floppy writer stopped before confirming completion.")
        stopped = result.get("stop_reason")
        if stopped == "cancelled" or (cancel_callback and cancel_callback()):
            error = FloppyOperationCancelled(message)
        else:
            error = FloppyImageError(message)
        error.diagnostics = diagnostics
        raise error


def _write_block_device_windows_elevated(input_path, device_path, progress_callback=None, cancel_callback=None):
    return _write_block_device_windows_helper(
        input_path, device_path, progress_callback=progress_callback,
        cancel_callback=cancel_callback, elevated=True,
    )


def mtools_path(path):
    return "::/" + _normalize_image_path(path)


def _parse_int(value, fallback=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return fallback


def _parse_7z_modified_timestamp(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError, OSError):
        return None


def _read_image_listing_with_7z(img_path):
    seven_zip = _require_command("7z")
    output = _run_command([seven_zip, "l", "-slt", img_path], "Could not read image contents")

    in_records = False
    record = {}
    entries = []
    free_space = 0
    cluster_size = 1024

    def flush_record():
        nonlocal record
        if not record:
            return
        folder = record.get("Folder")
        path = _normalize_image_path(record.get("Path", ""))
        if folder == "-" and path:
            size = _parse_int(record.get("Size"), 0)
            packed_size = _parse_int(record.get("Packed Size"), allocated_size(size, cluster_size))
            entries.append(
                ImageEntry(
                    path=path,
                    size=size,
                    packed_size=packed_size,
                    attributes=record.get("Attributes", ""),
                    modified_time=_parse_7z_modified_timestamp(record.get("Modified")),
                )
            )
        record = {}

    for raw_line in output.splitlines():
        line = raw_line.rstrip("\n")
        if line == "----------":
            in_records = True
            continue

        if not in_records:
            if line.startswith("Free Space ="):
                free_space = _parse_int(line.split("=", 1)[1])
            elif line.startswith("Cluster Size ="):
                cluster_size = max(1, _parse_int(line.split("=", 1)[1], cluster_size))
            continue

        if not line:
            flush_record()
            continue

        if " = " not in line:
            continue
        key, value = line.split(" = ", 1)
        record[key] = value

    flush_record()
    entries.sort(key=lambda item: item.path.lower())
    return ImageListing(entries=entries, free_space=free_space, cluster_size=cluster_size)


def _windows_legacy_disk_space(root):
    """Query FAT volume space when GetDiskFreeSpaceExW is unsupported."""
    ctypes, wintypes, kernel32 = _windows_ctypes()
    kernel32.GetDiskFreeSpaceW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetDiskFreeSpaceW.restype = wintypes.BOOL
    sectors_per_cluster = wintypes.DWORD()
    bytes_per_sector = wintypes.DWORD()
    free_clusters = wintypes.DWORD()
    total_clusters = wintypes.DWORD()
    if not kernel32.GetDiskFreeSpaceW(
        root, ctypes.byref(sectors_per_cluster), ctypes.byref(bytes_per_sector),
        ctypes.byref(free_clusters), ctypes.byref(total_clusters),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    cluster_size = sectors_per_cluster.value * bytes_per_sector.value
    if cluster_size <= 0 or total_clusters.value <= 0 or free_clusters.value > total_clusters.value:
        raise FloppyImageError("GetDiskFreeSpaceW returned invalid floppy capacity information.")
    return free_clusters.value * cluster_size, cluster_size


def _disk_io_error_details(exc):
    code = getattr(exc, "winerror", None)
    if code is None:
        match = re.search(r"\[WinError (\d+)\]", str(exc))
        if match:
            code = int(match.group(1))
    return {
        "type": type(exc).__name__,
        "message": str(exc)[:2000],
        "winerror": code,
        "errno": getattr(exc, "errno", None),
    }


def _windows_floppy_disk_space(root, diagnostics):
    attempts = diagnostics["space_queries"] = []
    primary = {"api": "GetDiskFreeSpaceExW"}
    attempts.append(primary)
    try:
        usage = shutil.disk_usage(root)
    except OSError as exc:
        primary.update(status="failed", error=_disk_io_error_details(exc))
        # ERROR_NOT_SUPPORTED is a capability failure. Other failures (such as
        # no media or access denied) must not be bypassed with another query.
        if getattr(exc, "winerror", None) != 50:
            raise
    else:
        primary.update(status="ok", free_bytes=usage.free)
        # GetDiskFreeSpaceExW has no cluster-size output. Query the actual
        # allocation unit as well; never budget safe staging with a guess.

    fallback = {"api": "GetDiskFreeSpaceW"}
    attempts.append(fallback)
    try:
        free_bytes, cluster_size = _windows_legacy_disk_space(root)
    except Exception as exc:
        fallback.update(status="failed", error=_disk_io_error_details(exc))
        raise
    fallback.update(status="ok", free_bytes=free_bytes, cluster_size=cluster_size)
    return (usage.free if primary["status"] == "ok" else free_bytes), cluster_size


def _read_windows_filesystem_drive_listing(drive_path, *, diagnostics=None, allow_folders=False):
    root = _windows_filesystem_root(drive_path)
    if not root:
        raise FloppyImageError(f"Invalid Windows floppy drive path: {drive_path}")

    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.update(root=root, stage="query_free_space")
    entries = []
    space_error = None
    try:
        free_bytes, cluster_size = _windows_floppy_disk_space(root, diagnostics)
    except (OSError, FloppyImageError) as exc:
        space_error = exc
        cluster_size = None
    diagnostics["directory_status"] = "running"

    def walk_error(exc):
        # os.walk otherwise silently treats an unreadable directory as empty.
        raise exc

    try:
        diagnostics["stage"] = "list_directory"
        for current_root, dirnames, filenames in os.walk(root, onerror=walk_error):
            if current_root == root:
                for dirname in tuple(dirnames):
                    if dos_filename_key(dirname) in _WINDOWS_VOLUME_METADATA_DIR_NAMES:
                        info = os.stat(os.path.join(root, dirname), follow_symlinks=False)
                        if getattr(info, "st_file_attributes", 0) & 0x16 == 0x16:
                            dirnames.remove(dirname)
            if dirnames and not allow_folders:
                raise FloppyImageError("File-level floppy saving does not support folders. Use an explicitly selected image write instead.")
            for dirname in dirnames:
                directory_path = _normalize_image_path(os.path.relpath(os.path.join(current_root, dirname), root))
                entries.append(ImageEntry(path=directory_path, size=0, packed_size=0, attributes="10", is_directory=True))
            for filename in filenames:
                full_path = os.path.join(current_root, filename)
                relative_path = os.path.relpath(full_path, root)
                image_path = _normalize_image_path(relative_path)
                diagnostics.update(stage="stat_file", file=image_path)
                stat_result = os.stat(full_path)
                entries.append(
                    ImageEntry(
                        path=image_path,
                        size=stat_result.st_size,
                        packed_size=allocated_size(stat_result.st_size, cluster_size) if cluster_size else 0,
                        attributes=f"{getattr(stat_result, 'st_file_attributes', 0):02X}",
                        modified_time=stat_result.st_mtime,
                    )
                )
                diagnostics["stage"] = "list_directory"
    except (OSError, FloppyImageError) as exc:
        diagnostics["directory_status"] = "failed"
        diagnostics["error"] = _disk_io_error_details(exc)
        raise FloppyImageError(f"Could not list files on floppy drive {drive_path}: {exc}") from exc

    diagnostics.update(directory_status="complete", files=len(entries))
    if space_error is not None:
        diagnostics["stage"] = "query_free_space"
        raise FloppyImageError(
            f"Windows could not report filesystem space for {root} "
            f"({diagnostics['space_queries'][-1]['api']}): {space_error}"
        ) from space_error
    entries.sort(key=lambda item: item.path.lower())
    diagnostics.update(stage="complete", files=len(entries))
    diagnostics.pop("file", None)
    return ImageListing(entries=entries, free_space=free_bytes, cluster_size=cluster_size)


def _windows_drive_file_path(root, image_path):
    parts = _split_image_path_components(image_path)
    if not parts or any(part in {".", ".."} for part in parts):
        raise FloppyImageError(f"Invalid floppy file path: {image_path}")
    return ntpath.join(root, *parts)


def _windows_mcopy_host_path(root, image_path):
    match = re.fullmatch(r"([A-Za-z]):\\", str(root or ""))
    if not match:
        raise FloppyImageError(f"Invalid Windows floppy drive root: {root}")
    parts = _split_image_path_components(image_path)
    if not parts or any(part in {".", ".."} for part in parts):
        raise FloppyImageError(f"Invalid floppy file path: {image_path}")
    return f"//?/{match.group(1).upper()}:/" + "/".join(parts)


def _windows_raw_write_denied(exc):
    lower = str(exc or "").lower()
    return (
        os.name == "nt"
        and (
            "access is denied" in lower
            or "permission denied" in lower
            or "could not lock" in lower
        )
    )


def _helper_argv_uses_windows_raw_write(argv=None):
    argv = list(sys.argv if argv is None else argv)
    return len(argv) >= 2 and argv[1] == _WINDOWS_RAW_WRITE_HELPER_ARG


def run_windows_raw_write_helper_from_argv(argv=None):
    argv = list(sys.argv if argv is None else argv)
    if not _helper_argv_uses_windows_raw_write(argv):
        return None
    result = {"ok": False, "diagnostics": {}}
    result_path = argv[4] if len(argv) >= 5 else ""
    cancel_path = argv[5] if len(argv) >= 6 else ""
    stopped = None
    publish_lock = threading.Lock()

    def publish():
        if not result_path:
            return
        with publish_lock:
            temporary = result_path + ".new"
            snapshot = dict(result, diagnostics=dict(result["diagnostics"]))
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(snapshot, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, result_path)

    def request_stop(reason):
        result["stop_reason"] = reason
        result["error"] = "Floppy writing was cancelled; the disk may be partially written." if reason == "cancelled" else "Floppy writing exceeded its time limit; the disk may be partially written."
        try:
            publish()
        except OSError:
            pass

    def force_exit():
        # Only the disposable helper exits. Termination cancels its pending I/O;
        # the UI keeps waiting until Windows signals process termination.
        ctypes, wintypes, kernel32 = _windows_ctypes()
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), 125)

    def progress(step, total, message):
        result["progress"] = [step, total, message]
        publish()

    try:
        if os.name != "nt":
            raise FloppyImageError("The elevated floppy write helper is only available on Windows.")
        if len(argv) < 6 or not cancel_path:
            raise FloppyImageError("The floppy write helper received incomplete arguments.")
        stopped = windows_write_guard.start_watchdog(cancel_path, request_stop, force_exit)
        verification = _write_block_device_windows_direct(
            argv[2], argv[3], diagnostics=result["diagnostics"],
            progress_callback=progress,
            cancel_callback=lambda: bool(result.get("stop_reason")) or os.path.exists(cancel_path),
        )
        result.update(ok=True, verification=verification)
        return 0
    except Exception as exc:
        result.update(ok=False, error=result.get("error") or str(exc))
        if isinstance(exc, FloppyOperationCancelled):
            result["stop_reason"] = "cancelled"
        result["diagnostics"].update(getattr(exc, "diagnostics", {}))
        return 1
    finally:
        try:
            publish()
        except OSError:
            pass
        finally:
            # The parent also waits for final result publication. Keep the
            # watchdog active if its flush or replacement blocks.
            if stopped is not None:
                stopped.set()


def _image_entry_key(entry):
    return dos_filename_key(_normalize_image_path(entry.path))


def _index_floppy_entries(listing):
    """Require a one-to-one mapping between directory entries and DOS paths."""
    indexed = {}
    for entry in listing.entries:
        key = _image_entry_key(entry)
        if key in indexed:
            raise FloppyImageError(
                f"The floppy contains ambiguous filenames: {indexed[key].path} and {entry.path}."
            )
        indexed[key] = entry
    return indexed


def _must_refresh_floppy_sync_entry(entry):
    return is_eseq_directory_path(entry.path)


def _files_have_same_content(path_a, path_b):
    try:
        if os.path.getsize(path_a) != os.path.getsize(path_b):
            return False
        with open(path_a, "rb") as handle_a, open(path_b, "rb") as handle_b:
            while True:
                chunk_a = handle_a.read(64 * 1024)
                chunk_b = handle_b.read(64 * 1024)
                if chunk_a != chunk_b:
                    return False
                if not chunk_a:
                    return True
    except OSError:
        return False


def _is_block_device_path(path):
    if os.name != "posix":
        return False
    try:
        return stat.S_ISBLK(os.stat(path).st_mode)
    except OSError:
        return False


def _read_fat12_block_device_listing(device_path, *, diagnostics=None):
    fd = os.open(device_path, os.O_RDONLY)
    try:
        boot_sector = _read_device_exact(fd, 0, _YAMAHA_BYTES_PER_SECTOR, "floppy boot sector")
        geometry = _geometry_from_boot_sector(boot_sector)
        if geometry is None:
            raise FloppyImageError(
                "Could not parse a FAT12 boot sector on this floppy. "
                "The disk may not be an IBM/Yamaha floppy, or it may need recovery."
            )
        fat_area, fat_bad_ranges = _read_fat_area_best_effort(fd, geometry, boot_sector[21])
        # Sectors after an observed directory terminator are unused, even if
        # they are unreadable. Required directory sectors must still be read.
        root_dir, _, _ = _read_floppy_directory_sectors(
            fd, [(geometry.root_offset, geometry.root_size)],
            sector_size=geometry.bytes_per_sector, label="floppy root directory",
        )
        has_subdirectories = any(entry["attr"] & 0x10 for entry in _iter_fat_directory_entries(root_dir))
        if electone_mdr_to_midi.root_directory_has_mdr_entries(root_dir):
            # MDR inference requires actual data bounds, not the targeted
            # reader's metadata-only scratch image, even without subdirectories.
            return _read_fat12_image_listing(device_path, diagnostics=diagnostics)

        # Directory validation needs their real sector bytes, including hidden
        # Windows metadata. Acquire those sectors without reading song data or
        # unused media; the remaining scratch bytes are never file payloads.
        data_size = geometry.total_size if has_subdirectories else geometry.data_offset
        data = bytearray(boot_sector.ljust(data_size, b"\x00"))
        data[geometry.fat_offset:geometry.fat_offset + geometry.fat_area_size] = fat_area
        data[geometry.root_offset:geometry.root_offset + geometry.root_size] = root_dir
        directory_cache = {}

        def acquire_directories(candidate_fat):
            _acquire_floppy_subdirectories(
                fd, data, geometry, candidate_fat, root_dir,
                cache=directory_cache, include_windows_metadata=True,
            )

        fat, _note = _select_fat12_copy(
            data, geometry, root_dir, diagnostics=diagnostics, unreadable_ranges=fat_bad_ranges,
            directory_reader=acquire_directories if has_subdirectories else None,
        )
        entries = _collect_fat12_listing_entries(data, geometry, fat, root_dir)
    finally:
        os.close(fd)
    free_clusters = sum(
        1
        for cluster in range(2, _fat12_data_cluster_count(geometry) + 2)
        if _fat12_next_cluster(fat, cluster) == 0
    )
    entries.sort(key=lambda item: item.path.lower())
    return ImageListing(
        entries=entries,
        free_space=free_clusters * geometry.cluster_size,
        cluster_size=geometry.cluster_size,
    )


def read_image_listing(img_path, *, diagnostics=None):
    if os.name == "nt" and _windows_filesystem_root(img_path):
        return _read_windows_filesystem_drive_listing(img_path, diagnostics=diagnostics)
    if _is_block_device_path(img_path):
        return _read_fat12_block_device_listing(img_path, diagnostics=diagnostics)
    try:
        return _read_fat12_image_listing(img_path, diagnostics=diagnostics)
    except _Fat12CorruptionError:
        raise
    except FloppyImageError as fat_exc:
        if not shutil.which("7z"):
            raise fat_exc
        return _read_image_listing_with_7z(img_path)


def _u16le(data, offset):
    return int.from_bytes(data[offset:offset + 2], "little")


def _fat_datetime_to_timestamp(time_word, date_word):
    if not date_word:
        return None
    day = date_word & 0x1F
    month = (date_word >> 5) & 0x0F
    year = ((date_word >> 9) & 0x7F) + 1980
    second = (time_word & 0x1F) * 2
    minute = (time_word >> 5) & 0x3F
    hour = (time_word >> 11) & 0x1F
    try:
        return datetime.datetime(year, month, day, hour, minute, second).timestamp()
    except (ValueError, OSError):
        return None


def _protected_layout_hint_from_boot_sector(sector0):
    if len(sector0) < _YAMAHA_BYTES_PER_SECTOR:
        return None
    bytes_per_sector = _u16le(sector0, 11)
    if bytes_per_sector != _YAMAHA_BYTES_PER_SECTOR:
        return None

    total_sectors = _u16le(sector0, 19) or int.from_bytes(sector0[32:36], "little")
    if total_sectors <= 0:
        return None

    for layout in _PROTECTED_FAT12_LAYOUTS:
        if (
            int(layout["bytes_per_sector"]) == bytes_per_sector
            and int(layout["sectors_per_cluster"]) == sector0[13]
            and int(layout["reserved_sectors"]) == _u16le(sector0, 14)
            and int(layout["num_fats"]) == sector0[16]
            and int(layout["root_entries"]) == _u16le(sector0, 17)
            and int(layout["total_sectors"]) == total_sectors
            and int(layout["media_descriptor"]) == sector0[21]
            and int(layout["sectors_per_fat"]) == _u16le(sector0, 22)
            and int(layout["sectors_per_track"]) == _u16le(sector0, 24)
            and int(layout["num_heads"]) == _u16le(sector0, 26)
        ):
            return layout
    return None


def _validate_converted_image_matches_boot_hint(candidate_path, disk_format):
    try:
        with open(candidate_path, "rb") as handle:
            sector0 = handle.read(_YAMAHA_BYTES_PER_SECTOR)
    except OSError as exc:
        raise FloppyImageError(f"Could not inspect converted image: {exc}") from exc

    layout = _protected_layout_hint_from_boot_sector(sector0)
    if layout is None:
        return

    hinted_size = _layout_total_size(layout)
    actual_size = os.path.getsize(candidate_path)
    if hinted_size != actual_size or hinted_size != disk_format.size_bytes:
        suggested_format = DISK_FORMAT_BY_SIZE.get(hinted_size)
        raise ConvertedImageFormatMismatchError(
            f"Converted image appears to be {layout['label']}, not {disk_format.label}. "
            "Trying another disk geometry.",
            suggested_format=suggested_format,
            hinted_label=str(layout.get("label") or ""),
        )


def _looks_like_valid_yamaha_boot_sector(sector0):
    if len(sector0) != _YAMAHA_BYTES_PER_SECTOR:
        return False
    if sector0[510:512] != _YAMAHA_BOOT_SIGNATURE:
        return False
    return (
        _u16le(sector0, 11) == _YAMAHA_BYTES_PER_SECTOR
        and sector0[13] == _YAMAHA_SECTORS_PER_CLUSTER
        and _u16le(sector0, 14) == _YAMAHA_RESERVED_SECTORS
        and sector0[16] == _YAMAHA_NUM_FATS
        and _u16le(sector0, 17) == _YAMAHA_ROOT_ENTRIES
        and _u16le(sector0, 19) == _YAMAHA_TOTAL_SECTORS
        and sector0[21] == _YAMAHA_MEDIA_DESCRIPTOR
        and _u16le(sector0, 22) == _YAMAHA_SECTORS_PER_FAT
        and _u16le(sector0, 24) == _YAMAHA_SECTORS_PER_TRACK
        and _u16le(sector0, 26) == _YAMAHA_NUM_HEADS
    )


def _fat_signature_at(data, offset, media_descriptor=_YAMAHA_MEDIA_DESCRIPTOR):
    expected = bytes([int(media_descriptor) & 0xFF, 0xFF, 0xFF])
    end = offset + len(expected)
    return 0 <= offset and end <= len(data) and data[offset:end] == expected


def _entry_name_looks_plausible(raw_name):
    allowed = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789$%'-_@~`!(){}^#& "
    # DOS short names can contain OEM bytes, including Yamaha's Japanese names.
    # 0x05 in the first position represents a literal 0xE5, not a deleted entry.
    return all(byte in allowed or byte >= 0x80 or (index == 0 and byte == 0x05)
               for index, byte in enumerate(raw_name))


def _root_dir_looks_plausible(data, offset, root_dir_sectors=_YAMAHA_ROOT_DIR_SECTORS):
    end = offset + int(root_dir_sectors) * _YAMAHA_BYTES_PER_SECTOR
    if end > len(data):
        return False

    found = 0
    for pos in range(offset, end, 32):
        entry = data[pos:pos + 32]
        if len(entry) < 32:
            return False
        first = entry[0]
        attr = entry[11]

        if first == 0x00:
            break
        if first == 0xE5:
            continue
        if attr == 0x0F:
            found += 1
            continue
        if attr & 0xC0:
            return False
        if not _entry_name_looks_plausible(entry[:11]):
            return False
        found += 1

    return found > 0


def _root_dir_is_structurally_valid(data, offset, root_dir_sectors):
    end = offset + int(root_dir_sectors) * _YAMAHA_BYTES_PER_SECTOR
    if offset < 0 or end > len(data):
        return False

    for pos in range(offset, end, 32):
        entry = data[pos:pos + 32]
        if len(entry) < 32:
            return False
        first = entry[0]
        attr = entry[11]
        if first == 0x00:
            return True
        if first == 0xE5 or attr == 0x0F:
            continue
        if attr & 0xC0 or not _entry_name_looks_plausible(entry[:11]):
            return False
    return True


def _layout_root_dir_sectors(layout):
    return int(math.ceil((int(layout["root_entries"]) * 32) / int(layout["bytes_per_sector"])))


def _layout_fat_offset(layout):
    return int(layout["reserved_sectors"]) * int(layout["bytes_per_sector"])


def _layout_fat_size(layout):
    return int(layout["sectors_per_fat"]) * int(layout["bytes_per_sector"])


def _layout_root_offset(layout):
    return (
        int(layout["reserved_sectors"])
        + int(layout["num_fats"]) * int(layout["sectors_per_fat"])
    ) * int(layout["bytes_per_sector"])


def _layout_total_size(layout):
    return int(layout["total_sectors"]) * int(layout["bytes_per_sector"])


def _detect_protected_fat12_layout(data):
    size = len(data)
    for layout in _PROTECTED_FAT12_LAYOUTS:
        total_size = _layout_total_size(layout)
        fat1_offset = _layout_fat_offset(layout)
        fat_size = _layout_fat_size(layout)
        fat2_offset = fat1_offset + fat_size
        root_offset = _layout_root_offset(layout)
        root_dir_sectors = _layout_root_dir_sectors(layout)
        media_descriptor = layout["media_descriptor"]
        bytes_per_sector = int(layout["bytes_per_sector"])
        primary_boot = data[:bytes_per_sector]
        relocated_boot = data[fat2_offset:fat2_offset + bytes_per_sector]
        primary_boot_is_valid = _geometry_from_boot_sector(primary_boot) is not None
        fat_tails_match = (
            data[fat1_offset + bytes_per_sector:fat1_offset + fat_size]
            == data[fat2_offset + bytes_per_sector:fat2_offset + fat_size]
        )

        if (
            size == total_size
            and not primary_boot_is_valid
            and _fat_signature_at(data, fat1_offset, media_descriptor)
            and _fat_signature_at(data, fat2_offset, media_descriptor)
            and _root_dir_looks_plausible(data, root_offset, root_dir_sectors)
        ):
            return {
                "mode": "replace_sector0",
                "layout": layout,
                "fat1_offset": fat1_offset,
                "root_offset": root_offset,
                "root_dir_sectors": root_dir_sectors,
                "notes": f"sector 0 appears blank/corrupt; {layout['label']} FATs and root directory are intact",
            }

        relocated_layout = _protected_layout_hint_from_boot_sector(relocated_boot)
        relocated_boot_is_signed = relocated_boot[510:512] == _YAMAHA_BOOT_SIGNATURE
        primary_boot_is_blank = (
            primary_boot
            and primary_boot[0] in {0x00, 0xF6}
            and primary_boot == bytes([primary_boot[0]]) * len(primary_boot)
        )
        relocated_bpb_is_unsigned_stub = (
            not relocated_boot_is_signed
            and primary_boot_is_blank
            and fat_tails_match
            and not any(relocated_boot[28:])
        )
        if (
            size == total_size
            and not primary_boot_is_valid
            and _fat_signature_at(data, fat1_offset, media_descriptor)
            and relocated_layout == layout
            and (relocated_boot_is_signed or relocated_bpb_is_unsigned_stub)
            and fat_tails_match
            and _root_dir_looks_plausible(data, root_offset, root_dir_sectors)
        ):
            detection = {
                "mode": "replace_sector0",
                "layout": layout,
                "fat1_offset": fat1_offset,
                "fat_size": fat_size,
                "root_offset": root_offset,
                "root_dir_sectors": root_dir_sectors,
                "repair_fat_mirrors": True,
            }
            if relocated_boot_is_signed:
                detection["boot_sector"] = relocated_boot
                detection["notes"] = (
                    f"sector 0 appears blank/corrupt; a valid {layout['label']} boot sector was stored "
                    "over the second FAT while the first FAT and root directory remain intact"
                )
            else:
                detection["notes"] = (
                    f"sector 0 appears blank/corrupt; an unsigned {layout['label']} BPB stub was stored "
                    "over the second FAT while the first FAT, matching FAT tails, and root directory remain intact"
                )
            return detection

        if (
            size == total_size - int(layout["bytes_per_sector"])
            and _fat_signature_at(data, 0, media_descriptor)
            and _fat_signature_at(data, fat_size, media_descriptor)
            and _root_dir_looks_plausible(
                data,
                int(layout["num_fats"]) * fat_size,
                root_dir_sectors,
            )
        ):
            return {
                "mode": "prepend_sector0",
                "layout": layout,
                "fat1_offset": 0,
                "root_offset": int(layout["num_fats"]) * fat_size,
                "root_dir_sectors": root_dir_sectors,
                "notes": f"first sector appears omitted; image needs a {layout['label']} boot sector prepended",
            }

    return None


def _detect_yamaha_layout(data):
    size = len(data)
    fat1_offset = _YAMAHA_BYTES_PER_SECTOR
    fat2_offset = (1 + _YAMAHA_SECTORS_PER_FAT) * _YAMAHA_BYTES_PER_SECTOR
    root_offset = (1 + _YAMAHA_NUM_FATS * _YAMAHA_SECTORS_PER_FAT) * _YAMAHA_BYTES_PER_SECTOR
    primary_boot = data[:_YAMAHA_BYTES_PER_SECTOR]

    if size == _YAMAHA_TOTAL_SIZE and _geometry_from_boot_sector(primary_boot) is not None:
        return {
            "mode": "already_valid",
            "fat1_offset": fat1_offset,
            "root_offset": root_offset,
            "notes": "valid 720 KB FAT boot sector already present",
        }

    if (
        size == _YAMAHA_TOTAL_SIZE
        and _fat_signature_at(data, fat1_offset)
        and _fat_signature_at(data, fat2_offset)
        and _root_dir_looks_plausible(data, root_offset)
    ):
        return {
            "mode": "replace_sector0",
            "fat1_offset": fat1_offset,
            "root_offset": root_offset,
            "notes": "sector 0 appears blank/corrupt; FATs and root directory are intact",
        }

    if (
        size == _YAMAHA_TOTAL_SIZE - _YAMAHA_BYTES_PER_SECTOR
        and _fat_signature_at(data, 0)
        and _fat_signature_at(data, _YAMAHA_SECTORS_PER_FAT * _YAMAHA_BYTES_PER_SECTOR)
        and _root_dir_looks_plausible(
            data,
            _YAMAHA_NUM_FATS * _YAMAHA_SECTORS_PER_FAT * _YAMAHA_BYTES_PER_SECTOR,
        )
    ):
        return {
            "mode": "prepend_sector0",
            "fat1_offset": 0,
            "root_offset": _YAMAHA_NUM_FATS * _YAMAHA_SECTORS_PER_FAT * _YAMAHA_BYTES_PER_SECTOR,
            "notes": "first sector appears omitted; image needs a sector prepended",
        }

    return None


def _find_volume_label(root_dir):
    for pos in range(0, len(root_dir), 32):
        entry = root_dir[pos:pos + 32]
        if len(entry) < 32:
            break
        if entry[0] == 0x00:
            break
        if entry[0] == 0xE5:
            continue
        if entry[11] == 0x08:
            return entry[:11]
    return None


def _normalize_label(label):
    text = (label or b"NO NAME").decode("latin1", errors="replace").strip()
    if not text:
        text = "NO NAME"
    text = "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in text).upper()
    return text[:11].ljust(11).encode("ascii", errors="replace")


def _build_standard_fat12_boot_sector(layout, serial, volume_label):
    bytes_per_sector = int(layout["bytes_per_sector"])
    boot = bytearray(bytes_per_sector)
    boot[0:3] = b"\xEB\x3C\x90"
    boot[3:11] = b"MSDOS5.0"
    boot[11:13] = bytes_per_sector.to_bytes(2, "little")
    boot[13] = int(layout["sectors_per_cluster"])
    boot[14:16] = int(layout["reserved_sectors"]).to_bytes(2, "little")
    boot[16] = int(layout["num_fats"])
    boot[17:19] = int(layout["root_entries"]).to_bytes(2, "little")
    total_sectors = int(layout["total_sectors"])
    if total_sectors <= 0xFFFF:
        boot[19:21] = total_sectors.to_bytes(2, "little")
    else:
        boot[19:21] = (0).to_bytes(2, "little")
        boot[32:36] = total_sectors.to_bytes(4, "little")
    boot[21] = int(layout["media_descriptor"]) & 0xFF
    boot[22:24] = int(layout["sectors_per_fat"]).to_bytes(2, "little")
    boot[24:26] = int(layout["sectors_per_track"]).to_bytes(2, "little")
    boot[26:28] = int(layout["num_heads"]).to_bytes(2, "little")
    boot[28:32] = (0).to_bytes(4, "little")
    boot[36] = 0x00
    boot[37] = 0x00
    boot[38] = 0x29
    boot[39:43] = int(serial).to_bytes(4, "little", signed=False)
    boot[43:54] = _normalize_label(volume_label)
    boot[54:62] = b"FAT12   "
    boot[510:512] = _YAMAHA_BOOT_SIGNATURE
    return bytes(boot)


def _build_standard_yamaha_boot_sector(serial, volume_label):
    return _build_standard_fat12_boot_sector(_PROTECTED_FAT12_LAYOUTS[0], serial, volume_label)


def _geometry_from_boot_sector(sector0):
    if len(sector0) < _YAMAHA_BYTES_PER_SECTOR or sector0[510:512] != _YAMAHA_BOOT_SIGNATURE:
        return None

    bytes_per_sector = _u16le(sector0, 11)
    sectors_per_cluster = sector0[13]
    reserved_sectors = _u16le(sector0, 14)
    num_fats = sector0[16]
    root_entries = _u16le(sector0, 17)
    total_sectors = _u16le(sector0, 19) or int.from_bytes(sector0[32:36], "little")
    sectors_per_fat = _u16le(sector0, 22)

    if bytes_per_sector != 512:
        return None
    if sectors_per_cluster <= 0 or reserved_sectors <= 0 or num_fats <= 0:
        return None
    if root_entries <= 0 or total_sectors <= 0 or sectors_per_fat <= 0:
        return None

    geometry = Fat12Geometry(
        bytes_per_sector=bytes_per_sector,
        sectors_per_cluster=sectors_per_cluster,
        reserved_sectors=reserved_sectors,
        num_fats=num_fats,
        root_entries=root_entries,
        total_sectors=total_sectors,
        sectors_per_fat=sectors_per_fat,
    )
    if geometry.data_offset >= geometry.total_size:
        return None
    data_clusters = _fat12_data_cluster_count(geometry)
    fat_entry_capacity = (geometry.fat_size * 2) // 3
    if (
        data_clusters <= 0
        or data_clusters >= 4085
        or data_clusters > max(0, fat_entry_capacity - 2)
    ):
        return None
    return geometry


def _yamaha_720_geometry():
    return Fat12Geometry(
        bytes_per_sector=_YAMAHA_BYTES_PER_SECTOR,
        sectors_per_cluster=_YAMAHA_SECTORS_PER_CLUSTER,
        reserved_sectors=_YAMAHA_RESERVED_SECTORS,
        num_fats=_YAMAHA_NUM_FATS,
        root_entries=_YAMAHA_ROOT_ENTRIES,
        total_sectors=_YAMAHA_TOTAL_SECTORS,
        sectors_per_fat=_YAMAHA_SECTORS_PER_FAT,
    )


def _fat12_geometry_from_electone_mdr_geometry(geometry):
    return Fat12Geometry(
        bytes_per_sector=geometry.bytes_per_sector,
        sectors_per_cluster=geometry.sectors_per_cluster,
        reserved_sectors=geometry.reserved_sectors,
        num_fats=geometry.num_fats,
        root_entries=geometry.root_entries,
        total_sectors=geometry.total_sectors,
        sectors_per_fat=geometry.sectors_per_fat,
    )


def _fat12_geometry_from_layout(layout):
    return Fat12Geometry(
        bytes_per_sector=int(layout["bytes_per_sector"]),
        sectors_per_cluster=int(layout["sectors_per_cluster"]),
        reserved_sectors=int(layout["reserved_sectors"]),
        num_fats=int(layout["num_fats"]),
        root_entries=int(layout["root_entries"]),
        total_sectors=int(layout["total_sectors"]),
        sectors_per_fat=int(layout["sectors_per_fat"]),
    )


def _read_failure_record(exc, offset=None, length=None, label=None):
    """Keep machine-readable error codes independent of the displayed language."""
    record = {"message": str(exc)}
    if offset is not None:
        record["offset_bytes"] = int(offset)
    if length is not None:
        record["length_bytes"] = int(length)
    if label is not None:
        record["label"] = str(label)
    seen = set()
    error = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        for key in ("winerror", "errno"):
            value = getattr(error, key, None)
            if isinstance(value, int) and key not in record:
                record[key] = value
        # An implicit context may be an earlier failed strategy rather than
        # the cause of this request. Never attribute its code to a new failure.
        error = error.__cause__
    return record


def _record_successful_read(diagnostics, offset, length):
    if not length:
        return
    ranges = [
        (item["offset_bytes"], item["offset_bytes"] + item["length_bytes"])
        for item in diagnostics.get("successful_ranges", [])
    ]
    ranges.append((int(offset), int(offset) + int(length)))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    diagnostics["successful_ranges"] = [
        {"offset_bytes": start, "length_bytes": end - start} for start, end in merged
    ]


class _DiagnosticReadDevice:
    """Record actual I/O without including synthesized bytes as successful reads."""

    def __init__(self, device, diagnostics):
        self.device = device
        self.diagnostics = diagnostics
        diagnostics.setdefault("successful_ranges", [])
        diagnostics.setdefault("failed_requests", [])

    def read_at_recovery(self, offset, size, label, **kwargs):
        self.diagnostics["read_calls"] = self.diagnostics.get("read_calls", 0) + 1
        try:
            reader = getattr(self.device, "read_at_recovery", None)
            if callable(reader):
                data = reader(offset, size, label, **kwargs)
            elif hasattr(self.device, "read_at"):
                data = self.device.read_at(offset, size, label)
            else:
                data = os.pread(self.device, size, offset)
            if not data:
                error = getattr(self.device, "last_read_error", None)
                if isinstance(error, FloppyImageError):
                    raise error
                raise FloppyImageError(f"Could not read {label}: the drive returned no data.")
        except FloppyOperationCancelled:
            raise
        except Exception as exc:
            record = _read_failure_record(exc, offset, size, label)
            self.diagnostics["failed_read_calls"] = self.diagnostics.get("failed_read_calls", 0) + 1
            failures = self.diagnostics.setdefault("failed_requests", [])
            if len(failures) < 128:
                failures.append(record)
            else:
                self.diagnostics["failed_requests_omitted"] = self.diagnostics.get("failed_requests_omitted", 0) + 1
            self.diagnostics.setdefault("first_failed_read", record)
            self.diagnostics["last_failed_read"] = record
            raise
        _record_successful_read(self.diagnostics, offset, len(data))
        return data

    def close(self):
        _close_block_device(self.device)


def _read_device_exact(device, offset, size, label, cancel_callback=None):
    chunks = []
    remaining = int(size)
    cursor = int(offset)
    while remaining > 0:
        _raise_if_cancelled(cancel_callback)
        try:
            if callable(getattr(device, "read_at_recovery", None)):
                try:
                    chunk = device.read_at_recovery(
                        cursor, remaining, label, cancel_callback=cancel_callback,
                        deadline_at=time.monotonic() + 30.0,
                    )
                except _RecoveryReadDeadlineExceeded as exc:
                    raise _FloppyReadStalled(
                        "The floppy drive did not finish reading this part of the disk within 30 seconds. "
                        "APS stopped the read. Try Read Floppy with Start in recovery mode. "
                        f"Read location: {label}, byte {cursor}."
                    ) from exc
            elif hasattr(device, "read_at"):
                chunk = device.read_at(cursor, remaining, label)
            else:
                chunk = os.pread(device, remaining, cursor)
        except OSError as exc:
            raise FloppyImageError(f"Could not read {label}: {exc}") from exc
        if not chunk:
            error = getattr(device, "last_read_error", None)
            if isinstance(error, FloppyImageError):
                raise error
            raise FloppyImageError(
                f"Could not read {label}: the floppy stopped returning data before the requested sector was read. "
                "Check the disk and try again, or use Greaseweazle for a lower-level read."
            )
        chunks.append(chunk)
        cursor += len(chunk)
        remaining -= len(chunk)
    _raise_if_cancelled(cancel_callback)
    return b"".join(chunks)


def _try_read_device_exact(device, offset, size, cancel_callback=None, *, diagnostics=None):
    try:
        data = _read_device_exact(device, offset, size, "floppy sector", cancel_callback=cancel_callback)
    except (FloppyOperationCancelled, _FloppyReadStalled):
        raise
    except FloppyImageError as exc:
        if diagnostics is not None:
            diagnostics["boot_probe"] = {
                "status": "read_failed", "offset_bytes": int(offset), "length_bytes": int(size),
                "error": _read_failure_record(exc, offset, size, "floppy sector"),
            }
        return None
    if diagnostics is not None:
        diagnostics["boot_probe"] = {
            "status": "read_success", "offset_bytes": int(offset), "length_bytes": len(data),
        }
    return data


def _read_device_best_effort(device, offset, size, label, *, sector_size=_YAMAHA_BYTES_PER_SECTOR, cancel_callback=None):
    try:
        return _read_device_exact(device, offset, size, label, cancel_callback=cancel_callback), []
    except (FloppyOperationCancelled, _FloppyReadStalled):
        raise
    except FloppyImageError:
        pass

    chunks = []
    bad_ranges = []
    remaining = int(size)
    cursor = int(offset)
    sector_size = max(1, int(sector_size or _YAMAHA_BYTES_PER_SECTOR))
    while remaining > 0:
        _raise_if_cancelled(cancel_callback)
        current_size = min(sector_size, remaining)
        try:
            chunk = _read_device_exact(
                device,
                cursor,
                current_size,
                label,
                cancel_callback=cancel_callback,
            )
        except (FloppyOperationCancelled, _FloppyReadStalled):
            raise
        except FloppyImageError:
            chunk = b"\x00" * current_size
            bad_ranges.append((cursor, current_size))
        chunks.append(chunk)
        cursor += current_size
        remaining -= current_size
    _raise_if_cancelled(cancel_callback)
    return b"".join(chunks), bad_ranges


def _read_fat_area_best_effort(device, geometry, media_descriptor, cancel_callback=None):
    fat_copies = []
    bad_ranges = []
    for fat_index in range(geometry.num_fats):
        copy_offset = geometry.fat_offset + fat_index * geometry.fat_size
        fat_copy, copy_bad_ranges = _read_device_best_effort(
            device,
            copy_offset,
            geometry.fat_size,
            f"floppy FAT {fat_index + 1}",
            sector_size=geometry.bytes_per_sector,
            cancel_callback=cancel_callback,
        )
        fat_copies.append(fat_copy)
        bad_ranges.extend(copy_bad_ranges)
    if not any(_fat_signature_at(fat, 0, media_descriptor) for fat in fat_copies):
        raise FloppyImageError("Could not read a valid FAT from the floppy.")
    # Preserve each copy until the root directory supplies enough evidence to
    # validate complete chains. Sector-by-sector merging can invent a third FAT.
    return b"".join(fat_copies), bad_ranges


def _decode_dos_directory_name(raw_name, case_flags=0):
    # Use mtools' default DOS code page as a lossless filename identity. ASCII
    # replacement collapses distinct OEM names and cannot be passed back to
    # mren/mdel/mcopy. Display encodings for song titles are handled separately.
    raw_name = bytes(raw_name)
    if raw_name.startswith(b"\x05"):
        raw_name = b"\xe5" + raw_name[1:]
    stem = raw_name[:8].strip(b" ")
    ext = raw_name[8:11].strip(b" ")
    # NT case bits in directory byte 12 apply independently to the two 8.3
    # components. Like mtools, lowercase ASCII bytes before OEM decoding;
    # Unicode case conversion could change the identity of a DOS filename.
    if case_flags & 0x08:
        stem = stem.lower()
    if case_flags & 0x10:
        ext = ext.lower()
    stem, ext = stem.decode("cp850"), ext.decode("cp850")
    if not stem:
        return ""
    if ext:
        return f"{stem}.{ext}"
    return stem


def _iter_root_file_entries(root_dir):
    # Directory chains are acquired by the targeted reader before FAT
    # validation. Ordinary folders no longer require a whole-disk fallback.
    for entry in _iter_fat_directory_entries(root_dir):
        if entry["attr"] & 0x08:
            continue
        yield entry


def _fat12_next_cluster(fat, cluster):
    index = cluster + (cluster // 2)
    if index < 0 or index + 1 >= len(fat):
        raise _Fat12ClusterBoundsError(
            "A cluster points outside the FAT12 allocation table; the image is corrupt. "
            "Use Recover Damaged Image."
        )
    if cluster & 1:
        return ((fat[index] >> 4) | (fat[index + 1] << 4)) & 0xFFF
    return (fat[index] | ((fat[index + 1] & 0x0F) << 8)) & 0xFFF


def _fat12_cluster_chain(fat, first_cluster, size, geometry, *, include_allocated_tail=False):
    if size <= 0 and first_cluster == 0:
        return []
    needed_clusters = int(math.ceil(size / geometry.cluster_size))
    clusters = _fat12_cluster_chain_from_start(fat, first_cluster, geometry)
    if len(clusters) < needed_clusters:
        raise _Fat12CorruptionError(
            "FAT12 cluster chain ended before the file data was complete; the image is corrupt. "
            "Use Recover Damaged Image."
        )
    return clusters if include_allocated_tail else clusters[:needed_clusters]


def _validate_fat12_data_cluster(geometry, cluster):
    if not 2 <= cluster < min(_fat12_data_cluster_count(geometry) + 2, 0xFF0):
        raise _Fat12ClusterBoundsError(
            "A cluster points outside the floppy data area; the FAT12 image is corrupt. "
            "Use Recover Damaged Image."
        )


def _fat12_cluster_chain_from_start(fat, first_cluster, geometry):
    clusters = []
    seen = set()
    cluster = first_cluster
    while True:
        _validate_fat12_data_cluster(geometry, cluster)
        if cluster in seen:
            raise _Fat12DirectoryCorruptionError(
                "The FAT12 cluster chain contains a cycle; the disk or image is corrupt. "
                "Use Recover Damaged Image."
            )
        clusters.append(cluster)
        seen.add(cluster)
        next_cluster = _fat12_next_cluster(fat, cluster)
        if next_cluster >= 0xFF8:
            break
        if next_cluster == 0xFF7 or next_cluster < 2 or 0xFF0 <= next_cluster < 0xFF8:
            raise _Fat12CorruptionError(
                "FAT12 cluster chain contains a free, reserved or bad cluster marker; the image is corrupt. "
                "Use Recover Damaged Image."
            )
        cluster = next_cluster
    return clusters


def _cluster_offset(geometry, cluster):
    return geometry.data_offset + ((int(cluster) - 2) * geometry.cluster_size)


def _read_cluster_chain_from_image(data, geometry, clusters, size):
    output = bytearray()
    for cluster in clusters:
        _validate_fat12_data_cluster(geometry, cluster)
        offset = _cluster_offset(geometry, cluster)
        end = offset + geometry.cluster_size
        if offset < geometry.data_offset or end > min(len(data), geometry.total_size):
            raise _Fat12ClusterBoundsError(
                "A file points outside the floppy data area; the FAT directory is corrupt. Use Recover Damaged Image."
            )
        output.extend(data[offset:end])
        if len(output) >= size:
            break
    return bytes(output[:size])


def _fat12_data_cluster_count(geometry):
    return max(0, (geometry.total_size - geometry.data_offset) // geometry.cluster_size)


def _fat_lfn_checksum(short_name_bytes):
    checksum = 0
    for value in bytes(short_name_bytes or b"")[:11]:
        checksum = (((checksum & 1) << 7) | (checksum >> 1))
        checksum = (checksum + value) & 0xFF
    return checksum


def _decode_fat_lfn_entries(lfn_entries, short_name_bytes):
    if not lfn_entries:
        return ""
    expected_checksum = _fat_lfn_checksum(short_name_bytes)
    chunks = {}
    expected_count = 0
    for entry in lfn_entries:
        ordinal = entry[0]
        sequence = ordinal & 0x1F
        if sequence <= 0 or entry[11] != 0x0F or entry[13] != expected_checksum:
            return ""
        if ordinal & 0x40:
            expected_count = sequence
        chunks[sequence] = entry[1:11] + entry[14:26] + entry[28:32]
    if expected_count <= 0 or set(chunks) != set(range(1, expected_count + 1)):
        return ""

    encoded_name = b"".join(chunks[index] for index in range(1, expected_count + 1))
    clean_name = bytearray()
    for offset in range(0, len(encoded_name), 2):
        code_unit = encoded_name[offset:offset + 2]
        if len(code_unit) < 2 or code_unit == b"\x00\x00":
            break
        if code_unit == b"\xff\xff":
            continue
        clean_name.extend(code_unit)
    try:
        return bytes(clean_name).decode("utf-16-le")
    except UnicodeDecodeError:
        return ""


def _iter_fat_directory_entries(directory_bytes):
    lfn_entries = []
    for pos in range(0, len(directory_bytes), 32):
        entry = directory_bytes[pos:pos + 32]
        if len(entry) < 32:
            break
        first = entry[0]
        attr = entry[11]
        if first == 0x00:
            break
        if first == 0xE5:
            lfn_entries = []
            continue
        if attr == 0x0F:
            lfn_entries.append(entry)
            continue
        short_name = _decode_dos_directory_name(entry[:11])
        long_name = _decode_fat_lfn_entries(lfn_entries, entry[:11])
        case_flags = 0 if attr & 0x08 else entry[12]
        name = long_name or _decode_dos_directory_name(entry[:11], case_flags)
        lfn_entries = []
        if not name or name in {".", ".."}:
            continue
        yield {
            "name": name,
            "long_name": long_name,
            "short_name": short_name,
            "short_name_bytes": bytes(entry[:11]),
            "offset": pos,
            "attr": attr,
            "cluster": _u16le(entry, 26),
            "size": int.from_bytes(entry[28:32], "little"),
            "modified_time": _fat_datetime_to_timestamp(_u16le(entry, 22), _u16le(entry, 24)),
        }


def _read_directory_chain_from_image(data, geometry, fat, first_cluster, *, directory_clusters=None):
    clusters = _fat12_cluster_chain_from_start(fat, first_cluster, geometry)
    if not clusters:
        return b""
    if directory_clusters is not None:
        if directory_clusters.intersection(clusters):
            raise _Fat12DirectoryCorruptionError(
                "The FAT12 directories reuse a cluster or contain a cycle; the disk or image is corrupt. "
                "Use Recover Damaged Image."
            )
        directory_clusters.update(clusters)
    return _read_cluster_chain_from_image(data, geometry, clusters, len(clusters) * geometry.cluster_size)


def _clear_fat12_hidden_system_flags(data):
    """Make repaired files and folders visible without changing their contents.

    Plan all attribute edits before applying them. Validate directory chains and
    reject any overlap with file data, so a damaged directory pointer cannot
    turn a visibility repair into an edit to a song. Deleted entries, long-name
    records, volume labels, dot entries, and unused directory space stay intact.
    """
    failure = "Could not safely read the image directories. Use Recover Damaged Image. No file was changed."
    geometry = _geometry_from_boot_sector(data[:512])
    if geometry is None or len(data) < geometry.total_size:
        raise FloppyImageError(failure)
    fat = data[geometry.fat_offset:geometry.fat_offset + geometry.fat_size]
    cluster_limit = _fat12_data_cluster_count(geometry) + 2
    directory_clusters = set()
    files = []
    attribute_offsets = []
    # Each directory is represented by its byte ranges in physical cluster
    # order. Keeping the mapping supports fragmented directory chains.
    pending = [([(geometry.root_offset, geometry.root_size)], 0)]
    while pending:
        ranges, parent_cluster = pending.pop()
        directory = b"".join(data[start:start + size] for start, size in ranges)
        for entry in _iter_fat_directory_entries(directory):
            attr = entry["attr"]
            if attr & 0x08:
                continue
            if attr & 0xC0:
                raise FloppyImageError(failure)
            relative_offset = entry["offset"]
            for start, size in ranges:
                if relative_offset < size:
                    if attr & 0x06:
                        attribute_offsets.append(start + relative_offset + 11)
                    break
                relative_offset -= size
            if not attr & 0x10:
                files.append(entry)
                continue

            first_cluster = entry["cluster"]
            cluster = first_cluster
            child_ranges = []
            while True:
                if not 2 <= cluster < min(cluster_limit, 0xFF0) or cluster in directory_clusters:
                    raise FloppyImageError(failure)
                directory_clusters.add(cluster)
                child_ranges.append((_cluster_offset(geometry, cluster), geometry.cluster_size))
                next_cluster = _fat12_next_cluster(fat, cluster)
                if next_cluster >= 0xFF8:
                    break
                cluster = next_cluster
            first_offset = child_ranges[0][0]
            dot = data[first_offset:first_offset + 32]
            dotdot = data[first_offset + 32:first_offset + 64]
            if (
                dot[:11] != b".          " or not dot[11] & 0x10
                or _u16le(dot, 26) != first_cluster
                or dotdot[:11] != b"..         " or not dotdot[11] & 0x10
                or _u16le(dotdot, 26) != parent_cluster
            ):
                raise FloppyImageError(failure)
            pending.append((child_ranges, first_cluster))

    if directory_clusters:
        for entry in files:
            try:
                clusters = _fat12_cluster_chain(fat, entry["cluster"], entry["size"], geometry)
            except FloppyImageError as exc:
                raise FloppyImageError(failure) from exc
            if directory_clusters.intersection(clusters):
                raise FloppyImageError(failure)
    if not attribute_offsets:
        return data
    result = bytearray(data)
    for offset in attribute_offsets:
        result[offset] &= ~0x06
    return bytes(result)


def _fat12_contiguous_file_bytes(data, geometry, first_cluster, size):
    if size <= 0:
        return b""
    _validate_fat12_data_cluster(geometry, first_cluster)
    offset = _cluster_offset(geometry, first_cluster)
    end = offset + size
    if offset < geometry.data_offset or end > min(len(data), geometry.total_size):
        raise _Fat12ClusterBoundsError(
            "A file points outside the floppy data area; the FAT directory is corrupt. Use Recover Damaged Image."
        )
    return data[offset:end]


def _fat12_file_allocation(data, geometry, fat, entry, parent_path=""):
    """Return a full FAT chain, or an explicitly inferred root MDR allocation."""
    try:
        return _fat12_cluster_chain(
            fat, entry["cluster"], entry["size"], geometry, include_allocated_tail=True,
        ), ""
    except _Fat12ClusterBoundsError:
        raise
    except _Fat12CorruptionError as exc:
        # A neighboring MDR filename cannot authorize guesses about this file.
        # Only known MDR root files on supported layouts use this convention;
        # long names must not disguise an unrelated file behind an MDR alias.
        if (parent_path or entry["attr"] & 0x18 or entry["size"] <= 0
                or not electone_mdr_to_midi.MDR_FILE_RE.fullmatch(entry["short_name"])
                or not electone_mdr_to_midi.MDR_FILE_RE.fullmatch(entry["name"])
                or geometry not in tuple(_fat12_geometry_from_electone_mdr_geometry(candidate)
                                         for candidate in electone_mdr_to_midi.MDR_GEOMETRIES)):
            raise
        _fat12_contiguous_file_bytes(data, geometry, entry["cluster"], entry["size"])
        count = allocated_size(entry["size"], geometry.cluster_size) // geometry.cluster_size
        return range(entry["cluster"], entry["cluster"] + count), str(exc)


def _collect_fat12_listing_entries(data, geometry, fat, directory_bytes, parent_path="", *, payloads=None):
    entries = []
    cluster_owners = {}
    metadata_directories = _fat12_windows_metadata_directories(directory_bytes) if not parent_path else set()

    def claim_clusters(clusters, path):
        for cluster in clusters:
            _validate_fat12_data_cluster(geometry, cluster)
            if cluster in cluster_owners:
                raise _Fat12CorruptionError(
                    f"FAT12 cluster {cluster} is shared by {cluster_owners[cluster]!r} and {path!r}; "
                    "the disk or image is corrupt (cross-linked allocations). Use Recover Damaged Image."
                )
            cluster_owners[cluster] = path

    # Preserve depth-first order without using Python recursion for damaged or
    # unusually deep directory trees. All allocated clusters, including unused
    # file-chain tails, must have a unique owner across the complete traversal.
    pending = [(iter(_iter_fat_directory_entries(directory_bytes)), parent_path)]
    while pending:
        directory_entries, parent_path = pending[-1]
        entry = next(directory_entries, None)
        if entry is None:
            pending.pop()
            continue
        attr = entry["attr"]
        image_path = entry["name"] if not parent_path else f"{parent_path}/{entry['name']}"
        image_path = _normalize_image_path(image_path)
        if attr & 0x08:
            continue
        if attr & 0x10:
            clusters = _fat12_cluster_chain_from_start(fat, entry["cluster"], geometry)
            claim_clusters(clusters, image_path)
            child_dir = _read_cluster_chain_from_image(
                data, geometry, clusters, len(clusters) * geometry.cluster_size,
            )
            pending.append((iter(_iter_fat_directory_entries(child_dir)), image_path))
            continue

        cluster_chain, allocation_note = _fat12_file_allocation(data, geometry, fat, entry, parent_path)
        packed_size = len(cluster_chain) * geometry.cluster_size
        claim_clusters(cluster_chain, image_path)
        if payloads is not None:
            if image_path in payloads:
                raise AmbiguousDosFilenameError(f"Ambiguous DOS filename in {image_path}; no file was selected.")
            payloads[image_path] = _read_cluster_chain_from_image(data, geometry, cluster_chain, entry["size"])
        if _is_windows_volume_metadata_path(image_path, metadata_directories):
            continue
        entries.append(
            ImageEntry(
                path=image_path,
                size=entry["size"],
                packed_size=packed_size,
                attributes=f"{attr:02X}",
                modified_time=entry.get("modified_time"),
                short_name_bytes=entry["short_name_bytes"],
                allocation_source="mdr_contiguous" if allocation_note else "fat12_chain",
                allocation_note=allocation_note,
            )
        )
    return entries


def _fat12_copy_records(data, geometry):
    """Keep mirror identities intact; never combine contradictory FAT sectors."""
    boot_geometry = _geometry_from_boot_sector(data[:512])
    media_descriptor = data[21] if boot_geometry == geometry and len(data) > 21 and data[21] >= 0xF0 else None
    for index in range(geometry.num_fats):
        offset = geometry.fat_offset + index * geometry.fat_size
        fat = bytes(data[offset:offset + geometry.fat_size])
        signature_valid = (
            len(fat) == geometry.fat_size and fat[0] >= 0xF0
            and _fat_signature_at(fat, 0, media_descriptor if media_descriptor is not None else fat[0])
        )
        yield index, fat, signature_valid


def _fat12_allocation_signature(fat, geometry):
    # Ignore bytes outside the actual data-cluster map and equivalent EOC
    # markers. Unreferenced allocations still matter for safe future writes.
    return tuple(
        0xFFF if value >= 0xFF8 else value
        for value in (_fat12_next_cluster(fat, cluster)
                      for cluster in range(2, _fat12_data_cluster_count(geometry) + 2))
    )


def _select_fat12_copy(data, geometry, root_dir, *, diagnostics=None, unreadable_ranges=(), directory_reader=None):
    """Select an unambiguous map, recording MDR inference separately from valid chains."""
    records = list(_fat12_copy_records(data, geometry))
    valid = []
    errors = []
    checked = {}
    inferred = {}
    for index, fat, signature_valid in records:
        offset = geometry.fat_offset + index * geometry.fat_size
        if any(start < offset + geometry.fat_size and start + size > offset
               for start, size in unreadable_ranges):
            errors.append(f"FAT {index + 1}: contains unreadable sectors")
            continue
        if not signature_valid:
            errors.append(f"FAT {index + 1}: invalid allocation-table signature")
            continue
        if fat not in checked:
            try:
                if directory_reader is not None:
                    directory_reader(fat)
                entries = _collect_fat12_listing_entries(data, geometry, fat, root_dir)
                inferred[fat] = [entry.path for entry in entries if entry.allocation_source == "mdr_contiguous"]
                checked[fat] = None
            except (FloppyOperationCancelled, _FloppyReadStalled):
                raise
            except FloppyImageError as exc:
                checked[fat] = exc
        error = checked[fat]
        if error is not None:
            errors.append(f"FAT {index + 1}: {error}")
        else:
            valid.append((index, fat))
    details = {
        "fat_copies_checked": len(records),
        "fat_copies_structurally_valid": [index + 1 for index, fat in valid if not inferred[fat]],
        "fat_copies_mdr_compatible": [index + 1 for index, fat in valid if inferred[fat]],
        "fat_contiguous_fallback_files": [],
        "fat_copy_errors": errors,
    }
    if isinstance(diagnostics, dict):
        diagnostics.update(details)
    if not valid:
        raise _Fat12CorruptionError(
            "No FAT12 copy has a valid allocation table and complete file/directory chains; "
            "the image is corrupt. Use Recover Damaged Image. " + " ".join(errors)
        )
    selected_index, selected_fat = valid[0]
    signature = _fat12_allocation_signature(selected_fat, geometry)
    if any(_fat12_allocation_signature(fat, geometry) != signature for _index, fat in valid[1:]):
        if isinstance(diagnostics, dict):
            diagnostics["fat_copies_conflict"] = True
        raise _Fat12CorruptionError(
            "The FAT12 copies contain conflicting allocation chains and more than one copy appears valid. "
            "APS cannot safely choose file contents or free space. Use Recover Damaged Image."
        )
    note = ""
    if len(valid) != len(records):
        note = (
            f"Selected FAT {selected_index + 1}; the other allocation-table copy is damaged. "
            "The original image was not changed."
        )
    if isinstance(diagnostics, dict):
        diagnostics.update(fat_selected_copy=selected_index + 1, fat_copies_conflict=False, fat_selection_note=note)
        diagnostics["fat_contiguous_fallback_files"] = inferred[selected_fat]
    return selected_fat, note


def _read_fat12_image_context(img_path, *, diagnostics=None, unreadable_ranges=()):
    with open(img_path, "rb") as handle:
        data = handle.read()

    geometry = _geometry_from_boot_sector(data[:_YAMAHA_BYTES_PER_SECTOR])
    if geometry is None:
        mdr_geometry = electone_mdr_to_midi.infer_mdr_geometry(data)
        if mdr_geometry is not None:
            geometry = _fat12_geometry_from_electone_mdr_geometry(mdr_geometry)
        else:
            raise FloppyImageError(
                "Could not parse a FAT12 boot sector in this image. "
                "The file may not be an IBM/Yamaha floppy image, or it may need to be read with Greaseweazle first."
            )
    if len(data) < geometry.total_size:
        raise FloppyImageError(
            "The floppy image ended before the FAT12 data area was complete. "
            "The image appears truncated or the selected disk format is wrong."
        )

    root_dir = data[geometry.root_offset:geometry.root_offset + geometry.root_size]
    if len(root_dir) != geometry.root_size:
        raise FloppyImageError("Could not read the FAT12 root directory from this image; the image may be corrupt.")

    fat, _note = _select_fat12_copy(
        data, geometry, root_dir, diagnostics=diagnostics, unreadable_ranges=unreadable_ranges,
    )
    return data, geometry, fat, root_dir


def _read_fat12_image_listing(img_path, *, diagnostics=None):
    data, geometry, fat, root_dir = _read_fat12_image_context(img_path, diagnostics=diagnostics)
    entries = _collect_fat12_listing_entries(data, geometry, fat, root_dir)
    free_clusters = sum(
        1
        for cluster in range(2, _fat12_data_cluster_count(geometry) + 2)
        if _fat12_next_cluster(fat, cluster) == 0
    )
    entries.sort(key=lambda item: item.path.lower())
    return ImageListing(
        entries=entries,
        free_space=free_clusters * geometry.cluster_size,
        cluster_size=geometry.cluster_size,
    )


def _split_image_path_components(image_path):
    return [part for part in _normalize_image_path(image_path).split("/") if part]


def _find_fat12_entry(directory_bytes, name, *, original_path):
    # Volume labels can share a raw name with a file or directory.
    entries = [entry for entry in _iter_fat_directory_entries(directory_bytes)
               if not entry["attr"] & 0x08]
    raw = _oem_short_name_bytes(name)
    exact = [entry for entry in entries if raw is not None and entry["short_name_bytes"] == raw]
    if not exact:
        exact = [entry for entry in entries if name in (entry["name"], entry["short_name"])]
    matches = exact or [entry for entry in entries if dos_filename_key(name) in
                        {dos_filename_key(entry["name"]), dos_filename_key(entry["short_name"])}]
    if len(matches) > 1:
        raise AmbiguousDosFilenameError(f"Ambiguous DOS filename in {original_path}; no file was selected.")
    return matches[0] if matches else None


def _locate_fat12_entry(data, geometry, fat, directory_bytes, path_parts, *, original_path):
    if not path_parts:
        raise FloppyImageError(f"Could not extract {original_path} from image: invalid image path.")

    entry = _find_fat12_entry(directory_bytes, path_parts[0], original_path=original_path)
    if entry is not None:
        if len(path_parts) == 1:
            return entry
        if not (entry["attr"] & 0x10):
            raise FloppyImageError(
                f"Could not extract {original_path} from image: {entry['name']} is not a directory."
            )
        child_dir = _read_directory_chain_from_image(data, geometry, fat, entry["cluster"])
        return _locate_fat12_entry(
            data,
            geometry,
            fat,
            child_dir,
            path_parts[1:],
            original_path=original_path,
        )

    raise FloppyImageError(f"Could not extract {original_path} from image: file was not found.")


def _fat12_directory_slots(img_path, directory_path):
    """Return directory bytes and physical slot offsets, including fragmented folders."""
    data, geometry, fat, directory = _read_fat12_image_context(img_path)
    offsets = [geometry.root_offset + pos for pos in range(0, len(directory), 32)]
    for part in _split_image_path_components(directory_path):
        entry = _find_fat12_entry(directory, part, original_path=directory_path)
        if entry is None:
            raise FloppyImageError(f"Could not find {directory_path} in the working image.")
        if not entry["attr"] & 0x10:
            raise FloppyImageError(f"Invalid image directory in {directory_path}.")
        clusters = _fat12_cluster_chain_from_start(fat, entry["cluster"], geometry)
        directory = _read_directory_chain_from_image(data, geometry, fat, entry["cluster"])
        offsets = [_cluster_offset(geometry, cluster) + pos
                   for cluster in clusters for pos in range(0, geometry.cluster_size, 32)]
    return directory, offsets


def _clear_fat12_file_protection(img_path, image_path):
    """Clear protection on one entry in a caller-owned working image only."""
    parts = _split_image_path_components(image_path)
    if not parts:
        raise FloppyImageError("Invalid image file path.")
    directory, offsets = _fat12_directory_slots(img_path, "/".join(parts[:-1]))
    entry = _find_fat12_entry(directory, parts[-1], original_path=image_path)
    if entry is None:
        raise FloppyImageError(f"Could not find {image_path} in the working image.")
    if entry["attr"] & 0x07:
        with open(img_path, "r+b") as handle:
            handle.seek(offsets[entry["offset"] // 32] + 11)
            handle.write(bytes([entry["attr"] & ~0x07]))


def _ensure_fat12_renamed_spelling(img_path, image_path, cancel_callback=None):
    """Verify a renamed entry, repairing short-name case bits in a private image."""
    parts = _split_image_path_components(image_path)
    failure = f"Could not rename file in image: the resulting filename differs from {image_path}."
    if not parts:
        raise FloppyImageError(failure)
    _raise_if_cancelled(cancel_callback)
    parent, name = "/".join(parts[:-1]), parts[-1]
    directory, offsets = _fat12_directory_slots(img_path, parent)
    entry = _find_fat12_entry(directory, name, original_path=image_path)
    if entry is None or entry["attr"] & 0x08:
        raise FloppyImageError(failure)
    if entry["name"] == name:
        return
    # Some mren versions carry the source's case bits into the renamed entry.
    # Fix only a spelling representable by those two bits; keep the alias,
    # payload, allocation, timestamps and protection flags intact.
    if entry["long_name"]:
        raise FloppyImageError(failure)
    flags = next((flags for flags in (0, 0x08, 0x10, 0x18)
                  if _decode_dos_directory_name(entry["short_name_bytes"], flags) == name), None)
    if flags is None:
        raise FloppyImageError(failure)
    position = entry["offset"]
    _raise_if_cancelled(cancel_callback)
    with open(img_path, "r+b") as handle:
        handle.seek(offsets[position // 32] + 12)
        handle.write(bytes([(directory[position + 12] & ~0x18) | flags]))
    _raise_if_cancelled(cancel_callback)
    directory, _ = _fat12_directory_slots(img_path, parent)
    corrected = _find_fat12_entry(directory, name, original_path=image_path)
    if corrected is None or corrected["name"] != name:
        raise FloppyImageError(failure)


def _oem_short_name_bytes(name):
    """Encode only lossless DOS short names; leave long filenames to mtools."""
    try:
        stem, separator, extension = name.partition(".")
        stem, extension = stem.encode("cp850"), extension.encode("cp850")
    except UnicodeEncodeError:
        return None
    if not 1 <= len(stem) <= 8 or len(extension) > 3 or (separator and not extension):
        return None
    raw = stem.ljust(8, b" ") + extension.ljust(3, b" ")
    if raw.startswith(b"\xe5"):
        raw = b"\x05" + raw[1:]
    if not _entry_name_looks_plausible(raw) or _decode_dos_directory_name(raw) != name:
        return None
    return raw


def _fat12_edit_payloads(img_path):
    """Capture every file in one validated FAT traversal, including unedited neighbors."""
    data, geometry, fat, root = _read_fat12_image_context(img_path)
    payloads = {}
    _collect_fat12_listing_entries(data, geometry, fat, root, payloads=payloads)
    return payloads


def _verify_image_edits(img_path, expected):
    actual = _fat12_edit_payloads(img_path)
    if actual.keys() != expected.keys():
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        raise FloppyImageError(
            f"Image edit verification failed: missing files {missing}; unexpected files {extra}."
        )
    for path, payload in expected.items():
        if actual[path] != payload:
            raise FloppyImageError(f"Image edit verification failed: contents differ for {path}.")


def _resolve_fat12_edit_path(img_path, path, *, new_leaf=False):
    """Return the displayed path and an unambiguous literal mtools path.

    VFAT names may contain mtools patterns such as [12]. Resolve every
    existing component, including parents, before passing it to the tool.
    A new destination leaf retains the spelling requested by the caller.
    """
    data, geometry, fat, directory = _read_fat12_image_context(img_path)
    display, aliases = [], []
    parts = _split_image_path_components(path)
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        entries = [entry for entry in _iter_fat_directory_entries(directory) if not entry["attr"] & 0x08]

        def matches(name):
            key = dos_filename_key(name)
            return [item for item in entries if key in (
                dos_filename_key(item["name"]), dos_filename_key(item["short_name"])
            )]

        found = matches(part)
        if len(found) > 1:
            raise AmbiguousDosFilenameError(f"Ambiguous DOS filename in {path}; no file was selected.")
        if last and new_leaf:
            display.append(part)
            aliases.append(part)
            break
        if not found:
            raise FloppyImageError(f"Could not find {path} in the working image.")
        entry = found[0]
        alias = entry["short_name"] if entry["long_name"] else part
        if any(char in alias for char in "*?[]") or (alias != part and len(matches(alias)) != 1):
            raise AmbiguousDosFilenameError(f"Ambiguous DOS filename in {path}; no file was selected.")
        display.append(entry["name"])
        aliases.append(alias)
        if not last:
            if not entry["attr"] & 0x10:
                raise FloppyImageError(f"Invalid image directory in {path}.")
            directory = _read_directory_chain_from_image(data, geometry, fat, entry["cluster"])
    return "/".join(display), "/".join(aliases)


@contextmanager
def _ascii_mtools_image_paths(img_path, paths, *, new_destination=False):
    """Temporarily alias OEM short names in a caller-owned image.

    Native Windows mtools receives narrow argv: Unicode box-drawing characters
    can turn into ASCII punctuation before mtools even sees them. Keep those
    bytes inside FAT directory records and pass only ASCII aliases to the tool.
    Locate surviving aliases again afterward because mcopy/mren can move slots.
    """
    # Physical floppy writes use their existing device-specific path. Temporary
    # directory aliases belong only in regular image files.
    if not os.path.isfile(img_path):
        yield paths
        return
    # Exact native extraction is safe for Foo.FIL alongside FOO.FIL, but
    # mtools can select both records. A replacement must reject this before
    # deleting either one, or its later copy can overwrite the remaining file.
    paths = [
        _resolve_fat12_edit_path(img_path, path, new_leaf=new_destination and index == len(paths) - 1)[1]
        for index, path in enumerate(paths)
    ]
    if all(path.isascii() for path in paths):
        yield paths
        return
    aliases = {}
    staged = []
    reserved = {dos_filename_key(part) for path in paths for part in _split_image_path_components(path)}
    try:
        translated = []
        for path in paths:
            parts = []
            for part in _split_image_path_components(path):
                parent = "/".join(parts)
                key = (parent, part)
                if key in aliases:
                    parts.append(aliases[key])
                    continue
                raw = _oem_short_name_bytes(part) if not part.isascii() else None
                if raw is None:
                    parts.append(part)
                    continue
                directory, offsets = _fat12_directory_slots(img_path, parent)
                entries = list(_iter_fat_directory_entries(directory))
                entry = _find_fat12_entry(directory, part, original_path=path)
                if entry is not None and entry["long_name"]:
                    # A VFAT name has separate UTF-16 records; this workaround
                    # is for OEM-only directory records.
                    parts.append(part)
                    continue
                occupied = reserved | {dos_filename_key(name) for item in entries
                                       for name in (item["name"], item["short_name"])}
                counter = 0
                while (alias := f"APS{counter:05X}.TMP") in occupied:
                    counter += 1
                reserved.add(alias)
                case_flags = 0
                if entry is not None:
                    pos = entry["offset"]
                    raw = directory[pos:pos + 11]
                    case_flags = directory[pos + 12]
                    with open(img_path, "r+b") as handle:
                        handle.seek(offsets[pos // 32])
                        handle.write(_oem_short_name_bytes(alias))
                        handle.seek(offsets[pos // 32] + 12)
                        handle.write(b"\x00")
                staged.append((parent, alias, raw, case_flags))
                aliases[key] = alias
                parts.append(alias)
            translated.append("/".join(parts))
        yield translated
    finally:
        for parent, alias, raw, case_flags in reversed(staged):
            directory, offsets = _fat12_directory_slots(img_path, parent)
            entry = next((item for item in _iter_fat_directory_entries(directory)
                          if item["short_name"] == alias), None)
            if entry is not None:
                with open(img_path, "r+b") as handle:
                    handle.seek(offsets[entry["offset"] // 32])
                    handle.write(raw)
                    handle.seek(offsets[entry["offset"] // 32] + 12)
                    handle.write(bytes([case_flags]))


def _run_mtools_image_command(command_runner, args, message, cancel_callback=None):
    img_path = args[args.index("-i") + 1]
    path_indices = [index for index, arg in enumerate(args) if str(arg).startswith("::/")]
    paths = [args[index][3:] for index in path_indices]
    # mdel has only a source. mcopy and mren take a source and destination.
    new_destination = len(args) > args.index("-i") + 3 and path_indices[-1] == len(args) - 1
    with _ascii_mtools_image_paths(img_path, paths, new_destination=new_destination) as translated:
        args = list(args)
        for index, path in zip(path_indices, translated):
            args[index] = mtools_path(path)
        return command_runner(args, message, cancel_callback=cancel_callback)


def _copy_prepared_floppy_file(
    source, destination, cancel_callback=None, *, created_callback=None, check_target=None,
):
    """Check the inserted media before creation and each unbuffered write."""
    def check():
        _raise_if_cancelled(cancel_callback)
        if check_target is not None:
            check_target()

    _raise_if_cancelled(cancel_callback)
    with open(source, "rb") as incoming:
        check()
        # A failed media check must not flush buffered payloads on close.
        with open(destination, "xb", buffering=0) as outgoing:
            if created_callback is not None:
                created_callback()
            while True:
                chunk = incoming.read(64 * 1024)
                check()
                if not chunk:
                    break
                if outgoing.write(chunk) != len(chunk):
                    raise OSError("The floppy file was not written completely.")
    check()


def _read_fat12_file_bytes(img_path, image_path):
    normalized_path = _normalize_image_path(image_path)
    path_parts = _split_image_path_components(normalized_path)
    data, geometry, fat, root_dir = _read_fat12_image_context(img_path)
    entry = _locate_fat12_entry(
        data,
        geometry,
        fat,
        root_dir,
        path_parts,
        original_path=normalized_path,
    )
    if entry["attr"] & 0x10:
        raise FloppyImageError(f"Could not extract {normalized_path} from image: path is a directory.")
    clusters, _allocation_note = _fat12_file_allocation(data, geometry, fat, entry, "/".join(path_parts[:-1]))
    return _read_cluster_chain_from_image(data, geometry, clusters, entry["size"])


def _fat12_chain_starts(fat, geometry):
    data_clusters = _fat12_data_cluster_count(geometry)
    used = []
    referenced = set()
    for cluster in range(2, data_clusters + 2):
        next_cluster = _fat12_next_cluster(fat, cluster)
        if next_cluster == 0:
            continue
        used.append(cluster)
        if 2 <= next_cluster < 0xFF0:
            referenced.add(next_cluster)
    return [cluster for cluster in used if cluster not in referenced]


def _dos_directory_entry(name_bytes, first_cluster, size, attr=0x20):
    entry = bytearray(32)
    entry[0:11] = bytes(name_bytes)[:11].ljust(11, b" ")
    entry[11] = attr & 0xFF
    entry[26:28] = int(first_cluster).to_bytes(2, "little")
    entry[28:32] = max(0, min(int(size), 0xFFFFFFFF)).to_bytes(4, "little")
    return bytes(entry)


def _reconstructed_eseq_file_size(payload):
    """Recover a file boundary within a FAT chain or a bounded carve candidate."""
    stream_start = _eseq_event_stream_start(payload)
    if is_clavinova_mda_bytes(payload):
        # MDA has a shorter header. 0xFFFF is part of its signature, and
        # 0x1F stores the total length including the header.
        total = int.from_bytes(payload[0x1F:0x23], "little")
        if stream_start < total <= len(payload):
            return total
        try:
            return _validated_eseq_stop(payload, stream_start)
        except EseqConversionError:
            # Neither field nor stream establishes a boundary. Never carve
            # the rest of the disk as an MDA file.
            return 0
    try:
        legacy_end = _legacy_eseq_recovery_end(payload, stream_start)
    except EseqConversionError:
        # Preserve damaged legacy evidence; unreliable lengths must not turn an
        # invalid command stream into an apparently complete shorter song.
        return len(payload)
    if legacy_end is not None:
        return legacy_end
    declared_sizes = (
        int.from_bytes(payload[3:7], "little"),
        stream_start + int.from_bytes(payload[0x1F:0x23], "little"),
    )
    candidates = [size for size in declared_sizes if stream_start < size <= len(payload)]

    # Some Yamaha headers undercount the file by eight bytes or saturate at
    # 0xFFFF. An F2 at an opcode boundary can establish the complete stream,
    # including a valid trailer beyond either declared length. Do not search
    # blindly for F2: it can also occur inside a SysEx payload.
    pos = stream_start
    while pos < len(payload):
        status = payload[pos]
        pos += 1
        if status == 0xF2:
            candidates.append(pos)
            break
        if status < 0x80 or status == 0xF6:
            continue
        if status == 0xF0:
            while pos < len(payload):
                byte = payload[pos]
                pos += 1
                if byte in (0xF3, 0xF4):
                    pos += 1 if byte == 0xF3 else 2
                elif byte == 0xF7:
                    break
            else:
                break
            if pos > len(payload):
                break
            continue
        if status in (0xF1, 0xF3, 0xFF) or status >> 4 in (0xC, 0xD):
            operands = 1
        elif status in (0xF4, 0xF9, 0xFB) or 0x80 <= status < 0xF0:
            operands = 2
        else:
            break
        if pos + operands > len(payload):
            break
        pos += operands

    return max(candidates) if candidates else len(payload)


def _reconstruct_yamaha_root_dir_from_pianodir(data):
    if len(data) != _YAMAHA_TOTAL_SIZE:
        return None

    geometry = _yamaha_720_geometry()
    candidates = []
    checked = set()
    for _index, fat, signature_valid in _fat12_copy_records(data, geometry):
        if not signature_valid or fat in checked:
            continue
        checked.add(fat)
        try:
            root = _reconstruct_yamaha_root_dir_with_fat(data, geometry, fat)
            if root is None:
                continue
            # A catalog match alone does not establish independent ownership:
            # reject overlapping songs and catalog/file cross-links as well.
            _collect_fat12_listing_entries(data, geometry, fat, root)
            chains = tuple(
                tuple(_fat12_cluster_chain(
                    fat, entry["cluster"], entry["size"], geometry, include_allocated_tail=True,
                ))
                for entry in _iter_fat_directory_entries(root)
            )
        except _Fat12RecoveryAmbiguityError:
            # A usable mirror cannot resolve conflicting catalog matches
            # already found within another allocation table.
            raise
        except FloppyImageError:
            continue
        candidates.append((root, chains))

    if not candidates:
        return None
    selected = candidates[0]
    if any(candidate != selected for candidate in candidates[1:]):
        raise _Fat12RecoveryAmbiguityError(
            "The FAT12 copies reconstruct conflicting PIANODIR/song maps. "
            "APS cannot safely rebuild the root directory or choose song contents."
        )
    return selected[0]


def _reconstruct_yamaha_root_dir_with_fat(data, geometry, fat):
    """Reconstruct one complete catalog using a single allocation-table copy."""
    chain_starts = _fat12_chain_starts(fat, geometry)
    catalogs = []
    for cluster in chain_starts:
        offset = _cluster_offset(geometry, cluster)
        if data[offset:offset + len(PIANODIR_HEADER)] != PIANODIR_HEADER:
            continue
        try:
            chain = _fat12_cluster_chain(fat, cluster, PIANODIR_TARGET_FILE_SIZE, geometry)
            payload = _read_cluster_chain_from_image(data, geometry, chain, PIANODIR_TARGET_FILE_SIZE)
        except FloppyImageError:
            continue
        catalogs.append((cluster, payload))
    if not catalogs:
        return None
    pianodir_cluster, pianodir_bytes = catalogs[0]
    if any(payload != pianodir_bytes for _cluster, payload in catalogs[1:]):
        raise _Fat12RecoveryAmbiguityError(
            "Ambiguous PIANODIR.FIL recovery: allocated catalog chains contain different contents. "
            "APS cannot safely rebuild the root directory. Keep the original image for manual recovery."
        )

    entries = [_dos_directory_entry(b"PIANODIRFIL", pianodir_cluster, PIANODIR_TARGET_FILE_SIZE)]
    used_starts = {pianodir_cluster}
    max_records = (PIANODIR_TARGET_FILE_SIZE - len(PIANODIR_HEADER)) // PIANODIR_TRACK_SIZE
    for slot in range(max_records):
        record_offset = len(PIANODIR_HEADER) + slot * PIANODIR_TRACK_SIZE
        record = pianodir_bytes[record_offset:record_offset + PIANODIR_TRACK_SIZE]
        if not record or not record.strip(b"\x00"):
            continue
        name_bytes = record[0:11]
        if not name_bytes.strip():
            continue

        matches = []
        for cluster in chain_starts:
            if cluster in used_starts:
                continue
            offset = _cluster_offset(geometry, cluster)
            if data[offset + 7:offset + 15] != b"COM-ESEQ":
                continue
            if data[offset + 0x27:offset + 0x77] != record:
                continue
            try:
                chain = _fat12_cluster_chain_from_start(fat, cluster, geometry)
                allocated = len(chain) * geometry.cluster_size
                payload = _read_cluster_chain_from_image(data, geometry, chain, allocated)
            except FloppyImageError:
                continue
            # Compare every recoverable song byte, excluding allocation slack.
            # Catalog metadata alone cannot distinguish an older performance
            # left in an orphaned chain from the intended song.
            if not is_clavinova_mda_bytes(payload):
                matches.append((cluster, payload[:_reconstructed_eseq_file_size(payload)]))

        if not matches:
            # A partially readable copy must not compete with a mirror that
            # still accounts for every catalog song.
            return None
        matched_cluster, matched_payload = matches[0]
        if any(payload != matched_payload for _cluster, payload in matches[1:]):
            raise _Fat12RecoveryAmbiguityError(
                f"Ambiguous recovery for {_decode_dos_directory_name(name_bytes)}: "
                "allocated song chains match the same PIANODIR record but contain different contents. "
                "APS cannot safely choose a song. Keep the original image for manual recovery."
            )
        entries.append(_dos_directory_entry(name_bytes, matched_cluster, len(matched_payload)))
        used_starts.add(matched_cluster)

    if len(entries) <= 1:
        return None

    root_dir = bytearray(geometry.root_size)
    cursor = 0
    for entry in entries[:geometry.root_entries]:
        root_dir[cursor:cursor + 32] = entry
        cursor += 32
    return bytes(root_dir)


def _read_floppy_directory_sectors(device, ranges, *, sector_size, label,
                                   cancel_callback=None, allow_incomplete=False, cache=None):
    """Read only through a terminator observed in successfully acquired bytes."""
    directory = bytearray(sum(size for _offset, size in ranges))
    requested = []
    unreadable = []
    position = 0
    for offset, size in ranges:
        for relative in range(0, size, sector_size):
            _raise_if_cancelled(cancel_callback)
            length = min(sector_size, size - relative)
            start = offset + relative
            if cache is not None and start in cache:
                sector, bad = cache[start]
            else:
                sector, bad = _read_device_best_effort(
                    device, start, length, label, sector_size=sector_size,
                    cancel_callback=cancel_callback,
                )
                if cache is not None:
                    cache[start] = (sector, bad)
            requested.append((start, length))
            unreadable.extend(bad)
            if bad and not allow_incomplete:
                raise FastFloppyReadError(
                    f"The {label} contains unreadable sectors. "
                    "Use Read Floppy with Start in recovery mode; an ordinary read cannot omit directory entries."
                )
            directory[position:position + length] = sector
            position += length
            # Zero-filled failed reads do not establish the directory end.
            if not bad and any(sector[index] == 0 for index in range(0, len(sector), 32)):
                return bytes(directory), requested, unreadable
    return bytes(directory), requested, unreadable


def _acquire_floppy_subdirectories(device, data, geometry, fat, root_dir, *,
                                  cancel_callback=None, allow_incomplete=False, cache=None,
                                  acquired_ranges=None, include_windows_metadata=False):
    """Acquire a directory graph while validating ownership of whole chains."""
    owners = {}
    file_entries = []
    requested = []
    unreadable = []
    root_entries = (_iter_fat_directory_entries(root_dir) if include_windows_metadata
                    else _iter_root_file_entries(root_dir))
    metadata_directories = _fat12_windows_metadata_directories(root_dir)
    pending = [(iter(root_entries), "")]
    while pending:
        _raise_if_cancelled(cancel_callback)
        entries, parent = pending[-1]
        entry = next(entries, None)
        if entry is None:
            pending.pop()
            continue
        if entry["attr"] & 0x08:
            continue
        path = entry["name"] if not parent else f"{parent}/{entry['name']}"
        is_directory = bool(entry["attr"] & 0x10)
        clusters = (
            _fat12_cluster_chain_from_start(fat, entry["cluster"], geometry)
            if is_directory else _fat12_cluster_chain(
                fat, entry["cluster"], entry["size"], geometry, include_allocated_tail=True,
            )
        )
        for cluster in clusters:
            if cluster in owners:
                raise _Fat12CorruptionError(
                    f"FAT12 cluster {cluster} is shared by {owners[cluster]!r} and {path!r}; "
                    "the disk or image is corrupt (cross-linked allocations). Use Recover Damaged Image."
                )
            owners[cluster] = path
        if not include_windows_metadata and _is_windows_volume_metadata_path(path, metadata_directories):
            continue
        if not is_directory:
            file_entries.append({**entry, "name": path})
            continue
        ranges = [(_cluster_offset(geometry, cluster), geometry.cluster_size) for cluster in clusters]
        directory, reads, bad = _read_floppy_directory_sectors(
            device, ranges, sector_size=geometry.bytes_per_sector,
            label=f"floppy directory {path}", cancel_callback=cancel_callback,
            allow_incomplete=allow_incomplete, cache=cache,
        )
        requested.extend(reads)
        unreadable.extend(bad)
        read_offsets = {offset for offset, _length in reads}
        cursor = 0
        for offset, size in ranges:
            for relative in range(0, size, geometry.bytes_per_sector):
                start = offset + relative
                if start in read_offsets:
                    length = min(geometry.bytes_per_sector, size - relative)
                    position = cursor + relative
                    data[start:start + length] = directory[position:position + length]
                    if acquired_ranges is not None:
                        acquired_ranges.append((start, length))
            cursor += size
        pending.append((iter(_iter_fat_directory_entries(directory)), path))
    return file_entries, requested, unreadable


def _floppy_required_file_sector_runs(file_chains, geometry):
    sectors = set()
    sector_size = geometry.bytes_per_sector
    for entry, clusters in file_chains:
        remaining = entry["size"]
        for cluster in clusters:
            length = min(remaining, geometry.cluster_size)
            first = _cluster_offset(geometry, cluster) // sector_size
            sectors.update(range(first, first + (length + sector_size - 1) // sector_size))
            remaining -= length
    runs = []
    for sector in sorted(sectors):
        if runs and sector == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], sector)
        else:
            runs.append((sector, sector))
    return [(start * sector_size, (end - start + 1) * sector_size) for start, end in runs]


USB_FLOPPY_720K_READ_GUIDANCE = (
    "If this is a 720 KB (2DD) floppy, check that your USB floppy drive explicitly supports "
    "reading 720 KB disks. Some drives only support 1.44 MB (2HD) disks. If possible, try a "
    "known-good 720 KB disk or a drive known to read 720 KB disks."
)


def _read_floppy_device_fast_image(device_path, output_path, size_bytes, progress_callback=None, cancel_callback=None, *, diagnostics=None, allow_incomplete=False):
    # Keep read evidence even when the caller does not request a diagnostic report.
    # A reported capacity and zero-filled failed reads cannot establish a format.
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics["selected_capacity_bytes"] = int(size_bytes or 0)
    try:
        device = _open_block_device_for_read(device_path)
    except FloppyImageError as exc:
        raise FastFloppyReadError(str(exc), fallback_allowed=False) from exc
    device = _DiagnosticReadDevice(device, diagnostics)
    try:
        fallback_allowed = False
        try:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 0, 100, "Fast floppy read: checking boot sector and FAT...", read_phase="inspect")
            sector0 = _try_read_device_exact(
                device,
                0,
                _YAMAHA_BYTES_PER_SECTOR,
                cancel_callback=cancel_callback,
                diagnostics=diagnostics,
            )
            boot_unreadable = sector0 is None
            sector0 = sector0 or b"\x00" * _YAMAHA_BYTES_PER_SECTOR
            fat_bad_ranges, root_bad_ranges = [], []
            geometry = _geometry_from_boot_sector(sector0)
            repair_result = YamahaRepairResult("Fast floppy read: valid FAT12 boot sector present.", False)
            boot = sector0
            fat_area = None
            root_dir = None
            root_requested_ranges = []

            if geometry is None:
                fallback_allowed = True
                matched_layout = None
                candidate_root_failure = None
                candidate_layouts = sorted(
                    _PROTECTED_FAT12_LAYOUTS,
                    key=lambda layout: (
                        0 if int(layout["total_sectors"]) * int(layout["bytes_per_sector"]) == int(size_bytes or 0) else 1,
                        int(layout["total_sectors"]) * int(layout["bytes_per_sector"]),
                    ),
                )
                for layout in candidate_layouts:
                    _raise_if_cancelled(cancel_callback)
                    candidate_geometry = _fat12_geometry_from_layout(layout)
                    if size_bytes and candidate_geometry.total_size > size_bytes:
                        continue
                    _notify_progress(
                        progress_callback,
                        5,
                        100,
                        f"Fast floppy read: checking {layout['label']} FAT/root directory...",
                    )
                    media_descriptor = int(layout["media_descriptor"])
                    try:
                        candidate_fat, candidate_fat_bad_ranges = _read_fat_area_best_effort(
                            device,
                            candidate_geometry,
                            media_descriptor,
                            cancel_callback=cancel_callback,
                        )
                        candidate_root, candidate_root_reads, candidate_root_bad_ranges = _read_floppy_directory_sectors(
                            device, [(candidate_geometry.root_offset, candidate_geometry.root_size)],
                            sector_size=candidate_geometry.bytes_per_sector,
                            label="floppy root directory",
                            cancel_callback=cancel_callback,
                            allow_incomplete=allow_incomplete,
                        )
                    except (FloppyOperationCancelled, _FloppyReadStalled):
                        raise
                    except FastFloppyReadError as exc:
                        # A plausible FAT signature does not establish this
                        # candidate's directory offset. Try the other layouts
                        # before treating this range as required directory data.
                        if candidate_root_failure is None:
                            candidate_root_failure = exc
                        continue
                    except FloppyImageError:
                        continue
                    if not any(
                        _fat_signature_at(candidate_fat, index * candidate_geometry.fat_size, media_descriptor)
                        for index in range(candidate_geometry.num_fats)
                    ):
                        continue
                    if candidate_root_bad_ranges and not allow_incomplete:
                        raise FastFloppyReadError(
                            "The floppy root directory contains unreadable sectors. "
                            "Use Read Floppy with Start in recovery mode; an ordinary read cannot omit directory entries."
                        )
                    if not _root_dir_looks_plausible(candidate_root, 0, candidate_geometry.root_dir_sectors):
                        continue

                    geometry = candidate_geometry
                    fat_area = candidate_fat
                    root_dir = candidate_root
                    fat_bad_ranges = candidate_fat_bad_ranges
                    root_bad_ranges = candidate_root_bad_ranges
                    root_requested_ranges = candidate_root_reads
                    matched_layout = layout
                    fallback_allowed = False
                    break
                if geometry is None or matched_layout is None:
                    if diagnostics is not None:
                        diagnostics["layout_probe"] = {"recognized": False}
                    if candidate_root_failure is not None:
                        raise candidate_root_failure
                    if diagnostics.get("failed_read_calls"):
                        first_error = diagnostics.get("first_failed_read", {}).get("message", "")
                        raise FastFloppyReadError(
                            "The disk could not be read well enough to determine its format."
                            + (f"\n\nDetails: {first_error}" if first_error else "")
                            + f"\n\n{USB_FLOPPY_720K_READ_GUIDANCE}",
                            fallback_allowed=True,
                        )
                    raise FastFloppyReadError(
                        "Fast floppy read obtained sector data but did not recognize a supported FAT12 layout. "
                        "If this is a non-FAT disk or a difficult original, try reading it with Greaseweazle.",
                        fallback_allowed=True,
                    )
                _notify_progress(
                    progress_callback,
                    10,
                    100,
                    "Possible Yamaha-protected disk recognized; creating working copy...",
                )
                serial = zlib.crc32(fat_area + root_dir) & 0xFFFFFFFF
                boot = _build_standard_fat12_boot_sector(matched_layout, serial, _find_volume_label(root_dir))
                repair_result = YamahaRepairResult(
                    "Fast floppy read rebuilt a FAT12 boot sector for possible Yamaha copy protection: sector 0 appears blank/corrupt.",
                    True,
                    boot_sector_repaired=True,
                )
                extra_bad_ranges = len(candidate_fat_bad_ranges) + len(candidate_root_bad_ranges)
                if extra_bad_ranges:
                    sector_word = "sector" if extra_bad_ranges == 1 else "sectors"
                    repair_result = YamahaRepairResult(
                        f"{repair_result.note} Reconstructed FAT/root data despite "
                        f"{extra_bad_ranges} unreadable {sector_word}.",
                        True,
                        boot_sector_repaired=repair_result.boot_sector_repaired,
                    )
            else:
                _notify_progress(progress_callback, 5, 100, "Fast floppy read: FAT12 boot sector recognized...")

            if diagnostics is not None:
                diagnostics.update(
                    detected_capacity_bytes=geometry.total_size,
                    detected_geometry={
                        "bytes_per_sector": geometry.bytes_per_sector,
                        "sectors_per_cluster": geometry.sectors_per_cluster,
                        "total_sectors": geometry.total_sectors,
                    },
                    layout_probe={"recognized": True, "protected_boot": repair_result.boot_sector_repaired},
                )

            if size_bytes and geometry.total_size > size_bytes:
                raise FloppyImageError(
                    "The detected FAT12 geometry is larger than the selected floppy device. "
                    "Check that the inserted disk matches the selected drive/format."
                )

            if fat_area is None:
                media_descriptor = boot[21] if len(boot) > 21 else _YAMAHA_MEDIA_DESCRIPTOR
                fat_area, fat_bad_ranges = _read_fat_area_best_effort(
                    device,
                    geometry,
                    media_descriptor,
                    cancel_callback=cancel_callback,
                )
                if fat_bad_ranges:
                    sector_word = "sector" if len(fat_bad_ranges) == 1 else "sectors"
                    repair_result = YamahaRepairResult(
                        f"{repair_result.note} Reconstructed FAT data despite "
                        f"{len(fat_bad_ranges)} unreadable {sector_word}.",
                        True,
                        boot_sector_repaired=repair_result.boot_sector_repaired,
                    )
            if root_dir is None:
                root_dir, root_requested_ranges, root_bad_ranges = _read_floppy_directory_sectors(
                    device, [(geometry.root_offset, geometry.root_size)],
                    sector_size=geometry.bytes_per_sector,
                    label="floppy root directory",
                    cancel_callback=cancel_callback,
                    allow_incomplete=allow_incomplete,
                )
                if root_bad_ranges:
                    if not allow_incomplete:
                        raise FastFloppyReadError(
                            "The floppy root directory contains unreadable sectors. "
                            "Use Read Floppy with Start in recovery mode; an ordinary read cannot omit directory entries."
                        )
                    sector_word = "sector" if len(root_bad_ranges) == 1 else "sectors"
                    repair_result = YamahaRepairResult(
                        f"{repair_result.note} Read root directory despite "
                        f"{len(root_bad_ranges)} unreadable {sector_word}.",
                        True,
                        boot_sector_repaired=repair_result.boot_sector_repaired,
                    )
            yamaha_pianosoft_confirmed = any(
                entry["name"].casefold() in YAMAHA_PIANOSOFT_CATALOG_NAMES
                for entry in _iter_root_file_entries(root_dir) if not entry["attr"] & 0x10
            )
            if not repair_result.changed or yamaha_pianosoft_confirmed:
                _notify_progress(
                    progress_callback, 10, 100, "Reading floppy file map...",
                    yamaha_pianosoft_confirmed=yamaha_pianosoft_confirmed,
                )

            total_size = geometry.total_size
            image = bytearray(total_size)
            image[0:len(boot)] = boot
            image[geometry.fat_offset:geometry.fat_offset + len(fat_area)] = fat_area
            image[geometry.root_offset:geometry.root_offset + len(root_dir)] = root_dir

            directory_cache = {}
            directory_graphs = {}
            acquired_directory_ranges = []

            def acquire_directories(candidate_fat):
                directory_graphs[candidate_fat] = _acquire_floppy_subdirectories(
                    device, image, geometry, candidate_fat, root_dir,
                    cancel_callback=cancel_callback, allow_incomplete=allow_incomplete,
                    cache=directory_cache, acquired_ranges=acquired_directory_ranges,
                )

            fat, fat_note = _select_fat12_copy(
                image, geometry, root_dir, diagnostics=diagnostics, unreadable_ranges=fat_bad_ranges,
                directory_reader=acquire_directories,
            )
            file_entries, _directory_requested_ranges, directory_bad_ranges = directory_graphs[fat]
            if fat_note:
                for index in range(geometry.num_fats):
                    offset = geometry.fat_offset + index * geometry.fat_size
                    image[offset:offset + geometry.fat_size] = fat
                repair_result = YamahaRepairResult(
                    repair_result.note + " " + fat_note + " FAT mirrors normalized in the working copy.",
                    True, boot_sector_repaired=repair_result.boot_sector_repaired,
                )
            file_chains = []
            _notify_progress(progress_callback, 20, 100, f"Planning fast read for {len(file_entries)} file(s)...")
            for entry in file_entries:
                _raise_if_cancelled(cancel_callback)
                clusters = _fat12_cluster_chain(fat, entry["cluster"], entry["size"], geometry)
                file_chains.append((entry, clusters))

            sector_runs = _floppy_required_file_sector_runs(file_chains, geometry)
            total_data_bytes = sum(size for _offset, size in sector_runs)
            pass_label = "pass" if len(sector_runs) == 1 else "passes"
            _notify_progress(
                progress_callback,
                25,
                100,
                f"Fast floppy read: reading {display_bytes(total_data_bytes)} of file data in {len(sector_runs)} {pass_label}...",
                read_phase="read",
            )
            read_data_bytes = 0
            last_progress = 25
            chunk_size = max(geometry.bytes_per_sector, 16 * 1024)
            bad_file_ranges = []
            for offset, run_size in sector_runs:
                _raise_if_cancelled(cancel_callback)
                if offset < geometry.data_offset or offset + run_size > total_size:
                    raise FloppyImageError("A file points outside the floppy data area; the FAT directory appears corrupt.")
                run_cursor = 0
                while run_cursor < run_size:
                    _raise_if_cancelled(cancel_callback)
                    current_size = min(chunk_size, run_size - run_cursor)
                    chunk, bad_ranges = _read_device_best_effort(
                        device,
                        offset + run_cursor,
                        current_size,
                        f"file-data sectors {offset // geometry.bytes_per_sector}-{(offset + run_size) // geometry.bytes_per_sector - 1}",
                        sector_size=geometry.bytes_per_sector,
                        cancel_callback=cancel_callback,
                    )
                    bad_file_ranges.extend(bad_ranges)
                    if bad_ranges and not allow_incomplete:
                        raise FastFloppyReadError(
                            "The floppy contains unreadable allocated file-data sectors. "
                            "Use Read Floppy with Start in recovery mode; an ordinary read cannot replace song data with zeros."
                        )
                    image[offset + run_cursor:offset + run_cursor + len(chunk)] = chunk
                    run_cursor += len(chunk)
                    read_data_bytes += len(chunk)
                    if total_data_bytes > 0:
                        progress = 25 + int((read_data_bytes / total_data_bytes) * 70)
                        if progress > last_progress:
                            last_progress = progress
                            _notify_progress(
                                progress_callback,
                                min(progress, 95),
                                100,
                                f"Fast floppy read: {display_bytes(read_data_bytes)} of {display_bytes(total_data_bytes)}...",
                            )

            _notify_progress(progress_callback, 97, 100, "Preparing floppy contents...", read_phase="organize")
            _raise_if_cancelled(cancel_callback)
            if bad_file_ranges:
                sector_word = "sector" if len(bad_file_ranges) == 1 else "sectors"
                repair_result = YamahaRepairResult(
                    f"{repair_result.note} Fast floppy read kept going after "
                    f"{len(bad_file_ranges)} unreadable file-data {sector_word}; those bytes were filled with zeros.",
                    True,
                    boot_sector_repaired=repair_result.boot_sector_repaired,
                )

            if diagnostics is not None:
                requested_ranges = [
                    (0, len(boot)), (geometry.fat_offset, len(fat_area)),
                    *root_requested_ranges, *acquired_directory_ranges, *sector_runs,
                ]
                omitted = []
                cursor = 0
                for offset, length in sorted(requested_ranges):
                    if offset > cursor:
                        omitted.append({"offset_bytes": cursor, "length_bytes": offset - cursor})
                    cursor = max(cursor, offset + length)
                if cursor < total_size:
                    omitted.append({"offset_bytes": cursor, "length_bytes": total_size - cursor})
                unreadable = [
                    {"area": area, "offset_bytes": offset, "length_bytes": length}
                    for area, ranges in (
                        ("boot", [(0, geometry.bytes_per_sector)] if boot_unreadable else []),
                        ("fat", fat_bad_ranges), ("root", root_bad_ranges),
                        ("directory", directory_bad_ranges), ("file_data", bad_file_ranges),
                    ) for offset, length in ranges
                ]
                diagnostics.update(
                    read_method="allocated_files", unreadable_ranges=unreadable,
                    omitted_ranges=omitted, omitted_sectors_zero_filled=bool(omitted),
                    allocated_file_data_complete=not bool(bad_file_ranges),
                    file_map_complete=not bool(fat_bad_ranges or root_bad_ranges or directory_bad_ranges),
                    file_data_zero_filled=bool(bad_file_ranges),
                    boot_sector_reconstructed=repair_result.boot_sector_repaired,
                    filesystem_repair_note=repair_result.note,
                )

            if root_bad_ranges or directory_bad_ranges:
                # Missing directory bytes hide allocations from this targeted
                # plan. Even an explicitly incomplete read must acquire the
                # remaining disk before it can salvage those missing songs.
                raise FastFloppyReadError(
                    "Unreadable directory sectors left the floppy file map incomplete. "
                    "A bounded full-disk recovery is required to search for missing songs.",
                    fallback_allowed=True,
                )
            try:
                with open(output_path, "wb") as handle:
                    handle.write(image)
            except OSError as exc:
                failure = FloppyWorkingCopyError(output_path, exc)
                if diagnostics is not None:
                    diagnostics.update(
                        failure_scope="local_working_copy", stage="saving_working_image",
                        working_copy=failure.working_copy_details,
                    )
                raise failure from exc
            _raise_if_cancelled(cancel_callback)
            return repair_result
        except (FloppyOperationCancelled, FloppyWorkingCopyError):
            raise
        except FastFloppyReadError:
            raise
        except FloppyImageError as exc:
            raise FastFloppyReadError(str(exc), fallback_allowed=fallback_allowed) from exc
    finally:
        _close_block_device(device)


def prepare_yamaha_image(input_path, output_path):
    with open(input_path, "rb") as handle:
        data = handle.read()

    return prepare_yamaha_bytes(data, output_path)


def prepare_yamaha_bytes(data, output_path):
    def finish(payload, result):
        # This is a disposable working copy. The separate boot-sector repair
        # utility deliberately preserves source FAT bytes instead.
        geometry = _geometry_from_boot_sector(payload[:512])
        if geometry is not None and len(payload) >= geometry.total_size:
            root_dir = payload[geometry.root_offset:geometry.root_offset + geometry.root_size]
            fat, note = _select_fat12_copy(payload, geometry, root_dir)
            if note:
                normalized = bytearray(payload)
                for index in range(geometry.num_fats):
                    offset = geometry.fat_offset + index * geometry.fat_size
                    normalized[offset:offset + geometry.fat_size] = fat
                payload = bytes(normalized)
                result = YamahaRepairResult(
                    result.note + " " + note + " FAT mirrors normalized in the working copy.",
                    True,
                    boot_sector_repaired=result.boot_sector_repaired,
                )
        with open(output_path, "wb") as handle:
            handle.write(payload)
        return result

    detection = _detect_yamaha_layout(data)
    if detection is None:
        detection = _detect_protected_fat12_layout(data)
    if detection is None:
        reconstructed_root = _reconstruct_yamaha_root_dir_from_pianodir(data)
        if reconstructed_root is not None:
            geometry = _yamaha_720_geometry()
            detection = {
                "mode": "replace_sector0",
                "fat1_offset": geometry.fat_offset,
                "root_offset": geometry.root_offset,
                "root_dir_sectors": geometry.root_dir_sectors,
                "root_dir": reconstructed_root,
                "notes": "sector 0 and root directory were damaged; rebuilt root directory from PIANODIR.FIL and FAT chains",
            }
    if detection is None:
        return finish(data, YamahaRepairResult("No Yamaha copy-protection repair needed.", False))

    if detection["mode"] == "already_valid":
        return finish(data, YamahaRepairResult("Yamaha repair check: valid 720 KB FAT12 boot sector already present.", False))

    layout = detection.get("layout")
    root_dir_sectors = int(detection.get("root_dir_sectors", _YAMAHA_ROOT_DIR_SECTORS))
    bytes_per_sector = int(layout["bytes_per_sector"]) if layout else _YAMAHA_BYTES_PER_SECTOR
    root_dir = detection.get("root_dir")
    if root_dir is None:
        root_dir = data[
            int(detection["root_offset"]): int(detection["root_offset"]) + root_dir_sectors * bytes_per_sector
        ]
    stored_boot = detection.get("boot_sector")
    serial = zlib.crc32(data[int(detection["fat1_offset"]):]) & 0xFFFFFFFF
    expected_size = _layout_total_size(layout) if layout else _YAMAHA_TOTAL_SIZE
    if stored_boot is not None:
        boot = bytes(stored_boot)
    elif layout:
        boot = _build_standard_fat12_boot_sector(layout, serial, _find_volume_label(root_dir))
    else:
        boot = _build_standard_yamaha_boot_sector(serial, _find_volume_label(root_dir))

    if detection["mode"] == "prepend_sector0":
        repaired = boot + data
    else:
        repaired = boot + data[bytes_per_sector:]

    if len(repaired) != expected_size:
        raise FloppyImageError(
            "FAT12 repair produced an unexpected image size. "
            "The source may not match a supported Yamaha/IBM floppy layout."
        )

    if detection.get("repair_fat_mirrors"):
        repaired_data = bytearray(repaired)
        fat1_offset = int(detection["fat1_offset"])
        fat_size = int(detection.get("fat_size") or _layout_fat_size(layout))
        fat1 = bytes(repaired_data[fat1_offset:fat1_offset + fat_size])
        for fat_index in range(1, int(layout["num_fats"])):
            mirror_offset = fat1_offset + fat_index * fat_size
            repaired_data[mirror_offset:mirror_offset + fat_size] = fat1
        repaired = bytes(repaired_data)

    if detection.get("root_dir") is not None:
        root_offset = int(detection["root_offset"])
        repaired_data = bytearray(repaired)
        repaired_data[root_offset:root_offset + len(root_dir)] = root_dir
        repaired = bytes(repaired_data)

    return finish(repaired, YamahaRepairResult(
        "Yamaha-compatible boot-sector repair applied: " + detection["notes"] + ".",
        True,
        boot_sector_repaired=True,
    ))


def _disk_format_for_image(img_path):
    size = os.path.getsize(img_path)
    disk_format = DISK_FORMAT_BY_SIZE.get(size)
    if not disk_format:
        raise FloppyImageError(
            f"Unsupported FAT image size: {display_bytes(size)}. "
            "This tool currently supports common IBM-compatible floppy sizes."
        )
    return disk_format


def _scp_disk_type(source_path):
    try:
        with open(source_path, "rb") as handle:
            header = handle.read(5)
    except OSError:
        return None
    if len(header) < 5 or header[:3] != b"SCP":
        return None
    return header[4]


def _non_fat_gw_format_hint(source_path, source_ext):
    if str(source_ext or "").lower().lstrip(".") != "scp":
        return None
    return NON_FAT_GW_FORMAT_BY_SCP_TYPE.get(_scp_disk_type(source_path))


def _hfs_volume_name(img_path):
    try:
        with open(img_path, "rb") as handle:
            handle.seek(1024)
            mdb = handle.read(128)
    except OSError:
        return ""
    if len(mdb) < 64 or mdb[:2] != b"BD":
        return ""
    allocation_blocks = int.from_bytes(mdb[18:20], "big")
    allocation_block_size = int.from_bytes(mdb[20:24], "big")
    first_allocation_block = int.from_bytes(mdb[28:30], "big")
    if allocation_blocks <= 0:
        return ""
    if allocation_block_size < 512 or allocation_block_size % 512:
        return ""
    if first_allocation_block <= 0:
        return ""
    name_length = mdb[36]
    if name_length <= 0 or name_length > 27:
        return ""
    raw_name = mdb[37:37 + min(name_length, 27)]
    volume_name = raw_name.decode("mac_roman", errors="replace").strip()
    if not volume_name or any(ord(char) < 32 for char in volume_name):
        return ""
    return volume_name


def _should_probe_non_fat_gw_image(source_path, source_ext, disk_format_hint, sector_maps):
    if isinstance(disk_format_hint, DiskFormat):
        return False
    if _non_fat_gw_format_hint(source_path, source_ext) is None:
        return False

    meaningful_maps = [
        sector_map
        for sector_map in (sector_maps or [])
        if sector_map and sector_map.get("total") is not None
    ]
    if not meaningful_maps:
        return False
    for sector_map in meaningful_maps:
        found = sector_map.get("found")
        if found is None:
            found = sector_map.get("good")
        if int(found or 0) > 0:
            return False
    return True


def _detect_non_fat_gw_image(source_path, source_ext, temp_dir, progress_callback=None, cancel_callback=None):
    disk_format = _non_fat_gw_format_hint(source_path, source_ext)
    if disk_format is None:
        return None

    _raise_if_cancelled(cancel_callback)
    candidate = os.path.join(temp_dir, f"nonfat_{disk_format.key.replace('.', '_')}.img")
    try:
        _notify_progress(
            progress_callback,
            1,
            4,
            f"Checking whether this is a {disk_format.label} image...",
        )
        conversion_output = _gw_convert(
            source_path,
            candidate,
            disk_format.key,
            cancel_callback=cancel_callback,
            allow_sector_failures=True,
        )
    except FloppyOperationCancelled:
        raise
    except Exception:
        return None

    volume_name = _hfs_volume_name(candidate)
    if not volume_name:
        return None

    sector_map = _parse_gw_sector_map(conversion_output, disk_format)
    return {
        "disk_format": disk_format,
        "sector_map": sector_map,
        "volume_name": volume_name,
    }


def _conversion_candidate_formats(source_path, source_ext, disk_format_hint=None):
    if isinstance(disk_format_hint, DiskFormat):
        return [disk_format_hint]

    source_ext = str(source_ext or "").lower().lstrip(".")
    preferred = []

    def add_preferred(disk_format):
        if disk_format not in preferred:
            preferred.append(disk_format)

    if source_ext == "hfe":
        try:
            size = os.path.getsize(source_path)
        except OSError:
            size = 0
        if 0 < size < 3 * 1024 * 1024:
            add_preferred(DISK_FORMAT_BY_KEY["ibm.720"])
        elif 0 < size < 6 * 1024 * 1024:
            add_preferred(DISK_FORMAT_BY_KEY["ibm.1440"])
        elif 0 < size < 10 * 1024 * 1024:
            add_preferred(DISK_FORMAT_BY_KEY["ibm.2880"])

    if source_ext in {"scp", "hfe"}:
        add_preferred(DISK_FORMAT_BY_KEY["ibm.720"])

    return preferred + [disk_format for disk_format in DISK_FORMATS if disk_format not in preferred]


def _looks_like_editable_fat_image(img_path):
    try:
        read_image_listing(img_path)
        return True
    except FloppyImageError:
        return False


def _sector_map_has_blank_disk_evidence(sector_map):
    sector_map = sector_map or {}
    found = sector_map.get("found")
    total = sector_map.get("total")
    try:
        found = int(found)
        total = int(total)
    except (TypeError, ValueError):
        return False
    if total <= 0:
        return False
    # Zero decoded sectors is evidence of an unreadable or wrong-geometry
    # capture, not evidence that the underlying disk is blank. Only a complete
    # sector read gives us enough information to inspect the payload itself.
    return found == total


def _uniform_blank_fill_value(data):
    data = bytes(data or b"")
    if not data or data[0] not in BLANK_FLOPPY_FILL_VALUES:
        return None
    fill_value = data[0]
    return fill_value if data.count(fill_value) == len(data) else None


def _converted_image_appears_blank_or_unformatted(img_path, disk_format, sector_map):
    if not _sector_map_has_blank_disk_evidence(sector_map):
        return False
    try:
        with open(img_path, "rb") as handle:
            data = handle.read()
    except OSError:
        return False
    if not data:
        return False
    if isinstance(disk_format, DiskFormat) and len(data) != disk_format.size_bytes:
        return False
    if _looks_like_valid_yamaha_boot_sector(data[:_YAMAHA_BYTES_PER_SECTOR]):
        return False
    if _protected_layout_hint_from_boot_sector(data[:_YAMAHA_BYTES_PER_SECTOR]) is not None:
        return False
    try:
        recovered = _recover_files_from_raw_image_bytes(
            data,
            disk_format_hint=disk_format if isinstance(disk_format, DiskFormat) else None,
        )
    except Exception:
        return False
    if recovered:
        return False

    # Fully readable, non-zero data that this version does not recognize may be
    # an unsupported filesystem or instrument format. Calling it blank hides a
    # materially different (and actionable) result from the user.
    return _uniform_blank_fill_value(data) is not None


def _is_probably_pianodir_bytes(data):
    return len(data) >= len(PIANODIR_HEADER) and data[:len(PIANODIR_HEADER)] == PIANODIR_HEADER


def _padded_pianodir_bytes(data):
    payload = bytes(data or b"")[:PIANODIR_TARGET_FILE_SIZE]
    if len(payload) < PIANODIR_TARGET_FILE_SIZE:
        payload += b"\x00" * (PIANODIR_TARGET_FILE_SIZE - len(payload))
    return payload


def _valid_recovery_filename(name, fallback):
    normalized = _normalize_image_path(name or "").upper()
    basename = os.path.basename(normalized)
    if not basename or basename in {".", ".."}:
        return fallback
    stem, ext = os.path.splitext(basename)
    stem = stem.lstrip("!")
    stem = re.sub(r"[^A-Z0-9_]", "_", stem)[:8].strip("._ ")
    ext = re.sub(r"[^A-Z0-9_]", "_", ext.lstrip("."))[:3].strip("_")
    if not stem:
        return fallback
    return f"{stem}.{ext}" if ext else stem


def _eseq_order_key_slice():
    start = PIANODIR_TRACK_SOURCE_START
    return slice(start, start + ESEQ_ORDER_KEY_SIZE)


def _update_recovered_eseq_order_key(data, image_path):
    if not _is_probably_eseq_bytes(data) or is_clavinova_mda_bytes(data):
        return data
    payload = bytearray(data)
    payload[_eseq_order_key_slice()] = build_eseq_order_key_from_path(image_path)
    return bytes(payload)


def _update_recovered_pianodir_order_keys(data, order_key_map):
    if not order_key_map or not _is_probably_pianodir_bytes(data):
        return data
    payload = bytearray(_padded_pianodir_bytes(data))
    max_records = (PIANODIR_TARGET_FILE_SIZE - len(PIANODIR_HEADER)) // PIANODIR_TRACK_SIZE
    for slot in range(max_records):
        record_offset = len(PIANODIR_HEADER) + slot * PIANODIR_TRACK_SIZE
        order_key = bytes(payload[record_offset:record_offset + ESEQ_ORDER_KEY_SIZE])
        replacement = order_key_map.get(order_key) or order_key_map.get(order_key[:11])
        if replacement:
            payload[record_offset:record_offset + ESEQ_ORDER_KEY_SIZE] = replacement
    return bytes(payload)


def _unique_recovery_path(preferred_path, used_paths, fallback_prefix, extension, index):
    fallback = f"{fallback_prefix}{index:03d}.{extension}"
    candidate = _valid_recovery_filename(preferred_path, fallback)
    stem, ext = os.path.splitext(candidate)
    if not ext and extension:
        ext = f".{extension}"
    if not stem:
        stem = fallback_prefix
    counter = 1
    unique = f"{stem[:8]}{ext[:4]}".upper()
    while unique.upper() in used_paths or is_pianodir_path(unique):
        suffix = str(counter)
        unique_stem = f"{stem[:max(1, 8 - len(suffix))]}{suffix}"
        unique = f"{unique_stem}{ext[:4]}".upper()
        counter += 1
    used_paths.add(unique.upper())
    return unique


def _is_probably_eseq_bytes(data):
    return is_eseq_bytes(data)


def _eseq_recovery_filename(data, fallback_index):
    extension = "MDA" if is_clavinova_mda_bytes(data) else "FIL"
    fallback = f"REC{fallback_index:03d}.{extension}"
    if len(data) >= 0x32:
        name = _decode_dos_directory_name(data[0x27:0x32])
        if name:
            stem, ext = os.path.splitext(name)
            if not ext or extension == "MDA":
                name = f"{stem}.{extension}"
            return _valid_recovery_filename(name, fallback)
    return fallback


def _extract_midi_blob_for_recovery(data, start):
    if start < 0 or start + 14 > len(data) or data[start:start + 4] != b"MThd":
        return None
    header_size = int.from_bytes(data[start + 4:start + 8], "big")
    if header_size < 6 or start + 8 + header_size > len(data):
        return None

    header = data[start + 8:start + 8 + header_size]
    fmt = int.from_bytes(header[0:2], "big")
    declared_tracks = int.from_bytes(header[2:4], "big")
    division = int.from_bytes(header[4:6], "big")
    if fmt > 2 or declared_tracks <= 0 or declared_tracks > 128 or division == 0:
        return None

    cursor = start + 8 + header_size
    chunks = []
    track_count = 0
    while cursor + 8 <= len(data) and track_count < declared_tracks:
        chunk_type = data[cursor:cursor + 4]
        # A new song header ends this file even when its declared tracks are missing.
        if chunk_type == b"MThd":
            break
        chunk_size = int.from_bytes(data[cursor + 4:cursor + 8], "big")
        chunk_end = cursor + 8 + chunk_size
        if chunk_size < 0 or chunk_end > len(data):
            break
        chunk = data[cursor:chunk_end]
        cursor = chunk_end
        if chunk_type == b"MTrk":
            chunks.append(chunk)
            track_count += 1

    if track_count <= 0:
        return None
    if track_count == declared_tracks:
        # Complete songs retain their original format, extended header, and
        # intervening unknown chunks. Reconstruct only incomplete salvage.
        return data[start:cursor]

    recovered_format = fmt if track_count > 1 else 0
    recovered_header = (
        b"MThd"
        + (6).to_bytes(4, "big")
        + int(recovered_format).to_bytes(2, "big")
        + int(track_count).to_bytes(2, "big")
        + int(division).to_bytes(2, "big")
    )
    return recovered_header + b"".join(chunks)


def _midi_recovery_validation_error(payload):
    """Validate structure without rewriting music or imposing playback limits."""
    from .midi_type0_converter import _parse_midi_chunks, _parse_track_events

    try:
        _header_end, _format, _count, chunks = _parse_midi_chunks(payload)
    except ValueError as exc:
        return str(exc)
    track_index = 0
    for chunk in chunks:
        if chunk["id"] != b"MTrk":
            continue
        track_index += 1
        try:
            _parse_track_events(
                payload[chunk["data_start"]:chunk["data_end"]],
                reject_trailing_data=True, require_end_of_track=True,
            )
        except ValueError as exc:
            return f"Track {track_index}: {exc}"
    return ""


def _recover_files_from_fat_context(data, geometry):
    files = []
    if len(data) < geometry.root_offset + geometry.root_size:
        return files
    if len(data) < geometry.fat_offset + geometry.fat_size:
        return files

    # A damaged file or directory need not invalidate every other file in that
    # FAT. Traverse each signature-valid copy independently, keeping complete
    # fragmented chains intact and comparing alternatives for the same physical
    # directory entry. A missing chain does not establish contiguous allocation;
    # leave those bytes to the separate, explicitly carved recovery candidates.
    fats = list(dict.fromkeys(fat for _index, fat, valid in _fat12_copy_records(data, geometry) if valid))
    root_dir = data[geometry.root_offset:geometry.root_offset + geometry.root_size]
    metadata_directories = _fat12_windows_metadata_directories(root_dir)
    file_records = {}
    for fat in fats:
        directory_clusters = set()
        # Use a stack rather than Python recursion, so even a very deep damaged
        # directory graph remains bounded by the disk's physical clusters.
        pending = [(iter(_iter_fat_directory_entries(root_dir)), "", None)]
        while pending:
            directory_entries, parent_path, parent_clusters = pending[-1]
            entry = next(directory_entries, None)
            if entry is None:
                pending.pop()
                continue
            path = entry["name"] if not parent_path else f"{parent_path}/{entry['name']}"
            path = _normalize_image_path(path)
            if entry["attr"] & 0x08 or _is_windows_volume_metadata_path(path, metadata_directories):
                continue
            if entry["attr"] & 0x10:
                try:
                    clusters = _fat12_cluster_chain_from_start(fat, entry["cluster"], geometry)
                    if directory_clusters.intersection(clusters):
                        continue
                    directory = _read_cluster_chain_from_image(
                        data, geometry, clusters, len(clusters) * geometry.cluster_size,
                    )
                except FloppyImageError:
                    continue
                directory_clusters.update(clusters)
                pending.append((iter(_iter_fat_directory_entries(directory)), path, clusters))
                continue
            size = int(entry["size"] or 0)
            # An unusable stem says nothing about the allocation chain. Assign
            # a fallback name only after extraction, in _unique_recovery_path.
            if size <= 0:
                continue
            if parent_clusters is None:
                source_entry_offset = geometry.root_offset + entry["offset"]
            else:
                cluster_index, entry_offset = divmod(entry["offset"], geometry.cluster_size)
                source_entry_offset = _cluster_offset(geometry, parent_clusters[cluster_index]) + entry_offset
            record = file_records.setdefault(
                source_entry_offset, {"path": path, "entry": entry, "payloads": []},
            )
            try:
                clusters = _fat12_cluster_chain(fat, entry["cluster"], size, geometry)
                payload = _read_cluster_chain_from_image(data, geometry, clusters, size)
            except FloppyImageError:
                continue
            if payload not in record["payloads"]:
                record["payloads"].append(payload)

    for source_entry_offset, record in file_records.items():
        path, entry, payloads = record["path"], record["entry"], record["payloads"]
        if len(payloads) > 1:
            raise _Fat12RecoveryAmbiguityError(
                f"Conflicting FAT12 copies recover different contents for {path}. "
                "Recovery stopped without choosing a FAT copy or discarding an alternative. "
                "Keep the original image for manual recovery."
            )
        if not payloads:
            continue
        payload = payloads[0]
        source_offset = _cluster_offset(geometry, entry["cluster"])
        if is_pianodir_path(path) and _is_probably_pianodir_bytes(payload):
            files.append(RecoveredFile(path, _padded_pianodir_bytes(payload), "PIANODIR", source_offset, "fat", source_entry_offset))
        elif _is_probably_eseq_bytes(payload):
            files.append(RecoveredFile(path, payload, "E-SEQ", source_offset, "fat", source_entry_offset))
        elif payload[:4] == b"MThd":
            files.append(RecoveredFile(path, payload, "MIDI", source_offset, "fat", source_entry_offset))
    return files


def _geometry_for_disk_format_hint(disk_format):
    if not isinstance(disk_format, DiskFormat):
        return None
    for layout in _PROTECTED_FAT12_LAYOUTS:
        if _layout_total_size(layout) == disk_format.size_bytes:
            return _fat12_geometry_from_layout(layout)
    return None


def _recovery_geometries_for_data(data, disk_format_hint=None):
    # Capacity does not determine the FAT, root, or cluster offsets. Keep the
    # validated BPB first, retaining distinct layouts even at the same size.
    candidates = [
        _geometry_from_boot_sector(data[:_YAMAHA_BYTES_PER_SECTOR]),
        _geometry_for_disk_format_hint(disk_format_hint),
        *(_fat12_geometry_from_layout(layout) for layout in _PROTECTED_FAT12_LAYOUTS),
        _yamaha_720_geometry(),
    ]
    geometries = []
    for candidate in candidates:
        if candidate is not None and candidate.total_size <= len(data) and candidate not in geometries:
            geometries.append(candidate)
    return geometries


def _carve_recovery_files_from_bytes(data):
    files = []
    pianodir_offset = data.find(PIANODIR_HEADER)
    if pianodir_offset >= 0:
        pianodir = data[pianodir_offset:pianodir_offset + PIANODIR_TARGET_FILE_SIZE]
        files.append(RecoveredFile(PIANODIR_FILENAME, _padded_pianodir_bytes(pianodir), "PIANODIR", pianodir_offset, "carve"))

    search_start = 0
    eseq_starts = set()
    while True:
        marker = data.find(b"COM-ESEQ", search_start)
        if marker < 0:
            break
        start = marker - 7
        search_start = marker + 1
        if start < 0 or start + CLAVINOVA_MDA_HEADER_SIZE >= len(data):
            continue
        if start + 0x77 > len(data) and not is_clavinova_mda_bytes(data[start:]):
            continue
        eseq_starts.add(start)

    midi_files = []
    midi_index = 1
    search_start = 0
    while True:
        start = data.find(b"MThd", search_start)
        if start < 0:
            break
        search_start = start + 1
        payload = _extract_midi_blob_for_recovery(data, start)
        if not payload:
            continue
        midi_files.append(RecoveredFile(f"REC{midi_index:03d}.MID", payload, "MIDI", start, "carve"))
        midi_index += 1

    # Yamaha length fields can undercount or saturate at 0xFFFF. Inspect the
    # opcodes as root reconstruction does, but never let a damaged stream or
    # oversized header consume a neighboring recognized song/catalog. No song
    # can exceed the largest supported floppy image.
    # A bare signature may be ordinary title/SysEx text. Only a plausible
    # header (including Yamaha's FE marker) can bound another file. Still try
    # standalone candidates with a damaged first byte, as recovery did before.
    plausible_starts = {start for start in eseq_starts if data[start] == 0xFE}
    boundaries = sorted(plausible_starts | {item.source_offset for item in files + midi_files} | {len(data)})
    max_size = max(disk_format.size_bytes for disk_format in DISK_FORMATS)
    eseq_index = 1
    recovered_end = 0
    for start in sorted(eseq_starts):
        if start < recovered_end:
            continue
        following = boundaries[bisect_right(boundaries, start)]
        candidate = data[start:min(following, start + max_size)]
        if not _is_probably_eseq_bytes(candidate):
            continue
        payload = candidate[:_reconstructed_eseq_file_size(candidate)]
        if not payload:
            continue
        files.append(RecoveredFile(_eseq_recovery_filename(payload, eseq_index), payload, "E-SEQ", start, "carve"))
        recovered_end = start + len(payload)
        eseq_index += 1

    files.extend(midi_files)
    return files


def _recovered_file_identity_key(item, payload):
    """Group matching E-SEQ metadata without asserting payload equality."""
    if (item.kind == "E-SEQ" and len(payload) >= PIANODIR_TRACK_SOURCE_END
            and not is_clavinova_mda_bytes(payload)):
        return (item.kind, bytes(payload[PIANODIR_TRACK_SOURCE_START:PIANODIR_TRACK_SOURCE_END]))
    return None


def _recovered_files_share_source(left, right):
    """Only collapse candidates that identify the same on-disk object."""
    if left.source_offset < 0 or left.source_offset != right.source_offset:
        return False
    if left.origin == right.origin == "fat":
        if left.source_entry_offset >= 0 and right.source_entry_offset >= 0:
            return left.source_entry_offset == right.source_entry_offset
        return _normalize_image_path(left.image_path).upper() == _normalize_image_path(right.image_path).upper()
    if "carve" in {left.origin, right.origin}:
        return left.origin in {"fat", "carve"} and right.origin in {"fat", "carve"}
    return left.origin == right.origin and left.image_path == right.image_path


def _dedupe_recovered_files(files, diagnostics=None):
    selected = []
    seen_payloads = {}
    fat_payloads_by_offset = {}
    identity_groups = {}
    used_paths = set()
    order_key_map = {}
    counters = {"MIDI": 1, "E-SEQ": 1, "PIANODIR": 1, "FILE": 1}

    def priority(item):
        kind_rank = {"PIANODIR": 0, "E-SEQ": 1, "MIDI": 2}.get(item.kind, 3)
        origin_rank = 1 if item.origin == "carve" else 0
        named_rank = 1 if os.path.basename(item.image_path).upper().startswith("REC") else 0
        size_rank = len(item.data or b"")
        return (kind_rank, origin_rank, named_rank, item.source_offset if item.source_offset >= 0 else 10**9, size_rank)

    for item in sorted(files, key=priority):
        payload = bytes(item.data or b"")
        if not payload:
            continue
        source_order_key = b""
        is_mda = item.kind == "E-SEQ" and is_clavinova_mda_bytes(payload)
        if item.kind == "E-SEQ" and not is_mda and len(payload) >= PIANODIR_TRACK_SOURCE_START + ESEQ_ORDER_KEY_SIZE:
            source_order_key = bytes(payload[_eseq_order_key_slice()])
        identity_key = _recovered_file_identity_key(item, payload)
        payload_key = (item.kind, len(payload), zlib.crc32(payload) & 0xFFFFFFFF)
        if item.origin == "carve" and item.source_offset >= 0 and any(
            fat_payload.startswith(payload) and (item.validation_error or not fat_error)
            for fat_payload, fat_error in fat_payloads_by_offset.get((item.kind, item.source_offset), ())
        ):
            # A carved prefix of this same FAT object adds no recovered bytes.
            # Keep the FAT file's opaque trailers and full directory-declared
            # contents instead of generating an artificial shortened copy.
            continue
        # Matching bytes are only duplicates when they belong to the same
        # source object. Separate directory entries and carved offsets remain
        # separate files; checksums alone never establish byte equality.
        if item.kind != "PIANODIR" and any(
            payload == previous_payload and _recovered_files_share_source(item, previous_item)
            for previous_item, previous_payload in seen_payloads.get(payload_key, ())
        ):
            continue
        original_payload = payload
        if item.kind == "PIANODIR":
            if PIANODIR_FILENAME.upper() in used_paths:
                continue
            image_path = PIANODIR_FILENAME
            used_paths.add(image_path.upper())
        elif item.kind == "MIDI":
            index = counters["MIDI"]
            image_path = _unique_recovery_path(item.image_path, used_paths, "REC", "MID", index)
            counters["MIDI"] += 1
        elif item.kind == "E-SEQ":
            index = counters["E-SEQ"]
            image_path = _unique_recovery_path(item.image_path, used_paths, "REC", "MDA" if is_mda else "FIL", index)
            counters["E-SEQ"] += 1
            if source_order_key:
                target_order_key = build_eseq_order_key_from_path(image_path)
                # A shared embedded key cannot identify which retained variant
                # the catalog meant. Keep its first-priority choice stable.
                order_key_map.setdefault(source_order_key, target_order_key)
                order_key_map.setdefault(source_order_key[:11], target_order_key)
            payload = _update_recovered_eseq_order_key(payload, image_path)
        else:
            index = counters["FILE"]
            image_path = _unique_recovery_path(item.image_path, used_paths, "REC", "BIN", index)
            counters["FILE"] += 1
        seen_payloads.setdefault(payload_key, []).append((item, original_payload))
        if item.origin == "fat" and item.source_offset >= 0:
            fat_payloads_by_offset.setdefault((item.kind, item.source_offset), []).append(
                (original_payload, item.validation_error)
            )
        if identity_key is not None:
            group = identity_groups.setdefault(
                identity_key, {"files": [], "first_payload": original_payload, "ambiguous": False},
            )
            group["files"].append(
                {"path": image_path, "source_offset": item.source_offset, "origin": item.origin}
            )
            if original_payload != group["first_payload"]:
                group["ambiguous"] = True
        selected.append(RecoveredFile(
            image_path, payload, item.kind, item.source_offset, item.origin, item.source_entry_offset,
        ))
    if isinstance(diagnostics, dict):
        ambiguities = [group["files"] for group in identity_groups.values() if group["ambiguous"]]
        if ambiguities:
            diagnostics["eseq_recovery_ambiguities"] = ambiguities
        else:
            diagnostics.pop("eseq_recovery_ambiguities", None)
    if not order_key_map:
        return selected
    return [
        RecoveredFile(
            item.image_path,
            _update_recovered_pianodir_order_keys(item.data, order_key_map) if item.kind == "PIANODIR" else item.data,
            item.kind,
            item.source_offset,
            item.origin,
            item.source_entry_offset,
        )
        for item in selected
    ]


def _preferred_recovery_formats_for_data(data, files, disk_format_hint=None):
    exact = DISK_FORMAT_BY_SIZE.get(len(data))
    total_payload = sum(len(item.data or b"") for item in files)
    formats = []
    if isinstance(disk_format_hint, DiskFormat):
        formats.append(disk_format_hint)
    if exact is not None:
        if exact not in formats:
            formats.append(exact)
    default = DISK_FORMAT_BY_SIZE.get(_YAMAHA_TOTAL_SIZE, DISK_FORMATS[0])
    if default not in formats:
        formats.append(default)
    for disk_format in sorted(DISK_FORMATS, key=lambda item: item.size_bytes):
        if disk_format in formats:
            continue
        if disk_format.size_bytes >= total_payload + 32 * 1024:
            formats.append(disk_format)
    for disk_format in DISK_FORMATS:
        if disk_format not in formats:
            formats.append(disk_format)
    return formats


def _recovery_range_fully_readable(diagnostics, offset, size):
    details = diagnostics or {}
    states = details.get("_sector_states", details.get("sector_states"))
    if not isinstance(states, list):
        return None
    sector_size = max(
        1,
        int((diagnostics or {}).get("sector_size") or USB_FLOPPY_RECOVERY_SECTOR_SIZE),
    )
    start_sector = max(0, int(offset) // sector_size)
    end_sector = int(math.ceil((int(offset) + max(0, int(size))) / sector_size))
    if end_sector > len(states):
        return False
    return all(states[index] in {1, 2} for index in range(start_sector, end_sector))


def _allocated_recovery_song(data, geometry, clusters, *, recorded_size=0):
    """Carve one complete song within its own allocation, including fragmented chains."""
    if not clusters:
        return None
    offset = _cluster_offset(geometry, clusters[0])
    header = data[offset:offset + 0x77]
    if not header.startswith(b"MThd") and not is_eseq_bytes(header):
        return None
    allocated = _read_cluster_chain_from_image(data, geometry, clusters, len(clusters) * geometry.cluster_size)
    if allocated.startswith(b"MThd"):
        song = _extract_midi_blob_for_recovery(allocated, 0)
        # A reconstructed, partial track list needs separate raw recovery.
        if (song and len(song) > recorded_size and allocated.startswith(song)
                and not _midi_recovery_validation_error(song)):
            return len(song), "MID"
    else:
        size = _reconstructed_eseq_file_size(allocated)
        try:
            stop = _validated_eseq_stop(allocated[:size], _eseq_event_stream_start(allocated))
        except EseqConversionError:
            return None
        if stop <= recorded_size:
            return None  # Already complete. A larger header length may include allocation slack.
        return size, "MDA" if is_clavinova_mda_bytes(allocated) else "FIL"
    return None


def _supplement_recovery_directory(data, diagnostics):
    """Repair directory lengths and reconnect allocated songs on the editable copy."""
    geometry = _geometry_from_boot_sector(data[:512])
    if geometry is None:
        return data, 0
    root_dir = data[geometry.root_offset:geometry.root_offset + geometry.root_size]
    fat, _note = _select_fat12_copy(data, geometry, root_dir)
    pending = [([(geometry.root_offset, geometry.root_size)], "")]
    seen_clusters = set()
    repaired = bytearray(data)
    count = 0
    while pending:
        ranges, parent = pending.pop()
        directory = bytearray()
        slots = []
        terminated = False
        for offset, size in ranges:
            for relative in range(0, size, geometry.bytes_per_sector):
                start = offset + relative
                length = min(geometry.bytes_per_sector, size - relative)
                if _recovery_range_fully_readable(diagnostics, start, length) is False:
                    raise FloppyImageError(
                        "Unreadable directory sectors may hide songs; scanning the full acquisition for recoverable files."
                    )
                sector = data[start:start + length]
                directory.extend(sector)
                slots.extend(range(start, start + length, 32))
                if any(sector[index] == 0 for index in range(0, len(sector), 32)):
                    terminated = True
                    break
            if terminated:
                break
        for entry in _iter_fat_directory_entries(directory):
            if entry["attr"] & 0x08:
                continue
            if entry["attr"] & 0x10:
                clusters = _fat12_cluster_chain_from_start(fat, entry["cluster"], geometry)
                child_ranges = [(_cluster_offset(geometry, c), geometry.cluster_size) for c in clusters]
                pending.append((child_ranges, entry["name"]))
            else:
                clusters, _ = _fat12_file_allocation(data, geometry, fat, entry, parent)
                if entry["size"] < len(clusters) * geometry.cluster_size:
                    song = _allocated_recovery_song(data, geometry, clusters, recorded_size=entry["size"])
                    if song:
                        pos = slots[entry["offset"] // 32] + 28
                        repaired[pos:pos + 4] = song[0].to_bytes(4, "little")
                        count += 1
            seen_clusters.update(clusters)

    # A premature 00 entry hides all following slots. Reconnect only complete,
    # independently allocated chains. Never expose stale directory records or
    # free-cluster remnants just because they resemble song headers.
    names = {dos_filename_key(entry[key]) for entry in _iter_fat_directory_entries(root_dir)
             for key in ("name", "short_name")}
    slot = next((pos for pos in range(0, len(root_dir), 32) if not root_dir[pos]), len(root_dir))
    number = 0
    for first in _fat12_chain_starts(fat, geometry):
        if first in seen_clusters:
            continue
        try:
            clusters = _fat12_cluster_chain_from_start(fat, first, geometry)
        except _Fat12CorruptionError:
            continue
        if seen_clusters.intersection(clusters):
            continue
        song = _allocated_recovery_song(data, geometry, clusters)
        if not song:
            continue
        if slot + 32 > len(root_dir):
            raise FloppyImageError("Additional songs need a new recovery image because the root directory is full.")
        size, extension = song
        number += 1
        while f"REC{number:03d}.{extension}" in names:
            number += 1
        name = f"REC{number:03d}".ljust(8) + extension
        pos = geometry.root_offset + slot
        repaired[pos:pos + 32] = _dos_directory_entry(name.encode("ascii"), first, size)
        slot += 32
        if slot < len(root_dir):
            repaired[pos + 32] = 0
        seen_clusters.update(clusters)
        count += 1
    return bytes(repaired), count


def _recovery_geometry_label(geometry):
    disk_format = DISK_FORMAT_BY_SIZE.get(int(geometry.total_size))
    if disk_format is not None:
        return disk_format.key, disk_format.label
    return "", f"FAT12 ({geometry.total_sectors} sectors)"


def _recovery_file_kind_counts(files):
    files = list(files or ())
    damaged = [item for item in files if item.validation_error]
    usable = [item for item in files if not item.validation_error]
    return {
        "recovery_candidates": len(files),
        "recovered_files": len(usable),
        "recovered_midi_files": sum(1 for item in usable if item.kind == "MIDI"),
        "damaged_midi_files": len(damaged),
        "damaged_midi_candidates": [
            {"path": item.image_path, "source_offset": item.source_offset,
             "origin": item.origin, "error": item.validation_error}
            for item in damaged
        ],
        "recovered_eseq_files": sum(1 for item in files if getattr(item, "kind", "") == "E-SEQ"),
        "recovered_pianodir_files": sum(
            1 for item in files if getattr(item, "kind", "") == "PIANODIR"
        ),
    }


def _listing_recovery_kind_counts(listing, image_path, *, inspect_signatures=False):
    entries = list(getattr(listing, "entries", ()) or ())
    midi_count = 0
    eseq_count = 0
    pianodir_count = 0
    for entry in entries:
        path = str(getattr(entry, "path", "") or "")
        if is_pianodir_path(path):
            pianodir_count += 1
            continue
        extension = os.path.splitext(path)[1].lower()
        payload = (
            _read_fat12_file_bytes(image_path, path)
            if inspect_signatures or extension in {".mid", ".midi"} else b""
        )
        if payload[:4] == b"MThd" or extension in {".mid", ".midi"}:
            error = _midi_recovery_validation_error(payload)
            if error:
                raise FloppyImageError(f"Damaged MIDI {path}: {error}")
            midi_count += 1
        elif extension in {".fil", ".mda"}:
            eseq_count += 1
    return {
        "recovered_files": len(entries),
        "recovered_midi_files": midi_count,
        "recovered_eseq_files": eseq_count,
        "recovered_pianodir_files": pianodir_count,
    }


def _populate_recovery_scan_diagnostics(data, diagnostics, disk_format_hint=None):
    if not isinstance(diagnostics, dict):
        return
    data = bytes(data or b"")
    sector_size = max(
        1,
        int(diagnostics.get("sector_size") or USB_FLOPPY_RECOVERY_SECTOR_SIZE),
    )
    diagnostics["image_bytes"] = len(data)
    diagnostics["sha256"] = hashlib.sha256(data).hexdigest() if data else ""
    diagnostics["nonzero_sectors"] = sum(
        1
        for offset in range(0, len(data), sector_size)
        if any(data[offset:offset + sector_size])
    )
    blank_fill_value = _uniform_blank_fill_value(data)
    diagnostics["blank_fill_only"] = blank_fill_value is not None
    diagnostics["blank_fill_value"] = (
        f"0x{blank_fill_value:02X}" if blank_fill_value is not None else ""
    )
    diagnostics["midi_header_signatures"] = data.count(b"MThd")
    diagnostics["eseq_signatures"] = data.count(b"COM-ESEQ")
    diagnostics["pianodir_signatures"] = data.count(PIANODIR_HEADER)
    diagnostics["recognizable_signatures"] = (
        int(diagnostics["midi_header_signatures"])
        + int(diagnostics["eseq_signatures"])
        + int(diagnostics["pianodir_signatures"])
    )

    boot_readable = _recovery_range_fully_readable(
        diagnostics,
        0,
        min(sector_size, len(data)),
    )
    if boot_readable is None:
        boot_readable = len(data) >= sector_size
    diagnostics["boot_sector_readable"] = bool(boot_readable)
    diagnostics["boot_signature_present"] = (
        bool(
            len(data) >= sector_size
            and data[sector_size - 2:sector_size] == _YAMAHA_BOOT_SIGNATURE
        )
        if boot_readable
        else None
    )
    boot_geometry = (
        _geometry_from_boot_sector(data[:sector_size])
        if diagnostics["boot_sector_readable"]
        else None
    )
    geometries = list(_recovery_geometries_for_data(data, disk_format_hint=disk_format_hint))
    hinted_geometry = _geometry_for_disk_format_hint(disk_format_hint)
    if hinted_geometry is not None and hinted_geometry not in geometries:
        geometries.append(hinted_geometry)

    scans = []
    for geometry in geometries:
        format_key, format_label = _recovery_geometry_label(geometry)
        available = len(data) >= geometry.total_size
        media_descriptor = (
            data[21]
            if boot_geometry == geometry
            and len(data) > 21
            else next(
                (
                    int(layout["media_descriptor"])
                    for layout in _PROTECTED_FAT12_LAYOUTS
                    if _layout_total_size(layout) == geometry.total_size
                ),
                _YAMAHA_MEDIA_DESCRIPTOR,
            )
        )
        fat_readable = []
        fat_valid = []
        fat_payloads = []
        for fat_index in range(geometry.num_fats):
            fat_offset = geometry.fat_offset + fat_index * geometry.fat_size
            copy_available = fat_offset + geometry.fat_size <= len(data)
            copy_readable = _recovery_range_fully_readable(
                diagnostics,
                fat_offset,
                geometry.fat_size,
            )
            if copy_readable is None:
                copy_readable = copy_available
            fat_readable.append(bool(copy_available and copy_readable))
            fat_payloads.append(
                data[fat_offset:fat_offset + geometry.fat_size]
                if copy_available and copy_readable
                else None
            )
            fat_valid.append(
                bool(
                    copy_available
                    and copy_readable
                    and _fat_signature_at(data, fat_offset, media_descriptor)
                )
            )
        fat_copies_consistent = None
        if fat_payloads and all(payload is not None for payload in fat_payloads):
            fat_copies_consistent = all(
                payload == fat_payloads[0]
                for payload in fat_payloads[1:]
            )
        allocated_data_clusters = None
        fat_allocation_empty = None
        if fat_payloads and fat_payloads[0] is not None and fat_valid[0]:
            fat_entry_capacity = max(0, (len(fat_payloads[0]) * 2) // 3 - 2)
            captured_cluster_capacity = max(
                0,
                (len(data) - geometry.data_offset) // max(1, geometry.cluster_size),
            )
            allocation_scan_clusters = min(
                _fat12_data_cluster_count(geometry),
                fat_entry_capacity,
                captured_cluster_capacity,
                4084,
            )
            allocated_data_clusters = sum(
                1
                for cluster in range(2, allocation_scan_clusters + 2)
                if _fat12_next_cluster(fat_payloads[0], cluster) != 0
            )
            fat_allocation_empty = (
                allocated_data_clusters == 0
                if allocation_scan_clusters == _fat12_data_cluster_count(geometry)
                else None
            )

        root_available = geometry.root_offset + geometry.root_size <= len(data)
        root_readable = _recovery_range_fully_readable(
            diagnostics,
            geometry.root_offset,
            geometry.root_size,
        )
        if root_readable is None:
            root_readable = root_available
        root_readable = bool(root_available and root_readable)
        root_dir = (
            data[geometry.root_offset:geometry.root_offset + geometry.root_size]
            if root_available
            else b""
        )
        root_plausible = (
            bool(
                _root_dir_looks_plausible(
                    root_dir,
                    0,
                    geometry.root_dir_sectors,
                )
            )
            if root_readable
            else None
        )
        root_structurally_valid = (
            bool(
                _root_dir_is_structurally_valid(
                    root_dir,
                    0,
                    geometry.root_dir_sectors,
                )
            )
            if root_readable
            else None
        )
        active_root_entries = None
        pianodir_entry = None
        if root_readable:
            try:
                active_root_entries = [
                    entry
                    for entry in _iter_fat_directory_entries(root_dir)
                    if not (int(entry.get("attr") or 0) & 0x08)
                ]
                pianodir_entry = any(
                    is_pianodir_path(entry.get("name", ""))
                    for entry in active_root_entries
                )
            except Exception:
                active_root_entries = None
                pianodir_entry = None

        scans.append(
            {
                "format_key": format_key,
                "format_label": format_label,
                "total_bytes": int(geometry.total_size),
                "total_sectors": int(geometry.total_sectors),
                "geometry": asdict(geometry),
                "selected_hint": hinted_geometry == geometry,
                "boot_hint": bool(
                    boot_geometry == geometry
                    and (
                        _recovery_boot_geometry_is_known_layout(data[:sector_size], geometry)
                        # Nonstandard BPBs need supporting filesystem evidence;
                        # a plausible capacity alone is not format detection.
                        or (any(fat_valid) and root_structurally_valid)
                    )
                ),
                "image_has_full_geometry": bool(available),
                "fat_copies_expected": int(geometry.num_fats),
                "fat_copies_readable": sum(1 for value in fat_readable if value),
                "fat_copies_valid": sum(1 for value in fat_valid if value),
                "fat_area_readable": bool(fat_readable and all(fat_readable)),
                "fat_copies_consistent": fat_copies_consistent,
                "fat_allocated_data_clusters": allocated_data_clusters,
                "fat_allocation_empty": fat_allocation_empty,
                "root_directory_readable": root_readable,
                "root_directory_structurally_valid": root_structurally_valid,
                "root_directory_plausible": root_plausible,
                "root_directory_entries": (
                    len(active_root_entries)
                    if active_root_entries is not None
                    else None
                ),
                "pianodir_directory_entry_found": pianodir_entry,
                "attempted": False,
                "recovered_files": 0,
                "error": "",
            }
        )

    selected_bytes = int(diagnostics.get("selected_bytes") or 0)
    detected_scan = next((scan for scan in scans if scan["boot_hint"]), None)
    if detected_scan is None:
        credible_scans = [
            scan
            for scan in scans
            if int(scan.get("fat_copies_expected") or 0) > 0
            and int(scan.get("fat_copies_valid") or 0)
            == int(scan.get("fat_copies_expected") or 0)
            and scan.get("fat_area_readable")
            and scan.get("fat_copies_consistent")
            and scan.get("root_directory_structurally_valid")
        ]
        if credible_scans:
            detected_scan = max(
                credible_scans,
                key=lambda scan: (
                    int(scan.get("fat_copies_valid") or 0),
                    int(scan.get("fat_copies_readable") or 0),
                    bool(scan.get("selected_hint")),
                ),
            )

    if detected_scan is not None:
        detected_bytes = int(detected_scan.get("total_bytes") or 0)
        diagnostics.update(
            {
                "detected_format_key": str(detected_scan.get("format_key") or ""),
                "detected_format_label": str(detected_scan.get("format_label") or ""),
                "detected_bytes": detected_bytes,
                "detection_basis": "validated_boot_sector"
                if detected_scan.get("boot_hint")
                else "fat_and_root",
                "geometry_mismatch": bool(
                    selected_bytes > 0
                    and detected_bytes > 0
                    and selected_bytes != detected_bytes
                ),
            }
        )
    elif diagnostics.get("geometry_mismatch") is None:
        diagnostics["geometry_mismatch"] = None

    filesystem_scan = detected_scan
    if filesystem_scan is None and selected_bytes:
        filesystem_scan = next(
            (
                scan
                for scan in scans
                if scan.get("selected_hint")
            ),
            None,
        )
    if filesystem_scan is not None:
        for key in (
            "fat_copies_expected",
            "fat_copies_valid",
            "fat_area_readable",
            "fat_copies_consistent",
            "fat_allocated_data_clusters",
            "fat_allocation_empty",
            "root_directory_readable",
            "root_directory_structurally_valid",
            "root_directory_plausible",
            "root_directory_entries",
            "pianodir_directory_entry_found",
        ):
            diagnostics[key] = filesystem_scan.get(key)

    diagnostics["geometry_scans"] = scans
    diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)


def _retain_damaged_midi_candidates(files, source_data, diagnostics, *, temporary_parent):
    """Keep questionable bytes outside the editable session's cleanup scope."""
    damaged = [item for item in files if item.validation_error]
    if not damaged:
        return
    capture_path = diagnostics.get("partial_capture_path", "")
    if not os.path.isfile(capture_path):
        retained_dir = tempfile.mkdtemp(prefix="aps_partial_floppy_", dir=temporary_parent)
        capture_path = os.path.join(retained_dir, "partial.img")
        with open(capture_path, "wb") as handle:
            handle.write(source_data)
        diagnostics["partial_capture_path"] = capture_path
        diagnostics["partial_capture_diagnostics_path"] = capture_path + ".json"
    directory = os.path.join(os.path.dirname(capture_path), "damaged_midi")
    os.makedirs(directory, exist_ok=True)
    diagnostics["damaged_midi_directory"] = directory
    records = []
    for index, item in enumerate(damaged, start=1):
        filename = f"{index:03d}_{_valid_recovery_filename(item.image_path, 'CANDIDATE.MID')}"
        with open(os.path.join(directory, filename), "wb") as handle:
            handle.write(item.data)
        records.append({
            "file": filename, "path": item.image_path, "source_offset": item.source_offset,
            "source_entry_offset": item.source_entry_offset, "origin": item.origin,
            "error": item.validation_error, "bytes": len(item.data),
            "sha256": hashlib.sha256(item.data).hexdigest(),
        })
    with open(os.path.join(directory, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump({"damaged_midi_candidates": records}, handle, ensure_ascii=False, indent=2)
    diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)
    with open(capture_path + ".json", "w", encoding="utf-8") as handle:
        json.dump(diagnostics, handle, ensure_ascii=False, indent=2)


def _write_recovered_files_to_image(
    files,
    temp_dir,
    source_data,
    disk_format_hint=None,
    progress_callback=None,
    cancel_callback=None,
    diagnostics=None,
):
    if not files:
        raise FloppyImageError(
            "Recovery did not find any PIANODIR.FIL, MIDI, or E-SEQ song data in the copied image."
        )

    details = diagnostics if isinstance(diagnostics, dict) else {}
    details.update(_recovery_file_kind_counts(files))
    _raise_if_cancelled(cancel_callback)
    _retain_damaged_midi_candidates(
        files, source_data, details, temporary_parent=os.path.dirname(os.path.abspath(temp_dir)),
    )
    # Damaged candidates remain in the retained capture/bundle, never in the
    # playable image or its capacity calculation.
    files = [item for item in files if not item.validation_error]
    if not files:
        raise FloppyRecoveryError(
            "Recovery found only damaged MIDI candidates; no validated songs could be added to an image. "
            f"Their original payloads are retained for manual recovery in {details['damaged_midi_directory']}.",
            diagnostics=details,
        )

    last_error = None
    files_dir = os.path.join(temp_dir, "recovered_files")
    os.makedirs(files_dir, exist_ok=True)

    for disk_format in _preferred_recovery_formats_for_data(source_data, files, disk_format_hint=disk_format_hint):
        _raise_if_cancelled(cancel_callback)
        recovered_img = os.path.join(temp_dir, f"recovered_{disk_format.key.replace('.', '_')}.img")
        try:
            _notify_progress(progress_callback, 82, 100, f"Creating recovered {disk_format.label} image...")
            create_blank_floppy_image(
                recovered_img,
                disk_format,
                volume_label="RECOVER",
                cancel_callback=cancel_callback,
            )
            total = len(files)
            for index, item in enumerate(files, start=1):
                _raise_if_cancelled(cancel_callback)
                host_path = _temporary_song_path(files_dir, item.image_path)
                with open(host_path, "wb") as handle:
                    handle.write(item.data)
                _notify_progress(
                    progress_callback,
                    82 + int((index / max(1, total)) * 15),
                    100,
                    f"Adding recovered file {index} of {total}: {item.image_path}...",
                )
                _copy_host_file_into_image(
                    recovered_img,
                    host_path,
                    item.image_path,
                    cancel_callback=cancel_callback,
                )
            _notify_progress(progress_callback, 98, 100, "Verifying recovered image...")
            read_image_listing(recovered_img)
            return recovered_img, disk_format
        except (FloppyOperationCancelled, _Fat12RecoveryAmbiguityError):
            raise
        except Exception as exc:
            last_error = exc
            if os.path.exists(recovered_img):
                os.remove(recovered_img)

    detail = f" Last error: {last_error}" if last_error else ""
    raise FloppyImageError(
        "Recovery found data, but could not build a recovered floppy image. "
        "The recovered files may be too large for the supported disk formats or mtools could not write them."
        + detail
    )


def _recovery_geometry_evidence(scan):
    """Rank filesystem evidence, never the requested disk capacity."""
    valid_fats = int(scan.get("fat_copies_valid") or 0)
    return (
        bool(valid_fats and scan.get("boot_hint")),
        bool(valid_fats and scan.get("root_directory_structurally_valid")),
        bool(valid_fats and scan.get("fat_area_readable") and scan.get("fat_copies_consistent")),
        valid_fats,
    )


def _recover_file_candidates_from_raw_image_bytes(data, disk_format_hint=None, diagnostics=None):
    """Collect original payloads so multiple scans can share one deduplication pass."""
    # Evidence must drive the same selection with or without a diagnostic sink.
    details = diagnostics if isinstance(diagnostics, dict) else {}
    _populate_recovery_scan_diagnostics(data, details, disk_format_hint=disk_format_hint)
    scans_by_geometry = {
        Fat12Geometry(**scan["geometry"]): scan for scan in details["geometry_scans"]
    }
    geometries = _recovery_geometries_for_data(data, disk_format_hint=disk_format_hint)
    geometries.sort(key=lambda geometry: _recovery_geometry_evidence(scans_by_geometry[geometry]), reverse=True)
    recovered = []
    files_by_entry = {}
    selected_evidence = None
    for geometry in geometries:
        scan = scans_by_geometry[geometry]
        evidence = _recovery_geometry_evidence(scan)
        if selected_evidence is not None and evidence < selected_evidence:
            break
        scan["attempted"] = True
        try:
            geometry_files = _recover_files_from_fat_context(data, geometry)
            for item in geometry_files:
                previous = files_by_entry.get(item.source_entry_offset)
                if previous is not None and (
                    previous.source_offset != item.source_offset or previous.data != item.data
                ):
                    raise _Fat12RecoveryAmbiguityError(
                        f"Conflicting FAT12 geometries recover different contents for {item.image_path}. "
                        "Recovery stopped without choosing a filesystem layout. "
                        "Keep the original image for manual recovery."
                    )
                files_by_entry[item.source_entry_offset] = item
            recovered.extend(geometry_files)
            scan.update(_recovery_file_kind_counts(geometry_files))
            if geometry_files:
                selected_evidence = evidence
        except _Fat12RecoveryAmbiguityError as exc:
            scan["error"] = str(exc)
            details["fat_recovery_ambiguity"] = str(exc)
            raise
        except FloppyOperationCancelled:
            raise
        except Exception as exc:
            scan["error"] = " ".join(str(exc).split())[:240]
            continue
    # A contiguous carve at a recovered FAT file's start can include unrelated
    # clusters when that file is fragmented. Its complete chain is stronger
    # evidence within its declared extent. Keep longer carvings: a damaged
    # directory size may otherwise hide additional recoverable bytes.
    fat_extents = {}
    usable_fat_extents = {}
    for item in recovered:
        source = (item.kind, item.source_offset)
        fat_extents[source] = max(fat_extents.get(source, 0), len(item.data))
        if not item.validation_error:
            usable_fat_extents[source] = max(usable_fat_extents.get(source, 0), len(item.data))
    recovered.extend(
        item for item in _carve_recovery_files_from_bytes(data)
        if len(item.data) > (fat_extents if item.validation_error else usable_fat_extents).get(
            (item.kind, item.source_offset), 0,
        )
    )
    return recovered


def _recover_files_from_raw_image_bytes(data, disk_format_hint=None, diagnostics=None):
    recovered = _dedupe_recovered_files(
        _recover_file_candidates_from_raw_image_bytes(
            data, disk_format_hint=disk_format_hint, diagnostics=diagnostics,
        ),
        diagnostics=diagnostics,
    )
    if isinstance(diagnostics, dict):
        diagnostics.update(_recovery_file_kind_counts(recovered))
        diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)
    return recovered


def _usb_recovery_no_data_message(diagnostics):
    details = dict(diagnostics or {})
    expected = max(0, int(details.get("expected_sectors") or 0))
    readable = max(0, int(details.get("readable_sectors") or 0))
    bad = max(0, int(details.get("bad_sectors") or 0))
    unresolved = max(0, int(details.get("unresolved_sectors") or 0))
    unattempted = max(0, int(details.get("unattempted_sectors") or 0))
    readable_ratio = (readable / expected) if expected > 0 else 0.0
    readable_percent = _diagnostic_percent(readable, expected)
    selected_label = str(details.get("selected_format_label") or "the selected format")
    detected_label = str(details.get("detected_format_label") or "another disk geometry")

    stop_reason = str(details.get("stop_reason") or "")
    stop_note = ""
    if stop_reason == "soft_deadline":
        if details.get("read_deadline_mode") == "windows_overlapped_cancel":
            stop_note = (
                " Recovery reached its five-minute read deadline and requested cancellation "
                "of the pending Windows device read."
            )
        else:
            stop_note = (
                " Recovery stopped at its five-minute soft deadline; a single synchronous "
                "operating-system read can finish after that limit."
            )
    elif stop_reason in {"all_sectors_bad", "mostly_bad_media", "consecutive_bad_sectors"}:
        stop_note = " Recovery stopped early because the sampled media was all or mostly unreadable."

    if readable == 0:
        return (
            "The disk could not be read. Recovery obtained no readable sectors, so its format "
            "could not be determined. "
            f"Of {expected} sectors, {bad} were unreadable, {unresolved} attempted sectors "
            f"remained unresolved, and {unattempted} were not attempted."
            + stop_note
            + f"\n\n{USB_FLOPPY_720K_READ_GUIDANCE}"
        )

    # A credible geometry disagreement is more actionable than the downstream
    # absence of carved files, so it deliberately takes precedence here.
    if details.get("geometry_mismatch"):
        if details.get("detection_basis") == "device_eof_after_readable_prefix":
            detection_evidence = (
                "the device reached a clean end-of-media boundary after a mostly readable prefix "
                f"matching {detected_label}"
            )
        else:
            detection_evidence = f"validated FAT/boot data identifies the disk as {detected_label}"
        return (
            f"Recovery was requested as {selected_label}, but {detection_evidence}. "
            "The geometry mismatch can make valid sectors appear "
            "unreadable. Retry recovery with the detected disk format. "
            f"This pass read {readable} of {expected} selected sectors ({readable_percent}) and "
            "found no recoverable PIANODIR.FIL, MIDI, or E-SEQ files."
        )

    if expected <= 0 or readable_ratio < 0.90:
        return (
            f"Recovery could read only {readable} of {expected} sectors ({readable_percent}); "
            f"{bad} were unreadable, {unresolved} attempted sectors remained unresolved, and "
            f"{unattempted} were not attempted. "
            "No identifiable PIANODIR.FIL, MIDI, or E-SEQ data was found in the readable sectors."
            + stop_note
        )

    fully_readable = bad == 0 and unattempted == 0 and readable >= expected > 0
    if fully_readable:
        if int(details.get("nonzero_sectors") or 0) <= 0:
            return (
                f"Recovery read all {expected} sectors, but the captured disk contains no non-zero "
                "sector data and no recognizable FAT, PIANODIR.FIL, MIDI, or E-SEQ structures. "
                "The disk may be blank or unformatted."
            )
        if details.get("blank_fill_only"):
            fill_value = str(details.get("blank_fill_value") or "a common blank-media value")
            return (
                f"Recovery read all {expected} sectors, but every byte has the repeated blank-media "
                f"fill value {fill_value}, with no recognizable FAT, PIANODIR.FIL, MIDI, or E-SEQ "
                "structures. The disk may be blank or unformatted."
            )
        fat_copies_expected = int(details.get("fat_copies_expected") or 0)
        fat_copies_valid = int(details.get("fat_copies_valid") or 0)
        credible_fat_metadata = bool(
            details.get("detection_basis") == "validated_boot_sector"
            or (
                fat_copies_expected > 0
                and fat_copies_valid == fat_copies_expected
                and details.get("fat_copies_consistent") is True
            )
            or (
                fat_copies_valid > 0
                and details.get("root_directory_plausible") is True
                and int(details.get("root_directory_entries") or 0) > 0
            )
        )
        damaged_fat_metadata = bool(
            credible_fat_metadata
            and (
                details.get("fat_area_readable") is False
                or (
                    fat_copies_expected > 0
                    and fat_copies_valid < fat_copies_expected
                )
                or details.get("fat_copies_consistent") is False
                or details.get("root_directory_readable") is False
                or details.get("root_directory_structurally_valid") is False
            )
        )
        if damaged_fat_metadata:
            return (
                f"Recovery read all {expected} sectors and recognized FAT12 filesystem metadata, "
                "but the FAT copies and/or root directory are incomplete or inconsistent. "
                "This points to filesystem damage rather than a blank disk; no recoverable "
                "PIANODIR.FIL, MIDI, or E-SEQ files were found."
            )
        empty_root_filesystem_is_credible = (
            fat_copies_expected > 0
            and fat_copies_valid == fat_copies_expected
            and details.get("fat_area_readable")
            and details.get("fat_copies_consistent")
            and details.get("root_directory_readable")
            and details.get("root_directory_structurally_valid")
            and details.get("root_directory_entries") == 0
        )
        if empty_root_filesystem_is_credible and details.get("fat_allocation_empty"):
            return (
                f"Recovery successfully read all {expected} sectors and found a readable FAT filesystem, "
                "but its root directory contains no files. The disk appears to be formatted but blank."
            )
        if (
            empty_root_filesystem_is_credible
            and details.get("fat_allocation_empty") is False
            and int(details.get("fat_allocated_data_clusters") or 0) > 0
        ):
            return (
                f"Recovery successfully read all {expected} sectors and found FAT filesystem metadata, "
                "but the root directory is empty while the FAT still marks "
                f"{int(details.get('fat_allocated_data_clusters') or 0)} data cluster(s) as allocated. "
                "This suggests orphaned files or filesystem damage; it is not evidence that the disk is blank."
            )
        if credible_fat_metadata:
            return (
                f"Recovery successfully read all {expected} sectors and found FAT12 filesystem metadata, "
                "but no recoverable PIANODIR.FIL, MIDI, or E-SEQ files. The disk may contain "
                "unsupported file types or an unsupported disk layout; it is not evidence that the disk is blank."
            )
        return (
            f"Recovery successfully read all {expected} sectors and non-zero data is present, "
            "but no recognizable FAT filesystem, PIANODIR.FIL, MIDI headers, or E-SEQ structures "
            "were found. The disk may use an unsupported format; this is not evidence that it is blank."
        )

    return (
        f"Recovery read {readable} of {expected} sectors ({readable_percent}), but found no "
        "recoverable PIANODIR.FIL, MIDI, or E-SEQ files. Review the disk diagnostics for unreadable "
        "areas, filesystem damage, or an unsupported format."
    )


def _finalize_recovery_diagnostics(diagnostics):
    if not isinstance(diagnostics, dict):
        return {}
    diagnostics.pop("_sector_states", None)
    diagnostics["human_report"] = format_floppy_recovery_diagnostics(diagnostics)
    return diagnostics


class _FileReadDevice:
    """Positioned reads on a private, unbuffered binary file handle."""

    def __init__(self, handle):
        self.handle = handle

    def read_at(self, offset, size, _label):
        self.handle.seek(offset)
        return self.handle.read(size)


def _posix_floppy_root_directory(drive_path, cancel_callback=None):
    """Read allocation slots without reading file data or unused root sectors."""
    with open(drive_path, "rb", buffering=0) as handle:
        # Image files also use the mtools save path on Windows, which has no
        # pread. A private, unbuffered binary handle makes seek/read safe here.
        device = handle.fileno() if callable(getattr(os, "pread", None)) else _FileReadDevice(handle)
        boot = _read_device_exact(device, 0, 512, "boot sector", cancel_callback=cancel_callback)
        geometry = _geometry_from_boot_sector(boot)
        if geometry is None or geometry.root_size > 64 * 1024:
            raise FloppyImageError("Could not determine the floppy root-directory capacity; no files were changed.")
        directory, _, _ = _read_floppy_directory_sectors(
            device, [(geometry.root_offset, geometry.root_size)],
            sector_size=geometry.bytes_per_sector, label="floppy root directory",
            cancel_callback=cancel_callback,
        )
        return directory[:geometry.root_entries * 32]


def _mtools_filename_root_slots(name):
    # mtools can store uniform case separately for each 8.3 component. Mixed
    # case and long names need UTF-16 LFN records in addition to the short name.
    # It also emits LFN records for apostrophes, even in valid DOS short names.
    if (" " not in name and "'" not in name
            and _oem_short_name_bytes(name.upper()) is not None
            and all(part in (part.upper(), part.lower()) for part in name.split("."))):
        return 1
    return 1 + (len(name.encode("utf-16-le")) + 25) // 26


def _check_posix_floppy_root_capacity(
    drive_path, affected, replacement_paths, diagnostics, cancel_callback=None,
):
    directory = _posix_floppy_root_directory(drive_path, cancel_callback=cancel_callback)
    free = [False] * (len(directory) // 32)
    for index in range(len(free)):
        first = directory[index * 32]
        if first == 0:
            free[index:] = [True] * (len(free) - index)
            break
        free[index] = first == 0xE5
    free_entries = sum(free)

    # Labels, folders and orphaned LFN records remain occupied. Only reclaim
    # LFN records whose checksum/name identify a file we are about to delete.
    reclaimed = set()
    for entry in _iter_fat_directory_entries(directory):
        if entry["attr"] & 0x18 or dos_filename_key(entry["name"]) not in affected:
            continue
        last = entry["offset"] // 32
        first = last
        while first > 0:
            previous = directory[(first - 1) * 32:first * 32]
            if previous[0] in (0, 0xE5) or previous[11] != 0x0F:
                break
            first -= 1
            if previous[0] & 0x40:
                break
        lfn = [directory[index * 32:(index + 1) * 32] for index in range(first, last)]
        if not lfn or _decode_fat_lfn_entries(lfn, entry["short_name_bytes"]) != entry["name"]:
            first = last
        for index in range(first, last + 1):
            free[index] = True
            reclaimed.add(index)

    requirements = [_mtools_filename_root_slots(path) for path in replacement_paths]
    available = sum(free)
    required = sum(requirements)
    diagnostics["root_directory_check"] = {
        "status": "complete", "free_entries": free_entries,
        "reclaimed_entries": len(reclaimed), "available_entries": available,
        "required_entries": required,
    }
    if required > available:
        raise FloppyImageError(
            f"Saving these files needs {required} root-directory entries; only {available} are available after replacing old files. "
            "No files were changed."
        )

    # mcopy needs an adjacent run for each long filename and does not compact
    # occupied entries. Use the same first-fit and publication order as mcopy.
    for count in requirements:
        _raise_if_cancelled(cancel_callback)
        run = 0
        for index, is_free in enumerate(free):
            run = run + 1 if is_free else 0
            if run == count:
                free[index + 1 - count:index + 1] = [False] * count
                break
        else:
            raise FloppyImageError(
                "The floppy does not have enough contiguous root-directory entries for these filenames. "
                "No files were changed."
            )


def _windows_root_directory_info(drive_path, cancel_callback=None):
    """Query mounted FAT metadata through an ordinary directory handle."""
    root = _windows_filesystem_root(drive_path)
    if not root:
        raise FloppyImageError(f"Invalid Windows floppy drive path: {drive_path}")
    try:
        return windows_fat_directory.query_root_directory(
            root, _windows_ctypes(),
            cancel_callback=lambda: _raise_if_cancelled(cancel_callback),
        )
    except ValueError as exc:
        raise FloppyImageError(f"Invalid floppy root-directory metadata: {exc}") from exc


def _windows_filename_root_slots(name):
    # FastFAT stores per-component ASCII case in the short entry. Unlike
    # mtools, apostrophes need no LFN; non-ASCII names may need one regardless
    # of whether our local OEM codec can represent them.
    if name.isascii() and _minimum_existing_root_slots(name) == 1:
        return 1
    return 1 + (len(name.encode("utf-16-le")) + 25) // 26


def _minimum_existing_root_slots(name):
    """Lower bound when the filesystem cannot report the stored LFN records."""
    # The target's OEM code page need not be cp850. A name we cannot encode
    # locally can still be a single short entry on (for example) Japanese FAT.
    if not name.isascii():
        return 1
    if (" " not in name and _oem_short_name_bytes(name.upper()) is not None
            and all(part in (part.upper(), part.lower()) for part in name.split("."))):
        return 1
    return 1 + (len(name.encode("utf-16-le")) + 25) // 26


def _check_windows_floppy_root_capacity(
    drive_path, target, affected, replacement_paths, diagnostics, cancel_callback=None,
):
    requirements = [_windows_filename_root_slots(path) for path in replacement_paths]
    try:
        info = _windows_root_directory_info(drive_path, cancel_callback=cancel_callback)
    except FloppyOperationCancelled:
        raise
    except (OSError, FloppyImageError) as exc:
        # A driver may not implement the metadata queries. Reclaimed slots
        # alone can still prove that a no-growth save fits; never assume any
        # unreported free space, or require elevation to read the raw volume.
        reclaimed = sum(_minimum_existing_root_slots(target[key].path) for key in affected)
        required = sum(requirements)
        # Only recreate existing names. A new short name may resolve to an
        # unknown alias or restore an older LFN from Windows' tunnel cache.
        proven = required <= reclaimed and all(
            dos_filename_key(path) in affected for path in replacement_paths
        )
        diagnostics["root_directory_check"] = {
            "status": "reclaimed_only" if proven else "unavailable",
            "error": _disk_io_error_details(exc), "free_entries": 0,
            "reclaimed_entries": reclaimed, "available_entries": reclaimed,
            "required_entries": required,
        }
        if not proven:
            raise FloppyImageError(
                "Windows could not verify the floppy root-directory capacity for these filenames. "
                "No files were changed."
            ) from exc
        return

    entries = {dos_filename_key(entry["name"]): entry for entry in info["entries"]}
    if len(entries) != len(info["entries"]) or any(
        key not in entries or entries[key]["attributes"] & 0x18 for key in affected
    ):
        raise FloppyImageError("The floppy root-directory contents changed during save preparation. No files were changed.")
    aliases = {dos_filename_key(entry["short_name"]): key
               for key, entry in entries.items() if entry["short_name"]}
    for index, path in enumerate(replacement_paths):
        alias_owner = aliases.get(dos_filename_key(path))
        if alias_owner is not None:
            # Deleting the owner does not release its name association safely:
            # Windows can tunnel the old LFN back when its alias is recreated.
            if alias_owner != dos_filename_key(path):
                raise FloppyImageError(
                    f"The destination filename {path} is a short alias for another floppy file. No files were changed."
                )
            # Recreating the same visible name may retain redundant LFN slots.
            requirements[index] = max(requirements[index], entries[alias_owner]["slots"])

    occupied = sum(entry["slots"] for entry in entries.values())
    if occupied > info["root_entries"]:
        raise FloppyImageError("Invalid floppy root-directory capacity information. No files were changed.")
    # Directory enumeration omits the volume label. Reserve its slot even for
    # a blank label; a valid FAT volume can contain one. A fully occupied,
    # label-free root can still reuse its existing slots.
    free = max(0, info["root_entries"] - occupied - 1)
    reclaimed = sum(entries[key]["slots"] for key in affected)
    available = free + reclaimed
    required = sum(requirements)
    diagnostics["root_directory_check"] = {
        "status": "complete", "method": "windows_filesystem_metadata",
        "total_entries": info["root_entries"], "reserved_label_entries": 1,
        "free_entries": free, "reclaimed_entries": reclaimed,
        "available_entries": available, "required_entries": required,
    }
    if required > available:
        raise FloppyImageError(
            f"Saving these files needs {required} root-directory entries; only {available} are available after replacing old files. "
            "No files were changed."
        )
    # Do not apply mtools' contiguous-run rejection here. FastFAT compacts
    # the fixed FAT12/16 root when necessary, reclaiming orphan LFN records.
    # Its compaction limit is larger than the root sizes accepted by our query.


def _finish_windows_save_recovery(session, status):
    """Retain recovery through optional readback and the enclosing save operation."""
    package = getattr(session, "_pending_windows_save_recovery", None)
    if package is None:
        return
    diagnostics = session.last_floppy_save_diagnostics
    diagnostics.update(status=status, recovery_directory=str(package.directory))
    try:
        if status == "complete":
            package.complete(diagnostics, allow_cancel=False)
        else:
            package.checkpoint(status=status, diagnostics=dict(diagnostics), allow_cancel=False)
    except OSError as exc:
        diagnostics["journal_error"] = str(exc)
    session._pending_windows_save_recovery = None


class _WindowsFileSaveMixin:
    def _sync_modified_image_files_to_windows_drive(
        self, modified_img, drive_path, progress_callback=None, cancel_callback=None,
        *, finalize_recovery=True, backup_originals=True, check_originals=True,
        verify_copies=True,
    ):
        diagnostics = self.last_floppy_save_diagnostics = {
            "operation": "save_files", "method": "windows_filesystem",
            "drive": drive_path, "stage": "prepare_recovery", "status": "running",
            "target_mutation_attempted": False, "files_removed": 0, "files_copied": 0,
            "files_staged": 0, "bytes_staged": 0, "bytes_copied": 0,
            "write_strategy": "direct_files",
            "backup_originals": bool(backup_originals),
            "check_originals": bool(check_originals),
            "verify_copies": bool(verify_copies),
            "file_contents_verified": False,
            "original_content_mutation_attempted": False,
        }
        package = None
        cleanup = {"attributes_pending": {}, "target": getattr(self, "_confirmed_target", None)}
        try:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 0, 0, "Preparing files...")
            package = floppy_save_recovery.SaveRecoveryPackage(
                drive_path, modified_img, check_cancel=lambda: _raise_if_cancelled(cancel_callback),
            )
            diagnostics["recovery_directory"] = str(package.directory)
            self._sync_windows_drive_files(
                modified_img, drive_path, diagnostics, package, cleanup,
                progress_callback=progress_callback, cancel_callback=cancel_callback,
                backup_originals=backup_originals, check_originals=check_originals,
                verify_copies=verify_copies,
            )
            _notify_progress(progress_callback, 0, 0, "Finishing floppy save...", allow_cancel=False)
            diagnostics.update(status="complete" if verify_copies else "files_saved", stage="complete")
            diagnostics.pop("file", None)
            if finalize_recovery:
                package.complete(diagnostics, allow_cancel=False)
            else:
                package.checkpoint(
                    status="contents_verified" if verify_copies else "files_saved",
                    diagnostics=dict(diagnostics),
                    allow_cancel=False,
                )
                self._pending_windows_save_recovery = package
        except Exception as exc:
            diagnostics["status"] = "cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed"
            diagnostics["error"] = _disk_io_error_details(exc)
            if exc.__cause__ is not None:
                diagnostics["cause"] = _disk_io_error_details(exc.__cause__)
            if not backup_originals and diagnostics["original_content_mutation_attempted"]:
                diagnostics["restoration"] = {
                    "status": "unavailable",
                    "error": {"message": "Original-file backups were disabled for this save."},
                }
            elif diagnostics["original_content_mutation_attempted"]:
                diagnostics["restoration"] = {
                    "status": "not_attempted",
                    "error": {"message": "Original files are retained in the local recovery directory."},
                }
            changed = diagnostics["target_mutation_attempted"]
            self.last_write_verification = {
                "confidence": "partial_or_uncertain" if changed else "not_written",
                "hardware_tested": False,
            }
            if package is not None:
                self._restore_windows_drive_attributes(diagnostics, package, cleanup)
                try:
                    package.checkpoint(status=diagnostics["status"], diagnostics=dict(diagnostics),
                                       allow_cancel=False)
                except OSError as journal_error:
                    diagnostics["journal_error"] = str(journal_error)
            raise
        finally:
            guard = cleanup["target"]
            if guard is not None:
                guard.close()
        diagnostics.update(status="complete" if verify_copies else "files_saved", stage="complete")
        diagnostics.pop("file", None)
        self.last_write_verification = {
            "confidence": "contents_verified" if verify_copies else "written",
            "hardware_tested": False,
        }

    def _restore_windows_drive_attributes(self, diagnostics, package, cleanup):
        pending = cleanup["attributes_pending"]
        if not pending:
            return
        result = diagnostics["attribute_restoration"] = {"restored": [], "errors": {}}
        for name, record in list(pending.items()):
            try:
                volume = cleanup["target"]
                root = volume.root
                volume.check_media()
                if volume.identity is None or _windows_volume_identity(root) != volume.identity:
                    raise FloppyImageError("The target floppy cannot be identified for attribute restoration.")
                path = _windows_drive_file_path(root, name)
                if (os.path.getsize(path) != record["size"]
                        or (record.get("sha256") is not None
                            and floppy_save_recovery.digest(path) != record["sha256"])):
                    raise FloppyImageError("The file changed; its attributes were not restored.")
                if _windows_volume_identity(root) != volume.identity:
                    raise FloppyImageError("The target floppy changed during attribute restoration.")
                attributes = _windows_file_attributes(path)
                volume.check_media()
                if attributes != record["attributes"]:
                    _set_windows_file_attributes(path, record["attributes"])
                volume.check_media()
                result["restored"].append(name)
                del pending[name]
            except Exception as exc:
                result["errors"][name] = _disk_io_error_details(exc)
        diagnostics["attributes_pending"] = sorted(pending)
        package.manifest["attributes_pending"] = dict(pending)

    def _sync_windows_drive_files(
        self, modified_img, drive_path, diagnostics, package, cleanup,
        progress_callback=None, cancel_callback=None,
        *, backup_originals=True, check_originals=True, verify_copies=True,
    ):
        _notify_progress(progress_callback, 0, 0, "Checking floppy...")
        volume = cleanup["target"]
        if volume is None:
            volume = cleanup["target"] = _WindowsSaveTarget(drive_path, diagnostics)
        elif volume.root != _windows_filesystem_root(drive_path):
            raise FloppyImageError("The target floppy drive changed after confirmation. Saving stopped.")
        volume.check_identity()
        root = volume.root
        prepared_files = getattr(self, "prepared_files", None)
        direct = prepared_files is not None
        if direct:
            source_listing = ImageListing(
                entries=[ImageEntry(path=name, size=os.path.getsize(path), packed_size=0, attributes="")
                         for name, path in prepared_files.items()], free_space=0, cluster_size=0,
            )
        else:
            source_listing = read_image_listing(modified_img)
        def target_listing_now(**kwargs):
            if direct:
                return _read_windows_filesystem_drive_listing(drive_path, allow_folders=True, **kwargs)
            return read_image_listing(drive_path, **kwargs)
        diagnostics.update(stage="preflight_listing", preflight_listing={})
        target_listing = target_listing_now(diagnostics=diagnostics["preflight_listing"])
        source = _index_floppy_entries(source_listing)
        target = _index_floppy_entries(target_listing)
        if not direct and any(entry.directory for entry in (*source.values(), *target.values())):
            raise FloppyImageError(
                "File-level Save To Floppy only supports root-directory floppy files. "
                "Use Disk > Write Current Image to Floppy... for disks with folders."
            )

        diagnostics["stage"] = "check_target_identity"
        same_source = (
            getattr(self, "source_kind", "") == "floppy_usb"
            and _windows_filesystem_root(getattr(self, "source_path", "")) == root
        )
        if direct:
            conflicts = set(source) & set(target)
            if any(target[key].is_directory for key in conflicts):
                raise FloppyImageError("A destination filename belongs to a folder on the floppy.")
            if conflicts - self.overwrite_names:
                raise FloppyImageError("The floppy contains matching filenames that were not approved for replacement. Try saving again.")
            baseline = {}
        elif same_source:
            baseline_path = self.working_img_path
            baseline = _index_floppy_entries(read_image_listing(baseline_path))
            if (set(baseline) != set(target)
                    or any(_normalize_image_path(baseline[key].path) != _normalize_image_path(entry.path)
                           for key, entry in target.items())):
                raise FloppyImageError("The floppy contents changed since it was opened. Read the target floppy again before saving.")
        else:
            baseline = {}
            if target:
                raise FloppyImageError("Read the target floppy before replacing its existing files with Save To Floppy.")

        original_records = {}
        baseline_hashes = {}
        for key, entry in _floppy_progress_files(
            ((key, entry) for key, entry in target.items() if not entry.is_directory),
            "Backing up files..." if backup_originals else (
                "Checking original files..." if check_originals else "Checking floppy..."
            ), progress_callback,
        ):
            _raise_if_cancelled(cancel_callback)
            path = _windows_drive_file_path(root, entry.path)
            record = original_records[key] = {"size": entry.size, "sha256": None}
            if backup_originals:
                package.retain("originals", entry.path, path)
                record.update(package.manifest["originals"][entry.path])
            elif check_originals:
                record["sha256"] = floppy_save_recovery.digest(path)
            # Query Windows directly; the image's DOS flags need not reflect
            # the attributes on the currently mounted destination.
            diagnostics.update(stage="read_file_attributes", file=entry.path)
            record["windows_attributes"] = _windows_file_attributes(path)
            if backup_originals:
                package.manifest["originals"][entry.path]["windows_attributes"] = record["windows_attributes"]
            if not direct:
                if baseline[key].size != entry.size:
                    raise FloppyImageError("The floppy contents changed since it was opened. Read the target floppy again before saving.")
                expected_bytes = _read_fat12_file_bytes(baseline_path, baseline[key].path)
                baseline_hashes[key] = hashlib.sha256(expected_bytes).hexdigest()
                if check_originals and baseline_hashes[key] != record["sha256"]:
                    raise FloppyImageError("The floppy contents changed since it was opened. Read the target floppy again before saving.")
        package.checkpoint(
            original_metadata={target[key].path: record for key, record in original_records.items()},
            backup_originals=bool(backup_originals),
        )

        diagnostics["stage"] = "prepare_replacements"
        _notify_progress(progress_callback, 0, 0, "Preparing files...")
        replacements = {}
        intended = ({key: {"path": _normalize_image_path(entry.path),
                          "size": entry.size, "sha256": original_records[key]["sha256"]}
                     for key, entry in target.items() if not entry.is_directory} if direct else {})
        for key, entry in _floppy_progress_files(source.items(), "Preparing files...", progress_callback):
            _raise_if_cancelled(cancel_callback)
            if direct:
                saved = package.retain("replacements", entry.path, prepared_files[entry.path])
            else:
                extracted = os.path.join(self.temp_dir, f"save_{uuid.uuid4().hex}.bin")
                try:
                    self._extract_from_image(modified_img, entry.path, extracted, cancel_callback=cancel_callback)
                    saved = package.retain("replacements", entry.path, extracted)
                finally:
                    if os.path.exists(extracted):
                        os.remove(extracted)
            intended[key] = {"path": _normalize_image_path(entry.path),
                             "size": entry.size, "sha256": floppy_save_recovery.digest(saved)}
            # Edits to the loaded floppy are measured against its local copy,
            # independently of whether original payloads were read or backed up.
            previous_hash = (baseline_hashes.get(key) if same_source and not direct
                             else original_records.get(key, {}).get("sha256"))
            if (previous_hash != intended[key]["sha256"]
                    or key not in target
                    or _normalize_image_path(target[key].path) != intended[key]["path"]):
                replacements[key] = saved

        affected = set(replacements) & set(target)
        if not direct:
            affected |= set(target) - set(source)
        original_attributes = {
            key: original_records[key]["windows_attributes"]
            for key in affected
        }
        if any(attributes & 0x01 for attributes in original_attributes.values()) and volume.identity is None:
            raise FloppyImageError("The target floppy must be identified before changing read-only file attributes.")

        # Backups and prepared replacements are already on the host. Reclaim
        # replaced/deleted files before copying directly to their final names;
        # the floppy needs room for the final contents only.
        needed = sum(allocated_size(source[key].size, target_listing.cluster_size) for key in replacements)
        reclaimed = sum(allocated_size(target[key].size, target_listing.cluster_size) for key in affected)
        available = target_listing.free_space + reclaimed
        diagnostics.update(stage="check_final_space", replacement_bytes_required=needed,
                           reclaimed_bytes=reclaimed, available_bytes=available,
                           free_bytes=target_listing.free_space)
        if needed > available:
            raise FloppyImageError(
                f"Saving these files needs {needed} bytes; only {available} are available after replacing old files. "
                "No files were changed."
            )
        diagnostics["stage"] = "check_final_directory_space"
        _notify_progress(progress_callback, 0, 0, "Checking floppy...")
        _check_windows_floppy_root_capacity(
            drive_path, target, affected,
            [source[key].path for key in replacements],
            diagnostics, cancel_callback=cancel_callback,
        )
        package.checkpoint(status="ready", expected=intended)

        def check_target():
            action = "Checking original files..." if check_originals else "Checking floppy..."
            _notify_progress(progress_callback, 0, 0, action)
            volume.check_identity()
            listing = target_listing_now()
            actual = _index_floppy_entries(listing)
            if set(actual) != set(target):
                raise FloppyImageError("The target floppy changed during save preparation. Saving stopped.")
            for key, entry in _floppy_progress_files(
                target.items(), action, progress_callback,
            ):
                _raise_if_cancelled(cancel_callback)
                if (actual[key].is_directory != entry.is_directory or actual[key].size != entry.size
                        or _normalize_image_path(actual[key].path) != _normalize_image_path(entry.path)):
                    raise FloppyImageError("The target floppy changed during save preparation. Saving stopped.")
                if (check_originals and not entry.is_directory
                        and floppy_save_recovery.digest(_windows_drive_file_path(root, entry.path)) != original_records[key]["sha256"]):
                    raise FloppyImageError("The target floppy changed during save preparation. Saving stopped.")

        check_target()
        # Clear every affected Read-only destination before publishing any song.
        # A failure here can restore metadata without rolling back file contents.
        _notify_progress(progress_callback, 0, 0, "Finishing file updates...")
        for key in sorted(affected):
            _raise_if_cancelled(cancel_callback)
            entry = target[key]
            path = _windows_drive_file_path(root, entry.path)
            attributes = original_attributes[key]
            diagnostics.update(stage="prepare_file_attributes", file=entry.path)
            if _windows_file_attributes(path) != attributes:
                raise FloppyImageError("The target file attributes changed during save preparation. Saving stopped.")
            if not attributes & 0x01:
                continue
            volume.check_identity()
            cleanup["attributes_pending"][entry.path] = {
                "attributes": attributes, "sha256": original_records[key]["sha256"],
                "size": original_records[key]["size"],
            }
            package.manifest["attributes_pending"] = dict(cleanup["attributes_pending"])
            package.before("clear_readonly", entry.path)
            volume.check_identity()
            diagnostics["target_mutation_attempted"] = True
            _set_windows_file_attributes(path, attributes & ~0x01)
            package.after()

        if cleanup["attributes_pending"]:
            check_target()

        def before_delete():
            _raise_if_cancelled(cancel_callback)
            volume.check_identity()
            diagnostics["target_mutation_attempted"] = True
            diagnostics["original_content_mutation_attempted"] = True

        for key, entry in _floppy_progress_files(
            ((key, target[key]) for key in sorted(affected)),
            "Removing old files...", progress_callback,
        ):
            _raise_if_cancelled(cancel_callback)
            volume.check_identity()
            diagnostics.update(stage="remove_file", file=entry.path)
            package.before("delete", entry.path)
            volume.check_identity()
            if not windows_media_guard.delete_checked_original(
                _windows_drive_file_path(root, entry.path), _windows_ctypes(), size=entry.size,
                sha256=original_records[key]["sha256"], before_delete=before_delete,
            ):
                raise FloppyImageError(f"The original floppy file changed before deletion: {entry.path}. Saving stopped.")
            cleanup["attributes_pending"].pop(entry.path, None)
            package.manifest["attributes_pending"] = dict(cleanup["attributes_pending"])
            diagnostics["files_removed"] += 1
            package.after()

        catalogs = {key for key in replacements if is_eseq_directory_path(source[key].path)}
        ordered_replacements = [key for key in replacements if key not in catalogs] + sorted(catalogs)
        for key, entry in _floppy_progress_files(
            ((key, source[key]) for key in ordered_replacements),
            "Copying files to floppy...", progress_callback,
        ):
            _raise_if_cancelled(cancel_callback)
            volume.check_identity()
            diagnostics.update(stage="copy_file", file=entry.path)
            destination_name = intended[key]["path"]
            destination = _windows_drive_file_path(root, destination_name)
            package.before("replace", entry.path)
            volume.check_identity()
            diagnostics["target_mutation_attempted"] = True

            def file_created():
                # A file with this final name now belongs to this save. Keep the
                # expected metadata for safe attribute recovery if copying fails.
                if key in original_attributes:
                    cleanup["attributes_pending"][destination_name] = {
                        "attributes": original_attributes[key],
                        "sha256": intended[key]["sha256"] if verify_copies else None,
                        "size": intended[key]["size"],
                    }
                    package.checkpoint(attributes_pending=dict(cleanup["attributes_pending"]))

            _copy_prepared_floppy_file(replacements[key], destination,
                                      cancel_callback=cancel_callback, created_callback=file_created,
                                      check_target=volume.check_media)
            volume.check_identity()
            if key in target and _normalize_image_path(target[key].path) != destination_name:
                # Recreating an 8.3 name can restore its former LFN through
                # Windows' tunnel cache. FastFAT supports a direct case rename
                # while that LFN exists; moving through a temporary name could
                # tunnel the old LFN again when returning to the final name.
                matches = [name for name in os.listdir(root) if dos_filename_key(name) == key]
                if len(matches) != 1:
                    raise FloppyImageError(f"Copied floppy filename verification failed: {entry.path}")
                if matches[0] != destination_name:
                    diagnostics.update(stage="rename_file", file=destination_name)
                    rename = {"source": matches[0], "destination": destination_name, "status": "started"}
                    package.manifest["actions"][-1]["filename_rename"] = rename
                    package.checkpoint()
                    volume.check_identity()
                    os.rename(_windows_drive_file_path(root, matches[0]), destination)
                    volume.check_identity()
                    matches = [name for name in os.listdir(root) if dos_filename_key(name) == key]
                    if matches != [destination_name]:
                        raise FloppyImageError(f"Copied floppy filename verification failed: {entry.path}")
                    rename["status"] = "complete"
                    package.checkpoint()
            if verify_copies:
                _notify_progress(
                    progress_callback, diagnostics["files_copied"], len(replacements),
                    f"Verifying copied files...\nFile {diagnostics['files_copied'] + 1} of {len(replacements)}: {entry.path}",
                )
            volume.check_identity()
            floppy_save_recovery.sync_file(destination)
            if (os.path.getsize(destination) != entry.size
                    or (verify_copies and floppy_save_recovery.digest(destination) != intended[key]["sha256"])):
                raise FloppyImageError(f"Copied floppy file verification failed: {entry.path}")
            volume.check_identity()
            diagnostics["files_copied"] += 1
            diagnostics["bytes_copied"] += entry.size
            if key in original_attributes:
                volume.check_identity()
                _set_windows_file_attributes(destination, original_attributes[key])
                del cleanup["attributes_pending"][destination_name]
                package.manifest["attributes_pending"] = dict(cleanup["attributes_pending"])
            package.after()

        volume.check_identity()
        diagnostics.update(stage="post_write_listing", post_write_listing={})
        diagnostics.pop("file", None)
        final_action = "Verifying saved files..." if verify_copies else "Finishing floppy save..."
        _notify_progress(progress_callback, 0, 0, final_action)
        final = target_listing_now(diagnostics=diagnostics["post_write_listing"])
        actual = _index_floppy_entries(final)
        expected_directories = {key for key, entry in target.items() if entry.is_directory} if direct else set()
        if set(actual) != set(intended) | expected_directories:
            raise FloppyImageError("Floppy verification failed: the final file list differs from the prepared image.")
        diagnostics["stage"] = "verify_file_contents" if verify_copies else "check_saved_file_sizes"
        for key in expected_directories:
            _raise_if_cancelled(cancel_callback)
            if (not actual[key].is_directory
                    or _normalize_image_path(actual[key].path) != _normalize_image_path(target[key].path)):
                raise FloppyImageError("An unrelated folder changed during floppy saving.")
        for key, entry in _floppy_progress_files(
            ((key, entry) for key, entry in actual.items() if key not in expected_directories),
            final_action, progress_callback,
        ):
            _raise_if_cancelled(cancel_callback)
            diagnostics["file"] = entry.path
            if _normalize_image_path(entry.path) != intended[key]["path"]:
                raise FloppyImageError(f"Floppy verification failed: filename spelling differs for {entry.path}.")
            if (entry.size != intended[key]["size"]
                    or (verify_copies and intended[key]["sha256"] is not None
                        and floppy_save_recovery.digest(_windows_drive_file_path(root, entry.path)) != intended[key]["sha256"])):
                raise FloppyImageError(f"Floppy verification failed: contents differ for {entry.path}.")
            if key in original_attributes and _windows_file_attributes(_windows_drive_file_path(root, entry.path)) != original_attributes[key]:
                raise FloppyImageError(f"Floppy verification failed: file attributes differ for {entry.path}.")
        volume.check_identity()
        diagnostics["file_contents_verified"] = bool(verify_copies)
        diagnostics["file_contents_verification_scope"] = "prepared_files" if verify_copies else "none"


class PreparedWindowsFileSave(_WindowsFileSaveMixin):
    """Save already prepared host files without constructing a disk image."""

    def __init__(self, file_specs, overwrite_names=()):
        self.prepared_files = {}
        keys = set()
        for spec in file_specs:
            name = str(spec["image_path"])
            if not is_dos83_filename(name) or "/" in name or "\\" in name:
                raise FloppyImageError(f"Invalid floppy filename: {name}")
            if dos_filename_key(name) in keys:
                raise FloppyImageError(f"Duplicate floppy filename: {name}")
            keys.add(dos_filename_key(name))
            self.prepared_files[name] = os.fspath(spec["host_path"])
        if not self.prepared_files:
            raise FloppyImageError("There are no files to save to the floppy.")
        self.overwrite_names = {dos_filename_key(name) for name in overwrite_names}
        self._confirmed_target = None
        self.last_floppy_save_diagnostics = {}
        self.last_write_verification = {}

    def confirm_overwrites(self, drive_path, confirm):
        """Bind consent to this mounted disk, including the wait for user input."""
        self.close()
        self.overwrite_names.clear()
        volume = self._confirmed_target = _WindowsSaveTarget(drive_path, self.last_floppy_save_diagnostics)
        try:
            listing = _read_windows_filesystem_drive_listing(drive_path, allow_folders=True)
            existing = _index_floppy_entries(listing)
            volume.check_identity()
            matching = [name for name in self.prepared_files if dos_filename_key(name) in existing]
            if not confirm(matching):
                self.close()
                return False
            volume.check_identity()
            self.overwrite_names = {dos_filename_key(name) for name in matching}
            return True
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._confirmed_target is not None:
            self._confirmed_target.close()

    def write_to_floppy_target(self, target_kind, target, *, file_level=True,
                               verify_after_write=True, progress_callback=None, cancel_callback=None,
                               backup_originals=True, check_originals=True, verify_copies=True):
        if target_kind != "floppy_usb" or not file_level:
            self.close()
            raise FloppyImageError("Prepared files require a Windows filesystem floppy target.")
        self._sync_modified_image_files_to_windows_drive(
            None, getattr(target, "path", target),
            progress_callback=progress_callback, cancel_callback=cancel_callback,
            backup_originals=backup_originals, check_originals=check_originals,
            verify_copies=verify_copies,
        )


def _image_source_fingerprint(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


class FloppyImageSession(_WindowsFileSaveMixin):
    def __init__(
        self,
        source_path,
        source_ext,
        temp_dir,
        working_img_path,
        disk_format,
        repair_result,
        source_kind="image",
        source_name=None,
        drive_info=None,
        gw_source=None,
        capture_path=None,
        capture_ext=None,
        gw_sector_reports=None,
        virtual_files=None,
        conversion_warnings=None,
        read_only_format="",
        recovery_diagnostics=None,
    ):
        self.source_path = source_path
        self.source_ext = source_ext
        self.temp_dir = temp_dir
        self.working_img_path = working_img_path
        self.disk_format = disk_format
        self.source_kind = source_kind
        self._source_fingerprint = (
            _image_source_fingerprint(source_path)
            if source_kind == "image" and os.path.isfile(source_path) else None
        )
        self.source_name = source_name or os.path.basename(source_path)
        self.drive_info = drive_info
        self.gw_source = gw_source
        self.capture_path = capture_path
        self.capture_ext = capture_ext
        self.gw_sector_reports = tuple(gw_sector_reports or ())
        self.latest_gw_sector_reports = self.gw_sector_reports
        self.recovery_source_path = None
        # A subsequent encode/decode can verify the partial working image, but
        # cannot restore sectors missing from the source conversion.
        self.unresolved_sector_failures = any(
            gw_report_has_unreadable_image_sectors(report) for report in self.gw_sector_reports
        )
        self.reload_required = False
        self.virtual_files = {
            _normalize_image_path(path): bytes(data)
            for path, data in dict(virtual_files or {}).items()
        }
        self.conversion_warnings = tuple(conversion_warnings or ())
        self.read_only_format = str(read_only_format or "")
        self.recovery_diagnostics = dict(recovery_diagnostics or {})
        self.repair_note = repair_result.note
        self.repair_changed = repair_result.changed
        self.source_boot_sector_repaired = repair_result.boot_sector_repaired
        self.extracted_dir = os.path.join(temp_dir, "extracted")
        self.patched_dir = os.path.join(temp_dir, "patched")
        self._extracted_files = {}
        os.makedirs(self.extracted_dir, exist_ok=True)
        os.makedirs(self.patched_dir, exist_ok=True)

    @classmethod
    def load(cls, source_path, progress_callback=None, cancel_callback=None):
        disk_format_hint = None
        if isinstance(source_path, ImageLoadSource):
            disk_format_hint = source_path.disk_format
            source_path = source_path.path
        source_path = os.path.abspath(source_path)
        source_ext = image_extension(source_path)
        if source_ext not in SUPPORTED_IMAGE_EXTENSIONS:
            raise FloppyImageError(_unsupported_image_type_message(source_ext))

        temp_dir = tempfile.mkdtemp(prefix="aps_floppy_image_")
        try:
            _raise_if_cancelled(cancel_callback)
            source_fingerprint = _image_source_fingerprint(source_path)
            _notify_progress(progress_callback, 0, 4, "Preparing floppy image...")
            if source_ext in RAW_IMAGE_EXTENSIONS:
                session = cls._load_raw(
                    source_path,
                    source_ext,
                    temp_dir,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                )
            else:
                session = cls._load_converted(
                    source_path,
                    source_ext,
                    temp_dir,
                    disk_format_hint=disk_format_hint,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                )
            session._source_fingerprint = source_fingerprint
            session._assert_source_unchanged()
            return session
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def load_floppy(cls, drive_info, progress_callback=None, cancel_callback=None):
        if not isinstance(drive_info, FloppyDriveInfo):
            raise FloppyImageError("Invalid floppy drive selection.")

        temp_dir = tempfile.mkdtemp(prefix="aps_floppy_drive_")
        acquisition = {
            "source_path": drive_info.path,
            "selected_capacity_bytes": int(drive_info.size_bytes or 0),
            "fast_path": {"successful_ranges": [], "failed_requests": []},
            "read_method": "logical_working_image",
            "exact_raw_copy": False,
            "stage": "fast_read",
        }
        try:
            source_copy = os.path.join(temp_dir, "source.img")
            working_img = os.path.join(temp_dir, "working.img")
            try:
                repair_result = _read_floppy_device_fast_image(
                    drive_info.path,
                    working_img,
                    drive_info.size_bytes,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                    diagnostics=acquisition["fast_path"],
                )
                acquisition["stage"] = "scanning_working_image"
                disk_format = _disk_format_for_image(working_img)
                _notify_progress(progress_callback, 98, 100, "Scanning fast-read floppy contents...")
                read_image_listing(working_img)
            except FloppyOperationCancelled:
                raise
            except (_FloppyReadStalled, FloppyWorkingCopyError):
                raise
            except FastFloppyReadError as fast_exc:
                acquisition["first_error"] = _read_failure_record(fast_exc)
                if not fast_exc.fallback_allowed:
                    recognized = acquisition["fast_path"].get("layout_probe", {}).get("recognized")
                    summary = (
                        "Fast floppy read recognized this disk but could not finish without losing data."
                        if recognized else
                        "The disk could not be read well enough to determine its format."
                    )
                    raise FloppyImageError(
                        f"{summary}\n\n"
                        f"Details: {fast_exc}\n\n"
                        "Use Disk > Read Floppy... with Start in recovery mode for a slower full-disk recovery pass."
                        + (f"\n\n{USB_FLOPPY_720K_READ_GUIDANCE}" if not recognized else "")
                    ) from fast_exc
                acquisition["fallback_reason"] = str(fast_exc)
                acquisition["raw_fallback"] = {}
                acquisition["stage"] = "raw_read"
                _notify_progress(
                    progress_callback,
                    0,
                    100,
                    f"Fast floppy read unavailable: {fast_exc}\n\nReading full floppy image from {drive_info.path}...",
                )
                if os.name == "nt":
                    raw_data = _read_windows_block_device_bytes(
                        drive_info.path,
                        drive_info.size_bytes,
                        progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                        diagnostics=acquisition["raw_fallback"],
                    )
                else:
                    _read_block_device(
                        drive_info.path,
                        source_copy,
                        drive_info.size_bytes,
                        progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                        diagnostics=acquisition["raw_fallback"],
                    )
                    with open(source_copy, "rb") as handle:
                        raw_data = handle.read()
                acquisition.update(read_method="exact_raw", exact_raw_copy=True,
                                   stage="preparing_working_image")
                _raise_if_cancelled(cancel_callback)
                if pianodisc_system3.looks_like_pianodisc_system3_bytes(raw_data):
                    # Recognition follows a completed raw capture, never a
                    # partially acquired FAT working image. The proprietary
                    # source stays read-only while its songs become MIDI files.
                    _notify_progress(progress_callback, 90, 100, "Decoding PianoDisc System 3 songs...", read_phase="organize")
                    _raise_if_cancelled(cancel_callback)
                    try:
                        with open(source_copy, "wb") as handle:
                            handle.write(raw_data)
                    except OSError as exc:
                        raise FloppyWorkingCopyError(source_copy, exc) from exc
                    session = cls._from_pianodisc_system3_image(
                        drive_info.path, "img", temp_dir, source_copy,
                        source_kind="floppy_usb", source_name=drive_info.display_name,
                        drive_info=drive_info,
                    )
                    _raise_if_cancelled(cancel_callback)
                    _notify_progress(progress_callback, 100, 100, "Opening floppy contents...")
                    _raise_if_cancelled(cancel_callback)
                    acquisition.update(detected_capacity_bytes=len(raw_data), stage="complete")
                    session.read_diagnostics = acquisition
                    return session
                _notify_progress(progress_callback, 75, 100, "Creating working copy...", read_phase="organize")
                try:
                    repair_result = prepare_yamaha_bytes(raw_data, working_img)
                except OSError as exc:
                    raise FloppyWorkingCopyError(working_img, exc) from exc
                repair_result = YamahaRepairResult(
                    repair_result.note + f" Fast floppy file-level read was unavailable: {fast_exc}",
                    repair_result.changed,
                    boot_sector_repaired=repair_result.boot_sector_repaired,
                )
                disk_format = _disk_format_for_image(working_img)
                acquisition["stage"] = "scanning_working_image"
                _notify_progress(progress_callback, 90, 100, "Scanning floppy contents...")
                read_image_listing(working_img)
            except FloppyImageError as scan_exc:
                raise FloppyImageError(
                    "Fast floppy read finished, but the resulting floppy image could not be scanned.\n\n"
                    f"Details: {scan_exc}\n\n"
                    "Use Disk > Read Floppy... with Start in recovery mode for a slower full-disk recovery pass."
                ) from scan_exc
            _notify_progress(progress_callback, 100, 100, "Opening floppy contents...")
            _raise_if_cancelled(cancel_callback)
            acquisition["detected_capacity_bytes"] = disk_format.size_bytes
            acquisition["stage"] = "complete"
            session = cls(
                drive_info.path,
                "img",
                temp_dir,
                working_img,
                disk_format,
                repair_result,
                source_kind="floppy_usb",
                source_name=drive_info.display_name,
                drive_info=drive_info,
            )
            session.read_diagnostics = acquisition
            return session
        except Exception as exc:
            if isinstance(exc, FloppyWorkingCopyError):
                acquisition.update(
                    failure_scope="local_working_copy", stage="saving_working_image",
                    working_copy=exc.working_copy_details,
                )
            failure_details = dict(getattr(exc, "read_diagnostics", {}) or {})
            if "raw_fallback" in acquisition:
                acquisition["raw_fallback"].update(failure_details)
            elif failure_details:
                acquisition["fast_path"].update(failure_details)
            detected_capacity = acquisition["fast_path"].get("detected_capacity_bytes")
            if detected_capacity is not None:
                acquisition["detected_capacity_bytes"] = detected_capacity
            if isinstance(exc, FloppyOperationCancelled):
                acquisition["cancelled"] = True
            else:
                acquisition["final_error"] = _read_failure_record(exc)
            exc.read_diagnostics = acquisition
            shutil.rmtree(temp_dir, ignore_errors=True)
            if acquisition["stage"] == "raw_read" and isinstance(exc, FloppyImageError) and not isinstance(
                exc, (FloppyOperationCancelled, FloppyWorkingCopyError, _FloppyReadStalled)
            ):
                error = FloppyImageError(
                    "The disk could not be read completely.\n\n"
                    f"Details: {exc}\n\n{USB_FLOPPY_720K_READ_GUIDANCE}"
                )
                # Preserve the original OS error and partial-read evidence in the report.
                error.read_diagnostics = acquisition
                raise error from exc
            raise

    @classmethod
    def _try_prepare_existing_usb_floppy(
        cls,
        drive_info,
        disk_format,
        *,
        eseq_disk=False,
        progress_callback=None,
        cancel_callback=None,
    ):
        _notify_progress(progress_callback, 0, 100, "Checking existing floppy format...")
        session = None
        mutation_started = False

        def read_progress(step, total, message):
            if total and total > 0:
                clamped_step = max(0, min(int(step), int(total)))
                mapped_step = int((clamped_step / int(total)) * 35)
                _notify_progress(progress_callback, mapped_step, 100, message)
            else:
                _notify_progress(progress_callback, 0, 100, message)

        def write_progress(step, total, message):
            if total and total > 0:
                clamped_step = max(0, min(int(step), int(total)))
                mapped_step = 50 + int((clamped_step / int(total)) * 45)
                _notify_progress(progress_callback, mapped_step, 100, message)
            else:
                _notify_progress(progress_callback, 50, 100, message)

        temp_dir = tempfile.mkdtemp(prefix="aps_format_usb_probe_")
        try:
            working_img = os.path.join(temp_dir, "working.img")
            try:
                repair_result = _read_floppy_device_fast_image(
                    drive_info.path,
                    working_img,
                    drive_info.size_bytes,
                    progress_callback=read_progress,
                    cancel_callback=cancel_callback,
                )
                detected_format = _disk_format_for_image(working_img)
                read_image_listing(working_img)
            except (FloppyOperationCancelled, FloppyWorkingCopyError):
                raise
            except Exception:
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

            session = cls(
                drive_info.path,
                "img",
                temp_dir,
                working_img,
                detected_format,
                repair_result,
                source_kind="floppy_usb",
                source_name=drive_info.display_name,
                drive_info=drive_info,
            )
            temp_dir = None
            if session.disk_format.size_bytes != disk_format.size_bytes or session.repair_changed:
                session.cleanup()
                return None

            listing = session.list_entries()
            entries = list(listing.entries)
            if any(entry.directory for entry in entries):
                session.cleanup()
                return None

            mode_message = "Preparing existing E-SEQ floppy..." if eseq_disk else "Clearing existing floppy..."
            _notify_progress(progress_callback, 40, 100, mode_message)
            _prepare_existing_formatted_image(
                session.working_img_path,
                entries,
                session.temp_dir,
                eseq_disk=eseq_disk,
                cancel_callback=cancel_callback,
            )
            mutation_started = True
            _prepare_existing_formatted_usb_floppy(
                drive_info.path,
                entries,
                session.temp_dir,
                eseq_disk=eseq_disk,
                progress_callback=write_progress,
                cancel_callback=cancel_callback,
            )
            session.last_write_verification = _verify_physical_floppy_contents(
                session.working_img_path, "floppy_usb", drive_info, disk_format,
                progress_callback=progress_callback, cancel_callback=cancel_callback,
            )
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 100, 100, "Opening prepared floppy...")
            session.format_applied_lightly = True
            session.format_cleared_file_count = len(entries)
            session.repair_changed = False
            if eseq_disk:
                session.repair_note = (
                    "Existing IBM FAT format reused; floppy contents were cleared and an empty PIANODIR.FIL was added."
                )
            else:
                session.repair_note = "Existing IBM FAT format reused; floppy contents were cleared."
            return session
        except (FloppyOperationCancelled, FloppyWorkingCopyError):
            if session is not None:
                session.cleanup()
            raise
        except Exception:
            if session is not None:
                session.cleanup()
            if mutation_started:
                raise
            return None
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)

    @classmethod
    def capture_greaseweazle_archival(cls, gw_source, progress_callback=None, cancel_callback=None):
        if not isinstance(gw_source, GreaseweazleFloppySource):
            raise FloppyImageError("Invalid Greaseweazle source selection.")
        if not gw_source.archival_quality:
            raise FloppyImageError("Greaseweazle SCP capture requires raw SCP mode.")

        temp_dir = tempfile.mkdtemp(prefix="aps_gw_capture_read_")
        try:
            source_capture = os.path.join(temp_dir, "source.scp")
            _notify_progress(
                progress_callback,
                0,
                2,
                f"Reading floppy via Greaseweazle drive {gw_source.drive}...",
            )
            sector_map = _gw_read_floppy(
                gw_source,
                source_capture,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
            )
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 2, 2, "Greaseweazle SCP capture ready to save...", read_phase="organize")
            return GreaseweazleCapture(gw_source, source_capture, temp_dir, sector_map=sector_map)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def load_greaseweazle(cls, gw_source, progress_callback=None, cancel_callback=None):
        if not isinstance(gw_source, GreaseweazleFloppySource):
            raise FloppyImageError("Invalid Greaseweazle source selection.")

        temp_dir = tempfile.mkdtemp(prefix="aps_gw_floppy_")
        try:
            source_copy = os.path.join(temp_dir, "source.img")
            working_img = os.path.join(temp_dir, "working.img")
            source_capture = source_copy
            total_steps = 4
            progress_step = 0
            if gw_source.archival_quality:
                source_capture = os.path.join(temp_dir, "source.scp")
                total_steps = 5
            _notify_progress(
                progress_callback,
                progress_step,
                total_steps,
                f"Reading floppy via Greaseweazle drive {gw_source.drive}...",
            )
            read_sector_map = {}
            try:
                read_sector_map = _gw_read_floppy(
                    gw_source,
                    source_capture,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                )
            except FloppyOperationCancelled:
                raise
            except Exception:
                if (
                    gw_source.archival_quality
                    and gw_source.capture_save_path
                    and os.path.isfile(source_capture)
                    and os.path.getsize(source_capture) > 0
                ):
                    _save_greaseweazle_capture_copy(
                        source_capture, gw_source.capture_save_path, cancel_callback=cancel_callback,
                        replace_existing=gw_source.capture_replace_existing,
                    )
                raise
            progress_step += 1
            conversion_sector_map = {}
            _notify_progress(progress_callback, progress_step, total_steps, "Preparing floppy contents...", read_phase="organize")
            if gw_source.archival_quality:
                saved_capture = os.path.abspath(gw_source.capture_save_path) if gw_source.capture_save_path else ""
                if saved_capture:
                    _raise_if_cancelled(cancel_callback)
                    _notify_progress(progress_callback, progress_step, total_steps, "Saving raw SCP capture...")
                    source_capture = _save_greaseweazle_capture_copy(
                        source_capture, saved_capture, cancel_callback=cancel_callback,
                        replace_existing=gw_source.capture_replace_existing,
                    )
                _notify_progress(progress_callback, progress_step, total_steps, "Converting raw SCP capture...")
                try:
                    conversion_output = _gw_convert(
                        source_capture,
                        source_copy,
                        gw_source.disk_format.key,
                        cancel_callback=cancel_callback,
                    )
                    conversion_sector_map = _parse_gw_sector_map(conversion_output, gw_source.disk_format)
                except GreaseweazleConversionError as exc:
                    raise GreaseweazleConversionError(
                        str(exc),
                        sector_map=exc.sector_map,
                        disk_format=gw_source.disk_format,
                        capture_path=source_capture,
                        reason=exc.reason,
                        suggested_format=exc.suggested_format,
                    ) from exc
                progress_step += 1
            else:
                conversion_output = ""
            try:
                _validate_converted_image_matches_boot_hint(source_copy, gw_source.disk_format)
            except ConvertedImageFormatMismatchError as exc:
                if gw_source.archival_quality:
                    raise GreaseweazleConversionError(
                        str(exc),
                        sector_map=_parse_gw_sector_map(conversion_output, gw_source.disk_format),
                        disk_format=gw_source.disk_format,
                        capture_path=source_capture,
                        reason="format_mismatch",
                        suggested_format=exc.suggested_format,
                    ) from exc
                raise
            except FloppyImageError as exc:
                if gw_source.archival_quality:
                    raise GreaseweazleConversionError(
                        str(exc),
                        sector_map=_parse_gw_sector_map(conversion_output, gw_source.disk_format),
                        disk_format=gw_source.disk_format,
                        capture_path=source_capture,
                    ) from exc
                raise
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, progress_step, total_steps, "Preparing editable floppy image...")
            repair_result = prepare_yamaha_image(source_copy, working_img)
            progress_step += 1
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, progress_step, total_steps, "Detecting floppy format...")
            disk_format = _disk_format_for_image(working_img)
            if disk_format.size_bytes != gw_source.disk_format.size_bytes:
                raise GreaseweazleConversionError(
                    "Greaseweazle read did not match the selected disk size. "
                    f"Selected {gw_source.disk_format.label}, but the captured image looks like {disk_format.label}. "
                    "Choose the matching disk format and try converting the saved capture again.",
                    sector_map=_parse_gw_sector_map(conversion_output, gw_source.disk_format),
                    disk_format=gw_source.disk_format,
                    capture_path=source_capture,
                    reason="format_mismatch",
                    suggested_format=disk_format,
                )
            progress_step += 1
            _notify_progress(progress_callback, progress_step, total_steps, "Scanning floppy contents...")
            read_image_listing(working_img)
            _raise_if_cancelled(cancel_callback)
            report_sector_map = (
                conversion_sector_map
                if gw_source.archival_quality and conversion_sector_map
                else read_sector_map
            )
            return cls(
                source_copy,
                "img",
                temp_dir,
                working_img,
                disk_format,
                repair_result,
                source_kind="floppy_gw",
                source_name=gw_source.display_name,
                gw_source=gw_source,
                capture_path=source_capture,
                capture_ext="scp" if gw_source.archival_quality else "img",
                gw_sector_reports=_gw_sector_reports(
                    _gw_sector_report(
                        "read",
                        report_sector_map,
                        title="Greaseweazle Read Sector Map",
                        disk_format=gw_source.disk_format,
                    )
                ),
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def load_greaseweazle_capture(
        cls,
        gw_source,
        capture_path,
        disk_format,
        progress_callback=None,
        cancel_callback=None,
    ):
        if not isinstance(gw_source, GreaseweazleFloppySource):
            raise FloppyImageError("Invalid Greaseweazle source selection.")
        if not isinstance(disk_format, DiskFormat):
            raise FloppyImageError("Invalid Greaseweazle conversion format.")

        capture_path = os.path.abspath(capture_path)
        if not os.path.isfile(capture_path):
            raise FloppyImageError(f"The saved Greaseweazle capture was not found: {capture_path}")

        temp_dir = tempfile.mkdtemp(prefix="aps_gw_capture_")
        retry_source = GreaseweazleFloppySource(
            device_path=gw_source.device_path,
            drive=gw_source.drive,
            disk_format=disk_format,
            archival_quality=True,
            revs=gw_source.revs,
            retries=gw_source.retries,
            capture_save_path=capture_path,
            capture_output_ext="scp",
        )
        try:
            source_copy = os.path.join(temp_dir, "source.img")
            working_img = os.path.join(temp_dir, "working.img")
            _notify_progress(
                progress_callback,
                1,
                4,
                f"Converting saved Greaseweazle SCP capture as {disk_format.label}...",
            )
            try:
                conversion_output = _gw_convert(
                    capture_path,
                    source_copy,
                    disk_format.key,
                    cancel_callback=cancel_callback,
                )
                conversion_sector_map = _parse_gw_sector_map(conversion_output, disk_format)
                _validate_converted_image_matches_boot_hint(source_copy, disk_format)
            except GreaseweazleConversionError as exc:
                raise GreaseweazleConversionError(
                    str(exc),
                    sector_map=exc.sector_map,
                    disk_format=disk_format,
                    capture_path=capture_path,
                    reason=exc.reason,
                    suggested_format=exc.suggested_format,
                ) from exc
            except ConvertedImageFormatMismatchError as exc:
                raise GreaseweazleConversionError(
                    str(exc),
                    sector_map=_parse_gw_sector_map(
                        conversion_output if "conversion_output" in locals() else "",
                        disk_format,
                    ),
                    disk_format=disk_format,
                    capture_path=capture_path,
                    reason="format_mismatch",
                    suggested_format=exc.suggested_format,
                ) from exc
            except FloppyImageError as exc:
                raise GreaseweazleConversionError(
                    str(exc),
                    sector_map=_parse_gw_sector_map(
                        conversion_output if "conversion_output" in locals() else "",
                        disk_format,
                    ),
                    disk_format=disk_format,
                    capture_path=capture_path,
                ) from exc

            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 2, 4, "Preparing editable floppy image...")
            repair_result = prepare_yamaha_image(source_copy, working_img)
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 3, 4, "Detecting floppy format...")
            detected_format = _disk_format_for_image(working_img)
            if detected_format.size_bytes != disk_format.size_bytes:
                raise GreaseweazleConversionError(
                    "Greaseweazle conversion did not match the selected disk size. "
                    f"Selected {disk_format.label}, but the captured image looks like {detected_format.label}. "
                    "Choose the matching disk format and try again.",
                    sector_map=_parse_gw_sector_map(
                        conversion_output if "conversion_output" in locals() else "",
                        disk_format,
                    ),
                    disk_format=disk_format,
                    capture_path=capture_path,
                    reason="format_mismatch",
                    suggested_format=detected_format,
                )
            _notify_progress(progress_callback, 4, 4, "Scanning floppy contents...")
            read_image_listing(working_img)
            _raise_if_cancelled(cancel_callback)
            return cls(
                source_copy,
                "img",
                temp_dir,
                working_img,
                disk_format,
                repair_result,
                source_kind="floppy_gw",
                source_name=retry_source.display_name,
                gw_source=retry_source,
                capture_path=capture_path,
                capture_ext="scp",
                gw_sector_reports=(),
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def format_usb_floppy(
        cls,
        drive_info,
        disk_format,
        *,
        eseq_disk=False,
        volume_label="YAMAHA",
        progress_callback=None,
        cancel_callback=None,
    ):
        if not isinstance(drive_info, FloppyDriveInfo):
            raise FloppyImageError("Invalid floppy drive selection.")
        if not isinstance(disk_format, DiskFormat):
            raise FloppyImageError("Invalid disk format.")

        capacity_error = usb_floppy_format_capacity_error(drive_info, disk_format)
        if capacity_error:
            raise FloppyImageError(capacity_error)

        existing_session = cls._try_prepare_existing_usb_floppy(
            drive_info,
            disk_format,
            eseq_disk=eseq_disk,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
        )
        if existing_session is not None:
            return existing_session

        temp_dir = tempfile.mkdtemp(prefix="aps_format_usb_floppy_")
        try:
            working_img = os.path.join(temp_dir, "working.img")
            _notify_progress(progress_callback, 0, 100, f"Creating blank {disk_format.label} image...")
            create_blank_floppy_image(
                working_img,
                disk_format,
                volume_label=volume_label,
                cancel_callback=cancel_callback,
            )
            if eseq_disk:
                _raise_if_cancelled(cancel_callback)
                _notify_progress(progress_callback, 10, 100, "Adding empty PIANODIR.FIL...")
                _write_empty_pianodir_to_image(working_img, temp_dir, cancel_callback=cancel_callback)
            _notify_progress(progress_callback, 20, 100, f"Writing floppy {drive_info.path}...")

            def write_progress(step, total, message):
                if total and total > 0:
                    clamped_step = max(0, min(int(step), int(total)))
                    mapped_step = 20 + int((clamped_step / int(total)) * 77)
                    _notify_progress(progress_callback, mapped_step, 100, message)
                else:
                    _notify_progress(progress_callback, 20, 100, message)

            _write_block_device(
                working_img,
                drive_info.path,
                progress_callback=write_progress,
                cancel_callback=cancel_callback,
            )
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 98, 100, "Verifying formatted floppy...")
            verification = _verify_physical_floppy_contents(
                working_img, "floppy_usb", drive_info, disk_format,
                progress_callback=progress_callback, cancel_callback=cancel_callback,
                verify_entire_image=True,
            )
            _notify_progress(progress_callback, 100, 100, "Opening formatted floppy...")
            _raise_if_cancelled(cancel_callback)
            session = cls(
                drive_info.path,
                "img",
                temp_dir,
                working_img,
                disk_format,
                YamahaRepairResult("Formatted blank Yamaha Disklavier floppy.", False),
                source_kind="floppy_usb",
                source_name=f"{drive_info.path} - {disk_format.label}",
                drive_info=drive_info,
            )
            session.last_write_verification = verification
            return session
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def format_greaseweazle_floppy(
        cls,
        gw_source,
        *,
        eseq_disk=False,
        volume_label="YAMAHA",
        progress_callback=None,
        cancel_callback=None,
    ):
        if not isinstance(gw_source, GreaseweazleFloppySource):
            raise FloppyImageError("Invalid Greaseweazle source selection.")

        temp_dir = tempfile.mkdtemp(prefix="aps_format_gw_floppy_")
        try:
            working_img = os.path.join(temp_dir, "working.img")
            _notify_progress(progress_callback, 0, 5, f"Creating blank {gw_source.disk_format.label} image...")
            create_blank_floppy_image(
                working_img,
                gw_source.disk_format,
                volume_label=volume_label,
                cancel_callback=cancel_callback,
            )
            if eseq_disk:
                _raise_if_cancelled(cancel_callback)
                _notify_progress(progress_callback, 1, 5, "Adding empty PIANODIR.FIL...")
                _write_empty_pianodir_to_image(working_img, temp_dir, cancel_callback=cancel_callback)
            _notify_progress(progress_callback, 2, 5, f"Writing Greaseweazle drive {gw_source.drive}...")
            write_sector_map = _gw_write_floppy(
                gw_source,
                working_img,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
            )
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 4, 5, "Verifying formatted floppy...")
            read_image_listing(working_img)
            _notify_progress(progress_callback, 5, 5, "Opening formatted floppy...")
            _raise_if_cancelled(cancel_callback)
            return cls(
                working_img,
                "img",
                temp_dir,
                working_img,
                gw_source.disk_format,
                YamahaRepairResult("Formatted blank Yamaha Disklavier floppy.", False),
                source_kind="floppy_gw",
                source_name=gw_source.display_name,
                gw_source=gw_source,
                gw_sector_reports=_gw_sector_reports(
                    _gw_sector_report(
                        "write",
                        write_sector_map,
                        title="Greaseweazle Write Sector Map",
                        summary=f"Wrote {gw_source.disk_format.label} to {gw_source.display_name}.",
                        disk_format=gw_source.disk_format,
                    ),
                ),
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def create_blank_session(
        cls,
        disk_format,
        *,
        source_ext="img",
        eseq_disk=False,
        volume_label="YAMAHA",
        pianodir_metadata=None,
        progress_callback=None,
        cancel_callback=None,
    ):
        if not isinstance(disk_format, DiskFormat):
            raise FloppyImageError("Invalid disk format.")

        source_ext = (source_ext or "img").lower().lstrip(".")
        if source_ext not in SUPPORTED_IMAGE_EXTENSIONS:
            raise FloppyImageError(_unsupported_image_type_message(source_ext, for_output=True))

        temp_dir = tempfile.mkdtemp(prefix="aps_new_image_")
        try:
            working_img = os.path.join(temp_dir, "working.img")
            source_name = f"Untitled {disk_format.label} {source_ext.upper()} image"
            _notify_progress(progress_callback, 0, 4, f"Creating blank {disk_format.label} image...")
            create_blank_floppy_image(
                working_img,
                disk_format,
                volume_label=volume_label,
                cancel_callback=cancel_callback,
            )
            if eseq_disk:
                _raise_if_cancelled(cancel_callback)
                _notify_progress(progress_callback, 1, 4, "Adding empty PIANODIR.FIL...")
                _write_empty_pianodir_to_image(
                    working_img,
                    temp_dir,
                    metadata=pianodir_metadata,
                    cancel_callback=cancel_callback,
                )
                source_name = f"Untitled {disk_format.label} E-SEQ {source_ext.upper()} image"
            _notify_progress(progress_callback, 2, 4, "Verifying blank image...")
            read_image_listing(working_img)
            _notify_progress(progress_callback, 4, 4, "Opening new image...")
            _raise_if_cancelled(cancel_callback)
            return cls(
                os.path.join(temp_dir, f"untitled.{source_ext}"),
                source_ext,
                temp_dir,
                working_img,
                disk_format,
                YamahaRepairResult("New blank image created.", False),
                source_kind="new_image",
                source_name=source_name,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def recover(cls, load_kind, source, progress_callback=None, cancel_callback=None):
        if load_kind == "image":
            return cls._recover_image(source, progress_callback=progress_callback, cancel_callback=cancel_callback)
        if load_kind == "floppy_usb":
            return cls._recover_usb_floppy(source, progress_callback=progress_callback, cancel_callback=cancel_callback)
        if load_kind == "floppy_gw":
            return cls._recover_greaseweazle(source, progress_callback=progress_callback, cancel_callback=cancel_callback)
        raise FloppyImageError(f"Unsupported disk recovery kind: {load_kind}")

    @classmethod
    def _recover_image(cls, source, progress_callback=None, cancel_callback=None):
        disk_format_hint = None
        if isinstance(source, ImageRecoverySource):
            source_path = source.path
            disk_format_hint = source.disk_format
        else:
            source_path = source
        source_path = os.path.abspath(source_path)
        source_ext = image_extension(source_path)
        if source_ext not in SUPPORTED_IMAGE_EXTENSIONS:
            raise FloppyImageError(_unsupported_image_type_message(source_ext))

        temp_dir = tempfile.mkdtemp(prefix="aps_recover_image_")
        try:
            _raise_if_cancelled(cancel_callback)
            hint_note = ""
            if isinstance(disk_format_hint, DiskFormat):
                hint_note = f" Recovery was run with the disk format hint: {disk_format_hint.label}."
            if source_ext in RAW_IMAGE_EXTENSIONS:
                source_copy = os.path.join(temp_dir, "source_recovery.img")
                _notify_progress(progress_callback, 5, 100, "Copying image for recovery...")
                shutil.copy2(source_path, source_copy)
                return cls._recover_from_raw_image(
                    source_copy,
                    temp_dir,
                    source_name=f"Recovered from {os.path.basename(source_path)}",
                    extra_note="The original image file was not modified." + hint_note,
                    disk_format_hint=disk_format_hint,
                    gw_sector_reports=_gw_sector_reports(
                        _gw_recovery_no_sector_report(
                            summary=(
                                f"Recovered {os.path.basename(source_path)} from a raw sector image. "
                                "No Greaseweazle read or conversion sector map was available to chart."
                            ),
                            disk_format=disk_format_hint,
                        )
                    ),
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                )

            last_error = None
            candidate_formats = _conversion_candidate_formats(
                source_path,
                source_ext,
                disk_format_hint=disk_format_hint,
            )
            for disk_format in candidate_formats:
                _raise_if_cancelled(cancel_callback)
                converted = os.path.join(temp_dir, f"source_recovery_{disk_format.key.replace('.', '_')}.img")
                try:
                    _notify_progress(
                        progress_callback,
                        10,
                        100,
                        f"Converting {source_ext.upper()} image for {disk_format.label} recovery...",
                    )
                    conversion_output = _gw_convert(
                        source_path,
                        converted,
                        disk_format.key,
                        cancel_callback=cancel_callback,
                        allow_sector_failures=True,
                    )
                    conversion_sector_map = _parse_gw_sector_map(conversion_output, disk_format)
                    if (
                        not isinstance(disk_format_hint, DiskFormat)
                        and conversion_sector_map.get("found") == 0
                        and conversion_sector_map.get("total")
                    ):
                        raise FloppyImageError(
                            f"Greaseweazle found 0 sectors while trying {disk_format.label}; trying another format."
                        )
                    validation_note = ""
                    try:
                        _validate_converted_image_matches_boot_hint(converted, disk_format)
                    except ConvertedImageFormatMismatchError as exc:
                        if not isinstance(disk_format_hint, DiskFormat):
                            raise
                        detected_label = (
                            exc.suggested_format.label
                            if isinstance(exc.suggested_format, DiskFormat)
                            else exc.hinted_label
                            or "another format"
                        )
                        validation_note = (
                            f" The converted boot sector looked like {detected_label}, "
                            f"but recovery continued with the selected {disk_format.label} format."
                        )
                    except FloppyImageError as exc:
                        if not isinstance(disk_format_hint, DiskFormat):
                            raise
                        validation_note = (
                            f" Converted image geometry validation reported '{exc}', "
                            f"but recovery continued with the selected {disk_format.label} format."
                        )
                    session = cls._recover_from_raw_image(
                        converted,
                        temp_dir,
                        source_name=f"Recovered from {os.path.basename(source_path)}",
                        extra_note=(
                            "The original image file was not modified."
                            + hint_note
                            + _gw_recovery_sector_note(conversion_sector_map, disk_format)
                            + validation_note
                        ),
                        disk_format_hint=disk_format_hint,
                        gw_sector_reports=_gw_sector_reports(
                            _gw_recovery_sector_report(
                                conversion_sector_map,
                                summary=(
                                    f"Recovered {os.path.basename(source_path)} by converting "
                                    f"the source image as {disk_format.label}."
                                ),
                                disk_format=disk_format,
                            )
                        ),
                        progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                    )
                    # A recovered session edits a temporary IMG. Keep the
                    # original conversion source protected from Save As too.
                    session.recovery_source_path = source_path
                    return session
                except (FloppyOperationCancelled, _Fat12RecoveryAmbiguityError):
                    raise
                except Exception as exc:
                    last_error = exc

            detail = f" Last error: {last_error}" if last_error else ""
            raise FloppyImageError(
                "Recovery could not convert this image into raw floppy sectors. "
                "Try Autodetect, choose a different disk format, or use a raw IMG/BIN capture if one is available."
                + detail
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def _recover_usb_floppy(cls, drive_info, progress_callback=None, cancel_callback=None, *, temporary_parent=None):
        disk_format_hint = None
        if isinstance(drive_info, FloppyRecoverySource):
            disk_format_hint = drive_info.disk_format
            drive_info = drive_info.drive_info
        if not isinstance(drive_info, FloppyDriveInfo):
            raise FloppyImageError("Invalid floppy drive selection.")

        temp_dir = tempfile.mkdtemp(prefix="aps_recover_floppy_", dir=temporary_parent)
        try:
            source_copy = os.path.join(temp_dir, "source_recovery.img")
            read_size = (
                disk_format_hint.size_bytes
                if isinstance(disk_format_hint, DiskFormat)
                else drive_info.size_bytes
            )
            if int(read_size or 0) <= 0:
                read_size = _YAMAHA_TOTAL_SIZE
            diagnostics = _new_usb_floppy_recovery_diagnostics(
                drive_info,
                disk_format_hint,
                read_size,
                sector_size=USB_FLOPPY_RECOVERY_SECTOR_SIZE,
                soft_deadline_seconds=USB_FLOPPY_RECOVERY_SOFT_DEADLINE_SECONDS,
            )
            _notify_progress(
                progress_callback,
                0,
                100,
                "Copying a floppy image for recovery (five-minute soft limit)...",
                read_phase="read",
            )
            diagnostics = _read_block_device_recovery_image(
                drive_info.path,
                source_copy,
                read_size,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                diagnostics=diagnostics,
            )
            diagnostics = retain_floppy_recovery_capture(source_copy, diagnostics, temporary_parent=temporary_parent)
            read_note = _usb_recovery_read_note(diagnostics)
            format_note = ""
            if isinstance(disk_format_hint, DiskFormat):
                format_note = (
                    f" Recovery was run with the disk format hint: {disk_format_hint.label} "
                    f"({display_bytes(disk_format_hint.size_bytes)})."
                )
            return cls._recover_from_raw_image(
                source_copy,
                temp_dir,
                source_name=f"Recovered from {drive_info.display_name}",
                extra_note=f"{read_note}{format_note} The source floppy was not modified.",
                disk_format_hint=disk_format_hint,
                recovery_diagnostics=diagnostics,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
            )
        except Exception as exc:
            details = dict(getattr(exc, "diagnostics", None) or locals().get("diagnostics") or {})
            if isinstance(exc, FloppyOperationCancelled):
                details["recovery_cancelled"] = True
            _finalize_recovery_diagnostics(details)
            retained_in_original_dir = False
            try:
                details = retain_floppy_recovery_capture(source_copy, details, temporary_parent=temporary_parent)
            except OSError as retain_error:
                # Keep the original acquisition if copying the retained bundle
                # fails, so a disk-space error cannot erase recovered bytes.
                retained_in_original_dir = os.path.isfile(source_copy)
                if retained_in_original_dir:
                    details["partial_capture_path"] = source_copy
                details["capture_retention_error"] = str(retain_error)
            exc.diagnostics = details
            if not retained_in_original_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def _recover_greaseweazle(cls, gw_source, progress_callback=None, cancel_callback=None):
        if not isinstance(gw_source, GreaseweazleFloppySource):
            raise FloppyImageError("Invalid Greaseweazle source selection.")

        def candidate_progress(step, total, message):
            # Failed decoding/repair may trigger another physical capture.
            # Reading is complete only when a usable candidate is established.
            _notify_progress(progress_callback, step, total, str(message))

        temp_dir = tempfile.mkdtemp(prefix="aps_recover_gw_")
        try:
            attempts = [
                GreaseweazleFloppySource(
                    device_path=gw_source.device_path,
                    drive=gw_source.drive,
                    disk_format=gw_source.disk_format,
                    archival_quality=gw_source.archival_quality,
                    revs=gw_source.revs,
                    retries=max(gw_source.retries, 5),
                    capture_save_path=gw_source.capture_save_path,
                    capture_output_ext=gw_source.capture_output_ext,
                    capture_replace_existing=gw_source.capture_replace_existing,
                )
            ]
            if not gw_source.archival_quality:
                attempts.append(
                    GreaseweazleFloppySource(
                        device_path=gw_source.device_path,
                        drive=gw_source.drive,
                        disk_format=gw_source.disk_format,
                        archival_quality=True,
                        revs=max(gw_source.revs, 3),
                        retries=max(gw_source.retries, 5),
                        capture_output_ext="scp",
                    )
                )

            last_error = None
            for attempt_index, attempt in enumerate(attempts, start=1):
                _raise_if_cancelled(cancel_callback)
                capture_ext = "scp" if attempt.archival_quality else "img"
                capture = os.path.join(temp_dir, f"source_recovery_{attempt_index}.{capture_ext}")
                source_img = capture
                read_note = ""
                read_sector_map = {}
                conversion_sector_map = {}
                try:
                    _notify_progress(
                        progress_callback,
                        0,
                        100,
                        f"Reading floppy via Greaseweazle for recovery ({attempt.display_name})...",
                    )
                    read_sector_map = _gw_read_floppy(
                        attempt,
                        capture,
                        progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                    )
                except FloppyOperationCancelled:
                    raise
                except Exception as exc:
                    read_sector_map = _parse_gw_sector_map(str(exc), attempt.disk_format)
                    last_error = exc
                    if not os.path.isfile(capture) or os.path.getsize(capture) <= 0:
                        continue
                    read_note = f"Greaseweazle reported a read error, but a partial {capture_ext.upper()} capture was available: {exc}"

                if attempt.archival_quality and attempt.capture_save_path:
                    _raise_if_cancelled(cancel_callback)
                    save_message = "Saving partial raw SCP capture..." if read_note else "Saving raw SCP capture..."
                    _notify_progress(progress_callback, 68, 100, save_message)
                    capture = _save_greaseweazle_capture_copy(
                        capture, attempt.capture_save_path, cancel_callback=cancel_callback,
                        replace_existing=attempt.capture_replace_existing,
                    )

                if attempt.archival_quality:
                    source_img = os.path.join(temp_dir, f"source_recovery_{attempt_index}.img")
                    try:
                        _notify_progress(progress_callback, 70, 100, "Converting raw SCP capture for recovery...")
                        conversion_output = _gw_convert(
                            capture,
                            source_img,
                            attempt.disk_format.key,
                            cancel_callback=cancel_callback,
                            allow_sector_failures=True,
                        )
                        conversion_sector_map = _parse_gw_sector_map(conversion_output, attempt.disk_format)
                        conversion_note = _gw_recovery_sector_note(conversion_sector_map, attempt.disk_format)
                        if conversion_note:
                            if read_note:
                                read_note += conversion_note
                            else:
                                read_note = "Greaseweazle recovery read completed." + conversion_note
                    except FloppyOperationCancelled:
                        raise
                    except Exception as exc:
                        last_error = exc
                        continue

                try:
                    note = read_note or "Greaseweazle recovery read completed."
                    note += " The source floppy was not modified."
                    session = cls._recover_from_raw_image(
                        source_img,
                        temp_dir,
                        source_name=f"Recovered from {attempt.display_name}",
                        extra_note=note,
                        disk_format_hint=attempt.disk_format,
                        gw_sector_reports=_gw_sector_reports(
                            _gw_recovery_sector_report(
                                read_sector_map,
                                summary=f"Read {attempt.display_name} for recovery.",
                                disk_format=attempt.disk_format,
                            ),
                            _gw_recovery_sector_report(
                                conversion_sector_map,
                                summary=(
                                    f"Recovered {attempt.display_name} by converting "
                                    f"the Greaseweazle capture as {attempt.disk_format.label}."
                                ),
                                disk_format=attempt.disk_format,
                            ),
                        ),
                        progress_callback=candidate_progress,
                        cancel_callback=cancel_callback,
                    )
                    _notify_progress(progress_callback, 100, 100, "Opening recovered files...", read_phase="organize")
                    return session
                except (FloppyOperationCancelled, _Fat12RecoveryAmbiguityError):
                    raise
                except Exception as exc:
                    last_error = exc

            detail = f" Last error: {last_error}" if last_error else ""
            raise FloppyImageError(
                "Greaseweazle recovery could not produce recoverable sector data."
                + detail
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    def _recover_from_raw_image(
        cls,
        source_img,
        temp_dir,
        *,
        source_name,
        extra_note="",
        disk_format_hint=None,
        gw_sector_reports=None,
        recovery_diagnostics=None,
        progress_callback=None,
        cancel_callback=None,
    ):
        _notify_progress(progress_callback, 70, 100, "Preparing floppy contents...", read_phase="organize")
        source_img = os.path.abspath(source_img)
        prepared = os.path.join(temp_dir, "recovery_prepared.img")
        working_img = os.path.join(temp_dir, "working.img")
        diagnostics = (
            recovery_diagnostics
            if isinstance(recovery_diagnostics, dict)
            else None
        )

        def attach_recovery_cancellation(exc):
            if diagnostics is None:
                return
            diagnostics["recovery_cancelled"] = True
            _finalize_recovery_diagnostics(diagnostics)
            exc.diagnostics = dict(diagnostics)

        source_data = None
        if diagnostics is not None:
            try:
                with open(source_img, "rb") as handle:
                    source_data = handle.read()
                _populate_recovery_scan_diagnostics(
                    source_data,
                    diagnostics,
                    disk_format_hint=disk_format_hint,
                )
            except OSError as exc:
                diagnostics["filesystem_repair_error"] = str(exc)
                _finalize_recovery_diagnostics(diagnostics)
                raise FloppyRecoveryError(
                    f"Recovery could not inspect the copied floppy image: {exc}\n\n"
                    f"{diagnostics['human_report']}",
                    diagnostics=diagnostics,
                ) from exc
        try:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 72, 100, "Trying Yamaha/FAT repair before carving files...")
            repair_result = prepare_yamaha_image(source_img, prepared)
            with open(prepared, "rb") as handle:
                prepared_data = handle.read()
            # Other recovery readers also accept non-FAT filesystems. Their
            # directory attributes do not share DOS hidden/system semantics.
            visible_data = (
                _clear_fat12_hidden_system_flags(prepared_data)
                if _geometry_from_boot_sector(prepared_data[:512]) is not None
                else prepared_data
            )
            visible_data, supplemental = _supplement_recovery_directory(visible_data, diagnostics)
            if visible_data != prepared_data:
                with open(prepared, "wb") as handle:
                    handle.write(visible_data)
            disk_format = _disk_format_for_image(prepared)
            listing = read_image_listing(prepared)
            if listing.entries:
                listing_counts = _listing_recovery_kind_counts(
                    listing, prepared,
                    inspect_signatures=_geometry_from_boot_sector(prepared_data[:512]) is not None,
                )
                if diagnostics is not None:
                    diagnostics.update(listing_counts)
                    diagnostics["filesystem_repair_succeeded"] = True
                    _finalize_recovery_diagnostics(diagnostics)
                shutil.copy2(prepared, working_img)
                note = "Recovery opened a repaired editable image copy. Review before saving."
                if supplemental:
                    note += f" Recovered {supplemental} song(s) from allocated data beyond damaged directory entries."
                if extra_note:
                    note += f" {str(extra_note).strip()}"
                return cls(
                    working_img,
                    "img",
                    temp_dir,
                    working_img,
                    disk_format,
                    YamahaRepairResult(
                        note, True,
                        boot_sector_repaired=repair_result.boot_sector_repaired,
                    ),
                    source_kind="recovered_image",
                    source_name=source_name,
                    gw_sector_reports=gw_sector_reports,
                    recovery_diagnostics=diagnostics,
                )
        except FloppyOperationCancelled as exc:
            attach_recovery_cancellation(exc)
            raise
        except _Fat12RecoveryAmbiguityError:
            raise
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["filesystem_repair_succeeded"] = False
                diagnostics["filesystem_repair_error"] = " ".join(str(exc).split())[:500]

        try:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(
                progress_callback,
                78,
                100,
                "Scanning raw image for recoverable songs...",
            )
        except FloppyOperationCancelled as exc:
            attach_recovery_cancellation(exc)
            raise
        if source_data is None:
            with open(source_img, "rb") as handle:
                source_data = handle.read()

        recovered_files = _recover_file_candidates_from_raw_image_bytes(
            source_data,
            disk_format_hint=disk_format_hint,
            diagnostics=diagnostics,
        )
        if os.path.isfile(prepared):
            try:
                with open(prepared, "rb") as handle:
                    prepared_data = handle.read()
                if prepared_data != source_data:
                    recovered_files.extend(
                        _recover_file_candidates_from_raw_image_bytes(
                            prepared_data,
                            disk_format_hint=disk_format_hint,
                        )
                    )
            except OSError:
                pass

        # Compare original bytes from both scans once, before generating unique
        # filenames/order keys that would make identical copies look different.
        dedupe_diagnostics = diagnostics if diagnostics is not None else {}
        recovered_files = _dedupe_recovered_files(recovered_files, diagnostics=dedupe_diagnostics)
        if any(item.validation_error for item in recovered_files):
            diagnostics = dedupe_diagnostics

        if diagnostics is not None:
            diagnostics.update(_recovery_file_kind_counts(recovered_files))
            if not recovered_files:
                _finalize_recovery_diagnostics(diagnostics)
                primary_message = _usb_recovery_no_data_message(diagnostics)
                raise FloppyRecoveryError(
                    f"{primary_message}\n\n{diagnostics['human_report']}",
                    diagnostics=diagnostics,
                )

        try:
            recovered_img, disk_format = _write_recovered_files_to_image(
                recovered_files,
                temp_dir,
                source_data,
                disk_format_hint=disk_format_hint,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                diagnostics=diagnostics,
            )
            shutil.copy2(recovered_img, working_img)
        except FloppyOperationCancelled as exc:
            attach_recovery_cancellation(exc)
            raise
        except Exception as exc:
            if diagnostics is None:
                raise
            diagnostics["recovery_output_error"] = " ".join(str(exc).split())[:500]
            _finalize_recovery_diagnostics(diagnostics)
            raise FloppyRecoveryError(
                f"Recovery found identifiable data but could not create the editable recovery image: {exc}\n\n"
                f"{diagnostics['human_report']}",
                diagnostics=diagnostics,
            ) from exc
        note = (
            f"Recovery created an editable image copy from "
            f"{sum(not item.validation_error for item in recovered_files)} recovered file(s). "
            "Some names, order, or damaged song data may be missing."
        )
        if dedupe_diagnostics.get("damaged_midi_files"):
            note += (
                f"\n{dedupe_diagnostics['recovered_midi_files']} MIDI file(s) passed structural validation. "
                f"{dedupe_diagnostics['damaged_midi_files']} damaged MIDI candidate(s) were excluded from the image "
                f"and retained for manual recovery in {dedupe_diagnostics['damaged_midi_directory']}."
            )
        ambiguities = _format_eseq_recovery_ambiguities(dedupe_diagnostics.get("eseq_recovery_ambiguities"))
        if ambiguities:
            note += "\n" + "\n".join(ambiguities)
        if extra_note:
            note += f" {str(extra_note).strip()}"
        if diagnostics is not None:
            _finalize_recovery_diagnostics(diagnostics)
        return cls(
            working_img,
            "img",
            temp_dir,
            working_img,
            disk_format,
            YamahaRepairResult(note, True),
            source_kind="recovered_image",
            source_name=source_name,
            gw_sector_reports=gw_sector_reports,
            recovery_diagnostics=dedupe_diagnostics,
        )

    @property
    def mode_name(self):
        return "Floppy Disk" if self.source_kind.startswith("floppy") else "Image Mode"

    @classmethod
    def _from_pianodisc_system3_image(
        cls,
        source_path,
        source_ext,
        temp_dir,
        working_img_path,
        *,
        source_kind="image",
        source_name=None,
        drive_info=None,
        gw_sector_reports=None,
    ):
        try:
            with open(working_img_path, "rb") as handle:
                conversion = pianodisc_system3.convert_pianodisc_system3_image(handle.read())
        except (OSError, pianodisc_system3.PianoDiscSystem3Error) as exc:
            raise FloppyImageError(f"Could not read PianoDisc System 3 image: {exc}") from exc

        virtual_files = {item.filename: item.data for item in conversion.files}
        return cls(
            source_path,
            source_ext,
            temp_dir,
            working_img_path,
            DiskFormat(
                "pianodisc.system3",
                "PianoDisc System 3 (read-only)",
                os.path.getsize(working_img_path),
            ),
            YamahaRepairResult(
                "PianoDisc System 3 songs were decoded to Standard MIDI files. "
                "The source image is read-only and was not modified.",
                False,
            ),
            source_kind=source_kind,
            source_name=source_name or os.path.basename(source_path),
            drive_info=drive_info,
            gw_sector_reports=gw_sector_reports,
            virtual_files=virtual_files,
            conversion_warnings=conversion.errors,
            read_only_format="pianodisc_system3",
        )

    @classmethod
    def _load_raw(cls, source_path, source_ext, temp_dir, progress_callback=None, cancel_callback=None):
        source_copy = os.path.join(temp_dir, "source.img")
        working_img = os.path.join(temp_dir, "working.img")
        _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 1, 4, "Copying raw floppy image...")
        shutil.copy2(source_path, source_copy)
        try:
            with open(source_copy, "rb") as handle:
                is_pianodisc = pianodisc_system3.looks_like_pianodisc_system3_bytes(handle.read())
        except OSError:
            is_pianodisc = False
        if is_pianodisc:
            _notify_progress(progress_callback, 3, 4, "Decoding PianoDisc System 3 songs...")
            return cls._from_pianodisc_system3_image(
                source_path,
                source_ext,
                temp_dir,
                source_copy,
            )
        volume_name = _hfs_volume_name(source_copy)
        if volume_name:
            raise FloppyImageError(
                f"This appears to be a Macintosh HFS floppy image (volume '{volume_name}'), "
                "not an IBM/Yamaha FAT floppy image. APS MIDI Prep Tool cannot open Macintosh HFS volumes "
                "for Yamaha editing."
            )
        _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 2, 4, "Preparing editable floppy image...")
        repair_result = prepare_yamaha_image(source_copy, working_img)
        _raise_if_cancelled(cancel_callback)
        _notify_progress(progress_callback, 3, 4, "Scanning floppy contents...")
        disk_format = _disk_format_for_image(working_img)
        read_image_listing(working_img)
        _raise_if_cancelled(cancel_callback)
        return cls(source_path, source_ext, temp_dir, working_img, disk_format, repair_result)

    @classmethod
    def _load_converted(
        cls,
        source_path,
        source_ext,
        temp_dir,
        disk_format_hint=None,
        progress_callback=None,
        cancel_callback=None,
    ):
        last_error = None
        conversion_failure_sector_maps = []
        candidate_formats = _conversion_candidate_formats(
            source_path,
            source_ext,
            disk_format_hint=disk_format_hint,
        )
        for disk_format in candidate_formats:
            is_first_candidate = disk_format == candidate_formats[0]
            _raise_if_cancelled(cancel_callback)
            candidate = os.path.join(temp_dir, f"candidate_{disk_format.key.replace('.', '_')}.img")
            prepared = os.path.join(temp_dir, f"prepared_{disk_format.key.replace('.', '_')}.img")
            try:
                _notify_progress(
                    progress_callback,
                    1,
                    4,
                    f"Converting image to editable {disk_format.label}...",
                )
                conversion_output = _gw_convert(
                    source_path,
                    candidate,
                    disk_format.key,
                    cancel_callback=cancel_callback,
                    allow_sector_failures=True,
                )
                conversion_sector_map = _parse_gw_sector_map(conversion_output, disk_format)
                try:
                    with open(candidate, "rb") as handle:
                        is_pianodisc = pianodisc_system3.looks_like_pianodisc_system3_bytes(
                            handle.read()
                        )
                except OSError:
                    is_pianodisc = False
                if is_pianodisc:
                    _notify_progress(
                        progress_callback,
                        3,
                        4,
                        "Decoding PianoDisc System 3 songs...",
                    )
                    return cls._from_pianodisc_system3_image(
                        source_path,
                        source_ext,
                        temp_dir,
                        candidate,
                        gw_sector_reports=_gw_sector_reports(
                            _gw_sector_report(
                                "convert",
                                conversion_sector_map,
                                title="Greaseweazle Conversion Sector Map",
                                summary=(
                                    f"Converted {os.path.basename(source_path)} as "
                                    "a PianoDisc System 3 disk."
                                ),
                                disk_format=disk_format,
                            )
                        ),
                    )
                try:
                    _validate_converted_image_matches_boot_hint(candidate, disk_format)
                except ConvertedImageFormatMismatchError as exc:
                    if isinstance(disk_format_hint, DiskFormat):
                        raise GreaseweazleConversionError(
                            str(exc),
                            sector_map=_parse_gw_sector_map(conversion_output, disk_format),
                            disk_format=disk_format,
                            capture_path=source_path,
                            reason="format_mismatch",
                            suggested_format=exc.suggested_format,
                        ) from exc
                    raise
                except FloppyImageError as exc:
                    if isinstance(disk_format_hint, DiskFormat):
                        raise GreaseweazleConversionError(
                            str(exc),
                            sector_map=_parse_gw_sector_map(conversion_output, disk_format),
                            disk_format=disk_format,
                            capture_path=source_path,
                        ) from exc
                    raise
                _raise_if_cancelled(cancel_callback)
                _notify_progress(progress_callback, 2, 4, "Preparing editable floppy image...")
                try:
                    repair_result = prepare_yamaha_image(candidate, prepared)
                    _raise_if_cancelled(cancel_callback)
                    _notify_progress(progress_callback, 3, 4, "Scanning floppy contents...")
                    detected_format = _disk_format_for_image(prepared)
                    if detected_format.size_bytes != disk_format.size_bytes:
                        raise FloppyImageError(
                            "Converted image did not match the requested disk size. "
                            f"Requested {disk_format.label}, but the converted image looks like {detected_format.label}."
                        )
                    read_image_listing(prepared)
                except FloppyImageError as exc:
                    can_treat_blank_success_as_final = (
                        isinstance(disk_format_hint, DiskFormat)
                        or (str(source_ext or "").lower().lstrip(".") == "hfe" and is_first_candidate)
                    )
                    if (
                        can_treat_blank_success_as_final
                        and _converted_image_appears_blank_or_unformatted(candidate, disk_format, conversion_sector_map)
                    ):
                        filename = os.path.basename(source_path) or "This image"
                        raise BlankDiskImageError(
                            f"{filename} appears to be a blank or unformatted {disk_format.label} disk image. "
                            "No Yamaha/FAT directory or recoverable MIDI/E-SEQ data was found.",
                            disk_format=disk_format,
                            sector_map=conversion_sector_map,
                            source_path=source_path,
                        ) from exc
                    raise
                working_img = os.path.join(temp_dir, "working.img")
                shutil.move(prepared, working_img)
                _raise_if_cancelled(cancel_callback)
                return cls(
                    source_path,
                    source_ext,
                    temp_dir,
                    working_img,
                    disk_format,
                    repair_result,
                    gw_sector_reports=_gw_sector_reports(
                        _gw_sector_report(
                            "convert",
                            conversion_sector_map,
                            title="Greaseweazle Conversion Sector Map",
                            summary=f"Converted {os.path.basename(source_path)} as {disk_format.label}.",
                            disk_format=disk_format,
                        )
                    ),
                )
            except FloppyOperationCancelled:
                raise
            except (BlankDiskImageError, _Fat12RecoveryAmbiguityError):
                raise
            except GreaseweazleConversionError as exc:
                can_treat_blank_failure_as_final = (
                    isinstance(disk_format_hint, DiskFormat)
                    or (str(source_ext or "").lower().lstrip(".") == "hfe" and is_first_candidate)
                )
                if (
                    can_treat_blank_failure_as_final
                    and _converted_image_appears_blank_or_unformatted(candidate, disk_format, exc.sector_map)
                ):
                    filename = os.path.basename(source_path) or "This image"
                    raise BlankDiskImageError(
                        f"{filename} appears to be a blank or unformatted {disk_format.label} disk image. "
                        "No Yamaha/FAT directory or recoverable MIDI/E-SEQ data was found.",
                        disk_format=disk_format,
                        sector_map=exc.sector_map,
                        source_path=source_path,
                    ) from exc
                last_error = exc
                if exc.sector_map:
                    conversion_failure_sector_maps.append(exc.sector_map)
                if isinstance(disk_format_hint, DiskFormat):
                    raise GreaseweazleConversionError(
                        str(exc),
                        sector_map=exc.sector_map,
                        disk_format=disk_format,
                        capture_path=source_path,
                        reason=exc.reason,
                        suggested_format=exc.suggested_format,
                    ) from exc
            except Exception as exc:
                last_error = exc
                if isinstance(disk_format_hint, DiskFormat):
                    raise

        if _should_probe_non_fat_gw_image(
            source_path,
            source_ext,
            disk_format_hint,
            conversion_failure_sector_maps,
        ):
            non_fat = _detect_non_fat_gw_image(
                source_path,
                source_ext,
                temp_dir,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
            )
            if non_fat is not None:
                disk_format = non_fat["disk_format"]
                volume_name = non_fat.get("volume_name") or "Untitled"
                raise GreaseweazleConversionError(
                    "Greaseweazle decoded this SCP as "
                    f"{disk_format.label} (volume '{volume_name}'), not an IBM/Yamaha FAT floppy. "
                    "APS MIDI Prep Tool cannot open Macintosh HFS volumes for Yamaha editing, "
                    "but it can save the decoded sector image without opening it.",
                    sector_map=non_fat.get("sector_map") or {},
                    disk_format=disk_format,
                    capture_path=source_path,
                    reason="non_fat_format",
                    details={"volume_name": volume_name},
                )

        detail = f" Last error: {last_error}" if last_error else ""
        raise FloppyImageError(
            "Could not convert this image into an editable FAT floppy image. "
            "Make sure the source is a supported floppy image and that Greaseweazle can convert it."
            + detail
        )

    def cleanup(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _assert_session_current(self):
        if getattr(self, "reload_required", False):
            raise ImageSessionRefreshError(IMAGE_RELOAD_WARNING)

    def list_entries(self):
        FloppyImageSession._assert_session_current(self)
        if self.virtual_files:
            entries = [
                ImageEntry(
                    path=path,
                    size=len(data),
                    packed_size=len(data),
                )
                for path, data in self.virtual_files.items()
            ]
            return ImageListing(
                entries=entries,
                free_space=0,
                cluster_size=pianodisc_system3.SECTOR_SIZE,
            )
        return read_image_listing(self.working_img_path)

    def _run_mtools(self, args, message, cancel_callback=None):
        _run_command(args, message, cancel_callback=cancel_callback)

    def _extract_from_image(self, source_img, image_path, dest_path, cancel_callback=None):
        if os.path.exists(dest_path):
            os.remove(dest_path)
        _raise_if_cancelled(cancel_callback)
        data = None
        try:
            # The image reader loads the entire source. On a physical floppy
            # that reads unused sectors (and possibly beyond the filesystem)
            # for every file comparison. Let bounded, cancellable mcopy read
            # only the requested file from block devices instead.
            if not _is_block_device_path(source_img):
                data = _read_fat12_file_bytes(source_img, image_path)
        except (AmbiguousDosFilenameError, _Fat12CorruptionError):
            raise
        except FloppyImageError:
            pass
        if data is None:
            mcopy = _require_command("mcopy")
            literal_path = image_path
            if any(char in image_path for char in "*?[]") and os.path.isfile(source_img):
                _, literal_path = _resolve_fat12_edit_path(source_img, image_path)
            mcopy_dest_path, cleanup_dir = _mtools_host_destination_path(dest_path, image_path)
            try:
                self._run_mtools(
                    [mcopy, "-i", source_img, mtools_path(literal_path), _mcopy_destination_argument(mcopy_dest_path)],
                    f"Could not extract {image_path} from image",
                    cancel_callback=cancel_callback,
                )
                if cleanup_dir:
                    shutil.copy2(mcopy_dest_path, dest_path)
            finally:
                if cleanup_dir:
                    shutil.rmtree(cleanup_dir, ignore_errors=True)
            return

        with open(dest_path, "wb") as handle:
            handle.write(data)
        _raise_if_cancelled(cancel_callback)

    def extract_file(self, image_path):
        FloppyImageSession._assert_session_current(self)
        normalized = _normalize_image_path(image_path)
        cached = self._extracted_files.get(normalized)
        if cached and os.path.isfile(cached):
            return cached

        dest_path = _temporary_song_path(self.extracted_dir, normalized)
        if self.virtual_files:
            data = self.virtual_files.get(normalized)
            if data is None:
                raise FloppyImageError(f"The decoded file was not found: {image_path}")
            with open(dest_path, "wb") as handle:
                handle.write(data)
        else:
            self._extract_from_image(self.working_img_path, normalized, dest_path)
        self._extracted_files[normalized] = dest_path
        return dest_path

    def _patched_metadata_path(self, source_path, image_path=None, *, new_title=None, order_key=None):
        dest_path = _temporary_song_path(self.patched_dir, source_path)
        if image_path and _host_file_is_eseq(source_path):
            if new_title is not None:
                error_msg = update_eseq_title_to_path(source_path, new_title, dest_path)
            else:
                shutil.copy2(source_path, dest_path)
                error_msg = None
            if error_msg:
                raise FloppyImageError(error_msg)
            if order_key is not None:
                error_msg = update_eseq_order_key(dest_path, order_key)
                if error_msg:
                    raise FloppyImageError(error_msg)
            return dest_path

        if new_title is None:
            shutil.copy2(source_path, dest_path)
            return dest_path

        error_msg = update_midi_title_to_path(source_path, new_title, dest_path)
        if error_msg:
            raise FloppyImageError(error_msg)
        return dest_path

    def _source_pianodir_title_bytes(self, excluded_paths, renames, cancel_callback=None):
        """Keep source catalog titles for songs whose metadata is unchanged."""
        key = lambda path: dos_filename_key(_normalize_image_path(path))
        excluded = {key(path) for path in excluded_paths}
        renamed = {key(source): target for source, target in renames.items()}
        titles = {}
        ambiguous = set()
        for entry in self.list_entries().entries:
            _raise_if_cancelled(cancel_callback)
            if not is_pianodir_path(entry.path) or key(entry.path) in excluded:
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="catalog_titles_", dir=self.extracted_dir) as directory:
                    local_path = os.path.join(directory, PIANODIR_FILENAME)
                    self._extract_from_image(
                        self.working_img_path, entry.path, local_path,
                        cancel_callback=cancel_callback,
                    )
                    with open(local_path, "rb") as handle:
                        metadata = yamaha_metadata_from_pianodir_bytes(handle.read())
            except FloppyOperationCancelled:
                raise
            except (OSError, ValueError, FloppyImageError):
                # Invalid optional catalogs have always been rebuilt from
                # valid song headers. Do not turn them into required inputs.
                continue
            directory = os.path.dirname(_normalize_image_path(entry.path))
            for song in metadata.songs:
                source = "/".join(part for part in (directory, song.filename) if part)
                source_key = key(source)
                if source_key in excluded:
                    continue
                destination_key = key(renamed.get(source_key, source))
                if destination_key in titles:
                    ambiguous.add(destination_key)
                titles[destination_key] = song.pianodir_title_bytes
        return {path: title for path, title in titles.items() if path not in ambiguous}

    def _write_generated_pianodir(
        self,
        target_img,
        pianodir_metadata=None,
        eseq_variant=None,
        eseq_directory_order=None,
        cancel_callback=None,
        catalog_title_bytes=None,
        directories=None,
        metadata_by_directory=None,
    ):
        eseq_variant = _normalized_eseq_variant(eseq_variant)
        directory_filename = _eseq_directory_filename_for_variant(eseq_variant)
        directory_order = {
            dos_filename_key(_normalize_image_path(path)): bytes(order_key or b"")
            for path, order_key in dict(eseq_directory_order or {}).items()
        }
        listing = read_image_listing(target_img)
        existing = {}
        groups = {}

        for entry in listing.entries:
            _raise_if_cancelled(cancel_callback)
            parent, _, name = entry.path.rpartition("/")
            if directories is not None and parent not in directories:
                continue
            if name.upper() == directory_filename:
                existing[parent] = entry.path
                # Deleting the final song must also clear its catalog record.
                groups.setdefault(parent, [])
                continue
            if is_eseq_directory_path(entry.path):
                continue

            extracted_path = _temporary_song_path(self.extracted_dir, entry.path)
            self._extract_from_image(
                target_img,
                entry.path,
                extracted_path,
                cancel_callback=cancel_callback,
            )
            if not _host_file_matches_eseq_variant(extracted_path, eseq_variant):
                continue

            title = extract_eseq_title_from_file(extracted_path)
            if title.startswith("Error"):
                title = ""
            if not title and eseq_variant == ESEQ_VARIANT_CLAVINOVA:
                title = os.path.splitext(os.path.basename(entry.path))[0]
            groups.setdefault(parent, []).append(
                PianodirTrackEntry(
                    image_path=entry.path,
                    local_path=extracted_path,
                    title=title,
                    short_name_bytes=getattr(entry, "short_name_bytes", b""),
                    catalog_title_bytes=(catalog_title_bytes or {}).get(
                        dos_filename_key(_normalize_image_path(entry.path)),
                    ),
                )
            )

        def entry_sort_key(item):
            mapped_key = directory_order.get(dos_filename_key(_normalize_image_path(item.image_path)))
            if mapped_key:
                return mapped_key
            if os.path.isfile(item.local_path):
                return read_eseq_order_key_from_file(item.local_path)
            return build_eseq_order_key_from_path(item.image_path, sort_last=True)

        if not groups and directories is None:
            groups[""] = []
        generated = {}
        for parent, tracks in groups.items():
            _raise_if_cancelled(cancel_callback)
            path = existing.get(parent) or (f"{parent}/{directory_filename}" if parent else directory_filename)
            tracks.sort(key=entry_sort_key)
            if eseq_variant == ESEQ_VARIANT_CLAVINOVA:
                payload = build_music_dir_bytes(tracks)
            else:
                metadata = (metadata_by_directory or {}).get(parent)
                if not parent and pianodir_metadata is not None:
                    metadata = pianodir_metadata
                payload = build_pianodir_bytes(tracks, metadata=metadata)
            generated_path = _temporary_song_path(self.patched_dir, path)
            with open(generated_path, "wb") as handle:
                handle.write(payload)
            if parent in existing:
                self._delete_image_file(target_img, path, cancel_callback)
            _run_mcopy_host_to_image(
                self._run_mtools, target_img, generated_path, path,
                f"Could not write {path} into image",
                cancel_callback=cancel_callback,
            )
            generated[path] = payload
        return generated

    def _delete_image_file(self, target_img, image_path, cancel_callback):
        _raise_if_cancelled(cancel_callback)
        _clear_fat12_file_protection(target_img, image_path)
        _run_mtools_image_command(
            self._run_mtools,
            [_require_command("mdel"), "-i", target_img, mtools_path(image_path)],
            f"Could not delete {image_path} from image",
            cancel_callback=cancel_callback,
        )

    def create_modified_image(
        self,
        renames=None,
        deletes=None,
        additions=None,
        replacements=None,
        title_edits=None,
        order_key_edits=None,
        pianodir_metadata=None,
        generate_pianodir=False,
        eseq_variant=None,
        eseq_directory_order=None,
        delete_pianodir=False,
        progress_callback=None,
        cancel_callback=None,
        *,
        clean_eseq_delivery=False,
    ):
        FloppyImageSession._assert_session_current(self)
        renames = renames or {}
        deletes = set(deletes or set())
        additions = additions or {}
        replacements = replacements or {}
        title_edits = title_edits or {}
        order_key_edits = order_key_edits or {}
        target_img = os.path.join(self.temp_dir, f"modified_{uuid.uuid4().hex}.img")
        shutil.copy2(self.working_img_path, target_img)

        try:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 1, 4, "Applying pending changes to floppy image...")
            # Derive the expected contents independently of mtools. A successful
            # exit code does not prove that only the requested records changed.
            original = _fat12_edit_payloads(target_img)
            expected = original.copy()

            def displayed_path(path, *, new=False):
                path = _normalize_image_path(path)
                if (new and "/" not in path) or (not new and path in original):
                    return path
                return _resolve_fat12_edit_path(target_img, path, new_leaf=new)[0]

            additions = {displayed_path(path, new=True): host for path, host in additions.items()}
            renames = {displayed_path(path): displayed_path(name, new=True) for path, name in renames.items()}
            deletes = {displayed_path(path) for path in deletes}
            replacements = {displayed_path(path): host for path, host in replacements.items()}
            title_edits = {displayed_path(path, new=path in additions): title for path, title in title_edits.items()}
            order_key_edits = {displayed_path(path, new=path in additions): key for path, key in order_key_edits.items()}
            # Additions use their destination as their edit key. A renamed
            # original still owns its source key until publication is complete.
            reserved_sources = {dos_filename_key(path) for path in renames.keys() - deletes}
            for path in additions:
                if dos_filename_key(path) in reserved_sources:
                    raise FloppyImageError(f"An image addition conflicts with a pending rename: {path}")
            catalog_title_bytes = {}
            if generate_pianodir and _normalized_eseq_variant(eseq_variant) != ESEQ_VARIANT_CLAVINOVA:
                catalog_title_bytes = self._source_pianodir_title_bytes(
                    set(deletes) | set(title_edits) | set(replacements) | set(additions),
                    renames, cancel_callback=cancel_callback,
                )
            if generate_pianodir and clean_eseq_delivery:
                # Classify the final payload, including pending conversions, before
                # copying files or applying metadata edits. Only explicit delivery
                # exports prune unrelated payloads; commits preserve them.
                existing_paths = set(original)
                excluded_paths = set()
                for image_path in sorted(existing_paths | additions.keys()):
                    _raise_if_cancelled(cancel_callback)
                    if image_path in deletes and image_path not in additions:
                        continue
                    if is_eseq_directory_path(image_path):
                        excluded_paths.add(image_path)
                        continue
                    source_path = additions.get(image_path) or replacements.get(image_path)
                    if source_path is None:
                        source_path = _temporary_song_path(self.extracted_dir, image_path)
                        self._extract_from_image(
                            target_img, image_path, source_path, cancel_callback=cancel_callback,
                        )
                    elif not os.path.isfile(source_path):
                        if image_path in additions:
                            raise FloppyImageError(f"File to add no longer exists: {source_path}")
                        raise FloppyImageError(f"Replacement file no longer exists: {source_path}")
                    if not _host_file_matches_eseq_variant(source_path, eseq_variant):
                        excluded_paths.add(image_path)

                deletes.update(existing_paths & excluded_paths)
                additions = {path: value for path, value in additions.items() if path not in excluded_paths}
                replacements = {path: value for path, value in replacements.items() if path not in excluded_paths}
                renames = {path: value for path, value in renames.items() if path not in excluded_paths}
                title_edits = {path: value for path, value in title_edits.items() if path not in excluded_paths}
                order_key_edits = {path: value for path, value in order_key_edits.items() if path not in excluded_paths}

            if delete_pianodir:
                deletes.update(path for path in original if is_eseq_directory_path(path))

            for image_path in sorted(deletes, key=lambda item: item.lower(), reverse=True):
                self._delete_image_file(target_img, image_path, cancel_callback)
                del expected[image_path]

            def write_payload(image_path, local_path):
                _run_mcopy_host_to_image(
                    self._run_mtools, target_img, local_path, image_path,
                    f"Could not write {image_path} into image",
                    cancel_callback=cancel_callback,
                )
                with open(local_path, "rb") as handle:
                    expected[image_path] = handle.read()

            # Metadata edits refer to the original paths, including when a
            # replacement or a subsequent rename is pending for the same song.
            edits = (title_edits.keys() | replacements.keys() | order_key_edits.keys()) - deletes - additions.keys()
            for image_path in sorted(edits, key=dos_filename_key):
                _raise_if_cancelled(cancel_callback)
                if image_path in replacements:
                    source_path = replacements[image_path]
                    if not os.path.isfile(source_path):
                        raise FloppyImageError(f"Replacement file no longer exists: {source_path}")
                else:
                    source_path = _temporary_song_path(self.extracted_dir, image_path)
                    self._extract_from_image(target_img, image_path, source_path, cancel_callback=cancel_callback)
                if image_path in title_edits or image_path in order_key_edits:
                    source_path = self._patched_metadata_path(
                        source_path, image_path=image_path, new_title=title_edits.get(image_path),
                        order_key=order_key_edits.get(image_path),
                    )
                self._delete_image_file(target_img, image_path, cancel_callback)
                write_payload(image_path, source_path)

            # Vacate every source first so a chain, cycle or case change
            # cannot overwrite another song, even in the expected byte map.
            moves = {src: dst for src, dst in renames.items() if src not in deletes and src != dst}
            occupied = {dos_filename_key(path) for path in expected.keys() - moves.keys()}
            for path in [*moves.values(), *additions]:
                key = dos_filename_key(path)
                if key in occupied:
                    raise FloppyImageError(f"Image destination already exists: {path}")
                occupied.add(key)

            staged = []
            temp_index = 0
            reserved_names = {dos_filename_key(path.rpartition("/")[2]) for path in occupied}
            for parent in {path.rpartition("/")[0] for path in moves}:
                directory, _ = _fat12_directory_slots(target_img, parent)
                for entry in _iter_fat_directory_entries(directory):
                    reserved_names.update(dos_filename_key(entry[key]) for key in ("name", "short_name"))

            for source_path, target_path in sorted(moves.items(), key=lambda item: dos_filename_key(item[0])):
                _raise_if_cancelled(cancel_callback)
                while f"APSR{temp_index:04X}.TMP" in reserved_names:
                    temp_index += 1
                temp_path = source_path.rpartition("/")[0]
                temp_path = (temp_path + "/" if temp_path else "") + f"APSR{temp_index:04X}.TMP"
                temp_index += 1
                _run_mtools_image_command(
                    self._run_mtools,
                    [_require_command("mren"), "-i", target_img, mtools_path(source_path), mtools_path(temp_path)],
                    f"Could not stage rename for {source_path} in image",
                    cancel_callback=cancel_callback,
                )
                staged.append((source_path, temp_path, target_path, expected.pop(source_path)))

            for source_path, temp_path, target_path, payload in staged:
                _raise_if_cancelled(cancel_callback)
                _run_mtools_image_command(
                    self._run_mtools,
                    [_require_command("mren"), "-i", target_img, mtools_path(temp_path), mtools_path(target_path)],
                    f"Could not rename {source_path} in image",
                    cancel_callback=cancel_callback,
                )
                _ensure_fat12_renamed_spelling(target_img, target_path, cancel_callback=cancel_callback)
                expected[target_path] = payload

            for image_path, host_path in sorted(additions.items(), key=lambda item: item[0].lower()):
                _raise_if_cancelled(cancel_callback)
                if not os.path.isfile(host_path):
                    raise FloppyImageError(f"File to add no longer exists: {host_path}")
                source_path = host_path
                if image_path in title_edits or image_path in order_key_edits:
                    source_path = self._patched_metadata_path(
                        host_path,
                        image_path=image_path,
                        new_title=title_edits.get(image_path),
                        order_key=order_key_edits.get(image_path),
                    )
                write_payload(image_path, source_path)

            if generate_pianodir:
                _raise_if_cancelled(cancel_callback)
                directory_filename = _eseq_directory_filename_for_variant(eseq_variant)
                _notify_progress(progress_callback, 2, 4, f"Generating {directory_filename}...")
                metadata_by_directory = {
                    path.rpartition("/")[0]: parse_pianodir_metadata(payload)
                    for path, payload in original.items()
                    if is_pianodir_path(path) and _is_probably_pianodir_bytes(payload)
                }
                changed = deletes | edits | additions.keys() | renames.keys() | set(renames.values())
                directories = None
                if not clean_eseq_delivery and (changed or pianodir_metadata is not None):
                    # A move affects both directories. Deleting or converting
                    # the last song still requires updating the old catalog.
                    clavinova = eseq_variant == ESEQ_VARIANT_CLAVINOVA
                    directories = {
                        path.rpartition("/")[0] for path in changed
                        for payload in (original.get(path), expected.get(path))
                        if payload and is_eseq_bytes(payload)
                        and is_clavinova_mda_bytes(payload, filename=path) == clavinova
                    }
                    if pianodir_metadata is not None and (
                        not changed or pianodir_metadata != metadata_by_directory.get("")
                    ):
                        directories.add("")
                generated = self._write_generated_pianodir(
                    target_img,
                    pianodir_metadata=pianodir_metadata,
                    eseq_variant=eseq_variant,
                    eseq_directory_order=eseq_directory_order,
                    cancel_callback=cancel_callback,
                    catalog_title_bytes=catalog_title_bytes,
                    directories=directories,
                    metadata_by_directory=metadata_by_directory,
                )
                expected.update(generated)

            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 3, 4, "Verifying updated floppy image...")
            _verify_image_edits(target_img, expected)
            _raise_if_cancelled(cancel_callback)
            return target_img
        except Exception:
            if os.path.exists(target_img):
                os.remove(target_img)
            raise

    def _write_image_direct(self, source_img, output_path, output_ext, cancel_callback=None):
        output_ext = output_ext.lower().lstrip(".")
        if output_ext in RAW_IMAGE_EXTENSIONS:
            _raise_if_cancelled(cancel_callback)
            shutil.copy2(source_img, output_path)
            _raise_if_cancelled(cancel_callback)
            return None
        if output_ext not in SUPPORTED_IMAGE_EXTENSIONS:
            raise FloppyImageError(_unsupported_image_type_message(output_ext, for_output=True))
        output = _gw_convert(source_img, output_path, self.disk_format.key, cancel_callback=cancel_callback)
        return _gw_sector_report(
            "convert",
            _parse_gw_sector_map(output, self.disk_format),
            title="Greaseweazle Conversion Sector Map",
            summary=f"Converted the image to {output_ext.upper()} using {self.disk_format.label}.",
            disk_format=self.disk_format,
        )

    def write_image(
        self, source_img, output_path, output_ext, progress_callback=None, cancel_callback=None,
        *, verify_entire_image=False, replace_existing=False,
    ):
        output_path = os.path.abspath(output_path)
        validate_output_path = lambda path: FloppyImageSession._assert_export_destination_unchanged(self, path)
        validate_output_path(output_path)
        output_dir = os.path.dirname(output_path)
        os.makedirs(output_dir, exist_ok=True)
        temp_output = _capture_temp_output_path(
            output_path, suffix=f".{output_ext.lower().lstrip('.')}",
        )
        try:
            if output_ext.lower().lstrip(".") in RAW_IMAGE_EXTENSIONS:
                _notify_progress(progress_callback, 4, 5, "Writing raw floppy image...")
            else:
                _notify_progress(progress_callback, 4, 5, f"Converting floppy image to {output_ext.upper()}...")
            report = self._write_image_direct(source_img, temp_output, output_ext, cancel_callback=cancel_callback)
            _raise_if_cancelled(cancel_callback)
            if output_ext.lower().lstrip(".") not in RAW_IMAGE_EXTENSIONS:
                _notify_progress(progress_callback, 4, 5, "Verifying converted image contents...")
                # A preserved Greaseweazle capture may intentionally lack a
                # readable boot sector (Yamaha copy protection). Verify every
                # captured sector instead of interpreting it as a repaired FAT
                # filesystem. Edited delivery images still verify their files.
                verify = verify_image_sectors if verify_entire_image else verify_image_payloads
                verify(
                    temp_output, source_img, self.disk_format, cancel_callback=cancel_callback,
                )
                _raise_if_cancelled(cancel_callback)
            _finish_temp_output(
                temp_output, output_path, before_replace=validate_output_path,
                replace_existing=replace_existing,
                check_cancel=lambda: _raise_if_cancelled(cancel_callback),
            )
            self.latest_gw_sector_reports = _gw_sector_reports(report)
        finally:
            if os.path.exists(temp_output):
                os.remove(temp_output)

    def _sync_modified_image_files_to_floppy_drive(
        self,
        modified_img,
        drive_path,
        progress_callback=None,
        cancel_callback=None,
        *,
        backup_originals=True,
        check_originals=True,
        verify_copies=True,
    ):
        if os.name == "nt" and _windows_filesystem_root(drive_path):
            return self._sync_modified_image_files_to_windows_drive(
                modified_img,
                drive_path,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                finalize_recovery=False,
                backup_originals=backup_originals,
                check_originals=check_originals,
                verify_copies=verify_copies,
            )

        diagnostics = self.last_floppy_save_diagnostics = {
            "operation": "save_files", "method": "posix_mtools", "drive": str(drive_path),
            "stage": "preflight_listing", "status": "running",
            "target_mutation_attempted": False, "files_removed": 0, "files_copied": 0,
            "files_staged": 0,
            "backup_originals": bool(backup_originals),
            "check_originals": bool(check_originals),
            "verify_copies": bool(verify_copies),
            "file_contents_verified": False,
        }
        package = None
        media_guard = None
        originals, replacements, dirty = {}, {}, set()
        temp_extract_dir = tempfile.mkdtemp(prefix="aps_floppy_file_save_", dir=self.temp_dir)
        try:
            _raise_if_cancelled(cancel_callback)
            _notify_progress(progress_callback, 0, 0, "Checking floppy...")
            mdel = _require_command("mdel")
            try:
                # Capture the OS media generation before any target preflight.
                # Device-node IDs and boot bytes cannot distinguish clones.
                media_guard = _posix_media_change_guard(drive_path)
            except OSError as exc:
                raise FloppyImageError(
                    f"Could not monitor floppy media changes; no files were changed: {exc}"
                ) from exc
            source_listing = read_image_listing(modified_img)
            target_listing = read_image_listing(drive_path)
            source = {_image_entry_key(entry): entry for entry in source_listing.entries}
            target = {_image_entry_key(entry): entry for entry in target_listing.entries}
            if len(source) != len(source_listing.entries) or len(target) != len(target_listing.entries):
                raise FloppyImageError("The floppy contains ambiguous filenames; no files were changed.")
            if any(entry.directory or entry.is_directory for entry in (*source.values(), *target.values())):
                raise FloppyImageError(
                    "File-level Save To Floppy only supports root-directory floppy files. "
                    "Use Disk > Write Current Image to Floppy... for disks with folders."
                )

            baseline_hashes = None
            if (self.source_kind == "floppy_usb"
                    and os.path.realpath(self.source_path) == os.path.realpath(drive_path)):
                baseline = {_image_entry_key(entry): entry
                            for entry in read_image_listing(self.working_img_path).entries}
                if set(baseline) != set(target) or any(
                    baseline[key].size != entry.size
                    or _normalize_image_path(baseline[key].path) != _normalize_image_path(entry.path)
                    for key, entry in target.items()
                ):
                    raise FloppyImageError("The floppy contents changed since it was opened. Read the target floppy again before saving.")
                baseline_hashes = {}
                for key, entry in baseline.items():
                    _raise_if_cancelled(cancel_callback)
                    data = _read_fat12_file_bytes(self.working_img_path, entry.path)
                    baseline_hashes[key] = hashlib.sha256(data).hexdigest()

            def media_identity():
                # Read only the boot sector, never unused floppy data sectors.
                with open(drive_path, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    boot = handle.read(512)
                if len(boot) != 512:
                    raise FloppyImageError("Could not identify the target floppy before saving.")
                # Windows image files have no st_rdev; keep the device number
                # in the identity on platforms that expose it.
                return (info.st_dev, info.st_ino, getattr(info, "st_rdev", 0), hashlib.sha256(boot).hexdigest()), boot

            identity, boot = media_identity()

            def check_identity():
                try:
                    media_guard.check()
                    current_identity = media_identity()[0]
                    media_guard.check()
                except OSError as exc:
                    raise FloppyImageError(
                        f"The target floppy changed or its media could not be verified; further writes were stopped: {exc}"
                    ) from exc
                if current_identity != identity:
                    raise FloppyImageError("The target floppy changed during saving; further writes were stopped.")

            check_identity()

            def guarded_cancel(cancel):
                def check():
                    _raise_if_cancelled(cancel)
                    check_identity()
                    return False
                return check

            def run_mutation(args, message, cancel=None, mutation_key=None):
                check = guarded_cancel(cancel)
                check()
                if mutation_key is not None:
                    # A failed command may have written; recovery checks which
                    # originals actually need restoring before changing them.
                    dirty.add(mutation_key)
                    diagnostics["target_mutation_attempted"] = True
                # The runner checks before spawning, during the command and
                # after exit. Media errors terminate it just like cancellation.
                self._run_mtools(args, message, cancel_callback=check)
                check()

            def extract(entry, image_path, cancel=None):
                path = os.path.join(temp_extract_dir, uuid.uuid4().hex + ".bin")
                self._extract_from_image(image_path, entry.path, path, cancel_callback=cancel)
                if os.path.getsize(path) != entry.size:
                    raise FloppyImageError(f"Incomplete floppy file read: {entry.path}")
                return path

            def fingerprint(entry, image_path, cancel=None):
                path = extract(entry, image_path, cancel)
                try:
                    return floppy_save_recovery.digest(path)
                finally:
                    os.remove(path)

            def listing_now():
                check_identity()
                listing = read_image_listing(drive_path)
                entries = {_image_entry_key(entry): entry for entry in listing.entries}
                if len(entries) != len(listing.entries) or any(
                    entry.directory or entry.is_directory for entry in entries.values()
                ):
                    raise FloppyImageError("The target floppy directory changed during saving.")
                return entries

            def verify(expected, cancel=None, action=None, content_keys=None, *, progress=progress_callback,
                       verify_metadata=False):
                if action:
                    _notify_progress(progress, 0, 0, action)
                actual = listing_now()
                if set(actual) != set(expected):
                    raise FloppyImageError("Floppy verification failed: the file list changed.")
                entries = actual.items()
                if action:
                    entries = _floppy_progress_files(entries, action, progress)
                for key, entry in entries:
                    _raise_if_cancelled(cancel)
                    if _normalize_image_path(entry.path) != expected[key]["path"]:
                        raise FloppyImageError(
                            f"Floppy verification failed: filename differs for {expected[key]['path']}."
                        )
                    check_contents = content_keys is None or key in content_keys
                    if entry.size != expected[key]["size"] or (
                        check_contents and fingerprint(entry, drive_path, cancel) != expected[key]["sha256"]
                    ):
                        raise FloppyImageError(f"Floppy verification failed: contents differ for {entry.path}.")
                    if verify_metadata and (entry.attributes != expected[key]["attributes"]
                                            or entry.modified_time != expected[key]["modified_time"]):
                        raise FloppyImageError(f"Floppy verification failed: restored metadata differs for {entry.path}.")
                check_identity()

            def remove(name, cancel=None, expected_hash=None, expected_size=None, *, mutation_key=None):
                if expected_hash is not None or expected_size is not None:
                    current = listing_now().get(dos_filename_key(_normalize_image_path(name)))
                    if current is None or _normalize_image_path(current.path) != _normalize_image_path(name) or (
                        expected_size is not None and current.size != expected_size
                    ) or (
                        expected_hash is not None and fingerprint(current, drive_path, cancel) != expected_hash
                    ):
                        raise FloppyImageError(f"The contents of {name} changed; deletion was stopped.")
                check_identity()
                run_mutation([mdel, "-i", drive_path, mtools_path(name)],
                             f"Could not remove {name} from the floppy", cancel, mutation_key)

            def copy(saved, name, cancel=None, *, mutation_key=None, modified_time=None):
                check_identity()
                if modified_time is not None:
                    # mcopy -m transfers the host modification time. The recovery
                    # package's own snapshot can carry the original timestamp.
                    os.utime(saved, (os.stat(saved).st_atime, modified_time))

                def publish(args, message, cancel_callback=None):
                    # Host filename preparation can take time. Recheck the
                    # directory and medium at the actual publication boundary.
                    if dos_filename_key(_normalize_image_path(name)) in listing_now():
                        raise FloppyImageError(f"The destination {name} appeared on the floppy; copying was stopped.")
                    run_mutation(args, message, cancel_callback, mutation_key)

                _run_mcopy_host_to_image(publish, drive_path, saved, name,
                                        f"Could not copy {name} to the floppy", cancel_callback=cancel,
                                        preserve_mtime=modified_time is not None)

            diagnostics["stage"] = "prepare_recovery"
            package = floppy_save_recovery.SaveRecoveryPackage(
                drive_path, modified_img, check_cancel=lambda: _raise_if_cancelled(cancel_callback),
            )
            diagnostics["recovery_directory"] = str(package.directory)
            expected_originals = {
                key: {"path": _normalize_image_path(entry.path), "size": entry.size}
                for key, entry in target.items()
            }
            # A backup reads each original once. Content checks can also be
            # requested without retaining backups. With both disabled, keep
            # only directory metadata and do not read original payloads.
            if backup_originals or check_originals:
                action = "Backing up files..." if backup_originals else "Checking original files..."
                _notify_progress(progress_callback, 0, 0, action)
                for key, entry in _floppy_progress_files(sorted(target.items()), action, progress_callback):
                    _raise_if_cancelled(cancel_callback)
                    diagnostics["file"] = entry.path
                    path = extract(entry, drive_path, cancel_callback)
                    if backup_originals:
                        originals[key] = package.retain("originals", entry.path, path)
                        if not _files_have_same_content(path, originals[key]):
                            raise FloppyImageError(f"The recovery backup did not verify: {entry.path}")
                        package.manifest["originals"][entry.path].update(
                            attributes=entry.attributes, modified_time=entry.modified_time,
                        )
                        expected_originals[key].update(package.manifest["originals"][entry.path])
                    else:
                        expected_originals[key]["sha256"] = floppy_save_recovery.digest(path)
                    os.remove(path)
                    if (check_originals and baseline_hashes is not None
                            and baseline_hashes[key] != expected_originals[key]["sha256"]):
                        raise FloppyImageError("The floppy contents changed since it was opened. Read the target floppy again before saving.")
            intended = {}
            diagnostics["stage"] = "prepare_replacements"
            for key, entry in _floppy_progress_files(
                sorted(source.items()), "Preparing files...", progress_callback,
            ):
                _raise_if_cancelled(cancel_callback)
                path = extract(entry, modified_img, cancel_callback)
                saved = package.retain("replacements", entry.path, path)
                if not _files_have_same_content(path, saved):
                    raise FloppyImageError(f"The prepared recovery file did not verify: {entry.path}")
                intended[key] = {
                    **package.manifest["replacements"][entry.path],
                    "path": _normalize_image_path(entry.path),
                }
                # Saving back to the loaded floppy must not turn unchanged
                # files into replacements when optional physical reads are off.
                # DOS identity ignores case; a new spelling still needs to be
                # published even when the original and prepared bytes match.
                previous_hash = (baseline_hashes.get(key) if baseline_hashes is not None
                                 else expected_originals.get(key, {}).get("sha256"))
                if (intended[key]["sha256"] != previous_hash
                        or intended[key]["path"] != expected_originals.get(key, {}).get("path")
                        or _must_refresh_floppy_sync_entry(entry)):
                    replacements[key] = saved
            verify(expected_originals, cancel_callback,
                   action="Checking original files..." if check_originals else None,
                   content_keys=set(expected_originals) if check_originals else set())
            needed = sum(allocated_size(source[key].size, target_listing.cluster_size) for key in replacements)
            affected = (set(target) - set(source)) | (set(target) & set(replacements))
            if backup_originals and any(target[key].attributes != "20" for key in affected):
                _require_command("mattrib")  # Recovery of non-default DOS flags must be available before deletion.
            available = target_listing.free_space + sum(
                allocated_size(target[key].size, target_listing.cluster_size) for key in affected
            )
            if needed > available:
                raise FloppyImageError("The prepared files do not fit on this floppy; no files were changed.")
            # Catalogs describe the completed song set and are published last.
            order = sorted(replacements, key=lambda key: (is_eseq_directory_path(source[key].path), key))
            diagnostics["stage"] = "check_final_directory_space"
            _notify_progress(progress_callback, 0, 0, "Checking floppy...")
            check_identity()
            _check_posix_floppy_root_capacity(
                drive_path, affected, [source[key].path for key in order], diagnostics,
                cancel_callback=cancel_callback,
            )
            # All backups and prepared replacements stay on the host. Only
            # the final file set must fit; never allocate temporary floppy
            # copies alongside originals, even when the disk has free space.
            diagnostics.update(staging_method="host_recovery",
                               preparation_bytes_required=needed, free_bytes=target_listing.free_space)
            package.checkpoint(status="ready", expected=intended, diagnostics=dict(diagnostics))

            for key, entry in _floppy_progress_files(
                ((key, target[key]) for key in sorted(affected)), "Removing old files...", progress_callback,
            ):
                _raise_if_cancelled(cancel_callback)
                diagnostics.update(stage="remove_file", file=entry.path)
                _raise_if_cancelled(cancel_callback)
                package.before("delete", entry.path)
                remove(entry.path, cancel_callback,
                       expected_originals[key].get("sha256") if check_originals else None,
                       expected_size=expected_originals[key]["size"], mutation_key=key)
                diagnostics["files_removed"] += 1
                package.after()

            for copy_index, (key, entry) in enumerate(_floppy_progress_files(
                ((key, source[key]) for key in order),
                "Copying files to floppy...", progress_callback,
            ), start=1):
                _raise_if_cancelled(cancel_callback)
                diagnostics.update(stage="publish_file", file=entry.path)
                _raise_if_cancelled(cancel_callback)
                package.before("replace", entry.path)
                original = expected_originals.get(key, {})
                # A spelling-only change does not change the recording time.
                same_bytes = intended[key]["sha256"] == original.get("sha256")
                copy(replacements[key], entry.path, cancel_callback, mutation_key=key,
                     modified_time=target[key].modified_time if same_bytes else None)
                actual = listing_now()
                if key in actual and _normalize_image_path(actual[key].path) != intended[key]["path"]:
                    raise FloppyImageError(f"Floppy verification failed: filename differs for {entry.path}.")
                if key not in actual or actual[key].size != intended[key]["size"]:
                    raise FloppyImageError(f"Floppy verification failed: contents differ for {entry.path}.")
                if verify_copies:
                    _notify_progress(
                        progress_callback, copy_index - 1, len(order),
                        f"Verifying copied files...\nFile {copy_index} of {len(order)}: {entry.path}",
                    )
                    if fingerprint(actual[key], drive_path, cancel_callback) != intended[key]["sha256"]:
                        raise FloppyImageError(f"Floppy verification failed: contents differ for {entry.path}.")
                diagnostics["files_copied"] += 1
                package.after()
            _raise_if_cancelled(cancel_callback)
            diagnostics["stage"] = "verify_file_contents" if verify_copies else "check_file_listing"
            verify(intended, cancel_callback,
                   action="Verifying saved files..." if verify_copies else None,
                   content_keys=None if verify_copies else set())
            diagnostics.update(status="contents_verified" if verify_copies else "files_saved",
                               file_contents_verified=bool(verify_copies))
            diagnostics.pop("file", None)
            package.checkpoint(status=diagnostics["status"], diagnostics=dict(diagnostics))
            # Existing enclosing-save finalizer retains the package through
            # optional readback/session update, including on POSIX.
            self._pending_windows_save_recovery = package
            self.last_write_verification = {
                "confidence": "contents_verified" if verify_copies else "written", "hardware_tested": False,
            }
        except Exception as exc:
            diagnostics.update(status="cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed",
                               error=_disk_io_error_details(exc))
            if package is not None and diagnostics["target_mutation_attempted"] and not backup_originals:
                diagnostics["restoration"] = {
                    "status": "unavailable", "restored": [],
                    "error": {"message": "Original-file backups were disabled; automatic restoration is unavailable."},
                }
            elif package is not None and diagnostics["target_mutation_attempted"]:
                def restoration_progress(step, total, message):
                    try:
                        _notify_progress(progress_callback, step, total, message)
                    except FloppyOperationCancelled:
                        # Worker progress callbacks also enforce cancellation.
                        # That must not interrupt restoration or its verification.
                        pass

                restoration = diagnostics["restoration"] = {
                    "status": "checking", "restored": [], "unchanged": [],
                }
                try:
                    _notify_progress(restoration_progress, 0, 0, "Restoring original files...")
                    # Ignore cancellation only for safe restoration. Refuse to
                    # delete any bytes we cannot identify as ours or originals.
                    actual = listing_now()
                    if set(actual) - (set(target) | set(dirty)):
                        raise FloppyImageError("Unrecognized files appeared; automatic restoration was stopped.")
                    observed = {}
                    for key, entry in actual.items():
                        allowed = []
                        if key in expected_originals:
                            allowed.append(expected_originals[key]["sha256"])
                        if key in dirty and key in intended:
                            allowed.append(intended[key]["sha256"])
                        observed[key] = fingerprint(entry, drive_path)
                        if observed[key] not in allowed:
                            raise FloppyImageError(f"Unrecognized contents for {entry.path}; automatic restoration was stopped.")
                    if (set(target) - set(dirty)) - set(actual):
                        raise FloppyImageError("An unchanged original disappeared; automatic restoration was stopped.")
                    # Dirty records attempts, including commands that never
                    # launched. Leave verified originals on the floppy intact.
                    unchanged = {
                        key for key in dirty & set(actual) & set(target)
                        if actual[key].size == expected_originals[key]["size"]
                        and _normalize_image_path(actual[key].path) == expected_originals[key]["path"]
                        and observed[key] == expected_originals[key]["sha256"]
                        and actual[key].modified_time == expected_originals[key]["modified_time"]
                        and actual[key].attributes == expected_originals[key]["attributes"]
                    }
                    restoration["unchanged"] = [target[key].path for key in sorted(unchanged)]
                    needs_restoration = dirty - unchanged
                    for key in needs_restoration & set(target):
                        if floppy_save_recovery.digest(originals[key]) != expected_originals[key]["sha256"]:
                            raise FloppyImageError("The host recovery backup changed; automatic restoration was stopped.")
                    check_identity()
                    for key in sorted(needs_restoration & set(actual)):
                        remove(actual[key].path, expected_hash=observed[key])
                    for key in sorted(needs_restoration & set(target), key=lambda key: (is_eseq_directory_path(target[key].path), key)):
                        saved = originals[key]
                        if floppy_save_recovery.digest(saved) != expected_originals[key]["sha256"]:
                            raise FloppyImageError("The host recovery backup changed; automatic restoration was stopped.")
                        original = expected_originals[key]
                        copy(saved, target[key].path, modified_time=original["modified_time"])
                        restored = listing_now()
                        if (key not in restored
                                or _normalize_image_path(restored[key].path) != expected_originals[key]["path"]
                                or fingerprint(restored[key], drive_path) != expected_originals[key]["sha256"]):
                            raise FloppyImageError(f"Restored floppy file did not verify: {target[key].path}")
                        if restored[key].attributes != original["attributes"]:
                            flags = int(original["attributes"], 16)
                            attributes = [("+" if flags & bit else "-") + flag
                                          for bit, flag in ((1, "r"), (2, "h"), (4, "s"), (32, "a"))]
                            alias = _decode_dos_directory_name(restored[key].short_name_bytes)
                            if not alias or any(char in alias for char in "*?[]"):
                                raise FloppyImageError(f"Cannot safely restore attributes for {target[key].path}.")
                            run_mutation([_require_command("mattrib"), "-i", drive_path, *attributes,
                                          mtools_path(alias)],
                                         f"Could not restore DOS attributes for {target[key].path}")
                        restoration["restored"].append(target[key].path)
                    verify(expected_originals, action="Restoring original files...", progress=restoration_progress,
                           verify_metadata=True)
                    restoration["status"] = "complete"
                except Exception as restore_error:
                    restoration.update(status="incomplete", error=_disk_io_error_details(restore_error))
            self.last_write_verification = {
                "confidence": "partial_or_uncertain" if diagnostics["target_mutation_attempted"] else "not_written",
                "hardware_tested": False,
            }
            if package is not None:
                try:
                    package.checkpoint(status=diagnostics["status"], diagnostics=dict(diagnostics),
                                       allow_cancel=False)
                except OSError as journal_error:
                    diagnostics["journal_error"] = str(journal_error)
                message = f"{exc}\n\nFloppy save recovery files are retained at: {package.directory}"
                if not backup_originals and diagnostics["target_mutation_attempted"]:
                    message += "\nOriginal-file backups were disabled; original files cannot be restored automatically."
                error = FloppyOperationCancelled(message) if isinstance(exc, FloppyOperationCancelled) else FloppyImageError(message)
                error.diagnostics = dict(diagnostics)
                raise error from exc
            raise
        finally:
            try:
                if media_guard is not None:
                    media_guard.close()
            finally:
                shutil.rmtree(temp_extract_dir, ignore_errors=True)

    def export_to(
        self,
        output_path,
        output_ext,
        renames=None,
        deletes=None,
        additions=None,
        replacements=None,
        title_edits=None,
        order_key_edits=None,
        pianodir_metadata=None,
        generate_pianodir=False,
        eseq_variant=None,
        eseq_directory_order=None,
        delete_pianodir=False,
        progress_callback=None,
        cancel_callback=None,
        replace_existing=False,
    ):
        FloppyImageSession._assert_export_destination_unchanged(self, output_path)
        modified_img = self.create_modified_image(
            renames=renames,
            deletes=deletes,
            additions=additions,
            replacements=replacements,
            title_edits=title_edits,
            order_key_edits=order_key_edits,
            pianodir_metadata=pianodir_metadata,
            generate_pianodir=generate_pianodir,
            eseq_variant=eseq_variant,
            eseq_directory_order=eseq_directory_order,
            delete_pianodir=delete_pianodir,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
            clean_eseq_delivery=True,
        )
        try:
            self.write_image(
                modified_img,
                output_path,
                output_ext,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                replace_existing=replace_existing,
            )
        finally:
            if os.path.exists(modified_img):
                os.remove(modified_img)

    def export_to_images(
        self,
        output_path,
        output_ext,
        disk_format,
        renames=None,
        deletes=None,
        additions=None,
        replacements=None,
        title_edits=None,
        order_key_edits=None,
        pianodir_metadata=None,
        generate_pianodir=False,
        eseq_variant=None,
        eseq_directory_order=None,
        delete_pianodir=False,
        progress_callback=None,
        cancel_callback=None,
        allow_split=True,
        replace_existing=False,
    ):
        if not isinstance(disk_format, DiskFormat):
            raise FloppyImageError("Invalid disk format for image export.")
        FloppyImageSession._assert_export_destination_unchanged(self, output_path)

        modified_img = self.create_modified_image(
            renames=renames,
            deletes=deletes,
            additions=additions,
            replacements=replacements,
            title_edits=title_edits,
            order_key_edits=order_key_edits,
            pianodir_metadata=pianodir_metadata,
            generate_pianodir=generate_pianodir,
            eseq_variant=eseq_variant,
            eseq_directory_order=eseq_directory_order,
            delete_pianodir=delete_pianodir,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
            clean_eseq_delivery=True,
        )
        extract_dir = tempfile.mkdtemp(prefix="aps_repack_image_", dir=self.temp_dir)
        try:
            if disk_format.size_bytes == self.disk_format.size_bytes:
                self.write_image(
                    modified_img,
                    output_path,
                    output_ext,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                    replace_existing=replace_existing,
                )
                return [output_path]

            listing = read_image_listing(modified_img)
            file_specs = []
            for entry in listing.entries:
                _raise_if_cancelled(cancel_callback)
                if entry.directory:
                    raise FloppyImageError(
                        "Changing disk size for images with folders is not supported. "
                        "Export to the same disk size, or save the files to a folder first."
                    )
                extracted_path = _temporary_song_path(extract_dir, entry.name)
                self._extract_from_image(
                    modified_img,
                    entry.path,
                    extracted_path,
                    cancel_callback=cancel_callback,
                )
                file_specs.append(
                    {
                        "host_path": extracted_path,
                        "image_path": entry.path,
                        "display_name": entry.path,
                    }
                )

            reports = []
            output_paths = create_floppy_images_from_files(
                file_specs,
                output_path,
                output_ext,
                disk_format,
                progress_callback=progress_callback,
                sector_report_callback=reports.append,
                allow_split=allow_split,
                validate_output_path=lambda path: FloppyImageSession._assert_export_destination_unchanged(self, path),
                cancel_callback=cancel_callback,
                replace_existing=replace_existing,
            )
            self.latest_gw_sector_reports = _gw_sector_reports(*reports)
            return output_paths
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)
            if os.path.exists(modified_img):
                os.remove(modified_img)

    def _assert_export_destination_unchanged(self, output_path):
        FloppyImageSession._assert_session_current(self)
        if getattr(self, "source_kind", None) == "image":
            source_path = self.source_path
        elif getattr(self, "unresolved_sector_failures", False) and getattr(self, "recovery_source_path", None):
            source_path = self.recovery_source_path
        else:
            return
        same_source = (
            os.path.normcase(os.path.realpath(output_path))
            == os.path.normcase(os.path.realpath(source_path))
        )
        if not same_source:
            try:
                same_source = os.path.samefile(output_path, source_path)
            except OSError:
                pass
        if same_source:
            if getattr(self, "unresolved_sector_failures", False):
                raise FloppyImageError(UNREADABLE_IMAGE_WARNING)
            FloppyImageSession._assert_source_unchanged(self)

    def _assert_source_unchanged(self):
        expected = getattr(self, "_source_fingerprint", None)
        if self.source_kind != "image" or expected is None:
            return
        try:
            if _image_source_fingerprint(self.source_path) == expected:
                return
        except OSError:
            pass
        raise FloppyImageError(
            "Source image changed since it was opened. Reload it or use Save As Image "
            "to preserve pending edits. The source image was not overwritten."
        )

    def commit_to_source(
        self,
        renames=None,
        deletes=None,
        additions=None,
        replacements=None,
        title_edits=None,
        order_key_edits=None,
        pianodir_metadata=None,
        generate_pianodir=False,
        eseq_variant=None,
        eseq_directory_order=None,
        delete_pianodir=False,
        progress_callback=None,
        cancel_callback=None,
        verify_after_write=False,
        backup_originals=True,
        check_originals=True,
        verify_copies=True,
    ):
        FloppyImageSession._assert_session_current(self)
        if getattr(self, "unresolved_sector_failures", False):
            raise FloppyImageError(UNREADABLE_IMAGE_WARNING)
        FloppyImageSession._assert_source_unchanged(self)
        self.last_floppy_save_diagnostics = {}
        self.last_write_verification = {"confidence": "not_written", "hardware_tested": False}
        modified_img = self.create_modified_image(
            renames=renames,
            deletes=deletes,
            additions=additions,
            replacements=replacements,
            title_edits=title_edits,
            order_key_edits=order_key_edits,
            pianodir_metadata=pianodir_metadata,
            generate_pianodir=generate_pianodir,
            eseq_variant=eseq_variant,
            eseq_directory_order=eseq_directory_order,
            delete_pianodir=delete_pianodir,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
        )
        temp_output = None
        image_published = False
        try:
            reports = ()
            if self.source_kind == "floppy_usb":
                _notify_progress(progress_callback, 0, 0, "Checking floppy...")
                self.last_write_verification = {"confidence": "partial_or_uncertain", "hardware_tested": False}
                self._sync_modified_image_files_to_floppy_drive(
                    modified_img,
                    self.source_path,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                    backup_originals=backup_originals,
                    check_originals=check_originals,
                    verify_copies=verify_copies,
                )
            elif self.source_kind == "floppy_gw":
                drive_name = self.gw_source.drive if self.gw_source is not None else "A"
                _notify_progress(progress_callback, 4, 5, f"Writing Greaseweazle drive {drive_name}...")
                self.last_write_verification = {"confidence": "partial_or_uncertain", "hardware_tested": False}
                write_sector_map = _gw_write_floppy(
                    self.gw_source,
                    modified_img,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                )
                reports = _gw_sector_reports(
                    _gw_sector_report(
                        "write",
                        write_sector_map,
                        title="Greaseweazle Write Sector Map",
                        summary=f"Wrote changes to {self.source_name}.",
                        disk_format=self.disk_format,
                    ),
                )
            else:
                output_ext = self.source_ext if self.source_ext else "img"
                temp_output = _capture_temp_output_path(
                    self.source_path, suffix=f".{output_ext}",
                )
                if output_ext.lower().lstrip(".") in RAW_IMAGE_EXTENSIONS:
                    _notify_progress(progress_callback, 4, 5, "Saving raw floppy image...")
                else:
                    _notify_progress(progress_callback, 4, 5, f"Converting image back to {output_ext.upper()}...")
                report = self._write_image_direct(modified_img, temp_output, output_ext, cancel_callback=cancel_callback)
                reports = _gw_sector_reports(report)
                _raise_if_cancelled(cancel_callback)
                if output_ext.lower().lstrip(".") not in RAW_IMAGE_EXTENSIONS:
                    _notify_progress(progress_callback, 4, 5, "Verifying converted image contents...")
                    verify_image_payloads(
                        temp_output, modified_img, self.disk_format, cancel_callback=cancel_callback,
                    )
                    _raise_if_cancelled(cancel_callback)
                saved_fingerprint = _image_source_fingerprint(temp_output)
                _finish_temp_output(
                    temp_output, self.source_path,
                    before_replace=lambda _path: FloppyImageSession._assert_source_unchanged(self),
                    check_cancel=lambda: _raise_if_cancelled(cancel_callback),
                )
                image_published = True
            if self.source_kind.startswith("floppy"):
                if self.last_write_verification.get("confidence") != "contents_verified":
                    self.last_write_verification = {"confidence": "written", "hardware_tested": False}
                if verify_after_write:
                    target = self.gw_source if self.source_kind == "floppy_gw" else (
                        self.drive_info or FloppyDriveInfo(self.source_path, self.disk_format.size_bytes)
                    )
                    self.last_floppy_save_diagnostics["stage"] = "readback"
                    self.last_write_verification = _verify_physical_floppy_contents(
                        modified_img, self.source_kind, target, self.disk_format,
                        progress_callback=progress_callback, cancel_callback=cancel_callback,
                    )
                self.last_floppy_save_diagnostics["stage"] = "update_session"
                if self.source_kind == "floppy_usb":
                    _notify_progress(progress_callback, 0, 0, "Finishing floppy save...", allow_cancel=False)
            # Once published, finish refreshing even if cancellation arrives.
            # Never pair an old working copy with the new source fingerprint.
            os.replace(modified_img, self.working_img_path)
            if image_published:
                self._source_fingerprint = saved_fingerprint
            self._extracted_files.clear()
            self.repair_changed = False
            self.repair_note = "Floppy saved." if self.source_kind.startswith("floppy") else "Image saved."
            self.latest_gw_sector_reports = reports
            self.last_floppy_save_diagnostics.update(stage="complete", status="complete")
            _finish_windows_save_recovery(self, "complete")
        except Exception as exc:
            if image_published:
                self.reload_required = True
                self._extracted_files.clear()
                self.last_write_verification = {"confidence": "written", "hardware_tested": False}
                self.last_floppy_save_diagnostics.update(
                    stage="update_session", status="saved_reload_required",
                    target_mutation_attempted=True, error=_disk_io_error_details(exc),
                )
                raise ImageSessionRefreshError(f"{IMAGE_RELOAD_WARNING}\n\n{exc}") from exc
            failure = getattr(exc, "diagnostics", {})
            if failure:
                self.last_floppy_save_diagnostics = dict(failure, status="cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed")
                self.last_write_verification = {
                    "confidence": "partial_or_uncertain" if failure.get("target_mutation_attempted") else "not_written",
                    "hardware_tested": False,
                }
            elif self.last_write_verification.get("confidence") in {"written", "flush_unconfirmed", "partial_or_uncertain"}:
                self.last_floppy_save_diagnostics.setdefault("stage", "write")
                self.last_floppy_save_diagnostics.setdefault("target_mutation_attempted", True)
                self.last_floppy_save_diagnostics.update(
                    status="cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed",
                    error=_disk_io_error_details(exc),
                )
            _finish_windows_save_recovery(self, "cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed")
            raise

        finally:
            # A locked working file may also prevent removal of the stage.
            # Preserve the original outcome, especially a required reload.
            for path in (temp_output, modified_img):
                if path and os.path.exists(path):
                    with suppress(OSError):
                        os.remove(path)

    def write_to_floppy_target(
        self,
        target_kind,
        target,
        renames=None,
        deletes=None,
        additions=None,
        replacements=None,
        title_edits=None,
        order_key_edits=None,
        pianodir_metadata=None,
        generate_pianodir=False,
        eseq_variant=None,
        eseq_directory_order=None,
        delete_pianodir=False,
        file_level=False,
        verify_after_write=False,
        progress_callback=None,
        cancel_callback=None,
        backup_originals=True,
        check_originals=True,
        verify_copies=True,
    ):
        self.last_floppy_save_diagnostics = {}
        self.last_write_verification = {"confidence": "not_written", "hardware_tested": False}
        modified_img = self.create_modified_image(
            renames=renames,
            deletes=deletes,
            additions=additions,
            replacements=replacements,
            title_edits=title_edits,
            order_key_edits=order_key_edits,
            pianodir_metadata=pianodir_metadata,
            generate_pianodir=generate_pianodir,
            eseq_variant=eseq_variant,
            eseq_directory_order=eseq_directory_order,
            delete_pianodir=delete_pianodir,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
            clean_eseq_delivery=True,
        )
        try:
            reports = ()
            if target_kind == "floppy_usb":
                if not isinstance(target, FloppyDriveInfo):
                    raise FloppyImageError("Invalid floppy drive selection.")
                if file_level:
                    _notify_progress(progress_callback, 0, 0, "Checking floppy...")
                    self.last_write_verification = {"confidence": "partial_or_uncertain", "hardware_tested": False}
                    self._sync_modified_image_files_to_floppy_drive(
                        modified_img,
                        target.path,
                        progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                        backup_originals=backup_originals,
                        check_originals=check_originals,
                        verify_copies=verify_copies,
                    )
                else:
                    prepared_size = os.path.getsize(modified_img)
                    capacity = int(target.size_bytes or 0)
                    if capacity > 0 and prepared_size > capacity:
                        error = FloppyImageError(
                            f"The prepared image ({prepared_size:,} bytes) exceeds the reported floppy "
                            f"capacity ({capacity:,} bytes). No files were written. "
                            "Choose a smaller image or use Save To Floppy to copy files into the existing format."
                        )
                        error.diagnostics = {
                            "method": "raw", "stage": "preflight", "target_mutation_attempted": False,
                            "prepared_bytes": prepared_size, "reported_capacity_bytes": capacity,
                        }
                        raise error
                    _notify_progress(progress_callback, 4, 5, f"Writing floppy {target.path}...")
                    self.last_write_verification = {"confidence": "partial_or_uncertain", "hardware_tested": False}
                    outcome = _write_block_device(
                        modified_img, target.path, progress_callback=progress_callback,
                        cancel_callback=cancel_callback,
                    )
                    if isinstance(outcome, dict):
                        self.last_write_verification = outcome
                        self.last_floppy_save_diagnostics = dict(outcome, method="raw", stage="complete", status="complete", target_mutation_attempted=True)
                        verify_after_write = verify_after_write or outcome.get("confidence") == "flush_unconfirmed"
            elif file_level:
                raise FloppyImageError(
                    "File-level Save To Floppy requires a floppy drive. "
                    "Use Disk > Write Current Image to Floppy... for Greaseweazle writes."
                )
            elif target_kind == "floppy_gw":
                if not isinstance(target, GreaseweazleFloppySource):
                    raise FloppyImageError("Invalid Greaseweazle source selection.")
                _notify_progress(progress_callback, 4, 5, f"Writing Greaseweazle drive {target.drive}...")
                self.last_write_verification = {"confidence": "partial_or_uncertain", "hardware_tested": False}
                write_sector_map = _gw_write_floppy(
                    target,
                    modified_img,
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                )
                reports = _gw_sector_reports(
                    _gw_sector_report(
                        "write",
                        write_sector_map,
                        title="Greaseweazle Write Sector Map",
                        summary=f"Wrote the current image to {target.display_name}.",
                        disk_format=target.disk_format,
                    ),
                )
            else:
                raise FloppyImageError("Invalid floppy write target.")
            if self.last_write_verification.get("confidence") not in {"flush_unconfirmed", "contents_verified"}:
                self.last_write_verification = {"confidence": "written", "hardware_tested": False}
            if verify_after_write:
                self.last_floppy_save_diagnostics["stage"] = "readback"
                self.last_write_verification = _verify_physical_floppy_contents(
                    modified_img, target_kind, target, self.disk_format,
                    progress_callback=progress_callback, cancel_callback=cancel_callback,
                )
            _notify_progress(progress_callback, 5, 5, "Floppy write complete.", allow_cancel=False)
            self.latest_gw_sector_reports = reports
            self.last_floppy_save_diagnostics.update(stage="complete", status="complete")
            _finish_windows_save_recovery(self, "complete")
        except Exception as exc:
            failure = getattr(exc, "diagnostics", {})
            if failure:
                self.last_floppy_save_diagnostics = dict(failure, status="cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed")
                self.last_write_verification = {
                    "confidence": "partial_or_uncertain" if failure.get("target_mutation_attempted") else "not_written",
                    "hardware_tested": False,
                }
            elif self.last_write_verification.get("confidence") in {"written", "flush_unconfirmed", "partial_or_uncertain"}:
                self.last_floppy_save_diagnostics.setdefault("stage", "write")
                self.last_floppy_save_diagnostics.setdefault("target_mutation_attempted", True)
                self.last_floppy_save_diagnostics.update(
                    status="cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed",
                    error=_disk_io_error_details(exc),
                )
            _finish_windows_save_recovery(self, "cancelled" if isinstance(exc, FloppyOperationCancelled) else "failed")
            raise

        finally:
            if os.path.exists(modified_img):
                os.remove(modified_img)
