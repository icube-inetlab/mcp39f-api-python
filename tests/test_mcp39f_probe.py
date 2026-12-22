"""The open check (docs/protocol.md, docs/troubleshooting.md) and the run's N
(ADR 0024 and its addendum A1).

A run starts with the input flushed, the lone ``5A``, one read of 10 bytes at
0x00A0 (system configuration, event configuration, N) and one frame A; it
refuses no answer (the mains hint), the MCP39F511 / MCP39F511A, an unknown or
unexpected answer; it reads any N as is. Then ``set_accumulation_n``: nothing
when the chip holds the run's N; a chip N outside 0..4 refused, nothing written;
else one write of the run's N, a lone ACK, the configuration read again showing
it (else ProbeError naming what came). ``check`` also reads 14 bytes at 0x009C,
20 at 0x00AA, 16 at 0x00BE and frame B, and cross-checks
``power_w == voltage_v x current_a x 10^divisor`` per channel.
"""

import struct

import pytest
from mcp39f.config.model import Resolution
from mcp39f.device.models import Meter, NWrite
from mcp39f.errors import (
    NoAnswerError,
    PortLostError,
    ProbeError,
    UnsupportedModelError,
    UnvalidatedError,
)
from mcp39f.probe import (
    probe,
    read_calibration,
    read_outputs,
    set_accumulation_n,
    units_mismatches,
)
from mcp39f.protocol.registers import Calibration
from mcp39f.transport import SerialPort
from mcp39f_support import (
    ACK,
    CONFIGURATION,
    CONFIGURATION_REQUEST,
    FRAME_A,
    FRAME_B,
    NAK,
    PROBE_REQUESTS,
    Plan,
    PtyMeter,
    Regs,
    accumulation_write,
    configuration_reply,
    make_image,
    whole_requests,
)

MAINS_HINT = (
    "is the board's mains input powered? The chip is supplied from the mains side, "
    "the USB bridge answers without it"
)


def probed(meter: PtyMeter):
    with SerialPort(meter.path) as port:
        return probe(port)


def test_the_probe_reads_what_a_run_needs():
    regs = Regs(status=0x0CF1, version=0xFB11)
    image = make_image(regs, system_configuration=0x1B00ABCD, event_configuration=0x10000420)
    with PtyMeter(image) as meter:
        meter_info = probed(meter)
    assert meter_info.model == "MCP39F511N"
    assert meter_info.id_byte == 0x03
    assert meter_info.version == 0xFB11
    assert meter_info.accumulation_n == 4
    assert meter_info.system_configuration == 0x1B00ABCD
    assert meter_info.event_configuration == 0x10000420
    assert meter_info.status == 0x0CF1


def test_the_probe_sends_exactly_the_id_probe_the_configuration_and_frame_a():
    with PtyMeter() as meter:
        probed(meter)
    assert [r.raw for r in meter.requests] == [
        b"\x5a",
        bytes.fromhex("a5084100a04e0ae6"),
        bytes.fromhex("a5084100024e205e"),
    ]
    assert [(r.kind, r.address, r.count) for r in meter.requests[1:]] == [
        ("read", *CONFIGURATION),
        ("read", *FRAME_A),
    ]


def test_the_probe_logs_its_configuration_read_only():
    """ADR 0024, "Captures": a capture's first line is the probe's configuration read;
    the ID probe and the probe's frame A are not logged."""
    image = make_image(
        Regs(status=0x0CF1), system_configuration=0x1B00ABCD, event_configuration=0x10000420
    )
    logged = []
    with PtyMeter(image) as meter:
        with SerialPort(meter.path) as port:
            meter_info = probe(port, log=logged.append)
    assert meter_info.accumulation_n == 4 and meter_info.status == 0x0CF1
    (tx,) = logged
    assert (tx.address, tx.count) == CONFIGURATION
    assert tx.reply == configuration_reply(
        4, system_configuration=0x1B00ABCD, event_configuration=0x10000420
    )
    assert tx.written is None
    reads = [r for r in meter.requests if r.kind == "read"]
    assert reads[0].t_recv >= tx.t_send_ns and tx.t_done_ns >= reads[0].t_reply
    assert [r.raw for r in meter.requests] == [
        b"\x5a",
        bytes.fromhex("a5084100a04e0ae6"),
        bytes.fromhex("a5084100024e205e"),
    ]


