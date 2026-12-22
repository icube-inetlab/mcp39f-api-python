"""``-s N`` averaging (docs/output-formats.md "-s N").

Bucket k holds the values with t in [k/N, (k+1)/N) s of epoch time; its row has
t = k/N s (rounded up to the ns, printed truncated). Quadratic mean for voltage
and current, arithmetic for the others; ``n``; ``seq`` and ``segment`` of the
first value; ``flags`` the union, sorted; no row for a bucket without values;
a segment break closes the bucket (a second row with the same t); a bucket's
rows before the events raised in it. N is 1..50 (ADR 0024 A1: one result per line
cycle at most, N=0 on 50 Hz mains).
"""

import json
from decimal import Decimal, getcontext
from fractions import Fraction

import pytest
from mcp39f import cli
from mcp39f.errors import UsageError
from mcp39f.measure import select
from mcp39f.pipeline import Pipeline
from mcp39f_support import (
    MS,
    NS,
    POLL_NS,
    Cap,
    Regs,
    assert_value,
    device,
    expected_values,
    kinds,
    measurements,
    model_device,
    records,
    run_replay,
    series_key,
    series_order,
    t_us,
    us_of,
    value_text,
    write_config,
)

S0 = 1_794_839_268 * NS  # replay start on a whole second: bucket edges at S0 + k/N s
T0 = 4_000 * NS
R0 = Regs()
RA = Regs().nth(1)
RB = Regs(
    voltage=2_150,
    pf=(-20_000, 31_000),
    current=(6_000, 100),
    power=(5_005, 7),
    reactive=(1_234, 2_345),
    apparent=(9_999, 8_888),
)
RC = Regs().nth(5)


def capture_of(changes: dict[int, Regs], end: int, *, gaps=(), statuses=None) -> Cap:
    """Baseline R0 at T0, frame A every 20 ms up to T0 + end (none inside ``gaps``);
    each change at its exact offset (an extra poll there), its frame B 1 ms later."""
    cap = Cap(rtt=0)
    current = R0
    points = sorted(set(range(0, end, POLL_NS)) | set(changes))
    for off in points:
        if any(a <= off < b for a, b in gaps) or (
            off not in changes and any(0 < off - c < 5 * MS for c in changes)
        ):
            continue
        if off in changes:
            current = changes[off]
        shown = current if statuses is None else statuses(off, current)
        cap.a(T0 + off, shown)
        if off in changes:
            cap.b(T0 + off + 1 * MS, shown)
    return cap


def averaged(cap: Cap, n: int, **kw):
    lines, pipe = run_replay(cap.tx, rows_per_s=n, start_ns=S0, **kw)
    # The scenarios are built without a failed poll (a missing frame B would be one).
    assert pipe.summary["polls"]["failed"] == {}, pipe.summary
    return lines, records(lines), pipe


def qm(values: list[Fraction]) -> Fraction:
    getcontext().prec = 50
    mean = sum(v * v for v in values) / len(values)
    root = (Decimal(mean.numerator) / Decimal(mean.denominator)).sqrt()
    return Fraction(root)


def am(values: list[Fraction]) -> Fraction:
    return sum(values) / len(values)


def bucket_rows(lines: list[str]) -> list[tuple[str, dict]]:
    return [(x, json.loads(x)) for x in lines if '"record":"measurement"' in x]


# --------------------------------------------------------------------------- the grid


def test_two_results_in_one_bucket_average_by_quantity():
    cap = capture_of({300 * MS: RA, 600 * MS: RB}, 900 * MS)
    lines, recs, _ = averaged(cap, 1)
    rows = bucket_rows(lines)
    assert [r["series"] for _, r in rows] == series_order()
    exact_a, exact_b = expected_values(RA), expected_values(RB)
    for line, rec in rows:
        key = series_key(rec["series"])
        values = [exact_a[key], exact_b[key]]
        expected = qm(values) if key[1] in ("voltage", "current") else am(values)
        assert_value(value_text(line), expected, rel=7e-10)
        assert (rec["n"], rec["seq"], rec["segment"], rec["flags"]) == (2, 0, 0, [])
        assert t_us(line) == us_of(S0)


def test_quadratic_and_arithmetic_means_differ_where_they_should():
    cap = capture_of({300 * MS: RA, 600 * MS: RB}, 900 * MS)
    lines, _, _ = averaged(cap, 1)
    got = {json.loads(x)["series"]: Fraction(value_text(x)) for x, _ in bucket_rows(lines)}
    a, b = expected_values(RA), expected_values(RB)
    current = (a[(1, "current")] + b[(1, "current")]) / 2
    assert got["bench/m0.ch1/current"] > current * Fraction(1001, 1000)  # not the plain mean
    power = (a[(1, "power")] + b[(1, "power")]) / 2
    assert abs(got["bench/m0.ch1/power"] - power) <= abs(power) * Fraction(6, 10**10)


