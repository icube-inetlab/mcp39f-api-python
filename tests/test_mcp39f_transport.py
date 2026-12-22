"""The serial port, the capture line, the capture reader and the threaded reader
(docs/architecture.md "Modules" and "Concurrency", docs/output-formats.md
"Capture", docs/troubleshooting.md, ADR 0024 "Write policy").

Port errors carry their kind and hint in a full ``str()``; a lost port is
``lost``; TIOCEXCL is observable only as non-root (CI runs as root: those tests
skip themselves). The reader's queue holds 512 readings and drops and counts
the rest. The write of N sends one of ADR 0024's five frames through the same
gate as every request and reads at most one byte (the lone ACK) against the
reads' 100 ms deadline.
"""

import errno
import fcntl
import json
import os
import select
import signal
import termios
import threading
import time
import types

import pytest
import serial
from mcp39f import transport
from mcp39f.device.polling import Kind, Reading
from mcp39f.errors import (
    PortBusyError,
    PortError,
    PortLostError,
    PortNotFoundError,
    PortPermissionError,
    RefusedFrameError,
    UsageError,
)
from mcp39f.protocol import frames
from mcp39f.reader import ThreadedReader
from mcp39f.transport import ReplayLog, SerialPort, Transaction, log_line, port_error
from mcp39f_support import (
    CONFIGURATION,
    CSFAIL,
    DATA_DIR,
    FRAME_A,
    FRAME_B,
    MS,
    NAK,
    Plan,
    PtyMeter,
    Regs,
    ReplyClock,
    accumulation_write,
    ack_reply,
    make_image,
    read_request,
    wait_for,
)

REFUSAL = "not the ID probe, a register read or a write of N 0..4"

HINT_NOT_FOUND = "check the port path in the config (prefer /dev/serial/by-id/...)"
HINT_PERMISSION = "add the user to the dialout group and log in again"
HINT_BUSY = "another process holds the port: find it with fuser -v <port>"
HINT_LOST = "unplugged? Replug the board's USB cable and start a new run"

ROOT = os.geteuid() == 0
non_root = pytest.mark.skipif(ROOT, reason="TIOCEXCL and file modes do not stop root")


# --------------------------------------------------------------------------- open errors


def test_a_missing_port_is_not_found(tmp_path):
    path = str(tmp_path / "ttyACM9")
    with pytest.raises(PortNotFoundError) as info:
        SerialPort(path)
    e = info.value
    assert (e.kind, e.port, e.hint) == ("not_found", path, HINT_NOT_FOUND)
    assert str(e) == f"{path}: cannot open: No such file or directory ({HINT_NOT_FOUND})"


@non_root
def test_a_port_without_permission_is_refused_as_permission():
    with PtyMeter() as meter:
        os.chmod(meter.path, 0)
        try:
            with pytest.raises(PortPermissionError) as info:
                SerialPort(meter.path)
        finally:
            os.chmod(meter.path, 0o620)
    e = info.value
    assert (e.kind, e.hint) == ("permission", HINT_PERMISSION)
    assert str(e) == f"{meter.path}: cannot open: Permission denied ({HINT_PERMISSION})"


def test_permission_denied_maps_to_permission_even_as_root(monkeypatch):
    real_open = os.open
    with PtyMeter() as meter:

        def refusing_open(path, *args, **kwargs):
            if str(path) == meter.path:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", refusing_open)
        with pytest.raises(PortPermissionError) as info:
            SerialPort(meter.path)
        monkeypatch.setattr(os, "open", real_open)
    assert str(info.value) == f"{meter.path}: cannot open: Permission denied ({HINT_PERMISSION})"


@non_root
def test_the_port_is_held_exclusively_through_tiocexcl():
    with PtyMeter() as meter:
        fd = os.open(meter.path, os.O_RDWR | os.O_NOCTTY)  # positive control: free before
        os.close(fd)
        port = SerialPort(meter.path)
        with pytest.raises(OSError) as info:
            os.open(meter.path, os.O_RDWR | os.O_NOCTTY)  # a plain open, no flock: EBUSY
        assert info.value.errno == errno.EBUSY
        port.close()
        fd = os.open(meter.path, os.O_RDWR | os.O_NOCTTY)  # free again after close
        os.close(fd)


def test_a_second_open_of_a_held_port_is_busy():
    with PtyMeter() as meter:
        with SerialPort(meter.path):
            with pytest.raises(PortBusyError) as info:
                SerialPort(meter.path)
        SerialPort(meter.path).close()  # free once the first one closed
    e = info.value
    assert (e.kind, e.port, e.hint) == ("busy", meter.path, HINT_BUSY)
    # CAP_SYS_ADMIN, not the user ID, decides which exclusive lock refuses the open.
    assert e.detail == "cannot open: Device or resource busy" or "exclusively lock" in e.detail
    assert str(e) == f"{meter.path}: {e.detail} ({HINT_BUSY})"


