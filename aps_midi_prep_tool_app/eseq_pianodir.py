import os
import re
from dataclasses import dataclass, field

from .eseq_converter import is_clavinova_mda_eseq_bytes
from .helpers.atomic_file import atomic_write_bytes


PIANODIR_FILENAME = "PIANODIR.FIL"
MUSICDIR_FILENAME = "MUSIC.DIR"
PIANODIR_ROW_PATH = ":PIANODIR:"
PIANODIR_TARGET_FILE_SIZE = 6 * 1024
PIANODIR_MAX_TRACKS = 60
PIANODIR_HEADER = b"\xFE\x00\x00\x00\x14\x00\x00PIANODIR\x00"
PIANODIR_DISK_METADATA_OFFSET = 0x12D0
PIANODIR_DISK_METADATA_SIZE = 0x40
PIANODIR_TOTAL_DURATION_OFFSET = PIANODIR_DISK_METADATA_OFFSET + 0x40
PIANODIR_SECONDARY_AGGREGATE_OFFSET = PIANODIR_DISK_METADATA_OFFSET + 0x44
PIANODIR_COUNT_OFFSET = PIANODIR_DISK_METADATA_OFFSET + 0x46
PIANODIR_TRACK_SIZE = 0x50
PIANODIR_TRACK_DURATION_OFFSET = 0x10
PIANODIR_TRACK_DELAY_BEFORE_OFFSET = 0x14
PIANODIR_TRACK_SECONDARY_WORD_OFFSET = 0x16
PIANODIR_TRACK_DELAY_AFTER_OFFSET = 0x18
PIANODIR_TRACK_WRITE_PROTECT_OFFSET = 0x28
PIANODIR_TRACK_TYPE_OFFSET = 0x29
ESEQ_ORDER_KEY_OFFSET = 0x27
ESEQ_ORDER_KEY_SIZE = 12
ESEQ_ORDER_KEY_END = ESEQ_ORDER_KEY_OFFSET + ESEQ_ORDER_KEY_SIZE
PIANODIR_TRACK_SOURCE_START = ESEQ_ORDER_KEY_OFFSET
PIANODIR_TRACK_SOURCE_END = PIANODIR_TRACK_SOURCE_START + PIANODIR_TRACK_SIZE
ESEQ_WRITE_PROTECT_OFFSET = PIANODIR_TRACK_SOURCE_START + PIANODIR_TRACK_WRITE_PROTECT_OFFSET
ESEQ_ARRANGEMENT_TYPE_OFFSET = PIANODIR_TRACK_SOURCE_START + PIANODIR_TRACK_TYPE_OFFSET
ESEQ_SIGNATURE = b"COM-ESEQ"
Q11_SIGNATURE = b"Q11V1.00"
CLAVINOVA_MDA_RECORD_SOURCE_START = 0x27
CLAVINOVA_MDA_RECORD_SOURCE_END = 0x57
CLAVINOVA_MUSICDIR_HEADER_SIZE = 0xA0
CLAVINOVA_MUSICDIR_RECORD_SIZE = 0x30
CLAVINOVA_MUSICDIR_MAX_TRACKS = 64
ESEQ_VARIANT_DISKLAVIER = "disklavier"
ESEQ_VARIANT_CLAVINOVA = "clavinova"
ESEQ_ARRANGEMENT_TYPE_LABELS = {
    0: "Solo",
    1: "L-R Split",
    2: "Ensemble",
    3: "Unknown",
}
PIANODIR_CATALOG_AND_TITLE_RE = re.compile(
    r"""
    ^\s*
    (?P<catalog>
        (?=.*\d)
        [A-Z0-9][A-Z0-9 \-]{1,15}?
    )
    (?P<separator>\s{2,}|\s(?=[A-Z][A-Z]))
    (?P<title>.+?)
    \s*$
    """,
    re.VERBOSE,
)


@dataclass(frozen=True)
class PianodirTrackEntry:
    image_path: str
    local_path: str
    title: str
    short_name_bytes: bytes = b""
    catalog_title_bytes: bytes | None = None


@dataclass(frozen=True)
class PianodirMetadata:
    catalog_number: str = ""
    disk_title: str = ""
    raw_label_bytes: bytes = field(default=b"", repr=False, compare=False)


def is_pianodir_path(path):
    return os.path.basename(path).upper() == PIANODIR_FILENAME


def is_musicdir_path(path):
    return os.path.basename(path).upper() == MUSICDIR_FILENAME


def is_eseq_directory_path(path):
    return is_pianodir_path(path) or is_musicdir_path(path)


