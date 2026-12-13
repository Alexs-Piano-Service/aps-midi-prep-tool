import os
import struct
import threading
import weakref
from dataclasses import dataclass, field
from fractions import Fraction

from .eseq_header import analyze_eseq_playback_flags
from .helpers.atomic_file import atomic_write_bytes
from .smf import parse_smf_header

from .midi_type0_converter import (
    _events_with_midi_ports,
    _parse_midi_chunks,
    _parse_track_events,
)


ESEQ_SIGNATURE = b"COM-ESEQ"
Q11_SIGNATURE = b"Q11V1.00"
ESEQ_HEADER_SIZE = 0x77
ELECTONE_EVT_HEADER_SIZE = 0x100
ELECTONE_EVT_STREAM_LENGTH_OFFSET = 0x1F
Q11_EVENT_STREAM_START = 0x200
CLAVINOVA_MDA_HEADER_SIZE = 0x57
CLAVINOVA_MDA_HEADER_PREFIX = b"\xFE\x00\x00\xFF\xFF\x00\x00"
CLAVINOVA_MDA_CONST_17 = bytes.fromhex("80 00 21 00 30 00 00 00")
ESEQ_ORDER_KEY_START = 0x27
ESEQ_TITLE_START = 0x57
ESEQ_TITLE_END = 0x76
ESEQ_TITLE_LENGTH = ESEQ_TITLE_END - ESEQ_TITLE_START + 1
ESEQ_DURATION_TICKS_OFFSET = 0x37
ESEQ_DELAY_BEFORE_TICKS_OFFSET = 0x3B
ESEQ_DELAY_AFTER_TICKS_OFFSET = 0x3F
ESEQ_MIDI_DIVISION = 384
ESEQ_DEFAULT_BPM = 117
ESEQ_DELAY15_MAX = 0x3FFF
ESEQ_DIRECTORY_U16_MAX = 0xFFFF
# Conversion resource limits, not restrictions imposed by the file format.
# Even a tiny SMF can describe millions of bars or an enormous silent delay.
MAX_ESEQ_GENERATED_MARKERS = 100_000
MAX_ESEQ_OUTPUT_BYTES = 16 * 1024 * 1024
DEFAULT_MIDI_MPQN = 500000
DEFAULT_TIME_SIGNATURE = (4, 2)
DEFAULT_KEY_SIGNATURE = (0, 0)
CHANNEL_VOLUME_CONTROLLER = 7
CC7_POLICY_PRESERVE = "preserve"
CC7_POLICY_WARN_ONLY = "warn_only"
CC7_POLICY_PLAYBACK_FIX_100 = "playback_fix_100"
CC7_POLICY_PLAYBACK_FIX_127 = "playback_fix_127"
CC7_POLICY_DROP_EARLY_ZERO = "drop_early_cc7_zero"
CC7_POLICY_REMOVE_STARTUP_MUTES = "remove_startup_mutes"
DEFAULT_CC7_POLICY = CC7_POLICY_PRESERVE
DEFAULT_ESEQ_TO_MIDI_CC7_POLICY = CC7_POLICY_REMOVE_STARTUP_MUTES
ESEQ_CONTAINER_DISKLAVIER = "disklavier"
ESEQ_CONTAINER_CLAVINOVA_MDA = "clavinova_mda"
ESEQ_CONTAINER_Q11 = "q11"
MIDI_METADATA_POLICY_CLEAN = "clean"
MIDI_METADATA_POLICY_ARCHIVAL = "archival"
DEFAULT_MIDI_METADATA_POLICY = MIDI_METADATA_POLICY_CLEAN
ESEQ_TIMING_POLICY_AUTO = "auto"
ESEQ_TIMING_POLICY_PRESERVE = "preserve"
ESEQ_TIMING_POLICY_MID2ESEQ = "mid2eseq"
ESEQ_PEDAL_POLICY_AUTO = "auto"
ESEQ_PEDAL_POLICY_PRESERVE = "preserve"
ESEQ_PEDAL_POLICY_YAMAHA = "yamaha"
_ESEQ_PADDING_BYTE = 0xF6
_ESEQ_TIMING_META_PREFIX = "APS-ESEQ-TIMING"
_ESEQ_HEADER_META_PREFIX = "APS-ESEQ-HEADER"
ESEQ_TO_MIDI_CONVERSION_TEXT = "Converted from E-SEQ by APS MIDI Prep Tool"
_DESTINATION_WRITE_LOCKS = weakref.WeakValueDictionary()
_DESTINATION_WRITE_LOCKS_GUARD = threading.Lock()
_LEGACY_ESEQ_TEMPLATE = bytes(
    [
        0xFE,
        0x00,
        0x00,
        0x83,
        0x00,
        0x00,
        0x00,
        0x43,
        0x4F,
        0x4D,
        0x2D,
        0x45,
        0x53,
        0x45,
        0x51,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x80,
        0x00,
        0x40,
        0x00,
        0x50,
        0x00,
        0x00,
        0x00,
        0x0C,
        0x00,
        0x00,
        0x01,
        0x58,
        0x00,
        0x00,
        0x50,
        0x49,
        0x41,
        0x4E,
        0x4F,
        0x30,
        0x30,
        0x30,
        0x46,
        0x49,
        0x4C,
        0x00,
        0x58,
        0x04,
        0x04,
        0x00,
        0x00,
        0x06,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x82,
        0x00,
        0x77,
        0x00,
        0x00,
        0x10,
        0x7F,
        0x00,
        0x00,
        0x41,
        0x01,
        0x00,
        0x00,
        0x00,
        0x00,
        0x01,
        0x00,
        0x41,
        0x05,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
    ]
)


def _build_eseq_template():
    header = bytearray(ESEQ_HEADER_SIZE)
    header[0] = 0xFE
    header[7:15] = ESEQ_SIGNATURE
    header[0x17:0x1F] = bytes.fromhex("80 00 40 00 50 00 00 00")
    header[0x23] = 0x01
    header[0x34:0x36] = bytes([4, 4])
    header[0x43:0x47] = bytes([0x00, 0x77, 0x00, 0x00])
    header[0x47:0x51] = bytes.fromhex("10 7F 00 00 41 01 00 00 80 00")
    return bytes(header)


_ESEQ_TEMPLATE = _build_eseq_template()


class EseqConversionError(ValueError):
    """Raised when E-SEQ or MIDI conversion fails."""


@dataclass(frozen=True)
class ParsedEseqFile:
    events: list[tuple[int, int, bytes]]
    tempo_events: list[tuple[int, int]]
    time_signature_events: list[tuple[int, int, int]]
    base_bpm: int
    title: str
    end_tick: int
    tempo_factors: list[tuple[int, int]] = field(default_factory=list)


@dataclass(frozen=True)
class EseqTimingFields:
    duration_ticks: int
    delay_before_ticks: int
    delay_after_ticks: int


@dataclass(frozen=True)
class EseqTimingHint:
    before_ticks: int | None = None
    after_ticks: int | None = None
    visible_before_ticks: int | None = None
    visible_after_ticks: int | None = None
    source_title_blank: bool = False


@dataclass(frozen=True)
class EseqHeaderHint:
    slice_27_77: bytes | None = None
    prefix_00_stream: bytes | None = None
    source_note_mask: int | None = None


def _looks_like_electone_evt_file(file_path, header):
    if os.path.splitext(file_path or "")[1].lower() != ".evt":
        return False
    if len(header) < ELECTONE_EVT_STREAM_LENGTH_OFFSET + 4:
        return False
    if header[7:15] != ESEQ_SIGNATURE:
        return False
    try:
        file_size = os.path.getsize(file_path)
    except OSError:
        return False
    stream_length = int.from_bytes(
        header[
            ELECTONE_EVT_STREAM_LENGTH_OFFSET:ELECTONE_EVT_STREAM_LENGTH_OFFSET + 4
        ],
        "little",
    )
    return (
        stream_length > 0
        and file_size > ELECTONE_EVT_HEADER_SIZE
        and stream_length == file_size - ELECTONE_EVT_HEADER_SIZE
    )


def is_eseq_header(file_path, header):
    """Identify E-SEQ from a file prefix, excluding Electone EVT containers."""
    return (
        len(header) >= 15
        and header[7:15] == ESEQ_SIGNATURE
        and not _looks_like_electone_evt_file(file_path, header)
    )


def is_eseq_file(file_path):
    try:
        with open(file_path, "rb") as handle:
            header = handle.read(ELECTONE_EVT_HEADER_SIZE)
        return is_eseq_header(file_path, header)
    except OSError:
        return False


def _is_q11_eseq(data):
    return len(data) >= ESEQ_TITLE_END + 1 and data[7:15] == ESEQ_SIGNATURE and data[0x0F:0x17] == Q11_SIGNATURE


def is_clavinova_mda_eseq_bytes(data, filename=""):
    data = bytes(data or b"")
    if len(data) < CLAVINOVA_MDA_HEADER_SIZE + 1:
        return False
    if data[7:15] != ESEQ_SIGNATURE:
        return False
    if (
        data[0:7] == CLAVINOVA_MDA_HEADER_PREFIX
        and data[0x17:0x1F] == CLAVINOVA_MDA_CONST_17
        # A MIDI source without meter metadata produces no F9. The distinct
        # MDA header and stream start still identify its shorter container.
        and data[0x57:0x59] == b"\xF1\x00"
    ):
        return True
    return filename.upper().endswith(".MDA") and data[0x57:0x5A] == b"\xF1\x00\xF9"


def _detect_eseq_container(data, filename=""):
    """Resolve the layout using bytes and, when available, the source name."""
    if _is_q11_eseq(data):
        return ESEQ_CONTAINER_Q11
    if is_clavinova_mda_eseq_bytes(data, filename):
        return ESEQ_CONTAINER_CLAVINOVA_MDA
    return ESEQ_CONTAINER_DISKLAVIER


def _eseq_base_bpm(data, *, container_variant=None):
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    if container_variant in (ESEQ_CONTAINER_Q11, ESEQ_CONTAINER_CLAVINOVA_MDA):
        return _eseq_tempo_byte_to_bpm(data[0x24])
    return _eseq_tempo_byte_to_bpm(data[0x33])


def _eseq_tempo_byte_to_bpm(value):
    # Yamaha's esqrOpen and seq::songEseqSetInfo use zero as a sentinel,
    # including when FIL's 0x33 overrides a different value at 0x24.
    return value + 29 if value else ESEQ_DEFAULT_BPM


