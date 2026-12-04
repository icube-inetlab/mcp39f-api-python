"""``mcp39f`` command line (docs/architecture.md, "CLI").

Exit codes: 0 ok; 1 runtime failure (port, device, model, lost port, units
mismatch); 2 usage or configuration error.
"""

import argparse
import logging
import math
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import BinaryIO

from . import __version__
from .averaging import ROWS_PER_S_MAX, check_rows_per_s
from .config import load_config
from .config.model import Device
from .device.models import accumulation_n_for
from .device.polling import Detector, Kind, Poller, read_head, replay
from .device.scaling import scale
from .errors import ConfigError, Mcp39fError, PortError, ProbeError, UnvalidatedError, UsageError
from .measure import FORMATS, Selection, parse_channel_ids, select
from .output.rich import format_value, meter_body
from .pipeline import Pipeline
from .probe import probe, read_calibration, read_outputs, set_accumulation_n, units_mismatches
from .protocol.constants import ACCUMULATION_N_VALUES
from .reader import ThreadedReader
from .transport import ReplayLog, SerialPort, Transaction, log_line

log = logging.getLogger("mcp39f")
GET_TIMEOUT_S = 0.1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.DEBUG if args.verbose else logging.INFO,
        format="mcp39f: %(levelname)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        return int(args.func(args))
    except (ConfigError, UsageError) as exc:
        print(f"mcp39f: error: {exc}", file=sys.stderr)
        return 2
    except Mcp39fError as exc:
        print(f"mcp39f: error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp39f", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"mcp39f {__version__}")
    parser.add_argument("-q", "--quiet", action="store_true", help="warnings and errors only")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(required=True, metavar="COMMAND")

    def command(
        name: str, func: Callable[[argparse.Namespace], int], text: str
    ) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(func=func)
        if name != "replay":
            p.add_argument("--config", required=True, type=Path, help="TOML configuration")
        p.add_argument("--device", metavar="NAME", help="name of the device to use")
        return p

    command("check", _check, "identify the chip and show its configuration and one result")
    p = command("read", _read, "acquire from the port")
    _output_options(p)
    p.add_argument("--seconds", type=_seconds, help="stop after this many seconds")
    p = command("replay", _replay, "decode a capture")
    p.add_argument("capture", type=Path, help="capture file (transaction log)")
    p.add_argument("--config", required=True, type=Path, help="TOML configuration")
    _output_options(p)
    p.add_argument("--start", type=_epoch, default=Decimal(0), help="epoch time of the start")
    p = command("capture", _capture, "record the transactions of a run")
    p.add_argument("--seconds", type=_seconds, required=True, help="duration")
    p.add_argument("-o", "--output", type=Path, required=True, help="capture file to create")
    p.add_argument(
        "-s",
        "--rows-per-s",
        type=int,
        metavar="N",
        help=f"the rows per second the run is for, N in 1..{ROWS_PER_S_MAX}: it sets the "
        "chip's accumulation interval as read does",
    )
    command("channels", _channels, "list the declared channels")
    return parser


def _output_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--format", choices=FORMATS, default="rich", help="output format")
    p.add_argument("--channels", metavar="IDS", help="channels to emit, e.g. m0.ch1,m0.ch2")
    p.add_argument(
        "-s",
        "--rows-per-s",
        type=int,
        metavar="N",
        help=f"average on a 1/N s epoch grid, N in 1..{ROWS_PER_S_MAX}; it also sets the "
        "chip's accumulation interval (docs/configuration.md)",
    )
    p.add_argument("-o", "--output", type=Path, help="file to create (default: stdout)")


