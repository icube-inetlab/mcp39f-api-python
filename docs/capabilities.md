# Capabilities

What the driver measures, at what rate, with what timing, and what it does not
do. Bench figures are from the ADM00706 demo board on 50 Hz mains
(`docs/hardware-testing.md`).

## Hardware

- Microchip MCP39F511N: dual-channel single-phase power monitor. One voltage
  input shared by two current channels. On the ADM00706 each of the two outlets
  has a 2 mohm shunt.
- Datasheet accuracy, typical, over a 4000:1 current range, for one result of
  16 line cycles without averaging: active and reactive power 0.5 %; apparent
  power, RMS current, RMS voltage, power factor and line frequency 1 %.
- Supported: the MCP39F511N (ID byte 0x03). The single-channel MCP39F511 and
  MCP39F511A are refused.

## Quantities

Per result: RMS voltage (V) and line frequency (Hz) for the device; RMS current
(A), active power (W, signed), reactive power (var, signed), apparent power (VA)
and power factor per channel. All are the chip's own computations: the driver
derives nothing. No energy.

## Rates

- One result every 2^N line cycles, N set by the run's `-s`
  (`docs/configuration.md`): N=0 without `-s` and at `-s` 26..50, one result
  per cycle (20 ms at 50 Hz, about 50 per second per series: 2998 to 3000 in
  60 s on the bench); N=4 at `-s` 1..3, 16 cycles (320 ms, 3.12 per second:
  1874 results in 600 s, 5624 in 30 minutes through monitoring); none missed.
- Poll: frame A every 10 ms at N=0, every 20 ms at N=1..4; frame B once per
  result. At N=4, 30001 polls in 10 minutes and 90001 in 30 minutes through
  monitoring, all answered. Round trip of frame A: 4.5 ms median; at most 11 ms
  at N=4, 15.2 ms at N=0.
- Host load through monitoring at N=4 (30 minutes, Intel Core i7-1370P): its
  reader 3.9 % of one core, its collector 0.8 %.
- A full run writes 12 rows per result (2 device series, 5 per channel): about
  600 rows per second at N=0, 37 at N=4.
- `-s N`, N in 1..50: averaged rows on an epoch grid; at the top of each N's
  range a bucket can miss its result (no row: 0 to 0.6 % of them on the bench).

## Timestamps

- Host clock, never PPS/PTP. Precision of a time: the result appeared in the
  registers at most one poll period (10 ms at N=0, 20 ms at N=1..4) plus the
  reply time (4.5 ms median; at most 15.2 ms at N=0, 12.3 ms at N=1..4 on the
  bench) before `t`.
- At N=0, consecutive results are 11 to 29 ms apart (median 20.0 ms).
- At N=4, gaps between consecutive results: 320 ms (one result every 16 polls), and
  about 334 ms or 306 ms a few times in 10 minutes. A read that reaches the
  chip while it computes a result is answered about 5.5 ms late and already
  holds the new result; as the result's phase drifts against the poll grid,
  the detection then moves to the next poll (320 + 20 - 5.5 ms) while the line
  is below 50 Hz, to the previous one (320 - 20 + 5.5 ms) while it is above.
  All stay within the precision above. An `UNCHANGED` row comes 360 to 380 ms
  after the result before it.
- Latency to a consumer through monitoring's service (30 minutes): median
  3.6 ms, p99 5.1 ms, at most 20 ms after `t`.
- The delay inside the chip, from the end of the 16 cycles to the registers, is
  not known and is not corrected.
- Accuracy of the epoch time itself is the host clock's (NTP or PTP on the
  host).

## Accuracy against another meter

Not established. Against an Adecwatts MV2 on the same two loads, 5 minutes at
the same time (M4): voltage 1.71 % lower, current 4.28 and 4.09 %
higher, active power 1.87 and 1.75 % lower than the mean of the MV2's four
modules (which agree within 0.17 %). Voltage and current differ by more than
the sum of the two meters' percentage terms (1.5 % and 2 %); active power is
within it (2.1 %). An earlier 60 s window (P1) gave the same signs and sizes.
The current difference is common to both channels; the loads are switch-mode
supplies (power factor about 0.47), a hard case for both meters. Which meter
is off is not known: a reference load or meter would settle it.

## Accuracy per N

Specified by Microchip at N=4 only. On the bench (against the MV2
at the same time, ADR 0024 of the monitoring project, section 4), each N's
current and active power moved by at most 0.25 % and 0.17 % from N=4's, within
the spread of the N=4 windows themselves; the voltage within 0.01 %. No sign,
power factor or apparent power anomaly at any N.

## Mains loss and return

Measured in M10 (`docs/hardware-testing.md`):

- At a cut, the chip sets `VSAG`, then `AC_STATUS`, and gives zero results for
  about 1.5 s on its supply's reserve before it stops answering
  (`device_silent`).
- When the mains return, `device_restored` starts a new segment. During its
  start-up the chip then left two gaps of about one result period unanswered
  (two more silences and segments); its first results were zeros
  (`UNCHANGED`), then 240.4 V, and the line frequency read 50.2 to 50.4 Hz,
  within 0.06 Hz of 50 Hz after 2.6 s. No flag of their own marks these rows;
  at N=0 a result of about 400 V came after `AC_STATUS` had cleared (M15).

## Limitations

- It writes one register only, N (`docs/protocol.md`, "Write policy"): it
  cannot calibrate the board, turn the energy counters on or clear a latched
  flag.
- A result identical to the previous one cannot be seen; `UNCHANGED` rows stand
  for it (`docs/output-formats.md`).
- At most one result is lost at the start of each segment (the baseline), and
  after a write of N the results of its settle (about 340 ms from N=4 to 0).
- Active power near zero is signed: a monitor switched off, about 0.15 W by
  the MV2, read -0.15 W (M5).
- One meter per process, one process per port.
- The chip has no serial number: two boards are told apart by their port path
  and the name the configuration gives them.

## Refused or not validated

| Case | What happens |
|---|---|
| 60 Hz mains | `mains_hz = 60` refused by the configuration |
| A chip N outside 0..4 (another tool's) | the run does not start, `check` exits 1 (`UnvalidatedError`) |
| N above 4 | never set: `-s` picks 0..4 |
| MCP39F511, MCP39F511A | the run does not start (`UnsupportedModelError`) |
| Energy counters | not read |
| An external UART in place of the USB bridge (the board's JP3) | never tried |
| Another baud rate | never tried; the chip's default 115200 is the only one used |
