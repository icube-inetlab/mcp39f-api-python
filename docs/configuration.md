# Configuration

The driver reads one TOML file. The chip has no serial number, and the units of
its registers depend on the board's calibration: the file is the only source of
the unit's name, of its channel names and of what one register LSB is worth.
Nothing is autodetected or guessed. Example: `examples/mcp39f.example.toml`
(every field commented).

## Structure

```toml
[[device]]                      # one or more
name = "bench"                  # identifies the unit in every output line
port = "/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00"
model = "MCP39F511N"
mains_hz = 50                   # optional, default 50; only 50 is accepted
channels = [
  { index = 1, name = "monitor B", group = "desk", tags = ["screen"] },
  { index = 2, name = "monitor A", enabled = false },
]

  [device.resolution]           # required, no default
  voltage_v = 0.1               # one LSB of the voltage RMS register, in volts
  current_a = 0.0001            # one LSB of the current RMS registers, in amperes
  power_w = 0.01                # one LSB of the active (W), reactive (var) and apparent (VA) power registers
```

In TOML the inline `channels` array must come before the `[device.resolution]`
table, as above: after it, the key would belong to that table.

## Rules

Every error names its location, for example
`bench.toml: device[0].channels[1].index: 3 is out of range 1..2`.
The CLI exits with status 2 on any of them.

| Key | Rule |
|---|---|
| (any table) | unknown keys are refused |
| `device` | at least one `[[device]]` table |
| `device.name` | required; `[A-Za-z0-9._-]+`, at most 64 bytes; unique in the file |
| `device.port` | required; printable text of 1 to 4096 bytes; prefer the `/dev/serial/by-id/` path |
| `device.model` | required; `"MCP39F511N"`. `"MCP39F511"` and `"MCP39F511A"` are refused as not supported (another register map) |
| `device.mains_hz` | integer; 50. 60 is refused as not validated |
| `device.resolution` | required table with exactly `voltage_v`, `current_a`, `power_w`; each a number greater than 0 and at most 1 |
| `device.channels` | required; an array of 1 or 2 inline tables |
| `channels[].index` | required; 1 or 2 (the chip's channel); unique |
| `channels[].name` | required; printable text of 1 to 64 bytes in UTF-8; unique in the device |
| `channels[].enabled` | boolean, default true |
| `channels[].group` | printable text of 1 to 64 bytes |
| `channels[].tags` | at most 8 distinct printable strings of 1 to 32 bytes |

### Resolution

The MCP39F511N stores what its calibration made of the inputs: the same
register value means another current on another board design. The three values
are therefore required. For the ADM00706 demo board as shipped they are 0.1 V,
0.1 mA and 0.01 W (`docs/protocol.md`). Each is at most 1 (one LSB worth at
most 1 V, 1 A or 1 W): no board needs more, and a larger value could overflow.

`mcp39f check` cross-checks them against the chip: it computes apparent power as
V x I / 10^divisor in register units, so `power_w` must equal `voltage_v x
current_a x 10^divisor` with the divisor the chip stores for each channel (3 on
the ADM00706). A mismatch is reported and `check` exits 1. A run does not
repeat this check.

The line frequency (1 mHz per LSB) and the power factor (2^-15 per LSB) are
fixed by the chip and are not configured.

## Selection

Channel ids are `m0.ch1` and `m0.ch2`: the meter is one module, numbered 0, so
ids follow the grammar of the other records drivers (`m<module>.ch<index>`).

- Without `--channels`: every enabled channel, in configuration order.
- With `--channels m0.ch2,m0.ch1`: those channels, still in configuration
  order. An id that is malformed, not declared, disabled or given twice is
  refused (exit 2).
- `--format legacy` carries exactly one channel: one enabled channel in the
  file, or one id given.
- `--device NAME` chooses among several `[[device]]` tables; it is required
  when the file declares more than one.

The device's voltage and frequency series are always part of a rich run.
`mcp39f channels --config FILE` lists the ids.

## Rows per second and the accumulation interval

The file does not set the chip's accumulation interval N (a result every 2^N
line cycles): an `accumulation_n` key is refused as unknown. Each run sets it
from the rows per second it asks (`-s`, or the `samples` of monitoring's
service): the largest N whose results still cover them, `50 // 2^N >= -s`
(ADR 0024 of the monitoring project, amendment 1).

| `-s` | N | Results per second at 50 Hz |
|---|---|---|
| none | 0 | 50, each a row |
| 1-3 | 4 | 3.1 |
| 4-6 | 3 | 6.25 |
| 7-12 | 2 | 12.5 |
| 13-25 | 1 | 25 |
| 26-50 | 0 | 50 |

`-s` is refused outside 1..50 (exit 2). A run writes N when the chip holds
another (`docs/protocol.md`, "Write policy"); the chip keeps it until it
restarts, which reloads the value of its flash (4 from the factory). `check`
never writes. A capture takes `-s` only to pick N, as a run does.
