"""The write allowlist: the meter sits on mains and a stray write could change its
calibration (docs/protocol.md "Write policy", ADR 0024 "Write policy").

(a) ``is_allowed`` accepts the lone ``5A``, one 8-byte ``A5 08 41 hh ll 4E nn
cs`` frame, and exactly the five writes of N (``A5 0A 41 00 A8 4D 02 0n 00``,
cs = E7 + n, n = 0..4); it refuses a read frame with ``A5`` in it after the
header, and every other write; (b) a proof on raw bytes with the datasheet's
frame rules (not the driver's parser): in every concatenation of the twelve
requests, read from any offset, the only runs that pass length and checksum
are the requests themselves; (c) end to end, every byte the CLI writes to a pty
is one of the twelve requests, whole, faults injected or not: the seven reads,
and a run's start writes its N (ADR 0024 A1: one of the five, once, only when the
chip holds another N; ``check`` never writes); (d) a refused request raises before
any byte leaves, with the gate's message.
"""

import itertools

import pytest
from mcp39f import cli
from mcp39f.errors import Mcp39fError, RefusedFrameError
from mcp39f.protocol import frames
from mcp39f.transport import SerialPort
from mcp39f_support import (
    CONFIGURATION,
    FRAME_A,
    FRAME_B,
    HEADER,
    ID_PROBE,
    READ_N,
    READS,
    SET_POINTER,
    SEVEN_REQUESTS,
    TWELVE_REQUESTS,
    WRITE_N,
    WRITE_REQUESTS,
    FakeMeterProc,
    Plan,
    PtyMeter,
    Regs,
    accumulation_write,
    channel,
    checksum,
    device,
    read_request,
    run_requests,
    split_requests,
    write_config,
    write_request,
)

# transport.SerialPort._write's refusal (as shipped with ADR 0024's writes).
REFUSAL = "not the ID probe, a register read or a write of N 0..4"


def _frame(*body: int) -> bytes:
    data = bytes(body)
    return data + bytes([checksum(data)])


# --------------------------------------------------------------------------- (a) is_allowed


def test_the_seven_requests_are_allowed():
    assert len(set(SEVEN_REQUESTS)) == 7
    for request in SEVEN_REQUESTS:
        assert frames.is_allowed(request), request.hex()


def test_the_driver_builds_exactly_the_six_reads():
    assert [frames.read_frame(a, c) for a, c in READS] == list(SEVEN_REQUESTS[1:])


@pytest.mark.parametrize("count", [1, 12, 32])
def test_every_address_is_allowed_unless_an_a5_appears_after_the_header(count):
    for address in range(0x10000):
        frame = read_request(address, count)
        assert frames.is_allowed(frame) == (HEADER not in frame[1:]), frame.hex()


def test_every_count_from_1_to_32_is_allowed_at_any_address():
    for address in list(range(0, 0x100)) + list(range(0xFF00, 0x10000)):
        for count in range(1, 33):
            frame = read_request(address, count)
            assert frames.is_allowed(frame) == (HEADER not in frame[1:]), frame.hex()


@pytest.mark.parametrize("position", [2, 5])
def test_every_other_command_byte_is_refused(position):
    """4D write, 53 save to flash, 50/4F EEPROM, 5A/7A/76 calibrations, 42 page read..."""
    good = read_request(0x0002, 32)
    for value in range(256):
        body = bytearray(good[:-1])
        body[position] = value
        frame = bytes(body) + bytes([checksum(body)])
        expected = value == good[position] and HEADER not in frame[1:]
        assert frames.is_allowed(frame) == expected, frame.hex()