def test_a_port_locked_by_another_reader_is_busy():
    with PtyMeter() as meter:
        fd = os.open(meter.path, os.O_RDWR | os.O_NOCTTY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(PortBusyError) as info:
                SerialPort(meter.path)
        finally:
            os.close(fd)
    e = info.value
    assert e.kind == "busy" and "exclusively lock" in e.detail
    assert str(e) == f"{meter.path}: {e.detail} ({HINT_BUSY})"


def test_the_port_is_set_to_115200_baud_8n1(monkeypatch):
    """What is asked of the kernel: a pty keeps no parity or size, whatever is asked."""
    asked = []
    real = termios.tcsetattr

    def tcsetattr(fd, when, attributes):
        asked.append(attributes)
        real(fd, when, attributes)

    monkeypatch.setattr(termios, "tcsetattr", tcsetattr)
    with PtyMeter() as meter, SerialPort(meter.path):
        pass
    _, _, cflag, _, ispeed, ospeed, _ = asked[-1]
    assert ispeed == ospeed == termios.B115200
    framing = termios.CSIZE | termios.PARENB | termios.CSTOPB
    assert cflag & framing == termios.CS8


def test_a_regular_file_as_the_port_is_an_error_without_a_hint(tmp_path):
    path = tmp_path / "not-a-tty"
    path.write_text("x")
    with pytest.raises(PortError) as info:
        SerialPort(str(path))
    e = info.value
    assert type(e) is PortError and e.kind == "other"
    assert e.hint is None  # the adecwatts driver's convention: no hint is None
    assert str(e) == f"{path}: {e.detail}" and e.detail


def test_a_directory_as_the_port_is_an_error_without_a_hint(tmp_path):
    with pytest.raises(PortError) as info:
        SerialPort(str(tmp_path))
    e = info.value
    assert type(e) is PortError and e.kind == "other" and e.hint is None
    assert str(e) == f"{tmp_path}: cannot open: Is a directory"


@pytest.mark.parametrize(
    ("code", "kind", "hint"),
    [
        (errno.ENOENT, "not_found", HINT_NOT_FOUND),
        (errno.ENODEV, "not_found", HINT_NOT_FOUND),
        (errno.ENXIO, "not_found", HINT_NOT_FOUND),
        (errno.EACCES, "permission", HINT_PERMISSION),
        (errno.EPERM, "permission", HINT_PERMISSION),
        (errno.EBUSY, "busy", HINT_BUSY),
        (errno.EAGAIN, "busy", HINT_BUSY),
        (errno.EIO, "other", None),
        (errno.EISDIR, "other", None),
    ],
)
def test_port_error_maps_each_errno(code, kind, hint):
    e = port_error("/dev/x", OSError(code, os.strerror(code)))
    assert e.kind == kind
    assert e.hint == hint and (hint is not None or e.hint is None)
    tail = f" ({hint})" if hint is not None else ""
    assert str(e) == f"/dev/x: cannot open: {os.strerror(code)}{tail}"


def test_port_error_maps_a_lock_failure_without_errno_to_busy():
    e = port_error("/dev/x", RuntimeError("Could not exclusively lock port /dev/x"))
    assert (e.kind, str(e)) == (
        "busy",
        f"/dev/x: Could not exclusively lock port /dev/x ({HINT_BUSY})",
    )


# --------------------------------------------------------------------------- a lost port


def test_a_port_lost_while_waiting_for_a_reply_is_lost():
    with PtyMeter(plan=Plan(a={1: "unplug"})) as meter:
        with SerialPort(meter.path) as port:
            port.transact(*FRAME_A)
            with pytest.raises(PortLostError) as info:
                port.transact(*FRAME_A)
    e = info.value
    assert (e.kind, e.hint) == ("lost", HINT_LOST)
    assert str(e).startswith(f"{meter.path}: request failed: ")
    assert str(e).endswith(f" ({HINT_LOST})")


def test_a_port_lost_between_two_requests_is_lost():
    """An unplugged USB bridge hangs the tty up; the next request finds it gone."""
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            port.transact(*FRAME_A)
            meter.unplug()
            with pytest.raises(PortLostError) as info:
                port.transact(*FRAME_A)
    assert info.value.kind == "lost"
    assert str(info.value).endswith(f" ({HINT_LOST})")


def test_an_id_probe_on_a_lost_port_is_lost():
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            meter.unplug()
            with pytest.raises(PortLostError):
                port.identify()


# --------------------------------------------------------------------------- one request


def test_transact_reads_the_whole_reply_and_stamps_it():
    regs = Regs()
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            a = port.transact(*FRAME_A)
            b = port.transact(*FRAME_B)
    assert (a.address, a.count, a.reply) == (0x0002, 32, ack_reply(regs.frame_a()))
    assert (b.address, b.count, b.reply) == (0x0022, 12, ack_reply(regs.frame_b()))
    assert a.t_send_ns < a.t_done_ns <= b.t_send_ns < b.t_done_ns
    assert bytes(meter.received) == read_request(*FRAME_A) + read_request(*FRAME_B)


@pytest.mark.parametrize("mode", ["nak", "csfail", "garbage", "short"])
def test_a_faulty_reply_is_returned_raw(mode):
    with PtyMeter(plan=Plan(a={0: mode})) as meter:
        with SerialPort(meter.path) as port:
            tx = port.transact(*FRAME_A)
    good = ack_reply(Regs().frame_a())
    expected = {
        "nak": bytes([NAK]),
        "csfail": bytes([0x51]),
        "garbage": b"\xff",  # not an ACK: nothing more is read
        "short": good[:-3],
    }[mode]
    assert tx.reply == expected


def test_identify_returns_the_raw_answer():
    with PtyMeter(id_byte=0x04) as meter:
        with SerialPort(meter.path) as port:
            assert port.identify() == bytes([NAK, 0x04])
    assert bytes(meter.received) == b"\x5a"


OPERATIONS = ["identify", "transact", "write"]


def _wire(operation):
    """The bytes one public transport operation puts on the wire (the spec's, by hand)."""
    return {
        "identify": b"\x5a",
        "transact": read_request(0x0002, 32),
        "write": bytes.fromhex("a50a4100a84d020300ea"),  # ADR 0024: N = 3
    }[operation]


def _request(port, operation):
    """One public transport operation and its independently specified reply."""
    if operation == "identify":
        assert port.identify() == bytes([0x15, 0x03])
        return _wire(operation)
    if operation == "write":
        tx = port.write_accumulation_n(3)
        assert (tx.address, tx.count, tx.reply, tx.written) == (0x00A8, 2, b"\x06", b"\x03\x00")
        return _wire(operation)
    tx = port.transact(0x0002, 32)
    assert (tx.address, tx.count, tx.reply) == (0x0002, 32, ack_reply(Regs().frame_a()))
    return _wire(operation)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("interruptions", [1, 3])
@pytest.mark.parametrize("error_type", [termios.error, InterruptedError])
def test_an_interrupted_drain_retries_only_the_drain_without_resending(
        monkeypatch, operation, interruptions, error_type):
    """pyserial flush calls tcdrain directly; a handled signal can interrupt it."""
    real_drain = termios.tcdrain
    drains = []
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:

            def interrupted(fd):
                drains.append(fd)
                assert fd == port.fileno()
                if len(drains) <= interruptions:
                    raise error_type(errno.EINTR, os.strerror(errno.EINTR))
                real_drain(fd)

            monkeypatch.setattr(termios, "tcdrain", interrupted)
            expected = _request(port, operation)
            assert drains == [port.fileno()] * (interruptions + 1)
    assert bytes(meter.received) == expected
    assert len(meter.requests) == 1


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("error_type", [termios.error, OSError])
@pytest.mark.parametrize("code", [errno.EIO, errno.EBADF])
def test_a_drain_failure_other_than_eintr_is_still_a_lost_port(
        monkeypatch, operation, error_type, code):
    failure = error_type(code, os.strerror(code))
    drains = []
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:

            def fail(fd):
                drains.append(fd)
                assert len(drains) == 1, "a genuine drain failure was retried"
                raise failure

            monkeypatch.setattr(termios, "tcdrain", fail)
            with pytest.raises(PortLostError) as caught:
                _request(port, operation)
            assert caught.value.__cause__ is failure
            assert (caught.value.kind, caught.value.hint) == ("lost", HINT_LOST)
            assert drains == [port.fileno()]
            expected = _wire(operation)
            wait_for(lambda: bytes(meter.received) == expected, 2, "the single request")
    assert len(meter.requests) == 1


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "failure", [KeyboardInterrupt(), SystemExit(17)], ids=["interrupt", "exit"]
)
def test_a_drain_base_exception_propagates_unchanged_without_retry(monkeypatch, operation, failure):
    drains = []
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:

            def fail(fd):
                drains.append(fd)
                raise failure

            monkeypatch.setattr(termios, "tcdrain", fail)
            with pytest.raises(type(failure)) as caught:
                _request(port, operation)
            assert caught.value is failure
            assert drains == [port.fileno()]
            expected = _wire(operation)
            wait_for(lambda: bytes(meter.received) == expected, 2, "the single request")
    assert len(meter.requests) == 1


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("after", ["lost", "interrupt"])
def test_a_real_failure_after_an_interrupted_drain_is_not_swallowed(monkeypatch, operation, after):
    failure = (termios.error(errno.EIO, os.strerror(errno.EIO)) if after == "lost" else
               KeyboardInterrupt())
    drains = []
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:

            def interrupted_then_failed(fd):
                drains.append(fd)
                if len(drains) == 1:
                    raise termios.error(errno.EINTR, os.strerror(errno.EINTR))
                assert len(drains) == 2, "the second drain's genuine failure was retried"
                raise failure

            monkeypatch.setattr(termios, "tcdrain", interrupted_then_failed)
            expected_error = PortLostError if after == "lost" else KeyboardInterrupt
            with pytest.raises(expected_error) as caught:
                _request(port, operation)
            if after == "lost":
                assert caught.value.__cause__ is failure
                assert (caught.value.kind, caught.value.hint) == ("lost", HINT_LOST)
            else:
                assert caught.value is failure
            assert drains == [port.fileno(), port.fileno()]
            expected = _wire(operation)
            wait_for(lambda: bytes(meter.received) == expected, 2, "the single request")
    assert len(meter.requests) == 1


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_handled_sigalrm_during_drain_does_not_fail_or_repeat_the_request(monkeypatch, operation):
    """Deliver a real signal at drain, then reproduce its kernel EINTR deterministically."""
    real_drain = termios.tcdrain
    signals, drains = [], []
    previous = signal.signal(signal.SIGALRM, lambda signum, frame: signals.append(signum))
    try:
        with PtyMeter() as meter:
            with SerialPort(meter.path) as port:

                def interrupted(fd):
                    drains.append(fd)
                    if len(drains) == 1:
                        os.kill(os.getpid(), signal.SIGALRM)
                        assert signals == [signal.SIGALRM]
                        raise termios.error(errno.EINTR, os.strerror(errno.EINTR))
                    real_drain(fd)

                monkeypatch.setattr(termios, "tcdrain", interrupted)
                expected = _request(port, operation)
                assert drains == [port.fileno()] * 2
        assert bytes(meter.received) == expected
        assert len(meter.requests) == 1
    finally:
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_reply_that_comes_while_the_request_drains_is_kept(monkeypatch, operation):
    """The input is flushed before the request, never after it: a chip that answers
    before the drain returns (a write's ACK comes 1.7 ms after the request, ADR 0024)
    still has its answer read."""
    real_drain = termios.tcdrain
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:

            def drain_until_answered(fd):
                real_drain(fd)
                wait_for(
                    lambda: bool(meter.requests) and meter.requests[-1].t_reply is not None,
                    2,
                    "the meter's answer",
                )
                ready, _, _ = select.select([fd], [], [], 2)
                assert ready, "the answer never reached the port"

            monkeypatch.setattr(termios, "tcdrain", drain_until_answered)
            expected = _request(port, operation)
    assert bytes(meter.received) == expected
    assert len(meter.requests) == 1


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_write_stage_eintr_is_not_retried_or_resent(monkeypatch, operation):
    """A write may already have sent bytes before failing; only drain is safe to retry."""
    failure = InterruptedError(errno.EINTR, os.strerror(errno.EINTR))
    real_write = serial.Serial.write
    writes = []
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:

            def interrupted(serial_port, data):
                writes.append(data)
                assert len(writes) == 1, "the failed request was sent again"
                real_write(serial_port, data)
                raise failure

            monkeypatch.setattr(serial.Serial, "write", interrupted)
            with pytest.raises(PortLostError) as caught:
                _request(port, operation)
            assert caught.value.__cause__ is failure
            expected = _wire(operation)
            wait_for(lambda: bytes(meter.received) == expected, 2, "the single request")
    assert writes == [expected]
    assert len(meter.requests) == 1


