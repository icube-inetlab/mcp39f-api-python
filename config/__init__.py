"""Declared device (TOML) and its validation."""

from .loader import load_config
from .model import Channel, Config, Device, Resolution, channel_id

__all__ = ["Channel", "Config", "Device", "Resolution", "channel_id", "load_config"]
