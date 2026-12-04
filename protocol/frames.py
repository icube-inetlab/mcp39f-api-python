"""Request frames the driver may send, and the decoding of a reply.

The driver reads the device and writes one register, the accumulation interval
parameter N (docs/protocol.md, "Write policy"): :func:`is_allowed` is the single
gate every byte passes before the port. It accepts the lone ID probe, one exact
shape of frame, "set the address pointer, read N bytes", and the five frames
that write N = 0..4; nothing else can be written.
"""

from enum import StrEnum

from .constants import (
    ACCUMULATION_N_ADDR,
    ACCUMULATION_N_BYTES,
    ACCUMULATION_N_VALUES,
    ACK,
    CMD_READ,
    CMD_SET_POINTER,
    CMD_WRITE,
    CSFAIL,
    HEADER,
    ID_PROBE_BYTE,
    MAX_READ_BYTES,
    NAK,
    READ_FRAME_BYTES,
    REPLY_OVERHEAD_BYTES,
    WRITE_FRAME_BYTES,
)

ID_PROBE = bytes([ID_PROBE_BYTE])
MAX_ADDRESS = 0xFFFF


class Fault(StrEnum):
    """Why a request got no valid reply."""

    TIMEOUT = "timeout"  # no byte within the reply timeout
    NAK = "nak"  # the device refused the frame
    CHECKSUM_FAILED = "checksum_failed"  # the device received a frame with a bad checksum
    BAD_REPLY = "bad_reply"  # anything else: truncated, wrong length or checksum, garbage
    # The chip acknowledged the write of N, and the configuration read right after
    # shows another N.
    NOT_APPLIED = "not_applied"


def checksum(data: bytes) -> int:
    """Sum of the bytes modulo 256 (datasheet 4.2)."""
    return sum(data) & 0xFF


def read_frame(address: int, count: int) -> bytes:
    """The frame that reads ``count`` bytes at ``address`` (datasheet table 4-2)."""
    if not 0 <= address <= MAX_ADDRESS:
        raise ValueError(f"address {address:#x} is out of range 0..{MAX_ADDRESS:#x}")
    if not 1 <= count <= MAX_READ_BYTES:
        raise ValueError(f"cannot read {count} bytes in one frame: 1..{MAX_READ_BYTES}")
    body = bytes(
        [HEADER, READ_FRAME_BYTES, CMD_SET_POINTER, address >> 8, address & 0xFF, CMD_READ, count]
    )
    return body + bytes([checksum(body)])


def accumulation_n_frame(n: int) -> bytes:
    """The frame that writes N = ``n`` (0..4): set the pointer to 0x00A8, write 2 bytes."""
    if n not in ACCUMULATION_N_VALUES:
        raise ValueError(
            f"cannot write the accumulation interval parameter {n}: "
            f"{ACCUMULATION_N_VALUES.start}..{ACCUMULATION_N_VALUES.stop - 1}"
        )
    body = bytes(
        [
            HEADER,
            WRITE_FRAME_BYTES,
            CMD_SET_POINTER,
            ACCUMULATION_N_ADDR >> 8,
            ACCUMULATION_N_ADDR & 0xFF,
            CMD_WRITE,
            ACCUMULATION_N_BYTES,
            n & 0xFF,
            n >> 8,
        ]
    )
    return body + bytes([checksum(body)])


# The only writes the driver may send. None holds the header after its first
# byte, so the header still only starts a frame (see is_allowed).
ACCUMULATION_N_FRAMES = frozenset(accumulation_n_frame(n) for n in ACCUMULATION_N_VALUES)


def is_allowed(data: bytes) -> bool:
    """Whether ``data`` is the lone ID probe, exactly one pointer + read frame, or
    exactly one of the five writes of N.

    A read frame whose address or checksum equals the header byte is refused
    too: the header then only ever appears as the first byte of a frame, so a
    device that lost its place in the stream can only find it again at a real
    frame start, never inside a frame.
    """
    if data == ID_PROBE or bytes(data) in ACCUMULATION_N_FRAMES:
        return True
    return (
        len(data) == READ_FRAME_BYTES
        and data[0] == HEADER
        and data[1] == READ_FRAME_BYTES
        and data[2] == CMD_SET_POINTER
        and data[5] == CMD_READ
        and 1 <= data[6] <= MAX_READ_BYTES
        and data[7] == checksum(data[:7])
        and HEADER not in data[1:]
    )


def reply_bytes(count: int) -> int:
    """Length of the reply to a read of ``count`` bytes: ACK, length, data, checksum."""
    return count + REPLY_OVERHEAD_BYTES


def parse_reply(reply: bytes, count: int) -> bytes | Fault:
    """The ``count`` data bytes of a read's reply, or why it is not valid."""
    if not reply:
        return Fault.TIMEOUT
    if reply == bytes([NAK]):
        return Fault.NAK
    if reply == bytes([CSFAIL]):
        return Fault.CHECKSUM_FAILED
    size = reply_bytes(count)
    if (
        len(reply) != size
        or reply[0] != ACK
        or reply[1] != size
        or reply[-1] != checksum(reply[:-1])
    ):
        return Fault.BAD_REPLY
    return reply[2:-1]


def parse_write_reply(reply: bytes) -> Fault | None:
    """None when the reply to a write is the lone ACK, else why it is not."""
    if reply == bytes([ACK]):
        return None
    if not reply:
        return Fault.TIMEOUT
    if reply == bytes([NAK]):
        return Fault.NAK
    if reply == bytes([CSFAIL]):
        return Fault.CHECKSUM_FAILED
    return Fault.BAD_REPLY


def parse_id_reply(reply: bytes) -> int | None:
    """The ID byte of the answer to the ID probe (NAK + ID), None if it is not one."""
    if len(reply) == 2 and reply[0] == NAK:
        return reply[1]
    return None