def test_close_releases_the_port():
    with PtyMeter() as meter:
        port = SerialPort(meter.path)
        port.close()
        port.close()  # twice is harmless
        with SerialPort(meter.path) as again:
            assert again.transact(*FRAME_A).reply[:1] == b"\x06"


# --------------------------------------------------------------------------- the write of N


def _configuration_with_n(n: int) -> bytes:
    """The reply to the 10-byte read at 0x00A0 of the default image with N = n."""
    return ack_reply(bytes(make_image(accumulation_n=n)[0x00A0:0x00AA]))


@pytest.mark.parametrize("n", range(5))
def test_a_write_of_n_sends_its_frame_and_returns_the_lone_ack(n):
    with PtyMeter() as meter:
        assert meter.accumulation_n() == 4
        with SerialPort(meter.path) as port:
            tx = port.write_accumulation_n(n)
            back = port.transact(*CONFIGURATION)
    assert (tx.address, tx.count, tx.reply, tx.written) == (0x00A8, 2, b"\x06", bytes([n, 0]))
    assert tx.t_send_ns < tx.t_done_ns <= back.t_send_ns
    assert bytes(meter.received) == accumulation_write(n) + read_request(*CONFIGURATION)
    assert meter.writes() == [bytes([n, 0])]
    assert back.reply == _configuration_with_n(n)  # the chip took it: read back


