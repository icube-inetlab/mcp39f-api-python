"""Output formats (docs/output-formats.md "Legacy", "Rich (schema v1)", "`measurement`").

Legacy lines; every rich record's keys, order and types; values ``%.10g`` read
as JSON floats; the lines of one result in their documented order; the run
record (resolution, meter) and the summary; never NaN or infinity.
"""

import json
import tomllib
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction

import pytest
from mcp39f.config.model import Channel, Device, Resolution
from mcp39f.device.models import Meter
from mcp39f.device.polling import Kind, Reading
from mcp39f.measure import select
from mcp39f.pipeline import Pipeline
from mcp39f_support import (
    MEASUREMENT_KEYS,
    MS,
    NS,
    PACKAGE_DIR,
    POLL_NS,
    RUN_KEYS,
    SUMMARY_KEYS,
    UNITS,
    Cap,
    Regs,
    ScriptedClock,
    assert_value,
    device,
    expected_values,
    fault_reply,
    load_device,
    measurements,
    model_device,
    records,
    run_replay,
    series_key,
    series_order,
    t_us,
    us_of,
    value_text,
)

S0 = 1_794_841_749 * NS + 35_114_999  # docs/output-formats.md's example second
T0 = 3_000 * NS
R0, R1, R2 = Regs(), Regs().nth(1), Regs().nth(2)
VERSION = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text())["project"]["version"]


def two_results(rtt: int = 0) -> Cap:
    cap = Cap(rtt=rtt)
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R1)
    cap.idle(T0 + 2 * POLL_NS, T0 + 10 * POLL_NS, R1)
    cap.ab(T0 + 10 * POLL_NS, R2)
    return cap


def device_with(resolution=(0.1, 0.0001, 0.01), channels=((1, "outlet 1"), (2, "outlet 2")), **kw):
    return model_device(resolution=resolution, channels=channels, **kw)


# --------------------------------------------------------------------------- legacy


def _ma(regs: Regs, channel: int, current_a: str) -> str:
    exact = regs.current[channel - 1] * Fraction(current_a) * 1000
    return str(Decimal(exact.numerator) / Decimal(exact.denominator)).join(["", ""]) and str(
        (Decimal(exact.numerator) / Decimal(exact.denominator)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_EVEN
        )
    )


@pytest.mark.parametrize("channel", [1, 2])
def test_a_legacy_line_is_time_then_milliamperes(channel):
    lines, _ = run_replay(two_results().tx, fmt="legacy", channels=[f"m0.ch{channel}"], start_ns=S0)
    assert len(lines) == 2  # one line per result, nothing else
    for line, regs, stamp in ((lines[0], R1, T0 + POLL_NS), (lines[1], R2, T0 + 10 * POLL_NS)):
        t = us_of(S0 + stamp - T0)
        assert line == f"{t // 1_000_000}.{t % 1_000_000:06d} ; {_ma(regs, channel, '0.0001')}"


def test_the_legacy_example_shape():
    """docs/output-formats.md: ``1794841749.035114 ; 183.7000``."""
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R0.with_(current=(1837, 5)))
    lines, _ = run_replay(cap.tx, fmt="legacy", channels=["m0.ch1"], start_ns=S0 - POLL_NS)
    assert lines == ["1794841749.035114 ; 183.7000"]


@pytest.mark.parametrize(
    ("current_a", "register", "expected"),
    [
        ("0.0001", 0, "0.0000"),
        ("0.0001", 0xFFFFFFFF, "429496729.5000"),
        ("0.00001", 123457, "1234.5700"),
        ("0.00000001", 1234567, "12.3457"),
        ("0.003", 1, "3.0000"),
    ],
)
def test_legacy_milliamperes_have_four_decimals(current_a, register, expected):
    dev = device_with(resolution=(0.1, float(current_a), 0.01))
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R0.with_(current=(register, 1)))
    lines, _ = run_replay(cap.tx, dev, fmt="legacy", channels=["m0.ch1"], start_ns=S0)
    assert lines[0].split(" ; ")[1] == expected


# --------------------------------------------------------------------------- rich records


