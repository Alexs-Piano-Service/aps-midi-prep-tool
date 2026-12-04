"""Check source SMF semantics before a playback library normalizes them."""

from .midi_type0_converter import (
    _midi_port_number, _parse_track_events, _parse_vlq, _tempo_from_raw_midi_event,
)
from .smf import parse_smf_layout


def validate_playback_smf(payload, *, check_cancel=None, require_complete_sysex=True):
    """Require events that can safely become complete, timed wire messages.

    Mido represents both SMF F0 starts and F7 continuation/escape packets as
    complete SysEx messages. It also accepts tempo zero and some malformed
    fixed-size metadata. Inspect the original packets before that information
    is lost, and before ticks are converted into elapsed time. Timed split
    SysEx and standalone F7 escapes need a packet-aware playback/export path;
    rejecting them leaves their original message boundaries and timing intact.
    Byte-for-byte standalone copies can retain those packets by setting
    require_complete_sysex=False, while still validating timing and metadata.
    """
    _header, chunks, _end = parse_smf_layout(payload)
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
