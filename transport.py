"""The serial port (one request, one reply) and the transaction log of a capture.

Every byte written passes ``frames.is_allowed`` in :meth:`SerialPort._write`,
the single place that writes: the ID probe, register reads and the one write
the driver sends, that of the accumulation interval N. The port is opened
exclusively twice over: pyserial's ``exclusive=True`` is an advisory flock that
a plain ``cat`` ignores, so the tty is also put in exclusive mode (TIOCEXCL):
any other open fails with EBUSY. A process with CAP_SYS_ADMIN (root on the
host, a privileged container) bypasses TIOCEXCL.

A reply is read against one deadline per request, with ``select`` on the port:
a request never takes longer than the reply timeout after its last byte left.
The input is flushed before each request, so a reply that came too late for its
own request is never taken for the next one's.
"""

import errno
import fcntl
import json
import os
import select
import termios
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import serial

from .errors import (
    PortBusyError,
    PortError,
    PortLostError,
    PortNotFoundError,
    PortPermissionError,
    RefusedFrameError,
    UsageError,
)
from .protocol.constants import (
    ACCUMULATION_N_ADDR,
    ACCUMULATION_N_BYTES,
    ACK,
    BAUD_RATE,
    ID_REPLY_BYTES,
    WRITE_REPLY_BYTES,
)
from .protocol.frames import (
    ID_PROBE,
    accumulation_n_frame,
    is_allowed,
    read_frame,
    reply_bytes,
)

REPLY_TIMEOUT_S = 0.1  # the longest reply seen on the bench took 11 ms

HINT_NOT_FOUND = "check the port path in the config (prefer /dev/serial/by-id/...)"
HINT_PERMISSION = "add the user to the dialout group and log in again"
HINT_BUSY = "another process holds the port: find it with fuser -v <port>"
HINT_LOST = "unplugged? Replug the board's USB cable and start a new run"
# pyserial reports a failed exclusive lock (its flock) by this text, without an errno.
_LOCK_FAILURE_TEXT = "exclusively lock"


@dataclass(frozen=True, slots=True)
class Transaction:
    """One register read, or the write of N, as it happened on the wire."""

    address: int
    count: int
    t_send_ns: int  # host monotonic, before the request was written
    t_done_ns: int  # host monotonic, when the read of the reply returned
    reply: bytes  # raw, as read: empty when nothing came
    written: bytes | None = None  # a write's data bytes, LSB first; None for a read


def port_error(port: str, exc: BaseException) -> PortError:
    """Map an open failure to its PortError kind, with a hint."""
    code = getattr(exc, "errno", None)
    detail = str(exc)
    if _LOCK_FAILURE_TEXT not in detail and isinstance(code, int):
        detail = f"cannot open: {os.strerror(code)}"
    if code in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
        return PortNotFoundError(port, detail, HINT_NOT_FOUND)
    if code in (errno.EACCES, errno.EPERM):
        return PortPermissionError(port, detail, HINT_PERMISSION)
    if code in (errno.EBUSY, errno.EAGAIN) or _LOCK_FAILURE_TEXT in detail:
        return PortBusyError(port, detail, HINT_BUSY)
    return PortError(port, detail)


