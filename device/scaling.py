"""Register units -> volts, hertz, amperes, watts, var, volt-amperes, power factor.

The resolution of the voltage, current and power registers comes from the
configuration: it depends on the board's calibration (docs/configuration.md).
The line frequency (1 mHz) and the power factor (2^-15) are fixed by the chip.
Active and reactive power are stored as magnitudes; their signs are status
bits: set means positive (import, inductive).
"""

from dataclasses import dataclass

from ..config.model import Resolution
from ..protocol.constants import (
    FREQUENCY_HZ_PER_LSB,
    POWER_FACTOR_PER_LSB,
    SIGN_ACTIVE_BITS,
    SIGN_REACTIVE_BITS,
)
from ..protocol.registers import Outputs


@dataclass(frozen=True, slots=True)
class Scaled:
    """One result in physical units; channel 1 first in each pair."""

    voltage: float  # V rms
    frequency: float  # Hz
    current: tuple[float, float]  # A rms
    power: tuple[float, float]  # W, signed
    reactive_power: tuple[float, float]  # var, signed
    apparent_power: tuple[float, float]  # VA
    power_factor: tuple[float, float]  # signed


def scale(outputs: Outputs, resolution: Resolution) -> Scaled:
    power_w = resolution.power_w
    active = _signed(outputs.active_power, outputs.status, SIGN_ACTIVE_BITS)
    reactive = _signed(outputs.reactive_power, outputs.status, SIGN_REACTIVE_BITS)
    return Scaled(
        voltage=outputs.voltage * resolution.voltage_v,
        frequency=outputs.frequency * FREQUENCY_HZ_PER_LSB,
        current=_pair(outputs.current, resolution.current_a),
        power=_pair(active, power_w),
        reactive_power=_pair(reactive, power_w),
        apparent_power=_pair(outputs.apparent_power, power_w),
        power_factor=_pair(outputs.power_factor, POWER_FACTOR_PER_LSB),
    )


def _signed(raw: tuple[int, int], status: int, sign_bits: tuple[int, int]) -> tuple[int, ...]:
    return tuple(p if status & bit else -p for p, bit in zip(raw, sign_bits, strict=True))


def _pair(raw: tuple[int, ...], per_lsb: float) -> tuple[float, float]:
    first, second = raw
    return first * per_lsb, second * per_lsb


def value_of(scaled: Scaled, quantity: str, channel_index: int | None) -> float:
    """One quantity of a result: the device's, or a channel's (index 1 or 2)."""
    value = getattr(scaled, quantity)
    return float(value if channel_index is None else value[channel_index - 1])
