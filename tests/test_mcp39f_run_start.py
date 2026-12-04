"""ADR 0024 A1 at a run's start: ``-s`` picks N, ``read`` and ``capture`` set it.

N is not exposed: a run's ``-s S`` (1..50 for every run) picks the largest N of 0..4
whose result rate covers S, ``50 // 2^N >= S`` (1-3 -> 4, 4-6 -> 3, 7-12 -> 2, 13-25
-> 1, 26-50 -> 0); without ``-s`` the run is at N=0. ``read`` and ``capture`` probe
the chip, then write the run's N only when the chip holds another one of 0..4: one
write, a lone ACK, the configuration read again showing it; anything else and the
run does not start (exit 1, no output file, the port released, nothing more on the
wire); a chip N outside 0..4 is never written. The run's detection runs at the N in
force, whose guard then finds it (no write after the start's). ``replay`` takes N
from the capture's head whatever its ``-s``; an averaging bucket without a value
gives no row. Every byte on the wire is cut by the test's own recorder
(``PtyMeter``, ``run_requests``), never by the driver's. The N=0 bench capture
(data/README.md) replays to its independent decode.
"""

import dataclasses
import json
from decimal import Decimal, getcontext
from fractions import Fraction

import pytest
from mcp39f import cli
from mcp39f.averaging import ROWS_PER_S_MAX, check_rows_per_s
from mcp39f.device import models
from mcp39f.device.models import DEFAULT_ACCUMULATION_N, Meter, accumulation_n_for
from mcp39f.errors import UsageError
from mcp39f.transport import SerialPort
from mcp39f_support import (
    A_REQUEST,
    B_REQUEST,
    CONFIGURATION_REQUEST,
    DATA_DIR,
    FRAME_A,
    MS,
    N_FOR_ROWS_PER_S,
    N_WITHOUT_S,
    NS,
    PROBE_REQUESTS,
    Cap,
    Plan,
    PtyMeter,
    Regs,
    accumulation_write,
    assert_sparse_sorted,
    assert_value,
    configuration_reply,
    device,
    events,
    expected_values,
    fixture_results,
    kinds,
    line_request,
    make_image,
    measurements,
    records,
    run_requests,
    series_key,
    series_order,
    t_us,
    us_of,
    value_text,
    whole_requests,
    write_config,
)

HINT_LOST = "unplugged? Replug the board's USB cable and start a new run"
READ_S_HELP = (
    "average on a 1/N s epoch grid, N in 1..50; it also sets the chip's accumulation "
    "interval (docs/configuration.md)"
)
CAPTURE_S_HELP = (
    "the rows per second the run is for, N in 1..50: it sets the chip's accumulation "
    "interval as read does"
)


