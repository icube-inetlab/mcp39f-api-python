"""The accumulation interval N in the detection (ADR 0024 and its addendum A1).

``Detector`` per N on transactions with chosen stamps, each request it makes
answered as the chip would (``Chip``): the grid (10 ms at N=0, 20 ms at N=1..4);
the result period, 2^N cycles of the frame A frequency within 45..65 Hz, of the
nominal mains otherwise; the UNCHANGED deadlines (last change or baseline + k
periods + 2 polls of the N's grid, no burst after a late read); the N=0..3 loss
rule: the corrected span ``t_done(this read) - t_send(last valid frame A) -
3.73 ms`` over one period (strictly) makes a valid frame A a baseline and a
failed request of any kind silent; before any valid answer it counts from the
RETURN of the run's first read; a result whose frame B failed and that gives
way to anything else is a lost result, at every N; the restart guard at every N
(a restoration reads N before its baseline, a due UNCHANGED reading before its
frame B; another N: one write of the run's N, its read-back, the poll's reading
a baseline carrying the write; an N outside 0..4 ends the run, nothing written;
every failed step a failed poll that moves nothing, with a second episode); the
settle after every write sent (a change gives nothing until the first valid
frame A SENT at or after the write's return + one period of the old N + 2 polls,
which takes the comparison bytes and restarts the UNCHANGED clock; no write
inside it; a stall inside it or at its end starts no segment); the run start's
write carried by the run's first reading only; no guard for captures made
before ADR 0024 (``guard=False``). N=4's own timing rules are
test_mcp39f_detection.py's; this file adds the guard and the settle at N=4.
"""

import math
from fractions import Fraction

import pytest
from mcp39f.device.models import NWrite
from mcp39f.device.polling import (
    FAST_POLL_PERIOD_NS,
    FRAME_A_WIRE_NS,
    POLL_PERIOD_NS,
    Detector,
    Kind,
    Request,
    feed,
    poll_period_ns,
)
from mcp39f.errors import UnvalidatedError
from mcp39f_support import (
    CONFIGURATION,
    CSFAIL,
    FAULT_KINDS,
    FRAME_A,
    MS,
    NAK,
    NS,
    Chip,
    Regs,
    fault_reply,
)

T0 = 5_000 * NS  # a monotonic stamp far from zero
WIRE = 3_730_000  # ADR 0024: an 8-byte request and a 35-byte reply at 115200 baud
GRID = {0: 10 * MS, 1: 20 * MS, 2: 20 * MS, 3: 20 * MS, 4: 20 * MS}
R = [Regs().nth(k) for k in range(80)]
UNCHANGED_READS = ["configuration", "frame_b"]  # the guard reads N, then frame B again
GUARD_WRITE = ["configuration", "write", "configuration"]  # N read, write, read-back
# The N a chip shows instead of the run's (a restart reloads 4; 4 itself meets 0).
OTHER = {0: 4, 1: 4, 2: 4, 3: 4, 4: 0}
WRITE_FAULTS = [
    (b"", "timeout"),
    (bytes([NAK]), "nak"),
    (bytes([CSFAIL]), "checksum_failed"),
    (b"\xff", "bad_reply"),
]
UNVALIDATED = (
    "the chip's accumulation interval parameter is {n} (a chip restart?): not 0..4, "
    "the values validated: the run cannot go on"
)


def period(n: int, f_mhz: int = 50_000) -> Fraction:
    """ADR 0024: 2^N cycles of the line frequency (given in mHz), in ns, exact."""
    return Fraction(2**n * 1000 * NS, f_mhz)


def idle_until(c: Chip, start: int, end: int, regs: Regs, step: int) -> int:
    """Polls every ``step`` in [start, end) showing ``regs``, each IDLE with no request;
    returns the next stamp."""
    t = start
    while t < end:
        reading, asked = c.poll(t, regs)
        assert reading.kind is Kind.IDLE and asked == [], (t, reading, asked)
        t += step
    return t


def changing_until(c: Chip, start: int, end: int, first: int, step: int) -> tuple[int, int]:
    """Polls every ``step`` in [start, end), each showing a new result R[first], R[first
    + 1], ...: each IDLE with no request (inside a settle). Returns (next stamp, next
    index)."""
    t, k = start, first
    while t < end:
        reading, asked = c.poll(t, R[k])
        assert reading.kind is Kind.IDLE and asked == [], (t, reading, asked)
        t += step
        k += 1
    return t, k


def silence(c: Chip, after: int) -> int:
    """Timed-out reads of frame A back to back from ``after`` (each 100 ms from its
    request) until one is silent; returns the return stamp of that one."""
    t = after
    for _ in range(10):
        reading, asked = c.poll(t + 100 * MS, fault_reply("timeout"), sent=t)
        assert reading.kind is Kind.FAULT and asked == [] and reading.fault_frame == "A"
        t += 100 * MS
        if reading.silent:
            return t
    raise AssertionError("never silent")


def running(n: int, **kw) -> tuple[Chip, int]:
    """A run at N: baseline at T0, a result one poll later; returns (chip, next poll)."""
    c = Chip(Detector(n, 50, **kw))
    reading, asked = c.poll(T0, R[0])
    assert reading.kind is Kind.BASELINE and asked == []
    reading, asked = c.poll(T0 + GRID[n], R[1])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]
    return c, T0 + 2 * GRID[n]


def restored(n: int, **kw) -> tuple[Chip, int]:
    """A run at N that went silent: returns (chip, the stamp of the next poll)."""
    c, t = running(n, **kw)
    return c, silence(c, t) + GRID[n]


def at_deadline(n: int, **kw) -> tuple[Chip, int]:
    """A steady run at N, polled up to its first UNCHANGED deadline (the baseline at T0
    and R[0] ever since): returns (chip, the deadline)."""
    c = Chip(Detector(n, 50, **kw))
    reading, _ = c.poll(T0, R[0])
    assert reading.kind is Kind.BASELINE
    deadline = T0 + int(period(n)) + 2 * GRID[n]
    idle_until(c, T0 + GRID[n], deadline, R[0], GRID[n])
    return c, deadline


def guard_times(t: int) -> dict[str, tuple[int, int]]:
    """The guard's three requests after a frame A returned at ``t``: N read 3 ms, write 2
    ms, read-back 3 ms."""
    return {
        "configuration": (t, t + 3 * MS),
        "write": (t + 3 * MS, t + 5 * MS),
        "readback": (t + 5 * MS, t + 8 * MS),
    }


# --------------------------------------------------------------------------- the grid


@pytest.mark.parametrize(
    ("n", "grid"), [(0, 10 * MS), (1, 20 * MS), (2, 20 * MS), (3, 20 * MS), (4, 20 * MS)]
)
def test_the_poll_grid_is_10_ms_at_n_0_and_20_ms_at_n_1_to_4(n, grid):
    assert poll_period_ns(n) == grid
    for detector in (
        Detector(n, 50),
        Detector(n, 50, guard=False),
        Detector(n, 50, write=NWrite(OTHER[n], n, T0)),
    ):
        assert detector.poll_period_ns == grid
        assert detector.accumulation_n == n


def test_the_grid_and_wire_constants():
    assert (FAST_POLL_PERIOD_NS, POLL_PERIOD_NS) == (10 * MS, 20 * MS)
    assert FRAME_A_WIRE_NS == WIRE


def test_feed_gives_each_request_its_transaction():
    """``feed`` hands the transaction a request got to the detector's handler of that
    request, and returns what the handler returns."""
    calls = []

    class Recorder:
        def on_b(self, tx):
            calls.append(("on_b", tx))
            return "after b"

        def on_configuration(self, tx):
            calls.append(("on_configuration", tx))
            return "after configuration"

        def on_write(self, tx):
            calls.append(("on_write", tx))
            return "after write"

    recorder = Recorder()
    got = [feed(recorder, request, k) for k, request in enumerate(Request)]
    assert sorted(str(r) for r in Request) == ["configuration", "frame_b", "write"]
    expected = {
        Request.FRAME_B: ("on_b", "after b"),
        Request.CONFIGURATION: ("on_configuration", "after configuration"),
        Request.WRITE: ("on_write", "after write"),
    }
    assert calls == [(expected[r][0], k) for k, r in enumerate(Request)]
    assert got == [expected[r][1] for r in Request]


