"""Frames, replies and registers (datasheet section 4 and table 6-1, docs/protocol.md).

The datasheet's example frames are codec vectors; payloads are laid out by hand
at the addresses of table 6-1 (little-endian), not with the driver's layout.
The five writes of N and their replies come from ADR 0024 ("Write policy").
"""

import json

import pytest
from mcp39f.errors import Mcp39fError
from mcp39f.protocol import constants, frames, registers
from mcp39f.protocol.frames import Fault
from mcp39f_support import (
    ACK,
    CSFAIL,
    DATA_DIR,
    HEADER,
    NAK,
    READS,
    STATUS_NAMES,
    ack_reply,
    read_request,
    write_request,
)

# Datasheet tables 4-2 .. 4-11: (frame without its checksum, checksum).
DATASHEET_FRAMES = [
    ("4-2 register read", "a5084100024e20", 0x5E),
    ("4-4 set address pointer", "a50641 0002", 0xEE),
    ("4-5 save to flash", "a50453", 0xFC),
    ("4-6 page read eeprom", "a5054201", 0xED),
    ("4-8 bulk erase eeprom", "a5044f", 0xF8),
    ("4-9 auto-calibrate gain", "a5055a03", 0x07),
    ("4-10 auto-calibrate reactive gain", "a5057a01", 0x25),
    ("4-11 auto-calibrate frequency", "a50476", 0x1F),
]


@pytest.mark.parametrize(
    ("body", "expected"), [c[1:] for c in DATASHEET_FRAMES], ids=[c[0] for c in DATASHEET_FRAMES]
)
def test_checksum_matches_the_datasheet_examples(body, expected):
    assert frames.checksum(bytes.fromhex(body.replace(" ", ""))) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [(b"", 0), (b"\xff\x01", 0), (b"\xff\xff", 0xFE), (bytes(range(256)), 128), (b"\x80" * 3, 128)],
)
def test_checksum_is_the_sum_modulo_256(data, expected):
    assert frames.checksum(data) == expected


def test_read_frame_is_table_4_2_byte_for_byte():
    assert frames.read_frame(0x0002, 32) == bytes.fromhex("a5084100024e205e")


@pytest.mark.parametrize(("address", "count"), READS)
def test_the_six_reads_are_built_as_the_datasheet_says(address, count):
    assert frames.read_frame(address, count) == read_request(address, count)


def test_every_count_from_1_to_32_is_built():
    for count in range(1, 33):
        for address in (0x0000, 0x0002, 0x1234, 0xFFFF):
            assert frames.read_frame(address, count) == read_request(address, count)


def test_every_address_is_built_big_endian():
    for address in range(0x10000):
        frame = frames.read_frame(address, 1)
        assert frame[3:5] == bytes([address >> 8, address & 0xFF])
        assert frame[-1] == sum(frame[:-1]) % 256


@pytest.mark.parametrize(("address", "count"), [(0, 0), (0, 33), (0, -1), (-1, 1), (0x10000, 1)])
def test_a_count_or_address_out_of_range_is_refused(address, count):
    with pytest.raises((ValueError, Mcp39fError)):
        frames.read_frame(address, count)


def test_the_id_probe_is_the_lone_5a():
    assert frames.ID_PROBE == b"\x5a"


# --------------------------------------------------------------------------- the writes of N

# ADR 0024, "Write policy": A5 0A 41 00 A8 4D 02 0n 00 cs, cs = 0xE7 + n.
ADR_0024_WRITES = {
    0: "a50a4100a84d020000e7",
    1: "a50a4100a84d020100e8",
    2: "a50a4100a84d020200e9",
    3: "a50a4100a84d020300ea",
    4: "a50a4100a84d020400eb",
}


@pytest.mark.parametrize("n", range(5))
def test_the_write_of_n_is_adr_0024s_frame_byte_for_byte(n):
    frame = frames.accumulation_n_frame(n)
    assert isinstance(frame, bytes)
    assert frame == bytes.fromhex(ADR_0024_WRITES[n])


@pytest.mark.parametrize("n", range(5))
def test_the_write_of_n_follows_the_datasheets_frame_rules(n):
    """Table 4-3 (register write) and 4.2 (checksum): header, 10 bytes, set the pointer
    to 0x00A8, write 2 bytes LSB first, the sum of the other bytes modulo 256."""
    frame = frames.accumulation_n_frame(n)
    assert frame == write_request(0x00A8, n.to_bytes(2, "little"))
    assert len(frame) == frame[1] == 10
    assert (frame[2], frame[3:5], frame[5], frame[6], frame[7:9]) == (
        0x41,
        b"\x00\xa8",
        0x4D,
        2,
        bytes([n, 0]),
    )
    assert frame[-1] == sum(frame[:-1]) % 256 == 0xE7 + n
    assert HEADER not in frame[1:]  # ADR 0024: the header still only starts a frame


