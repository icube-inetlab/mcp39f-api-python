"""Helpers of the MCP39F511N driver's test suite.

Everything here is written from the specs (the datasheet's section 4 and table
6-1, docs/protocol.md, docs/output-formats.md, docs/configuration.md), never
imported from the driver's constants: frames, replies, register payloads and
the decode of expected values are built by hand, so a wrong driver cannot agree
with itself. The driver's public types (``Transaction``, ``Device``, ...) are
used only to feed it.
"""

from __future__ import annotations

import json
import os
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import tty
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
PACKAGE_DIR = TESTS_DIR.parent
PACKAGE_PARENT = PACKAGE_DIR.parent
DATA_DIR = TESTS_DIR / "data"

# --------------------------------------------------------------------------- spec literals

# Datasheet section 4 (never the driver's constants).
HEADER = 0xA5
ACK = 0x06
NAK = 0x15
CSFAIL = 0x51
ID_PROBE = bytes([0x5A])
SET_POINTER = 0x41
READ_N = 0x4E
WRITE_N = 0x4D  # table 4-3: register write, then the number of bytes and the bytes
ACCUMULATION_N_ADDRESS = 0x00A8  # ADR 0024: the accumulation interval parameter N, u16
ID_MCP39F511N = 0x03
ID_MCP39F511 = 0x01
ID_MCP39F511A = 0x04

# The six register reads of docs/protocol.md, "Write policy" (address, count).
FRAME_A = (0x0002, 32)
FRAME_B = (0x0022, 12)
CONFIGURATION = (0x00A0, 10)
DIVISORS = (0x009C, 14)
CALIBRATION_1 = (0x00AA, 20)
CALIBRATION_2 = (0x00BE, 16)
READS = (FRAME_A, FRAME_B, CONFIGURATION, DIVISORS, CALIBRATION_1, CALIBRATION_2)

NS = 1_000_000_000
MS = 1_000_000
POLL_NS = 20 * MS  # frame A on the 20 ms grid of N=1..4 (docs/architecture.md, "Polling")
PERIOD_50HZ_NS = 320 * MS  # 16 cycles of 50.000 Hz
# One result period minus two polls (docs/output-formats.md, "Results, `seq` and segments").
THRESHOLD_50HZ_NS = 280 * MS

# docs/protocol.md, "Status word" (bit -> name).
STATUS_NAMES = (
    "VSAG",
    "VSURGE",
    "OVERCURR1",
    "OVERPOW1",
    "SIGN_PA_CH1",
    "SIGN_PR_CH1",
    "SIGN_PA_CH2",
    "SIGN_PR_CH2",
    "OVERCURR2",
    "OVERPOW2",
    "EVENT1",
    "EVENT2",
    "AC_STATUS",
)
SIGN_BITS = 0x00F0

FAULT_KINDS = ("timeout", "nak", "checksum_failed", "bad_reply")

# docs/output-formats.md key orders.
MEASUREMENT_KEYS = [
    "t",
    "v",
    "record",
    "series",
    "device",
    "module",
    "kind",
    "module_sn",
    "channel",
    "name",
    "phase",
    "quantity",
    "unit",
    "value",
    "n",
    "seq",
    "segment",
    "flags",
]
RUN_KEYS = [
    "t",
    "v",
    "record",
    "driver",
    "driver_version",
    "format",
    "device",
    "device_sn",
    "mains_hz",
    "rows_per_s",
    "timestamp",
    "modules",
    "channels",
    "series",
    "resolution",
    "meter",
]
SUMMARY_KEYS = [
    "t",
    "v",
    "record",
    "device",
    "end_reason",
    "polls",
    "results",
    "values",
    "rows",
    "events",
    "queue",
    "silences",
    "timing",
]
EVENT_FIELDS = {
    "polls_failed": ["polls_failed", "reasons"],
    "device_silent": ["polls_failed", "reasons"],
    "device_restored": ["silent_ms", "polls_failed", "reasons"],
    "polling_stalled": ["gap_ms"],
    "status_changed": ["status", "set", "cleared"],
    "queue_overflow": ["readings"],
    "accumulation_n_set": ["n_found", "n_set"],  # ADR 0024 A1: the N the chip held, the N set
}
CHANNEL_QUANTITIES = ("current", "power", "reactive_power", "apparent_power", "power_factor")
UNITS = {
    "voltage": "V",
    "frequency": "Hz",
    "current": "A",
    "power": "W",
    "reactive_power": "var",
    "apparent_power": "VA",
    "power_factor": "",
}

# --------------------------------------------------------------------------- frames


def checksum(data: bytes) -> int:
    """Datasheet 4.2: the sum of every byte of the frame modulo 256."""
    return sum(data) % 256


def read_request(address: int, count: int) -> bytes:
    """Datasheet table 4-2: header, 8, set pointer hh ll, read nn, checksum."""
    body = bytes([HEADER, 0x08, SET_POINTER, address >> 8, address & 0xFF, READ_N, count])
    return body + bytes([checksum(body)])


def ack_reply(payload: bytes) -> bytes:
    """Datasheet 4.1/4.5: ACK, number of bytes in the frame, data, checksum."""
    body = bytes([ACK, len(payload) + 3]) + payload
    return body + bytes([checksum(body)])


def write_request(address: int, data: bytes) -> bytes:
    """Datasheet table 4-3: header, number of bytes, set pointer hh ll, write nn, the
    nn bytes (LSB first), checksum."""
    body = bytes([SET_POINTER, address >> 8, address & 0xFF, WRITE_N, len(data)]) + data
    head = bytes([HEADER, len(body) + 3])
    return head + body + bytes([checksum(head + body)])


def accumulation_write(n: int) -> bytes:
    """ADR 0024, "Write policy": N = n written at 0x00A8, two bytes LSB first."""
    return write_request(ACCUMULATION_N_ADDRESS, bytes([n, 0]))


SEVEN_REQUESTS: tuple[bytes, ...] = (ID_PROBE, *(read_request(a, c) for a, c in READS))
# ADR 0024: the five writes of N = 0..4, ``A5 0A 41 00 A8 4D 02 0n 00`` and E7 + n.
WRITE_REQUESTS: tuple[bytes, ...] = tuple(accumulation_write(n) for n in range(5))
# Every request the driver may send: the lone 5A, the six reads, the five writes.
TWELVE_REQUESTS: tuple[bytes, ...] = SEVEN_REQUESTS + WRITE_REQUESTS


