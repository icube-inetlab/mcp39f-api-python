"""``tools/fake_meter.py``: code under test too; its module docstring is its spec.

``NAK + ID`` to the lone ``5A``; the register bytes to a read frame; each of
the five writes of N (ADR 0024) answered by a lone ACK, its two bytes taken
into 0x00A8..0x00A9; any other well-formed frame answered NAK and reported
(``violation: <hex>`` on stderr), the image unchanged; CSFAIL to a bad
checksum; a byte that starts no frame ignored; ``--image``, ``--log``,
``--link``, ``--record`` (the file there before the port is announced),
``--control`` (nak, csfail, garbage: reads only;
silent: nothing answered, writes included); the last stderr line.
"""

import io
import json
import os
import select
import signal
import subprocess
import sys
import time
import types

import pytest
from mcp39f.tools import fake_meter
from mcp39f.tools.fake_meter import FakeMeter, timeline
from mcp39f_support import (
    ACK,
    CSFAIL,
    MS,
    NAK,
    NS,
    WRITE_REQUESTS,
    Cap,
    FakeMeterProc,
    Regs,
    accumulation_write,
    ack_reply,
    checksum,
    child_env,
    device,
    exchange,
    image_json,
    make_image,
    open_raw,
    read_request,
    run_cli,
    wait_for,
    write_config,
    write_request,
)

R5 = Regs().nth(5)


def _frame(*body: int) -> bytes:
    return bytes(body) + bytes([checksum(bytes(body))])


WRITE = _frame(0xA5, 0x0A, 0x41, 0x00, 0xB1, 0x4D, 0x02, 0x12, 0x34)
SAVE = _frame(0xA5, 0x04, 0x53)


def fake(image=None, id_byte=0x03, control=None) -> FakeMeter:
    return FakeMeter(
        bytearray(image if image is not None else make_image(R5)), [], id_byte, control
    )


# --------------------------------------------------------------------------- the protocol


@pytest.mark.parametrize("id_byte", [0x03, 0x01, 0x04, 0x7F])
def test_the_id_probe_is_answered_nak_then_the_id(id_byte):
    assert fake(id_byte=id_byte).feed(b"\x5a") == bytes([NAK, id_byte])


@pytest.mark.parametrize(
    ("address", "count"), [(0x0002, 32), (0x0022, 12), (0x00A0, 10), (0x0040, 1)]
)
def test_a_read_frame_is_answered_from_the_image(address, count):
    image = make_image(R5)
    assert fake(image).feed(read_request(address, count)) == ack_reply(
        bytes(image[address : address + count])
    )


@pytest.mark.parametrize(
    "frame", [WRITE, SAVE, _frame(0xA5, 0x05, 0x5A, 0x03), _frame(0xA5, 0x06, 0x41, 0x00, 0x02)]
)
def test_any_other_good_frame_is_a_violation_answered_nak(capsys, frame):
    meter = fake()
    assert meter.feed(frame) == bytes([NAK])
    assert meter.violations == 1
    assert capsys.readouterr().err == f"violation: {frame.hex()}\n"


def test_a_bad_checksum_is_answered_csfail_and_is_no_violation(capsys):
    meter = fake()
    bad = read_request(0x0002, 32)[:-1] + b"\x00"
    assert meter.feed(bad) == bytes([CSFAIL])
    assert meter.violations == 0
    assert capsys.readouterr().err == ""


def test_a_byte_that_starts_no_frame_is_ignored():
    meter = fake()
    assert meter.feed(b"\x00") == b""
    assert meter.feed(b"\x13\x37" + read_request(0x0022, 12)) == ack_reply(R5.frame_b())


def test_a_frame_split_over_two_feeds_is_answered_once_complete():
    meter = fake()
    request = read_request(0x0002, 32)
    assert meter.feed(request[:3]) == b""
    assert meter.feed(request[3:]) == ack_reply(R5.frame_a())


def test_requests_back_to_back_are_each_answered():
    meter = fake()
    out = meter.feed(b"\x5a" + read_request(0x0002, 32) + read_request(0x0022, 12))
    assert out == bytes([NAK, 0x03]) + ack_reply(R5.frame_a()) + ack_reply(R5.frame_b())
    assert meter.answered == 3