DATASHEET_COMMANDS = {
    "4-3 register write": _frame(0xA5, 0x17, 0x41, 0x00, 0xB1, 0x4D, 0x0F, *range(15)),
    "4-4 set address pointer alone": _frame(0xA5, 0x06, 0x41, 0x00, 0x02),
    "4-5 save to flash": _frame(0xA5, 0x04, 0x53),
    "4-6 page read eeprom": _frame(0xA5, 0x05, 0x42, 0x01),
    "4-7 page write eeprom": _frame(0xA5, 0x15, 0x50, 0x01, *range(16)),
    "4-8 bulk erase eeprom": _frame(0xA5, 0x04, 0x4F),
    "4-9 auto-calibrate gain": _frame(0xA5, 0x05, 0x5A, 0x03),
    "4-10 auto-calibrate reactive gain": _frame(0xA5, 0x05, 0x7A, 0x01),
    "4-11 auto-calibrate frequency": _frame(0xA5, 0x04, 0x76),
    "write with the read's length": _frame(0xA5, 0x08, 0x41, 0x00, 0x02, 0x4D, 0x20),
    "save in place of the read": _frame(0xA5, 0x08, 0x41, 0x00, 0x02, 0x53, 0x20),
    "two packets: pointer + two reads": _frame(
        0xA5, 0x0A, 0x41, 0x00, 0x02, 0x4E, 0x20, 0x4E, 0x0C
    ),
    "two packets: two pointer + read": _frame(
        0xA5, 0x0D, 0x41, 0x00, 0x02, 0x4E, 0x20, 0x41, 0x00, 0x22, 0x4E, 0x0C
    ),
    "a read then a write": _frame(0xA5, 0x0B, 0x41, 0x00, 0x02, 0x4E, 0x02, 0x4D, 0x01, 0x00),
}


@pytest.mark.parametrize("frame", list(DATASHEET_COMMANDS.values()), ids=list(DATASHEET_COMMANDS))
def test_the_datasheet_commands_are_refused(frame):
    assert frame[-1] == checksum(frame[:-1])  # well-formed: only the allowlist stops them
    assert not frames.is_allowed(frame)


def test_a_wrong_length_byte_is_refused():
    good = read_request(0x0002, 32)
    for value in range(256):
        if value == 8:
            continue
        body = bytearray(good[:-1])
        body[1] = value
        assert not frames.is_allowed(bytes(body) + bytes([checksum(body)]))


def test_a_wrong_checksum_is_refused():
    good = read_request(0x0002, 32)
    for value in range(256):
        assert frames.is_allowed(good[:-1] + bytes([value])) == (value == good[-1])


@pytest.mark.parametrize("count", [0, 33, 34, 0x4E, 0xFF])
def test_a_count_outside_1_to_32_is_refused(count):
    assert not frames.is_allowed(_frame(0xA5, 0x08, 0x41, 0x00, 0x02, 0x4E, count))


@pytest.mark.parametrize(
    "frame",
    [
        _frame(0xA5, 0x08, 0x41, 0xA5, 0x00, 0x4E, 0x01),  # address high byte
        _frame(0xA5, 0x08, 0x41, 0x00, 0xA5, 0x4E, 0x01),  # address low byte
        _frame(0xA5, 0x08, 0x41, 0x00, 0x68, 0x4E, 0x01),  # its checksum is A5
    ],
    ids=["address-high", "address-low", "checksum"],
)
def test_an_a5_after_the_header_is_refused(frame):
    assert HEADER in frame[1:]
    assert not frames.is_allowed(frame)


def test_the_header_must_be_a5():
    good = read_request(0x0002, 32)
    for value in range(256):
        if value == HEADER:
            continue
        body = bytes([value]) + good[1:-1]
        assert not frames.is_allowed(body + bytes([checksum(body)]))


@pytest.mark.parametrize(
    "data",
    [
        b"",
        ID_PROBE * 2,
        ID_PROBE + read_request(0x0002, 32),
        read_request(0x0002, 32) + ID_PROBE,
        read_request(0x0002, 32) + b"\x00",
        b"\x00" + read_request(0x0002, 32),
        read_request(0x0002, 32)[:-1],
        read_request(0x0002, 32) + read_request(0x0022, 12),
        b"\x5b",
        b"\x15",
    ],
    ids=[
        "empty",
        "5a5a",
        "5a+frame",
        "frame+5a",
        "extra-byte",
        "leading-byte",
        "truncated",
        "two-frames",
        "5b",
        "15",
    ],
)
def test_anything_but_one_whole_request_is_refused(data):
    assert not frames.is_allowed(data)


# --------------------------------------------------------------------------- (a) the writes of N


