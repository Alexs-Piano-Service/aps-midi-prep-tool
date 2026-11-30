"""A single-destination E-SEQ stream must not merge independent MIDI ports."""

import struct

import pytest

from aps_midi_prep_tool_app import eseq_converter, eseq_legacy
from aps_midi_prep_tool_app.midi_type0_converter import _encode_vlq


def _port(number):
    return b"\xff\x21\x01" + bytes([number])


def _midi(*tracks):
    chunks = []
    for events in tracks:
        data = bytearray()
        previous = 0
        for tick, raw in events:
            data.extend(_encode_vlq(tick - previous))
            data.extend(raw)
            previous = tick
        data.extend(b"\x00\xff\x2f\x00")
        chunks.append(b"MTrk" + len(data).to_bytes(4, "big") + data)
    return struct.pack(">4sIHHH", b"MThd", 6, int(len(tracks) > 1), len(tracks), 480) + b"".join(chunks)


def _notes(port=7, channel=0):
    return [(0, _port(port)), (0, bytes([0x90 | channel, 60, 80])),
            (960, bytes([0x80 | channel, 60, 0]))]


@pytest.mark.parametrize("timing_policy", ["preserve", "mid2eseq", "auto"])
@pytest.mark.parametrize("message", [
    pytest.param(b"\xb0\x78\x00", id="all-sound-off"),
    pytest.param(b"\xb0\x40\x7f", id="sustain"),
    pytest.param(b"\xc0\x05", id="program"),
    pytest.param(b"\x90\x40\x50", id="note-on"),
    pytest.param(b"\x80\x40\x00", id="note-off"),
    pytest.param(b"\xa0\x3c\x50", id="poly-pressure"),
    pytest.param(b"\xd0\x50", id="channel-pressure"),
    pytest.param(b"\xe0\x00\x50", id="pitch-bend"),
    pytest.param(b"\xf0\x05\x7e\x7f\x09\x01\xf7", id="gm-reset"),
])
def test_another_ports_messages_cannot_join_the_piano_destination(timing_policy, message):
    # CC120 on port 8 at 250 ms must never mute port 7's one-second note.
    source = _midi(_notes(), [(0, _port(8)), (240, message)])

    with pytest.raises(eseq_converter.EseqConversionError, match=r"multiple MIDI ports \(7, 8\)") as error:
        eseq_converter.convert_midi_bytes_to_eseq_bytes(source, timing_policy=timing_policy)

    assert "one MIDI destination" in str(error.value)
    assert "independent notes and controllers" in str(error.value)
    assert "Export each port separately" in str(error.value)


@pytest.mark.parametrize("timing_policy", ["preserve", "mid2eseq", "auto"])
@pytest.mark.parametrize("tracks,ports", [
    pytest.param([_notes(), [(240, b"\xb0\x78\x00")]], "0, 7", id="other-track-default-port"),
    pytest.param([[(0, b"\x90\x3c\x50"), (240, _port(7)),
                   (960, b"\x80\x3c\x00")]], "0, 7", id="declaration-only-affects-later-events"),
    pytest.param([[(0, _port(7)), (0, b"\x90\x3c\x50"), (240, _port(8)),
                   (240, b"\xb0\x78\x00"), (960, _port(7)),
                   (960, b"\x80\x3c\x00")]], "7, 8", id="mid-track-port-change"),
])
def test_port_scope_and_mid_track_changes_are_checked(timing_policy, tracks, ports):
    with pytest.raises(eseq_converter.EseqConversionError) as error:
        eseq_converter.convert_midi_bytes_to_eseq_bytes(_midi(*tracks), timing_policy=timing_policy)
    assert f"multiple MIDI ports ({ports})" in str(error.value)