def _eseq_header_time_signature(data, *, container_variant=None):
    # Only the normal FIL program block has these meter fields. MDA and
    # Q11 use different layouts; their explicit F9 events remain authoritative.
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    if (
        container_variant != ESEQ_CONTAINER_DISKLAVIER
        or data[0x19] != 0x40
        or int.from_bytes(data[0x1B:0x1F], "little") != 0x50
    ):
        return None
    numerator, denominator = data[0x34:0x36]
    if not numerator or not denominator or denominator & (denominator - 1):
        return None
    return numerator, denominator.bit_length() - 1


def _eseq_event_stream_start(data, *, container_variant=None):
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    if container_variant == ESEQ_CONTAINER_Q11:
        return min(len(data), Q11_EVENT_STREAM_START)
    if container_variant == ESEQ_CONTAINER_CLAVINOVA_MDA:
        return min(len(data), CLAVINOVA_MDA_HEADER_SIZE)
    return ESEQ_HEADER_SIZE


def _decode_15(lo, hi):
    return ((hi & 0x7F) << 7) | (lo & 0x7F)


def _encode_15(value):
    if value < 0 or value > ESEQ_DELAY15_MAX:
        raise EseqConversionError("14-bit E-SEQ value out of range.")
    return bytes([value & 0x7F, (value >> 7) & 0x7F])


def _has_legacy_block_lengths(data, stream_start, *, container_variant=None):
    """Recognize the inconsistent block estimates found on legacy FIL disks.

    These normal headers store a 2048-byte multiple at 0x1F and a total/control
    word 256 or 512 bytes short of that implied end (saturated at 0xFFFF).
    Neither word bounds the musical events, even when it falls inside the file.
    Keep this exception separate from exact lengths and other containers.
    """
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    if (container_variant != ESEQ_CONTAINER_DISKLAVIER
            or stream_start != ESEQ_HEADER_SIZE or len(data) < ESEQ_HEADER_SIZE
            or data[0] != 0xFE or data[0x19] != 0x40
            or int.from_bytes(data[0x1B:0x1F], "little") != 0x50):
        return False
    stream_length = int.from_bytes(data[0x1F:0x23], "little")
    used_length = int.from_bytes(data[3:7], "little")
    return stream_length > 0 and stream_length % 2048 == 0 and (
        used_length in {
            min(stream_start + stream_length - adjustment, 0xFFFF)
            for adjustment in (0x100, 0x200)
        }
        # Some writers saturate the total as soon as the block count reaches
        # 64 KiB, even though the smaller control-word estimate has not.
        or (stream_length >= 0x10000 and used_length == 0xFFFF)
    )


def _has_legacy_placeholder_length(data, stream_start, *, container_variant=None):
    """Recognize the fixed 0x50/0xFFFF lengths in an older detailed-pedal header."""
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    return (
        container_variant == ESEQ_CONTAINER_DISKLAVIER and stream_start == ESEQ_HEADER_SIZE
        and len(data) >= ESEQ_HEADER_SIZE and data[0] == 0xFE
        and data[0x17:0x1F] == bytes.fromhex("80 00 40 00 50 00 00 00")
        and int.from_bytes(data[3:7], "little") == 0xFFFF
        and int.from_bytes(data[0x1F:0x23], "little") == 0x50
        and data[0x43:0x47] == bytes.fromhex("00 77 01 00")
    )


def _has_q11_total_length(data, stream_start, *, container_variant=None):
    """Recognize Q11's padded total-size field, distinct from stream counts."""
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    if (container_variant != ESEQ_CONTAINER_Q11 or stream_start != Q11_EVENT_STREAM_START
            or len(data) < Q11_EVENT_STREAM_START or data[0] != 0xFE
            or data[0x17:0x1F] != bytes.fromhex("80 00 00 00 D9 01 00 00")):
        return False
    total = int.from_bytes(data[0x1F:0x23], "little")
    return (total > stream_start and total % 2048 == 0
            and int.from_bytes(data[3:7], "little") == min(total, 0xFFFF))


def _validated_eseq_stop(data, stream_start):
    """Validate commands through F2, without interpreting bytes after the song."""
    pos = stream_start

    def require(size):
        if pos + size > len(data):
            raise EseqConversionError("Encountered an incomplete E-SEQ event.")

    while pos < len(data):
        status = data[pos]
        pos += 1
        if status < 0x80 or status == _ESEQ_PADDING_BYTE:
            continue
        if status == 0xF2:
            return pos
        if status == 0xF0:
            while pos < len(data):
                value = data[pos]
                pos += 1
                if value in (0xF3, 0xF4):
                    size = 1 if value == 0xF3 else 2
                    if pos + size > len(data):
                        raise EseqConversionError("Encountered an incomplete delay inside E-SEQ SysEx.")
                    pos += size
                elif value == 0xF7:
                    break
                elif value >= 0x80:
                    raise EseqConversionError(
                        f"Cannot safely preserve embedded E-SEQ SysEx status 0x{value:02X} in MIDI."
                    )
            else:
                raise EseqConversionError("Encountered an unterminated E-SEQ SysEx event.")
            continue
        if status == 0xF7:
            raise EseqConversionError(
                "Unexpected standalone F7 in E-SEQ; cannot safely identify the following song events."
            )
        if status in (0xF1, 0xF3, 0xFF):
            size = 1
        elif status in (0xF4, 0xF9, 0xFB):
            size = 2
        elif 0x80 <= status <= 0xEF:
            size = 1 if status & 0xF0 in (0xC0, 0xD0) else 2
        else:
            raise EseqConversionError(f"Unsupported E-SEQ opcode 0x{status:02X}.")
        require(size)
        if status < 0xF0 and any(value >= 0x80 for value in data[pos:pos + size]):
            raise EseqConversionError("Invalid data byte in an E-SEQ channel event.")
        pos += size

    raise EseqConversionError("Missing end marker in an E-SEQ file with legacy block length fields.")


def _legacy_eseq_stream_end(data, stream_start, *, allow_allocation_slack=False):
    """Validate a legacy song and the padding or final allocation block after it."""
    end = _validated_eseq_stop(data, stream_start)
    allocation_slack = (allow_allocation_slack and len(data) % 1024 == 0
                        and 0 <= len(data) - end < 1024)
    if (not allocation_slack
            and any(value not in (0, _ESEQ_PADDING_BYTE) for value in data[end:])):
        raise EseqConversionError("Unexpected trailing data after the legacy E-SEQ end marker.")
    return end


def _legacy_eseq_recovery_end(data, stream_start):
    """Find a recognized legacy song within allocated clusters or a bounded carve.

    Recovery does not know the original file's physical EOF. Validate the same
    musical commands as conversion, but leave allocation slack outside the song.
    Q11 total-size containers retain their physical-size requirement instead.
    """
    if (_has_legacy_block_lengths(data, stream_start)
            or _has_legacy_placeholder_length(data, stream_start)):
        return _validated_eseq_stop(data, stream_start)
    return None


def _declared_stream_end(data, stream_start, *, container_variant=None):
    if container_variant is None:
        container_variant = _detect_eseq_container(data)
    if _has_legacy_block_lengths(data, stream_start, container_variant=container_variant):
        return _legacy_eseq_stream_end(data, stream_start, allow_allocation_slack=True)
    if _has_legacy_placeholder_length(data, stream_start, container_variant=container_variant):
        return _legacy_eseq_stream_end(data, stream_start)
    if _has_q11_total_length(data, stream_start, container_variant=container_variant):
        total = int.from_bytes(data[0x1F:0x23], "little")
        if total > len(data):
            raise EseqConversionError("The Q11 E-SEQ container is incomplete.")
        return _legacy_eseq_stream_end(data[:total], stream_start)
    if container_variant == ESEQ_CONTAINER_CLAVINOVA_MDA and len(data) >= 0x23:
        used_length = int.from_bytes(data[0x1F:0x23], "little")
        if stream_start < used_length <= len(data):
            return used_length
    if len(data) >= 0x23:
        stream_length = int.from_bytes(data[0x1F:0x23], "little")
        stream_end = stream_start + stream_length
        if stream_length > 0 and stream_start <= stream_end <= len(data):
            return stream_end
    if len(data) >= 7:
        used_length = int.from_bytes(data[3:7], "little")
        if stream_start < used_length <= len(data):
            return used_length
    return None


def _decode_title_bytes(raw_title):
    return raw_title.decode("latin1", errors="replace").split("\x00", 1)[0].rstrip(" ")


def _encode_title_bytes(title):
    return (title or "").encode("latin1", errors="replace")[:ESEQ_TITLE_LENGTH].ljust(ESEQ_TITLE_LENGTH, b" ")


def _sanitize_ascii_filename_key(filename):
    stem, ext = os.path.splitext(os.path.basename(filename or ""))
    if not stem:
        stem = "PIANO000"
        ext = ext or ".FIL"

    def clean(text):
        return "".join(ch if 0x20 <= ord(ch) <= 0x7E else "_" for ch in text.upper())

    stem_bytes = clean(stem).encode("ascii", errors="replace")[:8].ljust(8)
    ext_bytes = clean(ext.lstrip(".")).encode("ascii", errors="replace")[:3].ljust(3)
    return stem_bytes + ext_bytes


def _clamp_base_bpm(bpm):
    bpm = int(round(float(bpm or 0)))
    # 29 would encode zero, which Yamaha plays at 117 BPM. Slower MIDI
    # tempos use a nonzero base plus an FB ratio instead.
    return max(30, min(284, bpm))


def _mpqn_to_bpm(mpqn):
    if mpqn <= 0:
        return 120.0
    return 60_000_000.0 / float(mpqn)


def _encode_vlq(value):
    if value < 0 or value > 0x0FFFFFFF:
        raise EseqConversionError("Variable-length value out of range.")
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append(0x80 | (value & 0x7F))
        value >>= 7
    out.reverse()
    return bytes(out)


def _build_midi_track(track_events, end_tick=None):
    track = bytearray()
    previous_tick = 0
    for abs_tick, raw in track_events:
        delta = abs_tick - previous_tick
        if delta < 0:
            raise EseqConversionError("MIDI events are out of order.")
        track.extend(_encode_vlq(delta))
        track.extend(raw)
        previous_tick = abs_tick
    if end_tick is None:
        end_delta = 0
    else:
        end_delta = int(end_tick) - previous_tick
        if end_delta < 0:
            raise EseqConversionError("MIDI end tick is before the last event.")
    track.extend(_encode_vlq(end_delta))
    track.extend(b"\xFF\x2F\x00")
    return bytes(track)


