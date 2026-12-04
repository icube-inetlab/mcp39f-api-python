"""Declared device: the meter, its register resolution and its channels.

The chip carries no serial number and its output units depend on the board's
calibration, so the configuration is the only source of the unit's name and of
the resolution of its registers (docs/configuration.md).
"""

from dataclasses import dataclass

from ..errors import UsageError

# The meter is one module, numbered as the master of an Adecwatts chain, so
# channel ids follow one grammar across the records drivers: m<module>.ch<index>.
MODULE_ID = 0


def channel_id(index: int) -> str:
    """Channel identifier used on the command line and in series ids: ``m0.ch2``."""
    return f"m{MODULE_ID}.ch{index}"


@dataclass(frozen=True, slots=True)
class Resolution:
    """What one LSB of an output register is worth on this board."""

    voltage_v: float  # voltage RMS register
    current_a: float  # current RMS registers
    power_w: float  # active (W), reactive (var) and apparent (VA) power registers


@dataclass(frozen=True, slots=True)
class Channel:
    index: int  # 1 or 2: the chip's channel
    name: str
    enabled: bool = True
    group: str | None = None
    tags: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return channel_id(self.index)


@dataclass(frozen=True, slots=True)
class Device:
    name: str  # identifies the unit: the chip has no serial number
    port: str
    model: str
    mains_hz: int
    resolution: Resolution
    channels: tuple[Channel, ...]  # in configuration order

    def channel(self, ident: str) -> Channel | None:
        return next((c for c in self.channels if c.id == ident), None)


@dataclass(frozen=True, slots=True)
class Config:
    path: str
    devices: tuple[Device, ...]

    def device(self, name: str | None = None) -> Device:
        """The device to read: by name, or the only one declared."""
        listed = ", ".join(d.name for d in self.devices)
        if name is None:
            if len(self.devices) == 1:
                return self.devices[0]
            raise UsageError(
                f"{self.path} declares {len(self.devices)} devices ({listed}): "
                "choose one with --device NAME"
            )
        for device in self.devices:
            if device.name == name:
                return device
        raise UsageError(f"no device named {name} in {self.path} ({listed})")
