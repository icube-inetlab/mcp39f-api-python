"""Polling the output registers into readings (docs/architecture.md, "Polling").

The chip has no data-ready flag and no result counter: a result is new when the
measurement bytes of frame A differ from the last result's. :class:`Detector`
holds that rule, every time rule and the restart guard; it only sees
transactions, so a live run (:class:`Poller`) and a replayed capture
(:func:`replay`) decide alike. A poll reads frame A, then sends what the
detector requests (:class:`Request`) until the detector gives its reading.

- The first valid answer of a segment is a baseline: its age is unknown, so it
  sets the comparison bytes and is not a result.
- A change is a result: frame B is read at once (same result, the next one
  being a result period away). If frame B fails, the change stays pending: the
  next poll sees it again and reads B again; its time stays the first read that
  showed it. A next frame A showing anything else means that result was lost.
- Nothing changed for k result periods plus two polls since the last change:
  the registers are read again and given as ``UNCHANGED`` (a result equal to
  the previous one is invisible, and a steady input must not go silent).
- A result may have been lost, and the next valid answer is a baseline:
  - N=4: when polls failed for a result period minus two polls or more since
    the last poll fully answered (faults turn ``silent`` at that threshold), or
    when two polls were more than the threshold apart with none failed;
  - N=0..3: when the span of a read, from the request of the last valid frame
    A to this read's return, less the wire time of a frame A read, exceeds one
    result period (``silent`` for a failed read).
  Before the first valid answer, the time counts from the run's first read's return.
- Restart guard (ADR 0024): at a restoration (a baseline after failed polls)
  and before an ``UNCHANGED`` reading the configuration is read. A chip at
  another N gets the run's N written back: the poll's reading is then a
  baseline, a new segment, carrying the write. Not inside a settle: writes
  are at least a settle apart.
- Settle: after every write sent, until the old N's result period plus two
  polls have passed since it, a frame A gives no result, frame B or
  ``UNCHANGED`` reading; the first valid frame A sent at or after that
  deadline takes the comparison bytes again. The one invalid result a write
  gives (the interval in progress, the new N's scaling) is never emitted.

The result period is 2^N cycles of the measured line frequency when the chip
reports one in its range, of the nominal mains otherwise.
"""

import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import chain

from ..errors import UnvalidatedError, UsageError
from ..protocol.constants import (
    ACCUMULATION_N_ADDR,
    ACCUMULATION_N_BYTES,
    ACCUMULATION_N_VALUES,
    CONFIGURATION_ADDR,
    CONFIGURATION_BYTES,
    FRAME_A_ADDR,
    FRAME_A_BYTES,
    FRAME_B_ADDR,
    FRAME_B_BYTES,
)
from ..protocol.frames import Fault, parse_reply, parse_write_reply
from ..protocol.registers import decode_configuration, frequency_mhz, measurement_bytes
from ..transport import SerialPort, Transaction
from .models import NWrite

POLL_PERIOD_NS = 20_000_000  # N=1..4: one cycle of 50 Hz mains
FAST_POLL_PERIOD_NS = 10_000_000  # N=0: half its result period
MARGIN_POLLS = 2
NS_PER_S = 1_000_000_000
NS_MHZ = 10**12  # ns in one cycle of a frequency given in mHz: NS_MHZ / f
# A frame A read on the wire at 115200 baud: the chip reads its registers after
# the 8-byte request has left (0.69 ms) and before the 35-byte reply starts (3.04 ms).
FRAME_A_WIRE_NS = 3_730_000
# The N whose loss rule is the threshold it was validated with (N=0..3: the span rule).
THRESHOLD_RULE_N = 4
# The line frequency range the chip is specified for (datasheet): a frequency
# register outside it is not used to time anything.
LINE_FREQUENCY_MIN_MHZ = 45_000
LINE_FREQUENCY_MAX_MHZ = 65_000
# Capture made before ADR 0024 (no configuration read logged): N=4, no guard.
LEGACY_CAPTURE_N = 4
# What failed, in a FAULT reading.
FRAME_A = "A"
FRAME_B = "B"
CONFIGURATION = "configuration"
WRITE = "write"