def _write_midi_track_name(raw_title):
    title_bytes = (raw_title or "Untitled").encode("latin1", errors="replace")
    return b"\xFF\x03" + _encode_vlq(len(title_bytes)) + title_bytes


def _write_midi_text(text):
    text_bytes = (text or "").encode("ascii", errors="replace")
    return b"\xFF\x01" + _encode_vlq(len(text_bytes)) + text_bytes


def _write_midi_tempo(mpqn):
    mpqn = max(1, min(int(mpqn), 0xFFFFFF))
    return b"\xFF\x51\x03" + mpqn.to_bytes(3, "big")


def _write_midi_time_signature(numerator, denominator_power):
    denominator_power = max(0, min(int(denominator_power), 7))
    return b"\xFF\x58\x04" + bytes([max(1, min(int(numerator), 255)), denominator_power, 24, 8])


def _write_midi_key_signature(sharps_flats, mode):
    sharps_flats = max(-7, min(int(sharps_flats), 7))
    mode = 1 if int(mode) else 0
    return b"\xFF\x59\x02" + struct.pack("bb", sharps_flats, mode)


def _encode_midi_sysex_event(raw):
    if not raw or raw[0] not in (0xF0, 0xF7):
        raise EseqConversionError("Invalid SysEx event payload.")
    return bytes([raw[0]]) + _encode_vlq(len(raw) - 1) + raw[1:]


def _is_zero_channel_volume_event(raw):
    return (
        len(raw) >= 3
        and (raw[0] & 0xF0) == 0xB0
        and raw[1] == CHANNEL_VOLUME_CONTROLLER
        and raw[2] == 0
    )


def _is_channel_volume_event(raw):
    return (
        len(raw) >= 3
        and (raw[0] & 0xF0) == 0xB0
        and raw[1] == CHANNEL_VOLUME_CONTROLLER
    )


def _is_note_on_event(raw):
    return len(raw) >= 3 and (raw[0] & 0xF0) == 0x90 and raw[2] > 0


def _midi_channel(raw):
    if raw and 0x80 <= raw[0] <= 0xEF:
        return raw[0] & 0x0F
    return None


def _zero_cc7_indexes_needing_playback_fix(events, tick_limit=None):
    """Find un-restored zeros in a chronologically ordered event sequence."""
    candidates = set()
    next_is_note = [False] * 16
    for index in range(len(events) - 1, -1, -1):
        abs_tick, _, raw = events[index]
        channel = _midi_channel(raw)
        if channel is None:
            continue
        if _is_channel_volume_event(raw):
            if raw[2] > 0:
                next_is_note[channel] = False
            elif next_is_note[channel] and (tick_limit is None or abs_tick <= tick_limit):
                candidates.add(index)
        elif _is_note_on_event(raw):
            next_is_note[channel] = True
    return candidates


def _startup_zero_cc7_indexes(events):
    """Find Yamaha volume mutes at or before each part's first sounding note.

    Use musical onset instead of an absolute time window so a long lead-in
    does not leave the startup mute in the exported MIDI. Commands at the
    first-note tick are initialization even if stored after that note.
    Later volume changes retain their original musical meaning.
    """
    first_note_ticks = {}
    for abs_tick, _order, raw in events:
        if _is_note_on_event(raw):
            first_note_ticks.setdefault(_midi_channel(raw), abs_tick)
    return {
        index
        for index, (abs_tick, _order, raw) in enumerate(events)
        if _is_channel_volume_event(raw) and raw[2] == 0
        and _midi_channel(raw) in first_note_ticks
        and abs_tick <= first_note_ticks[_midi_channel(raw)]
    }


def _cc7_indexes_for_policy(events, cc7_policy):
    if cc7_policy == CC7_POLICY_REMOVE_STARTUP_MUTES:
        return _startup_zero_cc7_indexes(events)
    return _zero_cc7_indexes_needing_playback_fix(events)


def _apply_cc7_policy(raw, should_adjust, cc7_policy):
    if not should_adjust:
        return raw
    if cc7_policy in (CC7_POLICY_PRESERVE, CC7_POLICY_WARN_ONLY):
        return raw
    if cc7_policy in (CC7_POLICY_DROP_EARLY_ZERO, CC7_POLICY_REMOVE_STARTUP_MUTES):
        return None
    if cc7_policy == CC7_POLICY_PLAYBACK_FIX_100:
        return raw[:2] + bytes([100])
    if cc7_policy == CC7_POLICY_PLAYBACK_FIX_127:
        return raw[:2] + bytes([127])
    raise EseqConversionError(f"Unsupported CC7 policy '{cc7_policy}'.")


def count_eseq_zero_volume_candidates(eseq_bytes, filename=""):
    """Count CC7 zeros followed by notes before volume is restored on that channel."""
    return len(_zero_cc7_indexes_needing_playback_fix(parse_eseq_bytes(eseq_bytes, filename).events))


def _normalize_midi_metadata_policy(midi_metadata_policy):
    policy = str(midi_metadata_policy or DEFAULT_MIDI_METADATA_POLICY).strip().lower()
    policy_aliases = {
        "clean_canonical": MIDI_METADATA_POLICY_CLEAN,
        "minimal_exe": MIDI_METADATA_POLICY_CLEAN,
        "archival_verbose": MIDI_METADATA_POLICY_ARCHIVAL,
        "reference_pairs": MIDI_METADATA_POLICY_ARCHIVAL,
    }
    policy = policy_aliases.get(policy, policy)
    if policy in {MIDI_METADATA_POLICY_CLEAN, MIDI_METADATA_POLICY_ARCHIVAL}:
        return policy
    raise EseqConversionError(f"Unsupported MIDI metadata policy '{midi_metadata_policy}'.")


def _effective_initial_mpqn(tempo_events):
    initial_mpqn = DEFAULT_MIDI_MPQN
    for tick, mpqn in tempo_events:
        if tick != 0:
            continue
        initial_mpqn = mpqn
    return initial_mpqn


def parse_eseq_bytes(eseq_bytes, filename=""):
    """Parse a complete stream using the logical source name for MDA variants.

    Exact declared lengths bound command payloads. Recognized legacy block
    estimates require a validated stop opcode; otherwise the existing length
    or physical-EOF fallback applies. Incomplete commands are rejected. Without
    a filename, container detection retains the byte-only behavior.
    """
    return _parse_eseq_bytes(eseq_bytes, filename, include_midi_timing=False)


