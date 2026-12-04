# Protocol

What the driver sends to an MCP39F511N and what it reads back. Sources:
Microchip DS20005473B (MCP39F511N datasheet), DS50002445B (ADM00706 demo board
user's guide) and DS20005292C (MCP2221 USB bridge). Each statement is tagged
**[V]** verified on the bench (`docs/hardware-testing.md`) or **[D]**
datasheet only.

## Link

- UART, 115200 baud, 8N1, request then reply; the chip never speaks first. [V]
- On the ADM00706 the UART sits behind an MCP2221 bridge (USB `04d8:00dd`,
  `cdc_acm`, a `/dev/ttyACM*` port) and an optocoupler. The chip is supplied
  from the mains side: with the board's mains input off, the bridge still
  enumerates and the chip stays silent. [V]
- The chip has no serial number. The bridge's USB descriptor is the same on
  every board. [V]

## Requests

A frame is `A5 | number of bytes | command packets | checksum`, at most 35
bytes; the checksum is the sum of all the other bytes modulo 256. No command
of a frame runs unless its length and checksum pass. [D]

The driver sends exactly three things:

| Request | Bytes | Reply |
|---|---|---|
| ID probe | `5A`, alone, in place of a header | `15 <id>`: `03` for the MCP39F511N [V] |
| Register read | `A5 08 41 hh ll 4E nn cs`: set the address pointer to `hhll`, read `nn` bytes (1..32) | `06 | nn + 3 | nn bytes, LSB first | checksum` [V] |
| Write of N | `A5 0A 41 00 A8 4D 02 0n 00 cs`, n = 0..4, cs = E7 + n: set the pointer to 0x00A8, write 2 bytes LSB first | `06` alone (ACK) [V] |

The datasheet's example (table 4-2), 32 bytes at 0x0002, is `A5 08 41 00 02 4E
20 5E`: the driver builds it byte for byte. [V]

Other replies to a frame: `15` (NAK: frame received, command refused) and `51`
(CSFAIL: the frame's checksum did not match). [D]

### Write policy

The driver changes one register only, the accumulation interval parameter N
(0x00A8), through the five exact frames above (ADR 0024 of the monitoring
project). It never saves it: N is volatile, and a chip restart (a mains cut)
reloads the value of the flash, 4 from the factory. It writes at a run's start
when the chip holds another N than the run's (`read`, `capture`, monitoring's
run start), and during a run when the restart guard finds another N
(`docs/output-formats.md`, "Results, `seq` and segments"); `check` never
writes. Each write must be answered by a lone ACK, then the configuration is
read back. The commands it never sends:

| Command | Byte | Effect |
|---|---|---|
| Register write | `4D` | anything but the five writes of N: changes a register (configuration, calibration) |
| Save registers to flash | `53` | makes every read/write register permanent, calibration included |
| Page write EEPROM, bulk erase EEPROM | `50`, `4F` | change the EEPROM |
| Auto-calibrate gain, reactive gain, frequency | `5A`, `7A`, `76` inside a frame | rewrite the calibration |
| Page read EEPROM | `42` | harmless, not needed |

How it is enforced:

- No constant or function for these commands exists in the code; the write of
  N is built by one function, for n = 0..4 only.
- `transport.SerialPort._write` is the only place that writes to the port, and
  it refuses whatever `protocol.frames.is_allowed` rejects, before any byte
  leaves: the lone `5A`, one 8-byte frame of exactly `41 hh ll 4E nn` with
  its length and checksum, or one of the five writes of N, byte for byte.
- A read frame whose address or checksum byte equals `A5` is refused too. The
  header byte then appears only as the first byte of a frame: a chip that lost
  its place in the stream can find a frame only at a real frame start; none of
  the five writes holds `A5` after its first byte. Checked exhaustively: in every sequence of the requests the driver sends, read from
  any offset, the only byte runs that pass length and checksum are the
  requests themselves.
- The twelve requests the driver ever sends: `5A`, reads of 32 bytes at
  0x0002, 12 at 0x0022, 10 at 0x00A0, 14 at 0x009C, 20 at 0x00AA, 16 at
  0x00BE, and the five writes of N.
- On the bench, the kernel's record of every byte written to the tty
  (`strace`, `docs/hardware-testing.md`, M13) held only the ID probe and the
  reads, for the driver's `check` and `read` and for monitoring's `--check`
  and a run, before the writes of N existed [V]. With them (M16), the same
  checks and runs at several `-s` sent only the twelve requests, a write only
  at the start of a run whose chip held another N, never from a check [V];
  after a mains cut mid-run (M15), one write when the restart guard found
  N=4, on the restoring reading [V].
- Latched status flags (sag, surge, events) are reported, never cleared:
  clearing needs a register write.

## Registers read

All values are little-endian. Units of the voltage, current and power
registers depend on the board's calibration (`docs/configuration.md`).

### Frame A: 32 bytes at 0x0002 (every poll)

| Address | Register | Type | Notes |
|---|---|---|---|
| 0x0002 | System status | b16 | flags and the four sign bits (below) |
| 0x0004 | System version | u16 | 0xFB20 on the bench board [V] |
| 0x0006 | Voltage RMS | u16 | 0.1 V per LSB on the ADM00706 [V] |
| 0x0008 | Line frequency | u16 | 1 mHz per LSB, fixed [D]; valid from 45 to 65 Hz [D] |
| 0x000A, 0x000C | Power factor 1, 2 | s16 | 2^-15 per LSB; 0x7FFF is the largest value, read as 1 [D] |
| 0x000E, 0x0012 | Current RMS 1, 2 | u32 | 0.1 mA per LSB on the ADM00706 [V] |
| 0x0016, 0x001A | Active power 1, 2 | u32 | magnitude; 0.01 W per LSB on the ADM00706 [V] |
| 0x001E | Reactive power 1 | u32 | magnitude; 0.01 var per LSB [V] |

### Frame B: 12 bytes at 0x0022 (once per result)

| Address | Register | Type | Notes |
|---|---|---|---|
| 0x0022 | Reactive power 2 | u32 | magnitude |
| 0x0026, 0x002A | Apparent power 1, 2 | u32 | 0.01 VA per LSB; S = V x I / 10^divisor in register units, within 1 LSB over 1874 results [V] |

### Status word

| Bit | Name | Meaning |
|---|---|---|
| 0, 1 | `VSAG`, `VSURGE` | voltage sag, surge (latched) |
| 2, 3 | `OVERCURR1`, `OVERPOW1` | over current, over power, channel 1 |
| 4, 5 | `SIGN_PA_CH1`, `SIGN_PR_CH1` | set: active power positive (import); reactive power inductive (positive) |
| 6, 7 | `SIGN_PA_CH2`, `SIGN_PR_CH2` | the same for channel 2 |
| 8, 9 | `OVERCURR2`, `OVERPOW2` | channel 2 |
| 10, 11 | `EVENT1`, `EVENT2` | event pins' detection (latched) |
| 12 | `AC_STATUS` | set: AC detection failed |

The sign bits are data (the signs of P and Q). On the bench the word stayed
0x00F0 for 10 minutes: four sign bits set, no flag. [V] At a mains cut it went
to 0x00F1 (`VSAG`), then 0x1000 (`AC_STATUS` set, `VSAG` and the sign bits
clear); at the return `AC_STATUS` and `VSURGE` were set and cleared again
during the chip's start-up. With the bench's event configuration (0x10000000)
neither `VSAG` nor `VSURGE` stayed set, although the driver writes nothing
(`docs/hardware-testing.md`, M10). [V]

### Configuration (start of a run): 10 bytes at 0x00A0

| Address | Register | Type | Bench value [V] |
|---|---|---|---|
| 0x00A0 | System configuration | b32 | 0x1B000000 (factory; energy counting off) |
| 0x00A4 | Event configuration | b32 | 0x10000000 |
| 0x00A8 | Accumulation interval parameter N | u16 | 4 (factory, in flash) |

A result is computed over 2^N line cycles: one cycle (20 ms at 50 Hz) at N=0
to 16 (320 ms) at N=4. The datasheet's accuracy figures assume N = 4; N=0..3
were measured against it on the bench (`docs/capabilities.md`). A run sets N
from its `-s` (`docs/configuration.md`); a chip holding an N outside 0..4 is
refused (`check` exits 1, a run does not start). The configuration is read at
a run's start, after each write of N, and by the restart guard.

### Calibration targets (`check` only)

14 bytes at 0x009C (apparent power divisors 1 and 2, then the block above), 20
at 0x00AA (calibration voltage, calibration line frequency, range 1, then the
current, active and reactive power targets of channel 1) and 16 at 0x00BE
(range 2 and the targets of channel 2). Bench values [V]: divisors 3 and 3;
voltage 2200, line frequency 50000, current 50000, active power 110000,
reactive power 95263 on both channels, i.e. 220.0 V, 50.000 Hz, 5.0000 A,
1100.00 W, 952.63 var: the units of the table above.

The energy counters (0x002E to 0x006D) are not read: counting is off at the
factory, and turning it on needs a register write. They read 0 on the bench. [V]

## Behaviour measured on the bench

P1 (`docs/hardware-testing.md`), ADM00706, 50 Hz mains, a poll of frame A every 20 ms for 10 minutes:

- 30001 polls, all answered; round trip of frame A (request written to reply
  read) 4.5 ms median, 11 ms at most. [V]
- A new result every 16 line cycles: 1874 results in 600 s, none missed. There
  is no data-ready flag and no result counter: a result is new when the bytes
  of frame A after the status and version words changed. [V]
- No read ever showed a result half updated: no two changes closer than 305 ms,
  and frame B read right after a change always belonged to the same result. [V]
- A read that reaches the chip while it computes a result is answered about
  5.5 ms late (a 10 ms round trip instead of 4.5 ms) and already holds the new
  result: the longest replies are these. [V]
- With two loads, no two consecutive results were identical. One quantity alone
  often is (the voltage or the frequency repeated about half the time), so two
  idle channels would hide about one result in four: hence the `UNCHANGED` rule
  of `docs/output-formats.md`. [V]
- ModemManager probed the port when the board was plugged ("not supported by
  any plugin") and left one stray NAK byte in the input; the driver flushes the
  input before every request. See `docs/troubleshooting.md`. [V]

The writes of N (ADR 0024's characterization, its section 4): six writes
(4 to 0, 0 to 1, 1 to 2, 2 to 3, 3 to 4, 4 to 0), each answered by a lone `06`
after 1.7 to 1.9 ms (5.9 ms when it met a computation) and read back at once. After
a mains cut the chip held 4: N is volatile. Each write gives exactly one
invalid result, at most one old period after the ACK: the interval in progress
keeps its old length with the new N's scaling (910 V and 16 times the power
after 4 to 0). At N=0: 2998 to 3000 results in 60 s (20.0 ms apart), none
missed on a 10 ms grid; one frame B in about 20500 read the next result. [V]

A mains cut mid-run at N=0, twice (`docs/hardware-testing.md`,
M15): after its start-up the chip held N=4 and took the restart guard's write
at once. Its first results after the start-up are not valid: about 33 ms after
`AC_STATUS` cleared, 396 and 398 V (about sqrt(3.3) times the line), then
272 V after a 31 ms interval, then normal values; consistent with first
intervals about two line cycles too long, scaled as one cycle. At N=4 the same
first result read 5 % high (M10). [V]

Through monitoring, 30 minutes (`docs/hardware-testing.md`, M6):
90001 polls, all answered; 5621 results and 3 `UNCHANGED` readings. Gaps
between results: 320 ms, and about 306 ms (13 times) or 334 ms (25 times),
when a poll met the chip computing (`docs/capabilities.md`, "Timestamps"). [V]

## Not verified

- How the chip treats a byte that starts no frame, and whether an unfinished
  frame times out. [D: unstated]
- The single-channel MCP39F511 (ID 0x01) and MCP39F511A (ID 0x04): refused,
  their register maps differ. [D]
- 60 Hz mains, an N above 4, another baud rate (the chip's UART bits). [D]
