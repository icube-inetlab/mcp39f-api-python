# Architecture

The repository root is the Python package `mcp39f` (flat layout, like the
`adecwatts` driver): monitoring mounts it as the submodule `mcp39f/` and imports
it from there; a standalone install maps the package to the root (`package-dir
= {"mcp39f" = "."}`). Runtime dependency: pyserial only (TOML through
`tomllib`, JSON through the standard library). No code is shared with the
`adecwatts` driver: the common ideas (rich lines, `-s` averaging, clock anchors,
the exclusive port) are implemented here again.

## Data path

```
Poller.poll()                    10 ms (N=0) or 20 ms grid, monotonic     device/polling.py
  SerialPort.transact()          one request, one reply, two stamps        transport.py
  SerialPort.write_accumulation_n()   the restart guard's write of N       transport.py
    frames.is_allowed()          the only gate to the port                 protocol/frames.py
  Detector.on_a() and the        baseline, change, pending frame B,
  requests it makes              UNCHANGED deadlines, silence, restart
                                 guard, settle                             device/polling.py
  -> Reading(kind, t_mono_ns, frame A, frame B, fault)     (picklable)
Pipeline.feed(reading)                                                     pipeline.py
  -> events                      failed polls, silence, stall, status
  -> decode_outputs()            registers from the two payloads           protocol/registers.py
  -> scale()                     V, Hz, A, W, var, VA, PF; signs           device/scaling.py
  -> Timing.stamp()              stamp + segment anchor                    device/timing.py
  -> measurements                selected series, UNCHANGED flag           measure.py
  -> Averager                    -s N epoch grid                           averaging.py
  -> legacy / rich               lines                                     output/
```

`Pipeline.feed(reading) -> list[str]` and `Pipeline.finish(reason) -> list[str]`
are the whole output interface: the CLI and monitoring's adapter only move
readings in and lines out. The pipeline never raises on a failed poll; it counts
it (`accounting.py`) and reports it as events.

## Polling

The chip has no data-ready flag, so the driver polls. Everything that depends on
time or decides what to send lives in `device/polling.py`; the pipeline only
turns readings into lines.

- `Detector` is pure: it sees transactions (bytes and stamps) and keeps the
  rules of `docs/output-formats.md` ("Results, `seq` and segments"). A live run
  and a replayed capture go through the same object.
- `Poller.poll()` waits for the next tick of its grid (10 ms at N=0, 20 ms at
  N=1..4), reads frame A, then sends what the detector requests (`Request`:
  frame B, the configuration read, the write of N) until the detector gives the
  poll's one `Reading`. With the 100 ms reply timeout a poll lasts at most
  about 400 ms (frame A, the N read, the write, the read-back). A poll that
  comes late (the previous one overran its tick, a timeout for example) runs at
  once, and the next one is back on the grid: missed ticks are skipped, never
  caught up (no burst).
- A `Reading` holds bytes, integers and enums only: it can cross a process
  boundary (monitoring's reader and collector are two processes).

## Modules

| Module | Role |
|---|---|
| `errors.py` | exceptions; the CLI maps ConfigError and UsageError to exit 2, the rest to 1 |
| `config/model.py`, `config/loader.py` | declared device, validated, located errors |
| `protocol/constants.py` | bytes, commands, register addresses, status bits |
| `protocol/frames.py` | the read frame, the five writes of N, the allowlist (`is_allowed`), reply parsing, fault kinds |
| `protocol/registers.py` | payloads -> raw registers; status flags |
| `device/models.py` | the family by ID byte; the N a run sets from `-s`; `Meter` (what the probe learned), `NWrite` |
| `device/scaling.py` | register units -> physical units, signs |
| `device/polling.py` | `Detector`, `Poller`, `Reading`, `Request`, `read_head`, `replay` |
| `device/timing.py` | clock anchors, per-segment conversion, the forward shift |
| `measure.py` | series, measurements, events, channel selection |
| `averaging.py` | `-s N` buckets |
| `output/legacy.py`, `output/rich.py` | formats (docs/output-formats.md) |
| `pipeline.py`, `accounting.py` | the chain above and its summary |
| `transport.py` | `SerialPort` (115200, exclusive + TIOCEXCL, allowlisted writes, one deadline per reply), `Transaction`, the capture line, `ReplayLog` |
| `reader.py` | `ThreadedReader`: the poller in a thread, bounded queue |
| `probe.py` | open check: ID probe, configuration block, frame A; `set_accumulation_n`, the run start's write of N; for `check`, the calibration targets and the units cross-check |
| `cli.py` | the `mcp39f` command |
| `tools/fake_meter.py` | a pty that answers the protocol from a register image or a capture, records what it receives and reports any frame that is not a read |

## CLI

`mcp39f` or `python -m mcp39f`. Exit codes: 0 ok, 1 runtime failure, 2 usage or
configuration error.

| Command | Purpose |
|---|---|
| `check --config C [--device NAME]` | identify the chip; show its version, N, configuration, calibration targets and one scaled result; cross-check the configured resolution (exit 1 on a mismatch, or a chip N outside 0..4); never writes |
| `read --config C [--device NAME] [--format legacy\|rich] [--channels IDS] [-s N] [--seconds T] [-o FILE]` | acquire; `-s` (1..50) also picks N; probes first, writes N when the chip holds another, and refuses to start on no answer, another model, a chip N outside 0..4 or a write not taken; SIGINT/SIGTERM end the run with its summary |
| `replay FILE --config C [...] [--start EPOCH]` | the same detection and pipeline over a capture |
| `capture --config C [--device NAME] [-s N] --seconds T -o FILE` | the transactions of a run (`-s` only picks N), one JSON line each, no decoding, its head first (the configuration read, the write of N); SIGINT/SIGTERM end it early, the lines written kept (exit 0) |
| `channels --config C [--device NAME]` | ids, states, names |

`channels` prints `# device <name> <model> port <port>`, then one line per
declared channel, its fields separated by tabs: the id, `enabled` or
`disabled`, the name, then `group=<group>` and `tags=<a>,<b>` when set. `check`
prints its values as the rich format does (`%.10g`, with `.0` added to an
integral value).

Output files are created, never overwritten (exit 2 if the file exists, checked
before the port is opened). `read` and `capture` create their file once the port
is open and the probe passed: a run that fails to start leaves no file. Logs and
errors go to stderr.

## Concurrency

In the CLI the poller runs in a thread and puts readings in a bounded queue (512
readings: about 5 s at N=0, 10 s at N=1..4); a full queue drops the reading and counts it
(`queue_overflow`), so the polls keep their grid whatever the consumer does. The
consumer formats and writes. A port error (unplug) ends the run with
`end_reason` `port_lost` and exit 1. Any other exception once the output is open
ends `read` or `replay` with the `summary` (`end_reason` `error`, best effort),
closes the output and stops the reader.

## Limits

One process per port (exclusive open), one meter per process. A privileged
container or root on the host bypasses TIOCEXCL.
