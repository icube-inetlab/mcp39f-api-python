"""The accumulation interval N in the records of a run and in its capture (ADR 0024, A1).

Detection + pipeline over captures with chosen stamps, chained as ``mcp39f
replay`` chains them (the capture's head gives the detector): the
``accumulation_n_set`` event (``n_found``, ``n_set``, its detail) with the
reading that carries a write the chip acknowledged, a fault included, silent or
not; its place among a reading's events (``queue_overflow``, then
``device_restored`` / ``polls_failed`` / ``polling_stalled`` chosen as without
the write, then it, then ``status_changed``; on a fault after
``device_silent``); its segment (the one a baseline starts, else the running one,
0 before the first); a segment a write starts gives no ``polling_stalled``; the
summary's count. ``read_head``: the lines before the first frame A, the last
valid configuration read giving N, an acknowledged write after a configuration
read the run start's write; no configuration read: a capture made before ADR
0024 (N=4, no guard); an N outside 0..4 refused. ``replay``: a request the
detection makes is the next line when that line answers it, else a request that
timed out and was never sent (a write never sent starts no settle); a fresh
run's log replays to its live readings.
"""

import pytest
from mcp39f.device.models import NWrite
from mcp39f.device.polling import CaptureHead, Detector, Kind, read_head, replay
from mcp39f.errors import UsageError
from mcp39f.measure import select
from mcp39f.pipeline import Pipeline
from mcp39f_support import (
    CSFAIL,
    EVENT_FIELDS,
    MS,
    NAK,
    NS,
    Cap,
    Chip,
    Regs,
    assert_sparse_sorted,
    configuration_reply,
    events,
    fault_reply,
    kinds,
    measurements,
    model_device,
    records,
    t_us,
    tx_conf,
    tx_write,
    us_of,
)

S0 = 1_794_839_268_000_000_000  # replay --start, epoch ns
T0 = 7_000 * NS
R = [Regs().nth(k) for k in range(80)]
TWELVE = 12  # series of a rich run with both channels
DETAIL = (
    "accumulation interval parameter N set to {n_set} (a result every {cycles} line "
    "cycles); the chip held {n_found}"
)


def chained(cap: Cap, drops: dict[int, int] | None = None):
    """``mcp39f replay`` over ``cap``: its head gives the detector; ``note_dropped(n)``
    just before reading k for each (k, n) of ``drops``. Returns (lines, records,
    readings, summary)."""
    pipe = Pipeline(select(model_device(), "rich"), replay_start_ns=S0)
    head, rest = read_head(cap.tx)
    lines: list[str] = []
    readings = []
    for k, reading in enumerate(replay(rest, head.detector(50))):
        if drops and k in drops:
            pipe.note_dropped(drops[k])
        readings.append(reading)
        lines += pipe.feed(reading)
    lines += pipe.finish("eof")
    assert_sparse_sorted(pipe.summary)
    return lines, records(lines), readings, pipe.summary


def t_of(stamp: int, first: int) -> int:
    return us_of(S0 + stamp - first)


def n_set_event(n_found: int, n_set: int, segment: int) -> dict:
    """The event's keys after ``t`` (docs/output-formats.md, "event"; ADR 0024 A1)."""
    return {
        "v": 1,
        "record": "event",
        "event": "accumulation_n_set",
        "device": "bench",
        "segment": segment,
        "n_found": n_found,
        "n_set": n_set,
        "detail": DETAIL.format(n_set=n_set, cycles=2**n_set, n_found=n_found),
    }


def without_t(rec: dict) -> dict:
    assert list(rec)[0] == "t"
    return {k: rec[k] for k in list(rec)[1:]}


def fields(rec: dict) -> dict:
    return {k: rec[k] for k in EVENT_FIELDS[rec["event"]]}


def summary_body(rec: dict) -> dict:
    assert rec["record"] == "summary"
    return {k: rec[k] for k in list(rec)[4:]}


def n0_run(cap: Cap) -> int:
    """Head N=0, baseline at T0, result seq 0 at T0 + 10 ms, idle polls; returns the
    first UNCHANGED deadline (the change + 20 ms + 2 x 10 ms)."""
    cap.conf(T0 - 50 * MS, 0)
    cap.a(T0, R[0])
    cap.ab(T0 + 10 * MS, R[1], b_after=2 * MS)
    cap.idle(T0 + 20 * MS, T0 + 50 * MS, R[1], step=10 * MS)
    return T0 + 50 * MS


