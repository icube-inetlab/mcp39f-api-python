"""Register units -> physical units (docs/output-formats.md "`measurement`").

V = reg x voltage_v, f = reg x 0.001 Hz, I = reg x current_a, P/Q/S = reg x
power_w; P and Q negative when their status sign bit is clear; PF = s16 / 32768
as stored. Expected values are exact fractions of the registers.
"""

import math
from fractions import Fraction

import pytest
from mcp39f.config.model import Resolution
from mcp39f.device.scaling import scale, value_of
from mcp39f.protocol.registers import Outputs

# A resolution no shipped default has.
RES = Resolution(voltage_v=0.25, current_a=0.003, power_w=0.07)
EXACT = {"voltage_v": Fraction("0.25"), "current_a": Fraction("0.003"), "power_w": Fraction("0.07")}

SIGN_PA_CH1, SIGN_PR_CH1, SIGN_PA_CH2, SIGN_PR_CH2 = 0x0010, 0x0020, 0x0040, 0x0080


def outputs(**kw) -> Outputs:
    base = dict(
        status=0x00F0,
        version=0xFB20,
        voltage=2301,
        frequency=49_987,
        power_factor=(15_000, -9_000),
        current=(1_834, 1_702),
        active_power=(2_003, 1_785),
        reactive_power=(576, 549),
        apparent_power=(4_219, 3_915),
    )
    base.update(kw)
    return Outputs(**base)


def close(value: float, exact: Fraction) -> bool:
    return math.isclose(value, float(exact), rel_tol=1e-14, abs_tol=0.0) or value == exact


def test_each_quantity_is_its_register_times_its_resolution():
    s = scale(outputs(), RES)
    assert close(s.voltage, 2301 * EXACT["voltage_v"])
    assert close(s.frequency, Fraction(49_987, 1000))
    assert close(s.current[0], 1_834 * EXACT["current_a"])
    assert close(s.current[1], 1_702 * EXACT["current_a"])
    assert close(s.power[0], 2_003 * EXACT["power_w"])
    assert close(s.power[1], 1_785 * EXACT["power_w"])
    assert close(s.reactive_power[0], 576 * EXACT["power_w"])
    assert close(s.reactive_power[1], 549 * EXACT["power_w"])
    assert close(s.apparent_power[0], 4_219 * EXACT["power_w"])
    assert close(s.apparent_power[1], 3_915 * EXACT["power_w"])
    assert s.power_factor == (15_000 / 32768, -9_000 / 32768)


def test_frequency_and_power_factor_do_not_depend_on_the_resolution():
    a = scale(outputs(), RES)
    b = scale(outputs(), Resolution(1.0, 1.0, 1.0))
    assert a.frequency == b.frequency
    assert a.power_factor == b.power_factor
    assert close(b.voltage, Fraction(2301)) and close(b.current[1], Fraction(1702))


@pytest.mark.parametrize(
    ("status", "positive"),
    [
        (0x0000, set()),
        (SIGN_PA_CH1, {"p1"}),
        (SIGN_PR_CH1, {"q1"}),
        (SIGN_PA_CH2, {"p2"}),
        (SIGN_PR_CH2, {"q2"}),
        (0x00F0, {"p1", "q1", "p2", "q2"}),
        (0xFF0F, set()),  # every flag set, no sign bit
        (0x0050, {"p1", "p2"}),
        (0x00A0, {"q1", "q2"}),
    ],
)
def test_active_and_reactive_power_take_their_own_sign_bit(status, positive):
    s = scale(outputs(status=status), RES)
    got = {
        "p1": s.power[0] > 0,
        "p2": s.power[1] > 0,
        "q1": s.reactive_power[0] > 0,
        "q2": s.reactive_power[1] > 0,
    }
    assert {k for k, v in got.items() if v} == positive
    # Magnitudes unchanged; apparent power, current and PF never signed by the bits.
    assert close(abs(s.power[0]), 2_003 * EXACT["power_w"])
    assert close(abs(s.reactive_power[1]), 549 * EXACT["power_w"])
    assert close(s.apparent_power[0], 4_219 * EXACT["power_w"])
    assert close(s.current[0], 1_834 * EXACT["current_a"])
    assert s.power_factor == (15_000 / 32768, -9_000 / 32768)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0x7FFF, 32767 / 32768),  # the largest, never forced to 1
        (-32768, -1.0),
        (0, 0.0),
        (-16384, -0.5),
        (1, 2.0**-15),
        (-1, -(2.0**-15)),
        (16384, 0.5),
    ],
)
def test_power_factor_is_the_signed_register_over_32768(raw, expected):
    s = scale(outputs(power_factor=(raw, -raw if raw != -32768 else 0)), RES)
    assert s.power_factor[0] == expected
    assert s.power_factor[0] != 1.0


def test_u32_extremes_scale_without_loss():
    top = 0xFFFFFFFF
    s = scale(
        outputs(
            status=0x0000,
            current=(top, top),
            active_power=(top, 0),
            reactive_power=(top, top),
            apparent_power=(top, top),
        ),
        Resolution(0.1, 0.0001, 0.01),
    )
    assert close(s.current[0], top * Fraction("0.0001"))  # 429496.7295 A
    assert close(s.power[0], -top * Fraction("0.01"))  # -42949672.95 W, sign bit clear
    assert s.power[1] == 0  # zero stays zero whatever the sign bit
    assert close(s.reactive_power[1], -top * Fraction("0.01"))
    assert close(s.apparent_power[1], top * Fraction("0.01"))


def test_u16_extremes():
    s = scale(outputs(voltage=0xFFFF, frequency=0xFFFF), Resolution(0.1, 0.0001, 0.01))
    assert close(s.voltage, 0xFFFF * Fraction("0.1"))
    assert close(s.frequency, Fraction(0xFFFF, 1000))


def test_value_of_picks_the_device_or_the_channel_value():
    s = scale(outputs(), RES)
    assert value_of(s, "voltage", None) == s.voltage
    assert value_of(s, "frequency", None) == s.frequency
    for index in (1, 2):
        k = index - 1
        assert value_of(s, "current", index) == s.current[k]
        assert value_of(s, "power", index) == s.power[k]
        assert value_of(s, "reactive_power", index) == s.reactive_power[k]
        assert value_of(s, "apparent_power", index) == s.apparent_power[k]
        assert value_of(s, "power_factor", index) == s.power_factor[k]
    assert value_of(s, "current", 1) != value_of(s, "current", 2)
