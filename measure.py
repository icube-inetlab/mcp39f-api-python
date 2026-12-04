"""Records the pipeline emits (measurements, events) and the channel selection.

A series is one quantity of the device (voltage, frequency) or of one channel
(current, the three powers, power factor). Output order within a result: voltage,
frequency, then the selected channels in configuration order, each with its
quantities in the order of :data:`CHANNEL_QUANTITIES`.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from .config.model import MODULE_ID, Channel, Device
from .errors import UsageError

Format = Literal["legacy", "rich"]
FORMATS: tuple[Format, ...] = ("legacy", "rich")

DEVICE_QUANTITIES: tuple[str, ...] = ("voltage", "frequency")
CHANNEL_QUANTITIES: tuple[str, ...] = (
    "current",
    "power",
    "reactive_power",
    "apparent_power",
    "power_factor",
)
LEGACY_QUANTITY = "current"
UNITS: dict[str, str] = {
    "voltage": "V",
    "frequency": "Hz",
    "current": "A",
    "power": "W",
    "reactive_power": "var",
    "apparent_power": "VA",
    "power_factor": "",
}
# Names of the device's own series, as a channel's name for its series.
DEVICE_SERIES_NAMES: dict[str, str] = {"voltage": "U1", "frequency": "f"}
# RMS quantities: `-s` takes their quadratic mean, the arithmetic mean of the others.
RMS_QUANTITIES = frozenset({"voltage", "current"})
PHASE = 1  # the meter is single-phase

FLAG_UNCHANGED = "UNCHANGED"  # the registers read again: no new result was seen

_CHANNEL_ID = re.compile(r"m(\d+)\.ch(\d+)")


@dataclass(frozen=True, slots=True)
class Series:
    order: int  # position in the output order of a result
    id: str  # "bench/m0.ch2/current", "bench/m0.u1/voltage"
    quantity: str
    channel: Channel | None  # None for the device's voltage and frequency
    name: str

    @property
    def unit(self) -> str:
        return UNITS[self.quantity]

    @property
    def channel_id(self) -> str | None:
        return None if self.channel is None else self.channel.id


@dataclass(frozen=True, slots=True)
class Selection:
    device: Device
    fmt: Format
    channels: tuple[Channel, ...]  # configuration order
    series: tuple[Series, ...]  # output order


@dataclass(frozen=True, slots=True)
class Measurement:
    t_ns: int
    seq: int
    segment: int
    series: Series
    value: float
    n: int  # values averaged (1 without -s)
    flags: tuple[str, ...]


class EventKind(StrEnum):
    POLLS_FAILED = "polls_failed"
    DEVICE_SILENT = "device_silent"
    DEVICE_RESTORED = "device_restored"
    POLLING_STALLED = "polling_stalled"
    STATUS_CHANGED = "status_changed"
    QUEUE_OVERFLOW = "queue_overflow"
    ACCUMULATION_N_SET = "accumulation_n_set"


@dataclass(frozen=True, slots=True)
class EventSpec:
    """What happened; the pipeline gives it a time and a segment."""

    kind: EventKind
    detail: str
    fields: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class Event:
    t_ns: int
    segment: int
    spec: EventSpec


def parse_channel_ids(text: str) -> list[str]:
    """``"m0.ch1, m0.ch2"`` -> ``["m0.ch1", "m0.ch2"]``; UsageError on a bad item."""
    ids = [item.strip() for item in text.split(",")]
    for item in ids:
        if not _CHANNEL_ID.fullmatch(item):
            raise UsageError(
                f"bad channel id {item!r}: expected m{MODULE_ID}.ch<index>, e.g. m{MODULE_ID}.ch2"
            )
    return ids


def select(device: Device, fmt: Format, ids: Sequence[str] | None = None) -> Selection:
    """The channels and series a run emits (docs/configuration.md, "Selection")."""
    if ids is None:
        chosen = tuple(c for c in device.channels if c.enabled)
        if fmt == "legacy" and len(chosen) != 1:
            raise UsageError(
                f"the config enables {len(chosen)} channels and legacy carries exactly one: "
                f"choose it with --channels m{MODULE_ID}.ch<index>"
            )
        if not chosen:
            raise UsageError("the config enables no channel: enable one or pass --channels")
    else:
        chosen = _chosen(device, ids)
        if fmt == "legacy" and len(chosen) != 1:
            raise UsageError(f"legacy carries exactly one channel, {len(chosen)} given")
    return Selection(device, fmt, chosen, _series(device, fmt, chosen))


def _chosen(device: Device, ids: Sequence[str]) -> tuple[Channel, ...]:
    if not ids:
        raise UsageError("no channel given")
    wanted: set[str] = set()
    for ident in ids:
        if not _CHANNEL_ID.fullmatch(ident):
            raise UsageError(f"bad channel id {ident!r}: expected m{MODULE_ID}.ch<index>")
        if ident in wanted:
            raise UsageError(f"channel {ident} given twice")
        channel = device.channel(ident)
        if channel is None:
            known = ", ".join(c.id for c in device.channels)
            raise UsageError(f"channel {ident} is not declared for {device.name} ({known})")
        if not channel.enabled:
            raise UsageError(f"channel {ident} is disabled in the config")
        wanted.add(ident)
    return tuple(c for c in device.channels if c.id in wanted)


def _series(device: Device, fmt: Format, channels: tuple[Channel, ...]) -> tuple[Series, ...]:
    out: list[Series] = []
    if fmt == "rich":
        for quantity in DEVICE_QUANTITIES:
            out.append(
                Series(
                    order=len(out),
                    id=f"{device.name}/m{MODULE_ID}.u{PHASE}/{quantity}",
                    quantity=quantity,
                    channel=None,
                    name=DEVICE_SERIES_NAMES[quantity],
                )
            )
    quantities = CHANNEL_QUANTITIES if fmt == "rich" else (LEGACY_QUANTITY,)
    for channel in channels:
        for quantity in quantities:
            out.append(
                Series(
                    order=len(out),
                    id=f"{device.name}/{channel.id}/{quantity}",
                    quantity=quantity,
                    channel=channel,
                    name=channel.name,
                )
            )
    return tuple(out)