@pytest.mark.parametrize(
    ("mode", "reply"), [("nak", bytes([NAK])), ("csfail", bytes([CSFAIL])), ("silent", b"")]
)
def test_the_control_file_changes_the_answers_to_reads(tmp_path, mode, reply):
    control = tmp_path / "control"
    control.write_text(mode + "\n")
    meter = fake(control=control)
    assert meter.feed(read_request(0x0002, 32)) == reply


def test_garbage_is_no_valid_reply(tmp_path):
    control = tmp_path / "control"
    control.write_text("garbage")
    reply = fake(control=control).feed(read_request(0x0002, 32))
    assert reply and reply[0] != 0x06 and reply[:1] not in (bytes([NAK]), bytes([CSFAIL]))


@pytest.mark.parametrize("mode", ["nak", "csfail", "garbage"])
def test_read_faults_leave_the_id_probe_answered(tmp_path, mode):
    control = tmp_path / "control"
    control.write_text(mode)
    assert fake(control=control).feed(b"\x5a") == bytes([NAK, 0x03])


@pytest.mark.parametrize("mode", ["nak", "csfail", "garbage"])
def test_read_faults_leave_other_frames_answered_as_usual(tmp_path, capsys, mode):
    """The docstring: nak, csfail and garbage apply to register reads only."""
    control = tmp_path / "control"
    control.write_text(mode)
    meter = fake(control=control)
    assert meter.feed(WRITE) == bytes([NAK])  # a violation, answered NAK as always
    assert meter.violations == 1
    assert capsys.readouterr().err == f"violation: {WRITE.hex()}\n"
    bad = read_request(0x0002, 32)[:-1] + b"\x00"
    assert meter.feed(bad) == bytes([CSFAIL])  # a bad checksum, CSFAIL as always


def test_silent_answers_nothing_the_id_probe_included(tmp_path, capsys):
    control = tmp_path / "control"
    control.write_text("silent")
    meter = fake(control=control)
    assert meter.feed(b"\x5a") == b""
    assert meter.feed(read_request(0x0002, 32)) == b""
    assert meter.feed(WRITE) == b""
    assert meter.answered == 0
    control.write_text("")
    assert meter.feed(b"\x5a") == bytes([NAK, 0x03])
    assert meter.answered == 1


@pytest.mark.parametrize("command", ["check", "read"])
def test_a_silent_fake_meter_is_refused_like_a_meter_without_mains(tmp_path, command):
    """The board's mains input off: the no-answer error and the mains hint, exit 1."""
    control = tmp_path / "control"
    control.write_text("silent")
    with FakeMeterProc("--control", str(control)) as proc:
        config = write_config(tmp_path, device(port=proc.path))
        out = tmp_path / "run.ndjson"
        args = [command, "--config", str(config)]
        if command == "read":
            args += ["--seconds", "1", "-o", str(out)]
        done = run_cli(*args, timeout=60)
        stderr = proc.end()
    assert done.returncode == 1
    assert done.stderr.decode().splitlines()[-1] == (
        f"mcp39f: error: {proc.path}: no answer to the ID probe: is the board's mains input "
        "powered? The chip is supplied from the mains side, the USB bridge answers without it"
    )
    assert not out.exists()
    assert stderr.splitlines()[-1] == "received 1 bytes, answered 0, violations 0"


def _registers(meter: FakeMeter) -> bytes:
    """All 256 register bytes, read through the meter (eight reads of 32)."""
    out = b""
    for address in range(0, 0x100, 32):
        reply = meter.feed(read_request(address, 32))
        assert reply[:2] == bytes([ACK, 35]) and reply[-1] == checksum(reply[:-1]), address
        out += reply[2:-1]
    return out