# --------------------------------------------------------------------------- UNCHANGED per N


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_unchanged_deadlines_k_1_2_3_to_the_nanosecond(n):
    g, p = GRID[n], int(period(n))
    c, _ = running(n)
    change = T0 + g
    t = change + g
    for k in (1, 2, 3):
        deadline = change + k * p + 2 * g
        t = idle_until(c, t, deadline - 1, R[1], g)
        reading, asked = c.poll(deadline - 1, R[1])
        assert reading.kind is Kind.IDLE and asked == [], k
        again = R[1].with_(apparent=(1000 + k, 2000 + k))
        reading, asked = c.poll(deadline, R[1], b=again)
        assert asked == UNCHANGED_READS, k
        assert reading.kind is Kind.UNCHANGED and reading.t_mono_ns == deadline
        assert reading.frame_a == R[1].frame_a() and reading.frame_b == again.frame_b()
        assert reading.n_set is None
        t = deadline + g


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_the_first_deadline_counts_from_the_baseline_and_a_change_restarts_the_count(n):
    g, p = GRID[n], int(period(n))
    c = Chip(Detector(n, 50))
    c.poll(T0, R[0])
    first = T0 + p + 2 * g
    idle_until(c, T0 + g, first - 1, R[0], g)
    assert c.poll(first - 1, R[0])[0].kind is Kind.IDLE
    reading, asked = c.poll(first, R[0])
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS
    change = first + g
    reading, asked = c.poll(change, R[1])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]
    # The old k = 2 deadline (T0 + 2p + 2g) passes without a row; k = 1 from the change.
    restart = change + p + 2 * g
    idle_until(c, change + g, restart - 1, R[1], g)
    assert c.poll(restart - 1, R[1])[0].kind is Kind.IDLE
    reading, asked = c.poll(restart, R[1])
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS


@pytest.mark.parametrize(
    ("n", "before", "late"), [(0, 39_500_000, 61 * MS), (2, 119_500_000, 201 * MS)]
)
def test_a_read_late_past_two_deadlines_gives_one_unchanged_reading_and_no_burst(n, before, late):
    """The previous read just before deadline 1, this one just after deadline 2: no result
    can have been lost (corrected span under one period), one UNCHANGED reading, and the
    next deadline is the first after that read (k = 3), not the one it skipped."""
    g, p = GRID[n], int(period(n))
    c, _ = running(n)
    change = T0 + g
    idle_until(c, change + g, change + before, R[1], g)
    reading, asked = c.poll(change + before, R[1])
    assert reading.kind is Kind.IDLE and asked == []
    assert late > 2 * p + 2 * g and late - before - WIRE <= p  # past k = 2, within a period
    reading, asked = c.poll(change + late, R[1])
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS
    assert reading.t_mono_ns == change + late
    third = change + 3 * p + 2 * g
    idle_until(c, change + late + g, third - 1, R[1], g)
    assert c.poll(third - 1, R[1])[0].kind is Kind.IDLE
    reading, asked = c.poll(third, R[1])
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS


def test_the_next_deadline_counts_from_the_readings_frame_a_not_from_its_last_read():
    """N=0 (deadlines 20 ms apart): the poll due at deadline 1 has its frame A back 15 ms
    before deadline 2, its N read and frame B after it (the guard lengthens the poll).
    That reading stands for deadline 1 (the time of its frame A): deadline 2 still gives
    its own reading, at the next poll (run at once, late), and deadline 3 the one after."""
    c, _ = running(0)
    change = T0 + 10 * MS
    d1, d2, d3 = change + 40 * MS, change + 60 * MS, change + 80 * MS
    idle_until(c, change + 10 * MS, d1, R[1], 10 * MS)  # change + 10, 20, 30 ms
    a_done, b_done = d1 + 5 * MS, d2 + 1 * MS
    times = {"configuration": (a_done, d1 + 10 * MS), "frame_b": (d1 + 10 * MS, b_done)}
    again = R[1].with_(apparent=(1_111, 2_222))
    reading, asked = c.poll(a_done, R[1], sent=d1, b=again, at=times)
    assert asked == UNCHANGED_READS and reading.kind is Kind.UNCHANGED
    assert reading.t_mono_ns == a_done and reading.frame_b == again.frame_b()
    late = b_done + 2 * MS  # sent as frame B returned: within one period of d1's request
    reading, asked = c.poll(late, R[1], sent=b_done)
    assert asked == UNCHANGED_READS and reading.kind is Kind.UNCHANGED
    assert reading.t_mono_ns == late
    reading, asked = c.poll(d3 - 1, R[1])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(d3, R[1])
    assert asked == UNCHANGED_READS and reading.kind is Kind.UNCHANGED


@pytest.mark.parametrize("n", [0, 1, 2, 3])
@pytest.mark.parametrize("f_mhz", [45_000, 49_500, 65_000])
def test_the_unchanged_deadline_follows_the_measured_frequency(n, f_mhz):
    """k = 1 at a measured frequency: the period is 2^N cycles of it (not an integer
    number of ns: the stamps keep clear of the rounding)."""
    g = GRID[n]
    x = period(n, f_mhz) + 2 * g  # after the change
    base, changed = R[0].with_(frequency=f_mhz), R[1].with_(frequency=f_mhz)
    c = Chip(Detector(n, 50))
    c.poll(T0, base)
    change = T0 + g
    assert c.poll(change, changed)[0].kind is Kind.RESULT
    before, at = change + math.floor(x) - 1, change + math.ceil(x)
    idle_until(c, change + g, before, changed, g)
    reading, asked = c.poll(before, changed)
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(at, changed)
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS


@pytest.mark.parametrize("n", [0, 1, 2, 3])
@pytest.mark.parametrize("f_mhz", [44_999, 65_001, 0, 0xFFFF])
def test_a_frequency_out_of_45_to_65_hz_times_the_deadline_by_the_nominal_mains(n, f_mhz):
    g, p = GRID[n], int(period(n))
    base, changed = R[0].with_(frequency=f_mhz), R[1].with_(frequency=f_mhz)
    c = Chip(Detector(n, 50))
    c.poll(T0, base)
    change = T0 + g
    assert c.poll(change, changed)[0].kind is Kind.RESULT
    deadline = change + p + 2 * g
    idle_until(c, change + g, deadline - 1, changed, g)
    assert c.poll(deadline - 1, changed)[0].kind is Kind.IDLE
    reading, asked = c.poll(deadline, changed)
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("f_mhz", [44_999, 65_001, 0])
def test_a_frequency_out_of_range_after_a_measured_one_is_the_nominal_mains(n, f_mhz):
    """The period is that of the frame A just read: out of 45..65 Hz after a measured
    45 Hz, the nominal mains times the deadline, not the last frequency measured (whose
    period is longer: 2^N x 22.2 ms)."""
    g, p = GRID[n], int(period(n))
    measured = R[0].with_(frequency=45_000)
    changed = R[1].with_(frequency=f_mhz)
    c = Chip(Detector(n, 50))
    c.poll(T0, measured)
    change = T0 + g
    assert c.poll(change, changed)[0].kind is Kind.RESULT
    deadline = change + p + 2 * g
    idle_until(c, change + g, deadline - 1, changed, g)
    assert c.poll(deadline - 1, changed)[0].kind is Kind.IDLE
    reading, asked = c.poll(deadline, changed)
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS
    assert reading.t_mono_ns == deadline


# --------------------------------------------------------------------------- the N=0..3 loss rule


