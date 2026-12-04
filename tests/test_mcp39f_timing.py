"""Timestamps (docs/output-formats.md "Timestamps").

``SystemClock.anchor()``: 5 bracketed attempts (monotonic, realtime,
monotonic), the tightest kept, realtime paired with its floored midpoint, exact
past 2**53 ns. ``Timing`` through the pipeline: one anchor per segment (the
build's for the first), times never decrease, immune to a realtime step within
a segment, a segment that would start before the last time emitted shifted
forward and counted. The run record's time; replay time = start + offset,
exact to the ns; ``t`` printed with 6 decimals, truncated.
"""

import time
import types

import pytest
from mcp39f import cli
from mcp39f.device import timing
from mcp39f.device.polling import Kind, Reading
from mcp39f.device.timing import FixedClock, SystemClock
from mcp39f.measure import select
from mcp39f.pipeline import Pipeline
from mcp39f.protocol.frames import Fault
from mcp39f_support import (
    MS,
    NS,
    POLL_NS,
    Cap,
    Regs,
    ScriptedClock,
    device,
    kinds,
    measurements,
    model_device,
    records,
    run_replay,
    t_us,
    us_of,
    write_config,
)

DAYS_200 = 200 * 86_400 * NS  # past 2**53 ns
assert DAYS_200 > 2**53


class ScriptedTime:
    """``time`` for SystemClock: each call answers the next scripted value; the
    order of the calls is recorded."""

    def __init__(self, attempts: list[tuple[int, int, int]]) -> None:
        self.calls: list[str] = []
        self._mono = [v for b, _, a in attempts for v in (b, a)]
        self._real = [r for _, r, _ in attempts]

    def monotonic_ns(self) -> int:
        self.calls.append("m")
        return self._mono.pop(0)

    def time_ns(self) -> int:
        self.calls.append("r")
        return self._real.pop(0)


def anchored(monkeypatch, attempts):
    script = ScriptedTime(attempts)
    monkeypatch.setattr(
        timing,
        "time",
        types.SimpleNamespace(monotonic_ns=script.monotonic_ns, time_ns=script.time_ns),
    )
    return SystemClock().anchor(), script


def _attempts(base: int, widths: list[int]) -> list[tuple[int, int, int]]:
    """Attempt k: before = base + 10_000 k, after = before + width, a distinct realtime."""
    out = []
    for k, width in enumerate(widths):
        before = base + 10_000 * k
        out.append((before, 1_794_000_000 * NS + 1_000 * k + 7, before + width))
    return out


@pytest.mark.parametrize("tightest", range(5))
def test_the_tightest_of_five_brackets_is_kept(monkeypatch, tightest):
    widths = [900, 700, 800, 600, 750]
    widths[tightest] = 50
    attempts = _attempts(DAYS_200, widths)
    (realtime, monotonic), script = anchored(monkeypatch, attempts)
    before, real, after = attempts[tightest]
    assert realtime == real  # never the realtime of another attempt
    assert monotonic == (before + after) // 2
    assert script.calls == ["m", "r", "m"] * 5  # five attempts, no early exit


def test_a_preempted_attempt_is_never_kept(monkeypatch):
    # The first attempt was preempted between its reads (a 3 ms bracket).
    attempts = _attempts(DAYS_200, [3 * MS, 400, 300, 350, 420])
    (realtime, monotonic), _ = anchored(monkeypatch, attempts)
    assert realtime == attempts[2][1]
    assert monotonic == (attempts[2][0] + attempts[2][2]) // 2


def test_the_midpoint_is_floored_and_exact_past_2_53_ns(monkeypatch):
    before = DAYS_200 + 1
    after = DAYS_200 + 2  # sum odd; as a float the halved sum would round up
    assert int((before + after) / 2) != (before + after) // 2
    attempts = _attempts(DAYS_200 + 100_000, [900, 800, 700, 600, 500])
    attempts[3] = (before, 1_794_000_000 * NS + 5, after)
    (realtime, monotonic), _ = anchored(monkeypatch, attempts)
    assert (realtime, monotonic) == (1_794_000_000 * NS + 5, DAYS_200 + 1)


