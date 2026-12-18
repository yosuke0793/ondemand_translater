"""Plan narration on a millisecond timeline, independently of the TTS backend."""

from __future__ import annotations

from dataclasses import dataclass
import math


MAX_LEAD_MS = 500
MAX_LAG_MS = 1500
PAUSE_MS = 2000
TEMPO_CHANGE_PER_SECOND = 0.05
SHORT_TEMPO_INTERVAL_MS = 500


def _ceil_ms(duration: float) -> int:
    # ffprobe reports microseconds. Don't turn 4.030 s into 4031 ms due to float noise.
    return math.ceil(round(duration * 1000, 6))


@dataclass(frozen=True)
class NarrationPlan:
    earliest_ms: list[int]
    deadlines_ms: list[int]
    slots_ms: list[int]
    tempos: list[float]

    def latest_starts(self, durations: list[float]) -> list[int]:
        """Reserve room for measured audio, stopping at the first unavoidable overrun."""
        latest = self.deadlines_ms.copy()
        for i in reversed(range(len(durations))):
            limit = latest[i + 1] - _ceil_ms(durations[i])
            latest[i] = max(self.earliest_ms[i], min(latest[i], limit))
        return latest

    def place(self, starts_ms: list[int], durations: list[float]) -> list[int]:
        latest = self.latest_starts(durations)
        actual = []
        previous_end = 0
        for i, start in enumerate(starts_ms):
            # Move early only if the following speech actually needs the time.
            actual.append(max(previous_end, min(start, latest[i])))
            previous_end = actual[-1] + _ceil_ms(durations[i])
        return actual

    def available_seconds(self, durations: list[float]) -> list[float]:
        """Include slack on both sides, without charging a line for another's overrun."""
        latest = self.latest_starts(durations)
        available = []
        previous_end = 0
        for i, duration in enumerate(durations):
            start = max(previous_end, self.earliest_ms[i])
            available.append(max(self.slots_ms[i], latest[i + 1] - start) / 1000)
            previous_end = start + _ceil_ms(duration)
        return available


def _taut_slots(earliest: list[int], deadlines: list[int], durations: list[float]) -> list[int]:
    """Stretch a taut string through the start windows in cumulative speech time.

    Each straight section shares one playback rate. When a new window rules out
    every slope seen so far, bend at the earlier limiting edge and start again.
    Both ends are fixed; the last window represents the video end.
    """
    slots = []
    first = 0
    start = earliest[0]
    while first < len(durations):
        low, high = -math.inf, math.inf
        low_at = high_at = first
        speech = 0.0
        for j in range(first + 1, len(durations) + 1):
            speech += durations[j - 1]
            lower = (earliest[j] - start) / speech
            upper = (deadlines[j] - start) / speech
            if lower > high:
                end, slope = high_at, high
                break
            if upper < low:
                end, slope = low_at, low
                break
            if lower > low:
                low, low_at = lower, j
            if upper < high:
                high, high_at = upper, j
        else:
            end, slope = len(durations), low

        # Round boundaries, not individual lengths, to avoid cumulative drift.
        elapsed = 0.0
        previous = start
        for i in range(first, end):
            elapsed += durations[i]
            boundary = round(start + slope * elapsed)
            slots.append(max(1, boundary - previous))
            previous = boundary
        first, start = end, previous
    return slots


def plan_narration(
    starts_ms: list[int], ends_ms: list[int], durations: list[float], video_end_ms: int, max_tempo: float,
) -> NarrationPlan:
    anchors = [i == 0 or start - ends_ms[i - 1] >= PAUSE_MS for i, start in enumerate(starts_ms)]
    earliest = [start if anchor else start - MAX_LEAD_MS for start, anchor in zip(starts_ms, anchors)]
    deadlines = [start if anchor else start + MAX_LAG_MS for start, anchor in zip(starts_ms, anchors)]
    deadlines.append(video_end_ms)
    slots = _taut_slots([*earliest, video_end_ms], deadlines, durations)
    tempos = [min(max_tempo, max(1.0, d / (slot / 1000))) for d, slot in zip(durations, slots)]

    # The two passes form a linear ramp on either side of each peak. Never
    # reduce a required rate or propagate it across a pause.
    for i in range(1, len(tempos)):
        if not anchors[i]:
            delta = TEMPO_CHANGE_PER_SECOND * (starts_ms[i] - starts_ms[i - 1]) / 1000
            if starts_ms[i] - starts_ms[i - 1] < SHORT_TEMPO_INTERVAL_MS:
                tempos[i] = min(max(tempos[i], tempos[i - 1] - delta), tempos[i - 1] + delta)
            else:
                tempos[i] = max(tempos[i], tempos[i - 1] - delta)
    for i in reversed(range(1, len(tempos))):
        if not anchors[i]:
            delta = TEMPO_CHANGE_PER_SECOND * (starts_ms[i] - starts_ms[i - 1]) / 1000
            if starts_ms[i] - starts_ms[i - 1] < SHORT_TEMPO_INTERVAL_MS:
                tempos[i - 1] = min(max(tempos[i - 1], tempos[i] - delta), tempos[i] + delta)
            else:
                tempos[i - 1] = max(tempos[i - 1], tempos[i] - delta)
    return NarrationPlan(earliest, deadlines, slots, tempos)
