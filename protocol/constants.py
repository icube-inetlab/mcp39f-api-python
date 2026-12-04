"""Bytes, commands and registers of the MCP39F511N (docs/protocol.md).

Only what the driver sends and reads is named here. The one write it sends sets
the accumulation interval parameter N (ADR 0024); the flash, EEPROM and
calibration commands of the datasheet have no constant: the driver cannot build
them (docs/protocol.md, "Write policy").
"""

BAUD_RATE = 115200

# Requests.
HEADER = 0xA5  # first byte of every frame
ID_PROBE_BYTE = 0x5A  # sent alone, in place of a header: the device answers NAK + ID
CMD_SET_POINTER = 0x41  # + address high, address low
CMD_READ = 0x4E  # + number of bytes
CMD_WRITE = 0x4D  # + number of bytes, then the bytes, LSB first
READ_FRAME_BYTES = 8  # header, length, pointer packet (3), read packet (2), checksum
MAX_READ_BYTES = 32  # a frame is 35 bytes at most, 3 of them not data
# The one register the driver writes: the accumulation interval parameter N
# (u16), a result every 2^N line cycles. Volatile: a chip restart reloads the
# value of its flash (4 from the factory).
ACCUMULATION_N_ADDR = 0x00A8
ACCUMULATION_N_BYTES = 2
# The values of N the driver writes: those validated on the bench (ADR 0024).
ACCUMULATION_N_VALUES = range(5)
# Header, length, pointer packet (3), write packet (2 + 2 data bytes), checksum.
WRITE_FRAME_BYTES = 10

# Replies.
ACK = 0x06  # then: length, data (LSB first), checksum; alone in answer to a write
NAK = 0x15  # alone; followed by the ID byte in the answer to the ID probe
CSFAIL = 0x51  # alone: the frame's checksum did not match
REPLY_OVERHEAD_BYTES = 3  # ACK, length, checksum
ID_REPLY_BYTES = 2
WRITE_REPLY_BYTES = 1  # the lone ACK

# Output registers, read as two frames (docs/protocol.md, "Frames A and B").
FRAME_A_ADDR = 0x0002  # status, version, V, f, PF1, PF2, I1, I2, P1, P2, Q1
FRAME_A_BYTES = 32
FRAME_B_ADDR = 0x0022  # Q2, S1, S2
FRAME_B_BYTES = 12
# Frame A starts with the status and version words; the rest is the measurement.
MEASUREMENT_OFFSET = 4

# Configuration registers read at the start of a run: system configuration,
# event configuration, accumulation interval parameter N.
CONFIGURATION_ADDR = 0x00A0
CONFIGURATION_BYTES = 10
# The same block preceded by the two apparent power divisors (`check` only).
DIVISORS_ADDR = 0x009C
DIVISORS_BYTES = 14
# Calibration targets and ranges (`check` only): channel 1 with the voltage and
# line frequency targets, then channel 2.
CALIBRATION_1_ADDR = 0x00AA
CALIBRATION_1_BYTES = 20
CALIBRATION_2_ADDR = 0x00BE
CALIBRATION_2_BYTES = 16

# System status register (0x0002), datasheet register 6-1.
STATUS_BITS: tuple[str, ...] = (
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
STATUS_WIDTH = 16
# Set: active power positive (import); reactive power inductive (positive).
SIGN_ACTIVE_BITS = (0x0010, 0x0040)  # channel 1, channel 2
SIGN_REACTIVE_BITS = (0x0020, 0x0080)
SIGN_MASK = 0x00F0  # the four sign bits: data, never an event

FREQUENCY_HZ_PER_LSB = 0.001  # line frequency register: 1 mHz
POWER_FACTOR_PER_LSB = 1 / 32768  # signed, 2^-15 per LSB
