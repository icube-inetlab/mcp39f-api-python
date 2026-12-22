"""Readings in, output lines out: events -> decode -> scale -> timing -> (averaging)
-> format (docs/architecture.md).

``feed(reading)`` takes one poll's reading and returns the complete lines it
produced (no terminator). ``finish(reason)`` releases what is held and returns
the last lines: in rich format the ``run`` record comes first (even with no
data) and the ``summary`` record last. The pipeline never raises on a failed
poll: it counts it and reports it as events. After ``finish`` it ignores input.

Every line a reading produces carries that reading's time: its events first,
then its rows.
"""

import logging
from collections import Counter

from . import __version__
from .accounting import Accounting
from .averaging import Averager
from .device.models import Meter
from .device.polling import FRAME_B, Kind, Reading
from .device.scaling import scale, value_of
from .device.timing import FixedClock, HostClock, SystemClock, Timing
from .measure import FLAG_UNCHANGED, Event, EventKind, EventSpec, Measurement, Selection
from .output.legacy import format_legacy
from .output.rich import RichFormatter
from .protocol.registers import bit_names, decode_outputs, flag_bits, status_of

log = logging.getLogger("mcp39f")

NS_PER_MS = 1_000_000

Item = Measurement | Event


class Pipeline:
    def __init__(
        self,
        selection: Selection,
        rows_per_s: int | None = None,
        clock: HostClock | None = None,
        replay_start_ns: int | None = None,
        start_mono_ns: int | None = None,
        meter: Meter | None = None,
    ) -> None:
        """``replay_start_ns``: a replay, timed from that epoch time by the offsets of
        the stamps from the first reading's; None for a live run (host clock).

        A live pipeline reads ``clock`` once, here: that reading dates the run
        (its ``run`` record) and anchors the first segment, so the two share one
        offset between the clocks. ``start_mono_ns``: the host monotonic stamp of
        the run's first poll, for a pipeline built after it (monitoring builds it
        at the first reading): the run is dated from that poll, not from the
        build. ``meter``: what the probe learned, for the ``run`` record."""
        self._sel = selection
        self._rich = selection.fmt == "rich"
        self._live = replay_start_ns is None
        self._clock = clock or SystemClock()
        self._replay_start_ns = replay_start_ns or 0
        self._timing: Timing | None = None  # a replay's is built at its first reading
        if self._live:
            anchor = self._clock.anchor()
            self._timing = Timing(self._clock, anchor)
            self._run_t = _run_time(anchor, start_mono_ns)
        else:
            self._run_t = self._replay_start_ns
        self._floor_ns = self._run_t  # the latest time stamped
        self._averager = None if rows_per_s is None else Averager(rows_per_s)
        self._formatter = RichFormatter(selection, __version__, rows_per_s, meter)
        self._started = False
        self._finished = False
        self._seq = 0
        self._segment = -1  # no segment before the first baseline
        self._burst: Counter[str] = Counter()  # failed polls since the last valid one
        self._silent = False
        self._first_mono_ns: int | None = None
        self._last_valid_mono_ns: int | None = None
        self._flags = None if meter is None else flag_bits(meter.status)
        self._pending_events: list[EventSpec] = []
        self.accounting = Accounting()
        self.summary: dict[str, object] | None = None

    def feed(self, reading: Reading) -> list[str]:
        if self._finished:  # the summary was the last line
            return []
        out = self._start()
        if self._timing is None:
            self._timing = Timing(FixedClock(self._replay_start_ns, reading.t_mono_ns))
        if self._first_mono_ns is None:
            self._first_mono_ns = reading.t_mono_ns
        self.accounting.polls += 1
        if reading.kind is Kind.FAULT:
            return out + self._fault(reading, self._timing)
        return out + self._valid(reading, self._timing)

    def note_dropped(self, readings: int) -> None:
        """The reader dropped readings (its queue was full): one event, at the next valid poll."""
        if self._finished:
            return
        self.accounting.dropped_readings += readings
        self._pending_events.append(
            EventSpec(
                EventKind.QUEUE_OVERFLOW,
                f"reader queue full: {readings} readings dropped, results may be missing",
                (("readings", readings),),
            )
        )

    def finish(self, reason: str) -> list[str]:
        """End of run (``seconds``, ``signal``, ``eof``, ``port_lost``, ``error``)."""
        if self._finished:
            return []
        out = self._start()
        if self._averager is not None:
            out += self._write(self._averager.close())
        self._finished = True
        timing = self._timing
        body = self.accounting.body(
            reason,
            0 if timing is None else timing.shifted_segments,
            0 if timing is None else timing.shifted_ns,
        )
        self.summary = body
        log.info("%s: %s", self._sel.device.name, self.accounting.report(body))
        if self._rich:
            t_ns = self._floor_ns
            if self._live:
                t_ns = max(t_ns, self._clock.anchor()[0])
            out.append(self._formatter.summary(t_ns, body))
        return out

    def _start(self) -> list[str]:
        if self._started:
            return []
        self._started = True
        return [self._formatter.run(self._run_t)] if self._rich else []

    def _fault(self, reading: Reading, timing: Timing) -> list[str]:
        acc = self.accounting
        reason = str(reading.fault)
        acc.polls_failed[reason] += 1
        if reading.fault_frame == FRAME_B:
            acc.frame_b_failed += 1
        self._burst[reason] += 1
        specs: list[EventSpec] = []
        if reading.silent and not self._silent:
            self._silent = True
            acc.silences += 1
            specs.append(
                EventSpec(
                    EventKind.DEVICE_SILENT,
                    "no valid answer from the meter for a result period: results may be lost",
                    self._burst_fields(),
                )
            )
        if reading.n_set is not None:
            specs.append(_n_set_spec(reading.n_set))
        if not specs:
            return []
        t_ns = timing.realtime_of(reading.t_mono_ns, self._floor_ns)
        segment = max(self._segment, 0)
        return self._format([Event(t_ns, segment, spec) for spec in specs])

    def _valid(self, reading: Reading, timing: Timing) -> list[str]:
        assert reading.frame_a is not None
        specs, self._pending_events = self._pending_events, []
        new_segment = reading.kind is Kind.BASELINE
        if new_segment:
            self._segment += 1
            self.accounting.baselines += 1
        since_ns = self._last_valid_mono_ns
        if since_ns is None:  # no valid poll yet: since the run's first poll
            since_ns = self._first_mono_ns
        assert since_ns is not None
        gap_ms = (reading.t_mono_ns - since_ns) // NS_PER_MS
        # A later segment always starts after a possible loss, unless a write of N
        # started it; at the run's first answer only the detector knows (failed polls
        # for the threshold or more).
        lost = reading.lost or (new_segment and self._segment > 0 and reading.n_set is None)
        if self._silent or (lost and self._burst):
            specs.append(
                EventSpec(
                    EventKind.DEVICE_RESTORED,
                    f"the meter answers again after {gap_ms} ms: a new segment starts",
                    (("silent_ms", gap_ms), *self._burst_fields()),
                )
            )
        elif self._burst:
            failed = sum(self._burst.values())
            specs.append(
                EventSpec(
                    EventKind.POLLS_FAILED,
                    f"{failed} polls got no valid answer",
                    self._burst_fields(),
                )
            )
        elif lost:
            specs.append(
                EventSpec(
                    EventKind.POLLING_STALLED,
                    f"no poll for {gap_ms} ms: results may be lost, a new segment starts",
                    (("gap_ms", gap_ms),),
                )
            )
        if reading.n_set is not None:
            specs.append(_n_set_spec(reading.n_set))
        self._silent = False
        self._burst = Counter()
        self._last_valid_mono_ns = reading.t_mono_ns
        specs += self._status_events(reading.frame_a)
        t_ns = timing.stamp(reading.t_mono_ns, new_segment, self._floor_ns)
        items: list[Item] = [Event(t_ns, self._segment, spec) for spec in specs]
        if reading.kind in (Kind.RESULT, Kind.UNCHANGED):
            items += self._measurements(reading, t_ns)
        return self._format(items)

    def _burst_fields(self) -> tuple[tuple[str, object], ...]:
        return (
            ("polls_failed", sum(self._burst.values())),
            ("reasons", dict(sorted(self._burst.items()))),
        )

    def _status_events(self, frame_a: bytes) -> list[EventSpec]:
        """A change of the status flags (the sign bits are data, not flags): one event."""
        status = status_of(frame_a)
        flags = flag_bits(status)
        previous, self._flags = self._flags, flags
        if previous is None or flags == previous:
            return []
        now_set = bit_names(flags & ~previous)
        cleared = bit_names(previous & ~flags)
        return [
            EventSpec(
                EventKind.STATUS_CHANGED,
                f"status flags changed: set {', '.join(now_set) or 'none'}; "
                f"cleared {', '.join(cleared) or 'none'}",
                (("status", f"{status:#06x}"), ("set", now_set), ("cleared", cleared)),
            )
        ]

    def _measurements(self, reading: Reading, t_ns: int) -> list[Item]:
        assert reading.frame_a is not None and reading.frame_b is not None
        acc = self.accounting
        scaled = scale(
            decode_outputs(reading.frame_a, reading.frame_b), self._sel.device.resolution
        )
        unchanged = reading.kind is Kind.UNCHANGED
        flags = (FLAG_UNCHANGED,) if unchanged else ()
        if unchanged:
            acc.results_unchanged += 1
        else:
            acc.results_changed += 1
        seq = self._seq
        self._seq += 1
        out: list[Item] = []
        for series in self._sel.series:
            index = None if series.channel is None else series.channel.index
            value = value_of(scaled, series.quantity, index)
            acc.values_emitted += 1
            for flag in flags:
                acc.values_flagged[flag] += 1
            out.append(Measurement(t_ns, seq, self._segment, series, value, 1, flags))
        return out

    def _format(self, items: list[Item]) -> list[str]:
        """Through the averager when -s is set, then to lines."""
        if items:  # all of one instant; the averager may hold them back
            self._floor_ns = max(self._floor_ns, items[0].t_ns)
        if self._averager is None:
            return self._write(items)
        final: list[Item] = []
        for item in items:
            final += self._averager.push(item)
        return self._write(final)

    def _write(self, items: list[Item]) -> list[str]:
        """Final items (values or -s rows, events) to lines; counts them."""
        out: list[str] = []
        for item in items:
            if isinstance(item, Event):
                self.accounting.events[str(item.spec.kind)] += 1
                if self._rich:
                    out.append(self._formatter.event(item))
                else:
                    name = self._sel.device.name
                    log.warning("%s: %s: %s", name, item.spec.kind, item.spec.detail)
            else:
                self.accounting.rows += 1
                out.append(self._formatter.measurement(item) if self._rich else format_legacy(item))
        return out


def _n_set_spec(n_set: tuple[int, int]) -> EventSpec:
    """The chip acknowledged a write of N: the N it held, the N written."""
    found, written = n_set
    return EventSpec(
        EventKind.ACCUMULATION_N_SET,
        f"accumulation interval parameter N set to {written} (a result every "
        f"{2**written} line cycles); the chip held {found}",
        (("n_found", found), ("n_set", written)),
    )


def _run_time(anchor: tuple[int, int], start_mono_ns: int | None) -> int:
    """Epoch ns of the run's start: ``start_mono_ns`` through ``anchor``, else the anchor's time.

    A stamp later than the anchor's reading (never, for a poll made before the
    build) is not used: the run cannot start after its pipeline was built.
    """
    realtime, monotonic = anchor
    if start_mono_ns is None or start_mono_ns > monotonic:
        return realtime
    return realtime + start_mono_ns - monotonic