@pytest.mark.parametrize("n", range(5))
def test_each_write_of_n_is_answered_by_a_lone_ack_and_sets_n(capsys, n):
    image = make_image(R5)  # N = 4, as the factory leaves it
    meter = fake(image)
    before = _registers(meter)
    answered = meter.answered
    assert meter.feed(accumulation_write(n)) == bytes([ACK])
    assert (meter.answered, meter.violations) == (answered + 1, 0)
    assert _registers(meter) == before[:0xA8] + bytes([n, 0]) + before[0xAA:]
    # The configuration read shows the new N in its last two bytes.
    configuration = bytes(image[0xA0:0xA8]) + bytes([n, 0])
    assert meter.feed(read_request(0x00A0, 10)) == ack_reply(configuration)
    assert capsys.readouterr().err == ""


def test_writes_of_n_one_after_another_each_take_effect(capsys):
    meter = fake()
    for n in (0, 3, 3, 1, 4, 2):
        assert meter.feed(accumulation_write(n)) == bytes([ACK])
        assert meter.feed(read_request(0x00A8, 2)) == ack_reply(bytes([n, 0]))
    assert (meter.answered, meter.violations) == (12, 0)
    assert capsys.readouterr().err == ""


def test_a_write_split_over_two_feeds_is_answered_once_complete():
    meter = fake()
    write = accumulation_write(1)
    assert meter.feed(write[:4]) == b""
    assert meter.feed(write[4:] + read_request(0x00A8, 2)) == bytes([ACK]) + ack_reply(b"\x01\x00")


@pytest.mark.parametrize(("start", "n"), [(0x0104, 2), (0xFFFF, 0), (0x0400, 4)])
def test_a_write_of_n_sets_both_bytes_of_the_register(start, n):
    """The docstring: the meter then holds the write's two bytes (0x00A8, LSB first),
    whatever the register held before, its high byte included."""
    meter = fake(make_image(R5, accumulation_n=start))
    before = _registers(meter)
    assert before[0xA8:0xAA] == start.to_bytes(2, "little")
    assert meter.feed(accumulation_write(n)) == bytes([ACK])
    assert _registers(meter) == before[:0xA8] + bytes([n, 0]) + before[0xAA:]


OTHER_WRITES = {
    "n 5": write_request(0x00A8, b"\x05\x00"),
    "n 255": write_request(0x00A8, b"\xff\x00"),
    "high byte": write_request(0x00A8, b"\x00\x01"),
    "0x00a6": write_request(0x00A6, b"\x00\x00"),
    "0x00a7": write_request(0x00A7, b"\x00\x00"),
    "0x00a9": write_request(0x00A9, b"\x00\x00"),
    "0x00aa": write_request(0x00AA, b"\x00\x00"),
    "one byte": write_request(0x00A8, b"\x00"),
    "three bytes": write_request(0x00A8, b"\x00\x00\x00"),
    "save in place of the write": _frame(0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x53, 0x02, 0x00, 0x00),
    "the write then save": _frame(0xA5, 0x0B, 0x41, 0x00, 0xA8, 0x4D, 0x02, 0x00, 0x00, 0x53),
    "save to flash": SAVE,
}


@pytest.mark.parametrize("frame", list(OTHER_WRITES.values()), ids=list(OTHER_WRITES))
def test_every_other_write_is_a_violation_that_changes_nothing(capsys, frame):
    meter = fake()
    before = _registers(meter)
    assert meter.feed(frame) == bytes([NAK])
    assert meter.violations == 1
    assert capsys.readouterr().err == f"violation: {frame.hex()}\n"
    assert _registers(meter) == before


@pytest.mark.parametrize("n", range(5))
def test_a_write_of_n_with_a_bad_checksum_is_answered_csfail_and_not_taken(capsys, n):
    """The docstring: a frame with a bad checksum is answered CSFAIL, no violation; no
    command of it runs (docs/protocol.md, "Requests"), so N and the rest stay."""
    meter = fake()
    before = _registers(meter)
    write = accumulation_write(n)
    bad = write[:-1] + bytes([(write[-1] + 1) % 256])
    assert meter.feed(bad) == bytes([CSFAIL])
    assert meter.violations == 0
    assert capsys.readouterr().err == ""
    assert _registers(meter) == before