@pytest.mark.parametrize("n", [-1, 5, 6, 15, 16, 255, 256, 260, -256, 0x10000, 0x10004])
def test_the_write_of_any_other_n_is_refused(n):
    """0..4 only: also the values whose low byte (or low 16 bits) is 0..4."""
    with pytest.raises(ValueError):
        frames.accumulation_n_frame(n)


def test_the_write_constants_are_the_datasheets():
    """Table 4-3's register write command, register 0x00A8 (N), a 10-byte frame."""
    assert (constants.CMD_WRITE, constants.ACCUMULATION_N_ADDR, constants.WRITE_FRAME_BYTES) == (
        0x4D,
        0x00A8,
        10,
    )


def test_a_lone_ack_acknowledges_a_write():
    assert frames.parse_write_reply(bytes([ACK])) is None


def test_no_answer_to_a_write_is_a_timeout():
    assert frames.parse_write_reply(b"") is Fault.TIMEOUT


def test_a_lone_nak_to_a_write_is_nak():
    assert frames.parse_write_reply(bytes([NAK])) is Fault.NAK


def test_a_lone_csfail_to_a_write_is_checksum_failed():
    assert frames.parse_write_reply(bytes([CSFAIL])) is Fault.CHECKSUM_FAILED


def _bad_write_replies():
    yield "ack-twice", b"\x06\x06"
    yield "ack-then-nul", b"\x06\x00"
    yield "ack-then-nak", b"\x06\x15"
    yield "ack-then-csfail", b"\x06\x51"
    yield "ack-then-garbage", b"\x06\xff\xff\xff"
    yield "nak-then-id", b"\x15\x03"
    yield "nak-twice", b"\x15\x15"
    yield "nak-then-ack", b"\x15\x06"
    yield "csfail-then-more", b"\x51\x00"
    yield "ff", b"\xff"
    yield "nul", b"\x00"
    yield "header", b"\xa5"
    yield "ack-read-reply", ack_reply(b"\x04\x00")  # what a read of 0x00A8 would get
    yield "ack-frame-a-reply", ack_reply(bytes(range(1, 33)))


@pytest.mark.parametrize(
    "reply", [c[1] for c in _bad_write_replies()], ids=[c[0] for c in _bad_write_replies()]
)
def test_anything_else_is_a_bad_write_reply(reply):
    assert frames.parse_write_reply(reply) is Fault.BAD_REPLY


def test_every_single_byte_but_ack_nak_and_csfail_is_a_bad_write_reply():
    expected = {ACK: None, NAK: Fault.NAK, CSFAIL: Fault.CHECKSUM_FAILED}
    for value in range(256):
        assert frames.parse_write_reply(bytes([value])) is expected.get(value, Fault.BAD_REPLY)


def test_an_ack_followed_by_any_byte_is_a_bad_write_reply():
    for value in range(256):
        assert frames.parse_write_reply(bytes([ACK, value])) is Fault.BAD_REPLY


# --------------------------------------------------------------------------- replies


PAYLOAD = bytes(range(1, 33))


@pytest.mark.parametrize("count", [1, 10, 12, 14, 16, 20, 32])
def test_a_valid_ack_reply_gives_its_payload(count):
    payload = bytes((7 * k + 3) % 256 for k in range(count))
    assert frames.parse_reply(ack_reply(payload), count) == payload


def _bad_reply_cases():
    good = ack_reply(PAYLOAD)
    yield "short-by-one", good[:-1]
    yield "ack-only", good[:1]
    yield "ack-and-length", good[:2]
    yield "extra-byte", good + b"\x00"
    yield (
        "wrong-length-byte",
        good[:1]
        + bytes([good[1] + 1])
        + good[2:-1]
        + bytes([(sum(good[:1]) + good[1] + 1 + sum(good[2:-1])) % 256]),
    )
    yield "wrong-checksum", good[:-1] + bytes([(good[-1] + 1) % 256])
    yield "other-count", ack_reply(PAYLOAD[:12])
    yield "garbage", b"\xff" * 35
    yield "nak-then-more", bytes([NAK, 0x03])
    yield "csfail-then-more", bytes([CSFAIL, 0x00])
    yield "not-ack-header", bytes([0x07]) + good[1:-1] + bytes([(sum(good[1:-1]) + 7) % 256])
    yield "single-other-byte", b"\x00"


@pytest.mark.parametrize(
    ("reply",), [(c[1],) for c in _bad_reply_cases()], ids=[c[0] for c in _bad_reply_cases()]
)
def test_anything_else_is_a_bad_reply(reply):
    assert frames.parse_reply(reply, 32) is Fault.BAD_REPLY


