"""Result detection (docs/output-formats.md, "Results, `seq` and segments").

``Detector`` is fed transactions with chosen stamps (a pure object): the
baseline, what a change is, when frame B is asked for, the pending result of a
failed frame B, the UNCHANGED deadlines to the nanosecond, the frequency they
use, and the silence threshold (one result period minus two polls: 280 ms at
50 Hz). Every transaction here has t_send == t_done (zero round trip), so a
duration means the same from either stamp. The run is at N=4 with ADR 0024's
restart guard: a restoration and a due UNCHANGED reading read N first (``Drive``
answers the run's N at once), which changes no rule here; the other N are
test_mcp39f_accumulation.py's.
"""

import pytest
from mcp39f.device.polling import Detector, Kind
from mcp39f_support import (
    FAULT_KINDS,
    MS,
    POLL_NS,
    THRESHOLD_50HZ_NS,
    Drive,
    Regs,
    ack_reply,
    fault_reply,
)

T0 = 5_000 * 1_000_000_000  # a monotonic stamp far from zero
R0 = Regs()
R1 = Regs().nth(1)
R2 = Regs().nth(2)
DEADLINE_1 = 360 * MS  # k result periods plus two polls, k = 1 at 50 Hz: 1 x 320 ms + 2 x 20 ms


def drive() -> Drive:
    return Drive(Detector(4, 50))


def idle(d: Drive, start: int, end: int, regs: Regs) -> int:
    """Polls every 20 ms in [start, end): each must be IDLE; returns the next tick."""
    t = start
    while t < end:
        reading, asked = d.poll(t, regs)
        assert reading.kind is Kind.IDLE and not asked, (t, reading)
        t += POLL_NS
    return t


def with_result(d: Drive, change_at: int, regs: Regs) -> None:
    reading, asked = d.poll(change_at, regs, regs, b_at=change_at + 3 * MS)
    assert asked and reading.kind is Kind.RESULT
    assert reading.t_mono_ns == change_at


# --------------------------------------------------------------------------- baseline, change


def test_the_first_valid_answer_is_a_baseline_without_frame_b():
    d = drive()
    reading, asked = d.poll(T0, R0)
    assert not asked
    assert reading.kind is Kind.BASELINE
    assert reading.t_mono_ns == T0
    assert reading.frame_a == R0.frame_a()
    assert d.conf_asked_at == []  # no restart guard at the run's first answer


def test_the_same_measurement_again_is_idle():
    d = drive()
    d.poll(T0, R0)
    reading, asked = d.poll(T0 + POLL_NS, R0)
    assert reading.kind is Kind.IDLE and not asked
    assert reading.t_mono_ns == T0 + POLL_NS


@pytest.mark.parametrize("position", range(4, 32))
def test_a_change_in_any_measurement_byte_is_a_result(position):
    d = drive()
    d.poll(T0, R0)
    changed = bytearray(R0.frame_a())
    changed[position] ^= 0x01
    b_payload = R1.frame_b()
    reading, asked = d.poll(
        T0 + POLL_NS, ack_reply(bytes(changed)), ack_reply(b_payload), b_at=T0 + POLL_NS + 4 * MS
    )
    assert asked
    assert reading.kind is Kind.RESULT
    assert reading.t_mono_ns == T0 + POLL_NS  # the read of frame A that showed it
    assert reading.frame_a == bytes(changed)
    assert reading.frame_b == b_payload


@pytest.mark.parametrize("position", range(4))
def test_status_or_version_changing_alone_is_not_a_result(position):
    d = drive()
    d.poll(T0, R0)
    changed = bytearray(R0.frame_a())
    changed[position] ^= 0x81
    reading, asked = d.poll(T0 + POLL_NS, ack_reply(bytes(changed)))
    assert reading.kind is Kind.IDLE and not asked


