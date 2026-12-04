"""Rich format v1: one self-describing JSON object per line (docs/output-formats.md).

Records: ``run`` (first line), ``measurement``, ``event``, ``summary`` (last
line). ``t`` is always the first key, then ``v`` (the schema version) and
``record``. The keys, their order and their types are those of the Adecwatts
driver's schema v1, so one parser reads both. The constant part of each series'
measurement line is built once; values use ``%.10g`` (a 32-bit register has up
to 10 digits) and always read as JSON floats.
"""

import json
from typing import Any

from ..config.model import MODULE_ID
from ..device.models import Meter
from ..measure import PHASE, Event, Measurement, Selection, Series
from ..protocol.registers import bit_names, flag_bits
from .legacy import format_time

SCHEMA_VERSION = 1
DRIVER = "mcp39f"
TIMESTAMP_METHOD = "host-monotonic-first-read"
BLOCK = 0  # the meter is one module: the only block


def _s(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def format_value(value: float) -> str:
    """``%.10g`` that always reads as a float: 230 -> ``230.0``, 1e-05 stays."""
    text = f"{value:.10g}"
    return text if any(c in text for c in ".en") else f"{text}.0"


def _head(t_ns: int, record: str) -> str:
    return f'{{"t":{format_time(t_ns)},"v":{SCHEMA_VERSION},"record":"{record}"'


def meter_body(meter: Meter) -> dict[str, Any]:
    """The chip as the run found it: the ``meter`` object of the run record."""
    return {
        "model": meter.model,
        "id": meter.id_byte,
        "version": f"{meter.version:#06x}",
        "accumulation_n": meter.accumulation_n,
        "system_configuration": f"{meter.system_configuration:#010x}",
        "event_configuration": f"{meter.event_configuration:#010x}",
        "status": f"{meter.status:#06x}",
        "status_flags": bit_names(flag_bits(meter.status)),
    }


class RichFormatter:
    def __init__(
        self,
        selection: Selection,
        driver_version: str,
        rows_per_s: int | None,
        meter: Meter | None,
    ) -> None:
        self._sel = selection
        self._version = driver_version
        self._rows_per_s = rows_per_s
        self._meter = meter
        self._device = _s(selection.device.name)
        self._parts = {s.id: self._series_part(s) for s in selection.series}

    def _series_part(self, s: Series) -> str:
        channel = "null" if s.channel is None else str(s.channel.index)
        return (
            f'"series":{_s(s.id)},"device":{self._device},"module":{MODULE_ID},'
            f'"kind":{_s(self._sel.device.model)},"module_sn":{self._device},'
            f'"channel":{channel},"name":{_s(s.name)},"phase":{PHASE},'
            f'"quantity":"{s.quantity}","unit":"{s.unit}"'
        )

    def measurement(self, m: Measurement) -> str:
        flags = ",".join(f'"{f}"' for f in m.flags)
        return (
            f"{_head(m.t_ns, 'measurement')},{self._parts[m.series.id]},"
            f'"value":{format_value(m.value)},"n":{m.n},"seq":{m.seq},'
            f'"segment":{m.segment},"flags":[{flags}]}}'
        )

    def event(self, e: Event) -> str:
        fields = "".join(f",{_s(k)}:{json.dumps(v, ensure_ascii=False)}" for k, v in e.spec.fields)
        return (
            f'{_head(e.t_ns, "event")},"event":"{e.spec.kind}","device":{self._device},'
            f'"segment":{e.segment}{fields},"detail":{_s(e.spec.detail)}}}'
        )

    def run(self, t_ns: int) -> str:
        device = self._sel.device
        resolution = device.resolution
        body: dict[str, Any] = {
            "driver": DRIVER,
            "driver_version": self._version,
            "format": "rich",
            "device": device.name,
            "device_sn": device.name,  # the chip has no serial number: the name identifies it
            "mains_hz": device.mains_hz,
            "rows_per_s": self._rows_per_s,
            "timestamp": {"method": TIMESTAMP_METHOD, "clock": "host", "pps_ptp": False},
            "modules": [
                {
                    "module": MODULE_ID,
                    "kind": device.model,
                    "module_sn": device.name,
                    "block": BLOCK,
                }
            ],
            "channels": [
                {
                    "channel_id": channel.id,
                    "module": MODULE_ID,
                    "channel": channel.index,
                    "name": channel.name,
                    "phase": PHASE,
                    "group": channel.group,
                    "tags": list(channel.tags),
                }
                for channel in self._sel.channels
            ],
            "series": [
                {
                    "series": s.id,
                    "quantity": s.quantity,
                    "unit": s.unit,
                    "channel_id": s.channel_id,
                    "phase": PHASE,
                }
                for s in self._sel.series
            ],
            "resolution": {
                "voltage_v": resolution.voltage_v,
                "current_a": resolution.current_a,
                "power_w": resolution.power_w,
            },
            "meter": None if self._meter is None else meter_body(self._meter),
        }
        return self._line(t_ns, "run", body)

    def summary(self, t_ns: int, body: dict[str, Any]) -> str:
        return self._line(t_ns, "summary", {"device": self._sel.device.name, **body})

    def _line(self, t_ns: int, record: str, body: dict[str, Any]) -> str:
        rest = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        return f"{_head(t_ns, record)},{rest[1:]}"
