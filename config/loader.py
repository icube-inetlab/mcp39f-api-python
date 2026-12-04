"""TOML -> Config, validated; every error names its location (docs/configuration.md).

Example message: ``bench.toml: device[0].channels[1].index: 3 is out of range
1..2``. Unknown keys are refused, so a typo never passes silently.
"""

import re
import tomllib
from pathlib import Path
from typing import Any

from ..device.models import MCP39F511N, model_by_name
from ..errors import ConfigError
from .model import Channel, Config, Device, Resolution

NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
# Text limits count UTF-8 bytes, not characters.
MAX_TEXT = 64  # device, channel and group names
MAX_PORT = 4096
MAX_TAG = 32
MAX_TAGS = 8
SUPPORTED_MAINS_HZ = 50
# Refused with its own reason: no 60 Hz mains was ever on a bench.
UNVALIDATED_MAINS_HZ = 60

_TOP_KEYS = {"device"}
_DEVICE_KEYS = {"name", "port", "model", "mains_hz", "resolution", "channels"}
_RESOLUTION_KEYS = ("voltage_v", "current_a", "power_w")
_CHANNEL_KEYS = {"index", "name", "enabled", "group", "tags"}


class _Located(Exception):
    def __init__(self, where: str, message: str) -> None:
        super().__init__(f"{where}: {message}")