def test_the_input_is_flushed_before_the_id_probe():
    """docs/troubleshooting.md: a stray NAK left by ModemManager must not be read as the answer."""
    with PtyMeter(plan=Plan(delay_s=0.01)) as meter:
        with SerialPort(meter.path) as port:
            meter.inject(bytes([NAK]))
            assert probe(port).id_byte == 0x03


def test_no_answer_is_refused_with_the_mains_hint():
    with PtyMeter(plan=Plan(id_reply=b"")) as meter:
        with pytest.raises(NoAnswerError) as info:
            probed(meter)
    assert str(info.value) == f"{meter.path}: no answer to the ID probe: {MAINS_HINT}"
    assert [r.raw for r in meter.requests] == [b"\x5a"]


@pytest.mark.parametrize(("id_byte", "name"), [(0x01, "MCP39F511"), (0x04, "MCP39F511A")])
def test_a_single_channel_part_is_refused_by_name(id_byte, name):
    with PtyMeter(id_byte=id_byte) as meter:
        with pytest.raises(UnsupportedModelError) as info:
            probed(meter)
    assert info.value.id_byte == id_byte
    assert str(info.value) == (
        f"{meter.path}: the chip is an {name} (ID {id_byte:#04x}): not supported "
        "(another register map); only the MCP39F511N"
    )
    assert [r.raw for r in meter.requests] == [b"\x5a"]  # nothing read after the ID


@pytest.mark.parametrize("id_byte", [0x00, 0x02, 0x05, 0xFF])
def test_an_unknown_id_is_refused(id_byte):
    with PtyMeter(id_byte=id_byte) as meter:
        with pytest.raises(UnsupportedModelError) as info:
            probed(meter)
    assert info.value.id_byte == id_byte
    assert str(info.value) == f"{meter.path}: unknown device ID {id_byte:#04x}: not an MCP39F511N"


@pytest.mark.parametrize("answer", [b"\x06\x03", b"\x15", b"\x51", b"\xff\xff"])
def test_an_unexpected_answer_is_refused(answer):
    with PtyMeter(plan=Plan(id_reply=answer)) as meter:
        with pytest.raises(ProbeError) as info:
            probed(meter)
    assert type(info.value) is ProbeError
    assert str(info.value) == (
        f"{meter.path}: unexpected answer to the ID probe ({answer.hex()}): "
        "is this the meter's port?"
    )


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4, 5, 8, 255, 256, 0xFFFF])
def test_the_probe_reads_any_n_as_is(n):
    """ADR 0024 A1: the probe refuses no N (the run's start decides, set_accumulation_n);
    the u16 at 0x00A8 read whole, its high byte included."""
    with PtyMeter(make_image(accumulation_n=n)) as meter:
        meter_info = probed(meter)
    assert meter_info.accumulation_n == n
    assert meter_info.write is None
    assert [r.raw for r in meter.requests] == PROBE_REQUESTS
    assert meter.writes() == []


# --------------------------------------------------------------------------- the run's N

WORDS = {"system_configuration": 0x1B00ABCD, "event_configuration": 0x10000420}


def _start(meter: PtyMeter, n: int, log=None, change_words: bool = False):
    """The probe, then set_accumulation_n(n); with ``change_words`` the configuration
    words change between the two (the meter returned holds the read-back's)."""
    with SerialPort(meter.path) as port:
        probed_meter = probe(port)
        if change_words:
            meter.image[0x00A0:0x00A8] = struct.pack("<II", 0x1B00DCBA, 0x10000421)
        if log is None:
            return probed_meter, set_accumulation_n(port, probed_meter, n)
        return probed_meter, set_accumulation_n(port, probed_meter, n, log=log)