def split_requests(stream: bytes) -> tuple[list[bytes], int | None]:
    """Cut a written byte stream into the twelve allowed requests.

    Returns the requests found and the offset of the first byte that starts
    none of them (None when the whole stream is whole allowed requests). The
    twelve are prefix-free, so the cut is unique.
    """
    out: list[bytes] = []
    p = 0
    while p < len(stream):
        for request in TWELVE_REQUESTS:
            if stream.startswith(request, p):
                out.append(request)
                p += len(request)
                break
        else:
            return out, p
    return out, None


# The requests of a run on the wire (docs/protocol.md, "Requests", "Write policy" and
# "Configuration (start of a run)").
A_REQUEST = read_request(*FRAME_A)
B_REQUEST = read_request(*FRAME_B)
CONFIGURATION_REQUEST = read_request(*CONFIGURATION)  # the probe's, and the restart guard's
PROBE_REQUESTS = [ID_PROBE, CONFIGURATION_REQUEST, A_REQUEST]
CALIBRATION_REQUESTS = [read_request(*r) for r in (DIVISORS, CALIBRATION_1, CALIBRATION_2)]


def whole_requests(stream: bytes) -> list[bytes]:
    """The requests a written byte stream is made of; a test failure when any byte of
    it starts none of the twelve allowed requests, whole ("Write policy" of docs/protocol.md
    and ADR 0024). Callers that allow no write (``run_requests``, ``check_requests``)
    refuse them."""
    requests, bad = split_requests(stream)
    assert bad is None, f"byte {bad} starts no allowed request: {stream[bad : bad + 16].hex()}"
    assert b"".join(requests) == stream
    return requests


def run_requests(stream: bytes, written: int | None = None) -> list[bytes]:
    """``read`` or ``capture`` on the wire (ADR 0024 A1): the probe (the lone 5A, the
    configuration block, frame A); then, when the run start wrote (``written``: the
    run's N, which the chip did not hold), exactly that write and its read-back (the
    configuration block); then polls only: frame A; the configuration block only right
    after a frame A (the restart guard: a restoration, an UNCHANGED reading); frame B
    right after a frame A or right after a configuration read that follows one. No
    other write (``written`` None: none at all). Returns the polls' requests, in order."""
    requests = whole_requests(stream)
    assert requests[:3] == PROBE_REQUESTS, [r.hex() for r in requests[:3]]
    polls = requests[3:]
    if written is not None:
        start = [accumulation_write(written), CONFIGURATION_REQUEST]
        assert polls[:2] == start, [r.hex() for r in polls[:2]]
        polls = polls[2:]
    allowed = {A_REQUEST, B_REQUEST, CONFIGURATION_REQUEST}
    assert set(polls) <= allowed, {r.hex() for r in polls}
    for k, request in enumerate(polls):
        if request == CONFIGURATION_REQUEST:
            assert k > 0 and polls[k - 1] == A_REQUEST, k
        if request == B_REQUEST:
            before = polls[k - 1] if k > 0 else None
            if before == CONFIGURATION_REQUEST:
                before = polls[k - 2]
            assert before == A_REQUEST, k
    return polls


def line_request(record: dict) -> bytes:
    """The request a capture line stands for: the write of N its ``write`` key names
    (two bytes, LSB first), else the read of ``count`` bytes at ``addr``."""
    if "write" in record:
        return accumulation_write(int.from_bytes(bytes.fromhex(record["write"]), "little"))
    return read_request(record["addr"], record["count"])


# ADR 0024 A1: the N a run's ``-s S`` picks, the largest of 0..4 with 50 // 2^N >= S,
# written as the ADR's ranges: 1-3 -> 4, 4-6 -> 3, 7-12 -> 2, 13-25 -> 1, 26-50 -> 0.
# Without -s a run is at N=0 (every line-cycle result a row).
N_FOR_ROWS_PER_S: dict[int, int] = {
    **dict.fromkeys(range(1, 4), 4),
    **dict.fromkeys(range(4, 7), 3),
    **dict.fromkeys(range(7, 13), 2),
    **dict.fromkeys(range(13, 26), 1),
    **dict.fromkeys(range(26, 51), 0),
}
N_WITHOUT_S = 0


def check_requests(stream: bytes) -> list[bytes]:
    """``check`` on the wire: the probe, the three calibration reads (each once), then a
    frame A at once followed by frame B. The number of frame A reads is not pinned."""
    requests = whole_requests(stream)
    assert requests[:3] == PROBE_REQUESTS, [r.hex() for r in requests[:3]]
    assert requests[-2:] == [A_REQUEST, B_REQUEST], [r.hex() for r in requests[-2:]]
    others = [r for r in requests[3:-2] if r != A_REQUEST]
    assert sorted(others) == sorted(CALIBRATION_REQUESTS), [r.hex() for r in others]
    return requests


# --------------------------------------------------------------------------- registers


@dataclass(frozen=True)
class Regs:
    """One result in register units, as frames A and B carry it (docs/protocol.md)."""

    status: int = 0x00F0
    version: int = 0xFB21
    voltage: int = 2301  # 0x0006 u16
    frequency: int = 50_000  # 0x0008 u16, mHz
    pf: tuple[int, int] = (15_000, 14_500)  # 0x000A, 0x000C s16
    current: tuple[int, int] = (1_834, 1_702)  # 0x000E, 0x0012 u32
    power: tuple[int, int] = (2_003, 1_785)  # 0x0016, 0x001A u32 magnitudes
    reactive: tuple[int, int] = (576, 549)  # 0x001E (frame A), 0x0022 (frame B)
    apparent: tuple[int, int] = (4_219, 3_915)  # 0x0026, 0x002A (frame B)

    def frame_a(self) -> bytes:
        return struct.pack(
            "<HHHHhhIIIII",
            self.status,
            self.version,
            self.voltage,
            self.frequency,
            *self.pf,
            *self.current,
            *self.power,
            self.reactive[0],
        )

    def frame_b(self) -> bytes:
        return struct.pack("<III", self.reactive[1], *self.apparent)

    def with_(self, **changes: Any) -> Regs:
        return replace(self, **changes)

    def nth(self, k: int) -> Regs:
        """A result that differs from every other ``nth`` in every series but the
        frequency (it sets the result period: kept, so 50.000 Hz stays 320 ms)."""
        return replace(
            self,
            voltage=self.voltage + k,
            pf=(self.pf[0] + k, self.pf[1] - k),
            current=(self.current[0] + 3 * k, self.current[1] + 5 * k),
            power=(self.power[0] + 7 * k, self.power[1] + 11 * k),
            reactive=(self.reactive[0] + 13 * k, self.reactive[1] + 17 * k),
            apparent=(self.apparent[0] + 19 * k, self.apparent[1] + 23 * k),
        )