@pytest.mark.parametrize("mode", ["nak", "csfail", "garbage"])
def test_read_faults_leave_the_writes_of_n_acknowledged(tmp_path, capsys, mode):
    """The docstring: nak, csfail and garbage apply to register reads only."""
    control = tmp_path / "control"
    control.write_text(mode)
    meter = fake(control=control)
    faulted = meter.feed(read_request(0x00A8, 2))
    assert faulted[:1] != bytes([ACK])  # the control is in force for reads
    for n in (0, 2):
        assert meter.feed(accumulation_write(n)) == bytes([ACK])
    assert (meter.answered, meter.violations) == (3, 0)
    assert capsys.readouterr().err == ""
    control.write_text("")
    assert meter.feed(read_request(0x00A8, 2)) == ack_reply(b"\x02\x00")


def test_silent_answers_no_write_either(tmp_path):
    control = tmp_path / "control"
    control.write_text("silent")
    meter = fake(control=control)
    for write in WRITE_REQUESTS:
        assert meter.feed(write) == b""
    assert (meter.answered, meter.violations) == (0, 0)


@pytest.mark.parametrize(("start", "n"), [(4, 0), (4, 1), (4, 2), (4, 3), (0, 4)])
def test_a_silent_meter_takes_no_write_of_n(tmp_path, start, n):
    """The docstring: under ``silent`` a write of N is not taken (the board's mains input
    is off). Once the meter answers again every register is as before; the same write,
    sent then, is taken (so the first one would have shown)."""
    control = tmp_path / "control"
    meter = fake(make_image(R5, accumulation_n=start), control=control)
    before = _registers(meter)
    assert before[0xA8:0xAA] == bytes([start, 0])
    control.write_text("silent")
    assert meter.feed(accumulation_write(n)) == b""
    control.write_text("")
    assert _registers(meter) == before
    assert meter.feed(accumulation_write(n)) == bytes([ACK])
    assert meter.feed(read_request(0x00A8, 2)) == ack_reply(bytes([n, 0]))


@pytest.mark.parametrize("content", [None, "", "normal", "NAK"])
def test_no_control_file_or_another_word_answers_normally(tmp_path, content):
    control = tmp_path / "control"
    if content is not None:
        control.write_text(content)
    assert fake(control=control).feed(read_request(0x0002, 32)) == ack_reply(R5.frame_a())


def test_the_control_file_is_read_before_each_answer(tmp_path):
    control = tmp_path / "control"
    meter = fake(control=control)
    request = read_request(0x0002, 32)
    assert meter.feed(request) == ack_reply(R5.frame_a())
    control.write_text("nak")
    assert meter.feed(request) == bytes([NAK])
    control.unlink()
    assert meter.feed(request) == ack_reply(R5.frame_a())


# --------------------------------------------------------------------------- the process


def test_the_process_prints_its_pty_and_answers_the_image(tmp_path):
    image = tmp_path / "image.json"
    image.write_text(image_json(make_image(R5, accumulation_n=4)))
    link = tmp_path / "meter"
    with FakeMeterProc("--image", str(image), "--link", str(link)) as proc:
        assert proc.path.startswith("/dev/pts/")
        assert os.readlink(link) == proc.path
        fd = open_raw(proc.path)
        try:
            assert exchange(fd, b"\x5a", 2) == bytes([NAK, 0x03])
            assert exchange(fd, read_request(0x0002, 32), 35) == ack_reply(R5.frame_a())
            assert exchange(fd, read_request(0x0022, 12), 15) == ack_reply(R5.frame_b())
        finally:
            os.close(fd)
        stderr = proc.end()
    assert proc.proc.returncode == 0
    assert not link.exists()  # removed at exit
    assert stderr.splitlines()[-1] == "received 17 bytes, answered 3, violations 0"


def test_an_image_overlays_only_the_bytes_it_names(tmp_path):
    image = tmp_path / "image.json"
    image.write_text(json.dumps({"0x0006": 0x34, "0x0007": 0x12}))  # voltage 0x1234
    with FakeMeterProc("--image", str(image)) as proc:
        fd = open_raw(proc.path)
        try:
            reply = exchange(fd, read_request(0x0006, 2), 5)
            whole = exchange(fd, read_request(0x0002, 32), 35)
        finally:
            os.close(fd)
        proc.end()
    assert reply == ack_reply(bytes([0x34, 0x12]))
    assert whole[0] == 0x06 and whole[2 + 4 : 2 + 6] == bytes([0x34, 0x12])
    assert whole[2:6] != bytes(4)  # the built-in image is still under it