def test_every_measurement_has_the_documented_keys_types_and_values():
    lines, _ = run_replay(two_results().tx, start_ns=S0)
    recs = records(lines)
    assert recs[-1]["polls"]["failed"] == {}
    rows = measurements(recs)
    assert len(rows) == 24
    for line, rec in zip(lines[1:25], rows):
        assert list(rec) == MEASUREMENT_KEYS
        assert type(rec["t"]) is float and rec["v"] == 1 and rec["record"] == "measurement"
        assert rec["device"] == "bench" and rec["module"] == 0 and rec["kind"] == "MCP39F511N"
        assert rec["module_sn"] == "bench" and rec["phase"] == 1
        assert type(rec["value"]) is float
        assert (rec["n"], rec["flags"]) == (1, [])
        channel, quantity = series_key(rec["series"])
        assert rec["channel"] == channel and rec["quantity"] == quantity
        assert rec["unit"] == UNITS[quantity]
        assert rec["name"] == (
            {"voltage": "U1", "frequency": "f"}[quantity]
            if channel is None
            else f"outlet {channel}"
        )
        regs = R1 if rec["seq"] == 0 else R2
        assert_value(value_text(line), expected_values(regs)[(channel, quantity)])
    assert [r["series"] for r in rows[:12]] == series_order()
    assert [r["series"] for r in rows[12:]] == series_order()


def test_the_lines_of_a_result_are_contiguous_and_share_one_t():
    lines, _ = run_replay(two_results().tx, start_ns=S0)
    first, second = lines[1:13], lines[13:25]
    assert {t_us(x) for x in first} == {us_of(S0 + POLL_NS)}
    assert {t_us(x) for x in second} == {us_of(S0 + 10 * POLL_NS)}
    assert {json.loads(x)["seq"] for x in first} == {0}


def test_channels_follow_the_configuration_order():
    dev = device_with(channels=((2, "second"), (1, "first")))
    lines, _ = run_replay(two_results().tx, dev, start_ns=S0)
    rows = measurements(records(lines))
    assert [r["series"] for r in rows[:12]] == series_order("bench", (2, 1))
    assert [r["name"] for r in rows[2:12:5]] == ["second", "first"]


def test_one_selected_channel_gives_seven_series():
    lines, _ = run_replay(two_results().tx, channels=["m0.ch2"], start_ns=S0)
    rows = measurements(records(lines))
    assert [r["series"] for r in rows[:7]] == series_order("bench", (2,))
    assert len(rows) == 14


@pytest.mark.parametrize(
    ("regs", "resolution", "series", "text"),
    [
        (R0.with_(voltage=2300), (0.1, 0.0001, 0.01), "bench/m0.u1/voltage", "230.0"),
        (R0.with_(frequency=50_000), (0.1, 0.0001, 0.01), "bench/m0.u1/frequency", "50.0"),
        (R0.with_(current=(10_000, 1)), (0.1, 0.0001, 0.01), "bench/m0.ch1/current", "1.0"),
        (
            R0.with_(apparent=(0xFFFFFFFF, 1)),
            (0.1, 0.0001, 1.0),
            "bench/m0.ch1/apparent_power",
            "4294967295.0",
        ),
        (
            R0.with_(apparent=(0xFFFFFFFF, 1)),
            (0.1, 0.0001, 0.01),
            "bench/m0.ch1/apparent_power",
            "42949672.95",
        ),
        (R0.with_(current=(1, 1)), (0.1, 0.00001, 0.01), "bench/m0.ch1/current", "1e-05"),
        (
            R0.with_(pf=(0x7FFF, 0)),
            (0.1, 0.0001, 0.01),
            "bench/m0.ch1/power_factor",
            "0.9999694824",
        ),
        (R0.with_(pf=(-32768, 0)), (0.1, 0.0001, 0.01), "bench/m0.ch1/power_factor", "-1.0"),
        (R0.with_(pf=(0, 0)), (0.1, 0.0001, 0.01), "bench/m0.ch1/power_factor", "0.0"),
    ],
)
def test_values_print_with_10_digits_and_always_read_as_floats(regs, resolution, series, text):
    dev = device_with(resolution=resolution)
    cap = Cap(rtt=0)
    cap.a(T0, Regs(voltage=1))
    cap.ab(T0 + POLL_NS, regs)
    lines, _ = run_replay(cap.tx, dev, start_ns=S0)
    by_series = {json.loads(x)["series"]: value_text(x) for x in lines[1:13]}
    assert by_series[series] == text


