# Hardware testing

Procedures and results of the bench tests M1-M16, on an x86_64 dev PC (Ubuntu
24.04). P1 (2026-11-16) characterized
the board with read-only frames before any driver code existed
(`docs/protocol.md`); P2 (2026-11-16) ran M1 to M3 from the host with the
driver's CLI and the opt-in test tier (M12), on its final code (driver
`b680863`, after the fixes the test suite led to). P6 (2026-11-17) ran M4 to
M13, and M1 and M12 again, on driver `4a11963` through monitoring `553634c`:
its `monitor.py`, and its service run on the host on loopback ports
19000/19001 with `MONITORING_MCP39F_CONFIG`, as no Docker deployment existed
for this driver then (since 2026-11-18 a persistent `monitoring-mcp39f`
container serves it on 127.0.0.1:9100/9101); the Adecwatts MV2 chain was the
reference. The accumulation
interval N (ADR 0024) ran M14 and M16 on 2026-11-19 on driver `15c7821`
through monitoring `a4ad8e5`, the service again run on the host (loopback
19200/19201) while the persistent container stayed idle; M15 (a mains cut) and
the mains-cut part of M16 ran on 2026-11-20 on driver `113f607` through
monitoring `1d42754` (`monitor.py`), the container idle again. The driver
and monitoring commits cited here belong to the development history before
publication, kept in the laboratory's internal repository; the public history
starts at the publication commit.

## Rules

- One owner per port: `fuser -v <port>` first.
- Only the requests of `docs/protocol.md` are ever sent: the ID probe,
  register reads and the five writes of N (none in M1-M13, which ran before
  them). While a node runs a driver older than them, the chip goes
  back to N=4 after each step (a run with `-s 3`, or a mains cut).
