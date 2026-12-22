# Output formats

Two formats: `legacy` (one channel, the line shape of monitoring's PPK2 runs) and
`rich` (schema v1, NDJSON, every series and record self-describing; the keys,
their order and their types are those of the Adecwatts driver's schema v1, so
one parser reads both). Lines end with `\n` in the driver's own output; the
pipeline returns them without a terminator. The driver emits only what the chip
computes: voltage and line frequency for the device; current, active power,
reactive power, apparent power and power factor per channel. No energy: the
chip's counters are off and turning them on needs a write (docs/protocol.md).

## Timestamps

- Host clock only, never PPS/PTP (`"pps_ptp": false` in the run record): the
  chip has no time input and no clock output.
- Each read is stamped with the host monotonic clock when it returns. A
  result's time is the stamp of the first read of frame A that showed it,
  converted to epoch time by one realtime anchor taken at the segment start.
  Times never decrease within a segment and are immune to NTP steps there.
- Each anchor reads the realtime clock between two monotonic reads (the
  tightest of 5 attempts), so a preemption between the two clocks' reads
  cannot skew it.
- The `run` record's time is the run's start, from one anchor taken when the
  pipeline is built: its realtime, or, when the caller gives the monotonic
  stamp of the run's first poll (monitoring builds the pipeline at its first
  reading), the realtime of that stamp. The same anchor serves the first
  segment.
- A segment whose first time would fall before the run's last time (host clock
  stepped back between segments) is shifted forward to it, with `-s` too, where
  the last time may still be in the averager; the summary counts these shifts
  (`timing.shifted_segments`, `timing.shifted_ns`).
- Replay: time = `--start` (default 0) + the offset of the stamp from the first
  reading's stamp.
- What a time means: the values cover the 2^N line cycles that ended at most
  one poll period (10 ms at N=0, 20 ms at N=1..4) plus one reply time (4.5 ms
  median; at most 15.2 ms at N=0, 12.3 ms at N=1..4 on the bench) before `t`,
  plus the chip's own delay from the end of the cycles to the registers (not
  known). `t` is epoch seconds with 6 decimals, truncated to the microsecond.

## Results, `seq` and segments

- The chip computes one result per 2^N line cycles, N set by the run
  (`docs/configuration.md`): one cycle at N=0 (20 ms at 50 Hz, about 50
  results per second), 16 at N=4 (320 ms, about 3.1). The driver reads frame A
  every 10 ms at N=0, every 20 ms at N=1..4; a result is new when its
  measurement bytes changed. Frame B is then read at once: one result, one
  `t`, one `seq`, one row per series.
- `seq` counts the results emitted since the run started, from 0, in steps of 1.
- A result identical to the previous one cannot be seen. When nothing changed
  for k result periods plus two polls after the last change (k = 1, 2, ...; the
  period is 2^N cycles of the line frequency the chip measures, of the nominal
  mains if that frequency is outside 45 to 65 Hz), the registers are read again
  and emitted with the flag `UNCHANGED` and the time of that poll's read of
  frame A (the restart guard reads N first, below). A steady input therefore keeps the device's rate; such a row is a new reading of the
  registers, not the arrival of a result.
- A segment is a run of results with no gap. `segment` counts from 0. The
  first valid answer of a segment is a baseline: the driver cannot know how
  old it is, so it only sets the comparison bytes and gives no row (at most
  one result is lost at each segment start). Readings dropped by the CLI's
  reader queue are the exception: they start no segment and leave no step in
  `seq` (`queue_overflow`, below).
- A new segment starts when a result may have been lost. At N=4: polls failed
  for one result period minus two polls (280 ms at 50 Hz) or more since the
  last poll fully answered (the meter was silent: `device_silent`, then
  `device_restored`), or two polls were more than that apart with none failed
  (the host did not poll: `polling_stalled`). At N=0..3: a read's span, from
  the request of the last valid read of frame A to this read's return, less
  the 3.73 ms a frame A read spends on the wire, exceeds one result period
  (silent for a failed read, and at N=0 one timed-out read already is;
  `polling_stalled` when no poll failed). At every N, also when a result whose
  frame B failed gives way to another. Before the run's first valid answer,
  that time counts from the return of the run's first read.
