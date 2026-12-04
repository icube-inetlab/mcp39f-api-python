"""Events, segments and seq through detection + pipeline (docs/output-formats.md
"Results, `seq` and segments", "event" and "summary").

Each scenario is a capture with chosen stamps replayed as ``mcp39f replay``
chains it (``Detector`` + ``Pipeline``), so times are exact: t = start + the
offset of the stamp from the first reading's. Fault scenarios pin the summary's
literal counters, not only their sums. Every transaction has t_send == t_done.
"""

import logging

import pytest
from mcp39f.device.models import Meter
from mcp39f.device.polling import Detector, Kind, Reading, read_head, replay
from mcp39f.measure import select
from mcp39f.pipeline import Pipeline
from mcp39f_support import (
    EVENT_FIELDS,
    FAULT_KINDS,
    MS,
    NS,
    POLL_NS,
    THRESHOLD_50HZ_NS,
    Cap,
    Regs,
    ScriptedClock,
    assert_sparse_sorted,
    by_seq,
    events,
    fault_reply,
    kinds,
    measurements,
    model_device,
    records,
    run_replay,
    t_us,
    us_of,
)

S0 = 1_794_839_268_000_000_000  # replay --start, epoch ns
T0 = 7_000 * NS
R0, R1, R2, R3 = (Regs().nth(k) for k in range(4))
TWELVE = 12  # series of a rich run with both channels


def t_of(stamp: int, first: int = T0) -> int:
    return us_of(S0 + stamp - first)


def replayed(cap: Cap, **kw):
    lines, pipe = run_replay(cap.tx, start_ns=S0, **kw)
    return lines, records(lines), pipe


def settled(cap: Cap) -> int:
    """Baseline at T0, result seq 0 at T0 + 20 ms, idle polls; the last valid stamp."""
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R1)
    cap.idle(T0 + 2 * POLL_NS, T0 + 6 * POLL_NS, R1)
    return T0 + 5 * POLL_NS


def summary_body(rec: dict) -> dict:
    assert rec["record"] == "summary"
    return {k: rec[k] for k in list(rec)[4:]}


def fields(rec: dict) -> dict:
    keys = EVENT_FIELDS[rec["event"]]
    return {k: rec[k] for k in keys}


def assert_event_shape(rec: dict) -> None:
    assert list(rec) == [
        "t",
        "v",
        "record",
        "event",
        "device",
        "segment",
        *EVENT_FIELDS[rec["event"]],
        "detail",
    ]
    assert rec["v"] == 1 and rec["device"] == "bench"
    assert isinstance(rec["detail"], str) and rec["detail"]


# --------------------------------------------------------------------------- polls_failed