@pytest.mark.parametrize("n", range(5))
def test_a_chip_at_the_runs_n_is_left_alone(n):
    logged: list = []
    with PtyMeter(make_image(Regs(status=0x0CF1), accumulation_n=n, **WORDS)) as meter:
        probed_meter, result = _start(meter, n, log=logged.append)
    assert result == probed_meter and result.write is None and result.accumulation_n == n
    assert logged == []
    assert whole_requests(bytes(meter.received)) == PROBE_REQUESTS  # nothing after it


PAIRS = [(found, n) for found in range(5) for n in range(5) if found != n]


@pytest.mark.parametrize(("found", "n"), PAIRS)
def test_another_n_is_written_once_then_read_back(found, n):
    """One write of the run's N, its lone ACK, one configuration read: the meter then
    holds the run's N, the read-back's configuration words, the probe's model, ID,
    version and status, and the write (found, written, t_ack_ns = the write's return)."""
    logged: list = []
    image = make_image(Regs(status=0x0CF1, version=0xFB11), accumulation_n=found, **WORDS)
    with PtyMeter(image) as meter:
        _, result = _start(meter, n, log=logged.append, change_words=True)
    assert whole_requests(bytes(meter.received)) == [
        *PROBE_REQUESTS,
        accumulation_write(n),
        CONFIGURATION_REQUEST,
    ]
    assert meter.accumulation_n() == n
    write_tx, back_tx = logged
    assert (write_tx.address, write_tx.count, write_tx.written, write_tx.reply) == (
        0x00A8,
        2,
        bytes([n, 0]),
        bytes([ACK]),
    )
    assert (back_tx.address, back_tx.count, back_tx.written) == (*CONFIGURATION, None)
    assert back_tx.reply == configuration_reply(
        n, system_configuration=0x1B00DCBA, event_configuration=0x10000421
    )
    write_request, back_request = meter.requests[3], meter.requests[4]
    assert write_request.kind == "write" and back_request.address == 0x00A0
    assert write_tx.t_send_ns <= write_request.t_recv
    assert write_request.t_reply <= write_tx.t_done_ns <= back_tx.t_send_ns <= back_request.t_recv
    assert result == Meter(
        model="MCP39F511N",
        id_byte=0x03,
        version=0xFB11,
        accumulation_n=n,
        system_configuration=0x1B00DCBA,
        event_configuration=0x10000421,
        status=0x0CF1,
        write=NWrite(found=found, written=n, t_ack_ns=write_tx.t_done_ns),
    )


@pytest.mark.parametrize(("found", "n"), [(4, 0), (0, 4), (2, 3)])
def test_the_write_is_stamped_at_its_return_without_a_log(found, n):
    """No log: the same meter; t_ack_ns falls between the chip's ACK and the read-back
    request (not the write's request, not the read-back's return)."""
    with PtyMeter(make_image(accumulation_n=found)) as meter:
        _, result = _start(meter, n)
    write_request, back_request = meter.requests[3], meter.requests[4]
    assert result.accumulation_n == n
    assert (result.write.found, result.write.written) == (found, n)
    assert write_request.t_reply <= result.write.t_ack_ns <= back_request.t_recv
    assert whole_requests(bytes(meter.received))[3:] == [
        accumulation_write(n),
        CONFIGURATION_REQUEST,
    ]


@pytest.mark.parametrize("n", [0, 4])
@pytest.mark.parametrize("found", [5, 255, 256, 0xFFFF])
def test_a_chip_n_outside_0_to_4_is_refused_and_never_written(found, n):
    logged: list = []
    with PtyMeter(make_image(accumulation_n=found)) as meter:
        with pytest.raises(UnvalidatedError) as info:
            _start(meter, n, log=logged.append)
    assert str(info.value) == (
        f"{meter.path}: the chip's accumulation interval parameter is {found}: not 0..4, "
        "the values validated, so the driver does not change it (cut the board's mains to "
        "reload the value of its flash)"
    )
    assert logged == []
    assert whole_requests(bytes(meter.received)) == PROBE_REQUESTS
    assert meter.accumulation_n() == found


