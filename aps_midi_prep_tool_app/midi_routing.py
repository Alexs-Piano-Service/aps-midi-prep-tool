"""Validate MIDI routing before reducing source tracks to one playback stream."""

from .midi_type0_converter import _midi_port_number, _parse_track_events
from .smf import parse_smf_layout


def require_single_playback_port(midi, payload, *, check_cancel=None):
    """Reject routing that a single-destination Disklavier stream cannot retain.

    Port declarations apply only to subsequent events in their own source
    track; an undeclared track starts on port 0. Inspect them before merging
    tracks, which otherwise makes that association impossible to recover.
    One used port can be delivered to the piano regardless of its source
    number. Unused declarations and discarded CD-control messages need no
    destination, but musical SysEx matters just as much as channel messages.
    """
    # Mido tolerates empty/oversized port payloads by supplying port 0 or
    # taking the first byte. Those guesses are unsafe when flattening routes.
    _header, chunks, _end = parse_smf_layout(payload)
    for chunk in chunks:
        if chunk["id"] != b"MTrk":
            continue
        if check_cancel is not None:
            check_cancel()
        events, _end_tick = _parse_track_events(payload[chunk["data_start"]:chunk["data_end"]])
        for _tick, _order, raw in events:
            if raw[:2] == b"\xff\x21" and _midi_port_number(raw) is None:
                raise ValueError("Invalid MIDI-port metadata: a port declaration must contain exactly one byte.")

    ports = set()
    for track in midi.tracks:
        port = 0
        for message in track:
            if check_cancel is not None:
                check_cancel()
            if message.is_meta:
                if message.type == "midi_port":
                    port = message.port
                continue
            if message.type == "sysex" and tuple(message.data[:3]) in {
                (0x43, 0x71, 0x05), (0x43, 0x71, 0x7B), (0x43, 0x71, 0x7E),
            }:
                continue
            ports.add(port)
            if len(ports) > 1:
                numbers = ", ".join(str(number) for number in sorted(ports))
                raise ValueError(
                    f"The MIDI uses multiple MIDI ports ({numbers}). "
                    "Disklavier audio preparation supports one MIDI destination and cannot "
                    "preserve this independent routing. Export each port separately or "
                    "explicitly remap the source routing before preparing it."
                )