def load_config(path: str | Path) -> Config:
    """Read and validate a configuration file; ConfigError on any problem."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: cannot read: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: TOML syntax error: {exc}") from exc
    try:
        return Config(str(path), _devices(data))
    except _Located as exc:
        raise ConfigError(f"{path}: {exc}") from None


def _devices(data: dict[str, Any]) -> tuple[Device, ...]:
    _check_keys(data, _TOP_KEYS, "(top level)")
    raw = data.get("device")
    if not isinstance(raw, list) or not raw:
        raise _Located("device", "at least one [[device]] table is required")
    devices = tuple(_device(d, f"device[{k}]") for k, d in enumerate(raw))
    _unique([d.name for d in devices], "device[{}].name", "device name")
    return devices


def _device(d: Any, where: str) -> Device:
    _check_table(d, where)
    _check_keys(d, _DEVICE_KEYS, where)
    name = _required_text(d, "name", where)
    if not NAME_RE.fullmatch(name):
        raise _Located(f"{where}.name", f"{name!r} must match [A-Za-z0-9._-]+")
    port = _required_text(d, "port", where, limit=MAX_PORT)
    model = _model(d, where)
    mains_hz = _mains_hz(d, where)
    resolution = _resolution(d.get("resolution"), f"{where}.resolution")
    channels = _channels(d.get("channels"), f"{where}.channels")
    return Device(name, port, model, mains_hz, resolution, channels)


def _model(d: dict[str, Any], where: str) -> str:
    name = _required_text(d, "model", where)
    model = model_by_name(name)
    if model is None:
        raise _Located(f"{where}.model", f"{name!r} must be {MCP39F511N.name!r}")
    if not model.supported:
        raise _Located(
            f"{where}.model",
            f"the {model.name} is not supported (another register map); only the "
            f"{MCP39F511N.name}",
        )
    return model.name


def _mains_hz(d: dict[str, Any], where: str) -> int:
    mains_hz = d.get("mains_hz", SUPPORTED_MAINS_HZ)
    if type(mains_hz) is not int:
        raise _Located(f"{where}.mains_hz", "must be an integer")
    if mains_hz == UNVALIDATED_MAINS_HZ:
        raise _Located(
            f"{where}.mains_hz",
            f"{UNVALIDATED_MAINS_HZ} Hz is not validated: the driver was only run on "
            f"{SUPPORTED_MAINS_HZ} Hz mains",
        )
    if mains_hz != SUPPORTED_MAINS_HZ:
        raise _Located(f"{where}.mains_hz", f"{mains_hz} is not supported; only 50")
    return mains_hz


def _resolution(r: Any, where: str) -> Resolution:
    """The three register resolutions: required, no default (they depend on the calibration)."""
    if r is None:
        raise _Located(
            where,
            "is required: a table with voltage_v, current_a and power_w, what one LSB of the "
            "registers is worth on this board",
        )
    _check_table(r, where)
    _check_keys(r, set(_RESOLUTION_KEYS), where)
    values = []
    for key in _RESOLUTION_KEYS:
        value = r.get(key)
        # 0 < value <= 1 refuses nan and inf too; at most 1 keeps every scaled value,
        # and its square in a quadratic mean, finite (no board needs more).
        if type(value) not in (int, float) or not 0 < value <= 1:
            raise _Located(
                f"{where}.{key}", "is required: a positive number of at most 1, e.g. 0.1"
            )
        values.append(float(value))
    return Resolution(*values)


def _channels(raw: Any, where: str) -> tuple[Channel, ...]:
    if not isinstance(raw, list) or not raw:
        raise _Located(where, "is required: an array of at least one inline table")
    limit = MCP39F511N.channels
    channels = tuple(_channel(c, f"{where}[{k}]", limit) for k, c in enumerate(raw))
    _unique([c.index for c in channels], where + "[{}].index", "channel index")
    _unique([c.name for c in channels], where + "[{}].name", "channel name")
    return channels


def _channel(c: Any, where: str, limit: int) -> Channel:
    _check_table(c, where)
    _check_keys(c, _CHANNEL_KEYS, where)
    index = c.get("index")
    if type(index) is not int:
        raise _Located(f"{where}.index", "is required: an integer")
    if not 1 <= index <= limit:
        raise _Located(f"{where}.index", f"{index} is out of range 1..{limit}")
    name = _required_text(c, "name", where)
    enabled = c.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _Located(f"{where}.enabled", "must be true or false")
    group = _text(c, "group", where)
    tags = c.get("tags", [])
    if not isinstance(tags, list) or len(tags) > MAX_TAGS:
        raise _Located(f"{where}.tags", f"must be an array of at most {MAX_TAGS} strings")
    for k, tag in enumerate(tags):
        if not _printable_within(tag, MAX_TAG):
            raise _Located(f"{where}.tags[{k}]", _text_rule(MAX_TAG))
    _unique(tags, where + ".tags[{}]", "tag")
    return Channel(index, name, enabled, group, tuple(tags))


def _required_text(d: dict[str, Any], key: str, where: str, limit: int = MAX_TEXT) -> str:
    value = _text(d, key, where, limit)
    if value is None:
        raise _Located(f"{where}.{key}", "is required")
    return value


def _text(d: dict[str, Any], key: str, where: str, limit: int = MAX_TEXT) -> str | None:
    value = d.get(key)
    if value is None:
        return None
    if not _printable_within(value, limit):
        raise _Located(f"{where}.{key}", _text_rule(limit))
    return str(value)


def _printable_within(value: Any, limit: int) -> bool:
    """A non-empty printable string of at most ``limit`` bytes in UTF-8."""
    return (
        isinstance(value, str)
        and bool(value)
        and value.isprintable()
        and len(value.encode()) <= limit
    )


def _text_rule(limit: int) -> str:
    return f"must be printable text of 1 to {limit} bytes in UTF-8"


def _check_table(d: Any, where: str) -> None:
    if not isinstance(d, dict):
        raise _Located(where, "must be a table")


def _check_keys(d: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise _Located(where, f"unknown key {unknown[0]!r} (allowed: {', '.join(sorted(allowed))})")


def _unique(values: list[Any], where: str, what: str) -> None:
    seen: dict[Any, int] = {}
    for k, v in enumerate(values):
        if v in seen:
            raise _Located(where.format(k), f"{what} {v!r} is already used at index {seen[v]}")
        seen[v] = k
