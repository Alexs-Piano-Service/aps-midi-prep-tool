"""Check source SMF semantics before a playback library normalizes them."""

from .midi_type0_converter import (
    _midi_port_number, _parse_track_events, _parse_vlq, _tempo_from_raw_midi_event,
)
from .smf import parse_smf_layout


def require_complete_performance(messages, *, check_cancel=None):
    """Check the merged wire stream using the Disklavier decoder's note rules."""
    active = {}
    played = False
    for data in messages:
        if check_cancel is not None:
            check_cancel()
        kind, channel = data[0] >> 4, data[0] & 15
        if kind == 9 and data[2]:
            played = True
            key = channel, data[1]
            active[key] = active.get(key, 0) + 1
        elif kind in (8, 9):
            # A zero-velocity Note On releases one note. Redundant releases
            # (e.g. after All Notes Off) cannot cancel a future note.
            key = channel, data[1]
            if active.get(key, 0) > 1:
                active[key] -= 1
            else:
                active.pop(key, None)
        elif kind == 11 and data[1] in (120, 123, 124, 125, 126, 127):
            active = {key: count for key, count in active.items() if key[0] != channel}
    if not played:
        raise ValueError("The MIDI contains no played notes.")
    if active:
        raise ValueError("The MIDI ends with active notes.")


def mido_smf_bytes(payload, *, layout=None):
    """Present only declared tracks to Mido, leaving the source copy intact."""
    header, chunks, end = layout or parse_smf_layout(payload)
    if len(chunks) == header.track_count:
        return payload[:end]
    parts = [payload[:header.header_end]]
    parts.extend(payload[chunk["start"]:chunk["data_end"]] for chunk in chunks if chunk["id"] == b"MTrk")
    return b"".join(parts)


def validate_playback_smf(payload, *, check_cancel=None, require_complete_sysex=True):
    """Validate complete, timed wire messages and return a temporary SMF for Mido.

    Mido represents both SMF F0 starts and F7 continuation/escape packets as
    complete SysEx messages. It also accepts tempo zero and some malformed
    fixed-size metadata. Inspect the original packets before that information
    is lost, and before ticks are converted into elapsed time. Timed split
    SysEx and standalone F7 escapes need a packet-aware playback/export path;
    rejecting them leaves their original message boundaries and timing intact.
    Byte-for-byte standalone copies can retain those packets by setting
    require_complete_sysex=False, while still validating timing and metadata.
    """
    layout = parse_smf_layout(payload)
    _header, chunks, _end = layout
    for chunk in chunks:
        if chunk["id"] != b"MTrk":
            continue
        if check_cancel is not None:
            check_cancel()
        # Mido can read past End of Track, unlike the preservation-oriented
        # converter. Reject such trailers instead of leaving consumed events
        # outside this validation pass.
        events, _end_tick = _parse_track_events(
            payload[chunk["data_start"]:chunk["data_end"]], reject_trailing_data=True,
        )
        for _tick, _order, raw in events:
            if check_cancel is not None:
                check_cancel()
            if raw[:2] == b"\xff\x51" and _tempo_from_raw_midi_event(raw) is None:
                raise ValueError("Invalid MIDI tempo: expected exactly 3 bytes and a nonzero value.")
            if raw[:2] == b"\xff\x21" and _midi_port_number(raw) is None:
                raise ValueError("Invalid MIDI-port metadata: a port declaration must contain exactly one byte.")
            if require_complete_sysex and raw[0] in (0xF0, 0xF7):
                size, _start = _parse_vlq(raw, 1, len(raw))
                if raw[0] == 0xF7 or not size or raw[-1] != 0xF7:
                    raise ValueError(
                        "Paired playback does not support split SysEx or F7 escape packets. "
                        "Their original message boundaries and timing cannot be preserved."
                    )
    return mido_smf_bytes(payload, layout=layout)