def test_the_record_holds_every_byte_received_and_violations_are_reported(tmp_path):
    record = tmp_path / "rx.bin"
    sent = b"\x5a" + b"\x00" + read_request(0x0002, 32) + WRITE
    record.write_bytes(b"earlier run")  # kept: the bytes are appended
    with FakeMeterProc("--record", str(record), "--id", "0x04") as proc:
        fd = open_raw(proc.path)
        try:
            assert exchange(fd, sent[:2], 2) == bytes([NAK, 0x04])
            assert exchange(fd, sent[2:10], 35)[:2] == bytes([0x06, 35])
            assert exchange(fd, sent[10:], 1) == bytes([NAK])
        finally:
            os.close(fd)
        stderr = proc.end()
    assert record.read_bytes() == b"earlier run" + sent
    lines = stderr.splitlines()
    assert f"violation: {WRITE.hex()}" in lines
    assert lines[-1] == f"received {len(sent)} bytes, answered 3, violations 1"


def _lone_answer(fd: int, request: bytes) -> bytes:
    """The first byte answered to ``request`` (within 2 s), then nothing more for 0.2 s."""
    first = exchange(fd, request, 1)
    ready, _, _ = select.select([fd], [], [], 0.2)
    assert not ready, f"more than one byte answered {request.hex()}"
    return first


def test_the_process_acknowledges_the_writes_of_n_and_shows_them_read_back(tmp_path):
    record = tmp_path / "rx.bin"
    violation = write_request(0x00A8, b"\x05\x00")
    configuration = read_request(0x00A0, 10)
    sent = b""
    with FakeMeterProc("--record", str(record)) as proc:
        fd = open_raw(proc.path)
        try:
            for n in (0, 3, 1, 4, 2):
                assert _lone_answer(fd, accumulation_write(n)) == bytes([ACK])
                reply = exchange(fd, configuration, 13)
                assert reply[:2] == bytes([ACK, 13]) and reply[-3:-1] == bytes([n, 0])
                sent += accumulation_write(n) + configuration
            assert exchange(fd, violation, 1) == bytes([NAK])
            assert exchange(fd, configuration, 13)[-3:-1] == bytes([2, 0])  # unchanged
            sent += violation + configuration
        finally:
            os.close(fd)
        stderr = proc.end()
    assert record.read_bytes() == sent
    lines = stderr.splitlines()
    assert [line for line in lines if line.startswith("violation:")] == [
        f"violation: {violation.hex()}"
    ]
    assert lines[-1] == f"received {len(sent)} bytes, answered 12, violations 1"


def test_the_control_file_switches_answers_mid_run(tmp_path):
    control = tmp_path / "control"
    with FakeMeterProc("--control", str(control)) as proc:
        fd = open_raw(proc.path)
        try:
            assert exchange(fd, read_request(0x0002, 32), 35)[0] == 0x06
            control.write_text("silent")
            assert exchange(fd, read_request(0x0002, 32), 35, timeout=0.3) == b""
            control.write_text("csfail")
            assert exchange(fd, read_request(0x0002, 32), 1) == bytes([CSFAIL])
            control.write_text("")
            assert exchange(fd, read_request(0x0002, 32), 35)[0] == 0x06
        finally:
            os.close(fd)
        stderr = proc.end()
    assert stderr.splitlines()[-1] == "received 32 bytes, answered 3, violations 0"


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_ends_it_with_its_last_line(sig):
    with FakeMeterProc() as proc:
        proc.proc.send_signal(sig)
        assert proc.proc.wait(10) == 0
        stderr = proc.end()
    assert stderr.splitlines()[-1] == "received 0 bytes, answered 0, violations 0"


