"""The ``mcp39f`` command (docs/architecture.md "CLI" and "Concurrency", README "Use").

Exit codes 0 / 1 / 2 of every command; argparse refusals by their own message;
configuration errors located, no traceback; ``-o`` never overwritten and
checked before the port opens; a failed start leaves no file; ``check``'s lines
(docs/hardware-testing.md, M1) and its units cross-check; ``capture`` and its
``replay``; the 60 s bench capture against an independent count and decode;
signals; an exception once the output is open: the lines written stay, one
``error`` summary last (best effort, the first exception going on), the output
closed, the reader stopped and the port free.

ADR 0024 A1: a run without ``-s`` is an N=0 run that writes 0 to the pty meter (at
its factory N=4) right after the probe; the tests about N=4 behavior pass ``-s 3``
(N=4: no write). ``check`` never writes.
"""

import json
import re
import signal
import struct
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest
from mcp39f import cli
from mcp39f.config import load_config
from mcp39f.errors import ConfigError, PortNotFoundError
from mcp39f.pipeline import Pipeline
from mcp39f.reader import ThreadedReader
from mcp39f.transport import SerialPort
from mcp39f_support import (
    A_REQUEST,
    B_REQUEST,
    CONFIGURATION,
    CONFIGURATION_REQUEST,
    DATA_DIR,
    FRAME_A,
    FRAME_B,
    MS,
    Cap,
    CliChild,
    Plan,
    PtyMeter,
    Regs,
    accumulation_write,
    ack_reply,
    assert_sparse_sorted,
    assert_value,
    by_seq,
    channel,
    check_requests,
    configuration_reply,
    device,
    events,
    expected_values,
    file_has,
    fixture_results,
    kinds,
    line_request,
    make_image,
    measurements,
    open_fds_to,
    read_request,
    records,
    run_cli,
    run_requests,
    series_key,
    series_order,
    t_us,
    us_of,
    value_text,
    wait_for,
    write_config,
)

HINT_LOST = "unplugged? Replug the board's USB cable and start a new run"
MAINS_HINT = (
    "is the board's mains input powered? The chip is supplied from the mains side, "
    "the USB bridge answers without it"
)


def changing(every: int = 8):
    return lambda k: Regs().nth(k // every)


def config_for(tmp_path: Path, port: str, **kw) -> Path:
    return write_config(tmp_path, device(port=port, **kw))


def read_run(tmp_path: Path, meter: PtyMeter, *extra: str, seconds: str = "0.8", **kw):
    config = config_for(tmp_path, meter.path, **kw)
    out = tmp_path / "run.ndjson"
    code = cli.main(["read", "--config", str(config), "--seconds", seconds, "-o", str(out), *extra])
    return code, out


def last_err(capsys) -> str:
    return capsys.readouterr().err.splitlines()[-1]


# --------------------------------------------------------------------------- channels


def test_channels_lists_ids_states_and_names_in_config_order(tmp_path, capsys):
    config = write_config(
        tmp_path,
        device(
            channels=[
                channel(2, "monitor A", group="desk", tags=["screen"]),
                channel(1, "monitor B", enabled=False),
            ]
        ),
    )
    assert cli.main(["channels", "--config", str(config)]) == 0
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("m0.ch")]
    assert len(lines) == 2
    first, second = lines
    assert first.startswith("m0.ch2") and "monitor A" in first
    assert "enabled" in first.split() or "\tenabled\t" in first
    assert second.startswith("m0.ch1") and "monitor B" in second and "disabled" in second