def test_signed_powers_print_negative():
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.ab(T0 + POLL_NS, R1.with_(status=0x0000))
    lines, _ = run_replay(cap.tx, start_ns=S0)
    for line in lines[1:13]:
        rec = json.loads(line)
        assert_value(
            value_text(line), expected_values(R1.with_(status=0))[series_key(rec["series"])]
        )
    signs = {json.loads(x)["series"]: json.loads(x)["value"] < 0 for x in lines[1:13]}
    assert signs["bench/m0.ch1/power"] and signs["bench/m0.ch2/reactive_power"]
    assert not signs["bench/m0.ch1/apparent_power"] and not signs["bench/m0.ch1/current"]


def test_pipeline_lines_have_no_terminator():
    lines, _ = run_replay(two_results().tx, start_ns=S0)
    assert all("\n" not in line for line in lines)


TOP = Regs(
    status=0x00A0,  # P1, P2 negative; Q1, Q2 positive
    voltage=0xFFFF,
    frequency=0xFFFF,
    pf=(-32768, 0x7FFF),
    current=(0xFFFFFFFF, 0xFFFFFFFF),
    power=(0xFFFFFFFF, 0xFFFFFFFF),
    reactive=(0xFFFFFFFF, 0xFFFFFFFF),
    apparent=(0xFFFFFFFF, 0xFFFFFFFF),
)
ONE = {"voltage_v": "1", "current_a": "1", "power_w": "1"}


def _top_capture() -> Cap:
    """The largest registers, twice in a row (two results 300 ms apart, one -s 3 bucket)."""
    cap = Cap(rtt=0)
    cap.a(T0, R0)
    cap.ab(T0 + 10 * MS, TOP)
    cap.idle(T0 + 30 * MS, T0 + 300 * MS, TOP)
    cap.ab(T0 + 300 * MS, TOP.with_(version=0x0001, pf=(-32768, 0x7FFE)))  # PF2 changed: a result
    return cap


def _top_device(tmp_path):
    """Resolution 1 (the largest docs/configuration.md allows), through the configuration
    as an integer."""
    return load_device(tmp_path, device(resolution={"voltage_v": 1, "current_a": 1, "power_w": 1}))


@pytest.mark.parametrize("rows_per_s", [None, 3])
def test_the_largest_registers_at_resolution_1_print_finite_values(tmp_path, rows_per_s):
    """A value is never NaN or infinity, averaging included ("Rich (schema v1)"; each
    resolution at most 1, docs/configuration.md "Resolution")."""
    whole = S0 // NS * NS  # both results in the first 1/3 s bucket
    lines, pipe = run_replay(
        _top_capture().tx, _top_device(tmp_path), rows_per_s=rows_per_s, start_ns=whole
    )
    assert pipe.summary["polls"]["failed"] == {}
    rows = [(x, r) for x, r in zip(lines, records(lines)) if r["record"] == "measurement"]
    assert len(rows) == (12 if rows_per_s else 24)
    exact = expected_values(TOP, ONE)
    for line, rec in rows:
        key = series_key(rec["series"])
        if key == (2, "power_factor"):
            values = [Fraction(0x7FFF, 32768), Fraction(0x7FFE, 32768)]
            expected = sum(values) / len(values) if rows_per_s else values[rec["seq"]]
        else:
            expected = exact[key]  # the same register twice: every mean is that value
        assert_value(value_text(line), expected)
    printed = {r["series"]: value_text(x) for x, r in rows[:12]}
    assert printed["bench/m0.u1/voltage"] == "65535.0"
    assert printed["bench/m0.ch1/current"] == "4294967295.0"
    assert printed["bench/m0.ch1/power"] == "-4294967295.0"
    assert printed["bench/m0.ch2/reactive_power"] == "4294967295.0"
    assert printed["bench/m0.ch1/power_factor"] == "-1.0"