def test_a_log_plays_only_its_frames_a_and_b_from_its_first_frame_a(tmp_path):
    """A capture with ADR 0024's head (configuration reads, a write of N) and a guard read
    mid-run: only frames A and B reach the registers, timed from the first frame A (not
    from the head, 5 s earlier); the configuration block and N stay the image's."""
    first, second = Regs().nth(21), Regs().nth(22)
    cap = Cap(rtt=1_000_000)
    base = 50 * 10**9
    cap.conf(base - 5 * 10**9, 4)
    cap.write_n(base - 4 * 10**9, 0)
    cap.conf(base - 3 * 10**9, 0)
    cap.a(base, first).b(base + 2_000_000, first)
    cap.conf(base + 4_000_000, 2)
    cap.write_n(base + 6_000_000, 1)
    cap.a(base + 10**9, second).b(base + 10**9 + 2_000_000, second)
    log = cap.write(tmp_path / "log.jsonl")
    with FakeMeterProc("--log", str(log)) as proc:
        fd = open_raw(proc.path)
        try:
            start = time.monotonic()
            got = [exchange(fd, read_request(0x0002, 32), 35)]
            configuration = [exchange(fd, read_request(0x00A0, 10), 13)]
            time.sleep(max(0.0, start + 1.5 - time.monotonic()))
            got.append(exchange(fd, read_request(0x0002, 32), 35))
            configuration.append(exchange(fd, read_request(0x00A0, 10), 13))
            got_b = exchange(fd, read_request(0x0022, 12), 15)
        finally:
            os.close(fd)
        proc.end()
    assert got == [ack_reply(first.frame_a()), ack_reply(second.frame_a())]
    assert got_b == ack_reply(second.frame_b())
    # The built-in image's block (the bench board: docs/hardware-testing.md, M1), N 4.
    bench = ack_reply(bytes.fromhex("0000001b00000010") + bytes([4, 0]))  # 0x1B000000, 0x10000000
    assert configuration == [bench, bench]


def _three_results(tmp_path):
    """A log of three results 1 s apart, and them."""
    regs = [Regs().nth(k) for k in (11, 12, 13)]
    cap = Cap(rtt=MS)
    for k, r in enumerate(regs):
        cap.ab(50 * NS + k * NS, r, b_after=2 * MS)
    return cap.write(tmp_path / "log.jsonl"), regs


def test_a_log_is_played_over_time_from_the_first_frame_a_read(tmp_path):
    """The process on the real clock reaches the log's last result; the results before it
    and their exact times are checked on a fake clock below."""
    log, (_, _, last) = _three_results(tmp_path)
    shown = ack_reply(last.frame_a())
    with FakeMeterProc("--log", str(log)) as proc:
        fd = open_raw(proc.path)
        try:
            wait_for(lambda: exchange(fd, read_request(0x0002, 32), 35) == shown, 15, "the end")
            assert exchange(fd, read_request(0x0022, 12), 15) == ack_reply(last.frame_b())
        finally:
            os.close(fd)
        proc.end()


# --------------------------------------------------------------------------- a log's clock

# A longer read than frame A's 32 bytes does not exist: the chip's replies hold no more.
OTHER_READS = {
    "frame B": (0x0022, 12),
    "configuration": (0x00A0, 10),
    "n": (0x00A8, 2),
    "shorter": (0x0002, 31),
    "same length elsewhere": (0x0004, 32),
}
# No reads: the ID probe, a write of the N held, a frame A read with a bad checksum, a violation.
NO_READS = b"\x5a" + accumulation_write(4) + read_request(0x0002, 32)[:-1] + b"\x00" + WRITE
NO_READS_ANSWERS = bytes([NAK, 0x03, ACK, CSFAIL, NAK])


@pytest.fixture
def playing(tmp_path, monkeypatch):
    """A meter playing three results 1 s apart on a clock the test moves: (meter, clock,
    the image it holds before the log, the results)."""
    log, regs = _three_results(tmp_path)
    clock = types.SimpleNamespace(now=7_000 * NS)
    fake_time = types.SimpleNamespace(monotonic_ns=lambda: clock.now)
    monkeypatch.setattr(fake_meter, "time", fake_time)
    image = make_image(R5)
    return FakeMeter(bytearray(image), timeline(log), 0x03, None), clock, image, regs


