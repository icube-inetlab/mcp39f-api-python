"""Open check: is the chip on the port the meter the configuration declares?

Used by ``mcp39f check``, by ``mcp39f read`` and ``capture`` before a run starts,
and by the monitoring adapter. :func:`probe` only reads (the lone ID probe, then
register reads): docs/protocol.md.

A run starts with :func:`probe` (the ID probe, one read of the configuration
block and one of frame A), then :func:`set_accumulation_n`, which writes the
run's N when the chip holds another (ADR 0024). ``check`` never writes: it also
reads the calibration targets and one full result.
"""

import math
from collections.abc import Callable
from dataclasses import replace

from .config.model import Resolution
from .device.models import Meter, NWrite, model_by_id
from .errors import NoAnswerError, ProbeError, UnsupportedModelError, UnvalidatedError
from .protocol.constants import (
    ACCUMULATION_N_VALUES,
    CALIBRATION_1_ADDR,
    CALIBRATION_1_BYTES,
    CALIBRATION_2_ADDR,
    CALIBRATION_2_BYTES,
    CONFIGURATION_ADDR,
    CONFIGURATION_BYTES,
    DIVISORS_ADDR,
    DIVISORS_BYTES,
    FRAME_A_ADDR,
    FRAME_A_BYTES,
    FRAME_B_ADDR,
    FRAME_B_BYTES,
)
from .protocol.frames import Fault, parse_id_reply, parse_reply, parse_write_reply
from .protocol.registers import (
    Calibration,
    Outputs,
    decode_calibration,
    decode_configuration,
    decode_outputs,
    status_of,
    version_of,
)
from .transport import SerialPort, Transaction

Log = Callable[[Transaction], None]

HINT_NO_ANSWER = (
    "is the board's mains input powered? The chip is supplied from the mains side, "
    "the USB bridge answers without it"
)


def identify(port: SerialPort) -> int:
    """The ID byte the chip answers to the ID probe."""
    reply = port.identify()
    if not reply:
        raise NoAnswerError(f"{port.path}: no answer to the ID probe: {HINT_NO_ANSWER}")
    id_byte = parse_id_reply(reply)
    if id_byte is None:
        raise ProbeError(
            f"{port.path}: unexpected answer to the ID probe ({reply.hex()}): "
            "is this the meter's port?"
        )
    return id_byte


def read_register(port: SerialPort, address: int, count: int, log: Log | None = None) -> bytes:
    """One register read that must succeed: its ``count`` bytes, or ProbeError.
    ``log`` receives the transaction first."""
    tx = port.transact(address, count)
    if log is not None:
        log(tx)
    payload = parse_reply(tx.reply, count)
    if isinstance(payload, Fault):
        raise ProbeError(
            f"{port.path}: no valid answer to the read of {count} bytes at {address:#06x} "
            f"({payload})"
        )
    return payload


def probe(port: SerialPort, log: Log | None = None) -> Meter:
    """Identify the chip and read what a run needs; ProbeError when the run must not start.

    ``log`` receives the configuration read (a capture's head, ADR 0024)."""
    id_byte = identify(port)
    model = model_by_id(id_byte)
    if model is None:
        raise UnsupportedModelError(
            id_byte, f"{port.path}: unknown device ID {id_byte:#04x}: not an MCP39F511N"
        )
    if not model.supported:
        raise UnsupportedModelError(
            id_byte,
            f"{port.path}: the chip is an {model.name} (ID {id_byte:#04x}): not supported "
            "(another register map); only the MCP39F511N",
        )
    configuration = decode_configuration(
        read_register(port, CONFIGURATION_ADDR, CONFIGURATION_BYTES, log)
    )
    frame_a = read_register(port, FRAME_A_ADDR, FRAME_A_BYTES)
    return Meter(
        model=model.name,
        id_byte=id_byte,
        version=version_of(frame_a),
        accumulation_n=configuration.accumulation_n,
        system_configuration=configuration.system_configuration,
        event_configuration=configuration.event_configuration,
        status=status_of(frame_a),
    )


def set_accumulation_n(port: SerialPort, meter: Meter, n: int, log: Log | None = None) -> Meter:
    """The run's N on the chip (ADR 0024): the meter as the run will find it.

    No write when the chip holds ``n``. Else one write of ``n``: a lone ACK, then
    the configuration read again must show it; anything else and the run must
    not start (ProbeError). A chip N outside 0..4 is refused before any write
    (UnvalidatedError). ``log`` receives the write and the read after it.
    """
    found = meter.accumulation_n
    if found == n:
        return meter
    if found not in ACCUMULATION_N_VALUES:
        raise UnvalidatedError(
            f"{port.path}: the chip's accumulation interval parameter is {found}: not "
            f"{ACCUMULATION_N_VALUES.start}..{ACCUMULATION_N_VALUES.stop - 1}, the values "
            "validated, so the driver does not change it (cut the board's mains to reload "
            "the value of its flash)"
        )
    tx = port.write_accumulation_n(n)
    if log is not None:
        log(tx)
    fault = parse_write_reply(tx.reply)
    if fault is not None:
        answer = f"{tx.reply.hex()} ({fault})" if tx.reply else "no answer"
        raise ProbeError(
            f"{port.path}: the write of the accumulation interval parameter {n} got "
            f"{answer} instead of a lone ACK (06)"
        )
    configuration = decode_configuration(
        read_register(port, CONFIGURATION_ADDR, CONFIGURATION_BYTES, log)
    )
    if configuration.accumulation_n != n:
        raise ProbeError(
            f"{port.path}: after the write of the accumulation interval parameter {n}, "
            f"the chip holds {configuration.accumulation_n}"
        )
    return replace(
        meter,
        accumulation_n=n,
        system_configuration=configuration.system_configuration,
        event_configuration=configuration.event_configuration,
        write=NWrite(found=found, written=n, t_ack_ns=tx.t_done_ns),
    )


def read_calibration(port: SerialPort) -> Calibration:
    return decode_calibration(
        read_register(port, DIVISORS_ADDR, DIVISORS_BYTES),
        read_register(port, CALIBRATION_1_ADDR, CALIBRATION_1_BYTES),
        read_register(port, CALIBRATION_2_ADDR, CALIBRATION_2_BYTES),
    )


def read_outputs(port: SerialPort) -> Outputs:
    """Frames A and B once (they may straddle a result: for display, not for a run)."""
    frame_a = read_register(port, FRAME_A_ADDR, FRAME_A_BYTES)
    return decode_outputs(frame_a, read_register(port, FRAME_B_ADDR, FRAME_B_BYTES))


def units_mismatches(calibration: Calibration, resolution: Resolution) -> list[str]:
    """Where the configured resolution contradicts the chip's apparent power divisors.

    The chip computes S = V x I / 10^divisor in register units, so one LSB of
    apparent power is worth voltage_v x current_a x 10^divisor: it must be the
    configured ``power_w``.
    """
    problems = []
    for channel, divisor in enumerate(calibration.apparent_power_divisor, 1):
        implied = resolution.voltage_v * resolution.current_a * 10**divisor
        if not math.isclose(implied, resolution.power_w, rel_tol=1e-9):
            problems.append(
                f"channel {channel}: voltage_v x current_a x 10^{divisor} (the chip's apparent "
                f"power divisor) is {implied:g}, the config's power_w is {resolution.power_w:g}"
            )
    return problems