def test_the_real_clocks_fall_inside_their_own_bracket():
    real_before, mono_before = time.time_ns(), time.monotonic_ns()
    realtime, monotonic = SystemClock().anchor()
    real_after, mono_after = time.time_ns(), time.monotonic_ns()
    assert mono_before <= monotonic <= mono_after
    assert real_before <= realtime <= real_after


def test_a_fixed_clock_answers_its_one_anchor():
    clock = FixedClock(123, 456)
    assert clock.anchor() == (123, 456) == clock.anchor()


# --------------------------------------------------------------------------- live pipeline

R0, R1, R2, R3 = (Regs().nth(k) for k in range(4))
REAL = 1_794_839_000 * NS
MONO = 50_000 * NS


def _live(clock, **kw) -> Pipeline:
    return Pipeline(select(model_device(), "rich"), clock=clock, **kw)


def _r(kind: Kind, stamp: int, regs: Regs) -> Reading:
    b = regs.frame_b() if kind in (Kind.RESULT, Kind.UNCHANGED) else None
    return Reading(kind, stamp, frame_a=regs.frame_a(), frame_b=b)


def test_one_reading_at_build_dates_the_run_and_anchors_the_first_segment():
    clock = ScriptedClock((REAL, MONO), (REAL + 9 * NS, MONO))  # a realtime step after
    pipe = _live(clock)
    assert clock.calls == 1
    lines = pipe.feed(_r(Kind.BASELINE, MONO + 2 * MS, R0))
    lines += pipe.feed(_r(Kind.RESULT, MONO + 22 * MS, R1))
    lines += pipe.feed(_r(Kind.RESULT, MONO + 342 * MS, R2))
    assert clock.calls == 1  # immune to the step: no reading within the segment
    assert t_us(lines[0]) == us_of(REAL)  # the run record
    rows = lines[1:]
    assert {t_us(line) for line in rows[:12]} == {us_of(REAL + 22 * MS)}
    assert {t_us(line) for line in rows[12:]} == {us_of(REAL + 342 * MS)}


def test_the_run_is_dated_from_the_first_polls_stamp_when_given():
    clock = ScriptedClock((REAL, MONO))
    pipe = _live(clock, start_mono_ns=MONO - 37 * MS - 999)
    lines = pipe.feed(_r(Kind.BASELINE, MONO + 5 * MS, R0))
    assert t_us(lines[0]) == us_of(REAL - 37 * MS - 999)
    lines = pipe.feed(_r(Kind.RESULT, MONO + 25 * MS, R1))
    assert {t_us(line) for line in lines} == {us_of(REAL + 25 * MS)}
    assert clock.calls == 1


def test_a_new_segment_reads_a_new_anchor():
    second = (REAL + 700 * MS + 3 * NS, MONO + 700 * MS)  # the realtime stepped forward 3 s
    clock = ScriptedClock((REAL, MONO), second)
    pipe = _live(clock)
    pipe.feed(_r(Kind.BASELINE, MONO, R0))
    pipe.feed(_r(Kind.RESULT, MONO + 20 * MS, R1))
    lines = pipe.feed(_r(Kind.BASELINE, MONO + 700 * MS, R2))  # after a stall
    assert clock.calls == 2
    assert kinds(records(lines)) == ["event:polling_stalled"]
    assert t_us(lines[0]) == us_of(REAL + 700 * MS + 3 * NS)
    lines = pipe.feed(_r(Kind.RESULT, MONO + 720 * MS, R3))
    assert {t_us(line) for line in lines} == {us_of(REAL + 720 * MS + 3 * NS)}
    s = records(pipe.finish("seconds"))[-1]
    assert s["timing"] == {"shifted_segments": 0, "shifted_ns": 0}


def test_a_segment_that_would_start_before_the_last_time_is_shifted_forward():
    stepped_back = (REAL + 601 * MS - 5 * NS, MONO + 601 * MS)  # realtime 5 s back
    clock = ScriptedClock((REAL, MONO), stepped_back)
    pipe = _live(clock)
    lines = pipe.feed(_r(Kind.BASELINE, MONO + 1 * MS, R0))
    lines += pipe.feed(_r(Kind.RESULT, MONO + 21 * MS, R1))
    last = REAL + 21 * MS
    stall = pipe.feed(_r(Kind.BASELINE, MONO + 600 * MS, R2))
    assert kinds(records(stall)) == ["event:polling_stalled"]
    assert t_us(stall[0]) == us_of(last)  # shifted forward to the last time emitted
    after = pipe.feed(_r(Kind.RESULT, MONO + 620 * MS, R3))
    shift = last - (REAL + 600 * MS - 5 * NS)
    assert {t_us(line) for line in after} == {us_of(REAL + 620 * MS - 5 * NS + shift)}
    end = pipe.finish("seconds")
    s = records(end)[-1]
    assert s["timing"] == {"shifted_segments": 1, "shifted_ns": shift}
    stamps = [t_us(line) for line in lines + stall + after + end]
    assert stamps == sorted(stamps)