@pytest.mark.parametrize("n", [0, 1, 2, 3])
@pytest.mark.parametrize("f_mhz", [50_000, 45_000, 49_500, 65_000])
def test_a_valid_frame_a_over_one_period_after_the_last_ones_request_is_a_lost_result(n, f_mhz):
    """Corrected span = t_done(this read) - t_send(the last valid frame A) - 3.73 ms; over
    one period (strictly) a result may have been lost: a baseline, without the guard (no
    poll failed). At 50 Hz the period is whole: the ns either side."""
    p = period(n, f_mhz)
    within = math.floor(p)
    over = within + (1 if p.denominator == 1 else 2)
    base, changed = R[0].with_(frequency=f_mhz), R[1].with_(frequency=f_mhz)
    for span, lost in ((within, False), (over, True)):
        c = Chip(Detector(n, 50))
        c.poll(T0 + 4 * MS, base, sent=T0)  # the baseline's request at T0, its reply at +4 ms
        done = T0 + WIRE + span
        reading, asked = c.poll(done, changed, sent=done - 6 * MS)
        assert reading.t_mono_ns == done
        if lost:
            assert reading.kind is Kind.BASELINE and reading.lost and asked == [], span
            assert reading.frame_a == changed.frame_a()
        else:
            assert reading.kind is Kind.RESULT and asked == ["frame_b"], span


@pytest.mark.parametrize(
    ("before", "now", "lost"), [(50_000, 49_990, False), (49_990, 50_000, True)]
)
def test_the_period_a_span_is_held_to_is_the_new_frame_as(before, now, lost):
    """A span of 20.002 ms at N=0: over a cycle of 50 Hz (20 ms), not of 49.99 Hz (20.004 ms)."""
    c = Chip(Detector(0, 50))
    c.poll(T0, R[0].with_(frequency=before))
    done = T0 + WIRE + 20_002_000
    reading, asked = c.poll(done, R[1].with_(frequency=now), sent=done - 6 * MS)
    kind, reads = (Kind.BASELINE, []) if lost else (Kind.RESULT, ["frame_b"])
    assert (reading.kind, reading.lost, asked) == (kind, lost, reads)


@pytest.mark.parametrize("n", [0, 1, 2, 3])
@pytest.mark.parametrize("kind", ["nak", "checksum_failed", "bad_reply"])
def test_a_failed_frame_a_over_one_period_after_the_last_valid_ones_request_is_silent(n, kind):
    p = int(period(n))
    for span, silent in ((p, False), (p + 1, True)):
        c = Chip(Detector(n, 50))
        c.poll(T0 + 4 * MS, R[0], sent=T0)
        done = T0 + WIRE + span
        reading, asked = c.poll(done, fault_reply(kind), sent=done - 2 * MS)
        assert reading.kind is Kind.FAULT and asked == [] and reading.fault_frame == "A"
        assert str(reading.fault) == kind and reading.t_mono_ns == done
        assert reading.silent is silent, span


@pytest.mark.parametrize(("n", "silent"), [(0, True), (1, True), (2, True), (3, False), (4, False)])
def test_one_timed_out_read_after_a_valid_one_is_silent_up_to_n_2(n, silent):
    """ADR 0024: a failed read (100 ms reply timeout) spans several periods at N=0; at
    N=3 (160 ms) it does not, at N=4 the threshold is 280 ms since the last poll."""
    c = Chip(Detector(n, 50))
    c.poll(T0, R[0])
    sent = T0 + GRID[n]
    reading, _ = c.poll(sent + 100 * MS, fault_reply("timeout"), sent=sent)
    assert reading.kind is Kind.FAULT and reading.silent is silent


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_the_reference_is_the_last_valid_frame_a_even_when_its_frame_b_failed(n):
    g, p = GRID[n], int(period(n))
    for extra in (0, 1):
        c = Chip(Detector(n, 50))
        c.poll(T0, R[0])
        s1 = T0 + g  # request; the reply returns 3 ms later and shows a result
        reading, asked = c.poll(
            s1 + 3 * MS,
            R[1],
            sent=s1,
            b=fault_reply("nak", 12),
            at={"frame_b": (s1 + 3 * MS, s1 + 5 * MS)},
        )
        assert asked == ["frame_b"] and reading.kind is Kind.FAULT and not reading.silent
        done = s1 + WIRE + p + extra
        reading, asked = c.poll(done, R[1], sent=done - 5 * MS)
        if extra == 0:  # one period from s1 (more than one from the poll fully answered)
            assert reading.kind is Kind.RESULT and asked == ["frame_b"]
            assert reading.t_mono_ns == s1 + 3 * MS  # the first read that showed it
        else:  # a poll failed before it: a restoration, the guard reads N
            assert reading.kind is Kind.BASELINE and reading.lost
            assert asked == ["configuration"] and reading.t_mono_ns == done


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_the_reference_is_the_last_valid_frame_a_even_when_its_guard_failed(n):
    p = int(period(n))
    for extra in (0, 1):
        c, deadline = at_deadline(n)
        reading, asked = c.poll(
            deadline + 3 * MS,
            R[0],
            sent=deadline,
            conf=bytes([NAK]),
            at={"configuration": (deadline + 3 * MS, deadline + 5 * MS)},
        )
        assert asked == ["configuration"] and reading.kind is Kind.FAULT
        assert reading.fault_frame == "configuration" and str(reading.fault) == "nak"
        assert not reading.silent
        done = deadline + WIRE + p + extra
        reading, asked = c.poll(done, R[0], sent=done - 4 * MS)
        if extra == 0:  # no loss: the deadline is still due, N read again, then frame B
            assert asked == UNCHANGED_READS and reading.kind is Kind.UNCHANGED
            assert reading.t_mono_ns == done
        else:
            assert asked == ["configuration"] and reading.kind is Kind.BASELINE
            assert reading.lost


@pytest.mark.parametrize("n", [0, 1, 2, 3])
@pytest.mark.parametrize("extra", [0, 1])
def test_before_any_valid_answer_the_span_counts_from_the_first_reads_return(n, extra):
    """The run's first read timed out (sent at T0, returned 100 ms later): the reference
    is its RETURN, the 3.73 ms subtracted all the same."""
    p = int(period(n))
    first = T0 + 100 * MS
    done = first + WIRE + p + extra
    c = Chip(Detector(n, 50))
    reading, _ = c.poll(first, fault_reply("timeout"), sent=T0)
    assert reading.kind is Kind.FAULT and not reading.silent
    reading, _ = c.poll(done, fault_reply("nak"), sent=done - 2 * MS)
    assert reading.kind is Kind.FAULT and reading.silent is (extra == 1)
    c = Chip(Detector(n, 50))
    c.poll(first, fault_reply("timeout"), sent=T0)
    reading, asked = c.poll(done, R[0], sent=done - 4 * MS)
    assert reading.kind is Kind.BASELINE and reading.t_mono_ns == done
    assert reading.lost is (extra == 1)
    # A restoration reads N; a first answer after failed polls that lost nothing does not.
    assert asked == (["configuration"] if extra else [])


@pytest.mark.parametrize("n", [0, 1])
@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("step", ["frame_b", "configuration", "write", "readback"])
def test_a_failed_request_of_any_kind_over_one_period_is_silent(n, step, extra):
    """Frame B, the guard's N read, the write and the read-back: each failed request
    whose span from the poll's valid frame A exceeds one period is silent."""
    p = int(period(n))
    nak = bytes([NAK])
    if step == "frame_b":  # a change: frame B fails
        c = Chip(Detector(n, 50))
        c.poll(T0, R[0])
        sent = T0 + GRID[n]
        end = sent + WIRE + p + extra
        reading, asked = c.poll(
            sent + 2 * MS, R[1], sent=sent, b=nak, at={"frame_b": (sent + 3 * MS, end)}
        )
        assert asked == ["frame_b"] and reading.fault_frame == "B"
    else:  # a due UNCHANGED reading: the guard's N read, its write or its read-back fails
        c, deadline = at_deadline(n)
        end = deadline + WIRE + p + extra
        if step != "configuration":
            c.n = OTHER[n]
        times = {
            "configuration": (deadline + 2 * MS, deadline + 3 * MS),
            "write": (deadline + 3 * MS, deadline + 4 * MS),
            "readback": (deadline + 4 * MS, deadline + 5 * MS),
        }
        times[step] = (times[step][0], end)
        reply = {"configuration": "conf", "write": "write", "readback": "readback"}[step]
        reading, asked = c.poll(deadline + 2 * MS, R[0], sent=deadline, at=times, **{reply: nak})
        if step == "configuration":
            assert asked == ["configuration"] and reading.fault_frame == "configuration"
        elif step == "write":
            assert asked == ["configuration", "write"] and reading.fault_frame == "write"
        else:
            assert asked == GUARD_WRITE and reading.fault_frame == "configuration"
            assert reading.n_set == (OTHER[n], n)
    assert reading.kind is Kind.FAULT and str(reading.fault) == "nak"
    assert reading.t_mono_ns == end
    assert reading.silent is (extra == 1)


