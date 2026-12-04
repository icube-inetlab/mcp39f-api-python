"""The MCP39F5xx family by the ID byte the chip answers to the ID probe; the N a run sets.

Only the MCP39F511N is supported: the single-channel parts have another register
map, and none was ever on a bench.
"""

from dataclasses import dataclass

from ..protocol.constants import ACCUMULATION_N_VALUES


@dataclass(frozen=True, slots=True)
class Model:
    name: str
    id_byte: int
    channels: int
    supported: bool


MCP39F511N = Model("MCP39F511N", 0x03, 2, True)
MODELS: tuple[Model, ...] = (
    Model("MCP39F511", 0x01, 1, False),
    MCP39F511N,
    Model("MCP39F511A", 0x04, 1, False),
)
# The accumulation interval parameter N gives a result every 2^N line cycles. A
# run sets it from its -s (ADR 0024): the largest N whose result rate covers the
# rows per second asked; without -s, N=0 (every line cycle).
DEFAULT_ACCUMULATION_N = 0
RESULTS_PER_S_AT_N0 = 50  # one result per cycle of 50 Hz mains


def accumulation_n_for(rows_per_s: int | None) -> int:
    """The N a run sets: without ``-s``, 0; else the largest N of 0..4 with
    ``50 // 2^N >= rows_per_s`` (1..3 -> 4, 4..6 -> 3, 7..12 -> 2, 13..25 -> 1, 26..50 -> 0)."""
    if rows_per_s is None:
        return DEFAULT_ACCUMULATION_N
    fitting = [n for n in ACCUMULATION_N_VALUES if RESULTS_PER_S_AT_N0 // 2**n >= rows_per_s]
    if not fitting:
        raise ValueError(f"no accumulation interval gives {rows_per_s} results per second")
    return max(fitting)


@dataclass(frozen=True, slots=True)
class NWrite:
    """A write of the accumulation interval parameter N the chip acknowledged."""

    found: int  # the N the chip held before it
    written: int
    t_ack_ns: int  # host monotonic: return of the write's reply (the lone ACK)


@dataclass(frozen=True, slots=True)
class Meter:
    """What the probe learned about the chip at the start of a run."""

    model: str
    id_byte: int
    version: int
    accumulation_n: int
    system_configuration: int
    event_configuration: int
    status: int  # the status word when the run started
    write: NWrite | None = None  # the run start's write of N, when the chip held another


def model_by_name(name: str) -> Model | None:
    return next((m for m in MODELS if m.name == name), None)


def model_by_id(id_byte: int) -> Model | None:
    return next((m for m in MODELS if m.id_byte == id_byte), None)
