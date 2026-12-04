"""The legacy line, the shape monitoring's PPK2 runs write: ``<t> ; <mA>``.

One line per result (or per ``-s`` bucket) of the single selected channel's
current: RMS amperes as milliamperes with 4 decimals. The time is epoch seconds
truncated to the microsecond. Events never enter this stream (they are logged).
"""

from ..measure import Measurement

MILLIAMPS_PER_AMP = 1000


def format_time(t_ns: int) -> str:
    """Epoch ns -> seconds with 6 decimals, truncated (integer arithmetic only)."""
    return f"{t_ns // 1_000_000_000}.{t_ns // 1000 % 1_000_000:06d}"


def format_legacy(m: Measurement) -> str:
    return f"{format_time(m.t_ns)} ; {m.value * MILLIAMPS_PER_AMP:.4f}"