def _read(meter: FakeMeter, address: int, count: int) -> bytes:
    reply = meter.feed(read_request(address, count))
    assert reply == ack_reply(reply[2:-1])
    return reply[2:-1]


@pytest.mark.parametrize(("address", "count"), list(OTHER_READS.values()), ids=list(OTHER_READS))
def test_only_a_whole_frame_a_read_advances_a_played_log(playing, address, count):
    """A frame B belongs to the instant of the frame A before it, whatever time passes and
    whatever else is read in between."""
    meter, clock, _, (first, second, third) = playing
    assert _read(meter, 0x0002, 32) == first.frame_a()
    clock.now += 1_500 * MS  # the second result is due
    assert meter.feed(NO_READS) == NO_READS_ANSWERS
    assert _read(meter, address, count) == bytes(make_image(first)[address : address + count])
    assert _read(meter, 0x0022, 12) == first.frame_b()
    assert _read(meter, 0x0002, 32) == second.frame_a()
    clock.now += 3_600 * NS
    assert _read(meter, 0x0022, 12) == second.frame_b()
    assert _read(meter, 0x0002, 32) == third.frame_a()
    assert _read(meter, 0x0022, 12) == third.frame_b()


@pytest.mark.parametrize(("address", "count"), list(OTHER_READS.values()), ids=list(OTHER_READS))
def test_only_a_whole_frame_a_read_starts_the_clock_of_a_log(playing, address, count):
    meter, clock, image, (first, second, _) = playing
    assert meter.feed(NO_READS) == NO_READS_ANSWERS
    assert _read(meter, address, count) == bytes(image[address : address + count])
    clock.now += 10 * NS  # past the whole log, had that read started its clock
    assert _read(meter, 0x0002, 32) == first.frame_a()
    clock.now += NS - 1
    assert _read(meter, 0x0002, 32) == first.frame_a()
    clock.now += 1
    assert _read(meter, 0x0002, 32) == second.frame_a()


# --------------------------------------------------------------------------- the record file


class _Announced(io.StringIO):
    """stdout: notes what ``look`` sees when the port is printed, then ends the tool."""

    def __init__(self, look) -> None:
        super().__init__()
        self.look = look
        self.seen: list[bool] = []

    def write(self, text: str) -> int:
        self.seen.append(self.look())
        return super().write(text)

    def flush(self) -> None:
        if self.getvalue().endswith("\n"):
            assert callable(signal.getsignal(signal.SIGTERM)), "no handler: it would kill pytest"
            signal.raise_signal(signal.SIGTERM)


def test_the_record_file_is_there_before_the_port_is_announced(tmp_path, monkeypatch):
    """A client that connects as soon as it sees the link or the printed path finds it."""
    record, link = tmp_path / "rx.bin", tmp_path / "meter"
    out = _Announced(record.is_file)
    linked: list[bool] = []
    real_symlink = os.symlink

    def symlink(*args, **kwargs):
        linked.append(record.is_file())
        real_symlink(*args, **kwargs)

    def expired(*_):
        raise AssertionError("the tool did not end within 20 s")

    monkeypatch.setattr(os, "symlink", symlink)
    monkeypatch.setattr(sys, "stdout", out)
    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(20)
    try:
        assert fake_meter.main(["--record", str(record), "--link", str(link)]) == 0
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert out.getvalue().startswith("/dev/pts/")
    assert linked == [True]
    assert out.seen and all(out.seen)


def test_a_record_that_cannot_be_opened_announces_no_port(tmp_path):
    record, link = tmp_path / "absent" / "rx.bin", tmp_path / "meter"
    done = subprocess.run(
        [sys.executable, "-m", "mcp39f.tools.fake_meter"]
        + ["--record", str(record), "--link", str(link)],
        capture_output=True,
        env=child_env(),
        timeout=30,
    )
    assert done.returncode != 0
    assert str(record) in done.stderr.decode()
    assert done.stdout == b""
    assert not os.path.lexists(link)
