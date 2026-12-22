"""End to end over a pty: ``mcp39f read`` (a child) against ``tools/fake_meter.py``
(another child) playing the 60 s bench capture (docs/output-formats.md,
docs/hardware-testing.md "Offline checks").

``seq`` in steps of 1, one ``t`` per result, every result one of the captured
results in capture order (none missed), the rows in output order; a silence
through ``--control`` gives ``device_silent``, ``device_restored`` and a new
segment; a short burst of faults gives one event whose reasons are that fault.

Every byte the driver wrote is checked by the test itself (docs/protocol.md, "Write
policy"): the fake meter's ``--record`` file, or a pty the test answers and records
(``PtyMeter``), cut by ``run_requests`` (the probe; the run start's write of N and
its read-back when the chip held another N (ADR 0024 A1: without ``-s`` a run is at
N=0, the fake meter's image at the factory N=4); then frames A and B and the restart
guard's configuration reads, no other write); every poll on the wire is in the
summary. At N=0 a busy host may lose a result (a new segment): results are
consecutive within a segment.
"""

import json
import time
from fractions import Fraction

import pytest
from mcp39f_support import (
    A_REQUEST,
    B_REQUEST,
    CONFIGURATION_REQUEST,
    DATA_DIR,
    NS,
    SEVEN_REQUESTS,
    CliChild,
    FakeMeterProc,
    Plan,
    PtyMeter,
    Regs,
    accumulation_write,
    assert_sparse_sorted,
    by_seq,
    check_requests,
    device,
    events,
    expected_values,
    file_has,
    fixture_results,
    line_request,
    records,
    run_cli,
    run_requests,
    series_key,
    series_order,
    t_us,
    us_of,
    value_text,
    wait_for,
    whole_requests,
    write_config,
)

LOG = DATA_DIR / "poll-p20ms-60s.jsonl"


def _accounted(summary: dict, polls: list[bytes]) -> None:
    """Every poll on the wire is a reading in the summary; every frame B read is a row
    of a result or UNCHANGED, or a failed poll."""
    assert summary["polls"]["total"] == polls.count(A_REQUEST)
    results = summary["results"]
    frame_b_reads = results["changed"] + results["unchanged"] + summary["polls"]["frame_b_failed"]
    assert polls.count(B_REQUEST) == frame_b_reads


def _which(group: list[tuple[str, dict]], results) -> int | None:
    """The index of the captured result whose 12 values all match this group."""
    for k, (_, regs) in enumerate(results):
        exact = expected_values(regs)
        if all(
            abs(Fraction(value_text(line)) - exact[series_key(rec["series"])])
            <= abs(exact[series_key(rec["series"])]) * Fraction(6, 10**10)
            for line, rec in group
        ):
            return k
    return None


def test_read_against_the_fake_meter_gives_the_captured_results_in_order(tmp_path):
    """Without -s (N=0): one write of 0 right after the probe, its read-back, then every
    captured result in capture order (UNCHANGED rows every period in between)."""
    _, results = fixture_results()
    record = tmp_path / "rx.bin"
    with FakeMeterProc("--log", str(LOG), "--record", str(record)) as fake:
        config = write_config(tmp_path, device(port=fake.path))
        out = tmp_path / "run.ndjson"
        done = run_cli(
            "read", "--config", str(config), "--seconds", "3", "-o", str(out), timeout=60
        )
        stderr = fake.end()
    assert done.returncode == 0, done.stderr
    assert stderr.splitlines()[-1].endswith("violations 0")
    stream = record.read_bytes()
    polls = run_requests(stream, written=0)
    assert whole_requests(stream).count(accumulation_write(0)) == 1
    assert stderr.splitlines()[-1] == (
        f"received {len(stream)} bytes, answered {len(polls) + 5}, violations 0"
    )
    lines = out.read_text().splitlines()
    recs = records(lines)
    assert recs[0]["record"] == "run" and recs[-1]["record"] == "summary"
    assert recs[0]["meter"]["accumulation_n"] == 0
    assert recs[-1]["end_reason"] == "seconds"
    assert_sparse_sorted(recs[-1])
    assert [(e["n_found"], e["n_set"]) for e in events(recs, "accumulation_n_set")] == [(4, 0)]
    stamps = [t_us(x) for x in lines]
    assert stamps == sorted(stamps)
    rows = [(x, r) for x, r in zip(lines, recs) if r["record"] == "measurement"]
    seqs = by_seq(recs)
    assert sorted(seqs) == list(range(len(seqs))) and len(seqs) >= 5
    previous = segment = None
    changed = 0
    for seq in sorted(seqs):
        group = [(x, r) for x, r in rows if r["seq"] == seq]
        assert [r["series"] for _, r in group] == series_order()
        assert len({t_us(x) for x, _ in group}) == 1  # one t per result
        flags = {tuple(r["flags"]) for _, r in group}
        assert flags in ({()}, {("UNCHANGED",)})
        index = _which(group, results)
        assert index is not None, f"seq {seq} is no captured result"
        new = int(flags == {()})
        changed += new
        if previous is not None:
            if group[0][1]["segment"] == segment:
                # none missed; an UNCHANGED row is the registers read again: the same result
                assert index == previous + new, (seq, previous, index)
            else:  # a new segment: a result may have been lost (ADR 0024's loss rule)
                assert index >= previous + new, (seq, previous, index)
        previous, segment = index, group[0][1]["segment"]
    s = recs[-1]
    assert changed >= 5 and s["results"]["changed"] == changed
    assert s["results"]["changed"] + s["results"]["unchanged"] == len(seqs)
    assert s["rows"] == 12 * len(seqs)
    _accounted(s, polls)