@pytest.mark.parametrize("n", [-1, 5, 255, 256])
def test_a_write_of_n_outside_0_to_4_is_refused_before_any_byte_leaves(n):
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            with pytest.raises(ValueError):
                port.write_accumulation_n(n)
            # The next allowed request is the first byte the port ever sent.
            tx = port.transact(*FRAME_A)
        assert tx.reply == ack_reply(Regs().frame_a())
    assert bytes(meter.received) == read_request(*FRAME_A)
    assert meter.accumulation_n() == 4


@pytest.mark.parametrize(
    ("mode", "reply"),
    [
        ("silent", b""),
        ("nak", bytes([NAK])),
        ("csfail", bytes([CSFAIL])),
        ("garbage", b"\xff"),
        ("double", b"\x06"),  # ACK ACK: the second is not read
        ("stray", b"\x06"),  # ACK NAK: the NAK is not read
    ],
)
def test_a_write_reads_at_most_one_byte_and_returns_it_raw(mode, reply):
    with PtyMeter(plan=Plan(w={0: mode})) as meter:
        with SerialPort(meter.path) as port:
            tx = port.write_accumulation_n(0)
            after = port.transact(*FRAME_A)
    assert (tx.address, tx.count, tx.reply, tx.written) == (0x00A8, 2, reply, b"\x00\x00")
    # A byte left over is flushed, never taken for the next request's reply.
    assert after.reply == ack_reply(Regs().frame_a())
    assert bytes(meter.received) == accumulation_write(0) + read_request(*FRAME_A)