def poll_period_ns(accumulation_n: int) -> int:
    """The poll grid: half the result period at N=0, one 50 Hz cycle at N=1..4."""
    return FAST_POLL_PERIOD_NS if accumulation_n == 0 else POLL_PERIOD_NS


class Kind(StrEnum):
    BASELINE = "baseline"  # first valid answer of a segment: nothing to emit
    RESULT = "result"  # the measurement changed: a new result, frames A and B
    UNCHANGED = "unchanged"  # no change for a result period: the registers read again
    IDLE = "idle"  # nothing to emit: same measurement, or a change inside a settle
    FAULT = "fault"  # a read or the write got no valid answer


class Request(StrEnum):
    """What a poll sends after its frame A, until the detector gives its reading."""

    FRAME_B = "frame_b"
    CONFIGURATION = "configuration"
    WRITE = "write"


@dataclass(frozen=True, slots=True)
class Reading:
    """What one poll gave; made of bytes, integers and enums, so it pickles."""

    kind: Kind
    # RESULT: return of the first read of frame A that showed the result.
    # FAULT: return of the request that failed. Else: return of this poll's read of frame A.
    t_mono_ns: int
    frame_a: bytes | None = None  # payload, 32 bytes; None in a fault
    frame_b: bytes | None = None  # payload, 12 bytes; RESULT and UNCHANGED only
    fault: Fault | None = None
    fault_frame: str | None = None  # FRAME_A, FRAME_B, CONFIGURATION or WRITE
    silent: bool = False  # FAULT: a result may have been lost since the last valid read
    lost: bool = False  # BASELINE: a result may have been lost before it (silence or stall)
    # The write of N the chip acknowledged in this poll, or the run start's write on
    # the run's first reading: (the N the chip held, the N written).
    n_set: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class _Held:
    """This poll's valid frame A while the poll goes on."""

    payload: bytes
    measurement: bytes
    t_send_ns: int
    t_ns: int  # its return: the reading's time
    lost: bool  # a baseline after a possible loss


# What an open poll waits for.
_B = "b"
_RESTORE = "restore"  # the configuration read of a restoration
_UNCHANGED = "unchanged"  # the configuration read before an UNCHANGED reading
_WRITE = "write"
_READBACK = "readback"