class SerialPort:
    """115200 baud 8N1, exclusive; requests limited to the allowlist."""

    def __init__(self, path: str, reply_timeout_s: float = REPLY_TIMEOUT_S) -> None:
        self.path = path
        self._reply_timeout_s = reply_timeout_s
        try:
            self._serial = serial.Serial(path, BAUD_RATE, timeout=0, exclusive=True)
        except (serial.SerialException, OSError, ValueError) as exc:
            raise port_error(path, exc) from exc
        try:
            fcntl.ioctl(self._serial.fileno(), termios.TIOCEXCL)
        except OSError as exc:
            self._serial.close()
            raise port_error(path, exc) from exc

    def fileno(self) -> int:
        return int(self._serial.fileno())

    def transact(self, address: int, count: int) -> Transaction:
        """Read ``count`` bytes at ``address``: one request, its reply, both stamped."""
        frame = read_frame(address, count)
        try:
            self._serial.reset_input_buffer()
            t_send_ns = time.monotonic_ns()
            deadline = self._write(frame)
            reply = self._read(1, deadline)
            if reply == bytes([ACK]):
                reply += self._read(reply_bytes(count) - 1, deadline)
            t_done_ns = time.monotonic_ns()
        except (serial.SerialException, OSError, termios.error) as exc:
            raise self._lost(exc) from exc
        return Transaction(address, count, t_send_ns, t_done_ns, reply)

    def write_accumulation_n(self, n: int) -> Transaction:
        """Write N = ``n`` (0..4): one request, its one-byte reply (the lone ACK when the
        chip took it), both stamped. ValueError for another ``n``, before any byte."""
        frame = accumulation_n_frame(n)
        try:
            self._serial.reset_input_buffer()
            t_send_ns = time.monotonic_ns()
            deadline = self._write(frame)
            reply = self._read(WRITE_REPLY_BYTES, deadline)
            t_done_ns = time.monotonic_ns()
        except (serial.SerialException, OSError, termios.error) as exc:
            raise self._lost(exc) from exc
        written = n.to_bytes(ACCUMULATION_N_BYTES, "little")
        return Transaction(
            ACCUMULATION_N_ADDR, ACCUMULATION_N_BYTES, t_send_ns, t_done_ns, reply, written
        )

    def identify(self) -> bytes:
        """Send the lone ID probe; the raw answer (NAK + ID byte when a chip is there)."""
        try:
            self._serial.reset_input_buffer()
            deadline = self._write(ID_PROBE)
            return self._read(ID_REPLY_BYTES, deadline)
        except (serial.SerialException, OSError, termios.error) as exc:
            raise self._lost(exc) from exc

    def _lost(self, exc: BaseException) -> PortLostError:
        """The port failed in use. pyserial's flushes (tcflush, tcdrain) raise
        ``termios.error``, not an OSError, on a vanished tty: shown as an OSError."""
        if isinstance(exc, termios.error):
            exc = OSError(*exc.args)
        return PortLostError(self.path, f"request failed: {exc}", HINT_LOST)

    def _write(self, data: bytes) -> float:
        """Write an allowed frame, wait until it left; the deadline of its reply."""
        if not is_allowed(data):
            raise RefusedFrameError(
                f"refused to write {data.hex()}: not the ID probe, a register read "
                "or a write of N 0..4"
            )
        self._serial.write(data)
        while True:
            try:
                self._serial.flush()
                break
            except (OSError, termios.error) as exc:
                # A stop handler can interrupt tcdrain; retry the drain, not the frame.
                if not exc.args or exc.args[0] != errno.EINTR:
                    raise
        return time.monotonic() + self._reply_timeout_s

    def _read(self, size: int, deadline: float) -> bytes:
        """Up to ``size`` bytes, fewer when the deadline passes first."""
        fd = self.fileno()
        data = b""
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                break
            chunk = os.read(fd, size - len(data))
            if not chunk:
                raise OSError(errno.EIO, "the port is readable but returns no data")
            data += chunk
        return data

    def close(self) -> None:
        if self._serial.is_open:
            try:
                fcntl.ioctl(self._serial.fileno(), termios.TIOCNXCL)
            except OSError:
                pass  # the port is gone (unplugged): nothing left to unlock
        self._serial.close()

    def __enter__(self) -> "SerialPort":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def log_line(tx: Transaction) -> str:
    """A transaction as one line of a capture (docs/output-formats.md, "Capture")."""
    record: dict[str, int | str] = {"addr": tx.address, "count": tx.count}
    if tx.written is not None:
        record["write"] = tx.written.hex()
    record.update(t_send=tx.t_send_ns, t_done=tx.t_done_ns, reply=tx.reply.hex())
    return json.dumps(record, separators=(",", ":"))


class ReplayLog:
    """A capture: one transaction per line, read back without a port."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.is_file():
            raise UsageError(f"{self.path}: no such capture file")

    def transactions(self) -> Iterator[Transaction]:
        with self.path.open("rb") as lines:  # decoded line by line, inside the check
            for number, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    # Absent for a read; present, it must be hex (null is not).
                    written = bytes.fromhex(record["write"]) if "write" in record else None
                    yield Transaction(
                        address=int(record["addr"]),
                        count=int(record["count"]),
                        t_send_ns=int(record["t_send"]),
                        t_done_ns=int(record["t_done"]),
                        reply=bytes.fromhex(record["reply"]),
                        written=written,
                    )
                except (ValueError, KeyError, TypeError) as exc:
                    raise UsageError(
                        f"{self.path}: line {number}: not a transaction record ({exc!r})"
                    ) from exc
