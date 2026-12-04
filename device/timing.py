"""Epoch time of a reading from its host monotonic stamp (docs/output-formats.md, "Timestamps").

The reader stamps each read with the host monotonic clock when it returns. One
realtime anchor per segment, (realtime, monotonic) read together, turns a stamp
into epoch time: immune to NTP steps within a segment. Each anchor reads the
realtime between two monotonic reads (:class:`SystemClock`).

Monotonic stamps never step back, so times never do within a segment. A segment
whose first time would fall before the last time already emitted (the host
clock was stepped back between segments) is shifted forward to it, so ``t``
never decreases; the shift is counted.

A replay has no clock to read: it is given one fixed anchor.
"""

import time
from typing import Protocol


class HostClock(Protocol):
    def anchor(self) -> tuple[int, int]:
        """(realtime ns, monotonic ns) read at the same instant."""
        ...


class SystemClock:
    """The host's clocks, read so that a preemption between the two reads cannot skew a pair."""

    # Bracketed reads per anchor; the tightest is kept.
    READ_ATTEMPTS = 5

    def anchor(self) -> tuple[int, int]:
        """(realtime ns, monotonic ns) of one instant: realtime read between two monotonic reads.

        The attempt whose monotonic reads are closest is kept, its monotonic
        time their midpoint.
        """
        best: tuple[int, int, int] | None = None
        for _ in range(self.READ_ATTEMPTS):
            before = time.monotonic_ns()
            realtime = time.time_ns()
            after = time.monotonic_ns()
            if best is None or after - before < best[0]:
                best = (after - before, realtime, (before + after) // 2)
        assert best is not None
        _, realtime, monotonic = best
        return realtime, monotonic


class FixedClock:
    """One anchor for a whole replay: stamp ``monotonic_ns`` is epoch time ``realtime_ns``."""

    def __init__(self, realtime_ns: int, monotonic_ns: int) -> None:
        self._anchor = (realtime_ns, monotonic_ns)

    def anchor(self) -> tuple[int, int]:
        return self._anchor


class Timing:
    def __init__(self, clock: HostClock, first_anchor: tuple[int, int] | None = None) -> None:
        """``first_anchor``: the first segment's anchor when read already (the run's
        own reading, :class:`mcp39f.pipeline.Pipeline`); later segments read ``clock``."""
        self._clock = clock
        self._first_anchor = first_anchor
        self._anchor: tuple[int, int] | None = None
        self._shift_ns = 0
        self.shifted_segments = 0
        self.shifted_ns = 0

    def stamp(self, t_mono_ns: int, new_segment: bool, floor_ns: int) -> int:
        """Epoch ns of a reading; ``floor_ns`` is the last time already emitted."""
        if new_segment or self._anchor is None:
            self._anchor = self._take_anchor()
            self._shift_ns = 0
            new_segment = True
        realtime, monotonic = self._anchor
        t_ns = realtime + t_mono_ns - monotonic + self._shift_ns
        if new_segment and t_ns < floor_ns:
            self._shift_ns = floor_ns - t_ns
            self.shifted_segments += 1
            self.shifted_ns += self._shift_ns
            t_ns = floor_ns
        return t_ns

    def realtime_of(self, t_mono_ns: int, floor_ns: int) -> int:
        """Epoch ns of a stamp outside a result (an event), never before ``floor_ns``."""
        if self._anchor is None:
            anchor = self._first_anchor
            realtime, monotonic = self._clock.anchor() if anchor is None else anchor
            return max(realtime + t_mono_ns - monotonic, floor_ns)
        realtime, monotonic = self._anchor
        return max(realtime + t_mono_ns - monotonic + self._shift_ns, floor_ns)

    def _take_anchor(self) -> tuple[int, int]:
        """The first segment's given anchor, once; else a reading of the clock."""
        anchor, self._first_anchor = self._first_anchor, None
        return self._clock.anchor() if anchor is None else anchor