@pytest.fixture
def reply_clock(monkeypatch):
    def install(*steps: float | None) -> ReplyClock:
        clock = ReplyClock(*steps)
        fake_time = types.SimpleNamespace(
            monotonic=clock.monotonic, monotonic_ns=clock.monotonic_ns
        )
        monkeypatch.setattr(transport, "time", fake_time)
        monkeypatch.setattr(transport, "select", types.SimpleNamespace(select=clock.select))
        return clock

    return install


def test_a_silent_write_waits_exactly_the_100_ms_reply_timeout(reply_clock):
    with PtyMeter(plan=Plan(w={0: "silent"})) as meter:
        with SerialPort(meter.path) as port:
            clock = reply_clock(None)
            tx = port.write_accumulation_n(0)
    assert tx.reply == b""
    assert clock.timeouts == [pytest.approx(0.1, abs=1e-9)]
    assert tx.t_done_ns - tx.t_send_ns == 100 * MS


@pytest.mark.parametrize("operation", OPERATIONS)
def test_the_ports_reply_timeout_is_the_writes_as_the_reads(reply_clock, operation):
    """The same deadline for every request: a port given another reply timeout waits
    that long for a write's answer too."""
    plan = Plan(a={0: "silent"}, w={0: "silent"}, id_reply=b"")
    with PtyMeter(plan=plan) as meter:
        with SerialPort(meter.path, reply_timeout_s=0.25) as port:
            clock = reply_clock(None)
            if operation == "identify":
                assert port.identify() == b""
            else:
                if operation == "write":
                    tx = port.write_accumulation_n(3)
                else:
                    tx = port.transact(*FRAME_A)
                assert tx.reply == b""
                assert tx.t_done_ns - tx.t_send_ns == 250 * MS
    assert clock.timeouts == [pytest.approx(0.25, abs=1e-9)]


@pytest.mark.parametrize(
    ("mode", "reply"), [("ok", b"\x06"), ("double", b"\x06"), ("nak", bytes([NAK]))]
)
def test_a_write_returns_with_its_first_byte(reply_clock, mode, reply):
    """One byte is the whole answer: the read returns with it and never waits for more."""
    with PtyMeter(plan=Plan(w={0: mode})) as meter:
        with SerialPort(meter.path) as port:
            clock = reply_clock(0.002)
            tx = port.write_accumulation_n(1)
    assert tx.reply == reply
    assert clock.timeouts == [pytest.approx(0.1, abs=1e-9)]
    assert tx.t_done_ns - tx.t_send_ns == 2 * MS


@pytest.mark.parametrize("operation", OPERATIONS)
def test_the_reply_timeout_counts_from_when_the_request_left(monkeypatch, reply_clock, operation):
    """A drain that takes 30 ms takes nothing from the 100 ms: the deadline counts from
    the request's last byte out, the stamp from before its write."""
    real_drain = termios.tcdrain
    plan = Plan(a={0: "silent"}, w={0: "silent"}, id_reply=b"")
    with PtyMeter(plan=plan) as meter:
        with SerialPort(meter.path) as port:
            clock = reply_clock(None)

            def slow_drain(fd):
                real_drain(fd)
                clock.now += 0.03

            monkeypatch.setattr(termios, "tcdrain", slow_drain)
            if operation == "identify":
                assert port.identify() == b""
            else:
                if operation == "write":
                    tx = port.write_accumulation_n(3)
                else:
                    tx = port.transact(*FRAME_A)
                assert tx.reply == b""
                assert tx.t_done_ns - tx.t_send_ns == 130 * MS
    assert clock.timeouts == [pytest.approx(0.1, abs=1e-9)]
    assert bytes(meter.received) == _wire(operation)


def test_a_write_is_stamped_before_its_request_and_when_its_read_returned():
    with PtyMeter(plan=Plan(delay_s=0.05)) as meter:
        with SerialPort(meter.path) as port:
            tx = port.write_accumulation_n(3)
    request = [r for r in meter.requests if r.kind == "write"][0]
    assert tx.reply == b"\x06"
    assert tx.t_send_ns <= request.t_recv  # stamped before the request was written
    assert request.t_reply is not None and tx.t_done_ns >= request.t_reply
    assert tx.t_done_ns - tx.t_send_ns >= 50 * MS


