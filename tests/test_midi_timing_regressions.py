"""Timing agrees across inspection, actual built-in WAVs, output and seeking."""

from array import array
import struct
import wave

import pytest

from aps_midi_prep_tool_app import main_window
from aps_midi_prep_tool_app.midi_timing import MidiTimeMap
from aps_midi_prep_tool_app.midi_type0_converter import _encode_vlq
from aps_midi_prep_tool_app.preview_audio_cache import PreviewAudioCache


def midi(division, tracks):
    chunks = []
    for events in tracks:
        data, previous = bytearray(), 0
        for tick, raw in events:
            data.extend(_encode_vlq(tick - previous) + raw)
            previous = tick
        data.extend(b"\x00\xff\x2f\x00")
        chunks.append(b"MTrk" + len(data).to_bytes(4, "big") + data)
    return struct.pack(">4sIHHH", b"MThd", 6, int(len(tracks) > 1), len(tracks), division) + b"".join(chunks)


def render(data, tmp_path, monkeypatch):
    inspection = main_window._inspect_midi_bytes(data)
    monkeypatch.setattr(main_window, "_find_preview_soundfont", lambda: "")
    monkeypatch.setattr(main_window, "_find_fluidsynth_command", lambda: "")
    monkeypatch.setattr(main_window, "_preview_audio_cache", lambda: PreviewAudioCache(tmp_path / "cache"))
    output = tmp_path / "preview.wav"
    worker = main_window.MidiPreviewRenderWorker(data, inspection["notes"], inspection["duration"], str(output))
    errors = []
    worker.previewFailed.connect(errors.append)
    worker.run()
    assert not errors
    with wave.open(str(output), "rb") as wav:
        rate = wav.getframerate()
        samples = array("h", wav.readframes(wav.getnframes()))
    return inspection, rate, samples


@pytest.mark.parametrize("frame_code,ticks,seconds", [(24, 1920, 2), (25, 2000, 2), (29, 2400, 2.002), (30, 2400, 2)])
def test_all_smpte_rates_ignore_tempos_and_agree_with_render(tmp_path, monkeypatch, frame_code, ticks, seconds):
    division = ((256 - frame_code) << 8) | 40
    data = midi(division, [[(0, b"\x90\x3c\x64"),
                            (20, b"\xff\x51\x03\x01\x86\xa0"),
                            (ticks, b"\x80\x3c\x00")]])
    source = tmp_path / "source.mid"
    source.write_bytes(data)
    inspection, rate, samples = render(source.read_bytes(), tmp_path, monkeypatch)
    assert inspection["notes"][0]["end_sec"] == pytest.approx(seconds)
    assert inspection["duration"] == pytest.approx(seconds)
    assert "Duration: 0:02" in inspection["metadata_text"]
    assert len(samples) / rate == pytest.approx(seconds, abs=1 / rate)
    assert max(abs(value) for value in samples[int(rate):int(rate * 1.1)]) > 100
    assert main_window._midi_output_events(data)[-1][0] == pytest.approx(seconds)
    assert main_window._midi_tick_for_seconds(data, seconds / 2) == ticks // 2
    assert source.read_bytes() == data


def test_drop_frame_rate_does_not_accumulate_rounded_fps_error():
    time_map = MidiTimeMap(0xE350, [])
    assert time_map.tick_to_milliseconds(240000) == pytest.approx(100100, abs=1e-8)
    assert time_map.milliseconds_to_tick(100100) == pytest.approx(240000, abs=1e-8)


@pytest.mark.parametrize("release_first", [False, True])
def test_cross_track_release_pairs_chronologically_and_wav_is_quiet_after_release(tmp_path, monkeypatch, release_first):
    attack = [(120, b"\x90\x3c\x64")]
    release = [(240, b"\x80\x3c\x00")]
    tracks = [release, attack] if release_first else [attack, release]
    data = midi(480, tracks)
    inspection, rate, samples = render(data, tmp_path, monkeypatch)
    note, = inspection["notes"]
    assert note["start_sec"] == .125 and note["end_sec"] == .25
    assert note["track"] == (2 if release_first else 1)
    assert max(abs(value) for value in samples[int(rate * .15):int(rate * .2)]) > 100
    assert not any(samples[int(rate * .3):int(rate * .4)])


def test_short_notes_are_not_extended_by_inspection():
    data = midi(480, [[(0, b"\x90\x3c\x64"), (12, b"\x80\x3c\x00")]])
    assert main_window._inspect_midi_bytes(data)["notes"][0]["end_sec"] == .0125