- Hands-on steps (a monitor off and on, the board's mains input, the USB cable)
  are done live, one step at a time.

## Bench

- ADM00706 demo board (MCP39F511N, version 0xFB20) behind its MCP2221 bridge
  (`04d8:00dd`):
  `/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00`
  -> ttyACM0, mode 0660 root:dialout. Config `<bench.toml>`, the bench's own
  TOML written from `examples/mcp39f.example.toml` (`<mv2.toml>`: the MV2's,
  from the Adecwatts driver's template).
- Loads: the board's two outlets feed two monitors, about 0.18 A / 20 W and
  0.17 A / 18 W at 228 V, power factor about 0.47. Channel 1 is monitor B and
  channel 2 monitor A (by power level in P1, confirmed by switching each
  monitor in M5). The Adecwatts MV2 chain measures the same two monitors: it
  is the reference of M4 and M5.
- Host: Intel Core i7-1370P, Linux 7.0.0-43, Python 3.12.3, pyserial 3.5, clock
  synchronized by NTP.

## Tests

| # | Test | Expected | Result |
|---|---|---|---|
| M1 | `check` on the real meter | ID 0x03, version, N, configuration and calibration targets reported; units consistent with the config | pass (2026-11-16): ID 0x03, version 0xfb20, N 4, system configuration 0x1b000000, event configuration 0x10000000, status 0x00f0 (no flag); targets 2200 / 50000 / 50000 / 110000 / 95263 on both channels, divisors 3 and 3; `check: ok` |
| M2 | Rich read, both channels, 60 s (driver CLI) | about 3.1 results/s per series, one `t` and `seq` per result, `t` never decreases, 0 failed polls | pass (2026-11-16): 3002 polls, 0 failed; 188 results (3.123/s) on each of the 12 series, `seq` 0 to 187 in steps of 1, one `t` per `seq`, `t` never decreases; gaps 319.7 to 334.5 ms (185 at 320, 2 at 334: below); 0 events, 1 segment |
| M3 | Legacy read, one channel (`m0.ch1`), 60 s | same rate, plausible mA | pass (2026-11-16): 187 lines (3.124/s), 171.4 to 173.8 mA, mean 172.3 mA; gaps as in M2 |
| M4 | Accuracy against the MV2: `adecwatts read` and `mcp39f read` at the same time, 5 min | per monitor, the means of U, I and P compared; figures recorded whatever the verdict | outside the summed accuracy terms on U and I (2026-11-17): U -1.71 % (limit 1.5 %), I +4.28 % (A) and +4.09 % (B) (limit 2.0 %); P -1.87 % (A) and -1.75 % (B), within 2.1 %; the MV2's four modules agree within 0.17 %; which meter is off is not known |
| M5 | Mapping and timing (hands-on): monitor A, then B, off and on, both meters recording | each edge on exactly the expected channel; the edge within one result period plus one poll of the MV2's | pass (2026-11-17): channel 1 is monitor B, channel 2 monitor A; each edge on its channel only; the MCP's edges 41 to 298 ms after the MV2's (bound -20 to 377 ms) |
| M6 | Soak, 30 min, rich, through monitoring | 0 lost polls, rate stable, `UNCHANGED` and failed counts reported | pass (2026-11-17, through the service): 90001 polls, 0 failed; 5624 results (3 `UNCHANGED`), 187 or 188 a minute, 1 segment, 0 events; every line received; latency to the consumer median 3.6 ms; CPU 4.8 % of a core |
| M7 | `-s 1` and `-s 3`, both formats | exactly N rows/s per series | pass (2026-11-17, `monitor.py`): exactly N rows in every complete second, on the 1/N s grid; the first bucket's `t` can precede the run record's (below) |
| M8 | Through monitoring's service | `start` / `stop`, `rows` equals the lines received | pass (2026-11-17): lines received = `last_run.rows` in every run, port released; replies and refusals below |
| M9 | Configuration errors, missing port, permission, busy port (two readers) | located messages, `not_found`, `permission`, `busy` with their hints | pass (2026-11-17, `monitor.py`): located `invalid_configuration`, `device_not_found`, `device_init_failed` with the permission and busy hints; each at once |
| M10 | Mains off (hands-on): at open, then mid-run, then back | open refused with the mains hint; mid-run `device_silent`, then `device_restored` and a new segment | pass with a finding (2026-11-17): as expected, then the chip's start-up added two silences of one result period (3 silences, 4 segments in all) and its first results were zeros, then 240.4 V |
| M11 | USB unplugged mid-run (hands-on) | the run ends with `port_lost`; the next run works after the replug | pass (2026-11-17): `port_lost` 287 ms after the last result, every line delivered; `check` and a run work after the replug |
| M12 | Opt-in tier `--run-mcp39f -m mcp39f` | pass | pass (2026-11-16): 2 passed (`check`, a 5 s rich read); again on 2026-11-17 (driver `4a11963`): 2 passed from the driver and from monitoring's root |
| M13 | Write audit: the kernel's view of what was sent during a short read (`strace -e write`) | only the ID probe and the allowed frames | pass (2026-11-17): `check`, a 10 s `read`, `monitor.py --check` and a 10 s monitoring run wrote only the probe and the six read frames |
| M14 | Per N (no `-s`, then `-s` 3, 6, 12, 25, 50): the opt-in tier and 60 s rich reads | the rate of the N each `-s` picks; one write at the start when the chip held another N, none when it held it; 0 failed polls; the N=0 false-loss rate (stalls) recorded | pass (2026-11-19): every run at the N its `-s` picks, one `accumulation_n_set` when the chip held another N and none when it held it; 0 failed polls; 50.0, 25.0, 12.5, 6.2 and 3.1 results/s; the tier passed from both roots; N=0 false losses: 3 in a 30-minute soak through the service (one per 10 min) |
| M15 | Mains cut and return (hands-on) mid-run at N=0 | `device_silent`, `device_restored` and `accumulation_n_set` (found 4, set 0) in a new segment, rows again after the settle; no invalid result | pass with a finding (2026-11-20, two cuts through `monitor.py`): `device_silent`, then `device_restored` and `accumulation_n_set` (found 4, set 0) on one reading in a new segment, the first row 397 to 409 ms after it; no transition result; but the chip's first results after its start-up, after the settle, are out of range (396 to 398 V, then 272 V; below) |
| M16 | Write audit (`strace -e write`): `check`, runs at several `-s`, a mains cut | only the twelve requests; a write only at a run's start or after a chip restart, and only when the chip's N differed; `check` writes nothing | pass (2026-11-19; the mains cut on 2026-11-20): only the twelve requests; one write per run start whose chip held another N, none otherwise, none from either check; after a mains cut (2026-11-20) one write, on the restoring reading |

## Runs

### M1 (2026-11-16)

```
$ uv run mcp39f check --config <bench.toml>
port /dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00: MCP39F511N (ID 0x03), version 0xfb20, accumulation N 4 (a result every 16 line cycles)
system configuration 0x1b000000, event configuration 0x10000000, status 0x00f0 (flags: none)
calibration targets (register units): voltage 2200, line frequency 50000
  channel 1: current 50000, active power 110000, reactive power 95263, range 0x00130c12, apparent power divisor 3
  channel 2: current 50000, active power 110000, reactive power 95263, range 0x00130c00, apparent power divisor 3
now: 228.2 V, 49.971 Hz
  channel 1: 0.173 A, 20.04 W, 6.92 var, 39.47 VA, power factor 0.5077209473
  channel 2: 0.1563 A, 17.83 W, 6.53 var, 35.66 VA, power factor 0.5
check: ok
```

### M2, M3 (2026-11-16)

```
$ uv run mcp39f read --config <bench.toml> --seconds 60 -o rich.ndjson
mcp39f: INFO: bench: end seconds: polls 3002 (failed 0); results 188 (unchanged 0, segments 1); rows 2256
$ uv run mcp39f read --config <bench.toml> --format legacy --channels m0.ch1 --seconds 60 -o legacy.txt
mcp39f: INFO: bench: end seconds: polls 3002 (failed 0); results 187 (unchanged 0, segments 1); rows 187
```

Means over the rich run: 228.19 V, 49.933 Hz; channel 1 0.1731 A, 20.12 W,
6.89 var, 39.49 VA, power factor 0.509; channel 2 0.1568 A, 17.86 W, 6.51 var,
35.76 VA, power factor 0.499.

Gaps between consecutive results: 185 of 187 at 320 ms (one result every 16
polls) and 2 at 334 ms. The result period is not a whole number of polls, so
the result's phase drifts against the 20 ms grid. A read that reaches the chip
while it computes a result is answered about 5.5 ms late (a 10 ms round trip
instead of 4.5 ms) and already holds the new result. Once the phase has
crossed, the next poll detects the result with a normal reply: a gap of
320 + 20 - 5.5 ms. P1's 10 minute capture shows the same: 7 gaps of 334 ms,
each after detecting reads with 10 ms replies.

### M12 (2026-11-16)

```
$ MCP39F_TEST_CONFIG=<bench.toml> uv run pytest --run-mcp39f -m mcp39f
2 passed, 868 deselected in 5.42s
```

### Offline checks (2026-11-16)

- `replay` of the 10 minute P1 capture (30001 reads of frame A, 1874 of frame
  B): 1874 results, 22488 rows, 0 failed polls, 1 segment; every row equal to a
  hand decode of the capture (times to the microsecond, values to 1e-9).
- `read` against `tools/fake_meter.py`: every byte the driver wrote, recorded by
  the fake meter, is the ID probe or one of the six read frames of
  `docs/protocol.md`; 0 violations.
- The default test tier (868 tests, `tests/README.md`), written from these docs
  by a separate test author and then hardened, passes; it found 7 bugs in the
  first code, fixed before the runs above.

### P6 setup (2026-11-17)

Every command ran from monitoring's checkout with its virtual environment; the
driver CLIs as `python -m mcp39f` and `python -m adecwatts`, `monitor.py` from
a scratch directory (it writes `process.pid` in its working directory). The
service:

```
$ MONITORING_MCP39F_CONFIG=<bench.toml> \
  MONITORING_CONTROL_ADDR=127.0.0.1:19000 MONITORING_DATA_ADDR=127.0.0.1:19001 \
  python -m service.server
$ python -u -m service.client_example --control-addr 127.0.0.1:19000 \
  --data-addr 127.0.0.1:19001 --driver mcp39f --format rich --time T
```

`MONITORING_ADECWATTS_CONFIG` was unset: an MV2-less node. Each line the
client printed was stamped with its receipt time, for the latency to the
consumer. M1 again: the same registers as above, `check: ok`; through
monitoring, `monitor.py --driver mcp39f --driver-config ... --format rich
--check` prints `ok: mcp39f/MCP39F511N: serial bench at <port>`.

### M4 (2026-11-17)

```
$ python -m adecwatts read --config <mv2.toml> --format rich --seconds 300 -o mv2.ndjson &
$ python -m mcp39f read --config <bench.toml> --format rich --seconds 300 -o mcp.ndjson
```

MV2: 30014 frames, 0 missing, 0 rejected; MCP39F: 15002 polls, 0 failed, 938
results. Means over the common 294.7 s, the first 5 s left out. The MV2
reference is the mean of its four modules (the master and the three 6I). The
limits add the two meters' percentage terms: the MCP39F's datasheet (I and U
1 %, P 0.5 %) and the MV2's user guide V1.4 (U 0.5 %, I 1 %, P 1.6 %); the
guide's full-scale terms are not counted, the full scale being unknown.

| Quantity | MCP39F | MV2 (module spread) | Difference | Limit |
|---|---|---|---|---|
| U | 228.55 V | 232.54 V | -1.71 % | 1.5 % |
| I, monitor A | 0.16647 A | 0.15964 A (0.17 %) | +4.28 % | 2.0 % |
| P, monitor A | 17.904 W | 18.244 W (0.10 %) | -1.87 % | 2.1 % |
| I, monitor B | 0.18078 A | 0.17367 A (0.17 %) | +4.09 % | 2.0 % |
| P, monitor B | 20.162 W | 20.521 W (0.09 %) | -1.75 % | 2.1 % |

The signs and sizes are those of P1's 60 s window. The current difference is
common to both channels; the loads are switch-mode supplies (power factor
0.47 by the MCP39F), a hard case for both meters. Which meter is off is not
known: a reference load or meter would settle it. Line frequency 49.992 Hz.

### M5 (2026-11-17)

The MCP39F through `monitor.py --driver mcp39f --driver-config ... --format
rich -t 1500`, the MV2 through `python -m adecwatts read ... --format rich`,
both recording while the maintainer switched monitor A off and on, then B. An
edge's time is the first value of the transition beyond 5 % of the step from
the level before; the MV2's, the median of its three 6I modules. Bound on the
MCP39F's delay: one result (320 ms), one poll (20 ms), the longest reply
(11 ms), 16 ms for the 5 % threshold and the 6I's 10 ms step.

| Edge | MCP39F channel | MV2 channels | Other channel moved | MCP39F - MV2 |
|---|---|---|---|---|
| A off | ch2, 17.90 -> 2.67 W | `m*.ch1`, 18.30 -> 2.74 W | 0.04 W | +257 ms |
| A on | ch2, 2.68 -> 17.93 W | `m*.ch1`, 2.74 -> 18.26 W | 0.04 W | +174 ms |
| B off | ch1, 17.09 -> -0.17 W | `m*.ch2`, 17.45 -> 0.14 W | 0.13 W | +298 ms |
| B on | ch1, -0.14 -> 19.96 W | `m*.ch2`, 0.14 -> 20.35 W | 0.25 W | +41 ms |

The monitors also had short transients: each one's boot, and monitor A
blanking for about 2 s after B went off and after B came back. Both meters saw
each on the same channel, the MCP39F's lowest value 40 to 320 ms after the
MV2's. Monitor B switched off drew about 0.15 W by the MV2 (0.14 to 0.20 W
across its modules); the MCP39F reads it as -0.15 W.

### M6 (2026-11-17)

The service above, `--time 1800`:

- 90001 polls, 0 failed, 0 frame B failed; 5621 results and 3 `UNCHANGED`;
  one segment, no event; 67490 lines received, the service's
  `last_run.rows`; `end_reason` `signal`.
- 187 or 188 results in every full minute. Gaps between results: 5617 of 5623
  from 300 to 340 ms (320 ms; 13 of about 306 ms and 25 of about 334 ms,
  `docs/capabilities.md`); each `UNCHANGED` row came 375 to 380 ms after the
  result before it and 260 to 265 ms before the next.
- Latency to the consumer (receipt - `t`): median 3.6 ms, p99 5.1 ms, at most
  20 ms.
- CPU (`pidstat`, one-minute samples, % of one core): monitoring's reader
  3.9 % (at most 4.15 %), its collector 0.8 %, the service 0.08 %.

### M7 (2026-11-17)

```
$ monitor.py --driver mcp39f --driver-config ... --format rich -s 1 -t 60 -f s1-rich.ndjson
```

and `-s 3`, and `--format legacy --channels m0.ch2` with `-s 1` and `-s 3`.
Each run: 3001 polls, 0 failed, 187 results, `end_reason` `signal`; every
complete second has exactly N rows per series, every `t` is on the 1/N s
grid (rich: 61 and 179 rows per series; legacy: 61 and 180 lines). The first
bucket's row has `t` = the bucket start, which can precede the run record's
`t` (by 481 ms in the `-s 1` run): against "`t` never decreases from one line
to the next, run and summary included" (`docs/output-formats.md`). The
Adecwatts driver does the same (a 5 s MV2 read with `-s 1`). Not changed in
P6.

### M8 (2026-11-17)

- `start` (rich, both channels, `time` 120):
  `{"status": "ok", "session_id": "...", "argv": ["--driver", "mcp39f", "-t", "120", "--format", "rich", "--driver-config", "<path>", "--channels", "m0.ch1,m0.ch2", "--output-addr", "127.0.0.1:<port>"]}`;
  `stop` 20 s later: `{"status": "ok", "stop": "graceful", "rows": 746}`,
  answered in 0.25 s; 746 lines received.
- Lines received equal `last_run.rows` in every run: rich 30 s (1118),
  legacy `m0.ch2` 20 s (62, 3.13 lines/s, 164 to 173 mA), `samples` 3 20 s
  (734, exactly 3 rows/s per series), and the M6, M10 and M11 runs.
- First line 0.2 s and first measurement 0.3 s after the `start` request.
- Refused by the service: `pps_ptp: true` (`'pps_ptp' does not apply to
  driver mcp39f: it timestamps its own lines`), `samples: 4` (`'samples' must
  be an integer between 1 and 3`), `driver: adecwatts` (`driver adecwatts is
  not configured on this node: MONITORING_ADECWATTS_CONFIG is unset`).
  `channels: m0.ch3` passes the service's syntax check; the run refuses it
  (`channel m0.ch3 is not declared for bench (m0.ch1, m0.ch2)`, in the
  service's log) and ends with 0 rows.
- After each run the port was free and `process.pid` gone.

### M9 (2026-11-17)

`monitor.py --driver mcp39f --driver-config <file> --format rich --check`,
exit status 1, at once:

| Case | Output |
|---|---|
| No `[device.resolution]` | `error[invalid_configuration]: ...: device[0].resolution: is required: ...` and a hint |
| Absent by-id port | `error[device_not_found]: mcp39f: no unit is connected` (monitoring's message for every driver: no hint, no path) |
| `--device nosuch` | `error[device_not_found]: mcp39f: no unit with serial nosuch is connected (connected: bench (MCP39F511N))` |
| Port without permission (a mode 000 file) | `error[device_init_failed]: ...: cannot open: Permission denied`, `hint: add the user to the dialout group and log in again` |
| Port held by a driver `read` (`--check`, then a run) | `error[device_init_failed]: ...: cannot open: Device or resource busy`, `hint: another process holds the port: find it with fuser -v <port>` |

### M10 (2026-11-17)

- Mains off at open: `monitor.py --check` exits 1 after 0.26 s with
  `error[device_init_failed]: ...: no answer to the ID probe: is the board's
  mains input powered? ...` and the same text as its `hint:` line. Through the
  service, `start` answers `ok` and the run ends 0.24 s later with 0 rows; the
  reason is only in the service's log.
- Mains cut mid-run (service, rich): `status_changed` `VSAG`, then
  `AC_STATUS`; on its supply's reserve the chip gave zero results for about
  1.5 s (one result, then `UNCHANGED` rows), then `device_silent` (3
  timeouts).
- Mains back 57.7 s later: `device_restored` (`silent_ms` 57704, 571
  timeouts, 1 bad reply), segment 1. During its start-up the chip then left two
  gaps of about one result period unanswered, each a `device_silent` and
  `device_restored` pair (segments 2 and 3), with `status_changed` `AC_STATUS`
  and `VSURGE`. Its first results: two `UNCHANGED` rows of zeros, 240.4 V,
  then 227.5 V; the line frequency read 50.2 to 50.4 Hz and was within
  0.06 Hz of 50 Hz after 2.6 s.
- In all: 3 silences, 4 segments, 4 baselines; 5115 lines, all received;
  `stop` graceful.

### M11 (2026-11-17)

The USB cable unplugged during a service run (rich): `end_reason` `port_lost`
287 ms after the last result (the kernel's `USB disconnect` in the same
second); all 1406 lines received; the service's log:
`error[device_init_failed]: ...: request failed: [Errno 5] the port is
readable but returns no data` and `hint: unplugged? Replug the board's USB
cable and start a new run`; no process or `process.pid` left. After the
replug (the same USB path, ttyACM0): `check` ok and a 20 s run, 746 lines, 0
failed polls. The ModemManager rule of `docs/troubleshooting.md` gave the new
tty `ID_MM_DEVICE_IGNORE=1`, and ModemManager logged nothing at the plug.

### M12, M13 (2026-11-17)

```
$ MCP39F_TEST_CONFIG=<bench.toml> python -m pytest --run-mcp39f -m mcp39f
2 passed, 6294 deselected in 6.17s       (monitoring's root)
$ MCP39F_TEST_CONFIG=<bench.toml> python -m pytest --run-mcp39f -m mcp39f
2 passed, 896 deselected in 5.40s        (the driver's root)
$ strace -f -y -xx -e trace=write -o TRACE <command>
```

Every byte written to the meter's tty, parsed as a sequence of the seven
requests of `docs/protocol.md` (checksums recomputed by an unpublished
audit script):

| Command | Bytes | `5A` | 32 @ 0x0002 | 12 @ 0x0022 | 10 @ 0x00A0 | 14 @ 0x009C | 20 @ 0x00AA | 16 @ 0x00BE | Other |
|---|---|---|---|---|---|---|---|---|---|
| `mcp39f check` | 57 | 1 | 2 | 1 | 1 | 1 | 1 | 1 | 0 |
| `mcp39f read --seconds 10` | 4281 | 1 | 503 | 31 | 1 | 0 | 0 | 0 | 0 |
| `monitor.py --check` | 17 | 1 | 1 | 0 | 1 | 0 | 0 | 0 | 0 |
| `monitor.py -t 10`, rich | 4273 | 1 | 502 | 31 | 1 | 0 | 0 | 0 | 0 |

No other tty was written to. A synthetic trace with a write frame showed that
the audit flags a forbidden request.

### M14 (2026-11-19)

The driver's CLI, 60 s rich reads in this order, each from the N the one
before left (the chip held 4 before the first):

```
$ python -m mcp39f read --config <bench.toml> --format rich --seconds 60 [-s S] -o run.ndjson
```

| `-s` | N | Write at the start (found -> set) | Polls (failed) | Results | Rows per series | Empty buckets |
|---|---|---|---|---|---|---|
| none | 0 | 4 -> 0 | 6002 (0) | 2984 | 2984 | - |
| 50 | 0 | none | 6002 (0) | 3000 | 2992 | 108 of 35400 (0.31 %) |
| 25 | 1 | 0 -> 1 | 3002 (0) | 1498 | 1498 | 0 |
| 12 | 2 | 1 -> 2 | 3002 (0) | 749 | 719 | 0 |
| 6 | 3 | 2 -> 3 | 3002 (0) | 374 | 359 | 0 |
| 3 | 4 | 3 -> 4 | 3002 (0) | 187 | 179 | 0 |

- Every run: `run.meter.accumulation_n` its N, the write's event before the
  first row, one segment, no other event, 0 frame B failed, `t` never
  decreasing, every value plausible (228.5 to 229.9 V: no transition result,
  which ADR 0024 puts at about 910 V after 4 -> 0). Without `-s`, `seq` in
  steps of 1; with `-s S`, at most S rows in every complete second, on the
  1/S s grid.
- Without `-s` (N=0): 50.006 results/s, gaps between results 15.0 to 24.6 ms
  (median 20.0). The first row came 352 ms after the write: the settle (one
  N=4 period plus two 10 ms polls) and the next result; 16 results fewer than
  the run that wrote nothing.

The opt-in tier (`check`, a 5 s read without `-s` at N=0, then one with `-s 3`
at N=4):

```
$ MCP39F_TEST_CONFIG=<bench.toml> python -m pytest --run-mcp39f -m mcp39f
3 passed, 1937 deselected in 10.67s      (the driver's root)
3 passed, 8619 deselected in 11.53s      (monitoring's root)
```

Through monitoring, `monitor.py --driver mcp39f --driver-config ... -t 60`
from a scratch directory, in this order:

| Run | N | Write (found -> set) | Polls (failed) | Results | Lines | Empty buckets |
|---|---|---|---|---|---|---|
| rich | 0 | 4 -> 0 | 6001 (0) | 2982 | 35784 rows | - |
| rich, `-s 50` | 0 | none | 6001 (0) | 2999 | 35928 rows | 72 of 35400 (0.20 %) |
| rich, `-s 25` | 1 | 0 -> 1 | 3001 (0) | 1498 | 17928 rows | 60 of 17700 (0.34 %) |
| legacy `m0.ch2` | 0 | 1 -> 0 (on stderr) | - | - | 2995 (49.98/s) | - |
| rich, `-s 1` | 4 | 0 -> 4 | 3001 (0) | 187 | 720 rows | 0 |
| legacy `m0.ch2`, `-s 3` | 4 | none | - | - | 180, exactly 3 per second | 0 |

Each rich run had the run record's N, the start's event before the first row,
one segment and `end_reason` `signal`; after each, the port was free and
`process.pid` gone.

Through monitoring's service, run on the host (`MONITORING_MCP39F_CONFIG`
only, control and data on 127.0.0.1:19200/19201), started with P6's commands:

- Rich, both channels, no `samples`, `time` 1800 (N=0, written from 4):
  180000 polls, 0 failed, 0 frame B failed; 89978 results, 2998 to 3002 in
  every full minute (49.997/s); 1079742 lines received, the service's
  `last_run.rows`. Latency to the consumer (receipt - `t`): median 3.64 ms,
  p99 25.3 ms, at most 34.6 ms. CPU (`pidstat`, one-minute samples, % of one
  core): monitoring's reader 6.2 (at most 7.0), its collector 2.0, the
  service 0.75.
- The N=0 false-loss rate: 3 `polling_stalled` in the 30 minutes, one per
  10 minutes on the 10 ms grid (ADR 0024's characterization, with an
  unpublished scratch tool: one per 2 to 4 minutes), hence 4 segments; each
  cost one result (gaps of 33.5 to 39.9 ms across the
  segments). Their `gap_ms` (12, 17, 19) is the time between the two
  readings' returns; the rule fired on the span from the earlier frame A's
  request, which a slow reply lengthens.
- `samples` 51 and 0 refused (`'samples' must be an integer between 1 and
  50`); `samples` 50 for 10 s (N=0, no write): 5954 lines, `last_run.rows`,
  48 of 5400 buckets empty (0.89 %); `samples` 3 (written from 0 to 4),
  stopped after 20 s: `{"status": "ok", "stop": "graceful", "rows": 723}`,
  723 lines received, one `UNCHANGED` result 18 s in (N=4's rule, as in M6).
- After the service stopped, the port was free, `process.pid` gone, and the
  chip read N=4.

### M15 (2026-11-20)

```
$ monitor.py --driver mcp39f --driver-config ... --format rich -t 600 -f run.ndjson
```

From a scratch directory, the chip put at N=4 first (a 1 s `read -s 3`), so
each run wrote 4 -> 0 at its start; the board's mains input unplugged about
60 s in and plugged back 30 to 60 s later; `monitor.py --stop` about 95 s
after the return. Run 1 ran under `strace` (M16), run 2 without.

| Run | Silence (failed polls) | The restoring reading | First row after it | Results (rows) | Segments | `end_reason` |
|---|---|---|---|---|---|---|
| 1 (`strace`) | 63.8 s (631 timeouts, 1 bad reply) | `device_restored`, `accumulation_n_set` 4 -> 0, `status_changed` | 409 ms | 13154 (157848) | 18 | `signal` |
| 2 | 48.4 s (478 timeouts, 2 bad replies) | the same | 397 ms | 9316 (111792) | 2 | `signal` |

- At the cut, as in M10: `status_changed` (`VSAG`, then `AC_STATUS` or
  `VSURGE`), the collapsing line (run 2: 156.6 V, 0.89 A and 62 W per channel
  1.3 s before the silence), zeros on the chip's reserve for about 1.1 s (45
  and 34 results, most of them `UNCHANGED`), then `device_silent`.
- At the return: one reading carried `device_restored`, `accumulation_n_set`
  (`n_found` 4, `n_set` 0) and `status_changed`, in a new segment; no other
  write and no other silence (M10's two start-up silences did not recur). The
  settle held the rows back for 340 ms; then came four `UNCHANGED` rows of
  zeros (the chip still starting), and `AC_STATUS` cleared 449 and 457 ms
  after the return.
- Finding: the chip's first results after its start-up are not valid at N=0.
  About 33 ms after `AC_STATUS` cleared came a result of 396.0 V (run 1) and
  397.7 V (run 2), with about 90 VA per channel; then 218 to 223 V; then
  271.5 and 272.6 V after a 31 ms interval; then 217 to 225 V, rising, the
  line frequency at 49.74 to 50.3 Hz for the first second. Against the
  results around them, 396 V is about sqrt(3.3) times the voltage and 272 V
  about sqrt(1.5) times: consistent with first intervals about two line
  cycles too long (one 31 ms), scaled as one cycle. The write's own invalid
  result would read about 910 V (4 -> 0) and fall inside the settle. M10 at
  N=4 showed the same first result as 240.4 V, 5 % high, where two extra
  cycles weigh 16 times less. Both come after the settle and are emitted:
  a follow-up, not yet scheduled.
- `seq` in steps of 1, one `t` per `seq`, summary rows equal to the lines,
  polls total equal to valid plus failed. Run 1's 16 `polling_stalled` (gaps
  of 17 to 25 ms) came from `strace` stopping the process at every write; run
  2 had none in 236 s.
- After both runs: the port free, `process.pid` gone, `check` N 0 (the
  guard's write, left as set).

### M16 (2026-11-19, 2026-11-20)

```
$ strace --seccomp-bpf -f -ttt -y -xx -s 256 -e trace=write -o TRACE <command>
```

In this order, each from the N the one before left (the last row on 2026-11-20,
after the chip was put at N=4). Every byte written to the
meter's tty, parsed as a sequence of the twelve requests of `docs/protocol.md`
by an unpublished audit script that rebuilds them from that page (checksums
recomputed;
self-tested on synthetic traces, a save-to-flash frame among them):

| Command | Chip N before | Bytes | `5A` | 32 @ 0x0002 | 12 @ 0x0022 | 10 @ 0x00A0 | 14, 20, 16 @ 0x009C, 0x00AA, 0x00BE | Writes of N | Other |
|---|---|---|---|---|---|---|---|---|---|
| `mcp39f check` | 4 | 57 | 1 | 2 | 1 | 1 | 1 each | 0 | 0 |
| `monitor.py --check` | 4 | 17 | 1 | 1 | 0 | 1 | 0 | 0 | 0 |
| `mcp39f read --seconds 10` | 4 | 11923 | 1 | 1003 | 484 | 2 | 0 | 1 (N=0) | 0 |
| `mcp39f read --seconds 10 -s 50` | 0 | 12033 | 1 | 1003 | 500 | 1 | 0 | 0 | 0 |
| `mcp39f check` | 0 | 57 | 1 | 2 | 1 | 1 | 1 each | 0 | 0 |
| `monitor.py --check` | 0 | 17 | 1 | 1 | 0 | 1 | 0 | 0 | 0 |
| `monitor.py -t 10` | 0 | 12025 | 1 | 1002 | 500 | 1 | 0 | 0 | 0 |
| `monitor.py -t 10 -s 25` | 0 | 6035 | 1 | 502 | 249 | 2 | 0 | 1 (N=1) | 0 |
| `monitor.py -t 10 -s 3` | 1 | 4291 | 1 | 502 | 31 | 2 | 0 | 1 (N=4) | 0 |
| `monitor.py`, a mains cut (2026-11-20, M15's run 1) | 4 | 322053 | 1 | 27041 | 13154 | 59 | 0 | 2 (N=0) | 0 |

Every write at a run's start came fourth: the ID probe, the configuration read, the run's first
frame A, the write, then the configuration read again (the read-back) and the
polls. `mcp39f check` printed `accumulation N 0` and `check: ok` on the chip
at N=0; `monitor.py --check` printed `ok` at both N. No other tty was written
to. After the mains cut (the last row), the second write of N came 3.5 ms
after the restoring reading's frame A, right after the guard's configuration
read, and was followed by the read-back. The 59 configuration reads: the
start's and the restore's, each with its read-back, and one before each of the
55 `UNCHANGED` results.