@pytest.mark.parametrize(
    "stale",
    [b"\x06", bytes([NAK]), bytes([CSFAIL]), ack_reply(Regs().frame_a())],
    ids=["ack", "nak", "csfail", "whole-reply"],
)
@pytest.mark.parametrize("mode", ["ok", "silent"])
def test_stale_input_is_flushed_before_a_write(stale, mode):
    """Bytes waiting before the write are never its answer: a stale ACK never
    acknowledges a write the chip did not answer."""
    with PtyMeter(plan=Plan(w={0: mode}, delay_s=0.01)) as meter:
        with SerialPort(meter.path) as port:
            meter.inject(stale)
            tx = port.write_accumulation_n(2)
    assert tx.reply == (b"\x06" if mode == "ok" else b"")
    assert bytes(meter.received) == accumulation_write(2)


def test_a_port_lost_while_waiting_for_the_write_reply_is_lost():
    with PtyMeter(plan=Plan(w={0: "unplug"})) as meter:
        with SerialPort(meter.path) as port:
            with pytest.raises(PortLostError) as info:
                port.write_accumulation_n(0)
    e = info.value
    assert (e.kind, e.hint) == ("lost", HINT_LOST)
    assert str(e).startswith(f"{meter.path}: request failed: ")
    assert str(e).endswith(f" ({HINT_LOST})")
    assert bytes(meter.received) == accumulation_write(0)


def test_a_port_lost_before_a_write_is_lost():
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            port.transact(*FRAME_A)
            meter.unplug()
            with pytest.raises(PortLostError) as info:
                port.write_accumulation_n(1)
    assert (info.value.kind, info.value.hint) == ("lost", HINT_LOST)
    assert str(info.value).endswith(f" ({HINT_LOST})")
    assert meter.writes() == []


def test_a_write_goes_through_the_gate_every_request_passes(monkeypatch):
    """``SerialPort._write`` is the single place that writes (docs/protocol.md): the
    write's frame passes it, and is all that reaches pyserial."""
    real_gate, real_serial_write = SerialPort._write, serial.Serial.write
    gated, wire = [], []

    def gate(self, data):
        gated.append(bytes(data))
        return real_gate(self, data)

    def on_wire(self, data):
        wire.append(bytes(data))
        return real_serial_write(self, data)

    monkeypatch.setattr(SerialPort, "_write", gate)
    monkeypatch.setattr(serial.Serial, "write", on_wire)
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            tx = port.write_accumulation_n(4)
    assert tx.reply == b"\x06"
    assert gated == wire == [accumulation_write(4)]
    assert bytes(meter.received) == accumulation_write(4)


def test_a_write_the_allowlist_refuses_never_leaves(monkeypatch):
    """The gate is ``frames.is_allowed``: refusing everything, it stops the write with
    RefusedFrameError naming the frame, and nothing reaches the port."""

    def refuse(data):
        return False

    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            monkeypatch.setattr(frames, "is_allowed", refuse)
            monkeypatch.setattr(transport, "is_allowed", refuse, raising=False)
            with pytest.raises(RefusedFrameError) as info:
                port.write_accumulation_n(0)
            monkeypatch.undo()
            tx = port.transact(*FRAME_A)
        assert tx.reply == ack_reply(Regs().frame_a())
    assert str(info.value) == f"refused to write {accumulation_write(0).hex()}: {REFUSAL}"
    assert bytes(meter.received) == read_request(*FRAME_A)
    assert meter.accumulation_n() == 4


# --------------------------------------------------------------------------- capture lines


def test_log_line_is_the_documented_capture_line():
    tx = Transaction(2, 32, 14546725525370, 14546730138536, bytes.fromhex("0623f0009c"))
    assert log_line(tx) == (
        '{"addr":2,"count":32,"t_send":14546725525370,"t_done":14546730138536,"reply":"0623f0009c"}'
    )


def test_log_line_of_a_silent_read_has_an_empty_reply():
    tx = Transaction(0x22, 12, 5, 100_000_005, b"")
    assert json.loads(log_line(tx)) == {
        "addr": 34,
        "count": 12,
        "t_send": 5,
        "t_done": 100_000_005,
        "reply": "",
    }


def test_a_transaction_is_a_read_unless_it_names_the_bytes_written():
    """``written`` comes last, None by default: five positional fields still build a read."""
    read = Transaction(2, 32, 1, 2, b"\x15")
    assert read.written is None
    assert Transaction(2, 32, 1, 2, b"\x15", None) == read
    write = Transaction(0xA8, 2, 3, 4, b"\x06", b"\x02\x00")
    assert (write.address, write.count, write.t_send_ns, write.t_done_ns) == (0xA8, 2, 3, 4)
    assert (write.reply, write.written) == (b"\x06", b"\x02\x00")
    assert Transaction(0xA8, 2, 3, 4, b"\x06", written=b"\x02\x00") == write


@pytest.mark.parametrize("n", range(5))
def test_log_line_of_a_write_names_the_bytes_written_after_count(n):
    tx = Transaction(0xA8, 2, 14546725525370, 14546727301122, b"\x06", bytes([n, 0]))
    assert log_line(tx) == (
        f'{{"addr":168,"count":2,"write":"0{n}00","t_send":14546725525370,'
        '"t_done":14546727301122,"reply":"06"}'
    )