# --------------------------------------------------------------------------- pending results


def test_at_n_0_a_frame_b_nak_keeps_its_result_for_the_next_poll():
    c = Chip(Detector(0, 50))
    c.poll(T0, R[0])
    seen = T0 + 10 * MS
    reading, asked = c.poll(
        seen, R[1], b=fault_reply("nak", 12), at={"frame_b": (seen, seen + 2 * MS)}
    )
    assert asked == ["frame_b"] and reading.kind is Kind.FAULT and not reading.silent
    nxt = seen + 10 * MS
    reading, asked = c.poll(nxt, R[1], at={"frame_b": (nxt, nxt + 2 * MS)})
    assert asked == ["frame_b"] and reading.kind is Kind.RESULT
    assert reading.t_mono_ns == seen  # emitted with the first read's time
    assert reading.frame_a == R[1].frame_a() and reading.frame_b == R[1].frame_b()
    reading, asked = c.poll(nxt + 10 * MS, R[1])
    assert reading.kind is Kind.IDLE and asked == []


def test_at_n_0_a_timed_out_frame_b_is_silent_and_its_result_lost():
    c = Chip(Detector(0, 50))
    c.poll(T0, R[0])
    seen = T0 + 10 * MS
    reading, asked = c.poll(
        seen, R[1], b=fault_reply("timeout", 12), at={"frame_b": (seen, seen + 100 * MS)}
    )
    assert reading.kind is Kind.FAULT and reading.silent
    nxt = seen + 110 * MS
    reading, asked = c.poll(nxt, R[1])
    assert reading.kind is Kind.BASELINE and reading.lost and asked == ["configuration"]
    assert reading.t_mono_ns == nxt


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("shown", ["another result", "the comparison bytes"])
@pytest.mark.parametrize("guard", [True, False])
def test_a_pending_result_giving_way_to_anything_else_is_a_lost_result(n, shown, guard):
    """A1: a result whose frame B failed and that gives way to another one is lost, the
    frame A that shows something else a baseline (a new segment); at every N."""
    g = GRID[n]
    c = Chip(Detector(n, 50, guard=guard))
    c.poll(T0, R[0])
    seen = T0 + g
    reading, asked = c.poll(seen, R[1], b=fault_reply("nak", 12))
    assert reading.kind is Kind.FAULT and asked == ["frame_b"]
    regs = R[2] if shown == "another result" else R[0]
    t = seen + g
    reading, asked = c.poll(t, regs)
    assert reading.kind is Kind.BASELINE and reading.lost and reading.t_mono_ns == t
    assert reading.frame_a == regs.frame_a()
    assert asked == (["configuration"] if guard else [])  # after a failed poll: restoration
    reading, asked = c.poll(t + g, regs)
    assert reading.kind is Kind.IDLE and asked == []  # the baseline's bytes
    reading, asked = c.poll(t + 2 * g, R[3])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]


# --------------------------------------------------------------------------- the guard, same N


@pytest.mark.parametrize("n", range(5))
def test_a_restoration_reads_n_before_its_baseline(n):
    c, back = restored(n)
    reading, asked = c.poll(back, R[2], at={"configuration": (back, back + 3 * MS)})
    assert asked == ["configuration"]
    assert reading.kind is Kind.BASELINE and reading.lost and reading.t_mono_ns == back
    assert reading.frame_a == R[2].frame_a() and reading.n_set is None
    reading, asked = c.poll(back + GRID[n], R[2])
    assert reading.kind is Kind.IDLE and asked == []


@pytest.mark.parametrize("n", range(5))
def test_a_stall_without_failed_polls_is_a_baseline_the_guard_does_not_read(n):
    g, p = GRID[n], int(period(n))
    c, last = running(n)
    assert c.poll(last, R[1])[0].kind is Kind.IDLE
    late = last + (p - 2 * g + 1 if n == 4 else WIRE + p + 1)
    reading, asked = c.poll(late, R[2])
    assert reading.kind is Kind.BASELINE and reading.lost and asked == []


@pytest.mark.parametrize("n", range(5))
def test_the_first_valid_answer_reads_nothing(n):
    c = Chip(Detector(n, 50))
    reading, asked = c.poll(T0, R[0])
    assert reading.kind is Kind.BASELINE and not reading.lost and asked == []


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_first_answer_after_failed_polls_that_lost_nothing_is_no_restoration(n, kind):
    """A restoration is a valid frame A that is a baseline because a result may have been
    lost after failed polls. The run's first read fails (a timeout returns 100 ms after
    its request, the others 2 ms), the next answer comes within one period (N=0..3) or
    the threshold (N=4) of its return: a baseline that lost nothing and reads nothing,
    even with the chip at another N; the first due UNCHANGED reading finds it and
    writes."""
    g, p = GRID[n], int(period(n))
    c = Chip(Detector(n, 50), n=OTHER[n])
    rtt = 100 * MS if kind == "timeout" else 2 * MS
    reading, asked = c.poll(T0 + rtt, fault_reply(kind), sent=T0)
    assert reading.kind is Kind.FAULT and asked == [] and not reading.silent
    first = T0 + rtt + g
    reading, asked = c.poll(first, R[0], sent=first - 4 * MS)
    assert reading.kind is Kind.BASELINE and not reading.lost and asked == []
    assert reading.t_mono_ns == first and reading.n_set is None
    assert [(x.address, x.count) for x in c.log] == [FRAME_A, FRAME_A]
    due = first + p + 2 * g
    idle_until(c, first + g, due, R[0], g)
    reading, asked = c.poll(due, R[0], at=guard_times(due))
    assert asked == GUARD_WRITE and reading.n_set == (OTHER[n], n)
    assert reading.kind is Kind.BASELINE and not reading.lost


# --------------------------------------------------------------------------- another N


@pytest.mark.parametrize("n", range(5))
def test_a_restoration_finding_another_n_writes_the_runs_n_and_reads_it_back(n):
    c, back = restored(n)
    c.n = OTHER[n]  # the chip restarted
    reading, asked = c.poll(back, R[2], at=guard_times(back))
    assert asked == GUARD_WRITE
    assert reading.kind is Kind.BASELINE and reading.lost and reading.t_mono_ns == back
    assert reading.n_set == (OTHER[n], n)
    assert reading.frame_a == R[2].frame_a()
    assert c.n == n
    # A settle runs from the write: a change gives no row, no frame B.
    reading, asked = c.poll(back + GRID[n], R[3])
    assert reading.kind is Kind.IDLE and asked == [] and reading.n_set is None


@pytest.mark.parametrize("n", range(5))
def test_an_unchanged_reading_finding_another_n_is_a_baseline_with_the_write(n):
    c, deadline = at_deadline(n)
    c.n = OTHER[n]
    reading, asked = c.poll(deadline, R[0], at=guard_times(deadline))
    assert asked == GUARD_WRITE
    assert reading.kind is Kind.BASELINE and not reading.lost  # no result was lost
    assert reading.t_mono_ns == deadline and reading.frame_a == R[0].frame_a()
    assert reading.n_set == (OTHER[n], n)