- A shorter run of failed polls loses nothing: the next result is only seen
  later, by the duration of the failed polls. The `polls_failed` event comes
  just before its rows.
- When frame B fails after a change, the result waits: the next poll sees the
  same change and reads frame B again. Its time stays the first read that
  showed it.
- Restart guard (every N): at the first valid answer after a silence, and
  before each `UNCHANGED` reading, the configuration is read. A chip at another
  N (a restart reloads its flash's, 4 from the factory) gets the run's N
  written back: that poll's answer starts a new segment and carries
  `accumulation_n_set`. A failed step (no valid answer, a write refused, a
  read-back showing another N: `not_applied`) is a failed poll, and the next
  valid answer runs the guard again; inside a settle (below) nothing is
  written. A chip N outside 0..4 ends the run with an error.
- Settle, after each write of N (the run start's included): the interval in
  progress when the chip takes a write keeps its old length with the new N's
  scaling, one invalid result at most one old period after the write. Until
  the old N's result period plus two polls have passed since the write, a
  change gives no row (no frame B, no `UNCHANGED`, no new segment for a
  stall); the first valid frame A read after it takes the comparison bytes
  again, so the invalid result is never emitted. About 340 ms from N=4 to 0,
  60 ms from 0 to 4.

## Ordering

- `t` never decreases from one line to the next (run and summary included),
  with one exception: with `-s N`, the first bucket's rows carry the bucket's
  start, which can precede the `run` record's `t` by less than 1/N s (481 ms
  in a `-s 1` run on the bench, docs/hardware-testing.md).
- The lines of one result are contiguous and share one `t`: the events raised
  with it first, then voltage, frequency, then the selected channels in
  configuration order, each with current, power, reactive power, apparent
  power, power factor.
- With `-s N`, the rows of a bucket come before the events raised in it.

## Legacy

```
1794841749.035114 ; 183.7000
```

`<t> ; <current mA, 4 decimals>`: the RMS current of the single selected channel
in milliamperes, one line per result (or per `-s` bucket). Exactly one channel
(docs/configuration.md, "Selection"). No run, event or summary record enters the
stream: events and the end report go to the log (stderr). The value is an AC
RMS current, not DC.

## Rich (schema v1)

Every line is one JSON object; `t` is always the first key, then `v` (schema
version, 1) and `record`. Within v1 changes are additive only (new keys, new
record or event kinds). Numbers: `t` has 6 decimals; `value` uses up to 10
significant digits (a 32-bit register has up to 10) and always reads as a JSON
float (`230.0`); NaN and infinity are never written.

### `measurement`

```json
{"t":1794839272.463999,"v":1,"record":"measurement","series":"bench/m0.ch1/current","device":"bench","module":0,"kind":"MCP39F511N","module_sn":"bench","channel":1,"name":"monitor B","phase":1,"quantity":"current","unit":"A","value":0.1845,"n":1,"seq":0,"segment":0,"flags":[]}
```

| Key | Type | Meaning |
|---|---|---|
| `series` | string | `<device>/m0.ch<index>/<quantity>`, or `<device>/m0.u1/voltage`, `<device>/m0.u1/frequency` |
| `device` | string | device name from the config |
| `module` | int | 0: the meter is one module |
| `kind` | string | `MCP39F511N` |
| `module_sn` | string | the device name: the chip has no serial number |
| `channel` | int or null | 1 or 2; null for the device's voltage and frequency |
| `name` | string | channel name; `U1` for the voltage, `f` for the frequency |
| `phase` | int | 1 |
| `quantity`, `unit` | string | below |
| `value` | float | the scaled register (mean over the bucket with `-s`) |
| `n` | int | values averaged: 1 without `-s` |
| `seq`, `segment` | int | result and segment (first value's with `-s`) |
| `flags` | array of strings | sorted; empty or `UNCHANGED` |

Key order is exactly the order above, after `t`, `v`, `record`.

| `quantity` | `unit` | Scope | Value |
|---|---|---|---|
| `voltage` | `V` | device | RMS voltage register x `voltage_v` |
| `frequency` | `Hz` | device | line frequency register x 0.001 |
| `current` | `A` | channel | RMS current register x `current_a` |
| `power` | `W` | channel | active power register x `power_w`, signed: negative when the status bit `SIGN_PA_CH<i>` is clear (export) |
| `reactive_power` | `var` | channel | reactive power register x `power_w`, signed: negative when `SIGN_PR_CH<i>` is clear (capacitive) |
| `apparent_power` | `VA` | channel | apparent power register x `power_w` |
| `power_factor` | `` (empty) | channel | signed register / 32768, as the chip stores it: at most 0.9999695 |

### `run` (first line)

`driver` ("mcp39f"), `driver_version`, `format` ("rich"), `device`, `device_sn`
(the device name), `mains_hz`, `rows_per_s` (N or null), `timestamp`
(`{"method":"host-monotonic-first-read","clock":"host","pps_ptp":false}`),
`modules` (one: `module` 0, `kind`, `module_sn`, `block` 0), `channels` (the
selected ones: `channel_id`, `module`, `channel`, `name`, `phase`, `group`,
`tags`), `series` (`series`, `quantity`, `unit`, `channel_id`, `phase`) in
output order, then two keys the Adecwatts schema does not have: `resolution`
(`voltage_v`, `current_a`, `power_w` from the config) and `meter`, what the probe
read at the start: `model`; `id` (the ID byte) and `accumulation_n` (the N in
force for the run, after the start's write), integers;
`version`, `system_configuration`, `event_configuration` and `status`,
lowercase hexadecimal strings with `0x`, zero-padded to the register's width
(`0xfb20`, `0x1b000000`); `status_flags`, the names of the flags set (sign bits
excluded) in bit order. `meter` is null in a replay. A run that receives no
answer still writes its run and summary records.

### `event`

`{"t":..,"v":1,"record":"event","event":"<kind>","device":..,"segment":..,
<kind fields>,"detail":"<human text>"}`.

| `event` | Fields | When |
|---|---|---|
| `polls_failed` | `polls_failed`, `reasons` (`timeout`, `nak`, `checksum_failed`, `bad_reply`, `not_applied`) | a run of failed polls shorter than the silence threshold ended; emitted with the next valid poll, in the same segment |
| `device_silent` | `polls_failed`, `reasons` (so far) | a failed poll finds that a result may have been lost ("Results, `seq` and segments"; at N=4, no poll fully answered for a result period minus two polls); emitted once per silence, in the segment that went silent (0 when none had started) |
| `device_restored` | `silent_ms` (since the time of the last valid reading, or since the return of the run's first read), `polls_failed`, `reasons` | the first valid answer that is a baseline after failed polls: they lasted long enough for a result to be possibly lost ("Results, `seq` and segments"), or a result was lost behind a failed frame B or guard. A new segment starts, and the event carries it. It follows `device_silent`, or comes alone when the meter answers again just as a result became possibly lost. A meter silent from the run's first poll: both events carry segment 0, the first segment, which starts at the restore |
| `polling_stalled` | `gap_ms` | two polls were more than the threshold apart although none failed (the host did not poll): a new segment starts, and the event carries it; never for a segment that a write of N starts |
| `status_changed` | `status` (the word: `0x` and 4 lowercase hexadecimal digits), `set`, `cleared` (flag names, in bit order; an undocumented bit is `BIT<n>`) | a status flag other than the four sign bits changed since the last valid poll; for a live run's first valid poll, since the probe (the `run` record's `meter.status`); in a replay the first valid poll only sets the reference. The driver never clears a latched flag |
| `queue_overflow` | `readings` | the CLI's reader queue (512 readings: about 5 s of polls at N=0, 10 s at N=1..4) was full and readings were dropped: results may be missing. Emitted with the next valid reading taken from the queue after the drop was counted; the queue keeps the oldest readings, so the dropped ones were polled at least a queue's length after that reading (5 to 10 s for the first drop, more while the consumer stays behind). It starts no segment and `seq` has no step there. Drops counted after the last reading taken are in the summary only. Through monitoring the readings pass through a queue without a limit: none is dropped and this event does not occur |
| `accumulation_n_set` | `n_found`, `n_set` | the chip acknowledged a write of N (`n_set`; it held `n_found`): the run start's, with the run's first reading, and each one of the restart guard, with the reading of the poll that wrote (a failed poll when the read-back failed) |

The events of one reading come in this order: `queue_overflow`, then at most
one of `device_restored`, `polls_failed` and `polling_stalled`, then
`accumulation_n_set`, then `status_changed`; on a failed poll, `device_silent`
then `accumulation_n_set`. The keys of `reasons` are sorted.

A failed poll is `timeout` (no byte within 100 ms), `nak`, `checksum_failed`
(the chip answered that our frame's checksum failed), `bad_reply` (anything
else: truncated, wrong length, wrong checksum, garbage) or `not_applied` (the
chip acknowledged a write of N and the configuration read right after shows
another N); its request is frame A, frame B, or the restart guard's
configuration read or write. A run of failed polls
still open at the end of the run is in the summary only.

### `summary` (last line)

`device`, `end_reason` (`seconds`, `signal`, `eof`, `port_lost`, `error`: an
exception stopped the run, best effort), `polls` (`total`, `valid`, `failed` by
reason, `frame_b_failed`: among the failed, those where frame A answered and
frame B did not), `results` (`changed`, `unchanged`, `baselines`, `segments`),
`values` (`emitted`, `flagged` by flag), `rows` (measurement lines written),
`events` (by kind), `queue` (`dropped_readings`), `silences`, `timing`
(`shifted_segments`, `shifted_ns`). The objects by reason, by flag and by kind
list only what occurred, keys sorted: `{}` when nothing did.

Accounting invariants at the end of a run: `polls.total = polls.valid +
sum(polls.failed)`; `values.emitted = (results.changed + results.unchanged) x
number of series`; without `-s`, `rows = values.emitted`.

## `-s N`

Epoch time grid: bucket k holds the values with `t` in [k/N, (k+1)/N) s and its
row has `t` = the bucket start (k/N s, rounded up to the ns, printed truncated
to the us). N is 1..50, and it also sets the chip's accumulation interval: the
longest whose results still cover N rows per second (`docs/configuration.md`),
so a bucket holds one result or a few; at the top of each interval's range a
bucket can miss its result (no row: 0 to 0.6 % of them on the bench). Voltage and current use the
quadratic mean, the other quantities the arithmetic mean; `n` is the number of
values averaged, `flags` the union. A series without a value in a bucket has no
row there. A segment break closes the bucket, so a bucket never mixes segments
(the rest of it gets a second row with the same `t`). When the run starts
inside the first bucket, that bucket's rows carry a `t` earlier than the `run`
record's, by less than 1/N s ("Ordering"); every later bucket starts after it.

## Capture

`mcp39f capture` writes one JSON object per transaction, in the order they
happened: first the probe's configuration read (the chip's N), then, when the
run start wrote N, that write and the configuration read after it, then every
request of its polls (frames A and B, the restart guard's configuration reads
and writes). The ID probe and the probe's frame A are not logged.

```json
{"addr":2,"count":32,"t_send":14546725525370,"t_done":14546730138536,"reply":"0623f000..9c"}
{"addr":168,"count":2,"write":"0000","t_send":14546735525370,"t_done":14546737338536,"reply":"06"}
```

`addr` and `count` are the request's address and length, `write` (a write
only) its data bytes in hexadecimal, LSB first, `t_send` and `t_done` the host
monotonic stamps (ns) before the request was written and when the read of the
reply returned, `reply` the raw bytes received, in hexadecimal (empty when
nothing came). Other keys are ignored; a `write` that is not hexadecimal makes
the line invalid. `mcp39f replay` takes N from the lines before the first
frame A (the last configuration read; a write there is the run start's); a
capture without them, made before ADR 0024, is N=4 and replays with the
requests of its time; an N outside 0..4 there is refused (exit 2, the error
naming the file). It runs the same detection on the lines as a live run;
a request the detection makes (frame B, the configuration read, the write)
that the file lacks counts as one that timed out at the return of the line
before it and was never sent (a missing write starts no settle). A write line
before any configuration read is ignored.
