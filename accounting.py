"""Poll, result and value accounting of a run: the body of the ``summary`` record.

Every poll ends valid or failed (by reason); every result read ends as rows:
``values.emitted = (results.changed + results.unchanged) x number of series``.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Accounting:
    polls: int = 0
    polls_failed: Counter[str] = field(default_factory=Counter)  # by fault
    frame_b_failed: int = 0  # among the failed polls: frame A answered, frame B did not
    results_changed: int = 0
    results_unchanged: int = 0
    baselines: int = 0  # one per segment
    values_emitted: int = 0
    values_flagged: Counter[str] = field(default_factory=Counter)
    rows: int = 0  # measurement records written (one per value, or per -s bucket)
    events: Counter[str] = field(default_factory=Counter)
    dropped_readings: int = 0
    silences: int = 0

    def body(self, end_reason: str, shifted_segments: int, shifted_ns: int) -> dict[str, Any]:
        failed = sum(self.polls_failed.values())
        return {
            "end_reason": end_reason,
            "polls": {
                "total": self.polls,
                "valid": self.polls - failed,
                "failed": dict(sorted(self.polls_failed.items())),
                "frame_b_failed": self.frame_b_failed,
            },
            "results": {
                "changed": self.results_changed,
                "unchanged": self.results_unchanged,
                "baselines": self.baselines,
                "segments": self.baselines,
            },
            "values": {
                "emitted": self.values_emitted,
                "flagged": dict(sorted(self.values_flagged.items())),
            },
            "rows": self.rows,
            "events": dict(sorted(self.events.items())),
            "queue": {"dropped_readings": self.dropped_readings},
            "silences": self.silences,
            "timing": {"shifted_segments": shifted_segments, "shifted_ns": shifted_ns},
        }

    def report(self, body: dict[str, Any]) -> str:
        """One log line for stderr."""
        polls, results = body["polls"], body["results"]
        return (
            f"end {body['end_reason']}: polls {polls['total']} "
            f"(failed {polls['total'] - polls['valid']}); results {results['changed']} "
            f"(unchanged {results['unchanged']}, segments {results['segments']}); "
            f"rows {body['rows']}"
        )