def test_the_five_writes_are_adr_0024s_frames():
    """The suite's own builder (table 4-3) gives ADR 0024's bytes."""
    assert [w.hex() for w in WRITE_REQUESTS] == [
        "a50a4100a84d020000e7",
        "a50a4100a84d020100e8",
        "a50a4100a84d020200e9",
        "a50a4100a84d020300ea",
        "a50a4100a84d020400eb",
    ]


def test_the_twelve_requests_are_allowed():
    assert len(set(TWELVE_REQUESTS)) == 12
    for request in TWELVE_REQUESTS:
        assert frames.is_allowed(request), request.hex()


def test_the_driver_builds_exactly_the_five_writes():
    assert [frames.accumulation_n_frame(n) for n in range(5)] == list(WRITE_REQUESTS)


def test_every_other_value_written_to_n_is_refused():
    """Every u16 written at 0x00A8 with a good checksum: N = 5..255 and every value
    with a nonzero high byte refused, only 0..4 pass."""
    allowed = [
        value
        for value in range(0x10000)
        if frames.is_allowed(write_request(0x00A8, value.to_bytes(2, "little")))
    ]
    assert allowed == [0, 1, 2, 3, 4]


def test_a_write_of_n_to_any_other_address_is_refused():
    allowed = [
        (address, n)
        for address in range(0x10000)
        for n in range(5)
        if frames.is_allowed(write_request(address, bytes([n, 0])))
    ]
    assert allowed == [(0x00A8, n) for n in range(5)]


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("address", [0x00A6, 0x00A7, 0x00A9, 0x00AA])
def test_a_write_beside_n_is_refused(address, n):
    frame = write_request(address, bytes([n, 0]))
    assert frame[-1] == checksum(frame[:-1])  # well-formed: only the allowlist stops it
    assert not frames.is_allowed(frame)


def _w(n: int, *body: int) -> bytes:
    """A frame from ``body`` (n substituted for None), its checksum appended."""
    data = bytes(n if b is None else b for b in body)
    return data + bytes([checksum(data)])


OTHER_SIZES = {
    "one byte": (0xA5, 0x09, 0x41, 0x00, 0xA8, 0x4D, 0x01, None),
    "three bytes": (0xA5, 0x0B, 0x41, 0x00, 0xA8, 0x4D, 0x03, None, 0x00, 0x00),
    "no byte": (0xA5, 0x08, 0x41, 0x00, 0xA8, 0x4D, 0x00),
    "count 2, one byte": (0xA5, 0x09, 0x41, 0x00, 0xA8, 0x4D, 0x02, None),
    "count 2, three bytes": (0xA5, 0x0B, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00, 0x00),
    "count 1, two bytes": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x4D, 0x01, None, 0x00),
    "count 3, two bytes": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x4D, 0x03, None, 0x00),
}


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("body", list(OTHER_SIZES.values()), ids=list(OTHER_SIZES))
def test_a_write_of_another_size_is_refused(body, n):
    assert not frames.is_allowed(_w(n, *body))


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("position", range(10))
def test_each_byte_of_a_write_altered_is_refused_unless_it_is_another_of_the_five(position, n):
    """Every value at every position, checksum recomputed or not: only the five pass."""
    good = WRITE_REQUESTS[n]
    for value in range(256):
        altered = bytearray(good)
        altered[position] = value
        raw = bytes(altered)
        assert frames.is_allowed(raw) == (raw in WRITE_REQUESTS), raw.hex()
        if position < 9:
            fixed = raw[:-1] + bytes([checksum(raw[:-1])])
            assert frames.is_allowed(fixed) == (fixed in WRITE_REQUESTS), fixed.hex()


