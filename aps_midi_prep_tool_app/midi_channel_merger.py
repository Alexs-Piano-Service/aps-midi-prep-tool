import os
import uuid

from .smf import parse_smf_layout
from .piano_overlap import resolve_note_overlaps
from .midi_type0_converter import (
    MIDI_ALL_SOUND_OFF_CONTROLLER,
    MIDI_BANK_SELECT_CONTROLLERS,
    MIDI_CHANNEL_MODE_CONTROLLERS,
    _build_raw_midi_track,
    _expand_channel_controller_resets,
    _expand_channel_note_terminations,
    _events_with_midi_ports,
    _merge_track_event_groups,
    _parse_track_events,
    _parse_vlq,
    _piano_program_initializations,
    _replace_event_raw,
    _replace_track_event_groups_from_merged,
)


PIANO_CHANNEL = 0
ACOUSTIC_GRAND_PROGRAM = 0
_CHANNEL_PREFIX_META_TYPE = 0x20


def _parse_smf_layout(midi_bytes):
    header, chunks, offset = parse_smf_layout(midi_bytes)
    return header.header_end, header.format_type, chunks, offset


def _remap_channel_prefix(raw):
    if len(raw) < 4 or raw[:2] != bytes([0xFF, _CHANNEL_PREFIX_META_TYPE]):
        return raw, False

    payload_length, payload_start = _parse_vlq(raw, 2, len(raw))
    payload_end = payload_start + payload_length
    if payload_length != 1 or payload_end != len(raw):
        return raw, False

    channel = raw[payload_start]
    if channel == PIANO_CHANNEL or channel > 0x0F:
        return raw, False
    return raw[:payload_start] + bytes([PIANO_CHANNEL]), True


def _merge_track_events(events):
    events, changed = _expand_channel_note_terminations(events)
    events, reset_changed = _expand_channel_controller_resets(events)
    changed = changed or reset_changed
    merged = []
    has_notes = False

    for event in events:
        raw = event[-1]
        remapped_meta, meta_changed = _remap_channel_prefix(raw)
        if meta_changed:
            merged.append(_replace_event_raw(event, remapped_meta))
            changed = True
            continue

        if not raw or not (0x80 <= raw[0] <= 0xEF):
            merged.append(event)
            continue

        message_type = raw[0] & 0xF0
        channel = raw[0] & 0x0F
        if message_type in (0x80, 0x90):
            has_notes = True

        if message_type == 0xB0 and raw[1] in (
            MIDI_BANK_SELECT_CONTROLLERS | MIDI_CHANNEL_MODE_CONTROLLERS
        ) - {MIDI_ALL_SOUND_OFF_CONTROLLER}:
            changed = True
            continue
        if message_type == 0xC0:
            changed = True
            continue

        remapped = bytes([message_type | PIANO_CHANNEL]) + raw[1:]
        merged.append(_replace_event_raw(event, remapped))
        changed = changed or channel != PIANO_CHANNEL

    return merged, changed, has_notes


def _acoustic_grand_program_event():
    return bytes([0xC0 | PIANO_CHANNEL, ACOUSTIC_GRAND_PROGRAM])


def _is_canonical_channel_merge(format_type, tracks):
    first_notes = {}
    program_events = {}

    for track_index, track in enumerate(tracks):
        for event, port in _events_with_midi_ports(track["original_events"]):
            abs_tick, order, raw = event
            destination = (track_index, port) if format_type == 2 else port
            event_order = (abs_tick, track_index, order)
            _remapped_meta, meta_changed = _remap_channel_prefix(raw)
            if meta_changed:
                return False
            if not raw or not (0x80 <= raw[0] <= 0xEF):
                continue

            message_type = raw[0] & 0xF0
            if (raw[0] & 0x0F) != PIANO_CHANNEL:
                return False
            if message_type in (0x80, 0x90):
                first_notes[destination] = min(
                    first_notes.get(destination, event_order), event_order,
                )
            if message_type == 0xB0 and raw[1] in (
                MIDI_BANK_SELECT_CONTROLLERS | MIDI_CHANNEL_MODE_CONTROLLERS
            ) - {MIDI_ALL_SOUND_OFF_CONTROLLER}:
                return False
            if message_type == 0xC0:
                if (destination in program_events or abs_tick != 0
                        or raw != _acoustic_grand_program_event()):
                    return False
                program_events[destination] = event_order

    return program_events.keys() == first_notes.keys() and all(
        program_events[destination] < first_note
        for destination, first_note in first_notes.items()
    )