def _silent(stamp: int) -> Reading:
    return Reading(Kind.FAULT, stamp, fault=Fault.TIMEOUT, fault_frame="A", silent=True)


def test_device_silent_in_a_shifted_segment_keeps_the_segments_shift():
    """An event of a shifted segment is dated like its rows: the segment's anchor plus
    its shift (here 350 ms after the segment's first time), not clamped to the floor."""
    stepped_back = (REAL + 601 * MS - 5 * NS, MONO + 601 * MS)  # realtime 5 s back
    clock = ScriptedClock((REAL, MONO), stepped_back)
    pipe = _live(clock)
    pipe.feed(_r(Kind.BASELINE, MONO + 1 * MS, R0))
    pipe.feed(_r(Kind.RESULT, MONO + 21 * MS, R1))
    last = REAL + 21 * MS
    stall = pipe.feed(_r(Kind.BASELINE, MONO + 600 * MS, R2))
    assert t_us(stall[0]) == us_of(last)  # the segment shifted to the last time emitted
    rows = pipe.feed(_r(Kind.RESULT, MONO + 620 * MS, R3))
    assert {t_us(line) for line in rows} == {us_of(last + 20 * MS)}
    silent = pipe.feed(_silent(MONO + 950 * MS))
    assert kinds(records(silent)) == ["event:device_silent"]
    assert t_us(silent[0]) == us_of(last + 350 * MS)
    assert clock.calls == 2


def test_events_before_the_first_answer_are_dated_by_the_builds_anchor():
    """The run's one clock reading at build serves everything up to the first segment's
    rows: a live run silent from its first poll reads the clock no more often."""
    clock = ScriptedClock((REAL, MONO), (REAL + 7 * NS, MONO + 900 * MS))  # the 2nd: finish
    pipe = _live(clock)
    out = pipe.feed(Reading(Kind.FAULT, MONO + 100 * MS, fault=Fault.TIMEOUT, fault_frame="A"))
    out += pipe.feed(_silent(MONO + 380 * MS))
    out += pipe.feed(_r(Kind.BASELINE, MONO + 500 * MS, R0))
    out += pipe.feed(_r(Kind.RESULT, MONO + 520 * MS, R1))
    assert clock.calls == 1
    assert kinds(records(out)) == (
        ["run", "event:device_silent", "event:device_restored"] + ["measurement"] * 12
    )
    assert [t_us(line) for line in out[:3]] == [
        us_of(REAL),
        us_of(REAL + 380 * MS),
        us_of(REAL + 500 * MS),
    ]
    assert {t_us(line) for line in out[3:]} == {us_of(REAL + 520 * MS)}


def test_a_later_segment_starts_without_the_shift_of_the_one_before():
    stepped_back = (REAL + 601 * MS - 5 * NS, MONO + 601 * MS)  # realtime 5 s back
    right_again = (REAL + 2_001 * MS, MONO + 2_001 * MS)  # the clock is right again
    at_end = (REAL + 2_100 * MS, MONO + 2_100 * MS)
    clock = ScriptedClock((REAL, MONO), stepped_back, right_again, at_end, strict=True)
    pipe = _live(clock)
    pipe.feed(_r(Kind.BASELINE, MONO + 1 * MS, R0))
    pipe.feed(_r(Kind.RESULT, MONO + 21 * MS, R1))
    pipe.feed(_r(Kind.BASELINE, MONO + 600 * MS, R2))  # shifted forward
    pipe.feed(_r(Kind.RESULT, MONO + 620 * MS, R3))
    stall = pipe.feed(_r(Kind.BASELINE, MONO + 2_000 * MS, R0))
    rows = pipe.feed(_r(Kind.RESULT, MONO + 2_020 * MS, R1))
    assert clock.calls == 3
    assert kinds(records(stall)) == ["event:polling_stalled"]
    assert t_us(stall[0]) == us_of(REAL + 2_000 * MS)
    assert {t_us(line) for line in rows} == {us_of(REAL + 2_020 * MS)}
    shift = REAL + 21 * MS - (REAL + 600 * MS - 5 * NS)
    summary = records(pipe.finish("seconds"))[-1]
    assert summary["results"]["segments"] == 3
    assert summary["timing"] == {"shifted_segments": 1, "shifted_ns": shift}