@pytest.mark.parametrize("chip_n", [5, 255, 256, 0xFFFF])
@pytest.mark.parametrize("path", ["restoration", "unchanged"])
def test_a_chip_n_outside_0_to_4_ends_the_run_and_nothing_is_written(chip_n, path):
    if path == "restoration":
        c, t = restored(0)
    else:
        c, t = at_deadline(0)
    c.n = chip_n
    with pytest.raises(UnvalidatedError) as info:
        c.poll(t, R[2] if path == "restoration" else R[0])
    assert str(info.value) == UNVALIDATED.format(n=chip_n)
    assert [(x.address, x.count) for x in c.log[-2:]] == [FRAME_A, CONFIGURATION]
    assert all(x.written is None for x in c.log)


# --------------------------------------------------------------------------- failed guard steps


@pytest.mark.parametrize("n", [0, 4])
@pytest.mark.parametrize("kind", FAULT_KINDS)
@pytest.mark.parametrize("second", ["the run's N", "another N"])
def test_a_restorations_failed_n_read_is_a_failed_poll_and_the_next_answer_restores(
    n, kind, second
):
    c, back = restored(n)
    reading, asked = c.poll(
        back,
        R[2],
        conf=fault_reply(kind, 10),
        at={"configuration": (back, back + 2 * MS)},
    )
    assert asked == ["configuration"]
    assert reading.kind is Kind.FAULT and str(reading.fault) == kind
    assert reading.fault_frame == "configuration" and reading.t_mono_ns == back + 2 * MS
    assert reading.n_set is None
    # N=4: still no poll fully answered since the silence; N=0: 2 ms after a valid frame A.
    assert reading.silent is (n == 4)
    # Nothing moved: the next valid frame A is a restoration again (a second episode).
    again = back + GRID[n]
    if second == "another N":
        c.n = OTHER[n]
        reading, asked = c.poll(again, R[3], at=guard_times(again))
        assert asked == GUARD_WRITE and reading.n_set == (OTHER[n], n)
    else:
        reading, asked = c.poll(again, R[3])
        assert asked == ["configuration"] and reading.n_set is None
    assert reading.kind is Kind.BASELINE and reading.lost and reading.t_mono_ns == again
    assert reading.frame_a == R[3].frame_a()
    reading, asked = c.poll(again + GRID[n], R[3])
    assert reading.kind is Kind.IDLE and asked == []


@pytest.mark.parametrize("n", [0, 4])
@pytest.mark.parametrize(("reply", "kind"), WRITE_FAULTS)
def test_a_failed_write_is_a_failed_poll_then_no_write_until_its_settle_ended(n, reply, kind):
    """The write was sent: its settle runs whatever its reply. The next valid frame A
    restores (the guard found another N); inside the settle its guard writes nothing
    and it takes its baseline; the next guard after the deadline writes."""
    g = GRID[n]
    found = OTHER[n]
    c, back = restored(n)
    c.n = found
    w_done = back + 5 * MS
    reading, asked = c.poll(back, R[2], write=reply, at=guard_times(back))
    assert asked == ["configuration", "write"]
    assert reading.kind is Kind.FAULT and str(reading.fault) == kind
    assert reading.fault_frame == "write" and reading.t_mono_ns == w_done
    assert reading.n_set is None and c.n == found
    deadline = w_done + int(period(found)) + 2 * g
    again = back + g
    reading, asked = c.poll(again, R[3])
    assert asked == ["configuration"]  # another N, inside the settle: no write
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None
    t, k = changing_until(c, again + g, deadline, 4, g)
    reading, asked = c.poll(t, R[k])  # sent at or after the deadline: ends the settle
    assert reading.kind is Kind.IDLE and asked == []
    end = t
    unchanged = end + int(period(n)) + 2 * g  # the clock restarted at the settle's end
    idle_until(c, end + g, unchanged, R[k], g)
    reading, asked = c.poll(unchanged, R[k], at=guard_times(unchanged))
    assert asked == GUARD_WRITE  # the next guard after the deadline writes
    assert reading.kind is Kind.BASELINE and not reading.lost
    assert reading.n_set == (found, n) and c.n == n


@pytest.mark.parametrize("n", [0, 4])
@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_failed_read_back_still_carries_the_write_and_no_second_write_follows(n, kind):
    g = GRID[n]
    found = OTHER[n]
    c, back = restored(n)
    c.n = found
    reading, asked = c.poll(back, R[2], readback=fault_reply(kind, 10), at=guard_times(back))
    assert asked == GUARD_WRITE
    assert reading.kind is Kind.FAULT and str(reading.fault) == kind
    assert reading.fault_frame == "configuration" and reading.t_mono_ns == back + 8 * MS
    assert reading.n_set == (found, n)  # acknowledged
    assert c.n == n
    w_done = back + 5 * MS
    deadline = w_done + int(period(found)) + 2 * g
    again = back + g
    reading, asked = c.poll(again, R[3])
    assert asked == ["configuration"]  # the run's N: no second write
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None
    t, k = changing_until(c, again + g, deadline, 4, g)  # still settling: no row
    reading, asked = c.poll(t, R[k])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(t + g, R[k + 1])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]


@pytest.mark.parametrize("n", [0, 4])
@pytest.mark.parametrize("later", ["the restoration's N read", "the next write"])
def test_an_acknowledged_write_is_carried_once_whatever_fails_after_it(n, later):
    """A1: the write the chip acknowledged is carried by the reading of the poll that
    wrote (here a failed read-back), and by no other: a later failed guard step (the
    next restoration's N read, or the write a later restart calls for, refused) carries
    nothing."""
    g = GRID[n]
    found = OTHER[n]
    c, back = restored(n)
    c.n = found
    reading, asked = c.poll(back, R[2], readback=bytes([CSFAIL]), at=guard_times(back))
    assert asked == GUARD_WRITE and reading.kind is Kind.FAULT
    assert reading.n_set == (found, n)
    again = back + g
    if later == "the restoration's N read":
        reading, asked = c.poll(again, R[3], conf=bytes([NAK]))
        assert asked == ["configuration"] and reading.kind is Kind.FAULT
        assert str(reading.fault) == "nak" and reading.fault_frame == "configuration"
        assert reading.n_set is None
        reading, asked = c.poll(again + g, R[3])  # restores: the chip holds the run's N
        assert asked == ["configuration"] and reading.kind is Kind.BASELINE
        assert reading.n_set is None
        return
    reading, asked = c.poll(again, R[3])  # restores: the chip holds the run's N
    assert asked == ["configuration"] and reading.kind is Kind.BASELINE
    assert reading.n_set is None
    deadline = back + 5 * MS + int(period(found)) + 2 * g
    end = idle_until(c, again + g, deadline, R[3], g)
    reading, asked = c.poll(end, R[3])  # the settle's end
    assert reading.kind is Kind.IDLE and asked == []
    due = end + int(period(n)) + 2 * g
    idle_until(c, end + g, due, R[3], g)
    c.n = found  # the chip restarted again
    reading, asked = c.poll(due, R[3], write=bytes([NAK]), at=guard_times(due))
    assert asked == ["configuration", "write"] and reading.kind is Kind.FAULT
    assert str(reading.fault) == "nak" and reading.fault_frame == "write"
    assert reading.n_set is None


@pytest.mark.parametrize("n", [0, 4])
@pytest.mark.parametrize("shown", ["the N found", "a third N"])
def test_a_read_back_showing_another_n_is_not_applied(n, shown):
    g = GRID[n]
    found = OTHER[n]
    third = 2 if n != 2 else 3
    shows = found if shown == "the N found" else third
    c, back = restored(n)
    c.n = found
    reading, asked = c.poll(back, R[2], readback=shows, at=guard_times(back))
    assert asked == GUARD_WRITE
    assert reading.kind is Kind.FAULT and str(reading.fault) == "not_applied"
    assert reading.fault_frame == "configuration"  # the read-back is the request that failed
    assert reading.t_mono_ns == back + 8 * MS
    assert reading.n_set == (found, n)  # acknowledged all the same
    c.n = shows  # what the chip holds
    reading, asked = c.poll(back + g, R[3])
    assert asked == ["configuration"]  # inside the settle of that write: no write
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None


