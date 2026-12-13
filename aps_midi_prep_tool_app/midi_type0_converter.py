import os
import uuid
from bisect import bisect_right
from .midi_timing import MidiTimeMap as _MidiTimeMap
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import ceil

from .helpers.file_backup import copy_file_backup, plan_file_backups
from .smf import parse_smf_layout

DISKLAVIER_PIANO_CHANNEL = 0
DISKLAVIER_LEGACY_PEDAL_CHANNEL = 2
DISKLAVIER_ACOUSTIC_GRAND_PROGRAM = 0
DISKLAVIER_PEDAL_CONTROLLERS = {64, 66, 67}
VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE = 18
VIRTUAL_PIANO_ROLL_SUSTAIN_VELOCITY = 1
MIDI_BANK_SELECT_CONTROLLERS = {0, 32}
MIDI_CHANNEL_MODE_CONTROLLERS = set(range(120, 128))
MIDI_ALL_SOUND_OFF_CONTROLLER = 120
MIDI_RESET_ALL_CONTROLLERS = 121
MIDI_NOTE_TERMINATION_CONTROLLERS = {123, 124, 125, 126, 127}
# CC121 resets performance controls and parameter selectors, but leaves bank,
# volume, pan, effects and the selected RPN/NRPN parameter values unchanged.
# Yamaha MOTIF-RACK ES/MX data lists specify maximum for Breath and Foot.
# Other assignable/device-specific reset effects cannot all be reproduced;
# conversion review explicitly warns whenever CC121 is removed.
MIDI_CONTROLLER_RESET_VALUES = {
    1: 0, 2: 127, 4: 127, 11: 127, 64: 0, 65: 0, 66: 0, 67: 0,
}
MIDI_PARAMETER_SELECT_CONTROLLERS = {98, 99, 100, 101}
MIDI_PARAMETER_DATA_CONTROLLERS = {6, 38, 96, 97}
SUSTAIN_PEDAL_CONTROLLER = 64
SUSTAIN_PEDAL_ON_THRESHOLD = 64
DEFAULT_MIDI_TEMPO_US = 500000
DEFAULT_PEDAL_RAMP_STEP_MS = 12


@dataclass(frozen=True)
class Type0ConversionResult:
    converted: list[str]
    unchanged: list[str]
    backups_created: list[str]
    failed: list[tuple[str, str]]