@pytest.mark.parametrize("rows_per_s", [None, 3])
def test_the_largest_current_at_resolution_1_in_legacy(tmp_path, rows_per_s):
    lines, _ = run_replay(
        _top_capture().tx,
        _top_device(tmp_path),
        fmt="legacy",
        channels=["m0.ch1"],
        rows_per_s=rows_per_s,
        start_ns=S0 // NS * NS,
    )
    assert len(lines) == (1 if rows_per_s else 2)
    assert {line.split(" ; ")[1] for line in lines} == {"4294967295000.0000"}


# --------------------------------------------------------------------------- run record


def test_the_run_record_of_a_replay():
    lines, _ = run_replay(two_results().tx, start_ns=S0)
    run = json.loads(lines[0])
    assert list(run) == RUN_KEYS
    assert t_us(lines[0]) == us_of(S0)
    assert {k: run[k] for k in RUN_KEYS[1:]} == {
        "v": 1,
        "record": "run",
        "driver": "mcp39f",
        "driver_version": VERSION,
        "format": "rich",
        "device": "bench",
        "device_sn": "bench",
        "mains_hz": 50,
        "rows_per_s": None,
        "timestamp": {"method": "host-monotonic-first-read", "clock": "host", "pps_ptp": False},
        "modules": [{"module": 0, "kind": "MCP39F511N", "module_sn": "bench", "block": 0}],
        "channels": [
            {
                "channel_id": f"m0.ch{k}",
                "module": 0,
                "channel": k,
                "name": f"outlet {k}",
                "phase": 1,
                "group": None,
                "tags": [],
            }
            for k in (1, 2)
        ],
        "series": [
            {
                "series": s,
                "quantity": series_key(s)[1],
                "unit": UNITS[series_key(s)[1]],
                "channel_id": None if series_key(s)[0] is None else f"m0.ch{series_key(s)[0]}",
                "phase": 1,
            }
            for s in series_order()
        ],
        "resolution": {"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01},
        "meter": None,
    }
    for entry in run["channels"]:
        assert list(entry) == ["channel_id", "module", "channel", "name", "phase", "group", "tags"]
    for entry in run["series"]:
        assert list(entry) == ["series", "quantity", "unit", "channel_id", "phase"]
    assert list(run["timestamp"]) == ["method", "clock", "pps_ptp"]
    assert list(run["modules"][0]) == ["module", "kind", "module_sn", "block"]
    assert list(run["resolution"]) == ["voltage_v", "current_a", "power_w"]


def test_the_run_record_lists_the_selected_channels_with_group_and_tags():
    dev = Device(
        name="lab-2",
        port="/dev/ttyACM0",
        model="MCP39F511N",
        mains_hz=50,
        resolution=Resolution(0.2, 0.003, 0.05),
        channels=(
            Channel(2, "screen " + chr(0xE9), True, "desk", ("a", "b")),
            Channel(1, "lamp", True, None, ()),
        ),
    )
    pipe = Pipeline(select(dev, "rich", ["m0.ch2"]), 2, replay_start_ns=S0)
    run = json.loads(pipe.finish("eof")[0])
    assert run["device"] == run["device_sn"] == "lab-2"
    assert run["rows_per_s"] == 2
    assert run["channels"] == [
        {
            "channel_id": "m0.ch2",
            "module": 0,
            "channel": 2,
            "name": "screen " + chr(0xE9),
            "phase": 1,
            "group": "desk",
            "tags": ["a", "b"],
        }
    ]
    assert [s["series"] for s in run["series"]] == series_order("lab-2", (2,))
    assert run["resolution"] == {"voltage_v": 0.2, "current_a": 0.003, "power_w": 0.05}
    assert run["modules"] == [{"module": 0, "kind": "MCP39F511N", "module_sn": "lab-2", "block": 0}]


@pytest.mark.parametrize(
    ("status", "status_hex", "flags"),
    [
        (0x00F0, "0x00f0", []),
        (0x0CF3, "0x0cf3", ["VSAG", "VSURGE", "EVENT1", "EVENT2"]),
        (0x1000, "0x1000", ["AC_STATUS"]),
        (0xE0F1, "0xe0f1", ["VSAG", "BIT13", "BIT14", "BIT15"]),  # undocumented bits
        (0x0001, "0x0001", ["VSAG"]),  # zero-padded to 4 digits
    ],
)
def test_the_run_record_of_a_live_run_holds_what_the_probe_read(status, status_hex, flags):
    meter = Meter(
        model="MCP39F511N",
        id_byte=0x03,
        version=0xFB20,
        accumulation_n=4,
        system_configuration=0x1B000000,
        event_configuration=0x00000420,
        status=status,
    )
    clock = ScriptedClock((1_794_000_000 * NS, 10 * NS))
    pipe = Pipeline(select(model_device(), "rich"), clock=clock, meter=meter)
    run = json.loads(pipe.finish("seconds")[0])
    assert list(run["meter"]) == [
        "model",
        "id",
        "version",
        "accumulation_n",
        "system_configuration",
        "event_configuration",
        "status",
        "status_flags",
    ]
    assert run["meter"] == {
        "model": "MCP39F511N",
        "id": 3,
        "version": "0xfb20",
        "accumulation_n": 4,
        "system_configuration": "0x1b000000",
        "event_configuration": "0x00000420",
        "status": status_hex,
        "status_flags": flags,
    }


# --------------------------------------------------------------------------- summary


def test_the_summary_record_and_the_accounting_invariants():
    cap = two_results()
    cap.a(T0 + 11 * POLL_NS, fault_reply("nak"))
    cap.a(T0 + 12 * POLL_NS, R2)
    deadline = T0 + 10 * POLL_NS + 360 * MS
    cap.idle(T0 + 13 * POLL_NS, deadline, R2)
    cap.ab(deadline, R2)  # UNCHANGED
    lines, _ = run_replay(cap.tx, start_ns=S0)
    s = json.loads(lines[-1])
    assert list(s) == SUMMARY_KEYS
    assert s["v"] == 1 and s["device"] == "bench" and s["end_reason"] == "eof"
    assert list(s["polls"]) == ["total", "valid", "failed", "frame_b_failed"]
    assert list(s["results"]) == ["changed", "unchanged", "baselines", "segments"]
    assert list(s["values"]) == ["emitted", "flagged"]
    assert list(s["queue"]) == ["dropped_readings"]
    assert list(s["timing"]) == ["shifted_segments", "shifted_ns"]
    polls, results, values = s["polls"], s["results"], s["values"]
    assert polls["total"] == polls["valid"] + sum(polls["failed"].values())
    assert values["emitted"] == (results["changed"] + results["unchanged"]) * 12
    assert s["rows"] == values["emitted"]
    frame_a_reads = sum(1 for t in cap.tx if t.address == 0x0002)
    assert (polls["total"], polls["valid"], polls["failed"], polls["frame_b_failed"]) == (
        frame_a_reads,
        frame_a_reads - 1,
        {"nak": 1},
        0,
    )
    assert results == {"changed": 2, "unchanged": 1, "baselines": 1, "segments": 1}
    assert values == {"emitted": 36, "flagged": {"UNCHANGED": 12}}
    assert s["events"] == {"polls_failed": 1}
    assert t_us(lines[-1]) >= t_us(lines[-2])


def test_a_live_summary_is_never_before_the_last_line():
    clock = ScriptedClock((1_794_000_000 * NS, 10 * NS), (1_000 * NS, 0))  # clock stepped far back
    pipe = Pipeline(select(model_device(), "rich"), clock=clock)
    out = pipe.feed(Reading(Kind.BASELINE, 11 * NS, frame_a=R0.frame_a()))
    out += pipe.feed(Reading(Kind.RESULT, 12 * NS, frame_a=R1.frame_a(), frame_b=R1.frame_b()))
    out += pipe.finish("signal")
    stamps = [t_us(line) for line in out]
    assert stamps == sorted(stamps)
    assert json.loads(out[-1])["end_reason"] == "signal"