def settle_out(cap: Cap, write_done: int, regs: Regs, start: int) -> int:
    """Steady polls every 10 ms from ``start`` while a 4 -> 0 settle runs (340 ms after
    the write's return), then the poll that ends it; returns its stamp."""
    deadline = write_done + 340 * MS
    t = start
    while t < deadline:
        cap.a(t, regs)
        t += 10 * MS
    cap.a(t, regs)
    return t


# --------------------------------------------------------------------------- the event


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4])
def test_the_event_detail_names_the_n_set_its_cycles_and_the_n_found(n):
    found = 4 if n != 4 else 0
    cap = Cap(rtt=0)
    cap.conf(T0 - 9 * MS, found).write_n(T0 - 6 * MS, n).conf(T0 - 3 * MS, n)  # the start's
    cap.a(T0, R[0])
    lines, recs, readings, _ = chained(cap)
    assert readings[0].n_set == (found, n)
    (event,) = events(recs)
    assert without_t(event) == n_set_event(found, n, 0)
    assert list(event) == ["t", *n_set_event(found, n, 0)]
    assert t_us(lines[1]) == t_of(T0, T0)


def test_a_write_by_the_guard_is_one_event_in_the_segment_it_starts():
    """N=0, an UNCHANGED reading finds the chip at 4: the write's poll is a baseline (no
    result lost: no polling_stalled), the event carries the new segment and its time."""
    cap = Cap(rtt=0)
    due = n0_run(cap)
    cap.a(due, R[1]).conf(due + 2 * MS, 4).write_n(due + 4 * MS, 0).conf(due + 6 * MS, 0)
    end = settle_out(cap, due + 4 * MS, R[1], due + 10 * MS)
    cap.ab(end + 10 * MS, R[2], b_after=2 * MS)
    lines, recs, readings, summary = chained(cap)
    assert kinds(recs) == (
        ["run"]
        + ["measurement"] * TWELVE
        + ["event:accumulation_n_set"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    (event,) = events(recs)
    assert without_t(event) == n_set_event(4, 0, 1)
    assert t_us(lines[13]) == t_of(due, T0)
    after = measurements(recs)[TWELVE:]
    assert {(r["seq"], r["segment"]) for r in after} == {(1, 1)}
    assert {t_us(x) for x in lines[14:26]} == {t_of(end + 10 * MS, T0)}
    polls = sum(1 for x in cap.tx if x.address == 0x0002)  # one reading per frame A
    assert summary_body(recs[-1]) == {
        "end_reason": "eof",
        "polls": {"total": polls, "valid": polls, "failed": {}, "frame_b_failed": 0},
        "results": {"changed": 2, "unchanged": 0, "baselines": 2, "segments": 2},
        "values": {"emitted": 24, "flagged": {}},
        "rows": 24,
        "events": {"accumulation_n_set": 1},
        "queue": {"dropped_readings": 0},
        "silences": 0,
        "timing": {"shifted_segments": 0, "shifted_ns": 0},
    }


def test_after_a_short_burst_the_write_comes_with_polls_failed_as_without_it():
    """The same write after one failed poll that lost nothing: ``polls_failed`` (as the
    UNCHANGED reading without the write would have given), then the event."""
    cap = Cap(rtt=0)
    cap.conf(T0 - 50 * MS, 0)
    cap.a(T0, R[0])
    cap.ab(T0 + 10 * MS, R[1], b_after=2 * MS)
    cap.idle(T0 + 20 * MS, T0 + 40 * MS, R[1], step=10 * MS)  # +20, +30
    cap.a(T0 + 40 * MS, fault_reply("nak"))  # fast: no result could be lost
    due = T0 + 50 * MS
    cap.a(due, R[1]).conf(due + 2 * MS, 4).write_n(due + 4 * MS, 0).conf(due + 6 * MS, 0)
    lines, recs, readings, summary = chained(cap)
    assert readings[-1].kind is Kind.BASELINE and not readings[-1].lost
    assert kinds(recs)[-3:] == ["event:polls_failed", "event:accumulation_n_set", "summary"]
    failed, written = events(recs)
    assert fields(failed) == {"polls_failed": 1, "reasons": {"nak": 1}}
    assert (failed["segment"], written["segment"]) == (1, 1)
    assert without_t(written) == n_set_event(4, 0, 1)
    assert t_us(lines[-3]) == t_us(lines[-2]) == t_of(due, T0)
    assert summary["events"] == {"accumulation_n_set": 1, "polls_failed": 1}


def test_the_events_of_a_restoration_that_writes_come_in_order():
    cap = Cap(rtt=0)
    cap.conf(T0 - 50 * MS, 0)
    cap.a(T0, R[0])
    cap.ab(T0 + 10 * MS, R[1], b_after=2 * MS)
    cap.rtt = 100 * MS
    cap.a(T0 + 120 * MS, fault_reply("timeout"))  # silent at once (span 100 ms > 20)
    cap.a(T0 + 220 * MS, fault_reply("timeout"))
    cap.rtt = 0
    back = T0 + 230 * MS
    vsurge = R[2].with_(status=0x00F2)
    cap.a(back, vsurge).conf(back + 2 * MS, 4).write_n(back + 4 * MS, 0).conf(back + 6 * MS, 0)
    end = settle_out(cap, back + 4 * MS, vsurge, back + 10 * MS)
    cap.ab(end + 10 * MS, R[3].with_(status=0x00F2), b_after=2 * MS)
    lines, recs, readings, summary = chained(cap, drops={4: 3})
    assert readings[4].kind is Kind.BASELINE and readings[4].lost
    assert readings[4].n_set == (4, 0)
    assert kinds(recs) == (
        ["run"]
        + ["measurement"] * TWELVE
        + [
            "event:device_silent",
            "event:queue_overflow",
            "event:device_restored",
            "event:accumulation_n_set",
            "event:status_changed",
        ]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    silent, overflow, restored, written, status = events(recs)
    assert t_us(lines[13]) == t_of(T0 + 120 * MS, T0) and silent["segment"] == 0
    assert {t_us(x) for x in lines[14:18]} == {t_of(back, T0)}
    assert [e["segment"] for e in (overflow, restored, written, status)] == [1, 1, 1, 1]
    assert fields(overflow) == {"readings": 3}
    assert fields(restored) == {"silent_ms": 220, "polls_failed": 2, "reasons": {"timeout": 2}}
    assert without_t(written) == n_set_event(4, 0, 1)
    assert fields(status) == {"status": "0x00f2", "set": ["VSURGE"], "cleared": []}
    assert summary["events"] == {
        "accumulation_n_set": 1,
        "device_restored": 1,
        "device_silent": 1,
        "queue_overflow": 1,
        "status_changed": 1,
    }
    assert summary["results"] == {"changed": 2, "unchanged": 0, "baselines": 2, "segments": 2}
    assert summary["silences"] == 1


def test_a_restoration_without_a_silence_that_writes_still_gives_device_restored():
    """N=0: frame B fails (a NAK, fast: no silence), the next frame A shows another result:
    the pending one was lost, a restoration; the chip restarted, the guard writes 0. A
    result was lost after failed polls: ``device_restored`` (as without the write, not
    ``polls_failed``), then the event, both carrying the new segment."""
    cap = Cap(rtt=0)
    cap.conf(T0 - 50 * MS, 0)
    cap.a(T0, R[0])
    cap.ab(T0 + 10 * MS, R[1], b_after=2 * MS)  # seq 0
    cap.a(T0 + 20 * MS, R[2]).b(T0 + 22 * MS, bytes([NAK]))  # R[2] pending
    back = T0 + 30 * MS
    cap.a(back, R[3]).conf(back + 2 * MS, 4).write_n(back + 4 * MS, 0).conf(back + 6 * MS, 0)
    end = settle_out(cap, back + 4 * MS, R[3], back + 10 * MS)
    cap.ab(end + 10 * MS, R[4], b_after=2 * MS)  # seq 1
    lines, recs, readings, summary = chained(cap)
    assert [r.kind for r in readings[:4]] == [Kind.BASELINE, Kind.RESULT, Kind.FAULT, Kind.BASELINE]
    assert not readings[2].silent and readings[2].fault_frame == "B"
    assert readings[3].lost and readings[3].n_set == (4, 0)
    assert kinds(recs) == (
        ["run"]
        + ["measurement"] * TWELVE
        + ["event:device_restored", "event:accumulation_n_set"]
        + ["measurement"] * TWELVE
        + ["summary"]
    )
    restored, written = events(recs)
    assert fields(restored) == {"silent_ms": 20, "polls_failed": 1, "reasons": {"nak": 1}}
    assert (restored["segment"], written["segment"]) == (1, 1)
    assert without_t(written) == n_set_event(4, 0, 1)
    assert t_us(lines[13]) == t_us(lines[14]) == t_of(back, T0)
    assert [(r["seq"], r["segment"]) for r in measurements(recs)[::TWELVE]] == [(0, 0), (1, 1)]
    assert t_us(lines[15]) == t_of(end + 10 * MS, T0)
    assert summary["events"] == {"accumulation_n_set": 1, "device_restored": 1}
    assert summary["results"] == {"changed": 2, "unchanged": 0, "baselines": 2, "segments": 2}
    assert summary["polls"]["failed"] == {"nak": 1} and summary["polls"]["frame_b_failed"] == 1
    assert summary["silences"] == 0


def test_a_failed_read_back_gives_the_event_with_its_fault_in_the_running_segment():
    """N=4, an UNCHANGED reading finds 0, writes 4 (acknowledged), the read-back fails:
    the failed poll carries the write (event, segment 0, the fault's time); the next
    answer restores (a new segment)."""
    cap = Cap(rtt=0)
    cap.conf(T0 - 50 * MS, 4)
    cap.a(T0, R[0])
    change = T0 + 20 * MS
    cap.ab(change, R[1], b_after=2 * MS)
    due = change + 360 * MS
    cap.idle(change + 20 * MS, due, R[1])
    cap.a(due, R[1]).conf(due + 2 * MS, 0).write_n(due + 4 * MS, 4).conf(due + 6 * MS, bytes([NAK]))
    back = due + 20 * MS
    cap.a(back, R[1]).conf(back + 2 * MS, 4)
    cap.a(back + 80 * MS, R[1])  # the 0 -> 4 settle (60 ms after the write) ends here
    cap.ab(back + 100 * MS, R[2], b_after=2 * MS)
    lines, recs, readings, summary = chained(cap)
    (fault,) = [r for r in readings if r.kind is Kind.FAULT]
    assert fault.n_set == (0, 4) and not fault.silent and fault.t_mono_ns == due + 6 * MS
    assert str(fault.fault) == "nak" and fault.fault_frame == "configuration"
    order = kinds(recs)
    i = order.index("event:accumulation_n_set")
    assert order[i - TWELVE : i] == ["measurement"] * TWELVE  # seq 0's rows before it
    written = recs[i]
    assert without_t(written) == n_set_event(0, 4, 0)
    assert t_us(lines[i]) == t_of(due + 6 * MS, T0)
    assert [r.kind for r in readings[-3:]] == [Kind.BASELINE, Kind.IDLE, Kind.RESULT]
    assert readings[-3].lost and readings[-3].n_set is None
    assert order[i + 1] == "event:device_restored" and recs[i + 1]["segment"] == 1
    assert [(r["seq"], r["segment"]) for r in measurements(recs)[::TWELVE]] == [(0, 0), (1, 1)]
    assert summary["polls"]["failed"] == {"nak": 1} and summary["polls"]["frame_b_failed"] == 0
    assert summary["events"] == {"accumulation_n_set": 1, "device_restored": 1}


def test_a_silent_failed_read_back_gives_device_silent_then_the_event():
    cap = Cap(rtt=0)
    due = n0_run(cap)
    cap.a(due, R[1]).conf(due + 2 * MS, 4).write_n(due + 4 * MS, 0)
    cap.rtt = 100 * MS
    cap.conf(due + 104 * MS, b"")  # the read-back timed out: 104 ms after the frame A
    lines, recs, readings, summary = chained(cap)
    assert readings[-1].kind is Kind.FAULT and readings[-1].silent
    assert readings[-1].n_set == (4, 0)
    assert kinds(recs)[-3:] == ["event:device_silent", "event:accumulation_n_set", "summary"]
    silent, written = events(recs)
    assert silent["segment"] == written["segment"] == 0
    assert without_t(written) == n_set_event(4, 0, 0)
    assert t_us(lines[-3]) == t_us(lines[-2]) == t_of(due + 104 * MS, T0)
    assert summary["events"] == {"accumulation_n_set": 1, "device_silent": 1}
    assert summary["polls"]["failed"] == {"timeout": 1}


def test_the_run_starts_write_is_carried_by_a_first_reading_that_failed():
    cap = Cap(rtt=0)
    cap.conf(T0 - 9 * MS, 4).write_n(T0 - 6 * MS, 0).conf(T0 - 3 * MS, 0)
    cap.a(T0, fault_reply("nak"))
    # The first valid answer, after a failed poll that lost nothing: no restoration, so
    # no N read (a configuration request here would find no line: a failed poll).
    cap.a(T0 + 10 * MS, R[0])
    end = settle_out(cap, T0 - 6 * MS, R[0], T0 + 20 * MS)
    cap.ab(end + 10 * MS, R[1], b_after=2 * MS)
    lines, recs, readings, summary = chained(cap)
    assert readings[0].kind is Kind.FAULT and readings[0].n_set == (4, 0)
    assert readings[1].kind is Kind.BASELINE and not readings[1].lost
    assert all(r.n_set is None for r in readings[1:])
    assert [r.kind for r in readings].count(Kind.FAULT) == 1
    assert kinds(recs)[:3] == ["run", "event:accumulation_n_set", "event:polls_failed"]
    written, failed = events(recs)
    assert without_t(written) == n_set_event(4, 0, 0)
    assert t_us(lines[1]) == t_of(T0, T0)  # the fault's time
    assert failed["segment"] == 0 and t_us(lines[2]) == t_of(T0 + 10 * MS, T0)
    assert [(r["seq"], r["segment"]) for r in measurements(recs)[::TWELVE]] == [(0, 0)]
    assert summary["events"] == {"accumulation_n_set": 1, "polls_failed": 1}


def test_the_start_write_and_a_guards_write_count_twice():
    cap = Cap(rtt=0)
    cap.conf(T0 - 9 * MS, 4).write_n(T0 - 6 * MS, 0).conf(T0 - 3 * MS, 0)
    cap.a(T0, R[0])
    end = settle_out(cap, T0 - 6 * MS, R[0], T0 + 10 * MS)
    cap.idle(end + 10 * MS, end + 40 * MS, R[0], step=10 * MS)
    due = end + 40 * MS
    cap.a(due, R[0]).conf(due + 2 * MS, 4).write_n(due + 4 * MS, 0).conf(due + 6 * MS, 0)
    lines, recs, readings, summary = chained(cap)
    assert [r.n_set for r in readings if r.n_set] == [(4, 0), (4, 0)]
    assert [(e["event"], e["segment"]) for e in events(recs)] == [
        ("accumulation_n_set", 0),
        ("accumulation_n_set", 1),
    ]
    assert summary["events"] == {"accumulation_n_set": 2}
    assert summary["results"]["segments"] == 2 and summary["results"]["baselines"] == 2


# --------------------------------------------------------------------------- read_head


def test_a_capture_without_a_configuration_read_is_n_4_without_the_guard():
    cap = Cap(rtt=0)
    cap.a(T0, R[0]).ab(T0 + 20 * MS, R[1])
    head, rest = read_head(cap.tx)
    assert head == CaptureHead(4, None, False)
    assert list(rest) == cap.tx  # nothing consumed: the first line is a frame A
    detector = head.detector(50)
    assert isinstance(detector, Detector)
    assert (detector.accumulation_n, detector.poll_period_ns) == (4, 20 * MS)


def test_the_lines_before_the_first_frame_a_are_the_head():
    cap = Cap(rtt=0)
    cap.b(T0 - 30 * MS, R[9])  # a stray frame B before any frame A: part of the head
    cap.conf(T0 - 20 * MS, 1)
    cap.a(T0, R[0]).conf(T0 + 3 * MS, 3).ab(T0 + 20 * MS, R[1])
    head, rest = read_head(cap.tx)
    assert head == CaptureHead(1, None, True)
    assert list(rest) == cap.tx[2:]  # the configuration read after a frame A is no head


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4])
def test_the_configuration_read_of_the_head_gives_n_with_the_guard(n):
    cap = Cap(rtt=0)
    cap.conf(T0 - 20 * MS, n)
    cap.a(T0, R[0])
    head, rest = read_head(cap.tx)
    assert head == CaptureHead(n, None, True)
    assert list(rest) == cap.tx[1:]
    detector = head.detector(50)
    assert detector.accumulation_n == n
    assert detector.poll_period_ns == (10 * MS if n == 0 else 20 * MS)


def test_an_acknowledged_write_after_a_configuration_read_is_the_run_starts():
    cap = Cap(rtt=2 * MS)
    cap.conf(T0 - 20 * MS, 4).write_n(T0 - 15 * MS, 0).conf(T0 - 10 * MS, 0)
    cap.a(T0, R[0])
    head, _ = read_head(cap.tx)
    assert head == CaptureHead(0, NWrite(4, 0, T0 - 15 * MS), True)  # t_ack: its t_done


def test_the_last_valid_configuration_read_gives_n():
    cap = Cap(rtt=0)
    cap.conf(T0 - 30 * MS, 2).conf(T0 - 20 * MS, 3).conf(T0 - 10 * MS, bytes([NAK]))
    cap.a(T0, R[0])
    assert read_head(cap.tx)[0] == CaptureHead(3, None, True)


@pytest.mark.parametrize("reply", [bytes([NAK]), bytes([CSFAIL]), b"", b"\xff", b"\x06\x06"])
def test_a_write_the_chip_did_not_acknowledge_is_no_start_write(reply):
    cap = Cap(rtt=0)
    cap.conf(T0 - 20 * MS, 4).write_n(T0 - 15 * MS, 0, reply).conf(T0 - 10 * MS, 4)
    cap.a(T0, R[0])
    assert read_head(cap.tx)[0] == CaptureHead(4, None, True)


@pytest.mark.parametrize("n", [5, 255, 256, 0xFFFF])
def test_a_head_n_outside_0_to_4_is_refused(n):
    cap = Cap(rtt=0)
    cap.conf(T0 - 20 * MS, n)
    cap.a(T0, R[0])
    with pytest.raises(UsageError) as info:
        read_head(cap.tx)
    assert str(info.value) == f"the capture's accumulation interval parameter is {n}: not 0..4"


@pytest.mark.parametrize("n", [5, 0xFFFF])
def test_a_head_n_outside_0_to_4_is_refused_naming_the_capture_file(n):
    cap = Cap(rtt=0)
    cap.conf(T0 - 20 * MS, n)
    cap.a(T0, R[0])
    with pytest.raises(UsageError) as info:
        read_head(cap.tx, "runs/cap 1.jsonl")
    assert str(info.value) == (
        f"runs/cap 1.jsonl: the capture's accumulation interval parameter is {n}: not 0..4"
    )


def test_a_write_before_any_configuration_read_is_no_start_write():
    """The run start's write names the N found by the configuration read before it: a
    write line with none before it is no start write (the read after it gives N)."""
    cap = Cap(rtt=0)
    cap.write_n(T0 - 15 * MS, 0).conf(T0 - 10 * MS, 0)
    cap.a(T0, R[0])
    assert read_head(cap.tx)[0] == CaptureHead(0, None, True)


def test_an_empty_capture_has_the_head_of_an_old_one():
    head, rest = read_head([])
    assert head == CaptureHead(4, None, False)
    assert list(rest) == []


# --------------------------------------------------------------------------- replay


GUARD_WRITE = ["configuration", "write", "configuration"]


def _live_run() -> tuple[list, list, list]:
    """A run at N=0 driven live (a Chip answering the detector), its start's write 4 ->
    0 (ACK at T0 - 6 ms: settle to T0 + 334 ms): results; a failed frame B; UNCHANGED
    readings; a restart found by an UNCHANGED reading (write, read-back: a settle to
    T0 + 840 ms); a silence; the next restart found by the restoration, whose read-back
    fails (settle to T0 + 1300 ms); the next answer restoring; a third restart found by
    an UNCHANGED reading whose write is refused (NAK: settle to T0 + 1680 ms); the
    restoration inside it writing nothing; the next guard after it writing. Returns
    (the capture's head, the log of the polls, the live readings)."""
    t_ack = T0 - 6 * MS
    head = [
        tx_conf(T0 - 9 * MS, configuration_reply(4)),
        tx_write(t_ack, 0),
        tx_conf(T0 - 3 * MS, configuration_reply(0)),
    ]
    c = Chip(Detector(0, 50, write=NWrite(4, 0, t_ack)), n=0)
    live = []

    def poll(t, a, **kw):
        reading, asked = c.poll(t, a, **kw)
        live.append(reading)
        return reading, asked

    for k in range(40):  # T0 .. T0 + 390 ms: a new result every 20 ms
        poll(T0 + k * 10 * MS, R[k // 2])
    t = T0 + 400 * MS
    poll(t, R[20], b=fault_reply("nak", 12), at={"frame_b": (t, t + 2 * MS)})
    for k in range(1, 10):  # the pending result, then UNCHANGED readings at +440, 460, 480
        poll(t + k * 10 * MS, R[20])
    c.n = 4  # a restart the silence rule missed
    reading, asked = poll(T0 + 500 * MS, R[20])
    assert asked == GUARD_WRITE and reading.n_set == (4, 0)
    for k in range(51, 85):  # settling, then its end at T0 + 840 ms
        poll(T0 + k * 10 * MS, R[20])
    reading, _ = poll(T0 + 950 * MS, fault_reply("timeout"), sent=T0 + 850 * MS)
    assert reading.silent
    c.n = 4  # the chip restarted again
    reading, asked = poll(T0 + 960 * MS, R[21], readback=bytes([CSFAIL]))
    assert asked == GUARD_WRITE and reading.kind is Kind.FAULT and reading.n_set == (4, 0)
    reading, asked = poll(T0 + 970 * MS, R[21])  # restores: the chip holds 0
    assert asked == ["configuration"] and reading.kind is Kind.BASELINE
    for k in range(98, 134):  # settling, its end at T0 + 1300 ms, then steady
        poll(T0 + k * 10 * MS, R[21])
    c.n = 4
    reading, asked = poll(T0 + 1340 * MS, R[21], write=bytes([NAK]))
    assert asked == ["configuration", "write"] and reading.kind is Kind.FAULT
    assert reading.n_set is None  # refused: nothing carried (nor the read-back's write)
    reading, asked = poll(T0 + 1350 * MS, R[21])  # a restoration inside its settle
    assert asked == ["configuration"] and reading.kind is Kind.BASELINE
    assert reading.n_set is None
    for k in range(136, 172):  # settling, its end at T0 + 1680 ms, then steady
        poll(T0 + k * 10 * MS, R[21])
    reading, asked = poll(T0 + 1720 * MS, R[21])  # the next guard after it writes
    assert asked == GUARD_WRITE and reading.n_set == (4, 0)
    assert {r.kind for r in live} == set(Kind)
    return head, c.log, live


def test_a_fresh_runs_log_replays_to_its_live_readings():
    head, log, live = _live_run()
    captured, rest = read_head([*head, *log])
    assert captured == CaptureHead(0, NWrite(4, 0, T0 - 6 * MS), True)
    assert list(replay(rest, captured.detector(50))) == live
    # Each acknowledged write once, by its poll's reading (the start's by the first one).
    assert [(r.t_mono_ns - T0, r.kind, r.n_set) for r in live if r.n_set is not None] == [
        (0, Kind.BASELINE, (4, 0)),
        (500 * MS, Kind.BASELINE, (4, 0)),
        (960 * MS, Kind.FAULT, (4, 0)),
        (1720 * MS, Kind.BASELINE, (4, 0)),
    ]


def test_the_log_of_a_live_run_holds_its_guard_reads_and_writes_in_order():
    _, log, live = _live_run()
    on_wire = []
    for x in log:
        if x.written is not None:
            on_wire.append("W")
        else:
            on_wire.append(
                {(0x0002, 32): "A", (0x0022, 12): "B", (0x00A0, 10): "C"}[(x.address, x.count)]
            )
    assert on_wire.count("A") == len(live)
    assert on_wire.count("W") == 4
    for k, kind in enumerate(on_wire):
        if kind == "W":
            assert on_wire[k - 2 : k] == ["A", "C"]  # frame A, the N read, the write
            if log[k].reply == bytes([0x06]):
                assert on_wire[k + 1] == "C"  # then the read-back
        if kind == "C":
            assert on_wire[k - 1] in ("A", "W")


def test_a_configuration_read_the_capture_lacks_timed_out_and_was_never_sent():
    """N=4: an UNCHANGED reading's N read missing: a failed poll (timeout, the clock and
    the comparison bytes untouched); the next poll, still due, reads N then frame B."""
    cap = Cap(rtt=0)
    cap.conf(T0 - 50 * MS, 4)
    cap.a(T0, R[0])
    change = T0 + 20 * MS
    cap.ab(change, R[1], b_after=2 * MS)
    due = change + 360 * MS
    cap.idle(change + 20 * MS, due, R[1])
    cap.a(due, R[1])  # no configuration line after it
    again = due + 20 * MS
    cap.a(again, R[1]).conf(again + 2 * MS, 4).b(again + 4 * MS, R[1])
    _, recs, readings, summary = chained(cap)
    missing = readings[-2]
    assert missing.kind is Kind.FAULT and str(missing.fault) == "timeout"
    assert missing.fault_frame == "configuration"
    assert missing.t_mono_ns == due  # never sent: timed out as frame A returned (frame B's rule)
    assert readings[-1].kind is Kind.UNCHANGED and readings[-1].t_mono_ns == again
    assert summary["polls"]["failed"] == {"timeout": 1}
    assert summary["results"] == {"changed": 1, "unchanged": 1, "baselines": 1, "segments": 1}


def test_a_write_the_capture_lacks_was_never_sent_and_starts_no_settle():
    """N=0: the guard found 4, the write line is missing (a failed poll, ``write``,
    timeout); the next answer restores and, no settle running, writes: the capture's
    write and read-back lines are its."""
    cap = Cap(rtt=0)
    due = n0_run(cap)
    cap.a(due, R[1]).conf(due + 2 * MS, 4)  # the write line missing
    back = due + 10 * MS
    cap.a(back, R[1]).conf(back + 2 * MS, 4).write_n(back + 4 * MS, 0).conf(back + 6 * MS, 0)
    _, recs, readings, summary = chained(cap)
    missing, restored = readings[-2:]
    assert missing.kind is Kind.FAULT and missing.fault_frame == "write"
    assert str(missing.fault) == "timeout" and missing.n_set is None
    # Asked after the N read returned: not stamped before that return.
    assert missing.t_mono_ns >= due + 2 * MS
    assert restored.kind is Kind.BASELINE and restored.lost and restored.n_set == (4, 0)
    assert restored.t_mono_ns == back
    assert summary["events"]["accumulation_n_set"] == 1


def test_a_read_back_the_capture_lacks_is_a_failed_poll_carrying_the_write():
    cap = Cap(rtt=0)
    due = n0_run(cap)
    cap.a(due, R[1]).conf(due + 2 * MS, 4).write_n(due + 4 * MS, 0)  # no read-back line
    cap.a(due + 10 * MS, R[1]).conf(due + 12 * MS, 0)
    _, recs, readings, summary = chained(cap)
    missing, restored = readings[-2:]
    assert missing.kind is Kind.FAULT and missing.fault_frame == "configuration"
    assert str(missing.fault) == "timeout" and missing.n_set == (4, 0)
    # Asked after the write returned: not stamped before that return.
    assert missing.t_mono_ns >= due + 4 * MS
    assert restored.kind is Kind.BASELINE and restored.lost and restored.n_set is None


def test_lines_the_detection_did_not_ask_for_are_skipped():
    """A configuration read, a write and a frame B after idle frames A (nobody asked):
    skipped; the write starts no settle (the next change is a result)."""
    cap = Cap(rtt=0)
    cap.conf(T0 - 50 * MS, 0)
    cap.a(T0, R[0])
    cap.a(T0 + 10 * MS, R[0]).conf(T0 + 12 * MS, 4).write_n(T0 + 14 * MS, 0)
    cap.a(T0 + 20 * MS, R[0]).b(T0 + 22 * MS, R[5])
    cap.ab(T0 + 30 * MS, R[1], b_after=2 * MS)
    _, recs, readings, summary = chained(cap)
    assert [r.kind for r in readings] == [Kind.BASELINE, Kind.IDLE, Kind.IDLE, Kind.RESULT]
    assert readings[-1].frame_b == R[1].frame_b()
    assert all(r.n_set is None for r in readings)
    assert summary["polls"] == {"total": 4, "valid": 4, "failed": {}, "frame_b_failed": 0}
    assert summary["events"] == {}


def test_a_frame_b_missing_after_the_guards_n_read_timed_out():
    cap = Cap(rtt=0)
    due = n0_run(cap)
    cap.a(due, R[1]).conf(due + 2 * MS, 0)  # the N read, then no frame B line
    _, recs, readings, summary = chained(cap)
    assert readings[-1].kind is Kind.FAULT and readings[-1].fault_frame == "B"
    assert str(readings[-1].fault) == "timeout"
    assert readings[-1].t_mono_ns >= due + 2 * MS  # asked after the N read returned
    assert summary["polls"]["frame_b_failed"] == 1


def test_a_capture_made_before_adr_0024_replays_without_the_guard():
    """No configuration read in the head: an UNCHANGED deadline reads frame B at once
    (today's capture lines), a restoration reads nothing."""
    cap = Cap(rtt=0)
    cap.a(T0, R[0])
    change = T0 + 20 * MS
    cap.ab(change, R[1], b_after=2 * MS)
    due = change + 360 * MS
    cap.idle(change + 20 * MS, due, R[1])
    cap.ab(due, R[1], b_after=2 * MS)
    t = due + 20 * MS
    while t <= due + 320 * MS:
        cap.a(t, fault_reply("timeout"))
        t += 20 * MS
    cap.a(t, R[2])
    cap.ab(t + 20 * MS, R[3], b_after=2 * MS)
    _, recs, readings, summary = chained(cap)
    assert [r.kind for r in readings if r.kind is not Kind.IDLE and r.kind is not Kind.FAULT] == [
        Kind.BASELINE,
        Kind.RESULT,
        Kind.UNCHANGED,
        Kind.BASELINE,
        Kind.RESULT,
    ]
    assert summary["polls"]["failed"] == {"timeout": 16}
    assert summary["events"] == {"device_restored": 1, "device_silent": 1}