def is_eseq_filename(path):
    filename = os.path.basename(path)
    stem, ext = os.path.splitext(filename)
    return bool(stem) and ext.lower() in {"", ".fil", ".mda"}


def is_eseq_bytes(data):
    return (
        (len(data) >= PIANODIR_TRACK_SOURCE_END and data[7:15] == ESEQ_SIGNATURE)
        or is_clavinova_mda_eseq_bytes(data)
    )


def is_q11_eseq_bytes(data):
    return len(data) >= PIANODIR_TRACK_SOURCE_END and data[7:15] == ESEQ_SIGNATURE and data[0x0F:0x17] == Q11_SIGNATURE


def is_clavinova_mda_bytes(data, filename=""):
    return is_clavinova_mda_eseq_bytes(data, filename=filename)


def is_clavinova_mda_file(path):
    try:
        with open(path, "rb") as handle:
            return is_clavinova_mda_bytes(handle.read(0x80), filename=os.path.basename(path))
    except OSError:
        return False


def eseq_arrangement_type_label(code):
    return ESEQ_ARRANGEMENT_TYPE_LABELS.get(int(code) & 0x03, "Unknown")


def extract_eseq_arrangement_type_code_from_bytes(data):
    if is_clavinova_mda_bytes(data):
        return 0
    if is_q11_eseq_bytes(data):
        return 2
    if not is_eseq_bytes(data):
        raise ValueError("File is not a valid E-SEQ file.")
    if len(data) <= ESEQ_ARRANGEMENT_TYPE_OFFSET:
        raise ValueError("File is too small to contain E-SEQ arrangement type metadata.")
    return data[ESEQ_ARRANGEMENT_TYPE_OFFSET] & 0x03


def extract_eseq_arrangement_type_label_from_bytes(data):
    return eseq_arrangement_type_label(extract_eseq_arrangement_type_code_from_bytes(data))


def read_eseq_arrangement_type_label_from_file(path):
    with open(path, "rb") as handle:
        return extract_eseq_arrangement_type_label_from_bytes(handle.read())


def extract_eseq_write_protect_from_bytes(data):
    if is_clavinova_mda_bytes(data):
        return None
    if is_q11_eseq_bytes(data):
        return None
    if not is_eseq_bytes(data):
        raise ValueError("File is not a valid E-SEQ file.")
    if len(data) <= ESEQ_WRITE_PROTECT_OFFSET:
        raise ValueError("File is too small to contain E-SEQ write-protect metadata.")
    return bool(data[ESEQ_WRITE_PROTECT_OFFSET] & 0x80)


def read_eseq_write_protect_from_file(path):
    with open(path, "rb") as handle:
        return extract_eseq_write_protect_from_bytes(handle.read())


def eseq_type_display_label(file_kind, arrangement_type_label):
    file_kind = (file_kind or "FIL").strip() or "FIL"
    arrangement_type_label = (arrangement_type_label or "").strip()
    if not arrangement_type_label:
        return file_kind
    return f"{file_kind} ({arrangement_type_label})"


def pianodir_is_populated(size_bytes):
    return int(size_bytes or 0) > len(PIANODIR_HEADER)


def musicdir_is_populated(size_bytes):
    return int(size_bytes or 0) > CLAVINOVA_MUSICDIR_HEADER_SIZE


def _ascii_text(value):
    return (value or "").encode("ascii", errors="replace").decode("ascii", errors="replace")


def _normalize_catalog_number(catalog_text):
    clean_text = _ascii_text(catalog_text).replace("\x00", "").strip()
    if not clean_text:
        return ""

    yamaha_match = re.fullmatch(
        r"(?P<prefix>[A-Z]{3})[\s-]*(?P<number>\d{4})",
        clean_text,
        flags=re.IGNORECASE,
    )
    if yamaha_match:
        return f"{yamaha_match.group('prefix').upper()}-{yamaha_match.group('number')}"

    clean_text = re.sub(r"\s*-\s*", "-", clean_text)
    clean_text = re.sub(r"\s+", "-", clean_text)
    match = re.fullmatch(
        r"(?P<prefix>[A-Z]{2,5})[\s-]*(?P<number>\d{3,6})(?P<suffix>[A-Z]?)",
        clean_text,
        flags=re.IGNORECASE,
    )
    if match:
        return f"{match.group('prefix').upper()}-{match.group('number')}{match.group('suffix').upper()}"
    return clean_text


def normalize_pianodir_catalog_number(catalog_text):
    return _normalize_catalog_number(catalog_text)