def test_frame_b_is_asked_once_per_change():
    d = drive()
    d.poll(T0, R0)
    with_result(d, T0 + POLL_NS, R1)
    idle(d, T0 + 2 * POLL_NS, T0 + 12 * POLL_NS, R1)
    with_result(d, T0 + 12 * POLL_NS, R2)
    assert d.b_asked_at == [T0 + POLL_NS, T0 + 12 * POLL_NS]


def test_a_change_back_to_an_older_result_is_a_result():
    d = drive()
    d.poll(T0, R0)
    with_result(d, T0 + POLL_NS, R1)
    idle(d, T0 + 2 * POLL_NS, T0 + 17 * POLL_NS, R1)
    with_result(d, T0 + 17 * POLL_NS, R0)


# --------------------------------------------------------------------------- frame B fails


@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_failed_frame_b_keeps_the_result_pending_with_its_first_time(kind):
    d = drive()
    d.poll(T0, R0)
    first = T0 + POLL_NS
    reading, asked = d.poll(first, R1, fault_reply(kind, 12), b_at=first + 3 * MS)
    assert asked
    assert reading.kind is Kind.FAULT
    assert str(reading.fault) == kind and reading.fault_frame == "B"
    assert not reading.silent
    # The next poll sees the same change and reads frame B again.
    second = first + POLL_NS
    reading, asked = d.poll(second, R1, R1, b_at=second + 3 * MS)
    assert asked
    assert reading.kind is Kind.RESULT
    assert reading.t_mono_ns == first
    assert reading.frame_a == R1.frame_a() and reading.frame_b == R1.frame_b()
    # Settled: the change is no longer pending.
    reading, asked = d.poll(second + POLL_NS, R1)
    assert reading.kind is Kind.IDLE and not asked


def test_frame_b_failing_three_times_keeps_the_first_time():
    d = drive()
    d.poll(T0, R0)
    first = T0 + POLL_NS
    for k, kind in enumerate(["nak", "timeout", "bad_reply"]):
        t = first + k * POLL_NS
        reading, asked = d.poll(t, R1, fault_reply(kind, 12), b_at=t + 2 * MS)
        assert asked and reading.kind is Kind.FAULT and reading.fault_frame == "B"
    t = first + 3 * POLL_NS
    reading, asked = d.poll(t, R1, R1, b_at=t + 2 * MS)
    assert reading.kind is Kind.RESULT and reading.t_mono_ns == first


def test_a_failed_frame_a_between_keeps_the_pending_result():
    d = drive()
    d.poll(T0, R0)
    first = T0 + POLL_NS
    d.poll(first, R1, fault_reply("checksum_failed", 12), b_at=first + 2 * MS)
    reading, asked = d.poll(first + POLL_NS, fault_reply("timeout"))
    assert reading.kind is Kind.FAULT and reading.fault_frame == "A" and not asked
    t = first + 2 * POLL_NS
    reading, asked = d.poll(t, R1, R1, b_at=t + 2 * MS)
    assert reading.kind is Kind.RESULT and reading.t_mono_ns == first


@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_failed_frame_a_is_a_fault_without_frame_b(kind):
    d = drive()
    d.poll(T0, R0)
    reading, asked = d.poll(T0 + POLL_NS, fault_reply(kind))
    assert not asked
    assert reading.kind is Kind.FAULT
    assert str(reading.fault) == kind and reading.fault_frame == "A"
    assert not reading.silent


@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_fault_at_the_first_poll_comes_before_any_baseline(kind):
    d = drive()
    reading, asked = d.poll(T0, fault_reply(kind))
    assert reading.kind is Kind.FAULT and not asked and not reading.silent
    reading, asked = d.poll(T0 + POLL_NS, R0)
    assert reading.kind is Kind.BASELINE and not asked
    assert reading.t_mono_ns == T0 + POLL_NS
    # ADR 0024: nothing lost, so no restoration: N is not read.
    assert not reading.lost and d.conf_asked_at == []


# --------------------------------------------------------------------------- UNCHANGED


