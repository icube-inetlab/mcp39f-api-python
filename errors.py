"""Errors of the MCP39F driver.

The CLI maps them to exit codes: ConfigError and UsageError give 2, every other
Mcp39fError gives 1. The pipeline itself never raises on a failed poll: it counts
it and reports it as events (docs/output-formats.md).
"""


class Mcp39fError(Exception):
    """Base class of every error the driver raises on purpose."""


class ConfigError(Mcp39fError):
    """The TOML configuration is invalid; the message names the location."""


class UsageError(Mcp39fError):
    """A refused combination of options (for example legacy with two channels)."""


class RefusedFrameError(Mcp39fError):
    """A frame outside the allowlist (docs/protocol.md, "Write policy") was about to be
    written; nothing was sent."""


class PortError(Mcp39fError):
    """The serial port cannot be opened or used.

    ``kind`` is one of ``not_found``, ``permission``, ``busy``, ``lost`` or
    ``other``; ``hint`` says what usually fixes it, None when nothing does.
    """

    kind = "other"

    def __init__(self, port: str, detail: str, hint: str | None = None) -> None:
        self.port = port
        self.detail = detail
        self.hint = hint
        message = f"{port}: {detail}"
        super().__init__(f"{message} ({hint})" if hint else message)


class PortNotFoundError(PortError):
    kind = "not_found"


class PortPermissionError(PortError):
    kind = "permission"


class PortBusyError(PortError):
    kind = "busy"


class PortLostError(PortError):
    """The port failed while in use: unplugged, or the bridge went away."""

    kind = "lost"


class ProbeError(Mcp39fError):
    """The device on the port is not the meter the configuration declares, or does not answer."""


class NoAnswerError(ProbeError):
    """Nothing answered the ID probe."""


class UnsupportedModelError(ProbeError):
    """The chip answered with the ID of a model the driver does not support."""

    def __init__(self, id_byte: int, message: str) -> None:
        self.id_byte = id_byte
        super().__init__(message)


class UnvalidatedError(ProbeError):
    """The chip holds a setting the driver was never validated with."""
