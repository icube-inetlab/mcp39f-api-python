"""Register contents from the bytes of a reply (little-endian, datasheet table 6-1).

Everything here is raw: register units, unsigned magnitudes, the status word.
``device/scaling.py`` turns it into volts, amperes and watts.
"""

import struct
from dataclasses import dataclass

from .constants import MEASUREMENT_OFFSET, SIGN_MASK, STATUS_BITS, STATUS_WIDTH

# Frame A (32 bytes at 0x0002): status, version, V, f, PF1, PF2 (signed), I1, I2,
# P1, P2, Q1. Frame B (12 bytes at 0x0022): Q2, S1, S2.
_FRAME_A = struct.Struct("<HHHHhhIIIII")
_FRAME_B = struct.Struct("<III")
_STATUS = struct.Struct("<H")
_FREQUENCY = struct.Struct("<H")
_FREQUENCY_OFFSET = 6
# System configuration, event configuration, accumulation interval parameter.
_CONFIGURATION = struct.Struct("<IIH")
# Apparent power divisor 1 and 2, then the configuration block.
_DIVISORS = struct.Struct("<HH")
# Calibration voltage, calibration line frequency, range 1, then channel 1's
# targets: current, active power, reactive power.
_CALIBRATION_1 = struct.Struct("<HHIIII")
# Range 2, then channel 2's targets.
_CALIBRATION_2 = struct.Struct("<IIII")


@dataclass(frozen=True, slots=True)
class Outputs:
    """One result of the device, in register units; channel 1 first in each pair."""

    status: int
    version: int
    voltage: int
    frequency: int  # mHz
    power_factor: tuple[int, int]  # signed, 2^-15 per LSB
    current: tuple[int, int]
    active_power: tuple[int, int]  # magnitude; sign in the status word
    reactive_power: tuple[int, int]  # magnitude; sign in the status word
    apparent_power: tuple[int, int]


@dataclass(frozen=True, slots=True)
class Configuration:
    system_configuration: int
    event_configuration: int
    accumulation_n: int  # a result every 2^N line cycles


@dataclass(frozen=True, slots=True)
class Calibration:
    """Calibration targets and ranges as stored (register units), read by ``check``."""

    apparent_power_divisor: tuple[int, int]
    voltage: int
    line_frequency: int
    range: tuple[int, int]
    current: tuple[int, int]
    active_power: tuple[int, int]
    reactive_power: tuple[int, int]


def decode_outputs(frame_a: bytes, frame_b: bytes) -> Outputs:
    status, version, voltage, frequency, pf1, pf2, i1, i2, p1, p2, q1 = _FRAME_A.unpack(frame_a)
    q2, s1, s2 = _FRAME_B.unpack(frame_b)
    return Outputs(
        status=status,
        version=version,
        voltage=voltage,
        frequency=frequency,
        power_factor=(pf1, pf2),
        current=(i1, i2),
        active_power=(p1, p2),
        reactive_power=(q1, q2),
        apparent_power=(s1, s2),
    )


def status_of(frame_a: bytes) -> int:
    return int(_STATUS.unpack_from(frame_a)[0])


def version_of(frame_a: bytes) -> int:
    return int(_STATUS.unpack_from(frame_a, 2)[0])


def frequency_mhz(frame_a: bytes) -> int:
    return int(_FREQUENCY.unpack_from(frame_a, _FREQUENCY_OFFSET)[0])


def measurement_bytes(frame_a: bytes) -> bytes:
    """Frame A without its status and version words: what changes at a new result."""
    return frame_a[MEASUREMENT_OFFSET:]


def decode_configuration(data: bytes) -> Configuration:
    return Configuration(*_CONFIGURATION.unpack(data))


def decode_calibration(divisors: bytes, block_1: bytes, block_2: bytes) -> Calibration:
    """``divisors``: the 14 bytes at 0x009C; the blocks: 20 bytes at 0x00AA, 16 at 0x00BE."""
    divisor_1, divisor_2 = _DIVISORS.unpack_from(divisors)
    voltage, line_frequency, range_1, i1, p1, q1 = _CALIBRATION_1.unpack(block_1)
    range_2, i2, p2, q2 = _CALIBRATION_2.unpack(block_2)
    return Calibration(
        apparent_power_divisor=(divisor_1, divisor_2),
        voltage=voltage,
        line_frequency=line_frequency,
        range=(range_1, range_2),
        current=(i1, i2),
        active_power=(p1, p2),
        reactive_power=(q1, q2),
    )


def flag_bits(status: int) -> int:
    """The status word without its four sign bits: the flags a change of which is an event."""
    return status & ~SIGN_MASK


def bit_names(bits: int) -> list[str]:
    """Names of the bits set in ``bits``, lowest first; ``BIT<n>`` for an undocumented one."""
    names = []
    for bit in range(STATUS_WIDTH):
        if bits >> bit & 1:
            names.append(STATUS_BITS[bit] if bit < len(STATUS_BITS) else f"BIT{bit}")
    return names