def changing(every: int = 8):
    return lambda k: Regs().nth(k // every)


def s_args(rows_per_s: str | None) -> list[str]:
    return [] if rows_per_s is None else ["-s", rows_per_s]


def n_of(rows_per_s: str | None) -> int:
    return N_WITHOUT_S if rows_per_s is None else N_FOR_ROWS_PER_S[int(rows_per_s)]


def last_err(capsys) -> str:
    return capsys.readouterr().err.splitlines()[-1]


# --------------------------------------------------------------------------- the mapping

# ADR 0024 A1, literally: (the -s values, the N they pick).
RANGES = [
    (range(1, 4), 4),
    (range(4, 7), 3),
    (range(7, 13), 2),
    (range(13, 26), 1),
    (range(26, 51), 0),
]


@pytest.mark.parametrize("rows_per_s", range(1, 51))
def test_s_picks_the_largest_n_whose_result_rate_covers_it(rows_per_s):
    (expected,) = [n for values, n in RANGES if rows_per_s in values]
    # The rule as stated, 50 // 2^N >= S, gives the same N (the table is not a typo).
    assert expected == max(n for n in range(5) if 50 // 2**n >= rows_per_s)
    assert N_FOR_ROWS_PER_S[rows_per_s] == expected
    picked = accumulation_n_for(rows_per_s)
    assert type(picked) is int and picked == expected


@pytest.mark.parametrize(
    ("rows_per_s", "n"),
    [(1, 4), (3, 4), (4, 3), (6, 3), (7, 2), (12, 2), (13, 1), (25, 1), (26, 0), (50, 0)],
)
def test_each_boundary_of_the_mapping(rows_per_s, n):
    assert accumulation_n_for(rows_per_s) == n


def test_without_s_the_run_is_at_n_0():
    assert accumulation_n_for(None) == 0
    assert DEFAULT_ACCUMULATION_N == 0


@pytest.mark.parametrize("rows_per_s", [51, 52, 100, 10**6])
def test_no_n_gives_more_than_50_rows_per_second(rows_per_s):
    with pytest.raises(ValueError):
        accumulation_n_for(rows_per_s)


def test_the_n_4_only_constant_is_gone():
    assert not hasattr(models, "VALIDATED_ACCUMULATION_N")


def test_a_meters_write_is_its_last_field_and_none_by_default():
    fields = dataclasses.fields(Meter)
    assert fields[-1].name == "write" and fields[-1].default is None
    meter = Meter("MCP39F511N", 0x03, 0xFB20, 4, 0x1B000000, 0x10000000, 0x00F0)
    assert meter.write is None


# --------------------------------------------------------------------------- the -s bound


def test_rows_per_s_max_is_50():
    assert ROWS_PER_S_MAX == 50


@pytest.mark.parametrize("rows_per_s", range(1, 51))
def test_check_rows_per_s_accepts_1_to_50(rows_per_s):
    check_rows_per_s(rows_per_s)


@pytest.mark.parametrize("rows_per_s", [0, -1, -50, 51, 52, 100])
def test_check_rows_per_s_refuses_the_rest(rows_per_s):
    with pytest.raises(UsageError) as info:
        check_rows_per_s(rows_per_s)
    assert type(info.value) is UsageError
    assert str(info.value) == f"-s must be 1..50 rows per second, not {rows_per_s}"


@pytest.mark.parametrize("value", ["0", "-1", "51", "100"])
@pytest.mark.parametrize("command", ["read", "capture"])
def test_s_outside_1_to_50_is_refused_before_a_byte_or_a_file(tmp_path, capsys, command, value):
    with PtyMeter() as meter:
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "out.file"
        argv = [command, "--config", str(config), "--seconds", "1", "-o", str(out)]
        assert cli.main([*argv, f"--rows-per-s={value}"]) == 2
        SerialPort(meter.path).close()  # never taken
    assert last_err(capsys) == f"mcp39f: error: -s must be 1..50 rows per second, not {value}"
    assert not out.exists()
    assert bytes(meter.received) == b""


@pytest.mark.parametrize("value", ["0", "51"])  # each bound
@pytest.mark.parametrize("command", ["read", "capture"])
def test_s_is_checked_before_the_port_opens(tmp_path, capsys, command, value):
    """A missing port would be not_found, exit 1: the -s refusal (exit 2) comes first,
    below the range as above it."""
    config = write_config(tmp_path, device(port=str(tmp_path / "ttyACM9")))
    out = tmp_path / "out.file"
    argv = [command, "--config", str(config), "--seconds", "1", "-o", str(out), "-s", value]
    assert cli.main(argv) == 2
    assert last_err(capsys) == f"mcp39f: error: -s must be 1..50 rows per second, not {value}"
    assert not out.exists()


@pytest.mark.parametrize("value", ["", "x", "1.5"])
@pytest.mark.parametrize("command", ["read", "capture"])
def test_s_must_be_an_integer(tmp_path, capsys, command, value):
    with PtyMeter() as meter:
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "out.file"
        argv = [command, "--config", str(config), "--seconds", "1", "-o", str(out)]
        with pytest.raises(SystemExit) as info:
            cli.main([*argv, f"--rows-per-s={value}"])
    assert info.value.code == 2
    assert f"argument -s/--rows-per-s: invalid int value: '{value}'" in last_err(capsys)
    assert not out.exists() and bytes(meter.received) == b""


@pytest.mark.parametrize(("command", "text"), [("read", READ_S_HELP), ("capture", CAPTURE_S_HELP)])
def test_the_help_of_s(capsys, command, text):
    with pytest.raises(SystemExit) as info:
        cli.main([command, "--help"])
    assert info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert f"--rows-per-s N {text}" in help_text


# --------------------------------------------------------------------------- read and capture set N

# (the chip's N, -s, the N the run sets): from the factory N=4 to each N; a chip already
# at the N its -s picks (no write); a chip at another N set back to 4 and to 0.
READ_CASES = [
    (4, None, 0),
    (4, "50", 0),
    (4, "25", 1),
    (4, "12", 2),
    (4, "6", 3),
    (4, "3", 4),
    (0, None, 0),
    (1, "13", 1),
    (2, "7", 2),
    (3, "4", 3),
    (0, "1", 4),
    (3, "26", 0),
]


def _id(case) -> str:
    chip_n, rows_per_s, n = case
    return f"chip{chip_n}-s{rows_per_s or 'none'}-n{n}"


def _assert_settled(meter: PtyMeter, found: int, n: int) -> None:
    """ADR 0024 A1, the settle after the start's write: until the write's return plus
    2^found cycles (50.000 Hz: 20 ms each) plus two polls of the run's grid (10 ms at
    N=0, 20 ms at N=1..4), no frame A gives a frame B or the guard's N read. Seen from
    the pty: a frame A received before the ACK left plus that much was sent before the
    deadline, so it is never followed by frame B or a configuration read."""
    settle = 2**found * 20 * MS + 2 * (10 if n == 0 else 20) * MS
    (write,) = [r for r in meter.requests if r.kind == "write"]
    asked = meter.requests[write.index + 2 :]  # after the read-back
    early = [r.index for r in asked if r.raw == A_REQUEST and r.t_recv < write.t_reply + settle]
    assert early, "no frame A inside the settle: the test proves nothing"
    for k in early:
        following = meter.requests[k + 1] if k + 1 < len(meter.requests) else None
        assert following is None or following.raw == A_REQUEST, (k, following.raw.hex())


@pytest.mark.parametrize(("chip_n", "rows_per_s", "n"), READ_CASES, ids=map(_id, READ_CASES))
def test_read_sets_the_n_its_s_picks_once_at_the_start(tmp_path, chip_n, rows_per_s, n):
    assert n == n_of(rows_per_s)
    image = make_image(accumulation_n=chip_n)
    with PtyMeter(image, plan=Plan(results=changing())) as meter:
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "run.ndjson"
        argv = ["read", "--config", str(config), "--seconds", "0.6", "-o", str(out)]
        assert cli.main([*argv, *s_args(rows_per_s)]) == 0
    wrote = chip_n != n
    polls = run_requests(bytes(meter.received), written=n if wrote else None)
    assert meter.writes() == ([bytes([n, 0])] if wrote else [])
    assert meter.accumulation_n() == n  # left as set after the run
    if wrote:  # the settle, seen from the pty: _assert_settled
        _assert_settled(meter, chip_n, n)
    recs = records(out.read_text().splitlines())
    run, s = recs[0], recs[-1]
    assert run["record"] == "run" and s["record"] == "summary"
    assert run["meter"]["accumulation_n"] == n  # the N in force, not the one the probe read
    assert run["rows_per_s"] == (None if rows_per_s is None else int(rows_per_s))
    assert s["polls"]["total"] == polls.count(A_REQUEST) == meter.n_a - 1
    found = events(recs, "accumulation_n_set")
    if not wrote:
        assert found == [] and "accumulation_n_set" not in s["events"]
        return
    (event,) = found
    assert (event["n_found"], event["n_set"], event["segment"]) == (chip_n, n, 0)
    assert s["events"]["accumulation_n_set"] == 1
    # Carried by the run's first reading: the first event; without -s the first line
    # after the run record, with -s after the first bucket's rows at most.
    before = recs[1 : recs.index(event)]
    assert all(r["record"] == "measurement" for r in before)
    assert len({r["t"] for r in before}) <= (0 if rows_per_s is None else 1)


# (the chip's N, -s, the run's N): the factory N=4 set to each N below 4 by the start's
# write; a chip already at the run's N (no write).
STEADY_CASES = [(4, None, 0), (4, "25", 1), (4, "12", 2), (4, "6", 3), (0, None, 0)]


@pytest.mark.parametrize(("chip_n", "rows_per_s", "n"), STEADY_CASES, ids=map(_id, STEADY_CASES))
def test_a_steady_read_runs_its_detection_at_the_n_in_force(tmp_path, chip_n, rows_per_s, n):
    """ADR 0024 A1: the run's detection follows the N in force (the one the start wrote,
    or the chip's own when it held the run's N), not the N the probe read. A steady
    input gives only UNCHANGED readings, after the settle when the start wrote, each
    preceded by the guard's read of N (right after its frame A, right before its frame
    B), and every such read finds the run's N, so nothing is written after the start. A
    detection left at the probe's N=4 would read N at its first UNCHANGED deadline
    (about 720 ms into the run), find another N and write 4 (or 0 for a detection at
    N=0 when the chip holds 4: the -s 1 case of the test above)."""
    assert n == n_of(rows_per_s)
    with PtyMeter(make_image(accumulation_n=chip_n)) as meter:  # the registers never change
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "run.ndjson"
        argv = ["read", "--config", str(config), "--seconds", "1.5", "-o", str(out)]
        assert cli.main([*argv, *s_args(rows_per_s)]) == 0
    wrote = chip_n != n
    assert meter.writes() == ([bytes([n, 0])] if wrote else [])  # the start's write alone
    assert meter.accumulation_n() == n
    if wrote:  # no UNCHANGED reading (nor its N read) inside the settle either
        _assert_settled(meter, chip_n, n)
    polls = run_requests(bytes(meter.received), written=n if wrote else None)
    guard = [k for k, request in enumerate(polls) if request == CONFIGURATION_REQUEST]
    assert guard and len(guard) == polls.count(B_REQUEST)
    for k in guard:  # frame A, the N read, frame B: one UNCHANGED reading each
        assert polls[k - 1] == A_REQUEST and polls[k + 1 : k + 2] == [B_REQUEST], k
    after_start = meter.requests[5 if wrote else 3 :]
    found = [r.reply for r in after_start if r.raw == CONFIGURATION_REQUEST]
    assert found == [configuration_reply(n)] * len(guard)  # the run's N each time
    recs = records(out.read_text().splitlines())
    assert recs[0]["meter"]["accumulation_n"] == n
    s = recs[-1]
    assert s["polls"]["failed"] == {} and s["polls"]["total"] == polls.count(A_REQUEST)
    assert s["results"]["changed"] == 0 and s["results"]["unchanged"] == len(guard)
    rows = measurements(recs)
    assert rows and {tuple(r["flags"]) for r in rows} == {("UNCHANGED",)}


CAPTURE_CASES = [(4, None, 0), (4, "3", 4), (2, "12", 2), (1, "50", 0)]


@pytest.mark.parametrize(("chip_n", "rows_per_s", "n"), CAPTURE_CASES, ids=map(_id, CAPTURE_CASES))
def test_capture_sets_the_n_its_s_picks_and_logs_the_write_in_its_head(
    tmp_path, chip_n, rows_per_s, n
):
    """ADR 0024 "Captures" and A1: the head is the probe's configuration read, then the
    write and its read-back when the start wrote; then the polls, one line per request."""
    words = {"system_configuration": 0x1B000005, "event_configuration": 0x10000420}
    image = make_image(accumulation_n=chip_n, **words)
    with PtyMeter(image, plan=Plan(results=changing())) as meter:
        config = write_config(tmp_path, device(port=meter.path))
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "0.6", "-o", str(capture)]
        assert cli.main([*argv, *s_args(rows_per_s)]) == 0
    wrote = chip_n != n
    polls = run_requests(bytes(meter.received), written=n if wrote else None)
    assert meter.writes() == ([bytes([n, 0])] if wrote else [])
    recs = [json.loads(x) for x in capture.read_text().splitlines()]
    head = [CONFIGURATION_REQUEST]
    if wrote:
        head += [accumulation_write(n), CONFIGURATION_REQUEST]
    assert [line_request(r) for r in recs] == head + polls
    # Every logged reply is what the meter answered, in wire order (not the 5A, not the
    # probe's frame A).
    logged = [r for k, r in enumerate(meter.requests) if k not in (0, 2)]
    assert [r["reply"] for r in recs] == [r.reply.hex() for r in logged]
    assert recs[0]["reply"] == configuration_reply(chip_n, **words).hex()
    if wrote:
        write, back = recs[1], recs[2]
        assert list(write) == ["addr", "count", "write", "t_send", "t_done", "reply"]
        assert (write["addr"], write["count"], write["write"], write["reply"]) == (
            0x00A8,
            2,
            bytes([n, 0]).hex(),
            "06",
        )
        assert back["reply"] == configuration_reply(n, **words).hex()
    assert all("write" not in r for r in recs[len(head) :])
    for a, b in zip(recs, recs[1:]):
        assert a["t_send"] < a["t_done"] <= b["t_send"]
    out = tmp_path / "replayed.ndjson"
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 0
    replayed = records(out.read_text().splitlines())
    s = replayed[-1]
    assert s["polls"]["total"] == sum(1 for r in recs if (r["addr"], r["count"]) == FRAME_A)
    assert s["polls"]["failed"] == {}
    carried = events(replayed, "accumulation_n_set")
    found = [(e["n_found"], e["n_set"], e["segment"]) for e in carried]
    assert found == ([(chip_n, n, 0)] if wrote else [])
    if wrote:  # the first reading carries it: the first line after the run record
        assert kinds(replayed)[1] == "event:accumulation_n_set"


def test_a_capture_at_the_default_n_replays_to_the_results_served(tmp_path):
    """Without -s, N=0: the head holds the write of 0 and its read-back; the replay
    takes N=0 and the write from it (the event at the first reading, no row before the
    first frame A sent one N=4 period plus two 10 ms polls after the write's return);
    every result it gives is one the meter served, in order (a result may be lost only
    where a new segment starts)."""
    served = [Regs().nth(k) for k in range(40)]
    with PtyMeter(plan=Plan(results=lambda k: served[min(k // 8, 39)])) as meter:
        config = write_config(tmp_path, device(port=meter.path))
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "1.2", "-o", str(capture)]
        assert cli.main(argv) == 0
    polls = run_requests(bytes(meter.received), written=0)
    recs = [json.loads(x) for x in capture.read_text().splitlines()]
    assert [line_request(r) for r in recs] == [
        CONFIGURATION_REQUEST,
        accumulation_write(0),
        CONFIGURATION_REQUEST,
        *polls,
    ]
    ack = recs[1]["t_done"]
    a_lines = [r for r in recs if (r["addr"], r["count"]) == FRAME_A]
    # The settle (50.000 Hz: 16 cycles of the N=4 the chip held, 320 ms, plus two polls
    # of the 10 ms grid) ends at the first frame A sent at or after ack + 340 ms; that
    # one takes the comparison bytes: every row comes from a later poll.
    settle_end = next(r["t_done"] for r in a_lines if r["t_send"] >= ack + 340 * MS)
    # The live capture settled too: no frame B nor N read after a frame A sent before.
    for k, r in enumerate(recs[3:], 3):
        if (r["addr"], r["count"]) != FRAME_A and r["t_send"] < settle_end:
            raise AssertionError(f"line {k + 1} ({r['addr']:#06x}) inside the settle")
    assert any(r["t_send"] < ack + 340 * MS for r in a_lines)  # polls inside it, checked
    out = tmp_path / "replayed.ndjson"
    argv = ["replay", str(capture), "--config", str(config), "--start", "100", "-o", str(out)]
    assert cli.main(argv) == 0
    lines = out.read_text().splitlines()
    replayed = records(lines)
    assert kinds(replayed)[1] == "event:accumulation_n_set"
    assert (replayed[1]["n_found"], replayed[1]["n_set"]) == (4, 0)
    rows = [(x, r) for x, r in zip(lines, replayed) if r["record"] == "measurement"]
    assert rows
    after_settle = us_of(100 * NS + settle_end - a_lines[0]["t_done"])
    assert all(t_us(x) > after_settle for x, _ in rows)
    index = segment = None
    for seq in sorted({r["seq"] for _, r in rows}):
        group = [(x, r) for x, r in rows if r["seq"] == seq]
        assert [r["series"] for _, r in group] == series_order()
        flags = {tuple(r["flags"]) for _, r in group}
        assert flags in ({()}, {("UNCHANGED",)}), (seq, flags)
        first_line, first_rec = group[0]
        k = round(Fraction(value_text(first_line)) * 10) - Regs().voltage  # served[k]
        if first_rec["segment"] != segment:  # a new segment: a result may have been lost
            # ... but a new result is never one given before (an UNCHANGED row may repeat
            # the last one: the baseline's registers).
            new = int(flags == {()})
            assert index is None or k >= index + new, (seq, k, index)
            index = k
        elif flags == {("UNCHANGED",)}:
            assert k == index, (seq, k, index)  # the registers read again
        else:
            index += 1
            assert k == index, (seq, k, index)  # the next result served: none missed
        segment = first_rec["segment"]
        for line, rec in group:
            assert_value(value_text(line), expected_values(served[k])[series_key(rec["series"])])
    assert replayed[-1]["polls"]["failed"] == {}


# --------------------------------------------------------------------------- failed starts

WRITE_REPLIES = [
    ("nak", "15 (nak)"),
    ("csfail", "51 (checksum_failed)"),
    ("garbage", "ff (bad_reply)"),
    ("silent", "no answer"),
]
READ_BACK_FAULTS = [
    ("silent", "timeout"),
    ("nak", "nak"),
    ("csfail", "checksum_failed"),
    ("short", "bad_reply"),
]


def _failed_start(tmp_path, capsys, command, plan, rows_per_s=None, chip_n=4):
    with PtyMeter(make_image(accumulation_n=chip_n), plan=plan) as meter:
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "out.file"
        argv = [command, "--config", str(config), "--seconds", "1", "-o", str(out)]
        assert cli.main([*argv, *s_args(rows_per_s)]) == 1
        if not meter.unplugged:  # an unplugged pty is gone with its path
            SerialPort(meter.path).close()  # released
    assert not out.exists()
    return meter, last_err(capsys)


@pytest.mark.parametrize(("mode", "answer"), WRITE_REPLIES)
@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_write_not_answered_by_a_lone_ack_stops_the_run(tmp_path, capsys, command, mode, answer):
    meter, err = _failed_start(tmp_path, capsys, command, Plan(w={0: mode}))
    assert err == (
        f"mcp39f: error: {meter.path}: the write of the accumulation interval parameter 0 got "
        f"{answer} instead of a lone ACK (06)"
    )
    # The one write, then nothing: no read-back, no poll; the chip kept its N.
    assert whole_requests(bytes(meter.received)) == [*PROBE_REQUESTS, accumulation_write(0)]
    assert meter.accumulation_n() == 4


@pytest.mark.parametrize(("mode", "fault"), READ_BACK_FAULTS)
@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_failed_read_back_stops_the_run(tmp_path, capsys, command, mode, fault):
    meter, err = _failed_start(tmp_path, capsys, command, Plan(conf={1: mode}))
    assert err == (
        f"mcp39f: error: {meter.path}: no valid answer to the read of 10 bytes at 0x00a0 ({fault})"
    )
    assert whole_requests(bytes(meter.received)) == [
        *PROBE_REQUESTS,
        accumulation_write(0),
        CONFIGURATION_REQUEST,
    ]


@pytest.mark.parametrize(
    ("plan", "held"),
    [(Plan(w={0: "ignored"}), 4), (Plan(conf_n={1: 2}), 2), (Plan(conf_n={1: 0x0100}), 256)],
    ids=["the-old-n", "a-third-n", "a-high-byte"],
)
@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_read_back_showing_another_n_stops_the_run(tmp_path, capsys, command, plan, held):
    meter, err = _failed_start(tmp_path, capsys, command, plan)
    assert err == (
        f"mcp39f: error: {meter.path}: after the write of the accumulation interval parameter "
        f"0, the chip holds {held}"
    )
    assert whole_requests(bytes(meter.received)) == [
        *PROBE_REQUESTS,
        accumulation_write(0),
        CONFIGURATION_REQUEST,
    ]


@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_failed_start_names_the_n_its_s_picks(tmp_path, capsys, command):
    """-s 6 picks N=3: the refusals name the write of 3."""
    meter, err = _failed_start(tmp_path, capsys, command, Plan(w={0: "nak"}), rows_per_s="6")
    assert err == (
        f"mcp39f: error: {meter.path}: the write of the accumulation interval parameter 3 got "
        "15 (nak) instead of a lone ACK (06)"
    )
    assert whole_requests(bytes(meter.received)) == [*PROBE_REQUESTS, accumulation_write(3)]
    meter, err = _failed_start(tmp_path, capsys, command, Plan(w={0: "ignored"}), rows_per_s="6")
    assert err == (
        f"mcp39f: error: {meter.path}: after the write of the accumulation interval parameter "
        "3, the chip holds 4"
    )


@pytest.mark.parametrize("chip_n", [5, 255, 0xFFFF])
@pytest.mark.parametrize("rows_per_s", [None, "3"])
@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_chip_n_outside_0_to_4_is_never_written(tmp_path, capsys, command, rows_per_s, chip_n):
    meter, err = _failed_start(tmp_path, capsys, command, Plan(), rows_per_s, chip_n=chip_n)
    assert err == (
        f"mcp39f: error: {meter.path}: the chip's accumulation interval parameter is {chip_n}: "
        "not 0..4, the values validated, so the driver does not change it (cut the board's "
        "mains to reload the value of its flash)"
    )
    assert whole_requests(bytes(meter.received)) == PROBE_REQUESTS  # no write byte
    assert meter.accumulation_n() == chip_n


@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_port_lost_during_the_write_stops_the_run(tmp_path, capsys, command):
    meter, err = _failed_start(tmp_path, capsys, command, Plan(w={0: "unplug"}))
    assert err.startswith(f"mcp39f: error: {meter.path}: request failed: ")
    assert err.endswith(f" ({HINT_LOST})")
    assert whole_requests(bytes(meter.received)) == [*PROBE_REQUESTS, accumulation_write(0)]


@pytest.mark.parametrize("sent", [False, True], ids=["before-the-frame", "after-the-frame"])
@pytest.mark.parametrize("command", ["read", "capture"])
def test_a_keyboard_interrupt_during_the_write_propagates_and_frees_the_port(
    tmp_path, monkeypatch, command, sent
):
    error = KeyboardInterrupt()
    real = SerialPort.write_accumulation_n

    def interrupted(self, n):
        if sent:
            real(self, n)
        raise error

    with PtyMeter() as meter:
        config = write_config(tmp_path, device(port=meter.path))
        out = tmp_path / "out.file"
        monkeypatch.setattr(SerialPort, "write_accumulation_n", interrupted)
        with pytest.raises(KeyboardInterrupt) as info:
            cli.main([command, "--config", str(config), "--seconds", "5", "-o", str(out)])
        monkeypatch.setattr(SerialPort, "write_accumulation_n", real)
        assert info.value is error
        SerialPort(meter.path).close()  # released
    assert not out.exists()
    expected = [*PROBE_REQUESTS, accumulation_write(0)] if sent else PROBE_REQUESTS
    assert whole_requests(bytes(meter.received)) == expected


# --------------------------------------------------------------------------- replay: N and -s

T0 = 7_000 * NS
S0 = 1_794_839_268 * NS  # a whole second: the -s 50 bucket edges fall on S0 + k x 20 ms
START = "1794839268"
R1, R2 = Regs().nth(1), Regs().nth(2)


def _n0_capture(head: bool) -> Cap:
    """Frame A at +0, +10, +21, +31, ... +101 ms (rtt 0): the baseline, a result at
    +21 ms, the same registers until a second result at +81 ms. At N=0 (50.000 Hz: a
    20 ms period, 10 ms polls) the first deadline after +21 ms is +61 ms: the guard's
    configuration read then frame B, an UNCHANGED reading; at N=4 no deadline before
    +381 ms (the lines at +61 ms go unread)."""
    cap = Cap(rtt=0)
    if head:
        cap.conf(T0 - 5 * MS, 0)
    cap.a(T0, Regs()).a(T0 + 10 * MS, Regs())
    cap.ab(T0 + 21 * MS, R1, b_after=1 * MS)
    for off in (31, 41, 51):
        cap.a(T0 + off * MS, R1)
    cap.a(T0 + 61 * MS, R1).conf(T0 + 62 * MS, 0).b(T0 + 63 * MS, R1)
    cap.a(T0 + 71 * MS, R1)
    cap.ab(T0 + 81 * MS, R2, b_after=1 * MS)
    cap.a(T0 + 91 * MS, R2).a(T0 + 101 * MS, R2)
    return cap


def _replayed(tmp_path, cap: Cap, *extra: str) -> tuple[list[str], list[dict]]:
    capture = cap.write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    argv = ["replay", str(capture), "--config", str(config), "--start", START, "-o", str(out)]
    assert cli.main([*argv, *extra]) == 0
    lines = out.read_text().splitlines()
    return lines, records(lines)


def _rows(lines: list[str], recs: list[dict]) -> list[tuple[int, int, tuple]]:
    """(t in us, n, flags) of each voltage row: one per bucket (or result)."""
    return [
        (t_us(x), r["n"], tuple(r["flags"]))
        for x, r in zip(lines, recs)
        if r["record"] == "measurement" and r["quantity"] == "voltage"
    ]


def test_a_bucket_without_a_value_gives_no_row_at_n_0_and_s_50(tmp_path):
    """-s 50 on a capture whose head says N=0: 20 ms buckets; the result at +21 ms
    (bucket 1), the UNCHANGED reading at +61 ms (bucket 3), the result at +81 ms
    (bucket 4): bucket 2 holds nothing and has no row."""
    lines, recs = _replayed(tmp_path, _n0_capture(head=True), "-s", "50")
    t0 = us_of(S0)
    assert _rows(lines, recs) == [
        (t0 + 20_000, 1, ()),
        (t0 + 60_000, 1, ("UNCHANGED",)),
        (t0 + 80_000, 1, ()),
    ]
    rows = measurements(recs)
    assert len(rows) == 36 and [r["series"] for r in rows[:12]] == series_order()
    s = recs[-1]
    assert s["results"] == {"changed": 2, "unchanged": 1, "baselines": 1, "segments": 1}
    assert s["rows"] == 36 and s["values"]["emitted"] == 36
    assert s["polls"] == {"total": 11, "valid": 11, "failed": {}, "frame_b_failed": 0}


@pytest.mark.parametrize(
    ("head", "rows_per_s", "expected"),
    [
        # N=0 from the head: the UNCHANGED reading at +61 ms is there whatever -s.
        (True, None, [(21_000, 1, ()), (61_000, 1, ("UNCHANGED",)), (81_000, 1, ())]),
        (True, "3", [(0, 3, ("UNCHANGED",))]),  # -s 3 would pick N=4 for a live run
        (True, "50", [(20_000, 1, ()), (60_000, 1, ("UNCHANGED",)), (80_000, 1, ())]),
        # No head: N=4 (a capture made before ADR 0024), whatever -s: no UNCHANGED.
        (False, None, [(21_000, 1, ()), (81_000, 1, ())]),
        (False, "50", [(20_000, 1, ()), (80_000, 1, ())]),  # -s 50 would pick N=0 live
    ],
    ids=["head", "head-s3", "head-s50", "no-head", "no-head-s50"],
)
def test_replay_takes_n_from_the_head_whatever_s(tmp_path, head, rows_per_s, expected):
    lines, recs = _replayed(tmp_path, _n0_capture(head), *s_args(rows_per_s))
    t0 = us_of(S0)
    assert _rows(lines, recs) == [(t0 + t, n, flags) for t, n, flags in expected]
    s = recs[-1]
    assert s["polls"]["failed"] == {} and s["results"]["unchanged"] == (1 if head else 0)


# --------------------------------------------------------------------------- the N=0 bench capture

N0_CAPTURE = "poll-n0-p10ms-15s.jsonl"


def test_the_n0_bench_capture_is_the_one_data_readme_describes():
    """data/README.md: the read-back of the 4 -> 0 write (N=0), then 1500 frames A and
    750 frames B of the 10 ms grid, every reply valid."""
    lines = [json.loads(x) for x in (DATA_DIR / N0_CAPTURE).read_text().splitlines()]
    assert len(lines) == 2251
    head = lines[0]
    words = {"system_configuration": 0x1B000000, "event_configuration": 0x10000000}
    assert (head["addr"], head["count"]) == (0x00A0, 10)
    assert head["reply"] == configuration_reply(0, **words).hex()
    reads = [(r["addr"], r["count"]) for r in lines[1:]]
    assert reads.count(FRAME_A) == 1500 and reads.count((0x0022, 12)) == 750
    assert all("write" not in r for r in lines)


def test_replay_of_the_n0_bench_capture_matches_an_independent_decode(tmp_path):
    """Every result of the N=0 capture (its head: a configuration read showing N=0) is a
    row at its first read's time from --start, valued as decoded by hand; nothing lost
    (the closest pair of frame A reads is 50 us under one period after the 3.73 ms wire
    time, data/README.md), no UNCHANGED reading (results at most 29.3 ms apart)."""
    first, results = fixture_results(N0_CAPTURE)
    assert len(results) == 750  # data/README.md, counted by an independent script
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    start = "1794839268.000007"
    argv = ["replay", str(DATA_DIR / N0_CAPTURE), "--config", str(config), "--start", start]
    assert cli.main([*argv, "-o", str(out)]) == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    rows = [(x, r) for x, r in zip(lines, recs) if r["record"] == "measurement"]
    assert len(rows) == 750 * 12
    start_ns = 1_794_839_268_000_007_000
    for k, (t_done, regs) in enumerate(results):
        group = rows[12 * k : 12 * k + 12]
        exact = expected_values(regs)
        assert [r["series"] for _, r in group] == series_order()
        for line, rec in group:
            assert rec["seq"] == k and rec["segment"] == 0 and rec["flags"] == []
            assert t_us(line) == us_of(start_ns + t_done - first)
            assert_value(value_text(line), exact[series_key(rec["series"])])
    assert t_us(lines[0]) == us_of(start_ns)
    assert kinds(recs)[0] == "run" and kinds(recs).count("summary") == 1
    assert_sparse_sorted(recs[-1])
    body = {k: recs[-1][k] for k in list(recs[-1])[4:]}
    assert body == {
        "end_reason": "eof",
        "polls": {"total": 1500, "valid": 1500, "failed": {}, "frame_b_failed": 0},
        "results": {"changed": 750, "unchanged": 0, "baselines": 1, "segments": 1},
        "values": {"emitted": 9000, "flagged": {}},
        "rows": 9000,
        "events": {},
        "queue": {"dropped_readings": 0},
        "silences": 0,
        "timing": {"shifted_segments": 0, "shifted_ns": 0},
    }


def _quadratic_mean(values: list[Fraction]) -> Fraction:
    getcontext().prec = 50
    mean = sum(v * v for v in values) / len(values)
    return Fraction((Decimal(mean.numerator) / Decimal(mean.denominator)).sqrt())


def test_the_n0_bench_capture_at_s_50_leaves_its_empty_buckets_without_a_row(tmp_path):
    """-s 50 on the N=0 capture from a whole second: bucket k holds the results whose
    time is in [k x 20 ms, (k + 1) x 20 ms); a bucket holds none, one or two of them
    (the line frequency drifts against the grid: data/README.md counts 715 buckets with
    a result, 34 empty ones between them, 35 with two); an empty bucket has no row."""
    first, results = fixture_results(N0_CAPTURE)
    start_ns = 1_794_839_268 * NS
    buckets: dict[int, list[Regs]] = {}
    for t_done, regs in results:
        buckets.setdefault((start_ns + t_done - first) // (20 * MS), []).append(regs)
    keys = sorted(buckets)
    assert len(keys) == 715 and keys[-1] - keys[0] + 1 - len(keys) == 34
    assert sum(1 for k in keys if len(buckets[k]) == 2) == 35
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    argv = ["replay", str(DATA_DIR / N0_CAPTURE), "--config", str(config), "--start", START]
    assert cli.main([*argv, "-s", "50", "-o", str(out)]) == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    voltage = [(x, r) for x, r in zip(lines, recs) if r.get("quantity") == "voltage"]
    assert [t_us(x) for x, _ in voltage] == [us_of(k * 20 * MS) for k in keys]
    assert [r["n"] for _, r in voltage] == [len(buckets[k]) for k in keys]
    for (line, _), k in zip(voltage, keys):
        values = [expected_values(regs)[(None, "voltage")] for regs in buckets[k]]
        assert_value(value_text(line), _quadratic_mean(values), rel=7e-10)
    assert len(measurements(recs)) == 715 * 12
    s = recs[-1]
    assert s["rows"] == 715 * 12 and s["values"]["emitted"] == 750 * 12
    assert s["results"]["changed"] == 750 and s["polls"]["failed"] == {}
