"""Shared PPQN and SMPTE time conversion for inspection, playback and edits."""

from bisect import bisect_right

DEFAULT_MIDI_TEMPO_US = 500000


class MidiTimeMap:
    def __init__(self, division, tempo_events):
        self.division = int(division) & 0xFFFF
        self.smpte = bool(self.division & 0x8000)
        self.segment_ticks = []
        self.segment_milliseconds = []
        self.segment_tempos = []

        if self.smpte:
            raw_frames = (self.division >> 8) & 0xFF
            signed_frames = raw_frames - 0x100 if raw_frames >= 0x80 else raw_frames
            frame_code = abs(signed_frames)
            frames_per_second = {24: 24, 25: 25, 29: 30000 / 1001, 30: 30}.get(frame_code)
            ticks_per_frame = self.division & 0xFF
            if not frames_per_second or not ticks_per_frame:
                raise ValueError("The MIDI file contains an invalid SMPTE time division.")
            self.ticks_per_second = frames_per_second * ticks_per_frame
            return

        self.ppqn = self.division & 0x7FFF
        if not self.ppqn:
            raise ValueError("The MIDI file contains an invalid time division of zero.")

        tempo_by_tick = {}
        for tick, track_index, order, tempo in sorted(
            tempo_events,
            key=lambda item: (item[0], item[1], item[2]),
        ):
            tempo_by_tick[int(tick)] = int(tempo)

        current_tick = 0
        current_milliseconds = 0.0
        current_tempo = tempo_by_tick.get(0, DEFAULT_MIDI_TEMPO_US)
        self.segment_ticks.append(0)
        self.segment_milliseconds.append(0.0)
        self.segment_tempos.append(current_tempo)

        for tick in sorted(value for value in tempo_by_tick if value > 0):
            current_milliseconds += (
                (tick - current_tick) * current_tempo / self.ppqn / 1000.0
            )
            current_tick = tick
            current_tempo = tempo_by_tick[tick]
            self.segment_ticks.append(current_tick)
            self.segment_milliseconds.append(current_milliseconds)
            self.segment_tempos.append(current_tempo)

    def tick_to_milliseconds(self, tick):
        safe_tick = max(0.0, float(tick or 0))
        if self.smpte:
            return safe_tick * 1000.0 / self.ticks_per_second
        index = max(0, bisect_right(self.segment_ticks, safe_tick) - 1)
        return self.segment_milliseconds[index] + (
            (safe_tick - self.segment_ticks[index])
            * self.segment_tempos[index]
            / self.ppqn
            / 1000.0
        )

    def milliseconds_to_tick(self, milliseconds):
        safe_milliseconds = max(0.0, float(milliseconds or 0))
        if self.smpte:
            return safe_milliseconds * self.ticks_per_second / 1000.0
        index = max(
            0,
            bisect_right(self.segment_milliseconds, safe_milliseconds) - 1,
        )
        return self.segment_ticks[index] + (
            (safe_milliseconds - self.segment_milliseconds[index])
            * 1000.0
            * self.ppqn
            / self.segment_tempos[index]
        )