RESOLUTION = {"voltage_v": "0.1", "current_a": "0.0001", "power_w": "0.01"}


def expected_values(
    regs: Regs, resolution: dict[str, str] | None = None
) -> dict[tuple[int | None, str], Fraction]:
    """The exact value of every series, keyed (channel or None, quantity).

    docs/output-formats.md: V = reg x voltage_v, f = reg x 0.001, I = reg x
    current_a, P/Q/S = reg x power_w (P, Q negative when their status sign bit
    is clear), PF = s16 / 32768.
    """
    res = {k: Fraction(v) for k, v in (resolution or RESOLUTION).items()}

    def sign(bit: int) -> int:
        return 1 if regs.status & bit else -1

    out: dict[tuple[int | None, str], Fraction] = {
        (None, "voltage"): regs.voltage * res["voltage_v"],
        (None, "frequency"): Fraction(regs.frequency, 1000),
    }
    for ch, (pa, pr) in ((1, (0x0010, 0x0020)), (2, (0x0040, 0x0080))):
        k = ch - 1
        out[(ch, "current")] = regs.current[k] * res["current_a"]
        out[(ch, "power")] = sign(pa) * regs.power[k] * res["power_w"]
        out[(ch, "reactive_power")] = sign(pr) * regs.reactive[k] * res["power_w"]
        out[(ch, "apparent_power")] = regs.apparent[k] * res["power_w"]
        out[(ch, "power_factor")] = Fraction(regs.pf[k], 32768)
    return out


def regs_of(frame_a: bytes, frame_b: bytes) -> Regs:
    """The registers of payloads A (32 bytes) and B (12 bytes), table 6-1, little-endian."""
    st, ver, v, f, pf1, pf2, i1, i2, p1, p2, q1 = struct.unpack("<HHHHhhIIIII", frame_a)
    q2, s1, s2 = struct.unpack("<III", frame_b)
    return Regs(st, ver, v, f, (pf1, pf2), (i1, i2), (p1, p2), (q1, q2), (s1, s2))


def fixture_results(name: str = "poll-p20ms-60s.jsonl") -> tuple[int, list[tuple[int, Regs]]]:
    """A bench capture decoded by hand: the first frame A's t_done, then each result
    (a frame A whose bytes after status and version changed) with its frame B. Lines
    before the first frame A (a configuration read: the capture's head) are no poll."""
    lines = [json.loads(x) for x in (DATA_DIR / name).read_text().splitlines() if x.strip()]
    first = next(r["t_done"] for r in lines if (r["addr"], r["count"]) == FRAME_A)
    out: list[tuple[int, Regs]] = []
    previous = None
    for k, rec in enumerate(lines):
        if (rec["addr"], rec["count"]) != FRAME_A:
            continue
        reply = bytes.fromhex(rec["reply"])
        assert reply[:2] == bytes([ACK, 35]) and reply[-1] == checksum(reply[:-1])
        payload = reply[2:-1]
        if previous is not None and payload[4:] != previous:
            nxt = lines[k + 1]
            assert (nxt["addr"], nxt["count"]) == FRAME_B
            out.append((rec["t_done"], regs_of(payload, bytes.fromhex(nxt["reply"])[2:-1])))
        previous = payload[4:]
    return first, out


def config_image(
    *,
    system_configuration: int = 0x1C00A001,
    event_configuration: int = 0x00000420,
    accumulation_n: int = 4,
    divisors: tuple[int, int] = (3, 3),
    calibration_voltage: int = 2210,
    calibration_frequency: int = 50_010,
    ranges: tuple[int, int] = (0x00120B11, 0x00120B01),
    targets_1: tuple[int, int, int] = (40_000, 90_000, 70_001),
    targets_2: tuple[int, int, int] = (41_000, 91_000, 70_002),
) -> dict[int, bytes]:
    """The configuration and calibration blocks by address (table 6-1, little-endian)."""
    return {
        0x009C: struct.pack("<HH", *divisors),
        0x00A0: struct.pack("<IIH", system_configuration, event_configuration, accumulation_n),
        0x00AA: struct.pack("<HHI", calibration_voltage, calibration_frequency, ranges[0]),
        0x00B2: struct.pack("<III", *targets_1),
        0x00BE: struct.pack("<I", ranges[1]),
        0x00C2: struct.pack("<III", *targets_2),
    }


def configuration_reply(n: int, **configuration: Any) -> bytes:
    """The reply to the read of 10 bytes at 0x00A0 (system configuration, event
    configuration, N as a u16), the chip holding ``n`` (any u16: 0..4 or not)."""
    return ack_reply(config_image(accumulation_n=n, **configuration)[0x00A0])


def make_image(regs: Regs | None = None, **configuration: Any) -> bytearray:
    """A 256-byte register image: frames A and B from ``regs``, then the blocks."""
    image = bytearray(0x100)
    regs = regs or Regs()
    image[0x0002 : 0x0002 + 32] = regs.frame_a()
    image[0x0022 : 0x0022 + 12] = regs.frame_b()
    for address, data in config_image(**configuration).items():
        image[address : address + len(data)] = data
    return image


def image_json(image: bytes) -> str:
    """The ``--image`` shape of tools/fake_meter.py: {"0x00a0": 27, ...}."""
    return json.dumps({f"{a:#06x}": b for a, b in enumerate(image)})


# --------------------------------------------------------------------------- configuration


def toml_string(text: str) -> str:
    """A TOML basic string; characters above the BMP as \\U escapes (json.dumps
    would write surrogate pairs, which TOML refuses)."""
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif 0x20 <= code < 0x7F:
            out.append(ch)
        elif code < 0x10000:
            out.append(f"\\u{code:04X}")
        else:
            out.append(f"\\U{code:08X}")
    out.append('"')
    return "".join(out)


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, Raw):
        return value.text
    raise TypeError(f"no TOML for {value!r}")