class Detector:
    def __init__(
        self,
        accumulation_n: int,
        mains_hz: int,
        *,
        write: NWrite | None = None,
        guard: bool = True,
    ) -> None:
        """``accumulation_n``: the run's N. ``write``: the run start's write of it, if
        any (its settle runs from its ACK; the run's first reading carries it).
        ``guard``: read N at restorations and before UNCHANGED readings (off only for
        a capture made before ADR 0024)."""
        self.accumulation_n = accumulation_n
        self.poll_period_ns = poll_period_ns(accumulation_n)
        self._guard = guard
        self._nominal_mhz = mains_hz * 1000
        self._line_mhz = self._nominal_mhz  # of the last valid frame A, nominal outside 45..65
        self._margin_ns = MARGIN_POLLS * self.poll_period_ns
        self._period_ns = self._cycles_ns(accumulation_n)
        self._compare: bytes | None = None  # measurement of the last result or baseline
        self._last_valid_ns: int | None = None  # N=4: end of the last poll fully answered
        self._ref_ns: int | None = None  # N=0..3: request of the last valid frame A
        self._failed = False  # a poll failed since the last poll fully answered
        self._silent = False
        self._change_ns = 0  # stamp of the last change or baseline
        self._deadline_index = 1  # k of the next UNCHANGED deadline
        self._pending: tuple[bytes, int] | None = None  # change without its frame B yet
        self._restore = False  # a restoration whose guard failed: the next answer is one too
        # The open poll: its frame A, what it waits for, why it read N, the N found, the
        # write the chip acknowledged.
        self._held: _Held | None = None
        self._step: str | None = None
        self._purpose: str | None = None
        self._found: int | None = None
        self._acked: tuple[int, int] | None = None
        self._settle_ns: int | None = None  # deadline of the settle in progress
        self._carried: tuple[int, int] | None = None  # the start's write, for the first reading
        if write is not None:
            self._settle_ns = write.t_ack_ns + self._cycles_ns(write.found) + self._margin_ns
            self._carried = (write.found, write.written)

    def on_a(self, tx: Transaction) -> Reading | Request:
        """Take a poll's read of frame A: the poll's reading, or what it sends next."""
        t_ns = tx.t_done_ns
        if self._last_valid_ns is None:  # the run's first read starts the silence clock
            self._last_valid_ns = t_ns
            self._ref_ns = t_ns
        payload = parse_reply(tx.reply, FRAME_A_BYTES)
        if isinstance(payload, Fault):
            return self._fault(t_ns, payload, FRAME_A)
        measurement = measurement_bytes(payload)
        self._set_line(frequency_mhz(payload))
        lost = self._lost(t_ns)  # also at the run's first answer, after failed polls
        if lost and not self._failed and self._settle_ns is not None:
            lost = False  # a stall inside a settle: it emits nothing, so nothing is lost
        if self._pending is not None and measurement != self._pending[0]:
            lost = True  # the result waiting for its frame B was replaced
        lost = lost or self._restore
        self._ref_ns = tx.t_send_ns
        held = _Held(payload, measurement, tx.t_send_ns, t_ns, lost)
        if self._compare is None or lost:
            if self._guard and lost and self._failed:  # a restoration
                return self._read_n(held, _RESTORE)
            return self._baseline(held, t_ns)
        if self._settle_ns is not None:
            if tx.t_send_ns >= self._settle_ns:  # the settle's end: compare from here
                self._settle_ns = None
                self._compare = measurement
                self._change_ns = t_ns
                self._deadline_index = 1
            return self._idle(held)
        if measurement != self._compare:
            if self._pending is None:
                self._pending = (measurement, t_ns)
            return self._request(held, _B, Request.FRAME_B)
        if t_ns >= self._unchanged_deadline_ns():
            if self._guard:
                return self._read_n(held, _UNCHANGED)
            return self._request(held, _B, Request.FRAME_B)
        return self._idle(held)

    def on_b(self, tx: Transaction) -> Reading:
        """Take the read of frame B the poll was asked for."""
        held = self._held
        assert held is not None and self._step == _B
        payload = parse_reply(tx.reply, FRAME_B_BYTES)
        if isinstance(payload, Fault):
            return self._fault(tx.t_done_ns, payload, FRAME_B)
        self._answered(tx.t_done_ns)
        if self._pending is not None:
            measurement, seen_ns = self._pending
            self._pending = None
            self._compare = measurement
            self._change_ns = seen_ns
            self._deadline_index = 1
            return self._emit(Reading(Kind.RESULT, seen_ns, frame_a=held.payload, frame_b=payload))
        # The next deadline is the first one after this read: no burst after a stall.
        elapsed_ns = held.t_ns - self._margin_ns - self._change_ns
        self._deadline_index = elapsed_ns // self._period_ns + 1
        return self._emit(Reading(Kind.UNCHANGED, held.t_ns, frame_a=held.payload, frame_b=payload))

    def on_configuration(self, tx: Transaction) -> Reading | Request:
        """Take the configuration read the poll was asked for (the guard's N)."""
        held, step = self._held, self._step
        assert held is not None and step in (_RESTORE, _UNCHANGED, _READBACK)
        payload = parse_reply(tx.reply, CONFIGURATION_BYTES)
        if isinstance(payload, Fault):
            return self._guard_fault(tx.t_done_ns, payload, CONFIGURATION)
        n = decode_configuration(payload).accumulation_n
        if step == _READBACK:
            if n != self.accumulation_n:
                return self._guard_fault(tx.t_done_ns, Fault.NOT_APPLIED, CONFIGURATION)
            n_set, self._acked = self._acked, None
            return self._baseline(held, tx.t_done_ns, n_set)
        if n not in ACCUMULATION_N_VALUES:
            raise UnvalidatedError(
                f"the chip's accumulation interval parameter is {n} (a chip restart?): not "
                f"{ACCUMULATION_N_VALUES.start}..{ACCUMULATION_N_VALUES.stop - 1}, the values "
                "validated: the run cannot go on"
            )
        if n != self.accumulation_n and self._settle_ns is None:
            self._found = n
            self._step = _WRITE
            return Request.WRITE
        # The run's N, or a write that must wait for the settle's end: as without the guard.
        if step == _RESTORE:
            return self._baseline(held, tx.t_done_ns)
        self._step = _B
        return Request.FRAME_B

    def on_write(self, tx: Transaction) -> Reading | Request:
        """Take the write of N the poll was asked for (the run's N)."""
        held, found = self._held, self._found
        assert held is not None and found is not None and self._step == _WRITE
        if tx.written is not None:  # sent (a write a replay lacks never was): it settles
            self._settle_ns = tx.t_done_ns + self._cycles_ns(found) + self._margin_ns
        fault = parse_write_reply(tx.reply)
        if fault is not None:
            return self._guard_fault(tx.t_done_ns, fault, WRITE)
        self._acked = (found, self.accumulation_n)
        self._step = _READBACK
        return Request.CONFIGURATION

    # -- the poll's end

    def _request(self, held: _Held, step: str, request: Request) -> Request:
        self._held = held
        self._step = step
        return request

    def _read_n(self, held: _Held, purpose: str) -> Request:
        self._purpose = purpose
        return self._request(held, purpose, Request.CONFIGURATION)

    def _idle(self, held: _Held) -> Reading:
        self._answered(held.t_ns)
        return self._emit(Reading(Kind.IDLE, held.t_ns, frame_a=held.payload))

    def _baseline(
        self, held: _Held, answered_ns: int, n_set: tuple[int, int] | None = None
    ) -> Reading:
        self._compare = held.measurement
        self._pending = None
        self._silent = False
        self._restore = False
        self._change_ns = held.t_ns
        self._deadline_index = 1
        if self._settle_ns is not None and held.t_send_ns >= self._settle_ns:
            self._settle_ns = None  # taken after the settle's deadline: it is over
        self._answered(answered_ns)
        reading = Reading(
            Kind.BASELINE, held.t_ns, frame_a=held.payload, lost=held.lost, n_set=n_set
        )
        return self._emit(reading)

    def _answered(self, t_ns: int) -> None:
        """A poll was fully answered at ``t_ns``: the silence clock starts again."""
        self._last_valid_ns = t_ns
        self._failed = False
        self._end_poll()

    def _guard_fault(self, t_ns: int, fault: Fault, frame: str) -> Reading:
        """A failed guard step: a restoration, or a restart found, is taken up again by
        the next valid frame A (a baseline after failed polls)."""
        if self._purpose == _RESTORE or self._found is not None:
            self._restore = True
        n_set, self._acked = self._acked, None
        return self._fault(t_ns, fault, frame, n_set)

    def _fault(
        self, t_ns: int, fault: Fault, frame: str, n_set: tuple[int, int] | None = None
    ) -> Reading:
        assert self._last_valid_ns is not None
        self._failed = True
        self._end_poll()
        silent_now = self._silent_at(t_ns)
        if not self._silent and silent_now:
            self._silent = True
            self._pending = None  # the change may be two results old by the time B answers
        # N=4: silent until the next baseline, as validated. N=0..3: this request's own
        # span from the last valid frame A (a valid frame A whose guard then failed counts).
        silent = self._silent if self.accumulation_n == THRESHOLD_RULE_N else silent_now
        reading = Reading(
            Kind.FAULT, t_ns, fault=fault, fault_frame=frame, silent=silent, n_set=n_set
        )
        return self._emit(reading)

    def _end_poll(self) -> None:
        self._held = None
        self._step = None
        self._purpose = None
        self._found = None

    def _emit(self, reading: Reading) -> Reading:
        """The run's first reading carries the run start's write."""
        if self._carried is not None:
            reading = replace(reading, n_set=self._carried)
            self._carried = None
        return reading

    # -- time rules

    def _lost(self, t_ns: int) -> bool:
        """A result may have been lost before a valid frame A returned at ``t_ns``."""
        assert self._last_valid_ns is not None and self._ref_ns is not None
        if self.accumulation_n == THRESHOLD_RULE_N:
            gap_ns = t_ns - self._last_valid_ns
            threshold_ns = self._silence_ns()
            return gap_ns >= threshold_ns if self._failed else gap_ns > threshold_ns
        return t_ns - self._ref_ns - FRAME_A_WIRE_NS > self._period_ns

    def _silent_at(self, t_ns: int) -> bool:
        """A failed request returned at ``t_ns`` makes the meter silent."""
        assert self._last_valid_ns is not None and self._ref_ns is not None
        if self.accumulation_n == THRESHOLD_RULE_N:
            return t_ns - self._last_valid_ns >= self._silence_ns()
        return t_ns - self._ref_ns - FRAME_A_WIRE_NS > self._period_ns

    def _set_line(self, line_mhz: int) -> None:
        if not LINE_FREQUENCY_MIN_MHZ <= line_mhz <= LINE_FREQUENCY_MAX_MHZ:
            line_mhz = self._nominal_mhz
        self._line_mhz = line_mhz
        self._period_ns = self._cycles_ns(self.accumulation_n)

    def _cycles_ns(self, accumulation_n: int) -> int:
        """The result period of ``accumulation_n`` at the line frequency in force."""
        return 2**accumulation_n * NS_MHZ // self._line_mhz

    def _silence_ns(self) -> int:
        return self._period_ns - self._margin_ns

    def _unchanged_deadline_ns(self) -> int:
        return self._change_ns + self._deadline_index * self._period_ns + self._margin_ns


