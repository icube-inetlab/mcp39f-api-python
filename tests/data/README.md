# Test data

Read-only fixtures of the default tier. Never regenerate or edit them to make a
test pass: a mismatch is a suspected bug.

## Provenance

`poll-short5s.jsonl`, `poll-p20ms-60s.jsonl` and `dump.json` are byte-exact
copies of the P1 characterization logs (local, not published), copied
2026-11-16. They were recorded on the development bench, an x86_64 dev PC, on
2026-11-16, before any driver code existed: an ADM00706 demo board
(MCP39F511N, ID 0x03, system version 0xFB20) behind its MCP2221 USB bridge,
50 Hz mains, both outlets loaded by a monitor. The recording tool, a one-off
characterization tool (not published), sends only the lone ID probe and
`A5 08 41 hh ll 4E nn cs` read frames, at 115200 baud, through an exclusive
port (flock + TIOCEXCL).

| File | sha256 | Content |
|---|---|---|
| `poll-short5s.jsonl` | `1ad9b8ee62a999077cee6faae579f723db3e154b96e38e2f10bf5bd6efbd51e4` | stage `poll`, 5 s, frame A every 20 ms, frame B right after each frame A whose bytes after the status and version words changed from the previous frame A: 267 lines (251 frame A, 16 frame B), every reply valid |
| `poll-p20ms-60s.jsonl` | `ee9d85ca599e86b6c2f49f1c3802119b66a81d98d59b751045044a0d8e56a776` | the same, 60 s: 3188 lines (3001 frame A, 187 frame B), every reply valid |
| `dump.json` | `e848826cccac13602b97b4265daaf6b9755c5b75029da7fb1eb0b381e27696fa` | stage `dump`: the bytes of 0x002E..0x00FF, one key per address (`"0x00a0": 0`); the shape `tools/fake_meter.py --image` reads |
| `poll-n0-p10ms-15s.jsonl` | `b1e50d9eb285b48ed0332ece0f82de8c8e4ee13853193d21f48ea062eac312fe` | N=0 (section "N=0" below): a configuration read showing N=0, then 15 s of frame A every 10 ms with frame B after each change: 2251 lines (1 configuration read, 1500 frame A, 750 frame B), every reply valid |

The poll lines are JSON objects with `addr`, `count`, `t_send`, `t_first`,
`t_done` (host monotonic ns), `status`, `reply` (hex) and `frame`. The driver's
capture format has `addr`, `count`, `t_send`, `t_done` and `reply`; `t_first`,
`status` and `frame` are the keys a capture reader must ignore
(docs/output-formats.md, "Capture").

### N=0 (ADR 0024)

`poll-n0-p10ms-15s.jsonl` comes from the P1 characterization of ADR 0024
(local logs, not published), recorded on 2026-11-18 on the same bench by a
one-off characterization tool, not published (raw pyserial at 115200 baud, an
exclusive port, its own allowlist: the lone ID probe, the driver's reads and
the five writes of N), cut on 2026-11-19 by a scratch script that keeps whole
lines, each a byte-exact copy of a log line:

- line 1: the configuration read that followed the write of N=0 in
  `s2-w1-n0.jsonl` (its last `C` record, the write's read-back): N 0, system
  configuration 0x1B000000, event configuration 0x10000000. No write came
  between it and the window (session S2: `s2-w1-n0`, `s2-n0-p5`, then
  `s2-n0-p10`; the next write, 0 -> 1, after `s2-n0-p10-sandwich`), so it is
  the capture's head: `replay` takes N=0 from it;
- then the first 1500 frame A polls of `s2-n0-p10.jsonl` (stage `poll`, N=0,
  frame A every 10 ms, frame B right after each frame A whose bytes after the
  status and version words changed), each with its frame B line: 15.0 s. The
  log's `start`, `window`, `window_end` and `end` records are dropped.

Its lines carry `k` (`A`, `B`, `C`), `addr`, `count`, `t_send`, `t_first`,
`t_done`, `status` and `reply`; `k`, `t_first` and `status` are keys a capture
reader must ignore.

## What the tests rely on

Counted by an independent script (not the driver), with the datasheet's frame
rules: a frame A reply is valid when it is `06 23`, 32 bytes, and its checksum;
a result is a frame A whose bytes after the status and version words differ
from the previous valid frame A; the first frame A is the baseline.

- `poll-short5s.jsonl`: 16 results; the status word 0x00F0 and the version
  0xFB20 in every frame A; line frequency 49.896 to 49.963 Hz.
- `poll-p20ms-60s.jsonl`: 187 results, each followed by its frame B; gaps
  between results 160 to 334 ms (none reaches an `UNCHANGED` deadline of one
  result period plus two polls); the last result 300 ms before the last frame
  A; frame A stamps at most 25.7 ms apart; status 0x00F0 and version 0xFB20
  throughout; first frame A `t_done` 14459784660038.
- `poll-n0-p10ms-15s.jsonl`: 750 results (lines 4 to 2250), each followed by
  its frame B; the status word 0x00F0 and the version 0xFB20 in every frame A;
  line frequency 49.948 to 50.007 Hz; first frame A `t_done` 194244984722329;
  results 12.5 to 29.3 ms apart (none reaches an `UNCHANGED` deadline at N=0,
  one period plus two 10 ms polls, about 40 ms); ADR 0024's corrected span of
  two consecutive frame A reads, `t_done(j) - t_send(i) - 3.73 ms`, at most
  19.965 ms (lines 1275 and 1276; the next largest 17.9 ms): 50 us under the
  period of that frame A's 49.963 Hz and under 20.000 ms and 19.997 ms (50.007
  Hz), so no result is lost; the result of line 1276 is the frame B straddle
  of P1 (S off V x I by 34 and 15 LSB); one frame A reply over 8 ms (9.9 ms).
  Replayed with `--start` on a whole second and `-s 50`, the results fall in
  715 buckets of 20 ms, 35 of them holding two, with 34 empty buckets between
  the first and the last.
- `dump.json`: apparent power divisors 3 and 3 (0x009C, 0x009E); system
  configuration 0x1B000000, event configuration 0x10000000, N 4 (0x00A0 to
  0x00A9); calibration voltage 2200, line frequency 50000, range 1 0x00130C12,
  channel 1 targets 50000 / 110000 / 95263, range 2 0x00130C00, channel 2
  targets 50000 / 110000 / 95263 (0x00AA to 0x00CD): the values of
  docs/hardware-testing.md, M1.