WRITE_SHAPED = {
    "save in place of the write": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x53, 0x02, None, 0x00),
    "page write eeprom in place": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x50, 0x02, None, 0x00),
    "bulk erase eeprom in place": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x4F, 0x02, None, 0x00),
    "page read eeprom in place": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x42, 0x02, None, 0x00),
    "auto-calibrate gain in place": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x5A, 0x02, None, 0x00),
    "auto-calibrate reactive in place": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x7A, 0x02, None, 0x00),
    "auto-calibrate frequency in place": (0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x76, 0x02, None, 0x00),
    "the write then save to flash": (0xA5, 0x0B, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00, 0x53),
    "the write then a calibration": (
        0xA5, 0x0C, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00, 0x5A, 0x03
    ),
    "save to flash then the write": (0xA5, 0x0B, 0x53, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00),
    "the write then a read": (0xA5, 0x0C, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00, 0x4E, 0x02),
    "a read then the write": (
        0xA5, 0x0F, 0x41, 0x00, 0xA8, 0x4E, 0x02, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00
    ),
    "two writes in one frame": (
        0xA5, 0x0E, 0x41, 0x00, 0xA8, 0x4D, 0x02, None, 0x00, 0x4D, 0x02, 0x00, 0x00
    ),
    "the write without its pointer": (0xA5, 0x07, 0x4D, 0x02, None, 0x00),
    "the pointer to 0x00A8 alone": (0xA5, 0x06, 0x41, 0x00, 0xA8),
}  # fmt: skip


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("body", list(WRITE_SHAPED.values()), ids=list(WRITE_SHAPED))
def test_flash_eeprom_calibration_and_mixed_frames_are_refused(body, n):
    frame = _w(n, *body)
    assert frame[1] == len(frame)  # well-formed: only the allowlist stops it
    assert not frames.is_allowed(frame)


@pytest.mark.parametrize("n", range(5))
def test_a_write_not_alone_truncated_or_extended_is_refused(n):
    write = WRITE_REQUESTS[n]
    other = WRITE_REQUESTS[(n + 1) % 5]
    cases = {
        "write+write": write + other,
        "the same write twice": write + write,
        "write+read": write + read_request(*FRAME_A),
        "read+write": read_request(*FRAME_A) + write,
        "write+5a": write + ID_PROBE,
        "5a+write": ID_PROBE + write,
        "leading byte": b"\x00" + write,
        "leading header": bytes([HEADER]) + write,
    }
    cases |= {f"first {k} bytes": write[:k] for k in range(1, 10)}
    cases |= {f"extra {x:02x}": write + bytes([x]) for x in (0x00, 0x06, 0xA5, 0x5A, write[-1])}
    for name, data in cases.items():
        assert not frames.is_allowed(data), name


# --------------------------------------------------------------------------- (b) the proof


def _passing_runs(stream: bytes) -> list[tuple[int, bytes]]:
    """Every byte run a chip could take for a frame (datasheet 4.0-4.2): it starts
    with the header A5, its second byte gives its length (at most 35, at least
    header + length + one command + checksum), and its last byte is the sum of
    the others modulo 256."""
    runs = []
    for i in range(len(stream)):
        if stream[i] != HEADER or i + 1 >= len(stream):
            continue
        length = stream[i + 1]
        if not 4 <= length <= 35 or i + length > len(stream):
            continue
        run = stream[i : i + length]
        if run[-1] == checksum(run[:-1]):
            runs.append((i, run))
    return runs


def _is_read_or_write_of_n(run: bytes) -> bool:
    """No other command: a pointer + read frame, or a pointer to 0x00A8 + write of 2."""
    if run[2] != SET_POINTER:
        return False
    if len(run) == 8:
        return run[5] == READ_N
    return len(run) == 10 and run[3:5] == b"\x00\xa8" and run[5:7] == bytes([WRITE_N, 2])


@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_no_misaligned_run_of_the_requests_passes_as_a_frame(n):
    """Every ordered sequence of n of the twelve requests (the lone 5A, the six reads,
    the five writes of N; n = 4: 20736 sequences), read from every offset."""
    checked = 0
    for sequence in itertools.product(TWELVE_REQUESTS, repeat=n):
        stream = b"".join(sequence)
        starts = set(itertools.accumulate((len(r) for r in sequence[:-1]), initial=0))
        real = {start: request for start, request in zip(sorted(starts), sequence)}
        for offset in range(len(stream)):
            # A chip that lost its place reads on from any offset.
            for i, run in _passing_runs(stream[offset:]):
                assert offset + i in starts, (stream.hex(), offset + i)
                assert run == real[offset + i], (stream.hex(), offset + i)
                assert run in TWELVE_REQUESTS[1:], run.hex()
                assert _is_read_or_write_of_n(run), run.hex()
                checked += 1
    assert checked > 0