@pytest.mark.parametrize(
    ("channels", "lines"),
    [
        (
            [
                channel(2, "monitor A", group="desk", tags=["screen", "b"]),
                channel(1, "monitor B", enabled=False),
            ],
            [
                "m0.ch2\tenabled\tmonitor A\tgroup=desk\ttags=screen,b",
                "m0.ch1\tdisabled\tmonitor B",
            ],
        ),
        (
            [channel(1, "lamp", group="g"), channel(2, "fan", enabled=True, tags=["t"])],
            ["m0.ch1\tenabled\tlamp\tgroup=g", "m0.ch2\tenabled\tfan\ttags=t"],
        ),
        (
            [channel(1, "a b " + chr(0xE9), enabled=False, group="x y", tags=["p", "q", "r"])],
            ["m0.ch1\tdisabled\ta b " + chr(0xE9) + "\tgroup=x y\ttags=p,q,r"],
        ),
    ],
    ids=["group-and-tags", "one-of-each", "one-channel"],
)
def test_channels_prints_the_documented_lines_exactly(tmp_path, capsys, channels, lines):
    """architecture.md: a device line, then per declared channel, tab-separated: id,
    enabled or disabled, name, then group=<group> and tags=<a>,<b> only when set."""
    config = write_config(tmp_path, device("bench-2", "/dev/ttyACM7", channels=channels))
    assert cli.main(["channels", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "".join(
        line + "\n" for line in ["# device bench-2 MCP39F511N port /dev/ttyACM7", *lines]
    )


def test_channels_of_a_bad_config_is_a_located_error_and_exit_2(tmp_path, capsys):
    d = device()
    d["channels"][1]["index"] = 3
    config = write_config(tmp_path, d)
    assert cli.main(["channels", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert err == f"mcp39f: error: {config}: device[0].channels[1].index: 3 is out of range 1..2\n"


def test_a_config_error_in_a_child_is_one_line_without_traceback(tmp_path):
    d = device()
    d["mains_hz"] = 60
    config = write_config(tmp_path, d)
    with pytest.raises(ConfigError) as oracle:
        load_config(config)
    for command in (
        ["channels"],
        ["check"],
        ["read", "--seconds", "1"],
        ["capture", "--seconds", "1", "-o", str(tmp_path / "c.jsonl")],
    ):
        out = run_cli(*command, "--config", str(config), timeout=60)
        assert out.returncode == 2, out.stderr
        assert out.stderr.decode() == f"mcp39f: error: {oracle.value}\n"
        assert out.stdout == b""
    assert not (tmp_path / "c.jsonl").exists()


def test_several_devices_need_device(tmp_path, capsys):
    config = write_config(tmp_path, [device("a"), device("b", "/dev/ttyACM1")])
    assert cli.main(["channels", "--config", str(config)]) == 2
    assert last_err(capsys) == (
        f"mcp39f: error: {config} declares 2 devices (a, b): choose one with --device NAME"
    )
    assert cli.main(["channels", "--config", str(config), "--device", "b"]) == 0
    assert cli.main(["channels", "--config", str(config), "--device", "c"]) == 2
    assert last_err(capsys) == f"mcp39f: error: no device named c in {config} (a, b)"


# --------------------------------------------------------------------------- argparse


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["read", "--config", "c.toml", "--format", "csv"],
            "argument --format: invalid choice: 'csv'",
        ),
        (
            ["read", "--config", "c.toml", "-s", "two"],
            "argument -s/--rows-per-s: invalid int value: 'two'",
        ),
        (["read"], "the following arguments are required: --config"),
        (["check"], "the following arguments are required: --config"),
        (["channels"], "the following arguments are required: --config"),
        (["replay", "--config", "c.toml"], "the following arguments are required: capture"),
        (
            ["capture", "--config", "c.toml", "-o", "x"],
            "the following arguments are required: --seconds",
        ),
        (
            ["capture", "--config", "c.toml", "--seconds", "1"],
            "the following arguments are required: -o/--output",
        ),
        (
            ["replay", "x", "--config", "c.toml", "--start", "-1"],
            "argument --start: not a non-negative epoch time: '-1'",
        ),
        (
            ["replay", "x", "--config", "c.toml", "--start", "nan"],
            "argument --start: not a non-negative epoch time: 'nan'",
        ),
        (
            ["replay", "x", "--config", "c.toml", "--start", "inf"],
            "argument --start: not a non-negative epoch time: 'inf'",
        ),
        (
            ["replay", "x", "--config", "c.toml", "--start", "x"],
            "argument --start: not a number: 'x'",
        ),
        (
            ["replay", "x", "--config", "c.toml", "--start", ""],
            "argument --start: not a number: ''",
        ),
        (["frobnicate"], "argument COMMAND: invalid choice: 'frobnicate'"),
        ([], "the following arguments are required: COMMAND"),
    ],
)
def test_argparse_refusals_exit_2_with_their_message(tmp_path, capsys, monkeypatch, argv, message):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        cli.main(argv)
    assert info.value.code == 2
    err = capsys.readouterr().err
    assert f"mcp39f: error: {message}" in err or f"{message}" in err.splitlines()[-1]
    assert not list(tmp_path.iterdir())  # nothing written


def test_version_and_help_exit_0(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--version"])
    assert info.value.code == 0
    assert capsys.readouterr().out.startswith("mcp39f ")
    with pytest.raises(SystemExit) as info:
        cli.main(["read", "--help"])
    assert info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "{legacy,rich}" in help_text


# ------------------------------------------------------------------------ refused before the port


REFUSED_BEFORE_THE_PORT = [
    (
        ["--format", "legacy"],
        "mcp39f: error: the config enables 2 channels and legacy carries exactly one: "
        "choose it with --channels m0.ch<index>",
    ),
    (
        ["--format", "legacy", "--channels", "m0.ch1,m0.ch2"],
        "mcp39f: error: legacy carries exactly one channel, 2 given",
    ),
    (["--channels", ""], "mcp39f: error: bad channel id '': expected m0.ch<index>, e.g. m0.ch2"),
    (
        ["--channels", "ch1"],
        "mcp39f: error: bad channel id 'ch1': expected m0.ch<index>, e.g. m0.ch2",
    ),
    (
        ["--channels", "m0.ch1,,m0.ch2"],
        "mcp39f: error: bad channel id '': expected m0.ch<index>, e.g. m0.ch2",
    ),
    (
        ["--channels", "m0.ch3"],
        "mcp39f: error: channel m0.ch3 is not declared for bench (m0.ch1, m0.ch2)",
    ),
    (["--channels", "m0.ch1,m0.ch1"], "mcp39f: error: channel m0.ch1 given twice"),
    (["-s", "51"], "mcp39f: error: -s must be 1..50 rows per second, not 51"),
    (["-s", "0"], "mcp39f: error: -s must be 1..50 rows per second, not 0"),
]


@pytest.mark.parametrize(("extra", "message"), REFUSED_BEFORE_THE_PORT)
def test_a_refused_read_writes_no_file_and_never_opens_the_port(tmp_path, capsys, extra, message):
    with PtyMeter() as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        argv = ["read", "--config", str(config), "-o", str(out), *extra]
        if "--seconds" not in extra:
            argv += ["--seconds", "1"]
        assert cli.main(argv) == 2
    assert last_err(capsys) == message
    assert not out.exists()
    assert bytes(meter.received) == b""


@pytest.mark.parametrize(
    "value", ["0", "-1", "-0.0", "0.0", "nan", "NaN", "-nan", "inf", "-inf", "abc", ""]
)
@pytest.mark.parametrize("command", ["read", "capture"])
def test_seconds_must_be_a_positive_finite_number(tmp_path, capsys, command, value):
    """Refused by the parser: exit 2, ``argument --seconds: <reason>``, no port, no file
    (a run with --seconds nan would never end by itself). The port path is missing:
    opening it would be not_found (exit 1), and an accepted nan cannot hang the test."""
    config = config_for(tmp_path, str(tmp_path / "ttyACM9"))
    out = tmp_path / "out.file"
    with pytest.raises(SystemExit) as info:
        cli.main([command, "--config", str(config), f"--seconds={value}", "-o", str(out)])
    assert info.value.code == 2
    last = last_err(capsys)
    assert "argument --seconds: " in last
    assert last.split("argument --seconds: ", 1)[1].strip()  # a reason
    assert not out.exists()


@pytest.mark.parametrize("value", ["0.5", "1e-3", "1"])
def test_a_positive_finite_seconds_is_accepted(tmp_path, value):
    with PtyMeter() as meter:
        code, out = read_run(tmp_path, meter, seconds=value)
    assert code == 0
    assert records(out.read_text().splitlines())[-1]["end_reason"] == "seconds"


def test_device_given_empty_is_refused(tmp_path, capsys):
    with PtyMeter() as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        assert cli.main(["read", "--config", str(config), "--device", "", "-o", str(out)]) == 2
    assert last_err(capsys) == f"mcp39f: error: no device named  in {config} (bench)"
    assert not out.exists() and bytes(meter.received) == b""


@pytest.mark.parametrize("command", ["read", "capture"])
def test_an_existing_output_is_refused_before_the_port_is_opened(tmp_path, capsys, command):
    missing = str(tmp_path / "ttyACM9")  # opening it would be not_found, exit 1
    config = config_for(tmp_path, missing)
    out = tmp_path / "taken.ndjson"
    out.write_text("keep me\n")
    before = out.stat().st_mtime_ns
    argv = [command, "--config", str(config), "--seconds", "1", "-o", str(out)]
    assert cli.main(argv) == 2
    assert last_err(capsys) == f"mcp39f: error: {out} exists: give a new file"
    assert out.read_text() == "keep me\n" and out.stat().st_mtime_ns == before


def test_an_existing_output_is_refused_before_a_real_port_sees_a_byte(tmp_path, capsys):
    with PtyMeter() as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "taken.ndjson"
        out.write_text("keep me\n")
        assert cli.main(["read", "--config", str(config), "-o", str(out)]) == 2
        SerialPort(meter.path).close()  # nobody holds it
    assert bytes(meter.received) == b"" and out.read_text() == "keep me\n"


def test_replay_refuses_an_existing_output(tmp_path, capsys):
    capture = tmp_path / "cap.jsonl"
    capture.write_text("")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    out.write_text("x")
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 2
    assert last_err(capsys) == f"mcp39f: error: {out} exists: give a new file"
    assert out.read_text() == "x"


def test_replay_of_a_missing_capture_is_exit_2(tmp_path, capsys):
    config = write_config(tmp_path, device())
    capture = tmp_path / "absent.jsonl"
    out = tmp_path / "out.ndjson"
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 2
    assert last_err(capsys) == f"mcp39f: error: {capture}: no such capture file"
    assert not out.exists()


# --------------------------------------------------------------------------- failed starts


@pytest.mark.parametrize(
    ("meter_kw", "message"),
    [
        ({"plan": Plan(id_reply=b"")}, "no answer to the ID probe: " + MAINS_HINT),
        (
            {"id_byte": 0x01},
            "the chip is an MCP39F511 (ID 0x01): not supported (another register map); "
            "only the MCP39F511N",
        ),
        (
            {"id_byte": 0x04},
            "the chip is an MCP39F511A (ID 0x04): not supported (another register map); "
            "only the MCP39F511N",
        ),
        (
            {"image": make_image(accumulation_n=5)},
            {  # ADR 0024 A1: a run never writes it; check prints, then refuses it
                "read": "the chip's accumulation interval parameter is 5: not 0..4, the "
                "values validated, so the driver does not change it (cut the board's mains "
                "to reload the value of its flash)",
                "check": "the chip's accumulation interval parameter is 5: not 0..4 (cut the "
                "board's mains to reload the value of its flash)",
            },
        ),
    ],
    ids=["no-answer", "511", "511A", "n5"],
)
@pytest.mark.parametrize("command", ["read", "capture", "check"])
def test_a_failed_start_is_exit_1_and_leaves_no_file(tmp_path, capsys, command, meter_kw, message):
    meter_kw = dict(meter_kw)  # shared by the parametrized cases: never mutate it
    image = meter_kw.pop("image", None)
    if isinstance(message, dict):
        message = message["check" if command == "check" else "read"]
    with PtyMeter(image, **meter_kw) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "out.file"
        argv = [command, "--config", str(config)]
        if command != "check":
            argv += ["--seconds", "1", "-o", str(out)]
        assert cli.main(argv) == 1
        SerialPort(meter.path).close()  # released
    assert last_err(capsys) == f"mcp39f: error: {meter.path}: {message}"
    assert not out.exists()
    assert meter.writes() == []  # a failed start never writes N


@pytest.mark.parametrize("command", ["read", "capture", "check"])
def test_a_missing_port_is_exit_1_with_the_port_error(tmp_path, capsys, command):
    missing = str(tmp_path / "ttyACM9")
    with pytest.raises(PortNotFoundError) as oracle:  # troubleshooting.md: not_found
        SerialPort(missing)
    config = config_for(tmp_path, missing)
    out = tmp_path / "out.file"
    argv = [command, "--config", str(config)]
    if command != "check":
        argv += ["--seconds", "1", "-o", str(out)]
    assert cli.main(argv) == 1
    assert last_err(capsys) == f"mcp39f: error: {oracle.value}"
    assert not out.exists()


# --------------------------------------------------------------------------- check


# M1's `now:` lines below in register units (docs/protocol.md, frames A and B: 0.1 V,
# 1 mHz, 2^-15, 0.1 mA, 0.01 W, var and VA per LSB).
M1_IMAGE_REGS = Regs(
    status=0x00F0,
    version=0xFB20,
    voltage=2282,
    frequency=49_971,
    pf=(16_637, 16_384),
    current=(1_730, 1_563),
    power=(2_004, 1_783),
    reactive=(692, 653),
    apparent=(3_947, 3_566),
)

# docs/hardware-testing.md, M1, line for line (the port is the pty's).
M1_LINES = "".join(
    line + "\n"
    for line in (
        "port {port}: MCP39F511N (ID 0x03), version 0xfb20, accumulation N 4 "
        "(a result every 16 line cycles)",
        "system configuration 0x1b000000, event configuration 0x10000000, status 0x00f0 "
        "(flags: none)",
        "calibration targets (register units): voltage 2200, line frequency 50000",
        "  channel 1: current 50000, active power 110000, reactive power 95263, "
        "range 0x00130c12, apparent power divisor 3",
        "  channel 2: current 50000, active power 110000, reactive power 95263, "
        "range 0x00130c00, apparent power divisor 3",
        "now: 228.2 V, 49.971 Hz",
        "  channel 1: 0.173 A, 20.04 W, 6.92 var, 39.47 VA, power factor 0.5077209473",
        "  channel 2: 0.1563 A, 17.83 W, 6.53 var, 35.66 VA, power factor 0.5",
        "check: ok",
    )
)


def m1_image() -> bytearray:
    """The bench dump (data/dump.json) under frames A and B of M1's 'now' values."""
    image = bytearray(0x100)
    for address, value in json.loads((DATA_DIR / "dump.json").read_text()).items():
        image[int(address, 16)] = value
    image[0x0002:0x0022] = M1_IMAGE_REGS.frame_a()
    image[0x0022:0x002E] = M1_IMAGE_REGS.frame_b()
    return image


def test_check_prints_the_lines_of_docs_hardware_testing_m1(tmp_path, capsys):
    with PtyMeter(m1_image()) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 0
    assert capsys.readouterr().out == M1_LINES.format(port=meter.path)
    # docs/protocol.md, "Requests" and "Calibration targets": the probe, the calibration
    # reads, then frame A at once followed by frame B.
    check_requests(bytes(meter.received))


def test_check_shows_the_flags_set(tmp_path, capsys):
    image = m1_image()
    image[0x0002:0x0004] = struct.pack("<H", 0x14F2)  # VSURGE, EVENT1, AC_STATUS + signs
    with PtyMeter(image) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 0
    second = capsys.readouterr().out.splitlines()[1]
    assert second.endswith("status 0x14f2 (flags: VSURGE, EVENT1, AC_STATUS)")


def test_check_shows_undocumented_bits_by_number(tmp_path, capsys):
    image = m1_image()
    image[0x0002:0x0004] = struct.pack("<H", 0xA0F1)  # VSAG, BIT13, BIT15 + signs
    with PtyMeter(image) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 0
    second = capsys.readouterr().out.splitlines()[1]
    assert second.endswith("status 0xa0f1 (flags: VSAG, BIT13, BIT15)")


def test_check_prints_values_as_the_rich_format_does(tmp_path, capsys):
    """architecture.md: %.10g, with .0 added to an integral value."""
    regs = M1_IMAGE_REGS.with_(
        status=0x00B0,  # P1, Q1, Q2 positive; P2 negative
        voltage=2300,
        frequency=50_000,
        pf=(16_384, -32_768),
        current=(10_000, 0),
        power=(2_000, 1),
        reactive=(0, 100),
        apparent=(2_000, 0),
    )
    image = m1_image()
    image[0x0002:0x0022] = regs.frame_a()
    image[0x0022:0x002E] = regs.frame_b()
    with PtyMeter(image) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1] == (
        "system configuration 0x1b000000, event configuration 0x10000000, status 0x00b0 "
        "(flags: none)"
    )
    assert out[-4:] == [
        "now: 230.0 V, 50.0 Hz",
        "  channel 1: 1.0 A, 20.0 W, 0.0 var, 20.0 VA, power factor 0.5",
        "  channel 2: 0.0 A, -0.01 W, 1.0 var, 0.0 VA, power factor -1.0",
        "check: ok",
    ]


def test_check_scales_with_the_configured_resolution(tmp_path, capsys):
    """Another board's resolution, 10 mV, 10 uA and 0.1 mW (configuration.md: the config's,
    consistent with the divisors 3, so `check: ok`; f and PF fixed by the chip, not
    configured). Each value is its register times it, P and Q negative when their sign bit
    is clear (output-formats.md): digits past the ADM00706's in every scaled field, a
    negative var, a negative W beside a positive VA, and a PF under 0.1 with 10 significant
    digits, not 10 decimals (architecture.md, %.10g)."""
    regs = M1_IMAGE_REGS.with_(
        status=0x0090,  # P1 and Q2 positive; Q1 (capacitive) and P2 (export) negative
        voltage=23_017,
        frequency=50_012,
        pf=(1_009, -16_490),
        current=(8_471, 17_303),
        power=(6_003, 200_412),
        reactive=(194_885, 69_213),
        apparent=(194_977, 398_263),
    )
    image = m1_image()
    image[0x0002:0x0022] = regs.frame_a()
    image[0x0022:0x002E] = regs.frame_b()
    resolution = {"voltage_v": 0.01, "current_a": 0.00001, "power_w": 0.0001}
    with PtyMeter(image) as meter:
        config = config_for(tmp_path, meter.path, resolution=resolution)
        assert cli.main(["check", "--config", str(config)]) == 0
    assert capsys.readouterr().out.splitlines()[-4:] == [
        "now: 230.17 V, 50.012 Hz",
        "  channel 1: 0.08471 A, 0.6003 W, -19.4885 var, 19.4977 VA, power factor 0.03079223633",
        "  channel 2: 0.17303 A, -20.0412 W, 6.9213 var, 39.8263 VA, power factor -0.5032348633",
        "check: ok",
    ]


def test_check_refuses_a_resolution_that_contradicts_the_divisors(tmp_path, capsys):
    with PtyMeter(m1_image()) as meter:
        config = config_for(
            tmp_path,
            meter.path,
            resolution={"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.02},
        )
        assert cli.main(["check", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    assert out[-2:] == [
        "units: channel 1: voltage_v x current_a x 10^3 (the chip's apparent power divisor) is "
        "0.01, the config's power_w is 0.02",
        "units: channel 2: voltage_v x current_a x 10^3 (the chip's apparent power divisor) is "
        "0.01, the config's power_w is 0.02",
    ]
    assert "check: ok" not in captured.out
    assert captured.err.splitlines()[-1] == (
        f"mcp39f: error: the resolution in {config} contradicts the chip's configuration: "
        "see docs/configuration.md"
    )


def test_check_flags_one_channel_whose_divisor_differs(tmp_path, capsys):
    image = m1_image()
    image[0x009E:0x00A0] = struct.pack("<H", 2)
    with PtyMeter(image) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 1
    units = [x for x in capsys.readouterr().out.splitlines() if x.startswith("units:")]
    assert units == [
        "units: channel 2: voltage_v x current_a x 10^2 (the chip's apparent power divisor) is "
        "0.001, the config's power_w is 0.01"
    ]


def _m1_at(n: int) -> bytearray:
    image = m1_image()
    image[0x00A8:0x00AA] = n.to_bytes(2, "little")  # N, u16 little-endian
    return image


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_check_never_writes_whatever_the_chips_n(tmp_path, capsys, n):
    """ADR 0024 A1: check stays read-only; its N line as for N=4 (M1)."""
    with PtyMeter(_m1_at(n)) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 0
    first = (
        f"port {meter.path}: MCP39F511N (ID 0x03), version 0xfb20, accumulation N {n} "
        f"(a result every {2**n} line cycles)"
    )
    lines = M1_LINES.format(port=meter.path).splitlines()
    assert capsys.readouterr().out.splitlines() == [first, *lines[1:]]
    check_requests(bytes(meter.received))
    assert meter.writes() == [] and meter.accumulation_n() == n


@pytest.mark.parametrize("n", [5, 255, 0xFFFF])
def test_check_of_a_chip_n_outside_0_to_4_prints_it_then_exits_1(tmp_path, capsys, n):
    """ADR 0024 A1: the N line says a run refuses to start, the rest is printed, then
    exit 1 with the error naming N; nothing written."""
    with PtyMeter(_m1_at(n)) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    first = (
        f"port {meter.path}: MCP39F511N (ID 0x03), version 0xfb20, accumulation N {n} "
        "(not validated: a run refuses to start)"
    )
    lines = M1_LINES.format(port=meter.path).splitlines()
    assert captured.out.splitlines() == [first, *lines[1:-1]]  # everything but "check: ok"
    assert captured.err.splitlines()[-1] == (
        f"mcp39f: error: {meter.path}: the chip's accumulation interval parameter is {n}: "
        "not 0..4 (cut the board's mains to reload the value of its flash)"
    )
    check_requests(bytes(meter.received))
    assert meter.writes() == [] and meter.accumulation_n() == n


def test_check_reports_a_units_mismatch_before_an_n_outside_0_to_4(tmp_path, capsys):
    with PtyMeter(_m1_at(5)) as meter:
        config = config_for(
            tmp_path,
            meter.path,
            resolution={"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.02},
        )
        assert cli.main(["check", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    assert out[0].endswith("accumulation N 5 (not validated: a run refuses to start)")
    assert [x for x in out if x.startswith("units:")] == out[-2:] and len(out) == 10
    errors = [x for x in captured.err.splitlines() if x.startswith("mcp39f: error: ")]
    assert errors == [
        f"mcp39f: error: the resolution in {config} contradicts the chip's configuration: "
        "see docs/configuration.md"
    ]
    assert meter.writes() == []


# --------------------------------------------------------------------------- read


def test_read_writes_run_rows_and_summary(tmp_path):
    """Without -s (ADR 0024 A1: N=0), the chip at its factory N=4: the run writes 0 at
    its start; the run record's meter shows the N in force and the read-back's
    configuration words, the probe's version and status."""
    image = make_image(Regs(status=0x0CF0, version=0xFB22), system_configuration=0x1B000001)
    with PtyMeter(
        image, plan=Plan(results=lambda k: Regs(status=0x0CF0, version=0xFB22).nth(k // 8))
    ) as meter:
        code, out = read_run(tmp_path, meter, seconds="1.2")
    assert code == 0
    text = out.read_text()
    assert text.endswith("\n")
    lines = text.splitlines()
    recs = records(lines)
    assert recs[0]["record"] == "run" and recs[-1]["record"] == "summary"
    assert [r["record"] for r in recs].count("summary") == 1
    assert recs[-1]["end_reason"] == "seconds"
    assert recs[0]["meter"] == {
        "model": "MCP39F511N",
        "id": 3,
        "version": "0xfb22",
        "accumulation_n": 0,
        "system_configuration": "0x1b000001",
        "event_configuration": "0x00000420",
        "status": "0x0cf0",
        "status_flags": ["EVENT1", "EVENT2"],
    }
    stamps = [t_us(x) for x in lines]
    assert stamps == sorted(stamps)
    seqs = by_seq(recs)
    assert sorted(seqs) == list(range(len(seqs))) and len(seqs) >= 3
    for group in seqs.values():
        assert [r["series"] for r in group] == series_order()
        assert len({r["t"] for r in group}) == 1
    s = recs[-1]
    assert_sparse_sorted(s)
    assert s["polls"]["failed"] == {}
    # No status_changed: the run's status words equal the probe's. The start's write is
    # carried by the first reading; a loaded host may stall.
    assert s["events"]["accumulation_n_set"] == 1
    assert set(s["events"]) <= {"accumulation_n_set", "polling_stalled"}
    assert kinds(recs)[1] == "event:accumulation_n_set"
    assert s["rows"] == s["values"]["emitted"] == 12 * len(seqs)
    # Every poll on the wire reached the summary (the readings queued at the end too),
    # and every frame B read gave a row.
    polls = run_requests(bytes(meter.received), written=0)
    assert s["polls"]["total"] == polls.count(A_REQUEST) == meter.n_a - 1
    assert (
        polls.count(B_REQUEST) == meter.n_b == s["results"]["changed"] + s["results"]["unchanged"]
    )


def test_the_poll_in_flight_at_the_end_is_in_the_summary(tmp_path):
    """The reader is stopped, then what it still held is fed: with every reply 40 ms
    late a poll is always in flight when the run ends, and it reaches the summary."""
    with PtyMeter(plan=Plan(results=changing(), delay_s=0.04)) as meter:
        code, out = read_run(tmp_path, meter, seconds="0.6")
    assert code == 0
    s = records(out.read_text().splitlines())[-1]
    assert s["end_reason"] == "seconds" and s["polls"]["failed"] == {}
    polls = run_requests(bytes(meter.received), written=0)
    assert s["polls"]["total"] == polls.count(A_REQUEST) == meter.n_a - 1


def test_a_steady_input_keeps_the_devices_rate_with_unchanged_rows(tmp_path):
    """output-formats.md: when nothing changed for k result periods plus two polls after
    the last change, the registers are read again and emitted UNCHANGED: a steady input
    keeps the device's rate (a result every 320 ms at 50 Hz at N=4: -s 3, no write;
    the rate pinned on the requests the pty received, the rows being 1/3 s buckets)."""
    with PtyMeter() as meter:  # the registers never change
        code, out = read_run(tmp_path, meter, "-s", "3", seconds="1.5")
    assert code == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    assert recs[0]["meter"]["accumulation_n"] == 4
    rows = measurements(recs)
    assert rows and {tuple(r["flags"]) for r in rows} == {("UNCHANGED",)}
    s = recs[-1]
    unchanged = s["results"]["unchanged"]
    assert s["results"]["changed"] == 0 and 2 <= unchanged <= 5, unchanged
    assert s["values"] == {"emitted": 12 * unchanged, "flagged": {"UNCHANGED": 12 * unchanged}}
    assert sum(r["n"] for r in rows if r["quantity"] == "voltage") == unchanged
    polls = run_requests(bytes(meter.received))
    assert polls.count(B_REQUEST) == unchanged  # the registers read again, once per result
    b_times = [r.t_recv for r in meter.requests if (r.address, r.count) == FRAME_B]
    gaps = [b - a for a, b in zip(b_times, b_times[1:])]
    assert gaps and all(220 * MS <= gap <= 420 * MS for gap in gaps), gaps  # 320 ms, late polls


def test_a_live_run_compares_its_first_poll_with_the_probes_status(tmp_path):
    """output-formats.md, status_changed: a live run's first valid poll is compared with
    the probe's status (the run record's meter.status). Without -s the start wrote N=0:
    the first reading carries that event first (ADR 0024 A1), then status_changed."""

    def shown(k: int) -> Regs:  # the probe reads frame A first (k = 0): no flag set then
        return Regs(status=0x00F0) if k == 0 else Regs(status=0x00F2).nth(k // 8)

    with PtyMeter(plan=Plan(results=shown)) as meter:
        code, out = read_run(tmp_path, meter, seconds="0.6")
    assert code == 0
    recs = records(out.read_text().splitlines())
    assert recs[0]["meter"]["status"] == "0x00f0" and recs[0]["meter"]["status_flags"] == []
    changed = events(recs, "status_changed")
    assert [{k: e[k] for k in ("status", "set", "cleared")} for e in changed] == [
        {"status": "0x00f2", "set": ["VSURGE"], "cleared": []}
    ]
    # Both with the first valid poll (the baseline).
    assert kinds(recs)[1:3] == ["event:accumulation_n_set", "event:status_changed"]
    assert recs[1]["t"] == recs[2]["t"]


def test_read_values_are_the_registers_served(tmp_path):
    """Every row holds the values of a result served, in order; at N=0 (no -s) a result
    may be lost only where a new segment starts (ADR 0024's loss rule on a busy host)."""
    served = [Regs().nth(k) for k in range(40)]
    with PtyMeter(plan=Plan(results=lambda k: served[min(k // 8, 39)])) as meter:
        code, out = read_run(tmp_path, meter, seconds="1")
    assert code == 0
    lines = out.read_text().splitlines()
    rows = [(x, json.loads(x)) for x in lines if '"record":"measurement"' in x]
    assert rows
    index = segment = None
    for seq in sorted({r["seq"] for _, r in rows}):
        group = [(x, r) for x, r in rows if r["seq"] == seq]
        k = round(Fraction(value_text(group[0][0])) * 10) - Regs().voltage  # served[k]
        new = int({tuple(r["flags"]) for _, r in group} == {()})  # else UNCHANGED
        if index is not None:
            if group[0][1]["segment"] == segment:
                # A new result is the next one served; an UNCHANGED row repeats the last.
                assert k == index + new, (seq, k, index)
            else:  # a new segment: a result may have been lost
                assert k >= index + new, (seq, k, index)
        index, segment = k, group[0][1]["segment"]
        for line, rec in group:
            assert_value(value_text(line), expected_values(served[k])[series_key(rec["series"])])
    assert index >= 3


def test_read_legacy_streams_one_line_per_result(tmp_path, monkeypatch):
    # A reply later than 100 ms (a busy host) stays an answer: each frame B served is a row.
    monkeypatch.setattr(cli, "SerialPort", lambda path: SerialPort(path, reply_timeout_s=10))
    with PtyMeter(plan=Plan(results=changing())) as meter:
        code, out = read_run(
            tmp_path, meter, "--format", "legacy", "--channels", "m0.ch2", seconds="1"
        )
    assert code == 0
    lines = [line.split(" ; ") for line in out.read_text().splitlines()]
    assert len(lines) >= 3
    assert all(len(t.split(".")[1]) == 6 and len(ma.split(".")[1]) == 4 for t, ma in lines)
    # Channel 2's current (0x0012, u32) in the frame A (from 0x0002) before each frame B.
    served, shown = [], None
    for request in meter.requests:
        if (request.address, request.count) == FRAME_A:
            shown = int.from_bytes(request.reply[2 + 16 : 2 + 20], "little")
        elif (request.address, request.count) == FRAME_B:
            served.append(shown)
    assert [Fraction(ma) * 10 for _, ma in lines] == served  # 0.1 mA per LSB


def _slow_consumer(monkeypatch, queue_size: int = 2, feed_s: float = 0.1) -> None:
    """The reader's queue holds ``queue_size`` readings and each reading takes ``feed_s``
    to be fed: the reader, polling every 20 ms, keeps dropping readings."""
    real_feed = Pipeline.feed

    def slow_feed(self, reading):
        time.sleep(feed_s)
        return real_feed(self, reading)

    monkeypatch.setattr(Pipeline, "feed", slow_feed)
    monkeypatch.setattr(cli, "ThreadedReader", lambda poller: ThreadedReader(poller, queue_size))


def test_the_readings_the_reader_drops_are_reported(tmp_path, monkeypatch):
    """output-formats.md, queue_overflow: the reader's queue was full and readings were
    dropped; summary queue.dropped_readings."""
    _slow_consumer(monkeypatch)
    with PtyMeter(plan=Plan(results=changing())) as meter:
        code, out = read_run(tmp_path, meter, seconds="1")
    assert code == 0
    recs = records(out.read_text().splitlines())
    overflow = events(recs, "queue_overflow")
    assert overflow, "no queue_overflow event"
    s = recs[-1]
    assert s["events"]["queue_overflow"] == len(overflow)
    assert s["queue"]["dropped_readings"] >= sum(e["readings"] for e in overflow) > 0
    polls = run_requests(bytes(meter.received), written=0).count(A_REQUEST)
    assert s["polls"]["total"] + s["queue"]["dropped_readings"] <= polls


def test_every_reading_the_reader_dropped_is_in_the_summary(tmp_path, monkeypatch):
    """output-formats.md, queue_overflow: a drop with no valid poll after it is in the
    summary only. Every poll on the wire is a reading fed to the pipeline or a reading
    dropped, the drops after the last reading taken from the queue included."""
    _slow_consumer(monkeypatch)
    with PtyMeter(plan=Plan(results=changing())) as meter:
        code, out = read_run(tmp_path, meter, seconds="1")
    assert code == 0
    s = records(out.read_text().splitlines())[-1]
    polls = run_requests(bytes(meter.received), written=0).count(A_REQUEST)
    fed, dropped = s["polls"]["total"], s["queue"]["dropped_readings"]
    assert fed + dropped == polls, f"{fed} fed + {dropped} dropped, {polls} polls"


def test_read_to_stdout(tmp_path, capfd):
    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        assert cli.main(["read", "--config", str(config), "--seconds", "0.6"]) == 0
    out = capfd.readouterr().out.splitlines()
    assert json.loads(out[0])["record"] == "run" and json.loads(out[-1])["record"] == "summary"


@pytest.mark.parametrize(
    ("where", "rows_per_s"),
    [("between-polls", "3"), ("waiting-for-a-reply", "3"), ("waiting-for-a-reply", None)],
    ids=["between-polls-n4", "waiting-for-a-reply-n4", "waiting-for-a-reply-n0"],
)
def test_a_port_lost_mid_run_ends_with_port_lost_and_exit_1(tmp_path, capsys, where, rows_per_s):
    """At N=4 (-s 3, no write) frame A number 20 is a poll without a change; at N=0 (no
    -s) the run writes 0 first and the guard may read N in any poll: there only the
    unplug instead of an answer is pinned."""
    if where == "between-polls":  # the tty hung up while the poller sleeps to its next tick
        plan = Plan(results=changing(), unplug_after_a=20)
    else:  # hung up instead of an answer
        plan = Plan(results=changing(), a={20: "unplug"})
    extra = [] if rows_per_s is None else ["-s", rows_per_s]
    with PtyMeter(plan=plan) as meter:
        code, out = read_run(tmp_path, meter, *extra, seconds="5")
    assert code == 1
    recs = records(out.read_text().splitlines())
    assert recs[-1]["record"] == "summary" and recs[-1]["end_reason"] == "port_lost"
    err = capsys.readouterr().err.splitlines()[-1]
    assert err.startswith(f"mcp39f: error: {meter.path}: request failed: ")
    assert err.endswith(f" ({HINT_LOST})")
    # Nothing but whole requests before the loss; every poll answered before it is in the
    # summary (the frame A of 'waiting-for-a-reply' was received, never answered).
    polls = run_requests(bytes(meter.received), written=0 if rows_per_s is None else None)
    assert meter.n_a == 21 and polls.count(A_REQUEST) == 20
    answered = 20 if where == "between-polls" else 19
    assert recs[-1]["polls"]["total"] == answered
    assert recs[-1]["polls"]["failed"] == {}


def test_capture_with_a_lost_port_is_exit_1(tmp_path, capsys):
    with PtyMeter(plan=Plan(a={10: "unplug"})) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "cap.jsonl"
        assert cli.main(["capture", "--config", str(config), "--seconds", "5", "-o", str(out)]) == 1
    err = capsys.readouterr().err.splitlines()
    assert any(x.startswith(f"mcp39f: error: {meter.path}: request failed: ") for x in err)
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    # The polls answered before the unplug (the 11th frame A, the probe's included) stay.
    assert sum(1 for r in lines if (r["addr"], r["count"]) == FRAME_A) >= 9
    # The probe's configuration read first, the start's write of N=0 and its read-back
    # (ADR 0024 A1, no -s), then one line per read of the polls, in order; the read the
    # unplug cut off has none.
    polls = run_requests(bytes(meter.received), written=0)
    assert polls[-1] == A_REQUEST
    assert [line_request(r) for r in lines] == [
        CONFIGURATION_REQUEST,
        accumulation_write(0),
        CONFIGURATION_REQUEST,
        *polls[:-1],
    ]


# --------------------------------------------------------------------------- capture, replay


def test_capture_writes_one_line_per_read_and_replays_to_the_results(tmp_path):
    """At N=4 (-s 3 picks it: no write; test_mcp39f_run_start.py has the N=0 twin)."""
    served = [Regs().nth(k) for k in range(30)]
    with PtyMeter(plan=Plan(results=lambda k: served[min(k // 8, 29)])) as meter:
        config = config_for(tmp_path, meter.path)
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "1", "-o", str(capture)]
        assert cli.main([*argv, "-s", "3"]) == 0
    lines = capture.read_text().splitlines()
    recs = [json.loads(x) for x in lines]
    assert all(list(r) == ["addr", "count", "t_send", "t_done", "reply"] for r in recs)
    # The probe's configuration read (ADR 0024: the capture's N), then one line per
    # request of the polls on the wire, in order.
    polls = run_requests(bytes(meter.received))
    assert [read_request(r["addr"], r["count"]) for r in recs] == [CONFIGURATION_REQUEST, *polls]
    assert recs[0]["reply"] == meter.requests[1].reply.hex() == configuration_reply(4).hex()
    poll_reads = [r for r in recs if (r["addr"], r["count"]) in (FRAME_A, FRAME_B)]
    assert len(poll_reads) >= 40
    assert all(r["t_send"] < r["t_done"] for r in recs)
    dones = [r["t_done"] for r in poll_reads]
    assert dones == sorted(dones)
    # Each logged reply is what the meter answered, in order.
    answered = [r.reply.hex() for r in meter.requests if (r.address, r.count) in (FRAME_A, FRAME_B)]
    assert [r["reply"] for r in poll_reads] == answered[-len(poll_reads) :]
    out = tmp_path / "replayed.ndjson"
    assert (
        cli.main(
            ["replay", str(capture), "--config", str(config), "--start", "100", "-o", str(out)]
        )
        == 0
    )
    replayed = records(out.read_text().splitlines())
    assert replayed[0]["meter"] is None
    seqs = by_seq(replayed)
    assert len(seqs) >= 3 and replayed[-1]["polls"]["failed"] == {}
    changed = [g for _, g in sorted(seqs.items()) if g[0]["flags"] == []]
    voltages = [g[0]["value"] for g in changed]
    assert len(voltages) >= 3
    assert all(round((b - a) * 10) == 1 for a, b in zip(voltages, voltages[1:]))  # none missed


def test_capture_logs_only_the_reads_of_its_polls(tmp_path):
    """output-formats.md, Capture, and ADR 0024 ("Captures"): the first line is the probe's
    configuration read (the run's N), then frames A and B of the polls; the probe's ID
    probe and frame A are not in the file. At N=4 (-s 3: the chip holds it, no write;
    the head of a run that writes in test_mcp39f_run_start.py)."""

    def shown(k: int) -> Regs:  # the probe's frame A (k = 0) shows a result of its own
        return Regs().nth(99) if k == 0 else Regs().nth(1 + k // 8)

    image = make_image(system_configuration=0x1B000003, event_configuration=0x10000420)
    with PtyMeter(image, plan=Plan(results=shown)) as meter:
        config = config_for(tmp_path, meter.path)
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "0.8", "-o", str(capture)]
        assert cli.main([*argv, "-s", "3"]) == 0
    recs = [json.loads(x) for x in capture.read_text().splitlines()]
    head, polls = recs[0], recs[1:]
    assert (head["addr"], head["count"]) == CONFIGURATION
    probe_read = meter.requests[1]  # after the lone 5A: what the probe was answered
    assert (probe_read.address, probe_read.count) == CONFIGURATION
    assert head["reply"] == probe_read.reply.hex()
    served = configuration_reply(4, system_configuration=0x1B000003, event_configuration=0x10000420)
    assert head["reply"] == served.hex()
    assert head["t_send"] < head["t_done"]
    assert head["t_done"] <= polls[0]["t_send"]
    assert {(r["addr"], r["count"]) for r in polls} == {FRAME_A, FRAME_B}
    a_lines = [r for r in polls if (r["addr"], r["count"]) == FRAME_A]
    b_lines = [r for r in polls if (r["addr"], r["count"]) == FRAME_B]
    assert len(a_lines) == meter.n_a - 1  # every frame A but the probe's
    assert len(b_lines) == meter.n_b
    assert polls[0]["addr"] == 2
    assert polls[0]["reply"] == ack_reply(Regs().nth(1).frame_a()).hex()  # the first poll's
    assert ack_reply(Regs().nth(99).frame_a()).hex() not in {r["reply"] for r in recs}
    assert [read_request(r["addr"], r["count"]) for r in polls] == run_requests(
        bytes(meter.received)
    )


def test_capture_logs_the_failed_reads_with_what_came(tmp_path):
    """output-formats.md, Capture: every read of the polls, ``reply`` the raw bytes
    received (empty when nothing came); its replay reports the same failures. At N=4
    (-s 3), where a single failed poll loses nothing (polls_failed)."""
    plan = Plan(results=changing(), a={6: "silent", 9: "nak"}, b={1: "silent"})
    with PtyMeter(plan=plan) as meter:
        config = config_for(tmp_path, meter.path)
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "1", "-o", str(capture)]
        assert cli.main([*argv, "-s", "3"]) == 0
    head, *recs = [json.loads(x) for x in capture.read_text().splitlines()]
    polls = run_requests(bytes(meter.received))
    assert [read_request(r["addr"], r["count"]) for r in recs] == polls
    reads = [r for r in meter.requests if r.kind == "read"]
    assert (head["addr"], head["count"]) == CONFIGURATION  # the probe's (ADR 0024)
    assert head["reply"] == reads[0].reply.hex()
    served = reads[2:]  # after the probe's two
    assert [r["reply"] for r in recs] == [r.reply.hex() for r in served]
    a_lines = [r for r in recs if (r["addr"], r["count"]) == FRAME_A]
    b_lines = [r for r in recs if (r["addr"], r["count"]) == FRAME_B]
    assert (a_lines[5]["reply"], a_lines[8]["reply"], b_lines[1]["reply"]) == ("", "15", "")
    assert all(r["t_done"] - r["t_send"] >= 100_000_000 for r in (a_lines[5], b_lines[1]))
    out = tmp_path / "replayed.ndjson"
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 0
    replayed = records(out.read_text().splitlines())
    reported = [e for e in events(replayed) if e["event"] != "polling_stalled"]  # host load
    assert [(e["event"], e["polls_failed"], e["reasons"]) for e in reported] == [
        ("polls_failed", 1, {"timeout": 1}),
        ("polls_failed", 1, {"nak": 1}),
        ("polls_failed", 1, {"timeout": 1}),
    ]
    s = replayed[-1]
    assert s["polls"]["total"] == len(a_lines)
    assert s["polls"]["failed"] == {"nak": 1, "timeout": 2}
    assert s["polls"]["frame_b_failed"] == 1


@pytest.mark.parametrize("rows_per_s", [None, "3"], ids=["n0", "n4"])
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_ends_capture_early_with_its_lines_kept(tmp_path, sig, rows_per_s):
    """architecture.md, CLI: SIGINT/SIGTERM end ``capture`` early: exit 0, the lines
    written kept (each complete, the last one included), the end log line on stderr.
    ``--seconds 600``: a capture that ignores the signal fails the bounded wait. Without
    -s the head holds the start's write of N=0 and its read-back (ADR 0024 A1)."""
    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "600", "-o", str(out)]
        if rows_per_s is not None:
            argv += ["-s", rows_per_s]
        with CliChild(*argv) as child:
            wait_for(lambda: out.exists() and b"\n" in out.read_bytes(), 30, "the first lines")
            child.signal_group(sig)
            assert child.wait(20) == 0, child.stderr
    text = out.read_text()
    assert text.endswith("\n")  # the last line complete
    recs = [json.loads(x) for x in text.splitlines()]
    written = 0 if rows_per_s is None else None
    head = [CONFIGURATION_REQUEST]
    if written is not None:
        head += [accumulation_write(written), CONFIGURATION_REQUEST]
        assert list(recs[1]) == ["addr", "count", "write", "t_send", "t_done", "reply"]
    reads = [r for k, r in enumerate(recs) if not (written is not None and k == 1)]
    assert reads and all(list(r) == ["addr", "count", "t_send", "t_done", "reply"] for r in reads)
    # The probe's configuration read (and the start's write, read back), then every read
    # of the polls made before the end, in order, none cut.
    assert [line_request(r) for r in recs] == [
        *head,
        *run_requests(bytes(meter.received), written=written),
    ]
    err = child.stderr.decode().splitlines()
    assert len(err) == 1, err
    end = re.fullmatch(
        rf"mcp39f: INFO: captured (\d+) polls \(\d+ results, \d+ failed\) to {re.escape(str(out))}",
        err[0],
    )
    assert end, err[0]
    assert int(end.group(1)) == sum(1 for r in recs if (r["addr"], r["count"]) == FRAME_A)


def test_replay_of_the_60_s_bench_capture_matches_an_independent_decode(tmp_path):
    first, results = fixture_results()
    assert len(results) == 187  # data/README.md, counted by an independent script
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    start = "1794839268.646695"
    argv = [
        "replay",
        str(DATA_DIR / "poll-p20ms-60s.jsonl"),
        "--config",
        str(config),
        "--start",
        start,
        "-o",
        str(out),
    ]
    assert cli.main(argv) == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    rows = [(x, r) for x, r in zip(lines, recs) if r["record"] == "measurement"]
    assert len(rows) == 187 * 12
    start_ns = 1_794_839_268_646_695_000
    for k, (t_done, regs) in enumerate(results):
        group = rows[12 * k : 12 * k + 12]
        exact = expected_values(regs)
        assert [r["series"] for _, r in group] == series_order()
        for line, rec in group:
            assert rec["seq"] == k and rec["segment"] == 0 and rec["flags"] == []
            assert t_us(line) == us_of(start_ns + t_done - first)
            assert_value(line.split('"value":')[1].split(",")[0], exact[series_key(rec["series"])])
    assert t_us(lines[0]) == us_of(start_ns)
    assert_sparse_sorted(recs[-1])
    body = {k: recs[-1][k] for k in list(recs[-1])[4:]}
    assert body == {
        "end_reason": "eof",
        "polls": {"total": 3001, "valid": 3001, "failed": {}, "frame_b_failed": 0},
        "results": {"changed": 187, "unchanged": 0, "baselines": 1, "segments": 1},
        "values": {"emitted": 2244, "flagged": {}},
        "rows": 2244,
        "events": {},
        "queue": {"dropped_readings": 0},
        "silences": 0,
        "timing": {"shifted_segments": 0, "shifted_ns": 0},
    }


def test_replay_of_the_5_s_capture_in_legacy(tmp_path):
    config = write_config(tmp_path, device())
    out = tmp_path / "out.txt"
    argv = [
        "replay",
        str(DATA_DIR / "poll-short5s.jsonl"),
        "--config",
        str(config),
        "--format",
        "legacy",
        "--channels",
        "m0.ch1",
        "-o",
        str(out),
    ]
    assert cli.main(argv) == 0
    lines = out.read_text().splitlines()
    assert len(lines) == 16
    assert all(" ; " in x for x in lines)


def test_replay_of_the_5_s_bench_capture_matches_an_independent_decode(tmp_path):
    """A capture made before ADR 0024 (no configuration read): N=4 without the guard,
    today's output literally (data/README.md: 251 frames A, 16 results, all valid)."""
    first, results = fixture_results("poll-short5s.jsonl")
    assert len(results) == 16
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    argv = ["replay", str(DATA_DIR / "poll-short5s.jsonl"), "--config", str(config)]
    assert cli.main([*argv, "--start", "1794839268.000001", "-o", str(out)]) == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    rows = [(x, r) for x, r in zip(lines, recs) if r["record"] == "measurement"]
    assert len(rows) == 16 * 12
    for k, (t_done, regs) in enumerate(results):
        group = rows[12 * k : 12 * k + 12]
        exact = expected_values(regs)
        for line, rec in group:
            assert rec["seq"] == k and rec["segment"] == 0 and rec["flags"] == []
            assert t_us(line) == us_of(1_794_839_268_000_001_000 + t_done - first)
            assert_value(line.split('"value":')[1].split(",")[0], exact[series_key(rec["series"])])
    body = {k: recs[-1][k] for k in list(recs[-1])[4:]}
    assert body == {
        "end_reason": "eof",
        "polls": {"total": 251, "valid": 251, "failed": {}, "frame_b_failed": 0},
        "results": {"changed": 16, "unchanged": 0, "baselines": 1, "segments": 1},
        "values": {"emitted": 192, "flagged": {}},
        "rows": 192,
        "events": {},
        "queue": {"dropped_readings": 0},
        "silences": 0,
        "timing": {"shifted_segments": 0, "shifted_ns": 0},
    }


def _steady_n0_capture(head: bool) -> Cap:
    """N=0 (when the head says so): baseline, a result at +10 ms, then the same registers
    every 10 ms; at +50, +70 and +90 ms (the N=0 deadlines: the change + k x 20 ms + 2 x
    10 ms) the guard's configuration read and frame B follow the frame A."""
    cap = Cap(rtt=0)
    if head:
        cap.conf(T_CAP - 50 * MS, 0)
    cap.a(T_CAP, Regs())
    cap.ab(T_CAP + 10 * MS, Regs().nth(1), b_after=2 * MS)
    for k in range(2, 11):
        t = T_CAP + k * 10 * MS
        cap.a(t, Regs().nth(1))
        if k in (5, 7, 9):
            cap.conf(t + 2 * MS, 0).b(t + 4 * MS, Regs().nth(1))
    return cap


T_CAP = 9_000 * 10**9


@pytest.mark.parametrize("head", [True, False], ids=["n0-head", "no-head"])
def test_replay_takes_n_from_the_captures_head(tmp_path, head):
    """ADR 0024, "Captures": the head's configuration read gives N (here 0: UNCHANGED rows
    40, 60 and 80 ms after the change, the configuration lines read by the guard); a
    capture without one is N=4 (no deadline before 360 ms: those lines go unread)."""
    capture = _steady_n0_capture(head).write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    argv = ["replay", str(capture), "--config", str(config), "--start", "100", "-o", str(out)]
    assert cli.main(argv) == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    firsts = {}
    for line, rec in zip(lines, recs):
        if rec["record"] == "measurement":
            firsts.setdefault(rec["seq"], (t_us(line), tuple(rec["flags"])))
    change = 100_000_000 + 10_000  # us: --start + 10 ms
    if head:
        assert firsts == {
            0: (change, ()),
            1: (change + 40_000, ("UNCHANGED",)),
            2: (change + 60_000, ("UNCHANGED",)),
            3: (change + 80_000, ("UNCHANGED",)),
        }
    else:
        assert firsts == {0: (change, ())}
    s = recs[-1]
    assert s["polls"] == {"total": 11, "valid": 11, "failed": {}, "frame_b_failed": 0}
    assert s["results"]["unchanged"] == (3 if head else 0)


@pytest.mark.parametrize("n", [5, 255, 256])
def test_replay_refuses_a_head_n_outside_0_to_4(tmp_path, capsys, n):
    cap = Cap(rtt=0)
    cap.conf(T_CAP - 50 * MS, n)
    cap.a(T_CAP, Regs())
    capture = cap.write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 2
    assert last_err(capsys) == (
        f"mcp39f: error: {capture}: the capture's accumulation interval parameter is {n}: "
        "not 0..4"
    )


def test_replay_takes_the_run_starts_write_from_the_captures_head(tmp_path):
    """ADR 0024 A1: a head with the run start's write (4 -> 0, its lone ACK, read back):
    the run's first reading carries it (the event, segment 0, at that reading's time),
    and its settle gives no row until the first frame A sent 340 ms or more after the
    write's return (the head's line, not the first frame A)."""
    ack = T_CAP - 6 * MS
    cap = Cap(rtt=0)
    cap.conf(T_CAP - 9 * MS, 4).write_n(ack, 0).conf(T_CAP - 3 * MS, 0)
    for k in range(35):  # T_CAP .. +340 ms: a new result every 20 ms, inside the settle
        cap.a(T_CAP + k * 10 * MS, Regs().nth(k // 2))
    end = T_CAP + 340 * MS  # the first frame A sent at or after ack + 340 ms: no row
    cap.ab(end + 10 * MS, Regs().nth(40), b_after=2 * MS)
    cap.a(end + 20 * MS, Regs().nth(40))
    cap.ab(end + 30 * MS, Regs().nth(41), b_after=2 * MS)
    capture = cap.write(tmp_path / "cap.jsonl")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    argv = ["replay", str(capture), "--config", str(config), "--start", "100", "-o", str(out)]
    assert cli.main(argv) == 0
    lines = out.read_text().splitlines()
    recs = records(lines)
    assert [r["record"] for r in recs[:2]] == ["run", "event"]
    assert {k: recs[1][k] for k in list(recs[1])[1:]} == {
        "v": 1,
        "record": "event",
        "event": "accumulation_n_set",
        "device": "bench",
        "segment": 0,
        "n_found": 4,
        "n_set": 0,
        "detail": (
            "accumulation interval parameter N set to 0 (a result every 1 line cycles); "
            "the chip held 4"
        ),
    }
    assert t_us(lines[1]) == 100_000_000  # the first reading's time: --start
    firsts = {}
    for line, rec in zip(lines, recs):
        if rec["record"] == "measurement":
            firsts.setdefault(rec["seq"], (t_us(line), rec["segment"]))
    assert firsts == {0: (100_000_000 + 350_000, 0), 1: (100_000_000 + 370_000, 0)}
    s = recs[-1]
    assert s["polls"] == {"total": 38, "valid": 38, "failed": {}, "frame_b_failed": 0}
    assert s["results"] == {"changed": 2, "unchanged": 0, "baselines": 1, "segments": 1}
    assert s["events"] == {"accumulation_n_set": 1}


@pytest.mark.parametrize(("rows_per_s", "n"), [("3", 4), (None, 0)], ids=["n4", "n0"])
def test_a_steady_capture_logs_the_guards_reads_and_its_replay_reads_them(tmp_path, rows_per_s, n):
    """Before each UNCHANGED reading the guard reads N, logged right after the poll's
    frame A and before its frame B; the replay asks for them at the same places (no
    failed poll). N=4 through -s 3 (no write); N=0 without -s, after the start's write
    of 0 and its read-back (the head's three lines)."""
    with PtyMeter() as meter:  # the registers never change, the chip at N=4
        config = config_for(tmp_path, meter.path)
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "1.5", "-o", str(capture)]
        assert cli.main([*argv, *([] if rows_per_s is None else ["-s", rows_per_s])]) == 0
    lines = [json.loads(x) for x in capture.read_text().splitlines()]
    written = None if n == 4 else n
    head, recs = (lines[:1], lines[1:]) if written is None else (lines[:3], lines[3:])
    assert (head[0]["addr"], head[0]["count"]) == CONFIGURATION
    polls = run_requests(bytes(meter.received), written=written)
    assert [read_request(r["addr"], r["count"]) for r in recs] == polls
    reads = [(r["addr"], r["count"]) for r in recs]
    guard = [k for k, r in enumerate(reads) if r == CONFIGURATION]
    assert guard and len(guard) == reads.count(FRAME_B)
    for k in guard:  # frame A, the N read, frame B: one UNCHANGED reading each
        assert reads[k - 1] == FRAME_A and reads[k + 1] == FRAME_B
        assert recs[k]["reply"] == configuration_reply(n).hex()
    assert meter.writes() == ([] if written is None else [bytes([n, 0])])
    out = tmp_path / "replayed.ndjson"
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 0
    s = records(out.read_text().splitlines())[-1]
    assert s["polls"]["failed"] == {}
    assert s["results"]["unchanged"] == len(guard) and s["results"]["changed"] == 0


def test_a_capture_through_a_silence_logs_the_restorations_n_read_and_replays_alike(tmp_path):
    """At N=4 (-s 3): one restoration after four silent polls, the only N read."""
    plan = Plan(results=changing(), a={k: "silent" for k in range(10, 14)})
    with PtyMeter(plan=plan) as meter:
        config = config_for(tmp_path, meter.path)
        capture = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "1.2", "-o", str(capture)]
        assert cli.main([*argv, "-s", "3"]) == 0
    head, *recs = [json.loads(x) for x in capture.read_text().splitlines()]
    reads = [(r["addr"], r["count"]) for r in recs]
    guard = [k for k, r in enumerate(reads) if r == CONFIGURATION]
    assert len(guard) == 1  # the restoration, right after its frame A
    k = guard[0]
    assert reads[k - 1] == FRAME_A and [r["reply"] for r in recs[k - 5 : k - 1]] == [""] * 4
    assert [read_request(r["addr"], r["count"]) for r in recs] == run_requests(
        bytes(meter.received)
    )
    out = tmp_path / "replayed.ndjson"
    assert cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)]) == 0
    replayed = records(out.read_text().splitlines())
    found = [e["event"] for e in events(replayed) if e["event"] != "polling_stalled"]
    assert found == ["device_silent", "device_restored"]
    assert replayed[-1]["polls"]["failed"] == {"timeout": 4}


def test_replay_of_a_malformed_capture_is_exit_2(tmp_path, capsys):
    capture = tmp_path / "cap.jsonl"
    capture.write_text("garbage\n")
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    code = cli.main(["replay", str(capture), "--config", str(config), "-o", str(out)])
    assert code == 2
    assert last_err(capsys).startswith(
        f"mcp39f: error: {capture}: line 1: not a transaction record ("
    )


# --------------------------------------------------------------------------- signals


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_ends_read_with_its_summary(tmp_path, sig):
    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        with CliChild("read", "--config", str(config), "-o", str(out)) as child:
            wait_for(file_has(out, '"record":"measurement"'), 30, "the first row")
            child.signal_group(sig)
            assert child.wait(30) == 0, child.stderr
    recs = records(out.read_text().splitlines())
    assert recs[-1]["record"] == "summary" and recs[-1]["end_reason"] == "signal"
    assert [r["record"] for r in recs].count("summary") == 1
    stamps = [t_us(x) for x in out.read_text().splitlines()]
    assert stamps == sorted(stamps)
    # The poll in flight at the signal and the readings still queued reach the summary.
    polls = run_requests(bytes(meter.received), written=0)  # no -s: N=0 written first
    assert recs[-1]["polls"]["total"] == polls.count(A_REQUEST) == meter.n_a - 1


def test_the_end_report_goes_to_stderr(tmp_path):
    """At N=4 (-s 3: no write; a result every 8 polls of 20 ms, none UNCHANGED)."""
    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        done = run_cli(
            "read", "--config", str(config), "--seconds", "0.8", "-o", str(out), "-s", "3",
            timeout=60,
        )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert done.stdout == b""
    err = done.stderr.decode().splitlines()
    assert len(err) == 1 and err[0].startswith("mcp39f: INFO: bench: end seconds: polls ")
    # docs/hardware-testing.md, M2: the summary's counts, each in its place.
    report = re.fullmatch(
        r"mcp39f: INFO: bench: end seconds: polls (\d+) \(failed (\d+)\); results (\d+) "
        r"\(unchanged (\d+), segments (\d+)\); rows (\d+)",
        err[0],
    )
    assert report, err[0]
    s = records(out.read_text().splitlines())[-1]
    assert s["results"]["unchanged"] == 0 and s["polls"]["total"] >= 20
    assert [int(g) for g in report.groups()] == [
        s["polls"]["total"],
        s["polls"]["total"] - s["polls"]["valid"],
        s["results"]["changed"],
        s["results"]["unchanged"],
        s["results"]["segments"],
        s["rows"],
    ]


# --------------------------------------------------------------- exceptions once the output is open


class Boom(Exception):
    pass


def _fail_feed(monkeypatch, at: int, error: BaseException, out: Path, seen_open: list):
    real = Pipeline.feed
    calls = {"n": 0}

    def feed(self, reading):
        calls["n"] += 1
        if calls["n"] == at:
            seen_open.append(bool(open_fds_to(out)))  # positive control: open now
            raise error
        return real(self, reading)

    monkeypatch.setattr(Pipeline, "feed", feed)


def _assert_error_end(out: Path, info, error) -> list[dict]:
    assert info.value is error  # the first exception goes on
    assert open_fds_to(out) == []  # closed, while the traceback still pins the frames
    recs = records(out.read_text().splitlines())
    assert recs[0]["record"] == "run"
    assert recs[-1]["record"] == "summary" and recs[-1]["end_reason"] == "error"
    assert [r["record"] for r in recs].count("summary") == 1
    return recs


@pytest.mark.parametrize(
    "error", [Boom("in the pipeline"), KeyboardInterrupt()], ids=["exception", "keyboard-interrupt"]
)
def test_an_exception_in_replay_ends_with_an_error_summary(tmp_path, monkeypatch, error):
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    seen_open: list = []
    _fail_feed(monkeypatch, 400, error, out, seen_open)
    with pytest.raises(type(error)) as info:
        cli.main(
            [
                "replay",
                str(DATA_DIR / "poll-p20ms-60s.jsonl"),
                "--config",
                str(config),
                "-o",
                str(out),
            ]
        )
    assert seen_open == [True]
    recs = _assert_error_end(out, info, error)
    assert len(measurements(recs)) > 12  # the lines already written stay


@pytest.mark.parametrize(
    "error", [Boom("in the pipeline"), KeyboardInterrupt()], ids=["exception", "keyboard-interrupt"]
)
def test_an_exception_in_read_stops_the_reader_and_frees_the_port(tmp_path, monkeypatch, error):
    seen_open: list = []
    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        _fail_feed(monkeypatch, 30, error, out, seen_open)
        with pytest.raises(type(error)) as info:
            cli.main(["read", "--config", str(config), "--seconds", "5", "-o", str(out)])
        wait_for(
            lambda: not [t for t in threading.enumerate() if t.name == "mcp39f-reader"],
            5,
            "the reader to stop",
        )
        SerialPort(meter.path).close()  # the port is free again
    assert seen_open == [True]
    _assert_error_end(out, info, error)


def test_a_keyboard_interrupt_in_the_device_code_cleans_up(tmp_path, monkeypatch):
    error = KeyboardInterrupt()
    real = SerialPort.transact
    calls = {"n": 0}

    def transact(self, address, count):
        calls["n"] += 1
        if calls["n"] == 25:
            raise error
        return real(self, address, count)

    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        monkeypatch.setattr(SerialPort, "transact", transact)
        with pytest.raises(KeyboardInterrupt) as info:
            cli.main(["read", "--config", str(config), "--seconds", "5", "-o", str(out)])
        monkeypatch.setattr(SerialPort, "transact", real)
        wait_for(
            lambda: not [t for t in threading.enumerate() if t.name == "mcp39f-reader"],
            5,
            "the reader to stop",
        )
        SerialPort(meter.path).close()
    _assert_error_end(out, info, error)


def test_a_keyboard_interrupt_in_the_blocking_wait_cleans_up(tmp_path, monkeypatch):
    error = KeyboardInterrupt()
    real = ThreadedReader.get
    calls = {"n": 0}

    def get(self, timeout):
        calls["n"] += 1
        if calls["n"] == 20:
            raise error
        return real(self, timeout)

    with PtyMeter(plan=Plan(results=changing())) as meter:
        config = config_for(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        monkeypatch.setattr(ThreadedReader, "get", get)
        with pytest.raises(KeyboardInterrupt) as info:
            cli.main(["read", "--config", str(config), "--seconds", "5", "-o", str(out)])
        wait_for(
            lambda: not [t for t in threading.enumerate() if t.name == "mcp39f-reader"],
            5,
            "the reader to stop",
        )
        SerialPort(meter.path).close()
    _assert_error_end(out, info, error)


@pytest.mark.parametrize("fails", [False, True], ids=["whole-run", "exception"])
def test_replay_to_stdout_leaves_it_open(tmp_path, monkeypatch, capfd, fails):
    """Unlike a file, stdout is the caller's: open after a run and after an error."""
    config = write_config(tmp_path, device())
    argv = ["replay", str(DATA_DIR / "poll-short5s.jsonl"), "--config", str(config)]
    error = Boom("in the pipeline")
    if fails:
        _fail_feed(monkeypatch, 100, error, tmp_path / "none", [])
        with pytest.raises(Boom) as info:
            cli.main(argv)
        assert info.value is error
    else:
        assert cli.main(argv) == 0
    assert not sys.stdout.closed and not sys.stdout.buffer.closed
    print("still open", flush=True)
    *lines, last = capfd.readouterr().out.splitlines()
    assert last == "still open"
    recs = records(lines)
    assert recs[0]["record"] == "run"
    assert recs[-1]["record"] == "summary"
    assert recs[-1]["end_reason"] == ("error" if fails else "eof")


class FlakyFile:
    """The output file; its ``fail_at``-th write raises, once or for good."""

    def __init__(self, real, fail_at: int, for_good: bool, error: OSError) -> None:
        self.real = real
        self.fail_at = fail_at
        self.for_good = for_good
        self.error = error
        self.writes = 0

    def write(self, data):
        self.writes += 1
        if self.writes == self.fail_at or (self.for_good and self.writes > self.fail_at):
            raise self.error
        return self.real.write(data)

    def __getattr__(self, name):
        return getattr(self.real, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.real.close()


@pytest.mark.parametrize("for_good", [False, True], ids=["once", "for-good"])
def test_an_output_write_failing(tmp_path, monkeypatch, for_good):
    error = OSError(28, "No space left on device")
    real_open = Path.open
    made: list[FlakyFile] = []

    def flaky_open(self, mode="r", *args, **kwargs):
        f = real_open(self, mode, *args, **kwargs)
        if mode == "xb":
            made.append(FlakyFile(f, 50, for_good, error))
            return made[-1]
        return f

    monkeypatch.setattr(Path, "open", flaky_open)
    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    with pytest.raises(OSError) as info:
        cli.main(
            [
                "replay",
                str(DATA_DIR / "poll-p20ms-60s.jsonl"),
                "--config",
                str(config),
                "-o",
                str(out),
            ]
        )
    monkeypatch.setattr(Path, "open", real_open)
    assert info.value is error
    assert open_fds_to(out) == []
    lines = out.read_text().splitlines()
    recs = records(lines)
    assert recs[0]["record"] == "run" and len(recs) > 12
    if for_good:  # the summary could not be written either: skipped
        assert all(r["record"] != "summary" for r in recs)
    else:
        assert recs[-1]["record"] == "summary" and recs[-1]["end_reason"] == "error"
        assert [r["record"] for r in recs].count("summary") == 1


def test_a_failing_finish_is_skipped_and_the_first_exception_goes_on(tmp_path, monkeypatch):
    first, second = Boom("first"), Boom("second")
    real_finish = Pipeline.finish
    seen_open: list = []

    def finish(self, reason):
        if reason == "error":
            raise second
        return real_finish(self, reason)

    out = tmp_path / "out.ndjson"
    _fail_feed(monkeypatch, 300, first, out, seen_open)
    monkeypatch.setattr(Pipeline, "finish", finish)
    config = write_config(tmp_path, device())
    with pytest.raises(Boom) as info:
        cli.main(
            [
                "replay",
                str(DATA_DIR / "poll-p20ms-60s.jsonl"),
                "--config",
                str(config),
                "-o",
                str(out),
            ]
        )
    assert info.value is first
    assert open_fds_to(out) == []
    recs = records(out.read_text().splitlines())
    assert recs[0]["record"] == "run" and all(r["record"] != "summary" for r in recs)


CHILD_FAILING_FINISH = """
import sys
from mcp39f import cli
from mcp39f.pipeline import Pipeline
real_feed, real_finish = Pipeline.feed, Pipeline.finish
n = {"calls": 0}
def feed(self, reading):
    n["calls"] += 1
    if n["calls"] == 200:
        raise RuntimeError("first failure")
    return real_feed(self, reading)
def finish(self, reason):
    if reason == "error":
        raise RuntimeError("second failure")
    return real_finish(self, reason)
Pipeline.feed, Pipeline.finish = feed, finish
sys.exit(cli.main(sys.argv[1:]))
"""


def test_a_failing_summary_is_skipped_silently_in_a_child(tmp_path):
    import subprocess

    from mcp39f_support import child_env

    config = write_config(tmp_path, device())
    out = tmp_path / "out.ndjson"
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            CHILD_FAILING_FINISH,
            "replay",
            str(DATA_DIR / "poll-p20ms-60s.jsonl"),
            "--config",
            str(config),
            "-o",
            str(out),
        ],
        capture_output=True,
        timeout=60,
        env=child_env(),
    )
    assert done.returncode == 1
    err = done.stderr.decode()
    assert err.splitlines()[-1] == "RuntimeError: first failure"
    assert "second failure" not in err
    assert err.count("Traceback") == 1
    recs = records(out.read_text().splitlines())
    assert recs[0]["record"] == "run" and all(r["record"] != "summary" for r in recs)


# --------------------------------------------------------------------------- the time of a live run


def test_a_live_run_is_dated_by_the_host_clock(tmp_path):
    import time

    before = time.time_ns()
    with PtyMeter(plan=Plan(results=changing())) as meter:
        code, out = read_run(tmp_path, meter, seconds="0.8")
    after = time.time_ns()
    assert code == 0
    lines = out.read_text().splitlines()
    stamps = [t_us(x) for x in lines]
    assert us_of(before) <= stamps[0] <= stamps[-1] <= us_of(after) + 1
    assert stamps == sorted(stamps)
    rows = measurements(records(lines))
    assert rows
    # The start's write of N=0 (no -s), then host load only.
    assert [e["event"] for e in events(records(lines))][:1] == ["accumulation_n_set"]
    assert {e["event"] for e in events(records(lines))} <= {"accumulation_n_set", "polling_stalled"}
    assert kinds(records(lines))[0] == "run"