def _seconds(text: str) -> float:
    """A duration: a positive, finite number of seconds."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError(f"not a positive, finite number of seconds: {text!r}")
    return value


def _epoch(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"not a non-negative epoch time: {text!r}")
    return value


def _device(args: argparse.Namespace) -> Device:
    return load_config(args.config).device(args.device)


def _selection(args: argparse.Namespace, device: Device) -> Selection:
    ids = parse_channel_ids(args.channels) if args.channels is not None else None
    if args.rows_per_s is not None:
        check_rows_per_s(args.rows_per_s)
    return select(device, args.format, ids)


def _check_output(path: Path | None) -> None:
    """Refuse an existing output file before touching the port."""
    if path is not None and path.exists():
        raise UsageError(f"{path} exists: give a new file")


def _open_output(path: Path | None) -> BinaryIO:
    """Create the output once the run can start: a failed open leaves no file."""
    if path is None:
        return sys.stdout.buffer
    try:
        return path.open("xb")
    except FileExistsError:
        raise UsageError(f"{path} exists: give a new file") from None
    except OSError as exc:
        raise UsageError(f"{path}: cannot create: {exc}") from exc


def _close(out: BinaryIO) -> None:
    if out is not sys.stdout.buffer:
        out.close()


def _write(out: BinaryIO, lines: Iterable[str]) -> None:
    text = "".join(f"{line}\n" for line in lines)
    if text:
        out.write(text.encode("utf-8"))
        out.flush()


def _stop_on_signals() -> threading.Event:
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    return stop


def _channels(args: argparse.Namespace) -> int:
    device = _device(args)
    print(f"# device {device.name} {device.model} port {device.port}")
    for channel in device.channels:
        state = "enabled" if channel.enabled else "disabled"
        extra = "".join(
            [
                f"\tgroup={channel.group}" if channel.group else "",
                f"\ttags={','.join(channel.tags)}" if channel.tags else "",
            ]
        )
        print(f"{channel.id}\t{state}\t{channel.name}{extra}")
    return 0


def _check(args: argparse.Namespace) -> int:
    device = _device(args)
    with SerialPort(device.port) as port:
        meter = probe(port)
        calibration = read_calibration(port)
        outputs = read_outputs(port)
    body = meter_body(meter)
    validated = meter.accumulation_n in ACCUMULATION_N_VALUES
    cycles = (
        f"a result every {2**meter.accumulation_n} line cycles"
        if validated
        else "not validated: a run refuses to start"
    )
    print(
        f"port {device.port}: {meter.model} (ID {meter.id_byte:#04x}), version "
        f"{body['version']}, accumulation N {meter.accumulation_n} ({cycles})"
    )
    print(
        f"system configuration {body['system_configuration']}, event configuration "
        f"{body['event_configuration']}, status {body['status']} "
        f"(flags: {', '.join(body['status_flags']) or 'none'})"
    )
    print(
        f"calibration targets (register units): voltage {calibration.voltage}, "
        f"line frequency {calibration.line_frequency}"
    )
    for k in range(len(calibration.current)):
        print(
            f"  channel {k + 1}: current {calibration.current[k]}, active power "
            f"{calibration.active_power[k]}, reactive power {calibration.reactive_power[k]}, "
            f"range {calibration.range[k]:#010x}, apparent power divisor "
            f"{calibration.apparent_power_divisor[k]}"
        )
    scaled = scale(outputs, device.resolution)
    print(f"now: {format_value(scaled.voltage)} V, {format_value(scaled.frequency)} Hz")
    for k in range(len(scaled.current)):
        print(
            f"  channel {k + 1}: {format_value(scaled.current[k])} A, "
            f"{format_value(scaled.power[k])} W, {format_value(scaled.reactive_power[k])} var, "
            f"{format_value(scaled.apparent_power[k])} VA, power factor "
            f"{format_value(scaled.power_factor[k])}"
        )
    problems = units_mismatches(calibration, device.resolution)
    for problem in problems:
        print(f"units: {problem}")
    if problems:
        raise ProbeError(
            f"the resolution in {args.config} contradicts the chip's configuration: "
            "see docs/configuration.md"
        )
    if not validated:
        raise UnvalidatedError(
            f"{device.port}: the chip's accumulation interval parameter is "
            f"{meter.accumulation_n}: not {ACCUMULATION_N_VALUES.start}.."
            f"{ACCUMULATION_N_VALUES.stop - 1} (cut the board's mains to reload the value "
            "of its flash)"
        )
    print("check: ok")
    return 0


def _read(args: argparse.Namespace) -> int:
    device = _device(args)
    selection = _selection(args, device)
    _check_output(args.output)
    accumulation_n = accumulation_n_for(args.rows_per_s)
    with SerialPort(device.port) as port:
        meter = set_accumulation_n(port, probe(port), accumulation_n)
        out = _open_output(args.output)
        try:
            pipeline = Pipeline(selection, args.rows_per_s, meter=meter)
            detector = Detector(meter.accumulation_n, device.mains_hz, write=meter.write)
            reader = ThreadedReader(Poller(port, detector))
            with _error_summary(out, pipeline):
                reason = _read_reader(pipeline, reader, args.seconds, out)
                _write(out, pipeline.finish(reason))
        finally:
            _close(out)
    if reason == "port_lost":
        print(f"mcp39f: error: {reader.error}", file=sys.stderr)
        return 1
    return 0


@contextmanager
def _error_summary(out: BinaryIO, pipeline: Pipeline) -> Iterator[None]:
    """On an exception, end the output with the ``error`` summary, then re-raise.

    Best effort: if the pipeline cannot give its last lines, or they cannot be
    written (a broken pipe), the original exception still propagates.
    """
    try:
        yield
    except BaseException:
        try:
            _write(out, pipeline.finish("error"))
        except Exception:
            log.debug("the error summary could not be written", exc_info=True)
        raise


def _read_reader(
    pipeline: Pipeline, reader: ThreadedReader, seconds: float | None, out: BinaryIO
) -> str:
    """Feed the reader's readings until a signal, the deadline or a lost port; the end reason.

    The reader is stopped however the loop ends, then what it still held is fed,
    then the drops it counted after the last reading taken are noted: no reading
    was polled after them, so they reach the summary only.
    """
    stop = _stop_on_signals()
    deadline = None if seconds is None else time.monotonic() + seconds
    reader.start()
    try:
        reason = _read_loop(pipeline, reader, stop, deadline, out)
    finally:
        reader.stop()
    for reading in reader.drain():
        _write(out, pipeline.feed(reading))
    dropped = reader.take_dropped()
    if dropped:
        pipeline.note_dropped(dropped)
    return reason


def _read_loop(
    pipeline: Pipeline,
    reader: ThreadedReader,
    stop: threading.Event,
    deadline: float | None,
    out: BinaryIO,
) -> str:
    while True:
        if stop.is_set():
            return "signal"
        if deadline is not None and time.monotonic() >= deadline:
            return "seconds"
        reading = reader.get(GET_TIMEOUT_S)
        if reading is None:
            if reader.error is not None and not reader.alive:
                if isinstance(reader.error, PortError):
                    return "port_lost"
                raise reader.error
            continue
        dropped = reader.take_dropped()
        if dropped:
            pipeline.note_dropped(dropped)
        _write(out, pipeline.feed(reading))


def _replay(args: argparse.Namespace) -> int:
    device = _device(args)
    selection = _selection(args, device)
    source = ReplayLog(args.capture)
    out = _open_output(args.output)
    try:
        pipeline = Pipeline(selection, args.rows_per_s, replay_start_ns=int(args.start * 10**9))
        with _error_summary(out, pipeline):
            head, transactions = read_head(source.transactions(), str(source.path))
            for reading in replay(transactions, head.detector(device.mains_hz)):
                _write(out, pipeline.feed(reading))
            _write(out, pipeline.finish("eof"))
    finally:
        _close(out)
    return 0


def _capture(args: argparse.Namespace) -> int:
    device = _device(args)
    if args.rows_per_s is not None:
        check_rows_per_s(args.rows_per_s)
    _check_output(args.output)
    accumulation_n = accumulation_n_for(args.rows_per_s)
    kinds: Counter[Kind] = Counter()
    status = 0
    stop = _stop_on_signals()
    with SerialPort(device.port) as port:
        head: list[Transaction] = []
        meter = probe(port, log=head.append)
        meter = set_accumulation_n(port, meter, accumulation_n, log=head.append)
        with _open_output(args.output) as out:

            def record(tx: Transaction) -> None:
                out.write(f"{log_line(tx)}\n".encode())

            for tx in head:  # the probe's configuration read, the write and its read-back
                record(tx)
            detector = Detector(meter.accumulation_n, device.mains_hz, write=meter.write)
            poller = Poller(port, detector, log=record)
            deadline = time.monotonic() + args.seconds
            while not stop.is_set() and time.monotonic() < deadline:
                try:
                    kinds[poller.poll().kind] += 1
                except PortError as exc:
                    print(f"mcp39f: error: {exc}", file=sys.stderr)
                    status = 1
                    break
    log.info(
        "captured %d polls (%d results, %d failed) to %s",
        sum(kinds.values()),
        kinds[Kind.RESULT] + kinds[Kind.UNCHANGED],
        kinds[Kind.FAULT],
        args.output,
    )
    return status