def _parse_vlq(data, offset, end):
    value = 0
    pos = offset
    for _ in range(4):
        if pos >= end:
            raise ValueError("Unexpected end of data while reading variable-length value.")
        byte = data[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if (byte & 0x80) == 0:
            return value, pos
    raise ValueError("Invalid variable-length value (too many bytes).")


def _encode_vlq(value):
    if value < 0 or value > 0x0FFFFFFF:
        raise ValueError("Variable-length value out of range.")
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append(0x80 | (value & 0x7F))
        value >>= 7
    out.reverse()
    return bytes(out)


def _parse_midi_chunks(midi_bytes):
    header, chunks, _ = parse_smf_layout(midi_bytes, include_trailing_chunks=True)
    return header.header_end, header.format_type, header.track_count, chunks


def _parse_track_events(track_data, *, reject_trailing_data=False, require_end_of_track=False):
    pos = 0
    end = len(track_data)
    abs_tick = 0
    running_status = None
    order = 0
    events = []
    found_end_of_track = False

    while pos < end:
        delta, pos = _parse_vlq(track_data, pos, end)
        abs_tick += delta
        if pos >= end:
            raise ValueError("Unexpected end of track data.")

        status_byte = track_data[pos]
        status_from_stream = status_byte >= 0x80
        if status_from_stream:
            status = status_byte
            pos += 1
        else:
            if running_status is None:
                raise ValueError("Invalid running status in track data.")
            status = running_status

        if status == 0xFF:
            running_status = None
            if not status_from_stream:
                raise ValueError("Meta events cannot use running status.")
            if pos >= end:
                raise ValueError("Unexpected end of meta event.")

            meta_type = track_data[pos]
            pos += 1
            length_start = pos
            meta_len, pos = _parse_vlq(track_data, pos, end)
            payload_start = pos
            payload_end = payload_start + meta_len
            if payload_end > end:
                raise ValueError("Meta event exceeds track bounds.")

            if meta_type == 0x2F:
                if meta_len != 0:
                    raise ValueError("End of Track meta event must have zero length.")
                if reject_trailing_data and payload_end != end:
                    raise ValueError("Unexpected MIDI data after End of Track.")
                found_end_of_track = True
                # The declared track end is a boundary, even if its chunk
                # contains trailing padding or another recoverable fragment.
                # Preserve its delta while leaving later bytes out of music.
                break
            raw = b"\xFF" + bytes([meta_type]) + track_data[length_start:payload_end]
            events.append((abs_tick, order, raw))
            order += 1
            pos = payload_end
            continue

        if status in (0xF0, 0xF7):
            if not status_from_stream:
                raise ValueError("SysEx events cannot use running status.")
            length_start = pos
            sysex_len, pos = _parse_vlq(track_data, pos, end)
            payload_start = pos
            payload_end = payload_start + sysex_len
            if payload_end > end:
                raise ValueError("SysEx event exceeds track bounds.")
            raw = bytes([status]) + track_data[length_start:payload_end]
            events.append((abs_tick, order, raw))
            order += 1
            pos = payload_end
            running_status = None
            continue

        if 0x80 <= status <= 0xEF:
            msg_type = status & 0xF0
            data_len = 1 if msg_type in (0xC0, 0xD0) else 2
            if pos + data_len > end:
                raise ValueError("Channel event exceeds track bounds.")
            data = track_data[pos:pos + data_len]
            if any(byte >= 0x80 for byte in data):
                raise ValueError("Invalid data byte in a MIDI channel event.")
            pos += data_len
            raw = bytes([status]) + data
            events.append((abs_tick, order, raw))
            order += 1
            running_status = status
            continue

        # SMF permits channel messages, F0/F7 packets, and FF meta events.
        # Wire-level system messages belong inside length-prefixed F7 escape
        # packets; emitting them directly can become control opcodes in E-SEQ.
        raise ValueError(f"Unsupported system status byte: 0x{status:02X}")

    if require_end_of_track and not found_end_of_track:
        raise ValueError("Missing End of Track meta event.")
    return events, abs_tick


def normalize_disklavier_raw_midi_event(raw):
    if (
        len(raw) >= 3
        and (raw[0] & 0xF0) == 0xB0
        and (raw[0] & 0x0F) == DISKLAVIER_LEGACY_PEDAL_CHANNEL
        and raw[1] in DISKLAVIER_PEDAL_CONTROLLERS
    ):
        return bytes([(raw[0] & 0xF0) | DISKLAVIER_PIANO_CHANNEL]) + raw[1:], True
    return raw, False


def is_disklavier_channel_note_event(raw, channel):
    return (
        len(raw) >= 3
        and (raw[0] & 0x0F) == channel
        and (raw[0] & 0xF0) in (0x80, 0x90)
    )


def _is_channel1_note_on(raw):
    return (
        len(raw) >= 3
        and (raw[0] & 0xF0) == 0x90
        and (raw[0] & 0x0F) == DISKLAVIER_PIANO_CHANNEL
        and raw[2] > 0
    )


def _is_channel1_program_change(raw):
    return (
        len(raw) >= 2
        and (raw[0] & 0xF0) == 0xC0
        and (raw[0] & 0x0F) == DISKLAVIER_PIANO_CHANNEL
    )


def _is_pedal_controller(raw, channel=None):
    if not (
        len(raw) >= 3
        and (raw[0] & 0xF0) == 0xB0
        and raw[1] in DISKLAVIER_PEDAL_CONTROLLERS
    ):
        return False
    return channel is None or (raw[0] & 0x0F) == channel


def _is_sustain_controller(raw):
    return len(raw) >= 3 and (raw[0] & 0xF0) == 0xB0 and raw[1] == 64


def _is_note_event_for_number(raw, note_number):
    return (
        len(raw) >= 3
        and (raw[0] & 0xF0) in (0x80, 0x90)
        and raw[1] == note_number
    )


def _replace_event_raw(event, raw):
    return (*event[:-1], raw)


def _event_sequence_value(event):
    if len(event) == 4:
        return event[2]
    return event[1]


def _make_synthetic_event_like(reference_event, abs_tick, sequence, raw):
    if len(reference_event) == 4:
        return (abs_tick, reference_event[1], sequence, raw)
    return (abs_tick, sequence, raw)


def _midi_port_number(raw):
    if len(raw) < 4 or raw[:2] != b"\xFF\x21":
        return None
    try:
        length, start = _parse_vlq(raw, 2, len(raw))
    except ValueError:
        return None
    if length != 1 or start + length != len(raw):
        return None
    return raw[start]


def _events_with_midi_ports(events):
    """Iterate in playback order with each source track's current MIDI port."""
    ports = defaultdict(int)
    for event in sorted(events, key=lambda item: item[:-1]):
        track = event[1] if len(event) == 4 else 0
        port = _midi_port_number(event[-1])
        if port is not None:
            ports[track] = port
        yield event, ports[track]


def _piano_program_initializations(events, *, required_ports=None):
    """Select piano at tick zero on each destination that receives notes.

    A synthetic event before a track's first port declaration otherwise goes
    to implicit port zero. Bracket each track's initialization with explicit
    routing and restore its initial default before the original events.
    Type 2 callers pass one independent track at a time.
    """
    first_notes = {}
    for event, port in _events_with_midi_ports(events):
        raw = event[-1]
        if raw and (raw[0] & 0xF0) in (0x80, 0x90):
            if required_ports is None or port in required_ports:
                first_notes.setdefault(port, event)

    by_track = defaultdict(list)
    for port, event in first_notes.items():
        track = event[1] if len(event) == 4 else 0
        by_track[track].append((port, event))

    initialized = []
    for track, destinations in by_track.items():
        first_sequence = min(
            [0] + [_event_sequence_value(event) for event in events
                   if event[0] == 0 and (event[1] if len(event) == 4 else 0) == track]
        )
        sequence = first_sequence - (2 * len(destinations) + 1)
        current_port = 0
        for port, reference in destinations:
            if port != current_port:
                initialized.append(_make_synthetic_event_like(
                    reference, 0, sequence, b"\xFF\x21\x01" + bytes([port]),
                ))
                sequence += 1
                current_port = port
            initialized.append(_make_synthetic_event_like(
                reference, 0, sequence, _channel1_acoustic_grand_event(),
            ))
            sequence += 1
        if current_port:
            initialized.append(_make_synthetic_event_like(
                reference, 0, sequence, b"\xFF\x21\x01\x00",
            ))
    return initialized


def _has_routed_piano_programs(events):
    """Keep correct initialization intact when a prepared file is remapped again."""
    first_notes = {}
    programs = {}
    for event, port in _events_with_midi_ports(events):
        raw = event[-1]
        if raw and (raw[0] & 0xF0) in (0x80, 0x90):
            first_notes.setdefault(port, event[:-1])
        elif raw and (raw[0] & 0xF0) == 0xC0:
            if port in programs or event[0] != 0 or raw != _channel1_acoustic_grand_event():
                return False
            programs[port] = event[:-1]
    return programs.keys() == first_notes.keys() and all(
        programs[port] < first_note for port, first_note in first_notes.items()
    )


def _is_midi_system_reset(raw):
    """Recognize complete GM/GM2, GS, XG and escaped System Reset messages."""
    if raw == b"\xFF":
        return True
    if not raw or raw[0] not in (0xF0, 0xF7):
        return False
    try:
        length, start = _parse_vlq(raw, 1, len(raw))
    except ValueError:
        return False
    if start + length != len(raw):
        return False
    payload = raw[start:]
    if raw[0] == 0xF7:
        # F7 escape packets contain wire bytes, including the initial status.
        if payload == b"\xFF":
            return True
        if not payload.startswith(b"\xF0"):
            return False
        payload = payload[1:]
    return _is_sysex_reset_payload(payload)


def _is_sysex_reset_payload(payload):
    return (
        len(payload) == 5
        and payload[0] == 0x7E
        and payload[1] < 0x80
        and payload[2] == 0x09
        and payload[3] in (0x01, 0x03)
        and payload[4] == 0xF7
    ) or (
        len(payload) == 10
        and payload[0] == 0x41
        and payload[1] < 0x20
        and payload[2:] == b"\x42\x12\x40\x00\x7F\x00\x41\xF7"
    ) or (
        len(payload) == 8
        and payload[0] == 0x43
        and (payload[1] & 0xF0) == 0x10
        and payload[2:] == b"\x4C\x00\x00\x7E\x00\xF7"
    )


class SystemResetTracker:
    """Recognize receiver resets across validated SMF SysEx packets."""

    def __init__(self):
        self._payload = None

    @property
    def pending(self):
        return self._payload is not None

    def observe(self, raw):
        if raw[0] == 0xF0:
            self._payload = b""
        if not self.pending:
            return _is_midi_system_reset(raw)
        size, start = _parse_vlq(raw, 1, len(raw))
        # The longest recognized reset has ten bytes. Keep at most eleven
        # bytes of a bulk dump while waiting for its actual terminator.
        self._payload += raw[start:start + min(size, 11 - len(self._payload))]
        if not size or raw[-1] != 0xF7:
            return False
        payload, self._payload = self._payload, None
        return _is_sysex_reset_payload(payload)


def _events_with_midi_resets(events, *, sysex_intervals=None):
    """Recognize resets at the last packet while retaining the original events.

    F7 continues an unfinished F0 on its own track and port. Otherwise it
    carries an independent escape. Collect unfinished SysEx intervals when
    requested by the pedal softener.
    """
    pending = {}
    for event, port in _events_with_midi_ports(events):
        raw = event[-1]
        track = event[1] if len(event) == 4 else 0
        status = raw[0] if raw else None
        if track in pending and (pending[track][0] != port or status not in (0xFF, 0xF7)):
            del pending[track]
        if status != 0xF0 and not (status == 0xF7 and track in pending):
            yield event, port, _is_midi_system_reset(raw)
            continue
        if status == 0xF0:
            first, tracker = event[:-1], SystemResetTracker()
        else:
            _port, first, tracker = pending.pop(track)
        reset = tracker.observe(raw)
        if tracker.pending:
            pending[track] = (port, first, tracker)
        elif status == 0xF7 and sysex_intervals is not None:
            sysex_intervals.append((port, first, event[:-1]))
        yield event, port, reset
    if sysex_intervals is not None:
        for port, first, _tracker in pending.values():
            sysex_intervals.append((port, first, (float("inf"),)))


def _expand_channel_note_terminations(events):
    """Prepare source note lifetimes before their channels are collapsed.

    Keep every attack, but defer ordinary releases of an overlapping pitch
    until its last source voice ends, balancing Note Ons with Note Offs for
    receivers that stack repeated notes. Preserve CC120's immediate mute
    only when no other source part could still sound. Otherwise approximate it
    with note releases; conversion review flags the removed CC120 as lossy.
    """
    notes_by_port = defaultdict(Counter)
    pitches_by_port = defaultdict(Counter)
    releases_by_port = defaultdict(lambda: defaultdict(list))
    sounding_channels_by_port = defaultdict(set)
    seen_notes_by_port = defaultdict(set)
    expanded = []
    changed = False

    def release_pitch(pitch, releases):
        deferred_releases[pitch].extend(releases)
        if active_pitches[pitch]:
            return []
        return deferred_releases.pop(pitch)

    def release_channel(channel):
        releases = []
        for source_channel, note in sorted(active_notes):
            if source_channel != channel:
                continue
            count = active_notes.pop((channel, note))
            active_pitches[note] -= count
            releases.extend(
                release_pitch(note, [bytes([0x80 | channel, note, 0])] * count)
            )
        return releases

    for event, port, system_reset in _events_with_midi_resets(events):
        active_notes = notes_by_port[port]
        active_pitches = pitches_by_port[port]
        deferred_releases = releases_by_port[port]
        possibly_sounding_channels = sounding_channels_by_port[port]
        seen_notes = seen_notes_by_port[port]
        raw = event[-1]
        replacements = [raw]
        if system_reset:
            active_notes.clear()
            active_pitches.clear()
            deferred_releases.clear()
            possibly_sounding_channels.clear()
        elif len(raw) >= 3 and 0x80 <= raw[0] <= 0xEF:
            message_type = raw[0] & 0xF0
            channel = raw[0] & 0x0F
            pitch = raw[1]
            key = (channel, pitch)
            if message_type == 0x90 and raw[2] > 0:
                active_notes[key] += 1
                active_pitches[pitch] += 1
                seen_notes.add(key)
                # Neither Note Off nor pedal-up proves silence: a receiver's
                # release envelope may continue for an unknown duration.
                possibly_sounding_channels.add(channel)
            elif message_type in (0x80, 0x90):
                if active_notes[key]:
                    active_notes[key] -= 1
                    active_pitches[pitch] -= 1
                    if not active_notes[key]:
                        del active_notes[key]
                    replacements = release_pitch(pitch, [raw])
                elif key in seen_notes or active_pitches[pitch]:
                    # A late individual release after All Notes Off must not
                    # release a different part that now owns this pitch.
                    replacements = []
            elif message_type == 0xB0 and raw[1] == MIDI_ALL_SOUND_OFF_CONTROLLER:
                if possibly_sounding_channels <= {channel}:
                    # This real CC120 also ends sustained and releasing voices.
                    # Keep it for the remapper and discard pending Note Offs.
                    active_notes.clear()
                    active_pitches.clear()
                    deferred_releases.clear()
                    possibly_sounding_channels.clear()
                else:
                    # A merged CC120 would immediately mute unrelated parts.
                    # Releases are a lossy fallback, explicitly reported by
                    # compare_music_bytes when it detects the missing CC120.
                    replacements = release_channel(channel)
            elif message_type == 0xB0 and raw[1] in MIDI_NOTE_TERMINATION_CONTROLLERS:
                replacements = release_channel(channel)

        changed = changed or replacements != [raw]
        for replacement in replacements:
            expanded.append(
                _make_synthetic_event_like(event, event[0], len(expanded), replacement)
            )

    return (expanded, True) if changed else (events, False)


def _channel_controller_reset_data(raw):
    """Return the CC121 default for a resettable channel voice message."""
    if not raw or not (0x80 <= raw[0] <= 0xEF):
        return None
    message_type = raw[0] & 0xF0
    if message_type == 0xB0 and len(raw) >= 3:
        default = MIDI_CONTROLLER_RESET_VALUES.get(raw[1])
        if default is not None:
            return bytes([raw[1], default])
    elif message_type == 0xE0 and len(raw) >= 3:
        return b"\x00\x40"
    elif message_type == 0xD0 and len(raw) >= 2:
        return b"\x00"
    elif message_type == 0xA0 and len(raw) >= 3:
        return bytes([raw[1], 0])
    return None


def _expand_channel_controller_resets(events):
    """Preserve source controller context before collapsing channel identities.

    Ordinary controls retain their chronological, last-event-wins behavior.
    A reset relinquishes that source's overrides: restore the latest explicit
    value from another source, or the reset default if none remains. This
    deliberately avoids a global CC121 clearing unrelated parts on the output.
    Only controls observed in this timeline need explicit replacement events.
    Parameter writes also restore their source's active RPN/NRPN selection;
    another channel's intervening selector must not redirect that operation.
    """
    source_values_by_port = defaultdict(lambda: defaultdict(dict))
    parameter_values_by_port = defaultdict(
        lambda: defaultdict(lambda: dict.fromkeys(MIDI_PARAMETER_SELECT_CONTROLLERS, 127))
    )
    parameter_key = (0xB0, None)
    parameter_default = tuple(
        bytes([controller, 127]) for controller in (99, 98, 101, 100)
    )
    output_values_by_port = defaultdict(dict)
    output_parameters_by_port = defaultdict(
        lambda: dict.fromkeys(MIDI_PARAMETER_SELECT_CONTROLLERS, 127)
    )
    output_parameter_family_by_port = defaultdict(lambda: 101)
    expanded = []
    changed = False

    def parameter_target(selectors, family):
        pair = (selectors[family], selectors[family - 1])
        # Both families' null selections disable parameter writes.
        return None if pair == (127, 127) else (family, *pair)

    for sequence, (event, port, system_reset) in enumerate(_events_with_midi_resets(events)):
        source_values = source_values_by_port[port]
        parameter_values = parameter_values_by_port[port]
        output_values = output_values_by_port[port]
        output_parameters = output_parameters_by_port[port]
        raw = event[-1]
        replacements = [raw]
        if system_reset:
            source_values.clear()
            parameter_values.clear()
            output_values.clear()
            output_parameters.update(dict.fromkeys(MIDI_PARAMETER_SELECT_CONTROLLERS, 127))
            output_parameter_family_by_port[port] = 101
        elif (
            len(raw) >= 3
            and (raw[0] & 0xF0) == 0xB0
            and raw[1] == MIDI_RESET_ALL_CONTROLLERS
        ):
            channel = raw[0] & 0x0F
            replacements = []
            for key, values in source_values.items():
                if channel not in values:
                    continue
                owner = max(values, key=lambda source: values[source][0])
                _sequence, _value, default = values.pop(channel)
                value = max(values.values())[1] if values else default
                if key == parameter_key:
                    # Selecting either family changes the active parameter.
                    # Reset only its owner and restore both pairs together,
                    # putting the surviving source's active family last.
                    if owner == channel:
                        replacements.extend(
                            bytes([0xB0 | channel]) + data for data in value
                        )
                elif output_values[key] != value:
                    replacements.append(bytes([key[0] | channel]) + value)
                    output_values[key] = value
            parameter_values.pop(channel, None)
            changed = True
        elif (
            len(raw) >= 3
            and (raw[0] & 0xF0) == 0xB0
            and raw[1] in MIDI_PARAMETER_SELECT_CONTROLLERS
        ):
            channel = raw[0] & 0x0F
            selectors = parameter_values[channel]
            selectors[raw[1]] = raw[2]
            controllers = (101, 100, 99, 98) if raw[1] < 100 else (99, 98, 101, 100)
            value = tuple(
                bytes([controller, selectors[controller]]) for controller in controllers
            )
            source_values[parameter_key][channel] = (sequence, value, parameter_default)
        elif (
            len(raw) >= 3
            and (raw[0] & 0xF0) == 0xB0
            and raw[1] in MIDI_PARAMETER_DATA_CONTROLLERS
        ):
            channel = raw[0] & 0x0F
            source_parameter = source_values[parameter_key].get(channel)
            selection = source_parameter[1] if source_parameter else parameter_default
            family = selection[-2][0]
            source_target = parameter_target(parameter_values[channel], family)
            output_target = parameter_target(
                output_parameters, output_parameter_family_by_port[port],
            )
            if source_target != output_target:
                replacements[:0] = [
                    bytes([0xB0 | channel]) + data for data in selection[-2:]
                ]
                changed = True
        else:
            default = _channel_controller_reset_data(raw)
            if default is not None:
                message_type = raw[0] & 0xF0
                # Controllers and poly pressure each have independent lanes.
                key = (message_type, raw[1] if message_type in (0xA0, 0xB0) else None)
                source_values[key][raw[0] & 0x0F] = (sequence, raw[1:], default)
                output_values[key] = raw[1:]

        for replacement in replacements:
            if (
                len(replacement) >= 3
                and (replacement[0] & 0xF0) == 0xB0
                and replacement[1] in MIDI_PARAMETER_SELECT_CONTROLLERS
            ):
                controller = replacement[1]
                output_parameters[controller] = replacement[2]
                output_parameter_family_by_port[port] = 99 if controller < 100 else 101
            expanded.append(
                _make_synthetic_event_like(event, event[0], len(expanded), replacement)
            )

    return (expanded, True) if changed else (events, False)


def _non_pedal_note_channels_by_port(events):
    channels = defaultdict(set)
    for event, port in _events_with_midi_ports(events):
        raw = event[-1]
        if (
            len(raw) >= 3
            and (raw[0] & 0xF0) == 0x90
            and raw[2] > 0
            and raw[1] != VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE
        ):
            channels[port].add(raw[0] & 0x0F)
    return channels


def _virtual_piano_roll_target_channel(source_channel, note_channels):
    if source_channel in note_channels:
        return source_channel
    if DISKLAVIER_PIANO_CHANNEL in note_channels:
        return DISKLAVIER_PIANO_CHANNEL
    if len(note_channels) == 1:
        return next(iter(note_channels))
    return source_channel


def apply_pedal_controller_options_to_midi_events(
    events,
    *,
    binary_pedal=False,
    pedal_cleanup=False,
    end_tick=None,
):
    if not events or not (binary_pedal or pedal_cleanup):
        return events, False

    tuple_size = len(events[0])
    if tuple_size not in (3, 4):
        raise ValueError("Unsupported MIDI event tuple shape for pedal cleanup.")

    source_events = sorted(events, key=lambda item: item[:-1])
    changed = False
    adjusted = []

    for event in source_events:
        raw = event[-1]
        if binary_pedal and _is_pedal_controller(raw):
            binary_value = 127 if raw[2] >= 64 else 0
            if raw[2] != binary_value:
                raw = raw[:2] + bytes([binary_value])
                event = _replace_event_raw(event, raw)
                changed = True
        adjusted.append(event)

    if not pedal_cleanup:
        return (adjusted, True) if changed else (events, False)

    cleaned = []
    previous_values = {}
    last_values = {}
    last_events = {}
    track_ports = {}
    for event, port, system_reset in _events_with_midi_resets(adjusted):
        track_ports[event[1] if tuple_size == 4 else 0] = port
        raw = event[-1]
        if len(raw) >= 3 and (raw[0] & 0xF0) == 0xB0 and raw[1] == 121:
            # The receiver reset these pedals, so neither deduplication nor
            # final pedal-up synthesis may rely on their pre-reset values.
            channel = raw[0] & 0x0F
            for controller in DISKLAVIER_PEDAL_CONTROLLERS:
                key = (port, channel, controller)
                previous_values.pop(key, None)
                last_values.pop(key, None)
                last_events.pop(key, None)
        elif system_reset:
            for key in list(previous_values):
                if key[0] == port:
                    previous_values.pop(key, None)
                    last_values.pop(key, None)
                    last_events.pop(key, None)
        if _is_pedal_controller(raw):
            key = (port, raw[0] & 0x0F, raw[1])
            value = raw[2]
            if previous_values.get(key) == value:
                changed = True
                continue
            previous_values[key] = value
            last_values[key] = value
            last_events[key] = event
        cleaned.append(event)

    if last_values:
        close_tick = max(
            max((event[0] for event in cleaned), default=0),
            int(end_tick or 0),
        )
        sequence = max((_event_sequence_value(event) for event in cleaned), default=-1) + 1
        for port, channel, controller in sorted(last_values):
            key = (port, channel, controller)
            if last_values[key] <= 0:
                continue
            reference = last_events[key]
            track = reference[1] if tuple_size == 4 else 0
            if track_ports[track] != port:
                # The source track may have switched ports since this pedal
                # press. Route the generated release to the original receiver.
                cleaned.append(_make_synthetic_event_like(
                    reference, close_tick, sequence,
                    b"\xFF\x21\x01" + bytes([port]),
                ))
                sequence += 1
                track_ports[track] = port
            cleaned.append(
                _make_synthetic_event_like(
                    reference,
                    close_tick,
                    sequence,
                    bytes([0xB0 | channel, controller, 0]),
                )
            )
            sequence += 1
            changed = True

    return (cleaned, True) if changed else (events, False)


def add_virtual_piano_roll_pedal_notes_to_midi_events(events, *, end_tick=None):
    if not events:
        return events, False

    tuple_size = len(events[0])
    if tuple_size not in (3, 4):
        raise ValueError("Unsupported MIDI event tuple shape for pedal-note conversion.")

    source_events = sorted(events, key=lambda item: item[:-1])
    note_channels = _non_pedal_note_channels_by_port(source_events)
    destinations_with_note18 = {
        (port, event[-1][0] & 0x0F)
        for event, port in _events_with_midi_ports(source_events)
        if _is_note_event_for_number(event[-1], VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE)
    }

    output = []
    # Several controller channels can feed one piano marker. Retain the
    # original attack for end-of-song routing and the channels still down.
    active_targets = {}
    track_ports = {}
    sequence = 0
    last_tick = 0
    changed = False

    for event, port, system_reset in _events_with_midi_resets(source_events):
        track_ports[event[1] if tuple_size == 4 else 0] = port
        abs_tick = event[0]
        raw = event[-1]
        last_tick = max(last_tick, abs_tick)
        output.append(_make_synthetic_event_like(event, abs_tick, sequence, raw))
        sequence += 1

        reset_channel = (
            raw[0] & 0x0F
            if len(raw) >= 3 and (raw[0] & 0xF0) == 0xB0 and raw[1] == 121
            else None
        )
        if reset_channel is not None or system_reset:
            for target, (_attack, sources) in list(active_targets.items()):
                target_port, target_channel = target
                if target_port != port:
                    continue
                if reset_channel is not None:
                    sources.discard(reset_channel)
                    if sources:
                        continue
                # A system reset clears every source on the port. Emit the
                # release on the reset's track, which still addresses it.
                output.append(_make_synthetic_event_like(
                    event, abs_tick, sequence,
                    bytes([0x80 | target_channel, VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE,
                           VIRTUAL_PIANO_ROLL_SUSTAIN_VELOCITY]),
                ))
                sequence += 1
                active_targets.pop(target)
                changed = True
            continue

        if not _is_sustain_controller(raw):
            continue

        source_channel = raw[0] & 0x0F
        target_channel = _virtual_piano_roll_target_channel(source_channel, note_channels[port])
        target = (port, target_channel)
        if target in destinations_with_note18:
            continue

        if raw[2] > 0:
            if target in active_targets:
                active_targets[target][1].add(source_channel)
                continue
            active_targets[target] = (event, {source_channel})
            output.append(
                _make_synthetic_event_like(
                    event,
                    abs_tick,
                    sequence,
                    bytes([
                        0x90 | target_channel,
                        VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE,
                        VIRTUAL_PIANO_ROLL_SUSTAIN_VELOCITY,
                    ]),
                )
            )
            sequence += 1
            changed = True
        elif target in active_targets:
            _attack, sources = active_targets[target]
            sources.discard(source_channel)
            if sources:
                continue
            active_targets.pop(target)
            output.append(
                _make_synthetic_event_like(
                    # Use the releasing controller's track: the attack's
                    # track may have switched to a different MIDI port.
                    event,
                    abs_tick,
                    sequence,
                    bytes([
                        0x80 | target_channel,
                        VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE,
                        VIRTUAL_PIANO_ROLL_SUSTAIN_VELOCITY,
                    ]),
                )
            )
            sequence += 1
            changed = True

    close_tick = max(last_tick, int(end_tick or 0))
    for (port, target_channel), (source_event, _sources) in sorted(active_targets.items()):
        track = source_event[1] if tuple_size == 4 else 0
        if track_ports[track] != port:
            # At end of song, restore the attack's destination before closing
            # its marker. No original events remain to be rerouted.
            output.append(_make_synthetic_event_like(
                source_event, close_tick, sequence,
                b"\xFF\x21\x01" + bytes([port]),
            ))
            sequence += 1
            track_ports[track] = port
        output.append(
            _make_synthetic_event_like(
                source_event,
                close_tick,
                sequence,
                bytes([
                    0x80 | target_channel,
                    VIRTUAL_PIANO_ROLL_SUSTAIN_NOTE,
                    VIRTUAL_PIANO_ROLL_SUSTAIN_VELOCITY,
                ]),
            )
        )
        sequence += 1
        changed = True

    return output, changed


def _tempo_from_raw_midi_event(raw):
    if len(raw) < 6 or raw[:2] != b"\xFF\x51":
        return None
    try:
        payload_length, payload_start = _parse_vlq(raw, 2, len(raw))
    except ValueError:
        return None
    payload_end = payload_start + payload_length
    if payload_length != 3 or payload_end > len(raw):
        return None
    tempo = int.from_bytes(raw[payload_start:payload_end], "big")
    return tempo if tempo > 0 else None



def _pedal_softening_time_maps(format_type, division, track_event_groups):
    all_tempo_events = []
    per_track_tempo_events = [[] for _ in track_event_groups]
    for track_index, track_info in enumerate(track_event_groups):
        for tick, order, raw in track_info["events"]:
            tempo = _tempo_from_raw_midi_event(raw)
            if tempo is None:
                continue
            event = (tick, track_index, order, tempo)
            all_tempo_events.append(event)
            per_track_tempo_events[track_index].append(event)

    return [
        _MidiTimeMap(
            division,
            per_track_tempo_events[track_index]
            if format_type == 2
            else all_tempo_events,
        )
        for track_index in range(len(track_event_groups))
    ]


def _compact_pedal_values(events):
    values = []
    for *_, raw in events:
        value = raw[2]
        if not values or values[-1] != value:
            values.append(value)
    return values


def _has_monotonic_pedal_ramp(values):
    if len(values) < 4:
        return False

    for start in range(len(values) - 3):
        direction = 0
        minimum = values[start]
        maximum = values[start]
        count = 1
        for index in range(start + 1, len(values)):
            difference = values[index] - values[index - 1]
            if difference == 0:
                continue
            next_direction = 1 if difference > 0 else -1
            if direction == 0:
                direction = next_direction
            elif next_direction != direction:
                break
            minimum = min(minimum, values[index])
            maximum = max(maximum, values[index])
            count += 1
            if (
                count >= 4
                and maximum - minimum >= 28
                and any(3 < value < 124 for value in values[start:index + 1])
            ):
                return True
    return False


def _pedal_state_transitions(events):
    transitions = []
    state = 0
    for event in events:
        is_reset = not _is_sustain_controller(event[-1])
        next_state = 0 if is_reset else int(event[-1][2] >= SUSTAIN_PEDAL_ON_THRESHOLD)
        if next_state == state and not is_reset:
            continue
        transitions.append({"event": event, "from": state, "to": next_state, "is_reset": is_reset})
        state = next_state
    return transitions


def _classify_pedal_stream(events, timeline):
    compact_values = _compact_pedal_values(events)
    unique_values = sorted(set(compact_values))
    transitions = _pedal_state_transitions(timeline)
    if not any(not transition["is_reset"] for transition in transitions):
        return "static", unique_values, transitions

    intermediate_values = [value for value in unique_values if 3 < value < 124]
    looks_continuous = (
        _has_monotonic_pedal_ramp(compact_values)
        or len(intermediate_values) >= 3
        or len(unique_values) >= 6
    )
    return (
        "continuous" if looks_continuous else "binary",
        unique_values,
        transitions,
    )


def _pedal_softening_streams(track_event_groups, time_maps, format_type):
    # Type 0/1 tracks share receiver state. Type 2 tracks are independent songs.
    intervals = []
    routed = list(_events_with_midi_resets(
        _merge_track_event_groups(track_event_groups), sysex_intervals=intervals,
    ))
    # A new message must neither interrupt another track on the same port
    # nor require a port switch inside a split packet on its own track.
    track_bounds = defaultdict(lambda: ([], []))
    port_bounds = defaultdict(lambda: ([], []))
    for port, start, end in intervals:
        sequence = start[1] if format_type == 2 else 0
        for starts, ends in (track_bounds[start[1]], port_bounds[(sequence, port)]):
            starts.append(start)
            ends.append(end)
    for starts, _ends in port_bounds.values():
        starts.sort()  # Different tracks may finish in a different order.

    events_by_destination = defaultdict(list)
    for event, port, _reset in routed:
        if _is_sustain_controller(event[-1]):
            sequence = event[1] if format_type == 2 else 0
            events_by_destination[(sequence, port, event[-1][0] & 0x0F)].append(event)

    timelines = {key: list(events) for key, events in events_by_destination.items()}
    for event, port, system_reset in routed:
        raw = event[-1]
        sequence = event[1] if format_type == 2 else 0
        if len(raw) >= 3 and raw[0] & 0xF0 == 0xB0 and raw[1] == 121:
            key = (sequence, port, raw[0] & 0x0F)
            if key in timelines:
                timelines[key].append(event)
        elif system_reset:
            for key in timelines:
                if key[:2] == (sequence, port):
                    timelines[key].append(event)

    streams = []
    for key, events in sorted(events_by_destination.items()):
        timeline = sorted(timelines[key], key=lambda event: event[:-1])
        classification, unique_values, transitions = _classify_pedal_stream(events, timeline)
        streams.append({
            "port": key[1],
            "channel": key[2],
            "events": events,
            "classification": classification,
            "unique_values": unique_values,
            "transitions": transitions,
            "time_map": time_maps[events[0][1]],
            "port_sysex": port_bounds[key[:2]],
            "track_sysex": track_bounds,
        })
    return streams


def analyze_pedal_softening_midi_bytes(midi_bytes):
    """Describe which sustain-pedal streams can safely be softened."""
    _header_end, format_type, _, chunks = _parse_midi_chunks(midi_bytes)
    if format_type not in (0, 1, 2):
        raise ValueError(f"MIDI format {format_type} is not a Standard MIDI File type.")
    track_chunks = [chunk for chunk in chunks if chunk["id"] == b"MTrk"]
    if not track_chunks:
        raise ValueError("No track chunks were found in this MIDI file.")
    division = int.from_bytes(midi_bytes[12:14], "big")
    track_event_groups, _max_end_tick = _read_track_event_groups(
        midi_bytes,
        track_chunks,
    )
    time_maps = _pedal_softening_time_maps(
        format_type,
        division,
        track_event_groups,
    )
    streams = _pedal_softening_streams(track_event_groups, time_maps, format_type)
    counts = {
        kind: sum(stream["classification"] == kind for stream in streams)
        for kind in ("binary", "continuous", "static")
    }
    if counts["binary"] and counts["continuous"]:
        classification = "mixed"
    elif counts["binary"]:
        classification = "binary"
    elif counts["continuous"]:
        classification = "continuous"
    elif counts["static"]:
        classification = "static"
    else:
        classification = "none"
    return {
        "classification": classification,
        "stream_count": len(streams),
        "binary_stream_count": counts["binary"],
        "continuous_stream_count": counts["continuous"],
        "static_stream_count": counts["static"],
        "pedal_message_count": sum(len(stream["events"]) for stream in streams),
        "channels": sorted({stream["channel"] + 1 for stream in streams}),
    }


def _normalized_pedal_softening_options(down_ms, release_ms, step_ms):
    def normalized(value, default, minimum, maximum):
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            numeric = default
        if numeric <= 0:
            numeric = default
        return max(minimum, min(maximum, numeric))

    return (
        normalized(down_ms, 100, 20, 2000),
        normalized(release_ms, 180, 20, 2000),
        normalized(step_ms, DEFAULT_PEDAL_RAMP_STEP_MS, 5, 50),
    )


def _smoothstep(value):
    clamped = max(0.0, min(1.0, float(value)))
    return clamped * clamped * (3.0 - (2.0 * clamped))


def _make_pedal_ramp_half(
    *,
    start_ms,
    end_ms,
    start_value,
    end_value,
    time_map,
    step_ms,
    anchor_ms,
    anchor_order,
    channel,
    include_start=True,
):
    points = []
    # At tick zero or between simultaneous edges, the threshold event
    # already represents the transition. There is no room for a ramp.
    if end_ms <= start_ms:
        return []
    duration = end_ms - start_ms
    steps = max(1, int(ceil(duration / step_ms)))
    first_index = 0 if include_start else 1
    for index in range(first_index, steps + 1):
        ratio = index / steps
        point_ms = start_ms + (duration * ratio)
        value = round(start_value + ((end_value - start_value) * _smoothstep(ratio)))
        relative = max(
            -0.45,
            min(0.45, (point_ms - anchor_ms) / max(1.0, duration * 4.0)),
        )
        points.append(
            (
                max(0, round(time_map.milliseconds_to_tick(point_ms))),
                anchor_order + relative,
                bytes([
                    0xB0 | channel,
                    SUSTAIN_PEDAL_CONTROLLER,
                    max(0, min(127, value)),
                ]),
                point_ms,
            )
        )
    return points


def _soften_pedal_stream_events(stream, *, down_ms, release_ms, step_ms):
    transitions = stream["transitions"]
    if not transitions:
        return []

    generated = []
    first_event = stream["events"][0]
    if (
        first_event[-1][2] < SUSTAIN_PEDAL_ON_THRESHOLD
        and first_event[0] <= transitions[0]["event"][0]
    ):
        generated.append(
            (
                first_event[0],
                first_event[1],
                first_event[2],
                bytes([0xB0 | stream["channel"], SUSTAIN_PEDAL_CONTROLLER, 0]),
                stream["time_map"].tick_to_milliseconds(first_event[0]),
            )
        )

    transition_times = [
        stream["time_map"].tick_to_milliseconds(transition["event"][0])
        for transition in transitions
    ]
    for index, transition in enumerate(transitions):
        if transition["is_reset"]:
            # Keep the original reset. Ramping a release around it could put
            # an engaged pedal value back after the receiver has reset it.
            continue
        center_ms = transition_times[index]
        duration = down_ms if transition["to"] == 1 else release_ms
        previous_center = transition_times[index - 1] if index > 0 else None
        next_center = (
            transition_times[index + 1]
            if index < len(transition_times) - 1
            else None
        )
        previous_reset = index > 0 and transitions[index - 1]["is_reset"]
        next_reset = index < len(transitions) - 1 and transitions[index + 1]["is_reset"]
        left_limit = (
            0.0 if previous_center is None else previous_center if previous_reset
            else (previous_center + center_ms) / 2.0
        )
        right_limit = (
            float("inf") if next_center is None else next_center if next_reset
            else (center_ms + next_center) / 2.0
        )
        start_ms = max(0.0, left_limit, center_ms - (duration / 2.0))
        end_ms = max(center_ms, min(right_limit, center_ms + (duration / 2.0)))
        anchor_order = transition["event"][2]
        threshold_event = (
            transition["event"][0],
            anchor_order,
            bytes([
                0xB0 | stream["channel"],
                SUSTAIN_PEDAL_CONTROLLER,
                64 if transition["to"] == 1 else 63,
            ]),
            center_ms,
        )

        if transition["to"] == 1:
            before_threshold = _make_pedal_ramp_half(
                start_ms=start_ms,
                end_ms=center_ms,
                start_value=0,
                end_value=63,
                time_map=stream["time_map"],
                step_ms=step_ms,
                anchor_ms=center_ms,
                anchor_order=anchor_order,
                channel=stream["channel"],
            )
            after_threshold = _make_pedal_ramp_half(
                start_ms=center_ms,
                end_ms=end_ms,
                start_value=64,
                end_value=127,
                time_map=stream["time_map"],
                step_ms=step_ms,
                anchor_ms=center_ms,
                anchor_order=anchor_order,
                channel=stream["channel"],
                include_start=False,
            )
        else:
            before_threshold = _make_pedal_ramp_half(
                start_ms=start_ms,
                end_ms=center_ms,
                start_value=127,
                end_value=64,
                time_map=stream["time_map"],
                step_ms=step_ms,
                anchor_ms=center_ms,
                anchor_order=anchor_order,
                channel=stream["channel"],
            )
            after_threshold = _make_pedal_ramp_half(
                start_ms=center_ms,
                end_ms=end_ms,
                start_value=63,
                end_value=0,
                time_map=stream["time_map"],
                step_ms=step_ms,
                anchor_ms=center_ms,
                anchor_order=anchor_order,
                channel=stream["channel"],
                include_start=False,
            )

        if before_threshold:
            last_tick, _last_order, last_raw, last_ms = before_threshold[-1]
            before_threshold[-1] = (last_tick, anchor_order - 0.001, last_raw, last_ms)
        track_index = transition["event"][1]
        bounds = (stream["port_sysex"], stream["track_sysex"][track_index])
        for tick, order, raw, point_ms in [*before_threshold, threshold_event, *after_threshold]:
            key = (tick, track_index, order)
            # Rounding and cross-track ordering must not move a ramp sample
            # through any adjacent threshold transition or controller reset.
            if index > 0 and key <= transitions[index - 1]["event"][:-1]:
                continue
            if index < len(transitions) - 1 and key >= transitions[index + 1]["event"][:-1]:
                continue
            # Preserve the original threshold. For interpolated points, use
            # serialization order even at the exact tick of an F0 or F7.
            if key != transition["event"][:-1] and any(
                bisect_right(starts, key) > bisect_right(ends, key) for starts, ends in bounds
            ):
                continue
            generated.append((tick, track_index, order, raw, point_ms))

    generated.sort(key=lambda item: (item[4], item[0], item[1], item[2]))
    cleaned = []
    for event in generated:
        if cleaned:
            previous = cleaned[-1]
            if (
                previous[0] == event[0]
                and previous[1] == event[1]
                and previous[3] == event[3]
                and abs(previous[2] - event[2]) < 0.00001
            ):
                continue
        cleaned.append(event)
    return [(tick, track, order, raw) for tick, track, order, raw, _point_ms in cleaned]


def _soften_binary_sustain_pedal_streams(
    track_event_groups,
    *,
    format_type,
    division,
    down_ms,
    release_ms,
    step_ms=DEFAULT_PEDAL_RAMP_STEP_MS,
):
    down_ms, release_ms, step_ms = _normalized_pedal_softening_options(
        down_ms,
        release_ms,
        step_ms,
    )
    time_maps = _pedal_softening_time_maps(
        format_type,
        division,
        track_event_groups,
    )
    streams = _pedal_softening_streams(track_event_groups, time_maps, format_type)
    binary_streams = [
        stream for stream in streams if stream["classification"] == "binary"
    ]
    if not binary_streams:
        return False

    removed = {event for stream in binary_streams for event in stream["events"]}
    routed_tracks = [[] for _ in track_event_groups]
    for event, port in _events_with_midi_ports(_merge_track_event_groups(track_event_groups)):
        if event not in removed:
            tick, track, order, raw = event
            routed_tracks[track].append((tick, order, raw, port))
    for stream in binary_streams:
        for tick, track, order, raw in _soften_pedal_stream_events(
            stream, down_ms=down_ms, release_ms=release_ms, step_ms=step_ms,
        ):
            routed_tracks[track].append((tick, order, raw, stream["port"]))

    for track_info, events in zip(track_event_groups, routed_tracks):
        rebuilt = []
        output_port = 0
        for tick, _order, raw, port in sorted(events, key=lambda event: event[:2]):
            explicit_port = _midi_port_number(raw)
            if explicit_port is not None:
                output_port = explicit_port
            elif raw and raw[0] != 0xFF and output_port != port:
                # Ramp points may extend across a track's port switch. Restore
                # each original or generated message's receiver before writing.
                rebuilt.append((tick, len(rebuilt), b"\xFF\x21\x01" + bytes([port])))
                output_port = port
            rebuilt.append((tick, len(rebuilt), raw))
        track_info["events"] = rebuilt
    return True


def _build_raw_midi_track(events, end_tick=0):
    track = bytearray()
    prev_tick = 0
    for abs_tick, order, raw in sorted(events, key=lambda item: (item[0], item[1])):
        if abs_tick < prev_tick:
            raise ValueError("MIDI events are out of order.")
        track.extend(_encode_vlq(abs_tick - prev_tick))
        track.extend(raw)
        prev_tick = abs_tick

    close_tick = max(prev_tick, int(end_tick or 0))
    track.extend(_encode_vlq(close_tick - prev_tick))
    track.extend(b"\xFF\x2F\x00")
    return bytes(track)


def _read_track_event_groups(midi_bytes, track_chunks):
    track_event_groups = []
    max_end_tick = 0
    for chunk in track_chunks:
        track_data = midi_bytes[chunk["data_start"]:chunk["data_end"]]
        events, end_tick = _parse_track_events(track_data)
        track_event_groups.append({"events": list(events), "end_tick": end_tick})
        max_end_tick = max(max_end_tick, end_tick)
    return track_event_groups, max_end_tick


def _merge_track_event_groups(track_event_groups):
    merged = []
    for track_index, track_info in enumerate(track_event_groups):
        for abs_tick, order, raw in track_info["events"]:
            merged.append((abs_tick, track_index, order, raw))
    merged.sort(key=lambda item: (item[0], item[1], item[2]))
    return merged


def _replace_track_event_groups_from_merged(track_event_groups, merged_events):
    grouped = [[] for _ in track_event_groups]
    for abs_tick, track_index, order, raw in merged_events:
        if track_index < 0 or track_index >= len(grouped):
            raise ValueError("Pedal transform produced an invalid MIDI track index.")
        grouped[track_index].append((abs_tick, order, raw))
    for track_index, events in enumerate(grouped):
        track_event_groups[track_index]["events"] = events


def _rebuild_midi_with_track_event_groups(midi_bytes, header_end, chunks, track_event_groups):
    rebuilt = bytearray(midi_bytes[:header_end])
    track_index = 0
    for chunk in chunks:
        if chunk["id"] == b"MTrk":
            track_info = track_event_groups[track_index]
            track_data = _build_raw_midi_track(
                track_info["events"],
                end_tick=track_info["end_tick"],
            )
            rebuilt.extend(b"MTrk")
            rebuilt.extend(len(track_data).to_bytes(4, "big"))
            rebuilt.extend(track_data)
            track_index += 1
            continue
        rebuilt.extend(midi_bytes[chunk["start"]:chunk["data_end"]])

    trailing_start = chunks[-1]["data_end"] if chunks else header_end
    rebuilt.extend(midi_bytes[trailing_start:])
    return bytes(rebuilt)


def apply_pedal_compatibility_to_midi_bytes(
    midi_bytes,
    *,
    repair_disklavier_pedal=False,
    binary_pedal=False,
    pedal_cleanup=False,
    virtual_piano_roll_pedal=False,
    soften_sustain_pedal=False,
    pedal_down_ms=100,
    pedal_release_ms=180,
    pedal_ramp_step_ms=DEFAULT_PEDAL_RAMP_STEP_MS,
):
    if not (
        repair_disklavier_pedal
        or binary_pedal
        or pedal_cleanup
        or virtual_piano_roll_pedal
        or soften_sustain_pedal
    ):
        return midi_bytes, False

    if binary_pedal and soften_sustain_pedal:
        raise ValueError(
            "Pedal softening cannot be combined with conversion to on/off pedal values."
        )

    header_end, format_type, _, chunks = _parse_midi_chunks(midi_bytes)
    if soften_sustain_pedal and format_type not in (0, 1, 2):
        raise ValueError(f"MIDI format {format_type} is not a Standard MIDI File type.")
    if format_type == 2 and (
        repair_disklavier_pedal
        or binary_pedal
        or pedal_cleanup
        or virtual_piano_roll_pedal
    ):
        raise ValueError("MIDI format 2 files are not supported for pedal compatibility utilities.")

    track_chunks = [chunk for chunk in chunks if chunk["id"] == b"MTrk"]
    if not track_chunks:
        raise ValueError("No track chunks were found in this MIDI file.")

    track_event_groups, max_end_tick = _read_track_event_groups(midi_bytes, track_chunks)
    merged_events = _merge_track_event_groups(track_event_groups)
    changed = False

    if repair_disklavier_pedal:
        merged_events, normalization_changed = _normalize_disklavier_merged_events(merged_events)
        changed = changed or normalization_changed

    if binary_pedal or pedal_cleanup:
        merged_events, pedal_options_changed = apply_pedal_controller_options_to_midi_events(
            merged_events,
            binary_pedal=binary_pedal,
            pedal_cleanup=pedal_cleanup,
            end_tick=max_end_tick,
        )
        changed = changed or pedal_options_changed

    if virtual_piano_roll_pedal:
        merged_events, pedal_note_changed = add_virtual_piano_roll_pedal_notes_to_midi_events(
            merged_events,
            end_tick=max_end_tick,
        )
        changed = changed or pedal_note_changed

    if changed:
        _replace_track_event_groups_from_merged(track_event_groups, merged_events)

    if soften_sustain_pedal:
        division = int.from_bytes(midi_bytes[12:14], "big")
        softening_changed = _soften_binary_sustain_pedal_streams(
            track_event_groups,
            format_type=format_type,
            division=division,
            down_ms=pedal_down_ms,
            release_ms=pedal_release_ms,
            step_ms=pedal_ramp_step_ms,
        )
        changed = changed or softening_changed

    if not changed:
        return midi_bytes, False

    rebuilt = _rebuild_midi_with_track_event_groups(midi_bytes, header_end, chunks, track_event_groups)
    return rebuilt, rebuilt != midi_bytes


def apply_pedal_compatibility_to_midi_path(
    source_path,
    dest_path,
    *,
    repair_disklavier_pedal=False,
    binary_pedal=False,
    pedal_cleanup=False,
    virtual_piano_roll_pedal=False,
    soften_sustain_pedal=False,
    pedal_down_ms=100,
    pedal_release_ms=180,
    pedal_ramp_step_ms=DEFAULT_PEDAL_RAMP_STEP_MS,
):
    if not os.path.isfile(source_path):
        raise ValueError("File does not exist.")

    with open(source_path, "rb") as handle:
        midi_bytes = handle.read()

    converted_bytes, changed = apply_pedal_compatibility_to_midi_bytes(
        midi_bytes,
        repair_disklavier_pedal=repair_disklavier_pedal,
        binary_pedal=binary_pedal,
        pedal_cleanup=pedal_cleanup,
        virtual_piano_roll_pedal=virtual_piano_roll_pedal,
        soften_sustain_pedal=soften_sustain_pedal,
        pedal_down_ms=pedal_down_ms,
        pedal_release_ms=pedal_release_ms,
        pedal_ramp_step_ms=pedal_ramp_step_ms,
    )
    if not changed:
        return False

    temp_path = f"{dest_path}.aps_pedal_{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_path, "wb") as handle:
            handle.write(converted_bytes)
        os.replace(temp_path, dest_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    return True


def _channel1_acoustic_grand_event():
    return bytes([0xC0 | DISKLAVIER_PIANO_CHANNEL, DISKLAVIER_ACOUSTIC_GRAND_PROGRAM])


def _disklavier_normalized_event_dedupe_key(abs_tick, raw):
    """Identify the state being set, so a new value replaces the previous one."""
    if not raw or not (0x80 <= raw[0] <= 0xEF):
        return None
    status = raw[0] & 0xF0
    channel = raw[0] & 0x0F
    if (
        len(raw) >= 3
        and status == 0xB0
        and channel == DISKLAVIER_PIANO_CHANNEL
        and raw[1] in DISKLAVIER_PEDAL_CONTROLLERS
    ):
        return abs_tick, raw[0], raw[1]
    if status == 0xC0 and channel == DISKLAVIER_PIANO_CHANNEL:
        return abs_tick, raw[0]
    return None


def _normalize_disklavier_merged_events(merged_events):
    normalized = []
    changed = False
    first_notes_by_port = {}
    legacy_note_ports = set()
    channel1_pedal_ports = set()

    for event, port in _events_with_midi_ports(merged_events):
        raw = event[-1]
        if _is_channel1_note_on(raw):
            first_notes_by_port.setdefault(port, event[:-1])
        if is_disklavier_channel_note_event(raw, DISKLAVIER_LEGACY_PEDAL_CHANNEL):
            legacy_note_ports.add(port)
        if _is_pedal_controller(raw, DISKLAVIER_PIANO_CHANNEL):
            channel1_pedal_ports.add(port)

    # Tracks routed to the same port share a performance; other destinations
    # must neither enable nor suppress its legacy pedal repair.
    legacy_pedal_ports = (
        set(first_notes_by_port) - legacy_note_ports - channel1_pedal_ports
    )
    routed_pedal_values = {}
    for event, port, system_reset in _events_with_midi_resets(merged_events):
        abs_tick, track_index, order, raw = event
        should_remap_legacy_pedal = port in legacy_pedal_ports
        if should_remap_legacy_pedal:
            normalized_raw, event_changed = normalize_disklavier_raw_midi_event(raw)
            changed = changed or event_changed
            if event_changed:
                routed_pedal_values.setdefault(port, {})[raw[1]] = raw[2]
            elif system_reset:
                routed_pedal_values.pop(port, None)
        else:
            normalized_raw = raw
        normalized.append((abs_tick, track_index, order, normalized_raw))
        if (
            should_remap_legacy_pedal
            and len(raw) >= 3
            and raw[0] == (0xB0 | DISKLAVIER_LEGACY_PEDAL_CHANNEL)
            and raw[1] == MIDI_RESET_ALL_CONTROLLERS
        ):
            # Keep the source reset and carry its pedal releases to the piano.
            # Equal ordering keys place these releases immediately after CC121.
            for controller, value in routed_pedal_values.pop(port, {}).items():
                if value:
                    release = bytes([0xB0 | DISKLAVIER_PIANO_CHANNEL, controller, 0])
                    normalized.append((abs_tick, track_index, order, release))
                    changed = True

    missing_program_ports = set(first_notes_by_port)
    for event, port in _events_with_midi_ports(normalized):
        if (port in missing_program_ports and _is_channel1_program_change(event[-1])
                and event[:-1] < first_notes_by_port[port]):
            missing_program_ports.remove(port)
    if missing_program_ports:
        normalized.extend(_piano_program_initializations(
            normalized, required_ports=missing_program_ports,
        ))
        changed = True

    deduped = []
    last_channel_events = {}
    for event, port in _events_with_midi_ports(normalized):
        abs_tick, _, _, raw = event
        key = _disklavier_normalized_event_dedupe_key(abs_tick, raw)
        if key is not None:
            key = (port, *key)
            if last_channel_events.get(key) == raw:
                changed = True
                continue
            last_channel_events[key] = raw
        elif raw and (
            raw[0] in (0xF0, 0xF7)
            or raw == b"\xFF"
            or (
                0x80 <= raw[0] <= 0xEF
                and (raw[0] & 0x0F) == DISKLAVIER_PIANO_CHANNEL
            )
        ):
            # Notes, bank/channel-mode changes and device messages can make a
            # repeated value meaningful. Treat them as conservative barriers;
            # metadata and other channels do not affect this piano state.
            last_channel_events.clear()
        deduped.append(event)

    return deduped, changed


def _remap_merged_events_to_piano_channel0(merged_events):
    merged_events, changed = _expand_channel_note_terminations(merged_events)
    merged_events, reset_changed = _expand_channel_controller_resets(merged_events)
    changed = changed or reset_changed
    remapped = []
    keep_programs = _has_routed_piano_programs(merged_events)

    for abs_tick, track_index, order, raw in merged_events:
        if not raw or not (0x80 <= raw[0] <= 0xEF):
            remapped.append((abs_tick, track_index, order, raw))
            continue

        message_type = raw[0] & 0xF0
        channel = raw[0] & 0x0F
        # Source resets and note terminations have already been expanded.
        # Only CC120 commands proven safe by the source-channel pass survive.
        if message_type == 0xB0 and len(raw) >= 3:
            if raw[1] in (
                MIDI_BANK_SELECT_CONTROLLERS | MIDI_CHANNEL_MODE_CONTROLLERS
            ) - {MIDI_ALL_SOUND_OFF_CONTROLLER}:
                changed = True
                continue

        # Replace source programs with tick-zero piano selection on every
        # destination that receives notes after the stream is remapped.
        if message_type == 0xC0 and not keep_programs:
            changed = True
            continue

        remapped_raw = bytes([message_type | DISKLAVIER_PIANO_CHANNEL]) + raw[1:]
        changed = changed or channel != DISKLAVIER_PIANO_CHANNEL
        remapped.append((abs_tick, track_index, order, remapped_raw))

    programs = [] if keep_programs else _piano_program_initializations(remapped)
    if programs:
        remapped.extend(programs)
        changed = True

    remapped.sort(key=lambda item: (item[0], item[1], item[2]))
    return remapped, changed


def _validate_type0_sysex_packets(events):
    """Keep split SysEx on one source track and port in serialization order.

    Unlike E-SEQ, SMF can retain arbitrary standalone F7 escape packets and
    non-transmitted metadata (including tempo/meter) between SysEx packets.
    Only an unfinished F0 gives a subsequent F7 its continuation meaning.
    """
    pending = None
    for event, port in _events_with_midi_ports(events):
        tick, track_index, _order, raw = event
        status = raw[0]
        if pending is not None:
            source_track, source_port, start_tick = pending
            reason = None
            if status == 0xFF:
                # Explicit declarations are serialized even when their source
                # track has no transmitted event at this tick.
                explicit_port = _midi_port_number(raw)
                if explicit_port is not None and explicit_port != source_port:
                    reason = "a MIDI port change interrupts the unfinished message"
            elif status != 0xF7:
                reason = "an intervening MIDI event interrupts the unfinished message"
            elif track_index != source_track:
                reason = "an F7 packet from another track would become its continuation"
            elif port != source_port:
                # The writer would insert a port declaration before this F7.
                reason = "the continuation uses a different MIDI port"
            if reason is not None:
                raise ValueError(
                    "Cannot preserve SysEx packet boundaries in Type 0: "
                    f"{reason} (track {track_index + 1}, tick {tick}; "
                    f"SysEx started in track {source_track + 1}, "
                    f"port {source_port}, tick {start_tick})."
                )

        if status not in (0xF0, 0xF7):
            continue
        if status == 0xF7 and pending is None:
            # Standalone escapes are opaque wire bytes, not unfinished F0s.
            continue
        length, payload_start = _parse_vlq(raw, 1, len(raw))
        if length and raw[payload_start + length - 1] == 0xF7:
            pending = None
        elif pending is None:
            pending = (track_index, port, tick)

    if pending is not None:
        source_track, source_port, start_tick = pending
        raise ValueError(
            "Cannot preserve SysEx packet boundaries in Type 0: "
            f"the message in track {source_track + 1}, port {source_port}, "
            f"tick {start_tick} is missing its terminating F7."
        )


def _convert_midi_bytes_to_type0(
    midi_bytes,
    *,
    normalize_disklavier=False,
    remap_all_instruments_to_channel0=False,
    overlap_handler=None,
):
    header_end, format_type, _, chunks = _parse_midi_chunks(midi_bytes)
    track_chunks = [chunk for chunk in chunks if chunk["id"] == b"MTrk"]

    if (
        format_type == 0
        and not normalize_disklavier
        and not remap_all_instruments_to_channel0
    ):
        return midi_bytes, False
    if format_type == 2:
        raise ValueError("MIDI format 2 files are not supported for Type 0 conversion.")
    if not track_chunks:
        raise ValueError("No track chunks were found in this MIDI file.")

    merged_events = []
    max_end_tick = 0
    for track_index, chunk in enumerate(track_chunks):
        track_data = midi_bytes[chunk["data_start"]:chunk["data_end"]]
        events, end_tick = _parse_track_events(track_data)
        if end_tick > max_end_tick:
            max_end_tick = end_tick
        track_events = [(abs_tick, track_index, order, raw)
                        for abs_tick, order, raw in events]
        _validate_type0_sysex_packets(track_events)
        merged_events.extend(track_events)

    merged_events.sort(key=lambda item: (item[0], item[1], item[2]))
    changed = format_type != 0
    if remap_all_instruments_to_channel0:
        if overlap_handler is not None:
            # The resolver uses this module's event helpers; import only after
            # initialization to avoid a circular module dependency.
            from .piano_overlap import resolve_note_overlaps
            merged_events, = resolve_note_overlaps(
                [(merged_events, (max_end_tick, 0, 0, b""), True)],
                choose_mode=overlap_handler,
            )
        # Resolve source resets before changing channel identities. Normalize
        # afterward so deduplication sees every change on the final channel.
        merged_events, remap_changed = _remap_merged_events_to_piano_channel0(merged_events)
        changed = changed or remap_changed
    if normalize_disklavier:
        merged_events, normalization_changed = _normalize_disklavier_merged_events(merged_events)
        changed = changed or normalization_changed

    if not changed:
        return midi_bytes, False

    # Check after remapping/normalization too: generated channel messages and
    # routing declarations must not interrupt a previously valid packet run.
    _validate_type0_sysex_packets(merged_events)

    merged_track = bytearray()
    prev_tick = 0
    output_port = 0
    for event, port in _events_with_midi_ports(merged_events):
        abs_tick, _, _, raw = event
        explicit_port = _midi_port_number(raw)
        if explicit_port is not None:
            output_port = explicit_port
        elif raw and raw[0] != 0xFF and port != output_port:
            # MIDI Port metadata is track-local in the source. Once tracks
            # are flattened, restore the destination before its next message.
            merged_track.extend(_encode_vlq(abs_tick - prev_tick))
            merged_track.extend(b"\xFF\x21\x01" + bytes([port]))
            prev_tick = abs_tick
            output_port = port
        merged_track.extend(_encode_vlq(abs_tick - prev_tick))
        merged_track.extend(raw)
        prev_tick = abs_tick

    merged_track.extend(_encode_vlq(max_end_tick - prev_tick))
    merged_track.extend(b"\xFF\x2F\x00")
    merged_chunk = b"MTrk" + len(merged_track).to_bytes(4, "big") + bytes(merged_track)

    header = bytearray(midi_bytes[:header_end])
    header[8:10] = (0).to_bytes(2, "big")
    header[10:12] = (1).to_bytes(2, "big")

    rebuilt = bytearray(header)
    inserted_track = False
    for chunk in chunks:
        chunk_bytes = midi_bytes[chunk["start"]:chunk["data_end"]]
        if chunk["id"] == b"MTrk":
            if not inserted_track:
                rebuilt.extend(merged_chunk)
                inserted_track = True
            continue
        rebuilt.extend(chunk_bytes)

    trailing_start = chunks[-1]["data_end"] if chunks else header_end
    rebuilt.extend(midi_bytes[trailing_start:])
    return bytes(rebuilt), True


def _unique_abs_paths(file_paths):
    seen = set()
    unique = []
    for path in file_paths:
        abs_path = os.path.abspath(path)
        key = os.path.normcase(abs_path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(abs_path)
    return unique


def convert_midi_file_to_type0_path(
    source_path,
    dest_path,
    *,
    normalize_disklavier=False,
    remap_all_instruments_to_channel0=False,
    overlap_handler=None,
):
    if not os.path.isfile(source_path):
        raise ValueError("File does not exist.")

    with open(source_path, "rb") as handle:
        midi_bytes = handle.read()

    converted_bytes, changed = _convert_midi_bytes_to_type0(
        midi_bytes,
        normalize_disklavier=normalize_disklavier,
        remap_all_instruments_to_channel0=remap_all_instruments_to_channel0,
        overlap_handler=overlap_handler,
    )
    if not changed:
        return False

    temp_path = f"{dest_path}.aps_type0_{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_path, "wb") as handle:
            handle.write(converted_bytes)
        os.replace(temp_path, dest_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    return True


def convert_midi_files_to_type0(
    file_paths,
    create_backups=False,
    backup_path_builder=None,
    *,
    normalize_disklavier=False,
    remap_all_instruments_to_channel0=False,
):
    unique_paths = _unique_abs_paths(file_paths)

    converted = []
    unchanged = []
    backups_created = []
    failed = []

    backup_paths = {}
    if create_backups:
        try:
            backup_paths = dict(plan_file_backups(
                unique_paths, backup_path_builder=backup_path_builder,
            ))
        except Exception as exc:
            # A custom builder can fail late; refuse the whole batch before
            # publishing any conversions or creating any backups.
            return Type0ConversionResult([], [], [], [
                (path, f"Backup planning failed: {exc}") for path in unique_paths
            ])

    for file_path in unique_paths:
        if not os.path.isfile(file_path):
            failed.append((file_path, "File does not exist."))
            continue

        try:
            with open(file_path, "rb") as handle:
                midi_bytes = handle.read()

            converted_bytes, changed = _convert_midi_bytes_to_type0(
                midi_bytes,
                normalize_disklavier=normalize_disklavier,
                remap_all_instruments_to_channel0=remap_all_instruments_to_channel0,
            )
            if not changed:
                unchanged.append(file_path)
                continue

            if create_backups:
                backup_path = backup_paths[file_path]
                copy_file_backup(file_path, backup_path)
                backups_created.append(backup_path)

            temp_path = f"{file_path}.aps_type0_{uuid.uuid4().hex}.tmp"
            try:
                with open(temp_path, "wb") as handle:
                    handle.write(converted_bytes)
                os.replace(temp_path, file_path)
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)

            converted.append(file_path)
        except Exception as exc:
            failed.append((file_path, str(exc)))

    return Type0ConversionResult(
        converted=converted,
        unchanged=unchanged,
        backups_created=backups_created,
        failed=failed,
    )