def test_the_proof_finds_a_planted_misaligned_frame():
    """Positive control: a run that passes inside other bytes is found."""
    planted = b"\x00\x01" + _frame(0xA5, 0x04, 0x53) + b"\x02"
    assert [i for i, _ in _passing_runs(planted)] == [2]


def test_the_proof_finds_a_frame_hidden_between_requests():
    """Positive control on real requests: a save to flash planted between a write and
    a read is found at its own offset, beside the requests' real starts."""
    write, read = accumulation_write(1), read_request(*FRAME_A)
    stream = write + b"\x7f" + _frame(0xA5, 0x04, 0x53) + read
    runs = _passing_runs(stream)
    assert [i for i, _ in runs] == [0, 11, 15]
    assert [run for _, run in runs] == [write, _frame(0xA5, 0x04, 0x53), read]
    assert not _is_read_or_write_of_n(runs[1][1])


# --------------------------------------------------------------------------- (c) end to end


def _assert_only_allowed(meter: PtyMeter, written: int | None = None) -> list[bytes]:
    """Whole allowed requests only; the one write of ``written`` right after the probe
    (the run start's, ADR 0024 A1), else none."""
    stream = bytes(meter.received)
    requests, bad = split_requests(stream)
    assert bad is None, f"byte {bad} starts no allowed request: {stream[bad : bad + 16].hex()}"
    assert b"".join(requests) == stream
    writes = [k for k, r in enumerate(requests) if r in WRITE_REQUESTS]
    if written is None:
        assert writes == [] and all(r.kind in ("id", "read") for r in meter.requests)
    else:
        assert writes == [3] and requests[3] == accumulation_write(written)
        assert [r.kind for r in meter.requests if r.kind != "read"] == ["id", "write"]
    return requests


def _config(tmp_path, port: str):
    return write_config(tmp_path, device(port=port, channels=[channel(1), channel(2)]))


