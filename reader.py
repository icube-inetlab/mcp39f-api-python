"""A poller run in a daemon thread into a bounded queue.

The polls keep their grid (10 ms at N=0, 20 ms at N=1..4) whatever the
consumer does: a reading that does not fit in the queue is dropped and counted,
so the poll loop never blocks on the output.
"""

import queue
import threading

from .device.polling import Poller, Reading

QUEUE_READINGS = 512  # about 5 s of polls at N=0, 10 s at N=1..4


class ThreadedReader:
    def __init__(self, poller: Poller, maxsize: int = QUEUE_READINGS) -> None:
        self._poller = poller
        self._queue: queue.Queue[Reading] = queue.Queue(maxsize)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._dropped = 0
        # What ended the thread: a PortError when the port was lost, anything else is a bug.
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="mcp39f-reader", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop.set()
        self._thread.join(timeout)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def get(self, timeout: float) -> Reading | None:
        """The next reading, None when none came within the timeout."""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> list[Reading]:
        """Every reading still queued (after stop)."""
        out = []
        while True:
            try:
                out.append(self._queue.get_nowait())
            except queue.Empty:
                return out

    def take_dropped(self) -> int:
        """Readings dropped since the last call."""
        with self._lock:
            dropped, self._dropped = self._dropped, 0
        return dropped

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                reading = self._poller.poll()
            except BaseException as exc:  # kept for the consumer, which ends the run with it
                self.error = exc
                return
            try:
                self._queue.put_nowait(reading)
            except queue.Full:
                with self._lock:
                    self._dropped += 1