def feed(detector: Detector, request: Request, tx: Transaction) -> Reading | Request:
    """Give ``detector`` the transaction it requested."""
    if request is Request.FRAME_B:
        return detector.on_b(tx)
    if request is Request.CONFIGURATION:
        return detector.on_configuration(tx)
    return detector.on_write(tx)


class Poller:
    """Polls the port on a fixed grid of the monotonic clock; one reading per poll."""

    def __init__(
        self,
        port: SerialPort,
        detector: Detector,
        log: Callable[[Transaction], None] | None = None,
    ) -> None:
        """``log`` receives every transaction as it ends (the ``capture`` command)."""
        self._port = port
        self._detector = detector
        self._period_ns = detector.poll_period_ns
        self._log = log
        self._tick_ns: int | None = None

    def poll(self) -> Reading:
        """Wait for the next tick, read frame A, then send what the detector requests."""
        self._wait()
        step = self._detector.on_a(self._read(FRAME_A_ADDR, FRAME_A_BYTES))
        while isinstance(step, Request):
            step = feed(self._detector, step, self._send(step))
        return step

    def _send(self, request: Request) -> Transaction:
        if request is Request.FRAME_B:
            return self._read(FRAME_B_ADDR, FRAME_B_BYTES)
        if request is Request.CONFIGURATION:
            return self._read(CONFIGURATION_ADDR, CONFIGURATION_BYTES)
        return self._logged(self._port.write_accumulation_n(self._detector.accumulation_n))

    def _read(self, address: int, count: int) -> Transaction:
        return self._logged(self._port.transact(address, count))

    def _logged(self, tx: Transaction) -> Transaction:
        if self._log is not None:
            self._log(tx)
        return tx

    def _wait(self) -> None:
        now_ns = time.monotonic_ns()
        if self._tick_ns is None:
            self._tick_ns = now_ns
        elif now_ns < self._tick_ns:
            time.sleep((self._tick_ns - now_ns) / NS_PER_S)
        else:  # late: the ticks missed are skipped, the grid kept
            self._tick_ns += (now_ns - self._tick_ns) // self._period_ns * self._period_ns
        self._tick_ns += self._period_ns


