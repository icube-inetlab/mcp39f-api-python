"""A pty that answers as an MCP39F511N (end-to-end runs without hardware).

    python -m mcp39f.tools.fake_meter [--image FILE.json] [--log CAPTURE.jsonl]
        [--link PATH] [--record FILE] [--control FILE] [--id 0x03]

Prints the pty path on stdout (one line, flushed), then answers until
SIGINT/SIGTERM: ``NAK + ID`` to the lone ID probe, the register bytes to a frame
of one "set address pointer" and one "register read", and a lone ACK to each of
the five frames that write the accumulation interval parameter N = 0..4, whose
two bytes (0x00A8, LSB first) it then holds. Any other frame with a good
checksum is a violation of the driver's write policy: it is answered NAK and
reported on stderr (``violation: <hex>``). A frame with a bad checksum is
answered CSFAIL; a byte that starts no frame is ignored.

Registers: ``--image`` is a JSON object ``{"0x00a0": 27, ...}`` (address ->
byte) laid over the built-in image, the values of the ADM00706 bench board.
``--log`` plays a capture's frames A and B over time, from its first frame A
on: each is written to the registers at its own offset (a frame B with the
frame A before it), so a driver polling the pty sees the captured results; the
capture's other lines (configuration reads, writes of N) are skipped. Without
a log the outputs never change.

``--record`` appends every byte received to a file. ``--control`` names a file
read before each answer: ``silent`` (no answer to anything, the ID probe
included, and a write of N is not taken: the board's mains input is off), or
``nak``, ``csfail`` or ``garbage`` (to register reads only; the ID probe, the
writes of N and other frames are answered as usual); anything else, or no
file, answers normally.
The last line on stderr is ``received N bytes, answered M, violations V``.
"""

import argparse
import json
import os
import select
import signal
import struct
import sys
import threading
import time
import tty
from pathlib import Path

from ..protocol.constants import (
    ACCUMULATION_N_ADDR,
    ACCUMULATION_N_BYTES,
    ACK,
    CMD_READ,
    CMD_SET_POINTER,
    CSFAIL,
    FRAME_A_ADDR,
    FRAME_A_BYTES,
    FRAME_B_ADDR,
    FRAME_B_BYTES,
    HEADER,
    ID_PROBE_BYTE,
    MAX_READ_BYTES,
    NAK,
    READ_FRAME_BYTES,
)
from ..protocol.frames import ACCUMULATION_N_FRAMES, checksum, reply_bytes
from ..transport import ReplayLog

REGISTERS = 0x100
MIN_FRAME_BYTES = 4  # header, length, one command byte, checksum
GARBAGE = 0xFF
# The bench board as read (docs/hardware-testing.md, M1): one result,
# then the divisors, configuration, N and calibration targets.
_BENCH_FRAME_A = "f00020fbe60800c39e3cc63a3d070000a4060000cf070000f20600001f020000"
_BENCH_FRAME_B = "07020000691000000c0f0000"
_BENCH_CONFIGURATION = struct.pack(
    "<HHIIHHHIIIIIIII",
    3, 3, 0x1B000000, 0x10000000, 4,  # divisors, system and event configuration, N
    2200, 50000, 0x00130C12, 50000, 110000, 95263,  # targets and range, channel 1
    0x00130C00, 50000, 110000, 95263,  # range and targets, channel 2
)  # fmt: skip
_BENCH_CONFIGURATION_ADDR = 0x009C
# The reads a capture's results are made of (--log).
_OUTPUT_READS = ((FRAME_A_ADDR, FRAME_A_BYTES), (FRAME_B_ADDR, FRAME_B_BYTES))


def bench_image() -> bytearray:
    image = bytearray(REGISTERS)
    for address, data in (
        (FRAME_A_ADDR, bytes.fromhex(_BENCH_FRAME_A)),
        (FRAME_B_ADDR, bytes.fromhex(_BENCH_FRAME_B)),
        (_BENCH_CONFIGURATION_ADDR, _BENCH_CONFIGURATION),
    ):
        image[address : address + len(data)] = data
    return image


def timeline(path: Path) -> list[tuple[int, int, bytes]]:
    """A capture's frames A and B as register updates: (offset ns from the first
    frame A, address, data)."""
    updates: list[tuple[int, int, bytes]] = []
    origin: int | None = None
    offset = 0
    for tx in ReplayLog(path).transactions():
        size = reply_bytes(tx.count)
        is_output = (tx.address, tx.count) in _OUTPUT_READS and tx.written is None
        if not is_output or len(tx.reply) != size or tx.reply[0] != ACK:
            continue
        if origin is None:
            origin = tx.t_done_ns
        if tx.address != FRAME_B_ADDR:  # a frame B belongs to the frame A read before it
            offset = tx.t_done_ns - origin
        updates.append((offset, tx.address, tx.reply[2:-1]))
    return updates