def test_a_short_burst_gives_one_polls_failed_event_before_the_next_rows():
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.a(last + 1 * POLL_NS, fault_reply("timeout"))
    cap.a(last + 2 * POLL_NS, fault_reply("nak"))
    cap.a(last + 3 * POLL_NS, fault_reply("checksum_failed"))
    cap.a(last + 4 * POLL_NS, fault_reply("bad_reply"))
    seen = last + 5 * POLL_NS
    cap.a(seen, R2).b(seen + 3 * MS, fault_reply("timeout", 12))  # frame B fails
    cap.ab(seen + POLL_NS, R2)
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == (
        ["run"]
        + ["measurement"] * TWELVE
        + ["event:polls_failed"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    (event,) = events(recs)
    assert_event_shape(event)
    assert event["segment"] == 0
    assert fields(event) == {
        "polls_failed": 5,
        "reasons": {"timeout": 2, "nak": 1, "checksum_failed": 1, "bad_reply": 1},
    }
    # The event carries the time of the reading it comes with: the result's (the first
    # read that showed it).
    assert t_us(lines[13]) == t_of(seen)
    assert {t_us(line) for line in lines[14:26]} == {t_of(seen)}
    assert [r["seq"] for r in measurements(recs)] == [0] * TWELVE + [1] * TWELVE
    assert {r["segment"] for r in measurements(recs)} == {0}
    assert list(recs[-1]["polls"]["failed"].items()) == [
        ("bad_reply", 1),
        ("checksum_failed", 1),
        ("nak", 1),
        ("timeout", 2),
    ]
    assert summary_body(recs[-1]) == {
        "end_reason": "eof",
        "polls": {
            "total": 12,
            "valid": 7,
            "failed": {"timeout": 2, "nak": 1, "checksum_failed": 1, "bad_reply": 1},
            "frame_b_failed": 1,
        },
        "results": {"changed": 2, "unchanged": 0, "baselines": 1, "segments": 1},
        "values": {"emitted": 24, "flagged": {}},
        "rows": 24,
        "events": {"polls_failed": 1},
        "queue": {"dropped_readings": 0},
        "silences": 0,
        "timing": {"shifted_segments": 0, "shifted_ns": 0},
    }


@pytest.mark.parametrize("frame", ["A", "B"])
@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_each_fault_kind_alone(kind, frame):
    cap = Cap(rtt=0)
    last = settled(cap)
    seen = last + POLL_NS
    if frame == "A":
        cap.a(seen, fault_reply(kind))
        cap.ab(seen + POLL_NS, R2)
        result_t = seen + POLL_NS
    else:
        cap.a(seen, R2).b(seen + 2 * MS, fault_reply(kind, 12))
        cap.ab(seen + POLL_NS, R2)
        result_t = seen
    lines, recs, _ = replayed(cap)
    (event,) = events(recs)
    assert event["event"] == "polls_failed" and event["segment"] == 0
    assert fields(event) == {"polls_failed": 1, "reasons": {kind: 1}}
    assert t_us(lines[13]) == t_of(result_t)
    s = recs[-1]
    assert s["polls"] == {
        "total": 8,
        "valid": 7,
        "failed": {kind: 1},
        "frame_b_failed": 1 if frame == "B" else 0,
    }
    assert s["results"] == {"changed": 2, "unchanged": 0, "baselines": 1, "segments": 1}
    assert s["events"] == {"polls_failed": 1} and s["silences"] == 0


def test_a_burst_on_an_idle_poll_reports_at_that_polls_time():
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.a(last + POLL_NS, fault_reply("nak"))
    cap.a(last + 2 * POLL_NS, fault_reply("nak"))
    back = last + 3 * POLL_NS
    cap.a(back, R1)  # no change: no row, the event alone
    lines, recs, _ = replayed(cap)
    assert kinds(recs)[-2:] == ["event:polls_failed", "summary"]
    (event,) = events(recs)
    assert fields(event) == {"polls_failed": 2, "reasons": {"nak": 2}}
    assert t_us(lines[-2]) == t_of(back)


def test_mixed_burst_on_a_and_b():
    cap = Cap(rtt=0)
    last = settled(cap)
    seen = last + POLL_NS
    cap.a(seen, R2).b(seen + 2 * MS, fault_reply("checksum_failed", 12))
    cap.a(seen + POLL_NS, fault_reply("timeout"))
    cap.a(seen + 2 * POLL_NS, R2).b(seen + 2 * POLL_NS + 2 * MS, fault_reply("nak", 12))
    cap.a(seen + 3 * POLL_NS, fault_reply("bad_reply"))
    cap.ab(seen + 4 * POLL_NS, R2)
    _, recs, _ = replayed(cap)
    (event,) = events(recs)
    assert fields(event) == {
        "polls_failed": 4,
        "reasons": {"checksum_failed": 1, "timeout": 1, "nak": 1, "bad_reply": 1},
    }
    assert recs[-1]["polls"]["frame_b_failed"] == 2
    assert list(recs[-1]["polls"]["failed"].items()) == [
        ("bad_reply", 1),
        ("checksum_failed", 1),
        ("nak", 1),
        ("timeout", 1),
    ]
    second = by_seq(recs)[1]
    assert {r["seq"] for r in second} == {1}


def test_a_burst_still_open_at_the_end_is_in_the_summary_only():
    cap = Cap(rtt=0)
    last = settled(cap)
    for k, kind in enumerate(["timeout", "nak", "timeout"], 1):
        cap.a(last + k * POLL_NS, fault_reply(kind))
    _, recs, _ = replayed(cap)
    assert events(recs) == []
    s = recs[-1]
    assert s["polls"] == {
        "total": 9,
        "valid": 6,
        "failed": {"timeout": 2, "nak": 1},
        "frame_b_failed": 0,
    }
    assert s["events"] == {} and s["silences"] == 0


# --------------------------------------------------------------------------- silence and restore


def test_a_silence_gives_device_silent_once_then_device_restored_and_a_new_segment():
    cap = Cap(rtt=0)
    last = settled(cap)  # T0 + 100 ms
    t = last + POLL_NS
    while t <= last + 400 * MS:
        cap.a(t, fault_reply("timeout"))
        t += POLL_NS
    back = last + 420 * MS
    cap.a(back, R2)  # baseline of segment 1: no row
    cap.ab(back + POLL_NS, R3)
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == (
        ["run"]
        + ["measurement"] * TWELVE
        + ["event:device_silent", "event:device_restored"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    silent, restored = events(recs)
    assert_event_shape(silent)
    assert_event_shape(restored)
    # device_silent at the first failed poll that found no valid poll for 280 ms.
    assert t_us(lines[13]) == t_of(last + THRESHOLD_50HZ_NS)
    assert silent["segment"] == 0
    assert fields(silent) == {"polls_failed": 14, "reasons": {"timeout": 14}}
    assert t_us(lines[14]) == t_of(back)
    assert restored["segment"] == 1
    assert fields(restored) == {"silent_ms": 420, "polls_failed": 20, "reasons": {"timeout": 20}}
    after = measurements(recs)[TWELVE:]
    assert {(r["seq"], r["segment"]) for r in after} == {(1, 1)}
    assert {t_us(line) for line in lines[15:27]} == {t_of(back + POLL_NS)}
    s = recs[-1]
    assert s["polls"] == {"total": 28, "valid": 8, "failed": {"timeout": 20}, "frame_b_failed": 0}
    assert s["results"] == {"changed": 2, "unchanged": 0, "baselines": 2, "segments": 2}
    assert list(s["events"].items()) == [("device_restored", 1), ("device_silent", 1)]
    assert s["silences"] == 1


def test_a_second_silence_after_a_restore_has_its_own_events():
    """Silence, restore, a short burst (polls_failed, no silence), then a second silence:
    each silence gives device_silent at its own threshold and device_restored once."""
    cap = Cap(rtt=0)
    last = settled(cap)  # T0 + 100 ms; seq 0 in segment 0
    t = last + POLL_NS
    while t <= last + 300 * MS:
        cap.a(t, fault_reply("timeout"))
        t += POLL_NS
    back = last + 320 * MS
    cap.a(back, R2)  # baseline of segment 1
    cap.ab(back + POLL_NS, R3)  # seq 1
    cap.a(back + 2 * POLL_NS, fault_reply("nak"))  # a short burst
    calm = back + 3 * POLL_NS
    cap.ab(calm, Regs().nth(4))  # seq 2, with polls_failed
    quiet = calm + POLL_NS
    cap.a(quiet, Regs().nth(4))  # an idle poll: the last valid one
    t = quiet + POLL_NS
    while t <= quiet + 300 * MS:
        cap.a(t, fault_reply("checksum_failed"))
        t += POLL_NS
    again = quiet + 320 * MS
    cap.a(again, Regs().nth(5))  # baseline of segment 2
    cap.ab(again + POLL_NS, Regs().nth(6))  # seq 3
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == (
        ["run"]
        + ["measurement"] * TWELVE
        + ["event:device_silent", "event:device_restored"]
        + ["measurement"] * TWELVE
        + ["event:polls_failed"]
        + ["measurement"] * TWELVE
        + ["event:device_silent", "event:device_restored"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    found = events(recs)
    assert [(e["event"], e["segment"], fields(e)) for e in found] == [
        ("device_silent", 0, {"polls_failed": 14, "reasons": {"timeout": 14}}),
        (
            "device_restored",
            1,
            {"silent_ms": 320, "polls_failed": 15, "reasons": {"timeout": 15}},
        ),
        ("polls_failed", 1, {"polls_failed": 1, "reasons": {"nak": 1}}),
        ("device_silent", 1, {"polls_failed": 14, "reasons": {"checksum_failed": 14}}),
        (
            "device_restored",
            2,
            {"silent_ms": 320, "polls_failed": 15, "reasons": {"checksum_failed": 15}},
        ),
    ]
    event_times = [t_us(x) for x, r in zip(lines, recs) if r["record"] == "event"]
    assert event_times == [
        t_of(last + THRESHOLD_50HZ_NS),
        t_of(back),
        t_of(calm),
        t_of(quiet + THRESHOLD_50HZ_NS),
        t_of(again),
    ]
    pairs = [(r["seq"], r["segment"]) for r in measurements(recs)[::TWELVE]]
    assert pairs == [(0, 0), (1, 1), (2, 1), (3, 2)]
    assert summary_body(recs[-1]) == {
        "end_reason": "eof",
        "polls": {
            "total": 43,
            "valid": 12,
            "failed": {"checksum_failed": 15, "nak": 1, "timeout": 15},
            "frame_b_failed": 0,
        },
        "results": {"changed": 4, "unchanged": 0, "baselines": 3, "segments": 3},
        "values": {"emitted": 48, "flagged": {}},
        "rows": 48,
        "events": {"device_restored": 2, "device_silent": 2, "polls_failed": 1},
        "queue": {"dropped_readings": 0},
        "silences": 2,
        "timing": {"shifted_segments": 0, "shifted_ns": 0},
    }


def test_failed_polls_one_ns_short_of_the_threshold_give_polls_failed_in_the_same_segment():
    cap = Cap(rtt=0)
    last = settled(cap)
    t = last + POLL_NS
    while t < last + THRESHOLD_50HZ_NS - 1:
        cap.a(t, fault_reply("timeout"))
        t += POLL_NS
    cap.a(last + THRESHOLD_50HZ_NS - 2, fault_reply("nak"))
    back = last + THRESHOLD_50HZ_NS - 1
    cap.ab(back, R2)
    lines, recs, _ = replayed(cap)
    (event,) = events(recs)
    assert event["event"] == "polls_failed" and event["segment"] == 0
    assert fields(event) == {"polls_failed": 14, "reasons": {"timeout": 13, "nak": 1}}
    assert [(r["seq"], r["segment"]) for r in measurements(recs)][-1] == (1, 0)
    assert t_us(lines[-2]) == t_of(back)
    assert recs[-1]["silences"] == 0
    assert recs[-1]["results"]["segments"] == 1


@pytest.mark.parametrize("extra", [0, 1])
def test_an_answer_just_as_the_threshold_passes_restores_without_device_silent(extra):
    cap = Cap(rtt=0)
    last = settled(cap)
    t = last + POLL_NS
    while t < last + THRESHOLD_50HZ_NS:
        cap.a(t, fault_reply("checksum_failed"))
        t += POLL_NS
    back = last + THRESHOLD_50HZ_NS + extra
    cap.a(back, R2)
    cap.ab(back + POLL_NS, R3)
    lines, recs, _ = replayed(cap)
    (restored,) = events(recs)
    assert restored["event"] == "device_restored" and restored["segment"] == 1
    assert fields(restored) == {
        "silent_ms": 280,
        "polls_failed": 13,
        "reasons": {"checksum_failed": 13},
    }
    assert t_us(lines[13]) == t_of(back)
    assert [(r["seq"], r["segment"]) for r in measurements(recs)][-1] == (1, 1)
    s = recs[-1]
    assert s["silences"] == 0
    assert s["events"] == {"device_restored": 1}
    assert s["results"] == {"changed": 2, "unchanged": 0, "baselines": 2, "segments": 2}


def test_device_silent_comes_at_the_first_failed_poll_at_the_threshold():
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.a(last + THRESHOLD_50HZ_NS - 260 * MS, fault_reply("nak"))
    t = last + 40 * MS
    while t < last + THRESHOLD_50HZ_NS:
        cap.a(t, fault_reply("nak"))
        t += POLL_NS
    cap.a(last + THRESHOLD_50HZ_NS - 1, fault_reply("nak"))  # not yet
    cap.a(last + THRESHOLD_50HZ_NS, fault_reply("timeout"))  # silent
    cap.a(last + THRESHOLD_50HZ_NS + POLL_NS, fault_reply("timeout"))
    lines, recs, _ = replayed(cap)
    (silent,) = events(recs)
    assert silent["event"] == "device_silent"
    assert t_us(lines[13]) == t_of(last + THRESHOLD_50HZ_NS)
    assert fields(silent) == {"polls_failed": 15, "reasons": {"nak": 14, "timeout": 1}}
    s = recs[-1]
    assert s["silences"] == 1 and s["events"] == {"device_silent": 1}
    assert s["polls"]["failed"] == {"nak": 14, "timeout": 2}


def test_frame_b_failing_until_the_threshold_restores_with_a_baseline():
    cap = Cap(rtt=0)
    last = settled(cap)
    t = last + POLL_NS
    while t < last + THRESHOLD_50HZ_NS:
        cap.a(t, R2).b(t + 2 * MS, fault_reply("nak", 12))
        t += POLL_NS
    back = last + THRESHOLD_50HZ_NS
    cap.a(back, R2)  # the result whose frame B failed becomes the baseline
    cap.ab(back + POLL_NS, R3)
    _, recs, _ = replayed(cap)
    (restored,) = events(recs)
    assert restored["event"] == "device_restored" and restored["segment"] == 1
    assert fields(restored) == {"silent_ms": 280, "polls_failed": 13, "reasons": {"nak": 13}}
    seqs = by_seq(recs)
    assert sorted(seqs) == [0, 1]
    assert seqs[1][0]["value"] == pytest.approx(float(R3.voltage) / 10)
    assert recs[-1]["polls"]["frame_b_failed"] == 13


def test_a_silence_from_the_first_poll():
    cap = Cap(rtt=0)
    t = T0
    while t <= T0 + 400 * MS:
        cap.a(t, fault_reply("timeout"))
        t += POLL_NS
    back = T0 + 420 * MS
    cap.a(back, R0)
    cap.ab(back + POLL_NS, R1)
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == (
        ["run", "event:device_silent", "event:device_restored"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    silent, restored = events(recs)
    assert t_us(lines[0]) == us_of(S0)
    assert t_us(lines[1]) == t_of(T0 + THRESHOLD_50HZ_NS)
    assert fields(silent) == {"polls_failed": 15, "reasons": {"timeout": 15}}
    assert t_us(lines[2]) == t_of(back)
    assert fields(restored) == {"silent_ms": 420, "polls_failed": 21, "reasons": {"timeout": 21}}
    assert {(r["seq"], r["segment"]) for r in measurements(recs)} == {(0, 0)}
    assert (silent["segment"], restored["segment"]) == (0, 0)


@pytest.mark.parametrize("kind", FAULT_KINDS)
def test_a_fault_at_the_first_poll_is_reported_with_the_baseline(kind):
    cap = Cap(rtt=0)
    cap.a(T0, fault_reply(kind))
    cap.a(T0 + POLL_NS, R0)
    cap.ab(T0 + 2 * POLL_NS, R1)
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == ["run", "event:polls_failed"] + ["measurement"] * TWELVE + ["summary"]
    (event,) = events(recs)
    assert event["segment"] == 0
    assert fields(event) == {"polls_failed": 1, "reasons": {kind: 1}}
    assert t_us(lines[1]) == t_of(T0 + POLL_NS)  # the baseline's time
    assert {t_us(line) for line in lines[2:14]} == {t_of(T0 + 2 * POLL_NS)}
    assert {(r["seq"], r["segment"]) for r in measurements(recs)} == {(0, 0)}
    s = recs[-1]
    assert s["polls"] == {"total": 3, "valid": 2, "failed": {kind: 1}, "frame_b_failed": 0}
    assert s["results"] == {"changed": 1, "unchanged": 0, "baselines": 1, "segments": 1}


def test_a_run_that_never_gets_an_answer_still_writes_run_and_summary():
    cap = Cap(rtt=0)
    for k in range(5):
        cap.a(T0 + k * POLL_NS, fault_reply("timeout"))
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == ["run", "summary"]
    s = recs[-1]
    assert s["polls"] == {"total": 5, "valid": 0, "failed": {"timeout": 5}, "frame_b_failed": 0}
    assert s["results"] == {"changed": 0, "unchanged": 0, "baselines": 0, "segments": 0}
    assert s["rows"] == 0 and s["events"] == {}


def test_an_empty_capture_writes_run_and_summary():
    lines, recs, _ = replayed(Cap())
    assert kinds(recs) == ["run", "summary"]
    assert recs[-1]["polls"]["total"] == 0
    assert t_us(lines[0]) == us_of(S0) and t_us(lines[1]) >= t_us(lines[0])


# --------------------------------------------------------------------------- polling stalled


def test_polls_more_than_the_threshold_apart_stall_and_start_a_segment():
    cap = Cap(rtt=0)
    last = settled(cap)
    back = last + THRESHOLD_50HZ_NS + 1
    cap.a(back, R2)
    cap.ab(back + POLL_NS, R3)
    lines, recs, _ = replayed(cap)
    (stalled,) = events(recs)
    assert_event_shape(stalled)
    assert stalled["event"] == "polling_stalled" and stalled["segment"] == 1
    assert fields(stalled) == {"gap_ms": 280}
    assert t_us(lines[13]) == t_of(back)
    assert [(r["seq"], r["segment"]) for r in measurements(recs)][-1] == (1, 1)
    s = recs[-1]
    assert s["polls"] == {"total": 8, "valid": 8, "failed": {}, "frame_b_failed": 0}
    assert s["results"] == {"changed": 2, "unchanged": 0, "baselines": 2, "segments": 2}
    assert s["events"] == {"polling_stalled": 1} and s["silences"] == 0


def test_the_stall_gap_is_given_in_ms():
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.a(last + 300 * MS, R2)
    _, recs, _ = replayed(cap)
    (stalled,) = events(recs)
    assert fields(stalled) == {"gap_ms": 300}


@pytest.mark.parametrize("gap", [THRESHOLD_50HZ_NS - 1, THRESHOLD_50HZ_NS])
def test_polls_up_to_the_threshold_apart_do_not_stall(gap):
    """polling_stalled when two polls are MORE than the threshold apart."""
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.ab(last + gap, R2)
    _, recs, _ = replayed(cap)
    assert events(recs) == []
    assert {r["segment"] for r in measurements(recs)} == {0}
    assert recs[-1]["results"]["segments"] == 1


# --------------------------------------------------------------------------- status flags


def test_status_flag_changes_are_events_and_sign_bits_never_are():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    t1 = T0 + POLL_NS
    cap.a(t1, R0.with_(status=0x00F1))  # VSAG set, no change of the measurement
    t2 = T0 + 2 * POLL_NS
    cap.ab(t2, R1.with_(status=0x00F1))  # a result, the flags unchanged
    t3 = T0 + 3 * POLL_NS
    cap.a(t3, R1.with_(status=0x1CF0))  # EVENT1, EVENT2, AC_STATUS set; VSAG cleared
    t4 = T0 + 4 * POLL_NS
    cap.a(t4, R1.with_(status=0x1C00))  # only the four sign bits cleared: no event
    t5 = T0 + 5 * POLL_NS
    cap.ab(t5, R2.with_(status=0x1D00))  # OVERCURR2 set, with a result
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == (
        ["run", "event:status_changed"]
        + ["measurement"] * TWELVE
        + ["event:status_changed", "event:status_changed"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    first, second, third = events(recs)
    for e in (first, second, third):
        assert_event_shape(e)
    assert fields(first) == {"status": "0x00f1", "set": ["VSAG"], "cleared": []}
    assert t_us(lines[1]) == t_of(t1)
    assert fields(second) == {
        "status": "0x1cf0",
        "set": ["EVENT1", "EVENT2", "AC_STATUS"],
        "cleared": ["VSAG"],
    }
    assert t_us(lines[14]) == t_of(t3)
    assert fields(third) == {"status": "0x1d00", "set": ["OVERCURR2"], "cleared": []}
    assert t_us(lines[15]) == t_of(t5) == t_us(lines[16])
    assert recs[-1]["events"] == {"status_changed": 3}


def test_a_status_change_comes_before_the_rows_of_its_result():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R1.with_(status=0x00F4))  # OVERCURR1 with the result
    _, recs, _ = replayed(cap)
    assert kinds(recs) == ["run", "event:status_changed"] + ["measurement"] * TWELVE + ["summary"]
    assert fields(events(recs)[0]) == {"status": "0x00f4", "set": ["OVERCURR1"], "cleared": []}


def test_sign_bits_alone_change_values_not_events():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R1.with_(status=0x0000))
    _, recs, _ = replayed(cap)
    assert events(recs) == []
    by_series = {r["series"]: r["value"] for r in measurements(recs)}
    assert by_series["bench/m0.ch1/power"] < 0 and by_series["bench/m0.ch2/reactive_power"] < 0
    assert by_series["bench/m0.ch1/apparent_power"] > 0


# --------------------------------------------------------------------------- UNCHANGED rows


def test_unchanged_rows_are_flagged_and_numbered():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    change = T0 + POLL_NS
    cap.ab(change, R1)
    deadline = change + 360 * MS
    cap.idle(change + POLL_NS, deadline, R1)
    again = R1.with_(apparent=(7_777, 8_888))  # frame B read again at the deadline
    cap.a(deadline, R1).b(deadline + 3 * MS, again)
    lines, recs, _ = replayed(cap)
    seqs = by_seq(recs)
    assert sorted(seqs) == [0, 1]
    assert {tuple(r["flags"]) for r in seqs[0]} == {()}
    assert {tuple(r["flags"]) for r in seqs[1]} == {("UNCHANGED",)}
    assert {t_us(line) for line in lines[13:25]} == {t_of(deadline)}
    s1 = {r["series"]: r["value"] for r in seqs[1]}
    assert s1["bench/m0.ch1/apparent_power"] == pytest.approx(77.77)
    assert s1["bench/m0.ch2/apparent_power"] == pytest.approx(88.88)
    s = recs[-1]
    assert s["results"] == {"changed": 1, "unchanged": 1, "baselines": 1, "segments": 1}
    assert s["values"] == {"emitted": 24, "flagged": {"UNCHANGED": 12}}
    assert s["rows"] == 24


def test_a_frame_b_the_capture_lacks_counts_as_a_timed_out_read():
    """The detection asks for frame B at a change; the capture has none there
    (docs/output-formats.md, "Capture")."""
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.a(T0 + POLL_NS, R1)  # a change, no frame B line after it
    cap.ab(T0 + 2 * POLL_NS, R1)
    lines, recs, _ = replayed(cap)
    (event,) = events(recs)
    assert fields(event) == {"polls_failed": 1, "reasons": {"timeout": 1}}
    assert t_us(lines[1]) == t_of(T0 + POLL_NS)  # the pending result's first time
    s = recs[-1]
    assert s["polls"] == {"total": 3, "valid": 2, "failed": {"timeout": 1}, "frame_b_failed": 1}


# --------------------------------------------------------------------------- seq, segments


def test_seq_counts_results_across_segments_and_baselines_take_none():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    t = T0
    for k in range(1, 4):
        t += 100 * MS
        cap.idle(t - 80 * MS, t, Regs().nth(k - 1))
        cap.ab(t, Regs().nth(k))
    t += 400 * MS  # stall: segment 1
    cap.a(t, Regs().nth(9))
    for k in range(10, 12):
        t += 100 * MS
        cap.idle(t - 80 * MS, t, Regs().nth(k - 1))
        cap.ab(t, Regs().nth(k))
    _, recs, _ = replayed(cap)
    pairs = [(r["seq"], r["segment"]) for r in measurements(recs)[::TWELVE]]
    assert pairs == [(0, 0), (1, 0), (2, 0), (3, 1), (4, 1)]


# --------------------------------------------------------------------------- legacy, queue, end


def test_legacy_streams_rows_only_and_logs_the_events(caplog):
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.a(last + POLL_NS, fault_reply("nak"))
    cap.ab(last + 2 * POLL_NS, R2)
    with caplog.at_level(logging.INFO, logger="mcp39f"):
        lines, pipe = run_replay(cap.tx, fmt="legacy", channels=["m0.ch2"], start_ns=S0)
    assert len(lines) == 2
    assert all(" ; " in line and not line.startswith("{") for line in lines)
    assert any(
        "polls_failed" in r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
    )
    assert pipe.summary is not None and pipe.summary["events"] == {"polls_failed": 1}
    assert pipe.summary["rows"] == 2


def _pipeline(**kw):
    dev = model_device()
    return Pipeline(select(dev, "rich"), replay_start_ns=S0, **kw), Detector(4, 50)


def _reading(kind, t, regs=R1):
    if kind is Kind.FAULT:
        from mcp39f.protocol.frames import Fault

        return Reading(Kind.FAULT, t, fault=Fault.TIMEOUT, fault_frame="A")
    frame_b = regs.frame_b() if kind in (Kind.RESULT, Kind.UNCHANGED) else None
    return Reading(kind, t, frame_a=regs.frame_a(), frame_b=frame_b)


def test_queue_overflow_is_one_event_with_the_readings_dropped():
    pipe, _ = _pipeline()
    lines = pipe.feed(_reading(Kind.BASELINE, T0, R0))
    pipe.note_dropped(7)
    lines += pipe.feed(_reading(Kind.RESULT, T0 + 400 * MS))
    lines += pipe.finish("eof")
    recs = records(lines)
    overflow = events(recs, "queue_overflow")
    assert len(overflow) == 1
    assert_event_shape(overflow[0])
    assert fields(overflow[0]) == {"readings": 7}
    assert kinds(recs).index("event:queue_overflow") < kinds(recs).index("measurement")
    assert recs[-1]["queue"] == {"dropped_readings": 7}
    assert recs[-1]["events"] == {"queue_overflow": 1}


def test_nothing_after_finish_and_finish_twice():
    pipe, _ = _pipeline()
    pipe.feed(_reading(Kind.BASELINE, T0, R0))
    pipe.feed(_reading(Kind.RESULT, T0 + POLL_NS))
    end = pipe.finish("eof")
    assert records(end)[-1]["record"] == "summary"
    summary = dict(pipe.summary)
    assert pipe.feed(_reading(Kind.RESULT, T0 + 2 * POLL_NS, R2)) == []
    assert pipe.feed(_reading(Kind.FAULT, T0 + 3 * POLL_NS)) == []
    pipe.note_dropped(3)
    assert pipe.finish("eof") == []
    assert pipe.finish("signal") == []
    assert pipe.summary == summary


def test_finish_with_nothing_fed_gives_run_and_summary():
    pipe, _ = _pipeline()
    recs = records(pipe.finish("seconds"))
    assert kinds(recs) == ["run", "summary"]
    assert recs[-1]["end_reason"] == "seconds"


@pytest.mark.parametrize("reason", ["seconds", "signal", "eof", "port_lost", "error"])
def test_each_end_reason_is_written(reason):
    pipe, _ = _pipeline()
    pipe.feed(_reading(Kind.BASELINE, T0, R0))
    recs = records(pipe.finish(reason))
    assert recs[-1]["end_reason"] == reason


# ------------------------------------------------------------ the settled points


REAL = 1_794_000_000 * NS


def chained(cap: Cap, drops: dict[int, int] | None = None, meter=None, anchor=None):
    """Detection + pipeline over ``cap`` (its head, if any, gives the detector, as
    ``mcp39f replay`` takes it); ``note_dropped(n)`` just before reading k for each
    (k, n) of ``drops``. With ``meter``: a live pipeline anchored at ``anchor``."""
    selection = select(model_device(), "rich")
    if meter is None:
        pipe = Pipeline(selection, replay_start_ns=S0)
    else:
        pipe = Pipeline(selection, clock=ScriptedClock(anchor), meter=meter)
    lines: list[str] = []
    head, rest = read_head(cap.tx)
    for k, reading in enumerate(replay(rest, head.detector(50))):
        if drops and k in drops:
            pipe.note_dropped(drops[k])
        lines += pipe.feed(reading)
    lines += pipe.finish("eof")
    assert_sparse_sorted(pipe.summary)
    return lines, records(lines), pipe


def test_before_any_answer_silence_counts_from_the_first_reads_return():
    """The run's first read timed out: it returned 100 ms after its request. The
    threshold and silent_ms count from that return."""
    cap = Cap(rtt=100 * MS)
    for k in range(3):  # returns T0, T0 + 100 ms, T0 + 200 ms
        cap.a(T0 + k * 100 * MS, fault_reply("timeout"))
    cap.rtt = 2 * MS
    cap.a(T0 + THRESHOLD_50HZ_NS, fault_reply("nak"))  # 280 ms after the first return
    back = T0 + 300 * MS
    cap.a(back, R0)
    cap.ab(back + POLL_NS, R1)
    lines, recs, _ = replayed(cap)
    assert kinds(recs) == (
        ["run", "event:device_silent", "event:device_restored"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    silent, restored = events(recs)
    assert t_us(lines[1]) == t_of(T0 + THRESHOLD_50HZ_NS)  # not at T0 + 200 ms
    assert fields(silent) == {"polls_failed": 4, "reasons": {"nak": 1, "timeout": 3}}
    assert list(silent["reasons"]) == ["nak", "timeout"]
    assert fields(restored) == {
        "silent_ms": 300,
        "polls_failed": 4,
        "reasons": {"nak": 1, "timeout": 3},
    }
    assert (silent["segment"], restored["segment"]) == (0, 0)


@pytest.mark.parametrize("extra", [-1, 0])
def test_before_any_answer_the_first_valid_answer_restores_from_the_threshold(extra):
    cap = Cap(rtt=100 * MS)
    for k in range(3):
        cap.a(T0 + k * 100 * MS, fault_reply("timeout"))
    cap.rtt = 2 * MS
    back = T0 + THRESHOLD_50HZ_NS + extra
    cap.a(back, R0)
    cap.ab(back + POLL_NS, R1)
    lines, recs, _ = replayed(cap)
    (event,) = events(recs)
    if extra < 0:
        assert event["event"] == "polls_failed"
        assert fields(event) == {"polls_failed": 3, "reasons": {"timeout": 3}}
    else:
        assert event["event"] == "device_restored"
        assert fields(event) == {"silent_ms": 280, "polls_failed": 3, "reasons": {"timeout": 3}}
    assert event["segment"] == 0
    assert t_us(lines[1]) == t_of(back)


def _result_with_a_failed_frame_b(cap: Cap) -> int:
    """Baseline, then a result whose frame B failed once: its time is the first frame A
    read that showed it (returned); the poll that read B again ends 23 ms later."""
    cap.a(T0, R0)
    seen = T0 + POLL_NS
    cap.a(seen, R1).b(seen + 3 * MS, fault_reply("nak", 12))
    cap.ab(seen + POLL_NS, R1)
    return seen


def test_silent_ms_counts_from_the_time_of_the_last_valid_reading():
    cap = Cap(rtt=2 * MS)
    seen = _result_with_a_failed_frame_b(cap)
    cap.rtt = 100 * MS
    for k in (1, 2, 3):  # timeouts returning at seen + 123, 223, 323 ms
        cap.a(seen + 23 * MS + k * 100 * MS, fault_reply("timeout"))
    cap.rtt = 2 * MS
    back = seen + 420 * MS
    cap.a(back, R2)
    _, recs, _ = replayed(cap)
    restored = events(recs, "device_restored")
    assert len(restored) == 1
    # From ``seen``: not from the frame A read again (400) nor its frame B (397).
    assert fields(restored[0]) == {"silent_ms": 420, "polls_failed": 3, "reasons": {"timeout": 3}}


def test_gap_ms_counts_from_the_time_of_the_last_valid_reading():
    cap = Cap(rtt=2 * MS)
    seen = _result_with_a_failed_frame_b(cap)
    cap.a(seen + 420 * MS, R2)
    _, recs, _ = replayed(cap)
    (stalled,) = events(recs, "polling_stalled")
    assert fields(stalled) == {"gap_ms": 420}
    assert stalled["segment"] == 1


def test_gap_ms_is_measured_between_read_returns():
    cap = Cap(rtt=2 * MS)
    last = settled(cap)
    cap.rtt = 9 * MS  # another round trip: its request left 9 ms before it returned
    cap.a(last + 300 * MS, R2)
    _, recs, _ = replayed(cap)
    (stalled,) = events(recs, "polling_stalled")
    assert fields(stalled) == {"gap_ms": 300}


def _meter(status: int) -> Meter:
    return Meter("MCP39F511N", 0x03, 0xFB20, 4, 0x1B000000, 0x10000000, status)


@pytest.mark.parametrize(
    ("probe_status", "first_status", "expected"),
    [
        (0x00F0, 0x00F1, {"status": "0x00f1", "set": ["VSAG"], "cleared": []}),
        (
            0x0CF1,
            0x00F0,
            {"status": "0x00f0", "set": [], "cleared": ["VSAG", "EVENT1", "EVENT2"]},
        ),
        (0x00F0, 0x0000, None),  # only the sign bits differ
        (0x0CF1, 0x0CF1, None),
    ],
)
def test_a_live_runs_first_valid_poll_is_compared_with_the_probe(
    probe_status, first_status, expected
):
    cap = Cap(rtt=2 * MS)
    cap.a(T0, R0.with_(status=first_status))
    cap.ab(T0 + POLL_NS, R1.with_(status=first_status))
    lines, recs, _ = chained(cap, meter=_meter(probe_status), anchor=(REAL, T0 - 5 * MS))
    assert recs[0]["meter"]["status"] == f"{probe_status:#06x}"
    found = events(recs, "status_changed")
    if expected is None:
        assert found == []
    else:
        assert [fields(e) for e in found] == [expected]
        assert kinds(recs)[:3] == ["run", "event:status_changed", "measurement"]
        assert t_us(lines[1]) == us_of(REAL + 5 * MS)  # with the first valid poll


def test_a_replays_first_valid_poll_only_sets_the_status_reference():
    cap = Cap(rtt=0)
    cap.a(T0, R0.with_(status=0x0CF1))
    cap.a(T0 + POLL_NS, R0.with_(status=0x0CF1))
    cap.a(T0 + 2 * POLL_NS, R0.with_(status=0x00F0))
    _, recs, _ = replayed(cap)
    (event,) = events(recs)
    assert fields(event) == {"status": "0x00f0", "set": [], "cleared": ["VSAG", "EVENT1", "EVENT2"]}


def test_queue_overflow_waits_for_the_next_valid_poll_and_comes_first():
    cap = Cap(rtt=0)
    last = settled(cap)  # readings 0 to 5
    cap.a(last + POLL_NS, fault_reply("nak"))  # reading 6: the drop is noted before it
    cap.a(last + 2 * POLL_NS, fault_reply("timeout"))
    back = last + 3 * POLL_NS
    cap.ab(back, R2.with_(status=0x00F4))  # a result, OVERCURR1 set
    lines, recs, _ = chained(cap, drops={6: 7})
    order = kinds(recs)
    start = order.index("event:queue_overflow")
    assert order[start : start + 3] == [
        "event:queue_overflow",
        "event:polls_failed",
        "event:status_changed",
    ]
    assert order[start + 3 :] == ["measurement"] * TWELVE + ["summary"]
    assert {t_us(x) for x in lines[start : start + 3 + TWELVE]} == {t_of(back)}
    (overflow,) = events(recs, "queue_overflow")
    assert_event_shape(overflow)
    assert fields(overflow) == {"readings": 7} and overflow["segment"] == 0
    assert recs[-1]["queue"] == {"dropped_readings": 7}


def test_a_drop_with_no_valid_poll_after_it_is_in_the_summary_only():
    cap = Cap(rtt=0)
    last = settled(cap)
    cap.a(last + POLL_NS, fault_reply("nak"))
    cap.a(last + 2 * POLL_NS, fault_reply("nak"))
    _, recs, _ = chained(cap, drops={6: 4})
    assert events(recs) == []
    s = recs[-1]
    assert s["queue"] == {"dropped_readings": 4}
    assert s["events"] == {}


def test_event_order_with_a_restore():
    cap = Cap(rtt=0)
    last = settled(cap)
    t = last + POLL_NS
    while t <= last + 300 * MS:
        cap.a(t, fault_reply("timeout"))
        t += POLL_NS
    back = last + 320 * MS
    cap.a(back, R2.with_(status=0x00F2))  # VSURGE with the restoring baseline
    lines, recs, _ = chained(cap, drops={7: 2})
    order = kinds(recs)
    i = order.index("event:queue_overflow")
    assert order[i - 1] == "event:device_silent"  # a fault reading never carries it
    assert order[i:] == [
        "event:queue_overflow",
        "event:device_restored",
        "event:status_changed",
        "summary",
    ]
    assert {t_us(x) for x in lines[i : i + 3]} == {t_of(back)}
    assert [(e["event"], e["segment"]) for e in events(recs)] == [
        ("device_silent", 0),
        ("queue_overflow", 1),
        ("device_restored", 1),
        ("status_changed", 1),
    ]


def test_event_order_with_a_stall():
    cap = Cap(rtt=0)
    last = settled(cap)
    back = last + 300 * MS
    cap.a(back, R2.with_(status=0x01F0))  # OVERCURR2 with the baseline after the stall
    cap.ab(back + POLL_NS, R3.with_(status=0x01F0))
    lines, recs, _ = chained(cap, drops={6: 1})
    order = kinds(recs)
    i = order.index("event:queue_overflow")
    assert order[i : i + 3] == [
        "event:queue_overflow",
        "event:polling_stalled",
        "event:status_changed",
    ]
    assert order[i + 3 :] == ["measurement"] * TWELVE + ["summary"]
    assert {e["segment"] for e in events(recs)} == {1}


def test_device_silent_carries_the_segment_that_went_silent():
    cap = Cap(rtt=0)
    last = settled(cap)  # segment 0
    back = last + 300 * MS
    cap.a(back, R2)  # a stall: segment 1
    cap.ab(back + POLL_NS, R3)
    cap.idle(back + 2 * POLL_NS, back + 6 * POLL_NS, R3)
    quiet = back + 5 * POLL_NS
    t = quiet + POLL_NS
    while t <= quiet + 300 * MS:
        cap.a(t, fault_reply("nak"))
        t += POLL_NS
    cap.a(quiet + 320 * MS, Regs().nth(4))
    _, recs, _ = replayed(cap)
    assert [(e["event"], e["segment"]) for e in events(recs)] == [
        ("polling_stalled", 1),
        ("device_silent", 1),
        ("device_restored", 2),
    ]


def test_an_unchanged_row_has_the_time_of_its_frame_a_read():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    change = T0 + POLL_NS
    cap.ab(change, R1)
    deadline = change + 360 * MS
    cap.idle(change + POLL_NS, deadline, R1)
    cap.a(deadline, R1).b(deadline + 57 * MS, R1)  # frame B returned 57 ms after frame A
    lines, recs, _ = replayed(cap)
    rows = [x for x, r in zip(lines, recs) if r.get("flags") == ["UNCHANGED"]]
    assert len(rows) == TWELVE
    assert {t_us(x) for x in rows} == {t_of(deadline)}


def test_reasons_keys_are_sorted():
    cap = Cap(rtt=0)
    last = settled(cap)
    for k, kind in enumerate(["timeout", "nak", "bad_reply", "checksum_failed", "timeout"], 1):
        cap.a(last + k * POLL_NS, fault_reply(kind))
    cap.ab(last + 6 * POLL_NS, R2)
    _, recs, _ = replayed(cap)
    (event,) = events(recs)
    assert list(event["reasons"].items()) == [
        ("bad_reply", 1),
        ("checksum_failed", 1),
        ("nak", 1),
        ("timeout", 2),
    ]


def test_undocumented_status_bits_are_named_bit_n():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.a(T0 + POLL_NS, R0.with_(status=0x20F0))
    cap.a(T0 + 2 * POLL_NS, R0.with_(status=0xD0F0))
    _, recs, _ = replayed(cap)
    first, second = events(recs, "status_changed")
    assert fields(first) == {"status": "0x20f0", "set": ["BIT13"], "cleared": []}
    assert fields(second) == {
        "status": "0xd0f0",
        "set": ["AC_STATUS", "BIT14", "BIT15"],
        "cleared": ["BIT13"],
    }