@dataclass(frozen=True, slots=True)
class CaptureHead:
    """What a capture's lines before its first frame A say of the run (ADR 0024)."""

    accumulation_n: int
    write: NWrite | None  # the run start's write
    guard: bool  # False for a capture made before ADR 0024

    def detector(self, mains_hz: int) -> Detector:
        return Detector(self.accumulation_n, mains_hz, write=self.write, guard=self.guard)


def read_head(
    transactions: Iterable[Transaction], path: str | None = None
) -> tuple[CaptureHead, Iterator[Transaction]]:
    """The capture's head, and its transactions from the first frame A on.

    The last valid configuration read gives the run's N; an acknowledged write
    the run start's write (from the configuration read before it). No
    configuration read: a capture made before ADR 0024, N=4 without the guard.
    ``path``, the capture's file, names it in the error of a head N outside 0..4.
    """
    source = iter(transactions)
    n: int | None = None
    write: NWrite | None = None
    first: Transaction | None = None
    for tx in source:
        if _reads(tx, FRAME_A_ADDR, FRAME_A_BYTES):
            first = tx
            break
        if _reads(tx, CONFIGURATION_ADDR, CONFIGURATION_BYTES):
            payload = parse_reply(tx.reply, CONFIGURATION_BYTES)
            if not isinstance(payload, Fault):
                n = decode_configuration(payload).accumulation_n
        elif _writes(tx) and n is not None and parse_write_reply(tx.reply) is None:
            assert tx.written is not None
            written = int.from_bytes(tx.written, "little")
            write = NWrite(found=n, written=written, t_ack_ns=tx.t_done_ns)
    rest = iter(()) if first is None else chain([first], source)
    if n is None:
        return CaptureHead(LEGACY_CAPTURE_N, None, guard=False), rest
    if n not in ACCUMULATION_N_VALUES:
        where = "" if path is None else f"{path}: "
        raise UsageError(
            f"{where}the capture's accumulation interval parameter is {n}: not "
            f"{ACCUMULATION_N_VALUES.start}..{ACCUMULATION_N_VALUES.stop - 1}"
        )
    return CaptureHead(n, write, guard=True), rest