def test_nothing_received_is_a_timeout():
    assert frames.parse_reply(b"", 32) is Fault.TIMEOUT


def test_a_lone_nak_is_nak():
    assert frames.parse_reply(bytes([NAK]), 32) is Fault.NAK


def test_a_lone_csfail_is_checksum_failed():
    assert frames.parse_reply(bytes([CSFAIL]), 32) is Fault.CHECKSUM_FAILED


def test_the_fault_kinds_are_the_five_documented_names():
    """docs/output-formats.md's five reasons, ``not_applied`` (ADR 0024 A1: a read-back
    showing another N after the write of N) among them."""
    assert sorted(str(f) for f in Fault) == [
        "bad_reply",
        "checksum_failed",
        "nak",
        "not_applied",
        "timeout",
    ]
    assert (
        str(Fault.TIMEOUT),
        str(Fault.NAK),
        str(Fault.CHECKSUM_FAILED),
        str(Fault.BAD_REPLY),
        str(Fault.NOT_APPLIED),
    ) == (
        "timeout",
        "nak",
        "checksum_failed",
        "bad_reply",
        "not_applied",
    )


@pytest.mark.parametrize("reply", [b"", bytes([NAK]), bytes([CSFAIL]), bytes([ACK]), b"\xff"])
def test_no_reply_parses_as_not_applied(reply):
    """``not_applied`` is the guard's verdict on a valid read-back, never a reply's."""
    assert frames.parse_reply(reply, 10) is not Fault.NOT_APPLIED
    assert frames.parse_write_reply(reply) is not Fault.NOT_APPLIED


@pytest.mark.parametrize(
    ("reply", "expected"), [(b"\x15\x03", 3), (b"\x15\x01", 1), (b"\x15\x04", 4), (b"\x15\x00", 0)]
)
def test_an_id_reply_is_nak_then_the_id_byte(reply, expected):
    assert frames.parse_id_reply(reply) == expected


@pytest.mark.parametrize(
    "reply", [b"", b"\x15", b"\x06\x03", b"\x03\x15", b"\x15\x03\x00", b"\x51\x03"]
)
def test_anything_else_is_not_an_id_reply(reply):
    assert frames.parse_id_reply(reply) is None


# --------------------------------------------------------------------------- registers


def _put(buf: bytearray, address: int, base: int, value: int, width: int, signed: bool = False):
    buf[address - base : address - base + width] = value.to_bytes(width, "little", signed=signed)


def _frame_a(**v) -> bytes:
    """Frame A laid out from table 6-1's addresses."""
    buf = bytearray(32)
    _put(buf, 0x0002, 2, v["status"], 2)
    _put(buf, 0x0004, 2, v["version"], 2)
    _put(buf, 0x0006, 2, v["voltage"], 2)
    _put(buf, 0x0008, 2, v["frequency"], 2)
    _put(buf, 0x000A, 2, v["pf1"], 2, signed=True)
    _put(buf, 0x000C, 2, v["pf2"], 2, signed=True)
    _put(buf, 0x000E, 2, v["i1"], 4)
    _put(buf, 0x0012, 2, v["i2"], 4)
    _put(buf, 0x0016, 2, v["p1"], 4)
    _put(buf, 0x001A, 2, v["p2"], 4)
    _put(buf, 0x001E, 2, v["q1"], 4)
    return bytes(buf)


def _frame_b(q2: int, s1: int, s2: int) -> bytes:
    buf = bytearray(12)
    _put(buf, 0x0022, 0x22, q2, 4)
    _put(buf, 0x0026, 0x22, s1, 4)
    _put(buf, 0x002A, 0x22, s2, 4)
    return bytes(buf)


VALUES = dict(
    status=0x1A5B,
    version=0xFB20,
    voltage=0xC1D2,
    frequency=0xBEEF,
    pf1=-12345,
    pf2=32767,
    i1=0x01020304,
    i2=0xFFFFFFFF,
    p1=0x8000_0001,
    p2=0x0A0B0C0D,
    q1=0x7FFFFFFF,
)


def test_frames_a_and_b_decode_per_table_6_1():
    out = registers.decode_outputs(_frame_a(**VALUES), _frame_b(0xDEADBEEF, 5, 0x10000))
    assert out.status == 0x1A5B
    assert out.version == 0xFB20
    assert out.voltage == 0xC1D2
    assert out.frequency == 0xBEEF
    assert out.power_factor == (-12345, 32767)
    assert out.current == (0x01020304, 0xFFFFFFFF)
    assert out.active_power == (0x80000001, 0x0A0B0C0D)
    assert out.reactive_power == (0x7FFFFFFF, 0xDEADBEEF)
    assert out.apparent_power == (5, 0x10000)