class FakeMeter:
    def __init__(
        self,
        image: bytearray,
        updates: list[tuple[int, int, bytes]],
        id_byte: int,
        control: Path | None,
    ) -> None:
        self._image = image
        self._updates = updates
        self._next_update = 0
        self._origin_ns: int | None = None
        self._id_byte = id_byte
        self._control = control
        self._rx = bytearray()
        self.answered = 0
        self.violations = 0

    def feed(self, data: bytes) -> bytes:
        """Take the bytes received; the bytes to answer with."""
        self._rx += data
        out = b""
        while self._rx:
            first = self._rx[0]
            if first == ID_PROBE_BYTE:
                del self._rx[:1]
                out += self._answer(bytes([NAK, self._id_byte]), is_read=False)
            elif first != HEADER:
                del self._rx[:1]
            elif len(self._rx) < 2:
                break
            elif self._rx[1] < MIN_FRAME_BYTES:
                del self._rx[:1]
            elif len(self._rx) < self._rx[1]:
                break
            else:
                frame = bytes(self._rx[: self._rx[1]])
                del self._rx[: len(frame)]
                out += self._frame(frame)
        return out

    def _frame(self, frame: bytes) -> bytes:
        if frame[-1] != checksum(frame[:-1]):
            return self._answer(bytes([CSFAIL]), is_read=False)
        if frame in ACCUMULATION_N_FRAMES:
            reply = self._answer(bytes([ACK]), is_read=False)
            if reply:  # a silent meter (mains off) takes nothing
                end = ACCUMULATION_N_ADDR + ACCUMULATION_N_BYTES
                self._image[ACCUMULATION_N_ADDR:end] = frame[-1 - ACCUMULATION_N_BYTES : -1]
            return reply
        is_read = (
            len(frame) == READ_FRAME_BYTES
            and frame[2] == CMD_SET_POINTER
            and frame[5] == CMD_READ
            and 1 <= frame[6] <= MAX_READ_BYTES
        )
        if not is_read:
            self.violations += 1
            print(f"violation: {frame.hex()}", file=sys.stderr, flush=True)
            return self._answer(bytes([NAK]), is_read=False)
        address, count = frame[3] << 8 | frame[4], frame[6]
        if address + count > REGISTERS:
            return self._answer(bytes([NAK]), is_read=False)
        if (address, count) == (FRAME_A_ADDR, FRAME_A_BYTES):
            self._advance()
        body = bytes([ACK, reply_bytes(count)]) + bytes(self._image[address : address + count])
        return self._answer(body + bytes([checksum(body)]), is_read=True)

    def _advance(self) -> None:
        """Apply the capture's updates that are due, counted from the first frame A read.

        On a frame A read only: a frame B always belongs to the frame A before it."""
        now_ns = time.monotonic_ns()
        if self._origin_ns is None:
            self._origin_ns = now_ns
        while self._next_update < len(self._updates):
            offset, address, data = self._updates[self._next_update]
            if offset > now_ns - self._origin_ns:
                break
            self._image[address : address + len(data)] = data
            self._next_update += 1

    def _answer(self, reply: bytes, is_read: bool) -> bytes:
        mode = ""
        if self._control is not None and self._control.is_file():
            mode = self._control.read_text().strip()
        if mode == "silent":
            return b""
        self.answered += 1
        if is_read and mode == "nak":
            return bytes([NAK])
        if is_read and mode == "csfail":
            return bytes([CSFAIL])
        if is_read and mode == "garbage":
            return bytes([GARBAGE]) * len(reply)
        return reply


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fake_meter", description=__doc__.splitlines()[0])
    parser.add_argument("--image", type=Path, help="JSON register image laid over the built-in")
    parser.add_argument("--log", type=Path, help="capture whose replies are played over time")
    parser.add_argument("--link", type=Path, help="symlink to create to the pty (removed at exit)")
    parser.add_argument("--record", type=Path, help="file to append every received byte to")
    parser.add_argument("--control", type=Path, help="file naming the answer mode")
    parser.add_argument("--id", type=lambda text: int(text, 0), default=0x03, help="ID byte")
    args = parser.parse_args(argv)
    image = bench_image()
    if args.image is not None:
        for address, value in json.loads(args.image.read_text()).items():
            image[int(address, 0)] = value
    updates = [] if args.log is None else timeline(args.log)
    meter = FakeMeter(image, updates, args.id, args.control)
    master, slave = os.openpty()
    tty.setraw(slave)  # bytes pass unchanged before the driver configures the port
    os.set_blocking(master, False)
    path = os.ttyname(slave)
    record = None if args.record is None else args.record.open("ab")  # before the port is announced
    if args.link:
        args.link.symlink_to(path)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    print(path, flush=True)
    received = 0
    try:
        while not stop.is_set():
            ready, _, _ = select.select([master], [], [], 0.05)
            if not ready:
                continue
            try:
                data = os.read(master, 4096)
            except OSError:  # no reader has the pty open any more: wait for the next one
                stop.wait(0.05)
                continue
            received += len(data)
            if record is not None:
                record.write(data)
                record.flush()
            reply = meter.feed(data)
            if reply:
                try:
                    os.write(master, reply)
                except BlockingIOError:
                    pass  # the reader stalled and the pty buffer is full: the reply is lost
    finally:
        if record is not None:
            record.close()
        if args.link:
            args.link.unlink(missing_ok=True)
        os.close(master)
        os.close(slave)
    print(
        f"received {received} bytes, answered {meter.answered}, violations {meter.violations}",
        file=sys.stderr,
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