def merge_midi_channels_to_channel0_bytes(midi_bytes, *, overlap_mode="off", overlap_handler=None):
    """Merge every MIDI channel into channel 0 without changing the SMF type."""
    header_end, format_type, chunks, trailing_start = _parse_smf_layout(midi_bytes)

    tracks = []
    for chunk in chunks:
        if chunk["id"] != b"MTrk":
            continue
        track_data = midi_bytes[chunk["data_start"]:chunk["data_end"]]
        events, end_tick = _parse_track_events(track_data)
        tracks.append(
            {
                "original_events": events,
                "events": events,
                "end_tick": end_tick,
                "changed": False,
            }
        )

    canonical = _is_canonical_channel_merge(format_type, tracks)
    if canonical and overlap_mode == "off" and overlap_handler is None:
        return midi_bytes, False

    if format_type == 2:
        groups = [(track["events"], (track["end_tick"], 0, b""), False) for track in tracks]
    else:
        end_tick = max((track["end_tick"] for track in tracks), default=0)
        groups = [(_merge_track_event_groups(tracks), (end_tick, 0, 0, b""), True)]
    timelines = resolve_note_overlaps(groups, overlap_mode, overlap_handler)
    # Channel routing can already be canonical while same-key overlaps remain
    # from an earlier merge-only operation. Honor a newly requested repair.
    if canonical and all(timeline == group[0] for timeline, group in zip(timelines, groups)):
        return midi_bytes, False

    if format_type == 2:
        # Type 2 tracks are independent sequences, each with its own channels.
        for track, timeline in zip(tracks, timelines):
            track["events"], track["changed"], _has_notes = _merge_track_events(
                timeline
            )
            track["events"].extend(_piano_program_initializations(track["events"]))
            track["changed"] |= track["events"] != track["original_events"]
    else:
        # Type 1 tracks share channel state. A controller track can terminate
        # notes on another track, so process the complete timeline together.
        merged, _changed, _has_notes = _merge_track_events(
            timelines[0]
        )
        merged.extend(_piano_program_initializations(merged))
        _replace_track_event_groups_from_merged(tracks, merged)
        for track in tracks:
            track["changed"] = (
                [(tick, raw) for tick, _, raw in track["events"]]
                != [(tick, raw) for tick, _, raw in track["original_events"]]
            )

    if not any(track["changed"] for track in tracks):
        return midi_bytes, False

    rebuilt = bytearray(midi_bytes[:header_end])
    track_index = 0
    for chunk in chunks:
        if chunk["id"] != b"MTrk":
            rebuilt.extend(midi_bytes[chunk["start"]:chunk["data_end"]])
            continue

        track = tracks[track_index]
        if track["changed"]:
            track_data = _build_raw_midi_track(
                track["events"],
                end_tick=track["end_tick"],
            )
            rebuilt.extend(b"MTrk")
            rebuilt.extend(len(track_data).to_bytes(4, "big"))
            rebuilt.extend(track_data)
        else:
            rebuilt.extend(midi_bytes[chunk["start"]:chunk["data_end"]])
        track_index += 1

    rebuilt.extend(midi_bytes[trailing_start:])
    rebuilt_bytes = bytes(rebuilt)
    if rebuilt_bytes == midi_bytes:
        return midi_bytes, False
    return rebuilt_bytes, True


def merge_midi_channels_to_channel0_path(source_path, dest_path, *, overlap_mode="off", overlap_handler=None):
    """Atomically write a channel-merged MIDI file and report whether it changed."""
    source_path = os.fspath(source_path)
    dest_path = os.fspath(dest_path)
    if not os.path.isfile(source_path):
        raise ValueError("File does not exist.")

    with open(source_path, "rb") as handle:
        midi_bytes = handle.read()

    merged_bytes, changed = merge_midi_channels_to_channel0_bytes(
        midi_bytes, overlap_mode=overlap_mode, overlap_handler=overlap_handler,
    )
    if not changed:
        return False

    suffix = f".aps_channel_merge_{uuid.uuid4().hex}.tmp"
    temp_path = dest_path + (suffix.encode() if isinstance(dest_path, bytes) else suffix)
    try:
        with open(temp_path, "wb") as handle:
            handle.write(merged_bytes)
        os.replace(temp_path, dest_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    return True