def test_power_factor_is_signed_and_the_others_unsigned():
    out = registers.decode_outputs(
        _frame_a(**{**VALUES, "pf1": -32768, "pf2": -1, "voltage": 0xFFFF, "frequency": 0x8000}),
        _frame_b(0x80000000, 0xFFFFFFFF, 0x80000000),
    )
    assert out.power_factor == (-32768, -1)
    assert (out.voltage, out.frequency) == (0xFFFF, 0x8000)
    assert out.apparent_power == (0xFFFFFFFF, 0x80000000)
    assert out.reactive_power[1] == 0x80000000


def test_the_words_of_frame_a():
    a = _frame_a(**VALUES)
    assert registers.status_of(a) == 0x1A5B
    assert registers.version_of(a) == 0xFB20
    assert registers.frequency_mhz(a) == 0xBEEF
    # The measurement: everything after the status and version words.
    assert registers.measurement_bytes(a) == a[4:]


def test_the_configuration_block():
    data = (
        (0x1B000000).to_bytes(4, "little")
        + (0x10000000).to_bytes(4, "little")
        + (4).to_bytes(2, "little")
    )
    conf = registers.decode_configuration(data)
    assert (conf.system_configuration, conf.event_configuration, conf.accumulation_n) == (
        0x1B000000,
        0x10000000,
        4,
    )


def test_the_calibration_blocks_of_the_bench_dump():
    """data/dump.json holds the bench registers; docs/hardware-testing.md, M1, their values."""
    image = {int(k, 16): v for k, v in json.loads((DATA_DIR / "dump.json").read_text()).items()}

    def block(address: int, count: int) -> bytes:
        return bytes(image[address + k] for k in range(count))

    cal = registers.decode_calibration(block(0x009C, 14), block(0x00AA, 20), block(0x00BE, 16))
    assert cal.apparent_power_divisor == (3, 3)
    assert (cal.voltage, cal.line_frequency) == (2200, 50000)
    assert cal.range == (0x00130C12, 0x00130C00)
    assert cal.current == (50000, 50000)
    assert cal.active_power == (110000, 110000)
    assert cal.reactive_power == (95263, 95263)
    conf = registers.decode_configuration(block(0x00A0, 10))
    assert (conf.system_configuration, conf.event_configuration, conf.accumulation_n) == (
        0x1B000000,
        0x10000000,
        4,
    )


def test_the_calibration_blocks_put_each_value_at_its_address():
    divisors = (7).to_bytes(2, "little") + (9).to_bytes(2, "little") + bytes(10)
    block_1 = b"".join(
        [
            (2201).to_bytes(2, "little"),
            (50001).to_bytes(2, "little"),
            (0x11223344).to_bytes(4, "little"),
            (101).to_bytes(4, "little"),
            (102).to_bytes(4, "little"),
            (103).to_bytes(4, "little"),
        ]
    )
    block_2 = b"".join(v.to_bytes(4, "little") for v in (0x55667788, 201, 202, 203))
    cal = registers.decode_calibration(divisors, block_1, block_2)
    assert cal.apparent_power_divisor == (7, 9)
    assert (cal.voltage, cal.line_frequency) == (2201, 50001)
    assert cal.range == (0x11223344, 0x55667788)
    assert (cal.current, cal.active_power, cal.reactive_power) == (
        (101, 201),
        (102, 202),
        (103, 203),
    )


@pytest.mark.parametrize("bit", range(13))
def test_each_status_bit_has_its_documented_name(bit):
    assert registers.bit_names(1 << bit) == [STATUS_NAMES[bit]]


def test_status_names_come_lowest_bit_first():
    assert registers.bit_names(0) == []
    assert registers.bit_names(0x1C03) == ["VSAG", "VSURGE", "EVENT1", "EVENT2", "AC_STATUS"]


@pytest.mark.parametrize("bit", [13, 14, 15])
def test_an_undocumented_bit_is_named_bit_n(bit):
    assert registers.bit_names(1 << bit) == [f"BIT{bit}"]


def test_undocumented_bits_take_their_place_in_bit_order():
    assert registers.bit_names(0xE001) == ["VSAG", "BIT13", "BIT14", "BIT15"]
    assert registers.bit_names(0xFFFF)[-4:] == ["AC_STATUS", "BIT13", "BIT14", "BIT15"]


def test_the_sign_bits_are_not_flags():
    assert registers.flag_bits(0x00F0) == 0
    assert registers.flag_bits(0xFFFF) == 0xFF0F
    for bit in range(16):
        expected = 0 if 4 <= bit <= 7 else 1 << bit
        assert registers.flag_bits(1 << bit) == expected