@pytest.mark.parametrize("reply", [b"", bytes([NAK]), bytes([CSFAIL]), b"\xff"])
def test_log_line_of_a_failed_write_keeps_its_raw_reply(reply):
    tx = Transaction(0xA8, 2, 5, 100_000_005, reply, b"\x00\x00")
    assert log_line(tx) == (
        '{"addr":168,"count":2,"write":"0000","t_send":5,"t_done":100000005,'
        f'"reply":"{reply.hex()}"}}'
    )


def test_log_line_of_a_read_has_no_write_key():
    """The read of N's block (0x00A0, 10 bytes): the documented line, nothing added."""
    reply = bytes.fromhex("060d0000001b00000010040042")  # the bench block, N = 4
    assert reply == ack_reply((0x1B000000).to_bytes(4, "little") + bytes([0, 0, 0, 0x10, 4, 0]))
    tx = Transaction(0xA0, 10, 7, 9, reply, None)
    assert log_line(tx) == (
        '{"addr":160,"count":10,"t_send":7,"t_done":9,"reply":"060d0000001b00000010040042"}'
    )


def test_replay_log_reads_back_what_log_line_wrote(tmp_path):
    txs = [
        Transaction(2, 32, 10, 20, ack_reply(Regs().frame_a())),
        Transaction(0x22, 12, 21, 30, b""),
        Transaction(0xA0, 10, 31, 40, b"\x15"),
    ]
    path = tmp_path / "cap.jsonl"
    path.write_text("".join(log_line(t) + "\n" for t in txs))
    assert list(ReplayLog(path).transactions()) == txs


def test_replay_log_ignores_other_keys_and_blank_lines(tmp_path):
    path = tmp_path / "cap.jsonl"
    path.write_text(
        '{"frame": "A", "addr": 2, "count": 32, "t_send": 1, "t_first": 2, "t_done": 3, '
        '"status": "timeout", "reply": ""}\n'
        "\n"
        '{"addr": 34, "count": 12, "t_send": 4, "t_done": 5, "reply": "15", "extra": [1]}\n'
    )
    assert list(ReplayLog(path).transactions()) == [
        Transaction(2, 32, 1, 3, b""),
        Transaction(34, 12, 4, 5, b"\x15"),
    ]


def test_replay_log_reads_back_the_writes_log_line_wrote(tmp_path):
    txs = [
        Transaction(0xA0, 10, 1, 2, _configuration_with_n(4)),
        Transaction(0xA8, 2, 3, 4, b"\x06", b"\x00\x00"),
        Transaction(0xA0, 10, 5, 6, _configuration_with_n(0)),
        Transaction(2, 32, 7, 8, ack_reply(Regs().frame_a())),
        Transaction(0xA8, 2, 9, 109, b"", b"\x04\x00"),
        Transaction(0xA8, 2, 110, 111, bytes([NAK]), b"\x02\x00"),
    ]
    path = tmp_path / "cap.jsonl"
    path.write_text("".join(log_line(t) + "\n" for t in txs))
    got = list(ReplayLog(path).transactions())
    assert got == txs
    assert [t.written for t in got] == [None, b"\x00\x00", None, None, b"\x04\x00", b"\x02\x00"]


def test_replay_log_takes_the_write_key_wherever_it_is(tmp_path):
    path = tmp_path / "cap.jsonl"
    path.write_text(
        '{"t_done": 8, "write": "0300", "reply": "06", "count": 2, "addr": 168, "t_send": 7}\n'
        '{"addr": 168, "count": 2, "t_send": 9, "t_done": 10, "reply": "", "write": "0100", '
        '"extra": [1]}\n'
        '{"addr": 2, "count": 32, "t_send": 11, "t_done": 12, "reply": "15"}\n'
    )
    got = [
        (t.address, t.count, t.t_send_ns, t.t_done_ns, t.reply, t.written)
        for t in ReplayLog(path).transactions()
    ]
    assert got == [
        (168, 2, 7, 8, b"\x06", b"\x03\x00"),
        (168, 2, 9, 10, b"", b"\x01\x00"),
        (2, 32, 11, 12, b"\x15", None),
    ]


@pytest.mark.parametrize(
    "value", ['"zz"', '"0"', '"0g00"', "0", "1024", "[0, 0]", "null", "true", '{"n": 0}']
)
def test_a_write_that_is_no_hex_string_is_a_usage_error_naming_its_line(tmp_path, value):
    path = tmp_path / "cap.jsonl"
    path.write_text(
        '{"addr": 168, "count": 2, "t_send": 1, "t_done": 2, "reply": "06", "write": "0000"}\n'
        '{"addr": 2, "count": 32, "t_send": 3, "t_done": 4, "reply": ""}\n'
        f'{{"addr": 168, "count": 2, "t_send": 5, "t_done": 6, "reply": "06", "write": {value}}}\n'
    )
    with pytest.raises(UsageError) as info:
        list(ReplayLog(path).transactions())
    assert str(info.value).startswith(f"{path}: line 3: not a transaction record (")