@pytest.mark.parametrize("timing_policy", ["preserve", "mid2eseq", "auto"])
def test_one_used_port_with_multiple_channels_and_unused_port_metadata_can_convert(timing_policy):
    unused = [(0, _port(8)), (0, b"\xff\x03\x04Info"), (120, _port(9))]
    ending = [(960, _port(12)), (960, b"\xff\x01\x04Done")]
    source = _midi(_notes(7) + ending, _notes(7, channel=1), unused)
    equivalent = _midi(_notes(0) + ending, _notes(0, channel=1), unused)

    output = eseq_converter.convert_midi_bytes_to_eseq_bytes(source, timing_policy=timing_policy)
    assert output == eseq_converter.convert_midi_bytes_to_eseq_bytes(
        equivalent, timing_policy=timing_policy,
    )
    assert sum(raw[0] & 0xF0 == 0x90 and raw[2] > 0
               for _tick, _order, raw in eseq_converter.parse_eseq_bytes(output).events) == 2


@pytest.mark.parametrize("timing_policy", ["preserve", "mid2eseq", "auto"])
@pytest.mark.parametrize("existing_output", [False, True])
def test_multiport_rejection_preserves_source_and_destination(tmp_path, timing_policy, existing_output):
    source = tmp_path / "PORTS.MID"
    original = _midi(_notes(), [(0, _port(8)), (240, b"\xb0\x78\x00")])
    source.write_bytes(original)
    destination = tmp_path / "PORTS.FIL"
    previous = b"Previous customer song"
    if existing_output:
        destination.write_bytes(previous)

    with pytest.raises(eseq_converter.EseqConversionError, match="multiple MIDI ports"):
        eseq_converter.convert_midi_file_to_eseq_path(source, destination, timing_policy=timing_policy)

    assert source.read_bytes() == original
    assert destination.exists() is existing_output
    if existing_output:
        assert destination.read_bytes() == previous
    assert set(tmp_path.iterdir()) == ({source, destination} if existing_output else {source})


@pytest.mark.parametrize("timing_policy", ["preserve", "mid2eseq"])
def test_multiport_rejection_precedes_either_timing_writer(monkeypatch, timing_policy):
    def unexpected_writer(*_args, **_kwargs):
        pytest.fail("Timing generation started before routing was validated")

    monkeypatch.setattr(eseq_converter, "_build_time_signature_markers", unexpected_writer)
    monkeypatch.setattr(eseq_legacy, "build_legacy_eseq_bytes", unexpected_writer)
    with pytest.raises(eseq_converter.EseqConversionError, match="multiple MIDI ports"):
        eseq_converter.convert_midi_bytes_to_eseq_bytes(
            _midi(_notes(), [(0, _port(8)), (240, b"\xb0\x78\x00")]), timing_policy=timing_policy,
        )


def test_direct_legacy_writer_also_rejects_multiple_used_ports():
    events = [(0, 0, 0, _port(7)), (0, 0, 1, b"\x90\x3c\x50"),
              (0, 1, 0, _port(8)), (240, 1, 1, b"\xb0\x78\x00")]
    with pytest.raises(eseq_converter.EseqConversionError, match="multiple MIDI ports"):
        eseq_legacy.build_legacy_eseq_bytes(events, 480, title="Independent destinations")


def test_clavinova_container_also_has_only_one_destination():
    with pytest.raises(eseq_converter.EseqConversionError, match="multiple MIDI ports"):
        eseq_converter.convert_midi_bytes_to_eseq_bytes(
            _midi(_notes(), [(0, _port(8)), (240, b"\xb0\x78\x00")]),
            container_variant="clavinova_mda", timing_policy="preserve",
        )


@pytest.mark.parametrize("timing_policy", ["preserve", "mid2eseq", "auto"])
@pytest.mark.parametrize("payload", [b"", b"\x07\x08"])
def test_malformed_port_declarations_cannot_be_ignored(timing_policy, payload):
    source = _midi([(0, b"\xff\x21" + bytes([len(payload)]) + payload),
                    (0, b"\x90\x3c\x50"), (960, b"\x80\x3c\x00")])
    with pytest.raises(eseq_converter.EseqConversionError, match="Invalid MIDI port"):
        eseq_converter.convert_midi_bytes_to_eseq_bytes(source, timing_policy=timing_policy)