def test_unchanged_deadlines_k_1_2_3_to_the_nanosecond():
    d = drive()
    d.poll(T0, R0)
    change = T0 + POLL_NS
    with_result(d, change, R1)
    t = change + POLL_NS
    deadlines = []
    for k in (1, 2, 3):
        deadline = change + k * 320 * MS + 40 * MS
        deadlines.append(deadline)
        t = idle(d, t, deadline - 1, R1)
        reading, asked = d.poll(deadline - 1, R1)
        assert reading.kind is Kind.IDLE and not asked, k
        fresh_b = R1.with_(apparent=(1000 + k, 2000 + k))
        reading, asked = d.poll(deadline, R1, fresh_b, b_at=deadline + 3 * MS)
        assert asked, k
        assert reading.kind is Kind.UNCHANGED, k
        assert reading.t_mono_ns == deadline  # that read's time
        assert reading.frame_a == R1.frame_a()
        assert reading.frame_b == fresh_b.frame_b()  # the registers read again
        t = deadline + POLL_NS
    assert d.conf_asked_at == deadlines  # ADR 0024: N read before each UNCHANGED reading


def test_an_unchanged_read_after_its_deadline_keeps_the_next_deadline():
    d = drive()
    d.poll(T0, R0)
    change = T0 + POLL_NS
    with_result(d, change, R1)
    idle(d, change + POLL_NS, change + DEADLINE_1, R1)
    late = change + DEADLINE_1 + 7 * MS
    reading, asked = d.poll(late, R1, R1, b_at=late + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED and reading.t_mono_ns == late
    second = change + 2 * 320 * MS + 40 * MS  # from the change, not from the late read
    idle(d, late + POLL_NS, second - 1, R1)
    reading, asked = d.poll(second - 1, R1)
    assert reading.kind is Kind.IDLE
    reading, asked = d.poll(second, R1, R1, b_at=second + 2 * MS)
    assert reading.kind is Kind.UNCHANGED and reading.t_mono_ns == second


def test_a_change_between_deadlines_restarts_the_count():
    d = drive()
    d.poll(T0, R0)
    change = T0 + POLL_NS
    with_result(d, change, R1)
    deadline_1 = change + DEADLINE_1
    idle(d, change + POLL_NS, deadline_1, R1)
    reading, _ = d.poll(deadline_1, R1, R1, b_at=deadline_1 + 2 * MS)
    assert reading.kind is Kind.UNCHANGED
    new_change = deadline_1 + 100 * MS
    idle(d, deadline_1 + POLL_NS, new_change, R1)
    with_result(d, new_change, R2)
    # The old k = 2 deadline passes without a row; the new k = 1 comes 360 ms after.
    restart = new_change + DEADLINE_1
    idle(d, new_change + POLL_NS, restart - 1, R2)
    reading, _ = d.poll(restart - 1, R2)
    assert reading.kind is Kind.IDLE
    reading, asked = d.poll(restart, R2, R2, b_at=restart + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED


def test_the_first_unchanged_deadline_counts_from_the_baseline():
    """The first row of a segment is the first change or the first UNCHANGED deadline."""
    d = drive()
    d.poll(T0, R0)
    deadline = T0 + DEADLINE_1
    idle(d, T0 + POLL_NS, deadline - 1, R0)
    reading, _ = d.poll(deadline - 1, R0)
    assert reading.kind is Kind.IDLE
    reading, asked = d.poll(deadline, R0, R0, b_at=deadline + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED and reading.t_mono_ns == deadline


def test_after_a_retried_frame_b_the_deadlines_count_from_the_first_read():
    """The result's time is the first read that showed it; so is the change the
    UNCHANGED deadlines count from, not the poll that read frame B again."""
    d = drive()
    d.poll(T0, R0)
    first = T0 + POLL_NS
    reading, _ = d.poll(first, R1, fault_reply("nak", 12), b_at=first + 2 * MS)
    assert reading.kind is Kind.FAULT
    retry = first + POLL_NS
    reading, asked = d.poll(retry, R1, R1, b_at=retry + 2 * MS)
    assert asked and reading.kind is Kind.RESULT and reading.t_mono_ns == first
    deadline = first + DEADLINE_1
    idle(d, retry + POLL_NS, deadline - 1, R1)
    reading, asked = d.poll(deadline - 1, R1)
    assert reading.kind is Kind.IDLE and not asked
    reading, asked = d.poll(deadline, R1, R1, b_at=deadline + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED and reading.t_mono_ns == deadline


def test_a_new_segment_counts_its_deadlines_from_k_1_again():
    """A baseline restarts the count; the k reached in the old segment is gone."""
    d = drive()
    d.poll(T0, R0)
    change = T0 + POLL_NS
    with_result(d, change, R1)
    deadline = change + DEADLINE_1
    idle(d, change + POLL_NS, deadline, R1)
    reading, asked = d.poll(deadline, R1, R1, b_at=deadline + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED  # the count is at k = 2 now
    base = deadline + 300 * MS  # the host did not poll for 298 ms: a new segment
    reading, asked = d.poll(base, R1)
    assert reading.kind is Kind.BASELINE and not asked
    first = base + DEADLINE_1  # k = 1 from the baseline, not k = 2 (base + 680 ms)
    idle(d, base + POLL_NS, first - 1, R1)
    reading, asked = d.poll(first - 1, R1)
    assert reading.kind is Kind.IDLE and not asked
    reading, asked = d.poll(first, R1, R1, b_at=first + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED and reading.t_mono_ns == first


def test_a_failed_frame_b_at_a_deadline_asks_again_at_the_next_poll():
    d = drive()
    d.poll(T0, R0)
    change = T0 + POLL_NS
    with_result(d, change, R1)
    deadline = change + DEADLINE_1
    idle(d, change + POLL_NS, deadline, R1)
    reading, asked = d.poll(deadline, R1, fault_reply("nak", 12), b_at=deadline + 2 * MS)
    assert asked and reading.kind is Kind.FAULT and reading.fault_frame == "B"
    t = deadline + POLL_NS
    reading, asked = d.poll(t, R1, R1, b_at=t + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED and reading.t_mono_ns == t


# --------------------------------------------------------------------------- frequency


def _deadline_case(frequency_mhz: int, idle_until: int, at: int) -> None:
    """With frame A reporting ``frequency_mhz``: IDLE at ``idle_until``, UNCHANGED at ``at``."""
    base = R0.with_(frequency=frequency_mhz)
    changed = base.with_(current=(9_999, 8_888))
    d = drive()
    d.poll(T0, base)
    change = T0 + POLL_NS
    with_result(d, change, changed)
    idle(d, change + POLL_NS, change + idle_until, changed)
    reading, asked = d.poll(change + idle_until, changed)
    assert reading.kind is Kind.IDLE and not asked
    reading, asked = d.poll(change + at, changed, changed, b_at=change + at + 2 * MS)
    assert asked and reading.kind is Kind.UNCHANGED


def test_the_period_follows_the_measured_frequency_49_5_hz():
    # 16 / 49.5 Hz = 323232323.23 ns: deadline 1 at 363232323.23 ns after the change.
    _deadline_case(49_500, 363_232_322, 363_232_324)


def test_the_period_follows_the_measured_frequency_50_hz():
    _deadline_case(50_000, 360 * MS - 1, 360 * MS)


@pytest.mark.parametrize(
    ("frequency_mhz", "before", "at"),
    [
        (45_000, 395_555_554, 395_555_556),  # 16 / 45 Hz = 355555555.56 ns, in range
        (65_000, 286_153_845, 286_153_847),  # 16 / 65 Hz = 246153846.15 ns, in range
    ],
)
def test_the_range_edges_45_and_65_hz_are_measured_frequencies(frequency_mhz, before, at):
    _deadline_case(frequency_mhz, before, at)


@pytest.mark.parametrize("frequency_mhz", [44_999, 65_001, 0, 0xFFFF])
def test_a_frequency_out_of_45_to_65_hz_uses_the_configured_mains(frequency_mhz):
    _deadline_case(frequency_mhz, 360 * MS - 1, 360 * MS)


# --------------------------------------------------------------------------- silence


def _settled(d: Drive) -> int:
    """Baseline, one result, idle polls; returns the stamp of the last valid poll."""
    d.poll(T0, R0)
    with_result(d, T0 + POLL_NS, R1)
    idle(d, T0 + 2 * POLL_NS, T0 + 6 * POLL_NS, R1)
    return T0 + 5 * POLL_NS


def _fail_every_poll(d: Drive, start: int, end: int, kind: str = "timeout") -> list:
    out = []
    t = start
    while t < end:
        reading, asked = d.poll(t, fault_reply(kind))
        assert reading.kind is Kind.FAULT and not asked
        out.append(reading)
        t += POLL_NS
    return out


def test_a_failed_poll_one_ns_short_of_the_threshold_is_not_silent():
    d = drive()
    last = _settled(d)
    readings = _fail_every_poll(d, last + POLL_NS, last + THRESHOLD_50HZ_NS - 1)
    reading, _ = d.poll(last + THRESHOLD_50HZ_NS - 1, fault_reply("nak"))
    assert not any(r.silent for r in readings + [reading])


def test_a_failed_poll_at_the_threshold_is_silent():
    d = drive()
    last = _settled(d)
    _fail_every_poll(d, last + POLL_NS, last + THRESHOLD_50HZ_NS)
    reading, _ = d.poll(last + THRESHOLD_50HZ_NS, fault_reply("nak"))
    assert reading.silent
    reading, _ = d.poll(last + THRESHOLD_50HZ_NS + POLL_NS, fault_reply("timeout"))
    assert reading.silent  # still silent until a valid answer


def test_the_next_answer_one_ns_short_of_the_threshold_continues_the_segment():
    d = drive()
    last = _settled(d)
    _fail_every_poll(d, last + POLL_NS, last + THRESHOLD_50HZ_NS - 1)
    at = last + THRESHOLD_50HZ_NS - 1
    reading, asked = d.poll(at, R2, R2, b_at=at + 2 * MS)
    assert asked and reading.kind is Kind.RESULT and reading.t_mono_ns == at


@pytest.mark.parametrize("extra", [0, 1, 300 * MS])
def test_the_next_answer_at_or_past_the_threshold_is_a_baseline(extra):
    d = drive()
    last = _settled(d)
    at = last + THRESHOLD_50HZ_NS + extra
    _fail_every_poll(d, last + POLL_NS, at)
    reading, asked = d.poll(at, R2)
    assert not asked
    assert reading.kind is Kind.BASELINE and reading.t_mono_ns == at
    assert d.conf_asked_at == [at]  # ADR 0024: a restoration reads N first
    # The baseline set the comparison bytes: the same measurement is idle.
    reading, asked = d.poll(at + POLL_NS, R2)
    assert reading.kind is Kind.IDLE and not asked


def test_a_pending_change_is_dropped_by_a_silence():
    """A change seen before a silence never gives a row: the answer after it is a baseline."""
    d = drive()
    last = _settled(d)
    seen = last + POLL_NS
    d.poll(seen, R2, fault_reply("nak", 12), b_at=seen + 2 * MS)
    at = last + THRESHOLD_50HZ_NS + 2 * POLL_NS
    _fail_every_poll(d, seen + POLL_NS, at)
    reading, asked = d.poll(at, R2)
    assert reading.kind is Kind.BASELINE and not asked


def test_frame_b_failing_until_the_threshold_turns_the_next_frame_a_into_a_baseline():
    d = drive()
    last = _settled(d)
    t = last + POLL_NS
    while t < last + THRESHOLD_50HZ_NS:
        reading, asked = d.poll(t, R2, fault_reply("nak", 12), b_at=t + 2 * MS)
        assert asked and reading.kind is Kind.FAULT and not reading.silent
        t += POLL_NS
    reading, asked = d.poll(last + THRESHOLD_50HZ_NS, R2)
    assert reading.kind is Kind.BASELINE and not asked


def test_a_frame_b_failing_past_the_threshold_is_silent():
    d = drive()
    last = _settled(d)
    at = last + THRESHOLD_50HZ_NS - 1
    reading, asked = d.poll(at, R2, fault_reply("timeout", 12), b_at=last + THRESHOLD_50HZ_NS)
    assert asked and reading.kind is Kind.FAULT and reading.fault_frame == "B"
    assert reading.silent


def test_after_a_result_the_silence_clock_starts_at_frame_bs_return():
    """Since the last poll FULLY answered: a poll that read frame B ends when frame
    B's reply returned (here 60 ms after its frame A), not when frame A's did."""
    d = drive()
    d.poll(T0, R0)
    seen = T0 + POLL_NS
    b_done = seen + 60 * MS
    reading, asked = d.poll(seen, R1, R1, b_at=b_done)
    assert asked and reading.kind is Kind.RESULT
    readings = _fail_every_poll(d, b_done + POLL_NS, b_done + THRESHOLD_50HZ_NS - 1)
    reading, _ = d.poll(b_done + THRESHOLD_50HZ_NS - 1, fault_reply("nak"))
    assert len(readings) == 13
    assert not any(r.silent for r in readings + [reading])
    reading, _ = d.poll(b_done + THRESHOLD_50HZ_NS, fault_reply("timeout"))
    assert reading.silent


def test_a_restore_ends_the_silence():
    """After the baseline that ends a silence, a failed poll is silent again only at the
    threshold counted from that answer (a later short burst is no silence)."""
    d = drive()
    last = _settled(d)
    at = last + THRESHOLD_50HZ_NS
    readings = _fail_every_poll(d, last + POLL_NS, at + POLL_NS)
    assert [r.silent for r in readings] == [False] * 13 + [True]
    back = at + POLL_NS
    reading, asked = d.poll(back, R2)
    assert reading.kind is Kind.BASELINE and not asked
    readings = _fail_every_poll(d, back + POLL_NS, back + THRESHOLD_50HZ_NS)
    assert len(readings) == 13 and not any(r.silent for r in readings)
    reading, _ = d.poll(back + THRESHOLD_50HZ_NS, fault_reply("timeout"))
    assert reading.silent


@pytest.mark.parametrize(
    ("frequency_mhz", "short", "silent"),
    [
        (45_000, 315_555_554, 315_555_556),  # 16 / 45 Hz - 40 ms = 315555555.56 ns
        (49_500, 283_232_322, 283_232_324),  # 16 / 49.5 Hz - 40 ms = 283232323.23 ns
        (65_000, 206_153_845, 206_153_847),  # 16 / 65 Hz - 40 ms = 206153846.15 ns
    ],
)
def test_the_silence_threshold_follows_the_measured_frequency(frequency_mhz, short, silent):
    """One result period minus two polls, the period of the line frequency measured."""
    regs = R0.with_(frequency=frequency_mhz)
    d = drive()
    d.poll(T0, regs)
    last = T0 + POLL_NS
    reading, asked = d.poll(last, regs)
    assert reading.kind is Kind.IDLE and not asked
    readings = _fail_every_poll(d, last + POLL_NS, last + short)
    reading, _ = d.poll(last + short, fault_reply("nak"))
    assert not any(r.silent for r in readings + [reading])
    reading, _ = d.poll(last + silent, fault_reply("timeout"))
    assert reading.silent


@pytest.mark.parametrize(
    ("frequency_mhz", "within", "over"),
    [
        (45_000, 315_555_555, 315_555_556),
        (49_500, 283_232_323, 283_232_324),
        (65_000, 206_153_846, 206_153_847),
    ],
)
def test_the_stall_threshold_follows_the_measured_frequency(frequency_mhz, within, over):
    regs = R0.with_(frequency=frequency_mhz)
    changed = regs.with_(current=(9_999, 8_888))
    for gap, kind in ((within, Kind.RESULT), (over, Kind.BASELINE)):
        d = drive()
        d.poll(T0, regs)
        reading, asked = d.poll(T0 + gap, changed, changed, b_at=T0 + gap + 2 * MS)
        assert reading.kind is kind, gap
        assert asked == (kind is Kind.RESULT)


def test_once_a_poll_is_answered_the_stall_needs_more_than_the_threshold_again():
    """The 'or more' rule holds while polls fail; a fully answered poll ends it, so
    two polls exactly the threshold apart with none failed since continue the segment."""
    d = drive()
    last = _settled(d)
    reading, _ = d.poll(last + POLL_NS, fault_reply("nak"))
    assert reading.kind is Kind.FAULT
    answered = last + 2 * POLL_NS
    reading, asked = d.poll(answered, R1)
    assert reading.kind is Kind.IDLE and not asked
    at = answered + THRESHOLD_50HZ_NS
    reading, asked = d.poll(at, R2, R2, b_at=at + 2 * MS)
    assert asked and reading.kind is Kind.RESULT and reading.t_mono_ns == at


# --------------------------------------------------------------------------- stall


def test_polls_one_ns_more_than_the_threshold_apart_start_a_new_segment():
    d = drive()
    last = _settled(d)
    reading, asked = d.poll(last + THRESHOLD_50HZ_NS + 1, R2)
    assert reading.kind is Kind.BASELINE and not asked
    assert d.conf_asked_at == []  # a stall: no poll failed, no restoration, no N read


@pytest.mark.parametrize("gap", [THRESHOLD_50HZ_NS - 1, THRESHOLD_50HZ_NS])
def test_polls_up_to_the_threshold_apart_continue_the_segment(gap):
    """polling_stalled needs two polls MORE than the threshold apart."""
    d = drive()
    last = _settled(d)
    reading, asked = d.poll(last + gap, R2, R2, b_at=last + gap + 2 * MS)
    assert asked and reading.kind is Kind.RESULT


# --------------------------------------------------------------------------- the run's first read


TIMEOUT_RTT = 100 * MS  # a read that timed out returned 100 ms after its request


@pytest.mark.parametrize("extra", [-1, 0, 1])
def test_before_any_answer_the_silence_clock_starts_at_the_first_reads_return(extra):
    """output-formats.md: before the run's first valid answer, the threshold counts from
    the return of the run's first read (its t_done), not from its request."""
    d = drive()
    for k in range(3):  # three timeouts back to back: T0, T0 + 100 ms, T0 + 200 ms
        reading, _ = d.poll(T0 + k * TIMEOUT_RTT, fault_reply("timeout"), rtt=TIMEOUT_RTT)
        assert reading.kind is Kind.FAULT
        assert not reading.silent  # 200 ms from T0 (300 ms from the first request)
    at = T0 + THRESHOLD_50HZ_NS + extra
    reading, _ = d.poll(at, fault_reply("nak"), rtt=2 * MS)
    assert reading.silent == (extra >= 0)


def test_before_any_answer_a_first_valid_answer_is_a_baseline_either_side():
    for at in (T0 + THRESHOLD_50HZ_NS - 1, T0 + THRESHOLD_50HZ_NS):
        d = drive()
        d.poll(T0, fault_reply("timeout"), rtt=TIMEOUT_RTT)
        reading, asked = d.poll(at, R0, rtt=2 * MS)
        assert reading.kind is Kind.BASELINE and not asked and reading.t_mono_ns == at
        # ADR 0024: at the threshold a result may have been lost, a restoration reads N;
        # 1 ns short nothing was lost: no restoration, no N read.
        restoration = at == T0 + THRESHOLD_50HZ_NS
        assert reading.lost is restoration
        assert d.conf_asked_at == ([at] if restoration else [])
