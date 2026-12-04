"""Polling (docs/architecture.md "Polling").

Frame A on a 20 ms grid of the monotonic clock, missed ticks skipped (no
catch-up burst), frame B right after frame A in the same poll when the
detection asks, 100 ms reply timeout per frame, the input flushed before every
request, and the stamps: ``t_send`` before the write, ``t_done`` when the read
returned. The grid runs on an injected clock; timeouts, flushes and stamps on a
real pty.
"""

import statistics
import time
import types

import pytest
from mcp39f import transport
from mcp39f.device import polling
from mcp39f.device.polling import Detector, Kind, Poller
from mcp39f.transport import SerialPort, Transaction
from mcp39f_support import (
    A_REQUEST,
    ACK,
    B_REQUEST,
    CONFIGURATION,
    CONFIGURATION_REQUEST,
    CSFAIL,
    FRAME_A,
    FRAME_B,
    MS,
    NAK,
    POLL_NS,
    Plan,
    PtyMeter,
    Regs,
    ReplyClock,
    accumulation_write,
    ack_reply,
    configuration_reply,
    make_image,
    whole_requests,
)

R0, R1 = Regs(), Regs().nth(1)


class FakeTime:
    """The monotonic clock and sleep of the poller, in ns of a fake timeline."""

    def __init__(self, start: int) -> None:
        self.now = start
        self.sleeps: list[int] = []

    def monotonic_ns(self) -> int:
        return self.now

    def monotonic(self) -> float:
        return self.now / 1e9

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        ns = round(seconds * 1e9)
        self.sleeps.append(ns)
        self.now += ns


class FakePort:
    """Answers frame A from ``frames_a[k]`` (the k-th read of A) and B from its
    result; each read lasts ``durations.get(k, 3 ms)`` on the fake clock."""

    def __init__(self, clock: FakeTime, results, durations=None) -> None:
        self.clock = clock
        self.results = results
        self.durations = durations or {}
        self.calls: list[tuple[int, int, int, int]] = []
        self.n_a = 0
        self.current = None

    def transact(self, address: int, count: int) -> Transaction:
        t_send = self.clock.now
        if (address, count) == FRAME_A:
            self.current = self.results(self.n_a)
            reply = ack_reply(self.current.frame_a())
            duration = self.durations.get(self.n_a, 3 * MS)
            self.n_a += 1
        else:
            assert (address, count) == FRAME_B
            reply = ack_reply(self.current.frame_b())
            duration = 2 * MS
        self.clock.now += duration
        self.calls.append((address, count, t_send, self.clock.now))
        return Transaction(address, count, t_send, self.clock.now, reply)

    def starts_a(self) -> list[int]:
        return [c[2] for c in self.calls if (c[0], c[1]) == FRAME_A]


@pytest.fixture
def fake_time(monkeypatch):
    clock = FakeTime(9_000 * 1_000_000_000)
    monkeypatch.setattr(
        polling,
        "time",
        types.SimpleNamespace(
            monotonic_ns=clock.monotonic_ns, monotonic=clock.monotonic, sleep=clock.sleep
        ),
    )
    return clock


def test_frame_a_is_read_on_a_20_ms_grid(fake_time):
    port = FakePort(fake_time, lambda k: R0)
    poller = Poller(port, Detector(4, 50))
    t0 = fake_time.now
    kinds = [poller.poll().kind for _ in range(10)]
    assert kinds == [Kind.BASELINE] + [Kind.IDLE] * 9
    assert port.starts_a() == [t0 + k * POLL_NS for k in range(10)]
    assert fake_time.sleeps == [POLL_NS - 3 * MS] * 9