def _parse_eseq_bytes(eseq_bytes, filename, *, include_midi_timing):
    # During MIDI export, retain timing commands in stream order. Grouping
    # them ahead of all events at a tick can split a SysEx message just
    # before its terminating continuation packet. Tick zero uses the final
    # effective header values.
    if len(eseq_bytes) < CLAVINOVA_MDA_HEADER_SIZE:
        raise EseqConversionError("File is too small to be a valid Yamaha E-SEQ file.")
    if eseq_bytes[7:15] != ESEQ_SIGNATURE:
        raise EseqConversionError("This does not look like a Yamaha E-SEQ file; the COM-ESEQ signature is missing.")

    data = eseq_bytes
    container_variant = _detect_eseq_container(data, filename)
    is_clavinova_mda = container_variant == ESEQ_CONTAINER_CLAVINOVA_MDA
    if not is_clavinova_mda and len(data) < ESEQ_HEADER_SIZE:
        raise EseqConversionError("File is too small to be a valid Yamaha E-SEQ file.")
    title = "" if is_clavinova_mda else _decode_title_bytes(data[ESEQ_TITLE_START:ESEQ_TITLE_END + 1])
    base_bpm = _eseq_base_bpm(data, container_variant=container_variant)

    abs_tick = 0
    pos = _eseq_event_stream_start(data, container_variant=container_variant)
    declared_stream_end = _declared_stream_end(data, pos, container_variant=container_variant)
    stream_end = declared_stream_end if declared_stream_end is not None else len(data)
    events = []
    initial_mpqn = 60_000_000 // base_bpm
    tempo_events = [(0, initial_mpqn)]
    tempo_factors = []
    time_signature_events = []
    last_time_signature = _eseq_header_time_signature(data, container_variant=container_variant)
    if last_time_signature is not None:
        time_signature_events.append((0, *last_time_signature))

    def require_event_data(size):
        if pos + size > stream_end:
            raise EseqConversionError("Encountered an incomplete E-SEQ event.")

    while pos < stream_end:
        status = data[pos]
        pos += 1

        if status < 0x80:
            continue

        if status == _ESEQ_PADDING_BYTE:
            continue

        if status == 0xF1:
            require_event_data(1)
            pos += 1
            continue

        if status == 0xF2:
            break

        if status == 0xF3:
            require_event_data(1)
            abs_tick += data[pos]
            pos += 1
            continue

        if status == 0xF4:
            require_event_data(2)
            abs_tick += _decode_15(data[pos], data[pos + 1])
            pos += 2
            continue

        if status == 0xFB:
            require_event_data(2)
            raw_factor = _decode_15(data[pos], data[pos + 1])
            tempo_factors.append((abs_tick, raw_factor))
            factor = max(1, raw_factor)
            pos += 2
            # Match Yamaha's integer microsecond header clock. Every FB is
            # relative to that original clock, not the preceding FB.
            mpqn = max(1, initial_mpqn * 1000 // factor)
            tempo_events.append((abs_tick, mpqn))
            if include_midi_timing and abs_tick:
                events.append((abs_tick, 0, _write_midi_tempo(mpqn)))
            continue

        if status == 0xF9:
            require_event_data(2)
            numerator = data[pos]
            denominator_power = data[pos + 1]
            pos += 2
            if numerator == 0 and denominator_power == 0:
                continue
            marker = (abs_tick, numerator, denominator_power)
            if last_time_signature != marker[1:]:
                time_signature_events.append(marker)
                last_time_signature = marker[1:]
                if include_midi_timing and abs_tick:
                    events.append((abs_tick, 0, _write_midi_time_signature(numerator, denominator_power)))
            continue

        if status == 0xFF:
            require_event_data(1)
            channel = data[pos]
            pos += 1
            events.append((abs_tick, 1, b"\xFF\x20\x01" + bytes([channel & 0x0F])))
            continue

        if status == 0xF7:
            raise EseqConversionError(
                "Unexpected standalone F7 in E-SEQ; cannot safely identify the following song events."
            )

        if status == 0xF0:
            # Legacy ESEQ2MID emits a packet at each embedded F3/F4 delay,
            # advances the clock, then resumes with an SMF F7 continuation.
            # The F7 packet marker is not part of the transmitted wire bytes.
            packet = bytearray(b"\xF0")
            while pos < stream_end:
                byte = data[pos]
                pos += 1
                if byte in (0xF3, 0xF4):
                    delay_size = 1 if byte == 0xF3 else 2
                    if pos + delay_size > stream_end:
                        raise EseqConversionError("Encountered an incomplete delay inside E-SEQ SysEx.")
                    events.append((abs_tick, 3, bytes(packet)))
                    abs_tick += data[pos] if byte == 0xF3 else _decode_15(data[pos], data[pos + 1])
                    pos += delay_size
                    packet = bytearray(b"\xF7")
                elif byte == 0xF7:
                    packet.append(byte)
                    events.append((abs_tick, 3, bytes(packet)))
                    break
                elif byte < 0x80:
                    packet.append(byte)
                else:
                    raise EseqConversionError(
                        f"Cannot safely preserve embedded E-SEQ SysEx status 0x{byte:02X} in MIDI."
                    )
            else:
                raise EseqConversionError("Encountered an unterminated E-SEQ SysEx event.")
            continue

        if 0x80 <= status <= 0xEF:
            size = 1 if status & 0xF0 in (0xC0, 0xD0) else 2
            require_event_data(size)
            if any(value >= 0x80 for value in data[pos:pos + size]):
                raise EseqConversionError("Invalid data byte in an E-SEQ channel event.")
            raw = bytes([status]) + data[pos:pos + size]
            pos += size
            events.append((abs_tick, 2, raw))
            continue

        raise EseqConversionError(f"Unsupported E-SEQ opcode 0x{status:02X}.")

    return ParsedEseqFile(
        events=events,
        tempo_events=tempo_events,
        time_signature_events=time_signature_events,
        base_bpm=base_bpm,
        title=title,
        end_tick=abs_tick,
        tempo_factors=tempo_factors,
    )


def derive_eseq_timing_fields(eseq_bytes, filename=""):
    parsed = parse_eseq_bytes(eseq_bytes, filename)
    event_ticks = [tick for tick, _, _ in parsed.events]
    note_ticks = [tick for tick, _, raw in parsed.events if _is_note_on_event(raw)]
    if event_ticks:
        delay_before_ticks = min(note_ticks) if note_ticks else min(event_ticks)
        delay_after_ticks = max(0, parsed.end_tick - max(event_ticks))
    else:
        delay_before_ticks = 0
        delay_after_ticks = 0
    return EseqTimingFields(
        duration_ticks=max(0, int(parsed.end_tick)),
        delay_before_ticks=max(0, int(delay_before_ticks)),
        delay_after_ticks=max(0, int(delay_after_ticks)),
    )


def _explorer_visible_delay_ticks(eseq_bytes, which, *, container_variant=None):
    data = bytes(eseq_bytes)
    stream_start = _eseq_event_stream_start(data, container_variant=container_variant)
    stream_end = _declared_stream_end(data, stream_start, container_variant=container_variant)
    if which == "before":
        pos = stream_start + 2
    elif which == "after":
        if stream_end is None:
            return 0
        pos = stream_end - 4
        if stream_end <= 0 or data[stream_end - 1] != 0xF2:
            return 0
    else:
        return 0

    if pos < 0 or pos + 2 >= len(data) or data[pos] != 0xF4:
        return 0
    return _decode_15(data[pos + 1], data[pos + 2])


def _clamp_directory_u16(value):
    return max(0, min(int(value or 0), ESEQ_DIRECTORY_U16_MAX))


def refresh_eseq_timing_fields_in_bytes(eseq_bytes):
    if _is_q11_eseq(eseq_bytes) or is_clavinova_mda_eseq_bytes(eseq_bytes):
        return bytes(eseq_bytes)
    timing = derive_eseq_timing_fields(eseq_bytes)
    data = bytearray(eseq_bytes)
    if len(data) < ESEQ_DELAY_AFTER_TICKS_OFFSET + 2:
        raise EseqConversionError("File is too small to contain E-SEQ timing metadata.")
    data[ESEQ_DURATION_TICKS_OFFSET:ESEQ_DURATION_TICKS_OFFSET + 4] = timing.duration_ticks.to_bytes(4, "little")
    data[ESEQ_DELAY_BEFORE_TICKS_OFFSET:ESEQ_DELAY_BEFORE_TICKS_OFFSET + 2] = _clamp_directory_u16(
        timing.delay_before_ticks,
    ).to_bytes(2, "little")
    data[ESEQ_DELAY_AFTER_TICKS_OFFSET:ESEQ_DELAY_AFTER_TICKS_OFFSET + 2] = _clamp_directory_u16(
        timing.delay_after_ticks,
    ).to_bytes(2, "little")
    return bytes(data)


def convert_eseq_bytes_to_midi_bytes(
    eseq_bytes,
    *,
    filename="",
    title_override=None,
    cc7_policy=DEFAULT_ESEQ_TO_MIDI_CC7_POLICY,
    midi_metadata_policy=DEFAULT_MIDI_METADATA_POLICY,
    include_conversion_text=True,
):
    midi_metadata_policy = _normalize_midi_metadata_policy(midi_metadata_policy)
    parsed = _parse_eseq_bytes(eseq_bytes, filename, include_midi_timing=True)
    track_events = []
    title_candidate = title_override if title_override is not None else parsed.title
    title = title_candidate if title_candidate and title_candidate.strip() else "Yamaha File"

    def add_track_event(abs_tick, raw):
        track_events.append((abs_tick, raw))

    initial_mpqn = _effective_initial_mpqn(parsed.tempo_events)
    add_track_event(0, _write_midi_tempo(initial_mpqn))
    # MDA can have its first meter change later, without an initial meter.
    initial_meter = None
    for tick, numerator, denominator_power in parsed.time_signature_events:
        if tick:
            break
        initial_meter = (numerator, denominator_power)
    if initial_meter:
        add_track_event(0, _write_midi_time_signature(*initial_meter))
    add_track_event(0, _write_midi_key_signature(*DEFAULT_KEY_SIGNATURE))
    add_track_event(0, _write_midi_track_name(title))
    if include_conversion_text:
        add_track_event(0, _write_midi_text(ESEQ_TO_MIDI_CONVERSION_TEXT))

    if midi_metadata_policy == MIDI_METADATA_POLICY_ARCHIVAL:
        container_variant = _detect_eseq_container(eseq_bytes, filename)
        stream_start = _eseq_event_stream_start(eseq_bytes, container_variant=container_variant)
        timing = derive_eseq_timing_fields(eseq_bytes, filename)
        visible_before_ticks = _explorer_visible_delay_ticks(
            eseq_bytes, "before", container_variant=container_variant,
        )
        visible_after_ticks = _explorer_visible_delay_ticks(
            eseq_bytes, "after", container_variant=container_variant,
        )
        add_track_event(
            0,
            _write_midi_text(
                f"{_ESEQ_TIMING_META_PREFIX} before={timing.delay_before_ticks} "
                f"after={timing.delay_after_ticks} duration={timing.duration_ticks} "
                f"visible_before={visible_before_ticks} visible_after={visible_after_ticks} "
                f"source_title_blank={1 if not parsed.title.strip() else 0}"
            ),
        )
        # MDA events start where a FIL would store its 32-byte title.
        prefix = bytes(eseq_bytes[:stream_start])
        fields = [_ESEQ_HEADER_META_PREFIX]
        if container_variant != ESEQ_CONTAINER_CLAVINOVA_MDA:
            fields.append(f"slice27_77={prefix[ESEQ_ORDER_KEY_START:ESEQ_TITLE_END + 1].hex()}")
        if container_variant == ESEQ_CONTAINER_DISKLAVIER:
            # Some imported flags are opaque or unset. Remember the actual
            # routing separately so an unchanged song retains those bytes.
            source_flags = analyze_eseq_playback_flags(raw for _, _, raw in parsed.events)
            fields.append(f"source_note_mask={source_flags.note_channel_mask:04X}")
        fields.append(f"prefix00_stream={prefix.hex()}")
        add_track_event(0, _write_midi_text(" ".join(fields)))

    cc7_indexes = _cc7_indexes_for_policy(parsed.events, cc7_policy)
    for index, (abs_tick, order, raw) in enumerate(parsed.events):
        raw = _apply_cc7_policy(raw, index in cc7_indexes, cc7_policy)
        if raw is None:
            continue
        if raw and raw[0] in (0xF0, 0xF7):
            raw = _encode_midi_sysex_event(raw)
        add_track_event(abs_tick, raw)

    track_bytes = _build_midi_track(track_events, end_tick=parsed.end_tick)
    header = struct.pack(">4sIHHH", b"MThd", 6, 0, 1, ESEQ_MIDI_DIVISION)
    return header + struct.pack(">4sI", b"MTrk", len(track_bytes)) + track_bytes


def _parse_midi_header(midi_bytes):
    try:
        header = parse_smf_header(midi_bytes)
    except ValueError as exc:
        raise EseqConversionError(str(exc)) from exc
    if header.division & 0x8000:
        raise EseqConversionError("SMPTE MIDI timebases are not supported for E-SEQ conversion.")
    return header.format_type, header.division


def _collect_merged_midi_events(midi_bytes, *, include_end_tick=False):
    format_type, division = _parse_midi_header(midi_bytes)
    if format_type == 2:
        raise EseqConversionError("MIDI format 2 files are not supported for E-SEQ conversion.")

    _, _, _, chunks = _parse_midi_chunks(midi_bytes)
    track_chunks = [chunk for chunk in chunks if chunk["id"] == b"MTrk"]
    if not track_chunks:
        raise EseqConversionError("No MIDI track chunks were found.")

    merged = []
    max_end_tick = 0
    for track_index, chunk in enumerate(track_chunks):
        track_data = midi_bytes[chunk["data_start"]:chunk["data_end"]]
        events, end_tick = _parse_track_events(track_data)
        events = _normalize_midi_sysex_packets(events, track_index=track_index)
        max_end_tick = max(max_end_tick, end_tick)
        for abs_tick, order, raw in events:
            _validate_midi_conversion_metadata(raw)
            merged.append((abs_tick, track_index, order, raw))

    merged.sort(key=lambda item: (item[0], item[1], item[2]))
    _validate_single_eseq_destination(merged)
    # A valid packet sequence in one track can still be interrupted by a
    # transmitted event in another track after merging to one E-SEQ stream.
    _normalize_midi_sysex_packets(
        [(tick, order, raw) for tick, _track, order, raw in merged], track_index=None,
    )
    if include_end_tick:
        return division, merged, max_end_tick
    return division, merged


def _validate_single_eseq_destination(events):
    """Require one used port before discarding SMF routing in an E-SEQ stream.

    Port declarations are track-local and affect only subsequent events.
    Metadata alone does not use a destination, but every channel message and
    transmitted SysEx packet does, even on a track without notes.
    """
    used_ports = set()
    for event, port in _events_with_midi_ports(events):
        raw = event[-1]
        if not raw or raw[0] == 0xFF:
            continue
        used_ports.add(port)
        if len(used_ports) > 1:
            numbers = ", ".join(str(number) for number in sorted(used_ports))
            raise EseqConversionError(
                f"The MIDI uses multiple MIDI ports ({numbers}). "
                "E-SEQ supports one MIDI destination; combining these ports would mix "
                "independent notes and controllers. Export each port separately or "
                "explicitly remap the source routing before converting."
            )


def _rescale_tick(tick, source_division, target_division):
    if source_division <= 0:
        raise EseqConversionError("MIDI division must be positive.")
    if source_division == target_division:
        return int(tick)
    return int(round((int(tick) * target_division) / float(source_division)))


def _extract_midi_titles(merged_events):
    titles = []
    for _, _, _, raw in merged_events:
        if raw[:2] != b"\xFF\x03":
            continue
        meta_len, pos = _read_vlq_from_bytes(raw, 2)
        title_bytes = raw[pos:pos + meta_len]
        title = title_bytes.decode("latin1", errors="replace")
        if title.strip():
            titles.append(title)
    return titles


def _decode_midi_meta_text(raw):
    if raw[:2] not in {b"\xFF\x01", b"\xFF\x06", b"\xFF\x7F"}:
        return ""
    meta_len, pos = _read_vlq_from_bytes(raw, 2)
    return raw[pos:pos + meta_len].decode("latin1", errors="replace")


def _extract_eseq_timing_hint(merged_events):
    for _, _, _, raw in merged_events:
        text = _decode_midi_meta_text(raw).strip()
        if not text.startswith(_ESEQ_TIMING_META_PREFIX):
            continue
        fields = {}
        for token in text[len(_ESEQ_TIMING_META_PREFIX):].strip().split():
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            try:
                fields[key.strip().lower()] = max(0, int(value.strip()))
            except ValueError:
                continue
        before = fields.get("before")
        after = fields.get("after")
        visible_before = fields.get("visible_before", before)
        visible_after = fields.get("visible_after", after)
        if any(value is not None for value in (before, after, visible_before, visible_after)):
            return EseqTimingHint(
                before_ticks=before,
                after_ticks=after,
                visible_before_ticks=visible_before,
                visible_after_ticks=visible_after,
                source_title_blank=bool(fields.get("source_title_blank", 0)),
            )
    return None


def _extract_eseq_header_hint(merged_events):
    expected_length = ESEQ_TITLE_END + 1 - ESEQ_ORDER_KEY_START
    header_slice = None
    header_prefix = None
    source_note_mask = None
    for _, _, _, raw in merged_events:
        text = _decode_midi_meta_text(raw).strip()
        if not text.startswith(_ESEQ_HEADER_META_PREFIX):
            continue
        for token in text[len(_ESEQ_HEADER_META_PREFIX):].strip().split():
            if token.startswith("source_note_mask="):
                value = token.split("=", 1)[1]
                if len(value) == 4 and all(char in "0123456789abcdefABCDEF" for char in value):
                    source_note_mask = int(value, 16)
                continue
            if token.startswith("slice27_77="):
                value = token.split("=", 1)[1].strip()
                try:
                    candidate = bytes.fromhex(value)
                except ValueError:
                    continue
                if len(candidate) == expected_length:
                    header_slice = candidate
                continue
            if token.startswith("prefix00_stream="):
                value = token.split("=", 1)[1].strip()
                try:
                    candidate = bytes.fromhex(value)
                except ValueError:
                    continue
                if candidate[7:15] != ESEQ_SIGNATURE:
                    continue
                if len(candidate) == CLAVINOVA_MDA_HEADER_SIZE:
                    # Older exports also stored a FIL slice containing MDA
                    # events. Retain E-SEQ provenance but no FIL header fields.
                    return EseqHeaderHint()
                if len(candidate) >= ESEQ_HEADER_SIZE:
                    header_prefix = candidate
        if header_slice is not None or header_prefix is not None:
            return EseqHeaderHint(
                slice_27_77=header_slice,
                prefix_00_stream=header_prefix,
                source_note_mask=source_note_mask,
            )
    return None


def _should_write_header_title(header_title_bytes, merged_events, timing_hint, title_override):
    if title_override is not None:
        return True
    header_title = _decode_title_bytes(header_title_bytes)
    midi_titles = _extract_midi_titles(merged_events)
    if not midi_titles:
        return False
    midi_title = midi_titles[0]
    is_blank_source_fallback = (
        timing_hint
        and timing_hint.source_title_blank
        and midi_title.strip() == "Yamaha File"
    )
    return not is_blank_source_fallback and midi_title != header_title


def _read_vlq_from_bytes(data, offset):
    value = 0
    pos = offset
    for _ in range(4):
        if pos >= len(data):
            raise EseqConversionError("Unexpected end of MIDI meta event.")
        byte = data[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if (byte & 0x80) == 0:
            return value, pos
    raise EseqConversionError("Invalid variable-length quantity.")


def _validate_midi_conversion_metadata(raw):
    """Validate metadata semantics before selecting either timing writer.

    Unknown meta events retain their opaque payloads. The SMF parser already
    checks event framing; these fixed-size fields also need value checks so a
    writer cannot silently ignore, truncate, or mask a malformed setting.
    """
    if raw[:2] not in (b"\xFF\x51", b"\xFF\x58", b"\xFF\x20", b"\xFF\x21"):
        return
    size, offset = _read_vlq_from_bytes(raw, 2)
    payload = raw[offset:]
    if raw[1] == 0x51:
        if size != 3 or len(payload) != 3 or int.from_bytes(payload, "big") == 0:
            raise EseqConversionError("Invalid MIDI tempo: expected exactly 3 bytes and a nonzero value.")
    elif raw[1] == 0x58:
        if size != 4 or len(payload) != 4 or payload[0] == 0:
            raise EseqConversionError("Invalid MIDI time signature: expected exactly 4 bytes and a positive numerator.")
    elif raw[1] == 0x21:
        if size != 1 or len(payload) != 1:
            raise EseqConversionError("Invalid MIDI port: expected exactly 1 byte.")
    elif size != 1 or len(payload) != 1 or payload[0] > 15:
        raise EseqConversionError("Invalid MIDI channel prefix: expected exactly 1 byte with a value from 0 to 15.")


def _choose_eseq_title(merged_events, title_override, filename_hint):
    if title_override is not None:
        if title_override.strip():
            return title_override

    for candidate in _extract_midi_titles(merged_events):
        if candidate.strip():
            return candidate

    stem = os.path.splitext(os.path.basename(filename_hint or "UNTITLED"))[0].strip()
    return stem or "Untitled"


def _decode_midi_sysex_event(raw):
    if not raw or raw[0] not in (0xF0, 0xF7):
        raise EseqConversionError("Invalid MIDI SysEx event.")
    payload_length, payload_start = _read_vlq_from_bytes(raw, 1)
    payload_end = payload_start + payload_length
    if payload_end != len(raw):
        raise EseqConversionError("Malformed MIDI SysEx event.")
    return bytes([raw[0]]) + raw[payload_start:payload_end]


def _normalize_midi_sysex_packets(events, *, track_index):
    """Validate complete SMF SysEx packet sequences without changing their ticks.

    F7 is a continuation packet marker, not a transmitted leading byte. Its
    payload is representable only after an unfinished F0 in the same track.
    E-SEQ F3/F4 delays preserve packet timing; non-transmitted text metadata may
    occur between packets, but channel, tempo, meter, and prefix events cannot.
    """
    pending = False
    for tick, _order, raw in events:
        status = raw[0] if raw else None
        location = f"track {track_index + 1}, tick {tick}" if track_index is not None else f"merged tracks, tick {tick}"
        if status not in (0xF0, 0xF7):
            if pending and (status != 0xFF or raw[:2] in (b"\xFF\x20", b"\xFF\x51", b"\xFF\x58")):
                raise EseqConversionError(
                    f"Cannot preserve MIDI SysEx packets with intervening MIDI events in E-SEQ ({location})."
                )
            continue

        payload = _decode_midi_sysex_event(raw)[1:]
        if status == 0xF7 and not pending:
            raise EseqConversionError(
                f"Cannot preserve a standalone MIDI F7 escape event in E-SEQ ({location}). "
                "Keep this song as MIDI; the escape data and following notes were not converted."
            )
        if status == 0xF0 and pending:
            raise EseqConversionError(
                f"A MIDI SysEx message starts before the preceding message ends ({location})."
            )
        body = payload[:-1] if payload.endswith(b"\xF7") else payload
        if any(byte >= 0x80 for byte in body):
            raise EseqConversionError(
                f"Cannot safely preserve MIDI SysEx containing an embedded status or premature F7 ({location})."
            )
        pending = not payload.endswith(b"\xF7")

    if pending:
        track_label = f"track {track_index + 1}" if track_index is not None else "merged tracks"
        raise EseqConversionError(
            f"MIDI SysEx in {track_label} is missing its terminating F7; E-SEQ conversion was not performed."
        )
    return events


def _eseq_delta_size(delta, *, prefer_long=False, avoid_long=False):
    """Count encoded delay bytes without expanding the commanded duration."""
    if delta < 0:
        raise EseqConversionError("Negative E-SEQ deltas are not supported.")
    ticks = int(delta)
    if avoid_long:
        return 2 * ((ticks + 0x7E) // 0x7F)
    chunks, remainder = divmod(ticks, ESEQ_DELAY15_MAX)
    return 3 * chunks + (3 if prefer_long or remainder > 0x7F else 2) * bool(remainder)


def _check_eseq_output_size(size, *, pad_output=False):
    if pad_output:
        size = ((size + 2047) // 2048) * 2048
    if size > MAX_ESEQ_OUTPUT_BYTES:
        raise EseqConversionError(
            f"E-SEQ output exceeds the conversion size limit of {MAX_ESEQ_OUTPUT_BYTES:,} bytes."
        )


def _encode_eseq_delta(delta, *, prefer_long=False, avoid_long=False):
    _check_eseq_output_size(_eseq_delta_size(delta, prefer_long=prefer_long, avoid_long=avoid_long))
    out = bytearray()
    remaining = int(delta)
    if avoid_long:
        while remaining > 0:
            chunk = min(remaining, 0x7F)
            out.extend(b"\xF3" + bytes([chunk]))
            remaining -= chunk
        return bytes(out)
    if prefer_long and 0 < remaining <= ESEQ_DELAY15_MAX:
        return b"\xF4" + _encode_15(remaining)
    while remaining > 0:
        if prefer_long and remaining <= ESEQ_DELAY15_MAX:
            out.extend(b"\xF4" + _encode_15(remaining))
            remaining = 0
            continue
        # Factory files and legacy MID2ESEQ use a seven-bit F3 operand.
        # Keep the reader's wider compatibility, but write F4 from 128 ticks.
        if remaining <= 0x7F:
            out.extend(b"\xF3" + bytes([remaining]))
            remaining = 0
            continue
        chunk = min(remaining, ESEQ_DELAY15_MAX)
        if prefer_long and 0 < remaining - chunk <= 0x7F:
            chunk = max(1, remaining - 0x80)
        out.extend(b"\xF4" + _encode_15(chunk))
        remaining -= chunk
    return bytes(out)


def _build_time_signature_markers(time_signature_events, last_tick):
    if not time_signature_events:
        time_signature_events = [(0, *DEFAULT_TIME_SIGNATURE)]

    # Preserve source order at a shared tick: the last signature is the one
    # that governs the following measure. Sorting by its value reverses that
    # precedence for some perfectly valid MIDI files.
    sorted_events = sorted(time_signature_events, key=lambda item: item[0])
    deduped = []
    for tick, numerator, denominator_power in sorted_events:
        denominator_power = int(denominator_power)
        # This writer preserves meter; legacy MID2ESEQ deliberately omits it.
        # Keep the meter within the standard header's one-byte denominator range.
        if not 0 <= denominator_power <= 7:
            raise EseqConversionError(
                f"Unsupported MIDI time signature denominator exponent {denominator_power}: "
                "E-SEQ preservation supports values from 0 to 7 (denominators 1 to 128)."
            )
        marker = (int(tick), max(1, int(numerator)), denominator_power)
        if deduped and deduped[-1][0] == marker[0]:
            deduped[-1] = marker
        else:
            deduped.append(marker)

    # Count every segment before expanding any of them. Segments cannot
    # overlap after shared-tick deduplication, so no marker set/sort is needed.
    # The budget includes markers later omitted inside SysEx or a prelude.
    segments = []
    marker_count = 0
    for index, (tick, numerator, denominator_power) in enumerate(deduped):
        next_tick = deduped[index + 1][0] if index + 1 < len(deduped) else last_tick
        denominator = 1 << denominator_power
        measure_ticks = max(1, int(round(ESEQ_MIDI_DIVISION * numerator * 4.0 / denominator)))
        stop_tick = max(next_tick, tick)
        if index == len(deduped) - 1 and last_tick > stop_tick:
            stop_tick = last_tick
        count = max(1, (stop_tick - tick + measure_ticks - 1) // measure_ticks)
        marker_count += count
        if marker_count > MAX_ESEQ_GENERATED_MARKERS:
            raise EseqConversionError(
                f"E-SEQ barline marker count exceeds the conversion limit of {MAX_ESEQ_GENERATED_MARKERS:,}."
            )
        segments.append((tick, numerator, denominator_power, measure_ticks, count))
    _check_eseq_output_size(marker_count * 3)
    return [
        (tick + index * measure_ticks, numerator, denominator_power)
        for tick, numerator, denominator_power, measure_ticks, count in segments
        for index in range(count)
    ]


_GENERATED_BARLINE_ORDER = 1


def _iter_eseq_stream_parts(combined_events, last_tick, visible_before, visible_after):
    """Plan delays and payloads without allocating the encoded delays."""
    previous_tick = 0
    first_nonzero_delta = True
    sysex_open = False
    for abs_tick, order, raw in combined_events:
        if sysex_open and raw[:1] != b"\xF7":
            # Generated barlines can be omitted. Never drop or transmit
            # an explicit timing command as part of the SysEx payload.
            if order == _GENERATED_BARLINE_ORDER and raw[:1] == b"\xF9":
                continue
            if raw[:1] in (b"\xF9", b"\xFB"):
                raise EseqConversionError(
                    "Cannot preserve a tempo or meter change during MIDI SysEx continuation packets in E-SEQ."
                )
            raise EseqConversionError(
                "Cannot preserve an event interleaved with MIDI SysEx continuation packets in E-SEQ."
            )
        delta = abs_tick - previous_tick
        prefer_long = first_nonzero_delta and delta > 0 and visible_before is not None and visible_before > 0
        avoid_long = first_nonzero_delta and delta > 0 and visible_before == 0
        # Strip the SMF continuation marker, retaining the transmitted F7.
        yield delta, prefer_long, avoid_long, raw[1:] if raw[:1] == b"\xF7" else raw
        if delta > 0:
            first_nonzero_delta = False
        if raw[:1] in (b"\xF0", b"\xF7"):
            sysex_open = not raw[1:].endswith(b"\xF7")
        previous_tick = abs_tick
    yield max(0, last_tick - previous_tick), visible_after is None or visible_after > 0, visible_after == 0, b"\xF2"


def _build_eseq_stream(combined_events, last_tick, timing_hint, *, header_size, pad_output):
    visible_before = timing_hint.visible_before_ticks if timing_hint is not None else None
    visible_after = timing_hint.visible_after_ticks if timing_hint is not None else None
    output_size = header_size
    # Check the entire output, including the header, terminator and padding,
    # before constructing the stream or expanding a single delay.
    for delta, prefer_long, avoid_long, raw in _iter_eseq_stream_parts(
        combined_events, last_tick, visible_before, visible_after,
    ):
        output_size += _eseq_delta_size(delta, prefer_long=prefer_long, avoid_long=avoid_long) + len(raw)
        _check_eseq_output_size(output_size, pad_output=pad_output)

    stream = bytearray()
    for delta, prefer_long, avoid_long, raw in _iter_eseq_stream_parts(
        combined_events, last_tick, visible_before, visible_after,
    ):
        stream.extend(_encode_eseq_delta(delta, prefer_long=prefer_long, avoid_long=avoid_long))
        stream.extend(raw)
    return stream


def _finalize_eseq_header(
    stream_bytes,
    base_bpm,
    title,
    filename_hint,
    time_signature_events,
    end_tick,
    delay_before_ticks,
    delay_after_ticks,
    playback_flags,
):
    used_length = ESEQ_HEADER_SIZE + len(stream_bytes)
    if used_length > 0xFFFFFFFF:
        raise EseqConversionError("E-SEQ output is too large for the Yamaha E-SEQ file format.")

    numerator, denominator_power = DEFAULT_TIME_SIGNATURE
    for tick, next_numerator, next_denominator in time_signature_events:
        if tick == 0:
            numerator, denominator_power = next_numerator, next_denominator
    denominator = 1 << denominator_power
    header = bytearray(_ESEQ_TEMPLATE)
    if len(header) != ESEQ_HEADER_SIZE:
        raise EseqConversionError("Internal E-SEQ header template has the wrong size.")
    header[0] = 0xFE
    header[7:15] = ESEQ_SIGNATURE
    header[3:7] = used_length.to_bytes(4, "little")
    header[0x1F:0x23] = len(stream_bytes).to_bytes(4, "little")
    header[0x24] = max(0, min(base_bpm - 29, 255))
    header[0x33] = max(0, min(base_bpm - 29, 255))
    header[0x27:0x32] = _sanitize_ascii_filename_key(filename_hint)
    header[ESEQ_TITLE_START:ESEQ_TITLE_END + 1] = _encode_title_bytes(title)
    header[0x34] = max(1, min(numerator, 255))
    header[0x35] = max(1, min(denominator, 255))
    header[0x37:0x3B] = max(0, min(int(end_tick), 0xFFFFFFFF)).to_bytes(4, "little")
    header[0x3B:0x3D] = _clamp_directory_u16(delay_before_ticks).to_bytes(2, "little")
    header[0x3F:0x41] = _clamp_directory_u16(delay_after_ticks).to_bytes(2, "little")
    header[0x43:0x47] = bytes([0x00, 0x77, 0x00, 0x00])
    _write_eseq_playback_flags(header, playback_flags)
    return bytes(header)


def _write_eseq_playback_flags(header, flags):
    # Yamaha esqw::writeTgId/writeHp/writeTrackStatus. Controllers alone
    # neither imply half-pedal data nor occupy a note channel.
    header[0x45] = int(flags.has_xg)
    header[0x51] = int(flags.has_half_pedal)
    header[0x54:0x56] = flags.note_channel_mask.to_bytes(2, "little")


def _finalize_clavinova_mda_header(stream_bytes, base_bpm, filename_hint):
    used_length = CLAVINOVA_MDA_HEADER_SIZE + len(stream_bytes)
    if used_length > 0xFFFFFFFF:
        raise EseqConversionError("MDA output is too large for the Yamaha Clavinova E-SEQ file format.")

    header = bytearray(CLAVINOVA_MDA_HEADER_SIZE)
    header[0:7] = CLAVINOVA_MDA_HEADER_PREFIX
    header[7:15] = ESEQ_SIGNATURE
    header[0x0F:0x17] = b" " * 8
    header[0x17:0x1F] = CLAVINOVA_MDA_CONST_17
    header[0x1F:0x23] = used_length.to_bytes(4, "little")
    header[0x24] = max(0, min(base_bpm - 29, 255))
    header[0x27:0x32] = _sanitize_ascii_filename_key(filename_hint or "CLP_01.MDA")
    header[0x33] = 0x0B
    header[0x39:0x3B] = b"\x03\x80"
    return bytes(header)


def _pad_eseq_output(data):
    remainder = len(data) % 2048
    if remainder == 0:
        return data
    return data + bytes([_ESEQ_PADDING_BYTE]) * (2048 - remainder)


def _yamaha_pedal_events(events, controllers):
    """Expand pedal companions at their source tick, retaining merged order."""
    from .eseq_pedals import YamahaPedalConverter

    converter = YamahaPedalConverter(controllers)
    for tick, track, order, raw in events:
        for offset, message in enumerate(converter.convert_message(raw)):
            yield tick, track, order * 2 + offset, message


def convert_midi_bytes_to_eseq_bytes(
    midi_bytes,
    *,
    title_override=None,
    filename_hint="",
    cc7_policy=DEFAULT_CC7_POLICY,
    container_variant=ESEQ_CONTAINER_DISKLAVIER,
    timing_policy=ESEQ_TIMING_POLICY_AUTO,
    pedal_policy=ESEQ_PEDAL_POLICY_AUTO,
):
    container_variant = (container_variant or ESEQ_CONTAINER_DISKLAVIER).strip().lower()
    if container_variant not in {ESEQ_CONTAINER_DISKLAVIER, ESEQ_CONTAINER_CLAVINOVA_MDA}:
        raise EseqConversionError(f"Unsupported E-SEQ container variant '{container_variant}'.")
    timing_policy = str(timing_policy or ESEQ_TIMING_POLICY_AUTO).strip().lower()
    if timing_policy not in {
        ESEQ_TIMING_POLICY_AUTO, ESEQ_TIMING_POLICY_PRESERVE, ESEQ_TIMING_POLICY_MID2ESEQ,
    }:
        raise EseqConversionError(f"Unsupported E-SEQ timing policy '{timing_policy}'.")
    if container_variant != ESEQ_CONTAINER_DISKLAVIER and timing_policy == ESEQ_TIMING_POLICY_MID2ESEQ:
        raise EseqConversionError("MID2ESEQ compatibility output requires the Disklavier FIL container.")
    pedal_policy = str(pedal_policy or ESEQ_PEDAL_POLICY_AUTO).strip().lower()
    if pedal_policy not in {
        ESEQ_PEDAL_POLICY_AUTO, ESEQ_PEDAL_POLICY_PRESERVE, ESEQ_PEDAL_POLICY_YAMAHA,
    }:
        raise EseqConversionError(f"Unsupported E-SEQ pedal policy '{pedal_policy}'.")
    if container_variant != ESEQ_CONTAINER_DISKLAVIER and pedal_policy == ESEQ_PEDAL_POLICY_YAMAHA:
        raise EseqConversionError("Yamaha pedal routing requires the Disklavier FIL container.")

    division, merged_events, midi_end_tick = _collect_merged_midi_events(midi_bytes, include_end_tick=True)
    if division <= 0:
        raise EseqConversionError("MIDI division must be positive.")
    timing_hint = _extract_eseq_timing_hint(merged_events)
    header_hint = _extract_eseq_header_hint(merged_events)
    # E-SEQ-derived MIDI keeps its existing timing on return, including clean
    # exports with only the short conversion notice. Fresh MIDI follows the
    # independently verified MID2ESEQ output convention for older Disklaviers.
    eseq_origin = timing_hint is not None or header_hint is not None or any(
        _decode_midi_meta_text(raw).strip() == ESEQ_TO_MIDI_CONVERSION_TEXT
        for _tick, _track, _order, raw in merged_events
    )
    use_yamaha_pedals = container_variant == ESEQ_CONTAINER_DISKLAVIER and (
        pedal_policy == ESEQ_PEDAL_POLICY_YAMAHA
        or (pedal_policy == ESEQ_PEDAL_POLICY_AUTO and not eseq_origin)
    )
    controllers = frozenset()
    if use_yamaha_pedals:
        from .eseq_pedals import YamahaPedalConverter, yamaha_pedal_controllers

        # Classify complete lanes before writing, including their releases.
        # Keep source events intact until the timing writer schedules them.
        controllers = yamaha_pedal_controllers(raw for _tick, _track, _order, raw in merged_events)
    use_mid2eseq = container_variant == ESEQ_CONTAINER_DISKLAVIER and (
        timing_policy == ESEQ_TIMING_POLICY_MID2ESEQ
        or (timing_policy == ESEQ_TIMING_POLICY_AUTO and not eseq_origin)
    )
    if use_mid2eseq:
        from .eseq_legacy import build_legacy_eseq_bytes

        # Apply the same explicit volume policy before scheduling. Keep MIDI
        # ticks and tempo events intact until the legacy writer integrates time.
        musical = [
            (index, (_rescale_tick(tick, division, ESEQ_MIDI_DIVISION), order, raw))
            for index, (tick, _track, order, raw) in enumerate(merged_events)
            if raw and raw[0] != 0xFF
        ]
        cc7_indexes = _cc7_indexes_for_policy([event for _, event in musical], cc7_policy)
        replacements = {
            index: _apply_cc7_policy(event[2], position in cc7_indexes, cc7_policy)
            for position, (index, event) in enumerate(musical)
        }
        prepared_events = []
        for index, (tick, track, order, raw) in enumerate(merged_events):
            raw = replacements.get(index, raw)
            if raw is not None:
                prepared_events.append((tick, track, order, raw))
        pedals = YamahaPedalConverter(controllers) if controllers else None
        result = build_legacy_eseq_bytes(
            prepared_events, division,
            title=_choose_eseq_title(merged_events, title_override, filename_hint),
            filename_hint=filename_hint,
            channel_message_transform=pedals.convert_message if pedals else None,
            sysex_observer=pedals.observe_sysex if pedals else None,
        )
        if use_yamaha_pedals:
            # Describe the emitted data, including synthesized binary events
            # and suppressed duplicate detail. Replay only the pure pedal
            # transform; the legacy writer alone assigns output times.
            flag_events = _yamaha_pedal_events(prepared_events, controllers) if controllers else prepared_events
            messages = (
                _decode_midi_sysex_event(raw) if raw[0] in (0xF0, 0xF7) else raw
                for _tick, _track, _order, raw in flag_events
            )
            header = bytearray(result[:ESEQ_HEADER_SIZE])
            _write_eseq_playback_flags(header, analyze_eseq_playback_flags(messages))
            result = bytes(header) + result[ESEQ_HEADER_SIZE:]
        return result
    if controllers:
        merged_events = list(_yamaha_pedal_events(merged_events, controllers))
    normalized_events = []
    tempo_by_tick = {}
    time_signature_events = []
    tempo_orders = {}
    meter_orders = {}

    # Reserve order zero for F1 and one for synthetic barlines. Explicit
    # timing changes retain their place relative to packets at the same tick.
    for event_sequence, (abs_tick, _, _, raw) in enumerate(merged_events, start=2):
        scaled_tick = _rescale_tick(abs_tick, division, ESEQ_MIDI_DIVISION)

        if raw[:2] == b"\xFF\x51":
            meta_len, payload_start = _read_vlq_from_bytes(raw, 2)
            payload = raw[payload_start:payload_start + meta_len]
            # Distinct input ticks can round to the same E-SEQ tick. Only
            # the final tempo applies, including a return to the base at zero.
            tempo_by_tick[scaled_tick] = int.from_bytes(payload, "big")
            tempo_orders[scaled_tick] = event_sequence
            continue

        if raw[:2] == b"\xFF\x58":
            meta_len, payload_start = _read_vlq_from_bytes(raw, 2)
            payload = raw[payload_start:payload_start + meta_len]
            time_signature_events.append((scaled_tick, payload[0], payload[1]))
            meter_orders[scaled_tick] = event_sequence
            continue

        if raw[:2] == b"\xFF\x20":
            meta_len, payload_start = _read_vlq_from_bytes(raw, 2)
            payload = raw[payload_start:payload_start + meta_len]
            normalized_events.append((scaled_tick, event_sequence, b"\xFF" + payload))
            continue

        if raw and raw[0] == 0xFF:
            continue

        if raw and raw[0] in (0xF0, 0xF7):
            normalized_events.append((scaled_tick, event_sequence, _decode_midi_sysex_event(raw)))
            continue

        normalized_events.append((scaled_tick, event_sequence, raw))

    tempo_events = sorted(tempo_by_tick.items())
    time_signature_events.sort(key=lambda item: item[0])
    normalized_events.sort(key=lambda item: (item[0], item[1]))
    cc7_indexes = _cc7_indexes_for_policy(normalized_events, cc7_policy)
    adjusted_events = []
    for index, (tick, order, raw) in enumerate(normalized_events):
        raw = _apply_cc7_policy(raw, index in cc7_indexes, cc7_policy)
        if raw is None:
            continue
        adjusted_events.append((tick, order, raw))
    normalized_events = adjusted_events

    if timing_hint and normalized_events:
        desired_before = timing_hint.before_ticks
        if desired_before is not None:
            real_event_ticks = [tick for tick, _, _ in normalized_events]
            note_ticks = [tick for tick, _, raw in normalized_events if _is_note_on_event(raw)]
            current_before = min(note_ticks) if note_ticks else min(real_event_ticks)
            shift_ticks = max(0, int(desired_before) - int(current_before))
            if shift_ticks:
                normalized_events = [
                    (tick + shift_ticks, order, raw)
                    for tick, order, raw in normalized_events
                ]
                normalized_events.sort(key=lambda item: (item[0], item[1]))

    initial_mpqn = _effective_initial_mpqn(tempo_events)
    base_bpm = _clamp_base_bpm(_mpqn_to_bpm(initial_mpqn))
    if container_variant == ESEQ_CONTAINER_DISKLAVIER and header_hint is not None:
        # Archival output restores the source header below. Encode FB factors
        # against that same header tempo, even when a tick-zero FB command made
        # the MIDI's initial tempo differ from the original base tempo.
        if header_hint.prefix_00_stream is not None and _is_q11_eseq(header_hint.prefix_00_stream):
            base_bpm = _eseq_base_bpm(header_hint.prefix_00_stream)
        elif header_hint.slice_27_77 is not None:
            base_bpm = _eseq_tempo_byte_to_bpm(header_hint.slice_27_77[0x33 - ESEQ_ORDER_KEY_START])
    title = _choose_eseq_title(merged_events, title_override, filename_hint)
    if timing_hint and timing_hint.source_title_blank and title_override is None:
        midi_titles = _extract_midi_titles(merged_events)
        if not midi_titles or midi_titles[0].strip() in {"", "Yamaha File"}:
            title = ""

    last_tick = 0
    if normalized_events:
        last_tick = max(last_tick, normalized_events[-1][0])
    if tempo_events:
        last_tick = max(last_tick, tempo_events[-1][0])
    if time_signature_events:
        last_tick = max(last_tick, time_signature_events[-1][0])
    last_tick = max(last_tick, _rescale_tick(midi_end_tick, division, ESEQ_MIDI_DIVISION))
    if timing_hint and normalized_events:
        desired_after = timing_hint.after_ticks
        if desired_after is not None:
            last_real_event_tick = max(tick for tick, _, _ in normalized_events)
            last_tick = max(last_tick, last_real_event_tick + int(desired_after))

    marker_events = _build_time_signature_markers(time_signature_events, last_tick) if time_signature_events else []
    if timing_hint and normalized_events and (
        timing_hint.visible_before_ticks is None or timing_hint.visible_before_ticks > 0
    ):
        first_stream_tick = min(tick for tick, _, _ in normalized_events)
        if first_stream_tick > 0:
            restored_meter = None
            if header_hint is not None:
                if header_hint.prefix_00_stream is not None:
                    restored_meter = _eseq_header_time_signature(header_hint.prefix_00_stream)
                elif header_hint.slice_27_77 is not None:
                    restored_header = bytearray(_ESEQ_TEMPLATE)
                    restored_header[ESEQ_ORDER_KEY_START:ESEQ_TITLE_END + 1] = header_hint.slice_27_77
                    restored_meter = _eseq_header_time_signature(restored_header)
            early_signatures = {
                tick: (int(numerator), int(denominator_power))
                for tick, numerator, denominator_power in time_signature_events
                if tick < first_stream_tick
            }
            changed_ticks = set()
            previous_meter = restored_meter
            for tick, meter in early_signatures.items():
                if meter != previous_meter:
                    changed_ticks.add(tick)
                previous_meter = meter
            if changed_ticks:
                # Actual changes during the prelude retain their source
                # ticks. Header-equivalent and generated early barlines may
                # be omitted to preserve the visible leading delay.
                marker_events = [
                    event for event in marker_events
                    if event[0] >= first_stream_tick or event[0] in changed_ticks
                ]
            else:
                shifted = {}
                for tick, numerator, denominator_power in marker_events:
                    shifted[max(first_stream_tick, tick)] = (numerator, denominator_power)
                marker_events = [(tick, *meter) for tick, meter in sorted(shifted.items())]
    combined_events = [(0, 0, b"\xF1\x00")]
    combined_events.extend(
        (tick, meter_orders.get(tick, _GENERATED_BARLINE_ORDER), b"\xF9" + bytes([numerator, denominator_power]))
        for tick, numerator, denominator_power in marker_events
    )

    for tick, mpqn in tempo_events:
        if mpqn <= 0:
            raise EseqConversionError("Invalid MIDI tempo in E-SEQ conversion.")
        factor = max(1, min(round(Fraction((60_000_000 // base_bpm) * 1000, mpqn)), ESEQ_DELAY15_MAX))
        if tick == 0 and factor == 1000:
            continue
        combined_events.append((tick, tempo_orders[tick], b"\xFB" + _encode_15(factor)))

    combined_events.extend(normalized_events)
    combined_events.sort(key=lambda item: (item[0], item[1]))
    playback_flags = analyze_eseq_playback_flags(raw for _tick, _order, raw in normalized_events)

    output_header_size = (
        CLAVINOVA_MDA_HEADER_SIZE if container_variant == ESEQ_CONTAINER_CLAVINOVA_MDA else ESEQ_HEADER_SIZE
    )
    if (
        container_variant == ESEQ_CONTAINER_DISKLAVIER
        and header_hint is not None
        and header_hint.prefix_00_stream is not None
        and _is_q11_eseq(header_hint.prefix_00_stream)
    ):
        output_header_size = max(Q11_EVENT_STREAM_START, len(header_hint.prefix_00_stream))
    stream = _build_eseq_stream(
        combined_events, last_tick, timing_hint,
        header_size=output_header_size,
        pad_output=container_variant != ESEQ_CONTAINER_CLAVINOVA_MDA,
    )
    end_tick = max(last_tick, combined_events[-1][0])
    if normalized_events:
        real_event_ticks = [tick for tick, _, _ in normalized_events]
        note_ticks = [tick for tick, _, raw in normalized_events if _is_note_on_event(raw)]
        delay_before_ticks = min(note_ticks) if note_ticks else min(real_event_ticks)
        delay_after_ticks = max(0, end_tick - max(real_event_ticks))
    else:
        delay_before_ticks = 0
        delay_after_ticks = 0

    if (
        container_variant == ESEQ_CONTAINER_DISKLAVIER
        and header_hint is not None
        and header_hint.prefix_00_stream is not None
        and _is_q11_eseq(header_hint.prefix_00_stream)
    ):
        prefix = bytearray(header_hint.prefix_00_stream)
        if len(prefix) < Q11_EVENT_STREAM_START:
            prefix.extend(b"\x00" * (Q11_EVENT_STREAM_START - len(prefix)))
        used_length = len(prefix) + len(stream)
        if used_length > 0xFFFFFFFF:
            raise EseqConversionError("E-SEQ output is too large for the Yamaha E-SEQ file format.")
        prefix[3:7] = used_length.to_bytes(4, "little")
        if len(prefix) >= 0x23:
            prefix[0x1F:0x23] = used_length.to_bytes(4, "little")
        # The original byte, including Yamaha's zero/default sentinel, is
        # still the base used to encode the FB ratios above.
        if _should_write_header_title(
            prefix[ESEQ_TITLE_START:ESEQ_TITLE_END + 1],
            merged_events,
            timing_hint,
            title_override,
        ):
            prefix[ESEQ_TITLE_START:ESEQ_TITLE_END + 1] = _encode_title_bytes(title)
        return _pad_eseq_output(bytes(prefix) + bytes(stream))

    if container_variant == ESEQ_CONTAINER_CLAVINOVA_MDA:
        header = _finalize_clavinova_mda_header(bytes(stream), base_bpm, filename_hint)
        return bytes(header) + bytes(stream)

    header = bytearray(_finalize_eseq_header(
        bytes(stream),
        base_bpm,
        title,
        filename_hint,
        marker_events,
        end_tick,
        delay_before_ticks,
        delay_after_ticks,
        playback_flags,
    ))
    if header_hint is not None and header_hint.slice_27_77 is not None:
        header[ESEQ_ORDER_KEY_START:ESEQ_TITLE_END + 1] = header_hint.slice_27_77
        header[0x27:0x32] = _sanitize_ascii_filename_key(filename_hint)
        header_title_start = ESEQ_TITLE_START - ESEQ_ORDER_KEY_START
        if _should_write_header_title(
            header_hint.slice_27_77[header_title_start:],
            merged_events,
            timing_hint,
            title_override,
        ):
            header[ESEQ_TITLE_START:ESEQ_TITLE_END + 1] = _encode_title_bytes(title)
        # An explicit routing override changes the source representation.
        # Enable its proven pedal flag, while retaining all existing nonzero
        # flag values and unrelated/opaque imported metadata.
        if controllers and playback_flags.has_half_pedal and not header[0x51]:
            header[0x51] = 1
        # Older archival MIDI lacks the measured source mask. Its header
        # mask is the only available record of the original routing.
        original_mask = header_hint.source_note_mask
        if original_mask is None:
            original_mask = int.from_bytes(header[0x54:0x56], "little")
        if original_mask != playback_flags.note_channel_mask:
            header[0x54:0x56] = playback_flags.note_channel_mask.to_bytes(2, "little")
    return _pad_eseq_output(bytes(header) + bytes(stream))


def _write_destination_bytes(dest_path, payload):
    dest_path = os.path.realpath(os.fsdecode(dest_path))
    destination_key = os.path.normcase(dest_path)
    with _DESTINATION_WRITE_LOCKS_GUARD:
        destination_lock = _DESTINATION_WRITE_LOCKS.get(destination_key)
        if destination_lock is None:
            destination_lock = threading.Lock()
            _DESTINATION_WRITE_LOCKS[destination_key] = destination_lock
    # Keep a strong reference while waiting and writing. Unused destination
    # locks disappear from the weak registry after the last writer finishes.
    with destination_lock:
        atomic_write_bytes(dest_path, payload)


def convert_eseq_file_to_midi_path(
    source_path,
    dest_path,
    *,
    filename="",
    title_override=None,
    cc7_policy=DEFAULT_ESEQ_TO_MIDI_CC7_POLICY,
    midi_metadata_policy=DEFAULT_MIDI_METADATA_POLICY,
    include_conversion_text=True,
):
    """Convert using the source basename, or its logical name when staged."""
    with open(source_path, "rb") as handle:
        eseq_bytes = handle.read()
    payload = convert_eseq_bytes_to_midi_bytes(
        eseq_bytes,
        filename=filename or os.fsdecode(os.path.basename(source_path)),
        title_override=title_override,
        cc7_policy=cc7_policy,
        midi_metadata_policy=midi_metadata_policy,
        include_conversion_text=include_conversion_text,
    )
    _write_destination_bytes(dest_path, payload)


def convert_midi_file_to_eseq_path(
    source_path,
    dest_path,
    *,
    title_override=None,
    filename_hint="",
    cc7_policy=DEFAULT_CC7_POLICY,
    container_variant=None,
    timing_policy=ESEQ_TIMING_POLICY_AUTO,
    pedal_policy=ESEQ_PEDAL_POLICY_AUTO,
):
    with open(source_path, "rb") as handle:
        midi_bytes = handle.read()
    resolved_variant = container_variant
    if resolved_variant is None:
        hint = filename_hint or dest_path
        resolved_variant = (
            ESEQ_CONTAINER_CLAVINOVA_MDA
            if os.path.splitext(hint)[1].lower() == ".mda"
            else ESEQ_CONTAINER_DISKLAVIER
        )
    payload = convert_midi_bytes_to_eseq_bytes(
        midi_bytes,
        title_override=title_override,
        filename_hint=filename_hint or os.path.basename(dest_path),
        cc7_policy=cc7_policy,
        container_variant=resolved_variant,
        timing_policy=timing_policy,
        pedal_policy=pedal_policy,
    )
    _write_destination_bytes(dest_path, payload)