@pytest.mark.parametrize(("rows_per_s", "n"), [(3, 4), (12, 2)], ids=["s3-n4", "s12-n2"])
def test_read_with_s_against_the_fake_meter_sets_the_n_it_picks(tmp_path, rows_per_s, n):
    """-s 3 picks N=4, the fake meter's image N: no write; -s 12 picks N=2: one write of
    2 right after the probe, its read-back, the event (4, 2). Rows are 1/S s buckets
    (k/S s rounded up to the ns), each the mean of the captured results it holds."""
    _, results = fixture_results()
    record = tmp_path / "rx.bin"
    with FakeMeterProc("--log", str(LOG), "--record", str(record)) as fake:
        config = write_config(tmp_path, device(port=fake.path))
        out = tmp_path / "run.ndjson"
        done = run_cli(
            "read", "--config", str(config), "--seconds", "3", "-s", str(rows_per_s),
            "-o", str(out), timeout=60,
        )  # fmt: skip
        stderr = fake.end()
    assert done.returncode == 0, done.stderr
    stream = record.read_bytes()
    written = None if n == 4 else n
    polls = run_requests(stream, written=written)
    writes = [r for r in whole_requests(stream) if r not in SEVEN_REQUESTS]
    assert writes == ([] if written is None else [accumulation_write(n)])
    assert stderr.splitlines()[-1] == (
        f"received {len(stream)} bytes, answered {len(polls) + 3 + 2 * len(writes)}, violations 0"
    )
    lines = out.read_text().splitlines()
    recs = records(lines)
    assert recs[0]["meter"]["accumulation_n"] == n and recs[0]["rows_per_s"] == rows_per_s
    found = [(e["n_found"], e["n_set"]) for e in events(recs, "accumulation_n_set")]
    assert found == ([] if written is None else [(4, n)])
    s = recs[-1]
    assert s["events"].get("accumulation_n_set", 0) == len(found)
    assert s["end_reason"] == "seconds"
    rows = [(x, r) for x, r in zip(lines, recs) if r["record"] == "measurement"]
    voltage = [(x, r) for x, r in rows if r["quantity"] == "voltage"]
    assert len(voltage) >= 5
    assert sum(r["n"] for _, r in voltage) == s["results"]["changed"] + s["results"]["unchanged"]
    for line, _ in voltage:  # each row at a bucket start
        t = t_us(line)
        k = round(t * rows_per_s / 10**6)
        assert us_of(-(-k * NS // rows_per_s)) == t, t
    singles = 0
    for seq in sorted({r["seq"] for _, r in rows}):
        group = [(x, r) for x, r in rows if r["seq"] == seq]
        if {r["n"] for _, r in group} == {1} and len(group) == 12:
            singles += 1
            assert _which(group, results) is not None, f"seq {seq} is no captured result"
    assert singles >= 1
    _accounted(s, polls)


def test_legacy_read_against_the_fake_meter(tmp_path):
    _, results = fixture_results()
    currents = [r.current[0] for _, r in results]
    record = tmp_path / "rx.bin"
    with FakeMeterProc("--log", str(LOG), "--record", str(record)) as fake:
        config = write_config(tmp_path, device(port=fake.path))
        out = tmp_path / "run.txt"
        done = run_cli(
            "read", "--config", str(config), "--format", "legacy", "--channels", "m0.ch1",
            "--seconds", "2", "-o", str(out), timeout=60,
        )  # fmt: skip
        fake.end()
    assert done.returncode == 0, done.stderr
    polls = run_requests(record.read_bytes(), written=0)  # no -s: N=0 written first
    assert polls.count(A_REQUEST) >= 50
    # Legacy writes no summary record: the end report on stderr counts the polls.
    report = done.stderr.decode().splitlines()[-1]
    assert report.startswith(f"mcp39f: INFO: bench: end seconds: polls {polls.count(A_REQUEST)} (")
    lines = out.read_text().splitlines()
    assert len(lines) >= 3
    milliamps = [Fraction(x.split(" ; ")[1]) for x in lines]
    registers = [ma * 10 for ma in milliamps]  # 0.1 mA per LSB at current_a 0.0001
    assert all(r.denominator == 1 and int(r) in currents for r in registers)


def _wait_rows(out, n: int, timeout: float = 30) -> None:
    def enough() -> bool:
        return out.exists() and out.read_text().count('"record":"measurement"') >= n

    wait_for(enough, timeout, f"{n} rows")


@pytest.mark.parametrize("rows_per_s", [None, "3"], ids=["n0", "n4"])
def test_a_silence_through_control_gives_silent_restored_and_a_new_segment(tmp_path, rows_per_s):
    """N=0 without -s (after the start's write; a busy host may add segments, so they
    are pinned relative to the silence); N=4 through -s 3 (no write; exactly two
    segments; rows are 1/3 s buckets, and a bucket's events are written when it ends:
    the silence lasts six unanswered frame A requests, counted on the record)."""
    control = tmp_path / "control"
    record = tmp_path / "rx.bin"
    controlled = ("--log", str(LOG), "--control", str(control), "--record", str(record))
    extra = [] if rows_per_s is None else ["-s", rows_per_s]
    with FakeMeterProc(*controlled) as fake:
        config = write_config(tmp_path, device(port=fake.path))
        out = tmp_path / "run.ndjson"
        with CliChild("read", "--config", str(config), "-o", str(out), *extra) as child:
            _wait_rows(out, 24)
            control.write_text("silent")
            if rows_per_s is None:
                wait_for(file_has(out, '"event":"device_silent"'), 30, "device_silent")
                time.sleep(0.3)
            else:
                asked = record.read_bytes().count(A_REQUEST)

                def unanswered() -> bool:
                    return record.read_bytes().count(A_REQUEST) >= asked + 6

                wait_for(unanswered, 30, "six frame A requests into the silence")
            control.write_text("")
            wait_for(file_has(out, '"event":"device_restored"'), 30, "device_restored")
            before = out.read_text().count('"record":"measurement"')
            _wait_rows(out, before + 24)
            child.signal_group(2)
            assert child.wait(30) == 0, child.stderr
        fake.end()
    recs = records(out.read_text().splitlines())
    silent = events(recs, "device_silent")
    restored = events(recs, "device_restored")
    assert len(silent) == 1 and len(restored) == 1
    if rows_per_s is None:
        assert restored[0]["segment"] == silent[0]["segment"] + 1
    else:
        assert silent[0]["segment"] == 0 and restored[0]["segment"] == 1
    silent_ms = restored[0]["silent_ms"]
    assert silent_ms >= 280
    assert set(restored[0]["reasons"]) == {"timeout"}
    failed = restored[0]["polls_failed"]
    assert failed == restored[0]["reasons"]["timeout"] >= 3
    # Each failed poll waited its 100 ms reply timeout, one after the other.
    assert failed <= silent_ms // 100 + 1
    assert recs.index(silent[0]) < recs.index(restored[0])
    rows = [r for r in recs if r["record"] == "measurement"]
    after = [r for r in recs[recs.index(restored[0]) :] if r["record"] == "measurement"]
    before_rows = [r for r in recs[: recs.index(silent[0])] if r["record"] == "measurement"]
    assert after and before_rows
    assert min(r["seq"] for r in after) > max(r["seq"] for r in before_rows)  # seq goes on
    s = recs[-1]
    if rows_per_s is None:
        assert min(r["segment"] for r in after) == restored[0]["segment"]
        seqs = sorted(by_seq(recs))
        assert seqs == list(range(len(seqs)))  # seq goes on across segments
        assert s["results"]["segments"] == s["results"]["baselines"] >= 2
    else:
        assert {r["segment"] for r in after} == {1}
        assert [r["seq"] for r in rows] == sorted(r["seq"] for r in rows)
        assert s["results"]["segments"] == s["results"]["baselines"] == 2
    assert s["end_reason"] == "signal" and s["silences"] == 1
    assert s["events"]["device_silent"] == 1 and s["events"]["device_restored"] == 1
    assert set(s["polls"]["failed"]) == {"timeout"}
    _accounted(s, run_requests(record.read_bytes(), written=0 if rows_per_s is None else None))


@pytest.mark.parametrize(
    ("mode", "reason"), [("nak", "nak"), ("csfail", "checksum_failed"), ("garbage", "bad_reply")]
)
def test_a_burst_of_faults_through_control_is_reported_by_its_reason(tmp_path, mode, reason):
    control = tmp_path / "control"
    record = tmp_path / "rx.bin"
    controlled = ("--log", str(LOG), "--control", str(control), "--record", str(record))
    with FakeMeterProc(*controlled) as fake:
        config = write_config(tmp_path, device(port=fake.path))
        out = tmp_path / "run.ndjson"
        with CliChild("read", "--config", str(config), "-o", str(out)) as child:
            _wait_rows(out, 24)
            control.write_text(mode)
            wait_for(file_has(out, '"event":"device_silent"'), 30, "device_silent")
            control.write_text("")
            before = out.read_text().count('"record":"measurement"')
            _wait_rows(out, before + 36)
            child.signal_group(15)
            assert child.wait(30) == 0, child.stderr
        fake.end()
    recs = records(out.read_text().splitlines())
    reported = [e for e in events(recs) if e["event"] in ("polls_failed", "device_restored")]
    assert reported, "the faults were never reported"
    for e in reported:
        assert set(e["reasons"]) == {reason}
        assert e["polls_failed"] == e["reasons"][reason] >= 1
    s = recs[-1]
    assert set(s["polls"]["failed"]) == {reason}
    assert sum(e["polls_failed"] for e in reported) == s["polls"]["failed"][reason]
    seqs = sorted(by_seq(recs))
    assert seqs == list(range(len(seqs)))
    assert json.loads(out.read_text().splitlines()[-1])["end_reason"] == "signal"
    _accounted(s, run_requests(record.read_bytes(), written=0))  # no -s: N=0 written first


# --------------------------------------------------------------- a pty the test answers itself

FAULTS_A = {5: "silent", 7: "nak", 9: "csfail", 11: "garbage", 13: "short", 15: "stray"}
FAULTS_B = {0: "nak", 1: "silent", 2: "garbage", 3: "stray"}


@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_child_writes_only_whole_allowed_requests_through_faults(tmp_path, command):
    """The write allowlist end to end: ``python -m mcp39f`` against a pty the test
    answers and records itself, faults on frames A and B on the way (a reply followed by
    a stray byte is no fault: that byte is flushed before the next request). No -s: N=0, the chip
    at 4: the one write of 0 right after the probe (ADR 0024 A1)."""
    plan = Plan(results=lambda k: Regs().nth(k // 6), a=dict(FAULTS_A), b=dict(FAULTS_B))
    with PtyMeter(plan=plan) as meter:
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "out.file"
        done = run_cli(
            command, "--config", str(config), "--seconds", "1.5", "-o", str(out), timeout=60
        )
    assert done.returncode == 0, done.stderr
    assert meter.n_a > 16 and meter.n_b > 4  # every fault was reached
    assert [r.kind for r in meter.requests if r.kind not in ("id", "read")] == ["write"]
    assert meter.writes() == [b"\x00\x00"]
    polls = run_requests(bytes(meter.received), written=0)
    if command == "capture":
        lines = [json.loads(x) for x in out.read_text().splitlines()]
        # The probe's configuration read, the write of 0 and its read-back (ADR 0024 A1),
        # then one line per request of the polls.
        assert [line_request(r) for r in lines] == [
            CONFIGURATION_REQUEST,
            accumulation_write(0),
            CONFIGURATION_REQUEST,
            *polls,
        ]
        return
    s = records(out.read_text().splitlines())[-1]
    _accounted(s, polls)
    assert s["polls"]["failed"] == {"bad_reply": 3, "checksum_failed": 1, "nak": 2, "timeout": 2}
    assert s["polls"]["frame_b_failed"] == 3


def test_a_check_child_writes_the_probe_the_calibration_reads_then_a_and_b(tmp_path):
    with PtyMeter() as meter:
        config = write_config(tmp_path, device(port=meter.path))
        done = run_cli("check", "--config", str(config), timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode().splitlines()[-1] == "check: ok"
    check_requests(bytes(meter.received))