@pytest.mark.parametrize("kind", FAULT_KINDS)
@pytest.mark.parametrize("next_shows", ["the same result", "a change"])
def test_a_due_unchanged_readings_failed_n_read_moves_nothing(kind, next_shows):
    """N=2: the comparison bytes, the UNCHANGED clock and the segment stay: the next poll
    is still due (N read again, then frame B), or a change is a result."""
    n, g, p = 2, 20 * MS, 80 * MS
    c, _ = running(n)
    change = T0 + g
    d1 = change + p + 2 * g
    idle_until(c, change + g, d1, R[1], g)
    reading, asked = c.poll(d1, R[1], conf=fault_reply(kind, 10))
    assert asked == ["configuration"] and reading.kind is Kind.FAULT
    assert str(reading.fault) == kind and reading.fault_frame == "configuration"
    assert not reading.silent and reading.n_set is None
    t = d1 + g
    if next_shows == "a change":
        reading, asked = c.poll(t, R[2])
        assert reading.kind is Kind.RESULT and asked == ["frame_b"] and reading.t_mono_ns == t
        return
    reading, asked = c.poll(t, R[1])
    assert asked == UNCHANGED_READS and reading.kind is Kind.UNCHANGED
    assert reading.t_mono_ns == t
    d2 = change + 2 * p + 2 * g  # k = 2 from the change
    idle_until(c, t + g, d2 - 1, R[1], g)
    assert c.poll(d2 - 1, R[1])[0].kind is Kind.IDLE
    reading, asked = c.poll(d2, R[1])
    assert asked == UNCHANGED_READS and reading.kind is Kind.UNCHANGED


@pytest.mark.parametrize(("reply", "kind"), WRITE_FAULTS)
def test_a_due_unchanged_readings_failed_write_makes_the_next_answer_a_restoration(reply, kind):
    c, deadline = at_deadline(0)
    c.n = 4
    reading, asked = c.poll(deadline, R[0], write=reply, at=guard_times(deadline))
    assert asked == ["configuration", "write"] and reading.kind is Kind.FAULT
    assert str(reading.fault) == kind and reading.fault_frame == "write"
    assert reading.n_set is None
    reading, asked = c.poll(deadline + 10 * MS, R[0])
    assert asked == ["configuration"]  # a restoration; inside the write's settle
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None


@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_due_unchanged_readings_failed_read_back_carries_the_write(kind):
    c, deadline = at_deadline(0)
    c.n = 4
    reading, asked = c.poll(
        deadline, R[0], readback=fault_reply(kind, 10), at=guard_times(deadline)
    )
    assert asked == GUARD_WRITE and reading.kind is Kind.FAULT
    assert str(reading.fault) == kind and reading.fault_frame == "configuration"
    assert reading.n_set == (4, 0)
    reading, asked = c.poll(deadline + 10 * MS, R[0])
    assert asked == ["configuration"]  # a restoration: the chip holds 0, no second write
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None


# --------------------------------------------------------------------------- the settle


@pytest.mark.parametrize(("found", "n"), [(4, 0), (0, 4), (3, 4), (2, 4)])
@pytest.mark.parametrize("f_mhz", [50_000, 45_000, 49_500, 65_000])
def test_the_settle_lasts_one_old_period_and_two_polls_after_the_write(found, n, f_mhz):
    """The write's return + 2^found cycles (the frequency of the last valid frame A) + 2
    polls of the run's grid: 340 ms for 4 -> 0 at 50 Hz, 60, 200 and 120 ms for 0, 3, 2
    -> 4. Every frame A sent before it gives nothing; the first sent at or after it takes
    the comparison bytes (no row); the next change is a result."""
    g = GRID[n]
    regs = [r.with_(frequency=f_mhz) for r in R]
    c = Chip(Detector(n, 50))
    c.poll(T0, regs[0])
    due = T0 + math.ceil(period(n, f_mhz) + 2 * g)
    idle_until(c, T0 + g, due, regs[0], g)
    c.n = found
    w_done = due + 5 * MS
    reading, asked = c.poll(due, regs[0], at=guard_times(due))
    assert asked == GUARD_WRITE and reading.n_set == (found, n)
    x = w_done + period(found, f_mhz) + 2 * g
    inside = math.floor(x) - 1
    ends = math.ceil(x)
    t, k = due + g, 1
    while t < inside:
        reading, asked = c.poll(t, regs[k])
        assert reading.kind is Kind.IDLE and asked == [], t - w_done
        t, k = t + g, k + 1
    reading, asked = c.poll(inside, regs[k])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(ends, regs[k + 1])
    assert reading.kind is Kind.IDLE and asked == []  # takes the comparison bytes
    reading, asked = c.poll(ends + g, regs[k + 1])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(ends + 2 * g, regs[k + 2])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]
    assert reading.t_mono_ns == ends + 2 * g


def test_the_run_starts_write_settles_340_ms_after_its_ack_at_n_0():
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)))
    deadline = w + 340 * MS
    reading, asked = c.poll(w + 5 * MS, R[0])
    assert reading.kind is Kind.BASELINE and asked == [] and reading.n_set == (4, 0)
    t, k = changing_until(c, w + 15 * MS, deadline - 1, 1, 10 * MS)
    # Sent 1 ns before the deadline, returned after it: inside the settle (no row, and its
    # bytes are not taken).
    reading, asked = c.poll(deadline + 3 * MS, R[k], sent=deadline - 1)
    assert reading.kind is Kind.IDLE and asked == []
    end = deadline + 13 * MS
    reading, asked = c.poll(end, R[k + 1], sent=end - 3 * MS)
    assert reading.kind is Kind.IDLE and asked == []  # sent after it: takes R[k + 1]
    reading, asked = c.poll(end + 10 * MS, R[k + 1])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(end + 20 * MS, R[k + 2])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"] and reading.n_set is None


@pytest.mark.parametrize(("found", "n", "length"), [(4, 0, 340 * MS), (0, 4, 60 * MS)])
def test_a_frame_a_sent_exactly_at_the_deadline_ends_the_settle(found, n, length):
    g = GRID[n]
    w = T0
    c = Chip(Detector(n, 50, write=NWrite(found, n, w)))
    deadline = w + length
    c.poll(w + 5 * MS, R[0])
    t, k = changing_until(c, w + 5 * MS + g, deadline - 1, 1, g)
    reading, asked = c.poll(deadline - 1, R[k])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(deadline, R[k + 1])  # sent (and returned) at the deadline
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(deadline + g, R[k + 2])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]


@pytest.mark.parametrize(("sent", "ended"), [(-1, False), (0, True)])
def test_a_baseline_ends_the_settle_only_when_its_frame_a_was_sent_at_or_after_it(sent, ended):
    """The run start's write 4 -> 0 (deadline 340 ms after its ACK); failed polls, then a
    restoration whose frame A is sent 1 ns before the deadline or at it, returning 3 ms
    after it. Sent before: the settle goes on (the invalid result may still arrive), so
    the next frame A, sent after the deadline, ends it with no row whatever it shows;
    sent at it: that baseline ended the settle and the next change is a result."""
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)))
    deadline = w + 340 * MS
    assert c.poll(w + 5 * MS, R[0])[0].kind is Kind.BASELINE
    t = idle_until(c, w + 15 * MS, w + 315 * MS, R[0], 10 * MS)  # the last at w + 305 ms
    while t < deadline:  # w + 315, 325, 335 ms: a NAK each
        reading, asked = c.poll(t + 2 * MS, fault_reply("nak"), sent=t)
        assert reading.kind is Kind.FAULT and asked == []
        t += 10 * MS
    back = deadline + 3 * MS
    reading, asked = c.poll(back, R[1], sent=deadline + sent)
    assert asked == ["configuration"]  # a restoration: the chip holds the run's N
    assert reading.kind is Kind.BASELINE and reading.lost and reading.t_mono_ns == back
    nxt = deadline + 13 * MS
    reading, asked = c.poll(nxt, R[2], sent=nxt - 3 * MS)
    if ended:
        assert reading.kind is Kind.RESULT and asked == ["frame_b"]
        assert reading.t_mono_ns == nxt and reading.frame_a == R[2].frame_a()
    else:  # the settle's end: R[2] taken, no row
        assert reading.kind is Kind.IDLE and asked == []
        reading, asked = c.poll(nxt + 10 * MS, R[3], sent=nxt + 7 * MS)
        assert reading.kind is Kind.RESULT and asked == ["frame_b"]