@pytest.mark.parametrize(
    ("n", "inside", "outside"),
    [
        (1, 1 * NS, 1 * NS - 1),
        (2, 500 * MS, 500 * MS - 1),
        (3, 333_333_334, 333_333_333),  # 1/3 s = 333333333.33 ns
    ],
)
def test_a_value_exactly_at_a_bucket_start_belongs_to_that_bucket(n, inside, outside):
    for offset, bucket in ((inside, 1), (outside, 0)):
        # Results every 300 ms up to ``offset`` (no UNCHANGED deadline on the way).
        offsets = sorted(offset - 300 * MS * k for k in range(8) if offset - 300 * MS * k > 5 * MS)
        changes = {o: Regs().nth(k + 1) for k, o in enumerate(offsets)}
        cap = capture_of(changes, offset + 300 * MS)
        lines, recs, _ = averaged(cap, n)
        last = len(offsets) - 1
        rows = bucket_rows(lines)
        start_1 = -(-1 * NS // n)  # k/N s rounded up to the ns
        if bucket == 1:
            assert [rec["n"] for _, rec in rows] == [last] * 12 + [1] * 12
            assert {t_us(x) for x, rec in rows if rec["seq"] == last} == {us_of(S0 + start_1)}
            assert {t_us(x) for x, rec in rows if rec["seq"] == 0} == {us_of(S0)}
        else:
            assert [rec["n"] for _, rec in rows] == [last + 1] * 12
            assert {t_us(x) for x, _ in rows} == {us_of(S0)}


def test_row_times_are_bucket_starts_rounded_up_and_printed_truncated():
    cap = capture_of({100 * MS: RA, 400 * MS: RB, 700 * MS: RC}, 900 * MS)
    lines, _, _ = averaged(cap, 3)
    stamps = sorted({t_us(x) for x, _ in bucket_rows(lines)})
    # k/3 s: 0, 333333334 ns, 666666667 ns -> printed 0.000000, 0.333333, 0.666666
    assert stamps == [us_of(S0), us_of(S0) + 333_333, us_of(S0) + 666_666]


def test_a_bucket_without_values_has_no_row():
    cap = capture_of(
        {100 * MS: RA, 1_400 * MS: RB, 1_500 * MS: RC}, 1_700 * MS, gaps=[(150 * MS, 1_300 * MS)]
    )
    lines, recs, _ = averaged(cap, 3)
    stamps = sorted({t_us(x) for x, _ in bucket_rows(lines)})
    assert stamps == [us_of(S0), us_of(S0 + 1 * NS) + 333_333]
    assert kinds(recs).count("event:polling_stalled") == 1


def test_a_segment_break_closes_the_bucket_with_a_second_row_at_the_same_t():
    cap = capture_of(
        {100 * MS: RA, 200 * MS: RB, 650 * MS: RC}, 700 * MS, gaps=[(201 * MS, 600 * MS)]
    )
    lines, recs, _ = averaged(cap, 1)
    rows = measurements(recs)
    assert len(rows) == 24
    first, second = rows[:12], rows[12:]
    assert {(r["seq"], r["segment"], r["n"]) for r in first} == {(0, 0, 2)}
    assert {(r["seq"], r["segment"], r["n"]) for r in second} == {(2, 1, 1)}
    assert {t_us(x) for x, _ in bucket_rows(lines)} == {us_of(S0)}
    # The bucket's rows (both segments) come before the event raised in it.
    order = kinds(recs)
    assert order == ["run"] + ["measurement"] * 24 + ["event:polling_stalled", "summary"]


def test_events_of_a_bucket_come_after_its_rows_and_before_the_next():
    def statuses(off: int, regs: Regs) -> Regs:
        return regs.with_(status=0x00F1) if off >= 500 * MS else regs

    changes = {300 * MS: RA, 600 * MS: RB, 900 * MS: RC, 1_100 * MS: RA}
    cap = capture_of(changes, 1_300 * MS, statuses=statuses)
    lines, recs, _ = averaged(cap, 1)
    order = kinds(recs)
    assert order == (
        ["run"]
        + ["measurement"] * 12
        + ["event:status_changed"]
        + ["measurement"] * 12
        + ["summary"]
    )
    rows = measurements(recs)
    assert {(r["n"], r["seq"]) for r in rows[:12]} == {(3, 0)}
    assert {(r["n"], r["seq"]) for r in rows[12:]} == {(1, 3)}
    stamps = [t_us(x) for x in lines]
    assert stamps == sorted(stamps)
    assert t_us(lines[13]) == us_of(S0 + 500 * MS)
    assert {t_us(x) for x in lines[14:26]} == {us_of(S0 + NS)}


def test_unchanged_values_flag_the_bucket():
    cap = capture_of({100 * MS: RA}, 700 * MS)
    cap.b(T0 + 460 * MS + 1, RA)  # frame B read again at the deadline (100 + 360 ms)
    cap.tx.sort(key=lambda t: (t.t_done_ns, t.address))
    lines, recs, _ = averaged(cap, 1)
    rows = measurements(recs)
    assert len(rows) == 12
    assert {(r["n"], r["seq"], tuple(r["flags"])) for r in rows} == {(2, 0, ("UNCHANGED",))}
    assert recs[-1]["values"] == {"emitted": 24, "flagged": {"UNCHANGED": 12}}
    assert recs[-1]["rows"] == 12


def test_the_open_bucket_is_written_at_the_end():
    cap = capture_of({300 * MS: RA}, 400 * MS)
    lines, recs, _ = averaged(cap, 2)
    assert kinds(recs) == ["run"] + ["measurement"] * 12 + ["summary"]
    assert recs[0]["rows_per_s"] == 2
    assert recs[-1]["rows"] == 12 and recs[-1]["values"]["emitted"] == 12


def test_legacy_with_s_is_one_line_per_bucket_of_the_quadratic_mean():
    cap = capture_of({300 * MS: RA, 650 * MS: RB, 1_000 * MS: RC}, 1_200 * MS)
    lines, pipe = run_replay(cap.tx, fmt="legacy", channels=["m0.ch1"], rows_per_s=1, start_ns=S0)
    assert pipe.summary["polls"]["failed"] == {}
    assert len(lines) == 2
    first = qm([expected_values(RA)[(1, "current")], expected_values(RB)[(1, "current")]]) * 1000
    t0 = us_of(S0)
    assert lines[0] == f"{t0 // 10**6}.{t0 % 10**6:06d} ; {float(first):.4f}"
    second = expected_values(RC)[(1, "current")] * 1000
    t1 = us_of(S0 + NS)
    assert lines[1] == f"{t1 // 10**6}.{t1 % 10**6:06d} ; {float(second):.4f}"


@pytest.mark.parametrize(
    ("fmt", "value"),
    [("rich", '"unit":"A","value":2.236067977e-05,"n":2,'), ("legacy", " ; 0.0224\n")],
    ids=["rich", "legacy"],
)
def test_currents_of_a_few_10_ua_steps_keep_their_quadratic_mean(fmt, value):
    """1 and 3 steps of a 10 uA board: sqrt(5) x 10 uA, below the bench board's 0.1 mA."""
    cap = capture_of({300 * MS: RA.with_(current=(1, 0)), 600 * MS: RB.with_(current=(3, 0))}, NS)
    dev = model_device(resolution=(0.1, 0.00001, 0.01))
    lines, _ = run_replay(cap.tx, dev, fmt=fmt, channels=["m0.ch1"], rows_per_s=1, start_ns=S0)
    rows = lines if fmt == "legacy" else [x for x in lines if '"record":"measurement"' in x]
    assert [value in f"{x}\n" for x in rows].count(True) == 1, rows


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("n", [0, 51, -1, 100])
def test_n_outside_1_to_50_is_refused_by_the_pipeline(n):
    with pytest.raises(UsageError) as info:
        Pipeline(select(model_device(), "rich"), n, replay_start_ns=0)
    assert str(info.value) == f"-s must be 1..50 rows per second, not {n}"


@pytest.mark.parametrize("n", [1, 2, 3, 4, 25, 49, 50])
def test_n_from_1_to_50_is_accepted(n):
    Pipeline(select(model_device(), "rich"), n, replay_start_ns=0)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "mcp39f: error: -s must be 1..50 rows per second, not 0"),
        ("51", "mcp39f: error: -s must be 1..50 rows per second, not 51"),
        ("-1", "mcp39f: error: -s must be 1..50 rows per second, not -1"),
    ],
)
def test_the_cli_refuses_n_outside_1_to_50_and_writes_nothing(tmp_path, capsys, value, message):
    capture = Cap().write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    code = cli.main(
        ["replay", str(capture), "--config", str(config), f"--rows-per-s={value}", "-o", str(out)]
    )
    assert code == 2
    assert capsys.readouterr().err.splitlines()[-1] == message
    assert not out.exists()


@pytest.mark.parametrize("value", ["4", "50"])
def test_the_cli_replays_with_n_up_to_50(tmp_path, value):
    capture = capture_of({300 * MS: RA}, 400 * MS).write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    argv = ["replay", str(capture), "--config", str(config), "-s", value, "-o", str(out)]
    assert cli.main(argv) == 0
    recs = records(out.read_text().splitlines())
    assert recs[0]["rows_per_s"] == int(value)
    assert [r["n"] for r in measurements(recs)] == [1] * 12


@pytest.mark.parametrize("value", ["1.5", "x", ""])
def test_the_cli_refuses_a_non_integer_n(tmp_path, capsys, value):
    capture = Cap().write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    with pytest.raises(SystemExit) as info:
        cli.main(["replay", str(capture), "--config", str(config), "-s", value, "-o", str(out)])
    assert info.value.code == 2
    assert f"argument -s/--rows-per-s: invalid int value: '{value}'" in capsys.readouterr().err
    assert not out.exists()