@pytest.mark.parametrize("overrun_ms", [25, 45, 130])  # one, two and six ticks missed
def test_a_late_poll_runs_at_once_and_the_next_is_back_on_the_grid(fake_time, overrun_ms):
    """architecture.md, Polling: the poll after one that overran its tick runs at once;
    the next one is back on the grid; missed ticks are skipped, never caught up."""
    port = FakePort(fake_time, lambda k: R0, durations={2: overrun_ms * MS})
    poller = Poller(port, Detector(4, 50))
    t0 = fake_time.now
    for _ in range(10):
        poller.poll()
    late = t0 + 2 * POLL_NS + overrun_ms * MS  # when poll 2 returned
    back = t0 + -(-(late - t0) // POLL_NS) * POLL_NS  # the first grid tick after it
    assert port.starts_a() == [t0, t0 + POLL_NS, t0 + 2 * POLL_NS, late] + [
        back + k * POLL_NS for k in range(6)
    ]
    # No sleep before the late poll; then one sleep to the grid, then the usual ones.
    assert fake_time.sleeps == [17 * MS, 17 * MS, back - (late + 3 * MS)] + [17 * MS] * 5


def test_a_poll_ending_on_a_tick_is_not_late(fake_time):
    port = FakePort(fake_time, lambda k: R0, durations={2: 40 * MS})  # returns at t0 + 80
    poller = Poller(port, Detector(4, 50))
    t0 = fake_time.now
    for _ in range(6):
        poller.poll()
    assert port.starts_a() == [t0, t0 + POLL_NS, t0 + 2 * POLL_NS] + [
        t0 + k * POLL_NS for k in (4, 5, 6)
    ]
    assert fake_time.sleeps == [17 * MS, 17 * MS, 17 * MS, 17 * MS]


def test_frame_b_follows_frame_a_in_the_same_poll(fake_time):
    port = FakePort(fake_time, lambda k: R0 if k < 3 else R1)
    poller = Poller(port, Detector(4, 50))
    readings = [poller.poll() for _ in range(5)]
    assert [r.kind for r in readings] == [
        Kind.BASELINE,
        Kind.IDLE,
        Kind.IDLE,
        Kind.RESULT,
        Kind.IDLE,
    ]
    a3 = [c for c in port.calls if (c[0], c[1]) == FRAME_A][3]
    b = [c for c in port.calls if (c[0], c[1]) == FRAME_B]
    assert len(b) == 1
    assert b[0][2] == a3[3]  # frame B sent as frame A returned: no sleep between
    assert port.calls.index(b[0]) == port.calls.index(a3) + 1
    assert readings[3].frame_b == R1.frame_b()


def test_the_log_sees_every_transaction_in_order(fake_time):
    seen: list[Transaction] = []
    port = FakePort(fake_time, lambda k: R0 if k < 2 else R1)
    poller = Poller(port, Detector(4, 50), log=seen.append)
    for _ in range(4):
        poller.poll()
    assert [(t.address, t.count, t.t_send_ns, t.t_done_ns) for t in seen] == port.calls
    assert [(t.address, t.count) for t in seen] == [FRAME_A, FRAME_A, FRAME_A, FRAME_B, FRAME_A]


# ------------------------------------------------------------------ the grid per N, the guard


WRITE_N = (0x00A8, 2)  # ADR 0024: the write of N, two bytes at 0x00A8


class GuardPort(FakePort):
    """A FakePort that also answers the restart guard (ADR 0024): the configuration
    block with the chip's N (2 ms), the write of N with a lone ACK (2 ms; the chip
    then holds it); frame A number k in ``silent`` times out (100 ms, nothing)."""

    def __init__(self, clock, results, chip_n: int, silent=()) -> None:
        super().__init__(clock, results)
        self.chip_n = chip_n
        self.silent = set(silent)
        self.written: list[int] = []

    def transact(self, address: int, count: int) -> Transaction:
        t_send = self.clock.now
        if (address, count) == CONFIGURATION:
            self.clock.now += 2 * MS
            self.calls.append((address, count, t_send, self.clock.now))
            reply = configuration_reply(self.chip_n)
            return Transaction(address, count, t_send, self.clock.now, reply)
        if (address, count) == FRAME_A and self.n_a in self.silent:
            self.n_a += 1
            self.clock.now += 100 * MS
            self.calls.append((address, count, t_send, self.clock.now))
            return Transaction(address, count, t_send, self.clock.now, b"")
        return super().transact(address, count)

    def write_accumulation_n(self, n: int) -> Transaction:
        t_send = self.clock.now
        self.clock.now += 2 * MS
        self.written.append(n)
        self.chip_n = n
        self.calls.append((*WRITE_N, t_send, self.clock.now))
        return Transaction(*WRITE_N, t_send, self.clock.now, bytes([ACK]), bytes([n, 0]))


@pytest.mark.parametrize(("n", "grid"), [(0, 10 * MS), (1, 20 * MS), (3, 20 * MS)])
def test_frame_a_is_read_on_the_grid_of_the_runs_n(fake_time, n, grid):
    port = GuardPort(fake_time, lambda k: R0, chip_n=n)
    poller = Poller(port, Detector(n, 50))
    t0 = fake_time.now
    for _ in range(30):
        poller.poll()
    assert port.starts_a() == [t0 + k * grid for k in range(30)]


def test_a_late_poll_at_n_0_runs_at_once_and_the_next_is_back_on_the_10_ms_grid(fake_time):
    """Poll 2's frame A takes 32 ms (a new result every poll): poll 3 starts as poll 2
    ended, the ticks at 30, 40 and 50 ms skipped, never caught up; poll 4 at 60 ms."""
    port = GuardPort(fake_time, lambda k: Regs().nth(k), chip_n=0)
    port.durations = {2: 32 * MS}
    poller = Poller(port, Detector(0, 50))
    t0 = fake_time.now
    for _ in range(6):
        poller.poll()
    late = t0 + 20 * MS + 32 * MS  # poll 2 ends with its frame A (a stall: no frame B)
    assert port.starts_a() == [t0, t0 + 10 * MS, t0 + 20 * MS, late, t0 + 60 * MS, t0 + 70 * MS]


@pytest.mark.parametrize(("n", "chip_n"), [(0, 4), (3, 4), (4, 0)])
def test_a_poll_that_writes_sends_frame_a_the_n_read_the_write_then_the_read_back(
    fake_time, n, chip_n
):
    """A steady input: at the first UNCHANGED deadline (one period + 2 polls after the
    baseline) the guard finds the chip's other N: the same poll writes the run's N
    (``write_accumulation_n``), reads it back and gives the baseline that carries it."""
    seen: list[Transaction] = []
    port = GuardPort(fake_time, lambda k: R0, chip_n=chip_n)
    detector = Detector(n, 50)
    poller = Poller(port, detector, log=seen.append)
    grid = 10 * MS if n == 0 else 20 * MS
    due = (20 * MS * 2**n + 2 * grid) // grid  # the poll at the deadline
    readings = [poller.poll() for _ in range(due + 2)]
    assert [r.kind for r in readings] == (
        [Kind.BASELINE] + [Kind.IDLE] * (due - 1) + [Kind.BASELINE, Kind.IDLE]
    )
    assert readings[due].n_set == (chip_n, n) and not readings[due].lost
    assert [r.n_set for r in readings[:due] + readings[due + 1 :]] == [None] * (due + 1)
    assert port.written == [n]
    wire = [(c[0], c[1]) for c in port.calls]
    assert wire == [FRAME_A] * due + [FRAME_A, CONFIGURATION, WRITE_N, CONFIGURATION, FRAME_A]
    poll = port.calls[due : due + 4]
    assert all(b[2] == a[3] for a, b in zip(poll, poll[1:]))  # each sent as the last returned
    assert [(t.address, t.count, t.t_send_ns, t.t_done_ns) for t in seen] == port.calls
    assert seen[due + 2].written == bytes([n, 0]) and seen[due + 2].reply == bytes([ACK])


def test_a_restoration_reads_the_configuration_right_after_its_frame_a(fake_time):
    port = GuardPort(fake_time, lambda k: R0, chip_n=4, silent={3, 4, 5})
    poller = Poller(port, Detector(4, 50))
    readings = [poller.poll() for _ in range(7)]
    assert [r.kind for r in readings] == [
        Kind.BASELINE, Kind.IDLE, Kind.IDLE, Kind.FAULT, Kind.FAULT, Kind.FAULT, Kind.BASELINE,
    ]  # fmt: skip
    assert readings[5].silent and readings[6].lost
    wire = [(c[0], c[1]) for c in port.calls]
    assert wire == [FRAME_A] * 7 + [CONFIGURATION]
    assert port.written == []


def test_a_real_poller_writes_the_runs_n_once_to_a_chip_at_another_n():
    """A pty meter at N=4 polled by an N=0 run: the guard's write of 0 at the first due
    UNCHANGED reading, its read-back, then no other write (no timing asserted)."""
    readings = []
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            poller = Poller(port, Detector(0, 50))
            for _ in range(300):
                readings.append(poller.poll())
                if sum(1 for r in readings if r.n_set) and len(readings) >= 60:
                    break
    assert [r.n_set for r in readings if r.n_set] == [(4, 0)]
    assert meter.writes() == [b"\x00\x00"] and meter.accumulation_n() == 0
    requests = whole_requests(bytes(meter.received))
    k = requests.index(accumulation_write(0))
    assert requests.count(accumulation_write(0)) == 1
    assert requests[k - 2 : k + 2] == [
        A_REQUEST,
        CONFIGURATION_REQUEST,
        accumulation_write(0),
        CONFIGURATION_REQUEST,
    ]
    assert set(requests) <= {A_REQUEST, B_REQUEST, CONFIGURATION_REQUEST, accumulation_write(0)}


# --------------------------------------------------------------------------- the real port


def test_a_silent_read_returns_after_the_100_ms_timeout():
    with PtyMeter(plan=Plan(a={k: "silent" for k in range(3)})) as meter:
        with SerialPort(meter.path) as port:
            took = []
            for _ in range(3):
                start = time.monotonic_ns()
                tx = port.transact(*FRAME_A)
                end = time.monotonic_ns()
                assert tx.reply == b""
                assert tx.t_done_ns - tx.t_send_ns >= 100 * MS
                assert tx.t_done_ns >= start + 100 * MS and tx.t_done_ns <= end
                took.append(tx.t_done_ns - tx.t_send_ns)
    assert min(took) < 180 * MS, took  # 100 ms, not a longer timeout


@pytest.fixture
def reply_clock(monkeypatch):
    def install(*steps: float | None) -> ReplyClock:
        clock = ReplyClock(*steps)
        fake_time = types.SimpleNamespace(
            monotonic=clock.monotonic, monotonic_ns=clock.monotonic_ns
        )
        monkeypatch.setattr(transport, "time", fake_time)
        monkeypatch.setattr(transport, "select", types.SimpleNamespace(select=clock.select))
        return clock

    return install


def test_a_silent_read_waits_exactly_the_100_ms_reply_timeout(reply_clock):
    with PtyMeter(plan=Plan(a={0: "silent"})) as meter:
        with SerialPort(meter.path) as port:
            clock = reply_clock(None)
            tx = port.transact(*FRAME_A)
    assert tx.reply == b""
    assert clock.timeouts == [pytest.approx(0.1, abs=1e-9)]
    assert tx.t_done_ns - tx.t_send_ns == 100 * MS


def test_one_deadline_covers_the_whole_reply(reply_clock):
    """The rest of a reply gets what is left of the frame's 100 ms, not 100 ms more: a
    frame never takes longer than the timeout after its request left (architecture.md,
    Polling: a poll lasts at most 220 ms)."""
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            clock = reply_clock(0.06, 0.0, 0.0, 0.0)  # the ACK after 60 ms, the rest at once
            whole = port.transact(*FRAME_A)
            assert clock.timeouts[0] == pytest.approx(0.1, abs=1e-9)
            assert clock.timeouts[1:] and all(
                t == pytest.approx(0.04, abs=1e-9) for t in clock.timeouts[1:]
            ), clock.timeouts
            clock = reply_clock(0.06, None)  # the ACK after 60 ms, the rest not in time
            cut = port.transact(*FRAME_A)
    assert whole.reply == ack_reply(R0.frame_a())
    assert whole.t_done_ns - whole.t_send_ns == 60 * MS
    assert cut.reply == b"\x06"
    assert clock.timeouts == [pytest.approx(0.1, abs=1e-9), pytest.approx(0.04, abs=1e-9)]
    assert cut.t_done_ns - cut.t_send_ns == 100 * MS


@pytest.mark.parametrize(
    ("mode", "reply"), [("nak", bytes([NAK])), ("csfail", bytes([CSFAIL])), ("garbage", b"\xff")]
)
def test_a_reply_that_starts_with_no_ack_ends_the_read_at_once(reply_clock, mode, reply):
    """A NAK, a CSFAIL or any other first byte is all the read takes: it returns with it
    and never waits out the timeout for more."""
    with PtyMeter(plan=Plan(a={0: mode})) as meter:
        with SerialPort(meter.path) as port:
            clock = reply_clock(0.004)
            tx = port.transact(*FRAME_A)
    assert tx.reply == reply
    assert clock.timeouts == [pytest.approx(0.1, abs=1e-9)]
    assert tx.t_done_ns - tx.t_send_ns == 4 * MS


def test_frame_b_gets_its_own_100_ms():
    with PtyMeter(plan=Plan(b={0: "silent"})) as meter:
        with SerialPort(meter.path) as port:
            a = port.transact(*FRAME_A)
            b = port.transact(*FRAME_B)
    assert a.reply[:1] == b"\x06" and a.t_done_ns - a.t_send_ns < 100 * MS
    assert b.reply == b"" and b.t_done_ns - b.t_send_ns >= 100 * MS


def test_t_done_is_when_the_read_returned():
    with PtyMeter(plan=Plan(delay_s=0.05)) as meter:
        with SerialPort(meter.path) as port:
            tx = port.transact(*FRAME_A)
    request = [r for r in meter.requests if r.kind == "read"][0]
    assert tx.reply == ack_reply(R0.frame_a())
    assert tx.t_send_ns <= request.t_recv  # stamped before the request was written
    assert request.t_reply is not None and tx.t_done_ns >= request.t_reply
    assert tx.t_done_ns - tx.t_send_ns >= 50 * MS


def test_stale_input_is_flushed_before_a_request():
    other = ack_reply(R1.frame_a())
    with PtyMeter(plan=Plan(delay_s=0.01)) as meter:
        with SerialPort(meter.path) as port:
            meter.inject(other)  # a whole valid reply already waiting
            tx = port.transact(*FRAME_A)
    assert tx.reply == ack_reply(R0.frame_a())


@pytest.mark.parametrize("stray", [bytes([NAK]), bytes([CSFAIL]), b"\x06\x23"])
def test_stale_bytes_never_parse_as_the_id_answer(stray):
    with PtyMeter(plan=Plan(delay_s=0.01)) as meter:
        with SerialPort(meter.path) as port:
            meter.inject(stray)
            assert port.identify() == bytes([NAK, 0x03])


def test_a_stray_byte_after_a_reply_is_flushed_before_the_next_request():
    image = make_image(R1)
    with PtyMeter(image, plan=Plan(a={0: "stray", 1: "stray"})) as meter:
        with SerialPort(meter.path) as port:
            first = port.transact(*FRAME_A)  # its reply, then a stray NAK byte
            b = port.transact(*FRAME_B)
            second = port.transact(*FRAME_A)
            third = port.transact(*FRAME_A)
    assert first.reply == ack_reply(R1.frame_a())
    assert b.reply == ack_reply(R1.frame_b())
    assert second.reply == ack_reply(R1.frame_a())
    assert third.reply == ack_reply(R1.frame_a())


def test_a_real_poller_keeps_the_20_ms_grid():
    starts: list[int] = []

    def log(tx: Transaction) -> None:
        if (tx.address, tx.count) == FRAME_A:
            starts.append(tx.t_send_ns)

    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            poller = Poller(port, Detector(4, 50), log=log)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                poller.poll()
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert 25 <= len(starts) <= 52, len(starts)  # a loaded host skips ticks, never adds any
    assert 18 * MS <= statistics.median(gaps) <= 22 * MS, gaps