@pytest.mark.parametrize("n", [0, 4])
def test_the_settles_end_restarts_the_unchanged_clock_at_k_1(n):
    g, p = GRID[n], int(period(n))
    found = OTHER[n]
    w = T0
    c = Chip(Detector(n, 50, write=NWrite(found, n, w)))
    deadline = w + int(period(found)) + 2 * g
    c.poll(w + 5 * MS, R[0])
    # A steady input: inside the settle no deadline is due (no N read, no frame B).
    idle_until(c, w + 5 * MS + g, deadline, R[0], g)
    end = deadline + 7 * MS
    reading, asked = c.poll(end, R[0], sent=end - 5 * MS)  # the clock starts at its return
    assert reading.kind is Kind.IDLE and asked == []
    first = end + p + 2 * g
    idle_until(c, end + g, first - 1, R[0], g)
    assert c.poll(first - 1, R[0])[0].kind is Kind.IDLE
    reading, asked = c.poll(first, R[0])
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS
    assert reading.t_mono_ns == first


# The chip after a write of 4 -> 0 (ADR 0024, "Transition": at most one old period after the
# ACK; here +241 ms): the interval in progress ends with the old length and the new scaling,
# then results every 20 ms.
INVALID = Regs().with_(
    voltage=Regs().voltage * 4,
    frequency=8_400,
    current=(Regs().current[0] * 4, Regs().current[1] * 4),
    power=(Regs().power[0] * 16, Regs().power[1] * 16),
)


def _after_4_to_0(t: int, w: int) -> Regs:
    if t < w + 241 * MS:
        return R[0]
    if t < w + 261 * MS:
        return INVALID
    return R[1 + (t - w - 261 * MS) // (20 * MS)]


def test_the_invalid_result_of_a_4_to_0_write_is_never_a_row():
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)))
    readings, rows = [], []
    t = w + 5 * MS
    while t < w + 700 * MS:
        regs = _after_4_to_0(t, w)
        reading, asked = c.poll(t, regs)
        readings.append((t, regs, reading.kind, asked))
        if reading.kind in (Kind.RESULT, Kind.UNCHANGED):
            rows.append((t, reading.frame_a, reading.frame_b))
        t += 10 * MS
    shown = [regs for t, regs, _, _ in readings]
    assert INVALID in shown  # the chip showed it, twice
    # Before the deadline (340 ms after the ACK): the baseline, then nothing.
    assert [kind for t, _, kind, _ in readings if t < w + 340 * MS] == [Kind.BASELINE] + [
        Kind.IDLE
    ] * 33
    assert all(asked == [] for t, _, _, asked in readings if t < w + 360 * MS)
    # From the result after the one the settle's end took (R[5]), each is a row, none missed.
    assert rows == [
        (w + (365 + 20 * k) * MS, R[6 + k].frame_a(), R[6 + k].frame_b()) for k in range(17)
    ]
    assert {kind for t, _, kind, _ in readings if t >= w + 365 * MS} == {Kind.RESULT, Kind.IDLE}


def test_the_invalid_result_is_no_row_when_the_frame_a_sent_before_the_deadline_times_out():
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)))
    deadline = w + 340 * MS
    t = w + 5 * MS
    while t < deadline - 10 * MS:
        reading, asked = c.poll(t, _after_4_to_0(t, w))
        assert reading.kind in (Kind.BASELINE, Kind.IDLE) and asked == []
        t += 10 * MS
    reading, _ = c.poll(deadline - 1 + 100 * MS, fault_reply("timeout"), sent=deadline - 1)
    assert reading.kind is Kind.FAULT and reading.silent  # across the deadline
    back = deadline + 110 * MS
    reading, asked = c.poll(back, _after_4_to_0(back, w))
    assert reading.kind is Kind.BASELINE and reading.lost and asked == ["configuration"]
    assert reading.frame_a != INVALID.frame_a()
    nxt = back + 20 * MS  # the next result
    reading, asked = c.poll(nxt, _after_4_to_0(nxt, w))
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]
    assert reading.frame_a == _after_4_to_0(nxt, w).frame_a() != INVALID.frame_a()


# The chip after a write of 0 -> 4: the invalid result within one old period (20 ms)
# after the ACK, the next one 320 ms after it.
INVALID_UP = Regs().with_(voltage=1_629, frequency=7_170, power=(1_022, 910))


def _after_0_to_4(t: int, w: int) -> Regs:
    if t < w + 15 * MS:
        return R[0]
    if t < w + 335 * MS:
        return INVALID_UP
    return R[1 + (t - w - 335 * MS) // (320 * MS)]


@pytest.mark.parametrize("timed_out", [False, True])
def test_the_invalid_result_of_a_0_to_4_write_is_never_a_row_nor_unchanged(timed_out):
    w = T0
    c = Chip(Detector(4, 50, write=NWrite(0, 4, w)))
    deadline = w + 60 * MS
    rows = []
    t = w + 10 * MS
    while t < w + 1_000 * MS:
        if timed_out and t == w + 50 * MS:
            reading, _ = c.poll(deadline - 1 + 100 * MS, fault_reply("timeout"), sent=deadline - 1)
            assert reading.kind is Kind.FAULT and not reading.silent
            t = deadline - 1 + 110 * MS
            continue
        regs = _after_0_to_4(t, w)
        reading, asked = c.poll(t, regs)
        if reading.kind in (Kind.RESULT, Kind.UNCHANGED):
            rows.append((reading.kind, reading.frame_a, reading.frame_b))
        t += 20 * MS
    # The three valid results after it (w + 335, 655, 975 ms), each a row; no UNCHANGED.
    assert rows == [(Kind.RESULT, r.frame_a(), r.frame_b()) for r in (R[1], R[2], R[3])]


@pytest.mark.parametrize("extra", [0, 1])
def test_a_stall_inside_a_settle_starts_no_segment_and_moves_the_reference(extra):
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)))
    assert c.poll(w + 5 * MS, R[0])[0].kind is Kind.BASELINE
    assert c.poll(w + 15 * MS, R[1])[0].kind is Kind.IDLE
    stall = w + 60 * MS  # 45 ms after the last request: over one period, no poll failed
    reading, asked = c.poll(stall, R[2])
    assert reading.kind is Kind.IDLE and asked == [] and not reading.lost
    done = stall + WIRE + 20 * MS + extra  # one period (+ 1 ns) from the stalled frame A
    reading, _ = c.poll(done, fault_reply("nak"), sent=done - 2 * MS)
    assert reading.kind is Kind.FAULT and reading.silent is (extra == 1)


@pytest.mark.parametrize("n", [0, 4])
def test_a_stall_ending_a_settle_starts_no_segment(n):
    g = GRID[n]
    found = OTHER[n]
    w = T0
    c = Chip(Detector(n, 50, write=NWrite(found, n, w)))
    deadline = w + int(period(found)) + 2 * g
    assert c.poll(w + 10 * MS, R[0])[0].kind is Kind.BASELINE
    last = w + 10 * MS
    if n == 0:
        t, k = changing_until(c, w + 20 * MS, deadline - 5 * MS, 1, g)
        last = t - g
    late = max(deadline, last) + 300 * MS  # over the loss threshold, no poll failed
    reading, asked = c.poll(late, R[30])
    assert reading.kind is Kind.IDLE and asked == [] and not reading.lost
    reading, asked = c.poll(late + g, R[30])
    assert reading.kind is Kind.IDLE and asked == []  # its bytes taken
    reading, asked = c.poll(late + 2 * g, R[31])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]