@dataclass(frozen=True)
class Raw:
    """A TOML value written as given (e.g. ``inf``, ``nan``, ``1e400``)."""

    text: str


def toml_text(devices: list[dict], top: dict | None = None) -> str:
    """``[[device]]`` tables, every value inline (the channels array included)."""
    lines = [f"{k} = {toml_value(v)}" for k, v in (top or {}).items()]
    for d in devices:
        lines.append("[[device]]")
        lines.extend(f"{k} = {toml_value(v)}" for k, v in d.items())
    return "\n".join(lines) + "\n"


def channel(index: int, name: str | None = None, **extra: Any) -> dict:
    d: dict[str, Any] = {"index": index, "name": name if name is not None else f"outlet {index}"}
    d.update(extra)
    return d


def device(
    name: str = "bench",
    port: str = "/dev/ttyACM0",
    *,
    channels: list[dict] | None = None,
    resolution: Any = None,
    **extra: Any,
) -> dict:
    d: dict[str, Any] = {"name": name, "port": port, "model": "MCP39F511N", "mains_hz": 50}
    d.update(extra)
    d["channels"] = channels if channels is not None else [channel(1), channel(2)]
    d["resolution"] = (
        resolution
        if resolution is not None
        else {"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01}
    )
    return d


def write_config(
    tmp_path: Path, devices: list[dict] | dict, *, top: dict | None = None, name: str = "mcp.toml"
) -> Path:
    if isinstance(devices, dict):
        devices = [devices]
    path = tmp_path / name
    path.write_text(toml_text(devices, top), encoding="utf-8")
    return path


def load_device(tmp_path: Path, d: dict | None = None):
    from mcp39f.config import load_config

    return load_config(write_config(tmp_path, d or device())).device()


def model_device(
    *,
    name: str = "bench",
    channels: tuple[tuple[int, str], ...] = ((1, "outlet 1"), (2, "outlet 2")),
    resolution: tuple[float, float, float] = (0.1, 0.0001, 0.01),
    port: str = "/dev/ttyACM0",
):
    """A ``Device`` built directly (unit tests that need no TOML)."""
    from mcp39f.config.model import Channel, Device, Resolution

    return Device(
        name=name,
        port=port,
        model="MCP39F511N",
        mains_hz=50,
        resolution=Resolution(*resolution),
        channels=tuple(Channel(index, cname) for index, cname in channels),
    )


# --------------------------------------------------------------------------- transactions


def tx(address: int, count: int, t_done: int, reply: bytes, rtt: int = 0):
    from mcp39f.transport import Transaction

    return Transaction(address, count, t_done - rtt, t_done, reply)


def tx_a(t_done: int, reply: bytes, rtt: int = 0):
    return tx(0x0002, 32, t_done, reply, rtt)


def tx_b(t_done: int, reply: bytes, rtt: int = 0):
    return tx(0x0022, 12, t_done, reply, rtt)


def tx_conf(t_done: int, reply: bytes, rtt: int = 0):
    """A read of the configuration block (10 bytes at 0x00A0)."""
    return tx(0x00A0, 10, t_done, reply, rtt)


def tx_write(t_done: int, n: int, reply: bytes = bytes([ACK]), rtt: int = 0):
    """The write of N = ``n`` (ADR 0024) as the transport logs it: the 2 bytes at 0x00A8,
    the two data bytes written (LSB first), the raw reply (a lone ACK when taken)."""
    from mcp39f.transport import Transaction

    return Transaction(ACCUMULATION_N_ADDRESS, 2, t_done - rtt, t_done, reply, bytes([n, 0]))


def fault_reply(kind: str, count: int = 32) -> bytes:
    """A raw reply that is the fault ``kind`` (docs/output-formats.md, "event")."""
    if kind == "timeout":
        return b""
    if kind == "nak":
        return bytes([NAK])
    if kind == "checksum_failed":
        return bytes([CSFAIL])
    if kind == "bad_reply":  # a reply cut short
        return ack_reply(bytes(count))[:-3]
    raise ValueError(kind)


class Drive:
    """Feeds a Detector as a poll does: frame A, then what the detector asks for:
    frame B, or the configuration block (ADR 0024's restart guard), which comes back
    at once, before frame B, showing the run's N (``chip_n`` another one).

    ``poll`` returns (reading, asked_b). A frame B the detector asks for while
    the test scripted none is a test failure; so is a write of N. ``conf_asked_at``
    lists the frame A stamps of the polls that read the configuration.
    """

    def __init__(self, detector, chip_n: int | None = None) -> None:
        self.det = detector
        self.chip_n = detector.accumulation_n if chip_n is None else chip_n
        self.b_asked_at: list[int] = []
        self.conf_asked_at: list[int] = []

    def poll(
        self,
        t_ns: int,
        a: bytes | Regs,
        b: bytes | Regs | None = None,
        *,
        b_at: int | None = None,
        rtt: int = 0,
    ):
        from mcp39f.device.polling import Request

        reply_a = ack_reply(a.frame_a()) if isinstance(a, Regs) else a
        step = self.det.on_a(tx_a(t_ns, reply_a, rtt))
        asked_b = False
        while isinstance(step, Request):
            if step is Request.CONFIGURATION:
                self.conf_asked_at.append(t_ns)
                step = self.det.on_configuration(tx_conf(t_ns, configuration_reply(self.chip_n)))
            elif step is Request.FRAME_B:
                if b is None:
                    raise AssertionError(f"frame B asked at {t_ns} where the test expected none")
                self.b_asked_at.append(t_ns)
                asked_b = True
                reply_b = ack_reply(b.frame_b()) if isinstance(b, Regs) else b
                done_b = b_at if b_at is not None else t_ns + rtt
                step = self.det.on_b(tx_b(done_b, reply_b, rtt))
            else:
                raise AssertionError(f"{step!r} asked at {t_ns}: no write in this test")
        return step, asked_b


@dataclass
class Chip:
    """Feeds a Detector poll by poll and answers each request it makes as the chip
    would (ADR 0024): frame B, the configuration block (the restart guard's read of
    N, then its read-back after a write), the write of N (a lone ACK: the chip then
    holds the run's N, which the poller writes). ``n`` is the N the chip holds.

    ``poll`` takes frame A's return stamp (``sent``: its request, default the same
    stamp) and payload, and per request kind an optional reply: ``b`` (Regs or raw;
    default frame B of ``a``), ``conf`` and ``readback`` (an N, any u16, or raw;
    default the chip's N), ``write`` (raw; default a lone ACK). ``at`` maps
    ``frame_b``, ``configuration``, ``write``, ``readback`` to (t_send, t_done);
    without it a request is sent when the previous read returned and returns
    ``step`` ns later. Returns (reading, the requests made after frame A, as
    strings). ``log`` keeps every transaction in order: the run as a capture."""

    det: Any
    n: int | None = None
    step: int = 0
    log: list = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.n is None:
            self.n = self.det.accumulation_n

    def poll(
        self,
        t: int,
        a: bytes | Regs,
        *,
        sent: int | None = None,
        b: bytes | Regs | None = None,
        conf: int | bytes | None = None,
        write: bytes | None = None,
        readback: int | bytes | None = None,
        at: dict[str, tuple[int, int]] | None = None,
    ):
        from mcp39f.device.polling import Request
        from mcp39f.transport import Transaction

        at = at or {}
        reply_a = ack_reply(a.frame_a()) if isinstance(a, Regs) else a
        first = Transaction(0x0002, 32, t if sent is None else sent, t, reply_a)
        self.log.append(first)
        step = self.det.on_a(first)
        asked: list[str] = []
        last = t
        while isinstance(step, Request):
            name = str(step)
            if step is Request.CONFIGURATION and "configuration" in asked:
                name = "readback"
            asked.append(str(step))
            t_send, t_done = at.get(name, (last, last + self.step))
            if step is Request.FRAME_B:
                regs_b = a if b is None else b
                if isinstance(regs_b, Regs):
                    reply = ack_reply(regs_b.frame_b())
                elif b is not None:
                    reply = bytes(b)
                else:
                    raise AssertionError(f"frame B asked at {t} where the test scripted none")
                txn = Transaction(0x0022, 12, t_send, t_done, reply)
                self.log.append(txn)
                step = self.det.on_b(txn)
            elif step is Request.CONFIGURATION:
                given = readback if name == "readback" else conf
                if given is None:
                    reply = configuration_reply(self.n)
                elif isinstance(given, int):
                    reply = configuration_reply(given)
                else:
                    reply = bytes(given)
                txn = Transaction(0x00A0, 10, t_send, t_done, reply)
                self.log.append(txn)
                step = self.det.on_configuration(txn)
            else:
                reply = bytes([ACK]) if write is None else bytes(write)
                if reply == bytes([ACK]):
                    self.n = self.det.accumulation_n  # the chip takes the write
                written = bytes([self.det.accumulation_n, 0])
                txn = Transaction(ACCUMULATION_N_ADDRESS, 2, t_send, t_done, reply, written)
                self.log.append(txn)
                step = self.det.on_write(txn)
            last = t_done
        return step, asked


class Cap:
    """A capture built poll by poll, every stamp chosen (t_send = t_done - rtt)."""

    def __init__(self, rtt: int = 2 * MS) -> None:
        self.tx: list = []
        self.rtt = rtt

    def a(self, t_done: int, a: bytes | Regs) -> Cap:
        reply = ack_reply(a.frame_a()) if isinstance(a, Regs) else a
        self.tx.append(tx_a(t_done, reply, self.rtt))
        return self

    def b(self, t_done: int, b: bytes | Regs) -> Cap:
        reply = ack_reply(b.frame_b()) if isinstance(b, Regs) else b
        self.tx.append(tx_b(t_done, reply, self.rtt))
        return self

    def conf(self, t_done: int, n: int | bytes) -> Cap:
        """A read of the configuration block showing N = ``n`` (or a raw reply)."""
        reply = configuration_reply(n) if isinstance(n, int) else n
        self.tx.append(tx_conf(t_done, reply, self.rtt))
        return self

    def write_n(self, t_done: int, n: int, reply: bytes = bytes([ACK])) -> Cap:
        """A write of N = ``n`` and its raw reply (a lone ACK when taken)."""
        self.tx.append(tx_write(t_done, n, reply, self.rtt))
        return self

    def ab(self, t_done: int, regs: Regs, b_after: int = 3 * MS) -> Cap:
        """A poll that shows a change: frame A, then its frame B ``b_after`` later."""
        return self.a(t_done, regs).b(t_done + b_after, regs)

    def idle(self, start: int, end: int, regs: Regs, step: int = POLL_NS) -> Cap:
        """Frame A polls (no change expected) at start, start + step, ... < end."""
        t = start
        while t < end:
            self.a(t, regs)
            t += step
        return self

    def lines(self) -> list[str]:
        """docs/output-formats.md, "Capture"; a write names its bytes after ``count``."""
        out = []
        for t in self.tx:
            record: dict[str, Any] = {"addr": t.address, "count": t.count}
            if getattr(t, "written", None) is not None:
                record["write"] = t.written.hex()
            record.update(t_send=t.t_send_ns, t_done=t.t_done_ns, reply=t.reply.hex())
            out.append(json.dumps(record))
        return out

    def write(self, path: Path) -> Path:
        path.write_text("".join(f"{line}\n" for line in self.lines()))
        return path


def run_replay(
    transactions: Iterable,
    dev=None,
    *,
    fmt: str = "rich",
    channels: list[str] | None = None,
    rows_per_s: int | None = None,
    start_ns: int = 0,
    mains_hz: int = 50,
    end_reason: str = "eof",
):
    """Detection + pipeline over transactions, as ``mcp39f replay`` chains them: the
    capture's head gives the detector (ADR 0024: a capture without a configuration
    read before its first frame A was made before it: N=4, no restart guard).

    Returns (lines, pipeline)."""
    from mcp39f.device.polling import read_head, replay
    from mcp39f.measure import select
    from mcp39f.pipeline import Pipeline

    dev = dev or model_device()
    selection = select(dev, fmt, channels)
    pipe = Pipeline(selection, rows_per_s, replay_start_ns=start_ns)
    lines: list[str] = []
    head, rest = read_head(transactions)
    for reading in replay(rest, head.detector(mains_hz)):
        lines += pipe.feed(reading)
    lines += pipe.finish(end_reason)
    assert_sparse_sorted(pipe.summary)
    return lines, pipe


def assert_sparse_sorted(summary: dict) -> None:
    """``polls.failed``, ``values.flagged`` and ``events``: only the reasons, flags and
    kinds that occurred, keys sorted, ``{}`` when none (the coordinator's rule)."""
    for d in (summary["polls"]["failed"], summary["values"]["flagged"], summary["events"]):
        assert list(d) == sorted(d), d
        assert all(type(v) is int and v > 0 for v in d.values()), d


# --------------------------------------------------------------------------- records


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def parse(line: str) -> dict:
    """One rich line, strict JSON (NaN and infinities refused)."""
    return json.loads(line, parse_constant=_refuse_constant)


def records(lines: Iterable[str]) -> list[dict]:
    return [parse(line) for line in lines]


_T = re.compile(r'^\{"t":(\d+)\.(\d{6}),"v":1,"record":"')


def t_us(line: str) -> int:
    """The exact ``t`` of a rich line in microseconds, from its text (no float)."""
    m = _T.match(line)
    assert m, f"no t with 6 decimals first: {line[:80]}"
    return int(m.group(1)) * 1_000_000 + int(m.group(2))


def us_of(t_ns: int) -> int:
    """Epoch ns truncated to the microsecond (docs: 6 decimals, truncated)."""
    return t_ns // 1000


def kinds(recs: list[dict]) -> list[str]:
    return [r["record"] if r["record"] != "event" else f"event:{r['event']}" for r in recs]


def measurements(recs: list[dict]) -> list[dict]:
    return [r for r in recs if r["record"] == "measurement"]


def events(recs: list[dict], kind: str | None = None) -> list[dict]:
    return [r for r in recs if r["record"] == "event" and (kind is None or r["event"] == kind)]


def by_seq(recs: list[dict]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for r in measurements(recs):
        out.setdefault(r["seq"], []).append(r)
    return out


def series_order(dev_name: str = "bench", channels: Iterable[int] = (1, 2)) -> list[str]:
    """docs/output-formats.md: voltage, frequency, then each channel's five quantities."""
    out = [f"{dev_name}/m0.u1/voltage", f"{dev_name}/m0.u1/frequency"]
    for ch in channels:
        out += [f"{dev_name}/m0.ch{ch}/{q}" for q in CHANNEL_QUANTITIES]
    return out


def series_key(series_id: str) -> tuple[int | None, str]:
    _, where, quantity = series_id.split("/")
    return (None if where == "m0.u1" else int(where.removeprefix("m0.ch")), quantity)


_VALUE = re.compile(r'"value":([^,]+),')


def value_text(line: str) -> str:
    m = _VALUE.search(line)
    assert m, line
    return m.group(1)


def assert_value(text: str, exact: Fraction, rel: float = 6e-10) -> None:
    """A printed value: a JSON float (``.`` or an exponent), at most 10
    significant digits, within ``rel`` of the exact number (%.10g)."""
    assert re.fullmatch(r"-?\d+(\.\d+)?(e[-+]\d+)?", text), text
    assert "." in text or "e" in text, f"{text} does not read as a JSON float"
    mantissa = text.lstrip("-").split("e")[0]
    if "." in mantissa:
        mantissa = mantissa.rstrip("0").rstrip(".")
    digits = mantissa.replace(".", "").lstrip("0")
    assert len(digits) <= 10, f"{text} has more than 10 significant digits"
    printed = Fraction(text)
    if exact == 0:
        assert printed == 0, text
    else:
        assert abs(printed - exact) <= Fraction(rel) * abs(exact), (text, float(exact))


def nonzero(d: dict) -> dict:
    return {k: v for k, v in d.items() if v}


# --------------------------------------------------------------------------- clocks


class ScriptedClock:
    """A HostClock answering anchors from a list; counts the readings. Once the
    list is used up it repeats the last anchor (``strict``: a test failure)."""

    def __init__(self, *anchors: tuple[int, int], strict: bool = False) -> None:
        self.anchors = list(anchors)
        self.calls = 0
        self.strict = strict
        self._last = anchors[-1] if anchors else None

    def anchor(self) -> tuple[int, int]:
        self.calls += 1
        if self.anchors:
            self._last = self.anchors.pop(0)
            return self._last
        if self.strict or self._last is None:
            raise AssertionError("the clock was read more often than the test scripted")
        return self._last


class ReplyClock:
    """``time`` and ``select`` of the transport, on a clock frozen at 1000 s. Each select
    records its timeout; then a step lets the real select on the port run (the pty
    meter's reply) and moves the clock by the step, and a step of None (or no step
    left) lets the wait run out (the clock moves by the whole timeout, nothing read).
    Install it with ``monkeypatch.setattr(transport, "time", ...)`` and ``select``."""

    def __init__(self, *steps: float | None) -> None:
        self.now = 1_000.0
        self.steps = list(steps)
        self.timeouts: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def monotonic_ns(self) -> int:
        return round(self.now * 1e9)

    def select(self, rlist, wlist, xlist, timeout):
        self.timeouts.append(timeout)
        step = self.steps.pop(0) if self.steps else None
        if step is None:
            self.now += timeout
            return [], [], []
        ready, _, _ = select.select(rlist, [], [], 5)
        assert ready, "the pty meter never answered"
        self.now += step
        return ready, [], []


# --------------------------------------------------------------------------- pty meter


@dataclass
class Request:
    index: int
    raw: bytes
    t_recv: int
    kind: str  # "id", "read", "write" (one of the five of ADR 0024), "bad_checksum", "other"
    address: int | None = None
    count: int | None = None
    t_reply: int | None = None
    reply: bytes = b""


@dataclass
class Plan:
    """What the pty meter answers. Faults are keyed by the 0-based index of the
    frame A (``a``) or frame B (``b``) request: ``silent``, ``nak``, ``csfail``,
    ``garbage``, ``short`` (a reply cut short), ``stray`` (the reply plus one stray
    NAK byte), ``unplug`` (the master closed instead of an answer).

    ``w`` keys the writes of N (ADR 0024) the same way; the chip answers each with a
    lone ACK and takes its two bytes into 0x00A8..0x00A9. Faults: ``silent``,
    ``nak``, ``csfail``, ``garbage`` (FF), ``unplug``: N unchanged; ``double`` (the
    ACK twice) and ``stray`` (the ACK, then a stray NAK byte): N taken; ``ignored``
    (a lone ACK, N unchanged: a chip that acknowledged without taking it).

    ``conf`` keys the reads of the configuration block (0 the probe's, 1 the next
    one: the run start's read-back after a write) with the faults of frames A and B;
    ``conf_n`` gives the N such a read shows instead of the image's (any u16)."""

    a: dict[int, str] = field(default_factory=dict)
    b: dict[int, str] = field(default_factory=dict)
    id_reply: bytes | None = None  # None: NAK + the meter's ID byte
    delay_s: float = 0.0  # before every answer
    results: Callable[[int], Regs] | None = None  # frame A index -> the result shown
    # Close the master ``unplug_delay_s`` after answering frame A number ``unplug_after_a``:
    # the poller then sleeps until its next tick (between two polls).
    unplug_after_a: int | None = None
    unplug_delay_s: float = 0.008
    w: dict[int, str] = field(default_factory=dict)  # faults of the writes of N, by index
    conf: dict[int, str] = field(default_factory=dict)  # faults of the configuration reads
    conf_n: dict[int, int] = field(default_factory=dict)  # N shown by a configuration read


class PtyMeter:
    """A pty standing in for the meter's port, answered in-process.

    The test keeps the slave open (a pty whose slave closes is gone). A thread
    reads the master, records every byte, cuts the stream into requests by the
    datasheet's rules (the lone ID probe, or a frame as long as its second byte
    says) and answers each from a register image, as the chip does; each of the
    five writes of N (ADR 0024) is answered by a lone ACK and sets N in the image.
    """

    def __init__(self, image: bytearray | None = None, *, id_byte: int = 0x03, plan=None):
        self.image = bytearray(image) if image is not None else make_image()
        self.id_byte = id_byte
        self.plan = plan or Plan()
        self.received = bytearray()
        self.requests: list[Request] = []
        self.n_a = 0
        self.n_b = 0
        self.n_w = 0
        self.n_conf = 0
        self._buf = bytearray()
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        os.set_blocking(self.master, False)
        self.path = os.ttyname(self.slave)
        self.unplugged = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="pty-meter", daemon=True)

    def __enter__(self) -> PtyMeter:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(10)
        assert not self._thread.is_alive(), "the pty meter thread did not stop"
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def set_regs(self, regs: Regs) -> None:
        self.image[0x0002 : 0x0002 + 32] = regs.frame_a()
        self.image[0x0022 : 0x0022 + 12] = regs.frame_b()

    def inject(self, data: bytes) -> None:
        """Bytes that reach the port's input as if the chip had sent them; returns
        once they are queued on the slave (seen by select on the test's own fd)."""
        os.write(self.master, data)
        ready, _, _ = select.select([self.slave], [], [], 5)
        assert ready, "the injected bytes never reached the slave"

    def unplug(self) -> None:
        """Close the master, as an unplugged USB bridge hangs its tty up; returns
        once the hangup shows on the slave (bounded)."""
        if self.unplugged:
            return
        self.unplugged = True
        os.close(self.master)
        poller = select.poll()
        poller.register(self.slave, select.POLLHUP)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if any(ev & select.POLLHUP for _, ev in poller.poll(10)):
                return
        raise AssertionError("the pty slave never saw the hangup")

    # -- thread
    def _run(self) -> None:
        while not self._stop.is_set() and not self.unplugged:
            ready, _, _ = select.select([self.master], [], [], 0.01)
            if not ready:
                continue
            try:
                data = os.read(self.master, 4096)
            except BlockingIOError:
                continue
            except OSError:
                return
            now = time.monotonic_ns()
            self.received += data
            self._buf += data
            while True:
                request = self._next(now)
                if request is None:
                    break
                self._answer(request)
                if self.unplugged:
                    return

    def _next(self, now: int) -> Request | None:
        buf = self._buf
        if not buf:
            return None
        if buf[0] == ID_PROBE[0]:
            raw = bytes(buf[:1])
            del buf[:1]
            return self._record(Request(len(self.requests), raw, now, "id"))
        if buf[0] != HEADER:
            raw = bytes(buf[:1])
            del buf[:1]
            return self._record(Request(len(self.requests), raw, now, "other"))
        if len(buf) < 2 or len(buf) < max(buf[1], 2):
            return None
        raw = bytes(buf[: max(buf[1], 2)])
        del buf[: len(raw)]
        if checksum(raw[:-1]) != raw[-1]:
            return self._record(Request(len(self.requests), raw, now, "bad_checksum"))
        if len(raw) == 8 and raw[2] == SET_POINTER and raw[5] == READ_N and 1 <= raw[6] <= 32:
            address = raw[3] << 8 | raw[4]
            return self._record(Request(len(self.requests), raw, now, "read", address, raw[6]))
        if raw in WRITE_REQUESTS:
            request = Request(len(self.requests), raw, now, "write", ACCUMULATION_N_ADDRESS, 2)
            return self._record(request)
        return self._record(Request(len(self.requests), raw, now, "other"))

    def _record(self, request: Request) -> Request:
        self.requests.append(request)
        return request

    def _answer(self, request: Request) -> None:
        plan = self.plan
        mode = "ok"
        if request.kind == "id":
            reply = plan.id_reply if plan.id_reply is not None else bytes([NAK, self.id_byte])
        elif request.kind == "bad_checksum":
            reply = bytes([CSFAIL])
        elif request.kind == "other":
            reply = bytes([NAK]) if len(request.raw) > 1 else b""
        elif request.kind == "write":
            mode = plan.w.get(self.n_w, "ok")
            self.n_w += 1
            reply = {
                "ok": bytes([ACK]),
                "silent": b"",
                "nak": bytes([NAK]),
                "csfail": bytes([CSFAIL]),
                "garbage": b"\xff",
                "double": bytes([ACK, ACK]),
                "stray": bytes([ACK, NAK]),
                "ignored": bytes([ACK]),
            }.get(mode, b"")
            if mode == "unplug":
                self.unplug()
                return
            if mode in ("ok", "double", "stray"):
                # The chip takes the two bytes, LSB first, before it answers.
                address = ACCUMULATION_N_ADDRESS
                self.image[address : address + 2] = request.raw[7:9]
        else:
            assert request.address is not None and request.count is not None
            if (request.address, request.count) == FRAME_A:
                if plan.results is not None:
                    self.set_regs(plan.results(self.n_a))
                mode = plan.a.get(self.n_a, "ok")
                self.n_a += 1
            elif (request.address, request.count) == FRAME_B:
                mode = plan.b.get(self.n_b, "ok")
                self.n_b += 1
            end = request.address + request.count
            data = bytes(self.image[request.address : end])
            if (request.address, request.count) == CONFIGURATION:
                mode = plan.conf.get(self.n_conf, "ok")
                shown = plan.conf_n.get(self.n_conf)
                self.n_conf += 1
                if shown is not None:  # N is the block's last two bytes, LSB first
                    data = data[:8] + shown.to_bytes(2, "little")
            reply = ack_reply(data) if end <= len(self.image) else bytes([NAK])
            if mode == "silent":
                reply = b""
            elif mode == "nak":
                reply = bytes([NAK])
            elif mode == "csfail":
                reply = bytes([CSFAIL])
            elif mode == "garbage":
                reply = bytes([0xFF]) * len(reply)
            elif mode == "short":
                reply = reply[:-3]
            elif mode == "stray":
                reply = reply + bytes([NAK])
            elif mode == "unplug":
                self.unplug()
                return
        if plan.delay_s:
            time.sleep(plan.delay_s)
        # Stamped before the write: no reader can see the reply earlier.
        request.t_reply = time.monotonic_ns()
        request.reply = reply
        if reply:
            try:
                os.write(self.master, reply)
            except OSError:
                pass
        if (
            request.kind == "read"
            and (request.address, request.count) == FRAME_A
            and plan.unplug_after_a == self.n_a - 1
        ):
            time.sleep(plan.unplug_delay_s)
            self.unplug()

    # -- views
    def reads(self) -> list[tuple[int, int]]:
        return [(r.address, r.count) for r in self.requests if r.kind == "read"]  # type: ignore[misc]

    def writes(self) -> list[bytes]:
        """The two data bytes of each write of N received, in order."""
        return [r.raw[7:9] for r in self.requests if r.kind == "write"]

    def accumulation_n(self) -> int:
        """N as the image holds it (0x00A8, u16 little-endian)."""
        address = ACCUMULATION_N_ADDRESS
        return int.from_bytes(self.image[address : address + 2], "little")


def open_fds_to(path: Path) -> list[int]:
    """The descriptors of this process open on ``path`` (from /proc/self/fd)."""
    target = str(Path(path).resolve())
    found = []
    for name in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{name}") == target:
                found.append(int(name))
        except OSError:
            continue
    return found


# --------------------------------------------------------------------------- processes


def child_env(**extra: str) -> dict[str, str]:
    """The environment of a child Python: the package of this suite importable."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(PACKAGE_PARENT), env.get("PYTHONPATH", "")) if p
    )
    env.pop("PYTHONSTARTUP", None)
    env.update(extra)
    return env


def _terminal_signals() -> None:
    """In the child: INT and TERM back to their defaults (a CI runner may start
    jobs with SIGINT ignored, and a child inherits that)."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


def run_cli(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    """``python -m mcp39f ARGS`` in a child, bounded."""
    return subprocess.run(
        [sys.executable, "-m", "mcp39f", *args],
        capture_output=True,
        timeout=timeout,
        env=child_env(),
        preexec_fn=_terminal_signals,
    )


class CliChild:
    """``python -m mcp39f ARGS`` in its own session, for signals; bounded."""

    def __init__(self, *args: str) -> None:
        self.args = args
        self.proc: subprocess.Popen | None = None
        self.stdout = b""
        self.stderr = b""

    def __enter__(self) -> CliChild:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mcp39f", *self.args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env(),
            start_new_session=True,
            preexec_fn=_terminal_signals,
        )
        return self

    def signal_group(self, sig: int) -> None:
        assert self.proc is not None
        os.killpg(self.proc.pid, sig)

    def wait(self, timeout: float = 30) -> int:
        assert self.proc is not None
        out, err = self.proc.communicate(timeout=timeout)
        self.stdout += out
        self.stderr += err
        return self.proc.returncode

    def __exit__(self, *exc: object) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill()
            out, err = self.proc.communicate(timeout=10)
            self.stdout += out
            self.stderr += err


def wait_for(predicate: Callable[[], bool], timeout: float = 15, what: str = "") -> None:
    """Poll ``predicate`` until true; a test failure after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out after {timeout} s waiting for {what or predicate}")


def file_has(path: Path, needle: str) -> Callable[[], bool]:
    def check() -> bool:
        return path.exists() and needle in path.read_text(errors="replace")

    return check


class FakeMeterProc:
    """``python -m mcp39f.tools.fake_meter ARGS`` (code under test too): the pty
    path must be printed within 10 s; ended by SIGTERM (then SIGKILL) at exit."""

    def __init__(self, *args: str) -> None:
        self.args = list(args)
        self.proc: subprocess.Popen | None = None
        self.path = ""
        self.stderr = ""

    def __enter__(self) -> FakeMeterProc:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mcp39f.tools.fake_meter", *self.args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env(),
            preexec_fn=_terminal_signals,
        )
        assert self.proc.stdout is not None
        ready, _, _ = select.select([self.proc.stdout], [], [], 10)
        if not ready:
            self.__exit__()
            raise AssertionError("the fake meter printed no pty path within 10 s")
        self.path = self.proc.stdout.readline().decode().strip()
        return self

    def end(self) -> str:
        """SIGTERM, bounded wait; its whole stderr."""
        assert self.proc is not None
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        assert self.proc.stderr is not None and self.proc.stdout is not None
        self.stderr += self.proc.stderr.read().decode(errors="replace")
        self.proc.stdout.close()
        self.proc.stderr.close()
        return self.stderr

    def __exit__(self, *exc: object) -> None:
        if self.proc is not None and not self.proc.stderr.closed:  # type: ignore[union-attr]
            self.end()


def open_raw(path: str) -> int:
    """Open a pty slave as a plain raw tty (a client of the fake meter)."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    tty.setraw(fd)
    return fd


def exchange(fd: int, request: bytes, expect: int, timeout: float = 2.0) -> bytes:
    """Write ``request``, read until ``expect`` bytes came or ``timeout`` passed."""
    os.write(fd, request)
    data = b""
    deadline = time.monotonic() + timeout
    while len(data) < expect:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            break
        data += os.read(fd, expect - len(data))
    return data