def test_the_bench_capture_reads_as_transactions():
    txs = list(ReplayLog(DATA_DIR / "poll-p20ms-60s.jsonl").transactions())
    assert len(txs) == 3188
    assert sum(1 for t in txs if (t.address, t.count) == FRAME_A) == 3001
    assert sum(1 for t in txs if (t.address, t.count) == FRAME_B) == 187
    first = txs[0]
    assert (first.t_send_ns, first.t_done_ns) == (14459780293675, 14459784660038)
    assert (
        first.reply.hex()
        == "0623f00020fbdb08e8c2e241e13eba0600004c060000d9070000030700004b0200004c"
    )


def test_a_missing_capture_is_a_usage_error(tmp_path):
    path = tmp_path / "absent.jsonl"
    with pytest.raises(UsageError) as info:
        ReplayLog(path)
    assert str(info.value) == f"{path}: no such capture file"


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        '{"addr": 2, "count": 32, "t_send": 1, "t_done": 2}',
        '{"addr": 2, "count": 32, "t_send": 1, "t_done": 2, "reply": "zz"}',
        '{"addr": "x", "count": 32, "t_send": 1, "t_done": 2, "reply": ""}',
        "[1, 2]",
    ],
)
def test_a_line_that_is_no_transaction_is_a_usage_error_naming_it(tmp_path, line):
    path = tmp_path / "cap.jsonl"
    path.write_text(
        '{"addr": 2, "count": 32, "t_send": 1, "t_done": 2, "reply": ""}\n' + line + "\n"
    )
    with pytest.raises(UsageError) as info:
        list(ReplayLog(path).transactions())
    assert str(info.value).startswith(f"{path}: line 2: not a transaction record (")


# --------------------------------------------------------------------------- threaded reader


class CountingPoller:
    """A poller that answers at once: reading k has t_mono_ns = k."""

    def __init__(self, error_at: int | None = None, error: BaseException | None = None) -> None:
        self.produced = 0
        self.error_at = error_at
        self.error = error

    def poll(self) -> Reading:
        if self.error_at is not None and self.produced == self.error_at:
            assert self.error is not None
            raise self.error
        k = self.produced
        self.produced += 1
        if k % 50 == 0:
            time.sleep(0.0005)  # let the consumer thread breathe
        return Reading(Kind.IDLE, k, frame_a=Regs().frame_a())


def test_the_queue_holds_512_readings_and_drops_and_counts_the_rest():
    poller = CountingPoller()
    reader = ThreadedReader(poller)
    reader.start()
    try:
        wait_for(lambda: poller.produced > 700, 10, "700 readings")
    finally:
        reader.stop(5)
    assert not reader.alive
    kept = reader.drain()
    assert [r.t_mono_ns for r in kept] == list(range(512))  # the oldest kept, the rest dropped
    assert reader.take_dropped() == poller.produced - 512
    assert reader.take_dropped() == 0  # counted once
    assert reader.drain() == []


def test_a_smaller_queue_keeps_its_size():
    poller = CountingPoller()
    reader = ThreadedReader(poller, maxsize=7)
    reader.start()
    try:
        wait_for(lambda: poller.produced > 50, 10, "50 readings")
    finally:
        reader.stop(5)
    assert [r.t_mono_ns for r in reader.drain()] == list(range(7))
    assert reader.take_dropped() == poller.produced - 7


def test_get_waits_at_most_its_timeout():
    reader = ThreadedReader(
        CountingPoller(error_at=0, error=PortLostError("/dev/x", "gone", HINT_LOST))
    )
    start = time.monotonic()
    assert reader.get(0.05) is None  # never started: nothing comes
    assert 0.04 <= time.monotonic() - start < 1.0


def test_readings_come_in_order_while_consumed():
    poller = CountingPoller()
    reader = ThreadedReader(poller)
    reader.start()
    got = []
    try:
        while len(got) < 300:
            reading = reader.get(1.0)
            assert reading is not None
            got.append(reading.t_mono_ns)
    finally:
        reader.stop(5)
    assert got == list(range(300))


@pytest.mark.parametrize(
    "error",
    [
        PortLostError("/dev/x", "request failed: gone", HINT_LOST),
        KeyboardInterrupt(),
        RuntimeError("bug"),
    ],
    ids=["port-lost", "keyboard-interrupt", "bug"],
)
def test_an_error_in_the_poller_ends_the_thread_and_is_kept(error):
    poller = CountingPoller(error_at=5, error=error)
    reader = ThreadedReader(poller)
    reader.start()
    wait_for(lambda: not reader.alive, 10, "the reader thread to end")
    assert reader.error is error
    assert [r.t_mono_ns for r in reader.drain()] == [0, 1, 2, 3, 4]


def test_stop_ends_a_thread_blocked_in_a_slow_poll():
    release = threading.Event()

    class SlowPoller:
        def poll(self) -> Reading:
            release.wait(0.2)
            return Reading(Kind.IDLE, 0, frame_a=Regs().frame_a())

    reader = ThreadedReader(SlowPoller())
    reader.start()
    reader.stop(2)
    assert not reader.alive