def derive_catalog_number_from_image_filename(path):
    stem = os.path.splitext(os.path.basename(str(path or "")))[0]
    stem = _ascii_text(stem).strip()
    if not stem:
        return ""

    match = re.match(
        r"^\s*(?P<catalog>[A-Z]{2,5}[\s_-]*\d{3,6}[A-Z]?)(?:$|[\s._-]+)",
        stem,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    return _normalize_catalog_number(match.group("catalog").replace("_", ""))


def _decode_disk_label(data):
    block = bytes(data or b"")[PIANODIR_DISK_METADATA_OFFSET:PIANODIR_DISK_METADATA_OFFSET + PIANODIR_DISK_METADATA_SIZE]
    if not block:
        return ""
    return block.split(b"\x00", 1)[0].decode("ascii", errors="replace").rstrip()


def _split_disk_label(label_text, raw_label_bytes=b""):
    clean_text = _ascii_text(label_text).replace("\x00", "").rstrip()
    if not clean_text.strip():
        return PianodirMetadata(raw_label_bytes=raw_label_bytes)

    match = PIANODIR_CATALOG_AND_TITLE_RE.match(clean_text)
    if match:
        catalog_text = _normalize_catalog_number(match.group("catalog"))
        title_text = match.group("title").strip()
        suffix_match = re.match(r"^(?P<token>[A-Z0-9]{1,4})\s{2,}(?P<rest>.+)$", title_text)
        if catalog_text.endswith("-") and suffix_match:
            catalog_text = _normalize_catalog_number(f"{catalog_text}{suffix_match.group('token')}")
            title_text = suffix_match.group("rest").strip()
        return PianodirMetadata(
            catalog_number=catalog_text,
            disk_title=title_text,
            raw_label_bytes=raw_label_bytes,
        )

    fallback_match = re.match(r"^\s*(?P<catalog>(?=.*\d).{1,16}?)\s{2,}(?P<title>.+?)\s*$", clean_text)
    if fallback_match:
        return PianodirMetadata(
            catalog_number=_normalize_catalog_number(fallback_match.group("catalog")),
            disk_title=fallback_match.group("title").strip(),
            raw_label_bytes=raw_label_bytes,
        )

    return PianodirMetadata(disk_title=clean_text.strip(), raw_label_bytes=raw_label_bytes)


def parse_pianodir_metadata(data):
    raw_label = bytes(data or b"")[
        PIANODIR_DISK_METADATA_OFFSET:PIANODIR_DISK_METADATA_OFFSET + PIANODIR_DISK_METADATA_SIZE
    ]
    return _split_disk_label(_decode_disk_label(data), raw_label)


def read_pianodir_metadata_from_file(path):
    with open(path, "rb") as handle:
        return parse_pianodir_metadata(handle.read())


def build_pianodir_metadata_bytes(metadata=None, *, catalog_number="", disk_title=""):
    if metadata is not None:
        if (
            not catalog_number
            and not disk_title
            and getattr(metadata, "raw_label_bytes", b"")
        ):
            raw_text = (
                bytes(metadata.raw_label_bytes)[:PIANODIR_DISK_METADATA_SIZE]
                .split(b"\x00", 1)[0]
                .decode("ascii", errors="replace")
                .rstrip()
            )
            parsed_raw = _split_disk_label(raw_text)
            if re.fullmatch(r"[A-Z]{3}-\d{4}", parsed_raw.catalog_number or ""):
                catalog_number = parsed_raw.catalog_number
                disk_title = parsed_raw.disk_title
            else:
                return bytes(metadata.raw_label_bytes)[:PIANODIR_DISK_METADATA_SIZE].ljust(
                    PIANODIR_DISK_METADATA_SIZE,
                    b"\x00",
                )
        else:
            catalog_number = metadata.catalog_number
            disk_title = metadata.disk_title

    catalog_text = _normalize_catalog_number(catalog_number)
    title_text = _ascii_text(disk_title).strip()

    if catalog_text and title_text:
        combined = f"{catalog_text:<16}{title_text}"
        if len(combined.encode("ascii", errors="replace")) > PIANODIR_DISK_METADATA_SIZE:
            combined = f"{catalog_text} {title_text}"
    else:
        combined = catalog_text or title_text

    encoded = combined.encode("ascii", errors="replace")[:PIANODIR_DISK_METADATA_SIZE]
    return encoded.ljust(PIANODIR_DISK_METADATA_SIZE, b"\x00")


def _insert_padded_ascii(byte_string, insert_string, start_index, end_index):
    insert_length = end_index - start_index + 1
    encoded = (insert_string or "").encode("ascii", errors="replace")[:insert_length]
    padded = encoded.ljust(insert_length, b" ")
    return byte_string[:start_index] + padded + byte_string[end_index + 1:]


def build_eseq_order_key_from_path(path, *, sort_last=False):
    filename = os.path.basename(path or "")
    stem, ext = os.path.splitext(filename)
    ext = ext.lstrip(".")
    stem = "".join(
        ch.upper() if ch.isascii() and ch.isprintable() else "_"
        for ch in stem
    )
    ext = "".join(
        ch.upper() if ch.isascii() and ch.isprintable() else "_"
        for ch in ext
    )
    if sort_last:
        stem = ("~" + stem)[:8]
    stem_bytes = stem.encode("ascii", errors="replace")[:8].ljust(8, b" ")
    ext_bytes = ext.encode("ascii", errors="replace")[:3].ljust(3, b" ")
    return stem_bytes + ext_bytes + b"\x00"


def _encode_dos83_component(text, length):
    encoded = bytearray()
    for ch in text:
        if ch.isascii() and not ch.isprintable():
            encoded.extend(b"_")
            continue
        try:
            encoded.extend(ch.encode("cp850"))
        except UnicodeEncodeError:
            encoded.extend(b"_")
    return bytes(encoded[:length]).ljust(length, b" ")


def dos_filename_key(name):
    """Fold ASCII case only: Unicode expansions are not DOS filename identity."""
    return str(name).translate(str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"))


def build_dos83_name_bytes(path, *, uppercase=False):
    filename = os.path.basename(path or "")
    stem, ext = os.path.splitext(filename)
    ext = ext.lstrip(".")
    if uppercase:
        stem = dos_filename_key(stem)
        ext = dos_filename_key(ext)
    # Match the lossless OEM names used by the FAT reader and mtools; replacing
    # high bytes with underscores would make the catalog refer to missing songs.
    stem_bytes = _encode_dos83_component(stem, 8)
    ext_bytes = _encode_dos83_component(ext, 3)
    return stem_bytes + ext_bytes


def decode_dos83_name(raw_name):
    raw_name = bytes(raw_name or b"")[:11].ljust(11, b" ")
    stem = raw_name[:8].rstrip(b" \x00").decode("cp850")
    ext = raw_name[8:11].rstrip(b" \x00").decode("cp850")
    if stem and ext:
        return f"{stem}.{ext}"
    return stem or ext


def normalize_eseq_order_key(order_key):
    if order_key is None:
        return b""
    if isinstance(order_key, str):
        order_key = order_key.encode("ascii", errors="replace")
    else:
        order_key = bytes(order_key)
    return order_key[:ESEQ_ORDER_KEY_SIZE].ljust(ESEQ_ORDER_KEY_SIZE, b"\x00")


def extract_eseq_order_key_from_bytes(data):
    if is_clavinova_mda_bytes(data):
        return normalize_eseq_order_key(data[CLAVINOVA_MDA_RECORD_SOURCE_START:CLAVINOVA_MDA_RECORD_SOURCE_START + 11] + b"\x00")
    if len(data) < ESEQ_ORDER_KEY_END:
        raise ValueError("File is too small to contain an E-SEQ order key.")
    return normalize_eseq_order_key(data[ESEQ_ORDER_KEY_OFFSET:ESEQ_ORDER_KEY_END])


def read_eseq_order_key_from_file(path):
    with open(path, "rb") as handle:
        return extract_eseq_order_key_from_bytes(handle.read())


def update_eseq_order_key_to_path(source_path, order_key, dest_path):
    try:
        with open(source_path, "rb") as handle:
            data = bytearray(handle.read())
        if is_clavinova_mda_bytes(data, filename=os.path.basename(source_path)):
            data[CLAVINOVA_MDA_RECORD_SOURCE_START:CLAVINOVA_MDA_RECORD_SOURCE_START + 11] = normalize_eseq_order_key(order_key)[:11]
            atomic_write_bytes(dest_path, bytes(data))
            return None
        if len(data) < ESEQ_ORDER_KEY_END:
            raise ValueError("File is too small to contain an E-SEQ order key.")
        data[ESEQ_ORDER_KEY_OFFSET:ESEQ_ORDER_KEY_END] = normalize_eseq_order_key(order_key)
        # Changing the filename/order key does not change musical timing.
        # Keep every unrelated source-header byte for subsequent catalog use.
        atomic_write_bytes(dest_path, bytes(data))
        return None
    except Exception as exc:
        return f"Error updating {os.path.basename(source_path)}: {exc}"


def update_eseq_order_key(path, order_key):
    return update_eseq_order_key_to_path(path, order_key, path)


def _build_track_entry(track_entry):
    with open(track_entry.local_path, "rb") as handle:
        data = handle.read()

    if not is_eseq_bytes(data):
        raise ValueError(f"{os.path.basename(track_entry.image_path)} is not a valid E-SEQ file.")
    if is_clavinova_mda_bytes(data, filename=track_entry.image_path):
        raise ValueError(
            f"{os.path.basename(track_entry.image_path)} is a Clavinova MDA file; "
            "build MUSIC.DIR instead of PIANODIR.FIL."
        )

    short_name = getattr(track_entry, "short_name_bytes", b"") or build_dos83_name_bytes(track_entry.image_path)
    if is_q11_eseq_bytes(data):
        track = bytearray(PIANODIR_TRACK_SIZE)
        track[0x00:0x0B] = short_name
        track[0x0B] = 0x00
        track[0x0C] = data[0x24]
        track[0x1C:0x20] = bytes.fromhex("02 00 00 00")
        track[0x20:0x24] = bytes.fromhex("10 7F 00 00")
        track[0x24:0x28] = bytes.fromhex("41 01 00 00")
        track[0x28:0x2C] = bytes.fromhex("00 02 00 00")
        track[0x30:0x50] = data[0x57:0x77]
    else:
        track = bytearray(data[PIANODIR_TRACK_SOURCE_START:PIANODIR_TRACK_SOURCE_END])
        if len(track) != PIANODIR_TRACK_SIZE:
            raise ValueError(f"{os.path.basename(track_entry.image_path)} is too small to build a PIANODIR entry.")
        track[0x00:0x0B] = short_name
    # A catalog title may differ from the embedded song title. Carry an
    # existing catalog's field without rewriting the song or its other fields.
    catalog_title_bytes = getattr(track_entry, "catalog_title_bytes", None)
    if catalog_title_bytes is not None:
        title_bytes = bytes(catalog_title_bytes)
        if len(title_bytes) > 32:
            raise ValueError("A PIANODIR title field must be at most 32 bytes.")
        track[0x30:0x50] = title_bytes.ljust(32, b" ")
    return bytes(track)


def build_pianodir_bytes(track_entries, metadata=None, *, catalog_number="", disk_title=""):
    track_entries = list(track_entries)
    if len(track_entries) > PIANODIR_MAX_TRACKS:
        raise ValueError(f"Yamaha E-SEQ supports at most {PIANODIR_MAX_TRACKS} files per set.")

    records = [_build_track_entry(track_entry) for track_entry in track_entries]
    metadata_block = build_pianodir_metadata_bytes(
        metadata,
        catalog_number=catalog_number,
        disk_title=disk_title,
    )
    return _assemble_pianodir_records(records, metadata_block)


def _assemble_pianodir_records(records, metadata_block):
    output = bytearray(PIANODIR_TARGET_FILE_SIZE)
    output[0:len(PIANODIR_HEADER)] = PIANODIR_HEADER
    total_duration = 0
    secondary_aggregate = 0

    for slot, track_bytes in enumerate(records):
        offset = len(PIANODIR_HEADER) + slot * PIANODIR_TRACK_SIZE
        output[offset:offset + PIANODIR_TRACK_SIZE] = track_bytes
        total_duration = (
            total_duration
            + int.from_bytes(
                track_bytes[PIANODIR_TRACK_DURATION_OFFSET:PIANODIR_TRACK_DURATION_OFFSET + 4],
                "little",
            )
        ) & 0xFFFFFFFF
        secondary_aggregate += int.from_bytes(
            track_bytes[
                PIANODIR_TRACK_SECONDARY_WORD_OFFSET:PIANODIR_TRACK_SECONDARY_WORD_OFFSET + 2
            ],
            "little",
        )

    output[
        PIANODIR_DISK_METADATA_OFFSET:PIANODIR_DISK_METADATA_OFFSET + PIANODIR_DISK_METADATA_SIZE
    ] = metadata_block
    output[PIANODIR_TOTAL_DURATION_OFFSET:PIANODIR_TOTAL_DURATION_OFFSET + 4] = total_duration.to_bytes(4, "little")
    output[PIANODIR_SECONDARY_AGGREGATE_OFFSET:PIANODIR_SECONDARY_AGGREGATE_OFFSET + 2] = min(
        secondary_aggregate,
        0xFFFF,
    ).to_bytes(2, "little")
    output[PIANODIR_COUNT_OFFSET:PIANODIR_COUNT_OFFSET + 2] = (len(records) + 1).to_bytes(2, "little")
    return bytes(output)


def clavinova_music_order_key(slot):
    slot = max(1, min(int(slot or 1), 99999999))
    return normalize_eseq_order_key(f"{slot:08d}MDA".encode("ascii") + b"\x00")


def parse_music_dir(data):
    data = bytes(data or b"")
    if len(data) < CLAVINOVA_MUSICDIR_HEADER_SIZE:
        raise ValueError("MUSIC.DIR is too small.")
    if data[0:3] != b"\xFE\x00\x00" or data[7:15] != b"MUSICDIR":
        raise ValueError("File is not a Clavinova MUSIC.DIR.")

    used_len = int.from_bytes(data[3:7], "little")
    if not (CLAVINOVA_MUSICDIR_HEADER_SIZE <= used_len <= len(data)):
        used_len = len(data)

    logical_slots = data[0x51]
    record_count = max(0, (used_len - CLAVINOVA_MUSICDIR_HEADER_SIZE) // CLAVINOVA_MUSICDIR_RECORD_SIZE)
    records = [
        data[
            CLAVINOVA_MUSICDIR_HEADER_SIZE + index * CLAVINOVA_MUSICDIR_RECORD_SIZE:
            CLAVINOVA_MUSICDIR_HEADER_SIZE + (index + 1) * CLAVINOVA_MUSICDIR_RECORD_SIZE
        ]
        for index in range(record_count)
    ]

    songs = []
    for slot in range(min(logical_slots, CLAVINOVA_MUSICDIR_MAX_TRACKS)):
        rec_index = data[0x60 + slot]
        if rec_index == 0xFF:
            continue
        if rec_index >= len(records):
            songs.append(
                {
                    "slot": slot + 1,
                    "record_index": rec_index,
                    "filename": "",
                    "warning": "record index out of range",
                }
            )
            continue
        record = records[rec_index]
        songs.append(
            {
                "slot": slot + 1,
                "record_index": rec_index,
                "filename": decode_dos83_name(record[0:11]),
                "raw_record": record,
            }
        )
    return songs


def music_dir_order_keys(data):
    order_keys = {}
    try:
        songs = parse_music_dir(data)
    except Exception:
        return order_keys
    for song in songs:
        filename = dos_filename_key(song.get("filename") or "")
        if filename:
            order_keys[filename] = clavinova_music_order_key(song.get("slot", 1))
    return order_keys


def read_music_dir_order_keys_from_file(path):
    with open(path, "rb") as handle:
        return music_dir_order_keys(handle.read())


def _build_musicdir_record(track_entry):
    with open(track_entry.local_path, "rb") as handle:
        data = handle.read()
    if not is_clavinova_mda_bytes(data, filename=track_entry.image_path):
        raise ValueError(f"{os.path.basename(track_entry.image_path)} is not a valid Clavinova MDA file.")
    record = bytearray(data[CLAVINOVA_MDA_RECORD_SOURCE_START:CLAVINOVA_MDA_RECORD_SOURCE_END])
    if len(record) != CLAVINOVA_MUSICDIR_RECORD_SIZE:
        raise ValueError(f"{os.path.basename(track_entry.image_path)} is too small to build a MUSIC.DIR entry.")
    record[0:11] = (getattr(track_entry, "short_name_bytes", b"")
                    or build_dos83_name_bytes(track_entry.image_path, uppercase=True))
    return bytes(record)


def build_music_dir_bytes(track_entries):
    track_entries = list(track_entries)
    if len(track_entries) > CLAVINOVA_MUSICDIR_MAX_TRACKS:
        raise ValueError(f"Clavinova E-SEQ supports at most {CLAVINOVA_MUSICDIR_MAX_TRACKS} files per set.")

    return _assemble_musicdir_records([_build_musicdir_record(entry) for entry in track_entries])


def _assemble_musicdir_records(records, header=None):
    used_len = CLAVINOVA_MUSICDIR_HEADER_SIZE + len(records) * CLAVINOVA_MUSICDIR_RECORD_SIZE
    output = bytearray(used_len)
    if header is not None:
        output[:CLAVINOVA_MUSICDIR_HEADER_SIZE] = header
    else:
        output[0:3] = b"\xFE\x00\x00"
        output[7:15] = b"MUSICDIR"
        output[0x50] = 0x0B
    output[3:7] = used_len.to_bytes(4, "little")
    output[0x51] = len(records)
    output[0x60:0xA0] = b"\xFF" * CLAVINOVA_MUSICDIR_MAX_TRACKS

    for slot, record in enumerate(records):
        output[0x60 + slot] = slot
        offset = CLAVINOVA_MUSICDIR_HEADER_SIZE + slot * CLAVINOVA_MUSICDIR_RECORD_SIZE
        output[offset:offset + CLAVINOVA_MUSICDIR_RECORD_SIZE] = record

    return bytes(output)


def _pianodir_subset_template(data):
    if not data.startswith(PIANODIR_HEADER):
        raise ValueError("File is not a valid PIANODIR.FIL.")
    if len(data) == len(PIANODIR_HEADER):
        return [], bytes(PIANODIR_DISK_METADATA_SIZE)
    if len(data) < PIANODIR_COUNT_OFFSET + 2:
        raise ValueError("PIANODIR.FIL is too small to contain its track count and disk metadata.")
    count = int.from_bytes(data[PIANODIR_COUNT_OFFSET:PIANODIR_COUNT_OFFSET + 2], "little") - 1
    if not 0 <= count <= PIANODIR_MAX_TRACKS:
        raise ValueError("PIANODIR.FIL has an invalid track count.")
    records = [
        data[len(PIANODIR_HEADER) + slot * PIANODIR_TRACK_SIZE:
             len(PIANODIR_HEADER) + (slot + 1) * PIANODIR_TRACK_SIZE]
        for slot in range(count)
    ]
    metadata = data[PIANODIR_DISK_METADATA_OFFSET:
                    PIANODIR_DISK_METADATA_OFFSET + PIANODIR_DISK_METADATA_SIZE]
    return records, metadata


def _musicdir_subset_template(data):
    if (len(data) < CLAVINOVA_MUSICDIR_HEADER_SIZE
            or data[:3] != b"\xFE\x00\x00" or data[7:15] != b"MUSICDIR"):
        raise ValueError("File is not a valid Clavinova MUSIC.DIR.")
    used_len = int.from_bytes(data[3:7], "little")
    records_size = used_len - CLAVINOVA_MUSICDIR_HEADER_SIZE
    if (not CLAVINOVA_MUSICDIR_HEADER_SIZE <= used_len <= len(data)
            or records_size % CLAVINOVA_MUSICDIR_RECORD_SIZE):
        raise ValueError("MUSIC.DIR has an invalid used length.")
    count = records_size // CLAVINOVA_MUSICDIR_RECORD_SIZE
    slots = data[0x51]
    if count > CLAVINOVA_MUSICDIR_MAX_TRACKS or slots > CLAVINOVA_MUSICDIR_MAX_TRACKS:
        raise ValueError("MUSIC.DIR has an invalid track count.")
    records = []
    for slot in range(slots):
        index = data[0x60 + slot]
        if index == 0xFF:
            continue
        if index >= count:
            raise ValueError("MUSIC.DIR has a track index outside its records.")
        start = CLAVINOVA_MUSICDIR_HEADER_SIZE + index * CLAVINOVA_MUSICDIR_RECORD_SIZE
        records.append(data[start:start + CLAVINOVA_MUSICDIR_RECORD_SIZE])
    return records, data[:CLAVINOVA_MUSICDIR_HEADER_SIZE]


def _catalog_filename_key(raw_name):
    if len(raw_name) != 11 or not raw_name[:8].rstrip(b" \x00"):
        raise ValueError("E-SEQ directory has an invalid track filename.")
    filename = decode_dos83_name(raw_name)
    if any(character in filename for character in ("\x00", "/", "\\")):
        raise ValueError("E-SEQ directory has an invalid track filename.")
    return dos_filename_key(filename)


def eseq_directory_records(directory_name, payload):
    """Index validated native records in playback order, including MUSIC.DIR's slot map."""
    if is_pianodir_path(directory_name):
        records, _ = _pianodir_subset_template(payload)
    elif is_musicdir_path(directory_name):
        records, _ = _musicdir_subset_template(payload)
    else:
        raise ValueError(f"Unknown E-SEQ directory: {directory_name}")
    result = {}
    for record in records:
        key = _catalog_filename_key(record[:11])
        if key in result:
            raise ValueError(f"{directory_name} contains duplicate track filenames.")
        result[key] = record
    return result


def regular_directory_order(directory_name, records, source_names, output_names, *, retain_unlisted):
    """Apply the visible order to the selected slots and leave other songs in place."""
    names = [dos_filename_key(name) for name in output_names]
    if len(set(names)) != len(names) or any(
        _catalog_filename_key(build_dos83_name_bytes(name)) != name for name in names
    ):
        raise ValueError(f"{directory_name} needs distinct DOS 8.3 song filenames.")
    ordered = []
    if retain_unlisted:
        sources = {dos_filename_key(name) for name in source_names}
        selected = iter(names)
        for key in records:
            if key in sources:
                ordered.append(next(selected))
            else:
                if key in names:
                    raise ValueError(f"{directory_name} already lists another song named {key}.")
                ordered.append(key)
        ordered.extend(selected)
    else:
        ordered = names
    limit = CLAVINOVA_MUSICDIR_MAX_TRACKS if is_musicdir_path(directory_name) else PIANODIR_MAX_TRACKS
    if len(ordered) > limit:
        raise ValueError(f"{directory_name} supports at most {limit} files per set, including unlisted songs.")
    return ordered


def build_regular_eseq_directory(directory_name, entries, source_names, *, template=b"",
                                 retain_unlisted=False, metadata=None):
    """Bind each source record to its actual final name and check the serialized album."""
    clavinova = is_musicdir_path(directory_name)
    records = eseq_directory_records(directory_name, template) if template else {}
    order = regular_directory_order(
        directory_name, records, source_names, [entry.image_path for entry in entries],
        retain_unlisted=retain_unlisted,
    )
    output = dict(records)
    for source, entry in zip(source_names, entries, strict=True):
        original = records.get(dos_filename_key(source))
        record = _build_musicdir_record(entry) if clavinova else _build_track_entry(entry)
        if original is not None:
            # Keep native catalog fields independent of the header in the song.
            # Only the final filename and the selected title belong to this edit.
            if clavinova:
                record = record[:11] + original[11:]
            else:
                record = record[:11] + original[11:0x30] + record[0x30:]
        output[dos_filename_key(entry.image_path)] = record

    tracks = [output[key] for key in order]
    if template and tracks == list(records.values()) and metadata is None:
        return template
    if clavinova:
        header = template[:CLAVINOVA_MUSICDIR_HEADER_SIZE] if template else None
        payload = _assemble_musicdir_records(tracks, header)
    else:
        label = (_pianodir_subset_template(template)[1] if template and metadata is None
                 else build_pianodir_metadata_bytes(metadata))
        if template and tracks == list(records.values()) and len(template) >= PIANODIR_COUNT_OFFSET + 2:
            # Album-label edits leave the rest of the native disk directory intact.
            offset = PIANODIR_DISK_METADATA_OFFSET
            payload = template[:offset] + label + template[offset + len(label):]
        else:
            payload = _assemble_pianodir_records(tracks, label)
    if list(eseq_directory_records(directory_name, payload)) != order:
        raise ValueError(f"{directory_name} song references or order differ from the prepared songs.")
    return payload


def build_eseq_directory_subset(directory_name, template_bytes, track_entries):
    """Keep catalog metadata/order while limiting references to one image's songs.

    Supplied short names are the destination FAT names. Matching template records
    retain all other bytes; songs absent from the template use their staged file
    headers. Reject malformed templates rather than publishing a partial catalog.
    """
    data = bytes(template_bytes)
    track_entries = list(track_entries)
    if is_pianodir_path(directory_name):
        template_records, metadata = _pianodir_subset_template(data)
        max_tracks = PIANODIR_MAX_TRACKS
        build_record = _build_track_entry
        assemble = _assemble_pianodir_records
        uppercase = False
    elif is_musicdir_path(directory_name):
        template_records, metadata = _musicdir_subset_template(data)
        max_tracks = CLAVINOVA_MUSICDIR_MAX_TRACKS
        build_record = _build_musicdir_record
        assemble = _assemble_musicdir_records
        uppercase = True
    else:
        raise ValueError(f"Unknown E-SEQ directory: {directory_name}")
    if len(track_entries) > max_tracks:
        raise ValueError(f"{directory_name} supports at most {max_tracks} files per set.")

    template_keys = [_catalog_filename_key(record[:11]) for record in template_records]
    if len(set(template_keys)) != len(template_keys):
        raise ValueError(f"{directory_name} contains duplicate track filenames.")

    short_names = []
    actual_by_name = {}
    for index, entry in enumerate(track_entries):
        short_name = bytes(entry.short_name_bytes or build_dos83_name_bytes(entry.image_path, uppercase=uppercase))
        short_names.append(short_name)
        keys = {_catalog_filename_key(short_name), dos_filename_key(os.path.basename(entry.image_path))}
        for key in keys:
            if key in actual_by_name:
                raise ValueError(f"{directory_name} has ambiguous destination track filenames.")
            actual_by_name[key] = index

    records = []
    selected = set()
    for key, record in zip(template_keys, template_records):
        index = actual_by_name.get(key)
        if index is None:
            continue
        if index in selected:
            raise ValueError(f"{directory_name} contains multiple records for one destination track.")
        records.append(short_names[index] + record[11:])
        selected.add(index)
    for index, entry in enumerate(track_entries):
        if index not in selected:
            records.append(build_record(entry))
    return assemble(records, metadata)
