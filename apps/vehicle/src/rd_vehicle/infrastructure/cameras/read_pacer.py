"""Fixed-rate reads for sources that need a software clock."""

import time


class ReadPacer:
    def __init__(self, fps):
        self._period = 1 / fps
        self._deadline = time.perf_counter()

    def wait(self, stop):
        now = time.perf_counter()
        # Skip missed periods while absorbing small timer overshoots.
        self._deadline = max(self._deadline + self._period, now)
        stop.wait(self._deadline - now)