@pytest.mark.parametrize(
    ("mode", "reply", "answer"),
    [
        ("nak", b"\x15", "15 (nak)"),
        ("csfail", b"\x51", "51 (checksum_failed)"),
        ("garbage", b"\xff", "ff (bad_reply)"),
        ("silent", b"", "no answer"),
    ],
)
@pytest.mark.parametrize("n", [0, 3])
def test_a_write_not_answered_by_a_lone_ack_is_refused(n, mode, reply, answer):
    logged: list = []
    with PtyMeter(make_image(accumulation_n=4), plan=Plan(w={0: mode})) as meter:
        with pytest.raises(ProbeError) as info:
            _start(meter, n, log=logged.append)
    assert type(info.value) is ProbeError
    assert str(info.value) == (
        f"{meter.path}: the write of the accumulation interval parameter {n} got {answer} "
        "instead of a lone ACK (06)"
    )
    (write_tx,) = logged  # the write is logged, whatever came back
    assert (write_tx.written, write_tx.reply) == (bytes([n, 0]), reply)
    assert whole_requests(bytes(meter.received)) == [*PROBE_REQUESTS, accumulation_write(n)]
    assert meter.accumulation_n() == 4


@pytest.mark.parametrize("mode", ["double", "stray"])
def test_an_ack_followed_by_another_byte_is_the_lone_ack(mode):
    """The write's reply is one byte (ADR 0024, commit 1's transport): an ACK then a
    stray byte is the ACK, the stray byte flushed before the read-back."""
    logged: list = []
    with PtyMeter(make_image(accumulation_n=4), plan=Plan(w={0: mode})) as meter:
        _, result = _start(meter, 1, log=logged.append)
    assert result.accumulation_n == 1 and (result.write.found, result.write.written) == (4, 1)
    assert [tx.reply for tx in logged] == [bytes([ACK]), configuration_reply(1)]


@pytest.mark.parametrize(
    ("mode", "fault"),
    [("silent", "timeout"), ("nak", "nak"), ("csfail", "checksum_failed"), ("short", "bad_reply")],
)
def test_a_failed_read_back_is_refused(mode, fault):
    logged: list = []
    with PtyMeter(make_image(accumulation_n=4), plan=Plan(conf={1: mode})) as meter:
        with pytest.raises(ProbeError) as info:
            _start(meter, 0, log=logged.append)
    assert type(info.value) is ProbeError
    assert str(info.value) == (
        f"{meter.path}: no valid answer to the read of 10 bytes at 0x00a0 ({fault})"
    )
    write_tx, back_tx = logged  # the read-back is logged too, with what came
    assert write_tx.reply == bytes([ACK]) and (back_tx.address, back_tx.count) == CONFIGURATION
    assert back_tx.reply == meter.requests[4].reply
    assert whole_requests(bytes(meter.received)) == [
        *PROBE_REQUESTS,
        accumulation_write(0),
        CONFIGURATION_REQUEST,
    ]


@pytest.mark.parametrize(
    ("plan", "n", "held"),
    [
        (Plan(w={0: "ignored"}), 0, 4),  # acknowledged, not taken
        (Plan(conf_n={1: 2}), 0, 2),
        (Plan(conf_n={1: 0x0100}), 0, 256),  # the high byte counts
        (Plan(w={0: "ignored"}), 3, 4),
        (Plan(conf_n={1: 5}), 3, 5),
    ],
)
def test_a_read_back_showing_another_n_is_refused(plan, n, held):
    logged: list = []
    with PtyMeter(make_image(accumulation_n=4), plan=plan) as meter:
        with pytest.raises(ProbeError) as info:
            _start(meter, n, log=logged.append)
    assert type(info.value) is ProbeError
    assert str(info.value) == (
        f"{meter.path}: after the write of the accumulation interval parameter {n}, the chip "
        f"holds {held}"
    )
    assert len(logged) == 2
    assert whole_requests(bytes(meter.received)) == [
        *PROBE_REQUESTS,
        accumulation_write(n),
        CONFIGURATION_REQUEST,
    ]


def test_a_port_lost_during_the_write_is_a_lost_port():
    with PtyMeter(make_image(accumulation_n=4), plan=Plan(w={0: "unplug"})) as meter:
        with pytest.raises(PortLostError):
            _start(meter, 0)
    assert whole_requests(bytes(meter.received)) == [*PROBE_REQUESTS, accumulation_write(0)]