def test_a_silence_inside_a_settle_restores_as_anywhere():
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)))
    deadline = w + 340 * MS
    assert c.poll(w + 5 * MS, R[0])[0].kind is Kind.BASELINE
    reading, _ = c.poll(w + 115 * MS, fault_reply("timeout"), sent=w + 15 * MS)
    assert reading.kind is Kind.FAULT and reading.silent
    back = w + 125 * MS
    reading, asked = c.poll(back, R[1])
    assert asked == ["configuration"]
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None
    t, k = changing_until(c, back + 10 * MS, deadline, 2, 10 * MS)  # still settling
    reading, asked = c.poll(t, R[k])
    assert reading.kind is Kind.IDLE and asked == []  # the settle's end
    reading, asked = c.poll(t + 10 * MS, R[k + 1])
    assert reading.kind is Kind.RESULT


def test_no_write_inside_a_settle_and_the_next_guard_after_it_writes():
    """The run start's write (4 -> 0) acknowledged; the chip restarts inside its settle:
    the restoration finds 4, writes nothing and takes its baseline; after the deadline,
    the first guard (an UNCHANGED deadline) writes."""
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)), n=0)
    deadline = w + 340 * MS
    assert c.poll(w + 5 * MS, R[0])[0].n_set == (4, 0)
    reading, _ = c.poll(w + 115 * MS, fault_reply("timeout"), sent=w + 15 * MS)
    assert reading.silent
    c.n = 4  # the mains came back: N=4 from the flash
    back = w + 125 * MS
    reading, asked = c.poll(back, R[1])
    assert asked == ["configuration"]
    assert reading.kind is Kind.BASELINE and reading.lost and reading.n_set is None
    t, k = changing_until(c, back + 10 * MS, deadline, 2, 10 * MS)
    end = t
    reading, asked = c.poll(end, R[k])
    assert reading.kind is Kind.IDLE and asked == []
    first = end + 40 * MS  # k = 1 from the settle's end: one period + 2 polls
    idle_until(c, end + 10 * MS, first, R[k], 10 * MS)
    reading, asked = c.poll(first, R[k], at=guard_times(first))
    assert asked == GUARD_WRITE
    assert reading.kind is Kind.BASELINE and not reading.lost and reading.n_set == (4, 0)
    writes = [x for x in c.log if x.written is not None]
    assert len(writes) == 1 and writes[0].t_send_ns >= deadline


def test_a_second_write_sets_a_second_settle():
    w = T0
    c = Chip(Detector(0, 50, write=NWrite(4, 0, w)), n=0)
    first_deadline = w + 340 * MS
    c.poll(w + 5 * MS, R[0])
    end = idle_until(c, w + 15 * MS, first_deadline, R[0], 10 * MS)
    assert c.poll(end, R[0])[0].kind is Kind.IDLE  # the first settle's end
    idle_until(c, end + 10 * MS, end + 40 * MS, R[0], 10 * MS)
    reading, asked = c.poll(end + 40 * MS, R[0])
    assert reading.kind is Kind.UNCHANGED and asked == UNCHANGED_READS
    c.n = 4  # a second restart
    due = end + 60 * MS  # k = 2
    idle_until(c, end + 50 * MS, due, R[0], 10 * MS)
    reading, asked = c.poll(due, R[0], at=guard_times(due))
    assert asked == GUARD_WRITE and reading.n_set == (4, 0) and not reading.lost
    second_deadline = due + 5 * MS + 340 * MS
    t, k = changing_until(c, due + 10 * MS, second_deadline - 1, 1, 10 * MS)
    reading, asked = c.poll(second_deadline - 1, R[k])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(second_deadline, R[k + 1])
    assert reading.kind is Kind.IDLE and asked == []
    reading, asked = c.poll(second_deadline + 10 * MS, R[k + 2])
    assert reading.kind is Kind.RESULT and asked == ["frame_b"]


# --------------------------------------------------------------------------- the run start's write


@pytest.mark.parametrize(("found", "n"), [(4, 0), (0, 4), (2, 3)])
def test_the_run_starts_write_is_carried_by_the_first_reading_only(found, n):
    g = GRID[n]
    c = Chip(Detector(n, 50, write=NWrite(found, n, T0)))
    reading, _ = c.poll(T0 + 5 * MS, R[0])
    assert reading.kind is Kind.BASELINE and reading.n_set == (found, n)
    later = []
    t = T0 + 5 * MS + g
    k = 1
    while t < T0 + 2_000 * MS:
        reading, _ = c.poll(t, R[k // 4])
        later.append(reading)
        t += g
        k += 1
    assert {r.kind for r in later} >= {Kind.IDLE, Kind.RESULT}
    assert all(r.n_set is None for r in later)


@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_first_reading_that_failed_carries_the_run_starts_write(kind):
    c = Chip(Detector(0, 50, write=NWrite(4, 0, T0)))
    reading, _ = c.poll(T0 + 5 * MS, fault_reply(kind), sent=T0 + 3 * MS)
    assert reading.kind is Kind.FAULT and not reading.silent and reading.n_set == (4, 0)
    reading, asked = c.poll(T0 + 15 * MS, R[0])
    assert reading.kind is Kind.BASELINE and reading.n_set is None
    assert not reading.lost and asked == []  # nothing lost: no restoration, no N read


# --------------------------------------------------------------------------- no guard


@pytest.mark.parametrize("n", [0, 4])
def test_without_the_guard_neither_n_is_read_nor_written(n):
    """``guard=False`` (a capture made before ADR 0024): today's requests only, the chip
    at another N or not."""
    g, p = GRID[n], int(period(n))
    c = Chip(Detector(n, 50, guard=False), n=OTHER[n])
    c.poll(T0, R[0])
    deadline = T0 + p + 2 * g
    idle_until(c, T0 + g, deadline, R[0], g)
    reading, asked = c.poll(deadline, R[0])
    assert reading.kind is Kind.UNCHANGED and asked == ["frame_b"]
    back = silence(c, deadline + g) + g
    reading, asked = c.poll(back, R[1])
    assert reading.kind is Kind.BASELINE and reading.lost and asked == []
    assert {(x.address, x.count) for x in c.log} == {(0x0002, 32), (0x0022, 12)}


# --------------------------------------------------------------------------- N=4 with the guard


def test_at_n_4_the_silence_clock_restarts_at_the_return_of_a_restorations_n_read():
    """N=4 keeps today's rule: the threshold counts from the return of the last read of
    the last poll fully answered; a restoration's last read is its N read."""
    c, back = restored(4)
    conf_done = back + 60 * MS
    reading, asked = c.poll(back, R[2], at={"configuration": (back + 1 * MS, conf_done)})
    assert asked == ["configuration"] and reading.kind is Kind.BASELINE
    reading, _ = c.poll(conf_done + 280 * MS - 1, fault_reply("nak"), sent=conf_done + 270 * MS)
    assert reading.kind is Kind.FAULT and not reading.silent
    reading, _ = c.poll(conf_done + 280 * MS, fault_reply("nak"), sent=conf_done + 279 * MS)
    assert reading.silent


def test_at_n_4_the_silence_clock_restarts_at_the_return_of_a_write_polls_read_back():
    c, deadline = at_deadline(4)
    c.n = 0
    times = {
        "configuration": (deadline, deadline + 3 * MS),
        "write": (deadline + 3 * MS, deadline + 5 * MS),
        "readback": (deadline + 5 * MS, deadline + 50 * MS),
    }
    reading, asked = c.poll(deadline, R[0], at=times)
    assert asked == GUARD_WRITE and reading.kind is Kind.BASELINE
    last = deadline + 50 * MS
    reading, _ = c.poll(last + 280 * MS - 1, fault_reply("nak"), sent=last + 270 * MS)
    assert not reading.silent
    reading, _ = c.poll(last + 280 * MS, fault_reply("nak"), sent=last + 279 * MS)
    assert reading.silent