def test_times_never_decrease_and_the_summary_is_last_in_time():
    clock = ScriptedClock((REAL, MONO), (REAL - 60 * NS, MONO + 2 * NS))
    pipe = _live(clock)
    out = pipe.feed(_r(Kind.BASELINE, MONO, R0))
    for k in range(1, 6):
        out += pipe.feed(_r(Kind.RESULT, MONO + k * 320 * MS, Regs().nth(k)))
    out += pipe.feed(_r(Kind.BASELINE, MONO + 3 * NS, R0))
    out += pipe.feed(_r(Kind.RESULT, MONO + 3 * NS + 20 * MS, R1))
    out += pipe.finish("seconds")
    stamps = [t_us(line) for line in out]
    assert stamps == sorted(stamps)
    assert records(out)[-1]["record"] == "summary"


# --------------------------------------------------------------------------- replay time


def test_replay_time_is_start_plus_the_offset_to_the_ns():
    start = 1_794_839_268 * NS + 999_999_001  # truncation, not rounding, shows at the us
    first = 77 * NS
    cap = Cap(rtt=0)
    cap.a(first, R0)
    cap.ab(first + 998, R1)  # 998 ns later: still in the same microsecond
    cap.ab(first + 999 + 20 * MS, R2)
    lines, _ = run_replay(cap.tx, start_ns=start)
    assert t_us(lines[0]) == us_of(start) == 1_794_839_268_999_999
    rows = measurements(records(lines))
    assert [r["seq"] for r in rows[::12]] == [0, 1]
    assert t_us(lines[1]) == us_of(start + 998) == 1_794_839_268_999_999
    assert t_us(lines[13]) == us_of(start + 999 + 20 * MS) == 1_794_839_269_020_000


def test_replay_time_does_not_depend_on_the_absolute_stamps():
    cap_a, cap_b = Cap(rtt=0), Cap(rtt=0)
    for cap, base in ((cap_a, 10 * NS), (cap_b, 999_999 * NS + 123)):
        cap.a(base, R0)
        cap.ab(base + 20 * MS + 345, R1)
    lines_a, _ = run_replay(cap_a.tx, start_ns=5 * NS)
    lines_b, _ = run_replay(cap_b.tx, start_ns=5 * NS)
    assert [t_us(x) for x in lines_a[:-1]] == [t_us(x) for x in lines_b[:-1]]
    assert t_us(lines_a[1]) == us_of(5 * NS + 20 * MS + 345)


def test_a_start_of_zero_prints_six_decimals():
    cap = Cap(rtt=0)
    cap.a(3 * NS, R0)
    cap.ab(3 * NS + POLL_NS, R1)
    lines, _ = run_replay(cap.tx, start_ns=0)
    assert lines[0].startswith('{"t":0.000000,"v":1,"record":"run"')
    assert lines[1].startswith('{"t":0.020000,"v":1,"record":"measurement"')


@pytest.mark.parametrize(
    ("start", "expected_us"),
    [
        ("1794839268.000001", 1_794_839_268_000_001),  # a float would lose this microsecond
        ("1794839268.000000999", 1_794_839_268_000_000),  # truncated, not rounded
        ("1794839268.646695", 1_794_839_268_646_695),
        ("0", 0),
        ("12", 12_000_000),
    ],
)
def test_the_start_option_is_exact(tmp_path, start, expected_us):
    cap = Cap(rtt=0)
    cap.a(5 * NS, R0)
    cap.ab(5 * NS + POLL_NS, R1)
    capture = cap.write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    assert (
        cli.main(
            ["replay", str(capture), "--config", str(config), "--start", start, "-o", str(out)]
        )
        == 0
    )
    lines = out.read_text().splitlines()
    assert t_us(lines[0]) == expected_us
    assert t_us(lines[1]) == expected_us + 20_000