def replay(transactions: Iterable[Transaction], detector: Detector) -> Iterator[Reading]:
    """Run the detection again on logged transactions, one reading per read of frame A.

    A request the detection makes after a frame A (frame B, the configuration,
    the write of N) is the next line when that line is one; when the log has
    none there, it counts as a request that timed out and was never sent. Other
    lines (a frame B nobody asked for, another register read) are skipped.
    """
    source = iter(transactions)
    held: Transaction | None = None
    while True:
        tx = held if held is not None else next(source, None)
        held = None
        if tx is None:
            return
        if not _reads(tx, FRAME_A_ADDR, FRAME_A_BYTES):
            continue
        step = detector.on_a(tx)
        last = tx
        while isinstance(step, Request):
            following = next(source, None)
            if following is not None and _answers(following, step):
                last = following
                step = feed(detector, step, following)
            else:
                held = following
                step = feed(detector, step, _missing(step, last.t_done_ns))
        yield step


def _answers(tx: Transaction, request: Request) -> bool:
    if request is Request.FRAME_B:
        return _reads(tx, FRAME_B_ADDR, FRAME_B_BYTES)
    if request is Request.CONFIGURATION:
        return _reads(tx, CONFIGURATION_ADDR, CONFIGURATION_BYTES)
    return _writes(tx)


def _missing(request: Request, t_ns: int) -> Transaction:
    """A request the capture lacks: timed out at ``t_ns``, never sent."""
    if request is Request.FRAME_B:
        return Transaction(FRAME_B_ADDR, FRAME_B_BYTES, t_ns, t_ns, b"")
    if request is Request.CONFIGURATION:
        return Transaction(CONFIGURATION_ADDR, CONFIGURATION_BYTES, t_ns, t_ns, b"")
    return Transaction(ACCUMULATION_N_ADDR, ACCUMULATION_N_BYTES, t_ns, t_ns, b"")


def _reads(tx: Transaction, address: int, count: int) -> bool:
    return tx.written is None and tx.address == address and tx.count == count


def _writes(tx: Transaction) -> bool:
    return (
        tx.written is not None
        and tx.address == ACCUMULATION_N_ADDR
        and tx.count == ACCUMULATION_N_BYTES
    )
