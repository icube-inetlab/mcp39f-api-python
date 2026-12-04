"""``-s N``: one row per series at each k/N s of epoch time (docs/output-formats.md).

Bucket k holds the values with ``t`` in [k/N, (k+1)/N) s; its row has the time
of the bucket start, ``n`` the values averaged and ``seq`` the first value's.
Voltage and current use the quadratic mean (RMS over the bucket), the other
quantities the arithmetic mean; flags are the union. A segment break closes the
open bucket, so a bucket never mixes segments (the rest of it gets a second row
with the same time).

Ordering: ``t`` never decreases. Rows of bucket k have the bucket start time,
earlier than any event raised in it, so the events of bucket k are held until
the stream moves past bucket k and leave after every row of it.
"""

import math
from dataclasses import dataclass, field

from .errors import UsageError
from .measure import RMS_QUANTITIES, Event, Measurement, Series

# The device gives at most one result per line cycle (N=0 on 50 Hz mains): a
# finer grid would only leave buckets empty. -s also picks the chip's N
# (device/models.accumulation_n_for).
ROWS_PER_S_MAX = 50
NS_PER_S = 1_000_000_000


@dataclass(slots=True)
class _Acc:
    series: Series
    first_seq: int
    total: float = 0.0
    n: int = 0
    flags: set[str] = field(default_factory=set)

    @property
    def _quadratic(self) -> bool:
        return self.series.quantity in RMS_QUANTITIES

    def add(self, m: Measurement) -> None:
        self.total += m.value * m.value if self._quadratic else m.value
        self.n += 1
        self.flags.update(m.flags)

    def value(self) -> float:
        mean = self.total / self.n
        return math.sqrt(mean) if self._quadratic else mean


def check_rows_per_s(rows_per_s: int) -> None:
    if not 1 <= rows_per_s <= ROWS_PER_S_MAX:
        raise UsageError(f"-s must be 1..{ROWS_PER_S_MAX} rows per second, not {rows_per_s}")


def bucket_start_ns(bucket: int, rows_per_s: int) -> int:
    """First integer ns of bucket k: ceil(k * 1e9 / N)."""
    return -(-bucket * NS_PER_S // rows_per_s)


class Averager:
    def __init__(self, rows_per_s: int) -> None:
        check_rows_per_s(rows_per_s)
        self._n = rows_per_s
        self._bucket: int | None = None
        self._segment: int | None = None
        self._acc: dict[str, _Acc] = {}
        self._events: list[Event] = []

    def push(self, item: Measurement | Event) -> list[Measurement | Event]:
        """Add the next item (in ``t`` order); return the rows and events now final."""
        bucket = item.t_ns * self._n // NS_PER_S
        out: list[Measurement | Event] = []
        if self._bucket is not None and bucket != self._bucket:
            out += self._rows()
            out += self._events
            self._events = []
        self._bucket = bucket
        if isinstance(item, Event):
            self._events.append(item)
            return out
        if self._segment is not None and item.segment != self._segment:
            out += self._rows()
        self._segment = item.segment
        acc = self._acc.get(item.series.id)
        if acc is None:
            acc = self._acc[item.series.id] = _Acc(item.series, item.seq)
        acc.add(item)
        return out

    def close(self) -> list[Measurement | Event]:
        out: list[Measurement | Event] = [*self._rows(), *self._events]
        self._events = []
        self._bucket = None
        return out

    def _rows(self) -> list[Measurement | Event]:
        if not self._acc or self._bucket is None or self._segment is None:
            return []
        t_ns = bucket_start_ns(self._bucket, self._n)
        rows: list[Measurement | Event] = [
            Measurement(
                t_ns=t_ns,
                seq=acc.first_seq,
                segment=self._segment,
                series=acc.series,
                value=acc.value(),
                n=acc.n,
                flags=tuple(sorted(acc.flags)),
            )
            for acc in sorted(self._acc.values(), key=lambda a: a.series.order)
        ]
        self._acc = {}
        return rows
