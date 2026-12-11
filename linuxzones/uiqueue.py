"""Daemon → UI message queue that wakes the Tk event loop through a pipe.

The UI used to poll the queue with ``root.after`` every 100 ms when idle (and
every 16 ms during any left-drag) — ten wakeups a second forever, plus up to
16-100 ms of latency before the overlay reacted.  Instead, every ``put``
writes one byte to a pipe whose read end is registered with Tk via
``createfilehandler``: the UI sleeps until there is actually a message and
reacts immediately.

``queue.SimpleQueue`` is used because its ``put`` is reentrant — it is called
from the SIGUSR1 handler, which can interrupt the main thread at any bytecode,
including inside a ``get``; ``queue.Queue``'s lock would deadlock there.
"""

import os
import queue


class WakeQueue:
    """A ``SimpleQueue`` whose ``put`` also makes ``fileno()`` readable."""

    def __init__(self):
        self._q = queue.SimpleQueue()
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)
        os.set_blocking(self._w, False)

    def put(self, item) -> None:
        # Enqueue first, then signal: a consumer woken by the byte always
        # finds the item (or one later wakeup finds it).
        self._q.put(item)
        try:
            os.write(self._w, b"\0")
        except BlockingIOError:
            pass   # pipe full → a wakeup is already pending; nothing lost

    def get_nowait(self):
        return self._q.get_nowait()

    def fileno(self) -> int:
        """Read end of the wakeup pipe, for ``tk.createfilehandler``."""
        return self._r

    def clear_wakeups(self) -> None:
        """Drain pending wakeup bytes.  Call BEFORE draining the queue."""
        try:
            while os.read(self._r, 4096):
                pass
        except BlockingIOError:
            pass

    def close(self) -> None:
        for fd in (self._r, self._w):
            try:
                os.close(fd)
            except OSError:
                pass