@pytest.mark.parametrize(
    ("mode", "fault"), [("nak", "nak"), ("silent", "timeout"), ("short", "bad_reply")]
)
def test_a_failed_read_during_the_probe_is_refused(mode, fault):
    with PtyMeter(plan=Plan(a={0: mode})) as meter:
        with pytest.raises(ProbeError) as info:
            probed(meter)
    assert type(info.value) is ProbeError
    assert str(info.value) == (
        f"{meter.path}: no valid answer to the read of 32 bytes at 0x0002 ({fault})"
    )


# --------------------------------------------------------------------------- check's reads


def test_check_reads_the_calibration_blocks():
    image = make_image(
        divisors=(3, 2),
        calibration_voltage=2201,
        calibration_frequency=50_003,
        ranges=(0x00130C12, 0x00130C00),
        targets_1=(50_001, 110_002, 95_263),
        targets_2=(40_004, 90_005, 80_006),
    )
    with PtyMeter(image) as meter:
        with SerialPort(meter.path) as port:
            cal = read_calibration(port)
    assert cal.apparent_power_divisor == (3, 2)
    assert (cal.voltage, cal.line_frequency) == (2201, 50_003)
    assert cal.range == (0x00130C12, 0x00130C00)
    assert cal.current == (50_001, 40_004)
    assert cal.active_power == (110_002, 90_005)
    assert cal.reactive_power == (95_263, 80_006)
    assert [(r.address, r.count) for r in meter.requests] == [
        (0x009C, 14),
        (0x00AA, 20),
        (0x00BE, 16),
    ]


def test_check_reads_one_result():
    regs = Regs().nth(3)
    with PtyMeter(make_image(regs)) as meter:
        with SerialPort(meter.path) as port:
            out = read_outputs(port)
    assert (out.voltage, out.frequency, out.power_factor) == (regs.voltage, regs.frequency, regs.pf)
    assert (out.current, out.active_power) == (regs.current, regs.power)
    assert (out.reactive_power, out.apparent_power) == (regs.reactive, regs.apparent)
    reads = [(r.address, r.count) for r in meter.requests]
    assert set(reads) == {FRAME_A, FRAME_B}
    for k, read in enumerate(reads):
        if read == FRAME_B:  # frame B belongs to the frame A read just before it
            assert k > 0 and reads[k - 1] == FRAME_A


def _calibration(divisors: tuple[int, int]) -> Calibration:
    return Calibration(divisors, 2200, 50_000, (0, 0), (1, 1), (1, 1), (1, 1))


@pytest.mark.parametrize(
    ("resolution", "divisors"),
    [
        ((0.1, 0.0001, 0.01), (3, 3)),  # the ADM00706: 0.1 x 0.0001 x 10^3 = 0.01
        ((0.1, 0.001, 0.01), (2, 2)),
        ((0.01, 0.001, 0.0001), (1, 1)),
        ((0.1, 0.0001, 0.00001), (0, 0)),
    ],
)
def test_a_consistent_resolution_has_no_mismatch(resolution, divisors):
    assert units_mismatches(_calibration(divisors), Resolution(*resolution)) == []


def test_a_mismatch_names_its_channel_and_the_implied_value():
    problems = units_mismatches(_calibration((3, 2)), Resolution(0.1, 0.0001, 0.01))
    assert problems == [
        "channel 2: voltage_v x current_a x 10^2 (the chip's apparent power divisor) is "
        "0.001, the config's power_w is 0.01"
    ]
    both = units_mismatches(_calibration((3, 3)), Resolution(0.1, 0.0001, 0.02))
    assert [p.split(":")[0] for p in both] == ["channel 1", "channel 2"]
    too_small = units_mismatches(_calibration((3, 3)), Resolution(0.1, 0.0001, 0.001))
    assert [p.split(" (")[0] + p.split(")")[1] for p in too_small] == [
        f"channel {c}: voltage_v x current_a x 10^3 is 0.01, the config's power_w is 0.001"
        for c in (1, 2)
    ]
