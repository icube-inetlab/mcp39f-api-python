# mcp39f-api-python

Python driver for the Microchip **MCP39F511N** dual-channel mains power
monitor (ADM00706 demo board) over its UART and USB bridge. It polls the chip's
output registers, detects each new result, timestamps it with the host clock,
and writes either one legacy `<t> ; <mA>` line per result of one channel or a
self-describing NDJSON record per measurement. It sends the ID probe, register
reads and one write: the chip's accumulation interval N, which a run sets from
its rows per second, never saved to the chip's flash
([docs/protocol.md](docs/protocol.md), "Write policy").

It is a standalone package, laid out to be the `mcp39f/` submodule of the
monitoring project (`--driver mcp39f`).

## What it measures

Only what the chip computes, one result every 2^N mains cycles: every cycle
without `-s` (N=0: 20 ms at 50 Hz, about 50 results per second), up to 16
cycles (N=4: 320 ms, about 3.1 per second) when `-s` asks few rows per second
([docs/configuration.md](docs/configuration.md), "Rows per second and the
accumulation interval"):

- RMS voltage (V) and line frequency (Hz) for the device;
- RMS current (A), active power (W, signed), reactive power (var, signed),
  apparent power (VA) and power factor per channel.

Timestamps come from the host clock. PTP-PPS is not supported: the chip has no
time input. See [docs/capabilities.md](docs/capabilities.md).

## Install

```sh
uv sync                          # Python 3.12, pyserial
uv run mcp39f --help
```

Without uv: `pip install .` from the repository root. The user needs read and
write access to the port (group `dialout`).

## Use

```sh
cp examples/mcp39f.example.toml site.toml      # name the unit, its port, its channels
uv run mcp39f channels --config site.toml       # ids m0.ch1, m0.ch2
uv run mcp39f check --config site.toml          # model, configuration, one result; never writes
uv run mcp39f read --config site.toml --seconds 60 -o run.ndjson   # every result (N=0)
uv run mcp39f read --config site.toml --format legacy --channels m0.ch1
uv run mcp39f read --config site.toml -s 1      # 1 row/s per series (N=4)
uv run mcp39f capture --config site.toml --seconds 30 -o capture.jsonl
uv run mcp39f replay capture.jsonl --config site.toml
```

Exit codes: 0 ok, 1 runtime failure, 2 usage or configuration error.

## Documentation

| Document | Contents |
|---|---|
| [docs/configuration.md](docs/configuration.md) | TOML format, rules, the register resolution, channel selection, rows per second and N |
| [docs/output-formats.md](docs/output-formats.md) | legacy and rich v1 formats, timestamps, results and segments, events, captures |
| [docs/protocol.md](docs/protocol.md) | requests, the write policy, registers, what was verified on the bench |
| [docs/architecture.md](docs/architecture.md) | modules, data path, polling, CLI |
| [docs/capabilities.md](docs/capabilities.md) | hardware, rates, timing, limits |
| [docs/troubleshooting.md](docs/troubleshooting.md) | errors and fixes, ModemManager |
| [docs/hardware-testing.md](docs/hardware-testing.md) | bench procedures and results |

## Development

```sh
uv run pytest                    # default tier, no hardware (tests/README.md)
MCP39F_TEST_CONFIG=site.toml uv run pytest --run-mcp39f -m mcp39f   # a real board, mains on
uv run ruff check .
python -m mcp39f.tools.fake_meter --link /tmp/meter   # a fake port, the bench's registers
```

## License

BSD-3-Clause (see [LICENSE](LICENSE)).