def _changing(k: int) -> Regs:
    return Regs().nth(k // 6)  # a new result every 6 polls of frame A


def test_check_writes_only_the_probe_and_the_documented_reads(tmp_path):
    with PtyMeter() as meter:
        config = _config(tmp_path, meter.path)
        assert cli.main(["check", "--config", str(config)]) == 0
    requests = _assert_only_allowed(meter)
    # The run-start probe first (docs/protocol.md, "Requests"): the lone 5A, the
    # configuration block, frame A.
    assert requests[:3] == [ID_PROBE, read_request(*CONFIGURATION), read_request(*FRAME_A)]
    assert requests.count(ID_PROBE) == 1
    # Then the calibration reads and one result (each frame B right after a frame A);
    # neither the number of frame A reads nor the order of these is pinned.
    for read in ((0x009C, 14), (0x00AA, 20), (0x00BE, 16), FRAME_B):
        assert read_request(*read) in requests[3:], read
    for k, request in enumerate(requests):
        if request == read_request(*FRAME_B):
            assert requests[k - 1] == read_request(*FRAME_A)


def test_read_writes_only_the_probe_and_frames_a_and_b(tmp_path):
    """At N=4 (-s 3, the chip's N: no write)."""
    plan = Plan(results=_changing)
    with PtyMeter(plan=plan) as meter:
        config = _config(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        argv = ["read", "--config", str(config), "--seconds", "1.5", "-o", str(out)]
        assert cli.main([*argv, "-s", "3"]) == 0
    requests = _assert_only_allowed(meter)
    assert requests[:3] == [ID_PROBE, read_request(*CONFIGURATION), read_request(*FRAME_A)]
    assert set(requests[3:]) == {read_request(*FRAME_A), read_request(*FRAME_B)}
    assert requests.count(ID_PROBE) == 1


def test_read_at_n_0_writes_the_probe_the_write_of_0_its_read_back_then_polls(tmp_path):
    """No -s: N=0 (ADR 0024 A1), the chip at its factory 4: the write of 0 and its
    read-back after the probe; then frames A and B and the guard's N reads only."""
    plan = Plan(results=_changing)
    with PtyMeter(plan=plan) as meter:
        config = _config(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        assert cli.main(["read", "--config", str(config), "--seconds", "1.5", "-o", str(out)]) == 0
    requests = _assert_only_allowed(meter, written=0)
    assert requests[:5] == [
        ID_PROBE,
        read_request(*CONFIGURATION),
        read_request(*FRAME_A),
        accumulation_write(0),
        read_request(*CONFIGURATION),
    ]
    assert set(requests[5:]) <= {
        read_request(*FRAME_A),
        read_request(*FRAME_B),
        read_request(*CONFIGURATION),
    }
    assert read_request(*FRAME_B) in requests[5:]
    assert requests.count(ID_PROBE) == 1
    run_requests(bytes(meter.received), written=0)


@pytest.mark.parametrize(("rows_per_s", "written"), [("3", None), (None, 0)], ids=["n4", "n0"])
def test_read_with_faults_injected_still_writes_only_allowed_requests(
    tmp_path, rows_per_s, written
):
    faults_a = {
        5: "silent",
        7: "nak",
        9: "csfail",
        11: "garbage",
        13: "short",
        15: "stray",
        16: "garbage",
    }
    faults_b = {0: "nak", 1: "silent", 2: "garbage", 3: "stray"}
    plan = Plan(a=faults_a, b=faults_b, results=_changing)
    with PtyMeter(plan=plan) as meter:
        config = _config(tmp_path, meter.path)
        out = tmp_path / "run.ndjson"
        argv = ["read", "--config", str(config), "--seconds", "2", "-o", str(out)]
        assert cli.main([*argv, *([] if rows_per_s is None else ["-s", rows_per_s])]) == 0
    requests = _assert_only_allowed(meter, written)
    assert meter.n_a > 17 and meter.n_b > 4  # every injected fault was reached
    # ADR 0024: the failed polls end in a restoration (a silence, or the pending result
    # of a failed frame B giving way to another one), whose guard reads N; nothing else
    # but the run start's write of N (and its read-back) when the chip held another N.
    polls = requests[3:] if written is None else requests[5:]
    assert set(polls) == {
        read_request(*FRAME_A),
        read_request(*FRAME_B),
        read_request(*CONFIGURATION),
    }
    run_requests(bytes(meter.received), written)  # each where ADR 0024 puts it


@pytest.mark.parametrize(("rows_per_s", "written"), [("3", None), (None, 0)], ids=["n4", "n0"])
def test_capture_writes_only_the_probe_and_frames_a_and_b(tmp_path, rows_per_s, written):
    plan = Plan(results=_changing, a={4: "nak"})
    with PtyMeter(plan=plan) as meter:
        config = _config(tmp_path, meter.path)
        out = tmp_path / "cap.jsonl"
        argv = ["capture", "--config", str(config), "--seconds", "1", "-o", str(out)]
        assert cli.main([*argv, *([] if rows_per_s is None else ["-s", rows_per_s])]) == 0
    requests = _assert_only_allowed(meter, written)
    assert requests[:3] == [ID_PROBE, read_request(*CONFIGURATION), read_request(*FRAME_A)]
    if written is None:
        assert set(requests[3:]) == {read_request(*FRAME_A), read_request(*FRAME_B)}
    else:  # the write of 0, its read-back; at N=0 the guard reads N before UNCHANGED too
        assert requests[3:5] == [accumulation_write(0), read_request(*CONFIGURATION)]
        polls = set(requests[5:])
        assert {read_request(*FRAME_A), read_request(*FRAME_B)} <= polls
        assert polls <= {read_request(*r) for r in (FRAME_A, FRAME_B, CONFIGURATION)}
    run_requests(bytes(meter.received), written)


@pytest.mark.parametrize("command", ["check", "read", "read-s3"])
def test_the_fake_meters_own_record_agrees(tmp_path, command):
    """The fake meter's image is at the factory N=4: ``check`` never writes, ``read``
    without -s writes 0 once (ADR 0024 A1), ``read -s 3`` (N=4) writes nothing."""
    record = tmp_path / "rx.bin"
    with FakeMeterProc("--record", str(record)) as fake:
        config = _config(tmp_path, fake.path)
        args = [command.split("-")[0], "--config", str(config)]
        if command != "check":
            args += ["--seconds", "1", "-o", str(tmp_path / "run.ndjson")]
        if command == "read-s3":
            args += ["-s", "3"]
        assert cli.main(args) == 0
        stderr = fake.end()
    stream = record.read_bytes()
    requests, bad = split_requests(stream)
    assert bad is None and requests and b"".join(requests) == stream
    writes = [r for r in requests if r not in SEVEN_REQUESTS]
    assert writes == ([accumulation_write(0)] if command == "read" else [])
    if writes:  # right after the probe, then read back
        assert requests[3:5] == [accumulation_write(0), read_request(*CONFIGURATION)]
    assert not [line for line in stderr.splitlines() if line.startswith("violation:")]
    assert stderr.splitlines()[-1] == (
        f"received {len(stream)} bytes, answered {len(requests)}, violations 0"
    )


# --------------------------------------------------------------------------- (d) refused first


@pytest.mark.parametrize(
    ("address", "count", "errors"),
    [
        (0x0002, 33, (ValueError, Mcp39fError)),
        (0x0002, 0, (ValueError, Mcp39fError)),
        (0x00A5, 1, (RefusedFrameError,)),
        (0xA500, 4, (RefusedFrameError,)),
        (0x0068, 1, (RefusedFrameError,)),  # its checksum would be A5
    ],
)
def test_a_refused_request_raises_before_any_byte_leaves(address, count, errors):
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            with pytest.raises(errors):
                port.transact(address, count)
            # The next allowed request is the first byte the port ever sent.
            tx = port.transact(*FRAME_A)
        assert tx.reply[:1] == b"\x06"
    assert bytes(meter.received) == read_request(*FRAME_A)


@pytest.mark.parametrize("address", [0x00A5, 0xA500, 0x0068])
def test_a_refused_read_names_its_frame_and_the_allowlist(address):
    frame = read_request(address, 1)
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            with pytest.raises(RefusedFrameError) as info:
                port.transact(address, 1)
            tx = port.transact(*FRAME_A)
        assert tx.reply[:1] == b"\x06"
    assert str(info.value) == f"refused to write {frame.hex()}: {REFUSAL}"
    assert bytes(meter.received) == read_request(*FRAME_A)


GATE_REFUSED = {
    "n 5": write_request(0x00A8, b"\x05\x00"),
    "n 255": write_request(0x00A8, b"\xff\x00"),
    "n 256": write_request(0x00A8, b"\x00\x01"),
    "0x00a9": write_request(0x00A9, b"\x00\x00"),
    "0x00a7": write_request(0x00A7, b"\x04\x00"),
    "three bytes": write_request(0x00A8, b"\x00\x00\x00"),
    "save to flash": _frame(0xA5, 0x04, 0x53),
    "bulk erase eeprom": _frame(0xA5, 0x04, 0x4F),
    "auto-calibrate gain": _frame(0xA5, 0x05, 0x5A, 0x03),
    "write+read": accumulation_write(0) + read_request(*FRAME_A),
    "write truncated": accumulation_write(2)[:9],
    "5a5a": ID_PROBE * 2,
}


@pytest.mark.parametrize("frame", list(GATE_REFUSED.values()), ids=list(GATE_REFUSED))
def test_the_gate_refuses_every_other_frame_by_name_before_any_byte_leaves(frame):
    """``SerialPort._write`` is the single place that writes (docs/protocol.md)."""
    with PtyMeter() as meter:
        with SerialPort(meter.path) as port:
            with pytest.raises(RefusedFrameError) as info:
                port._write(frame)
            # The next allowed request is the first byte the port ever sent.
            tx = port.transact(*FRAME_A)
        assert tx.reply[:1] == b"\x06"
    assert str(info.value) == f"refused to write {frame.hex()}: {REFUSAL}"
    assert bytes(meter.received) == read_request(*FRAME_A)
    assert meter.accumulation_n() == 4
